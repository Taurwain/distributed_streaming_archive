#!/usr/bin/env python3
"""Verify one existing local replay. Never publish, register, retry or record media."""
import argparse
import csv
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
REC = ROOT / ".local/recorder"
BASE = "http://127.0.0.1:18080"
MANIFEST = "index.m3u8"


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def require(ok, message):
    if not ok:
        raise ValueError(message)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


open_local = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open


def api(path, method="GET"):
    with open_local(urllib.request.Request(BASE + path, method=method), timeout=12) as res:
        return res.status, json.load(res)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def segments(text):
    lines = text.strip().splitlines()
    require(lines and lines[0] == "#EXTM3U" and "#EXT-X-PLAYLIST-TYPE:VOD" in lines
            and lines[-1] == "#EXT-X-ENDLIST" and lines.count("#EXT-X-ENDLIST") == 1,
            "incomplete VOD")
    result = {}
    pending = None
    for line in lines:
        require("URI=" not in line.upper(), "unexpected HLS resource")
        if line.startswith("#EXTINF:"):
            require(pending is None, "two consecutive EXTINF entries")
            pending = Decimal(line.split(":", 1)[1].split(",", 1)[0])
            require(pending.is_finite() and pending > 0, "invalid EXTINF")
        elif not line.startswith("#"):
            require(pending and line == f"seg{len(result):03d}.ts" and len(result) < 1000,
                    "invalid segment sequence")
            result[line] = pending
            pending = None
    require(result and pending is None, "missing segment")
    return result


def source_check(vid, vod, seconds, result):
    receipts = [p for p in (REC / "incoming/session").glob("*.mp4.id")
                if p.read_text().strip() == vid]
    require(len(receipts) == 1, "expected exactly one MP4 receipt")
    source = receipts[0].with_suffix("")
    digest = sha(source)
    require(vid == "replay-" + digest[:16] and (vod / "source.sha256").read_text().strip() == digest,
            "source digest, ID and receipt do not match")
    meta = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "mov",
        "-show_entries", "stream=codec_type,codec_name,width,height:format=duration",
        "-of", "json", str(source)], stderr=subprocess.DEVNULL, timeout=30))
    streams = meta["streams"]
    duration = float(meta["format"]["duration"])
    result["source"] = dict(sha256=digest, bytes=source.stat().st_size,
                            duration_s=duration, streams=streams, receipts=len(receipts))
    require(len(streams) == 1 and streams[0]["codec_name"] == "h264"
            and (streams[0]["width"], streams[0]["height"]) == (1280, 720),
            "expected one H.264 720p stream")
    require(abs(duration - seconds) <= 2, "unexpected MP4 duration")

    reg = json.loads((vod / "registration.json").read_text())
    lengths = segments((vod / MANIFEST).read_text())
    total = sum(lengths.values())
    require(reg["id"] == vid and reg["origin_uri"] == "origin://" + vid, "registration mismatch")
    require(abs(float(total) - seconds) <= 2 and abs(float(total) - duration) <= 0.25
            and int(total.to_integral_value(rounding=ROUND_HALF_UP)) == reg["duration_seconds"],
            "MP4, EXTINF and registration duration disagree")
    assets = {item["path"]: item for item in reg["files"]}
    require(len(assets) == len(reg["files"]) and set(assets) == {MANIFEST, *lengths},
            "HLS files differ from registration")
    require({p.name for p in vod.glob("*.ts")} == set(lengths), "disk segment inventory mismatch")
    checksums = {}
    for line in (vod / "SHA256SUMS").read_text().splitlines():
        checksum, name = line.split("  ", 1)
        require(name not in checksums and re.fullmatch("[0-9a-f]{64}", checksum), "bad SHA256SUMS")
        checksums[name] = checksum
    require(set(checksums) == {*assets, "poster.jpg", "source.sha256", "registration.json"},
            "unexpected transport inventory")
    for name, checksum in checksums.items():
        path = vod / name
        require(sha(path) == checksum, "local checksum mismatch for " + name)
        if name in assets:
            require(assets[name]["sha256"] == checksum and assets[name]["size_bytes"] == path.stat().st_size,
                    "registration mismatch for " + name)
    result["vod"] = dict(segments=len(lengths), endlist=True, duration_s=float(total),
                         min_segment_s=float(min(lengths.values())), max_segment_s=float(max(lengths.values())),
                         max_segment_bytes=max(assets[n]["size_bytes"] for n in lengths),
                         local_files_verified=len(checksums), sums_sha256=sha(vod / "SHA256SUMS"),
                         registration_sha256=checksums["registration.json"])
    return reg, lengths, checksums, source


def check_timeline(source, vod, result):
    # This synthetic H.264 stream uses 30 fps and no B-frames. Remuxing to
    # MPEG-TS can shift the starting PTS, so compare offsets from packet 0.
    def timestamps(path):
        body = subprocess.check_output([
            "ffprobe", "-v", "error", "-protocol_whitelist", "file",
            "-select_streams", "v:0", "-show_entries", "packet=pts_time",
            "-of", "default=nw=1:nk=1", str(path)], timeout=90, stderr=subprocess.DEVNULL)
        values = [round(Decimal(x) * 1_000_000) for x in body.decode().split()]
        require(len(values) >= 2, "too few timestamps")
        return [v - values[0] for v in values]

    original = timestamps(source)
    archived = timestamps(vod / MANIFEST)
    steps = [b - a for a, b in zip(archived, archived[1:])]
    error = max(abs(a - b) for a, b in zip(original, archived))
    result["timeline"] = dict(mp4_packets=len(original), hls_packets=len(archived),
                              max_offset_difference_us=error, min_step_us=min(steps),
                              max_step_us=max(steps), steps_over_50ms=sum(t > 50000 for t in steps))
    require(len(original) == len(archived) and error <= 1000 and 0 < min(steps)
            and max(steps) <= 50000, "video packet timeline discontinuity")


def ready(vid, reg, before, result):
    _, catalog = api("/api/videos")
    items = [v for v in catalog if v["id"] == vid]
    require(len(items) == 1, "expected a single catalog entry")
    item = items[0]
    require(item["duration_seconds"] == reg["duration_seconds"] and item["title"] == reg["title"],
            "catalog metadata mismatch")
    info = result["catalog"] = dict(count=len(catalog), registered_at=item["registered_at"],
                                    duration_seconds=item["duration_seconds"], initial_state=item["state"],
                                    initial_ready=item["ready"], mode=item["mode"])
    if before:
        previous = {v["id"] for v in json.loads(before.read_text())}
        require(vid not in previous, "ID already present before session")
        info.update(before_count=len(previous), new_id=True,
                    added_count=len({v["id"] for v in catalog} - previous))
    events = result["lifecycle"] = []
    path = "/api/videos/" + vid
    deadline = time.monotonic() + 180
    while True:
        start = time.monotonic()
        try:
            code, card = api(path + "/prepare", "POST")
            break
        except urllib.error.HTTPError as error:
            if error.code != 503 or time.monotonic() >= deadline or json.load(error).get("code") != "ACTIVE_LIMIT":
                raise
            info["active_limit_replies"] = info.get("active_limit_replies", 0) + 1
            print(utc(), "ACTIVE_LIMIT, waiting for an available playback slot", flush=True)
            time.sleep(int(error.headers.get("Retry-After", "5")))
    info["prepare_http"] = code
    while True:
        require(card["id"] == vid, "unexpected status ID")
        event = dict(state=card["state"], desired=card["desired"], ready=card["ready"],
                     available=card["available"])
        if not events or events[-1]["status"] != event:
            events.append(dict(time=utc(), status=event))
        if code == 200 and card["state"] == "HOT" and card["available"] and card["ready"] > 0:
            require(card["playback_url"] == f"/media/{vid}/{MANIFEST}", "unexpected playback URL")
            info["prepare_to_confirmed_hot_s"] = round(time.monotonic() - start, 3)
            return
        require(card["state"] != "ERROR" and time.monotonic() - start < 125, "warm-up failed")
        time.sleep(1)
        code, card = api(path + "/status")


def playback(vid, registered, duration, last, result):
    data = result["chromium"] = dict(media=[], page_errors=0, seek_events=[])
    prefix = BASE + "/media/" + vid + "/"
    prepare = BASE + "/api/videos/" + vid + "/prepare"

    def route_local(route):
        req = route.request
        if ((req.method == "GET" and req.url.startswith(BASE + "/"))
                or (req.method == "POST" and req.url == prepare)):
            route.continue_()
        else:
            route.abort()

    def response(res):
        if res.url == prepare:
            data["prepare_http"] = res.status
        if res.url.startswith(prefix):
            name = res.url[len(prefix):]
            if re.fullmatch(r"index\.m3u8|seg[0-9]{3}\.ts", name):
                data["media"].append(dict(file=name, http=res.status, time=utc()))

    with sync_playwright() as pw:
        installed = Path.home() / ".cache/ms-playwright/chromium-1243/chrome-linux64/chrome"
        exe = os.environ.get("LIVE_CHROMIUM") or (
            str(installed) if installed.is_file() else pw.chromium.executable_path)
        browser = pw.chromium.launch(headless=True, executable_path=exe,
                                     args=["--disable-background-networking", "--no-proxy-server",
                                           "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"])
        data["version"] = browser.version
        ctx = browser.new_context(viewport={"width": 1440, "height": 930}, service_workers="block")
        ctx.route("**/*", route_local)
        page = ctx.new_page()
        page.set_default_timeout(30000)
        page.on("response", response)
        page.on("pageerror", lambda _: data.update(page_errors=data["page_errors"] + 1))
        page.goto(BASE + "/", wait_until="domcontentloaded")
        # Match the actual localized row, not whichever replay is newest.
        label = page.evaluate("""date => "Эфир · " + new Intl.DateTimeFormat("ru", {
          day:"2-digit", month:"2-digit", hour:"2-digit", minute:"2-digit", second:"2-digit"
        }).format(Date.parse(date))""", registered)
        row = page.locator("#records button.replay").filter(has=page.get_by_text(label, exact=True))
        row.click()
        require(row.get_attribute("aria-pressed") == "true", "replay not selected")
        page.locator("#big").click()
        video = page.locator("video")
        page.wait_for_function("""() => {
          const v = document.querySelector('video');
          return !v.paused && v.currentTime > 1 && Number.isFinite(v.duration) &&
                 v.videoWidth === 1280 && v.videoHeight === 720 && !document.querySelector('#seek').disabled;
        }""")
        data.update(video.evaluate("""v => ({duration_s:v.duration, before_seek_s:v.currentTime,
            width:v.videoWidth, height:v.videoHeight, hls_js:window.Hls?.version,
            frames_before:v.getVideoPlaybackQuality().totalVideoFrames})"""))
        require(abs(data["duration_s"] - duration) < 0.5 and data["frames_before"] > 0,
                "unexpected Chromium duration or no frames")
        before_seek = len(data["media"])
        data["seek_at"] = utc()
        data["target_s"] = page.locator("#seek").evaluate("""slider => {
            const v = document.querySelector('video');
            window.proof = {seek_events:[], tail_frames:0, last_frame_s:0};
            for (const name of ['seeking','seeked','ended','error']) {
                v.addEventListener(name, () => proof.seek_events.push({name, at_s:v.currentTime}));
            }
            const frame = (_, f) => {
                if (f.mediaTime > v.duration - 3) proof.tail_frames++;
                proof.last_frame_s = f.mediaTime;
                if (!v.ended) v.requestVideoFrameCallback(frame);
            };
            v.requestVideoFrameCallback(frame);
            slider.value = v.duration - 3;
            const target = Number(slider.value);
            slider.dispatchEvent(new Event('input',{bubbles:true}));
            return target;
        }""")
        try:
            page.wait_for_function("() => document.querySelector('video').ended")
        finally:
            data.update(video.evaluate("""v => ({...window.proof, ended:v.ended, end_s:v.currentTime,
                frames_after:v.getVideoPlaybackQuality().totalVideoFrames, video_error:v.error?.code || 0})"""))
        ctx.close()
        browser.close()
    names = [e["name"] for e in data["seek_events"]]
    require("seeked" in names and "seeking" in names and names.index("seeking") < names.index("seeked")
            and names[-1] == "ended" and data["ended"] and not data["video_error"]
            and not data["page_errors"], "missing seek or playback end")
    require(data["tail_frames"] > 0 and data["last_frame_s"] > duration - 0.5
            and abs(data["end_s"] - duration) < 0.5, "tail frames not confirmed")
    files = [e["file"] for e in data["media"]]
    require(data.get("prepare_http") == 200 and MANIFEST in files and "seg000.ts" in files
            and last in files[before_seek:] and all(e["http"] == 200 for e in data["media"]),
            "browser did not load expected media from this replay")


def verify_http(vid, vod, lengths, sums, out, result):
    stats = result["gateway"] = dict(verified_segments=0, failed=[], segment_bytes=0,
                                      started=utc(), max_requests_per_s=4)
    with (out / "files.csv").open("x", newline="") as f:
        rows = csv.writer(f, lineterminator="\n")
        rows.writerow(["utc", "file", "extinf_s", "http", "expected_bytes", "received_bytes",
                       "expected_sha256", "received_sha256", "result"])
        for name in [MANIFEST, *lengths, "poster.jpg"]:
            path = f"/posters/{vid}.jpg" if name == "poster.jpg" else f"/media/{vid}/{name}"
            size = (vod / name).stat().st_size
            started, stamp = time.monotonic(), utc()
            code, body = 0, b""
            try:
                with open_local(BASE + path, timeout=12) as res:
                    code = res.status
                    body = res.read(size + 1)
            except urllib.error.HTTPError as error:
                code = error.code
            except (OSError, EOFError, http.client.HTTPException):
                code = 0
            actual = hashlib.sha256(body).hexdigest()
            ok = code == 200 and size == len(body) and actual == sums[name]
            rows.writerow([stamp, name, lengths.get(name, ""), code, size, len(body),
                           sums[name], actual, "pass" if ok else "fail"])
            f.flush()
            if not ok:
                stats["failed"].append(name)
            elif name in lengths:
                stats["verified_segments"] += 1
                stats["segment_bytes"] += len(body)
            time.sleep(max(0, 0.25 - (time.monotonic() - started)))
    stats["finished"] = utc()
    require(not stats["failed"], "one or more HTTP checks failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("id", help="existing replay-<16 hex> from the .mp4.id receipt")
    parser.add_argument("--seconds", type=int, default=600)
    parser.add_argument("--before", type=Path, help="optional catalog JSON saved before publication")
    parser.add_argument("--out", type=Path, default=ROOT / ".local" / f"long-replay-{time.time_ns()}")
    args = parser.parse_args()
    if not re.fullmatch(r"replay-[0-9a-f]{16}", args.id) or not 1 <= args.seconds < 3600:
        parser.error("invalid replay ID or duration")
    args.out.mkdir(parents=True, exist_ok=False)
    vod = REC / "vod" / args.id
    result = dict(id=args.id, requested_s=args.seconds, started=utc(), checks={
        key: "not-run" for key in ("source", "timeline", "catalog", "chromium", "gateway")})

    def save():
        (args.out / "result.json").write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")

    def check(key, fn, *params):
        try:
            value = fn(*params, result)
            result["checks"][key] = "pass"
            return value
        except Exception as exc:
            result["checks"][key] = "fail"
            # Persist only non-identifying diagnostics, never the browser log or source paths.
            issue = type(exc).__name__
            if isinstance(exc, urllib.error.HTTPError):
                issue += f" HTTP {exc.code}"
            result.setdefault("errors", {})[key] = issue
            print(f"{key}: {str(exc)[:300]}", file=sys.stderr)
        finally:
            print(utc(), key, result["checks"][key], flush=True)
            save()

    verified = check("source", source_check, args.id, vod, args.seconds)
    if verified:
        reg, lengths, sums, source = verified
        check("timeline", check_timeline, source, vod)
        check("catalog", ready, args.id, reg, args.before)
        if result["checks"]["catalog"] == "pass":
            with tempfile.TemporaryDirectory(prefix="long-replay-browser-", dir=ROOT / ".local") as tmp:
                os.environ["TMPDIR"] = tmp
                check("chromium", playback, args.id, result["catalog"]["registered_at"],
                      float(sum(lengths.values())), next(reversed(lengths)))
            check("gateway", verify_http, args.id, vod, lengths, sums, args.out)
    result["finished"] = utc()
    save()
    return int(any(status != "pass" for status in result["checks"].values()))


if __name__ == "__main__":
    sys.exit(main())
