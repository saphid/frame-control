/* Travel mode card: one switch for SteamVR's own vehicle tracking (docs/travel-mode.md).
 * Uses the shared page's guarded api()/act(). Shared by desktop, iPhone and Android. */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.FrameTravelUI = factory();
})(typeof window === 'object' ? window : globalThis, function () {
  'use strict';

  // What the card says for a status reply from /api/travel; pure, so it is tested directly.
  function describe(s) {
    if (!s) return { text: 'Checking travel mode…', button: 'Turn travel mode on', next: 'on', busy: true };
    if (typeof s.on !== 'boolean' || (!s.on && typeof s.live !== 'boolean')) {
      return { text: 'Could not check travel mode' + (s.error ? ': ' + s.error : '.'), button: 'Try again', next: 'status' };
    }
    let text, button, next;
    if (s.on) {
      if (s.live === true) {
        text = 'On. Tracking is set for a moving plane, train or car. Turn it off when you are back on solid ground.';
      } else if (s.live === false) {
        text = s.error ? 'Travel mode is currently off in SteamVR.'
          : 'SteamVR switched it off after the headset slept; putting it back now…';
      } else {
        text = 'Travel mode is enabled in Frame Control. Tracking could not be confirmed.';
      }
      button = 'Turn travel mode off';
      next = 'off';
    } else if (s.live === true) {
      text = s.error ? 'Still on in the headset. Try turning it off again.'
        : 'On in the headset. It turns off when the headset next sleeps.';
      button = 'Turn travel mode off';
      next = 'off';
    } else {
      text = 'Off. Normal room tracking.';
      button = 'Turn travel mode on';
      next = 'on';
    }
    if (s.note && !s.on && s.live === false) text += ' ' + s.note;
    if (s.error) text += ' ' + s.error;
    return { text, button, next, on: s.on || s.live === true };
  }

  function attach({ $, api, act, win = window, doc = document }) {
    const status = $('travelStatus'), button = $('travelToggle');
    if (!status || !button) return null;
    let seq = 0, timer = null, next = 'on', last = null, asking = 0;
    let shown = false;  // the headset the card and its button are about, once it was read
    const changing = new Set();  // headsets a change is under way on

    function render(s) {
      last = s;
      const d = describe(s);
      if (status.textContent !== d.text) status.textContent = d.text;
      button.textContent = d.button;
      button.disabled = !!d.busy || changing.has(win.connDevice);
      button.setAttribute('aria-pressed', d.on ? 'true' : 'false');
      next = d.next;
    }

    async function refresh() {
      const mine = ++seq, device = win.connDevice;
      // A poll can read the old value before a pending write takes effect.
      if (changing.has(device)) return;
      asking = mine;
      let s, error;
      try { s = await api('/api/travel', { action: 'status' }); } catch (e) { error = e; }
      if (mine !== seq) return;
      asking = 0;
      if (error) { shown = false; render({ error: error.message }); }
      else if (device === win.connDevice) { shown = device; render(s); }
    }

    function visible() { return win.location.hash === '#travel' && !doc.hidden; }

    function schedule() {
      if (timer) { win.clearTimeout(timer); timer = null; }
      if (visible()) timer = win.setTimeout(async () => { timer = null; await refresh(); schedule(); }, 15000);
    }

    button.addEventListener('click', async () => {
      const device = win.connDevice, action = next;
      // The button acts on the headset it describes, or not at all.
      if (next === 'status' || shown !== device) { render(null); await refresh(); return; }
      if (changing.has(device)) return;
      changing.add(device);
      ++seq;  // discard any status read that started before the click
      render(last);
      const label = action === 'on' ? 'Turn on travel mode' : 'Turn off travel mode';
      const s = await act(label, async () => {
        const r = await api('/api/travel', { action }, device);
        if (r.error || r.live !== (action === 'on')) {
          throw new Error(r.error || 'SteamVR did not confirm the change.');
        }
        return { ...r, message: action === 'on' ? 'Travel mode on' : 'Travel mode off' };
      });
      changing.delete(device);
      if (device !== win.connDevice) return;  // the card is about another headset now
      if (s) { shown = device; render(s); }
      else { render(null); await refresh(); }
    });

    // The app switched headsets: what the card says is about the old one.
    function forget() { ++seq; asking = 0; shown = false; render(null); }
    // The new one is connected: a card on screen reads it, unless it already has or is asking.
    function read() { if (visible() && shown === false && !asking) refresh(); }

    function show() { if (visible()) { refresh(); schedule(); } else schedule(); }
    win.addEventListener('hashchange', show);
    doc.addEventListener('visibilitychange', show);
    show();
    return { refresh, render, forget, read };
  }

  return { describe, attach };
});
