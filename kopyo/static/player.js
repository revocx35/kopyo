// The player. Times on screen are the film's own: `offset` (where the server started this stream) + the video's clock.
import { TV, act, api, button, clock, dots, fill, get, h, ico, language, post, saves, select, settled, toast } from './ui.js';

const TYPES = { h264: 'avc1.640029', hevc: 'hvc1.1.6.L120.90', hevc10: 'hvc1.2.4.L153.B0', av1: 'av01.0.08M.08', av110: 'av01.0.12M.10', vp9: 'vp09.00.40.08', vp910: 'vp09.02.41.10', ac3: 'ac-3', eac3: 'ec-3', opus: 'opus', flac: 'fLaC' };
function caps() {
  const v = document.createElement('video'), ms = window.ManagedMediaSource || window.MediaSource, ok = t => ms ? ms.isTypeSupported(t) : v.canPlayType(t) !== '';
  // Tizen can report support for the audio alone and still reject it in the combined fMP4 stream. Ask for AAC.
  const out = Object.entries(TYPES).filter(([k, c]) => !(TV && (k === 'opus' || k === 'eac3')) && ok(`${/ac3|opus|flac/.test(k) ? 'audio' : 'video'}/mp4; codecs="${c}"`)).map(([k]) => k);
  if (v.canPlayType('audio/mpeg')) out.push('mp3');
  // older TVs do not know the question: there the app on the TV answers it (tv.js)
  if (matchMedia('(dynamic-range: high)').matches || document.documentElement.hasAttribute('data-hdr')) out.push('hdr');
  return out;
}
const store = { get(k, d) { try { const v = localStorage.getItem('kopyo.' + k); return v === null ? d : JSON.parse(v); } catch { return d; } }, set(k, v) { try { localStorage.setItem('kopyo.' + k, JSON.stringify(v)); } catch { /* private mode */ } } };
let hlsLoading;
const loadHls = () => hlsLoading ||= new Promise((ok, no) => { const s = document.createElement('script'); s.src = '/static/hls.min.js'; s.onload = () => ok(window.Hls); s.onerror = () => { hlsLoading = null; no(new Error('The player could not be loaded.')); }; document.head.append(s); });

export async function play(view, id, back) {
  await settled();
  const m = await get('/api/media/' + id), ahead = m.now - Date.now() / 1000, t = await get('/api/titles/' + encodeURIComponent(m.key)).catch(() => ({}));
  if (!view.alive) return null;
  const ep = m.kind === 'show' ? t.episodes?.find(e => e.season === m.season && e.episode === m.episode) : null, at = m.kind === 'show' ? ep : t;
  view.name(m.title);
  view.enter(null);
  const abilities = caps(), video = h('video', { playsinline: true, 'aria-label': m.title });
  let s = null, hls = null, offset = 0, dur = m.duration, start = at?.position && !at.watched ? at.position : 0, target = null, wave = 0, tries = 0;
  let quality = store.get('quality', 0), audio = null, cues = [], sub = null, delay = 0, dragging = null, over = false, leaving = false, menu = null, watched = 0;
  let pending = 0;                                                // the wave whose new stream is on its way
  let run = true, hold = false;                                   // run: it should be playing; hold: we stopped the old picture ourselves
  if (!TV) { video.volume = store.get('volume', 1); video.muted = store.get('muted', false); }       // a TV has its own

  const now = () => target ?? Math.min(dur || Infinity, offset + video.currentTime);
  // -- screen
  const wait = h('.wait'), oops = h('.oops', { hidden: true, role: 'alert' }), cueText = h('span'), cueBox = h('.cues', { hidden: true }, cueText), skipBox = h('div'), flash = h('.flash', { 'aria-hidden': 'true' }), bigPlay = h('button.round.tap', { type: 'button', hidden: true, 'aria-label': 'Play', onclick: () => pp() }, ico('play'));
  const bufEl = h('i.buf'), fillEl = h('i.fill'), knob = h('i.knob'), tip = h('output', { hidden: true }), segs = Object.values(m.markers).map(([a, b]) => h('i.seg-m', { data: { a, b } }));
  const track = h('.track', { role: 'slider', tabindex: 0, 'aria-label': 'Position', 'aria-valuemin': 0 }, bufEl, segs, fillEl, knob, tip);
  const tNow = h('span', clock(start)), tEnd = h('span', clock(dur)), quietly = { type: 'button' };
  const round = (icon, label, fn) => h('button.round', { ...quietly, 'aria-label': label, title: label, onclick: fn }, ico(icon));
  const sound = () => {
    if (!video.volume) { video.volume = 0.5; video.muted = false; }
    else video.muted = !video.muted;
  };
  const toggle = round('pause', 'Pause', () => pp());
  const mute = round(video.muted || !video.volume ? 'mute' : 'vol', 'Sound', sound);
  mute.classList.add('mute');
  const volume = h('input.vol', { type: 'range', min: 0, max: 1, step: 0.05, value: video.muted ? 0 : video.volume, 'aria-label': 'Volume', oninput: () => { video.volume = Number(volume.value); video.muted = false; } });
  const canFull = document.fullscreenEnabled || document.webkitFullscreenEnabled, full = round('full', 'Full screen', () => fullscreen());
  const bCc = round('cc', 'Subtitles', () => pop(bCc, subMenu)), bSound = round('sound', 'Sound track', () => pop(bSound, soundMenu)), bGear = round('gear', 'Quality', () => pop(bGear, qualityMenu));
  const goNext = () => { if (m.next) leave('#/play/' + m.next.media_id, true); }, foot = h('footer', h('.time', tNow, track, tEnd), h('.ctl', toggle, round('b10', 'Back 10 seconds', () => jump(-10)), round('f10', 'Forward 10 seconds', () => jump(10)),
    mute, volume, m.next && round('next', 'Next episode', goNext), h('span.gap'), bCc, bSound, bGear, canFull && full));
  const root = h('main.player', video, h('.shade'), cueBox, wait, h('header', round('back', 'Back', () => leave(back)), h('div', h('b', m.title),
    h('small', m.kind === 'show' ? dots(`S${m.season} E${m.episode}`, ep?.name) : t.year))), skipBox, flash, bigPlay, foot, oops);

  let idleTimer;
  const awake = () => { root.classList.remove('idle'); clearTimeout(idleTimer); idleTimer = setTimeout(() => { if (!video.paused && !menu && dragging == null && !root.querySelector(':focus-visible:not(video)')) root.classList.add('idle'); }, 2800); };
  const fail = text => { wait.hidden = true; oops.hidden = false; fill(oops, h('h1', 'This does not play'), h('p', text), h('.acts', button('Try again', () => { oops.hidden = true; tries = 0; begin(now()); }, 'pri'), button('Go back', () => leave(back)))); };

  // -- the stream
  const same = mine => mine === wave && view.alive;
  // A dropped connection can outlast the stream's own retries. Keep the requested
  // position, but let a newer seek or leaving the player cancel recovery.
  const reconnect = [1000, 2000, 4000, 8000, 8000, 8000];
  const transient = e => [0, 502, 503, 504].includes(e.code);
  async function begin(position, attempt = 0) {
    const mine = pending = ++wave;
    wait.hidden = false; target = position;
    if (s) { const old = s; s = null; api('DELETE', '/api/play/' + old.id).catch(() => {}); }
    try {
      const a = await post('/api/play', { media_id: id, position, caps: abilities, max_height: quality, ...(audio == null ? {} : { audio }) });
      if (!same(mine)) { api('DELETE', '/api/play/' + a.id).catch(() => {}); return; }
      await use(a, position, mine);
    } catch (e) {
      if (!same(mine)) return;
      if (transient(e) && attempt < reconnect.length) {
        await new Promise(resolve => setTimeout(resolve, reconnect[attempt]));
        if (same(mine)) return begin(position, attempt + 1);
      } else fail(e.message);
    }
    if (pending === mine) pending = 0;
  }
  async function use(a, position, mine) {
    s = a; dur = a.duration || dur; offset = a.offset; audio = a.audio;
    if (!dubChosen) wantedDub = [store.get('dub_fetch', ''), ...m.languages, navigator.language.slice(0, 2), 'en'].find(l => m.names[l] && !dubHere(l)) || Object.keys(m.names).find(l => !dubHere(l)) || wantedDub;
    root.dataset.stream = a.mode === 'transcode' ? `${a.height}p, converted on ${a.on === 'CPU' ? 'the processor' : 'the GPU'}` : a.height ? `${a.height}p original` : '';
    tEnd.textContent = clock(dur); track.setAttribute('aria-valuemax', Math.round(dur));
    segs.forEach(x => { x.style.left = `${x.dataset.a / dur * 100}%`; x.style.width = `${(x.dataset.b - x.dataset.a) / dur * 100}%`; });
    hls?.destroy(); hls = null;
    const inside = Math.max(0, position - offset);
    if (a.mode === 'direct') { video.src = a.url; if (inside) video.currentTime = inside; } else {
      const Hls = await loadHls();
      if (!same(mine)) return;
      if (Hls.isSupported()) {
        hls = new Hls({ enableWorker: false, startPosition: inside, ...(TV ? { maxBufferLength: 16, maxMaxBufferLength: 30, backBufferLength: 8 } : { maxBufferLength: 40, maxMaxBufferLength: 60, backBufferLength: 60 }),   // a TV has little memory
           manifestLoadingMaxRetry: 3, fragLoadingMaxRetry: 5 });
        hls.on(Hls.Events.ERROR, (_e, d) => {
          if (!d.fatal || !same(mine)) return;
          if (d.type === Hls.ErrorTypes.MEDIA_ERROR && tries++ < 2) hls.recoverMediaError(); else again();
        });
        hls.loadSource(a.url); hls.attachMedia(video);
      } else { video.src = a.url; if (inside) video.addEventListener('loadedmetadata', () => { video.currentTime = inside; }, { once: true }); }
    }
    hold = false;
    if (over || !run) { if (!run) video.addEventListener('loadeddata', () => { wait.hidden = true; target = null; }, { once: true }); return; }
    video.play().then(() => {}, e => { if (e.name === 'NotAllowedError' && same(mine)) { run = false; wait.hidden = true; bigPlay.hidden = false; paused(); } });
  }
  // The stream broke: the server may have restarted, or the connection was away for a while.
  let lastBreak = 0;
  function again() { if (Date.now() - lastBreak > 60000) tries = 0; lastBreak = Date.now(); if (tries++ < 3) begin(now()); else fail('The stream stopped. The file may be damaged, or the server is busy.'); }
  video.addEventListener('error', () => { if (s && !hls && view.alive) again(); });

  let outrun = 0;
  async function seek(to, change) {
    to = Math.max(0, Math.min(to, Math.max(0, dur - 1)));
    over = false; draw(to);
    const local = to - offset;
    let ready = s?.mode === 'direct';
    for (let i = 0; !ready && i < video.buffered.length; i++) ready = local >= video.buffered.start(i) - 0.2 && local < video.buffered.end(i) - 0.5;
    // a place in the old stream is no use when another stream is about to replace it
    if (!change && s && ready && !pending) { target = to; video.currentTime = Math.max(0, local); return; }
    if (!s) return begin(to);
    const mine = pending = ++wave, sid = s.id;
    target = to; wait.hidden = false; hold = true; video.pause();
    try {
      const a = await post(`/api/play/${sid}/seek`, { position: to, max_height: quality, ...(audio == null ? {} : { audio }) });
      if (same(mine)) await use(a, to, mine);
    } catch (e) {
      if (!same(mine)) return;
      // 409: an older seek reached the server after this one and won there. Nobody waits for that one any more, so ask again.
      if (e.code === 409 && outrun++ < 3) { setTimeout(() => { if (same(mine)) seek(to, true); }, 200); return; }
      if (transient(e)) return begin(to);
      if (e.code === 404 || e.code === 409 || e.code === 500) { s = null; begin(to); } else fail(e.message);
    }
    if (pending === mine) { pending = 0; outrun = 0; }
  }
  let jumpTimer, jumpTo = null;
  // A short sign that a key or a double tap was understood, on the side it concerns.
  const blink = (side, ...what) => { fill(flash, h('span.' + side, what)); };
  function jump(by) { blink(by < 0 ? 'l' : 'r', ico(by < 0 ? 'b10' : 'f10'), '10 s'); jumpTo = Math.max(0, Math.min(dur - 1, (jumpTo ?? now()) + by)); draw(jumpTo); clearTimeout(jumpTimer); jumpTimer = setTimeout(() => { const to = jumpTo; jumpTo = null; seek(to); }, 280); awake(); }
  const pp = () => {
    run = !run;
    if (run && over) seek(0); else if (run) video.play().catch(() => {}); else video.pause();
    paused();
  };

  // -- the clock on screen
  function draw(p) {
    const pc = dur ? Math.min(100, p / dur * 100) : 0;
    fillEl.style.width = `${pc}%`; knob.style.left = `${pc}%`; tNow.textContent = clock(p);
    track.setAttribute('aria-valuenow', Math.round(p)); track.setAttribute('aria-valuetext', clock(p));
  }
  let cueAt = -1;
  function showCue(p) {
    p -= delay;
    let lo = 0, hi = cues.length;
    while (lo < hi) { const mid = (lo + hi) >> 1; if (cues[mid][0] <= p) lo = mid + 1; else hi = mid; }
    const live = [];
    for (let i = lo - 1; i >= 0 && i > lo - 8; i--) if (cues[i][1] > p) live.unshift(cues[i][2]);
    const text = live.join('\n');
    if (text !== cueAt) { cueAt = text; cueText.textContent = text; cueBox.hidden = !text; }
  }
  const skipped = new Set();
  let offer = '';
  function markers(p) {
    let want = '';
    for (const [k, [a, b]] of Object.entries(m.markers)) {
      if (p < a || p >= b - 1) { if (p < a - 5) skipped.delete(k); continue; }
      const toEnd = b > dur - 25;
      if (k === 'credits' && m.next) want = 'next'; else if (!(k === 'credits' && toEnd)) want = k;
      if (m.skip_mode === 'off' && want !== 'next') want = '';
      if (m.skip_mode === 'auto' && want && want !== 'next' && !skipped.has(k)) { skipped.add(k); toast(k === 'intro' ? 'Intro skipped' : 'Credits skipped'); seek(b); return; }
      if (m.skip_mode === 'auto' && want === 'next' && toEnd && !skipped.has(k)) { skipped.add(k); goNext(); return; }
    }
    if (!want && m.next && dur > 300 && p > dur - 20) want = 'next';
    if (want === offer) return;
    offer = want;
    fill(skipBox, want && h('button.btn.skip', { ...quietly, onclick: () => want === 'next' ? goNext() : seek(m.markers[want][1]) }, want === 'next' ? 'Next episode' : want === 'intro' ? 'Skip intro' : 'Skip credits'));
  }
  let frame;
  const loop = () => {
    if (!view.alive) return;
    frame = requestAnimationFrame(loop);
    const p = now();
    if (dragging == null && jumpTo == null) draw(p);
    if (target == null) { showCue(p); if (!video.paused && dragging == null) markers(p); }
    const n = video.buffered.length;
    if (n && dur) { const a = offset + video.buffered.start(n - 1), b = offset + video.buffered.end(n - 1); bufEl.style.left = `${a / dur * 100}%`; bufEl.style.width = `${Math.min(dur - a, b - a) / dur * 100}%`; }
  };
  video.addEventListener('timeupdate', () => { if (target != null && !video.seeking && Math.abs(offset + video.currentTime - target) < 8 && video.readyState > 2) target = null; });
  video.addEventListener('playing', () => { wait.hidden = true; target = null; awake(); });
  video.addEventListener('seeked', () => { if (video.readyState > 2) { wait.hidden = true; target = null; } });
  video.addEventListener('waiting', () => { wait.hidden = false; });
  const paused = () => { const p = !run; toggle.replaceChildren(ico(p ? 'play' : 'pause')); toggle.setAttribute('aria-label', p ? 'Play' : 'Pause'); toggle.title = p ? 'Play' : 'Pause'; awake(); };
  video.addEventListener('play', () => { run = true; bigPlay.hidden = true; paused(); });
  video.addEventListener('pause', () => { if (hold) return; run = false; paused(); if (!leaving) save(); });
  video.addEventListener('volumechange', () => { mute.replaceChildren(ico(video.muted || !video.volume ? 'mute' : 'vol')); volume.value = video.muted ? 0 : video.volume; store.set('volume', video.volume); store.set('muted', video.muted); });
  video.addEventListener('ended', () => {
    if (dur && now() < dur - 30) return again();                  // a stream that ended too early
    over = true; watched = dur; save(dur);
    if (m.next) goNext(); else leave(back);
  });

  // -- progress and keeping the session alive
  // With the time by the server's clock: a save that arrives late must not undo what happened since.
  const save = (p = now(), opts) => { if (!s || (target != null && p !== dur)) return; if (Math.abs(p - watched) < 1 && !opts && p !== dur) return; watched = p;
    const job = api('POST', '/api/progress', { media_id: id, position: Math.max(0, p), at: Date.now() / 1000 + ahead }, opts).catch(() => {}).finally(() => saves.delete(job));
    saves.add(job);
  };
  const beat = setInterval(async () => {                          // also when the tab is hidden: the sound goes on
    if (!s) return;
    if (run) save();
    const sid = s.id;
    try { await post(`/api/play/${sid}/ping`, { position: Math.max(0, now()) }); } catch (e) { if (e.code === 404 && s?.id === sid) { s = null; begin(now()); } }
  }, 12000);
  const bye = closing => { keepDelay(closing); if (!s) return; save(now(), { keepalive: true }); api('DELETE', '/api/play/' + s.id, undefined, { keepalive: true }).catch(() => {}); s = null; };
  const hide = e => { if (!e.persisted) bye(true); else { keepDelay(true); save(now(), { keepalive: true }); } };
  addEventListener('pagehide', hide);
  // Next episodes replace this one, so one step back is always the page it was started from, if there was one.
  function leave(to, replace) { leaving = true; if (replace) location.replace(to); else if (to) history.back(); else location.replace('#/home'); }
  view.end(() => {
    bye(); clearInterval(beat); cancelAnimationFrame(frame); clearTimeout(idleTimer); clearTimeout(jumpTimer);
    hls?.destroy(); video.pause(); video.removeAttribute('src'); video.load();
    removeEventListener('pagehide', hide); document.removeEventListener('keydown', keys); dim();
    if ('mediaSession' in navigator) { navigator.mediaSession.metadata = null; for (const k of Object.keys(remote)) try { navigator.mediaSession.setActionHandler(k, null); } catch { /* not known here */ } }
    if (document.fullscreenElement && !location.hash.startsWith('#/play')) document.exitFullscreen().catch(() => {});
  });

  // -- the timeline: click, drag, touch
  const pos = e => { const b = track.getBoundingClientRect(); return Math.max(0, Math.min(1, (e.clientX - b.left) / b.width)) * dur; };
  const hint = (p, on) => { tip.hidden = !on; if (on) { tip.textContent = clock(p); tip.style.left = `${p / dur * 100}%`; } };
  track.addEventListener('pointerdown', e => { if (e.button || !dur) return; track.setPointerCapture(e.pointerId); dragging = pos(e); draw(dragging); hint(dragging, true); });
  track.addEventListener('pointermove', e => { const p = pos(e); if (dragging != null) { dragging = p; draw(p); } hint(p, true); awake(); });
  track.addEventListener('pointerleave', () => { if (dragging == null) hint(0, false); });
  track.addEventListener('pointerup', () => { if (dragging == null) return; const p = dragging; dragging = null; hint(0, false); seek(p); });
  track.addEventListener('pointercancel', () => { dragging = null; hint(0, false); });

  // -- menus
  const close = back => { const btn = back === true || menu?.querySelector(':focus-visible') ? menu?.owner : null; menu?.remove(); menu = null; btn?.focus({ focusVisible: back === true }); };
  function pop(btn, make) { const was = menu?.owner; close(); if (was === btn) return awake(); const el = h('.menu', { role: 'menu', 'aria-label': btn.title }); el.owner = btn; menu = el; foot.append(el); make(el); awake(); el.querySelector('[aria-checked=true],button')?.focus({ focusVisible: false }); }
  const opt = (label, on, fn, note) => h('button.opt', { ...quietly, role: 'menuitemradio', 'aria-checked': String(on), onclick: fn }, ico('check'), h('span', label, note && h('small', note)));
  const step = (label, value, less, more) => h('.step', h('span', label), h('div', round('minus', `${label}: less`, less), h('span', value), round('plus', `${label}: more`, more)));
  let subSize = store.get('subsize', 1);
  const fonts = { Default: '', 'Sans serif': 'sans-serif', Serif: 'serif', Monospace: 'monospace', Cursive: 'cursive' };
  const colors = { White: '#ffffff', Black: '#000000', Yellow: '#ffff00', Cyan: '#00ffff',
    Green: '#00ff00', Red: '#ff0000', Blue: '#0000ff', Pink: '#ffa8d9' };
  const defaults = { font: 'Default', text: 'White', background: 'Black', opacity: 67, position: 'Bottom',
    Bold: false, Italic: false, Outline: false, Shadow: false };
  let look = { ...defaults, ...store.get('captions', {}) };
  function paint() {
    root.style.setProperty('--subsize', subSize);
    cueBox.dataset.position = look.position;
    const alpha = Math.round(look.opacity * 2.55).toString(16).padStart(2, '0');
    const shadows = look.Outline ? ['-.06em 0 black', '.06em 0 black', '0 -.06em black', '0 .06em black'] : [];
    if (look.Shadow) shadows.push('.07em .07em .14em black');
    Object.assign(cueText.style, { fontFamily: fonts[look.font], fontWeight: look.Bold ? '700' : '',
      fontStyle: look.Italic ? 'italic' : '', color: colors[look.text], backgroundColor: colors[look.background] + alpha,
      textShadow: shadows.join(',') || 'none' });
  }
  paint();
  const subName = x => [language(x.lang), x.forced && 'forced', x.hi && 'for the hard of hearing'].filter(Boolean).join(', ');
  // The menu is drawn anew after each choice, and what was pressed keeps the focus.
  function subMenu(el) {
    const words = x => x?.getAttribute('aria-label') || x?.textContent;
    const re = () => {
      const was = el.contains(document.activeElement) && words(document.activeElement), keep = el.scrollTop;
      fill(el, inner());
      el.scrollTop = keep;
      (was && [...el.querySelectorAll('button,select')].find(x => words(x) === was) || el.querySelector('[aria-checked=true]'))?.focus({ preventScroll: true, focusVisible: false });
    };
    const saveLook = () => {
      store.set('subsize', subSize);
      store.set('captions', look);
      paint();
    };
    const size = by => {
      subSize = Math.max(0.5, Math.min(2.5, Math.round((subSize + by) * 10) / 10));
      saveLook(); re();
    };
    const choice = (label, key, options) => h('.step', h('span', label),
      select(options, look[key], value => { look[key] = value; saveLook(); }, label));
    const toggle = key => h('button.opt', { ...quietly, role: 'menuitemcheckbox', 'aria-checked': String(look[key]),
      onclick: e => {
        look[key] = !look[key];
        e.currentTarget.setAttribute('aria-checked', String(look[key]));
        saveLook();
      } }, ico('check'), h('span', key));
    const opacity = by => {
      look.opacity = Math.max(0, Math.min(100, Math.round(look.opacity / 10 + by) * 10));
      saveLook(); re();
    };
    const nudge = by => h('button.round.nudge', { ...quietly, 'aria-label': `Show subtitles ${Math.abs(by)} seconds ${by < 0 ? 'earlier' : 'later'}`, onclick: () => { setDelay(delay + by); re(); } }, `${by < 0 ? '−' : '+'}${Math.abs(by)}`);
    const reach = (where, label) => opt(label, scope === where, () => { setDelay(delay, where); re(); });
    const inner = () => [h('h4', 'Subtitles'), opt('Off', !sub, () => { pickSub(null); re(); }),
      m.subtitles.map(x => opt(subName(x), sub?.ref === x.ref, () => { pickSub(x); re(); }, x.title || { net: 'Downloaded', file: 'File', video: 'In the video' }[x.source])),
      sub?.source === 'net' && button('Wrong subtitles? Get others', b => act(b, async () => { const old = sub, n = picks; await post(`/api/media/${id}/subtitles/${old.ref}/another`); poll(old, old.lang, n); close(); }, 'Looking for another one'), 'quiet'),
      sub && [h('h4', 'Delay'), h('.step.delay', nudge(-0.5), nudge(-0.1), h('output', `${delay > 0 ? '+' : delay < 0 ? '−' : ''}${Math.abs(delay).toFixed(1)} s`), nudge(0.1), nudge(0.5)),
        m.kind === 'show' && [reach('episode', 'Only this episode'), reach('season', m.season ? `All of season ${m.season}` : 'All specials'), reach('show', 'The whole show')],
        h('h4', 'Look'), step('Size', `${Math.round(subSize * 100)}%`, () => size(-0.1), () => size(0.1)),
        choice('Font', 'font', Object.keys(fonts)), choice('Text color', 'text', Object.keys(colors)),
        choice('Background', 'background', Object.keys(colors)),
        step('Opacity', `${look.opacity}%`, () => opacity(-1), () => opacity(1)),
        choice('Position', 'position', ['Bottom', 'Middle', 'Top']),
        ['Bold', 'Italic', 'Outline', 'Shadow'].map(toggle),
        button('Reset appearance', () => { look = { ...defaults }; subSize = 1; saveLook(); re(); }, 'quiet')],
      m.key.startsWith('tt') && [h('h4', 'Download subtitles'), h('.fetch', select(Object.entries(m.names), wanted, x => { wanted = x; store.set('fetch', x); }, 'Language'), button(m.kind === 'show' ? 'Get for the whole show' : 'Download', download, '', 'down'))]];
    re();
  }
  // what to offer: what was asked for last, the server's languages, the viewer's own
  let wanted = [store.get('fetch', ''), ...m.languages, navigator.language.slice(0, 2), 'en'].find(l => m.names[l] && !here(l)) || Object.keys(m.names).find(l => !here(l)) || 'en';
  function here(l) { return m.subtitles.find(x => x.lang === l && !x.forced && !x.hi) || m.subtitles.find(x => x.lang === l && !x.forced); }
  // For a show always every season and episode, this one first.
  const download = b => act(b, async () => {
    const l = wanted, n = picks, show = m.kind === 'show', track = here(l), missing = !track;
    if (track) {
      pickSub(track);
      close();
      if (!show) return;
    }
    const a = await post(`/api/titles/${m.key}/subtitles`, { languages: [l], first: id });
    const others = a.queued - (missing ? 1 : 0), name = m.names[l] || language(l);
    if (missing) poll(null, l, n);
    toast(!a.queued ? `${name} is already there${show ? ' for every episode' : ''}` : !show ? `Looking for ${name} subtitles` :
      `Looking for ${name} subtitles for ${missing ? `this episode${others ? ` and ${others} more` : ''}` : `${others} ${others === 1 ? 'episode' : 'episodes'}`}`);
    if (missing) close();
  });

  // -- the delay: kept by the server for this person, one per language, for an episode, a season or the show
  let scope = 'episode', unsaved = null, saveTimer, sending = null;
  function useDelay() { const d = m.delays[sub?.lang]; delay = d?.seconds || 0; scope = d?.scope || 'episode'; cueAt = -1; }
  function setDelay(seconds, where = scope) {
    delay = Math.max(-600, Math.min(600, Math.round(seconds * 10) / 10)); scope = where; cueAt = -1;
    m.delays[sub.lang] = { seconds: delay, scope };
    // several quick presses are one change, but one for another language or reach must not swallow the last
    if (unsaved && (unsaved.lang !== sub.lang || unsaved.scope !== scope)) keepDelay();
    unsaved = { lang: sub.lang, seconds: delay, scope };
    clearTimeout(saveTimer); saveTimer = setTimeout(keepDelay, 600);
  }
  // One after the other, because a later one may replace an earlier one. When the page closes nothing can wait any more.
  const queue = [], tell = body => api('PUT', `/api/media/${id}/delay`, body, { keepalive: true });
  function keepDelay(closing) {
    clearTimeout(saveTimer);
    if (unsaved) queue.push(unsaved);
    unsaved = null;
    if (closing === true) { for (const x of queue.splice(0)) tell(x).catch(() => {}); return; }
    if (sending || !queue.length) return;
    sending = (async () => {
      while (queue.length) try { await tell(queue.shift()); } catch { if (view.alive) toast('The delay could not be saved'); }
    })().finally(() => { saves.delete(sending); sending = null; });
    saves.add(sending);
  }

  let picks = 0;                                                  // the viewer's own choices: a late find must not undo them
  let selection = 0;
  async function pickSub(x, quiet) {
    const mine = ++selection, current = () => view.alive && mine === selection;
    if (!quiet) picks++;
    sub = x; cues = []; useDelay(); cueBox.hidden = true;
    if (!quiet) store.set('sub', x ? { lang: x.lang, hi: x.hi, forced: x.forced } : null);
    if (!x) return;
    const embedded = x.source === 'video', name = m.names[x.lang] || language(x.lang);
    const loading = embedded && setTimeout(() => {
      if (current()) toast(`Preparing ${name} subtitles. Large videos can take a few minutes.`);
    }, 1200);
    try {
      // A proxy may time out while the server is still extracting the tracks into its cache.
      for (let attempt = 0; current(); attempt++) {
        try {
          const d = await get(`/api/media/${id}/subtitles/${x.ref}`);
          if (!current()) return;
          cues = d.cues;
          showCue(now());
          if (!cues.length) toast(`No captions found in this ${name} track`);
          else if (embedded && !quiet) toast(`${name} subtitles are on`);
          return;
        } catch (e) {
          if (!embedded || e.code !== 504 || attempt >= 14) throw e;
          await new Promise(resolve => setTimeout(resolve, 2000));
        }
      }
    } catch (e) {
      if (current()) { sub = null; toast(e.message); }
    } finally { if (loading) clearTimeout(loading); }
  }
  // A fetched subtitle appears a few seconds later: look for it for a minute.
  function poll(old, lang, chosen) {
    if (!view.alive) return;
    let n = 0;
    const known = new Set(m.subtitles.map(x => x.ref)), timer = setInterval(async () => {
      if (!view.alive || ++n > 20) { clearInterval(timer); if (view.alive) toast(`No ${old ? 'other ' : ''}${language(lang)} subtitles found${m.kind === 'show' ? ' for this episode' : ''}`); return; }
      const now = await get('/api/media/' + id).catch(() => null), fresh = now?.subtitles, x = fresh?.find(k => k.lang === lang && !known.has(k.ref));
      if (!view.alive || !x) return;
      clearInterval(timer); m.subtitles = fresh;
      if (old && unsaved?.lang !== lang) m.delays = now.delays;     // the old one's delay went with it
      if (picks === chosen) pickSub(x);
      toast(`${language(lang)} subtitles are here`);
    }, 3000);
    view.end(() => clearInterval(timer));
  }
  let dubChosen = false;
  let wantedDub = [store.get('dub_fetch', ''), ...m.languages, navigator.language.slice(0, 2), 'en'].find(l => m.names[l]) || Object.keys(m.names)[0] || 'en';
  function dubHere(l) { return s?.audios.find(a => a.lang === l); }
  let dubTimer = null, soundRedraw = null;
  async function refreshDubs(announce = false) {
    if (!view.alive) return;
    const known = new Set((s?.audios || []).map(a => a.index));
    const prevActive = new Map((m.dubs_active || []).map(j => [j.lang, j]));
    const d = await get(`/api/media/${id}/dubs`).catch(() => null);
    if (!view.alive || !d) return;
    m.dubs_active = d.active || [];
    if (s && d.audios) s.audios = d.audios;
    if (announce && d.audios) {
      for (const a of d.audios) {
        if (!known.has(a.index) && prevActive.has(a.lang)) toast(`${m.names[a.lang] || language(a.lang)} dub is ready`);
      }
      for (const [lang] of prevActive) {
        if (!m.dubs_active.some(x => x.lang === lang) && !d.audios.some(a => a.lang === lang)) {
          toast(`Could not get ${m.names[lang] || language(lang)} dub`);
        }
      }
    }
    if (menu?.owner === bSound && soundRedraw) soundRedraw();
    if (!m.dubs_active.length && dubTimer) { clearInterval(dubTimer); dubTimer = null; }
  }
  function ensureDubPolling() {
    if (!view.alive || dubTimer || !(m.dubs_active || []).length) return;
    dubTimer = setInterval(() => refreshDubs(true), 10000);
  }
  view.end(() => { if (dubTimer) { clearInterval(dubTimer); dubTimer = null; } });
  const fetchDub = b => act(b, async () => {
    const l = wantedDub, show = m.kind === 'show', track = dubHere(l), missing = !track;
    if (track) {
      close(); audio = track.index; seek(now(), true);
      if (!show) return;
    }
    const a = await post(`/api/titles/${m.key}/dubs`, { lang: l, first: id });
    if (!view.alive) return;
    const name = m.names[l] || language(l);
    if (a.queued) {
      m.dubs_active = [...(m.dubs_active || []).filter(x => x.lang !== l), { lang: l, state: a.state || 'working', note: `Looking for ${name} dub` }];
      ensureDubPolling();
    }
    toast(!a.queued ? `${name} audio is already there${show ? ' for every episode' : ''}` : !show ? `Looking for ${name} dub` :
      `Looking for ${name} dub for ${a.queued} ${a.queued === 1 ? 'episode' : 'episodes'}`);
    if (missing) close();
  });
  function soundMenu(el) {
    const words = x => x?.getAttribute('aria-label') || x?.textContent;
    const re = () => {
      if (!el.isConnected) return;
      const was = el.contains(document.activeElement) && words(document.activeElement), keep = el.scrollTop;
      fill(el, inner());
      el.scrollTop = keep;
      (was && [...el.querySelectorAll('button,select')].find(x => words(x) === was) || el.querySelector('[aria-checked=true]'))?.focus({ preventScroll: true, focusVisible: false });
    };
    soundRedraw = re;
    const ch = n => n > 6 ? '7.1' : n > 2 ? '5.1' : n === 2 ? 'Stereo' : 'Mono';
    const srcLabel = { video: 'In the video', file: 'File', adm: 'Dub' };
    const inner = () => [
      h('h4', 'Sound'),
      (s?.audios || []).map(a => opt(
        a.lang ? language(a.lang) : (a.index < 0 ? 'Dub' : `Track ${a.index}`),
        a.index === audio,
        () => { close(); audio = a.index; seek(now(), true); },
        [a.title, ch(a.channels), srcLabel[a.source]].filter(Boolean).join(', '),
      )),
      !s?.audios?.length && h('p', 'No sound track'),
      (m.dubs_active || []).map(j => h('p.now', h('small', j.note || `Looking for ${m.names[j.lang] || language(j.lang)} dub`))),
      m.dubs_enabled && [
        h('h4', 'Get dub'),
        h('.fetch', select(Object.entries(m.names), wantedDub, x => { dubChosen = true; wantedDub = x; store.set('dub_fetch', x); }, 'Language'),
          button(m.kind === 'show' ? 'Get for the whole show' : 'Get dub', fetchDub, '', 'down')),
      ],
    ];
    re();
    refreshDubs(false);
  }
  function qualityMenu(el) {
    const set = q => { close(); quality = q; store.set('quality', q); seek(now(), true); }, src = s?.source_height || 1080;
    fill(el, h('h4', 'Quality'), opt('Best', !quality, () => set(0), src ? `Up to ${src}p` : ''), [2160, 1440, 1080, 720, 480, 360].filter(q => q < src).map(q => opt(`${q}p`, quality === q, () => set(q), { 1080: '8 Mbit/s', 720: '4 Mbit/s', 480: '1.8 Mbit/s', 360: '0.9 Mbit/s' }[q])),
      root.dataset.stream && h('p.now', h('small', `Now: ${root.dataset.stream}${s?.reason ? `. Converted because: ${s.reason}` : ''}`)));
  }

  // -- full screen, keys, taps, the phone's own controls
  function fullscreen() {
    if (document.fullscreenElement || document.webkitFullscreenElement) return (document.exitFullscreen || document.webkitExitFullscreen).call(document);
    // the whole page, so that the next episode stays in full screen
    const el = document.documentElement;
    return Promise.resolve((el.requestFullscreen || el.webkitRequestFullscreen).call(el)).then(() => screen.orientation?.lock?.('landscape').catch(() => {}), () => {});
  }
  const keys = e => {
    if (e.ctrlKey || e.metaKey || e.altKey || document.querySelector('dialog[open]')) return;
    if (e.target.tagName === 'SELECT' && e.key !== 'Escape') return awake();
    if (e.target === volume && /^(Arrow|Home|End|Page)/.test(e.key)) return awake();
    const k = e.key.toLowerCase(), onButton = e.target.closest?.('button') && (k === ' ' || k === 'enter');
    if (onButton) return awake();
    if (menu && /^(arrow(up|down)|home|end)$/.test(k)) {
      const all = [...menu.querySelectorAll('button')], at = all.indexOf(document.activeElement);
      e.preventDefault();
      return all[k === 'home' ? 0 : k === 'end' ? all.length - 1 : (at + (k === 'arrowdown' ? 1 : -1) + all.length) % all.length]?.focus({ focusVisible: true });
    }
    const f = { ' ': pp, k: pp, arrowleft: () => jump(-10), arrowright: () => jump(10), j: () => jump(-10), l: () => jump(10), arrowup: () => vol(0.1), arrowdown: () => vol(-0.1),
      f: () => canFull && fullscreen(), m: sound, c: () => pickSub(sub ? null : prefer() || m.subtitles[0] || null), n: () => m.next && goNext(), s: () => skipBox.firstChild?.click(),
      escape: () => { if (menu) close(true); else if (!document.fullscreenElement) leave(back); }, home: () => seek(0) }[k];
    if (!f) return;
    e.preventDefault();
    f(); awake();
  };
  const vol = by => { video.volume = Math.max(0, Math.min(1, video.volume + by)); video.muted = false; };
  document.addEventListener('keydown', keys);
  root.addEventListener('pointermove', e => { if (e.pointerType === 'mouse') awake(); });
  let tapped = 0;
  root.addEventListener('click', e => {
    if (e.target !== video && !e.target.classList.contains('shade')) { if (menu && e.target.isConnected && !menu.contains(e.target) && !e.target.closest('.ctl')) close(); return awake(); }
    if (menu) return close();
    if (e.pointerType === 'mouse' || !e.pointerType) return pp();
    const side = e.clientX / innerWidth, twice = Date.now() - tapped < 320;
    tapped = twice ? 0 : Date.now();
    if (twice && (side < 0.35 || side > 0.65)) return jump(side < 0.5 ? -10 : 10);
    if (root.classList.contains('idle')) awake(); else { clearTimeout(idleTimer); if (!video.paused) root.classList.add('idle'); }
  });
  video.addEventListener('dblclick', e => { if (canFull && matchMedia('(hover: hover)').matches) { e.preventDefault(); fullscreen(); } });
  const remote = { play: () => { if (!run) pp(); }, pause: () => { if (run) pp(); }, seekbackward: () => jump(-10), seekforward: () => jump(10), nexttrack: m.next ? goNext : null, seekto: d => seek(d.seekTime) };
  if ('mediaSession' in navigator) {
    navigator.mediaSession.metadata = new MediaMetadata({ title: ep?.name || m.title, artist: m.kind === 'show' ? m.title : '', artwork: m.key.startsWith('tt') ? [{ src: `/api/img/${m.key}/poster` }] : [] });
    for (const [k, f] of Object.entries(remote)) try { navigator.mediaSession.setActionHandler(k, f); } catch { /* not known here */ }
  }
  let lock = null;
  const dim = () => { lock?.release().catch(() => {}); lock = null; };
  const keepOn = async () => {
    if (lock && !lock.released) return;
    const got = await navigator.wakeLock?.request('screen').catch(() => null);
    if (!got) return;
    dim(); lock = got;
    if (!view.alive || video.paused) dim();                       // it came too late
  };
  video.addEventListener('playing', keepOn); video.addEventListener('pause', dim);

  // -- which subtitles to start with: the last choice, else the first chosen language when the film speaks another one
  function prefer() {
    const last = store.get('sub', undefined), find = (l, forced = false) => m.subtitles.find(x => x.lang === l && x.forced === forced && !x.hi) || m.subtitles.find(x => x.lang === l && x.forced === forced);
    if (last) return find(last.lang, last.forced) || null;
    return m.languages.map(l => find(l)).find(Boolean) || null;
  }
  view.shown = () => {
    awake(); loop();
    ensureDubPolling();
    begin(start).then(() => {
      const last = store.get('sub', undefined), spoken = s?.audios.find(a => a.index === audio)?.lang;
      if (!picks && last !== null && !(last === undefined && spoken && spoken === m.languages[0])) { const x = prefer(); if (x) pickSub(x, true); }
    });
  };
  return root;
}
