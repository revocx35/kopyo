// What the pages use and a television's browser lacks. Samsung TVs from 2022 have Chromium 85, and it never changes.
(function () {
  'use strict';
  var add = function (on, name, fn) { if (!on[name]) Object.defineProperty(on, name, { value: fn, writable: true, configurable: true }); };
  add(Element.prototype, 'replaceChildren', function () { while (this.lastChild) this.removeChild(this.lastChild); this.append.apply(this, arguments); });
  add(Object, 'hasOwn', function (o, k) { return Object.prototype.hasOwnProperty.call(o, k); });
  [Array, String].forEach(function (T) { add(T.prototype, 'at', function (n) { n = Math.trunc(n) || 0; return this[n < 0 ? this.length + n : n]; }); });
  // Every focus on a TV comes from its remote control, so :focus says the same as :focus-visible.
  try { document.querySelector(':focus-visible'); } catch (e) {
    ['matches', 'closest', 'querySelector', 'querySelectorAll'].forEach(function (name) {
      [Element.prototype, Document.prototype].forEach(function (on) {
        var own = on[name];
        if (own) on[name] = function (s) { return own.call(this, String(s).replace(/:focus-visible/g, ':focus')); };
      });
    });
  }
})();
