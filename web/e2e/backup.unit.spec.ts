// The face's backup alarm logic, without a browser (src/face/backup.ts).
import { readFileSync } from 'node:fs';
import { test, expect } from '@playwright/test';
import { LOCAL_AFTER_MS, LOCAL_MAX_MS, changedWhileAway, hear, owedRing, rungByCore, silencedAfter, type Heard } from '../src/face/backup';
import { EMPTY_STATE } from '../src/shared/types';

const T = Date.parse('2026-10-07T06:30:00+11:00');
const next = { id: 1, label: 'Work', at: '2026-10-07T06:30:00+11:00' };

test('an alarm passing while core is down is owed 45 s later, until an hour after its time', () => {
  const heard: Heard = { next, ring: null, at: T - 3_600_000 };
  expect(LOCAL_MAX_MS).toBe(60 * 60_000);
  expect(owedRing(heard, T + LOCAL_AFTER_MS - 1, [])).toBeNull(); // core may still be coming back
  expect(owedRing(heard, T + LOCAL_AFTER_MS, [])?.key).toBe(`alarm:1:${next.at}`);
  expect(owedRing(heard, T + LOCAL_AFTER_MS, [])?.until).toBe(T + LOCAL_MAX_MS);
  expect(owedRing(heard, T + LOCAL_MAX_MS - 1, [])).not.toBeNull();
  expect(owedRing(heard, T + LOCAL_MAX_MS, [])).toBeNull(); // an hour after the alarm: it would have stopped
  expect(owedRing(heard, T + LOCAL_AFTER_MS, [`alarm:1:${next.at}`])).toBeNull(); // stopped on the face already
  expect(owedRing(null, T, [])).toBeNull();
});

test('a ring core was running when it went away is owed again 45 s later', () => {
  const heard: Heard = { next: null, ring: { label: 'Work', started: next.at, snoozedUntil: null }, at: T + 60_000 };
  expect(owedRing(heard, T + 60_000 + LOCAL_AFTER_MS - 1, [])).toBeNull();
  expect(owedRing(heard, T + 60_000 + LOCAL_AFTER_MS, [])?.label).toBe('Work');
});

test('a ring the face was already beeping along with carries on at once', () => {
  const heard: Heard = { next: null, ring: { label: 'Work', started: next.at, snoozedUntil: null, beep: true }, at: T + 60_000 };
  expect(owedRing(heard, T + 60_000, [])?.label).toBe('Work'); // no silent gap while core is down
});

test('a snoozed ring is owed 45 s after its snooze would have ended', () => {
  const until = '2026-10-07T06:39:00+11:00';
  const heard: Heard = { next: null, ring: { label: 'Work', started: next.at, snoozedUntil: until }, at: T + 60_000 };
  expect(owedRing(heard, Date.parse(until) + LOCAL_AFTER_MS - 1, [])).toBeNull();
  expect(owedRing(heard, Date.parse(until) + LOCAL_AFTER_MS, [])).not.toBeNull();
});

test('a core that cannot read its alarms does not overwrite what the face heard before', () => {
  const prev: Heard = { next, ring: null, at: T - 3_600_000 };
  const fine = { ...EMPTY_STATE, alarms: { ...EMPTY_STATE.alarms, next: { ...next, in_seconds: 60, light_wake_at: null } } };
  expect(hear(fine, T, null).next?.id).toBe(1);
  const lost = { ...EMPTY_STATE, alarms: { ...EMPTY_STATE.alarms, next: null, degraded: true, degraded_reason: 'unable to open database file' } };
  expect(hear(lost, T, prev).next).toEqual(next); // kept: core knows nothing, the face still does
  expect(hear(lost, T, null).next).toBeNull();
  const empty = { ...EMPTY_STATE, alarms: { ...EMPTY_STATE.alarms, next: null } };
  expect(hear(empty, T, prev).next).toBeNull(); // core is fine and really has no alarm
});

test('a ring stops at the end core gave it, snoozed or not', () => {
  const ends = '2026-10-07T07:30:00+11:00';
  const until = '2026-10-07T07:25:00+11:00'; // snoozed at 07:16 for 9 minutes; the hour ends at 07:30
  const heard: Heard = { next: null, ring: { label: 'Work', started: next.at, snoozedUntil: until, ends }, at: T + 46 * 60_000 };
  expect(owedRing(heard, Date.parse(until) + LOCAL_AFTER_MS, [])?.until).toBe(Date.parse(ends));
  expect(owedRing(heard, Date.parse(ends), [])).toBeNull();
  const late: Heard = { ...heard, ring: { ...heard.ring!, snoozedUntil: '2026-10-07T07:34:00+11:00' } };
  expect(owedRing(late, Date.parse('2026-10-07T07:34:00+11:00') + LOCAL_AFTER_MS, [])).toBeNull(); // the snooze outlasts the hour
  const old: Heard = { next: null, ring: { label: 'Work', started: next.at, snoozedUntil: null }, at: T + 60_000 }; // from an older core
  expect(owedRing(old, T + LOCAL_MAX_MS, [])).toBeNull();
});

test('an occurrence core rang is not rung again by the face, while core is degraded too', () => {
  // the sceptic, round Q: core on the SD card's old copy (degraded all the while) rang alarm 1 at 06:30 and it was
  // stopped at 06:30:20; at 06:30:45 the face, which had heard of the same occurrence, rang it again
  const heard: Heard = { next, ring: null, at: T - 3_600_000 };
  const ringing = { kind: 'alarm' as const, alarm_id: 1, label: 'Work', started_at: '2026-10-07T06:30:02+11:00', snoozed_until: null, snooze_count: 0,
    source: 'chime:gentle_bell', fallback: false, tier: 'source' as const, fallback_reason: null, audible: true, face_beep: false, volume_target: 70,
    ends_at: null, occurrence: '2026-10-07T06:30:00+11:00', test: false };
  const s = { ...EMPTY_STATE, alarms: { ...EMPTY_STATE.alarms, degraded: true, ringing } };
  const key = rungByCore(heard, s);
  expect(key).toBe(`alarm:1:${next.at}`);
  expect(owedRing(heard, T + LOCAL_AFTER_MS, [key!])).toBeNull();
  // the same instant written another way is the same occurrence
  expect(rungByCore(heard, { ...s, alarms: { ...s.alarms, ringing: { ...ringing, occurrence: '2026-10-06T19:30:00+00:00' } } })).toBe(key);
  // another alarm, another time, or no ring: nothing
  expect(rungByCore(heard, { ...s, alarms: { ...s.alarms, ringing: { ...ringing, alarm_id: 2 } } })).toBeNull();
  expect(rungByCore(heard, { ...s, alarms: { ...s.alarms, ringing: { ...ringing, occurrence: '2026-10-06T06:30:00+11:00' } } })).toBeNull();
  expect(rungByCore(heard, { ...s, alarms: { ...s.alarms, ringing: null } })).toBeNull();
  expect(rungByCore(heard, { ...s, alarms: { ...s.alarms, ringing: { ...ringing, kind: 'nap' as const } } })).toBeNull();
  // security review, round S: a test of that alarm (in the minute before it, or while the face rings it), and the old
  // copy's own alarm with that id ringing within the hour, silenced the face's ring for good
  expect(rungByCore(heard, { ...s, alarms: { ...s.alarms, ringing: { ...ringing, test: true, occurrence: null, label: 'Work (test)' } } })).toBeNull();
  // (a test is no ring of the alarm, whatever occurrence it might carry)
  expect(rungByCore(heard, { ...s, alarms: { ...s.alarms, ringing: { ...ringing, test: true } } })).toBeNull();
  expect(rungByCore(heard, { ...s, alarms: { ...s.alarms, ringing: { ...ringing, label: 'Gym', occurrence: '2026-10-07T07:00:00+11:00',
    started_at: '2026-10-07T07:00:01+11:00' } } })).toBeNull();
  // a core from before it said which occurrence rings: not taken for this one
  expect(rungByCore(heard, { ...s, alarms: { ...s.alarms, ringing: { ...ringing, occurrence: undefined } } })).toBeNull();
});

test('while away, a remembered alarm the person changed or put on leave is not rung by the face', () => {
  // the sceptic, round S: the face remembered Work 06:30 from the disk; with the disk away, the person switched Work
  // off (skipped, deleted, moved it) on the phone; the face rang it all the same, and its toast had said "it is off"
  const heard: Heard = { next, ring: null, at: T - 3_600_000 };
  const away = { ...EMPTY_STATE, alarms: { ...EMPTY_STATE.alarms, degraded: true, changed_away: [1] } };
  const key = `alarm:1:${next.at}`;
  expect(changedWhileAway(heard, away)).toBe(key);
  expect(changedWhileAway(heard, { ...away, alarms: { ...away.alarms, changed_away: [2] } })).toBeNull(); // another alarm
  expect(changedWhileAway(heard, { ...away, alarms: { ...away.alarms, degraded: false } })).toBeNull(); // core knows its alarms
  expect(changedWhileAway(heard, { ...away, alarms: { ...away.alarms, changed_away: undefined } })).toBeNull(); // an older core
  // leave keeps repeating alarms quiet up to and including its day
  const leave = (until: string) => ({ ...away, alarms: { ...away.alarms, changed_away: [], on_leave_until: until } });
  expect(changedWhileAway(heard, leave('2026-10-07'))).toBe(key);
  expect(changedWhileAway(heard, leave('2026-10-06'))).toBeNull();
  expect(changedWhileAway(null, away)).toBeNull();
});

test('what useBackup silences with each state core sends: the ring core rings, and what the person changed while away', () => {
  // the sceptic, round S: the hook's use of rungByCore could be taken out and every test still passed
  const heard: Heard = { next, ring: null, at: T - 3_600_000 };
  const key = `alarm:1:${next.at}`;
  const ringing = { kind: 'alarm' as const, alarm_id: 1, label: 'Work', started_at: '2026-10-07T06:30:02+11:00', snoozed_until: null, snooze_count: 0,
    source: 'chime:gentle_bell', fallback: false, tier: 'source' as const, fallback_reason: null, audible: true, face_beep: false, volume_target: 70,
    ends_at: null, occurrence: next.at, test: false };
  const rung = { ...EMPTY_STATE, alarms: { ...EMPTY_STATE.alarms, degraded: true, ringing } };
  expect(silencedAfter(heard, rung, [])).toEqual([key]);
  expect(silencedAfter(heard, rung, [key])).toEqual([key]); // once
  const changed = { ...EMPTY_STATE, alarms: { ...EMPTY_STATE.alarms, degraded: true, changed_away: [1] } };
  expect(silencedAfter(heard, changed, ['ring:x'])).toEqual(['ring:x', key]);
  expect(silencedAfter(heard, { ...changed, alarms: { ...changed.alarms, ringing } }, [])).toEqual([key]); // both: once
  expect(silencedAfter(heard, { ...EMPTY_STATE, alarms: { ...EMPTY_STATE.alarms, degraded: true } }, [])).toEqual([]);
  // the hook itself: it takes the list from silencedAfter, and nothing else
  const src = readFileSync(new URL('../src/face/backup.ts', import.meta.url), 'utf8');
  const hook = src.slice(src.indexOf('export function useBackup('));
  expect(hook).toContain('const silenced = silencedAfter(heard, s, saved.current.silenced);');
  expect(hook).toContain('saved.current = { ...saved.current, heard, silenced };');
});
