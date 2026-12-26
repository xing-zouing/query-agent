(() => {
  "use strict";

  const API = "/api";
  const MAX_MESSAGES = 20;
  const MAX_ROWS_IN_STORAGE = 50;
  const MAX_ROWS_IN_TABLE = 50;

  const INTENT_LABELS = {
    data_query: "数据查询",
    knowledge_qa: "知识问答",
    data_update: "数据更新",
    chitchat: "闲聊",
    clarify: "需要澄清",
  };
  const INTENT_CLASS = {
    data_query: "intent-data",
    knowledge_qa: "intent-knowledge",
    data_update: "intent-write",
    chitchat: "intent-chitchat",
    clarify: "intent-clarify",
  };
  const TOKEN_KEY = "aisql.token";
  const CONVOS_KEY = "aisql.convos";
  const CATEGORY_LABELS = {
    sales: "销售",
    customer: "客户",
    product: "产品",
    finance: "财务",
    hr: "人力",
    general: "综合",
  };
  const FALLBACK_EXAMPLES = [
    "统计 2025 年各大区的销售额并排序",
    "最近 12 个月每月的销售额趋势",
    "销售额 Top 10 的产品有哪些？",
    "公司的退款政策是什么？",
    "GMV 的定义是什么？",
  ];

  const $ = (selector, root = document) => root.querySelector(selector);

  const state = {
    sessionId: loadSessionId(),
    userId: loadUserId(),
    token: loadToken(),
    authUser: null,
    messages: [],
    convos: [],
    meta: null,
    health: null,
    busy: false,
  };
  state.messages = loadMessages(state.sessionId);
  state.convos = loadConvos();

  // ------------------------------------------------------------ helpers
  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[ch]));
  }

  function formatText(text) {
    let html = escapeHtml(text || "");
    html = html.replace(/^#{1,6}\s+(.+)$/gm, "<strong>$1</strong>");
    html = html.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
    html = html.replace(/`([^`\n]+)`/g, "<code>$1</code>");
    html = html.replace(/\[(\d{1,2})\]/g, '<span class="cite-ref">[$1]</span>');
    html = html.replace(/^[·•]\s?(.*)$/gm, "• $1");
    html = html.replace(/\n/g, "<br>");
    return html;
  }

  function formatCompact(value) {
    const num = Number(value) || 0;
    if (Math.abs(num) >= 1_000_000) return `${(num / 1_000_000).toFixed(1)}M`;
    if (Math.abs(num) >= 1_000) return `${(num / 1_000).toFixed(1)}k`;
    return String(Math.round(num));
  }

  function formatPercent(value) {
    const num = Number(value);
    if (!Number.isFinite(num)) return "—";
    return `${Math.round(num * 100)}%`;
  }

  function formatNumber(value) {
    const num = Number(value);
    if (!Number.isFinite(num)) return String(value);
    return num.toLocaleString("zh-CN", { maximumFractionDigits: 2 });
  }

  function truncate(value, length = 220) {
    const text = String(value ?? "");
    return text.length > length ? `${text.slice(0, length)}…` : text;
  }

  function sanitizeUser(value) {
    return String(value || "").replace(/[^\p{L}\p{N}_.\-@]/gu, "").slice(0, 32);
  }

  function newSessionId() {
    if (window.crypto?.randomUUID) {
      return `s_${window.crypto.randomUUID().replace(/-/g, "").slice(0, 16)}`;
    }
    return `s_${Math.random().toString(36).slice(2, 12)}${Date.now().toString(36).slice(-4)}`;
  }

  function loadSessionId() {
    try {
      const stored = localStorage.getItem("aisql.session");
      if (stored && /^s_[\w-]{6,40}$/.test(stored)) return stored;
    } catch (_) { /* ignore */ }
    const id = newSessionId();
    try { localStorage.setItem("aisql.session", id); } catch (_) { /* ignore */ }
    return id;
  }

  function loadUserId() {
    try {
      const stored = sanitizeUser(localStorage.getItem("aisql.user"));
      if (stored) return stored;
    } catch (_) { /* ignore */ }
    const anonymous = `anon_${Math.random().toString(36).slice(2, 10)}`;
    try { localStorage.setItem("aisql.user", anonymous); } catch (_) { /* ignore */ }
    return anonymous;
  }

  function loadToken() {
    try {
      return localStorage.getItem(TOKEN_KEY) || "";
    } catch (_) {
      return "";
    }
  }

  function saveToken(token) {
    state.token = token || "";
    try {
      if (token) localStorage.setItem(TOKEN_KEY, token);
      else localStorage.removeItem(TOKEN_KEY);
    } catch (_) { /* ignore */ }
  }

  function authHeaders(extra = {}) {
    const headers = { "X-User-ID": state.userId, ...extra };
    if (state.token) headers.Authorization = `Bearer ${state.token}`;
    return headers;
  }

  function loadMessages(sessionId) {
    try {
      const raw = JSON.parse(localStorage.getItem(`aisql.chat.${sessionId}`) || "[]");
      if (!Array.isArray(raw)) return [];
      return raw
        .filter((m) => {
          if (!m || !["user", "assistant", "error"].includes(m.role)) return false;
          return m.role !== "assistant" || Boolean(m.result);
        })
        .slice(-MAX_MESSAGES);
    } catch (_) {
      return [];
    }
  }

  function persistMessages() {
    try {
      const payload = state.messages.slice(-MAX_MESSAGES).map((message) => {
        if (message.role === "assistant" && message.result) {
          return {
            role: "assistant",
            result: {
              ...message.result,
              rows: (message.result.rows || []).slice(0, MAX_ROWS_IN_STORAGE),
            },
          };
        }
        return message;
      });
      localStorage.setItem(`aisql.chat.${state.sessionId}`, JSON.stringify(payload));
    } catch (_) { /* storage may be full/unavailable */ }
    upsertConvo(state.sessionId, state.messages);
  }

  // ------------------------------------------------------------ conversations
  function loadConvos() {
    try {
      const raw = JSON.parse(localStorage.getItem(CONVOS_KEY) || "[]");
      if (!Array.isArray(raw)) return [];
      return raw
        .filter((item) => item && typeof item.id === "string")
        .filter((item) => localStorage.getItem(`aisql.chat.${item.id}`) !== null)
        .map((item) => ({
          id: item.id,
          title: item.title || "未命名对话",
          updated_at: Number(item.updated_at) || 0,
          count: Number(item.count) || 0,
        }))
        .sort((a, b) => b.updated_at - a.updated_at);
    } catch (_) {
      return [];
    }
  }

  function saveConvos(convos) {
    try {
      localStorage.setItem(CONVOS_KEY, JSON.stringify(convos));
    } catch (_) { /* ignore */ }
  }

  function upsertConvo(sessionId, messages) {
    const firstUser = (messages || []).find(
      (message) => message.role === "user" && message.text
    );
    if (!firstUser) return;
    const title = String(firstUser.text).replace(/\s+/g, " ").trim().slice(0, 28);
    const item = {
      id: sessionId,
      title: title || "未命名对话",
      updated_at: Date.now(),
      count: messages.length,
    };
    state.convos = [item, ...state.convos.filter((convo) => convo.id !== sessionId)];
    saveConvos(state.convos);
    renderConvos();
  }

  function formatConvoTime(timestamp) {
    if (!timestamp) return "";
    const date = new Date(timestamp);
    const now = new Date();
    if (date.toDateString() === now.toDateString()) {
      return date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
    }
    return `${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
  }

  function renderConvoList(container, emptyText) {
    if (!container) return;
    container.innerHTML = "";
    if (!state.convos.length) {
      container.appendChild(el("p", "muted small", emptyText));
      return;
    }
    state.convos.forEach((convo) => {
      const item = el("div", `conv-item${convo.id === state.sessionId ? " active" : ""}`);
      item.appendChild(el("span", "conv-title", convo.title));
      item.appendChild(
        el("span", "conv-meta", `${formatConvoTime(convo.updated_at)} · ${convo.count || 0} 条`)
      );
      const remove = el("button", "conv-delete", "×");
      remove.type = "button";
      remove.title = "删除对话";
      remove.setAttribute("aria-label", "删除对话");
      remove.addEventListener("click", (event) => {
        event.stopPropagation();
        deleteConversation(convo.id);
      });
      item.appendChild(remove);
      item.addEventListener("click", () => switchConversation(convo.id));
      container.appendChild(item);
    });
  }

  function renderConvos() {
    renderConvoList($("#convList"), "暂无对话");
    renderConvoList($("#historyList"), "暂无历史对话");
  }

  function switchConversation(sessionId) {
    if (state.busy || sessionId === state.sessionId) {
      closeHistoryModal();
      return;
    }
    state.sessionId = sessionId;
    try { localStorage.setItem("aisql.session", sessionId); } catch (_) { /* ignore */ }
    state.messages = loadMessages(sessionId);
    renderChat();
    renderConvos();
    closeHistoryModal();
    $("#input").focus();
  }

  async function deleteConversation(sessionId) {
    if (state.busy) return;
    if (!window.confirm("确定删除这个对话吗？删除后无法恢复。")) return;
    try {
      await fetchJSON(`${API}/sessions/${encodeURIComponent(sessionId)}`, {
        method: "DELETE",
        headers: authHeaders(),
      });
    } catch (_) { /* 本地删除仍然继续 */ }
    try {
      localStorage.removeItem(`aisql.chat.${sessionId}`);
    } catch (_) { /* ignore */ }
    state.convos = state.convos.filter((convo) => convo.id !== sessionId);
    saveConvos(state.convos);
    if (sessionId === state.sessionId) {
      startNewSession();
    } else {
      renderConvos();
    }
  }

  function openHistoryModal() {
    renderConvos();
    $("#historyModal")?.classList.remove("hidden");
  }

  function closeHistoryModal() {
    $("#historyModal")?.classList.add("hidden");
  }

  function scrollToBottom(smooth = true) {
    const chat = $("#chat");
    if (!chat) return;
    requestAnimationFrame(() => {
      chat.scrollTo({ top: chat.scrollHeight, behavior: smooth ? "smooth" : "auto" });
    });
  }

  function errorText(data, status) {
    if (data?.error?.message) return data.error.message;
    if (data?.detail) {
      return typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail);
    }
    return `请求失败（HTTP ${status}）`;
  }

  async function fetchJSON(path, options = {}) {
    const response = await fetch(path, options);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(errorText(data, response.status));
    return data;
  }

  async function copyText(text, button) {
    const previous = button.textContent;
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        const area = document.createElement("textarea");
        area.value = text;
        area.style.position = "fixed";
        area.style.opacity = "0";
        document.body.appendChild(area);
        area.select();
        document.execCommand("copy");
        area.remove();
      }
      button.textContent = "已复制";
    } catch (_) {
      button.textContent = "复制失败";
    }
    setTimeout(() => { button.textContent = previous; }, 1400);
  }

  function makeCopyButton(text, label = "复制") {
    const button = el("button", "mini-btn", label);
    button.type = "button";
    button.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      copyText(text, button);
    });
    return button;
  }

  function badge(text, className) {
    return el("span", `badge ${className || ""}`.trim(), text);
  }

  // ------------------------------------------------------------ rendering
  function avatar(text, kind) {
    const node = el("div", "avatar", text);
    node.setAttribute("aria-hidden", "true");
    return node;
  }

  function buildUserMessage(text) {
    const article = el("article", "msg user");
    const bubble = el("div", "bubble");
    const answer = el("div", "answer");
    answer.innerHTML = formatText(text);
    bubble.appendChild(answer);
    article.appendChild(bubble);
    article.appendChild(avatar("我", "user"));
    return article;
  }

  function buildErrorMessage(text) {
    const article = el("article", "msg assistant");
    article.appendChild(avatar("AI"));
    const bubble = el("div", "bubble");
    bubble.appendChild(badge("请求失败", "error"));
    const callout = el("div", "error-callout", text);
    bubble.appendChild(callout);
    article.appendChild(bubble);
    return article;
  }

  function buildAssistantMessage(result) {
    const article = el("article", "msg assistant");
    article.appendChild(avatar("AI"));
    const bubble = el("div", "bubble");

    const intent = result.intent || {};
    const intentKey = intent.intent || "data_query";
    const intentLabel = INTENT_LABELS[intentKey] || "智能问答";
    const categoryLabel = CATEGORY_LABELS[intent.category] || "";
    const cache = result.cache || {};

    const head = el("div", "msg-head");
    head.appendChild(badge(intentLabel, INTENT_CLASS[intentKey] || "intent-data"));

    const template = result.template;
    if (template) {
      const params = template.params ? Object.entries(template.params) : [];
      const paramText = params.slice(0, 3).map(([key, value]) => `${key}=${value}`).join(", ");
      const templateBadge = badge(
        `模板 · ${template.title || template.name}${paramText ? ` · ${paramText}` : ""}`,
        "template",
      );
      templateBadge.title = JSON.stringify(template.params || {});
      head.appendChild(templateBadge);
    }

    if (cache.hit) {
      const similarity = cache.similarity ? ` · 相似度 ${Math.round(cache.similarity * 100)}%` : "";
      const saved = cache.saved_tokens ? ` · 节省 ${formatNumber(cache.saved_tokens)} tokens` : "";
      head.appendChild(badge(`语义缓存命中${similarity}${saved}`, "cache-hit"));
    } else if (cache.stored) {
      head.appendChild(badge("结果已写入缓存", "cache-store"));
    }
    if (result.error) head.appendChild(badge("执行异常", "error"));
    if (result.usage?.total_tokens) {
      head.appendChild(badge(`${formatNumber(result.usage.total_tokens)} tokens`, ""));
    }

    const metaParts = [];
    if (categoryLabel) metaParts.push(categoryLabel);
    if (result.elapsed_ms) metaParts.push(`${formatNumber(result.elapsed_ms)} ms`);
    metaParts.push(MODE_LABELS[result.llm_mode] || "AISQL");
    head.appendChild(el("span", "msg-meta", metaParts.join(" · ")));
    bubble.appendChild(head);

    const answer = el("div", "answer");
    answer.innerHTML = formatText(result.answer || "（没有返回内容）");
    bubble.appendChild(answer);

    if (result.error) {
      bubble.appendChild(el("div", "error-callout", result.error));
    }

    if (result.write_proposal) {
      bubble.appendChild(buildWriteProposalCard(result.write_proposal, result));
    } else if (intentKey === "data_update" && !result.write_confirmed) {
      const hint = el("div", "write-hint");
      hint.appendChild(el("span", null, "数据更新需要登录 editor / admin 内部账号。"));
      const login = el("button", "ghost", "登录后重试");
      login.type = "button";
      login.addEventListener("click", openLoginModal);
      hint.appendChild(login);
      bubble.appendChild(hint);
    }

    if (Array.isArray(result.rows) && result.columns?.length && result.rows.length > 0) {
      bubble.appendChild(buildResultTable(result));
    } else if (result.sql && result.row_count === 0) {
      bubble.appendChild(el("p", "muted small", "查询执行成功，但没有匹配的数据。"));
    }

    if (result.sql) bubble.appendChild(buildSQLBlock(result.sql));
    if (result.citations?.length) bubble.appendChild(buildCitations(result.citations));
    if (result.analysis) {
      const analysisNode = buildAnalysis(result.analysis);
      if (analysisNode) bubble.appendChild(analysisNode);
    }
    if (result.trace?.length) bubble.appendChild(buildTrace(result.trace));

    article.appendChild(bubble);
    return article;
  }

  function csvCell(value) {
    let text = value === null || value === undefined ? "" : String(value);
    // 防止 Excel 把单元格当公式执行
    if (/^[=+\-@]/.test(text)) text = `'${text}`;
    return `"${text.replace(/"/g, '""')}"`;
  }

  function downloadCsv(columns, rows, filename) {
    const lines = [columns.map(csvCell).join(",")];
    rows.forEach((row) => lines.push(row.map(csvCell).join(",")));
    const blob = new Blob([`﻿${lines.join("\r\n")}`], {
      type: "text/csv;charset=utf-8;",
    });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function buildResultTable(result) {
    const rows = result.rows || [];
    const columns = result.columns || [];
    const wrap = el("div");

    const head = el("div", "result-head");
    const info = el("div", "result-head-info");
    info.appendChild(el("strong", null, "查询结果"));
    const shown = Math.min(rows.length, MAX_ROWS_IN_TABLE);
    const parts = [`共 ${formatNumber(result.row_count ?? rows.length)} 行`];
    if (rows.length > MAX_ROWS_IN_TABLE) parts.push(`展示前 ${shown} 行`);
    if (result.truncated) parts.push("已截断");
    info.appendChild(el("span", null, parts.join(" · ")));
    head.appendChild(info);
    const actions = el("div", "result-actions");
    const exportButton = el("button", "mini-btn", "导出 CSV");
    exportButton.type = "button";
    exportButton.addEventListener("click", () => {
      downloadCsv(
        columns,
        rows,
        `aisql-result-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-")}.csv`,
      );
    });
    actions.appendChild(exportButton);
    head.appendChild(actions);
    wrap.appendChild(head);

    const tableWrap = el("div", "table-wrap");
    const table = el("table");
    const thead = el("thead");
    const headRow = el("tr");
    columns.forEach((column) => {
      const th = el("th", null, column);
      th.title = column;
      headRow.appendChild(th);
    });
    thead.appendChild(headRow);
    table.appendChild(thead);

    const tbody = el("tbody");
    rows.slice(0, MAX_ROWS_IN_TABLE).forEach((row) => {
      const tr = el("tr");
      columns.forEach((_, index) => {
        const value = row[index];
        const td = el("td");
        if (value === null || value === undefined) {
          td.textContent = "—";
          td.className = "null";
        } else if (typeof value === "number") {
          td.textContent = formatNumber(value);
          td.className = "num";
        } else if (typeof value === "boolean") {
          td.textContent = value ? "是" : "否";
        } else {
          const text = String(value).replace(/\s+/g, " ").trim();
          td.textContent = truncate(text, 120);
          td.title = text;
        }
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    tableWrap.appendChild(table);
    wrap.appendChild(tableWrap);
    return wrap;
  }

  function buildSQLBlock(sql) {
    const details = el("details", "block");
    const summary = el("summary");
    summary.appendChild(document.createTextNode("查看 SQL"));
    summary.appendChild(el("span", "block-tag", "只读 · 自动 LIMIT"));
    details.appendChild(summary);

    const pre = el("pre", null, sql);
    details.appendChild(pre);

    const actions = el("div", "sql-actions");
    actions.appendChild(makeCopyButton(sql, "复制 SQL"));
    details.appendChild(actions);
    return details;
  }

  function buildCitations(citations) {
    const details = el("details", "block");
    details.open = true;
    const summary = el("summary");
    summary.appendChild(document.createTextNode("引用来源"));
    summary.appendChild(el("span", "block-tag", `${citations.length} 条`));
    details.appendChild(summary);

    const body = el("div", "citations");
    citations.forEach((citation, index) => {
      const item = el("div", "citation");
      item.appendChild(el("div", "citation-index", citation.index || index + 1));
      const main = el("div", "citation-main");
      const titleRow = el("div");
      titleRow.appendChild(el("span", "citation-title", citation.title || "知识库文档"));
      titleRow.appendChild(el("span", "citation-source", citation.source || ""));
      main.appendChild(titleRow);
      if (citation.snippet) {
        main.appendChild(el("div", "citation-snippet", citation.snippet));
      }
      item.appendChild(main);
      const score = typeof citation.score === "number"
        ? `${Math.round(citation.score * 100)}%`
        : "—";
      item.appendChild(el("div", "citation-score", score));
      body.appendChild(item);
    });
    details.appendChild(body);
    return details;
  }

  function buildAnalysis(analysis) {
    const issues = analysis.issues || [];
    const indexes = analysis.index_suggestions || [];
    const rewrites = analysis.rewrite_suggestions || [];
    const tableTips = analysis.table_suggestions || [];
    if (!issues.length && !indexes.length && !rewrites.length && !tableTips.length
        && !analysis.plan_summary) {
      return null;
    }

    const details = el("details", "block");
    const summary = el("summary");
    summary.appendChild(document.createTextNode("SQL 开销分析"));
    const tagParts = [];
    if (issues.length) tagParts.push(`${issues.length} 个问题`);
    if (indexes.length) tagParts.push(`${indexes.length} 条索引建议`);
    summary.appendChild(el("span", "block-tag", tagParts.join(" · ") || "执行计划"));
    details.appendChild(summary);

    const body = el("div", "analysis-body");
    if (analysis.cost_hint) {
      body.appendChild(el("div", "muted small", analysis.cost_hint));
    }
    if (analysis.plan_summary) {
      const section = el("div", "analysis-section");
      section.appendChild(el("div", "analysis-label", "执行计划"));
      section.appendChild(el("pre", "plan", analysis.plan_summary));
      body.appendChild(section);
    }
    if (issues.length) {
      const section = el("div", "analysis-section");
      section.appendChild(el("div", "analysis-label", "发现的问题"));
      const list = el("ul");
      issues.forEach((issue) => list.appendChild(el("li", null, issue)));
      section.appendChild(list);
      body.appendChild(section);
    }
    if (indexes.length) {
      const section = el("div", "analysis-section");
      section.appendChild(el("div", "analysis-label", "索引建议"));
      indexes.forEach((suggestion) => {
        const card = el("div", "index-suggestion");
        const headRow = el("div", "index-suggestion-head");
        headRow.appendChild(document.createTextNode(`${suggestion.table || ""}`));
        headRow.appendChild(el("span", null, (suggestion.columns || []).join(", ")));
        card.appendChild(headRow);
        if (suggestion.rationale) card.appendChild(el("p", null, suggestion.rationale));
        if (suggestion.ddl) {
          card.appendChild(el("code", null, suggestion.ddl));
          const actions = el("div", "sql-actions");
          actions.appendChild(makeCopyButton(suggestion.ddl, "复制 DDL"));
          card.appendChild(actions);
        }
        section.appendChild(card);
      });
      body.appendChild(section);
    }
    if (rewrites.length) {
      const section = el("div", "analysis-section");
      section.appendChild(el("div", "analysis-label", "改写建议"));
      const list = el("ul");
      rewrites.forEach((item) => list.appendChild(el("li", null, item)));
      section.appendChild(list);
      body.appendChild(section);
    }
    if (tableTips.length) {
      const section = el("div", "analysis-section");
      section.appendChild(el("div", "analysis-label", "表结构 / 建模建议"));
      const list = el("ul");
      tableTips.forEach((item) => list.appendChild(el("li", null, item)));
      section.appendChild(list);
      body.appendChild(section);
    }
    details.appendChild(body);
    return details;
  }

  function buildTrace(trace) {
    const details = el("details", "block");
    const summary = el("summary");
    summary.appendChild(document.createTextNode("执行轨迹"));
    summary.appendChild(el("span", "block-tag", `${trace.length} 步`));
    details.appendChild(summary);

    const body = el("div", "trace-list");
    trace.forEach((event) => {
      const item = el("div", "trace-item");
      item.appendChild(el("div", `trace-dot ${event.type || ""}`.trim()));
      const main = el("div");
      main.appendChild(el("div", "trace-title", event.title || event.type || "步骤"));
      if (event.detail) {
        const detail = el("div", "trace-detail", truncate(event.detail, 260));
        detail.title = event.detail;
        main.appendChild(detail);
      }
      item.appendChild(main);
      item.appendChild(el("div", "trace-ms", event.elapsed_ms ? `${event.elapsed_ms}ms` : ""));
      body.appendChild(item);
    });
    details.appendChild(body);
    return details;
  }

  function writeTargetText(obj) {
    if (obj.target_table && obj.target_field) {
      const label = obj.target_label ? ` · ${obj.target_label}` : "";
      return `${obj.target_table}.${obj.target_field}${label}`;
    }
    const params = obj.params || {};
    switch (obj.action) {
      case "update_product_price":
        return `products.unit_price · 产品 ${params.product_name || ""}`;
      case "update_product_stock":
        return `products.stock · 产品 ${params.product_name || ""}`;
      case "update_order_status":
        return `orders.status · 订单 ${params.order_no || ""}`;
      case "update_customer_level":
        return `customers.level · 客户 ${params.customer_name || ""}`;
      default:
        return "";
    }
  }

  function buildWriteResultCard(data) {
    const card = el("div", "write-card success");
    const head = el("div", "write-head");
    head.appendChild(el("strong", null, "更新已执行"));
    head.appendChild(badge(data.status === "success" ? "成功" : data.status, "cache-hit"));
    card.appendChild(head);
    const target = writeTargetText(data);
    if (target) card.appendChild(el("div", "write-target", `变更对象：${target}`));
    if (data.scope_note) card.appendChild(el("div", "write-scope", data.scope_note));
    if (data.message) card.appendChild(el("div", "muted small", data.message));
    const summary = el("div", "write-result");
    const before = data.before || {};
    const after = data.after || {};
    const keys = Array.from(new Set([...Object.keys(before), ...Object.keys(after)]));
    keys.forEach((key) => {
      if (key === "id") return;
      const oldValue = before[key] ?? "—";
      const newValue = after[key] ?? "—";
      if (oldValue === newValue) return;
      const row = el("div", "write-diff");
      row.appendChild(el("span", "write-key", key));
      row.appendChild(el("span", "write-old", String(oldValue)));
      row.appendChild(el("span", "write-arrow", "→"));
      row.appendChild(el("span", "write-new", String(newValue)));
      summary.appendChild(row);
    });
    if (summary.childNodes.length) card.appendChild(summary);
    const meta = [];
    if (data.affected_rows !== undefined) meta.push(`影响行数 ${data.affected_rows}`);
    if (data.table_versions) {
      meta.push(`版本 ${Object.entries(data.table_versions).map(([k, v]) => `${k}=${v}`).join(", ")}`);
    }
    if (meta.length) card.appendChild(el("div", "write-meta", meta.join(" · ")));
    return card;
  }

  function buildWriteProposalCard(proposal, result) {
    if (result.write_confirmed) return buildWriteResultCard(result.write_confirmed);
    if (result.write_cancelled) {
      const card = el("div", "write-card cancelled");
      card.appendChild(el("strong", null, "写操作已取消"));
      return card;
    }

    const card = el("div", "write-card");
    const head = el("div", "write-head");
    head.appendChild(el("strong", null, "待确认的写操作"));
    head.appendChild(badge("需人工确认", "template"));
    card.appendChild(head);
    card.appendChild(el("div", "write-action", `${proposal.title} · ${proposal.action}`));
    if (proposal.description) card.appendChild(el("div", "muted small", proposal.description));
    const target = writeTargetText(proposal);
    if (target) card.appendChild(el("div", "write-target", `变更对象：${target}`));
    if (proposal.scope_note) card.appendChild(el("div", "write-scope", proposal.scope_note));
    (proposal.warnings || []).forEach((warning) => {
      card.appendChild(el("div", "write-warning", warning));
    });

    const params = el("div", "write-params");
    Object.entries(proposal.params || {}).forEach(([key, value]) => {
      params.appendChild(el("span", "write-param", `${key} = ${value}`));
    });
    card.appendChild(params);
    card.appendChild(el("pre", "write-sql", proposal.preview_sql || ""));

    const actions = el("div", "write-actions");
    const confirm = el("button", "send", "确认执行");
    confirm.type = "button";
    const cancel = el("button", "ghost", "取消");
    cancel.type = "button";
    const status = el("div", "write-status");
    actions.appendChild(confirm);
    actions.appendChild(cancel);
    card.appendChild(actions);
    card.appendChild(status);

    confirm.addEventListener("click", async () => {
      if (!state.token) {
        openLoginModal();
        status.textContent = "请先登录 editor/admin 账号";
        return;
      }
      confirm.disabled = true;
      cancel.disabled = true;
      status.textContent = "执行中…";
      try {
        const data = await fetchJSON(`${API}/write/confirm`, {
          method: "POST",
          headers: authHeaders({ "Content-Type": "application/json" }),
          body: JSON.stringify({ proposal_id: proposal.id }),
        });
        result.write_confirmed = data;
        persistMessages();
        card.replaceWith(buildWriteResultCard(data));
        refreshMetrics();
      } catch (error) {
        status.textContent = error.message || "执行失败";
        status.classList.add("error");
        const terminal = /提案状态|失效|过期|不存在/.test(error.message || "");
        if (terminal) {
          confirm.disabled = true;
          cancel.disabled = true;
          status.textContent += "（请重新发起写操作）";
        } else {
          confirm.disabled = false;
          cancel.disabled = false;
        }
      }
    });

    cancel.addEventListener("click", async () => {
      confirm.disabled = true;
      cancel.disabled = true;
      try {
        await fetchJSON(`${API}/write/reject`, {
          method: "POST",
          headers: authHeaders({ "Content-Type": "application/json" }),
          body: JSON.stringify({ proposal_id: proposal.id }),
        });
        result.write_cancelled = true;
        persistMessages();
        card.replaceWith(buildWriteProposalCard(proposal, result));
      } catch (error) {
        status.textContent = error.message || "取消失败";
        status.classList.add("error");
        confirm.disabled = false;
        cancel.disabled = false;
      }
    });
    return card;
  }

  function buildLoadingMessage() {
    const article = el("article", "msg assistant loading");
    article.appendChild(avatar("AI"));
    const bubble = el("div", "bubble");

    const line = el("div", "loading-line");
    line.appendChild(el("span", "loading-label", "正在理解问题"));
    const dots = el("span", "dots");
    dots.appendChild(el("span"));
    dots.appendChild(el("span"));
    dots.appendChild(el("span"));
    line.appendChild(dots);
    const timer = el("span", "loading-timer", "0.0s");
    line.appendChild(timer);
    bubble.appendChild(line);
    bubble.appendChild(el("div", "msg-meta", "意图路由 · 语义缓存 · Text-to-SQL / RAG"));

    article.appendChild(bubble);

    const started = performance.now();
    const label = $(".loading-label", line);
    const interval = setInterval(() => {
      const seconds = (performance.now() - started) / 1000;
      timer.textContent = `${seconds.toFixed(1)}s`;
      if (seconds < 1.5) label.textContent = "正在理解问题";
      else if (seconds < 4) label.textContent = "正在检索相关表与知识";
      else label.textContent = "正在生成并执行查询";
    }, 120);
    article._stopLoading = () => clearInterval(interval);
    return article;
  }

  function renderChat() {
    const messagesEl = $("#messages");
    const welcome = $("#welcome");
    messagesEl.innerHTML = "";
    welcome.classList.toggle("hidden", state.messages.length > 0);
    state.messages.forEach((message) => {
      if (message.role === "user") messagesEl.appendChild(buildUserMessage(message.text));
      else if (message.role === "assistant") messagesEl.appendChild(buildAssistantMessage(message.result));
      else messagesEl.appendChild(buildErrorMessage(message.text));
    });
    updateSessionLabel();
    scrollToBottom(false);
  }

  function appendMessages(messages) {
    const messagesEl = $("#messages");
    $("#welcome").classList.add("hidden");
    messages.forEach((message) => {
      if (message.role === "user") messagesEl.appendChild(buildUserMessage(message.text));
      else if (message.role === "assistant") messagesEl.appendChild(buildAssistantMessage(message.result));
      else messagesEl.appendChild(buildErrorMessage(message.text));
    });
    updateSessionLabel();
    scrollToBottom();
  }

  function updateSessionLabel() {
    const suffix = state.sessionId.slice(-8);
    const count = state.messages.length;
    $("#sessionLabel").textContent = count
      ? `会话 ${suffix} · ${count} 条消息`
      : `新会话 · ${suffix}`;
  }

  // ------------------------------------------------------------ chat
  async function sendMessage(rawText) {
    const text = String(rawText || "").trim();
    if (!text || state.busy) return;

    const userMessage = { role: "user", text };
    state.messages.push(userMessage);
    appendMessages([userMessage]);
    persistMessages();

    const input = $("#input");
    input.value = "";
    autoResize();
    setBusy(true);

    const messagesEl = $("#messages");
    const loading = buildLoadingMessage();
    messagesEl.appendChild(loading);
    scrollToBottom();

    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 180000);

    try {
      const data = await fetchJSON(`${API}/chat`, {
        method: "POST",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({
          message: text,
          session_id: state.sessionId,
          user_id: state.userId,
          use_cache: true,
        }),
        signal: controller.signal,
      });
      const assistantMessage = { role: "assistant", result: data };
      state.messages.push(assistantMessage);
      loading.remove();
      appendMessages([assistantMessage]);
    } catch (error) {
      const message = error?.name === "AbortError"
        ? "请求超时，请稍后重试。"
        : (error.message || "网络请求失败，请检查后端服务。");
      const errorMessage = { role: "error", text: message };
      state.messages.push(errorMessage);
      loading.remove();
      appendMessages([errorMessage]);
    } finally {
      clearTimeout(timeout);
      loading._stopLoading?.();
      setBusy(false);
      persistMessages();
      refreshMetrics();
      $("#input").focus();
    }
  }

  function setBusy(busy) {
    state.busy = busy;
    const button = $("#sendBtn");
    button.disabled = busy;
    button.querySelector("span").textContent = busy ? "处理中" : "发送";
    $("#input").setAttribute("aria-busy", busy ? "true" : "false");
  }

  function autoResize() {
    const input = $("#input");
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, 160)}px`;
  }

  function startNewSession() {
    if (state.busy) return;
    state.sessionId = newSessionId();
    try { localStorage.setItem("aisql.session", state.sessionId); } catch (_) { /* ignore */ }
    state.messages = [];
    renderChat();
    renderConvos();
    closeHistoryModal();
    $("#input").value = "";
    autoResize();
    $("#input").focus();
  }

  // ------------------------------------------------------------ auth
  function renderAuthArea() {
    let topArea = $("#authArea");
    if (!topArea) {
      const actions = $(".top-actions");
      if (actions) {
        topArea = el("div", "auth-area");
        topArea.id = "authArea";
        actions.prepend(topArea);
      }
    }
    const areas = [topArea, $("#accountArea")].filter(Boolean);
    areas.forEach((area) => {
      area.innerHTML = "";
      if (state.authUser) {
        const chip = el("span", "user-chip");
        chip.appendChild(el("strong", null, state.authUser.username));
        chip.appendChild(el("span", "role-chip", state.authUser.role));
        area.appendChild(chip);
        const logout = el("button", "ghost", "退出");
        logout.type = "button";
        logout.addEventListener("click", logoutUser);
        area.appendChild(logout);
      } else {
        const login = el("button", "ghost", "登录");
        login.type = "button";
        login.addEventListener("click", openLoginModal);
        area.appendChild(login);
      }
    });
  }

  function openLoginModal() {
    const modal = $("#loginModal");
    if (!modal) return;
    modal.classList.remove("hidden");
    $("#loginError").classList.add("hidden");
    if (state.authUser) $("#loginUsername").value = state.authUser.username;
    setTimeout(() => $("#loginUsername").focus(), 30);
  }

  function closeLoginModal() {
    $("#loginModal")?.classList.add("hidden");
  }

  async function submitLogin(event) {
    event.preventDefault();
    const username = $("#loginUsername").value.trim();
    const password = $("#loginPassword").value;
    const errorBox = $("#loginError");
    const submit = $("#loginSubmit");
    errorBox.classList.add("hidden");
    submit.disabled = true;
    submit.textContent = "登录中…";
    try {
      const data = await fetchJSON(`${API}/auth/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username, password }),
      });
      saveToken(data.token);
      state.authUser = data.user;
      $("#loginPassword").value = "";
      closeLoginModal();
      renderAuthArea();
      refreshMetrics();
    } catch (error) {
      errorBox.textContent = error.message || "登录失败";
      errorBox.classList.remove("hidden");
    } finally {
      submit.disabled = false;
      submit.textContent = "登录";
    }
  }

  async function logoutUser() {
    if (state.token) {
      try {
        await fetchJSON(`${API}/auth/logout`, {
          method: "POST",
          headers: authHeaders(),
        });
      } catch (_) { /* ignore */ }
    }
    saveToken("");
    state.authUser = null;
    renderAuthArea();
    refreshMetrics();
  }

  async function restoreAuth() {
    if (!state.token) {
      renderAuthArea();
      return;
    }
    try {
      state.authUser = await fetchJSON(`${API}/auth/me`, {
        headers: { Authorization: `Bearer ${state.token}` },
      });
    } catch (_) {
      saveToken("");
      state.authUser = null;
    }
    renderAuthArea();
  }

  // ------------------------------------------------------------ sidebar
  function renderExamples(examples) {
    const box = $("#examples");
    box.innerHTML = "";
    (examples?.length ? examples : FALLBACK_EXAMPLES).forEach((question) => {
      const button = el("button", "example-chip", question);
      button.type = "button";
      button.addEventListener("click", () => sendMessage(question));
      box.appendChild(button);
    });
  }

  function showBanner(kind, html) {
    const banner = $("#banner");
    banner.className = `banner ${kind || ""}`.trim();
    banner.innerHTML = `${html}<button class="banner-close" aria-label="关闭提示">×</button>`;
    banner.classList.remove("hidden");
    $(".banner-close", banner).addEventListener("click", () => banner.classList.add("hidden"));
  }

  const MODE_LABELS = { offline: "本地离线", mock: "模拟测试", deepseek: "云端模型" };

  function renderHealth() {
    const health = state.health;
    const dot = $("#statusDot");
    if (!health) {
      dot.className = "status-dot bad";
      $("#statusText").textContent = "无法连接后端服务";
      return;
    }
    const healthy = health.status === "ok";
    dot.className = `status-dot ${healthy ? "ok" : "bad"}`;
    const tables = health.business_db?.tables ?? 0;
    const mode = MODE_LABELS[health.llm_mode] || "AISQL";
    $("#statusText").textContent = healthy
      ? `服务正常 · ${tables} 张表 · ${mode}`
      : "服务降级，请检查数据库与向量库";

    $("#vectorInfo").textContent = `向量库 ${health.vector?.backend || "—"}`;
    $("#llmInfo").textContent = mode;
    $("#mobileMode").textContent = mode;
    $("#composerNote").textContent = health.llm_mode === "offline"
      ? "离线模式 · 常用 SQL 报表和本地知识库问答"
      : "数据只读 · SQL 自动加 LIMIT";

    if (tables === 0) {
      showBanner(
        "",
        "业务库尚未初始化。请在项目根目录运行 <code>python -m scripts.bootstrap</code>，然后刷新页面。",
      );
    } else if (health.llm_mode === "mock") {
      showBanner(
        "info",
        "当前为模拟测试模式，token 为模拟值。日常演示请使用离线模式或云端模型。",
      );
    }
  }

  async function refreshMetrics() {
    try {
      const [metrics, cache, kb] = await Promise.all([
        fetchJSON(`${API}/metrics`),
        fetchJSON(`${API}/cache/entries?limit=4`),
        fetchJSON(`${API}/kb/stats`),
      ]);
      const overall = metrics.overall || {};
      const last24 = metrics.last_24h || {};

      $("#statHit").textContent = overall.requests ? formatPercent(overall.cache_hit_rate) : "—";
      $("#statHitSub").textContent = overall.requests
        ? `${formatNumber(overall.cache_hits)} / ${formatNumber(overall.requests)} 次`
        : "暂无请求";
      const offline = metrics.llm_mode === "offline";
      $("#statTokens").textContent = offline ? "—" : formatCompact(overall.saved_tokens);
      $("#statTokenSub").textContent = offline ? "本地模式无模型调用" : "累计历史估算";
      $("#statRequests").textContent = formatNumber(overall.requests);
      $("#statRequestsSub").textContent = `近 24h ${formatNumber(last24.requests)} 次`;
      $("#statLatency").textContent = overall.requests
        ? `${formatNumber(overall.avg_latency_ms)} ms`
        : "—";
      $("#statLatencySub").textContent = last24.requests
        ? `近 24h ${formatNumber(last24.avg_latency_ms)} ms`
        : "全链路";

      renderCacheEntries(cache.entries || []);
      renderKnowledge(kb);
    } catch (_) {
      // 指标是辅助信息，失败不打断对话
    }
  }

  function renderCacheEntries(entries) {
    const list = $("#cacheList");
    list.innerHTML = "";
    if (!entries.length) {
      list.appendChild(el("p", "muted small", "暂无缓存条目"));
      return;
    }
    entries.forEach((entry) => {
      const item = el("div", "cache-item");
      const question = el("span", "cache-q", entry.question);
      question.title = entry.question;
      item.appendChild(question);
      const meta = el("div", "cache-meta");
      meta.appendChild(el("span", "cache-cat", CATEGORY_LABELS[entry.category] || entry.category || "综合"));
      meta.appendChild(el("span", null, `命中 ${entry.hit_count || 0}`));
      meta.appendChild(el("span", null, `省 ${formatCompact(entry.tokens_saved || 0)}`));
      item.appendChild(meta);
      list.appendChild(item);
    });
  }

  function renderKnowledge(kb) {
    const info = $("#kbInfo");
    info.innerHTML = `<p>已收录 <strong>${formatNumber(kb.chunks || 0)}</strong> 个片段 · ${formatNumber(kb.source_count || 0)} 份文档</p>`;
    const sources = $("#kbSources");
    sources.innerHTML = "";
    const seen = new Set();
    (kb.sources || []).forEach((source) => {
      const name = String(source).split("/").pop();
      if (!name || seen.has(name)) return;
      seen.add(name);
      const chip = el("span", null, name);
      chip.title = source;
      sources.appendChild(chip);
    });
  }

  // ------------------------------------------------------------ init
  function bindEvents() {
    $("#sendBtn")?.addEventListener("click", () => sendMessage($("#input").value));
    $("#newSessionBtn")?.addEventListener("click", startNewSession);
    $("#convNewBtn")?.addEventListener("click", startNewSession);
    $("#historyNewBtn")?.addEventListener("click", () => {
      closeHistoryModal();
      startNewSession();
    });
    $("#refreshMetrics")?.addEventListener("click", refreshMetrics);
    $("#historyBtn")?.addEventListener("click", openHistoryModal);
    $("#historyClose")?.addEventListener("click", closeHistoryModal);
    $("#accountLoginBtn")?.addEventListener("click", openLoginModal);

    const input = $("#input");
    input.addEventListener("input", autoResize);
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        sendMessage(input.value);
      }
    });

    $("#loginForm")?.addEventListener("submit", submitLogin);
    $("#loginClose")?.addEventListener("click", closeLoginModal);
    $("#loginModal")?.addEventListener("click", (event) => {
      if (event.target === $("#loginModal")) closeLoginModal();
    });
    $("#historyModal")?.addEventListener("click", (event) => {
      if (event.target === $("#historyModal")) closeHistoryModal();
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        closeLoginModal();
        closeHistoryModal();
      }
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        input.focus();
      }
    });
  }

  async function init() {
    bindEvents();
    renderAuthArea();
    if (state.messages.length) upsertConvo(state.sessionId, state.messages);
    renderConvos();
    renderChat();
    autoResize();

    try {
      const [meta, health] = await Promise.all([
        fetchJSON(`${API}/meta`),
        fetchJSON(`${API}/health`),
      ]);
      state.meta = meta;
      state.health = health;
      renderExamples(meta.examples);
      renderHealth();
    } catch (_) {
      state.health = null;
      renderHealth();
      renderExamples(FALLBACK_EXAMPLES);
    }

    await restoreAuth();
    refreshMetrics();
    $("#input").focus();
  }

  init();
})();
