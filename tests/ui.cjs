// Run with Playwright installed. Requests stay in Chromium, including the simulated proxy sign-in.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const path = require('node:path');

async function check(browser, width, tv) {
  const page = await browser.newPage({ viewport: { width, height: 720 } });
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  let proxy = false, starts = 0, caps;
  let activity = 'ADM · Searching for Turkish dub · The Further Mis-Adventures of Cliff Booth';
  const titles = q => Array.from({ length: 60 }, (_, i) => ({
    key: 'l' + i, title: q + ' ' + i, kind: 'movie', shelves: [],
  }));
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    const json = data => route.fulfill({ json: data });
    switch (url.pathname) {
      case '/api/adm/activity': return json([{ id: 'old', text: 'Old', finished: true }, { id: 'job', text: activity }]);
      case '/api/session': return json({ user: { id: 1, username: 'Alex', role: 'member' } });
      case '/api/discover': return json({ titles: titles('Popular'), next: null, genres: ['Comedy'] });
      case '/api/search': return json({ titles: titles(url.searchParams.get('q')) });
      case '/api/library': return json({ titles: titles('Movie'), shelves: {} });
      case '/api/media/1': return json({ key: 'l1', title: 'Film', duration: 600, now: Date.now() / 1000,
        markers: {}, languages: [], subtitles: [], names: {} });
      case '/api/titles/l1': return json({ position: 123 });
      case '/api/play':
        caps = route.request().postDataJSON().caps;
        starts++;
        return route.fulfill({ status: 503, json: { detail: 'Test stream unavailable' } });
      case '/api/logout':
        proxy = true;
        return route.fulfill({ contentType: 'text/html', body: '<title>Sign in</title>' });
      default:
        if (url.pathname.startsWith('/api/')) return route.abort();
        return route.fulfill({ path: path.join(__dirname, '../kopyo/static', url.pathname === '/' ?
          (tv ? 'tv.html' : 'index.html') : path.basename(url.pathname)) });
    }
  });
  await page.goto('https://kopyo.test/#/discover/search');
  const banner = page.locator('.adm-status');
  await banner.waitFor();
  assert.equal(await banner.textContent(), activity);
  const bounds = await banner.boundingBox();
  const header = await page.locator('.top').boundingBox();
  if (tv) assert(bounds.y >= header.height - 1);                   // held at d9bccfc: still the banner
  else assert(bounds.y + bounds.height <= header.y + header.height + 1 && bounds.x >= 0 && bounds.x + bounds.width <= width);
  assert(tv || bounds.height <= 18);
  if (!tv) for (const control of ['.brand', '.tabs', '.side']) {
    const b = await page.locator(control).boundingBox();
    assert(b.y + b.height <= bounds.y + 1 || b.y >= bounds.y + bounds.height, control);
  }
  await page.waitForTimeout(3600);
  assert(await banner.isVisible());
  activity = 'ADM · Downloading Turkish dub 40% · Film';
  await page.waitForFunction(text => document.querySelector('.adm-status')?.textContent === text, activity, { timeout: 9000 });
  assert.equal((await banner.boundingBox()).y, bounds.y);
  const box = page.locator('.search input');
  const search = async q => {
    if (tv) {
      await box.focus();
      if (await box.evaluate(el => el.readOnly)) await page.keyboard.press('Enter');
    }
    await box.fill(q);
    await page.locator('.tile').first().filter({ hasText: q }).waitFor();
  };
  await search('First');
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
  await box.blur();
  await page.evaluate(() => scrollTo(0, 900));
  await page.locator('a[href="#/movies"]').click();
  await page.locator('body[data-view=movies] .search input').waitFor();
  await search('Movie 2');
  await page.locator('a[href="#/discover"]').click();
  await page.locator('body[data-view=discover] .search input').waitFor();
  await search('Second');
  await page.goBack();
  await page.waitForFunction(() => document.querySelector('.search input')?.value === 'Movie 2');
  await page.goBack();
  await page.waitForFunction(() => document.querySelector('.search input')?.value === 'First');
  assert.match(await page.locator('.tile').first().textContent(), /First/);
  if (!tv) assert.equal(await page.evaluate(() => scrollY), 900);
  await page.evaluate(async () => {
    const { requestButtons } = await import('/static/requests.js');
    document.querySelector('.tools').append(requestButtons({ id: 1, title: 'Film', state: 'downloading' }, () => {}));
  });
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  assert.equal(await page.evaluate(() => document.activeElement.textContent), 'Keep downloading');
  await page.keyboard.press('Enter');
  await page.locator('dialog').waitFor({ state: 'detached' });
  await page.locator('a.me').click();
  await page.getByText('Sign out', { exact: true }).click();
  await page.waitForFunction(() => document.querySelector('#toast').textContent.includes('sign-in'));
  assert(proxy);
  if (tv || width === 1280) {
    await page.evaluate(() => {
      MediaSource.isTypeSupported = () => true;
    });
  }
  if (tv) {
    await page.evaluate(() => { location.hash = '#/play/1'; });
    await page.getByText('Test stream unavailable').waitFor();
    assert(caps.includes('h264') && !caps.includes('eac3') && !caps.includes('opus'));
  }
  if (width === 1280) {
    await page.evaluate(() => {
      window.handlers = {};
      navigator.mediaSession.setActionHandler = (key, fn) => { window.handlers[key] = fn; };
      location.hash = '#/play/1';
    });
    await page.getByText('Test stream unavailable').waitFor();
    assert(caps.includes('eac3') && caps.includes('opus'));
    await page.locator('.vol').press('Home');
    await page.waitForFunction(() => localStorage.getItem('kopyo.volume') === '0');
    await page.keyboard.press('m');
    assert.equal(await page.locator('video').evaluate(v => !v.muted && v.volume > 0), true);
    await page.evaluate(() => { window.handlers.pause(); window.handlers.pause(); });
    assert.equal(await page.locator('.ctl button').first().getAttribute('aria-label'), 'Play');
    assert.equal(starts, 1);
  }
  assert.deepEqual(errors, []);
  await page.close();
}

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM });
  try {
    for (const [width, tv] of [[390, false], [1280, false], [1920, true]]) {
      await check(browser, width, tv);
      console.log('Passed', width, tv ? 'TV' : 'web');
    }
  } finally { await browser.close(); }
})();
