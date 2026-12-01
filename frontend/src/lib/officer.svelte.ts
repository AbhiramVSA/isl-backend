import { browser } from '$app/environment';
import { api } from '$lib/api/client';

export type DutyStatus = 'on_duty' | 'break' | 'off_duty';
export const dutyLabel: Record<DutyStatus, string> = { on_duty: 'On duty', break: 'On break', off_duty: 'Off duty' };

/** The signed-in officer's duty status, shown in the sidebar and to whoever assigns reports. */
class Duty {
  status = $state<DutyStatus | null>(null);
  async load() {
    try { this.status = (await api<{ status: DutyStatus }>('/officer/me/duty')).status; } catch { this.status = null; }
  }
  async set(status: DutyStatus) {
    const previous = this.status;
    this.status = status;
    try { await api('/officer/me/duty', { method: 'PUT', body: JSON.stringify({ status }) }); }
    catch (e) { this.status = previous; throw e; }
  }
  async handover(note: string) {
    const result = await api<{ handed_over: number; kept_on_scene: number }>('/officer/me/handover', { method: 'POST', body: JSON.stringify({ note }) });
    this.status = 'off_duty';
    fieldLocation.stop();
    return result;
  }
}
export const duty = new Duty();

/**
 * Sends the officer's position while they are on the way, so the caller sees how far off
 * help is. Started by "On the way", stopped on arrival. At most one send per 20 seconds.
 */
class FieldLocation {
  sharing = $state(false);
  error = $state('');
  private watch: number | null = null;
  private lastSent = 0;
  start() {
    if (!browser || this.watch !== null) return;
    if (!navigator.geolocation) { this.error = 'This device cannot share its location.'; return; }
    this.watch = navigator.geolocation.watchPosition(
      (position) => {
        this.sharing = true; this.error = '';
        if (Date.now() - this.lastSent < 20_000) return;
        this.lastSent = Date.now();
        api('/officer/me/location', { method: 'POST', body: JSON.stringify({ latitude: position.coords.latitude, longitude: position.coords.longitude }) }).catch(() => {});
      },
      () => { this.error = 'Location permission was not granted, so the caller cannot see how far away you are.'; this.stop(); },
      { enableHighAccuracy: true, maximumAge: 15_000 }
    );
  }
  stop() {
    if (this.watch !== null) navigator.geolocation.clearWatch(this.watch);
    this.watch = null; this.sharing = false; this.lastSent = 0;
  }
}
export const fieldLocation = new FieldLocation();
