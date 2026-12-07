<script lang="ts">
  import { tick } from 'svelte';
  import { goto } from '$app/navigation';
  import { api, errorMessage, qs } from '$lib/api/client';
  import { categoryLabel, statusLabel, type Report, type ReportsPage } from '$lib/types';
  import Icon, { type IconName } from './Icon.svelte';

  type PageLink = { href: string; label: string; icon: IconName; group: string };
  let { open = $bindable(false), pages }: { open?: boolean; pages: PageLink[] } = $props();

  const MIN_CHARS = 2; const DEBOUNCE_MS = 250;
  let dialog = $state<HTMLDialogElement | null>(null);
  let query = $state('');
  let reports = $state<Report[]>([]);
  let searching = $state(false);
  let error = $state('');
  let selected = $state(0);

  const term = $derived(query.trim());
  const matches = $derived(pages.filter((page) => `${page.label} ${page.group}`.toLowerCase().includes(term.toLowerCase())));
  const hrefs = $derived([...matches.map((page) => page.href), ...reports.map((report) => `/reports/${report.public_id}`)]);

  $effect(() => {
    if (!dialog) return;
    if (open && !dialog.open) { query = ''; selected = 0; dialog.showModal(); }
    else if (!open && dialog.open) dialog.close();
  });

  // Old results go as soon as the text changes, so Enter never opens a report for the previous search.
  $effect(() => {
    const search = term;
    reports = []; error = ''; selected = 0;
    // A local, because reading `searching` here would run this again when a search ends.
    const wanted = open && search.length >= MIN_CHARS;
    searching = wanted;
    if (!wanted) return;
    const request = new AbortController();
    const timer = setTimeout(async () => {
      try {
        const found = await api<ReportsPage>(`/officer/reports${qs({ search, page_size: 8 })}`, { signal: request.signal });
        if (!request.signal.aborted) reports = found.items;
      } catch (e) { if (!request.signal.aborted) error = errorMessage(e, 'Reports could not be searched.'); }
      finally { if (!request.signal.aborted) searching = false; }
    }, DEBOUNCE_MS);
    return () => { clearTimeout(timer); request.abort(); };
  });

  function shortcut(event: KeyboardEvent) {
    if (event.key.toLowerCase() !== 'k' || !(event.metaKey || event.ctrlKey) || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (event.repeat) return;
    // Another dialog may hold unsaved work; jumping away would lose it.
    if (open || !document.querySelector('dialog[open]')) open = !open;
  }

  async function keydown(event: KeyboardEvent) {
    if (event.isComposing) return;
    if (event.key === 'Enter') {
      event.preventDefault();
      const href = hrefs[selected];
      if (href) { open = false; goto(href); }
      return;
    }
    if ((event.key !== 'ArrowDown' && event.key !== 'ArrowUp') || !hrefs.length) return;
    event.preventDefault();
    selected = (selected + (event.key === 'ArrowDown' ? 1 : -1) + hrefs.length) % hrefs.length;
    await tick();
    document.getElementById(`quick-${selected}`)?.scrollIntoView({ block: 'nearest' });
  }
</script>

<svelte:window onkeydown={shortcut} />

{#snippet option(index: number, href: string, icon: IconName, label: string, detail: string)}
  <a id={`quick-${index}`} role="option" tabindex="-1" aria-selected={selected === index} {href} onclick={() => (open = false)} onpointermove={() => (selected = index)}>
    <Icon name={icon} /><span class="label">{label}</span><small>{detail}</small>
  </a>
{/snippet}

<dialog bind:this={dialog} aria-label="Quick find" onclose={() => (open = false)} onclick={(event) => { if (event.target === dialog) open = false; }}>
  {#if open}
    <div class="sheet">
      <div class="search">
        <Icon name="search" />
        <!-- svelte-ignore a11y_autofocus -->
        <input bind:value={query} onkeydown={keydown} autofocus type="text" role="combobox" aria-label="Find a page or report" aria-expanded={hrefs.length > 0} aria-controls="quick-results" aria-autocomplete="list" aria-activedescendant={hrefs.length ? `quick-${selected}` : undefined} autocomplete="off" spellcheck="false" maxlength="100" placeholder="Page, reference code, title or transcript" />
        <button type="button" class="icon-button" aria-label="Close" onclick={() => (open = false)}><Icon name="close" /></button>
      </div>
      <div class="results" id="quick-results" role="listbox" aria-label="Pages and reports">
        {#if matches.length}
          <div role="group" aria-labelledby="quick-pages"><h3 id="quick-pages">Pages</h3>{#each matches as page, i (page.href)}{@render option(i, page.href, page.icon, page.label, page.group)}{/each}</div>
        {/if}
        {#if reports.length}
          <div role="group" aria-labelledby="quick-reports"><h3 id="quick-reports">Reports</h3>{#each reports as report, i (report.public_id)}{@render option(matches.length + i, `/reports/${report.public_id}`, 'cases', `${report.reference_code ?? report.public_id.slice(0, 8)} · ${report.title || categoryLabel(report.category)}`, statusLabel[report.status])}{/each}</div>
        {/if}
      </div>
      <p class="state" class:bad={error} role="status">{#if error}{error}{:else if searching}Searching reports…{:else if term.length < MIN_CHARS}Type at least {MIN_CHARS} characters to search reports.{:else if !reports.length}No reports match “{term}”.{:else}{reports.length} {reports.length === 1 ? 'report' : 'reports'} shown.{/if}</p>
    </div>
  {/if}
</dialog>

<style>
  dialog{width:min(600px,calc(100vw - 2rem));max-height:min(560px,calc(100dvh - 2rem));margin:min(12vh,6rem) auto auto;border:0;padding:0;border-radius:14px;background:var(--surface);color:var(--ink);box-shadow:var(--shadow-lg);overflow:hidden}
  dialog::backdrop{background:#0b1d2766}
  .sheet{display:flex;flex-direction:column;max-height:inherit}
  .search{display:flex;align-items:center;gap:.65rem;padding:.6rem .7rem .6rem 1rem;border-bottom:1px solid var(--line);color:var(--muted)}
  .search input{flex:1;min-width:0;min-height:42px;border:0;background:transparent;font-size:1rem;color:var(--ink)}
  .search input:focus{outline:none;box-shadow:none}
  .search input::placeholder{color:var(--muted);opacity:1}
  .results{flex:1;min-height:0;overflow-y:auto;padding:0 .5rem}
  h3{margin:0;padding:.8rem .6rem .35rem;font-size:.82rem;color:var(--muted)}
  a{display:flex;align-items:center;gap:.65rem;min-height:42px;padding:.45rem .6rem;border-radius:8px;text-decoration:none;font-weight:600;font-size:.92rem}
  a[aria-selected='true']{background:var(--blue-soft);color:var(--navy)}
  .label{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  small{color:var(--muted);font-size:.8rem;font-weight:500;white-space:nowrap}a[aria-selected='true'] small{color:var(--ink-2)}
  .state{margin:0;padding:.7rem 1.1rem;border-top:1px solid var(--line);margin-top:.5rem;color:var(--muted);font-size:.84rem;overflow-wrap:anywhere}.state.bad{color:#922b26}
  @media(max-width:600px){dialog{margin-top:1rem}}
</style>
