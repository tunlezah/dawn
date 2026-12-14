// The face's own safety net for alarms. It needs nothing from core's audio, only Chromium's:
//  - core asks for it (`ringing.face_beep`: the alarm is on its backup tone, so core's own sound may not be getting
//    out), and the face beeps along;
//  - core does not answer when an alarm is due (crashed, hung, or restarting for too long), or answers but cannot
//    read its alarms (`alarms.degraded`: the database on the SD card is unreadable): the face rings by itself, from
//    the last next-alarm time and ring it heard. That is kept in localStorage, so a reload of the page still knows
//    it, and a core that has lost its alarms does not overwrite it with nothing.
// The kiosk runs Chromium with --autoplay-policy=no-user-gesture-required, so it can sound without a touch. The
// loudness is the speaker's volume as core last set it; while core is down nothing can change it.

import { useEffect, useRef, useState } from 'react';
import type { UIState } from '../shared/types';

export const STALE_MS = 20_000; // no state from core for this long, and no answer from /api/health: core is down
export const LOCAL_AFTER_MS = 45_000; // how long the face waits for core past an alarm (or a lost ring) before ringing
export const LOCAL_MAX_MS = 60 * 60_000; // an alarm stops an hour after it first rang (as core's), snoozes included
export const LOCAL_SNOOZE_MS = 9 * 60_000;
const KEY = 'dawn.face.backup';
export const DOWN_WHY = 'Dawn is not responding';
export const DEGRADED_WHY = 'Dawn cannot use its alarms as saved';
export const STUCK_WHY = 'Dawn is not keeping time';

/** What the face last heard from core about alarms. */
export interface Heard {
  // `created`: when the alarm was made (with its id, it names the alarm: SQLite gives an id again)
  next: { id: number; label: string; at: string; created?: string | null } | null;
  // `beep`: core had asked the face to beep along (its own sound may not be getting out)
  // `ends`: when core would stop it (an hour from the first sound at most)
  ring: { label: string; started: string; snoozedUntil: string | null; beep?: boolean; ends?: string | null } | null;
  at: number; // when (ms)
}

/** A ring the face is running by itself until `until` (ms); `why` says what is wrong with core. */
export interface LocalRing { key: string; label: string; since: number; until: number; snoozedUntil: number | null; why: string }

/** The ring the face owes while core is down, or null. Pure: `heard` is the last thing core said, `silenced` the
 *  rings stopped on the face already. */
export function owedRing(heard: Heard | null, now: number, silenced: readonly string[]): { key: string; label: string; due: number; until: number } | null {
  if (!heard) return null;
  // `until`: an alarm stops an hour after it first rang, whoever rings it and however often it was snoozed
  const cands: { key: string; label: string; due: number; until: number }[] = [];
  if (heard.ring) {
    // core went away while ringing (rings again 45 s later; at once if the face was already beeping along, so there
    // is no silent gap), or while snoozed (rings 45 s after the snooze's end)
    const snooze = heard.ring.snoozedUntil ? Date.parse(heard.ring.snoozedUntil) : NaN;
    const wait = heard.ring.beep && !Number.isFinite(snooze) ? 0 : LOCAL_AFTER_MS;
    const ends = heard.ring.ends ? Date.parse(heard.ring.ends) : NaN;
    const until = Number.isFinite(ends) ? ends : Date.parse(heard.ring.started) + LOCAL_MAX_MS;
    cands.push({ key: `ring:${heard.ring.started}`, label: heard.ring.label, due: (Number.isFinite(snooze) ? Math.max(snooze, heard.at) : heard.at) + wait, until });
  }
  if (heard.next) {
    const at = Date.parse(heard.next.at);
    if (Number.isFinite(at)) cands.push({ key: `alarm:${heard.next.id}:${heard.next.at}`, label: heard.next.label, due: at + LOCAL_AFTER_MS, until: at + LOCAL_MAX_MS });
  }
  return cands.find((c) => now >= c.due && now < c.until && !silenced.includes(c.key)) ?? null;
}

/** What core's state says to remember. A core that cannot read its alarms (`degraded`) knows nothing about them:
 *  what was heard before stays. */
export function hear(s: UIState, now: number, prev: Heard | null = null): Heard {
  const r = s.alarms.ringing;
  return {
    next: s.alarms.degraded ? prev?.next ?? null
      : s.alarms.next ? { id: s.alarms.next.id, label: s.alarms.next.label, at: s.alarms.next.at, created: s.alarms.next.created ?? null } : null,
    ring: r ? { label: r.label, started: r.started_at, snoozedUntil: r.snoozed_until, beep: r.face_beep && !r.snoozed_until, ends: r.ends_at } : null,
    at: now,
  };
}

/** The remembered occurrence (`alarm:<id>:<at>`) that core is ringing now, or null. The face owes no ring for it then,
 *  before or after: core rang it, and its stop is core's (the sceptic, round Q: while core ran on the SD card's old copy,
 *  `degraded` the whole time, the face rang again an alarm core had rung and that had been stopped). The very
 *  occurrence, and the alarm itself: not a test of it, nor another alarm with that id an hour later (security review,
 *  round S: either silenced the face's ring for good). */
export function rungByCore(heard: Heard | null, s: UIState): string | null {
  const r = s.alarms.ringing;
  const n = heard?.next;
  if (!r || r.kind !== 'alarm' || r.test || !n || r.alarm_id !== n.id || !r.occurrence) return null;
  const at = Date.parse(n.at);
  if (!Number.isFinite(at) || Date.parse(r.occurrence) !== at) return null;
  return `alarm:${n.id}:${n.at}`;
}

/** The remembered occurrence whose alarm the person has changed while core runs on the SD card's copy (switched off
 *  or on, skipped, edited, deleted: `changed_away`), or null: the change is theirs, from the phone or the face, and the
 *  face's own ring of it goes with it (the sceptic, round S: the face rang an alarm that had been switched off, and its
 *  toast said "it is off"). The very occurrence, the alarm's id and the time it was due at when the copy was made: an
 *  id alone can be another alarm on the disk, which the face remembers (security review, round T: that one then rang
 *  nowhere). Leave is not looked at: what it quiets, and since when, the face cannot tell (round T: it quieted alarms
 *  core rings through it, and in states where the face is the only ring). */
export function changedWhileAway(heard: Heard | null, s: UIState): string | null {
  const n = heard?.next;
  if (!n || !s.alarms.degraded) return null;
  const at = Date.parse(n.at);
  // The alarm itself, by its id and when it was made, which edits keep and SQLite never gives again: one moved on the
  // disk (another time there) and switched off here is that alarm; two alarms SQLite gave one id, at one time, are two
  // (the sceptic and the security review, round U). Where either side does not say when it was made (an older core),
  // its id and the time it was due at.
  const changed = (s.alarms.changed_away ?? []).some((c) => {
    if (!c || c.id !== n.id) return false;
    if (c.created && n.created) return c.created === n.created;
    return Number.isFinite(at) && !!c.at && Date.parse(c.at) === at;
  });
  return changed ? `alarm:${n.id}:${n.at}` : null;
}

/** What the face holds back once core's state `s` is heard (`heard`, what it remembers now): the remembered occurrence
 *  core is ringing (rungByCore), for good, with the rings stopped on the face (`silenced`); and one the person has
 *  changed while away (changedWhileAway), only while away (`away`): once the disk is back, so is what was changed on it,
 *  and the face rings that alarm again should core not (the sceptic, round T: the face rang nothing, the disk back and
 *  core down). What useBackup does with each state, kept here so that it can be tried (round S: leaving it out of the
 *  hook passed every test). */
export function silencedAfter(heard: Heard, s: UIState, was: Pick<Saved, 'silenced' | 'away'>): Pick<Saved, 'silenced' | 'away'> {
  const add = (list: readonly string[], k: string | null) => (k && !list.includes(k) ? [...list, k].slice(-20) : [...list]);
  const silenced = add(was.silenced, rungByCore(heard, s));
  return { silenced, away: s.alarms.degraded ? add(was.away, changedWhileAway(heard, s)) : [] };
}

export interface Saved { heard: Heard | null; silenced: string[]; away: string[] }

/** What the face keeps in localStorage, read back (the page reloaded): what it heard, and what it holds back, for good and
 *  while away (the sceptic, round U: the second, left out, was neither tested nor, then, kept). */
export function parseSaved(text: string | null): Saved {
  const v = JSON.parse(text || 'null');
  if (!v || typeof v !== 'object') return { heard: null, silenced: [], away: [] };
  const list = (x: unknown) => (Array.isArray(x) ? x.filter((k): k is string => typeof k === 'string').slice(-20) : []);
  return { heard: v.heard ?? null, silenced: list(v.silenced), away: list(v.away) };
}

/** What decides whether it is written again: all of it but when core was last heard, which every state changes (the
 *  writes go to an SD card). */
export function persistKey(v: Saved): string {
  return JSON.stringify([v.heard?.next ?? null, v.heard?.ring ?? null, v.silenced, v.away]);
}

function load(): Saved {
  try { return parseSaved(localStorage.getItem(KEY)); } catch { return { heard: null, silenced: [], away: [] }; /* private mode, or nothing saved */ }
}

function save(v: Saved) {
  try { localStorage.setItem(KEY, JSON.stringify(v)); } catch { /* nothing to do */ }
}

/** The beep pattern in Web Audio: four 120 ms beeps at 2 kHz, 80 ms apart, then 520 ms of quiet; as core's tone. */
export class Beeper {
  private ctx: AudioContext | null = null;
  private master: GainNode | null = null;
  private timer: number | null = null;
  private until = 0;

  get running(): boolean { return this.timer !== null; }

  start() {
    if (this.timer !== null) return;
    try {
      this.ctx ??= new AudioContext();
    } catch {
      return; // no audio in this browser
    }
    const ctx = this.ctx;
    ctx.resume().catch(() => {});
    this.master = ctx.createGain();
    this.master.gain.value = 0.5;
    this.master.connect(ctx.destination);
    this.until = ctx.currentTime + 0.05;
    const schedule = () => {
      while (this.master && this.until < ctx.currentTime + 2) this.until = this.cycle(ctx, this.master, Math.max(this.until, ctx.currentTime + 0.02));
    };
    schedule();
    this.timer = window.setInterval(schedule, 500);
  }

  stop() {
    if (this.timer !== null) clearInterval(this.timer);
    this.timer = null;
    try { this.master?.disconnect(); } catch { /* already gone */ }
    this.master = null;
    this.ctx?.suspend().catch(() => {}); // no idle output stream held open
  }

  private cycle(ctx: AudioContext, out: GainNode, t: number): number {
    for (let i = 0; i < 4; i++) {
      const osc = ctx.createOscillator();
      const env = ctx.createGain();
      osc.frequency.value = 2000;
      env.gain.setValueAtTime(0, t);
      env.gain.linearRampToValueAtTime(1, t + 0.005);
      env.gain.setValueAtTime(1, t + 0.115);
      env.gain.linearRampToValueAtTime(0, t + 0.12);
      osc.connect(env).connect(out);
      osc.start(t);
      osc.stop(t + 0.13);
      t += 0.2;
    }
    return t + 0.52;
  }
}

/** Is core answering, and is its alarm engine ticking? The WebSocket says so while state keeps coming (with
 *  `alarms.engine_alive`); otherwise /api/health decides (with `alarms_alive`), so a face whose own socket is stuck
 *  does not ring over a core that is fine. A core that answers but whose engine has stopped evaluating alarms counts
 *  as down: nothing else would ring then. */
function useCoreUp(connected: boolean, version: number, engineAlive: boolean): boolean {
  const lastState = useRef(Date.now());
  const lastHealth = useRef(Date.now());
  const engine = useRef(engineAlive);
  engine.current = engineAlive;
  const [up, setUp] = useState(true);
  useEffect(() => { lastState.current = Date.now(); }, [version]);
  useEffect(() => {
    let stopped = false;
    const check = async () => {
      const now = Date.now();
      const fresh = connected && now - lastState.current < STALE_MS && engine.current;
      if (fresh) lastHealth.current = now; // so core counts as down only STALE_MS after it was last heard, not at once
      else {
        const ctl = new AbortController();
        const t = window.setTimeout(() => ctl.abort(), 3000);
        try {
          const r = await fetch('/api/health', { cache: 'no-store', signal: ctl.signal });
          if (r.ok) {
            const j = await r.json().catch(() => ({})) as { alarms_alive?: boolean };
            if (j.alarms_alive !== false) lastHealth.current = Date.now();
          }
        } catch { /* no answer */ }
        clearTimeout(t);
      }
      if (!stopped) setUp(fresh || Date.now() - lastHealth.current < STALE_MS);
    };
    const id = window.setInterval(check, 5000);
    check();
    return () => { stopped = true; clearInterval(id); };
  }, [connected]);
  return up;
}

export interface Backup {
  /** A ring the face is running by itself (core is down), or null. */
  local: LocalRing | null;
  /** The beeper is sounding. */
  beeping: boolean;
  snooze: () => void;
  stop: () => void;
}

export function useBackup(s: UIState, connected: boolean): Backup {
  const coreUp = useCoreUp(connected, s.version, s.alarms.engine_alive !== false);
  const saved = useRef<Saved>(load());
  const [local, setLocal] = useState<LocalRing | null>(null);
  const [tick, setTick] = useState(0);
  const beeper = useRef<Beeper | null>(null);

  // remember what core says about alarms, while it says anything (EMPTY_STATE before the first message is not core).
  // When it was last heard is kept fresh in memory; localStorage is written only when the alarms change (an SD card).
  const persisted = useRef('');
  useEffect(() => {
    if (!connected || s.version === 0) return;
    const heard = hear(s, Date.now(), saved.current.heard);
    const held = silencedAfter(heard, s, saved.current);
    saved.current = { ...saved.current, heard, ...held };
    const what = persistKey(saved.current);
    if (what !== persisted.current) {
      persisted.current = what;
      save(saved.current);
    }
  }, [connected, s.version]);

  useEffect(() => {
    const id = window.setInterval(() => setTick((n) => n + 1), 1000);
    return () => clearInterval(id);
  }, []);

  // start a ring of its own when core is down (or up but without its alarms) and one is owed; hand it back when
  // core rings again (on state that came after the face's ring began: the state from before the outage says
  // nothing); give up at the max
  const stateAt = useRef(0);
  useEffect(() => { if (connected && s.version > 0) stateAt.current = Date.now(); }, [connected, s.version]);
  const degraded = coreUp && connected && s.alarms.degraded;
  const stuck = connected && s.version > 0 && s.alarms.engine_alive === false;
  useEffect(() => {
    const now = Date.now();
    if (local) {
      if (connected && stateAt.current > local.since && s.alarms.ringing) setLocal(null);
      else if (now >= local.until) setLocal(null);
      return;
    }
    if (coreUp && !degraded) return;
    const owed = owedRing(saved.current.heard, now, [...saved.current.silenced, ...saved.current.away]);
    if (owed) setLocal({ key: owed.key, label: owed.label, since: now, until: owed.until, snoozedUntil: null, why: degraded ? DEGRADED_WHY : stuck ? STUCK_WHY : DOWN_WHY });
  }, [tick, coreUp, degraded, stuck, connected, s.alarms.ringing, local]);

  const r = s.alarms.ringing;
  const coreBeep = coreUp && !!r && r.face_beep && !r.snoozed_until;
  const localBeep = !!local && !(local.snoozedUntil && Date.now() < local.snoozedUntil);
  const beeping = coreBeep || localBeep;
  useEffect(() => {
    if (beeping) (beeper.current ??= new Beeper()).start();
    else beeper.current?.stop();
  }, [beeping]);
  useEffect(() => () => beeper.current?.stop(), []);

  const snooze = () => setLocal((l) => (l ? { ...l, snoozedUntil: Date.now() + LOCAL_SNOOZE_MS } : l));
  const stop = () => {
    if (local) {
      saved.current = { ...saved.current, silenced: [...saved.current.silenced, local.key].slice(-20) };
      save(saved.current);
    }
    setLocal(null);
  };
  return { local, beeping, snooze, stop };
}
