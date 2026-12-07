/* 双工位 CI 打包值守台前端：原生 JS，1s 轮询 /api/state。 */
(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  let state = null;
  let activeTab = "pending";
  let demoRunning = false;
  const stationSig = {};

  // ---------------- 基础工具 ----------------

  function escapeHtml(v) {
    if (v === null || v === undefined) return "";
    return String(v).replace(/[&<>"']/g, (ch) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]
    ));
  }

  function fmtTime(ts) {
    if (!ts) return "—";
    const d = new Date(ts * 1000);
    const p = (n) => String(n).padStart(2, "0");
    return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  }

  function fmtElapsed(sec) {
    sec = Math.max(0, Math.floor(sec));
    if (sec < 60) return `${sec}s`;
    return `${Math.floor(sec / 60)}m${sec % 60}s`;
  }

  let toastTimer = null;
  function toast(msg, type = "") {
    const el = $("#toast");
    el.textContent = msg;
    el.className = `toast ${type === "err" ? "toast-err" : type === "ok" ? "toast-ok" : ""}`;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 3600);
  }

  async function api(path, options = {}) {
    const opts = { headers: { "Content-Type": "application/json" }, ...options };
    if (opts.body && typeof opts.body !== "string") opts.body = JSON.stringify(opts.body);
    let resp;
    try {
      resp = await fetch(path, opts);
    } catch (e) {
      throw new Error(`网络请求失败：${e.message}`);
    }
    let data = null;
    try { data = await resp.json(); } catch (_) { /* 非 JSON */ }
    if (!resp.ok || (data && data.ok === false)) {
      throw new Error((data && data.error) || `HTTP ${resp.status}`);
    }
    return data || {};
  }

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function stationById(sid) {
    return state.stations.find((s) => s.id === sid);
  }

  async function waitFor(predicate, timeoutMs = 20000, label = "条件") {
    const t0 = Date.now();
    let lastErr = null;
    while (Date.now() - t0 < timeoutMs) {
      await refresh({ silent: true });
      try {
        const v = predicate(state);
        if (v) return v;
      } catch (e) { lastErr = e; }
      await sleep(300);
    }
    throw new Error(`等待超时（${label}）${lastErr ? `：${lastErr.message}` : ""}`);
  }

  // ---------------- 数据刷新与渲染 ----------------

  async function refresh({ silent = false } = {}) {
    try {
      state = await api("/api/state");
      $("#health-dot").className = "dot dot-ok";
      $("#health-text").textContent = "引擎在线";
      render();
    } catch (e) {
      $("#health-dot").className = "dot dot-bad";
      $("#health-text").textContent = "连接断开";
      if (!silent) toast(e.message, "err");
    }
  }

  function render() {
    if (!state) return;
    renderStations();
    renderBadges();
    renderActivePane();
    $("#clock").textContent = fmtTime(state.server_time);
    updateElapsed();
  }

  function updateElapsed() {
    $$("[data-elapsed]").forEach((el) => {
      const started = parseFloat(el.dataset.elapsed);
      if (Number.isFinite(started)) el.textContent = fmtElapsed(Date.now() / 1000 - started);
    });
  }

  function renderBadges() {
    const c = state.counts;
    $("#badge-pending").textContent = c.tasks_pending;
    $("#badge-pending").className = `badge ${c.tasks_pending ? "badge-warn" : ""}`;
    $("#badge-tasks").textContent = c.tasks_total;
    const bkBadge = $("#badge-backups");
    if (bkBadge) {
      bkBadge.textContent = c.backups_total || 0;
      bkBadge.className = `badge ${c.backups_waiting ? "badge-warn" : c.backups_verified ? "badge-ok" : ""}`;
    }
    $("#badge-checks").textContent = c.checks_total;
    $("#badge-checks").className = `badge ${c.checks_stale ? "badge-ok" : ""}`;
    $("#badge-dispatches").textContent = state.dispatches.length;
    $("#badge-events").textContent = state.events.length;
  }

  // ---------------- 工位卡片 ----------------

  function checkChip(c) {
    if (c.state !== "finished") {
      return `<span class="chip chip-${c.state === "running" ? "running" : "queued"}">${c.state_label}</span>`;
    }
    if (c.stale) return `<span class="chip chip-stale" title="发起于重置前代次 ${c.epoch}，完成时代次已变更">迟回忽略</span>`;
    return `<span class="chip chip-${c.result === "pass" ? "pass" : "fail"}">${c.result_label}</span>`;
  }

  function stationCardHtml(s) {
    const cur = s.current_job;
    const slotHtml = cur
      ? `<span class="slot-busy">● 名额占用中</span>
         <span class="slot-job">${escapeHtml(cur.kind_label)} ${escapeHtml(cur.id)}${cur.task_id ? " · " + escapeHtml(cur.task_id) : ""}${cur.check_id ? " · " + escapeHtml(cur.check_id) : ""}</span>
         <span class="slot-pid">pid ${cur.pid ?? "…"} · 已运行 <span data-elapsed="${cur.started_at}">0s</span></span>`
      : `<span class="slot-free">○ 执行名额空闲（打包与自检共用）</span>`;

    const queueChips = s.queue.map((j) =>
      `<span class="q-chip ${j.kind === "check" ? "q-check" : ""}">${escapeHtml(j.kind_label)} ${escapeHtml(j.id)}${j.task_id ? "·" + escapeHtml(j.task_id) : ""}</span>`
    ).join("");

    const recent = state.checks.filter((c) => c.station_id === s.id).slice(0, 3);
    const recentHtml = recent.length
      ? `<div class="mini-checks">${recent.map((c) => `
          <div class="mini-check" data-log="check:${c.id}" title="点击查看 ${c.id} 完整日志" style="cursor:pointer">
            <span class="mc-id">${escapeHtml(c.id)}</span>
            ${checkChip(c)}
            <span class="mc-reason">${escapeHtml(c.reason_label)} · 代次${c.epoch}</span>
          </div>`).join("")}</div>`
      : `<div class="mini-checks"><span class="muted" style="font-size:12px">暂无自检记录（任务失败后会自动安排）</span></div>`;

    return `
      <article class="card station-card s-${s.status}" data-sid="${s.id}">
        <div class="station-head">
          <div class="station-title">
            <h2>${escapeHtml(s.name)}</h2>
            <span class="epoch-chip" title="派单代次：每次重置 +1，旧自检按代次作废">代次 #${s.epoch}</span>
            ${s.reset_count ? `<span class="epoch-chip">重置 ${s.reset_count} 次</span>` : ""}
          </div>
          <span class="badge-state badge-${s.status}">${escapeHtml(s.status_label)}</span>
        </div>
        <p class="station-desc">${stationDesc(s)}</p>

        <div class="slot-box">
          <div class="slot-line">${slotHtml}</div>
          <div class="queue-chips">${queueChips || `<span class="muted" style="font-size:12px">队列空</span>`}</div>
        </div>

        <div class="stat-row">
          <span>构建成功 <b>${s.stats.builds_ok}</b></span>
          <span>构建失败 <b>${s.stats.builds_failed}</b></span>
          <span>自检通过 <b>${s.stats.checks_pass}</b></span>
          <span>自检失败 <b>${s.stats.checks_fail}</b></span>
          <span>隔离 <b>${s.stats.isolates}</b></span>
          <span>留包副本成功 <b>${s.stats.backup_copies_ok ?? 0}</b></span>
          <span>留包副本失败 <b>${s.stats.backup_copies_failed ?? 0}</b></span>
        </div>

        <div class="ctrl-grid">
          <div class="ctrl">
            <div>
              <div class="ctrl-label">写盘故障注入（模拟工位磁盘）</div>
              <div class="ctrl-sub">${s.disk_fault
                ? '<span class="fault-state-on">● 故障开启：写盘必失败</span>'
                : '<span class="fault-state-off">○ 正常：写探针可通过</span>'}</div>
            </div>
            <label class="switch" title="切换工位写盘故障模拟">
              <input type="checkbox" data-act="fault" data-sid="${s.id}" ${s.disk_fault ? "checked" : ""}>
              <span class="slider"></span>
            </label>
          </div>
          <div class="ctrl">
            <div>
              <div class="ctrl-label">自检速度档位</div>
              <div class="ctrl-sub">快检≈${s.fast_seconds}s ｜ 慢检≈${s.slow_seconds}s</div>
            </div>
            <select data-act="mode" data-sid="${s.id}" aria-label="自检速度档位">
              <option value="fast" ${s.check_mode === "fast" ? "selected" : ""}>快自检</option>
              <option value="slow" ${s.check_mode === "slow" ? "selected" : ""}>慢自检</option>
            </select>
          </div>
        </div>

        <div class="station-actions">
          <button class="btn btn-success" data-act="task" data-sid="${s.id}" data-sample="ok">提交正常样例</button>
          <button class="btn btn-warn" data-act="task" data-sid="${s.id}" data-sample="fail">提交失败样例</button>
          <button class="btn btn-outline" data-act="check" data-sid="${s.id}">发起自检</button>
          <button class="btn btn-danger-ghost" data-act="reset" data-sid="${s.id}">重置工位</button>
        </div>

        <div class="recent-checks">
          <h4>最近自检（点击行看日志）</h4>
          ${recentHtml}
        </div>
      </article>`;
  }

  function stationDesc(s) {
    if (s.status === "isolated") {
      return "⛔ 自检失败，工位已隔离：不再接收新派单，排队构建已退回待派。修复（关闭写盘故障）后请点「重置工位」，新自检通过才恢复。";
    }
    if (s.status === "rechecking") {
      return "⏳ 已重置：代次已提升，重置后的新自检完成前不派单；重置前在途自检的迟回结论将被忽略。";
    }
    if (s.disk_fault) {
      return "⚠️ 工位处于「写盘故障注入」状态：提交的打包会在写盘步骤失败并联动自检，自检大概率判定隔离。";
    }
    return "✅ 工位正常接单：打包与自检在唯一执行名额内串行；任务失败会自动联动同工位自检裁决。";
  }

  function renderStations() {
    const wrap = $("#stations");
    state.stations.forEach((s) => {
      const sig = JSON.stringify([
        s.status, s.epoch, s.reset_count, s.disk_fault, s.check_mode,
        s.queue_depth,
        s.current_job && [s.current_job.id, s.current_job.state, s.current_job.pid, s.current_job.started_at],
        s.queue.map((j) => [j.id, j.state]),
        s.stats,
        state.checks.filter((c) => c.station_id === s.id).slice(0, 3)
          .map((c) => [c.id, c.state, c.result, c.stale]),
      ]);
      if (stationSig[s.id] === sig) return; // 无实质变化不重建，避免打断控件操作
      stationSig[s.id] = sig;
      const existing = wrap.querySelector(`.station-card[data-sid="${s.id}"]`);
      const html = stationCardHtml(s);
      if (existing) {
        const tmp = document.createElement("div");
        tmp.innerHTML = html;
        existing.replaceWith(tmp.firstElementChild);
      } else {
        wrap.insertAdjacentHTML("beforeend", html);
      }
    });
  }

  // ---------------- 标签页与表格 ----------------

  function switchTab(name) {
    activeTab = name;
    $$(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
    $$(".pane").forEach((p) => p.classList.toggle("hidden", p.dataset.pane !== name));
  }

  function pill(cls, text) {
    return `<span class="pill pill-${cls}">${escapeHtml(text)}</span>`;
  }

  function renderActivePane() {
    if (activeTab === "pending") renderPending();
    else if (activeTab === "tasks") renderTasks();
    else if (activeTab === "backups") renderBackups();
    else if (activeTab === "checks") renderChecks();
    else if (activeTab === "dispatches") renderDispatches();
    else renderEvents();
  }

  function renderPending() {
    const rows = state.tasks.filter((t) => t.status === "pending");
    const tbody = $("#tbody-pending");
    $("#empty-pending").classList.toggle("hidden", rows.length > 0);
    tbody.innerHTML = rows.map((t) => `
      <tr>
        <td><span class="mono cell-strong">${escapeHtml(t.id)}</span></td>
        <td>${escapeHtml(t.sample_label)}</td>
        <td>${escapeHtml(t.target_label)}</td>
        <td class="reason-cell">
          ${pill("pending", t.status_label)}
          <div class="muted" style="margin-top:4px">${escapeHtml(t.dispatch_note || "等待派单器分配（0.4s 轮询）")}</div>
        </td>
        <td>
          <div class="reassign-group">
            <button class="btn btn-mini btn-outline" data-reassign="${t.id}" data-target="A">改派 A</button>
            <button class="btn btn-mini btn-outline" data-reassign="${t.id}" data-target="B">改派 B</button>
            <button class="btn btn-mini btn-outline" data-reassign="${t.id}" data-target="auto">自动</button>
          </div>
        </td>
      </tr>`).join("");
  }

  function backupPillClass(b) {
    return {
      verified: "succeeded", queued: "running", running: "running", waiting: "pending",
    }[b.state] || "pending";
  }

  function backupLine(t) {
    if (!t.backup_id) return "";
    const b = state.backups.find((x) => x.id === t.backup_id);
    if (!b) return `<div class="muted" style="margin-top:3px">双备留包 <span class="mono">${escapeHtml(t.backup_id)}</span></div>`;
    const label = b.state === "verified"
      ? `留包 ${b.id} 已双备 ✓`
      : b.state === "waiting"
        ? `留包 ${b.id} 待补备`
        : `留包 ${b.id} ${b.state_label}`;
    return `<div style="margin-top:4px"><button type="button" class="bk-link" data-goto-backup="${escapeHtml(b.id)}" title="查看双备留包明细">${pill(backupPillClass(b), label)}</button></div>`;
  }

  function renderTasks() {
    const tbody = $("#tbody-tasks");
    tbody.innerHTML = state.tasks.slice(0, 80).map((t) => {
      const detail = t.status === "failed"
        ? escapeHtml(t.failure_reason || "失败")
        : t.status === "succeeded"
          ? `<span class="muted">产物：</span><span class="mono">${escapeHtml((t.artifact || "").split("/").pop())}</span>`
          : `<span class="muted">${escapeHtml(t.dispatch_note || "")}</span>`;
      const span = t.finished_at ? `${fmtTime(t.created_at)} → ${fmtTime(t.finished_at)}` : fmtTime(t.created_at);
      return `
      <tr>
        <td><span class="mono cell-strong">${escapeHtml(t.id)}</span>${t.dual_keep ? '<div class="dual-tag" title="提交时勾选了双工位留包">双备</div>' : ""}</td>
        <td>${escapeHtml(t.sample_label)}</td>
        <td>${t.station_name ? escapeHtml(t.station_name) : '<span class="muted">未分配</span>'}</td>
        <td>${pill(t.status, t.status_label)}
            ${t.status === "failed" && t.trigger_check_id ? `<div class="muted" style="margin-top:3px">联动自检 <span class="mono">${escapeHtml(t.trigger_check_id)}</span></div>` : ""}
            ${backupLine(t)}</td>
        <td class="reason-cell">${detail}${t.exit_code !== null && t.exit_code !== undefined ? ` <span class="mono muted">exit=${t.exit_code}</span>` : ""}</td>
        <td class="mono muted" style="white-space:nowrap">${span}</td>
        <td><button class="btn btn-mini btn-outline" data-log="task:${t.id}">日志</button></td>
      </tr>`;
    }).join("");
  }

  function renderBackups() {
    const tbody = $("#tbody-backups");
    const rows = state.backups || [];
    $("#empty-backups").classList.toggle("hidden", rows.length > 0);
    tbody.innerHTML = rows.slice(0, 100).map((b) => {
      const statePill = pill(backupPillClass(b), b.state_label);
      let verifyCell;
      if (b.state === "verified") {
        verifyCell = `<div class="bk-ok">✓ 两份文件字节一致</div>
          <div class="mono bk-hash">sha256:${escapeHtml((b.replica_sha256 || "").slice(0, 20))}…</div>
          <div class="muted mono">${b.size_bytes ?? "?"} bytes</div>`;
      } else if (b.state === "running" || b.state === "queued") {
        verifyCell = `<span class="muted">副本复制${b.state === "running" ? "执行中" : "排队中"}（第 ${b.attempts} 次）…</span>`;
      } else {
        verifyCell = `<span class="muted">尚未完成字节核对（已尝试 ${b.attempts} 次）</span>`;
      }
      const reason = b.state === "verified"
        ? '<span class="muted">—</span>'
        : escapeHtml(b.pending_reason || b.blocker || "等待目标工位可接单");
      const supplementBtn = b.state === "waiting"
        ? `<button class="btn btn-mini ${b.can_supplement ? "btn-success" : "btn-outline"}"
             data-supplement="${escapeHtml(b.id)}" ${b.can_supplement ? "" : "disabled"}
             title="${escapeHtml(b.can_supplement ? "从原包重新复制到目标工位（不重跑构建）" : (b.blocker || "当前不满足补备条件"))}">从原包补备</button>`
        : '<span class="muted">—</span>';
      return `
      <tr>
        <td><span class="mono cell-strong">${escapeHtml(b.id)}</span>
            <div class="muted" style="font-size:11px">第 ${b.attempts} 次复制</div></td>
        <td><button type="button" class="bk-link mono" data-goto-task="${escapeHtml(b.task_id)}">${escapeHtml(b.task_id)}</button></td>
        <td style="white-space:nowrap">${escapeHtml(b.origin_name)} <span class="bk-arrow">→</span> <b>${escapeHtml(b.target_name)}</b>
            <div class="muted" style="font-size:11px">目标当前：${escapeHtml(b.target_status_label)}</div></td>
        <td>${statePill}</td>
        <td class="bk-path-cell">
          <div class="bk-path" title="${escapeHtml(b.replica_path)}">
            <span class="muted">副本：</span><span class="mono">${escapeHtml(b.replica_path)}</span>
          </div>
          <div class="bk-path" title="${escapeHtml(b.source_path)}">
            <span class="muted">原包：</span><span class="mono">${escapeHtml(b.source_path)}</span>
          </div>
          <div style="margin-top:4px">${verifyCell}</div>
        </td>
        <td class="reason-cell bk-reason">${reason}
          ${b.linked_check_id ? `<div class="muted" style="margin-top:3px">联动自检 <span class="mono">${escapeHtml(b.linked_check_id)}</span></div>` : ""}
        </td>
        <td>
          <div class="reassign-group" style="flex-direction:column;align-items:flex-start;gap:5px">
            ${supplementBtn}
            <button class="btn btn-mini btn-outline" data-log="backup:${escapeHtml(b.id)}">复制日志</button>
          </div>
        </td>
      </tr>`;
    }).join("");
  }

  function renderChecks() {
    const tbody = $("#tbody-checks");
    tbody.innerHTML = state.checks.slice(0, 80).map((c) => {
      const resultPill = c.state === "finished"
        ? (c.stale ? pill("stale", "迟回忽略") : pill(c.result === "pass" ? "pass" : "fail", c.result_label))
        : pill(c.state === "running" ? "running" : "queued", c.state_label);
      const span = c.finished_at ? `${fmtTime(c.created_at)} → ${fmtTime(c.finished_at)}` : fmtTime(c.created_at);
      return `
      <tr>
        <td><span class="mono cell-strong">${escapeHtml(c.id)}</span></td>
        <td>${escapeHtml(c.station_name)}<div class="mono muted">epoch #${c.epoch}</div></td>
        <td class="reason-cell">${escapeHtml(c.reason_label)}</td>
        <td>${escapeHtml(c.mode_label)}<div class="muted mono" style="font-size:11px">≈${c.duration_planned}s</div></td>
        <td>${resultPill}</td>
        <td>${c.stale ? '<span class="pill pill-stale">是</span>' : '<span class="muted">否</span>'}</td>
        <td class="mono muted">${c.pid ?? "—"}</td>
        <td class="mono muted" style="white-space:nowrap">${span}</td>
        <td><button class="btn btn-mini btn-outline" data-log="check:${c.id}">日志</button></td>
      </tr>`;
    }).join("");
  }

  function renderDispatches() {
    const tbody = $("#tbody-dispatches");
    tbody.innerHTML = state.dispatches.slice(0, 100).map((d) => `
      <tr>
        <td><span class="mono cell-strong">${escapeHtml(d.id)}</span></td>
        <td><span class="mono">${escapeHtml(d.task_id)}</span></td>
        <td><b>${escapeHtml(d.station_name)}</b></td>
        <td>${pill(`dispatch-${d.kind}`, {
          auto: "自动派单", explicit: "指定派单", reassign: "值班改派", requeue: "退回重派",
        }[d.kind] || d.kind)}</td>
        <td class="reason-cell">${escapeHtml(d.reason)}</td>
        <td class="mono muted" style="white-space:nowrap">${fmtTime(d.at)}</td>
      </tr>`).join("");
  }

  const LEVEL_LABEL = { info: "信息", success: "成功", warn: "警告", error: "错误" };
  function renderEvents() {
    const ul = $("#event-list");
    ul.innerHTML = state.events.map((e) => `
      <li class="ev-${e.level}">
        <span class="ev-time">${fmtTime(e.at)}</span>
        <span class="ev-st">${LEVEL_LABEL[e.level] || e.level}</span>
        <span class="ev-station">${e.station_id ? escapeHtml(stationById(e.station_id)?.name || e.station_id) : "全局"}</span>
        <span class="ev-msg">${escapeHtml(e.message)}</span>
      </li>`).join("");
  }

  // ---------------- 日志弹窗 ----------------

  function openLog(kind, id) {
    const modal = $("#log-modal");
    const titleKind = kind === "task" ? "构建任务" : kind === "backup" ? "留包副本复制" : "自检";
    $("#log-title").textContent = `${titleKind} ${id} · 子进程完整输出`;
    $("#log-content").textContent = "加载中…";
    modal.classList.remove("hidden");
    const url = kind === "task" ? `/api/logs/tasks/${encodeURIComponent(id)}`
                               : kind === "backup" ? `/api/logs/backups/${encodeURIComponent(id)}`
                               : `/api/logs/checks/${encodeURIComponent(id)}`;
    api(url).then((d) => { $("#log-content").textContent = d.log || "（日志为空）"; })
      .catch((e) => { $("#log-content").textContent = `日志读取失败：${e.message}`; });
  }
  function closeLog() { $("#log-modal").classList.add("hidden"); }

  // ---------------- 动作 ----------------

  async function submitTask(sample, target, extra = {}) {
    try {
      const body = { sample, target, ...extra };
      const r = await api("/api/tasks", { method: "POST", body });
      const keepNote = r.task.dual_keep ? "，已开启双工位留包" : "";
      toast(`任务 ${r.task.id} 已提交（${r.task.sample_label} → ${r.task.target_label}${keepNote}）`, "ok");
      await refresh();
      switchTab("pending");
      return r.task;
    } catch (e) {
      toast(e.message, "err");
      throw e;
    }
  }

  async function stationAction(act, sid, extra) {
    const pathMap = {
      check: `/api/stations/${sid}/check`,
      reset: `/api/stations/${sid}/reset`,
      fault: `/api/stations/${sid}/fault`,
      mode: `/api/stations/${sid}/mode`,
    };
    const body = extra || {};
    return api(pathMap[act], { method: "POST", body });
  }

  // ---------------- 一键演练编排（与人工点击同一套接口） ----------------

  function demoLog(msg, cls = "line-info") {
    const box = $("#scenario-log");
    box.classList.add("active");
    const line = document.createElement("div");
    line.className = cls;
    line.textContent = `[${fmtTime(Date.now() / 1000)}] ${msg}`;
    box.appendChild(line);
    box.scrollTop = box.scrollHeight;
  }

  function setDemoRunning(on) {
    demoRunning = on;
    $$("[data-demo]").forEach((b) => { b.disabled = on; });
  }

  async function ensureStationReady(sid) {
    let s = stationById(sid);
    if (!s) throw new Error(`未知工位 ${sid}`);
    if (s.status === "ready") return;
    if (s.disk_fault) {
      await stationAction("fault", sid, { enabled: false });
      demoLog(`已关闭 ${sid} 写盘故障开关（模拟修复）`);
    }
    if (s.status === "isolated") {
      await stationAction("reset", sid);
      demoLog(`已重置 ${sid}（代次 +1，发起新自检）`);
    }
    await waitFor((st) => stationById(sid).status === "ready", 20000, `${sid} 恢复接单`);
    demoLog(`${sid} 已恢复「接单中」`, "line-ok");
  }

  async function scenario1() {
    demoLog("===== 场景一：坏样例触发自检，自检通过 → 保留失败、工位继续接单 =====");
    await ensureStationReady("A");
    demoLog("① 向 A 提交「会失败的打包样例」");
    const t = await submitTask("fail", "A");
    const failed = await waitFor((st) => {
      const x = st.tasks.find((q) => q.id === t.id);
      return x && (x.status === "failed" || x.status === "succeeded") ? x : null;
    }, 15000, "坏样例构建结束");
    if (failed.status !== "failed") throw new Error("坏样例应当构建失败");
    demoLog(`② 构建 ${t.id} 失败并被保留：${failed.failure_reason}`, "line-err");
    const c = await waitFor((st) => st.checks.find((q) => q.triggered_task === t.id && q.state === "finished"),
      15000, "联动自检完成");
    if (c.result !== "pass") throw new Error(`自检应通过，实际 ${c.result}`);
    demoLog(`③ 同工位自检 ${c.id} 通过（${c.mode_label}）：工位 A 正常，构建失败结果保留`, "line-ok");
    const t2 = await submitTask("ok", "A");
    await waitFor((st) => st.tasks.find((q) => q.id === t2.id)?.status === "succeeded",
      15000, "正常样例成功");
    demoLog(`④ 随后提交的正常样例 ${t2.id} 打包成功 —— 同一工位核实无故障，继续接单`, "line-ok");
    toast("场景一演练完成：坏样例失败已保留，A 自检通过并继续接单", "ok");
  }

  async function scenario2() {
    demoLog("===== 场景二：A 写盘故障 → 自检失败隔离 → B 照常接单 → 修复重置恢复 =====");
    await ensureStationReady("A");
    await stationAction("fault", "A", { enabled: true });
    demoLog("① 开启 A 的写盘故障注入，并用「正常样例」提交到 A 核实");
    const t = await submitTask("ok", "A");
    await waitFor((st) => st.tasks.find((q) => q.id === t.id)?.status === "failed",
      15000, "A 写盘失败");
    demoLog(`② 正常样例 ${t.id} 在 A 写盘失败（exit=2）`, "line-err");
    const c = await waitFor((st) => st.checks.find((q) => q.triggered_task === t.id && q.state === "finished"),
      15000, "A 联动自检完成");
    if (c.result !== "fail") throw new Error("写盘故障下自检应失败");
    await waitFor((st) => stationById("A").status === "isolated", 8000, "A 隔离");
    demoLog(`③ 自检 ${c.id} 写探针失败 → A 已隔离；排队任务自动退回待派`, "line-err");

    const tb = await submitTask("ok", "B");
    await waitFor((st) => st.tasks.find((q) => q.id === tb.id)?.status === "succeeded",
      15000, "B 任务成功");
    demoLog(`④ 另一工位 B 的正常样例 ${tb.id} 成功，派单/执行不受影响`, "line-ok");

    const tp = await submitTask("ok", "A");
    await sleep(1500);
    await refresh({ silent: true });
    const pending = state.tasks.find((q) => q.id === tp.id);
    if (!pending || pending.status !== "pending") {
      throw new Error("A 隔离期间指定 A 的任务应保持待派");
    }
    demoLog(`⑤ 隔离期间指定 A 的任务 ${tp.id} 保持「待派」：${pending.dispatch_note}`, "line-info");

    await stationAction("fault", "A", { enabled: false });
    demoLog("⑥ 关闭 A 写盘故障开关（模拟修复），点击重置");
    const rc = await stationAction("reset", "A");
    demoLog(`⑦ A 代次提升到 #${rc.station.epoch}，重置新自检 ${rc.check.id} 已发起`);
    await waitFor((st) => stationById("A").status === "ready", 20000, "A 重置自检通过");
    demoLog("⑧ 新自检通过，A 恢复派单；此前待派的 A 任务自动派出并执行", "line-ok");
    await waitFor((st) => st.tasks.find((q) => q.id === tp.id)?.status === "succeeded",
      15000, "待派任务恢复执行");
    demoLog(`⑨ 待派任务 ${tp.id} 在恢复后的 A 上打包成功`, "line-ok");
    toast("场景二演练完成：A 隔离后 B 照常接单，A 重置+新自检通过后恢复", "ok");
  }

  async function scenario3() {
    demoLog("===== 场景三：重置前发起的慢自检迟回，结论按代次作废 =====");
    await ensureStationReady("A");
    await stationAction("mode", "A", { mode: "slow" });
    await stationAction("fault", "A", { enabled: true });
    demoLog(`① A 切换慢自检（≈${state.stations.find((s) => s.id === "A").slow_seconds}s）并开启写盘故障`);
    const t = await submitTask("ok", "A");
    await waitFor((st) => st.tasks.find((q) => q.id === t.id)?.status === "failed",
      10000, "触发构建失败");
    const oldC = await waitFor((st) => st.checks.find((q) => q.triggered_task === t.id && q.state === "running"),
      8000, "旧慢自检启动");
    const epoch1 = oldC.epoch;
    demoLog(`② 旧自检 ${oldC.id} 已在途（发起代次 #${epoch1}，子进程 pid=${oldC.pid}，慢自检休眠中）`);
    await sleep(1000);
    const rc = await stationAction("reset", "A");
    const epoch2 = rc.station.epoch;
    demoLog(`③ 自检迟回窗口内重置 A：代次 #${epoch1} → #${epoch2}，状态=重置待检`, "line-err");
    await stationAction("fault", "A", { enabled: false });
    await stationAction("mode", "A", { mode: "fast" });
    demoLog("④ 关闭写盘故障并切快自检；重置新自检排队等待唯一名额（旧自检仍占用）");

    const staleC = await waitFor((st) =>
      st.checks.find((q) => q.id === oldC.id && q.stale === true), 30000, "旧自检迟回被标记 stale");
    demoLog(`⑤ 旧自检 ${staleC.id} 终于迟回，实际结论=${staleC.result === "pass" ? "通过" : "失败"}，`
      + `但代次 #${staleC.epoch} ≠ 当前 #${epoch2} → 标记「迟回忽略」，不改变派单资格`, "line-err");
    const newC = await waitFor((st) => st.checks.find((q) =>
      q.station_id === "A" && q.reason === "reset" && q.epoch === epoch2 && q.state === "finished"),
      20000, "重置新自检完成");
    if (newC.result !== "pass") throw new Error("故障已清除，新自检应通过");
    await waitFor((st) => stationById("A").status === "ready", 5000, "A 恢复 ready");
    demoLog(`⑥ 新自检 ${newC.id}（代次 #${epoch2}）通过 → A 恢复派单；旧失败结论未造成隔离`, "line-ok");
    toast("场景三演练完成：迟回旧自检已按代次忽略，派单资格只由新自检决定", "ok");
  }

  const DEMO_RUNNERS = { scenario1, scenario2, scenario3, scenario4 };

  async function waitTaskState(tid, states, timeoutMs, label) {
    return waitFor((st) => {
      const x = st.tasks.find((q) => q.id === tid);
      return x && states.includes(x.status) ? x : null;
    }, timeoutMs, label);
  }

  async function waitBackupForTask(tid, predicate, timeoutMs = 25000, label = "留包状态") {
    return waitFor((st) => {
      const b = (st.backups || []).find((q) => q.task_id === tid);
      if (!b) return null;
      return predicate(b) ? b : null;
    }, timeoutMs, label);
  }

  async function scenario4() {
    demoLog("===== 场景四：双工位留包 —— 出包后跨工位复制、字节核对、故障留待补备与值班员补备 =====");
    await ensureStationReady("A");
    await ensureStationReady("B");
    await stationAction("fault", "A", { enabled: false });
    await stationAction("fault", "B", { enabled: false });
    await stationAction("mode", "A", { mode: "fast" });
    await stationAction("mode", "B", { mode: "fast" });
    demoLog("① A/B 均就绪、故障开关关闭、快自检；提交勾选「双工位留包」的正常任务到 A（首包在 A，副本目标 B）");
    const t1 = await submitTask("ok", "A", { dual_keep: true });
    const t1done = await waitTaskState(t1.id, ["succeeded"], 15000, "A 首包构建成功");
    demoLog(`② 构建仍按原规则派到 A 并出包成功：${t1done.artifact}`);
    const b1 = await waitBackupForTask(t1.id, (b) => b.state === "verified", 20000, "A→B 双备完成");
    if (b1.sha_match !== true) throw new Error("引擎核对后哈希应一致");
    demoLog(`③ 留包 ${b1.id} 双备完成：${b1.origin_name} 首包与 ${b1.target_name} 副本经引擎独立核对字节一致`
      + `（${b1.size_bytes}B，sha256:${(b1.replica_sha256 || "").slice(0, 16)}，第 ${b1.attempts} 次复制）`, "line-ok");
    demoLog(`   副本路径：${b1.replica_path}`);

    demoLog("④ 两工位同时出包也能互备：并行提交 →A 与 →B 两个勾选留包的任务");
    const [ta, tb] = await Promise.all([
      submitTask("ok", "A", { dual_keep: true }),
      submitTask("ok", "B", { dual_keep: true }),
    ]);
    await Promise.all([
      waitTaskState(ta.id, ["succeeded"], 15000, "A 首包"),
      waitTaskState(tb.id, ["succeeded"], 15000, "B 首包"),
    ]);
    const [ba, bb] = await Promise.all([
      waitBackupForTask(ta.id, (b) => b.state === "verified", 20000, "A→B 互备"),
      waitBackupForTask(tb.id, (b) => b.state === "verified", 20000, "B→A 互备"),
    ]);
    if (ba.sha_match !== true || bb.sha_match !== true) throw new Error("双向互备哈希应一致");
    demoLog(`⑤ 双向互备完成：${ba.id}（${ba.origin_name}→${ba.target_name}）与 ${bb.id}（${bb.origin_name}→${bb.target_name}）`
      + "均字节一致；跨工位副本各自进入目标工位队列，与该工位打包/自检共用名额串行", "line-ok");

    demoLog("⑥ 开启 B 的写盘故障开关，再向 A 提交留包任务（其副本目标为 B）");
    await stationAction("fault", "B", { enabled: true });
    const t3 = await submitTask("ok", "A", { dual_keep: true });
    const t3done = await waitTaskState(t3.id, ["succeeded"], 15000, "故障期间 A 首包成功");
    demoLog(`⑦ 首包任务 ${t3.id} 在原工位 A 构建成功、成功结果保留：${t3done.artifact}`, "line-ok");
    const b3 = await waitBackupForTask(t3.id, (b) => b.state === "waiting" && b.linked_check_id,
      20000, "副本失败转待补");
    const lc = await waitFor((st) => st.checks.find((c) => c.id === b3.linked_check_id && c.state === "finished"),
      20000, "B 副本失败联动自检完成");
    if (lc.result !== "fail") throw new Error("B 写盘故障下联动自检应失败");
    await waitFor((st) => stationById("B").status === "isolated", 8000, "B 隔离");
    await refresh({ silent: true });
    const b3now = state.backups.find((b) => b.id === b3.id);
    demoLog(`⑧ B 的副本写盘真实失败（exit=2，受 B 故障开关控制）→ 联动自检 ${lc.id} 失败 → B 已隔离；`
      + `留包 ${b3.id} 转为「待补备」`, "line-err");
    demoLog(`   待补原因：${b3now.pending_reason || b3now.blocker || "（无）"}`);

    const t4 = await submitTask("ok", "A");
    await waitTaskState(t4.id, ["succeeded"], 15000, "B 不可用期间 A 接单");
    demoLog(`⑨ 目标 B 不可用期间，原工位 A 照常接单：普通任务 ${t4.id} 在 A 打包成功`, "line-ok");

    try {
      await api(`/api/backups/${b3.id}/replica`, { method: "POST", body: {} });
      throw new Error("B 未恢复时补备应当被服务端拒绝");
    } catch (e) {
      demoLog(`⑩ 恢复前尝试「从原包补备」被引擎 409 拒绝：${e.message}`, "line-info");
    }

    demoLog("⑪ 修复 B：关闭写盘故障开关 → 重置 B，等待故障后的有效新自检通过、B 恢复接单");
    await stationAction("fault", "B", { enabled: false });
    const rc = await stationAction("reset", "B");
    await waitFor((st) => stationById("B").status === "ready", 20000, "B 重置自检通过恢复");
    await waitBackupForTask(t3.id, (b) => b.can_supplement === true, 8000, "补备门槛就绪");
    demoLog(`⑫ B 已恢复（重置新自检 ${rc.check.id} 通过，代次 #${rc.station.epoch}），`
      + `留包 ${b3.id} 的「从原包补备」按钮已可点击`, "line-ok");

    const r = await api(`/api/backups/${b3.id}/replica`, { method: "POST", body: {} });
    demoLog(`⑬ 值班员对 ${b3.id} 发起补备：直接复用 A 的原包，第 ${r.backup.attempts} 次复制，无需重跑构建`);
    const b3f = await waitBackupForTask(t3.id, (b) => b.state === "verified", 20000, "补备双备完成");
    if (b3f.sha_match !== true) throw new Error("补备后两份文件哈希应一致");
    demoLog(`⑭ 补备完成，引擎核对两份实际文件字节一致：${b3f.size_bytes}B，`
      + `sha256:${(b3f.replica_sha256 || "").slice(0, 16)}（第 ${b3f.attempts} 次复制）`, "line-ok");
    demoLog(`   副本路径：${b3f.replica_path}`);
    switchTab("backups");
    toast("场景四演练完成：互备字节一致；故障留包已在目标恢复并通过有效自检后从原包补备", "ok");
  }

  // ---------------- 事件绑定 ----------------

  $("#task-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const sample = $("#f-sample").value;
    const target = $("#f-target").value;
    const dualKeep = $("#f-dual-keep").checked;
    const btn = e.target.querySelector('button[type="submit"]');
    btn.disabled = true;
    try { await submitTask(sample, target, { dual_keep: dualKeep }); }
    finally { btn.disabled = false; }
  });

  $$(".tab").forEach((tab) => tab.addEventListener("click", () => {
    switchTab(tab.dataset.tab);
    renderActivePane(); // 立即用已快照数据渲染，不必等下一次轮询
  }));

  $("#stations").addEventListener("click", async (e) => {
    const logHit = e.target.closest("[data-log]");
    if (logHit) {
      const [kind, id] = logHit.dataset.log.split(":");
      openLog(kind, id);
      return;
    }
    const btn = e.target.closest("button[data-act]");
    if (!btn) return;
    const { act, sid, sample } = btn.dataset;
    try {
      if (act === "task") {
        await submitTask(sample, sid);
      } else if (act === "check") {
        const r = await stationAction("check", sid);
        toast(`已发起 ${stationById(sid).name} 自检 ${r.check.id}`, "ok");
        await refresh();
      } else if (act === "reset") {
        if (!window.confirm(`确认重置 ${stationById(sid).name}？\n代次将 +1、旧自检结论作废、排队构建退回待派，并自动发起新自检。`)) return;
        const r = await stationAction("reset", sid);
        toast(`${stationById(sid).name} 已重置（代次 #${r.station.epoch}），新自检 ${r.check.id} 已发起`, "ok");
        await refresh();
        switchTab("checks");
      }
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("#stations").addEventListener("change", async (e) => {
    const el = e.target.closest("select[data-act='mode'], input[data-act='fault']");
    if (!el) return;
    const sid = el.dataset.sid;
    try {
      if (el.dataset.act === "fault") {
        await stationAction("fault", sid, { enabled: el.checked });
        toast(`${stationById(sid).name} 写盘故障注入已${el.checked ? "开启" : "关闭"}`, el.checked ? "" : "ok");
      } else {
        await stationAction("mode", sid, { mode: el.value });
        toast(`${stationById(sid).name} 自检档位切换为 ${el.options[el.selectedIndex].text}`, "ok");
      }
      await refresh();
    } catch (err) {
      toast(err.message, "err");
      await refresh();
    }
  });

  document.addEventListener("click", async (e) => {
    const supBtn = e.target.closest("button[data-supplement]");
    if (supBtn) {
      const id = supBtn.dataset.supplement;
      supBtn.disabled = true;
      try {
        const r = await api(`/api/backups/${encodeURIComponent(id)}/replica`,
          { method: "POST", body: {} });
        toast(`留包 ${id} 补备已开始（第 ${r.backup.attempts} 次复制，复用原包不重跑构建）`, "ok");
        await refresh();
        switchTab("backups");
      } catch (err) {
        toast(err.message, "err");
        supBtn.disabled = false;
        await refresh();
      }
      return;
    }
    const gotoBk = e.target.closest("[data-goto-backup]");
    if (gotoBk) {
      switchTab("backups");
      renderBackups();
      return;
    }
    const gotoTask = e.target.closest("[data-goto-task]");
    if (gotoTask) {
      switchTab("tasks");
      renderTasks();
      return;
    }
    const reBtn = e.target.closest("button[data-reassign]");
    if (reBtn) {
      try {
        await api(`/api/tasks/${encodeURIComponent(reBtn.dataset.reassign)}/reassign`,
          { method: "POST", body: { target: reBtn.dataset.target } });
        toast(`任务 ${reBtn.dataset.reassign} 已改派为 ${reBtn.dataset.target}`, "ok");
        await refresh();
      } catch (err) { toast(err.message, "err"); }
      return;
    }
    const logBtn = e.target.closest("button[data-log]");
    if (logBtn) {
      const [kind, id] = logBtn.dataset.log.split(":");
      openLog(kind, id);
    }
  });

  $$("[data-demo]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (demoRunning) return;
      const runner = DEMO_RUNNERS[btn.dataset.demo];
      if (!runner) return;
      setDemoRunning(true);
      btn.disabled = true;
      try {
        await runner();
      } catch (e) {
        demoLog(`✗ 演练失败：${e.message}`, "line-err");
        toast(`演练失败：${e.message}`, "err");
      } finally {
        setDemoRunning(false);
        await refresh();
      }
    });
  });

  $("#log-close").addEventListener("click", closeLog);
  $("#log-modal").addEventListener("click", (e) => { if (e.target.id === "log-modal") closeLog(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeLog(); });

  setInterval(() => { $("#clock").textContent = fmtTime(Date.now() / 1000); }, 1000);
  setInterval(updateElapsed, 500);

  refresh();
  setInterval(refresh, 1000);
})();
