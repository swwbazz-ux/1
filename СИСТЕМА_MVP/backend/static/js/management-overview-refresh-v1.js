(function (window, document) {
    "use strict";

    const selector = "[data-management-overview-live]";

    function reportIsOpen() {
        return document.querySelector(".overview-dialog[open], .shift-history-dialog[open]") !== null;
    }

    window.applyOperationalStateRefresh = async function (context) {
        const live = document.querySelector(selector);
        if (!live || document.hidden) return {deferred: true, reason: "overview_not_visible"};
        if (reportIsOpen()) return {deferred: true, reason: "overview_details_in_use"};

        const url = new URL(window.location.href);
        const date = document.querySelector(".management-dashboard-filters [name=date]");
        const filterChanging = () => date?.value !== date?.defaultValue || live.closest('[aria-busy="true"]');
        if (filterChanging()) return {deferred: true, reason: "overview_date_changing"};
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
            if (filterChanging()) return {deferred: true, reason: "overview_date_changing"};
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
            if (focused?.dataset.overviewSourceButton) {
                restoredFocus = [...fragment.querySelectorAll("[data-overview-source-button]")]
                    .find(button => button.dataset.overviewSourceButton === focused.dataset.overviewSourceButton);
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
