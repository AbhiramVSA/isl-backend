<script lang="ts">
  import { onMount } from 'svelte';
  import { api } from '$lib/api/client';
  import ReportCard from '$lib/components/ReportCard.svelte';
  import Pagination from '$lib/components/Pagination.svelte';
  import type { ReportsPage } from '$lib/types';
  const PAGE_SIZE = 20;
  let result = $state<ReportsPage>({ items: [], page: 1, page_size: PAGE_SIZE, total: 0 });
  let loading = $state(true); let error = $state(''); let search = $state('');
  async function load(page = 1) {
    loading = true;
    try {
      const query = new URLSearchParams({ status: 'RESOLVED', page: String(page), page_size: String(PAGE_SIZE) });
      if (search.trim()) query.set('search', search.trim());
      result = await api<ReportsPage>(`/officer/reports?${query}`); error = '';
    } catch (e) { error = e instanceof Error ? e.message : 'History is unavailable.'; }
    finally { loading = false; }
  }
  onMount(() => load());
</script>
<div class="page-head"><div><h1>History</h1><p>Resolved reports handled by your office.</p></div></div>
<form class="filters" role="search" onsubmit={(e) => { e.preventDefault(); load(1); }}>
  <label>Search<input bind:value={search} placeholder="Reference, caller, title or details" /></label>
  <button class="button">Search</button>
</form>
{#if loading && !result.items.length}<div class="skeleton"></div>
{:else if error}<div class="error" role="alert">{error}</div>
{:else if result.items.length}
  <div class="list" aria-busy={loading}>{#each result.items as report (report.public_id)}<ReportCard {report} />{/each}</div>
  <Pagination page={result.page} pageSize={result.page_size} total={result.total} onchange={load} />
{:else}<div class="empty">{search.trim() ? `No resolved reports match “${search.trim()}”.` : 'No resolved reports yet.'}</div>{/if}
<style>
  .list{display:grid;gap:.8rem}
  .filters{display:grid;grid-template-columns:1fr auto;gap:.75rem;align-items:end;background:var(--surface);border:1px solid var(--line);padding:1rem;border-radius:var(--radius);margin-bottom:1.2rem}
  .filters label{display:grid;gap:.35rem;font-size:.8rem;font-weight:700;color:var(--muted)}
  .filters input{height:44px;border:1px solid var(--line-strong);border-radius:7px;padding:.5rem;background:var(--surface);color:var(--ink)}
</style>
