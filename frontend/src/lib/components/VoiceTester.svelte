<script lang="ts">
  // Runs a clip through the live audio models without saving it to a report.
  import { onDestroy } from 'svelte';
  import { api, errorMessage } from '$lib/api/client';
  import type { VoiceTestResult } from '$lib/types';
  import { defaultThresholds, durationLabel, type Thresholds } from '$lib/voice';
  import Icon from './Icon.svelte';
  import VoiceReadout from './VoiceReadout.svelte';

  let { thresholds = defaultThresholds, ontested }: { thresholds?: Thresholds; ontested?: () => void } = $props();

  const MAX_SECONDS = 30; // the length of a clip from the caller's phone
  const MAX_BYTES = 10 * 1024 * 1024;
  const ACCEPT = ['.m4a', '.wav', '.mp3', '.webm', '.ogg'];
  const flagLabel = { scream: 'scream or crying', fear: 'fearful voice', keywords: 'emergency keywords', composite: 'combined score' } as const;

  let mode = $state<'record' | 'upload'>('record');
  let phase = $state<'idle' | 'starting' | 'recording' | 'scoring'>('idle');
  let seconds = $state(0); let level = $state(0);
  let error = $state(''); let clipName = $state(''); let clipUrl = $state('');
  let result = $state<VoiceTestResult | null>(null);
  const flags = $derived(result ? (Object.keys(flagLabel) as (keyof typeof flagLabel)[]).filter((key) => result?.distress[key]).map((key) => flagLabel[key]) : []);

  let recorder: MediaRecorder | null = null;
  let stream: MediaStream | null = null;
  let context: AudioContext | null = null;
  let timer: ReturnType<typeof setInterval> | undefined;
  let destroyed = false;

  function release() {
    clearInterval(timer);
    stream?.getTracks().forEach((track) => track.stop());
    context?.close().catch(() => {});
    stream = null; context = null; recorder = null; level = 0;
  }
  async function record() {
    error = '';
    if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === 'undefined') { error = 'This browser cannot record here. Upload a file instead.'; return; }
    phase = 'starting';
    try {
      const granted = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (destroyed) { granted.getTracks().forEach((track) => track.stop()); return; }
      stream = granted;
      // Safari records MP4; everything else here records WebM.
      const type = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4'].find((t) => MediaRecorder.isTypeSupported(t));
      const active = new MediaRecorder(granted, type ? { mimeType: type } : undefined);
      const chunks: Blob[] = [];
      active.ondataavailable = (event) => { if (event.data.size) chunks.push(event.data); };
      active.onstop = () => {
        const kind = active.mimeType;
        release();
        if (destroyed) return;
        const extension = kind.includes('mp4') ? 'm4a' : kind.includes('ogg') ? 'ogg' : 'webm';
        score(new File(chunks, `recording.${extension}`, { type: kind }), 'Microphone recording');
      };
      recorder = active;

      context = new AudioContext();
      const analyser = context.createAnalyser();
      context.createMediaStreamSource(granted).connect(analyser);
      const samples = new Float32Array(analyser.fftSize);
      active.start();
      const started = Date.now();
      seconds = 0; phase = 'recording';
      timer = setInterval(() => {
        analyser.getFloatTimeDomainData(samples);
        const rms = Math.sqrt(samples.reduce((sum, v) => sum + v * v, 0) / samples.length);
        level = Math.min(1, Math.max(0, (20 * Math.log10(rms + 1e-6) + 60) / 60));
        seconds = (Date.now() - started) / 1000;
        if (seconds >= MAX_SECONDS) stop();
      }, 80);
    } catch (e) {
      release(); phase = 'idle';
      error = e instanceof DOMException && e.name === 'NotAllowedError' ? 'Microphone access is blocked. Allow it in the browser, or upload a file.' : errorMessage(e, 'The microphone could not be started.');
    }
  }
  function stop() { if (recorder?.state === 'recording') recorder.stop(); }

  function choose(event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    input.value = ''; // so the same file can be chosen again
    if (!file) return;
    if (!ACCEPT.some((ext) => file.name.toLowerCase().endsWith(ext))) error = 'Upload an M4A, WAV, MP3, WebM or OGG clip.';
    else if (file.size > MAX_BYTES) error = 'Send a clip under 10 MB.';
    else score(file, file.name);
  }
  async function score(file: File, name: string) {
    if (clipUrl) URL.revokeObjectURL(clipUrl);
    clipUrl = URL.createObjectURL(file); clipName = name;
    result = null; error = ''; phase = 'scoring';
    const body = new FormData();
    body.append('file', file, file.name);
    try { result = await api<VoiceTestResult>('/officer/voice/test', { method: 'POST', body }); ontested?.(); }
    catch (e) { error = errorMessage(e, 'The clip could not be scored.'); }
    finally { phase = 'idle'; }
  }
  onDestroy(() => {
    destroyed = true;
    if (recorder?.state === 'recording') recorder.stop();
    release();
    if (clipUrl) URL.revokeObjectURL(clipUrl);
  });
</script>

<div class="tester">
  <div class="modes" role="group" aria-label="Clip source">
    <button type="button" aria-pressed={mode === 'record'} disabled={phase !== 'idle'} onclick={() => (mode = 'record')}><Icon name="mic" size={15} />Record from microphone</button>
    <button type="button" aria-pressed={mode === 'upload'} disabled={phase !== 'idle'} onclick={() => (mode = 'upload')}><Icon name="upload" size={15} />Upload audio file</button>
  </div>

  <div class="source">
    {#if mode === 'record'}
      {#if phase === 'recording'}
        <button type="button" class="button danger" onclick={stop}><Icon name="stop" size={15} />Stop and analyse</button>
        <span class="time">{seconds.toFixed(1)} s of {MAX_SECONDS} s</span>
        <span class="level" role="img" aria-label="Microphone level"><span style:transform={`scaleX(${level})`}></span></span>
      {:else}
        <button type="button" class="button" disabled={phase !== 'idle'} onclick={record}><Icon name="mic" size={15} />{phase === 'starting' ? 'Waiting for microphone…' : 'Start recording'}</button>
        <span class="muted">Up to {MAX_SECONDS} seconds. Try “bachao, help!” or a shout.</span>
      {/if}
    {:else}
      <label class="button" class:disabled={phase !== 'idle'}><Icon name="upload" size={15} />Choose a file<input class="sr-only" type="file" accept={`audio/*,${ACCEPT.join(',')}`} disabled={phase !== 'idle'} onchange={choose} /></label>
      <span class="muted">M4A, WAV, MP3, WebM or OGG, under 10 MB.</span>
    {/if}
  </div>

  <div aria-live="polite">
    {#if phase === 'scoring'}<p class="status">Analysing {clipName}… The first clip after a restart loads the models and can take a minute or more.</p>
    {:else if result}<p class="status"><strong>{flags.length ? `Would raise an alert: ${flags.join(', ')}.` : 'Would not raise an alert.'}</strong> {clipName}, round trip {durationLabel(result.latency_ms)}.</p>{/if}
  </div>
  {#if error}<div class="error" role="alert">{error}</div>{/if}
  {#if result}<VoiceReadout analysis={{ ...result.analysis, distress: result.distress }} src={clipUrl} {thresholds} breakdown />{/if}
</div>

<style>
  .tester{display:grid;gap:1rem}
  .modes{display:flex;flex-wrap:wrap;gap:.4rem}
  .modes button{display:inline-flex;align-items:center;gap:.4rem;min-height:36px;border:1px solid var(--line-strong);border-radius:8px;background:var(--surface);padding:.35rem .75rem;font-size:.86rem;font-weight:700;color:var(--ink-2);cursor:pointer}
  .modes button[aria-pressed='true']{background:var(--blue-soft);border-color:var(--blue);color:var(--navy)}
  .modes button:disabled{cursor:not-allowed;opacity:.6}
  .source{display:flex;align-items:center;gap:.9rem;flex-wrap:wrap}
  label.button:focus-within{box-shadow:var(--focus)}.disabled{opacity:.5;cursor:not-allowed}
  .time{font-weight:750;font-variant-numeric:tabular-nums}
  .level{flex:1 1 160px;max-width:320px;height:10px;border-radius:5px;background:#e9eef0;overflow:hidden}
  .level span{display:block;height:100%;background:var(--green);transform-origin:left}
  .status{margin:0;line-height:1.5}
</style>
