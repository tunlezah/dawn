// What the web app and the face say while Dawn's database is not its own as it should be (src/shared/storage.ts).
import { readFileSync } from 'node:fs';
import { test, expect } from '@playwright/test';
import { alarmsBanner, leaveHint, savedToast, storageNotice } from '../src/shared/storage';
import { EMPTY_STATE, type UIState } from '../src/shared/types';

const away = "its data disk, UUID=c0ffee, was not mounted at /var/lib/dawn when dawn-core started: Dawn runs on a copy of the copy on the SD card under it, as Dawn last left it there";
const lasts = "until Dawn's data disk is back, or the Pi restarts";
const with_ = (system: Partial<UIState['system']>, degraded = true): UIState =>
  ({ ...EMPTY_STATE, system: { ...EMPTY_STATE.system, panel: 'waveshare-7', ...system }, alarms: { ...EMPTY_STATE.alarms, degraded } });

test('away: what is changed lasts until the disk is back, and the face rings too where there is one', () => {
  // the sceptic, round Q: the notice said changes were gone at a restart, while they were refused; and spoke of a face
  // on a clock without one. Round S: it said changes were not saved, and a setting changed then was kept for good.
  const s = with_({ storage_error: away, storage_lasts: lasts });
  expect(storageNotice(s)).toBe(`Alarms, presets and stations, the volume, the brightness and a leave are not saved for good right now (${away}): `
    + `what is changed of them now lasts ${lasts}; the face also rings the next alarm it remembers. Diagnostics says why, and what to do.`);
  // (the sceptic, round T: those three were said to be settings, "saved as ever", and were gone with the disk back;
  // and on a card gone read-only, settings were not saved at all: nothing is said of them)
  expect(storageNotice(s)).not.toContain('settings');
  expect(storageNotice({ ...s, system: { ...s.system, panel: 'none' } })).not.toContain('face');
});

test('a database that can only be read keeps nothing; one in memory, until a restart', () => {
  expect(storageNotice(with_({ storage_error: 'the data directory /var/lib/dawn is on storage that is read-only', storage_lasts: null })))
    .toContain('): nothing changed of them now is kept;');
  expect(storageNotice(with_({ storage_error: 'OperationalError: unable to open database file', storage_lasts: 'until Dawn restarts' })))
    .toContain('what is changed of them now lasts until Dawn restarts;');
});

test("the face's alarm screen: its banner and the toast once an alarm is saved", () => {
  // the sceptic, round S: either could have been put back as it was, and no test said so
  const s = with_({ storage_error: away, storage_lasts: lasts });
  expect(alarmsBanner(s)).toBe(`Alarms are not saved for good right now (${away}): what is changed here lasts ${lasts}. This list may be out of date; `
    + 'the face also rings what it last knew.');
  expect(alarmsBanner(with_({ storage_error: 'read-only', storage_lasts: null }))).toContain('(read-only): nothing changed here is kept.');
  expect(alarmsBanner({ ...with_({}), alarms: { ...EMPTY_STATE.alarms, degraded: true, degraded_reason: 'row 3: bad time' } }))
    .toBe('Dawn cannot read its alarms right now (row 3: bad time). This list may be out of date; the face also rings what it last knew.');
  expect(savedToast(s, ' · it is off')).toBe(`Kept ${lasts} · it is off`);
  expect(savedToast(with_({ storage_error: 'read-only', storage_lasts: null }), '')).toBe('Not kept: Dawn cannot save it');
  expect(savedToast(with_({}, false), ' · rings Mon 06:30')).toBeNull(); // "Alarm saved"
  // and the face uses them
  const src = readFileSync(new URL('../src/face/alarms/AlarmManager.tsx', import.meta.url), 'utf8');
  expect(src).toContain('<span>{alarmsBanner(s)}</span>');
  expect(src).toContain('const kept = savedToast(s, when);');
});

test("the leave setting says, while Dawn's data disk is away, that the face still rings what it remembers", () => {
  // the sceptic, round U: a leave set while away quieted core, and the face rang the alarm it remembers, unsaid.
  // Round V: "skip it" skipped the first ring after the leave; and with no disk away (no database at all) it was said
  // to be away, and to switch off an alarm core does not have
  const s = with_({ storage_error: away, storage_lasts: lasts, data_away: true });
  expect(leaveHint(s)).toBe("Inclusive. One-off alarms still ring. While Dawn's data disk is away, the face still rings the next alarm it "
    + 'remembers, leave or not: stop it on the face when it rings, or, if it is among the alarms here, switch it off until the leave is over.');
  expect(leaveHint(s)).not.toContain('skip');
  const memory = with_({ storage_error: 'DatabaseError: file is not a database', storage_lasts: 'until Dawn restarts', data_away: false });
  expect(leaveHint(memory)).toBe("Inclusive. One-off alarms still ring. While Dawn's alarms are not known, the face still rings the next "
    + 'alarm it remembers, once, leave or not: stop it on the face when it rings.');
  expect(leaveHint(with_({}, false))).toBe('Inclusive. One-off alarms still ring.');
  expect(leaveHint({ ...s, system: { ...s.system, panel: 'none' } })).toBe('Inclusive. One-off alarms still ring.');
  // core's alarms known (not degraded): the face rings none of its own (the sceptic, round V: this case was not tried)
  expect(leaveHint({ ...s, alarms: { ...s.alarms, degraded: false } })).toBe('Inclusive. One-off alarms still ring.');
  // the alarm engine not running (the sceptic, round W): the face rings its remembered alarm through the leave too
  const stuck = { ...EMPTY_STATE, system: { ...EMPTY_STATE.system, panel: 'waveshare-7' }, alarms: { ...EMPTY_STATE.alarms, engine_alive: false } };
  expect(leaveHint(stuck)).toBe("Inclusive. One-off alarms still ring. While Dawn's alarm engine is not running, the face rings the next alarm it "
    + 'remembers, leave or not: stop it on the face when it rings.');
  expect(leaveHint({ ...stuck, system: { ...stuck.system, panel: 'none' } })).toBe('Inclusive. One-off alarms still ring.');
  // the database read only: nothing is the face's to ring for core, and nothing changed is kept (no storage_lasts)
  expect(leaveHint(with_({ storage_error: 'read-only', storage_lasts: null }))).toBe('Inclusive. One-off alarms still ring.');
});
