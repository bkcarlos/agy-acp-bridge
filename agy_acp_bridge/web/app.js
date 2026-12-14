(() => {
  const state = {
    tab: "overview",
    user: null,
    vouchPublicUrl: "https://auth.wecan.wang",
    models: [],
    keys: [],
    runtime: null,
    logsOffset: 0,
    logsLimit: 50,
    logsTotal: 0,
    pgMessages: [],
    pgAbort: null,
  };

  const $ = (id) => document.getElementById(id);

  function escHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function toast(msg, type = "ok") {
    const el = document.createElement("div");
    el.className = `toast ${type === "err" ? "toast-err" : "toast-ok"}`;
    el.textContent = msg;
    $("toast-container").appendChild(el);
    setTimeout(() => el.remove(), 3200);
  }

  function fmtNum(n) {
    return Number(n || 0).toLocaleString("zh-CN");
  }

  function fmtDuration(sec) {
    const s = Math.max(0, Number(sec || 0));
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (d > 0) return `${d}天 ${h}时`;
    if (h > 0) return `${h}时 ${m}分`;
    return `${m}分 ${s % 60}秒`;
  }

  function fmtTime(iso) {
    if (!iso) return "-";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString("zh-CN", { hour12: false });
  }

  function redirectToVouchLogin(overrideBaseUrl) {
    const base = (overrideBaseUrl || state.vouchPublicUrl || "https://auth.wecan.wang").replace(/\/+$/, "");
    const redirect = encodeURIComponent(window.location.href);
    window.location.href = `${base}/login?redirect=${redirect}`;
  }

  function hasPerm(perm) {
    return Array.isArray(state.user?.permissions) && state.user.permissions.includes(perm);
  }

  function applyPermissions() {
    const canManageKeys = hasPerm("manage_keys");
    const canPlayground = hasPerm("playground");
    const canRefreshModels = hasPerm("refresh_models");

    $("create-key-btn").classList.toggle("hidden", !canManageKeys);
    $("models-refresh-btn").classList.toggle("hidden", !canRefreshModels);

    const pgNav = document.querySelector('.nav-item[data-tab="playground"]');
    if (pgNav) pgNav.classList.toggle("hidden", !canPlayground);
    $("tab-playground").classList.toggle("hidden", !canPlayground);
  }

  function renderUser(user) {
    if (!user) return;
    $("user-display-name").textContent = user.display_name || user.username || user.id;
    const parts = [];
    if (user.username) parts.push(`@${user.username}`);
    if (user.role) parts.push(user.role);
    $("user-meta").textContent = parts.join(" · ") || "Vouch 已认证";
  }

  async function api(path, opts = {}) {
    const headers = Object.assign(
      {
        Accept: "application/json",
        "X-Requested-With": "fetch",
      },
      opts.body ? { "Content-Type": "application/json" } : {},
      opts.headers || {}
    );
    const res = await fetch(path, {
      method: opts.method || "GET",
      headers,
      body: opts.body ? JSON.stringify(opts.body) : undefined,
      credentials: "same-origin",
    });
    const text = await res.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = { error: text || `HTTP ${res.status}` };
    }
    if (res.status === 401 && !opts.allow401) {
      redirectToVouchLogin(data.vouch_public_url);
      throw new Error("会话已过期，正在跳转 Vouch 登录");
    }
    if (!res.ok) {
      throw new Error(data.error?.message || data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  function showApp() {
    $("app-view").classList.remove("hidden");
  }

  function switchTab(tab) {
    if (tab === "playground" && !hasPerm("playground")) {
      tab = "overview";
    }
    state.tab = tab;
    document.querySelectorAll(".nav-item").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tab);
    });
    document.querySelectorAll(".tab-panel").forEach((p) => {
      p.classList.toggle("active", p.id === `tab-${tab}`);
    });
    if (tab === "overview") loadOverview();
    if (tab === "keys") loadKeys();
    if (tab === "logs") loadLogs();
    if (tab === "playground") ensureModelsLoaded();
  }

  // ---------- Overview ----------
  async function loadOverview() {
    try {
      const hours = $("overview-hours").value || "24";
      const data = await api(`/admin/api/overview?hours=${hours}`);
      state.runtime = data.runtime;
      renderOverview(data.runtime, data.stats);
      ensureModelsLoaded();
    } catch (err) {
      toast(`加载总览失败：${err.message}`, "err");
    }
  }

  function renderOverview(rt, stats) {
    const s = stats.summary;
    const baseUrl = `http://${rt.bridge_listen}/v1`;
    $("overview-listen-info").textContent =
      `API 监听 ${rt.bridge_listen} · 存储 ${rt.store_backend} · 已运行 ${fmtDuration(rt.uptime_seconds)}`;
    $("sidebar-subtitle").textContent = `${rt.bridge_listen} (${rt.store_backend})`;
    $("internal-base-url").textContent = baseUrl;

    const successRate = s.total_requests
      ? ((s.success_requests / s.total_requests) * 100).toFixed(1)
      : "100.0";
    const concPct = Math.min(100, Math.round((rt.active_turns / Math.max(1, rt.max_concurrent)) * 100));

    $("kpi-grid").innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">活跃 API Key</div>
        <div class="kpi-value">${rt.enabled_keys} <span class="muted xs">/ ${rt.total_keys}</span></div>
        <div class="kpi-sub">缓存模型 ${rt.cached_models_count} 个</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">实时并发</div>
        <div class="kpi-value">${rt.active_turns} <span class="muted xs">/ ${rt.max_concurrent}</span></div>
        <div class="progress-bar"><div class="progress-fill" style="width:${concPct}%"></div></div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">请求数 (${stats.window_hours}h)</div>
        <div class="kpi-value">${fmtNum(s.total_requests)}</div>
        <div class="kpi-sub">成功率 ${successRate}% · 异常 ${fmtNum(s.error_requests)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Token 消耗 (${stats.window_hours}h)</div>
        <div class="kpi-value">${fmtNum(s.total_tokens)}</div>
        <div class="kpi-sub">输入 ${fmtNum(s.prompt_tokens)} · 输出 ${fmtNum(s.completion_tokens)} · 缓存 ${fmtNum(s.cached_tokens)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">平均延迟</div>
        <div class="kpi-value">${fmtNum(s.avg_latency_ms)} <span class="muted xs">ms</span></div>
        <div class="kpi-sub">单轮超时 ${rt.turn_timeout}s</div>
      </div>
    `;

    renderTimeline(stats.timeline || []);
    renderBreakdown("by-key-list", stats.by_key || [], "key_name");
    renderBreakdown("by-model-list", stats.by_model || [], "model");
  }

  function renderTimeline(points) {
    const box = $("timeline-chart");
    if (!points.length) {
      box.innerHTML = `<div class="muted xs">当前时间窗口暂无调用数据</div>`;
      return;
    }
    const w = 800;
    const h = 165;
    const padL = 36;
    const padR = 12;
    const padT = 14;
    const padB = 26;
    const maxVal = Math.max(1, ...points.map((p) => p.requests));
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;
    const step = plotW / points.length;
    const barW = Math.max(4, Math.min(28, step * 0.62));

    let bars = "";
    let labels = "";
    points.forEach((p, i) => {
      const x = padL + i * step + (step - barW) / 2;
      const totalH = (p.requests / maxVal) * plotH;
      const errH = (p.errors / maxVal) * plotH;
      const okH = Math.max(0, totalH - errH);
      const yOk = padT + plotH - totalH;
      const yErr = padT + plotH - errH;
      const d = new Date(p.bucket);
      const label = `${String(d.getMonth() + 1).padStart(2, "0")}/${String(d.getDate()).padStart(2, "0")} ${String(d.getHours()).padStart(2, "0")}:00`;
      bars += `<g>
        <title>${escHtml(label)} · 请求 ${p.requests} (异常 ${p.errors}) · Tokens ${fmtNum(p.total_tokens)}</title>
        <rect x="${x.toFixed(1)}" y="${yOk.toFixed(1)}" width="${barW.toFixed(1)}" height="${okH.toFixed(1)}" rx="3" fill="#38bdf8" />
        ${errH > 0 ? `<rect x="${x.toFixed(1)}" y="${yErr.toFixed(1)}" width="${barW.toFixed(1)}" height="${errH.toFixed(1)}" rx="2" fill="#ef4444" />` : ""}
      </g>`;
      if (points.length <= 12 || i % Math.ceil(points.length / 8) === 0 || i === points.length - 1) {
        const shortLbl = `${String(d.getHours()).padStart(2, "0")}:00`;
        labels += `<text x="${(x + barW / 2).toFixed(1)}" y="${h - 6}" text-anchor="middle" fill="#8b9bb4" font-size="10">${shortLbl}</text>`;
      }
    });

    box.innerHTML = `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">
      <line x1="${padL}" y1="${padT + plotH}" x2="${w - padR}" y2="${padT + plotH}" stroke="#243047" />
      <text x="${padL - 6}" y="${padT + 8}" text-anchor="end" fill="#8b9bb4" font-size="10">${maxVal}</text>
      <text x="${padL - 6}" y="${padT + plotH}" text-anchor="end" fill="#8b9bb4" font-size="10">0</text>
      ${bars}
      ${labels}
    </svg>`;
  }

  function renderBreakdown(elId, rows, nameField) {
    const el = $(elId);
    if (!rows.length) {
      el.innerHTML = `<div class="muted xs">暂无数据</div>`;
      return;
    }
    const maxReq = Math.max(1, ...rows.map((r) => r.requests));
    el.innerHTML = rows
      .map((r) => {
        const pct = Math.max(3, Math.round((r.requests / maxReq) * 100));
        return `<div class="breakdown-item">
          <div class="breakdown-top">
            <span class="breakdown-name">${escHtml(r[nameField])}</span>
            <span class="muted xs">${fmtNum(r.requests)} 次 · ${fmtNum(r.total_tokens)} tok · ${r.avg_latency_ms}ms${r.errors ? ` · 异常 ${r.errors}` : ""}</span>
          </div>
          <div class="breakdown-bar"><div class="breakdown-fill" style="width:${pct}%"></div></div>
        </div>`;
      })
      .join("");
  }

  // ---------- Models ----------
  async function ensureModelsLoaded(forceRefresh = false) {
    if (!forceRefresh && state.models.length > 0) {
      renderModels();
      return;
    }
    try {
      const btn = $("models-refresh-btn");
      btn.disabled = true;
      btn.textContent = "探测中...";
      const data = await api(`/admin/api/models${forceRefresh ? "?refresh=1" : ""}`);
      state.models = data.models || [];
      renderModels();
      populateModelSelects();
      if (forceRefresh) toast(`已刷新 ${state.models.length} 个模型`);
    } catch (err) {
      $("models-grid").innerHTML = `<div class="form-error">模型探测失败：${escHtml(err.message)}</div>`;
    } finally {
      const btn = $("models-refresh-btn");
      btn.disabled = false;
      btn.textContent = "强制刷新模型";
    }
  }

  function renderModels() {
    const grid = $("models-grid");
    if (!state.models.length) {
      grid.innerHTML = `<div class="muted xs">暂无可用模型</div>`;
      return;
    }
    const canPlayground = hasPerm("playground");
    grid.innerHTML = state.models
      .map(
        (m) => `<div class="model-card" ${canPlayground ? `data-try-model="${escHtml(m.id)}"` : 'style="cursor:default"'}>
          <div class="model-id">${escHtml(m.id)}</div>
          <div class="model-name">${escHtml(m.name || m.id)}</div>
          ${m.description ? `<div class="model-desc">${escHtml(m.description)}</div>` : ""}
        </div>`
      )
      .join("");
    if (canPlayground) {
      grid.querySelectorAll("[data-try-model]").forEach((card) => {
        card.addEventListener("click", () => {
          const id = card.getAttribute("data-try-model");
          populateModelSelects();
          $("pg-model").value = id;
          switchTab("playground");
        });
      });
    }
  }

  function populateModelSelects() {
    const pgSel = $("pg-model");
    const prevPg = pgSel.value;
    pgSel.innerHTML = state.models
      .map((m) => `<option value="${escHtml(m.id)}">${escHtml(m.id)}</option>`)
      .join("");
    if (prevPg && state.models.some((m) => m.id === prevPg)) {
      pgSel.value = prevPg;
    }

    const logSel = $("log-filter-model");
    const prevLog = logSel.value;
    logSel.innerHTML =
      `<option value="">全部模型</option>` +
      state.models
        .map((m) => `<option value="${escHtml(m.id)}">${escHtml(m.id)}</option>`)
        .join("");
    logSel.value = prevLog;
  }

  // ---------- Keys ----------
  async function loadKeys() {
    try {
      const data = await api("/admin/api/keys");
      state.keys = data.keys || [];
      renderKeys();
      populateKeyFilter();
    } catch (err) {
      toast(`加载 API Key 失败：${err.message}`, "err");
    }
  }

  function populateKeyFilter() {
    const sel = $("log-filter-key");
    const prev = sel.value;
    const names = [...new Set([...state.keys.map((k) => k.name), "admin-playground"])];
    sel.innerHTML =
      `<option value="">全部调用方</option>` +
      names.map((n) => `<option value="${escHtml(n)}">${escHtml(n)}</option>`).join("");
    sel.value = prev;
  }

  function renderKeys() {
    const tbody = $("keys-tbody");
    const canManage = hasPerm("manage_keys");
    if (!state.keys.length) {
      const emptyMsg = canManage
        ? "暂无 API Key，点击右上角「新建 Key」创建"
        : "暂无 API Key";
      tbody.innerHTML = `<tr><td colspan="8" class="muted" style="text-align:center;padding:28px;">${emptyMsg}</td></tr>`;
      return;
    }
    tbody.innerHTML = state.keys
      .map((k) => {
        const modelsHtml = k.allowed_models?.length
          ? k.allowed_models.map((m) => `<span class="badge badge-info">${escHtml(m)}</span>`).join(" ")
          : `<span class="badge badge-muted">全部模型</span>`;
        const quotaText = `${k.rate_limit_rpm ? `${k.rate_limit_rpm} RPM` : "不限 RPM"} / ${
          k.max_concurrent ? `并发 ${k.max_concurrent}` : "默认并发"
        }${k.active_concurrent ? ` (活跃 ${k.active_concurrent})` : ""}`;
        const statusCell = canManage
          ? `<label class="switch" title="${k.enabled ? "已启用" : "已禁用"}">
              <input type="checkbox" ${k.enabled ? "checked" : ""} data-toggle-key="${k.id}" />
              <span class="slider"></span>
            </label>`
          : `<span class="badge ${k.enabled ? "badge-ok" : "badge-muted"}">${k.enabled ? "已启用" : "已禁用"}</span>`;
        const actionsCell = canManage
          ? `<div class="actions-cell">
              <button class="btn btn-secondary btn-sm" data-edit-key="${k.id}">编辑</button>
              <button class="btn btn-secondary btn-sm" data-rotate-key="${k.id}">轮换</button>
              <button class="btn btn-danger btn-sm" data-delete-key="${k.id}">删除</button>
            </div>`
          : `<div class="actions-cell"><span class="muted xs">只读</span></div>`;
        return `<tr>
          <td>
            <div style="font-weight:600">${escHtml(k.name)}</div>
            ${k.note ? `<div class="muted xs">${escHtml(k.note)}</div>` : ""}
          </td>
          <td>${statusCell}</td>
          <td><code>${escHtml(k.key_prefix)}</code></td>
          <td style="max-width:220px;display:flex;flex-wrap:wrap;gap:4px;">${modelsHtml}</td>
          <td class="xs">${escHtml(quotaText)}</td>
          <td class="xs">${fmtNum(k.total_requests)} 次<br/><span class="muted">${fmtNum(k.total_tokens)} tok</span></td>
          <td class="xs muted">${fmtTime(k.last_used_at)}</td>
          <td>${actionsCell}</td>
        </tr>`;
      })
      .join("");

    if (!canManage) return;

    tbody.querySelectorAll("[data-toggle-key]").forEach((cb) => {
      cb.addEventListener("change", async () => {
        const id = Number(cb.getAttribute("data-toggle-key"));
        try {
          await api(`/admin/api/keys/${id}`, {
            method: "PATCH",
            body: { enabled: cb.checked },
          });
          toast(cb.checked ? "已启用 Key" : "已禁用 Key");
          loadKeys();
        } catch (err) {
          cb.checked = !cb.checked;
          toast(`操作失败：${err.message}`, "err");
        }
      });
    });

    tbody.querySelectorAll("[data-edit-key]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = Number(btn.getAttribute("data-edit-key"));
        const key = state.keys.find((x) => x.id === id);
        if (key) openKeyModal(key);
      });
    });

    tbody.querySelectorAll("[data-rotate-key]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const id = Number(btn.getAttribute("data-rotate-key"));
        const key = state.keys.find((x) => x.id === id);
        if (!confirm(`确定轮换「${key?.name}」的密钥？旧密钥将立即失效。`)) return;
        try {
          const res = await api(`/admin/api/keys/${id}/rotate`, { method: "POST" });
          showSecretModal(`已轮换密钥：${res.key.name}`, res.secret);
          loadKeys();
        } catch (err) {
          toast(`轮换失败：${err.message}`, "err");
        }
      });
    });

    tbody.querySelectorAll("[data-delete-key]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const id = Number(btn.getAttribute("data-delete-key"));
        const key = state.keys.find((x) => x.id === id);
        if (!confirm(`确定删除「${key?.name}」？使用该 Key 的服务将立即失去访问权限（历史日志会保留）。`)) return;
        try {
          await api(`/admin/api/keys/${id}`, { method: "DELETE" });
          toast("已删除 API Key");
          loadKeys();
        } catch (err) {
          toast(`删除失败：${err.message}`, "err");
        }
      });
    });
  }

  async function openKeyModal(key = null) {
    await ensureModelsLoaded();
    $("key-form-error").classList.add("hidden");
    $("key-edit-id").value = key ? String(key.id) : "";
    $("key-modal-title").textContent = key ? `编辑 API Key：${key.name}` : "新建 API Key";
    $("key-name").value = key ? key.name : "";
    $("key-note").value = key ? key.note || "" : "";
    $("key-rpm").value = key && key.rate_limit_rpm ? String(key.rate_limit_rpm) : "";
    $("key-concurrent").value = key && key.max_concurrent ? String(key.max_concurrent) : "";
    $("key-enabled").checked = key ? Boolean(key.enabled) : true;

    const selected = new Set(key?.allowed_models || []);
    const allModels = [...new Set([...state.models.map((m) => m.id), ...selected])];
    $("key-models-checklist").innerHTML = allModels.length
      ? allModels
          .map(
            (id) => `<label><input type="checkbox" value="${escHtml(id)}" ${
              selected.has(id) ? "checked" : ""
            } /><span>${escHtml(id)}</span></label>`
          )
          .join("")
      : `<span class="muted xs">尚未加载到模型列表</span>`;

    $("key-modal").classList.remove("hidden");
    $("key-name").focus();
  }

  function showSecretModal(title, secret) {
    $("secret-modal-title").textContent = title;
    $("secret-value").value = secret;
    const baseUrl = $("internal-base-url").textContent || "http://172.18.0.1:18080/v1";
    $("secret-curl").textContent = `curl -sS ${baseUrl}/models \\\n  -H "Authorization: Bearer ${secret}"`;
    $("secret-modal").classList.remove("hidden");
  }

  // ---------- Logs ----------
  async function loadLogs(resetOffset = false) {
    if (resetOffset) state.logsOffset = 0;
    try {
      if (!state.keys.length) {
        const kd = await api("/admin/api/keys");
        state.keys = kd.keys || [];
        populateKeyFilter();
      }
      await ensureModelsLoaded();

      const params = new URLSearchParams();
      const kn = $("log-filter-key").value;
      const md = $("log-filter-model").value;
      const st = $("log-filter-status").value;
      if (kn) params.set("key_name", kn);
      if (md) params.set("model", md);
      if (st) params.set("status", st);
      params.set("limit", String(state.logsLimit));
      params.set("offset", String(state.logsOffset));

      const data = await api(`/admin/api/logs?${params.toString()}`);
      state.logsTotal = data.total || 0;
      renderLogs(data.logs || []);
    } catch (err) {
      toast(`加载日志失败：${err.message}`, "err");
    }
  }

  function renderLogs(logs) {
    $("logs-total-label").textContent = `共 ${fmtNum(state.logsTotal)} 条记录`;
    const page = Math.floor(state.logsOffset / state.logsLimit) + 1;
    const totalPages = Math.max(1, Math.ceil(state.logsTotal / state.logsLimit));
    $("logs-page-info").textContent = `第 ${page} / ${totalPages} 页`;
    $("logs-prev").disabled = state.logsOffset <= 0;
    $("logs-next").disabled = state.logsOffset + state.logsLimit >= state.logsTotal;

    const tbody = $("logs-tbody");
    if (!logs.length) {
      tbody.innerHTML = `<tr><td colspan="8" class="muted" style="text-align:center;padding:28px;">暂无匹配的调用日志</td></tr>`;
      return;
    }
    tbody.innerHTML = logs
      .map((l) => {
        const badgeCls =
          l.status_code >= 200 && l.status_code < 300
            ? "badge-ok"
            : l.status_code === 429 || l.status_code === 403
            ? "badge-warn"
            : "badge-err";
        const tokText =
          l.total_tokens || l.prompt_tokens || l.completion_tokens
            ? `${fmtNum(l.prompt_tokens)} / ${fmtNum(l.completion_tokens)} / ${fmtNum(l.cached_tokens)}`
            : "-";
        const detail = l.error_message
          ? `<span class="err-text" title="${escHtml(l.error_message)}">${escHtml(l.error_message)}</span>`
          : l.finish_reason
          ? `<span class="badge badge-muted">${escHtml(l.finish_reason)}</span>`
          : "-";
        return `<tr>
          <td class="xs muted" style="white-space:nowrap">${fmtTime(l.created_at)}</td>
          <td><code>${escHtml(l.key_name)}</code></td>
          <td class="xs">${escHtml(l.endpoint)}${l.stream ? ' <span class="badge badge-info">SSE</span>' : ""}</td>
          <td class="xs">${l.model ? `<code>${escHtml(l.model)}</code>` : "-"}</td>
          <td><span class="badge ${badgeCls}">${l.status_code}</span></td>
          <td class="xs">${fmtNum(l.latency_ms)} ms</td>
          <td class="xs">${tokText}</td>
          <td class="xs">${detail}</td>
        </tr>`;
      })
      .join("");
  }

  // ---------- Playground ----------
  function renderPlayground() {
    const box = $("pg-messages");
    if (!state.pgMessages.length) {
      box.innerHTML = `<div class="pg-empty">选择模型并在下方输入消息即可开始测试。</div>`;
      return;
    }
    box.innerHTML = state.pgMessages
      .map((m) => {
        if (m.role === "user") {
          return `<div class="msg msg-user">${escHtml(m.content)}</div>`;
        }
        if (m.error) {
          return `<div class="msg msg-error">错误：${escHtml(m.error)}</div>`;
        }
        const thought = m.reasoning
          ? `<details class="msg-thought"><summary>思考过程</summary><div>${escHtml(m.reasoning)}</div></details>`
          : "";
        const meta = m.meta ? `<div class="msg-meta">${escHtml(m.meta)}</div>` : "";
        return `<div class="msg msg-assistant">${thought}<div>${escHtml(m.content || (m.streaming ? "思考中..." : ""))}</div>${meta}</div>`;
      })
      .join("");
    box.scrollTop = box.scrollHeight;
  }

  async function sendPlaygroundMessage() {
    const inputEl = $("pg-input");
    const text = inputEl.value.trim();
    if (!text) return;
    const model = $("pg-model").value;
    if (!model) {
      toast("请先等待模型列表加载完成", "err");
      return;
    }

    inputEl.value = "";
    const stream = $("pg-stream").checked;
    const systemPrompt = $("pg-system").value.trim();

    const apiMessages = [];
    if (systemPrompt) apiMessages.push({ role: "system", content: systemPrompt });
    state.pgMessages.forEach((m) => {
      if (!m.error && (m.role === "user" || m.role === "assistant")) {
        apiMessages.push({ role: m.role, content: m.content });
      }
    });
    apiMessages.push({ role: "user", content: text });

    state.pgMessages.push({ role: "user", content: text });
    const assistantMsg = {
      role: "assistant",
      content: "",
      reasoning: "",
      meta: "",
      streaming: true,
    };
    state.pgMessages.push(assistantMsg);
    renderPlayground();

    const t0 = performance.now();
    const abort = new AbortController();
    state.pgAbort = abort;
    $("pg-send").disabled = true;
    $("pg-stop").classList.remove("hidden");

    try {
      const res = await fetch("/admin/api/playground/chat", {
        method: "POST",
        headers: {
          Accept: stream ? "text/event-stream, application/json" : "application/json",
          "Content-Type": "application/json",
          "X-Requested-With": "fetch",
        },
        credentials: "same-origin",
        signal: abort.signal,
        body: JSON.stringify({
          model,
          stream,
          messages: apiMessages,
        }),
      });

      if (res.status === 401) {
        const errData = await res.json().catch(() => ({}));
        redirectToVouchLogin(errData.vouch_public_url);
        return;
      }

      if (!res.ok) {
        const errData = await res.json().catch(() => ({}));
        throw new Error(errData.error?.message || errData.error || `HTTP ${res.status}`);
      }

      let usage = null;
      let resolvedModel = model;

      if (stream) {
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buf = "";
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buf += decoder.decode(value, { stream: true });
          const lines = buf.split("\n");
          buf = lines.pop() || "";
          for (const rawLine of lines) {
            const line = rawLine.trim();
            if (!line.startsWith("data:")) continue;
            const payload = line.slice(5).trim();
            if (!payload || payload === "[DONE]") continue;
            try {
              const obj = JSON.parse(payload);
              if (obj.error) throw new Error(obj.error.message || "Stream error");
              if (obj.model) resolvedModel = obj.model;
              if (obj.usage) usage = obj.usage;
              const delta = obj.choices?.[0]?.delta;
              if (delta?.reasoning_content) assistantMsg.reasoning += delta.reasoning_content;
              if (delta?.content) assistantMsg.content += delta.content;
              renderPlayground();
            } catch (e) {
              if (e.message !== "Unexpected end of JSON input") throw e;
            }
          }
        }
      } else {
        const data = await res.json();
        resolvedModel = data.model || model;
        usage = data.usage || null;
        const msg = data.choices?.[0]?.message || {};
        assistantMsg.content = msg.content || "";
        assistantMsg.reasoning = msg.reasoning_content || "";
      }

      const elapsed = Math.round(performance.now() - t0);
      const tokStr = usage
        ? ` · in ${usage.prompt_tokens || 0} / out ${usage.completion_tokens || 0} / total ${usage.total_tokens || 0}`
        : "";
      assistantMsg.meta = `${resolvedModel} · ${elapsed} ms${tokStr}`;
    } catch (err) {
      if (err.name === "AbortError") {
        assistantMsg.meta = "已手动停止";
      } else {
        assistantMsg.error = err.message;
      }
    } finally {
      assistantMsg.streaming = false;
      state.pgAbort = null;
      $("pg-send").disabled = false;
      $("pg-stop").classList.add("hidden");
      renderPlayground();
    }
  }

  // ---------- Event Wiring ----------
  function initEvents() {
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    document.querySelectorAll("[data-close-modal]").forEach((btn) => {
      btn.addEventListener("click", () => {
        $(btn.getAttribute("data-close-modal")).classList.add("hidden");
      });
    });

    document.querySelectorAll(".modal-backdrop").forEach((bd) => {
      bd.addEventListener("click", () => bd.parentElement.classList.add("hidden"));
    });

    $("vouch-portal-btn").addEventListener("click", () => {
      const base = (state.vouchPublicUrl || "https://auth.wecan.wang").replace(/\/+$/, "");
      window.location.href = `${base}/portal`;
    });

    $("overview-hours").addEventListener("change", loadOverview);
    $("overview-refresh").addEventListener("click", loadOverview);
    $("models-refresh-btn").addEventListener("click", () => ensureModelsLoaded(true));

    $("keys-refresh").addEventListener("click", loadKeys);
    $("create-key-btn").addEventListener("click", () => openKeyModal(null));
    $("copy-base-url").addEventListener("click", async () => {
      await navigator.clipboard.writeText($("internal-base-url").textContent);
      toast("已复制内网 Base URL");
    });

    $("key-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const errEl = $("key-form-error");
      errEl.classList.add("hidden");
      const editId = $("key-edit-id").value;
      const checkedModels = Array.from(
        $("key-models-checklist").querySelectorAll("input:checked")
      ).map((el) => el.value);
      const body = {
        name: $("key-name").value.trim(),
        note: $("key-note").value.trim(),
        rate_limit_rpm: $("key-rpm").value ? Number($("key-rpm").value) : null,
        max_concurrent: $("key-concurrent").value ? Number($("key-concurrent").value) : null,
        allowed_models: checkedModels,
        enabled: $("key-enabled").checked,
      };
      $("key-save-btn").disabled = true;
      try {
        if (editId) {
          await api(`/admin/api/keys/${editId}`, { method: "PATCH", body });
          $("key-modal").classList.add("hidden");
          toast("已更新 API Key 配置");
        } else {
          const res = await api("/admin/api/keys", { method: "POST", body });
          $("key-modal").classList.add("hidden");
          showSecretModal(`已创建 API Key：${res.key.name}`, res.secret);
        }
        loadKeys();
      } catch (err) {
        errEl.textContent = err.message;
        errEl.classList.remove("hidden");
      } finally {
        $("key-save-btn").disabled = false;
      }
    });

    $("copy-secret-btn").addEventListener("click", async () => {
      await navigator.clipboard.writeText($("secret-value").value);
      toast("已复制 API Key");
    });

    $("copy-curl-btn").addEventListener("click", async () => {
      await navigator.clipboard.writeText($("secret-curl").textContent);
      toast("已复制 curl 命令");
    });

    $("logs-refresh").addEventListener("click", () => loadLogs(true));
    $("log-filter-key").addEventListener("change", () => loadLogs(true));
    $("log-filter-model").addEventListener("change", () => loadLogs(true));
    $("log-filter-status").addEventListener("change", () => loadLogs(true));
    $("logs-prev").addEventListener("click", () => {
      state.logsOffset = Math.max(0, state.logsOffset - state.logsLimit);
      loadLogs(false);
    });
    $("logs-next").addEventListener("click", () => {
      state.logsOffset += state.logsLimit;
      loadLogs(false);
    });

    $("pg-form").addEventListener("submit", (e) => {
      e.preventDefault();
      sendPlaygroundMessage();
    });
    $("pg-input").addEventListener("keydown", (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
        e.preventDefault();
        sendPlaygroundMessage();
      }
    });
    $("pg-stop").addEventListener("click", () => {
      if (state.pgAbort) state.pgAbort.abort();
    });
    $("pg-clear").addEventListener("click", () => {
      state.pgMessages = [];
      renderPlayground();
    });
  }

  async function boot() {
    initEvents();
    try {
      const me = await api("/api/me");
      if (me.vouch_public_url) {
        state.vouchPublicUrl = me.vouch_public_url;
      }
      state.user = me.user || null;
      renderUser(state.user);
      applyPermissions();
      showApp();
      if (!hasPerm("read")) {
        toast(`当前角色 (${state.user?.role || "unknown"}) 无访问权限，请联系管理员调整 Vouch 授权`, "err");
        return;
      }
      switchTab("overview");
    } catch (err) {
      toast(`身份校验失败：${err.message}`, "err");
    }
  }

  boot();
})();
