/**
 * Threads Scraper v3.0 零外部依賴原生圖表引擎
 * - 嚴格相容本機 CSP，無任何外部 CDN 依賴
 * - 全面採用 createElement / createElementNS / textContent / replaceChildren
 * - 支援空資料安全提示、RWD 寬度自適應與高解析度 DPR Canvas 縮放
 */
(() => {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";
  const DAY_LABELS = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"];
  const DEFAULT_PALETTE = [
    "#2563eb",
    "#7c3aed",
    "#0d9488",
    "#ea580c",
    "#db2777",
    "#4f46e5",
    "#64748b"
  ];
  const SAFE_COLOR_RE = /^#[0-9a-fA-F]{3,8}$/;

  /**
   * 清理容器先前綁定的 ResizeObserver，避免重複渲染時洩漏監聽器
   * @param {HTMLElement} container
   */
  function cleanupContainer(container) {
    if (container && typeof container._threadsChartCleanup === "function") {
      try {
        container._threadsChartCleanup();
      } catch (_) {
        // 忽略清理例外
      }
      container._threadsChartCleanup = null;
    }
  }

  /**
   * 於目標容器渲染空資料提示區塊
   * @param {HTMLElement} container
   * @param {string} message
   */
  function renderEmpty(container, message) {
    cleanupContainer(container);
    const box = document.createElement("div");
    box.className = "empty-state chart-empty";
    box.textContent = message || "暫無圖表資料可供顯示。";
    container.replaceChildren(box);
  }

  /**
   * 僅允許 http:// 與 https:// 網址，阻斷非安全協議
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
   * 格式化數值顯示（整數加上千分位，小數保留至多 1 位）
   * @param {number} num
   * @returns {string}
   */
  function formatNumber(num) {
    const val = Number(num);
    if (!Number.isFinite(val)) return "0";
    if (Number.isInteger(val)) return val.toLocaleString();
    return val.toLocaleString(undefined, { minimumFractionDigits: 0, maximumFractionDigits: 1 });
  }

  /**
   * 取得安全的裝置像素倍率（限制 1 ~ 3 倍之間）
   * @returns {number}
   */
  function getSafeDpr() {
    const raw = Number(window.devicePixelRatio) || 1;
    return Math.max(1, Math.min(3, raw));
  }

  /**
   * 綁定 RWD 尺寸變化重繪觀察器
   * @param {HTMLElement} container
   * @param {HTMLElement} targetEl
   * @param {() => void} onResize
   */
  function bindResponsiveRedraw(container, targetEl, onResize) {
    if (typeof ResizeObserver !== "function") return;
    let lastWidth = Math.floor(targetEl.clientWidth || 0);
    let rafId = null;
    const observer = new ResizeObserver((entries) => {
      const entry = entries && entries[0];
      const nextWidth = Math.floor(
        entry && entry.contentRect ? entry.contentRect.width : targetEl.clientWidth || 0
      );
      if (nextWidth > 0 && Math.abs(nextWidth - lastWidth) >= 4) {
        lastWidth = nextWidth;
        if (rafId !== null) cancelAnimationFrame(rafId);
        rafId = requestAnimationFrame(() => {
          rafId = null;
          onResize();
        });
      }
    });
    observer.observe(targetEl);
    container._threadsChartCleanup = () => {
      if (rafId !== null) cancelAnimationFrame(rafId);
      observer.disconnect();
    };
  }

  /**
   * 1. 純 CSS 橫條圖
   * @param {HTMLElement} container
   * @param {Array<Record<string, unknown>>} items
   * @param {{ valueKey?: string, labelKey?: string, subKey?: string, unit?: string }} [options]
   */
  function barList(container, items, options = {}) {
    if (!container) return;
    const {
      valueKey = "value",
      labelKey = "label",
      subKey = "",
      unit = ""
    } = options || {};

    if (!Array.isArray(items) || items.length === 0) {
      renderEmpty(container, "暫無排行或對比資料可供顯示。");
      return;
    }

    cleanupContainer(container);
    let maxVal = 0;
    for (const item of items) {
      const v = Number(item && item[valueKey]) || 0;
      if (v > maxVal) maxVal = v;
    }

    const listEl = document.createElement("div");
    listEl.className = "bar-list";
    listEl.setAttribute("role", "list");

    for (const item of items) {
      const rawVal = Math.max(0, Number(item && item[valueKey]) || 0);
      const pct = maxVal > 0 ? Math.max(0, Math.min(100, (rawVal / maxVal) * 100)) : 0;

      const row = document.createElement("div");
      row.className = "bar-row";
      row.setAttribute("role", "listitem");

      const meta = document.createElement("div");
      meta.className = "bar-meta";

      const titleWrap = document.createElement("div");
      titleWrap.className = "bar-title-wrap";

      const labelEl = document.createElement("span");
      labelEl.className = "bar-label";
      labelEl.textContent = String((item && item[labelKey]) ?? "-");
      titleWrap.appendChild(labelEl);

      if (subKey && item && item[subKey] !== undefined && item[subKey] !== null && String(item[subKey]) !== "") {
        const subEl = document.createElement("span");
        subEl.className = "bar-sub";
        subEl.textContent = String(item[subKey]);
        titleWrap.appendChild(subEl);
      }

      const valEl = document.createElement("span");
      valEl.className = "bar-val";
      valEl.textContent = unit ? `${formatNumber(rawVal)} ${unit}` : formatNumber(rawVal);

      meta.append(titleWrap, valEl);

      const track = document.createElement("div");
      track.className = "bar-track";

      const fill = document.createElement("div");
      fill.className = "bar-fill";
      fill.style.width = `${pct.toFixed(2)}%`;
      track.appendChild(fill);

      row.append(meta, track);
      listEl.appendChild(row);
    }

    container.replaceChildren(listEl);
  }

  /**
   * 驗證是否為合法 7×24 二維陣列結構
   * @param {unknown} matrix
   * @returns {boolean}
   */
  function isValid7x24(matrix) {
    return (
      Array.isArray(matrix) &&
      matrix.length === 7 &&
      matrix.every((row) => Array.isArray(row) && row.length === 24)
    );
  }

  /**
   * 2. 純 CSS Grid 7×24 發佈時段熱力矩陣（支援切換 "count" / "avg" 與原生 title 提示）
   * @param {HTMLElement} container
   * @param {Array<Array<number>>} matrixCount
   * @param {Array<Array<number>>} matrixAvg
   * @param {"count"|"avg"} [mode]
   */
  function heatmap7x24(container, matrixCount, matrixAvg, mode = "count") {
    if (!container) return;
    const hasCount = isValid7x24(matrixCount);
    const hasAvg = isValid7x24(matrixAvg);

    if (!hasCount && !hasAvg) {
      renderEmpty(container, "暫無 24×7 發佈時段分布資料。");
      return;
    }

    cleanupContainer(container);
    let activeMode = mode === "avg" && hasAvg ? "avg" : hasCount ? "count" : "avg";

    const outer = document.createElement("div");
    outer.className = "heatmap-wrap";

    const controls = document.createElement("div");
    controls.className = "heatmap-controls";

    const modeHint = document.createElement("span");
    modeHint.className = "heatmap-hint";

    const btnGroup = document.createElement("div");
    btnGroup.className = "heatmap-mode-group";

    const btnCount = document.createElement("button");
    btnCount.type = "button";
    btnCount.className = "btn btn-sm";
    btnCount.textContent = "發文篇數";
    btnCount.disabled = !hasCount;

    const btnAvg = document.createElement("button");
    btnAvg.type = "button";
    btnAvg.className = "btn btn-sm";
    btnAvg.textContent = "平均互動分";
    btnAvg.disabled = !hasAvg;

    btnGroup.append(btnCount, btnAvg);
    controls.append(modeHint, btnGroup);

    const scrollBox = document.createElement("div");
    scrollBox.className = "heatmap-scroll";

    const grid = document.createElement("div");
    grid.className = "heatmap-grid";
    grid.setAttribute("role", "grid");
    scrollBox.appendChild(grid);

    outer.append(controls, scrollBox);

    function renderGridCells() {
      const targetMatrix = activeMode === "avg" ? matrixAvg : matrixCount;
      btnCount.classList.toggle("btn-primary", activeMode === "count");
      btnAvg.classList.toggle("btn-primary", activeMode === "avg");
      modeHint.textContent =
        activeMode === "avg"
          ? "目前色階：各時段平均互動分（滑鼠移至格上可檢視數值）"
          : "目前色階：各時段發文篇數（滑鼠移至格上可檢視數值）";

      let maxVal = 0;
      for (let d = 0; d < 7; d += 1) {
        for (let h = 0; h < 24; h += 1) {
          const val = Number(targetMatrix[d][h]) || 0;
          if (val > maxVal) maxVal = val;
        }
      }

      const frag = document.createDocumentFragment();
      const corner = document.createElement("div");
      corner.className = "heatmap-corner";
      corner.textContent = "時段";
      frag.appendChild(corner);

      for (let h = 0; h < 24; h += 1) {
        const hLabel = document.createElement("div");
        hLabel.className = "heatmap-hour";
        hLabel.textContent = String(h).padStart(2, "0");
        frag.appendChild(hLabel);
      }

      for (let d = 0; d < 7; d += 1) {
        const dayEl = document.createElement("div");
        dayEl.className = "heatmap-day";
        dayEl.textContent = DAY_LABELS[d];
        frag.appendChild(dayEl);

        for (let h = 0; h < 24; h += 1) {
          const cVal = hasCount ? Math.max(0, Number(matrixCount[d][h]) || 0) : 0;
          const aVal = hasAvg ? Math.max(0, Number(matrixAvg[d][h]) || 0) : 0;
          const curVal = activeMode === "avg" ? aVal : cVal;
          const ratio = maxVal > 0 && curVal > 0 ? Math.min(1, curVal / maxVal) : 0;

          const cell = document.createElement("div");
          cell.className = "heatmap-cell";
          cell.setAttribute("role", "gridcell");

          if (ratio > 0) {
            const alpha = (0.16 + ratio * 0.84).toFixed(3);
            cell.style.backgroundColor = `rgba(37, 99, 235, ${alpha})`;
            if (ratio >= 0.58) {
              cell.style.color = "#ffffff";
            }
          }

          const hourStr = String(h).padStart(2, "0");
          const parts = [`${DAY_LABELS[d]} ${hourStr}:00–${hourStr}:59`];
          if (hasCount) parts.push(`發文篇數：${formatNumber(cVal)} 篇`);
          if (hasAvg) parts.push(`平均互動：${formatNumber(aVal)}`);
          const tip = parts.join(" ｜ ");
          cell.title = tip;
          cell.setAttribute("aria-label", tip);

          frag.appendChild(cell);
        }
      }

      grid.replaceChildren(frag);
    }

    btnCount.addEventListener("click", () => {
      if (hasCount && activeMode !== "count") {
        activeMode = "count";
        renderGridCells();
      }
    });

    btnAvg.addEventListener("click", () => {
      if (hasAvg && activeMode !== "avg") {
        activeMode = "avg";
        renderGridCells();
      }
    });

    renderGridCells();
    container.replaceChildren(outer);
  }

  /**
   * 定位浮動 Tooltip，確保不超出外層容器左右邊界
   * @param {HTMLElement} tooltip
   * @param {HTMLElement} wrap
   * @param {number} px
   * @param {number} py
   */
  function positionTooltip(tooltip, wrap, px, py) {
    const wrapW = wrap.clientWidth || 320;
    const tipW = tooltip.offsetWidth || 150;
    const tipH = tooltip.offsetHeight || 48;
    const clampedLeft = Math.max(8, Math.min(wrapW - tipW - 8, px - tipW / 2));
    const topPos = py - tipH - 12 >= 6 ? py - tipH - 12 : py + 14;
    tooltip.style.left = `${Math.round(clampedLeft)}px`;
    tooltip.style.top = `${Math.round(topPos)}px`;
  }

  /**
   * 3. Canvas 2D 時間趨勢折線圖（支援 DPR 高清縮放與 hover 顯示數值 tooltip）
   * @param {HTMLElement} container
   * @param {Array<Record<string, unknown>>} points
   * @param {{ xKey?: string, yKey?: string, label?: string, color?: string, height?: number }} [options]
   */
  function lineChart(container, points, options = {}) {
    if (!container) return;
    const {
      xKey = "date",
      yKey = "post_count",
      label = "數值",
      color = "#2563eb",
      height = 250
    } = options || {};

    if (!Array.isArray(points) || points.length === 0) {
      renderEmpty(container, "暫無時間趨勢資料可供繪製。");
      return;
    }

    cleanupContainer(container);
    const strokeColor = SAFE_COLOR_RE.test(color) ? color : "#2563eb";
    const cssHeight = Math.max(160, Number(height) || 250);

    const data = points.map((pt, idx) => ({
      xLabel: String((pt && pt[xKey]) ?? `#${idx + 1}`),
      yVal: Math.max(0, Number(pt && pt[yKey]) || 0),
      raw: pt
    }));

    const wrap = document.createElement("div");
    wrap.className = "canvas-chart-wrap";

    const canvas = document.createElement("canvas");
    canvas.className = "chart-canvas";
    canvas.setAttribute("role", "img");
    canvas.setAttribute("aria-label", `${label}折線圖，共 ${data.length} 筆資料點`);

    const tooltip = document.createElement("div");
    tooltip.className = "chart-tooltip hidden";
    const tipTitle = document.createElement("div");
    tipTitle.className = "chart-tooltip-title";
    const tipVal = document.createElement("div");
    tipVal.className = "chart-tooltip-val";
    tooltip.append(tipTitle, tipVal);

    wrap.append(canvas, tooltip);
    container.replaceChildren(wrap);

    let coords = [];
    let hoverIdx = -1;

    function draw() {
      const ctx = canvas.getContext("2d");
      if (!ctx) return;

      const dpr = getSafeDpr();
      const cssWidth = Math.max(260, Math.floor(wrap.clientWidth || container.clientWidth || 560));
      canvas.width = Math.round(cssWidth * dpr);
      canvas.height = Math.round(cssHeight * dpr);
      canvas.style.width = "100%";
      canvas.style.height = `${cssHeight}px`;

      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, cssWidth, cssHeight);

      const pad = { top: 20, right: 20, bottom: 34, left: 50 };
      const plotW = Math.max(40, cssWidth - pad.left - pad.right);
      const plotH = Math.max(40, cssHeight - pad.top - pad.bottom);

      let maxY = 0;
      for (const d of data) {
        if (d.yVal > maxY) maxY = d.yVal;
      }
      const scaleMaxY = maxY > 0 ? maxY * 1.1 : 1;

      // 繪製水平參考格線與 Y 軸刻度
      ctx.font = '11px -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft JhengHei", sans-serif';
      ctx.textBaseline = "middle";
      const ySteps = 4;
      for (let i = 0; i <= ySteps; i += 1) {
        const ratio = i / ySteps;
        const y = pad.top + plotH - ratio * plotH;
        const tickVal = maxY > 0 ? (scaleMaxY * ratio) : 0;

        ctx.strokeStyle = "#e2e8f0";
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(pad.left, y);
        ctx.lineTo(pad.left + plotW, y);
        ctx.stroke();

        ctx.fillStyle = "#64748b";
        ctx.textAlign = "right";
        ctx.fillText(formatNumber(Math.round(tickVal * 10) / 10), pad.left - 8, y);
      }

      // 計算各資料點像素座標
      coords = data.map((d, idx) => {
        const x =
          data.length === 1
            ? pad.left + plotW / 2
            : pad.left + (idx / (data.length - 1)) * plotW;
        const y = pad.top + plotH - (d.yVal / scaleMaxY) * plotH;
        return { x, y, item: d };
      });

      // 繪製 X 軸刻度標籤（自動抽樣避免重疊）
      const maxXTicks = Math.max(2, Math.floor(plotW / 78));
      const step = Math.max(1, Math.ceil(coords.length / maxXTicks));
      ctx.fillStyle = "#64748b";
      ctx.textAlign = "center";
      ctx.textBaseline = "top";
      for (let i = 0; i < coords.length; i += step) {
        const lbl = coords[i].item.xLabel;
        const shortLbl = lbl.length > 10 ? lbl.slice(5, 10) : lbl;
        ctx.fillText(shortLbl, coords[i].x, pad.top + plotH + 9);
      }

      // 繪製折線下方淡色漸層區域
      if (coords.length >= 2) {
        const grad = ctx.createLinearGradient(0, pad.top, 0, pad.top + plotH);
        grad.addColorStop(0, "rgba(37, 99, 235, 0.16)");
        grad.addColorStop(1, "rgba(37, 99, 235, 0.01)");
        ctx.fillStyle = grad;
        ctx.beginPath();
        ctx.moveTo(coords[0].x, pad.top + plotH);
        for (const c of coords) ctx.lineTo(c.x, c.y);
        ctx.lineTo(coords[coords.length - 1].x, pad.top + plotH);
        ctx.closePath();
        ctx.fill();
      }

      // 繪製主折線
      ctx.strokeStyle = strokeColor;
      ctx.lineWidth = 2.2;
      ctx.lineJoin = "round";
      ctx.lineCap = "round";
      ctx.beginPath();
      coords.forEach((c, idx) => {
        if (idx === 0) ctx.moveTo(c.x, c.y);
        else ctx.lineTo(c.x, c.y);
      });
      ctx.stroke();

      // 若有 hover 點則繪製垂直輔助線
      if (hoverIdx >= 0 && hoverIdx < coords.length) {
        const hc = coords[hoverIdx];
        ctx.save();
        ctx.strokeStyle = "#94a3b8";
        ctx.lineWidth = 1;
        ctx.setLineDash([4, 3]);
        ctx.beginPath();
        ctx.moveTo(hc.x, pad.top);
        ctx.lineTo(hc.x, pad.top + plotH);
        ctx.stroke();
        ctx.restore();
      }

      // 繪製節點圓點
      coords.forEach((c, idx) => {
        const isHovered = idx === hoverIdx;
        if (coords.length > 45 && !isHovered) return;
        ctx.beginPath();
        ctx.arc(c.x, c.y, isHovered ? 5.5 : 3.2, 0, Math.PI * 2);
        ctx.fillStyle = isHovered ? "#ffffff" : strokeColor;
        ctx.fill();
        ctx.lineWidth = isHovered ? 2.5 : 1.5;
        ctx.strokeStyle = strokeColor;
        ctx.stroke();
      });
    }

    canvas.addEventListener("mousemove", (ev) => {
      if (!coords.length) return;
      const rect = canvas.getBoundingClientRect();
      const mx = ev.clientX - rect.left;
      let bestIdx = -1;
      let bestDist = Infinity;
      for (let i = 0; i < coords.length; i += 1) {
        const dist = Math.abs(coords[i].x - mx);
        if (dist < bestDist) {
          bestDist = dist;
          bestIdx = i;
        }
      }
      if (bestIdx >= 0 && bestDist <= 36) {
        if (hoverIdx !== bestIdx) {
          hoverIdx = bestIdx;
          draw();
        }
        const hit = coords[bestIdx];
        tipTitle.textContent = hit.item.xLabel;
        tipVal.textContent = `${label}：${formatNumber(hit.item.yVal)}`;
        tooltip.classList.remove("hidden");
        positionTooltip(tooltip, wrap, hit.x, hit.y);
      } else if (hoverIdx !== -1) {
        hoverIdx = -1;
        tooltip.classList.add("hidden");
        draw();
      }
    });

    canvas.addEventListener("mouseleave", () => {
      if (hoverIdx !== -1) {
        hoverIdx = -1;
        draw();
      }
      tooltip.classList.add("hidden");
    });

    draw();
    bindResponsiveRedraw(container, wrap, draw);
  }

  /**
   * 4. Canvas 2D 字數與互動散點圖（支援 hover 提示與點擊僅開啟 http/https 連結）
   * @param {HTMLElement} container
   * @param {Array<Record<string, unknown>>} points
   * @param {{ xKey?: string, yKey?: string, urlKey?: string, xLabel?: string, yLabel?: string, height?: number }} [options]
   */
  function scatterChart(container, points, options = {}) {
    if (!container) return;
    const {
      xKey = "char_len",
      yKey = "engagement",
      urlKey = "url",
      xLabel = "字數",
      yLabel = "互動分",
      height = 260
    } = options || {};

    if (!Array.isArray(points) || points.length === 0) {
      renderEmpty(container, "暫無散點分布資料可供繪製。");
      return;
    }

    cleanupContainer(container);
    const cssHeight = Math.max(170, Number(height) || 260);
    const data = points.map((pt) => ({
      xVal: Math.max(0, Number(pt && pt[xKey]) || 0),
      yVal: Math.max(0, Number(pt && pt[yKey]) || 0),
      safeUrl: safeHttpUrl(pt && pt[urlKey]),
      raw: pt
    }));

    const wrap = document.createElement("div");
    wrap.className = "canvas-chart-wrap";

    const canvas = document.createElement("canvas");
    canvas.className = "chart-canvas";
    canvas.setAttribute("role", "img");
    canvas.setAttribute("aria-label", `${xLabel}對${yLabel}散點分布圖，共 ${data.length} 筆資料點`);

    const tooltip = document.createElement("div");
    tooltip.className = "chart-tooltip hidden";
    const tipMain = document.createElement("div");
    tipMain.className = "chart-tooltip-val";
    const tipSub = document.createElement("div");
    tipSub.className = "chart-tooltip-hint";
    tooltip.append(tipMain, tipSub);

    wrap.append(canvas, tooltip);
    container.replaceChildren(wrap);

    let plotted = [];
    let hoverIdx = -1;

    function draw() {
      const ctx = canvas.getContext("2d");
      if (!ctx) return;

      const dpr = getSafeDpr();
      const cssWidth = Math.max(260, Math.floor(wrap.clientWidth || container.clientWidth || 560));
      canvas.width = Math.round(cssWidth * dpr);
      canvas.height = Math.round(cssHeight * dpr);
      canvas.style.width = "100%";
      canvas.style.height = `${cssHeight}px`;

      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, cssWidth, cssHeight);

      const pad = { top: 20, right: 22, bottom: 38, left: 52 };
      const plotW = Math.max(40, cssWidth - pad.left - pad.right);
      const plotH = Math.max(40, cssHeight - pad.top - pad.bottom);

      let maxX = 0;
      let maxY = 0;
      for (const d of data) {
        if (d.xVal > maxX) maxX = d.xVal;
        if (d.yVal > maxY) maxY = d.yVal;
      }
      const scaleMaxX = maxX > 0 ? maxX * 1.08 : 1;
      const scaleMaxY = maxY > 0 ? maxY * 1.1 : 1;

      ctx.font = '11px -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft JhengHei", sans-serif';

      // Y 軸格線與刻度
      const ySteps = 4;
      ctx.textBaseline = "middle";
      for (let i = 0; i <= ySteps; i += 1) {
        const ratio = i / ySteps;
        const y = pad.top + plotH - ratio * plotH;
        const val = maxY > 0 ? scaleMaxY * ratio : 0;

        ctx.strokeStyle = "#e2e8f0";
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(pad.left, y);
        ctx.lineTo(pad.left + plotW, y);
        ctx.stroke();

        ctx.fillStyle = "#64748b";
        ctx.textAlign = "right";
        ctx.fillText(formatNumber(Math.round(val)), pad.left - 8, y);
      }

      // X 軸刻度與軸標題
      const xSteps = 4;
      ctx.textBaseline = "top";
      ctx.textAlign = "center";
      for (let i = 0; i <= xSteps; i += 1) {
        const ratio = i / xSteps;
        const x = pad.left + ratio * plotW;
        const val = maxX > 0 ? scaleMaxX * ratio : 0;
        ctx.fillStyle = "#64748b";
        ctx.fillText(formatNumber(Math.round(val)), x, pad.top + plotH + 8);
      }
      ctx.fillStyle = "#94a3b8";
      ctx.textAlign = "right";
      ctx.fillText(xLabel, pad.left + plotW, pad.top + plotH + 22);

      plotted = data.map((d) => ({
        x: pad.left + (d.xVal / scaleMaxX) * plotW,
        y: pad.top + plotH - (d.yVal / scaleMaxY) * plotH,
        item: d
      }));

      // 繪製散點
      plotted.forEach((p, idx) => {
        const isHovered = idx === hoverIdx;
        ctx.beginPath();
        ctx.arc(p.x, p.y, isHovered ? 7 : 4.6, 0, Math.PI * 2);
        ctx.fillStyle = isHovered ? "rgba(29, 78, 216, 0.92)" : "rgba(37, 99, 235, 0.58)";
        ctx.fill();
        ctx.lineWidth = isHovered ? 2 : 1;
        ctx.strokeStyle = isHovered ? "#1e3a8a" : "#2563eb";
        ctx.stroke();
      });
    }

    function findHitIndex(clientX, clientY) {
      if (!plotted.length) return -1;
      const rect = canvas.getBoundingClientRect();
      const mx = clientX - rect.left;
      const my = clientY - rect.top;
      let bestIdx = -1;
      let bestDistSq = 15 * 15;
      for (let i = 0; i < plotted.length; i += 1) {
        const dx = plotted[i].x - mx;
        const dy = plotted[i].y - my;
        const distSq = dx * dx + dy * dy;
        if (distSq <= bestDistSq) {
          bestDistSq = distSq;
          bestIdx = i;
        }
      }
      return bestIdx;
    }

    canvas.addEventListener("mousemove", (ev) => {
      const hitIdx = findHitIndex(ev.clientX, ev.clientY);
      if (hitIdx >= 0) {
        if (hoverIdx !== hitIdx) {
          hoverIdx = hitIdx;
          draw();
        }
        const hit = plotted[hitIdx];
        canvas.style.cursor = hit.item.safeUrl ? "pointer" : "default";
        tipMain.textContent = `${xLabel}：${formatNumber(hit.item.xVal)} ｜ ${yLabel}：${formatNumber(hit.item.yVal)}`;
        tipSub.textContent = hit.item.safeUrl ? "點擊開啟原貼文 ↗" : "";
        tipSub.classList.toggle("hidden", !hit.item.safeUrl);
        tooltip.classList.remove("hidden");
        positionTooltip(tooltip, wrap, hit.x, hit.y);
      } else {
        canvas.style.cursor = "default";
        if (hoverIdx !== -1) {
          hoverIdx = -1;
          draw();
        }
        tooltip.classList.add("hidden");
      }
    });

    canvas.addEventListener("mouseleave", () => {
      canvas.style.cursor = "default";
      if (hoverIdx !== -1) {
        hoverIdx = -1;
        draw();
      }
      tooltip.classList.add("hidden");
    });

    canvas.addEventListener("click", (ev) => {
      const hitIdx = findHitIndex(ev.clientX, ev.clientY);
      if (hitIdx < 0) return;
      const targetUrl = plotted[hitIdx].item.safeUrl;
      if (targetUrl) {
        window.open(targetUrl, "_blank", "noopener,noreferrer");
      }
    });

    draw();
    bindResponsiveRedraw(container, wrap, draw);
  }

  /**
   * 計算圓弧路徑座標（角度 0 度為正上方 -90 rad）
   * @param {number} cx
   * @param {number} cy
   * @param {number} r
   * @param {number} angleRad
   * @returns {{ x: number, y: number }}
   */
  function polarToCartesian(cx, cy, r, angleRad) {
    return {
      x: cx + r * Math.cos(angleRad),
      y: cy + r * Math.sin(angleRad)
    };
  }

  /**
   * 建立環形扇區 SVG Path 字串（支援單一分類 100% 雙半圓繪製）
   * @param {number} cx
   * @param {number} cy
   * @param {number} outerR
   * @param {number} innerR
   * @param {number} startAngle
   * @param {number} sweepAngle
   * @returns {string}
   */
  function buildDonutArcPath(cx, cy, outerR, innerR, startAngle, sweepAngle) {
    if (sweepAngle >= Math.PI * 2 - 0.0001) {
      const midAngle = startAngle + Math.PI;
      const oStart = polarToCartesian(cx, cy, outerR, startAngle);
      const oMid = polarToCartesian(cx, cy, outerR, midAngle);
      const iStart = polarToCartesian(cx, cy, innerR, startAngle);
      const iMid = polarToCartesian(cx, cy, innerR, midAngle);
      return [
        `M ${oStart.x.toFixed(3)} ${oStart.y.toFixed(3)}`,
        `A ${outerR} ${outerR} 0 1 1 ${oMid.x.toFixed(3)} ${oMid.y.toFixed(3)}`,
        `A ${outerR} ${outerR} 0 1 1 ${oStart.x.toFixed(3)} ${oStart.y.toFixed(3)}`,
        `M ${iStart.x.toFixed(3)} ${iStart.y.toFixed(3)}`,
        `A ${innerR} ${innerR} 0 1 0 ${iMid.x.toFixed(3)} ${iMid.y.toFixed(3)}`,
        `A ${innerR} ${innerR} 0 1 0 ${iStart.x.toFixed(3)} ${iStart.y.toFixed(3)}`,
        "Z"
      ].join(" ");
    }

    const endAngle = startAngle + sweepAngle;
    const largeArc = sweepAngle > Math.PI ? 1 : 0;
    const oStart = polarToCartesian(cx, cy, outerR, startAngle);
    const oEnd = polarToCartesian(cx, cy, outerR, endAngle);
    const iEnd = polarToCartesian(cx, cy, innerR, endAngle);
    const iStart = polarToCartesian(cx, cy, innerR, startAngle);

    return [
      `M ${oStart.x.toFixed(3)} ${oStart.y.toFixed(3)}`,
      `A ${outerR} ${outerR} 0 ${largeArc} 1 ${oEnd.x.toFixed(3)} ${oEnd.y.toFixed(3)}`,
      `L ${iEnd.x.toFixed(3)} ${iEnd.y.toFixed(3)}`,
      `A ${innerR} ${innerR} 0 ${largeArc} 0 ${iStart.x.toFixed(3)} ${iStart.y.toFixed(3)}`,
      "Z"
    ].join(" ");
  }

  /**
   * 5. 原生 inline SVG 環圈圖（全面使用 createElementNS + 固定 viewBox + 弧段與圖例）
   * @param {HTMLElement} container
   * @param {Array<{ label?: string, value?: number, count?: number, color?: string }>} slices
   */
  function donutChart(container, slices) {
    if (!container) return;
    if (!Array.isArray(slices) || slices.length === 0) {
      renderEmpty(container, "暫無分類佔比資料可供顯示。");
      return;
    }

    const normalized = slices
      .map((s, idx) => {
        const rawVal = s && (s.value !== undefined ? s.value : s.count);
        const val = Math.max(0, Number(rawVal) || 0);
        const rawColor = s && typeof s.color === "string" ? s.color.trim() : "";
        const color = SAFE_COLOR_RE.test(rawColor)
          ? rawColor
          : DEFAULT_PALETTE[idx % DEFAULT_PALETTE.length];
        return {
          label: String((s && s.label) ?? `項目 ${idx + 1}`),
          value: val,
          color
        };
      })
      .filter((s) => s.value > 0);

    const total = normalized.reduce((acc, cur) => acc + cur.value, 0);
    if (normalized.length === 0 || total <= 0) {
      renderEmpty(container, "暫無大於 0 的分類佔比資料。");
      return;
    }

    cleanupContainer(container);

    const wrap = document.createElement("div");
    wrap.className = "donut-wrap";

    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", "0 0 200 200");
    svg.setAttribute("class", "donut-svg");
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", `分類佔比環圈圖，總計 ${formatNumber(total)}`);

    const cx = 100;
    const cy = 100;
    const outerR = 84;
    const innerR = 54;
    let currentAngle = -Math.PI / 2;

    const legend = document.createElement("div");
    legend.className = "donut-legend";

    normalized.forEach((slice) => {
      const fraction = slice.value / total;
      const sweep = fraction * Math.PI * 2;
      const pctText = `${(fraction * 100).toFixed(1)}%`;

      const path = document.createElementNS(SVG_NS, "path");
      path.setAttribute("d", buildDonutArcPath(cx, cy, outerR, innerR, currentAngle, sweep));
      path.setAttribute("fill", slice.color);
      path.setAttribute("fill-rule", "evenodd");
      path.setAttribute("stroke", "#ffffff");
      path.setAttribute("stroke-width", normalized.length > 1 ? "1.5" : "0");

      const svgTitle = document.createElementNS(SVG_NS, "title");
      svgTitle.textContent = `${slice.label}：${formatNumber(slice.value)}（${pctText}）`;
      path.appendChild(svgTitle);
      svg.appendChild(path);

      currentAngle += sweep;

      const itemEl = document.createElement("div");
      itemEl.className = "donut-legend-item";

      const leftEl = document.createElement("div");
      leftEl.className = "donut-legend-left";

      const swatch = document.createElement("span");
      swatch.className = "donut-swatch";
      swatch.style.backgroundColor = slice.color;

      const lblEl = document.createElement("span");
      lblEl.className = "donut-legend-label";
      lblEl.textContent = slice.label;

      leftEl.append(swatch, lblEl);

      const valEl = document.createElement("span");
      valEl.className = "donut-legend-val";
      valEl.textContent = `${formatNumber(slice.value)} (${pctText})`;

      itemEl.append(leftEl, valEl);
      legend.appendChild(itemEl);
    });

    const centerSub = document.createElementNS(SVG_NS, "text");
    centerSub.setAttribute("x", String(cx));
    centerSub.setAttribute("y", String(cy - 10));
    centerSub.setAttribute("text-anchor", "middle");
    centerSub.setAttribute("fill", "#64748b");
    centerSub.setAttribute("font-size", "12");
    centerSub.textContent = "總計";

    const centerVal = document.createElementNS(SVG_NS, "text");
    centerVal.setAttribute("x", String(cx));
    centerVal.setAttribute("y", String(cy + 14));
    centerVal.setAttribute("text-anchor", "middle");
    centerVal.setAttribute("fill", "#0f172a");
    centerVal.setAttribute("font-size", "18");
    centerVal.setAttribute("font-weight", "700");
    centerVal.textContent = formatNumber(total);

    svg.append(centerSub, centerVal);
    wrap.append(svg, legend);
    container.replaceChildren(wrap);
  }

  window.ThreadsCharts = {
    barList,
    heatmap7x24,
    lineChart,
    scatterChart,
    donutChart
  };
})();
