const $ = id => document.getElementById(id);
const video = document.querySelector("video");
const player = $("player");
const seek = $("seek");
export function streamURL(id) {
  if (id === "live" || id === "session") return "http://127.0.0.1:18888/" + id + "/index.m3u8";
}
const pad = n => String(Math.floor(n)).padStart(2, "0");
export const duration = n => (n >= 3600 ? Math.floor(n / 3600) + ":" : "") + pad(n / 60 % 60) + ":" + pad(n % 60);
export const poster = id => "/posters/" + encodeURIComponent(id) + ".jpg";

export async function api(url, options = {}) {
  const timeout = AbortSignal.timeout(6000);
  const signal = options.signal ? AbortSignal.any([options.signal, timeout]) : timeout;
  const response = await fetch(url, {cache: "no-store", ...options, signal});
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(data.error_code || data.code || "HTTP " + response.status);
  }
  return response;
}

// Only explicit user actions warm an archive. Polling its status does not renew the lease.
export async function prepare(id, signal) {
  const base = "/api/videos/" + encodeURIComponent(id);
  const deadline = Date.now() + 125000;
  let response = await api(base + "/prepare", {method:"POST", signal});
  while (true) {
    const data = await response.json();
    if (data.state === "ERROR") throw new Error(data.error_code || "Ошибка записи");
    if (response.status === 200 && data.playback_url && data.available !== false &&
        (!data.state || data.state === "HOT")) {
      const url = new URL(data.playback_url, location.href);
      if (url.origin !== location.origin) throw new Error("Недопустимый адрес записи");
      return url.href;
    }
    if (Date.now() >= deadline) throw new Error("Истекло время прогрева");
    const delay = Math.min(5, Math.max(1, Number(response.headers.get("Retry-After")) || 1));
    await new Promise(resolve => setTimeout(resolve, delay * 1000));
    signal.throwIfAborted();
    response = await api(base + "/status", {signal});
  }
}

let source, hls, session, idleTimer, startupTimer;
let busy = false, attached = false, speed = 1;
const live = () => Boolean(streamURL(source?.id));

function icon(button, name, label) {
  button.querySelector("use").setAttribute("href", "#i-" + name);
  button.title = button.ariaLabel = label;
}

function overlay(message = "", waiting = false) {
  busy = waiting;
  player.classList.toggle("busy", busy);
  $("feedback").textContent = message;
  $("feedback").hidden = !message;
  renderPlayback();
}

function hideControls() {
  if (!video.paused && !busy) player.classList.add("idle");
}

function reveal() {
  player.classList.remove("idle");
  clearTimeout(idleTimer);
  if (!video.paused && !busy) {
    idleTimer = setTimeout(hideControls, live() ? 1500 : 2500);
  }
}

function renderPlayback() {
  const playing = !video.paused && !video.ended;
  const action = busy ? ["close", "Отменить"] :
    playing ? ["pause","Пауза"] : video.ended ? ["repeat","Повторить"] : ["play","Воспроизвести"];
  for (const button of document.querySelectorAll(".play")) {
    button.disabled = !source;
    icon(button, ...action);
  }
  $("big").hidden = playing && !busy;
  $("title").hidden = playing || busy || !$("feedback").hidden;
  $("pip").hidden = !document.pictureInPictureEnabled || !video.videoWidth;
  $("resolution").textContent = video.videoHeight ? video.videoHeight + "p" : "";
  reveal();
}

function progress() {
  if (live()) {
    $("elapsed").textContent = video.paused ? "LL-HLS" : "В эфире";
    $("total").textContent = "";
    return;
  }
  const length = Number.isFinite(video.duration) ? video.duration : source?.duration_seconds;
  const pos = video.currentTime;
  seek.disabled = !attached || !video.readyState || !length;
  seek.max = length || 1;
  seek.value = pos;
  seek.ariaValueText = duration(pos);
  seek.style.setProperty("--pct", (100 * pos / seek.max) + "%");
  const end = video.buffered.length ? video.buffered.end(video.buffered.length - 1) : 0;
  seek.style.setProperty("--buffer", (100 * end / seek.max) + "%");
  $("elapsed").textContent = duration(pos);
  $("total").textContent = length ? duration(length) : "";
}

function reset(message = "", ended = false) {
  const stopped = source?.id === "session" && (ended || message);
  player.classList.remove("streaming");
  session?.abort();
  session = null;
  clearTimeout(startupTimer);
  attached = false;
  hls?.destroy();
  hls = null;
  video.pause();
  video.removeAttribute("src");
  video.load();
  overlay(stopped ? "" : message);
  if (stopped) {
    $("title").textContent = ended ? "Публикация завершена" : "Нет сигнала";
    video.dispatchEvent(new Event("publicationstop"));
  }
  progress();
}

export function selectSource(item, image) {
  source = item;
  speed = 1;
  $("speed").textContent = "1×";
  player.classList.toggle("live", live());
  $("kind").setAttribute("href", live() ? "#i-radio" : "#i-film");
  $("format").textContent = live() ? "LL-HLS" : "Архив";
  $("title").textContent = item?.title || "";
  seek.hidden = $("speed").hidden = live();
  if (image?.naturalWidth) video.poster = image.src;
  else video.removeAttribute("poster");
  reset();
}

async function start() {
  const current = session = new AbortController();
  const {signal} = current;
  $("title").textContent = source.title;
  try {
    overlay(live() ? "Подключение к эфиру…" : "Подготовка записи…", true);
    const url = streamURL(source.id) || await prepare(source.id, signal);
    signal.throwIfAborted();
    overlay("Загрузка потока…", true);
    startupTimer = setTimeout(() => reset("Поток не отвечает. Повторите запуск"), 25000);
    attached = true;
    if (window.Hls?.isSupported()) {
      // Limit VOD prefetch so that the chart follows segment demand during playback.
      hls = new Hls({lowLatencyMode:live(), maxBufferLength:live() ? 10 : 6,
        maxMaxBufferLength:live() ? 20 : 8, backBufferLength:20});
      hls.on(Hls.Events.ERROR, (_, data) => {
        if (data.fatal && !signal.aborted) reset("Поток недоступен. Повторите запуск");
      });
      hls.loadSource(url);
      hls.attachMedia(video);
    } else if (video.canPlayType("application/vnd.apple.mpegurl")) {
      video.src = url;
    } else {
      reset("Браузер не поддерживает HLS");
      return;
    }
    video.playbackRate = speed;
    await video.play();
  } catch (error) {
    if (signal.aborted) return;
    if (error.name === "NotAllowedError" && attached) {
      clearTimeout(startupTimer);
      overlay("Нажмите для воспроизведения");
    } else {
      reset("Не удалось запустить · " + (error.name === "TypeError" ? "нет связи" : error.message));
    }
  }
}

function toggle() {
  if (!source) return;
  if (busy) return reset();
  if (!attached || video.ended) {
    if (attached) reset();
    start();
  } else if (video.paused) {
    if (live() && Number.isFinite(hls?.liveSyncPosition)) video.currentTime = hls.liveSyncPosition;
    video.play().catch(() => { if (attached) reset("Не удалось продолжить"); });
  } else video.pause();
}

video.onplaying = () => {
  if (!attached) return;
  clearTimeout(startupTimer);
  overlay();
  progress();
  // Keep the embedded clock and frame code clear from the first live frame.
  if (live()) {
    player.classList.add("streaming");
    hideControls();
  }
};
video.onwaiting = () => {
  if (attached && !video.paused) {
    overlay("Буферизация…", true);
    // A publisher can disappear without ever sending an ENDLIST.
    if (source.id === "session") {
      clearTimeout(startupTimer);
      startupTimer = setTimeout(() => reset("Нет сигнала"), 12000);
    }
  }
};
video.onpause = video.onended = event => {
  if (event.type === "ended" && attached && source.id === "session") {
    reset("", true);
    return;
  }
  if (attached && video.paused && !video.seeking) overlay();
  progress();
};
video.onerror = () => { if (attached) reset("Ошибка видео. Повторите запуск"); };
video.onresize = () => {
  $("resolution").textContent = video.videoHeight ? video.videoHeight + "p" : "";
  $("pip").hidden = !document.pictureInPictureEnabled || !video.videoWidth;
};
video.ontimeupdate = video.onprogress = video.ondurationchange = video.onloadedmetadata = progress;
seek.oninput = () => { video.currentTime = Number(seek.value); progress(); };
$("big").onclick = $("toggle").onclick = toggle;
video.onclick = () => {
  if (player.classList.contains("idle") && matchMedia("(pointer: coarse)").matches) reveal();
  else toggle();
};
player.onmousemove = player.onfocusin = player.onkeydown = reveal;
player.onmouseleave = () => { if (live()) hideControls(); };

const volume = $("volume");
$("sound").onclick = () => {
  if (!video.volume) { video.volume = 1; video.muted = false; }
  else video.muted = !video.muted;
};
volume.oninput = () => { video.muted = false; video.volume = Number(volume.value); };
video.onvolumechange = () => {
  const silent = video.muted || !video.volume;
  volume.value = silent ? 0 : video.volume;
  volume.style.setProperty("--pct", (100 * volume.value) + "%");
  icon($("sound"), silent ? "mute" : "audio", silent ? "Включить звук" : "Выключить звук");
};
$("speed").onclick = () => {
  const rates = [1, 1.25, 1.5, 2, 0.5, 0.75];
  speed = rates[(rates.indexOf(speed) + 1) % rates.length];
  video.playbackRate = speed;
  $("speed").textContent = speed.toLocaleString("ru") + "×";
};
$("pip").onclick = async () => {
  try {
    if (document.pictureInPictureElement) await document.exitPictureInPicture();
    else await video.requestPictureInPicture();
  } catch { $("pip").hidden = true; }
};
$("fullscreen").hidden = !document.fullscreenEnabled && !video.webkitEnterFullscreen;
$("fullscreen").onclick = async () => {
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else if (document.fullscreenEnabled) await player.requestFullscreen();
    else video.webkitEnterFullscreen();
  } catch { reveal(); }
};
document.onfullscreenchange = () => {
  icon($("fullscreen"), ...(document.fullscreenElement ? ["shrink","Свернуть"] : ["full","На весь экран"]));
  reveal();
};
const dialog = document.querySelector("dialog");
$("help").onclick = () => dialog.showModal();
$("close").onclick = () => dialog.close();
document.addEventListener("keydown", event => {
  if (event.ctrlKey || event.altKey || event.metaKey || dialog.open || event.target.matches("input")) return;
  const key = event.code;
  if (key === "Space" && !event.target.matches("button")) toggle();
  else if (key === "KeyM") $("sound").click();
  else if (key === "KeyF") $("fullscreen").click();
  else if (key === "Digit4") $("live").click();
  else if (/^Digit[123]$/.test(key)) document.querySelectorAll("#records button")[Number(key.at(-1))-1]?.click();
  else if (event.key === "?") $("help").click();
  else if (!seek.disabled && ["ArrowRight","ArrowLeft"].includes(key)) {
    video.currentTime += key === "ArrowRight" ? 5 : -5;
    reveal();
  } else return;
  event.preventDefault();
});
