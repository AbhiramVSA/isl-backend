<script lang="ts">
  import { onMount, untrack } from 'svelte';
  import { api, errorMessage } from '$lib/api/client';
  import { connection } from '$lib/realtime.svelte';
  import GoogleReportsMap from '$lib/components/GoogleReportsMap.svelte';
  import { categoryLabel, priorityLabel, type Location, type Priority, type Report, type ReportsPage } from '$lib/types';
  import { relativeTime } from '$lib/time';

  let reports = $state<Report[]>([]);
  let tracks = $state<Record<string, Location[]>>({});
  let focusReportId = $state<string | null>(null);
  let error = $state('');
  let loading = $state(true);
  let shown = $state<Record<Priority, boolean>>({ CRITICAL: true, HIGH: true, NORMAL: true });
  let unclaimedOnly = $state(false);

  async function load() {
    try {
      const [page, loadedTracks] = await Promise.all([
        api<ReportsPage>('/officer/reports?page_size=100&open_only=true'),
        api<Record<string, Location[]>>('/officer/map/tracks').catch(() => ({}))
      ]);
      reports = page.items;
      tracks = loadedTracks;
      error = '';
    } catch (e) {
      error = errorMessage(e, 'Map is unavailable.');
    } finally {
      loading = false;
    }
  }

  onMount(load);

  $effect(() => {
    const event = connection.lastEvent;
    const type = event?.type;
    if (type === 'location.updated' && typeof event?.report_id === 'string' && event.location) {
      const rid = event.report_id;
      const pt = event.location as Location;
      untrack(() => {
        const existing = tracks[rid] ?? [];
        tracks = { ...tracks, [rid]: [...existing.slice(-119), pt] };
      });
      return;
    }
    if (typeof type === 'string' && type.startsWith('report.')) untrack(load);
  });

  const visible = $derived(reports.filter((r) => shown[r.priority] && (!unclaimedOnly || !r.assigned_officer)));
  const count = (p: Priority) => reports.filter((r) => r.priority === p && (!unclaimedOnly || !r.assigned_officer)).length;
  // Redraw markers only when the filtered set of reports changes; track updates happen in place.
  const mapKey = $derived(visible.map((r) => r.public_id + r.status).join());
</script>

<svelte:head><title>Live map · Equal</title></svelte:head>
<div class="page-head">
  <div>
    <h1>Live map</h1>
    <p>Open reports and live caller movement tracks for your offices. Updates in real time.</p>
  </div>
</div>

{#if loading}<div class="skeleton map-loading"></div>
{:else if error && !reports.length}<div class="error" role="alert">{error}</div>
{:else}
  {#if error}<div class="error" role="alert">{error} Showing the last loaded reports.</div>{/if}
  <div class="toolbar" role="group" aria-label="Show on map">
    {#each ['CRITICAL', 'HIGH', 'NORMAL'] as const as p (p)}
      <button class="toggle {p.toLowerCase()}" aria-pressed={shown[p]} onclick={() => (shown[p] = !shown[p])}>{priorityLabel[p]} <b>{count(p)}</b></button>
    {/each}
    <button class="toggle" aria-pressed={unclaimedOnly} onclick={() => (unclaimedOnly = !unclaimedOnly)}>Unclaimed only</button>
  </div>
  <div class="layout">
    <div class="map-panel">{#key mapKey}<GoogleReportsMap reports={visible} {tracks} {focusReportId} />{/key}</div>
    <aside class="list" aria-label="Reports on the map">
      {#if visible.length}
        <ul>
          {#each visible as r (r.public_id)}
            {@const pts = tracks[r.public_id] ?? []}
            <li>
              <div class="item">
                <button type="button" class="focus-btn" onclick={() => (focusReportId = r.public_id)}>
                  <span class="dot {r.priority.toLowerCase()}" aria-hidden="true"></span>
                  <span class="text">
                    <strong>{r.title || categoryLabel(r.category)}</strong>
                    <small>{priorityLabel[r.priority]} · {r.assigned_officer ? r.assigned_officer.name : 'Unclaimed'} · {relativeTime(pts.at(-1)?.recorded_at ?? r.created_at)}</small>
                    {#if pts.length > 0}<span class="track-tag">Live track · {pts.length} {pts.length === 1 ? 'pt' : 'pts'}</span>{/if}
                  </span>
                </button>
                <a class="open-link" href={`/reports/${r.public_id}`}>Open</a>
              </div>
            </li>
          {/each}
        </ul>
      {:else}<p class="muted">Nothing matches these filters.</p>{/if}
    </aside>
  </div>
{/if}

<style>
  .toolbar{display:flex;flex-wrap:wrap;gap:.5rem;margin-bottom:.8rem}
  .toggle{display:inline-flex;align-items:center;gap:.4rem;border:1px solid var(--line-strong);background:var(--surface);color:var(--ink-2);border-radius:999px;padding:.4rem .85rem;font:inherit;font-weight:700;font-size:.85rem;cursor:pointer}
  .toggle b{font-variant-numeric:tabular-nums}
  .toggle[aria-pressed='true']{background:var(--navy);border-color:var(--navy);color:#fff}
  .toggle::before{content:'';width:9px;height:9px;border-radius:50%;background:transparent}
  .toggle.critical::before{background:var(--red)}.toggle.high::before{background:var(--amber)}.toggle.normal::before{background:var(--blue)}
  .toggle:focus-visible{box-shadow:var(--focus);outline:0}
  .layout{display:grid;grid-template-columns:minmax(0,1fr) 320px;gap:1rem}
  .map-panel{height:calc(100vh - 230px);min-height:480px}
  .map-loading{height:600px}
  .list{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);overflow:auto;max-height:calc(100vh - 230px)}
  .list ul{list-style:none;margin:0;padding:0}
  .list li{border-top:1px solid var(--line)}
  .list li:first-child{border-top:0}
  .item{display:flex;align-items:center;gap:.4rem;padding:.55rem .7rem}
  .item:hover{background:var(--surface-2)}
  .focus-btn{flex:1;min-width:0;display:flex;gap:.55rem;align-items:flex-start;text-align:left;background:transparent;border:0;padding:.15rem;cursor:pointer}
  .open-link{flex:0 0 auto;font-size:.8rem;font-weight:700;color:var(--blue);text-decoration:none;padding:.3rem .5rem;border-radius:6px}
  .open-link:hover{background:var(--blue-soft)}
  .text{display:grid;gap:.12rem;min-width:0}
  .text strong{font-size:.9rem}
  .text small{color:var(--muted);font-size:.78rem}
  .track-tag{display:inline-flex;align-items:center;gap:.3rem;width:fit-content;margin-top:.15rem;font-size:.72rem;font-weight:750;color:#a3302a;background:var(--red-soft);padding:.12rem .48rem;border-radius:999px}
  .dot{width:9px;height:9px;border-radius:50%;margin-top:.38rem;flex:0 0 auto;background:var(--blue)}.dot.high{background:var(--amber)}.dot.critical{background:var(--red)}
  .muted{padding:1rem}
  @media(max-width:900px){.layout{grid-template-columns:1fr}.map-panel{height:60vh;min-height:360px}.list{max-height:none}}
</style>
