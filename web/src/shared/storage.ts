import type { UIState } from './types';

// What is said while Dawn's database is not its own as it should be (storage_error): what is in it is not saved for
// good: its alarms, presets and stations, and the volume, the brightness and a leave, which it keeps too (the sceptic,
// round T: those were said to be settings, "saved as ever", and were gone once the disk was back). Nothing is said of
// the settings in config.yaml: they are saved where /etc/dawn can be written, and not where it cannot (round T).

/** The notice on every page of the web app: why, how long what is changed lasts (storage_lasts; nothing at all for a
 *  database that can only be read), and the face. */
export function storageNotice(s: UIState): string {
  const lasts = s.system.storage_lasts;
  const kept = lasts ? `what is changed of them now lasts ${lasts}` : 'nothing changed of them now is kept';
  const face = s.system.panel !== 'none' ? '; the face also rings the next alarm it remembers' : '';
  return `Alarms, presets and stations, the volume, the brightness and a leave are not saved for good right now (${s.system.storage_error}): ${kept}${face}. `
    + 'Diagnostics says why, and what to do.';
}

/** The banner on the face's alarm screen while its alarms are not to be trusted (degraded): the storage, or only the
 *  alarm rows that cannot be read. */
export function alarmsBanner(s: UIState): string {
  const why = s.system.storage_error
    ? `Alarms are not saved for good right now (${s.system.storage_error}): ${s.system.storage_lasts ? `what is changed here lasts ${s.system.storage_lasts}` : 'nothing changed here is kept'}`
    : `Dawn cannot read its alarms right now${s.alarms.degraded_reason ? ` (${s.alarms.degraded_reason})` : ''}`;
  return `${why}. This list may be out of date; the face also rings what it last knew.`;
}

/** The face's toast once an alarm is saved (`when`: when it rings next, or that it is off): how long it is kept, when
 *  the storage is the cause (alarm rows that cannot be read leave what is saved saved), or null for "Alarm saved". */
export function savedToast(s: UIState, when: string): string | null {
  if (!s.system.storage_error) return null;
  return s.system.storage_lasts ? `Kept ${s.system.storage_lasts}${when}` : `Not kept: Dawn cannot save it${when}`;
}

/** What the leave setting says: and while the face rings the alarm it remembers, that its ring is not quieted by it
 *  (the sceptic, round U: it rang, and nothing said so). Said as it is: with Dawn's data disk away, with no alarms
 *  known at all (the sceptic, round V: "while the data disk is away" was said with no disk away, and "skip it" skipped
 *  the first ring after the leave), or with the alarm engine not running (the sceptic, round W: the face rang through
 *  the leave then too, unsaid; and an alarm made on the disk since is not here to switch off). */
export function leaveHint(s: UIState): string {
  let face = '';
  if (s.system.panel !== 'none') {
    if (s.alarms.degraded && s.system.storage_lasts) {
      face = s.system.data_away
        ? ' While Dawn\'s data disk is away, the face still rings the next alarm it remembers, leave or not: stop it on the face when it rings, or, if it is among the alarms here, switch it off until the leave is over.'
        : ' While Dawn\'s alarms are not known, the face still rings the next alarm it remembers, once, leave or not: stop it on the face when it rings.';
    } else if (s.alarms.engine_alive === false) {
      face = ' While Dawn\'s alarm engine is not running, the face rings the next alarm it remembers, leave or not: stop it on the face when it rings.';
    }
  }
  return `Inclusive. One-off alarms still ring.${face}`;
}
