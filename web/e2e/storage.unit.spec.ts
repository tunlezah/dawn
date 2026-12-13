// What the web app says on every page while Dawn's database is not its own as it should be (src/shared/storage.ts).
import { test, expect } from '@playwright/test';
import { storageNotice } from '../src/shared/storage';
import { EMPTY_STATE, type UIState } from '../src/shared/types';

const away = "its data disk, UUID=c0ffee, was not mounted at /var/lib/dawn when dawn-core started: Dawn runs on a copy of the copy on the SD card under it, as old as the day the data moved off the card";
const with_ = (system: Partial<UIState['system']>): UIState => ({ ...EMPTY_STATE, system: { ...EMPTY_STATE.system, panel: 'waveshare-7', ...system } });

test('away: what is changed lasts until the disk is back, and the face rings too where there is one', () => {
  // the sceptic, round Q: the notice said changes were gone at a restart, while they were refused; and spoke of a face
  // on a clock without one
  const s = with_({ storage_error: away, storage_lasts: "until Dawn's data disk is back, or the Pi restarts" });
  expect(storageNotice(s)).toBe(`Changes are not saved for good right now (${away}): alarms, presets and stations changed now last until Dawn's data disk is back, or the Pi restarts; the face also rings the next alarm it remembers. Diagnostics says why, and what to do.`);
  expect(storageNotice({ ...s, system: { ...s.system, panel: 'none' } })).not.toContain('face');
});

test('a database that can only be read keeps nothing; one in memory, until a restart', () => {
  expect(storageNotice(with_({ storage_error: 'the data directory /var/lib/dawn is on storage that is read-only', storage_lasts: null }))).toContain('): nothing changed now is kept;');
  expect(storageNotice(with_({ storage_error: 'OperationalError: unable to open database file', storage_lasts: 'until Dawn restarts' }))).toContain('changed now last until Dawn restarts;');
});
