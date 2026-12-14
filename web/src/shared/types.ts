// Mirrors core/dawn_core/state/ui.py. Keep in sync when the state model changes.

export type FaceMode = 'standby' | 'sleep' | 'playing' | 'ringing' | 'countdown' | 'setup' | 'message' | 'lightwake';
export type SourceKind = 'dab' | 'chime' | 'url' | 'playlist' | 'airplay' | 'bluetooth' | 'buzzer' | 'none';
/** An alarm's ladder of sounds: its own source, then the chime, then the backup tone. */
export type RingTier = 'source' | 'chime' | 'buzzer';

export interface FaceMessage { title: string; body: string; level: 'info' | 'warning' | 'error'; until: string | null }
export interface SetupInfo { ssid: string; password: string | null; url: string; qr_payload: string }
export interface FaceState {
  mode: FaceMode; message: FaceMessage | null; hint: string | null; menu_open: boolean; menu_page: string | null;
  /** alarm management is open on the face: the encoder moves through it (unless an alarm rings) */
  alarms_open: boolean;
  wake_until: string | null; peek_until: string | null; shutdown_countdown: number | null; setup: SetupInfo | null; setup_open: boolean;
}
export interface DisplayState {
  brightness: number; target: number; mode: 'auto' | 'manual'; manual_until: string | null; night: boolean;
  palette: 'dark' | 'light' | 'night'; lux: number | null; sensor: string | null; sensor_found: boolean;
  layout: 'rect' | 'round'; low_cpu: boolean; overlay_dim: number; backlight_driver: string;
  sunrise: string | null; sunset: string | null; schedule_night: boolean; sun_elevation: number | null; sensor_note: string | null; show_seconds: boolean; ambient_after_s: number; scene: boolean;
  sleep: boolean; sleep_reason: string | null; sleep_enabled: boolean; sleep_next_start: string | null; sleep_next_end: string | null;
  sleep_screen_off: boolean; sleep_jump_s: number; sleep_level: number; room: 'dark' | 'bright' | 'between' | null;
  orbit: boolean; strip_autohide_s: number; scene_daily: boolean; cool: boolean;
}
export interface SinkInfo { id: string; name: string; description: string; kind: 'usb' | 'hifiberry' | 'headphones' | 'hdmi' | 'other'; active: boolean }
export interface EqState { enabled: boolean; bass_db: number; treble_db: number; bass_max_db: number; highpass_hz: number | null }
export interface SourceStatus { kind: SourceKind; priority: number; state: 'idle' | 'starting' | 'playing' | 'paused' | 'ducked' | 'error'; label: string; detail: string | null }
export interface AudioState {
  volume: number; muted: boolean; sink: SinkInfo | null; sinks: SinkInfo[]; pinned_sink: string | null; eq: EqState;
  active_source: SourceKind; sources: SourceStatus[]; volume_overlay_until: string | null; backend: string; audio_flowing: boolean;
}
export interface NowPlaying {
  source: SourceKind; title: string | null; artist: string | null; album: string | null; station: string | null; station_sid: string | null;
  logo_url: string | null; artwork_url: string | null; dls: string | null; slide_url: string | null; signal: number | null;
  codec: string | null; bitrate: number | null; url: string | null; started_at: string | null;
  position_s: number | null; duration_s: number | null; position_at: string | null;
}
export interface AlarmSummary {
  id: number; label: string; enabled: boolean; time: string; repeat: string; days: number[]; source: string; volume: number;
  skip_next: boolean; skip_public_holidays: boolean; next_at: string | null; light_wake: boolean;
  /** the engine cannot evaluate this row (a damaged row): it will not ring until it is edited */
  problem: string | null;
  /** fingerprint of its settings: sent back as If-Match, it turns a stale overwrite into a 412 */
  version: string;
}
/** `created`: when the alarm was made; with its id it names the alarm (SQLite gives an id again) */
export interface NextAlarm { id: number; label: string; at: string; in_seconds: number; light_wake_at: string | null; created?: string | null }
export interface RingingInfo {
  kind: 'alarm' | 'nap'; alarm_id: number | null; label: string; started_at: string; snoozed_until: string | null;
  /** the occurrence (scheduled time) of the alarm that rings; `test`: a test of it, not the alarm */
  occurrence?: string | null; test?: boolean;
  snooze_count: number; source: string; fallback: boolean; tier: RingTier; fallback_reason: string | null;
  audible: boolean | null; face_beep: boolean; piezo?: string | null; volume_target: number; ends_at: string | null;
}
export interface AlarmPrep {
  alarm_id: number; label: string; at: string; source: string; ready: boolean; pending: boolean; problems: string[]; start_tier: RingTier;
  checked_at: string | null;
}
export interface EveningCheck { alarm_id: number; label: string; at: string; ok: boolean | null; message: string; checked_at: string }
export interface AlarmsState {
  items: AlarmSummary[]; next: NextAlarm | null; ringing: RingingInfo | null; on_leave_until: string | null; light_wake_active: boolean;
  prepare: AlarmPrep | null; evening_check: EveningCheck | null;
  /** core could not read its alarms, or what it read may miss recent changes (the database is unreadable, or
   *  read-only with a write-ahead log it cannot read): `items` and `next` are not to be trusted */
  degraded: boolean; degraded_reason: string | null;
  /** Dawn's data disk away: the alarms of the SD card's copy the person has changed since, each with the occurrence it
   *  was due at when the copy was made: the face drops its ring of that very occurrence */
  changed_away?: { id: number; at: string | null; created?: string | null }[];
  /** the alarm engine ticks; false: core answers but evaluates no alarm, and the face rings by itself */
  engine_alive: boolean;
}
export interface TimerInfo { kind: 'sleep' | 'nap'; ends_at: string; total_s: number; remaining_s: number; fading: boolean }
export interface TimersState { sleep: TimerInfo | null; nap: TimerInfo | null; sleep_choices: number[]; nap_choices: number[] }
export interface DabService {
  sid: string; label: string; short_label: string; ensemble: string; ensemble_id: string; channel: string; bitrate: number | null;
  codec: string | null; pty: string | null; logo_url: string; signal: number | null; has_slide: boolean;
}
export interface ScanProgress { running: boolean; channel: string | null; index: number; total: number; found_services: number; found_ensembles: number; started_at: string | null }
export interface PowerState {
  mode: 'off' | 'auto' | 'on'; cool: boolean; reason: string; hot: boolean; standby: boolean; heat: boolean; heat_since: string | null; heat_stopped: string[]; poweroff_in_s: number | null; poweroff_step: string | null; dab_paused: boolean; dab_reason: string; cpu_cap_mhz: number | null; cool_today_s: number;
}
export interface DabState {
  enabled: boolean; available: boolean; sdr_present: boolean; tuner: string | null; channel: string | null; ensemble: string | null;
  sync: boolean; snr: number | null; services: DabService[]; scan: ScanProgress; last_scan_at: string | null; service_state: string; paused: string | null;
}
export interface Preset { id: number; label: string; source: string; logo_url: string | null; position: number }
export interface TimeSource { name: string; kind: 'gps' | 'dab' | 'ntp' | 'other'; state: string; selected: boolean; reach: number; last_rx_s: number | null; offset_ms: number | null; live: boolean }
export type GpsPresence = 'present' | 'missing' | 'absent' | 'off';
/** The receiver's LED (time_sources.gps.timepulse_led): what Dawn last did about it. */
export interface GpsLedInfo {
  setting: 'off' | 'on' | 'leave';
  result: 'pending' | 'applied' | 'nak' | 'unsupported' | 'absent' | 'failed' | 'no_original' | 'leave' | 'off';
  detail: string; led: 'dark' | 'blinking' | 'unknown'; receiver: string | null; at: string | null;
}
export interface GpsInfo {
  presence: GpsPresence; last_seen_at: string | null;
  available: boolean; fix: number; lat: number | null; lon: number | null; sats_used: number; sats_seen: number; time: string | null; device: string | null;
  source: string; hdop: number | null; snr_avg: number | null; led: GpsLedInfo;
}
export interface TimeSourcesState {
  active: 'GPS' | 'DAB' | 'NTP' | 'none'; synced: boolean; system_offset_ms: number | null; stratum: number | null; sources: TimeSource[];
  gps: GpsInfo; dab_time_live: boolean; chrony_available: boolean; updated_at: string | null;
}
export interface WeatherHour {
  time: string; code: number | null; icon: string | null; temperature: number | null; cloud_cover: number | null; precip_probability: number | null;
  precipitation: number | null; wind_kmh: number | null; gusts_kmh: number | null; visibility_m: number | null; is_day: boolean;
}
export interface WeatherState {
  available: boolean; stale: boolean; temperature: number | null; code: number | null; icon: string | null; description: string | null;
  is_day: boolean; t_min: number | null; t_max: number | null; sunrise: string | null; sunset: string | null; fetched_at: string | null;
  units: string; location_label: string | null; hours: WeatherHour[];
}
export interface NetworkInfo { online: boolean; ip: string | null; ssid: string | null; interface: string | null; hotspot_active: boolean; hotspot_ssid: string | null; wifi_configured: boolean | null; mdns_name: string | null }
export interface SystemState {
  model: string; hostname: string; cpu_temp_c: number | null; uptime_s: number; load1: number | null; mem_used_percent: number | null;
  throttled: number | null; throttle_flags: string[];
  sdr_present: boolean; sdr_tuner: string | null; panel: string; network: NetworkInfo; update_available: boolean; update_running: boolean;
  update_log: string | null; heartbeat_at: string | null; sim: boolean; version: string; git_rev: string | null; booted_at: string | null;
  config_error: string | null; storage_error?: string | null; storage_lasts?: string | null; data_away?: boolean; services: Record<string, string>; task_failures: { name: string; owner: string | null; at: number; error: string }[]; loops_dead: string[]; update_result: { status: string; message?: string; from?: string; to?: string; version?: string; at?: string } | null; can_wake: boolean;
}
export interface BtDevice { address: string; name: string; paired: boolean; connected: boolean; trusted: boolean; icon: string | null; rssi: number | null }
export interface BluetoothState { available: boolean; powered: boolean; discoverable: boolean; discoverable_until: string | null; scanning: boolean; name: string; devices: BtDevice[]; connected: string | null; playing: boolean }
export interface AirPlayState { available: boolean; name: string; active: boolean; client: string | null; playing: boolean }
export interface SettingsSummary {
  timezone: string; holiday_region: string; holiday_scope: string; latitude: number; longitude: number; location_source: 'gps' | 'config';
  name: string; clock_24h: boolean; theme: string; auth_required: boolean;
}
export interface DiagProblem { id: string; area: string; title: string; status: 'warn' | 'fail'; detail: string }
export interface DiagnosticsSummary { updated_at: string | null; fail: number; warn: number; problems: DiagProblem[] }
export interface UIState {
  version: number; now: string; tz: string; face: FaceState; display: DisplayState; audio: AudioState; now_playing: NowPlaying;
  alarms: AlarmsState; timers: TimersState; dab: DabState; presets: Preset[]; time_sources: TimeSourcesState; weather: WeatherState;
  system: SystemState; bluetooth: BluetoothState; airplay: AirPlayState; settings: SettingsSummary; diagnostics: DiagnosticsSummary; power: PowerState;
}

export const EMPTY_STATE: UIState = {
  version: 0, now: '', tz: 'Australia/Sydney',
  face: { mode: 'standby', message: null, hint: null, menu_open: false, menu_page: null, alarms_open: false, wake_until: null, peek_until: null, shutdown_countdown: null, setup: null, setup_open: false },
  display: { brightness: 60, target: 60, mode: 'auto', manual_until: null, night: false, palette: 'dark', lux: null, sensor: null, sensor_found: false, layout: 'rect', low_cpu: false, overlay_dim: 0, backlight_driver: 'none', sunrise: null, sunset: null, schedule_night: false, sun_elevation: null, sensor_note: null, show_seconds: false, ambient_after_s: 20, scene: true,
    sleep: false, sleep_reason: null, sleep_enabled: true, sleep_next_start: null, sleep_next_end: null, sleep_screen_off: false, sleep_jump_s: 120, sleep_level: 72, room: null,
    orbit: true, strip_autohide_s: 120, scene_daily: true, cool: false },
  audio: { volume: 35, muted: false, sink: null, sinks: [], pinned_sink: null, eq: { enabled: true, bass_db: 0, treble_db: 0, bass_max_db: 0, highpass_hz: null }, active_source: 'none', sources: [], volume_overlay_until: null, backend: 'sim', audio_flowing: false },
  now_playing: { source: 'none', title: null, artist: null, album: null, station: null, station_sid: null, logo_url: null, artwork_url: null, dls: null, slide_url: null, signal: null, codec: null, bitrate: null, url: null, started_at: null, position_s: null, duration_s: null, position_at: null },
  alarms: { items: [], next: null, ringing: null, on_leave_until: null, light_wake_active: false, prepare: null, evening_check: null, degraded: false, degraded_reason: null, engine_alive: true },
  timers: { sleep: null, nap: null, sleep_choices: [15, 30, 45, 60, 90], nap_choices: [20, 30, 45, 60] },
  dab: { enabled: true, available: false, sdr_present: false, tuner: null, channel: null, ensemble: null, sync: false, snr: null, services: [], scan: { running: false, channel: null, index: 0, total: 0, found_services: 0, found_ensembles: 0, started_at: null }, last_scan_at: null, service_state: 'unknown', paused: null },
  presets: [],
  time_sources: { active: 'none', synced: false, system_offset_ms: null, stratum: null, sources: [], gps: { presence: 'absent', last_seen_at: null, available: false, fix: 0, lat: null, lon: null, sats_used: 0, sats_seen: 0, time: null, device: null, source: 'none', hdop: null, snr_avg: null, led: { setting: 'off', result: 'pending', detail: '', led: 'unknown', receiver: null, at: null } }, dab_time_live: false, chrony_available: false, updated_at: null },
  weather: { available: false, stale: false, temperature: null, code: null, icon: null, description: null, is_day: true, t_min: null, t_max: null, sunrise: null, sunset: null, fetched_at: null, units: 'celsius', location_label: null, hours: [] },
  system: { model: '', hostname: 'dawn', cpu_temp_c: null, uptime_s: 0, load1: null, mem_used_percent: null, throttled: null, throttle_flags: [], sdr_present: false, sdr_tuner: null, panel: 'none', network: { online: false, ip: null, ssid: null, interface: null, hotspot_active: false, hotspot_ssid: null, wifi_configured: null, mdns_name: null }, update_available: false, update_running: false, update_log: null, heartbeat_at: null, sim: false, version: '', git_rev: null, booted_at: null, config_error: null, storage_error: null, storage_lasts: null, data_away: false, services: {}, task_failures: [], loops_dead: [], update_result: null, can_wake: false },
  bluetooth: { available: false, powered: false, discoverable: false, discoverable_until: null, scanning: false, name: 'Dawn', devices: [], connected: null, playing: false },
  airplay: { available: false, name: 'Dawn', active: false, client: null, playing: false },
  settings: { timezone: 'Australia/Sydney', holiday_region: 'NSW', holiday_scope: 'statewide', latitude: 0, longitude: 0, location_source: 'config', name: 'Dawn', clock_24h: true, theme: 'dark', auth_required: false },
  diagnostics: { updated_at: null, fail: 0, warn: 0, problems: [] },
  power: { mode: 'auto', cool: false, reason: 'starting', hot: false, standby: false, heat: false, heat_since: null, heat_stopped: [], poweroff_in_s: null, poweroff_step: null, dab_paused: false, dab_reason: '', cpu_cap_mhz: null, cool_today_s: 0 },
};
