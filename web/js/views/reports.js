/** 报告任务与双层验收工作台：实时 Map-Reduce 分片进度墙、报告/原文联动阅读与语义风险对照 */
import { api } from "../api.js";
import { escapeHtml, renderMarkdown } from "../markdown.js";

const STATUS_META = {
  passed: { label: "业务完成", cls: "badge-ok" },
  needs_review: { label: "待人工审核", cls: "badge-info" },
  needs_input: { label: "待补充资料", cls: "badge-warn" },
  failed: { label: "验收未通过", cls: "badge-danger" },
  running: { label: "执行中", cls: "badge-info" },
};

const VERDICT_LABELS = {
  contradicted: { label: "❌ 与原文矛盾", cls: "badge-danger" },
  unsupported: { label: "⚠️ 原文未提及", cls: "badge-warn" },
  uncited_claim: { label: "❓ 缺引用编号", cls: "badge-warn" },
  weakly_supported: { label: "🟡 含推断待复核", cls: "badge-info" },
  supported: { label: "✅ 原文支持", cls: "badge-ok" },
};

function statusBadge(record, isLive) {
  if (isLive || record.state === "running") {
    return `<span class="badge badge-info"><span class="pulse-dot"></span>执行中</span>`;
  }
  const st = record.verification?.status || "failed";
  const meta = STATUS_META[st] || { label: st, cls: "badge-muted" };
  return `<span class="badge ${meta.cls}">${escapeHtml(meta.label)}</span>`;
}

function renderLivePanel(live, actions) {
  const shards = Object.values(live.shards || {}).sort((a, b) => a.shard_index - b.shard_index);
  return `
    <div class="card">
      <div class="card-header">
        <div>
          <h3 class="card-title"><span class="pulse-dot"></span> 正在执行报告任务流水线</h3>
          <div class="stage-sub">${escapeHtml(live.statusLabel || "准备分片与执行资源…")}</div>
        </div>
        <button class="btn btn-danger-soft btn-sm" id="btn-cancel-report">停止任务</button>
      </div>
      ${
        live.planSummary
          ? `<div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:8px">
              <span class="badge badge-muted">总分片 ${live.planSummary.total_shards}</span>
              <span class="badge badge-indigo">复用 ${live.planSummary.reused_shards}</span>
              <span class="badge badge-info">待读 ${live.planSummary.pending_shards}</span>
            </div>`
          : ""
      }
      ${
        shards.length
          ? `<div class="shard-wall">
              ${shards
                .map(
                  (s) => `
                <div class="shard-chip ${escapeHtml(s.status)}">
                  <div class="shard-chip-top">
                    <span>分片 #${s.shard_index + 1}</span>
                    <span>${s.status === "completed" ? "✓" : s.status === "failed" ? "✕" : s.status === "reused" ? "↻" : "…"}</span>
                  </div>
                  <div class="shard-chip-sub" title="${escapeHtml(s.filename)}">${escapeHtml(s.filename)}</div>
                  <div class="shard-chip-sub">${s.status === "completed" ? `证据 ${s.cards || 0} 条` : s.error_type ? escapeHtml(s.error_type) : `行 ${s.start_line}–${s.end_line}`}</div>
                </div>`
                )
                .join("")}
            </div>`
          : ""
      }
      <div style="margin-top:14px;padding-top:12px;border-top:1px solid var(--border);${live.text ? "" : "display:none"}" id="live-report-preview-wrap">
        <div class="form-label" style="margin-bottom:6px">实时撰写预览</div>
        <div class="md-prose" id="live-report-preview">${live.text ? renderMarkdown(live.text, { clickableCitations: false }) : ""}</div>
      </div>
    </div>
  `;
}

function renderSemanticSection(audit, record, verification) {
  if (!audit) {
    return verification?.status === "needs_review"
      ? `<div class="card" style="display:flex;align-items:center;justify-content:space-between;gap:12px">
          <div>
            <div class="card-title">第二层语义一致性核验</div>
            <div class="stage-sub">独立审稿模型逐条对照报告论断与 SQLite 原文，标出矛盾、无依据与缺引用句（不替代人工终审）。</div>
          </div>
          <button class="btn btn-primary btn-sm" id="btn-run-semantic-audit">运行语义核验</button>
        </div>`
      : "";
  }
  if (audit.status !== "completed") {
    return `
      <div class="card">
        <div class="card-header">
          <div class="card-title">第二层语义核验未完成（${escapeHtml(audit.error_type || audit.status)}）</div>
          ${verification?.status === "needs_review" ? `<button class="btn btn-sm" id="btn-run-semantic-audit">重试语义核验</button>` : ""}
        </div>
        <div class="stage-sub">${escapeHtml(audit.message || "")}</div>
      </div>`;
  }
  const c = audit.counts || {};
  const audits = audit.audits || [];
  const risky = audits.filter((a) => a.verdict !== "supported");
  const safe = audits.filter((a) => a.verdict === "supported");

  return `
    <div class="card">
      <div class="card-header">
        <div>
          <h3 class="card-title">第二层语义一致性核验</h3>
          <div class="stage-sub">${escapeHtml(audit.message || "")}${audit.discarded_items ? ` · 已过滤 ${audit.discarded_items} 条无效审稿输出` : ""}</div>
        </div>
        ${verification?.status === "needs_review" ? `<button class="btn btn-sm" id="btn-run-semantic-audit">重新核验</button>` : ""}
      </div>
      <div class="metrics-grid">
        <div class="metric-card"><div class="metric-label">矛盾 ❌</div><div class="metric-value" style="color:${c.contradicted ? "var(--danger)" : "inherit"}">${c.contradicted || 0}</div></div>
        <div class="metric-card"><div class="metric-label">无依据 ⚠️</div><div class="metric-value" style="color:${c.unsupported ? "var(--warn)" : "inherit"}">${c.unsupported || 0}</div></div>
        <div class="metric-card"><div class="metric-label">缺引用 ❓</div><div class="metric-value" style="color:${c.uncited_claim ? "var(--warn)" : "inherit"}">${c.uncited_claim || 0}</div></div>
        <div class="metric-card"><div class="metric-label">含推断 🟡</div><div class="metric-value">${c.weakly_supported || 0}</div></div>
        <div class="metric-card"><div class="metric-label">原文支持 ✅</div><div class="metric-value" style="color:var(--ok)">${c.supported || 0}</div></div>
      </div>
      ${
        risky.length
          ? `<div style="display:flex;flex-direction:column;gap:10px">
              ${risky
                .map((item) => {
                  const vm = VERDICT_LABELS[item.verdict] || { label: item.verdict, cls: "badge-muted" };
                  const ex = item.evidence_excerpts || [];
                  return `
                  <div class="risk-card ${escapeHtml(item.verdict)}">
                    <div>
                      <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
                        <span class="badge ${vm.cls}">${vm.label}</span>
                        <span class="badge badge-muted">${escapeHtml(item.section)}</span>
                      </div>
                      <div style="font-weight:500;margin-bottom:6px">${escapeHtml(item.claim_text)}</div>
                      <div class="stage-sub">审稿说明：${escapeHtml(item.reason)}</div>
                    </div>
                    <div>
                      ${
                        ex.length
                          ? ex
                              .map(
                                (e) => `
                              <div class="stage-sub" style="margin-bottom:4px"><strong>${escapeHtml(e.citation)}</strong> ${escapeHtml(e.filename)} · 版本 ${e.revision} · 行 ${e.start_line}–${e.end_line}</div>
                              <div class="quote-box">${escapeHtml(e.context_content)}</div>`
                              )
                              .join("")
                          : `<div class="stage-sub">该条论断未标注可回查的原文引用编号。</div>`
                      }
                    </div>
                  </div>`;
                })
                .join("")}
            </div>`
          : `<div class="badge badge-ok">未发现风险论断</div>`
      }
      ${
        safe.length
          ? `<details style="margin-top:12px"><summary class="stage-sub" style="cursor:pointer">展开已核对原文支持的论断（${safe.length} 条）</summary>
              <div style="margin-top:8px;display:flex;flex-direction:column;gap:6px">
                ${safe.map((s) => `<div style="font-size:12.5px"><strong>[${escapeHtml(s.section)}]</strong> ${escapeHtml(s.claim_text)} <span class="stage-sub">— ${escapeHtml(s.reason)}</span></div>`).join("")}
              </div>
            </details>`
          : ""
      }
    </div>
  `;
}

export function renderReportsView(container, ctx) {
  const { state, actions } = ctx;
  const reportTurns = [...(state.turns || [])].filter((t) => t.task).reverse();
  const live = state.liveReport;
  const liveInHistory = Boolean(live && reportTurns.some((t) => t.turn_id === live.turnId));
  if (!state.selectedReportId) {
    state.selectedReportId = live ? live.turnId : reportTurns[0]?.turn_id || null;
  }
  const isLiveSelected = Boolean(live && state.selectedReportId === live.turnId);
  const selected = isLiveSelected
    ? null
    : reportTurns.find((t) => t.turn_id === state.selectedReportId) || reportTurns[0] || null;
  const subTab = state.reportSubTab || "reader";

  container.innerHTML = `
    <div class="stage-header">
      <div class="stage-title-group">
        <h2 class="stage-title">资料分析与报告交付</h2>
        <div class="stage-sub">固定资料版本 · 自动切换单轮 / Map-Reduce（最多 20 份、30 万字符）· 双层验收与人工终审</div>
      </div>
      <div class="stage-controls">
        <button class="btn btn-primary" id="btn-new-report">＋ 新建报告任务</button>
      </div>
    </div>

    <div class="reports-split">
      <div class="reports-list-pane">
        ${
          live && !liveInHistory
            ? `<button class="report-list-card ${isLiveSelected ? "active" : ""}" data-select-report="${escapeHtml(live.turnId)}">
                <div class="report-list-title">${escapeHtml(live.objective || "新建报告任务")}</div>
                <div class="report-list-meta">
                  <span class="badge badge-indigo">${live.mode === "single" ? "单轮" : "Map-Reduce"}</span>
                  <span class="badge badge-info"><span class="pulse-dot"></span>执行中</span>
                </div>
              </button>`
            : ""
        }
        ${
          reportTurns.length
            ? reportTurns
                .map((rec) => {
                  const active = isLiveSelected
                    ? live.turnId === rec.turn_id
                    : Boolean(selected && rec.turn_id === selected.turn_id);
                  const mode = rec.task?.resolved_mode === "map_reduce" ? "Map-Reduce" : "单轮";
                  return `
                    <button class="report-list-card ${active ? "active" : ""}" data-select-report="${escapeHtml(rec.turn_id)}">
                      <div class="report-list-title">${escapeHtml(rec.prompt)}</div>
                      <div class="report-list-meta">
                        <span class="badge badge-muted">${mode}</span>
                        ${statusBadge(rec, live && live.turnId === rec.turn_id)}
                      </div>
                    </button>`;
                })
                .join("")
            : !live
            ? `<div class="empty-state"><h4>暂无报告任务</h4><p>点击右上角“新建报告任务”，从知识库选择资料开始生成。</p></div>`
            : ""
        }
      </div>

      <div class="reports-detail-pane" id="report-detail-pane"></div>
    </div>
  `;

  container.querySelector("#btn-new-report")?.addEventListener("click", () => openCreateReportModal(ctx));
  container.querySelectorAll("[data-select-report]").forEach((btn) => {
    btn.addEventListener("click", () => actions.selectReport(btn.dataset.selectReport));
  });

  const detail = container.querySelector("#report-detail-pane");
  if (!detail) return;

  if (isLiveSelected && live) {
    detail.innerHTML = renderLivePanel(live, actions);
    detail.querySelector("#btn-cancel-report")?.addEventListener("click", () => actions.cancelLiveReport());
    return;
  }

  if (!selected) {
    detail.innerHTML = `
      <div class="empty-state" style="margin-top:60px">
        <h4>选择或创建一个报告任务</h4>
        <p>系统会自动锁定资料版本、并发阅读分片、校验每条 [E数字] 原文并高亮潜在语义风险。</p>
      </div>`;
    return;
  }

  const ver = selected.verification;
  const vStatus = ver?.status || "failed";
  const resolvedMode = selected.task?.resolved_mode || "single";
  const ms = selected.map_stage;
  const audit = ver?.semantic_audit || null;
  const contradicted = audit?.status === "completed" ? audit.counts?.contradicted || 0 : 0;
  const canResume = resolvedMode === "map_reduce" && selected.state !== "running" && (!ver || !["passed", "needs_review"].includes(vStatus));
  const cachedContent = ver ? state.reportContents[ver.id] : null;

  detail.innerHTML = `
    <div class="card">
      <div class="card-header" style="margin-bottom:8px">
        <div>
          <h3 class="card-title" style="font-size:16px">${escapeHtml(selected.prompt)}</h3>
          <div class="stage-sub" style="margin-top:4px">
            交付文件：${escapeHtml(selected.task?.request?.filename || "")} ·
            ${resolvedMode === "map_reduce" ? "Map-Reduce 多分片并发" : "单轮阅读"} ·
            耗时 ${Number(selected.elapsed_seconds || 0).toFixed(2)} 秒
          </div>
        </div>
        ${statusBadge(selected, false)}
      </div>

      ${
        ms
          ? `<div class="metrics-grid" style="margin-top:12px">
              <div class="metric-card"><div class="metric-label">阅读分片</div><div class="metric-value">${ms.completed_shards}/${ms.total_shards}</div></div>
              <div class="metric-card"><div class="metric-label">复用分片</div><div class="metric-value">${ms.reused_shards}</div></div>
              <div class="metric-card"><div class="metric-label">核验证据卡</div><div class="metric-value">${ms.evidence_count}</div></div>
              <div class="metric-card"><div class="metric-label">汇总模式</div><div class="metric-value" style="font-size:15px;padding-top:4px">${ms.reduce_mode === "hierarchical" ? "分层章节" : ms.reduce_mode === "direct" ? "直接汇总" : "未进入"}</div></div>
              ${ms.total_tokens ? `<div class="metric-card"><div class="metric-label">累计 Token</div><div class="metric-value">${ms.total_tokens}</div></div>` : ""}
            </div>`
          : ""
      }

      <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;margin-top:10px">
        <div class="segmented">
          <button class="seg-btn ${subTab === "reader" ? "active" : ""}" data-subtab="reader">报告与原文联动</button>
          <button class="seg-btn ${subTab === "checks" ? "active" : ""}" data-subtab="checks">双层验收与风险对照</button>
          <button class="seg-btn ${subTab === "trace" ? "active" : ""}" data-subtab="trace">执行过程 & 审核记录</button>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap">
          ${canResume ? `<button class="btn btn-primary btn-sm" id="btn-resume-report">↻ 从断点继续执行</button>` : ""}
          ${ver?.report ? `<a class="btn btn-sm" href="${api.downloadReportUrl(state.scope, selected.turn_id, ver.id)}" download>⬇ 下载已验证报告</a>` : ""}
          ${ver ? `<button class="btn btn-sm" id="btn-recheck-report">重新验收</button>` : ""}
        </div>
      </div>
    </div>

    ${
      subTab === "reader"
        ? renderReaderSubtab(selected, ver, cachedContent, audit)
        : subTab === "checks"
        ? renderChecksSubtab(selected, ver, audit)
        : renderTraceSubtab(selected)
    }

    ${
      ver && vStatus === "needs_review"
        ? `
      <div class="review-bar">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:10px">
          <strong>人工终审确认</strong>
          ${contradicted ? `<span class="badge badge-danger">发现 ${contradicted} 条矛盾风险句，请先核对</span>` : `<span class="badge badge-ok">第一层硬验收全部通过</span>`}
        </div>
        <label style="display:flex;align-items:center;gap:8px;font-size:13px;cursor:pointer">
          <input type="checkbox" id="review-check-main" /> 我已核对报告结论与原文出处，确认满足任务要求
        </label>
        ${
          contradicted
            ? `<label style="display:flex;align-items:center;gap:8px;font-size:13px;color:var(--danger);font-weight:500;cursor:pointer">
                <input type="checkbox" id="review-check-risk" /> 我已逐条复核全部 ${contradicted} 条标红矛盾项并确认处理
              </label>`
            : ""
        }
        <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
          <input class="input" id="review-comment" style="flex:1;min-width:220px" placeholder="审核意见（退回修改时必填）" />
          <button class="btn btn-danger-soft" id="btn-reject-report">退回修改</button>
          <button class="btn btn-success" id="btn-approve-report">确认验收通过</button>
        </div>
      </div>`
        : ""
    }
  `;

  // 子 Tab 切换
  detail.querySelectorAll("[data-subtab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.reportSubTab = btn.dataset.subtab;
      actions.render();
    });
  });

  // 自动按需加载已验证报告正文
  if (subTab === "reader" && ver?.report && !cachedContent && !state.loadingReportIds?.[ver.id]) {
    actions.loadReportContent(selected.turn_id, ver.id);
  }

  // 点击报告里的引用徽章 [E1]/[R1] → 右侧抽屉高亮对应 SQLite 原文
  detail.querySelectorAll(".cite-pill").forEach((btn) => {
    btn.addEventListener("click", () => actions.openSourceInspector(selected.sources || [], btn.dataset.citation));
  });

  // 点击报告里高亮的语义风险句 → 右侧抽屉展示审稿理由 + 原文对照
  detail.querySelectorAll("[data-audit-idx]").forEach((span) => {
    span.addEventListener("click", () => {
      const item = audit?.audits?.[Number(span.dataset.auditIdx)];
      if (item) actions.openAuditInspector(item);
    });
  });

  detail.querySelector("#btn-resume-report")?.addEventListener("click", () => actions.resumeReport(selected.turn_id));
  detail.querySelector("#btn-recheck-report")?.addEventListener("click", () => actions.recheckReport(selected.turn_id, ver.id));
  detail.querySelector("#btn-run-semantic-audit")?.addEventListener("click", () => actions.runSemanticAudit(selected.turn_id, ver.id));

  detail.querySelector("#btn-approve-report")?.addEventListener("click", () => {
    const okMain = detail.querySelector("#review-check-main")?.checked;
    const okRisk = contradicted ? detail.querySelector("#review-check-risk")?.checked : true;
    const comment = detail.querySelector("#review-comment")?.value || "";
    if (!okMain || !okRisk) {
      actions.toast("请先勾选全部核对确认框", "error");
      return;
    }
    actions.reviewReport(selected.turn_id, ver.id, "approve", comment);
  });
  detail.querySelector("#btn-reject-report")?.addEventListener("click", () => {
    const comment = (detail.querySelector("#review-comment")?.value || "").trim();
    if (!comment) {
      actions.toast("退回修改时请填写原因", "error");
      return;
    }
    actions.reviewReport(selected.turn_id, ver.id, "reject", comment);
  });
}

function renderReaderSubtab(record, ver, cachedContent, audit) {
  if (!ver?.report) {
    return `<div class="card"><div class="empty-state"><h4>暂无已保存的交付报告</h4><p>${escapeHtml(ver?.message || "请查看双层验收明细或从断点继续执行。")}</p></div></div>`;
  }
  if (!cachedContent) {
    return `<div class="card"><div class="empty-state"><p>正在校验 SHA-256 并加载报告正文…</p></div></div>`;
  }
  if (cachedContent.error) {
    return `<div class="card"><div class="badge badge-danger">报告复核失败：${escapeHtml(cachedContent.error)}</div></div>`;
  }
  const riskAudits = audit?.status === "completed" ? audit.audits || [] : [];
  return `
    ${renderSemanticSection(audit, record, ver)}
    <div class="card">
      <div class="card-header">
        <div>
          <h3 class="card-title">${escapeHtml(cachedContent.filename)}</h3>
          <div class="stage-sub">SHA-256 已校验 · 点击正文中的 [E数字] / [R数字] 或高亮风险句，右侧抽屉立即定位原文</div>
        </div>
        <span class="badge badge-ok">${cachedContent.size_bytes} 字节</span>
      </div>
      <div class="md-prose">${renderMarkdown(cachedContent.body, { clickableCitations: true, riskAudits })}</div>
    </div>
  `;
}

function renderChecksSubtab(record, ver, audit) {
  const checks = ver?.checks || [];
  return `
    <div class="card">
      <div class="card-header">
        <h3 class="card-title">第一层确定性硬验收（代码校验）</h3>
        <span class="stage-sub">验收时间：${escapeHtml(ver?.checked_at || "-")}</span>
      </div>
      <div class="checks-grid">
        ${checks
          .map((c) => {
            const target = c.evidence?.title || c.evidence?.filename || c.code;
            const icon = c.status === "passed" ? "✓" : c.status === "needs_input" ? "!" : "✕";
            return `
              <div class="check-pill ${escapeHtml(c.status)}">
                <strong>${icon}</strong>
                <div>
                  <div style="font-weight:600">${escapeHtml(c.message)}</div>
                  <div class="stage-sub">${escapeHtml(String(target))}</div>
                </div>
              </div>`;
          })
          .join("")}
      </div>
    </div>
    ${renderSemanticSection(audit, record, ver)}
  `;
}

function renderTraceSubtab(record) {
  const rows = record.event_rows || [];
  const reviews = record.task_reviews || [];
  return `
    <div class="card">
      <div class="card-header"><h3 class="card-title">执行时间线（${rows.length} 步）</h3></div>
      ${
        rows.length
          ? `<table class="data-table">
              <thead><tr><th>#</th><th>耗时(s)</th><th>步数</th><th>阶段</th><th>说明</th></tr></thead>
              <tbody>
                ${rows.map((r) => `<tr><td>${r["序号"]}</td><td>${r["经过秒数"]}</td><td>${r["模型步数"]}</td><td><strong>${escapeHtml(r["阶段"])}</strong></td><td>${escapeHtml(r["说明"] || "")}</td></tr>`).join("")}
              </tbody>
            </table>`
          : `<div class="stage-sub">暂无执行事件记录。</div>`
      }
    </div>
    ${
      reviews.length
        ? `<div class="card">
            <div class="card-header"><h3 class="card-title">人工审核记录（${reviews.length}）</h3></div>
            ${reviews
              .map(
                (rev) => `<div style="padding:8px 0;border-bottom:1px solid var(--border);font-size:13px">
                  <span class="badge ${rev.action === "approve" ? "badge-ok" : "badge-danger"}">${rev.action === "approve" ? "批准通过" : "退回修改"}</span>
                  <span style="margin-left:8px">${escapeHtml(rev.comment || "无备注")}</span>
                  <span class="stage-sub" style="margin-left:8px">${escapeHtml(rev.reviewed_at || "")}</span>
                </div>`
              )
              .join("")}
          </div>`
        : ""
    }
  `;
}

function openCreateReportModal(ctx) {
  const { state, actions } = ctx;
  const docs = state.documents || [];
  if (!docs.length) {
    actions.toast("请先到“知识库”上传至少 1 份 TXT 或 Markdown 文档", "error");
    return;
  }
  const html = `
    <div class="form-field">
      <label class="form-label">选择分析资料（最多 20 份）</label>
      <div style="max-height:170px;overflow-y:auto;border:1px solid var(--border);border-radius:8px;padding:8px 10px;display:flex;flex-direction:column;gap:6px">
        ${docs
          .map(
            (d) => `
          <label style="display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:13px;cursor:pointer">
            <span><input type="checkbox" name="rpt-doc" value="${escapeHtml(d.id)}" /> ${escapeHtml(d.filename)}</span>
            <span class="stage-sub">版本 ${d.revision} · ${d.chunks} 块</span>
          </label>`
          )
          .join("")}
      </div>
    </div>
    <div class="form-field">
      <label class="form-label">分析要求</label>
      <textarea class="textarea" id="rpt-objective" rows="3" placeholder="例如：比较所选方案的架构差异、核心风险并给出落地建议。"></textarea>
    </div>
    <div class="form-row">
      <div class="form-field">
        <label class="form-label">必需章节（每行一个）</label>
        <textarea class="textarea" id="rpt-sections" rows="3">差异\n风险\n建议</textarea>
      </div>
      <div class="form-field">
        <label class="form-label">交付文件名与模式</label>
        <input class="input" id="rpt-filename" value="分析报告.md" />
        <select class="select-sm" id="rpt-mode" style="padding:7px 10px;margin-top:6px">
          <option value="auto">自动切换（超 2.4 万字自动 Map-Reduce）</option>
          <option value="map_reduce">强制 Map-Reduce 并发分片</option>
          <option value="single">单轮阅读（≤5 份且 ≤2.4 万字）</option>
        </select>
        <label style="display:flex;align-items:center;gap:7px;font-size:12.5px;margin-top:8px;cursor:pointer">
          <input type="checkbox" id="rpt-semantic" checked /> 启用第二层语义一致性核验
        </label>
      </div>
    </div>
    <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:6px">
      <button class="btn" id="rpt-cancel">取消</button>
      <button class="btn btn-primary" id="rpt-submit">生成并验收报告</button>
    </div>
  `;
  actions.openModal("新建报告任务", html, (modalEl) => {
    modalEl.querySelector("#rpt-cancel")?.addEventListener("click", () => actions.closeModal());
    modalEl.querySelector("#rpt-submit")?.addEventListener("click", () => {
      const docIds = [...modalEl.querySelectorAll('input[name="rpt-doc"]:checked')].map((el) => el.value);
      const objective = modalEl.querySelector("#rpt-objective").value.trim();
      const sections = modalEl.querySelector("#rpt-sections").value.split("\n").map((s) => s.trim()).filter(Boolean);
      const filename = modalEl.querySelector("#rpt-filename").value.trim();
      const execution_mode = modalEl.querySelector("#rpt-mode").value;
      const semantic_audit = modalEl.querySelector("#rpt-semantic").checked;
      if (!docIds.length) return actions.toast("请至少勾选 1 份资料", "error");
      if (!objective) return actions.toast("请填写分析要求", "error");
      if (!sections.length) return actions.toast("请至少填写 1 个必需章节", "error");
      actions.closeModal();
      actions.createReportTask({
        objective,
        documents: docIds.map((id) => ({ document_id: id, start_line: 1, end_line: null })),
        required_sections: sections,
        filename: filename || "分析报告.md",
        execution_mode,
        semantic_audit,
        stream: state.options.stream,
      });
    });
  });
}
