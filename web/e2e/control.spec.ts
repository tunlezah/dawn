import { test, expect } from '@playwright/test';
import { BASE, SLEEP_DEFAULTS, config, hub, hubState, post, reset, state, waitFor } from './helpers';

test.beforeEach(async () => { await reset(); });

test('home shows the clock and quick actions', async ({ page }) => {
  await page.goto('/');
  await expect(page.getByText(/^\d{1,2}:\d{2}/).first()).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Next alarm' })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Quick actions' })).toBeVisible();
});

test('alarms: add, see it listed, skip next, delete', async ({ page }) => {
  // clean leftovers from earlier runs, then use a unique label
  for (const a of await (await fetch(BASE + '/api/alarms')).json()) {
    if (String(a.label).startsWith('PW ')) await fetch(`${BASE}/api/alarms/${a.id}`, { method: 'DELETE', headers: { 'x-dawn-client': '1' } });
  }
  const label = `PW ${Date.now().toString().slice(-6)}`;
  await page.goto('/alarms');
  await page.getByRole('button', { name: '+ Add' }).click();
  await page.getByPlaceholder('Label').fill(label);
  await page.getByRole('button', { name: 'Save' }).click();
  const labelEl = page.getByText(label, { exact: true });
  await expect(labelEl).toBeVisible();
  const row = page.locator('div.flex.items-center', { has: labelEl }).last();
  await row.getByRole('button', { name: 'skip' }).click();
  await expect(row.getByText('next skipped')).toBeVisible();
  const alarms = await (await fetch(BASE + '/api/alarms')).json();
  const mine = alarms.find((a: any) => a.label === label);
  expect(mine.skip_next).toBe(true);
  await fetch(`${BASE}/api/alarms/${mine.id}`, { method: 'DELETE', headers: { 'x-dawn-client': '1' } });
});

test('alarms and radio: a sound the clock will not play is refused with the reason, and what was typed stays', async ({ page }) => {
  const H = { 'x-dawn-client': '1' };
  const alarms = async () => (await (await fetch(BASE + '/api/alarms')).json()) as any[];
  const presets = async () => (await (await fetch(BASE + '/api/presets')).json()) as any[];
  for (const a of await alarms()) if (a.label === 'PW refused') await fetch(`${BASE}/api/alarms/${a.id}`, { method: 'DELETE', headers: H });
  for (const x of await presets()) if (String(x.source).includes('pw-stream')) await fetch(`${BASE}/api/presets/${x.id}`, { method: 'DELETE', headers: H });

  await page.goto('/alarms');
  await page.getByRole('button', { name: '+ Add' }).click();
  await page.getByPlaceholder('Label').fill('PW refused');
  await page.locator('select', { has: page.locator('option[value="__custom"]') }).selectOption('__custom');
  const source = page.getByPlaceholder('url:https://… or playlist:Name');
  await source.fill('url:file:///etc/hostname');
  await page.getByRole('button', { name: 'Save' }).click();
  await expect(page.getByRole('alert')).toContainText('cannot be played');
  await expect(source).toHaveValue('url:file:///etc/hostname'); // the editor is still open
  expect((await alarms()).some((a) => a.label === 'PW refused')).toBe(false);
  await source.fill('url:https://radio.example/pw-stream');
  await page.getByRole('button', { name: 'Save' }).click();
  await expect(page.getByText('PW refused', { exact: true })).toBeVisible();
  await expect(page.getByRole('alert')).toHaveCount(0);
  const mine = (await alarms()).find((a) => a.label === 'PW refused');
  expect(mine.source).toBe('url:https://radio.example/pw-stream');
  await fetch(`${BASE}/api/alarms/${mine.id}`, { method: 'DELETE', headers: H });

  await page.goto('/radio');
  const add = page.getByPlaceholder('Add a stream URL as a preset…');
  const addButton = page.locator('form', { has: add }).getByRole('button');
  await add.fill('udp://239.0.0.1:1234');
  await addButton.click();
  await expect(page.getByRole('alert')).toContainText('cannot be played');
  await expect(add).toHaveValue('udp://239.0.0.1:1234');
  expect((await presets()).some((x) => String(x.source).includes('239.0.0.1'))).toBe(false);
  await add.fill('https://radio.example/pw-stream');
  await addButton.click();
  await expect(add).toHaveValue('');
  await expect(page.getByRole('alert')).toHaveCount(0);
  const preset = (await presets()).find((x) => x.source === 'url:https://radio.example/pw-stream');
  expect(preset).toBeTruthy();
  await fetch(`${BASE}/api/presets/${preset.id}`, { method: 'DELETE', headers: H });
});

test('radio: stations are listed with logos and play works', async ({ page }) => {
  await page.goto('/radio');
  const svc = await (await fetch(BASE + '/api/dab/services')).json();
  if (svc.length === 0) {
    await post('/api/dab/scan');
    await waitFor((s) => !s.dab.scan.running && s.dab.services.length > 0, 60000);
  }
  await expect(page.getByText('ABC Classic')).toBeVisible();
  await page.getByRole('button', { name: /Play/ }).first().click();
  await waitFor((s) => s.now_playing.source === 'dab');
  await expect(page.getByRole('button', { name: 'Stop' }).first()).toBeVisible();
});

test('timers: starting a sleep timer while playing promotes it; cancel keeps playing', async ({ page }) => {
  await post('/api/dab/play', { sid: '1003' });
  await waitFor((s) => s.audio.active_source === 'dab');
  await page.goto('/timers');
  await page.getByRole('button', { name: /^30/ }).first().click();
  const s = await waitFor((x) => x.timers.sleep !== null);
  expect(s.audio.sources[0].priority).toBe(80);
  await page.getByRole('button', { name: 'Cancel' }).first().click();
  const t = await waitFor((x) => x.timers.sleep === null);
  expect(t.audio.active_source).toBe('dab');
});

test('settings: change the device name through the config API and see it in state', async ({ page }) => {
  await page.goto('/settings');
  await expect(page.getByRole('heading', { name: 'Settings' })).toBeVisible();
  await fetch(BASE + '/api/config', { method: 'PATCH', headers: { 'content-type': 'application/json', 'x-dawn-client': '1' }, body: JSON.stringify({ general: { name: 'Dawn (e2e)' } }) });
  await waitFor((s) => s.settings.name === 'Dawn (e2e)');
  await expect(page.locator('main')).toBeVisible();
  await fetch(BASE + '/api/config', { method: 'PATCH', headers: { 'content-type': 'application/json', 'x-dawn-client': '1' }, body: JSON.stringify({ general: { name: 'Dawn (sim)' } }) });
});

test('status: time sources and logs render', async ({ page }) => {
  await page.goto('/status');
  await expect(page.getByRole('heading', { name: 'Time' })).toBeVisible();
  await expect(page.getByText('GPS', { exact: true }).first()).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Logs' })).toBeVisible();
  await expect(page.locator('pre')).not.toContainText('Loading…', { timeout: 10000 });
});

test('diagnostics: from More; the overview, DAB live signal and plots, and the time chains', async ({ page }) => {
  await page.goto('/');
  await page.getByRole('button', { name: 'More' }).click();
  await page.getByRole('menuitem', { name: /Diagnostics/ }).click();
  await expect(page.getByRole('heading', { name: 'Diagnostics' })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Areas' })).toBeVisible();
  await page.getByRole('tab', { name: /DAB radio/ }).click();
  await expect(page.getByText('Signal-to-noise', { exact: true })).toBeVisible();
  await expect(page.getByText('ABC Sydney').first()).toBeVisible();
  const spectrum = page.locator('figure', { hasText: 'Spectrum' }).first();
  await expect(spectrum.locator('svg')).toBeVisible();
  // every chart has a table view
  await spectrum.getByRole('button', { name: 'Table' }).click();
  await expect(spectrum.locator('table')).toBeVisible();
  await page.getByRole('tab', { name: /Time sync/ }).click();
  for (const chain of ['GPS → chrony', 'DAB → chrony', 'Network → chrony']) await expect(page.getByText(chain, { exact: true })).toBeVisible();
  await page.getByRole('tab', { name: /GPS/ }).click();
  await expect(page.locator('figure', { hasText: 'Where they are' }).locator('svg')).toBeVisible();
});

test('diagnostics: no GPS module is "not fitted", never a problem; plugged in, unplugged (missing) and forgotten', async ({ page }) => {
  test.setTimeout(90_000);
  const gpsProblem = (s: any) => s.diagnostics.problems.some((p: any) => p.id.startsWith('gps.') || p.id.startsWith('time.gps'));
  try {
    // no module, and none remembered: "not fitted"
    await hub({ gps_present: false });
    // Forget is offered once the module shows as gone (as the Settings button is): not while it still reads present
    await waitFor((s) => s.time_sources.gps.presence !== 'present', 20_000);
    await post('/api/diag/action/gps.forget');
    await waitFor((s) => s.time_sources.gps.presence === 'absent', 20_000);
    await post('/api/diag/run');
    expect(gpsProblem(await state())).toBe(false);
    await page.goto('/diagnostics');
    await page.getByRole('tab', { name: /GPS/ }).click();
    await expect(page.getByText('No GPS module fitted').first()).toBeVisible();
    await expect(page.locator('[data-check="gps.receiver"]').getByRole('img', { name: 'Not fitted' })).toBeVisible();
    await page.goto('/settings');
    await expect(page.getByTestId('settings-gps-chip')).toHaveText('No GPS module');
    await expect(page.getByText('No GPS module detected. Plug one in and it appears here.')).toBeVisible();
    // plugged in: present, and the switches appear
    await hub({ gps_present: true });
    await waitFor((s) => s.time_sources.gps.presence === 'present', 20_000);
    await expect(page.getByText('Use GPS for time and location')).toBeVisible();
    // unplugged: a module that was there and has gone is a warning, with Forget
    await hub({ gps_present: false });
    await waitFor((s) => s.time_sources.gps.presence === 'missing', 20_000);
    await expect(page.getByTestId('settings-gps-chip')).toHaveText('Missing');
    await post('/api/diag/run');
    const s = await state();
    expect(s.diagnostics.problems.some((p: any) => p.id === 'gps.receiver')).toBe(true);
    await page.goto('/diagnostics');
    await page.getByRole('tab', { name: /GPS/ }).click();
    await expect(page.locator('[data-check="gps.receiver"]').getByRole('img', { name: 'Warning' })).toBeVisible();
    await page.getByRole('button', { name: 'Forget the GPS module' }).first().click();
    await waitFor((x) => x.time_sources.gps.presence === 'absent', 10_000);
  } finally {
    await hub({ gps_present: true });
  }
  await waitFor((s) => s.time_sources.gps.presence === 'present', 20_000);
  // a receiver just plugged in has not sent its first satellite report yet: give it a few seconds
  await expect.poll(async () => { await post('/api/diag/run'); return gpsProblem(await state()); }, { timeout: 20_000, intervals: [2000] }).toBe(false);
});

test('diagnostics: a decoder that answers but decodes nothing is restarted by itself', async ({ page }) => {
  test.setTimeout(120_000);
  const repairs = async () => {
    const ev = await (await fetch(BASE + '/api/events?limit=500')).json();
    return ev.filter((e: any) => e.kind === 'supervisor_repair' && String(e.reason).includes('no sync')).length;
  };
  const before = await repairs();  // the simulator's database outlives a run
  try {
    await hub({ dab_zombie: true });  // welle answers, the stick delivers nothing: no sync
    // no_sync_restart_s is 20 s in the simulator (180 s on a Pi); the supervisor checks every 15 s
    await expect.poll(repairs, { timeout: 90_000, intervals: [1000] }).toBeGreaterThan(before);
    await post('/api/diag/run');
    await page.goto('/diagnostics');
    await page.getByRole('tab', { name: /System/ }).click();
    await expect(page.locator('[data-check="system.supervisor"]')).toContainText('DAB decoder');
  } finally {
    await hub({ dab_zombie: false });
  }
  await waitFor((s) => s.dab.sync, 30_000);
});

test('cool mode: idle, the radio is paused; Radio on brings it back and plays; nothing is a fault', async ({ page }) => {
  test.setTimeout(150_000);
  const svc = await (await fetch(BASE + '/api/dab/services')).json();
  expect(svc.length).toBeGreaterThan(0);
  try {
    // idle_after_s at its minimum (30 s); no page is open meanwhile: an open control UI counts as someone using the clock
    await config({ power: { cool_mode: 'on', idle_after_s: 30 } });
    const cool = await waitFor((s) => s.power.cool && s.dab.paused === 'cool mode', 90_000);
    expect(cool.display.cool).toBe(true);
    expect(cool.dab.sdr_present).toBe(true);  // a paused decoder is not a missing stick
    await post('/api/diag/run');
    const s1 = await state();
    expect(s1.diagnostics.problems.some((p: any) => p.id.startsWith('dab.') || p.id === 'time.dab.source')).toBe(false);
    await page.goto('/display');
    await expect(page.getByTestId('cool-state')).toHaveText('cool');
    // "Radio on": the station plays, the decoder comes back by itself, cool mode ends (something is playing)
    await post('/api/audio/play', { source: `dab:${svc[0].sid}` });
    await waitFor((s) => s.dab.paused === null && !s.power.cool, 20_000);
    await waitFor((s) => s.now_playing.source === 'dab' && s.dab.sync, 30_000);
  } finally {
    await post('/api/audio/standby');
    await config({ power: { cool_mode: 'off', idle_after_s: 300 } });
  }
  await waitFor((s) => s.dab.paused === null, 20_000);
});

test('display: sleep mode can be turned on, sent to sleep and woken from the web', async ({ page }) => {
  try {
    await page.goto('/display');
    await page.getByRole('switch', { name: 'Use sleep mode' }).click();
    await waitFor((s) => s.display.sleep_enabled);
    await expect(page.getByTestId('sleep-next')).toContainText('Next sleep');
    await page.getByRole('button', { name: 'Sleep now' }).click();
    await waitFor((s) => s.display.sleep && s.face.mode === 'sleep');
    await expect(page.getByTestId('sleep-status')).toContainText('asleep');
    await page.getByRole('button', { name: 'Wake now' }).click();
    await waitFor((s) => !s.display.sleep);
    await expect(page.getByTestId('sleep-status')).toContainText('awake');
  } finally {
    await post('/api/display/sleep', { on: false });
    await config({ display: { sleep: SLEEP_DEFAULTS } });
  }
});

test('status: the GPS receiver LED is off by default, "on" brings it back, a replug is dark again, a NAK is shown', async ({ page }) => {
  test.setTimeout(150_000);
  const hubLed = async () => (await hubState()).gps_led;
  const replug = async () => {
    // out long enough for gpsd (and Dawn) to see it go, as any real unplug is
    await hub({ gps_present: false });
    await waitFor((s) => ['absent', 'pending'].includes(s.time_sources.gps.led.result), 10_000);
    await hub({ gps_present: true });
  };
  try {
    await config({ time_sources: { gps: { timepulse_led: 'off' } } });
    await replug(); // from the receiver's factory setting, so its own is kept for "on"
    await expect.poll(hubLed, { timeout: 30_000 }).toBe('dark');
    await waitFor((s) => s.time_sources.gps.led.result === 'applied' && s.time_sources.gps.led.led === 'dark', 20_000);
    await page.goto('/status');
    const row = page.getByTestId('status-gps-led');
    await expect(row).toHaveAttribute('data-result', 'applied');
    await expect(row).toContainText('Off');
    await expect(page.getByText(/time pulse disabled|time pulse is disabled/).first()).toBeVisible();
    // time sync untouched: the GPS still has its fix and still feeds chrony
    let s = await state();
    expect(s.time_sources.gps.fix).toBeGreaterThanOrEqual(2);

    // on: the receiver's own setting back, without restarting anything
    await config({ time_sources: { gps: { timepulse_led: 'on' } } });
    await expect.poll(hubLed, { timeout: 20_000 }).toBe('blinking');
    await expect(row).toContainText('On (restored)');

    // off again, then a replug: blinking from its factory setting, dark again within 30 s
    await config({ time_sources: { gps: { timepulse_led: 'off' } } });
    await expect.poll(hubLed, { timeout: 20_000 }).toBe('dark');
    await replug();
    await expect.poll(hubLed, { timeout: 5_000 }).toBe('blinking');
    const t0 = Date.now();
    await expect.poll(hubLed, { timeout: 30_000 }).toBe('dark');
    expect(Date.now() - t0).toBeLessThan(30_000);
    s = await state();
    expect(s.time_sources.gps.presence).toBe('present');

    // a receiver that refuses CFG-TP5: shown as refused, the LED left as it was
    await hub({ gps_tp5_nak: true });
    await replug();
    await waitFor((x) => x.time_sources.gps.led.result === 'nak', 30_000);
    await expect(row).toHaveAttribute('data-result', 'nak');
    await expect(row).toContainText('Refused (NAK)');
    expect(await hubLed()).toBe('blinking');
  } finally {
    await hub({ gps_tp5_nak: false });
    await config({ time_sources: { gps: { timepulse_led: 'off' } } });
    await replug(); // a new receiver: applied at once, not after the NAK backoff
    await waitFor((x) => x.time_sources.gps.led.result === 'applied', 30_000);
  }
});
