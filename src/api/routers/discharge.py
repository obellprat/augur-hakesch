import json
import os
from math import isfinite
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from helpers.prisma import prisma
from helpers.user import get_user
from prisma.models import User
from celery import chain, group
from celery.result import AsyncResult
import pandas as pd
import requests
from rasterio.errors import RasterioError

from calculations.discharge import (
    _project_to_wgs84, clark_wsl_modified, construct_idf_curve, koella,
    modifizierte_fliesszeit, prepare_discharge_hydroparameters,
)
from calculations.nam import nam, extract_dem, load_global_nam_inputs
from calculations.curvenumbers import get_curve_numbers
from calculations.orchestration import launch_group
from calculations.terrain import global_geodata_dir

router = APIRouter(prefix="/discharge",
    tags=["discharge"],)

# The view service of the same stack serves this route from its mounted precipitation DB,
# so no request leaves the Docker network or passes the public Nginx (Basic Auth, base path).
DEFAULT_PRECIPITATION_URL = "http://view:3000/precipitation/api/location"
# augur.sqlite holds 0.05 degree cells from 50S to 50N (cell centres at +-49.975).
PRECIPITATION_MAX_ABS_LATITUDE = 50

CLARK_ZONE_PARAMETERS = {
    "Atyp 1": {'V0_20': 20, 'WSV': 10, 'psi': 0.45, 'alpha': 82},
    "Atyp 2": {'V0_20': 25, 'WSV': 20, 'psi': 0.35, 'alpha': 76},
    "Atyp 3": {'V0_20': 35, 'WSV': 30, 'psi': 0.15,  'alpha': 63.5},
    "Atyp 4": {'V0_20': 45,   'WSV': 45, 'psi': 0.1,   'alpha': 54},
    "Atyp 5": {'V0_20': 50, 'WSV': 60, 'psi': 0.05, 'alpha': 42},
    "Siedl.typ 1": {'V0_20': 30, 'WSV': 20, 'psi': 0.3, 'alpha': 80},
    "Siedl.typ 2": {'V0_20': 30, 'WSV': 20, 'psi': 0.3, 'alpha': 80},
    "Siedl.typ 3": {'V0_20': 30, 'WSV': 20, 'psi': 0.3, 'alpha': 80},
}


class GlobalGeodataUnavailable(HTTPException):
    pass


def _is_global_project(project):
    return (
        project.Point.crs == "EPSG:4326"
        or global_geodata_dir(project.userId, project.id).is_dir()
    )


def _require_swiss_geodata(project):
    if _is_global_project(project):
        raise GlobalGeodataUnavailable(
            status_code=409, detail="This calculation path is not available for global projects"
        )


def _require_global_calculation_inputs(
    project, *, modified_flow_time=False, koella=False, clark_wsl=False, nam=False,
):
    if not _is_global_project(project):
        return
    point = project.Point
    terrain_dir = global_geodata_dir(project.userId, project.id)
    expected_point = {"easting": point.easting, "northing": point.northing, "crs": "EPSG:4326"}
    try:
        source_point = json.loads(project.catchment_geojson).get("source_point")
    except (ValueError, AttributeError):
        source_point = None
    if (
        point.crs != "EPSG:4326" or project.isozones_running or source_point != expected_point
        or not (terrain_dir / "catchment.geojson").is_file()
    ):
        raise GlobalGeodataUnavailable(
            status_code=409, detail="Generate Global Geodata for the current project point first"
        )

    if clark_wsl and not (terrain_dir / "isozones_cog.tif").is_file():
        raise GlobalGeodataUnavailable(status_code=409, detail="Generate global isozones before running Clark-WSL")

    metrics = [project.catchment_area]
    if modified_flow_time or nam:
        metrics.extend([project.channel_length, project.delta_h])
    if koella:
        metrics.append(project.cummulative_channel_length)
    if any(not isfinite(value) or value <= 0 for value in metrics):
        raise GlobalGeodataUnavailable(
            status_code=409, detail="Global Geodata does not provide the metrics required by the selected methods"
        )


def _clark_fractions(project, calculation):
    fractions = [{"typ": fraction.ZoneParameterTyp, "pct": fraction.pct} for fraction in calculation.Fractions]
    if project.Point.crs == "EPSG:4326" and (
        not fractions
        or any(not isfinite(f["pct"]) or f["pct"] < 0 for f in fractions)
        or not any(f["pct"] > 0 for f in fractions)
        or any(f["pct"] > 0 and f["typ"] not in CLARK_ZONE_PARAMETERS for f in fractions)
    ):
        raise GlobalGeodataUnavailable(
            status_code=409, detail="Configure valid runoff type fractions before running global Clark-WSL"
        )
    return fractions


def _require_global_nam_inputs(project, calculations):
    if any(calculation.use_own_soil_data for calculation in calculations):
        raise GlobalGeodataUnavailable(
            status_code=409, detail="Global NAM currently requires HYSOGs soil data",
        )
    try:
        load_global_nam_inputs(project.id, project.userId, project.Point.easting, project.Point.northing)
    except ValueError as error:
        raise GlobalGeodataUnavailable(status_code=409, detail=str(error)) from error
    except (OSError, RasterioError) as error:
        raise GlobalGeodataUnavailable(
            status_code=409, detail="Global NAM requires the project DEM, travel times, isozones and HYSOGs data",
        ) from error


@router.get("/idf-precipitation")
def get_idf_precipitation(ProjectId: str, user: User = Depends(get_user)):
    project = prisma.project.find_unique(where={"id": ProjectId, "userId": user.id}, include={"Point": True})
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")

    point = project.Point
    if point.crs not in {"EPSG:2056", "EPSG:4326"}:
        raise HTTPException(status_code=422, detail="Unsupported project coordinate system")
    lon, lat = _project_to_wgs84(point.easting, point.northing, point.crs)
    if not (-180 <= lon <= 180 and -90 <= lat <= 90):
        raise HTTPException(status_code=422, detail="Invalid project coordinates")
    if abs(lat) > PRECIPITATION_MAX_ABS_LATITUDE:
        # The provider snaps to the nearest grid row, so outside coverage it returns a distant edge cell.
        raise HTTPException(status_code=422, detail="AUGUR Precipitation has no data for this location")

    try:
        url = os.getenv("AUGUR_PRECIPITATION_URL", DEFAULT_PRECIPITATION_URL)
        response = requests.get(url, params={"lng": lon, "lat": lat}, timeout=(3, 10))
        if response.status_code == 404:
            raise HTTPException(status_code=422, detail="AUGUR Precipitation has no data for this location")
        response.raise_for_status()
        rainfall = response.json()
    except (requests.RequestException, ValueError) as error:
        raise HTTPException(status_code=502, detail="Augur Precipitation API is unavailable") from error

    try:
        # The API repeats the present baseline in each projection horizon.
        baseline = rainfall["period"]["2030"]["years"]
        p30 = baseline["30"]["present"]
        p100 = baseline["100"]["present"]
    except (KeyError, TypeError):
        p30 = p100 = None
    if (
        any(type(value) not in (int, float) or not isfinite(value) or value <= 0 for value in (p30, p100))
        or p100 < p30
    ):
        raise HTTPException(status_code=422, detail="Valid 30- and 100-year rainfall is unavailable for this location")

    return {
        "P_low_1h": p30 / 3,
        "P_high_1h": p100 / 3,
        "P_low_24h": p30,
        "P_high_24h": p100,
        "rp_low": 30,
        "rp_high": 100,
    }


@router.get("/calculate_project")
def get_calculate_project(ProjectId:str, user: User = Depends(get_user)):
    try:
        project =  prisma.project.find_unique_or_raise(
            where = {
                'userId' : user.id,
                'id' :  ProjectId
            },
            include = {
                'IDF_Parameters' : True,
                'Point' : True,
                'Mod_Fliesszeit' : {
                    'include' :  {
                        'Annuality' : True
                    }
                },
                'Koella' : {
                    'include' :  {
                        'Annuality' : True
                    }       
                },
                'ClarkWSL' : {
                    'include' :  {
                        'Annuality' : True,
                        'Fractions' : True
                    }
                },
                'NAM' : {
                    'include' :  {
                        'Annuality' : True
                    }
                }
            }
        )

        global_project = _is_global_project(project)
        nam_calculations = project.NAM
        warnings = []
        if global_project:
            if not (project.Mod_Fliesszeit or project.Koella or project.ClarkWSL or project.NAM):
                raise GlobalGeodataUnavailable(status_code=409, detail="Configure a supported discharge method first")
            _require_global_calculation_inputs(
                project, modified_flow_time=bool(project.Mod_Fliesszeit),
                koella=bool(project.Koella), clark_wsl=bool(project.ClarkWSL),
            )
            if project.NAM:
                try:
                    _require_global_calculation_inputs(project, nam=True)
                    _require_global_nam_inputs(project, project.NAM)
                except GlobalGeodataUnavailable as error:
                    # Missing NAM data must not block the methods that have their inputs.
                    if not (project.Mod_Fliesszeit or project.Koella or project.ClarkWSL):
                        raise
                    nam_calculations = []
                    warnings.append(f"NAM.BE was not calculated: {error.detail}")
        doDoTasks = []

        # Climate scenarios to calculate
        climate_scenarios = ["current", "1_5_degree", "2_degree", "3_degree"]

        for mod_fliesszeit in project.Mod_Fliesszeit:
            for scenario in climate_scenarios:
                doDoTasks.append(modifizierte_fliesszeit.s(
                    project.IDF_Parameters.P_low_1h, 
                    project.IDF_Parameters.P_high_1h, 
                    project.IDF_Parameters.P_low_24h, 
                    project.IDF_Parameters.P_high_24h, 
                    project.IDF_Parameters.rp_low, 
                    project.IDF_Parameters.rp_high, 
                    mod_fliesszeit.Annuality.number, 
                    mod_fliesszeit.Vo20, 
                    project.channel_length, 
                    project.delta_h, 
                    mod_fliesszeit.psi, 
                    project.catchment_area, 
                    mod_fliesszeit.id,
                    project_easting=project.Point.easting,
                    project_northing=project.Point.northing,
                    point_crs=project.Point.crs,
                    climate_scenario=scenario
                ))

        for koella_obj in project.Koella:
            for scenario in climate_scenarios:
                doDoTasks.append(koella.s(
                    project.IDF_Parameters.P_low_1h, 
                    project.IDF_Parameters.P_high_1h, 
                    project.IDF_Parameters.P_low_24h, 
                    project.IDF_Parameters.P_high_24h, 
                    project.IDF_Parameters.rp_low, 
                    project.IDF_Parameters.rp_high, 
                    koella_obj.Annuality.number, 
                    koella_obj.Vo20, 
                    project.cummulative_channel_length/1000, 
                    project.catchment_area, 
                    koella_obj.glacier_area, 
                    koella_obj.id,
                    project_easting=project.Point.easting,
                    project_northing=project.Point.northing,
                    point_crs=project.Point.crs,
                    climate_scenario=scenario
                ))


        for clark_wsl_obj in project.ClarkWSL:
            fractions_dict = _clark_fractions(project, clark_wsl_obj)
            for scenario in climate_scenarios:
                doDoTasks.append(clark_wsl_modified.s(
                    P_low_1h=project.IDF_Parameters.P_low_1h,
                    P_high_1h=project.IDF_Parameters.P_high_1h,
                    P_low_24h=project.IDF_Parameters.P_low_24h,
                    P_high_24h=project.IDF_Parameters.P_high_24h,
                    rp_low=project.IDF_Parameters.rp_low,
                    rp_high=project.IDF_Parameters.rp_high,
                    discharge_types_parameters=CLARK_ZONE_PARAMETERS,
                    x=clark_wsl_obj.Annuality.number,
                    fractions_dict=fractions_dict,
                    clark_wsl=clark_wsl_obj.id,
                    project_id=project.id,
                    user_id=user.id,
                    project_easting=project.Point.easting,
                    project_northing=project.Point.northing,
                    climate_scenario=scenario,
                    intensity_fn=None,
                    dt=clark_wsl_obj.dt,
                    pixel_area_m2=clark_wsl_obj.pixel_area_m2,
                    point_crs=project.Point.crs,
                ))

        for nam_obj in nam_calculations:
            for scenario in climate_scenarios:
                doDoTasks.append(nam.s(
                    P_low_1h=project.IDF_Parameters.P_low_1h,
                    P_high_1h=project.IDF_Parameters.P_high_1h,
                    P_low_24h=project.IDF_Parameters.P_low_24h,
                    P_high_24h=project.IDF_Parameters.P_high_24h,
                    rp_low=project.IDF_Parameters.rp_low,
                    rp_high=project.IDF_Parameters.rp_high,
                    x=nam_obj.Annuality.number,
                    curve_number=70.0,  # Default fallback value
                    catchment_area=project.catchment_area,
                    channel_length=project.channel_length,
                    delta_h=project.delta_h,
                    nam_id=nam_obj.id,
                    project_id=project.id,
                    user_id=user.id,
                    water_balance_mode=nam_obj.water_balance_mode,
                    precipitation_factor=nam_obj.precipitation_factor,
                    storm_center_mode=nam_obj.storm_center_mode,
                    routing_method=nam_obj.routing_method,
                    readiness_to_drain=nam_obj.readiness_to_drain,
                    discharge_point=(project.Point.easting, project.Point.northing),
                    discharge_point_crs=project.Point.crs,
                    project_easting=project.Point.easting,
                    project_northing=project.Point.northing,
                    point_crs=project.Point.crs,
                    climate_scenario=scenario,
                    debug=False
                ))

        if len(doDoTasks) > 0:
            if global_project:
                task = launch_group.delay(doDoTasks)
                if not nam_calculations:
                    # Results from an earlier run no longer match this calculation; the rows stay stored.
                    for nam_obj in project.NAM:
                        prisma.nam.update(where={"id": nam_obj.id}, data={
                            relation: {"disconnect": True} for relation in (
                                "NAM_Result", "NAM_Result_1_5", "NAM_Result_2", "NAM_Result_3", "NAM_Result_4",
                            )
                        })
                return JSONResponse({"task_id": task.id, **({"warnings": warnings} if warnings else {})})
            own_soil = project.NAM[0].use_own_soil_data if len(project.NAM) > 0 else True
            prerequisites = chain(
                extract_dem.si(project.id, user.id),
                get_curve_numbers.si(project.id, user.id, "bek", own_soil),
            )
            task = chain(prerequisites, launch_group.si(doDoTasks)).apply_async()
            return JSONResponse({"task_id": task.id})

    except GlobalGeodataUnavailable:
        raise
    except Exception as e:
        # Handle missing user scenario
        err = type(e).__name__
        message = str(e)
        raise HTTPException(
            status_code=404,
            detail=f"Unable to retrieve project: {err} - {message}",
        )

@router.get("/modifizierte_fliesszeit")
def get_modifizierte_fliesszeit(ProjectId:str, ModFliesszeitId: int, user: User = Depends(get_user)):
    try:
        project =  prisma.project.find_unique_or_raise(
            where = {
                'userId' : user.id,
                'id' :  ProjectId
            },
            include = {
                'IDF_Parameters' : True,
                'Point' : True,
                'Mod_Fliesszeit' : {
                    'include' :  {
                        'Annuality' : True
                    }
                }
            }
        )

        _require_global_calculation_inputs(project, modified_flow_time=True)
        modFliesszeit = next((x for x in project.Mod_Fliesszeit if x.id == ModFliesszeitId), None)
        
        # Climate scenarios to calculate
        climate_scenarios = ["current", "1_5_degree", "2_degree", "3_degree"]
        
        doDoTasks = []
        for scenario in climate_scenarios:
            doDoTasks.append(modifizierte_fliesszeit.s(
                project.IDF_Parameters.P_low_1h,
                project.IDF_Parameters.P_high_1h,
                project.IDF_Parameters.P_low_24h,
                project.IDF_Parameters.P_high_24h,
                project.IDF_Parameters.rp_low,
                project.IDF_Parameters.rp_high,
                modFliesszeit.Annuality.number,
                modFliesszeit.Vo20,
                project.channel_length,
                project.delta_h,
                modFliesszeit.psi,
                project.catchment_area,
                modFliesszeit.id,
                project_easting=project.Point.easting,
                project_northing=project.Point.northing,
                point_crs=project.Point.crs,
                climate_scenario=scenario
            ))
        
        task = group(doDoTasks).apply_async()
        task.save()
        return JSONResponse({"task_id": task.id}) 
    except GlobalGeodataUnavailable:
        raise
    except:
        # Handle missing user scenario
        raise HTTPException(
            status_code=404,
            detail="Unable to retrieve project",
        )

@router.get("/koella")
def get_koella(ProjectId:str, KoellaId: int, user: User = Depends(get_user)):
    try:
        project =  prisma.project.find_unique_or_raise(
            where = {
                'userId' : user.id,
                'id' :  ProjectId
            },
            include = {
                'IDF_Parameters' : True,
                'Point' : True,
                'Koella' : {
                    'include' :  {
                        'Annuality' : True
                    }
                }
            }
        )

        _require_global_calculation_inputs(project, koella=True)
        koella_obj = next((x for x in project.Koella if x.id == KoellaId), None)
        
        # Climate scenarios to calculate
        climate_scenarios = ["current", "1_5_degree", "2_degree", "3_degree"]
        
        doDoTasks = []
        for scenario in climate_scenarios:
            doDoTasks.append(koella.s(
                project.IDF_Parameters.P_low_1h,
                project.IDF_Parameters.P_high_1h,
                project.IDF_Parameters.P_low_24h,
                project.IDF_Parameters.P_high_24h,
                project.IDF_Parameters.rp_low,
                project.IDF_Parameters.rp_high,
                koella_obj.Annuality.number,
                koella_obj.Vo20,
                project.cummulative_channel_length/1000,
                project.catchment_area,
                koella_obj.glacier_area,
                koella_obj.id,
                project_easting=project.Point.easting,
                project_northing=project.Point.northing,
                point_crs=project.Point.crs,
                climate_scenario=scenario
            ))
        
        task = group(doDoTasks).apply_async()
        task.save()
        return JSONResponse({"task_id": task.id}) 
    except GlobalGeodataUnavailable:
        raise
    except:
        # Handle missing user scenario
        raise HTTPException(
            status_code=404,
            detail="Unable to retrieve project",
        )

"""
def clark_wsl_modified(self,
    discharge_types_parameters,# dict: ID -> {"WSV", "psi"}
    x,                         # Return period [y]
    fractions,                 # DataFrame with fractions by zone
    clark_wsl,                 # Clark WSL id
    project_id,                # Project ID for getting isozone raster
    user_id,                   # User ID for getting isozone raster
    intensity_fn=None,         # Precipitation intensity function: i(x, Tc) in mm/h
    dt=10,                     # Time step [min]
    pixel_area_m2=25           # Cell area [m²] (e.g. 5x5 m)
):
"""
@router.get("/clark-wsl")
def get_clark_wsl(ProjectId:str, ClarkWSLId: int, user: User = Depends(get_user)):
    try:
        project =  prisma.project.find_unique_or_raise(
            where = {
                'userId' : user.id,
                'id' :  ProjectId
            },
            include = {
                'IDF_Parameters' : True,
                'Point' : True,
                'ClarkWSL' : {
                    'include' :  {
                        'Annuality' : True,
                        'Fractions' : True
                    }
                }
            }
        )

        _require_global_calculation_inputs(project, clark_wsl=True)
        clark_wsl_obj = next((x for x in project.ClarkWSL if x.id == ClarkWSLId), None)
        fractions_dict = _clark_fractions(project, clark_wsl_obj)

        # Climate scenarios to calculate
        climate_scenarios = ["current", "1_5_degree", "2_degree", "3_degree"]
        
        doDoTasks = []
        for scenario in climate_scenarios:
            doDoTasks.append(clark_wsl_modified.s(
                P_low_1h=project.IDF_Parameters.P_low_1h,
                P_high_1h=project.IDF_Parameters.P_high_1h,
                P_low_24h=project.IDF_Parameters.P_low_24h,
                P_high_24h=project.IDF_Parameters.P_high_24h,
                rp_low=project.IDF_Parameters.rp_low,
                rp_high=project.IDF_Parameters.rp_high,
                discharge_types_parameters=CLARK_ZONE_PARAMETERS,
                x=clark_wsl_obj.Annuality.number,
                fractions_dict=fractions_dict,
                clark_wsl=clark_wsl_obj.id,
                project_id=project.id,
                user_id=user.id,
                project_easting=project.Point.easting,
                project_northing=project.Point.northing,
                climate_scenario=scenario,
                intensity_fn=None,
                dt=clark_wsl_obj.dt,
                pixel_area_m2=clark_wsl_obj.pixel_area_m2,
                point_crs=project.Point.crs,
            ))
        
        task = group(doDoTasks).apply_async()
        task.save()
        return JSONResponse({"task_id": task.id})
    except GlobalGeodataUnavailable:
        raise
    except:
        # Handle missing user scenario
        raise HTTPException(
            status_code=404,
            detail="Unable to retrieve project",
        )

@router.get("/nam")
def get_nam(ProjectId:str, NAMId: int, user: User = Depends(get_user)):    
    try:
        project = prisma.project.find_unique(
            where={
                'userId': user.id,
                'id': ProjectId
            },
            include={
                'NAM': {
                    'include': {
                        'Annuality': True,
                        'WaterBalanceMode': True,
                        'StormCenterMode': True,
                        'RoutingMethod': True
                    }
                },
                'IDF_Parameters': True,
                'Point': True
            }
        )
        global_project = _is_global_project(project)
        if global_project:
            _require_global_calculation_inputs(project, nam=True)
        nam_obj = next((x for x in project.NAM if x.id == NAMId), None)
        
        if nam_obj is None:
            raise HTTPException(
                status_code=404,
                detail=f"NAM with ID {NAMId} not found in project {ProjectId}"
            )

        if global_project:
            _require_global_nam_inputs(project, [nam_obj])

        # Climate scenarios to calculate
        climate_scenarios = ["current", "1_5_degree", "2_degree", "3_degree"]
        
        doDoTasks = []
        for scenario in climate_scenarios:
            doDoTasks.append(nam.s(
                P_low_1h=project.IDF_Parameters.P_low_1h,
                P_high_1h=project.IDF_Parameters.P_high_1h,
                P_low_24h=project.IDF_Parameters.P_low_24h,
                P_high_24h=project.IDF_Parameters.P_high_24h,
                rp_low=project.IDF_Parameters.rp_low,
                rp_high=project.IDF_Parameters.rp_high,
                x=nam_obj.Annuality.number,
                curve_number=70.0,  # Default fallback value
                catchment_area=project.catchment_area,
                channel_length=project.channel_length,
                delta_h=project.delta_h,
                nam_id=nam_obj.id,
                project_id=project.id,
                user_id=user.id,
                water_balance_mode=nam_obj.water_balance_mode,
                precipitation_factor=nam_obj.precipitation_factor,
                storm_center_mode=nam_obj.storm_center_mode,
                routing_method=nam_obj.routing_method,
                readiness_to_drain=nam_obj.readiness_to_drain,
                discharge_point=(project.Point.easting, project.Point.northing),
                discharge_point_crs=project.Point.crs,
                project_easting=project.Point.easting,
                project_northing=project.Point.northing,
                point_crs=project.Point.crs,
                climate_scenario=scenario,
                debug=True
            ))
        
        if global_project:
            task = launch_group.delay(doDoTasks)
            return JSONResponse({"task_id": task.id})
        prerequisites = chain(
            extract_dem.si(project.id, user.id),
            get_curve_numbers.si(project.id, user.id, "bek", nam_obj.use_own_soil_data),
        )
        task = chain(prerequisites, launch_group.si(doDoTasks)).apply_async()
        return JSONResponse({"task_id": task.id})

    except GlobalGeodataUnavailable:
        raise
    except Exception as e:
        # Handle missing user scenario
        err = type(e).__name__
        message = str(e)
        raise HTTPException(
            status_code=404,
            detail=f"Unable to retrieve project: {err} - {message}",
        )

@router.get("/get_curve_numbers")
def get_curve_numbers_endpoint(ProjectId:str, user: User = Depends(get_user), soil_data_source: str = "bek", own_soil: bool = True):
    try:
        project = prisma.project.find_unique_or_raise(
            where={
                'userId': user.id,
                'id': ProjectId
            },
            include={"Point": True}
        )
        
        _require_swiss_geodata(project)
        task = get_curve_numbers.delay(project.id, user.id, soil_data_source, own_soil)
        return JSONResponse({"task_id": task.id})
    except GlobalGeodataUnavailable:
        raise
    except:
        raise HTTPException(
            status_code=404,
            detail="Unable to retrieve project",
        )

@router.get("/prepare_discharge_hydroparameters")
async def get_prepare_discharge_hydroparametersisozones(
    ProjectId: str, user: User = Depends(get_user),
    point_crs: Literal["EPSG:2056", "EPSG:4326"] | None = None,
):
    try:
        project =  prisma.project.find_unique_or_raise(
            where = {
                'userId' : user.id,
                'id' :  ProjectId
            },
            include = {
                'Point' : True
            }
        )
        if project.isozones_running and project.isozones_taskid:
            prev = AsyncResult(project.isozones_taskid)
            if prev.status not in ("SUCCESS", "FAILURE", "REVOKED"):
                return JSONResponse(
                    {"task_id": project.isozones_taskid, "existing_task": True}
                )
        point = project.Point
        requested_crs = point_crs or point.crs
        if requested_crs == "EPSG:4326":
            longitude, latitude = point.easting, point.northing
            if not -180 <= longitude <= 180 or not -80 <= latitude <= 84:
                raise HTTPException(status_code=422, detail="Project point is outside WGS84 UTM coverage")
            if point.crs != requested_crs:
                # The original global endpoint accepted degree coordinates before Point stored a CRS.
                changed = prisma.point.update_many(
                    where={"id": point.id, "crs": point.crs, "easting": longitude, "northing": latitude},
                    data={"crs": requested_crs},
                )
                if not changed:
                    raise HTTPException(status_code=409, detail="Project point changed. Retry the request.")
            task_id = str(uuid4())
            where = {"id": project.id, "userId": user.id}
            updated = prisma.project.update_many(
                where={
                    **where,
                    "isozones_running": project.isozones_running,
                    "isozones_taskid": project.isozones_taskid,
                },
                data={"isozones_running": True, "isozones_taskid": task_id},
            )
            if not updated:
                raise HTTPException(status_code=409, detail="Project Geodata state changed. Retry the request.")
            try:
                prepare_discharge_hydroparameters.apply_async(
                    args=(project.id, user.id, longitude, latitude),
                    kwargs={"point_crs": requested_crs},
                    task_id=task_id,
                )
            except Exception as error:
                prisma.project.update_many(
                    where={**where, "isozones_taskid": task_id},
                    data={"isozones_running": False, "isozones_taskid": project.isozones_taskid},
                )
                raise HTTPException(status_code=503, detail="Unable to queue Geodata") from error
            return JSONResponse({"task_id": task_id, "existing_task": False})

        if _is_global_project(project):
            raise HTTPException(status_code=422, detail="Project Geodata requires its stored WGS84 CRS")
        task = prepare_discharge_hydroparameters.delay(project.id, user.id, project.Point.easting, project.Point.northing)
        prisma.project.update(
            where = {
                'id' :  ProjectId
            },
            data = {
                'isozones_running': True,
                'isozones_taskid': task.id,
            },
            )
        return JSONResponse({"task_id": task.id, "existing_task": False})
    except HTTPException:
        raise
    except:
        # Handle missing user scenario
        raise HTTPException(
            status_code=404,
            detail="Unable to retrieve project",
        )

@router.get("/extract_dem")
def get_extract_dem(ProjectId:str, user: User = Depends(get_user)):
    try:
        project = prisma.project.find_unique_or_raise(
            where={
                'userId': user.id,
                'id': ProjectId
            },
            include={"Point": True}
        )
        
        _require_swiss_geodata(project)
        task = extract_dem.delay(project.id, user.id)
        return JSONResponse({"task_id": task.id})
    except GlobalGeodataUnavailable:
        raise
    except:
        raise HTTPException(
            status_code=404,
            detail="Unable to retrieve project",
        )

