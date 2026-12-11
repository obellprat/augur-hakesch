import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
import rasterio
from rasterio.transform import Affine

from calculations import discharge
from routers import discharge as routes
from tests.test_online_terrain import synthetic_terrain
from tests.test_project_geodata import project_geodata


def _isozones(path, values, crs, transform):
    array = np.array(values, dtype="uint8")
    path.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(
        path, "w", driver="GTiff", count=1, width=array.shape[1], height=array.shape[0],
        dtype=array.dtype, crs=crs, transform=transform, nodata=0,
    ) as raster:
        raster.write(array, 1)


def _calculate(project_id, **kwargs):
    return discharge.clark_wsl_modified.run(
        48, 62, 106, 128, 30, 100, {"Atyp 2": {"WSV": 20}}, 100,
        [{"typ": "Atyp 2", "pct": 100}], 11, project_id, 7, **kwargs,
    )


def test_global_clark_uses_affine_area_and_excludes_nodata(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = Mock()
    monkeypatch.setattr(discharge, "connect_prisma_with_retry", lambda: db)
    # A skewed metric cell has area abs(30 * -20 - 4 * 5) = 620 m².
    transform = Affine(30, 4, 300_000, 5, -20, 4_630_000)
    _isozones(Path("data/7/rome/global_geodata/isozones_cog.tif"),
              [[0, 1, 2, 0], [0, 1, 2, 0]], "EPSG:32633", transform)
    _isozones(Path("data/7/reference/isozones_cog.tif"),
              [[1, 2], [1, 2]], "EPSG:2056", Affine(5, 0, 2_600_000, 0, -5, 1_200_000))

    expected = _calculate("reference", pixel_area_m2=620)
    actual = _calculate("rome", point_crs="EPSG:4326", pixel_area_m2=25)
    assert actual["Tc"] == expected["Tc"] == 30
    assert max(actual["Q"]) > 0
    assert actual["Q"] == pytest.approx(expected["Q"])
    assert db.clarkwsl.update.call_args.kwargs["data"]["ClarkWSL_Result"]["upsert"]["create"]["Q"] == max(actual["Q"])


@pytest.mark.parametrize("crs,values,error", [
    ("EPSG:4326", [[1, 2]], "projected CRS in metres"),
    ("EPSG:32633", [[0, 0]], "no valid isozones"),
])
def test_global_clark_rejects_invalid_raster_before_saving(tmp_path, monkeypatch, crs, values, error):
    monkeypatch.chdir(tmp_path)
    connect = Mock()
    monkeypatch.setattr(discharge, "connect_prisma_with_retry", connect)
    _isozones(Path("data/7/rome/global_geodata/isozones_cog.tif"),
              values, crs, Affine(30, 0, 300_000, 0, -30, 4_630_000))
    with pytest.raises(ValueError, match=error):
        _calculate("rome", point_crs="EPSG:4326")
    connect.assert_not_called()


@pytest.mark.parametrize("raster_exists,expected", [(False, "isozones"), (True, "fractions")])
def test_global_clark_blocks_dispatch_with_missing_inputs(project_geodata, monkeypatch, raster_exists, expected):
    client, project, _ = project_geodata
    project.catchment_area = 0.9
    project.catchment_geojson = json.dumps({
        "source_point": {
            "easting": project.Point.easting, "northing": project.Point.northing, "crs": "EPSG:4326",
        }
    })
    output = Path("data/7/demo/global_geodata")
    output.mkdir(parents=True)
    (output / "catchment.geojson").write_text(project.catchment_geojson)
    if raster_exists:
        _isozones(output / "isozones_cog.tif", [[1, 2]], "EPSG:32633",
                  Affine(30, 0, 300_000, 0, -30, 4_630_000))
    project.ClarkWSL = [SimpleNamespace(id=1, Fractions=[])]
    group = Mock()
    monkeypatch.setattr(routes, "group", group)

    response = client.get("/discharge/clark-wsl", params={"ProjectId": project.id, "ClarkWSLId": 1})
    assert response.status_code == 409
    assert expected in response.json()["detail"]
    group.assert_not_called()
