/*
 * const {startAudience} = require('./live/audience.cjs');
 * const audience = await startAudience(6);  // schedules clients, does not await HTTP
 * const report = await audience.stop();   // idempotent, cancels even a blocking reload
 *
 * Report (plain JSON). All ms are monotonic offsets from start or elapsed times.
 * durationMs ends at the stop request. viewers counts scheduled clients, including
 * failures. bytes and parts sum complete, nonempty HTTP 200 part bodies only
 * (no manifests, init, headers or partial transfers). errors sums perViewer.errors
 * lengths: one event per bad request, invalid playlist, missing range, declared
 * gap, stream change or stall. A failed part is both an error and a gap, counted
 * once in errors. Cancellation by stop is not a request error. A viewer that
 * started HTTP but received no parts and no other errors gets one no_parts event.
 *
 * perViewer[]: id (1-based), bytes, parts, firstPartMs (null until first success),
 * requests by stage (including redirects), ignoredAtJoin (old entries intentionally
 * skipped), skipped (known missing/failed parts), history[], gaps[], errors[].
 * history: {ms, epoch, part, msn, index, bytes, requestMs} for each success.
 * part is MediaMTX's stream-wide part number; msn/index are HLS segment sequence
 * and zero-based part within it. epoch starts at 1 and changes on a new stream.
 * gaps: {ms, epoch, from, to, reason}, inclusive. No loss estimate across epochs.
 * errors: {ms, epoch, stage, reason, status?, part?}. No URLs, cookies, response
 * bodies or raw exceptions are retained. This measures HTTP delivery, not playback.
 */
'use strict';

const http = require('node:http');
const {performance} = require('node:perf_hooks');
const {setTimeout: delay} = require('node:timers/promises');

const master = new URL('http://127.0.0.1:19883/live/index.m3u8');
const maxViewers = 12;
const timeoutMs = 3000;
let active = 0;

class Failure extends Error {
  constructor(reason, status) {
    super(reason);
    this.status = status;
  }
}

function local(ref, base) {
  if (!ref) throw new Failure('missing_uri');
  let url;
  try { url = new URL(ref, base); } catch { throw new Failure('invalid_uri'); }
  if (url.origin !== master.origin || url.username || url.password || !url.pathname.startsWith('/live/'))
    throw new Failure('unsafe_uri');
  return url;
}

function client(stats, signal) {
  // A session must not share connections or cookies with other viewers.
  const agent = new http.Agent({keepAlive: true, maxSockets: 1, maxFreeSockets: 1});
  const cookies = new Map();

  async function get(stage, url) {
    const text = stage === 'master' || stage === 'playlist';
    const deadline = AbortSignal.timeout(timeoutMs);
    const cancel = AbortSignal.any([signal, deadline]);
    try {
      for (let hop = 0; hop <= 3; hop++) {
        cancel.throwIfAborted();
        const headers = {'Cache-Control': 'no-cache'};
        if (cookies.size) headers.Cookie = [...cookies.values()].join('; ');
        stats.requests[stage]++;
        const res = await new Promise((resolve, reject) => {
          http.get(url, {agent, headers, signal: cancel}, resolve).once('error', reject);
        });
        for (const cookie of res.headers['set-cookie'] || []) {
          const pair = cookie.split(';', 1)[0];
          const eq = pair.indexOf('=');
          if (eq > 0) cookies.set(pair.slice(0, eq), pair);
        }
        if ([301, 302, 303, 307, 308].includes(res.statusCode)) {
          res.destroy();
          url = local(res.headers.location, url);
          continue;
        }
        if (res.statusCode !== 200) {
          res.destroy();
          throw new Failure('http', res.statusCode);
        }
        let bytes = 0;
        const chunks = [];
        for await (const chunk of res) {
          bytes += chunk.length;
          if (text) {
            if (bytes > 1024 * 1024) throw new Failure('manifest_too_large');
            chunks.push(chunk);
          }
        }
        if (!res.complete || !bytes) throw new Failure('incomplete_body');
        if (!text) {
          if (/^(text\/|application\/json)/i.test(res.headers['content-type'] || ''))
            throw new Failure('unexpected_content_type');
          return {bytes};
        }
        const lines = Buffer.concat(chunks).toString('utf8').trim().split(/\r?\n/);
        if (lines[0] !== '#EXTM3U') throw new Failure('invalid_manifest');
        return {url, lines};
      }
      throw new Failure('redirect_limit');
    } catch (err) {
      if (deadline.aborted) throw new Failure('timeout');
      if (err instanceof Failure) throw err;
      const codes = ['ECONNRESET', 'ECONNREFUSED', 'EPIPE', 'ETIMEDOUT', 'ERR_STREAM_PREMATURE_CLOSE'];
      throw new Failure(codes.includes(err.code) ? err.code : 'transport');
    }
  }
  return {get, close: () => agent.destroy()};
}

function parseMedia({url, lines}) {
  const attr = line => local(line.match(/\bURI="([^"]+)"/)?.[1], url);
  const items = [];
  let msn = 0, index = 0, block = false, period = 200, init;
  for (const line of lines) {
    if (line.startsWith('#EXT-X-MEDIA-SEQUENCE:')) {
      msn = Number(line.split(':')[1]);
      if (!Number.isSafeInteger(msn) || msn < 0) throw new Failure('invalid_sequence');
    } else if (line.startsWith('#EXT-X-SERVER-CONTROL:')) {
      block = line.includes('CAN-BLOCK-RELOAD=YES');
    } else if (line.startsWith('#EXT-X-PART-INF:')) {
      const seconds = Number(line.match(/PART-TARGET=([\d.]+)/)?.[1]);
      if (seconds > 0 && seconds < 3) period = Math.max(50, Math.round(1000 * seconds));
    } else if (line.startsWith('#EXT-X-MAP:')) {
      init = attr(line);
    } else if (line.startsWith('#EXT-X-PART:')) {
      const ref = attr(line);
      // The session query may rotate. Never key the cursor by the full URI.
      const match = ref.pathname.match(/^(.*?part)(\d+)\.(?:mp4|m4s)$/);
      if (!match || !Number.isSafeInteger(Number(match[2])) || line.includes('BYTERANGE='))
        throw new Failure('unsupported_part');
      const part = Number(match[2]);
      if (items.length && items.at(-1).prefix === match[1] && items.at(-1).part >= part)
        throw new Failure('unordered_playlist');
      items.push({part, msn, index: index++, prefix: match[1], url: ref, gap: /[:,]GAP=YES(?:,|$)/.test(line)});
    } else if (line.startsWith('#EXTINF:')) {
      msn++;
      index = 0;
    } else if (line === '#EXT-X-ENDLIST') {
      throw new Failure('end_of_stream');
    }
    // PRELOAD-HINT is not yet a published part. Never fetch full segments.
  }
  const next = new URL(url);
  next.searchParams.delete('_HLS_msn');
  next.searchParams.delete('_HLS_part');
  if (block) {
    next.searchParams.set('_HLS_msn', msn);
    next.searchParams.set('_HLS_part', index);
  }
  return {items, init, next, block, period};
}

async function watch(stats, signal, elapsed) {
  const {get, close} = client(stats, signal);
  const pastStreams = new Set();
  let media, prefix, initPath, cursor;
  let stage = 'master', epoch = 0, progress = elapsed(), backoff = 200;

  function record(err, part) {
    const event = {ms: elapsed(), epoch, stage, reason: err instanceof Failure ? err.message : 'internal'};
    if (err instanceof Failure && err.status) event.status = err.status;
    if (part !== undefined) event.part = part;
    stats.errors.push(event);
  }

  function gap(from, to, reason) {
    stats.skipped += to - from + 1;
    stats.gaps.push({ms: elapsed(), epoch, from, to, reason});
  }

  try {
    while (!signal.aborted) {
      let pause = 0;
      try {
        let response;
        if (!media) {
          stage = 'master';
          const list = await get(stage, master);
          const variant = list.lines.findIndex(line => line.startsWith('#EXT-X-STREAM-INF:'));
          if (variant >= 0) media = local(list.lines[variant + 1], list.url);
          else if (list.lines.some(line => line.startsWith('#EXT-X-PART'))) response = list;
          else throw new Failure('missing_variant');
        }
        stage = 'playlist';
        const {items, init, next, block, period} = parseMedia(response || await get(stage, media));
        media = next;
        const newest = items.at(-1);
        if (newest && newest.prefix !== prefix) {
          if (pastStreams.has(newest.prefix)) throw new Failure('stale_stream');
          if (prefix) {
            pastStreams.add(prefix);
            record(new Failure('stream_change'));
          }
          epoch++;
          prefix = newest.prefix;
          cursor = undefined;
          initPath = undefined;
        }
        if (init && init.pathname !== initPath) {
          stage = 'init';
          await get(stage, init);
          initPath = init.pathname;
        }
        let advanced = false;
        stage = 'part';
        // Join at the live edge. On subsequent snapshots only process numbers
        // above the high-water mark, even after errors or a fresh session.
        const joining = cursor === undefined;
        if (joining && newest) stats.ignoredAtJoin += items.length - 1;
        for (const item of joining ? items.slice(-1) : items) {
          if (signal.aborted) return;
          const {part, msn, index} = item;
          if (item.prefix !== prefix || (cursor !== undefined && part <= cursor)) continue;
          if (cursor !== undefined && part > cursor + 1) {
            gap(cursor + 1, part - 1, 'not_advertised');
            record(new Failure('missing_range'), cursor + 1);
          }
          cursor = part;
          progress = elapsed();
          advanced = true;
          try {
            if (item.gap) throw new Failure('declared_gap');
            const started = performance.now();
            const {bytes} = await get(stage, item.url);
            const ms = elapsed();
            stats.firstPartMs ??= ms;
            stats.history.push({ms, epoch, part, msn, index, bytes, requestMs: Math.round(performance.now() - started)});
            stats.parts++;
            stats.bytes += bytes;
          } catch (err) {
            if (signal.aborted) return;
            gap(part, part, 'unavailable');
            record(err, part);
          }
        }
        stage = 'playlist';
        if (!advanced && elapsed() - progress >= timeoutMs) throw new Failure('stalled');
        backoff = 200;
        // Bound polling if blocking is unsupported or ignored by an intermediary.
        if (!block || !advanced) pause = period;
      } catch (err) {
        if (signal.aborted) return;
        record(err);
        media = undefined;
        progress = elapsed();
        pause = backoff;
        backoff = Math.min(backoff * 2, 1500);
      }
      if (pause) await delay(pause, undefined, {signal});
    }
  } catch (err) {
    if (!signal.aborted) record(err);
  } finally {
    close();
  }
}

async function startAudience(count) {
  if (!Number.isInteger(count) || count < 0 || count > maxViewers - active)
    throw new RangeError('Audience requires 0..12 viewers, at most 12 active in this process');
  active += count;
  const start = performance.now();
  const elapsed = () => Math.round(performance.now() - start);
  const perViewer = Array.from({length: count}, (_, i) => ({
    id: i + 1, bytes: 0, parts: 0, firstPartMs: null, ignoredAtJoin: 0, skipped: 0,
    requests: {master: 0, playlist: 0, init: 0, part: 0}, history: [], gaps: [], errors: []
  }));
  const clients = perViewer.map(() => new AbortController());
  const jobs = perViewer.map((stats, i) => new Promise(resolve => {
    setImmediate(() => resolve(watch(stats, clients[i].signal, elapsed)));
  }));
  let stopping;
  async function finish() {
    const durationMs = elapsed();
    for (const client of clients) client.abort();
    try {
      await Promise.all(jobs);
      for (const v of perViewer) {
        if (v.requests.master && !v.parts && !v.errors.length)
          v.errors.push({ms: durationMs, epoch: 0, stage: 'stop', reason: 'no_parts'});
      }
      const total = field => perViewer.reduce((sum, stats) => sum + stats[field], 0);
      const errors = perViewer.reduce((sum, stats) => sum + stats.errors.length, 0);
      return {durationMs, viewers: count, bytes: total('bytes'), parts: total('parts'), errors, perViewer};
    } finally {
      active -= count;
    }
  }
  return {async stop() { return stopping ??= finish(); }};
}

module.exports = {startAudience};
