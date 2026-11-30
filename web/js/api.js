/** FastAPI REST + SSE 客户端封装 */

function buildQuery(params) {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params || {})) {
    if (v !== undefined && v !== null && v !== "") sp.set(k, String(v));
  }
  const s = sp.toString();
  return s ? `?${s}` : "";
}

async function request(path, { method = "GET", params, body, isForm = false } = {}) {
  const url = path + buildQuery(params);
  const init = { method, headers: {} };
  if (body !== undefined) {
    if (isForm) {
      init.body = body;
    } else {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
  }
  const res = await fetch(url, init);
  if (!res.ok) {
    let detail = `请求失败 (${res.status})`;
    try {
      const data = await res.json();
      if (data && data.detail) detail = typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail);
    } catch {}
    throw new Error(detail);
  }
  return res.json();
}

export const api = {
  health: () => request("/api/health"),

  listSessions: (scope) => request("/api/sessions", { params: { user_id: scope.user_id, db_path: scope.db_path } }),
  createSession: (scope, session_id = null) =>
    request("/api/sessions", { method: "POST", body: { user_id: scope.user_id, session_id, db_path: scope.db_path } }),
  getSession: (scope) =>
    request(`/api/sessions/${encodeURIComponent(scope.session_id)}`, {
      params: { user_id: scope.user_id, db_path: scope.db_path },
    }),
  clearSession: (scope) =>
    request(`/api/sessions/${encodeURIComponent(scope.session_id)}/clear`, {
      method: "POST",
      params: { user_id: scope.user_id, db_path: scope.db_path },
    }),

  startChat: (scope, payload) =>
    request(`/api/sessions/${encodeURIComponent(scope.session_id)}/chat`, {
      method: "POST",
      params: { user_id: scope.user_id, db_path: scope.db_path },
      body: payload,
    }),
  cancelRun: (turnId) => request(`/api/runs/${encodeURIComponent(turnId)}/cancel`, { method: "POST" }),

  startReportTask: (scope, payload) =>
    request(`/api/sessions/${encodeURIComponent(scope.session_id)}/report-tasks`, {
      method: "POST",
      params: { user_id: scope.user_id, db_path: scope.db_path },
      body: payload,
    }),
  resumeReportTask: (scope, turnId, stream = true) =>
    request(`/api/sessions/${encodeURIComponent(scope.session_id)}/report-tasks/${encodeURIComponent(turnId)}/resume`, {
      method: "POST",
      params: { user_id: scope.user_id, db_path: scope.db_path },
      body: { stream },
    }),
  runSemanticAudit: (scope, turnId, expectedId) =>
    request(`/api/sessions/${encodeURIComponent(scope.session_id)}/report-tasks/${encodeURIComponent(turnId)}/semantic-audit`, {
      method: "POST",
      params: { user_id: scope.user_id, db_path: scope.db_path },
      body: { expected_id: expectedId },
    }),
  reviewReportTask: (scope, turnId, payload) =>
    request(`/api/sessions/${encodeURIComponent(scope.session_id)}/report-tasks/${encodeURIComponent(turnId)}/review`, {
      method: "POST",
      params: { user_id: scope.user_id, db_path: scope.db_path },
      body: payload,
    }),
  recheckReportTask: (scope, turnId, expectedId) =>
    request(`/api/sessions/${encodeURIComponent(scope.session_id)}/report-tasks/${encodeURIComponent(turnId)}/recheck`, {
      method: "POST",
      params: { user_id: scope.user_id, db_path: scope.db_path },
      body: { expected_id: expectedId },
    }),
  getReportContent: (scope, turnId, expectedId) =>
    request(`/api/sessions/${encodeURIComponent(scope.session_id)}/report-tasks/${encodeURIComponent(turnId)}/content`, {
      params: { user_id: scope.user_id, db_path: scope.db_path, expected_id: expectedId },
    }),
  downloadReportUrl: (scope, turnId, expectedId) =>
    `/api/sessions/${encodeURIComponent(scope.session_id)}/report-tasks/${encodeURIComponent(turnId)}/download` +
    buildQuery({ user_id: scope.user_id, db_path: scope.db_path, expected_id: expectedId }),

  listDocuments: (scope) =>
    request("/api/documents", { params: { user_id: scope.user_id, session_id: scope.session_id, db_path: scope.db_path } }),
  uploadDocuments: (scope, files) => {
    const fd = new FormData();
    for (const f of files) fd.append("files", f);
    return request("/api/documents/upload", {
      method: "POST",
      params: { user_id: scope.user_id, session_id: scope.session_id, db_path: scope.db_path },
      body: fd,
      isForm: true,
    });
  },
  deleteDocument: (scope, docId) =>
    request(`/api/documents/${encodeURIComponent(docId)}`, {
      method: "DELETE",
      params: { user_id: scope.user_id, session_id: scope.session_id, db_path: scope.db_path },
    }),
  searchDocuments: (scope, query, mode) =>
    request("/api/documents/search", {
      method: "POST",
      params: { user_id: scope.user_id, session_id: scope.session_id, db_path: scope.db_path },
      body: { query, mode },
    }),
  syncDocuments: (scope) =>
    request("/api/documents/sync", {
      method: "POST",
      params: { user_id: scope.user_id, session_id: scope.session_id, db_path: scope.db_path },
    }),

  inspectMemory: (scope, { limit = 30, current_session_only = false } = {}) =>
    request("/api/memory", {
      params: { user_id: scope.user_id, session_id: scope.session_id, db_path: scope.db_path, limit, current_session_only },
    }),
  searchMemory: (scope, payload) =>
    request("/api/memory/search", {
      method: "POST",
      params: { user_id: scope.user_id, session_id: scope.session_id, db_path: scope.db_path },
      body: payload,
    }),
  updateMemory: (scope, memoryType, memoryId, payload) =>
    request(`/api/memory/${encodeURIComponent(memoryType)}/${encodeURIComponent(memoryId)}`, {
      method: "PATCH",
      params: { user_id: scope.user_id, session_id: scope.session_id, db_path: scope.db_path },
      body: payload,
    }),
  deleteMemory: (scope, memoryType, memoryId, purgeHistory = false) =>
    request(`/api/memory/${encodeURIComponent(memoryType)}/${encodeURIComponent(memoryId)}`, {
      method: "DELETE",
      params: { user_id: scope.user_id, session_id: scope.session_id, db_path: scope.db_path, purge_history: purgeHistory },
    }),
  memoryHistory: (scope, memoryId) =>
    request(`/api/memory/semantic/${encodeURIComponent(memoryId)}/history`, {
      params: { user_id: scope.user_id, session_id: scope.session_id, db_path: scope.db_path },
    }),
  reviewCandidate: (scope, candidateId, payload) =>
    request(`/api/memory/candidates/${encodeURIComponent(candidateId)}/review`, {
      method: "POST",
      params: { user_id: scope.user_id, session_id: scope.session_id, db_path: scope.db_path },
      body: payload,
    }),
  syncMemoryIndexes: (scope, options) =>
    request("/api/memory/sync", {
      method: "POST",
      params: { user_id: scope.user_id, session_id: scope.session_id, db_path: scope.db_path },
      body: { options },
    }),
};

/** 订阅 SSE 实时事件流，自动解析 run_event / text_delta / run_done */
export function subscribeRun(turnId, handlers = {}) {
  const es = new EventSource(`/api/runs/${encodeURIComponent(turnId)}/stream`);
  let closed = false;

  es.addEventListener("run_event", (e) => {
    try { handlers.onEvent?.(JSON.parse(e.data)); } catch {}
  });
  es.addEventListener("text_delta", (e) => {
    try { handlers.onText?.(JSON.parse(e.data).delta || ""); } catch {}
  });
  es.addEventListener("run_done", (e) => {
    closed = true;
    es.close();
    try { handlers.onDone?.(JSON.parse(e.data)); } catch {}
  });
  es.onerror = () => {
    if (!closed && es.readyState === EventSource.CLOSED) {
      handlers.onError?.();
    }
  };
  return () => {
    closed = true;
    es.close();
  };
}
