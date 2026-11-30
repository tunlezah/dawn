// Controls for alarm management on the face: big touch targets (at least 12vmin, about 7 mm on the 4.3" panel), no
// hover, and each one reachable by the encoder (nav.ts): `data-nav` to be highlighted, `data-nav-adjust` for a value
// the knob sets by turning.
import { useEffect, useRef, useState as useReactState } from 'react';
import type { MouseEvent, PointerEvent, ReactNode } from 'react';
import { useAdjust } from './nav';
import { DAYS } from '../../shared/alarms';
import { IconBackspace, IconChevronDown, IconChevronUp, IconMinus, IconPlus, IconShift } from '../components/icons';
import { SHORTCUTS, daysOf, flipHalf, parseTime, shortcut, shortcutOf, showTime, stepHour, stepIn, stepMinute, toggleDay, type Shortcut } from './model';

const REPEAT_DELAY_MS = 380;
const REPEAT_EVERY_MS = 110;
const REPEAT_FAST_MS = 45; // after a second and a half of holding

/** A button that steps once on touch and keeps stepping while held (faster after a while). Keyboard and the knob's
 *  click (`detail` 0) step once. */
function useHoldRepeat(fn: () => void) {
  const f = useRef(fn);
  f.current = fn;
  const t = useRef<number | null>(null);
  const since = useRef(0);
  const stop = () => { if (t.current !== null) { clearTimeout(t.current); t.current = null; } };
  useEffect(() => stop, []);
  const tick = () => {
    f.current();
    t.current = window.setTimeout(tick, Date.now() - since.current > 1500 ? REPEAT_FAST_MS : REPEAT_EVERY_MS);
  };
  return {
    onPointerDown: (e: PointerEvent<HTMLButtonElement>) => {
      if (e.button !== 0) return;
      try { e.currentTarget.setPointerCapture(e.pointerId); } catch { /* synthetic */ }
      stop();
      since.current = Date.now();
      f.current();
      t.current = window.setTimeout(tick, REPEAT_DELAY_MS);
    },
    onPointerUp: stop,
    onPointerCancel: stop,
    onLostPointerCapture: stop,
    onClick: (e: MouseEvent<HTMLButtonElement>) => { if (e.detail === 0) f.current(); },
  };
}

function useLatest<T>(v: T) {
  const r = useRef(v);
  r.current = v;
  return r;
}

// ---- top bar --------------------------------------------------------------------------------------------------------
export function Bar({ left, title, sub, right }: { left: ReactNode; title: string; sub?: ReactNode; right?: ReactNode }) {
  return (
    <div className="am-bar">
      <div className="am-bar-side">{left}</div>
      <div className="am-bar-title">
        <div className="am-title">{title}</div>
        {sub && <div className="am-sub">{sub}</div>}
      </div>
      <div className="am-bar-side right">{right}</div>
    </div>
  );
}

// ---- time -----------------------------------------------------------------------------------------------------------
function Spin({ label, shown, value, set, step, nav, isDefault }: {
  label: string; shown: string; value: string; set: (v: string) => void; step: (v: string, n: number) => string; nav: number; isDefault?: boolean;
}) {
  const ref = useRef<HTMLButtonElement>(null);
  useAdjust(ref, value, set, step);
  const latest = useLatest(value);
  const up = useHoldRepeat(() => set(step(latest.current, 1)));
  const down = useHoldRepeat(() => set(step(latest.current, -1)));
  return (
    <div className="am-spin">
      <button type="button" className="am-spin-btn" aria-label={`${label} up`} {...up}><IconChevronUp /></button>
      <button type="button" ref={ref} className="am-spin-val tnum" aria-label={`${label} ${shown}`} data-nav={nav} data-nav-adjust=""
        {...(isDefault ? { 'data-nav-default': '' } : {})} data-testid={`am-${label.toLowerCase()}`}>{shown}</button>
      <button type="button" className="am-spin-btn" aria-label={`${label} down`} {...down}><IconChevronDown /></button>
    </div>
  );
}

/** Hour : minute (and am / pm on a 12-hour clock), set with the arrows (held: they keep going) or the knob. */
export function TimePicker({ time, h24, onChange }: { time: string; h24: boolean; onChange: (t: string) => void }) {
  const t = showTime(time, h24);
  const pm = (parseTime(time)?.h ?? 0) >= 12;
  return (
    <div className="am-timepick" role="group" aria-label="Alarm time">
      <Spin label="Hour" shown={t.hh} value={time} set={onChange} step={stepHour} nav={1} isDefault />
      <div className="am-colon">:</div>
      <Spin label="Minute" shown={t.mm} value={time} set={onChange} step={stepMinute} nav={2} />
      {!h24 && (
        <div className="am-ampm">
          <button type="button" className={!pm ? 'on' : ''} aria-pressed={!pm} data-nav={3} onClick={() => onChange(flipHalf(time, false))}>AM</button>
          <button type="button" className={pm ? 'on' : ''} aria-pressed={pm} data-nav={3} onClick={() => onChange(flipHalf(time, true))}>PM</button>
        </div>
      )}
    </div>
  );
}

// ---- days -----------------------------------------------------------------------------------------------------------
type Rep = { repeat: string; days: number[] };

export function Shortcuts({ value, onChange }: { value: Rep; onChange: (r: Rep) => void }) {
  const cur = shortcutOf(value);
  return (
    <div className="am-shortcuts">
      {SHORTCUTS.map((s) => (
        <button key={s.key} type="button" className={`am-chip ${cur === s.key ? 'on' : ''}`} aria-pressed={cur === s.key} data-nav={10}
          onClick={() => onChange(shortcut(s.key as Shortcut))}>{s.label}</button>
      ))}
    </div>
  );
}

export function DayPicker({ value, onChange }: { value: Rep; onChange: (r: Rep) => void }) {
  const on = daysOf(value);
  return (
    <div className="am-days" role="group" aria-label="Days">
      {DAYS.map((d, i) => (
        <button key={d} type="button" className={`am-day ${on.includes(i) ? 'on' : ''}`} aria-pressed={on.includes(i)} aria-label={d} data-nav={20}
          onClick={() => onChange(toggleDay(value, i))}>{d}</button>
      ))}
    </div>
  );
}

// ---- settings rows ----------------------------------------------------------------------------------------------------
export function SettingRow({ label, hint, children, disabled }: { label: string; hint?: ReactNode; children: ReactNode; disabled?: boolean }) {
  return (
    <div className={`am-set ${disabled ? 'disabled' : ''}`}>
      <div className="am-set-text">
        <div className="am-set-label">{label}</div>
        {hint && <div className="am-set-hint">{hint}</div>}
      </div>
      <div className="am-set-ctl">{children}</div>
    </div>
  );
}

/** − value + over a list of steps; the value itself is what the knob sets. */
export function Stepper({ label, value, list, show, onChange, disabled, wide, big }: {
  label: string; value: number; list: number[]; show: (v: number) => string; onChange: (v: number) => void; disabled?: boolean; wide?: boolean; big?: boolean;
}) {
  const ref = useRef<HTMLButtonElement>(null);
  const step = (v: number, n: number) => stepIn(list, v, n);
  useAdjust(ref, value, onChange, step);
  const latest = useLatest(value);
  const dn = useHoldRepeat(() => { if (!disabled) onChange(step(latest.current, -1)); });
  const up = useHoldRepeat(() => { if (!disabled) onChange(step(latest.current, 1)); });
  return (
    <div className={`am-stepper ${wide ? 'wide' : ''} ${big ? 'big' : ''}`}>
      <button type="button" className="am-step-btn" aria-label={`${label} less`} disabled={disabled || value <= list[0]} {...dn}><IconMinus /></button>
      <button type="button" ref={ref} className="am-step-val tnum" aria-label={`${label}: ${show(value)}`} data-nav="" data-nav-adjust="" disabled={disabled}>{show(value)}</button>
      <button type="button" className="am-step-btn" aria-label={`${label} more`} disabled={disabled || value >= list[list.length - 1]} {...up}><IconPlus /></button>
    </div>
  );
}

/** ‹ choice › for a short list (holiday region and scope); the knob turns through it. */
export function Cycle<T extends string | null>({ label, value, options, onChange, disabled }: {
  label: string; value: T; options: { value: T; label: string }[]; onChange: (v: T) => void; disabled?: boolean;
}) {
  const ref = useRef<HTMLButtonElement>(null);
  const vals = options.map((o) => o.value);
  const step = (v: T, n: number) => { const i = Math.max(0, vals.indexOf(v)); return vals[(((i + n) % vals.length) + vals.length) % vals.length]; };
  useAdjust(ref, value, onChange, step);
  const shown = options.find((o) => o.value === value)?.label ?? String(value);
  return (
    <div className="am-stepper wide">
      <button type="button" className="am-step-btn" aria-label={`${label} previous`} disabled={disabled} onClick={() => onChange(step(value, -1))}><IconChevronUp style={{ transform: 'rotate(-90deg)' }} /></button>
      <button type="button" ref={ref} className="am-step-val" aria-label={`${label}: ${shown}`} data-nav="" data-nav-adjust="" disabled={disabled}>{shown}</button>
      <button type="button" className="am-step-btn" aria-label={`${label} next`} disabled={disabled} onClick={() => onChange(step(value, 1))}><IconChevronUp style={{ transform: 'rotate(90deg)' }} /></button>
    </div>
  );
}

/** A big on/off switch (a tap, or the knob's press, flips it). */
export function Toggle({ on, onChange, label, disabled, pending }: { on: boolean; onChange: (v: boolean) => void; label: string; disabled?: boolean; pending?: boolean }) {
  return (
    <button type="button" role="switch" aria-checked={on} aria-label={label} className={`am-switch ${pending ? 'pending' : ''}`} data-on={on} data-nav="" disabled={disabled}
      onClick={() => onChange(!on)}><span /></button>
  );
}

// ---- on-screen keyboard ------------------------------------------------------------------------------------------------
const ROWS = ['qwertyuiop', 'asdfghjkl', 'zxcvbnm'];
const DIGITS = ['1234567890', "-'&.,:/()", '!?#+@'];
export const LABEL_IDEAS = ['Alarm', 'Wake up', 'Work', 'School', 'Gym', 'Weekend'];

/** Letters for the label (the kiosk has no keyboard of its own). Shift capitalises the next letter; a label starts
 *  capitalised. */
export function Keyboard({ value, onChange, max, capitalize }: { value: string; onChange: (v: string) => void; max: number; capitalize?: boolean }) {
  const [shift, setShift] = useReactState(capitalize ?? value.length === 0);
  const [digits, setDigits] = useReactState(false);
  const rows = digits ? DIGITS : ROWS;
  const type = (ch: string) => {
    if (value.length >= max) return;
    const c = shift && !digits ? ch.toUpperCase() : ch;
    onChange(value + c);
    setShift(false);
  };
  const latest = useLatest(value);
  const back = useHoldRepeat(() => onChange(latest.current.slice(0, -1)));
  useEffect(() => { if (value.length === 0) setShift(true); }, [value]);
  return (
    <div className="am-kb" role="group" aria-label="Keyboard">
      {rows.map((r, i) => (
        <div key={i} className="am-kb-row">
          {i === 2 && !digits && <button type="button" className={`am-key wide ${shift ? 'on' : ''}`} aria-label="Shift" aria-pressed={shift} data-nav="" onClick={() => setShift(!shift)}><IconShift /></button>}
          {[...r].map((ch) => (
            <button key={ch} type="button" className="am-key" data-nav="" aria-label={ch === ' ' ? 'space' : ch} onClick={() => type(ch)}>{shift && !digits ? ch.toUpperCase() : ch}</button>
          ))}
          {i === 2 && <button type="button" className="am-key wide" aria-label="Delete" data-nav="" {...back}><IconBackspace /></button>}
        </div>
      ))}
      <div className="am-kb-row">
        <button type="button" className="am-key wide" data-nav="" onClick={() => setDigits(!digits)}>{digits ? 'ABC' : '123'}</button>
        <button type="button" className="am-key space" data-nav="" aria-label="Space" onClick={() => type(' ')}>space</button>
        <button type="button" className="am-key wide" data-nav="" onClick={() => onChange('')}>Clear</button>
      </div>
    </div>
  );
}

// ---- dialog ---------------------------------------------------------------------------------------------------------------
export function Dialog({ title, children, actions, testid }: { title: string; children?: ReactNode; actions: ReactNode; testid?: string }) {
  return (
    <div className="am-dialog-wrap" data-nav-scope="" role="dialog" aria-modal="true" aria-label={title} data-testid={testid}>
      <div className="am-dialog">
        <div className="am-dialog-title">{title}</div>
        {children && <div className="am-dialog-body">{children}</div>}
        <div className="am-dialog-actions">{actions}</div>
      </div>
    </div>
  );
}
