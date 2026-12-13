// Alarm management on the face: every alarm, on or off, and the next one; add, edit, switch on and off, delete; all by
// touch, or by the encoder (nav.ts). It is a screen over the face, opened from the menu's Alarms tile: the face's own
// mode underneath (standby, playing...) does not change, so Back leaves the clock as it was.
//
// Core stays the one authority. The list is core's own published state (`alarms.items`, `alarms.next`), so a change
// made on the web page shows here as it happens and nothing is kept here that could drift. An edit starts from the
// alarm as core has it (GET) and is saved with If-Match on the version it was read at: a change made meanwhile
// elsewhere is shown and asked about, never overwritten unseen. "Saved" is only said once core has answered that it
// wrote the alarm to its database.
import { useEffect, useRef, useState as useReactState } from 'react';
import type { ReactNode, RefObject } from 'react';
import { store, useDawn } from '../../shared/store';
import { api } from '../../shared/api';
import { fmtDayTime, fmtIn } from '../../shared/time';
import { STATES } from '../../shared/alarms';
import type { AlarmSummary, UIState } from '../../shared/types';
import { IconAlarm, IconBack, IconBell, IconCheck, IconChevronRight, IconClose, IconPlay, IconPlus, IconRadio, IconSliders, IconTag, IconTrash } from '../components/icons';
import { Bar, Cycle, DayPicker, Dialog, Keyboard, LABEL_IDEAS, SettingRow, Shortcuts, Stepper, TimePicker, Toggle } from './controls';
import { useNavigator, type Navigator } from './nav';
import {
  DAY_LETTER, DEFAULT_CHIMES, FALLBACK_STEPS, LABEL_MAX, LIGHT_STEPS, MAX_RING_STEPS, RAMP_STEPS, SNOOZE_STEPS, VOLUME_STEPS,
  daysOf, describeChanges, draftFrom, fmtSeconds, isDirty, newDraft, repeatText, showTime, sourceKind, sourceKindLabel, sourceName, validate,
  type Chime, type Draft, type Playlist, type SourceKind,
} from './model';
import { deleteAlarm, loadAlarm, saveAlarm, setEnabled, testRing, type AlarmOut, type Outcome } from './io';

type Level = 'ok' | 'warn' | 'err';
type Toast = (text: string, level?: Level) => void;
const ACTIVITY_MS = 5000;

/** A screen's Back (the knob's hold, Escape): set by whichever screen or dialog is on top. */
function useBack(ref: RefObject<() => void>, fn: () => void) {
  useEffect(() => { ref.current = fn; });
}

/** When the screen on top changes, the knob's highlight moves to its first control (only if the knob is in use). */
function useRefocus(nav: Navigator, key: unknown) {
  useEffect(() => { nav.refocus(); }, [nav, key]);
}

/** "6:30 am" / "06:30" */
function timeText(time: string, h24: boolean): string {
  const t = showTime(time, h24);
  return t.ampm ? `${t.hm} ${t.ampm}` : t.hm;
}

function omit(p: Record<number, boolean>, id: number): Record<number, boolean> {
  const out = { ...p };
  delete out[id];
  return out;
}

function failText(r: Outcome, what: string): string {
  if (r.ok) return '';
  if (r.kind === 'invalid') return `Dawn refused the ${what}: ${r.message}`;
  if (r.kind === 'error') return `Not ${what === 'alarm' ? 'saved' : 'done'}: ${r.message}`;
  if (r.kind === 'gone') return 'That alarm was deleted on another device';
  return 'That alarm was changed on another device';
}

export function AlarmManager({ hidden, onClose }: { hidden: boolean; onClose: () => void }) {
  const { state: s, connected } = useDawn();
  const root = useRef<HTMLDivElement>(null);
  const back = useRef<() => void>(onClose);
  const nav = useNavigator(root, () => back.current(), !hidden);
  const [editing, setEditing] = useReactState<{ id: number | null; key: number } | null>(null);
  const [toast, setToast] = useReactState<{ text: string; level: Level; key: number } | null>(null);
  const lastPing = useRef(0);

  const say: Toast = (text, level = 'ok') => setToast({ text, level, key: Date.now() });
  useEffect(() => {
    if (!toast) return;
    const t = window.setTimeout(() => setToast(null), toast.level === 'ok' ? 2600 : 5000);
    return () => clearTimeout(t);
  }, [toast]);

  // a finger on alarm management: touch mode (no knob highlight), and core keeps it open
  const onDownCapture = () => {
    nav.clear();
    const now = Date.now();
    if (now - lastPing.current > ACTIVITY_MS) { lastPing.current = now; api.post('/api/face/alarms/activity').catch(() => {}); }
  };

  return (
    <div ref={root} className="f-alarms fade-in" hidden={hidden} data-testid="alarm-manager" onPointerDownCapture={onDownCapture} onPointerDown={(e) => e.stopPropagation()}>
      {editing
        ? <Editor key={editing.key} id={editing.id} s={s} connected={connected} nav={nav} back={back} toast={say} done={() => setEditing(null)} />
        : <Overview s={s} connected={connected} nav={nav} back={back} toast={say} onClose={onClose} edit={(id) => setEditing({ id, key: Date.now() })} />}
      {toast && <div key={toast.key} className={`am-toast ${toast.level}`} role="status" data-testid="am-toast">{toast.text}</div>}
    </div>
  );
}

// ---- the list --------------------------------------------------------------------------------------------------------------
interface ScreenProps { s: UIState; connected: boolean; nav: Navigator; back: RefObject<() => void>; toast: Toast }

function Banners({ s, connected }: { s: UIState; connected: boolean }) {
  if (!connected) {
    return (
      <div className="am-banner err" role="alert" data-testid="am-offline">
        <span>Not connected to Dawn. Alarms cannot be changed until it answers; they still ring.</span>
        <button type="button" className="am-btn small" data-nav="" onClick={() => store.reconnect()}>Retry</button>
      </div>
    );
  }
  if (s.alarms.degraded) {
    return (
      <div className="am-banner warn" role="alert">
        {/* the storage itself (its database unreadable, or Dawn's data disk away and the SD card's old copy read): nothing changed is
            kept; or only the alarm rows cannot be read */}
        <span>{s.system.storage_error
          ? `Changes are not saved for good right now (${s.system.storage_error}): ${s.system.storage_lasts ? `what is changed here lasts ${s.system.storage_lasts}` : 'nothing changed here is kept'}`
          : `Dawn cannot read its alarms right now${s.alarms.degraded_reason ? ` (${s.alarms.degraded_reason})` : ''}`}. This list may be out of date; the face also rings what it last knew.</span>
      </div>
    );
  }
  return null;
}

function nextText(s: UIState): string {
  const n = s.alarms.next;
  if (!n) return s.alarms.items.some((a) => a.enabled) ? 'No alarm due' : 'No alarm set';
  return `Next ${fmtDayTime(n.at, s.tz, s.settings.clock_24h)} · in ${fmtIn(Math.max(0, (new Date(n.at).getTime() - Date.now()) / 1000))}`;
}

function DayLetters({ a }: { a: { repeat: string; days: number[] } }) {
  const on = daysOf(a);
  if (a.repeat === 'once') return <span className="am-once">Once</span>;
  if (on.length === 0) return <span className="am-once">Never</span>;
  return (
    <span className="am-letters" aria-label={repeatText(a)}>
      {DAY_LETTER.map((l, i) => <span key={i} className={on.includes(i) ? 'on' : ''}>{l}</span>)}
    </span>
  );
}

function Overview({ s, connected, nav, back, toast, onClose, edit }: ScreenProps & { onClose: () => void; edit: (id: number | null) => void }) {
  const items = s.alarms.items;
  const next = s.alarms.next;
  const h24 = s.settings.clock_24h;
  const [pending, setPending] = useReactState<Record<number, boolean>>({});
  const busy = useRef(new Set<number>());
  const [confirm, setConfirm] = useReactState<AlarmSummary | null>(null);
  const deleting = useRef(false);
  const ctx = { services: s.dab.services, presets: s.presets };
  useBack(back, () => (confirm ? setConfirm(null) : onClose()));
  useRefocus(nav, `list:${confirm?.id ?? ''}:${items.length === 0}`);

  // a switch shows where it is going until core's state says it got there
  useEffect(() => {
    setPending((p) => {
      const left = Object.fromEntries(Object.entries(p).filter(([id, v]) => items.find((a) => a.id === Number(id))?.enabled !== v));
      return Object.keys(left).length === Object.keys(p).length ? p : left;
    });
  }, [items]);

  const toggle = async (a: AlarmSummary, on: boolean) => {
    if (busy.current.has(a.id)) return; // a second tap while the first is on its way
    busy.current.add(a.id);
    setPending((p) => ({ ...p, [a.id]: on }));
    const r = await setEnabled(a.id, on);
    busy.current.delete(a.id);
    if (!r.ok) {
      setPending((p) => omit(p, a.id));
      toast(failText(r, 'change'), 'err');
      return;
    }
    toast(`${timeText(a.time, h24)} alarm ${on ? 'on' : 'off'}`);
    window.setTimeout(() => setPending((p) => omit(p, a.id)), 3000);
  };

  const remove = async (a: AlarmSummary) => {
    if (deleting.current) return;
    deleting.current = true;
    const r = await deleteAlarm(a.id, a.version || null);
    deleting.current = false;
    setConfirm(null);
    if (r.ok) toast('Alarm deleted');
    else if (r.kind === 'gone') toast('It had already been deleted', 'warn');
    else if (r.kind === 'conflict') toast('Not deleted: it was just changed on another device. Check it first.', 'warn');
    else toast(failText(r, 'delete'), 'err');
  };

  return (
    <>
      <div className="am-screen" data-testid="am-overview">
        <Bar
          left={<button type="button" className="am-btn" data-nav={99} aria-label="Back to the clock" onClick={onClose}><IconBack />Back</button>}
          title="Alarms"
          sub={<span data-testid="am-next">{nextText(s)}</span>}
          right={items.length > 0 && <button type="button" className="am-btn primary" data-nav={5} disabled={!connected} onClick={() => edit(null)}><IconPlus />Add</button>}
        />
        <Banners s={s} connected={connected} />
        {items.length === 0 ? (
          <div className="am-empty" data-testid="am-empty">
            <IconAlarm className="f-icon am-empty-icon" />
            <div className="am-empty-title">No alarms yet</div>
            <div className="am-empty-sub">Set one here; it rings even without a network.</div>
            <button type="button" className="am-btn primary big" data-nav={5} data-nav-default="" disabled={!connected} onClick={() => edit(null)}><IconPlus />Add alarm</button>
          </div>
        ) : (
          <div className="am-list" role="list">
            {items.map((a, i) => {
              const t = showTime(a.time, h24);
              const isNext = !!next && next.id === a.id && a.enabled;
              const on = pending[a.id] ?? a.enabled;
              return (
                <div key={a.id} role="listitem" className={`am-row ${on ? '' : 'off'} ${isNext ? 'next' : ''} ${a.problem ? 'bad' : ''}`} data-testid="am-row" data-alarm-id={a.id}>
                  <button type="button" className="am-row-main" data-nav={10} {...(i === 0 ? { 'data-nav-default': '' } : {})} disabled={!connected}
                    aria-label={`Edit ${a.label} at ${t.hm}${t.ampm ? ` ${t.ampm}` : ''}`} onClick={() => edit(a.id)}>
                    <span className="am-row-time tnum">{t.hm}{t.ampm && <span className="f-ampm">{t.ampm}</span>}</span>
                    <span className="am-row-info">
                      <span className="am-row-l1">
                        <span className="am-row-label">{a.label}</span>
                        {isNext && next && <span className="am-badge next" data-testid="am-next-badge">Next · {fmtDayTime(next.at, s.tz, h24)}</span>}
                        {!on && <span className="am-badge">Off</span>}
                        {a.skip_next && on && <span className="am-badge warn">Skips next</span>}
                      </span>
                      <span className="am-row-l2">
                        <DayLetters a={a} />
                        <span className="am-row-src">{sourceKindLabel(a.source) && <b>{sourceKindLabel(a.source)}</b>}{sourceName(a.source, ctx)} · {a.volume}%</span>
                      </span>
                      {a.problem && <span className="am-row-err">Will not ring: {a.problem}. Open it and save to fix.</span>}
                    </span>
                  </button>
                  <button type="button" className="am-icon-btn" data-nav={10} aria-label={`Delete ${a.label} at ${t.hm}`} disabled={!connected} onClick={() => setConfirm(a)}><IconTrash /></button>
                  <Toggle on={on} pending={a.id in pending} label={`${a.label} at ${t.hm} on`} disabled={!connected} onChange={(v) => toggle(a, v)} />
                </div>
              );
            })}
          </div>
        )}
      </div>
      {confirm && (
        <Dialog title={`Delete the ${timeText(confirm.time, h24)} alarm?`} testid="am-confirm-delete"
          actions={<>
            <button type="button" className="am-btn" data-nav="" data-nav-default="" onClick={() => setConfirm(null)}>Cancel</button>
            <button type="button" className="am-btn danger" data-nav="" onClick={() => remove(confirm)}><IconTrash />Delete</button>
          </>}>
          {confirm.label} · {repeatText(confirm)} · {sourceName(confirm.source, ctx)}. This cannot be undone.
        </Dialog>
      )}
    </>
  );
}

// ---- the editor -------------------------------------------------------------------------------------------------------------
type Page = 'main' | 'sound' | 'label' | 'more';
type DialogKind = null | 'discard' | 'delete' | 'gone' | { conflict: AlarmOut | null };

function Editor({ id, s, connected, nav, back, toast, done }: ScreenProps & { id: number | null; done: () => void }) {
  const h24 = s.settings.clock_24h;
  const [load, setLoad] = useReactState<'loading' | 'ready' | 'error'>(id === null ? 'ready' : 'loading');
  const [draft, setDraft] = useReactState<Draft>(newDraft);
  const [base, setBase] = useReactState<Draft>(newDraft);
  const [version, setVersion] = useReactState<string | null>(null);
  const [page, setPage] = useReactState<Page>('main');
  const [dialog, setDialog] = useReactState<DialogKind>(null);
  const [saving, setSaving] = useReactState(false);
  const inFlight = useRef(false);
  const [problems, setProblems] = useReactState<string[]>([]);

  const adopt = (a: AlarmOut) => {
    const d = draftFrom(a);
    setDraft(d); setBase(d); setVersion(a.version || null); setLoad('ready');
  };
  const reload = () => {
    if (id === null) return;
    setLoad('loading');
    loadAlarm(id).then(adopt).catch(() => setLoad('error'));
  };
  useEffect(reload, [id]);

  const set = <K extends keyof Draft>(k: K, v: Draft[K]) => setDraft((d) => ({ ...d, [k]: v }));
  const dirty = isDirty(draft, base);

  // the alarm as core publishes it now: changed or deleted elsewhere since it was read?
  const live = id === null ? undefined : s.alarms.items.find((a) => a.id === id);
  const changedElsewhere = id !== null && load === 'ready' && !saving && connected && !s.alarms.degraded
    && (live ? !!live.version && !!version && live.version !== version : true);

  const leave = () => (dirty ? setDialog('discard') : done());
  useBack(back, () => {
    if (dialog) setDialog(null);
    else if (page !== 'main') setPage('main');
    else leave();
  });
  const dialogKey = dialog === null ? '' : typeof dialog === 'string' ? dialog : 'conflict';
  useRefocus(nav, `${load}:${page}:${dialogKey}`);

  const save = async (opts: { over?: string | null; asNew?: boolean } = {}) => {
    if (inFlight.current) return; // a second tap on Save while the first is on its way
    const errs = validate(draft);
    setProblems(errs);
    if (errs.length) { toast(errs[0], 'warn'); return; }
    if (!connected) { toast('Not connected to Dawn: not saved yet. Try again when it answers.', 'err'); return; }
    inFlight.current = true;
    setSaving(true);
    const target = opts.asNew ? null : id;
    const r = await saveAlarm(draft, target, opts.over !== undefined ? opts.over : version);
    inFlight.current = false;
    setSaving(false);
    if (r.ok) {
      const a = r.alarm;
      const when = a && a.enabled && a.next_at ? ` · rings ${fmtDayTime(a.next_at, s.tz, h24)}` : a && !a.enabled ? ' · it is off' : '';
      // (only when the storage is the cause: alarm rows that cannot be read leave what is saved saved)
      if (s.system.storage_error) toast(s.system.storage_lasts ? `Kept ${s.system.storage_lasts}${when}` : `Not kept: Dawn cannot save it${when}`, 'warn');
      else toast(`Alarm saved${when}`);
      done();
      return;
    }
    if (r.kind === 'conflict') setDialog({ conflict: r.current });
    else if (r.kind === 'gone') setDialog('gone');
    else toast(failText(r, 'alarm'), 'err');
  };

  const remove = async () => {
    if (id === null || inFlight.current) return;
    inFlight.current = true;
    const r = await deleteAlarm(id, version);
    inFlight.current = false;
    setDialog(null);
    if (r.ok) { toast('Alarm deleted'); done(); }
    else if (r.kind === 'gone') { toast('It had already been deleted', 'warn'); done(); }
    else if (r.kind === 'conflict') { toast('Not deleted: it was just changed on another device. Here it is now.', 'warn'); if (r.current) adopt(r.current); else reload(); setPage('main'); }
    else toast(failText(r, 'delete'), 'err');
  };

  if (load !== 'ready') {
    return (
      <div className="am-screen">
        <Bar left={<button type="button" className="am-btn" data-nav={99} onClick={done}><IconBack />Back</button>} title="Edit alarm" />
        <Banners s={s} connected={connected} />
        <div className="am-empty">
          {load === 'loading' ? <div className="am-empty-sub">Loading…</div> : (
            <>
              <div className="am-empty-title">Could not load this alarm</div>
              <div className="am-empty-sub">{connected ? 'It may have been deleted on another device.' : 'Dawn is not answering.'}</div>
              <button type="button" className="am-btn primary big" data-nav={1} data-nav-default="" onClick={reload}>Try again</button>
            </>
          )}
        </div>
      </div>
    );
  }

  const ctx = { services: s.dab.services, presets: s.presets };
  const backBtn = <button type="button" className="am-btn" data-nav={99} onClick={() => setPage('main')}><IconBack />Done</button>;
  const sub = problems.length ? <span className="am-err-text">{problems[0]}</span>
    : live?.problem ? <span className="am-err-text">Will not ring until saved: {live.problem}</span>
      : `${timeText(draft.time, h24)} · ${repeatText(draft)}${draft.enabled ? '' : ' · this alarm is off'}`;

  let body: ReactNode;
  if (page === 'main') {
    body = (
      <div className="am-screen" data-nav-scope="" data-testid="am-editor">
        <Bar
          left={<button type="button" className="am-btn" data-nav={99} onClick={leave}><IconClose />Cancel</button>}
          title={id === null ? 'New alarm' : 'Edit alarm'}
          sub={sub}
          right={<button type="button" className="am-btn primary" data-nav={98} disabled={saving} onClick={() => save()}><IconCheck />{saving ? 'Saving…' : 'Save'}</button>}
        />
        {!connected ? <Banners s={s} connected={connected} /> : changedElsewhere && (
          <div className="am-banner warn" role="alert" data-testid="am-stale">
            <span>{live ? 'This alarm was changed on another device since you opened it.' : 'This alarm was deleted on another device.'}</span>
            {live && <button type="button" className="am-btn small" data-nav={97} onClick={reload}>Show it</button>}
          </div>
        )}
        <div className="am-edit-top">
          <div className="am-card am-time-card"><TimePicker time={draft.time} h24={h24} onChange={(v) => set('time', v)} /></div>
          <div className="am-card am-repeat-card">
            <div className="am-eyebrow">Repeat</div>
            <Shortcuts value={draft} onChange={(r) => setDraft((d) => ({ ...d, ...r }))} />
            <div className="am-repeat-text" data-testid="am-repeat-text">{draft.repeat === 'once' ? 'Once, then it switches itself off' : repeatText(draft)}</div>
          </div>
        </div>
        <DayPicker value={draft} onChange={(r) => setDraft((d) => ({ ...d, ...r }))} />
        <div className="am-summary">
          <button type="button" className="am-sum" data-nav={30} onClick={() => setPage('sound')}>
            <IconBell /><span className="am-sum-text"><span className="am-sum-title">Sound · {draft.volume}%</span><span className="am-sum-val">{sourceName(draft.source, ctx)}</span></span><IconChevronRight />
          </button>
          <button type="button" className="am-sum" data-nav={30} onClick={() => setPage('label')}>
            <IconTag /><span className="am-sum-text"><span className="am-sum-title">Label</span><span className="am-sum-val">{String(draft.label || 'Alarm')}</span></span><IconChevronRight />
          </button>
          <button type="button" className="am-sum" data-nav={30} onClick={() => setPage('more')}>
            <IconSliders /><span className="am-sum-text"><span className="am-sum-title">More</span><span className="am-sum-val">{moreSummary(draft)}</span></span><IconChevronRight />
          </button>
        </div>
      </div>
    );
  } else if (page === 'sound') {
    body = <SoundPage s={s} draft={draft} set={set} backBtn={backBtn} toast={toast} />;
  } else if (page === 'label') {
    body = <LabelPage draft={draft} set={set} backBtn={backBtn} />;
  } else {
    body = <MorePage s={s} draft={draft} set={set} backBtn={backBtn} canDelete={id !== null} onDelete={() => setDialog('delete')} />;
  }

  return (
    <>
      {body}
      {dialog === 'discard' && (
        <Dialog title="Discard your changes?" testid="am-confirm-discard" actions={<>
          <button type="button" className="am-btn" data-nav="" data-nav-default="" onClick={() => setDialog(null)}>Keep editing</button>
          <button type="button" className="am-btn danger" data-nav="" onClick={done}>Discard</button>
        </>}>{id === null ? 'The new alarm is not saved.' : 'The alarm stays as it was.'}</Dialog>
      )}
      {dialog === 'delete' && (
        <Dialog title={`Delete the ${timeText(base.time, h24)} alarm?`} testid="am-confirm-delete" actions={<>
          <button type="button" className="am-btn" data-nav="" data-nav-default="" onClick={() => setDialog(null)}>Cancel</button>
          <button type="button" className="am-btn danger" data-nav="" onClick={remove}><IconTrash />Delete</button>
        </>}>{String(base.label || 'Alarm')} · {repeatText(base)}. This cannot be undone.</Dialog>
      )}
      {dialog === 'gone' && (
        <Dialog title="This alarm was deleted on another device" testid="am-gone" actions={<>
          <button type="button" className="am-btn" data-nav="" onClick={done}>Discard mine</button>
          <button type="button" className="am-btn primary" data-nav="" data-nav-default="" onClick={() => { setDialog(null); save({ asNew: true }); }}>Save as new</button>
        </>}>Your version can be saved as a new alarm.</Dialog>
      )}
      {dialog !== null && typeof dialog === 'object' && (
        <Dialog title="Changed on another device" testid="am-conflict" actions={<>
          <button type="button" className="am-btn" data-nav="" data-nav-default="" onClick={() => { setDialog(null); if (dialog.conflict) adopt(dialog.conflict); else reload(); setPage('main'); toast('Showing it as it is now'); }}>Use theirs</button>
          <button type="button" className="am-btn primary" data-nav="" onClick={() => { const v = dialog.conflict?.version ?? null; setDialog(null); save({ over: v }); }}>Keep mine</button>
        </>}>
          {dialog.conflict && describeChanges(base, draftFrom(dialog.conflict), h24).length
            ? `Changed while you were editing: ${describeChanges(base, draftFrom(dialog.conflict), h24).join(', ')}.`
            : 'Someone changed this alarm while you were editing it.'} Keep yours and replace theirs, or use theirs?
        </Dialog>
      )}
    </>
  );
}

function moreSummary(d: Draft): string {
  const bits = [`Snooze ${d.snooze_minutes} min`];
  if (d.light_wake) bits.push('light wake');
  if (d.skip_public_holidays) bits.push('skips holidays');
  if (d.skip_next) bits.push('skips next');
  return bits.join(' · ');
}

// ---- sound ------------------------------------------------------------------------------------------------------------------
let chimeCache: Chime[] | null = null;
let playlistCache: Playlist[] | null = null;

interface Option { value: string; label: string; sub?: string; logo?: string | null }

function SoundPage({ s, draft, set, backBtn, toast }: { s: UIState; draft: Draft; set: <K extends keyof Draft>(k: K, v: Draft[K]) => void; backBtn: ReactNode; toast: Toast }) {
  const [tab, setTab] = useReactState<SourceKind>(sourceKind(draft.source));
  const [chimes, setChimes] = useReactState<Chime[]>(chimeCache ?? DEFAULT_CHIMES);
  const [playlists, setPlaylists] = useReactState<Playlist[]>(playlistCache ?? []);
  const [testing, setTesting] = useReactState(false);
  useEffect(() => {
    api.get<Chime[]>('/api/audio/chimes').then((c) => { if (Array.isArray(c) && c.length) { chimeCache = c; setChimes(c); } }).catch(() => {});
    api.get<Playlist[]>('/api/audio/playlists').then((p) => { if (Array.isArray(p)) { playlistCache = p; setPlaylists(p); } }).catch(() => {});
  }, []);
  const ctx = { services: s.dab.services, presets: s.presets, chimes };

  let options: Option[] = [];
  if (tab === 'chime') options = chimes.map((c) => ({ value: `chime:${c.name}`, label: c.label }));
  else if (tab === 'radio') {
    const presets = s.presets.filter((p) => p.source.startsWith('dab:'));
    const inPresets = new Set(presets.map((p) => p.source.toLowerCase()));
    options = [
      ...presets.map((p) => ({ value: p.source, label: p.label, sub: '★ preset', logo: p.logo_url ?? s.dab.services.find((x) => `dab:${x.sid}`.toLowerCase() === p.source.toLowerCase())?.logo_url })),
      ...[...s.dab.services].sort((a, b) => a.label.localeCompare(b.label)).filter((x) => !inPresets.has(`dab:${x.sid}`.toLowerCase()))
        .map((x) => ({ value: `dab:${x.sid}`, label: x.label, sub: x.ensemble || undefined, logo: x.logo_url })),
    ];
  } else {
    options = [
      { value: 'last-played', label: 'Last played', sub: 'whatever played last' },
      ...s.presets.filter((p) => p.source.startsWith('url:') || p.source.startsWith('playlist:')).map((p) => ({ value: p.source, label: p.label, sub: p.source.startsWith('url:') ? '★ stream' : '★ playlist' })),
      ...playlists.map((p) => ({ value: `playlist:${p.name}`, label: p.name, sub: `playlist · ${p.tracks} track${p.tracks === 1 ? '' : 's'}` })),
    ];
    const seen = new Set<string>();
    options = options.filter((o) => (seen.has(o.value) ? false : (seen.add(o.value), true)));
  }
  // the alarm's own source, kept selectable even when it is in none of the lists (a stream URL typed on the web page)
  if (sourceKind(draft.source) === tab && !options.some((o) => o.value === draft.source)) options.unshift({ value: draft.source, label: sourceName(draft.source, ctx), sub: 'current' });

  const test = async () => {
    if (testing) return;
    setTesting(true);
    const r = await testRing(draft);
    setTesting(false);
    if (!r.ok) toast(r.kind === 'error' && /ringing/.test(r.message) ? r.message : failText(r, 'test'), 'err');
  };

  return (
    <div className="am-screen" data-nav-scope="" data-testid="am-sound">
      <Bar left={backBtn} title="Sound" sub={`${sourceName(draft.source, ctx)} · ${draft.volume}%`}
        right={<button type="button" className="am-btn" data-nav={90} disabled={testing} onClick={test}><IconPlay />{testing ? 'Starting…' : 'Test'}</button>} />
      <div className="am-sound">
        <div className="am-sound-left">
          <div className="am-tabs" role="tablist">
            {(['chime', 'radio', 'media'] as SourceKind[]).map((k) => (
              <button key={k} type="button" role="tab" aria-selected={tab === k} className={`am-chip ${tab === k ? 'on' : ''}`} data-nav={1} onClick={() => setTab(k)}>
                {k === 'chime' ? 'Chimes' : k === 'radio' ? 'DAB+ radio' : 'Streams'}
              </button>
            ))}
          </div>
          <div className="am-src-grid" role="listbox" aria-label="Sound">
            {options.length === 0 && <div className="am-empty-sub am-src-none">{tab === 'radio' ? 'No stations yet. Scan for stations on the Radio page of the web control.' : 'Nothing here yet. Add a stream as a preset from the web control.'}</div>}
            {options.map((o) => (
              <button key={o.value} type="button" role="option" aria-selected={draft.source === o.value} className={`am-src ${draft.source === o.value ? 'on' : ''}`} data-nav={2}
                {...(draft.source === o.value ? { 'data-nav-default': '' } : {})} onClick={() => set('source', o.value)}>
                {o.logo ? <img src={o.logo} alt="" /> : tab === 'radio' ? <IconRadio /> : tab === 'chime' ? <IconBell /> : <IconPlay />}
                <span className="am-src-text"><span className="am-src-label">{o.label}</span>{o.sub && <span className="am-src-sub">{o.sub}</span>}</span>
                {draft.source === o.value && <IconCheck className="f-icon am-src-check" />}
              </button>
            ))}
          </div>
        </div>
        <div className="am-sound-right">
          <div className="am-card am-vol">
            <div className="am-eyebrow">Volume</div>
            <Stepper label="Volume" value={draft.volume} list={VOLUME_STEPS} show={(v) => `${v}%`} onChange={(v) => set('volume', v)} big />
            <input type="range" min={1} max={100} value={draft.volume} aria-label="Alarm volume" className="am-range" style={{ ['--v' as string]: `${draft.volume}%` }}
              onChange={(e) => set('volume', Math.max(1, Math.min(100, Number(e.target.value))))} />
          </div>
          <div className="am-card">
            <div className="am-eyebrow">Fade in</div>
            <Stepper label="Fade in" value={draft.ramp_seconds} list={RAMP_STEPS} show={fmtSeconds} onChange={(v) => set('ramp_seconds', v)} />
            <div className="am-set-hint">From quiet to the volume above</div>
          </div>
        </div>
      </div>
    </div>
  );
}

// ---- label ------------------------------------------------------------------------------------------------------------------
function LabelPage({ draft, set, backBtn }: { draft: Draft; set: <K extends keyof Draft>(k: K, v: Draft[K]) => void; backBtn: ReactNode }) {
  const label = String(draft.label ?? '');
  // the default name is replaced by the first letter typed, not added to
  const [fresh, setFresh] = useReactState(label === 'Alarm');
  const onKey = (v: string) => {
    if (fresh) { setFresh(false); set('label', v.length > label.length ? v.slice(label.length) : ''); return; }
    set('label', v);
  };
  return (
    <div className="am-screen" data-nav-scope="" data-testid="am-label">
      <Bar left={backBtn} title="Label" sub={`${label.length} / ${LABEL_MAX}`} />
      <div className={`am-label-field ${fresh ? 'fresh' : ''}`} data-testid="am-label-field">{label || <span className="am-placeholder">Alarm</span>}<span className="am-caret" /></div>
      <div className="am-ideas">
        {LABEL_IDEAS.map((l) => <button key={l} type="button" className={`am-chip ${label === l ? 'on' : ''}`} data-nav={1} onClick={() => { setFresh(false); set('label', l); }}>{l}</button>)}
      </div>
      <Keyboard value={label} onChange={onKey} max={LABEL_MAX} capitalize={fresh || label.length === 0} />
    </div>
  );
}

// ---- more -------------------------------------------------------------------------------------------------------------------
let advancedOpen = false;

function MorePage({ s, draft, set, backBtn, canDelete, onDelete }: {
  s: UIState; draft: Draft; set: <K extends keyof Draft>(k: K, v: Draft[K]) => void; backBtn: ReactNode; canDelete: boolean; onDelete: () => void;
}) {
  const [adv, setAdv] = useReactState(advancedOpen);
  const regions: { value: string | null; label: string }[] = [{ value: null, label: `Default (${s.settings.holiday_region})` }, ...STATES.map((x) => ({ value: x, label: x }))];
  const scopes: { value: string | null; label: string }[] = [{ value: null, label: 'Default' }, { value: 'statewide', label: 'Statewide only' }, { value: 'include_regional', label: 'Include regional' }];
  return (
    <div className="am-screen" data-nav-scope="" data-testid="am-more">
      <Bar left={backBtn} title="More settings" sub={moreSummary(draft)} />
      <div className="am-list am-settings">
        <SettingRow label="Snooze" hint="A tap on the ringing screen snoozes for this long">
          <Stepper label="Snooze" value={draft.snooze_minutes} list={SNOOZE_STEPS} show={(v) => `${v} min`} onChange={(v) => set('snooze_minutes', v)} />
        </SettingRow>
        <SettingRow label="Skip the next one" hint={draft.repeat === 'once' ? 'A one-off alarm that is skipped does not ring at all' : 'It rings as usual after that'}>
          <Toggle on={draft.skip_next} label="Skip the next one" onChange={(v) => set('skip_next', v)} />
        </SettingRow>
        <SettingRow label="Light wake" hint="The screen brightens to full before the alarm">
          <Toggle on={draft.light_wake} label="Light wake" onChange={(v) => set('light_wake', v)} />
        </SettingRow>
        <SettingRow label="Light wake starts" hint="Before the alarm" disabled={!draft.light_wake}>
          <Stepper label="Light wake starts" value={draft.light_wake_minutes} list={LIGHT_STEPS} show={(v) => `${v} min`} disabled={!draft.light_wake} onChange={(v) => set('light_wake_minutes', v)} />
        </SettingRow>
        <SettingRow label="Skip public holidays" hint="Repeating alarms only">
          <Toggle on={draft.skip_public_holidays} label="Skip public holidays" onChange={(v) => set('skip_public_holidays', v)} />
        </SettingRow>
        {draft.skip_public_holidays && (
          <>
            <SettingRow label="Holidays of">
              <Cycle label="Holiday region" value={draft.holiday_region} options={regions} onChange={(v) => set('holiday_region', v)} />
            </SettingRow>
            <SettingRow label="Regional holidays">
              <Cycle label="Holiday scope" value={draft.holiday_scope} options={scopes} onChange={(v) => set('holiday_scope', v)} />
            </SettingRow>
          </>
        )}
        <button type="button" className="am-adv" data-nav="" aria-expanded={adv} onClick={() => { advancedOpen = !adv; setAdv(!adv); }}>
          <span>Advanced</span><span className="am-adv-sum">stops after {draft.max_ring_minutes} min · chime after {draft.fallback_after_s} s</span><IconChevronRight className={`f-icon ${adv ? 'open' : ''}`} />
        </button>
        {adv && (
          <>
            <SettingRow label="Stop ringing after" hint="From the first sound, snoozes included; an hour at most">
              <Stepper label="Stop ringing after" value={draft.max_ring_minutes} list={MAX_RING_STEPS} show={(v) => `${v} min`} onChange={(v) => set('max_ring_minutes', v)} />
            </SettingRow>
            <SettingRow label="Chime fallback after" hint="If its own sound cannot be heard by then">
              <Stepper label="Chime fallback after" value={draft.fallback_after_s} list={FALLBACK_STEPS} show={(v) => `${v} s`} onChange={(v) => set('fallback_after_s', v)} />
            </SettingRow>
          </>
        )}
        {canDelete && <button type="button" className="am-btn danger wide" data-nav="" onClick={onDelete}><IconTrash />Delete this alarm</button>}
      </div>
    </div>
  );
}
