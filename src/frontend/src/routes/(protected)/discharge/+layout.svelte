<script lang="ts">
	import pageTitle from '$lib/page/pageTitle';
	import { onMount } from 'svelte';

	let { children } = $props();

	$pageTitle = 'HydroCalc';

	onMount(async () => {});
</script>

<div class="page-container">
	<div class="d-flex gap-2">
		{@render children()}
	</div>
</div>
<!-- container -->
