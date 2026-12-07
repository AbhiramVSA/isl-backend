<script lang="ts">
  // Runs as stacked columns, with alerts and failures on their own rows under the same time axis:
  // they are part of the runs above, so stacking them too would count them twice.
  import type { TimelineBucket } from '$lib/types';
  import { parseApiTime } from '$lib/time';

  let { data, hourly }: { data: TimelineBucket[]; hourly: boolean } = $props();

  const runs = [{ key: 'audio_runs', label: 'Audio runs', color: 'var(--series-1)' }, { key: 'sign_runs', label: 'Sign runs', color: 'var(--series-2)' }] as const;
  const marks = [{ key: 'distress_alerts', label: 'Distress alerts', short: 'Distress', color: 'var(--red)' }, { key: 'failed', label: 'Failed runs', short: 'Failed', color: 'var(--amber)' }] as const;
  const all = [...runs, ...marks];

  let width = $state(640);
  let hover = $state<number | null>(null);
  const pad = { top: 12, right: 8, left: 58 };
  const plotH = 150; const rowH = 34;
  const base = pad.top + plotH;
  const height = base + rowH * marks.length + 30;
  const plotW = $derived(Math.max(10, width - pad.left - pad.right));
  const band = $derived(plotW / Math.max(1, data.length));
  const bar = $derived(Math.min(24, Math.max(3, band * 0.66)));
  const max = $derived(Math.max(4, Math.ceil(Math.max(0, ...data.map((d) => d.audio_runs + d.sign_runs)) / 4) * 4));
  const markMax = $derived(Math.max(1, ...data.flatMap((d) => marks.map((m) => d[m.key]))));
  const x = (i: number) => pad.left + band * (i + 0.5);
  const h = (v: number) => (v / max) * plotH;
  const labelEvery = $derived(Math.max(1, Math.ceil(data.length / Math.max(2, Math.floor(plotW / 64)))));
  // Day buckets are UTC days, so they are named in UTC.
  const day: Intl.DateTimeFormatOptions = { day: 'numeric', month: 'short', timeZone: 'UTC' };
  const tick = (iso: string) => hourly ? parseApiTime(iso).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }) : parseApiTime(iso).toLocaleDateString([], day);
  const full = (iso: string) => hourly ? `From ${parseApiTime(iso).toLocaleString([], { weekday: 'short', hour: 'numeric', minute: '2-digit' })}` : parseApiTime(iso).toLocaleDateString([], { ...day, weekday: 'short' });
  /** A column with a rounded top, square at the baseline. */
  function column(cx: number, bottom: number, size: number, rounded = true) {
    const r = rounded ? Math.min(4, bar / 2, size) : 0; const l = cx - bar / 2; const t = bottom - size;
    return `M${l},${bottom}V${t + r}Q${l},${t} ${l + r},${t}H${l + bar - r}Q${l + bar},${t} ${l + bar},${t + r}V${bottom}Z`;
  }
  function move(event: PointerEvent) {
    const left = (event.currentTarget as SVGElement).getBoundingClientRect().left;
    hover = Math.min(data.length - 1, Math.max(0, Math.floor((event.clientX - left - pad.left) / band)));
  }
  function key(event: KeyboardEvent) {
    if (event.key === 'ArrowRight') hover = Math.min(data.length - 1, (hover ?? -1) + 1);
    else if (event.key === 'ArrowLeft') hover = Math.max(0, (hover ?? data.length) - 1);
    else return;
    event.preventDefault();
  }
</script>

<div class="viz-root">
  <div class="legend" aria-hidden="true">{#each all as s (s.key)}<span><i style:background={s.color}></i>{s.label}</span>{/each}</div>
  <div class="chart" bind:clientWidth={width}>
    <!-- Focusable so keyboard users can step through the buckets; the table below is the full alternative. -->
    <!-- svelte-ignore a11y_no_noninteractive_tabindex, a11y_no_noninteractive_element_interactions -->
    <svg {width} {height} role="img" aria-label={`Processing runs, distress alerts and failures per ${hourly ? 'hour' : 'day'}. Use the arrow keys to read each one.`} tabindex="0" onpointermove={move} onpointerleave={() => (hover = null)} onkeydown={key} onblur={() => (hover = null)}>
      {#if hover !== null}<rect class="band" x={x(hover) - band / 2} y={pad.top} width={band} height={plotH + rowH * marks.length} />{/if}
      {#each [0, 1, 2, 3, 4] as step (step)}
        {@const value = (max / 4) * step}
        <line class="grid" x1={pad.left} x2={width - pad.right} y1={base - h(value)} y2={base - h(value)} />
        <text class="axis" x={pad.left - 8} y={base - h(value)} dy="0.32em" text-anchor="end">{value}</text>
      {/each}
      {#each data as d, i (d.bucket)}
        {#if d.audio_runs}<path d={column(x(i), base, h(d.audio_runs), !d.sign_runs)} fill="var(--series-1)" />{/if}
        {#if d.sign_runs}<path d={column(x(i), base - h(d.audio_runs) - (d.audio_runs ? 2 : 0), Math.max(1, h(d.sign_runs) - (d.audio_runs ? 2 : 0)))} fill="var(--series-2)" />{/if}
        {#if i % labelEvery === 0}<text class="axis" x={x(i)} y={height - 8} text-anchor="middle">{tick(d.bucket)}</text>{/if}
      {/each}
      {#each marks as m, row (m.key)}
        {@const bottom = base + rowH * (row + 1)}
        <line class="grid" x1={pad.left} x2={width - pad.right} y1={bottom} y2={bottom} />
        <text class="axis" x={pad.left - 8} y={bottom - 4} text-anchor="end">{m.short}</text>
        {#each data as d, i (d.bucket)}{#if d[m.key]}<path d={column(x(i), bottom, Math.max(4, (d[m.key] / markMax) * (rowH - 10)))} fill={m.color} />{/if}{/each}
      {/each}
    </svg>
    {#if hover !== null && data[hover]}
      {@const d = data[hover]}
      <div class="tooltip" style:left={`${x(hover) > width / 2 ? x(hover) - band / 2 - 8 : x(hover) + band / 2 + 8}px`} class:flip={x(hover) > width / 2} role="status">
        <strong>{full(d.bucket)}</strong>
        {#each all as s (s.key)}<span><i style:background={s.color}></i>{s.label}<b>{d[s.key]}</b></span>{/each}
      </div>
    {/if}
  </div>
  <details>
    <summary>Show as a table{hourly ? '' : ' (days are in UTC)'}</summary>
    <div class="scroll"><table class="data"><thead><tr><th>{hourly ? 'Hour' : 'Day'}</th>{#each all as s (s.key)}<th class="num">{s.label}</th>{/each}</tr></thead>
      <tbody>{#each data as d (d.bucket)}<tr><td>{full(d.bucket)}</td>{#each all as s (s.key)}<td class="num">{d[s.key]}</td>{/each}</tr>{/each}</tbody></table></div>
  </details>
</div>

<style>
  .viz-root{--series-1:#2a78d6;--series-2:#00a383}
  .legend{display:flex;flex-wrap:wrap;gap:.3rem 1rem;font-size:.8rem;font-weight:650;color:var(--ink-2);margin-bottom:.4rem}
  .legend span,.tooltip span{display:flex;align-items:center;gap:.4rem}
  i{display:inline-block;width:10px;height:10px;border-radius:3px}
  .chart{position:relative;min-width:0}
  svg{display:block;max-width:100%;touch-action:pan-y}
  svg:focus-visible{outline:none;box-shadow:var(--focus);border-radius:6px}
  .grid{stroke:#e7ecee;stroke-width:1}
  .axis{fill:#5f7079;font-size:11px;font-variant-numeric:tabular-nums}
  .band{fill:#12344610}
  .tooltip{position:absolute;z-index:5;top:0;background:var(--surface);border:1px solid var(--line);box-shadow:var(--shadow-lg);border-radius:8px;padding:.5rem .65rem;display:grid;gap:.25rem;font-size:.8rem;pointer-events:none;min-width:160px}
  .tooltip.flip{transform:translateX(-100%)}
  .tooltip b{margin-left:auto;padding-left:1rem;font-variant-numeric:tabular-nums}
  details{margin-top:.6rem;font-size:.84rem}summary{cursor:pointer;color:var(--blue);font-weight:700}
  .scroll{max-height:260px;overflow:auto;margin-top:.5rem;border:1px solid var(--line);border-radius:8px}
</style>
