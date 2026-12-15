/** An error the AUGUR service explained, so the service was reached and its reason is shown as is. */
export class ApiResponseError extends Error {}

/** Builds an Error from FastAPI's `detail`, so the error modal says why a request was refused. */
export async function apiError(response: Response): Promise<Error> {
	const body = await response.json().catch(() => null);
	const detail = body?.detail;
	return typeof detail === 'string' && detail
		? new ApiResponseError(detail)
		: new Error(`API returned status ${response.status}`);
}

/** The modal text: the service's own reason, or `unreachable` (with any technical detail) when it gave none. */
export function apiErrorText(error: unknown, unreachable: string): string {
	if (error instanceof ApiResponseError && error.message) {
		return error.message;
	}
	const detail = error instanceof Error ? error.message : '';
	return detail ? `${unreachable} (${detail})` : unreachable;
}
