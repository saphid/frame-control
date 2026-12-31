(() => {
  const root = document.getElementById('headsetUtilities');
  if (!root) return;
  const style = document.createElement('style');
  style.textContent = `
    #headsetUtilities{margin:14px 0}
    #headsetUtilities [hidden]{display:none}
    #headsetMetrics{margin-top:12px}
    #headsetMetrics h2{margin:0}
    #headsetMetrics .metrics-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,300px),1fr));gap:12px;margin-top:12px}
    #headsetMetrics .metrics-card{background:#102331;border:1px solid #40576c;border-radius:12px;padding:16px;min-width:0}
    #headsetMetrics .metrics-card h3{font-size:20px;color:#b9c9d6;margin:0 0 8px}
    #headsetMetrics .metrics-value{font-size:30px;font-weight:700;overflow-wrap:anywhere}
    #headsetMetrics .metrics-detail{font-size:18px;color:#b9c9d6;overflow-wrap:anywhere}
    #headsetMetricsStatus{margin:10px 0 0;min-height:1.4em}
  `;
  document.head.append(style);
  root.innerHTML = `<section id="headsetMetrics" class="block" aria-labelledby="headsetMetricsTitle" hidden>
      <div class="row"><h2 id="headsetMetricsTitle">Live metrics</h2><button type="button" class="secondary" id="headsetMetricsClose">Close metrics</button></div>
      <p id="headsetMetricsStatus" role="status" aria-live="polite">Loading readings…</p>
      <div class="metrics-grid" id="headsetMetricsGrid"></div>
    </section>`;
  const open = document.querySelector('#headsetMetricsOpen');
  const close = root.querySelector('#headsetMetricsClose');
  const panel = root.querySelector('#headsetMetrics');
  const status = root.querySelector('#headsetMetricsStatus');
  const grid = root.querySelector('#headsetMetricsGrid');
  let timer = null, request = null, previous = null;
  const active = () => !panel.hidden && !document.hidden;
  const number = value => typeof value === 'number' && Number.isFinite(value);
  const display = value => Number.isInteger(value) ? String(value) : value.toFixed(1);

  // Keep the cards and their native disclosure controls mounted across polls.
  const cards = new Map();
  function card(title, value, label = '') {
    if (!cards.has(title)) {
      const box = document.createElement('div');
      box.className = 'metrics-card';
      const heading = document.createElement('h3');
      heading.textContent = title;
      const primary = document.createElement('div');
      primary.className = 'metrics-value';
      const detail = document.createElement('div');
      detail.className = 'metrics-detail';
      box.append(heading, primary, detail);
      cards.set(title, {box, primary, detail});
    }
    const {box, primary, detail} = cards.get(title);
    primary.textContent = value;
    detail.textContent = label;
    if (!box.isConnected) grid.append(box);
    return box;
  }
  function render(data) {
    if (!data || typeof data !== 'object' || !data.battery || !Array.isArray(data.temperatures) || !Array.isArray(data.fans)) throw new Error('Invalid readings');
    const battery = data.battery;
    card('Battery', number(battery.percent) ? `${display(battery.percent)}%` : 'Unavailable', battery.status || '');
    for (const [title, rows, field, unit] of [['Hottest sensor', data.temperatures, 'celsius', '°C'], ['Fan', data.fans, 'rpm', 'RPM']]) {
      const values = rows.filter(row => row && number(row[field]));
      values.sort((a,b) => b[field] - a[field]);
      const top = values[0];
      const box = card(title, top ? `${display(top[field])} ${unit}` : 'Unavailable', top?.label);
      let details = box.querySelector('details');
      if (values.length < 2) {
        details?.remove();
        continue;
      }
      if (!details) {
        details = document.createElement('details');
        const summary = document.createElement('summary');
        summary.textContent = 'Other sensors';
        details.append(summary, document.createElement('div'));
        box.append(details);
      }
      const rowsBox = details.lastElementChild;
      rowsBox.replaceChildren();
      for (const sensor of values.slice(1)) {
        const line = document.createElement('div');
        line.className = 'metrics-detail';
        line.textContent = `${sensor.label} · ${display(sensor[field])} ${unit}`;
        rowsBox.append(line);
      }
    }
    const ticks = data.cpuTicks;
    const elapsed = ticks && previous && ticks[0] - previous[0];
    const idle = elapsed && ticks[1] - previous[1];
    const cpu = elapsed > 0 && idle >= 0 && idle <= elapsed ? Math.round(100 * (1 - idle / elapsed)) : null;
    card('CPU use', cpu !== null ? cpu + '%' : ticks ? 'Sampling…' : 'Unavailable');
    previous = ticks;
    card('GPU clock', number(data.gpuMHz) ? Math.round(data.gpuMHz) + ' MHz' : 'Unavailable');
    const memory = data.memory;
    const valid = memory && number(memory.usedBytes) && number(memory.totalBytes) && memory.totalBytes > 0 && memory.usedBytes >= 0 && memory.usedBytes <= memory.totalBytes;
    card('Memory in use', valid ? `${Math.round(memory.usedBytes / memory.totalBytes * 100)}%` : 'Unavailable',
      valid ? `${(memory.usedBytes / 1073741824).toFixed(1)} of ${(memory.totalBytes / 1073741824).toFixed(1)} GiB` : '');
  }
  function stopPolling() {
    clearTimeout(timer);
    request?.abort();
    request = null;
    previous = null;
  }
  function schedule() {
    clearTimeout(timer);
    if (active()) timer = setTimeout(refresh, 5000);
  }
  async function refresh() {
    if (!active() || request) return;
    const controller = new AbortController();
    request = controller;
    status.textContent = 'Updating readings…';
    timer = setTimeout(() => {
      if (request !== controller) return;
      stopPolling();
      grid.replaceChildren();
      status.textContent = 'Readings are taking too long. Retrying…';
      schedule();
    }, 8000);
    try {
      const data = await api('/api/headset/metrics', undefined, controller.signal);
      if (!active() || request !== controller) return;
      render(data);
      status.textContent = `Read-only · Updated ${new Date().toLocaleTimeString()}`;
    } catch {
      if (!active() || request !== controller) return;
      grid.replaceChildren();
      previous = null;
      status.textContent = 'Metrics could not be loaded. Retrying…';
    } finally {
      if (request === controller) {
        request = null;
        schedule();
      }
    }
  }
  open.addEventListener('click', () => {
    if (!panel.hidden) { close.click(); return; }
    panel.hidden = false;
    grid.replaceChildren();
    panel.scrollIntoView({block: 'start'});
    close.focus({preventScroll: true});
    open.setAttribute('aria-expanded', 'true');
    refresh();
  });
  close.addEventListener('click', () => {
    panel.hidden = true;
    open.setAttribute('aria-expanded', 'false');
    stopPolling();
    open.focus();
  });
  document.addEventListener('visibilitychange', () => {
    stopPolling();
    if (active()) refresh();
  });
})();
