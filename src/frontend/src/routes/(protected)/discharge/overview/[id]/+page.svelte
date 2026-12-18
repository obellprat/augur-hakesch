<script lang="ts">
	import pageTitle from '$lib/page/pageTitle';
	import type { ActionData, PageServerData } from './$types';
	import { onMount, onDestroy } from 'svelte';
	import { currentProject } from '$lib/state.svelte';
	import { deserialize, enhance } from '$app/forms';
	import { base } from '$app/paths';
	import { invalidateAll } from '$app/navigation';
	import { isGlobalTerrainPoint, LV95, WGS84 } from '$lib/projectCoordinates';
	import { ApiResponseError, apiError, apiErrorText } from '$lib/apiError';

	import GeoJSON from 'ol/format/GeoJSON.js';
	import { Map, View, Feature } from 'ol';
	import { Tile as TileLayer, Vector as VectorLayer } from 'ol/layer';
	import WebGLTileLayer from 'ol/layer/WebGLTile';
	import { Point } from 'ol/geom';
	import { Vector as VectorSource, GeoTIFF } from 'ol/source';
	import Stroke from 'ol/style/Stroke';
	import Fill from 'ol/style/Fill';
	import CircleStyle from 'ol/style/Circle.js';
	import Style from 'ol/style/Style';
	import { OSM, XYZ } from 'ol/source';
	import { defaults as defaultControls, ScaleLine } from 'ol/control';
	import { register } from 'ol/proj/proj4';
	import { fromLonLat, toLonLat } from 'ol/proj';
	import proj4 from 'proj4';
	import '../../../../../../node_modules/ol/ol.css';

	import { UmamiAnalytics, trackEvent } from '@lukulent/svelte-umami';

	import { env } from '$env/dynamic/public';
	import { _ } from 'svelte-i18n';

	let { data, form }: { data: PageServerData; form: ActionData } = $props();
	$pageTitle = $_('page.discharge.overview.discharge-projekt') + ': ' + data.project.title;

	let projectId = $derived(data.project.id);
	let savedNorthing = $derived(data.project.Point.northing);
	let savedEasting = $derived(data.project.Point.easting);
	let northing = $derived(savedNorthing);
	let easting = $derived(savedEasting);
	let isGlobal = $derived(data.project.Point.crs === WGS84);
	let globalBasemap = $state<'osm' | 'opentopomap'>('osm');

	let title = $derived(data.project.title);
	let description = $derived(data.project.description);
	let geojson = $derived(data.project.catchment_geojson);
	let branches_geojson = $derived(data.project.branches_geojson);
	let hasCurrentGeodata = $derived.by(() => {
		if (!data.project.isozones_taskid) return false;
		if (!isGlobal) return true;
		try {
			const source = JSON.parse(geojson)?.source_point;
			return source?.crs === WGS84 && source.easting === savedEasting && source.northing === savedNorthing;
		} catch {
			return false;
		}
	});

	currentProject.title = data.project.title;
	currentProject.id = data.project.id;

	let map: Map;
	const API_ERROR_KEY = 'page.discharge.overview.apiUnavailable';
	function getApiErrorFallback() {
		return $_(API_ERROR_KEY);
	}
	let apiErrorMessage = $state(getApiErrorFallback());
	$effect(() => {
		apiErrorMessage = getApiErrorFallback();
	});


	// Track if component is mounted to prevent invalidateAll() calls after destruction
	let isMounted = $state(true);
	let statusCheckTimeout: ReturnType<typeof setTimeout> | null = null;
	// Show catchment size info modal after calculation when area > 15 km²
	let pendingCatchmentModalCheck = $state(false);
	let catchmentSizeForInfoModal = $state<number | null>(null);

	let geoTaskInFlight = $state(false);
	let geoCalculateDisabled = $derived(geoTaskInFlight || data.project.isozones_running);

	function formatQueueWaitText(queueWait: unknown): string | null {
		if (!queueWait || typeof queueWait !== 'object') return null;
		const o = queueWait as Record<string, unknown>;
		if (
			o.in_queue === true &&
			typeof o.position === 'number' &&
			typeof o.queue_length === 'number'
		) {
			// Redis list head (index 0) is the last enqueue side for Celery/kombu; workers dequeue
			// from the other end — so human "place in line" is counted from the execution front.
			const place = o.queue_length - o.position;
			return $_('page.discharge.taskQueue.position', {
				values: { place, total: o.queue_length }
			});
		}
		if (o.broker === 'redis' && o.in_queue === false) {
			return $_('page.discharge.taskQueue.startingSoon');
		}
		return null;
	}

	// Safe wrapper for invalidateAll that checks if component is still mounted
	async function safeInvalidateAll() {
		if (!isMounted) return;
		try {
			// invalidateAll() returns a Promise and needs to be awaited
			await invalidateAll();
		} catch (error) {
			// If invalidateAll fails (e.g., context lost or component destroyed), just log it
			// Don't try to navigate as that can cause more issues
			if (isMounted) {
				console.debug('invalidateAll failed (component may be destroyed):', error);
			}
		}
	}

	async function checkValidRegion(x: number, y: number): Promise<boolean> {
		if (isGlobal) return isGlobalTerrainPoint(x, y);
		const response = await fetch(
			env.PUBLIC_HAKESCH_API_PATH + `/file/check-valid-region?x=${x}&y=${y}`,
			{
				method: 'GET',
				headers: {
					Authorization: 'Bearer ' + data.session.access_token
				}
			}
		);
		if (!response.ok) {
			throw new Error(`Region check returned status ${response.status}`);
		}
		const result = await response.json();
		return result.valid === true;
	}

	async function calculateGeodatas() {
		if (geoTaskInFlight || data.project.isozones_running) {
			return;
		}
		geoTaskInFlight = true;
		try {
			const isValid = await checkValidRegion(easting, northing);
			if (!isValid) {
				geoTaskInFlight = false;
				const jq = (globalThis as any).$;
				if (jq) {
					jq('#invalid-region-modal').modal('show');
				}
				return;
			}

			const saved = await fetch('?/update', {
				body: new FormData(document.getElementById('project-form') as HTMLFormElement),
				method: 'post',
				headers: { accept: 'application/json', 'x-sveltekit-action': 'true' }
			});
			const result = deserialize(await saved.text());
			if (result.type !== 'success') {
				const message = result.type === 'failure' && result.data?.message;
				throw new Error(typeof message === 'string' ? $_(message) : `Save returned HTTP ${saved.status}`);
			}
			await safeInvalidateAll();
			const response = await fetch(
				env.PUBLIC_HAKESCH_API_PATH +
					'/discharge/prepare_discharge_hydroparameters?ProjectId=' +
					data.project.id,
				{
					method: 'GET',
					headers: {
						Authorization: 'Bearer ' + data.session.access_token
					}
				}
			);
			if (!response.ok) {
				throw await apiError(response);
			}
			const payload = await response.json();
			if (!payload?.task_id) {
				throw new Error($_('page.discharge.overview.api-without-task_id'));
			}
			const actTime = new Date();
			const progressTextEl = document.getElementById('progresstext');
			if (progressTextEl) {
				progressTextEl.innerHTML = `${actTime.toUTCString()} Starting`;
			}
			const jq = (globalThis as any).$;
			if (jq) {
				jq('.progress-bar').css('width', '0%').attr('aria-valuenow', 0);
				jq('#generate-modal').modal('show');
			}
			getStatus(payload.task_id);
		} catch (error) {
			geoTaskInFlight = false;
			console.error('calculateGeodatas failed', error);
			showApiErrorModal(error);
		}
	}

	function showApiErrorModal(error: unknown) {
		apiErrorMessage = apiErrorText(error, getApiErrorFallback());
		const jq = (globalThis as any).$;
		if (jq) {
			jq('#generate-modal').modal('hide');
			jq('#api-error-modal').modal('show');
		}
	}
	function getStatus(taskID: String) {
		if (!isMounted) return;
		
		fetch(env.PUBLIC_HAKESCH_API_PATH + `/task/${taskID}`, {
			method: 'GET',
			headers: {
				Authorization: 'Bearer ' + data.session.access_token,
				'Content-Type': 'application/json'
			}
		})
			.then((response) => response.json())
			.then((res) => {
				if (!isMounted) return;
				if (res.task_status === 'FAILURE') {
					geoTaskInFlight = false;
					showApiErrorModal(new ApiResponseError(res.task_result));
					return;
				}
				
				// write out the state
				const actTime = new Date();
				try {
					let obj = JSON.parse(res.task_result);
					//let html = `${actTime.toUTCString()} ${res.task_status} `;
					let html = ``;
					if (
						res.task_status != 'SUCCESS' &&
						res.task_status != 'PENDING' &&
						res.task_status != 'FAILURE'
					) {
						html = `${JSON.stringify(obj.text)}`;

						const jq = (globalThis as any).$;
						if (jq) {
							jq('.progress-bar')
								.css('width', obj.progress + '%')
								.attr('aria-valuenow', obj.progress);
						}
					} else if (res.task_status == 'PENDING') {
						const qw = formatQueueWaitText((res as { queue_wait?: unknown }).queue_wait);
						html = qw
							? `${$_('page.discharge.overview.recalculating')} <br /> ${qw}`
							: $_('page.discharge.overview.recalculating');
					} else if (res.task_status == 'SUCCESS') {
						geoTaskInFlight = false;
						html = $_('page.discharge.overview.geodatasuccess');

						pendingCatchmentModalCheck = true;
						const jq = (globalThis as any).$;
						const projectId = data.project?.id;
						if (jq) {
							jq('#generate-modal').modal('hide');
						}
						// After refresh, fetch fresh project and check if catchment > 15 km²
						safeInvalidateAll().then(() => {
							if (!isMounted || !pendingCatchmentModalCheck || !projectId) return;
							return fetch(
								`${env.PUBLIC_HAKESCH_API_PATH}/project/by-id/${projectId}`,
								{
									headers: {
										Authorization: 'Bearer ' + data.session.access_token
									}
								}
							).then((r) => (r.ok ? r.json() : null));
						}).then((project) => {
							pendingCatchmentModalCheck = false;
							if (!project || !isMounted) return;
							const area = Number(project.catchment_area);
							if (!Number.isNaN(area) && area > 15) {
								catchmentSizeForInfoModal = Math.round(area * 10) / 10;
								const jq = (globalThis as any).$;
								if (jq) jq('#catchment-size-info-modal').modal('show');
							}
						}).catch(() => {
							pendingCatchmentModalCheck = false;
						});
					}
					if (isMounted) {
						const progressTextEl = document.getElementById('progresstext');
						if (progressTextEl) {
							progressTextEl.innerHTML = html;
						}
					}
				} catch (e) {
					console.log(e);
				}
				if (res.task_status === 'SUCCESS') return;

				if (isMounted) {
					statusCheckTimeout = setTimeout(function () {
						getStatus(taskID);
					}, 1000);
				}
			})
			.catch((err) => {
				geoTaskInFlight = false;
				console.log(err);
			});
	}

	function removeMapLayer(name: string) {
		const layer = map.getLayers().getArray().find((layer) => layer.get('name') === name);
		if (layer) map.removeLayer(layer);
	}

	function addCatchment() {
		removeMapLayer('catchment');
		if (!hasCurrentGeodata || !geojson) return;
		
		try {
			const catchmentSource = new VectorSource({
				features: new GeoJSON().readFeatures(geojson, {
					dataProjection: isGlobal ? WGS84 : LV95,
					featureProjection: map.getView().getProjection()
				})
			});

			const catchmentLayer = new VectorLayer({
				source: catchmentSource,
				name: 'catchment',
				style: new Style({
					stroke: new Stroke({
						color: 'orange',
						lineDash: [4],
						width: 3
					}),
					fill: new Fill({
						color: 'rgba(0, 0, 255, 0.1)'
					})
				})
			});

			map.addLayer(catchmentLayer);
			
			// Fit the map view to show the entire catchment with padding
			const extent = catchmentSource.getExtent();
			if (extent && extent[0] !== Infinity && extent[1] !== Infinity) {
				map.getView().fit(extent, {
					padding: [50, 50, 50, 50],
					duration: 500
				});
			}
		} catch (error) {
			// GeoJSON might be empty or invalid, just log and continue
			console.debug('Failed to add catchment layer:', error);
		}
	}

	function addBranches() {
		removeMapLayer('branches');
		if (!hasCurrentGeodata || !branches_geojson) return;
		
		try {
			const branchesSource = new VectorSource({
				features: new GeoJSON().readFeatures(branches_geojson, {
					dataProjection: isGlobal ? WGS84 : LV95,
					featureProjection: map.getView().getProjection()
				})
			});

			const branchesLayer = new VectorLayer({
				source: branchesSource,
				name: 'branches',
				style: new Style({
					stroke: new Stroke({
						color: 'blue',
						width: 3
					}),
					fill: new Fill({
						color: 'rgba(0, 0, 255, 0.1)'
					})
				})
			});

			map.addLayer(branchesLayer);
		} catch (error) {
			// GeoJSON might be empty or invalid, just log and continue
			console.debug('Failed to add branches layer:', error);
		}
	}

	function addIsozones() {
		removeMapLayer('isozone');
		if (!hasCurrentGeodata || data.project.isozones_running) return;
		
		// Set up a temporary unhandled rejection handler to suppress GeoTIFF errors
		// The GeoTIFF source may fail to load if the file doesn't exist, which is expected
		let rejectionHandler: ((event: PromiseRejectionEvent) => void) | null = null;
		
		try {
			// Create a handler that suppresses errors related to isozones_cog.tif
			rejectionHandler = (event: PromiseRejectionEvent) => {
				const reason = event.reason;
				// Check if this is a GeoTIFF AggregateError related to isozones
				if (reason?.name === 'AggregateError' || 
				    (reason?.errors && Array.isArray(reason.errors))) {
					const errorString = JSON.stringify(reason);
					if (errorString.includes('isozones_cog.tif') || 
					    errorString.includes('Request failed')) {
						// Suppress this error - file doesn't exist yet, which is expected
						event.preventDefault();
						return;
					}
				}
			};
			
			// Add the handler temporarily
			window.addEventListener('unhandledrejection', rejectionHandler);
			
			const isozone_source = new GeoTIFF({
				sources: [
					{
						url: `${env.PUBLIC_HAKESCH_API_PATH}/file/isozones/${projectId}?task=${data.project.isozones_taskid}`,
						// The writer stores NoData as NaN but declares nodata=0, which never masks those pixels.
						nodata: NaN
					}
				],
				sourceOptions: { headers: { Authorization: 'Bearer ' + data.session.access_token } },
				normalize: false
			});

			// Suppress async errors from GeoTIFF source (e.g., 404 when file doesn't exist)
			isozone_source.on('tileloaderror', () => {
				// Silently handle tile load errors
			});
			
			const isozone = new WebGLTileLayer({
				source: isozone_source,
				opacity: 0.8,
				style: {
					color: [
						'case',
						// Band 2 is the nodata alpha band, which a custom color would otherwise ignore.
						['==', ['band', 2], 0],
						[0, 0, 0, 0],
						[
							'interpolate',
							['linear'],
							['band', 1],
							-1, // undefined
							[0, 0, 0, 0],
							0, // undefined
							[255, 0, 0],
							5,
							[255, 210, 210]
						]
					]
				}
			});
			
			// Suppress errors on the layer
			isozone.on('error', () => {
				// Silently handle layer errors (file might not exist yet)
			});
			
			isozone.set('name', 'isozone');

			map.addLayer(isozone);
			
			// Remove the rejection handler after a delay to allow async errors to be caught
			setTimeout(() => {
				if (rejectionHandler) {
					window.removeEventListener('unhandledrejection', rejectionHandler);
				}
			}, 2000);
		} catch (error) {
			// Remove the rejection handler immediately on error
			if (rejectionHandler) {
				window.removeEventListener('unhandledrejection', rejectionHandler);
			}
			// GeoTIFF might not exist yet or failed to load, just log and continue
			console.debug('Failed to add isozones layer (file may not exist yet):', error);
		}
	}

	async function downloadFile(url: string, filename: string) {
		try {
			const response = await fetch(url, {
				headers: {
					Authorization: 'Bearer ' + data.session.access_token
				}
			});
			if (!response.ok) {
				throw new Error($_('page.discharge.overview.download-failed'));
			}
			const blob = await response.blob();
			const link = document.createElement('a');
			link.href = URL.createObjectURL(blob);
			link.download = filename;
			document.body.appendChild(link);
			link.click();
			link.remove();
			URL.revokeObjectURL(link.href);
		} catch (e) {
			console.error(e);
		}
	}

	function downloadIsozones() {
		return downloadFile(
			`${env.PUBLIC_HAKESCH_API_PATH}/file/isozones/${data.project.id}`,
			`isozones_${data.project.id}.tif`
		);
	}

	function downloadCatchment() {
		return downloadFile(
			`${env.PUBLIC_HAKESCH_API_PATH}/file/catchment/${data.project.id}`,
			`catchment_${data.project.id}.geojson`
		);
	}

	function downloadBranches() {
		return downloadFile(
			`${env.PUBLIC_HAKESCH_API_PATH}/file/branches/${data.project.id}`,
			`branches_${data.project.id}.geojson`
		);
	}

	function exportProject() {
		return downloadFile(
			`${env.PUBLIC_HAKESCH_API_PATH}/project/export/${data.project.id}`,
			`project_${data.project.id}.augur.zip`
		);
	}

	onMount(() => {
		const stroke = new Stroke({ color: 'black', width: 2 });
		const fill = new Fill({ color: 'blue' });
		const marker = new Feature<Point>();

		const vectorLayer = new VectorLayer({
			zIndex: 100,
			source: new VectorSource({ features: [marker], wrapX: false }),
			style: new Style({
				image: new CircleStyle({
					radius: 7,
					fill: fill,
					stroke: stroke
				})
			})
		});

		proj4.defs(
			LV95,
			'+proj=somerc +lat_0=46.95240555555556 +lon_0=7.439583333333333 +k_0=1 +x_0=2600000 +y_0=1200000 +ellps=bessel +towgs84=674.374,15.056,405.346,0,0,0,0 +units=m +no_defs'
		);
		register(proj4);

		const backgroundLayer = new TileLayer<XYZ>();
		const swissTiles = new XYZ({
			url: 'https://wmts.geo.admin.ch/1.0.0/ch.swisstopo.pixelkarte-farbe/default/current/3857/{z}/{x}/{y}.jpeg',
			// The 3857_19 tile matrix ends at z19; deeper tiles return HTTP 400, so OpenLayers upscales z19.
			maxZoom: 19
		});
		const globalTiles = new OSM({ wrapX: false });
		const topoTiles = new XYZ({
			url: 'https://{a-c}.tile.opentopomap.org/{z}/{x}/{y}.png',
			maxZoom: 17,
			wrapX: false,
			attributions:
				'Map data: &copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a> contributors, <a href="https://viewfinderpanoramas.org" target="_blank" rel="noopener">SRTM</a> | Map style: &copy; <a href="https://opentopomap.org" target="_blank" rel="noopener">OpenTopoMap</a> (<a href="https://creativecommons.org/licenses/by-sa/3.0/" target="_blank" rel="noopener">CC-BY-SA</a>)'
		});

		map = new Map({
			target: 'map',
			controls: defaultControls().extend([
				new ScaleLine({
					units: 'metric'
				})
			]),
			layers: [backgroundLayer, vectorLayer]
		});

		$effect(() => {
			backgroundLayer.setSource(
				isGlobal ? (globalBasemap === 'opentopomap' ? topoTiles : globalTiles) : swissTiles
			);
		});

		$effect(() => {
			const center = [savedEasting, savedNorthing];
			map.setView(new View({
				projection: isGlobal ? 'EPSG:3857' : LV95,
				center: isGlobal ? fromLonLat(center) : center,
				zoom: 14
			}));
		});

		$effect(() => {
			const coordinates = [easting, northing];
			marker.setGeometry(new Point(isGlobal ? fromLonLat(coordinates) : coordinates));
		});

		$effect(() => {
			addIsozones();
			addCatchment();
			addBranches();
		});

		map.on('singleclick', ({ coordinate }) => {
			if (geoCalculateDisabled) return;
			const [x, y] = isGlobal ? toLonLat(coordinate) : coordinate;
			const jq = (globalThis as any).$;
			if (isGlobal && !isGlobalTerrainPoint(x, y)) {
				jq?.('#invalid-region-modal').modal('show');
				return;
			}
			easting = isGlobal ? Number(x.toFixed(6)) : Math.round(x);
			northing = isGlobal ? Number(y.toFixed(6)) : Math.round(y);
			jq?.('#recalculate-modal').modal('show');
		});

		if (!data.project.isozones_taskid || data.project.isozones_taskid === '') {
			const jq = (globalThis as any).$;
			if (jq) {
				jq('#missinggeodata-modal').modal('show');
			}
		}
		return () => map.setTarget(undefined);
	});

	onDestroy(() => {
		isMounted = false;
		geoTaskInFlight = false;
		if (statusCheckTimeout) {
			clearTimeout(statusCheckTimeout);
			statusCheckTimeout = null;
		}
	});
</script>

<svelte:head>
	<title>{$pageTitle} | AUGUR</title>
</svelte:head>

<div class="flex-grow-1 card">
	<form
		id="project-form"
		method="post"
		action="?/update"
		use:enhance={() => {
			return async ({ update }) => {
				await update();
				currentProject.title = data.project.title;
				await safeInvalidateAll();
			};
		}}
	>
		<div class="h-100">
			<div class="card-header py-2 px-3 border-bottom">
				<div class="d-flex align-items-center justify-content-between py-1">
					<div class="d-flex align-items-center gap-2">
						<h3 class="my-0 lh-base">
							{data.project.title}
						</h3>
					</div>
					<!-- Modals -->
					<div
						id="generate-modal"
						class="modal fade"
						tabindex="-1"
						role="dialog"
						aria-labelledby="standard-modalLabel"
						aria-hidden="true"
					>
						<div class="modal-dialog">
							<div class="modal-content">
								<div class="modal-header">
									<h4 class="modal-title" id="standard-modalLabel">{$_('page.discharge.overview.calculation')}</h4>
									<button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="$_('page.general.close')"
									></button>
								</div>
								<div class="modal-body">
									<h5>
										{$_('page.discharge.overview.recalculationDialogText')}
									</h5>
									<hr />
									<p class="text-muted" id="progresstext"></p>
									<div class="progress mb-2">
										<div
											class="progress-bar"
											role="progressbar"
											style="width: 25%"
											aria-valuenow="0"
											aria-valuemin="0"
											aria-valuemax="100"
										></div>
									</div>
								</div>
								<div class="modal-footer">
									<button type="button" class="btn btn-light" data-bs-dismiss="modal"
										>{$_('page.discharge.overview.background-calculation')}</button
									>
								</div>
							</div>
							<!-- /.modal-content -->
						</div>
						<!-- /.modal-dialog -->
					</div>

					<div
						id="recalculate-modal"
						class="modal fade"
						tabindex="-1"
						role="dialog"
						aria-labelledby="standard-modalLabel"
						aria-hidden="true"
					>
						<div class="modal-dialog">
							<div class="modal-content">
								<div class="modal-header">
									<h4 class="modal-title" id="standard-modalLabel">
										{$_('page.discharge.overview.shouldgeodatabecalculated')}
									</h4>
									<button type="button" class="btn-close" data-bs-dismiss="modal" aria-label={$_('page.general.close')}
									></button>
								</div>
								<div class="modal-body">
									<h5>
										{$_('page.discharge.overview.shouldrecalcbecausenewpoint')}
									</h5>
									<hr />
								</div>
								<div class="modal-footer">
									<button
										type="button"
										class="btn btn-primary"
										data-bs-dismiss="modal"
										disabled={geoCalculateDisabled}
										onclick={calculateGeodatas} data-umami-event="recalculate-modal-yes">{$_('page.general.yes')}</button
									><button type="button" class="btn btn-light" data-bs-dismiss="modal">{$_('page.general.no')}</button>
								</div>
							</div>
							<!-- /.modal-content -->
						</div>
						<!-- /.modal-dialog -->
					</div>

					<div
						id="missinggeodata-modal"
						class="modal fade"
						tabindex="-1"
						role="dialog"
						aria-labelledby="missinggeodata-modal-label"
						aria-hidden="true"
					>
						<div class="modal-dialog">
							<div class="modal-content">
								<div class="modal-header">
									<h4 class="modal-title" id="missinggeodata-modal-label">
										{$_('page.discharge.overview.missinggeodataTitle')}
									</h4>
									<button type="button" class="btn-close" data-bs-dismiss="modal" aria-label={$_('page.general.close')}
									></button>
								</div>
								<div class="modal-body">
									<p>{$_('page.discharge.overview.missingGeodata')}</p>
								</div>
								<div class="modal-footer">
									<button type="button" class="btn btn-light" data-bs-dismiss="modal">{$_('page.general.cancel')}</button>
									<button
										type="button"
										class="btn btn-primary"
										data-bs-dismiss="modal"
										disabled={geoCalculateDisabled}
										onclick={calculateGeodatas} data-umami-event="missinggeodata-modal-calculate"
									>
										{$_('page.discharge.overview.calculateGeodata')}
									</button>
								</div>
							</div>
							<!-- /.modal-content -->
						</div>
						<!-- /.modal-dialog -->
					</div>

					<div
						id="api-error-modal"
						class="modal fade"
						tabindex="-1"
						role="dialog"
						aria-labelledby="api-error-modal-label"
						aria-hidden="true"
					>
						<div class="modal-dialog modal-dialog-centered">
							<div class="modal-content">
								<div class="modal-header text-bg-danger border-0">
									<h4 class="modal-title" id="api-error-modal-label">{$_('page.general.connectionerror')}</h4>
									<button type="button" class="btn-close btn-close-white" data-bs-dismiss="modal" aria-label="${'page.general.close'}"
									></button>
								</div>
								<div class="modal-body">
									<p>{apiErrorMessage}</p>
								</div>
								<div class="modal-footer border-0">
									<button type="button" class="btn btn-danger" data-bs-dismiss="modal">{$_('page.general.close')}</button>
								</div>
							</div>
						</div>
					</div>

					<div
						id="invalid-region-modal"
						class="modal fade"
						tabindex="-1"
						role="dialog"
						aria-labelledby="invalid-region-modal-label"
						aria-hidden="true"
					>
						<div class="modal-dialog modal-dialog-centered">
							<div class="modal-content">
								<div class="modal-header text-bg-danger border-0">
									<h4 class="modal-title" id="invalid-region-modal-label">{$_('page.discharge.overview.invalidRegionTitle')}</h4>
									<button type="button" class="btn-close btn-close-white" data-bs-dismiss="modal" aria-label={$_('page.general.close')}
									></button>
								</div>
								<div class="modal-body">
									<p>{$_('page.discharge.overview.invalidRegionMessage')}</p>
								</div>
								<div class="modal-footer border-0">
									<button type="button" class="btn btn-danger" data-bs-dismiss="modal">{$_('page.general.close')}</button>
								</div>
							</div>
						</div>
					</div>

					<div
						id="catchment-size-info-modal"
						class="modal fade"
						tabindex="-1"
						role="dialog"
						aria-labelledby="catchment-size-info-modal-label"
						aria-hidden="true"
					>
						<div class="modal-dialog modal-dialog-centered">
							<div class="modal-content">
								<div class="modal-header text-bg-warning border-0">
									<h4 class="modal-title" id="catchment-size-info-modal-label">{$_('page.discharge.overview.catchmentSizeInfoTitle')}</h4>
									<button type="button" class="btn-close" data-bs-dismiss="modal" aria-label={$_('page.general.close')}
									></button>
								</div>
								<div class="modal-body">
									<p>
										{$_('page.discharge.overview.catchmentSizeInfoMessage', {
											values: { area: catchmentSizeForInfoModal ?? '-' }
										})}
									</p>
								</div>
								<div class="modal-footer border-0">
									<button type="button" class="btn btn-warning" data-bs-dismiss="modal">{$_('page.general.close')}</button>
								</div>
							</div>
						</div>
					</div>

					<!-- End Modals -->
					<!-- Dropdown -->
					<div class="dropdown align-items-center d-flex d-xl-none">
						<a
							class="dropdown-toggle drop-arrow-none px-2"
							data-bs-toggle="dropdown"
							data-bs-offset="0,10"
							type="button"
							aria-haspopup="false"
							aria-expanded="false"
							aria-label="Tools"
							title="Tools"
						>
							<span class="pt-2 align-middle"> <i class="ri-arrow-down-s-line ms-1 fs-2"></i></span>
						</a>

						<div class="dropdown-menu dropdown-menu-end">
							<!-- item-->

							<button
								type="button"
								onclick={calculateGeodatas}
								data-umami-event="calculate-geodata-dropdown"
								class="dropdown-item"
								disabled={geoCalculateDisabled}
								title={$_('page.discharge.overview.calculateGeodata')}
								aria-label={$_('page.discharge.overview.calculateGeodata')}
							>
								<i class="ti ti-restore me-1 fs-24 align-middle"></i>
								<span class="align-middle">{$_('page.discharge.overview.calculateGeodata')}</span>
							</button>

							<button
								type="submit"
								class="dropdown-item"
								title={$_('page.general.save')} data-umami-event="save-project-dropdown"
								aria-label={$_('page.general.save')}
							>
								<i class="ti ti-device-floppy me-1 fs-24 align-middle"></i>
								<span class="align-middle">{$_('page.general.save')}</span>
							</button>
							<button
								type="button"
								class="dropdown-item"
								onclick={exportProject}
								data-umami-event="export-project-dropdown"
								title={$_('page.discharge.create.exportProject')}
								aria-label={$_('page.discharge.create.exportProject')}
							>
								<i class="ti ti-file-export me-1 fs-24 align-middle"></i>
								<span class="align-middle">{$_('page.discharge.create.exportProject')}</span>
							</button>
							<button
								type="button"
								class="dropdown-item"
								data-bs-toggle="modal"
								data-bs-target="#delete-project-modal" data-umami-event="delete-project-dropdown"
								title={$_('page.general.delete')}
								aria-label={$_('page.general.delete')}
							>
								<i class="ti ti-trash me-1 fs-24 align-middle"></i>
								<span class="align-middle">{$_('page.general.delete')}</span>
							</button>

							<div class="dropdown-divider"></div>
							<a
								href="{base}/discharge/calculation/{data.project.id}"
								type="button"
								class="btn btn-primary bg-gradient rounded-pill align-middle mx-2 my-2 d-flex"
							>
								{$_('page.discharge.calculate')} <i class="ri-arrow-right-line"></i>
							</a>
						</div>
					</div>
					<!-- End dropdown -->

					<div class="d-none d-xl-flex align-items-center gap-2">
						<button
							type="button"
							onclick={calculateGeodatas} data-umami-event="calculate-geodata-button"
							class="btn btn-sm btn-icon btn-ghost-primary d-flex"
							disabled={geoCalculateDisabled}
							title={$_('page.discharge.overview.calculateGeodata')}
							aria-label={$_('page.discharge.overview.calculateGeodata')}
						>
							<i class="ti ti-restore fs-24"></i>
						</button>

						<button
							type="submit"
							class="btn btn-sm btn-icon btn-ghost-primary d-flex" data-umami-event="save-project-button"
							title={$_('page.general.save')}
							aria-label={$_('page.general.save')}
						>
							<i class="ti ti-device-floppy fs-24"></i>
						</button>
						<button
							type="button"
							class="btn btn-sm btn-icon btn-ghost-primary d-flex"
							onclick={exportProject}
							data-umami-event="export-project-button"
							title={$_('page.discharge.create.exportProject')}
							aria-label={$_('page.discharge.create.exportProject')}
						>
							<i class="ti ti-file-export fs-24"></i>
						</button>
						<span
							class="btn btn-sm btn-icon btn-ghost-danger d-flex"
							data-bs-placement="top"
							title={$_('page.general.delete')}
							aria-label={$_('page.general.delete')}
							data-bs-toggle="modal"
							data-bs-target="#delete-project-modal"
						>
							<i class="ti ti-trash fs-20"></i>
						</span>

						|
						<a
							href="{base}/discharge/calculation/{data.project.id}"
							type="button"
							class="btn btn-primary bg-gradient rounded-pill d-none d-xl-flex"
						>
							{$_('page.discharge.calculate')} <i class="ri-arrow-right-line"></i>
						</a>

						<a
							href="{base}/discharge/calculation/{data.project.id}"
							type="button"
							class="btn btn-primary bg-gradient rounded-pill d-flex d-xl-none"
							title={$_('page.discharge.calculate')}
							aria-label={$_('page.discharge.calculate')}
						>
							<i class="ri-arrow-right-line"></i>
						</a>
					</div>
				</div>
			</div>
			<div class="card-body">
				<div class="row">
				<input type="hidden" name="id" value={data.project.id} />
				<div class="col-md-4 overflow-hidden">
						<div class="mb-3">
							<label for="title" class="form-label"
								>{$_('page.discharge.overview.projectTitle')}</label
							>
							<input type="text" name="title" id="title" class="form-control" value={title} />
						</div>

						<div class="mb-3">
							<label for="description" class="form-label"
								>{$_('page.discharge.overview.description')}</label
							>
							<textarea class="form-control" name="description" rows="2">{description}</textarea>
						</div>
						{#if form?.message}
							<p class="text-danger" role="alert">{$_(form.message)}</p>
						{/if}

						<div class="card border-secondary border mt-3">
							<div class="card-body">
								<h3 class="card-title">{$_('page.discharge.geodata')}</h3>
								{#if data.project.isozones_running}
									<p>{$_('page.discharge.overview.isozonesRunning')}</p>
								{:else if !hasCurrentGeodata}
									<p>{$_('page.discharge.overview.missingGeodata')}</p>
								{:else}
									<div class="row g-2">
										<div class="col-5 fw-semibold">
											{$_('page.discharge.overview.catchmentArea')} [km<sup>2</sup>]:
										</div>
										<div class="col-7">
											{Math.round(data.project.catchment_area*10)/10} km<sup>2</sup>
										</div>
										<div class="col-5 fw-semibold">
											{$_('page.discharge.overview.maxFlowLength')} [m]:
										</div>
										<div class="col-7">
											{data.project.channel_length} m
										</div>
										<div class="col-5 fw-semibold">
											{$_('page.discharge.overview.cumulativeFlowLength')} [m]:
										</div>
										<div class="col-7">
											{Math.round(data.project.cummulative_channel_length)} m
										</div>
										<div class="col-5 fw-semibold">
											{$_('page.discharge.overview.heightDifference')} [m]:
										</div>
										<div class="col-7">
											{Math.round(data.project.delta_h)} m
										</div>
										<div class="col-5 fw-semibold">
											{$_('page.discharge.overview.isozones')}:
										</div>
										<div class="col-7">
											<button
												type="button"
												class="btn btn-sm btn-outline-primary"
												onclick={downloadIsozones}
												data-umami-event="download-isozones-button"
											>
												<i class="ti ti-download me-1"></i>
												{$_('page.discharge.overview.download')}
											</button>
										</div>
										<div class="col-5 fw-semibold">
											{$_('page.discharge.overview.catchmentArea')}:
										</div>
										<div class="col-7">
											<button
												type="button"
												class="btn btn-sm btn-outline-primary"
												onclick={downloadCatchment}
											>
												<i class="ti ti-download me-1"></i>
												{$_('page.discharge.overview.download')}
											</button>
										</div>
										<div class="col-5 fw-semibold">
											{$_('page.discharge.overview.channel')}:
										</div>
										<div class="col-7">
											<button
												type="button"
												class="btn btn-sm btn-outline-primary"
												onclick={downloadBranches} 
												data-umami-event="download-branches-button"
											>
												<i class="ti ti-download me-1"></i>
												{$_('page.discharge.overview.download')}
											</button>
										</div>
										<div class="col-5 fw-semibold">
											{$_('page.discharge.create.exportProject')}:
										</div>
										<div class="col-7">
											<button
												type="button"
												class="btn btn-sm btn-outline-primary"
												onclick={exportProject}
												data-umami-event="export-project-geodata-button"
											>
												<i class="ti ti-download me-1"></i>
												{$_('page.discharge.overview.download')}
											</button>
										</div>
									</div>
								{/if}
							</div>
							<!-- end card-body-->
						</div>
					</div>
					<div class="col-md-8">
						<div class="py-2">
							{$_('page.discharge.overview.pourpoint')}:
							{$_(isGlobal ? 'page.discharge.overview.latitude' : 'page.discharge.overview.northing')} {northing}
							/
							{$_(isGlobal ? 'page.discharge.overview.longitude' : 'page.discharge.overview.easting')} {easting}
							<input
								type="hidden"
								name="easting"
								id="easting"
								class="form-control"
								value={easting}
							/>
							<input
								type="hidden"
								name="northing"
								id="northing"
								class="form-control"
								value={northing}
							/>
							<span class="text-muted">({$_('page.discharge.overview.changePoutPoint')})</span>
						</div>
						{#if isGlobal}
							<div class="mb-2">
								<select
									class="form-select form-select-sm w-auto"
									aria-label="Basemap"
									bind:value={globalBasemap}
								>
									<option value="osm">OpenStreetMap</option>
									<option value="opentopomap">OpenTopoMap</option>
								</select>
							</div>
						{/if}
						<div class="d-flex flex-grow-1" style="height:700px;" id="map"></div>
					</div>
				</div>
				<!-- end row-->
			</div>
		</div>
	</form>
	<!-- Warning Header Modal -->
	<div
		id="delete-project-modal"
		class="modal fade"
		tabindex="-1"
		role="dialog"
		aria-labelledby="warning-header-modalLabel"
		aria-hidden="true"
	>
		<div class="modal-dialog">
			<div class="modal-content">
				<div class="modal-header text-bg-warning border-0">
					<h4 class="modal-title" id="warning-header-modalLabel">
						{$_('page.discharge.overview.deleteProject')}
					</h4>
					<button
						type="button" 
						class="btn-close btn-close-white"
						data-bs-dismiss="modal"
						aria-label="${'page.general.close'}"
					></button>
				</div>
				<div class="modal-body">
					<p>
						{$_('page.discharge.overview.shoulddeleteproject', {
							values: { title: data.project.title }
						})}
					</p>
				</div>
				<div class="modal-footer">
					<button type="button" class="btn btn-light" data-bs-dismiss="modal"
						>{$_('page.general.cancel')}</button
					>
					<form method="POST" action="?/delete">
						<button type="submit" class="btn btn-warning">{$_('page.general.delete')}</button>
					</form>
				</div>
			</div>
			<!-- /.modal-content -->
		</div>
		<!-- /.modal-dialog -->
	</div>
	<!-- /.modal -->
</div>
