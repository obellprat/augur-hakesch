import json
import os

import elevation
import numpy as np
import pytest
import rasterio
from rasterio.features import geometry_mask
from rasterio.warp import transform, transform_geom
from shapely.geometry import Point, shape
from shapely.ops import unary_union

from calculations import terrain


@pytest.fixture
def synthetic_terrain(monkeypatch):
    # 154 cells drain from the rectangular valley into one gap in its rim.
    dem = np.zeros((41, 41), dtype="float32")
    dem[7:23, 14:27] = 300
    rows, cols = np.indices((14, 11))
    dem[8:22, 15:26] = 200 - 2 * rows + 4 * abs(cols - 5)
    dem[22, 20] = 150
    affine = rasterio.transform.from_origin(300_000, 4_630_000, 30, 30)

    def clip(bounds, output, **kwargs):
        with rasterio.open(
            output, "w", driver="GTiff", count=1, height=41, width=41,
            dtype="float32", crs="EPSG:32633", nodata=-9999, transform=affine,
        ) as raster:
            raster.write(dem, 1)

    monkeypatch.setattr(elevation, "clip", clip)
    lon, lat = transform("EPSG:32633", "EPSG:4326", [300_606], [4_629_332])
    return lon[0], lat[0]


def test_offline_terrain_delineates_the_known_valley(tmp_path, synthetic_terrain):
    output = tmp_path / "terrain"
    metrics = terrain.prepare_online_terrain(*synthetic_terrain, output)

    with rasterio.open(output / "dem.tif") as dem, rasterio.open(output / "d8.tif") as d8:
        assert dem.crs.to_epsg() == 32633
        assert dem.crs.linear_units == "metre"
        assert dem.res == pytest.approx((30, 30))
        assert (d8.crs, d8.transform, d8.shape) == (dem.crs, dem.transform, dem.shape)
        assert d8.read(1)[22, 20] == 5  # south through the gap
        features = json.loads((output / "catchment.geojson").read_text())["features"]
        polygons = [
            transform_geom("EPSG:4326", dem.crs, feature["geometry"])
            for feature in features
        ]
        actual = geometry_mask(polygons, dem.shape, dem.transform, invert=True)
        expected = np.zeros(dem.shape, dtype=bool)
        expected[8:22, 15:26] = True
        expected[22, 20] = True
        np.testing.assert_array_equal(actual, expected)

    assert metrics["catchment_area_km2"] == pytest.approx(0.1395)
    assert metrics["channel_length_m"] == pytest.approx(420)
    assert metrics["delta_h_m"] == pytest.approx(70)
    assert metrics["cell_area_m2"] == pytest.approx(900)
    assert metrics["snap_distance_m"] == pytest.approx(10)


def test_online_terrain_rejects_missing_dem_data(tmp_path, monkeypatch):
    def clip(bounds, output, **kwargs):
        west, south, east, north = bounds
        with rasterio.open(
            output, "w", driver="GTiff", count=1, height=40, width=40,
            dtype="float32", crs="EPSG:4326", nodata=-9999,
            transform=rasterio.transform.from_bounds(west, south, east, north, 40, 40),
        ) as raster:
            raster.write(np.full((40, 40), -9999, dtype="float32"), 1)

    monkeypatch.setattr(elevation, "clip", clip)
    output = tmp_path / "terrain"
    with pytest.raises(ValueError, match="no DEM data at the outlet"):
        terrain.prepare_online_terrain(12.7085, 41.8143, output)
    assert not output.exists()


def test_online_terrain_rejects_a_catchment_cut_off_by_the_dem(tmp_path, monkeypatch):
    def clip(bounds, output, **kwargs):
        xs, ys = transform("EPSG:4326", "EPSG:32633", [12.7085], [41.8143])
        rows, cols = np.indices((31, 31))
        dem = (1000 - 2 * rows + 5 * abs(cols - 15)).astype("float32")
        with rasterio.open(
            output, "w", driver="GTiff", count=1, height=31, width=31,
            dtype="float32", crs="EPSG:32633", nodata=-9999,
            transform=rasterio.transform.from_origin(xs[0] - 450, ys[0] + 450, 30, 30),
        ) as raster:
            raster.write(dem, 1)

    monkeypatch.setattr(elevation, "clip", clip)
    output = tmp_path / "terrain"
    with pytest.raises(ValueError, match="Catchment reaches the edge"):
        terrain.prepare_online_terrain(12.7085, 41.8143, output)
    assert not output.exists()


@pytest.mark.skipif(
    os.getenv("AUGUR_TEST_ONLINE_DEM") != "1",
    reason="downloads public elevation tiles for the Rome smoke test",
)
def test_online_terrain_near_rome(tmp_path, monkeypatch):
    monkeypatch.setenv("EIO_CACHE_DIR", str(tmp_path / "elevation-cache"))
    output = tmp_path / "terrain"
    metrics = terrain.prepare_online_terrain(12.7085, 41.8143, output)

    with rasterio.open(output / "dem.tif") as dem, rasterio.open(output / "d8.tif") as d8:
        assert dem.crs.to_epsg() == 32633
        assert dem.crs.linear_units == "metre"
        assert 15 < dem.res[0] < 45
        assert dem.res[0] == pytest.approx(dem.res[1])
        assert (d8.crs, d8.transform, d8.shape) == (dem.crs, dem.transform, dem.shape)
        directions = set(np.unique(d8.read(1)))
        assert directions <= {0, 1, 2, 3, 4, 5, 6, 7, 8}
        assert len(directions - {0}) > 4
        outlet_x, outlet_y = transform(
            "EPSG:4326", dem.crs, [metrics["outlet_lon"]], [metrics["outlet_lat"]]
        )
        outlet = Point(outlet_x[0], outlet_y[0])
        input_x, input_y = transform("EPSG:4326", dem.crs, [12.7085], [41.8143])
        assert outlet.distance(Point(input_x[0], input_y[0])) < 250
        features = json.loads((output / "catchment.geojson").read_text())["features"]
        catchment = unary_union([
            shape(transform_geom("EPSG:4326", dem.crs, feature["geometry"]))
            for feature in features
        ])
        assert catchment.is_valid
        assert catchment.distance(outlet) < 0.01
        assert catchment.area / 1_000_000 == pytest.approx(
            metrics["catchment_area_km2"], rel=0.001
        )
        assert 0.075 < metrics["catchment_area_km2"] < 20
        assert 100 < metrics["channel_length_m"] < 10_000
        steps = metrics["channel_length_m"] / dem.res[0]
        assert steps == pytest.approx(round(steps))
        mask = geometry_mask([catchment], dem.shape, dem.transform, invert=True)
        assert metrics["delta_h_m"] == pytest.approx(np.ptp(dem.read(1)[mask]))
        assert metrics["delta_h_m"] > 0
        print(f"Rome CRS={dem.crs} cell={dem.res[0]:.2f} m D8={sorted(directions)} {metrics}")
