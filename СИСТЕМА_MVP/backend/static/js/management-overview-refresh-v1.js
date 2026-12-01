(function (window, document) {
    "use strict";

    const selector = "[data-management-overview-live]";

    function setSource(root, selected) {
        for (const panel of root.querySelectorAll("[data-overview-source]")) {
            panel.hidden = panel.dataset.overviewSource !== selected;
        }
        for (const button of root.querySelectorAll("[data-overview-source-button]")) {
            button.setAttribute("aria-expanded", String(button.dataset.overviewSourceButton === selected));
        }
    }

    document.addEventListener("click", event => {
        const button = event.target.closest("[data-overview-source-button]");
        if (!button) return;
        const root = button.closest(selector);
        const key = button.getAttribute("aria-expanded") === "true" ? null : button.dataset.overviewSourceButton;
        setSource(root, key);
        if (key) root.querySelector("#overview-source-" + key).scrollIntoView({block: "nearest"});
    });

    function reportIsOpen() {
        return document.querySelector("dialog.shift-history-dialog[open]") !== null;
    }

    window.applyOperationalStateRefresh = async function (context) {
        const live = document.querySelector(selector);
        if (!live || document.hidden) return {deferred: true, reason: "overview_not_visible"};
        if (reportIsOpen()) return {deferred: true, reason: "overview_details_in_use"};

        const url = new URL(window.location.href);
        const date = document.querySelector(".management-dashboard-filters [name=date]");
        if (date && date.value) url.searchParams.set("date", date.value);
        url.searchParams.set("_operational_fragment", "management-overview");

        try {
            const response = await window.fetch(url, {
                credentials: "same-origin", cache: "no-store", headers: {"Accept": "application/json"}
            });
            if (!response.ok || response.redirected) throw new Error("overview response");
            const payload = await response.json();
            if (payload.contract !== "operational-fragment-v1" || payload.screen !== "management-overview"
                || !Number.isSafeInteger(payload.version) || !context.isCurrentSnapshot(payload.version)) {
                return {deferred: true, reason: "overview_stale_fragment"};
            }
            const fragment = new DOMParser().parseFromString(payload.html, "text/html").querySelector(selector);
            if (!fragment) throw new Error("overview root");
            if (!live.isConnected || document.hidden) return {deferred: true, reason: "overview_not_visible"};
            if (reportIsOpen()) return {deferred: true, reason: "overview_details_in_use"};

            const scrollContainer = live.closest(".dispatcher-analytics-shell");
            const scrollPosition = scrollContainer ? scrollContainer.scrollTop : 0;
            const details = new Map(Array.from(live.querySelectorAll("details[data-overview-detail]"), element =>
                [element.dataset.overviewDetail, element]));
            const focused = document.activeElement;
            let restoredFocus;
            for (const element of fragment.querySelectorAll("details[data-overview-detail]")) {
                const previous = details.get(element.dataset.overviewDetail);
                if (!previous) continue;
                element.open = previous.open;
                if (previous.querySelector("summary") === focused) restoredFocus = element.querySelector("summary");
            }
            const sourceButton = live.querySelector("[data-overview-source-button][aria-expanded=true]");
            setSource(fragment, sourceButton?.dataset.overviewSourceButton);
            if (focused?.dataset.overviewSourceButton) {
                restoredFocus = [...fragment.querySelectorAll("[data-overview-source-button]")]
                    .find(button => button.dataset.overviewSourceButton === focused.dataset.overviewSourceButton);
            }
            if (focused?.matches("a[data-overview-machine]")) {
                restoredFocus = [...fragment.querySelectorAll("a[data-overview-machine]")]
                    .find(link => new URL(link.getAttribute("href"), window.location.href).pathname === focused.pathname);
            }
            if (live.contains(focused) && !restoredFocus) {
                return {deferred: true, reason: "overview_details_in_use"};
            }
            const shiftScroll = live.querySelector("[data-overview-shift-scroll]")?.scrollLeft || 0;
            live.replaceChildren(...fragment.childNodes);
            const shiftTable = live.querySelector("[data-overview-shift-scroll]");
            if (shiftTable) shiftTable.scrollLeft = shiftScroll;
            restoredFocus?.focus({preventScroll: true});
            if (scrollContainer) scrollContainer.scrollTop = scrollPosition;
            return {applied: true, version: payload.version};
        } catch (error) {
            return {deferred: true, reason: "overview_fragment_failed"};
        }
    };
})(window, document);
