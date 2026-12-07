<script lang="ts">
  import { onMount } from 'svelte';
  import { goto } from '$app/navigation';
  import { api, errorMessage, qs, saveBlob } from '$lib/api/client';
  import { auth } from '$lib/auth.svelte';
  import { csvFile } from '$lib/csv';
  import { connection } from '$lib/realtime.svelte';
  import { refreshOnVoiceEvents } from '$lib/liveRefresh.svelte';
  import { toast } from '$lib/toast.svelte';
  import { localDateTime, parseApiTime, relativeTime } from '$lib/time';
  import { needLabel, priorityLabel, type AmbientAlert, type AudioModelHealth, type JobPage, type PipelineConfig, type PipelineOverview, type TopLabel, type VoiceAlert } from '$lib/types';
  import { capitalize, durationLabel, pct } from '$lib/voice';
  import ClipPlayer from '$lib/components/ClipPlayer.svelte';
  import Icon from '$lib/components/Icon.svelte';
  import Modal from '$lib/components/Modal.svelte';
  import PipelineChart from '$lib/components/PipelineChart.svelte';
  import VoiceReadout from '$lib/components/VoiceReadout.svelte';
  import VoiceTester from '$lib/components/VoiceTester.svelte';

  const ranges = [[1, '24 hours'], [7, '7 days'], [30, '30 days']] as const;
  let days = $state<1 | 7 | 30>(1);
  let overview = $state<PipelineOverview | null>(null);
  let overviewError = $state('');
  // Jobs whose latest attempt failed, which is what /processing lists. The totals count every attempt.
  let failedNow = $state<number | null>(null);
  let testerOpen = $state(false);
  let refreshing = $state(false);

  // A slow answer for an old range or filter must not replace a newer one.
  let overviewRequest = 0;
  async function loadOverview() {
    const request = ++overviewRequest;
    refreshing = true;
    try {
      const [next, failed] = await Promise.all([
        api<PipelineOverview>(`/officer/pipelines/overview${qs({ days })}`),
        api<JobPage>('/officer/pipelines/jobs?status=failed&limit=1').catch(() => null)
      ]);
      if (request !== overviewRequest) return;
      overview = next; overviewError = '';
      if (failed) failedNow = failed.total;
    } catch (e) { if (request === overviewRequest) overviewError = errorMessage(e, 'Voice detection status is unavailable.'); }
    finally { if (request === overviewRequest) refreshing = false; }
  }
  function setDays(value: 1 | 7 | 30) { days = value; loadOverview(); }

  // --- feed ----------------------------------------------------------------
  const PAGE = 25; const MAX = 200;
  const levels = [['', 'All levels'], ['critical', 'Critical'], ['elevated', 'Elevated'], ['low', 'Low']] as const;
  let feed = $state<'distress' | 'all'>('distress');
  let level = $state<'' | 'critical' | 'elevated' | 'low'>('');
  let keyword = $state('');
  let limit = $state(PAGE);
  let alerts = $state<VoiceAlert[]>([]);
  let feedLoading = $state(true); let feedError = $state('');
  // The server has no keyword filter, so this narrows the newest clips it can send.
  const shown = $derived(keyword ? alerts.filter((clip) => clip.keywords.includes(keyword)) : alerts);

  let feedRequest = 0;
  async function loadFeed() {
    const request = ++feedRequest;
    try {
      const next = await api<VoiceAlert[]>(`/officer/voice/alerts?distress_only=${feed === 'distress'}&limit=${keyword ? MAX : limit}${level ? `&level=${level}` : ''}`);
      if (request === feedRequest) { alerts = next; feedError = ''; }
    } catch (e) { if (request === feedRequest) feedError = errorMessage(e, 'Voice alerts are unavailable.'); }
    finally { if (request === feedRequest) feedLoading = false; }
  }
  function refilter() { limit = PAGE; feedLoading = true; alerts = []; loadFeed(); }
  function pickKeyword(value: string) {
    keyword = keyword === value ? '' : value;
    // A mild keyword such as "stop" does not raise an alert on its own.
    if (keyword) { feed = 'all'; level = ''; document.getElementById('feed-title')?.scrollIntoView({ block: 'start' }); }
    refilter();
  }

  function exportCsv() {
    const header = ['reference_code', 'recorded_at', 'office', 'distress_level', 'distress_score', 'scream', 'fear', 'keywords', 'language', 'transcript', 'priority_escalated'];
    const rows = shown.map((clip) => [clip.reference_code ?? clip.report_id, parseApiTime(clip.recorded_at).toISOString(), clip.office_name, clip.distress_level, clip.distress_score, clip.scream, clip.fear, clip.keywords.join('; '), clip.language, clip.transcript, clip.priority_escalated]);
    saveBlob(csvFile([header, ...rows]), `equal-voice-alerts-${new Date().toISOString().slice(0, 16).replace(/[-:]/g, '').replace('T', '-')}.csv`);
  }

  // --- callers with no open report -------------------------------------------
  let ambient = $state<AmbientAlert[]>([]);
  let ambientError = $state(false);
  // A refresh that started before an alert was handled must not bring it back.
  let ambientRequest = 0;
  async function loadAmbient() {
    const request = ++ambientRequest;
    try {
      const next = await api<AmbientAlert[]>('/officer/voice/ambient-alerts');
      if (request === ambientRequest) { ambient = next; ambientError = false; }
    } catch { if (request === ambientRequest) ambientError = true; }
  }
  // As on the report page: no call link for someone who cannot take a voice call.
  const canCall = (alert: AmbientAlert) => !alert.safety_needs.some((need) => need === 'deaf' || need === 'non_speaking');
  let handling = $state<{ key: string; action: 'open-report' | 'dismiss' } | null>(null);
  async function openCase(alert: AmbientAlert) {
    handling = { key: alert.key, action: 'open-report' };
    try {
      const opened = await api<{ report_id: string; reference_code: string }>(`/officer/voice/ambient-alerts/${alert.key}/open-report`, { method: 'POST' });
      toast.success(`Emergency case ${opened.reference_code} opened.`);
      await goto(`/reports/${opened.report_id}`);
    } catch (e) { toast.error(errorMessage(e, 'The case could not be opened.')); loadAmbient(); }
    finally { handling = null; }
  }
  async function dismiss(alert: AmbientAlert) {
    handling = { key: alert.key, action: 'dismiss' };
    try { await api(`/officer/voice/ambient-alerts/${alert.key}/dismiss`, { method: 'POST' }); ambient = ambient.filter((item) => item.key !== alert.key); }
    catch (e) { toast.error(errorMessage(e, 'The alert could not be dismissed.')); }
    finally { handling = null; loadAmbient(); }
  }

  // --- detection settings ------------------------------------------------------
  const sliders = [
    ['audio_scream_threshold', 'Scream or crying', 'How sure the sound model must be. Real screams scored 25–58%, normal speech under 1%.'],
    ['audio_fear_threshold', 'Fearful voice', 'How sure the emotion model must be that the caller sounds afraid.'],
    ['audio_distress_threshold', 'Combined distress score', 'Sounds, voice and emergency words together.']
  ] as const;
  let settingsOpen = $state(false); let saving = $state(false); let settingsError = $state('');
  let draft = $state<PipelineConfig | null>(null); let original: PipelineConfig | null = null;
  function openSettings() {
    if (!overview) return;
    original = { ...overview.config }; draft = { ...overview.config }; settingsError = ''; settingsOpen = true;
  }
  async function saveSettings(event: SubmitEvent) {
    event.preventDefault();
    if (!draft || !original) return;
    // Only what was changed here, so another admin's edit is not undone.
    const before = original;
    const changes = Object.fromEntries(Object.entries(draft).filter(([name, value]) => value !== before[name as keyof PipelineConfig]));
    saving = true; settingsError = '';
    try {
      const config = await api<PipelineConfig>('/officer/voice/config', { method: 'PATCH', body: JSON.stringify(changes) });
      if (overview) overview.config = config;
      settingsOpen = false;
      toast.success('Detection settings saved. They apply to the next clip.');
    } catch (e) { settingsError = errorMessage(e, 'The settings could not be saved.'); }
    finally { saving = false; }
  }

  function refresh() { loadOverview(); loadFeed(); loadAmbient(); }
  onMount(refresh);
  refreshOnVoiceEvents(refresh);

  // --- health --------------------------------------------------------------
  const statusText: Record<string, { label: string; tone: string; note: string }> = {
    ready: { label: 'Ready', tone: 'ok', note: 'All audio models are loaded.' },
    cold: { label: 'Cold', tone: 'warn', note: 'Models are not loaded yet. The first clip will take longer.' },
    degraded: { label: 'Degraded', tone: 'warn', note: 'At least one model is failing, so some signals are missing.' },
    unavailable: { label: 'Unavailable', tone: 'critical', note: 'Audio scoring is not answering. New clips will fail until it is back.' }
  };
  const health = $derived(overview?.service_health);
  const status = $derived(statusText[health?.audio_status ?? ''] ?? statusText.unavailable);
  const device = $derived(!health?.device ? null : health.device.startsWith('cuda') ? 'GPU / CUDA' : health.device.toUpperCase());
  function modelState(model: AudioModelHealth | undefined): [string, string] {
    if (!model) return ['Unknown', 'off'];
    if (model.error) return ['Error', 'critical'];
    return model.loaded ? ['Loaded', 'ok'] : ['Not loaded', 'warn'];
  }
  const chips = $derived(health ? [
    ...([['sounds', 'AST Sounds'], ['emotion', 'wav2vec2 Emotion'], ['speech', 'Whisper Speech']] as const).map(([key, name]) => {
      const [text, tone] = modelState(health.models[key]);
      return { name, text, tone, title: health.models[key]?.error ?? health.models[key]?.name ?? '' };
    }),
    { name: 'Sign Recognition', text: !health.reachable ? 'Unknown' : health.sign_model_loaded ? 'Loaded' : 'Not loaded', tone: !health.reachable ? 'off' : health.sign_model_loaded ? 'ok' : 'warn', title: '' }
  ] : []);
  const totals = $derived(overview?.totals);
</script>

<svelte:head><title>Voice detection · Equal</title></svelte:head>

{#snippet topList(title: string, items: TopLabel[])}
  <section>
    <h3>{title}</h3>
    {#each items as item (item.label)}
      <div class="top-row"><span class="top-label">{capitalize(item.label)}</span><span class="top-track"><span style:width={pct(item.max_score)}></span></span><b>{pct(item.max_score)}</b><small>{item.count} {item.count === 1 ? 'clip' : 'clips'}</small></div>
    {:else}<p class="muted">None in this period.</p>{/each}
  </section>
{/snippet}

<div class="page-head">
  <div>
    <h1>Voice detection</h1>
    <p><span class="live" class:off={!connection.connected}>{connection.connected ? 'Live' : 'Connecting…'}</span> Screams, fearful voices and emergency words heard in caller audio.</p>
  </div>
  <div class="page-actions">
    <div class="segmented" role="group" aria-label="Time range">{#each ranges as [value, label] (value)}<button type="button" aria-pressed={days === value} onclick={() => setDays(value)}>{label}</button>{/each}</div>
    <button class="button secondary" disabled={refreshing} onclick={refresh}><Icon name="refresh" size={16} />{refreshing ? 'Refreshing…' : 'Refresh'}</button>
    {#if auth.can('offices.manage')}<button class="button secondary" disabled={!overview} onclick={openSettings}><Icon name="edit" size={16} />Detection settings</button>{/if}
    <button class="button" aria-expanded={testerOpen} aria-controls="tester" onclick={() => (testerOpen = !testerOpen)}><Icon name="mic" size={16} />{testerOpen ? 'Close tester' : 'Test voice pipeline'}</button>
  </div>
</div>

{#if ambient.length}
  <section class="ambient" aria-labelledby="ambient-title">
    <h2 id="ambient-title"><Icon name="alert" size={20} />Unfiled ambient distress</h2>
    <p>Critical distress heard in the last hour on phones of signed-in callers with no open report, so no officer is assigned.{#if ambientError} This list could not be refreshed.{/if}</p>
    <ul>
      {#each ambient as alert (alert.key)}
        <li>
          <div class="ambient-head"><strong>{alert.reporter_name || `Caller #${alert.user_id}`}</strong>{#if alert.reporter_phone}{#if canCall(alert)}<a href={`tel:${alert.reporter_phone}`}>{alert.reporter_phone}</a>{:else}<span>{alert.reporter_phone}</span>{/if}{/if}<time title={localDateTime(alert.detected_at)}>{relativeTime(alert.detected_at)}</time><span>Scream {pct(alert.scream)} · Fear {pct(alert.fear)}{alert.keywords.length ? ` · Keywords: ${alert.keywords.join(', ')}` : ''}</span></div>
          {#if alert.safety_needs.length}<ul class="needs" aria-label="Caller needs">{#each alert.safety_needs as need (need)}<li>{needLabel[need] ?? need}</li>{/each}</ul>{/if}
          {#if alert.transcript}<q>{alert.transcript}</q>{/if}
          {#if alert.has_audio}<div class="clip"><ClipPlayer path={`/officer/voice/ambient-alerts/${alert.key}/audio`} /></div>{:else}<span class="muted">The recording is no longer on the server.</span>{/if}
          {#if auth.can('reports.respond')}
            <div class="ambient-actions">
              <button class="button danger small" disabled={handling !== null} onclick={() => openCase(alert)}>{handling?.key === alert.key && handling.action === 'open-report' ? 'Opening…' : 'Open emergency case'}</button>
              <button class="button secondary small" disabled={handling !== null} onclick={() => dismiss(alert)}>{handling?.key === alert.key && handling.action === 'dismiss' ? 'Dismissing…' : 'Dismiss'}</button>
            </div>
          {/if}
          {#if alert.last_report_id}<a href={`/reports/${alert.last_report_id}`}>Open their last report{alert.last_reference_code ? `, ${alert.last_reference_code}` : ''}</a>{/if}
        </li>
      {/each}
    </ul>
  </section>
{:else if ambientError}<div class="error gap" role="alert">Distress from callers without a report could not be checked.</div>{/if}

<div id="tester">
  {#if testerOpen}
    <section class="panel tester" aria-labelledby="tester-title">
      <h2 id="tester-title">Test the voice pipeline</h2>
      <p class="muted">Runs a clip through the live models. It is not saved and alerts nobody.</p>
      <VoiceTester thresholds={overview?.config} ontested={loadOverview} />
    </section>
  {/if}
</div>

{#if overviewError}<div class="error gap" role="alert">{overviewError}{#if overview} Showing the last numbers received.{/if}</div>{/if}

{#if overview && totals && health}
  <section class="panel health" aria-label="Recognition service">
    <div class="health-main">
      <span class="pill {status.tone}">Audio: {status.label}</span>
      {#if device}<span class="pill plain">{device}</span>{/if}
      <span>{health.reachable ? status.note : 'The recognition service cannot be reached.'}</span>
    </div>
    {#if !overview.config.audio_analysis_enabled}<p class="problem">Audio scoring is turned off on this server. New clips are stored but not scored.</p>{/if}
    {#if health.error}<p class="problem">{health.error}</p>{/if}
    <ul class="models">{#each chips as chip (chip.name)}<li title={chip.title}><span>{chip.name}</span><span class="pill {chip.tone}">{chip.text}</span></li>{/each}</ul>
    <p class="muted tuning">Last inference {durationLabel(health.last_inference_ms)} · Alerts at scream ≥ {pct(overview.config.audio_scream_threshold)}, fear ≥ {pct(overview.config.audio_fear_threshold)}, composite ≥ {pct(overview.config.audio_distress_threshold)} · <a href="/processing#system-health">System &amp; service health</a></p>
  </section>

  <section class="stats" aria-label="Totals, all time">
    <div class="stat"><span>Clips analysed</span><strong>{totals.audio_analyzed.toLocaleString()}</strong><small>of {totals.audio_clips.toLocaleString()} received</small></div>
    <div class="stat" class:alert={totals.distress_24h > 0}><span>Distress alerts</span><strong>{totals.distress_alerts.toLocaleString()}</strong><small>{totals.distress_24h ? `+${totals.distress_24h}` : 'None'} in the last 24 h</small></div>
    <div class="stat"><span>Avg audio latency</span><strong>{durationLabel(overview.by_pipeline.audio.avg_ms)}</strong><small>per scored clip</small></div>
    <div class="stat"><span>Pipeline success rate</span><strong>{totals.done + totals.failed ? `${totals.success_rate}%` : '—'}</strong><small>audio and sign</small></div>
    <a class="stat" href="/processing?status=running"><span>Running now</span><strong>{totals.running}</strong><small>{totals.runs_24h} started in 24 h</small></a>
    <a class="stat" class:alert={!!failedNow} href="/processing?status=failed"><span>Failed runs</span><strong>{failedNow ?? '—'}</strong><small>still failing, see why</small></a>
  </section>

  <div class="insights">
    <section class="panel" aria-labelledby="trend-title">
      <h2 id="trend-title">Activity, last {ranges.find(([value]) => value === overview?.days)?.[1]}</h2>
      <PipelineChart data={overview.timeline} hourly={overview.days === 1} />
    </section>
    <section class="panel tops" aria-label="What was heard">
      {@render topList('Top distress sounds', overview.top_sounds.slice(0, 5))}
      {@render topList('Top emotions', overview.top_emotions.slice(0, 5))}
      <section>
        <h3>Emergency keywords</h3>
        <div class="keywords">{#each overview.top_keywords as item (item.keyword)}<button type="button" class="chip" aria-pressed={keyword === item.keyword} onclick={() => pickKeyword(item.keyword)}>{item.keyword} <b>{item.count}</b></button>{:else}<p class="muted">None in this period.</p>{/each}</div>
      </section>
    </section>
  </div>
{:else if !overviewError}
  <div class="skeleton gap"></div><div class="skeleton gap" style="height:300px"></div>
{/if}

<section aria-labelledby="feed-title">
  <div class="feed-head">
    <h2 id="feed-title">Caller audio</h2>
    <div class="filters">
      <div class="chips" role="group" aria-label="Clips to show">
        <button type="button" class="chip" aria-pressed={feed === 'distress'} onclick={() => { feed = 'distress'; refilter(); }}>Distress alerts</button>
        <button type="button" class="chip" aria-pressed={feed === 'all'} onclick={() => { feed = 'all'; refilter(); }}>All analysed clips</button>
      </div>
      <div class="chips" role="group" aria-label="Distress level">
        {#each levels as [value, label] (value)}<button type="button" class="chip" aria-pressed={level === value} onclick={() => { level = value; refilter(); }}>{label}</button>{/each}
      </div>
      {#if keyword}<button type="button" class="chip" aria-label={`Stop filtering by ${keyword}`} onclick={() => pickKeyword(keyword)}>Keyword: {keyword} <Icon name="close" size={12} /></button>{/if}
      {#if auth.can('reports.export')}<button type="button" class="button secondary small" disabled={feedLoading || !shown.length} title="Exports the clips listed below" onclick={exportCsv}><Icon name="download" size={14} />Export CSV</button>{/if}
    </div>
  </div>

  {#if feedError}<div class="error gap" role="alert">{feedError}</div>{/if}
  {#if feedLoading}<div class="skeleton" style="height:220px"></div>
  {:else if shown.length}
    <ul class="feed">
      {#each shown as clip (clip.history_id)}
        <li class="panel">
          <header>
            <a href={`/reports/${clip.report_id}`}><strong>{clip.reference_code ?? clip.report_id.slice(0, 8)}</strong>{clip.report_title ? ` · ${clip.report_title}` : ''}</a>
            <span class="pill {clip.report_priority.toLowerCase()}">{priorityLabel[clip.report_priority]} priority</span>
            {#if clip.priority_escalated}<span class="pill warn plain">Priority raised</span>{/if}
            <span class="where">{clip.office_name} · <time title={localDateTime(clip.recorded_at)}>{relativeTime(clip.recorded_at)}</time></span>
          </header>
          <VoiceReadout analysis={clip} path={`/officer/reports/${clip.report_id}/audio/${clip.history_id}`} thresholds={overview?.config} />
        </li>
      {/each}
    </ul>
    {#if !keyword && alerts.length >= limit && limit < MAX}<button class="button secondary more" onclick={() => { limit = Math.min(MAX, limit + PAGE); loadFeed(); }}>Show older clips</button>{/if}
  {:else if !feedError}
    <div class="empty">{keyword ? `“${keyword}” was not heard in the newest ${alerts.length} clips.` : feed === 'distress' ? 'No distress heard in caller audio with these filters.' : 'No analysed clips with these filters.'}</div>
  {/if}
</section>

<Modal bind:open={settingsOpen} title="Detection settings" description="For every office, from the next clip on. Clips already scored keep their result.">
  {#if draft}
    <form id="voice-settings" class="settings" onsubmit={saveSettings}>
      <label class="check"><input type="checkbox" bind:checked={draft.audio_analysis_enabled} />Analyse caller audio</label>
      {#if !draft.audio_analysis_enabled}<p class="problem">New clips will be stored but not scored, so nobody is alerted to distress.</p>{/if}
      {#each sliders as [name, label, help] (name)}
        <label class="field"><span class="slider-head">{label}<output>{pct(draft[name])}</output></span><input type="range" min="0.05" max="0.99" step="0.01" aria-describedby={`${name}-help`} bind:value={draft[name]} /><small id={`${name}-help`}>{help}</small></label>
      {/each}
      <p class="muted">A clip at or above any of these raises its report one priority level and alerts the office. Lower catches more and gives more false alarms. Clear emergency words, and clips the service itself rates elevated or critical, always alert.</p>
      {#if settingsError}<div class="error" role="alert">{settingsError}</div>{/if}
    </form>
  {/if}
  {#snippet footer()}
    <button type="button" class="button secondary" onclick={() => (settingsOpen = false)}>Cancel</button>
    <button type="submit" form="voice-settings" class="button" disabled={saving}>{saving ? 'Saving…' : 'Save settings'}</button>
  {/snippet}
</Modal>

<style>
  .gap{margin-bottom:1rem}
  .live{display:inline-flex;align-items:center;gap:.35rem;margin-right:.3rem;font-size:.75rem;font-weight:800;color:var(--green);background:var(--green-soft);padding:.15rem .55rem;border-radius:999px}
  .live::before{content:'';width:7px;height:7px;border-radius:50%;background:currentColor}
  .live.off{color:#6b4000;background:var(--amber-soft)}
  .segmented{display:flex;border:1px solid var(--line-strong);border-radius:8px;overflow:hidden;background:var(--surface)}
  .segmented button{border:0;background:transparent;padding:.5rem .85rem;font-size:.9rem;font-weight:700;color:var(--ink-2);cursor:pointer}
  .segmented button[aria-pressed='true']{background:var(--navy);color:#fff}
  .tester{margin-bottom:1.25rem}.tester h2{margin:0;font-size:1.05rem}.tester>p{margin:.25rem 0 1rem}

  .ambient{margin-bottom:1.25rem;padding:1.15rem;border:1px solid #efc5c1;border-radius:var(--radius);background:var(--red-soft)}
  .ambient h2{display:flex;align-items:center;gap:.5rem;margin:0;font-size:1.15rem;color:#922b26}
  .ambient>p{margin:.35rem 0 .9rem;max-width:75ch;color:var(--ink-2)}
  .ambient>ul{display:grid;gap:.5rem;max-height:520px;margin:0;padding:0;overflow-y:auto;list-style:none}
  .ambient>ul>li{display:grid;justify-items:start;gap:.35rem;padding:.75rem .9rem;border-radius:8px;background:var(--surface);overflow-wrap:anywhere}
  .ambient-head{display:flex;flex-wrap:wrap;gap:.2rem .75rem;font-size:.9rem}.ambient-head time,.ambient-head span{color:var(--ink-2)}
  .ambient a{font-size:.9rem;font-weight:700;color:var(--blue)}
  .needs{list-style:none;margin:0;padding:0;display:flex;flex-wrap:wrap;gap:.35rem}
  .needs li{background:var(--amber-soft);color:#6b4000;font-weight:800;font-size:.78rem;border-radius:999px;padding:.2rem .6rem}
  .clip{width:min(100%,440px)}.ambient-actions{display:flex;flex-wrap:wrap;gap:.5rem}
  .settings{display:grid;gap:1.1rem}.settings p{margin:0;font-size:.88rem;line-height:1.45}
  .slider-head{display:flex;justify-content:space-between}.slider-head output{font-variant-numeric:tabular-nums}
  .settings .field input{min-height:28px;padding:0;border:0;accent-color:var(--blue)}

  .health{display:grid;gap:.75rem;margin-bottom:1rem}
  .health p{margin:0}
  .health-main{display:flex;align-items:center;flex-wrap:wrap;gap:.5rem .6rem}
  .problem{color:#922b26;overflow-wrap:anywhere}
  .models{list-style:none;display:flex;flex-wrap:wrap;gap:.4rem 1.5rem;margin:0;padding:0}
  .models li{display:flex;align-items:center;gap:.5rem;font-size:.88rem;font-weight:650}
  .tuning{font-size:.84rem}
  .stats{grid-template-columns:repeat(6,minmax(0,1fr))}.stat{align-content:start}

  .insights{display:grid;grid-template-columns:minmax(0,1fr) 340px;gap:1rem;align-items:start;margin-bottom:1.75rem}
  .insights>*{min-width:0}
  .insights h2{margin:0 0 .8rem;font-size:1.05rem}
  .tops{display:grid;gap:1.25rem}
  h3{margin:0 0 .5rem;font-size:.92rem}.tops p{margin:0;font-size:.88rem}
  .top-row{display:grid;grid-template-columns:minmax(0,1fr) 70px 2.6rem 3.6rem;align-items:center;gap:.5rem;padding:.2rem 0;font-size:.86rem}
  .top-label{overflow-wrap:anywhere}
  .top-track{height:8px;border-radius:4px;background:#e9eef0;overflow:hidden}.top-track span{display:block;height:100%;border-radius:4px;background:#2a78d6}
  .top-row b,.top-row small{text-align:right;font-variant-numeric:tabular-nums}.top-row small{color:var(--muted)}

  .keywords,.chips,.filters{display:flex;flex-wrap:wrap;gap:.4rem}
  .filters{gap:.5rem 1.25rem}
  .chip{display:inline-flex;align-items:center;gap:.35rem;min-height:34px;border:1px solid var(--line-strong);background:var(--surface);color:var(--ink-2);border-radius:999px;padding:.3rem .75rem;font-size:.84rem;font-weight:650;cursor:pointer}
  .chip:hover{border-color:var(--blue);color:var(--blue)}
  .chip[aria-pressed='true']{background:var(--navy);border-color:var(--navy);color:#fff}
  .feed-head{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:.75rem 1.25rem;margin-bottom:.9rem}
  .feed-head h2{margin:0;font-size:1.2rem;scroll-margin-top:4rem}
  .feed{list-style:none;display:grid;gap:.9rem;margin:0;padding:0}
  .feed li{min-width:0}
  .feed header{display:flex;align-items:center;flex-wrap:wrap;gap:.4rem .6rem;margin-bottom:1rem;padding-bottom:.8rem;border-bottom:1px solid var(--line)}
  .feed header a{text-decoration:none;overflow-wrap:anywhere}.feed header a:hover{text-decoration:underline}
  .where{margin-left:auto;color:var(--muted);font-size:.84rem}
  .more{display:flex;margin:1rem auto 0}

  @media(max-width:1200px){.stats{grid-template-columns:repeat(3,minmax(0,1fr))}.insights{grid-template-columns:minmax(0,1fr)}.tops{grid-template-columns:repeat(auto-fit,minmax(min(100%,260px),1fr))}}
  @media(max-width:560px){.stats{grid-template-columns:1fr 1fr}.where{margin-left:0;width:100%}.segmented{width:100%}.segmented button{flex:1}}
</style>
