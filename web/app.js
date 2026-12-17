import {api, prepare, selectSource, duration, poster} from "./player.js";

const $ = id => document.getElementById(id);
const video = document.querySelector("video");
const live = {id:"live", title:"Прямой эфир"};
const states = {
  COLD:["В архиве","#93bafa"], WARMING:["Прогрев","#ffc476"],
  HOT:["Готово","var(--lime)"], COOLING:["Охлаждение","#9bafff"],
  ERROR:["Ошибка","var(--red)"]
};
const rows = new Map();
const history = new Map();
let videos = [], selected, connected = false;
let load, pending, sending = false, revision = 0;
const selectedCard = () => videos.find(item => item.id === selected);
const titleOf = id => videos.find(item => item.id === id)?.title || id.toUpperCase();
const clock = () => { $("clock").textContent = new Date().toLocaleTimeString("ru-RU"); };
clock();
setInterval(clock, 1000);

function select(item) {
  if (selected === item?.id) return;
  selected = item?.id;
  selectSource(item);
  if (selected === "live") history.delete("live");
  for (const [id, row] of rows) row.ariaPressed = String(selected === id);
  $("live").ariaPressed = String(selected === "live");
  $("loadError").hidden = true;
  renderStats();
  renderLoad();
}
$("live").onclick = () => select(live);

function catalog() {
  const ids = videos.map(v => v.id);
  for (const [id, row] of rows) {
    if (!ids.includes(id)) {
      row.remove();
      rows.delete(id);
      history.delete(id);
    }
  }
  $("empty").hidden = videos.length > 0;
  $("empty").textContent = connected ? "В архиве пока нет записей" : "Нет связи с каталогом";
  for (const [index, item] of videos.entries()) {
    let row = rows.get(item.id);
    if (!row) {
      row = $("row").content.firstElementChild.cloneNode(true);
      row.querySelector("img").src = poster(item.id);
      row.onclick = () => select(videos.find(v => v.id === item.id));
      $("records").insertBefore(row, $("records").querySelectorAll(".source")[index] || null);
      rows.set(item.id, row);
    }
    const state = connected && states[item.state];
    const label = row.querySelector("small");
    label.textContent = state ? state[0] : "Нет данных";
    label.style.setProperty("--dot", state ? state[1] : "#828891");
    row.title = connected ? [item.state,item.error_code].filter(Boolean).join(" · ") : "Нет связи";
    row.querySelector("strong").textContent = item.title;
    row.querySelector(".thumb span").textContent = duration(item.duration_seconds);
  }
  if (selected !== "live" && !selectedCard()) select(videos[0]);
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
  const direct = selected === "live";
  const item = connected ? selectedCard() : null;
  const rate = direct ? liveLatency() : item?.rps;
  $("metricTitle").textContent = direct ? "Задержка по метке" : "Запросы сегментов";
  $("unit").textContent = direct ? "мс" : "запр/с";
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
  const running = load?.viewers > 0;
  const stop = running || pending;
  const button = $("launch");
  const showLive = selected === "live" && !stop;
  button.hidden = showLive;
  $("liveP95").hidden = !showLive;
  $("loadTitle").textContent = showLive ? "Задержка p95" : "Тест нагрузки";
  button.disabled = sending || (!stop && (!load || !connected || !selectedCard()));
  button.classList.toggle("stop", Boolean(stop));
  button.querySelector("use").setAttribute("href", stop ? "#i-stop" : "#i-bolt");
  button.querySelector("span").textContent = sending ? "Отправка…" : pending ? "Отменить запуск" :
    running ? "Остановить нагрузку" : "Запустить нагрузку";
  $("remaining").textContent = running ? duration(load.remaining_seconds) : "90 с";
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
    videos = data.sort((a,b) => a.id.localeCompare(b.id));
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
  if (selected === "live") { sample("live",liveLatency()); renderStats(); }
},1000);
