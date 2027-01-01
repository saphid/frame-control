// Exercise the real page functions for desktop direct copy, async progress/cancel, media direct copy, and browser size guard.
import { readFileSync } from "fs";
import assert from "node:assert/strict";

const src = readFileSync(new URL("../../ui/index.html", import.meta.url), "utf8");
const lines = src.split("\n");
function grab(name) {
  const start = lines.findIndex(line => line.startsWith(`function ${name}(`) || line.startsWith(`async function ${name}(`));
  assert.notEqual(start, -1, `${name} exists`);
  let depth = 0;
  for (let i = start; i < lines.length; i++) {
    for (const c of lines[i]) depth += c === "{" ? 1 : c === "}" ? -1 : 0;
    if (depth === 0) return lines.slice(start, i + 1).join("\n");
  }
  throw new Error(`${name} is unbalanced`);
}

function makeElements() {
  const map = new Map();
  return id => {
    if (!map.has(id)) {
      map.set(id, {
        style: { display: "none", width: "0" },
        hidden: true,
        disabled: false,
        textContent: "",
        onclick: null,
        firstElementChild: { style: { width: "0" } },
      });
    }
    return map.get(id);
  };
}

const calls = [];
const toasts = [];
let failNextCancel = false;
const $ = makeElements();
const fakeRunJob = async (label, key, start, onProgress, onError, onStart) => {
  const started = await start();
  onStart?.(started);
  onProgress?.({ done: false, stage: `Copying (${label})`, percent: 50 });
  if (started.transientCancelFail) {
    failNextCancel = true;
    await $(started.cancelBtn).onclick();
    assert.equal($(started.cancelBtn).disabled, false, "cancel button re-enables after transient cancel error");
    assert.match($(started.textEl).textContent, /Copying/, "progress text restores after transient cancel error");
    assert.equal(toasts.at(-1)?.isErr, true, "transient cancel error shows error toast");
    await $(started.cancelBtn).onclick();
    onProgress?.({ done: true, cancelled: true, message: `Cancelled ${label}` });
    return null;
  }
  if (started.cancelDuringTest) {
    await $(started.cancelBtn).onclick();
    onProgress?.({ done: true, cancelled: true, message: `Cancelled ${label}` });
    return null;
  }
  onProgress?.({ done: true, percent: 100 });
  return started.result || { message: "sent" };
};

const api = async (...args) => {
  calls.push(["api", ...args]);
  if (args[0] === "/api/transfer") {
    return {
      job: "job-transfer-1",
      cancellable: true,
      transientCancelFail: args[1].path.includes("retry-cancel"),
      cancelBtn: "transferCancel",
      textEl: "transferProgressText",
      result: { message: "sent" },
    };
  }
  if (args[0] === "/api/media") {
    return {
      job: "job-media-1",
      cancellable: true,
      cancelDuringTest: args[1].path.includes("cancel"),
      cancelBtn: "mediaCancel",
      result: { message: "Media sent.", id: "abc/film_SBS.mp4" },
    };
  }
  if (args[0] === "/api/job/cancel") {
    if (failNextCancel) {
      failNextCancel = false;
      throw new Error("Transient cancel error");
    }
    return { message: "Cancelling…", cancelled: true };
  }
  return { message: "ok" };
};
const upload = async (...args) => { calls.push(["upload", ...args]); return { message: "uploaded" }; };
const act = async (_label, fn) => fn();
const toast = (msg, isErr = false) => { toasts.push({ msg, isErr }); };

const { copyToDownloads, sendMedia } = new Function(
  "$", "api", "upload", "act", "toast", "runJob", "window",
  grab("runTransferJob") + "\n" + grab("copyToDownloads") + "\n" + grab("sendMedia") +
  "\nreturn { copyToDownloads, sendMedia };"
)($, api, upload, act, toast, fakeRunJob, { connDevice: "frame-a" });

const large = { name: "usb-file.bin", size: 27 * 1024 ** 3 };
assert.deepEqual(await copyToDownloads(large, "/media/usb/usb-file.bin", "frame-a"), { message: "sent" });
assert.deepEqual(calls.pop(), ["api", "/api/transfer", { action: "copy-local", path: "/media/usb/usb-file.bin", replace: false, selection: undefined }, "frame-a"]);
assert.equal($("transferProgressRow").hidden, true, "transfer progress row hides after completion");
assert.equal($("prog").style.display, "none", "transfer progress bar hides after completion");

assert.deepEqual(await copyToDownloads({ name: "small.bin", size: 100 }, "", "frame-a"), { message: "uploaded" });
assert.deepEqual(calls.pop(), ["upload", { name: "small.bin", size: 100 }, "push", "frame-a"]);

const skippedLog = [];
let prepared = { selections: ["selected", null] };
const sendFiles = new Function("$", "window", "copyToDownloads", "refresh", "toast", "api", "log",
  src.slice(src.indexOf("const TITLE_EXT ="), src.indexOf('$("androidBackupChoose").onclick')) + "\nreturn sendFiles;"
)($, { connDevice: "frame-a", frameApp: { pathForFile: file => file.path } }, copyToDownloads, () => {}, toast,
  async url => url === "/api/job/transfers" ? { jobs: [] } : prepared,
  (message, kind) => skippedLog.push([message, kind]));
const batch = [{ name: "note.txt", size: 8, lastModified: 1234, path: "/drive/note.txt" }, { name: "other.txt", size: 8 }];
$("fileConflict").value = "replace";
const firstSend = sendFiles(batch);
assert.equal($("fileConflict").value, "keep");
await Promise.all([firstSend, sendFiles(batch)]);
assert.deepEqual(calls.splice(-4), [
  ["api", "/api/transfer", { action: "copy-local", path: batch[0].path, replace: true, selection: "selected" }, "frame-a"],
  ["upload", batch[1], "push-replace", "frame-a"],
  ["api", "/api/transfer", { action: "copy-local", path: batch[0].path, replace: false, selection: "selected" }, "frame-a"],
  ["upload", batch[1], "push", "frame-a"],
]);

// An unsupported sidecar cannot discard its neighbours or shift their selections.
const mixed = ["video.bin", "._video.bin", "readme.txt"].map(name =>
  ({ name, path: `/drive/${name}`, size: 8, lastModified: 1234 }));
prepared = { selections: ["video", { error: "Choose a regular file with a visible name" }, "readme"] };
$("fileInput").value = "video.bin";
$("fileConflict").value = "replace";
await sendFiles(mixed);
assert.deepEqual(calls.splice(0), [
  ["api", "/api/transfer", { action: "copy-local", path: mixed[0].path, replace: true, selection: "video" }, "frame-a"],
  ["api", "/api/transfer", { action: "copy-local", path: mixed[2].path, replace: true, selection: "readme" }, "frame-a"],
]);
assert.equal($("fileInput").value, "");
assert.match(toasts.at(-1).msg, /\._video\.bin.*visible name/);
assert.deepEqual(skippedLog, [[toasts.at(-1).msg, "e"]]);
prepared = { selections: [null] };
await sendFiles([mixed[0]]);
assert.equal(calls.length, 0, "a missing selection must never become an unchecked copy");
prepared = { selections: ["video", "readme"] };
await sendFiles(mixed);
assert.equal(calls.length, 0, "a short response cannot shift selections onto neighbouring files");
$("fileInput").value = "video.bin";
prepared = Promise.reject(new Error("Preparation failed"));
await sendFiles(mixed);
assert.equal($("fileInput").value, "");
assert.equal(calls.length, 0);
assert.equal(toasts.at(-1).msg, "Preparation failed");

const dropCode = src.slice(src.indexOf("const TITLE_EXT ="), src.indexOf('$("androidBackupChoose").onclick'));
const desktop = { connDevice: "sample-a", frameApp: { pathForFile: file => file.path } };
// Prepare every chunk at drop time. Resolve requests backwards to check index mapping.
for (const prefix of ["x".repeat(224), '照'.repeat(72) + '"\\']) {
  const photos = Array.from({ length: 4096 }, (_, i) => {
    const name = `${prefix}${String(i).padStart(4, "0")}.jpg`;
    return { name, path: `/drive/${name}`, size: 5, lastModified: 1700000000000 + i };
  });
  photos[1984].path = ""; // browser upload placeholder
  const pending = [], copied = [], sizes = [];
  const prepare = async (url, body, dev) => {
    if (url === "/api/job/transfers") return { jobs: [] };
    sizes.push(Buffer.byteLength(JSON.stringify(body)));
    return new Promise(resolve => pending.push(() => resolve({ selections: body.files.map(file =>
      file && `selected:${file.path}`) })));
  };
  const drop = new Function("$", "window", "api", "copyToDownloads", "refresh", "toast", "log",
    dropCode + "\nreturn sendFiles;"
  )($, desktop, prepare, (file, path, dev, replace, selection) => copied.push([path, dev, replace, selection]),
    () => {}, toast, () => {});
  $("fileConflict").value = "replace";
  const done = drop(photos);
  assert.ok(sizes.length > 1 && sizes.every(size => size <= 1024 ** 2), `prepare request bytes: ${sizes}`);
  assert.equal(copied.length, 0);
  pending.reverse().forEach(resolve => resolve());
  await done;
  assert.equal(copied.length, photos.length);
  photos.forEach(({ path }, i) => assert.deepEqual(copied[i],
    [path, desktop.connDevice, true, path ? `selected:${path}` : null]));
}

const inspected = [], choices = [], sent = [];
const titleApi = async (url, body, dev) => {
  if (url === "/api/job/transfers") return { jobs: [] };
  if (body?.action === "prepare") return { selections: body.files.map(file => `selected:${file.path}`) };
  if (body?.action === "inspect") {
    inspected.push([body.path, body.selection, dev]);
    return { token: "game", plan: { source: body.path } };
  }
  return { titles: [] };
};
const titleDrop = new Function("$", "window", "api", "confirmTitle", "copyToDownloads", "refresh", "log", "toast",
  dropCode + src.slice(src.indexOf("let sideloadQueue ="), src.indexOf("function confirmTitle(")) + "\nreturn sendFiles;"
)($, desktop, titleApi, async (plan, canPush) => { choices.push([plan.source, canPush]); return canPush ? "push" : null; },
  (file, path, dev, replace, selection) => sent.push([path, selection]), () => {}, () => {}, toast);
const game = { name: ".NET Demo.zip", path: "/drive/.NET Demo.zip", size: 1024, lastModified: 1234 };
await titleDrop([game]);
await titleDrop([game, mixed[2]]);
assert.deepEqual(inspected, Array(2).fill([game.path, `selected:${game.path}`, desktop.connDevice]));
assert.deepEqual(choices, Array(2).fill([game.path, false]), "hidden game ZIPs are only eligible for title inspection");
assert.deepEqual(sent, [[mixed[2].path, `selected:${mixed[2].path}`]]);
await titleDrop([{ ...game, name: "Demo.zip", path: "/drive/Demo.zip" }]);
assert.deepEqual(sent.at(-1), ["/drive/Demo.zip", "selected:/drive/Demo.zip"], "copy instead keeps the selection");
await titleDrop([{ ...game, name: "Editor.AppImage", path: "/drive/Editor.AppImage" }]);
assert.deepEqual(inspected.at(-1), ["/drive/Editor.AppImage", "selected:/drive/Editor.AppImage", desktop.connDevice]);
assert.deepEqual(choices.at(-1), ["/drive/Editor.AppImage", true]);

// Start a new renderer while a copy is waiting. It must follow the existing job,
// and capture both dropped files before waiting for that job to finish.
const fresh = makeElements(), events = [];
let finish;
const waiting = new Promise(resolve => { finish = resolve; });
const recoverApi = async (url, body) => {
  events.push([url, body]);
  if (url === "/api/job/transfers") return {jobs:[{job:"existing", label:"Copy old.bin", cancellable:true}]};
  if (body.action === "prepare") return {selections:["first", "second"]};
  if (url === "/api/job/cancel") finish();
};
const recoverJob = async (label, key, start, progress, error, started) => {
  started(await start());
  progress({stage:"The headset is out of reach."});
  await waiting;
};
const recoveredSend = new Function("$", "window", "api", "runJob", "copyToDownloads", "refresh", "toast",
  grab("runTransferJob") + "\n" + src.slice(src.indexOf("const TITLE_EXT ="), src.indexOf('$("androidBackupChoose").onclick')) + "\nreturn sendFiles;"
)(fresh, {connDevice:"sample-a", frameApp:{pathForFile:f => f.path}}, recoverApi, recoverJob,
  (...args) => events.push(["copy", args[4]]), () => {}, toast);
const queued = recoveredSend([batch[0], {name:"new.bin", size:8, lastModified:5678, path:"/drive/new.bin"}]);
await new Promise(resolve => setImmediate(resolve));
assert.equal(fresh("transferProgressRow").hidden, false, "reload must recover a waiting copy");
assert.match(fresh("transferProgressText").textContent, /out of reach/);
assert.deepEqual(events[1][1].files, [
  {path:batch[0].path, size:8, modified:1234}, {path:"/drive/new.bin", size:8, modified:5678},
]);
assert.equal(events.length, 2, "nothing starts while the old copy waits");
await fresh("transferCancel").onclick();
await queued;
assert.deepEqual(events.slice(2), [["/api/job/cancel", {job:"existing"}], ["copy", "first"], ["copy", "second"]]);

// Desktop media direct-path copy bypasses /api/upload and returns media id
const vrFilm = { name: "film_SBS.mp4", size: 20 * 1024 ** 3 };
assert.deepEqual(await sendMedia(vrFilm, "/media/usb/film_SBS.mp4", "frame-a"), { message: "Media sent.", id: "abc/film_SBS.mp4" });
assert.deepEqual(calls.pop(), ["api", "/api/media", { action: "copy-local", path: "/media/usb/film_SBS.mp4" }, "frame-a"]);
assert.equal($("mediaProgressRow").hidden, true, "media progress row hides after completion");

// Cancelling a media direct copy calls /api/job/cancel with the job id
const cancelled = await sendMedia(vrFilm, "/media/usb/cancel_SBS.mp4", "frame-a");
assert.equal(cancelled, null);
assert.deepEqual(calls.pop(), ["api", "/api/job/cancel", { job: "job-media-1" }]);
assert.deepEqual(calls.pop(), ["api", "/api/media", { action: "copy-local", path: "/media/usb/cancel_SBS.mp4" }, "frame-a"]);

// Browser fallback for media still uses /api/upload
assert.deepEqual(await sendMedia({ name: "clip_SBS.mp4", size: 1024 }, "", "frame-a"), { message: "uploaded" });
const mediaUploadCall = calls.pop();
assert.equal(mediaUploadCall[0], "upload");
assert.equal(mediaUploadCall[2], "media");
assert.equal(mediaUploadCall[3], "frame-a");

// Transient cancel failure re-enables the cancel button so the user can retry
assert.equal(await copyToDownloads(large, "/media/usb/retry-cancel.bin", "frame-a"), null);
assert.equal($("transferCancel").disabled, false);

// Browser 8 GiB size guard stays enforced before opening XHR
let opened = false;
const browserUpload = new Function("XMLHttpRequest", grab("upload") + "\nreturn upload;")(
  class { constructor() { opened = true; } });
await assert.rejects(browserUpload(large, "push", "frame-a"), /limited to 8 GiB/);
assert.equal(opened, false, "oversized browser file is refused before creating a request");

// upload() skips #prog for modes that own their own progress UI (media, android-backup)
const $u = makeElements();
class FakeXHR {
  constructor() { this.upload = {}; this.headers = {}; this.status = 200; this.responseText = JSON.stringify({ message: "ok" }); }
  open() {}
  setRequestHeader(k, v) { this.headers[k] = v; }
  send() {
    this.upload.onprogress?.({ lengthComputable: true, loaded: 50, total: 100 });
    this.onload?.();
  }
}
const realUpload = new Function(
  "$", "UI_KEY", "devGen", "window", "XMLHttpRequest", "checkApkAlternatives",
  grab("upload") + "\nreturn upload;"
)($u, "test-key", 1, { connDevice: "frame-a" }, FakeXHR, () => {});

for (const mode of ["media", "android-backup"]) {
  $u("prog").style.display = "block";
  $u("prog").firstElementChild.style.width = "42%";
  const pcts = [];
  await realUpload({ name: "clip.mp4", size: 100 }, mode, "frame-a", null, p => pcts.push(p));
  assert.deepEqual(pcts, [50], `${mode} still invokes its own progress callback`);
  assert.equal($u("prog").style.display, "block", `${mode} upload does not hide #prog`);
  assert.equal($u("prog").firstElementChild.style.width, "42%", `${mode} upload does not overwrite #prog width`);
}

let widthMidPush = null;
class ObservingXHR extends FakeXHR {
  send() {
    this.upload.onprogress?.({ lengthComputable: true, loaded: 50, total: 100 });
    widthMidPush = $u("prog").firstElementChild.style.width;
    this.onload?.();
  }
}
const realPushUpload = new Function(
  "$", "UI_KEY", "devGen", "window", "XMLHttpRequest", "checkApkAlternatives",
  grab("upload") + "\nreturn upload;"
)($u, "test-key", 1, { connDevice: "frame-a" }, ObservingXHR, () => {});
$u("prog").style.display = "none";
await realPushUpload({ name: "file.bin", size: 100 }, "push", "frame-a");
assert.equal(widthMidPush, "50%", "push upload drives #prog");
assert.equal($u("prog").style.display, "none", "push upload hides #prog on completion");
console.log("ok");
