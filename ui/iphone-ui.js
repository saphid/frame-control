// The iPhone part of Tools → Phone notifications.
//
// Turns the on-Frame worker (ui/frame_iphone.py, through /api/iphone) on and off and walks
// through pairing over Bluetooth. Polls every 3 s, only while the page is open and the Frame
// is online. Everything a phone names is escaped before it reaches the page.
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.FrameIPhoneUI = factory();
})(typeof window === 'object' ? window : globalThis, function () {
  'use strict';
  const POLL_MS = 3000;
  const SHARE = 'On the iPhone, open Settings → Bluetooth, tap ⓘ next to Frame and turn on Share System Notifications.';
  const FAILED = {
    timeout: 'No iPhone paired in time.',
    classic_only: 'The iPhone paired in a way that can’t share notifications. On the iPhone, choose Forget This Device for the Frame, then try again.',
    advertising: 'The Frame couldn’t show itself over Bluetooth.',
  };

  function esc(value) {
    return String(value ?? '').replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch]);
  }

  // [what to say, [[action, label, extra attributes], ...]] for each state of the helper.
  function view(s) {
    const phone = s.phone || 'your iPhone';
    const pair = ['pair', 'Pair an iPhone'], again = ['pair', 'Pair again'], forget = ['forget', 'Forget this iPhone'];
    switch (s.enabled ? s.state : 'off') {
      case 'off': return ['Off. Needs no app on the iPhone.', []];
      case 'no_bluetooth': return s.reason === 'powered_off'
        ? ['Bluetooth is off on the Frame.', [['poweron', 'Turn on Bluetooth']]]
        : ['The Frame’s Bluetooth isn’t available.', [['retry', 'Try again']]];
      case 'unpaired': return ['On. No iPhone paired yet.', [pair]];
      case 'connecting': return [`Looking for ${phone}. Keep it near the Frame with Bluetooth on.`, [again, forget]];
      case 'connected': return [`${phone} is connected. Shown ${s.shown || 0}, skipped ${s.skipped || 0} (rate limit).`, [forget]];
      case 'needs_repair': return s.reason === 'not_paired'
        ? [`${phone} is no longer paired with the Frame.`, [again, forget]]
        : [`${phone} isn’t sharing notifications. ${SHARE}`, [['retry', 'Try again'], again, forget]];
      case 'pair_conflict': return ['The Frame already has these phones. If one is this iPhone, remove it here (Bluetooth calls from it stop too) and choose Forget This Device for the Frame on the iPhone.',
        [...(s.old || []).map(o => ['removeold', `Remove ${o.name || o.address}`, ` data-address="${esc(o.address)}"`]),
          ['pairanyway', 'My iPhone isn’t listed'], ['cancel', 'Cancel']]];
      case 'pair_open': return [(s.detail === 'rejected' ? 'Code rejected. ' : s.detail === 'expired' ? 'The code expired. ' : '')
        + 'On the iPhone, open Settings → Bluetooth and tap Frame under Other Devices. You have 5 minutes.', [['cancel', 'Cancel']]];
      case 'pair_confirm': return /^\d{6}$/.test(s.code || '')
        ? [`Does the iPhone show ${s.code}?`, [['confirm', 'Yes, it matches', ` data-code="${s.code}"`], ['reject', 'No']]]
        : ['The phone asked to pair without a code, so it can’t be checked.', [['reject', 'Reject']]];
      case 'pair_verify': return ['Paired. Checking that the iPhone can share notifications…', []];
      case 'pair_done': return [`${phone} is paired. One last step: ${SHARE} If the switch isn’t there, turn the iPhone’s Bluetooth off and on.`, [['dismiss', 'Done']]];
      case 'pair_failed': return [FAILED[s.reason] || 'Pairing didn’t finish.', [again, ['dismiss', 'Close']]];
      default: return ['Starting…', []];
    }
  }

  function buttonsHtml(s) {
    return view(s)[1].map(([action, label, extra], i) =>
      `<button class="small${i || action === 'removeold' ? '' : ' action'}" data-iphone-action="${action}"${extra || ''}>${esc(label)}</button>`).join('');
  }

  function mount(deps) {
    const { document, api, online, location } = deps;
    const setTimer = deps.setTimer || setTimeout;
    const clearTimer = deps.clearTimer || clearTimeout;
    const $ = id => document.getElementById(id);
    let last = null, timer = null, busy = false, sequence = 0, failure = '', drawn = null;

    function render() {
      const s = last;
      if (s) {
        $('iphoneToggle').textContent = s.enabled ? 'Turn off' : 'Turn on';
        $('iphoneStatus').textContent = view(s)[0];
        const html = buttonsHtml(s);
        if (html !== drawn) $('iphoneButtons').innerHTML = drawn = html;  // a poll keeps the focused button
      }
      const error = failure || (s && s.error) || '';
      $('iphoneError').hidden = !error;
      $('iphoneError').textContent = error;
      $('iphoneToggle').disabled = busy;
    }

    async function ask(body, mine) {
      try {
        const state = await api('/api/iphone', body);
        if (mine !== sequence) return;
        last = state;
        if (body.action !== 'status') failure = '';
      } catch (e) {
        if (mine !== sequence || e.stale) return;
        // An action's error stays until the next action; a poll's goes with the next good poll.
        const text = e.offline ? 'Waiting for the Frame' : e.message;
        if (body.action !== 'status') failure = text;
        else if (last) last = { ...last, error: text };
        else { $('iphoneError').hidden = false; $('iphoneError').textContent = text; return; }
      }
      render();
    }

    async function run(body) {
      if (busy) return;
      busy = true;
      render();
      try { await ask(body, ++sequence); } finally { busy = false; render(); }
    }

    const open = () => location.hash === '#phone';

    async function tick() {
      timer = null;
      if (!open()) return;
      if (online() && !busy) await ask({ action: 'status' }, ++sequence);
      if (open() && !timer) timer = setTimer(tick, POLL_MS);
    }

    function refresh() {
      if (timer) clearTimer(timer);
      timer = null;
      return tick();
    }

    $('iphoneToggle').addEventListener('click', () => run(last && last.enabled
      ? { action: 'disable' } : { action: 'enable', privacy: $('phonePrivacy').value }));
    $('phonePrivacy').addEventListener('change', () => {
      if (last && last.enabled) return run({ action: 'options', privacy: $('phonePrivacy').value });
    });
    $('iphoneButtons').addEventListener('click', e => {
      const button = e.target.closest('button[data-iphone-action]');
      if (!button) return;
      const { iphoneAction: action, address, code } = button.dataset;
      return run({ action, ...(address ? { address } : {}), ...(code ? { code } : {}) });
    });
    return { refresh, state: () => last };
  }

  return { mount, view, buttonsHtml, esc, POLL_MS };
});
