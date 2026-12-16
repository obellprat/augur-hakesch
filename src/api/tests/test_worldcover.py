import numpy as np
import pytest
import rasterio

from calculations import worldcover


def test_reads_only_a_buffered_window_across_tile_boundary(tmp_path, monkeypatch):
    pixel = worldcover._RESOLUTION
    for name, west, cover in (("S03W003", -100 * pixel, 10), ("S03E000", 0, 40)):
        with rasterio.open(
            tmp_path / f"{name}.tif", "w", driver="GTiff", count=1,
            height=100, width=100, dtype="uint8", nodata=0, crs="EPSG:4326",
            transform=rasterio.transform.from_origin(west, 0, pixel, pixel),
        ) as raster:
            raster.write(np.full((100, 100), cover, dtype="uint8"), 1)

    original_open = rasterio.open
    requests = []

    def open_tile(path):
        assert path.startswith("/vsicurl/https://esa-worldcover.s3.eu-central-1.amazonaws.com/")
        name = path.split("_")[-2]
        requests.append(name)
        return original_open(tmp_path / f"{name}.tif")

    monkeypatch.setattr(rasterio, "open", open_tile)
    window = worldcover._read_online_window((-2 * pixel, -9 * pixel, 2 * pixel, -5 * pixel))
    assert requests == ["S03W003", "S03E000"]
    assert window["crs"].to_epsg() == 4326
    assert window["data"].shape == (8, 8)
    assert (window["data"][:, :4] == 10).all()
    assert (window["data"][:, 4:] == 40).all()


def test_unavailable_tile_reports_tile_name_and_source_error(monkeypatch):
    def fail_to_open(_):
        raise rasterio.errors.RasterioIOError("HTTP response code: 503")

    monkeypatch.setattr(rasterio, "open", fail_to_open)
    with pytest.raises(ValueError, match="cannot open tile N45E006: HTTP response code: 503"):
        worldcover._read_online_window((7.88, 46.99, 7.89, 47.0))
