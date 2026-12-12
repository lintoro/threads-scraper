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
          customLabel.textContent = "趨勢或關注關鍵字";
          customInput.placeholder = "請輸入已擷取的關鍵字（例如 AI 或 #Threads）...";
        } else {
          customLabel.textContent = "單篇貼文代碼 (post_code)";
          customInput.placeholder = "請輸入已擷取回應的貼文代碼（例如 C8abc123XYZ）...";
        }
      }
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
      const query = `source_type=${encodeURIComponent(sourceType)}&source_id=${encodeURIComponent(cleanedId)}`;
      const stats = await apiJson(`/api/analytics/stats?${query}`);
      analyticsState.sourceType = stats.source_type || sourceType;
      analyticsState.sourceId = stats.source_id || cleanedId;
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
      const inputEl = $("analytics-source-input");
      if (inputEl) inputEl.value = cleanedId;
      if (cleanedId) {
        await loadAnalyticsStats(validType, cleanedId);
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
        const chosen = await refreshAnalyticsAccounts();
        if (analyticsState.sourceType === "account" && chosen) {
          await loadAnalyticsStats("account", chosen);
        }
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
  function initAll() {
    initAnalyticsPanel();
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

  window.ThreadsTabs = {
    VALID_TABS: VALID_TABS.slice(),
    switchTo,
    getCurrentTab: () => currentTab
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

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initAll);
  } else {
    initAll();
  }
})();
