// Titles as pictures: posters, wide cards, logos, and the rows they stand in.
import { TV, art, bitmap, dots, h, ico, plural, span } from './ui.js';

export const isShow = t => t.kind === 'show', open = r => !['done', 'failed', 'cancelled'].includes(r.state);
export const link = t => '#/title/' + encodeURIComponent(t.key), code = (s, e) => `S${s} E${e}`;
export const canHover = matchMedia('(hover: hover)'), calm = matchMedia('(prefers-reduced-motion: reduce)');
export const STATE = { new: 'Waiting', searching: 'Searching', downloading: 'Downloading', adm: 'ADM is looking', importing: 'Adding to library', done: 'Ready', failed: 'Did not work', cancelled: 'Cancelled' };

// -- pictures ---------------------------------------------------------------------------------------------------
// The first of `urls` that loads. Without any, the frame shows the title on a colour of its own instead of a hole.
function picture(frame, t, urls) {
  const hue = [...t.key].reduce((n, c) => (n * 31 + c.charCodeAt(0)) % 360, 7);
  frame.style.setProperty('--hue', hue);
  const next = () => {
    const src = urls.shift();
    if (!src) return frame.classList.add('bare');
    const img = h('img', { alt: '', loading: 'lazy', decoding: 'async', draggable: 'false' });
    img.addEventListener('load', () => frame.classList.add('ready'));
    img.addEventListener('error', () => { img.remove(); next(); });
    img.src = src;
    frame.prepend(img);
    return undefined;
  };
  next();
  return frame;
}
const bar = part => h('b.bar', h('i', { width: `${Math.max(2, Math.min(100, part * 100))}%` }));
const watching = t => t.next && !t.next.finished && t.next.duration ? t.next.position / t.next.duration : 0;

// `mark`: say that it is in the library (only where that is not a matter of course)
export function frame(t, mark) {
  const r = t.request, going = r && r.state !== 'failed' && r.state !== 'done', part = going ? r.progress : watching(t);
  return picture(h('span.poster', h('span.name', ico(isShow(t) ? 'tv' : 'film'), h('span', t.title)),
    going ? h('b.tag', r.state === 'downloading' ? `${Math.round(r.progress * 100)}%` : STATE[r.state]) : mark && t.in_library ? h('b.tag', 'In library') : t.seen && h('b.seen', { title: 'Watched' }, ico('check')),
    going || part ? bar(part) : null), t, [art(t, 'poster')].filter(Boolean));
}
// A poster that leads to its title. On walls with the name below, in rows without.
export function tile(t, { named = false, mark = false, kinds = false } = {}) {
  const a = h('a.tile', { href: link(t), 'aria-label': `${t.title}${t.year ? `, ${t.year}` : ''}`, data: { key: t.key } }, frame(t, mark),
    named ? h('span.cap', h('b', t.title), h('small', dots(t.year && String(t.year), kinds ? (isShow(t) ? 'Show' : 'Movie') : t.rating && `IMDb ${t.rating}`))) : null);
  a.what = t;
  return a;
}
// A wide card: what to go on watching (it plays at once), or what is on its way.
export function wide(t, { href, label, part, pics, play, warn }) {
  const f = picture(h('span.poster.wide', h('span.name', ico(isShow(t) ? 'tv' : 'film'), h('span', t.title)), play && h('i.go', ico('play')), part != null && bar(part)), t, pics.filter(Boolean));
  const el = h('.tile.duo-tile', { data: { key: t.key } }, h('a.face', { href, 'aria-label': `${play ? 'Play ' : ''}${t.title}, ${label}` }, f), h('a.cap', { href: link(t), tabindex: -1 }, h('b', t.title), h('small' + (warn ? '.warn' : ''), label)));
  el.what = t;
  return el;
}

export const meta = t => h('small.facts', dots(t.year && String(t.year), isShow(t) ? t.episodes && plural(new Set(t.episodes.map(e => e.season).filter(Boolean)).size || 1, 'season') : t.runtime ? span(t.runtime * 60) : '',
  (t.genres || []).slice(0, 2).join(', '), t.rating && `IMDb ${t.rating}`));

// The title's own lettering. The files have wide empty margins, and some are black on nothing: cut to the letters, sized by
// area so that long and square ones weigh the same, and black ones made white.
export function logo(t) {
  const box = h('h1.logo', { 'aria-label': t.title }), words = () => { box.classList.add('words'); box.classList.toggle('long', t.title.length > 26); box.textContent = t.title; };
  if (!t.imdb) { words(); return box; }
  const show = pic => { const c = letters(pic, pic.naturalWidth || pic.width, pic.naturalHeight || pic.height); if (c) box.replaceChildren(c); else words(); };
  if (TV) { bitmap(art(t, 'logo')).then(pic => { show(pic); pic.close(); }).catch(words); return box; }
  const img = new Image();
  img.onerror = words;
  img.onload = () => show(img);
  img.src = art(t, 'logo');
  return box;
}
function letters(img, wide, high) {
  const k = Math.min(1, 240 / wide), w = Math.max(1, Math.round(wide * k)), hh = Math.max(1, Math.round(high * k));
  const small = h('canvas', { width: w, height: hh });
  small.width = w; small.height = hh;
  const x = small.getContext('2d', { willReadFrequently: true });
  x.drawImage(img, 0, 0, w, hh);
  const d = x.getImageData(0, 0, w, hh).data;
  let l = w, r = -1, top = hh, bottom = -1, n = 0, bright = 0;
  for (let y = 0, i = 0; y < hh; y++) for (let c = 0; c < w; c++, i += 4) {
    if (d[i + 3] < 40) continue;
    if (c < l) l = c; if (c > r) r = c; if (y < top) top = y; if (y > bottom) bottom = y;
    n++; if (Math.max(d[i], d[i + 1], d[i + 2]) > 95) bright++;
  }
  if (r < l) return null;
  const sx = l / k, sy = top / k, sw = (r - l + 1) / k, sh = (bottom - top + 1) / k, ratio = sw / sh;
  const out = document.createElement('canvas');
  out.width = Math.round(sw); out.height = Math.round(sh);
  const o = out.getContext('2d');
  o.drawImage(img, sx, sy, sw, sh, 0, 0, out.width, out.height);
  if (bright / n < 0.12) { o.globalCompositeOperation = 'source-in'; o.fillStyle = '#fff'; o.fillRect(0, 0, out.width, out.height); }
  out.style.aspectRatio = String(ratio);
  out.style.setProperty('--w', `${Math.round(Math.min(460, Math.sqrt(38000 * ratio)))}px`);
  return out;
}

// -- rows ----------------------------------------------------------------------------------------------------------
const places = new Map();                      // how far each row was scrolled, for coming back
export const forgetPlaces = () => places.clear();
// One row: a heading, cards, arrows to page through them. Only one card of a row is a tab stop, arrow keys do the rest.
export function shelf(v, name, cards, { href, cls = '', note } = {}) {
  const strip = h('.strip' + cls), faces = () => [...strip.children].map(face);
  const turn = way => {
    const first = strip.children[0], step = first.nextElementSibling ? first.nextElementSibling.offsetLeft - first.offsetLeft : first.offsetWidth;
    const room = strip.clientWidth - 2 * parseFloat(getComputedStyle(strip).paddingLeft);
    strip.scrollBy({ left: way * Math.max(1, Math.floor((room + 20) / step)) * step, behavior: calm.matches ? 'auto' : 'smooth' });
  };
  const arrow = (icon, label, way) => h('button.turn.' + icon, { type: 'button', tabindex: -1, 'aria-label': `${name}: ${label}`, hidden: true, onclick: () => turn(way) }, ico(icon));
  const prev = !TV && arrow('left', 'back', -1), next = !TV && arrow('right', 'more', 1);
  const sync = () => {
    if (TV) { places.set(name, strip.scrollLeft); return; }        // no arrows there, and measuring in every frame costs
    const max = strip.scrollWidth - strip.clientWidth, x = strip.scrollLeft;
    prev.hidden = x < 8; next.hidden = x > max - 8;
    places.set(name, x);
  };
  const el = h('section.shelf', h('.shead', h('h2', name), note && h('small', note), href && h('a.all', { href, 'aria-label': `See all: ${name}` }, 'See all', ico('right'))), h('.srow', strip, prev, next));
  el.put = list => {
    strip.replaceChildren(...list);
    faces().forEach((f, i) => { f.tabIndex = i ? -1 : 0; });
    if (TV && !places.get(name)) return;
    requestAnimationFrame(() => { if (places.get(name)) strip.scrollLeft = places.get(name); sync(); });
  };
  if (!TV) strip.addEventListener('focusin', e => { if (e.target.matches('.tile, .face')) faces().forEach(f => { f.tabIndex = f === e.target ? 0 : -1; }); });
  strip.addEventListener('scroll', sync, { passive: true });
  if (!TV) {
    const watch = new ResizeObserver(sync);
    watch.observe(strip);
    const forget = v.end(() => watch.disconnect());
    el.drop = () => { watch.disconnect(); forget(); };          // when another row takes its place
  }
  el.put(cards);
  return el;
}
export const face = tileEl => tileEl.querySelector('.face') || tileEl;

const reveal = el => { el.focus({ preventScroll: true }); (el.closest('.tile') || el).scrollIntoView({ inline: 'nearest', block: 'nearest', behavior: calm.matches ? 'auto' : 'smooth' }); };
// Arrow keys: along a row, and to the nearest card of the row above or below. In a wall, by line.
export function arrows(e) {
  const at = e.target.closest('.tile'), wall = at?.closest('.wall');
  if (!at || !e.key.startsWith('Arrow') || e.altKey || e.ctrlKey || e.metaKey) return;
  let to = null;
  if (wall) {
    const all = [...wall.querySelectorAll('.tile')], cols = all.filter(k => k.offsetTop === all[0].offsetTop).length;
    to = all[all.indexOf(at) + { ArrowRight: 1, ArrowLeft: -1, ArrowDown: cols, ArrowUp: -cols }[e.key]];
  } else if (e.key === 'ArrowRight') to = at.nextElementSibling; else if (e.key === 'ArrowLeft') to = at.previousElementSibling; else {
    const rows = [...document.querySelectorAll('.shelf .strip')].filter(s => s.querySelector('.tile')), row = rows[rows.indexOf(at.parentNode) + (e.key === 'ArrowDown' ? 1 : -1)];
    const mid = k => { const b = k.getBoundingClientRect(); return b.left + b.width / 2; }, x = mid(at);
    if (row) to = [...row.children].filter(k => mid(k) > 0 && mid(k) < innerWidth).sort((a, b) => Math.abs(mid(a) - x) - Math.abs(mid(b) - x))[0] || row.children[0];
    else if (e.key === 'ArrowUp') { const b = document.querySelector('.hero .acts .btn'); if (b) { e.preventDefault(); scrollTo({ top: 0, behavior: calm.matches ? 'auto' : 'smooth' }); b.focus({ preventScroll: true }); } return; }
  }
  if (to) { e.preventDefault(); reveal(face(to)); }
}

// Grey shapes in the place of what is still loading.
export const ghosts = (n, cls = '') => Array.from({ length: n }, () => h('.tile.ghost', { 'aria-hidden': 'true' }, h('span.poster' + cls)));
