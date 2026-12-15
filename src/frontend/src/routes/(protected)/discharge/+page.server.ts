import type { PageServerLoad, Actions } from './$types';
import { deleteProjects, requireProjectUser } from '$lib/server/project';
import { fail, redirect } from '@sveltejs/kit';
import { base } from '$app/paths';

export const load: PageServerLoad = ({ parent }) => parent();

export const actions = {
	delete: async ({ request, locals }) => {
		const userId = await requireProjectUser(locals);
		const ids = (await request.formData()).getAll('ids[]');
		if (ids.length === 0 || !ids.every((id) => typeof id === 'string')) {
			return fail(400, { message: 'Missing required fields' });
		}

		await deleteProjects(ids, userId);
		redirect(302, `${base}/discharge`);
	}
} satisfies Actions;
