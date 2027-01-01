// Exercise actual video playback and subtitle controls without a running server.
const { chromium } = require('playwright');
const { execFileSync } = require('node:child_process');
const assert = require('node:assert/strict');
const path = require('node:path');
const video = execFileSync('ffmpeg', ['-loglevel', 'error', '-f', 'lavfi', '-i', 'color=black:s=160x90:r=2:d=60',
  '-c:v', 'libvpx-vp9', '-f', 'webm', '-']);

async function check(browser, width, tv) {
  const page = await browser.newPage({ viewport: { width, height: 720 } });
  page.setDefaultTimeout(6000);
  const errors = [], recovery = [];
  let disconnect = false;
  page.on('pageerror', e => errors.push(e.message));
  await page.route('**/*', route => {
    const url = new URL(route.request().url()).pathname;
    const json = data => route.fulfill({ json: data });
    switch (url) {
      case '/api/session': return json({ user: { id: 1, username: 'Alex', role: 'member' } });
      case '/api/media/1': return json({ key: 'tt1234567', title: 'Film', duration: 60, now: Date.now() / 1000,
        markers: {}, languages: ['en'], subtitles: [{ ref: 'one', lang: 'en', forced: false },
          { ref: 'e45', lang: 'tr', forced: false, source: 'video' }], names: { en: 'English', tr: 'Turkish' }, delays: {} });
      case '/api/media/1/subtitles/one': return json({ cues: [[0, 60, 'Hello']] });
      case '/api/media/1/subtitles/e45': return json({ cues: [[0, 60, 'Merhaba']] });
      case '/api/play':
        if (disconnect) {
          recovery.push(route.request().postDataJSON().position);
          if (recovery.length === 1) return route.abort('internetdisconnected');
          if (recovery.length === 2) return route.fulfill({ status: 503 });
          disconnect = false;
        }
        return json({ id: 'test', audios: [], mode: 'direct', offset: 0, url: '/video' });
      case '/video': return route.fulfill({ contentType: 'video/webm', body: video });
      default:
        if (url.startsWith('/api/')) return json({});
        return route.fulfill({ path: path.join(__dirname, '../kopyo/static', url === '/' ?
          (tv ? 'tv.html' : 'index.html') : path.basename(url)) });
    }
  });
  await page.goto('https://kopyo.test/#/play/1');
  const cue = page.locator('.cues span');
  await cue.waitFor();
  const open = () => page.locator('[aria-label="Subtitles"]').first().click();
  await open();
  for (const [name, value] of [['Font', 'Serif'], ['Text color', 'Yellow'], ['Background', 'Blue'], ['Position', 'Top']]) {
    const field = page.locator('.menu').getByLabel(name, { exact: true });
    if (tv) {
      await field.press('Enter');
      const option = page.locator('dialog[open] .opt').getByText(value, { exact: true });
      await option.locator('..').press('Enter');
      assert.equal(await field.inputValue(), value);
    } else await field.selectOption(value);
  }
  for (const name of ['Bold', 'Italic', 'Outline', 'Shadow']) await page.getByText(name, { exact: true }).click();
  await page.getByLabel('Opacity: less').click();
  const style = () => cue.evaluate(el => {
    const s = getComputedStyle(el);
    return [s.fontFamily, s.color, s.backgroundColor, s.fontWeight, s.fontStyle, s.textShadow.split('rgb(').length - 1,
      el.getBoundingClientRect().top < 200];
  });
  const expected = ['serif', 'rgb(255, 255, 0)', 'rgba(0, 0, 255, 0.6)', '700', 'italic', 5, true];
  assert.deepEqual(await style(), expected);
  await page.reload();
  await cue.waitFor();
  assert.deepEqual(await style(), expected);
  await open();
  await page.getByText('Reset appearance').click();
  assert.equal((await style())[5], 0);
  assert.equal((await style())[6], false);
  await page.locator('.fetch select').selectOption('tr');
  await page.locator('.fetch button').click();
  await page.locator('.cues span', { hasText: 'Merhaba' }).waitFor();
  if (tv) {
    await page.locator('video').evaluate(v => { v.currentTime = 24; });
    await page.waitForFunction(() => document.querySelector('video').currentTime >= 24);
    disconnect = true;
    await page.locator('video').evaluate(v => v.dispatchEvent(new Event('error')));
    await page.waitForResponse(r => r.url().endsWith('/api/play') && r.ok());
    await page.waitForFunction(() => {
      const v = document.querySelector('video');
      return !v.paused && v.currentTime > 25 && document.querySelector('.oops').hidden;
    });
    assert.ok(recovery[0] >= 24);
    assert.deepEqual(recovery, Array(3).fill(recovery[0]));
    await page.locator('.cues span', { hasText: 'Merhaba' }).waitFor();
  }
  assert.deepEqual(errors, []);
  await page.close();
}

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM, args: ['--autoplay-policy=no-user-gesture-required'] });
  try {
    for (const width of [390, 1280, 1920]) {
      await check(browser, width, width === 1920);
      console.log('Passed', width);
    }
  } finally { await browser.close(); }
})();
