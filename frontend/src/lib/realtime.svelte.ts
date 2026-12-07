import { browser } from '$app/environment';
import { goto } from '$app/navigation';
import { auth } from '$lib/auth.svelte';
import { base } from '$lib/api/client';
import { toast } from '$lib/toast.svelte';
import type { AmbientEvent } from '$lib/types';
import { pct } from '$lib/voice';

/** Desktop notification that opens `href` when clicked. */
function notify(title: string, body: string, tag: string, href: string) {
  if (!document.hidden || !('Notification' in window) || Notification.permission !== 'granted') return;
  try {
    const notification = new Notification(title, { body, tag });
    notification.onclick = () => { window.focus(); notification.close(); void goto(href); };
  } catch {
    // Android only allows them through the service worker, which handles the click itself.
    navigator.serviceWorker?.getRegistration().then((registration) => registration?.showNotification(title, { body, tag, data: { href } })).catch(() => {});
  }
}

class ConnectionState {
  connected = $state(false);
  /** True once a connection attempt has failed or dropped; false while first connecting. */
  lost = $state(false);
  lastEvent = $state<Record<string, unknown> | null>(null);
  private socket: WebSocket | null = null;
  private retry = 1000;
  connect() {
    if (!browser || !auth.accessToken || this.socket) return;
    const url = new URL(base.replace(/^http/, 'ws') + '/ws/officer');
    url.searchParams.set('access_token', auth.accessToken);
    this.socket = new WebSocket(url);
    this.socket.onopen = () => { this.connected = true; this.lost = false; this.retry = 1000; };
    this.socket.onmessage = (message) => { this.lastEvent = JSON.parse(message.data); if (this.lastEvent?.type === 'report.created') sosAlerts.arrived(String(this.lastEvent.report_id ?? ''));
      // A caller writing back is waiting on a reply: say so wherever the officer is.
      const event = this.lastEvent;
      if (event?.type === 'report.updated' && event.assigned_officer_id != null && event.assigned_officer_id === auth.profile?.id) {
        toast.show('A report was assigned to you. Open it from Your active reports.', 'info', 10000);
        if (!sosAlerts.muted) sosAlerts.chime();
      }
      if (event?.type === 'report.escalated') {
        toast.show(`${String(event.officer ?? 'An officer')} asked for ${String(event.label ?? 'help').toLowerCase()}${event.text ? `: “${String(event.text).slice(0, 100)}”` : ''}.`, 'error', 12000);
        if (!sosAlerts.muted) sosAlerts.chime();
      }
      if (event?.type === 'report.audio_distress') voiceAlerts.heard(event as AudioDistressEvent);
      if (event?.type === 'voice.ambient_distress') voiceAlerts.ambient(event as unknown as AmbientEvent);
      if (event?.type === 'report.photo') toast.show('A caller sent a photo. Open their report to see it.', 'info', 8000);
      if (this.lastEvent?.type === 'report.safe') toast.show('A caller says they are safe now. Open their report to confirm.', 'success', 8000);
      if (this.lastEvent?.type === 'report.reply') toast.show(`Caller replied: “${String(this.lastEvent.text ?? '').slice(0, 120)}”`, 'info', 8000); };
    this.socket.onclose = () => { this.connected = false; this.socket = null; if (!auth.accessToken) return; this.lost = true; setTimeout(() => this.connect(), this.retry); this.retry = Math.min(this.retry * 2, 30000); };
  }
  close() { const socket = this.socket; this.socket = null; this.lost = false; socket?.close(); }
}
export const connection = new ConnectionState();

/**
 * New-SOS alerting, console-wide: a report arriving while the officer is on another
 * page or tab must not go unnoticed. Chime (mutable), unseen count, browser notification.
 */
class SosAlerts {
  unseen = $state(0);
  /** Report ids that arrived in the last few seconds, for a row highlight. */
  fresh = $state<string[]>([]);
  muted = $state(browser && localStorage.getItem('sos_muted') === '1');
  /** Whether this browser may show desktop notifications. */
  permission = $state<NotificationPermission | 'unsupported'>(browser && 'Notification' in window ? Notification.permission : 'unsupported');
  private audio: AudioContext | null = null;

  arrived(reportId: string) {
    // Already looking at the queue: the row highlight is enough, no badge to clear later.
    const watching = !document.hidden && ['/dashboard', '/reports'].includes(location.pathname);
    if (!watching) this.unseen += 1;
    if (reportId) {
      this.fresh = [...this.fresh, reportId];
      setTimeout(() => { this.fresh = this.fresh.filter((id) => id !== reportId); }, 8000);
    }
    if (!this.muted) this.chime();
    // One per report, so each opens its own.
    notify('New SOS report', 'A caller has filed a report in the Equal app.', `equal-sos-${reportId}`, reportId ? `/reports/${reportId}` : '/reports');
  }
  seen() { this.unseen = 0; }
  toggleMute() {
    this.muted = !this.muted;
    localStorage.setItem('sos_muted', this.muted ? '1' : '0');
    // Asking on a click: browsers refuse permission prompts that no gesture started.
    if (!this.muted && this.permission === 'default') void this.askPermission();
    if (!this.muted) this.chime();
  }
  async askPermission() { if (this.permission !== 'unsupported') this.permission = await Notification.requestPermission(); }
  chime() {
    try {
      this.audio ??= new AudioContext();
      const ctx = this.audio;
      // Created before any click (e.g. after a reload) it starts suspended and stays silent.
      if (ctx.state === 'suspended') void ctx.resume();
      const t = ctx.currentTime;
      for (const [i, freq] of [880, 1175].entries()) {
        const osc = ctx.createOscillator(); const gain = ctx.createGain();
        osc.frequency.value = freq; osc.type = 'sine';
        gain.gain.setValueAtTime(0.0001, t + i * 0.18);
        gain.gain.exponentialRampToValueAtTime(0.25, t + i * 0.18 + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, t + i * 0.18 + 0.35);
        osc.connect(gain).connect(ctx.destination); osc.start(t + i * 0.18); osc.stop(t + i * 0.18 + 0.4);
      }
    } catch { /* autoplay blocked until the officer interacts; the count still shows */ }
  }
}
export const sosAlerts = new SosAlerts();

/** Sent for every caller clip that crosses a distress threshold (backend/app/services/audio_analysis.py). */
type AudioDistressEvent = { report_id: string; scream?: number | null; fear?: number | null; distress_level?: string; keywords?: string[]; transcript?: string };

/** Distress heard in caller audio, console-wide: toast, chime, unseen count, browser notification. */
class VoiceAlerts {
  /** Distress clips since the officer last looked at the voice page. */
  unseen = $state(0);

  heard(event: AudioDistressEvent) {
    // One notification per report: clips arrive every half minute, so a new one replaces the last.
    this.alert('Distress detected in caller audio', event, `/reports/${event.report_id}`, 'Open report', `equal-voice-${event.report_id}`);
  }
  /** Critical distress on the phone of a caller who has no open report. */
  ambient(event: AmbientEvent) {
    this.alert('Critical distress heard, no report filed', event, '/voice', 'See voice detection', `equal-ambient-${event.user_id}`);
  }
  private alert(title: string, event: Omit<AudioDistressEvent, 'report_id'>, href: string, action: string, tag: string) {
    if (document.hidden || location.pathname !== '/voice') this.unseen += 1;
    const detail = [
      `scream ${pct(event.scream)}, fear ${pct(event.fear)}`,
      event.keywords?.length ? `keywords: ${event.keywords.slice(0, 4).join(', ')}` : '',
      event.transcript ? `“${event.transcript.slice(0, 100)}”` : ''
    ].filter(Boolean).join(' · ');
    toast.show(`${title}: ${detail}`, 'error', 15000, href, action);
    if (!sosAlerts.muted) sosAlerts.chime();
    notify(title, detail, tag, href);
  }
  seen() { this.unseen = 0; }
}
export const voiceAlerts = new VoiceAlerts();
