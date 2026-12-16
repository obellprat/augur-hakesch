import {
	getAllZones,
	getProjectById,
	handleMissingProjectRecord,
	requireProjectUser
} from '$lib/server/project';
import { error, fail, redirect } from '@sveltejs/kit';
import type { Actions, PageServerLoad, RequestEvent } from './$types';
import { base } from '$app/paths';
import { prisma } from '$lib/prisma';
import type { Prisma } from '../../../../../../prisma/src/generated/prisma/client';

type ProjectWhere = { id: string; userId: number };
type OwnedProject = ProjectWhere & { idfParameterId: number | null };

type BulkScenario<T> = {
	ids?: number[];
	project_id?: string;
} & T;

type IdfInputs = {
	idf_id?: number | null;
	P_low_1h?: number;
	P_high_1h?: number;
	P_low_24h?: number;
	P_high_24h?: number;
	rp_low?: number;
	rp_high?: number;
};

type NamInputs = {
	precipitation_factor?: number;
	readiness_to_drain?: number;
	water_balance_mode?: string;
	storm_center_mode?: string;
	routing_method?: string;
	use_own_soil_data?: boolean;
};

type BulkPayload = {
	idf?: IdfInputs | null;
	modFliesszeit?: BulkScenario<{ Vo20?: number; psi?: number }>[] | null;
	koella?: BulkScenario<{ Vo20?: number; glacier_area?: number }>[] | null;
	clarkWSL?: BulkScenario<{ fractions?: Record<string, number> }>[] | null;
	nam?: BulkScenario<NamInputs>[] | null;
};

const calculationIncludes = {
	Mod_Fliesszeit: {
		orderBy: { id: 'asc' },
		include: { Annuality: true, Mod_Fliesszeit_Result: true }
	},
	Koella: {
		orderBy: { id: 'asc' },
		include: { Annuality: true, Koella_Result: true }
	},
	ClarkWSL: {
		orderBy: { id: 'asc' },
		include: { Annuality: true, ClarkWSL_Result: true, Fractions: true }
	},
	NAM: {
		orderBy: { id: 'asc' },
		include: { Annuality: true, NAM_Result: true }
	}
} satisfies Prisma.ProjectInclude;

export const load: PageServerLoad = async ({ params, parent }) => {
	const { userId } = await parent();
	const project = await getProjectById(params.id, userId);
	if (!project) error(404, 'Project not found');

	return { project, zones: await getAllZones() };
};

function withOwnedProject<T>(action: (request: Request, project: OwnedProject) => Promise<T>) {
	return async ({ request, params, locals }: RequestEvent) => {
		const userId = await requireProjectUser(locals);
		const project = await prisma.project.findUnique({
			where: { id: params.id, userId },
			select: { id: true, userId: true, idfParameterId: true }
		});
		if (!project) error(404, 'Project not found');

		try {
			return await action(request, project);
		} catch (cause) {
			handleMissingProjectRecord(cause);
		}
	};
}

function saveCalculation(
	{ id, userId }: ProjectWhere,
	data: Prisma.ProjectUpdateInput,
	include: Prisma.ProjectInclude = calculationIncludes
) {
	// Prisma scopes nested writes to this project's relations and applies them atomically.
	return prisma.project.update({
		where: { id, userId },
		data,
		include: { Point: true, IDF_Parameters: true, ...include }
	});
}

function checkSubmittedProject(id: unknown, project: OwnedProject) {
	if (id != null && id !== project.id) error(404, 'Project not found');
}

function recordId(value: unknown, allowCreate = false): number {
	const id = Number(value || 0);
	if (!Number.isSafeInteger(id) || id < (allowCreate ? 0 : 1)) {
		error(400, 'Invalid calculation record');
	}
	return id;
}

function scenarioIds(ids: unknown): number[] {
	if (!Array.isArray(ids)) error(400, 'Invalid calculation records');
	return [...new Set(ids.map((id) => recordId(id)))];
}

function bulkRows<T extends object, U>(
	scenarios: BulkScenario<T>[] | null | undefined,
	project: OwnedProject,
	fields: (scenario: BulkScenario<T>) => U
) {
	if (!Array.isArray(scenarios)) return [];
	return scenarios.flatMap((scenario) => {
		checkSubmittedProject(scenario.project_id, project);
		const data = fields(scenario);
		return scenarioIds(scenario.ids ?? []).map((id) => ({ where: { id }, data }));
	});
}

async function idfChanges(project: OwnedProject, input: IdfInputs) {
	const submittedId = recordId(input.idf_id, true);
	const currentId = project.idfParameterId;
	if (submittedId && submittedId !== currentId) error(404, 'IDF record not found');

	const data = {
		P_low_1h: Number(input.P_low_1h) || 0,
		P_high_1h: Number(input.P_high_1h) || 0,
		P_low_24h: Number(input.P_low_24h) || 0,
		P_high_24h: Number(input.P_high_24h) || 0,
		rp_low: Number(input.rp_low) || 0,
		rp_high: Number(input.rp_high) || 0
	};

	// Older projects can share an IDF row. Give this project its own copy before editing.
	if (
		!currentId ||
		(await prisma.project.findFirst({
			where: { idfParameterId: currentId, id: { not: project.id } },
			select: { id: true }
		}))
	)
		return { create: data };

	return {
		update: {
			where: { id: currentId, Project: { every: { id: project.id } } },
			data
		}
	};
}

function modifiedFlowTimeFields(input: { Vo20?: unknown; psi?: unknown }) {
	return { Vo20: Number(input.Vo20) || 0, psi: Number(input.psi) || 0 };
}

function koellaFields(input: { Vo20?: unknown; glacier_area?: unknown }) {
	return { Vo20: Number(input.Vo20) || 0, glacier_area: Number(input.glacier_area) || 0 };
}

function namFields(input: NamInputs) {
	return {
		precipitation_factor: Number(input.precipitation_factor) || 0.748,
		readiness_to_drain: Number(input.readiness_to_drain) || 0,
		water_balance_mode: input.water_balance_mode || 'uniform',
		storm_center_mode: input.storm_center_mode || 'centroid',
		routing_method: input.routing_method || 'time_values'
	};
}

function fractionChanges(fractions: Record<string, unknown>) {
	const data = Object.entries(fractions).map(([ZoneParameterTyp, pct]) => ({
		ZoneParameterTyp,
		pct: Number(pct) || 0
	}));
	return {
		deleteMany: {},
		createMany: data.length ? { data, skipDuplicates: true } : undefined
	};
}

async function formFractions(form: FormData) {
	const zones = await getAllZones();
	return Object.fromEntries(zones.map((zone, index) => [zone.typ, form.get(`zone_${index}`)]));
}

async function annualityFor(form: FormData) {
	const annuality = await prisma.Annualities.findUnique({
		where: { number: Number(form.get('x')) || 0 }
	});
	if (!annuality) error(400, 'Invalid return period');
	return { connect: { id: annuality.id } };
}

function createOrUpdate<T>(id: number, data: T) {
	return id ? { update: { where: { id }, data } } : { create: data };
}

function deleteRecords(type: string, ids: number[], { id, userId }: ProjectWhere) {
	const records = { delete: ids.map((id) => ({ id })) };
	let data: Prisma.ProjectUpdateInput;
	switch (type) {
		case 'modfliesszeit':
			data = { Mod_Fliesszeit: records };
			break;
		case 'koella':
			data = { Koella: records };
			break;
		case 'clarkwsl':
			data = { ClarkWSL: records };
			break;
		case 'nam':
			data = { NAM: records };
			break;
		default:
			error(400, 'Invalid calculation type');
	}
	return prisma.project.update({ where: { id, userId }, data, select: { id: true } });
}

function deleteSingle(type: string) {
	return withOwnedProject(async (request, project) => {
		await deleteRecords(type, [recordId((await request.formData()).get('id'))], project);
	});
}

export const actions = {
	updatefnp: withOwnedProject(async (request, project) => {
		const form = Object.fromEntries(await request.formData());
		checkSubmittedProject(form.id, project);
		const IDF_Parameters = await idfChanges(project, form as unknown as IdfInputs);
		await saveCalculation(project, { IDF_Parameters }, {});
		redirect(302, `${base}/discharge/calculation/${project.id}`);
	}),

	updatemfzv: withOwnedProject(async (request, project) => {
		const form = await request.formData();
		checkSubmittedProject(form.get('id'), project);
		const id = recordId(form.get('mfzv_id'), true);
		const data = {
			...modifiedFlowTimeFields(Object.fromEntries(form)),
			Annuality: await annualityFor(form)
		};
		return saveCalculation(
			project,
			{ Mod_Fliesszeit: createOrUpdate(id, data) },
			{
				Mod_Fliesszeit: calculationIncludes.Mod_Fliesszeit
			}
		);
	}),

	updatekoella: withOwnedProject(async (request, project) => {
		const form = await request.formData();
		checkSubmittedProject(form.get('id'), project);
		const id = recordId(form.get('koella_id'), true);
		const data = { ...koellaFields(Object.fromEntries(form)), Annuality: await annualityFor(form) };
		return saveCalculation(
			project,
			{ Koella: createOrUpdate(id, data) },
			{
				Koella: calculationIncludes.Koella
			}
		);
	}),

	updateclarkwsl: withOwnedProject(async (request, project) => {
		const form = await request.formData();
		checkSubmittedProject(form.get('id'), project);
		const id = recordId(form.get('clarkwsl_id'), true);
		const Annuality = await annualityFor(form);
		const Fractions = fractionChanges(await formFractions(form));
		const ClarkWSL = id
			? { update: { where: { id }, data: { Annuality, Fractions } } }
			: { create: { Annuality, Fractions: { createMany: Fractions.createMany } } };
		return saveCalculation(project, { ClarkWSL }, { ClarkWSL: calculationIncludes.ClarkWSL });
	}),

	updatenam: withOwnedProject(async (request, project) => {
		const form = await request.formData();
		checkSubmittedProject(form.get('id'), project);
		const id = recordId(form.get('nam_id'), true);
		const Annuality = await annualityFor(form);
		const fields = namFields(Object.fromEntries(form) as unknown as NamInputs);
		const [waterBalanceMode, stormCenterMode, routingMethod] = await Promise.all([
			prisma.WaterBalanceMode.findUnique({ where: { mode: fields.water_balance_mode } }),
			prisma.StormCenterMode.findUnique({ where: { mode: fields.storm_center_mode } }),
			prisma.RoutingMethod.findUnique({ where: { method: fields.routing_method } })
		]);
		if (!waterBalanceMode) return fail(400, { message: 'Invalid water balance mode' });
		if (!stormCenterMode) return fail(400, { message: 'Invalid storm center mode' });
		if (!routingMethod) return fail(400, { message: 'Invalid routing method' });

		const data = {
			Annuality,
			precipitation_factor: fields.precipitation_factor,
			readiness_to_drain: fields.readiness_to_drain,
			WaterBalanceMode: { connect: { mode: fields.water_balance_mode } },
			StormCenterMode: { connect: { mode: fields.storm_center_mode } },
			RoutingMethod: { connect: { method: fields.routing_method } }
		};
		return saveCalculation(
			project,
			{ NAM: createOrUpdate(id, data) },
			{
				NAM: calculationIncludes.NAM
			}
		);
	}),

	delete: deleteSingle('modfliesszeit'),
	deleteKoella: deleteSingle('koella'),
	deleteClarWSL: deleteSingle('clarkwsl'),
	deleteNAM: deleteSingle('nam'),

	deleteScenario: withOwnedProject(async (request, project) => {
		const form = await request.formData();
		const ids = scenarioIds(form.getAll('ids[]'));
		const type = form.get('type');
		if (!ids.length || typeof type !== 'string') {
			return fail(400, { message: 'Missing required fields' });
		}
		await deleteRecords(type, ids, project);
		return { success: true };
	}),

	updateScenario: withOwnedProject(async (request, project) => {
		const form = await request.formData();
		checkSubmittedProject(form.get('project_id'), project);
		const ids = scenarioIds(form.getAll('ids[]'));
		const type = form.get('type');
		if (!ids.length || typeof type !== 'string') {
			return fail(400, { message: 'Missing required fields' });
		}
		const update = <T>(data: T) => ids.map((id) => ({ where: { id }, data }));
		const input = Object.fromEntries(form);

		switch (type) {
			case 'modfliesszeit':
				return saveCalculation(project, {
					Mod_Fliesszeit: {
						update: update(modifiedFlowTimeFields(input))
					}
				});
			case 'koella':
				return saveCalculation(project, { Koella: { update: update(koellaFields(input)) } });
			case 'clarkwsl':
				return saveCalculation(project, {
					ClarkWSL: {
						update: update({ Fractions: fractionChanges(await formFractions(form)) })
					}
				});
			case 'nam':
				return saveCalculation(project, {
					NAM: {
						update: update(namFields(input as unknown as NamInputs))
					}
				});
			default:
				return fail(400, { message: 'Invalid calculation type' });
		}
	}),

	bulkSave: withOwnedProject(async (request, project) => {
		const form = await request.formData();
		checkSubmittedProject(form.get('project_id'), project);
		const payloadRaw = form.get('payload');
		if (typeof payloadRaw !== 'string' || !payloadRaw) {
			return fail(400, { message: 'Missing required fields' });
		}

		let payload: BulkPayload;
		try {
			payload = JSON.parse(payloadRaw) as BulkPayload;
		} catch {
			return fail(400, { message: 'Invalid payload format' });
		}
		if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
			return fail(400, { message: 'Invalid payload format' });
		}

		const idf = payload.idf ? await idfChanges(project, payload.idf) : undefined;
		return saveCalculation(project, {
			IDF_Parameters: idf,
			Mod_Fliesszeit: { update: bulkRows(payload.modFliesszeit, project, modifiedFlowTimeFields) },
			Koella: { update: bulkRows(payload.koella, project, koellaFields) },
			ClarkWSL: {
				update: bulkRows(payload.clarkWSL, project, (scenario) => ({
					Fractions: fractionChanges(scenario.fractions ?? {})
				}))
			},
			NAM: {
				update: bulkRows(payload.nam, project, (scenario) => ({
					...namFields(scenario),
					use_own_soil_data: Boolean(scenario.use_own_soil_data)
				}))
			}
		});
	})
} satisfies Actions;
