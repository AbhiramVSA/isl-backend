<script lang="ts" module>
  // Plain, short lines a Deaf or frightened caller can read at a glance.
  // Telugu and Hindi drafted for this console; have a native speaker confirm before live use.
  type Lang = 'en' | 'te' | 'hi';
  const languages: [Lang, string, string][] = [['en', 'EN', 'English'], ['te', 'తెలుగు', 'Telugu'], ['hi', 'हिन्दी', 'Hindi']];
  const repliesByLang: Record<Lang, string[]> = {
    en: [
      'We have your report. Help is coming.',
      'An officer is on the way. Stay where you are if it is safe.',
      'Are you safe right now? Reply yes or no.',
      'Can you move to a safe place nearby?',
      'Please turn on your location so we can find you.',
      'We have arrived. Look for an officer near you.'
    ],
    te: [
      'మీ ఫిర్యాదు మాకు అందింది. సహాయం వస్తోంది.',
      'ఒక అధికారి వస్తున్నారు. సురక్షితంగా ఉంటే మీరు ఉన్న చోటే ఉండండి.',
      'మీరు ఇప్పుడు సురక్షితంగా ఉన్నారా? అవును లేదా కాదు అని జవాబు ఇవ్వండి.',
      'దగ్గరలో ఉన్న సురక్షితమైన చోటుకి వెళ్ళగలరా?',
      'మిమ్మల్ని కనుగొనడానికి దయచేసి మీ లొకేషన్ ఆన్ చేయండి.',
      'మేము చేరుకున్నాము. మీ దగ్గర ఉన్న అధికారి కోసం చూడండి.'
    ],
    hi: [
      'आपकी रिपोर्ट हमें मिल गई है। मदद आ रही है।',
      'एक अधिकारी रास्ते में हैं। अगर सुरक्षित हो तो वहीं रहिए जहाँ आप हैं।',
      'क्या आप अभी सुरक्षित हैं? हाँ या नहीं में जवाब दीजिए।',
      'क्या आप पास में किसी सुरक्षित जगह जा सकते हैं?',
      'कृपया अपनी लोकेशन चालू करें ताकि हम आपको ढूँढ सकें।',
      'हम पहुँच गए हैं। अपने पास किसी अधिकारी को देखिए।'
    ]
  };
  const eta: Record<Lang, (m: number) => string> = {
    en: (m) => `We will reach you in about ${m} minutes.`,
    te: (m) => `సుమారు ${m} నిమిషాల్లో మేము మీ దగ్గరకు చేరుకుంటాము.`,
    hi: (m) => `हम लगभग ${m} मिनट में आप तक पहुँचेंगे।`
  };
  const etaMinutes = [5, 10, 20, 30];
</script>

<script lang="ts">
  // Two separate workspaces, each with its own draft, so a team note can never be sent to the caller.
  import { tick } from 'svelte';
  import type { History } from '$lib/types';
  import { localDateTime, localTime, parseApiTime } from '$lib/time';
  import Icon from './Icon.svelte';

  let { history, callerName, canPost, closed, busy, onsend }: {
    history: History[]; callerName: string; canPost: boolean; closed: boolean; busy: boolean;
    onsend: (mode: 'note' | 'message', text: string) => Promise<boolean>;
  } = $props();

  let tab = $state<'chat' | 'notes'>('chat');
  let message = $state(''); let note = $state('');
  let lang = $state<Lang>('en');
  let composer = $state<HTMLTextAreaElement | null>(null);

  const notes = $derived(history.filter((item) => item.event === 'NOTE').reverse());
  const messages = $derived(history.filter((item) => item.event === 'MESSAGE_TO_CALLER' || item.event === 'MESSAGE_FROM_CALLER'));
  const waiting = $derived(!closed && messages.at(-1)?.event === 'MESSAGE_FROM_CALLER');
  // What the caller also sees between messages in the app.
  const systemText: Record<string, string> = { CALLER_SAFE: 'Caller says they are safe now', PHOTO_REQUESTED: 'Photo requested', PHOTO_ADDED: 'Caller sent a photo' };
  const text = (item: History) => String(item.event_metadata.text ?? '');

  /** Adds a day heading when the date changes, and one name and time per run of messages. */
  const stream = $derived.by(() => {
    const items = history.filter((item) => item.event === 'MESSAGE_TO_CALLER' || item.event === 'MESSAGE_FROM_CALLER' || item.event in systemText);
    const sender = (item: History) => `${item.event}:${String(item.event_metadata.officer ?? '')}`;
    const near = (a: History, b: History | undefined) => b !== undefined && sender(a) === sender(b) && Math.abs(parseApiTime(a.created_at).getTime() - parseApiTime(b.created_at).getTime()) < 5 * 60_000;
    const dayOf = (item: History) => parseApiTime(item.created_at).toDateString();
    return items.map((item, i) => {
      const newDay = i === 0 || dayOf(item) !== dayOf(items[i - 1]);
      return { item, mine: item.event === 'MESSAGE_TO_CALLER', day: newDay ? (dayOf(item) === new Date().toDateString() ? 'Today' : parseApiTime(item.created_at).toLocaleDateString([], { weekday: 'short', day: 'numeric', month: 'short' })) : '', first: newDay || !near(item, items[i - 1]), last: !near(item, items[i + 1]) };
    });
  });

  // Follow new messages, unless the officer has scrolled up to read; then offer a way down.
  let scroller = $state<HTMLDivElement | null>(null);
  let atEnd = true; let newBelow = $state(false);
  const count = $derived(stream.length);
  function toEnd() { if (scroller) scroller.scrollTop = scroller.scrollHeight; atEnd = true; newBelow = false; }
  function scrolled() { if (scroller?.clientHeight) { atEnd = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 40; if (atEnd) newBelow = false; } }
  $effect(() => { if (count && tab === 'chat') { if (atEnd) toEnd(); else newBelow = true; } });

  async function send() {
    const body = message.trim();
    if (!body || busy) return;
    atEnd = true;
    // Anything typed while this one was on its way stays in the box.
    if ((await onsend('message', body)) && message.trim() === body) message = '';
    composer?.focus();
  }
  async function saveNote(event: SubmitEvent) {
    event.preventDefault();
    const body = note.trim();
    if (body && !busy && (await onsend('note', body)) && note.trim() === body) note = '';
  }
  function composerKey(event: KeyboardEvent) {
    // isComposing: Enter also picks a word in Telugu and Hindi keyboards.
    if (event.key !== 'Enter' || event.shiftKey || event.isComposing || event.keyCode === 229) return;
    event.preventDefault();
    if (!event.repeat) send();
  }
  function fill(value: string) { message = value; composer?.focus(); }
  async function tabKey(event: KeyboardEvent) {
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    event.preventDefault();
    tab = tab === 'chat' ? 'notes' : 'chat';
    await tick();
    document.getElementById(`casework-tab-${tab}`)?.focus();
  }
</script>

<section class="panel casework" aria-label="Caller chat and team notes">
  <div class="tabs" role="tablist" aria-label="Caller chat or internal notes">
    <button type="button" role="tab" id="casework-tab-chat" aria-controls="casework-chat" aria-selected={tab === 'chat'} tabindex={tab === 'chat' ? 0 : -1} onclick={() => (tab = 'chat')} onkeydown={tabKey}><Icon name="message" size={16} />Caller chat{#if waiting}<span class="dot"><span class="sr-only">, caller waiting for reply</span></span>{/if}</button>
    <button type="button" role="tab" id="casework-tab-notes" class="internal" aria-controls="casework-notes" aria-selected={tab === 'notes'} tabindex={tab === 'notes' ? 0 : -1} onclick={() => (tab = 'notes')} onkeydown={tabKey}><Icon name="lock" size={16} />Internal notes{notes.length ? ` (${notes.length})` : ''}</button>
  </div>

  <div class="pane chat" class:off={tab !== 'chat'} id="casework-chat" role="tabpanel" aria-labelledby="casework-tab-chat">
    <h3 class="print-only">Messages with the caller</h3>
    {#if waiting}<p class="waiting" role="status"><Icon name="clock" size={15} />Caller waiting for reply</p>{/if}
    <div class="stream-wrap">
      <!-- Focusable so the conversation can be scrolled from the keyboard. -->
      <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
      <div class="stream" bind:this={scroller} onscroll={scrolled} role="log" aria-label="Conversation with the caller" tabindex="0">
        {#each stream as { item, mine, day, first, last } (item.id)}
          {#if day}<p class="day">{day}</p>{/if}
          {#if systemText[item.event]}<p class="system">{systemText[item.event]} · {localTime(item.created_at)}</p>
          {:else}
            <div class="turn" class:mine class:first>
              {#if first}<span class="sender">{mine ? `${String(item.event_metadata.officer ?? 'Officer')} (officer)` : `${String(item.event_metadata.officer ?? callerName)} (caller)`}</span>{/if}
              <p class="bubble" dir="auto">{text(item)}</p>
              {#if last}<time title={localDateTime(item.created_at)}>{localTime(item.created_at)}</time>{/if}
            </div>
          {/if}
        {:else}<p class="system">No messages yet. What you send here appears in the caller’s Equal app.</p>{/each}
      </div>
      {#if newBelow}<button type="button" class="button small jump" onclick={toEnd}>New message below</button>{/if}
    </div>
    {#if canPost && !closed}
      <details class="quick">
        <summary>Quick replies and arrival time</summary>
        <div class="chips" role="group" aria-label="Quick replies" {lang}>{#each repliesByLang[lang] as reply (reply)}<button type="button" class="chip" onclick={() => fill(reply)}>{reply}</button>{/each}</div>
        <div class="chips" role="group" aria-label="Arrival time"><span class="label">Arriving in</span>{#each etaMinutes as m (m)}<button type="button" class="chip" onclick={() => fill(eta[lang](m))}>{m} min</button>{/each}</div>
      </details>
      <form onsubmit={(event) => { event.preventDefault(); send(); }}>
        <label class="sr-only" for="chat-compose">Message to the caller</label>
        <div class="compose">
          <textarea id="chat-compose" rows="2" maxlength="1000" bind:this={composer} bind:value={message} onkeydown={composerKey} placeholder="Message the caller in plain words"></textarea>
          <button class="button" disabled={busy || !message.trim()}><Icon name="send" size={16} />{busy ? 'Sending…' : 'Send'}</button>
        </div>
        <div class="foot">
          <small class="muted">Goes to the caller’s phone. Enter sends, Shift+Enter adds a line.</small>
          <div class="langs" role="group" aria-label="Quick reply language">{#each languages as [code, label, name] (code)}<button type="button" lang={code} title={`Quick replies in ${name}`} aria-pressed={lang === code} onclick={() => (lang = code)}>{label}</button>{/each}</div>
        </div>
      </form>
    {:else}<p class="muted readonly">{closed ? 'This report is closed, so the chat is read-only.' : 'Your role can read this chat but not reply.'}</p>{/if}
  </div>

  <div class="pane notes" class:off={tab !== 'notes'} id="casework-notes" role="tabpanel" aria-labelledby="casework-tab-notes">
    <h3 class="print-only">Internal notes</h3>
    <p class="team-only"><Icon name="lock" size={15} />Team only — caller cannot see these</p>
    {#if canPost && !closed}
      <form onsubmit={saveNote}>
        <label class="sr-only" for="note-compose">Internal note</label>
        <textarea id="note-compose" rows="3" maxlength="1000" bind:value={note} placeholder="Note for other officers"></textarea>
        <div class="foot"><small>Saved to the case record.</small><button class="button small" disabled={busy || !note.trim()}>{busy ? 'Saving…' : 'Save note'}</button></div>
      </form>
    {/if}
    <ul>
      {#each notes as item (item.id)}<li><span>{String(item.event_metadata.officer ?? 'Officer')} · <time>{localDateTime(item.created_at)}</time></span><p dir="auto">{text(item)}</p></li>
      {:else}<li class="none">No notes yet.</li>{/each}
    </ul>
  </div>
</section>

<style>
  .casework{padding:0;overflow:hidden}
  .tabs{display:grid;grid-template-columns:1fr 1fr;background:var(--surface-2);border-bottom:1px solid var(--line)}
  .tabs button{display:flex;align-items:center;justify-content:center;gap:.5rem;min-height:48px;border:0;border-bottom:3px solid transparent;background:transparent;font-weight:750;font-size:.94rem;color:var(--muted);cursor:pointer}
  .tabs button[aria-selected='true']{background:var(--surface);border-bottom-color:var(--blue);color:var(--ink)}
  .tabs .internal[aria-selected='true']{background:#fffaf0;border-bottom-color:var(--amber);color:#6b4000}
  .tabs button:focus-visible{box-shadow:inset 0 0 0 2px var(--blue)}
  .dot{width:9px;height:9px;border-radius:50%;background:var(--red)}
  .pane{padding:1rem 1.15rem 1.15rem;display:grid;grid-template-columns:minmax(0,1fr);gap:.75rem}
  .pane.off{display:none}
  .print-only{display:none}
  .waiting,.team-only{display:flex;align-items:center;gap:.45rem;margin:0;border-radius:8px;padding:.5rem .75rem;font-size:.88rem;font-weight:750}
  .waiting{background:var(--blue-soft);color:#14506a}

  .stream-wrap{position:relative}
  .stream{display:flex;flex-direction:column;gap:.2rem;min-height:160px;max-height:420px;overflow-y:auto;overscroll-behavior:contain;padding:.25rem .35rem}
  .day,.system{align-self:center;margin:.6rem 0 .3rem;color:var(--muted);font-size:.8rem;text-align:center}
  .day{font-weight:750}
  .turn{display:grid;justify-items:start;align-self:flex-start;max-width:min(80%,52ch)}
  .turn.first{margin-top:.5rem}
  .turn.mine{justify-items:end;align-self:flex-end}
  .sender,.turn time{color:var(--muted);font-size:.76rem}.sender{font-weight:700;margin-bottom:.15rem}
  .bubble{margin:0;padding:.55rem .8rem;border-radius:14px 14px 14px 4px;background:#e9eef0;color:var(--ink);line-height:1.45;white-space:pre-wrap;overflow-wrap:anywhere}
  .mine .bubble{border-radius:14px 14px 4px 14px;background:var(--navy);color:#fff}
  .jump{position:absolute;bottom:.5rem;left:50%;transform:translateX(-50%);box-shadow:var(--shadow-lg)}

  .quick summary{cursor:pointer;color:var(--blue);font-size:.88rem;font-weight:700}
  .chips{display:flex;flex-wrap:wrap;gap:.4rem;margin-top:.55rem}
  .label{align-self:center;color:var(--muted);font-size:.84rem;font-weight:700}
  .chip{border:1px solid var(--line-strong);background:var(--surface);color:var(--ink-2);border-radius:14px;padding:.35rem .7rem;font-size:.84rem;font-weight:600;cursor:pointer;text-align:left}
  .chip:hover{border-color:var(--blue);color:var(--blue)}
  form{display:grid;gap:.5rem}
  .compose{display:flex;align-items:flex-end;gap:.5rem}
  textarea{flex:1;width:100%;min-width:0;padding:.6rem .75rem;border:1px solid var(--line-strong);border-radius:8px;resize:vertical;line-height:1.4;background:var(--surface);color:var(--ink)}
  .foot{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:.5rem}
  .langs{display:flex;border:1px solid var(--line-strong);border-radius:8px;overflow:hidden}
  .langs button{min-height:32px;border:0;background:var(--surface);padding:.2rem .65rem;font-size:.82rem;font-weight:700;color:var(--ink-2);cursor:pointer}
  .langs button[aria-pressed='true']{background:var(--navy);color:#fff}
  .langs button:focus-visible{box-shadow:inset 0 0 0 2px var(--blue)}
  .readonly{margin:0;font-size:.88rem}

  .notes{background:#fffaf0}
  .team-only{background:var(--amber-soft);color:#6b4000}
  .notes textarea{border-color:#dcb878}
  .notes small{color:#6b4000}
  .notes ul{list-style:none;display:grid;gap:.5rem;margin:0;padding:0}
  .notes li{border:1px solid #ecd09f;border-radius:8px;padding:.6rem .75rem;background:var(--surface)}
  .notes li span{color:var(--muted);font-size:.8rem;font-weight:700}
  .notes li p{margin:.2rem 0 0;white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.45}
  .notes .none{border-style:dashed;color:var(--muted)}

  /* The printed case record carries both, whichever tab is open. */
  @media print{
    .tabs,form,.quick,.jump,.waiting,.readonly{display:none}
    .pane.off{display:grid}.print-only{display:block;margin:0}
    .stream{max-height:none;min-height:0;overflow:visible}
    .mine .bubble{background:none;color:var(--ink);border:1px solid #999}
  }
</style>
