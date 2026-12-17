import {recordPanel} from "./recording.js";
import {api, prepare, selectSource, streamURL, duration, poster} from "./player.js";

const $ = id => document.getElementById(id);
const video = document.querySelector("video");
const live = {id:"live", title:"Прямой эфир"};
const publication = {id:"session", title:"Текущая публикация"};
const isReplay = id => /^replay-[0-9a-f]{16}$/i.test(id);
const canLoad = id => ["a","b","c"].includes(id);
const states = {
  COLD:["В архиве","#93bafa"], WARMING:["Прогрев","#ffc476"],
  HOT:["Готово","var(--lime)"], COOLING:["Охлаждение","#9bafff"],
  ERROR:["Ошибка","var(--red)"]
};
const rows = new Map();
const history = new Map();
const firstSeen = new Map();
const records = $("records");
let videos = [], selected, connected = false;
let probe, newest;
let sessionStartIds, sessionStopped = false;
let load, pending, sending = false, revision = 0;
const selectedCard = () => videos.find(item => item.id === selected);
const titleOf = id => videos.find(item => item.id === id)?.title || id.toUpperCase();
const clock = () => { $("clock").textContent = new Date().toLocaleTimeString("ru-RU"); };
clock();
setInterval(clock, 1000);

function select(item) {
  if (selected === item?.id) return;
  probe?.abort();
  selected = item?.id;
  sessionStartIds = selected === "session" ? new Set(videos.map(v => v.id)) : null;
  sessionStopped = false;
  selectSource(item, rows.get(selected)?.querySelector("img"));
  if (streamURL(selected)) history.delete(selected);
  for (const [id, row] of rows) row.ariaPressed = String(selected === id);
  $("live").ariaPressed = String(selected === "live");
  $("publication").ariaPressed = String(selected === "session");
  $("probe").textContent = selected === "session" ? "LL-HLS" : "Проверить";
  if (selected === newest) $("jump").classList.remove("fresh");
  updateJump();
  $("loadError").hidden = true;
  renderStats();
  renderLoad();
}
$("live").onclick = () => select(live);

// The catalog has no publication-to-replay key. Offer a newly arrived VOD by
// name without assuming it belongs to this viewer or interrupting playback.
function newRecording() {
  return sessionStartIds && newest && !sessionStartIds.has(newest);
}
$("openReplay").onclick = () => {
  if (newRecording()) rows.get(newest).click();
};
video.addEventListener("publicationstop", () => {
  sessionStopped = true;
  $("probe").textContent = "Проверить";
  renderLoad();
});
video.addEventListener("playing", () => {
  if (selected !== "session") return;
  sessionStopped = false;
  $("probe").textContent = "LL-HLS";
  renderLoad();
});

// MediaMTX returns 404 between publications. Only probe on an explicit request
// and leave the current player untouched until we have a live playlist.
$("publication").onclick = async () => {
  if ((selected === "session" && !sessionStopped) || probe) return;
  const controller = probe = new AbortController();
  const button = $("publication");
  const status = $("probe");
  button.disabled = true;
  status.textContent = "Проверка…";
  try {
    const response = await fetch(streamURL("session"), {
      cache:"no-store", signal:AbortSignal.any([controller.signal, AbortSignal.timeout(6000)])
    });
    const manifest = response.ok ? await response.text() : "";
    controller.signal.throwIfAborted();
    if (/^#EXTM3U\b/.test(manifest) && /^#EXT-X-(STREAM-INF|TARGETDURATION):/m.test(manifest)
        && !manifest.includes("#EXT-X-ENDLIST")) {
      probe = null;
      if (selected === "session") {
        sessionStopped = false;
        status.textContent = "LL-HLS";
        $("big").click();
        return;
      }
      select(publication);
    } else {
      status.textContent = response.status === 404 || response.ok ? "Нет эфира" : "Недоступно";
    }
  } catch {
    status.textContent = controller.signal.aborted ? "Проверить" : "Нет связи";
  } finally {
    probe = null;
    button.disabled = false;
  }
};

// Use the original PostgreSQL registration time even on a fresh page load.
const localTime = new Intl.DateTimeFormat("ru", {day:"2-digit", month:"2-digit",
  hour:"2-digit", minute:"2-digit", second:"2-digit"});

function orderCatalog(items) {
  const seen = performance.now();
  const originals = [], replays = [];
  for (const item of items) {
    if (isReplay(item.id)) {
      if (!firstSeen.has(item.id)) firstSeen.set(item.id, seen);
      const registered = Date.parse(item.registered_at);
      if (Number.isFinite(registered)) item.title = "Эфир · " + localTime.format(registered);
      replays.push(item);
    } else originals.push(item);
  }
  originals.sort((a,b) => a.id.localeCompare(b.id));
  replays.sort((a,b) => Date.parse(b.registered_at) - Date.parse(a.registered_at) ||
    firstSeen.get(b.id) - firstSeen.get(a.id));
  return originals.concat(replays);
}

async function loadPoster(id, img) {
  img.onload = () => {
    img.hidden = false;
    if (selected === id && !video.hasAttribute("src")) video.poster = img.src;
  };
  if (!isReplay(id)) {
    img.src = poster(id);
    return;
  }
  try {
    const response = await api(poster(id));
    const image = await response.blob();
    if (!img.isConnected) return;
    img.src = URL.createObjectURL(image);
  } catch {
    // The local film icon remains visible if the optional poster is missing.
  }
}

function updateJump() {
  $("openReplay").hidden = !newRecording();
  $("jump").hidden = !newest || Boolean(newRecording());
  if (!newest) return;
  if (newRecording()) $("openReplay").title = titleOf(newest);
  const top = rows.get(newest).offsetTop;
  const fresh = $("jump").classList.contains("fresh");
  const back = !fresh && records.scrollTop > 0 && (records.scrollTop >= top - 1 ||
    records.scrollTop + records.clientHeight >= records.scrollHeight - 1);
  const button = $("jump");
  button.classList.toggle("back", back);
  button.querySelector("span").textContent = back ? "К началу" : fresh ? "Новая запись" : "Эфиры · " + videos.filter(v => isReplay(v.id)).length;
  button.title = back ? "К началу каталога" : "К последней записи эфира";
}
records.onscroll = updateJump;
$("jump").onclick = () => {
  const back = $("jump").classList.contains("back");
  const row = rows.get(newest);
  records.scrollTop = back ? 0 : row.offsetTop;
  if (!back) row.focus({preventScroll:true});
  $("jump").classList.remove("fresh");
  updateJump();
};

function catalog() {
  const ids = videos.map(v => v.id);
  for (const [id, row] of rows) {
    if (!ids.includes(id)) {
      const src = row.querySelector("img").src;
      if (src.startsWith("blob:")) URL.revokeObjectURL(src);
      row.remove();
      rows.delete(id);
      history.delete(id);
      firstSeen.delete(id);
    }
  }
  $("empty").hidden = videos.length > 0;
  $("empty").textContent = connected ? "В архиве пока нет записей" : "Нет связи с каталогом";
  const latest = videos.find(v => isReplay(v.id))?.id;
  if (latest !== newest) {
    $("jump").classList.toggle("fresh", Boolean(latest && rows.size && !rows.has(latest)));
    newest = latest;
    $("catalogIcon").toggleAttribute("hidden", Boolean(newest));
    records.classList.toggle("expanded", Boolean(newest));
  }
  let previous = $("empty");
  for (const item of videos) {
    let row = rows.get(item.id);
    if (!row) {
      row = $("row").content.firstElementChild.cloneNode(true);
      row.classList.toggle("replay", isReplay(item.id));
      loadPoster(item.id, row.querySelector("img"));
      row.onclick = () => {
        select(videos.find(v => v.id === item.id));
        if (row.offsetTop < records.scrollTop) records.scrollTop = row.offsetTop;
        else if (row.offsetTop + row.offsetHeight > records.scrollTop + records.clientHeight)
          records.scrollTop = row.offsetTop + row.offsetHeight - records.clientHeight;
      };
      rows.set(item.id, row);
    }
    if (previous.nextElementSibling !== row) previous.after(row);
    previous = row;
    row.classList.toggle("latest", item.id === newest);
    const state = connected && states[item.state];
    const label = row.querySelector("small");
    label.textContent = state ? state[0] : "Нет данных";
    label.style.setProperty("--dot", state ? state[1] : "#828891");
    row.title = connected ? [item.state,item.error_code].filter(Boolean).join(" · ") : "Нет связи";
    row.querySelector("strong").textContent = item.title;
    row.querySelector(".thumb span").textContent = duration(item.duration_seconds);
  }
  updateJump();
  if (!streamURL(selected) && !selectedCard()) select(videos[0]);
}

const chart = $("chart");
const ctx = chart.getContext("2d");
const valid = n => Number.isFinite(n) && n >= 0;
function sample(id, value) {
  const now = performance.now();
  const data = history.get(id) || [];
  data.push({time:now, value});
  while (data[0]?.time < now - 60000) data.shift();
  history.set(id, data);
}

function draw() {
  const {clientWidth:w, clientHeight:h} = chart;
  const scale = window.devicePixelRatio || 1;
  chart.width = w * scale;
  chart.height = h * scale;
  ctx.scale(scale, scale);
  const end = performance.now();
  const data = (history.get(selected) || []).filter(p => end - p.time <= 60000);
  const peak = Math.max(1,...data.map(p => valid(p.value) ? p.value : 0));
  const top = Math.ceil(peak);
  const bottom = h - 7;
  ctx.font = "10px monospace";
  ctx.fillStyle = "#9198a1";
  ctx.strokeStyle = "#363b43";
  ctx.setLineDash([3,4]);
  for (let i=0; i<=2; i++) {
    const y = 8 + (bottom-8) * i/2;
    ctx.beginPath();
    ctx.moveTo(24,y);
    ctx.lineTo(w,y);
    ctx.stroke();
    if (i !== 1) ctx.fillText(i === 0 ? top : "0", 0, y+3);
  }
  ctx.setLineDash([]);
  ctx.lineWidth = 2;
  const fill = ctx.createLinearGradient(0,0,0,bottom);
  fill.addColorStop(0,"#c1fb7240");
  fill.addColorStop(1,"#c1fb7203");
  const color = "#c1fb72";
  let previous;
  for (const point of data) {
    if (!valid(point.value)) { previous = null; continue; }
    const x = w - 6 - (end - point.time) / 60000 * (w - 30);
    const y = bottom - (bottom-8) * point.value/top;
    if (previous && point.time - previous.time < 3000) {
      ctx.beginPath();
      ctx.moveTo(previous.x,previous.y);
      ctx.lineTo(x,y);
      ctx.strokeStyle = color;
      ctx.stroke();
      ctx.lineTo(x,bottom);
      ctx.lineTo(previous.x,bottom);
      ctx.fillStyle = fill;
      ctx.fill();
    }
    previous = {x,y,time:point.time};
  }
  if (previous) {
    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.arc(previous.x,previous.y,3.5,0,2*Math.PI);
    ctx.fill();
  }
}
new ResizeObserver(draw).observe(chart);

for (let i=0; i<3; i++) {
  const box = document.createElement("div");
  box.className = "pod";
  box.innerHTML = '<svg><use href="#i-box"/></svg>';
  $("pods").append(box);
}

// Read the 48-bit timestamp and CRC-16 written by live/telemetry.py.
// Sample a frame at most four times a second. Drop stale samples during stalls.
function liveClock() {
  if (!video.requestVideoFrameCallback) return () => null;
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

  let last = -Infinity, latency = null;
  function observe(now, frame) {
    if (selected === "live" && now - last >= 250 && video.videoWidth === 1280 && video.videoHeight === 720) {
      try {
        const stamp = decode();
        const delay = performance.timeOrigin + frame.expectedDisplayTime - stamp;
        latency = stamp && delay >= 0 && delay < 60000 ? Math.round(delay) : null;
      } catch {
        // Browsers without origin-clean canvas access can still play the video.
        latency = null;
      }
      last = now;
    }
    video.requestVideoFrameCallback(observe);
  }
  video.addEventListener("emptied", () => { latency = null; });
  video.requestVideoFrameCallback(observe);
  return () => !video.paused && performance.now() - last < 1200 ? latency : null;
}
const liveLatency = liveClock();

function liveBuffer() {
  if (!video.readyState) return null;
  const ranges = video.buffered;
  for (let i=0; i<ranges.length; i++) {
    if (ranges.start(i) <= video.currentTime && video.currentTime <= ranges.end(i))
      return ranges.end(i) - video.currentTime;
  }
  return 0;
}

function renderStats() {
  const direct = Boolean(streamURL(selected));
  const session = selected === "session";
  const item = connected ? selectedCard() : null;
  const rate = session ? liveBuffer() : direct ? liveLatency() : item?.rps;
  $("metricTitle").textContent = session ? "Буфер видео" : direct ? "Задержка по метке" : "Запросы сегментов";
  $("unit").textContent = session ? "с" : direct ? "мс" : "запр/с";
  $("rate").textContent = valid(rate) ? rate.toLocaleString("ru",{maximumFractionDigits:2}) : "—";
  $("podsTitle").textContent = direct ? "Кадры видео" : "Реплики";
  $("mode").hidden = !item?.mode;
  const auto = item?.mode === "dynamic";
  $("mode").textContent = auto ? "HPA" : "Статика";
  $("mode").dataset.auto = auto;
  $("mode").title = auto ? "Автомасштабирование от 1 до 3 реплик" : "Статический режим";
  $("frames").hidden = !direct;
  $("pods").hidden = direct;
  if (direct) {
    const quality = video.readyState && video.getVideoPlaybackQuality?.();
    $("ready").textContent = quality ? quality.totalVideoFrames : "—";
    $("target").textContent = "всего";
    $("frames").textContent = quality ? "Пропущено: " + quality.droppedVideoFrames : "Ожидание потока";
  } else {
    $("ready").textContent = valid(item?.ready) ? item.ready : "—";
    $("target").textContent = "готово · цель " + (valid(item?.desired) ? item.desired : "—");
    Array.from($("pods").children).forEach((box,i) => {
      box.className = "pod" + (item?.ready > i ? " on" : item?.desired > i ? " wanted" : "");
    });
  }
  draw();
}

const loadURL = "/api/demo/load";
function renderLoad() {
  const running = load?.viewers > 0 && canLoad(load.id);
  const stop = running || pending;
  const button = $("launch");
  const showLive = selected === "live" && !stop;
  const session = selected === "session" && !stop;
  const replay = isReplay(selected) && !stop;
  button.hidden = !stop && !canLoad(selected);
  $("liveP95").hidden = !showLive;
  recordPanel(showLive, videos.length >= 12, id => {
    const row = rows.get(id);
    if (!row) return;
    row.click();
    records.scrollTop = row.offsetTop;
    row.focus({preventScroll:true});
  });
  $("loadIcon").setAttribute("href", replay ? "#i-film" : session ? "#i-radio" : showLive ? "#i-time" : "#i-users");
  $("loadTitle").textContent = replay ? "Запись эфира" : session ? "Публикация" : showLive ? "Задержка p95" : "Тест нагрузки";
  button.disabled = sending || (!stop && (!load || !connected || !canLoad(selected)));
  button.classList.toggle("stop", Boolean(stop));
  button.querySelector("use").setAttribute("href", stop ? "#i-stop" : "#i-bolt");
  button.querySelector("span").textContent = sending ? "Отправка…" : pending ? "Отменить запуск" :
    running ? "Остановить нагрузку" : "Запустить нагрузку";
  $("remaining").textContent = running ? duration(load.remaining_seconds) : "90 с";
  $("remaining").hidden = !stop && !selected;
  const profile = $("profile");
  profile.replaceChildren();
  const line = document.createElement("strong");
  const detail = document.createElement("small");
  if (pending) {
    line.textContent = "Прогрев записи…";
    detail.textContent = titleOf(pending.id);
  } else if (running) {
    line.textContent = titleOf(load.id) + " · " + load.viewers + " зр.";
    detail.textContent = "Запросы: " + load.requests + " · Ошибки: " + load.errors;
  } else if (replay) {
    $("remaining").textContent = duration(selectedCard().duration_seconds);
    line.textContent = titleOf(selected);
    detail.textContent = "Эфир завершён и сохранён в архиве. Запись можно перематывать и смотреть на другой скорости.";
  } else if (session) {
    $("remaining").textContent = "LL-HLS";
    if (newRecording()) {
      line.textContent = titleOf(newest);
      detail.textContent = "В архиве новая запись. Нажмите «Открыть запись» в каталоге.";
    } else {
      line.textContent = sessionStopped ? "Нет сигнала" : "Текущая трансляция";
      detail.textContent = "Когда запись появится в архиве, её можно будет открыть в каталоге.";
    }
  } else if (showLive) {
    const values = (history.get("live") || []).map(p => p.value).filter(valid).sort((a,b) => a-b);
    $("remaining").textContent = "60 с";
    $("p95").textContent = values[Math.ceil(values.length * .95)-1] ?? "—";
    $("liveP95").title = "По одной выборке в секунду за последнюю минуту. Выборок: " + values.length;
    const buffer = liveBuffer();
    line.textContent = "LL-HLS · " + (valid(buffer) ? "буфер " + buffer.toLocaleString("ru", {maximumFractionDigits:2}) + " с" : "прямой эфир");
    detail.textContent = "Метка кадра → плеер, без камеры";
  } else if (!load || !connected) {
    line.textContent = "Нет данных";
  } else if (!selectedCard()) {
    line.textContent = "Выберите запись из архива";
  } else {
    line.textContent = "30 зрителей";
    detail.textContent = load.id === selected ?
      "Последний тест · Запросы: " + load.requests + " · Ошибки: " + load.errors :
      titleOf(selected);
  }
  profile.append(line);
  if (detail.textContent) profile.append(detail);
}

$("launch").onclick = async () => {
  if (pending) { pending.controller.abort(); pending = null; renderLoad(); return; }
  const running = load?.viewers > 0;
  const id = running ? load.id : selected;
  if (!canLoad(id)) return;
  $("loadError").hidden = true;
  const controller = new AbortController();
  try {
    if (!running) {
      pending = {id,controller};
      renderLoad();
      await prepare(id, controller.signal);
      controller.signal.throwIfAborted();
      pending = null;
      if (load?.viewers > 0 || !load) throw new Error("Состояние теста изменилось");
    }
    sending = true;
    revision++;
    renderLoad();
    const response = await api(loadURL, {method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id, viewers:running ? 0 : 30})});
    load = await response.json();
  } catch (error) {
    if (controller.signal.aborted) return;
    if (sending) load = null;
    $("loadError").hidden = false;
    $("loadError").textContent = "Ошибка теста · " + (error.name === "TypeError" ? "нет связи" : error.message);
  } finally {
    if (!controller.signal.aborted) {
      pending = null;
      sending = false;
      renderLoad();
    }
  }
};

async function fetchCatalog() {
  try {
    const data = await (await api("/api/videos")).json();
    if (!Array.isArray(data)) throw new Error();
    videos = orderCatalog(data);
    connected = true;
  } catch { connected = false; }
  $("connection").textContent = connected ? "Подключено" : "Нет связи с API";
  $("connection").style.setProperty("--dot", connected ? "var(--lime)" : "var(--red)");
  for (const item of videos) sample(item.id, connected ? item.rps : null);
  catalog();
  renderStats();
  renderLoad();
  setTimeout(fetchCatalog,1000);
}
async function fetchLoad() {
  if (!sending) {
    const current = revision;
    let result;
    try { result = await (await api(loadURL)).json(); } catch { result = null; }
    if (revision === current) { load = result; renderLoad(); }
  }
  setTimeout(fetchLoad,1000);
}
fetchCatalog();
fetchLoad();
setInterval(() => {
  if (streamURL(selected)) {
    sample(selected, selected === "live" ? liveLatency() : liveBuffer());
    renderStats();
  }
},1000);
