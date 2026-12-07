(function (document) {
    "use strict";

    const format = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 2});

    function element(tag, text, className) {
        const node = document.createElement(tag);
        if (text !== undefined) node.textContent = text;
        if (className) node.className = className;
        return node;
    }

    function amount(bucket) {
        return bucket.missing === bucket.count ? "Нет данных" : format.format(bucket.volume);
    }

    function shiftTable(shift, buckets, peak, incomplete) {
        const section = element("section", undefined, "overview-hour-shift");
        section.append(element("h4", shift.label), element("p", shift.range));
        if (!shift.hours.length) {
            section.append(element("p", "Смена ещё не началась.", "overview-hour-pending"));
            return section;
        }
        const table = element("table", undefined, "overview-hour-table");
        const header = table.createTHead().insertRow();
        for (const title of ["Начало часа", "Объём, м³", "Рейсы"]) {
            const cell = element("th", title);
            cell.scope = "col";
            header.append(cell);
        }
        const body = table.createTBody();
        for (const hour of shift.hours) {
            const bucket = buckets[hour.index];
            const row = body.insertRow();
            const label = element("th", hour.label);
            label.scope = "row";
            if (hour.rollover) label.append(element("small", hour.rollover));
            if (hour.current) {
                row.className = "is-current";
                label.append(element("small", "сейчас"));
            }
            const cell = element("td");
            const bar = element("i");
            bar.setAttribute("aria-hidden", "true");
            bar.style.width = (peak && bucket ? 100 * Number(bucket.volume) / peak : 0) + "%";
            const empty = incomplete ? "—" : "0";
            cell.append(bar, element("span", bucket ? amount(bucket) : empty));
            row.append(label, cell, element("td", bucket ? format.format(bucket.count) : empty));
        }
        section.append(table);
        return section;
    }

    function renderHours(section, key) {
        const shifts = section.querySelector("[data-hour-shifts]");
        const notes = section.querySelector("[data-hour-notes]");
        const snapshot = document.getElementById("overview-hour-data");
        let data;
        try {
            data = snapshot && JSON.parse(snapshot.textContent);
        } catch (error) {
            data = null;
        }
        const buckets = data?.equipment?.[key];
        if (!buckets) {
            shifts.append(element("p", "Не удалось открыть почасовые данные. Закройте окно и обновите сводку."));
            return;
        }
        const placed = Object.entries(buckets).filter(([key]) => /^\d+$/.test(key));
        const peak = Math.max(0, ...placed.map(([, bucket]) => Number(bucket.volume)));
        const missing = Object.values(buckets).reduce((total, bucket) => total + bucket.missing, 0);
        if (placed.length) {
            for (const shift of data.shifts) shifts.append(shiftTable(shift, buckets, peak, Boolean(buckets.unknown)));
        } else {
            shifts.append(element("p", "В пределах суток нет записей с известным часом действия.", "overview-hour-pending"));
        }
        for (const [key, title] of [
            ["unknown", "Без времени действия"], ["outside", "За границами суток"],
            ["ahead", "Время действия позже времени сводки"],
        ]) {
            const bucket = buckets[key];
            if (!bucket) continue;
            const note = element("p");
            const volume = bucket.count === bucket.missing ? "Объём не указан" : format.format(bucket.volume) + " м³";
            note.append(element("span", title), element("strong", volume), element("span", "Рейсов " + bucket.count));
            notes.append(note);
        }
        if (missing) notes.append(element("p", "Записей без указанного объёма · " + missing));
    }

    const lifetime = window.ManagementTabs?.signal;
    document.addEventListener("management:shift-history-opened", event => {
        const {link, url} = event.detail;
        const template = document.getElementById("overview-daily-volume-template");
        if (!link.dataset.overviewHours || !template || new URL(url).searchParams.get("date") !== template.dataset.date) return;
        const section = template.content.firstElementChild.cloneNode(true);
        section.querySelector("[data-hour-operation]").textContent = link.dataset.operation;
        section.querySelector("[data-hour-total]").textContent = link.dataset.volume === ""
            ? "Нет данных" : format.format(link.dataset.volume) + " м³";
        section.querySelector("[data-hour-trips]").textContent = format.format(link.dataset.trips);
        section.addEventListener("toggle", () => renderHours(section, link.dataset.overviewHours), {once: true});
        event.target.prepend(section);
    }, {signal: lifetime});

    document.addEventListener("click", event => {
        const button = event.target.closest("[data-overview-source-button]");
        if (!button) return;
        const dialog = document.getElementById(button.getAttribute("aria-controls"));
        dialog.showModal();
        dialog.scrollTop = 0;
    }, {signal: lifetime});
})(document);
