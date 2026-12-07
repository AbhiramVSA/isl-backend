import { onMount, untrack } from 'svelte';
import { connection } from '$lib/realtime.svelte';

const VOICE_EVENTS = ['report.audio_distress', 'voice.ambient_distress', 'voice.ambient_updated', 'report.audio', 'pipeline.updated'];

/** Calls `refresh` shortly after clips arrive, are scored, or a run starts or ends. Also on a timer:
    events only cover the officer's own offices, and any sent while offline are lost. */
export function refreshOnVoiceEvents(refresh: () => void, everyMs = 60_000) {
  let timer: ReturnType<typeof setTimeout> | undefined;
  onMount(() => {
    const poll = setInterval(() => { if (!document.hidden) refresh(); }, everyMs);
    return () => { clearInterval(poll); clearTimeout(timer); };
  });
  $effect(() => {
    if (!VOICE_EVENTS.includes(String(connection.lastEvent?.type))) return;
    // One clip sends three events; they share one refresh.
    untrack(() => { timer ??= setTimeout(() => { timer = undefined; refresh(); }, 600); });
  });
}
