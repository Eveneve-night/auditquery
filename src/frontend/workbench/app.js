/* AuditQuery Customer Workbench — plain natural language, zero code noise. */

(() => {
  const state = {
    route: "b",
    scenario: null,
    history: [],
  };

  const $ = (id) => document.getElementById(id);

  function escapeHtml(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");
  }

  function showNotice(text, isError = false) {
    const el = $("upload-banner");
    el.textContent = text;
    el.classList.toggle("is-error", isError);
    el.hidden = false;
    setTimeout(() => {
      el.hidden = true;
    }, 5000);
  }

  function setRoute(route) {
    state.route = route;
    $("route-a-btn").classList.toggle("active", route === "a");
    $("route-b-btn").classList.toggle("active", route === "b");
  }

  function renderScenario(data) {
    state.scenario = data;

    const tables = Object.entries(data.tables || {});
    $("table-count").textContent = String(tables.length);
    $("tables-list").innerHTML = tables.length
      ? tables
          .map(
            ([name, info]) => `
              <div class="inv-item">
                <div class="inv-row">
                  <span class="inv-name">${escapeHtml(name)}</span>
                  <span class="inv-meta">共 ${info.row_count} 条</span>
                </div>
                <div class="inv-desc">包含 ${info.column_count ?? (info.columns || []).length} 个字段</div>
              </div>
            `
          )
          .join("")
      : `<div class="inv-item muted">暂未导入</div>`;

    const docs = data.docs || [];
    $("doc-count").textContent = String(docs.length);
    $("docs-list").innerHTML = docs.length
      ? docs
          .map(
            (d) => `
              <div class="inv-item">
                <div class="inv-row">
                  <button class="inv-link" data-doc-id="${escapeHtml(d.doc_id)}" data-page="1" type="button">
                    ${escapeHtml(d.title)}
                  </button>
                  <span class="inv-meta">${d.pages} 节</span>
                </div>
              </div>
            `
          )
          .join("")
      : `<div class="inv-item muted">暂未导入</div>`;

    const metrics = data.semantic?.metrics || [];
    $("metric-count").textContent = String(metrics.length);
    $("metrics-section").hidden = metrics.length === 0;
    $("metrics-list").innerHTML = metrics
      .map(
        (m) => `
          <div class="inv-item">
            <div class="inv-name">${escapeHtml(m.label)}</div>
            <div class="inv-desc">${escapeHtml(m.description)}</div>
          </div>
        `
      )
      .join("");

    const emptyEl = $("empty-state");
    if (emptyEl) {
      if (data.has_materials) {
        emptyEl.innerHTML = `
          <div class="empty-title">资料已就绪，可以直接提问</div>
          <p class="empty-sub">
            输入你想查询的数据统计或业务规则，系统将基于左侧已导入的资料给出结论与原文依据。
          </p>
        `;
      } else {
        emptyEl.innerHTML = `
          <div class="empty-title">当前尚未导入资料</div>
          <p class="empty-sub">
            点击右上角「+ 导入本地资料」，添加本地的数据表格或文档资料后，即可直接用自然语言提问并查看原文依据。
          </p>
        `;
      }
    }
  }

  async function loadScenario() {
    const res = await fetch("/api/scenario");
    renderScenario(await res.json());
  }

  async function openDocPage(docId, page) {
    const res = await fetch(`/api/doc?doc_id=${encodeURIComponent(docId)}&page=${encodeURIComponent(page)}`);
    const data = await res.json();
    if (!res.ok) return;
    $("drawer-title").textContent = `${data.title}（第 ${data.page} 节）`;
    $("drawer-body").textContent = data.text || "";
    $("drawer-backdrop").hidden = false;
    $("doc-drawer").hidden = false;
  }

  function closeDrawer() {
    $("drawer-backdrop").hidden = true;
    $("doc-drawer").hidden = true;
  }

  function exportTable(columns, rows, labels) {
    const quote = (v) => `"${String(v ?? "").replaceAll('"', '""')}"`;
    const header = columns.map((c) => quote(labels[c] || c)).join(",");
    const lines = [header, ...rows.map((r) => r.map(quote).join(","))];
    const blob = new Blob(["\uFEFF" + lines.join("\n")], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "查询结果.csv";
    a.click();
    URL.revokeObjectURL(url);
  }

  function renderResult(payload, isError = false) {
    const container = $("result-area");
    if (isError) {
      container.innerHTML = `
        <div class="ledger">
          <div class="answer-block is-error">${escapeHtml(payload.message || "查询未能完成，请重试。")}</div>
        </div>
      `;
      return;
    }

    const status = payload.status || "answered";
    const blockCls = status === "refused" ? "is-error" : status === "clarification_required" ? "is-clarify" : "";
    const cols = payload.columns || [];
    const rows = payload.rows || [];
    const labels = payload.column_labels || state.scenario?.column_labels || {};
    const docCites = (payload.citations || []).filter((c) => c.source_type === "doc");

    const tableHtml =
      cols.length > 0
        ? `
          <div class="data-section">
            <div class="section-bar">
              <span>查询明细（共 ${rows.length} 条）</span>
              <button id="export-csv-btn" class="text-btn" type="button">导出表格</button>
            </div>
            <div class="table-wrap">
              <table class="data-table">
                <thead><tr>${cols.map((c) => `<th>${escapeHtml(labels[c] || c)}</th>`).join("")}</tr></thead>
                <tbody>
                  ${rows
                    .map(
                      (r) =>
                        `<tr>${r
                          .map((v) => `<td class="${typeof v === "number" ? "num" : ""}">${escapeHtml(v)}</td>`)
                          .join("")}</tr>`
                    )
                    .join("")}
                </tbody>
              </table>
            </div>
          </div>
        `
        : "";

    const clarifyHtml =
      payload.clarification && (payload.clarification.options || []).length
        ? `
          <div class="clarify-options">
            ${payload.clarification.options
              .map(
                (opt) =>
                  `<button class="clarify-btn" type="button" data-clarify="${escapeHtml(opt)}">${escapeHtml(opt)}</button>`
              )
              .join("")}
          </div>
        `
        : "";

    const citeHtml = docCites.length
      ? `
        <div class="cite-section">
          <div class="cite-title">原文依据</div>
          <div class="cite-list">
            ${docCites
              .map((c) => {
                const pageNum = String(c.location || "").replace(/^p\./, "") || "1";
                return `
                  <div class="cite-card">
                    <button class="inv-link" data-doc-id="${escapeHtml(c.source_id)}" data-page="${escapeHtml(pageNum)}" type="button">
                      查看原文：${escapeHtml(c.source_id)}（第 ${escapeHtml(pageNum)} 节）
                    </button>
                    <div class="cite-snippet">${escapeHtml(c.snippet)}</div>
                  </div>
                `;
              })
              .join("")}
          </div>
        </div>
      `
      : "";

    container.innerHTML = `
      <div class="ledger">
        <div class="answer-block ${blockCls}">${escapeHtml(payload.answer || "")}</div>
        ${clarifyHtml}
        ${tableHtml}
        ${citeHtml}
      </div>
    `;

    const csvBtn = $("export-csv-btn");
    if (csvBtn) csvBtn.addEventListener("click", () => exportTable(cols, rows, labels));

    container.querySelectorAll("[data-clarify]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const base = $("question-input").value.trim();
        $("question-input").value = `${base}（${btn.dataset.clarify}）`;
        executeQuery($("question-input").value);
      });
    });
  }

  function renderHistory() {
    const panel = $("history-panel");
    if (!state.history.length) {
      panel.hidden = true;
      return;
    }
    panel.hidden = false;
    $("history-list").innerHTML = state.history
      .map(
        (item, idx) => `
          <button class="history-item" type="button" data-hist="${idx}">
            <span>${escapeHtml(item.question)}</span>
            <span class="muted">${item.route === "a" ? "自由分析" : "标准查询"}</span>
          </button>
        `
      )
      .join("");
  }

  async function executeQuery(question) {
    const q = question.trim();
    if (!q) return;
    const submitBtn = $("submit-btn");
    submitBtn.disabled = true;
    submitBtn.textContent = "查询中…";
    try {
      const res = await fetch("/api/ask", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ route: state.route, question: q }),
      });
      const data = await res.json();
      if (!res.ok) {
        renderResult(data, true);
        return;
      }
      renderResult(data, false);
      state.history.unshift({ question: q, route: state.route, payload: data });
      state.history = state.history.slice(0, 10);
      renderHistory();
    } catch (err) {
      renderResult({ message: `连接服务失败：${err.message}` }, true);
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = "查询";
    }
  }

  async function uploadFiles(fileList) {
    if (!fileList || !fileList.length) return;
    const filesPayload = [];
    for (const file of Array.from(fileList)) {
      const buf = await file.arrayBuffer();
      const bytes = new Uint8Array(buf);
      let binary = "";
      for (let i = 0; i < bytes.length; i += 8192) {
        binary += String.fromCharCode(...bytes.subarray(i, i + 8192));
      }
      filesPayload.push({ name: file.name, content_base64: btoa(binary) });
    }
    try {
      const res = await fetch("/api/upload", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ files: filesPayload }),
      });
      const data = await res.json();
      if (!res.ok) {
        showNotice(data.message || "导入失败，请重试。", true);
        return;
      }
      renderScenario(data.scenario);
      const names = (data.saved || []).map((f) => f.name).join("、");
      showNotice(`已导入资料：${names}`);
    } catch (err) {
      showNotice(`导入失败：${err.message}`, true);
    }
  }

  // Event bindings
  $("route-a-btn").addEventListener("click", () => setRoute("a"));
  $("route-b-btn").addEventListener("click", () => setRoute("b"));

  $("upload-trigger").addEventListener("click", () => $("file-input").click());
  $("file-input").addEventListener("change", (e) => {
    uploadFiles(e.target.files);
    e.target.value = "";
  });

  $("query-form").addEventListener("submit", (e) => {
    e.preventDefault();
    executeQuery($("question-input").value);
  });

  document.addEventListener("click", (e) => {
    const docLink = e.target.closest("[data-doc-id]");
    if (docLink) {
      openDocPage(docLink.dataset.docId, docLink.dataset.page || "1");
      return;
    }
    const histBtn = e.target.closest("[data-hist]");
    if (histBtn) {
      const item = state.history[Number(histBtn.dataset.hist)];
      if (item) {
        $("question-input").value = item.question;
        setRoute(item.route);
        renderResult(item.payload, false);
      }
    }
  });

  $("clear-history-btn").addEventListener("click", () => {
    state.history = [];
    renderHistory();
  });

  $("drawer-close").addEventListener("click", closeDrawer);
  $("drawer-backdrop").addEventListener("click", closeDrawer);
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeDrawer();
  });

  loadScenario();
})();
