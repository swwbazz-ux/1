(() => {
    "use strict";
    const form = document.querySelector("[data-report-period]");
    if (!form) return;

    const date = form.elements.date;
    const output = form.querySelector(".gd-report-output");
    const linkSelector = output.querySelector("[data-reports-back]") ? "[data-reports-back]" : "[data-summary-export]";
    const error = form.querySelector("[role=alert]");
    const groups = form.querySelectorAll(".gd-report-shifts");
    const results = () => document.querySelector(".gd-reports .dispatcher-reports-layout");
    let applied = new URLSearchParams(new FormData(form));
    let pending;

    function selectOption(group, value) {
        group.querySelector("input").value = value;
        for (const button of group.querySelectorAll("button")) {
            const option = button.dataset.shift ?? button.dataset.waitMode;
            button.setAttribute("aria-pressed", String(option === value));
        }
    }

    function setBusy(busy) {
        form.setAttribute("aria-busy", String(busy));
        output.inert = busy;
        results().inert = busy;
    }

    async function applyPeriod() {
        pending?.abort();
        pending = null;
        error.textContent = "";
        if (!date.value) date.value = applied.get("date");
        const query = new URLSearchParams(new FormData(form));
        if (query.toString() === applied.toString()) {
            setBusy(false);
            return;
        }

        // Быстрое листание дней не должно вернуть запоздалый ответ от предыдущей даты.
        const request = new AbortController();
        pending = request;
        const timer = setTimeout(() => request.abort(), 15000);
        const url = new URL(location.href);
        url.search = query.toString();
        setBusy(true);
        try {
            const response = await fetch(url, {
                cache: "no-store", credentials: "same-origin", redirect: "error", signal: request.signal,
            });
            if (!response.ok) throw new Error("report-period");
            const html = await response.text();
            if (pending !== request) return;
            const doc = new DOMParser().parseFromString(html, "text/html");
            const fresh = doc.querySelector("[data-report-period]");
            const content = doc.querySelector(".gd-reports .dispatcher-reports-layout");
            const link = fresh?.querySelector(linkSelector);
            if (!link || !content || new URLSearchParams(new FormData(fresh)).toString() !== query.toString()) {
                throw new Error("report-period-mismatch");
            }
            history.replaceState(history.state, "", url);
            results().replaceWith(content);
            output.querySelector(linkSelector).href = link.href;
            applied = query;
            form.dispatchEvent(new Event("report-period:applied"));
        } catch (_) {
            if (pending !== request) return;
            date.value = applied.get("date");
            for (const group of groups) selectOption(group, applied.get(group.querySelector("input").name));
            error.textContent = "Не удалось обновить отчёты. Сохранены предыдущие настройки.";
        } finally {
            clearTimeout(timer);
            if (pending === request) {
                pending = null;
                setBusy(false);
            }
        }
    }

    form.addEventListener("submit", event => {
        event.preventDefault();
        applyPeriod();
    });
    date.addEventListener("change", applyPeriod);
    for (const step of form.querySelectorAll("[data-day-step]")) {
        step.addEventListener("click", () => {
            if (!date.value) date.value = applied.get("date");
            date.stepUp(Number(step.dataset.dayStep));
            applyPeriod();
        });
    }
    for (const group of groups) {
        group.addEventListener("click", event => {
            const button = event.target.closest("button");
            if (!button) return;
            selectOption(group, button.dataset.shift ?? button.dataset.waitMode);
            applyPeriod();
        });
    }
})();
