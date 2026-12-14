export const WGS84 = 'EPSG:4326';
export const LV95 = 'EPSG:2056';

export function isGlobalTerrainPoint(longitude: number, latitude: number): boolean {
	return longitude >= -180 && longitude <= 180 && latitude >= -80 && latitude <= 84;
}

export function readProjectCoordinates(form: FormData, crs: string) {
	const x = form.get('easting');
	const y = form.get('northing');
	if (typeof x !== 'string' || typeof y !== 'string' || !x.trim() || !y.trim()) return null;

	const easting = Number(x);
	const northing = Number(y);
	if (crs === WGS84 && isGlobalTerrainPoint(easting, northing)) return { easting, northing };
	if (crs === LV95 && Number.isFinite(easting) && Number.isFinite(northing)) {
		return { easting, northing };
	}
	return null;
}
