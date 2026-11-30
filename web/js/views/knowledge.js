/** 知识库管理视图：拖拽导入、文档清单、词法/向量/RRF 混合检索与向量同步 */
import { escapeHtml } from "../markdown.js";

export function renderKnowledgeView(container, ctx) {
  const { state, actions } = ctx;
  const docs = state.documents || [];
  const searchReport = state.docSearchReport;
  const searchMode = state.docSearchMode || state.options.rag_mode || "lexical";

  container.innerHTML = `
    <div class="stage-header">
      <div class="stage-title-group">
        <h2 class="stage-title">知识库</h2>
        <div class="stage-sub">支持 UTF-8 TXT / Markdown（单文件最多 5 MiB）· 按用户隔离并跨会话复用</div>
      </div>
      <div class="stage-controls">
        <button class="btn btn-sm" id="btn-sync-rag" ${searchMode === "lexical" ? "disabled" : ""} title="将本地文档分块同步到 Qdrant 向量索引">同步文档向量</button>
        <button class="btn btn-sm" id="btn-refresh-docs">刷新</button>
      </div>
    </div>

    <div class="stage-body" style="display:flex;flex-direction:column;gap:16px">
      <div class="dropzone" id="doc-dropzone">
        <div style="font-weight:600;margin-bottom:4px">拖拽 .md / .txt 文件到此处，或点击选择上传</div>
        <div class="stage-sub">同名同来源重复导入会自动去重；内容修改后自动替换旧分块并升级版本号</div>
        <input type="file" id="doc-file-input" accept=".txt,.md" multiple class="hidden" />
      </div>

      <div class="card">
        <div class="card-header">
          <h3 class="card-title">检索你的资料</h3>
          <div class="segmented">
            <button class="seg-btn ${searchMode === "lexical" ? "active" : ""}" data-rmode="lexical">关键词 FTS5</button>
            <button class="seg-btn ${searchMode === "vector" ? "active" : ""}" data-rmode="vector">语义向量</button>
            <button class="seg-btn ${searchMode === "hybrid" ? "active" : ""}" data-rmode="hybrid">RRF 组合</button>
          </div>
        </div>
        <div style="display:flex;gap:8px">
          <input class="input" id="doc-search-input" style="flex:1" value="${escapeHtml(state.docSearchQuery || "")}" placeholder="输入关键词或自然语言问题检索知识库…" />
          <button class="btn btn-primary" id="btn-doc-search">搜索</button>
        </div>
        ${
          searchReport
            ? `<div style="margin-top:14px;display:flex;flex-direction:column;gap:10px">
                ${Object.keys(searchReport.errors || {}).length ? `<span class="badge badge-warn">检索降级/失败：${escapeHtml(JSON.stringify(searchReport.errors))}</span>` : ""}
                ${searchReport.pending_jobs ? `<span class="badge badge-warn">尚有 ${searchReport.pending_jobs} 个分块待同步向量</span>` : ""}
                ${
                  (searchReport.hits || []).length
                    ? searchReport.hits
                        .map(
                          (h) => `
                      <div style="border:1px solid var(--border);border-radius:10px;padding:12px 14px;background:var(--bg-subtle)">
                        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px">
                          <strong>${escapeHtml(h.filename)} · 行 ${h.start_line}–${h.end_line}</strong>
                          <span class="badge badge-muted">${escapeHtml(h.retrieval_method)}</span>
                        </div>
                        ${h.heading ? `<div class="stage-sub" style="margin-bottom:4px">${escapeHtml(h.heading)}</div>` : ""}
                        <div class="quote-box" style="background:var(--bg-surface)">${escapeHtml(h.content)}</div>
                      </div>`
                        )
                        .join("")
                    : `<div class="stage-sub">知识库中未找到相关片段。</div>`
                }
              </div>`
            : ""
        }
      </div>

      <div class="card">
        <div class="card-header">
          <h3 class="card-title">已导入文档（${docs.length}）</h3>
          <span class="stage-sub">显示当前用户最近最多 100 份</span>
        </div>
        ${
          docs.length
            ? `<table class="data-table">
                <thead><tr><th>文件名</th><th>版本</th><th>分块数</th><th>来源</th><th style="width:90px">操作</th></tr></thead>
                <tbody>
                  ${docs
                    .map(
                      (d) => `
                    <tr>
                      <td><strong>${escapeHtml(d.filename)}</strong></td>
                      <td><span class="badge badge-muted">v${d.revision}</span></td>
                      <td>${d.chunks}</td>
                      <td class="stage-sub">${escapeHtml(d.source)}</td>
                      <td><button class="btn btn-ghost btn-sm" style="color:var(--danger)" data-del-doc="${escapeHtml(d.id)}">删除</button></td>
                    </tr>`
                    )
                    .join("")}
                </tbody>
              </table>`
            : `<div class="empty-state"><h4>尚未导入任何文档</h4><p>拖拽或上传 TXT / Markdown 文档后即可用于对话检索和长文档报告任务。</p></div>`
        }
      </div>
    </div>
  `;

  const dropzone = container.querySelector("#doc-dropzone");
  const fileInput = container.querySelector("#doc-file-input");
  dropzone?.addEventListener("click", () => fileInput?.click());
  dropzone?.addEventListener("dragover", (e) => { e.preventDefault(); dropzone.classList.add("dragover"); });
  dropzone?.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
  dropzone?.addEventListener("drop", (e) => {
    e.preventDefault();
    dropzone.classList.remove("dragover");
    if (e.dataTransfer?.files?.length) actions.uploadDocuments(e.dataTransfer.files);
  });
  fileInput?.addEventListener("change", () => {
    if (fileInput.files?.length) actions.uploadDocuments(fileInput.files);
  });

  container.querySelectorAll("[data-rmode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.docSearchMode = btn.dataset.rmode;
      actions.render();
    });
  });
  const doSearch = () => {
    const q = container.querySelector("#doc-search-input")?.value.trim();
    if (!q) return actions.toast("请输入搜索关键词", "error");
    actions.searchDocuments(q, state.docSearchMode || "lexical");
  };
  container.querySelector("#btn-doc-search")?.addEventListener("click", doSearch);
  container.querySelector("#doc-search-input")?.addEventListener("keydown", (e) => { if (e.key === "Enter") doSearch(); });
  container.querySelector("#btn-sync-rag")?.addEventListener("click", () => actions.syncDocuments());
  container.querySelector("#btn-refresh-docs")?.addEventListener("click", () => actions.refreshDocuments());
  container.querySelectorAll("[data-del-doc]").forEach((btn) => {
    btn.addEventListener("click", () => actions.deleteDocument(btn.dataset.delDoc));
  });
}
