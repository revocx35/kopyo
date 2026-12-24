// Home, Discover, the full lists, and a title's own page.
import { act, ask, art, button, del, dialog, dots, fill, get, h, ico, language, me, plural, post, select, span, speed, settled, toast } from './ui.js';
import { topbar } from './app.js';

const isShow = t => t.kind === 'show', open = r => !['done', 'failed', 'cancelled'].includes(r.state);
const link = t => '#/title/' + encodeURIComponent(t.key), watch = id => { location.hash = '#/play/' + id; };
const code = (s, e) => `S${s} E${e}`;

export function poster(t, onpick) {
  const img = t.imdb && h('img', { src: art(t, 'poster'), alt: '', loading: 'lazy', decoding: 'async', onerror: () => img.remove() });
  const r = t.request, done = r ? r.progress : t.next && !t.next.finished && t.next.duration ? t.next.position / t.next.duration : 0;
  return h(onpick ? 'button.poster' : 'span.poster', { type: onpick && 'button', 'aria-label': onpick && `${t.title}${t.year ? `, ${t.year}` : ''}`, onclick: onpick, data: { key: t.key } }, h('span.name', t.title), img,
    r && r.state !== 'failed' || done ? h('b.bar', h('i', { width: `${Math.max(2, done * 100)}%` })) : t.badge && t.in_library && h('b.have', ico('check')));
}
const meta = t => h('small', dots(t.year, isShow(t) ? t.episodes && plural(new Set(t.episodes.map(e => e.season)).size, 'season') : t.runtime ? span(t.runtime * 60) : '',
  (t.genres || []).slice(0, 2).join(', '), t.rating && `IMDb ${t.rating}`));
function logo(t) {
  const name = h('h1', t.title);
  if (!t.imdb) return name;
  const img = h('img.logo', { src: art(t, 'logo'), alt: t.title, onerror: () => img.replaceWith(name) });
  return img;
}

// -- requests: the way a download takes -------------------------------------------------------------------------
const WHERE = { new: 0, searching: 0, downloading: 1, adm: 2, importing: 3, done: 3 };
export function route(r) {
  if (r.direct) return h('ol.route', ['ADM', 'Library'].map((s, i) => h('li' + (i === (r.state === 'done' ? 1 : 0) ? '.now' : i ? '' : '.done'), s)));
  const at = WHERE[r.state] ?? -1;
  return h('ol.route', [r.manager, 'qBittorrent', 'ADM', 'Library'].map((s, i) => h('li' + (i === at ? '.now' : i === 2 && r.had_adm && at !== 2 ? (r.state === 'done' ? '.done' : '.done.tried') : i < at && i !== 2 ? '.done' : ''), s)));
}
export const STATE = { new: 'Waiting', searching: 'Searching', downloading: 'Downloading', adm: 'ADM is looking', importing: 'Adding to library', done: 'Ready', failed: 'Did not work', cancelled: 'Cancelled' };
export function status(r) {
  const left = r.eta > 0 && r.eta < 864000 ? `${span(r.eta)} left` : '';
  return [r.state === 'downloading' && r.speed > 0 && speed(r.speed), left && r.state === 'downloading' && left, r.note].filter(Boolean).join('. ') || STATE[r.state];
}
export const seasonsText = r => isShow(r) && r.seasons.length ? (r.seasons.length === 1 ? `Season ${r.seasons[0]}` : r.seasons.length > 1 && r.seasons.at(-1) - r.seasons[0] === r.seasons.length - 1 ? `Seasons ${r.seasons[0]} to ${r.seasons.at(-1)}` : `Seasons ${r.seasons.join(', ')}`) : '';
export function requestButtons(r, changed) {
  const go = (label, fn, cls = '') => button(label, b => act(b, async () => { await fn(); await changed(); }), cls);
  if (open(r)) {
    return h('.line', me.user.role === 'admin' && r.state === 'adm' && !r.direct && go('Take back from ADM', () => post(`/api/admin/requests/${r.id}/back`)),
      me.user.role === 'admin' && ['searching', 'downloading', 'importing'].includes(r.state) && go('Give to ADM', () => post(`/api/admin/requests/${r.id}/adm`)),
      button('Cancel', async b => { if (await ask(`Cancel ${r.title}?`, 'The unfinished download is removed.', 'Cancel download')) act(b, async () => { await del(`/api/requests/${r.id}`); await changed(); }); }, 'quiet'));
  }
  return h('.line', r.state !== 'done' && go('Try again', () => post(`/api/requests/${r.id}/retry`)), go('Remove from list', () => del(`/api/requests/${r.id}`), 'quiet'));
}

async function request(t, seasons) {
  const r = await post('/api/requests', { key: t.key, ...(seasons ? { seasons } : {}) });
  toast(r.direct ? `ADM is looking for ${t.title}` : `${t.title} sent to ${r.manager}`);
  return r;
}
// Movies start right away; shows ask which seasons, unless there is only one.
export async function download(t, changed, btn) {
  if (!isShow(t)) return act(btn, async () => { await request(t); await changed(); });
  const full = t.episodes ? t : await act(btn, () => get('/api/titles/' + t.key));
  if (!full) return;
  const today = new Date().toISOString().slice(0, 10), seasons = {};
  for (const e of full.episodes) { const s = seasons[e.season] ??= { all: 0, have: 0, out: false }; s.all++; if (e.media_id) s.have++; if (e.aired && e.aired <= today) s.out = true; }
  const want = Object.entries(seasons).filter(([, s]) => s.have < s.all).map(([n, s]) => [Number(n), s]);
  if (!want.length) return toast('There is nothing left to download');
  if (want.length === 1) return act(btn, async () => { await request(t, [want[0][0]]); await changed(); });
  const boxes = want.map(([n, s]) => h('input', { type: 'checkbox', value: n, checked: s.out || !want.some(([, x]) => x.out), onchange: () => sync() }));
  const go = button('', b => act(b, async () => { await request(t, boxes.filter(x => x.checked).map(x => Number(x.value))); d.close(); await changed(); }), 'pri');
  const all = button('', () => { const on = boxes.some(x => !x.checked); boxes.forEach(x => { x.checked = on; }); sync(); }, 'quiet');
  const sync = () => { const n = boxes.filter(x => x.checked).length; go.disabled = !n; go.textContent = n === boxes.length ? 'Download all' : n ? `Download ${plural(n, 'season')}` : 'Choose a season'; all.textContent = n === boxes.length ? 'None' : 'All'; };
  const d = dialog(`Which seasons of ${t.title}?`, h('.ticks', want.map(([n, s], i) => h('label', boxes[i], `Season ${n}`, s.have > 0 && h('small', `${s.have}/${s.all}`)))), h('.formend', go, all, button('Cancel', () => d.close(), 'quiet')));
  sync();
}

// The main button: play it, follow it, or get it.
function action(t, changed) {
  const n = t.next, r = t.request;
  if (n?.media_id) {
    const what = n.finished ? 'Watch again' : n.position > 0 ? 'Continue' : 'Play';
    return button(isShow(t) && !n.finished ? `${what} ${code(n.season, n.episode)}` : what, () => watch(n.media_id), 'pri', 'play');
  }
  if (r && r.state !== 'failed') return h('a.btn.busy', { href: link(t) }, h('i', { width: `${r.progress * 100}%` }), h('span', r.state === 'downloading' ? `Downloading ${Math.round(r.progress * 100)}%` : STATE[r.state]));
  if (t.in_library) return h('a.btn.pri', { href: link(t) }, 'Open');
  if (!t.imdb) return null;
  return button('Download', b => download(t, changed, b), 'pri', 'down');
}

// -- picking by hover, focus or tap ------------------------------------------------------------------------------
const canHover = matchMedia('(hover: hover)'), narrow = matchMedia('(max-width: 900px)');
function arrows(e) {
  const x = e.target.closest('.poster'), all = x && [...x.parentNode.children].filter(k => k.classList.contains('poster') && !k.hidden);
  if (!x) return;
  const grid = x.parentNode.classList.contains('wall'), cols = grid ? all.filter(k => k.offsetTop === all[0].offsetTop).length : 0;
  const step = { ArrowRight: 1, ArrowLeft: -1, ArrowDown: cols, ArrowUp: -cols }[e.key];
  const n = step && all[all.indexOf(x) + step];
  if (n) { e.preventDefault(); n.focus({ preventScroll: true }); n.scrollIntoView({ inline: 'nearest', block: 'nearest', behavior: 'smooth' }); }
}

// -- home --------------------------------------------------------------------------------------------------------
const memory = { set: '', key: '' };
export async function home(v) {
  const load = async () => { const [d, q] = await Promise.all([get('/api/home'), get('/api/requests')]); return { d, q: q.requests }; };
  let { d, q } = await load();
  const cards = new Map(), info = h('.info'), names = h('.sets', { role: 'tablist', 'aria-label': 'Lists' }), strip = h('.strip', { onkeydown: arrows });
  const lists = () => {
    const way = q.filter(r => open(r) || r.state === 'failed').map(r => ({ ...(cards.get(r.key) || { key: r.key, imdb: r.key, kind: r.kind, title: r.title, year: r.year }), request: r }));
    return [['Continue watching', d.continue], ['New', d.recent], ['Shows', d.shows, '#/shows'], ['Movies', d.movies, '#/movies'], ['On the way', way]].filter(([, l]) => l.length);
  };
  const index = () => { for (const t of [...d.movies, ...d.shows, ...d.recent, ...d.continue]) cards.set(t.key, { ...cards.get(t.key), ...t }); };
  index();
  let all = lists(), set, cur, timer;
  if (!all.length) {
    v.enter(null);
    const admin = me.user.role === 'admin';
    return [topbar('home'), h('section.stage', h('.empty', h('h1', admin ? 'Your library is empty' : 'Nothing here yet'),
      h('p', admin ? 'Choose the folders with your movies and shows, or find something to download.' : 'Find a movie or a show and download it. It appears here when it is ready.'),
      h('.acts', admin && h('a.btn.pri', { href: '#/admin' }, 'Add folders'), h('a.btn' + (admin ? '' : '.pri'), { href: '#/discover' }, 'Discover'))))];
  }
  const details = async t => {            // cards from requests know little: fill in the rest
    if (t.overview || !t.imdb) return;
    try { Object.assign(t, await get('/api/titles/' + t.key), { request: t.request }); if (cur === t && v.alive) paint(); } catch { /* the title is enough */ }
  };
  const changed = async () => { ({ d, q } = await load()); index(); all = lists(); tabs(); show(set, false); };
  const paint = () => {
    const t = cur;
    fill(info, logo(t), meta(t), t.overview && h('p.about.clamp', t.overview), !t.overview && h('p.about', ' '),
      set === 'On the way' && t.request ? [route(t.request), h('p.about.clamp', status(t.request)), h('.acts', t.request.state === 'failed' ? button('Try again', b => act(b, async () => { await post(`/api/requests/${t.request.id}/retry`); await changed(); }), 'pri') : action(t, changed), h('a.btn', { href: link(t) }, 'Details'))]
        : h('.acts', action(t, changed), h('a.btn', { href: link(t) }, isShow(t) ? 'Episodes' : 'Details')));
  };
  const pick = (t, el, now) => {
    if (cur === t) return;
    cur = t; memory.key = t.key;
    strip.querySelectorAll('.on').forEach(x => x.classList.remove('on'));
    el?.classList.add('on');
    clearTimeout(timer);
    timer = setTimeout(() => { if (v.alive && cur === t) { paint(); v.enter(t); details(t); } }, now ? 0 : 130);        // sweeping along the strip loads nothing
  };
  const tabs = () => fill(names, all.map(([n]) => h('button' + (n === set ? '.on' : ''), { type: 'button', role: 'tab', 'aria-selected': String(n === set), onclick: () => show(n, true) }, n)), all.find(([n]) => n === set)?.[2] && h('a', { href: all.find(([n]) => n === set)[2] }, 'See all'));
  const show = (name, first) => {
    const entry = all.find(([n]) => n === name) || all[0], list = entry[1];
    set = memory.set = entry[0];
    const start = (!first && list.find(t => t.key === memory.key)) || list[0];
    cur = null;
    fill(strip, list.slice(0, 120).map(t => {
      const el = poster(t, () => { if (cur === t && canHover.matches) location.hash = link(t); else pick(t, el, true); });
      el.addEventListener('mouseenter', () => { if (canHover.matches) pick(t, el); });
      el.addEventListener('focus', () => pick(t, el));
      return el;
    }));
    const el = strip.children[Math.max(0, list.indexOf(start))];
    pick(start, el, true);
    tabs();
    if (first) strip.scrollLeft = 0; else requestAnimationFrame(() => el?.scrollIntoView({ inline: 'center', block: 'nearest' }));
  };
  strip.addEventListener('wheel', e => { if (!e.deltaX && strip.scrollWidth > strip.clientWidth) { e.preventDefault(); strip.scrollLeft += e.deltaY; } }, { passive: false });
  show(all.some(([n]) => n === memory.set) ? memory.set : all[0][0], false);
  v.every(5000, async () => {
    if (!q.some(open)) return;
    const before = q;
    try { q = (await get('/api/requests')).requests; } catch { return; }
    if (!v.alive) return;
    if (q.filter(open).length !== before.filter(open).length) return changed();
    all = lists();
    if (set !== 'On the way') return;
    const t = all.find(([n]) => n === set)?.[1].find(x => x.key === cur?.key);
    if (t) { cur = Object.assign(cur, { request: t.request }); paint(); strip.querySelector('.on .bar i')?.style.setProperty('width', `${t.request.progress * 100}%`); }
  });
  return [topbar('home'), h('main.stage', info, names, strip)];
}

// -- discover, and all movies or shows: a wall with the picked title beside it --------------------------------------
function wall(v, tab, tools, first) {
  let cur = null, timer;
  const side = h('aside.sel'), grid = h('.wall', { onkeydown: arrows }), more = h('.more');
  const paint = () => {
    const t = cur, big = t.imdb && h('img.big', { src: art(t, 'backdrop'), alt: '', onerror: () => big.remove() });
    fill(side, big, h('h1', t.title), meta(t), t.overview && h('p.clamp', t.overview), !t.overview && h('p', ' '), h('.acts', action(t, () => refresh(t)), h('a.btn', { href: link(t) }, 'Details')), t.request?.manager && route(t.request));
  };
  const refresh = async t => {
    const r = (await get('/api/requests')).requests.find(x => x.key === t.key && open(x));
    if (r) t.request = r;
    grid.querySelectorAll('.poster').forEach(p => { if (p.dataset.key === t.key) p.replaceWith(tile(t, p.classList.contains('on'))); });
    if (cur === t) paint();
  };
  const pick = (t, el) => {
    if (cur === t) return;
    cur = t;
    grid.querySelectorAll('.on').forEach(x => x.classList.remove('on'));
    el?.classList.add('on');
    clearTimeout(timer);
    timer = setTimeout(async () => {
      if (!v.alive || cur !== t) return;
      if (narrow.matches) return;
      paint(); v.enter(t, true);
      if (t.asked || !t.imdb || (t.overview && !t.in_library)) return;
      t.asked = true;
      try { const { request, badge } = t; Object.assign(t, await get('/api/titles/' + t.key), { request, badge }); if (cur === t && v.alive) paint(); } catch { /* enough as it is */ }
    }, 120);
  };
  const tile = (t, on) => {
    const el = poster(t, () => { if (narrow.matches || cur === t) location.hash = link(t); else pick(t, el); });
    el.addEventListener('focus', () => { if (el.matches(':focus-visible')) pick(t, el); });
    if (on) el.classList.add('on');
    return el;
  };
  const add = list => { const els = list.map(t => tile(t)); grid.append(...els); if (!cur && els.length) pick(list[0], els[0]); };
  const clear = () => { clearTimeout(timer); grid.replaceChildren(); side.replaceChildren(); cur = null; };
  v.enter(first || null, true);
  return { grid, more, add, clear, side, el: [topbar(tab), h('main.pick', side, h('div', tools, grid, more))] };
}
const kept = { kind: 'movie', sort: 'popular', genre: '', q: '' };
const box = (label, value, oninput) => { const i = h('input', { type: 'search', placeholder: label, 'aria-label': label, value, autocomplete: 'off', oninput: () => oninput(i.value.trim()) }); return h('label.search', ico('search'), i); };
const seg = (options, value, onpick) => { const el = h('.seg', { role: 'group' }, options.map(([k, t]) => h('button' + (k === value ? '.on' : ''), { type: 'button', 'aria-pressed': String(k === value), onclick: e => { for (const x of el.children) { const on = x === e.currentTarget; x.classList.toggle('on', on); x.setAttribute('aria-pressed', String(on)); } onpick(k); } }, t))); return el; };

export async function discover(v) {
  let next = 0, busy = false, wave = 0, seen = new Set(), typing;
  const genres = h('select', { 'aria-label': 'Genre', onchange: () => { kept.genre = genres.value; restart(); } }, h('option', { value: '' }, 'All genres'));
  const filters = h('.filters', seg([['movie', 'Movies'], ['show', 'Shows']], kept.kind, k => { kept.kind = k; restart(); }),
    select([['popular', 'Popular'], ['rating', 'Top rated'], ['new', 'New this year']], kept.sort, s => { kept.sort = s; restart(); }, 'Order'), genres);
  const w = wall(v, 'discover', [box('Search movies and shows', kept.q, q => { clearTimeout(typing); typing = setTimeout(() => { if (q !== kept.q) { kept.q = q; restart(); } }, 350); }), filters]);
  const load = async () => {
    if (busy || next == null) return;
    busy = true;
    const mine = wave;
    if (!w.grid.children.length) w.more.textContent = 'Loading…';
    try {
      const d = kept.q ? await get('/api/search?q=' + encodeURIComponent(kept.q)) : await get(`/api/discover?kind=${kept.kind}&sort=${kept.sort}&genre=${encodeURIComponent(kept.genre)}&skip=${next}`);
      if (mine !== wave || !v.alive) return;
      if (d.genres && genres.length === 1) { genres.append(...d.genres.map(g => h('option', { value: g }, g))); genres.value = kept.genre; }
      const list = d.titles.filter(t => !seen.has(t.key));
      list.forEach(t => { seen.add(t.key); t.badge = true; });
      w.add(list);
      next = d.next ?? null;
      w.more.textContent = w.grid.children.length ? '' : kept.q ? `Nothing found for “${kept.q}”` : 'Nothing here';
    } catch (e) { if (mine === wave) { next = null; fill(w.more, h('div', h('p', e.message), button('Try again', restart))); } } finally { if (mine === wave) busy = false; }
    if (mine === wave && next != null && v.alive && w.more.isConnected && w.more.getBoundingClientRect().top < innerHeight + 600) load();
  };
  const restart = () => { wave++; busy = false; next = 0; seen = new Set(); w.clear(); filters.hidden = !!kept.q; load(); };
  const watcher = new IntersectionObserver(e => { if (e[0].isIntersecting) load(); }, { rootMargin: '600px' });
  watcher.observe(w.more);
  v.end(() => { watcher.disconnect(); clearTimeout(typing); });
  filters.hidden = !!kept.q;
  load();
  return w.el;
}

export async function browse(v, kind) {
  const all = (await get('/api/home'))[kind], plain = s => s.normalize('NFKD').replace(/\p{M}/gu, '').toLowerCase();
  let q = '', sort = 'name', n = 0, list = [];
  const w = wall(v, 'home', [box(`Search your ${kind}`, '', x => { q = plain(x); restart(); }),
    h('.filters', h('a.btn', { href: '#/home' }, ico('back'), 'Home'), select([['name', 'By name'], ['new', 'Newest first'], ['rating', 'Best rated'], ['year', 'By year']], sort, s => { sort = s; restart(); }, 'Order'))], all[0]);
  const load = () => { w.add(list.slice(n, n += 60)); w.more.textContent = list.length ? '' : all.length ? 'Nothing found' : `No ${kind} yet`; };
  const restart = () => {
    list = all.filter(t => plain(t.title).includes(q));
    if (sort !== 'name') list.sort((a, b) => sort === 'new' ? b.newest - a.newest : sort === 'year' ? (b.year || 0) - (a.year || 0) : (b.rating || 0) - (a.rating || 0));
    n = 0; w.clear(); load();
  };
  const watcher = new IntersectionObserver(e => { if (e[0].isIntersecting && n < list.length) load(); }, { rootMargin: '800px' });
  watcher.observe(w.more);
  v.end(() => watcher.disconnect());
  restart();
  return w.el;
}

// -- one title -----------------------------------------------------------------------------------------------------
export async function title(v, key) {
  await settled();
  let t = await get('/api/titles/' + encodeURIComponent(key)), r = null, was = '';
  v.name(t.title);
  const top = h('.info'), left = h('div'), right = h('div');
  const findRequest = async () => { r = (await get('/api/requests' + (me.user.role === 'admin' ? '?all=1' : ''))).requests.find(x => x.key === key && (open(x) || x.state === 'failed')) || null; };
  const reload = async () => { [t] = await Promise.all([get('/api/titles/' + encodeURIComponent(key)), findRequest()]); if (v.alive) paint(); };
  const changed = reload;
  await findRequest();

  const head = () => {
    const missing = isShow(t) && t.in_library && t.imdb && t.episodes.some(e => !e.media_id && e.aired && e.aired <= new Date().toISOString().slice(0, 10));
    const seen = t.in_library && (isShow(t) ? t.episodes.filter(e => e.media_id).every(e => e.watched) : t.watched);
    fill(top, logo(t), meta(t), t.overview && h('p.about', t.overview), h('.acts', action({ ...t, request: r }, changed),
      missing && !r && button('More episodes', b => download(t, changed, b), '', 'down'),
      t.in_library && button(seen ? 'Mark as unwatched' : 'Mark as watched', b => act(b, async () => { await post('/api/watched', { key: t.key, watched: !seen }); await reload(); }), 'quiet')),
    r && h('.asked', seasonsText(r) && h('b', seasonsText(r)), route(r), open(r) && h('.bar', h('i', { width: `${r.progress * 100}%` })), h('p' + (r.state === 'failed' ? '.warn' : ''), status(r)), requestButtons(r, changed)));
  };
  const paint = () => { head(); fill(left, isShow(t) ? episodes(t, reload) : cast(t)); };
  paint();
  if (t.in_library && t.imdb) fill(right, await subtitles(v, t));
  v.enter(t);
  v.every(4000, async () => {
    if (!r || !open(r)) return;
    try { await findRequest(); } catch { return; }
    if (!v.alive) return;
    const now = `${r?.state}`;
    if (now !== was && (!r || !open(r) || r.progress === 1)) await reload().catch(() => {}); else head();
    was = now;
  });
  return [topbar(''), h('main.tpage', top, h('.duo' + (right.children.length ? '' : '.solo'), left, right.children.length > 0 && right))];
}
const cast = t => (t.cast?.length || t.director?.length) && h('section.panel', t.cast?.length > 0 && [h('h3', 'Cast'), h('p', t.cast.join(', '))], t.director?.length > 0 && h('p', `Directed by ${t.director.join(' and ')}`));

const seasonOf = {};
function episodes(t, reload) {
  const seasons = [...new Set(t.episodes.map(e => e.season))].sort((a, b) => (a === 0) - (b === 0) || a - b), list = h('ol');
  if (!seasons.length) return h('section.panel', h('h3', 'Episodes'), h('p', 'The episode list is not available yet.'));
  let cur = seasons.includes(seasonOf[t.key]) ? seasonOf[t.key] : seasons.includes(t.next?.season) ? t.next.season : seasons[0];
  const mark = button('', b => act(b, async () => { const own = t.episodes.filter(e => e.season === cur && e.media_id); await post('/api/watched', { key: t.key, season: cur, watched: !own.every(e => e.watched) }); await reload(); }), 'quiet');
  const row = e => {
    const img = t.imdb && h('img', { src: `/api/img/${t.imdb}/${e.season}/${e.episode}`, alt: '', loading: 'lazy', onerror: () => img.remove() });
    const later = !e.aired || new Date(e.aired) > new Date();
    return h('li', h('button.ep', { type: 'button', disabled: !e.media_id, onclick: () => watch(e.media_id) }, h('span.n', e.episode),
      h('span.still', img, e.position > 0 && h('b.bar', h('i', { width: `${e.position / (e.duration || 1) * 100}%` }))),
      h('span.et', h('b', e.name), h('small.clamp', e.media_id ? e.overview || (e.duration ? span(e.duration) : '') : later && e.aired ? `Comes ${new Date(e.aired).toLocaleDateString(undefined, { day: 'numeric', month: 'long', year: 'numeric' })}` : later ? 'Not out yet' : e.overview || 'Not downloaded'))),
    e.media_id && h('button.round' + (e.watched ? '.on' : ''), { type: 'button', 'aria-pressed': String(!!e.watched), 'aria-label': `Episode ${e.episode} watched`, title: e.watched ? 'Watched' : 'Mark as watched',
      onclick: x => act(x.currentTarget, async () => { await post('/api/watched', { key: t.key, season: e.season, episode: e.episode, watched: !e.watched }); await reload(); }) }, ico('check')));
  };
  const nav = h('.seas', { role: 'group', 'aria-label': 'Season' }, seasons.map(s => h('button', { type: 'button', onclick: () => { cur = seasonOf[t.key] = s; show(); } }, s ? `Season ${s}` : 'Specials')));
  const show = () => {
    [...nav.children].forEach((b, i) => { b.classList.toggle('on', seasons[i] === cur); b.setAttribute('aria-pressed', String(seasons[i] === cur)); });
    const eps = t.episodes.filter(e => e.season === cur), own = eps.filter(e => e.media_id);
    mark.hidden = !own.length;
    mark.textContent = own.every(e => e.watched) ? 'Mark season unwatched' : 'Mark season watched';
    fill(list, eps.map(row));
  };
  show();
  return h('section.panel.eps', h('.ehead', h('h3', 'Episodes'), nav, mark), list);
}

// Languages for the whole show at once, one season, or a film.
async function subtitles(v, t) {
  const el = h('section.panel.subs'), url = `/api/titles/${t.key}/subtitles`, seasons = [...new Set(t.episodes?.filter(e => e.media_id).map(e => e.season))];
  let s = await get(url).catch(() => null), lang, where = '';
  if (!s) return null;
  const list = h('ul.cover'), say = h('p');
  const show = () => {
    fill(list, s.languages.map(x => h('li', h('span', { title: s.names[x.lang] }, s.names[x.lang] || language(x.lang)), h('.bar', h('i', { width: `${x.have / x.total * 100}%` })),
      h('small', x.total === 1 ? (x.have ? 'Ready' : x.working ? 'Looking' : x.none ? 'Not found' : 'Missing') : `${x.have} of ${x.total}${x.working ? ', looking' : ''}`))));
    const none = s.languages.filter(x => x.none);
    say.className = s.trouble ? 'warn' : '';
    say.textContent = s.trouble ? `Subtitles wait: ${s.trouble}` : none.length && t.kind === 'show' ? `Not found yet for ${none.map(x => `${plural(x.none, 'episode')} in ${s.names[x.lang]}`).join(', ')}. Kopyo keeps looking.` : '';
    say.hidden = !say.textContent;
  };
  const missing = Object.keys(s.names).find(k => !s.languages.some(x => x.lang === k && x.have === x.total));
  lang = s.languages.find(x => x.have < x.total)?.lang || missing || 'en';
  const label = () => t.kind !== 'show' ? 'Download' : where !== '' ? `Download for season ${where}` : seasons.length > 1 ? `Download for all ${seasons.length} seasons` : 'Download for the whole season';
  const go = button(label(), b => act(b, async () => { const a = await post(url, { languages: [lang], ...(where !== '' ? { season: Number(where) } : {}) }); s = a; show(); toast(a.queued ? `Looking for ${s.names[lang]} subtitles${t.kind === 'show' ? ` for ${plural(a.queued, 'episode')}` : ''}` : `${s.names[lang]} is already there`); }));
  fill(el, h('h3', ico('cc'), 'Subtitles'), h('.line', select(Object.entries(s.names), lang, x => { lang = x; }, 'Language'),
    seasons.length > 1 && select([['', 'All seasons'], ...seasons.map(n => [n, n ? `Season ${n}` : 'Specials'])], '', x => { where = x; go.textContent = label(); }, 'Seasons'), go), list, say);
  show();
  v.every(4000, async () => { if (s.languages.some(x => x.working)) { try { s = await get(url); if (v.alive) show(); } catch { /* next time */ } } });
  return el;
}
