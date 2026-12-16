import {
	deleteProjects,
	getProjectById,
	handleMissingProjectRecord,
	requireProjectUser
} from '$lib/server/project';
import { prisma } from '$lib/prisma';
import { readProjectCoordinates, WGS84 } from '$lib/projectCoordinates';
import { error, fail, redirect } from '@sveltejs/kit';
import type { Actions, PageServerLoad } from './$types';
import { base } from '$app/paths';
export const load: PageServerLoad = async ({ params, parent }) => {
	const { userId } = await parent();
	const project = await getProjectById(params.id, userId);

	if (!project) {
		error(404, 'Project not found');
	}

	return {
		project
	};
};

export const actions = {
	update: async ({ request, params, locals }) => {
		const userId = await requireProjectUser(locals);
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
		const sharedPoint =
			moved &&
			(await prisma.project.findFirst({
				where: { pointId: project.pointId, id: { not: project.id } },
				select: { id: true }
			}));
		try {
			await prisma.project.update({
				where,
				data: {
					title,
					description: typeof description === 'string' ? description : '',
					Point: moved
						? sharedPoint
							? { create: { ...point, crs: project.Point.crs } }
							: {
									update: {
										where: { id: project.pointId, Project: { every: { id: project.id } } },
										data: point
									}
								}
						: undefined
				}
			});
		} catch (cause) {
			handleMissingProjectRecord(cause);
		}
	},
	delete: async ({ params, locals }) => {
		const userId = await requireProjectUser(locals);
		await deleteProjects([params.id], userId);
		redirect(302, `${base}/discharge`);
	}
} satisfies Actions;
