#!/usr/bin/env python3
"""Exercise the browser's synthetic publication, archive and replay. Needs Playwright."""
import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request
from playwright.sync_api import sync_playwright

root = Path(__file__).resolve().parents[1]
os.chdir(root)
url = "http://127.0.0.1:18080"
open_local = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
out = Path(sys.argv[1]) if len(sys.argv)>1 else Path(".local/session-"+str(int(time.time())))
out.mkdir(parents=True, exist_ok=False)
recordings = root / ".local/recorder"
events = []


def event(name, **extra):
    row = dict(time=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds"),
               event=name, **extra)
    events.append(row)
    print(row, flush=True)
    (out/"events.json").write_text(json.dumps(events, indent=2, ensure_ascii=False)+"\n")


def get(path):
    with open_local(url+path, timeout=7) as res:
        return res.read()


def catalog():
    return {v["id"]:v for v in json.loads(get("/api/videos"))}


def check_files(vid):
    vod = recordings/"vod"/vid
    reg = json.loads((vod/"registration.json").read_text())
    assert reg["id"] == vid
    files = []
    for item in reg["files"]:
        path = item["path"]
        content = get("/media/"+vid+"/"+path)
        assert len(content) == item["size_bytes"]
        assert hashlib.sha256(content).hexdigest()==item["sha256"]
        if path=="index.m3u8":
            assert content.rstrip().endswith(b"#EXT-X-ENDLIST")
            (out/path).write_bytes(content)
        files.append(path)
    assert get("/posters/"+vid+".jpg") == (vod/"poster.jpg").read_bytes()
    (out/"registration.json").write_text(json.dumps(reg, ensure_ascii=False, indent=2)+"\n")
    event("verified", id=vid, files=len(files), segments=len(files)-1, poster=True)


def ui():
    before = catalog()
    assert len(before)<12, "catalog has no free space"
    possible = Path.home()/".cache/ms-playwright/chromium-1243/chrome-linux64/chrome"
    exe = os.getenv("LIVE_CHROMIUM",str(possible) if possible.is_file() else None)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=exe)
        size = dict(width=1440,height=930)
        options = dict(viewport=size)
        if os.getenv("RECORD_DEMO"):
            options.update(record_video_dir=str(root/".local/movie"),record_video_size=size)
        ctx=browser.new_context(**options)
        page = ctx.new_page()
        page.set_default_timeout(25000)
        page.on("pageerror", lambda e:event("pageerror", message=str(e)[:120]))
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_selector("#records button")
        page.locator("#live").click()
        page.locator("#big").click()
        page.mouse.move(20,25)
        page.wait_for_function('Number(document.querySelector("#p95").textContent)>0')
        event("live", chromium=browser.version)
        page.wait_for_timeout(1200)
        page.locator("#record").click()
        event("publish", duration_s=20)
        page.wait_for_function('document.querySelector("#record").classList.contains("saving")')
        page.wait_for_timeout(4500)
        page.screenshot(path=str(out/"saving.png"),full_page=True)
        page.wait_for_function('document.querySelector("#record").textContent.includes("Открыть")',timeout=155000)
        after = catalog()
        new = list(after.keys()-before.keys())
        assert len(new)==1 and new[0].startswith("replay-")
        vid = new[0]
        item = after[vid]
        event("registered", id=vid, state=item["state"], seconds=item["duration_seconds"])
        assert item["state"]=="COLD" and item["ready"]==0 and 18<=item["duration_seconds"]<=22
        page.wait_for_timeout(1100)
        page.locator("#record").click()
        page.wait_for_selector("#records .replay[aria-pressed=true]")
        page.wait_for_timeout(1100)
        page.locator("#big").click()
        page.mouse.move(20,25)
        page.wait_for_function('document.querySelector("video").currentTime>1.3')
        event("replay",id=vid,state=catalog()[vid]["state"])
        check_files(vid)
        page.wait_for_timeout(2100)
        page.screenshot(path=str(out/"replay.png"),full_page=True)
        page.locator("video").evaluate("(v)=>v.currentTime=v.duration-2")
        page.wait_for_function('document.querySelector("video").ended')
        event("seek_and_end",id=vid)
        if page.video:
            movie = page.video
            ctx.close()
            movie.save_as(str(root/".local/session-demo.webm"))
        else:
            for width in (1280,920,390):
                page.set_viewport_size(dict(width=width,height=850))
                page.wait_for_timeout(150)
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        browser.close()
    assert not any(e["event"]=="pageerror" for e in events)
    return vid


if __name__=="__main__":
    vid=ui()
    receipts=[p for p in (recordings/"incoming/session").glob("*.mp4.id") if p.read_text().strip()==vid]
    assert len(receipts)==1
    source=receipts[0].with_suffix("")
    digest=hashlib.sha256(source.read_bytes()).hexdigest()
    assert vid=="replay-"+digest[:16]
    event("receipt",id=vid,mp4_sha256=digest)
    ids=set(catalog())
    subprocess.run([recordings/"recorder","retry",source],check=True,timeout=100)
    assert set(catalog())==ids
    event("idempotent_retry",id=vid, status="pass")
