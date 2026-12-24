(() => {
    "use strict";
    const overview = document.querySelector("[data-duty-overview]");
    if (!overview) return;
    const categories = document.querySelector(".deputy-duty-page .deputy-category-nav");
    if (categories) categories.scrollLeft = categories.scrollWidth - categories.clientWidth;
    if (!window.fetch || !window.AbortController) return;

    let filters, search, profession, status, reset, notice;
    let timer;
    let request;
    let typing = false;

    function bindPanel(previous) {
        notice = overview.querySelector("[data-duty-request-error]");
        filters = overview.querySelector("[data-duty-filters]");
        search = filters?.elements.q;
        profession = filters?.elements.profession;
        status = filters?.elements.status;
        reset = filters?.querySelector("[data-duty-reset]");
        if (!filters) {
            const board = overview.querySelector("[data-reserve-board]");
            window.bindDeputyReserve(board, state => show(new URL(location.href), null, state), previous);
        }
    }

    function revealReserve() {
        if (!filters && window.matchMedia("(max-width: 1180px), (max-height: 580px)").matches) {
            overview.querySelector(".duty-panel").scrollIntoView({block: "start"});
        }
    }

    function filterUrl() {
        const url = new URL(filters.action);
        if (filters.elements.housing) url.searchParams.set("housing", filters.elements.housing.value);
        if (search.value.trim()) url.searchParams.set("q", search.value.trim());
        if (profession.value) url.searchParams.set("profession", profession.value);
        if (status.value !== "all") url.searchParams.set("status", status.value);
        return url;
    }

    function cancelPending() {
        clearTimeout(timer);
        if (request) request.abort();
        request = null;
    }

    function setBusy(busy) {
        const results = overview.querySelector("[data-duty-results], [data-reserve-board]");
        results.setAttribute("aria-busy", String(busy));
        results.inert = busy;
    }

    async function show(url, historyMode, previous) {
        cancelPending();
        const current = new AbortController();
        request = current;
        setBusy(true);
        notice.hidden = true;
        try {
            const response = await fetch(url, {headers: {"X-Duty-Overview": "1"}, signal: current.signal});
            if (response.redirected) {
                window.location.assign(response.url);
                return;
            }
            if (!response.ok) throw new Error();
            const next = new DOMParser().parseFromString(await response.text(), "text/html");
            const updated = next.querySelector("[data-duty-overview]");
            if (current.signal.aborted) return;
            if (!updated) throw new Error();

            const focusKey = document.activeElement?.dataset.dutyStatus;
            overview.querySelector(".duty-heading").replaceWith(updated.querySelector(".duty-heading"));
            overview.querySelector(".duty-metrics").replaceWith(updated.querySelector(".duty-metrics"));
            const nextForm = updated.querySelector("[data-duty-filters]");
            if (filters && nextForm) {
                // Сохраняем поле поиска и курсор при обновлении обычного списка.
                overview.querySelector("[data-duty-results]").replaceWith(updated.querySelector("[data-duty-results]"));
                const nextProfession = nextForm.elements.profession.value;
                profession.replaceChildren(...Array.from(nextForm.elements.profession.options));
                profession.value = nextProfession;
                status.value = nextForm.elements.status.value;
                reset.hidden = updated.querySelector("[data-duty-reset]").hidden;
            } else {
                overview.querySelector(".duty-panel").replaceWith(updated.querySelector(".duty-panel"));
                bindPanel(previous);
            }
            if (historyMode && url.href !== location.href) history[historyMode](null, "", url);
            if (focusKey) overview.querySelector('[data-duty-status="' + focusKey + '"]')?.focus({preventScroll: true});
            if (historyMode) revealReserve();
        } catch (error) {
            if (current.signal.aborted) return;
            notice.textContent = "Не удалось обновить список. Показан предыдущий результат. Повторите действие.";
            notice.hidden = false;
        } finally {
            if (request === current) setBusy(false);
        }
    }

    const arrival = document.querySelector("[data-arrival-dialog]");
    if (arrival) overview.addEventListener("click", event => {
        const row = event.target.closest(".deputy-duty-row.arrival-missing, [data-arrival-person], [data-arrival-open]");
        if (!row) return;
        const person = row.closest(".deputy-duty-row").querySelector("[data-arrival-person]");
        if (!person) return;
        const data = person.dataset;
        arrival.querySelector("h2").textContent = person.textContent;
        arrival.querySelector("[data-arrival-job-label]").textContent =
            data.arrivalJob + (data.arrivalNumber ? " · Таб. " + data.arrivalNumber : "");
        window.prepareArrivalDecision(arrival, arrival.dataset.url, data.arrivalPerson,
            data.arrivalRevision, data.declined === "1", () => {
                arrival.close();
                show(filterUrl());
            });
        arrival.showModal();
    });

    function filterNow() {
        typing = false;
        show(filterUrl(), "pushState");
    }

    bindPanel();
    revealReserve();
    overview.addEventListener("submit", event => {
        if (event.target !== filters) return;
        event.preventDefault();
        filterNow();
    });
    overview.addEventListener("change", event => {
        if (event.target === profession) return filterNow();
        if (!event.target.matches('.duty-edit-form select[name="status"]')) return;
        const reserved = event.target.value === "reserve";
        for (const field of event.target.form.querySelectorAll("[data-duty-work]")) {
            field.hidden = reserved;
            field.querySelector("input, select").disabled = reserved;
        }
    });
    overview.addEventListener("input", event => {
        if (event.target !== search) return;
        cancelPending();
        setBusy(true);
        if (event.isComposing) return;
        const mode = typing ? "replaceState" : "pushState";
        timer = setTimeout(() => {
            typing = true;
            show(filterUrl(), mode);
        }, 250);
    });
    overview.addEventListener("click", event => {
        const link = event.target.closest("a[data-duty-status], a[data-duty-reset]");
        if (!link || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        if (!filters) {
            if (!overview.querySelector("[data-reserve-board].is-pending")) show(new URL(link.href), "pushState");
            return;
        }
        if (link === reset) {
            search.value = "";
            profession.value = "";
            status.value = "all";
            search.focus();
        } else {
            status.value = link.dataset.dutyStatus;
        }
        filterNow();
    });
    window.addEventListener("popstate", () => {
        typing = false;
        const url = new URL(location.href);
        if (search) search.value = url.searchParams.get("q") || "";
        show(url);
    });
})();
