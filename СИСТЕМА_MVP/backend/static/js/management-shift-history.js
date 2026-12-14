(function () {
"use strict";

const lifetime = window.ManagementTabs?.signal;
const selection = document.getElementById("history-selection");
if (selection) enableMachineSelection(selection);

function enableMachineSelection(slot) {
    const embedded = slot.hasAttribute("data-overview-history");
    const machineSelector = embedded ? "a[data-overview-machine]" : "a.shift-history-machine";
    const machines = [...document.querySelectorAll("a.shift-history-machine")];
    const filters = document.querySelector(".shift-history-filters");
    const listUrl = new URL(filters.dataset.listUrl, location.origin);
    const listPath = listUrl.pathname;
    let current = machines.find(link => link.hasAttribute("aria-current"));
    let controller;
    let disconnect;
    let opener = current;
    const dialog = document.createElement("dialog");
    dialog.className = "shift-history-dialog";
    dialog.setAttribute("aria-label", "Отчёт по выбранной технике");
    const toolbar = document.createElement("div");
    toolbar.className = "shift-history-dialog-toolbar";
    const close = document.createElement("button");
    close.type = "button";
    close.className = "shift-history-dialog-close";
    close.textContent = "Закрыть отчёт";
    const filterHome = document.createComment("Форма периода");
    filters.before(filterHome);
    toolbar.append(close);
    slot.before(dialog);
    dialog.append(toolbar, slot);

    function openReport(link) {
        opener = link || opener;
        if (!dialog.open) {
            toolbar.prepend(filters);
            dialog.showModal();
        }
        dialog.scrollTop = 0;
    }

    function closeReport() {
        if (embedded) {
            showMachine(null, location.href);
            return;
        }
        const url = new URL(location.href);
        url.pathname = listPath;
        url.hash = "";
        url.searchParams.delete("event");
        showMachine(null, url.href, true);
    }
    close.addEventListener("click", closeReport);
    dialog.addEventListener("cancel", event => {
        event.preventDefault();
        closeReport();
    });

    function activateCard() {
        const panel = slot.querySelector(".history-overview");
        if (!panel) return;
        try {
            disconnect = prepareTimeline(panel);
        } catch (error) {
            panel.hidden = true;
            slot.querySelector(".history-controls").hidden = true;
            const journal = slot.querySelector("#history-journal");
            for (const row of journal.querySelectorAll("details")) row.hidden = false;
            slot.querySelector("[data-period-empty]").hidden = journal.querySelector("details") !== null;
            const message = document.createElement("p");
            message.setAttribute("role", "status");
            message.textContent = "Шкала недоступна. События смены можно посмотреть в журнале ниже.";
            panel.before(message);
        }
    }

    function selectUrl(url, push) {
        if (!embedded && push && url !== location.href) history.pushState(null, "", url);
    }

    function showStatus(message) {
        const status = document.createElement("p");
        status.className = "shift-history-panel history-selection-status";
        status.setAttribute("role", "status");
        status.tabIndex = -1;
        status.textContent = message;
        slot.replaceChildren(status);
        status.focus({preventScroll: true});
        dialog.scrollTop = 0;
        return status;
    }

    async function showMachine(link, url, push = false) {
        controller?.abort();
        controller = null;
        disconnect?.();
        disconnect = null;
        current?.removeAttribute("aria-current");
        current = null;
        if (!link) {
            slot.replaceChildren();
            filters.action = listUrl.href;
            selectUrl(url, push);
            if (!embedded) document.title = "История смен";
            if (dialog.open) dialog.close();
            filterHome.after(filters);
            opener?.focus({preventScroll: true});
            return;
        }
        const request = new AbortController();
        controller = request;
        const name = link.getAttribute("aria-label");
        if (embedded) {
            current = link;
            const period = new URL(url);
            filters.elements.date.value = period.searchParams.get("date");
            filters.elements.shift_type.value = period.searchParams.get("shift_type");
        }
        openReport(link);
        const loading = showStatus("Загружаем историю смены · " + name);
        loading.classList.add("is-loading");
        const timeout = window.setTimeout(() => request.abort(), 15000);
        let card, heading;
        try {
            const fragmentUrl = new URL(url);
            fragmentUrl.hash = "";
            fragmentUrl.searchParams.set("_fragment", "card");
            const response = await fetch(fragmentUrl, {
                signal: request.signal,
                credentials: "same-origin",
                cache: "no-store",
                redirect: "manual"
            });
            if (controller !== request) return;
            if (response.type === "opaqueredirect" || response.redirected) {
                showStatus("Карточка недоступна. Откройте раздел заново и проверьте вход.");
                return;
            }
            if ([401, 403].includes(response.status)) {
                showStatus("Нет доступа к истории этой машины.");
                return;
            }
            if (!response.ok) throw new Error("Card unavailable");
            const template = document.createElement("template");
            template.innerHTML = await response.text();
            if (controller !== request) return;
            card = template.content.firstElementChild;
            const id = link.pathname.split("/").filter(Boolean).pop();
            heading = card?.querySelector("#history-card-heading");
            if (!heading || card.id !== "history-card" || card.nextElementSibling || card.dataset.equipmentId !== id) {
                throw new Error("Unexpected card");
            }
        } catch (error) {
            if (controller !== request) return;
            const status = showStatus(request.signal.aborted
                ? "Сервер долго отвечает. "
                : "Не удалось открыть карточку «" + name + "». ");
            const retry = document.createElement("a");
            retry.href = url;
            retry.textContent = "Открыть отдельной страницей";
            retry.addEventListener("click", event => {
                if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
                if (retry.pathname !== location.pathname || retry.search !== location.search) return;
                event.preventDefault();
                location.reload();
            });
            status.append(retry);
            return;
        } finally {
            window.clearTimeout(timeout);
            if (controller === request) controller = null;
        }
        slot.replaceChildren(card);
        current = link;
        const filterUrl = new URL(link.href);
        filterUrl.search = "";
        filters.action = filterUrl.href;
        link.setAttribute("aria-current", "true");
        selectUrl(url, push);
        if (!embedded) document.title = heading.textContent + " · История смен";
        activateCard();
        if (embedded) {
            slot.dispatchEvent(new CustomEvent("management:shift-history-opened", {bubbles: true, detail: {link, url}}));
        }
        heading.focus({preventScroll: true});
        dialog.scrollTop = 0;
    }

    lifetime?.addEventListener("abort", () => {
        controller?.abort();
        disconnect?.();
    }, {once: true});

    document.addEventListener("click", event => {
        if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        const link = event.target.closest(machineSelector + ", .history-machine-header a");
        if (!link || link.origin !== location.origin) return;
        event.preventDefault();
        showMachine(link.matches(machineSelector) ? link : null, link.href, true);
    }, {signal: lifetime});
    if (embedded) {
        filters.addEventListener("submit", event => {
            event.preventDefault();
            if (!current) return;
            const url = new URL(current.href);
            url.searchParams.set("date", filters.elements.date.value);
            url.searchParams.set("shift_type", filters.elements.shift_type.value);
            showMachine(current, url.href);
        });
        return;
    }
    window.addEventListener("popstate", () => {
        const machine = machines.find(link => link.pathname === location.pathname);
        if (!machine && location.pathname !== listPath) return;
        if (controller || machine !== current || (!machine && dialog.open)) showMachine(machine, location.href);
    }, {signal: lifetime});
    if (slot.querySelector("#history-card")) {
        openReport(current);
        slot.querySelector("#history-card-heading")?.focus({preventScroll: true});
    }
    activateCard();
}

function prepareTimeline(panel) {
    const journal = document.getElementById("history-journal");
    const events = [...journal.querySelectorAll("details")];
    const controls = document.querySelector(".history-controls");
    const filter = controls.querySelector("select");
    const reset = controls.querySelector("button");
    const heading = document.getElementById("history-journal-heading");
    const empty = document.querySelector("[data-period-empty]");
    const hours = [...panel.querySelectorAll(".history-hour")].map(button => ({
        button, start: Number(button.dataset.left), end: Number(button.dataset.right), events: [], receipts: []
    }));
    const table = panel.querySelector("table");
    const isTruck = panel.dataset.equipmentKind === "truck";
    const routeGroups = new Map();
    const unknown = [], outside = [], outsideReceipts = [];
    const unknownScope = {events: unknown, button: panel.querySelector("[data-unknown-events]")};
    const note = panel.querySelector("[data-unknown-note]");
    const routeSummary = panel.querySelector("[data-route-summary]");
    const intervals = panel.querySelector(".history-intervals");
    let scope = null;

    function render() {
        const visible = scope ? new Set(scope.events) : null;
        const group = routeGroups.get(filter.value);
        const matchesFilter = row => group ? group.has(row) : filter.value === "all" || row.dataset.kind === filter.value;
        const missing = unknown.filter(matchesFilter).length;
        let count = 0;
        for (const row of events) {
            row.hidden = !matchesFilter(row) || (visible && !visible.has(row));
            if (row.hidden) row.open = false;
            else count++;
        }
        const selectedHour = scope?.receiptHour || scope;
        for (const hour of hours) {
            const active = selectedHour === hour;
            hour.button.setAttribute("aria-pressed", String(active));
        }
        for (const cell of table.querySelectorAll("[data-column]")) {
            cell.classList.toggle("selected-hour", hours[cell.dataset.column] === selectedHour);
        }
        for (const line of table.querySelectorAll("tr[data-route]")) {
            line.classList.toggle("selected-route", line.dataset.filter === filter.value);
        }
        for (const btn of panel.querySelectorAll(".history-other-times button")) btn.setAttribute("aria-pressed", String(scope?.button === btn));
        unknownScope.button.hidden = missing === 0;
        unknownScope.button.textContent = "Записи без подтверждённого времени · " + missing;
        const prefix = scope?.registration ? "Регистрация сервером · " : "События · ";
        heading.textContent = scope ? prefix + scope.button.dataset.period : "События всей смены";
        reset.disabled = !scope && filter.value === "all";
        const isHour = hours.includes(scope);
        if (scope?.registration) {
            empty.textContent = "Для этой выборки получение сервером не зарегистрировано.";
        } else if (isHour && scope.start > Number(panel.dataset.asOf)) {
            empty.textContent = "Этот час ещё не наступил.";
        } else if (isHour && missing) {
            empty.textContent = "За этот час нет записей с подтверждённым временем. Остальные записи доступны за всю смену.";
        } else {
            empty.textContent = "Таких событий за выбранный период нет.";
        }
        empty.hidden = count > 0;
    }

    function select(period, value = filter.value) {
        scope = period;
        filter.value = value;
        render();
    }

    function showUnknown(value = filter.value) {
        select(unknownScope, value);
        heading.focus({preventScroll: true});
        heading.scrollIntoView({block: "start"});
    }

    unknownScope.button.addEventListener("click", () => showUnknown());

    function makeButton(text, label, action) {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = text;
        button.setAttribute("aria-label", label);
        button.setAttribute("aria-controls", journal.id);
        button.addEventListener("click", action);
        return button;
    }

    // A bucket is half-open. A closure at the exact end belongs to the last hour.
    const last = hours[hours.length - 1];
    for (const row of events) {
        const {kind} = row.dataset;
        if (!row.dataset.start) {
            unknown.push(row);
            if (row.dataset.receivedAt) {
                const received = Number(row.dataset.receivedAt);
                const hour = hours.find(item => item.start <= received && received < item.end);
                if (hour) hour.receipts.push(row);
                else outsideReceipts.push(row);
            }
            continue;
        }
        const start = Number(row.dataset.start), end = Number(row.dataset.end);
        const overlapping = hours.filter(hour => end > start
            ? start < hour.end && end > hour.start
            : start >= hour.start && (start < hour.end || (hour === last && kind === "shift" && start === hour.end)));
        if (!overlapping.length) outside.push(row);
        for (const hour of overlapping) hour.events.push(row);
        if (kind === "shift" && overlapping.length) {
            const hour = overlapping[0];
            const mark = document.createElement("i");
            mark.className = "history-phase";
            mark.style.setProperty("--phase-at", (start - hour.start) / (hour.end - hour.start) * 100 + "%");
            mark.title = row.textContent.trim().replace(/\s+/g, " ");
            hour.button.append(mark);
        }
        if (kind === "downtime" && overlapping.length) {
            const label = row.dataset.clock + " · " + row.dataset.duration + " · " + row.dataset.reason;
            const mark = makeButton(row.dataset.duration, label, () => {
                select(overlapping.includes(scope) ? scope : overlapping[0], "all");
                row.open = true;
                row.scrollIntoView({block: "nearest"});
            });
            mark.title = label;
            const position = (hour, time) => (hours.indexOf(hour) + Math.max(0, Math.min(1, (time - hour.start) / (hour.end - hour.start)))) / hours.length * 100;
            const left = position(overlapping[0], start);
            mark.style.left = left + "%";
            mark.style.setProperty("--length", (position(overlapping.at(-1), end) - left) + "%");
            const caption = document.createElement("span");
            caption.textContent = row.dataset.duration;
            mark.replaceChildren(caption);
            intervals.append(mark);
        }
    }

    function countActions(items) {
        return items.filter(row => row.dataset.cancelled !== "1").length;
    }
    const body = table.tBodies[0];
    const kinds = isTruck ? ["trip", "unload"] : ["trip"];
    // Use one scale for both truck rows, even when loading and unloading fall in different hours.
    const peak = Math.max(1, ...hours.flatMap(hour => kinds.map(kind =>
        countActions(hour.events.filter(row => row.dataset.kind === kind))
    )));
    function addLine(label, items, kind, filterValue = kind) {
        const group = routeGroups.get(filterValue);
        const missing = items.some(row => !row.dataset.start);
        if (items.length && items.every(row => !row.dataset.start)) {
            if (group) {
                const caption = (kind === "unload" ? "Разгрузка по записи: " : "Назначено: ") + label;
                const button = makeButton(caption + " · " + countActions(items), caption + ", за смену: " + countActions(items),
                    () => select(null, filterValue));
                routeSummary.append(button);
                routeSummary.hidden = false;
            }
            return;
        }
        const line = body.insertRow();
        line.dataset.kind = kind;
        line.dataset.filter = filterValue;
        const name = document.createElement("th");
        name.scope = "row";
        const caption = document.createElement("span");
        caption.textContent = label;
        const number = document.createElement("strong");
        number.textContent = countActions(items);
        if (group) {
            line.dataset.route = label;
        } else {
            line.className = "history-trip-total";
        }
        if (group || isTruck) {
            const groupTitle = group ? (kind === "unload" ? "Разгрузка по записи" : "Назначенная разгрузка") : "Показать";
            const button = makeButton("", groupTitle + ": " + label, () => select(scope, filterValue));
            button.append(caption, number);
            name.append(button);
        } else {
            name.append(caption, number);
        }
        line.append(name);
        for (const [index, hour] of hours.entries()) {
            const cell = line.insertCell();
            cell.dataset.column = index;
            const records = hour.events.filter(row => group ? group.has(row) : row.dataset.kind === kind);
            const count = countActions(records);
            const future = !records.length && hour.start > Number(panel.dataset.asOf);
            if (records.length || (!group && !missing)) {
                let value = String(count);
                let description = value;
                const action = () => select(hour, filterValue);
                if (future) {
                    value = "—";
                    description = "час ещё не наступил";
                }
                const button = makeButton(value, label + ", " + hour.button.dataset.period + ", " + description, action);
                button.title = button.getAttribute("aria-label");
                if (!group) button.style.setProperty("--bar-height", (count / peak * 22) + "px");
                cell.append(button);
            }
        }
    }
    const loads = events.filter(row => row.dataset.kind === "trip");
    const unloads = events.filter(row => row.dataset.kind === "unload");
    addLine(isTruck ? "Погрузки" : "Отправлено рейсов", loads, "trip");
    if (isTruck) addLine("Разгрузки", unloads, "unload");

    function addRouteGroups(items, kind, title) {
        if (!items.length) return;
        const routes = new Map();
        for (const row of items) {
            const route = kind === "unload"
                ? row.dataset.actualRoute || "Место разгрузки не записано"
                : row.dataset.route || "Назначение не записано";
            if (!routes.has(route)) routes.set(route, []);
            routes.get(route).push(row);
        }
        const sorted = [...routes].sort((a, b) => countActions(b[1]) - countActions(a[1]) || a[0].localeCompare(b[0], "ru"));
        const routeOptions = document.createElement("optgroup");
        routeOptions.label = title;
        filter.append(routeOptions);
        if (items.some(row => row.dataset.start)) {
            const group = body.insertRow();
            group.className = "route-heading";
            const label = document.createElement("th");
            label.colSpan = hours.length + 1;
            const captions = document.createElement("div");
            captions.append(title);
            const totalCaption = document.createElement("span");
            totalCaption.textContent = "За смену";
            captions.append(totalCaption);
            label.append(captions);
            group.append(label);
        }
        sorted.forEach(([route, members], index) => {
            const prefix = kind === "trip" ? "route-" : "unload-route-";
            const option = new Option(route, prefix + index);
            routeOptions.append(option);
            routeGroups.set(option.value, new Set(members));
            addLine(route, members, kind, option.value);
        });
    }
    addRouteGroups(loads, "trip", "Назначенная разгрузка");
    if (isTruck) addRouteGroups(unloads, "unload", "Разгрузка по записи");

    const receipts = hours.flatMap(hour => hour.receipts);
    if (receipts.length) {
        const line = body.insertRow();
        line.className = "history-registration-line";
        const name = document.createElement("th");
        name.scope = "row";
        const group = {events: receipts, registration: true};
        group.button = makeButton("Получено сервером · " + receipts.length, "Показать записи по времени получения сервером за смену", () => select(group, "all"));
        group.button.dataset.period = "Вся смена";
        const subtitle = document.createElement("small");
        subtitle.textContent = "В пределах часов смены";
        name.append(group.button, subtitle);
        line.append(name);
        for (const [index, hour] of hours.entries()) {
            const cell = line.insertCell();
            cell.dataset.column = index;
            if (!hour.receipts.length) continue;
            const period = {events: hour.receipts, registration: true, receiptHour: hour, button: hour.button};
            const label = "Получено сервером: " + hour.receipts.length + ", " + hour.button.dataset.period;
            cell.append(makeButton(String(hour.receipts.length), label, () => select(period, "all")));
        }
    }

    for (const hour of hours) {
        hour.button.title = hour.button.dataset.period;
        hour.button.setAttribute("aria-label", "События за " + hour.button.dataset.period);
        hour.button.addEventListener("click", () => select(hour));
    }
    note.hidden = !unknown.some(row => kinds.includes(row.dataset.kind) && row.dataset.cancelled !== "1");
    for (const [label, items] of [["За границами смены", outside], ["Получено за границами часов смены", outsideReceipts]]) {
        if (!items.length) continue;
        const group = {events: items};
        group.button = makeButton(label + " · " + items.length, label + ": " + items.length, () => select(group, "all"));
        group.button.dataset.period = label;
        panel.querySelector(".history-other-times").append(group.button);
    }

    // Short or overlapping intervals can share pixels. Keep their details accessible in the journal.
    function fitCaptions() {
        let previousRight = -Infinity;
        for (const mark of intervals.children) {
            const caption = mark.firstElementChild;
            const x = mark.offsetLeft + mark.offsetWidth / 2;
            const left = Math.max(0, Math.min(x - caption.offsetWidth / 2, intervals.clientWidth - caption.offsetWidth));
            caption.style.left = left - mark.offsetLeft + "px";
            caption.style.visibility = left >= previousRight + 4 ? "visible" : "hidden";
            if (caption.style.visibility === "visible") previousRight = left + caption.offsetWidth;
        }
    }

    function followHash() {
        const row = document.getElementById(location.hash.slice(1));
        if (row?.parentElement === journal) {
            select(null, "all");
            row.open = true;
            row.scrollIntoView({block: "nearest"});
        }
    }
    filter.addEventListener("change", render);
    reset.addEventListener("click", () => select(null, "all"));
    panel.hidden = controls.hidden = false;
    select(null, panel.dataset.filter);
    fitCaptions();
    const observer = new ResizeObserver(fitCaptions);
    observer.observe(intervals);
    document.fonts.ready.then(fitCaptions);
    followHash();
    window.addEventListener("hashchange", followHash);
    return () => {
        observer.disconnect();
        window.removeEventListener("hashchange", followHash);
    };
}
})();
