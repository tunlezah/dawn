// Alarm management on the face: the pure part. What a draft is, how days map to core's repeat modes, the value
// steps the controls move through, validation, and how an alarm is described on the 800x480 screen. No scheduling
// here: when an alarm next rings is core's answer (`next_at`), never worked out on the face.
import { DAYS, EMPTY_ALARM, type AlarmForm } from '../../shared/alarms';
import type { DabService, Preset } from '../../shared/types';

/** An alarm being edited: the settings core takes (AlarmIn), plus anything else the alarm came with, kept as read so
 *  a field this face does not know about yet goes back unchanged. */
export type Draft = AlarmForm & Record<string, unknown>;

/** What came with an alarm from core but is not a setting: never sent back. */
const OUT_ONLY = ['id', 'next_at', 'last_fired_occurrence', 'problem', 'version'];

export function newDraft(): Draft {
  return { ...EMPTY_ALARM, days: [] };
}

/** A draft from GET /api/alarms/{id}: every setting as stored, nothing else. */
export function draftFrom(alarm: Record<string, unknown>): Draft {
  const d: Record<string, unknown> = { ...EMPTY_ALARM };
  for (const [k, v] of Object.entries(alarm)) if (!OUT_ONLY.includes(k)) d[k] = v;
  d.days = Array.isArray(d.days) ? (d.days as unknown[]).filter((x): x is number => Number.isInteger(x)) : [];
  return d as Draft;
}

/** The body for POST / PUT: the draft's settings (out-only fields never go back), the label trimmed. */
export function bodyOf(d: Draft): Record<string, unknown> {
  const b: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(d)) if (!OUT_ONLY.includes(k)) b[k] = v;
  b.label = String(d.label ?? '').trim() || 'Alarm';
  return b;
}

/** What someone else changed, in a few words ("switched off", "time now 07:00"), between the alarm as it was read
 *  and as it is now. */
export function describeChanges(before: Draft, now: Draft, h24 = true): string[] {
  const out: string[] = [];
  const t = showTime(now.time, h24);
  if (before.enabled !== now.enabled) out.push(now.enabled ? 'switched on' : 'switched off');
  if (before.time !== now.time) out.push(`time now ${t.hm}${t.ampm ? ` ${t.ampm}` : ''}`);
  if (repeatText(before) !== repeatText(now)) out.push(`days now ${repeatText(now)}`);
  if (before.source !== now.source || before.volume !== now.volume || before.ramp_seconds !== now.ramp_seconds) out.push('sound');
  if (String(before.label) !== String(now.label)) out.push(`label now "${String(now.label)}"`);
  if (before.skip_next !== now.skip_next) out.push(now.skip_next ? 'skips the next one' : 'no longer skips the next one');
  if (!out.length && JSON.stringify(bodyOf(before)) !== JSON.stringify(bodyOf(now))) out.push('other settings');
  return out;
}

/** The draft has changes worth asking about before they are dropped. */
export function isDirty(d: Draft, base: Draft): boolean {
  return JSON.stringify(bodyOf(d)) !== JSON.stringify(bodyOf(base));
}

// ---- time ------------------------------------------------------------------------------------------------------
const pad2 = (n: number) => String(n).padStart(2, '0');

export function parseTime(t: string): { h: number; m: number } | null {
  const m = /^(\d{1,2}):(\d{2})$/.exec(String(t ?? '').trim());
  if (!m) return null;
  const h = Number(m[1]), min = Number(m[2]);
  return h <= 23 && min <= 59 ? { h, m: min } : null;
}

export const hhmm = (h: number, m: number) => `${pad2(h)}:${pad2(m)}`;

const wrap = (v: number, n: number) => ((v % n) + n) % n;

/** Hour up or down, round the clock (the minutes stay). */
export function stepHour(t: string, steps: number): string {
  const p = parseTime(t) ?? { h: 6, m: 30 };
  return hhmm(wrap(p.h + steps, 24), p.m);
}

/** Minutes up or down, round the hour (the hour stays, as on a wheel). */
export function stepMinute(t: string, steps: number): string {
  const p = parseTime(t) ?? { h: 6, m: 30 };
  return hhmm(p.h, wrap(p.m + steps, 60));
}

/** am to pm and back: the same hour on the other half of the day. */
export function flipHalf(t: string, pm: boolean): string {
  const p = parseTime(t) ?? { h: 6, m: 30 };
  return hhmm((p.h % 12) + (pm ? 12 : 0), p.m);
}

/** "06:30" as the clock shows times: { hm: "6:30", ampm: "am" } on a 12-hour clock, { hm: "06:30" } on 24. */
export function showTime(t: string, h24: boolean): { hh: string; mm: string; hm: string; ampm: string | null } {
  const p = parseTime(t);
  if (!p) return { hh: '--', mm: '--', hm: t || '--:--', ampm: null };
  if (h24) return { hh: pad2(p.h), mm: pad2(p.m), hm: hhmm(p.h, p.m), ampm: null };
  const h = p.h % 12 || 12;
  return { hh: String(h), mm: pad2(p.m), hm: `${h}:${pad2(p.m)}`, ampm: p.h >= 12 ? 'pm' : 'am' };
}

// ---- repeat ----------------------------------------------------------------------------------------------------
export const WEEKDAYS = [0, 1, 2, 3, 4];
export const WEEKENDS = [5, 6];
export const EVERY_DAY = [0, 1, 2, 3, 4, 5, 6];
export const DAY_LETTER = ['M', 'T', 'W', 'T', 'F', 'S', 'S'];
export type Shortcut = 'daily' | 'weekdays' | 'weekends' | 'once';
export const SHORTCUTS: { key: Shortcut; label: string }[] = [
  { key: 'daily', label: 'Every day' }, { key: 'weekdays', label: 'Weekdays' }, { key: 'weekends', label: 'Weekends' }, { key: 'once', label: 'Once' },
];

const same = (a: number[], b: number[]) => a.length === b.length && a.every((x, i) => x === b[i]);

/** The days an alarm rings on, as the seven day buttons show them (a one-off alarm: none). */
export function daysOf(r: { repeat: string; days: number[] }): number[] {
  switch (r.repeat) {
    case 'weekdays': return WEEKDAYS;
    case 'weekends': return WEEKENDS;
    case 'daily': return EVERY_DAY;
    case 'custom': return [...new Set(r.days.filter((d) => d >= 0 && d <= 6))].sort();
    default: return [];
  }
}

/** Core's repeat mode for a set of days: the named ones where they fit, `once` for none, else `custom`. */
export function repeatFor(days: number[]): { repeat: string; days: number[] } {
  const d = [...new Set(days.filter((x) => Number.isInteger(x) && x >= 0 && x <= 6))].sort();
  if (d.length === 0) return { repeat: 'once', days: [] };
  if (same(d, EVERY_DAY)) return { repeat: 'daily', days: [] };
  if (same(d, WEEKDAYS)) return { repeat: 'weekdays', days: [] };
  if (same(d, WEEKENDS)) return { repeat: 'weekends', days: [] };
  return { repeat: 'custom', days: d };
}

export function toggleDay(r: { repeat: string; days: number[] }, day: number): { repeat: string; days: number[] } {
  const cur = daysOf(r);
  return repeatFor(cur.includes(day) ? cur.filter((x) => x !== day) : [...cur, day]);
}

export function shortcut(key: Shortcut): { repeat: string; days: number[] } {
  return { repeat: key, days: [] };
}

/** Which shortcut the days amount to, if any (`custom` Mon-Fri reads as Weekdays too). */
export function shortcutOf(r: { repeat: string; days: number[] }): Shortcut | null {
  if (r.repeat === 'custom' && r.days.length === 0) return null; // stored as custom with no days: never rings
  const n = repeatFor(daysOf(r)).repeat;
  return n === 'custom' ? null : (n as Shortcut);
}

/** "Weekdays", "Every day", "Once", "Mon Wed Fri", "Never" (custom with no day). */
export function repeatText(r: { repeat: string; days: number[] }): string {
  if (r.repeat === 'custom' && daysOf(r).length === 0) return 'Never';
  const k = shortcutOf(r);
  if (k) return SHORTCUTS.find((s) => s.key === k)!.label;
  return daysOf(r).map((d) => DAYS[d]).join(' ');
}

// ---- stepped values ------------------------------------------------------------------------------------------------
// The values the +/- buttons and the knob step through. A value saved elsewhere that is not on the list (a ramp of
// 45 s typed in the web page) is kept as it is until it is changed, and then moves to its neighbour on the list.
export const VOLUME_STEPS = [1, ...Array.from({ length: 20 }, (_, i) => (i + 1) * 5)];
export const RAMP_STEPS = [0, 10, 20, 30, 45, 60, 90, 120, 180, 240, 300, 450, 600];
export const SNOOZE_STEPS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 15, 20, 25, 30, 40, 45, 50, 60];
export const LIGHT_STEPS = [1, 2, 3, 5, 10, 15, 20, 30, 45, 60];
export const MAX_RING_STEPS = [1, 2, 3, 5, 10, 15, 20, 30, 45, 60];
export const FALLBACK_STEPS = [3, 5, 8, 10, 15, 20, 30, 45, 60, 90, 120];

/** The value `steps` places along `list` from `value` (clamped to the ends). */
export function stepIn(list: number[], value: number, steps: number): number {
  if (!steps) return value;
  let i: number;
  if (steps > 0) {
    i = list.findIndex((x) => x > value);
    if (i < 0) return list[list.length - 1];
    i += steps - 1;
  } else {
    i = list.length - 1 - [...list].reverse().findIndex((x) => x < value);
    if (i > list.length - 1) return list[0];
    i += steps + 1;
  }
  return list[Math.max(0, Math.min(list.length - 1, i))];
}

/** A list of choices stepped round (holiday region, scope). */
export function cycle<T>(list: T[], value: T, steps: number): T {
  const i = Math.max(0, list.indexOf(value));
  return list[wrap(i + steps, list.length)];
}

export function fmtSeconds(s: number): string {
  if (s <= 0) return 'Off';
  if (s < 60) return `${s} s`;
  if (s % 60 === 0) return `${s / 60} min`;
  if (s % 30 === 0) return `${s / 60} min`.replace('.5 ', '½ ');
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')} min`;
}

// ---- validation ----------------------------------------------------------------------------------------------------
export const LABEL_MAX = 40;
const SOURCE_RE = /^(chime|dab|url|playlist):\S/;

const inRange = (v: unknown, lo: number, hi: number) => typeof v === 'number' && Number.isInteger(v) && v >= lo && v <= hi;

/** What stops the draft from being saved, in words for the screen (empty: it can be saved). Core checks it all again. */
export function validate(d: Draft): string[] {
  const out: string[] = [];
  if (!parseTime(d.time)) out.push('Set a time');
  if (d.repeat === 'custom' && daysOf(d).length === 0) out.push('Pick at least one day, or Once');
  if (!['once', 'weekdays', 'weekends', 'daily', 'custom'].includes(d.repeat)) out.push('Pick the days it rings');
  if (String(d.label ?? '').trim().length > LABEL_MAX) out.push(`Keep the label to ${LABEL_MAX} characters`);
  if (!(d.source === 'last-played' || SOURCE_RE.test(String(d.source ?? '')))) out.push('Pick a sound');
  if (!inRange(d.volume, 1, 100)) out.push('Volume must be 1 to 100');
  if (!inRange(d.ramp_seconds, 0, 600)) out.push('Fade-in must be 0 to 10 minutes');
  if (!inRange(d.snooze_minutes, 1, 60)) out.push('Snooze must be 1 to 60 minutes');
  if (!inRange(d.light_wake_minutes, 1, 60)) out.push('Light wake must be 1 to 60 minutes');
  if (!inRange(d.max_ring_minutes, 1, 60)) out.push('Stop after must be 1 to 60 minutes');
  if (!inRange(d.fallback_after_s, 3, 120)) out.push('Chime fallback must be 3 to 120 seconds');
  return out;
}

// ---- sources ---------------------------------------------------------------------------------------------------------
export interface Chime { name: string; label: string }
export interface Playlist { name: string; kind: string; tracks: number }
export const DEFAULT_CHIMES: Chime[] = [{ name: 'gentle_bell', label: 'Gentle bell' }, { name: 'rising_synth', label: 'Rising synth' }, { name: 'birds', label: 'Birds' }];

export type SourceKind = 'chime' | 'radio' | 'media';

export function sourceKind(src: string): SourceKind {
  if (src.startsWith('dab:')) return 'radio';
  if (src.startsWith('chime:')) return 'chime';
  return 'media';
}

/** What an alarm plays, named as a person would: "triple j", "Gentle bell", "Morning (playlist)", "Last played". */
export function sourceName(src: string, ctx: { services: DabService[]; presets: Preset[]; chimes?: Chime[] }): string {
  const arg = src.slice(src.indexOf(':') + 1);
  const preset = ctx.presets.find((p) => p.source === src);
  if (src === 'last-played') return 'Last played';
  if (src.startsWith('dab:')) return ctx.services.find((s) => s.sid.toLowerCase() === arg.toLowerCase())?.label ?? preset?.label ?? `DAB ${arg.toUpperCase()}`;
  if (src.startsWith('chime:')) return (ctx.chimes ?? DEFAULT_CHIMES).find((c) => c.name === arg)?.label ?? arg.replace(/_/g, ' ');
  if (preset) return preset.label;
  if (src.startsWith('playlist:')) return `${arg} (playlist)`;
  if (src.startsWith('url:')) return arg.replace(/^https?:\/\//, '').replace(/\/.*$/, '') || 'Stream';
  return src;
}

/** The kind of source in a word, for the list: "DAB+", "Chime", "Stream", "Playlist". */
export function sourceKindLabel(src: string): string {
  if (src.startsWith('dab:')) return 'DAB+';
  if (src.startsWith('chime:')) return 'Chime';
  if (src.startsWith('playlist:')) return 'Playlist';
  if (src.startsWith('url:')) return 'Stream';
  return '';
}
