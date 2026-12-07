<script lang="ts">
  import { untrack } from 'svelte';
  import { page } from '$app/state';
  import { afterNavigate, goto } from '$app/navigation';
  import { api, errorMessage, qs } from '$lib/api/client';
  import { auth } from '$lib/auth.svelte';
  import { refreshOnVoiceEvents } from '$lib/liveRefresh.svelte';
  import { toast } from '$lib/toast.svelte';
  import { localDateTime, relativeTime } from '$lib/time';
  import { pipelineStatusClass, pipelineStatusLabel, rerunPath, type DashboardJob, type JobPage, type PipelineOverview } from '$lib/types';
  import { asLevel, distressClass, distressLabel, durationLabel, pct } from '$lib/voice';
  import Icon from '$lib/components/Icon.svelte';
  import Modal from '$lib/components/Modal.svelte';
  import Pagination from '$lib/components/Pagination.svelte';
  import SystemHealthPanel from '$lib/components/SystemHealthPanel.svelte';

  const PAGE_SIZE = 50;
  const RERUN_MAX = 200; // the most the server lists at once
  const statuses = [['all', 'All'], ['failed', 'Failed'], ['running', 'Running'], ['done', 'Done']] as const;
  const pipelines = [['all', 'All pipelines'], ['audio', 'Audio scoring'], ['sign', 'Sign transcription']] as const;

  // The URL holds the filters, so a link can open this page on just the failures.
  const params = $derived(page.url.searchParams);
  const status = $derived(statuses.find(([value]) => value === params.get('status'))?.[0] ?? 'all');
  const pipeline = $derived(pipelines.find(([value]) => value === params.get('pipeline'))?.[0] ?? 'all');
  const distress = $derived(params.get('distress') === '1');
  const q = $derived((params.get('q') ?? '').slice(0, 200));
  const pageNumber = $derived(Math.max(1, Math.floor(Number(params.get('page'))) || 1));
  const filtered = $derived(status !== 'all' || pipeline !== 'all' || distress || q !== '');
  const query = $derived(qs({ status, pipeline, distress_only: distress, q, limit: PAGE_SIZE, offset: (pageNumber - 1) * PAGE_SIZE }));

  function show(changes: Partial<{ status: string; pipeline: string; distress: boolean; q: string; page: number }>) {
    const next = { status, pipeline, distress, q, page: 1, ...changes };
    return goto(`/processing${qs({ status: next.status === 'all' ? '' : next.status, pipeline: next.pipeline === 'all' ? '' : next.pipeline, distress: next.distress ? 1 : '', q: next.q, page: next.page > 1 ? next.page : '' })}`, { replaceState: true, keepFocus: true, noScroll: true });
  }
  let search = $state(untrack(() => q));
  let searchTimer: ReturnType<typeof setTimeout> | undefined;
  function typed() { clearTimeout(searchTimer); searchTimer = setTimeout(() => show({ q: search.trim() }), 300); }
  function clearFilters() { clearTimeout(searchTimer); search = ''; show({ status: 'all', pipeline: 'all', distress: false, q: '' }); }
  // Links and the back button change the filters too; our own goto must not overwrite what is being typed.
  afterNavigate(({ type }) => { if (type !== 'goto') search = q; });
  $effect(() => () => clearTimeout(searchTimer));

  let jobs = $state<DashboardJob[]>([]); let total = $state(0);
  let failedNow = $state<number | null>(null);
  let overview = $state<PipelineOverview | null>(null);
  let loading = $state(true); let error = $state('');
  const key = (job: DashboardJob) => `${job.report_id}/${job.pipeline}/${job.target}`;

  let request = 0;
  async function loadJobs() {
    const current = ++request;
    try {
      const next = await api<JobPage>(`/officer/pipelines/jobs${query}`);
      if (current !== request) return;
      jobs = next.items; total = next.total; error = '';
      // Jobs can leave a filter while its last page is open.
      if (!jobs.length && total && pageNumber > 1) show({ page: Math.ceil(total / PAGE_SIZE) });
    } catch (e) { if (current === request) error = errorMessage(e, 'Processing status is unavailable.'); }
    finally { if (current === request) loading = false; }
  }
  async function loadTotals() {
    api<JobPage>('/officer/pipelines/jobs?status=failed&limit=1').then((failed) => { failedNow = failed.total; }).catch(() => { /* the tile shows a dash */ });
    try { overview = await api<PipelineOverview>('/officer/pipelines/overview?days=1'); } catch { /* the list below still works */ }
  }
  function refresh() { loadJobs(); loadTotals(); }
  $effect(() => { void query; untrack(() => { loading = true; loadJobs(); }); });
  $effect(() => { untrack(loadTotals); });
  refreshOnVoiceEvents(refresh, 30_000);

  // --- run again -----------------------------------------------------------
  const canRun = $derived(auth.can('reports.respond'));
  let rerunning = $state('');
  async function rerun(job: DashboardJob) {
    rerunning = key(job);
    try { await api(rerunPath(job.report_id, job), { method: 'POST' }); toast.success(`${job.name} queued for ${job.reference_code ?? 'the report'}.`); await loadJobs(); }
    catch (e) { toast.error(errorMessage(e, 'Could not start that step.')); }
    finally { rerunning = ''; }
  }
  let batch = $state<DashboardJob[]>([]); let batchTotal = $state(0); let batchOpen = $state(false);
  let preparing = $state(false); let queued = $state<number | null>(null);
  async function prepareBatch() {
    preparing = true;
    try {
      const failed = await api<JobPage>(`/officer/pipelines/jobs${qs({ status: 'failed', pipeline, distress_only: distress, q, limit: RERUN_MAX })}`);
      batch = failed.items; batchTotal = failed.total;
      if (batch.length) batchOpen = true; else toast.show('Nothing to run again. No failed jobs match these filters.');
    } catch (e) { toast.error(errorMessage(e, 'The failed jobs could not be listed.')); }
    finally { preparing = false; }
  }
  async function runBatch() {
    let failures = 0; let reason = '';
    queued = 0;
    for (const job of batch) {
      try { await api(rerunPath(job.report_id, job), { method: 'POST' }); }
      catch (e) { failures += 1; reason = errorMessage(e, 'Unknown reason.'); }
      queued += 1;
    }
    queued = null; batchOpen = false;
    if (failures) toast.error(`${batch.length - failures} queued, ${failures} could not be started. Last reason: ${reason}`);
    else toast.success(`${batch.length} ${batch.length === 1 ? 'job' : 'jobs'} queued.`);
    refresh();
  }
  const totals = $derived(overview?.totals);
</script>

<svelte:head><title>Processing · Equal</title></svelte:head>
<div class="page-head">
  <div><h1>Processing</h1><p>Every sign transcription and audio scoring job, with its latest result.</p></div>
  <div class="page-actions">
    <a class="button secondary" href="/voice"><Icon name="mic" size={16} />Voice detection</a>
    {#if canRun}<button class="button" disabled={preparing || queued !== null || failedNow === 0} onclick={prepareBatch}><Icon name="refresh" size={16} />{preparing ? 'Checking…' : 'Run all failed again'}</button>{/if}
  </div>
</div>

<SystemHealthPanel />

<section class="stats" aria-label="Totals, all time. Every attempt counts as a run.">
  <div class="stat"><span>Total runs</span><strong>{totals?.total_runs.toLocaleString() ?? '—'}</strong><small>{totals ? `${totals.runs_24h} in the last 24 h` : 'all time'}</small></div>
  <a class="stat" href="/processing?status=running"><span>Running</span><strong>{totals?.running ?? '—'}</strong><small>right now</small></a>
  <a class="stat" href="/processing?status=done"><span>Done</span><strong>{totals?.done.toLocaleString() ?? '—'}</strong><small>successful runs</small></a>
  <a class="stat" class:alert={!!failedNow} href="/processing?status=failed"><span>Failed</span><strong>{failedNow ?? '—'}</strong><small>{totals ? `now, ${totals.failed} failed runs in total` : 'still failing'}</small></a>
  <div class="stat"><span>Success rate</span><strong>{totals && totals.done + totals.failed ? `${totals.success_rate}%` : '—'}</strong><small>of finished runs</small></div>
  <div class="stat"><span>Avg latency</span><strong>{durationLabel(totals?.avg_ms)}</strong><small>{overview ? `audio ${durationLabel(overview.by_pipeline.audio.avg_ms)}, sign ${durationLabel(overview.by_pipeline.sign.avg_ms)}` : 'per successful run'}</small></div>
</section>

<div class="toolbar">
  <div class="tabs" role="group" aria-label="Status">
    {#each statuses as [value, label] (value)}<button type="button" aria-pressed={status === value} onclick={() => show({ status: value })}>{label}</button>{/each}
  </div>
  <select aria-label="Pipeline" value={pipeline} onchange={(event) => show({ pipeline: event.currentTarget.value })}>{#each pipelines as [value, label] (value)}<option {value}>{label}</option>{/each}</select>
  <label class="check"><input type="checkbox" checked={distress} onchange={(event) => show({ distress: event.currentTarget.checked })} />Distress only</label>
  <div class="search"><Icon name="search" size={16} /><input type="search" maxlength="200" aria-label="Search jobs" placeholder="Reference, title, transcript or error" bind:value={search} oninput={typed} /></div>
</div>

{#if error}<div class="error" role="alert">{error}</div>{/if}
{#if loading && !jobs.length}<div class="skeleton" style="height:320px"></div>
{:else if jobs.length}
  <div class="table-wrap" aria-busy={loading}>
    <table class="data">
      <thead><tr><th>Status</th><th>Report</th><th>Step</th><th>Result</th><th class="num">Duration</th><th class="num">Attempts</th><th>Last run</th>{#if canRun}<th><span class="sr-only">Actions</span></th>{/if}</tr></thead>
      <tbody>
        {#each jobs as job (key(job))}
          {@const level = asLevel(job.distress_level)}
          {@const ranAt = job.finished_at ?? job.started_at}
          <tr>
            <td><span class="pill {pipelineStatusClass[job.status]}">{pipelineStatusLabel[job.status]}</span></td>
            <td class="report"><a class="row-link primary" href={`/reports/${job.report_id}`}>{job.reference_code ?? job.report_id.slice(0, 8)}</a>{#if job.report_title}<span class="sub">{job.report_title}</span>{/if}</td>
            <td class="step">{job.name}<span class="sub">{job.label}</span></td>
            <td class="result">
              {#if level !== 'none'}<span class="pill {distressClass[level]}">Distress: {distressLabel[level].toLowerCase()}{job.distress_score === null ? '' : ` ${pct(job.distress_score)}`}</span>{/if}
              {#if job.status === 'failed'}<p class="reason">{job.error ?? 'No reason was recorded.'}</p>{/if}
              {#if job.summary}<p>{job.status === 'failed' ? 'Earlier result: ' : ''}{job.summary}</p>{:else if job.status !== 'failed'}<span class="muted">{job.status === 'running' ? 'Waiting for a result' : 'No result stored'}</span>{/if}
            </td>
            <td class="num" title={job.ms === null ? undefined : `${job.ms} ms`}>{durationLabel(job.ms)}</td>
            <td class="num">{job.attempts}</td>
            <td class="when">{#if ranAt}<time title={localDateTime(ranAt)}>{relativeTime(ranAt)}</time>{:else}—{/if}</td>
            {#if canRun}<td class="actions"><button class="button ghost small" aria-label={`Run ${job.name.toLowerCase()} again for ${job.reference_code ?? 'this report'}`} disabled={job.status === 'running' || queued !== null || rerunning === key(job)} onclick={() => rerun(job)}><Icon name="refresh" size={14} />{rerunning === key(job) ? 'Queuing…' : 'Run again'}</button></td>{/if}
          </tr>
        {/each}
      </tbody>
    </table>
  </div>
  <Pagination page={pageNumber} pageSize={PAGE_SIZE} {total} onchange={(value) => show({ page: value })} />
{:else if !error}
  <div class="empty">
    {#if status === 'failed' && pipeline === 'all' && !distress && !q}Nothing is failing. Every clip and video was processed.
    {:else if filtered}No jobs match these filters. <button class="button ghost small" onclick={clearFilters}>Clear filters</button>
    {:else}No jobs yet. They appear when a caller sends audio or a signing video.{/if}
  </div>
{/if}

<Modal bind:open={batchOpen} size="sm" title={`Run ${batch.length} failed ${batch.length === 1 ? 'job' : 'jobs'} again?`} description="They all go to the recognition service at once, so new caller clips may wait longer.">
  {#if batchTotal > batch.length}<p>{batchTotal} jobs have failed. This runs the newest {batch.length}.</p>{/if}
  <button class="button" disabled={queued !== null} onclick={runBatch}>{queued === null ? 'Run again' : `Queuing ${queued} of ${batch.length}…`}</button>
</Modal>

<style>
  .stats{grid-template-columns:repeat(6,minmax(0,1fr))}.stat{align-content:start}
  .tabs{display:flex;border:1px solid var(--line-strong);border-radius:8px;overflow:hidden}
  .tabs button{min-height:40px;border:0;background:transparent;padding:.4rem .85rem;font-size:.9rem;font-weight:700;color:var(--ink-2);cursor:pointer}
  .tabs button[aria-pressed='true']{background:var(--navy);color:#fff}
  .toolbar .check{min-height:42px;white-space:nowrap}
  /* The shared toolbar rule stretches every input, this one included. */
  .toolbar .check input{width:16px;min-height:0;height:16px;padding:0}
  .report{min-width:150px}.step{min-width:150px}.when{white-space:nowrap}
  .result{min-width:260px;max-width:460px}
  .result p{margin:.2rem 0 0;overflow-wrap:anywhere;display:-webkit-box;-webkit-line-clamp:3;line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
  .result .reason{color:#922b26}
  .table-wrap[aria-busy='true']{opacity:.6}
  @media(max-width:1200px){.stats{grid-template-columns:repeat(3,minmax(0,1fr))}}
  @media(max-width:560px){.stats{grid-template-columns:1fr 1fr}.tabs{width:100%}.tabs button{flex:1;padding:.4rem}}
</style>
