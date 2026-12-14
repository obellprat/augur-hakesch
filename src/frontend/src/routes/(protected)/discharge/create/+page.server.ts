import { createNewProject } from '$lib/server/project';
import { error, fail, redirect } from '@sveltejs/kit';
import type { Actions } from './$types';
import { base } from '$app/paths';
import { readProjectCoordinates, WGS84 } from '$lib/projectCoordinates';

export const actions = {
	default: async ({ request, locals }) => {
		const auth = (await locals.auth()) as { myuser?: { id: number } } | null;
		const userId = auth?.myuser?.id;
		if (!userId) error(401);
		const form = await request.formData();
		const title = form.get('title');
		const description = form.get('description');
		const point = readProjectCoordinates(form, WGS84);
		if (typeof title !== 'string' || !title.trim()) {
			return fail(400, { message: 'page.discharge.create.missingTitle' });
		}
		if (!point) {
			return fail(400, { message: 'page.discharge.overview.invalidGlobalCoordinates' });
		}

		const createdProject = await createNewProject({
			title: title,
			description: typeof description === 'string' ? description : '',
			user: { connect: { id: userId } },
			Point: {
				create: { ...point, crs: WGS84 }
			}
		});

		redirect(302, `${base}/discharge/overview/${createdProject.id}`);
	}
} satisfies Actions;
