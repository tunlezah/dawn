// Alarm management on the face (src/face/alarms/), against the simulator: by touch, by the encoder (through core, as on
// the clock), in step with the web page, and safe when the two edit at once or core goes away.
import { test, expect, type Page } from '@playwright/test';
import { BASE, addAlarm, alarms, config, hhmmIn, post, putBack, reset, setAside, state, waitFor } from './helpers';

let saved: any[] = [];
test.beforeEach(async () => { await reset(); saved = await setAside(); });
test.afterEach(async () => { await post('/api/face/alarms', { open: false }); await putBack(saved); });

const manager = (page: Page) => page.getByTestId('alarm-manager');
const row = (page: Page, label: string) => page.getByTestId('am-row').filter({ hasText: label });

async function openFromMenu(page: Page) {
  await page.locator('.face-root').tap();
  await expect(page.locator('.face-menu')).toBeVisible();
  await page.getByTestId('menu-alarms').tap();
  await waitFor((s) => s.face.alarms_open && !s.face.menu_open);
  await expect(manager(page)).toBeVisible();
}

/** The encoder as the GPIO sends it: through core, which hands it to the face while alarm management is open. */
async function knob(page: Page, ...events: string[]) {
  for (const e of events) {
    await post('/api/input', { event: e });
    await page.waitForTimeout(120);
  }
}

test('the Alarms tile opens alarm management; an empty clock offers to add one; Back puts the clock back', async ({ page }) => {
  await page.goto('/face');
  await page.locator('.face-root').tap();
  await expect(page.getByTestId('menu-alarms')).toContainText('none set');
  await page.getByTestId('menu-alarms').tap();
  await expect(page.getByTestId('am-empty')).toContainText('No alarms yet');
  await expect(page.getByRole('button', { name: 'Add alarm' })).toBeVisible();
  // the face underneath has not changed: Back shows the clock as it was
  await page.getByRole('button', { name: 'Back to the clock' }).tap();
  await expect(manager(page)).toHaveCount(0);
  const s = await waitFor((x) => !x.face.alarms_open);
  expect(s.face.mode).toBe('standby');
  await expect(page.locator('.f-ambient-clock')).toBeVisible();
});

test('add an alarm by touch: time, days, sound, volume, label, snooze; saved in core and listed', async ({ page }) => {
  await page.goto('/face');
  await openFromMenu(page);
  await page.getByRole('button', { name: 'Add alarm' }).tap();
  await expect(page.getByTestId('am-editor')).toBeVisible();
  await page.getByRole('button', { name: 'Hour up' }).tap();
  await page.getByRole('button', { name: 'Hour up' }).tap();
  await page.getByRole('button', { name: 'Minute down' }).tap();
  await expect(page.getByTestId('am-hour')).toHaveText('08');
  await expect(page.getByTestId('am-minute')).toHaveText('29');
  await page.getByRole('button', { name: 'Sat', exact: true }).tap(); // weekdays + Saturday
  await expect(page.getByTestId('am-repeat-text')).toHaveText('Mon Tue Wed Thu Fri Sat');
  // sound
  await page.getByRole('button', { name: /Sound/ }).tap();
  await page.getByRole('option', { name: /Birds/ }).tap();
  await page.getByRole('button', { name: 'Volume more' }).tap();
  await page.getByRole('button', { name: 'Done' }).tap();
  // label: the default is replaced by what is typed
  await page.getByRole('button', { name: /Label/ }).tap();
  for (const k of ['e', '2', 'e']) {
    if (k === '2') { await page.getByRole('button', { name: '123' }).tap(); await page.getByRole('button', { name: '2', exact: true }).tap(); await page.getByRole('button', { name: 'ABC' }).tap(); }
    else await page.getByRole('button', { name: k, exact: true }).tap();
  }
  await expect(page.getByTestId('am-label-field')).toHaveText('E2e');
  await page.getByRole('button', { name: 'Done' }).tap();
  // snooze, under More
  await page.getByRole('button', { name: /More/ }).tap();
  await page.getByRole('button', { name: 'Snooze more' }).tap();
  await page.getByRole('button', { name: 'Done' }).tap();
  await page.getByRole('button', { name: 'Save', exact: true }).tap();
  await expect(page.getByTestId('am-toast')).toContainText('Alarm saved');
  await expect(page.getByTestId('am-overview')).toBeVisible();
  const list = await alarms();
  expect(list).toHaveLength(1);
  expect(list[0]).toMatchObject({ time: '08:29', repeat: 'custom', days: [0, 1, 2, 3, 4, 5], source: 'chime:birds', volume: 75, label: 'E2e', snooze_minutes: 10, enabled: true });
  await expect(row(page, 'E2e')).toContainText('08:29');
  await expect(page.getByTestId('am-next')).toContainText('Next');
});

test('edit an alarm: the same editor, filled in; the same alarm changes, the rest of it is kept', async ({ page }) => {
  const a = await addAlarm({ label: 'Keep me', time: '07:10', repeat: 'weekends', source: 'chime:rising_synth', volume: 33, snooze_minutes: 12,
    light_wake: true, light_wake_minutes: 20, skip_public_holidays: true, holiday_region: 'VIC', max_ring_minutes: 30, fallback_after_s: 30 });
  await page.goto('/face');
  await openFromMenu(page);
  await row(page, 'Keep me').getByRole('button', { name: /Edit Keep me/ }).tap();
  await expect(page.getByTestId('am-hour')).toHaveText('07');
  await expect(page.getByTestId('am-minute')).toHaveText('10');
  await expect(page.getByTestId('am-repeat-text')).toHaveText('Weekends');
  await page.getByRole('button', { name: 'Minute up' }).tap();
  await page.getByRole('button', { name: 'Weekdays' }).tap();
  await page.getByRole('button', { name: 'Save', exact: true }).tap();
  await expect(page.getByTestId('am-toast')).toContainText('Alarm saved');
  const list = await alarms();
  expect(list).toHaveLength(1);
  expect(list[0]).toMatchObject({ id: a.id, time: '07:11', repeat: 'weekdays', label: 'Keep me', source: 'chime:rising_synth', volume: 33, snooze_minutes: 12,
    light_wake: true, light_wake_minutes: 20, skip_public_holidays: true, holiday_region: 'VIC', max_ring_minutes: 30, fallback_after_s: 30 });
});

test('switch alarms off and on from the list; the next alarm follows at once', async ({ page }) => {
  const soon = await addAlarm({ label: 'Sooner', time: hhmmIn(90), repeat: 'daily' });
  const later = await addAlarm({ label: 'Later', time: hhmmIn(240), repeat: 'daily' });
  await page.goto('/face');
  await openFromMenu(page);
  await expect(row(page, 'Sooner').getByTestId('am-next-badge')).toBeVisible();
  await row(page, 'Sooner').getByRole('switch').tap();
  let s = await waitFor((x) => x.alarms.items.find((i: any) => i.id === soon.id)?.enabled === false);
  expect(s.alarms.next.id).toBe(later.id);
  await expect(row(page, 'Later').getByTestId('am-next-badge')).toBeVisible();
  await expect(row(page, 'Sooner')).toHaveClass(/off/);
  await expect(row(page, 'Sooner').getByRole('switch')).toHaveAttribute('aria-checked', 'false');
  // a disabled alarm is kept, not deleted
  expect((await alarms()).map((x) => x.id).sort()).toEqual([soon.id, later.id].sort());
  await row(page, 'Sooner').getByRole('switch').tap();
  s = await waitFor((x) => x.alarms.items.find((i: any) => i.id === soon.id)?.enabled === true);
  expect(s.alarms.next.id).toBe(soon.id);
  await expect(row(page, 'Sooner').getByTestId('am-next-badge')).toBeVisible();
  // the menu tile counts the ones that are on
  await page.getByRole('button', { name: 'Back to the clock' }).tap();
  await page.locator('.face-root').tap();
  await expect(page.getByTestId('menu-alarms')).toContainText('2 on');
});

test('delete asks first: Cancel keeps it, Delete removes it (from the list and from the editor)', async ({ page }) => {
  const a = await addAlarm({ label: 'Doomed', time: '05:05' });
  const b = await addAlarm({ label: 'Also doomed', time: '05:45' });
  await page.goto('/face');
  await openFromMenu(page);
  await row(page, 'Doomed').first().getByRole('button', { name: /Delete Doomed/ }).tap();
  const dialog = page.getByTestId('am-confirm-delete');
  await expect(dialog).toContainText('Delete the 05:05 alarm?');
  await dialog.getByRole('button', { name: 'Cancel' }).tap();
  await expect(dialog).toHaveCount(0);
  expect((await alarms()).length).toBe(2);
  await row(page, 'Doomed').first().getByRole('button', { name: /Delete Doomed/ }).tap();
  await page.getByTestId('am-confirm-delete').getByRole('button', { name: 'Delete' }).tap();
  await expect(page.getByTestId('am-toast')).toContainText('Alarm deleted');
  expect((await fetch(`${BASE}/api/alarms/${a.id}`)).status).toBe(404);
  // from the editor: More → Delete this alarm → confirm
  await row(page, 'Also doomed').getByRole('button', { name: /Edit Also doomed/ }).tap();
  await page.getByRole('button', { name: /More/ }).tap();
  await page.getByRole('button', { name: 'Delete this alarm' }).tap();
  await expect(page.getByTestId('am-confirm-delete')).toContainText('05:45');
  await page.getByTestId('am-confirm-delete').getByRole('button', { name: 'Delete' }).tap();
  await expect(page.getByTestId('am-empty')).toBeVisible();
  expect((await fetch(`${BASE}/api/alarms/${b.id}`)).status).toBe(404);
});

test('Cancel with changes asks before dropping them; an invalid alarm is not saved', async ({ page }) => {
  await page.goto('/face');
  await openFromMenu(page);
  await page.getByRole('button', { name: 'Add alarm' }).tap();
  await page.getByRole('button', { name: 'Hour up' }).tap();
  await page.getByRole('button', { name: 'Cancel' }).tap();
  const d = page.getByTestId('am-confirm-discard');
  await d.getByRole('button', { name: 'Keep editing' }).tap();
  await expect(page.getByTestId('am-hour')).toHaveText('07');
  await page.getByRole('button', { name: 'Cancel' }).tap();
  await page.getByTestId('am-confirm-discard').getByRole('button', { name: 'Discard' }).tap();
  await expect(page.getByTestId('am-empty')).toBeVisible();
  expect(await alarms()).toEqual([]);
  // an alarm saved elsewhere as "custom" with no day never rings: the face will not save it like that
  const bad = await addAlarm({ label: 'No days', repeat: 'custom', days: [] });
  await page.getByRole('button', { name: /Edit No days/ }).tap();
  await page.getByRole('button', { name: 'Save', exact: true }).tap();
  await expect(page.getByTestId('am-toast')).toContainText('Pick at least one day, or Once');
  await expect(page.getByTestId('am-editor')).toBeVisible();
  expect((await alarms())[0].version).toBe(bad.version);
  await page.getByRole('button', { name: 'Once' }).tap();
  await page.getByRole('button', { name: 'Save', exact: true }).tap();
  await expect(page.getByTestId('am-overview')).toBeVisible();
  expect((await alarms())[0].repeat).toBe('once');
});

test('the web page and the face edit the same alarms, each seeing the other at once', async ({ page, browser }) => {
  await page.goto('/face');
  await openFromMenu(page);
  await page.getByRole('button', { name: 'Add alarm' }).tap();
  await page.getByRole('button', { name: 'Minute up' }).tap();
  await page.getByRole('button', { name: 'Save', exact: true }).tap();
  await expect(row(page, 'Alarm')).toContainText('06:31');
  // the control UI on a phone shows it, identical
  const phone = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
  const web = await phone.newPage();
  await web.goto(`${BASE}/alarms`);
  await expect(web.getByText('06:31', { exact: true })).toBeVisible();
  // edited on the web page: the face's list follows without a touch
  await web.getByText('06:31', { exact: true }).click();
  await web.getByPlaceholder('Label').fill('Edited on the web');
  await web.getByRole('button', { name: 'Save' }).click();
  await expect(row(page, 'Edited on the web')).toBeVisible();
  // switched off on the face: the web page's switch follows
  await row(page, 'Edited on the web').getByRole('switch').tap();
  await expect(web.getByRole('switch', { name: /Edited on the web/ })).toHaveAttribute('aria-checked', 'false');
  await phone.close();
});

test('changed elsewhere while open on the face: shown, and the face asks before replacing it', async ({ page }) => {
  const a = await addAlarm({ label: 'Shared', time: '06:00' });
  await page.goto('/face');
  await openFromMenu(page);
  await row(page, 'Shared').getByRole('button', { name: /Edit Shared/ }).tap();
  await page.getByRole('button', { name: 'Hour up' }).tap(); // the face's edit: 07:00
  // meanwhile on the web page: 06:15
  await fetch(`${BASE}/api/alarms/${a.id}`, { method: 'PUT', headers: { 'content-type': 'application/json', 'x-dawn-client': '1' },
    body: JSON.stringify({ label: 'Shared', time: '06:15', repeat: 'weekdays', source: 'chime:gentle_bell', volume: 50, ramp_seconds: 0 }) });
  await expect(page.getByTestId('am-stale')).toContainText('changed on another device');
  await page.getByRole('button', { name: 'Save', exact: true }).tap();
  const c = page.getByTestId('am-conflict');
  await expect(c).toContainText('time now 06:15');
  expect((await alarms())[0].time).toBe('06:15'); // nothing was overwritten
  await c.getByRole('button', { name: 'Use theirs' }).tap();
  await expect(page.getByTestId('am-minute')).toHaveText('15');
  await expect(page.getByTestId('am-stale')).toHaveCount(0);
  // changed again, and this time "keep mine"
  await page.getByRole('button', { name: 'Hour up' }).tap(); // 07:15
  await post(`/api/alarms/${a.id}/skip-next`, { skip: true });
  await page.getByRole('button', { name: 'Save', exact: true }).tap();
  await page.getByTestId('am-conflict').getByRole('button', { name: 'Keep mine' }).tap();
  await expect(page.getByTestId('am-overview')).toBeVisible();
  const list = await alarms();
  expect(list).toHaveLength(1);
  expect(list[0]).toMatchObject({ id: a.id, time: '07:15' });
  // deleted elsewhere while open: saved as a new alarm only if asked
  await row(page, 'Shared').getByRole('button', { name: /Edit Shared/ }).tap();
  await expect(page.getByTestId('am-editor')).toBeVisible(); // it is open, not still being read: deleted before that is "could not load"
  await fetch(`${BASE}/api/alarms/${a.id}`, { method: 'DELETE', headers: { 'x-dawn-client': '1' } });
  await expect(page.getByTestId('am-stale')).toContainText('deleted on another device');
  await page.getByRole('button', { name: 'Save', exact: true }).tap();
  await page.getByTestId('am-gone').getByRole('button', { name: 'Save as new' }).tap();
  await expect(page.getByTestId('am-overview')).toBeVisible();
  const after = await alarms();
  expect(after).toHaveLength(1); // (SQLite may give it the old id again: If-Match is what tells the two apart)
  expect(after[0]).toMatchObject({ time: '07:15', label: 'Shared' });
});

test('the encoder: through the list into the editor, set the time, save, and back to the clock', async ({ page }) => {
  await page.goto('/face');
  await openFromMenu(page);
  const vol = (await state()).audio.volume;
  // the first turn shows the highlight (on Add alarm); a push presses it
  await knob(page, 'encoder_cw');
  await expect(page.locator('[data-nav-focus]')).toHaveText(/Add alarm/);
  await knob(page, 'encoder_push');
  await expect(page.getByTestId('am-editor')).toBeVisible();
  // a new screen: the hour is highlighted at once; push to set it, turn, push to keep it and move on to the minute
  await expect(page.locator('[data-nav-focus]')).toHaveAttribute('data-testid', 'am-hour');
  await knob(page, 'encoder_push', 'encoder_cw', 'encoder_cw', 'encoder_cw');
  await expect(page.getByTestId('am-hour')).toHaveText('09');
  await knob(page, 'encoder_push');
  await expect(page.locator('[data-nav-focus]')).toHaveAttribute('data-testid', 'am-minute');
  await knob(page, 'encoder_push', 'encoder_ccw', 'encoder_ccw');
  await expect(page.getByTestId('am-minute')).toHaveText('28');
  // a hold while setting a value puts it back as it was
  await knob(page, 'encoder_long');
  await expect(page.getByTestId('am-minute')).toHaveText('30');
  await knob(page, 'encoder_push', 'encoder_ccw', 'encoder_push'); // 29, kept
  await expect(page.getByTestId('am-minute')).toHaveText('29');
  // turn on to Save and press it
  for (let i = 0; i < 30 && !/Save/.test((await page.locator('[data-nav-focus]').textContent()) ?? ''); i++) await knob(page, 'encoder_cw');
  await knob(page, 'encoder_push');
  await expect(page.getByTestId('am-overview')).toBeVisible();
  expect((await alarms())[0]).toMatchObject({ time: '09:29', repeat: 'weekdays' });
  // the knob never touched the volume, and a hold goes back: to the clock
  expect((await state()).audio.volume).toBe(vol);
  await knob(page, 'encoder_long');
  await waitFor((s) => !s.face.alarms_open);
  await expect(manager(page)).toHaveCount(0);
  // closed: the knob is the volume again
  await post('/api/input', { event: 'encoder_cw' });
  await waitFor((s) => s.audio.volume !== vol);
  await fetch(`${BASE}/api/audio/volume`, { method: 'PUT', headers: { 'content-type': 'application/json', 'x-dawn-client': '1' }, body: JSON.stringify({ volume: vol }) });
});

test('the encoder switches an alarm off and deletes one, with the dialog on the knob too', async ({ page }) => {
  const a = await addAlarm({ label: 'Knob', time: '05:30' });
  await page.goto('/face');
  await openFromMenu(page);
  await knob(page, 'encoder_cw'); // the first row
  await expect(page.locator('[data-nav-focus]')).toHaveAttribute('aria-label', /Edit Knob/);
  await knob(page, 'encoder_cw', 'encoder_cw'); // its delete, then its switch
  await expect(page.locator('[data-nav-focus]')).toHaveAttribute('role', 'switch');
  await knob(page, 'encoder_push');
  await waitFor((s) => s.alarms.items.find((i: any) => i.id === a.id)?.enabled === false);
  await knob(page, 'encoder_ccw', 'encoder_push'); // delete: the dialog, highlighted on Cancel
  await expect(page.getByTestId('am-confirm-delete')).toBeVisible();
  await expect(page.locator('[data-nav-focus]')).toHaveText('Cancel');
  await knob(page, 'encoder_cw', 'encoder_push');
  await expect(page.getByTestId('am-empty')).toBeVisible();
  expect(await alarms()).toEqual([]);
});

test('a ring takes over alarm management, the knob snoozes it, and the edit is still there afterwards', async ({ page }) => {
  await page.goto('/face');
  await openFromMenu(page);
  await page.getByRole('button', { name: 'Add alarm' }).tap();
  await page.getByRole('button', { name: 'Hour up' }).tap();
  await page.getByRole('button', { name: 'Hour up' }).tap();
  // the Sound page's Test rings the alarm as it is set so far: the ring takes the screen
  await page.getByRole('button', { name: /Sound/ }).tap();
  await page.getByRole('button', { name: 'Test' }).tap();
  await waitFor((s) => s.face.mode === 'ringing');
  await expect(page.locator('.f-ring')).toContainText('Alarm (test)');
  await expect(manager(page)).toBeHidden();
  await post('/api/input', { event: 'encoder_push' }); // snooze, as ever
  await waitFor((s) => s.alarms.ringing?.snoozed_until);
  await post('/api/input', { event: 'button_short' }); // stop
  await waitFor((s) => s.alarms.ringing === null && s.face.alarms_open);
  await expect(page.getByTestId('am-sound')).toBeVisible();
  await page.getByRole('button', { name: 'Done' }).tap();
  await expect(page.getByTestId('am-hour')).toHaveText('08');
  expect(await alarms()).toEqual([]); // nothing was saved by any of it
});

test('core goes quiet: the face says so, nothing can be saved, and the list catches up when it is back', async ({ page }) => {
  const a = await addAlarm({ label: 'Before', time: '06:00' });
  let blocked = false;
  const sockets: { close: () => Promise<void> }[] = [];
  await page.routeWebSocket(/\/ws$/, (ws) => {
    if (blocked) { ws.close(); return; }
    ws.connectToServer();
    sockets.push(ws);
  });
  await page.goto('/face');
  await openFromMenu(page);
  await expect(row(page, 'Before')).toBeVisible();
  blocked = true;
  for (const ws of sockets) await ws.close();
  await expect(page.getByTestId('am-offline')).toContainText('Not connected to Dawn');
  await expect(row(page, 'Before').getByRole('switch')).toBeDisabled();
  // changed elsewhere while the face could not hear
  await fetch(`${BASE}/api/alarms/${a.id}`, { method: 'PUT', headers: { 'content-type': 'application/json', 'x-dawn-client': '1' },
    body: JSON.stringify({ label: 'After', time: '06:20', repeat: 'weekdays', source: 'chime:gentle_bell', volume: 50, ramp_seconds: 0 }) });
  blocked = false;
  await page.getByRole('button', { name: 'Retry' }).tap();
  await expect(page.getByTestId('am-offline')).toHaveCount(0);
  await expect(row(page, 'After')).toContainText('06:20');
  await expect(row(page, 'Before')).toHaveCount(0);
});

test('12-hour clock: am / pm in the list and the editor', async ({ page }) => {
  await config({ display: { clock_24h: false } });
  try {
    await addAlarm({ label: 'Evening', time: '19:45' });
    await page.goto('/face');
    await openFromMenu(page);
    await expect(row(page, 'Evening')).toContainText('7:45pm');
    await row(page, 'Evening').getByRole('button', { name: /Edit Evening/ }).tap();
    await expect(page.getByTestId('am-hour')).toHaveText('7');
    await page.getByRole('button', { name: 'AM', exact: true }).tap();
    await page.getByRole('button', { name: 'Save', exact: true }).tap();
    await expect(page.getByTestId('am-overview')).toBeVisible();
    expect((await alarms())[0].time).toBe('07:45');
  } finally {
    await config({ display: { clock_24h: true } });
  }
});
