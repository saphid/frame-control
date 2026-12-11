// Run by test/voice-input-e2e.test.js inside real Electron (not plain Node).
// Opens the app's page from a running local server, feeds a recording through
// Chromium's fake microphone, and drives the page's own voice input
// (ui/voice-input.js: getUserMedia, AudioWorklet, the Whisper worker and the model
// the server serves). Prints one JSON line: {"text", "status", ...} or {"error"}.
//   electron voice-input-e2e.js <page url> <wav file> <X-Frame-UI key>
const { app, BrowserWindow, systemPreferences } = require("electron");

const [url, wav, key] = process.argv.slice(-3);
app.commandLine.appendSwitch("use-fake-device-for-media-stream");
app.commandLine.appendSwitch("use-file-for-fake-audio-capture", wav);
app.commandLine.appendSwitch("use-fake-ui-for-media-stream");

const done = out => { process.stdout.write(JSON.stringify(out) + "\n"); app.exit(0); };

app.whenReady().then(async () => {
  const timer = setTimeout(() => done({ error: "timed out" }), 240000);
  try {
    const win = new BrowserWindow({ show: false, webPreferences: { contextIsolation: true, sandbox: true, backgroundThrottling: false } });
    await win.loadURL(url);
    const result = await win.webContents.executeJavaScript(`(async () => {
      const field = document.createElement("textarea"), button = document.createElement("button"), status = document.createElement("div");
      field.maxLength = 5000;
      document.body.append(field, button, status);
      const api = async (path, body) => (await fetch(path, { method: body ? "POST" : "GET", body: body ? JSON.stringify(body) : undefined,
        headers: { "X-Frame-UI": ${JSON.stringify(key)}, "Content-Type": "application/json" } })).json();
      const voice = FrameVoiceInput.mount({ button, field, status, api, micAccess: async () => true,
        startRecording: () => FrameVoiceInput.record(c => navigator.mediaDevices.getUserMedia(c), AudioContext),
        transcribe: FrameVoiceInput.workerTranscriber(Worker) });
      const t0 = performance.now();
      await voice.start();
      if (voice.state.phase !== "recording") return { error: "didn't start listening: " + status.textContent };
      await new Promise(r => setTimeout(r, 5000));
      await voice.stop();
      return { text: field.value, status: status.textContent, ms: Math.round(performance.now() - t0) };
    })()`);
    clearTimeout(timer);
    // What the app's voice:mic-access check (app/main.js) would see here.
    const mic = process.platform === "linux" ? "n/a" : systemPreferences.getMediaAccessStatus("microphone");
    done({ ...result, platform: process.platform, micAccessStatus: mic });
  } catch (e) {
    done({ error: String((e && e.stack) || e) });
  }
});
