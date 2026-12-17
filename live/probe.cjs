'use strict';
// Fetch consecutive complete fMP4 segments and inspect the actual encoded pictures.
const {execFileSync} = require('node:child_process');

module.exports = async function probe(stream, origin) {
  async function get(name) {
    const url = new URL(name, stream);
    if (url.origin !== new URL(stream).origin) throw Error('Unexpected non-local URI');
    const res = await fetch(url, {headers: {Origin: origin}, redirect:'manual', signal: AbortSignal.timeout(6000)});
    if (res.headers.get('access-control-allow-origin') !== origin) throw Error('Missing CORS header');
    if (res.status === 302 && !url.search) return get(res.headers.get('location'));
    if (!res.ok) throw Error('HLS HTTP ' + res.status);
    return Buffer.from(await res.arrayBuffer());
  }
  const master = (await get(stream)).toString();
  const playlist = (await get(master.match(/^[^#\s].+\.m3u8.*$/m)[0])).toString();
  const init = await get(playlist.match(/^#EXT-X-MAP:URI="([^"]+)"/m)[1]);
  const parts = [...playlist.matchAll(/^#EXT-X-PART:DURATION=([\d.]+)/gm)].map(m => Number(m[1]));
  const segments = [...playlist.matchAll(/^#EXTINF:([\d.]+),.*\r?\n([^\s]+)/gm)].slice(-3);
  const fragments = await Promise.all(segments.map(m => get(m[2])));
  const data = JSON.parse(execFileSync('ffprobe', ['-v', 'error', '-of', 'json',
    '-show_entries', 'stream=codec_name,profile,width,height,has_b_frames,r_frame_rate:frame=key_frame,pict_type',
    '-i', 'pipe:0'], {input: Buffer.concat([init, ...fragments])}));
  const keys = data.frames.flatMap((f, i) => f.key_frame ? [i] : []);
  const durations = segments.map(m => Number(m[1]));
  const bytes = fragments.map(b => b.length);
  const streamInfo = data.streams[0];
  const passed = keys.join() === '0,30,60' && data.frames.length === 90 &&
    durations.every(x => x === 1) && parts.length > 0 && parts.every(x => x === .2) &&
    streamInfo.has_b_frames === 0 && streamInfo.r_frame_rate === '30/1' &&
    streamInfo.codec_name === 'h264' && streamInfo.width === 1280 && streamInfo.height === 720;
  return {status: passed ? 'pass' : 'fail', streamInfo, keys, frames: data.frames.length,
    parts, durations, bytes, bitrateBps: Math.round(bytes.reduce((a,b) => a+b)*8 / durations.reduce((a,b) => a+b))};
};
