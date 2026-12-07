<script lang="ts">
  import { onMount } from 'svelte';
  import { categoryLabel, type Location, type Report } from '$lib/types';
  import 'maplibre-gl/dist/maplibre-gl.css';

  let {
    report,
    location = null,
    track = [],
    reports = [],
    tracks = {}
  }: {
    report?: Report;
    location?: Location | null;
    track?: Location[];
    reports?: Report[];
    tracks?: Record<string, Location[]>;
  } = $props();

  let container: HTMLDivElement;
  let map = $state.raw<import('maplibre-gl').Map | null>(null);
  let loaded = $state(false);
  let livePin = $state.raw<import('maplibre-gl').Marker | null>(null);
  let reportPins = new Map<string, import('maplibre-gl').Marker>();

  type LineFeature = { type: 'Feature'; properties: { priority: string }; geometry: { type: 'LineString'; coordinates: [number, number][] } };
  type LineCollection = { type: 'FeatureCollection'; features: LineFeature[] };

  function trackGeoJson(): LineCollection {
    const features: LineFeature[] = [];
    if (report) {
      const coords: [number, number][] = [[report.initial_longitude, report.initial_latitude]];
      for (const p of track) coords.push([p.longitude, p.latitude]);
      if (location) {
        const last = coords[coords.length - 1];
        if (!last || last[0] !== location.longitude || last[1] !== location.latitude) {
          coords.push([location.longitude, location.latitude]);
        }
      }
      if (coords.length > 1) {
        features.push({
          type: 'Feature',
          properties: { priority: report.priority },
          geometry: { type: 'LineString', coordinates: coords }
        });
      }
    } else {
      for (const item of reports) {
        const pts = tracks[item.public_id] ?? [];
        if (!pts.length) continue;
        const coords: [number, number][] = [[item.initial_longitude, item.initial_latitude]];
        for (const p of pts) coords.push([p.longitude, p.latitude]);
        if (coords.length > 1) {
          features.push({
            type: 'Feature',
            properties: { priority: item.priority },
            geometry: { type: 'LineString', coordinates: coords }
          });
        }
      }
    }
    return { type: 'FeatureCollection', features };
  }

  $effect(() => {
    const data = trackGeoJson();
    if (loaded && map) {
      const src = map.getSource('caller-tracks') as import('maplibre-gl').GeoJSONSource | undefined;
      src?.setData(data);
    }
    if (livePin && location && map) {
      livePin.setLngLat([location.longitude, location.latitude]);
      if (!livePin.getElement().isConnected) livePin.addTo(map);
    }
    if (!report) {
      for (const item of reports) {
        const pts = tracks[item.public_id];
        const latest = pts?.at(-1);
        const pin = reportPins.get(item.public_id);
        if (pin && latest) pin.setLngLat([latest.longitude, latest.latitude]);
      }
    }
  });

  onMount(() => {
    let cancelled = false;
    void (async () => {
      const maplibre = await import('maplibre-gl');
      if (cancelled) return;
      const center: [number, number] = report
        ? [location?.longitude ?? report.initial_longitude, location?.latitude ?? report.initial_latitude]
        : reports.length
          ? [reports[0].initial_longitude, reports[0].initial_latitude]
          : [80.648, 16.506];
      const instance = new maplibre.Map({
        container,
        center,
        zoom: report ? 14 : 11,
        style: {
          version: 8,
          sources: {
            osm: {
              type: 'raster',
              tiles: ['https://tile.openstreetmap.org/{z}/{x}/{y}.png'],
              tileSize: 256,
              attribution: '© OpenStreetMap contributors'
            }
          },
          layers: [{ id: 'osm', type: 'raster', source: 'osm' }]
        }
      });
      map = instance;
      instance.on('load', () => {
        if (cancelled) return;
        instance.addSource('caller-tracks', { type: 'geojson', data: trackGeoJson() });
        instance.addLayer({
          id: 'caller-tracks-line',
          type: 'line',
          source: 'caller-tracks',
          paint: { 'line-color': '#d4453b', 'line-width': 4, 'line-opacity': 0.9 }
        });
        loaded = true;
      });

      const markers = report ? [report] : reports;
      for (const item of markers) {
        const latest = tracks[item.public_id]?.at(-1);
        const lng = latest?.longitude ?? item.initial_longitude;
        const lat = latest?.latitude ?? item.initial_latitude;
        const node = document.createElement('button');
        node.className = `map-marker ${item.priority.toLowerCase()}`;
        node.setAttribute('aria-label', `${item.priority} priority: ${categoryLabel(item.category)}`);
        const content = document.createElement('div');
        const title = document.createElement('strong');
        title.textContent = categoryLabel(item.category);
        const link = document.createElement('a');
        link.href = `/reports/${encodeURIComponent(item.public_id)}`;
        link.textContent = 'View report';
        content.append(title, document.createElement('br'), `${item.priority === 'NORMAL' ? 'Normal' : item.priority} priority`, document.createElement('br'), link);
        const popup = new maplibre.Popup({ offset: 18 }).setDOMContent(content);
        const pin = new maplibre.Marker({ element: node }).setLngLat([lng, lat]).setPopup(popup).addTo(instance);
        reportPins.set(item.public_id, pin);
      }
      if (report) {
        const pin = new maplibre.Marker({ color: '#d4453b' }).setLngLat(location ? [location.longitude, location.latitude] : center);
        pin.getElement().title = 'Caller now';
        if (location) pin.addTo(instance);
        livePin = pin;
      }
    })();
    return () => {
      cancelled = true;
      reportPins.clear();
      map?.remove();
      map = null;
    };
  });
</script>

<div class="map" bind:this={container} aria-label="Incident location and live movement track map"></div>

<style>
  .map{height:100%;min-height:280px;border-radius:10px;overflow:hidden;background:#dce8ea}
  :global(.map-marker){width:24px;height:24px;border:3px solid white;border-radius:50%;background:#2f7180;box-shadow:0 1px 5px #0008;cursor:pointer}
  :global(.map-marker.high){background:#df8a00}
  :global(.map-marker.critical){background:#d4453b}
</style>
