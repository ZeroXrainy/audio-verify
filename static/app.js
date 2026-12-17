const $ = (id) => document.getElementById(id);

let currentTask = null;
let pollTimer = null;

async function api(path, options) {
  const resp = await fetch(path, options);
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.error || ("HTTP " + resp.status));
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

init();
