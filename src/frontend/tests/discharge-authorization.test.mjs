// Run with two signed-in local Playwright storageState JSON files:
// AUGUR_TEST_URL=http://localhost:3012 AUGUR_TEST_OWNER_STATE=owner.json \
// AUGUR_TEST_OTHER_STATE=other.json node --test tests/discharge-authorization.test.mjs
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { parse } from 'devalue';

const { AUGUR_TEST_URL, AUGUR_TEST_OWNER_STATE, AUGUR_TEST_OTHER_STATE } = process.env;
const configured = AUGUR_TEST_URL && AUGUR_TEST_OWNER_STATE && AUGUR_TEST_OTHER_STATE;

test(
	'Discharge authorizes project reads and writes for two local users',
	{
		skip: configured ? false : 'Requires a local stack and two authenticated storageState files',
		timeout: 90000
	},
	async (t) => {
		const origin = new URL(AUGUR_TEST_URL);
		assert.ok(['localhost', '127.0.0.1'].includes(origin.hostname), 'Only use a local test stack');
		const owner = await account(AUGUR_TEST_OWNER_STATE);
		const other = await account(AUGUR_TEST_OTHER_STATE);
		assert.notEqual(owner.id, other.id);
		const projects = [];
		const projectList = '/discharge';
		const overview = (id) => `/discharge/overview/${id}`;
		const calculation = (id) => `/discharge/calculation/${id}`;
		const save = (user, id, payload) =>
			action(user, calculation(id), 'bulkSave', {
				project_id: id,
				payload: JSON.stringify(payload)
			});

		async function request(path, cookie, options = {}) {
			return fetch(new URL(path, origin), {
				...options,
				redirect: 'manual',
				headers: { ...(options.headers ?? {}), ...(cookie ? { cookie } : {}) }
			});
		}

		async function account(file) {
			const state = JSON.parse(await readFile(file, 'utf8'));
			const cookie = state.cookies
				.filter(
					({ domain, name }) =>
						domain === origin.hostname && name.startsWith('abfluss.session-token')
				)
				.map(({ name, value }) => `${name}=${value}`)
				.join('; ');
			assert.ok(cookie, 'Missing AUGUR session in the local browser fixture');
			const response = await request('/auth/session', cookie);
			const session = await response.json();
			assert.ok(session.myuser?.id);
			return { id: session.myuser.id, cookie };
		}

		async function action(user, path, name, fields) {
			const body = new URLSearchParams();
			for (const [key, value] of Object.entries(fields)) {
				for (const item of Array.isArray(value) ? value : [value]) body.append(key, String(item));
			}
			const response = await request(name ? `${path}?/${name}` : path, user?.cookie, {
				method: 'POST',
				headers: {
					accept: 'application/json',
					origin: origin.origin,
					'x-sveltekit-action': 'true'
				},
				body
			});
			assert.match(response.headers.get('content-type') ?? '', /application\/json/);
			const result = await response.json();
			return { ...result, status: result.status ?? response.status };
		}

		function denied(result) {
			assert.ok(
				[403, 404].includes(result.status),
				`Expected access denial, received ${result.status}`
			);
		}

		function saved(result) {
			assert.equal(result.type, 'success', JSON.stringify(result));
			return parse(result.data);
		}

		async function create(user, label) {
			const title = `Authorization fixture ${label} ${Date.now()}`;
			const result = await action(user, '/discharge/create', null, {
				title,
				easting: 12.7085,
				northing: 41.8143
			});
			assert.equal(result.type, 'redirect');
			const id = result.location.split('/').at(-1);
			projects.push({ user, id });
			return { title, id };
		}

		const rainfall = {
			P_low_1h: 24.5,
			P_low_24h: 73.5,
			P_high_1h: 26,
			P_high_24h: 78,
			rp_low: 30,
			rp_high: 100
		};
		try {
			const a = await create(owner, 'A');
			const b = await create(other, 'B');
			const initialA = saved(await save(owner, a.id, { idf: rainfall }));
			const initialB = saved(await save(other, b.id, { idf: rainfall }));
			const methods = [
				[
					'Mod_Fliesszeit',
					'modfliesszeit',
					'modFliesszeit',
					'updatemfzv',
					'mfzv_id',
					'delete',
					{ Vo20: 25, psi: 0.35 }
				],
				[
					'Koella',
					'koella',
					'koella',
					'updatekoella',
					'koella_id',
					'deleteKoella',
					{ Vo20: 25, glacier_area: 0 }
				],
				[
					'ClarkWSL',
					'clarkwsl',
					'clarkWSL',
					'updateclarkwsl',
					'clarkwsl_id',
					'deleteClarWSL',
					{ fractions: { 'Atyp 2': 100 } }
				],
				['NAM', 'nam', 'nam', 'updatenam', 'nam_id', 'deleteNAM', { precipitation_factor: 0.748 }]
			];

			await t.test('owner pages work and each account sees only its own projects', async () => {
				for (const path of [overview(a.id), calculation(a.id)]) {
					assert.equal((await request(path, owner.cookie)).status, 200);
					denied(await request(path, other.cookie));
				}
				assert.equal((await request(calculation(b.id), other.cookie)).status, 200);
				denied(await request(calculation(b.id), owner.cookie));
				const list = await (await request(projectList, other.cookie)).text();
				assert.ok(list.includes(b.title));
				assert.ok(!list.includes(a.title));
				const loginRedirect = await request(overview(a.id));
				assert.equal(loginRedirect.status, 303);
				assert.equal(
					new URL(loginRedirect.headers.get('location'), origin).searchParams.get('redirect_url'),
					overview(a.id)
				);
			});

			await t.test('project changes and deletes use the session and URL', async () => {
				const update = {
					title: a.title,
					description: 'Owner edit',
					easting: 12.7086,
					northing: 41.8143
				};
				denied(await action(other, overview(a.id), 'update', update));
				denied(await action(other, overview(a.id), 'delete', {}));
				denied(await action(other, projectList, 'delete', { 'ids[]': [b.id, a.id] }));
				denied(await action(null, projectList, 'delete', { 'ids[]': [a.id] }));
				assert.equal((await action(owner, overview(a.id), 'update', update)).type, 'success');
				assert.equal((await request(overview(b.id), other.cookie)).status, 200);
				assert.match(await (await request(overview(a.id), owner.cookie)).text(), /Owner edit/);
			});

			await t.test('IDF and mixed bulk changes are denied without partial writes', async () => {
				const foreignIdf = initialA.IDF_Parameters.id;
				assert.equal(
					(
						await action(owner, calculation(a.id), 'updatefnp', {
							idf_id: foreignIdf,
							...rainfall
						})
					).type,
					'redirect'
				);
				denied(await save(other, a.id, { idf: { idf_id: foreignIdf, ...rainfall } }));
				denied(await save(other, b.id, { idf: { idf_id: foreignIdf, ...rainfall } }));
				denied(
					await action(other, calculation(b.id), 'updatefnp', { idf_id: foreignIdf, ...rainfall })
				);
				denied(
					await action(other, calculation(b.id), 'bulkSave', {
						project_id: a.id,
						payload: '{}'
					})
				);
				denied(
					await save(other, b.id, {
						idf: { ...rainfall, P_low_24h: 123 },
						modFliesszeit: [
							{ ids: [initialB.Mod_Fliesszeit[0].id, initialA.Mod_Fliesszeit[0].id], Vo20: 99 }
						]
					})
				);
				const after = saved(await save(other, b.id, {}));
				assert.equal(after.IDF_Parameters.P_low_24h, rainfall.P_low_24h);
				assert.equal(after.Mod_Fliesszeit[0].Vo20, initialB.Mod_Fliesszeit[0].Vo20);
			});

			await t.test(
				'all four methods deny calculation writes and deletes outside the project',
				async () => {
					for (const [model, type, bulkKey, legacy, legacyKey, legacyDelete, input] of methods) {
						const foreignId = initialA[model][0].id;
						const ownRow = initialB[model][0];
						const ownId = ownRow.id;
						const base = { ...input, x: ownRow.Annuality.number };
						delete base.fractions;
						assert.equal(
							(await action(other, calculation(b.id), legacy, { [legacyKey]: ownId, ...base }))
								.type,
							'success'
						);
						assert.equal(
							(await save(other, b.id, { [bulkKey]: [{ ids: [ownId], ...input }] })).type,
							'success'
						);
						denied(
							await action(other, calculation(b.id), legacy, { [legacyKey]: foreignId, ...base })
						);
						denied(await action(other, calculation(b.id), legacyDelete, { id: foreignId }));
						denied(
							await action(other, calculation(b.id), 'deleteScenario', {
								type,
								'ids[]': [ownId, foreignId]
							})
						);
						denied(
							await action(other, calculation(b.id), 'updateScenario', {
								type,
								'ids[]': [ownId, foreignId],
								...base
							})
						);
						denied(await save(other, b.id, { [bulkKey]: [{ ids: [foreignId], ...input }] }));
						assert.equal(
							(await save(other, b.id, { [bulkKey]: [{ ids: [ownId], ...input }] })).type,
							'success'
						);
					}
					const afterA = saved(await save(owner, a.id, {}));
					for (const [model] of methods) assert.deepEqual(afterA[model], initialA[model]);
					const afterB = saved(await save(other, b.id, {}));
					assert.equal(
						afterB.ClarkWSL[0].Fractions.find(
							({ ZoneParameterTyp }) => ZoneParameterTyp === 'Atyp 2'
						)?.pct,
						100
					);
					assert.equal(afterB.Mod_Fliesszeit[0].Vo20, 25);
				}
			);

			await t.test('owners can delete their own calculations and projects', async () => {
				assert.equal(
					(
						await action(owner, calculation(a.id), 'deleteScenario', {
							type: 'modfliesszeit',
							'ids[]': [initialA.Mod_Fliesszeit[0].id]
						})
					).type,
					'success'
				);
				assert.equal(saved(await save(owner, a.id, {})).Mod_Fliesszeit.length, 2);
				assert.equal((await action(owner, overview(a.id), 'delete', {})).type, 'redirect');
				assert.equal(
					(await action(other, projectList, 'delete', { 'ids[]': [b.id] })).type,
					'redirect'
				);
				denied(await request(overview(a.id), owner.cookie));
				denied(await request(overview(b.id), other.cookie));
			});
		} finally {
			for (const { id, user } of projects) await action(user, overview(id), 'delete', {});
		}
	}
);
