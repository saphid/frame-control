(async () => {
  const report = document.createElement('output');
  report.id = 'activity-result';
  document.body.append(report);
  const check = (condition, message) => {
    if (!condition) throw Error(`${message}: ${document.querySelector('.home-session').innerText}`);
  };
  const count = () => $('homeJobs').textContent;
  const details = () => document.querySelector('.home-session').innerText;
  const wait = delay => new Promise(resolve => setTimeout(resolve, delay));
  const replies = new Map();
  let submissions = 0;
  window.fetch = async (path, options) => {
    if (options.method === 'POST') {
      submissions++;
      return Response.json({job: 'title', message: 'Starting'});
    }
    const url = new URL(path, 'https://fixture.invalid');
    const id = url.searchParams.get('token') || url.searchParams.get('id');
    if (!id) return new Promise(() => {});
    const reply = replies.get(id);
    if (reply === 404) return Response.json({error: 'no such job'}, {status: 404});
    if (!reply) throw Error('Interrupted');
    return Response.json(reply);
  };
  const select = device => {
    connUI.onConnection({phase: 'connected', device: {id: device, name: device}, now: Date.now() / 1000});
    state = {hostname: device};
    stateRead = {valid: true};
    online = true;
    renderHome();
  };
  try {
    select('Frame A');
    replies.set('title', {done: false, stage: 'Extracting', fraction: 0.37});
    const title = installTitle('test', {name: 'Orbit'});
    await wait(1100);
    check(count() === '1 task in progress' && /Orbit/.test(details()) && /Extracting.*37%/.test(details()), 'title');
    location.hash = 'tools';
    showPage();
    replies.set('apk', {done: false, queued: true});
    replies.set('copy', {done: false, stage: 'Copying', percent: 28});
    replies.set('save', {done: false, stage: 'Packing saves', percent: 54});
    const apk = runJob('Install Puzzle', 'puzzle', async () => ({job: 'apk', queued: 1, message: 'Queued'}));
    const copy = runTransferJob('Send book', 'transfer:book', async () => ({job: 'copy'}),
      {prog: 'prog', row: 'transferProgressRow', text: 'transferProgressText', cancel: 'transferCancel'});
    const backup = backupJob('Back up the Frame', async () => ({job: 'save'}));
    await wait(1600);
    location.hash = 'home';
    showPage();
    check(count() === '4 tasks in progress' && /Queued/i.test(details()) && /Copying.*28%/.test(details()) && /Packing saves.*54%/.test(details()), 'mixed jobs');
    storeUI.gm.dl = {appid: 123, percent: 41};
    renderHome();
    check(count() === '5 tasks in progress' && /41%/.test(details()), 'Steam counted once');
    check($('jobsText').textContent === '4 tasks running, 1 queued', 'footer counts the same jobs');
    storeUI.gm.dl.paused = true;
    renderHome();
    check($('jobsText').textContent === '3 tasks running, 1 queued, 1 paused', 'paused is not running');
    select('Frame B');
    await wait(1600);
    check(count() === 'No active tasks' && !/Orbit|Puzzle|Copying|Packing/.test(details()) && $('jobs').hidden, 'different headset');
    select('Frame A');
    replies.delete('title');
    setOnline(false, 'Disconnected');
    await wait(1100);
    check(/4 tasks · checking 1/.test(count()) && /Orbit/.test(details()), 'offline with other tasks');
    replies.set('apk', {done: true, message: 'Installed'});
    replies.set('copy', {done: true, cancelled: true});
    replies.set('save', {done: true, message: 'Saved'});
    await Promise.all([apk, copy, backup]);
    await wait(1100);
    check(/status unknown|checking again/i.test(details()) && !/Copying|Packing saves/.test(details()), 'lost status is not success');
    replies.set('title', {done: false, stage: 'Registering', fraction: 0.91});
    setOnline(true);
    await wait(1100);
    check(/Registering.*91%/.test(details()) && count() === '1 task in progress', 'resumed');
    replies.set('title', {done: true, error: 'Not enough space'});
    await title;
    check(/Not enough space/.test(details()) && !/in progress/.test(count()), 'failed task recovery');
    select('Frame B');
    check(!/Not enough space/.test(details()), 'failure belongs to the original headset');
    select('Frame A');
    $('homeDismiss').click();
    check(count() === 'No active tasks', 'dismiss failure');
    let request;
    window.XMLHttpRequest = class {
      upload = {};
      open() {}
      setRequestHeader() {}
      send() { request = this; }
    };
    for (const mode of ['push', 'push-replace', 'media']) {
      const sending = upload({name: 'photo.jpg', size: 10}, mode, window.connDevice);
      request.upload.onprogress({lengthComputable: true, loaded: 10, total: 10});
      check(/photo.jpg/.test(details()) && /Waiting for the Frame/.test(details()) && !/100%/.test(details()), 'upload is not delivery');
      request.status = 200;
      request.responseText = JSON.stringify({message: 'Sent'});
      request.onload();
      await sending;
      check(count() === 'No active tasks', 'delivery confirmed');
    }
    replies.set('save', {done: true, message: 'One save skipped', result: {coverage: 'partial'}});
    const receipt = await backupJob('Back up the Frame', async () => ({job: 'save'}));
    check(receipt.coverage === 'partial' && /One save skipped/.test(details()), 'partial receipt');
    replies.set('copy', 404);
    await runJob('Copy file', 'transfer:file', async () => ({job: 'copy'}));
    check(/Check the destination/.test(details()) && $('homeCheck').hidden, 'expired job');
    $('homeDismiss').click();
    replies.delete('title');
    await installTitle('test2', {name: 'Comet'});
    check(/Status unknown/.test(details()) && !$('homeCheck').hidden, 'long interruption');
    replies.set('title', {done: true, message: 'Comet installed'});
    $('homeCheck').click();
    await wait(1600);
    check(count() === 'No active tasks' && /Comet installed/.test($('lastLog').textContent), 'checked existing result');
    check(submissions === 2, 'must not submit either install twice');
    report.textContent = 'passed';
  } catch (error) {
    report.textContent = error.stack || error.message;
  }
})();
