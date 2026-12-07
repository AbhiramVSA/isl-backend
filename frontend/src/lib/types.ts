export type Priority = 'CRITICAL' | 'HIGH' | 'NORMAL';
export type ReportStatus = 'NEW' | 'ACKNOWLEDGED' | 'ASSIGNED' | 'RESPONDING' | 'ARRIVED' | 'RESOLVED' | 'CANCELLED';

export interface Office { id: number; name: string; address: string; latitude: number; longitude: number; service_radius: number }
export interface Officer { id: number; name: string; badge_number: string; rank: string | null }
export interface Report {
  public_id: string; category: string; description: string; priority: Priority; status: ReportStatus;
  initial_latitude: number; initial_longitude: number; location_accuracy: number | null;
  formatted_address?: string | null; plus_code?: string | null; eta_seconds?: number | null; route_source?: 'routes_api' | 'haversine' | null;
  created_at: string; updated_at: string; acknowledged_at: string | null; responding_at: string | null;
  arrived_at: string | null; resolved_at: string | null; office: Office; assigned_officer: Officer | null;
  transcript_available: boolean;
  reference_code?: string | null; title?: string | null; severity?: string | null; situation_analysis?: string | null;
  recommended_actions?: string[] | null; transcript?: string | null; labels?: string[] | null; duration_ms?: number | null;
  location_label?: string | null; reporter_name?: string | null; source?: string | null; awaiting_reply?: boolean; caller_safe?: boolean;
}
export interface LiveStream {
  stream_id: string; started_at: string; ended_at: string | null; live: boolean; duration_ms: number; frames: number;
  reporter_name: string | null; caption: string; transcript: string; safety: string; report_id: string | null; recording_ready: boolean;
}
export interface ReportsPage { items: Report[]; page: number; page_size: number; total: number }
export interface RouteInfo { origin_latitude: number; origin_longitude: number; destination_latitude: number; destination_longitude: number; accuracy: number | null; duration_seconds: number; distance_meters: number; encoded_polyline: string }
export interface Location { latitude: number; longitude: number; accuracy: number | null; speed: number | null; heading: number | null; recorded_at: string }
export interface History { id: number; event: string; old_status: string | null; new_status: string | null; event_metadata: Record<string, unknown>; created_at: string }
export type PipelineStatus = 'not_run' | 'running' | 'done' | 'failed';
export type PipelineJob = { pipeline: 'audio' | 'sign'; name: string; target: string; label: string; status: PipelineStatus; error: string | null; started_at: string | null; finished_at: string | null; ms: number | null; attempts: number; summary: string | null; created_at: string | null };
export type FailedJob = PipelineJob & { report_id: string; reference_code: string | null; report_title: string | null };
export const pipelineStatusLabel: Record<PipelineStatus, string> = { not_run: 'Not run', running: 'Running…', done: 'Done', failed: 'Failed' };
export const pipelineStatusClass: Record<PipelineStatus, string> = { not_run: 'off', running: 'normal', done: 'ok', failed: 'critical' };

// --- voice detection and pipeline dashboard (backend/app/api/pipelines.py) ---
export type DistressLevel = 'critical' | 'elevated' | 'low' | 'none';
/** Which signals crossed their threshold. */
export type DistressFlags = Partial<Record<'scream' | 'fear' | 'keywords' | 'composite', boolean>>;
/** Runs count over all time and every attempt counts, except the `_24h` fields. */
export type PipelineTotals = {
  total_runs: number; done: number; failed: number; running: number; success_rate: number; avg_ms: number | null;
  audio_clips: number; audio_analyzed: number; distress_alerts: number; sign_transcriptions: number; runs_24h: number; distress_24h: number;
};
export type PipelineBreakdown = { total: number; done: number; failed: number; running: number; avg_ms: number | null };
/** `bucket` is the start of the hour or day, in UTC. */
export type TimelineBucket = { bucket: string; audio_runs: number; sign_runs: number; failed: number; distress_alerts: number };
export type TopLabel = { label: string; count: number; max_score: number };
export type TopKeyword = { keyword: string; count: number };
export type PipelineConfig = { audio_analysis_enabled: boolean; audio_scream_threshold: number; audio_fear_threshold: number; audio_distress_threshold: number };
export type AudioModelHealth = { name?: string; loaded?: boolean; error?: string | null };
export type ServiceHealth = {
  reachable: boolean; audio_status: string; device: string | null; models: Record<string, AudioModelHealth>;
  last_inference_ms: number | null; sign_model_loaded: boolean; error: string | null;
};
/** `days` is the window the timeline and the top lists cover. */
export type PipelineOverview = {
  days: number; totals: PipelineTotals; by_pipeline: Record<'audio' | 'sign', PipelineBreakdown>; timeline: TimelineBucket[];
  top_sounds: TopLabel[]; top_emotions: TopLabel[]; top_keywords: TopKeyword[]; config: PipelineConfig; service_health: ServiceHealth;
};
export type DashboardJob = FailedJob & { distress_level: string | null; distress_score: number | null };
export type JobPage = { items: DashboardJob[]; total: number };
export type AudioWindow = {
  start_s: number; end_s: number; rms: number; db: number; voiced: boolean; scream: number; fear: number;
  top_sound: string | null; top_sound_score: number;
};
/** What the recognition service says about one clip. Clips scored by an older version lack the optional fields. */
export type AudioAnalysis = {
  scream: number; fear: number; transcript: string; distress?: DistressFlags;
  distress_score?: number | null; distress_level?: string; triggers?: string[]; keywords?: string[]; keyword_score?: number; language?: string | null;
  sounds?: Record<string, number>; emotion?: Record<string, number>; seconds?: number | null; voiced_seconds?: number; speech_ratio?: number | null;
  peak_db?: number | null; avg_rms?: number; windows?: AudioWindow[]; models?: Record<string, string>; model_errors?: Record<string, string>;
};
/** A null `distress_score` means the clip was scored before the service sent a combined score. */
export type VoiceAlert = {
  history_id: number; report_id: string; reference_code: string | null; report_title: string | null; report_priority: Priority; report_status: ReportStatus;
  office_name: string; recorded_at: string; scream: number; fear: number; distress: DistressFlags; distress_score: number | null; distress_level: string;
  triggers: string[]; keywords: string[]; language: string | null; transcript: string; sounds: Record<string, number>; emotion: Record<string, number>;
  seconds: number | null; speech_ratio: number | null; peak_db: number | null; windows: AudioWindow[]; priority_escalated: boolean;
};
/** Critical distress heard on the phone of a caller with no open report. The last report is null when they have none. */
export type AmbientAlert = {
  key: string; user_id: number; detected_at: string; distress_level: string; distress_score: number | null; scream: number | null; fear: number | null;
  keywords: string[]; transcript: string; last_report_id: string | null; last_reference_code: string | null;
  reporter_name: string | null; reporter_phone: string | null; safety_needs: string[]; has_audio: boolean;
};
/** The live event leaves out who the caller is; the list endpoint adds it. */
export type AmbientEvent = Omit<AmbientAlert, 'reporter_name' | 'reporter_phone' | 'safety_needs' | 'has_audio'>;
export const needLabel: Record<string, string> = { deaf: 'Deaf', hard_of_hearing: 'Hard of hearing', blind: 'Blind', low_vision: 'Low vision', non_speaking: 'Cannot speak', wheelchair: 'Wheelchair user' };
/** backend/app/api/system.py. `free_gb` is null when the folder is missing. */
export type FolderHealth = { writable: boolean; free_gb: number | null };
export type SystemHealth = {
  checked_at: string; database: { ok: boolean; latency_ms: number }; recognition: ServiceHealth;
  push: { configured: boolean; project_id_set: boolean; active_tokens_total: number };
  storage: { uploads: FolderHealth; recordings: FolderHealth }; livekit: { configured: boolean };
};
export type VoiceTestResult = { analysis: AudioAnalysis; distress: DistressFlags; latency_ms: number };

/** Re-queues one pipeline on one clip or video; the server answers 202 and pushes pipeline.updated. */
export const rerunPath = (reportId: string, job: Pick<PipelineJob, 'pipeline' | 'target'>) => `/officer/reports/${reportId}/pipelines/${job.pipeline}/${encodeURIComponent(job.target)}`;
export type NotificationStatus = { fcm_configured: boolean; active_tokens: number; project_id_set: boolean };
export type PushResult = { sent: number; failed: number; skipped_unconfigured: boolean; deactivated: number };
export interface Related { nearby: (Report & { distance_km: number })[]; same_user: Report[]; same_office: Report[] }

export const statusLabel: Record<ReportStatus, string> = {
  NEW: 'New Report', ACKNOWLEDGED: 'Acknowledged', ASSIGNED: 'Assigned', RESPONDING: 'Responding',
  ARRIVED: 'Arrived', RESOLVED: 'Resolved', CANCELLED: 'Cancelled'
};


export type Role = 'USER' | 'OFFICER' | 'DISPATCHER' | 'OFFICE_ADMIN' | 'AUDITOR' | 'ADMIN';
export type AccountStatus = 'ACTIVE' | 'DISABLED';
export type Permission =
  | 'reports.view' | 'reports.respond' | 'reports.assign' | 'reports.prioritize' | 'reports.override' | 'reports.export'
  | 'staff.view' | 'staff.manage' | 'offices.view' | 'offices.manage' | 'offices.edit'
  | 'reporters.view' | 'reporters.manage' | 'audit.view' | 'analytics.view';

export interface Page<T> { items: T[]; page: number; page_size: number; total: number }
export interface OfficeRef { id: number; name: string }
export interface RoleInfo { role: Role; label: string; description: string; permissions: Permission[]; global_scope: boolean; grantable: boolean }
export interface Staff {
  id: number; account_id: number; name: string; email: string; phone: string | null; badge_number: string; rank: string | null;
  role: Role; role_label: string; status: AccountStatus; offices: OfficeRef[]; open_reports: number; created_at: string; last_login_at: string | null;
}
export interface AdminOffice extends Office { active: boolean; google_place_id?: string | null; created_at: string; staff_count: number; open_reports: number; total_reports: number }
export interface NearbyStation { place_id: string; name: string; address: string | null; latitude: number; longitude: number; distance_km: number; office_id: number | null }
export interface Reporter { id: number; account_id: number; name: string; email: string; phone: string | null; status: AccountStatus; created_at: string; last_login_at: string | null; total_reports: number; open_reports: number }
export type AdminReport = Report;
export interface AuditEntry { id: number; created_at: string; action: string; actor_type: string; actor_id: number | null; actor_name: string | null; actor_email: string | null; target_type: string; target_id: string | null; ip_address: string | null; metadata: Record<string, unknown> }
export interface CountItem { key: string; label: string; count: number }
export interface OfficerLoad { officer_id: number; name: string; active: number; resolved: number; duty_status?: string | null; avg_pickup_minutes?: number | null; avg_arrival_minutes?: number | null; avg_first_reply_minutes?: number | null }
export interface Analytics {
  days: number; total: number; open: number; resolved: number; critical_open: number; unassigned_open: number;
  avg_acknowledge_minutes: number | null; avg_arrival_minutes: number | null; avg_resolution_minutes: number | null;
  by_status: CountItem[]; by_priority: CountItem[]; by_category: CountItem[];
  daily: { date: string; created: number; resolved: number }[];
  offices: { office_id: number; name: string; total: number; open: number; resolved: number; avg_acknowledge_minutes: number | null }[];
  officers: OfficerLoad[];
}

export const roleLabel: Record<Role, string> = {
  USER: 'Reporter', OFFICER: 'Officer', DISPATCHER: 'Dispatcher', OFFICE_ADMIN: 'Office Admin', AUDITOR: 'Auditor', ADMIN: 'Super Admin'
};
export const priorityLabel: Record<Priority, string> = { CRITICAL: 'Critical', HIGH: 'High', NORMAL: 'Normal' };

export function minutesLabel(value: number | null): string {
  if (value === null) return '—';
  if (value < 1) return '<1 min';
  if (value < 90) return `${Math.round(value)} min`;
  if (value < 60 * 48) return `${(value / 60).toFixed(1)} h`;
  return `${(value / 1440).toFixed(1)} d`;
}

/** "MedicalEmergency" (an Equal app category) → "Medical emergency"; free-text categories pass through. */
export function categoryLabel(category: string): string {
  if (!/^[A-Z][a-z]+(?:[A-Z][a-z]+)+$/.test(category)) return category;
  const words = category.replace(/([a-z])([A-Z])/g, '$1 $2').toLowerCase();
  return words.charAt(0).toUpperCase() + words.slice(1);
}
