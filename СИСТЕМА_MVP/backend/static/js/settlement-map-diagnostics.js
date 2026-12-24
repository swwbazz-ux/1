(function (window, document) {
    "use strict";

    function visible(node) {
        return node && node.offsetWidth > 0 && node.offsetHeight > 0;
    }

    // Buttons of different heights may share a row. A two-line caption is not a second row.
    function wraps(container, selector) {
        if (!visible(container)) return false;
        let top = -Infinity;
        let bottom = Infinity;
        for (const node of container.querySelectorAll(selector)) {
            if (!visible(node)) continue;
            const rect = node.getBoundingClientRect();
            top = Math.max(top, rect.top);
            bottom = Math.min(bottom, rect.bottom);
        }
        return top >= bottom;
    }

    function measure() {
        const root = document.querySelector("[data-settlement-root]");
        if (!root || document.hidden || document.querySelector("dialog[open], [aria-modal='true']:not([hidden])")) return null;
        const bar = root.querySelector(".settlement-map-entry");
        if (!visible(bar) || root.querySelector(
            '[data-map-tools-toggle][aria-expanded="true"], [data-map-lists-toggle][aria-expanded="true"], ' +
            '.settlement-shift-info[open], .settlement-watch-extensions[open]'
        )) return null;

        const floor = Array.from(root.querySelectorAll(
            "#settlement-map-list .settlement-floor-scroll, .settlement-preparation-floors .settlement-floor-scroll"
        )).find(visible);
        if (!floor || !window.screen) return null;

        let left = 0, top = 0;
        let right = document.documentElement.clientWidth;
        let bottom = document.documentElement.clientHeight;
        let clipped = false;
        let scrollX = false;
        let scrollY = false;
        for (let node = floor; node; node = node.parentElement) {
            const style = window.getComputedStyle(node);
            const page = node === document.scrollingElement;
            const bounds = node.getBoundingClientRect();
            if (node === floor || style.overflowX !== "visible") {
                left = Math.max(left, bounds.left);
                right = Math.min(right, bounds.right);
            }
            if (node === floor || style.overflowY !== "visible") {
                top = Math.max(top, bounds.top);
                bottom = Math.min(bottom, bounds.bottom);
            }
            if (node.scrollWidth > node.clientWidth + 1 && (page || /auto|scroll/.test(style.overflowX))) scrollX = true;
            if (node.scrollHeight > node.clientHeight + 1 && (page || /auto|scroll/.test(style.overflowY))) scrollY = true;
        }

        // Test actual tiles, including the last row, even when overflow is hidden.
        for (const tile of floor.querySelectorAll(".settlement-room, .settlement-bed")) {
            const rect = tile.getBoundingClientRect();
            if (!rect.width || !rect.height) continue;
            if (rect.left < left - 1 || rect.top < top - 1 || rect.right > right + 1 || rect.bottom > bottom + 1) {
                clipped = true;
                break;
            }
        }
        const compact = visible(bar.querySelector("[data-map-tools-toggle]"));
        const saved = floor.closest('[data-map-mode-panel="saved"]');
        const next = root.hasAttribute("data-showing-preparation") ||
            bar.querySelector('[data-map-mode="next"][aria-pressed="true"]');
        return {
            view: saved ? "saved" : next ? "next" : "current",
            screen_w: window.screen.width, screen_h: window.screen.height,
            window_w: window.innerWidth, window_h: window.innerHeight,
            scale: Math.round(window.devicePixelRatio * 100),
            map_w: floor.clientWidth, map_h: floor.clientHeight, bar_h: bar.offsetHeight,
            scroll_x: scrollX, scroll_y: scrollY, clipped: clipped, compact: compact,
            wrapped: wraps(bar, "button, a, summary") ||
                wraps(document.querySelector(".clerk-workplace-header .admin-console-nav"), "a, button")
        };
    }

    window.SettlementMapDiagnostics = {measure: measure};
})(window, document);
