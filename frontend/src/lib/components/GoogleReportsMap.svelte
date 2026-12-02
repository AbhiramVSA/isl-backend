<script lang="ts">
  import { onMount } from 'svelte';
  import { env } from '$env/dynamic/public';
  import { loadGoogleMaps } from '$lib/googleMaps';
  import ReportMap from '$lib/components/ReportMap.svelte';
  import { categoryLabel, type Priority, type Report } from '$lib/types';

  let { reports }: { reports: Report[] } = $props();
  const key = env.PUBLIC_GOOGLE_MAPS_BROWSER_KEY;
  let failed = $state(!key);
  let container = $state<HTMLDivElement>();
  const colors: Record<Priority, string> = { CRITICAL: '#d4453b', HIGH: '#df8a00', NORMAL: '#2f7180' };

  onMount(() => {
    if (!key) return;
    let cancelled = false;
    void (async () => {
      try {
        await loadGoogleMaps(key, () => (failed = true));
        const [{ Map, InfoWindow }, { Marker }] = await Promise.all([
          google.maps.importLibrary('maps') as Promise<google.maps.MapsLibrary>,
          google.maps.importLibrary('marker') as Promise<google.maps.MarkerLibrary>
        ]);
        if (cancelled || !container) return;
        const map = new Map(container, { center: { lat: 16.506, lng: 80.648 }, zoom: 11, streetViewControl: false, mapTypeControl: false, fullscreenControl: false });
        const info = new InfoWindow();
        const bounds = new google.maps.LatLngBounds();
        for (const item of reports) {
          const position = { lat: item.initial_latitude, lng: item.initial_longitude };
          const marker = new Marker({
            map, position, title: `${item.priority} priority: ${categoryLabel(item.category)}`,
            icon: { path: google.maps.SymbolPath.CIRCLE, scale: 9, fillColor: colors[item.priority], fillOpacity: 1, strokeColor: '#ffffff', strokeWeight: 3 }
          });
          // Built as DOM, not HTML: the category is caller-supplied text.
          const content = document.createElement('div');
          const title = document.createElement('strong'); title.textContent = categoryLabel(item.category);
          const link = document.createElement('a'); link.href = `/reports/${encodeURIComponent(item.public_id)}`; link.textContent = 'View report';
          content.append(title, document.createElement('br'), `${item.priority === 'NORMAL' ? 'Normal' : item.priority} priority`, document.createElement('br'), link);
          marker.addListener('click', () => { info.setContent(content); info.open({ map, anchor: marker }); });
          bounds.extend(position);
        }
        if (reports.length > 1) map.fitBounds(bounds, 48);
        else if (reports.length === 1) { map.setCenter(bounds.getCenter()); map.setZoom(14); }
      } catch { failed = true; }
    })();
    return () => { cancelled = true; };
  });
</script>

{#if failed}
  <ReportMap {reports} />
{:else}
  <div class="map" bind:this={container} aria-label="Incident locations map"></div>
{/if}

<style>
  .map{height:100%;min-height:280px;border-radius:10px;overflow:hidden;background:#dce8ea}
  .map :global(.gm-style-iw){color:#173c45}
</style>
