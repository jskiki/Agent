/** Web 工作台主控制器：状态管理、SSE 订阅、抽屉/弹窗与 4 视图路由 */
import { api, subscribeRun } from "./api.js";
import { escapeHtml } from "./markdown.js";
import { renderChatView } from "./views/chat.js";
import { renderReportsView } from "./views/reports.js";
import { renderMemoryView } from "./views/memory.js";
import { renderKnowledgeView } from "./views/knowledge.js";

const state = {
  scope: { user_id: "default-user", session_id: null, db_path: "data/agent_workspace.db" },
  options: {
    vectors: false, graph: false, auto_recall: true, auto_write: false,
    rag: true, rag_mode: "lexical", web_search: false, shell: false, stream: true, multi_agent: true,
  },
  view: "chat",
  sessions: [],
  turns: [],
  documents: [],
  memorySnapshot: null,
  memoryTab: "long_term",
  memoryCategory: "all",
  memoryCurrentOnly: false,
  memoryQuery: "",
  memorySearchResults: null,
  memoryShowDoneCandidates: false,
  docSearchQuery: "",
  docSearchMode: "lexical",
  docSearchReport: null,
  selectedReportId: null,
  reportSubTab: "reader",
  reportContents: {},
  loadingReportIds: {},
  liveChat: null,
  liveReport: null,
  unsubChat: null,
  unsubReport: null,
};

function toast(msg, kind = "info") {
  const stack = document.getElementById("toast-stack");
  if (!stack) return;
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = msg;
  stack.appendChild(el);
  setTimeout(() => el.remove(), 3600);
}

function openInspector(title, subtitle, bodyHtml) {
  document.getElementById("inspector-title").textContent = title;
  document.getElementById("inspector-sub").textContent = subtitle || "";
  document.getElementById("inspector-body").innerHTML = bodyHtml;
  document.getElementById("inspector").classList.remove("hidden");
}

function closeInspector() {
  document.getElementById("inspector").classList.add("hidden");
}

function openModal(title, bodyHtml, onMount) {
  document.getElementById("modal-title").textContent = title;
  const body = document.getElementById("modal-body");
  body.innerHTML = bodyHtml;
  document.getElementById("modal-backdrop").classList.remove("hidden");
  onMount?.(body);
}

function closeModal() {
  document.getElementById("modal-backdrop").classList.add("hidden");
}

function renderSidebar() {
  document.getElementById("sidebar-user-id").textContent = state.scope.user_id;
  document.querySelectorAll(".nav-item").forEach((el) => {
    el.classList.toggle("active", el.dataset.view === state.view);
  });

  const reportCount = (state.turns || []).filter((t) => t.task).length;
  const bRep = document.getElementById("badge-reports");
  bRep.textContent = reportCount;
  bRep.classList.toggle("hidden", !reportCount);

  const pendingCand = (state.memorySnapshot?.candidates || []).filter((c) =>
    ["pending", "needs_review", "failed", "not_configured"].includes(c.state)
  ).length;
  const bCand = document.getElementById("badge-candidates");
  bCand.textContent = pendingCand;
  bCand.classList.toggle("hidden", !pendingCand);

  const docCount = (state.documents || []).length;
  const bDoc = document.getElementById("badge-docs");
  bDoc.textContent = docCount;
  bDoc.classList.toggle("hidden", !docCount);

  const list = document.getElementById("session-list");
  list.innerHTML = (state.sessions || [])
    .map(
      (s) => `
      <button class="session-item ${s.session_id === state.scope.session_id ? "active" : ""}" data-sid="${escapeHtml(s.session_id)}">
        <span class="session-title">${escapeHtml(s.title || "新的对话")}</span>
        <span class="session-turns">${s.turn_count || 0}</span>
      </button>`
    )
    .join("");
  list.querySelectorAll("[data-sid]").forEach((btn) => {
    btn.addEventListener("click", () => actions.activateSession(btn.dataset.sid));
  });
}

function render() {
  renderSidebar();
  const stage = document.getElementById("main-stage");
  const ctx = { state, actions };
  if (state.view === "chat") renderChatView(stage, ctx);
  else if (state.view === "reports") renderReportsView(stage, ctx);
  else if (state.view === "memory") renderMemoryView(stage, ctx);
  else renderKnowledgeView(stage, ctx);
}

function attachChatStream(turnId, promptText) {
  state.unsubChat?.();
  state.liveChat = { turnId, prompt: promptText, text: "", statusLabel: "正在准备回答…", events: [], researchTasks: {} };
  render();
  state.unsubChat = subscribeRun(turnId, {
    onEvent: ({ event, row }) => {
      if (!state.liveChat) return;
      state.liveChat.events.push(row);
      state.liveChat.statusLabel = row["阶段"] + (row["说明"] ? `：${row["说明"]}` : "");
      if (event.kind === "research_task_started" || event.kind === "research_task_completed" || event.kind === "research_budget_updated") {
        const d = event.details || {};
        state.liveChat.researchTasks[d.task_id] = {
          ...(state.liveChat.researchTasks[d.task_id] || {}), ...d,
          status: d.status || "running",
          ...(event.kind === "research_budget_updated" ? { budget_status: d } : {}),
        };
      }
      if (
        ["model_started", "model_failed", "reading_continuation"].includes(event.kind) ||
        (event.kind === "model_completed" && event.details?.requested_tools)
      ) {
        state.liveChat.text = "";
      }
      render();
    },
    onText: (delta) => {
      if (!state.liveChat) return;
      state.liveChat.text += delta;
      const el = document.getElementById("live-chat-answer");
      if (el) {
        el.textContent = state.liveChat.text + " ▌";
        const sc = document.getElementById("chat-scroll");
        if (sc) sc.scrollTop = sc.scrollHeight;
      } else {
        render();
      }
    },
    onDone: async ({ error }) => {
      state.liveChat = null;
      state.unsubChat = null;
      if (error) toast(`执行失败：${error.message || error.error_type}`, "error");
      await actions.refreshAll();
    },
    onError: async () => {
      state.liveChat = null;
      state.unsubChat = null;
      await actions.refreshAll();
    },
  });
}

function attachReportStream(turnId, meta = {}) {
  state.unsubReport?.();
  state.liveReport = {
    turnId, objective: meta.objective || "", mode: meta.mode || "map_reduce",
    statusLabel: "正在初始化报告流水线…", planSummary: null, shards: {}, text: "",
  };
  state.selectedReportId = turnId;
  render();
  state.unsubReport = subscribeRun(turnId, {
    onEvent: ({ event, row }) => {
      if (!state.liveReport) return;
      state.liveReport.statusLabel = row["阶段"] + (row["说明"] ? `：${row["说明"]}` : "");
      const d = event.details || {};
      if (event.kind === "plan_created") {
        state.liveReport.planSummary = d;
      } else if (event.kind === "shard_started") {
        state.liveReport.shards[d.shard_id] = { ...d, status: "running" };
      } else if (event.kind === "shard_completed") {
        state.liveReport.shards[d.shard_id] = { ...(state.liveReport.shards[d.shard_id] || {}), ...d, status: "completed" };
      } else if (event.kind === "shard_failed") {
        state.liveReport.shards[d.shard_id] = { ...(state.liveReport.shards[d.shard_id] || {}), ...d, status: "failed" };
      } else if (event.kind === "model_started") {
        state.liveReport.text = "";
      }
      render();
    },
    onText: (delta) => {
      if (!state.liveReport) return;
      state.liveReport.text += delta;
      const wrap = document.getElementById("live-report-preview-wrap");
      const el = document.getElementById("live-report-preview");
      if (wrap && el) {
        wrap.style.display = "";
        el.textContent = state.liveReport.text + " ▌";
      } else {
        render();
      }
    },
    onDone: async ({ error }) => {
      state.liveReport = null;
      state.unsubReport = null;
      state.reportContents = {};
      if (error) toast(`报告任务失败：${error.message || error.error_type}`, "error");
      else toast("报告任务执行结束，请核对验收结果", "ok");
      await actions.refreshAll();
    },
    onError: async () => {
      state.liveReport = null;
      state.unsubReport = null;
      await actions.refreshAll();
    },
  });
}

const actions = {
  render, toast, openModal, closeModal, openInspector, closeInspector,

  setOption(key, val) {
    state.options[key] = val;
    render();
  },

  async refreshSessions() {
    const res = await api.listSessions(state.scope);
    state.sessions = res.sessions || [];
  },

  async refreshDocuments() {
    try {
      const res = await api.listDocuments(state.scope);
      state.documents = res.documents || [];
      render();
    } catch (err) { toast(err.message, "error"); }
  },

  async refreshMemory() {
    try {
      state.memorySnapshot = await api.inspectMemory(state.scope, { current_session_only: state.memoryCurrentOnly });
      render();
    } catch (err) { toast(err.message, "error"); }
  },

  async refreshAll() {
    try {
      const [detail, docs, mem, sessList] = await Promise.all([
        api.getSession(state.scope),
        api.listDocuments(state.scope),
        api.inspectMemory(state.scope, { current_session_only: state.memoryCurrentOnly }),
        api.listSessions(state.scope),
      ]);
      state.scope = detail.scope;
      state.turns = detail.turns || [];
      state.documents = docs.documents || [];
      state.memorySnapshot = mem;
      state.sessions = sessList.sessions || [];
      // 刷新页面后自动续接活跃 SSE 运行
      for (const active of detail.active_runs || []) {
        if (active.kind === "chat" && !state.liveChat) attachChatStream(active.turn_id, "恢复进行中的对话…");
        if (active.kind !== "chat" && !state.liveReport) attachReportStream(active.turn_id, { objective: "恢复进行中的报告任务…" });
      }
      render();
    } catch (err) { toast(err.message, "error"); }
  },

  async activateSession(sessionId = null) {
    try {
      state.unsubChat?.(); state.liveChat = null;
      state.unsubReport?.(); state.liveReport = null;
      state.selectedReportId = null;
      state.reportContents = {};
      closeInspector();
      const res = await api.createSession(state.scope, sessionId);
      state.scope = res.scope;
      state.turns = res.turns || [];
      await actions.refreshAll();
    } catch (err) { toast(err.message, "error"); }
  },

  async sendChat(prompt) {
    try {
      const res = await api.startChat(state.scope, { prompt, options: state.options });
      if (res.replayed) {
        await actions.refreshAll();
        return;
      }
      attachChatStream(res.turn_id, prompt);
    } catch (err) { toast(err.message, "error"); }
  },

  async cancelLiveChat() {
    if (!state.liveChat) return;
    await api.cancelRun(state.liveChat.turnId);
    toast("已发送停止信号");
  },

  async createReportTask(payload) {
    try {
      state.view = "reports";
      const res = await api.startReportTask(state.scope, payload);
      if (res.replayed) {
        await actions.refreshAll();
        return;
      }
      attachReportStream(res.turn_id, { objective: payload.objective, mode: payload.execution_mode });
    } catch (err) { toast(err.message, "error"); }
  },

  async resumeReport(turnId) {
    try {
      const res = await api.resumeReportTask(state.scope, turnId, state.options.stream);
      attachReportStream(res.turn_id, { objective: "断点续跑报告任务", mode: "map_reduce" });
    } catch (err) { toast(err.message, "error"); }
  },

  async cancelLiveReport() {
    if (!state.liveReport) return;
    await api.cancelRun(state.liveReport.turnId);
    toast("已发送停止信号");
  },

  selectReport(turnId) {
    state.selectedReportId = turnId;
    render();
  },

  async loadReportContent(turnId, expectedId) {
    state.loadingReportIds[expectedId] = true;
    try {
      const data = await api.getReportContent(state.scope, turnId, expectedId);
      state.reportContents[expectedId] = data;
    } catch (err) {
      state.reportContents[expectedId] = { error: err.message };
      await actions.refreshAll();
    } finally {
      delete state.loadingReportIds[expectedId];
      render();
    }
  },

  async runSemanticAudit(turnId, expectedId) {
    try {
      toast("正在调用独立审稿模型核验原文一致性…");
      await api.runSemanticAudit(state.scope, turnId, expectedId);
      toast("第二层语义核验完成", "ok");
      await actions.refreshAll();
    } catch (err) { toast(err.message, "error"); }
  },

  async reviewReport(turnId, expectedId, action, comment) {
    try {
      await api.reviewReportTask(state.scope, turnId, { expected_id: expectedId, action, comment });
      toast(action === "approve" ? "报告验收已通过" : "已退回修改", "ok");
      await actions.refreshAll();
    } catch (err) { toast(err.message, "error"); }
  },

  async recheckReport(turnId, expectedId) {
    try {
      await api.recheckReportTask(state.scope, turnId, expectedId);
      state.reportContents = {};
      toast("重新验收已完成", "ok");
      await actions.refreshAll();
    } catch (err) { toast(err.message, "error"); }
  },

  openSourceInspector(sources, focusCitation) {
    const ordered = focusCitation
      ? [...sources.filter((s) => s.citation === focusCitation), ...sources.filter((s) => s.citation !== focusCitation)]
      : sources;
    if (!ordered.length) {
      openInspector("原文来源", "", `<div class="stage-sub">未找到可展示的原文来源。</div>`);
      return;
    }
    const html = ordered
      .map((s) => {
        const highlight = s.citation === focusCitation ? "border-color:var(--accent);box-shadow:0 0 0 2px rgba(37,99,235,0.12)" : "";
        if (s.retrieval_method === "web_search") {
          const safeUrl = typeof s.url === "string" && /^https?:\/\//i.test(s.url) ? s.url : "";
          const badge = s.provider ? `web · ${s.provider}` : "web_search";
          const meta = [s.source, s.published_date].filter(Boolean).join(" · ");
          return `
      <div class="card" style="padding:12px 14px;${highlight}">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:6px">
          <span class="cite-pill" style="cursor:default">${escapeHtml(s.citation)}</span>
          <span class="badge badge-info">${escapeHtml(badge)}</span>
        </div>
        <div style="font-weight:600;font-size:13px">${
          safeUrl
            ? `<a href="${escapeHtml(safeUrl)}" target="_blank" rel="noopener noreferrer" style="color:var(--accent);text-decoration:none">${escapeHtml(s.title || safeUrl)}</a>`
            : escapeHtml(s.title || "外部网页")
        }</div>
        ${meta ? `<div class="stage-sub" style="margin-bottom:8px">${escapeHtml(meta)}</div>` : ""}
        <div class="quote-box">${escapeHtml(s.content || "")}</div>
      </div>`;
        }
        return `
      <div class="card" style="padding:12px 14px;${highlight}">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:6px">
          <span class="cite-pill" style="cursor:default">${escapeHtml(s.citation)}</span>
          <span class="badge badge-muted">${escapeHtml(s.retrieval_method || "")}</span>
        </div>
        <div style="font-weight:600;font-size:13px">${escapeHtml(s.filename)} · 版本 ${s.revision}</div>
        <div class="stage-sub" style="margin-bottom:8px">行 ${s.start_line}–${s.end_line}${s.heading ? ` · ${escapeHtml(s.heading)}` : ""}</div>
        <div class="quote-box">${escapeHtml(s.content || "")}</div>
      </div>`;
      })
      .join("");
    const hasWeb = ordered.some((s) => s.retrieval_method === "web_search");
    const hasLocal = ordered.some((s) => s.retrieval_method !== "web_search");
    const sub = hasWeb && hasLocal
      ? "包含本地固定版本原文与外部联网摘要"
      : hasWeb
      ? "来自外部联网搜索摘要（不可信参考数据）"
      : "来自 SQLite 固定版本原文";
    openInspector(focusCitation ? `来源定位 ${focusCitation}` : `全部来源 (${ordered.length})`, sub, html);
  },

  openAuditInspector(item) {
    const ex = item.evidence_excerpts || [];
    const html = `
      <div class="card" style="padding:12px 14px">
        <div class="badge ${item.verdict === "contradicted" ? "badge-danger" : "badge-warn"}" style="margin-bottom:8px">${escapeHtml(item.verdict)} · ${escapeHtml(item.section)}</div>
        <div style="font-weight:600;margin-bottom:8px">${escapeHtml(item.claim_text)}</div>
        <div class="stage-sub">审稿理由：${escapeHtml(item.reason)}</div>
      </div>
      ${
        ex.length
          ? ex
              .map(
                (e) => `<div class="card" style="padding:12px 14px">
                  <div style="font-weight:600;font-size:13px;margin-bottom:4px">${escapeHtml(e.citation)} ${escapeHtml(e.filename)} · 行 ${e.start_line}–${e.end_line}</div>
                  <div class="quote-box">${escapeHtml(e.context_content)}</div>
                </div>`
              )
              .join("")
          : `<div class="stage-sub">该句未标注引用编号。</div>`
      }
    `;
    openInspector("语义风险句核对", "报告论断 vs SQLite 真实原文", html);
  },

  openTraceInspector(turn) {
    const rows = turn.event_rows || [];
    const obs = turn.observations || [];
    const html = `
      ${turn.execution_budget ? `<div class="card" style="padding:12px 14px">
        <div class="card-title">主助手与研究子助手合计</div>
        <div class="stage-sub">模型 ${turn.execution_budget.model_calls}/${turn.execution_budget.max_model_calls} 次 · 工具 ${turn.execution_budget.tool_calls}/${turn.execution_budget.max_tool_calls} 次${turn.usage ? ` · ${turn.usage.total_tokens} tokens${turn.execution_budget.usage_complete ? "" : "（部分请求未返回用量）"}` : " · 模型未报告 token 用量"}</div>
        ${turn.budget_policy ? `<div class="stage-sub">自适应预算：${escapeHtml(turn.budget_policy.phase)} · ${escapeHtml(turn.budget_policy.stop_reason)} · 追加 ${(turn.budget_policy.grants || []).length} 次</div>` : ""}
      </div>` : ""}
      ${(turn.research_tasks || []).map((task) => `<div class="card" style="padding:12px 14px">
        <details><summary style="cursor:pointer"><strong>研究子任务 #${escapeHtml(task.task_id.split(":").at(-1))}</strong> · ${task.source === "knowledge" ? "知识库" : "公开网页"} · ${escapeHtml(task.status)}</summary>
        <div class="quote-box" style="margin-top:8px">${escapeHtml(task.question)}</div>
        <div class="stage-sub" style="margin-top:8px">${escapeHtml(task.task_id)} · ${Number(task.elapsed_seconds || 0).toFixed(2)} 秒 · 工具 ${(task.observations || []).length} 次${task.error_type ? ` · ${escapeHtml(task.error_type)}` : ""}</div>
        ${task.budget_policy ? `<div class="stage-sub">停止原因：${escapeHtml(task.budget_policy.stop_reason)} · 来源 ${task.budget_policy.progress?.unique_sources || 0} 个 · 新增证据驱动追加 ${(task.budget_policy.grants || []).length} 次</div>
        <details><summary>预算与证据进度</summary><div class="quote-box">${escapeHtml(JSON.stringify(task.budget_policy, null, 2))}</div></details>` : ""}
        <div class="quote-box" style="margin-top:8px">${escapeHtml(task.answer || "未产出完整研究结论")}</div>
        ${Object.keys(task.citation_map || {}).length ? `<div class="stage-sub">子任务引用 → 本轮引用：${escapeHtml(Object.entries(task.citation_map).map(([from, to]) => `${from} → ${to}`).join("，"))}</div>` : ""}
        ${(task.observations || []).map((o) => `<details style="margin-top:6px"><summary>${escapeHtml(o.tool_name)} · ${escapeHtml(o.outcome)}</summary><div class="quote-box">${escapeHtml(o.output)}</div></details>`).join("")}
        </details>
      </div>`).join("")}
      <div class="card" style="padding:12px 14px">
        <div class="card-title" style="margin-bottom:8px">执行时间线</div>
        ${rows.map((r) => `<div style="font-size:12px;padding:4px 0;border-bottom:1px solid var(--border)"><strong>#${r["序号"]} ${escapeHtml(r["阶段"])}</strong> <span class="stage-sub">${r["经过秒数"]}s · ${escapeHtml(r["说明"] || "")}</span></div>`).join("") || '<div class="stage-sub">无事件</div>'}
      </div>
      <div class="card" style="padding:12px 14px">
        <div class="card-title" style="margin-bottom:8px">实际工具收据 (${obs.length})</div>
        ${obs.map((o) => `<details style="margin-bottom:6px"><summary style="cursor:pointer;font-size:12.5px"><strong>${escapeHtml(o.tool_name)}</strong> · ${escapeHtml(o.outcome)} (${Number(o.elapsed_seconds || 0).toFixed(2)}s)</summary><div class="quote-box" style="margin-top:6px">${escapeHtml(o.output || "")}</div></details>`).join("") || '<div class="stage-sub">本轮未调用工具</div>'}
      </div>
    `;
    openInspector("本轮执行详情", `轮次 ${turn.turn_id.slice(0, 12)} · ${turn.state}`, html);
  },

  async uploadDocuments(files) {
    try {
      const res = await api.uploadDocuments(state.scope, files);
      toast(`已处理 ${res.results.length} 份文档`, "ok");
      await actions.refreshDocuments();
    } catch (err) { toast(err.message, "error"); }
  },

  async deleteDocument(docId) {
    try {
      await api.deleteDocument(state.scope, docId);
      toast("文档已删除", "ok");
      await actions.refreshDocuments();
    } catch (err) { toast(err.message, "error"); }
  },

  async searchDocuments(query, mode) {
    try {
      state.docSearchQuery = query;
      state.docSearchMode = mode;
      state.docSearchReport = await api.searchDocuments(state.scope, query, mode);
      render();
    } catch (err) { toast(err.message, "error"); }
  },

  async syncDocuments() {
    try {
      const rep = await api.syncDocuments(state.scope);
      toast(`向量同步：成功 ${rep.synced || 0}，失败 ${rep.failed || 0}`, rep.failed ? "error" : "ok");
      await actions.refreshDocuments();
    } catch (err) { toast(err.message, "error"); }
  },

  async searchMemory(query) {
    state.memoryQuery = query;
    if (!query) {
      state.memorySearchResults = null;
      render();
      return;
    }
    try {
      const rep = await api.searchMemory(state.scope, {
        query, current_session_only: state.memoryCurrentOnly, options: state.options,
      });
      state.memorySearchResults = rep.results || {};
      render();
    } catch (err) { toast(err.message, "error"); }
  },

  async updateMemory(memoryType, memoryId, payload) {
    try {
      await api.updateMemory(state.scope, memoryType, memoryId, payload);
      toast("长期记忆已更新", "ok");
      await actions.refreshMemory();
    } catch (err) { toast(err.message, "error"); }
  },

  async deleteMemory(memoryType, memoryId, purgeHistory) {
    try {
      await api.deleteMemory(state.scope, memoryType, memoryId, purgeHistory);
      toast("记忆已删除", "ok");
      await actions.refreshMemory();
    } catch (err) { toast(err.message, "error"); }
  },

  async openMemoryHistory(item) {
    try {
      const res = await api.memoryHistory(state.scope, item.id);
      const rows = res.history || [];
      const html = rows
        .map(
          (h) => `<div class="card" style="padding:12px 14px">
            <div style="display:flex;justify-content:space-between;margin-bottom:6px">
              <span class="badge badge-info">${escapeHtml(h.change_kind)}</span>
              <span class="stage-sub">${escapeHtml(String(h.recorded_at || "").slice(0, 19))}</span>
            </div>
            <div style="font-size:13px;white-space:pre-wrap">${escapeHtml(h.memory?.content || "")}</div>
            <div class="stage-sub" style="margin-top:4px">来源：${escapeHtml(h.memory?.source || "")}</div>
          </div>`
        )
        .join("");
      openInspector("事实变更历史", item.metadata?.fact_key || item.id.slice(0, 12), html || '<div class="stage-sub">暂无历史</div>');
    } catch (err) { toast(err.message, "error"); }
  },

  async reviewCandidate(candidateId, action, content) {
    try {
      const res = await api.reviewCandidate(state.scope, candidateId, { action, content });
      toast(res.changed ? (action === "approve" ? "候选已批准并保存" : "候选已拒绝") : "该候选已被处理", "ok");
      await actions.refreshMemory();
    } catch (err) { toast(err.message, "error"); }
  },

  async syncMemoryIndexes() {
    try {
      await api.syncMemoryIndexes(state.scope, state.options);
      toast("记忆索引同步完成", "ok");
      await actions.refreshMemory();
    } catch (err) { toast(err.message, "error"); }
  },
};

function openSettingsModal() {
  const s = state.scope;
  const o = state.options;
  const html = `
    <div class="form-row">
      <div class="form-field">
        <label class="form-label">用户 ID（数据隔离范围）</label>
        <input class="input" id="set-user" value="${escapeHtml(s.user_id)}" />
      </div>
      <div class="form-field">
        <label class="form-label">SQLite 数据库文件</label>
        <input class="input" id="set-db" value="${escapeHtml(s.db_path)}" />
      </div>
    </div>
    <div class="form-field">
      <label class="form-label">可选索引与工具</label>
      <div style="display:flex;flex-direction:column;gap:8px;padding:6px 0">
        <label style="display:flex;align-items:center;gap:8px;font-size:13px"><input type="checkbox" id="set-vec" ${o.vectors ? "checked" : ""} /> 记忆向量检索 · Qdrant</label>
        <label style="display:flex;align-items:center;gap:8px;font-size:13px"><input type="checkbox" id="set-graph" ${o.graph ? "checked" : ""} /> 记忆关系检索 · Neo4j</label>
        <label style="display:flex;align-items:center;gap:8px;font-size:13px"><input type="checkbox" id="set-shell" ${o.shell ? "checked" : ""} /> 允许本地 Shell 命令（仅限可信工作区）</label>
      </div>
    </div>
    <div style="display:flex;align-items:center;justify-content:space-between;padding-top:10px;border-top:1px solid var(--border)">
      <button class="btn btn-danger-soft btn-sm" id="set-clear-recent">清空当前近期对话</button>
      <div style="display:flex;gap:8px">
        <button class="btn" id="set-cancel">取消</button>
        <button class="btn btn-primary" id="set-apply">保存设置</button>
      </div>
    </div>
  `;
  openModal("工作区与高级设置", html, (m) => {
    m.querySelector("#set-cancel")?.addEventListener("click", closeModal);
    m.querySelector("#set-clear-recent")?.addEventListener("click", async () => {
      try {
        await api.clearSession(state.scope);
        closeModal();
        toast("已清空近期对话（长期记忆已保留）", "ok");
        await actions.refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });
    m.querySelector("#set-apply")?.addEventListener("click", async () => {
      const userId = m.querySelector("#set-user").value.trim();
      const dbPath = m.querySelector("#set-db").value.trim();
      state.options.vectors = m.querySelector("#set-vec").checked;
      state.options.graph = m.querySelector("#set-graph").checked;
      state.options.shell = m.querySelector("#set-shell").checked;
      const scopeChanged = userId !== state.scope.user_id || dbPath !== state.scope.db_path;
      if (scopeChanged) {
        state.scope.user_id = userId || state.scope.user_id;
        state.scope.db_path = dbPath || state.scope.db_path;
        closeModal();
        await actions.activateSession(null);
      } else {
        closeModal();
        render();
      }
      toast("设置已更新", "ok");
    });
  });
}

// 全局事件绑定与初始化
document.getElementById("btn-new-session")?.addEventListener("click", () => {
  state.view = "chat";
  actions.activateSession(null);
});
document.querySelectorAll(".nav-item").forEach((el) => {
  el.addEventListener("click", () => {
    state.view = el.dataset.view;
    render();
  });
});
document.getElementById("btn-open-settings")?.addEventListener("click", openSettingsModal);
document.getElementById("btn-close-inspector")?.addEventListener("click", closeInspector);
document.getElementById("btn-close-modal")?.addEventListener("click", closeModal);
document.getElementById("modal-backdrop")?.addEventListener("click", (e) => {
  if (e.target.id === "modal-backdrop") closeModal();
});

async function bootstrap() {
  try {
    const sessList = await api.listSessions(state.scope);
    const firstId = sessList.sessions?.[0]?.session_id || null;
    await actions.activateSession(firstId);
  } catch (err) {
    toast("初始化失败：" + err.message, "error");
  }
}

bootstrap();
