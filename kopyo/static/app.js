// Start, sign-in, and which screen is shown. Screens return {el, stop?}; `view` gives them timers that end with them.
import { api, button, enter, field, fill, get, h, me, plainRoom, post, toast, values } from './ui.js';
import { browse, discover, home, title } from './browse.js';
import { play } from './player.js';
import { account, admin, agents } from './admin.js';

const app = document.getElementById('app');
let shown = null, last = '#/home', drawing = 0;

const TABS = [['home', 'Home'], ['discover', 'Discover'], ['admin', 'Admin']];
export function topbar(at) {
  const u = me.user;
  return h('header.top', h('a.brand', { href: '#/home', 'aria-label': 'Kopyo home' }, 'kopyo'),
    h('nav.tabs', { 'aria-label': 'Main' }, TABS.filter(([k]) => k !== 'admin' || u.role === 'admin').map(([k, t]) => h('a', { href: '#/' + k, 'aria-current': k === at && 'page' }, t))),
    h('a.me', { href: '#/account', title: 'Your account' }, h('i.av', u.username[0]), h('span', u.username)));
}

const SCREENS = {
  home: v => home(v), discover: v => discover(v), movies: v => browse(v, 'movies'), shows: v => browse(v, 'shows'), title: (v, k) => title(v, k),
  play: (v, id) => play(v, Number(id), last), admin: v => admin(v), agents: v => agents(v), account: v => account(v, session),
};

async function draw() {
  if (!me.user) return;
  const mine = ++drawing, [, name = 'home', arg = ''] = (location.hash || '#/home').split('/');
  const go = SCREENS[name] && !(['admin', 'agents'].includes(name) && me.user.role !== 'admin') ? name : 'home';
  shown?.stop();
  const timers = [];
  // A screen may still be loading when the next one is opened: what it does after that must have no effect.
  const ends = [], view = { alive: true,
    every(ms, fn) { if (view.alive) timers.push(setInterval(() => { if (!document.hidden) fn(); }, ms)); },
    end(fn) { if (view.alive) ends.push(fn); else fn(); },
    enter(t, blur) { if (view.alive) enter(t, blur); }, name(s) { if (view.alive) document.title = `${s} · Kopyo`; } };
  shown = { stop() { if (!view.alive) return; view.alive = false; timers.forEach(clearInterval); ends.forEach(f => f()); } };
  document.querySelectorAll('dialog').forEach(d => d.close());
  if (go !== 'play') last = location.hash || '#/home';
  document.title = 'Kopyo';
  let el;
  try { el = await SCREENS[go](view, decodeURIComponent(arg)); } catch (e) {
    if (!me.user) return;
    el = [topbar(''), h('main.tpage', h('.empty', h('h1', e.code === 404 ? 'That is not here' : 'This did not load'), h('p', e.message),
      h('.acts', button('Try again', draw, 'pri'), h('a.btn', { href: '#/home' }, 'Home'))))];
  }
  if (mine !== drawing || !el) return;
  document.body.dataset.view = go;
  fill(app, el);
  scrollTo(0, 0);
  view.shown?.();
}

// -- the doors: first run, sign in, second step ----------------------------------------------------------------
function gate(heading, text, fields, label, submit, extra) {
  plainRoom();
  document.body.dataset.view = 'gate';
  const err = h('p.err', { role: 'alert', hidden: true }), go = h('button.btn.pri', label);
  const form = h('form.stack', { onsubmit: async e => {
    e.preventDefault();
    go.disabled = true; err.hidden = true;
    try { await submit(values(form)); await session(); } catch (x) { err.textContent = x.message; err.hidden = false; form.querySelector('input[type=password],input')?.select(); }
    go.disabled = false;
  } }, h('span.brand', 'kopyo'), h('h1', heading), h('p', text), fields, err, go, extra);
  fill(app, h('main.gate', form));
  form.querySelector('input')?.focus();
}
const NAME = { autocomplete: 'username', autocapitalize: 'none', maxlength: 64, required: true };

export async function session() {
  let s;
  try { s = await get('/api/session'); } catch (e) {
    plainRoom();
    return fill(app, h('main.gate', h('form', h('span.brand', 'kopyo'), h('h1', 'No connection'), h('p', e.message), button('Try again', session, 'pri'))));
  }
  me.csrf = s.csrf || ''; me.user = s.user || null; me.version = s.version || '';
  if (me.user) return draw();
  shown?.stop(); shown = null; drawing++;
  document.querySelectorAll('dialog').forEach(d => d.close());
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
      button('Use another account', async () => { await api('POST', '/api/logout', {}); session(); }, 'quiet'));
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
