import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
import rasterio

from calculations import discharge
from calculations import curvenumbers
from calculations import nam
from routers import discharge as routes
from tests.test_online_terrain import synthetic_terrain
from tests.test_project_geodata import project_geodata, world_cover


RAIN = dict(P_low_1h=48, P_high_1h=62, P_low_24h=106, P_high_24h=128, rp_low=30, rp_high=100)


def write_soil(code):
    with rasterio.open(
        "data/HYSOGs250m.tif", "w", driver="GTiff", count=1, height=29, width=29,
        dtype="uint8", crs="EPSG:4326", nodata=255,
        transform=rasterio.transform.from_origin(12.58, 41.83, 1 / 480, 1 / 480),
    ) as soil:
        soil.write(np.full(soil.shape, code, dtype="uint8"), 1)


@pytest.fixture
def nam_project(project_geodata, world_cover):
    client, project, db = project_geodata
    discharge.prepare_discharge_hydroparameters.run(
        project.id, project.userId, project.Point.easting, project.Point.northing,
        point_crs="EPSG:4326",
    )
    for key, value in db.project.update.call_args.kwargs["data"].items():
        setattr(project, key, value)
    project.IDF_Parameters = SimpleNamespace(**RAIN)
    project.Mod_Fliesszeit = project.Koella = project.ClarkWSL = []
    project.NAM = [SimpleNamespace(
        id=13, Annuality=SimpleNamespace(number=100), water_balance_mode="uniform",
        precipitation_factor=0.7, storm_center_mode="discharge_point", routing_method="time_values",
        readiness_to_drain=0, use_own_soil_data=False,
    )]
    return client, project, db


def test_global_nam_calculates_with_aligned_inputs_and_saves_result(nam_project, monkeypatch):
    _, project, db = nam_project
    write_soil(2)
    inputs = nam.load_global_nam_inputs(
        project.id, project.userId, project.Point.easting, project.Point.northing,
    )
    mask = np.isfinite(inputs.curve_numbers)
    assert inputs.crs.to_epsg() == 32633
    assert inputs.affine.a == pytest.approx(30)
    assert mask.sum() == 155
    assert set(inputs.curve_numbers[mask]) == {74}
    assert np.isfinite(inputs.dem[mask]).all()
    assert np.isnan(inputs.dem[~mask]).all()
    assert np.count_nonzero(inputs.travel_times > 0) == 154
    assert mask[inputs.outlet]
    assert np.isnan(inputs.travel_times[inputs.outlet])

    monkeypatch.setattr(nam, "connect_prisma_with_retry", lambda: db)
    result = nam.nam.run(
        **RAIN, x=100, curve_number=70.0, catchment_area=project.catchment_area,
        channel_length=project.channel_length, delta_h=project.delta_h, nam_id=13,
        project_id=project.id, user_id=project.userId, water_balance_mode="uniform",
        precipitation_factor=0.7, storm_center_mode="discharge_point", routing_method="time_values",
        readiness_to_drain=0, project_easting=project.Point.easting, project_northing=project.Point.northing,
        point_crs="EPSG:4326", debug=False,
    )
    assert result["pixel_area_m2"] == pytest.approx(900)
    assert result["storm_distribution"]["storm_center"] == inputs.outlet
    assert result["time_values_info"]["used_time_values"]
    assert result["HQ"] == max(result["discharge_timesteps"]) > 0
    saved = db.nam.update.call_args.kwargs["data"]["NAM_Result"]["upsert"]["create"]
    assert saved["HQ"] == result["HQ"]


@pytest.mark.parametrize("path", ["nam", "calculate_project"])
def test_global_nam_dispatch_without_swiss_prerequisites(nam_project, monkeypatch, path):
    client, project, _ = nam_project
    write_soil(2)
    dispatch = Mock(return_value=SimpleNamespace(id="nam-group"))
    monkeypatch.setattr(routes.launch_group, "delay", dispatch)
    swiss_dem = Mock()
    monkeypatch.setattr(routes.extract_dem, "si", swiss_dem)
    params = {"NAMId": 13} if path == "nam" else {}
    response = client.get(f"/discharge/{path}", params={"ProjectId": project.id, **params})
    assert response.json() == {"task_id": "nam-group"}
    assert len(dispatch.call_args.args[0]) == 4
    assert all(job.kwargs["point_crs"] == "EPSG:4326" for job in dispatch.call_args.args[0])
    swiss_dem.assert_not_called()


@pytest.mark.parametrize("problem,message", [
    ("missing_soil", "HYSOGs"),
    ("nodata_soil", "HYSOGs 0"),
    ("own_soil", "requires HYSOGs"),
    ("missing_time", "travel times"),
    ("old_geodata", "snapped NAM outlet"),
])
def test_global_nam_incomplete_inputs_block_both_paths(nam_project, monkeypatch, problem, message):
    client, project, _ = nam_project
    if problem != "missing_soil":
        write_soil(255 if problem == "nodata_soil" else 2)
    if problem == "own_soil":
        project.NAM[0].use_own_soil_data = True
    if problem == "missing_time":
        Path("data/7/demo/global_geodata/time_values.tif").unlink()
    if problem == "old_geodata":
        catchment = Path("data/7/demo/global_geodata/catchment.geojson")
        data = json.loads(catchment.read_text())
        del data["snapped_outlet"]
        catchment.write_text(json.dumps(data))
    dispatch = Mock()
    monkeypatch.setattr(routes.launch_group, "delay", dispatch)
    for path, params in (("nam", {"NAMId": 13}), ("calculate_project", {})):
        response = client.get(f"/discharge/{path}", params={"ProjectId": project.id, **params})
        assert response.status_code == 409
        assert message in response.json()["detail"]
    dispatch.assert_not_called()


@pytest.mark.parametrize("code", [11, 12, 13, 14])
def test_global_nam_uses_group_d_for_dual_soil(nam_project, code):
    _, project, _ = nam_project
    write_soil(code)
    inputs = nam.load_global_nam_inputs(
        project.id, project.userId, project.Point.easting, project.Point.northing,
    )
    assert set(inputs.curve_numbers[np.isfinite(inputs.curve_numbers)]) == {79}  # Tree cover + HSG D


@pytest.mark.parametrize("code,hsg", [(3, 3), (13, 4)])  # classes HYSOGs has over Bern
def test_swiss_soil_fallback_uses_installed_hysogs(tmp_path, monkeypatch, code, hsg):
    monkeypatch.chdir(tmp_path)
    Path("data").mkdir()
    with rasterio.open(
        "data/HYSOGs250m.tif", "w", driver="GTiff", count=1, height=48, width=48,
        dtype="uint8", crs="EPSG:4326", nodata=255,
        transform=rasterio.transform.from_origin(7.39, 46.99, 1 / 480, 1 / 480),
    ) as soil:
        soil.write(np.full(soil.shape, code, dtype="uint8"), 1)
    unknown = np.zeros((4, 4), dtype="uint8")
    grid = rasterio.transform.from_origin(2600000, 1200000, 10, 10)
    result = curvenumbers.apply_hysogs_fallback(unknown.copy(), unknown == 0, unknown.shape, grid)
    assert (result == hsg).all()


def test_global_nam_uses_cached_online_worldcover(nam_project):
    _, project, _ = nam_project
    write_soil(2)
    directory = Path("data/7/demo/global_geodata")
    with rasterio.open(directory / "isozones_cog.tif") as grid:
        profile = dict(grid.profile, dtype="uint8", nodata=0, count=1)
    with rasterio.open(directory / "worldcover_2021.tif", "w", **profile) as cover:
        cover.write(np.full(cover.shape, 10, dtype="uint8"), 1)
    Path("data/esa_worldcover_2021.vrt").unlink()  # The local VRT covers only Switzerland.
    inputs = nam.load_global_nam_inputs(
        project.id, project.userId, project.Point.easting, project.Point.northing,
    )
    assert set(inputs.curve_numbers[np.isfinite(inputs.curve_numbers)]) == {74}


def test_unavailable_global_nam_does_not_block_other_methods(nam_project, monkeypatch):
    client, project, db = nam_project  # No HYSOGs file is written.
    project.Mod_Fliesszeit = [SimpleNamespace(id=5, Annuality=SimpleNamespace(number=100), Vo20=2.5, psi=0.4)]
    dispatch = Mock(return_value=SimpleNamespace(id="project-group"))
    monkeypatch.setattr(routes.launch_group, "delay", dispatch)
    response = client.get("/discharge/calculate_project", params={"ProjectId": project.id})
    assert response.status_code == 200
    assert response.json()["task_id"] == "project-group"
    [warning] = response.json()["warnings"]
    assert warning.startswith("NAM.BE was not calculated") and "HYSOGs" in warning
    jobs = dispatch.call_args.args[0]
    assert len(jobs) == 4
    assert {job.task for job in jobs} == {routes.modifizierte_fliesszeit.name}
    stale = db.nam.update.call_args.kwargs
    assert stale["where"] == {"id": 13}
    assert stale["data"] == {
        relation: {"disconnect": True}
        for relation in ("NAM_Result", "NAM_Result_1_5", "NAM_Result_2", "NAM_Result_3", "NAM_Result_4")
    }


@pytest.mark.parametrize("method,status", [("koella", 200), ("modified_flow_time", 409)])
def test_flat_catchment_blocks_only_methods_that_need_delta_h(nam_project, monkeypatch, method, status):
    client, project, db = nam_project
    write_soil(2)
    project.delta_h = 0
    if method == "koella":
        project.Koella = [SimpleNamespace(id=6, Annuality=SimpleNamespace(number=100), Vo20=2.5, glacier_area=0)]
    else:
        project.Mod_Fliesszeit = [SimpleNamespace(id=5, Annuality=SimpleNamespace(number=100), Vo20=2.5, psi=0.4)]
    dispatch = Mock(return_value=SimpleNamespace(id="project-group"))
    monkeypatch.setattr(routes.launch_group, "delay", dispatch)
    response = client.get("/discharge/calculate_project", params={"ProjectId": project.id})
    assert response.status_code == status
    if status == 200:
        [warning] = response.json()["warnings"]
        assert "NAM.BE was not calculated" in warning and "metrics" in warning
        assert {job.task for job in dispatch.call_args.args[0]} == {routes.koella.name}
    else:
        assert "metrics" in response.json()["detail"]
        dispatch.assert_not_called()
