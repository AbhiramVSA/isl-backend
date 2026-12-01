<script lang="ts">
  import { onMount, untrack } from 'svelte';
  import { api, errorMessage } from '$lib/api/client';
  import { auth } from '$lib/auth.svelte';
  import { connection } from '$lib/realtime.svelte';
  import { toast } from '$lib/toast.svelte';
  import { duty, dutyLabel, fieldLocation } from '$lib/officer.svelte';
  import { categoryLabel, priorityLabel, statusLabel, type Report, type ReportsPage } from '$lib/types';
  import { relativeTime } from '$lib/time';
  import Icon from '$lib/components/Icon.svelte';
  import Modal from '$lib/components/Modal.svelte';

  let reports = $state<Report[]>([]); let loading = $state(true); let error = $state(''); let busy = $state('');
  const mine = $derived(reports.filter((r) => r.assigned_officer?.id === auth.profile?.id));

  async function load() {
    try {
      reports = (await api<ReportsPage>('/officer/reports?page_size=100&open_only=true')).items;
      error = '';
      // Still on the way to someone after a reload: keep sharing position.
      if (mine.some((r) => r.status === 'RESPONDING')) fieldLocation.start();
    } catch (e) { error = errorMessage(e, 'Your reports could not be loaded.'); }
    finally { loading = false; }
  }
  onMount(load);
  $effect(() => {
    const type = connection.lastEvent?.type;
    if (typeof type === 'string' && type.startsWith('report.')) untrack(load);
  });

  const next = (r: Report) =>
    r.status === 'ACKNOWLEDGED' || r.status === 'ASSIGNED' ? { action: 'respond', label: 'I’m on my way' }
    : r.status === 'RESPONDING' ? { action: 'arrive', label: 'I’ve arrived' }
    : null;
  async function step(r: Report, action: string) {
    busy = r.public_id;
    try {
      await api(`/officer/reports/${r.public_id}/${action}`, { method: 'POST' });
      if (action === 'respond') fieldLocation.start();
      if (action === 'arrive' && !mine.some((m) => m.public_id !== r.public_id && m.status === 'RESPONDING')) fieldLocation.stop();
      toast.success(action === 'respond' ? 'Marked on the way. The caller can see you are coming.' : 'Marked on scene.');
      await load();
    } catch (e) { toast.error(errorMessage(e, 'That could not be saved.')); }
    finally { busy = ''; }
  }
  const directions = (r: Report) => `https://www.google.com/maps/dir/?api=1&destination=${r.initial_latitude},${r.initial_longitude}`;

  let handoverOpen = $state(false); let handoverNote = $state('');
  async function handover(event: SubmitEvent) {
    event.preventDefault();
    busy = 'handover';
    try {
      const result = await duty.handover(handoverNote.trim());
      toast.success(`${result.handed_over} report${result.handed_over === 1 ? '' : 's'} handed over. You are off duty.${result.kept_on_scene ? ` ${result.kept_on_scene} on-scene report${result.kept_on_scene === 1 ? ' stays' : 's stay'} with you.` : ''}`);
      handoverOpen = false; handoverNote = '';
      await load();
    } catch (e) { toast.error(errorMessage(e, 'The handover could not be saved.')); }
    finally { busy = ''; }
  }
</script>

<svelte:head><title>Field view · Equal</title></svelte:head>
<div class="page-head"><div><h1>My cases</h1><p>{duty.status ? dutyLabel[duty.status] : ''}{mine.length ? ` · ${mine.length} open` : ''}</p></div>
  <a class="button secondary" href="/phrases"><Icon name="cards" size={16} />Phrase cards</a>
</div>

{#if fieldLocation.sharing}<p class="sharing" role="status"><span class="pulse" aria-hidden="true"></span>Sharing your location with callers you are on the way to.</p>{/if}
{#if fieldLocation.error}<p class="error" role="alert">{fieldLocation.error}</p>{/if}

{#if loading}<div class="skeleton" style="height:220px"></div>
{:else if error && !reports.length}<div class="error" role="alert">{error}</div>
{:else if !mine.length}
  <div class="empty"><p>No reports assigned to you.</p><a class="button" href="/dashboard">Find one in the queue</a></div>
{:else}
  <ul class="cases">
    {#each mine as r (r.public_id)}
      {@const n = next(r)}
      <li class="case {r.priority.toLowerCase()}">
        <a class="title" href={`/reports/${r.public_id}`}><span class="pri">{priorityLabel[r.priority]}</span><strong>{r.title || categoryLabel(r.category)}</strong></a>
        <p class="meta">{statusLabel[r.status]} · {r.location_label || r.office.name} · {relativeTime(r.created_at)}</p>
        {#if r.awaiting_reply}<p class="flag">The caller wrote to you and is waiting for a reply.</p>{/if}
        {#if r.caller_safe}<p class="flag ok">The caller says they are safe now.</p>{/if}
        <div class="actions">
          {#if n}<button class="button big" disabled={busy === r.public_id} onclick={() => step(r, n.action)}>{busy === r.public_id ? 'Saving…' : n.label}</button>
          {:else if r.status === 'ARRIVED'}<a class="button big success" href={`/reports/${r.public_id}`}>Resolve with outcome</a>{/if}
          <a class="button secondary big" href={directions(r)} target="_blank" rel="noreferrer"><Icon name="map" size={18} />Directions</a>
          <a class="button secondary big" href={`/reports/${r.public_id}#casework-title`}>Message the caller</a>
        </div>
      </li>
    {/each}
  </ul>
{/if}

{#if duty.status && duty.status !== 'off_duty'}
  <section class="panel end">
    <h2>End of shift</h2>
    <p class="muted">Hands every report not yet on scene back to the queue with your note, and sets you off duty.</p>
    <button class="button secondary" onclick={() => (handoverOpen = true)}>Hand over and go off duty</button>
  </section>
{/if}

<Modal bind:open={handoverOpen} size="sm" title="Hand over your reports" description="The next officer sees this note on each report.">
  <form class="handover" onsubmit={handover}>
    <label class="field">Handover note<textarea rows="4" bind:value={handoverNote} required maxlength="1000" placeholder="Where things stand and what still needs doing."></textarea></label>
    <button class="button" disabled={busy === 'handover' || !handoverNote.trim()}>{busy === 'handover' ? 'Handing over…' : 'Hand over'}</button>
  </form>
</Modal>

<style>
  .sharing{display:flex;align-items:center;gap:.5rem;color:#176247;font-weight:700;margin:0 0 1rem}
  .pulse{width:10px;height:10px;border-radius:50%;background:#2fa36b;box-shadow:0 0 0 0 #2fa36b88;animation:pulse 1.6s infinite}
  @keyframes pulse{to{box-shadow:0 0 0 10px #2fa36b00}}
  @media (prefers-reduced-motion:reduce){.pulse{animation:none}}
  .cases{list-style:none;margin:0;padding:0;display:grid;gap:1rem}
  .case{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);padding:1.1rem}
  .case.high{border-color:#e9c48a}.case.critical{border-color:#e7aaa5}
  .title{display:grid;gap:.2rem;text-decoration:none;color:inherit}
  .title strong{font-size:1.2rem}
  .pri{font-size:.75rem;font-weight:800;letter-spacing:.05em;text-transform:uppercase;color:var(--blue)}
  .high .pri{color:#8a5100}.critical .pri{color:var(--red)}
  .meta{color:var(--muted);margin:.35rem 0 0}
  .flag{margin:.6rem 0 0;font-weight:700;color:#14506a}.flag.ok{color:#176247}
  .actions{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:.6rem;margin-top:1rem}
  .big{min-height:52px;justify-content:center;font-size:1rem}
  .end{margin-top:1.5rem}
  .handover{display:grid;gap:.9rem}
</style>
