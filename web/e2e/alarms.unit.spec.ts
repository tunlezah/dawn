// Alarm management on the face, the pure part (src/face/alarms/model.ts): days and repeat modes, time stepping,
// stepped values, validation, what is sent back to core, and how alarms are named on the screen.
import { test, expect } from '@playwright/test';
import {
  bodyOf, daysOf, describeChanges, draftFrom, fmtSeconds, flipHalf, isDirty, newDraft, parseTime, repeatFor, repeatText, shortcutOf, showTime,
  sourceName, stepHour, stepIn, stepMinute, toggleDay, validate, RAMP_STEPS, SNOOZE_STEPS, VOLUME_STEPS,
} from '../src/face/alarms/model';
import { EMPTY_ALARM } from '../src/shared/alarms';

test('days map to core\'s repeat modes, and back', () => {
  expect(repeatFor([])).toEqual({ repeat: 'once', days: [] });
  expect(repeatFor([0, 1, 2, 3, 4])).toEqual({ repeat: 'weekdays', days: [] });
  expect(repeatFor([6, 5])).toEqual({ repeat: 'weekends', days: [] });
  expect(repeatFor([0, 1, 2, 3, 4, 5, 6])).toEqual({ repeat: 'daily', days: [] });
  expect(repeatFor([4, 0, 2, 2])).toEqual({ repeat: 'custom', days: [0, 2, 4] });
  expect(repeatFor([7, -1, 1])).toEqual({ repeat: 'custom', days: [1] });
  expect(daysOf({ repeat: 'weekdays', days: [6] })).toEqual([0, 1, 2, 3, 4]); // days only count for custom
  expect(daysOf({ repeat: 'once', days: [] })).toEqual([]);
  expect(daysOf({ repeat: 'custom', days: [3, 1, 3] })).toEqual([1, 3]);
});

test('tapping days: a weekday alarm without Friday is custom; all seven is every day; none is once', () => {
  let r = { repeat: 'weekdays', days: [] as number[] };
  r = toggleDay(r, 4);
  expect(r).toEqual({ repeat: 'custom', days: [0, 1, 2, 3] });
  r = toggleDay(r, 4);
  expect(r).toEqual({ repeat: 'weekdays', days: [] });
  r = toggleDay(toggleDay(r, 5), 6);
  expect(r).toEqual({ repeat: 'daily', days: [] });
  r = { repeat: 'custom', days: [2] };
  expect(toggleDay(r, 2)).toEqual({ repeat: 'once', days: [] });
  expect(shortcutOf({ repeat: 'custom', days: [0, 1, 2, 3, 4] })).toBe('weekdays');
  expect(shortcutOf({ repeat: 'custom', days: [1, 3] })).toBeNull();
  expect(shortcutOf({ repeat: 'custom', days: [] })).toBeNull(); // stored as custom with no day: never rings
  expect(repeatText({ repeat: 'custom', days: [0, 2, 4] })).toBe('Mon Wed Fri');
  expect(repeatText({ repeat: 'custom', days: [] })).toBe('Never');
  expect(repeatText({ repeat: 'once', days: [] })).toBe('Once');
  expect(repeatText({ repeat: 'daily', days: [] })).toBe('Every day');
});

test('time: hour and minute go round on their own; am/pm keeps the hour; 12- and 24-hour display', () => {
  expect(stepHour('23:15', 1)).toBe('00:15');
  expect(stepHour('00:15', -1)).toBe('23:15');
  expect(stepMinute('06:59', 1)).toBe('06:00'); // a wheel: the hour stays
  expect(stepMinute('06:00', -2)).toBe('06:58');
  expect(stepMinute('06:30', 75)).toBe('06:45');
  expect(flipHalf('06:30', true)).toBe('18:30');
  expect(flipHalf('18:30', false)).toBe('06:30');
  expect(flipHalf('00:05', true)).toBe('12:05');
  expect(showTime('00:05', false)).toMatchObject({ hm: '12:05', ampm: 'am' });
  expect(showTime('12:00', false)).toMatchObject({ hm: '12:00', ampm: 'pm' });
  expect(showTime('18:30', false)).toMatchObject({ hh: '6', mm: '30', ampm: 'pm' });
  expect(showTime('06:30', true)).toMatchObject({ hm: '06:30', ampm: null });
  expect(parseTime('24:00')).toBeNull();
  expect(parseTime('6:7')).toBeNull();
  expect(parseTime('6:07')).toEqual({ h: 6, m: 7 });
});

test('stepped values: along the list, clamped, and a value from elsewhere moves to its neighbour', () => {
  expect(stepIn(SNOOZE_STEPS, 9, 1)).toBe(10);
  expect(stepIn(SNOOZE_STEPS, 9, -1)).toBe(8);
  expect(stepIn(SNOOZE_STEPS, 60, 1)).toBe(60);
  expect(stepIn(SNOOZE_STEPS, 1, -3)).toBe(1);
  expect(stepIn(RAMP_STEPS, 50, 1)).toBe(60); // 50 s set on the web page: not on the list
  expect(stepIn(RAMP_STEPS, 50, -1)).toBe(45);
  expect(stepIn(VOLUME_STEPS, 70, 2)).toBe(80);
  expect(stepIn(VOLUME_STEPS, 5, -1)).toBe(1);
  expect(stepIn(VOLUME_STEPS, 70, 0)).toBe(70);
  expect(fmtSeconds(0)).toBe('Off');
  expect(fmtSeconds(45)).toBe('45 s');
  expect(fmtSeconds(120)).toBe('2 min');
  expect(fmtSeconds(90)).toBe('1½ min');
});

test('validation catches what core would refuse, in words for the screen', () => {
  expect(validate(newDraft())).toEqual([]);
  expect(validate({ ...newDraft(), time: '25:00' })).toContain('Set a time');
  expect(validate({ ...newDraft(), repeat: 'custom', days: [] })).toContain('Pick at least one day, or Once');
  expect(validate({ ...newDraft(), source: '' })).toContain('Pick a sound');
  expect(validate({ ...newDraft(), source: 'last-played' })).toEqual([]);
  expect(validate({ ...newDraft(), volume: 0 })).toContain('Volume must be 1 to 100');
  expect(validate({ ...newDraft(), snooze_minutes: 61 })).toContain('Snooze must be 1 to 60 minutes');
  expect(validate({ ...newDraft(), fallback_after_s: 2 })).toContain('Chime fallback must be 3 to 120 seconds');
  expect(validate({ ...newDraft(), label: 'x'.repeat(41) })).toHaveLength(1);
});

test('an edit sends back every setting it read (even ones it does not know), never the read-only fields', () => {
  const fromCore = { ...EMPTY_ALARM, id: 7, version: 'abc', next_at: '2026-12-01T06:30:00+11:00', problem: null, last_fired_occurrence: 'x',
    label: 'Work', holiday_region: 'VIC', some_future_field: 3 };
  const d = draftFrom(fromCore);
  const body = bodyOf({ ...d, time: '07:00' });
  expect(body).not.toHaveProperty('id');
  expect(body).not.toHaveProperty('version');
  expect(body).not.toHaveProperty('next_at');
  expect(body).not.toHaveProperty('last_fired_occurrence');
  expect(body).toMatchObject({ time: '07:00', label: 'Work', holiday_region: 'VIC', some_future_field: 3 });
  expect(bodyOf({ ...d, label: '   ' }).label).toBe('Alarm');
  expect(isDirty(d, draftFrom(fromCore))).toBe(false);
  expect(isDirty({ ...d, volume: 71 }, d)).toBe(true);
});

test('what someone else changed is said in words', () => {
  const before = draftFrom({ ...EMPTY_ALARM, time: '06:30', label: 'Work' });
  expect(describeChanges(before, { ...before, enabled: false })).toEqual(['switched off']);
  expect(describeChanges(before, { ...before, time: '19:00' }, false)).toEqual(['time now 7:00 pm']);
  expect(describeChanges(before, { ...before, repeat: 'daily', volume: 20 })).toEqual(['days now Every day', 'sound']);
  expect(describeChanges(before, { ...before, fallback_after_s: 30 })).toEqual(['other settings']);
  expect(describeChanges(before, before)).toEqual([]);
});

test('sources are named as a person would', () => {
  const ctx = {
    services: [{ sid: '1002', label: 'triple j', short_label: '', ensemble: '', ensemble_id: '', channel: '9C', bitrate: null, codec: null, pty: null, logo_url: '', signal: null, has_slide: false }],
    presets: [{ id: 1, label: 'Morning stream', source: 'url:https://example.org/live.mp3', logo_url: null, position: 0 }],
  };
  expect(sourceName('dab:1002', ctx)).toBe('triple j');
  expect(sourceName('dab:abcd', ctx)).toBe('DAB ABCD');
  expect(sourceName('chime:gentle_bell', ctx)).toBe('Gentle bell');
  expect(sourceName('url:https://example.org/live.mp3', ctx)).toBe('Morning stream');
  expect(sourceName('url:https://radio.example.com/a/b', ctx)).toBe('radio.example.com');
  expect(sourceName('playlist:Morning', ctx)).toBe('Morning (playlist)');
  expect(sourceName('last-played', ctx)).toBe('Last played');
});
