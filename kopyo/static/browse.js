// The walls: Discover, and all movies or shows of the library.
import { TV, button, fill, get, h, ico, plural, select } from './ui.js';
import { arrows, canHover, ghosts, tile } from './cards.js';

// A wall of posters below its tools. Pointing at one for a moment gives the room its colours.
function wall(v, heading, tools) {
  let timer, on = null;
  const grid = h('.wall'), more = h('.more', { role: 'status' }), count = h('small');
  const point = el => { if (el === on) return; on = el; clearTimeout(timer); if (el?.what) timer = setTimeout(() => v.enter(el.what, true), 400); };
  v.end(() => clearTimeout(timer));
  const el = h('main.page', { onkeydown: arrows, onpointermove: e => { if (canHover.matches && e.pointerType === 'mouse') point(e.target.closest('.tile')); }, onpointerleave: () => point(null), onfocusin: e => { if (e.target.matches('.tile:focus-visible')) point(e.target); } },
    h('.phead', h('h1', heading), count), tools, grid, more);
  return { el, grid, more, count, clear() { grid.replaceChildren(); fill(more); },
    empty(title, text, ...acts) { fill(more, h('.empty', h('h2', title), text && h('p', text), acts.length > 0 && h('.acts', acts))); } };
}
const box = (label, value, oninput) => {
  const i = h('input', { type: 'search', placeholder: label, 'aria-label': label, value, autocomplete: 'off', spellcheck: 'false', enterkeyhint: 'search', oninput: () => { x.hidden = !i.value; oninput(i.value.trim()); }, onkeydown: e => { if (e.key === 'Enter') i.blur(); } });
  const x = h('button.round.wipe', { type: 'button', 'aria-label': 'Clear the search', title: 'Clear', hidden: !value, onclick: () => { i.value = ''; x.hidden = true; oninput(''); i.focus(); } }, ico('close'));
  return h('label.search', ico('search'), i, x);
};
const seg = (options, value, onpick) => { const el = h('.seg', { role: 'group' }, options.map(([k, t]) => h('button' + (k === value ? '.on' : ''), { type: 'button', 'aria-pressed': String(k === value), onclick: e => { for (const x of el.children) { const on = x === e.currentTarget; x.classList.toggle('on', on); x.setAttribute('aria-pressed', String(on)); } onpick(k); } }, t))); return el; };

// -- discover ----------------------------------------------------------------------------------------------------------
export async function discover(v, arg) {
  let busy = false, wave = 0, seen = new Set(), typing;
  const kept = v.state.discover ??= { kind: 'movie', sort: 'popular', genre: '', ...v.preferences.discover,
    q: '', list: [], next: 0 };
  const again = kept.list.length > 0;
  v.name('Discover');
  const genres = h('select', { 'aria-label': 'Genre', onchange: () => { kept.genre = genres.value; restart(); } }, h('option', { value: '' }, 'All genres'));
  const named = list => { if (list && genres.length === 1) { genres.append(...list.map(g => h('option', { value: g }, g))); genres.value = kept.genre; } };
  const filters = h('.filters', seg([['movie', 'Movies'], ['show', 'Shows']], kept.kind, k => { kept.kind = k; restart(); }),
    select([['popular', 'Popular'], ['rating', 'Top rated'], ['new', 'New this year']], kept.sort, s => { kept.sort = s; restart(); }, 'Order'), genres);
  const asked = h('p.filters.result', { hidden: true }), search = box('Search movies and shows', kept.q, q => { clearTimeout(typing); typing = setTimeout(() => { if (q !== kept.q) { kept.q = q; restart(); } }, 350); });
  const w = wall(v, 'Discover', h('.tools', search, filters, asked));
  const show = list => { list.forEach(t => seen.add(t.key)); w.grid.append(...list.map(t => tile(t, { named: true, mark: true, kinds: !!kept.q }))); };
  const load = async () => {
    if (!v.alive || busy || kept.next == null) return;
    busy = true;
    const mine = wave, grey = ghosts(kept.next ? 8 : 24);
    w.grid.append(...grey);
    try {
      const d = kept.q ? await get('/api/search?q=' + encodeURIComponent(kept.q)) : await get(`/api/discover?kind=${kept.kind}&sort=${kept.sort}&genre=${encodeURIComponent(kept.genre)}&skip=${kept.next}`);
      if (mine !== wave || !v.alive) return;
      if (d.genres) named(kept.genres = d.genres);
      const list = d.titles.filter(t => !seen.has(t.key));
      grey.forEach(x => x.remove());
      show(list);
      kept.list.push(...list);
      kept.next = d.next ?? null;
      if (!kept.list.length && kept.next == null) w.empty(kept.q ? `Nothing found for “${kept.q}”` : 'Nothing here', kept.q ? 'Check the spelling, or try the original title.' : 'Try another genre or order.');
    } catch (e) {
      if (mine !== wave || !v.alive) return;
      grey.forEach(x => x.remove());
      const at = kept.next; kept.next = null;
      v.end(() => { if (mine === wave) kept.next = at; });
      w.empty('This did not load', e.message, button('Try again', () => { fill(w.more); kept.next = at; load(); }, 'pri'));
    } finally { if (mine === wave) busy = false; }
    if (mine === wave && kept.next != null && v.alive && w.more.isConnected && w.more.getBoundingClientRect().top < innerHeight + 600) load(); else { watcher.unobserve(w.more); watcher.observe(w.more); }
  };
  const words = () => { filters.hidden = !!kept.q; asked.hidden = !kept.q; asked.textContent = `Results for “${kept.q}”`; };
  const restart = () => {
    v.preferences.discover = { kind: kept.kind, sort: kept.sort, genre: kept.genre };
    wave++; busy = false; kept.next = 0; kept.list = []; seen = new Set(); w.clear(); words(); if (scrollY > 200) scrollTo(0, 0); load();
  };
  const watcher = new IntersectionObserver(e => { if (e.at(-1).isIntersecting) load(); }, { rootMargin: '600px' });
  v.end(() => { watcher.disconnect(); clearTimeout(typing); });
  v.enter(null, true);
  words(); named(kept.genres);
  if (again) show(kept.list); else { kept.list = []; kept.next = 0; }
  watcher.observe(w.more);
  if (!again) load();
  if (arg === 'search' && !TV && !v.back) v.shown = () => search.querySelector('input').focus();
  return w.el;
}

// -- the library ---------------------------------------------------------------------------------------------------------
const NAMES = { movies: ['Movies', 'movie'], shows: ['Shows', 'show'], library: ['Library', ''] };
export async function browse(v, which, arg) {
  const [name, kind] = NAMES[which], d = await get('/api/library'), all = d.titles.filter(t => !kind || t.kind === kind), plain = s => s.normalize('NFKD').replace(/\p{M}/gu, '').toLowerCase();
  if (!v.alive) return null;
  const k = v.state.library ??= { sort: arg === 'new' ? 'new' : v.preferences[which] || 'name', n: 0, q: '' };
  const many = n => kind ? plural(n, kind) : plural(n, 'title');
  k.shelf = d.shelves[arg] ? arg : '';
  let n = 0, list = [];
  const there = Object.entries(d.shelves).filter(([s]) => s === k.shelf || all.some(t => t.shelves.includes(s)));
  const tools = h('.tools', box(`Search your ${kind ? which : 'library'}`, k.q, x => { k.q = x; restart(); }),
    h('.filters', select([['', 'All genres'], ...there], k.shelf, s => { k.shelf = s; history.replaceState(history.state, '', `#/${which}${s ? '/' + s : ''}`); restart(); }, 'Genre'),
      select([['name', 'By name'], ['new', 'Newest first'], ['rating', 'Best rated'], ['year', 'By year']], k.sort, s => { v.preferences[which] = k.sort = s; restart(); }, 'Order')));
  const w = wall(v, name, all.length > 0 && tools);
  const watcher = new IntersectionObserver(e => { if (e.at(-1).isIntersecting && n < list.length) load(); }, { rootMargin: '900px' });
  const load = (upTo = n + 60) => {
    w.grid.append(...list.slice(n, upTo).map(t => tile(t, { named: true, kinds: !kind }))); k.n = n = Math.min(upTo, list.length);
    watcher.unobserve(w.more); watcher.observe(w.more);      // it only reports changes: ask again, someone may already be at the new end
  };
  const restart = first => {
    const q = plain(k.q);
    list = all.filter(t => plain(t.title).includes(q) && (!k.shelf || t.shelves.includes(k.shelf)));
    if (k.sort !== 'name') list.sort((a, b) => k.sort === 'new' ? b.newest - a.newest : k.sort === 'year' ? (b.year || 0) - (a.year || 0) : (b.rating || 0) - (a.rating || 0));
    n = 0; w.clear(); load(first === true ? Math.max(60, k.n) : 60);
    w.count.textContent = !all.length ? '' : list.length === all.length ? many(all.length) : `${list.length} of ${many(all.length)}`;
    if (!all.length) w.empty(`No ${kind ? which : 'titles'} yet`, 'What you download appears here when it is ready.', h('a.btn.pri', { href: '#/discover' }, 'Discover'));
    else if (!list.length) w.empty('Nothing found', 'Try another word or genre.');
  };
  v.end(() => watcher.disconnect());
  restart(true);
  v.name(name);
  v.enter(null, true);
  return w.el;
}
