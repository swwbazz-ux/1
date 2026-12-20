// Включается только в приложении диспетчера, до запуска общего realtime-клиента.
(function configureDispatcherRealtime(config) {
    "use strict";

    const screen = config.screens.find(item =>
        item.enabled !== false && new RegExp(item.path).test(location.pathname)
    );
    if (!screen) return;

    // Цвет точки отражает связь, даже когда обновление отложено из-за ввода или перетаскивания.
    screen.transportIndicator = true;
    if (screen.customRefresh || screen.mode === "custom") return;

    // У связанных /reports/ общий маршрут с руководством. Формы и новые страницы
    // диспетчера по умолчанию следят за связью без перезагрузки и ручного подтверждения.
    if (screen.mode === "manual") {
        screen.mode = "connection";
        screen.persistDeliveryCursor = false;
        screen.pollIntervalMs = config.observerPollIntervalMs;
    }

    const linkedReport = /^\/reports\/(?:customer-daily|volume|downtimes)\/?$/.test(location.pathname);
    const catalog = screen.name === "dispatcher-catalog";
    const builder = /^\/reports\/templates\/?$/.test(location.pathname);
    let results = linkedReport
        ? ".management-linked-report-content > section:not(.dispatcher-linked-filter-card, .dispatcher-linked-actions-card)"
        : ".dispatcher-analytics-board > :is(.dispatcher-reports-layout, .dispatcher-analytics-grid, .dispatcher-management-layout)";
    if (catalog) {
        results = ".dispatcher-catalog-title small, .dispatcher-catalog-list > :is(table, .dispatcher-catalog-empty), [data-downtime-order-list]";
    } else if (builder) {
        results = ".management-linked-report-content > .dashboard-grid > .card > .table-wrap";
    }
    if (!document.querySelector(results) || window.applyOperationalStateRefresh) return;

    // Только результаты. Шапка, фильтры, конструктор и черновики остаются в текущем документе.
    function filterValues(doc) {
        const forms = doc.querySelectorAll(".dispatcher-analytics-board form[method='get'], .dispatcher-catalog-search");
        return Array.from(forms, form => new URLSearchParams(new FormData(form)).toString()).join("\n");
    }

    let initialFilters = filterValues(document);
    let reportUrl = new URL(location.href);
    // У страницы без параметров дата по умолчанию может смениться, пока отчёт открыт.
    const date = document.querySelector(".dispatcher-analytics-board form[method='get'] input[name='date']");
    if (date?.value) reportUrl.searchParams.set("date", date.value);
    // У панели отчётов период меняется без перехода на новую страницу.
    // Переключаем фоновое чтение только после успешной замены карточек.
    const periodForm = document.querySelector("[data-report-period]");
    if (periodForm) {
        periodForm.addEventListener("report-period:applied", () => {
            initialFilters = filterValues(document);
            reportUrl = new URL(location.href);
        });
    }
    const panels = ".dispatcher-transport-table-wrap, .table-wrap, .dispatcher-report-template-list";
    function inUse() {
        return document.hidden || window.getSelection()?.isCollapsed === false
            || document.querySelector("body.modal-open, .is-dragging, .dispatcher-dragging, #app-confirm-modal:not([hidden])")
            || document.querySelector(".is-dragging-reason, [data-downtime-order-list][aria-busy='true']")
            || document.activeElement?.matches("input, select, textarea, [contenteditable]")
            || document.activeElement?.closest(results + ", .dispatcher-reason-archive")
            || filterValues(document) !== initialFilters;
    }

    function reasonOrder() {
        return Array.from(document.querySelectorAll("[data-downtime-id]"), el => el.dataset.downtimeId).join(",");
    }

    // У сетки есть обработчики перетаскивания, у образца — связь с полями редактора.
    function updateReasons(list, next, fresh) {
        const sample = list.querySelector("[data-downtime-draft], [data-downtime-editing]");
        const placeholder = next.querySelector("[data-downtime-draft], [data-downtime-editing]");
        if (sample && placeholder && sample.dataset.downtimeId === placeholder.dataset.downtimeId) {
            placeholder.replaceWith(sample);
        }
        list.replaceChildren(...next.childNodes);
        const empty = ".dispatcher-downtime-preview > .dispatcher-catalog-empty";
        document.querySelector(empty)?.remove();
        if (fresh.querySelector(empty)) list.before(fresh.querySelector(empty));
    }

    function updateArchive(fresh) {
        const archive = document.querySelector(".dispatcher-reason-archive");
        const next = fresh.querySelector(".dispatcher-reason-archive");
        if (!next) archive?.remove();
        else if (!archive) document.querySelector(".dispatcher-catalog-list").append(next);
        else {
            next.open = archive.open;
            if (!archive.isEqualNode(next)) archive.replaceWith(next);
        }
    }

    screen.mode = "custom";
    screen.customRefresh = true;
    screen.persistDeliveryCursor = false;
    screen.pollIntervalMs = config.observerPollIntervalMs;
    // Сохранение шаблона не создаёт события в производственном журнале.
    if (builder || document.querySelector(".dispatcher-reports-layout")) {
        screen.foregroundReconcile = true;
        config.truthRefreshIntervalMs = 60000;
    }
    window.applyOperationalStateRefresh = async function (context) {
        const busy = {deferred: true, reason: "dispatcher_report_in_use"};
        const failed = {deferred: true, reason: "dispatcher_report_refresh_failed"};
        if (inUse()) return busy;

        const url = location.href;
        const order = catalog && reasonOrder();
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 15000);
        try {
            const response = await fetch(reportUrl, {
                cache: "no-store", credentials: "same-origin", redirect: "error",
                headers: {Accept: "text/html"}, signal: controller.signal
            });
            if (!response.ok || !response.headers.get("Content-Type")?.includes("text/html")) return failed;
            const html = await response.text();
            if (location.href !== url || !context.isCurrentSnapshot(context.version) || inUse()) return busy;
            if (catalog && order !== reasonOrder()) return busy;

            const fresh = new DOMParser().parseFromString(html, "text/html");
            const version = Number(fresh.body.dataset.operationalStateVersion);
            if (version > 0 && version < context.version) return failed;
            const before = Array.from(document.querySelectorAll(results));
            const after = fresh.querySelectorAll(results);
            if (!before.length || before.length !== after.length || filterValues(fresh) !== initialFilters
                || before.some((node, i) => node.querySelector("form") || after[i].querySelector("form"))) return failed;

            if (catalog) updateArchive(fresh);
            before.forEach((node, i) => {
                if (node.isEqualNode(after[i])) return;
                const view = window.AppOperationalFragment.captureView(node);
                if (catalog && node.matches("[data-downtime-order-list]")) {
                    updateReasons(node, after[i], fresh);
                    window.AppOperationalFragment.restoreView(node, view);
                    return;
                }
                const offsets = Array.from(node.querySelectorAll(panels), panel => [panel.scrollLeft, panel.scrollTop]);
                node.replaceWith(after[i]);
                window.AppOperationalFragment.restoreView(after[i], view);
                after[i].querySelectorAll(panels).forEach((panel, index) => {
                    if (offsets[index]) panel.scrollTo(...offsets[index]);
                });
            });
            return {applied: true, version: context.version};
        } finally {
            clearTimeout(timeout);
        }
    };
})(window.AppRealtimeConfig);
