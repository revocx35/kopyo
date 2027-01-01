// Admin: everything the person who runs the server sets. Account: what everybody sets for themselves.
import { act, addSwitch, ago, api, ask, button, cap, clock, del, dialog, field, fill, get, h, ico, me, plural, post, put, select, size, toast, values } from './ui.js';
import { modelPicker, runnerName } from './adm.js';
import { STATE, frame } from './cards.js';
import { requestButtons, route, seasonsText, status } from './requests.js';

const panel = (title, ...kids) => h('section.panel', h('h3', title), ...kids);
const live = d => !['done', 'failed', 'cancelled'].includes(d.state);
const hit = (name, below, right, fn, pic) => h('li', h((fn ? 'button.hit' : '.hit') + (pic ? '.pic' : ''), { type: fn && 'button', onclick: fn }, pic, h('span', h('b', name), below && h('small', below)), h('span.end', right, fn && ico('right'))));

export async function admin(v) {
  const [cfg, lib] = await Promise.all([get('/api/admin/settings'), get('/api/admin/library')]);
  v.enter(null);
  // Every switch and list saves by itself.
  const save = async (section, change) => { Object.assign(cfg, await put('/api/admin/settings/' + section, change)); toast('Saved'); };
  const quietly = (section, change) => save(section, change).catch(e => { toast(e.message); });
  const left = h('div'), right = h('div');
  left.append(...[downloads(v), playing(v), library(v, cfg, lib), people(v)].filter(Boolean));
  right.append(...[connections(v, cfg, save), handoff(cfg, quietly, save), nativeTitles(cfg, save), subtitles(v, cfg, save), playback(v, cfg, quietly, save), server(cfg, quietly)]);
  return h('main.adm', h('.phead', h('h1', 'Admin')), left, right);
}

// -- downloads ------------------------------------------------------------------------------------------------------
function downloads(v) {
  const now = h('.jobs'), old = h('.jobs'), rest = h('details.old', h('summary', ''), old), el = panel('Downloads', now, rest);
  const row = r => h('article.job', h('a.pic', { href: '#/title/' + r.key, tabindex: -1, 'aria-hidden': 'true' }, frame({ ...r, imdb: r.key })), h('div', h('h4', h('a', { href: '#/title/' + r.key }, r.title), h('small', [seasonsText(r), r.user && `for ${r.user}`].filter(Boolean).join(', '))),
    live(r) ? [route(r), h('.bar', h('i', { width: `${r.progress * 100}%` }))] : h('p' + (r.state === 'failed' ? '.warn' : ''), `${STATE[r.state]}, ${ago(r.finished)}`), h('p', live(r) ? status(r) : r.note), h('.line', [...requestButtons(r, load).childNodes], button('Details', () => story(r), 'quiet'))));
  let was = '';
  const load = async () => {
    let list;
    try { list = (await get('/api/requests?all=1')).requests; } catch (e) { return now.children.length || fill(now, h('p.warn', e.message)); }
    const text = JSON.stringify(list);
    if (text === was || !v.alive || (el.contains(document.activeElement) && document.activeElement.disabled)) return;
    was = text;
    const going = list.filter(live), done = list.filter(r => !live(r));
    fill(now, going.map(row), !going.length && h('p', 'Nothing is on the way.'));
    fill(old, done.map(row)); rest.hidden = !done.length; rest.firstChild.textContent = `Finished (${done.length})`;
  };
  load(); v.every(4000, load);
  return el;
}
async function story(r) {
  const body = h('div', h('p', 'Loading…')), d = dialog(r.title, body, h('.formend', button('Close', () => d.close())));
  const when = t => new Date(t * 1000).toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
  const load = async () => {
    const jobs = await Promise.all((r.jobs || []).slice(-3).reverse().map(j => get('/api/admin/adm/jobs/' + j).catch(() => null)));
    const y = d.scrollTop;
    fill(body, h('.log', r.events.map(e => h('div', h('time', when(e.at)), e.text))), jobs.filter(Boolean).map(j => [h('h3', `ADM: ${j.state}`), h('p', [j.agent, j.message || j.summary || j.error].filter(Boolean).join('. ')),
      h('.log', j.events.slice(-60).map(e => h('div', h('time', when(e.at)), e.text))), j.screen && h('details.old', h('summary', "The agent's screen"), h('.log', j.screen))]));
    d.scrollTop = y;
  };
  await load();
  if (r.state === 'adm') { const t = setInterval(() => d.isConnected ? body.querySelector('details[open]') || load() : clearInterval(t), 5000); }
}

function playing(v) {
  const list = h('ul.rows'), el = panel('Playing now', list);
  el.hidden = true;
  const load = async () => {
    const d = await get('/api/admin/playing').catch(() => null);
    if (!d || !v.alive) return;
    el.hidden = !d.sessions.length;
    fill(list, d.sessions.map(s => hit(`${s.title}${s.kind === 'show' ? ` S${s.season} E${s.episode}` : ''}`, `${s.user}, ${clock(s.position)} of ${clock(s.duration)}${s.reason ? `. ${s.reason}` : ''}`,
      h('small', s.mode === 'transcode' ? `${s.height}p on ${s.on}` : s.mode === 'copy' ? 'Repackaged' : 'Original'))));
  };
  load(); v.every(6000, load);
  return el;
}

// -- the library --------------------------------------------------------------------------------------------------------
function library(v, cfg, lib) {
  const list = h('ul.rows'), say = h('p'), lost = h('div'), el = panel('Library', list, say, lost);
  const show = () => {
    fill(list, cfg.libraries.map((x, i) => hit(x.kind === 'movies' ? 'Movies' : 'Shows', x.path, h('small', 'Change'), () => edit(x, i))));
    fill(say, lib.scanning ? 'Scanning…' : cfg.libraries.length ? `${plural(lib.movies, 'movie')}, ${plural(lib.shows, 'show')}, ${size(lib.bytes)}${lib.last?.at ? `. Scanned ${ago(lib.last.at)}` : ''}` : 'Add the folders where your movies and shows are.');
    fill(lost, lib.unmatched.length > 0 && h('details.old', h('summary', `Not recognised (${lib.unmatched.length})`), h('ul.rows', lib.unmatched.map(t => hit(t.title, t.folder, h('small', 'Match'), () => match(t))))));
  };
  const load = async () => { try { lib = await get('/api/admin/library'); if (v.alive && !lost.querySelector('details[open]')) show(); } catch { /* next time */ } };
  const store = async libs => { Object.assign(cfg, await put('/api/admin/libraries', { libraries: libs })); toast('Saved. Scanning now.'); await load(); };
  const edit = (x, i) => {
    let kind = x?.kind || 'movies', path = x?.path || '';
    const at = h('p.code'), dirs = h('ul.rows'), go = button('Save', b => act(b, async () => { const libs = cfg.libraries.slice(); if (x) libs[i] = { kind, path }; else libs.push({ kind, path }); await store(libs); d.close(); }), 'pri');
    const open = async p => {
      const f = await get('/api/admin/folders?path=' + encodeURIComponent(p)).catch(e => ({ folders: [], error: e.message }));
      path = p; at.textContent = p || 'Choose a folder'; go.disabled = !p;
      const root = cfg.media_roots.find(r => p === r || p.startsWith(r + '/'));
      fill(dirs, p && h('li', h('button.hit', { type: 'button', onclick: () => open(p === root ? '' : p.slice(0, p.lastIndexOf('/'))) }, h('span', 'Up one folder'))),
        f.folders.map(y => h('li', h('button.hit', { type: 'button', onclick: () => open(y) }, h('span', y.slice(p.length).replace(/^\//, '')), ico('folder')))), f.error && h('p.err', f.error),
        !f.folders.length && !p && h('p', `No media folder is mounted. Kopyo looks below ${cfg.media_roots.join(', ')}.`));
    };
    const d = dialog(x ? 'Library folder' : 'Add a library folder', h('.line', 'It holds', select([['movies', 'Movies'], ['shows', 'Shows']], kind, k => { kind = k; }, 'Kind')), at, dirs,
      h('.formend', go, button('Cancel', () => d.close(), 'quiet'), x && button('Remove', async b => { if (await ask('Remove this folder?', 'Your files stay where they are. Kopyo only stops showing them.', 'Remove folder')) act(b, async () => { await store(cfg.libraries.filter((_, j) => j !== i)); d.close(); }); }, 'bad.push')));
    open(path);
  };
  const match = t => {
    const hits = h('.hits'), text = h('input', { type: 'search', value: t.title, 'aria-label': 'Title' });
    const look = async () => {
      fill(hits, h('p', 'Searching…'));
      try {
        const found = (await get('/api/search?q=' + encodeURIComponent(text.value.trim()))).titles.filter(x => x.kind === t.kind).slice(0, 12);
        fill(hits, found.map(x => h('button', { type: 'button', onclick: e => act(e.currentTarget, async () => { await post('/api/admin/library/match', { title_id: t.id, imdb: x.imdb }); d.close(); await load(); }, `Matched to ${x.title}`) }, frame({ ...x, request: null }), h('span', h('b', x.title), ' ', h('small', x.year)))), !found.length && h('p', 'Nothing found. Try another spelling.'));
      } catch (e) { fill(hits, h('p.err', e.message)); }
    };
    const d = dialog(`What is “${t.folder}”?`, h('form', { onsubmit: e => { e.preventDefault(); look(); } }, h('label.search', ico('search'), text)), hits, h('.formend', button('Cancel', () => d.close(), 'quiet')));
    look();
  };
  el.append(h('.line', button('Add folder', () => edit(), '', 'plus'), button('Scan now', b => act(b, async () => { await post('/api/admin/library/scan'); await load(); }, 'Scanning'), 'quiet')));
  show(); v.every(5000, load);
  return el;
}

// -- people -----------------------------------------------------------------------------------------------------------------
function people(v) {
  const list = h('ul.rows'), form = h('form.addp', { onsubmit: e => { e.preventDefault(); act(form.querySelector('button'), async () => { const x = values(form); await post('/api/admin/users', x); form.reset(); await load(); toast(`Account created for ${x.username}`); }); } },
    h('input.in', { name: 'username', placeholder: 'Username', 'aria-label': 'Username', autocomplete: 'off', autocapitalize: 'none', required: true, maxlength: 64 }),
    h('input.in', { name: 'password', type: 'password', placeholder: 'Password', 'aria-label': 'Password', autocomplete: 'new-password', required: true, minlength: 10 }), h('button.btn', 'Create account'));
  const load = async () => {
    const { users } = await get('/api/admin/users');
    if (v.alive) fill(list, users.map(u => hit(u.username, u.disabled ? 'Turned off' : u.id === me.user.id ? 'This is you' : `Last here: ${ago(u.last_seen)}`, h('small', u.role === 'admin' ? 'Admin' : 'Member'), () => edit(u), h('i.av', u.username[0]))));
  };
  const edit = u => {
    if (u.id === me.user.id) { location.hash = '#/account'; return; }
    const change = body => api('PATCH', '/api/admin/users/' + u.id, body).then(x => { Object.assign(u, x); load(); });
    const pw = h('form.stack.sub', { onsubmit: e => { e.preventDefault(); act(pw.querySelector('button'), async () => { await change({ password: values(pw).password }); pw.reset(); }, 'New password set. They have to sign in again.'); } },
      field('New password', 'password', { type: 'password', autocomplete: 'new-password', required: true, minlength: 10 }, 'This also turns off their two-step sign-in, for example after they lost their phone.'), h('.formend', h('button.btn', 'Set password')));
    const d = dialog(u.username, addSwitch('Admin', u.role === 'admin', on => change({ role: on ? 'admin' : 'member' }), 'Can change everything on this page'), addSwitch('May sign in', !u.disabled, on => change({ disabled: !on })), pw,
      h('.formend', button('Close', () => d.close()), button('Delete account', async b => { if (await ask(`Delete ${u.username}?`, 'Their account and what they have watched are gone. Movies and shows stay.', 'Delete account', 'bad')) act(b, async () => { await del('/api/admin/users/' + u.id); await load(); d.close(); }); }, 'bad.push')));
  };
  load().catch(e => fill(list, h('p.err', e.message)));
  return panel('People', list, form);
}

// -- the services ---------------------------------------------------------------------------------------------------------------
const WHAT = { radarr: ['Radarr', 'Gets movies'], sonarr: ['Sonarr', 'Gets shows'], qbittorrent: ['qBittorrent', 'Downloads, and tells Kopyo how fast'], jellyfin: ['Jellyfin', 'Keeps what you have watched the same in both'] };
function connections(v, cfg, save) {
  const list = h('ul.rows'), state = {};
  const mark = (cls, text) => h('small.' + cls, text);
  const ready = k => cfg[k].url && (k === 'qbittorrent' || cfg[k].api_key_set);
  const show = () => fill(list, Object.entries(WHAT).map(([k, [name, what]]) => hit(name, state[k]?.ok === false ? state[k].message : what, !ready(k) ? mark('off', 'Set up') : !state[k] ? mark('off', 'Checking') : state[k].ok ? mark('ok', 'Connected') : mark('no', 'Problem'), () => edit(k))),
    hit('ADM', state.adm?.problem ? `Built in. ${cap(state.adm.problem)}` : 'Built in. Finds what the others can’t', !state.adm ? mark('off', 'Checking') : state.adm.problem ? mark('off', 'Set up') : mark('ok', 'Ready'), () => { location.hash = '#/agents'; }));
  const test = async k => { state[k] = await post('/api/admin/test/' + k).catch(e => ({ ok: false, message: e.message })); if (v.alive) show(); return state[k]; };
  const edit = async k => {
    const c = cfg[k], [name] = WHAT[k], keyed = k !== 'qbittorrent', arr = keyed && k !== 'jellyfin', say = h('p', { role: 'status' }), more = h('div');
    const libs = [['', 'The same path'], ...cfg.libraries.filter(l => l.kind === (k === 'radarr' ? 'movies' : 'shows')).map(l => l.path)];
    const paint = info => { const c = cfg[k]; if (k === 'jellyfin') fill(more, info?.ok && c.url && samePeople()); if (arr && info?.ok) fill(more, h('label.sw', h('span', 'Quality'), select([[0, 'The first one'], ...info.profiles.map(p => [p.id, p.name])], c.quality_profile, x => save(k, { quality_profile: Number(x) }).catch(e => toast(e.message)), 'Quality')),
      h('label.sw', h('span', 'Folder for new titles'), select([['', 'The first one'], ...info.roots], c.root_folder, x => save(k, { root_folder: x, ...(cfg[k].local_path ? { remote_path: x || info.roots[0] || '' } : {}) }).catch(e => toast(e.message)), 'Folder')),
      h('label.sw', h('span', `${name}'s folder is here in Kopyo`, h('small', `Only when ${name} sees the library under another path`)), select(libs, c.local_path, x => save(k, x ? { local_path: x, remote_path: cfg[k].root_folder || info.roots[0] || '' } : { local_path: '', remote_path: '' }).catch(e => toast(e.message)), 'Path'))); };
    const form = h('form.stack', { onsubmit: e => {
      e.preventDefault();
      act(form.querySelector('.pri'), async () => {
        const x = values(form);
        await save(k, x); Object.assign(c, cfg[k]);
        // a key that stayed in its field would go to the next address, too
        const secret = form.querySelector('[type=password]');
        secret.value = ''; if (c[secret.name + '_set']) secret.placeholder = 'Saved. Type to replace it';
        say.className = ''; say.textContent = 'Connecting…';
        const r = c.url ? await test(k) : { ok: true, message: 'Not used any more' };
        say.className = r.ok ? 'ok' : 'err'; say.textContent = r.message; paint(r);
      });
    } }, field('Address', 'url', { value: c.url, inputmode: 'url', placeholder: { radarr: 'http://192.168.1.20:7878', sonarr: 'http://192.168.1.20:8989', qbittorrent: 'http://192.168.1.20:8080', jellyfin: 'http://192.168.1.20:8096' }[k] }),
    keyed ? field('API key', 'api_key', { type: 'password', placeholder: c.api_key_set ? 'Saved. Type to replace it' : '' }, arr ? `In ${name} under Settings, General` : 'In Jellyfin under Dashboard, API Keys')
      : [field('Username', 'username', { value: c.username }), field('Password', 'password', { type: 'password', autocomplete: 'new-password', placeholder: c.password_set ? 'Saved. Type to replace it' : '' })],
    say, h('.formend', h('button.btn.pri', 'Save and test'), button('Close', () => d.close(), 'quiet')));
    const d = dialog(name, form, more);
    if (ready(k)) { const r = state[k] || await test(k); if (d.isConnected) { say.className = r.ok ? 'ok' : 'err'; say.textContent = r.message; paint(r); } }
  };
  show();
  Object.keys(WHAT).filter(ready).forEach(test);
  get('/api/admin/adm').then(a => { state.adm = a; if (v.alive) show(); }).catch(() => {});
  return panel('Connections', list);
}

// Whose history in Jellyfin belongs to whom here.
function samePeople() {
  const el = h('.who', h('p', 'Loading…'));
  const load = async () => {
    const d = await get('/api/admin/jellyfin');
    fill(el, h('h3', 'Who is who'), d.people.map(p => {
      const at = !p.jellyfin_user ? 'Not synced' : p.problem ? cap(p.problem) : p.at ? `${plural(p.matched, 'movie or episode', 'movies and episodes')} in both. Synced ${ago(p.at)}` : 'Starting…';
      const pick = select([['', 'Nobody'], ...d.jellyfin_users.map(u => [u.id, u.name]), ...(p.jellyfin_user && !d.jellyfin_users.some(u => u.id === p.jellyfin_user) ? [[p.jellyfin_user, p.jellyfin_name]] : [])], p.jellyfin_user, x => act(pick, async () => {
        const name = pick.selectedOptions[0].textContent;
        try {
          if (x && !await ask(`Sync ${p.username} with ${name}?`, `What ${p.username} watched here and what ${name} watched in Jellyfin become one history, in both places. This can't be taken apart again.`, 'Sync')) return;
          await put('/api/admin/jellyfin/links/' + p.id, { jellyfin_user: x });
          toast(x ? 'Syncing now' : 'Not synced any more');
        } finally { await load(); }
      }), `${p.username} in Jellyfin`);
      return h('label.sw', h('span', p.username, h('small', at)), pick);
    }));
  };
  load().catch(e => fill(el, h('p.err', e.message)));
  return el;
}

const MINUTES = [[10, '10 minutes'], [30, '30 minutes'], [60, '1 hour'], [120, '2 hours'], [360, '6 hours'], [1440, '1 day']], near = (list, v, word) => list.some(([k]) => k === v) ? list : [...list, [v, word(v)]];
function handoff(cfg, quietly, save) {
  const c = cfg.handoff, sel = (list, k, label) => select(list, c[k], x => quietly('handoff', { [k]: Number(x) }), label);
  return panel('When ADM takes over', h('p.sent', 'If speed stays under ', sel(near([[100, '100 KB/s'], [250, '250 KB/s'], [500, '500 KB/s'], [1024, '1 MB/s'], [2048, '2 MB/s'], [5120, '5 MB/s']], c.min_kbps, x => `${x} KB/s`), 'min_kbps', 'Speed'), ' for ', sel(near(MINUTES, c.slow_minutes, x => `${x} minutes`), 'slow_minutes', 'Time'),
    ', or nothing is found within ', sel(near(MINUTES, c.notfound_minutes, x => `${x} minutes`), 'notfound_minutes', 'Time without a result'), ', ADM looks for a better copy.'),
  addSwitch('Let ADM take over', c.enabled, on => save('handoff', { enabled: on }), 'Off: only when an admin asks for it'),
  addSwitch('Hand back if ADM finds nothing better', c.give_back, on => save('handoff', { give_back: on }), 'The download goes on in qBittorrent'), addSwitch('Keep the slow download running meanwhile', c.keep_slow, on => save('handoff', { keep_slow: on })));
}

function nativeTitles(cfg, save) {
  const codes = Object.keys(cfg.countries);
  const name = c => c === 'TR' ? 'Türkiye (Turkey)' : cfg.countries[c];
  const chips = h('.chips'), token = h('div');
  const change = countries => act(null, async () => { await save('native', { countries }); show(); });
  function show() {
    const { countries, token_set } = cfg.native;
    const available = codes.filter(c => !countries.includes(c)).sort((a, b) => name(a).localeCompare(name(b)));
    let pick = available.includes('TR') ? 'TR' : available[0];
    fill(chips, countries.map(c => h('button.chip', { type: 'button', 'aria-label': 'Remove ' + name(c),
      onclick: () => change(countries.filter(x => x !== c)) }, name(c), ico('close'))),
      pick && h('.line', select(available.map(c => [c, name(c)]), pick, x => { pick = x; }, 'Country'),
        button('Add', () => change([...countries, pick]), '', 'plus')));
    const form = h('form.stack', { onsubmit: e => {
      e.preventDefault();
      act(form.querySelector('button.btn'), async () => { await save('native', { token: values(form).token.trim() }); show(); });
    } }, field('TMDB API Read Access Token (optional)', 'token', { type: 'password', autocomplete: 'new-password', required: true,
      placeholder: token_set ? 'Saved. Type to replace it' : 'Optional for extra artwork' }, 'From your TMDB account under Settings, API'),
      h('.formend', h('button.btn', 'Save token')));
    fill(token, form, token_set && button('Remove token', () => act(null, async () => {
      await save('native', { token: '' }); show();
    }), 'quiet'));
  }
  show();
  return panel('Native titles and artwork', h('p', 'For movies and shows from these countries, everyone sees the original title and matching posters and logos when available. The subtitle and sound menus show only English and the languages of these countries. Remove all countries to turn this off.'),
    chips, h('small', 'Sources include Wikidata, Wikipedia and TVMaze. A TMDB token adds original-language artwork and logos.'), token, h('small', 'This product uses the TMDB API but is not endorsed or certified by TMDB.'));
}

function subtitles(v, cfg, save) {
  const c = cfg.subtitles, chips = h('.chips'), cover = h('ul.cover'), say = h('p');
  let s = null, pick = '';
  const set = langs => act(null, async () => { await save('subtitles', { languages: langs }); show(); load(); });
  const show = () => {
    const langs = cfg.subtitles.languages, rest = Object.entries(cfg.languages).filter(([k]) => !langs.includes(k));
    pick = rest[0]?.[0];
    fill(chips, langs.map(l => h('button.chip', { type: 'button', 'aria-label': `Remove ${cfg.languages[l]}`, title: 'Remove', onclick: () => set(langs.filter(x => x !== l)) }, cfg.languages[l], ico('close'))),
      h('.line', select(rest, pick, x => { pick = x; }, 'Language'), button('Add', () => set([...langs, pick]), '', 'plus')));
  };
  const load = async () => {
    s = await get('/api/admin/subtitles').catch(() => s);
    if (!s || !v.alive) return;
    fill(cover, s.languages.map(x => h('li', h('span', cfg.languages[x.lang]), h('.bar', h('i', { width: `${x.total ? x.have / x.total * 100 : 0}%` })), h('small', `${x.have} of ${x.total}`))));
    const none = s.languages.reduce((a, x) => a + x.none, 0);
    say.className = s.trouble ? 'warn' : '';
    say.textContent = s.trouble ? `Waiting: ${s.trouble}` : s.now ? `Working on ${s.now}` : none ? `${plural(none, 'subtitle')} not found yet. Kopyo tries again every few days.` : '';
  };
  show(); load(); v.every(6000, load);
  return panel('Subtitles for everything', chips, addSwitch('Download with every title', c.auto, async on => { await save('subtitles', { auto: on }); load(); }, 'For everything in the library, also what is there already'), addSwitch('Save next to the videos', c.beside_media, on => save('subtitles', { beside_media: on }), 'Other players can use them too'),
    addSwitch('Prefer those for the hard of hearing', c.hearing_impaired, on => save('subtitles', { hearing_impaired: on })), cover, say, h('.line', button('Fill in the whole library', b => act(b, async () => { await post('/api/admin/subtitles/fill'); await load(); }, 'Looking for everything that is missing'))));
}

function playback(v, cfg, quietly, save) {
  const c = cfg.playback, gpu = h('small', 'Checking');
  const look = () => get('/api/admin/playing').then(d => { gpu.textContent = d.gpu.kind === 'off' ? (cfg.playback.gpu === 'off' ? 'Converting on the processor' : `No working GPU found, using the processor${d.gpu.tried.length ? ` (${d.gpu.tried[0].slice(0, 160)})` : ''}`) : `Working: ${d.gpu.name}`; }).catch(() => {});
  look();
  return panel('Playback', h('label.sw', h('span', 'Convert on', gpu), select([['auto', 'Any GPU'], ['vaapi', 'Intel or AMD'], ['nvenc', 'NVIDIA'], ['off', 'Processor']], c.gpu, async x => { await quietly('playback', { gpu: x }); setTimeout(() => v.alive && look(), 2500); }, 'Convert on')),
    h('label.sw', h('span', 'Conversions at the same time'), select([1, 2, 3, 4, 6, 8, 12].map(n => [n, String(n)]), c.max_transcodes, x => quietly('playback', { max_transcodes: Number(x) }), 'Conversions at the same time')),
    h('label.sw', h('span', 'Room for phone downloads', h('small', 'Smaller copies wait here until the phone has fetched them')), select([[0, 'Originals only'], ...[5, 10, 20, 50, 100, 200].map(n => [n, `${n} GB`])], c.offline_gb, x => quietly('playback', { offline_gb: Number(x) }), 'Room for phone downloads')),
    addSwitch('Find intros and credits', c.detect_intros, on => save('playback', { detect_intros: on }), 'Compares the sound of the episodes of a season'),
    h('label.sw', h('span', 'When an intro starts'), select([['button', 'Show a skip button'], ['auto', 'Skip automatically'], ['off', 'Do nothing']], c.skip_mode, x => quietly('playback', { skip_mode: x }), 'When an intro starts')));
}

function server(cfg, quietly) {
  const c = cfg.security, days = [1, 7, 14, 30, 60, 90, 180, 365], sel = (k, max) => select(days.filter(d => d <= max).map(d => [d, plural(d, 'day')]), c[k], x => quietly('security', { [k]: Number(x) }), k);
  return panel('Server', h('label.sw', h('span', 'Sign out after no use for'), sel('session_idle_days', 90)), h('label.sw', h('span', 'Sign in again at the latest after'), sel('session_absolute_days', 365)),
    h('p', `Kopyo ${me.version}. `, h('a.lnk', { href: '/ca.pem', download: 'kopyo-ca.pem' }, 'Download its certificate'), ' to stop the browser warning on your devices.'));
}

// -- ADM: who does the work ----------------------------------------------------------------------------------------------------------
const KINDS = { claude: 'Claude Code', codex: 'Codex', hermes: 'Hermes' };
export async function agents(v) {
  let a = await get('/api/admin/adm');
  v.enter(null);
  const main = h('main.adm.one'), state = h('div'), rows = h('ul.rows');
  const saveAgent = async change => { a = await put('/api/admin/adm', { agent: change }); toast('Saved'); };
  // The forms are made once: something half typed must not disappear because another setting was saved.
  const forms = () => {
    const g = a.agent, tr = a.telerouter, form = h('form.stack', { onsubmit: e => { e.preventDefault(); act(form.querySelector('.btn'), async () => { await saveAgent({ guidance: values(form).guidance }); }); } },
      field('What ADM should know', 'guidance', { rows: 4, maxlength: 4000, value: g.guidance, placeholder: 'Preferred sources, quality, languages…' }, 'Every job starts with this note'), h('.formend', h('button.btn', 'Save note')));
    const tform = h('form.stack', { onsubmit: e => { e.preventDefault(); act(tform.querySelector('.pri'), async () => {
      const x = values(tform);
      a = await put('/api/admin/adm', { telerouter: { url: x.url, token: x.token, ca_pem: x.ca_pem, machine: x.machine }, agent: { adm_url: x.adm_url } });
      tform.elements.token.value = ''; tform.elements.token.placeholder = a.telerouter.token_set ? 'Saved. Type to replace it' : 'trm_…';
      const r = x.url ? await post('/api/admin/adm/test') : { ok: true, message: 'Saved' };
      paint(); toast(r.message);
    }); } }, field('Address', 'url', { value: tr.url, placeholder: 'https://telerouter.lan:8443' }), field('Token', 'token', { type: 'password', autocomplete: 'new-password', placeholder: tr.token_set ? 'Saved. Type to replace it' : 'trm_…' }),
    field('Machine', 'machine', { value: tr.machine, placeholder: 'Chosen by Kopyo' }, 'Which of its machines is the usual one. The others can be chosen too'), field('Its certificate', 'ca_pem', { rows: 3, value: tr.ca_pem, placeholder: '-----BEGIN CERTIFICATE-----' }, 'Only when it uses its own (telerouter offers it as /ca.pem)'),
    field("Kopyo's address for the agent", 'adm_url', { value: g.adm_url || a.suggested_url }), h('.formend', h('button.btn.pri', 'Save and test')));
    fill(main, h('.phead', h('a.round', { href: '#/admin', 'aria-label': 'Back to Admin', title: 'Back to Admin' }, ico('back')), h('h1', 'ADM')), h('div',
      panel('How it works', h('p', 'When Radarr, Sonarr and qBittorrent get nowhere, ADM sends an AI agent to find the title elsewhere, check it, and put it into your library.'), state, form),
      panel('Machines', h('p', 'Kopyo signs in to them over SSH and starts Claude Code, Codex or Hermes for each job. Several agents on one machine are several entries.'), rows,
        h('.line', button('Add machine', () => machine(), '', 'plus'))),
      panel('telerouter', h('p', 'Another way: agent sessions that telerouter opens on its machines.'), tform)));
  };
  const paint = () => {
    const g = a.agent;
    const run = a.runners.find(r => r.id === g.default_runner), own = a.machines.find(m => m.id === g.default_runner);
    const model = modelPicker('Default model', x => act(null, async () => {
      if (own) { a = await put('/api/admin/adm/machines/' + own.id, { default_model: x }); toast('Saved'); } else await saveAgent({ telerouter_model: x });
      paint();
    }));
    // the default of the default: what the machine's agent uses when nothing is chosen
    if (run) model.set(run.models, run.agent_default, own ? own.default_model : g.telerouter_model);
    fill(state, h('p' + (a.problem ? '.warn' : '.ok'), a.problem ? `Not ready: ${a.problem}.` : 'Ready'),
        h('label.sw.long', h('span', 'Default agent'), select([...a.runners.map(r => [r.id, runnerName(r)]), ...(a.runners.some(r => r.id === g.default_runner) ? [] : [[g.default_runner, 'None yet']])], g.default_runner, x => act(null, async () => { await saveAgent({ default_runner: x }); paint(); }), 'Default agent')),
        run && h('.sw.col', h('span', 'Default model', h('small', 'ADM uses this agent and model when it takes over by itself')), run.id === 'builtin-hermes' ? run.default_model : model),
        h('label.sw', h('span', 'Jobs at the same time'), select([1, 2, 3, 4, 6, 10].map(n => [n, String(n)]), g.max_concurrent, x => act(null, () => saveAgent({ max_concurrent: Number(x) })), 'Jobs at the same time')),
        h('label.sw', h('span', 'Give up after'), select([1, 3, 6, 12, 24, 48].map(n => [n, plural(n, 'hour')]), g.job_timeout_hours, x => act(null, () => saveAgent({ job_timeout_hours: Number(x) })), 'Give up after')));
    fill(rows, a.machines.map(m => hit(m.name, `${m.agent || KINDS[m.kind]} on ${m.username}@${m.host}`, h('small' + (!m.enabled ? '.off' : m.status.error ? '.no' : '.ok'), m.enabled ? m.status.error ? 'Problem' : 'On' : 'Off'), () => machine(m))));
  };
  const machine = m => {
    const say = h('p', { role: 'status' }), print = h('div');
    let key = m?.host_key || '';
    const read = () => { const x = values(form); return { name: x.name, host: x.host, port: Number(x.port) || 22, username: x.username, kind: x.kind, default_model: x.default_model, folder: x.folder, host_key: key, permission_mode: x.permission_mode, codex_sandbox: x.codex_sandbox,
      ...(Number(x.tunnel_port) ? { tunnel_port: Number(x.tunnel_port) } : {}) }; };
    const kind = select(Object.entries(KINDS), m?.kind || 'claude', () => rights(), 'Agent'), mode = select([['auto', 'Decides by itself'], ['acceptEdits', 'Accepts edits'], ['bypassPermissions', 'Allows everything'], ['default', 'Asks (jobs will stall)'], ['dontAsk', 'Refuses what needs asking']], m?.permission_mode || 'auto', null, 'Permissions'), box = select([['workspace-write', "Only the job's folder"], ['danger-full-access', 'Everything']], m?.codex_sandbox || 'workspace-write', null, 'What it may change');
    kind.name = 'kind'; mode.name = 'permission_mode'; box.name = 'codex_sandbox';
    const forClaude = h('.stack', h('label', 'Permissions'), mode), forCodex = h('.stack', h('label', 'What it may change'), box), rights = () => { forClaude.hidden = kind.value !== 'claude'; forCodex.hidden = kind.value !== 'codex'; };
    const fetchKey = async () => { const x = read(), r = await post('/api/admin/adm/hostkey', { host: x.host, port: x.port }); key = r.host_key; fill(print, h('p', 'Its fingerprint. Compare it with what the machine shows for ', h('span.code', 'ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub'), ':'), h('p.code', r.fingerprint)); };
    const form = h('form.stack', { onsubmit: e => { e.preventDefault(); act(form.querySelector('.pri'), async () => {
      if (!key) { await fetchKey(); go.textContent = 'It matches, save'; return; }
      a = m ? await put('/api/admin/adm/machines/' + m.id, read()) : await post('/api/admin/adm/machines', read());
      m = m ? a.machines.find(x => x.id === m.id) : a.machines.at(-1);
      go.textContent = 'Save and test'; paint(); say.className = ''; say.textContent = 'Signing in…';
      const r = await post(`/api/admin/adm/machines/${m.id}/test`);
      say.className = r.ok ? 'ok' : 'err'; say.textContent = r.message;
    }); } }, field('Name', 'name', { value: m?.name || '', required: true, maxlength: 64 }), field('Address', 'host', { value: m?.host || '', required: true, oninput: () => { key = ''; fill(print); go.textContent = 'Read its key'; } }), field('Port', 'port', { value: m?.port || 22, inputmode: 'numeric', oninput: () => { key = ''; fill(print); go.textContent = 'Read its key'; } }), field('User', 'username', { value: m?.username || '', required: true, autocapitalize: 'none' }),
    h('label', 'Agent'), kind, forClaude, forCodex, field('Model', 'default_model', { value: m?.default_model || '', placeholder: m?.agent_default || "The agent's own default", list: 'models' }), h('datalist', { id: 'models' }, (m?.available_models || []).slice(0, 300).map(x => h('option', { value: x }))),
    field('Folder for jobs', 'folder', { value: m?.folder || '~/kopyo-jobs' }), field('Tunnel port on that machine', 'tunnel_port', { value: m?.tunnel_port || '', inputmode: 'numeric', placeholder: 'Picked for you' }),
    h('p', 'Add this line to ', h('span.code', '~/.ssh/authorized_keys'), ' of that user first:'), h('p.code', a.public_key), print, say);
    rights();
    const go = h('button.btn.pri', key ? 'Save and test' : 'Read its key');
    form.append(h('.formend', go, button('Close', () => d.close(), 'quiet'), m && button('Remove', async b => { if (await ask(`Remove ${m.name}?`, 'Kopyo stops using it. Nothing is changed on the machine.', 'Remove machine')) act(b, async () => { a = await del('/api/admin/adm/machines/' + m.id); paint(); d.close(); }); }, 'bad.push')));
    const d = dialog(m ? m.name : 'Add a machine', m && addSwitch('Use this machine', m.enabled, async on => { a = await put('/api/admin/adm/machines/' + m.id, { enabled: on }); paint(); }), form);
  };
  forms(); paint();
  return main;
}

// -- my account --------------------------------------------------------------------------------------------------------------------------
export async function account(v, session) {
  v.enter(null);
  const u = me.user, pw = h('form.stack', { onsubmit: e => { e.preventDefault(); act(pw.querySelector('button'), async () => { await post('/api/account/password', values(pw)); await session(); }, 'Password changed. Other devices are signed out.'); } },
    field('Current password', 'current', { type: 'password', autocomplete: 'current-password', required: true }), field('New password', 'new', { type: 'password', autocomplete: 'new-password', required: true, minlength: 10 }, 'At least 10 characters'), h('.formend', h('button.btn', 'Change password')));
  const two = h('div'), confirm = (label, path, then) => { const f = h('form.stack', { onsubmit: e => { e.preventDefault(); act(f.querySelector('button'), async () => then(await post(path, values(f)))); } }, field('Your password', 'password', { type: 'password', autocomplete: 'current-password', required: true }), h('.formend', h('button.btn', label))); return f; };
  const step = () => fill(two, h('p' + (u.totp_enabled ? '.ok' : ''), u.totp_enabled ? 'On. Signing in needs a code from your authenticator app.' : 'Off. With it, a stolen password is not enough.'),
    u.totp_enabled ? confirm('Turn off', '/api/account/totp/disable', () => { u.totp_enabled = false; toast('Two-step sign-in is off'); step(); }) : confirm('Set up', '/api/account/totp/setup', r => {
      const code = h('form.stack', { onsubmit: e => { e.preventDefault(); act(code.querySelector('button'), async () => { await post('/api/account/totp/enable', { code: values(code).code.replace(/\s/g, '') }); u.totp_enabled = true; toast('Two-step sign-in is on'); step(); }); } },
        field('Code from the app', 'code', { inputmode: 'numeric', autocomplete: 'one-time-code', required: true, maxlength: 12 }), h('.formend', h('button.btn.pri', 'Turn on'), button('Cancel', step, 'quiet')));
      fill(two, h('p', 'Scan this with your authenticator app, or type the key.'), h('img.qr', { src: r.qr, alt: 'QR code' }), h('p.code', r.secret), code);
    }));
  step();
  return h('main.adm.one', h('.phead', h('h1', 'Your account')), h('div', panel(u.username, h('p', u.role === 'admin' ? 'Admin' : 'Member'), h('.line', button('Sign out', b => act(b, async () => { await post('/api/logout'); me.user = null; await session(); }), 'pri'))), panel('Password', pw), panel('Two-step sign-in', two)));
}
