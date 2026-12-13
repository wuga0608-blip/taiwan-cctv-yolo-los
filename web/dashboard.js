"use strict";

const byId = id => document.getElementById(id);
const city = byId("city");
const district = byId("district");
const road = byId("road");
const camera = byId("camera");
const image = byId("frame");
const directImage = byId("direct-frame");
const directPreview = byId("direct-preview");
const directToggle = byId("direct-toggle");
const directStatus = byId("direct-status");
const form = byId("calibration");
const geometry = ["upper", "lower", "upper_left", "upper_right", "lower_left", "lower_right"];
const measurements = ["distance_m", "speed_limit", "cycle_seconds"];
const modes = {idle: "待選鏡頭", preview: "只預覽", starting: "啟動 YOLO", counting: "統計中", stopping: "結算中"};
const collator = new Intl.Collator("zh-Hant");
let catalog = {cameras: [], cities: []};
let status = null;
let actionPending = false;
let revision = 0;
let frameKey = "";
let imageUrl = "";
let actionError = "";
let catalogReady = false;
let directTimeout;

async function request(path, body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)
  };
  const response = await fetch(path, {...options, signal: AbortSignal.timeout(5000)});
  if (!response.ok) {
    const detail = await response.json().catch(() => ({}));
    throw new Error(detail.error || "無法連接監測服務，請稍後再試。");
  }
  return response.json();
}

function options(select, values, placeholder, previous = select.value) {
  select.replaceChildren(new Option(placeholder, ""), ...values.map(([key, label]) => new Option(label, key)));
  if (values.some(([key]) => key === previous)) select.value = previous;
}

function names(values) {
  return [...new Set(values)].sort(collator.compare).map(value => [value, value]);
}

function filterCatalog() {
  const rows = catalog.cameras;
  options(city, names([...catalog.cities, ...rows.map(item => item.city)]), "全部縣市");
  const cityRows = rows.filter(item => !city.value || city.value === item.city);
  options(district, names(cityRows.map(item => item.district)), "全部行政區");
  const districtRows = cityRows.filter(item => !district.value || district.value === item.district);
  options(road, names(districtRows.flatMap(item => item.roads)), "全部路段");
  const keyword = byId("search").value.trim().replaceAll("臺", "台").toLowerCase();
  const matches = districtRows.filter(item => (!road.value || item.roads.includes(road.value))
    && `${item.name} ${item.city} ${item.district} ${item.roads.join(" ")}`.replaceAll("臺", "台").toLowerCase().includes(keyword));
  options(camera, matches.sort((a, b) => collator.compare(a.name, b.name)).map(item => [
    item.id, city.value ? item.name : `${item.city}｜${item.name}`
  ]), matches.length ? `選擇鏡頭（${matches.length} 支）` : "目前篩選條件下沒有可播放的鏡頭");
  updateControls();
}

function updateControls() {
  const active = Boolean(status && ["starting", "counting", "stopping"].includes(status.state));
  byId("preview").disabled = !camera.value || active || actionPending || !status;
  byId("refresh").disabled = !catalog.cities.includes(city.value) || status?.catalog_busy || actionPending || !status;
  byId("start").disabled = !status?.camera || status.state !== "preview" || actionPending;
  byId("stop").disabled = !active || status.state === "stopping" || actionPending;
  byId("settings").disabled = !status?.camera || active || actionPending;
}

function fillSettings() {
  geometry.forEach(key => { form.elements[key].value = Number((status.view[key] * 100).toFixed(5)); });
  measurements.forEach(key => { form.elements[key].value = status.view[key] || ""; });
  form.elements.line.value = status.line;
  form.elements.segment_name.value = status.view.segment_name;
  form.elements.covers_study_segment.checked = status.view.covers_study_segment;
  byId("calibration-status").textContent = "";
}

function settings() {
  const values = {};
  [...geometry, ...measurements, "line"].forEach(key => {
    values[key] = Number(form.elements[key].value);
  });
  values.camera = status.camera;
  values.segment_name = form.elements.segment_name.value;
  values.covers_study_segment = form.elements.covers_study_segment.checked;
  return values;
}

function setRows(id, rows) {
  byId(id).replaceChildren(...rows.map(([label, ...values]) => {
    const row = document.createElement("tr");
    const title = document.createElement("th");
    title.scope = "row";
    title.textContent = label;
    row.append(title);
    values.forEach(value => { row.insertCell().textContent = value ?? "—"; });
    return row;
  }));
}

function closeDirectPreview() {
  clearTimeout(directTimeout);
  directImage.removeAttribute("src");
  directImage.hidden = true;
  directStatus.textContent = "";
  directToggle.textContent = "直接預覽市府影像";
  byId("placeholder").hidden = !image.hidden;
}

function failDirectPreview() {
  if (!directImage.hasAttribute("src")) return;
  closeDirectPreview();
  directStatus.textContent = "瀏覽器未能持續讀取市府影像，請稍後重試。";
}

directToggle.addEventListener("click", () => {
  if (directImage.hasAttribute("src")) {
    closeDirectPreview();
    return;
  }
  if (!status?.direct_preview || directPreview.hidden) return;
  directStatus.textContent = "正在從瀏覽器連線到臺南市交通局…";
  directToggle.textContent = "關閉市府預覽";
  directTimeout = setTimeout(failDirectPreview, 12000);
  directImage.src = status.direct_preview;
});

directImage.addEventListener("load", () => {
  if (!directImage.hasAttribute("src") || !directImage.hidden) return;
  clearTimeout(directTimeout);
  directImage.hidden = false;
  byId("placeholder").hidden = true;
  directStatus.textContent = "正在顯示市府原始影像";
});

directImage.addEventListener("error", failDirectPreview);
window.addEventListener("pagehide", closeDirectPreview);

function clearFrame() {
  revision += 1;
  frameKey = "";
  if (imageUrl) URL.revokeObjectURL(imageUrl);
  imageUrl = "";
  image.removeAttribute("src");
  image.hidden = true;
  closeDirectPreview();
  directPreview.hidden = true;
  byId("placeholder").hidden = false;
}

function render(next) {
  const changedCamera = status?.camera !== next.camera;
  const finishedRefresh = Boolean(status?.catalog_busy && !next.catalog_busy);
  status = next;
  if (changedCamera) {
    clearFrame();
    if (next.camera) fillSettings();
  }
  if (next.stream !== "connected" && (imageUrl || frameKey)) clearFrame();
  directPreview.hidden = !next.direct_preview || next.stream === "connected";
  if (directPreview.hidden && directStatus.textContent) closeDirectPreview();
  if (finishedRefresh) refreshCatalog().catch(showError);
  byId("connection").textContent = "監測服務已連線";
  byId("connection").classList.remove("offline");
  byId("camera-name").textContent = next.name || "尚未選擇鏡頭";
  byId("placeholder").textContent = next.camera ? "等待鏡頭影像…" : "選擇鏡頭開啟預覽";
  byId("mode").textContent = modes[next.state];
  const age = next.age === null ? "" : `｜距最近原始影格 ${next.age} 秒`;
  byId("stream-status").textContent = next.stream_message + age;
  byId("error").textContent = actionError || next.error;
  byId("catalog-status").textContent = next.catalog_message;
  byId("parked").textContent = next.parked === null ? "" : `畫面內排除停車 ${next.parked}`;
  byId("los-status").textContent = next.camera ? next.los : "選擇鏡頭後可設定路段校正。";
  byId("observation").textContent = next.camera
    ? `${next.observation ? "上次觀測結束 " + next.observation.replace("T", " ") + "｜" : ""}有效觀測 ${next.seconds} 秒`
    : "";
  setRows("counts", next.counts);
  setRows("los", next.rows);
  updateControls();
}

function showError(error) {
  actionError = error.message;
  byId("error").textContent = actionError;
}

async function refreshCatalog() {
  catalog = await request("/api/catalog");
  catalogReady = true;
  filterCatalog();
}

async function action(path, body) {
  if (actionPending) return;
  actionPending = true;
  revision += 1;
  actionError = "";
  updateControls();
  try {
    render(await request(path, body));
    if (path === "/api/refresh" && !status.catalog_busy) await refreshCatalog();
    if (path === "/api/calibrate") byId("calibration-status").textContent = "已儲存，請在即時預覽查看線的位置。";
  } catch (error) {
    showError(error);
  } finally {
    actionPending = false;
    updateControls();
  }
}

async function pollStatus() {
  const currentRevision = revision;
  if (!actionPending) {
    try {
      const next = await request("/api/status");
      if (!actionPending && currentRevision === revision) render(next);
      if (!catalogReady) await refreshCatalog();
    } catch {
      byId("connection").textContent = "監測服務未連線";
      byId("connection").classList.add("offline");
      status = null;
      clearFrame();
      updateControls();
    }
  }
  setTimeout(pollStatus, 700);
}

async function pollFrame() {
  const currentRevision = revision;
  if (status?.camera && status.stream === "connected") {
    try {
      const response = await fetch(`/api/frame?after=${encodeURIComponent(frameKey)}`, {signal: AbortSignal.timeout(4000)});
      if (response.status === 200) {
        const jpeg = await response.blob();
        if (currentRevision === revision && status?.stream === "connected") {
          const previous = imageUrl;
          imageUrl = URL.createObjectURL(jpeg);
          image.src = imageUrl;
          image.hidden = false;
          byId("placeholder").hidden = true;
          frameKey = response.headers.get("X-Frame-Key");
          if (previous) URL.revokeObjectURL(previous);
        }
      }
    } catch {
      // Status polling clears the last image on disconnect or expiry.
    }
  }
  setTimeout(pollFrame, 125);
}

city.addEventListener("change", () => { district.value = ""; road.value = ""; filterCatalog(); });
district.addEventListener("change", () => { road.value = ""; filterCatalog(); });
road.addEventListener("change", filterCatalog);
byId("search").addEventListener("input", filterCatalog);
camera.addEventListener("change", updateControls);
camera.addEventListener("dblclick", () => byId("preview").click());
byId("preview").addEventListener("click", () => action("/api/select", {camera: camera.value}));
byId("refresh").addEventListener("click", () => action("/api/refresh", {city: city.value}));
byId("stop").addEventListener("click", () => action("/api/stop", {}));
form.addEventListener("submit", event => {
  event.preventDefault();
  if (status?.camera) action(`/api/${event.submitter?.value || "calibrate"}`, settings());
});
pollStatus();
pollFrame();

// File contents stay in this panel. No API call, storage or change to live state.
function observationLines(data) {
  const states = {
    observed: "觀測達標", interrupted: "斷線、停格或時段未完整",
    insufficient: "有效樣本不足", no_frames: "未取得可分析影格", error: "分析失敗"
  };
  const labels = {car: "汽車", motorcycle: "機車", bus: "公車", truck: "貨車", bicycle: "自行車", person: "行人"};
  function requireValid(ok) {
    if (!ok) throw Error();
  }
  function stamp(value) {
    requireValid(typeof value === "string" && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,6})?\+08:00$/.test(value));
    const time = Date.parse(value);
    requireValid(Number.isFinite(time));
    return time;
  }
  const count = n => Number.isSafeInteger(n) && n >= 0;
  const f = value => value.slice(0, 19).replace("T", " ");
  requireValid(data.schema === "fuchien.line.v1" && data.timezone === "Asia/Taipei" &&
    data.camera === "https://trafficvideo.tainan.gov.tw/7e8d489e" &&
    typeof data.state === "string" && Object.hasOwn(states, data.state));
  const start = stamp(data.start), end = stamp(data.end), duration = (end - start) / 1000;
  const seconds = data.valid_seconds;
  requireValid(duration >= 60 && duration < 86400 && Number.isFinite(seconds) && seconds >= 0 &&
    seconds <= duration && count(data.frames) && count(data.duplicates));
  const lines = [
    "府前路一段與台灣銀行前西桿（向西）｜" + states[data.state],
    "台灣時間 " + f(data.start) + " 至 " + f(data.end),
    "有效 " + seconds.toFixed(1) + " / " + duration + " 秒（" + (100 * seconds / duration).toFixed(1) +
      "%）｜分析 " + data.frames + " 張，略過重複 " + data.duplicates + " 張"
  ];
  if (data.frames) {
    const first = stamp(data.first_frame), last = stamp(data.last_frame);
    requireValid(start <= first && first <= last && last < end && seconds <= (last - first) / 1000 + 0.002);
    lines.push("首末影格接收 " + f(data.first_frame) + " 至 " + f(data.last_frame));
  } else {
    requireValid(data.first_frame === null && data.last_frame === null && seconds === 0);
  }
  if (data.state !== "observed") {
    requireValid(data.counts === null && data.directions === null && data.los.up === null && data.los.down === null);
    return [...lines, "車流與 LOS 資料不足，不能判為零車。"];
  }
  requireValid(data.frames >= 3 && seconds >= duration * 0.95 && seconds <= (data.frames - 1) * 2.5 &&
    stamp(data.first_frame) - start <= 2500 && end - stamp(data.last_frame) <= 2501);
  const c = data.counts, d = data.directions;
  requireValid(Object.keys(labels).every(key => count(c[key])) &&
    [d.vehicles_up, d.vehicles_down, d.person_up, d.person_down].every(count) &&
    d.vehicles_up + d.vehicles_down === c.car + c.motorcycle + c.bus + c.truck + c.bicycle &&
    d.person_up + d.person_down === c.person &&
    ["up", "down"].every(key => {
      const grade = data.los[key];
      return count(data.samples[key]) && (grade === null ||
        (typeof grade === "string" && /^[A-F]$/.test(grade) && data.samples[key] > 0 &&
          Number.isFinite(data.cycles) && data.cycles >= 10));
    }));
  lines.push("越線次數｜" + Object.keys(labels).map(key => labels[key] + " " + c[key]).join("、"),
    "畫面方向｜車輛 ↑ " + d.vehicles_up + " ↓ " + d.vehicles_down + "，行人 ↑ " + d.person_up + " ↓ " + d.person_down,
    "LOS ↑ " + (data.los.up ?? "資料不足") + "（" + data.samples.up + " 筆） ↓ " +
      (data.los.down ?? "資料不足") + "（" + data.samples.down + " 筆）");
  return lines;
}

const localInput = byId("local-report");
const localResult = byId("local-result");
function clearLocalReport() {
  localInput.value = "";
  localResult.replaceChildren();
}
byId("local-clear").addEventListener("click", clearLocalReport);
localInput.addEventListener("change", async () => {
  const file = localInput.files[0];
  localResult.replaceChildren();
  if (!file) return;
  try {
    if (file.size > 16384) throw Error();
    const lines = observationLines(JSON.parse(await file.text()));
    if (localInput.files[0] !== file) return;
    for (const line of lines) {
      const p = document.createElement("p");
      p.textContent = line;
      localResult.append(p);
    }
  } catch {
    if (localInput.files[0] === file) localResult.textContent = "無法讀取，請選擇府前路 v1 統計 JSON（上限 16 KB）。";
  }
});
