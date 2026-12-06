export const HUB = process.env.DAWN_HUB || 'http://127.0.0.1:8099';
export const BASE = process.env.DAWN_URL || 'http://127.0.0.1:8080';

export async function post(path: string, body: unknown = {}, base = BASE) {
  const r = await fetch(base + path, { method: 'POST', headers: { 'content-type': 'application/json', 'x-dawn-client': '1' }, body: JSON.stringify(body) });
  return r;
}
export async function hub(body: Record<string, unknown>) {
  await fetch(HUB + '/set', { method: 'POST', headers: { 'content-type': 'application/json', 'x-dawn-client': '1' }, body: JSON.stringify(body) });
}
export async function hubState(): Promise<any> {
  return (await fetch(HUB + '/state')).json();
}
export async function state(): Promise<any> {
  return (await fetch(BASE + '/api/state')).json();
}
export async function waitFor(pred: (s: any) => boolean, ms = 8000): Promise<any> {
  const t0 = Date.now();
  while (Date.now() - t0 < ms) {
    const s = await state();
    if (pred(s)) return s;
    await new Promise((r) => setTimeout(r, 250));
  }
  throw new Error('condition not met: ' + pred.toString());
}
export async function config(patch: Record<string, unknown>) {
  const r = await fetch(BASE + '/api/config', { method: 'PATCH', headers: { 'content-type': 'application/json', 'x-dawn-client': '1' }, body: JSON.stringify(patch) });
  if (!r.ok) throw new Error(`config patch failed: ${r.status} ${await r.text()}`);
}
// sleep mode as the simulator config ships it (off, so results do not depend on the hour)
export const SLEEP_DEFAULTS = { enabled: false, jump_every_s: 120, screen_off: false };
export async function reset() {
  await hub({ lux: 150, gps_fix: true, dab_sync: true, sdr_present: true, network_online: true, audio_flowing: true,
    gps_present: true, gps_model: 'u-blox 7', gps_tp5_nak: false, gpsd_readonly: false, dab_snr: 14.5, gps_signal: 38.0, wifi_dbm: -58.0, units_down: [], wifi_configured: true, hotspot_client: false, dab_zombie: false });
  await post('/api/alarms/stop');
  await post('/api/audio/standby');
  await fetch(BASE + '/api/timers/nap', { method: 'DELETE', headers: { 'x-dawn-client': '1' } });
  await fetch(BASE + '/api/timers/sleep', { method: 'DELETE', headers: { 'x-dawn-client': '1' } });
  await post('/api/face/menu', { open: false });
  await post('/api/face/alarms', { open: false });
  await post('/api/face/demo', { mode: null });
  const s = await state();
  if (s.display.sleep) await post('/api/display/sleep', { on: false });
  if (s.display.sleep_enabled || s.display.sleep_jump_s !== 120 || s.display.sleep_screen_off) await config({ display: { sleep: SLEEP_DEFAULTS } });
}

// alarms, for the tests that need a known set: put aside, and put back afterwards (with new ids)
const ALARM_OUT = ['id', 'next_at', 'last_fired_occurrence', 'problem', 'version'];
export async function alarms(): Promise<any[]> {
  return (await fetch(BASE + '/api/alarms')).json();
}
export async function setAside(): Promise<any[]> {
  const all = await alarms();
  for (const a of all) await fetch(`${BASE}/api/alarms/${a.id}`, { method: 'DELETE', headers: { 'x-dawn-client': '1' } });
  return all;
}
export async function putBack(saved: any[]) {
  for (const a of await alarms()) await fetch(`${BASE}/api/alarms/${a.id}`, { method: 'DELETE', headers: { 'x-dawn-client': '1' } });
  for (const a of saved) await post('/api/alarms', Object.fromEntries(Object.entries(a).filter(([k]) => !ALARM_OUT.includes(k))));
}
export async function addAlarm(body: Record<string, unknown>): Promise<any> {
  return (await post('/api/alarms', { label: 'E2E', time: '06:30', repeat: 'weekdays', source: 'chime:gentle_bell', volume: 50, ramp_seconds: 0, ...body })).json();
}
/** HH:MM `minutes` from now on Sydney's clock (the simulator's zone). */
export function hhmmIn(minutes: number): string {
  return new Intl.DateTimeFormat('en-GB', { timeZone: 'Australia/Sydney', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(new Date(Date.now() + minutes * 60_000));
}
