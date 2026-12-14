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
					<div class="d-flex flex-grow-1" style="height:700px;" id="map"></div>
				</div>
			</div>
			<!-- end row-->
		</div>
	</div>
</div>
