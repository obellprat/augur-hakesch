from contextlib import ExitStack
from math import ceil, floor
from shutil import copyfile

import numpy as np
import rasterio
from rasterio.errors import RasterioError
from rasterio.merge import merge

from calculations.curvenumbers import (
    ESA_WORLDCOVER_CLASSES, load_local_esa_worldcover, reproject_raster_data_to_target,
)

_BASE_URL = "https://esa-worldcover.s3.eu-central-1.amazonaws.com/v200/2021/map"
_RESOLUTION = 1 / 12000
_WGS84 = rasterio.crs.CRS.from_epsg(4326)
_CACHE_NAME = "worldcover_2021.tif"


def _tile_names(bounds):
    west, south, east, north = bounds
    for lat in range(3 * floor(south / 3), 3 * ceil(north / 3), 3):
        for lon in range(3 * floor(west / 3), 3 * ceil(east / 3), 3):
            yield f"{'N' if lat >= 0 else 'S'}{abs(lat):02}{'E' if lon >= 0 else 'W'}{abs(lon):03}"


def _read_online_window(bounds):
    west, south, east, north = bounds
    padding = 2 * _RESOLUTION
    window = (
        max(-180, west - padding), max(-90, south - padding),
        min(180, east + padding), min(90, north + padding),
    )
    with rasterio.Env(
        GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
        CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif",
        GDAL_HTTP_MULTIRANGE="SERIAL",
        GDAL_HTTP_CONNECTTIMEOUT="5",
        GDAL_HTTP_TIMEOUT="20",
        GDAL_HTTP_MAX_RETRY="1",
        GDAL_HTTP_RETRY_DELAY="1",
    ), ExitStack() as stack:
        tiles = []
        for name in _tile_names(window):
            url = f"{_BASE_URL}/ESA_WorldCover_10m_2021_v200_{name}_Map.tif"
            try:
                tile = stack.enter_context(rasterio.open(f"/vsicurl/{url}"))
            except RasterioError as error:
                raise ValueError(f"ESA WorldCover data is unavailable: cannot open tile {name}: {error}") from error
            if tile.crs != _WGS84:
                raise ValueError(f"ESA WorldCover tile {name} must use EPSG:4326")
            tiles.append(tile)
        try:
            data, transform = merge(
                tiles, bounds=window, indexes=[1], res=_RESOLUTION,
                nodata=0, dtype="uint8", target_aligned_pixels=True,
            )
        except RasterioError as error:
            raise ValueError(f"ESA WorldCover data is unavailable: cannot read the catchment: {error}") from error
    return {"data": data[0], "transform": transform, "crs": _WGS84}


def load_geodata_worldcover(bounds, mask, transform, crs, previous, result):
    """Align real WorldCover data to the routing grid and reuse a completed project's crop."""
    codes = tuple(ESA_WORLDCOVER_CLASSES)
    cached = previous / _CACHE_NAME
    if cached.is_file():
        try:
            with rasterio.open(cached) as raster:
                if (raster.crs, raster.transform, raster.shape) == (crs, transform, mask.shape):
                    cover = raster.read(1)
                    if np.isin(cover[mask], codes).all():
                        copyfile(cached, result / _CACHE_NAME)
                        return cover
        except RasterioError:
            pass

    local = load_local_esa_worldcover(bounds)
    if local is not None:
        cover = reproject_raster_data_to_target(
            local["data"], local["transform"], local["crs"], mask.shape, transform, crs,
        )
        if np.isin(cover[mask], codes).all():
            return cover

    online = _read_online_window(bounds)
    cover = reproject_raster_data_to_target(
        online["data"], online["transform"], online["crs"], mask.shape, transform, crs,
    )
    if not np.isin(cover[mask], codes).all():
        raise ValueError("ESA WorldCover 2021 does not cover the entire catchment")

    with rasterio.open(
        result / _CACHE_NAME, "w", driver="GTiff", count=1, dtype="uint8", nodata=0,
        height=mask.shape[0], width=mask.shape[1], transform=transform, crs=crs, compress="deflate",
    ) as raster:
        raster.write(cover, 1)
    return cover
