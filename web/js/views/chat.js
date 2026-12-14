/** 对话工作台视图：实时 SSE 流式回答、可点击引用溯源与执行过程抽屉 */
import { escapeHtml, renderMarkdown } from "../markdown.js";

const STARTERS = [
  { title: "记住偏好", text: "请记住：我喜欢先讲原理，再看代码示例。" },
  { title: "理解资料", text: "根据已导入的资料，解释这个项目的主要流程和架构。" },
  { title: "带来源总结", text: "比较知识库中这些资料的差异，整理一份带引用的总结。" },
];

const STATE_WARNINGS = {
  step_limit: "已达到模型调用次数上限",
  tool_limit: "已达到工具调用次数上限",
  context_limit: "已达到上下文大小上限",
  timed_out: "本轮执行超时",
  cancelled: "本轮已取消",
  incomplete: "指定文档范围尚未读完",
};

function renderResearchTasks(tasks) {
  if (!tasks.length) return "";
  const statuses = { running: "研究中", completed: "完成", failed: "失败", cancelled: "已取消", interrupted: "已中断",
    timed_out: "超时", step_limit: "达到模型预算", tool_limit: "达到工具预算", incomplete: "阅读未完成",
    context_limit: "达到上下文预算" };
  return `<div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:12px">${tasks.map((t) => `
    <div class="card" style="padding:8px 12px;flex:1;min-width:160px">
      <strong style="font-size:12px">研究 #${escapeHtml(t.task_id.split(":").at(-1))} · ${t.source === "knowledge" ? "知识库" : "公开网页"}</strong>
      <div class="stage-sub">${escapeHtml(statuses[t.status] || t.status)}</div>
      ${t.budget_status ? `<div class="stage-sub">${escapeHtml({ research: "取证中", replan: "调整检索策略", finalize: "整理已有证据" }[t.budget_status.phase] || t.budget_status.phase)} · ${Number(t.budget_status.unique_sources || 0)} 个来源</div>` : ""}
      ${t.question ? `<div style="font-size:12px;margin-top:4px">${escapeHtml(t.question)}</div>` : ""}
    </div>`).join("")}</div>`;
}

function renderTurnCard(turn, idx) {
  const sources = turn.sources || [];
  const reports = turn.reports || [];
  const events = turn.event_rows || [];
  const observations = turn.observations || [];

  let bodyHtml = "";
  if (turn.answer) {
    bodyHtml = `<div class="md-prose">${renderMarkdown(turn.answer)}</div>`;
    if (turn.state === "failed") {
      bodyHtml += `<div class="badge badge-danger" style="margin-top:8px">执行异常（${escapeHtml(turn.error_type || "Error")}）</div>`;
    }
  } else if (turn.state === "failed") {
    bodyHtml = `<div class="badge badge-danger">执行失败（${escapeHtml(turn.error_type || "Error")}）· 页面不会自动重试</div>`;
  } else if (STATE_WARNINGS[turn.state]) {
    bodyHtml = `<div class="badge badge-warn">${escapeHtml(STATE_WARNINGS[turn.state])} · 已保留部分工具收据</div>`;
  } else {
    bodyHtml = `<div class="badge badge-warn">本轮未完成或曾被中断（${escapeHtml(turn.state)}）</div>`;
  }

  let notices = "";
  if (turn.task) {
    const vStatus = turn.verification?.status || "未验收";
    notices += `<div style="margin-top:10px"><span class="badge badge-info">📑 报告任务（${escapeHtml(vStatus)}）· 请在“报告任务”工作区查看验收与审核</span></div>`;
  }
  if (turn.initialization_errors?.web_search) {
    notices += `<div style="margin-top:8px"><span class="badge badge-warn">⚠ 联网搜索初始化失败（${escapeHtml(turn.initialization_errors.web_search)}），请检查 .env 中的搜索 API 密钥</span></div>`;
  }
  if (turn.unknown_citations?.length) {
    notices += `<div style="margin-top:8px"><span class="badge badge-warn">⚠ 未对应检索结果的引用：${escapeHtml(turn.unknown_citations.join("、"))}</span></div>`;
  }
  for (const r of reports) {
    notices += `<div style="margin-top:8px"><span class="badge badge-ok">📄 报告已保存：${escapeHtml(r.filename)}（${r.size_bytes} B）</span></div>`;
  }

  return `
    <div class="turn-block" data-turn-index="${idx}" data-turn-id="${escapeHtml(turn.turn_id)}">
      <div class="msg-user">${escapeHtml(turn.prompt)}</div>
      <div class="msg-assistant">
        ${bodyHtml}
        ${renderResearchTasks(turn.research_tasks || [])}
        ${notices}
        <div class="msg-meta">
          <span>${Number(turn.elapsed_seconds || 0).toFixed(2)} 秒 · 工具 ${observations.length} 次</span>
          <div class="msg-meta-actions">
            ${sources.length ? `<button class="btn btn-ghost btn-sm" data-open-sources="${idx}">📚 来源 (${sources.length})</button>` : ""}
            ${events.length || observations.length ? `<button class="btn btn-ghost btn-sm" data-open-trace="${idx}">⚡ 执行详情</button>` : ""}
          </div>
        </div>
      </div>
    </div>
  `;
}

export function renderChatView(container, ctx) {
  const { state, actions } = ctx;
  const opt = state.options;
  const chatTurns = (state.turns || []).filter((t) => !t.task);
  const live = state.liveChat;

  container.innerHTML = `
    <div class="stage-header">
      <div class="stage-title-group">
        <h2 class="stage-title">对话</h2>
        <div class="stage-sub">会话 ${escapeHtml((state.scope.session_id || "未初始化").slice(0, 12))} · 自动保存并支持恢复</div>
      </div>
      <div class="stage-controls">
        <label class="toggle-pill ${opt.auto_recall ? "active" : ""}" title="回答前自动召回相关长期记忆与偏好">
          <input type="checkbox" data-opt="auto_recall" ${opt.auto_recall ? "checked" : ""} /> 长期记忆
        </label>
        <label class="toggle-pill ${opt.rag ? "active" : ""}" title="启用已导入的文档知识库检索与原文阅读">
          <input type="checkbox" data-opt="rag" ${opt.rag ? "checked" : ""} /> 文档知识库
        </label>
        ${opt.rag ? `
          <select class="select-sm" id="chat-rag-mode" title="文档检索方式">
            <option value="lexical" ${opt.rag_mode === "lexical" ? "selected" : ""}>关键词</option>
            <option value="vector" ${opt.rag_mode === "vector" ? "selected" : ""}>语义向量</option>
            <option value="hybrid" ${opt.rag_mode === "hybrid" ? "selected" : ""}>RRF 组合</option>
          </select>
        ` : ""}
        <label class="toggle-pill ${opt.web_search ? "active" : ""}" title="启用基于 httpx 的联网搜索（需配置 TAVILY_API_KEY 或 SERPAPI_API_KEY）">
          <input type="checkbox" data-opt="web_search" ${opt.web_search ? "checked" : ""} /> 联网搜索
        </label>
        <label class="toggle-pill ${opt.multi_agent ? "active" : ""}" title="复杂问题可按需委派研究子助手，使用已开启的知识库或联网搜索；简单问题直接回答">
          <input type="checkbox" data-opt="multi_agent" ${opt.multi_agent ? "checked" : ""} ${!opt.rag && !opt.web_search ? "disabled" : ""} /> 按需协作
        </label>
        <label class="toggle-pill ${opt.auto_write ? "active" : ""}" title="对话后自动提取记忆候选，待你在记忆页审核">
          <input type="checkbox" data-opt="auto_write" ${opt.auto_write ? "checked" : ""} /> 提取候选
        </label>
        <label class="toggle-pill ${opt.stream ? "active" : ""}" title="流式显示模型回答">
          <input type="checkbox" data-opt="stream" ${opt.stream ? "checked" : ""} /> 流式
        </label>
      </div>
    </div>

    <div class="chat-scroll" id="chat-scroll">
      <div class="chat-column">
        ${
          !chatTurns.length && !live
            ? `
          <div class="chat-hero">
            <h2>从一个问题开始</h2>
            <p>讨论你的资料、延续上次对话，或让助手记住你的长期偏好。</p>
            <div class="starter-grid">
              ${STARTERS.map(
                (s, i) => `
                <div class="starter-card" data-starter="${i}">
                  <div class="starter-card-title">${escapeHtml(s.title)}</div>
                  <div class="starter-card-desc">${escapeHtml(s.text)}</div>
                </div>`
              ).join("")}
            </div>
          </div>`
            : chatTurns.map((t, i) => renderTurnCard(t, i)).join("")
        }
        ${
          live
            ? `
          <div class="turn-block" id="live-chat-block">
            <div class="msg-user">${escapeHtml(live.prompt)}</div>
            <div class="msg-assistant">
              <div class="live-status-bar">
                <span><span class="pulse-dot"></span> ${escapeHtml(live.statusLabel || "正在准备回答…")}</span>
                <button class="btn btn-danger-soft btn-sm" id="btn-cancel-chat">停止</button>
              </div>
              <div class="md-prose" id="live-chat-answer">
                ${live.text ? renderMarkdown(live.text, { clickableCitations: false }) : '<span style="color:var(--ink-muted)">思考与调度工具中…</span>'}
              </div>
              ${renderResearchTasks(Object.values(live.researchTasks || {}))}
            </div>
          </div>`
            : ""
        }
      </div>
    </div>

    <div class="chat-composer-wrap">
      <div class="chat-composer">
        <textarea id="chat-input" class="chat-input" rows="1" placeholder="输入问题，或告诉助手你希望记住什么…（Enter 发送，Shift+Enter 换行）" ${live ? "disabled" : ""}></textarea>
        <button id="btn-send-chat" class="btn btn-primary" ${live ? "disabled" : ""}>发送</button>
      </div>
    </div>
  `;

  // 选项切换
  container.querySelectorAll("[data-opt]").forEach((el) => {
    el.addEventListener("change", () => actions.setOption(el.dataset.opt, el.checked));
  });
  container.querySelector("#chat-rag-mode")?.addEventListener("change", (e) => {
    actions.setOption("rag_mode", e.target.value);
  });

  // 快捷示例卡
  container.querySelectorAll("[data-starter]").forEach((el) => {
    el.addEventListener("click", () => {
      const s = STARTERS[Number(el.dataset.starter)];
      if (s) actions.sendChat(s.text);
    });
  });

  // 引用徽章点击 → 打开右侧来源抽屉
  container.querySelectorAll(".turn-block").forEach((block) => {
    const idx = block.dataset.turnIndex;
    if (idx === undefined) return;
    const turn = chatTurns[Number(idx)];
    if (!turn) return;
    block.querySelectorAll(".cite-pill").forEach((btn) => {
      btn.addEventListener("click", () => actions.openSourceInspector(turn.sources || [], btn.dataset.citation));
    });
  });

  container.querySelectorAll("[data-open-sources]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const turn = chatTurns[Number(btn.dataset.openSources)];
      if (turn) actions.openSourceInspector(turn.sources || [], null);
    });
  });

  container.querySelectorAll("[data-open-trace]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const turn = chatTurns[Number(btn.dataset.openTrace)];
      if (turn) actions.openTraceInspector(turn);
    });
  });

  container.querySelector("#btn-cancel-chat")?.addEventListener("click", () => actions.cancelLiveChat());

  // 发送与自动增高
  const input = container.querySelector("#chat-input");
  const sendBtn = container.querySelector("#btn-send-chat");
  const submit = () => {
    const text = input?.value.trim();
    if (!text) return;
    input.value = "";
    actions.sendChat(text);
  };
  sendBtn?.addEventListener("click", submit);
  input?.addEventListener("input", () => {
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 180) + "px";
  });
  input?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      submit();
    }
  });

  // 自动滚动到底部
  const scrollEl = container.querySelector("#chat-scroll");
  if (scrollEl) scrollEl.scrollTop = scrollEl.scrollHeight;
}
