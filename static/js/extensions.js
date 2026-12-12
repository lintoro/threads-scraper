/**
 * Threads Scraper v3.0 擴充分頁導覽與跨分頁連動控制模組
 * - 管理頂部四分頁切換（accounts / trends / replies / analytics）
 * - 自動同步與還原 location.hash，並提供全域 window.ThreadsTabs.switchTo(tabName)
 */
(() => {
  "use strict";

  const VALID_TABS = ["accounts", "trends", "replies", "analytics"];
  let currentTab = "accounts";
  let initialized = false;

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
      if (parsed !== currentTab || !initialized) {
        switchTo(parsed, { updateHash: false });
      }
    } else if (!initialized) {
      switchTo("accounts", { updateHash: false });
    }
  }

  /**
   * 綁定頂部導覽按鈕點擊、鍵盤方向鍵切換與 hashchange 監聽
   */
  function initTabs() {
    if (initialized) return;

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
    initialized = true;
  }

  window.ThreadsTabs = {
    VALID_TABS: VALID_TABS.slice(),
    switchTo,
    getCurrentTab: () => currentTab
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initTabs);
  } else {
    initTabs();
  }
})();
