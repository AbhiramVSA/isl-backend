<script lang="ts">
  // Everything the models heard in one clip. Shared by the voice feed, the report page and the tester.
  import type { AudioAnalysis } from '$lib/types';
  import { capitalize, defaultThresholds, distressClass, distressLabel, levelOf, markKeywords, pct, type Thresholds } from '$lib/voice';
  import AudioTimeline from './AudioTimeline.svelte';
  import ClipPlayer from './ClipPlayer.svelte';

  let { analysis, path, src, thresholds = defaultThresholds, breakdown = false }: {
    analysis: AudioAnalysis; path?: string; src?: string; thresholds?: Thresholds; breakdown?: boolean;
  } = $props();

  let player = $state<ReturnType<typeof ClipPlayer> | null>(null);
  let currentTime = $state(0);
  const level = $derived(levelOf(analysis));
  const keywords = $derived(analysis.keywords ?? []);
  const transcript = $derived(markKeywords(analysis.transcript ?? '', keywords));
  const meters = $derived([
    { label: 'Combined score', value: analysis.distress_score ?? null, over: analysis.distress?.composite, limit: thresholds.audio_distress_threshold },
    { label: 'Scream or crying', value: analysis.scream, over: analysis.distress?.scream, limit: thresholds.audio_scream_threshold },
    { label: 'Fearful voice', value: analysis.fear, over: analysis.distress?.fear, limit: thresholds.audio_fear_threshold }
  ]);
  const ranked = (scores: Record<string, number> | undefined, min: number, max: number) => Object.entries(scores ?? {}).filter(([, score]) => score >= min).sort((a, b) => b[1] - a[1]).slice(0, max);
  const sounds = $derived(ranked(analysis.sounds, breakdown ? 0.01 : 0.1, breakdown ? 7 : 3));
  const emotions = $derived(ranked(analysis.emotion, breakdown ? 0.01 : 0.1, breakdown ? 7 : 3));
  // A model that did not run leaves its score at 0, which must not read as "calm".
  const modelLabel: Record<string, string> = { sounds: 'sound detection', emotion: 'voice emotion', speech: 'speech to text' };
  const missing = $derived(Object.keys(analysis.model_errors ?? {}).map((key) => modelLabel[key] ?? key));
</script>

<div class="readout">
  <div class="scores">
    <span class="pill {distressClass[level]}">Distress: {distressLabel[level].toLowerCase()}</span>
    <dl>
      {#each meters as m (m.label)}
        <div>
          <dt>{m.label}</dt>
          <dd>{m.value === null ? 'Not scored' : pct(m.value)}{#if m.over}<span class="sr-only">, over the alert level</span>{/if}</dd>
          <span class="track" title={`Alert level ${pct(m.limit)}`}><span class="fill" class:over={m.over} style:width={pct(m.value)}></span><span class="limit" style:left={pct(m.limit)}></span></span>
        </div>
      {/each}
    </dl>
  </div>

  <div class="heard">
    {#if analysis.windows?.length}<AudioTimeline windows={analysis.windows} {currentTime} {thresholds} onseek={(seconds) => player?.playFrom(seconds)} />{/if}
    {#if path || src}<ClipPlayer bind:this={player} bind:currentTime {path} {src} />{/if}
    <div class="transcript">
      {#if analysis.transcript}<p>{#each transcript as part, i (i)}{#if part.hit}<mark>{part.text}</mark>{:else}{part.text}{/if}{/each}</p>
      {:else}<p class="muted">No speech recognised.</p>{/if}
    </div>
    {#if missing.length}<p class="missing">Did not run on this clip: {missing.join(', ')}. Those scores are missing, not zero.</p>{/if}
    <ul class="chips" aria-label="Details">
      {#each keywords as keyword (keyword)}<li class="keyword">Keyword: {keyword}</li>{/each}
      {#if !breakdown}
        {#each sounds as [label, score] (label)}<li>{label} {pct(score)}</li>{/each}
        {#each emotions as [label, score] (label)}<li>{capitalize(label)} voice {pct(score)}</li>{/each}
      {/if}
      {#if analysis.language}<li>{capitalize(analysis.language)}</li>{/if}
      {#if analysis.speech_ratio != null}<li title="Share of the clip above the silence level. Loud noise counts too.">Sound in {pct(analysis.speech_ratio)} of clip</li>{/if}
      {#if analysis.peak_db != null}<li>Peak {analysis.peak_db.toFixed(0)} dB</li>{/if}
      {#if analysis.seconds != null}<li>{analysis.seconds} s</li>{/if}
    </ul>
    {#if breakdown}
      <div class="breakdown">
        {#each [['Distress sounds', sounds, 'No distress sounds.'], ['Voice emotion', emotions, 'No voice to read.']] as const as [title, rows, empty] (title)}
          <section>
            <h4>{title}</h4>
            {#each rows as [label, score] (label)}
              <div class="score-row"><span>{capitalize(label)}</span><span class="track"><span class="fill" style:width={pct(score)}></span></span><b>{pct(score)}</b></div>
            {:else}<p class="muted">{empty}</p>{/each}
          </section>
        {/each}
      </div>
    {/if}
  </div>
</div>

<style>
  .readout{display:grid;grid-template-columns:200px minmax(0,1fr);gap:1rem 1.5rem;align-items:start}
  .scores{display:grid;gap:.75rem;justify-items:start}
  dl{display:grid;gap:.7rem;margin:0;width:100%}
  dl div{display:grid;grid-template-columns:1fr auto;gap:.25rem .6rem;font-size:.84rem}
  dt{color:var(--ink-2);font-weight:600}dd{margin:0;font-weight:750;font-variant-numeric:tabular-nums}
  .track{position:relative;display:block;height:8px;border-radius:4px;background:#e9eef0}
  dl .track{grid-column:1/-1}
  .fill{display:block;height:100%;max-width:100%;border-radius:4px;background:#2a78d6}.fill.over{background:var(--red)}
  .limit{position:absolute;top:-2px;bottom:-2px;width:2px;background:var(--ink-2)}
  .heard{display:grid;gap:.75rem;min-width:0}
  .transcript{background:var(--surface-2);border:1px solid var(--line);border-radius:8px;padding:.6rem .75rem}
  .transcript p{margin:0;line-height:1.55;overflow-wrap:anywhere}
  mark{background:#ffd9d5;color:#7d211b;font-weight:750;border-radius:3px;padding:0 .15rem}
  .missing{margin:0;color:#6b4000;font-size:.84rem}
  .chips{list-style:none;display:flex;flex-wrap:wrap;gap:.35rem;margin:0;padding:0}
  .chips li{border:1px solid var(--line);border-radius:6px;padding:.12rem .5rem;font-size:.78rem;font-weight:600;color:var(--ink-2)}
  .chips .keyword{background:var(--red-soft);border-color:#efc5c1;color:#922b26}
  .breakdown{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:1rem 1.5rem}
  h4{margin:0 0 .5rem;font-size:.86rem}.breakdown p{margin:0;font-size:.86rem}
  .score-row{display:grid;grid-template-columns:minmax(90px,40%) 1fr 2.6rem;align-items:center;gap:.6rem;font-size:.84rem;padding:.15rem 0}
  .score-row b{text-align:right;font-variant-numeric:tabular-nums}
  @media(max-width:760px){.readout{grid-template-columns:minmax(0,1fr)}}
</style>
