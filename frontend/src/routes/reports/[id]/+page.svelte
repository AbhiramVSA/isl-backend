<script lang="ts">
  import { page } from '$app/state';
  import { goto } from '$app/navigation';
  import { onDestroy, onMount, untrack } from 'svelte';
  import { api, base, FriendlyError } from '$lib/api/client';
  import { auth } from '$lib/auth.svelte';
  import { connection } from '$lib/realtime.svelte';
  import { toast } from '$lib/toast.svelte';
  import { localDate, localDateTime, localTime, parseApiTime, relativeTime } from '$lib/time';
  import { categoryLabel, pipelineStatusClass, pipelineStatusLabel, priorityLabel, rerunPath, statusLabel, type History, type PipelineJob, type LiveStream, type Location, type Related, type Report, type ReportStatus } from '$lib/types';
  import GoogleRouteMap from '$lib/components/GoogleRouteMap.svelte';
  import LiveVideo from '$lib/components/LiveVideo.svelte';
  import LiveSignPlayer from '$lib/components/LiveSignPlayer.svelte';
  import SignVideoPlayer from '$lib/components/SignVideoPlayer.svelte';
  import CaseActions from '$lib/components/CaseActions.svelte';
  import MotionView from '$lib/components/MotionView.svelte';
  import type { MotionEvent, MotionSample, MotionTrack } from '$lib/motion';
  import Icon from '$lib/components/Icon.svelte';
  import Modal from '$lib/components/Modal.svelte';
  import { fieldLocation } from '$lib/officer.svelte';

  type StreamInfo = { active: boolean; requested: boolean; recording: boolean; recording_available: boolean; viewer_url?: string; access_token?: string };
  type SavedVideo = { id: string; label: string; mime_type: string; size: number | null; created_at: string };
  type SafetyProfile = { needs: string[]; preferred_contact: 'text' | 'video' | 'voice'; blood_group: string | null; medical_notes: string | null; emergency_contact_name: string | null; emergency_contact_phone: string | null };
  type Reporter = { name: string; email: string; phone: string | null; joined_at: string; last_login_at: string | null; total_reports: number; active_reports: number; resolved_reports: number; reports: Report[]; profile: SafetyProfile | null };
  const needLabel: Record<string, string> = { deaf: 'Deaf', hard_of_hearing: 'Hard of hearing', blind: 'Blind', low_vision: 'Low vision', non_speaking: 'Cannot speak', wheelchair: 'Wheelchair user' };
  const contactLabel = { text: 'Text message in the app', video: 'Video (sign language)', voice: 'Voice call' } as const;

  const id = $derived(page.params.id ?? '');
  let report = $state<Report | null>(null);
  let reporter = $state<Reporter | null>(null);
  const profile = $derived(reporter?.profile ?? null);
  // A voice call only helps a caller who can hear and speak.
  const canCall = $derived(Boolean(reporter?.phone) && !(profile?.needs ?? []).some((n) => n === 'deaf' || n === 'non_speaking'));
  let location = $state<Location | null>(null);
  let history = $state<History[]>([]);
  let related = $state<Related | null>(null);
  let stream = $state<StreamInfo | null>(null);
  let liveStream = $state<LiveStream | null>(null);
  let videos = $state<SavedVideo[]>([]);
  let videoUrls = $state<Record<string, string>>({});
  let selectedVideo = $state<string | null>(null);
  let loadingVideo = $state(false);
  let error = $state('');
  let busy = $state('');
  let now = $state(Date.now());
  let view = $state<'live' | 'recording' | 'livekit'>('recording');
  // Phone motion recorded with the signing video, kept in step with whichever player is showing.
  let motionSamples = $state.raw<MotionSample[]>([]);
  let motionEvents = $state.raw<MotionEvent[]>([]);
  let playheadMs = $state(0);
  let playDurationMs = $state(0);
  let livePlayer = $state<ReturnType<typeof LiveSignPlayer> | null>(null);
  let videoPlayer = $state<ReturnType<typeof SignVideoPlayer> | null>(null);
  const hasMotion = $derived(motionSamples.length > 0);
  function seekMotion(ms: number) { if (view === 'live') livePlayer?.seekTo(ms); else videoPlayer?.seekTo(ms); }

  const stale = $derived(location ? now - parseApiTime(location.recorded_at).getTime() > 120000 : false);
  const directionUrl = $derived(report ? `https://www.google.com/maps/dir/?api=1&destination=${report.initial_latitude},${report.initial_longitude}` : '#');
  const historyTranscript = $derived.by(() => {
    const item = [...history].reverse().find((entry) => entry.event === 'SIGN_TRANSCRIBED');
    const value = item?.event_metadata.transcript;
    return typeof value === 'string' ? value : '';
  });
  const transcript = $derived(report?.transcript?.trim() || historyTranscript);
  const heading = $derived(report ? report.title?.trim() || categoryLabel(report.category) : '');
  const canRespond = $derived(auth.can('reports.respond'));
  const isMine = $derived(Boolean(report?.assigned_officer && report.assigned_officer.id === auth.profile?.id));
  const closed = $derived(report?.status === 'RESOLVED' || report?.status === 'CANCELLED');

  const steps: { key: ReportStatus; label: string }[] = [
    { key: 'NEW', label: 'Received' },
    { key: 'ACKNOWLEDGED', label: 'Taken' },
    { key: 'RESPONDING', label: 'On the way' },
    { key: 'ARRIVED', label: 'On scene' },
    { key: 'RESOLVED', label: 'Resolved' }
  ];
  const stepIndex = $derived.by(() => {
    if (!report) return 0;
    const status = report.status === 'ASSIGNED' ? 'ACKNOWLEDGED' : report.status;
    return Math.max(0, steps.findIndex((step) => step.key === status));
  });
  const nextAction = $derived.by((): { action: string; label: string; tone?: string } | null => {
    if (!report || !canRespond) return null;
    if (report.status === 'NEW' && !report.assigned_officer) return { action: 'acknowledge', label: 'Take this report' };
    if (!isMine) return null;
    if (report.status === 'ACKNOWLEDGED' || report.status === 'ASSIGNED') return { action: 'respond', label: 'I’m on my way' };
    if (report.status === 'RESPONDING') return { action: 'arrive', label: 'I’ve arrived' };
    if (report.status === 'ARRIVED') return { action: 'resolve', label: 'Resolve report', tone: 'success' };
    return null;
  });

  const eventLabel: Record<string, string> = {
    REPORT_CREATED: 'Report received', OFFICE_ASSIGNED: 'Routed to the responsible office', OFFICER_ACKNOWLEDGED: 'Officer took the report',
    OFFICER_ASSIGNED: 'Officer assigned', OFFICER_UNASSIGNED: 'Returned to the open queue', RESPONDING: 'Officer on the way', ARRIVED: 'Officer on scene',
    RESOLVED: 'Report resolved', PRIORITY_CHANGED: 'Priority changed', STATUS_OVERRIDDEN: 'Status changed by a supervisor', LOCATION_UPDATED: 'Location updated',
    VIDEO_STARTED: 'Live video started', VIDEO_STOPPED: 'Live video stopped', SIGN_TRANSCRIBED: 'Signing video transcribed', SIGN_VIDEO_ATTACHED: 'Signing video attached',
    NOTE: 'Case note', MESSAGE_TO_CALLER: 'Message sent to the caller', MESSAGE_FROM_CALLER: 'Caller replied', CALLER_SAFE: 'Caller says they are safe now', OFFICER_RELEASED: 'Handed back to the queue',
    ESCALATED: 'Asked for more help', HANDOVER: 'Handed over at end of shift', MERGED: 'Merged into another report', DUPLICATE_ADDED: 'Duplicate report merged in',
    PHOTO_REQUESTED: 'Photo requested from the caller', PHOTO_ADDED: 'Caller sent a photo', AUDIO_ADDED: 'Audio from the caller\'s phone', AUDIO_DISTRESS: 'Distress heard in caller audio', RESOLUTION_NOTE: 'Outcome recorded'
  };

  // Case notes (team only) and messages (reach the caller's app). Both live in the timeline.
  const casework = $derived(history.filter((item) => ['NOTE', 'MESSAGE_TO_CALLER', 'MESSAGE_FROM_CALLER'].includes(item.event)).reverse());
  let composeMode = $state<'note' | 'message'>('note');
  let composeText = $state('');
  // Plain, short lines a Deaf or frightened caller can read at a glance.
  // Telugu and Hindi drafted for this console; have a native speaker confirm before live use.
  type Lang = 'en' | 'te' | 'hi';
  const langLabel: Record<Lang, string> = { en: 'English', te: 'తెలుగు', hi: 'हिन्दी' };
  let replyLang = $state<Lang>('en');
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
  const quickReplies = $derived(repliesByLang[replyLang]);
  const etaMinutes = [5, 10, 20, 30];
  async function post(mode: 'note' | 'message', text: string): Promise<boolean> {
    busy = 'compose';
    try {
      await api(`/officer/reports/${id}/${mode === 'note' ? 'notes' : 'messages'}`, { method: 'POST', body: JSON.stringify({ text }) });
      toast.success(mode === 'note' ? 'Note saved.' : 'Message sent. The caller sees it in the Equal app.');
      history = await api<History[]>(`/officer/reports/${id}/history`);
      return true;
    } catch (e) { toast.error(e instanceof FriendlyError ? e.message : 'This could not be saved.'); return false; }
    finally { busy = ''; }
  }
  async function sendCasework(event: SubmitEvent) {
    event.preventDefault();
    const text = composeText.trim();
    if (text && (await post(composeMode, text))) composeText = '';
  }
  // --- closing note --------------------------------------------------------
  let resolveOpen = $state(false); let outcome = $state('');
  async function resolveWithNote(event: SubmitEvent) {
    event.preventDefault();
    await action('resolve', { note: outcome.trim() });
    resolveOpen = false; outcome = '';
  }
  // --- escalate ------------------------------------------------------------
  let escalateOpen = $state(false); let escalateKind = $state<'backup' | 'ambulance' | 'fire'>('backup'); let escalateNote = $state('');
  async function escalate(event: SubmitEvent) {
    event.preventDefault();
    busy = 'escalate';
    try {
      await api(`/officer/reports/${id}/escalate`, { method: 'POST', body: JSON.stringify({ kind: escalateKind, note: escalateNote.trim() || null }) });
      toast.success('Sent. Everyone on shift at this office has been alerted.');
      escalateOpen = false; escalateNote = '';
      history = await api<History[]>(`/officer/reports/${id}/history`);
    } catch (e) { toast.error(e instanceof FriendlyError ? e.message : 'The request could not be sent.'); }
    finally { busy = ''; }
  }
  // --- merge ---------------------------------------------------------------
  let mergeTarget = $state<{ public_id: string; label: string } | null>(null);
  async function mergeInto() {
    if (!mergeTarget) return;
    busy = 'merge';
    try {
      await api(`/officer/reports/${id}/merge`, { method: 'POST', body: JSON.stringify({ into: mergeTarget.public_id }) });
      toast.success('Merged. This caller now gets the updates sent on the main report.');
      const into = mergeTarget.public_id; mergeTarget = null;
      goto(`/reports/${into}`);
    } catch (e) { toast.error(e instanceof FriendlyError ? e.message : 'The reports could not be merged.'); }
    finally { busy = ''; }
  }
  const mergedInto = $derived(history.find((item) => item.event === 'MERGED')?.event_metadata as { into?: string; ref?: string } | undefined);
  // --- photos --------------------------------------------------------------
  type Photo = { id: number; created_at: string };
  let photos = $state<Photo[]>([]); let photoUrls = $state<Record<number, string>>({});
  async function loadPhotos() {
    try {
      photos = await api<Photo[]>(`/officer/reports/${id}/photos`);
      for (const photo of photos) {
        if (photoUrls[photo.id]) continue;
        const response = await fetch(`${base}/officer/reports/${id}/photos/${photo.id}`, { headers: { Authorization: `Bearer ${auth.accessToken}` } });
        if (response.ok) photoUrls = { ...photoUrls, [photo.id]: URL.createObjectURL(await response.blob()) };
      }
    } catch { /* photos are optional */ }
  }
  // Background audio the app records while it is open; fetched with auth like photos.
  let audioClips = $state<Photo[]>([]); let audioUrls = $state<Record<number, string>>({});
  async function loadAudio() {
    try {
      audioClips = await api<Photo[]>(`/officer/reports/${id}/audio`);
      for (const clip of audioClips) {
        if (audioUrls[clip.id]) continue;
        const response = await fetch(`${base}/officer/reports/${id}/audio/${clip.id}`, { headers: { Authorization: `Bearer ${auth.accessToken}` } });
        if (response.ok) audioUrls = { ...audioUrls, [clip.id]: URL.createObjectURL(await response.blob()) };
      }
    } catch { /* audio is optional */ }
  }
  // Scores the recognition service added to each clip (scream/fear 0-1, transcript).
  type AudioAnalysis = { scream: number; fear: number; transcript: string; distress: { scream: boolean; fear: boolean } };
  const audioAnalysis = $derived(Object.fromEntries(history.filter((h) => h.event === 'AUDIO_ADDED' && h.event_metadata.analysis).map((h) => [h.id, h.event_metadata.analysis as AudioAnalysis])) as Record<number, AudioAnalysis>);
  const photoAsked = $derived.by(() => {
    const events = history.filter((h) => h.event === 'PHOTO_REQUESTED' || h.event === 'PHOTO_ADDED');
    return events.at(-1)?.event === 'PHOTO_REQUESTED';
  });
  async function requestPhoto() {
    busy = 'photo';
    try {
      await api(`/officer/reports/${id}/photo-request`, { method: 'POST' });
      toast.success('The caller has been asked for a photo.');
      history = await api<History[]>(`/officer/reports/${id}/history`);
    } catch (e) { toast.error(e instanceof FriendlyError ? e.message : 'The request could not be sent.'); }
    finally { busy = ''; }
  }
  const confirmSafeText = 'You told us you are safe. Reply yes if you are, or no if you still need help.';
  // Same place, within the hour, still open: likely more callers for one incident.
  const duplicates = $derived((related?.nearby ?? []).filter((r) => r.distance_km < 1 && !['RESOLVED', 'CANCELLED'].includes(r.status) && report && Math.abs(Date.parse(r.created_at) - Date.parse(report.created_at)) < 3_600_000));
  const safeAt = $derived([...history].reverse().find((item) => item.event === 'CALLER_SAFE')?.created_at ?? null);
  const canRelease = $derived(isMine && (report?.status === 'ACKNOWLEDGED' || report?.status === 'ASSIGNED' || report?.status === 'RESPONDING'));
  const timeline = $derived(history.filter((item) => item.event !== 'LOCATION_UPDATED' && item.event !== 'PIPELINE_RUN'));

  // Processing runs (sign transcription, audio scoring) on this case's clips and videos.
  let jobs = $state<PipelineJob[]>([]); let rerunning = $state('');
  const failedJobs = $derived(jobs.filter((job) => job.status === 'failed').length);
  async function loadJobs() {
    try { jobs = await api<PipelineJob[]>(`/officer/reports/${id}/pipelines`); } catch { /* the panel is optional */ }
  }
  async function rerun(job: PipelineJob) {
    rerunning = job.pipeline + job.target;
    try { await api(rerunPath(id, job), { method: 'POST' }); toast.success(`${job.name} queued.`); await loadJobs(); }
    catch (e) { toast.error(e instanceof Error ? e.message : 'Could not start that step.'); }
    finally { rerunning = ''; }
  }

  async function load() {
    loadPhotos();
    loadAudio();
    loadJobs();
    try {
      [report, reporter, location, history, related, stream, videos, liveStream] = await Promise.all([
        api<Report>(`/officer/reports/${id}`),
        api<Reporter>(`/officer/reports/${id}/reporter`).catch(() => null),
        api<Location | null>(`/officer/reports/${id}/location`),
        api<History[]>(`/officer/reports/${id}/history`),
        api<Related>(`/officer/reports/${id}/related`).catch(() => null),
        api<StreamInfo>(`/reports/${id}/stream`).catch(() => null),
        api<SavedVideo[]>(`/officer/reports/${id}/videos`),
        api<LiveStream | null>(`/officer/reports/${id}/live`).catch(() => null)
      ]);
      error = '';
      api<MotionTrack | null>(`/officer/reports/${id}/motion`).then((track) => {
        if (track && track.samples.length >= motionSamples.length) { motionSamples = track.samples; motionEvents = track.events; }
      }).catch(() => {});
      try { localStorage.setItem(`report:${id}`, JSON.stringify({ report, location, history, related })); } catch { /* storage unavailable */ }
      chooseView();
    } catch (e) {
      let cached: string | null = null;
      try { cached = localStorage.getItem(`report:${id}`); } catch { /* storage unavailable */ }
      if (cached) ({ report, location, history, related } = JSON.parse(cached));
      else error = e instanceof Error ? e.message : 'This report is unavailable.';
    }
  }
  function chooseView() {
    if (liveStream?.live) view = 'live';
    else if (stream?.active) view = 'livekit';
    else view = 'recording';
    if (!selectedVideo && videos.length) openVideo(videos[0]);
  }

  async function openVideo(video: SavedVideo) {
    selectedVideo = video.id;
    if (videoUrls[video.id]) return;
    loadingVideo = true;
    try {
      const response = await fetch(`${base}/officer/reports/${id}/videos/${video.id}`, { headers: { Authorization: `Bearer ${auth.accessToken}` } });
      if (!response.ok) throw new Error('This video could not be opened.');
      videoUrls = { ...videoUrls, [video.id]: URL.createObjectURL(await response.blob()) };
    } catch (e) { toast.error(e instanceof Error ? e.message : 'This video could not be opened.'); }
    finally { loadingVideo = false; }
  }

  async function action(name: string, body?: Record<string, unknown>) {
    busy = name;
    try {
      report = await api<Report>(`/officer/reports/${id}/${name}`, { method: 'POST', ...(body ? { body: JSON.stringify(body) } : {}) });
      if (name === 'respond') fieldLocation.start();
      if (name === 'arrive' || name === 'resolve') fieldLocation.stop();
      toast.success(name === 'acknowledge' ? 'You have taken this report.' : name === 'release' ? 'Handed back. It is in the open queue again.' : `Marked as ${statusLabel[report.status].toLowerCase()}.`);
      await load();
    } catch (e) { toast.error(e instanceof FriendlyError ? e.message : 'This action could not be completed.'); }
    finally { busy = ''; }
  }
  async function requestVideo() {
    busy = 'video';
    try { stream = await api<StreamInfo>(`/officer/reports/${id}/stream/request`, { method: 'POST' }); toast.success('The caller has been asked to start their camera.'); }
    catch (e) { toast.error(e instanceof Error ? e.message : 'The request could not be sent.'); }
    finally { busy = ''; }
  }
  async function copyRef() {
    if (!report) return;
    try { await navigator.clipboard.writeText(report.reference_code ?? report.public_id); toast.success('Reference copied.'); } catch { /* clipboard unavailable */ }
  }

  // One line an officer can read over the radio or paste into another system.
  const radioLine = $derived(report ? [
    `${priorityLabel[report.priority].toUpperCase()} ${categoryLabel(report.category)}`,
    report.location_label || (location ? `${location.latitude.toFixed(5)}, ${location.longitude.toFixed(5)}` : null),
    profile?.needs.length ? `Caller: ${profile.needs.map((n) => needLabel[n] ?? n).join(', ')}` : 'Caller may be Deaf, contact in writing',
    report.reference_code ? `Ref ${report.reference_code}` : null
  ].filter(Boolean).join(' · ') : '');
  async function copyRadio() {
    try { await navigator.clipboard.writeText(radioLine); toast.success('Copied for radio.'); } catch { toast.error('Copy is blocked in this browser.'); }
  }

  onMount(() => {
    load();
    const timer = setInterval(() => {
      now = Date.now();
      api<StreamInfo>(`/reports/${id}/stream`).then((value) => { const started = value.active && !stream?.active; stream = value; if (started && view !== 'live') view = 'livekit'; }).catch(() => {});
      api<SavedVideo[]>(`/officer/reports/${id}/videos`).then((value) => { const fresh = value.length !== videos.length; videos = value; if (fresh && !selectedVideo && value.length) openVideo(value[0]); }).catch(() => {});
    }, 5000);
    return () => clearInterval(timer);
  });
  $effect(() => {
    const event = connection.lastEvent;
    if (!event) return;
    // Pushed on every caller GPS ping: apply it in place instead of polling.
    if (event.type === 'location.updated' && event.report_id === id && event.location) { untrack(() => { location = event.location as Location; }); return; }
    if (event.type === 'pipeline.updated' && event.report_id === id) { untrack(() => loadJobs()); return; }
    const mine = event.report_id === id && ['transcription.ready', 'report.updated', 'report.reply', 'report.safe', 'report.photo', 'report.audio', 'live.linked'].includes(String(event.type));
    if (mine) untrack(() => load());
  });
  onDestroy(() => [...Object.values(videoUrls), ...Object.values(photoUrls), ...Object.values(audioUrls)].forEach((url) => URL.revokeObjectURL(url)));
</script>

<svelte:head><title>{heading || 'Report'} · Equal</title></svelte:head>

{#if error && !report}
  <div class="error" role="alert">{error}</div>
{:else if !report}
  <div class="skeleton" style="height:56px;margin-bottom:1rem"></div><div class="skeleton" style="height:420px"></div>
{:else}
  <a class="back" href="/reports"><span class="flip"><Icon name="chevron" size={16} /></span>Report queue</a>

  <header class="report-head">
    <div class="title-block">
      <div class="badges">
        <span class="pill {report.priority.toLowerCase()}">{priorityLabel[report.priority]} priority</span>
        <span class="pill plain status-{report.status.toLowerCase()}">{statusLabel[report.status]}</span>
        {#if liveStream?.live}<span class="pill live-badge">● Signing live</span>{/if}
        {#if report.source === 'quick_sos'}<span class="pill plain">Quick SOS — caller may be blind; call by voice</span>{/if}
      </div>
      <h1>{heading}</h1>
      <p class="meta">
        <button class="ref" onclick={copyRef} title="Copy reference">{report.reference_code ?? report.public_id.slice(0, 8)}</button>
        · Received {relativeTime(report.created_at)} · {report.office.name}
        {#if report.reporter_name || reporter}· from <strong>{report.reporter_name || reporter?.name}</strong>{/if}
      </p>
    </div>
    <div class="head-actions">
      <CaseActions {report} onchange={(updated) => { report = updated; load(); }} />
      <a class="button secondary" href={directionUrl} target="_blank" rel="noreferrer"><Icon name="map" size={16} />Directions</a>
      <button class="button ghost print-hide" onclick={copyRadio} title={radioLine}>Copy for radio</button>
      <button class="button ghost print-hide" onclick={() => print()}>Print summary</button>
      {#if canRelease}<button class="button ghost" disabled={!!busy} onclick={() => action('release')}>{busy === 'release' ? 'Working…' : 'Hand back'}</button>{/if}
      {#if !closed && auth.can('reports.respond')}<button class="button secondary print-hide" onclick={() => (escalateOpen = true)}><Icon name="alert" size={16} />Need help</button>{/if}
      {#if nextAction}<button class="button {nextAction.tone ?? ''}" disabled={!!busy} onclick={() => nextAction!.action === 'resolve' ? (resolveOpen = true) : action(nextAction!.action)}>{busy === nextAction.action ? 'Working…' : nextAction.label}</button>{/if}
    </div>
  </header>

  {#if report.status === 'CANCELLED'}
    <div class="cancelled">This report was cancelled by a supervisor.</div>
  {:else}
    <ol class="stepper" aria-label="Progress">
      {#each steps as step, index (step.key)}
        <li class:done={index < stepIndex || report.status === 'RESOLVED'} class:current={index === stepIndex && report.status !== 'RESOLVED'}>
          <span class="bullet">{#if index < stepIndex || report.status === 'RESOLVED'}<Icon name="check" size={13} />{:else}{index + 1}{/if}</span>
          <span class="step-label">{step.label}</span>
        </li>
      {/each}
    </ol>
  {/if}
  {#if duplicates.length && !closed}
    <div class="dup-banner" role="status"><Icon name="alert" size={18} /><span><strong>Possibly the same incident</strong> as {duplicates.length === 1 ? 'another open report' : `${duplicates.length} other open reports`} filed nearby within the hour:
      {#each duplicates as d, i (d.public_id)}{i ? ', ' : ' '}<a href={`/reports/${d.public_id}`}>{categoryLabel(d.category)} · {d.distance_km} km{d.assigned_officer ? ` · ${d.assigned_officer.name}` : ' · unclaimed'}</a>{/each}.</span>
      {#if auth.can('reports.respond')}<span class="dup-actions">{#each duplicates as d (d.public_id)}<button class="button small secondary" onclick={() => (mergeTarget = { public_id: d.public_id, label: `${categoryLabel(d.category)}, ${d.distance_km} km away` })}>Merge into {duplicates.length > 1 ? categoryLabel(d.category) : 'that report'}</button>{/each}</span>{/if}</div>
  {/if}
  {#if mergedInto?.into}
    <div class="safe-banner merged" role="status"><Icon name="info" size={18} /><span><strong>Merged</strong> into report <a href={`/reports/${mergedInto.into}`}>{mergedInto.ref ?? 'the main report'}</a>. Messages sent there reach this caller too.</span></div>
  {/if}
  {#if safeAt && !closed}
    <div class="safe-banner" role="status"><Icon name="check" size={18} /><span><strong>The caller says they are safe now</strong> ({relativeTime(safeAt)}). Confirm before closing: someone under threat may be made to press this.</span><button class="button small secondary" disabled={busy === 'compose'} onclick={() => post('message', confirmSafeText)}>Ask them to confirm</button></div>
  {/if}
  {#if report.assigned_officer}<p class="assignee">Handled by <strong>{report.assigned_officer.name}{isMine ? ' (you)' : ''}</strong></p>{/if}

  <div class="layout">
    <div class="main">
      <section class="panel media" aria-labelledby="video-title">
        <header class="media-head">
          <h2 id="video-title">Signing video</h2>
          <div class="tabs" role="group" aria-label="Video source">
            {#if liveStream}<button aria-pressed={view === 'live'} class:active={view === 'live'} onclick={() => (view = 'live')}>{liveStream.live ? 'Live' : 'Stream replay'}</button>{/if}
            {#if videos.length}<button aria-pressed={view === 'recording'} class:active={view === 'recording'} onclick={() => (view = 'recording')}>Recording{videos.length > 1 ? `s (${videos.length})` : ''}</button>{/if}
            {#if stream?.active}<button aria-pressed={view === 'livekit'} class:active={view === 'livekit'} onclick={() => (view = 'livekit')}>Live camera</button>{/if}
          </div>
        </header>

        {#if view === 'live' && liveStream}
          <LiveSignPlayer bind:this={livePlayer} streamId={liveStream.stream_id}
            ontime={(ms, total) => { playheadMs = ms; playDurationMs = total; }}
            onmotion={(batch) => { const last = motionSamples.at(-1)?.t_ms ?? -1; motionSamples = [...motionSamples, ...batch.filter((s) => s.t_ms > last)]; }}
            onmotionevent={(event) => { motionEvents = [...motionEvents, event]; }} />
        {:else if view === 'livekit' && stream?.active && stream.viewer_url && stream.access_token}
          <LiveVideo url={stream.viewer_url} token={stream.access_token} />
        {:else if videos.length && selectedVideo}
          {#if videoUrls[selectedVideo]}
            {@const video = videos.find((item) => item.id === selectedVideo)}
            {#key selectedVideo}<SignVideoPlayer bind:this={videoPlayer} ontime={(ms, total) => { playheadMs = ms; playDurationMs = total; }} src={videoUrls[selectedVideo]} label={video?.label ?? 'Signing video'} downloadName={`${report.reference_code ?? report.public_id}-${selectedVideo}`} />{/key}
          {:else}
            <div class="video-placeholder"><span class="spinner"></span>{loadingVideo ? 'Loading video…' : 'Preparing video…'}</div>
          {/if}
          {#if videos.length > 1}
            <div class="video-list">{#each videos as video (video.id)}<button class:active={selectedVideo === video.id} onclick={() => openVideo(video)}><Icon name="sign" size={15} />{video.label}<small>{localDateTime(video.created_at)}</small></button>{/each}</div>
          {/if}
        {:else}
          <div class="video-placeholder">
            <Icon name="sign" size={30} />
            <p>No signing video for this report yet.</p>
            {#if stream && !stream.active}<button class="button secondary" disabled={busy === 'video' || closed} onclick={requestVideo}>{stream.requested ? 'Request sent — ask again' : 'Ask the caller to go live'}</button>{/if}
          </div>
        {/if}
        {#if hasMotion || (view === 'live' && liveStream?.live)}
          <div class="motion-wrap"><MotionView samples={motionSamples} events={motionEvents} currentMs={playheadMs} durationMs={Math.max(playDurationMs, motionSamples.at(-1)?.t_ms ?? 0)} live={view === 'live' && !!liveStream?.live} onseek={seekMotion} /></div>
        {/if}
        <p class="hint">Tip: press <kbd>o</kbd> for hand and body landmarks, <kbd>j</kbd>/<kbd>l</kbd> to skip 10 s, <kbd>,</kbd>/<kbd>.</kbd> to step frames while paused.</p>
      </section>

      <section class="panel message" id="transcript">
        <p class="eyebrow">What they signed</p>
        {#if transcript}
          <blockquote>{transcript}</blockquote>
          <p class="caveat"><Icon name="info" size={14} />Machine translation from sign language. Confirm anything critical against the video.</p>
        {:else}
          <p class="muted">No transcript was produced. Watch the video above.</p>
        {/if}
        {#if report.labels?.length}<div class="glosses">{#each report.labels as label (label)}<span>{label}</span>{/each}</div>{/if}
      </section>

      <section class="panel">
        <h2>Situation</h2>
        <p class="description">{report.description}</p>
        {#if report.situation_analysis}<h3>Analysis</h3><p class="description">{report.situation_analysis}</p>{/if}
        {#if report.recommended_actions?.length}
          <h3>Recommended actions</h3>
          <ol class="actions-list">{#each report.recommended_actions as item (item)}<li>{item}</li>{/each}</ol>
        {/if}
      </section>

      {#if photos.length || (report.reference_code && !closed)}
        <section class="panel photos" aria-labelledby="photos-title">
          <div class="photos-head"><h2 id="photos-title">Photos from the caller</h2>
            {#if report.reference_code && !closed && auth.can('reports.respond')}<button class="button small secondary" disabled={busy === 'photo' || photoAsked} onclick={requestPhoto}>{photoAsked ? 'Waiting for photo…' : 'Ask for a photo'}</button>{/if}</div>
          {#if photos.length}
            <ul class="photo-grid">{#each photos as photo (photo.id)}<li>{#if photoUrls[photo.id]}<a href={photoUrls[photo.id]} target="_blank" rel="noreferrer"><img src={photoUrls[photo.id]} alt={`Photo sent by the caller ${relativeTime(photo.created_at)}`} /></a>{:else}<div class="skeleton photo-skel"></div>{/if}<small>{relativeTime(photo.created_at)}</small></li>{/each}</ul>
          {:else}<p class="muted">Ask for a photo of the scene, an injury or a suspect. The caller gets a camera button in the app.</p>{/if}
        </section>
      {/if}
      {#if audioClips.length}
        <section class="panel" aria-labelledby="audio-title">
          <h2 id="audio-title">Audio from the caller's phone</h2>
          <ul class="audio-list">{#each audioClips as clip (clip.id)}<li>{#if audioUrls[clip.id]}<audio controls preload="metadata" src={audioUrls[clip.id]}></audio>{:else}<div class="skeleton audio-skel"></div>{/if}<small>{relativeTime(clip.created_at)}</small>{#if audioAnalysis[clip.id]}{@const a = audioAnalysis[clip.id]}<div class="audio-cues">{#if a.distress.scream}<span class="chip alert">Scream or crying heard ({Math.round(a.scream * 100)}%)</span>{/if}{#if a.distress.fear}<span class="chip alert">Voice sounds fearful ({Math.round(a.fear * 100)}%)</span>{/if}{#if a.transcript}<q>{a.transcript}</q>{:else if !a.distress.scream && !a.distress.fear}<span class="muted">No speech or distress detected</span>{/if}</div>{/if}</li>{/each}</ul>
        </section>
      {/if}

      {#if jobs.length}
        <section class="panel" aria-labelledby="processing-title">
          <div class="panel-title-row"><h2 id="processing-title">Processing</h2>{#if failedJobs}<span class="pill critical">{failedJobs} failed</span>{/if}</div>
          <p class="muted">Sign transcription and audio scoring for this case. Run a step again if it failed or the result looks wrong.</p>
          <ul class="jobs">
            {#each jobs as job (job.pipeline + job.target)}
              <li class:failed={job.status === 'failed'}>
                <div class="job-head"><strong>{job.name}</strong><span class="pill {pipelineStatusClass[job.status]}">{pipelineStatusLabel[job.status]}</span></div>
                <small class="muted">{job.label}{#if job.created_at} · recorded {relativeTime(job.created_at)}{/if}{#if job.finished_at} · last run {relativeTime(job.finished_at)}{/if}{#if job.ms != null} in {(job.ms / 1000).toFixed(1)} s{/if}{#if job.attempts > 1} · {job.attempts} attempts{/if}</small>
                {#if job.error}<p class="job-error">{job.error}</p>{/if}
                {#if job.summary}<p class="job-summary">{job.summary}</p>{/if}
                {#if auth.can('reports.respond')}<button class="button ghost small" disabled={job.status === 'running' || rerunning === job.pipeline + job.target} onclick={() => rerun(job)}><Icon name="refresh" size={14} />{job.status === 'not_run' ? 'Run' : 'Run again'}</button>{/if}
              </li>
            {/each}
          </ul>
        </section>
      {/if}

      <section class="panel casework" aria-labelledby="casework-title">
        <h2 id="casework-title">Notes and messages</h2>
        {#if canRespond && !closed}
          <form onsubmit={sendCasework}>
            <div class="segmented" role="radiogroup" aria-label="Who sees this">
              <label class:on={composeMode === 'note'}><input type="radio" bind:group={composeMode} value="note" />Note for the team</label>
              <label class:on={composeMode === 'message'}><input type="radio" bind:group={composeMode} value="message" />Message the caller</label>
            </div>
            {#if composeMode === 'message'}
              <div class="quick" role="group" aria-label="Reply language">
                {#each Object.entries(langLabel) as [code, label] (code)}<button type="button" class="chip lang" aria-pressed={replyLang === code} onclick={() => (replyLang = code as Lang)}>{label}</button>{/each}
              </div>
              <div class="quick" role="group" aria-label="Quick replies">
                {#each quickReplies as reply (reply)}<button type="button" class="chip" onclick={() => (composeText = reply)}>{reply}</button>{/each}
              </div>
              <div class="quick" role="group" aria-label="Arrival time">
                <span class="quick-label">Arriving in</span>
                {#each etaMinutes as m (m)}<button type="button" class="chip" onclick={() => (composeText = eta[replyLang](m))}>{m} min</button>{/each}
              </div>
            {/if}
            <label class="sr-only" for="compose">{composeMode === 'note' ? 'Note' : 'Message to the caller'}</label>
            <textarea id="compose" rows="3" maxlength="1000" bind:value={composeText}
              placeholder={composeMode === 'note' ? 'Only officers see this.' : 'Plain words — the caller may be Deaf and reads this in the app.'}></textarea>
            <div class="compose-foot">
              <small class="muted">{composeMode === 'message' ? 'Sent to the caller’s phone straight away.' : 'Saved to the case timeline.'}</small>
              <button class="button small" disabled={busy === 'compose' || !composeText.trim()}>{busy === 'compose' ? 'Sending…' : composeMode === 'note' ? 'Save note' : 'Send message'}</button>
            </div>
          </form>
        {/if}
        {#if casework.length}
          <ul class="casework-list">
            {#each casework as item (item.created_at + item.event)}
              <li class:to-caller={item.event === 'MESSAGE_TO_CALLER'} class:from-caller={item.event === 'MESSAGE_FROM_CALLER'}>
                <span class="who">{item.event === 'MESSAGE_TO_CALLER' ? 'To caller' : item.event === 'MESSAGE_FROM_CALLER' ? 'From caller' : 'Note'} · {String(item.event_metadata.officer ?? 'Officer')} · {relativeTime(item.created_at)}</span>
                <p>{String(item.event_metadata.text ?? '')}</p>
              </li>
            {/each}
          </ul>
        {:else}<p class="muted">Nothing yet.</p>{/if}
      </section>

      {#if related && (related.nearby.length || related.same_user.length)}
        <section class="panel">
          <h2>Earlier reports</h2>
          <div class="related-stats"><div><strong>{related.nearby.length}</strong><span>within 10 km</span></div><div><strong>{related.same_user.length}</strong><span>from this caller</span></div><div><strong>{related.same_office.length}</strong><span>this office</span></div></div>
          {#if related.nearby.length}<ul class="link-list">{#each related.nearby.slice(0, 4) as item (item.public_id)}<li><a href={`/reports/${item.public_id}`}><span>{categoryLabel(item.category)}</span><small>{item.distance_km} km · {statusLabel[item.status]} · {localDate(item.created_at)}</small></a></li>{/each}</ul>{/if}
        </section>
      {/if}
    </div>

    <aside class="side">
      <section class="panel map-card">
        <header><h2>{stale ? 'Last known location' : 'Location'}</h2>{#if stale}<span class="pill warn">Not updated recently</span>{:else if location}<span class="pill ok">Live</span>{/if}</header>
        <div class="map-wrap"><GoogleRouteMap {report} {location} /></div>
        <p class="muted small">{report.formatted_address ?? report.location_label ?? `${report.initial_latitude.toFixed(5)}, ${report.initial_longitude.toFixed(5)}`}{report.plus_code ? ` · ${report.plus_code}` : ''}{location ? ` · updated ${relativeTime(location.recorded_at)}` : ''}</p>
      </section>

      <section class="panel">
        <h2>Caller</h2>
        {#if reporter}
          <div class="caller"><span class="avatar">{reporter.name.charAt(0)}</span><div><strong>{reporter.name}</strong><small>{reporter.email}</small></div></div>
          {#if profile?.needs.length}
            <ul class="needs" aria-label="Caller needs">{#each profile.needs as need (need)}<li>{needLabel[need] ?? need}</li>{/each}</ul>
          {/if}
          <dl>
            <div><dt>Phone</dt><dd>{#if reporter.phone}{reporter.phone}{#if canCall} · <a href={`tel:${reporter.phone}`}>Call</a>{/if}{:else}Not provided{/if}</dd></div>
            <div><dt>Contact by</dt><dd>{profile ? contactLabel[profile.preferred_contact] : 'Text or video — the caller uses sign language'}</dd></div>
            {#if profile?.blood_group}<div><dt>Blood group</dt><dd>{profile.blood_group}</dd></div>{/if}
            {#if profile?.medical_notes}<div><dt>Medical</dt><dd>{profile.medical_notes}</dd></div>{/if}
            {#if profile?.emergency_contact_name || profile?.emergency_contact_phone}
              <div><dt>Emergency contact</dt><dd>{profile.emergency_contact_name ?? ''}{#if profile.emergency_contact_phone} · <a href={`tel:${profile.emergency_contact_phone}`}>{profile.emergency_contact_phone}</a>{/if}</dd></div>
            {/if}
            <div><dt>Member since</dt><dd>{localDate(reporter.joined_at)}</dd></div>
          </dl>
          <div class="caller-stats"><div><strong>{reporter.total_reports}</strong><span>Reports</span></div><div><strong>{reporter.active_reports}</strong><span>Open</span></div><div><strong>{reporter.resolved_reports}</strong><span>Resolved</span></div></div>
        {:else}<p class="muted">Caller details are unavailable.</p>{/if}
      </section>

      <section class="panel">
        <h2>Timeline</h2>
        {#if timeline.length}
          <ol class="timeline">
            {#each timeline as item, index (index)}
              <li>
                <time title={localDateTime(item.created_at)}>{localTime(item.created_at)}</time>
                <span>{eventLabel[item.event] ?? 'Report updated'}{#if typeof item.event_metadata.to === 'string'} — {item.event_metadata.to}{/if}{#if item.event === 'PRIORITY_CHANGED' && typeof item.event_metadata.new === 'string'} — {item.event_metadata.new.toLowerCase()}{/if}
                  {#if item.event === 'ESCALATED' && typeof item.event_metadata.label === 'string'} — {item.event_metadata.label}{/if}
                  {#if ['RESOLUTION_NOTE', 'HANDOVER', 'ESCALATED'].includes(item.event) && typeof item.event_metadata.text === 'string' && item.event_metadata.text}<small>“{item.event_metadata.text}”</small>{/if}
                  {#if typeof item.event_metadata.reason === 'string' && item.event_metadata.reason}<small>“{item.event_metadata.reason}”</small>{/if}</span>
              </li>
            {/each}
          </ol>
        {:else}<p class="muted">No events yet.</p>{/if}
      </section>
    </aside>
  </div>

  {#if nextAction}
    <div class="mobile-cta"><button class="button {nextAction.tone ?? ''}" disabled={!!busy} onclick={() => action(nextAction!.action)}>{nextAction.label}</button><a class="button secondary" href={directionUrl} target="_blank" rel="noreferrer">Directions</a></div>
  {/if}
{/if}

<Modal bind:open={resolveOpen} size="sm" title="Resolve this report" description="Record the outcome. It goes on the case record and the printed summary.">
  <form class="modal-form" onsubmit={resolveWithNote}>
    <label class="field">Outcome<textarea rows="4" bind:value={outcome} required maxlength="1000" placeholder="What happened and what was done. Include an FIR number if one was registered."></textarea></label>
    <button class="button success" disabled={busy === 'resolve' || !outcome.trim()}>{busy === 'resolve' ? 'Resolving…' : 'Resolve report'}</button>
  </form>
</Modal>
<Modal bind:open={escalateOpen} size="sm" title="Ask for more help" description="Alerts everyone signed in at this office and records it on the case.">
  <form class="modal-form" onsubmit={escalate}>
    <fieldset class="kinds"><legend class="sr-only">What do you need?</legend>
      {#each [['backup', 'Police backup'], ['ambulance', 'Ambulance'], ['fire', 'Fire service']] as [value, label] (value)}
        <label class="kind"><input type="radio" name="kind" {value} bind:group={escalateKind} />{label}</label>
      {/each}
    </fieldset>
    <label class="field">Details (optional)<textarea rows="3" bind:value={escalateNote} maxlength="500" placeholder="For example: two injured, one unconscious."></textarea></label>
    <button class="button danger" disabled={busy === 'escalate'}>{busy === 'escalate' ? 'Sending…' : 'Send alert'}</button>
  </form>
</Modal>
<Modal bind:open={() => mergeTarget !== null, (v) => { if (!v) mergeTarget = null; }} size="sm" title="Merge into that report?" description="This report closes as a duplicate. Its caller is told and gets every message sent on the main report.">
  <p>Main report: <strong>{mergeTarget?.label}</strong></p>
  <button class="button" disabled={busy === 'merge'} onclick={mergeInto}>{busy === 'merge' ? 'Merging…' : 'Merge'}</button>
</Modal>

<style>
  .modal-form{display:grid;gap:.9rem}
  .kinds{border:0;padding:0;margin:0;display:grid;gap:.4rem}
  .kind{display:flex;align-items:center;gap:.6rem;border:1px solid var(--line-strong);border-radius:8px;padding:.6rem .8rem;font-weight:700;cursor:pointer}
  .kind:has(input:checked){border-color:var(--blue);background:var(--blue-soft)}
  .dup-actions{display:flex;flex-wrap:wrap;gap:.4rem}
  .safe-banner.merged{background:var(--blue-soft);color:#14506a;border-color:#bcd9e4}
  .photos-head{display:flex;justify-content:space-between;align-items:center;gap:1rem}
  .photo-grid{list-style:none;margin:.6rem 0 0;padding:0;display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:.6rem}
  .photo-grid img,.photo-skel{width:100%;aspect-ratio:4/3;object-fit:cover;border-radius:8px;border:1px solid var(--line);display:block}
  .photo-grid small{color:var(--muted)}
  .audio-list{list-style:none;margin:.6rem 0 0;padding:0;display:grid;gap:.5rem}
  .audio-list li{display:flex;align-items:center;gap:.75rem;flex-wrap:wrap}
  .audio-list audio{flex:1;min-width:220px;max-width:100%}
  .audio-skel{flex:1;height:40px;border-radius:8px}
  .audio-list small{color:var(--muted)}
  .panel-title-row{display:flex;align-items:center;gap:.6rem;flex-wrap:wrap}
  .jobs{list-style:none;margin:.6rem 0 0;padding:0;display:grid;gap:.5rem}
  .jobs li{display:grid;gap:.3rem;padding:.7rem .8rem;border:1px solid var(--line);border-radius:8px}
  .jobs li.failed{border-color:#efc5c1;background:#fffafa}
  .jobs .button{justify-self:start}
  .job-head{display:flex;align-items:center;justify-content:space-between;gap:.6rem;flex-wrap:wrap}
  .job-error{margin:0;color:#922b26;font-size:.86rem;overflow-wrap:anywhere}
  .job-summary{margin:0;font-size:.86rem;color:var(--ink-2);overflow-wrap:anywhere}
  .audio-cues{flex-basis:100%;display:flex;flex-wrap:wrap;gap:.4rem;align-items:center}
  .audio-cues .chip.alert{background:var(--red-soft);color:#922b26;border-color:#efc5c1}
  .audio-cues q{color:var(--ink);font-style:italic;overflow-wrap:anywhere}
  .chip.lang[aria-pressed='true']{background:var(--navy);border-color:var(--navy);color:#fff}
  .dup-banner{display:flex;gap:.6rem;align-items:flex-start;background:var(--amber-soft);color:#5c3a00;border:1px solid #ecd09f;border-radius:var(--radius);padding:.75rem 1rem;margin:0 0 1rem;line-height:1.45}
  .dup-banner a{color:inherit;font-weight:750}
  .safe-banner span{flex:1}
  .safe-banner{display:flex;gap:.6rem;align-items:flex-start;background:var(--green-soft);color:#14513a;border:1px solid #bfe0cf;border-radius:var(--radius);padding:.75rem 1rem;margin:0 0 1rem;line-height:1.45}
  .needs{list-style:none;margin:.6rem 0;padding:0;display:flex;flex-wrap:wrap;gap:.35rem}
  .needs li{background:var(--amber-soft);color:#6b4000;font-weight:800;font-size:.78rem;border-radius:999px;padding:.2rem .6rem}
  /* Print: the written record an officer files or hands over. Media and controls stay off paper. */
  @media print{
    :global(aside[aria-label="Sidebar"]),:global(.mobile-top),:global(.mobile-nav),:global(.toaster),
    .back,.head-actions,.media,.casework form,.print-hide,.map-card .map-wrap,.stepper{display:none !important}
    .layout{display:block}
    .panel{break-inside:avoid;box-shadow:none;border-color:#999}
  }
  .casework form{display:grid;gap:.6rem;margin-bottom:1rem}
  .casework .segmented{display:inline-flex;border:1px solid var(--line-strong);border-radius:9px;overflow:hidden;justify-self:start}
  .casework .segmented label{padding:.45rem .8rem;font-weight:700;font-size:.86rem;cursor:pointer;color:var(--ink-2)}
  .casework .segmented label.on{background:var(--navy);color:#fff}
  .casework .segmented input{position:absolute;opacity:0;pointer-events:none}
  .casework .segmented label:focus-within{box-shadow:var(--focus)}
  .casework textarea{width:100%;font:inherit;padding:.65rem .75rem;border:1px solid var(--line-strong);border-radius:8px;resize:vertical;background:var(--surface);color:var(--ink)}
  .quick{display:flex;flex-wrap:wrap;gap:.4rem}
  .quick-label{align-self:center;color:var(--muted);font-size:.82rem;font-weight:700;margin-right:.2rem}
  .chip{border:1px solid var(--line-strong);background:var(--surface);color:var(--ink-2);border-radius:999px;padding:.35rem .7rem;font:inherit;font-size:.82rem;font-weight:650;cursor:pointer;text-align:left}
  .chip:hover{border-color:var(--blue);color:var(--blue)}
  .chip:focus-visible{box-shadow:var(--focus);outline:0}
  .compose-foot{display:flex;justify-content:space-between;align-items:center;gap:1rem}
  .casework-list{list-style:none;margin:0;padding:0;display:grid;gap:.6rem}
  .casework-list li{border:1px solid var(--line);border-radius:8px;padding:.6rem .75rem;background:var(--surface-2)}
  .casework-list li.to-caller{background:var(--blue-soft);border-color:#c5dfe8}
  .casework-list li.from-caller{background:var(--green-soft);border-color:#bfe0cf}
  .casework-list .who{font-size:.78rem;font-weight:700;color:var(--muted)}
  .casework-list p{margin:.2rem 0 0;white-space:pre-wrap;line-height:1.45}
  .back{display:inline-flex;align-items:center;gap:.25rem;color:var(--muted);text-decoration:none;font-weight:650;font-size:.88rem;margin-bottom:.9rem}
  .back:hover{color:var(--ink)}.flip{display:inline-flex;transform:scaleX(-1)}
  .report-head{display:flex;justify-content:space-between;align-items:flex-start;gap:1.25rem;flex-wrap:wrap;margin-bottom:1.1rem}
  .title-block{min-width:0;flex:1 1 420px}
  .badges{display:flex;gap:.4rem;flex-wrap:wrap;margin-bottom:.5rem}
  .live-badge{background:#e5483f;color:#fff}.live-badge::before{display:none}
  h1{margin:0;font-size:clamp(1.45rem,2.6vw,2rem);letter-spacing:-.02em;line-height:1.2}
  .meta{margin:.45rem 0 0;color:var(--muted);font-size:.92rem}
  .ref{border:0;background:var(--surface-2);border:1px solid var(--line);border-radius:6px;padding:.05rem .4rem;font-family:ui-monospace,Menlo,monospace;font-size:.82rem;cursor:pointer;color:var(--ink)}
  .head-actions{display:flex;gap:.5rem;flex-wrap:wrap;align-items:center}
  .stepper{list-style:none;margin:0 0 .5rem;padding:0;display:grid;grid-template-columns:repeat(5,1fr);gap:.4rem}
  .stepper li{display:flex;align-items:center;gap:.5rem;padding:.55rem .7rem;border-radius:9px;background:var(--surface);border:1px solid var(--line);color:var(--muted);font-weight:650;font-size:.85rem}
  .stepper .bullet{display:grid;place-items:center;width:22px;height:22px;border-radius:50%;background:var(--surface-2);border:1px solid var(--line-strong);font-size:.72rem;font-weight:800;flex:0 0 auto}
  .stepper li.done{color:#176247;background:var(--green-soft);border-color:#b9dfcf}.stepper li.done .bullet{background:var(--green);border-color:var(--green);color:#fff}
  .stepper li.current{color:var(--navy);border-color:var(--navy);box-shadow:inset 0 0 0 1px var(--navy)}.stepper li.current .bullet{background:var(--navy);border-color:var(--navy);color:#fff}
  .cancelled{background:#eef0f1;border:1px solid var(--line);border-radius:9px;padding:.7rem .9rem;color:var(--ink-2);font-weight:650;margin-bottom:.5rem}
  .assignee{margin:.2rem 0 1.2rem;color:var(--muted);font-size:.9rem}
  .layout{display:grid;grid-template-columns:minmax(0,1fr) 360px;gap:1.25rem;align-items:start}
  .main,.side{display:grid;gap:1.25rem;min-width:0}
  .panel h2{font-size:1.02rem;margin:0 0 .8rem}.panel h3{font-size:.85rem;margin:1.1rem 0 .4rem;color:var(--ink-2)}
  .media{padding:1rem}
  .media-head{display:flex;justify-content:space-between;align-items:center;gap:1rem;margin-bottom:.8rem;flex-wrap:wrap}.media-head h2{margin:0}
  .tabs{display:flex;background:var(--surface-2);border:1px solid var(--line);border-radius:9px;padding:3px;gap:2px}
  .tabs button{border:0;background:transparent;padding:.4rem .75rem;border-radius:7px;font-weight:700;color:var(--muted);cursor:pointer;font-size:.85rem}
  .tabs button.active{background:var(--surface);color:var(--ink);box-shadow:var(--shadow)}
  .video-placeholder{display:grid;place-items:center;align-content:center;gap:.7rem;min-height:280px;background:#0b0f12;border-radius:12px;color:#b9c6cc;text-align:center;padding:1.5rem}
  .video-placeholder p{margin:0}
  .spinner{width:28px;height:28px;border-radius:50%;border:3px solid #ffffff30;border-top-color:#fff;animation:spin .9s linear infinite}@keyframes spin{to{transform:rotate(360deg)}}
  .video-list{display:flex;gap:.5rem;margin-top:.7rem;overflow-x:auto}
  .video-list button{display:grid;grid-template-columns:auto 1fr;column-gap:.4rem;align-items:center;text-align:left;border:1px solid var(--line);background:var(--surface);border-radius:9px;padding:.5rem .7rem;cursor:pointer;font-weight:650;font-size:.85rem;white-space:nowrap}
  .video-list button small{grid-column:2;color:var(--muted);font-weight:500}
  .video-list button.active{border-color:var(--blue);background:var(--blue-soft)}
  .motion-wrap{margin-top:1rem;padding-top:1rem;border-top:1px solid var(--line)}
  .hint{margin:.7rem 0 0;color:var(--muted);font-size:.78rem}
  kbd{font-family:ui-monospace,Menlo,monospace;font-size:.72rem;background:var(--surface-2);border:1px solid var(--line-strong);border-bottom-width:2px;border-radius:4px;padding:0 .3rem}
  .message{border-left:4px solid var(--blue)}
  blockquote{margin:.2rem 0 0;font-size:clamp(1.15rem,2vw,1.45rem);line-height:1.45;font-weight:650;color:var(--ink)}
  .caveat{display:flex;align-items:center;gap:.4rem;color:var(--muted);font-size:.8rem;margin:.8rem 0 0}
  .glosses{display:flex;flex-wrap:wrap;gap:.35rem;margin-top:.8rem}
  .glosses span{font-family:ui-monospace,Menlo,monospace;font-size:.75rem;background:var(--surface-2);border:1px solid var(--line);border-radius:5px;padding:.15rem .45rem;text-transform:uppercase}
  .description{line-height:1.6;color:var(--ink-2);margin:0;white-space:pre-line}
  .actions-list{margin:0;padding-left:1.2rem;display:grid;gap:.35rem;color:var(--ink-2);line-height:1.5}
  .related-stats,.caller-stats{display:grid;grid-template-columns:repeat(3,1fr);gap:.5rem}
  .related-stats div,.caller-stats div{background:var(--surface-2);border:1px solid var(--line);border-radius:8px;padding:.6rem;text-align:center}
  .related-stats strong,.caller-stats strong{display:block;font-size:1.25rem;font-variant-numeric:tabular-nums}
  .related-stats span,.caller-stats span{font-size:.72rem;color:var(--muted)}
  .link-list{list-style:none;margin:.8rem 0 0;padding:0}
  .link-list a{display:flex;justify-content:space-between;gap:1rem;padding:.6rem 0;border-top:1px solid var(--line);text-decoration:none}
  .link-list a:hover span{text-decoration:underline}.link-list small{color:var(--muted)}
  .map-card{padding:0;overflow:hidden}
  .map-card header{display:flex;justify-content:space-between;align-items:center;padding:1rem 1rem .7rem}.map-card h2{margin:0}
  .map-wrap{height:250px}.map-card .small{margin:0;padding:.7rem 1rem .9rem}
  .small{font-size:.82rem}
  .caller{display:flex;align-items:center;gap:.7rem;margin-bottom:.4rem}.caller div{display:grid;min-width:0}.caller small{color:var(--muted);overflow:hidden;text-overflow:ellipsis}
  .avatar{display:grid;place-items:center;width:40px;height:40px;border-radius:50%;background:var(--navy);color:#fff;font-weight:800;flex:0 0 auto}
  dl{margin:.6rem 0 .9rem}dl div{display:grid;grid-template-columns:110px 1fr;gap:.6rem;padding:.45rem 0;border-top:1px solid var(--line)}
  dt{font-size:.78rem;color:var(--muted);font-weight:700}dd{margin:0;font-size:.88rem}
  .timeline{list-style:none;margin:0;padding:0}
  .timeline li{display:grid;grid-template-columns:62px 1fr;gap:.5rem;position:relative;padding:.5rem 0 .5rem 1rem;border-left:2px solid #c8d9dd;font-size:.88rem}
  .timeline li::before{content:'';position:absolute;width:9px;height:9px;border-radius:50%;background:var(--blue);left:-5.5px;top:.85rem}
  .timeline time{font-size:.76rem;color:var(--muted);padding-top:.1rem}.timeline small{display:block;color:var(--muted);margin-top:.15rem}
  .status-new{background:#fff3d6;color:#7a4d00}.status-resolved{background:var(--green-soft);color:#176247}.status-cancelled{background:#eef0f1;color:#6b7a80}
  .status-responding,.status-arrived,.status-acknowledged,.status-assigned{background:var(--blue-soft);color:#195a71}
  .mobile-cta{display:none}
  @media(max-width:1100px){.layout{grid-template-columns:1fr}.side{grid-template-columns:repeat(auto-fit,minmax(300px,1fr))}}
  @media(max-width:760px){
    .head-actions .button:not(.secondary){display:none}
    .stepper{grid-template-columns:repeat(5,minmax(0,1fr))}.stepper li{flex-direction:column;padding:.5rem .2rem;font-size:.68rem;text-align:center;gap:.3rem}
    .mobile-cta{display:flex;gap:.5rem;position:fixed;z-index:90;left:0;right:0;bottom:calc(58px + env(safe-area-inset-bottom));padding:.6rem .9rem;background:var(--surface);border-top:1px solid var(--line)}
    .mobile-cta .button{flex:1}
    .media{padding:.6rem}
  }
</style>
