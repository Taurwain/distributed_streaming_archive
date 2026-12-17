'use strict';
// Local WHEP receive-only probe. No capture devices, STUN/TURN providers or signaling outside loopback.
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const {setTimeout: delay} = require('node:timers/promises');
const {observe, summarize, chromium, shell} = require('./measure.cjs');
const dir = 'reports/live/webrtc-' + new Date().toISOString().replace(/[:.]/g, '-');
const seconds = 15;

async function startWhep(video) {
  const pc = new RTCPeerConnection({iceServers: []});
  pc.addTransceiver('video', {direction: 'recvonly'});
  pc.ontrack = event => { video.srcObject = new MediaStream([event.track]); };
  const offer = await pc.createOffer();
  await pc.setLocalDescription(offer);
  const response = await fetch('/live/whep', {
    method: 'POST', headers: {'Content-Type':'application/sdp'}, body: offer.sdp
  });
  if (response.status !== 201) throw Error('WHEP HTTP ' + response.status);
  const answer = await response.text();
  const candidates = answer.split(/\r?\n/).filter(s => s.startsWith('a=candidate:'));
  if (!candidates.length || candidates.some(line => line.split(' ')[4] !== '127.0.0.1'))
    throw Error('Expected only loopback ICE candidates');
  await pc.setRemoteDescription({type:'answer', sdp: answer});
  window.receiver = pc;
}

module.exports = {startWhep};

if (require.main === module) (async () => {
  fs.mkdirSync(dir);
  console.log(dir);
  const log = '.local/live/whep.log';
  const descriptor = fs.openSync(log, 'w');
  const server = spawn('.local/live/mediamtx', ['live/whep.yml'], {
    env: {PATH: process.env.PATH}, stdio: ['ignore', descriptor, descriptor]
  });
  fs.closeSync(descriptor);
  let browser;
  try {
    for (let n = 0; n < 60 && !fs.readFileSync(log, 'utf8').includes('stream is available'); n++) {
      if (server.exitCode !== null) throw Error('MediaMTX failed to start');
      await delay(100);
    }
    if (!fs.readFileSync(log, 'utf8').includes('stream is available')) throw Error('No RTMP track');
    browser = await chromium.launch({executablePath: shell, headless: true,
      args: ['--allow-loopback-in-peer-connection', '--disable-features=WebRtcHideLocalIpsWithMdns']});
    const page = await browser.newPage();
    await page.goto('http://127.0.0.1:18889/live/whep', {waitUntil:'domcontentloaded'});
    await page.setContent('<!doctype html><body style="margin:0"><video muted playsinline></video></body>');
    await page.addScriptTag({content: 'window.startWhep = ' + startWhep.toString()});
    const sample = await page.evaluate(observe, {seconds, profile:null});
    const result = summarize(sample, seconds);
    const {pilot, ...details} = result;
    const transport = await page.evaluate(async () => {
      const stats = await window.receiver.getStats();
      const pair = [...stats.values()].find(s => s.type === 'candidate-pair' && s.nominated);
      const remote = pair && stats.get(pair.remoteCandidateId);
      return {state: window.receiver.connectionState, protocol: remote?.protocol,
        loopback: remote?.address === '127.0.0.1', bytes: pair?.bytesReceived};
    });
    const pass = details.integrity === 'pass' && transport.loopback && details.p95Ms <= 500;
    const report = {protocol: 'WHEP', source: 'loopback RTMP pull', seconds,
      chromium: browser.version(), transport, ...details, experimental500ms: pass ? 'pass' : 'fail'};
    fs.writeFileSync(dir+'/summary.json', JSON.stringify(report,null,2)+'\n');
    const csv = ['frame,media_s,source_ms,submit_ms,display_ms,callback_ms,latency_ms',
      ...sample.rows.map(row => Object.values(row).join(','))].join('\n');
    fs.writeFileSync(dir+'/frames.csv',csv+'\n');
    console.log(report);
    if (!pass) process.exitCode = 1;
  } finally {
    if (browser) await browser.close();
    if (server.exitCode === null) server.kill();
  }
})().catch(err => {
  fs.writeFileSync(dir+'/error.txt', String(err)+'\n');
  console.error(err);
  process.exitCode = 1;
});
