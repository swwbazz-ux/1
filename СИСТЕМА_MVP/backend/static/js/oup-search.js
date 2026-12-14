(function () {
    "use strict";

    // Keep the search on this history entry only, outside URLs and persistent storage.
    const back = document.querySelector(".oup-card-back");
    if (back && document.referrer && history.length > 1 && performance.getEntriesByType("navigation")[0]?.type === "navigate") {
        const previous = new URL(document.referrer);
        if (previous.origin === location.origin && previous.pathname === back.pathname) {
            document.querySelectorAll('a[href^="#"]').forEach(link => {
                link.addEventListener("click", event => {
                    if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
                    const target = document.getElementById(link.hash.slice(1));
                    if (!target) return;
                    event.preventDefault();
                    history.replaceState(history.state, "", link.hash);
                    target.scrollIntoView();
                    if (!target.matches("input,textarea,select,button,[tabindex]")) target.tabIndex = -1;
                    target.focus({preventScroll: true});
                });
            });
            back.addEventListener("click", event => {
                if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
                event.preventDefault();
                history.back();
            });
        }
    }

    const form = document.querySelector("[data-oup-employee-filter-form], [data-oup-log-form]");
    if (!form) return;
    const search = form.querySelector("[data-oup-employee-search]");
    const clear = form.querySelector(".oup-clear");
    const error = document.querySelector(".oup-search-error");
    const log = form.hasAttribute("data-oup-log-form");
    const selects = Array.from(form.querySelectorAll("select"));
    const quick = document.querySelectorAll("[data-summary]");
    const more = form.querySelector(".oup-more");
    const count = document.querySelector("[data-oup-visible-count] strong");
    const list = document.querySelector(log ? "[data-log-results]" : ".oup-register-list");
    const normalize = value => value.toLocaleLowerCase("ru-RU").replace(/ё/g, "е").trim().replace(/\s+/g, " ");
    const digits = value => value.replace(/\D/g, "");
    let rows, summary = "", timer, request;
    form.querySelector("[data-oup-filter-submit]").hidden = true;

    function filterRows() {
        if (!rows) {
            rows = Array.from(list.querySelectorAll("[data-oup-employee-row]"), row => ({
                row, name: normalize(row.dataset.employeeName || ""),
                work: [row.dataset.employeeSearch, row.dataset.departmentLabel, row.dataset.scheduleLabel]
                    .map(value => normalize(value || "")),
                phone: digits(row.dataset.phone),
                number: normalize(row.dataset.number)
            }));
        }
        const query = normalize(search.value);
        const numeric = /^[\d\s()+-]+$/.test(query) && digits(query);
        const filters = selects.filter(select => select.value);
        let visible = 0;
        for (const {row, name, work, phone, number} of rows) {
            // Partial FIO starts at the surname. A separate name or patronymic must be complete.
            const match = !query || (numeric
                ? number.includes(numeric) || phone.includes(numeric)
                : name.startsWith(query) || (" " + name + " ").includes(" " + query + " ") ||
                  number.includes(query) || work.some(field => field.includes(query)));
            row.hidden = !match || (summary && !row.dataset[summary]) ||
                filters.some(select => row.dataset[select.name] !== select.value);
            if (!row.hidden) visible++;
        }
        count.textContent = visible;
        list.querySelector("[data-oup-live-empty]").hidden = visible !== 0;
        quick.forEach(button => button.setAttribute("aria-pressed", String(summary === button.dataset.summary)));
        if (more) more.textContent = filters.length ? "Фильтры · " + filters.length : "Фильтры";
    }

    // The journal is paginated. Always search it on the server, including older pages.
    // For a directory opened with GET filters, fetch the complete authorized scope once.
    async function refresh(page) {
        const current = new AbortController();
        request = current;
        const url = new URL(location.pathname, location.origin);
        const options = {signal: current.signal, cache: "no-store"};
        if (log) {
            options.method = "POST";
            options.body = new FormData(form);
            if (page) options.body.set("page", page);
        }
        try {
            const response = await fetch(url, options);
            if (!response.ok || response.redirected) throw new Error();
            const fragment = document.createElement("template");
            fragment.innerHTML = await response.text();
            if (request !== current) return;
            const source = fragment.content.querySelector(log ? "[data-log-results]" : ".oup-register-list");
            if (!source) throw new Error();
            list.replaceChildren(...source.childNodes);
            history.replaceState(history.state, "", location.pathname);
            if (page) form.scrollIntoView({block: "start"});
            if (!log) {
                form.dataset.serverFiltered = "";
                filterRows();
            }
        } catch (e) {
            if (current.signal.aborted) return;
            error.textContent = "Не удалось обновить список. Показаны прежние данные. Нажмите Enter для повтора.";
            error.hidden = false;
        } finally {
            if (current === request) list.removeAttribute("aria-busy");
        }
    }

    function update(immediate = false, page) {
        if (history.state?.oupList) {
            const state = {...history.state};
            delete state.oupList;
            history.replaceState(state, "");
        }
        clear.hidden = !search.value;
        error.hidden = true;
        if (!log && !form.dataset.serverFiltered) {
            filterRows();
            return;
        }
        clearTimeout(timer);
        if (request) request.abort();
        list.setAttribute("aria-busy", "true");
        timer = setTimeout(() => refresh(page), immediate ? 0 : 240);
    }

    function clearQuery() {
        search.value = "";
        search.focus({preventScroll: true});
        update(true);
    }

    if (more) {
        more.hidden = false;
        more.addEventListener("click", () => {
            more.setAttribute("aria-expanded", String(more.getAttribute("aria-expanded") !== "true"));
        });
    }
    quick.forEach(button => {
        button.disabled = false;
        button.addEventListener("click", () => {
            summary = summary === button.dataset.summary ? "" : button.dataset.summary;
            update(true);
        });
    });
    if (!log) {
        form.querySelector("[data-oup-reset]").addEventListener("click", event => {
            if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
            event.preventDefault();
            summary = "";
            selects.forEach(select => { select.value = ""; });
            clearQuery();
        });
        document.addEventListener("click", event => {
            const target = event.target.closest("[data-oup-employee-row]");
            if (!target || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
            history.replaceState({...history.state, oupList: {
                values: Object.fromEntries(new FormData(form)), summary, y: window.scrollY
            }}, "");
        });
        const saved = history.state?.oupList;
        if (saved && performance.getEntriesByType("navigation")[0]?.type === "back_forward") {
            for (const field of [search, ...selects]) field.value = saved.values[field.name] || "";
            summary = saved.summary;
            requestAnimationFrame(() => window.scrollTo(0, saved.y));
        }
        if (!form.dataset.serverFiltered) filterRows();
    }
    clear.hidden = !search.value;
    clear.addEventListener("click", clearQuery);
    form.addEventListener("submit", event => {
        event.preventDefault();
        update(true, event.submitter?.name === "page" ? event.submitter.value : null);
    });
    selects.forEach(select => select.addEventListener("change", () => update(true)));
    search.addEventListener("input", event => { if (!event.isComposing) update(); });
    search.addEventListener("compositionend", () => update());

    let escapeTime = null;
    window.addEventListener("blur", () => { escapeTime = null; });
    document.addEventListener("keydown", event => {
        const previous = escapeTime;
        escapeTime = null;
        const target = event.target;
        if (event.defaultPrevented || event.isComposing || event.keyCode === 229 ||
            event.ctrlKey || event.metaKey || event.altKey || target.isContentEditable ||
            (target !== search && target.closest("input,textarea,select,[role=textbox],[role=combobox]")) ||
            document.querySelector('dialog[open], [aria-modal=true]:not([hidden]), .app-confirm-modal:not([hidden])')) return;
        if (event.key === "Escape" && search.value) {
            if (event.repeat) return;
            if (previous !== null && event.timeStamp - previous <= 500) {
                event.preventDefault();
                clearQuery();
            } else escapeTime = event.timeStamp;
            return;
        }
        if (target === search || event.key.length !== 1 || !event.key.trim()) return;
        event.preventDefault();
        search.focus({preventScroll: true});
        search.scrollIntoView({block: "nearest"});
        search.value += event.key;
        search.setSelectionRange(search.value.length, search.value.length);
        update();
    });
})();
