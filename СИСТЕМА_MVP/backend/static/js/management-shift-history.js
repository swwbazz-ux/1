"use strict";

const overview = document.querySelector(".history-overview");
if (overview) prepareTimeline(overview);

function prepareTimeline(panel) {
    const journal = document.getElementById("history-journal");
    const events = [...journal.querySelectorAll("details")];
    const controls = document.querySelector(".history-controls");
    const filter = controls.querySelector("select");
    const reset = controls.querySelector("button");
    const heading = document.getElementById("history-journal-heading");
    const empty = document.querySelector("[data-period-empty]");
    const hours = [...panel.querySelectorAll(".history-hour")].map(button => ({
        button, start: Number(button.dataset.left), end: Number(button.dataset.right), events: []
    }));
    const table = panel.querySelector("table");
    const isTruck = panel.dataset.equipmentKind === "truck";
    const routeGroups = new Map();
    const unknown = [], outside = [];
    const intervals = panel.querySelector(".history-intervals");
    let scope = null;

    function render() {
        const visible = scope ? new Set(scope.events) : null;
        const group = routeGroups.get(filter.value);
        let count = 0;
        for (const row of events) {
            const match = group ? group.has(row) : filter.value === "all" || row.dataset.kind === filter.value;
            row.hidden = !match || (visible && !visible.has(row));
            if (row.hidden) row.open = false;
            else count++;
        }
        for (const hour of hours) {
            const active = scope === hour;
            hour.button.setAttribute("aria-pressed", String(active));
        }
        for (const cell of table.querySelectorAll("[data-column]")) {
            cell.classList.toggle("selected-hour", hours[cell.dataset.column] === scope);
        }
        for (const line of table.querySelectorAll("tr[data-route]")) {
            line.classList.toggle("selected-route", line.dataset.filter === filter.value);
        }
        for (const btn of panel.querySelectorAll(".history-other-times button")) btn.setAttribute("aria-pressed", String(scope?.button === btn));
        heading.textContent = scope ? "События · " + scope.button.dataset.period : "События всей смены";
        reset.disabled = !scope && filter.value === "all";
        empty.hidden = count > 0;
    }

    function select(period, value = filter.value) {
        scope = period;
        filter.value = value;
        render();
    }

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
        const line = body.insertRow();
        const group = routeGroups.get(filterValue);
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
            if (records.length || !group) {
                const future = !records.length && hour.start > Number(panel.dataset.asOf);
                const button = makeButton(future ? "—" : String(count), label + ", " + hour.button.dataset.period + (future ? ", период впереди" : ", " + count), () => select(hour, filterValue));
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

    for (const hour of hours) {
        hour.button.title = hour.button.dataset.period;
        hour.button.setAttribute("aria-label", "События за " + hour.button.dataset.period);
        hour.button.addEventListener("click", () => select(hour));
    }
    for (const [label, items] of [["Время не записано", unknown], ["За границами смены", outside]]) {
        if (!items.length) continue;
        const group = {events: items};
        group.button = makeButton(label + " · " + items.length, label, () => select(group, "all"));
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
    new ResizeObserver(fitCaptions).observe(intervals);
    document.fonts.ready.then(fitCaptions);
    followHash();
    window.addEventListener("hashchange", followHash);
}
