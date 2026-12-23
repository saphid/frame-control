// Frame Control phone notifications card (Tools → Phone notifications).
//
// Turns the on-Frame worker (ui/frame_phone.py, through /api/phone) on and off,
// lists phones asking to pair (approve after comparing the key) and paired
// phones. Polls every 3 s, only while the card is open and the Frame is online:
// a KDE Connect pairing request expires after about 30 s. Everything a phone
// names (its name, id, key) is escaped before it reaches the page.
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.FramePhoneUI = factory();
})(typeof window === 'object' ? window : globalThis, function () {
  'use strict';
  const POLL_MS = 3000;

  function esc(value) {
    return String(value ?? '').replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch]);
  }

  function statusText(s) {
    if (s.updating) return "Updating the phone helper… Alerts may be missed until it's done.";
    if (!s.enabled) return "Off. Turn on to pair an Android phone.";
    if (s.stale) return "Waiting for the phone helper to check in…";
    if (!s.worker) return "Starting…";
    const parts = ["On."];
    const phones = s.phones || [];
    if (!s.daemon) {
      parts.push("Waiting for KDE Connect on the Frame. Frame Control retries automatically.");
    } else if (!phones.length && s.name) {
      parts.push(`In the KDE Connect app on your phone, pair with “${s.name}”.`);
    } else {
      if (s.name) parts.push(`KDE Connect name: ${s.name}.`);
      if (phones.some(p => !p.reachable)) {
        parts.push("Check Wi-Fi and open KDE Connect on the disconnected phone. If it drops out when locked, check Android’s battery restrictions for KDE Connect.");
      }
      if (phones.some(p => p.reachable)) {
        parts.push("Missing alerts? Check KDE Connect’s notification access on Android. Call alerts also need Phone permission.");
      }
    }
    return parts.join(" ");
  }

  function requestsHtml(s) {
    const asks = (s.enabled && s.pairingRequests) || [];
    if (!asks.length) return '';
    return '<h3>Pairing requests</h3><p class="hint">Approve only if the key matches the one your phone shows.</p>'
      + asks.map(r => `<div class="item"><div class="grow"><div class="t">${esc(r.name)}</div>`
        + `<div class="s">Key: ${esc(r.key)}</div></div>`
        + `<button class="small action" data-phone-action="accept" data-device="${esc(r.id)}" data-key="${esc(r.key)}"${/^[\da-f]{8}$/i.test(r.key) ? '' : ' disabled'}>Approve</button>`
        + `<button class="small" data-phone-action="reject" data-device="${esc(r.id)}">Reject</button></div>`).join('');
  }

  function phonesHtml(s) {
    if (!s.enabled || s.worker === false || s.daemon === false) return '';
    const phones = s.phones || [];
    if (!phones.length) return '<div class="sub">No paired phones yet.</div>';
    return '<h3>Paired phones</h3>' + phones.map(p => `<div class="item"><div class="grow"><div class="t">${esc(p.name)}</div>`
      + `<div class="s">${p.reachable ? 'Connected' : 'Not connected'}</div></div>`
      + `<button class="small" data-phone-action="ring" data-device="${esc(p.id)}"${p.reachable ? '' : ' disabled'}>Find my phone</button>`
      + `<button class="small" data-phone-action="unpair" data-device="${esc(p.id)}"${p.reachable ? ''
        : ' disabled title="Connect the phone first: KDE Connect on the Frame can hang unpairing a phone that\'s away"'}>Unpair</button></div>`).join('');
  }

  function mount(deps) {
    const { document, api, online, location, getDevice } = deps;
    const log = deps.log || (() => {});
    const setTimer = deps.setTimer || setTimeout;
    const clearTimer = deps.clearTimer || clearTimeout;
    const $ = id => document.getElementById(id);
    let last = null, target = null, timer = null, busy = false, sequence = 0, pendingPrivacy = null;
    let unanswered = null;  // a change sent to a headset that hasn't been confirmed

    const on = s => !!(s.enabled || s.updating);  // an update only pauses it

    function showError(message) {
      $('phoneError').hidden = !message;
      $('phoneError').textContent = message || '';
    }

    const took = (change, s) => change.action === 'options' ? s.privacy === change.privacy : on(s) === (change.action === 'enable');

    function show(s, device) {
      if (device !== getDevice()) return reset();
      if (!online()) return unavailable();
      if (s.updateAvailable && last?.updateTimedOut && s.updateTimedOut == null) s = {...s, updateTimedOut: true};
      // Sleep ages the heartbeat. Give the helper two five-second checks to catch up.
      if (s.stale) {
        s = {...s, staleSince: last?.staleSince ?? Date.now()};
        if (Date.now() - s.staleSince >= 10000) s.error = "The phone notifications worker isn't responding. Turn it off and on again.";
      }
      last = s;
      target = device;
      $('phoneToggle').disabled = $('phonePrivacy').disabled = false;
      $('phoneToggle').textContent = on(s) ? 'Turn off' : 'Turn on';
      // A new error takes back what was chosen before it. Later polls repeat it, and don't.
      if (on(s) || (s.error || null) !== (pendingPrivacy?.error || null) || pendingPrivacy?.device !== device) pendingPrivacy = null;
      $('phonePrivacy').value = pendingPrivacy?.value || (s.privacy === 'full' ? 'full' : 'app');
      $('phoneStatus').textContent = statusText(s);
      $('phoneUpdateNotice').hidden = $('phoneUpdate').disabled = !s.updateAvailable;
      $('phoneCounts').hidden = !s.enabled;
      $('phoneCounts').textContent = `Shown ${s.shown || 0}, skipped ${s.skipped || 0}.`
        + (s.restarts ? ` KDE Connect restarts: ${s.restarts}.` : '');
      if (unanswered?.device === device && took(unanswered, s)) unanswered = null;
      showError([unanswered?.device === device && "Your last change wasn't saved, because the connection dropped. Try again.",
        s.updateAvailable && s.updateTimedOut
          ? 'The previous helper is still running. Restart the Frame and reopen this card to finish updating.'
          : s.error].filter(Boolean).join(' '));
      $('phoneRequests').innerHTML = requestsHtml(s);
      $('phonePhones').innerHTML = phonesHtml(s);
      $('phoneTest').disabled = !s.enabled;
    }

    function unavailable(e) {
      last = target = null;
      $('phoneStatus').textContent = e && !e.offline ? 'Could not check phone status. Retrying…' : 'Waiting for the Frame…';
      $('phoneCounts').hidden = true;
      $('phoneUpdateNotice').hidden = $('phoneUpdate').disabled = true;
      $('phoneRequests').innerHTML = $('phonePhones').innerHTML = '';
      $('phoneToggle').disabled = $('phonePrivacy').disabled = $('phoneTest').disabled = true;
      showError(e && !e.offline && e.message);
    }

    function reset() {
      ++sequence;
      busy = false;
      // A new route can still point to the headset this choice belongs to.
      if (pendingPrivacy?.device !== getDevice()) pendingPrivacy = null;
      $('phonePrivacy').value = pendingPrivacy?.value || '';
      $('phoneToggle').textContent = 'Turn on';
      $('phoneCounts').textContent = '';
      unavailable();
      // A pending poll for the previous headset may never finish.
      if (open() && !timer) timer = setTimer(tick, POLL_MS);
    }

    async function run(body) {
      if (busy || !last) return;
      if (target !== getDevice() || !online()) return reset();
      const mine = ++sequence, device = target;
      busy = true;
      const change = unanswered = ['enable', 'disable', 'options'].includes(body.action) ? { ...body, device } : null;
      if (body.action === 'update') {
        $('phoneStatus').textContent = 'Updating phone notifications…';
        log('Updating phone notifications…');
        $('phoneRequests').innerHTML = $('phonePhones').innerHTML = '';
      }
      for (const control of document.querySelectorAll('#phone button, #phone select')) control.disabled = true;
      let result, error;
      try {
        result = await api('/api/phone', body, device);
      } catch (e) {
        error = e;
      }
      if (body.action === 'update') log(error ? `Updating phone notifications failed: ${error.message}` : 'Phone notifications update ended', error ? 'e' : '');
      if (unanswered === change && !(error?.offline || error?.stale)) unanswered = null;
      if (mine !== sequence) return;
      busy = false;
      if (device !== getDevice()) return reset();
      if (error && (error.offline || error.stale)) return unavailable();
      if (error && body.action === 'update') return unavailable(error);
      show(result || last, device);
      if (error) showError(error.message);
    }

    const open = () => location.hash === '#phone';

    async function tick() {
      timer = null;
      if (!open()) return;
      if (!busy && !online()) {
        ++sequence;
        unavailable();
      } else if (!busy) {
        const mine = ++sequence, device = getDevice();
        try {
          const state = await api('/api/phone', { action: 'status' }, device);
          if (mine === sequence && open()) show(state, device);
        } catch (e) {
          if (mine === sequence && open()) unavailable(e);
        }
      }
      if (open() && !timer) timer = setTimer(tick, POLL_MS);
    }

    function refresh() {
      if (timer) clearTimer(timer);
      timer = null;
      return tick();
    }

    $('phoneToggle').addEventListener('click', () => run(last && on(last)
      ? { action: 'disable' } : { action: 'enable', privacy: $('phonePrivacy').value }));
    $('phonePrivacy').addEventListener('change', () => {
      if (last && on(last)) run({ action: 'options', privacy: $('phonePrivacy').value });
      else pendingPrivacy = { device: target, value: $('phonePrivacy').value, error: last?.error };
    });
    $('phoneTest').addEventListener('click', () => run({ action: 'test' }));
    $('phoneUpdate').addEventListener('click', () => run({ action: 'update' }));
    for (const id of ['phoneRequests', 'phonePhones']) {
      $(id).addEventListener('click', e => {
        const button = e.target.closest('button[data-phone-action]');
        if (button && !button.disabled) {
          const { phoneAction: action, device, key } = button.dataset;
          return run({ action, device, ...(action === 'accept' ? { key } : {}) });
        }
      });
    }
    return { refresh, reset, state: () => last };
  }

  return { mount, statusText, requestsHtml, phonesHtml, esc, POLL_MS };
});
