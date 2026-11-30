// How an alarm is described in both UIs (the control UI's Alarms page and alarm management on the face): its days,
// its source, the form both edit; and which rung of its ladder of sounds is on (its own source, the chime, the backup
// tone), and whether the next alarm's preparation found it ready.
import type { AlarmPrep, DabService, RingingInfo, RingTier } from './types';

export const DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
export const STATES = ['ACT', 'NSW', 'NT', 'QLD', 'SA', 'TAS', 'VIC', 'WA'];

/** The settings of an alarm, as core's AlarmIn takes them. */
export interface AlarmForm {
  label: string; enabled: boolean; time: string; repeat: string; days: number[]; skip_public_holidays: boolean;
  holiday_region: string | null; holiday_scope: string | null; source: string; volume: number; ramp_seconds: number;
  snooze_minutes: number; fallback_after_s: number; max_ring_minutes: number; skip_next: boolean; light_wake: boolean; light_wake_minutes: number;
}

/** A new alarm (the same defaults as core's AlarmIn). */
export const EMPTY_ALARM: AlarmForm = {
  label: 'Alarm', enabled: true, time: '06:30', repeat: 'weekdays', days: [], skip_public_holidays: false, holiday_region: null, holiday_scope: null,
  source: 'chime:gentle_bell', volume: 70, ramp_seconds: 60, snooze_minutes: 9, fallback_after_s: 15, max_ring_minutes: 60, skip_next: false, light_wake: false, light_wake_minutes: 10,
};

export function repeatLabel(a: { repeat: string; days: number[] }): string {
  if (a.repeat === 'custom') return a.days.length ? a.days.map((d) => DAYS[d]).join(' ') : 'Never';
  return a.repeat[0].toUpperCase() + a.repeat.slice(1);
}

export function sourceLabel(src: string, services: DabService[]): string {
  const [kind, arg] = [src.split(':')[0], src.slice(src.indexOf(':') + 1)];
  if (kind === 'dab') return services.find((s) => s.sid === arg)?.label ?? `DAB ${arg.toUpperCase()}`;
  if (kind === 'chime') return `Chime · ${arg.replace('_', ' ')}`;
  if (kind === 'url') return `Stream · ${arg.replace(/^https?:\/\//, '')}`;
  if (kind === 'playlist') return `Playlist · ${arg}`;
  if (src === 'last-played') return 'Last played';
  return src;
}

export const TIER_LABEL: Record<RingTier, string> = { source: 'its own source', chime: 'the chime', buzzer: 'the backup tone' };

/** "Chime fallback active · no DAB signal on 9C", "Backup tone: …", or the source while it plays as set. */
export function ringNote(r: RingingInfo): string {
  if (r.tier === 'buzzer') return `Backup tone${r.fallback_reason ? ` · ${r.fallback_reason}` : ''}`;
  if (r.fallback) return `Chime fallback active${r.fallback_reason ? ` · ${r.fallback_reason}` : ''}`;
  return r.audible === false ? `${r.source} · no audio yet` : r.source;
}

/** For the next-alarm card while the alarm is being prepared (alarm_defaults.prepare_minutes ahead), else null. */
export function prepNote(p: AlarmPrep | null, alarmId: number | undefined): { ok: boolean; text: string } | null {
  if (!p || p.alarm_id !== alarmId) return null;
  if (p.ready) return { ok: true, text: 'Ready to ring' };
  if (p.pending) return { ok: true, text: `Getting ready: ${p.problems.join('; ')}` };
  const where = p.start_tier === 'source' ? '' : ` It will start on ${TIER_LABEL[p.start_tier]}.`;
  return { ok: false, text: p.problems.join('; ') + '.' + where };
}
