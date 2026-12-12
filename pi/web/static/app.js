"use strict";

const element = (id) => document.getElementById(id);
const buttons = [element("lock"), element("unlock")];
const image = element("camera");
const alerts = element("alerts");
const history = element("history");
const older = element("older");
const sessionKey = "doorlock.pending";
const stateLabels = { LOCKED: "잠김", UNLOCKED: "잠금 해제" };
const clock = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Seoul", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", fractionalSecondDigits: 3,
  hourCycle: "h23",
});

let cursor = 0;
let stream;
let online = false;
let serialReady = false;
let storageReady = true;
let busy = false;
let pending = loadPending();
let lastMessage = 0;
let firstHistory = null;
let videoRevision = null;
let checkingVideo = false;
let checkingBusy = false;
let starting = false;
let loaded = false;

async function request(path, options = {}) {
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), 5000);
  try {
    const response = await fetch(path, { ...options, signal: abort.signal });
    return { status: response.status, data: await response.json() };
  } finally {
    clearTimeout(timer);
  }
}

function updateControls() {
  element("pi-status").textContent = online ? "Pi 연결됨" : "Pi 연결 확인 중";
  buttons.forEach((button) => {
    button.disabled = !online || !serialReady || !storageReady || busy || pending !== null;
  });
}

function showState(status, state) {
  serialReady = status === "ready";
  element("door-state").textContent = stateLabels[state] || "현재 상태 확인 불가";
  const serialMessage = serialReady ? "시리얼 연결됨" : "시리얼 연결 확인 필요";
  element("serial-status").textContent = storageReady ? serialMessage : "기록 저장 확인 필요";
}

function showAvailability(current) {
  storageReady = current.storage_status === "ready";
  if (!storageReady) showState("unavailable", null);
  else if (current.cursor === cursor) showState(current.serial_status, current.state);
  busy = current.busy;
}

function recordRow(event) {
  const item = document.createElement("li");
  item.dataset.seq = event.seq;
  const label = document.createElement("span");
  const source = event.source === "KEYPAD" ? "현장 키패드" : "원격";
  label.textContent = `${event.label} · ${stateLabels[event.state]} · ${source}`;
  const time = document.createElement("time");
  time.dateTime = event.received_at;
  const parts = Object.fromEntries(
    clock.formatToParts(new Date(time.dateTime)).map(({ type, value }) => [type, value]),
  );
  time.textContent = `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}:${parts.second}.${parts.fractionalSecond} KST`;
  item.append(label, time);
  return item;
}

function addHistory(rows, prepend = false) {
  if (!rows.length) return;
  element("no-history").hidden = true;
  const entries = rows.map(recordRow);
  if (prepend) history.prepend(...entries);
  else history.append(...entries);
  firstHistory = firstHistory === null ? rows[0].seq : Math.min(firstHistory, rows[0].seq);
}

older.addEventListener("click", async () => {
  older.disabled = true;
  try {
    const response = await request(`/api/history?before=${firstHistory}&limit=50`);
    if (response.status !== 200) throw new Error("history");
    addHistory(response.data.history, true);
    older.hidden = !response.data.has_more;
    older.textContent = "이전 기록";
  } catch {
    older.textContent = "이전 기록 다시 불러오기";
  } finally {
    older.disabled = false;
  }
});

function connectEvents() {
  if (stream) stream.close();
  online = false;
  lastMessage = performance.now();
  updateControls();
  const source = new EventSource(`/api/events?after=${cursor}`);
  stream = source;
  source.addEventListener("state", (message) => {
    if (stream !== source) return;
    lastMessage = performance.now();
    const event = JSON.parse(message.data);
    if (event.seq <= cursor) return;
    cursor = event.seq;
    if (storageReady) showState(event.serial_status, event.current_state);
    if (event.label) {
      element("no-alerts").hidden = true;
      alerts.append(recordRow(event));
      if (alerts.childElementCount > 20) alerts.firstElementChild.remove();
      addHistory([event]);
    }
    updateControls();
  });
  for (const name of ["ready", "heartbeat", "storage"]) {
    source.addEventListener(name, (message) => {
      if (stream !== source) return;
      lastMessage = performance.now();
      showAvailability(JSON.parse(message.data));
      if (name === "ready") online = true;
      updateControls();
    });
  }
  source.onerror = () => {
    if (stream !== source) return;
    online = false;
    updateControls();
  };
}

async function initialize() {
  if (starting || loaded) return;
  starting = true;
  try {
    const response = await request("/api/snapshot");
    if (response.status !== 200) throw new Error("snapshot");
    const initial = response.data;
    cursor = initial.cursor;
    showAvailability(initial);
    addHistory(initial.history);
    element("no-history").textContent = "아직 변경 기록이 없습니다.";
    older.hidden = initial.history.length < 50;
    loaded = true;
    connectEvents();
  } catch {
    setTimeout(initialize, 2000);
  } finally {
    starting = false;
  }
}

async function refreshBusy() {
  if (checkingBusy || !online || !busy) return;
  checkingBusy = true;
  try {
    const response = await request("/api/snapshot");
    if (response.status === 200) busy = response.data.busy;
  } catch {
    // Keep the controls disabled while the Pi cannot confirm availability.
  } finally {
    checkingBusy = false;
    updateControls();
  }
}

function loadPending() {
  try {
    return JSON.parse(sessionStorage.getItem(sessionKey));
  } catch {
    return null;
  }
}

function savePending(command) {
  pending = command;
  try {
    if (command) sessionStorage.setItem(sessionKey, JSON.stringify(command));
    else sessionStorage.removeItem(sessionKey);
  } catch {
    // Keep the in-memory command when session storage is unavailable.
  }
}

const waitForPoll = () => new Promise((resolve) => setTimeout(resolve, 500));

async function followCommand(command, submit) {
  const result = element("result");
  result.textContent = "Uno 회신 대기 중";
  updateControls();
  while (pending === command) {
    try {
      const response = submit
        ? await request("/api/commands", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(command),
        })
        : await request(`/api/commands/${command.web_id}`);

      if (submit && response.status === 503 && response.data.error === "storage_unavailable") {
        result.textContent = "기록 저장 확인 필요 · 조작 요청을 접수하지 못했습니다";
        savePending(null);
        showAvailability({ storage_status: "unavailable", busy: false });
        updateControls();
        return;
      }
      submit = !submit && response.status === 404;
      if (response.status === 200 && response.data.status !== "pending") {
        const outcome = response.data;
        const messages = {
          success: `조작 성공 · ${stateLabels[outcome.state]}${outcome.effect === "UNCHANGED" ? " 상태 유지" : ""}`,
          rejected: `Uno가 요청을 거부했습니다 (${outcome.error})`,
          unknown: "결과 확인 불가 (시리얼 연결 확인 필요)",
          busy: "다른 요청 처리 중",
        };
        result.textContent = messages[outcome.status];
        if (outcome.status === "busy") busy = true;
        savePending(null);
        updateControls();
        return;
      }
      if ([400, 403, 409, 415].includes(response.status)) {
        result.textContent = "조작 요청을 접수하지 못했습니다";
        savePending(null);
        updateControls();
        return;
      }
      result.textContent = response.data.error === "storage_unavailable"
        ? "기록 저장 확인 중 · 조작 결과 조회 대기"
        : "Uno 회신 대기 중";
    } catch {
      submit = false;
      result.textContent = "Pi 연결 확인 중 · 조작 결과 조회 대기";
    }
    await waitForPoll();
  }
}

buttons.forEach((button) => button.addEventListener("click", () => {
  if (button.disabled) return;
  const command = { web_id: crypto.randomUUID(), target: button.dataset.target };
  savePending(command);
  followCommand(command, true);
}));

function hideVideo() {
  videoRevision = null;
  image.removeAttribute("src");
  image.hidden = true;
  element("video-placeholder").hidden = false;
  element("video-status").textContent = "영상 연결 확인 중";
}

image.addEventListener("error", () => { if (videoRevision !== null) hideVideo(); });
image.addEventListener("load", () => {
  if (videoRevision === null) return;
  image.hidden = false;
  element("video-placeholder").hidden = true;
  element("video-status").textContent = "영상 연결됨";
});

async function checkCamera() {
  if (checkingVideo) return;
  checkingVideo = true;
  try {
    const response = await request("/api/camera");
    if (response.status !== 200 || response.data.status !== "ready") {
      hideVideo();
    } else if (videoRevision !== response.data.stream_revision) {
      hideVideo();
      videoRevision = response.data.stream_revision;
      image.src = `/camera.mjpg?revision=${videoRevision}`;
    }
  } catch {
    hideVideo();
  } finally {
    checkingVideo = false;
  }
}

function checkEvents() {
  if (loaded && performance.now() - lastMessage > 20000) connectEvents();
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) return;
  checkCamera();
  if (loaded && (!stream || stream.readyState !== EventSource.OPEN)) connectEvents();
  else checkEvents();
});

window.addEventListener("pagehide", () => {
  stream?.close();
  stream = null;
  hideVideo();
});
window.addEventListener("pageshow", (event) => {
  if (event.persisted) {
    checkCamera();
    if (loaded) connectEvents();
  }
});

initialize();
checkCamera();
if (pending) followCommand(pending, false);
setInterval(checkCamera, 2000);
setInterval(checkEvents, 1000);
setInterval(refreshBusy, 500);
