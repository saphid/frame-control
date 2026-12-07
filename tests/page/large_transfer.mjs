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
const $ = makeElements();
const fakeRunJob = async (label, key, start, onProgress, onError, onStart) => {
  const started = await start();
  onStart?.(started);
  onProgress?.({ done: false, stage: `Copying (${label})`, percent: 50 });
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
    return { job: "job-transfer-1", cancellable: true, result: { message: "sent" } };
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
    return { message: "Cancelling…", cancelled: true };
  }
  return { message: "ok" };
};
const upload = async (...args) => { calls.push(["upload", ...args]); return { message: "uploaded" }; };
const act = async (_label, fn) => fn();
const toast = () => {};

const { copyToDownloads, sendMedia } = new Function(
  "$", "api", "upload", "act", "toast", "runJob", "window",
  grab("runTransferJob") + "\n" + grab("copyToDownloads") + "\n" + grab("sendMedia") +
  "\nreturn { copyToDownloads, sendMedia };"
)($, api, upload, act, toast, fakeRunJob, { connDevice: "frame-a" });

const large = { name: "usb-file.bin", size: 27 * 1024 ** 3 };
assert.deepEqual(await copyToDownloads(large, "/media/usb/usb-file.bin", "frame-a"), { message: "sent" });
assert.deepEqual(calls.pop(), ["api", "/api/transfer", { action: "copy-local", path: "/media/usb/usb-file.bin" }, "frame-a"]);
assert.equal($("transferProgressRow").hidden, true, "transfer progress row hides after completion");
assert.equal($("prog").style.display, "none", "transfer progress bar hides after completion");

assert.deepEqual(await copyToDownloads({ name: "small.bin", size: 100 }, "", "frame-a"), { message: "uploaded" });
assert.deepEqual(calls.pop(), ["upload", { name: "small.bin", size: 100 }, "push", "frame-a"]);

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

// Browser 8 GiB size guard stays enforced before opening XHR
let opened = false;
const browserUpload = new Function("XMLHttpRequest", grab("upload") + "\nreturn upload;")(
  class { constructor() { opened = true; } });
await assert.rejects(browserUpload(large, "push", "frame-a"), /limited to 8 GiB/);
assert.equal(opened, false, "oversized browser file is refused before creating a request");
console.log("ok");
