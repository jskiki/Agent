/** 记忆管理工坊：长期事实/经历、候选审核、近期对话与索引状态 */
import { escapeHtml } from "../markdown.js";

const REVIEWABLE = new Set(["pending", "needs_review", "failed", "not_configured"]);
const STATE_LABELS = {
  pending: "待审核", needs_review: "待审核", failed: "处理失败",
  not_configured: "等待配置", stored: "已保存", deduplicated: "已合并", rejected: "已拒绝",
};
const REASON_LABELS = {
  human_confirmation_required: "等待你的确认",
  inferred_fact: "包含模型推测，请核对是否属实",
  non_verbatim_fact: "内容经过概括，请对照原文",
  missing_user_evidence: "未找到完整用户原文证据",
  unsupported_user_statement: "原文可能含假设、引用或临时指令",
  unverified_fact_key: "事实标识需要核对",
  fact_conflict: "与已有同类事实冲突，请先编辑已有长期记忆",
  human_approved: "已批准保存",
  human_rejected: "已拒绝",
};

export function renderMemoryView(container, ctx) {
  const { state, actions } = ctx;
  const snap = state.memorySnapshot || { memories: { semantic: [], episodic: [], working: [] }, candidates: [], indexes: {} };
  const memories = snap.memories || {};
  const semantic = memories.semantic || [];
  const episodic = memories.episodic || [];
  const working = memories.working || [];
  const candidates = snap.candidates || [];
  const pending = candidates.filter((c) => REVIEWABLE.has(c.state));
  const tab = state.memoryTab || "long_term";
  const category = state.memoryCategory || "all";

  container.innerHTML = `
    <div class="stage-header">
      <div class="stage-title-group">
        <h2 class="stage-title">记忆管理</h2>
        <div class="stage-sub">长期记忆在同一用户的不同会话间共享；所有修改以 SQLite 为事实源</div>
      </div>
      <div class="stage-controls">
        <label class="toggle-pill ${state.memoryCurrentOnly ? "active" : ""}">
          <input type="checkbox" id="mem-current-only" ${state.memoryCurrentOnly ? "checked" : ""} /> 只看本次会话
        </label>
        <button class="btn btn-sm" id="btn-refresh-memory">刷新</button>
      </div>
    </div>

    <div class="stage-body">
      <div class="metrics-grid">
        <div class="metric-card"><div class="metric-label">偏好与事实</div><div class="metric-value">${semantic.length}</div></div>
        <div class="metric-card"><div class="metric-label">经历与事件</div><div class="metric-value">${episodic.length}</div></div>
        <div class="metric-card"><div class="metric-label">待审核候选</div><div class="metric-value" style="color:${pending.length ? "var(--warn)" : "inherit"}">${pending.length}</div></div>
        <div class="metric-card"><div class="metric-label">近期工作记忆</div><div class="metric-value">${working.length}</div></div>
      </div>

      <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;margin-bottom:16px">
        <div class="segmented">
          <button class="seg-btn ${tab === "long_term" ? "active" : ""}" data-mtab="long_term">长期记忆</button>
          <button class="seg-btn ${tab === "candidates" ? "active" : ""}" data-mtab="candidates">候选审核 (${pending.length})</button>
          <button class="seg-btn ${tab === "working" ? "active" : ""}" data-mtab="working">近期对话</button>
          <button class="seg-btn ${tab === "indexes" ? "active" : ""}" data-mtab="indexes">索引状态</button>
        </div>
        ${
          tab === "long_term"
            ? `<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
                <select class="select-sm" id="mem-category">
                  <option value="all" ${category === "all" ? "selected" : ""}>全部类型</option>
                  <option value="semantic" ${category === "semantic" ? "selected" : ""}>偏好与事实</option>
                  <option value="episodic" ${category === "episodic" ? "selected" : ""}>经历与事件</option>
                </select>
                <input class="input" id="mem-search-input" value="${escapeHtml(state.memoryQuery || "")}" placeholder="搜索长期记忆关键词…" style="width:240px;padding:5px 10px" />
                <button class="btn btn-sm" id="btn-search-mem">搜索</button>
              </div>`
            : ""
        }
      </div>

      <div id="memory-tab-content"></div>
    </div>
  `;

  container.querySelector("#mem-current-only")?.addEventListener("change", (e) => {
    state.memoryCurrentOnly = e.target.checked;
    actions.refreshMemory();
  });
  container.querySelector("#btn-refresh-memory")?.addEventListener("click", () => actions.refreshMemory());
  container.querySelectorAll("[data-mtab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.memoryTab = btn.dataset.mtab;
      actions.render();
    });
  });
  container.querySelector("#mem-category")?.addEventListener("change", (e) => {
    state.memoryCategory = e.target.value;
    actions.render();
  });
  const doSearch = () => {
    const q = container.querySelector("#mem-search-input")?.value.trim() || "";
    actions.searchMemory(q);
  };
  container.querySelector("#btn-search-mem")?.addEventListener("click", doSearch);
  container.querySelector("#mem-search-input")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") doSearch();
  });

  const body = container.querySelector("#memory-tab-content");
  if (!body) return;

  if (tab === "long_term") {
    let items;
    if (state.memoryQuery && state.memorySearchResults) {
      const names = category === "all" ? ["semantic", "episodic"] : [category];
      items = names.flatMap((n) => (state.memorySearchResults[n] || []).map((r) => r.memory));
    } else {
      items = [
        ...(category === "episodic" ? [] : semantic),
        ...(category === "semantic" ? [] : episodic),
      ];
    }
    items.sort((a, b) => String(b.updated_at || "").localeCompare(String(a.updated_at || "")));

    if (!items.length) {
      body.innerHTML = `<div class="card"><div class="empty-state"><h4>暂无匹配的长期记忆</h4><p>可在对话中要求助手记住一条偏好，或在“候选审核”中确认保存。</p></div></div>`;
      return;
    }

    body.innerHTML = `<div style="display:flex;flex-direction:column;gap:10px">
      ${items
        .map(
          (item, i) => `
        <div class="card" style="padding:14px 16px">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
              <span class="badge ${item.memory_type === "semantic" ? "badge-indigo" : "badge-info"}">${item.memory_type === "semantic" ? "偏好与事实" : "经历与事件"}</span>
              <span class="badge badge-muted">重要度 ${Math.round(Number(item.importance || 0) * 100)}%</span>
              ${item.metadata?.fact_key ? `<span class="badge badge-muted">${escapeHtml(item.metadata.fact_key)}</span>` : ""}
              <span class="stage-sub">更新于 ${escapeHtml(String(item.updated_at || "").slice(0, 10))}</span>
            </div>
            <div style="display:flex;gap:6px">
              ${item.memory_type === "semantic" ? `<button class="btn btn-ghost btn-sm" data-mem-history="${i}">变更历史</button>` : ""}
              <button class="btn btn-ghost btn-sm" data-mem-edit="${i}">编辑</button>
              <button class="btn btn-ghost btn-sm" style="color:var(--danger)" data-mem-del="${i}">删除</button>
            </div>
          </div>
          <div style="white-space:pre-wrap;line-height:1.65">${escapeHtml(item.content)}</div>
          <div class="stage-sub" style="margin-top:6px">来源：${escapeHtml(item.source || "未标注")}</div>
        </div>`
        )
        .join("")}
    </div>`;

    body.querySelectorAll("[data-mem-edit]").forEach((btn) => {
      btn.addEventListener("click", () => openEditMemoryModal(items[Number(btn.dataset.memEdit)], actions));
    });
    body.querySelectorAll("[data-mem-del]").forEach((btn) => {
      btn.addEventListener("click", () => openDeleteMemoryModal(items[Number(btn.dataset.memDel)], actions));
    });
    body.querySelectorAll("[data-mem-history]").forEach((btn) => {
      btn.addEventListener("click", () => actions.openMemoryHistory(items[Number(btn.dataset.memHistory)]));
    });
  } else if (tab === "candidates") {
    const showAll = !!state.memoryShowDoneCandidates;
    const rows = showAll ? candidates : pending;
    body.innerHTML = `
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px">
        <span class="stage-sub">自动提取的候选必须经你确认才会写入长期记忆。</span>
        <label style="font-size:12.5px;display:flex;align-items:center;gap:6px;cursor:pointer">
          <input type="checkbox" id="cand-show-all" ${showAll ? "checked" : ""} /> 显示已处理候选
        </label>
      </div>
      ${
        !rows.length
          ? `<div class="card"><div class="empty-state"><h4>暂无待审核候选</h4><p>在对话顶部启用“提取候选”后，助手提出的记忆候选会出现在这里。</p></div></div>`
          : `<div style="display:flex;flex-direction:column;gap:12px">
              ${rows
                .map((row, idx) => {
                  const cand = row.candidate;
                  const canReview = REVIEWABLE.has(row.state);
                  return `
                    <div class="card">
                      <div class="card-header" style="margin-bottom:8px">
                        <div style="display:flex;gap:6px;align-items:center">
                          <span class="badge ${canReview ? "badge-warn" : "badge-muted"}">${escapeHtml(STATE_LABELS[row.state] || row.state)}</span>
                          <span class="badge badge-indigo">${cand.kind === "semantic" ? "偏好与事实" : "经历与事件"}</span>
                          ${row.reason ? `<span class="stage-sub">${escapeHtml(REASON_LABELS[row.reason] || row.reason)}</span>` : ""}
                        </div>
                      </div>
                      <div class="risk-card" style="border:none;padding:0;background:transparent">
                        <div>
                          <div class="form-label" style="margin-bottom:5px">拟保存内容</div>
                          ${
                            canReview
                              ? `<textarea class="textarea" rows="3" id="cand-text-${idx}">${escapeHtml(cand.content)}</textarea>`
                              : `<div style="white-space:pre-wrap">${escapeHtml(cand.content)}</div>`
                          }
                        </div>
                        <div>
                          <div class="form-label" style="margin-bottom:5px">原文依据</div>
                          <div class="quote-box">${escapeHtml(cand.evidence_quote)}</div>
                        </div>
                      </div>
                      ${
                        canReview
                          ? `<div style="display:flex;justify-content:flex-end;gap:8px;margin-top:12px">
                              <button class="btn btn-sm" data-cand-reject="${idx}">拒绝</button>
                              <button class="btn btn-primary btn-sm" data-cand-approve="${idx}">批准并保存</button>
                            </div>`
                          : ""
                      }
                    </div>`;
                })
                .join("")}
            </div>`
      }
    `;
    body.querySelector("#cand-show-all")?.addEventListener("change", (e) => {
      state.memoryShowDoneCandidates = e.target.checked;
      actions.render();
    });
    body.querySelectorAll("[data-cand-approve]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.dataset.candApprove);
        const content = body.querySelector(`#cand-text-${idx}`)?.value || "";
        actions.reviewCandidate(rows[idx].candidate_id, "approve", content);
      });
    });
    body.querySelectorAll("[data-cand-reject]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.dataset.candReject);
        actions.reviewCandidate(rows[idx].candidate_id, "reject", null);
      });
    });
  } else if (tab === "working") {
    body.innerHTML = working.length
      ? `<div style="display:flex;flex-direction:column;gap:8px">
          ${working
            .map(
              (w) => `<div class="card" style="padding:12px 15px">
                <span class="badge ${w.metadata?.role === "user" ? "badge-muted" : "badge-info"}" style="margin-bottom:6px">${w.metadata?.role === "user" ? "用户消息" : "助手回复"}</span>
                <div style="white-space:pre-wrap;font-size:13px">${escapeHtml(w.content)}</div>
              </div>`
            )
            .join("")}
        </div>`
      : `<div class="card"><div class="empty-state"><h4>当前会话暂无工作记忆</h4></div></div>`;
  } else {
    body.innerHTML = `
      <div class="card">
        <div class="card-header">
          <h3 class="card-title">向量 / 图索引同步台账</h3>
          <button class="btn btn-sm" id="btn-sync-mem-idx">立即同步已启用索引</button>
        </div>
        <div class="quote-box">${escapeHtml(JSON.stringify(snap.indexes || {}, null, 2))}</div>
      </div>`;
    body.querySelector("#btn-sync-mem-idx")?.addEventListener("click", () => actions.syncMemoryIndexes());
  }
}

function openEditMemoryModal(item, actions) {
  const html = `
    <div class="form-field">
      <label class="form-label">记忆内容</label>
      <textarea class="textarea" id="edit-mem-content" rows="4">${escapeHtml(item.content)}</textarea>
    </div>
    <div class="form-field">
      <label class="form-label">重要程度：<span id="edit-mem-imp-val">${Math.round(item.importance * 100)}%</span></label>
      <input type="range" id="edit-mem-imp" min="0" max="1" step="0.05" value="${item.importance}" />
    </div>
    <div style="display:flex;justify-content:flex-end;gap:8px">
      <button class="btn" id="edit-mem-cancel">取消</button>
      <button class="btn btn-primary" id="edit-mem-save">保存修改</button>
    </div>
  `;
  actions.openModal("编辑长期记忆", html, (m) => {
    const slider = m.querySelector("#edit-mem-imp");
    const val = m.querySelector("#edit-mem-imp-val");
    slider?.addEventListener("input", () => { val.textContent = `${Math.round(Number(slider.value) * 100)}%`; });
    m.querySelector("#edit-mem-cancel")?.addEventListener("click", () => actions.closeModal());
    m.querySelector("#edit-mem-save")?.addEventListener("click", () => {
      const content = m.querySelector("#edit-mem-content").value.trim();
      const importance = Number(slider.value);
      if (!content) return actions.toast("记忆内容不能为空", "error");
      actions.closeModal();
      actions.updateMemory(item.memory_type, item.id, { content, importance, expected_updated_at: item.updated_at });
    });
  });
}

function openDeleteMemoryModal(item, actions) {
  const html = `
    <div class="stage-sub">删除后不再召回该记录，关联轮次候选一并清理，远端索引待同步移除。</div>
    <div class="quote-box">${escapeHtml(item.content)}</div>
    ${
      item.memory_type === "semantic"
        ? `<label style="display:flex;align-items:center;gap:8px;font-size:13px;cursor:pointer">
            <input type="checkbox" id="del-mem-purge" /> 同时彻底清除事实变更历史
          </label>`
        : ""
    }
    <div style="display:flex;justify-content:flex-end;gap:8px">
      <button class="btn" id="del-mem-cancel">取消</button>
      <button class="btn btn-danger" id="del-mem-ok">确认删除</button>
    </div>
  `;
  actions.openModal("确认删除长期记忆", html, (m) => {
    m.querySelector("#del-mem-cancel")?.addEventListener("click", () => actions.closeModal());
    m.querySelector("#del-mem-ok")?.addEventListener("click", () => {
      const purge = !!m.querySelector("#del-mem-purge")?.checked;
      actions.closeModal();
      actions.deleteMemory(item.memory_type, item.id, purge);
    });
  });
}
