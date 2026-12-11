import json
from dataclasses import dataclass
from math import hypot
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import rasterio
from pysheds.grid import Grid
from pysheds.view import Raster
from rasterio.crs import CRS
from rasterio.warp import (
    Resampling,
    calculate_default_transform,
    reproject,
    transform,
    transform_bounds,
    transform_geom,
)
from scipy.ndimage import binary_dilation


D8_DIRECTIONS = (1, 2, 3, 4, 5, 6, 7, 8)


def delineate_catchment(grid, fdir, channel_mask, x, y, dirmap):
    x_snap, y_snap = grid.snap_to_mask(channel_mask, (x, y))
    catchment = grid.catchment(
        x=x_snap, y=y_snap, fdir=fdir, dirmap=dirmap, xytype="coordinate"
    )
    return x_snap, y_snap, catchment


@dataclass
class OnlineTerrain:
    grid: Grid
    dem: Raster
    fdir: Raster
    accumulation: Raster
    channels: np.ndarray
    catchment: Raster
    outlet_x: float
    outlet_y: float
    crs: CRS
    metrics: dict[str, float]


def build_online_terrain(
    longitude: float, latitude: float, output_dir: Path, *, contributing_area_m2: float = 75_000
) -> OnlineTerrain:
    import elevation

    if not -180 <= longitude <= 180 or not -80 <= latitude <= 84:
        raise ValueError("Outlet must be a WGS84 coordinate within UTM coverage")

    zone = min(60, int((longitude + 180) // 6) + 1)
    crs = CRS.from_epsg((32600 if latitude >= 0 else 32700) + zone)
    xs, ys = transform("EPSG:4326", crs, [longitude], [latitude])
    x, y = xs[0], ys[0]
    half_window_m = 12_000
    bounds = transform_bounds(
        crs, "EPSG:4326", x - half_window_m, y - half_window_m,
        x + half_window_m, y + half_window_m,
    )
    if bounds[0] >= bounds[2]:
        raise ValueError("DEM windows crossing the antimeridian are not supported")

    dem_path = output_dir / "dem.tif"
    with TemporaryDirectory(dir=output_dir) as work:
        raw_path = Path(work) / "source.tif"
        elevation.clip(bounds, output=raw_path, product="MAPZEN")
        with rasterio.open(raw_path) as source:
            affine, width, height = calculate_default_transform(
                source.crs, crs, source.width, source.height, *source.bounds
            )
            with rasterio.open(
                dem_path, "w", driver="GTiff", count=1, width=width, height=height,
                dtype="float32", crs=crs, transform=affine, nodata=np.nan,
            ) as projected:
                reproject(
                    rasterio.band(source, 1), rasterio.band(projected, 1),
                    resampling=Resampling.bilinear,
                )
                row, col = projected.index(x, y)

    grid = Grid.from_raster(str(dem_path))
    dem = grid.read_raster(str(dem_path))
    valid = np.isfinite(dem)
    if not (0 <= row < height and 0 <= col < width and valid[row, col]):
        raise ValueError("Online terrain has no DEM data at the outlet")

    conditioned = grid.resolve_flats(grid.fill_depressions(grid.fill_pits(dem)))
    fdir = grid.flowdir(
        conditioned, dirmap=D8_DIRECTIONS, flats=0, pits=0, nodata_out=0
    )
    acc = grid.accumulation(fdir, dirmap=D8_DIRECTIONS)
    cell_area_m2 = abs(affine.a * affine.e)
    # Preserve the contributing area of 3,000 Swiss 5 m cells.
    channels = (acc > contributing_area_m2 / cell_area_m2) & valid
    if not channels.any():
        raise ValueError("No drainage cell meets the existing contributing area threshold")
    x_snap, y_snap, catchment = delineate_catchment(
        grid, fdir, channels, x, y, D8_DIRECTIONS
    )
    mask = np.asarray(catchment, dtype=bool)
    # PySheds excludes the outermost cells when delineating, so check the next row in too.
    if (
        mask[:2, :].any() or mask[-2:, :].any()
        or mask[:, :2].any() or mask[:, -2:].any()
        or (mask & binary_dilation(~valid, structure=np.ones((3, 3)))).any()
    ):
        raise ValueError("Catchment reaches the edge of available DEM data")

    distance = grid.distance_to_outlet(
        x=x_snap, y=y_snap, fdir=fdir, dirmap=D8_DIRECTIONS, xytype="coordinate"
    )
    outlet_lon, outlet_lat = transform(crs, "EPSG:4326", [x_snap], [y_snap])
    elevations = np.asarray(dem)[mask]
    metrics = {
        "outlet_lon": outlet_lon[0],
        "outlet_lat": outlet_lat[0],
        "cell_size_m": float(abs(affine.a)),
        "cell_area_m2": float(cell_area_m2),
        "snap_distance_m": hypot(x - x_snap, y - y_snap),
        "catchment_area_km2": float(np.count_nonzero(mask) * cell_area_m2 / 1_000_000),
        "channel_length_m": float(np.nanmax(np.asarray(distance)[mask]) * abs(affine.a)),
        "delta_h_m": float(np.ptp(elevations)),
    }
    return OnlineTerrain(grid, dem, fdir, acc, channels, catchment, x_snap, y_snap, crs, metrics)


def write_online_terrain(terrain: OnlineTerrain, output_dir: Path) -> None:
    mask = np.asarray(terrain.catchment, dtype=bool)
    terrain.grid.to_raster(terrain.fdir, str(output_dir / "d8.tif"), dtype="uint8")
    features = [
        {"type": "Feature", "geometry": transform_geom(terrain.crs, "EPSG:4326", polygon),
         "properties": {"LABEL": 1}}
        for polygon, _ in terrain.grid.polygonize(terrain.catchment, mask=mask, dtype="uint8")
    ]
    (output_dir / "catchment.geojson").write_text(
        json.dumps({"type": "FeatureCollection", "features": features})
    )


def prepare_online_terrain(longitude: float, latitude: float, output_dir: Path) -> dict[str, float]:
    """Write metric DEM/D8 rasters and a WGS84 catchment to a new directory."""
    if output_dir.exists():
        raise FileExistsError(output_dir)
    with TemporaryDirectory(prefix=".terrain-", dir=output_dir.parent) as work:
        result_dir = Path(work) / "result"
        result_dir.mkdir()
        terrain = build_online_terrain(longitude, latitude, result_dir)
        write_online_terrain(terrain, result_dir)
        result_dir.rename(output_dir)
        return terrain.metrics


def global_geodata_dir(user_id: int, project_id: str) -> Path:
    return Path("data") / str(user_id) / project_id / "global_geodata"
