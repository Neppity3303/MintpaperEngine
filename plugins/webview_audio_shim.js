// Mintpaper page shim. Injected by WebviewPlugin
// as a WebKit2 user script at DOCUMENT_START in ALL_FRAMES, before any page
// script runs.
//
// Audio isolation. WebKit tags its PipeWire streams media.role=music, which
// is the restore key Spotify shares, and any server-side mute or volume on
// those streams (WebKit's set_is_muted, and also a page's el.volume /
// el.muted, which WebKit forwards to the stream) is persisted into that key.
// So the shim:
//   - routes every AudioContext through a master GainNode (ctx.destination),
//   - routes every <audio>/<video> into a shim-owned AudioContext with
//     createMediaElementSource, through a per-element GainNode,
//   - virtualizes HTMLMediaElement.volume/.muted (never forwarded to WebKit),
// and applies mute/volume ONLY as gain. The stream itself is never touched.
//
// window.__mp.setGain(g)    g in [0, 1]; 0 until the engine replays state.
// window.__mp.setPaused(p)  pause rAF, CSS animations and the media elements
//                           that were playing; resume restarts only those.
// window.__mp.state()       diagnostics.
(function () {
  'use strict';
  if (window.__mp) { return; }

  var gain = 0;           // silent until the engine's first APPLY_STATE
  var paused = false;
  var isTop = (window.top === window);

  var AC = window.AudioContext || window.webkitAudioContext;
  var Offline = window.OfflineAudioContext || window.webkitOfflineAudioContext;
  var HME = window.HTMLMediaElement;

  function warn(msg) {
    try { console.warn('[mintpaper] ' + msg); } catch (e) {}
  }

  function findDescriptor(obj, name) {
    for (var p = obj; p; p = Object.getPrototypeOf(p)) {
      var d = Object.getOwnPropertyDescriptor(p, name);
      if (d) { return { owner: p, desc: d }; }
    }
    return null;
  }

  // Ramp to g (no zipper noise), then land exactly on g: setTargetAtTime
  // only approaches its target, and muted must be exactly 0.
  function setNodeGain(param, g) {
    try {
      var ctx = param.__mpCtx;
      if (ctx.state !== 'running') {
        // A suspended clock would hold the old gain until it resumes.
        param.cancelScheduledValues(0);
        param.value = g;
        return;
      }
      var t = ctx.currentTime;
      param.cancelScheduledValues(t);
      param.setValueAtTime(param.value, t);
      param.setTargetAtTime(g, t, 0.015);
      param.setValueAtTime(g, t + 0.15);
    } catch (e) {
      param.value = g;
    }
  }

  // --- master gain per AudioContext -------------------------------------

  var masters = [];       // [{ctx, node}]
  var MASTER = typeof Symbol === 'function' ? Symbol('mpMaster') : '__mpMaster';
  var realDestGet = null;
  var origCreateGain = null;

  if (AC) {
    var dfound = findDescriptor(AC.prototype, 'destination');
    var gfound = findDescriptor(AC.prototype, 'createGain');
    if (dfound && dfound.desc.get && gfound) {
      realDestGet = dfound.desc.get;
      origCreateGain = gfound.desc.value;
      Object.defineProperty(dfound.owner, 'destination', {
        configurable: true,
        enumerable: dfound.desc.enumerable,
        get: function () {
          var real = realDestGet.call(this);
          if (Offline && this instanceof Offline) { return real; }
          var m = this[MASTER];
          if (!m) {
            m = origCreateGain.call(this);
            m.gain.__mpCtx = this;
            m.gain.value = gain;
            m.connect(real);
            Object.defineProperty(m, 'maxChannelCount', {
              get: function () { return real.maxChannelCount; }
            });
            Object.defineProperty(this, MASTER, { value: m });
            masters.push({ ctx: this, node: m });
          }
          return m;
        }
      });
    }
  }

  // --- media elements ---------------------------------------------------

  // Per element: virtual volume/muted, the source node (ours or the page's),
  // our per-element gain, and whether routing failed.
  var meta = new WeakMap();
  function st(el) {
    var s = meta.get(el);
    if (!s) {
      s = { volume: 1, muted: false, node: null, eg: null, failed: false,
            pageOwned: false, tracked: false };
      meta.set(el, s);
    }
    return s;
  }

  // Every media element seen, for pause/resume. Weak where possible.
  var known = [];
  var hasWeakRef = typeof WeakRef === 'function';
  function track(el) {
    var s = st(el);
    if (s.tracked) { return; }
    s.tracked = true;
    known.push(hasWeakRef ? new WeakRef(el) : { deref: function () { return el; } });
  }
  function knownElements() {
    var out = [];
    for (var i = known.length - 1; i >= 0; i--) {
      var el = known[i].deref();
      // Drop collected elements and detached idle ones (a detached element
      // that is playing, e.g. new Audio(), is still ours to pause).
      if (!el || (!el.isConnected && el.paused)) {
        if (el) { st(el).tracked = false; }
        known.splice(i, 1);
        continue;
      }
      out.push(el);
    }
    return out;
  }

  var nativeMuted = HME && findDescriptor(HME.prototype, 'muted');
  var nativeVolume = HME && findDescriptor(HME.prototype, 'volume');
  var nativePlay = HME && HME.prototype.play;
  var nativePause = HME && HME.prototype.pause;

  function elementGain(s) {
    return s.muted ? 0 : s.volume;
  }

  // A `muted` attribute makes WebKit create the pipeline muted, which writes
  // mute=true into the stream's role key. Move it into the virtual state
  // before the element loads.
  function neutralize(el) {
    var s = st(el);
    if (s.neutralized || !nativeMuted) { return; }
    s.neutralized = true;
    if (nativeMuted.desc.get.call(el)) {
      s.muted = true;
      el.removeAttribute('muted');
      nativeMuted.desc.set.call(el, false); // MP-NATIVE-WRITE (1 of 1)
    }
  }

  var mediaCtx = null;
  var origCreateMES = null;

  function route(el) {
    var s = st(el);
    track(el);
    neutralize(el);
    if (s.node) { return true; }
    if (!realDestGet || !origCreateMES) { s.failed = true; return false; }
    try {
      if (!mediaCtx) { mediaCtx = new AC(); }
      var node = origCreateMES.call(mediaCtx, el);
      var eg = origCreateGain.call(mediaCtx);
      eg.gain.__mpCtx = mediaCtx;
      eg.gain.value = elementGain(s);
      node.connect(eg);
      eg.connect(mediaCtx.destination);   // our master gain
      s.node = node;
      s.eg = eg;
      s.failed = false;
      if (mediaCtx.state === 'suspended') { mediaCtx.resume(); }
      return true;
    } catch (e) {
      s.failed = true;
      warn('could not route a media element (' + (e && e.name) + '); it stays silent');
      return false;
    }
  }

  if (AC) {
    var mfound = findDescriptor(AC.prototype, 'createMediaElementSource');
    if (mfound) {
      origCreateMES = mfound.desc.value;
      mfound.owner.createMediaElementSource = function (el) {
        var s = st(el);
        if (s.node) {
          if (s.node.context === this) { return s.node; }
          warn('createMediaElementSource on an element Mintpaper already routed');
          return origCreateMES.call(this, el);   // native InvalidStateError
        }
        var node = origCreateMES.call(this, el);
        // The page's graph ends at its ctx.destination, i.e. our master.
        s.node = node;
        s.pageOwned = true;
        s.failed = false;
        track(el);
        neutralize(el);
        return node;
      };
    }
  }

  if (HME) {
    // Virtual volume/muted: WebKit forwards the native ones to the PipeWire
    // stream (and so into the shared restore key).
    if (nativeVolume && nativeVolume.desc.set) {
      Object.defineProperty(nativeVolume.owner, 'volume', {
        configurable: true,
        enumerable: nativeVolume.desc.enumerable,
        get: function () { return st(this).volume; },
        set: function (v) {
          v = Number(v);
          if (!isFinite(v)) {
            throw new TypeError("The provided value is non-finite");
          }
          if (v < 0 || v > 1) {
            throw new DOMException('The volume provided (' + v +
              ') is outside the range [0, 1].', 'IndexSizeError');
          }
          var s = st(this);
          if (s.volume === v) { return; }
          s.volume = v;
          changed(this, s);
        }
      });
    }
    if (nativeMuted && nativeMuted.desc.set) {
      Object.defineProperty(nativeMuted.owner, 'muted', {
        configurable: true,
        enumerable: nativeMuted.desc.enumerable,
        get: function () {
          neutralize(this);
          return st(this).muted;
        },
        set: function (m) {
          neutralize(this);
          var s = st(this);
          m = !!m;
          if (s.muted === m) { return; }
          s.muted = m;
          changed(this, s);
        }
      });
    }

    HME.prototype.play = function () {
      if (!route(this)) {
        return Promise.reject(new DOMException(
          'Mintpaper could not route this element', 'NotAllowedError'));
      }
      return nativePlay.apply(this, arguments);
    };

    // Autoplay and anything bypassing the prototype. Media events do not
    // bubble, so listen in the capture phase.
    window.addEventListener('play', onPlay, true);
  }

  function onPlay(ev) {
    var el = ev.target;
    if (el instanceof HME && !route(el)) { nativePause.call(el); }
  }

  function changed(el, s) {
    if (s.eg) { setNodeGain(s.eg.gain, elementGain(s)); }
    setTimeout(function () {
      el.dispatchEvent(new Event('volumechange'));
    }, 0);
  }

  function scan(root) {
    if (!root || !root.querySelectorAll) { return; }
    var els = root.querySelectorAll('audio, video');
    for (var i = 0; i < els.length; i++) { route(els[i]); }
  }

  // Route elements as the parser inserts them, before autoplay can start.
  var observer = null;
  if (window.MutationObserver && HME) {
    observer = new MutationObserver(function (records) {
      for (var i = 0; i < records.length; i++) {
        var added = records[i].addedNodes;
        for (var j = 0; j < added.length; j++) {
          var n = added[j];
          if (n.nodeType !== 1) { continue; }
          if (n instanceof HME) { route(n); } else { scan(n); }
        }
      }
    });
    observer.observe(document, { childList: true, subtree: true });
  }

  // Shadow roots are invisible to the document observer, and the non-composed
  // `play` event does not leave them: observe each one as it is attached.
  // (Declarative shadow DOM is not covered.)
  var origAttachShadow = window.Element && Element.prototype.attachShadow;
  if (origAttachShadow) {
    Element.prototype.attachShadow = function () {
      var root = origAttachShadow.apply(this, arguments);
      try {
        if (observer) { observer.observe(root, { childList: true, subtree: true }); }
        root.addEventListener('play', onPlay, true);
      } catch (e) {}
      return root;
    };
  }

  // --- requestAnimationFrame / CSS / media pause ------------------------

  // While paused, callbacks are held with synthetic ids (above any id
  // WebKit hands out) so cancelAnimationFrame still works on them.
  var realRaf = window.requestAnimationFrame;
  var realCaf = window.cancelAnimationFrame;
  var pending = new Map();
  var nextHeldId = 0x40000000;
  if (realRaf) {
    window.requestAnimationFrame = function (cb) {
      if (paused) {
        var id = nextHeldId++;
        pending.set(id, cb);
        return id;
      }
      return realRaf.call(window, cb);
    };
  }
  if (realCaf) {
    window.cancelAnimationFrame = function (id) {
      if (pending.delete(id)) { return; }
      return realCaf.call(window, id);
    };
  }

  var pausedStyle = null;
  var resumeList = [];

  function applyPaused(p) {
    if (p === paused) { return false; }
    paused = p;
    if (p) {
      if (!pausedStyle) {
        pausedStyle = document.createElement('style');
        pausedStyle.textContent =
          '*,*::before,*::after{animation-play-state:paused!important}';
      }
      (document.head || document.documentElement).appendChild(pausedStyle);
      scan(document);
      resumeList = [];
      knownElements().forEach(function (el) {
        if (!el.paused) { resumeList.push(el); nativePause.call(el); }
      });
    } else {
      if (pausedStyle && pausedStyle.parentNode) {
        pausedStyle.parentNode.removeChild(pausedStyle);
      }
      var again = resumeList;
      resumeList = [];
      again.forEach(function (el) {
        var r = el.play();
        if (r && r.catch) { r.catch(function () {}); }
      });
      var cbs = Array.from(pending.values());
      pending.clear();
      cbs.forEach(function (cb) { realRaf.call(window, cb); });
    }
    window.dispatchEvent(new CustomEvent('wallpaperPause', { detail: p }));
    return true;
  }

  // --- state propagation to child frames --------------------------------

  function broadcast() {
    var msg = { __mp: 1, gain: gain, paused: paused };
    for (var i = 0; i < window.frames.length; i++) {
      try { window.frames[i].postMessage(msg, '*'); } catch (e) {}
    }
  }

  window.addEventListener('message', function (ev) {
    var d = ev.data;
    if (!d || d.__mp !== 1) { return; }
    if (d.hello) {
      // A child frame's shim asking for the current state.
      if (ev.source) {
        try {
          ev.source.postMessage({ __mp: 1, gain: gain, paused: paused }, '*');
        } catch (e) {}
      }
      return;
    }
    if (isTop || ev.source !== window.parent) { return; }
    api.setGain(d.gain);
    api.setPaused(d.paused);
  });

  // --- API ----------------------------------------------------------------

  var api = {
    setGain: function (g) {
      g = Number(g);
      if (!(g >= 0)) { g = 0; }
      if (g > 1) { g = 1; }
      gain = g;
      for (var i = masters.length - 1; i >= 0; i--) {
        if (masters[i].ctx.state === 'closed') { masters.splice(i, 1); continue; }
        setNodeGain(masters[i].node.gain, g);
      }
      broadcast();
    },
    setPaused: function (p) {
      applyPaused(!!p);
      broadcast();
    },
    state: function () {
      var els = knownElements();
      return {
        gain: gain,
        paused: paused,
        contexts: masters.map(function (m) { return m.ctx.state; }),
        routed: els.filter(function (e) { return !!st(e).node; }).length,
        known: els.length,
        failed: els.filter(function (e) { return st(e).failed; }).length
      };
    }
  };
  Object.defineProperty(window, '__mp', { value: Object.freeze(api) });

  if (!isTop) {
    try { window.parent.postMessage({ __mp: 1, hello: 1 }, '*'); } catch (e) {}
  }
})();
