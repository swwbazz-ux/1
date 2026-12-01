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

    function openHours(button) {
        const dialog = document.getElementById(button.getAttribute("aria-controls"));
        dialog.querySelector("#overview-hour-title").textContent = button.dataset.name;
        dialog.querySelector("[data-hour-operation]").textContent = button.dataset.operation;
        dialog.querySelector("[data-hour-total]").textContent = button.dataset.volume === ""
            ? "Нет данных" : format.format(button.dataset.volume) + " м³";
        dialog.querySelector("[data-hour-trips]").textContent = format.format(button.dataset.trips);
        const history = dialog.querySelector("[data-overview-machine]");
        history.href = button.dataset.history;
        history.setAttribute("aria-label", button.dataset.name);
        const shifts = dialog.querySelector("[data-hour-shifts]");
        const notes = dialog.querySelector("[data-hour-notes]");
        shifts.replaceChildren();
        notes.replaceChildren();
        dialog.showModal();
        dialog.scrollTop = 0;
        const snapshot = document.getElementById("overview-hour-data");
        let data;
        try {
            data = snapshot && JSON.parse(snapshot.textContent);
        } catch (error) {
            data = null;
        }
        const buckets = data?.equipment?.[button.dataset.overviewHours];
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

    document.addEventListener("click", event => {
        const button = event.target.closest("[data-overview-source-button], [data-overview-hours]");
        if (button?.hasAttribute("data-overview-hours")) {
            openHours(button);
        } else if (button) {
            const dialog = document.getElementById(button.getAttribute("aria-controls"));
            dialog.showModal();
            dialog.scrollTop = 0;
        }
    });
})(document);
