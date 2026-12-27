/* Dispatcher equipment detail card.
   Owns detail-card data, rendering, forms and equipment-state presentation.
   Server routes and DOM hooks remain part of the existing dispatcher contract. */
(function (global, document) {
    "use strict";

    function createDispatcherDetail(options) {
        options = options || {};
        var runtimeConfig = options.runtimeConfig || {};
        var staticPrefix = options.staticPrefix || "/static/";
        var getCsrfToken = options.getCsrfToken || function () { return ""; };
        var dispatcherRoleIsReadonly = options.roleIsReadonly || function () { return false; };
        function dispatcherShiftIsOpen() {
            return typeof options.getShiftOpen === "function"
                ? Boolean(options.getShiftOpen())
                : false;
        }

        var equipmentCardsNode = document.getElementById("gd-equipment-cards-data");
        var equipmentCards = equipmentCardsNode ? JSON.parse(equipmentCardsNode.textContent) : {};
        var equipmentStatesNode = document.getElementById("gd-equipment-states-data");
        var equipmentStates = equipmentStatesNode ? JSON.parse(equipmentStatesNode.textContent) : {};
        var detailLayer = document.querySelector("[data-gd-equipment-detail]");
        var detailIconSlot = document.querySelector("[data-gd-detail-icon-slot]");
        var detailType = document.querySelector("[data-gd-detail-type]");
        var detailTitle = document.querySelector("[data-gd-detail-title]");
        var detailStatus = document.querySelector("[data-gd-detail-status]");
        var detailZone = document.querySelector("[data-gd-detail-zone]");
        var detailList = document.querySelector("[data-gd-detail-list]");
        var detailEmployee = document.querySelector("[data-gd-detail-employee]");
        var detailEmployeeImg = document.querySelector("[data-gd-detail-employee-img]");
        var detailEmployeeInitials = document.querySelector("[data-gd-detail-employee-initials]");
        var detailEmployeeName = document.querySelector("[data-gd-detail-employee-name]");
        var detailEmployeePhone = document.querySelector("[data-gd-detail-employee-phone]");
        var detailEmployeePresence = document.querySelector("[data-gd-detail-employee-presence]");
        var detailBucket = document.querySelector("[data-gd-free-bucket]");
        var detailDowntime = document.querySelector("[data-gd-detail-downtime]");
        var detailDowntimeReason = document.querySelector("[data-gd-detail-downtime-reason]");
        var detailDowntimeStarted = document.querySelector("[data-gd-detail-downtime-started]");
        var detailDowntimeTimer = document.querySelector("[data-gd-detail-downtime-timer]");
        var detailDowntimeClose = document.querySelector("[data-gd-detail-downtime-close]");
        var detailDowntimeResult = document.querySelector("[data-gd-detail-downtime-result]");
        var detailShiftReport = document.querySelector("[data-gd-detail-shift-report]");
        var detailMetrics = document.querySelector("[data-gd-detail-metrics]");
        var detailMeta = document.querySelector("[data-gd-detail-meta]");
        var detailPlanBox = document.querySelector("[data-gd-detail-plan]");
        var detailPlanPercent = document.querySelector("[data-gd-detail-plan-percent]");
        var detailPlanFact = document.querySelector("[data-gd-detail-plan-fact]");
        var detailShiftBox = document.querySelector("[data-gd-detail-shift]");
        var detailShiftType = document.querySelector("[data-gd-detail-shift-type]");
        var detailShiftOpened = document.querySelector("[data-gd-detail-shift-opened]");
        var detailShiftPresence = document.querySelector("[data-gd-detail-shift-presence]");
        var detailShiftSeen = document.querySelector("[data-gd-detail-shift-seen]");
        var detailServiceClose = document.querySelector("[data-gd-detail-service-close]");
        var detailServiceCloseToggle = document.querySelector("[data-gd-detail-service-close-toggle]");
        var detailServiceCloseBody = document.querySelector("[data-gd-detail-service-close-body]");
        var detailServiceCloseCancel = document.querySelector("[data-gd-detail-service-close-cancel]");
        var detailServiceCloseMileage = document.querySelector("[data-gd-detail-service-close-mileage]");
        var detailServiceCloseNeglect = document.querySelector("[data-gd-detail-service-close-neglect]");
        var detailServiceCloseKind = document.querySelector("[data-gd-detail-service-close-kind]");
        var detailShiftAutoClose = document.querySelector("[data-gd-detail-shift-autoclose]");
        var detailServiceCloseHint = document.querySelector("[data-gd-detail-service-close-hint]");
        var detailCrewTitle = document.querySelector("[data-gd-detail-crew-title]");
        var detailShiftVerdict = document.querySelector("[data-gd-detail-shift-verdict]");
        var detailShiftAlert = document.querySelector("[data-gd-detail-shift-alert]");
        var detailShiftPeriod = document.querySelector("[data-gd-detail-shift-period]");
        var detailShiftDuration = document.querySelector("[data-gd-detail-shift-duration]");
        var detailManualTrip = document.querySelector("[data-gd-detail-manual-trip]");
        var detailManualTripHint = document.querySelector("[data-gd-detail-manual-trip-hint]");
        var detailManualTripBlocked = document.querySelector("[data-gd-detail-manual-trip-blocked]");
        var detailManualTripForm = document.querySelector("[data-gd-detail-manual-trip-form]");
        var detailManualTripToggle = document.querySelector("[data-gd-detail-manual-trip-toggle]");
        var detailManualTripBody = document.querySelector("[data-gd-detail-manual-trip-body]");
        var detailManualTripCancel = document.querySelector("[data-gd-detail-manual-trip-cancel]");
        var cancelTripToggle = document.querySelector("[data-gd-cancel-trip-toggle]");
        var cancelTripForm = document.querySelector("[data-gd-cancel-trip-form]");
        var tripEditIcon = document.querySelector("[data-gd-trip-edit-icon]");
        var tripRemoveIcon = document.querySelector("[data-gd-trip-remove-icon]");
        var cancelTripBack = document.querySelector("[data-gd-cancel-trip-back]");
        var cancelTripRoute = document.querySelector("[data-gd-cancel-trip-route]");
        var cancelTripMessage = document.querySelector("[data-gd-cancel-trip-message]");
        var tripHistory = document.querySelector("[data-gd-trip-history]");
        var tripHistoryList = document.querySelector("[data-gd-trip-history-list]");
        var tripHistoryMessage = document.querySelector("[data-gd-trip-history-message]");
        var tripHistoryUrl = null;
        var tripHistoryRequest = null;
        var tripCorrectionVersion = 0;
        var tripCorrectionTrigger = null;
        var tripEditOptions = {};
        var detailManualTripExcavator = document.querySelector("[data-gd-detail-manual-trip-excavator]");
        var detailManualTripDump = document.querySelector("[data-gd-detail-manual-trip-dump]");
        var detailManualTripRock = document.querySelector("[data-gd-detail-manual-trip-rock]");
        var detailManualTripTime = document.querySelector("[data-gd-detail-manual-trip-time]");
        var detailScrollHint = document.querySelector("[data-gd-detail-scroll-hint]");
        var detailScrollPanel = detailLayer ? detailLayer.querySelector(".mm-equipment-detail-panel") : null;
        /* План показан крупно в шапке — те же строки в общем списке не повторяем. */
        var DETAIL_PLAN_LABELS = ["Статус плана", "Факт / план", "Выполнение плана", "План смены", "Группа плана"];

        /* Карточка выше окна листается внутри; без подсказки обрез внизу выглядит
           как оторванный блок. Полоска видна, пока есть что листать. */
        function syncDetailScrollHint() {
            if (!detailScrollHint || !detailScrollPanel) return;
            var rest = detailScrollPanel.scrollHeight - detailScrollPanel.clientHeight - detailScrollPanel.scrollTop;
            detailScrollHint.hidden = rest <= 12;
        }
        if (detailScrollPanel) {
            detailScrollPanel.addEventListener("scroll", syncDetailScrollHint, { passive: true });
            window.addEventListener("resize", syncDetailScrollHint);
            if (typeof ResizeObserver === "function") {
                new ResizeObserver(syncDetailScrollHint).observe(detailScrollPanel);
            }
        }
        var detailTrucks = document.querySelector("[data-gd-detail-trucks]");
        var detailTrucksCount = document.querySelector("[data-gd-detail-trucks-count]");
        var detailTrucksList = document.querySelector("[data-gd-detail-trucks-list]");
        var detailTrucksRemoved = document.querySelector("[data-gd-detail-trucks-removed]");
        /* Паспорт техники уходит в строку под именем, сведения о смене — в блок
           машиниста; в общем списке остаётся только то, чему нет своего места. */
        var DETAIL_META_LABELS = ["Экскаватор", "Модель", "ГП, т", "Кузов/ковш, м3", "Гаражный N"];
        var DETAIL_SHIFT_LABELS = ["Смена", "Смена открыта", "Связь", "Последняя связь", "Приложение", "В составе"];
        var detailTabs = document.querySelector("[data-gd-detail-tabs]");
        var detailDashboard = document.querySelector("[data-gd-detail-dashboard]");
        var detailLoadState = document.querySelector("[data-gd-detail-load-state]");
        var detailLoadMessage = document.querySelector("[data-gd-detail-load-message]");
        var detailRetry = document.querySelector("[data-gd-detail-retry]");
        var detailRequestController = null;
        var detailRequestToken = 0;
        var detailRetryAction = null;

        function escapeHtml(value) {
            return String(value || "").replace(/[&<>"']/g, function (char) {
                return {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[char];
            });
        }

        function formatDispatcherDowntimeDuration(totalSeconds) {
            totalSeconds = Math.max(0, Math.floor(Number(totalSeconds) || 0));
            var hours = Math.floor(totalSeconds / 3600);
            var minutes = Math.floor((totalSeconds % 3600) / 60);
            var seconds = totalSeconds % 60;
            return [hours, minutes, seconds].map(function (value) {
                return String(value).padStart(2, "0");
            }).join(":");
        }
        function updateDispatcherDowntimeTimers() {
            var now = options.now ? options.now() : Date.now();
            document.querySelectorAll("[data-gd-downtime-timer][data-started-at]").forEach(function (timer) {
                var startedAt = Date.parse(timer.dataset.startedAt || "");
                if (!Number.isFinite(startedAt)) return;
                timer.textContent = formatDispatcherDowntimeDuration((now - startedAt) / 1000);
            });
        }
        updateDispatcherDowntimeTimers();
        window.setInterval(updateDispatcherDowntimeTimers, 1000);
        function dispatcherEquipmentState(code) {
            var key = code || "inactive";
            return equipmentStates[key] || equipmentStates.inactive || {
                code: key,
                label: "",
                color_group: "gray",
                allows_assignment: false,
                allows_drag: false,
                blocks_operation: true
            };
        }
        function dispatcherEquipmentStateColor(code) {
            var color = dispatcherEquipmentState(code).color_group || "gray";
            return ["green", "yellow", "blue", "orange", "red", "gray"].indexOf(color) >= 0 ? color : "gray";
        }
        function dispatcherEquipmentStateClass(code) {
            return "status-" + dispatcherEquipmentStateColor(code);
        }
        function dispatcherEquipmentStateLabel(code) {
            return dispatcherEquipmentState(code).label || "";
        }
        function dispatcherEquipmentStateIconColor(code) {
            var color = dispatcherEquipmentStateColor(code);
            return color === "orange" ? "yellow" : color;
        }
        function dispatcherNeutralEquipmentIcon(equipmentType) {
            var prefix = equipmentType === "excavator" ? "excavator" : "truck";
            return staticPrefix + "img/equipment/" + prefix + "-gray.png";
        }
        function setDispatcherNodeEquipmentState(node, code, equipmentType) {
            if (!node) return;
            var state = dispatcherEquipmentState(code);
            node.classList.remove("status-red", "status-yellow", "status-green", "status-blue", "status-orange", "status-gray", "status-normal", "status-risk", "status-danger");
            node.classList.add(dispatcherEquipmentStateClass(state.code));
            node.dataset.equipmentState = state.code;
            if (node.dataset.mmMobileEquipmentState !== undefined) {
                node.dataset.mmMobileEquipmentState = state.code;
            }
            var label = node.querySelector("span");
            if (label && state.label) label.textContent = state.label;
            var img = node.querySelector("img");
            if (img && equipmentType) {
                img.src = dispatcherNeutralEquipmentIcon(equipmentType);
            }
        }

        function normalizeTileStatus(status) {
            var directColors = ["green", "yellow", "blue", "orange", "red", "gray"];
            var legacyCodes = {
                normal: "working",
                danger: "breakdown",
                risk: "waiting",
                reserved: "assigned",
                empty: "inactive"
            };
            if (directColors.indexOf(status) >= 0) return status;
            return dispatcherEquipmentStateColor(legacyCodes[status] || status || "inactive");
        }

        // Атрибуты фазы плана — это настройка заливки с доски: на них держатся
        // правила с мягким цветом. Снимешь — копия вернётся к непрозрачной
        // заливке, и подпись состояния на плитке перестанет читаться.
        var DETAIL_TILE_KEEP_DATA = {
            "data-plan-progress-phase": true,
            "data-plan-loop-percent": true,
            "data-plan-completed-loops": true
        };

        function cleanDetailTile(tile) {
            tile.classList.remove("is-assigned", "is-placeholder", "dispatcher-dragging");
            tile.classList.add("gd-detail-slot-clone");
            tile.removeAttribute("id");
            tile.removeAttribute("role");
            tile.removeAttribute("tabindex");
            tile.removeAttribute("draggable");
            Array.from(tile.attributes).forEach(function (attr) {
                if (attr.name.indexOf("data-") === 0 && !DETAIL_TILE_KEEP_DATA[attr.name]) {
                    tile.removeAttribute(attr.name);
                }
            });
            return tile;
        }

        function findSourceGarageTile(cardId) {
            if (!cardId || !window.CSS || !CSS.escape) return null;
            return document.querySelector("[data-equipment-card-id='" + CSS.escape(String(cardId)) + "'][data-garage-item]:not(.is-assigned):not(.is-placeholder)");
        }

        function buildDetailGarageTile(data) {
            var status = normalizeTileStatus(data.status_key);
            var isTruck = String(data.type || "").toLowerCase().indexOf("самосвал") !== -1;
            var plan = data.plan || {};
            var loopProgress = plan.progress_loop_percent;
            var completedLoops = Number(plan.progress_completed_loops || 0);
            var tile = document.createElement("article");
            tile.className = isTruck
                ? "dispatcher-truck-tile status-" + status
                : "dispatcher-equipment-tile dispatcher-excavator-garage-tile status-" + status;
            if (completedLoops > 0) tile.classList.add("is-plan-overrun");
            tile.style.setProperty("--tile-progress", String(loopProgress === null || loopProgress === undefined || loopProgress === "" ? data.percent || 0 : loopProgress) + "%");
            tile.style.setProperty("--tile-total-progress", String(data.percent || 0) + "%");
            if (loopProgress !== null && loopProgress !== undefined && loopProgress !== "") tile.dataset.planLoopPercent = String(loopProgress);
            tile.dataset.planCompletedLoops = String(completedLoops);
            /* Пустая фаза = рейсов по смене нет. Атрибут надо именно снять:
               иначе на перерисованной плитке останется заливка от прошлого
               обновления и пустой самосвал будет выглядеть работающим. */
            if (plan.progress_phase) tile.dataset.planProgressPhase = plan.progress_phase;
            else tile.removeAttribute("data-plan-progress-phase");
            tile.innerHTML =
                "<strong>" + escapeHtml(data.number || "") + "</strong>" +
                '<img src="' + escapeHtml(dispatcherNeutralEquipmentIcon(isTruck ? "truck" : "excavator")) + '" alt="">' +
                "<span>" + escapeHtml(data.status_label || "") + "</span>" +
                (completedLoops > 0 ? '<b class="dispatcher-plan-loop-badge" aria-label="Завершено циклов: ' + completedLoops + '">×' + completedLoops + '</b>' : "");
            return tile;
        }

        function renderDetailGarageIcon(cardId, data) {
            if (!detailIconSlot) return;
            detailIconSlot.innerHTML = "";
            var source = findSourceGarageTile(cardId);
            var tile = source ? source.cloneNode(true) : buildDetailGarageTile(data);
            detailIconSlot.appendChild(cleanDetailTile(tile));
            var number = tile.querySelector(".dispatcher-excavator-garage-tile > strong");
            if (!number || !global.EquipmentLabelFit) return;

            function fitNumber() {
                if (number.isConnected) global.EquipmentLabelFit.fit(number, {allowWrap: false});
            }

            // При первом открытии карточка ещё скрыта в момент вставки плитки.
            global.requestAnimationFrame(function () {
                fitNumber();
                if (document.fonts && document.fonts.status === "loading") {
                    document.fonts.ready.then(fitNumber);
                }
            });
        }

        var detailCharts = global.createDispatcherDetailCharts({
            detailLayer: detailLayer,
            detailShiftReport: detailShiftReport,
            detailMetrics: detailMetrics,
            detailTabs: detailTabs,
            detailDashboard: detailDashboard,
            escapeHtml: escapeHtml
        });

        var truckShiftPanel = document.querySelector("[data-gd-truck-shift]");
        var shiftPanel = global.createDispatcherExcavatorReport && global.createDispatcherExcavatorReport(
            detailLayer, truckTripComparison, reportEditButton
        );
        var detailShiftControls = document.querySelector("[data-gd-detail-shift-controls]");

        var truckDialog = truckShiftPanel && truckShiftPanel.querySelector("dialog");
        var truckPane = "plan";
        var truckDestination = "";

        function truckTripComparison(trips) {
            // Compare the entire shift even when the table shows one destination.
            var durations = new Map();
            var total = 0;
            trips.forEach(function (trip) {
                if (trip.status_code !== "completed" || !Number.isFinite(trip.load_order)
                    || !Number.isFinite(trip.unload_order) || trip.unload_order < trip.load_order) return;
                var seconds = Math.floor(trip.unload_order - trip.load_order);
                durations.set(trip, seconds);
                total += seconds;
            });
            if (durations.size < 2) return null;
            var mean = total / durations.size;
            function label(seconds) {
                return Math.floor(seconds / 60) + " мин " + seconds % 60 + " с";
            }
            return {
                average: label(Math.round(mean)),
                below: function (trip) { return durations.has(trip) && durations.get(trip) < mean; },
                duration: function (trip) { return label(durations.get(trip)); }
            };
        }

        function renderTruckShiftReport(report, plan) {
            if (!truckShiftPanel) return false;
            truckShiftPanel.hidden = !report;
            detailLayer.classList.toggle("has-truck-shift-report", Boolean(report));
            if (detailShiftControls) detailShiftControls.open = !report;
            if (!report) {
                if (truckDialog && truckDialog.open) truckDialog.close();
                truckDestination = "";
                return false;
            }
            if (detailPlanBox) detailPlanBox.hidden = true;

            function field(name) {
                return truckShiftPanel.querySelector("[data-gd-truck-shift-" + name + "]");
            }
            function renderRows(name, rows, statusClass, heading, decorateRow) {
                var body = field(name);
                body.replaceChildren();
                if (heading && rows.length) {
                    var header = document.createElement("tr");
                    var title = document.createElement("th");
                    title.scope = "rowgroup";
                    title.colSpan = rows[0].length;
                    title.textContent = heading;
                    header.appendChild(title);
                    body.appendChild(header);
                }
                rows.forEach(function (row, index) {
                    var tr = document.createElement("tr");
                    if (statusClass) tr.className = statusClass(index);
                    row.forEach(function (value) {
                        var td = document.createElement("td");
                        td.textContent = value || "—";
                        tr.appendChild(td);
                    });
                    if (decorateRow) decorateRow(tr, index);
                    body.appendChild(tr);
                });
                var empty = field(name + "-empty");
                if (empty) empty.hidden = rows.length > 0;
            }

            var hasPlan = plan && plan.progress_percent != null;
            var tripPlan = hasPlan && plan.plan_calculation_mode === "trips";
            var tripPlural = new Intl.PluralRules("ru");
            function tripValue(value) {
                var form = tripPlural.select(Number(String(value).replace(/\s/g, "")));
                var unit = {one: "рейс", few: "рейса", many: "рейсов", other: "рейса"};
                return value + " " + unit[form];
            }
            function planValue(value) {
                return tripPlan ? tripValue(value) : [value, plan.unit].filter(Boolean).join(" ");
            }
            var metrics = [
                ["План", hasPlan ? planValue(plan.plan_value) : "Не назначен"],
                [tripPlan && !report.has_driver_shift ? "Учтено погрузок" : "Факт",
                    hasPlan ? planValue(plan.completed_value) : tripValue(report.completed_count)],
                ["Выполнение", hasPlan ? plan.progress_percent + "%" : "—"]
            ];
            var metricList = field("metrics");
            metricList.replaceChildren();
            metrics.forEach(function (metric) {
                var item = document.createElement("div");
                var label = document.createElement("dt");
                var value = document.createElement("dd");
                label.textContent = metric[0];
                value.textContent = metric[1];
                item.append(label, value);
                metricList.appendChild(item);
            });
            field("period").textContent = (report.master_period ? "Период мастера с "
                : report.has_driver_shift ? "С " : "Производственная смена с ") + report.started;
            var trips = report.trips;
            var routes = report.destinations;
            function isInTransit(row) { return row.status_code === "loaded_waiting_unload"; }
            var inTransit = trips.filter(isInTransit);
            field("percent").textContent = hasPlan ? plan.progress_percent + "%" : "Без плана";
            field("progress").hidden = !hasPlan;
            field("progress").value = hasPlan ? Math.min(100, plan.progress_percent) : 0;
            field("plan-summary").textContent = metrics[1][0] + " " + metrics[1][1] + (hasPlan ? " · план " + metrics[0][1] : "");
            field("trip-total").textContent = String(report.completed_count);
            field("transit").textContent = "Завершено · в пути " + inTransit.length;
            field("route-total").textContent = String(routes.length);
            var routePreview = field("top-route");
            routePreview.replaceChildren();
            routes.slice(0, 2).forEach(function (route) {
                var label = document.createElement("small");
                label.textContent = route.label + " · " + route.count;
                var share = document.createElement("progress");
                share.max = report.completed_count;
                share.value = route.count;
                share.setAttribute("aria-label", route.label + " · " + tripValue(route.count));
                routePreview.append(label, share);
            });
            if (!routes.length) routePreview.textContent = "Пока без разгрузок";
            var difference = hasPlan ? Number(String(plan.completed_value).replace(/\s/g, "").replace(",", ".")) -
                Number(String(plan.plan_value).replace(/\s/g, "").replace(",", ".")) : NaN;
            field("plan-gap").textContent = !hasPlan ? "Сменный план не назначен." :
                difference === 0 ? "План выполнен." : Number.isFinite(difference) ?
                (difference < 0 ? "До плана осталось " : "Сверх плана ") + planValue(Math.abs(difference).toLocaleString("ru-RU")) : "";
            var destinations = field("destinations");
            destinations.replaceChildren();
            routes.forEach(function (route) {
                var button = document.createElement("button");
                button.type = "button";
                button.dataset.truckDestination = route.label;
                var label = document.createElement("span");
                label.textContent = route.label;
                var count = document.createElement("strong");
                count.textContent = tripValue(route.count);
                var bar = document.createElement("progress");
                bar.max = report.completed_count;
                bar.value = route.count;
                bar.setAttribute("aria-label", "Доля завершённых рейсов");
                button.append(label, count, bar);
                destinations.appendChild(button);
            });
            if (!routes.length) destinations.textContent = "Завершённых рейсов пока нет.";
            function renderTrips() {
                var selection = truckDestination ? trips.filter(function (row) {
                    return row.status_code === "completed" && row.destination === truckDestination;
                }) : trips;
                field("filter").textContent = truckDestination ? truckDestination + " · " + tripValue(selection.length) :
                    "Завершено " + report.completed_count + " · в пути " + inTransit.length;
                var comparison = truckShiftPanel.hasAttribute("data-compare-trips") && truckTripComparison(trips);
                if (comparison && selection.length) {
                    field("filter").textContent += " · Среднее за смену " + comparison.average;
                }
                truckDialog.querySelector("[data-truck-reset]").hidden = !truckDestination;
                function tripColumns(row) {
                    var route = row.excavator + " → " + row.destination;
                    return [row.loaded, row.unloaded, route + (row.rock ? "\n" + row.rock : ""),
                        row.tonnage == null ? "" : Number(row.tonnage).toLocaleString("ru-RU") + " т", row.duration, row.status];
                }
                var activeGroup = field("active-trips");
                function isCompleted(row) { return row.status_code === "completed"; }
                var activeRows = activeGroup && !truckDestination ? trips.filter(function (row) { return !isCompleted(row); }) : [];
                if (activeGroup) {
                    activeGroup.hidden = !activeRows.length;
                    renderRows("active-trips", activeRows.map(tripColumns), function () { return "is-current"; },
                        activeRows.every(isInTransit) ? "В пути" : "Текущие рейсы");
                    selection = selection.filter(isCompleted);
                }
                renderRows("trips", selection.map(tripColumns), function (index) {
                    return isInTransit(selection[index]) ? "is-current" : "";
                }, activeRows.length ? "Завершённые" : "", function (tr, index) {
                    var trip = selection[index];
                    if (!comparison || !comparison.below(trip)) return;
                    var cell = tr.cells[4];
                    cell.className = "gd-trip-below-average";
                    cell.title = "Короче среднего за смену · " + comparison.duration(trip) +
                        " при среднем " + comparison.average;
                    cell.setAttribute("aria-label", cell.title);
                });
                var hasRows = Boolean(selection.length || activeRows.length);
                field("trips-empty").hidden = hasRows;
                field("trip-table").hidden = !hasRows;
            }
            var downtime = report.downtimes;
            field("downtime-total").textContent = downtime.total || "0 мин";
            var longest = downtime.rows.reduce(function (best, row) {
                return !best || row.seconds > best.seconds ? row : best;
            }, null);
            field("top-stop").textContent = longest ? longest.reason + " · " + longest.duration : "Простоев нет";
            field("stop-summary").textContent = "В простое за смену " + downtime.total + " · интервалов " + downtime.rows.length;
            renderRows("downtimes", downtime.rows.map(function (row) {
                return [
                    row.started + " — " + (row.ended || "сейчас"),
                    row.reason + (row.carried_over ? " · с прошлой смены" : ""),
                    row.duration
                ];
            }), function (index) {
                return downtime.rows[index].ended ? "" : "is-current";
            });
            field("downtime-table").hidden = !downtime.rows.length;
            var events = [];
            function record(order, time, label, kind) {
                if (order != null) events.push({order: order, time: time, label: label, kind: kind});
            }
            trips.forEach(function (row) {
                record(row.load_order, row.loaded, "Погрузка · " + row.excavator + " → " + row.destination, "load");
                record(row.unload_order, row.unloaded, "Разгрузка · " + row.destination, "unload");
            });
            downtime.rows.forEach(function (row) {
                record(row.start_order, row.started, (row.carried_over ? "Продолжается простой · " : "Начало простоя · ") + row.reason, "stop");
                if (row.ended) record(row.end_order, row.ended, "Окончен простой · " + row.reason, "stop");
            });
            var recent = field("recent");
            recent.replaceChildren();
            events.sort(function (a, b) { return b.order - a.order; }).slice(0, 3).forEach(function (event) {
                var item = document.createElement("li");
                item.dataset.kind = event.kind;
                var time = document.createElement("strong");
                time.textContent = event.time;
                var label = document.createElement("span");
                label.textContent = event.label;
                item.append(time, label);
                recent.appendChild(item);
            });
            if (!events.length) {
                var empty = document.createElement("li");
                empty.textContent = "Пока нет рейсов и простоев.";
                recent.appendChild(empty);
            }
            var titles = {plan: "Сменный план", trips: "Рейсы смены", routes: "Точки разгрузки", stops: "Простои смены"};
            function showPane(name) {
                truckPane = name;
                truckDialog.querySelector("h3").textContent = titles[name];
                truckDialog.querySelectorAll("[data-truck-pane]").forEach(function (section) {
                    section.hidden = section.dataset.truckPane !== name;
                });
                if (name === "trips") renderTrips();
                if (!truckDialog.open) truckDialog.showModal();
            }
            truckShiftPanel.onclick = function (event) {
                var button = event.target.closest("button");
                if (!button) return;
                if (button.hasAttribute("data-truck-close")) truckDialog.close();
                if (button.dataset.truckOpen) {
                    truckDestination = "";
                    showPane(button.dataset.truckOpen);
                }
                if (button.hasAttribute("data-truck-destination") || button.hasAttribute("data-truck-reset")) {
                    truckDestination = button.dataset.truckDestination || "";
                    showPane("trips");
                    truckDialog.querySelector("[data-truck-close]").focus();
                }
            };
            if (truckDialog.open) showPane(truckPane);
            return true;
        }

        function renderDetailShiftReport(report, plan) {
            var sharedTruck = shiftPanel && report.truck_shift?.origins ? report.truck_shift : null;
            var truckVisible = renderTruckShiftReport(sharedTruck ? null : report.truck_shift, plan);
            var shiftVisible = shiftPanel && shiftPanel.render(report.excavator_shift || sharedTruck, plan);
            if (shiftVisible && detailShiftControls) {
                detailShiftControls.open = Boolean(detailShiftAlert && !detailShiftAlert.hidden);
            }
            if (truckVisible || shiftVisible) {
                if (detailShiftReport) detailShiftReport.hidden = true;
            } else {
                detailCharts.renderShiftReport(report);
            }
        }
        function currentDispatcherBoardVersion() {
            var currentBoard = document.querySelector(".dispatcher-board");
            var parsed = Number(currentBoard && currentBoard.dataset
                ? currentBoard.dataset.operationalStateVersion
                : 0);
            return Number.isFinite(parsed) && parsed >= 0 ? parsed : 0;
        }

        var detailSettingsRuntime = global.createDispatcherDetailSettings({
            detailLayer: detailLayer,
            getCsrfToken: getCsrfToken,
            roleIsReadonly: dispatcherRoleIsReadonly,
            getShiftOpen: dispatcherShiftIsOpen,
            getBoardVersion: currentDispatcherBoardVersion,
            getRequestToken: function () { return detailRequestToken; },
            closeEquipmentCard: closeEquipmentCard
        });

        function setDetailLoadState(message, canRetry) {
            if (detailLoadMessage) detailLoadMessage.textContent = message || "";
            if (detailRetry) detailRetry.hidden = !canRetry;
            if (detailLoadState) detailLoadState.hidden = !message;
        }

        function resetDetailContent() {
            if (detailBucket) detailBucket.hidden = true;
            if (detailEmployee) detailEmployee.hidden = true;
            if (detailDowntime) detailDowntime.hidden = true;
            if (detailDowntimeTimer) detailDowntimeTimer.removeAttribute("data-started-at");
            if (detailDowntimeResult) detailDowntimeResult.textContent = "";
            if (detailDowntimeClose) detailDowntimeClose.disabled = false;
            if (detailLayer) delete detailLayer.dataset.gdDowntimeEventId;
            detailSettingsRuntime.reset();
            if (detailList) detailList.innerHTML = "";
            if (detailShiftReport) detailShiftReport.hidden = true;
            renderTruckShiftReport(null);
            if (shiftPanel) shiftPanel.render(null);
            if (detailMeta) detailMeta.textContent = "";
            if (detailPlanBox) detailPlanBox.hidden = true;
            if (detailShiftBox) detailShiftBox.hidden = true;
            if (detailTrucks) detailTrucks.hidden = true;
            if (detailShiftAlert) detailShiftAlert.hidden = true;
            if (detailShiftVerdict) detailShiftVerdict.hidden = true;
            if (detailManualTrip) detailManualTrip.hidden = true;
            closeDetailManualTripForm();
            renderTripHistoryControl(null);
            closeDetailServiceCloseForm();
            if (detailServiceClose) {
                detailServiceClose.hidden = true;
                detailServiceClose.removeAttribute("action");
            }
        }

        function closeDetailServiceCloseForm() {
            if (!detailServiceClose) return;
            detailServiceClose.classList.remove("is-open");
            if (detailServiceCloseBody) detailServiceCloseBody.hidden = true;
            Array.prototype.forEach.call(detailServiceClose.querySelectorAll("input:not([type=hidden])"), function (input) {
                input.value = "";
            });
        }

        function openDetailServiceCloseForm() {
            if (!detailServiceClose || !detailServiceCloseToggle || detailServiceCloseToggle.disabled) return;
            detailServiceClose.classList.add("is-open");
            if (detailServiceCloseBody) detailServiceCloseBody.hidden = false;
            var reason = detailServiceClose.querySelector("[name=reason]");
            if (reason) reason.focus();
        }

        /* Смена машиниста/водителя: сведения + служебное завершение. Форма
           обычная: POST на dispatcher_service_close_shift и редирект с сообщением,
           тот же путь, что у «Незакрытых смен» в журнале. */
        function renderDetailShift(shift, employee) {
            var presenceNode = detailEmployeePresence;
            var presenceStatus = (shift && shift.presence_status) || (employee && employee.presence_status) || "";
            if (presenceNode) {
                presenceNode.className = "gd-detail-crew-presence" + (presenceStatus ? " is-" + presenceStatus : "");
            }
            if (!shift) {
                if (detailShiftBox) detailShiftBox.hidden = true;
                if (detailServiceClose) detailServiceClose.hidden = true;
                if (detailShiftAlert) detailShiftAlert.hidden = true;
                if (detailShiftVerdict) detailShiftVerdict.hidden = true;
                return;
            }
            if (detailShiftType) detailShiftType.textContent = shift.type_label || "";
            if (detailShiftOpened) detailShiftOpened.textContent = shift.opened_at_label || "";
            if (detailShiftPresence) detailShiftPresence.textContent = shift.presence_label || "";
            if (detailShiftSeen) detailShiftSeen.textContent = shift.last_seen_label || "";
            if (detailShiftPeriod) detailShiftPeriod.textContent = shift.period_label || shift.type_label || "";
            if (detailShiftDuration) detailShiftDuration.textContent = shift.duration_label || "";
            /* Текущая смена — зелёная метка; хвост прошлой смены — красная и
               развёрнутое предупреждение: диспетчер сразу видит, что водитель
               прошлой смены не закрыл её, а не гадает по дате открытия. */
            if (detailShiftVerdict) {
                var verdict = shift.verdict || "";
                detailShiftVerdict.className = "gd-detail-shift-verdict" + (verdict ? " is-" + verdict : "");
                detailShiftVerdict.textContent = shift.verdict_label || "";
                detailShiftVerdict.hidden = !shift.verdict_label;
            }
            if (detailShiftAlert) {
                detailShiftAlert.textContent = shift.alert || "";
                detailShiftAlert.className = "gd-detail-shift-alert" + (shift.verdict ? " is-" + shift.verdict : "");
                detailShiftAlert.hidden = !shift.alert;
            }
            if (detailShiftBox) detailShiftBox.hidden = false;
            if (detailServiceClose) {
                closeDetailServiceCloseForm();
                detailServiceClose.hidden = !shift.service_close_url;
                if (shift.service_close_url) detailServiceClose.setAttribute("action", shift.service_close_url);
                if (detailServiceCloseMileage) {
                    detailServiceCloseMileage.hidden = !shift.is_truck;
                    var mileage = detailServiceCloseMileage.querySelector("input");
                    if (mileage) mileage.required = false;
                }
                var closeLocked = dispatcherRoleIsReadonly() || !dispatcherShiftIsOpen();
                if (detailServiceCloseToggle) detailServiceCloseToggle.disabled = closeLocked;
                if (detailServiceCloseNeglect) detailServiceCloseNeglect.disabled = closeLocked;
                if (detailShiftAutoClose) detailShiftAutoClose.textContent = shift.auto_close_at_label || "—";
                renderDetailShiftReadingBounds(shift);
            }
        }

        /* Подсказка по показаниям: сервер требует целые числа, моточасы не меньше
           начальных и не больше +12 за смену — говорим это до отправки, а не после. */
        function renderDetailShiftReadingBounds(shift) {
            if (!detailServiceClose) return;
            var hours = detailServiceClose.querySelector("[name=end_engine_hours]");
            var mileage = detailServiceClose.querySelector("[name=end_mileage]");
            var startHours = shift && shift.start_engine_hours ? Number(String(shift.start_engine_hours).replace(",", ".")) : NaN;
            var startMileage = shift && shift.start_mileage ? Number(String(shift.start_mileage).replace(",", ".")) : NaN;
            if (hours) {
                if (!shift.is_truck && isFinite(startHours)) {
                    hours.min = String(Math.round(startHours));
                    hours.max = String(Math.round(startHours) + 12);
                } else {
                    hours.min = "0";
                    hours.removeAttribute("max");
                }
            }
            if (mileage) {
                mileage.min = shift.is_truck && isFinite(startMileage) ? String(Math.floor(startMileage)) : "0";
            }
            if (!detailServiceCloseHint) return;
            var parts = [];
            if (shift.start_fuel) parts.push("топливо " + shift.start_fuel + " л");
            if (shift.is_truck && shift.start_mileage) parts.push("одометр " + shift.start_mileage + " км");
            if (shift.start_engine_hours) parts.push("моточасы " + shift.start_engine_hours);
            var text = parts.length ? "На начало смены: " + parts.join(" · ") + ". " : "";
            text += shift.is_truck
                ? "Если показания известны — целые числа; иначе оставьте пустыми."
                : "Если показания известны — целые числа, моточасы не меньше начальных и не более +12; иначе оставьте пустыми.";
            detailServiceCloseHint.textContent = text;
            detailServiceCloseHint.hidden = false;
        }

        /* Выполнение плана крупно в шапке: одна цифра, которую диспетчер ищет
           первой; факт/план и группа — строкой под ней. */
        function renderDetailPlan(plan) {
            if (!detailPlanBox) return;
            var hasPlan = plan && plan.progress_percent !== null && plan.progress_percent !== undefined;
            if (!plan || (!hasPlan && !plan.plan_status_label)) {
                detailPlanBox.hidden = true;
                return;
            }
            detailPlanBox.hidden = false;
            detailPlanBox.classList.toggle("is-muted", !hasPlan);
            if (detailPlanPercent) detailPlanPercent.textContent = hasPlan ? String(plan.progress_percent) + "%" : "—";
            if (detailPlanFact) {
                detailPlanFact.textContent = hasPlan
                    ? [plan.fact_plan_label, plan.plan_group_name].filter(Boolean).join(" · ")
                    : (plan.plan_status_label || "");
            }
        }

        function closeDetailManualTripForm() {
            if (!detailManualTripForm) return;
            detailManualTripForm.classList.remove("is-open");
            detailManualTripForm.hidden = true;
            if (cancelTripToggle) detailManualTripToggle.setAttribute("aria-expanded", "false");
            if (detailManualTripBody) detailManualTripBody.hidden = true;
            var reason = detailManualTripForm.querySelector("[name=reason]");
            if (reason) reason.value = "";
            if (detailManualTripTime) detailManualTripTime.value = "";
        }

        function detailLocalDateTimeValue(date) {
            var pad = function (value) { return (value < 10 ? "0" : "") + value; };
            return date.getFullYear() + "-" + pad(date.getMonth() + 1) + "-" + pad(date.getDate())
                + "T" + pad(date.getHours()) + ":" + pad(date.getMinutes());
        }

        function openDetailManualTripForm() {
            if (!detailManualTripForm || !detailManualTripForm.getAttribute("action")
                || detailManualTripToggle.getAttribute("aria-disabled") === "true") return;
            if (cancelTripToggle && !detailManualTripForm.hidden) {
                closeDetailManualTripForm();
                return;
            }
            closeCancelTripForm();
            detailManualTripForm.hidden = false;
            if (cancelTripToggle) detailManualTripToggle.setAttribute("aria-expanded", "true");
            detailManualTripForm.classList.add("is-open");
            if (detailManualTripBody) detailManualTripBody.hidden = false;
            if (detailManualTripTime) detailManualTripTime.max = detailLocalDateTimeValue(new Date());
            var reason = detailManualTripForm.querySelector("[name=reason]");
            var firstEmpty = [detailManualTripExcavator, detailManualTripDump, detailManualTripRock]
                .find(function (field) { return field && !field.value; });
            var focusTarget = firstEmpty || reason;
            if (focusTarget) focusTarget.focus();
        }

        function resetTripConfirmation() {
            tripCorrectionVersion += 1;
            cancelTripForm.hidden = true;
            cancelTripForm.reset();
            cancelTripForm.removeAttribute("data-dirty");
            cancelTripForm.removeAttribute("data-stale");
            cancelTripForm.removeAttribute("data-editing");
            cancelTripForm.removeAttribute("action");
            cancelTripMessage.textContent = "";
            cancelTripForm.querySelector('button[type="submit"]').disabled = false;
        }

        function closeCancelTripForm() {
            if (!cancelTripForm) return;
            if (tripHistoryRequest) tripHistoryRequest.abort();
            tripHistoryRequest = null;
            tripHistory.hidden = true;
            tripHistoryList.replaceChildren();
            tripEditOptions = {};
            tripCorrectionTrigger = null;
            tripHistoryMessage.textContent = "";
            cancelTripToggle.setAttribute("aria-expanded", "false");
            resetTripConfirmation();
        }

        function renderTripHistoryControl(url) {
            if (!cancelTripForm) return;
            closeCancelTripForm();
            tripHistoryUrl = url;
            cancelTripToggle.hidden = !url || dispatcherRoleIsReadonly() || !dispatcherShiftIsOpen();
        }

        function tripActionButton(id, edit, onClick) {
            var button = document.createElement("button");
            button.type = "button";
            button.className = "gd-trip-icon-button" + (edit ? "" : " gd-trip-remove");
            button.title = edit ? "Редактировать" : "Исключить из учёта";
            button.setAttribute("aria-label", button.title + " · рейс № " + id);
            button.append((edit ? tripEditIcon : tripRemoveIcon).content.cloneNode(true));
            button.addEventListener("click", function () { onClick(button); });
            return button;
        }

        function reportEditButton(id) {
            if (!id || !cancelTripToggle || cancelTripToggle.hidden) return null;
            return tripActionButton(id, true, function () {
                if (!tripHistoryUrl || dispatcherRoleIsReadonly() || !dispatcherShiftIsOpen()) return;
                if (shiftPanel.dialog.open) shiftPanel.dialog.close();
                if (!cancelTripForm.hidden && cancelTripForm.hasAttribute("data-dirty")) {
                    cancelTripForm.elements.reason.focus();
                    cancelTripMessage.textContent = "Сначала сохраните исправление или вернитесь к списку.";
                    return;
                }
                if (detailManualTripForm && !detailManualTripForm.hidden) {
                    detailManualTripForm.elements.reason.focus();
                    return;
                }
                closeCancelTripForm();
                openTripHistory(id);
            });
        }

        function tripHistoryRow(trip) {
            var row = document.createElement("li");
            var excluded = trip.status === "Исключён из учёта";
            var inProgress = trip.status === "В пути" || trip.status === "Активный";
            row.className = "gd-trip-row";
            row.dataset.tripState = trip.status === "Выполнен" ? "done" : inProgress ? "active" : excluded ? "excluded" : "other";

            var time = document.createElement("time");
            time.className = "gd-trip-time";
            time.textContent = trip.time.slice(6);
            time.title = trip.time;

            var route = document.createElement("div");
            route.className = "gd-trip-route";
            var routeName = document.createElement("span");
            routeName.className = "gd-trip-route-name";
            routeName.textContent = trip.route;
            var details = document.createElement("small");
            details.className = "gd-trip-route-meta";
            details.textContent = trip.rock + " · № " + trip.id;
            route.append(routeName, details);

            var status = document.createElement("span");
            status.className = "gd-trip-status";
            status.textContent = excluded ? "Исключён" : trip.status;
            status.title = trip.status;
            row.append(time, route, status);
            if (trip.edit_url || trip.cancel_url) {
                var actions = document.createElement("div");
                actions.className = "gd-detail-trip-history-actions";
                [true, false].forEach(function (edit) {
                    if (!(edit ? trip.edit_url : trip.cancel_url)) return;
                    actions.append(tripActionButton(trip.id, edit, function (button) {
                        openTripCorrection(trip, edit, button);
                    }));
                });
                row.append(actions);
            }
            return row;
        }

        function openTripCorrection(trip, edit, trigger) {
            resetTripConfirmation();
            tripCorrectionTrigger = trigger;
            cancelTripForm.setAttribute("action", edit ? trip.edit_url : trip.cancel_url);
            cancelTripForm.toggleAttribute("data-editing", edit);
            cancelTripForm.elements.completed_marker.value = trip.completed_marker || "";
            cancelTripForm.elements.edit_marker.value = trip.edit_marker || "";
            cancelTripForm.querySelector("[data-gd-trip-correction-title]").textContent = edit ? "Редактировать рейс" : "Исключить рейс из учёта";
            cancelTripForm.querySelector("[data-gd-trip-reason-label]").textContent = edit ? "Причина исправления" : "Причина исключения";
            cancelTripForm.querySelector("[data-gd-trip-remove-hint]").hidden = edit;
            cancelTripForm.querySelector("[data-gd-trip-edit-hint]").hidden = !edit;
            cancelTripRoute.textContent = trip.time + " · " + trip.route + " · " + trip.rock + " · № " + trip.id + " · " + trip.status;
            var editFields = cancelTripForm.querySelector("[data-gd-trip-edit-fields]");
            editFields.hidden = editFields.disabled = !edit;
            if (edit) {
                ["excavator", "rock_type", "dump_point"].forEach(function (name) {
                    var field = cancelTripForm.elements[name + "_id"];
                    var current = trip[name];
                    var choices = tripEditOptions[name] || [];
                    if (trip.bucket_point_ids && name === "dump_point") {
                        choices = choices.filter(function (choice) { return trip.bucket_point_ids.includes(choice.id); });
                    }
                    if (trip.bucket_point_ids && name === "excavator") choices = [current];
                    field.replaceChildren();
                    choices.forEach(function (choice) {
                        appendDetailOption(field, choice.id, choice.label, choice.id === current.id);
                    });
                    if (!choices.some(function (choice) { return choice.id === current.id; })) {
                        appendDetailOption(field, current.id, current.label, true);
                    }
                });
            }
            var submit = cancelTripForm.querySelector('button[type="submit"]');
            submit.classList.toggle("gd-detail-manual-trip-submit", edit);
            submit.textContent = edit ? "Сохранить" : "Исключить рейс";
            tripHistory.hidden = true;
            cancelTripForm.hidden = false;
            cancelTripForm.scrollIntoView({block: "nearest"});
            (edit ? cancelTripForm.elements.excavator_id : cancelTripForm.elements.reason).focus();
        }

        async function openTripHistory(selectedId) {
            closeDetailManualTripForm();
            tripHistory.hidden = false;
            cancelTripToggle.setAttribute("aria-expanded", "true");
            tripHistoryMessage.textContent = "Загружаю рейсы…";
            if (selectedId) tripHistory.scrollIntoView({block: "nearest"});
            var request = new AbortController();
            tripHistoryRequest = request;
            try {
                var response = await fetch(tripHistoryUrl, {
                    credentials: "same-origin", cache: "no-store", signal: request.signal
                });
                if (!response.ok) throw new Error();
                var result = await response.json();
                if (request.signal.aborted) return;
                tripEditOptions = result.edit_options || {};
                var previousDate = "";
                var rows = document.createDocumentFragment();
                var selected, trigger;
                result.trips.forEach(function (trip) {
                    var date = trip.time.slice(0, 5);
                    if (date !== previousDate) {
                        var dateLabel = document.createElement("li");
                        dateLabel.className = "gd-trip-date";
                        dateLabel.setAttribute("role", "presentation");
                        dateLabel.textContent = date;
                        rows.append(dateLabel);
                        previousDate = date;
                    }
                    var row = tripHistoryRow(trip);
                    rows.append(row);
                    if (selectedId === trip.id && trip.edit_url) {
                        selected = trip;
                        trigger = row.querySelector("button");
                    }
                });
                tripHistoryList.replaceChildren(rows);
                tripHistoryMessage.textContent = result.trips.length ? "" : "Рейсов в текущей смене пока нет.";
                if (selected) openTripCorrection(selected, true, trigger);
                else if (selectedId) tripHistoryMessage.textContent = "Этот рейс уже недоступен для исправления.";
            } catch (error) {
                if (!request.signal.aborted) tripHistoryMessage.textContent = "Не удалось загрузить рейсы. Закройте список и откройте его снова.";
            } finally {
                if (tripHistoryRequest === request) tripHistoryRequest = null;
            }
        }

        if (cancelTripForm) {
            cancelTripForm.addEventListener("input", function () {
                cancelTripForm.setAttribute("data-dirty", "");
            });
            cancelTripToggle.addEventListener("click", function () {
                if (tripHistory.hidden && cancelTripForm.hidden) {
                    if (tripHistoryUrl) openTripHistory();
                } else {
                    closeCancelTripForm();
                }
            });
            cancelTripBack.addEventListener("click", function () {
                if (cancelTripForm.hasAttribute("data-stale")) {
                    closeCancelTripForm();
                    openTripHistory();
                    cancelTripToggle.focus();
                    return;
                }
                resetTripConfirmation();
                tripHistory.hidden = false;
                (tripCorrectionTrigger || cancelTripToggle).focus();
            });
            cancelTripForm.addEventListener("submit", async function (event) {
                event.preventDefault();
                var url = cancelTripForm.getAttribute("action");
                var submit = cancelTripForm.querySelector('button[type="submit"]');
                if (!url || submit.disabled) return;
                var correctionVersion = tripCorrectionVersion;
                var editing = cancelTripForm.hasAttribute("data-editing");
                var reason = cancelTripForm.elements.reason;
                if (!reason.value.trim()) {
                    cancelTripMessage.textContent = "Укажите причину.";
                    reason.focus();
                    return;
                }
                var formData = new FormData(cancelTripForm);
                submit.disabled = true;
                cancelTripMessage.textContent = editing ? "Сохраняю изменения…" : "Удаляю рейс из учёта…";
                try {
                    var response = await fetch(url, {
                        method: "POST",
                        credentials: "same-origin",
                        headers: {"Accept": "application/json"},
                        body: formData
                    });
                    var result = await response.json().catch(function () { return {}; });
                    if (!response.ok || !result.ok) {
                        if (response.status === 409 && correctionVersion === tripCorrectionVersion) {
                            cancelTripForm.setAttribute("data-stale", "");
                        }
                        throw new Error(result.error || "Не удалось изменить рейс. Откройте карточку снова.");
                    }
                    if (correctionVersion === tripCorrectionVersion) closeEquipmentCard();
                } catch (error) {
                    if (correctionVersion === tripCorrectionVersion) {
                        cancelTripMessage.textContent = error.message || "Не удалось изменить рейс.";
                    }
                } finally {
                    if (correctionVersion === tripCorrectionVersion) submit.disabled = false;
                }
            });
        }

        function appendDetailOption(parent, value, label, selected) {
            var option = document.createElement("option");
            option.value = String(value);
            option.textContent = label;
            if (selected) option.selected = true;
            parent.appendChild(option);
        }

        function renderManualTripSettings(manual, source) {
            var destinations = source.destinations || [];
            var rockTypes = manual.rock_types || [];
            if (detailManualTripDump) {
                detailManualTripDump.innerHTML = "";
                if (detailManualTripExcavator && !destinations.length) {
                    appendDetailOption(detailManualTripDump, "", "Выберите точку разгрузки", true);
                }
                var known = {};
                destinations.forEach(function (row, index) {
                    known[String(row.dump_point_id)] = true;
                    var distance = row.transport_distance_km ? " · " + String(row.transport_distance_km).replace(".", ",") + " км" : "";
                    appendDetailOption(detailManualTripDump, row.dump_point_id, row.name + distance, index === 0);
                });
                var others = (manual.dump_points || []).filter(function (point) { return !known[String(point.id)]; });
                if (others.length) {
                    var group = document.createElement("optgroup");
                    group.label = destinations.length ? "Другие точки" : "Точки разгрузки";
                    others.forEach(function (point) { appendDetailOption(group, point.id, point.name, false); });
                    detailManualTripDump.appendChild(group);
                }
            }
            if (detailManualTripRock) {
                detailManualTripRock.innerHTML = "";
                if (detailManualTripExcavator && !rockTypes.some(function (rock) {
                    return String(source.rock_type_id || "") === String(rock.id);
                })) {
                    appendDetailOption(detailManualTripRock, "", "Выберите породу", true);
                }
                rockTypes.forEach(function (rock) {
                    appendDetailOption(detailManualTripRock, rock.id, rock.name, String(source.rock_type_id || "") === String(rock.id));
                });
            }
        }

        function renderDetailManualTrip(manual) {
            if (!detailManualTrip) return;
            closeDetailManualTripForm();
            if (detailManualTripToggle) detailManualTripToggle.hidden = true;
            if (!manual) {
                if (detailManualTripHint) detailManualTripHint.textContent = "";
                if (detailManualTripBlocked) detailManualTripBlocked.hidden = true;
                if (detailManualTripForm) detailManualTripForm.removeAttribute("action");
                detailManualTrip.hidden = !cancelTripToggle || cancelTripToggle.hidden;
                return;
            }
            detailManualTrip.hidden = false;
            if (detailManualTripHint) {
                detailManualTripHint.textContent = detailManualTripExcavator
                    ? ""
                    : manual.excavator_label ? "На экскаватор " + manual.excavator_label + " от имени водителя открытой смены." : "";
            }
            var blocked = manual.blocked_reason || "";
            if (!blocked && (dispatcherRoleIsReadonly() || !dispatcherShiftIsOpen())) {
                blocked = "Нужна открытая смена диспетчера.";
            }
            if (detailManualTripBlocked) {
                detailManualTripBlocked.textContent = blocked;
                detailManualTripBlocked.hidden = !blocked;
            }
            if (detailManualTripForm) {
                if (detailManualTripToggle) {
                    detailManualTripToggle.hidden = !manual.url || (!cancelTripToggle && !!blocked);
                    if (cancelTripToggle) {
                        detailManualTripToggle.setAttribute("aria-disabled", blocked ? "true" : "false");
                    }
                }
                if (manual.url) detailManualTripForm.setAttribute("action", manual.url);
                else detailManualTripForm.removeAttribute("action");
                var excavatorInput = detailManualTripForm.querySelector("[name=excavator_id]");
                if (excavatorInput && !detailManualTripExcavator) excavatorInput.value = manual.excavator_id || "";
                var countInput = detailManualTripForm.querySelector("[name=trips_count]");
                if (countInput) {
                    countInput.max = String(manual.max_count || 10);
                    countInput.value = "1";
                }
            }
            if (detailManualTripExcavator) {
                var options = manual.excavators || [];
                detailManualTripExcavator.replaceChildren();
                appendDetailOption(detailManualTripExcavator, "", "Выберите экскаватор", true);
                options.forEach(function (item) {
                    appendDetailOption(detailManualTripExcavator, item.id, item.label, String(item.id) === String(manual.excavator_id));
                });
                function selectSource() {
                    var selected = options.find(function (item) {
                        return String(item.id) === detailManualTripExcavator.value;
                    });
                    renderManualTripSettings(manual, selected || {});
                }
                detailManualTripExcavator.onchange = selectSource;
                selectSource();
            } else {
                renderManualTripSettings(manual, manual);
            }
        }

        function renderDetailTruckChips(container, numbers, tiles) {
            if (!container) return;
            container.innerHTML = "";
            (numbers || []).forEach(function (number) {
                var tile = tiles && tiles.get(String(number));
                var chip = document.createElement(tile ? "button" : "span");
                if (tile) {
                    chip.type = "button";
                    chip.setAttribute("aria-label", "Открыть самосвал № " + number);
                    chip.onclick = function () {
                        if (!openEquipmentCard(tile.dataset.equipmentCardId, tile)) return;
                        detailLayer.querySelector(".mm-equipment-detail-panel").scrollTop = 0;
                        detailLayer.querySelector("button[data-gd-detail-close]").focus({preventScroll: true});
                    };
                }
                chip.textContent = String(number);
                container.appendChild(chip);
            });
        }

        function renderDetailTrucks(data) {
            if (!detailTrucks) return;
            var report = data.shift_report || {};
            var current = Array.isArray(report.current_trucks) ? report.current_trucks : [];
            var removed = Array.isArray(report.removed_trucks) ? report.removed_trucks : [];
            var tiles = new Map();
            if (data.category === "complex" && report.excavator_shift) {
                // Включая свёрнутые под «+N» плитки. У сторонних машин нет номера и ключа карточки.
                var source = document.querySelector('.dispatcher-complex-card[data-equipment-card-id="' +
                    CSS.escape(detailLayer.dataset.gdActiveCardId) + '"]');
                if (source) source.querySelectorAll("[data-truck-tile][data-equipment-card-id]").forEach(function (tile) {
                    if (tile.dataset.equipmentName) tiles.set(tile.dataset.equipmentName, tile);
                });
                if (options.embeddedReadOnly === true) current = Array.from(tiles.keys());
                else current = Array.from(new Set(current.map(String).concat(Array.from(tiles.keys()))));
            }
            if (data.category !== "complex" || (!current.length && !removed.length)) {
                detailTrucks.hidden = true;
                return;
            }
            renderDetailTruckChips(detailTrucksList, current, tiles);
            if (!current.length && detailTrucksList) {
                var empty = document.createElement("em");
                empty.textContent = "самосвалы не назначены";
                detailTrucksList.appendChild(empty);
            }
            renderDetailTruckChips(detailTrucksRemoved, removed);
            if (detailTrucksRemoved) {
                detailTrucksRemoved.hidden = !removed.length;
                if (removed.length) {
                    var note = document.createElement("em");
                    note.textContent = "выведены за смену";
                    detailTrucksRemoved.insertBefore(note, detailTrucksRemoved.firstChild);
                }
            }
            if (detailTrucksCount) {
                detailTrucksCount.textContent = current.length
                    ? current.length + " " + (current.length === 1 ? "машина" : current.length < 5 ? "машины" : "машин")
                    : "";
            }
            detailTrucks.hidden = false;
        }

        function renderDetailDowntime(data) {
            var downtime = data || {};
            if (!detailDowntime || !downtime.active) {
                if (detailDowntime) detailDowntime.hidden = true;
                if (detailLayer) delete detailLayer.dataset.gdDowntimeEventId;
                return;
            }
            if (detailLayer) detailLayer.dataset.gdDowntimeEventId = String(downtime.event_id || "");
            if (detailDowntimeReason) detailDowntimeReason.textContent = downtime.reason || "Простой";
            if (detailDowntimeStarted) {
                detailDowntimeStarted.textContent = downtime.started_at_label
                    ? "С начала: " + downtime.started_at_label
                    : "";
            }
            if (detailDowntimeTimer) {
                detailDowntimeTimer.dataset.startedAt = downtime.started_at || "";
                detailDowntimeTimer.textContent = downtime.elapsed_label || "00:00:00";
            }
            if (detailDowntimeResult) detailDowntimeResult.textContent = "";
            if (detailDowntimeClose) {
                detailDowntimeClose.disabled = dispatcherRoleIsReadonly() || !dispatcherShiftIsOpen();
                detailDowntimeClose.textContent = "Завершить простой";
            }
            detailDowntime.hidden = false;
            updateDispatcherDowntimeTimers();
        }

        function dispatcherDowntimeCloseUrl(eventId) {
            var template = String(runtimeConfig.dispatcherDowntimeCloseUrlTemplate || "");
            if (!/^\d+$/.test(String(eventId || "")) || !template) return "";
            var path = template.replace(/0\/close\/$/, String(eventId) + "/close/");
            return path === template ? "" : path;
        }

        function dispatcherDowntimeCloseError(error) {
            if (error && error.status === 401) return "Сессия завершена. Войдите в систему снова.";
            if (error && error.status === 403) return "Нет доступа к завершению простоя.";
            if (error && error.code === "dispatcher_shift_required") return "Смена горного диспетчера закрыта.";
            if (error && error.code === "inactive_role") return "Роль неактивна — доступен только просмотр.";
            if (error && error.status === 409) return "Состояние техники уже изменилось. Карточка будет обновлена.";
            if (error && error.status === 404) return "Этот простой больше не найден.";
            return "Не удалось завершить простой. Проверьте связь и повторите действие.";
        }

        function closeDetailDowntime() {
            if (!detailLayer || !detailDowntimeClose || detailDowntimeClose.disabled) return;
            var requestToken = detailRequestToken;
            var eventId = detailLayer.dataset.gdDowntimeEventId || "";
            var url = dispatcherDowntimeCloseUrl(eventId);
            var requestedVersion = Number(detailLayer.dataset.gdRequestedVersion || -1);
            if (!url || requestedVersion < 0) {
                if (detailDowntimeResult) detailDowntimeResult.textContent = "Карточка устарела. Откройте её снова.";
                return;
            }
            detailDowntimeClose.disabled = true;
            detailDowntimeClose.textContent = "Завершаю…";
            if (detailDowntimeResult) detailDowntimeResult.textContent = "";
            fetch(url, {
                method: "POST",
                credentials: "same-origin",
                cache: "no-store",
                headers: {
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "X-CSRFToken": getCsrfToken(),
                    "X-Requested-With": "XMLHttpRequest"
                },
                body: JSON.stringify({state_version: requestedVersion})
            }).then(function (response) {
                return response.json().catch(function () { return {}; }).then(function (payload) {
                    if (!response.ok || !payload.ok) {
                        var requestError = new Error("downtime_close_failed");
                        requestError.status = response.status;
                        requestError.code = payload.error || "";
                        throw requestError;
                    }
                    return payload;
                });
            }).then(function () {
                if (window.AppRealtime && typeof window.AppRealtime.wake === "function") {
                    window.AppRealtime.wake("dispatcher_downtime_closed");
                }
                if (requestToken !== detailRequestToken) return;
                if (detailDowntimeResult) detailDowntimeResult.textContent = "Простой завершён. Обновляем пульт…";
                detailDowntimeClose.textContent = "Простой завершён";
                window.setTimeout(function () {
                    if (requestToken === detailRequestToken) closeEquipmentCard();
                }, 500);
            }).catch(function (error) {
                if (error && error.status === 409 && window.AppRealtime && typeof window.AppRealtime.wake === "function") {
                    window.AppRealtime.wake("dispatcher_downtime_stale");
                }
                if (requestToken !== detailRequestToken) return;
                if (detailDowntimeResult) detailDowntimeResult.textContent = dispatcherDowntimeCloseError(error);
                detailDowntimeClose.disabled = dispatcherRoleIsReadonly() || !dispatcherShiftIsOpen();
                detailDowntimeClose.textContent = "Завершить простой";
            });
        }

        function requestDetailDowntimeClose() {
            if (!detailLayer || !detailDowntimeClose || detailDowntimeClose.disabled) return;
            var card = equipmentCards[String(detailLayer.dataset.gdActiveCardId || "")] || {};
            var downtime = card.downtime || {};
            var equipmentLabel = card.label || "техника";
            var duration = detailDowntimeTimer ? detailDowntimeTimer.textContent : downtime.elapsed_label;
            var message = "Завершить простой " + equipmentLabel + " «" + (downtime.reason || "Простой") + "»? Длительность " + (duration || "00:00:00") + " будет зафиксирована в отчёте.";
            if (typeof window.openAppConfirmDialog !== "function") {
                if (detailDowntimeResult) detailDowntimeResult.textContent = "Подтверждение недоступно. Обновите страницу.";
                return;
            }
            var requestToken = detailRequestToken;
            window.openAppConfirmDialog(message, function () {
                if (requestToken === detailRequestToken) closeDetailDowntime();
            }, 0, "Завершить", {
                confirmTitle: "Завершить простой?",
                confirmDescription: message
            });
        }

        function renderBucketCancellation(card) {
            if (!detailBucket) return;
            var bucket = card.free_bucket;
            detailBucket.hidden = !bucket || !bucket.cancel_url || dispatcherRoleIsReadonly() || !dispatcherShiftIsOpen();
            if (detailBucket.hidden) return;
            var button = detailBucket.querySelector("[data-gd-bucket-cancel]");
            var result = detailBucket.querySelector("[data-gd-bucket-result]");
            var token = detailRequestToken;
            detailBucket.querySelector("[data-gd-bucket-target]").textContent = bucket.destination;
            result.textContent = "";
            button.disabled = false;
            button.onclick = function () {
                if (button.disabled || token !== detailRequestToken) return;
                var message = "Снять самосвал №" + card.label + " со свободного ковша у " + bucket.destination +
                    "? Основное назначение и начатые рейсы сохранятся.";
                if (typeof global.openAppConfirmDialog !== "function") {
                    result.textContent = "Подтверждение недоступно. Откройте карточку заново.";
                    return;
                }
                global.openAppConfirmDialog(message, async function () {
                    if (button.disabled || token !== detailRequestToken) return;
                    button.disabled = true;
                    result.textContent = "Отменяем…";
                    var controller = new AbortController();
                    var timeout = global.setTimeout(function () { controller.abort(); }, 12000);
                    try {
                        var response = await fetch(bucket.cancel_url, {
                            signal: controller.signal,
                            method: "POST", credentials: "same-origin", cache: "no-store",
                            headers: {"Accept": "application/json", "X-CSRFToken": getCsrfToken(),
                                      "X-Requested-With": "XMLHttpRequest"}
                        });
                        var payload = await response.json();
                        if (token !== detailRequestToken) return;
                        if (response.ok && payload.ok) {
                            closeEquipmentCard();
                        } else {
                            result.textContent = payload.error || detailErrorMessage(response.status);
                        }
                    } catch (error) {
                        if (token === detailRequestToken) {
                            result.textContent = "Нет подтверждения. Проверьте связь и откройте карточку снова.";
                        }
                    } finally {
                        global.clearTimeout(timeout);
                        if (global.AppRealtime && typeof global.AppRealtime.wake === "function") {
                            global.AppRealtime.wake("dispatcher_bucket_cancel");
                        }
                    }
                }, 0, "Снять с ковша", {confirmTitle: "Отменить свободный ковш?", confirmDescription: message});
            };
        }

        function renderEquipmentCard(cardId, data) {
            if (!data || !detailLayer) return false;
            detailLayer.dataset.gdActiveCardId = String(cardId || "");
            detailLayer.removeAttribute("aria-busy");
            setDetailLoadState("", false);
            renderDetailGarageIcon(cardId, data);
            renderBucketCancellation(data);
            if (detailType) detailType.textContent = data.type || "";
            if (detailTitle) detailTitle.textContent = data.label || "";
            if (detailStatus) detailStatus.textContent = data.status_label || "";
            if (detailZone) detailZone.textContent = data.zone || "";
            if (detailEmployee) {
                var employee = data.employee || {};
                detailEmployee.hidden = false;
                if (detailEmployeePresence) detailEmployeePresence.textContent = employee.presence_label || "Сотрудник не назначен";
                if (detailEmployeeName) detailEmployeeName.textContent = employee.name || "Сотрудник не назначен";
                window.renderNewcomer?.(detailEmployeeName?.parentElement, employee.newcomer);
                if (detailEmployeePhone) {
                    detailEmployeePhone.textContent = employee.phone || "телефон не указан";
                    if (employee.phone) {
                        detailEmployeePhone.href = "tel:" + employee.phone.replace(/[^\d+]/g, "");
                        detailEmployeePhone.removeAttribute("aria-disabled");
                    } else {
                        detailEmployeePhone.removeAttribute("href");
                        detailEmployeePhone.setAttribute("aria-disabled", "true");
                    }
                }
                if (detailEmployeeImg && detailEmployeeInitials) {
                    if (employee.photo) {
                        detailEmployeeImg.src = employee.photo;
                        detailEmployeeImg.hidden = false;
                        detailEmployeeInitials.hidden = true;
                    } else {
                        detailEmployeeImg.removeAttribute("src");
                        detailEmployeeImg.hidden = true;
                        detailEmployeeInitials.textContent = employee.initials || "--";
                        detailEmployeeInitials.hidden = false;
                    }
                }
            }
            if (detailCrewTitle) {
                detailCrewTitle.textContent = (data.shift && data.shift.is_truck) || data.type === "Самосвал" ? "Водитель" : "Машинист";
            }
            renderDetailShift(data.shift || null, data.employee || null);
            renderDetailPlan(data.plan || null);
            renderTripHistoryControl(data.trip_history_url);
            renderDetailManualTrip(data.manual_trip || null);
            window.setTimeout(syncDetailScrollHint, 0);
            renderDetailDowntime(data.downtime || null);
            detailSettingsRuntime.render(data.settings || null);
            renderDetailTrucks(data);
            if (detailMeta) {
                var metaParts = [];
                DETAIL_META_LABELS.forEach(function (label) {
                    (data.details || []).forEach(function (row) {
                        if (!row || row.label !== label || !row.value) return;
                        if (label === "Гаражный N" && String(row.value) === String(data.label || "")) return;
                        metaParts.push(label === "ГП, т" ? "ГП " + row.value + " т"
                            : label === "Кузов/ковш, м3" ? (data.type === "Самосвал" ? "кузов " : "ковш ") + row.value + " м³"
                            : label === "Гаражный N" ? "гаражный № " + row.value
                            : String(row.value));
                    });
                });
                detailMeta.textContent = metaParts.join(" · ");
            }
            if (detailList) {
                detailList.innerHTML = "";
                (data.details || []).forEach(function (row) {
                    if (!row || !row.value) return;
                    if (DETAIL_META_LABELS.indexOf(row.label) >= 0) return;
                    if (data.shift && DETAIL_SHIFT_LABELS.indexOf(row.label) >= 0) return;
                    if (data.category === "complex" && row.label === "В составе") return;
                    if (detailPlanBox && !detailPlanBox.hidden && DETAIL_PLAN_LABELS.indexOf(row.label) >= 0) return;
                    if (data.downtime && data.downtime.active && ["Простой", "С начала"].indexOf(row.label) >= 0) return;
                    var term = document.createElement("dt");
                    var value = document.createElement("dd");
                    term.textContent = row.label || "";
                    value.textContent = row.value || "";
                    detailList.appendChild(term);
                    detailList.appendChild(value);
                });
            }
            renderDetailShiftReport(data.shift_report || {}, data.plan);
            detailLayer.hidden = false;
            return true;
        }

        function dispatcherDetailUrl(trigger, boardVersion) {
            if (!trigger || !runtimeConfig.dispatcherDetailUrlTemplate) return "";
            var equipmentId = String(trigger.dataset.equipmentId || "");
            if (!/^\d+$/.test(equipmentId)) return "";
            var category = trigger.dataset.dispatcherDrag === "complex" ? "complex" : "equipment";
            var template = String(runtimeConfig.dispatcherDetailUrlTemplate || "");
            var path = template.replace(/equipment\/0\/$/, category + "/" + equipmentId + "/");
            if (path === template) return "";
            return path + "?state_version=" + encodeURIComponent(String(boardVersion));
        }

        function detailErrorMessage(status) {
            if (status === 401) return "Сессия завершена. Войдите в систему снова.";
            if (status === 403 || status === 404) return "Карточка недоступна.";
            if (status === 409) return "Данные изменились — закройте карточку и откройте её снова.";
            return "Нет связи с сервером.";
        }

        function openEquipmentCard(cardId, trigger) {
            if (!detailLayer) return false;
            var cardKey = String(cardId || "");
            if (options.embeddedReadOnly === true && dispatcherRoleIsReadonly()) {
                if (!Object.prototype.hasOwnProperty.call(equipmentCards, cardKey)) return false;
                resetDetailContent();
                return renderEquipmentCard(cardKey, equipmentCards[cardKey]);
            }
            trigger = trigger || document.querySelector(
                "[data-equipment-card-id='" + CSS.escape(cardKey) + "'][data-equipment-id]"
            );
            var boardVersion = currentDispatcherBoardVersion();
            var url = dispatcherDetailUrl(trigger, boardVersion);
            if (!url) return false;

            detailRequestToken += 1;
            var requestToken = detailRequestToken;
            if (detailRequestController) detailRequestController.abort();
            detailRequestController = new AbortController();
            delete equipmentCards[cardKey];
            detailLayer.dataset.gdActiveCardId = cardKey;
            detailLayer.dataset.gdRequestedVersion = String(boardVersion);
            detailLayer.dataset.gdSettingsUrl = url;
            detailLayer.setAttribute("aria-busy", "true");
            resetDetailContent();
            if (detailType) detailType.textContent = trigger.dataset.dispatcherDrag === "complex" ? "Комплекс" : "Техника";
            if (detailTitle) detailTitle.textContent = trigger.dataset.equipmentName || "Карточка";
            if (detailStatus) detailStatus.textContent = "";
            if (detailZone) detailZone.textContent = "";
            renderDetailGarageIcon(cardKey, {
                type: trigger.dataset.dispatcherDrag === "truck" ? "Самосвал" : "Экскаватор",
                status_key: "gray"
            });
            setDetailLoadState("Загружаю свежие данные…", false);
            detailLayer.hidden = false;
            detailRetryAction = function () {
                openEquipmentCard(cardKey, trigger);
            };

            fetch(url, {
                method: "GET",
                credentials: "same-origin",
                cache: "no-store",
                signal: detailRequestController.signal,
                headers: {
                    "Accept": "application/json",
                    "X-Requested-With": "XMLHttpRequest"
                }
            }).then(function (response) {
                if (!response.ok) {
                    var requestError = new Error("detail_request_failed");
                    requestError.status = response.status;
                    throw requestError;
                }
                return response.json();
            }).then(function (payload) {
                var debugState = window.AppRealtime && typeof window.AppRealtime.getDebugState === "function"
                    ? window.AppRealtime.getDebugState()
                    : null;
                var pendingVersion = Number(debugState && debugState.pendingVersion ? debugState.pendingVersion : 0);
                if (
                    requestToken !== detailRequestToken
                    || !payload
                    || payload.contract !== "dispatcher-equipment-detail-v1"
                    || String(payload.card_key || "") !== cardKey
                    || Number(payload.operational_state_version || 0) !== boardVersion
                    || currentDispatcherBoardVersion() !== boardVersion
                    || pendingVersion > boardVersion
                ) {
                    var staleError = new Error("stale_detail");
                    staleError.status = 409;
                    throw staleError;
                }
                equipmentCards[cardKey] = payload.card;
                renderEquipmentCard(cardKey, payload.card);
                if (detailLayer.hasAttribute("data-gd-tablet-equipment-detail") &&
                    payload.card.type === "Самосвал" && !payload.card.shift_report?.truck_shift &&
                    typeof global.FieldLiveActions?.readTruckReport === "function") {
                    global.FieldLiveActions.readTruckReport(Number(trigger.dataset.equipmentId)).then(function (saved) {
                        if (!saved || requestToken !== detailRequestToken || detailLayer.hidden) return;
                        renderDetailShiftReport({truck_shift: saved.report}, saved.plan);
                    }).catch(function () { /* Keep the current workplace card available. */ });
                }
            }).catch(function (error) {
                if (error && error.name === "AbortError") return;
                if (requestToken !== detailRequestToken || detailLayer.hidden) return;
                resetDetailContent();
                detailLayer.removeAttribute("aria-busy");
                var status = Number(error && error.status ? error.status : 0);
                setDetailLoadState(detailErrorMessage(status), status === 0 || status >= 500);
            });
            return true;
        }

        function closeEquipmentCard() {
            if (shiftPanel) shiftPanel.render(null);
            if (truckDialog && truckDialog.open) truckDialog.close();
            closeCancelTripForm();
            detailRequestToken += 1;
            if (detailRequestController) detailRequestController.abort();
            detailRequestController = null;
            detailRetryAction = null;
            if (detailLayer) {
                if (options.embeddedReadOnly === true) {
                    resetDetailContent();
                    [detailTitle, detailZone, detailType, detailStatus, detailIconSlot, detailMetrics,
                        detailTabs, detailDashboard, detailDowntimeReason, detailDowntimeStarted,
                        detailPlanPercent, detailPlanFact].forEach(function (node) {
                        if (node) node.textContent = "";
                    });
                }
                detailLayer.hidden = true;
                detailLayer.removeAttribute("aria-busy");
                delete detailLayer.dataset.gdActiveCardId;
                delete detailLayer.dataset.gdRequestedVersion;
                delete detailLayer.dataset.gdSettingsUrl;
            }
            if (window.AppRealtime && typeof window.AppRealtime.wake === "function") {
                window.AppRealtime.wake("dispatcher_detail_closed");
            }
        }

        if (detailRetry) {
            detailRetry.addEventListener("click", function () {
                if (typeof detailRetryAction === "function") detailRetryAction();
            });
        }
        if (detailDowntimeClose) {
            detailDowntimeClose.addEventListener("click", requestDetailDowntimeClose);
        }
        if (detailServiceCloseToggle) {
            detailServiceCloseToggle.addEventListener("click", openDetailServiceCloseForm);
        }
        if (detailServiceCloseCancel) {
            detailServiceCloseCancel.addEventListener("click", closeDetailServiceCloseForm);
        }
        if (detailManualTripToggle) {
            detailManualTripToggle.addEventListener("click", openDetailManualTripForm);
        }
        if (detailManualTripCancel) {
            detailManualTripCancel.addEventListener("click", function () {
                closeDetailManualTripForm();
                if (cancelTripToggle) detailManualTripToggle.focus();
            });
        }
        if (detailManualTripForm) {
            detailManualTripForm.addEventListener("submit", function (event) {
                event.preventDefault();
                if (!detailManualTripForm.getAttribute("action")) return;
                if (typeof detailManualTripForm.reportValidity === "function" && !detailManualTripForm.reportValidity()) return;
                var card = equipmentCards[String(detailLayer ? detailLayer.dataset.gdActiveCardId || "" : "")] || {};
                var countInput = detailManualTripForm.querySelector("[name=trips_count]");
                var count = parseInt(countInput ? countInput.value : "1", 10) || 1;
                var dumpOption = detailManualTripDump && detailManualTripDump.selectedOptions ? detailManualTripDump.selectedOptions[0] : null;
                var excavatorOption = detailManualTripExcavator && detailManualTripExcavator.selectedOptions[0];
                var route = [excavatorOption && excavatorOption.textContent, dumpOption && dumpOption.textContent]
                    .filter(Boolean).join(" → ");
                var message = "Добавить " + count + " " + (count === 1 ? "рейс" : count < 5 ? "рейса" : "рейсов")
                    + " самосвалу " + (card.label || (detailTitle ? detailTitle.textContent : "")) + " · " + route
                    + "? Рейсы будут записаны как завершённые.";
                if (typeof window.openAppConfirmDialog !== "function") {
                    detailManualTripForm.submit();
                    return;
                }
                window.openAppConfirmDialog(message, function () { detailManualTripForm.submit(); }, 0, "Добавить рейс", {
                    confirmTitle: "Добавить рейс вручную?",
                    confirmDescription: message
                });
            });
        }
        /* Два исхода: «не закрыл сам» — одно нажатие без полей (в журнале это
           значит, что сотрудник не выполнил обязанность); «по согласованию» —
           форма с причиной и показаниями по желанию. Вид уходит в close_kind. */
        function submitDetailServiceClose(kind, title, message) {
            if (!detailServiceClose || !detailServiceClose.getAttribute("action")) return;
            if (detailServiceCloseKind) detailServiceCloseKind.value = kind;
            if (typeof window.openAppConfirmDialog !== "function") {
                detailServiceClose.submit();
                return;
            }
            window.openAppConfirmDialog(message, function () { detailServiceClose.submit(); }, 0, "Закрыть смену", {
                confirmTitle: title,
                confirmDescription: message
            });
        }
        function detailServiceCloseSubject() {
            var card = equipmentCards[String(detailLayer ? detailLayer.dataset.gdActiveCardId || "" : "")] || {};
            var employee = card.employee || {};
            return (employee.name || "сотрудника") + " на " + (card.label || (detailTitle ? detailTitle.textContent : "") || "технике");
        }
        if (detailServiceCloseNeglect) {
            detailServiceCloseNeglect.addEventListener("click", function () {
                if (detailServiceCloseNeglect.disabled) return;
                submitDetailServiceClose(
                    "neglected",
                    "Сотрудник не закрыл смену сам?",
                    "Закрыть смену " + detailServiceCloseSubject() + " как незакрытую сотрудником? Причина и показания не нужны; в журнале будет отмечено, что сотрудник не закрыл смену и не сообщил диспетчеру."
                );
            });
        }
        if (detailServiceClose) {
            detailServiceClose.addEventListener("submit", function (event) {
                event.preventDefault();
                if (!detailServiceClose.getAttribute("action")) return;
                if (typeof detailServiceClose.reportValidity === "function" && !detailServiceClose.reportValidity()) return;
                submitDetailServiceClose(
                    "coordinated",
                    "Закрыть смену по согласованию?",
                    "Закрыть смену " + detailServiceCloseSubject() + " по согласованию с сотрудником? Открытые рейсы уйдут в перенос."
                );
            });
        }

        document.querySelectorAll("[data-gd-detail-close]").forEach(function (node) {
            node.addEventListener("click", closeEquipmentCard);
        });

        document.addEventListener("keydown", function (event) {
            if (event.key === "Escape" && !(truckDialog && truckDialog.open) &&
                !(shiftPanel && shiftPanel.dialog.open)) closeEquipmentCard();
        });


        return {
            getCards: function () {
                return equipmentCards;
            },
            setCards: function (freshCards) {
                if (!equipmentCardsNode) return;
                equipmentCardsNode.textContent = JSON.stringify(freshCards);
                try {
                    equipmentCards = JSON.parse(equipmentCardsNode.textContent || "{}");
                } catch (error) {
                    equipmentCards = {};
                }
            },
            getLayer: function () {
                return detailLayer;
            },
            openEquipmentCard: openEquipmentCard,
            equipmentStateClass: dispatcherEquipmentStateClass,
            equipmentStateLabel: dispatcherEquipmentStateLabel,
            neutralEquipmentIcon: dispatcherNeutralEquipmentIcon,
            setNodeEquipmentState: setDispatcherNodeEquipmentState
        };
    }

    global.createDispatcherDetail = createDispatcherDetail;
})(window, document);
