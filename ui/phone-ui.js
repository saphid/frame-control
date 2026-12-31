// Frame Control phone notifications card (Tools → Phone notifications).
//
// Turns the on-Frame worker (ui/frame_phone.py, through /api/phone) on and off,
// lists phones asking to pair (approve after comparing the key) and paired
// phones. Polls every 3 s while open or reconciling a pending change, only when online:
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
    if (!s.enabled) return "Off. Nothing about phones runs on the Frame until you turn this on.";
    const parts = [s.worker ? "On." : "Starting…"];
    parts.push(s.daemon && s.name
      ? `In the KDE Connect app on your phone, pair with “${s.name}”.`
      : "Waiting for KDE Connect on the Frame.");
    parts.push(`Shown ${s.shown || 0}, skipped ${s.skipped || 0} (rate limit).`);
    return parts.join(" ");
  }

  // KDE Connect for Android, open on the Frame, takes the port ours needs; the error says so.
  function blockedHtml(s) {
    return s.enabled && s.blockedBy === 'android'
      ? '<button class="small action" data-phone-action="closeapp">Close KDE Connect for Android</button>' : '';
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
    if (!s.enabled) return '';
    const phones = s.phones || [];
    if (!phones.length) return '<div class="sub">No paired phones yet.</div>';
    return '<h3>Paired phones</h3>' + phones.map(p => `<div class="item"><div class="grow"><div class="t">${esc(p.name)}</div>`
      + `<div class="s">${p.reachable ? 'Connected' : 'Not connected'}</div></div>`
      + `<button class="small" data-phone-action="ring" data-device="${esc(p.id)}"${p.reachable ? '' : ' disabled'}>Find my phone</button>`
      + `<button class="small" data-phone-action="unpair" data-device="${esc(p.id)}"${p.reachable ? ''
        : ' disabled title="Connect the phone first: KDE Connect on the Frame can hang unpairing a phone that\'s away"'}>Unpair</button></div>`).join('');
  }

  // Both workers read one preference. Keep one writer and one polling generation
  // so an older reply from either card cannot undo an action on the other.
  function mount(deps) {
    const { document, api, online, location, iphone, getContext = () => ({}) } = deps;
    const setTimer = deps.setTimer || setTimeout;
    const clearTimer = deps.clearTimer || clearTimeout;
    const $ = id => document.getElementById(id);
    const selector = $('phonePrivacy'), note = $('phonePrivacyStatus'), confirmApp = $('phoneConfirmApp');
    const cards = iphone ? ['phone', 'iphone'] : ['phone'];
    const open = () => location.hash === '#phone';
    const active = () => cards.find(card => last[card]?.enabled);
    const interrupted = new Map();
    let target, last, errors, busy, timer, sequence = 0;
    let confirmed, revision, draft, saving, pending, reconfirmed;

    function current() {
      const ctx = getContext();
      return target && ctx.device === target.device && ctx.generation === target.generation;
    }

    function controls() {
      for (const card of cards) $(card + 'Toggle').disabled = busy || !last[card] || (!confirmed && !last[card].enabled);
      $('phoneTest').disabled = busy || !last.phone?.enabled;
      $('phoneRequests').inert = $('phonePhones').inert = busy;
      if (iphone) $('iphoneButtons').inert = busy;
      // Only an options write can be superseded immediately. The first
      // activation also accepts edits because it starts with app names only.
      const firstEnable = saving?.action === 'enable' && !active();
      const waiting = busy && saving?.action !== 'options' && !firstEnable;
      // A queued full-text choice must never inherit a revision that didn't
      // exist when it was made. Restrictions can still supersede grants.
      const restricting = saving?.action === 'options' && saving.privacy === 'app' && !saving.acknowledged;
      selector.disabled = waiting || restricting || !confirmed || !online() || (!active() && cards.some(card => !last[card]));
      selector.value = pending || saving?.privacy || draft || confirmed || '';
      if (confirmApp) {
        confirmApp.hidden = !active() || selector.value !== 'app';
        confirmApp.disabled = busy || selector.disabled || confirmed !== 'app';
      }
      if (note) note.textContent = waiting ? 'Wait for this action to finish before changing Show.'
        : pending && !busy ? 'Checking whether notifications turned on…'
        : pending || saving ? 'Saving…' : !confirmed ? 'Checking…'
        : interrupted.has(target.device) ? 'Couldn’t verify app name only. Check the setting before sharing.'
        : reconfirmed && reconfirmed === revision && confirmed === 'app' && active() ? 'App name only confirmed.'
        : draft && !active() ? 'Applies when turned on.' : '';
    }

    function reset() {
      // A switch invalidates the reply. Warn on return until we can read
      // back the restriction, without replaying it on either headset.
      if (pending === 'app' || (saving?.action === 'options' && saving.privacy === 'app')) {
        interrupted.set(target.device, revision);
      }
      ++sequence;
      target = getContext();
      last = {};
      errors = {};
      busy = false;
      confirmed = revision = draft = saving = pending = reconfirmed = null;
      for (const card of cards) {
        $(card + 'Status').textContent = 'Checking…';
        $(card + 'Error').hidden = true;
        $(card + 'Error').textContent = '';
      }
      $('phoneRequests').innerHTML = $('phonePhones').innerHTML = '';
      if (iphone) $('iphoneButtons').innerHTML = '';
      controls();
    }

    function error(card, text) {
      const s = last[card];
      const warnings = [s?.error, text];
      if (s?.privacyUnavailable) warnings.push('Can’t read the shared setting. Only app names can show. Check storage on the Frame.');
      if (s?.legacyPrivacy) warnings.push('Older versions may still show full text. Update all clients and restart the Frame before streaming.');
      const message = warnings.filter(Boolean).join(' ');
      $(card + 'Error').hidden = !message;
      $(card + 'Error').textContent = message;
    }

    function show(card, s) {
      // A later off → on transition resolves a lost enable reply.
      if (s.enabled && last[card]?.enabled === false) errors[card] = '';
      last[card] = s;
      $(card + 'Toggle').textContent = s.enabled ? 'Turn off' : 'Turn on';
      if (s.enabled) draft = null;
      if (card === 'phone') {
        $('phoneStatus').textContent = statusText(s);
        $('phoneRequests').innerHTML = blockedHtml(s) + requestsHtml(s);
        $('phonePhones').innerHTML = phonesHtml(s);
      } else {
        $('iphoneStatus').textContent = iphone.view(s)[0];
        const html = iphone.buttonsHtml(s);
        if ($('iphoneButtons').innerHTML !== html) $('iphoneButtons').innerHTML = html;
      }
      error(card, errors[card]);
    }

    function failed(card, e, action) {
      if (e.stale) return;
      const text = e.offline ? 'Waiting for the Frame' : e.message;
      if (action) errors[card] = text;
      error(card, errors[card] || text);
    }

    async function run(card, body, reconfirm = false) {
      if (!current()) return reset();
      if (!last[card] || !online()) return controls();
      if (busy) {
        if (body.action !== 'options' || reconfirm) return;
        if (body.privacy !== 'app' || saving?.action !== 'options' || saving.privacy !== 'full') {
          pending = body.privacy;
          return controls();
        }
        // Restrict immediately while the original headset is selected.
        // The new revision invalidates a late grant and sequence retires its reply.
      }
      const mine = ++sequence;
      let expected = revision;
      reconfirmed = null;
      busy = true;
      while (true) {
        saving = body.privacy ? body : null;
        pending = null;
        controls();
        try {
          // Enable may finish even after a lost reply and several off polls.
          // It must be safe on its own. Only a confirmed enable can lead to full text.
          const enabling = body.action === 'enable';
          const request = enabling ? { action: 'enable', privacy: 'app', privacyRevision: expected || 'initial' }
            : body.privacy === 'full' ? { ...body, privacyRevision: expected } : body;
          if (request.privacy === 'full' && !expected) {
            throw new Error('Turn notifications off and on again before choosing full text.');
          }
          const result = await api('/api/' + card, request, target.device);
          if (mine !== sequence || !current()) return;
          errors[card] = '';
          confirmed = result.privacyUnavailable ? null : result.privacy;
          revision = result.privacyRevision;
          show(card, result);
          if (request.privacy && confirmed !== request.privacy) throw new Error('Couldn’t save what to show. Try again.');
          if (request.privacy) interrupted.delete(target.device);
          if (reconfirm && !pending) {
            // The write reply itself can have waited behind a newer choice.
            // Keep Saving visible until both fresh reads verify that exact write.
            if (!revision || revision === expected) throw new Error('Couldn’t confirm app name only. Update Frame Control and try again.');
            const written = revision;
            saving = { ...body, acknowledged: true };
            controls();
            const replies = await readCards(() => mine === sequence && current() && open());
            if (mine !== sequence || !current()) return;
            const { reliable } = applyCards(replies);
            if (!open() || !online() || !reliable || !last[card].enabled || confirmed !== 'app' || revision !== written) {
              pending = null;
              failed(card, new Error('Couldn’t confirm app name only. Check the current setting and try again.'), true);
            } else if (!pending) reconfirmed = written;
          }
          reconfirm = false;
          if (request.privacy) expected = revision;
          if (enabling && result.enabled && body.privacy === 'full') pending ??= 'full';
        } catch (e) {
          if (mine !== sequence || !current()) return;
          reconfirm = false;
          // The write may have reached the headset even if the reply was lost.
          if (body.privacy) confirmed = revision = draft = null;
          failed(card, e, true);
          if (pending === 'full') pending = null;  // never rebase an unconfirmed grant
          if (body.action === 'enable' && pending) {
            // Never replay activation or grant broader disclosure after a lost reply.
            pending = 'app';
            saving = null;
            busy = false;
            controls();
            return refresh();
          }
        }
        if (!pending || (pending === 'full' && confirmed === 'full')) break;
        if (!active()) {
          draft = pending;
          break;
        }
        card = active();
        body = { action: 'options', privacy: pending };
      }
      saving = pending = null;
      busy = false;
      controls();
    }

    function readCards(relevant) {
      return Promise.all(cards.map(async card => {
        try {
          const s = await api('/api/' + card, { action: 'status' }, target.device);
          if (relevant() && (s.privacy !== confirmed || s.privacyRevision !== revision || (s.enabled && draft))) {
            // Stop claiming the old value as soon as one reply contradicts it.
            confirmed = reconfirmed = null;
            if (s.enabled || s.privacyRevision !== revision) draft = null;
            controls();
          }
          return { card, s };
        } catch (e) {
          return { card, e };
        }
      }));
    }

    function applyCards(replies) {
      // Another window can write between the two reads. Do not let
      // delivery order decide which choice looks confirmed.
      const choices = new Set();
      const revisions = new Set();
      for (const { card, s, e } of replies) {
        if (e) failed(card, e, false);
        else {
          show(card, s);
          choices.add(s.privacyUnavailable ? null : s.privacy);
          revisions.add(s.privacyRevision);
        }
      }
      const enabled = replies.find(r => r.s?.enabled);
      const complete = !!enabled || replies.every(r => r.s);
      confirmed = complete && choices.size === 1 && revisions.size === 1 ? [...choices][0] : null;
      revision = confirmed ? [...revisions][0] : null;
      const reliable = !!confirmed && replies.every(r => r.s && !r.s.error && !r.s.legacyPrivacy);
      // The old app-only revision can still be superseded by the outstanding grant.
      if (reliable && confirmed === 'app' && revision && revision !== interrupted.get(target.device)) {
        interrupted.delete(target.device);
      }
      if (!reliable || !enabled || revision !== reconfirmed) reconfirmed = null;
      return { enabled, complete, reliable };
    }

    async function tick() {
      timer = null;
      if (!current()) reset();
      if (!open() && !pending) return;
      if (online() && !busy) {
        const mine = ++sequence;
        const relevant = () => mine === sequence && current() && (open() || pending);
        const replies = await readCards(relevant);
        if (relevant()) {
          const { enabled, complete } = applyCards(replies);
          if (pending && complete && online()) {
            const privacy = pending;
            pending = null;
            if (!enabled) draft = privacy;
            // Even an app → app confirmation retires older full-text requests.
            else await run(enabled.card, { action: 'options', privacy });
          }
          controls();
        }
      }
      if ((open() || pending) && !timer) timer = setTimer(tick, POLL_MS);
    }

    function refresh() {
      if (timer) clearTimer(timer);
      return tick();
    }

    reset();
    confirmApp?.addEventListener('click', () => {
      if (active() && !confirmApp.disabled && !confirmApp.hidden) {
        return run(active(), { action: 'options', privacy: 'app' }, true);
      }
    });
    for (const card of cards) {
      $(card + 'Toggle').addEventListener('click', () => run(card, last[card]?.enabled
        ? { action: 'disable' } : { action: 'enable', privacy: selector.value }));
    }
    selector.addEventListener('change', () => {
      if (!current()) return reset();
      if (selector.disabled || !online()) return controls();
      if (active()) return run(active(), { action: 'options', privacy: selector.value });
      if (busy) {
        pending = selector.value;
        controls();
      } else draft = selector.value;
    });
    $('phoneTest').addEventListener('click', () => run('phone', { action: 'test' }));
    for (const id of ['phoneRequests', 'phonePhones']) {
      $(id).addEventListener('click', e => {
        const button = e.target.closest('button[data-phone-action]');
        if (button && !button.disabled) {
          const { phoneAction: action, device, key } = button.dataset;
          return run('phone', { action, ...(device ? { device } : {}), ...(action === 'accept' ? { key } : {}) });
        }
      });
    }
    if (iphone) $('iphoneButtons').addEventListener('click', e => {
      const button = e.target.closest('button[data-iphone-action]');
      if (!button || button.disabled) return;
      const { iphoneAction: action, address, code, prompt, attempt, listId, actionId } = button.dataset;
      if (['removeold', 'pairanyway', 'pair', 'retry', 'poweron'].includes(action)) return;
      if (['start_pairing', 'retry_connection', 'power_on_adapter'].includes(action)) {
        if (!/^[0-9a-f]{32}$/.test(actionId || '')) return;
        return run('iphone', { action, action_id: actionId, ...(address ? { address } : {}) });
      }
      if (action === 'remove_listed' || action === 'pair_unlisted') {
        if (!/^[0-9a-f]{32}$/.test(attempt || '') || !/^[0-9a-f]{32}$/.test(listId || '')) return;
        return run('iphone', { action, attempt, list_id: listId, ...(action === 'remove_listed' ? { address } : {}) });
      }
      if (action === 'cancel' || action === 'cancel_attempt') {
        if (!/^[0-9a-f]{32}$/.test(attempt || '')) return;
        return run('iphone', { action: 'cancel_attempt', attempt });
      }
      return run('iphone', { action, ...(address ? { address } : {}), ...(code ? { code } : {}), ...(prompt ? { prompt } : {}) });
    });
    return { refresh, reset, state: () => last.phone };
  }

  return { mount, statusText, blockedHtml, requestsHtml, phonesHtml, esc, POLL_MS };
});
