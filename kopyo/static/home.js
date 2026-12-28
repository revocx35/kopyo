// Home: a featured title that fills the room, and below it the library in rows.
import { TV, act, art, button, fill, get, h, me, post, settled, span } from './ui.js';
import { STATE, arrows, canHover, code, ghosts, isShow, link, logo, meta, open, shelf, tile, wide } from './cards.js';
import { action, route, status } from './requests.js';

const memory = { key: '' };                    // the title on top, for coming back
const WHY = { continue: 'Continue watching', way: 'On the way', recent: 'New in your library' };

export async function home(v) {
  await settled();                             // what was just watched is on its way to the server
  const load = async () => { const [d, q] = await Promise.all([get('/api/home'), get('/api/requests')]); return { d, q: q.requests.filter(r => open(r) || r.state === 'failed') }; };
  let { d, q } = await load();
  const known = new Map(), top = h('section.hero'), rows = h('.shelves'), more = h('div');
  const index = () => {
    for (const t of [d.recent, d.featured, ...d.rows.map(r => r.titles), d.continue].flat()) known.set(t.key, { ...known.get(t.key), ...t });
  };
  const onWay = () => q.map(r => ({ ...(known.get(r.key) || { key: r.key, imdb: r.key, kind: r.kind, title: r.title, year: r.year }), request: r }));
  index();
  let cur = null, timer;

  // -- the title on top
  const why = t => d.continue.some(c => c.key === t.key) ? WHY.continue : q.some(r => r.key === t.key) ? WHY.way : d.recent.slice(0, 3).some(c => c.key === t.key) ? WHY.recent : t.in_library ? 'In your library' : 'Popular right now';
  const paint = () => {
    const t = cur, r = t.request;
    fill(top, h('.info', h('p.why', why(t)), logo(t), meta(t), h('p.about.clamp', t.overview || ' '),
      r && (open(r) || r.state === 'failed') && h('.asked', route(r), h('p.clamp' + (r.state === 'failed' ? '.warn' : ''), status(r))),
      h('.acts', r?.state === 'failed' ? button('Try again', b => act(b, async () => { await post(`/api/requests/${r.id}/retry`); await changed(); }), 'pri') : action(t, changed), h('a.btn', { href: link(t) }, isShow(t) ? 'Episodes' : 'Details'))),
    d.featured.length > 1 && h('.dots', { role: 'group', 'aria-label': 'Featured titles' }, d.featured.map(f => h('button', { type: 'button', 'aria-label': `Show ${f.title}`, 'aria-pressed': String(f.key === t.key), onclick: () => pick(f, 0) }, h('i')))));
  };
  const details = async t => {                 // cards know little about some titles: fill in the rest
    if (t.asked || (t.overview && (t.next || !t.in_library))) return;
    t.asked = true;
    if (!t.imdb && !t.in_library) return;
    try { const x = await get('/api/titles/' + encodeURIComponent(t.key)); Object.assign(t, x, { request: t.request }); if (cur === t && v.alive) paint(); } catch { /* the title is enough */ }
  };
  const pick = (t, wait) => {
    clearTimeout(timer);
    t = known.get(t.key) ? Object.assign(known.get(t.key), t.next ? { next: t.next } : {}, t.request ? { request: t.request } : {}) : t;
    if (cur?.key === t.key) return;
    timer = setTimeout(() => {                 // sweeping across the rows changes nothing
      if (!v.alive) return;
      known.set(t.key, t); cur = t; memory.key = t.key;
      paint(); v.enter(t); details(t);
    }, wait);
  };

  // -- the rows
  const left = n => n.duration - n.position;
  const going = t => { const n = t.next, begun = n.position > 0, where = isShow(t) ? code(n.season, n.episode) : '';
    return wide(t, { href: '#/play/' + n.media_id, play: true, part: begun ? n.position / n.duration : null, label: begun ? `${where ? where + ', ' : ''}${span(left(n))} left` : `Next up: ${where}`,
      pics: [isShow(t) && t.imdb && `/api/img/${t.imdb}/${n.season}/${n.episode}`, art(t, 'backdrop')] }); };
  const coming = t => wide(t, { href: link(t), part: t.request.state === 'failed' ? null : t.request.progress, label: short(t.request), warn: t.request.state === 'failed', pics: [art(t, 'backdrop')] });
  const short = r => r.state === 'downloading' ? `${Math.round(r.progress * 100)}%${r.eta > 0 && r.eta < 864000 ? `, ${span(r.eta)} left` : ''}` : STATE[r.state];
  let way = null;
  const build = () => {
    const w = onWay();
    [...rows.children].forEach(s => s.drop?.());
    way = w.length ? shelf(v, 'On the way', w.map(coming), { cls: '.big' }) : null;
    fill(rows, d.continue.length > 0 && shelf(v, 'Continue watching', d.continue.map(going), { cls: '.big' }), way,
      d.recent.length > 0 && shelf(v, 'Recently added', d.recent.map(t => tile(t)), { href: d.total > d.recent.length && '#/library/new' }),
      d.rows.map(r => shelf(v, r.name, r.titles.map(t => tile(t)), { href: r.count > r.titles.length && `#/${{ movie: 'movies', show: 'shows' }[r.kind] || 'library'}/${r.id}` })));
  };
  const changed = async () => {
    const next = await load();
    if (!v.alive) return;
    ({ d, q } = next); index();
    for (const t of known.values()) t.request = q.find(r => r.key === t.key);
    build();
    if (cur) { Object.assign(cur, known.get(cur.key)); paint(); }
  };

  // What others watch and is not here yet: loaded when the end of the page comes near.
  const popular = async () => {
    const row = shelf(v, 'Popular right now', ghosts(10), { href: '#/discover', note: d.total ? 'Not in your library yet' : null });
    more.append(row);
    try {
      const [a, b] = await Promise.all(['movie', 'show'].map(k => get(`/api/discover?kind=${k}`)));
      const list = a.titles.flatMap((t, i) => [t, b.titles[i]]).filter(t => t && !t.in_library && !t.request).slice(0, 24);
      if (list.length > 5) row.put(list.map(t => tile(t))); else row.remove();
    } catch { row.remove(); }
  };
  const near = new IntersectionObserver(e => { if (e[0].isIntersecting) { near.disconnect(); popular(); } }, { rootMargin: '500px' });
  near.observe(more);
  v.end(() => { near.disconnect(); clearTimeout(timer); });

  const pointed = e => { const el = canHover.matches && e.pointerType === 'mouse' && e.target.closest('.tile'); if (el?.what) { if (el !== pointed.on) { pointed.on = el; pick(el.what, scrollY > innerHeight * 0.6 ? 700 : 320); } } else { pointed.on = null; clearTimeout(timer); } };
  const el = h('main.home', { onkeydown: arrows, onpointermove: pointed, onpointerleave: () => { pointed.on = null; clearTimeout(timer); }, onfocusin: e => { const x = e.target.matches(':focus-visible') && e.target.closest('.tile'); if (x?.what) pick(x.what, TV ? 350 : 200); } });

  if (!d.total && !q.length) {
    v.enter(null);
    const admin = me.user.role === 'admin' && !TV;
    return fill(el, h('section.hero.none', h('.empty', h('h1', admin ? 'Your library is empty' : 'Nothing here yet'),
      h('p', admin ? 'Choose the folders with your movies and shows, or find something to download.' : 'Find a movie or a show and download it. It appears here when it is ready.'),
      h('.acts', admin && h('a.btn.pri', { href: '#/admin' }, 'Add folders'), h('a.btn' + (admin ? '' : '.pri'), { href: '#/discover' }, 'Discover')))), h('.shelves', more));
  }
  build();
  const first = (v.back && known.get(memory.key)) || d.featured[0] || d.recent[0] || onWay()[0];
  known.set(first.key, { ...first, request: q.find(r => r.key === first.key) });
  cur = known.get(first.key); memory.key = first.key;
  paint(); v.enter(cur); details(cur);

  // a swipe on the picture goes to the next featured title
  let from = null;
  top.addEventListener('touchstart', e => { from = e.touches.length === 1 ? [e.touches[0].clientX, e.touches[0].clientY] : null; }, { passive: true });
  top.addEventListener('touchend', e => {
    if (!from || d.featured.length < 2) return;
    const x = e.changedTouches[0].clientX - from[0], y = e.changedTouches[0].clientY - from[1];
    if (Math.abs(x) < 50 || Math.abs(x) < 2 * Math.abs(y)) return;
    const n = d.featured.length, at = d.featured.findIndex(f => f.key === cur.key);
    pick(d.featured[at < 0 ? 0 : (at + (x < 0 ? 1 : -1) + n) % n], 0);
  });

  v.every(5000, async () => {
    if (!q.some(open)) return;
    const before = q;
    let now;
    try { now = (await get('/api/requests')).requests.filter(r => open(r) || r.state === 'failed'); } catch { return; }
    if (!v.alive) return;
    if (now.map(r => r.id + r.state).join() !== before.map(r => r.id + r.state).join()) { await changed().catch(() => {}); return; }
    q = now;
    for (const t of onWay()) {
      const card = way?.querySelector(`[data-key="${CSS.escape(t.key)}"]`);
      card?.querySelector('.bar i')?.style.setProperty('width', `${Math.max(2, t.request.progress * 100)}%`);
      const say = card?.querySelector('.cap small');
      if (say) say.textContent = short(t.request);
      if (cur?.key === t.key) { cur.request = t.request; const f = top.querySelector('.busy'); if (f) f.replaceWith(action(cur, changed)); const p = top.querySelector('.asked p'); if (p) p.textContent = status(t.request); }
    }
  });
  return fill(el, top, rows, h('.shelves', more));
}
