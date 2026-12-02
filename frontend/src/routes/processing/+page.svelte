<script lang="ts">
  import { onMount, untrack } from 'svelte';
  import { api } from '$lib/api/client';
  import { auth } from '$lib/auth.svelte';
  import { connection } from '$lib/realtime.svelte';
  import { toast } from '$lib/toast.svelte';
  import { relativeTime } from '$lib/time';
  import { rerunPath, type FailedJob } from '$lib/types';
  import Icon from '$lib/components/Icon.svelte';

  let jobs = $state<FailedJob[]>([]);
  let loading = $state(true); let error = $state(''); let rerunning = $state('');
  let filter = $state<'all' | 'sign' | 'audio'>('all');
  const shown = $derived(filter === 'all' ? jobs : jobs.filter((job) => job.pipeline === filter));
  const key = (job: FailedJob) => `${job.report_id}/${job.pipeline}/${job.target}`;

  async function load() {
    try { jobs = await api<FailedJob[]>('/officer/pipelines/failed'); error = ''; }
    catch (e) { error = e instanceof Error ? e.message : 'Processing status is unavailable.'; }
    finally { loading = false; }
  }
  async function rerun(job: FailedJob) {
    rerunning = key(job);
    try { await api(rerunPath(job.report_id, job), { method: 'POST' }); toast.success(`${job.name} queued for ${job.reference_code ?? 'the report'}.`); await load(); }
    catch (e) { toast.error(e instanceof Error ? e.message : 'Could not start that step.'); }
    finally { rerunning = ''; }
  }
  async function rerunAll() {
    for (const job of shown) await rerun(job);
  }
  onMount(load);
  // Any run finishing anywhere can add or clear a failure here.
  $effect(() => { if (connection.lastEvent?.type === 'pipeline.updated') untrack(load); });
</script>

<svelte:head><title>Processing · Equal</title></svelte:head>
<div class="page-head">
  <div><h1>Processing</h1><p>Sign transcriptions and audio scoring whose last attempt failed. Fix the cause, then run them again.</p></div>
  {#if shown.length > 1 && auth.can('reports.respond')}<button class="button secondary" disabled={!!rerunning} onclick={rerunAll}><Icon name="refresh" size={16} />Run all again</button>{/if}
</div>

<div class="tabs" role="group" aria-label="Show">
  {#each [['all', 'All'], ['sign', 'Sign transcription'], ['audio', 'Audio scoring']] as [value, label] (value)}
    <button type="button" class="chip" aria-pressed={filter === value} onclick={() => (filter = value as typeof filter)}>{label}</button>
  {/each}
</div>

{#if loading}<div class="skeleton"></div>
{:else if error}<div class="error" role="alert">{error}</div>
{:else if shown.length}
  <ul class="failures">
    {#each shown as job (key(job))}
      <li>
        <div class="head">
          <a href="/reports/{job.report_id}"><strong>{job.reference_code ?? job.report_id}</strong>{#if job.report_title} · {job.report_title}{/if}</a>
          <span class="pill critical">Failed</span>
        </div>
        <small class="muted">{job.name} · {job.label}{#if job.finished_at} · {relativeTime(job.finished_at)}{/if}{#if job.attempts > 1} · {job.attempts} attempts{/if}</small>
        <p class="reason">{job.error ?? 'No reason was recorded.'}</p>
        {#if auth.can('reports.respond')}<button class="button ghost small" disabled={rerunning === key(job)} onclick={() => rerun(job)}><Icon name="refresh" size={14} />{rerunning === key(job) ? 'Queuing…' : 'Run again'}</button>{/if}
      </li>
    {/each}
  </ul>
{:else}<div class="empty">{filter === 'all' ? 'Nothing has failed. Every clip and video was processed.' : 'No failures of this kind.'}</div>{/if}

<style>
  .tabs{display:flex;gap:.4rem;flex-wrap:wrap;margin-bottom:1rem}
  .chip{border:1px solid var(--line-strong);background:var(--surface);color:var(--ink-2);border-radius:999px;padding:.35rem .7rem;font:inherit;font-size:.82rem;font-weight:650;cursor:pointer;min-height:36px}
  .chip:hover{border-color:var(--blue);color:var(--blue)}
  .chip:focus-visible{box-shadow:var(--focus);outline:0}
  .tabs .chip[aria-pressed='true']{background:var(--navy);border-color:var(--navy);color:#fff}
  .failures{list-style:none;margin:0;padding:0;display:grid;gap:.7rem}
  .failures li{display:grid;gap:.35rem;background:var(--surface);border:1px solid #efc5c1;border-radius:var(--radius);padding:.9rem 1rem}
  .head{display:flex;align-items:center;justify-content:space-between;gap:.6rem;flex-wrap:wrap}
  .head a{color:var(--ink);text-decoration:none;overflow-wrap:anywhere}
  .head a:hover{text-decoration:underline}
  .reason{margin:0;color:#922b26;overflow-wrap:anywhere}
  .failures .button{justify-self:start}
</style>
