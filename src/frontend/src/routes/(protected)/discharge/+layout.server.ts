import type { LayoutServerLoad } from './$types';
import { getAllProjects } from '$lib/server/project';
import { redirect } from '@sveltejs/kit';
import { base } from '$app/paths';

export const load: LayoutServerLoad = async (events) => {
	const session = await events.locals.auth();
	const userId = (session as { myuser?: { id: number } } | null)?.myuser?.id;
	if (session && userId) {
		const projects = await getAllProjects(userId);

		return {
			session,
			userId,
			projects
		};
	}
	const redirectUrl = events.url.pathname + events.url.search;
	redirect(303, `${base}/login?${new URLSearchParams({ redirect_url: redirectUrl })}`);
};
