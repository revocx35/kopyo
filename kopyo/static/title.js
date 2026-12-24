// One title: what it is, its episodes, its subtitles, and what resembles it.
import { act, button, fill, get, h, ico, language, me, plural, post, select, settled, span, toast } from './ui.js';
import { isShow, logo, meta, open, shelf, tile, arrows } from './cards.js';
import { action, download, requestButtons, route, seasonsText, status } from './requests.js';

const watch = id => { location.hash = '#/play/' + id; };
const today = () => new Date().toISOString().slice(0, 10);

export async function title(v, key) {
  await settled();
  const url = '/api/titles/' + encodeURIComponent(key);
  let t, r = null, was = '';
  const findRequest = async () => { r = (await get('/api/requests' + (me.user.role === 'admin' ? '?all=1' : ''))).requests.find(x => x.key === key && (open(x) || x.state === 'failed')) || null; };
  [t] = await Promise.all([get(url), findRequest()]);
  v.name(t.title);
  const top = h('section.info'), facts = h('.facts-line'), about = h('p.about'), acts = h('.acts'), asked = h('.askwrap'), left = h('.col'), right = h('.col'), more = h('.shelves'), duo = h('.duo');
  const reload = async () => { [t] = await Promise.all([get(url), findRequest()]); if (v.alive) paint(); };

  const head = () => {
    const missing = isShow(t) && t.in_library && t.imdb && t.episodes.some(e => !e.media_id && e.aired && e.aired <= today());
    const seen = t.in_library && (isShow(t) ? t.episodes.filter(e => e.media_id).every(e => e.watched) : t.watched);
    fill(facts, meta(t));
    about.textContent = t.overview || (t.imdb ? '' : me.user.role === 'admin' ? 'Kopyo does not know what this is, so it has no description or artwork. You can match it by hand under Admin, Library.' : 'There is no description for this one.');
    about.hidden = !about.textContent;
    fill(acts, (!r || t.next) && action({ ...t, request: r }, reload),          // a download is followed in its own box below
      missing && !r && button('More episodes', b => download(t, reload, b), '', 'down'),
      t.in_library && button(seen ? 'Watched' : 'Mark as watched', b => act(b, async () => { await post('/api/watched', { key: t.key, watched: !seen }); await reload(); }, seen ? 'Marked as not watched' : 'Marked as watched'), seen ? 'is' : '', 'check'));
    acts.lastChild?.classList.contains('is') && acts.lastChild.setAttribute('title', 'Mark as not watched');
    fill(asked, r && h('.asked.card', h('.askhead', h('b', seasonsText(r) || 'Download'), route(r)), open(r) && h('.bar', h('i', { width: `${r.progress * 100}%` })), h('p' + (r.state === 'failed' ? '.warn' : ''), status(r)), requestButtons(r, reload)));
  };
  // Beside the episodes: rebuilt only when files came or went, so a choice of language is not lost every few seconds.
  let had = '', drop = null;
  const side = () => {
    const now = `${t.in_library}/${t.imdb}/${(t.episodes || []).filter(e => e.media_id).map(e => e.media_id)}`;
    if (now === had) return;
    had = now; drop?.(); drop = null;
    const place = t.in_library && t.imdb && h('section.panel.subs.waiting', h('h3', ico('cc'), 'Subtitles'));
    fill(right, place, isShow(t) && credits(t));
    if (place) subtitles(v, t).then(s => { if (had !== now) s?.drop(); else if (s) { place.replaceWith(s.el); drop = s.drop; } else place.remove(); });
  };
  const paint = () => { head(); side(); fill(left, isShow(t) ? episodes(t, reload) : credits(t));
    const cols = [left, right].filter(c => c.children.length);
    duo.hidden = !cols.length; duo.classList.toggle('solo', cols.length < 2); fill(duo, cols); };
  top.append(logo(t), facts, about, acts, asked);
  paint();
  v.enter(t);
  get(url + '/similar').then(({ titles }) => { if (v.alive && titles.length > 3) more.append(shelf(v, 'More like this', titles.map(x => tile(x)), { note: 'From your library' })); }).catch(() => { /* nothing is missing without it */ });
  v.every(4000, async () => {
    if (!r || !open(r)) return;
    try { await findRequest(); } catch { return; }
    if (!v.alive) return;
    const now = `${r?.state}`;
    if (now !== was && (!r || !open(r) || r.progress === 1)) await reload().catch(() => {}); else if (!asked.contains(document.activeElement) || !document.activeElement.disabled) head();
    was = now;
  });
  return h('main.tpage', { onkeydown: arrows }, top, duo, more);
}
const credits = t => {
  const list = [[t.director?.length > 1 ? 'Directors' : 'Director', t.director], ['Cast', t.cast], ['Genres', t.genres]].filter(([, x]) => x?.length);
  return list.length > 0 && h('section.panel', h('h3', 'About'), h('dl.about-list', list.map(([k, x]) => [h('dt', k), h('dd', x.join(', '))])));
};

const seasonOf = {};
function episodes(t, reload) {
  const seasons = [...new Set(t.episodes.map(e => e.season))].sort((a, b) => (a === 0) - (b === 0) || a - b), list = h('ol');
  if (!seasons.length) return h('section.panel', h('h3', 'Episodes'), h('p', 'The episode list is not available yet.'));
  let cur = seasons.includes(seasonOf[t.key]) ? seasonOf[t.key] : seasons.includes(t.next?.season) ? t.next.season : seasons[0];
  const mark = button('', b => act(b, async () => { const own = t.episodes.filter(e => e.season === cur && e.media_id); await post('/api/watched', { key: t.key, season: cur, watched: !own.every(e => e.watched) }); await reload(); }), 'quiet');
  const row = e => {
    const img = t.imdb && h('img', { src: `/api/img/${t.imdb}/${e.season}/${e.episode}`, alt: '', loading: 'lazy', onload: () => img.classList.add('ready'), onerror: () => img.remove() });
    const left = e.position > 0 && e.duration ? `${span(e.duration - e.position)} left` : e.duration ? span(e.duration) : '', later = !e.aired || new Date(e.aired) > new Date();
    return h('li' + (e.media_id ? '' : '.away'), h('button.ep', { type: 'button', disabled: !e.media_id, onclick: () => watch(e.media_id) }, h('span.n', e.episode),
      h('span.still', h('i.num', e.episode), img, e.media_id && h('i.go', ico('play')), e.position > 0 && h('b.bar', h('i', { width: `${e.position / (e.duration || 1) * 100}%` }))),
      h('span.et', h('b', h('span.en', `${e.episode}. `), e.name), e.media_id && left && h('small.len', left), h('small.clamp', e.media_id ? e.overview : later && e.aired ? `Comes ${new Date(e.aired).toLocaleDateString(undefined, { day: 'numeric', month: 'long', year: 'numeric' })}` : later ? 'Not out yet' : e.overview || 'Not downloaded'))),
    e.media_id && h('button.round' + (e.watched ? '.on' : ''), { type: 'button', 'aria-pressed': String(!!e.watched), 'aria-label': `Episode ${e.episode} watched`, title: e.watched ? 'Watched. Click to undo' : 'Mark as watched',
      onclick: x => act(x.currentTarget, async () => { await post('/api/watched', { key: t.key, season: e.season, episode: e.episode, watched: !e.watched }); await reload(); }) }, ico('check')));
  };
  const long = seasons.length > 8, nav = long ? select(seasons.map(s => [s, s ? `Season ${s}` : 'Specials']), cur, s => { cur = seasonOf[t.key] = Number(s); show(); }, 'Season') : h('.seas', { role: 'group', 'aria-label': 'Season' }, seasons.map(s => h('button', { type: 'button', onclick: () => { cur = seasonOf[t.key] = s; show(); } }, s ? `Season ${s}` : 'Specials')));
  const show = () => {
    if (!long) [...nav.children].forEach((b, i) => { b.classList.toggle('on', seasons[i] === cur); b.setAttribute('aria-pressed', String(seasons[i] === cur)); if (seasons[i] === cur) requestAnimationFrame(() => { nav.scrollLeft = b.offsetLeft - nav.offsetLeft - 40; }); });
    const eps = t.episodes.filter(e => e.season === cur), own = eps.filter(e => e.media_id);
    mark.hidden = !own.length;
    mark.textContent = own.every(e => e.watched) ? 'Mark season as not watched' : 'Mark season as watched';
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
  const drop = v.every(4000, async () => { if (s.languages.some(x => x.working)) { try { s = await get(url); if (v.alive) show(); } catch { /* next time */ } } });
  return { el, drop };
}
