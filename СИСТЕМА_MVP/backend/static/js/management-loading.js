(function () {
    "use strict";

    const root = document.querySelector("[data-loads]");
    if (!root) return;
    const find = selector => root.querySelector(selector);
    const form = find("form");
    const {date_from: start, date_to: end, machine, rock} = form.elements;
    function notice(message) {
        const node = find("[data-notice]");
        node.textContent = message;
        node.hidden = !message;
    }

    function checkPeriod() {
        const reversed = start.value && end.value && start.value > end.value;
        end.setCustomValidity(reversed ? "Конец периода раньше начала. Проверьте даты." : "");
        for (const button of form.querySelectorAll("[data-start]")) {
            button.setAttribute("aria-pressed", start.value === button.dataset.start && end.value === button.dataset.end);
        }
        notice(reversed ? end.validationMessage : start.value !== start.defaultValue || end.value !== end.defaultValue
            ? "Даты изменены. Нажмите «Показать», чтобы пересчитать отчёт." : "");
    }
    form.addEventListener("input", checkPeriod);
    for (const button of form.querySelectorAll("[data-start]")) {
        button.addEventListener("click", () => {
            start.value = button.dataset.start;
            end.value = button.dataset.end;
            checkPeriod();
            form.requestSubmit();
        });
    }

    const source = find("#loads-data");
    if (!source) return;
    const {machines, rocks, rows, monthly, start: from, end: to} = JSON.parse(source.textContent);
    const format = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 2});
    const plural = new Intl.PluralRules("ru");
    const number = value => format.format(value);
    const volume = stat => !stat.count ? "—" : stat.count === stat.missing ? "Нет объёма" : number(stat.amount / 100);
    const measure = stat => volume(stat) + (stat.count > stat.missing ? " м³" : "");
    const count = total => "Погрузок · " + number(total);
    const percentage = (stat, total) => {
        if (!total || stat.count === stat.missing) return "—";
        const ratio = stat.amount * 100 / total;
        return ratio > 0 && ratio < 0.1 ? "<0,1%" : number(Math.round(ratio * 10) / 10) + "%";
    };
    const byNumber = new Intl.Collator("ru", {numeric: true});
    const fleet = find("[data-fleet]");
    const picker = find("[data-machine-select]");
    const search = find("[data-search]");
    const allRocks = find("[data-all-rocks]");
    const excel = document.querySelector("a[data-management-tab-export]");
    const clone = id => find(id).content.firstElementChild.cloneNode(true);
    function pressed(button, selected) {
        button.setAttribute("aria-pressed", String(selected));
    }

    // Only totals leave the server. Keep hundredths as integers across all selections.
    function sum(items) {
        const result = {amount: 0, count: 0, missing: 0};
        for (const row of items) {
            result.amount += row.volume_hundredths;
            result.count += row.count;
            result.missing += row.missing;
        }
        return result;
    }
    function group(items, key) {
        const groups = new Map();
        for (const row of items) {
            const id = String(row[key]);
            if (!groups.has(id)) groups.set(id, []);
            groups.get(id).push(row);
        }
        return groups;
    }

    const byMachine = group(rows, "machine_id");
    const totals = Object.keys(machines).map(id => ({id, ...sum(byMachine.get(id) || [])}));
    totals.sort((a, b) => b.amount - a.amount || b.count - a.count || byNumber.compare(machines[a.id], machines[b.id]));
    const all = sum(rows);
    function label(id) {
        return id ? machines[id] || "№" + id : "Все экскаваторы";
    }
    for (const entry of [{id: "", ...all}, ...totals]) {
        const button = clone("#loads-machine");
        button.dataset.machine = entry.id;
        const caption = label(entry.id);
        const text = entry.count ? measure(entry) : "Нет погрузок";
        button.querySelector("strong").textContent = caption;
        button.querySelector("span").textContent = text;
        button.querySelector("i").style.width = (totals[0]?.amount ? entry.amount * 100 / totals[0].amount : 0) + "%";
        fleet.append(button);
        picker.add(new Option(caption + " · " + (entry.count ? "всего " : "") + text, entry.id));
    }
    const normalize = text => text.toLowerCase().replace(/ё/g, "е").replace(/[\s\-‐‑–—№]/g, "").replace(/^сат/, "cat");
    function filterFleet() {
        const term = normalize(search.value);
        let matches = 0;
        for (const button of fleet.children) {
            if (!button.dataset.machine) continue;
            button.hidden = !normalize(label(button.dataset.machine)).includes(term);
            if (!button.hidden) matches++;
        }
        find("[data-found]").textContent = term ? "Найдено · " + matches : "С погрузкой · " + byMachine.size;
        find("[data-no-match]").hidden = Boolean(matches) || !term;
        find("[data-management-search-clear]").hidden = !search.value;
        fleet.scrollTop = 0;
    }
    search.addEventListener("input", filterFleet);
    window.bindManagementSearch?.(() => search.getClientRects().length ? search : null, window.ManagementTabs?.signal);
    filterFleet();

    function updateLinks(hasLoads) {
        const url = new URL(location.href);
        url.searchParams.set("date_from", from);
        url.searchParams.set("date_to", to);
        for (const field of [machine, rock]) {
            if (field.value) url.searchParams.set(field.name, field.value);
            else url.searchParams.delete(field.name);
        }
        if (location.href !== url.href) history.replaceState(history.state, "", url);
        if (excel) {
            url.searchParams.set("export", "xlsx");
            if (hasLoads) excel.href = url.href;
            else excel.removeAttribute("href");
            excel.setAttribute("aria-disabled", String(!hasLoads));
            excel.title = hasLoads ? "Скачать выбранные объёмы" : "Нет погрузок для выгрузки";
        }
    }

    const chart = find("[data-chart]");
    const detail = find("[data-chart-detail]");
    const report = find(".loads-report");
    const views = find(".loads-views");
    function showView(name) {
        for (const button of views.children) pressed(button, button.dataset.view === name);
        if (name === "composition") fitRocks(false);
        if (name === "timeline") fitChart(false);
    }
    views.addEventListener("click", event => {
        if (event.target.dataset.view) showView(event.target.dataset.view);
    });

    // Measure real labels, including wrapped rock names. Page only the part that
    // doesn't fit, keeping every period and rock in the document for printing.
    function pager(group, label, horizontal) {
        const nav = clone("#loads-pages");
        const steps = nav.querySelectorAll("button");
        steps[0].setAttribute("aria-label", "Предыдущие " + label);
        steps[1].setAttribute("aria-label", "Следующие " + label);
        group.closest("section").querySelector("h3").after(nav);
        let pages = [];
        let index = 0;
        function showPage(page) {
            index = page;
            pages.forEach((items, i) => {
                for (const item of items) item.classList.toggle("loads-off-page", i !== page);
            });
            nav.hidden = pages.length < 2;
            nav.querySelector("span").textContent = (page + 1) + " / " + pages.length;
            steps[0].disabled = !page;
            steps[1].disabled = page + 1 === pages.length;
        }
        for (const step of steps) step.addEventListener("click", () => {
            showPage(index + Number(step.dataset.step));
            if (horizontal) inspectBar(pages[index][0]);
        });
        return function fit(reset) {
            if (reset) index = 0;
            if (!group.getClientRects().length) return;
            const buttons = Array.from(group.querySelectorAll("button"));
            if (!buttons.length) return;
            for (const button of buttons) button.classList.remove("loads-off-page");
            const limit = horizontal ? group.clientWidth :
                group.parentElement.getBoundingClientRect().bottom - buttons[0].getBoundingClientRect().top;
            let used = 0;
            let fits = true;
            pages = [[]];
            const column = horizontal && Math.max(43, ...buttons.map(b => b.firstElementChild.offsetWidth + 8));
            for (const button of buttons) {
                const size = column || button.getBoundingClientRect().height;
                if (size > limit + 0.1) fits = false;
                if (used && used + size > limit + 0.1) {
                    used = 0;
                    pages.push([]);
                }
                pages.at(-1).push(button);
                used += size;
            }
            const selected = pages.findIndex(items => items.some(item => item.matches("[aria-current], [aria-pressed=true]")));
            showPage(selected >= 0 ? selected : Math.min(index, pages.length - 1));
            return fits;
        };
    }
    const fitChart = pager(chart, "столбцы графика", true);
    const fitRocks = pager(find("[data-rocks]"), "породы", false);
    function fitReport(reset = false) {
        if (!report.clientHeight || views.hidden) return;
        // Keep all panels together unless even one row or the chart would be cut off.
        const short = report.clientHeight < (report.clientWidth < 550 ? 445 : 395);
        report.classList.toggle("loads-compact", short);
        if (!fitRocks(reset) && !short) {
            report.classList.add("loads-compact");
            fitRocks(reset);
        }
        fitChart(reset);
    }
    const dates = [];
    // Keep gaps on the timeline, but don't build thousands of empty columns for an extreme date range.
    const sparse = monthly && Number(to.slice(0, 4)) - Number(from.slice(0, 4)) > 10;
    if (sparse) find("[data-chart-title]").textContent = "Месяцы с погрузкой, м³";
    const cursor = new Date(from);
    if (monthly) cursor.setUTCDate(1);
    while (!sparse && cursor.toISOString().slice(0, 10) <= to) {
        dates.push(cursor.toISOString().slice(0, monthly ? 7 : 10));
        if (monthly) cursor.setUTCMonth(cursor.getUTCMonth() + 1);
        else cursor.setUTCDate(cursor.getUTCDate() + 1);
    }
    const dayLabel = period => period.split("-").reverse().join(".");
    function drawChart(items) {
        const buckets = group(items, "period");
        const bars = (sparse ? [...buckets.keys()].sort() : dates).map(period => {
            const records = buckets.get(period) || [];
            return {period, total: sum(records), day: sum(records.filter(r => r.shift_type === "day")),
                night: sum(records.filter(r => r.shift_type === "night"))};
        });
        const peak = bars.reduce((max, bar) => Math.max(max, bar.total.amount), 0);
        const fragment = document.createDocumentFragment();
        for (const {period, total, day, night} of bars) {
            const button = document.createElement("button");
            button.type = "button";
            const date = dayLabel(period);
            const summary = !total.count ? "Нет погрузок" :
                "День " + measure(day) + " · Ночь " + measure(night) + " · " + count(total.count);
            button.setAttribute("aria-label", date + " · " + measure(total) + " · " + summary);
            const value = document.createElement("b");
            value.textContent = volume(total);
            const column = document.createElement("span");
            for (const [name, shift] of [["night", night], ["day", day]]) {
                const part = document.createElement("i");
                part.className = "loads-" + name;
                part.style.height = (peak ? shift.amount / peak * 100 : 0) + "%";
                column.append(part);
            }
            const tick = document.createElement("small");
            tick.textContent = monthly ? date : date.slice(0, 5);
            button.append(value, column, tick);
            button.dataset.summary = date + " · " + summary;
            fragment.append(button);
        }
        chart.replaceChildren(fragment);
        detail.textContent = "Выберите " + (monthly ? "месяц" : "день") + " для разбивки по сменам";
    }
    function inspectBar(bar) {
        if (!bar || bar.hasAttribute("aria-current")) return;
        chart.querySelector("[aria-current]")?.removeAttribute("aria-current");
        bar.setAttribute("aria-current", "true");
        detail.textContent = bar.dataset.summary;
    }
    // Resizing can move a different bar under a stationary pointer.
    for (const type of ["focusin", "pointermove", "click"]) {
        chart.addEventListener(type, event => inspectBar(event.target.closest("button")));
    }

    const list = find("[data-rocks]");
    const ring = find(".loads-ring svg");
    let available;
    let machineRows;
    let machineTotal;
    function selectRock(id) {
        rock.value = id;
        pressed(allRocks, !id);
        for (const button of list.querySelectorAll("button")) pressed(button, button.dataset.rock === id);
        for (const segment of ring.children) segment.classList.toggle("is-dim", !!id && segment.dataset.rock !== id);
        const items = id ? available.get(id) : machineRows;
        const total = sum(items);
        find("[data-share]").textContent = id ? percentage(total, machineTotal.amount) : available.size;
        const suffix = {one: "порода", few: "породы", many: "пород"};
        find("[data-share-label]").textContent = id ? "от объёма" : suffix[plural.select(available.size)];
        const caption = id ? rocks[id] : "Все породы";
        find("[data-caption]").textContent = caption;
        const filter = find("[data-chart-filter]");
        filter.textContent = filter.title = caption;
        find("[data-chart-missing]").textContent = total.missing ? "Без объёма · " + number(total.missing) : "";
        find("[data-total]").textContent = measure(total);
        find("[data-count]").textContent = count(total.count);
        for (const name of ["day", "night"]) {
            const shift = sum(items.filter(item => item.shift_type === name));
            find("[data-" + name + "]").textContent = measure(shift);
            find("[data-" + name + "-count]").textContent = count(shift.count);
        }
        const warning = find("[data-warning]");
        warning.hidden = !machineTotal.missing;
        warning.textContent = "Погрузок без объёма — " + machineTotal.missing +
            (id ? ", из них по породе — " + total.missing : "") + ". Доли по известному объёму.";
        for (const node of root.querySelectorAll(".loads-composition, .loads-timeline, .loads-figures")) node.hidden = !items.length;
        find("[data-empty]").hidden = !!items.length;
        views.hidden = !items.length;
        if (items.length) drawChart(items);
        fitReport(true);
        updateLinks(!!items.length);
    }
    function selectMachine(id, selectedRock = rock.value) {
        machine.value = id;
        for (const button of views.children) pressed(button, button.dataset.view === "totals");
        picker.value = id;
        for (const button of fleet.children) pressed(button, button.dataset.machine === id);
        find("#loads-object").textContent = id ? "Экскаватор " + label(id) : label(id);
        machineRows = id ? byMachine.get(id) || [] : rows;
        available = group(machineRows, "rock_id");
        machineTotal = sum(machineRows);
        const shares = Array.from(available, ([key, items]) => ({key, ...sum(items)}))
            .sort((a, b) => b.amount - a.amount || byNumber.compare(rocks[a.key], rocks[b.key]));
        list.querySelectorAll("button").forEach(button => button.remove());
        ring.replaceChildren();
        let offset = 0;
        shares.forEach((entry, index) => {
            const button = clone("#loads-rock");
            const key = entry.key;
            button.dataset.rock = key;
            const color = "var(--rock-" + (index % 6) + ")";
            button.style.setProperty("--swatch", color);
            button.children[0].textContent = rocks[key] || "Без названия";
            button.children[1].textContent = number(entry.count);
            button.children[2].textContent = volume(entry);
            button.children[3].textContent = percentage(entry, machineTotal.amount);
            button.setAttribute("aria-label", [button.children[0].textContent, measure(entry), count(entry.count),
                "доля " + button.children[3].textContent].join(", "));
            list.append(button);
            if (!entry.amount || !machineTotal.amount) return;
            const piece = document.createElementNS("http://www.w3.org/2000/svg", "circle");
            const size = entry.amount / machineTotal.amount * 100;
            piece.setAttribute("cx", "60");
            piece.setAttribute("cy", "60");
            piece.setAttribute("r", "51");
            piece.setAttribute("pathLength", "100");
            piece.setAttribute("stroke", color);
            piece.setAttribute("stroke-dasharray", (shares.length > 1 ? Math.max(size * .9, size - .65) : size) + " 100");
            piece.setAttribute("stroke-dashoffset", -offset);
            piece.dataset.rock = key;
            ring.append(piece);
            offset += size;
        });
        if (selectedRock && !available.has(selectedRock)) {
            selectedRock = "";
            if (available.size) notice("Для выбранной техники за этот период такой породы нет. Показаны все породы.");
        }
        selectRock(selectedRock);
    }
    picker.addEventListener("change", () => {
        checkPeriod();
        selectMachine(picker.value);
    });
    fleet.addEventListener("click", event => {
        const button = event.target.closest("button");
        if (button) {
            checkPeriod();
            selectMachine(button.dataset.machine);
        }
    });
    function toggleRock(event) {
        const choice = event.target.closest("[data-rock]");
        if (choice) {
            checkPeriod();
            selectRock(rock.value === choice.dataset.rock ? "" : choice.dataset.rock);
        }
    }
    list.addEventListener("click", toggleRock);
    ring.addEventListener("click", toggleRock);
    allRocks.addEventListener("click", () => {
        checkPeriod();
        selectRock("");
    });
    const initial = machine.value;
    if (initial && !Object.hasOwn(machines, initial)) {
        notice("Экскаватор недоступен за этот период. Показаны все доступные экскаваторы.");
        selectMachine("", "");
    } else {
        selectMachine(initial, rock.value);
    }
    find("[data-starting]").remove();
    find(".loads-workspace").hidden = false;
    const resize = new ResizeObserver(() => fitReport());
    resize.observe(report);
    window.ManagementTabs?.signal.addEventListener("abort", () => resize.disconnect(), {once: true});
    const active = fleet.querySelector('[aria-pressed="true"]');
    if (active && active.getBoundingClientRect().bottom > fleet.getBoundingClientRect().bottom) {
        fleet.scrollTop += active.getBoundingClientRect().top - fleet.getBoundingClientRect().top;
    }
})();
