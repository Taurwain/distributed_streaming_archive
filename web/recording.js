// Only the synthetic signal is available to this demonstration control.
const endpoint = "http://127.0.0.1:18082/session";
const button = document.createElement("button");
button.id = "record";
button.type = "button";
button.hidden = true;
button.title = "Отправить 20 секунд тестового эфира в архив. Камера и микрофон не используются.";
document.getElementById("profile").after(button);
let enabled = false, busy = false, full = false, lastPoll = 0, current, openReplay;
let awaitingReceipt = false, startedAt = 0, offline = false;

function paint() {
  button.hidden = !enabled;
  if (!enabled) return;
  const running = current?.state === "running";
  const seconds = running ? Math.ceil(20 - (Date.now() - current.started_ms) / 1000) : 0;
  button.disabled = running || busy || full || !current || offline;
  button.classList.toggle("saving", running);
  button.textContent = offline ? "Восстанавливаем связь…" : !current ? "Проверка записи…" : running ?
    (seconds > 0 ? "Идёт запись · " + Math.min(seconds,20) + " с" : "Сохранение в архив…") :
    full ? "Каталог заполнен" : current.state === "error" ? "Сбой · Повторить запись" : "Сохранить 20 с эфира";
  button.onclick = () => update(true);
  if (current?.state === "ready" && current.id && openReplay && !busy) {
    button.disabled = false;
    button.textContent = "Открыть сохранённую запись";
    button.onclick = () => {
      const id = current.id;
      lastPoll = 0;
      openReplay(id);
    };
  }
}

async function update(start) {
  if (busy) return;
  busy = true;
  lastPoll = performance.now();
  if (start) {
    // POST may be accepted even if its response is lost. Poll before offering a retry.
    awaitingReceipt = true;
    startedAt = Date.now();
    button.disabled = true;
    button.textContent = "Запуск записи…";
  }
  try {
    const response = await fetch(endpoint, {method:start ? "POST" : "GET",
      headers:start ? {"X-Archive-Demo":"record"} : {},
      signal:AbortSignal.timeout(6000), cache:"no-store", credentials:"omit"});
    if (!response.ok && response.status !== 409) throw new Error();
    const status = await response.json();
    offline = false;
    if (status.state === "running") {
      awaitingReceipt = true;
      startedAt = status.started_ms;
      current = status;
    } else if (awaitingReceipt) {
      current = status.started_ms >= startedAt ? status : {state:"error"};
      awaitingReceipt = false;
    } else if (!current) current = {state:"idle"};
  } catch {
    offline = true;
  } finally {
    busy = false;
    paint();
  }
}

export function recordPanel(visible, atCapacity, open) {
  if (!visible && enabled && current?.state === "ready") current = {state:"idle"};
  enabled = visible;
  full = atCapacity;
  openReplay = open;
  if (enabled && (!lastPoll || performance.now()-lastPoll > (awaitingReceipt || offline ? 800 : 4500))) update(false);
  paint();
}
