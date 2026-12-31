const test = require('node:test');
const assert = require('node:assert/strict');
const { workspaceFixture, StoreUI } = require('./workspace_fixture.cjs');

const deferred = () => {
  let resolve, reject;
  const promise = new Promise((ok, bad) => { resolve = ok; reject = bad; });
  return { promise, resolve, reject };
};

function setup(apiImpl, confirmImpl = () => true) {
  const f = workspaceFixture();
  const logs = [], toasts = [];
  f.context.api = apiImpl;
  f.context.act = async (_label, work) => work();
  f.context.log = (m, t) => logs.push([m, t]);
  f.context.toast = (m, e) => toasts.push([m, e]);
  const storeUI = StoreUI.mount({
    document: f.context.document,
    window: f.context.window,
    location: f.context.location,
    $: f.el,
    esc: f.context.esc,
    shared: f.shared,
    installing: new Set(),
    api: (...a) => f.context.api(...a),
    act: (...a) => f.context.act(...a),
    confirm: confirmImpl,
    log: f.context.log,
    toast: f.context.toast,
    hooks: {
      getTabDirty: () => f.connUI.tabDirty,
      getWorkspace: () => f.connUI.workspace,
      renderHome: () => f.context.renderHome(),
      showPage: () => f.context.showPage(),
      selectApps: (...a) => f.connUI.selectApps(...a),
      selectLibrary: (...a) => f.connUI.selectLibrary(...a),
    },
  });
  return { f, storeUI, logs, toasts };
}

test('import-existing scan, selection, cancel, import, and filtering in Installed library', async () => {
  const calls = [];
  const sampleReport = {
    scan_token: 'tok-1',
    target: { key: 'headset:aaaaaaaaaaaaaaaa', headset_id: 'aaaaaaaaaaaaaaaa', device_id: 'dev-a' },
    steam_account: '111111',
    steam_account_state: 'active',
    steam_running: true,
    warnings: [],
    candidates: [
      {
        id: 'imp_0000000000000001',
        kind: 'android_shortcut',
        category: 'android',
        name: 'External VR Player',
        source_label: 'Android / Lepton shortcut',
        package: 'org.ext.vrplayer',
        vr: true,
        launcher: { method: 'steam_shortcut', appid: 3200000001, game_id: '13743895380736802816', steam_account: '111111' },
        launch_supported: true,
        launch_note: 'Safe open via existing Steam shortcut',
        recommended: true,
        notes: [],
      },
      {
        id: 'imp_0000000000000002',
        kind: 'flatpak',
        category: 'flatpak',
        name: 'VLC',
        source_label: 'Flatpak (user)',
        flatpak_id: 'org.videolan.VLC',
        vr: false,
        launcher: { method: 'none' },
        launch_supported: false,
        launch_note: 'Reference only — no Steam shortcut',
        recommended: false,
        already_visible_in: 'Apps → Linux apps',
        notes: [],
      },
    ],
    already_managed: [{ name: 'FC App', source_label: 'Frame Control Android', status: 'already_managed', reason: 'Already managed.' }],
    skipped: [{ name: 'Broken App', source_label: 'Steam shortcut', status: 'stale', reason: 'Target launcher missing.' }],
  };
  const importedItem = {
    ...sampleReport.candidates[0],
    imported: true,
    running: false,
    status: 'ready',
    status_label: 'Ready to open',
    status_detail: 'Opens via existing Steam shortcut without altering files.',
  };

  const { f, storeUI } = setup(async (path, body) => {
    calls.push([path, body]);
    if (path === '/api/imported' && body?.action === 'scan') return sampleReport;
    if (path === '/api/imported' && body?.action === 'import') {
      return { message: 'Imported 1 existing app by reference.', imported: [importedItem], skipped: [], items: [importedItem] };
    }
    return { apps: [], imported: [importedItem] };
  });

  // Open modal -> scans and pre-selects only recommended candidate
  await storeUI.openExistingImport();
  assert.equal(f.el('existingImportDlg').open, true);
  assert.equal(storeUI.existingScan.selected.size, 1);
  assert.equal(storeUI.existingScan.selected.has('imp_0000000000000001'), true);
  assert.equal(f.el('existingImportGo').disabled, false);
  assert.match(f.el('existingImportSkippedSummary').textContent, /\(2\)/);

  // Cancel leaves library untouched
  storeUI.closeExistingImport();
  assert.equal(f.el('existingImportDlg').open, false);
  assert.equal(storeUI.importedApps.length, 0);

  // Re-open and confirm import
  await storeUI.openExistingImport();
  await storeUI.confirmExistingImport();
  assert.equal(f.el('existingImportDlg').open, false);
  assert.equal(storeUI.importedApps.length, 1);
  assert.match(f.el('andApps').innerHTML, /External VR Player/);
  assert.match(f.el('libSummary').textContent, /1 imported/);

  // Filter by Imported chip
  storeUI.libState.filter = 'imported';
  storeUI.renderLibrary();
  assert.equal(f.el('libFilterLabel').textContent, 'Imported');
  assert.match(f.el('andApps').innerHTML, /External VR Player/);

  // Search filter
  storeUI.libState.q = 'nonexistent';
  storeUI.renderLibrary();
  assert.match(f.el('andApps').innerHTML, /Nothing matches/);
});

test('failed and empty rescans clear the previous selection and guidance', async () => {
  const { f, storeUI } = setup(async () => ({
    scan_token: 'first', candidates: [{ id: 'one', name: 'Player', recommended: true }],
  }));
  await storeUI.openExistingImport();
  assert.equal(f.el('existingImportGo').disabled, false);

  f.context.api = async () => { throw new Error('Disconnected'); };
  await storeUI.scanExistingApps();
  assert.match(f.el('existingImportError').textContent, /Disconnected/);
  assert.match(f.el('existingImportStatus').textContent, /Rescan/);
  assert.equal(f.el('existingImportSelectionNote').textContent, '');
  assert.equal(f.el('existingImportGo').disabled, true);
  assert.equal(f.el('existingImportList').innerHTML, '');

  f.context.api = async () => ({ scan_token: 'second', candidates: [] });
  await storeUI.scanExistingApps();
  assert.equal(f.el('existingImportError').hidden, true);
  assert.match(f.el('existingImportStatus').textContent, /0 ready/);
  assert.equal(f.el('existingImportSelectionNote').textContent, '');
  assert.equal(f.el('existingImportGo').disabled, true);
});

test('headset switch mid-scan discards stale discovery results and closes modal', async () => {
  const pending = deferred();
  const { f, storeUI } = setup(async (path, body) => {
    if (path === '/api/imported' && body?.action === 'scan') return pending.promise;
    return { apps: [], imported: [] };
  });

  const scanPromise = storeUI.openExistingImport();
  assert.equal(f.el('existingImportDlg').open, true);
  assert.equal(storeUI.existingScan.busy, true);

  // Simulate switching headsets while scan is still in flight
  f.shared.devGen++;
  storeUI.clearOnSwitch();
  assert.equal(f.el('existingImportDlg').open, false);

  pending.resolve({
    scan_token: 'stale-tok',
    candidates: [{ id: 'imp_1111111111111111', name: 'Old Headset App', recommended: true }],
  });
  await scanPromise;
  assert.equal(storeUI.existingScan.token, null);
  assert.equal(storeUI.importedApps.length, 0);
});

test('imported details modal hides Open for wrong_account/stale items and respects remove confirmation cancel', async () => {
  let removed = 0;
  let confirmAnswer = false;
  const { f, storeUI } = setup(async (path, body) => {
    if (path === '/api/imported' && body?.action === 'remove') {
      removed++;
      return { message: 'Removed reference only.' };
    }
    return { apps: [], imported: [] };
  }, () => confirmAnswer);

  storeUI.importedApps = [{
    id: 'imp_aaaaaaaaaaaaaaaa',
    kind: 'shortcut',
    category: 'shortcut',
    name: 'Other Account Shortcut',
    source_label: 'Steam non-Steam shortcut',
    launcher: { method: 'steam_shortcut', appid: 3200000099, steam_account: '111111' },
    steam_account: '111111',
    status: 'wrong_account',
    status_label: 'Different Steam account',
    status_detail: 'Belongs to Steam account #111111.',
    launch_supported: false,
    notes: [],
  }];
  storeUI.renderLibrary();
  assert.doesNotMatch(f.el('andApps').innerHTML, /data-imp="launch"/);

  storeUI.openInstalledImported('imp_aaaaaaaaaaaaaaaa');
  assert.equal(f.el('installedDetail').open, true);
  assert.match(f.el('installedDetailBody').innerHTML, /Different Steam account/);
  assert.doesNotMatch(f.el('installedDetailBody').innerHTML, /data-imp="launch"/);
  assert.match(f.el('installedDetailBody').innerHTML, /Remove reference/);

  // Cancelling remove confirmation does not call backend or drop item
  const removeBtn = {
    dataset: { imp: 'remove', impId: 'imp_aaaaaaaaaaaaaaaa', name: 'Other Account Shortcut' },
    disabled: false,
    textContent: 'Remove reference…',
    closest(sel) { return sel === '[data-imp]' ? this : null; },
  };
  await f.listeners['body-click']({ target: removeBtn });
  assert.equal(removed, 0);
  assert.equal(storeUI.importedApps.length, 1);

  // Confirming remove calls /api/imported remove and removes reference from UI
  confirmAnswer = true;
  await f.listeners['body-click']({ target: removeBtn });
  assert.equal(removed, 1);
  assert.equal(storeUI.importedApps.length, 0);
  assert.equal(f.el('installedDetail').open, false);
});

test('direct #sideloaded open loads /api/imported without breaking Android, avoids duplicates after #apps, and guards headset switch', async () => {
  const apiCalls = [];
  const heroic = {
    id: 'imp_bbbbbbbbbbbbbbbb',
    kind: 'shortcut',
    category: 'shortcut',
    name: 'Heroic Games',
    source_label: 'Steam non-Steam shortcut',
    launcher: { method: 'steam_shortcut', appid: 3200000103, steam_account: '111111' },
    steam_account: '111111',
    status: 'ready',
    status_label: 'Ready to open',
    status_detail: 'Opens via existing Steam shortcut.',
    launch_supported: true,
    notes: [],
  };

  let importedResponse = () => Promise.resolve({ items: [heroic], target: { key: 'headset:aaa' } });
  const { f, storeUI } = setup(async (path, body) => {
    apiCalls.push([path, body]);
    if (path === '/api/imported' && !body) return importedResponse();
    if (path === '/api/android' && !body) {
      return { apps: [{ package: 'org.fc.app', label: 'FC App', vr: false, running: false }], imported: [heroic] };
    }
    return { items: [] };
  });
  f.context.loadAndroid = () => storeUI.loadAndroid();
  f.context.loadImported = () => storeUI.loadImported();
  f.el('andApps').innerHTML = '<div class="sub">Loading…</div>';

  // 1. Direct open #sideloaded loads /api/imported (not /api/android) and renders #importedShortcutsList
  f.navigate('#sideloaded');
  await new Promise(r => setImmediate(r));
  assert.equal(apiCalls.filter(([p]) => p === '/api/imported').length, 1);
  assert.equal(apiCalls.filter(([p]) => p === '/api/android').length, 0);
  assert.equal(f.el('importedShortcutsList').hidden, false);
  assert.match(f.el('importedShortcutsList').innerHTML, /Heroic Games/);
  // Android tab remains dirty and #andApps placeholder untouched until Apps is visited
  assert.equal(f.connUI.tabDirty.android, true);
  assert.equal(f.el('andApps').innerHTML, '<div class="sub">Loading…</div>');

  // 2. Visiting #apps loads /api/android; returning to #sideloaded does NOT trigger a duplicate /api/imported read
  apiCalls.length = 0;
  f.navigate('#apps');
  await new Promise(r => setImmediate(r));
  assert.equal(apiCalls.filter(([p]) => p === '/api/android').length, 1);
  assert.equal(f.connUI.tabDirty.android, false);
  assert.equal(f.connUI.tabDirty.imported, false);
  assert.match(f.el('andApps').innerHTML, /FC App/);
  assert.match(f.el('andApps').innerHTML, /Heroic Games/);

  apiCalls.length = 0;
  f.navigate('#sideloaded');
  await new Promise(r => setImmediate(r));
  assert.equal(apiCalls.filter(([p]) => p === '/api/imported').length, 0);
  assert.equal(f.el('importedShortcutsList').hidden, false);
  assert.match(f.el('importedShortcutsList').innerHTML, /Heroic Games/);

  // 3. Stale /api/imported response across headset switch is discarded and new headset reloads cleanly
  const stalePending = deferred();
  importedResponse = () => stalePending.promise;
  f.connUI.markTabsDirty();
  f.connUI.loadActiveTab();
  // Switch headset while previous /api/imported is still in flight
  f.shared.devGen++;
  storeUI.clearOnSwitch();
  assert.equal(f.el('importedShortcutsList').hidden, true);
  assert.equal(storeUI.importedApps.length, 0);

  // Resolve stale Headset A response after switch -> must NOT leak into Headset B!
  stalePending.resolve({ items: [heroic], target: { key: 'headset:aaa' } });
  await new Promise(r => setImmediate(r));
  assert.equal(storeUI.importedApps.length, 0);
  assert.equal(f.el('importedShortcutsList').hidden, true);

  // Now Headset B loads with empty imports, then switch back to Headset A restores Heroic Games
  importedResponse = () => Promise.resolve({ items: [], target: { key: 'headset:bbb' } });
  f.connUI.reloadAll();
  await new Promise(r => setImmediate(r));
  assert.equal(f.el('importedShortcutsList').hidden, true);

  f.shared.devGen++;
  storeUI.clearOnSwitch();
  importedResponse = () => Promise.resolve({ items: [heroic], target: { key: 'headset:aaa' } });
  f.connUI.reloadAll();
  await new Promise(r => setImmediate(r));
  assert.equal(f.el('importedShortcutsList').hidden, false);
  assert.match(f.el('importedShortcutsList').innerHTML, /Heroic Games/);
});

test('simultaneous A+B account saves render distinct account labels, guard Open, and remove independently', async () => {
  const removedIds = [];
  const { f, storeUI } = setup(async (path, body) => {
    if (path === '/api/imported' && body?.action === 'remove') {
      removedIds.push(body.id);
      return { message: 'Removed reference only.' };
    }
    return { apps: [], imported: [] };
  });

  storeUI.importedApps = [
    {
      id: 'imp_1111111111111111',
      kind: 'flatpak',
      category: 'flatpak',
      name: 'Firefox',
      source_label: 'Flatpak (user)',
      flatpak_id: 'org.mozilla.firefox',
      launcher: { method: 'steam_shortcut', appid: 3200000104, steam_account: '111111' },
      steam_account: '111111',
      status: 'wrong_account',
      status_label: 'Different Steam account',
      status_detail: 'Belongs to Steam account #111111.',
      launch_supported: false,
      notes: [],
    },
    {
      id: 'imp_2222222222222222',
      kind: 'flatpak',
      category: 'flatpak',
      name: 'Firefox',
      source_label: 'Flatpak (user)',
      flatpak_id: 'org.mozilla.firefox',
      launcher: { method: 'steam_shortcut', appid: 3200000222, steam_account: '222222' },
      steam_account: '222222',
      status: 'ready',
      status_label: 'Ready to open',
      status_detail: 'Opens via existing Steam shortcut.',
      launch_supported: true,
      notes: [],
    },
    {
      id: 'imp_3333333333333333',
      kind: 'devkit',
      category: 'devkit',
      name: 'Valve Client Build',
      source_label: 'External Devkit game',
      devkit_id: 'ValveClientBuild',
      launcher: { method: 'devkit', devkit_id: 'ValveClientBuild', appid: 3200000105, steam_account: '111111' },
      steam_account: '111111',
      status: 'wrong_account',
      status_label: 'Different Steam account',
      status_detail: 'Belongs to Steam account #111111.',
      launch_supported: false,
      notes: [],
    },
    {
      id: 'imp_4444444444444444',
      kind: 'devkit',
      category: 'devkit',
      name: 'Valve Client Build',
      source_label: 'External Devkit game',
      devkit_id: 'ValveClientBuild',
      launcher: { method: 'devkit', devkit_id: 'ValveClientBuild', appid: 3200000223, steam_account: '222222' },
      steam_account: '222222',
      status: 'ready',
      status_label: 'Ready to open',
      status_detail: 'Opens via existing Steam Devkit game ID.',
      launch_supported: true,
      notes: [],
    },
  ];
  storeUI.renderLibrary();

  const libHtml = f.el('andApps').innerHTML;
  assert.match(libHtml, /Account #111111/);
  assert.match(libHtml, /Account #222222/);
  // Open button rendered ONLY for account 222222's ready items, never for account 111111's wrong_account items
  assert.match(libHtml, /data-imp="launch" data-imp-id="imp_2222222222222222"/);
  assert.match(libHtml, /data-imp="launch" data-imp-id="imp_4444444444444444"/);
  assert.doesNotMatch(libHtml, /data-imp="launch" data-imp-id="imp_1111111111111111"/);
  assert.doesNotMatch(libHtml, /data-imp="launch" data-imp-id="imp_3333333333333333"/);

  const sideHtml = f.el('importedShortcutsList').innerHTML;
  assert.match(sideHtml, /Account #111111/);
  assert.match(sideHtml, /Account #222222/);

  // Removing account 111111's Firefox leaves account 222222's Firefox intact
  const removeBtn = {
    dataset: { imp: 'remove', impId: 'imp_1111111111111111', name: 'Firefox' },
    disabled: false,
    textContent: 'Remove reference…',
    closest(sel) { return sel === '[data-imp]' ? this : null; },
  };
  await f.listeners['body-click']({ target: removeBtn });
  assert.deepEqual(removedIds, ['imp_1111111111111111']);
  assert.equal(storeUI.importedApps.some(x => x.id === 'imp_1111111111111111'), false);
  assert.equal(storeUI.importedApps.some(x => x.id === 'imp_2222222222222222'), true);
});

test('imported native app: checks on request, updates only what was confirmed, and keeps a typed link', async () => {
  const base = { id: 'imp_dddddddddddddddd', kind: 'shortcut', category: 'shortcut', name: 'FramePlayerX', status: 'ready',
    launcher: { method: 'steam_shortcut', appid: 3200000301, target: '~/frameplayerx/frameplayerx.sh' }, launch_supported: true };
  const calls = [], prompts = [];
  let accept = false;
  const headset_id = '1234567890abcdef';
  const found = { token: 'plan', current: '1.0.0', available: 'v1.1.0', folder: '~/frameplayerx', host: 'github.com',
    publisher_name: 'FramePlayerX', source: 'https://example.org/fpx.json', file: 'player.zip',
    size: 81209110, backup: '~/frameplayerx.frame-control-backup', message: 'FramePlayerX v1.1.0 is available' };
  let check = async () => found;
  const { f, storeUI } = setup(async (path, body) => {
    if (!body) return { items: [{ ...base, update: null }], target: { headset_id } };
    calls.push(body);
    return body.action === 'check-release' ? check() : { message: 'Updated' };
  }, message => { prompts.push(message); return accept; });
  const body = () => f.el('installedDetailBody').innerHTML;
  const click = () => f.listeners['body-click']({ target: {
    dataset: { imp: 'update', impId: base.id, name: base.name },
    closest(sel) { return sel === '[data-imp]' ? this : null; },
  } });

  await storeUI.loadImported();
  storeUI.openInstalledImported(base.id);
  assert.doesNotMatch(body(), /data-imp="update"/);

  storeUI.importedApps = [{ ...base, update: { link: 'https://example.org/fpx.json', builtin: true } }];
  storeUI.openInstalledImported(base.id);
  assert.match(body(), /Check for updates/);
  assert.doesNotMatch(body(), /importedUpdateLink/);
  assert.equal(calls.length, 0);
  await click();
  assert.deepEqual(calls.map(b => b.action), ['check-release']);
  assert.equal('link' in calls[0], false);
  for (const part of [/1\.0\.0/, /v1\.1\.0/, /github\.com \(81 MB\)/, /~\/frameplayerx\n/, /frame-control-backup/]) assert.match(prompts[0], part);
  accept = true;
  await click();
  assert.deepEqual(calls.at(-1), { action: 'apply-release', id: base.id, headset_id, token: 'plan' });

  check = async () => ({ message: 'FramePlayerX 1.1.0 is up to date' });
  await click();
  assert.equal(prompts.length, 2);

  // A link typed for another app survives the details being drawn again.
  storeUI.importedApps = [{ ...base, update: { link: '', builtin: false } }];
  storeUI.openInstalledImported(base.id);
  assert.match(body(), /importedUpdateLink/);
  f.el('importedUpdateLink').value = ' https://example.org/"moon".json ';
  await click();
  assert.equal(calls.at(-1).link, 'https://example.org/"moon".json');
  assert.match(body(), /value="https:\/\/example\.org\/&quot;moon&quot;\.json"/);

  // The headset was switched while the check ran: nothing to confirm.
  const pending = deferred();
  check = () => pending.promise;
  const waiting = click();
  f.shared.devGen++;
  pending.resolve(found);
  await waiting;
  assert.equal(prompts.length, 2);
  assert.equal(calls.filter(b => b.action === 'apply-release').length, 1);
});

async function moonDetails(check, { mobile = false, apply, android, refresh, importResult, list } = {}) {
  let headset = '1234567890abcdef';
  let item = { id: 'imp_aaaaaaaaaaaaaaaa', name: 'Moon', kind: 'shortcut', category: 'shortcut', status: 'ready',
    update_revision: '1'.repeat(32),
    launcher: { method: 'steam_shortcut', appid: 3200000302, target: '~/Moon/run.sh' }, launch_supported: true,
    update: { builtin: false, link: 'https://apps.example.org/moon.json' } };
  const replaceSaved = (revision, link, { requestId, status = 'ready', name = item.name } = {}) => {
    item = { ...item, name, update_revision: revision, update_request_id: requestId, status,
      update: status === 'ready' ? { builtin: false, link } : null };
  };
  const snapshotItem = () => ({ ...item, update: item.update && { ...item.update } });
  const sun = { ...item, id: 'imp_bbbbbbbbbbbbbbbb', name: 'Sun',
    launcher: { ...item.launcher, appid: 3200000303, target: '~/Sun/run.sh' },
    update: { builtin: false, link: 'https://apps.example.org/sun.json' } };
  let sunImported = !!refresh;
  const calls = [], prompts = [];
  const { f, storeUI } = setup(async (path, body) => {
    if (path === '/api/android' && android) {
      return android({ apps: [], imported: [snapshotItem()],
        imported_meta: { target: { headset_id: headset } } });
    }
    if (!body || body.action === 'refresh' || body.action === 'import') {
      const items = [snapshotItem()];
      if (body?.action === 'import') sunImported = true;
      if (sunImported) items.push({ ...sun, update: { ...sun.update } });
      const snapshot = { items, target: { headset_id: headset } };
      if (!body && list) return list(snapshot);
      if (body?.action === 'import' && importResult) return importResult(snapshot);
      return body?.action === 'refresh' && refresh ? refresh(snapshot) : snapshot;
    }
    calls.push(body);
    if (body.action === 'apply-release' && apply) return apply();
    return body.action === 'check-release' ? check() : { message: 'Done' };
  }, message => { prompts.push(message); return true; });
  f.context.document.body.classList = f.el('body').classList;
  f.context.document.body.classList.toggle('mobile', mobile);
  const open = async () => {
    await storeUI.loadImported();
    storeUI.openInstalledImported(item.id);
  };
  await open();
  const field = f.el('importedUpdateLink');
  field.value = item.update.link;
  const edit = value => {
    field.value = value;
    const event = { target: field };
    field.oninput?.(event);
  };
  const click = (imp, target = item) => f.listeners['body-click']({ target: {
    dataset: { imp, impId: target.id, name: target.name },
    closest(sel) { return sel === '[data-imp]' ? this : null; },
  } });
  const html = () => f.el('installedDetailBody').innerHTML;
  const checkRedrawn = async (value, revision) => {
    // The fixture keeps its input object when innerHTML changes. Simulate
    // the browser creating the new input from the rendered value, without typing.
    const rendered = html().match(/id="importedUpdateLink"[^>]*value="([^"]*)"/);
    assert.ok(rendered);
    field.value = rendered[1];
    const count = calls.length;
    await click('update');
    assert.equal(calls.length, count + 1);
    const last = calls.at(-1);
    assert.deepEqual([rendered[1], last.action, last.link, last.update_revision], [value, 'check-release', value, revision]);
  };
  const refreshSunThenOpenMoon = () => {
    storeUI.openInstalledImported(sun.id);
    const waiting = click('refresh', sun);
    f.el('installedDetail').close();
    storeUI.openInstalledImported(item.id);
    return waiting;
  };
  const switchDevice = async id => {
    f.shared.devGen++;
    storeUI.clearOnSwitch();
    headset = id;
    await open();
  };
  const changeRoute = () => {
    // Changing only the address invalidates API responses without clearing the store.
    const device = { id: 'unit-a', name: 'Frame' };
    const previous = { phase: 'connected', device, route_generation: 1, devices_rev: 1, now: 0 };
    Object.assign(f.connUI.link, { s: previous, phase: previous.phase, device: device.id, rev: 1 });
    const generation = f.shared.devGen;
    f.connUI.onConnection({ ...previous, phase: 'connecting', route_generation: 2 });
    assert.equal(f.shared.devGen, generation + 1);
  };
  const importSun = async () => {
    storeUI.existingScan.token = 'scan';
    storeUI.existingScan.selected.add(sun.id);
    await storeUI.confirmExistingImport();
    assert.ok(storeUI.importedApps.some(x => x.id === sun.id));
  };
  const restore = () => f.el('restoreImportedLink').onclick();
  return { open, edit, click, calls, prompts, headset, replaceSaved, html, checkRedrawn, restore, storeUI,
    refreshSunThenOpenMoon, switchDevice, changeRoute, importSun, f };
}

test('native check and apply identify the headset displayed in details', async () => {
  const page = await moonDetails(() => ({ token: 'plan', current: '1.0.0', available: '2.0.0',
    folder: '~/Moon', backup: '~/Moon.frame-control-backup', host: 'github.com' }));
  await page.click('update');
  assert.deepEqual(page.calls.map(b => [b.action, b.headset_id]),
    [['check-release', page.headset], ['apply-release', page.headset]]);
});

test('native confirmation identifies the checked publisher link and archive', async () => {
  const page = await moonDetails(() => ({ token: 'plan', current: '1.0.0', available: '2.0.0', publisher_name: 'Moon',
    folder: '~/Moon', backup: '~/Moon.frame-control-backup', host: 'github.com',
    source: 'https://apps.example.org/moon.json', file: 'moon-aarch64.zip' }));
  await page.click('update');
  assert.match(page.prompts[0], /Moon/);
  assert.ok(page.prompts[0].includes(page.headset));
  assert.match(page.prompts[0], /apps\.example\.org\/moon\.json/);
  assert.match(page.prompts[0], /moon-aarch64\.zip/);
});

test('refresh preserves a publisher link edited before the first check', async () => {
  const page = await moonDetails();
  page.edit('https://apps.example.org/new.json');
  await page.click('refresh');
  assert.match(page.html(), /value="https:\/\/apps\.example\.org\/new\.json"/);
});

test('a second check uses the revision returned when the publisher was saved', async () => {
  const saved = '2'.repeat(32);
  const page = await moonDetails(() => ({ message: 'Up to date', update_revision: saved }));
  page.edit('https://apps.example.org/new.json');
  await page.click('update');
  await page.click('update');
  assert.deepEqual(page.calls.map(b => b.update_revision), ['1'.repeat(32), saved]);
});

test('refresh after a different window saves a publisher discards the old submitted link', async () => {
  const page = await moonDetails(() => ({ message: 'Up to date', update_revision: '1'.repeat(32) }));
  await page.click('update');
  page.replaceSaved('2'.repeat(32), 'https://apps.example.org/new.json');
  await page.click('refresh');
  assert.match(page.html(), /value="https:\/\/apps\.example\.org\/new\.json"/);
  assert.doesNotMatch(page.html(), /moon\.json/);
});

test('refresh after a same-ID reimport in another window drops the old draft', async () => {
  const page = await moonDetails();
  page.edit('https://apps.example.org/draft.json');
  page.replaceSaved('3'.repeat(32), '');
  await page.click('refresh');
  assert.match(page.html(), /id="importedUpdateLink"[^>]*value=""/);
});

test('finishing an earlier check preserves the latest edit', async () => {
  const pending = deferred();
  const page = await moonDetails(() => pending.promise);
  const waiting = page.click('update');
  page.edit('');
  pending.resolve({ token: 'stale', available: '2.0.0', update_revision: '2'.repeat(32) });
  await waiting;
  assert.equal(page.prompts.length, 0);
  assert.match(page.html(), /id="importedUpdateLink"[^>]*value=""/);
});

for (const value of ['https://apps.example.org/next.json', '']) {
  test('publisher field ' + (value ? 'edited' : 'cleared') + ' during apply survives job completion', async () => {
    const started = deferred(), job = deferred();
    const source = 'https://apps.example.org/saved.json', revision = '2'.repeat(32);
    let checked = false;
    const page = await moonDetails(() => {
      if (checked) return { message: 'Up to date', update_revision: revision };
      checked = true;
      return { token: 'plan', source, update_revision: revision, available: '2.0.0',
        folder: '~/Moon', backup: '~/Moon.frame-control-backup', host: 'github.com' };
    }, { apply: () => { started.resolve(); return job.promise; } });
    page.edit(source);
    const waiting = page.click('update');
    await started.promise;
    page.edit(value);
    job.resolve({ message: 'Updated' });
    await waiting;
    assert.deepEqual(page.calls.map(b => b.action), ['check-release', 'apply-release']);
    await page.checkRedrawn(value, revision);
  });
}

test('a delayed status refresh cannot switch details back after navigation', async () => {
  const pending = deferred();
  const page = await moonDetails(undefined, { refresh: async snapshot => {
    await pending.promise;
    snapshot.items[1].status = 'missing';
    return snapshot;
  } });
  const waiting = page.refreshSunThenOpenMoon();
  pending.resolve();
  await waiting;
  assert.equal(page.storeUI.importedApps.find(x => x.name === 'Sun').status, 'missing');
  assert.match(page.html(), /id="installedTitle">Moon</);
});

async function applyAfterUnchangedRefresh() {
  const refresh = deferred(), started = deferred(), job = deferred();
  const source = 'https://apps.example.org/saved.json', revision = '2'.repeat(32);
  let checked = false;
  const page = await moonDetails(() => {
    if (checked) return { message: 'Up to date' };
    checked = true;
    return { token: 'plan', source, update_revision: revision, available: '2.0.0',
      folder: '~/Moon', backup: '~/Moon.frame-control-backup', host: 'github.com' };
  }, {
    refresh: async snapshot => { await refresh.promise; return snapshot; },
    apply: () => { started.resolve(); return job.promise; },
  });
  const waiting = page.refreshSunThenOpenMoon();
  refresh.resolve();
  await waiting;
  assert.match(page.html(), /id="installedTitle">Moon</);
  page.edit(source);
  const installing = page.click('update');
  await started.promise;
  assert.equal(page.calls[0].update_revision, '1'.repeat(32));
  page.replaceSaved(revision, source);
  const finish = async () => {
    job.resolve({ message: 'Updated' });
    await installing;
    assert.deepEqual(page.calls.map(b => b.action), ['check-release', 'apply-release']);
  };
  return { page, revision, finish };
}

for (const value of ['https://apps.example.org/next.json', '']) {
  test('an unchanged refresh before Check preserves a later ' + (value ? 'edit' : 'clear') + ' during Apply', async () => {
    const { page, revision, finish } = await applyAfterUnchangedRefresh();
    page.edit(value);
    await finish();
    const displayed = page.html().match(/id="importedUpdateLink"[^>]*value="([^"]*)"/)[1];
    await page.storeUI.loadImported();
    await page.checkRedrawn(value, revision);
    assert.equal(displayed, value);
  });
}

test('a genuinely newer publisher revision replaces the draft after the job', async () => {
  const { page, finish } = await applyAfterUnchangedRefresh();
  page.edit('https://apps.example.org/next.json');
  await finish();
  const link = 'https://apps.example.org/external.json', revision = '3'.repeat(32);
  page.replaceSaved(revision, link);
  await page.storeUI.loadImported();
  await page.checkRedrawn(link, revision);
});

test('navigating to Sun during Apply keeps each publisher draft with its app', async () => {
  const { page, revision, finish } = await applyAfterUnchangedRefresh();
  const sun = page.storeUI.importedApps.find(x => x.name === 'Sun');
  const moonLink = 'https://apps.example.org/next.json';
  page.edit(moonLink);
  page.storeUI.openInstalledImported(sun.id);
  page.edit('https://apps.example.org/sun-next.json');
  await finish();
  assert.equal(page.storeUI.installedImportedId, sun.id);
  await page.storeUI.loadImported();
  assert.match(page.html(), /value="https:\/\/apps\.example\.org\/sun-next\.json"/);
  await page.open();
  await page.checkRedrawn(moonLink, revision);
});

test('switching headsets during Apply does not carry over a draft for the same ID and revision', async () => {
  const { page, revision, finish } = await applyAfterUnchangedRefresh();
  page.edit('https://apps.example.org/next.json');
  const link = 'https://apps.example.org/other.json', headset = 'fedcba0987654321';
  page.replaceSaved(revision, link);
  await page.switchDevice(headset);
  await finish();
  await page.checkRedrawn(link, revision);
  assert.equal(page.calls.at(-1).headset_id, headset);
});

async function listBeforeCheckReply(loader, edit, { external, device, offer = true } = {}) {
  const source = 'https://apps.example.org/saved.json', revision = '2'.repeat(32);
  const check = deferred(), refresh = deferred();
  let first = true;
  const page = await moonDetails(() => {
    if (!first) return { message: 'Up to date' };
    first = false;
    return check.promise;
  }, {
    android: snapshot => snapshot,
    refresh: loader === 'refresh' ? async snapshot => {
      await refresh.promise;
      snapshot.items[0].update_revision = revision;
      snapshot.items[0].update.link = source;
      return snapshot;
    } : undefined,
  });
  const refreshing = loader === 'refresh' && page.refreshSunThenOpenMoon();
  page.edit(source);
  const checking = page.click('update');
  assert.equal(page.calls[0].link, source);
  assert.equal(page.calls[0].update_revision, '1'.repeat(32));
  if (edit !== undefined) page.edit(edit);
  page.replaceSaved(revision, source);
  if (loader === 'refresh') {
    refresh.resolve();
    await refreshing;
  } else if (loader === 'import') await page.importSun();
  else if (loader === 'android') await page.storeUI.loadAndroid();
  else await page.storeUI.loadImported();
  assert.equal(page.storeUI.importedApps.find(x => x.name === 'Moon').update_revision, revision);
  if (external) {
    page.replaceSaved('3'.repeat(32), external);
    await page.storeUI.loadImported();
  }
  if (device) await page.switchDevice(device);
  check.resolve(offer ? { token: 'plan', source, update_revision: revision, available: '2.0.0',
    folder: '~/Moon', backup: '~/Moon.frame-control-backup', host: 'github.com' }
    : { message: 'Up to date', update_revision: revision });
  await checking;
  return page;
}

for (const loader of ['imported', 'android', 'refresh', 'import']) {
  for (const value of ['https://apps.example.org/next.json', '']) {
    test(loader + ' sees Check’s own save before its reply and preserves a later ' + (value ? 'edit' : 'clear'), async () => {
      const page = await listBeforeCheckReply(loader, value);
      assert.equal(page.prompts.length, 0);
      assert.deepEqual(page.calls.map(b => b.action), ['check-release']);
      const displayed = page.html().match(/id="importedUpdateLink"[^>]*value="([^"]*)"/)[1];
      await page.storeUI.loadImported();
      await page.checkRedrawn(value, '2'.repeat(32));
      assert.equal(displayed, value);
    });
  }
}

test('an up-to-date reply retains the edit when a list already observed the save', async () => {
  const next = 'https://apps.example.org/next.json';
  const page = await listBeforeCheckReply('imported', next, { offer: false });
  await page.checkRedrawn(next, '2'.repeat(32));
});

test('an unedited offer is still confirmable when a list already observed the save', async () => {
  const page = await listBeforeCheckReply('android');
  assert.equal(page.prompts.length, 1);
  assert.deepEqual(page.calls.map(b => b.action), ['check-release', 'apply-release']);
  assert.equal(page.calls[1].token, 'plan');
});

test('an external revision during Check wins even when it names the same publisher', async () => {
  const external = 'https://apps.example.org/saved.json';
  const page = await listBeforeCheckReply('imported', 'https://apps.example.org/next.json', { external });
  assert.equal(page.prompts.length, 0);
  await page.checkRedrawn(external, '3'.repeat(32));
});

test('a Check reply cannot carry a draft or offer to another headset with the same revision', async () => {
  const device = 'fedcba0987654321';
  const page = await listBeforeCheckReply('android', 'https://apps.example.org/next.json', { device });
  assert.equal(page.prompts.length, 0);
  await page.checkRedrawn('https://apps.example.org/saved.json', '2'.repeat(32));
  assert.equal(page.calls.at(-1).headset_id, device);
});

async function heldPublisherCheck(value, { retry, ...options } = {}) {
  const source = 'https://apps.example.org/saved.json', revision = '2'.repeat(32);
  const reply = deferred();
  let first = true;
  const page = await moonDetails(() => {
    if (!first) return retry ? retry() : { message: 'Up to date' };
    first = false;
    // Production act() reports a failed fetch and returns undefined.
    return reply.promise.catch(() => undefined);
  }, options);
  page.edit(source);
  const checking = page.click('update');
  const request = page.calls[0];
  assert.equal(request.link, source);
  if (value !== undefined) page.edit(value);
  const finish = async ({ lost = false, offer = true } = {}) => {
    if (lost) reply.reject(new Error('Connection lost'));
    else reply.resolve({ source, update_revision: revision, ...(offer ? { token: 'plan' } : {}) });
    await checking;
    assert.equal(page.prompts.length, 0);
    assert.deepEqual(page.calls.map(b => b.action), ['check-release']);
  };
  return { page, source, revision, finish, requestId: request.update_request_id };
}

for (const value of ['https://apps.example.org/next.json', '']) {
  const change = value ? 'edit' : 'clear';
  for (const missing of ['wrong_account', 'imported_error']) {
    test('a successful Check during ' + missing + ' keeps the later ' + change + ' without offering the ZIP', async () => {
      const { page, source, revision, finish } = await heldPublisherCheck(value, {
        android: () => ({ apps: [], imported: [], imported_meta: { target: null }, imported_error: 'Disconnected' }),
      });
      if (missing === 'wrong_account') {
        page.replaceSaved(revision, source, { status: missing });
        await page.storeUI.loadImported();
        assert.equal(page.storeUI.importedApps[0].update, null);
      } else {
        await page.storeUI.loadAndroid();
        assert.equal(page.storeUI.importedApps.length, 0);
      }
      await finish();
      page.replaceSaved(revision, source);
      await page.open();
      await page.checkRedrawn(value, revision);
    });
  }

  for (const order of ['before', 'after']) {
    test('list arriving ' + order + ' a dropped Check reply recovers the later ' + change, async () => {
      const { page, source, revision, finish, requestId } = await heldPublisherCheck(value);
      page.replaceSaved(revision, source, { requestId });
      if (order === 'before') await page.storeUI.loadImported();
      await finish({ lost: true });
      await page.open();
      await page.checkRedrawn(value, revision);
      assert.ok(requestId);
      assert.notEqual(page.calls.at(-1).update_request_id, requestId);
    });
  }

  test('a missing receipt keeps the later ' + change + ' available for explicit recovery only', async () => {
    const { page, source, revision, finish } = await heldPublisherCheck(value);
    await finish({ lost: true });
    page.replaceSaved(revision, source);
    await page.open();
    assert.match(page.html(), /id="restoreImportedLink"/);
    assert.ok(page.html().includes('value="' + source + '"'));
    page.restore();
    assert.equal(page.calls.length, 1);
    assert.equal(page.prompts.length, 0);
    await page.open();
    assert.doesNotMatch(page.html(), /id="restoreImportedLink"/);
    await page.checkRedrawn(value, revision);
  });

  for (const order of ['before', 'after', 'while waiting for']) {
    test('Android sees a save ' + order + ' the Check reply and a late import cannot erase the ' + change, async () => {
      const android = deferred(), importing = deferred(), reply = deferred();
      const source = 'https://apps.example.org/saved.json', revision = '2'.repeat(32);
      let first = true;
      const page = await moonDetails(() => {
        if (!first) return { message: 'Up to date' };
        first = false;
        return reply.promise;
      }, {
        android: () => android.promise,
        importResult: async snapshot => { await importing.promise; return snapshot; },
      });
      const loading = page.storeUI.loadAndroid();
      const adding = page.importSun();
      page.storeUI.closeExistingImport();
      const moon = page.storeUI.importedApps[0];
      page.storeUI.openInstalledImported(moon.id);
      page.edit(source);
      const checking = page.click('update');
      page.edit(value);
      const requestId = page.calls[0].update_request_id;
      page.replaceSaved(revision, source, { requestId });
      const deliverList = async () => {
        android.resolve({ apps: [], imported_meta: { target: { headset_id: page.headset } }, imported: [
          { ...moon, update_revision: revision, update_request_id: requestId, update: { builtin: false, link: source } },
          { id: 'imp_bbbbbbbbbbbbbbbb', name: 'Sun', category: 'shortcut', status: 'ready' },
        ] });
        await loading;
      };
      if (order !== 'after') await deliverList();
      if (order !== 'while waiting for') {
        reply.resolve({ token: 'plan', source, update_revision: revision });
        await checking;
      }
      if (order === 'after') await deliverList();
      importing.resolve();
      await adding;
      if (order === 'while waiting for') {
        reply.resolve(undefined); // The reply was lost after both lists arrived.
        await checking;
      }
      assert.equal(page.prompts.length, 0);
      assert.deepEqual(page.calls.map(b => b.action), ['check-release']);
      page.storeUI.openInstalledImported(moon.id);
      await page.checkRedrawn(value, revision);
      await page.open();
      await page.checkRedrawn(value, revision);
    });
  }
}

test('a replacement reference displays its own publisher while the old Check is pending', async () => {
  const { page, finish } = await heldPublisherCheck('https://apps.example.org/old-draft.json');
  const replacement = 'https://apps.example.org/newapp.json';
  page.replaceSaved('3'.repeat(32), replacement, { name: 'Moon Reloaded' });
  await page.storeUI.loadImported();
  const pending = page.html();
  await finish();
  assert.match(pending, /id="installedTitle">Moon Reloaded</);
  assert.ok(pending.includes('value="' + replacement + '"'));
  await page.checkRedrawn(replacement, '3'.repeat(32));
});

function assertActionsReady(page) {
  assert.equal(page.storeUI.importedPending.size, 0);
  const buttons = page.html().match(/<button [^>]*data-imp="[^"]+"[^>]*>/g);
  assert.equal(buttons.length, 4);
  for (const button of buttons) assert.doesNotMatch(button, /disabled|aria-busy/);
}

for (const value of ['https://apps.example.org/next.json', '']) {
  const change = value ? 'edit' : 'clear';
  for (const lost of [false, true]) {
    test('a ' + (lost ? 'lost' : 'successful') + ' old Check preserves the ' + change + ' made on a reimport', async () => {
      const { page, finish } = await heldPublisherCheck();
      const revision = '3'.repeat(32);
      page.replaceSaved(revision, 'https://apps.example.org/newapp.json', { name: 'Moon Reloaded' });
      await page.storeUI.loadImported();
      assert.match(page.html(), /id="installedTitle">Moon Reloaded</);
      page.edit(value);
      await finish({ lost });
      await page.open();
      assert.doesNotMatch(page.html(), /id="restoreImportedLink"/);
      await page.checkRedrawn(value, revision);
    });
  }

  test('a new route during Check retains the ' + change + ' on the same headset and releases its actions', async () => {
    const { page, source, revision, requestId, finish } = await heldPublisherCheck(value, { android: s => s });
    page.replaceSaved(revision, source, { requestId });
    page.changeRoute();
    await finish({ lost: true }); // api discards the previous route's reply.
    await page.open();
    await page.storeUI.loadAndroid();
    assert.ok(page.html().includes('value="' + value + '"'));
    assertActionsReady(page);
    await page.checkRedrawn(value, revision);
  });

  test('a new route during Apply releases all actions without losing the ' + change, async () => {
    const { page, revision, finish } = await applyAfterUnchangedRefresh();
    page.edit(value);
    page.changeRoute();
    await finish();
    await page.open();
    assert.equal(page.prompts.length, 1);
    assertActionsReady(page);
    await page.checkRedrawn(value, revision);
  });

  test('an import remains visible when Check supersedes its fresh read during a later ' + change, async () => {
    const android = deferred(), importing = deferred(), check = deferred();
    const reading = deferred(), reconcile = deferred();
    let reads = 0, checks = 0;
    const page = await moonDetails(() => ++checks === 1 ? check.promise : { message: 'Up to date' }, {
      android: async snapshot => { await android.promise; return snapshot; },
      importResult: async snapshot => { await importing.promise; return { ...snapshot, message: 'Imported 1' }; },
      list: async snapshot => {
        if (snapshot.items.some(x => x.name === 'Sun')) {
          reads++;
          reading.resolve();
          await reconcile.promise;
        }
        return snapshot;
      },
    });
    const loading = page.storeUI.loadAndroid();
    const adding = page.importSun();
    page.storeUI.closeExistingImport();
    page.storeUI.openInstalledImported(page.storeUI.importedApps[0].id);
    const source = 'https://apps.example.org/saved.json', revision = '2'.repeat(32);
    page.edit(source);
    const checking = page.click('update');
    page.edit(value);
    page.replaceSaved(revision, source, { requestId: page.calls[0].update_request_id });
    android.resolve();
    await loading;
    assert.equal(page.storeUI.importedApps.length, 1);
    importing.resolve();
    await reading.promise;
    check.resolve({ source, update_revision: revision, token: 'plan' });
    await checking;
    reconcile.resolve();
    await adding;
    assert.match(page.f.el('andApps').innerHTML, /<strong>Sun<\/strong>/);
    assert.equal(page.f.connUI.tabDirty.imported, false);
    assert.ok(reads <= 2, 'a single supersession needs at most one retry');
    assert.equal(page.prompts.length, 0);
    await page.checkRedrawn(value, revision);
  });
}

test('repeated publisher saves bound import retries and leave a missed refresh dirty', async () => {
  const android = deferred(), importing = deferred();
  let reads = 0, revision, source;
  const page = await moonDetails(() => ({ source, update_revision: revision }), {
    android: async snapshot => { await android.promise; return snapshot; },
    importResult: async snapshot => { await importing.promise; return snapshot; },
    list: async snapshot => {
      if (snapshot.items.length === 2 && ++reads <= 2) {
        revision = String(reads + 1).repeat(32);
        source = 'https://apps.example.org/update-' + reads + '.json';
        page.edit(source);
        await page.click('update');
        page.replaceSaved(revision, source);
      }
      return snapshot;
    },
  });
  const loading = page.storeUI.loadAndroid();
  page.storeUI.existingScan.token = 'scan';
  page.storeUI.existingScan.selected.add('imp_bbbbbbbbbbbbbbbb');
  const adding = page.storeUI.confirmExistingImport();
  android.resolve();
  await loading;
  importing.resolve();
  await adding;
  assert.equal(reads, 2);
  assert.equal(page.f.connUI.tabDirty.imported, true);
  await page.storeUI.loadImported();
  assert.match(page.f.el('andApps').innerHTML, /<strong>Sun<\/strong>/);
  assert.equal(page.f.connUI.tabDirty.imported, false);
  await page.checkRedrawn(source, revision);
});

test('a successful Check from a superseded route cannot authorize an unedited offer', async () => {
  const { page, source, revision, requestId, finish } = await heldPublisherCheck();
  page.changeRoute();
  page.replaceSaved(revision, source, { requestId });
  await page.open();
  await finish();
  assertActionsReady(page);
  await page.checkRedrawn(source, revision);
});

test('a late Check from a different device cannot retire a newer Check for the same ID', async () => {
  const old = deferred(), current = deferred();
  let first = true;
  const page = await moonDetails(() => {
    if (!first) return current.promise;
    first = false;
    return old.promise;
  });
  const prior = page.click('update');
  await page.switchDevice('fedcba0987654321');
  const next = page.click('update');
  old.resolve({ token: 'obsolete', update_revision: '2'.repeat(32) });
  await prior;
  assert.equal(page.storeUI.importedPending.size, 1);
  await page.open();
  assert.match(page.html(), /data-imp="update"[^>]+disabled/);
  current.resolve({ message: 'Up to date' });
  await next;
  assert.equal(page.prompts.length, 0);
  assertActionsReady(page);
});

test('an unavailable row cannot authorize an unedited offer', async () => {
  const { page, source, revision, finish } = await heldPublisherCheck();
  page.replaceSaved(revision, source, { status: 'wrong_account' });
  await page.storeUI.loadImported();
  await finish();
  page.replaceSaved(revision, source);
  await page.open();
  await page.checkRedrawn(source, revision);
});

test('switching devices discards a recoverable edit', async () => {
  const { page, source, revision, finish } = await heldPublisherCheck('https://apps.example.org/next.json');
  await finish({ lost: true });
  page.replaceSaved(revision, source);
  await page.open();
  assert.match(page.html(), /id="restoreImportedLink"/);
  await page.switchDevice('fedcba0987654321');
  assert.doesNotMatch(page.html(), /id="restoreImportedLink"/);
  await page.checkRedrawn(source, revision);
});

test('a lost Check never binds a draft to an external save of the same URL or a reimport', async () => {
  const { page, source, revision, finish } = await heldPublisherCheck('https://apps.example.org/next.json');
  await finish({ lost: true });
  page.replaceSaved(revision, source, { requestId: 'e'.repeat(32) });
  await page.open();
  await page.checkRedrawn(source, revision);
  page.edit('https://apps.example.org/another.json');
  page.replaceSaved('3'.repeat(32), '');
  await page.open();
  await page.checkRedrawn('', '3'.repeat(32));
});

test('a rejected retry cannot erase a draft while the first lost save is still unresolved', async () => {
  const next = 'https://apps.example.org/next.json';
  const { page, source, revision, finish, requestId } = await heldPublisherCheck(next, { retry: () => undefined });
  await finish({ lost: true });
  await page.click('update');
  page.replaceSaved(revision, source, { requestId });
  await page.open();
  assert.equal(page.prompts.length, 0);
  await page.checkRedrawn(next, revision);
});

test('a late save while viewing Sun keeps Moon’s edit without moving the dialog or applying', async () => {
  const next = 'https://apps.example.org/next.json';
  const { page, source, revision, finish } = await heldPublisherCheck(next, { refresh: snapshot => snapshot });
  const sun = page.storeUI.importedApps.find(x => x.name === 'Sun');
  page.storeUI.openInstalledImported(sun.id);
  page.replaceSaved(revision, source, { status: 'wrong_account' });
  await page.storeUI.loadImported();
  await finish();
  assert.equal(page.storeUI.installedImportedId, sun.id);
  page.replaceSaved(revision, source);
  await page.open();
  await page.checkRedrawn(next, revision);
});

test('a dropped reply cannot carry a draft to a different headset even with matching revision and URL', async () => {
  const { page, source, revision, finish, requestId } = await heldPublisherCheck('https://apps.example.org/next.json');
  page.replaceSaved(revision, source, { requestId });
  const other = 'fedcba0987654321';
  await page.switchDevice(other);
  await finish({ lost: true });
  await page.checkRedrawn(source, revision);
  assert.equal(page.calls.at(-1).headset_id, other);
});

test('a late import of Sun cannot restore the old publisher after Check saved a new revision', async () => {
  const pending = deferred(), revision = '2'.repeat(32);
  const saved = 'https://apps.example.org/saved.json', next = 'https://apps.example.org/next.json';
  const page = await moonDetails(() => ({ message: 'Up to date', update_revision: revision }), {
    importResult: async snapshot => { await pending.promise; return snapshot; },
  });
  const importing = page.importSun();
  page.edit(saved);
  await page.click('update');
  page.replaceSaved(revision, saved);
  page.edit(next);
  pending.resolve();
  await importing;
  const moon = page.storeUI.importedApps.find(x => x.name === 'Moon');
  page.storeUI.openInstalledImported(moon.id);
  await page.checkRedrawn(next, revision);
});

test('navigating away after observing the save keeps the pending draft without a prompt', async () => {
  const pending = deferred(), revision = '2'.repeat(32);
  const saved = 'https://apps.example.org/saved.json', next = 'https://apps.example.org/next.json';
  const page = await moonDetails(() => pending.promise, { refresh: snapshot => snapshot });
  page.edit(saved);
  const checking = page.click('update');
  page.replaceSaved(revision, saved);
  await page.storeUI.loadImported();
  page.edit(next);
  const sun = page.storeUI.importedApps.find(x => x.name === 'Sun');
  page.storeUI.openInstalledImported(sun.id);
  pending.resolve({ token: 'plan', update_revision: revision, source: saved });
  await checking;
  assert.equal(page.prompts.length, 0);
  assert.equal(page.storeUI.installedImportedId, sun.id);
  await page.open();
  assert.ok(page.html().includes('value="' + next + '"'));
});

test('a superseded Sun refresh cannot roll back Moon’s saved revision or erase a newer draft', async () => {
  const pending = deferred(), revision = '2'.repeat(32);
  const saved = 'https://apps.example.org/saved.json', next = 'https://apps.example.org/next.json';
  const page = await moonDetails(() => ({ message: 'Up to date', update_revision: revision }), {
    refresh: async snapshot => { await pending.promise; return snapshot; },
  });
  const waiting = page.refreshSunThenOpenMoon();
  page.edit(saved);
  await page.click('update');
  page.replaceSaved(revision, saved);
  page.edit(next);
  pending.resolve();
  await waiting;
  const selectedId = page.storeUI.installedImportedId;
  const moon = page.storeUI.importedApps.find(x => x.name === 'Moon');
  page.storeUI.openInstalledImported(moon.id);
  await page.open();
  await page.checkRedrawn(next, revision);
  assert.equal(selectedId, moon.id);
  assert.equal(moon.update_revision, revision);
  assert.equal(moon.update.link, saved);
});

test('an older Android library response cannot undo a saved publisher and the next edit', async () => {
  const pending = deferred();
  const revision = '2'.repeat(32), next = 'https://apps.example.org/next.json';
  const page = await moonDetails(() => ({ message: 'Up to date', update_revision: revision }), {
    android: async snapshot => {
      await pending.promise;
      return { ...snapshot, apps: [{ package: 'org.example.other', label: 'Other' }] };
    },
  });
  const loading = page.storeUI.loadAndroid();
  page.edit('https://apps.example.org/saved.json');
  await page.click('update');
  page.edit(next);
  pending.resolve();
  await loading;
  assert.equal(page.storeUI.androidApps[0].package, 'org.example.other');
  await page.checkRedrawn(next, revision);
});

test('a removed reference leaves no publisher draft behind on reimport', async () => {
  const page = await moonDetails(() => ({ message: 'Up to date' }));
  page.edit('https://apps.example.org/draft.json');
  await page.click('update');
  await page.click('remove');
  await page.open();
  assert.match(page.html(), /value="https:\/\/apps\.example\.org\/moon\.json"/);
});

test('phone details do not offer a desktop-only native update', async () => {
  const page = await moonDetails(undefined, { mobile: true });
  assert.match(page.html(), /data-imp="refresh"/);
  assert.doesNotMatch(page.html(), /importedUpdateLink|data-imp="update"/);
});
