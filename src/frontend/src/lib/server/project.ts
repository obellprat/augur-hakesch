import { Prisma, type ZoneParameter } from '../../../prisma/src/generated/prisma/client';
import { prisma } from '$lib/prisma';
import { error } from '@sveltejs/kit';

export async function requireProjectUser(locals: App.Locals) {
	const session = (await locals.auth()) as { myuser?: { id: number } } | null;
	const userId = session?.myuser?.id;
	if (!userId) error(403, 'Sign in to access projects');
	return userId;
}

export function handleMissingProjectRecord(cause: unknown): never {
	if (
		cause instanceof Prisma.PrismaClientKnownRequestError &&
		['P2017', 'P2018', 'P2025'].includes(cause.code)
	) {
		error(404, 'Project or calculation record not found');
	}
	throw cause;
}

const createNewProject = async (project: Prisma.ProjectCreateInput) => {
	// Get all annualities (2.3, 20, 100)
	const annualities = await prisma.Annualities.findMany({
		where: {
			number: {
				in: [30, 100, 300]
			}
		}
	});

	// If annualities don't exist, create them
	if (annualities.length === 0) {
		await prisma.Annualities.createMany({
			data: [
				{ number: 30, description: 'HQ 30' },
				{ number: 100, description: 'HQ 100' },
				{ number: 300, description: 'HQ 300' }
			],
			skipDuplicates: true
		});
		// Fetch again after creation
		const newAnnualities = await prisma.Annualities.findMany({
			where: {
				number: {
					in: [30, 100, 300]
				}
			}
		});
		annualities.push(...newAnnualities);
	}

	// Create the project with default scenarios for all hydrological calculations
	// Each scenario consists of 3 entries (one per annuality)
	const createdProject = await prisma.project.create({
		data: {
			...project,
			// Create Mod. Fliesszeitverfahren for all 3 annualities (1 scenario)
			Mod_Fliesszeit: {
				create: annualities.map((annuality: { id: number }) => ({
					x: annuality.id,
					Vo20: 0,
					psi: 0
				}))
			},
			// Create Koella for all 3 annualities (1 scenario)
			Koella: {
				create: annualities.map((annuality: { id: number }) => ({
					x: annuality.id,
					Vo20: 0,
					glacier_area: 0
				}))
			},
			// Create Clark-WSL for all 3 annualities (1 scenario)
			ClarkWSL: {
				create: annualities.map((annuality: { id: number }) => ({
					x: annuality.id
				}))
			},
			// Create NAM for all 3 annualities (1 scenario)
			NAM: {
				create: annualities.map((annuality: { id: number }) => ({
					x: annuality.id,
					precipitation_factor: 0.748,
					water_balance_mode: 'uniform'
				}))
			}
		}
	});

	return createdProject;
};

const getProjectById = async (id: string, userId: number) => {
	return await prisma.project.findUnique({
		where: { id, userId },
		include: {
			Point: true,
			IDF_Parameters: true,
			Mod_Fliesszeit: {
				orderBy: {
					id: 'asc'
				},
				include: {
					Annuality: true,
					Mod_Fliesszeit_Result: true,
					Mod_Fliesszeit_Result_1_5: true,
					Mod_Fliesszeit_Result_2: true,
					Mod_Fliesszeit_Result_3: true,
					Mod_Fliesszeit_Result_4: true
				}
			},
			Koella: {
				orderBy: {
					id: 'asc'
				},
				include: {
					Annuality: true,
					Koella_Result: true,
					Koella_Result_1_5: true,
					Koella_Result_2: true,
					Koella_Result_3: true,
					Koella_Result_4: true
				}
			},
			ClarkWSL: {
				orderBy: {
					id: 'asc'
				},
				include: {
					Annuality: true,
					ClarkWSL_Result: true,
					ClarkWSL_Result_1_5: true,
					ClarkWSL_Result_2: true,
					ClarkWSL_Result_3: true,
					ClarkWSL_Result_4: true,
					Fractions: true
				}
			},
			NAM: {
				orderBy: {
					id: 'asc'
				},
				include: {
					Annuality: true,
					NAM_Result: true,
					NAM_Result_1_5: true,
					NAM_Result_2: true,
					NAM_Result_3: true,
					NAM_Result_4: true,
				}
			}
		}
	});
};

const getAllProjects = async (userId: number) => {
	return await prisma.project.findMany({
		where: {
			user: { id: userId }
		},
		select: {
			userId: true,
			title: true,
			pointId: true,
			lastModified: true,
			isozones_taskid: true,
			isozones_running: true,
			idfParameterId: true,
			id: true,
			description: true,
			delta_h: true,
			cummulative_channel_length: true,
			channel_length: true,
			catchment_area: true,
			Point: true
		},
		orderBy: {
			lastModified: 'desc'
		}
	});
};

const getAllZones = async (): Promise<ZoneParameter[]> => {
	return await prisma.ZoneParameter.findMany({});
};

export async function deleteProjects(ids: string[], userId: number) {
	try {
		await prisma.$transaction(
			[...new Set(ids)].map((id) => prisma.project.delete({ where: { id, userId } }))
		);
	} catch (cause) {
		handleMissingProjectRecord(cause);
	}
}

export { createNewProject, getProjectById, getAllProjects, getAllZones };
