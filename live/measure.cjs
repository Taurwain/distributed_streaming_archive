/* Run from the repository root with Node.js. The browser only sees loopback. */
'use strict';
const fs = require('node:fs');
const { execFileSync } = require('node:child_process');
const { createHash } = require('node:crypto');
const { homedir } = require('node:os');
const { resolve } = require('node:path');
const resolver = { paths: [resolve('.local/live'), __dirname, '/usr/lib'] };
const { chromium } = require(require.resolve('playwright', resolver));
const playwright = require(require.resolve('playwright/package.json', resolver));
const shellDir = process.env.PLAYWRIGHT_BROWSERS_PATH || homedir() + '/.cache/ms-playwright';
const shell = process.env.LIVE_CHROMIUM || (fs.existsSync(chromium.executablePath())
  ? chromium.executablePath()
  : fs.readdirSync(shellDir).filter(x => /^chromium_headless_shell-\d+$/.test(x)).sort().reverse()
    .map(x => shellDir + '/' + x + '/chrome-headless-shell-linux64/chrome-headless-shell').find(fs.existsSync));
const player = '.local/tools/hls.min.js';
const origin = 'http://127.0.0.1:18080';
const stream = 'http://127.0.0.1:18888/live/index.m3u8';
const seconds = Number(process.argv[2] || 30);
const repeats = Number(process.argv[3] || 3);
// Keep this profile in sync with the live branch of web/player.js.
const profile = { lowLatencyMode: true, maxBufferLength: 10, maxMaxBufferLength: 20, backBufferLength: 20 };
const sha = path => createHash('sha256').update(fs.readFileSync(path)).digest('hex');
const redact = s => s.replace(/session=[^&\s"]+/g, 'session=REDACTED');

async function observe({ stream, seconds, profile, sampleAtRead = false }) {
  const video = document.querySelector('video');
  const canvas = document.createElement('canvas');
  canvas.width = 1152;
  canvas.height = 1;
  const ctx = canvas.getContext('2d', { willReadFrequently: true });

  function decode() {
    ctx.drawImage(video, 64, 643, 1152, 1, 0, 0, 1152, 1);
    const pixels = ctx.getImageData(0, 0, 1152, 1).data;
    let ms = 0, crc = 65535, checksum = 0;
    for (let i = 0; i < 64; i++) {
      const green = pixels[4 * (18 * i + 7) + 1];
      if (green > 104 && green < 192) return null;
      const bit = Number(green >= 192);
      if (i < 48) {
        ms = ms * 2 + bit;
        const feedback = (crc >> 15) ^ bit;
        crc = ((crc << 1) & 65535) ^ (feedback ? 0x1021 : 0);
      } else {
        checksum = checksum * 2 + bit;
      }
    }
    return checksum === crc ? ms : null;
  }

  const rows = [], events = [], errors = [];
  const hls = profile ? new Hls(profile) : null;
  const started = performance.now();
  const clockError = () => Date.now() - (performance.timeOrigin + performance.now());
  const clockStart = clockError();
  const elapsed = () => performance.now() - started;
  let first = null, waiting = null, stallMs = 0, fatal = false;
  function resume() {
    if (waiting !== null) stallMs += elapsed() - waiting;
    waiting = null;
  }
  for (const type of ['waiting', 'playing', 'stalled', 'seeking', 'seeked', 'pause', 'error']) {
    video.addEventListener(type, () => {
      events.push({ type, ms: elapsed(), currentTime: video.currentTime });
      if (type === 'waiting' && first !== null && waiting === null) waiting = elapsed();
      if (type === 'playing') resume();
      if (type === 'error') fatal = true;
    });
  }
  hls?.on(Hls.Events.ERROR, (_, e) => {
    errors.push({ ms: elapsed(), type: e.type, detail: e.details, fatal: e.fatal });
    if (e.fatal) fatal = true;
  });
  const absolute = t => Math.round((performance.timeOrigin + t) * 10) / 10;
  function capture(now, metadata) {
    if (first === null) first = metadata.expectedDisplayTime - started;
    const source = decode();
    // The video element may advance between the callback's expectedDisplayTime
    // and drawImage(). In readout mode timestamp the actual read of these pixels.
    const readout = absolute(performance.now());
    const display = absolute(metadata.expectedDisplayTime);
    rows.push({
      frame: metadata.presentedFrames, media_s: metadata.mediaTime, source_ms: source,
      submit_ms: absolute(metadata.presentationTime), display_ms: display, callback_ms: absolute(now),
      ...(sampleAtRead ? {readout_ms:readout} : {}),
      latency_ms: source === null ? null : Math.round(((sampleAtRead ? readout : display) - source) * 10) / 10
    });
    video.requestVideoFrameCallback(capture);
  }
  video.requestVideoFrameCallback(capture);
  if (hls) {
    hls.loadSource(stream);
    hls.attachMedia(video);
  } else {
    await window.startWhep(video);
  }
  video.play().catch(e => { errors.push({ type: e.name, fatal: true }); fatal = true; });
  while (!fatal && (first === null ? elapsed() < 15000 : elapsed() < first + seconds * 1000)) {
    await new Promise(resolve => setTimeout(resolve, 25));
  }
  resume();
  const playMs = first === null ? 0 : elapsed() - first;
  const quality = video.getVideoPlaybackQuality();
  return { rows, events, errors, startEpochMs: absolute(started), startupMs: first, playMs,
    stallMs, dropped: quality.droppedVideoFrames, total: quality.totalVideoFrames,
    clockStart, clockEnd: clockError(), width: video.videoWidth, height: video.videoHeight,
    hlsJs: hls ? Hls.version : undefined, fatal };
}

function summarize(sample, duration = seconds) {
  const { rows, ...summary } = sample;
  const values = rows.map(r => r.latency_ms).filter(v => v !== null).sort((a, b) => a - b);
  const quantile = p => values[Math.ceil(p * values.length) - 1] ?? null;
  const gaps = rows.slice(1).map((r, i) => r.display_ms - rows[i].display_ms);
  const maxGapMs = Math.max(0, ...gaps, sample.startEpochMs + sample.startupMs + sample.playMs
    - (rows.at(-1)?.display_ms || sample.startEpochMs));
  const stallPct = sample.playMs ? sample.stallMs / sample.playMs * 100 : null;
  const valid = !sample.fatal && sample.width === 1280 && sample.height === 720 &&
    values.length >= 0.9 * duration * 30 && values.length === rows.length && values[0] >= 0 &&
    Math.abs(sample.clockEnd - sample.clockStart) < 5;
  return { ...summary, frames: rows.length, validFrames: values.length,
    minMs: values[0], p50Ms: quantile(.50), p95Ms: quantile(.95), maxMs: values.at(-1),
    stallPct, maxGapMs: Math.round(maxGapMs * 10) / 10, gapsOver250: gaps.filter(g => g > 250).length,
    integrity: valid ? 'pass' : 'fail',
    pilot: valid && quantile(.95) <= 5000 && sample.startupMs <= 3000 && stallPct <= 1 ? 'pass' : 'fail' };
}

async function run(browser, dir, i) {
  const media = await require('./probe.cjs')(stream, origin);
  const page = await browser.newPage({ serviceWorkers: 'block', viewport: { width: 1280, height: 720 } });
  let manifest = '', partRequests = 0;
  const networkErrors = [];
  page.on('console', m => { if (m.type() === 'error') console.error(redact(m.text())); });
  page.on('requestfailed', req => {
    if (req.failure()?.errorText !== 'net::ERR_ABORTED')
      networkErrors.push([new URL(req.url()).pathname, req.failure()?.errorText]);
  });
  page.on('pageerror', e => networkErrors.push(e.message));
  page.on('response', async res => {
    const url = new URL(res.url());
    if (url.origin !== new URL(stream).origin) return;
    if (res.status() >= 400) networkErrors.push([url.pathname, res.status()]);
    if (res.ok() && /_part\d+\.mp4/.test(url.pathname)) partRequests++;
    if (res.ok() && !manifest && url.pathname.endsWith('_stream.m3u8')) {
      try { manifest = redact(await res.text()); } catch { /* another reload will follow */ }
    }
  });
  // Navigate over real loopback so Chromium can classify the address space.
  // If the UI is up, open its local static script as a document, then replace the DOM.
  const http = require('node:http');
  const server = http.createServer((_, res) => res.end('<!doctype html>'));
  await new Promise((ok, reject) => {
    server.once('error', e => e.code === 'EADDRINUSE' ? ok() : reject(e));
    server.listen(18080, '127.0.0.1', ok);
  });
  try {
    await page.goto(origin + '/vendor/hls.min.js', { waitUntil: 'domcontentloaded' });
  } finally { if (server.listening) server.close(); }
  await page.setContent('<!doctype html><body style="margin:0;background:#070e19"><video muted playsinline></video></body>');
  await page.addScriptTag({ path: player });
  const sample = await page.evaluate(observe, { stream, profile, seconds });
  const result = { ...summarize(sample), partRequests, networkErrors, media };
  if (media.status !== "pass" || !partRequests || networkErrors.length || !manifest.includes('#EXT-X-PART:')) result.pilot = 'fail';
  const csv = ['frame,media_s,source_ms,submit_ms,display_ms,callback_ms,latency_ms',
    ...sample.rows.map(row => Object.values(row).join(','))].join('\n');
  fs.writeFileSync(dir + '/frames-' + i + '.csv', csv + '\n');
  fs.writeFileSync(dir + '/playlist-' + i + '.m3u8', manifest);
  if (i === 1 && sample.rows.length) await page.screenshot({path: dir + '/chromium.png'});
  await page.close();
  return result;
}

module.exports = { observe, summarize, chromium, shell };

if (require.main === module) (async () => {
  if (!Number.isInteger(seconds) || seconds < 1 || !Number.isInteger(repeats) || repeats < 1)
    throw Error('usage: node live/measure.cjs [seconds] [repeats]');
  const created = new Date().toISOString();
  const dir = 'reports/live/' + created.replace(/[:.]/g, '-');
  fs.mkdirSync(dir, {recursive: true});
  console.log(dir);
  const config = { created, stream, origin, profile, seconds, repeats,
    node: process.version, mediaMtxArchiveSha256: sha(".local/live/mediamtx_v1.22.1_linux_amd64.tar.gz"),
    uiPlayerSha256: fs.existsSync('web/player.js') ? sha('web/player.js') : undefined,
    harnessSha256: sha(__filename), probeSha256: sha('live/probe.cjs'),
    playwright: playwright.version, hlsSha256: sha(player), configSha256: sha('live/mediamtx.yml'),
    generatorSha256: sha('live/telemetry.py'), scriptSha256: sha('scripts/live.sh'),
    ffmpeg: execFileSync('ffmpeg', ['-version'], {encoding:'utf8'}).split('\n')[0],
    mediaMtx: execFileSync('.local/live/mediamtx', ['--version'], {encoding:'utf8'}).trim() };
  const browser = await chromium.launch({ executablePath: shell, headless: true });
  const report = { config: { ...config, chromium: browser.version() }, runs: [] };
  try {
    for (let i = 1; i <= repeats; i++) {
      const r = await run(browser, dir, i);
      report.runs.push(r);
      fs.writeFileSync(dir + '/summary.json', JSON.stringify(report, null, 2) + '\n');
      console.log(i, r.pilot, r.validFrames, r.p50Ms, r.p95Ms, r.startupMs, r.stallPct, r.errors);
      if (r.pilot === 'fail') process.exitCode = 1;
    }
  } catch (e) {
    report.failure = redact(String(e));
    fs.writeFileSync(dir + '/summary.json', JSON.stringify(report, null, 2) + '\n');
    throw e;
  } finally { await browser.close(); }
})().catch(err => { console.error(redact(String(err))); process.exitCode = 1; });
