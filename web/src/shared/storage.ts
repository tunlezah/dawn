import type { UIState } from './types';

/** What the notice on every page says while Dawn's database is not its own as it should be (storage_error): why, how
 *  long what is changed lasts (storage_lasts; nothing at all for a database that can only be read), and the face. */
export function storageNotice(s: UIState): string {
  const lasts = s.system.storage_lasts;
  const kept = lasts ? `alarms, presets and stations changed now last ${lasts}` : 'nothing changed now is kept';
  const face = s.system.panel !== 'none' ? '; the face also rings the next alarm it remembers' : '';
  return `Changes are not saved for good right now (${s.system.storage_error}): ${kept}${face}. Diagnostics says why, and what to do.`;
}
