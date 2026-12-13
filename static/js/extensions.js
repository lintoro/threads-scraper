/**
 * Threads Scraper v3.0 擴充分頁導覽、數據視覺化圖表與整合報表匯出模組
 * - 管理頂部四分頁切換（accounts / trends / replies / analytics）與 location.hash 同步
 * - 驅動分頁 4 本地統計引擎查詢、6 大視覺化圖表渲染、爆文 Top 10 與四格式 POST 報表下載
 * - 零外部依賴、嚴格相容 CSP，全面使用原生 DOM API 建立節點
 */
(() => {
  "use strict";

  const VALID_TABS = ["accounts", "trends", "replies", "analytics"];
  let currentTab = "accounts";
  let tabsInitialized = false;

  const analyticsState = {
    initialized: false,
    loading: false,
    exporting: false,
    sourceType: "account",
    sourceId: "",
    stats: null,
    timelineMetric: "post_count",
    keywordMetric: "count",
    llmReportMarkdown: null
  };

  const $ = (id) => document.getElementById(id);

  /**
   * 僅放行 http:// 與 https:// 安全網址
   * @param {unknown} raw
   * @returns {string|null}
   */
  function safeHttpUrl(raw) {
    if (typeof raw !== "string" || !raw.trim()) return null;
    try {
      const parsed = new URL(raw.trim());
      return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
    } catch (_) {
      return null;
    }
  }

  /**
   * 格式化整數或浮點數顯示
   * @param {unknown} val
   * @param {number} [maxDecimals]
   * @returns {string}
   */
  function formatMetric(val, maxDecimals = 1) {
    const num = Number(val);
    if (!Number.isFinite(num)) return "0";
    if (Number.isInteger(num)) return num.toLocaleString();
    return num.toLocaleString(undefined, {
      minimumFractionDigits: 0,
      maximumFractionDigits: maxDecimals
    });
  }

  /**
   * 顯示共用頂部通知訊息
   * @param {"error"|"success"|"info"} type
   * @param {string} message
   */
  function showGlobalAlert(type, message) {
    const box = $("alert-box");
    const msg = $("alert-msg");
    if (!box || !msg) return;
    box.className = `alert ${type}`;
    msg.textContent = message;
  }

  /**
   * 隱藏共用頂部通知訊息
   */
  function hideGlobalAlert() {
    const box = $("alert-box");
    if (box) box.className = "alert hidden";
  }

  /**
   * 傳送本機 API JSON 請求（寫入操作自動附上 X-Requested-With 防護標頭）
   * @param {string} url
   * @param {RequestInit} [options]
   */
  async function apiJson(url, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const headers = Object.assign({}, options.headers || {});
    if (["POST", "DELETE", "PUT", "PATCH"].includes(method)) {
      headers["X-Requested-With"] = "XMLHttpRequest";
    }
    if (options.body && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(url, Object.assign({}, options, { method, headers }));
    let payload = null;
    if ((resp.headers.get("content-type") || "").includes("application/json")) {
      try {
        payload = await resp.json();
      } catch (_) {
        payload = null;
      }
    }
    if (!resp.ok) {
      const detail = payload && payload.detail ? payload.detail : `請求失敗（HTTP ${resp.status}）`;
      const err = new Error(detail);
      err.status = resp.status;
      err.code = payload && payload.code ? payload.code : "";
      throw err;
    }
    return payload;
  }

  /**
   * 正規化分頁名稱，支援 "#trends"、"tab-trends"、"panel-tab-trends" 等格式
   * @param {unknown} raw
   * @returns {string|null}
   */
  function normalizeTabName(raw) {
    if (typeof raw !== "string") return null;
    let cleaned = raw.trim().replace(/^#+/, "").toLowerCase();
    if (cleaned.startsWith("panel-tab-")) {
      cleaned = cleaned.slice("panel-tab-".length);
    } else if (cleaned.startsWith("tab-")) {
      cleaned = cleaned.slice("tab-".length);
    }
    return VALID_TABS.includes(cleaned) ? cleaned : null;
  }

  /**
   * 切換至指定主分頁，更新導覽按鈕狀態、面板顯隱與網址 Hash
   * @param {string} tabName
   * @param {{ updateHash?: boolean }} [options]
   * @returns {boolean}
   */
  function switchTo(tabName, options = {}) {
    const target = normalizeTabName(tabName);
    if (!target) return false;

    const { updateHash = true } = options || {};
    currentTab = target;

    const navButtons = document.querySelectorAll(".main-tab-btn[data-main-tab]");
    navButtons.forEach((btn) => {
      const btnTab = btn.getAttribute("data-main-tab");
      const isActive = btnTab === target;
      btn.classList.toggle("active", isActive);
      btn.setAttribute("aria-selected", isActive ? "true" : "false");
    });

    VALID_TABS.forEach((name) => {
      const panel = document.getElementById(`panel-tab-${name}`);
      if (panel) {
        panel.classList.toggle("hidden", name !== target);
      }
    });

    if (updateHash) {
      const nextHash = `#${target}`;
      if (window.location.hash !== nextHash) {
        window.location.hash = nextHash;
      }
    }

    window.dispatchEvent(
      new CustomEvent("threads:tab-changed", {
        detail: { tab: target }
      })
    );
    return true;
  }

  /**
   * 根據目前 location.hash 恢復分頁狀態
   */
  function syncFromHash() {
    const parsed = normalizeTabName(window.location.hash);
    if (parsed) {
      if (parsed !== currentTab || !tabsInitialized) {
        switchTo(parsed, { updateHash: false });
      }
    } else if (!tabsInitialized) {
      switchTo("accounts", { updateHash: false });
    }
  }

  /**
   * 依選擇的來源類型切換下拉選單或文字輸入框
   */
  function syncSourceTypeInputs() {
    const typeSelect = $("analytics-source-type");
    const accWrap = $("analytics-account-wrap");
    const customWrap = $("analytics-custom-wrap");
    const customLabel = $("analytics-custom-label");
    const customInput = $("analytics-source-input");
    if (!typeSelect || !accWrap || !customWrap) return;

    const st = typeSelect.value || "account";
    analyticsState.sourceType = st;
    if (st === "account") {
      accWrap.classList.remove("hidden");
      customWrap.classList.add("hidden");
    } else {
      accWrap.classList.add("hidden");
      customWrap.classList.remove("hidden");
      if (customLabel && customInput) {
        if (st === "trend") {
          customLabel.textContent = "選擇趨勢或關注關鍵字";
          customInput.placeholder = "或手動輸入已擷取的關鍵字（例如 AI 或 #Threads）...";
        } else {
          customLabel.textContent = "選擇單篇回應快取 (post_code)";
          customInput.placeholder = "或手動輸入貼文代碼（例如 C8abc123XYZ）...";
        }
      }
      refreshAnalyticsCustomSources(st);
    }
  }

  /**
   * 依來源類型（trend / replies）從後端載入已存快取並填入下拉選單
   * @param {"trend"|"replies"} sourceType
   * @param {string} [preferredId]
   * @returns {Promise<string>}
   */
  async function refreshAnalyticsCustomSources(sourceType, preferredId = "") {
    const selectEl = $("analytics-custom-select");
    const inputEl = $("analytics-source-input");
    if (!selectEl) return "";

    const prevVal = preferredId || (inputEl ? inputEl.value.trim() : "") || selectEl.value || "";
    try {
      let options = [];
      if (sourceType === "trend") {
        const data = await apiJson("/api/trends");
        const kws = Array.isArray(data && data.keywords) ? data.keywords : [];
        options = kws
          .filter((k) => k && k.keyword)
          .map((k) => {
            const topCnt = Array.isArray(k.posts_top) ? k.posts_top.length : 0;
            const recCnt = Array.isArray(k.posts_recent) ? k.posts_recent.length : 0;
            return {
              value: String(k.keyword).trim(),
              label: `${k.keyword}（熱門 ${topCnt} / 最新 ${recCnt}）`
            };
          });
      } else if (sourceType === "replies") {
        const items = await apiJson("/api/replies");
        const list = Array.isArray(items) ? items : [];
        options = list
          .filter((it) => it && it.post_code)
          .map((it) => {
            const author = it.author ? `@${it.author}` : "未知作者";
            const preview = String(it.post_text_preview || "").slice(0, 22);
            const cnt = Number(it.total_replies ?? 0);
            return {
              value: String(it.post_code).trim(),
              label: `${author}｜${preview || it.post_code}（${cnt} 則）`
            };
          });
      }

      if (options.length === 0) {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = sourceType === "trend" ? "目前尚無趨勢／關鍵字快取" : "目前尚無單篇回應快取";
        selectEl.replaceChildren(opt);
        return "";
      }

      const frag = document.createDocumentFragment();
      let matched = "";
      for (const item of options) {
        const opt = document.createElement("option");
        opt.value = item.value;
        opt.textContent = item.label;
        if (prevVal && item.value.toLowerCase() === prevVal.toLowerCase()) {
          matched = item.value;
        }
        frag.appendChild(opt);
      }
      selectEl.replaceChildren(frag);
      const chosen = matched || options[0].value;
      selectEl.value = chosen;
      if (inputEl && (!preferredId || matched)) {
        inputEl.value = chosen;
      }
      return chosen;
    } catch (_) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "載入快取清單失敗";
      selectEl.replaceChildren(opt);
      return "";
    }
  }

  /**
   * 從 /api/accounts 載入已存帳號清單並填入分頁 4 下拉選單
   * @param {string} [preferredUsername]
   * @returns {Promise<string>} 目前選中的帳號名稱
   */
  async function refreshAnalyticsAccounts(preferredUsername = "") {
    const selectEl = $("analytics-account-select");
    if (!selectEl) return "";

    const prevVal = preferredUsername || selectEl.value || "";
    try {
      const accounts = await apiJson("/api/accounts");
      const list = Array.isArray(accounts) ? accounts : [];
      if (list.length === 0) {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "目前尚無已存帳號快取";
        selectEl.replaceChildren(opt);
        return "";
      }

      const frag = document.createDocumentFragment();
      let matched = "";
      for (const acc of list) {
        const uname = String(acc.username || "").trim();
        if (!uname) continue;
        const opt = document.createElement("option");
        opt.value = uname;
        const count = Number(acc.total_posts ?? 0).toLocaleString();
        opt.textContent = `@${uname}（${count} 篇）`;
        if (prevVal && uname.toLowerCase() === prevVal.toLowerCase()) {
          matched = uname;
        }
        frag.appendChild(opt);
      }
      selectEl.replaceChildren(frag);
      const chosen = matched || String(list[0].username || "");
      selectEl.value = chosen;
      return chosen;
    } catch (err) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "載入帳號清單失敗";
      selectEl.replaceChildren(opt);
      showGlobalAlert("error", `讀取帳號清單失敗：${err.message}`);
      return "";
    }
  }

  /**
   * 渲染時間趨勢折線圖（支援切換發文篇數 / 平均互動分）
   */
  function renderTimelineSection() {
    const container = $("chart-timeline");
    const stats = analyticsState.stats;
    if (!container || !stats || !window.ThreadsCharts) return;

    const metric = analyticsState.timelineMetric === "avg_engagement" ? "avg_engagement" : "post_count";
    const btnCount = $("btn-tl-count");
    const btnAvg = $("btn-tl-avg");
    if (btnCount) btnCount.classList.toggle("btn-primary", metric === "post_count");
    if (btnAvg) btnAvg.classList.toggle("btn-primary", metric === "avg_engagement");

    window.ThreadsCharts.lineChart(container, Array.isArray(stats.timeline) ? stats.timeline : [], {
      xKey: "date",
      yKey: metric,
      label: metric === "avg_engagement" ? "平均互動分" : "發文篇數"
    });
  }

  /**
   * 渲染內容特徵與字數篇幅互動對比橫條圖
   */
  function renderContentCompareSection() {
    const container = $("chart-content-compare");
    const stats = analyticsState.stats;
    if (!container || !stats || !window.ThreadsCharts) return;

    const cc = stats.content_comparison || {};
    const rows = [];
    const pairs = [
      ["text_only", "純文字貼文"],
      ["with_media", "含圖影媒體"],
      ["single_post", "單篇獨立貼文"],
      ["thread_chain", "長串文合併"]
    ];
    for (const [key, title] of pairs) {
      const item = cc[key];
      if (item && typeof item === "object") {
        const cnt = Number(item.count || 0);
        rows.push({
          label: title,
          avg_engagement: Number(item.avg_engagement || 0),
          sub: `(${cnt.toLocaleString()} 篇)`
        });
      }
    }

    const buckets = Array.isArray(stats.word_length_buckets) ? stats.word_length_buckets : [];
    for (const b of buckets) {
      if (!b) continue;
      const cnt = Number(b.count || 0);
      rows.push({
        label: `篇幅 ${b.label || "-"}`,
        avg_engagement: Number(b.avg_engagement || 0),
        sub: `(${cnt.toLocaleString()} 篇)`
      });
    }

    const hasAnySample = rows.some((r) => r.sub !== "(0 篇)");
    window.ThreadsCharts.barList(container, hasAnySample ? rows : [], {
      valueKey: "avg_engagement",
      labelKey: "label",
      subKey: "sub",
      unit: "分"
    });
  }

  /**
   * 渲染高頻詞彙 Top 20 橫條圖（支援切換出現次數 / 平均互動分）
   */
  function renderTopKeywordsSection() {
    const container = $("chart-top-keywords");
    const stats = analyticsState.stats;
    if (!container || !stats || !window.ThreadsCharts) return;

    const metric = analyticsState.keywordMetric === "avg_engagement" ? "avg_engagement" : "count";
    const btnCount = $("btn-kw-count");
    const btnAvg = $("btn-kw-avg");
    if (btnCount) btnCount.classList.toggle("btn-primary", metric === "count");
    if (btnAvg) btnAvg.classList.toggle("btn-primary", metric === "avg_engagement");

    const rawList = Array.isArray(stats.top_keywords) ? stats.top_keywords : [];
    const items = rawList.map((kw, idx) => {
      const count = Number(kw && kw.count) || 0;
      const avg = Number(kw && kw.avg_engagement) || 0;
      return {
        label: `${idx + 1}. ${String((kw && kw.word) ?? "-")}`,
        count,
        avg_engagement: avg,
        sub:
          metric === "avg_engagement"
            ? `(出現 ${count.toLocaleString()} 次)`
            : `(平均互動 ${formatMetric(avg)} 分)`
      };
    });

    if (metric === "avg_engagement") {
      items.sort((a, b) => b.avg_engagement - a.avg_engagement || b.count - a.count);
    }

    window.ThreadsCharts.barList(container, items, {
      valueKey: metric,
      labelKey: "label",
      subKey: "sub",
      unit: metric === "avg_engagement" ? "分" : "次"
    });
  }

  /**
   * 渲染爆文排行榜 Top 10 清單（零動態 HTML 注入）
   * @param {Array<Record<string, unknown>>} topPosts
   */
  function renderTopPostsSection(topPosts) {
    const listEl = $("analytics-top-posts");
    if (!listEl) return;

    if (!Array.isArray(topPosts) || topPosts.length === 0) {
      const empty = document.createElement("div");
      empty.className = "empty-state chart-empty";
      empty.textContent = "目前資料來源尚無可排行的貼文。";
      listEl.replaceChildren(empty);
      return;
    }

    const frag = document.createDocumentFragment();
    topPosts.forEach((post, idx) => {
      const row = document.createElement("article");
      row.className = "top-post-item";

      const head = document.createElement("div");
      head.className = "top-post-head";

      const left = document.createElement("div");
      left.className = "top-post-left";

      const rank = document.createElement("span");
      rank.className = "top-post-rank" + (idx < 3 ? " top-3" : "");
      rank.textContent = `#${idx + 1}`;

      const author = document.createElement("strong");
      author.textContent = post && post.username ? `@${post.username}` : "-";

      const score = document.createElement("span");
      score.className = "top-post-score";
      score.textContent = `互動分 ${formatMetric(post && post.engagement_score)}`;

      const metrics = document.createElement("span");
      metrics.className = "top-post-metrics";
      metrics.textContent = `❤️ ${formatMetric(post && post.likes)} · 💬 ${formatMetric(post && post.replies)} · 🔁 ${formatMetric(post && post.reposts)}`;

      left.append(rank, author, score, metrics);
      head.appendChild(left);

      const safeUrl = safeHttpUrl(post && post.url);
      if (safeUrl) {
        const link = document.createElement("a");
        link.href = safeUrl;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.className = "media-link";
        link.textContent = "查看原貼文 ↗";
        head.appendChild(link);
      }

      const preview = document.createElement("div");
      preview.className = "top-post-preview";
      preview.textContent = String((post && (post.text_preview || post.text)) || "(無文字內容)");

      row.append(head, preview);
      frag.appendChild(row);
    });

    listEl.replaceChildren(frag);
  }

  /**
   * 將後端回傳的完整統計資料渲染至 KPI 與全部圖表元件
   * @param {Record<string, any>} stats
   */
  function renderAnalyticsDashboard(stats) {
    analyticsState.stats = stats;

    const stLabel =
      stats.source_type === "account"
        ? `帳號 @${stats.source_id}`
        : stats.source_type === "trend"
          ? `關鍵字「${stats.source_id}」`
          : `回應集 ${stats.source_id}`;

    const titleEl = $("analytics-title");
    if (titleEl) {
      titleEl.textContent = `數據視覺化 & AI 爆文分析 — ${stLabel}`;
    }

    const emptyEl = $("analytics-empty");
    const contentEl = $("analytics-content");
    const exportBar = $("analytics-export-bar");
    if (emptyEl) emptyEl.classList.add("hidden");
    if (contentEl) contentEl.classList.remove("hidden");
    if (exportBar) exportBar.classList.remove("hidden");

    const ov = stats.overview || {};
    if ($("ana-kpi-posts")) $("ana-kpi-posts").textContent = formatMetric(ov.total_posts ?? 0);
    if ($("ana-kpi-likes")) $("ana-kpi-likes").textContent = formatMetric(ov.total_likes ?? 0);
    if ($("ana-kpi-replies")) $("ana-kpi-replies").textContent = formatMetric(ov.total_replies ?? 0);
    if ($("ana-kpi-reposts")) $("ana-kpi-reposts").textContent = formatMetric(ov.total_reposts ?? 0);
    if ($("ana-kpi-avg")) $("ana-kpi-avg").textContent = formatMetric(ov.avg_engagement ?? 0);
    if ($("ana-kpi-median")) $("ana-kpi-median").textContent = formatMetric(ov.median_engagement ?? 0);

    if (window.ThreadsCharts) {
      renderTimelineSection();

      const scatterEl = $("chart-scatter");
      if (scatterEl) {
        window.ThreadsCharts.scatterChart(
          scatterEl,
          Array.isArray(stats.scatter_points) ? stats.scatter_points : [],
          {
            xKey: "char_len",
            yKey: "engagement",
            urlKey: "url",
            xLabel: "字數",
            yLabel: "互動分"
          }
        );
      }

      const heatmapEl = $("chart-heatmap");
      if (heatmapEl) {
        window.ThreadsCharts.heatmap7x24(
          heatmapEl,
          stats.heatmap_7x24,
          stats.heatmap_avg_7x24,
          "count"
        );
      }

      const donutEl = $("chart-donut");
      if (donutEl) {
        window.ThreadsCharts.donutChart(
          donutEl,
          Array.isArray(stats.category_breakdown) ? stats.category_breakdown : []
        );
      }

      renderContentCompareSection();
      renderTopKeywordsSection();
    }

    renderTopPostsSection(Array.isArray(stats.top_posts) ? stats.top_posts : []);
  }

  /**
   * 讀取目前介面選取的 source_type 與 source_id
   * @returns {{ sourceType: string, sourceId: string }}
   */
  function getSelectedSource() {
    const typeEl = $("analytics-source-type");
    const sourceType = (typeEl && typeEl.value) || "account";
    let sourceId = "";
    if (sourceType === "account") {
      const accSelect = $("analytics-account-select");
      sourceId = accSelect ? accSelect.value.trim() : "";
    } else {
      const customInput = $("analytics-source-input");
      sourceId = customInput ? customInput.value.trim() : "";
    }
    return { sourceType, sourceId };
  }

  /**
   * 呼叫 GET /api/analytics/stats 取得本地統計結果並繪製圖表
   * @param {string} sourceType
   * @param {string} sourceId
   */
  async function loadAnalyticsStats(sourceType, sourceId) {
    const cleanedId = String(sourceId || "").trim();
    if (!cleanedId) {
      showGlobalAlert(
        "error",
        sourceType === "account"
          ? "請先選擇要分析的已存帳號（若無帳號請先至「帳號貼文抓取」擷取資料）。"
          : "請輸入要分析的關鍵字或貼文代碼。"
      );
      return;
    }

    const loadBtn = $("btn-analytics-load");
    analyticsState.loading = true;
    if (loadBtn) {
      loadBtn.disabled = true;
      loadBtn.textContent = "統計計算中...";
    }
    hideGlobalAlert();

    try {
      const prevType = analyticsState.sourceType;
      const prevId = analyticsState.sourceId;
      const query = `source_type=${encodeURIComponent(sourceType)}&source_id=${encodeURIComponent(cleanedId)}`;
      const stats = await apiJson(`/api/analytics/stats?${query}`);
      const nextType = stats.source_type || sourceType;
      const nextId = stats.source_id || cleanedId;
      if (prevType !== nextType || prevId !== nextId) {
        analyticsState.llmReportMarkdown = null;
        const rootEl = $("analytics-llm-root");
        if (rootEl) {
          rootEl.className = "empty-state";
          rootEl.textContent = "尚未執行 AI 深度分析。請先載入統計圖表後，點擊「執行 AI 深度分析」按鈕。";
        }
        const statusEl = $("llm-status-text");
        if (statusEl) statusEl.textContent = "";
        const llmAlert = $("llm-alert-box");
        if (llmAlert) {
          llmAlert.style.display = "none";
          llmAlert.textContent = "";
        }
      }
      analyticsState.sourceType = nextType;
      analyticsState.sourceId = nextId;
      renderAnalyticsDashboard(stats);
    } catch (err) {
      showGlobalAlert("error", `載入統計分析失敗：${err.message}`);
    } finally {
      analyticsState.loading = false;
      if (loadBtn) {
        loadBtn.disabled = false;
        loadBtn.textContent = "產生統計圖表";
      }
    }
  }

  /**
   * 從 Content-Disposition 標頭解析下載檔名（優先支援 RFC 5987 UTF-8''）
   * @param {string|null} disposition
   * @param {string} fallback
   * @returns {string}
   */
  function parseContentDispositionFilename(disposition, fallback) {
    if (!disposition) return fallback;
    const utf8Match = disposition.match(/filename\*\s*=\s*UTF-8''([^;\r\n]+)/i);
    if (utf8Match && utf8Match[1]) {
      try {
        const decoded = decodeURIComponent(utf8Match[1].trim().replace(/^["']|["']$/g, ""));
        const clean = decoded.replace(/[\\/]/g, "_").trim();
        if (clean) return clean;
      } catch (_) {
        // 解析失敗時退回傳統 filename
      }
    }
    const plainMatch =
      disposition.match(/filename\s*=\s*"([^"]+)"/i) ||
      disposition.match(/filename\s*=\s*([^;\r\n]+)/i);
    if (plainMatch && plainMatch[1]) {
      const clean = plainMatch[1].trim().replace(/^["']|["']$/g, "").replace(/[\\/]/g, "_");
      if (clean) return clean;
    }
    return fallback;
  }

  /**
   * 透過 POST /api/analytics/export（附帶 X-Requested-With: XMLHttpRequest）下載四格式整合報表
   * @param {"xlsx"|"html"|"md"|"json"} format
   */
  async function handleExportAnalytics(format) {
    if (analyticsState.exporting) return;
    const sourceType = analyticsState.sourceType;
    const sourceId = analyticsState.sourceId;
    if (!sourceId) {
      showGlobalAlert("error", "請先產生統計圖表後再匯出報表。");
      return;
    }

    const exportBtns = Array.from(document.querySelectorAll("[data-analytics-export]"));
    analyticsState.exporting = true;
    exportBtns.forEach((b) => {
      b.disabled = true;
    });
    hideGlobalAlert();

    try {
      const body = {
        source_type: sourceType,
        source_id: sourceId,
        format
      };
      if (analyticsState.llmReportMarkdown) {
        body.llm_report_markdown = analyticsState.llmReportMarkdown;
      }

      const resp = await fetch("/api/analytics/export", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Requested-With": "XMLHttpRequest"
        },
        body: JSON.stringify(body)
      });

      if (!resp.ok) {
        let errDetail = `匯出失敗（HTTP ${resp.status}）`;
        if ((resp.headers.get("content-type") || "").includes("application/json")) {
          try {
            const errJson = await resp.json();
            if (errJson && errJson.detail) errDetail = errJson.detail;
          } catch (_) {
            // 維持預設錯誤訊息
          }
        }
        throw new Error(errDetail);
      }

      const blob = await resp.blob();
      const safeId = sourceId.replace(/[^A-Za-z0-9._-\u4e00-\u9fff]/g, "_") || "report";
      const fallbackName = `threads_analytics_${sourceType}_${safeId}.${format}`;
      const filename = parseContentDispositionFilename(
        resp.headers.get("content-disposition"),
        fallbackName
      );

      const blobUrl = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = blobUrl;
      link.download = filename;
      link.style.display = "none";
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(blobUrl), 1500);
    } catch (err) {
      showGlobalAlert("error", `匯出整合報表失敗：${err.message}`);
    } finally {
      analyticsState.exporting = false;
      exportBtns.forEach((b) => {
        b.disabled = false;
      });
    }
  }

  /**
   * 跨分頁開啟指定來源的統計與 AI 分析（供分頁 1 貼文卡片「統計／AI 分析 →」等按鈕呼叫）
   * @param {"account"|"trend"|"replies"} sourceType
   * @param {string} sourceId
   */
  async function openSource(sourceType, sourceId) {
    const validType = ["account", "trend", "replies"].includes(sourceType) ? sourceType : "account";
    const cleanedId = String(sourceId || "").trim().replace(/^@/, "");

    switchTo("analytics", { updateHash: true });

    const typeEl = $("analytics-source-type");
    if (typeEl) {
      typeEl.value = validType;
    }
    syncSourceTypeInputs();

    if (validType === "account") {
      const selected = await refreshAnalyticsAccounts(cleanedId);
      const target = cleanedId || selected;
      if (target) {
        const selectEl = $("analytics-account-select");
        if (selectEl && Array.from(selectEl.options).some((o) => o.value === target)) {
          selectEl.value = target;
        }
        await loadAnalyticsStats("account", target);
      }
    } else {
      const selectedCustom = await refreshAnalyticsCustomSources(validType, cleanedId);
      const target = cleanedId || selectedCustom;
      const inputEl = $("analytics-source-input");
      if (inputEl && target) inputEl.value = target;
      if (target) {
        await loadAnalyticsStats(validType, target);
      }
    }

    const panel = $("panel-tab-analytics");
    if (panel && typeof panel.scrollIntoView === "function") {
      panel.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }

  /**
   * 初始化分頁 4 事件綁定
   */
  function initAnalyticsPanel() {
    if (analyticsState.initialized) return;
    analyticsState.initialized = true;

    const typeEl = $("analytics-source-type");
    if (typeEl) {
      typeEl.addEventListener("change", () => {
        syncSourceTypeInputs();
      });
    }

    const refreshBtn = $("btn-analytics-refresh");
    if (refreshBtn) {
      refreshBtn.addEventListener("click", async () => {
        const typeEl = $("analytics-source-type");
        const st = (typeEl && typeEl.value) || "account";
        if (st === "account") {
          const chosen = await refreshAnalyticsAccounts();
          if (chosen) {
            await loadAnalyticsStats("account", chosen);
          }
        } else {
          const chosen = await refreshAnalyticsCustomSources(st);
          if (chosen) {
            await loadAnalyticsStats(st, chosen);
          }
        }
      });
    }

    const customSelect = $("analytics-custom-select");
    if (customSelect) {
      customSelect.addEventListener("change", () => {
        const inputEl = $("analytics-source-input");
        if (inputEl) inputEl.value = customSelect.value || "";
      });
    }

    const loadBtn = $("btn-analytics-load");
    if (loadBtn) {
      loadBtn.addEventListener("click", () => {
        const { sourceType, sourceId } = getSelectedSource();
        loadAnalyticsStats(sourceType, sourceId);
      });
    }

    const customInput = $("analytics-source-input");
    if (customInput) {
      customInput.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") {
          ev.preventDefault();
          const { sourceType, sourceId } = getSelectedSource();
          loadAnalyticsStats(sourceType, sourceId);
        }
      });
    }

    const tlCountBtn = $("btn-tl-count");
    const tlAvgBtn = $("btn-tl-avg");
    if (tlCountBtn) {
      tlCountBtn.addEventListener("click", () => {
        if (analyticsState.timelineMetric !== "post_count") {
          analyticsState.timelineMetric = "post_count";
          renderTimelineSection();
        }
      });
    }
    if (tlAvgBtn) {
      tlAvgBtn.addEventListener("click", () => {
        if (analyticsState.timelineMetric !== "avg_engagement") {
          analyticsState.timelineMetric = "avg_engagement";
          renderTimelineSection();
        }
      });
    }

    const kwCountBtn = $("btn-kw-count");
    const kwAvgBtn = $("btn-kw-avg");
    if (kwCountBtn) {
      kwCountBtn.addEventListener("click", () => {
        if (analyticsState.keywordMetric !== "count") {
          analyticsState.keywordMetric = "count";
          renderTopKeywordsSection();
        }
      });
    }
    if (kwAvgBtn) {
      kwAvgBtn.addEventListener("click", () => {
        if (analyticsState.keywordMetric !== "avg_engagement") {
          analyticsState.keywordMetric = "avg_engagement";
          renderTopKeywordsSection();
        }
      });
    }

    document.querySelectorAll("[data-analytics-export]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const fmt = btn.getAttribute("data-analytics-export");
        if (fmt === "xlsx" || fmt === "html" || fmt === "md" || fmt === "json") {
          handleExportAnalytics(fmt);
        }
      });
    });

    window.addEventListener("threads:tab-changed", async (ev) => {
      const tab = ev && ev.detail ? ev.detail.tab : "";
      if (tab === "analytics") {
        const chosen = await refreshAnalyticsAccounts(
          analyticsState.sourceType === "account" ? analyticsState.sourceId : ""
        );
        if (!analyticsState.stats && !analyticsState.loading && analyticsState.sourceType === "account" && chosen) {
          await loadAnalyticsStats("account", chosen);
        } else if (analyticsState.stats) {
          // 分頁由隱藏切回顯示時重繪 Canvas 確保寬度精準
          renderTimelineSection();
          if (window.ThreadsCharts && $("chart-scatter")) {
            window.ThreadsCharts.scatterChart(
              $("chart-scatter"),
              Array.isArray(analyticsState.stats.scatter_points) ? analyticsState.stats.scatter_points : [],
              { xKey: "char_len", yKey: "engagement", urlKey: "url", xLabel: "字數", yLabel: "互動分" }
            );
          }
        }
      }
    });
  }

  /**
   * 綁定頂部導覽按鈕點擊、鍵盤方向鍵切換與 hashchange 監聽
   */
  const repliesState = {
    initialized: false,
    activePostCode: null,
    payload: null,
    page: 1,
    pageSize: 30,
    filteredDepth1: [],
    childrenByParent: new Map(),
    expandedParents: new Set()
  };

  function createSafeExtLink(label, rawUrl, className) {
    const safe = safeHttpUrl(rawUrl);
    if (!safe) return null;
    const a = document.createElement("a");
    a.href = safe;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    if (className) a.className = className;
    a.textContent = label;
    return a;
  }

  function formatReplyTime(iso) {
    if (!iso) return "未知時間";
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return String(iso);
    return dt.toLocaleString("zh-TW", { hour12: false });
  }

  async function refreshRepliesCacheList() {
    const listEl = $("replies-cache-list");
    if (!listEl) return;
    try {
      const items = await apiJson("/api/replies");
      if (!Array.isArray(items) || items.length === 0) {
        const empty = document.createElement("div");
        empty.className = "empty-state";
        empty.textContent = "尚未有已儲存的單篇回應資料。";
        listEl.replaceChildren(empty);
        return;
      }

      const frag = document.createDocumentFragment();
      items.forEach((item) => {
        const card = document.createElement("div");
        card.className = "account-item" + (repliesState.activePostCode === item.post_code ? " active" : "");

        const info = document.createElement("div");
        const title = document.createElement("strong");
        title.textContent = `${item.author ? `@${item.author} · ` : ""}${item.post_code}`;
        const meta = document.createElement("div");
        meta.className = "account-meta";
        const partialTag = item.partial ? " · 部分擷取" : "";
        meta.textContent = `${item.total_replies ?? 0} 則回應 · L${item.max_depth ?? 1} · ${item.sort || "top"}${partialTag}`;
        info.append(title, meta);
        if (item.post_text_preview) {
          const prev = document.createElement("div");
          prev.className = "account-meta";
          prev.textContent = item.post_text_preview;
          info.appendChild(prev);
        }

        const actions = document.createElement("div");
        actions.className = "account-actions";
        const loadBtn = document.createElement("button");
        loadBtn.type = "button";
        loadBtn.className = "btn btn-sm";
        loadBtn.textContent = "檢視";
        loadBtn.addEventListener("click", () => loadRepliesDetail(item.post_code));

        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn btn-sm btn-danger";
        delBtn.textContent = "刪除";
        delBtn.addEventListener("click", async () => {
          try {
            await apiJson(`/api/replies/${encodeURIComponent(item.post_code)}`, { method: "DELETE" });
            if (repliesState.activePostCode === item.post_code) {
              repliesState.activePostCode = null;
              repliesState.payload = null;
              if ($("replies-viewer-content")) $("replies-viewer-content").classList.add("hidden");
              if ($("replies-viewer-actions")) $("replies-viewer-actions").classList.add("hidden");
              if ($("replies-viewer-empty")) $("replies-viewer-empty").classList.remove("hidden");
              if ($("replies-viewer-meta")) $("replies-viewer-meta").textContent = "已刪除該筆回應快取";
            }
            await refreshRepliesCacheList();
            showGlobalAlert("success", `已刪除貼文 ${item.post_code} 的回應快取。`);
          } catch (err) {
            showGlobalAlert("error", err.message || "刪除回應快取失敗");
          }
        });

        actions.append(loadBtn, delBtn);
        card.append(info, actions);
        frag.appendChild(card);
      });
      listEl.replaceChildren(frag);
    } catch (err) {
      showGlobalAlert("error", `載入單篇回應清單失敗：${err.message || err}`);
    }
  }

  function buildReplyChildCard(child) {
    const card = document.createElement("article");
    card.className = "reply-child-card";

    const head = document.createElement("div");
    head.className = "post-head";
    const left = document.createElement("span");
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.textContent = "L2 子回覆";
    left.append(
      badge,
      document.createTextNode(
        `@${child.username || "unknown"}${child.reply_to_username ? ` → @${child.reply_to_username}` : ""} · ${formatReplyTime(child.published_at)}`
      )
    );
    head.appendChild(left);
    const link = createSafeExtLink("原貼文 ↗", child.url, "");
    if (link) head.appendChild(link);

    const body = document.createElement("div");
    body.className = "post-text";
    body.style.marginBottom = "6px";
    body.textContent = child.text || "（無文字內容）";

    const metrics = document.createElement("div");
    metrics.className = "post-stats-metrics";
    metrics.style.fontSize = "12px";
    metrics.style.color = "var(--muted)";
    metrics.textContent = `❤️ ${child.like_count ?? "-"} · 💬 ${child.reply_count ?? "-"} · 🔁 ${child.repost_count ?? "-"}`;

    card.append(head, body, metrics);
    return card;
  }

  function renderRepliesTree() {
    const payload = repliesState.payload;
    if (!payload) return;

    const allReplies = Array.isArray(payload.replies) ? payload.replies : [];
    const q = ($("replies-search") ? $("replies-search").value : "").trim().toLowerCase();

    const childrenMap = new Map();
    const depth1List = [];
    const orphanDepth2 = [];

    allReplies.forEach((r) => {
      if (Number(r.depth || 1) === 1) {
        depth1List.push(r);
      } else {
        const key = String(r.parent_code || r.parent_id || "");
        if (key) {
          if (!childrenMap.has(key)) childrenMap.set(key, []);
          childrenMap.get(key).push(r);
        } else {
          orphanDepth2.push(r);
        }
      }
    });
    repliesState.childrenByParent = childrenMap;

    const filtered = depth1List.filter((r) => {
      if (!q) return true;
      const hitSelf = (r.text || "").toLowerCase().includes(q) || (r.username || "").toLowerCase().includes(q);
      if (hitSelf) return true;
      const kids = childrenMap.get(String(r.code || "")) || childrenMap.get(String(r.id || "")) || [];
      return kids.some(
        (c) => (c.text || "").toLowerCase().includes(q) || (c.username || "").toLowerCase().includes(q)
      );
    });

    const filteredOrphans = orphanDepth2.filter((r) => {
      if (!q) return true;
      return (r.text || "").toLowerCase().includes(q) || (r.username || "").toLowerCase().includes(q);
    });

    repliesState.filteredDepth1 = filtered;
    const pageSize = Number(repliesState.pageSize) || 30;
    const total = filtered.length;
    const totalPages = Math.max(1, Math.ceil(total / pageSize));
    repliesState.page = Math.max(1, Math.min(repliesState.page, totalPages));

    if ($("replies-count")) {
      $("replies-count").textContent = `第 1 層 ${total} 則（總回應 ${allReplies.length} 則）`;
    }

    const listEl = $("replies-tree-list");
    const pagEl = $("replies-pagination");
    if (!listEl) return;

    if (total === 0 && filteredOrphans.length === 0) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = "查無符合條件的回應。";
      listEl.replaceChildren(empty);
      if (pagEl) pagEl.classList.add("hidden");
      return;
    }

    const startIdx = (repliesState.page - 1) * pageSize;
    const frag = document.createDocumentFragment();
    filtered.slice(startIdx, startIdx + pageSize).forEach((r, idx) => {
      const card = document.createElement("article");
      card.className = "reply-card";

      const head = document.createElement("div");
      head.className = "post-head";
      const left = document.createElement("span");
      const badge = document.createElement("span");
      badge.className = "badge";
      badge.textContent = `L1 #${startIdx + idx + 1}`;
      left.append(
        badge,
        document.createTextNode(`@${r.username || "unknown"} · ${formatReplyTime(r.published_at)}`)
      );
      head.appendChild(left);
      const link = createSafeExtLink("查看原貼文 ↗", r.url, "");
      if (link) head.appendChild(link);

      const textEl = document.createElement("div");
      textEl.className = "post-text";
      textEl.textContent = r.text || "（無文字內容）";

      const stats = document.createElement("div");
      stats.className = "post-stats";
      const metrics = document.createElement("div");
      metrics.className = "post-stats-metrics";
      metrics.textContent = `❤️ ${r.like_count ?? "-"} · 💬 ${r.reply_count ?? "-"} · 🔁 ${r.repost_count ?? "-"}`;
      stats.appendChild(metrics);

      const kids = childrenMap.get(String(r.code || "")) || childrenMap.get(String(r.id || "")) || [];
      const childWrap = document.createElement("div");
      childWrap.className = "reply-children hidden";

      if (kids.length > 0) {
        const parentKey = String(r.code || r.id || idx);
        const toggleBtn = document.createElement("button");
        toggleBtn.type = "button";
        toggleBtn.className = "btn btn-sm";
        const isExpanded = repliesState.expandedParents.has(parentKey);
        toggleBtn.textContent = isExpanded ? `收合子回覆 (${kids.length})` : `展開 ${kids.length} 則子回覆`;

        if (isExpanded) {
          kids.forEach((c) => childWrap.appendChild(buildReplyChildCard(c)));
          childWrap.classList.remove("hidden");
        }

        toggleBtn.addEventListener("click", () => {
          if (repliesState.expandedParents.has(parentKey)) {
            repliesState.expandedParents.delete(parentKey);
            childWrap.classList.add("hidden");
            childWrap.replaceChildren();
            toggleBtn.textContent = `展開 ${kids.length} 則子回覆`;
          } else {
            repliesState.expandedParents.add(parentKey);
            const cFrag = document.createDocumentFragment();
            kids.forEach((c) => cFrag.appendChild(buildReplyChildCard(c)));
            childWrap.replaceChildren(cFrag);
            childWrap.classList.remove("hidden");
            toggleBtn.textContent = `收合子回覆 (${kids.length})`;
          }
        });
        stats.appendChild(toggleBtn);
      }

      card.append(head, textEl, stats);
      if (kids.length > 0) card.appendChild(childWrap);
      frag.appendChild(card);
    });

    if (repliesState.page === totalPages && filteredOrphans.length > 0) {
      filteredOrphans.forEach((orphan) => frag.appendChild(buildReplyChildCard(orphan)));
    }

    listEl.replaceChildren(frag);
    if (pagEl) {
      if (total > 0 || filteredOrphans.length > 0) {
        pagEl.classList.remove("hidden");
        if ($("replies-page-info")) {
          $("replies-page-info").textContent = `第 ${repliesState.page} / ${totalPages} 頁（共 ${total} 則）`;
        }
        if ($("btn-replies-prev")) $("btn-replies-prev").disabled = repliesState.page <= 1;
        if ($("btn-replies-next")) $("btn-replies-next").disabled = repliesState.page >= totalPages;
        const jumpEl = $("replies-page-jump");
        if (jumpEl) {
          const jumpFrag = document.createDocumentFragment();
          for (let pIdx = 1; pIdx <= totalPages; pIdx += 1) {
            const opt = document.createElement("option");
            opt.value = String(pIdx);
            opt.textContent = `跳至第 ${pIdx} 頁`;
            jumpFrag.appendChild(opt);
          }
          jumpEl.replaceChildren(jumpFrag);
          jumpEl.value = String(repliesState.page);
          jumpEl.disabled = totalPages <= 1;
        }
      } else {
        pagEl.classList.add("hidden");
      }
    }
  }

  async function loadRepliesDetail(postCode) {
    if (!postCode) return;
    try {
      const payload = await apiJson(`/api/replies/${encodeURIComponent(postCode)}`);
      repliesState.activePostCode = payload.post_code || postCode;
      repliesState.payload = payload;
      repliesState.page = 1;
      repliesState.expandedParents.clear();

      if ($("replies-viewer-empty")) $("replies-viewer-empty").classList.add("hidden");
      if ($("replies-viewer-content")) $("replies-viewer-content").classList.remove("hidden");
      if ($("replies-viewer-actions")) $("replies-viewer-actions").classList.remove("hidden");

      const code = encodeURIComponent(repliesState.activePostCode);
      if ($("btn-reply-exp-json")) $("btn-reply-exp-json").href = `/api/replies/${code}/export?format=json`;
      if ($("btn-reply-exp-md")) $("btn-reply-exp-md").href = `/api/replies/${code}/export?format=md`;
      if ($("btn-reply-exp-csv")) $("btn-reply-exp-csv").href = `/api/replies/${code}/export?format=csv`;
      if ($("btn-reply-exp-xlsx")) $("btn-reply-exp-xlsx").href = `/api/replies/${code}/export?format=xlsx`;

      if ($("replies-viewer-meta")) {
        const partialNote = payload.partial ? " · 部分擷取" : "";
        $("replies-viewer-meta").textContent =
          `代碼 ${repliesState.activePostCode} · 排序 ${payload.sort_applied || payload.sort || "default"} · L${payload.max_depth || 1} · 共 ${payload.total_replies ?? 0} 則${partialNote}`;
      }

      const rootEl = $("replies-root-post");
      if (rootEl) {
        const root = payload.root_post || {};
        const rHead = document.createElement("div");
        rHead.className = "post-head";
        const rLeft = document.createElement("strong");
        rLeft.textContent = `主貼文 @${root.username || "unknown"} · ${formatReplyTime(root.published_at)}`;
        rHead.appendChild(rLeft);
        const rLink = createSafeExtLink("開啟原貼文 ↗", payload.canonical_url || root.url, "");
        if (rLink) rHead.appendChild(rLink);

        const rText = document.createElement("div");
        rText.className = "post-text";
        rText.style.marginBottom = "6px";
        rText.textContent = root.text || "（無主貼文文字內容）";

        const rMeta = document.createElement("div");
        rMeta.className = "hint";
        rMeta.textContent = `❤️ ${root.like_count ?? "-"} · 💬 ${root.reply_count ?? "-"} · 🔁 ${root.repost_count ?? "-"}`;
        rootEl.replaceChildren(rHead, rText, rMeta);
      }

      renderRepliesTree();
      await refreshRepliesCacheList();
    } catch (err) {
      showGlobalAlert("error", `載入單篇回應失敗：${err.message || err}`);
    }
  }

  async function handleStartRepliesScrape(ev) {
    ev.preventDefault();
    hideGlobalAlert();

    const postUrl = ($("input-reply-url") ? $("input-reply-url").value : "").trim();
    if (!postUrl) {
      showGlobalAlert("error", "請輸入 Threads 貼文網址。");
      return;
    }

    const sort = $("input-reply-sort") ? $("input-reply-sort").value : "top";
    const maxDepth = parseInt($("input-reply-depth") ? $("input-reply-depth").value : "1", 10) || 1;
    const maxReplies = parseInt($("input-reply-max") ? $("input-reply-max").value : "100", 10);
    const maxChildThreads = parseInt($("input-reply-child-threads") ? $("input-reply-child-threads").value : "15", 10) || 15;
    const maxIdle = parseInt($("input-reply-max-idle") ? $("input-reply-max-idle").value : "5", 10) || 5;
    const headless = !($("input-reply-show-browser") && $("input-reply-show-browser").checked);

    if (!Number.isInteger(maxReplies) || maxReplies < 0 || maxReplies > 50000) {
      showGlobalAlert("error", "最多擷取回應數必須介於 0 到 50,000 之間。");
      return;
    }

    try {
      if (window.ThreadsApp && typeof window.ThreadsApp.updateBusyControls === "function") {
        window.ThreadsApp.updateBusyControls(true);
      }
      await apiJson("/api/replies/scrape", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          post_url: postUrl,
          sort,
          max_depth: maxDepth,
          max_replies: maxReplies,
          max_child_threads: maxChildThreads,
          max_idle: maxIdle,
          headless
        })
      });
      if (window.ThreadsApp && typeof window.ThreadsApp.pollStatusOnce === "function") {
        await window.ThreadsApp.pollStatusOnce();
      }
    } catch (err) {
      if (window.ThreadsApp && typeof window.ThreadsApp.refreshHealth === "function") {
        await window.ThreadsApp.refreshHealth();
      }
      showGlobalAlert("error", err.message || "啟動單篇回應爬蟲失敗");
    }
  }

  function openPostUrlInReplies(postUrl) {
    switchTo("replies", { updateHash: true });
    if ($("input-reply-url") && typeof postUrl === "string" && postUrl.trim()) {
      $("input-reply-url").value = postUrl.trim();
      $("input-reply-url").focus();
    }
  }

  function initRepliesPanel() {
    if (repliesState.initialized) return;
    repliesState.initialized = true;

    const form = $("replies-form");
    if (form) form.addEventListener("submit", handleStartRepliesScrape);

    const refreshBtn = $("btn-replies-refresh");
    if (refreshBtn) refreshBtn.addEventListener("click", refreshRepliesCacheList);

    const searchInput = $("replies-search");
    if (searchInput) {
      searchInput.addEventListener("input", () => {
        repliesState.page = 1;
        renderRepliesTree();
      });
    }

    const prevBtn = $("btn-replies-prev");
    if (prevBtn) {
      prevBtn.addEventListener("click", () => {
        if (repliesState.page > 1) {
          repliesState.page -= 1;
          renderRepliesTree();
        }
      });
    }

    const nextBtn = $("btn-replies-next");
    if (nextBtn) {
      nextBtn.addEventListener("click", () => {
        const pageSize = Number(repliesState.pageSize) || 30;
        const totalPages = Math.max(1, Math.ceil(repliesState.filteredDepth1.length / pageSize));
        if (repliesState.page < totalPages) {
          repliesState.page += 1;
          renderRepliesTree();
        }
      });
    }

    const sizeSel = $("replies-page-size");
    if (sizeSel) {
      sizeSel.addEventListener("change", (ev) => {
        const val = Number(ev.target.value);
        repliesState.pageSize = [30, 50, 100].includes(val) ? val : 30;
        repliesState.page = 1;
        renderRepliesTree();
      });
    }

    const jumpSel = $("replies-page-jump");
    if (jumpSel) {
      jumpSel.addEventListener("change", (ev) => {
        const pageSize = Number(repliesState.pageSize) || 30;
        const totalPages = Math.max(1, Math.ceil(repliesState.filteredDepth1.length / pageSize));
        const targetPage = Math.max(1, Math.min(totalPages, Number(ev.target.value) || 1));
        if (targetPage !== repliesState.page) {
          repliesState.page = targetPage;
          renderRepliesTree();
        }
      });
    }

    const toAnaBtn = $("btn-reply-to-analytics");
    if (toAnaBtn) {
      toAnaBtn.addEventListener("click", () => {
        if (repliesState.activePostCode) {
          openSource("replies", repliesState.activePostCode);
        }
      });
    }

    window.addEventListener("threads:tab-changed", (ev) => {
      if (ev && ev.detail && ev.detail.tab === "replies") {
        refreshRepliesCacheList();
      }
    });
  }

  function initAll() {
    initAnalyticsPanel();
    initLlmPanel();
    initTrendsPanel();
    initRepliesPanel();
    if (tabsInitialized) return;

    const navButtons = Array.from(document.querySelectorAll(".main-tab-btn[data-main-tab]"));
    navButtons.forEach((btn, idx) => {
      btn.addEventListener("click", () => {
        const target = btn.getAttribute("data-main-tab");
        if (target) switchTo(target, { updateHash: true });
      });

      btn.addEventListener("keydown", (ev) => {
        if (ev.key !== "ArrowRight" && ev.key !== "ArrowLeft") return;
        ev.preventDefault();
        const delta = ev.key === "ArrowRight" ? 1 : -1;
        const nextIdx = (idx + delta + navButtons.length) % navButtons.length;
        const nextBtn = navButtons[nextIdx];
        if (nextBtn) {
          nextBtn.focus();
          const nextTab = nextBtn.getAttribute("data-main-tab");
          if (nextTab) switchTo(nextTab, { updateHash: true });
        }
      });
    });

    window.addEventListener("hashchange", () => {
      const parsed = normalizeTabName(window.location.hash);
      if (parsed && parsed !== currentTab) {
        switchTo(parsed, { updateHash: false });
      } else if (!window.location.hash && currentTab !== "accounts") {
        switchTo("accounts", { updateHash: false });
      }
    });

    syncFromHash();
    tabsInitialized = true;
  }

  // =========================================================================
  // 分頁 2：趨勢關鍵字 Top 10 & 自訂關注關鍵字
  // =========================================================================
  const trendsState = {
    payload: null,
    activeKeyword: null,
    activeSort: "top"
  };

  function renderTrendPosts() {
    const listEl = $("trends-posts-list");
    const actionsEl = $("trends-viewer-actions");
    if (!listEl) return;
    listEl.replaceChildren();

    const payload = trendsState.payload;
    const keywords = payload && Array.isArray(payload.keywords) ? payload.keywords : [];
    const activeEntry = keywords.find(
      (k) => String(k.keyword || "").trim() === String(trendsState.activeKeyword || "").trim()
    );

    if (!activeEntry) {
      if (actionsEl) actionsEl.classList.add("hidden");
      return;
    }

    if (actionsEl) actionsEl.classList.remove("hidden");
    if ($("btn-trend-sort-top")) {
      $("btn-trend-sort-top").className =
        trendsState.activeSort === "top" ? "btn btn-sm btn-primary" : "btn btn-sm";
    }
    if ($("btn-trend-sort-recent")) {
      $("btn-trend-sort-recent").className =
        trendsState.activeSort === "recent" ? "btn btn-sm btn-primary" : "btn btn-sm";
    }

    const posts =
      trendsState.activeSort === "recent"
        ? activeEntry.posts_recent || []
        : activeEntry.posts_top || [];

    if (!posts.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = `關鍵字「${activeEntry.keyword}」目前尚無 ${trendsState.activeSort === "recent" ? "最新" : "熱門"} 貼文快取。`;
      listEl.appendChild(empty);
      return;
    }

    posts.forEach((p) => {
      const card = document.createElement("article");
      card.className = "post-card";

      const top = document.createElement("div");
      top.className = "post-top";
      const author = document.createElement("span");
      author.style.fontWeight = "600";
      author.textContent = p.username ? `@${p.username}` : "未知作者";
      const dateSpan = document.createElement("span");
      dateSpan.textContent = p.published_at || "";
      top.appendChild(author);
      top.appendChild(dateSpan);

      const body = document.createElement("div");
      body.className = "post-text";
      body.textContent = p.text || "(無文字內容)";

      const bottom = document.createElement("div");
      bottom.className = "post-bottom";
      const metrics = document.createElement("span");
      metrics.textContent = `❤️ ${formatMetric(p.likes)} · 💬 ${formatMetric(p.replies)} · 🔁 ${formatMetric(p.reposts)}`;
      bottom.appendChild(metrics);

      const safeUrl = safeHttpUrl(p.url);
      if (safeUrl) {
        const link = document.createElement("a");
        link.href = safeUrl;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.textContent = "開啟原貼文 ↗";
        bottom.appendChild(link);
      }

      card.appendChild(top);
      card.appendChild(body);
      card.appendChild(bottom);
      listEl.appendChild(card);
    });
  }

  function renderTrendsList() {
    const listEl = $("trends-keywords-list");
    const metaEl = $("trends-cache-meta");
    const bannerEl = $("trends-official-banner");
    if (!listEl) return;

    const payload = trendsState.payload || { fetched_at: null, official_available: true, keywords: [] };
    if (bannerEl) {
      bannerEl.classList.toggle("hidden", payload.official_available !== false);
    }

    const keywords = Array.isArray(payload.keywords) ? payload.keywords : [];
    if (metaEl) {
      metaEl.textContent = payload.fetched_at
        ? `最近更新：${payload.fetched_at} · 共 ${keywords.length} 個關鍵字`
        : "尚未載入趨勢快取資料";
    }

    listEl.replaceChildren();
    if (!keywords.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = "尚未有趨勢或自訂關鍵字資料，請由上方發起擷取。";
      listEl.appendChild(empty);
      renderTrendPosts();
      return;
    }

    if (!trendsState.activeKeyword || !keywords.some((k) => k.keyword === trendsState.activeKeyword)) {
      trendsState.activeKeyword = keywords[0].keyword;
    }

    keywords.forEach((item) => {
      const card = document.createElement("div");
      card.className = "account-item" + (trendsState.activeKeyword === item.keyword ? " active" : "");

      const info = document.createElement("div");
      const name = document.createElement("div");
      name.className = "account-name";
      const srcLabel = item.source === "official" ? `官方 #${item.rank || ""}` : "自訂";
      name.textContent = `[${srcLabel}] ${item.keyword}`;

      const meta = document.createElement("div");
      meta.className = "account-meta";
      const topCnt = Array.isArray(item.posts_top) ? item.posts_top.length : 0;
      const recCnt = Array.isArray(item.posts_recent) ? item.posts_recent.length : 0;
      meta.textContent = `熱門 ${topCnt} 篇 · 最新 ${recCnt} 篇${item.description ? ` · ${item.description}` : ""}`;

      info.appendChild(name);
      info.appendChild(meta);

      const btns = document.createElement("div");
      btns.className = "account-btns";

      const btnView = document.createElement("button");
      btnView.type = "button";
      btnView.className = "btn btn-sm";
      btnView.textContent = "檢視貼文";
      btnView.addEventListener("click", () => {
        trendsState.activeKeyword = item.keyword;
        renderTrendsList();
      });

      const btnAna = document.createElement("button");
      btnAna.type = "button";
      btnAna.className = "btn btn-sm btn-primary";
      btnAna.textContent = "分析 →";
      btnAna.addEventListener("click", () => {
        openSource("trend", item.keyword);
      });

      btns.appendChild(btnView);
      btns.appendChild(btnAna);

      card.appendChild(info);
      card.appendChild(btns);
      listEl.appendChild(card);
    });

    renderTrendPosts();
  }

  async function refreshTrendsCache() {
    try {
      const data = await apiJson("/api/trends");
      trendsState.payload = data;
      renderTrendsList();
    } catch (err) {
      showGlobalAlert("error", `載入趨勢快取失敗：${err.message}`);
    }
  }

  function initTrendsPanel() {
    const btnRefresh = $("btn-trends-refresh");
    if (btnRefresh) {
      btnRefresh.addEventListener("click", refreshTrendsCache);
    }

    const btnOfficial = $("btn-fetch-official-trends");
    if (btnOfficial) {
      btnOfficial.addEventListener("click", async () => {
        hideGlobalAlert();
        const sort = $("input-trends-sort") ? $("input-trends-sort").value : "top";
        const limit = Number($("input-trends-limit") ? $("input-trends-limit").value : 10) || 10;
        const includePosts = Boolean($("input-trends-include-posts") && $("input-trends-include-posts").checked);
        const showBrowser = Boolean($("input-trends-show-browser") && $("input-trends-show-browser").checked);
        try {
          if (window.ThreadsApp && typeof window.ThreadsApp.updateBusyControls === "function") {
            window.ThreadsApp.updateBusyControls(true);
          }
          await apiJson("/api/trends/fetch", {
            method: "POST",
            body: JSON.stringify({
              sort,
              limit_per_keyword: Math.max(1, Math.min(50, limit)),
              include_posts: includePosts,
              headless: !showBrowser
            })
          });
          showGlobalAlert("info", "已啟動官方趨勢 Top 10 擷取任務。");
          if (window.ThreadsApp && typeof window.ThreadsApp.pollStatusOnce === "function") {
            await window.ThreadsApp.pollStatusOnce();
          }
        } catch (err) {
          if (window.ThreadsApp && typeof window.ThreadsApp.refreshHealth === "function") {
            await window.ThreadsApp.refreshHealth();
          }
          showGlobalAlert("error", err.message);
        }
      });
    }

    const kwForm = $("trends-keyword-form");
    if (kwForm) {
      kwForm.addEventListener("submit", async (ev) => {
        ev.preventDefault();
        hideGlobalAlert();
        const keyword = ($("input-trend-keyword") ? $("input-trend-keyword").value : "").trim();
        if (!keyword) {
          showGlobalAlert("error", "請輸入要關注的關鍵字。");
          return;
        }
        const sort = $("input-kw-sort") ? $("input-kw-sort").value : "top";
        const limit = Number($("input-kw-limit") ? $("input-kw-limit").value : 10) || 10;
        const showBrowser = Boolean($("input-trends-show-browser") && $("input-trends-show-browser").checked);
        try {
          if (window.ThreadsApp && typeof window.ThreadsApp.updateBusyControls === "function") {
            window.ThreadsApp.updateBusyControls(true);
          }
          trendsState.activeKeyword = keyword;
          trendsState.activeSort = sort;
          await apiJson("/api/trends/keyword-posts", {
            method: "POST",
            body: JSON.stringify({
              keyword,
              sort,
              limit: Math.max(1, Math.min(50, limit)),
              headless: !showBrowser
            })
          });
          showGlobalAlert("info", `已啟動關鍵字「${keyword}」擷取任務。`);
          if (window.ThreadsApp && typeof window.ThreadsApp.pollStatusOnce === "function") {
            await window.ThreadsApp.pollStatusOnce();
          }
        } catch (err) {
          if (window.ThreadsApp && typeof window.ThreadsApp.refreshHealth === "function") {
            await window.ThreadsApp.refreshHealth();
          }
          showGlobalAlert("error", err.message);
        }
      });
    }

    if ($("btn-trend-sort-top")) {
      $("btn-trend-sort-top").addEventListener("click", () => {
        trendsState.activeSort = "top";
        renderTrendPosts();
      });
    }
    if ($("btn-trend-sort-recent")) {
      $("btn-trend-sort-recent").addEventListener("click", () => {
        trendsState.activeSort = "recent";
        renderTrendPosts();
      });
    }
    if ($("btn-trend-to-analytics")) {
      $("btn-trend-to-analytics").addEventListener("click", () => {
        if (trendsState.activeKeyword) {
          openSource("trend", trendsState.activeKeyword);
        }
      });
    }

    window.addEventListener("threads:tab-changed", (ev) => {
      if (ev && ev.detail && ev.detail.tab === "trends") {
        refreshTrendsCache();
      }
    });
  }

  // =========================================================================
  // 分頁 4 下半部：純記憶體 LLM 爆文／輿論分析與純 DOM Markdown 渲染器
  // =========================================================================
  let llmPollTimer = null;

  function showLlmAlert(type, message) {
    const el = $("llm-inline-alert");
    if (el) {
      el.className = `alert ${type}`;
      el.textContent = message;
    }
    showGlobalAlert(type, message);
  }

  function hideLlmAlert() {
    const el = $("llm-inline-alert");
    if (el) {
      el.className = "alert hidden";
      el.textContent = "";
    }
  }

  function setLlmRunningUi(isRunning, statusText) {
    const btnRun = $("btn-llm-analyze");
    const btnSave = $("btn-llm-save-config");
    const btnClear = $("btn-llm-clear-key");
    const btnCancel = $("btn-llm-cancel");
    const statusTextEl = $("llm-status-text");

    if (btnRun) {
      btnRun.disabled = isRunning;
      btnRun.textContent = isRunning ? "AI 分析執行中..." : "開始 AI 深度分析";
    }
    if (btnSave) btnSave.disabled = isRunning;
    if (btnClear) btnClear.disabled = isRunning;
    if (btnCancel) btnCancel.classList.toggle("hidden", !isRunning);
    if (statusTextEl && statusText !== undefined) {
      statusTextEl.textContent = statusText;
    }
  }

  async function saveLlmConfigFromForm() {
    const provider = $("llm-provider") ? $("llm-provider").value : "gemini";
    const model = ($("llm-model") ? $("llm-model").value : "").trim();
    const baseUrl = ($("llm-base-url") ? $("llm-base-url").value : "").trim();
    const isLocalOllama = Boolean($("llm-local-ollama") && $("llm-local-ollama").checked);
    const apiKeyEl = $("llm-api-key");
    const apiKey = apiKeyEl ? apiKeyEl.value.trim() : "";

    const cfg = await apiJson("/api/analytics/llm/config", {
      method: "POST",
      body: JSON.stringify({
        provider,
        model,
        base_url: baseUrl || null,
        is_local_ollama: isLocalOllama,
        api_key: apiKey || null
      })
    });
    if (apiKeyEl) apiKeyEl.value = "";
    applyLlmConfigToForm(cfg);
    return cfg;
  }

  function appendInlineMarkdown(parent, text) {
    const tokenRe = /(\*\*[^*]+\*\*|`[^`]+`|\[[^\]]+\]\([^)]+\))/g;
    let lastIdx = 0;
    let match;
    while ((match = tokenRe.exec(text)) !== null) {
      if (match.index > lastIdx) {
        parent.appendChild(document.createTextNode(text.slice(lastIdx, match.index)));
      }
      const tok = match[0];
      if (tok.startsWith("**") && tok.endsWith("**")) {
        const strong = document.createElement("strong");
        strong.textContent = tok.slice(2, -2);
        parent.appendChild(strong);
      } else if (tok.startsWith("`") && tok.endsWith("`")) {
        const code = document.createElement("code");
        code.textContent = tok.slice(1, -1);
        parent.appendChild(code);
      } else if (tok.startsWith("[")) {
        const sepIdx = tok.indexOf("](");
        const label = tok.slice(1, sepIdx);
        const rawUrl = tok.slice(sepIdx + 2, -1);
        const safeUrl = safeHttpUrl(rawUrl);
        if (safeUrl) {
          const a = document.createElement("a");
          a.href = safeUrl;
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          a.textContent = label;
          parent.appendChild(a);
        } else {
          parent.appendChild(document.createTextNode(label));
        }
      }
      lastIdx = tokenRe.lastIndex;
    }
    if (lastIdx < text.length) {
      parent.appendChild(document.createTextNode(text.slice(lastIdx)));
    }
  }

  function renderSafeMarkdown(container, markdownText) {
    container.replaceChildren();
    container.className = "llm-markdown-report";
    const lines = String(markdownText || "").replace(/\r\n/g, "\n").split("\n");
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      const trimmed = line.trim();
      if (!trimmed) {
        i += 1;
        continue;
      }

      const headingMatch = /^(#{1,4})\s+(.+)$/.exec(trimmed);
      if (headingMatch) {
        const level = Math.min(4, headingMatch[1].length);
        const h = document.createElement(`h${level}`);
        h.style.margin = "12px 0 6px";
        appendInlineMarkdown(h, headingMatch[2]);
        container.appendChild(h);
        i += 1;
        continue;
      }

      // Markdown 表格（| col | col |）
      if (trimmed.startsWith("|") && trimmed.endsWith("|") && i + 1 < lines.length && lines[i + 1].includes("---")) {
        const table = document.createElement("table");
        table.style.width = "100%";
        table.style.borderCollapse = "collapse";
        table.style.margin = "10px 0";
        const thead = document.createElement("thead");
        const headRow = document.createElement("tr");
        trimmed
          .slice(1, -1)
          .split("|")
          .forEach((cell) => {
            const th = document.createElement("th");
            th.style.border = "1px solid var(--border)";
            th.style.padding = "6px 8px";
            th.style.textAlign = "left";
            appendInlineMarkdown(th, cell.trim());
            headRow.appendChild(th);
          });
        thead.appendChild(headRow);
        table.appendChild(thead);

        const tbody = document.createElement("tbody");
        i += 2;
        while (i < lines.length && lines[i].trim().startsWith("|") && lines[i].trim().endsWith("|")) {
          const row = document.createElement("tr");
          lines[i]
            .trim()
            .slice(1, -1)
            .split("|")
            .forEach((cell) => {
              const td = document.createElement("td");
              td.style.border = "1px solid var(--border)";
              td.style.padding = "6px 8px";
              appendInlineMarkdown(td, cell.trim());
              row.appendChild(td);
            });
          tbody.appendChild(row);
          i += 1;
        }
        table.appendChild(tbody);
        container.appendChild(table);
        continue;
      }

      if (/^[-*]\s+/.test(trimmed)) {
        const ul = document.createElement("ul");
        ul.style.margin = "6px 0 6px 20px";
        while (i < lines.length && /^[-*]\s+/.test(lines[i].trim())) {
          const li = document.createElement("li");
          appendInlineMarkdown(li, lines[i].trim().replace(/^[-*]\s+/, ""));
          ul.appendChild(li);
          i += 1;
        }
        container.appendChild(ul);
        continue;
      }

      if (/^\d+\.\s+/.test(trimmed)) {
        const ol = document.createElement("ol");
        ol.style.margin = "6px 0 6px 20px";
        while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
          const li = document.createElement("li");
          appendInlineMarkdown(li, lines[i].trim().replace(/^\d+\.\s+/, ""));
          ol.appendChild(li);
          i += 1;
        }
        container.appendChild(ol);
        continue;
      }

      const p = document.createElement("p");
      p.style.margin = "6px 0";
      p.style.lineHeight = "1.6";
      appendInlineMarkdown(p, trimmed);
      container.appendChild(p);
      i += 1;
    }
  }

  function applyLlmConfigToForm(cfg) {
    if (!cfg) return;
    const providerEl = $("llm-provider");
    const modelEl = $("llm-model");
    const baseUrlEl = $("llm-base-url");
    const ollamaEl = $("llm-local-ollama");
    const openaiRow = $("llm-openai-row");
    const badgeEl = $("llm-key-badge");

    if (providerEl && cfg.provider) providerEl.value = cfg.provider;
    if (modelEl && cfg.model) modelEl.value = cfg.model;
    if (baseUrlEl) baseUrlEl.value = cfg.base_url || "";
    if (ollamaEl) ollamaEl.checked = Boolean(cfg.is_local_ollama);
    if (openaiRow) openaiRow.classList.toggle("hidden", cfg.provider !== "openai_compatible");
    if (badgeEl) {
      badgeEl.textContent = cfg.has_api_key ? "記憶體金鑰已設定" : "尚未設定金鑰";
    }
  }

  async function refreshLlmConfig() {
    try {
      const cfg = await apiJson("/api/analytics/llm/config");
      applyLlmConfigToForm(cfg);
    } catch (_) {
      // 忽略初始化查詢錯誤
    }
  }

  function stopLlmPolling() {
    if (llmPollTimer !== null) {
      clearInterval(llmPollTimer);
      llmPollTimer = null;
    }
  }

  async function pollLlmStatusOnce() {
    try {
      const st = await apiJson("/api/analytics/llm/status");
      const rootEl = $("analytics-llm-root");

      if (st.status === "running") {
        setLlmRunningUi(true, "AI 分析執行中，請稍候...");
        return;
      }

      stopLlmPolling();
      setLlmRunningUi(false);

      if (st.status === "completed" && st.report_markdown) {
        if ($("llm-status-text")) $("llm-status-text").textContent = "AI 分析完成";
        showLlmAlert("success", "AI 深度分析完成！下方已顯示分析報告，也可透過報表匯出一併下載。");
        analyticsState.llmReportMarkdown = st.report_markdown;
        if (rootEl) renderSafeMarkdown(rootEl, st.report_markdown);
      } else if (st.status === "failed") {
        const errMsg = st.error || "AI 分析失敗";
        if ($("llm-status-text")) $("llm-status-text").textContent = errMsg;
        showLlmAlert("error", errMsg);
        if (rootEl) {
          rootEl.className = "empty-state";
          rootEl.textContent = errMsg;
        }
      } else if (st.status === "cancelled") {
        if ($("llm-status-text")) $("llm-status-text").textContent = "已取消 AI 分析";
        showLlmAlert("info", "已取消 AI 分析。");
      }
    } catch (_) {
      stopLlmPolling();
      setLlmRunningUi(false);
    }
  }

  function initLlmPanel() {
    const providerEl = $("llm-provider");
    const openaiRow = $("llm-openai-row");
    if (providerEl && openaiRow) {
      providerEl.addEventListener("change", () => {
        openaiRow.classList.toggle("hidden", providerEl.value !== "openai_compatible");
      });
    }

    const btnSave = $("btn-llm-save-config");
    if (btnSave) {
      btnSave.addEventListener("click", async () => {
        hideGlobalAlert();
        hideLlmAlert();
        try {
          await saveLlmConfigFromForm();
          showLlmAlert("success", "已更新 LLM 連線設定（API Key 僅存於記憶體）。");
        } catch (err) {
          showLlmAlert("error", err.message);
        }
      });
    }

    const btnClear = $("btn-llm-clear-key");
    if (btnClear) {
      btnClear.addEventListener("click", async () => {
        hideLlmAlert();
        const provider = $("llm-provider") ? $("llm-provider").value : "gemini";
        const model = ($("llm-model") ? $("llm-model").value : "gemini-4-hydrogen").trim() || "gemini-4-hydrogen";
        const baseUrl = ($("llm-base-url") ? $("llm-base-url").value : "").trim();
        const isLocalOllama = Boolean($("llm-local-ollama") && $("llm-local-ollama").checked);
        try {
          const cfg = await apiJson("/api/analytics/llm/config", {
            method: "POST",
            body: JSON.stringify({
              provider,
              model,
              base_url: baseUrl || null,
              is_local_ollama: isLocalOllama,
              clear_key: true
            })
          });
          if ($("llm-api-key")) $("llm-api-key").value = "";
          applyLlmConfigToForm(cfg);
          showLlmAlert("info", "已清除記憶體中的 API Key。");
        } catch (err) {
          showLlmAlert("error", err.message);
        }
      });
    }

    const btnAnalyze = $("btn-llm-analyze");
    if (btnAnalyze) {
      btnAnalyze.addEventListener("click", async () => {
        try {
          hideGlobalAlert();
          hideLlmAlert();
          const src = getSelectedSource();
          if (!src.sourceId) {
            showLlmAlert("error", "請先於下方選擇資料來源（已存帳號／趨勢關鍵字／單篇回應）後再開始 AI 分析。");
            return;
          }
          const mode = $("llm-analysis-mode") ? $("llm-analysis-mode").value : "auto";
          const rawTopN = String($("llm-top-n") ? $("llm-top-n").value : "50").trim();
          let topNPayload = 50;
          if (rawTopN.toUpperCase() === "ALL") {
            const confirmed = window.confirm(
              "警告：您選擇分析「全部 (ALL)」文章，這可能會消耗大量 Token，並導致處理時間大幅增加或逾時。\n\n確定要繼續執行全部文章的 AI 深度分析嗎？"
            );
            if (!confirmed) return;
            topNPayload = "ALL";
          } else {
            const parsed = Number(rawTopN);
            const clamped = Number.isFinite(parsed) && parsed >= 1 ? Math.min(100, Math.floor(parsed)) : 50;
            if ($("llm-top-n")) $("llm-top-n").value = String(clamped);
            topNPayload = clamped;
          }
          const customPrompt = ($("llm-custom-prompt") ? $("llm-custom-prompt").value : "").trim();
          setLlmRunningUi(true, "正在同步設定並啟動 AI 分析...");
          // 若使用者剛貼上 API Key 或修改模型而未先按「儲存連線設定」，自動先儲存一次
          await saveLlmConfigFromForm();
          await apiJson("/api/analytics/llm/analyze", {
            method: "POST",
            body: JSON.stringify({
              source_type: src.sourceType,
              source_id: src.sourceId,
              analysis_mode: mode,
              top_n: topNPayload,
              custom_prompt: customPrompt || null
            })
          });
          setLlmRunningUi(true, "AI 分析執行中，請稍候...");
          showLlmAlert("info", `已啟動 AI 深度分析（來源：${src.sourceType} / ${src.sourceId}），請稍候...`);
          const rootEl = $("analytics-llm-root");
          if (rootEl) {
            rootEl.className = "empty-state";
            rootEl.textContent = "⏳ AI 深度分析執行中，模型推論約需 10～90 秒，完成後將自動顯示報告...";
          }
          stopLlmPolling();
          llmPollTimer = setInterval(pollLlmStatusOnce, 1200);
        } catch (err) {
          setLlmRunningUi(false, "");
          showLlmAlert("error", err && err.message ? err.message : String(err));
        }
      });
    }

    const btnCancel = $("btn-llm-cancel");
    if (btnCancel) {
      btnCancel.addEventListener("click", async () => {
        try {
          await apiJson("/api/analytics/llm/cancel", { method: "POST" });
          await pollLlmStatusOnce();
        } catch (err) {
          showLlmAlert("error", err.message);
        }
      });
    }

    window.addEventListener("threads:tab-changed", (ev) => {
      if (ev && ev.detail && ev.detail.tab === "analytics") {
        refreshLlmConfig();
      }
    });
  }

  window.ThreadsTabs = {
    VALID_TABS: VALID_TABS.slice(),
    switchTo,
    getCurrentTab: () => currentTab
  };

  window.ThreadsTrends = {
    refresh: refreshTrendsCache,
    onTaskFinished: async () => {
      await refreshTrendsCache();
    }
  };

  window.ThreadsAnalytics = {
    openSource,
    loadStats: loadAnalyticsStats,
    exportReport: handleExportAnalytics,
    refreshAccounts: refreshAnalyticsAccounts,
    setLlmReportMarkdown: (md) => {
      analyticsState.llmReportMarkdown = typeof md === "string" && md.trim() ? md : null;
    }
  };

  window.ThreadsReplies = {
    openPostUrl: openPostUrlInReplies,
    loadDetail: loadRepliesDetail,
    refreshList: refreshRepliesCacheList,
    onTaskFinished: async (st) => {
      await refreshRepliesCacheList();
      if (st && st.result_id) {
        await loadRepliesDetail(st.result_id);
      }
    }
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initAll);
  } else {
    initAll();
  }
})();
