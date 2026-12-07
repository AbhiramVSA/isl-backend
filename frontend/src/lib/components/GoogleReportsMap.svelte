<script lang="ts">
  import { onMount } from 'svelte';
  import { env } from '$env/dynamic/public';
  import { loadGoogleMaps } from '$lib/googleMaps';
  import ReportMap from '$lib/components/ReportMap.svelte';
  import { categoryLabel, type Location, type Priority, type Report } from '$lib/types';

  let {
    reports,
    tracks = {},
    focusReportId = null
  }: {
    reports: Report[];
    tracks?: Record<string, Location[]>;
    focusReportId?: string | null;
  } = $props();

  const key = env.PUBLIC_GOOGLE_MAPS_BROWSER_KEY;
  let failed = $state(!key);
  let ready = $state(false);
  let container = $state<HTMLDivElement>();
  let map: google.maps.Map;
  let PolylineCtor: typeof google.maps.Polyline;
  const markers = new Map<string, google.maps.Marker>();
  const lines = new Map<string, google.maps.Polyline>();
  const colors: Record<Priority, string> = { CRITICAL: '#d4453b', HIGH: '#df8a00', NORMAL: '#2f7180' };

  function pathFor(item: Report): google.maps.LatLngLiteral[] {
    const pts = tracks[item.public_id] ?? [];
    const out: google.maps.LatLngLiteral[] = [{ lat: item.initial_latitude, lng: item.initial_longitude }];
    for (const p of pts) out.push({ lat: p.latitude, lng: p.longitude });
    return out;
  }

  onMount(() => {
    if (!key) return;
    let cancelled = false;
    void (async () => {
      try {
        await loadGoogleMaps(key, () => (failed = true));
        const [{ Map, InfoWindow, Polyline }, { Marker }] = await Promise.all([
          google.maps.importLibrary('maps') as Promise<google.maps.MapsLibrary>,
          google.maps.importLibrary('marker') as Promise<google.maps.MarkerLibrary>
        ]);
        if (cancelled || !container) return;
        PolylineCtor = Polyline;
        map = new Map(container, { center: { lat: 16.506, lng: 80.648 }, zoom: 11, streetViewControl: false, mapTypeControl: false, fullscreenControl: false });
        const info = new InfoWindow();
        const bounds = new google.maps.LatLngBounds();
        for (const item of reports) {
          const path = pathFor(item);
          const position = path[path.length - 1];
          const marker = new Marker({
            map,
            position,
            title: `${item.priority} priority: ${categoryLabel(item.category)}`,
            icon: { path: google.maps.SymbolPath.CIRCLE, scale: 9, fillColor: colors[item.priority], fillOpacity: 1, strokeColor: '#ffffff', strokeWeight: 3 }
          });
          markers.set(item.public_id, marker);
          const line = new PolylineCtor({
            map,
            path: path.length > 1 ? path : [],
            strokeColor: colors[item.priority],
            strokeOpacity: 0.9,
            strokeWeight: 4,
            icons: [{ icon: { path: google.maps.SymbolPath.FORWARD_CLOSED_ARROW, scale: 2.2, strokeColor: '#ffffff', fillColor: colors[item.priority], fillOpacity: 1 }, offset: '100%', repeat: '75px' }]
          });
          lines.set(item.public_id, line);
          const content = document.createElement('div');
          const title = document.createElement('strong');
          title.textContent = categoryLabel(item.category);
          const link = document.createElement('a');
          link.href = `/reports/${encodeURIComponent(item.public_id)}`;
          link.textContent = 'View report';
          content.append(title, document.createElement('br'), `${item.priority === 'NORMAL' ? 'Normal' : item.priority} priority`, document.createElement('br'), link);
          marker.addListener('click', () => { info.setContent(content); info.open({ map, anchor: marker }); });
          path.forEach((pt) => bounds.extend(pt));
        }
        if (reports.length > 1) map.fitBounds(bounds, 48);
        else if (reports.length === 1) { map.setCenter(bounds.getCenter()); map.setZoom(14); }
        ready = true;
      } catch { failed = true; }
    })();
    return () => {
      cancelled = true;
      markers.forEach((m) => m.setMap(null));
      lines.forEach((l) => l.setMap(null));
      markers.clear();
      lines.clear();
    };
  });

  // Update markers and track polylines live as `location.updated` events arrive.
  $effect(() => {
    if (!ready) return;
    for (const item of reports) {
      const path = pathFor(item);
      const latest = path[path.length - 1];
      markers.get(item.public_id)?.setPosition(latest);
      lines.get(item.public_id)?.setPath(path.length > 1 ? path : []);
    }
  });

  $effect(() => {
    if (!ready || !focusReportId) return;
    const item = reports.find((r) => r.public_id === focusReportId);
    if (!item) return;
    const path = pathFor(item);
    if (path.length > 1) {
      const bounds = new google.maps.LatLngBounds();
      path.forEach((pt) => bounds.extend(pt));
      map.fitBounds(bounds, 64);
    } else {
      map.panTo(path[0]);
      map.setZoom(15);
    }
  });
</script>

{#if failed}
  <ReportMap {reports} {tracks} />
{:else}
  <div class="map" bind:this={container} aria-label="Incident locations and live movement tracks map"></div>
{/if}

<style>
  .map{height:100%;min-height:280px;border-radius:10px;overflow:hidden;background:#dce8ea}
  .map :global(.gm-style-iw){color:#173c45}
</style>
