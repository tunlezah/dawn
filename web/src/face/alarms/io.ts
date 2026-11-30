// Alarm management's calls to core: the same endpoints the control UI uses (/api/alarms...), with If-Match so a
// change made meanwhile elsewhere is never overwritten unseen. Every outcome is a value, so the screens can say what
// happened: saved (core has written it to its database), changed elsewhere, deleted elsewhere, refused, or no answer.
import { api, ApiError, ifMatch } from '../../shared/api';
import { bodyOf, type Draft } from './model';

/** An alarm as GET /api/alarms/{id} returns it. */
export type AlarmOut = Draft & { id: number; version: string; next_at: string | null; problem: string | null };

export type Outcome =
  | { ok: true; alarm: AlarmOut | null }
  | { ok: false; kind: 'conflict'; current: AlarmOut | null } // 412: someone else changed it since it was read
  | { ok: false; kind: 'gone' } // 404: deleted elsewhere
  | { ok: false; kind: 'invalid'; message: string } // 422: core refused the values
  | { ok: false; kind: 'error'; message: string }; // no answer, or something went wrong in core

function failure(e: unknown): Outcome {
  if (e instanceof ApiError) {
    if (e.status === 412) return { ok: false, kind: 'conflict', current: ((e.detail as { alarm?: AlarmOut } | undefined)?.alarm) ?? null };
    if (e.status === 404) return { ok: false, kind: 'gone' };
    if (e.status === 422) {
      const d = e.detail as { msg?: string; loc?: string[] }[] | string | undefined;
      const msg = Array.isArray(d) && d[0] ? `${(d[0].loc ?? []).slice(-1)[0] ?? 'value'}: ${d[0].msg}` : typeof d === 'string' ? d : e.message;
      return { ok: false, kind: 'invalid', message: msg };
    }
    if (e.status === 401) return { ok: false, kind: 'error', message: 'Dawn asked for its PIN' };
    return { ok: false, kind: 'error', message: e.message };
  }
  return { ok: false, kind: 'error', message: 'Dawn is not answering' };
}

export async function loadAlarm(id: number): Promise<AlarmOut> {
  return api.get<AlarmOut>(`/api/alarms/${id}`);
}

/** Create (no id) or replace (id, with the version the draft was read at). */
export async function saveAlarm(draft: Draft, id: number | null, version: string | null): Promise<Outcome> {
  try {
    const alarm = id === null
      ? await api.post<AlarmOut>('/api/alarms', bodyOf(draft))
      : await api.put<AlarmOut>(`/api/alarms/${id}`, bodyOf(draft), ifMatch(version));
    return { ok: true, alarm };
  } catch (e) {
    return failure(e);
  }
}

export async function deleteAlarm(id: number, version: string | null): Promise<Outcome> {
  try {
    await api.del(`/api/alarms/${id}`, ifMatch(version));
    return { ok: true, alarm: null };
  } catch (e) {
    return failure(e);
  }
}

/** On or off: only that one setting changes, so nothing else of the alarm can be overwritten. */
export async function setEnabled(id: number, enabled: boolean): Promise<Outcome> {
  try {
    await api.post(`/api/alarms/${id}/enabled`, { enabled });
    return { ok: true, alarm: null };
  } catch (e) {
    return failure(e);
  }
}

export async function testRing(draft: Draft): Promise<Outcome> {
  try {
    await api.post('/api/alarms/test', { source: draft.source, label: `${String(draft.label || 'Alarm')} (test)`, volume: draft.volume, ramp_seconds: 0 });
    return { ok: true, alarm: null };
  } catch (e) {
    return failure(e);
  }
}
