/* Remote keyboard, mouse, trackpad, and live-view touch/pointer Control input.
 * Events go to the Frame through gamescope (ui/frame_touch.py) and KDE Connect. */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.FrameInputPad = factory();
})(typeof window === 'object' ? window : globalThis, function () {
  'use strict';

  const EVDEV = {
    Escape: 1, Minus: 12, Equal: 13, Backspace: 14, Tab: 15, BracketLeft: 26, BracketRight: 27, Enter: 28,
    ControlLeft: 29, Semicolon: 39, Quote: 40, Backquote: 41, ShiftLeft: 42, Backslash: 43, Comma: 51, Period: 52,
    Slash: 53, ShiftRight: 54, NumpadMultiply: 55, AltLeft: 56, Space: 57, CapsLock: 58, F11: 87, F12: 88,
    IntlBackslash: 86, NumpadEnter: 96, ControlRight: 97, NumpadDivide: 98, AltRight: 100, Home: 102, ArrowUp: 103,
    PageUp: 104, ArrowLeft: 105, ArrowRight: 106, End: 107, ArrowDown: 108, PageDown: 109, Insert: 110, Delete: 111,
    MetaLeft: 125, MetaRight: 126, ContextMenu: 127, NumpadSubtract: 74, NumpadAdd: 78, NumpadDecimal: 83,
  };
  [..."qwertyuiop"].forEach((c, i) => EVDEV["Key" + c.toUpperCase()] = 16 + i);
  [..."asdfghjkl"].forEach((c, i) => EVDEV["Key" + c.toUpperCase()] = 30 + i);
  [..."zxcvbnm"].forEach((c, i) => EVDEV["Key" + c.toUpperCase()] = 44 + i);
  [..."1234567890"].forEach((c, i) => EVDEV["Digit" + c] = 2 + i);
  for (let i = 1; i <= 10; i++) EVDEV["F" + i] = 58 + i;
  [[7, 71], [8, 72], [9, 73], [4, 75], [5, 76], [6, 77], [1, 79], [2, 80], [3, 81], [0, 82]].forEach(([n, k]) => EVDEV["Numpad" + n] = k);

  const CTRL_BUTTONS = ["left", "middle", "right"];  // MouseEvent.button 0, 1, 2
  const TAP_MOVE = 8, HOLD_MS = 550, TOUCH_SPEED = 1.6, SCROLL_SPEED = 2;

  const PAD_STATES = {
    off: "", starting: "Connecting…", installing: "Setting up (first time only)…",
    pairing: "Pairing with KDE Connect…", waiting: "Waiting for queued text…", ready: "On",
  };
  // KDE Connect's specialKey numbers (plugins/mousepad in its source).
  const PAD_SPECIAL = {
    Backspace: 1, Tab: 2, ArrowLeft: 4, ArrowUp: 5, ArrowRight: 6, ArrowDown: 7, PageUp: 8,
    PageDown: 9, Home: 10, End: 11, Enter: 12, Delete: 13, Escape: 14,
    ...Object.fromEntries(Array.from({ length: 12 }, (_, i) => [`F${i + 1}`, 21 + i])),
  };
  const PAD_MODIFIERS = [["ctrlKey", [29, 97]], ["altKey", [56, 100]], ["shiftKey", [42, 54]], ["metaKey", [125, 126]]];
  const PAD_MODIFIER_CODES = new Set(PAD_MODIFIERS.flatMap(([, codes]) => codes));
  // A physical chord may span requests. The other window may have taken
  // control between them, so the letter needs its original modifiers.
  function physicalKey(event, keys) {
    if (!event.down) return event;
    const required = [...keys].filter(k => PAD_MODIFIER_CODES.has(k) && k !== (event.key ?? event.keyCode));
    return required.length ? { ...event, requires: required } : event;
  }
  const PAD_SHORTCUTS = { copy: [29, 46], paste: [29, 47], undo: [29, 44], switch: [56, 15], terminal: [29, 56, 20], super: [125] };
  const PAD_SPEED = 1.6, PAD_SCROLL_STEP = 18;

  // An unreadable HTTP 200 can resolve to an error object. Only a complete
  // status can authorize input, and a write also needs a delivery decision.
  function validStatus(reply, write = false) {
    return reply && typeof reply === "object" && !Array.isArray(reply) && !("error" in reply) &&
      typeof reply.state === "string" && (reply.state === "error" || Object.hasOwn(PAD_STATES, reply.state)) &&
      (!("queued" in reply) || (Number.isSafeInteger(reply.queued) && reply.queued >= 0)) &&
      (reply.focus == null || (Number.isSafeInteger(reply.focus) && reply.focus >= 0)) &&
      (!("focusRevision" in reply) || (Number.isSafeInteger(reply.focusRevision) && reply.focusRevision > 0)) &&
      (reply.display == null || typeof reply.display === "string") &&
      (!("message" in reply) || typeof reply.message === "string") &&
      (!("stale" in reply) || typeof reply.stale === "boolean") &&
      ((!write && !("sent" in reply)) || typeof reply.sent === "boolean");
  }

  // These local handler errors reject input before it reaches the helper.
  const refused = e => [400, 403, 404, 409, 413].includes(e.status);
  const isMoveEvent = e => ("fx" in e || "dx" in e) && !("button" in e) && !("key" in e);
  const isRelease = e => ("button" in e || "key" in e) && e.down === false;
  const isMove = e => Object.keys(e).every(k => k === "dx" || k === "dy");

  const MOVE_LIMIT = 2000; // per axis, matching INPUT_MOVE_LIMIT on the server
  function relativeMoves(dx, dy) {
    // Split before the helper clamps either axis. Keep fractional pad deltas.
    const steps = Math.ceil(Math.max(Math.abs(dx), Math.abs(dy)) / MOVE_LIMIT);
    if (steps <= 1) return [{ dx, dy }];
    const moves = [];
    let x = 0, y = 0;
    for (let i = 1; i <= steps; i++) {
      // Round cumulative endpoints, not individual steps, so they add up
      // exactly even after /api/input rounds each delta to hundredths.
      const nextX = i === steps ? dx : Math.round(dx * i / steps);
      const nextY = i === steps ? dy : Math.round(dy * i / steps);
      moves.push({ dx: nextX - x, dy: nextY - y });
      x = nextX; y = nextY;
    }
    return moves;
  }

  function ctrlKeepable(events, buttons = new Set(), combine) {
    const out = [];
    for (const e of events) {
      const last = out[out.length - 1];
      // An absolute position replaces an earlier position. Relative moves
      // add up. Never simplify the path between a button down and its up.
      if (!buttons.size && last && isMoveEvent(last) && isMoveEvent(e)) {
        if ("fx" in e && last.window === e.window && last.display === e.display) out.pop();
        else {
          const merged = combine?.(last, e);
          if (merged) { out[out.length - 1] = merged; continue; }
        }
      }
      if ("button" in e) {
        if (e.down === false) buttons.delete(e.button); else buttons.add(e.button);
      }
      out.push(e);
    }
    return out;
  }

  function padKey(e) {
    const mods = {
      ...(e.ctrlKey ? { ctrl: true } : {}),
      ...(e.altKey ? { alt: true } : {}),
      ...(e.metaKey ? { super: true } : {}),
    };
    if (PAD_SPECIAL[e.key]) return { specialKey: PAD_SPECIAL[e.key], ...mods, ...(e.shiftKey ? { shift: true } : {}) };
    if (e.key && e.key.length === 1) {
      if (Object.keys(mods).length) {
        return {
          key: /^Key[A-Z]$/.test(e.code) ? e.code.slice(3).toLowerCase() : e.key,
          ...mods,
          ...(e.shiftKey ? { shift: true } : {}),
        };
      }
      return { key: e.key };
    }
    return null;
  }

  function mount(deps = {}) {
    const doc = deps.document || (typeof document === "object" ? document : null);
    const win = deps.window || (typeof window === "object" ? window : globalThis);
    const nav = deps.navigator || (typeof navigator !== "undefined" ? navigator : { platform: "" });
    const perf = deps.performance || (typeof performance !== "undefined" ? performance : { now: () => Date.now() });
    const $ = deps.$ || (id => (doc ? doc.getElementById(id) : null));
    const toast = deps.toast || (() => {});
    const api = deps.api || (async () => ({}));
    const setTimer = deps.setTimeout || setTimeout;
    const clearTimer = deps.clearTimeout || clearTimeout;
    const raf = deps.requestAnimationFrame || (typeof requestAnimationFrame === "function" ? requestAnimationFrame : (fn => setTimer(fn, 0)));
    const caf = deps.cancelAnimationFrame || (typeof cancelAnimationFrame === "function" ? cancelAnimationFrame : clearTimer);
    const matchMediaFn = deps.matchMedia || (typeof matchMedia === "function" ? matchMedia : (() => ({ matches: false })));
    const clientPreferences = deps.clientPreferences || { ready: Promise.resolve(), get: () => null, set: () => {} };
    const shared = deps.shared || { devGen: 0 };
    const hooks = deps.hooks || {};

    const IS_MAC = deps.IS_MAC !== undefined ? deps.IS_MAC : /^Mac/.test(nav.platform || "");
    const TOUCH = deps.TOUCH !== undefined ? deps.TOUCH : !!matchMediaFn("(hover: none)").matches;

    const getView = () => (hooks.getView ? hooks.getView() : "headset");
    const getLive = () => !!(hooks.getLive ? hooks.getLive() : false);
    const getDesk = () => (hooks.getDesk ? hooks.getDesk() : { panels: [], focus: null, shown: null, pick: "", loaded: false, error: "" });
    const panelKey = p => (hooks.panelKey ? hooks.panelKey(p) : (p ? `${p.display}/${p.window}` : null));
    const deskPanel = () => (hooks.deskPanel ? hooks.deskPanel() : null);
    const noPanelWhy = () => (hooks.noPanelWhy ? hooks.noPanelWhy() : "No app panel is open in the headset.");
    const loadPanels = () => (hooks.loadPanels ? hooks.loadPanels() : undefined);
    const watchPanels = () => (hooks.watchPanels ? hooks.watchPanels() : undefined);
    const setZoom = z => { if (hooks.setZoom) hooks.setZoom(z); };

    // A computer can change headsets before the first connection event arrives.
    // Single-headset pages are never marked and don't need a device header.
    const inputReady = () => !(win.frameStart?.waiting || win.frameStart?.wentOn) ||
      (!!win.connDevice && win.connDevice !== "none");
    // An address edit invalidates status reads, but the input helper can survive.
    // A new page or a headset switch (even A-B-A) starts a separate input stream.
    const newInputId = () => globalThis.crypto?.randomUUID?.() || Math.random().toString(36).slice(2);
    let inputId = newInputId();
    function inputGuard() {
      const device = win.connDevice, id = inputId, generation = shared.devGen;
      // Without a name there is no evidence the route still points to the same headset.
      return () => inputReady() && device === win.connDevice && id === inputId &&
        (generation === shared.devGen || (!!device && device !== "none"));
    }
    function inputRequest(path, events, device = win.connDevice) {
      return api(path, events ? { events, inputId } : undefined, device, undefined, inputGuard());
    }
    const waitingForDevice = "Wait for the headset name or choose a headset in Devices before typing.";
    let padComposition = null, ctrlComposition = null, lockRequest = null;

    // ---- Control on the live view ----
    const ctrl = {
      on: false, queue: [], sending: false, state: "off", message: "", move: null, rel: [0, 0], raf: 0,
      held: new Set(), keys: new Set(), pointers: new Map(), g: null, retry: null, retryAt: 0,
    };
    let ctrlWarned = false, ctrlAttempt = 0;

    function ctrlGuard() {
      const current = inputGuard(), attempt = ctrlAttempt;
      return () => current() && attempt === ctrlAttempt;
    }

    // Local keyup or blur can remove a hold while its release is still queued.
    // An attempted down may have arrived. Only a confirmed up clears it.
    const remoteHolds = new Map();
    function releaseFor(event) {
      return "key" in event ? { key: event.key, down: false } : { button: event.button, down: false };
    }

    // A startup poll can fail while a write is still reaching the helper.
    // Keep that write until either the sender or shutdown accounts for it.
    let ctrlWrite = null, ctrlClosing = false, failedRelease = null;
    const releaseWarning = "Couldn't confirm that the Frame released the keys and buttons. Choose Try again before typing.";
    function sendControl(batch, device) {
      // A fresh recovery check can disagree with the running helper's cached
      // status. Pin the actual write too, so the helper checks focus at use.
      const events = batch.map(e => {
        if (!pinned.has(e)) return e;
        const target = headsetFocus.get(e);
        if (!target?.window || !target.display || isRelease(e)) return e;
        return { ...e, window: target.window, display: target.display };
      });
      const reply = inputRequest("/api/touch", events, device);
      ctrlWrite = { batch, reply };
      return reply;
    }

    function recordHolds(batch, confirmed = true) {
      for (const event of batch) {
        const code = event.key ?? event.button;
        if (code == null) continue;
        if (event.down) remoteHolds.set(code, releaseFor(event));
        else if (confirmed) remoteHolds.delete(code);
      }
    }

    // After a failed cleanup neither control may send other input until an
    // explicit restart has confirmed a separate release-only request.
    async function retryRelease(resume) {
      const failed = failedRelease, current = inputGuard();
      if (failed.retrying || failed.device !== win.connDevice) return;
      failed.retrying = true;
      const releases = ctrl.queue.filter(isRelease);
      const result = await inputRequest("/api/touch", releases, failed.device).catch(() => null);
      if (failed !== failedRelease) return;
      failed.retrying = false;
      if (!current()) return;
      if (result?.sent !== true) return toast(releaseWarning, true);
      failedRelease = null;
      ctrl.queue = ctrl.queue.filter(e => !isRelease(e));
      return resume();
    }

    async function stopControl(warning = "Couldn't confirm input. Check the Frame before turning Control on again.") {
      const device = win.connDevice, write = ctrlWrite;
      const pending = ctrl.queue.filter(e => e.text);
      if ((pending.length || write?.batch.some(e => e.text)) && ctrl.queue.some(e => e.down)) {
        warning = (warning ? warning + " " : "") + "Waiting key presses and clicks were canceled.";
      }
      ctrlReset(true, !warning || pending.length > 0 || write?.batch.some(e => e.text));
      ctrl.queue = pending;
      ctrl.sending = true; // a fast restart cannot type ahead of the releases
      if (warning) toast(warning, true);
      const current = ctrlGuard(), attempt = ctrlAttempt;
      try {
        if (write) {
          const result = await write.reply.catch(e => refused(e) ? { sent: false } : null);
          if (!current()) return;
          if (result?.sent === false) {
            ctrl.queue.unshift(...write.batch.filter(e => e.text));
            if (write.batch.some(e => e.text)) needsFocusCheck = true;
          } else recordHolds(write.batch, result?.sent === true);
          if (result?.stale && !olderReport(result)) stalePanel(write.batch, result.sent);
        }
        if (!remoteHolds.size) return;
        // Bypass the ordinary queue so no text or clicks can follow these releases.
        const releases = [...remoteHolds.values()];
        const result = await sendControl(releases, device).catch(() => null);
        if (!current()) return;
        if (result?.sent === true) remoteHolds.clear();
        else {
          const waiting = ctrl.queue.filter(e => e.text);
          const paused = textPaused, focus = helperFocus;
          ctrlReset();
          textPaused = paused;
          helperFocus = focus;
          ctrl.queue = [...releases, ...waiting];
          failedRelease = { device, retrying: false };
          ctrlShow();
          padShow({ state: "error", message: releaseWarning });
          toast(releaseWarning, true);
        }
      } finally {
        if (attempt === ctrlAttempt) {
          ctrlWrite = null;
          ctrl.sending = ctrlClosing = false;
          if (current()) {
            ctrlShow();
            if (ctrl.on && ctrl.state === "ready") ctrlFlush();
            if (pad.queue.length) padFlush();
          }
        }
      }
    }

    function ctrlMode() {
      return getView() === "flat" ? "abs" : "rel";
    }

    function ctrlTarget() {
      if (ctrlMode() === "rel") return { ok: true };
      const desk = getDesk();
      const p = deskPanel();
      if (!p) return { why: desk.loaded || desk.error ? noPanelWhy() : "Finding the headset's panels…" };
      if (!desk.focus) return { why: "Nobody's using a panel in the headset yet. Taps work once one is in use." };
      if (panelKey(p) !== desk.focus) return { why: "Only the panel in use takes taps. Pick “Panel in use” to control it." };
      if (desk.shown !== desk.focus) {
        return {
          why: getLive() ? "Waiting for the picture of the panel in use…"
            : "The panel in use has changed. Press Capture or Live to see it first.",
        };
      }
      return { ok: true, panel: p };
    }

    // A text event keeps its original destination. Only Desktop events have
    // a window and display. Never aim a retained chunk at the new selection.
    let textPaused = false, textStarting = false, helperFocus = null, startupFocus = null;
    // Remember the original Headset focus locally. Only targeted retries,
    // dependent actions and verified recovery need a panel on the wire.
    const headsetFocus = new WeakMap();
    // Keep the destination even after the final text is acknowledged. These
    // same event objects survive a definite refusal and the ensuing retry.
    const pinned = new WeakSet(), retired = new WeakSet();
    let startDeadline, focusCheck, focusMessage = "", needsFocusCheck = false;
    let lastReport = null, panelsThrough = 0;

    // A panel check supersedes a helper snapshot, not just a batch of text.
    // Keep that distinction across idle periods and Control restarts. Older
    // helpers without revisions can only be compared by window and display.
    function olderReport(status) {
      return status.focusRevision && lastReport?.revision && status.focusRevision < lastReport.revision;
    }

    function acceptReport(status) {
      if (olderReport(status)) return false;
      if (!("focus" in status) && !status.stale) return true;
      const revision = status.focusRevision;
      if (lastReport && status.focus === lastReport.window && status.display === lastReport.display &&
          !!status.stale === lastReport.stale && (!revision || revision === lastReport.revision)) return !lastReport.superseded;
      if (status.state === "ready" || status.stale) {
        panelsThrough = getDesk().request || 0;
        lastReport = { window: status.focus, display: status.display, revision, stale: !!status.stale };
      }
      return true;
    }

    function orderedInput(event) {
      return event.text || pinned.has(event);
    }

    function actionChanged(event, status) {
      if (event.text || (!event.down && !pinned.has(event) && !isMoveEvent(event))) return false;
      const target = headsetFocus.get(event) || event;
      if (!textTargetMatches(event) || status?.stale ||
          (target.window && status && "focus" in status &&
           (status.focus !== target.window || (target.display && status.display && status.display !== target.display)))) {
        retired.add(event);
      }
      return pinned.has(event) && retired.has(event);
    }

    function conflictingPanel(focus) {
      const desk = getDesk();
      return focus?.window && desk.loaded && desk.focus && desk.focusRead?.request > (focus.checkedThrough || 0) &&
        desk.focus !== panelKey(focus);
    }

    // All chunks typed during a start share that attempt's binding. Only the
    // first usable report can fill it in. A restart gets a different object.
    function observeFocus(status, repeatedStart = false) {
      if (!status.stale && status.state !== "ready") return;
      const focus = { window: status.focus, display: status.display };
      // A later confirmation of a verified target keeps its precedence
      // over earlier Desktop reads.
      if (!status.stale && !textStarting && focus.window && focus.window === helperFocus?.window &&
          focus.display === helperFocus.display) return;
      if (status.stale || conflictingPanel(focus) || (repeatedStart && status.focus && getDesk().focusRead)) {
        // Pointer input can continue. The next fresh Headset paste needs
        // its own app check, even after switching views or discarding text.
        if (textStarting && !startupFocus.window) helperFocus = startupFocus;
        else if (!helperFocus?.lookup) helperFocus = { window: null, lookup: true };
        return;
      }
      if (status.focus) {
        helperFocus = focus;
        if (textStarting && !startupFocus.window) Object.assign(startupFocus, helperFocus, { lookup: false });
      } else if (!helperFocus || ("focus" in status && helperFocus.window)) {
        // A cleared focus is inconclusive. Preserve the legacy behavior
        // only for helpers that omit the field entirely.
        helperFocus = { window: null, lookup: "focus" in status };
      }
    }

    function textTargetMatches(event) {
      if (!("window" in event)) {
        const original = headsetFocus.get(event);
        if (getView() !== "headset" || getDesk().shown) return false;
        if (!original || textStarting || original === helperFocus) return true;
        return !!original.window && original.window === helperFocus?.window &&
          (!original.display || original.display === helperFocus.display);
      }
      const desk = getDesk();
      if (getView() !== "flat" || !desk.loaded || desk.error) return false;
      const target = ctrlTarget();
      return target.ok && target.panel.window === event.window && target.panel.display === event.display;
    }

    function stalePanel(batch = [], sent = false) {
      // The status may describe an earlier write. Pause remaining text, but
      // never replay a chunk the helper may already have received.
      if (ctrl.queue.some(e => e.text) || batch.some(e => e.text)) {
        textPaused = true;
        if (ctrlMode() === "abs") getDesk().focus = null;
        if (sent && batch.some(e => e.text)) toast("The panel changed. Check the app before typing again.", true);
      }
      loadPanels();
    }

    function cancelTextActions(reason = "Text paused.") {
      // An up for a press that already went out is still needed. An up for
      // a canceled click or tap must not outlive that click or tap.
      const held = new Set(remoteHolds.keys());
      for (const e of ctrlWrite?.batch || []) if (e.down) held.add(e.key ?? e.button);
      let canceled = false;
      ctrl.queue = ctrl.queue.filter(e => {
        if (e.text) return true;
        const code = e.key ?? e.button;
        if (isRelease(e)) return !!failedRelease || held.delete(code);
        if (e.down) {
          canceled = true;
          if (!held.has(code)) (e.key ? ctrl.keys : ctrl.held).delete(code);
        }
        return false;
      });
      if (ctrl.g?.timer) clearTimer(ctrl.g.timer);
      ctrl.g = null; ctrl.pointers.clear();
      ctrl.move = null; ctrl.rel = [0, 0];
      if (canceled) toast(reason + " Waiting key presses and clicks were canceled.", true);
    }

    function checkText() {
      const writing = ctrlWrite?.batch.find(e => e.text);
      const text = writing || ctrl.queue.find(e => e.text);
      const matches = text && textTargetMatches(text);
      // Changing back, even before a late response, isn't permission to type.
      if (text && !matches) textPaused = true;
      // Remember a change during an outstanding write, even if the view
      // changes back before its sent:false response arrives.
      ctrlWrite?.batch.forEach(e => actionChanged(e));
      if (textPaused) cancelTextActions();
      else if (ctrl.queue.some(e => actionChanged(e))) cancelTextActions("The destination changed.");
      if (!text && !ctrlClosing) textPaused = false;
      if ($("ctrlType")) $("ctrlType").disabled = textPaused;
      if ($("ctrlPending")) $("ctrlPending").hidden = !textPaused;
      if ($("ctrlCheckFocus")) $("ctrlCheckFocus").hidden = true;
      if (!text || getView() !== "headset" || getDesk().shown ||
          (focusCheck && (focusCheck.text !== text || focusCheck.paused !== textPaused))) clearFocusCheck();
      if (!textPaused || !text) return;
      const busy = ctrl.sending || ctrlClosing || !!failedRelease;
      const original = headsetFocus.get(text);
      const unknown = original && !original.window && !textStarting;
      // Older helpers omit focus entirely. Keep their explicit confirmation
      // only while neither side has identified a destination.
      const canConfirm = unknown && !original.native && helperFocus && !helperFocus.native &&
        !helperFocus.lookup && !helperFocus.window && getView() === "headset" && !getDesk().shown;
      const ready = ctrl.on && (ctrl.state === "ready" || ctrl.state === "waiting") &&
        !textStarting && !busy && !focusCheck;
      const missingDisplay = original?.window && !original.display;
      const entry = original?.lookup && !textStarting && !canConfirm;
      const recheck = (entry || (original?.window && original.display)) && getView() === "headset" && !getDesk().shown;
      const canResume = ready && !entry && !missingDisplay && (matches || canConfirm);
      if ($("ctrlCheckFocus")) {
        $("ctrlCheckFocus").hidden = !recheck || !ctrl.on || (matches && !entry);
        $("ctrlCheckFocus").disabled = !ready;
      }
      let message = "Text paused. Check the app before resuming.";
      if (!ctrl.on) message = "Text paused. Turn Control on to resume.";
      else if (focusCheck) message = "Checking the app in use…";
      else if (entry && recheck) message = "Text not sent. Check the app you want to type in, then try again.";
      else if (entry) message = "Return to Headset view to check the app and resume.";
      else if (recheck && focusMessage) message = focusMessage;
      else if (canConfirm) message = "The Frame didn't report an app. Check the original app before resuming.";
      else if (unknown) message = "Couldn't confirm the original app. Discard this text and paste again.";
      else if (missingDisplay) message = "Couldn't confirm the original display. Discard this text and paste again.";
      else if (!matches && "window" in text) message = "Text paused. Focus and capture the original Desktop panel to resume.";
      else if (!matches) message = recheck ? "Text paused. Return to the original app, then check it here."
        : "Return to Headset view and capture the original app.";
      if ($("ctrlPendingMessage")) $("ctrlPendingMessage").textContent = message;
      if ($("ctrlResume")) {
        $("ctrlResume").hidden = !!recheck && ctrl.on && (!matches || !!entry);
        $("ctrlResume").disabled = !canResume;
      }
      if ($("ctrlDiscard")) $("ctrlDiscard").disabled = !!writing || ctrlClosing;
      return canResume;
    }

    function clearFocusCheck() {
      if (focusCheck) clearTimer(focusCheck.timer);
      focusCheck = null;
      focusMessage = "";
    }

    async function readFocus(fresh = false) {
      const result = await api("/api/panels", undefined, win.connDevice).catch(() => null);
      return panelFocus(result, fresh);
    }

    function panelFocus(result, fresh = false) {
      if (!result || typeof result !== "object" || "error" in result || result.stale || !Array.isArray(result.panels)) return null;
      // A native app can have other X panels behind it. It cannot identify
      // a partially delivered paste. Older helpers can only prove named focus.
      if (result.focus_kind === "native") {
        return fresh && result.focus === null && result.focus_display === null &&
          result.panels.every(p => p?.focused === false) ? { window: null, native: true } : null;
      }
      if ("focus_kind" in result && result.focus_kind !== "named") return null;
      const focused = result.panels.filter(p => p?.focused === true);
      if (!Number.isSafeInteger(result.focus) || result.focus <= 0 || typeof result.focus_display !== "string" ||
          !/^:[0-9]{1,2}$/.test(result.focus_display) || focused.length !== 1 ||
          focused[0].window !== result.focus || focused[0].display !== result.focus_display) return null;
      return { window: result.focus, display: result.focus_display };
    }

    function rememberFocus(focus, through = getDesk().request || 0) {
      panelsThrough = through;
      focus.checkedThrough = through;
      helperFocus = focus;
      if (lastReport) lastReport.superseded = true;
    }

    function confirmFocus(focus) {
      rememberFocus(focus);
      // Only the retained chunks checked against this panel get a wire
      // target. Fresh typing must never inherit a previous paste's pin.
      for (const e of ctrl.queue) {
        const target = headsetFocus.get(e);
        if (e.text && target?.window === focus.window && target.display === focus.display) pinned.add(e);
      }
    }

    function pauseForFocus(message) {
      clearFocusCheck();
      textPaused = true;
      needsFocusCheck = false;
      focusMessage = message;
      ctrlShow();
    }

    async function checkAndResume(automatic = false) {
      const text = ctrl.queue.find(e => e.text), target = headsetFocus.get(text);
      // lookup stays true only until the first POST can be made. A retry
      // may establish this entry's target, never a partially sent suffix's.
      const fresh = target?.lookup && (!automatic || target === helperFocus);
      if (!ctrl.on || (!automatic && !textPaused) || (!fresh && (!target?.window || !target.display)) ||
          textStarting || ctrl.sending ||
          (!automatic && !["ready", "waiting"].includes(ctrl.state)) || failedRelease || focusCheck ||
          getView() !== "headset" || getDesk().shown) return;
      const current = ctrlGuard();
      const request = focusCheck = { text, paused: textPaused };
      const report = lastReport, previousFocus = helperFocus;
      request.timer = setTimer(() => {
        if (focusCheck !== request) return;
        pauseForFocus("Couldn't check the app. Try again or discard the text.");
      }, 25000);
      ctrlShow();
      const focus = await readFocus(fresh);
      if (focusCheck !== request || !current()) return;
      clearFocusCheck();
      if (request.paused !== textPaused || !ctrl.on || ctrl.queue.find(e => e.text) !== text ||
          getView() !== "headset" || getDesk().shown) return;
      if (!focus || report !== lastReport) {
        return pauseForFocus("Couldn't confirm the original app. Return to it and try again, or discard the text.");
      }
      if (fresh) {
        // A retry can bind only this wholly unsent entry. Its lookup flag
        // is cleared before dispatch, including for a native foreground.
        if (helperFocus !== previousFocus) return pauseForFocus("The app changed. Check it before typing again.");
        Object.assign(target, focus, { lookup: false });
        if (focus.native) rememberFocus(target);
        else confirmFocus(target);
      } else confirmFocus(focus);
      if (!textTargetMatches(text)) return pauseForFocus("Return to the original app and check again.");
      needsFocusCheck = false;
      textPaused = false;
      ctrlShow();
      ctrlFlush();
    }

    function ctrlShow() {
      // A redraw, a cached picture or a list requested before the last
      // focus observation cannot supersede it. Consume each new list once.
      const desk = getDesk();
      if (ctrl.on && ctrlMode() === "abs" && desk.loaded && !desk.error && desk.focusRead?.request > panelsThrough &&
          ctrlTarget().ok) {
        const focus = panelFocus(desk.focusRead.result);
        if (focus && panelKey(focus) === desk.shown) rememberFocus(focus, desk.focusRead.request);
      }
      checkText();
      const v = $("viewer"), b = $("ctrlBadge");
      $("ctrlBtn")?.classList.toggle("on", ctrl.on);
      v?.classList.toggle("control", ctrl.on);
      v?.classList.toggle("rel", ctrl.on && ctrlMode() === "rel");
      if ($("ctrlKeys")) $("ctrlKeys").hidden = !ctrl.on;
      if (b) b.hidden = !ctrl.on;
      if (!ctrl.on || !b) return;
      const t = ctrlTarget();
      let text = ctrlMode() === "abs" ? `Tap or click to use ${t.panel ? t.panel.name || "the panel" : "the panel"}`
        : "Drag to move the pointer, tap to click, two fingers to scroll";
      let warn = false;
      if (!t.ok) { text = t.why; warn = true; }
      else if (ctrl.state === "error") { text = ctrl.message || "Control isn't working"; warn = true; }
      else if (focusCheck) text = "Checking the app in use…";
      else if (ctrl.state === "starting" || textStarting) text = "Connecting…";
      b.textContent = text;
      b.classList.toggle("warn", warn);
    }

    const startFailure = "Couldn't start Control. Turn Control on to try again.";
    function ctrlToggle(on) {
      // Retire pending actions and timers before any queued release can flush.
      // Wait for an in-flight press, then release only what may have landed.
      if (!on) return ctrl.on ? stopControl("") : undefined;
      if (ctrl.on) return;
      if (!inputReady()) return toast(waitingForDevice, true);
      if (failedRelease) return retryRelease(() => ctrlToggle(true));
      needsFocusCheck = ctrl.queue.some(e => e.text);
      textStarting = true;
      // Until this attempt acquires a destination, its wholly unsent
      // text can be checked explicitly, even if startup never replies.
      startupFocus = { window: null, lookup: true };
      panelsThrough = getDesk().request || 0;
      helperFocus = null;
      ctrl.on = true;
      setZoom(1);
      const current = ctrlGuard();
      startDeadline = setTimer(() => {
        if (current() && textStarting) return stopControl(startFailure);
      }, 20000);
      ctrlPoll(0, current);
      if (getView() === "flat" && !getDesk().loaded) watchPanels();
      if (!TOUCH) $("viewer")?.focus({ preventScroll: true });
      if (win.frameApp && win.frameApp.captureKeys) win.frameApp.captureKeys(doc?.activeElement === $("viewer"));
      ctrlShow();
    }

    async function ctrlPoll(n, current = ctrlGuard()) {
      if (!ctrl.on || !current()) return;
      try {
        const r = await inputRequest(n ? "/api/touch" : "/api/touch?start=1");
        if (!current()) return;
        if (!validStatus(r) || r.state === "off" || r.state === "error") return stopControl(startFailure);
        ctrl.state = r.state; ctrl.message = r.message || "";
        if (r.state === "ready") {
          const text = ctrl.queue.find(e => e.text) || ctrlWrite?.batch.find(e => e.text);
          // A startup reply can contradict a still-visible Desktop picture.
          const mismatch = text?.window && "focus" in r &&
            (r.focus !== text.window || (r.display && r.display !== text.display));
          const previous = lastReport;
          if (acceptReport(r)) {
            // A stale snapshot cannot identify the app for a new paste.
            // Keep the first usable binding and any earlier attempt intact.
            const staleEntry = r.stale && textStarting && !startupFocus.window && ctrlMode() === "rel" &&
              (!text || headsetFocus.get(text) === startupFocus);
            if (text && !staleEntry && (r.stale || mismatch)) stalePanel([text]);
            observeFocus(r, previous === lastReport);
            if (!r.stale && "focus" in r && !r.focus && !startupFocus.window) helperFocus = startupFocus;
          } else if (!helperFocus) {
            // A native app may have no X panel. Only pending Headset text
            // needs a destination check, never ordinary pointer startup.
            const original = headsetFocus.get(text);
            if (original && original !== startupFocus && getView() === "headset") {
              const report = lastReport;
              const focus = await readFocus();
              if (!current()) return;
              if (focus && report === lastReport) {
                confirmFocus(focus);
                needsFocusCheck = false;
              } else {
                textPaused = true;
                focusMessage = "Couldn't confirm the original app. Return to it and try again, or discard the text.";
              }
            } else {
              // Text queued before and after ready shares one guarded
              // entry check. Pointer startup needs no Desktop lookup.
              helperFocus = startupFocus;
            }
          }
          clearTimer(startDeadline);
          textStarting = false;
        }
      } catch {
        if (current()) return stopControl(startFailure);
        return;
      }
      if (!ctrl.on) return;
      ctrlShow();
      if (ctrl.state === "ready") return ctrlFlush();
      if (n >= 30) return stopControl(startFailure);
      setTimer(() => ctrlPoll(n + 1, current), 500);
    }

    function ctrlReset(finishing = false, keepPanels = false) {
      ctrlAttempt++;
      clearTimer(startDeadline);
      clearFocusCheck();
      needsFocusCheck = false;
      textStarting = false;
      ctrlClosing = finishing;
      if (!finishing) { ctrlWrite = failedRelease = helperFocus = null; remoteHolds.clear(); }
      ctrlComposition = null;
      clearTimer(ctrl.retry); caf(ctrl.raf);
      if (ctrl.g?.timer) clearTimer(ctrl.g.timer);
      ctrl.on = false; ctrl.queue = []; ctrl.sending = false; ctrl.state = "off"; ctrl.message = "";
      if ($("ctrlType")) { $("ctrlType").value = ""; $("ctrlType").blur?.(); }
      ctrl.move = null; ctrl.rel = [0, 0]; ctrl.raf = 0; ctrl.retryAt = 0;
      ctrl.held.clear(); ctrl.keys.clear(); ctrl.pointers.clear(); ctrl.g = null;
      if (!keepPanels) {
        const desk = getDesk();
        desk.request++; desk.focusRead = null; desk.why = "";
        desk.panels = []; desk.focus = null; desk.shown = null; desk.pick = ""; desk.loaded = false; desk.error = "";
        if ($("panelPick")) $("panelPick").innerHTML = "";
      }
      win.frameApp?.captureKeys?.(false);
      ctrlShow();
    }

    function ctrlAim(e) {
      if (ctrlMode() !== "abs" || e.down === false) return e;
      const p = ctrlTarget().panel;
      return p ? { ...e, window: p.window, display: p.display } : null;
    }

    function combineMoves(last, e) {
      if (!("dx" in last) || !("dx" in e) || headsetFocus.get(last) !== headsetFocus.get(e) ||
          pinned.has(last) !== pinned.has(e) || retired.has(last) || retired.has(e)) return false;
      const ax = last.dx, ay = last.dy ?? 0, bx = e.dx, by = e.dy ?? 0;
      const dx = ax + bx, dy = ay + by;
      if (ax * by !== ay * bx || ax * bx < 0 || ay * by < 0 || Math.max(Math.abs(dx), Math.abs(dy)) > MOVE_LIMIT) return;
      const merged = { ...last, dx, dy };
      if (headsetFocus.has(last)) headsetFocus.set(merged, headsetFocus.get(last));
      if (pinned.has(last)) pinned.add(merged);
      return merged;
    }

    function ctrlSend(events) {
      if (!ctrl.on || !inputReady()) return;
      for (const event of events) {
        const e = isMoveEvent(event) ? event : ctrlAim(event);
        if (!e) continue;
        if (!isRelease(e)) {
          if (ctrlMode() === "rel") {
            // A list already in flight at startup may have arrived since
            // the report. Only a new entry can acquire a new destination.
            if (e.text && !textStarting && conflictingPanel(helperFocus)) helperFocus = { window: null, lookup: true };
            headsetFocus.set(e, textStarting ? startupFocus : helperFocus || startupFocus);
          }
          if (!e.text && (ctrl.queue.some(orderedInput) || ctrlWrite?.batch.some(orderedInput))) pinned.add(e);
        }
        ctrl.queue.push(e);
      }
      if (textPaused) cancelTextActions();
      // Trim motion independently of text and physical transitions.
      // ctrlKeepable also keeps the position preceding each click.
      if (ctrl.queue.length > 300 && events.some(e => isMoveEvent(e) || e.scroll)) {
        let scrolls = ctrl.queue.filter(e => e.scroll).length;
        const q = ctrl.queue.filter(e => !e.scroll || scrolls-- <= 100);
        const buttons = new Set();
        for (const e of remoteHolds.values()) if (e.button) buttons.add(e.button);
        for (const e of ctrlWrite?.batch || []) if (e.button && e.down) buttons.add(e.button);
        ctrl.queue = ctrlKeepable(q, buttons, combineMoves);
      }
      ctrlFlush();
    }

    async function ctrlFlush() {
      if (!ctrl.on || !inputReady() || failedRelease || ctrl.sending || !ctrl.queue.length) return;
      const wait = (ctrl.retryAt || 0) - Date.now();
      if (wait > 0) {
        clearTimer(ctrl.retry);
        ctrl.retry = setTimer(ctrlFlush, wait);
        return;
      }
      checkText();
      if (!textPaused && !textStarting && !focusCheck && ctrl.queue[0]?.text) {
        const target = headsetFocus.get(ctrl.queue[0]);
        if ((target?.lookup && target === helperFocus) || (needsFocusCheck && target?.window && target.display)) {
          return checkAndResume(true);
        }
        needsFocusCheck = false;
      }
      // Only releases of existing holds may pass a pending app check.
      const blocked = textPaused || !!focusCheck || (textStarting && ctrl.queue.some(e => e.text));
      let queue = ctrl.queue;
      if (blocked) {
        if (!remoteHolds.size) return;
        const held = new Set(remoteHolds.keys());
        queue = ctrl.queue.filter(e => {
          const code = e.key ?? e.button;
          if (e.down) held.delete(code); // its following up belongs to the queued press
          return isRelease(e) && held.delete(code);
        });
      }
      if (!queue.length) return;
      ctrl.sending = true;
      const current = ctrlGuard();
      let n = 0, chars = 0;
      while (n < queue.length && n < 200 && (n === 0 || chars + (queue[n].text?.length || 0) <= 100)) {
        if (n && !!queue[0].text !== !!queue[n].text) break;
        if (queue[n].text && !textTargetMatches(queue[n])) break;
        chars += queue[n].text?.length || 0;
        n++;
      }
      const batch = queue.splice(0, n);
      if (blocked) ctrl.queue = ctrl.queue.filter(e => !batch.includes(e));
      const typing = batch.some(e => e.text || (e.key && e.down));
      let again = 0;
      try {
        const r = await sendControl(batch, win.connDevice);
        if (!current()) return;
        if (!validStatus(r, true)) return stopControl();
        if (r.sent) recordHolds(batch);
        else {
          // Presses can queue before the first waiting reply arrives.
          // Protect their destinations beyond the current 200-event batch.
          for (const e of batch) if (e.down || isMoveEvent(e)) pinned.add(e);
          for (const e of ctrl.queue) if (e.down || isMoveEvent(e)) pinned.add(e);
          if (batch.some(e => e.text)) needsFocusCheck = true;
        }
        if (acceptReport(r)) {
          observeFocus(r);
          for (const e of batch) actionChanged(e, r);
          if (r.stale) stalePanel(batch, r.sent);
        }
        if (r.sent && batch.some(e => isMoveEvent(e) && retired.has(e)) && ctrl.queue.some(e => e.button && e.down)) {
          cancelTextActions("The pointer target changed.");
        }
        ctrl.state = r.state; ctrl.message = r.message || "";
        if (!r.sent && r.state === "error") {
          if (batch.some(isMoveEvent)) return stopControl("Pointer movement failed. Check the pointer before trying again.");
          if (typing) return stopControl(r.message || "Input stopped. Turn Control on to try again.");
          ctrl.queue.unshift(...batch.filter(isRelease));
          again = 2000;
        } else if (!r.sent) {
          // Definite refusal covers the entire batch. Its displacement
          // may be needed by a click in this batch or in the next one.
          ctrl.queue.unshift(...batch);
          again = 300;
        }
      } catch (e) {
        if (!current()) return;
        if (!refused(e) || typing || batch.some(isMoveEvent)) return stopControl();
        ctrl.state = "error"; ctrl.message = e.message;
        ctrl.queue.unshift(...batch.filter(isRelease));
        again = 1000;
      } finally {
        if (!current()) return;
        // Check the completed text's target before forgetting it. It may be
        // the last chunk, with a dependent Enter still waiting behind it.
        if (batch.some(e => e.text)) checkText();
        ctrlWrite = null;
        ctrl.sending = false;
        ctrlShow();
        clearTimer(ctrl.retry);
        ctrl.retryAt = again ? Date.now() + again : 0;
        if (again) { if (ctrl.queue.length) ctrl.retry = setTimer(ctrlFlush, again); }
        else if (ctrl.queue.length) ctrlFlush();
        if (pad.queue.length) padFlush();
      }
    }

    function ctrlSchedule() {
      if (!ctrl.raf) ctrl.raf = raf(ctrlFlushMoves);
    }

    function ctrlFlushMoves() {
      ctrl.raf = 0;
      const out = [];
      if (ctrl.move) { out.push(ctrl.move); ctrl.move = null; }
      if (ctrl.rel[0] || ctrl.rel[1]) {
        out.push(...relativeMoves(Math.round(ctrl.rel[0]), Math.round(ctrl.rel[1])));
        ctrl.rel = [0, 0];
      }
      if (out.length) ctrlSend(out);
    }

    function ctrlMoveTo(fx, fy) {
      const p = ctrlTarget().panel;
      if (!p) return;
      ctrl.move = { fx, fy, window: p.window, display: p.display };
      ctrlSchedule();
    }

    function ctrlMoveBy(dx, dy) {
      ctrl.rel[0] += dx; ctrl.rel[1] += dy; ctrlSchedule();
    }

    function ctrlButton(name, down) {
      ctrlFlushMoves();
      if (down) ctrl.held.add(name); else ctrl.held.delete(name);
      ctrlSend([ctrlAim({ button: name, down })]);
    }

    function ctrlKeyEvent(code, down) {
      ctrlFlushMoves();
      if (down) ctrl.keys.add(code); else ctrl.keys.delete(code);
      ctrlSend([ctrlAim(physicalKey({ key: code, down }, ctrl.keys))]);
    }

    function ctrlClick(name = "left") {
      ctrlButton(name, true); ctrlButton(name, false);
    }

    function ctrlRelease() {
      for (const b of [...ctrl.held]) ctrlButton(b, false);
      for (const k of [...ctrl.keys]) ctrlKeyEvent(k, false);
      if (ctrl.g && ctrl.g.timer) clearTimer(ctrl.g.timer);
      ctrl.pointers.clear(); ctrl.g = null;
    }

    function ctrlFraction(e) {
      const c = $("canvas"), r = c.getBoundingClientRect();
      const scale = Math.min(r.width / c.width, r.height / c.height);
      const w = c.width * scale, h = c.height * scale;
      const x = (e.clientX - r.left - (r.width - w) / 2) / w, y = (e.clientY - r.top - (r.height - h) / 2) / h;
      return x >= 0 && x <= 1 && y >= 0 && y <= 1 ? [x, y] : null;
    }

    function ctrlMouse(e) {
      if (ctrlMode() === "abs") {
        const f = ctrlFraction(e);
        if (f) ctrlMoveTo(...f);
      } else if (e.type === "pointermove" && (e.movementX || e.movementY)) {
        ctrlMoveBy(e.movementX * 1.5, e.movementY * 1.5);
      }
    }

    function ctrlAimedAt() {
      return ctrlMode() === "abs" ? panelKey(ctrlTarget().panel) : "headset";
    }

    function ctrlSameTarget(g) {
      return g.target && g.target === ctrlAimedAt();
    }

    function centroid() {
      const ps = [...ctrl.pointers.values()];
      return { x: ps.reduce((a, p) => a + p.x, 0) / ps.length, y: ps.reduce((a, p) => a + p.y, 0) / ps.length };
    }

    function ctrlTouchDown(e) {
      ctrl.pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (ctrl.pointers.size === 1) {
        const g = ctrl.g = { kind: "maybe", x: e.clientX, y: e.clientY, e, target: ctrlAimedAt() };
        g.timer = setTimer(() => {
          if (ctrl.g !== g || g.kind !== "maybe" || !ctrlSameTarget(g)) return;
          g.kind = "held";
          if (ctrlMode() === "abs") {
            const f = ctrlFraction(g.e);
            if (!f) return;
            ctrlMoveTo(...f);
          }
          ctrlClick("right");
          nav.vibrate?.(10);
        }, HOLD_MS);
      } else if (ctrl.pointers.size === 2) {
        if (ctrl.g?.timer) clearTimer(ctrl.g.timer);
        if (ctrl.held.has("left")) ctrlButton("left", false);
        ctrl.g = { kind: "scroll", ...centroid() };
      }
    }

    function ctrlTouchMove(e) {
      const prev = ctrl.pointers.get(e.pointerId);
      if (!prev || !ctrl.g) return;
      const g = ctrl.g, dx = e.clientX - prev.x, dy = e.clientY - prev.y;
      ctrl.pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (g.kind === "scroll") {
        const c = centroid();
        ctrlSend([{ scroll: [-(c.x - g.x) * SCROLL_SPEED, -(c.y - g.y) * SCROLL_SPEED] }]);
        g.x = c.x; g.y = c.y;
        return;
      }
      if (g.kind === "maybe" && Math.hypot(e.clientX - g.x, e.clientY - g.y) > TAP_MOVE) {
        clearTimer(g.timer);
        if (!ctrlSameTarget(g)) { g.kind = "done"; return; }
        if (ctrlMode() === "abs") {
          const f = ctrlFraction(g.e);
          if (f) { ctrlMoveTo(...f); ctrlButton("left", true); }
          g.kind = "drag";
        } else g.kind = "move";
      }
      if (g.kind === "drag") { const f = ctrlFraction(e); if (f) ctrlMoveTo(...f); }
      else if (g.kind === "move") ctrlMoveBy(dx * TOUCH_SPEED, dy * TOUCH_SPEED);
    }

    function ctrlTouchUp(e) {
      const g = ctrl.g;
      ctrl.pointers.delete(e.pointerId);
      if (!g) return;
      if (g.kind === "scroll") g.kind = "done";
      if (g.kind === "maybe" && !ctrlSameTarget(g)) g.kind = "done";
      if (g.kind === "maybe" && ctrl.pointers.size === 0) {
        clearTimer(g.timer);
        if (ctrlMode() === "abs") { const f = ctrlFraction(g.e); if (!f) { ctrl.g = null; return; } ctrlMoveTo(...f); }
        ctrlClick("left");
      } else if (g.kind === "drag") ctrlButton("left", false);
      if (ctrl.pointers.size === 0) ctrl.g = null;
    }

    function ctrlTouchCancel(e) {
      ctrl.pointers.delete(e.pointerId);
      if (ctrl.g?.timer) clearTimer(ctrl.g.timer);
      if (ctrl.held.has("left")) ctrlButton("left", false);
      if (ctrl.g) ctrl.g.kind = "done";
      if (ctrl.pointers.size === 0) ctrl.g = null;
    }

    function ctrlKey(e, down) {
      if (!ctrl.on || doc?.activeElement !== $("viewer") || (down && !ctrlTarget().ok)) return;
      let code = EVDEV[e.code];
      if (IS_MAC && (e.code === "MetaLeft" || e.code === "MetaRight")) code = 29;
      if (!code) return;
      e.preventDefault();
      e.stopPropagation();
      if (down && e.repeat && PAD_MODIFIER_CODES.has(code)) return;
      // After a restart the browser can still report a modifier whose down
      // belonged to the previous session. Don't send the shortcut without it.
      if (down && !PAD_MODIFIER_CODES.has(code)) {
        for (const [flag, codes] of PAD_MODIFIERS) {
          const held = IS_MAC && flag === "metaKey" ? ctrl.keys.has(29) : codes.some(c => ctrl.keys.has(c));
          if (e[flag] && !held) return;
        }
      }
      if (!down && !ctrl.keys.has(code)) return;
      ctrlKeyEvent(code, down);
    }

    function ctrlTap(code) {
      ctrlKeyEvent(code, true); ctrlKeyEvent(code, false);
    }

    function ctrlText(text) {
      checkText();
      if (textPaused) return;
      const plain = text.replace(/[^\x20-\x7e\n\t]/g, "");
      if (plain !== text && !ctrlWarned) {
        ctrlWarned = true;
        toast("Control types plain letters, numbers and symbols. For accents and emoji, use Keyboard and trackpad below.");
      }
      for (const part of plain.match(/[\s\S]{1,100}/g) || []) ctrlSend([{ text: part }]);
    }

    // ---- Keyboard and trackpad ----
    const pad = { state: "off", queue: [], sending: false, poll: null, captured: false, keys: new Set(), queued: 0, held: false, noLock: false };
    const touches = new Map();
    let gesture = null, padAttempt = 0;

    // Starting and polling can overlap. An error or a new start retires the
    // older replies even before the page hears that the headset changed.
    function padGuard() {
      const current = inputGuard(), attempt = padAttempt;
      return () => current() && attempt === padAttempt;
    }

    async function readPadStatus(start = false) {
      const status = await inputRequest(start ? "/api/input?start=1" : "/api/input")
        .catch(e => ({ state: "error", message: e.message }));
      if (validStatus(status) && !(start && status.state === "off")) return status;
      return { state: "error", message: "Couldn't check the keyboard. Choose Try again." };
    }

    function padShow(status) {
      const waiting = !inputReady();
      if (waiting) status = { state: "off" };
      else if (failedRelease && failedRelease.device === win.connDevice) status = { state: "error", message: releaseWarning };
      // The helper can be ready while the text that blocked our keys is still landing.
      if (pad.state === "waiting" && status.state === "ready" && status.queued) {
        status = { ...status, state: "waiting" };
      }
      pad.state = status.state || "off";
      if (pad.state === "error") padAttempt++;
      if (pad.state === "error" || pad.state === "off") {
        lockRequest = null;
        if (pad.captured) padStopCapture();
      }
      if ($("padType")) $("padType").disabled = waiting || pad.state === "error";
      pad.queued = status.queued || 0;
      const ready = pad.state === "ready";
      const busy = !ready && pad.state !== "off" && pad.state !== "error";
      if ($("padState")) $("padState").textContent = waiting ? waitingForDevice
        : pad.state === "error" ? "" : PAD_STATES[pad.state] || "";
      if ($("padOn")) {
        $("padOn").disabled = waiting;
        $("padOn").hidden = ready || busy;
        $("padOn").textContent = pad.state === "error" ? "Try again" : "Turn on";
      }
      $("padArea")?.classList.toggle("off", !ready);
      if ($("padBody")) $("padBody").hidden = pad.state === "off";
      if ($("padIntro")) $("padIntro").hidden = pad.state !== "off";
      if ($("padSendShortcut")) $("padSendShortcut").disabled = !ready || !!pad.queued;
      if ($("padHint")) {
        $("padHint").textContent = pad.state === "error" ? status.message || "Couldn't reach the Frame."
          : !ready ? (busy ? PAD_STATES[pad.state] : "Turn on to use this as a trackpad for the Frame.")
          : TOUCH ? "Drag to move the pointer · tap to click · two fingers to scroll · two-finger tap to right-click"
          : pad.captured ? "Your mouse and keyboard now control the Frame. Press Esc to stop."
          : "Click here to use your mouse and keyboard on the Frame (Esc to stop), or drag like a trackpad.";
      }
      clearTimer(pad.poll);
      if (ready && pad.queue.length) padFlush();
      if (busy || (status.queued && pad.state !== "error")) {
        const current = padGuard();
        pad.poll = setTimer(async () => {
          if (!current()) return;
          const nextStatus = await readPadStatus();
          if (current()) padShow(nextStatus);
        }, 1000);
      }
    }

    async function padStart(retry = false) {
      if (!inputReady()) return padShow({ state: "off" });
      // Opening the typing tool or tapping the trackpad isn't consent to send waiting text.
      if (pad.state === "error" && !retry) return $("padOn")?.focus?.();
      if (failedRelease) return retryRelease(() => padStart(true));
      padAttempt++;
      const current = padGuard();
      padShow({ state: "starting" });
      const status = await readPadStatus(true);
      if (!current()) return;
      if (status.state !== "error") clientPreferences.set("padUsed", "1");
      padShow(status);
    }

    const capturedMoves = new WeakSet();
    const padClick = e => e.singlehold || e.singleclick || e.doubleclick || e.rightclick || e.middleclick;
    function padSend(event) {
      if (!inputReady()) return;
      const releasing = event.singlerelease || (event.keyCode && event.down === false);
      const capturedPointer = pad.captured && (isMove(event) || padClick(event));
      const room = capturedPointer || pad.queue.length < 200 || releasing ||
        "keyCode" in event || "key" in event || "specialKey" in event;
      const reconnecting = ["starting", "pairing", "installing", "waiting"].includes(pad.state) && room;
      const release = releasing && pad.state !== "off";
      if (pad.state !== "ready" && !(reconnecting && (capturedPointer || !isMove(event))) && !release) return;
      if (isMove(event)) {
        for (const move of relativeMoves(event.dx || 0, event.dy || 0)) {
          const last = pad.queue[pad.queue.length - 1];
          const merged = !pad.held && last && isMove(last) && combineMoves(last, move);
          if (pad.captured) capturedMoves.add(merged || move);
          if (merged) pad.queue[pad.queue.length - 1] = merged;
          else pad.queue.push(move);
        }
      } else pad.queue.push(event);
      padFlush();
    }

    function padKeep(events) {
      // A definite refusal covers the entire batch, including movement.
      // A click or drag may be in a later POST. Never strip its displacement.
      const queue = [...events, ...pad.queue];
      pad.queue = queue.some(padClick) ? queue : queue.filter(e => !isMove(e) || capturedMoves.has(e));
    }

    function padReset() {
      inputId = newInputId();
      lastReport = null;
      panelsThrough = 0;
      padAttempt++;
      padComposition = null; lockRequest = null;
      clearTimer(pad.poll); pad.poll = null;
      pad.queue = []; pad.sending = false; pad.held = false; pad.captured = false;
      pad.keys.clear();
      touches.clear(); gesture = null;
      const padType = $("padType");
      if (padType) { padType.value = ""; padType.blur?.(); }
      win.frameApp?.captureKeys?.(false);
      if (doc && doc.pointerLockElement === $("padArea")) doc.exitPointerLock?.();
      $("padArea")?.classList.remove("captured");
      padShow({ state: "off" });
    }

    function failedPadWrite(events, sent, message) {
      // The write may have arrived even if the connection closed before headers.
      // Only a definite refusal permits replay of text or presses.
      if (sent === false) padKeep(events);
      else if (sent !== true) {
        // A captured modifier can span POSTs. Retire dependent presses until
        // its matching up, keeping releases and independently queued text.
        const modifiers = new Set();
        for (const e of events) if (PAD_MODIFIER_CODES.has(e.keyCode)) {
          if (e.down) modifiers.add(e.keyCode); else modifiers.delete(e.keyCode);
        }
        if (modifiers.size) pad.queue = pad.queue.filter(e => {
          if (e.keyCode && !e.down) modifiers.delete(e.keyCode);
          return !(modifiers.size && e.keyCode && e.down);
        });
        if (events.some(e => isMove(e) || padClick(e))) {
          // The pointer may already have moved. A second movement or a
          // queued click could land elsewhere after an explicit retry.
          if (pad.queue.some(padClick)) toast("Pointer position uncertain. Waiting clicks were canceled.", true);
          pad.queue = pad.queue.filter(e => !isMove(e) && !padClick(e));
        }
        padKeep(events.filter(e => e.singlerelease || (e.keyCode && e.down === false)));
      }
      padShow({ state: "error", message: message || "Couldn't confirm delivery. Check the Frame before choosing Try again." });
      if (sent !== true && sent !== false && (pad.keys.size || pad.held)) padStopCapture();
    }

    async function padFlush() {
      // Both controls use the same gamescope helper and share its held modifiers.
      if (ctrlWrite?.batch.some(e => e.down) || remoteHolds.size) return;
      if (!inputReady() || failedRelease || ctrlClosing || pad.sending || !pad.queue.length || pad.state !== "ready") return;
      pad.sending = true;
      const current = inputGuard();
      const events = pad.queue.splice(0, 200);
      try {
        const status = await inputRequest("/api/input", events);
        if (!current()) return;
        if (!validStatus(status, true)) return failedPadWrite(events, status?.sent);
        if (!status.sent) padKeep(events);
        if (pad.state !== "error" && (status.state !== "ready" || status.queued)) padShow(status);
      } catch (e) {
        if (!current()) return;
        if (refused(e)) failedPadWrite(events, false, e.message);
        else failedPadWrite(events);
      } finally {
        if (current()) {
          pad.sending = false;
          if (pad.queue.length) padFlush();
        }
      }
    }

    function padKeyState(code, down) {
      if (pad.keys.has(code) === down) return;
      padSend(physicalKey({ keyCode: code, down }, pad.keys));
      if (down) pad.keys.add(code); else pad.keys.delete(code);
    }

    function padReleaseKeys() {
      const held = [...pad.keys].reverse();
      for (const code of held.filter(c => !PAD_MODIFIER_CODES.has(c))) padKeyState(code, false);
      for (const code of held.filter(c => PAD_MODIFIER_CODES.has(c))) padKeyState(code, false);
    }

    function padStopCapture() {
      lockRequest = null;
      padReleaseKeys();
      if (pad.held) { padSend({ singlerelease: true }); pad.held = false; }
      pad.captured = false;
      win.frameApp?.captureKeys?.(false);
      if (doc && doc.pointerLockElement === $("padArea")) doc.exitPointerLock?.();
      $("padArea")?.classList.remove("captured");
    }

    function padPhysicalKey(e, down) {
      const code = EVDEV[e.code];
      if (!code || (!down && !pad.keys.has(code))) return;
      if (down && (!pad.captured || e.isComposing)) return;
      // Capture still owns these keys while another window's text settles.
      // padFlush waits for ready. Escape must work throughout the wait.
      e.preventDefault(); e.stopImmediatePropagation();
      if (code === 1 && down) { padStopCapture(); return; }
      if (down) {
        for (const [flag, codes] of PAD_MODIFIERS) {
          if (codes.includes(code)) continue;
          if (e[flag] && !codes.some(c => pad.keys.has(c))) padKeyState(codes[0], true);
          else if (!e[flag]) for (const c of codes) if (pad.keys.has(c)) padKeyState(c, false);
        }
      }
      padKeyState(code, down);
      if (!down && (code === 125 || code === 126) && !e.metaKey) {
        for (const held of [...pad.keys]) if (!PAD_MODIFIER_CODES.has(held)) padKeyState(held, false);
      }
    }

    function padKeyboardBusy() {
      if (!pad.queued && !pad.sending && !pad.queue.length) return false;
      if ($("padHint")) $("padHint").textContent = "Wait for queued input to finish before capturing keys or sending a shortcut.";
      return true;
    }

    function padShortcut(name) {
      const codes = PAD_SHORTCUTS[name] || (/^F([1-9]|1[0-2])$/.test(name) ? [EVDEV[name]] : null);
      if (!inputReady() || !codes || pad.state !== "ready" || padKeyboardBusy()) return;
      // The queue is empty. Submit the whole chord before starting its POST so
      // losing a modifier request cannot leave a bare letter waiting for retry.
      for (const keyCode of codes) pad.queue.push({ keyCode, down: true });
      for (const keyCode of [...codes].reverse()) pad.queue.push({ keyCode, down: false });
      padFlush();
    }

    function padLift(e) {
      if (!touches.delete(e.pointerId) || touches.size || !gesture) return;
      const quick = perf.now() - gesture.start < 250 && gesture.moved < 10;
      if (quick) padSend(gesture.fingers >= 2 ? { rightclick: true } : { singleclick: true });
      gesture = null;
    }

    function padText(text) {
      text.replace(/\r\n?/g, "\n").split("\n").forEach((line, i) => {
        if (i) padSend({ specialKey: 12 });
        const chars = Array.from(line);
        for (let at = 0; at < chars.length; at += 500) padSend({ key: chars.slice(at, at + 500).join("") });
      });
    }

    function padCaret() {
      const padType = $("padType");
      const current = inputGuard();
      if (padType) raf(() => { if (current()) padType.setSelectionRange?.(1, 1); });
    }

    async function initFromPreferences() {
      if (win.frameStart?.waiting) await win.frameStart.ready;
      if (!inputReady()) return padShow({ state: "off" });
      const current = padGuard();
      await clientPreferences.ready;
      if (!current()) return;
      const status = await readPadStatus();
      if (!current()) return;
      if (status.state === "off" && clientPreferences.get("padUsed") === "1") padStart();
      else padShow(status);
    }

    function bindEvents() {
      if ($("ctrlBtn")) $("ctrlBtn").onclick = () => ctrlToggle(!ctrl.on);
      if ($("ctrlCheckFocus")) $("ctrlCheckFocus").onclick = () => checkAndResume();
      if ($("ctrlResume")) $("ctrlResume").onclick = () => {
        if (!checkText()) return;
        const target = headsetFocus.get(ctrl.queue.find(e => e.text));
        if (target?.window && target.display) return checkAndResume();
        // Explicit confirmation can resume an unnamed paste only while the
        // helper also reports no app. Never adopt a different named focus.
        if (helperFocus && !helperFocus.window) {
          for (const e of ctrl.queue) {
            const original = headsetFocus.get(e);
            if (original && !original.window) headsetFocus.set(e, helperFocus);
          }
        }
        textPaused = false;
        ctrlShow();
        ctrlFlush();
      };
      if ($("ctrlDiscard")) $("ctrlDiscard").onclick = () => {
        if (!textPaused || ctrlClosing || ctrlWrite?.batch.some(e => e.text)) return;
        ctrl.queue = ctrl.queue.filter(e => !e.text);
        if (!textStarting && ctrl.on && (!helperFocus || helperFocus.lookup)) {
          helperFocus = { window: null, lookup: true };
        }
        needsFocusCheck = false;
        ctrlShow();
        ctrlFlush();
      };
      if ($("viewer")) {
        $("viewer").tabIndex = 0;
        $("viewer").addEventListener("focus", () => { if (ctrl.on && win.frameApp?.captureKeys) win.frameApp.captureKeys(true); });
        $("viewer").addEventListener("blur", () => { ctrlRelease(); if (win.frameApp?.captureKeys) win.frameApp.captureKeys(false); });
        $("viewer").addEventListener("wheel", e => {
          if (!ctrl.on || !ctrlTarget().ok) return;
          e.preventDefault();
          const unit = e.deltaMode === 1 ? 40 : e.deltaMode === 2 ? 800 : 1;
          ctrlSend([{ scroll: [e.deltaX * unit, e.deltaY * unit] }]);
        }, { passive: false });
        $("viewer").addEventListener("keydown", e => ctrlKey(e, true));
        $("viewer").addEventListener("keyup", e => ctrlKey(e, false));
      }
      const canvasEl = $("canvas");
      if (canvasEl?.addEventListener) {
        canvasEl.addEventListener("pointerdown", e => {
          if (!ctrl.on) return;
          e.preventDefault();
          $("viewer")?.focus({ preventScroll: true });
          try { canvasEl.setPointerCapture(e.pointerId); } catch {}
          if (!ctrlTarget().ok) return ctrlShow();
          if (e.pointerType === "touch") return ctrlTouchDown(e);
          if (ctrlMode() === "abs" && !ctrlFraction(e)) return;
          ctrlMouse(e);
          ctrlButton(CTRL_BUTTONS[e.button] || "left", true);
        });
        canvasEl.addEventListener("pointermove", e => {
          if (!ctrl.on || !ctrlTarget().ok) return;
          if (e.pointerType === "touch") return ctrlTouchMove(e);
          ctrlMouse(e);
        });
        for (const type of ["pointerup", "pointercancel"]) {
          canvasEl.addEventListener(type, e => {
            if (!ctrl.on) return;
            if (e.pointerType === "touch") return type === "pointercancel" ? ctrlTouchCancel(e) : ctrlTouchUp(e);
            if (type === "pointercancel") return [...ctrl.held].forEach(b => ctrlButton(b, false));
            const name = CTRL_BUTTONS[e.button] || "left";
            if (ctrl.held.has(name)) ctrlButton(name, false);
          });
        }
        canvasEl.addEventListener("contextmenu", e => { if (ctrl.on) e.preventDefault(); });
      }
      if ($("ctrlType")?.addEventListener) {
        $("ctrlType").addEventListener("compositionstart", () => {
          const current = inputGuard(), target = ctrlAim({});
          ctrlComposition = () => current() && target && textTargetMatches(target);
        });
        $("ctrlType").addEventListener("beforeinput", e => {
          if (!ctrl.on || !inputReady() || textPaused) return e.preventDefault();
          if (e.isComposing) return;
          e.preventDefault();
          if (!ctrlTarget().ok) return ctrlShow();
          if (e.inputType === "insertLineBreak" || e.inputType === "insertParagraph") return ctrlTap(28);
          if (e.inputType === "deleteContentBackward") return ctrlTap(14);
          if (e.inputType === "deleteContentForward") return ctrlTap(111);
          const text = e.data ?? e.dataTransfer?.getData("text/plain") ?? "";
          if (text) ctrlText(text);
        });
        $("ctrlType").addEventListener("compositionend", e => {
          if (ctrl.on && ctrlComposition?.() && e.data) ctrlText(e.data);
          ctrlComposition = null;
          $("ctrlType").value = "";
        });
      }
      if ($("ctrlKeys")?.addEventListener) {
        $("ctrlKeys").addEventListener("click", e => {
          const k = e.target.closest("[data-ctrl-key]"), c = e.target.closest("[data-ctrl-click]");
          if (!ctrlTarget().ok) return ctrlShow();
          if (k) ctrlTap(+k.dataset.ctrlKey);
          if (c) ctrlClick(c.dataset.ctrlClick);
        });
      }

      // Pad bindings
      if ($("padOn")) $("padOn").onclick = () => padStart(true);
      if ($("padSendShortcut")) $("padSendShortcut").onclick = () => padShortcut($("padShortcut").value);
      const padArea = $("padArea");
      if (padArea?.addEventListener) {
        padArea.addEventListener("pointerdown", e => {
          if (pad.state === "off" || pad.state === "error") { padStart(); return; }
          if (pad.state !== "ready") return;
          if (e.pointerType === "mouse") {
            if (pad.captured) return;
            if (e.button === 0 && !pad.noLock && padArea.requestPointerLock) {
              if (inputReady() && !padKeyboardBusy()) {
                lockRequest = inputGuard();
                padArea.requestPointerLock();
              }
              return;
            }
            if (e.button === 1 || e.button === 2) { padSend(e.button === 2 ? { rightclick: true } : { middleclick: true }); return; }
            if (e.button !== 0) return;
          }
          try { padArea.setPointerCapture(e.pointerId); } catch {}
          touches.set(e.pointerId, { x: e.clientX, y: e.clientY });
          if (touches.size === 1) gesture = { start: perf.now(), moved: 0, fingers: 1, scroll: 0 };
          else if (gesture) gesture.fingers = Math.max(gesture.fingers, touches.size);
          e.preventDefault();
        });
        padArea.addEventListener("pointermove", e => {
          if (pad.captured) { padSend({ dx: e.movementX, dy: e.movementY }); return; }
          const t = touches.get(e.pointerId);
          if (!t || !gesture) return;
          const dx = e.clientX - t.x, dy = e.clientY - t.y;
          t.x = e.clientX; t.y = e.clientY;
          gesture.moved += Math.abs(dx) + Math.abs(dy);
          if (touches.size >= 2) {
            if (e.pointerId !== touches.keys().next().value) return;
            gesture.scroll += dy;
            while (Math.abs(gesture.scroll) >= PAD_SCROLL_STEP) {
              const up = gesture.scroll > 0;
              padSend({ scroll: true, dy: up ? 1 : -1 });
              gesture.scroll -= up ? PAD_SCROLL_STEP : -PAD_SCROLL_STEP;
            }
          } else if (gesture.fingers === 1) {
            padSend({ dx: dx * PAD_SPEED, dy: dy * PAD_SPEED });
          }
        });
        padArea.addEventListener("pointerup", padLift);
        padArea.addEventListener("pointercancel", e => { touches.delete(e.pointerId); if (!touches.size) gesture = null; });
        padArea.addEventListener("mousedown", e => {
          if (!pad.captured) return;
          if (e.button === 0) { padSend({ singlehold: true }); pad.held = true; }
          else if (e.button === 1) padSend({ middleclick: true });
          else if (e.button === 2) padSend({ rightclick: true });
        });
        padArea.addEventListener("mouseup", e => { if (pad.held && e.button === 0) { padSend({ singlerelease: true }); pad.held = false; } });
        padArea.addEventListener("contextmenu", e => e.preventDefault());
        padArea.addEventListener("wheel", e => {
          if (pad.state !== "ready") return;
          e.preventDefault();
          if (e.deltaY) padSend({ scroll: true, dy: e.deltaY > 0 ? -1 : 1 });
        }, { passive: false });
      }
      const padType = $("padType");
      if (padType?.addEventListener) {
        padType.addEventListener("compositionstart", () => { padComposition = inputGuard(); });
        padType.addEventListener("beforeinput", e => {
          if (padType.disabled || !inputReady()) return e.preventDefault();
          if (e.inputType === "insertCompositionText") return;
          e.preventDefault();
          if (pad.state === "off") padStart();
          const text = e.data ?? e.dataTransfer?.getData("text/plain") ?? "";
          if (/^insert(Text|ReplacementText|FromPaste|FromDrop)$/.test(e.inputType) && text) padText(text);
          else if (e.inputType === "deleteContentBackward") padSend({ specialKey: 1 });
          else if (e.inputType === "deleteWordBackward") padSend({ specialKey: 1, ctrl: true });
          else if (e.inputType === "deleteContentForward") padSend({ specialKey: 13 });
          else if (e.inputType === "deleteWordForward") padSend({ specialKey: 13, ctrl: true });
          else if (e.inputType === "insertLineBreak" || e.inputType === "insertParagraph") padSend({ specialKey: 12 });
        });
        padType.addEventListener("compositionend", e => {
          const current = padComposition;
          padComposition = null;
          if (!current?.()) { padType.value = ""; return; }
          if (e.data) padText(e.data);
          padType.value = " "; padCaret();
        });
        padType.addEventListener("keydown", e => {
          if (padType.disabled || e.isComposing) return;
          if (e.getModifierState?.("AltGraph")) return;
          if (e.ctrlKey || e.altKey || e.metaKey) {
            const event = padKey(e);
            if (event) {
              e.preventDefault(); e.stopPropagation();
              if (pad.state === "off") padStart();
              padSend(event);
            }
            return;
          }
          const special = PAD_SPECIAL[e.key];
          if (!special || e.key === "Backspace" || e.key === "Delete" || e.isComposing) return;
          e.preventDefault();
          padSend(padKey(e));
        });
        padType.addEventListener("focus", () => { padType.value = " "; padCaret(); if (pad.state === "off") padStart(); });
        padType.addEventListener("blur", () => { padType.value = ""; });
        padType.addEventListener("input", e => {
          if (e.isComposing) return;
          if (padType.value !== " ") padType.value = " ";
          padCaret();
        });
        padType.addEventListener("click", padCaret);
      }
      const padKeysEl = doc?.querySelector?.("#pad .pad-keys");
      if (padKeysEl?.addEventListener) {
        padKeysEl.addEventListener("click", e => {
          const b = e.target.closest("button");
          if (!b) return;
          if (b.dataset.padClick) padSend({ [b.dataset.padClick]: true });
          else if (b.dataset.padKey) padSend({ specialKey: +b.dataset.padKey });
        });
      }
      if (doc?.addEventListener) {
        doc.addEventListener("visibilitychange", () => { if (doc.hidden) { ctrlRelease(); padStopCapture(); } });
        doc.addEventListener("pointerlockerror", () => {
          if (lockRequest?.()) pad.noLock = true;
          lockRequest = null;
        });
        doc.addEventListener("pointerlockchange", () => {
          const acquired = doc.pointerLockElement === $("padArea");
          if (acquired && !lockRequest?.()) { doc.exitPointerLock?.(); return; }
          pad.captured = acquired;
          win.frameApp?.captureKeys?.(pad.captured);
          if (!pad.captured) padStopCapture();
          $("padArea")?.classList.toggle("captured", pad.captured);
          // Unlocking on error must not replace the explanation or restart polling.
          if (pad.state !== "error") padShow({ state: pad.state, queued: pad.queued });
        });
      }
      if (win?.addEventListener) {
        win.addEventListener("keydown", e => padPhysicalKey(e, true), true);
        win.addEventListener("keyup", e => padPhysicalKey(e, false), true);
        win.addEventListener("blur", () => { ctrlRelease(); padStopCapture(); });
        win.addEventListener("pagehide", () => { ctrlRelease(); padStopCapture(); });
      }
    }

    function destroy() {
      ctrlAttempt++;
      clearTimer(startDeadline);
      clearFocusCheck();
      clearTimer(ctrl.retry); ctrl.retry = null;
      caf(ctrl.raf); ctrl.raf = 0;
      if (ctrl.g?.timer) clearTimer(ctrl.g.timer);
      clearTimer(pad.poll); pad.poll = null;
    }

    if (deps.bind !== false) bindEvents();

    return {
      EVDEV, CTRL_BUTTONS, TAP_MOVE, HOLD_MS, TOUCH_SPEED, SCROLL_SPEED,
      PAD_STATES, PAD_SPECIAL, PAD_MODIFIERS, PAD_MODIFIER_CODES, PAD_SHORTCUTS, PAD_SPEED, PAD_SCROLL_STEP,
      IS_MAC, TOUCH,
      ctrl, pad, touches,
      ctrlMode, ctrlTarget, ctrlShow, ctrlToggle, ctrlPoll, ctrlReset,
      isMoveEvent, isRelease, ctrlKeepable, ctrlSend, ctrlFlush,
      ctrlMoveTo, ctrlMoveBy, ctrlSchedule, ctrlFlushMoves, ctrlAim,
      ctrlButton, ctrlKeyEvent, ctrlClick, ctrlRelease, ctrlFraction, ctrlMouse,
      ctrlTouchDown, ctrlAimedAt, ctrlSameTarget, centroid, ctrlTouchMove, ctrlTouchUp, ctrlTouchCancel,
      ctrlKey, ctrlTap, ctrlText,
      padShow, padStart, isMove, padSend, padKeep, padReset, padFlush,
      padKey, padKeyState, padReleaseKeys, padStopCapture, padPhysicalKey, padKeyboardBusy, padShortcut,
      padLift, padText, padCaret, initFromPreferences,
      destroy,
    };
  }

  return {
    EVDEV,
    CTRL_BUTTONS,
    TAP_MOVE,
    HOLD_MS,
    TOUCH_SPEED,
    SCROLL_SPEED,
    PAD_STATES,
    PAD_SPECIAL,
    PAD_MODIFIERS,
    PAD_MODIFIER_CODES,
    PAD_SHORTCUTS,
    PAD_SPEED,
    PAD_SCROLL_STEP,
    isMoveEvent,
    isRelease,
    isMove,
    ctrlKeepable,
    padKey,
    mount,
    create: mount,
  };
});
