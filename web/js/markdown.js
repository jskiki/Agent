/** 零依赖安全 Markdown 渲染器：防 XSS、支持代码块/表格/引用与可点击 [E1]/[R1]/[W1] 引用徽章 + 风险句高亮 */

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function renderInline(text, { clickableCitations = true, riskAudits = [] } = {}) {
  let html = escapeHtml(text);
  const tokens = [];
  const stash = (fragment) => {
    const id = `\u0000TOK${tokens.length}\u0000`;
    tokens.push(fragment);
    return id;
  };

  // 先保护行内代码，防止内部的 * 或 [E1] 被误替换
  html = html.replace(/`([^`\n]+)`/g, (_, code) => stash(`<code>${code}</code>`));

  // 高亮语义核验风险句：开闭标签用占位符保护，避免 title 中的 [E1] 或 * 被后续正则污染
  for (let idx = 0; idx < riskAudits.length; idx++) {
    const item = riskAudits[idx];
    if (!item || item.verdict === "supported") continue;
    const escapedClaim = escapeHtml(item.claim_text);
    if (!escapedClaim || !html.includes(escapedClaim)) continue;
    const cls =
      item.verdict === "contradicted"
        ? "claim-hl-contradicted"
        : item.verdict === "uncited_claim"
        ? "claim-hl-uncited"
        : "claim-hl-unsupported";
    const openTok = stash(`<span class="${cls}" data-audit-idx="${idx}" title="${escapeHtml(item.reason)}">`);
    const closeTok = stash("</span>");
    html = html.replace(escapedClaim, `${openTok}${escapedClaim}${closeTok}`);
  }

  // 粗体 / 斜体
  html = html.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  html = html.replace(/(?<!\*)\*([^*\n]+)\*(?!\*)/g, "<em>$1</em>");
  // 可点击引用编号 [E1] / [R1] / [W1]
  if (clickableCitations) {
    html = html.replace(
      /(\[(?:E|R|W)[1-9][0-9]*\])/g,
      `<button type="button" class="cite-pill" data-citation="$1">$1</button>`
    );
  }
  return html.replace(/\u0000TOK(\d+)\u0000/g, (_, idx) => tokens[Number(idx)] ?? "");
}

export function renderMarkdown(md, options = {}) {
  const lines = String(md ?? "").replace(/\r\n/g, "\n").split("\n");
  const out = [];
  let inFence = false;
  let fenceLang = "";
  let fenceBuf = [];
  let listType = null; // "ul" | "ol"
  let tableRows = [];

  const flushList = () => {
    if (listType) {
      out.push(`</${listType}>`);
      listType = null;
    }
  };
  const flushTable = () => {
    if (!tableRows.length) return;
    const header = tableRows[0];
    const body = tableRows.slice(1).filter((row) => !row.every((c) => /^:?-+:?$/.test(c.trim())));
    out.push("<table><thead><tr>" + header.map((c) => `<th>${renderInline(c.trim(), options)}</th>`).join("") + "</tr></thead><tbody>");
    for (const r of body) {
      out.push("<tr>" + r.map((c) => `<td>${renderInline(c.trim(), options)}</td>`).join("") + "</tr>");
    }
    out.push("</tbody></table>");
    tableRows = [];
  };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const fenceMatch = line.match(/^ {0,3}(?:```|~~~)\s*([A-Za-z0-9_-]*)\s*$/);
    if (fenceMatch) {
      flushList();
      flushTable();
      if (!inFence) {
        inFence = true;
        fenceLang = fenceMatch[1] || "";
        fenceBuf = [];
      } else {
        out.push(`<pre><code class="lang-${escapeHtml(fenceLang)}">${escapeHtml(fenceBuf.join("\n"))}</code></pre>`);
        inFence = false;
      }
      continue;
    }
    if (inFence) {
      fenceBuf.push(line);
      continue;
    }

    const trimmed = line.trim();
    if (!trimmed) {
      flushList();
      flushTable();
      continue;
    }

    // Markdown 表格
    if (trimmed.startsWith("|") && trimmed.endsWith("|") && trimmed.includes("|")) {
      flushList();
      const cells = trimmed.slice(1, -1).split("|");
      tableRows.push(cells);
      continue;
    }
    flushTable();

    // 标题
    const hMatch = line.match(/^ {0,3}(#{1,4})\s+(.+?)\s*#*$/);
    if (hMatch) {
      flushList();
      const lvl = hMatch[1].length;
      out.push(`<h${lvl}>${renderInline(hMatch[2], options)}</h${lvl}>`);
      continue;
    }

    // 引用块
    if (trimmed.startsWith("> ")) {
      flushList();
      out.push(`<blockquote>${renderInline(trimmed.slice(2), options)}</blockquote>`);
      continue;
    }

    // 无序列表
    const ulMatch = line.match(/^ {0,3}[-*+]\s+(.+)$/);
    if (ulMatch) {
      if (listType !== "ul") {
        flushList();
        listType = "ul";
        out.push("<ul>");
      }
      out.push(`<li>${renderInline(ulMatch[1], options)}</li>`);
      continue;
    }

    // 有序列表
    const olMatch = line.match(/^ {0,3}\d+\.\s+(.+)$/);
    if (olMatch) {
      if (listType !== "ol") {
        flushList();
        listType = "ol";
        out.push("<ol>");
      }
      out.push(`<li>${renderInline(olMatch[1], options)}</li>`);
      continue;
    }

    flushList();
    out.push(`<p>${renderInline(trimmed, options)}</p>`);
  }

  if (inFence) {
    out.push(`<pre><code>${escapeHtml(fenceBuf.join("\n"))}</code></pre>`);
  }
  flushList();
  flushTable();
  return out.join("\n");
}
