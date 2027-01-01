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
      case '/api/home': return json({ total: 60, featured: titles('Film').slice(0, 2), recent: titles('Film'),
        continue: [], rows: [{ name: 'Comedy', titles: titles('Comedy') }] });
      case '/api/requests': return json({ requests: [] });
      case '/api/library': return json({ titles: titles('Movie'), shelves: {} });
      case '/api/media/1': return json({ key: 'l1', title: 'Film', duration: 600, now: Date.now() / 1000,
        markers: {}, languages: [], subtitles: [], names: {} });
      case '/api/titles/l1': return json({ key: 'l1', kind: 'movie', title: 'Film', in_library: true, position: 123 });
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
  if (tv) {
    const scripts = [];
    page.on('request', r => { if (r.resourceType() === 'script') scripts.push(path.basename(r.url())); });
    await page.goto('https://kopyo.test/?hdr=1#/home');
    await page.locator('.hero .acts .btn:focus').waitFor();
    assert.equal(await page.locator('.shelf .turn').count(), 0);
    for (const file of ['browse.js', 'title.js', 'player.js', 'admin.js']) assert(!scripts.includes(file), file);
    let stale = false;
    page.on('request', r => { if (r.url().endsWith('/api/titles/l2')) stale = true; });
    let intercepted;
    const pending = new Promise(resolve => { intercepted = resolve; });
    await page.route('**/static/title.js', route => intercepted(route), { times: 1 });
    await page.evaluate(() => { location.hash = '#/title/l2'; });
    const delayed = await pending;
    await page.goBack();
    await page.locator('.hero .acts .btn:focus').waitFor();
    await delayed.fallback();
    await page.evaluate(() => { location.hash = '#/title/l1'; });
    await page.locator('.tpage .acts .btn:focus').waitFor();
    assert(!stale);
    await page.goBack();
    await page.locator('.hero .acts .btn:focus').waitFor();
    await page.route('**/static/browse.js', route => route.abort(), { times: 1 });
    await page.locator('.side a[href="#/discover/search"]').focus();
    await page.keyboard.press('Enter');
    await page.getByText('Kopyo could not open this screen.', { exact: false }).waitFor();
    await page.locator('.empty button:focus').waitFor();
    await page.keyboard.press('Enter');
    await page.locator('.search input').waitFor();
    assert.equal(page.url(), 'https://kopyo.test/?hdr=1#/discover/search');
    assert.equal(scripts.filter(s => s === 'browse.js').length, 2);
    assert.equal(scripts.filter(s => s === 'tv.js').length, 2);
  } else await page.goto('https://kopyo.test/#/discover/search');
  const banner = page.locator('.adm-status');
  await banner.waitFor();
  assert.equal(await banner.textContent(), activity);
  const bounds = await banner.boundingBox();
  const header = await page.locator('.top').boundingBox();
  if (width > 700) {
    const content = await page.locator('#app > main').boundingBox();
    assert(header.x + header.width <= content.x && header.height === 720);
    for (const selector of ['.brand', '.tabs', '.activity', '.side']) {
      const b = await page.locator(selector).boundingBox();
      assert(b.x >= 0 && b.x + b.width <= content.x && b.y >= 0 && b.y + b.height <= 721, selector);
    }
    await page.locator('.activity').click();
    assert.equal(await page.locator('dialog p').textContent(), activity);
    await page.locator('dialog .formend button').click();
  } else {
    assert(bounds.height <= 18 && bounds.y + bounds.height <= header.height + 1);
    assert((await page.locator('.tabs').boundingBox()).y > 600);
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
  if (tv) {
    await page.locator('.wall .tile').first().focus();
    await page.keyboard.press('ArrowLeft');
    assert(await page.locator('.tabs [aria-current]:focus').count());
    await page.keyboard.press('ArrowDown');
    assert(await page.locator('.activity:focus').count());
    await page.keyboard.press('ArrowRight');
    assert(await page.locator('.wall .tile:focus').count());
  }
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
  await page.locator('.tabs a[href="#/home"]').click();
  await page.locator('.hero .acts').waitFor();
  if (width > 700) {
    const hero = await page.locator('.hero').boundingBox();
    assert(hero.x >= header.width && hero.x + hero.width <= width + 1);
    const card = page.locator('.shelf .tile').first();
    await card.focus();
    if (tv) {
      await page.keyboard.press('ArrowLeft');
      assert(await page.locator('.tabs [aria-current]:focus').count());
      await page.keyboard.press('ArrowRight');
      assert(await card.evaluate(el => el === document.activeElement));
    }
    assert((await card.boundingBox()).x >= header.width);
  }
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
