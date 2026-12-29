// Small building blocks. Everything on screen is made with h(): text always becomes a text node, never HTML.
const NS = 'http://www.w3.org/2000/svg';
// tv.html: the same screens for a television (tv.js moves the focus, tv.css is its only stylesheet)
export const TV = document.documentElement.hasAttribute('data-tv');
const SHAPES = {
  play: '<path d="M7 4.5v15l12-7.5z" fill="currentColor"/>', pause: '<path d="M8 5v14M16 5v14" stroke-width="3.5"/>',
  down: '<path d="M12 4v11m-5-4.5 5 5 5-5M5 20h14"/>', search: '<circle cx="11" cy="11" r="6.5"/><path d="m16 16 4.5 4.5"/>',
  cc: '<rect x="3" y="5" width="18" height="14" rx="3"/><path d="M10 10.5a2 2 0 1 0 0 3M17 10.5a2 2 0 1 0 0 3"/>',
  back: '<path d="m14 5-7 7 7 7"/>', next: '<path d="M6 5v14l9-7z" fill="currentColor"/><path d="M18.5 5v14" stroke-width="3"/>',
  check: '<path d="m5 12.5 4.5 4.5L19 7.5"/>', full: '<path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/>', plus: '<path d="M12 5v14M5 12h14"/>',
  minus: '<path d="M5 12h14"/>', vol: '<path d="M4 9.5v5h3.5L12 18V6L7.5 9.5zM15.5 9a4 4 0 0 1 0 6M18 6.5a8 8 0 0 1 0 11"/>', mute: '<path d="M4 9.5v5h3.5L12 18V6L7.5 9.5zM16 9.5l5 5m0-5-5 5"/>',
  gear: '<path d="M4 7h9m5 0h2M4 17h2m5 0h9"/><circle cx="15.5" cy="7" r="2.5"/><circle cx="8.5" cy="17" r="2.5"/>', sound: '<path d="M5 9v6M9 6v12M13 9v6M17 4v16M21 10v4"/>',
  b10: '<path d="M4.5 12a7.5 7.5 0 1 0 2.6-5.7L4.5 8.6M4.5 4v4.6h4.6"/>', f10: '<path d="M19.5 12a7.5 7.5 0 1 1-2.6-5.7l2.6 2.3M19.5 4v4.6h-4.6"/>', home: '<path d="M4 11.5 12 4.5l8 7M6 10v9.5h12V10"/>', film: '<rect x="3.5" y="5" width="17" height="14" rx="2.5"/><path d="M8 5v14M16 5v14M3.5 12h17"/>',
  tv: '<rect x="3.5" y="6.5" width="17" height="11.5" rx="2.5"/><path d="M8.5 21h7M9 3l3 3.5L15 3"/>', compass: '<circle cx="12" cy="12" r="8.5"/><path d="m15.5 8.5-2 5-5 2 2-5z"/>',
  down1: '<path d="m6 9.5 6 6 6-6"/>', close: '<path d="m6 6 12 12M18 6 6 18"/>', left: '<path d="m14.5 5-7 7 7 7"/>', right: '<path d="m9.5 5 7 7-7 7"/>', eye: '<path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12z"/><circle cx="12" cy="12" r="3"/>',
  folder: '<path d="M3 7a2 2 0 0 1 2-2h4l2 2.5h8a2 2 0 0 1 2 2V17a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
};
export function ico(name) {
  const s = document.createElementNS(NS, 'svg');
  for (const [k, v] of Object.entries({ class: 'ico', viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', 'stroke-width': 2, 'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true' })) s.setAttribute(k, v);
  s.innerHTML = SHAPES[name];
  return s;
}

function add(el, kid) {
  if (kid == null || kid === false || kid === true) return;
  if (Array.isArray(kid)) kid.forEach(k => add(el, k));
  else el.append(kid);
}
// h('button.btn.pri', {onclick: …, disabled: true, width: '40%'}, 'Play')
export function h(tag, props, ...kids) {
  const [name, ...cls] = tag.split('.');
  const el = document.createElement(name || 'div');
  if (cls.length) el.className = cls.join(' ');
  if (props != null && (typeof props !== 'object' || props.nodeType || Array.isArray(props))) { kids.unshift(props); props = null; }
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k === 'width' && el.tagName !== 'INPUT') el.style.width = v;
    else if (k === 'value' || k === 'checked' || k === 'selected') el[k] = v;
    else if (k === 'data') Object.assign(el.dataset, v);
    else el.setAttribute(k, v === true ? '' : v);
  }
  add(el, kids);
  return el;
}
export const fill = (el, ...kids) => { el.replaceChildren(); add(el, kids); return el; };
export const dots = (...parts) => parts.filter(Boolean).flatMap((p, i) => i ? [h('i.dot'), p] : [p]);

let timer;
export function toast(text) {
  const e = document.getElementById('toast');
  e.textContent = text;
  // shown again as a popover each time: only then it lies above a dialog that was opened meanwhile
  try { if (e.matches(':popover-open')) e.hidePopover(); e.showPopover(); } catch { /* an older browser: it still shows, below dialogs */ }
  requestAnimationFrame(() => e.classList.add('on'));
  clearTimeout(timer);
  timer = setTimeout(() => e.classList.remove('on'), Math.max(3200, text.length * 60));
}

// -- the server ---------------------------------------------------------------------------------------------
export const me = { csrf: '', user: null, version: '', lost: () => {} };
export class ApiError extends Error { constructor(message, code) { super(message); this.code = code; } }
export async function api(method, path, body, opts = {}) {
  let r;
  try {
    r = await fetch(path, { method, credentials: 'same-origin', cache: 'no-store', ...opts,
      headers: { ...(body === undefined ? {} : { 'Content-Type': 'application/json' }), ...(method === 'GET' ? {} : { 'X-CSRF-Token': me.csrf }) },
      body: body === undefined ? undefined : JSON.stringify(body) });
  } catch (e) {
    if (e.name === 'AbortError') throw e;
    throw new ApiError("Kopyo can't be reached. Check your connection.", 0);
  }
  let data;
  try { data = await r.json(); } catch (e) {
    if (e.name === 'AbortError') throw e;
    if (r.ok) throw new ApiError('Kopyo did not return data. Reload the page to check your sign-in.', 0);
    data = {};
  }
  if (r.ok) return data;
  if (r.status === 401 && me.user) me.lost();
  throw new ApiError(typeof data.detail === 'string' ? data.detail : `Something went wrong (${r.status}).`, r.status);
}
// What the player still has to tell the server. Screens that show progress wait for it, but not for long.
export const saves = new Set();
export const settled = () => saves.size ? Promise.race([Promise.allSettled([...saves]), new Promise(ok => { setTimeout(ok, 2000); })]) : null;
export const get = (p, o) => api('GET', p, undefined, o), post = (p, b = {}) => api('POST', p, b), put = (p, b) => api('PUT', p, b), del = p => api('DELETE', p);
// Runs an action from a click: the button is busy meanwhile, errors become a message.
export async function act(btn, fn, done) {
  if (btn) btn.disabled = true;
  try { const v = await fn(); if (done) toast(done); return v; } catch (e) { toast(e.message); return undefined; } finally { if (btn) btn.disabled = false; }
}
export const button = (label, fn, cls = '', icon = '') => h('button.btn' + (cls ? '.' + cls : ''), { type: 'button', onclick: e => fn(e.currentTarget) }, icon && ico(icon), label);

// -- dialogs --------------------------------------------------------------------------------------------------
export function dialog(title, ...kids) {
  const d = h('dialog', { 'aria-label': title }, h('.dhead', h('h2', title), h('button.round', { type: 'button', 'aria-label': 'Close', title: 'Close', onclick: () => d.close() }, ico('close'))), ...kids);
  let down = null;
  d.addEventListener('pointerdown', e => { down = e.target; });
  d.addEventListener('click', e => { if (e.target === d && down === d) d.close(); });
  d.addEventListener('close', () => d.remove());
  document.body.append(d);
  d.showModal();
  if (d.contains(document.activeElement) && document.activeElement.closest('.dhead')) (d.querySelector('input:not([type=checkbox]),select,.formend button') || d).focus({ focusVisible: false });
  return d;
}
export function ask(title, text, yes, cls = 'pri', no = 'Cancel') {
  return new Promise(done => {
    let answer = false;
    const cancel = button(no, () => d.close(), 'quiet');
    const d = dialog(title, h('p', text), h('.formend', button(yes, () => { answer = true; d.close(); }, cls), cancel));
    cancel.focus();
    d.addEventListener('close', () => done(answer));
  });
}
export const addSwitch = (label, on, change, hint) => {
  const box = h('input', { type: 'checkbox', checked: on, role: 'switch', onchange: async () => { box.disabled = true; try { await change(box.checked); } catch (e) { box.checked = !box.checked; toast(e.message); } box.disabled = false; } });
  return h('label.sw', h('span', label, hint && h('small', hint)), box);
};
export const select = (options, value, onchange, label) => {
  const all = options.map(o => Array.isArray(o) ? o : [o, o]);
  if (value != null && !all.some(([v]) => String(v) === String(value))) all.push([value, String(value)]);
  const s = h('select', { 'aria-label': label, onchange: () => onchange?.(s.value) }, all.map(([v, t]) => h('option', { value: v }, t)));
  if (value != null) s.value = value;
  return s;
};
export const field = (label, name, props = {}, hint) => [h('label', { for: 'f-' + name }, label), hint && h('small', hint),
  h(props.rows ? 'textarea.in' : 'input.in', { id: 'f-' + name, name, autocomplete: 'off', spellcheck: 'false', ...props })];
export const values = form => Object.fromEntries([...new FormData(form)].map(([k, v]) => [k, typeof v === 'string' ? v : '']));

// -- words and numbers ------------------------------------------------------------------------------------------
export const plural = (n, one, many = one + 's') => `${n} ${n === 1 ? one : many}`;
export const span = s => { const m = Math.max(1, Math.round(s / 60)); return m < 60 ? `${m} min` : `${Math.floor(m / 60)} h${m % 60 ? ` ${m % 60} min` : ''}`; };
export const clock = s => { s = Math.max(0, Math.floor(s || 0)); const t = n => String(n).padStart(2, '0'); return s >= 3600 ? `${Math.floor(s / 3600)}:${t(Math.floor(s / 60) % 60)}:${t(s % 60)}` : `${Math.floor(s / 60)}:${t(s % 60)}`; };
export const speed = b => b >= 1e6 ? `${(b / 1048576).toFixed(1)} MB/s` : `${Math.round(b / 1024)} KB/s`;
export const size = b => b >= 1e12 ? `${(b / 1e12).toFixed(1)} TB` : b >= 1e9 ? `${Math.round(b / 1e9)} GB` : `${Math.round(b / 1e6)} MB`;
export const ago = t => { const s = Date.now() / 1000 - t; return !t ? 'never' : s < 90 ? 'just now' : s < 5400 ? `${Math.round(s / 60)} minutes ago` : s < 129600 ? `${Math.round(s / 3600)} hours ago` : new Date(t * 1000).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: s > 2e7 ? 'numeric' : undefined }); };
export const cap = s => s ? s[0].toUpperCase() + s.slice(1) : s;
const names = (() => { try { return new Intl.DisplayNames(['en'], { type: 'language' }); } catch { return null; } })();
export const language = code => { try { return code ? cap(names?.of(code) || code) : 'Unknown language'; } catch { return code; } };

// -- the room: a full-screen picture whose dark tone colours the page ----------------------------------------------
const room = document.getElementById('room'), tones = new Map(), NEUTRAL = '#141a1c';
export const art = (t, what) => t?.imdb ? `/api/img/${t.imdb}/${what}` + (t.art_variant && what !== 'backdrop' ? '?v=' + t.art_variant : '') : '';
function tone(img) {
  try {
    const c = document.createElement('canvas'), w = c.width = 24, x = (c.height = 14, c.getContext('2d', { willReadFrequently: true }));
    x.drawImage(img, 0, 0, w, 14);
    const d = x.getImageData(0, 4, 14, 10).data, sum = [0, 0, 0];
    let n = 0;
    for (let i = 0; i < d.length; i += 4) { const k = 1 + Math.max(d[i], d[i + 1], d[i + 2]) - Math.min(d[i], d[i + 1], d[i + 2]); n += k; for (let j = 0; j < 3; j++) sum[j] += d[i + j] * k; }
    const rgb = sum.map(v => v / n), f = Math.min(1, 40 / Math.max(...rgb, 1));
    return `rgb(${rgb.map(v => Math.round(v * f + 6)).join(' ')})`;
  } catch { return ''; }
}
// A picture decoded away from the page's own thread, so that a slow TV keeps moving meanwhile.
export async function bitmap(url, size) {
  const r = await fetch(url, { credentials: 'same-origin' });
  if (!r.ok) throw new Error('no picture');
  return createImageBitmap(await r.blob(), size);
}
// For a TV the fading edges are drawn into the picture once. As a CSS mask they are worked out again in every frame of a fade,
// and a colour that changes on <body> repaints everything. Here each picture lies on its own colour, and only opacity moves.
function scene(pic) {
  const c = h('canvas'), w = c.width = 1280, hh = c.height = 720, x = c.getContext('2d'), k = Math.max(w / pic.width, hh / pic.height);
  x.drawImage(pic, (w - pic.width * k) / 2, (hh - pic.height * k) * 0.2, pic.width * k, pic.height * k);
  x.globalCompositeOperation = 'destination-in';
  for (const [to, stops] of [[[w, 0], [[0, 0], [0.38, 0.67], [0.62, 1]]], [[0, hh], [[0.42, 1], [0.97, 0]]]]) {
    const g = x.createLinearGradient(0, 0, ...to);
    for (const [at, a] of stops) g.addColorStop(at, `rgba(0,0,0,${a})`);
    x.fillStyle = g; x.fillRect(0, 0, w, hh);
  }
  return c;
}
async function enterTV(url, mine) {
  let pic = null, el = null;
  if (url) try { pic = await bitmap(url, { resizeWidth: 1280, resizeQuality: 'medium' }); } catch { /* the colour alone */ }
  if (mine === want) {
    if (pic && !tones.has(url)) tones.set(url, tone(pic));
    const deep = pic && tones.get(url) || NEUTRAL, old = [...room.children];
    el = h('.scene', pic && scene(pic));
    el.style.backgroundColor = deep;
    room.dataset.url = url;
    room.style.setProperty('--deep', deep);
    room.append(el);
    setTimeout(() => old.forEach(x => x.remove()), 700);
  }
  pic?.close();
}
let want = 0;
export async function enter(t, blur = false) {
  const url = art(t, 'backdrop'), mine = ++want;
  room.className = blur ? 'blur' : t && !url ? 'none' : '';
  if (room.dataset.url === url) return;
  if (TV) { await enterTV(url, mine); return; }
  const img = new Image();
  img.alt = '';
  if (url) { img.src = url; try { await img.decode(); } catch { img.removeAttribute('src'); } }
  if (mine !== want) return;
  room.dataset.url = url;
  const old = [...room.children];
  if (img.getAttribute('src')) {
    if (!tones.has(url)) tones.set(url, tone(img));
    room.append(img);
  } else old.forEach(x => x.classList.add('out'));
  setTimeout(() => old.forEach(x => x.remove()), 900);
  document.body.style.setProperty('--deep', tones.get(url) || NEUTRAL);
}
export function plainRoom() { want++; room.replaceChildren(); room.dataset.url = ''; room.className = 'plain'; document.body.style.removeProperty('--deep'); room.style.removeProperty('--deep'); }
// Further down the page the picture gives way to its colour, so that rows and text stay easy to read.
export const dimRoom = by => room.style.setProperty('--dim', by);
