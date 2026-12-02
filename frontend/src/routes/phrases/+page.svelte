<script lang="ts">
  // Shown to a Deaf caller on scene: one short line per screen, as large as it fits.
  // Plain written phrases; no sign pictures, since a wrong sign is worse than plain text.
  const phrases = [
    { en: 'Police. You are safe now.', te: 'పోలీసులం. మీరు ఇప్పుడు సురక్షితంగా ఉన్నారు.', hi: 'पुलिस। अब आप सुरक्षित हैं।' },
    { en: 'Are you hurt?', te: 'మీకు గాయమైందా?', hi: 'क्या आपको चोट लगी है?' },
    { en: 'Show me where.', te: 'ఎక్కడో చూపించండి.', hi: 'मुझे दिखाइए कहाँ।' },
    { en: 'Wait here. I will come back.', te: 'ఇక్కడే ఉండండి. నేను తిరిగి వస్తాను.', hi: 'यहीं रुकिए। मैं वापस आऊँगा।' },
    { en: 'An ambulance is coming.', te: 'అంబులెన్స్ వస్తోంది.', hi: 'एम्बुलेंस आ रही है।' },
    { en: 'Write it down for me, please.', te: 'దయచేసి నాకు రాసి చూపించండి.', hi: 'कृपया मुझे लिखकर बताइए।' },
    { en: 'Is anyone else here?', te: 'ఇక్కడ ఇంకెవరైనా ఉన్నారా?', hi: 'क्या यहाँ कोई और है?' },
    { en: 'Come with me.', te: 'నాతో రండి.', hi: 'मेरे साथ आइए।' },
    { en: 'Yes', te: 'అవును', hi: 'हाँ' },
    { en: 'No', te: 'కాదు', hi: 'नहीं' }
  ];
  let index = $state(0);
  let lang = $state<'en' | 'te' | 'hi'>('en');
  const card = $derived(phrases[index]);
  const go = (delta: number) => { index = (index + delta + phrases.length) % phrases.length; };
  function onKey(event: KeyboardEvent) {
    if (event.key === 'ArrowRight' || event.key === ' ') { event.preventDefault(); go(1); }
    if (event.key === 'ArrowLeft') { event.preventDefault(); go(-1); }
  }
</script>

<svelte:head><title>Phrase cards · Equal</title></svelte:head>
<svelte:window onkeydown={onKey} />
<div class="page-head"><div><h1>Phrase cards</h1><p>Turn the screen to the caller. Tap the card for the next phrase.</p></div>
  <div class="langs" role="group" aria-label="Language">
    {#each [['en', 'English'], ['te', 'తెలుగు'], ['hi', 'हिन्दी']] as [code, label] (code)}<button class="lang" aria-pressed={lang === code} onclick={() => (lang = code as 'en' | 'te' | 'hi')}>{label}</button>{/each}
  </div>
</div>
<button class="card" onclick={() => go(1)} aria-live="polite" aria-label={`${card[lang]}. Card ${index + 1} of ${phrases.length}. Tap for next.`}>
  <span class="text" lang={lang}>{card[lang]}</span>
  {#if lang !== 'en'}<span class="sub">{card.en}</span>{/if}
</button>
<div class="nav">
  <button class="button secondary big" onclick={() => go(-1)}>Previous</button>
  <span class="count">{index + 1} / {phrases.length}</span>
  <button class="button big" onclick={() => go(1)}>Next</button>
</div>
<ul class="all" aria-label="All phrases">
  {#each phrases as p, i (p.en)}<li><button class:on={i === index} onclick={() => (index = i)}>{p[lang]}</button></li>{/each}
</ul>

<style>
  .langs{display:flex;gap:.4rem}
  .lang{border:1px solid var(--line-strong);background:var(--surface);border-radius:999px;padding:.4rem .8rem;font:inherit;font-weight:700;cursor:pointer}
  .lang[aria-pressed='true']{background:var(--navy);border-color:var(--navy);color:#fff}
  .card{width:100%;min-height:52vh;display:grid;place-content:center;gap:1rem;text-align:center;background:#fff;color:#0d1b21;border:3px solid #0d1b21;border-radius:18px;padding:2rem;cursor:pointer;font:inherit}
  .text{font-size:clamp(2.4rem,7vw,5.5rem);font-weight:800;line-height:1.15;text-wrap:balance}
  .sub{font-size:clamp(1rem,2.4vw,1.5rem);color:#44545b}
  .card:focus-visible{box-shadow:var(--focus);outline:0}
  .nav{display:flex;align-items:center;justify-content:space-between;gap:1rem;margin:1rem 0}
  .big{min-height:52px;min-width:140px;justify-content:center}
  .count{font-weight:800;font-variant-numeric:tabular-nums;color:var(--muted)}
  .all{list-style:none;padding:0;margin:0;display:flex;flex-wrap:wrap;gap:.4rem}
  .all button{border:1px solid var(--line-strong);background:var(--surface);border-radius:8px;padding:.4rem .7rem;font:inherit;cursor:pointer}
  .all button.on{border-color:var(--blue);color:var(--blue);font-weight:700}
</style>
