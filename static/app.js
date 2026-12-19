const $ = (id) => document.getElementById(id);

let currentTask = null;
let pollTimer = null;

async function api(path, options) {
  const resp = await fetch(path, options);
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const err = new Error(data.error || ("HTTP " + resp.status));
    err.data = data;
    throw err;
  }
  return data;
}

function hint(text) {
  $("hint").textContent = text || "";
}

function collectOptions() {
  return {
    strictness: $("strictness").value,
    workers: Number($("workers").value) || 4,
    segments: Number($("segments").value) || 6,
    spectral_mode: $("spectral").value,
    detect_hires: $("detect_hires").checked,
    detect_depth: $("detect_depth").checked,
    detect_stereo: $("detect_stereo").checked,
    recursive: $("recursive").checked,
    use_cache: $("use_cache").checked,
  };
}

function showProgress(done, total, current) {
  $("progressWrap").hidden = false;
  const ratio = total > 0 ? (done / total) : 0;
  $("barFill").style.width = Math.round(ratio * 100) + "%";
  const parts = [];
  if (total > 0) {
    parts.push("已完成 " + done + " / " + total);
  } else {
    parts.push("正在扫描…");
  }
  if (current) {
    parts.push("当前：" + current);
  }
  $("progressText").textContent = parts.join("　");
}

function resetButtons() {
  $("start").disabled = false;
  $("stop").hidden = true;
}

function showDone(state) {
  $("doneWrap").hidden = false;
  $("openReport").onclick = () => window.open(state.report_url, "_blank");
  $("openCsv").onclick = () => {
    const url = "/reports/" + encodeURIComponent(state.report_id) + "/report.csv";
    window.open(url, "_blank");
  };
  $("doneText").textContent = state.elapsed ? ("用时 " + state.elapsed + " 秒") : "";
  loadHistory();
}

async function start() {
  const path = $("path").value.trim();
  if (!path) {
    hint("请先填写或选择音乐文件夹");
    return;
  }
  hint("");
  $("start").disabled = true;
  $("stop").hidden = false;
  $("doneWrap").hidden = true;
  showProgress(0, 0, "");
  try {
    const res = await api("/api/analyze", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: path, options: collectOptions() }),
    });
    currentTask = res.task;
    poll();
  } catch (err) {
    hint(err.message);
    resetButtons();
    $("progressWrap").hidden = true;
  }
}

async function poll() {
  if (!currentTask) {
    return;
  }
  try {
    const state = await api("/api/progress?task=" + encodeURIComponent(currentTask));
    showProgress(state.done, state.total, state.current);
    if (state.status === "done") {
      currentTask = null;
      resetButtons();
      showDone(state);
      return;
    }
    if (state.status === "cancelled") {
      currentTask = null;
      resetButtons();
      hint("已停止");
      if (state.report_id) {
        showDone(state);
      }
      return;
    }
    if (state.status === "error") {
      currentTask = null;
      resetButtons();
      hint("分析失败：" + state.error);
      return;
    }
    pollTimer = setTimeout(poll, 900);
  } catch (err) {
    currentTask = null;
    resetButtons();
    hint(err.message);
  }
}

async function stop() {
  if (!currentTask) {
    return;
  }
  try {
    await api("/api/cancel", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ task: currentTask }),
    });
    hint("正在停止…");
  } catch (err) {
    hint(err.message);
  }
}

async function browse() {
  const btn = $("browse");
  btn.disabled = true;
  btn.textContent = "选择中…";
  try {
    const res = await api("/api/browse", { method: "POST" });
    if (res.path) {
      $("path").value = res.path;
    }
  } catch (err) {
    hint(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "选择";
  }
}

function verdictCounts(summary) {
  if (!summary) {
    return "";
  }
  return "不合格 " + (summary.fail || 0) + " · 可疑 " + (summary.suspect || 0) + " · 合格 " + (summary.pass || 0);
}

async function loadHistory() {
  const list = $("historyList");
  if (list.hidden) {
    return;
  }
  try {
    const res = await api("/api/reports");
    list.innerHTML = "";
    if (!res.reports.length) {
      list.innerHTML = '<li class="muted">还没有历史报告</li>';
      return;
    }
    for (const item of res.reports.slice(0, 20)) {
      const li = document.createElement("li");
      const link = document.createElement("a");
      link.href = "/reports/" + encodeURIComponent(item.id) + "/report.html";
      link.target = "_blank";
      link.textContent = String(item.created_at || "").replace("T", " ") + "　" + item.root;
      link.title = item.root;
      const tag = document.createElement("span");
      tag.className = "tag";
      tag.textContent = verdictCounts(item.summary);
      li.appendChild(link);
      li.appendChild(tag);
      list.appendChild(li);
    }
  } catch (err) {
    list.innerHTML = '<li class="muted">读取历史失败：' + err.message + "</li>";
  }
}

/* ---------------- 修复下载 ---------------- */
let dlTask = null;
let dlPollTimer = null;
let dlItems = [];
let dlChecked = new Set();
let dlReportId = "";

function fmtDur(sec) {
  const n = Number(sec) || 0;
  if (n <= 0) {
    return "—";
  }
  return Math.floor(n / 60) + ":" + String(Math.floor(n % 60)).padStart(2, "0");
}

function updateDlButton() {
  $("dlStart").disabled = !dlReportId || dlChecked.size === 0 || !dlItems.length;
  $("dlHint").textContent = dlItems.length
    ? ("已选 " + dlChecked.size + " / " + dlItems.length + " 条")
    : "";
}

function reportLabel(r) {
  const s = r.summary || {};
  const when = String(r.created_at || "").replace("T", " ");
  return when + "　·　" + (r.root || "（未知目录）")
    + "　·　共 " + (s.total || 0) + " 首（不合格 " + (s.fail || 0) + " / 可疑 " + (s.suspect || 0) + "）";
}

function updateReportInfo() {
  const sel = $("dlReport");
  const info = $("dlReportInfo");
  if (!sel || !info) {
    return;
  }
  const opt = sel.options[sel.selectedIndex];
  info.textContent = opt && opt.value ? opt.textContent : "";
}

async function loadDownloadReports() {
  const state = $("dlCliState");
  const missing = $("dlMissing");
  const body = $("dlBody");
  try {
    const data = await api("/api/download/status");
    const ok = !!(data.cli && data.cli.found);
    if (ok) {
      missing.hidden = true;
      body.hidden = false;
      state.textContent = "MusicDl 已就绪：" + data.cli.path;
      state.className = "sub ok-text";
    } else {
      missing.hidden = false;
      body.hidden = true;
      $("dlMissingText").textContent = (data.cli && data.cli.hint) || "没找到 musicdl-cli.exe";
      state.textContent = "";
    }
    const sel = $("dlReport");
    const reports = (data.reports || []).filter(function (r) {
      const s = r.summary || {};
      return ((s.fail || 0) + (s.suspect || 0)) > 0;
    });
    sel.innerHTML = "";
    if (!reports.length) {
      sel.innerHTML = '<option value="">暂无含问题的报告</option>';
      updateReportInfo();
      return;
    }
    for (const r of reports) {
      const opt = document.createElement("option");
      opt.value = r.id;
      opt.textContent = reportLabel(r);
      sel.appendChild(opt);
    }
    updateReportInfo();
  } catch (err) {
    state.textContent = "读取下载状态失败：" + err.message;
  }
}

function switchView(name) {
  const target = name === "download" ? "viewDownload" : "viewDetect";
  $("viewDetect").hidden = target !== "viewDetect";
  $("viewDownload").hidden = target !== "viewDownload";
  $("navDetect").classList.toggle("active", target === "viewDetect");
  $("navDownload").classList.toggle("active", target === "viewDownload");
  if (target === "viewDownload") {
    loadDownloadReports();
  }
}

function renderDlList() {
  const box = $("dlList");
  box.hidden = false;
  box.innerHTML = "";
  dlChecked = new Set();
  if (!dlItems.length) {
    box.innerHTML = '<p class="muted" style="padding:14px">这个条件下没有条目</p>';
    updateDlButton();
    return;
  }
  dlItems.forEach(function (item, index) {
    const row = document.createElement("label");
    row.className = "dl-row";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = true;
    dlChecked.add(index);
    cb.addEventListener("change", function () {
      if (cb.checked) {
        dlChecked.add(index);
      } else {
        dlChecked.delete(index);
      }
      updateDlButton();
    });
    const main = document.createElement("div");
    main.className = "dl-main";
    const name = document.createElement("div");
    name.className = "dl-name";
    name.textContent = item.name;
    const meta = document.createElement("div");
    meta.className = "dl-meta";
    meta.textContent = item.verdict_label + " · " + fmtDur(item.duration)
      + " · 搜索：" + item.title + (item.artist ? " / " + item.artist : "");
    main.appendChild(name);
    main.appendChild(meta);
    row.appendChild(cb);
    row.appendChild(main);
    box.appendChild(row);
  });
  updateDlButton();
}

async function loadDlCandidates() {
  dlReportId = $("dlReport").value;
  if (!dlReportId) {
    alert("请先选择一份报告");
    return;
  }
  $("dlLoad").disabled = true;
  $("dlLoad").textContent = "载入中…";
  try {
    const levels = $("dlLevels").value;
    const data = await api("/api/download/candidates?report=" + encodeURIComponent(dlReportId)
      + "&levels=" + encodeURIComponent(levels));
    dlItems = data.items || [];
    renderDlList();
    $("dlHint").textContent = dlItems.length ? ("共 " + dlItems.length + " 条，默认全选") : "";
  } catch (err) {
    alert("载入候选失败：" + err.message);
  } finally {
    $("dlLoad").disabled = false;
    $("dlLoad").textContent = "载入候选";
  }
}

async function startDownload() {
  if (!dlReportId) {
    alert("请先选择报告并载入候选");
    return;
  }
  const picked = dlItems.filter(function (_, index) { return dlChecked.has(index); });
  if (!picked.length) {
    alert("没有选中任何歌曲");
    return;
  }
  $("dlStart").disabled = true;
  $("dlStop").hidden = false;
  $("dlDoneWrap").hidden = true;
  $("dlProgressWrap").hidden = false;
  $("dlLog").textContent = "";
  $("dlBarFill").style.width = "0%";
  $("dlProgressText").textContent = "正在准备…";
  try {
    const res = await api("/api/download/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        report: dlReportId,
        items: picked,
        options: {
          quality: $("dlQuality").value,
          allow_fallback: $("dlFallback").checked,
          organize: "flat",
          download: true,
          limit: 10,
        },
      }),
    });
    dlTask = res.task;
    pollDownload();
  } catch (err) {
    $("dlStart").disabled = false;
    $("dlStop").hidden = true;
    $("dlProgressWrap").hidden = true;
    if (err.data && err.data.missing_cli) {
      alert("缺少 musicdl-cli.exe\n\n" + err.message);
    } else {
      alert("无法开始下载：" + err.message);
    }
  }
}

async function pollDownload() {
  if (!dlTask) {
    return;
  }
  try {
    const state = await api("/api/download/progress?task=" + encodeURIComponent(dlTask));
    const total = state.total || 0;
    const done = state.done || 0;
    $("dlBarFill").style.width = (total > 0 ? Math.round((done / total) * 100) : 0) + "%";
    $("dlProgressText").textContent = "已完成 " + done + " / " + total
      + (state.current ? "　当前：" + state.current : "");
    if (state.log && state.log.length) {
      $("dlLog").textContent = state.log.join("\n");
      $("dlLog").scrollTop = $("dlLog").scrollHeight;
    }
    if (state.status === "done" || state.status === "cancelled" || state.status === "error") {
      dlTask = null;
      $("dlStop").hidden = true;
      $("dlStart").disabled = false;
      if (state.status === "error") {
        alert("下载任务失败：" + state.error);
      } else {
        $("dlDoneWrap").hidden = false;
        $("dlDoneText").textContent = state.status === "cancelled"
          ? "已停止" : ("用时 " + state.elapsed + " 秒");
        $("dlOpenReport").onclick = function () {
          if (state.report_url) {
            window.open(state.report_url, "_blank");
          }
        };
      }
      return;
    }
    dlPollTimer = setTimeout(pollDownload, 1000);
  } catch (err) {
    dlTask = null;
    $("dlStart").disabled = false;
    $("dlStop").hidden = true;
    alert("进度查询失败：" + err.message);
  }
}

async function stopDownload() {
  if (!dlTask) {
    return;
  }
  try {
    await api("/api/download/cancel", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ task: dlTask }),
    });
    $("dlProgressText").textContent = "正在停止…";
  } catch (err) {
    alert(err.message);
  }
}

async function init() {
  try {
    const sys = await api("/api/system");
    if (!sys.ready) {
      $("sysinfo").textContent = "找不到 ffmpeg / ffprobe：请把两个 exe 放进程序目录下的 bin 文件夹。";
      $("start").disabled = true;
    } else {
      const shortVersion = String(sys.version || "").split(" Copyright")[0].trim();
      const suffix = sys.license === "LGPL" ? "" : "　· " + sys.license + " 构建";
      $("sysinfo").textContent = shortVersion + suffix;
    }
  } catch (err) {
    $("sysinfo").textContent = "无法连接本地服务：" + err.message;
  }
  loadHistory();
  loadDownloadReports();
}

$("browse").addEventListener("click", browse);
$("start").addEventListener("click", start);
$("stop").addEventListener("click", stop);
$("toggleHistory").addEventListener("click", () => {
  const list = $("historyList");
  list.hidden = !list.hidden;
  if (!list.hidden) {
    loadHistory();
  }
});
$("path").addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    start();
  }
});

$("dlLoad").addEventListener("click", loadDlCandidates);
$("dlStart").addEventListener("click", startDownload);
$("dlStop").addEventListener("click", stopDownload);
$("navDetect").addEventListener("click", function () { switchView("detect"); });
$("navDownload").addEventListener("click", function () { switchView("download"); });
$("dlReport").addEventListener("change", updateReportInfo);
$("dlAll").addEventListener("change", function (event) {
  dlChecked = new Set();
  const boxes = document.querySelectorAll("#dlList input[type=checkbox]");
  boxes.forEach(function (box, index) {
    box.checked = event.target.checked;
    if (event.target.checked) {
      dlChecked.add(index);
    }
  });
  updateDlButton();
});

init();
