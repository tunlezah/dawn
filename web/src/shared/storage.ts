import type { UIState } from './types';

// What is said while Dawn's database is not its own as it should be (storage_error): its alarms, presets and stations
// (what is in it) are not saved for good; settings are (config.yaml, in /etc/dawn, as ever: the sceptic, round S, set
// one while Dawn's data disk was away, and it stayed once the disk was back, where every text said nothing changed was
// kept).

/** The notice on every page of the web app: why, how long what is changed lasts (storage_lasts; nothing at all for a
 *  database that can only be read), that settings are saved as ever, and the face. */
export function storageNotice(s: UIState): string {
  const lasts = s.system.storage_lasts;
  const kept = lasts ? `what is changed of them now lasts ${lasts}` : 'nothing changed of them now is kept';
  const face = s.system.panel !== 'none' ? '; the face also rings the next alarm it remembers' : '';
  return `Alarms, presets and stations are not saved for good right now (${s.system.storage_error}): ${kept} (settings are saved as ever)${face}. `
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
