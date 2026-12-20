/* Read-only production shift, scoped to the open dispatcher equipment card. */
(function (global) {
    "use strict";

    function cell(row, value, scope) {
        const node = document.createElement(scope ? "th" : "td");
        if (scope) node.scope = scope;
        if (value instanceof Node) node.append(value);
        else node.textContent = value === "" || value == null ? "—" : value;
        row.append(node);
        return node;
    }

    function columns(table, labels) {
        const row = table.tHead.insertRow();
        labels.forEach(label => cell(row, label, "col"));
    }

    function state(trip, text) {
        const status = document.createElement("span");
        status.className = "gd-ex-state";
        status.dataset.state = trip.moving ? "in-transit" : trip.status_code === "completed" ? "completed" : "unconfirmed";
        status.textContent = text || trip.status;
        return status;
    }

    function annotated(text, note) {
        if (!note) return text;
        const label = document.createElement("span");
        const sub = document.createElement("small");
        sub.className = "gd-ex-note";
        sub.textContent = note;
        label.append(text, sub);
        return label;
    }

    function truckLabel(row) {
        return row.truck_label || "№ " + row.truck;
    }

    function tripRow(trip, grouped) {
        const loaded = annotated(trip.loaded, trip.recorded_only ? "Время записи" : "");
        const point = annotated(trip.destination, trip.assigned && "Назначено · " + trip.assigned);
        return grouped ?
            [loaded, point, trip.rock, trip.volume, state(trip, trip.unloaded), trip.duration] :
            [loaded, truckLabel(trip), point, trip.rock, trip.volume, trip.unloaded, state(trip)];
    }

    function action(text, label, show) {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = text;
        button.setAttribute("aria-label", label);
        button.title = label;
        button.onclick = show;
        return button;
    }

    const plurals = new Intl.PluralRules("ru");
    function tripCount(count) {
        const form = plurals.select(count);
        return count + " " + ({one: "рейс", few: "рейса", many: "рейсов"}[form] || "рейса");
    }

    function createDispatcherExcavatorReport(layer) {
        const panel = layer && layer.querySelector("[data-gd-excavator-shift]");
        if (!panel) return null;
        const field = name => panel.querySelector("[data-ex-" + name + "]");
        const toggle = layer.querySelector("[data-gd-face-toggle]");
        const editor = layer.querySelector("[data-gd-detail-settings]");
        const recent = layer.querySelector("[data-gd-ex-recent]");
        const planLink = layer.querySelector("[data-gd-ex-plan]");
        const dialog = panel.querySelector("dialog");
        const fleet = field("fleet").querySelector("table");
        const detail = field("list").querySelector("table");
        const reset = dialog.querySelector("[data-ex-open]");
        let report = null;

        function foldFace(expanded) {
            toggle.setAttribute("aria-expanded", String(expanded));
            toggle.querySelector("b").textContent = expanded ? "Свернуть" : "Изменить";
        }

        function renderFace() {
            // Keep the existing editor and its required-field highlights visible when incomplete.
            if (!editor || !toggle || editor.hidden || editor.querySelector('[aria-invalid="true"]')) return;
            const source = editor.querySelector("[data-gd-loading-source]");
            const horizon = editor.querySelector("[data-gd-setting-horizon]").value;
            const block = editor.querySelector("[data-gd-setting-block]").value;
            const location = source.value ? source.selectedOptions[0].textContent :
                ["Гор. " + horizon, block && "Блок " + block].filter(Boolean).join(" · ");
            const points = Array.from(editor.querySelectorAll("[data-gd-destination-select] option:checked"),
                item => item.textContent);
            toggle.querySelector("span").textContent = [location, points.join(", ")].filter(Boolean).join(" → ");
            toggle.hidden = false;
            foldFace(false);
        }

        if (toggle && editor) {
            toggle.onclick = () => foldFace(toggle.getAttribute("aria-expanded") !== "true");
            editor.addEventListener("input", () => {
                if (!toggle.hidden) toggle.querySelector("span").textContent = "Изменения не сохранены";
            });
        }
        field("close").onclick = () => dialog.close();

        function openSheet(title, caption, labels, rows, filtered) {
            dialog.querySelector("h3").textContent = title;
            field("caption").textContent = caption;
            reset.hidden = !filtered;
            detail.tHead.replaceChildren();
            detail.tBodies[0].replaceChildren();
            columns(detail, labels);
            rows.forEach(values => {
                const row = detail.tBodies[0].insertRow();
                values.forEach(value => cell(row, value));
            });
            field("list").hidden = !rows.length;
            field("list").scrollTop = field("list").scrollLeft = 0;
            if (!dialog.open) dialog.showModal();
            else field("close").focus();
        }

        function showTrips(title, filter) {
            const trips = filter ? report.trips.filter(filter) : report.trips;
            const rows = trips.map(trip => tripRow(trip, false));
            openSheet(title, trips.length ? tripCount(trips.length) + " · Новые сверху" : "Рейсов за смену нет.",
                ["Погрузка", "Самосвал", "Куда", "Порода", "м³", "Разгрузка", "Статус"], rows, Boolean(filter));
        }

        function showBreakdown(byRock) {
            const items = byRock ? report.rocks : report.destinations;
            const rows = items.map(item => {
                const label = item.label;
                const link = action(label, "Рейсы · " + label, () => showTrips(label,
                    trip => (byRock ? trip.rock : trip.destination) === label));
                const bar = document.createElement("progress");
                bar.max = report.trips.length;
                bar.value = item.count;
                bar.setAttribute("aria-label", "Доля рейсов · " + label);
                return byRock ? [link, item.volume, item.count, bar] : [link, item.count, bar];
            });
            openSheet(byRock ? "Объём по породам" : "Точки разгрузки",
                rows.length ? tripCount(report.trips.length) + " · " + report.volume + " м³" : "Рейсов за смену нет.",
                byRock ? ["Порода", "м³", "Рейсы", "Доля рейсов"] : ["Точка", "Рейсы", "Доля рейсов"], rows);
        }

        function showStops() {
            const stops = report.downtimes;
            openSheet("Простои экскаватора", stops.rows.length ? "Всего за смену · " + stops.total : "Простоев за смену нет.",
                ["Начало", "Окончание", "Длительность", "Причина"],
                stops.rows.map(stop => [stop.started, stop.ended || "Идёт", stop.duration, stop.reason]));
        }

        function showPlan(plan) {
            const value = amount => plan.plan_calculation_mode === "trips" ?
                tripCount(Number(amount.replace(/\s/g, ""))) : amount + " " + plan.unit;
            openSheet("План машиниста", "Учтены погрузки за открытую смену машиниста. " + (plan.plan_group_name || ""),
                ["План", "Факт", report.over_plan ? "Сверх плана" : "Осталось", "Выполнение"],
                [[value(plan.plan_value), value(plan.completed_value), value(report.plan_gap), plan.progress_percent + "%"]]);
        }

        function renderRecent() {
            const list = recent.querySelector("div");
            report.trips.slice(0, 3).forEach(trip => {
                const title = truckLabel(trip) + " → " + trip.destination;
                const button = action("", trip.loaded + " · " + title, () => showTrips(title, item =>
                    item.truck_id === trip.truck_id && item.destination === trip.destination));
                const time = document.createElement("time");
                time.textContent = trip.loaded.slice(-5);
                const route = document.createElement("strong");
                route.textContent = title;
                button.append(time, route, state(trip));
                list.append(button);
            });
            recent.hidden = !report.trips.length;
        }

        function truckList(truck) {
            const section = document.createElement("section");
            section.className = "gd-ex-truck";
            const summary = document.createElement("div");
            const facts = [truckLabel(truck) + " · " + tripCount(truck.total), truck.volume && truck.volume + " м³",
                "Разгружено " + truck.completed, truck.in_transit && "В пути " + truck.in_transit,
                truck.average && "В среднем в пути " + truck.average];
            const unconfirmed = truck.total - truck.completed - truck.in_transit;
            if (unconfirmed) facts.push("Без подтверждения " + unconfirmed);
            facts.filter(Boolean).forEach(fact => {
                const item = document.createElement("span");
                item.textContent = fact;
                summary.append(item);
            });
            const table = document.createElement("table");
            table.setAttribute("aria-label", "Рейсы самосвала " + truckLabel(truck));
            table.createTHead();
            columns(table, ["Погрузка", "Куда", "Порода", "м³", "Разгрузка", "В пути"]);
            const body = table.createTBody();
            report.trips.filter(trip => trip.truck_id === truck.id).forEach(trip => {
                const row = body.insertRow();
                tripRow(trip, true).forEach(value => cell(row, value));
            });
            section.append(summary, table);
            return section;
        }

        function addTruckGroup(row, truck) {
            const detailRow = fleet.tBodies[0].insertRow();
            detailRow.hidden = true;
            detailRow.className = "gd-ex-subrow";
            detailRow.id = "gd-ex-truck-" + truck.id;
            const content = detailRow.insertCell();
            content.colSpan = fleet.tHead.rows[0].cells.length;
            const toggleTruck = action(truckLabel(truck), "Рейсы самосвала " + truckLabel(truck), () => {
                if (!content.firstChild) content.append(truckList(truck));
                detailRow.hidden = !detailRow.hidden;
                toggleTruck.setAttribute("aria-expanded", String(!detailRow.hidden));
                row.classList.toggle("is-expanded", !detailRow.hidden);
                if (!detailRow.hidden) {
                    // Keep the truck number and the first loads together when opening a row near the bottom.
                    const scroller = layer.querySelector(".mm-equipment-detail-panel");
                    const rows = content.querySelector("tbody").rows;
                    const bottom = rows[Math.min(2, rows.length - 1)].getBoundingClientRect().bottom;
                    const bounds = scroller.getBoundingClientRect();
                    const room = row.getBoundingClientRect().top - bounds.top;
                    const overflow = bottom - bounds.bottom + 32;
                    if (overflow > 0 && room > 0) scroller.scrollTop += Math.min(room, overflow) * scroller.offsetHeight / bounds.height;
                }
            });
            toggleTruck.setAttribute("aria-expanded", "false");
            toggleTruck.setAttribute("aria-controls", detailRow.id);
            cell(row, toggleTruck, "row");
        }

        function renderFleet() {
            const points = report.destinations;
            fleet.style.minWidth = Math.max(510, 112 + (points.length + 2) * 90) + "px";
            fleet.parentElement.scrollLeft = 0;
            columns(fleet, ["Самосвал", ...points.map(point => point.label), "Всего", "Из них в пути"]);
            function renderLine(row, truck) {
                const name = truck ? truckLabel(truck) : "Всего";
                const matches = trip => !truck || trip.truck_id === truck.id;
                const title = truck ? "Самосвал " + name : "Рейсы за смену";
                row.className = "gd-ex-line";
                if (truck) addTruckGroup(row, truck);
                else cell(row, name, "row");
                function count(value, caption, callback) {
                    const item = cell(row, value ? action(value, caption + " · " + tripCount(value), callback) : "—");
                    if (!value) item.className = "is-empty";
                }
                points.forEach((point, index) => {
                    const target = truck ? name + " → " + point.label : point.label;
                    count(truck ? truck.counts[index] : point.count, target,
                        () => showTrips(target, trip => matches(trip) && trip.destination === point.label));
                });
                count(truck ? truck.total : report.trips.length, title, () => showTrips(title, truck ? matches : null));
                const transit = (truck ? name + " · " : "") + "В пути";
                count(truck ? truck.in_transit : report.in_transit, transit, () => showTrips(transit,
                    trip => matches(trip) && trip.moving));
            }
            report.trucks.forEach(truck => renderLine(fleet.tBodies[0].insertRow(), truck));
            renderLine(fleet.tFoot.insertRow(), null);
            field("fleet-size").textContent = "Работало самосвалов · " + report.trucks.length;
        }

        const sheets = {
            trips: () => showTrips("Рейсы за смену"),
            points: () => showBreakdown(false),
            rocks: () => showBreakdown(true),
            stops: showStops
        };
        panel.querySelectorAll("[data-ex-open]").forEach(button => {
            button.onclick = sheets[button.dataset.exOpen];
        });

        function render(data, plan) {
            report = data;
            panel.hidden = !report;
            layer.classList.toggle("has-ex-shift", Boolean(report));
            if (toggle) toggle.hidden = true;
            planLink.hidden = !report || !plan || plan.progress_percent == null;
            planLink.onclick = planLink.hidden ? null : () => showPlan(plan);
            recent.hidden = true;
            recent.querySelector("div").replaceChildren();
            if (dialog.open) dialog.close();
            [fleet.tHead, fleet.tBodies[0], fleet.tFoot, detail.tBodies[0]].forEach(group => group.replaceChildren());
            if (!report) return false;
            renderFace();
            renderRecent();
            const stops = report.downtimes;
            const peak = stops.rows.reduce((longest, stop) => !longest || stop.seconds > longest.seconds ? stop : longest, null);
            const first = report.destinations[0];
            const unknown = report.trips.length - report.completed - report.in_transit;
            field("period").textContent = report.started + " – " + report.ended;
            field("total").textContent = report.trips.length;
            field("status").textContent = "Разгружено " + report.completed + " · В пути " + report.in_transit +
                (unknown ? " · Без подтверждения " + unknown : "");
            field("volume").textContent = report.volume + " м³";
            field("rock").textContent = report.rocks.length > 1 ? "Видов породы · " + report.rocks.length :
                report.rocks.length ? report.rocks[0].label : "Нет отгрузок";
            field("points").textContent = report.destinations.length;
            field("top-point").textContent = first ? first.label + " · " + tripCount(first.count) : "Нет отгрузок";
            field("duration").textContent = stops.total;
            field("stop").textContent = peak ? peak.reason + (stops.rows.length > 1 ? " · " + peak.duration : "") : "Простоев нет";
            field("fleet").hidden = !first;
            field("empty").hidden = Boolean(first);
            if (first) renderFleet();
            return true;
        }

        return {render, dialog};
    }

    global.createDispatcherExcavatorReport = createDispatcherExcavatorReport;
})(window);
