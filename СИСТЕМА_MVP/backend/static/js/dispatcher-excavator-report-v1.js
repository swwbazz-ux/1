/* Production shift, scoped to the open dispatcher equipment card. */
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

    function unitLabel(row) {
        return row.excavator || row.truck_label || "№ " + row.truck;
    }

    function groupId(trip) {
        return trip.origin_id ?? trip.truck_id;
    }

    function tripRow(trip, grouped) {
        const loaded = annotated(trip.loaded, trip.recorded_only ? "Время записи" : "");
        const point = annotated(trip.destination, trip.assigned && "Назначено · " + trip.assigned);
        if (trip.excavator) {
            const tons = trip.tonnage == null ? "" : Number(trip.tonnage).toLocaleString("ru-RU") + " т";
            const cargo = annotated(trip.volume ? trip.volume + " м³" : "", tons);
            return [loaded, ...(grouped ? [] : [trip.excavator]), point, trip.rock, cargo,
                state(trip, trip.unloaded), trip.duration];
        }
        return grouped ?
            [loaded, point, trip.rock, trip.volume, state(trip, trip.unloaded), trip.duration] :
            [loaded, unitLabel(trip), point, trip.rock, trip.volume, trip.unloaded, state(trip)];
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

    function createDispatcherExcavatorReport(layer, compareTrips, editButton) {
        const panel = layer && layer.querySelector("[data-gd-excavator-shift]");
        if (!panel) return null;
        const field = name => panel.querySelector("[data-ex-" + name + "]");
        const toggle = layer.querySelector("[data-gd-face-toggle]");
        const editor = layer.querySelector("[data-gd-detail-settings]");
        const recent = layer.querySelector("[data-gd-ex-recent]");
        const planLink = layer.querySelector("[data-gd-ex-plan]");
        const planFact = layer.querySelector("[data-gd-detail-plan-fact]");
        const dialog = panel.querySelector("dialog");
        const fleet = field("fleet").querySelector("table");
        const detail = field("list").querySelector("table");
        const reset = dialog.querySelector("[data-ex-open]");
        let report = null;
        let isTruck = false;
        let comparison = null;

        // Both machines share the same controls, matrix, dialogs and theme.
        const captions = [
            [panel.querySelector("h3"), "Перевозки за смену"],
            [field("fleet").querySelector("h4"), "Откуда и куда возили"],
            [field("fleet").querySelector("p"), "Нажмите на комплекс, чтобы развернуть рейсы, или на число, чтобы посмотреть маршрут."],
            [field("empty"), "За эту смену у самосвала ещё нет рейсов."],
            [recent.querySelector("h4"), "Последние события"],
            [planLink, "План водителя ›"]
        ].map(([node, truck]) => ({node, truck, excavator: node.textContent}));

        function decorateTrip(row, trip) {
            const button = editButton && editButton(trip.trip_id);
            if (button) {
                const loaded = row.firstElementChild;
                const line = document.createElement("span");
                line.className = "gd-ex-trip-time";
                line.append(button, ...loaded.childNodes);
                loaded.append(line);
            }
            if (!comparison || !comparison.below(trip)) return;
            const duration = row.lastElementChild;
            duration.className = "gd-trip-below-average";
            duration.title = "Короче среднего за смену · " + comparison.duration(trip) +
                " при среднем " + comparison.average;
            duration.setAttribute("aria-label", duration.title);
        }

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

        function openSheet(title, caption, labels, rows, filtered, trips) {
            dialog.querySelector("h3").textContent = title;
            field("caption").textContent = caption;
            reset.hidden = !filtered;
            detail.tHead.replaceChildren();
            detail.tBodies[0].replaceChildren();
            detail.classList.toggle("gd-ex-trips", Boolean(trips));
            columns(detail, labels);
            rows.forEach((values, index) => {
                const row = detail.tBodies[0].insertRow();
                values.forEach((value, col) => {
                    const td = cell(row, value);
                    if (trips) td.dataset.label = labels[col];
                });
                if (trips) decorateTrip(row, trips[index]);
            });
            field("list").hidden = !rows.length;
            field("list").scrollTop = field("list").scrollLeft = 0;
            if (!dialog.open) dialog.showModal();
            else field("close").focus();
        }

        function showTrips(title, filter) {
            const trips = filter ? report.trips.filter(filter) : report.trips;
            const rows = trips.map(trip => tripRow(trip, false));
            const labels = isTruck ? ["Погрузка", "Комплекс", "Куда", "Порода", "Груз", "Разгрузка", "В пути"] :
                ["Погрузка", "Самосвал", "Куда", "Порода", "м³", "Разгрузка", "Статус"];
            const average = comparison ? " · Среднее за смену " + comparison.average : "";
            openSheet(title, trips.length ? tripCount(trips.length) + " · Новые сверху" + average : "Рейсов за смену нет.",
                labels, rows, Boolean(filter), trips);
        }

        function showBreakdown(byRock) {
            const items = byRock ? report.rocks : report.route_points || report.destinations;
            const completed = new Map(report.destinations.map(point => [point.label, point.count]));
            const rows = items.map(item => {
                const label = item.label;
                const link = action(label, "Рейсы · " + label, () => showTrips(label,
                    trip => (byRock ? trip.rock : trip.destination) === label));
                const bar = document.createElement("progress");
                bar.max = report.trips.length;
                bar.value = item.count;
                bar.setAttribute("aria-label", "Доля рейсов · " + label);
                if (isTruck && !byRock) {
                    const done = completed.get(label);
                    const unloads = done ? action(done, "Разгружено · " + label, () => showTrips("Разгружено · " + label,
                        trip => trip.status_code === "completed" && trip.destination === label)) : "—";
                    return [link, item.count, unloads, bar];
                }
                return byRock ? [link, item.volume, item.count, bar] : [link, item.count, bar];
            });
            openSheet(byRock ? "Объём по породам" : "Точки разгрузки",
                rows.length ? tripCount(report.trips.length) + " · " + report.volume + " м³" : "Рейсов за смену нет.",
                byRock ? ["Порода", "м³", "Рейсы", "Доля рейсов"] :
                    isTruck ? ["Точка", "Всего", "Разгружено", "Доля"] : ["Точка", "Рейсы", "Доля рейсов"], rows);
        }

        function showStops() {
            const stops = report.downtimes;
            openSheet(isTruck ? "Простои самосвала" : "Простои экскаватора", stops.rows.length ? "Всего за смену · " + stops.total : "Простоев за смену нет.",
                ["Начало", "Окончание", "Длительность", "Причина"],
                stops.rows.map(stop => [stop.started, stop.ended || "Идёт", stop.duration, stop.reason]));
        }

        function showPlan(plan) {
            const value = amount => plan.plan_calculation_mode === "trips" ?
                tripCount(Number(amount.replace(/\s/g, ""))) : amount + " " + plan.unit;
            const basis = isTruck && report.has_driver_shift ? "Учтены разгрузки за смену водителя." :
                isTruck ? "Учтены погрузки за производственную смену." : "Учтены погрузки за открытую смену машиниста.";
            openSheet(isTruck ? "План водителя" : "План машиниста", [basis, plan.plan_group_name].filter(Boolean).join(" "),
                ["План", "Факт", report.over_plan ? "Сверх плана" : "Осталось", "Выполнение"],
                [[value(plan.plan_value), value(plan.completed_value), value(report.plan_gap), plan.progress_percent + "%"]]);
        }

        function renderRecent() {
            const list = recent.querySelector("div");
            const events = [];
            for (const trip of report.trips) {
                const title = unitLabel(trip) + " → " + trip.destination;
                const open = () => showTrips(title, item =>
                    groupId(item) === groupId(trip) && item.destination === trip.destination);
                if (!isTruck || trip.load_order != null) {
                    events.push({order: trip.load_order, stamp: trip.loaded, title, open,
                        tag: isTruck ? "Погрузка" : state(trip)});
                }
                if (isTruck && trip.unload_order != null) {
                    events.push({order: trip.unload_order, stamp: trip.unloaded, title: trip.destination,
                        open, tag: state(trip, "Разгрузка")});
                }
            }
            if (isTruck) {
                for (const stop of report.downtimes.rows) {
                    events.push({order: stop.start_order, stamp: stop.started, title: stop.reason, open: showStops, tag: "Простой"});
                    if (stop.ended) events.push({order: stop.end_order, stamp: stop.ended, title: stop.reason,
                        open: showStops, tag: "Конец простоя"});
                }
                events.sort((left, right) => right.order - left.order);
            }
            events.slice(0, 3).forEach(({stamp, title, open, tag}) => {
                const time = document.createElement("time");
                time.textContent = stamp.slice(-5);
                const route = document.createElement("strong");
                route.textContent = title;
                const button = action("", stamp + " · " + title + " · " + (tag.textContent || tag), open);
                button.append(time, route, tag);
                list.append(button);
            });
            recent.hidden = !events.length;
        }

        function groupList(group) {
            const section = document.createElement("section");
            section.className = "gd-ex-truck";
            const summary = document.createElement("div");
            const facts = [unitLabel(group) + " · " + tripCount(group.total), group.volume && group.volume + " м³",
                "Разгружено " + group.completed, group.in_transit && "В пути " + group.in_transit,
                group.average && "В среднем в пути " + group.average];
            const unconfirmed = group.total - group.completed - group.in_transit;
            if (unconfirmed) facts.push("Без подтверждения " + unconfirmed);
            facts.filter(Boolean).forEach(fact => {
                const item = document.createElement("span");
                item.textContent = fact;
                summary.append(item);
            });
            const table = document.createElement("table");
            table.setAttribute("aria-label", (isTruck ? "Рейсы от " : "Рейсы самосвала ") + unitLabel(group));
            table.createTHead();
            columns(table, ["Погрузка", "Куда", "Порода", isTruck ? "Груз" : "м³", "Разгрузка", "В пути"]);
            const body = table.createTBody();
            report.trips.filter(trip => groupId(trip) === group.id).forEach(trip => {
                const row = body.insertRow();
                tripRow(trip, true).forEach(value => cell(row, value));
                decorateTrip(row, trip);
            });
            section.append(summary, table);
            return section;
        }

        function addGroup(row, group) {
            const detailRow = fleet.tBodies[0].insertRow();
            detailRow.hidden = true;
            detailRow.className = "gd-ex-subrow";
            detailRow.id = "gd-ex-truck-" + group.id;
            const content = detailRow.insertCell();
            content.colSpan = fleet.tHead.rows[0].cells.length;
            const toggleGroup = action(unitLabel(group), (isTruck ? "Рейсы от " : "Рейсы самосвала ") + unitLabel(group), () => {
                if (!content.firstChild) content.append(groupList(group));
                detailRow.hidden = !detailRow.hidden;
                toggleGroup.setAttribute("aria-expanded", String(!detailRow.hidden));
                row.classList.toggle("is-expanded", !detailRow.hidden);
                if (!detailRow.hidden) {
                    // Keep the group and the first loads together when opening a row near the bottom.
                    const scroller = layer.querySelector(".mm-equipment-detail-panel");
                    const rows = content.querySelector("tbody").rows;
                    const bottom = rows[Math.min(2, rows.length - 1)].getBoundingClientRect().bottom;
                    const bounds = scroller.getBoundingClientRect();
                    const room = row.getBoundingClientRect().top - bounds.top;
                    const overflow = bottom - bounds.bottom + 32;
                    if (overflow > 0 && room > 0) scroller.scrollTop += Math.min(room, overflow) * scroller.offsetHeight / bounds.height;
                }
            });
            toggleGroup.setAttribute("aria-expanded", "false");
            toggleGroup.setAttribute("aria-controls", detailRow.id);
            cell(row, toggleGroup, "row");
        }

        function renderFleet() {
            const points = report.route_points || report.destinations;
            const groups = report.origins || report.trucks;
            fleet.style.minWidth = Math.max(510, 112 + (points.length + 2) * 90) + "px";
            fleet.parentElement.scrollLeft = 0;
            columns(fleet, [isTruck ? "Комплекс" : "Самосвал", ...points.map(point => point.label), "Всего", "Из них в пути"]);
            function renderLine(row, group) {
                const name = group ? unitLabel(group) : "Всего";
                const matches = trip => !group || groupId(trip) === group.id;
                const title = group ? (isTruck ? "Рейсы от " : "Самосвал ") + name : "Рейсы за смену";
                row.className = "gd-ex-line";
                if (group) addGroup(row, group);
                else cell(row, name, "row");
                function count(value, caption, callback) {
                    const item = cell(row, value ? action(value, caption + " · " + tripCount(value), callback) : "—");
                    if (!value) item.className = "is-empty";
                }
                points.forEach((point, index) => {
                    const target = group ? name + " → " + point.label : point.label;
                    count(group ? group.counts[index] : point.count, target,
                        () => showTrips(target, trip => matches(trip) && trip.destination === point.label));
                });
                count(group ? group.total : report.trips.length, title, () => showTrips(title, group ? matches : null));
                const transit = (group ? name + " · " : "") + "В пути";
                count(group ? group.in_transit : report.in_transit, transit, () => showTrips(transit,
                    trip => matches(trip) && trip.moving));
            }
            groups.forEach(group => renderLine(fleet.tBodies[0].insertRow(), group));
            renderLine(fleet.tFoot.insertRow(), null);
            field("fleet-size").textContent = (isTruck ? "Комплексов · " : "Работало самосвалов · ") + groups.length;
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
            isTruck = Boolean(report.origins);
            if (planFact && !planLink.hidden && plan.plan_calculation_mode === "trips") {
                const target = tripCount(Number(plan.plan_value.replace(/\s/g, "")));
                planFact.textContent = [plan.completed_value + " / " + target, plan.plan_group_name].filter(Boolean).join(" · ");
            }
            comparison = isTruck && compareTrips ? compareTrips(report.trips) : null;
            captions.forEach(item => { item.node.textContent = isTruck ? item.truck : item.excavator; });
            panel.querySelector(".gd-truck-menu").setAttribute("aria-label", isTruck ? "Показатели самосвала" : "Показатели экскаватора");
            fleet.parentElement.setAttribute("aria-label", isTruck ? "Рейсы по комплексам и точкам разгрузки" : "Рейсы по самосвалам и точкам разгрузки");
            if (!isTruck) renderFace();
            renderRecent();
            const stops = report.downtimes;
            const peak = stops.rows.reduce((longest, stop) => !longest || stop.seconds > longest.seconds ? stop : longest, null);
            const points = report.route_points || report.destinations;
            const first = points[0];
            const unknown = report.trips.length - report.completed - report.in_transit;
            field("period").textContent = report.started + " – " + report.ended;
            field("total").textContent = report.trips.length;
            field("status").textContent = "Разгружено\u00a0" + report.completed + " · В\u00a0пути\u00a0" + report.in_transit +
                (unknown ? " · Без подтверждения " + unknown : "");
            field("volume").textContent = report.volume + " м³";
            const noLoads = isTruck ? "Нет погрузок" : "Нет отгрузок";
            field("rock").textContent = report.rocks.length > 1 ? "Видов породы · " + report.rocks.length :
                report.rocks.length ? report.rocks[0].label : noLoads;
            field("points").textContent = points.length;
            field("top-point").textContent = first ? first.label + " · " + tripCount(first.count) : isTruck ? "Нет разгрузок" : noLoads;
            field("duration").textContent = stops.rows.length ? stops.total : "0 мин";
            field("stop").textContent = peak ? peak.reason + (stops.rows.length > 1 ? " · " + peak.duration : "") : "Простоев нет";
            field("fleet").hidden = !report.trips.length;
            field("empty").hidden = Boolean(report.trips.length);
            if (report.trips.length) renderFleet();
            return true;
        }

        return {render, dialog};
    }

    global.createDispatcherExcavatorReport = createDispatcherExcavatorReport;
})(window);
