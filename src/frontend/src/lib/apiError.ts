/** Builds an Error from FastAPI's `detail`, so the error modal says why a request was refused. */
export async function apiError(response: Response): Promise<Error> {
	const body = await response.json().catch(() => null);
	const detail = body?.detail;
	return new Error(
		typeof detail === 'string' && detail ? detail : `API returned status ${response.status}`
	);
}
