// Kopyo on a television: moves the focus with the remote control. The screens are the ones of the page (app.js).
import { button, dialog, h, ico, saves, toast } from './ui.js';

const html = document.documentElement, app = document.getElementById('app'), tizen = window.tizen;
if (new URLSearchParams(location.search).get('hdr') === '1') html.setAttribute('data-hdr', '');       // the TV app knows, the browser does not
const MEDIA = ['MediaPlayPause', 'MediaPlay', 'MediaPause', 'MediaStop', 'MediaFastForward', 'MediaRewind', 'MediaTrackNext', 'MediaTrackPrevious'];
for (const k of MEDIA) try { tizen.tvinputdevice.registerKey(k); } catch { /* not a Samsung TV, or a remote without that key */ }

// By number: the names differ between TVs, and some have none.
const KEYS = { 37: 'left', 38: 'up', 39: 'right', 40: 'down', 13: 'ok', 10009: 'back', 27: 'back', 415: 'play', 19: 'pause', 10252: 'toggle', 413: 'stop', 417: 'forward', 412: 'rewind',
  10233: 'next', 10232: 'previous', 65376: 'done', 65385: 'cancel' };
const NAMES = { MediaPlay: 'play', MediaPause: 'pause', MediaPlayPause: 'toggle', MediaStop: 'stop', MediaFastForward: 'forward', MediaRewind: 'rewind', MediaTrackNext: 'next', MediaTrackPrevious: 'previous', XF86Back: 'back', GoBack: 'back' };

// -- what can have the focus ----------------------------------------------------------------------------------------
const CAN = 'a[href],button,input,select,textarea,[role=slider]', NOT = '.turn,a.cap,.brand,.wipe,.vol,.mute,.peek .round';
const isText = el => el.matches('textarea,input:not([type=checkbox]):not([type=radio]):not([type=range])');
const player = () => document.body.dataset.view === 'play' && app.querySelector('.player video')?.parentNode || null;       // not the empty one shown while it loads
const scope = () => [...document.querySelectorAll('dialog[open]')].pop() || player()?.querySelector('.oops:not([hidden])') || player()?.querySelector('.menu') || document.body;
const usable = el => !!el && el.isConnected && !el.disabled && !el.closest('[hidden]') && el.getClientRects().length > 0;
const all = (root = scope()) => [...root.querySelectorAll(CAN)].filter(el => !el.matches(NOT) && usable(el));
const face = card => card.querySelector('.face') || card;
const cardsOf = strip => [...strip.children].filter(c => !c.classList.contains('ghost')).map(face);
const current = () => { const el = document.activeElement; return el && el !== document.body && usable(el) && scope().contains(el) ? el : null; };

let last = null, untouched = true, entry = 0, firstEntry = 0;
const places = new Map();                       // per entry of the history: what had the focus, for coming back

// Screens rebuild parts of themselves every few seconds. Enough about an element to find the one that took its place.
const words = el => (el.getAttribute('aria-label') || el.textContent || el.name || '').trim().slice(0, 60).replace(/\d+%/, '%').replace(/^Mark as watched$/, 'Watched').replace(' not watched', ' watched');
function describe(el) {
  const tile = el.closest('.tile'), shelf = el.closest('.shelf');
  return { tag: el.tagName, words: words(el), key: tile?.dataset.key, shelf: shelf?.querySelector('h2')?.textContent, group: el.parentElement?.className };
}
function find(d) {
  const list = all();
  if (d.key) {
    const same = list.filter(el => el.closest('.tile')?.dataset.key === d.key);
    return same.find(el => el.closest('.shelf')?.querySelector('h2')?.textContent === d.shelf) || same[0] || null;
  }
  // only the same thing: what merely stands in its place may do something else (Cancel becomes Try again)
  return list.find(el => el.tagName === d.tag && el.parentElement?.className === d.group && words(el) === d.words) || null;
}
// Where to begin on a screen. `null` while it is still empty.
function first() {
  const root = scope();
  if (root !== document.body) return root.querySelector('[aria-checked=true]') || all(root).find(el => !el.closest('.dhead')) || all(root)[0] || null;
  // Stop at the first usable action instead of measuring every poster on Home.
  for (const el of root.querySelectorAll('.info .acts .btn, .empty .btn, .gate .in, .wall .tile, .adm .btn')) {
    if (el.matches(CAN) && !el.matches(NOT) && usable(el)) return el;
  }
  return null;
}

function focus(el, slow) {
  if (!el) return false;
  if (isText(el) && !editing(el)) el.readOnly = true;              // else the keyboard would open on the way past it
  el.focus({ preventScroll: true });
  reveal(el, slow);
  return true;
}

// -- keeping the focus in view -----------------------------------------------------------------------------------------
const glide = (el, by, slow) => el.scrollTo({ ...by, behavior: slow ? 'auto' : 'smooth' });
function reveal(el, held) {
  if (el.closest('.top')) { el.scrollIntoView({ block: 'nearest' }); return; }
  if (player() && !el.closest('dialog')) { if (el.closest('.menu')) el.scrollIntoView({ block: 'nearest' }); return; }
  const strip = el.closest('.strip'), shelf = el.closest('.shelf'), b = el.getBoundingClientRect();
  if (strip) { const c = (el.closest('.tile') || el).getBoundingClientRect(); glide(strip, { left: Math.max(0, strip.scrollLeft + c.left - strip.getBoundingClientRect().left - parseFloat(getComputedStyle(strip).paddingLeft)) }, held); }
  const box = el.closest('dialog,.picker,.seas');
  if (box) { el.scrollIntoView({ block: 'center', inline: 'center' }); if (el.closest('dialog')) return; }
  const home = el.closest('.home');
  // Home: the title on top stays, the rows pass below it, and those above the chosen one are out of the way
  if (home) for (const s of home.querySelectorAll('.shelf')) s.classList.toggle('past', !!shelf && !!(s.compareDocumentPosition(shelf) & 4));
  const top = el.closest('.top,.tabs,.info,.hero,.phead') ? 0 : home && shelf ? scrollY + shelf.getBoundingClientRect().top - parseFloat(getComputedStyle(home).paddingTop) : scrollY + b.top + b.height / 2 - innerHeight * 0.52;
  glide(window, { top: Math.max(0, top) }, held);
}

// -- arrows --------------------------------------------------------------------------------------------------------------
// Enter the sidebar from the first item in a row. Right returns to that item, even far down Home.
let returnTo = null;
function sidebar(from) {
  returnTo = from;
  return focus(app.querySelector('.top [aria-current]') || app.querySelector('.tabs a'));
}
function move(way, held) {
  const from = current();
  if (!from) return focus(last && find(last) || first() || all()[0]);
  const strip = from.closest('.strip'), side = way === 'left' || way === 'right';
  const rail = from.closest('.top');
  if (rail) {
    if (way === 'right') return focus(usable(returnTo) ? returnTo : first() || all(app.querySelector('main'))[0]);
    if (way === 'left') return false;
    const links = all(rail);
    return focus(links[links.indexOf(from) + (way === 'down' ? 1 : -1)], held);
  }
  if (strip && side) {
    const cards = cardsOf(strip), to = cards[cards.indexOf(from) + (way === 'right' ? 1 : -1)];
    if (!to && way === 'left') return sidebar(from);
    return focus(to || way === 'right' && strip.closest('.shelf').querySelector('.all'), held);
  }
  if (way === 'left' && from.matches('.all')) return focus(cardsOf(from.closest('.shelf').querySelector('.strip')).pop());
  const f = from.getBoundingClientRect(), list = [];
  for (const el of all()) {
    if (el === from || el.closest('.top') || el.matches('.all') && !side) continue;
    const r = el.getBoundingClientRect();
    if (el.closest('.strip') && (r.left < -4 || r.right > innerWidth + 4)) continue;
    const cross = side ? Math.max(0, r.top - f.bottom, f.top - r.bottom) : Math.max(0, r.left - f.right, f.left - r.right);
    const lap = side ? Math.min(r.bottom, f.bottom) - Math.max(r.top, f.top) : 0, small = Math.min(side ? r.width : r.height, side ? f.width : f.height) * 0.3;
    const gap = { left: f.left - r.right, right: r.left - f.right, up: f.top - r.bottom, down: r.top - f.bottom }[way];
    if (gap < -small) continue;
    const beside = side && lap < Math.min(r.height, f.height) * 0.25;
    if (beside && !(from.closest('.duo') && el.closest('.duo') && el.closest('.col') !== from.closest('.col'))) continue;
    const off = side ? Math.abs(r.top + r.height / 2 - f.top - f.height / 2) : Math.abs(r.left + r.width / 2 - f.left - f.width / 2);
    list.push([Math.max(0, gap) + cross * (side ? 1 : 0.6) + off * 0.05 + (beside ? 4000 : 0), el]);
  }
  list.sort((a, b) => a[0] - b[0]);
  let to = list[0]?.[1];
  if (!to) {                                    // nothing to choose there, but perhaps something to read
    if (way === 'left' && scope() === document.body) return sidebar(from);
    if (!side && scope() === document.body) glide(window, { top: scrollY + innerHeight * (way === 'down' ? 0.5 : -0.5) });
    return false;
  }
  for (const [group, on] of [['.tabs', '[aria-current]'], ['.seas', '.on'], ['.seg', '.on']]) if (to.closest(group) && !from.closest(group)) to = to.closest(group).querySelector(on) || to;
  return focus(to, held);
}

// -- typing: OK opens the TV's keyboard, Done goes on to the next field -------------------------------------------------------
let typing = null;
const editing = el => typing === el;
function edit(el) {
  typing = el;
  el.readOnly = false;
  el.blur(); el.focus({ preventScroll: true });
  el.setSelectionRange?.(el.value.length, el.value.length);
}
function finish(done) {
  const el = typing;
  typing = null;
  if (!el) return;
  el.readOnly = true;
  if (!done || !el.isConnected) return;
  const form = el.closest('form');
  if (!form) { last = null; focus(first()); return; }       // a search: on to what it found
  const next = [...form.querySelectorAll('input')].filter(usable), to = next[next.indexOf(el) + 1];
  if (to && isText(to)) { focus(to); edit(to); } else focus(form.querySelector('.btn.pri'));
}

// A list of our own: the browser's drop-down does not follow every remote control.
function choose(sel) {
  const d = dialog(sel.getAttribute('aria-label') || 'Choose', h('.picker', [...sel.options].map((o, i) => h('button.opt', { type: 'button', role: 'menuitemradio', 'aria-checked': String(i === sel.selectedIndex), onclick: () => {
    const changed = i !== sel.selectedIndex;
    d.close(); focus(sel);
    if (changed) { sel.selectedIndex = i; sel.dispatchEvent(new Event('change', { bubbles: true })); }
  } }, ico('check'), h('span', o.textContent)))));
  focus(first(), true);
}

function press(el) {
  if (!el) return move('down');
  if (el.matches('select')) return choose(el);
  if (isText(el)) return edit(el);
  return el.click();
}

// -- back ------------------------------------------------------------------------------------------------------------------
let leaving = false;
// Without Tizen's functions: step by step back to the TV app's own first page, which ends the app. How many steps that takes
// the browser does not say (its count includes the ones ahead), and after a long evening it has forgotten the first ones.
addEventListener('popstate', e => { if (leaving) { e.stopImmediatePropagation(); history.back(); } });
addEventListener('hashchange', e => { if (leaving) e.stopImmediatePropagation(); });
async function quit() {
  if (leaving) return;
  await Promise.race([Promise.allSettled([...saves]), new Promise(ok => { setTimeout(ok, 1500); })]);
  try { tizen.application.getCurrentApplication().exit(); return; } catch { /* a page from a server may not */ }
  leaving = true;
  history.back();
  setTimeout(() => { leaving = false; dispatchEvent(new Event('kopyo:redraw')); toast('Hold the Back button to close Kopyo'); }, 3000);
}
function back() {
  const open = [...document.querySelectorAll('dialog[open]')].pop();
  if (open) return open.close();
  const view = document.body.dataset.view === 'gate' ? 'gate' : (location.hash || '#/home').split('/')[1], here = current();       // where we are going counts, also while it loads
  if (view === 'home' && here?.closest('.shelf')) return focus(first());
  if (view !== 'home' && view !== 'gate' && history.state?.n !== firstEntry) return history.back();
  if (view !== 'home' && view !== 'gate') { location.hash = '#/home'; return undefined; }
  const d = dialog('Leave Kopyo?', h('.formend', button('Leave', () => { d.close(); quit(); }, 'pri'), button('Stay', () => d.close(), 'quiet')));
  return focus(first());
}

// -- the player ----------------------------------------------------------------------------------------------------------------
// It listens to a keyboard already: the remote control presses those keys, and moves among its buttons when they show.
const type = key => document.dispatchEvent(new KeyboardEvent('keydown', { key }));
let resting = 0;
const show = root => { root.dispatchEvent(new PointerEvent('pointermove', { pointerType: 'mouse' })); rest(); };
const hide = root => { document.activeElement?.blur(); root.classList.add('idle'); };
function rest() {
  clearTimeout(resting);
  resting = setTimeout(() => { const root = player(); if (!root) return; if (root.querySelector('.menu,.oops:not([hidden])') || root.querySelector('video').paused) rest(); else hide(root); }, 4500);
}
function watch(root, key, held) {
  const menu = root.querySelector('.menu'), oops = root.querySelector('.oops:not([hidden])'), idle = root.classList.contains('idle'), at = current(), track = root.querySelector('.track'), video = root.querySelector('video');
  if (oops) { if (key === 'back') history.back(); else if (key === 'ok') press(at || first()); else move(key); return; }
  if (menu && /^(back|ok|left|right|up|down)$/.test(key)) {
    if (key === 'back') { type('Escape'); show(root); } else if (key === 'ok') {
      const was = at && describe(at);           // the menu is drawn again: stay on the same button, to press it once more
      press(at);
      if (root.querySelector('.menu')) focus(was && find(was) || current() || first());
    } else move(key, held);
    rest();
    return;
  }
  const seek = by => { type(by < 0 ? 'ArrowLeft' : 'ArrowRight'); show(root); track.focus(); };
  const skip = root.querySelector('.skip');
  switch (key) {
    case 'toggle': type('k'); break;
    case 'play': if (video.paused) type('k'); break;
    case 'pause': if (!video.paused) type('k'); break;
    case 'stop': type('Escape'); return;
    case 'forward': seek(1); return;
    case 'rewind': seek(-1); return;
    case 'next': type('n'); break;
    case 'previous': type('Home'); break;
    case 'back': if (idle || video.paused && !at) { type('Escape'); return; } hide(root); return;
    case 'left': case 'right': if (idle || !at || at === track) { seek(key === 'left' ? -1 : 1); return; } move(key, held); break;
    case 'ok': if (skip && (idle || !at)) skip.click(); else if (idle || !at || at === track) type('k'); else press(at); break;
    case 'up': if (idle || !at) track.focus(); else if (at === track) skip?.focus(); else if (!at.matches('.skip')) track.focus(); break;
    case 'down': if (idle || !at || at === track) root.querySelector('.ctl button').focus(); else if (at.matches('.skip')) track.focus(); break;
    default: return;
  }
  show(root);
}

// -- keys ------------------------------------------------------------------------------------------------------------------------
let moved = 0;
addEventListener('keydown', e => {
  if (!e.isTrusted && e.target === document) return;      // our own, on the way to the player
  const key = KEYS[e.keyCode] || NAMES[e.key];
  if (!key) return;
  if (typing) {
    if (key === 'done' || key === 'ok') finish(true); else if (key === 'cancel' || key === 'back') finish(false); else if (key === 'up' || key === 'down') { finish(false); move(key); } else return;
    e.preventDefault(); e.stopImmediatePropagation();
    return;
  }
  e.preventDefault(); e.stopImmediatePropagation();
  untouched = false;
  const arrow = /left|right|up|down/.test(key);
  if (e.repeat) {                               // held down: as fast as the picture can follow, and nothing else repeats
    if (!arrow || Date.now() - moved < 110) return;
  }
  moved = Date.now();
  const root = player();
  if (root && !document.querySelector('dialog[open]')) watch(root, key, e.repeat);
  else if (arrow) move(key, e.repeat); else if (key === 'ok') { if (Date.now() - shifted > 700) press(current()); } else if (key === 'back') back();
  else if (key === 'play' || key === 'toggle') {             // plays what is chosen, opens a poster, and never starts a download
    const at = current(), go = at?.closest('.tile') || at?.matches('.ep') ? at : at?.closest('.info') && app.querySelector('.info .acts .watch');
    go?.click();
  }
}, true);
addEventListener('keyup', e => { if (KEYS[e.keyCode] === 'ok' && !typing) { e.preventDefault(); e.stopImmediatePropagation(); } }, true);

document.addEventListener('focusin', e => {
  if (e.target.matches?.(CAN) && !player()) { last = describe(e.target); if (scope() === document.body) places.set(entry, last); }
  if (e.target.matches?.('input') && isText(e.target) && !editing(e.target)) e.target.readOnly = true;
});
document.addEventListener('focusout', e => { if (typing === e.target && e.relatedTarget) { typing = null; e.target.readOnly = true; } });

addEventListener('kopyo:shown', e => {
  returnTo = null;     // the sidebar must not retain the previous screen and its posters
  entry = e.detail.entry; firstEntry = firstEntry || entry; untouched = true; typing = null;
  if (player()) { document.activeElement?.blur(); rest(); return; }
  const was = e.detail.back && places.get(entry), search = !was && location.hash === '#/discover/search' && app.querySelector('.search input');
  last = null;
  if (search) { focus(search); edit(search); } else focus(was && find(was) || first(), true);
});

// Whatever took the focus away (a rebuilt row, a closed dialog, a button that is busy), give it back.
let waited = 0, shifted = 0;
setInterval(() => {
  if (document.hidden) return;
  if (typing && !typing.isConnected) typing = null;
  if (player() && scope() === document.body || typing) return;
  const here = current();
  if (here) {
    waited = 0;
    if (untouched && here.closest('.top,.tabs')) focus(first(), true);       // the posters came after the screen
    return;
  }
  if (document.activeElement?.disabled && waited++ < 40) return;
  const same = last && scope() === document.body && find(last), to = same || first() || (scope() === document.body ? app.querySelector('.tabs [aria-current]') || all()[0] : null);
  if (!same && !untouched && scope() === document.body) shifted = Date.now();         // an OK on its way was meant for something else
  focus(to, true);
}, 200);

// A TV shows its screen saver after some minutes unless it is told that something plays.
document.addEventListener('playing', () => saver(false), true);
for (const what of ['pause', 'ended', 'emptied']) document.addEventListener(what, () => saver(true), true);
function saver(on) {
  try { const a = window.webapis.appcommon; a.setScreenSaver(on ? a.AppCommonScreenSaverState.SCREEN_SAVER_ON : a.AppCommonScreenSaverState.SCREEN_SAVER_OFF); } catch { /* not there on every TV: the video itself keeps it awake */ }
}

import('./tv-app.js');
