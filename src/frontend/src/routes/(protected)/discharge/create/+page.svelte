<script lang="ts">
	import pageTitle from '$lib/page/pageTitle';
	import type { ActionData } from './$types';
	import { onMount } from 'svelte';
	import { Map, View, Feature } from 'ol';
	import { Tile as TileLayer, Vector as VectorLayer } from 'ol/layer';
	import { Point } from 'ol/geom';
	import { Vector as VectorSource } from 'ol/source';
	import Stroke from 'ol/style/Stroke';
	import Fill from 'ol/style/Fill';
	import CircleStyle from 'ol/style/Circle.js';
	import Style from 'ol/style/Style';
	import OSM from 'ol/source/OSM';
	import { defaults as defaultControls, ScaleLine } from 'ol/control';
	import { fromLonLat, toLonLat } from 'ol/proj';
	import '../../../../../node_modules/ol/ol.css';
	import { _ } from 'svelte-i18n';

	let { form }: { form: ActionData } = $props();
	$pageTitle = $_('page.discharge.title') + '-' + $_('page.discharge.create.createproject');

	let easting = $state<number | undefined>(7.438632);
	let northing = $state<number | undefined>(46.951083);
	let map: Map;
	const marker = new Feature<Point>();

	$effect(() => {
		marker.setGeometry(
			easting !== undefined && northing !== undefined
				? new Point(fromLonLat([easting, northing]))
				: undefined
		);
	});

	let searchQuery = $state('');
	let searchResults = $state<{ place_id: number; display_name: string; lat: string; lon: string }[]>([]);
	let searchMessage = $state('');
	let searchRequest = 0;
	let nextSearchAt = 0;

	// Nominatim policy: explicit searches only (no autocomplete), at most 1 request per second.
	// shortcut: the limit is per browser tab; proxy and cache searches server-side if AUGUR traffic grows.
	async function searchPlace() {
		const query = searchQuery.trim();
		const request = ++searchRequest;
		searchMessage = '';
		searchResults = [];
		if (query.length < 3) return;
		const wait = Math.max(0, nextSearchAt - Date.now());
		nextSearchAt = Date.now() + wait + 1000;
		if (wait) await new Promise((resolve) => setTimeout(resolve, wait));
		if (request !== searchRequest) return; // A newer search replaced this one before it was sent.
		try {
			const response = await fetch(
				'https://nominatim.openstreetmap.org/search?' +
					new URLSearchParams({ format: 'json', q: query, limit: '5' })
			);
			if (!response.ok) throw new Error(`Nominatim returned HTTP ${response.status}`);
			const results = await response.json();
			if (request !== searchRequest) return;
			searchResults = results;
			if (!searchResults.length) searchMessage = $_('page.discharge.create.searchNoResults');
		} catch (error) {
			if (request !== searchRequest) return;
			console.error('Place search failed', error);
			searchMessage = $_('page.discharge.create.searchError');
		}
	}

	function selectPlace({ lat, lon }: { lat: string; lon: string }) {
		easting = Number(Number(lon).toFixed(6));
		northing = Number(Number(lat).toFixed(6));
		map?.getView().animate({ center: fromLonLat([easting, northing]), zoom: 14 });
		searchResults = [];
	}

	function centerOnCoordinates() {
		if (easting !== undefined && northing !== undefined) {
			map?.getView().setCenter(fromLonLat([easting, northing]));
		}
	}

	onMount(() => {
		const stroke = new Stroke({ color: 'black', width: 2 });
		const fill = new Fill({ color: 'blue' });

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

		map = new Map({
			target: 'map',
			controls: defaultControls().extend([
				new ScaleLine({
					units: 'metric'
				})
			]),
			layers: [new TileLayer({ source: new OSM({ wrapX: false }) }), vectorLayer],
			view: new View({ center: fromLonLat([7.438632, 46.951083]), zoom: 5 })
		});

		map.on('singleclick', ({ coordinate }) => {
			searchResults = [];
			const [longitude, latitude] = toLonLat(coordinate);
			easting = Number(longitude.toFixed(6));
			northing = Number(latitude.toFixed(6));
		});
		return () => map.setTarget(undefined);
	});
</script>

<svelte:head>
	<title>{$pageTitle} | AUGUR</title>
</svelte:head>

<div class="flex-grow-1 card">
	<div class="h-100">
		<div class="card-header py-2 px-3 border-bottom">
			<div class="d-flex align-items-center justify-content-between py-1">
				<div class="d-flex align-items-center gap-2">
					<h3 class="my-0 lh-base">{$_('page.discharge.create.createproject')}</h3>
				</div>
			</div>
		</div>
		<div class="card-body">
			<div class="row">
				<div class="col-lg-3">
					<form method="post">
						<div class="mb-3">
							<label for="title" class="form-label"
								>{$_('page.discharge.overview.projectTitle')}</label
							>
							<input type="text" name="title" id="title" class="form-control" required />
						</div>

						<div class="mb-3">
							<label for="description" class="form-label"
								>{$_('page.discharge.overview.description')}</label
							>
							<textarea class="form-control" name="description" rows="2"></textarea>
						</div>

						<div class="mb-3">
							<div class="row">
								<div class="col-md-6">
									<label for="easting" class="form-label">{$_('page.discharge.overview.longitude')}</label>
									<input
										type="number"
										step="any"
										min="-180"
										max="180"
										required
										name="easting"
										id="easting"
										class="form-control"
										bind:value={easting}
										onchange={centerOnCoordinates}
									/>
								</div>
								<div class="col-md-6">
									<label for="northing" class="form-label">{$_('page.discharge.overview.latitude')}</label>
									<input
										type="number"
										step="any"
										min="-80"
										max="84"
										required
										name="northing"
										id="northing"
										class="form-control"
										bind:value={northing}
										onchange={centerOnCoordinates}
									/>
								</div>
							</div>
						</div>

						{#if form?.message}
							<p class="text-danger" role="alert">{$_(form.message)}</p>
						{/if}
						<button type="submit" class="btn btn-primary" data-umami-event="create-project-button">{$_('page.general.save')}</button>
					</form>
				</div>
				<!-- end col -->
				<div class="col-lg-9">
					<div class="py-2">
						{$_('page.discharge.overview.pourpoint')}
						<span class="text-muted">({$_('page.discharge.overview.changePoutPoint')})</span>
					</div>
					<form
						class="position-relative mb-2"
						role="search"
						onsubmit={(event) => {
							event.preventDefault();
							searchPlace();
						}}
					>
						<div class="input-group">
							<span class="input-group-text" aria-hidden="true">
								<svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor">
									<path
										d="M15.5 14h-.79l-.28-.27C15.41 12.59 16 11.11 16 9.5 16 5.91 13.09 3 9.5 3S3 5.91 3 9.5 5.91 16 9.5 16c1.61 0 3.09-.59 4.23-1.57l.27.28v.79l5 4.99L20.49 19l-4.99-5zm-6 0C7.01 14 5 11.99 5 9.5S7.01 5 9.5 5 14 7.01 14 9.5 11.99 14 9.5 14z"
									/>
								</svg>
							</span>
							<input
								type="search"
								class="form-control"
								placeholder={$_('page.discharge.create.searchPlace')}
								aria-label={$_('page.discharge.create.searchPlace')}
								autocomplete="off"
								bind:value={searchQuery}
								onkeydown={(event) => event.key === 'Escape' && (searchResults = [])}
							/>
							<button type="submit" class="btn btn-primary">{$_('page.discharge.create.search')}</button>
						</div>
						{#if searchResults.length}
							<div class="list-group position-absolute w-100 shadow bg-body" style="z-index: 1000;">
								{#each searchResults as place (place.place_id)}
									<button
										type="button"
										class="list-group-item list-group-item-action"
										onclick={() => selectPlace(place)}>{place.display_name}</button
									>
								{/each}
								<small class="list-group-item text-muted"
									>Search by <a href="https://nominatim.openstreetmap.org/" target="_blank" rel="noopener"
										>Nominatim</a
									>, data &copy;
									<a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener"
										>OpenStreetMap contributors</a
									></small
								>
							</div>
						{:else if searchMessage}
							<p class="text-muted small mt-1 mb-0" role="status">{searchMessage}</p>
						{/if}
					</form>
					<div class="d-flex flex-grow-1" style="height:700px;" id="map"></div>
				</div>
			</div>
			<!-- end row-->
		</div>
	</div>
</div>
