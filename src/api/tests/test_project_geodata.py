import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import geopandas as gpd
import numpy as np
import pytest
import rasterio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from shapely.geometry import box

from calculations import discharge, worldcover
from routers import discharge as routes
from routers import file as files
from tests.test_online_terrain import synthetic_terrain


@pytest.fixture
def project_geodata(tmp_path, monkeypatch, synthetic_terrain):
    monkeypatch.chdir(tmp_path)
    project = SimpleNamespace(
        id="demo", userId=7, isozones_running=False, isozones_taskid="",
        Point=SimpleNamespace(id=1, easting=synthetic_terrain[0], northing=synthetic_terrain[1], crs="EPSG:4326"),
    )
    db = Mock()
    db.project.find_unique_or_raise.return_value = project
    db.project.find_unique.return_value = project
    db.project.find_first.return_value = project
    db.project.update_many.return_value = 1
    db.point.update_many.return_value = 1
    monkeypatch.setattr(routes, "prisma", db)
    monkeypatch.setattr(files, "prisma", db)
    monkeypatch.setattr(discharge, "connect_prisma_with_retry", lambda: db)
    monkeypatch.setattr(discharge.prepare_discharge_hydroparameters, "update_state", Mock())
    app = FastAPI()
    app.include_router(routes.router)
    app.include_router(files.router)
    app.dependency_overrides[routes.get_user] = lambda: SimpleNamespace(id=7)
    return TestClient(app), project, db


@pytest.fixture
def world_cover(project_geodata):
    land_cover = Path("data/esa_worldcover_2021.vrt")
    land_cover.parent.mkdir()
    with rasterio.open(
        land_cover, "w", driver="GTiff", count=1, height=140, width=140,
        dtype="uint8", crs="EPSG:4326",
        transform=rasterio.transform.from_bounds(12.58, 41.77, 12.64, 41.83, 140, 140),
    ) as raster:
        cover = np.full((140, 140), 40, dtype="uint8")
        cover[:, :55] = 10
        raster.write(cover, 1)


def test_global_geodata_dispatch_persists_and_serves_the_project(
    project_geodata, world_cover, monkeypatch,
):
    client, project, db = project_geodata
    dispatch = Mock()
    monkeypatch.setattr(
        worldcover, "_read_online_window", Mock(side_effect=AssertionError("Local VRT covers the catchment")),
    )
    task = discharge.prepare_discharge_hydroparameters
    monkeypatch.setattr(task, "apply_async", dispatch)
    response = client.get(
        "/discharge/prepare_discharge_hydroparameters",
        params={"ProjectId": project.id},
    )
    assert response.status_code == 200
    task_id = response.json()["task_id"]
    assert db.project.update_many.call_args.kwargs["data"] == {
        "isozones_running": True, "isozones_taskid": task_id,
    }
    request = dispatch.call_args.kwargs
    assert request["task_id"] == task_id
    metrics = task.run(*request["args"], **request["kwargs"])
    assert metrics["terrain_crs"] == "EPSG:32633"
    assert metrics["cell_area_m2"] == pytest.approx(900)
    assert metrics["snap_distance_m"] == pytest.approx(10)

    persisted = db.project.update.call_args.kwargs["data"]
    assert persisted["isozones_running"] is False
    assert persisted["catchment_area"] == pytest.approx(0.1395)
    assert persisted["delta_h"] == pytest.approx(70)
    assert persisted["cummulative_channel_length"] > 0
    assert json.loads(persisted["catchment_geojson"])["source_point"]["crs"] == "EPSG:4326"
    assert json.loads(persisted["catchment_geojson"])["snapped_outlet"] == [
        metrics["outlet_lon"], metrics["outlet_lat"],
    ]
    assert json.loads(persisted["branches_geojson"])["features"]

    output_dir = Path("data/7/demo/global_geodata")
    with rasterio.open(output_dir / "isozones_cog.tif") as isozones:
        assert isozones.crs.to_epsg() == 32633
        assert isozones.res == pytest.approx((30, 30))
        assert (isozones.read(1) > 0).any()
        assert isozones.tags(ns="IMAGE_STRUCTURE")["LAYOUT"] == "COG"
    with rasterio.open(output_dir / "time_values.tif") as travel_time:
        assert np.nanmax(travel_time.read(1)) > 0
    assert client.get("/file/isozones/demo").content == (output_dir / "isozones_cog.tif").read_bytes()


def test_global_geodata_partial_local_cover_uses_and_reuses_online_crop(
    project_geodata, world_cover, monkeypatch,
):
    _, project, _ = project_geodata
    with rasterio.open("data/esa_worldcover_2021.vrt", "r+") as local:
        cover = local.read(1)
        _, column = local.index(project.Point.easting, project.Point.northing)
        cover[:, :column] = 10
        cover[:, column:] = 40
        online = {"data": cover, "transform": local.transform, "crs": local.crs}
        local.write(np.where(cover == 10, 10, 0), 1)
    fetch = Mock(return_value=online)
    monkeypatch.setattr(worldcover, "_read_online_window", fetch)
    task = discharge.prepare_discharge_hydroparameters
    args = (project.id, 7, project.Point.easting, project.Point.northing)
    task.run(*args, point_crs="EPSG:4326")
    output_dir = Path("data/7/demo/global_geodata")
    with rasterio.open(output_dir / "worldcover_2021.tif") as cached, rasterio.open(
        output_dir / "isozones_cog.tif"
    ) as isozones:
        assert cached.crs == isozones.crs
        assert cached.transform == isozones.transform
        assert {10, 40} <= set(np.unique(cached.read(1)))
    first_crop = (output_dir / "worldcover_2021.tif").read_bytes()
    Path("data/esa_worldcover_2021.vrt").unlink()
    task.run(*args, point_crs="EPSG:4326")
    assert (output_dir / "worldcover_2021.tif").read_bytes() == first_crop
    fetch.assert_called_once()


@pytest.mark.parametrize("source_unavailable", [True, False])
def test_global_geodata_missing_cover_leaves_previous_result(
    project_geodata, monkeypatch, source_unavailable,
):
    _, project, db = project_geodata
    output_dir = Path("data/7/demo/global_geodata")
    output_dir.mkdir(parents=True)
    (output_dir / "catchment.geojson").write_text("previous")
    if source_unavailable:
        fetch = Mock(side_effect=ValueError("ESA WorldCover data is unavailable"))
        expected = "WorldCover data is unavailable"
    else:
        fetch = Mock(return_value={
            "data": np.zeros((140, 140), dtype="uint8"),
            "transform": rasterio.transform.from_bounds(12.58, 41.77, 12.64, 41.83, 140, 140),
            "crs": "EPSG:4326",
        })
        expected = "does not cover the entire catchment"
    monkeypatch.setattr(worldcover, "_read_online_window", fetch)
    with pytest.raises(ValueError, match=expected):
        discharge.prepare_discharge_hydroparameters.run(
            project.id, 7, project.Point.easting, project.Point.northing,
            point_crs="EPSG:4326",
        )
    assert (output_dir / "catchment.geojson").read_text() == "previous"
    assert db.project.update.call_args.kwargs["data"] == {"isozones_running": False}


def test_global_geodata_restores_previous_files_if_saving_fails(project_geodata, world_cover):
    _, project, db = project_geodata
    output_dir = Path("data/7/demo/global_geodata")
    output_dir.mkdir(parents=True)
    (output_dir / "catchment.geojson").write_text("previous")
    db.project.update.side_effect = [OSError("database unavailable"), None]
    with pytest.raises(OSError, match="database unavailable"):
        discharge.prepare_discharge_hydroparameters.run(
            project.id, 7, project.Point.easting, project.Point.northing,
            point_crs="EPSG:4326",
        )
    assert list(output_dir.iterdir()) == [output_dir / "catchment.geojson"]
    assert (output_dir / "catchment.geojson").read_text() == "previous"
    assert db.project.update.call_args.kwargs["data"] == {"isozones_running": False}


def test_legacy_geodata_dispatch_keeps_lv95_arguments(project_geodata, monkeypatch):
    client, project, _ = project_geodata
    project.Point = SimpleNamespace(easting=2_600_000, northing=1_200_000, crs="EPSG:2056")
    task = discharge.prepare_discharge_hydroparameters
    dispatch = Mock(return_value=SimpleNamespace(id="swiss-job"))
    monkeypatch.setattr(task, "delay", dispatch)
    response = client.get("/discharge/prepare_discharge_hydroparameters", params={"ProjectId": project.id})
    assert response.json() == {"task_id": "swiss-job", "existing_task": False}
    dispatch.assert_called_once_with(project.id, 7, 2_600_000, 1_200_000)
    assert client.get(
        "/discharge/prepare_discharge_hydroparameters",
        params={"ProjectId": project.id, "point_crs": "EPSG:4326"},
    ).status_code == 422


def test_swiss_geodata_keeps_the_local_lv95_metrics(project_geodata):
    _, project, db = project_geodata
    Path("data").mkdir()
    rows, cols = np.indices((20, 20))
    dem = (500 - rows * 2 + abs(cols - 10)).astype("float32")
    d8 = np.where(cols < 10, 3, np.where(cols > 10, 7, 5)).astype("uint8")
    d8[-1, 10] = 0
    affine = rasterio.transform.from_origin(2_600_000, 1_200_000, 5, 5)
    for name, values, nodata in (("dem", dem, -9999), ("d8", d8, 0)):
        with rasterio.open(
            f"data/{name}.tif", "w", driver="GTiff", count=1, height=20, width=20,
            dtype=values.dtype, crs="EPSG:2056", nodata=nodata, transform=affine,
        ) as raster:
            raster.write(values, 1)
    forests = gpd.GeoDataFrame(
        {"objektart": ["forest"]},
        geometry=[box(2_600_000, 1_199_900, 2_600_060, 1_200_000)],
        crs="EPSG:2056",
    )
    forests.to_file("data/ch_wald.shp")

    metrics = discharge.prepare_discharge_hydroparameters.run(
        project.id, 7, 2_600_050, 1_199_950, a_crit=30,
    )
    assert metrics == {"catchment_area_km2": pytest.approx(0.0045)}
    persisted = db.project.update.call_args.kwargs["data"]
    assert persisted["channel_length"] == pytest.approx(90)
    assert persisted["cummulative_channel_length"] == pytest.approx(40)
    assert persisted["delta_h"] == pytest.approx(27)
    with rasterio.open("data/7/demo/isozones_cog.tif") as raster:
        assert raster.crs.to_epsg() == 2056
        assert raster.res == pytest.approx((5, 5))
        assert raster.tags(ns="IMAGE_STRUCTURE")["LAYOUT"] == "COG"


def test_global_geodata_queue_failure_releases_the_reservation(project_geodata, monkeypatch):
    client, project, db = project_geodata
    project.Point.crs = "EPSG:2056"
    task = discharge.prepare_discharge_hydroparameters
    monkeypatch.setattr(task, "apply_async", Mock(side_effect=OSError("broker unavailable")))
    response = client.get(
        "/discharge/prepare_discharge_hydroparameters",
        params={"ProjectId": project.id, "point_crs": "EPSG:4326"},
    )
    assert response.status_code == 503
    assert db.point.update_many.call_args.kwargs["data"] == {"crs": "EPSG:4326"}
    reservation, rollback = db.project.update_many.call_args_list
    task_id = reservation.kwargs["data"]["isozones_taskid"]
    assert rollback.kwargs["where"]["isozones_taskid"] == task_id
    assert rollback.kwargs["data"] == {"isozones_running": False, "isozones_taskid": ""}


@pytest.mark.parametrize(
    "route,params",
    [
        ("modifizierte_fliesszeit", {"ModFliesszeitId": 1}),
        ("koella", {"KoellaId": 1}),
        ("clark-wsl", {"ClarkWSLId": 1}),
        ("nam", {"NAMId": 1}),
        ("get_curve_numbers", {}),
        ("extract_dem", {}),
    ],
)
def test_fresh_global_project_cannot_start_unsupported_or_unprepared_jobs(project_geodata, route, params):
    client, project, _ = project_geodata
    project.catchment_geojson = ""
    response = client.get(f"/discharge/{route}", params={"ProjectId": project.id, **params})
    assert response.status_code == 409


def test_global_scalar_jobs_reject_geodata_for_an_old_point(project_geodata):
    client, project, _ = project_geodata
    output_dir = Path("data/7/demo/global_geodata")
    output_dir.mkdir(parents=True)
    project.catchment_geojson = json.dumps({
        "source_point": {"easting": 12.5, "northing": 41.9, "crs": "EPSG:4326"},
    })
    (output_dir / "catchment.geojson").write_text(project.catchment_geojson)
    response = client.get(
        "/discharge/koella", params={"ProjectId": project.id, "KoellaId": 1},
    )
    assert response.status_code == 409
    assert "current project point" in response.json()["detail"]


def test_global_scalar_jobs_dispatch_the_stored_coordinates_and_metric_inputs(project_geodata, monkeypatch):
    client, project, _ = project_geodata
    output_dir = Path("data/7/demo/global_geodata")
    output_dir.mkdir(parents=True)
    project.catchment_geojson = json.dumps({
        "source_point": {
            "easting": project.Point.easting, "northing": project.Point.northing, "crs": "EPSG:4326",
        },
    })
    (output_dir / "catchment.geojson").write_text(project.catchment_geojson)
    project.catchment_area = 0.9
    project.channel_length = 2143
    project.cummulative_channel_length = 3100
    project.delta_h = 342
    project.IDF_Parameters = SimpleNamespace(
        P_low_1h=48, P_high_1h=62, P_low_24h=106, P_high_24h=128, rp_low=30, rp_high=100,
    )
    period = SimpleNamespace(number=100)
    project.Mod_Fliesszeit = [SimpleNamespace(id=1, Annuality=period, Vo20=35, psi=0.15)]
    project.Koella = [SimpleNamespace(id=2, Annuality=period, Vo20=35, glacier_area=0)]
    group = Mock(return_value=Mock(apply_async=Mock(return_value=Mock(id="group"))))
    monkeypatch.setattr(routes, "group", group)

    for endpoint, key, calculation_id in (
        ("modifizierte_fliesszeit", "ModFliesszeitId", 1), ("koella", "KoellaId", 2),
    ):
        response = client.get(f"/discharge/{endpoint}", params={"ProjectId": project.id, key: calculation_id})
        assert response.json()["task_id"] == "group"
        tasks = group.call_args.args[0]
        assert len(tasks) == 4
        current = tasks[0]
        assert current.kwargs["point_crs"] == "EPSG:4326"
        assert current.kwargs["project_easting"] == project.Point.easting
        assert current.kwargs["project_northing"] == project.Point.northing
        if endpoint == "modifizierte_fliesszeit":
            assert current.args[8:12] == (2143, 342, 0.15, 0.9)
        else:
            assert current.args[8:11] == (3.1, 0.9, 0)
