'use strict';
// The same 720p source goes to four loopback readers. Each repeat gets new
// browser contexts. Save the raw frame observations even on a failed check.
const fs = require('node:fs');
const {join} = require('node:path');
const {execFileSync} = require('node:child_process');
const {createHash} = require('node:crypto');
const {setTimeout: delay} = require('node:timers/promises');
const {observe, summarize, chromium, shell} = require('./measure.cjs');
const {startWhep} = require('./webrtc.cjs');
const names = ['hls4','hls1','ll','rtc'];
const player = '.local/tools/hls.min.js';
const lab = '.local/live-comparison/environment.json';
const sha = path => createHash('sha256').update(fs.readFileSync(path)).digest('hex');
const strip = s => s.replace(/session=[^&\s"]+/gi,'session=REDACTED');
const write = (p,data) => fs.writeFileSync(p,JSON.stringify(data,null,2)+'\n');
const config = name => name==='rtc' ? null : {
  lowLatencyMode:name==='ll', maxBufferLength:10, maxMaxBufferLength:20, backBufferLength:20
};
const origin = name => 'http://127.0.0.1:' + (19881+names.indexOf(name));
const stream = name => origin(name)+'/live/index.m3u8';

async function setup(browser,name) {
  const page = await browser.newPage({serviceWorkers:'block', viewport:{width:1280,height:720}});
  const failures = [];
  let manifest='', parts=0, segments=0;
  page.on('pageerror', e => failures.push(strip(e.message)));
  page.on('requestfailed', req => {
    const err = req.failure()?.errorText;
    if (err!=='net::ERR_ABORTED') failures.push([new URL(req.url()).pathname,err]);
  });
  page.on('response', async res => {
    const path = new URL(res.url()).pathname;
    if (path==='/live/whep' && res.request().method()==='GET') return;
    if (res.status()>=400) failures.push([path,res.status()]);
    if (!res.ok()) return;
    if (/_part\d+\.mp4$/.test(path)) parts++;
    if (/_seg\d+\.mp4$/.test(path)) segments++;
    if (!manifest && path.endsWith('_stream.m3u8')) {
      try {manifest=strip(await res.text());} catch { /* next playlist */ }
    }
  });
  // Serve a blank document through Chromium interception on each reader's
  // own origin. All actual media, playlists, ICE and signaling are real.
  const doc = origin(name)+'/lab-document';
  await page.route(doc, route=>route.fulfill({contentType:'text/html',
    body:'<!doctype html><body style="margin:0"><video muted playsinline></video></body>'}));
  await page.goto(doc);
  await page.addScriptTag({path:player});
  if (name==='rtc') await page.addScriptTag({content:'window.startWhep = '+startWhep.toString()});
  return {page, name, network:()=>({manifest,parts,segments,failures})};
}

async function receive(reader, seconds, dir, screenshot) {
  const {name,page,network} = reader;
  const sample = await page.evaluate(observe,{stream:stream(name),profile:config(name),seconds,sampleAtRead:true});
  const {pilot, ...r} = summarize(sample,seconds);
  const csv=['frame,media_s,source_ms,submit_ms,display_ms,callback_ms,readout_ms,latency_ms',
    ...sample.rows.map(row=>Object.values(row).join(','))].join('\n');
  fs.writeFileSync(join(dir,name+'.csv'),csv+'\n');
  const {manifest,parts,segments,failures} = network();
  let transport;
  if (name==='rtc') {
    transport = await page.evaluate(async () => {
      const stats = await window.receiver.getStats();
      const p=[...stats.values()].find(s=>s.type==='candidate-pair' && s.nominated);
      const remote = p && stats.get(p.remoteCandidateId);
      const incoming=[...stats.values()].find(s=>s.type==='inbound-rtp' && s.kind==='video');
      return {state:window.receiver.connectionState,protocol:remote?.protocol,bytes:p?.bytesReceived,
        loopback:remote?.address==='127.0.0.1',lost:incoming?.packetsLost,
        codec:stats.get(incoming?.codecId)?.mimeType, freezes:incoming?.freezeCount};
    });
    transport.valid=transport.state==='connected' && transport.loopback && transport.bytes>0
      && transport.codec==='video/H264';
  } else {
    fs.writeFileSync(join(dir,name+'.m3u8'),manifest);
    const durations=[...manifest.matchAll(/^#EXTINF:([\d.]+)/gm)].map(m=>Number(m[1]));
    const pieces=[...manifest.matchAll(/^#EXT-X-PART:DURATION=([\d.]+)/gm)].map(m=>Number(m[1]));
    const valid = durations.length>=3 && durations.every(n=>n===(name==='hls4'?4:1))
      && (name==='ll' ? parts>0 && pieces.length>0 && pieces.every(n=>n===.2)
                       : parts===0 && pieces.length===0 && segments>0);
    transport={parts,segments,durations,pieces,valid};
  }
  const ok=r.integrity==='pass' && transport.valid && !failures.length && r.playMs>=seconds*1000;
  const result={name,seconds,...r,failures,transport,check:ok?'pass':'fail'};
  write(join(dir,name+'.json'),result);
  if(screenshot && sample.rows.length) await page.screenshot({path:join(dir,name+'.png')});
  console.log(name,result.check,r.validFrames,r.p50Ms,r.p95Ms,r.startupMs,r.stallPct,
    transport.valid,failures.length,r.errors.length);
  return result;
}

async function round(browser,dir,seconds,index,profiles) {
  fs.mkdirSync(dir);
  const readers=[];
  try {
    for(const name of profiles) readers.push(await setup(browser,name));
    const completed=await Promise.allSettled(readers.map(r=>receive(r,seconds,dir,index===1)));
    const runs=completed.map((r,i)=>r.status==='fulfilled'?r.value:
      {name:profiles[i],check:'fail',error:strip(String(r.reason))});
    for(const run of runs) if(run.error) console.error(run);
    return runs;
  } finally {await Promise.all(readers.map(r=>r.page.close()));}
}

async function main() {
  const [mode,out]=process.argv.slice(2);
  if(!['smoke','compare','load'].includes(mode)||!out) throw Error('usage: node live/compare.cjs smoke|compare|load <new directory>');
  const seconds=mode==='smoke'?12:60, count=mode==='compare'?3:1;
  const env=JSON.parse(fs.readFileSync(lab));
  if (env.sourceCode!==sha('live/lab.py')) throw Error('Lab version changed, restart lab first');
  fs.mkdirSync(out);
  const browser=await chromium.launch({executablePath:shell,headless:true,
    args:['--allow-loopback-in-peer-connection','--disable-features=WebRtcHideLocalIpsWithMdns',
      '--disable-background-timer-throttling','--disable-renderer-backgrounding']});
  const files=['live/compare.cjs','live/measure.cjs','live/webrtc.cjs','live/lab.py',player,'.local/live/mediamtx'];
  if(mode==='load')files.push('live/audience.cjs');
  const report={mode,created:new Date().toISOString(),seconds,count,env,chromium:browser.version(),
    latency:'readout_ms - source_ms',startup:'expected first display - player start',
    node:process.version,profiles:Object.fromEntries(names.map(k=>[k,config(k)])),
    sha256:Object.fromEntries(files.map(x=>[x,sha(x)])),
    ffmpeg:execFileSync('ffmpeg',['-version'],{encoding:'utf8'}).split('\n')[0],
    mediaMtx:execFileSync('.local/live/mediamtx',['--version'],{encoding:'utf8'}).trim(),rounds:[]};
  const save=()=>write(join(out,'summary.json'),report);
  try {
    if(mode==='load') {
      const {startAudience}=require('./audience.cjs');
      const dir=join(out,'step');
      fs.mkdirSync(dir);
      const reader=await setup(browser,'ll');
      const probe=receive(reader,120,dir,false);
      probe.catch(()=>{});
      await delay(30000);
      report.loadStartMs=Date.now();
      const group=await startAudience(12);
      try {await delay(60000);}
      finally {
        report.loadEndMs=Date.now();
        report.audience=await group.stop();
        save();
      }
      report.rounds.push([await probe]);
      await reader.page.close();
    } else {
      for(let i=1;i<=count;i++) {
        console.log('round',i,new Date().toISOString());
        report.rounds.push(await round(browser,join(out,'round-'+i),seconds,i,names));
        save();
      }
    }
    if(!report.rounds.flat().every(r=>r.check==='pass')) process.exitCode=1;
  } catch(e) {report.failure=strip(String(e));throw e;}
  finally {save(); await browser.close();}
}
main().catch(e=>{console.error(strip(String(e)));process.exitCode=1;});
