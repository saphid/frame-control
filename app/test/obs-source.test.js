const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const fs = require('node:fs');
const path = require('node:path');
const { createObsSource, buildSshRouteArgs, validateReceiver } = require('../obs-source');

function fixture(prepare) {
  const states = [], children = [];
  const source = createObsSource({
    prepare: prepare || (async () => ({ executable: 'python', args: ['helper.py'], env: {} })),
    spawn(executable, args, options) {
      const child = new EventEmitter();
      child.stderr = new EventEmitter(); child.stdin = new EventEmitter(); child.stdout = new EventEmitter();
      child.commands = [];
      child.stdin.write = value => child.commands.push(value);
      child.stdin.end = () => { child.stdin.writableEnded = true; };
      children.push({ child, executable, args, options }); return child;
    },
    onState: s => states.push(s),
  });
  return { source, states, children };
}

test('Stop during Python discovery cancels the pending start', async () => {
  let resolve;
  const f = fixture(() => new Promise(r => { resolve = r; }));
  const pending = f.source.start('frame', 15100);
  assert.equal(f.source.status().state, 'starting');
  f.source.stop();
  resolve({ executable: 'python', args: ['helper.py'], env: {} });
  await pending;
  assert.equal(f.children.length, 0);
  assert.equal(f.source.status().state, 'idle');
});

test('late stderr cannot undo Stop; closing allows a fresh start on another port', async () => {
  const f = fixture(); await f.source.start('frame', 15100);
  const { child, args } = f.children[0];
  assert.deepEqual(args.slice(-7), ['--frame', 'frame', '--port', '15100', '--receiver', '127.0.0.1', '--control-stdin']);
  child.stderr.emit('data', Buffer.from('Frame Control OBS stream is '));
  child.stderr.emit('data', Buffer.from('ready\n'));
  assert.equal(f.source.status().state, 'running');
  f.source.stop();
  child.stderr.emit('data', Buffer.from('last ffmpeg warning\n'));
  assert.equal(f.source.status().state, 'stopping');
  child.emit('close', 0, null);
  assert.equal(f.source.status().state, 'idle');
  await f.source.start('other-frame', 15101);
  assert.equal(f.source.status().port, 15101);
  // An old child cannot overwrite the replacement's state.
  child.emit('close', 255, null);
  assert.equal(f.source.status().state, 'starting');
});

test('concurrent starts spawn once and preparation failures are retryable', async () => {
  let attempts = 0;
  const f = fixture(async () => {
    if (++attempts === 1) throw new Error('Python missing');
    return { executable: 'python', args: [], env: {} };
  });
  assert.equal((await f.source.start('frame')).state, 'failed');
  assert.match(f.source.status().error, /Python missing/);
  await Promise.all([f.source.start('frame'), f.source.start('frame')]);
  assert.equal(f.children.length, 1);
});

test('invalid ports and aliases cannot spawn; errors and closed pipes remain visible', async () => {
  const f = fixture();
  for (const port of [0, 1023, 65536, 15099.5, '15100']) {
    await assert.rejects(f.source.start('frame', port), /port/i);
  }
  await assert.rejects(f.source.start('-bad'), /headset/i);
  await assert.rejects(f.source.start(['frame']), /headset/i);
  await assert.rejects(f.source.start({ toString() { return 'frame'; } }), /headset/i);
  assert.equal(f.children.length, 0);
  await f.source.start('frame');
  const { child } = f.children[0];
  child.stdin.emit('error', Object.assign(new Error('closed pipe'), { code: 'EPIPE' }));
  child.stderr.emit('data', Buffer.from('network lost\n'));
  child.emit('close', 255, null);
  assert.equal(f.source.status().state, 'failed');
  assert.match(f.source.status().error, /network lost/);
});

test('an unverified host hides the controls and cannot spawn a relay', async () => {
  let spawned = false;
  const source = createObsSource({ supported: false, prepare: async () => ({}), spawn: () => { spawned = true; } });
  assert.equal(source.status().supported, false);
  await source.start('frame');
  assert.equal(spawned, false);
});

test('only the current preview can pull frames and a stalled viewer recovers at a keyframe', async () => {
  const { source, children } = fixture();
  await source.start('frame');
  const { child } = children[0];
  assert.equal(source.openPreview(), null);
  child.stderr.emit('data', Buffer.from('Frame Control OBS stream is ready'));
  const first = source.openPreview();
  const pending = source.nextFrame(first);
  const id = source.openPreview();
  assert.equal(await pending, null);
  source.closePreview(first);
  assert.equal(await source.nextFrame(first), null);
  assert.deepEqual(child.commands, ['1', '0', '1']);

  function send(counter, type) {
    const data = Buffer.from([0, 0, 1, 0xe0, 0, 12, 0x80, 0, 0, 0, 0, 1, 9, 0, 0, 1, type, counter]);
    const packet = Buffer.alloc(188);
    packet.set([0x47, 0x41, 0, 0x30 | counter, 183 - data.length]);
    data.copy(packet, 188 - data.length);
    child.stdout.emit('data', packet);
  }
  send(0, 0x65);
  for (let i = 1; i < 6; ++i) send(i, 0x41);
  send(6, 0x65);
  assert.equal((await source.nextFrame(id)).at(-1), 6);
  const last = source.nextFrame(id);
  source.stop();
  assert.equal(await last, null);
  assert.equal(child.stdin.writableEnded, true);
  assert.deepEqual(child.commands, ['1', '0', '1', '0']);
});

test('desktop main enables OBS source on Windows and fetches active SSH route', () => {
  const mainSource = fs.readFileSync(path.join(__dirname, '..', 'main.js'), 'utf8');
  assert.match(mainSource, /createObsSource\(\{[\s\S]*supported:\s*true/);
  assert.doesNotMatch(mainSource, /supported:\s*!IS_WIN/);
  assert.match(mainSource, /getApi\(["']\/api\/connection\/route["']\)/);
});

test('verified SSH route options are forwarded to the helper with Windows-safe spawn and teardown', async () => {
  const f = fixture(async () => ({
    executable: 'C:\\Program Files\\Frame Control\\resources\\python\\python.exe',
    args: ['-I', '-u', '-B', '-X', 'utf8', 'scripts/obs-headset-source.py'],
    env: { PATH: 'C:\\Windows\\System32\\OpenSSH' },
    sshOptions: [
      '-o', 'StrictHostKeyChecking=yes',
      '-o', 'HostName=100.64.1.5',
      '-o', 'HostKeyAlias=frame-control-dev1',
      '-o', 'UserKnownHostsFile=~/.ssh/frame-control-hosts/dev1',
      '-o', 'HashKnownHosts=no',
      '-o', 'User=steamos',
      '-p', '2222',
    ],
  }));
  assert.equal(f.source.status().supported, true);
  await f.source.start('frame', 15099);
  assert.equal(f.children.length, 1);
  const { child, executable, args, options } = f.children[0];
  assert.match(executable, /python\.exe$/);
  assert.deepEqual(options.stdio, ['pipe', 'pipe', 'pipe']);
  assert.equal(options.windowsHide, true);
  assert.deepEqual(args, [
    '-I', '-u', '-B', '-X', 'utf8', 'scripts/obs-headset-source.py',
    '--ssh-option', 'StrictHostKeyChecking=yes',
    '--ssh-option', 'HostName=100.64.1.5',
    '--ssh-option', 'HostKeyAlias=frame-control-dev1',
    '--ssh-option', 'UserKnownHostsFile=~/.ssh/frame-control-hosts/dev1',
    '--ssh-option', 'HashKnownHosts=no',
    '--ssh-option', 'User=steamos',
    '--ssh-port', '2222',
    '--preview-stdout',
    '--frame', 'frame',
    '--port', '15099',
    '--receiver', '127.0.0.1',
    '--control-stdin',
  ]);
  f.source.stop();
  assert.equal(child.stdin.writableEnded, true);
  assert.equal(f.source.status().state, 'stopping');
  child.emit('close', 0, null);
  assert.equal(f.source.status().state, 'idle');
});

test('buildSshRouteArgs accepts IPv6 with escaped zone, Windows known_hosts paths, and -o Port', () => {
  assert.deepEqual(
    buildSshRouteArgs([
      '-o', 'HostName=fe80::1%%12',
      '-o', 'UserKnownHostsFile=C:\\Users\\alex\\.ssh\\frame-control-hosts\\dev1',
      '-o', 'HostKeyAlias=frame-control-dev1',
      '-o', 'Port=2200',
    ]),
    [
      '--ssh-option', 'HostName=fe80::1%%12',
      '--ssh-option', 'UserKnownHostsFile=C:\\Users\\alex\\.ssh\\frame-control-hosts\\dev1',
      '--ssh-option', 'HostKeyAlias=frame-control-dev1',
      '--ssh-port', '2200',
    ],
  );
  assert.deepEqual(buildSshRouteArgs([]), []);
  assert.deepEqual(buildSshRouteArgs(undefined), []);
});

test('unsafe or unknown SSH route options fail preparation and never spawn', async () => {
  const badCases = [
    ['-o', 'ProxyCommand=calc.exe'],
    ['-o', 'LocalCommand=id'],
    ['-o', 'PermitLocalCommand=yes'],
    ['-o', 'IdentityFile=~/.ssh/id_ed25519'],
    ['-o', 'ControlPath=/tmp/mux'],
    ['-o', 'StrictHostKeyChecking=no'],
    ['-o', 'StrictHostKeyChecking=off'],
    ['-o', 'HashKnownHosts=invalid'],
    ['-o', 'UserKnownHostsFile=/dev/null'],
    ['-o', 'UserKnownHostsFile=none'],
    ['-o', 'UserKnownHostsFile=NUL'],
    ['-o', 'UserKnownHostsFile=~/.ssh/a b'],
    ['-o', 'UserKnownHostsFile=~/.ssh/../known_hosts'],
    ['-o', 'UserKnownHostsFile=-bad'],
    ['-o', 'HostName=-oProxyCommand=id'],
    ['-o', 'HostName=100.64.1.5%h'],
    ['-o', 'HostName=192.168.1.5%%eth0'],
    ['-o', 'HostName=not::valid::ipv6'],
    ['-o', 'HostName=no-headset.invalid'],
    ['-o', 'HostKeyAlias=-bad'],
    ['-o', 'User=bad user'],
    ['-p', '0'],
    ['-p', '70000'],
    ['-p', '22\nProxyCommand=id'],
    ['-o', 'Port=22', '-p', '22'],
    ['-F', '/tmp/ssh_config'],
    ['-J', 'bastion'],
    ['-o'],
    'HostName=1.2.3.4',
  ];
  for (const sshOptions of badCases) {
    assert.throws(() => buildSshRouteArgs(sshOptions), Error, `Expected rejection for ${JSON.stringify(sshOptions)}`);
  }
  const f = fixture(async () => ({
    executable: 'python',
    args: ['helper.py'],
    env: {},
    sshOptions: ['-o', 'ProxyCommand=whoami'],
  }));
  const res = await f.source.start('frame', 15099);
  assert.equal(res.state, 'failed');
  assert.match(res.error, /Unsupported SSH route option/i);
  assert.equal(f.children.length, 0);
});

test('receiver accepts only canonical private IPv4 addresses', () => {
  for (const ip of ['127.0.0.1', '127.8.9.10', '10.0.0.1', '172.16.0.1', '172.31.255.254',
    '192.168.1.221', '169.254.10.20', '100.64.0.1', '100.127.255.254']) {
    assert.equal(validateReceiver(ip), ip);
  }
  for (const ip of ['8.8.8.8', '1.1.1.1', '172.15.0.1', '172.32.0.1', '100.63.255.255', '100.128.0.1',
    '0.0.0.0', '224.0.0.1', '239.255.255.250', '255.255.255.255', '192.168.001.5', '010.0.0.1', '10.1',
    '192.168.1.5 ', ' 192.168.1.5', '192.168.1.5/24', 'localhost', 'obs-pc.local', '::1', 'fe80::1',
    '::ffff:192.168.1.5', '', null, undefined, 3232235781, ['192.168.1.5']]) {
    assert.throws(() => validateReceiver(ip), /private IPv4 address, e\.g\. 192\.168\.1\.20/, `accepted ${String(ip)}`);
  }
});

test('a LAN receiver reaches the helper argv and the reported state', async () => {
  const f = fixture();
  assert.equal(f.source.status().receiver, '127.0.0.1');
  await f.source.start('frame', 15100, '192.168.1.20');
  const { child, args } = f.children[0];
  assert.deepEqual(args.slice(args.indexOf('--receiver'), args.indexOf('--receiver') + 2), ['--receiver', '192.168.1.20']);
  assert.equal(f.source.status().receiver, '192.168.1.20');
  child.stderr.emit('data', Buffer.from('Frame Control OBS stream is ready\n'));
  assert.deepEqual([f.source.status().state, f.source.status().receiver], ['running', '192.168.1.20']);
  f.source.stop();
  child.emit('close', 0, null);
  await f.source.start('frame', 15100);
  assert.equal(f.source.status().receiver, '127.0.0.1');
});

test('a public or named receiver cannot spawn a relay', async () => {
  const f = fixture();
  for (const receiver of ['8.8.8.8', 'obs-pc.local', '192.168.001.20']) {
    await assert.rejects(f.source.start('frame', 15099, receiver), /private IPv4/);
  }
  assert.equal(f.children.length, 0);
  assert.equal(f.source.status().state, 'idle');
});

// Let a mocked delay pass, then let the awaited route lookup finish.
async function tick(t, ms) {
  t.mock.timers.tick(ms);
  await new Promise(resolve => setImmediate(resolve));
}
const READY = Buffer.from('Frame Control OBS stream is ready\n');
const mockTime = t => t.mock.timers.enable({ apis: ['setTimeout', 'Date'] });

test('a working source waits for the headset and comes back by itself', async t => {
  mockTime(t);
  let offline = false;
  const f = fixture(async () => {
    if (offline) throw new Error('The headset is asleep');
    return { executable: 'python', args: [], env: {} };
  });
  await f.source.start('frame', 15100);
  f.children[0].child.stderr.emit('data', READY);
  await tick(t, 60000);
  f.children[0].child.stderr.emit('data', Buffer.from('The Frame OBS video stopped for 10 seconds\n'));
  f.children[0].child.emit('close', 1, null);
  assert.equal(f.source.status().state, 'reconnecting');
  assert.equal(f.source.status().error, '');
  // Start can't open a second relay. A failed helper and a failed lookup both keep waiting.
  await f.source.start('frame', 15101);
  assert.equal(f.source.status().port, 15100);
  assert.equal(f.children.length, 1);
  await tick(t, 1000);
  f.children[1].child.emit('close', 255, null);
  offline = true;
  for (let waited = 0; waited < 40 * 60; waited += 5) await tick(t, 5000);
  assert.equal(f.source.status().state, 'reconnecting');
  assert.equal(f.children.length, 2);
  offline = false;
  await tick(t, 5000);
  assert.deepEqual(f.children[2].args, f.children[0].args);
  f.children[2].child.stderr.emit('data', READY);
  assert.deepEqual(f.states.map(s => s.state), ['starting', 'running', 'reconnecting', 'running']);
});

test('waiting for the headset ends after an hour', async t => {
  mockTime(t);
  let attempts = 0;
  const f = fixture(async () => {
    if (attempts++) throw new Error('offline');
    return { executable: 'python', args: [], env: {} };
  });
  await f.source.start('frame');
  f.children[0].child.stderr.emit('data', READY);
  f.children[0].child.emit('close', 1, null);
  for (let waited = 0; waited < 3590; waited += 5) await tick(t, 5000);
  assert.equal(f.source.status().state, 'reconnecting');
  for (let waited = 0; waited < 20; waited += 5) await tick(t, 5000);
  assert.equal(f.source.status().state, 'failed');
  assert.match(f.source.status().error, /away for an hour/);
  const before = attempts;
  await tick(t, 60000);
  assert.equal(attempts, before);
});

test('Stop ends the wait, including during a route lookup', async t => {
  mockTime(t);
  let lookup = null, hold = false;
  const f = fixture(() => hold ? new Promise(r => { lookup = r; })
    : Promise.resolve({ executable: 'python', args: [], env: {} }));
  for (const during of [false, true]) {
    hold = false;
    await f.source.start('frame');
    const { child } = f.children.at(-1);
    child.stderr.emit('data', READY);
    child.emit('close', 1, null);
    hold = true;
    const count = f.children.length;
    if (during) await tick(t, 1000);
    assert.equal(f.source.stop().state, 'idle');
    assert.equal(!!lookup, during);
    lookup?.({ executable: 'python', args: [], env: {} });
    await tick(t, 60000);
    assert.equal(f.source.status().state, 'idle');
    assert.equal(f.children.length, count);
  }
});

test('the wait accepts a new address, but not another headset or a changed key', async t => {
  mockTime(t);
  let host = '192.168.1.5', id = 'dev1';
  const f = fixture(async () => ({ executable: 'python', args: [], env: {},
    sshOptions: ['-o', `HostName=${host}`, '-o', `HostKeyAlias=frame-control-${id}`] }));
  const drop = async message => {
    const { child } = f.children.at(-1);
    child.stderr.emit('data', READY);
    child.stderr.emit('data', Buffer.from(message));
    child.emit('close', 1, null);
    await tick(t, 1000);
  };
  await f.source.start('frame');
  host = '100.64.1.5';
  await drop('network lost\n');
  assert.ok(f.children[1].args.includes('HostName=100.64.1.5'));
  await drop('Host key verification failed.\n');
  assert.equal(f.source.status().state, 'failed');
  assert.match(f.source.status().error, /saved key/);
  assert.equal(f.children.length, 2);
  await f.source.start('frame');
  id = 'dev2';
  await drop('network lost\n');
  assert.equal(f.source.status().state, 'failed');
  assert.match(f.source.status().error, /headset changed/);
  assert.equal(f.children.length, 3);
});

test('direct SRT sends the passphrase only to stdin, has no shared preview and never falls back to UDP', async t => {
  const f = fixture();
  const receiver = '192.168.1.30', key = 'ab'.repeat(32);
  for (const invalid of [undefined, '', key + '\n', key + 'a', '0'.repeat(63), ['a'.repeat(64)]]) {
    await assert.rejects(f.source.start('frame', 15099, receiver, 'srt', invalid), /SRT/);
  }
  await assert.rejects(f.source.start('frame', 15099, '127.0.0.1', 'srt', key), /private IPv4/);
  await assert.rejects(f.source.start('frame', 15099, receiver, 'udp', key), /transport/);
  await assert.rejects(f.source.start('frame', 15099, receiver, 'other'), /transport/);
  assert.equal(f.children.length, 0);
  await f.source.start('frame', 15099, receiver, 'srt', key);
  const { child, args, options } = f.children[0];
  assert.ok(args.includes('--srt'));
  assert.ok(!args.includes('--preview-stdout'));
  assert.ok(!JSON.stringify([args, options]).includes(key));
  assert.deepEqual(child.commands, [key + '\n']);
  child.stderr.emit('data', Buffer.from('Frame Control OBS stream is ready\n'));
  assert.equal(f.source.status().state, 'running');
  assert.equal(f.source.status().transport, 'srt');
  assert.equal(f.source.openPreview(), null);
  child.stderr.emit('data', Buffer.from('error ' + key));
  mockTime(t);
  child.emit('close', 1, null);
  assert.equal(f.source.status().state, 'reconnecting');
  await tick(t, 1000);
  assert.deepEqual(f.children[1].args, args);
  assert.deepEqual(f.children[1].child.commands, [key + '\n']);
  f.source.stop();
  f.children[1].child.emit('close', 0, null);
  await f.source.start('frame', 15099, receiver, 'srt', key);
  f.children[2].child.emit('close', 1, null);
  assert.equal(f.source.status().state, 'failed');
  assert.match(f.source.status().error, /SRT/);
  assert.ok(!JSON.stringify(f.states).includes(key));
  assert.equal(f.children.length, 3);
  await f.source.start('frame');
  assert.equal(f.source.status().transport, 'udp');
  assert.equal(f.source.status().receiver, '127.0.0.1');
});
