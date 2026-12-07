<script lang="ts">
  // One clip, window by window: height is loudness, red marks a window over a distress threshold.
  import type { AudioWindow } from '$lib/types';
  import { defaultThresholds, pct, type Thresholds } from '$lib/voice';

  let { windows, currentTime = null, thresholds = defaultThresholds, onseek }: {
    windows: AudioWindow[]; currentTime?: number | null; thresholds?: Thresholds; onseek: (seconds: number) => void;
  } = $props();

  let hover = $state<number | null>(null);
  const start = $derived(windows[0]?.start_s ?? 0);
  const length = $derived(Math.max(0.1, (windows.at(-1)?.end_s ?? 0) - start));
  const at = (seconds: number) => Math.min(100, Math.max(0, ((seconds - start) / length) * 100));
  const clock = (seconds: number) => `${Math.round(seconds * 10) / 10}`;
  const distressed = (w: AudioWindow) => w.scream >= thresholds.audio_scream_threshold || w.fear >= thresholds.audio_fear_threshold;
  // -60 dB (a quiet room) to 0 dB (full scale).
  const loudness = (w: AudioWindow) => Math.min(100, Math.max(8, ((w.db + 60) / 60) * 100));
  const describe = (w: AudioWindow) => `${clock(w.start_s)}–${clock(w.end_s)}s: Screaming ${pct(w.scream)}, Fear ${pct(w.fear)}`;
</script>

<div class="timeline">
  <div class="bars" role="group" aria-label="Clip by time. Choose a part to play from there.">
    {#each windows as w, i (w.start_s)}
      <button type="button" style:flex-grow={Math.max(0.1, w.end_s - w.start_s)} aria-label={`${describe(w)}, ${Math.round(w.db)} dB${distressed(w) ? ', distress' : ''}. Play from here.`}
        onclick={() => onseek(w.start_s)} onpointerenter={() => (hover = i)} onpointerleave={() => (hover = null)} onfocus={() => (hover = i)} onblur={() => (hover = null)}>
        {#if distressed(w)}<span class="flag" aria-hidden="true">!</span>{/if}
        <span class="bar" class:distress={distressed(w)} class:quiet={!w.voiced} style:height={`${loudness(w)}%`}></span>
      </button>
    {/each}
    {#if currentTime}<span class="playhead" style:left={`${at(currentTime)}%`}></span>{/if}
  </div>
  <div class="scale" aria-hidden="true">
    <span>{clock(start)}s</span>
    <span class="legend"><i class="distress"></i>Distress<i></i>Sound<i class="quiet"></i>Quiet</span>
    <span>{clock(start + length)}s</span>
  </div>
  {#if hover !== null && windows[hover]}
    {@const w = windows[hover]}
    <div class="tooltip" style:left={`clamp(95px, ${at((w.start_s + w.end_s) / 2)}%, calc(100% - 95px))`} aria-hidden="true">
      <strong>{describe(w)}</strong>
      <span>{Math.round(w.db)} dB{w.top_sound ? ` · ${w.top_sound} ${pct(w.top_sound_score)}` : ''}</span>
    </div>
  {/if}
</div>

<style>
  .timeline{position:relative}
  .bars{position:relative;display:flex;gap:2px;height:56px;border-bottom:1px solid var(--line-strong)}
  button{position:relative;flex:1 1 0;min-width:3px;display:flex;align-items:flex-end;justify-content:center;height:100%;padding:0;border:0;background:transparent;cursor:pointer}
  button:hover{background:#12344610}
  .bar{width:100%;border-radius:4px 4px 0 0;background:#2a78d6}
  .bar.quiet,.legend .quiet{background:#c3ced3}
  .bar.distress,.legend .distress{background:var(--red)}
  .flag{position:absolute;z-index:1;bottom:2px;color:#fff;font-size:.72rem;font-weight:900;line-height:1}
  .playhead{position:absolute;top:0;bottom:0;width:2px;background:var(--ink);pointer-events:none}
  .scale{display:flex;justify-content:space-between;gap:.6rem;margin-top:.25rem;color:var(--muted);font-size:.74rem;font-variant-numeric:tabular-nums}
  .legend{display:flex;align-items:center;gap:.3rem}
  .legend i{width:9px;height:9px;border-radius:2px;background:#2a78d6}
  .legend i:not(:first-child){margin-left:.4rem}
  .tooltip{position:absolute;z-index:5;bottom:calc(100% + 4px);transform:translateX(-50%);display:grid;gap:.1rem;width:max-content;max-width:190px;padding:.45rem .6rem;background:var(--surface);border:1px solid var(--line);border-radius:8px;box-shadow:var(--shadow-lg);font-size:.78rem;pointer-events:none}
  .tooltip span{color:var(--muted)}
</style>
