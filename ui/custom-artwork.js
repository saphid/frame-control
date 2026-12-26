/* Custom Steam library artwork manager for sideloaded titles and installed Android apps.
 * Uses the host page's authenticated api() and fetch helpers (X-Frame-UI + X-Frame-Device). */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.FrameCustomArtwork = factory();
})(typeof window === 'object' ? window : globalThis, function () {
  'use strict';

  const MAX_BYTES = 12 * 1024 * 1024;
  const ALLOWED_MIMES = new Set(['image/png', 'image/jpeg', 'image/jpg', 'image/gif']);
  const ALLOWED_EXTS = /\.(png|jpe?g|gif)$/i;
  const DEFAULT_SLOTS = [
    {slot: 'grid', label: 'Vertical cover (Grid)', width: 600, height: 900, aspect: '2:3', description: 'Library grid tile'},
    {slot: 'wide', label: 'Wide capsule', width: 920, height: 430, aspect: '92:43', description: 'Recent games & header banner'},
    {slot: 'hero', label: 'Hero background', width: 3840, height: 1240, aspect: '96:31', description: 'Game details backdrop'},
    {slot: 'logo', label: 'Logo', width: 1280, height: 480, aspect: '8:3', description: 'Transparent title overlay'},
    {slot: 'icon', label: 'Icon', width: 256, height: 256, aspect: '1:1', description: 'Small list & shortcut icon'},
  ];

  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));

  function formatBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes < 0) return '';
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
  }

  function validateFile(file, limits) {
    const maxBytes = (limits && Number.isFinite(limits.max_bytes)) ? limits.max_bytes : MAX_BYTES;
    if (!file || typeof file.size !== 'number') {
      return 'Choose a PNG, JPEG, or GIF image file.';
    }
    if (file.size <= 0) {
      return 'Image file is empty. Choose a PNG, JPEG, or GIF image.';
    }
    if (file.size > maxBytes) {
      return `Image is too large (${formatBytes(file.size)}). Maximum file size is ${Math.round(maxBytes / (1024 * 1024))} MiB.`;
    }
    const type = String(file.type || '').trim().toLowerCase();
    const name = String(file.name || '').trim();
    if (type && !ALLOWED_MIMES.has(type)) {
      return 'Unsupported image format. Upload a PNG, JPEG, or GIF image.';
    }
    if (!type && name && !ALLOWED_EXTS.test(name)) {
      return 'Unsupported image format. Upload a PNG, JPEG, or GIF image.';
    }
    return null;
  }

  function slotCardMarkup(slotInfo, busy) {
    const slot = esc(slotInfo.slot);
    const isCustom = slotInfo.source === 'custom';
    const hasImage = !!slotInfo.has_image;
    const dims = `${slotInfo.width}×${slotInfo.height}`;
    const meta = [dims, slotInfo.aspect, slotInfo.size_bytes ? formatBytes(slotInfo.size_bytes) : ''].filter(Boolean).join(' · ');
    const badgeClass = isCustom ? 'ca-badge ca-badge-custom' : 'ca-badge ca-badge-auto';
    const badgeLabel = isCustom ? 'Custom' : 'Auto';
    const transparent = slotInfo.slot === 'logo' || slotInfo.slot === 'icon';
    return `<section class="ca-card${isCustom ? ' is-custom' : ''}" data-art-slot="${slot}" data-art-drop="${slot}">
      <div class="ca-card-head">
        <div>
          <strong class="ca-slot-name">${esc(slotInfo.label)}</strong>
          <div class="ca-slot-meta">${esc(meta)}</div>
        </div>
        <span class="${badgeClass}">${badgeLabel}</span>
      </div>
      <div class="ca-preview ca-preview-${slot}${transparent ? ' ca-checker' : ''}" data-art-preview="${slot}" role="button" tabindex="0" aria-label="Drop or choose image for ${esc(slotInfo.label)}">
        <span class="ca-placeholder">${hasImage ? 'Loading preview…' : 'Drop PNG, JPEG or GIF here'}</span>
      </div>
      <p class="ca-desc">${esc(slotInfo.description || '')}</p>
      ${slotInfo.can_keep ? `<p class="ca-desc">Steam didn't confirm the last change. Check the artwork in Steam first.</p>
        <button type="button" class="small" data-art-keep="${slot}" ${busy ? 'disabled' : ''}>Keep current artwork…</button>` : ''}
      <div class="ca-actions">
        <input type="file" accept="image/png,image/jpeg,image/gif" hidden data-art-file="${slot}">
        <button type="button" class="small action" data-art-pick="${slot}" ${busy ? 'disabled' : ''}>${isCustom || hasImage ? 'Replace' : 'Upload'}</button>
        <button type="button" class="small" data-art-reset="${slot}" ${busy || !isCustom ? 'disabled' : ''} title="${isCustom ? 'Revert this slot to automatic artwork' : 'Already using automatic artwork'}">Reset to Auto</button>
      </div>
    </section>`;
  }

  function summaryText(data) {
    const slots = (data && Array.isArray(data.slots)) ? data.slots : DEFAULT_SLOTS;
    const customCount = slots.filter(s => s.source === 'custom').length;
    if (data?.kind === 'imported') return 'Reset to Auto restores the original artwork. Newer changes in Steam stay.';
    if (!customCount) return 'All 5 slots use automatic artwork (SteamGridDB / source / generated).';
    return `${customCount} of ${slots.length} slot${customCount === 1 ? '' : 's'} custom · protected from automatic refresh & backfill.`;
  }

  const STYLES = `
    .custom-art-dlg { width:min(920px, calc(100vw - 32px)); max-width:none; }
    .custom-art-dlg h2 { margin:0 0 6px; }
    .ca-sub { margin:0 0 14px; color:var(--muted, #9bb0c4); font-size:13px; line-height:1.45; }
    .ca-toolbar { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:10px; margin:0 0 14px; padding:10px 12px; border:1px solid #ffffff1a; border-radius:10px; background:#ffffff08; }
    .ca-summary { font-size:13px; color:var(--text, #eef4fa); }
    .ca-status { margin:0 0 14px; min-height:20px; font-size:13px; color:var(--muted, #9bb0c4); }
    .ca-status.is-error { color:#ff8e8e; }
    .ca-status.is-ok { color:#7de2a3; }
    .ca-grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(250px, 1fr)); gap:14px; }
    .ca-card { display:flex; flex-direction:column; gap:10px; padding:12px; border:1px solid #ffffff1a; border-radius:12px; background:#0f1823; transition:border-color .15s, background .15s; }
    .ca-card.is-custom { border-color:#58b0ff66; }
    .ca-card.is-dragover { border-color:#58b0ff; background:#162638; }
    .ca-card-head { display:flex; align-items:flex-start; justify-content:space-between; gap:8px; }
    .ca-slot-name { display:block; font-size:14px; line-height:1.25; }
    .ca-slot-meta { font-size:12px; color:var(--muted, #9bb0c4); margin-top:2px; }
    .ca-badge { font-size:11px; font-weight:600; padding:2px 8px; border-radius:999px; white-space:nowrap; letter-spacing:.02em; }
    .ca-badge-custom { background:#2a6db0; color:#fff; }
    .ca-badge-auto { background:#ffffff14; color:var(--muted, #9bb0c4); }
    .ca-preview { position:relative; display:flex; align-items:center; justify-content:center; width:100%; height:150px; border-radius:8px; overflow:hidden; background:#091018; border:1px dashed #ffffff24; cursor:pointer; }
    .ca-preview.ca-checker { background-image:linear-gradient(45deg, #1b2735 25%, transparent 25%), linear-gradient(-45deg, #1b2735 25%, transparent 25%), linear-gradient(45deg, transparent 75%, #1b2735 75%), linear-gradient(-45deg, transparent 75%, #1b2735 75%); background-size:16px 16px; background-position:0 0, 0 8px, 8px -8px, -8px 0; }
    .ca-preview img { max-width:100%; max-height:100%; width:auto; height:auto; object-fit:contain; display:block; }
    .ca-preview-grid img, .ca-preview-wide img, .ca-preview-hero img { width:100%; height:100%; object-fit:cover; }
    .ca-placeholder { font-size:12px; color:var(--muted, #9bb0c4); text-align:center; padding:8px; }
    .ca-desc { margin:0; font-size:12px; color:var(--muted, #9bb0c4); }
    .ca-actions { display:flex; flex-wrap:wrap; gap:8px; margin-top:auto; }
    @media (max-width: 600px) { .ca-grid { grid-template-columns:1fr; } }
  `;

  function ensureStyles(document) {
    if (!document.head || document.getElementById('customArtStyles')) return;
    const style = document.createElement('style');
    style.id = 'customArtStyles';
    style.textContent = STYLES;
    document.head.appendChild(style);
  }

  function ensureDialog(document) {
    let dlg = document.getElementById('customArtDlg');
    if (dlg) return dlg;
    dlg = document.createElement('dialog');
    dlg.id = 'customArtDlg';
    dlg.className = 'dlg installed-detail custom-art-dlg';
    dlg.setAttribute('aria-labelledby', 'customArtTitle');
    dlg.innerHTML = `
      <button class="store-close" type="button" id="customArtClose" aria-label="Close custom artwork">×</button>
      <span class="eyebrow" id="customArtKind">Custom artwork</span>
      <h2 id="customArtTitle">Custom artwork</h2>
      <p class="ca-sub">Upload PNG, JPEG, or GIF images (up to 12 MiB) for any Steam library slot. Drop an image onto a slot or choose a file.</p>
      <div class="ca-toolbar">
        <span class="ca-summary" id="customArtSummary"></span>
        <button type="button" class="small danger" id="customArtResetAll" disabled>Reset all to Auto</button>
      </div>
      <p class="ca-status" id="customArtStatus" role="status" aria-live="polite"></p>
      <div class="ca-grid" id="customArtGrid"></div>`;
    document.body.appendChild(dlg);
    return dlg;
  }

  function mount({
    document,
    api,
    fetchRaw,
    getContext = () => ({generation: 0, device: undefined}),
    onUpdated = () => {},
    confirm = text => globalThis.confirm(text),
    toast = () => {},
    urlApi = globalThis.URL,
  }) {
    ensureStyles(document);
    const dlg = ensureDialog(document);
    const get = id => document.getElementById(id);

    const state = {
      context: null,
      kind: null,
      id: null,
      name: '',
      data: null,
      busy: false,
      seq: 0,
      objectUrls: [],
    };

    function current(ctx) {
      const now = getContext();
      return dlg.open && ctx && ctx === state.context && ctx.generation === now.generation && ctx.device === now.device;
    }

    function targetQuery() {
      const query = `kind=${encodeURIComponent(state.kind)}&id=${encodeURIComponent(state.id)}`;
      const headset = state.headset ? `&headset=${encodeURIComponent(state.headset)}` : '';
      const ref = state.importRef ? `&import_ref=${encodeURIComponent(state.importRef)}` : '';
      return query + headset + ref;
    }

    function revokePreviews() {
      for (const u of state.objectUrls) {
        try { urlApi?.revokeObjectURL?.(u); } catch {}
      }
      state.objectUrls = [];
    }

    function setStatus(message, tone = '') {
      const el = get('customArtStatus');
      if (!el) return;
      el.textContent = message || '';
      el.className = 'ca-status' + (tone === 'error' ? ' is-error' : tone === 'ok' ? ' is-ok' : '');
    }

    function render() {
      const slots = state.data?.slots || DEFAULT_SLOTS.map(s => ({...s, source: 'auto', has_image: false}));
      const customCount = slots.filter(s => s.source === 'custom').length;
      get('customArtKind').textContent = state.kind === 'imported' ? 'Imported app · Steam artwork' : state.kind === 'android' ? 'Android app · Steam artwork' : 'Sideloaded game · Steam artwork';
      get('customArtTitle').textContent = state.name ? `Artwork · ${state.name}` : 'Custom artwork';
      get('customArtSummary').textContent = state.data ? summaryText(state.data) : 'Loading artwork slots…';
      get('customArtResetAll').disabled = state.busy || !state.data || customCount === 0;
      get('customArtGrid').innerHTML = slots.map(s => slotCardMarkup(s, state.busy || !state.data)).join('');
    }

    async function loadPreviews(seq, gen, device) {
      revokePreviews();
      const slots = state.data?.slots || [];
      await Promise.all(slots.map(async s => {
        if (!s.has_image) return;
        const box = dlg.querySelector(`[data-art-preview="${s.slot}"]`);
        if (!box) return;
        try {
          const q = `${targetQuery()}&slot=${encodeURIComponent(s.slot)}&v=${encodeURIComponent(String(s.mtime || Date.now()))}`;
          const res = await fetchRaw(`/api/artwork/custom/image?${q}`, {method: 'GET', device});
          if (seq !== state.seq || getContext().generation !== gen) return;
          if (!res.ok) {
            box.innerHTML = '<span class="ca-placeholder">Preview unavailable</span>';
            return;
          }
          const blob = await res.blob();
          if (seq !== state.seq || getContext().generation !== gen) return;
          const objectUrl = urlApi.createObjectURL(blob);
          state.objectUrls.push(objectUrl);
          box.innerHTML = `<img src="${esc(objectUrl)}" alt="${esc(s.label)} preview">`;
        } catch {
          if (seq === state.seq) {
            box.innerHTML = '<span class="ca-placeholder">Preview unavailable</span>';
          }
        }
      }));
    }

    async function refreshSlots(keepStatus = false) {
      if (!current(state.context)) return null;
      const seq = ++state.seq;
      const ctx = state.context;
      if (!keepStatus) setStatus('Loading artwork from the Frame…');
      try {
        const q = targetQuery();
        const data = await api(`/api/artwork/custom?${q}`, undefined, ctx.device);
        if (seq !== state.seq || !current(ctx)) return null;
        if (state.kind === 'imported') state.headset = data.headset_id;
        state.data = data;
        if (data.name) state.name = data.name;
        render();
        if (!keepStatus) setStatus('');
        await loadPreviews(seq, ctx.generation, ctx.device);
        return data;
      } catch (error) {
        if (seq !== state.seq || !current(ctx) || error?.stale) return null;
        if (keepStatus) await loadPreviews(seq, ctx.generation, ctx.device);
        else setStatus(error.message || 'Could not load artwork.', 'error');
        return null;
      }
    }

    async function uploadSlot(slot, file) {
      if (state.busy || !current(state.context) || !state.data) return false;
      const validationError = validateFile(file, state.data?.limits);
      if (validationError) {
        setStatus(validationError, 'error');
        return false;
      }
      const ctx = state.context;
      const slotMeta = (state.data?.slots || DEFAULT_SLOTS).find(s => s.slot === slot);
      const label = slotMeta ? slotMeta.label : slot;
      state.seq++; // Ignore any earlier status or preview still in flight.
      state.busy = true;
      render();
      setStatus(`Uploading and applying ${label}…`);
      try {
        const q = `${targetQuery()}&slot=${encodeURIComponent(slot)}`;
        const res = await fetchRaw(`/api/artwork/custom?${q}`, {
          method: 'POST',
          device: ctx.device,
          contentType: file.type || 'application/octet-stream',
          filename: file.name || `${slot}.png`,
          body: file,
        });
        const payload = await res.json().catch(() => ({error: `HTTP ${res.status}`}));
        if (!current(ctx)) return false;
        if (!res.ok) throw new Error(payload.error || `HTTP ${res.status}`);
        state.data = payload;
        if (payload.name) state.name = payload.name;
        state.busy = false;
        render();
        const warnText = Array.isArray(payload.warnings) && payload.warnings.length ? ` (${payload.warnings.join('; ')})` : '';
        const msg = (payload.message || `Updated ${label}.`) + warnText;
        setStatus(msg, 'ok');
        toast(payload.message || `Updated ${label}`);
        const seq = ++state.seq;
        await loadPreviews(seq, ctx.generation, ctx.device);
        if (current(ctx)) onUpdated(state.kind, state.id);
        return true;
      } catch (error) {
        if (!current(ctx)) return false;
        state.busy = false;
        render();
        setStatus(error.message || `Could not upload ${label}.`, 'error');
        // Steam may have saved an override before the reply was lost.
        if (state.kind === 'imported' && !error?.stale) await refreshSlots(true);
        else loadPreviews(++state.seq, ctx.generation, ctx.device);
        return false;
      }
    }

    async function resetSlot(slot, keep = false) {
      if (state.busy || !current(state.context) || !state.data) return false;
      const isAll = slot === 'all';
      if (isAll && !confirm(`Reset all custom artwork slots for ${state.name || state.id} back to ${state.kind === 'imported' ? 'the original Steam artwork' : 'automatic artwork'}?`)) {
        return false;
      }
      const ctx = state.context;
      const slotMeta = !isAll && (state.data?.slots || DEFAULT_SLOTS).find(s => s.slot === slot);
      const label = isAll ? 'all slots' : (slotMeta ? slotMeta.label : slot);
      if (keep && (state.kind !== 'imported' || !slotMeta?.can_keep || !slotMeta.keep_revision ||
          !confirm(`Keep the current ${label} in Steam? The original will stay on the Frame, but Reset to Auto will no longer restore it. Only continue if Steam has finished saving.`))) return false;
      state.seq++; // Ignore any earlier status or preview still in flight.
      state.busy = true;
      render();
      setStatus(keep ? `Keeping the current ${label}…` : `Resetting ${label} to Auto…`);
      try {
        const body = isAll
          ? {action: 'reset', kind: state.kind, id: state.id, all: true}
          : {action: keep ? 'keep' : 'reset', kind: state.kind, id: state.id, slot};
        if (keep) body.keep_revision = slotMeta.keep_revision;
        if (state.headset) body.headset = state.headset;
        if (state.importRef) body.import_ref = state.importRef;
        const payload = await api('/api/artwork/custom', body, ctx.device);
        if (!current(ctx)) return false;
        state.data = payload;
        if (payload.name) state.name = payload.name;
        state.busy = false;
        render();
        const msg = payload.message || `Reset ${label} to Auto.`;
        setStatus(msg, 'ok');
        toast(msg);
        const seq = ++state.seq;
        await loadPreviews(seq, ctx.generation, ctx.device);
        if (current(ctx)) onUpdated(state.kind, state.id);
        return true;
      } catch (error) {
        if (!current(ctx)) return false;
        state.busy = false;
        render();
        if (!error?.stale) setStatus(error.message || `Could not reset ${label}.`, 'error');
        const seq = ++state.seq;
        loadPreviews(seq, ctx.generation, ctx.device);
        return false;
      }
    }

    async function open({kind, id, name = '', headset, import_ref}) {
      state.importRef = import_ref;
      state.headset = headset;
      state.context = {...getContext()};
      state.kind = kind;
      state.id = id;
      state.name = name || id;
      state.data = null;
      state.busy = false;
      revokePreviews();
      render();
      if (!dlg.open) dlg.showModal();
      return refreshSlots();
    }

    function close() {
      state.context = null;
      state.seq++;
      revokePreviews();
      if (dlg.open) dlg.close();
    }

    get('customArtClose').onclick = close;
    dlg.addEventListener('close', () => {
      if (dlg.open) return;
      state.context = null;
      state.seq++;
      revokePreviews();
    });
    get('customArtResetAll').onclick = () => resetSlot('all');

    const grid = get('customArtGrid');
    grid.addEventListener('click', event => {
      if (state.busy) return;
      const pick = event.target.closest('[data-art-pick]');
      if (pick) {
        const input = dlg.querySelector(`[data-art-file="${pick.dataset.artPick}"]`);
        if (input) { input.value = ''; input.click(); }
        return;
      }
      const preview = event.target.closest('[data-art-preview]');
      if (preview) {
        const input = dlg.querySelector(`[data-art-file="${preview.dataset.artPreview}"]`);
        if (input) { input.value = ''; input.click(); }
        return;
      }
      const keep = event.target.closest('[data-art-keep]');
      if (keep && !keep.disabled) return resetSlot(keep.dataset.artKeep, true);
      const reset = event.target.closest('[data-art-reset]');
      if (reset && !reset.disabled) {
        resetSlot(reset.dataset.artReset);
      }
    });

    grid.addEventListener('keydown', event => {
      if (state.busy || (event.key !== 'Enter' && event.key !== ' ')) return;
      const preview = event.target.closest('[data-art-preview]');
      if (!preview) return;
      event.preventDefault();
      const input = dlg.querySelector(`[data-art-file="${preview.dataset.artPreview}"]`);
      if (input) { input.value = ''; input.click(); }
    });

    grid.addEventListener('change', event => {
      const input = event.target.closest('[data-art-file]');
      if (!input || !input.files || !input.files[0]) return;
      uploadSlot(input.dataset.artFile, input.files[0]);
    });

    grid.addEventListener('dragover', event => {
      const card = event.target.closest('[data-art-drop]');
      if (!card || state.busy) return;
      event.preventDefault();
      card.classList.add('is-dragover');
    });

    grid.addEventListener('dragleave', event => {
      const card = event.target.closest('[data-art-drop]');
      if (card && !card.contains(event.relatedTarget)) card.classList.remove('is-dragover');
    });

    grid.addEventListener('drop', event => {
      const card = event.target.closest('[data-art-drop]');
      if (!card) return;
      event.preventDefault();
      card.classList.remove('is-dragover');
      if (state.busy) return;
      const file = event.dataTransfer?.files?.[0];
      if (file) uploadSlot(card.dataset.artDrop, file);
    });

    return {open, close, refresh: refreshSlots, uploadSlot, resetSlot, state};
  }

  return {mount, validateFile, slotCardMarkup, summaryText, formatBytes, DEFAULT_SLOTS, MAX_BYTES};
});
