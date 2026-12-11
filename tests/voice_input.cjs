// Voice input (ui/voice-input.js): one-time model download, microphone permission,
// listen/stop, and the words added where the cursor is. The real speech-to-text runs in
// ui/voice-worker.js; here it's a stand-in. Run: node --test tests/voice_input.cjs
const { test } = require("node:test");
const assert = require("node:assert/strict");

const Voice = require("../ui/voice-input.js");

function el(extra = {}) {
  return { textContent: "", disabled: false, attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, ...extra };
}

function setup({ model = ["ready"], mic = true, audio = new Float32Array(16000 * 3), words = "Hello there",
                 startError = null, transcribeError = null, value = "", cursor = null } = {}) {
  const button = el(), status = el();
  const field = { value, selectionStart: cursor ?? value.length, selectionEnd: cursor ?? value.length, focused: false, focus() { this.focused = true; } };
  const calls = [], statuses = [];
  const states = [...model];
  let recorder = null, timer = null;
  const v = Voice.mount({
    button, field, status,
    api: async (url, body) => {
      calls.push([url, body]);
      const s = states.length > 1 ? states.shift() : states[0];
      return typeof s === "string" ? { status: s, bytes: 43613734, done: 21000000, error: s === "error" ? "Couldn't download the speech model: offline" : undefined } : s;
    },
    micAccess: async () => mic,
    startRecording: async () => {
      if (startError) throw startError;
      recorder = { stopped: false, async stop() { this.stopped = true; return audio; } };
      return recorder;
    },
    transcribe: async a => { if (transcribeError) throw transcribeError; assert.equal(a, audio); return words; },
    sleep: async () => { statuses.push(status.textContent); },
    setTimer: (fn, ms) => { timer = { fn, ms }; return 1; },
    clearTimer: () => { timer = null; },
  });
  return { v, button, status, field, calls, statuses, recorder: () => recorder, timer: () => timer };
}

test("first press downloads the model once, showing progress, then listens", async () => {
  const t = setup({ model: ["missing", "downloading", "downloading", "ready"] });
  assert.equal(t.button.textContent, "Speak");
  await t.v.start();
  assert.deepEqual(t.calls.map(c => c[1] && c[1].action), [undefined, "download", undefined, undefined]);
  assert.match(t.statuses[0], /downloading the speech model, 21 MB of 44 MB \(once only\)/);
  assert.equal(t.v.state.phase, "recording");
  assert.equal(t.button.textContent, "Stop");
  assert.equal(t.button.attrs["aria-pressed"], "true");
  assert.equal(t.timer().ms, Voice.MAX_SECONDS * 1000, "it stops by itself after a while");
});

test("Stop turns the speech into text and adds it where the cursor is", async () => {
  const t = setup({ value: "I'd like.", cursor: 8, words: "  more panels  " });
  await t.v.start();
  assert.equal(t.button.disabled, false);
  t.button.onclick();  // Stop
  assert.equal(t.button.textContent, "Working…");
  assert.equal(t.button.disabled, true);
  await new Promise(r => setImmediate(r));
  assert.equal(t.recorder().stopped, true);
  assert.equal(t.field.value, "I'd like more panels.");
  assert.equal(t.field.selectionStart, "I'd like more panels".length);
  assert.equal(t.status.textContent, "Added. Check it, then send.");
  assert.equal(t.button.textContent, "Speak");
  assert.equal(t.button.attrs["aria-pressed"], "false");
  assert.equal(t.field.focused, true);
});

test("no permission, no microphone, failed download: it says why and stays usable", async () => {
  const denied = setup({ mic: false });
  await denied.v.start();
  assert.match(denied.status.textContent, /isn't allowed to use the microphone/);
  assert.equal(denied.v.state.phase, "idle");
  assert.equal(denied.button.disabled, false);

  const none = setup({ startError: Object.assign(new Error("Requested device not found"), { name: "NotFoundError" }) });
  await none.v.start();
  assert.equal(none.status.textContent, "No microphone found.");

  const blocked = setup({ startError: Object.assign(new Error("Permission denied"), { name: "NotAllowedError" }) });
  await blocked.v.start();
  assert.match(blocked.status.textContent, /isn't allowed to use the microphone/);

  const offline = setup({ model: ["missing", "error"] });
  await offline.v.start();
  assert.equal(offline.status.textContent, "Couldn't download the speech model: offline");
  assert.equal(offline.v.state.phase, "idle");
});

test("too short, silence, or a failed transcription adds nothing", async () => {
  const short = setup({ audio: new Float32Array(4000) });
  await short.v.start(); await short.v.stop();
  assert.match(short.status.textContent, /too short/);
  assert.equal(short.field.value, "");

  for (const words of ["", "[BLANK_AUDIO]", " (silence) "]) {
    const quiet = setup({ words });
    await quiet.v.start(); await quiet.v.stop();
    assert.match(quiet.status.textContent, /Didn't catch any words/);
    assert.equal(quiet.field.value, "");
  }

  const broken = setup({ transcribeError: new Error("out of memory") });
  await broken.v.start(); await broken.v.stop();
  assert.equal(broken.status.textContent, "Couldn't turn that into text: out of memory");
  assert.equal(broken.v.state.phase, "idle");
});

test("closing the card stops listening and keeps nothing", async () => {
  const t = setup();
  await t.v.start();
  t.v.cancel();
  await new Promise(r => setImmediate(r));
  assert.equal(t.recorder().stopped, true);
  assert.equal(t.v.state.phase, "idle");
  assert.equal(t.field.value, "");
  assert.equal(t.timer(), null);
});

test("the worker bridge starts one module worker, matches answers to requests, and survives a crash", async () => {
  const made = [];
  class FakeWorker {
    constructor(url, opts) { this.url = url; this.opts = opts; this.posted = []; made.push(this); }
    postMessage(msg, transfer) { this.posted.push([msg, transfer]); }
  }
  const transcribe = Voice.workerTranscriber(FakeWorker);
  const a = new Float32Array(10), b = new Float32Array(10);
  const pa = transcribe(a), pb = transcribe(b);
  assert.equal(made.length, 1);
  assert.deepEqual([made[0].url, made[0].opts], ["/voice-worker.js", { type: "module" }]);
  const [[m1, t1], [m2]] = made[0].posted;
  assert.equal(t1[0], a.buffer, "the audio is moved, not copied");
  made[0].onmessage({ data: { id: m2.id, text: "second" } });
  made[0].onmessage({ data: { id: m1.id, error: "bad model" } });
  assert.equal(await pb, "second");
  await assert.rejects(pa, /bad model/);
  const pc = transcribe(new Float32Array(10));
  made[0].onerror({ message: "worker died" });
  await assert.rejects(pc, /worker died/);
  transcribe(new Float32Array(10));
  assert.equal(made.length, 2, "a new worker after a crash");
});
