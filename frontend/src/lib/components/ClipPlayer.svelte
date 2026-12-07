<script lang="ts">
  // Caller audio needs the session token, so it is fetched as a blob. Only when asked for:
  // every fetch goes on the audit log as the officer having played the clip.
  import { onDestroy, tick } from 'svelte';
  import { errorMessage, fileUrl } from '$lib/api/client';
  import Icon from './Icon.svelte';

  let { path, src, currentTime = $bindable(0) }: { path?: string; src?: string; currentTime?: number } = $props();

  let loaded = $state(''); let loading = $state(false); let error = $state('');
  let audio = $state<HTMLAudioElement | null>(null);
  let destroyed = false;
  const url = $derived(src ?? loaded);

  async function load() {
    if (!path || loading) return;
    loading = true; error = '';
    try {
      const next = await fileUrl(path, 'This clip could not be opened.');
      if (destroyed) URL.revokeObjectURL(next); else loaded = next;
    } catch (e) { error = errorMessage(e, 'This clip could not be opened.'); }
    finally { loading = false; }
  }
  export async function playFrom(seconds: number) {
    if (!url) { await load(); await tick(); }
    if (!audio) return;
    if (audio.readyState === 0) await new Promise((resolve) => audio?.addEventListener('loadedmetadata', resolve, { once: true }));
    if (!audio) return;
    audio.currentTime = seconds;
    audio.play().catch(() => { /* blocked by the browser; the controls still work */ });
  }
  onDestroy(() => { destroyed = true; if (loaded) URL.revokeObjectURL(loaded); });
</script>

<div class="player">
  {#if url}<audio bind:this={audio} bind:currentTime controls preload="metadata" src={url}></audio>
  {:else}<button type="button" class="button secondary small" disabled={loading} onclick={() => playFrom(0)}><Icon name="play" size={14} />{loading ? 'Loading clip…' : 'Play clip'}</button>{/if}
  {#if error}<span class="failed" role="alert">{error}</span>{/if}
</div>

<style>
  .player{display:flex;align-items:center;gap:.6rem;flex-wrap:wrap;min-height:40px}
  audio{width:100%;height:40px}
  .failed{color:#922b26;font-size:.84rem}
  @media print{.player{display:none}}
</style>
