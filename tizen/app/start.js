// The whole app: find the Kopyo server and open its TV page. Everything else comes from the server, so that a new version
// of Kopyo needs no new installation on the TV.
(function () {
  'use strict';
  var say = document.getElementById('say'), form = document.getElementById('form'), input = document.getElementById('address'), go = document.getElementById('go');
  var KEYS = ['MediaPlayPause', 'MediaPlay', 'MediaPause', 'MediaStop', 'MediaFastForward', 'MediaRewind', 'MediaTrackNext', 'MediaTrackPrevious'];
  KEYS.forEach(function (k) { try { window.tizen.tvinputdevice.registerKey(k); } catch (e) { /* this remote has no such key */ } });

  function exit() { try { window.tizen.application.getCurrentApplication().exit(); } catch (e) { window.close(); } }
  function saved(value) { try { if (value !== undefined) localStorage.setItem('server', value); return localStorage.getItem('server') || ''; } catch (e) { return ''; } }
  function hdr() { try { return window.webapis.avinfo.isHdrTvSupport(); } catch (e) { return false; } }

  // Only https: the password goes this way, and the browser keeps Kopyo's cookie for nothing else.
  function clean(text) {
    text = text.trim();
    if (!text) return '';
    if (!/^[a-z]+:\/\//i.test(text)) text = 'https://' + text;
    try { var u = new URL(text); return u.protocol === 'https:' && u.hostname && !u.username ? u.origin : ''; } catch (e) { return ''; }
  }
  var fixed = clean(window.KOPYO_SERVER || '');        // a package made for one server opens no other
  function check(server) {
    return new Promise(function (ok, no) {
      var late = setTimeout(function () { no(new Error('late')); }, 9000);
      fetch(server + '/api/health', { cache: 'no-store', credentials: 'omit', redirect: 'error' }).then(function (r) { return r.json(); }).then(function (d) {
        clearTimeout(late);
        if (d && d.app === 'kopyo') ok(); else no(new Error('other'));
      }).catch(function (e) { clearTimeout(late); no(e); });
    });
  }
  function ask(text) { say.textContent = text; form.hidden = false; form.classList.toggle('fixed', !!fixed); go.textContent = fixed ? 'Try again' : 'Connect'; go.focus(); }
  function connect(server, tries) {
    form.hidden = true;
    say.textContent = 'Connecting';
    check(server).then(function () {
      saved(server);
      try { sessionStorage.setItem('opened', '1'); } catch (e) { /* then Back opens it again */ }
      location.href = server + '/tv?hdr=' + (hdr() ? 1 : 0);
    }, function () {
      // a TV that was just switched on may still be looking for its network
      if (tries) setTimeout(function () { connect(server, tries - 1); }, 2500);
      else ask('Kopyo does not answer at ' + server + '. Is the server on, and is the TV on your home network?');
    });
  }

  form.addEventListener('submit', function (e) {
    e.preventDefault();
    var server = fixed || clean(input.value);
    if (server) connect(server, 0); else ask('That is not an address Kopyo can use. It starts with https://');
  });
  document.addEventListener('keydown', function (e) {
    if (e.keyCode === 10009) { e.preventDefault(); if (document.activeElement === input) go.focus(); else exit(); }
    if (e.keyCode === 38 && !fixed) { e.preventDefault(); input.focus(); }
    if (e.keyCode === 40 || e.keyCode === 65376) { e.preventDefault(); go.focus(); }
    if (e.keyCode === 65385) go.focus();
  });
  // Coming back from Kopyo's page: the viewer chose to leave.
  function start() {
    var opened = '';
    try { opened = sessionStorage.getItem('opened'); sessionStorage.removeItem('opened'); } catch (e) { /* start as usual */ }
    if (opened) { exit(); return; }
    var server = fixed || saved();
    input.value = server;
    if (server) connect(server, 3); else ask('Where is your Kopyo?');
  }
  window.addEventListener('pageshow', function (e) { if (e.persisted) start(); });
  start();
})();
