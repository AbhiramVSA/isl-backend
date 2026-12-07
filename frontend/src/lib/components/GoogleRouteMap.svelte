<script lang="ts">
  import { onMount } from 'svelte';
  import { env } from '$env/dynamic/public';
  import { api } from '$lib/api/client';
  import { loadGoogleMaps } from '$lib/googleMaps';
  import ReportMap from '$lib/components/ReportMap.svelte';
  import type { Location, Report, RouteInfo } from '$lib/types';

  let { report, location = null, track = [] }: { report: Report; location?: Location | null; track?: Location[] } = $props();
  const key = env.PUBLIC_GOOGLE_MAPS_BROWSER_KEY;
  let failed = $state(!key);
  let ready = $state(false);
  let route = $state<RouteInfo | null>(null);
  let container = $state<HTMLDivElement>();
  let map: google.maps.Map;
  let reportMarker: google.maps.Marker;
  let startMarker: google.maps.Marker;
  let accuracyCircle: google.maps.Circle;
  let routeLine: google.maps.Polyline;
  let trackLine: google.maps.Polyline;
  let decodePath: (encoded: string) => google.maps.LatLng[];
  let lastFetch = 0;
  let lastPoint = '';
  let fitted = false;

  const eta = $derived(route ? `${Math.max(1, Math.round(route.duration_seconds / 60))} min · ${(route.distance_meters / 1000).toFixed(1)} km from ${report.office.name}` : '');

  function buildTrackPath(): google.maps.LatLngLiteral[] {
    const pts: google.maps.LatLngLiteral[] = [{ lat: report.initial_latitude, lng: report.initial_longitude }];
    for (const p of track) pts.push({ lat: p.latitude, lng: p.longitude });
    if (location) {
      const last = pts[pts.length - 1];
      if (!last || last.lat !== location.latitude || last.lng !== location.longitude) {
        pts.push({ lat: location.latitude, lng: location.longitude });
      }
    }
    return pts;
  }

  async function refreshRoute() {
    lastFetch = Date.now();
    try { route = await api<RouteInfo>(`/officer/reports/${encodeURIComponent(report.public_id)}/route`); }
    catch { route = null; routeLine?.setPath([]); return; }
    const path = route.encoded_polyline ? decodePath(route.encoded_polyline) : [];
    routeLine.setPath(path);
    if (!fitted && path.length) {
      const bounds = new google.maps.LatLngBounds();
      path.forEach((point) => bounds.extend(point));
      buildTrackPath().forEach((point) => bounds.extend(point));
      map.fitBounds(bounds, 48);
      fitted = true;
    }
  }

  onMount(() => {
    if (!key) return;
    let cancelled = false;
    void (async () => {
      try {
        await loadGoogleMaps(key, () => (failed = true));
        const [{ Map, Circle, Polyline }, { Marker }, { encoding }] = await Promise.all([
          google.maps.importLibrary('maps') as Promise<google.maps.MapsLibrary>,
          google.maps.importLibrary('marker') as Promise<google.maps.MarkerLibrary>,
          google.maps.importLibrary('geometry') as Promise<google.maps.GeometryLibrary>
        ]);
        if (cancelled || !container) return;
        decodePath = encoding.decodePath;
        const office = { lat: report.office.latitude, lng: report.office.longitude };
        const point = { lat: report.initial_latitude, lng: report.initial_longitude };
        map = new Map(container, { center: point, zoom: 14, streetViewControl: false, mapTypeControl: false, fullscreenControl: false });
        new Marker({ map, position: office, title: report.office.name, icon: { path: google.maps.SymbolPath.CIRCLE, scale: 7, fillColor: '#256f83', fillOpacity: 1, strokeColor: '#ffffff', strokeWeight: 2 } });
        startMarker = new Marker({ map, position: point, title: 'Report filed here', visible: false, icon: { path: google.maps.SymbolPath.CIRCLE, scale: 5, fillColor: '#ffffff', fillOpacity: 1, strokeColor: '#d4453b', strokeWeight: 2.5 } });
        reportMarker = new Marker({ map, position: point, title: 'Caller now', icon: { path: google.maps.SymbolPath.CIRCLE, scale: 8, fillColor: '#d4453b', fillOpacity: 1, strokeColor: '#ffffff', strokeWeight: 3 } });
        accuracyCircle = new Circle({ map, center: point, radius: 0, strokeColor: '#d4453b', strokeOpacity: 0.5, strokeWeight: 1, fillColor: '#d4453b', fillOpacity: 0.12, clickable: false });
        routeLine = new Polyline({ map, strokeColor: '#256f83', strokeOpacity: 0.85, strokeWeight: 4 });
        trackLine = new Polyline({
          map,
          strokeColor: '#d4453b',
          strokeOpacity: 0.92,
          strokeWeight: 4,
          icons: [{ icon: { path: google.maps.SymbolPath.FORWARD_CLOSED_ARROW, scale: 2.4, strokeColor: '#ffffff', fillColor: '#d4453b', fillOpacity: 1 }, offset: '100%', repeat: '70px' }]
        });
        ready = true;
      } catch { failed = true; }
    })();
    return () => { cancelled = true; };
  });

  $effect(() => {
    if (!ready) return;
    const latitude = location?.latitude ?? report.initial_latitude;
    const longitude = location?.longitude ?? report.initial_longitude;
    const accuracy = location ? location.accuracy : report.location_accuracy;
    const position = { lat: latitude, lng: longitude };
    reportMarker.setPosition(position);
    accuracyCircle.setCenter(position);
    accuracyCircle.setRadius(accuracy ?? 0);

    const trail = buildTrackPath();
    trackLine.setPath(trail);
    startMarker.setVisible(trail.length > 1);

    const point = `${latitude},${longitude}`;
    const since = Date.now() - lastFetch;
    if ((point !== lastPoint && since > 30000) || since > 60000) {
      lastPoint = point;
      void refreshRoute();
    }
  });
</script>

{#if failed}
  <ReportMap {report} {location} {track} />
{:else}
  <div class="route-map">
    <div class="map" bind:this={container} aria-label="Route and caller movement track"></div>
    <div class="badges">
      {#if track.length > 0}<p class="track-pill" aria-live="polite">Live track · {track.length} {track.length === 1 ? 'point' : 'points'}</p>{/if}
      {#if eta}<p class="eta" aria-live="polite">{eta}</p>{/if}
    </div>
  </div>
{/if}

<style>
  .route-map{position:relative;height:100%;min-height:280px}
  .map{height:100%;min-height:280px;border-radius:10px;overflow:hidden;background:#dce8ea}
  .badges{position:absolute;left:.6rem;bottom:.6rem;display:flex;flex-wrap:wrap;gap:.4rem;pointer-events:none}
  .eta,.track-pill{margin:0;padding:.32rem .65rem;border-radius:999px;background:#ffffffee;box-shadow:0 1px 4px #0003;font-size:.8rem;font-weight:700;color:#173c45}
  .track-pill{color:#a3302a;border:1px solid #efc5c1}
</style>
