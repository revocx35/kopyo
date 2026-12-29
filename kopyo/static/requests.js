// Requests: the way a download takes, and the buttons that start, follow and stop one.
import { TV, act, ask, button, del, dialog, get, h, me, plural, post, span, speed, toast } from './ui.js';
import { giveToAdm } from './adm.js';
import { STATE, code, isShow, link, open } from './cards.js';

const watch = id => { location.hash = '#/play/' + id; };
const WHERE = { new: 0, searching: 0, downloading: 1, adm: 2, importing: 3, done: 3 };
export function route(r) {
  if (r.direct) return h('ol.route', ['ADM', 'Library'].map((s, i) => h('li' + (i === (r.state === 'done' ? 1 : 0) ? '.now' : i ? '' : '.done'), s)));
  const at = WHERE[r.state] ?? -1;
  return h('ol.route', [r.manager, 'qBittorrent', 'ADM', 'Library'].map((s, i) => h('li' + (i === at ? '.now' : i === 2 && r.had_adm && at !== 2 ? (r.state === 'done' ? '.done' : '.done.tried') : i < at && i !== 2 ? '.done' : ''), s)));
}
export function status(r) {
  const left = r.eta > 0 && r.eta < 864000 ? `${span(r.eta)} left` : '';
  return [r.state === 'downloading' && r.speed > 0 && speed(r.speed), left && r.state === 'downloading' && left, r.note].filter(Boolean).join('. ') || STATE[r.state];
}
export const seasonsText = r => isShow(r) && r.seasons.length ? (r.seasons.length === 1 ? `Season ${r.seasons[0]}` : r.seasons.length > 1 && r.seasons.at(-1) - r.seasons[0] === r.seasons.length - 1 ? `Seasons ${r.seasons[0]} to ${r.seasons.at(-1)}` : `Seasons ${r.seasons.join(', ')}`) : '';
export function requestButtons(r, changed) {
  const go = (label, fn, cls = '') => button(label, b => act(b, async () => { await fn(); await changed(); }), cls);
  const admin = me.user.role === 'admin' && !TV;              // choosing an agent is nothing for a remote control
  if (open(r)) {
    return h('.line', admin && r.state === 'adm' && !r.direct && go('Take back from ADM', () => post(`/api/admin/requests/${r.id}/back`)),
      admin && ['searching', 'downloading', 'importing'].includes(r.state) && button('Give to ADM', b => giveToAdm(r, changed, b)),
      button('Cancel', async b => { if (await ask(`Cancel ${r.title}?`, 'The unfinished download is removed.', 'Cancel download', 'pri', 'Keep downloading')) act(b, async () => { await del(`/api/requests/${r.id}`); await changed(); }); }, 'quiet'));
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
export function action(t, changed) {
  const n = t.next, r = t.request;
  if (n?.media_id) {
    const what = n.finished ? 'Watch again' : n.position > 0 ? 'Continue' : 'Play';
    return button(isShow(t) && !n.finished ? `${what} ${code(n.season, n.episode)}` : what, () => watch(n.media_id), 'pri.watch', 'play');
  }
  if (r && r.state !== 'failed') return h('a.btn.busy', { href: link(t) }, h('i', { width: `${r.progress * 100}%` }), h('span', r.state === 'downloading' ? `Downloading ${Math.round(r.progress * 100)}%` : STATE[r.state]));
  if (t.in_library) return h('a.btn.pri', { href: link(t) }, 'Open');
  if (!t.imdb) return null;
  return button('Download', b => download(t, changed, b), 'pri', 'down');
}
