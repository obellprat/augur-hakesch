import { getProjectById, deleteProject } from '$lib/server/project';
import { redirectIfDischargeMigrated } from '$lib/server/dischargeMigration';
import { prisma } from '$lib/prisma';
import { readProjectCoordinates, WGS84 } from '$lib/projectCoordinates';
import { error } from '@sveltejs/kit';
import { fail, redirect } from '@sveltejs/kit';
import type { Actions } from './$types';
import { base } from '$app/paths';
import { browser } from '$app/environment';
import { page } from '$app/state';

export const load = async ({ params }) => {
	redirectIfDischargeMigrated();

	if (browser) {
		if (!page.data.session?.user?.name) {
			redirect(303, `./login?redirect_url=` + page.url.href + '/discharge');
		}
	}

	const { id } = params;
	const project = await getProjectById(id);

	if (!project) {
		error(404, 'Project not found');
	}

	return {
		project
	};
};

export const actions = {
	update: async ({ request, params, locals }) => {
		const auth = (await locals.auth()) as { myuser?: { id: number } } | null;
		const userId = auth?.myuser?.id;
		if (!userId) error(401);
		const where = { id: params.id, userId };
		const project = await prisma.project.findUnique({ where, include: { Point: true } });
		if (!project) error(404, 'Project not found');

		const form = await request.formData();
		const title = form.get('title');
		const description = form.get('description');
		const point = readProjectCoordinates(form, project.Point.crs);
		if (typeof title !== 'string' || !title.trim()) {
			return fail(400, { message: 'page.discharge.create.missingTitle' });
		}
		if (!point) {
			return fail(400, {
				message:
					project.Point.crs === WGS84
						? 'page.discharge.overview.invalidGlobalCoordinates'
						: 'page.discharge.overview.invalidRegionMessage'
			});
		}
		const moved =
			point.easting !== project.Point.easting || point.northing !== project.Point.northing;
		if (moved && project.isozones_running) {
			return fail(409, { message: 'page.discharge.overview.isozonesRunning' });
		}
		await prisma.project.update({
			where,
			data: {
				title,
				description: typeof description === 'string' ? description : '',
				Point: { update: point }
			}
		});
	},
	delete: async ({ request }) => {
		const formData = Object.fromEntries(await request.formData());
		const { id, userid } = formData as unknown as {
			id: string | undefined;
			userid: string;
		};
		await deleteProject(id!, parseInt(userid));
		redirect(302, `${base}/discharge`);
	}
} satisfies Actions;
