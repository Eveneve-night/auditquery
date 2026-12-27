/* AuditQuery Workbench — zero-framework vanilla JS client. */

(() => {
  const state = {
    route: "b",
    scenario: null,
    history: [],
    activeTab: "sql",
  };

  const $ = (id) => document.getElementById(id);

  function escapeHtml(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");
  }

  function setRoute(route) {
    state.route = route;
    $("route-a-btn").classList.toggle("active", route === "a");
    $("route-b-btn").classList.toggle("active", route === "b");
  }

  async function loadScenario() {
    const res = await fetch("/api/scenario");
    const data = await res.json();
    state.scenario = data;

    $("scenario-name").textContent = (data.name || "DEFAULT").toUpperCase();
    const modeEl = $("mode-indicator");
    if (data.online_configured) {
      modeEl.textContent = "ONLINE LLM";
      modeEl.classList.add("online");
    } else {
      modeEl.textContent = "OFFLINE · ROUTE B";
      modeEl.classList.remove("online");
    }

    // Tables
    const tables = Object.entries(data.tables || {});
    $("table-count").textContent = String(tables.length);
    $("tables-list").innerHTML = tables.length
      ? tables
          .map(([name, info]) => {
            const cols = (info.columns || []).map((c) => `${c.name}:${c.type}`).join(", ");
            return `
              <div class="inv-item">
                <div class="inv-row">
                  <span class="inv-name">${escapeHtml(name)}</span>
                  <span class="inv-meta">${info.row_count} rows</span>
                </div>
                <div class="inv-cols">${escapeHtml(cols)}</div>
              </div>
            `;
          })
          .join("")
      : `<div class="inv-item muted">无数据表</div>`;

    // Docs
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
                  <span class="inv-meta">${d.pages} p</span>
                </div>
              </div>
            `
          )
          .join("")
      : `<div class="inv-item muted">无参考文档</div>`;

    // Semantic metrics
    const metrics = data.semantic?.metrics || [];
    $("metric-count").textContent = String(metrics.length);
    $("metrics-section").hidden = metrics.length === 0;
    $("metrics-list").innerHTML = metrics
      .map(
        (m) => `
          <div class="inv-item">
            <div class="inv-row">
              <span class="inv-name">${escapeHtml(m.label)}</span>
              <span class="inv-meta">${escapeHtml(m.name)}</span>
            </div>
            <div class="inv-cols">${escapeHtml(m.description)}</div>
          </div>
        `
      )
      .join("");
  }

  async function openDocPage(docId, page) {
    const res = await fetch(`/api/doc?doc_id=${encodeURIComponent(docId)}&page=${encodeURIComponent(page)}`);
    const data = await res.json();
    if (!res.ok) {
      return;
    }
    $("drawer-title").textContent = `${data.title} · PAGE ${data.page}`;
    $("drawer-body").textContent = data.text || "";
    $("drawer-backdrop").hidden = false;
    $("doc-drawer").hidden = false;
  }

  function closeDrawer() {
    $("drawer-backdrop").hidden = true;
    $("doc-drawer").hidden = true;
  }

  function exportCsv(columns, rows) {
    const quote = (v) => `"${String(v ?? "").replaceAll('"', '""')}"`;
    const lines = [columns.map(quote).join(","), ...rows.map((r) => r.map(quote).join(","))];
    const blob = new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "auditquery-result.csv";
    a.click();
    URL.revokeObjectURL(url);
  }

  function renderResult(payload, elapsedMs, isError = false) {
    const container = $("result-area");
    if (isError) {
      container.innerHTML = `
        <div class="ledger">
          <div class="ledger-bar">
            <div class="ledger-badges">
              <span class="badge err">ERROR</span>
              <span class="badge">ROUTE ${escapeHtml(state.route.toUpperCase())}</span>
            </div>
            <span>${elapsedMs.toFixed(1)} ms</span>
          </div>
          <div class="answer-block is-error">${escapeHtml(payload.message || payload.error || "执行失败")}</div>
        </div>
      `;
      return;
    }

    const status = payload.status || "answered";
    const badgeCls = status === "answered" ? "ok" : status === "clarification_required" ? "warn" : "err";
    const blockCls = status === "refused" ? "is-error" : status === "clarification_required" ? "is-clarify" : "";
    const cols = payload.columns || [];
    const rows = payload.rows || [];
    const cites = payload.citations || [];
    const trace = payload.trace || [];

    const tableHtml =
      cols.length > 0
        ? `
          <div class="data-section">
            <div class="section-bar">
              <span>RESULT TABLE · ${rows.length} ROW(S)</span>
              <button id="export-csv-btn" class="text-btn mono" type="button">导出 CSV</button>
            </div>
            <div class="table-wrap">
              <table class="data-table">
                <thead>
                  <tr>${cols.map((c) => `<th>${escapeHtml(c)}</th>`).join("")}</tr>
                </thead>
                <tbody>
                  ${rows
                    .map(
                      (r) =>
                        `<tr>${r
                          .map((v) => {
                            const isNum = typeof v === "number";
                            return `<td class="${isNum ? "num" : ""}">${escapeHtml(v)}</td>`;
                          })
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

    const defaultTab = payload.sql ? "sql" : cites.length ? "citations" : "trace";
    state.activeTab = defaultTab;

    container.innerHTML = `
      <div class="ledger">
        <div class="ledger-bar">
          <div class="ledger-badges">
            <span class="badge ${badgeCls}">${escapeHtml(status)}</span>
            <span class="badge">${escapeHtml((payload.route || state.route).toUpperCase())}</span>
            ${rows.length ? `<span>${rows.length} ROWS</span>` : ""}
            ${cites.length ? `<span>${cites.length} CITATIONS</span>` : ""}
          </div>
          <span>${elapsedMs.toFixed(1)} ms</span>
        </div>

        <div class="answer-block ${blockCls}">${escapeHtml(payload.answer || "")}</div>
        ${clarifyHtml}
        ${tableHtml}

        <div class="inspector">
          <div class="inspector-tabs">
            <button class="insp-tab ${defaultTab === "sql" ? "active" : ""}" data-tab="sql" type="button">SQL</button>
            <button class="insp-tab ${defaultTab === "citations" ? "active" : ""}" data-tab="citations" type="button">CITATIONS (${cites.length})</button>
            <button class="insp-tab ${defaultTab === "trace" ? "active" : ""}" data-tab="trace" type="button">TRACE (${trace.length})</button>
          </div>
          <div id="insp-pane" class="insp-pane"></div>
        </div>
      </div>
    `;

    const renderInspectorPane = (tab) => {
      const pane = $("insp-pane");
      if (tab === "sql") {
        pane.innerHTML = payload.sql
          ? `<pre class="sql-code">${escapeHtml(payload.sql)}</pre>`
          : `<div class="muted mono">本次问答未执行 SQL。</div>`;
      } else if (tab === "citations") {
        pane.innerHTML = cites.length
          ? `<div class="cite-list">${cites
              .map((c) => {
                const isDoc = c.source_type === "doc";
                const pageNum = String(c.location || "").replace(/^p\./, "") || "1";
                const link = isDoc
                  ? `<button class="inv-link" data-doc-id="${escapeHtml(c.source_id)}" data-page="${escapeHtml(pageNum)}" type="button">${escapeHtml(c.source_id)} ${escapeHtml(c.location)}</button>`
                  : `<span class="mono">${escapeHtml(c.source_id)} · ${escapeHtml(c.location)}</span>`;
                return `
                  <div class="cite-card">
                    <div class="cite-head">
                      <span>[${escapeHtml(c.source_type.toUpperCase())}] ${link}</span>
                      ${c.score != null ? `<span class="muted">score=${c.score}</span>` : ""}
                    </div>
                    <div class="cite-snippet">${escapeHtml(c.snippet)}</div>
                  </div>
                `;
              })
              .join("")}</div>`
          : `<div class="muted mono">无引用记录。</div>`;
      } else {
        pane.innerHTML = trace.length
          ? `<div class="trace-list">${trace
              .map(
                (t) => `
                  <div class="trace-row">
                    <span class="${t.ok ? "trace-ok" : "trace-err"}">${t.ok ? "OK" : "ERR"}</span>
                    <span>${escapeHtml(t.tool)}</span>
                    <span>${escapeHtml(t.error || t.summary)}</span>
                    <span class="muted">${t.duration_ms} ms</span>
                  </div>
                `
              )
              .join("")}</div>`
          : `<div class="muted mono">无调用轨迹。</div>`;
      }
    };

    renderInspectorPane(defaultTab);

    container.querySelectorAll(".insp-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        container.querySelectorAll(".insp-tab").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        renderInspectorPane(btn.dataset.tab);
      });
    });

    const csvBtn = $("export-csv-btn");
    if (csvBtn) {
      csvBtn.addEventListener("click", () => exportCsv(cols, rows));
    }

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
            <span class="mono muted">[${escapeHtml(item.route.toUpperCase())}] ${escapeHtml(item.status)}</span>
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
    submitBtn.textContent = "执行中…";
    const t0 = performance.now();
    try {
      const res = await fetch("/api/ask", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ route: state.route, question: q }),
      });
      const data = await res.json();
      const elapsed = performance.now() - t0;
      if (!res.ok) {
        renderResult(data, elapsed, true);
        return;
      }
      renderResult(data, elapsed, false);
      state.history.unshift({ question: q, route: state.route, status: data.status, payload: data, elapsed });
      state.history = state.history.slice(0, 12);
      renderHistory();
    } catch (err) {
      renderResult({ message: `网络请求失败：${err.message}` }, performance.now() - t0, true);
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = "执行 ↵";
    }
  }

  // Event bindings
  $("route-a-btn").addEventListener("click", () => setRoute("a"));
  $("route-b-btn").addEventListener("click", () => setRoute("b"));

  $("query-form").addEventListener("submit", (e) => {
    e.preventDefault();
    executeQuery($("question-input").value);
  });

  $("quick-prompts").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-q]");
    if (!btn) return;
    $("question-input").value = btn.dataset.q;
    executeQuery(btn.dataset.q);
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
        renderResult(item.payload, item.elapsed, false);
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
