// The iPhone part of Tools → Phone notifications.
//
// Turns the on-Frame worker (ui/frame_iphone.py, through /api/iphone) on and off and walks
// through pairing over Bluetooth. phone-ui.js owns polling and the shared privacy choice.
// Everything a phone names is escaped before it reaches the page.
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.FrameIPhoneUI = factory();
})(typeof window === 'object' ? window : globalThis, function () {
  'use strict';
  const SHARE = 'On the iPhone, open Settings → Bluetooth, tap ⓘ next to Frame and turn on Share System Notifications.';
  const FAILED = {
    timeout: 'No iPhone paired in time.',
    classic_only: 'The iPhone paired in a way that can’t share notifications. On the iPhone, choose Forget This Device for the Frame, then try again.',
    advertising: 'The Frame couldn’t show itself over Bluetooth.',
    conflicts: 'Couldn’t check which phones are paired with the Frame. Try pairing again.',
    remove_failed: 'Couldn’t remove the selected phone. Pair again to check the list and retry.',
  };

  function esc(value) {
    return String(value ?? '').replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch]);
  }

  // [what to say, [[action, label, extra attributes], ...]] for each state of the helper.
  function view(s) {
    const phone = s.phone || 'your iPhone';
    const recovery = (action, label) => [action, label,
      /^[0-9a-f]{32}$/.test(s[action + '_id'] || '')
        ? ` data-action-id="${s[action + '_id']}"` + (s.address ? ` data-address="${esc(s.address)}"` : '')
        : ' disabled title="Update Frame Control and restart the Frame"'];
    const pair = recovery('start_pairing', 'Pair an iPhone'), again = recovery('start_pairing', 'Pair again');
    const retry = recovery('retry_connection', 'Try again');
    const forget = ['forget', 'Forget this iPhone',
      s.address ? ` data-address="${esc(s.address)}"` : ' disabled'];
    const prompt = /^[0-9a-f]{32}$/.test(s.prompt || '') ? ` data-prompt="${s.prompt}"` : ' disabled';
    const cancel = ['cancel_attempt', 'Cancel', /^[0-9a-f]{32}$/.test(s.attempt || '')
      ? ` data-attempt="${s.attempt}"` : ' disabled title="Update Frame Control and restart the Frame to use Cancel"'];
    switch (s.enabled ? s.state : 'off') {
      case 'off': return ['Off. Needs no app on the iPhone.', []];
      case 'no_bluetooth': return s.reason === 'powered_off'
        ? ['Bluetooth is off on the Frame.', [recovery('power_on_adapter', 'Turn on Bluetooth')]]
        : ['The Frame’s Bluetooth isn’t available.', [retry]];
      case 'unpaired': return ['On. No iPhone paired yet.', [pair]];
      case 'blocked': return ['Notifications paused. Remove the previous iPhone in Bluetooth settings now. Check storage and turn notifications off before signing out.', []];
      case 'forgetting': return ['Stopping notifications and removing the iPhone…', []];
      case 'forget_failed':
        if (s.reason === 'unsaved') return [`Couldn’t save the change. Remove ${phone} in Bluetooth settings on the Frame now. Notifications may resume if the worker restarts.`, [forget]];
        if (s.reason === 'storage') return [`Notifications stopped. Check storage on the Frame, then try removing ${phone} again.`, [forget]];
        return [`Notifications stopped. Couldn’t remove ${phone}. Try again or remove it in Bluetooth settings on the Frame.`, [forget]];
      case 'connecting': return [`Looking for ${phone}. Keep it near the Frame with Bluetooth on.`, [again, forget]];
      case 'connected': return [`${phone} is connected. Shown ${s.shown || 0}, skipped ${s.skipped || 0} (rate limit).`, [forget]];
      case 'needs_repair': return s.reason === 'not_paired'
        ? [`${phone} is no longer paired with the Frame.`, [again, forget]]
        : [`${phone} isn’t sharing notifications. ${SHARE}`, [retry, again, forget]];
      case 'pair_conflict': {
        if (![s.attempt, s.list_id].every(id => /^[0-9a-f]{32}$/.test(id || ''))) {
          return ['Update Frame Control and restart the Frame to choose from the paired phones.', [cancel]];
        }
        const list = ` data-attempt="${s.attempt}" data-list-id="${s.list_id}"`;
        return ['The Frame already has these phones. If one is this iPhone, remove it here (Bluetooth calls from it stop too) and choose Forget This Device for the Frame on the iPhone.',
          [...(s.old || []).map(o => ['remove_listed', `Remove ${o.name || o.address}`, `${list} data-address="${esc(o.address)}"`]),
            ['pair_unlisted', 'My iPhone isn’t listed', list], cancel]];
      }
      case 'pair_open': return [(s.detail === 'rejected' ? 'Code rejected. ' : s.detail === 'expired' ? 'The code expired. ' : '')
        + 'On the iPhone, open Settings → Bluetooth and tap Frame under Other Devices. You have 5 minutes.', [cancel]];
      case 'pair_confirm': return /^\d{6}$/.test(s.code || '')
        ? [`Does the iPhone show ${s.code}?`, [['confirm', 'Yes, it matches', ` data-code="${s.code}"${prompt}`], ['reject', 'No', prompt]]]
        : ['The phone asked to pair without a code, so it can’t be checked.', [['reject', 'Reject', prompt]]];
      case 'pair_wait': return ['Waiting for the iPhone to finish pairing…', [cancel]];
      case 'pair_verify': return ['Paired. Checking that the iPhone can share notifications…', []];
      case 'pair_done': return [`${phone} is paired. One last step: ${SHARE} If the switch isn’t there, turn the iPhone’s Bluetooth off and on.`, [['dismiss', 'Done']]];
      case 'pair_failed':
        if (s.reason === 'unverified') return ['Couldn’t verify the paired iPhone. Notifications are paused. Pair again to retry.', [again]];
        if (s.reason === 'interrupted') return ['Pairing was cancelled or interrupted. Notifications are paused. Pair again to resume.', [again]];
        if (s.reason === 'storage') return ['Pairing wasn’t saved. Notifications are paused. Check storage on the Frame and pair again.', [again]];
        if (s.reason === 'unsaved') return ['Pairing was refused. Check storage and remove the previous iPhone in Bluetooth settings now. It may reconnect if the worker restarts.', []];
        return [FAILED[s.reason] || 'Pairing didn’t finish.', [again, ['dismiss', 'Close']]];
      default: return ['Starting…', []];
    }
  }

  function buttonsHtml(s) {
    return view(s)[1].map(([action, label, extra], i) =>
      `<button class="small${i || action === 'remove_listed' ? '' : ' action'}" data-iphone-action="${action}"${extra || ''}>${esc(label)}</button>`).join('');
  }

  return { view, buttonsHtml, esc };
});
