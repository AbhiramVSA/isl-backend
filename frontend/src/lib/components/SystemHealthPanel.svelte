<script lang="ts">
  // Every service the console depends on. Collapsed it names what is wrong; /processing#system-health opens it.
  import { onMount } from 'svelte';
  import { page } from '$app/state';
  import { api, errorMessage } from '$lib/api/client';
  import { localDateTime, relativeTime } from '$lib/time';
  import type { FolderHealth, SystemHealth } from '$lib/types';
  import Icon from './Icon.svelte';

  const LOW_DISK_GB = 5;
  type Tone = 'ok' | 'warn' | 'critical';
  type Row = { name: string; tone: Tone; state: string; detail: string };

  let health = $state<SystemHealth | null>(null);
  let error = $state(''); let checking = $state(false);
  let open = $state(false);

  async function check() {
    if (checking) return;
    checking = true;
    try { health = await api<SystemHealth>('/officer/system/health'); error = ''; }
    catch (e) { error = errorMessage(e, 'Service health could not be checked.'); }
    finally { checking = false; }
  }
  onMount(() => {
    open = page.url.hash === '#system-health';
    check();
    const poll = setInterval(() => { if (!document.hidden) check(); }, 60_000);
    return () => clearInterval(poll);
  });

  function folder(name: string, value: FolderHealth): Row {
    const detail = value.free_gb === null ? 'The folder is missing' : `${value.free_gb} GB free`;
    if (!value.writable) return { name, tone: 'critical', state: 'Not writable', detail };
    return (value.free_gb ?? 0) < LOW_DISK_GB ? { name, tone: 'warn', state: 'Low space', detail } : { name, tone: 'ok', state: 'Writable', detail };
  }
  function rowsFor({ database, recognition, push, storage, livekit }: SystemHealth): Row[] {
    const device = !recognition.device ? 'Device unknown' : recognition.device.startsWith('cuda') ? 'GPU / CUDA' : recognition.device.toUpperCase();
    const models = Object.entries(recognition.models).map(([name, model]) => `${name} ${model.error ? 'failing' : model.loaded ? 'loaded' : 'not loaded'}`).join(', ');
    const audio: Record<string, [Tone, string]> = { ready: ['ok', 'Ready'], cold: ['warn', 'Not loaded yet'], degraded: ['warn', 'Degraded'] };
    const [audioTone, audioState] = audio[recognition.audio_status] ?? ['critical', 'Unavailable'];
    const devices = `${push.active_tokens_total} ${push.active_tokens_total === 1 ? 'device' : 'devices'} registered`;
    return [
      { name: 'Database', tone: database.ok ? 'ok' : 'critical', state: database.ok ? 'Connected' : 'Failing', detail: `${database.latency_ms} ms` },
      recognition.reachable
        ? { name: 'Sign recognition', tone: recognition.sign_model_loaded ? 'ok' : 'critical', state: recognition.sign_model_loaded ? 'Loaded' : 'No model loaded', detail: device }
        : { name: 'Sign recognition', tone: 'critical', state: 'Unreachable', detail: recognition.error ?? '' },
      { name: 'Audio models', tone: audioTone, state: audioState, detail: models || recognition.error || '' },
      { name: 'Push notifications', tone: push.configured ? 'ok' : 'warn', state: push.configured ? 'Configured' : 'Off', detail: push.configured || push.project_id_set ? devices : `No Firebase project set, ${devices}` },
      folder('Uploads storage', storage.uploads),
      folder('Recordings storage', storage.recordings),
      { name: 'LiveKit video', tone: livekit.configured ? 'ok' : 'warn', state: livekit.configured ? 'Configured' : 'Not configured', detail: 'Settings only, not contacted' }
    ];
  }
  const rows = $derived(health ? rowsFor(health) : []);
  const problems = $derived(rows.filter((row) => row.tone !== 'ok'));
  const tone = $derived<Tone | 'off'>(error ? 'critical' : !health ? 'off' : problems.some((row) => row.tone === 'critical') ? 'critical' : problems.length ? 'warn' : 'ok');
  const summary = $derived(error ? 'Check failed' : !health ? 'Checking…' : problems.length ? problems.map((row) => `${row.name}: ${row.state.toLowerCase()}`).join(' · ') : 'All services working');
</script>

<details id="system-health" class="panel" bind:open>
  <summary><span class="chevron"><Icon name="chevron" size={16} /></span><h2>System &amp; service health</h2><span class="pill {tone}">{summary}</span></summary>
  <div class="body">
    {#if error}<div class="error" role="alert">{error}{#if health} Showing the last check.{/if}</div>{/if}
    {#if health}
      <ul>{#each rows as row (row.name)}<li><strong>{row.name}</strong><span class="pill {row.tone}">{row.state}</span><small>{row.detail}</small></li>{/each}</ul>
    {/if}
    <div class="foot">
      {#if health}<span class="muted">Checked <time title={localDateTime(health.checked_at)}>{relativeTime(health.checked_at)}</time></span>{/if}
      <button type="button" class="button secondary small" disabled={checking} onclick={check}><Icon name="refresh" size={14} />{checking ? 'Checking…' : 'Check again'}</button>
    </div>
  </div>
</details>

<style>
  details{margin-bottom:1rem;padding:0;scroll-margin-top:4rem}
  summary{display:flex;align-items:center;flex-wrap:wrap;gap:.4rem .7rem;padding:.75rem 1rem;cursor:pointer;list-style:none}
  summary::-webkit-details-marker{display:none}
  h2{margin:0;font-size:1rem}
  .chevron{display:inline-flex;color:var(--muted)}details[open] .chevron{transform:rotate(90deg)}
  summary .pill{white-space:normal}
  .body{display:grid;gap:.9rem;padding:.9rem 1rem 1rem;border-top:1px solid var(--line)}
  ul{list-style:none;display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,230px),1fr));gap:.9rem 1.25rem;margin:0;padding:0}
  li{display:grid;justify-items:start;align-content:start;gap:.3rem;min-width:0;font-size:.9rem}
  small{color:var(--muted);overflow-wrap:anywhere}
  .foot{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:.6rem;font-size:.84rem}
  .foot .button{margin-left:auto}
</style>
