// Start, sign-in, and which screen is shown. Screens return {el, stop?}; `view` gives them timers that end with them.
import { TV, act, button, dimRoom, enter, field, fill, get, h, ico, me, plainRoom, post, toast, values } from './ui.js';
import { ghosts, forgetPlaces } from './cards.js';
import { home } from './home.js';
import { browse, discover } from './browse.js';
import { title } from './title.js';
import { play } from './player.js';
import { account, admin, agents } from './admin.js';

const app = document.getElementById('app');
let shown = null, last = '', drawing = 0;

const TABS = [['home', 'Home', 'home'], ['movies', 'Movies', 'film'], ['shows', 'Shows', 'tv'], ['discover', 'Discover', 'compass'], ['admin', 'Admin', 'gear']];
// The name and the account on top; the tabs are beside them on wide screens and at the bottom of phones.
function topbar(at) {
  const u = me.user, find = () => { if (location.hash === '#/discover/search') document.querySelector('.search input')?.focus(); };
  return [h('header.top', h('a.brand', { href: '#/home', 'aria-label': 'Kopyo home' }, 'kopyo'), banner, h('.side', h('a.round', { href: '#/discover/search', 'aria-label': 'Search', title: 'Search', onclick: find }, ico('search')),
    h('a.me', { href: '#/account', title: 'Your account', 'aria-label': `Your account, ${u.username}`, 'aria-current': at === 'account' && 'page' }, h('i.av', u.username[0]), h('span', u.username)))),
  h('nav.tabs', { 'aria-label': 'Main' }, TABS.filter(([k]) => k !== 'admin' || u.role === 'admin' && !TV).map(([k, t, i]) => h('a', { href: '#/' + k, 'aria-current': k === at && 'page', onclick: () => { if (location.hash === '#/' + k) scrollTo({ top: 0, behavior: 'smooth' }); } }, ico(i), h('span', t))))];
}

const SCREENS = {
  home: v => home(v), discover: (v, x) => discover(v, x), movies: (v, x) => browse(v, 'movies', x), shows: (v, x) => browse(v, 'shows', x), library: (v, x) => browse(v, 'library', x), title: (v, k) => title(v, k),
  play: (v, id) => play(v, Number(id), last), admin: v => admin(v), agents: v => agents(v), account: v => account(v, session),
};
// What stands there while a screen loads, in its shape.
const waiting = name => name === 'play' ? h('main.player', h('.wait')) : ['home', 'title'].includes(name) ? h('main.ghosts', h('section.hero', h('.info', h('i.g.g-logo'), h('i.g.g-line'), h('i.g.g-line.short'), h('i.g.g-btn'))), name === 'home' && h('.shelves', h('section.shelf', h('.shead', h('i.g.g-head')), h('.srow', h('.strip.big', ghosts(6, '.wide'))))))
  : ['movies', 'shows', 'library', 'discover'].includes(name) ? h('main.page', h('.phead', h('i.g.g-head')), h('i.g.g-tools'), h('.wall', ghosts(24))) : h('main.adm', h('i.g.g-panel'), h('i.g.g-panel'));

// Each entry of the browser's history has a number, so that going back leads to the same place on the page.
history.scrollRestoration = 'manual';
const visits = new Map();
let preferences = {};
let entry = 0, serial = Date.now();
addEventListener('scroll', () => {
  if (TV && document.body.dataset.view !== 'title') return;      // nothing there depends on it
  document.body.classList.toggle('scrolled', scrollY > 12);
  dimRoom(['home', 'title'].includes(document.body.dataset.view) ? Math.min(0.9, scrollY / (innerHeight * 0.75)).toFixed(3) : 0);
}, { passive: true });

async function draw() {
  if (!me.user) return;
  const mine = ++drawing, [, name = 'home', arg = ''] = (location.hash || '#/home').split('/');
  const go = Object.hasOwn(SCREENS, name) && !(['admin', 'agents'].includes(name) && (TV || me.user.role !== 'admin')) ? name : 'home';
  if (shown?.ready) {
    visits.delete(entry);
    visits.set(entry, { y: scrollY, state: shown.state });
    // Discover keeps whole pages of results for instant Back navigation.
    if (visits.size > 30) visits.delete(visits.keys().next().value);
  }
  const visit = visits.get(history.state?.n), back = !!visit;
  entry = history.state?.n || ++serial;
  history.replaceState({ n: entry }, '');
  shown?.stop();
  const timers = new Set();
  // A screen may still be loading when the next one is opened: what it does after that must have no effect.
  const ends = new Set(), view = { alive: true, back, state: visit?.state || {}, preferences,
    every(ms, fn) { if (view.alive) { const t = setInterval(() => { if (!document.hidden) fn(); }, ms); timers.add(t); return () => { clearInterval(t); timers.delete(t); }; } return () => {}; },
    end(fn) { if (view.alive) ends.add(fn); else fn(); return () => ends.delete(fn); },
    enter(t, blur) { if (view.alive) enter(t, blur); }, name(s) { if (view.alive) document.title = `${s} · Kopyo`; } };
  shown = { state: view.state, stop() { if (!view.alive) return; view.alive = false; timers.forEach(clearInterval); ends.forEach(f => f()); } };
  document.querySelectorAll('dialog').forEach(d => d.close());
  if (go !== 'play') last = location.hash || '#/home';
  document.title = 'Kopyo';
  const at = go === 'agents' ? 'admin' : go;
  const put = (...els) => {
    document.body.dataset.view = go;
    fill(app, go !== 'play' && topbar(at), els);
    if (go === 'play') app.querySelector('.player header div')?.append(banner);
  };
  const slow = setTimeout(() => { if (mine === drawing) { put(waiting(go)); scrollTo(0, 0); } }, 160);        // quick answers need no grey shapes
  let el;
  try { el = await SCREENS[go](view, decodeURIComponent(arg)); } catch (e) {
    if (!me.user || mine !== drawing) return;
    clearTimeout(slow);
    enter(null);
    document.body.dataset.view = 'oops';
    fill(app, topbar(at), h('main.page', h('.empty.tall', h('h1', e.code === 404 ? 'That is not here' : 'This did not load'), h('p', e.message),
      h('.acts', button('Try again', draw, 'pri'), h('a.btn', { href: '#/home' }, 'Home')))));
    return;
  } finally { clearTimeout(slow); }
  if (mine !== drawing || !el) return;
  put(el);
  scrollTo(0, visit?.y || 0);
  dispatchEvent(new Event('scroll'));
  shown.ready = true;
  view.shown?.();
  dispatchEvent(new CustomEvent('kopyo:shown', { detail: { entry, back } }));
}
addEventListener('keydown', e => {
  if (e.key !== '/' || e.ctrlKey || e.metaKey || !me.user || document.body.dataset.view === 'play' || document.querySelector('dialog[open]') || e.target.closest?.('input,textarea,select')) return;
  e.preventDefault();
  const box = document.querySelector('.search input');
  if (box) box.focus(); else location.hash = '#/discover/search';
});

// -- the doors: first run, sign in, second step ----------------------------------------------------------------
function gate(heading, text, fields, label, submit, extra) {
  plainRoom();
  document.body.dataset.view = 'gate';
  const err = h('p.err', { role: 'alert', hidden: true }), go = h('button.btn.pri', label);
  const form = h('form.stack', { onsubmit: async e => {
    e.preventDefault();
    go.disabled = true; err.hidden = true;
    try { await submit(values(form)); await session(); } catch (x) { err.textContent = x.message; err.hidden = false; (form.querySelector('.peek input') || form.querySelector('input'))?.select(); }
    go.disabled = false;
  } }, h('span.brand', 'kopyo'), h('h1', heading), h('p', text), fields, err, go, extra);
  for (const i of form.querySelectorAll('input[type=password]')) {       // typed on a phone or a TV, it helps to see it
    const eye = h('button.round', { type: 'button', 'aria-label': 'Show the password', 'aria-pressed': 'false', title: 'Show the password', onclick: () => { const on = i.type === 'password'; i.type = on ? 'text' : 'password'; eye.setAttribute('aria-pressed', String(on)); i.focus(); } }, ico('eye')), wrap = h('.peek');
    i.replaceWith(wrap); wrap.append(i, eye);
  }
  fill(app, h('main.gate', form));
  if (!TV) form.querySelector('input')?.focus();           // there the keyboard would open at once
}
const NAME = { autocomplete: 'username', autocapitalize: 'none', maxlength: 64, required: true };

// Carry the same status line between the navigation and playback headers.
const banner = h('div.adm-status', { role: 'status' });
let finished = null, currentJob = '', polling = false;
function showActivity(jobs) {
  const outcomes = jobs.filter(j => j.finished);
  const active = jobs.filter(j => !j.finished).sort((a, b) => a.id.localeCompare(b.id));
  if (!finished) finished = new Set(outcomes.map(j => j.id));
  for (const id of finished) if (!outcomes.some(j => j.id === id)) finished.delete(id);
  const result = outcomes.find(j => !finished.has(j.id));
  let text = '';
  if (result) {
    finished.add(result.id);
    text = result.text;
  } else if (active.length) {
    const i = (active.findIndex(j => j.id === currentJob) + 1) % active.length;
    currentJob = active[i].id;
    text = active[i].text + (active.length > 1 ? `  (${i + 1}/${active.length})` : '');
  }
  if (banner.textContent !== text) banner.textContent = text;
  app.classList.toggle('show-activity', !!text);
}
async function activity() {
  if (!me.user || document.hidden || polling) return;
  const viewer = me.user;
  polling = true;
  try {
    const jobs = await get('/api/adm/activity');
    if (viewer === me.user && !document.hidden) showActivity(jobs);
  } catch { /* transient failure or older server */ }
  finally { polling = false; }
}
setInterval(activity, 6000);
document.addEventListener('visibilitychange', activity);

function resetSession() {
  finished = null; currentJob = ''; banner.textContent = ''; app.classList.remove('show-activity');
  shown?.stop(); shown = null; drawing++;
  visits.clear(); preferences = {}; last = ''; forgetPlaces();
  document.querySelectorAll('dialog').forEach(d => d.close());
  me.user = null; me.csrf = '';
  document.title = 'Kopyo';
  document.body.dataset.view = 'gate';
}

export async function session() {
  let s;
  try { s = await get('/api/session'); } catch (e) {
    resetSession();
    plainRoom();
    return fill(app, h('main.gate', h('form', h('span.brand', 'kopyo'), h('h1', 'No connection'), h('p', e.message), button('Try again', session, 'pri'))));
  }
  if (!s.user || me.user?.id !== s.user.id) resetSession();
  me.csrf = s.csrf || ''; me.user = s.user || null; me.version = s.version || '';
  if (me.user) { activity(); return draw(); }
  if (s.setup_needed) {
    if (s.setup_problem) return gate('Almost there', s.setup_problem, null, 'Try again', async () => {});
    return gate('Create the admin account', "You're the first one here, so this account runs the server. You can add everyone else later.",
      [field('Username', 'username', { ...NAME, pattern: '[A-Za-z0-9_.@\\-]+', title: 'Letters, digits and . _ @ -' }),
        field('Password', 'password', { type: 'password', autocomplete: 'new-password', required: true, minlength: 10, maxlength: 256 }, 'At least 10 characters')],
      'Create account', v => post('/api/setup', v));
  }
  if (s.totp_needed) {
    return gate('One more step', 'Enter the code from your authenticator app.',
      field('Code', 'code', { inputmode: 'numeric', autocomplete: 'one-time-code', required: true, maxlength: 12 }), 'Continue', v => post('/api/login/totp', { code: v.code.replace(/\s/g, '') }),
      button('Use another account', b => act(b, async () => { await post('/api/logout'); await session(); }), 'quiet'));
  }
  return gate('Welcome back', 'Sign in to keep watching.', [field('Username', 'username', NAME),
    field('Password', 'password', { type: 'password', autocomplete: 'current-password', required: true, maxlength: 256 })], 'Sign in', v => post('/api/login', v));
}

let checking = false;
me.lost = async () => {            // a 401: the session ended, or only a password was wrong
  if (checking) return;
  checking = true;
  try { const s = await get('/api/session'); if (!s.logged_in) { me.user = null; toast('Please sign in again'); await session(); } } catch { /* offline: the next click tells */ }
  checking = false;
};
addEventListener('hashchange', draw);
addEventListener('kopyo:redraw', draw);
session();
