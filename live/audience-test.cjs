'use strict';
// Run with node --test live/audience-test.cjs. Only the ephemeral mock gets traffic.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const {setTimeout: delay} = require('node:timers/promises');
const {startAudience} = require('./audience.cjs');

async function until(condition, timeout = 2000) {
  const end = performance.now() + timeout;
  while (!condition()) {
    if (performance.now() > end) assert.fail('timed out waiting for mock traffic');
    await delay(5);
  }
}

async function mock(t, handle) {
  const server = http.createServer((req, res) => handle(new URL(req.url, 'http://mock'), req, res));
  await new Promise((ok, fail) => {
    server.once('error', fail);
    server.listen(0, '127.0.0.1', ok);
  });
  const port = server.address().port;
  const get = http.get;
  const unexpected = [];
  t.mock.method(http, 'get', (url, opts, callback) => {
    if (url.origin !== 'http://127.0.0.1:19883' || !url.pathname.startsWith('/live/')) {
      unexpected.push('non-local request');
      throw Error('unexpected destination');
    }
    const target = new URL(url);
    target.port = port;
    return get(target, opts, callback);
  });
  t.after(async () => {
    server.closeAllConnections();
    await new Promise(ok => server.close(ok));
    assert.deepEqual(unexpected, []);
  });
}

function media(seq, body) {
  return ['#EXTM3U', '#EXT-X-SERVER-CONTROL:CAN-BLOCK-RELOAD=YES',
    '#EXT-X-MEDIA-SEQUENCE:' + seq, '#EXT-X-PART-INF:PART-TARGET=0.05', body].join('\r\n');
}

function part(n, suffix = '', prefix = 'stream') {
  return '#EXT-X-PART:DURATION=0.05,URI="' + prefix + '_part' + n + '.mp4?token=private-' + n + '"' + suffix;
}

test('count is bounded across groups, including before the first HTTP request', async t => {
  let requests = 0;
  await mock(t, () => { requests++; });
  for (const n of [-1, 0.1, 13, '2', NaN]) await assert.rejects(startAudience(n), RangeError);
  const nobody = await startAudience(0);
  assert.deepEqual((await nobody.stop()).perViewer, []);
  const a = await startAudience(12);
  await assert.rejects(startAudience(1), RangeError);
  const [first, second] = await Promise.all([a.stop(), a.stop()]);
  assert.deepEqual(first, second);
  assert.equal(first.viewers, 12);
  assert.equal(requests, 0);
});

test('each viewer joins at the live edge, tracks the cursor and cancels blocked reads', async t => {
  const sessions = new Map(), problems = [];
  let blocked = 0, closed = 0;
  await mock(t, (url, req, res) => {
    const cookie = req.headers.cookie;
    if (url.pathname === '/live/index.m3u8' && !url.search) {
      const session = 'private-' + sessions.size;
      sessions.set('sid=' + session, {session, init: 0, parts: [], reloads: []});
      res.writeHead(302, {'Set-Cookie': 'sid=' + session + '; Path=/live/; HttpOnly',
        Location: 'index.m3u8?check=private-test'}).end();
      return;
    }
    const s = sessions.get(cookie);
    if (!s) {
      problems.push('missing cookie');
      return res.writeHead(403).end();
    }
    if (url.pathname === '/live/index.m3u8')
      return res.end('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=4000000\nvideo.m3u8?session=' + s.session);
    if (url.pathname === '/live/video.m3u8') {
      if (url.searchParams.get('session') !== s.session) problems.push('wrong session');
      s.reloads.push([url.searchParams.get('_HLS_msn'), url.searchParams.get('_HLS_part')]);
      if (s.reloads.length === 4) {
        blocked++;
        res.on('close', () => { closed++; });
        res.writeHead(200).flushHeaders(); // deliberately no body
        return;
      }
      const lines = ['#EXT-X-MAP:URI="init.mp4?token=private-map"', part(20), part(21), part(22),
        '#EXTINF:0.15,', 'old.mp4', part(23)];
      if (s.reloads.length > 1)
        lines.push(part(24), part(25), '#EXTINF:0.15,', 'complete.mp4', part(26));
      lines.push('#EXT-X-PRELOAD-HINT:TYPE=PART,URI="not-ready.mp4"');
      return res.end(media(40, lines.join('\n')).replaceAll('private-', 'private-' + s.reloads.length + '-'));
    }
    if (url.pathname === '/live/init.mp4') {
      s.init++;
      return res.end('init');
    }
    const match = url.pathname.match(/stream_part(\d+)\.mp4$/);
    if (!match) problems.push('requested a segment or preload hint');
    else s.parts.push(Number(match[1]));
    res.end('data');
  });
  const group = await startAudience(2);
  t.after(() => group.stop());
  await until(() => blocked === 2);
  const before = performance.now();
  const report = await group.stop();
  assert.ok(performance.now() - before < 1000, 'stop must not wait for blocking reload timeout');
  await until(() => closed === 2);
  assert.equal(sessions.size, 2);
  assert.deepEqual(problems, []);
  for (const s of sessions.values()) {
    assert.equal(s.init, 1);
    assert.deepEqual(s.parts, [23, 24, 25, 26]);
    assert.deepEqual(s.reloads, [[null, null], ['41', '1'], ['42', '1'], ['42', '1']]);
  }
  assert.equal(report.errors, 0);
  assert.equal(report.parts, 8);
  assert.equal(report.bytes, 32);
  assert.equal(report.viewers, 2);
  assert.doesNotMatch(JSON.stringify(report), /private-|session=|token=/);
  assert.deepEqual(JSON.parse(JSON.stringify(report)), report);
  for (const v of report.perViewer) {
    assert.equal(v.ignoredAtJoin, 3);
    assert.equal(v.skipped, 0);
    assert.deepEqual(v.history.map(p => p.part), [23, 24, 25, 26]);
    assert.ok(v.firstPartMs <= report.durationMs);
  }
});

test('expired, declared, failed and truncated parts stay visible after recovery', async t => {
  let polls = 0;
  const attempts = [];
  await mock(t, (url, req, res) => {
    if (url.pathname === '/live/index.m3u8')
      return res.end('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nmedia.m3u8');
    if (url.pathname === '/live/media.m3u8') {
      switch (++polls) {
        case 1: return res.writeHead(503).end('private-failure');
        case 2: return res.end(media(1, part(4)));
        case 3: return res.end(media(2, [part(7, ',GAP=YES'), part(8), part(9), part(10)].join('\n')));
        case 4: return res.end(media(2, [part(7), part(8), part(9), part(10)].join('\n')));
        case 5: return res.end(media(0, [part(1, '', 'new'), part(2, '', 'new')].join('\n')));
        case 6: return res.end(media(2, part(10)));
        default: return;
      }
    }
    const n = Number(url.pathname.match(/part(\d+)/)?.[1]);
    attempts.push(n);
    if (n === 8) return res.writeHead(404).end('private-failure');
    if (n === 9) {
      res.writeHead(200, {'Content-Length': 32, Connection: 'close'});
      return res.end('partial');
    }
    res.end('ok');
  });
  const group = await startAudience(1);
  t.after(() => group.stop());
  await until(() => polls === 7);
  const report = await group.stop();
  const [v] = report.perViewer;
  assert.deepEqual(attempts, [4, 8, 9, 10, 2]);
  assert.equal(report.parts, 3);
  assert.equal(report.bytes, 6);
  assert.equal(report.errors, 7);
  assert.equal(v.skipped, 5);
  assert.deepEqual(v.gaps.map(g => [g.from, g.to]), [[5, 6], [7, 7], [8, 8], [9, 9]]);
  assert.deepEqual(v.errors.filter(e => e.status).map(e => e.status), [503, 404]);
  assert.equal(v.errors.at(-2).reason, 'stream_change');
  assert.equal(v.errors.at(-1).reason, 'stale_stream');
  assert.equal(v.history.at(-1).epoch, 2);
  assert.doesNotMatch(JSON.stringify(report), /private/);
});

test('a started client with no samples is visible even on an early stop', async t => {
  let pending = false;
  await mock(t, () => { pending = true; });
  const group = await startAudience(1);
  t.after(() => group.stop());
  await until(() => pending);
  const report = await group.stop();
  assert.equal(report.errors, 1);
  assert.equal(report.perViewer[0].errors[0].reason, 'no_parts');
  assert.equal(report.perViewer[0].firstPartMs, null);
});

test('a frozen HTTP 200 playlist cannot silently simulate progress', async t => {
  let polls = 0, downloads = 0, starts = 0;
  await mock(t, (url, req, res) => {
    if (url.pathname === '/live/index.m3u8') {
      starts++;
      return res.end('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nvideo.m3u8');
    }
    if (url.pathname === '/live/video.m3u8') {
      polls++;
      return res.end(media(12, part(93)).replace('CAN-BLOCK-RELOAD=YES', 'CAN-BLOCK-RELOAD=NO'));
    }
    downloads++;
    res.end('data');
  });
  const group = await startAudience(1);
  t.after(() => group.stop());
  await until(() => starts === 2, 5500);
  const report = await group.stop();
  assert.equal(downloads, 1);
  assert.ok(polls > 1 && polls < 100);
  assert.equal(report.parts, 1);
  assert.equal(report.perViewer[0].errors[0].reason, 'stalled');
});

test('rejects off-origin redirects before another HTTP request', async t => {
  let calls = 0;
  await mock(t, (_, req, res) => {
    calls++;
    res.writeHead(302, {Location: 'http://127.0.0.1:1/live/?token=private-test'}).end();
  });
  const group = await startAudience(1);
  t.after(() => group.stop());
  await until(() => calls >= 2);
  const report = await group.stop();
  assert.ok(report.errors > 0);
  assert.equal(report.perViewer[0].errors[0].reason, 'unsafe_uri');
  assert.equal(report.parts, 0);
  assert.doesNotMatch(JSON.stringify(report), /private/);
});
