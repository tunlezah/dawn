// The rotary encoder in alarm management. Core reads the knob (GPIO) and, while alarm management is open and nothing
// rings, forwards it to the face as {type: 'nav', action: 'turn' | 'press' | 'back', steps} (store.ts turns that into
// a `dawn:nav` window event). This moves a highlight through the controls of the screen on top:
//   turn   the highlight to the next / previous control (or, while a value is being set, the value)
//   press  click the highlighted control; on a value (hour, minute, volume...) start setting it, and press again to
//          keep it and move on to the next control
//   back   while setting a value: put it back as it was; otherwise the screen's own Back
// Controls opt in with `data-nav` (a number orders them; otherwise page order), values with `data-nav-adjust` as well.
// A dialog or sub-page marks itself `data-nav-scope`: the last scope on the page holds the highlight. Touch never needs
// any of this: a finger on the screen clears the highlight, and the knob picks up again from the first control.
import { useEffect, useRef } from 'react';
import type { RefObject } from 'react';

export type NavAction = 'turn' | 'press' | 'back';
export interface NavMsg { action: NavAction; steps?: number }

const FOCUS = 'navFocus'; // data-nav-focus
const ADJUSTING = 'navAdjusting'; // data-nav-adjusting

function visible(el: HTMLElement): boolean {
  return el.offsetParent !== null || el.getClientRects().length > 0;
}

/** The controls the knob moves through, in order, inside the scope on top. */
export function focusables(root: HTMLElement): HTMLElement[] {
  const scopes = [...root.querySelectorAll<HTMLElement>('[data-nav-scope]')].filter(visible);
  const scope = scopes.length ? scopes[scopes.length - 1] : root;
  const all = [...scope.querySelectorAll<HTMLElement>('[data-nav]')];
  // a control without a number goes where the page puts it: it takes the number of the numbered control before it,
  // except the top bar's own (90 and up: Back, Save), which come early in the page but last on the knob
  let last = 50;
  const ordered = all.map((el, i) => {
    const raw = el.dataset.nav ?? '';
    const n = raw === '' ? NaN : Number(raw);
    const o = Number.isFinite(n) ? n : last;
    if (Number.isFinite(n) && n < 90) last = n;
    return { el, i, o };
  });
  return ordered.filter(({ el }) => visible(el) && !(el as HTMLButtonElement).disabled && el.getAttribute('aria-disabled') !== 'true')
    .sort((a, b) => a.o - b.o || a.i - b.i).map((x) => x.el);
}

/** Drives the highlight inside `root`. `onBack` is the screen's own Back (close a dialog, leave a page...). */
export class Navigator {
  private focused: HTMLElement | null = null;
  private adjusting: HTMLElement | null = null;
  /** The knob was used since the last touch: a new screen gets its first control highlighted straight away. */
  active = false;

  constructor(private root: () => HTMLElement | null, private onBack: () => void) {}

  handle(msg: NavMsg) {
    const root = this.root();
    if (!root) return;
    this.active = true;
    if (msg.action === 'turn') this.turn(root, msg.steps ?? 0);
    else if (msg.action === 'press') this.press(root);
    else if (msg.action === 'back') this.back();
  }

  private live(el: HTMLElement | null, root: HTMLElement): el is HTMLElement {
    return !!el && root.contains(el) && el.isConnected;
  }

  private turn(root: HTMLElement, steps: number) {
    if (!steps) return;
    if (this.live(this.adjusting, root)) {
      this.adjusting.dispatchEvent(new CustomEvent('navadjust', { detail: steps }));
      return;
    }
    this.adjusting = null;
    const list = focusables(root);
    if (!list.length) return;
    const i = this.live(this.focused, root) ? list.indexOf(this.focused) : -1;
    // nothing highlighted yet: the first turn shows where the highlight is rather than moving it
    const next = i < 0 ? this.defaultIndex(list) : Math.max(0, Math.min(list.length - 1, i + steps));
    this.focus(list[next]);
  }

  private defaultIndex(list: HTMLElement[]): number {
    const d = list.findIndex((el) => el.dataset.navDefault !== undefined);
    return d < 0 ? 0 : d;
  }

  private press(root: HTMLElement) {
    if (this.live(this.adjusting, root)) {
      // keep the value, and move on to the next control ("press: confirm the value or move to the next field")
      const el = this.adjusting;
      this.endAdjust(false);
      const list = focusables(root);
      const i = list.indexOf(el);
      if (i >= 0 && i < list.length - 1) this.focus(list[i + 1]);
      return;
    }
    let el = this.live(this.focused, root) ? this.focused : null;
    if (!el || !focusables(root).includes(el)) {
      const list = focusables(root);
      if (!list.length) return;
      el = list[this.defaultIndex(list)];
      this.focus(el);
      return; // the first press only shows the highlight; nothing is pressed unseen
    }
    if (el.dataset.navAdjust !== undefined) {
      this.adjusting = el;
      el.dataset[ADJUSTING] = '1';
      el.dispatchEvent(new CustomEvent('navadjuststart'));
      return;
    }
    el.click();
  }

  private back() {
    const root = this.root();
    if (root && this.live(this.adjusting, root)) {
      this.endAdjust(true);
      return;
    }
    this.onBack();
  }

  private endAdjust(cancel: boolean) {
    const el = this.adjusting;
    this.adjusting = null;
    if (!el) return;
    delete el.dataset[ADJUSTING];
    el.dispatchEvent(new CustomEvent('navadjustend', { detail: { cancel } }));
  }

  focus(el: HTMLElement | null) {
    if (this.focused && this.focused !== el) delete this.focused.dataset[FOCUS];
    this.focused = el;
    if (!el) return;
    el.dataset[FOCUS] = '1';
    try { el.focus({ preventScroll: true }); } catch { /* not focusable: the highlight is enough */ }
    el.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
  }

  /** A finger on the screen: touch mode, no highlight. */
  clear() {
    this.active = false;
    if (this.adjusting) this.endAdjust(false);
    this.focus(null);
  }

  /** A new screen or dialog: if the knob is in use, highlight its first control (or the one marked default). */
  refocus() {
    const root = this.root();
    if (this.adjusting) this.endAdjust(false);
    if (!root || !this.active) { this.focus(null); return; }
    const list = focusables(root);
    this.focus(list.length ? list[this.defaultIndex(list)] : null);
  }

  /** The highlighted control is still there (a re-render can replace it); if not, nothing is highlighted. */
  get current(): HTMLElement | null { return this.focused; }
}

/** The navigator for alarm management: listens for the knob (and, on a laptop, the arrow keys, Enter and Escape). */
export function useNavigator(root: RefObject<HTMLElement | null>, onBack: () => void, enabled: boolean): Navigator {
  const back = useRef(onBack);
  back.current = onBack;
  const nav = useRef<Navigator | null>(null);
  nav.current ??= new Navigator(() => root.current, () => back.current());
  useEffect(() => {
    if (!enabled) return;
    const n = nav.current!;
    const onNav = (e: Event) => n.handle((e as CustomEvent<NavMsg>).detail);
    const onKey = (e: KeyboardEvent) => {
      if ((e.target as HTMLElement | null)?.tagName === 'INPUT' && (e.target as HTMLInputElement).type !== 'range') return;
      const map: Record<string, NavMsg> = { ArrowDown: { action: 'turn', steps: 1 }, ArrowRight: { action: 'turn', steps: 1 }, ArrowUp: { action: 'turn', steps: -1 },
        ArrowLeft: { action: 'turn', steps: -1 }, Enter: { action: 'press' }, Escape: { action: 'back' } };
      const m = map[e.key];
      if (!m) return;
      e.preventDefault();
      n.handle(m);
    };
    window.addEventListener('dawn:nav', onNav);
    window.addEventListener('keydown', onKey);
    return () => { window.removeEventListener('dawn:nav', onNav); window.removeEventListener('keydown', onKey); };
  }, [enabled]);
  return nav.current;
}

/** A value the knob can set (hour, minute, volume...): press starts, turns step it, press keeps it, back puts it back.
 *  `step(value, steps)` gives the new value; `set` stores it. */
export function useAdjust<T>(ref: RefObject<HTMLElement | null>, value: T, set: (v: T) => void, step: (v: T, steps: number) => T) {
  const cur = useRef(value);
  cur.current = value;
  const start = useRef(value);
  const fns = useRef({ set, step });
  fns.current = { set, step };
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const onStart = () => { start.current = cur.current; };
    const onAdjust = (e: Event) => {
      const next = fns.current.step(cur.current, (e as CustomEvent<number>).detail);
      cur.current = next;
      fns.current.set(next);
    };
    const onEnd = (e: Event) => {
      if ((e as CustomEvent<{ cancel: boolean }>).detail?.cancel) { cur.current = start.current; fns.current.set(start.current); }
    };
    el.addEventListener('navadjuststart', onStart);
    el.addEventListener('navadjust', onAdjust);
    el.addEventListener('navadjustend', onEnd);
    return () => { el.removeEventListener('navadjuststart', onStart); el.removeEventListener('navadjust', onAdjust); el.removeEventListener('navadjustend', onEnd); };
  }, [ref]);
}
