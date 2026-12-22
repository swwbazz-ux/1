(function (install) {
    var script = document.currentScript;
    if (script && script.dataset.eoStage === "true") script.installWorkModule = install;
    else install();
})(function () {
var staticPrefix = document.querySelector("[data-eo-shell]").dataset.eoStaticPrefix;
var compactExcavatorNotice = window.ExcavatorWorkFeedback.compactExcavatorNotice;
var showExcavatorNotice = window.ExcavatorWorkFeedback.showExcavatorNotice;
var playExcavatorSound = window.ExcavatorWorkFeedback.playExcavatorSound;
var playExcavatorVoice = window.ExcavatorWorkFeedback.playExcavatorVoice;
var playExcavatorEquipmentVoice = window.ExcavatorWorkFeedback.playExcavatorEquipmentVoice;
var refreshExcavatorWorkFromServer = window.ExcavatorWorkRuntime.refreshExcavatorWorkFromServer;
var invalidateExcavatorWorkRefresh = window.ExcavatorWorkRuntime.invalidateExcavatorWorkRefresh;
var bindExcavatorTransferCountdowns = window.ExcavatorWorkRuntime.bindExcavatorTransferCountdowns;
var excavatorInstallDeviceId = window.ExcavatorWorkRuntime.excavatorInstallDeviceId;
var newExcavatorFieldId = window.ExcavatorWorkRuntime.newExcavatorFieldId;
var renderExcavatorOfflineStatus = window.ExcavatorWorkRuntime.renderExcavatorOfflineStatus;
var hasFreshExcavatorFieldEvents = window.ExcavatorWorkRuntime.hasFreshExcavatorFieldEvents;
var ensureExcavatorFieldOutbox = window.ExcavatorWorkRuntime.ensureExcavatorFieldOutbox;
var previousState = window.initExcavatorWorkShell && window.initExcavatorWorkShell.bindingState
    ? window.initExcavatorWorkShell.bindingState() : {};
var lastBoundShift = previousState.lastBoundShift || "";
var confirmedFaceOnPage = previousState.confirmedFaceOnPage || null;

window.initExcavatorWorkShell = function (drafts) {
    var shell = document.querySelector("[data-eo-shell]");
    if (!shell) return;
    bindExcavatorTransferCountdowns(shell);
    if (shell.dataset.eoInitialized === "1" || shell.dataset.eoInitializing === "1") return;
    var fieldOutbox = ensureExcavatorFieldOutbox(shell);
    var ledgerKey = window.eoExcavatorFieldOutboxKey;
    if (fieldOutbox && window.createExcavatorLocalShiftLedger && window.eoExcavatorLedgerKey !== ledgerKey) {
        window.eoExcavatorLedgerKey = ledgerKey;
        window.eoExcavatorLocalShiftLedger = window.createExcavatorLocalShiftLedger({
            indexedDB: window.indexedDB,
            localStorage: window.localStorage,
            accessId: shell.dataset.eoAccessId,
            actorId: shell.dataset.eoEmployeeId,
            roleCode: "excavator_operator",
            deviceId: excavatorInstallDeviceId(),
            outbox: fieldOutbox,
            onDeliveryReady: function () { if (navigator.onLine !== false) fieldOutbox.flush().catch(function () {}); },
            onChange: function () {
                var currentShell = document.querySelector("[data-eo-shell]");
                if (currentShell) currentShell.dispatchEvent(new Event("excavator-local-shift-changed"));
            }
        });
    }
    var ledger = fieldOutbox && window.eoExcavatorLedgerKey === ledgerKey ? window.eoExcavatorLocalShiftLedger : null;
    shell.dataset.eoInitializing = "1";
    var projectionNode = shell.querySelector("#eo-offline-shift-projection");
    var projection = projectionNode ? JSON.parse(projectionNode.textContent) : null;
    var prepare = ledger ? ledger.ensureImportedServerShift({
        id: Number(shell.dataset.eoServerShiftId || 0),
        equipment_id: Number(shell.dataset.eoCurrentExcavatorId || 0),
        opened_at: shell.dataset.eoShiftOpenedAt || "",
        authoritative: shell.dataset.eoAuthoritativeShift === "true",
        version: projection && projection.version,
        closed_shift_id: projection && projection.shift_id,
        closed_at: projection && projection.closed_at,
        observed_at: shell.dataset.eoServerNow || ""
    }).then(function () { return ledger.workContext(); }).catch(function () {
        renderExcavatorOfflineStatus({storage_failed: true, total: 0});
        ledger = null;
        return null;
    }) : Promise.resolve(null);
    return prepare.then(function (context) {
        if (shell.isConnected) {
            bindExcavatorWorkShell(shell, fieldOutbox, ledger, context, drafts);
            if (ledger) ledger.recoverDelivery().catch(function () {});
        }
    });
};

window.initExcavatorWorkShell.bindingState = function () {
    return {lastBoundShift: lastBoundShift, confirmedFaceOnPage: confirmedFaceOnPage};
};

function bindExcavatorWorkShell(shell, fieldOutbox, ledger, restoredFaceContext, drafts) {
    shell.dataset.eoInitialized = "1";

    var screens = shell.querySelectorAll("[data-eo-screen]");
    var tabs = shell.querySelectorAll("[data-eo-tab]");
    var assignmentInput = shell.querySelector("[data-eo-assignment-input]");
    var dumpInput = shell.querySelector("[data-eo-dump-input]");
    var dumpPointsInput = shell.querySelector("[data-eo-dump-points-input]");
    var transportDistanceInput = shell.querySelector("input[name='transport_distance_km']");
    var downtimeInput = shell.querySelector("[data-eo-downtime-input]");
    var activeDuration = shell.querySelector("[data-eo-active-duration]");
    var downtimeCard = shell.querySelector("[data-eo-active-downtime-id]");
    var downtimeIndicator = shell.querySelector("[data-eo-downtime-indicator]");
    var downtimeReasonButtons = shell.querySelectorAll("[data-eo-downtime-reason-id]");
    var closeEvent = shell.querySelector("[data-eo-close-event]");
    var downtimeActionPending = false;
    var closeEventLabel = closeEvent ? closeEvent.querySelector("[data-mobile-shift-label]") : null;
    var selectedTruck = shell.querySelector("[data-eo-truck-card].is-selected");
    var csrfToken = shell.querySelector("input[name='csrfmiddlewaretoken']") ? shell.querySelector("input[name='csrfmiddlewaretoken']").value : "";
    var settingsUrl = shell.dataset.eoSettingsUrl || "";
    var shiftUrl = shell.dataset.eoShiftUrl || "";
    var truckLoadedUrl = shell.dataset.eoTruckLoadedUrl || "";
    var truckLoadedCancelUrl = shell.dataset.eoTruckLoadedCancelUrl || "";
    var truckGreenIcon = shell.dataset.eoTruckGreenIcon || "";
    var freeBucketController = null;
    var activeQueueDrag = null;
    var shiftButton = shell.querySelector("[data-eo-shift-button]");
    var shiftLabel = shell.querySelector("[data-eo-shift-label]");
    var shiftScreen = shell.querySelector('[data-eo-screen="shift"]');
    var workScreen = shell.querySelector('[data-eo-screen="trucks"]');
    var shiftScroll = shell.querySelector("[data-eo-shift-scroll]");
    var shiftInputs = shell.querySelector("[data-eo-shift-inputs]");
    var shiftFuelInput = shell.querySelector("[data-eo-shift-fuel]");
    var shiftFuelLiters = shell.querySelector("[data-eo-shift-fuel-liters]");
    var shiftHoursInput = shell.querySelector("[data-eo-shift-engine-hours]");
    var shiftFormError = shell.querySelector("[data-eo-shift-form-error]");
    var shiftConfirmationModal = shell.querySelector("[data-eo-reading-confirmation]");
    var shiftConfirmationWarnings = shell.querySelector("[data-eo-reading-confirmation-warnings]");
    var shiftConfirmationBack = shell.querySelector("[data-eo-reading-confirmation-back]");
    var shiftConfirmationAccept = shell.querySelector("[data-eo-reading-confirmation-accept]");
    var faceScreen = shell.querySelector('[data-eo-screen="face"]');
    var faceContent = shell.querySelector("[data-eo-face-settings-available]");
    var faceStartHint = shell.querySelector("[data-eo-face-start-hint]");
    var localShift = ledger && ledger.currentShift();
    var shiftId = localShift ? localShift.local_shift_id : (shell.dataset.nativeShiftId || "");
    var faceStorageKey = "excavator-confirmed-start:" + String(shell.dataset.eoAccessId || "");
    var faceShiftKey = faceStorageKey + ":" + shiftId;
    var firstBindingForShift = lastBoundShift !== faceShiftKey;
    lastBoundShift = faceShiftKey;
    var storedConfirmation = confirmedFaceOnPage;
    try {
        storedConfirmation = JSON.parse(window.localStorage.getItem(faceStorageKey)) || storedConfirmation;
    } catch (error) {
        /* Confirmation still survives fragment updates in this page. */
    }
    var faceConfirmed = !!(storedConfirmation && storedConfirmation.shiftKey === faceShiftKey
        && Number(shell.dataset.eoWorkVersion || 0) >= storedConfirmation.workVersion);
    var syncBadge = shell.querySelector("[data-eo-offline-sync]");
    var syncBadgeHome = shell.querySelector("[data-eo-offline-sync-home]");
    var badgeAnchors = {
        trucks: workScreen && workScreen.querySelector(".eo-operator-role"),
        shift: shiftScreen && shiftScreen.querySelector(".mobile-shift__update-group"),
        face: faceScreen && faceScreen.querySelector(".mobile-shift__update-group")
    };
    var eventsScreen = shell.querySelector('[data-eo-screen="events"]');
    var shiftServerBlocked = !!(
        shiftButton
        && shiftButton.dataset.eoShiftServerBlocked === "true"
        && !(ledger && shell.dataset.eoOfflineStartPrepared === "true")
    );
    var shiftBlockMessage = shiftButton ? shiftButton.dataset.eoShiftBlockMessage || "" : "";
    var shiftHoldMs = 1000;
    var shiftHoldController = null;
    var logoutButton = shell.querySelector("[data-eo-logout-button]");
    var logoutLabel = shell.querySelector("[data-eo-logout-label]");
    var logoutHoldMs = 2000;
    var shiftCloseReviewButton = shell.querySelector("[data-eo-review-shift-close]");
    var shiftOpeningReviewButton = shell.querySelector("[data-eo-review-shift-opening]");
    var shiftCloseReview = null;
    var shiftProjectionNode = shell.querySelector("#eo-offline-shift-projection");
    var shiftProjection = shiftProjectionNode ? JSON.parse(shiftProjectionNode.textContent) : null;
    var serverDowntimeIntervals = shiftProjection && shiftProjection.downtime_intervals || [];
    var localDowntimeRender = 0;

    function saveExcavatorEvent(event) {
        var active = ledger && ledger.currentShift();
        if (!ledger || (!active && event.event_type !== "excavator.shift.opened")) {
            return Promise.reject(new Error("Локальная смена для действия недоступна."));
        }
        var opening = event.event_type === "excavator.shift.opened";
        var localId = opening ? event.event_id : active.local_shift_id;
        var dependencies = event.depends_on || [];
        var previousClose = opening && active && active.status === "closed" ? active.close_event_id : "";
        if (previousClose) dependencies = dependencies.concat(previousClose);
        if (!opening && active.open_event_id && !active.server_shift_id) dependencies = dependencies.concat(active.open_event_id);
        if (!opening && active.context_event_id && event.event_type.endsWith(".loaded")) {
            dependencies = dependencies.concat(active.context_event_id);
        }
        event.depends_on = Array.from(new Set(dependencies));
        event.local_shift_id = localId;
        event.payload = Object.assign({}, event.payload, {local_shift_id: localId});
        if (opening) event.shift_id = null;
        return ledger.recordAndQueue(event).then(function (stored) {
            refreshLocalShiftFact();
            if (event.event_type.endsWith(".loaded")) refreshLocalDowntime();
            return stored;
        });
    }

    function availableFieldEvents() {
        if (!ledger) return fieldOutbox.pending();
        return ledger.pendingEvents().then(function (local) {
            var events = new Map(local.map(function (event) {
                return [event.event_id, Object.assign({sync_state: "pending"}, event)];
            }));
            (window.eoExcavatorTransportEvents || []).forEach(function (event) { events.set(event.event_id, event); });
            return Array.from(events.values());
        });
    }

    function belongsToWorkingShift(event) {
        var active = ledger && ledger.currentShift();
        var localId = event.local_shift_id || (event.payload || {}).local_shift_id;
        if (active && localId) return localId === active.local_shift_id;
        return Boolean(event.shift_id) && String(event.shift_id) === String(shell.dataset.nativeShiftId || "");
    }

    function queueExcavatorFieldEvent(eventType, payload, options) {
        options = options || {};
        if (!fieldOutbox) return Promise.reject(new Error("Локальное сохранение недоступно."));
        var occurredAt = new Date().toISOString();
        return availableFieldEvents().then(function (events) {
            var dependencyTypes = options.dependencyTypes || [];
            var predecessors = events.filter(function (event) {
                return (!dependencyTypes.length || dependencyTypes.indexOf(event.event_type) >= 0)
                    && belongsToWorkingShift(event)
                    && ["conflict", "invalid", "auth_required"].indexOf(event.sync_state) < 0;
            }).sort(function (left, right) { return Number(right.sequence || 0) - Number(left.sequence || 0); });
            var dependencies = Array.isArray(options.dependsOn)
                ? options.dependsOn.slice()
                : (options.noDependency
                    ? []
                    : (predecessors[0] ? [predecessors[0].event_id] : []));
            var deviceId = excavatorInstallDeviceId();
            var eventId = newExcavatorFieldId(options.idPrefix || "excavator-event");
            return saveExcavatorEvent({
                event_id: eventId,
                event_type: eventType,
                format_version: 1,
                actor_id: Number(shell.dataset.eoEmployeeId || 0),
                access_id: Number(shell.dataset.eoAccessId || 0),
                role_code: shell.dataset.eoRoleCode || "excavator_operator",
                device_id: deviceId,
                shift_id: Number(shell.dataset.nativeShiftId || 0),
                equipment_id: Number(shell.dataset.eoCurrentExcavatorId || shell.dataset.eoShiftExcavatorId || 0),
                trip_id: options.tripId || null,
                local_trip_id: options.localTripId || null,
                local_downtime_id: options.localDowntimeIdFromEvent
                    ? eventId
                    : (options.localDowntimeId || null),
                occurred_at: occurredAt,
                depends_on: dependencies,
                payload: payload || {}
            });
        });
    }

    function applyLocalShiftClose() {
        if (ledger && ledger.currentShift() && ledger.currentShift().status === "closed") {
            projectLocalShift();
            activateTab("shift");
            return;
        }
        shell.dataset.eoOfflineShiftClosed = "true";
        if (workScreen) workScreen.dataset.eoWorkAvailable = "false";
        if (eventsScreen) eventsScreen.dataset.eoDowntimeAvailable = "false";
        if (faceContent) faceContent.dataset.eoFaceSettingsAvailable = "false";
        shell.querySelectorAll("[data-eo-truck-card], [data-eo-dump-target], [data-eo-downtime-reason-id], [data-eo-apply-settings]").forEach(function (control) {
            control.disabled = true;
            control.setAttribute("aria-disabled", "true");
        });
        if (shiftButton) {
            shiftButton.disabled = true;
            shiftButton.classList.remove("is-pending");
            shiftButton.classList.add("is-disabled");
            shiftButton.setAttribute("aria-disabled", "true");
        }
        if (shiftLabel) shiftLabel.textContent = "Закрытие сохранено";
        activateTab("shift");
    }
    var truckDetailLayer = document.querySelector("[data-eo-truck-detail]");
    var truckDetailIconSlot = document.querySelector("[data-eo-truck-detail-icon-slot]");
    var truckDetailType = document.querySelector("[data-eo-truck-detail-type]");
    var truckDetailTitle = document.querySelector("[data-eo-truck-detail-title]");
    var truckDetailStatus = document.querySelector("[data-eo-truck-detail-status]");
    var truckDetailZone = document.querySelector("[data-eo-truck-detail-zone]");
    var truckDetailEmployee = document.querySelector("[data-eo-truck-detail-employee]");
    var truckDetailEmployeeImg = document.querySelector("[data-eo-truck-detail-employee-img]");
    var truckDetailEmployeeInitials = document.querySelector("[data-eo-truck-detail-employee-initials]");
    var truckDetailEmployeeName = document.querySelector("[data-eo-truck-detail-employee-name]");
    var truckDetailEmployeePhone = document.querySelector("[data-eo-truck-detail-employee-phone]");
    var truckDetailList = document.querySelector("[data-eo-truck-detail-list]");
    var truckDetailShiftReport = document.querySelector("[data-eo-truck-detail-shift-report]");
    var truckDetailMetrics = document.querySelector("[data-eo-truck-detail-metrics]");
    var truckDetailDashboard = document.querySelector("[data-eo-truck-detail-dashboard]");

    function escapeHtml(value) {
        return String(value == null ? "" : value).replace(/[&<>"']/g, function (char) {
            return {
                "&": "&amp;",
                "<": "&lt;",
                ">": "&gt;",
                '"': "&quot;",
                "'": "&#39;"
            }[char];
        });
    }

    function readTruckDetailCards() {
        var node = document.getElementById("eo-truck-detail-cards-data");
        if (!node) return {};
        try {
            return JSON.parse(node.textContent || "{}") || {};
        } catch (error) {
            return {};
        }
    }

    function closeTruckDetailCard() {
        if (!truckDetailLayer) return;
        truckDetailLayer.hidden = true;
        truckDetailLayer.setAttribute("aria-hidden", "true");
        delete truckDetailLayer.dataset.eoTruckDetailActiveId;
    }

    function normalizeTruckDetailStatus(status) {
        var known = ["green", "yellow", "blue", "orange", "red", "gray"];
        return known.indexOf(status) >= 0 ? status : "gray";
    }

    function renderTruckDetailIcon(data) {
        if (!truckDetailIconSlot) return;
        var status = normalizeTruckDetailStatus(data.status_key);
        truckDetailIconSlot.innerHTML = "";
        var icon = document.createElement("div");
        icon.className = "mm-detail-icon status-" + status;
        icon.style.setProperty("--tile-progress", String(data.percent || 0) + "%");
        icon.innerHTML =
            "<strong>" + escapeHtml(data.number || data.label || "") + "</strong>" +
            '<img src="' + escapeHtml(staticPrefix + (data.icon || "img/equipment/truck-gray.png")) + '" alt="">' +
            "<span>" + escapeHtml(data.status_label || "") + "</span>";
        truckDetailIconSlot.appendChild(icon);
    }

    function renderTruckDetailEmployee(employee) {
        if (!truckDetailEmployee) return;
        employee = employee || {};
        truckDetailEmployee.hidden = false;
        if (truckDetailEmployeeName) truckDetailEmployeeName.textContent = employee.name || "Водитель не назначен";
        if (truckDetailEmployeePhone) {
            truckDetailEmployeePhone.textContent = employee.phone || "телефон не указан";
            if (employee.phone) {
                truckDetailEmployeePhone.href = "tel:" + employee.phone.replace(/[^\d+]/g, "");
                truckDetailEmployeePhone.removeAttribute("aria-disabled");
            } else {
                truckDetailEmployeePhone.removeAttribute("href");
                truckDetailEmployeePhone.setAttribute("aria-disabled", "true");
            }
        }
        if (truckDetailEmployeeImg && truckDetailEmployeeInitials) {
            if (employee.photo) {
                truckDetailEmployeeImg.src = employee.photo;
                truckDetailEmployeeImg.hidden = false;
                truckDetailEmployeeInitials.hidden = true;
            } else {
                truckDetailEmployeeImg.removeAttribute("src");
                truckDetailEmployeeImg.hidden = true;
                truckDetailEmployeeInitials.textContent = employee.initials || "--";
                truckDetailEmployeeInitials.hidden = false;
            }
        }
    }

    function renderTruckDetailRows(rows) {
        if (!truckDetailList) return;
        truckDetailList.innerHTML = "";
        (rows || []).forEach(function (row) {
            if (!row || !row.value) return;
            var term = document.createElement("dt");
            var value = document.createElement("dd");
            term.textContent = row.label || "";
            value.textContent = row.value || "";
            truckDetailList.appendChild(term);
            truckDetailList.appendChild(value);
        });
    }

    function renderTruckDetailReport(report) {
        if (!truckDetailShiftReport || !truckDetailMetrics || !truckDetailDashboard) return;
        var metrics = (report && report.metrics) || [];
        var charts = ((report && report.charts) || []).filter(function (chart) {
            return chart && chart.rows && chart.rows.length;
        });
        truckDetailMetrics.innerHTML = "";
        truckDetailDashboard.innerHTML = "";
        metrics.forEach(function (metric) {
            if (!metric || !metric.value) return;
            var item = document.createElement("div");
            var label = document.createElement("span");
            var value = document.createElement("strong");
            label.textContent = metric.label || "";
            value.textContent = metric.value || "";
            item.appendChild(label);
            item.appendChild(value);
            truckDetailMetrics.appendChild(item);
        });
        charts.slice(0, 2).forEach(function (chart) {
            var card = document.createElement("div");
            card.className = "gd-detail-chart-card gd-detail-chart-bar";
            var title = document.createElement("div");
            title.className = "gd-detail-report-title";
            title.textContent = chart.title || "";
            card.appendChild(title);
            chart.rows.slice(0, 4).forEach(function (row) {
                var line = document.createElement("div");
                line.className = "gd-detail-chart-row accent-" + (row.accent || "green");
                line.style.setProperty("--bar-pct", Math.max(0, Math.min(100, Number(row.percent || 0))) + "%");
                line.innerHTML =
                    "<div class=\"gd-detail-chart-head\"><strong>" + escapeHtml(row.label || row.source || row.target || "") + "</strong><span>" + escapeHtml(row.value || "") + "</span></div>" +
                    "<div class=\"gd-detail-chart-meta\">" + escapeHtml(row.meta || row.target || "") + "</div>" +
                    "<div class=\"gd-detail-chart-bar\"><i></i></div>";
                card.appendChild(line);
            });
            truckDetailDashboard.appendChild(card);
        });
        truckDetailShiftReport.hidden = metrics.length === 0 && charts.length === 0;
    }

    function openTruckDetailCard(cardId) {
        var data = readTruckDetailCards()[String(cardId || "")];
        if (!data || !truckDetailLayer) return false;
        truckDetailLayer.dataset.eoTruckDetailActiveId = String(cardId || "");
        renderTruckDetailIcon(data);
        if (truckDetailType) truckDetailType.textContent = data.type || "Самосвал";
        if (truckDetailTitle) truckDetailTitle.textContent = data.label || data.number || "Самосвал";
        if (truckDetailStatus) truckDetailStatus.textContent = data.status_label || "";
        if (truckDetailZone) truckDetailZone.textContent = data.zone || "";
        renderTruckDetailEmployee(data.employee || {});
        renderTruckDetailRows(data.details || []);
        renderTruckDetailReport(data.shift_report || {});
        truckDetailLayer.hidden = false;
        truckDetailLayer.setAttribute("aria-hidden", "false");
        return true;
    }

    if (truckDetailLayer && truckDetailLayer.dataset.eoTruckDetailBound !== "1") {
        truckDetailLayer.dataset.eoTruckDetailBound = "1";
        truckDetailLayer.querySelectorAll("[data-eo-truck-detail-close]").forEach(function (node) {
            node.addEventListener("click", closeTruckDetailCard);
        });
        document.addEventListener("keydown", function (event) {
            if (event.key === "Escape") closeTruckDetailCard();
        });
    }

    function isInactiveTruck(card) {
        return !!(card && card.dataset.eoTruckInactive === "1");
    }

    function isTruckLoadBlocked(card) {
        return !!(card && card.dataset.eoCanLoad === "0");
    }

    function truckLoadBlockReason(card) {
        return (card && card.dataset.eoLoadBlockReasonLabel) || "Самосвал недоступен для погрузки";
    }

    function canTruckLoad(card) {
        return !!(card && !card.disabled && !card.classList.contains("is-pending") && (
            (!isInactiveTruck(card) && !isTruckLoadBlocked(card))
            || (card.dataset.eoManualAvailable === "1" && card.classList.contains("is-picked-up"))
        ));
    }

    function generateClientActionId(prefix) {
        var randomPart = "";
        if (window.crypto && window.crypto.getRandomValues) {
            var values = new Uint32Array(2);
            window.crypto.getRandomValues(values);
            randomPart = values[0].toString(36) + values[1].toString(36);
        } else {
            randomPart = Math.random().toString(36).slice(2);
        }
        return prefix + "-" + Date.now().toString(36) + "-" + randomPart;
    }

    function isShiftCloseAction() {
        return !!(shiftButton && (shiftButton.dataset.eoShiftAction || "toggle") === "close");
    }

    function resetShiftHold() {
        if (shiftHoldController) shiftHoldController.reset();
    }

    /* Открытие и закрытие смены подтверждаются одинаковым удержанием в одну
       секунду: этого достаточно против случайного касания без задержки работы. */
    function currentShiftHoldMs() {
        return isShiftCloseAction() ? shiftHoldMs : 1000;
    }

    function formatDowntimeDuration(totalSeconds) {
        var seconds = Math.max(0, Math.floor(Number(totalSeconds) || 0));
        var hours = Math.floor(seconds / 3600);
        var minutes = Math.floor((seconds % 3600) / 60);
        var remain = seconds % 60;
        return String(hours).padStart(2, "0") + ":" + String(minutes).padStart(2, "0") + ":" + String(remain).padStart(2, "0");
    }

    function clearDowntimeTimer() {
        if (window.eoDowntimeTimerId) {
            window.clearInterval(window.eoDowntimeTimerId);
            window.eoDowntimeTimerId = null;
        }
    }

    function renderReasonDuration(button, totalSeconds, isActive) {
        if (!button) return;
        var duration = button.querySelector("[data-eo-reason-duration]");
        if (!duration) return;
        var seconds = Math.max(0, Math.floor(Number(totalSeconds) || 0));
        var isVisible = seconds > 0 || !!isActive;
        duration.hidden = !isVisible;
        button.classList.toggle("is-used", isVisible);
        if (isVisible) {
            duration.textContent = formatDowntimeDuration(seconds);
        }
        if (eventsScreen && eventsScreen.dataset.eoDowntimeAvailable === "true") {
            var reasonName = button.dataset.eoReasonName || button.dataset.eoReason || "Причина простоя";
            var actionLabel = isActive ? "Активный простой" : "Начать простой";
            button.setAttribute(
                "aria-label",
                actionLabel + ": " + reasonName + (isVisible ? ". За смену: " + formatDowntimeDuration(seconds) : "")
            );
        }
    }

    function startDowntimeTimer(payload) {
        clearDowntimeTimer();
        payload = payload || {};
        var isActive = !!payload.active;
        var activeReasonId = isActive ? String(payload.reason_id || "") : "";
        var activeCountsTowardsShift = isActive && payload.active_counts_towards_shift !== false;
        var shiftBaseSeconds = Math.max(0, Math.floor(Number(payload.shift_total_seconds) || 0));
        var reasonTotals = payload.reason_totals;
        if (reasonTotals && typeof reasonTotals === "object") {
            downtimeReasonButtons.forEach(function (button) {
                var reasonId = String(button.dataset.eoDowntimeReasonId || "");
                button.dataset.eoReasonSeconds = String(Math.max(0, Math.floor(Number(reasonTotals[reasonId]) || 0)));
            });
        }
        var syncedAtMs = Date.now();
        function tick() {
            var liveSeconds = activeCountsTowardsShift ? Math.max(0, Math.floor((Date.now() - syncedAtMs) / 1000)) : 0;
            var shiftSeconds = shiftBaseSeconds + liveSeconds;
            if (activeDuration) {
                activeDuration.textContent = formatDowntimeDuration(shiftSeconds);
            }
            if (downtimeCard) {
                downtimeCard.dataset.eoShiftDowntimeSeconds = String(shiftSeconds);
                downtimeCard.setAttribute("aria-label", "Простои за смену: " + formatDowntimeDuration(shiftSeconds));
            }
            downtimeReasonButtons.forEach(function (button) {
                var reasonId = String(button.dataset.eoDowntimeReasonId || "");
                var baseSeconds = Math.max(0, Math.floor(Number(button.dataset.eoReasonSeconds) || 0));
                var reasonIsActive = isActive && reasonId === activeReasonId;
                renderReasonDuration(button, baseSeconds + (reasonIsActive ? liveSeconds : 0), reasonIsActive);
            });
        }
        tick();
        if (activeCountsTowardsShift) {
            window.eoDowntimeTimerId = window.setInterval(tick, 1000);
        }
    }

    function setDowntimeStatusClass(statusKey) {
        if (!downtimeCard) return;
        ["status-gray", "status-yellow", "status-green", "status-blue", "status-orange", "status-red"].forEach(function (className) {
            downtimeCard.classList.remove(className);
            if (downtimeIndicator) downtimeIndicator.classList.remove(className);
        });
        var nextClass = "status-" + (statusKey || "yellow");
        downtimeCard.classList.add(nextClass);
        if (downtimeIndicator) downtimeIndicator.classList.add(nextClass);
    }

    function applyActiveDowntime(payload) {
        if (!downtimeCard || !payload || !payload.event_id) return;
        downtimeCard.dataset.eoActiveDowntimeId = payload.event_id;
        downtimeCard.dataset.eoActiveReasonId = String(payload.reason_id || "");
        downtimeCard.dataset.eoActiveStartedAt = payload.started_at || "";
        downtimeCard.dataset.eoActiveElapsedSeconds = String(payload.elapsed_seconds || 0);
        downtimeCard.dataset.eoActiveCountsTowardsShift = payload.active_counts_towards_shift === false ? "false" : "true";
        downtimeCard.dataset.eoDowntimeCalculatedAt = payload.calculated_at || "";
        downtimeCard.dataset.eoDowntimeState = payload.equipment_state_code || "waiting";
        downtimeCard.classList.add("is-active");
        setDowntimeStatusClass(payload.status_key || "yellow");
        startDowntimeTimer(payload);
        downtimeReasonButtons.forEach(function (item) {
            item.classList.toggle("is-selected", String(item.dataset.eoDowntimeReasonId || "") === String(payload.reason_id || ""));
        });
        if (closeEvent) {
            closeEvent.disabled = false;
            closeEvent.classList.remove("is-disabled");
            closeEvent.classList.remove("is-pending");
            closeEvent.removeAttribute("aria-disabled");
            closeEvent.setAttribute("aria-label", "Завершить активный простой");
            if (closeEventLabel) closeEventLabel.textContent = "Завершить простой";
        }
    }

    function clearActiveDowntime(payload) {
        if (downtimeInput) downtimeInput.value = "";
        if (downtimeCard) {
            downtimeCard.dataset.eoActiveDowntimeId = "";
            downtimeCard.dataset.eoActiveReasonId = "";
            downtimeCard.dataset.eoActiveStartedAt = "";
            downtimeCard.dataset.eoActiveElapsedSeconds = "0";
            downtimeCard.dataset.eoActiveCountsTowardsShift = "false";
            downtimeCard.dataset.eoDowntimeCalculatedAt = (payload && payload.calculated_at) || "";
            downtimeCard.dataset.eoDowntimeState = "";
            downtimeCard.classList.remove("is-active");
            setDowntimeStatusClass("gray");
        }
        startDowntimeTimer(payload);
        if (closeEvent) {
            closeEvent.disabled = true;
            closeEvent.classList.add("is-disabled");
            closeEvent.classList.remove("is-pending");
            closeEvent.setAttribute("aria-disabled", "true");
            closeEvent.setAttribute("aria-label", "Завершение недоступно: активного простоя нет");
            if (closeEventLabel) closeEventLabel.textContent = "Завершить простой";
        }
        downtimeReasonButtons.forEach(function (item) {
            item.classList.remove("is-selected");
        });
    }

    function refreshLocalDowntime() {
        var shift = ledger && ledger.currentShift();
        if (!shift || !downtimeCard || typeof ledger.downtimeSummary !== "function") return;
        var basis = shift.server_shift_id && shiftProjection
            && String(shift.server_shift_id) === String(shiftProjection.shift_id || shell.dataset.eoServerShiftId)
            ? serverDowntimeIntervals : [];
        var generation = ++localDowntimeRender;
        return fieldOutbox.pending().catch(function () { return []; }).then(function (events) {
            return ledger.downtimeSummary(basis, null, events);
        }).then(function (summary) {
            if (!shell.isConnected || generation !== localDowntimeRender) return;
            var active = summary.active;
            if (!active) {
                if (!downtimeCard.dataset.eoActiveDowntimeId
                    || downtimeCard.dataset.eoActiveCountsTowardsShift === "true"
                    || shift.status === "closed") clearActiveDowntime(summary);
                return;
            }
            var reason = Array.from(downtimeReasonButtons).find(function (button) {
                return button.dataset.eoDowntimeReasonId === String(active.reason_id);
            });
            var status = reason && reason.className.match(/status-([a-z]+)/);
            applyActiveDowntime(Object.assign(summary, {
                active: true,
                event_id: active.id,
                reason_id: active.reason_id,
                started_at: active.started_at,
                status_key: status ? status[1] : "yellow",
                equipment_state_code: reason ? reason.dataset.eoEquipmentState : "waiting"
            }));
        }).catch(function () {});
    }

    function pickFirstActiveTruck() {
        var firstCard = shell.querySelector('[data-eo-truck-card][data-eo-can-load="1"]:not([data-eo-truck-inactive="1"])');
        if (firstCard) {
            selectTruck(firstCard);
        } else if (assignmentInput) {
            assignmentInput.value = "";
        }
    }

    var excavatorTabPreferenceKey = "excavator-active-tab-v1:" +
        String(shell.dataset.eoAccessId || "anonymous");

    function isKnownExcavatorTab(name) {
        var known = false;
        screens.forEach(function (screen) {
            if (screen.dataset.eoScreen === name) known = true;
        });
        return known;
    }

    function hasOpenShift() {
        var active = ledger && ledger.currentShift();
        return active ? active.status === "open" : !!shiftId && shell.dataset.eoOfflineShiftClosed !== "true";
    }

    function renderLocalShiftReadings(active, open) {
        var readings = active.readings || {};
        [["[data-eo-opening-fuel-percent]", readings.fuel_percent],
            ["[data-eo-opening-fuel-liters]", readings.fuel],
            ["[data-eo-opening-engine-hours]", readings.engine_hours]].forEach(function (item) {
            var node = shiftScreen.querySelector(item[0]);
            if (node && item[1] !== undefined && item[1] !== "") node.textContent = item[1];
        });
        shiftScreen.querySelectorAll("[data-eo-start-reading]").forEach(function (node) { node.hidden = !open; });
        var monitorHint = shiftScreen.querySelector("[data-eo-fuel-monitor-hint]");
        if (monitorHint) monitorHint.hidden = open;
        var stage = shiftScreen.querySelector("[data-eo-readings-stage]");
        if (stage) stage.textContent = open ? "Конец смены" : "Предыдущая смена";
        var status = shiftScreen.querySelector("[data-eo-local-shift-status]");
        if (status && (!open || !shell.dataset.eoServerShiftId)) {
            status.textContent = active.opening_refusal ? "Открытие не подтверждено"
                : open ? "Смена открыта"
                : (active.close_event_id && !active.server_closed ? "Закрытие записано на телефоне" : "Смена закрыта");
        }
    }

    function renderShiftOpeningReview(active, events) {
        if (!shiftOpeningReviewButton) return;
        var canReview = active && active.opening_refusal === "assignment_not_available"
            && shell.dataset.eoMachineOpeningReconciliation === "true"
            && Number(shell.dataset.eoShiftExcavatorId) === Number(active.equipment_id);
        var opening = canReview && (events || []).find(function (event) {
            return event.event_id === active.open_event_id;
        });
        shiftOpeningReviewButton.hidden = !canReview;
        shiftButton.hidden = Boolean(canReview);
        shiftOpeningReviewButton.disabled = !opening || opening.sync_state !== "conflict";
        shiftOpeningReviewButton.textContent = opening && opening.reconcile_excavator_opening === true
            ? "Сверка открытия в очереди" : "Сверить открытие смены";
    }

    function projectLocalShift() {
        var active = ledger && ledger.currentShift();
        if (!active) return;
        var open = active.status === "open";
        var changesShift = shiftId !== active.local_shift_id;
        var serverId = String(active.server_shift_id || "");
        shell.dataset.eoLocalShiftId = active.local_shift_id;
        shell.dataset.nativeShiftId = open ? serverId : "";
        shell.dataset.eoOfflineShiftClosed = String(!open);
        if (open && active.open_event_id) shell.dataset.eoConfirmFaceOnStart = "true";
        if (changesShift) {
            shiftId = active.local_shift_id;
            faceShiftKey = faceStorageKey + ":" + shiftId;
            faceConfirmed = false;
        }
        if (open) {
            shell.dataset.eoCurrentExcavatorId = String(active.equipment_id);
        }
        var state = open ? "open" : "closed";
        var prepared = open || !shiftServerBlocked;
        shiftButton.dataset.eoShiftAction = open ? "close" : "open";
        shiftButton.classList.remove("is-pending");
        shiftButton.classList.toggle("is-disabled", !prepared);
        shiftButton.classList.toggle("mobile-shift__action--danger", open);
        shiftButton.classList.toggle("mobile-shift__action--primary", !open);
        shiftButton.disabled = !prepared;
        shiftButton.setAttribute("aria-disabled", String(!prepared));
        shiftLabel.textContent = open ? "Закрыть смену" : "Начать смену";
        shiftScreen.dataset.eoShiftState = state;
        shiftScreen.dataset.eoOpeningRefusal = active.opening_refusal || "";
        shiftScreen.dataset.mobileShiftState = state;
        renderLocalShiftReadings(active, open);
        renderShiftOpeningReview(active, window.eoExcavatorTransportEvents);
        if (shiftHoursInput && open && active.readings && active.readings.engine_hours) {
            shiftHoursInput.dataset.eoStartEngineHours = active.readings.engine_hours;
        }
        [[workScreen, "eoWorkAvailable"], [faceContent, "eoFaceSettingsAvailable"],
            [eventsScreen, "eoDowntimeAvailable"]].forEach(function (item) {
            if (!item[0]) return;
            item[0].dataset[item[1]] = String(open);
            item[0].classList.toggle("is-shift-inactive", !open);
            item[0].toggleAttribute("aria-disabled", !open);
        });
        if (faceScreen) faceScreen.classList.toggle("is-shift-inactive", !open);
        shell.querySelectorAll("[data-eo-dump-target], [data-eo-downtime-reason-id], [data-eo-free-bucket-open]").forEach(function (control) {
            control.disabled = !open;
            control.setAttribute("aria-disabled", String(!open));
        });
        shell.querySelectorAll("[data-eo-truck-card]").forEach(function (card) {
            card.disabled = !open || card.dataset.eoPreparedDisabled === "1";
            card.setAttribute("aria-disabled", String(card.disabled));
            if (card.dataset.eoPreparedCanLoad !== undefined) {
                card.dataset.eoCanLoad = open ? card.dataset.eoPreparedCanLoad : "0";
                card.dataset.eoManualAvailable = open ? card.dataset.eoPreparedManualAvailable : "0";
                card.draggable = open && card.dataset.eoCanLoad === "1";
            }
        });
        refreshLocalShiftFact();
        refreshLocalDowntime();
        if (settingsApplyButton) settingsApplyButton.dataset.eoSettingsAvailable = String(open);
        setFaceSettingsPending(false);
        updateApplySettingsState();
    }

    function renderDumpCounts(counts, legacyProjection) {
        shell.querySelectorAll("[data-eo-dump-target]").forEach(function (target) {
            var counter = target.querySelector(".eo-dashboard-unload-top small");
            if (!counter) return;
            // Keep the original value for an older cached page without dump_groups.
            if (counter.dataset.serverCount === undefined) counter.dataset.serverCount = counter.textContent;
            var base = legacyProjection ? Number(counter.dataset.serverCount) : 0;
            var value = String(Math.max(0, base + (counts[target.dataset.eoDumpTarget] || 0)));
            if (counter.textContent !== value) counter.textContent = value;
            counter.setAttribute("aria-label", "Рейсов: " + value);
        });
    }

    function refreshLocalShiftFact() {
        var active = ledger && ledger.currentShift();
        var fact = shell.querySelector("[data-eo-local-shift-fact]");
        var meta = shell.querySelector("[data-eo-local-shift-fact-meta]");
        if (!active) return;
        var sameShift = active.server_shift_id && shiftProjection
            && String(active.server_shift_id) === String(shiftProjection.shift_id || shell.dataset.eoServerShiftId);
        var basis = sameShift ? shiftProjection : null;
        var faceSnapshot = appliedExcavatorSettingsSnapshot;
        var face = JSON.parse(faceSnapshot || currentExcavatorSettingsSnapshot());
        return ledger.shiftSummary(basis, active.local_shift_id, face).then(function (summary) {
            if (!shell.isConnected || summary.local_shift_id !== ledger.currentShift()?.local_shift_id) return;
            if (faceSnapshot !== appliedExcavatorSettingsSnapshot) return;
            if (active.status === "open" && summary.dump_counts) {
                renderDumpCounts(summary.dump_counts, basis && !basis.dump_groups);
            }
            if (!fact) return;
            fact.textContent = Number(summary.volume_m3).toLocaleString("ru-RU", {maximumFractionDigits: 2}) + " м³";
            if (meta) meta.textContent = summary.trip_count + " маш." + (
                summary.unknown_volume_trip_count ? " · объём " + summary.unknown_volume_trip_count + " не определён" : ""
            );
            renderLocalShiftPlan(summary, sameShift ? shiftProjection.plan
                : (shiftProjection && active.status === "open" ? shiftProjection.prepared_plan : null));
        });
    }

    function roundHalfEven(value) {
        var lower = Math.floor(value);
        if (Math.abs(value - lower - 0.5) < 1e-9) return lower % 2 === 0 ? lower : lower + 1;
        return Math.round(value);
    }

    function renderLocalShiftPlan(summary, plan) {
        var limit = Number(plan && plan.value || 0);
        if (!plan || !plan.local || limit <= 0) return;
        var missing = (plan.mode === "tonnage" && summary.unknown_tonnage_trip_count)
            || (plan.mode !== "tonnage" && plan.mode !== "trips" && summary.unknown_volume_trip_count);
        var fact = plan.mode === "trips" ? summary.trip_count
            : (plan.mode === "tonnage" ? summary.tonnage : summary.volume_m3);
        var percent = roundHalfEven(roundHalfEven(fact / limit * 1000) / 10);
        var shiftPlan = shell.querySelector("[data-eo-local-shift-plan]");
        if (shiftPlan) shiftPlan.textContent = missing ? "Уточняется" : percent + "%";
        var ring = shell.querySelector("[data-eo-hourly-report-open]");
        if (!ring) return;
        var loop = percent ? ((percent - 1) % 100) + 1 : 0;
        var loops = percent ? Math.floor((percent - 1) / 100) : 0;
        ring.dataset.planStatus = missing ? "incomplete" : plan.status;
        ring.dataset.progressPercent = String(missing ? 0 : percent);
        ring.dataset.progressLoops = String(missing ? 0 : loops);
        ring.dataset.progressPhase = missing || !percent ? "" : (["green", "amber", "cyan"][loops] || "orange");
        ring.style.setProperty("--eo-dashboard-progress", (missing ? 0 : percent) + "%");
        ring.style.setProperty("--eo-dashboard-loop-progress", (missing ? 0 : loop) + "%");
        ring.classList.toggle("is-plan-missing", Boolean(missing));
        ring.classList.toggle("is-progress-overrun", !missing && loops > 0);
        var label = ring.querySelector("[data-eo-plan-ring-label]");
        if (label) label.textContent = missing ? "—" : loop + "%";
        var badge = ring.querySelector("[data-eo-plan-ring-loops]");
        if (badge) {
            badge.hidden = Boolean(missing || !loops);
            badge.textContent = "×" + loops;
        }
        ring.setAttribute("aria-label", "Открыть почасовой отчёт. " + (missing ? "План уточняется" : "Выполнение плана " + percent + "%"));
    }

    function needsFaceConfirmation() {
        return hasOpenShift() && shell.dataset.eoConfirmFaceOnStart === "true" && !faceConfirmed;
    }

    function availableExcavatorTab(name) {
        if (!hasOpenShift()) return "shift";
        if (name === "trucks" && needsFaceConfirmation()) return "face";
        return name;
    }

    function updateShiftStartNavigation() {
        var awaitingConfirmation = needsFaceConfirmation();
        shell.dataset.eoFaceConfirmationPending = String(awaitingConfirmation);
        if (faceStartHint) faceStartHint.hidden = !awaitingConfirmation;
        tabs.forEach(function (tab) {
            if (availableExcavatorTab(tab.dataset.eoTab) !== tab.dataset.eoTab) {
                tab.setAttribute("aria-disabled", "true");
            } else {
                tab.removeAttribute("aria-disabled");
            }
        });
    }

    function recordFaceConfirmation(workVersion) {
        confirmedFaceOnPage = { shiftKey: faceShiftKey, workVersion: Number(workVersion || 0) };
        try {
            window.localStorage.setItem(faceStorageKey, JSON.stringify(confirmedFaceOnPage));
        } catch (error) {
            /* The current page can continue even when storage is disabled. */
        }
    }

    function restoredExcavatorTab(fallback) {
        if (firstBindingForShift && needsFaceConfirmation()) return "face";
        var requested = "";
        try {
            requested = new URL(window.location.href).searchParams.get("tab") || "";
        } catch (error) {
            requested = "";
        }
        if (isKnownExcavatorTab(requested)) return requested;
        try {
            requested = window.localStorage.getItem(excavatorTabPreferenceKey) || "";
        } catch (error) {
            requested = "";
        }
        return isKnownExcavatorTab(requested) ? requested : fallback;
    }

    function rememberExcavatorTab(name) {
        // Keep a deep link in step with navigation across fragment and page reloads.
        var url = new URL(window.location.href);
        if (url.searchParams.has("tab") && url.searchParams.get("tab") !== name) {
            url.searchParams.set("tab", name);
            window.history.replaceState(window.history.state, "", url);
        }
        try {
            window.localStorage.setItem(excavatorTabPreferenceKey, name);
        } catch (error) {
            /* The tab still works when storage is blocked. */
        }
    }

    function activateTab(name) {
        /* Экран с таким именем должен существовать, иначе спрячутся все и
           человек увидит пустоту. Так уже случалось: после настроек забоя код
           переключал на «downtime», а вкладка простоя называется «events». */
        if (!isKnownExcavatorTab(name)) {
            name = "trucks";
        }
        name = availableExcavatorTab(name);
        updateShiftStartNavigation();
        var badgeAnchor = badgeAnchors[name] || syncBadgeHome;
        if (downtimeEdge) downtimeEdge.reset();
        if (syncBadge && syncBadgeHome && badgeAnchor && syncBadge.nextElementSibling !== badgeAnchor) {
            badgeAnchor.before(syncBadge);
        }
        screens.forEach(function (screen) {
            var behindDowntime = screen === workScreen && name === "events" && !needsFaceConfirmation();
            screen.hidden = screen.dataset.eoScreen !== name && !behindDowntime;
        });
        if (workScreen) workScreen.toggleAttribute("inert", name === "events");
        tabs.forEach(function (tab) {
            var isActive = tab.dataset.eoTab === name;
            tab.classList.toggle("is-active", isActive);
            if (isActive) {
                tab.setAttribute("aria-current", "page");
            } else {
                tab.removeAttribute("aria-current");
            }
        });
        shell.dataset.eoActiveTab = name;
        rememberExcavatorTab(name);
        if (downtimeEdge) downtimeEdge.syncNative();
    }

    /* EXCAVATOR_TAB_SETTLE_START */
    var excavatorTabSettleGeneration = 0;
    var excavatorTabSettleFirstFrame = null;
    var excavatorTabSettleSecondFrame = null;

    function clearExcavatorTabSettleFrames() {
        if (excavatorTabSettleFirstFrame !== null) {
            window.cancelAnimationFrame(excavatorTabSettleFirstFrame);
            excavatorTabSettleFirstFrame = null;
        }
        if (excavatorTabSettleSecondFrame !== null) {
            window.cancelAnimationFrame(excavatorTabSettleSecondFrame);
            excavatorTabSettleSecondFrame = null;
        }
    }

    function scheduleExcavatorTabSettle(name) {
        excavatorTabSettleGeneration += 1;
        var generation = excavatorTabSettleGeneration;
        clearExcavatorTabSettleFrames();
        if (name !== "events") return;
        if (!eventsScreen || eventsScreen.dataset.eoDowntimeAvailable !== "true") return;

        excavatorTabSettleFirstFrame = window.requestAnimationFrame(function () {
            excavatorTabSettleFirstFrame = null;
            if (generation !== excavatorTabSettleGeneration || !shell.isConnected) return;
            excavatorTabSettleSecondFrame = window.requestAnimationFrame(function () {
                excavatorTabSettleSecondFrame = null;
                if (generation !== excavatorTabSettleGeneration || !shell.isConnected) return;
                if (shell.dataset.eoActiveTab !== "events") return;
                syncDowntimeStatus();
            });
        });
    }
    /* EXCAVATOR_TAB_SETTLE_END */

    function selectTruck(card) {
        if (!card) return;
        if (!canTruckLoad(card)) {
            return;
        }
        shell.querySelectorAll("[data-eo-truck-card]").forEach(function (item) {
            item.classList.remove("is-selected");
        });
        card.classList.add("is-selected");
        selectedTruck = card;
        if (assignmentInput) {
            assignmentInput.value = card.dataset.assignmentId || "";
        }
    }

    function selectDump(id) {
        if (!id) return;
        shell.querySelectorAll("[data-eo-dump-target]").forEach(function (item) {
            item.classList.toggle("is-selected", item.dataset.eoDumpTarget === id);
            if (item.dataset.eoDumpTarget === id && transportDistanceInput) {
                transportDistanceInput.value = item.dataset.eoDumpDistance || "";
            }
        });
        if (dumpInput) {
            dumpInput.value = id;
        }
    }

    function markLastDumpTarget(target) {
        if (!target) return;
        shell.querySelectorAll("[data-eo-dump-target].is-last-dump").forEach(function (item) {
            item.classList.remove("is-last-dump");
        });
        target.classList.add("is-last-dump");
        selectDump(target.dataset.eoDumpTarget);
    }

    function pendingBadgeList(dumpTarget) {
        return dumpTarget ? dumpTarget.querySelector(".eo-dashboard-unload-badges") : null;
    }

    function removeMutedPendingBadge(list) {
        if (!list) return;
        list.querySelectorAll(".is-muted").forEach(function (item) {
            item.remove();
        });
    }

    function ensureMutedPendingBadge(list) {
        if (!list || list.querySelector("[data-eo-queue-truck]")) return;
        if (!list.querySelector(".is-muted")) {
            var muted = document.createElement("b");
            muted.className = "is-muted";
            muted.textContent = "нет";
            list.appendChild(muted);
        }
    }

    function markLatestPendingTruckBadge(list, latestBadge) {
        if (!list) return null;
        var badges = Array.prototype.slice.call(list.querySelectorAll("[data-eo-queue-truck]"));
        var latest = latestBadge && badges.indexOf(latestBadge) !== -1 ? latestBadge : (badges[0] || null);
        badges.forEach(function (badge) {
            var isLatest = badge === latest;
            badge.classList.toggle("is-last-sent-truck", isLatest);
            badge.dataset.eoLastSentTruck = isLatest ? "true" : "false";
        });
        var dumpTarget = list.closest ? list.closest("[data-eo-dump-target]") : null;
        if (dumpTarget) dumpTarget.dataset.eoHasPendingTrucks = latest ? "true" : "false";
        return latest;
    }

    function latestPendingTruckBadge(dumpTarget) {
        if (!dumpTarget) return null;
        var marked = dumpTarget.querySelector('[data-eo-queue-truck][data-eo-last-sent-truck="true"]');
        return marked || dumpTarget.querySelector("[data-eo-queue-truck]");
    }

    function addPendingTruckBadge(dumpTarget, card, tripId) {
        var list = pendingBadgeList(dumpTarget);
        if (!list || !card) return null;
        var truckId = card.dataset.truckId || "";
        removeMutedPendingBadge(list);
        list.querySelectorAll('[data-eo-queue-truck][data-truck-id="' + truckId + '"]').forEach(function (item) {
            item.remove();
        });
        var badge = document.createElement("b");
        badge.className = "status-green";
        badge.dataset.eoQueueTruck = "1";
        badge.dataset.truckId = truckId;
        badge.dataset.tripId = tripId || "";
        badge.dataset.eoTruckNumber = card.querySelector("strong") ? card.querySelector("strong").textContent.trim() : "";
        if (
            card.dataset.eoTransferDirection === "outgoing"
            && card.dataset.eoTransferDeadline
        ) {
            badge.dataset.eoTransferPreviewId = card.dataset.eoTransferId || "";
            badge.dataset.eoTransferPreviewDeadline = card.dataset.eoTransferDeadline;
        }
        badge.textContent = badge.dataset.eoTruckNumber || truckId;
        list.appendChild(badge);
        markLatestPendingTruckBadge(list, badge);
        return badge;
    }

    function removePendingTruckBadge(dumpTarget, truckId, tripId, localTripId) {
        var list = pendingBadgeList(dumpTarget);
        if (!list) return;
        var selector = "[data-eo-queue-truck]";
        list.querySelectorAll(selector).forEach(function (item) {
            var sameTruck = truckId && item.dataset.truckId === String(truckId);
            var sameTrip = tripId && item.dataset.tripId === String(tripId);
            var sameLocalTrip = localTripId && item.dataset.eoLocalTripId === String(localTripId);
            if (tripId || localTripId ? sameTrip || sameLocalTrip : sameTruck) item.remove();
        });
        markLatestPendingTruckBadge(list);
        ensureMutedPendingBadge(list);
    }

    function updatePendingTruckBadgeTrip(dumpTarget, truckId, tripId) {
        var list = pendingBadgeList(dumpTarget);
        if (!list) return;
        var badge = list.querySelector('[data-eo-queue-truck][data-truck-id="' + truckId + '"]');
        if (badge && tripId) {
            badge.dataset.tripId = String(tripId);
        }
    }

    function bindManualDumpCardExpiry(shellRoot, receiptNow) {
        if (shellRoot && shellRoot.isConnected === false) return;
        if (window.eoManualQueuePreviewTimer) {
            window.clearInterval(window.eoManualQueuePreviewTimer);
            window.eoManualQueuePreviewTimer = null;
        }
        if (!shellRoot) return;
        // A rebind after another load must not restart the server clock.
        var observed = Date.parse(receiptNow || "");
        if (Number.isFinite(observed) || !Number.isFinite(shellRoot.manualClockOffset)) {
            if (!Number.isFinite(observed)) observed = Date.parse(shellRoot.dataset.eoServerNow || "");
            shellRoot.manualClockOffset = Number.isFinite(observed) ? observed - Date.now() : 0;
        }
        var badges = Array.prototype.slice.call(
            shellRoot.querySelectorAll("[data-eo-queue-truck][data-eo-manual-preview-expires-at]")
        ).map(function (badge) {
            return {
                badge: badge,
                tripId: String(badge.dataset.tripId || ""),
                deadline: Date.parse(badge.dataset.eoManualPreviewExpiresAt || "")
            };
        }).filter(function (entry) {
            return entry.tripId && Number.isFinite(entry.deadline);
        });
        if (!badges.length) return;
        function tick() {
            var authoritativeNow = Date.now() + shellRoot.manualClockOffset;
            badges.forEach(function (entry) {
                var badge = entry.badge;
                if (!badge.isConnected || entry.deadline > authoritativeNow) return;
                if (String(badge.dataset.tripId || "") !== entry.tripId) return;
                var list = badge.closest ? badge.closest(".eo-dashboard-unload-badges") : null;
                badge.remove();
                shellRoot.querySelectorAll('[data-eo-dump-queue-list] [data-trip-id="' + entry.tripId + '"]').forEach(function (item) {
                    item.remove();
                });
                markLatestPendingTruckBadge(list);
                ensureMutedPendingBadge(list);
            });
            if (!badges.some(function (entry) { return entry.badge.isConnected; }) && window.eoManualQueuePreviewTimer) {
                window.clearInterval(window.eoManualQueuePreviewTimer);
                window.eoManualQueuePreviewTimer = null;
            }
        }
        tick();
        if (badges.some(function (entry) { return entry.badge.isConnected; })) {
            window.eoManualQueuePreviewTimer = window.setInterval(tick, 1000);
        }
    }

    bindManualDumpCardExpiry(shell);

    function bindFreeBucketDumpCardExpiry(shellRoot) {
        if (window.eoFreeBucketQueuePreviewTimer) {
            window.clearInterval(window.eoFreeBucketQueuePreviewTimer);
            window.eoFreeBucketQueuePreviewTimer = null;
        }
        if (!shellRoot) return;
        var badges = Array.prototype.slice.call(
            shellRoot.querySelectorAll("[data-eo-queue-truck][data-eo-free-bucket-preview-expires-at]")
        ).map(function (badge) {
            var tripId = String(badge.dataset.tripId || "");
            var localTripId = String(badge.dataset.eoLocalTripId || "");
            var eventId = String(badge.dataset.eoOfflineEventId || "");
            return {
                badge: badge,
                identity: tripId || localTripId || eventId,
                identityKind: tripId ? "trip" : (localTripId ? "localTrip" : "event"),
                deadline: Date.parse(badge.dataset.eoFreeBucketPreviewExpiresAt || "")
            };
        }).filter(function (entry) {
            return entry.identity && Number.isFinite(entry.deadline);
        });
        if (!badges.length) return;
        var serverEpoch = Date.parse(shellRoot.dataset.eoServerNow || "");
        var clientEpoch = Date.now();
        if (!Number.isFinite(serverEpoch)) serverEpoch = clientEpoch;

        function tick() {
            var authoritativeNow = serverEpoch + (Date.now() - clientEpoch);
            badges.forEach(function (entry) {
                var badge = entry.badge;
                if (!badge.isConnected || entry.deadline > authoritativeNow) return;
                var currentIdentity = entry.identityKind === "trip"
                    ? String(badge.dataset.tripId || "")
                    : entry.identityKind === "localTrip"
                        ? String(badge.dataset.eoLocalTripId || "")
                        : String(badge.dataset.eoOfflineEventId || "");
                if (currentIdentity !== entry.identity) return;
                var list = badge.closest ? badge.closest(".eo-dashboard-unload-badges") : null;
                badge.remove();
                shellRoot.querySelectorAll('[data-eo-dump-queue-list] [data-eo-queue-truck]').forEach(function (item) {
                    var sameTrip = entry.identityKind === "trip" && String(item.dataset.tripId || "") === entry.identity;
                    var sameLocalTrip = entry.identityKind === "localTrip" && String(item.dataset.eoLocalTripId || "") === entry.identity;
                    var sameEvent = entry.identityKind === "event" && String(item.dataset.eoOfflineEventId || "") === entry.identity;
                    if (sameTrip || sameLocalTrip || sameEvent) item.remove();
                });
                markLatestPendingTruckBadge(list);
                ensureMutedPendingBadge(list);
            });
            if (!badges.some(function (entry) { return entry.badge.isConnected; }) && window.eoFreeBucketQueuePreviewTimer) {
                window.clearInterval(window.eoFreeBucketQueuePreviewTimer);
                window.eoFreeBucketQueuePreviewTimer = null;
            }
        }
        tick();
        if (badges.some(function (entry) { return entry.badge.isConnected; })) {
            window.eoFreeBucketQueuePreviewTimer = window.setInterval(tick, 1000);
        }
    }

    bindFreeBucketDumpCardExpiry(shell);

    function restoreTruckAfterLoadedCancel(card, data, identity) {
        if (!card) return;
        if (identity) {
            if (card.dataset.eoOfflineEventId && card.dataset.eoOfflineEventId !== identity.eoOfflineEventId
                && !(identity.eoLocalTripId && card.dataset.eoLocalOpenTripId === identity.eoLocalTripId)) return;
            if (card.dataset.eoOpenTripId && card.dataset.eoOpenTripId !== String(identity.tripId || "")) return;
        }
        delete card.dataset.eoOpenTripId;
        truckLoadProjections.delete(card);
        card.hidden = false;
        card.classList.remove("status-green", "status-yellow", "status-gray", "status-red", "status-orange", "is-inactive", "is-pending", "is-saved-on-device", "is-load-blocked", "is-shift-pending", "is-no-driver");
        card.classList.add("status-" + (data.status_key || "blue"));
        delete card.dataset.eoTruckInactive;
        card.dataset.eoCanLoad = "1";
        delete card.dataset.eoLoadBlockReasonCode;
        delete card.dataset.eoLoadBlockReasonLabel;
        delete card.dataset.eoOfflineEventId;
        delete card.dataset.eoLocalOpenTripId;
        card.dataset.eoEquipmentState = data.equipment_state || "assigned";
        card.setAttribute("draggable", "true");
        card.removeAttribute("aria-disabled");
        var status = card.querySelector("span");
        if (status) status.textContent = data.status_label || "назначена";
        var targetText = card.querySelector("em");
        if (targetText) targetText.remove();
        card.classList.add("is-returned-from-dump");
        window.setTimeout(function () {
            card.classList.remove("is-returned-from-dump");
        }, 520);
        selectTruck(card);
    }

    function cardByTruckId(truckId) {
        return shell.querySelector('[data-eo-truck-card][data-truck-id="' + truckId + '"]');
    }

    function queueModalElements() {
        var modal = shell.querySelector("[data-eo-dump-queue-modal]");
        return {
            modal: modal,
            dialog: modal ? modal.querySelector(".eo-dump-queue-dialog") : null,
            title: modal ? modal.querySelector("[data-eo-dump-queue-title]") : null,
            list: modal ? modal.querySelector("[data-eo-dump-queue-list]") : null,
            note: modal ? modal.querySelector("[data-eo-dump-queue-note]") : null
        };
    }

    function showQueueNote(text, isError) {
        var parts = queueModalElements();
        if (!parts.note) return;
        parts.note.hidden = false;
        parts.note.textContent = text || "";
        parts.note.classList.toggle("is-error", !!isError);
    }

    function closeDumpQueueModal() {
        var parts = queueModalElements();
        if (!parts.modal) return;
        if (activeQueueDrag) {
            cleanupQueueDragState(activeQueueDrag);
            activeQueueDrag = null;
        }
        parts.modal.hidden = true;
        parts.modal.setAttribute("aria-hidden", "true");
        if (parts.dialog) parts.dialog.classList.remove("is-return-armed");
    }

    function queueItemFromBadge(badge, dumpTarget) {
        var item = document.createElement("button");
        // The load can be acknowledged while the return gesture is being saved.
        // Keep this badge, never look up a newer one by truck number.
        item.eoSourceBadge = badge;
        item.className = "eo-dump-queue-item status-green";
        item.type = "button";
        item.dataset.truckId = badge.dataset.truckId || "";
        item.dataset.tripId = badge.dataset.tripId || "";
        item.dataset.dumpPointId = dumpTarget.dataset.eoDumpTarget || "";
        item.dataset.truckNumber = badge.dataset.eoTruckNumber || badge.textContent.trim();
        item.dataset.eoOfflineEventId = badge.dataset.eoOfflineEventId || "";
        item.dataset.eoLocalTripId = badge.dataset.eoLocalTripId || "";
        var icon = document.createElement("img");
        icon.src = truckGreenIcon;
        icon.alt = "";
        var number = document.createElement("strong");
        number.textContent = item.dataset.truckNumber;
        item.appendChild(icon);
        item.appendChild(number);
        item.addEventListener("pointerdown", beginQueueDrag);
        return item;
    }

    function openDumpQueueModal(dumpTarget) {
        var parts = queueModalElements();
        if (!parts.modal || !parts.title || !parts.list) return;
        var name = dumpTarget.dataset.eoDumpName || (dumpTarget.querySelector("strong") ? dumpTarget.querySelector("strong").textContent.trim() : "Точка разгрузки");
        parts.title.textContent = name;
        parts.list.innerHTML = "";
        if (parts.note) {
            parts.note.hidden = true;
            parts.note.textContent = "";
        }
        var badges = Array.prototype.slice.call(dumpTarget.querySelectorAll("[data-eo-queue-truck]"));
        if (!badges.length) {
            var empty = document.createElement("div");
            empty.className = "eo-empty-state eo-empty-state-compact";
            empty.innerHTML = "<strong>Очереди нет</strong><span>На эту точку пока никто не отправлен</span>";
            parts.list.appendChild(empty);
        } else {
            badges.forEach(function (badge) {
                parts.list.appendChild(queueItemFromBadge(badge, dumpTarget));
            });
        }
        parts.modal.hidden = false;
        parts.modal.setAttribute("aria-hidden", "false");
    }

    function beginQueueDrag(event) {
        if (event.button !== undefined && event.button !== 0) return;
        var item = event.currentTarget;
        activeQueueDrag = {
            item: item,
            pointerId: event.pointerId,
            startX: event.clientX,
            startY: event.clientY,
            started: false,
            isReturnReady: false,
            preview: null
        };
        if (item.setPointerCapture) {
            try {
                item.setPointerCapture(event.pointerId);
            } catch (error) {}
        }
        item.addEventListener("pointermove", updateQueueDrag);
        item.addEventListener("pointerup", finishQueueDrag);
        item.addEventListener("pointercancel", cancelQueueDrag);
    }

    function createQueueDragPreview(state) {
        if (!state || !state.item || state.preview) return;
        var rect = state.item.getBoundingClientRect();
        var preview = state.item.cloneNode(true);
        preview.classList.add("eo-dump-queue-drag-preview");
        preview.disabled = true;
        preview.setAttribute("aria-hidden", "true");
        preview.removeAttribute("id");
        preview.style.position = "fixed";
        preview.style.left = rect.left + "px";
        preview.style.top = rect.top + "px";
        preview.style.setProperty("width", rect.width + "px", "important");
        preview.style.setProperty("height", rect.height + "px", "important");
        preview.style.setProperty("min-width", "0", "important");
        preview.style.setProperty("min-height", "0", "important");
        preview.style.setProperty("max-width", "none", "important");
        preview.style.setProperty("max-height", "none", "important");
        preview.style.pointerEvents = "none";
        preview.style.zIndex = "22000";
        preview.style.margin = "0";
        preview.style.transform = "translate3d(0, 0, 0)";
        preview.style.transformOrigin = "center center";
        preview.style.boxSizing = "border-box";
        document.body.appendChild(preview);
        state.preview = preview;
        state.item.classList.add("is-queue-dragging");
    }

    function moveQueueDragPreview(state, dx, dy) {
        if (!state || !state.preview) return;
        state.preview.style.transform = "translate3d(" + dx + "px, " + dy + "px, 0) scale(.98)";
    }

    function cleanupQueueDragState(state) {
        if (!state || !state.item) return;
        state.item.classList.remove("is-queue-dragging");
        state.item.style.transform = "";
        state.item.removeEventListener("pointermove", updateQueueDrag);
        state.item.removeEventListener("pointerup", finishQueueDrag);
        state.item.removeEventListener("pointercancel", cancelQueueDrag);
        if (state.preview) {
            state.preview.remove();
            state.preview = null;
        }
    }

    function updateQueueDrag(event) {
        if (!activeQueueDrag || event.pointerId !== activeQueueDrag.pointerId) return;
        var dx = event.clientX - activeQueueDrag.startX;
        var dy = event.clientY - activeQueueDrag.startY;
        if (!activeQueueDrag.started && Math.abs(dx) + Math.abs(dy) < 8) return;
        event.preventDefault();
        if (!activeQueueDrag.started) {
            activeQueueDrag.started = true;
            createQueueDragPreview(activeQueueDrag);
        }
        moveQueueDragPreview(activeQueueDrag, dx, dy);
        var parts = queueModalElements();
        var dialogRect = parts.dialog ? parts.dialog.getBoundingClientRect() : null;
        activeQueueDrag.isReturnReady = !!(dialogRect && dy <= -56 && event.clientY <= dialogRect.top + 12);
        if (parts.dialog) parts.dialog.classList.toggle("is-return-armed", activeQueueDrag.isReturnReady);
        if (activeQueueDrag.preview) activeQueueDrag.preview.classList.toggle("is-return-ready", activeQueueDrag.isReturnReady);
    }

    function finishQueueDrag(event) {
        if (!activeQueueDrag || event.pointerId !== activeQueueDrag.pointerId) return;
        var state = activeQueueDrag;
        activeQueueDrag = null;
        var parts = queueModalElements();
        cleanupQueueDragState(state);
        if (parts.dialog) parts.dialog.classList.remove("is-return-armed");
        if (!state.started) return;
        event.preventDefault();
        if (state.isReturnReady) {
            cancelLoadedTripFromQueue(state.item);
        }
    }

    function cancelQueueDrag(event) {
        if (!activeQueueDrag || event.pointerId !== activeQueueDrag.pointerId) return;
        cleanupQueueDragState(activeQueueDrag);
        activeQueueDrag = null;
        var parts = queueModalElements();
        if (parts.dialog) parts.dialog.classList.remove("is-return-armed");
    }

    function showLoadedCancelStatus(options, text, isError) {
        if (options && options.direct) {
            showExcavatorNotice(text || "");
            return;
        }
        showQueueNote(text, isError);
    }

    function cancelLoadedTripFromQueue(item, options) {
        options = options || {};
        if (typeof window.isAppRoleReadonly === "function" && window.isAppRoleReadonly()) {
            showLoadedCancelStatus(options, "Роль неактивна — доступен только просмотр.", true);
            return Promise.resolve(false);
        }
        if (item && fieldOutbox && (item.dataset.eoOfflineEventId || item.dataset.tripId)) {
            var loadEventId = item.dataset.eoOfflineEventId;
            var saveCancellation;
            if (loadEventId) {
                // Keep both facts in the ledger, including a load that has never been sent.
                // An acknowledgement can remove the original from the outbox at any instant.
                saveCancellation = Promise.all([
                    ledger ? ledger.getEvent(loadEventId) : null,
                    availableFieldEvents()
                ]).then(function (stored) {
                    var source = stored[0] || stored[1].find(function (event) { return event.event_id === loadEventId; });
                    var localTripId = source && source.local_trip_id || item.dataset.eoLocalTripId;
                    var tripId = Number(item.dataset.tripId || (item.eoSourceBadge && item.eoSourceBadge.dataset.tripId) || 0);
                    if (!localTripId && !tripId) throw new Error("Не удалось определить сохранённую погрузку.");
                    return queueExcavatorFieldEvent("excavator.trip.loaded.cancelled", {
                        truck_id: Number(item.dataset.truckId || 0),
                        dump_point_id: Number(item.dataset.dumpPointId || 0),
                        source_load_event_id: loadEventId,
                        local_trip_id: localTripId
                    }, {
                        idPrefix: "excavator-load-cancel",
                        tripId: tripId,
                        localTripId: localTripId,
                        dependsOn: [loadEventId]
                    });
                });
            } else {
                saveCancellation = queueExcavatorFieldEvent("excavator.trip.loaded.cancelled", {
                    truck_id: Number(item.dataset.truckId || 0),
                    dump_point_id: Number(item.dataset.dumpPointId || 0),
                    trip_id: Number(item.dataset.tripId || 0)
                }, {
                    idPrefix: "excavator-load-cancel",
                    tripId: Number(item.dataset.tripId || 0),
                    noDependency: true
                });
            }
            return saveCancellation.then(function (cancelled) {
                var truckId = item.dataset.truckId || "";
                var dumpTarget = shell.querySelector('[data-eo-dump-target="' + item.dataset.dumpPointId + '"]');
                var target = {
                    tripId: item.dataset.tripId || (item.eoSourceBadge && item.eoSourceBadge.dataset.tripId),
                    eoOfflineEventId: loadEventId,
                    eoLocalTripId: cancelled.local_trip_id || item.dataset.eoLocalTripId
                };
                removePendingTruckBadge(dumpTarget, truckId, target.tripId, target.eoLocalTripId);
                restoreTruckAfterLoadedCancel(cardByTruckId(truckId), {
                    equipment_state: "assigned",
                    status_label: "Назначен",
                    status_key: "yellow"
                }, target);
                item.remove();
                showLoadedCancelStatus(options, "Отмена сохранена на телефоне.", false);
                if (navigator.onLine !== false) fieldOutbox.flush();
                return true;
            }).catch(function (error) {
                showLoadedCancelStatus(options, error.message || "Отмена не сохранена", true);
                return false;
            });
        }
        if (!truckLoadedCancelUrl || !item || !item.dataset.tripId) {
            playExcavatorSound("action_error");
            showLoadedCancelStatus(options, "Серверная отмена для этого рейса недоступна.", true);
            return Promise.resolve(false);
        }
        var actionOwner = options.actionOwner || item;
        var cancelActionId = actionOwner.dataset.eoCancelActionId || generateClientActionId("truck-loaded-cancel");
        actionOwner.dataset.eoCancelActionId = cancelActionId;
        item.disabled = true;
        showLoadedCancelStatus(options, options.direct ? "Возвращаю последний самосвал..." : "Отменяю назначение на сервере...", false);
        return fetch(truckLoadedCancelUrl, {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-CSRFToken": csrfToken,
                "X-Requested-With": "XMLHttpRequest"
            },
            body: JSON.stringify({
                client_action_id: cancelActionId,
                trip_id: item.dataset.tripId || "",
                truck_id: item.dataset.truckId || "",
                dump_point_id: item.dataset.dumpPointId || ""
            })
        }).then(function (response) {
            return response.json().catch(function () { return {}; }).then(function (data) {
                if (!response.ok || !data.ok) {
                    throw new Error(data.error || "Назначение не отменено");
                }
                return data;
            });
        }).then(function (data) {
            playExcavatorSound("action_ok");
            var dumpTarget = shell.querySelector('[data-eo-dump-target="' + (data.dump_point_id || item.dataset.dumpPointId) + '"]');
            removePendingTruckBadge(dumpTarget, data.truck_id || item.dataset.truckId, data.trip_id || item.dataset.tripId);
            restoreTruckAfterLoadedCancel(cardByTruckId(data.truck_id || item.dataset.truckId), data, item.dataset);
            item.remove();
            showLoadedCancelStatus(
                options,
                options.direct
                    ? "Самосвал " + (item.dataset.truckNumber || "") + " возвращен. Выберите новую точку разгрузки."
                    : "Самосвал возвращен в назначенные.",
                false
            );
            if (window.AppRealtime && typeof window.AppRealtime.wake === "function") {
                window.AppRealtime.wake("truck_loaded_cancel");
            }
            return true;
        }).catch(function (error) {
            playExcavatorSound("action_error");
            item.disabled = false;
            showLoadedCancelStatus(options, error.message || "Назначение не отменено", true);
            if (window.AppRealtime && typeof window.AppRealtime.wake === "function") {
                window.AppRealtime.wake("truck_loaded_cancel_error");
            }
            return false;
        }).then(function (result) {
            if (options.dumpTarget) options.dumpTarget.classList.remove("is-return-pending");
            if (options.actionOwner) options.actionOwner.classList.remove("is-returning");
            if (result) refreshExcavatorWorkFromServer({preserveTab: true});
            return result;
        });
    }

    function returnLastTruckFromDump(dumpTarget) {
        if (!dumpTarget || dumpTarget.classList.contains("is-return-pending")) return Promise.resolve(false);
        var badge = latestPendingTruckBadge(dumpTarget);
        if (!badge) {
            playExcavatorSound("action_error");
            showExcavatorNotice("На этой точке нет самосвала для возврата.");
            return Promise.resolve(false);
        }
        var item = queueItemFromBadge(badge, dumpTarget);
        dumpTarget.classList.add("is-return-pending");
        badge.classList.add("is-returning");
        return cancelLoadedTripFromQueue(item, {
            direct: true,
            dumpTarget: dumpTarget,
            actionOwner: badge
        }).then(function (result) {
            dumpTarget.classList.remove("is-return-pending");
            badge.classList.remove("is-returning");
            return result;
        });
    }

    var dumpChoiceButtons = Array.prototype.slice.call(shell.querySelectorAll("[data-eo-dump-select]"));
    var persistedDumpPointIds = Object.create(null);
    var faceDraftTouched = false;
    var faceSettingsPending = false;

    dumpChoiceButtons.forEach(function (button) {
        if (button.dataset.eoDumpPersisted === "true") {
            persistedDumpPointIds[String(button.dataset.eoDumpSelect || "")] = true;
        }
    });

    function normalizeDumpPointIds(ids) {
        return (Array.isArray(ids) ? ids : []).map(String).filter(Boolean);
    }

    function renderDumpChoiceState(button) {
        if (!button) return;
        var id = String(button.dataset.eoDumpSelect || "");
        var name = button.dataset.eoDumpName || "Точка разгрузки";
        var selected = button.classList.contains("is-selected");
        var persisted = !!persistedDumpPointIds[id];
        var state = selected && persisted
            ? "applied"
            : selected
                ? "pending-add"
                : persisted
                    ? "pending-remove"
                    : "idle";
        var stateLabel = state === "applied"
            ? "Активная точка разгрузки"
            : state === "pending-add"
                ? "Будет добавлена после применения"
                : state === "pending-remove"
                    ? "Будет отключена после применения"
                    : "Не выбрана";
        button.classList.toggle("is-dump-applied", state === "applied");
        button.classList.toggle("is-dump-pending", state === "pending-add");
        button.classList.toggle("is-dump-pending-remove", state === "pending-remove");
        button.dataset.eoDumpState = state;
        button.dataset.eoDumpPersisted = persisted ? "true" : "false";
        button.setAttribute("aria-pressed", selected ? "true" : "false");
        button.setAttribute("aria-label", name + ". " + stateLabel + ".");
    }

    function renderDumpChoiceStates() {
        dumpChoiceButtons.forEach(renderDumpChoiceState);
    }

    function replacePersistedDumpPointIds(ids) {
        persistedDumpPointIds = Object.create(null);
        normalizeDumpPointIds(ids).forEach(function (id) {
            persistedDumpPointIds[id] = true;
        });
        renderDumpChoiceStates();
    }

    function replaceDraftDumpPointIds(ids) {
        var selectedIds = Object.create(null);
        normalizeDumpPointIds(ids).forEach(function (id) {
            selectedIds[id] = true;
        });
        dumpChoiceButtons.forEach(function (button) {
            button.classList.toggle("is-selected", !!selectedIds[String(button.dataset.eoDumpSelect || "")]);
        });
        renderDumpChoiceStates();
    }

    function selectedDumpPointIds() {
        var ids = [];
        dumpChoiceButtons.forEach(function (button) {
            if (!button.classList.contains("is-selected")) return;
            var id = button.dataset.eoDumpSelect || "";
            if (id && ids.indexOf(id) === -1) {
                ids.push(id);
            }
        });
        return ids;
    }

    function syncDumpPointInputs() {
        var ids = selectedDumpPointIds();
        if (dumpPointsInput) {
            dumpPointsInput.value = ids.join(",");
        }
        if (dumpInput && ids.length && ids.indexOf(dumpInput.value) === -1) {
            dumpInput.value = ids[0];
        }
        return ids;
    }

    function toggleDumpChoice(button) {
        if (faceSettingsPending || !button || button.disabled || button.getAttribute("aria-disabled") === "true") return;
        var selectedButtons = dumpChoiceButtons.filter(function (item) {
            return item.classList.contains("is-selected");
        });
        var isSelected = button.classList.contains("is-selected");
        if (isSelected && selectedButtons.length <= 1) {
            playExcavatorSound("action_error");
            showExcavatorNotice("Оставьте хотя бы одну точку разгрузки.");
            return;
        }
        button.classList.toggle("is-selected", !isSelected);
        faceDraftTouched = true;
        renderDumpChoiceState(button);
        syncDumpPointInputs();
        updateApplySettingsState();
    }

    function normalizeFaceSetting(value) {
        var normalized = String(value == null ? "" : value).trim();
        return normalized.replace(/^0+(?=\d)/, "");
    }

    function selectedLoadingPoint() {
        var mode = shell.querySelector("[data-eo-loading-source]");
        return mode && mode.value && mode.selectedOptions[0] ? mode.selectedOptions[0] : null;
    }

    function pointMode() {
        return Boolean(selectedLoadingPoint());
    }

    function syncCoordinateControls() {
        var mode = shell.querySelector("[data-eo-loading-source]");
        if (!mode) return;
        var locked = mode.disabled || pointMode();
        shell.querySelectorAll("[data-eo-face-horizon], [data-eo-face-block]").forEach(function (control) {
            control.disabled = locked;
            control.setAttribute("aria-disabled", String(locked));
        });
    }

    function currentExcavatorSettingsSnapshot() {
        var rockSelect = shell.querySelector("[data-eo-rock-select]");
        var horizonInput = shell.querySelector("[data-eo-face-horizon]");
        var blockInput = shell.querySelector("[data-eo-face-block]");
        return JSON.stringify({
            rockTypeId: rockSelect ? String(rockSelect.value || "") : "",
            loadingSource: pointMode() ? "point" : "face",
            loadingPointId: pointMode() ? selectedLoadingPoint().value : "",
            loadingPoint: pointMode() ? selectedLoadingPoint().textContent : "",
            loadingHorizon: pointMode() ? "" : normalizeFaceSetting(horizonInput ? horizonInput.value : ""),
            loadingBlock: pointMode() ? "" : normalizeFaceSetting(blockInput ? blockInput.value : ""),
            dumpPointIds: selectedDumpPointIds()
        });
    }

    function applyLocalFaceContext(context) {
        var ids = normalizeDumpPointIds(context.dump_point_ids);
        var horizon = shell.querySelector("[data-eo-face-horizon]");
        var block = shell.querySelector("[data-eo-face-block]");
        var rock = shell.querySelector("[data-eo-rock-select]");
        var mode = shell.querySelector("[data-eo-loading-source]");
        if (mode && context.loading_source) mode.value = context.loading_point_id || "";
        syncCoordinateControls();
        var summary = shell.querySelector("[data-eo-location-label]");
        var point = selectedLoadingPoint();
        if (summary) summary.textContent = context.loading_point || (point && point.textContent)
            || ("Гор. " + (context.loading_horizon || "—") + " / Бл. " + (context.loading_block || "—"));
        if (!point) {
            if (horizon && context.loading_horizon != null) horizon.value = context.loading_horizon;
            if (block && context.loading_block != null) block.value = context.loading_block;
        }
        if (rock && context.rock_type_id) rock.value = context.rock_type_id;
        var grid = shell.querySelector(".eo-dashboard-unload-grid");
        if (grid) {
            var catalogIndex = 0;
            dumpChoiceButtons.forEach(function (choice) {
                var id = choice.dataset.eoDumpSelect;
                var target = grid.querySelector('[data-eo-dump-target="' + id + '"]');
                var enabled = ids.indexOf(id) >= 0;
                if (!target && enabled) {
                    var template = shell.querySelector("[data-eo-local-dump-template]");
                    target = template && template.content.firstElementChild.cloneNode(true);
                    if (!target) return;
                    target.dataset.eoDumpTarget = id;
                    target.dataset.eoDumpName = choice.dataset.eoDumpName;
                    target.dataset.eoDumpDistance = choice.dataset.eoDumpDistance || "";
                    if (choice.dataset.eoDumpStatus) target.classList.add("status-" + choice.dataset.eoDumpStatus);
                    target.querySelector("strong").textContent = choice.dataset.eoDumpName;
                    grid.appendChild(target);
                    bindDumpTarget(target);
                }
                if (!target) return;
                // Пока нет ответа сервера (в том числе офлайн), используем
                // тот же порядок, что на «Погрузке». Не пересоздаём очереди.
                if (shell.dataset.eoCatalogOrdered === "true") {
                    var slot = grid.children[catalogIndex++];
                    if (target !== slot) grid.insertBefore(target, slot || null);
                }
                target.dataset.eoDumpInactive = String(!enabled);
                target.hidden = !enabled && !target.querySelector("[data-eo-queue-truck]");
            });
            var visible = grid.querySelectorAll("[data-eo-dump-target]:not([hidden])").length;
            Array.from(grid.classList).filter(function (name) { return /^is-count-/.test(name); }).forEach(function (name) {
                grid.classList.remove(name);
            });
            grid.classList.add("is-count-" + visible);
            grid.classList.toggle("is-single", visible === 1);
        }
        replaceDraftDumpPointIds(ids);
        replacePersistedDumpPointIds(ids);
        syncDumpPointInputs();
        appliedExcavatorSettingsSnapshot = currentExcavatorSettingsSnapshot();
        faceDraftTouched = false;
        refreshLocalShiftFact();
    }

    var settingsApplyButton = shell.querySelector("[data-eo-apply-settings]");
    var appliedExcavatorSettingsSnapshot = settingsApplyButton && settingsApplyButton.dataset.eoSettingsApplied === "true"
        ? currentExcavatorSettingsSnapshot()
        : null;
    renderDumpChoiceStates();

    function setFaceSettingsPending(isPending, keepControlsLocked) {
        faceSettingsPending = !!isPending;
        if (faceScreen) {
            faceScreen.dataset.eoFacePending = faceSettingsPending ? "true" : "false";
        }
        var controlsLocked = faceSettingsPending || keepControlsLocked
            || !(faceContent && faceContent.dataset.eoFaceSettingsAvailable === "true");
        dumpChoiceButtons.forEach(function (button) {
            button.disabled = controlsLocked;
            button.setAttribute("aria-disabled", button.disabled ? "true" : "false");
        });
        shell.querySelectorAll("[data-eo-loading-source], [data-eo-face-horizon], [data-eo-face-block], [data-eo-rock-select]").forEach(function (control) {
            control.disabled = controlsLocked;
            control.setAttribute("aria-disabled", control.disabled ? "true" : "false");
        });
        syncCoordinateControls();
    }

    function updateApplySettingsState() {
        var button = shell.querySelector("[data-eo-apply-settings]");
        if (!button || button.classList.contains("is-pending")) {
            return;
        }
        var isAvailable = button.dataset.eoSettingsAvailable === "true";
        var isDirty = appliedExcavatorSettingsSnapshot === null
            || currentExcavatorSettingsSnapshot() !== appliedExcavatorSettingsSnapshot;
        if (faceScreen) {
            faceScreen.dataset.eoFaceDirty = faceDraftTouched && isDirty ? "true" : "false";
        }
        var guidedStart = needsFaceConfirmation();
        var label = guidedStart ? (pointMode() ? "Подтвердить точку и начать работу" : "Подтвердить забой и начать работу") : "Применить настройки";
        var labelNode = button.querySelector("[data-mobile-shift-label]");
        if (labelNode) labelNode.textContent = label;
        else button.textContent = label;
        var isDisabled = !isAvailable || (!isDirty && !guidedStart);
        button.disabled = isDisabled;
        button.classList.toggle("is-disabled", isDisabled);
        button.setAttribute("aria-disabled", isDisabled ? "true" : "false");
        button.setAttribute(
            "aria-label",
            !isAvailable ? "Настройки недоступны: сначала начните смену" : isDisabled ? "Настройки уже применены" : label
        );
    }

    var truckLoadProjections = new WeakMap();

    function rememberTruckLoadProjection(card, eventId, snapshot) {
        var current = truckLoadProjections.get(card);
        if (current && current.eventId === eventId) return;
        truckLoadProjections.set(card, {
            eventId: eventId,
            snapshot: snapshot || snapshotTruckCard(card)
        });
    }

    function snapshotTruckCard(card) {
        return {
            className: card.className,
            inactive: card.dataset.eoTruckInactive || "",
            canLoad: card.dataset.eoCanLoad || "",
            loadBlockReasonCode: card.dataset.eoLoadBlockReasonCode || "",
            loadBlockReasonLabel: card.dataset.eoLoadBlockReasonLabel || "",
            equipmentState: card.dataset.eoEquipmentState || "",
            hidden: card.hidden,
            openTripId: card.dataset.eoOpenTripId,
            offlineEventId: card.dataset.eoOfflineEventId,
            localOpenTripId: card.dataset.eoLocalOpenTripId,
            draggable: card.getAttribute("draggable") || "true",
            statusText: card.querySelector("span") ? card.querySelector("span").textContent : "",
            targetText: card.querySelector("em") ? card.querySelector("em").textContent : "",
            icon: card.querySelector("img") ? card.querySelector("img").src : ""
        };
    }

    function applyTruckPending(card, dumpTarget) {
        var label = dumpTarget && dumpTarget.querySelector("strong") ? dumpTarget.querySelector("strong").textContent : "";
        card.classList.remove("status-yellow", "status-gray", "status-red", "status-blue", "status-orange", "is-selected");
        card.classList.remove("is-load-blocked", "is-shift-pending", "is-no-driver");
        card.classList.add("status-green", "is-inactive", "is-pending");
        card.dataset.eoTruckInactive = "1";
        card.dataset.eoCanLoad = "0";
        delete card.dataset.eoLoadBlockReasonCode;
        delete card.dataset.eoLoadBlockReasonLabel;
        card.dataset.eoEquipmentState = "loaded_waiting_unload";
        card.setAttribute("draggable", "false");
        var status = card.querySelector("span");
        if (status) status.textContent = "на разгрузку";
        var icon = card.querySelector("img");
        if (icon && truckGreenIcon) icon.src = truckGreenIcon;
        var targetText = card.querySelector("em");
        if (!targetText) {
            targetText = document.createElement("em");
            card.appendChild(targetText);
        }
        targetText.textContent = label;
        selectedTruck = null;
        if (assignmentInput) assignmentInput.value = "";
    }

    function confirmTruckLoaded(card, payload) {
        if (card.dataset.eoTransferDirection === "outgoing") {
            card.remove();
            selectedTruck = null;
            if (assignmentInput) assignmentInput.value = "";
            pickFirstActiveTruck();
            return;
        }
        card.dataset.eoOpenTripId = String(payload.trip_id || "");
        delete card.dataset.eoLoadActionKey;
        delete card.dataset.eoLoadActionId;
        card.classList.remove("is-pending");
        card.classList.remove("is-load-blocked", "is-shift-pending", "is-no-driver");
        card.classList.add("status-green", "is-inactive");
        card.dataset.eoTruckInactive = "1";
        card.dataset.eoCanLoad = "0";
        delete card.dataset.eoLoadBlockReasonCode;
        delete card.dataset.eoLoadBlockReasonLabel;
        card.dataset.eoEquipmentState = "loaded_waiting_unload";
        card.setAttribute("draggable", "false");
        var status = card.querySelector("span");
        if (status) status.textContent = payload.status_label || "на разгрузку";
        var targetText = card.querySelector("em");
        if (!targetText) {
            targetText = document.createElement("em");
            card.appendChild(targetText);
        }
        targetText.textContent = payload.dump_point || targetText.textContent || "";
        pickFirstActiveTruck();
    }

    function restoreTruckCard(card, snapshot, select) {
        card.className = snapshot.className;
        card.hidden = snapshot.hidden;
        [
            ["eoOpenTripId", snapshot.openTripId],
            ["eoOfflineEventId", snapshot.offlineEventId],
            ["eoLocalOpenTripId", snapshot.localOpenTripId]
        ].forEach(function (entry) {
            if (entry[1] === undefined) delete card.dataset[entry[0]];
            else card.dataset[entry[0]] = entry[1];
        });
        if (snapshot.inactive) {
            card.dataset.eoTruckInactive = snapshot.inactive;
        } else {
            delete card.dataset.eoTruckInactive;
        }
        if (snapshot.canLoad) {
            card.dataset.eoCanLoad = snapshot.canLoad;
        } else {
            delete card.dataset.eoCanLoad;
        }
        if (snapshot.loadBlockReasonCode) {
            card.dataset.eoLoadBlockReasonCode = snapshot.loadBlockReasonCode;
        } else {
            delete card.dataset.eoLoadBlockReasonCode;
        }
        if (snapshot.loadBlockReasonLabel) {
            card.dataset.eoLoadBlockReasonLabel = snapshot.loadBlockReasonLabel;
        } else {
            delete card.dataset.eoLoadBlockReasonLabel;
        }
        if (snapshot.equipmentState) {
            card.dataset.eoEquipmentState = snapshot.equipmentState;
        } else {
            delete card.dataset.eoEquipmentState;
        }
        card.setAttribute("draggable", snapshot.draggable);
        var status = card.querySelector("span");
        if (status) status.textContent = snapshot.statusText;
        var icon = card.querySelector("img");
        if (icon && snapshot.icon) icon.src = snapshot.icon;
        var targetText = card.querySelector("em");
        if (targetText) {
            if (snapshot.targetText) {
                targetText.textContent = snapshot.targetText;
            } else {
                targetText.remove();
            }
        }
        if (select !== false) selectTruck(card);
    }

    function postTruckLoaded(card, dumpTarget, confirmedPrevious) {
        if (typeof window.isAppRoleReadonly === "function" && window.isAppRoleReadonly()) {
            return;
        }
        if (needsFaceConfirmation()) {
            activateTab("face");
            return;
        }
        if (dumpTarget && dumpTarget.dataset.eoDumpInactive === "true") {
            showExcavatorNotice("Выберите действующую точку разгрузки");
            return;
        }
        // Погрузка не должна «тихо» пропадать: без карточки, точки разгрузки или
        // локальной очереди работник видит причину и может повторить действие.
        if (!card || !dumpTarget) {
            playExcavatorSound("action_error");
            showExcavatorNotice(!card
                ? "Самосвал не определён. Обновите экран и повторите погрузку."
                : "Точка разгрузки не определена. Обновите экран и повторите погрузку.");
            return;
        }
        if (!fieldOutbox) {
            playExcavatorVoice("action_error", "voice_truck_send_failed");
            renderExcavatorOfflineStatus({storage_failed: true, total: 0});
            showExcavatorNotice("Локальное сохранение недоступно. Погрузка не сохранена — обновите экран и повторите.");
            return;
        }
        if (!canTruckLoad(card) && !(confirmedPrevious && card.isConnected
            && card.dataset.eoManualAvailable === "1" && !card.classList.contains("is-pending"))) {
            playExcavatorSound("action_error");
            showExcavatorNotice(truckLoadBlockReason(card));
            return;
        }
        var snapshot = snapshotTruckCard(card);
        snapshot.className = snapshot.className.replace(/\bis-picked-up\b/g, "");
        var truckId = card.dataset.truckId || "";
        var truckNumber = card.dataset.eoTruckNumber || (card.querySelector("strong") ? card.querySelector("strong").textContent.trim() : "");
        var dumpPointId = Number(dumpTarget.dataset.eoDumpTarget || 0);
        var dumpPointName = dumpTarget.dataset.eoDumpName || (dumpTarget.querySelector("strong") ? dumpTarget.querySelector("strong").textContent.trim() : "");
        var freeBucketAcceptanceId = card.dataset.eoFreeBucketAcceptanceId || "";
        var freeBucketAcceptanceLocalId = card.dataset.eoFreeBucketAcceptanceLocalId || "";
        var freeBucketAcceptanceReference = freeBucketAcceptanceId || freeBucketAcceptanceLocalId;
        var isFreeBucketLoad = card.dataset.eoFreeBucket === "1" && Boolean(freeBucketAcceptanceReference);
        var markedAt = new Date().toISOString();
        var appliedLocation = JSON.parse(appliedExcavatorSettingsSnapshot || currentExcavatorSettingsSnapshot());
        var payload = {
            assignment_id: isFreeBucketLoad ? "" : (card.dataset.assignmentId || ""),
            // Свободный ковш определяет фактический экскаватор, но не отключает
            // уже подключенного водителя: при его активной смене сервер создаст
            // обычный рейс и передаст его водителю.
            manual_control: card.dataset.eoManualAvailable === "1",
            // Подтверждённый сервером приём может быть открыт на другом устройстве.
            // Тогда передаём его серверный id без device-scoped зависимости.
            free_bucket_acceptance_id: freeBucketAcceptanceId,
            free_bucket_acceptance_local_id: freeBucketAcceptanceId ? "" : freeBucketAcceptanceLocalId,
            expected_open_trip_id: card.dataset.eoOpenTripId || "",
            truck_id: card.dataset.truckId || "",
            excavator_id: shell.dataset.eoCurrentExcavatorId || "",
            dump_point_id: dumpTarget.dataset.eoDumpTarget || "",
            rock_type_id: appliedLocation.rockTypeId || "",
            loading_source: appliedLocation.loadingSource,
            loading_point_id: appliedLocation.loadingPointId || "",
            loading_point: appliedLocation.loadingPoint || "",
            loading_horizon: appliedLocation.loadingHorizon || "",
            loading_block: appliedLocation.loadingBlock || "",
            planned_volume_m3: shell.querySelector("input[name='planned_volume_m3']") ? shell.querySelector("input[name='planned_volume_m3']").value : "",
            transport_distance_km: dumpTarget.dataset.eoDumpDistance || (transportDistanceInput ? transportDistanceInput.value : ""),
            downtime_text: downtimeInput ? downtimeInput.value : "",
            note: shell.querySelector("input[name='note']") ? shell.querySelector("input[name='note']").value : ""
        };
        payload.truck_number = truckNumber;
        payload.dump_point_name = dumpPointName;
        payload.local_fleet_code = card.dataset.eoFleetCode || "unknown";
        var volumes = card.dataset.eoVolumeForRock ? JSON.parse(card.dataset.eoVolumeForRock) : {};
        payload.local_volume_m3 = volumes[payload.rock_type_id] || card.dataset.eoModelVolume || null;
        var rockOption = shell.querySelector("[data-eo-rock-select] option:checked");
        var density = Number(rockOption && rockOption.dataset.eoRockDensity || 0);
        payload.local_tonnage = density > 0 && Number(payload.local_volume_m3) > 0
            ? roundHalfEven(density * Number(payload.local_volume_m3) * 100) / 100 : null;
        card.classList.add("is-pending");
        availableFieldEvents().then(function (events) {
            var previous = events.filter(function (event) {
                return (event.event_type === "excavator.trip.loaded" || event.event_type === "excavator.free_bucket.loaded")
                    && (isFreeBucketLoad || (event.event_type === "excavator.trip.loaded"
                        && belongsToWorkingShift(event)
                        && String(event.equipment_id) === shell.dataset.eoCurrentExcavatorId))
                    && String(event.payload && event.payload.truck_id || "") === String(truckId)
                    && ["conflict", "invalid", "auth_required"].indexOf(event.sync_state) < 0;
            }).sort(function (left, right) { return Number(right.sequence || 0) - Number(left.sequence || 0); })[0];
            // A return is an ordered fact, not an open trip. Keep the chain
            // load -> return -> new load even when the device is still offline.
            var returned = !isFreeBucketLoad && events.filter(function (event) {
                var data = event.payload || {};
                if (event.event_type !== "excavator.trip.loaded.cancelled"
                    || !belongsToWorkingShift(event) || String(event.equipment_id) !== shell.dataset.eoCurrentExcavatorId
                    || String(data.truck_id || "") !== String(truckId)
                    || ["conflict", "invalid", "auth_required"].includes(event.sync_state)) return false;
                if (previous) return Number(event.sequence) > Number(previous.sequence) && (
                    data.source_load_event_id === previous.event_id
                    || (previous.local_trip_id && previous.local_trip_id === (event.local_trip_id || data.local_trip_id))
                );
                return !payload.expected_open_trip_id
                    || String(event.trip_id || data.trip_id || "") === payload.expected_open_trip_id;
            }).sort(function (a, b) { return Number(b.sequence) - Number(a.sequence); })[0];
            if (returned) {
                previous = null;
                payload.expected_open_trip_id = "";
            }
            if (previous && previous.local_trip_id) {
                payload.expected_open_trip_id = "";
                payload.expected_open_trip_local_id = previous.local_trip_id;
            }
            if (!isFreeBucketLoad) {
                var previousReference = payload.expected_open_trip_local_id || payload.expected_open_trip_id;
                if (confirmedPrevious && previousReference !== confirmedPrevious) {
                    card.classList.remove("is-pending");
                    showExcavatorNotice("Предыдущий рейс изменился. Проверьте карточку и повторите погрузку.");
                    return null;
                }
                if (previousReference && !confirmedPrevious) {
                    card.classList.remove("is-pending");
                    window.openAppConfirmDialog(
                        "У самосвала №" + truckNumber + " уже записана погрузка. Если он вернулся и загружен снова, оформите новый рейс.",
                        function () {
                            if (!card.isConnected || !dumpTarget.isConnected) {
                                showExcavatorNotice("Карточка обновилась. Проверьте её и повторите погрузку.");
                                return;
                            }
                            postTruckLoaded(card, dumpTarget, previousReference);
                        },
                        0, "Оформить новую погрузку"
                    );
                    return null;
                }
                payload.load_intent = confirmedPrevious ? "new_cycle" : "standard";
            }
            var acceptanceEvent = isFreeBucketLoad ? events.find(function (event) {
                return event.event_id === freeBucketAcceptanceLocalId;
            }) : null;
            var eventId = newExcavatorFieldId(isFreeBucketLoad ? "free-bucket-load" : "excavator-load");
            var localTripId = newExcavatorFieldId("local-trip");
            var deviceId = excavatorInstallDeviceId();
            return saveExcavatorEvent({
                event_id: eventId,
                event_type: isFreeBucketLoad ? "excavator.free_bucket.loaded" : "excavator.trip.loaded",
                format_version: 1,
                actor_id: Number(shell.dataset.eoEmployeeId || 0),
                access_id: Number(shell.dataset.eoAccessId || 0),
                role_code: shell.dataset.eoRoleCode || "excavator_operator",
                device_id: deviceId,
                shift_id: Number(shell.dataset.nativeShiftId || 0),
                equipment_id: Number(shell.dataset.eoCurrentExcavatorId || 0),
                trip_id: null,
                local_trip_id: localTripId,
                occurred_at: markedAt,
                depends_on: [
                    isFreeBucketLoad
                        ? (freeBucketAcceptanceId ? "" : freeBucketAcceptanceLocalId)
                        : (acceptanceEvent ? acceptanceEvent.event_id : ""),
                    returned ? returned.event_id : (previous ? previous.event_id : "")
                ].filter(function (value, index, values) {
                    return value && values.indexOf(value) === index;
                }),
                payload: payload
            });
        }).then(function (event) {
            if (!event) return;
            invalidateExcavatorWorkRefresh();
            rememberTruckLoadProjection(card, event.event_id, snapshot);
            applyTruckPending(card, dumpTarget);
            var optimisticBadge = addPendingTruckBadge(dumpTarget, card, "");
            if (optimisticBadge) {
                optimisticBadge.dataset.eoOfflineEventId = event.event_id;
                optimisticBadge.dataset.eoLocalTripId = event.local_trip_id;
                if (isFreeBucketLoad) {
                    optimisticBadge.dataset.eoFreeBucketPreviewExpiresAt = new Date(
                        Date.parse(event.occurred_at) + 5 * 60 * 1000
                    ).toISOString();
                }
            }
            card.dataset.eoOfflineEventId = event.event_id;
            card.dataset.eoLocalOpenTripId = event.local_trip_id;
            card.classList.add("is-saved-on-device");
            if (isFreeBucketLoad && freeBucketController) {
                freeBucketController.markLoaded(card);
                bindFreeBucketDumpCardExpiry(shell);
            } else if (card.dataset.eoTransferDirection === "outgoing") {
                card.classList.remove("is-pending");
                card.hidden = true;
            } else {
                confirmTruckLoaded(card, {trip_id: "", status_label: "Сохранено на телефоне"});
            }
            playExcavatorEquipmentVoice("excavator_truck_sent", truckNumber, {
                cue: "action_ok",
                fallbackVoice: "voice_truck_sent",
                dumpPointId: dumpPointId,
                dumpPointName: dumpPointName,
                operationKey: "excavator-load:" + event.event_id,
                eventVersion: 0,
                eventKey: "excavator_operator_truck_sent"
            });
            markLastDumpTarget(dumpTarget);
            showExcavatorNotice(navigator.onLine === false ? "Погрузка сохранена на телефоне" : "Погрузка сохранена. Отправляем на сервер...");
            if (navigator.onLine !== false) fieldOutbox.flush();
        }).catch(function (error) {
            playExcavatorVoice("action_error", "voice_truck_send_failed");
            restoreTruckCard(card, snapshot);
            card.classList.remove("is-pending", "is-saved-on-device");
            showExcavatorNotice(error.message || "Не удалось сохранить погрузку на телефоне");
        });
    }

    window.applyExcavatorPendingFieldEvents = function (events) {
        renderShiftOpeningReview(ledger && ledger.currentShift(), events);
        var review = (events || []).find(function (event) {
            return event.event_type === "excavator.shift.closed"
                && event.sync_state === "conflict" && event.last_error_code === "confirmation_required"
                && event.transport_result && event.transport_result.confirmation_token;
        });
        shiftCloseReview = review || null;
        if (shiftCloseReviewButton) shiftCloseReviewButton.hidden = !review;
        var allCurrentEvents = (events || []).filter(function (event) {
            return belongsToWorkingShift(event)
                && String(event.equipment_id || "") === String(shell.dataset.eoCurrentExcavatorId || "");
        });
        if (freeBucketController) freeBucketController.reconcileEvents(allCurrentEvents);
        var currentEvents = allCurrentEvents.filter(function (event) {
            return ["pending", "syncing"].indexOf(event.sync_state) >= 0;
        }).sort(function (left, right) {
            return Number(left.sequence || 0) - Number(right.sequence || 0);
        });
        currentEvents.filter(function (event) {
            return event.event_type === "excavator.trip.loaded"
                || event.event_type === "excavator.free_bucket.loaded"
                || event.event_type === "excavator.trip.loaded.cancelled";
        }).forEach(function (event) {
            var payload = event.payload || {};
            var card = cardByTruckId(payload.truck_id);
            var dumpTarget = shell.querySelector('[data-eo-dump-target="' + String(payload.dump_point_id || "") + '"]');
            if (event.event_type === "excavator.trip.loaded.cancelled") {
                var tripId = String(event.trip_id || payload.trip_id || "");
                var localTripId = String(event.local_trip_id || payload.local_trip_id || "");
                if (dumpTarget) removePendingTruckBadge(dumpTarget, payload.truck_id, tripId, localTripId);
                if (card && (
                    (localTripId && card.dataset.eoLocalOpenTripId === localTripId)
                    || (tripId && card.dataset.eoOpenTripId === tripId)
                )) {
                    restoreTruckAfterLoadedCancel(card, {
                        equipment_state: "assigned", status_label: "Назначен", status_key: "yellow"
                    });
                }
                return;
            }
            if (!dumpTarget) return;
            var badgeSource = card;
            if (!badgeSource && event.event_type === "excavator.free_bucket.loaded") {
                badgeSource = document.createElement("span");
                badgeSource.dataset.truckId = String(payload.truck_id || "");
                var badgeNumber = document.createElement("strong");
                badgeNumber.textContent = payload.truck_number || payload.truck_id || "";
                badgeSource.appendChild(badgeNumber);
            }
            if (!badgeSource) return;
            var badge = addPendingTruckBadge(dumpTarget, badgeSource, "");
            if (badge) {
                badge.dataset.eoOfflineEventId = event.event_id;
                badge.dataset.eoLocalTripId = event.local_trip_id || "";
                if (event.event_type === "excavator.free_bucket.loaded") {
                    badge.dataset.eoFreeBucketPreviewExpiresAt = new Date(
                        Date.parse(event.occurred_at) + 5 * 60 * 1000
                    ).toISOString();
                }
            }
            if (event.event_type === "excavator.free_bucket.loaded") {
                if (card && freeBucketController) freeBucketController.markLoaded(card);
                bindFreeBucketDumpCardExpiry(shell);
                return;
            }
            if (!card) return;
            rememberTruckLoadProjection(card, event.event_id);
            card.dataset.eoOfflineEventId = event.event_id;
            card.dataset.eoLocalOpenTripId = event.local_trip_id || "";
            card.classList.add("is-saved-on-device");
            if (card.dataset.eoTransferDirection === "outgoing") {
                card.classList.remove("is-pending");
                card.hidden = true;
            } else {
                confirmTruckLoaded(card, {trip_id: "", status_label: "Сохранено на телефоне"});
            }
        });
        if (!ledger) currentEvents.filter(function (event) {
            return event.event_type === "excavator.downtime.started" || event.event_type === "excavator.downtime.ended"
                || event.event_type === "excavator.work_context.changed";
        }).forEach(function (event) {
            if (event.event_type === "excavator.work_context.changed") {
                if (event.payload.automatic_downtime_reason_id) projectAutomaticTransfer(event);
                return;
            }
            if (event.event_type === "excavator.downtime.ended") {
                clearActiveDowntime({active: false, shift_total_seconds: downtimeCard ? downtimeCard.dataset.eoShiftDowntimeSeconds || 0 : 0});
                return;
            }
            var payload = event.payload || {};
            var reasonButton = shell.querySelector('[data-eo-downtime-reason-id="' + String(payload.reason_id || "") + '"]');
            var statusMatch = reasonButton ? reasonButton.className.match(/status-([a-z]+)/) : null;
            applyActiveDowntime({
                active: true,
                event_id: event.event_id,
                reason_id: payload.reason_id,
                started_at: event.occurred_at,
                elapsed_seconds: Math.max(0, Math.floor((Date.now() - Date.parse(event.occurred_at || "")) / 1000)),
                shift_total_seconds: downtimeCard ? downtimeCard.dataset.eoShiftDowntimeSeconds || 0 : 0,
                active_counts_towards_shift: true,
                status_key: statusMatch ? statusMatch[1] : "yellow",
                equipment_state_code: reasonButton ? reasonButton.dataset.eoEquipmentState || "waiting" : "waiting"
            });
        });
        if (currentEvents.some(function (event) { return event.event_type === "excavator.shift.closed"; })) {
            applyLocalShiftClose();
        }
    };

    window.confirmExcavatorFieldEvent = function (event, result) {
        if (!event) return Promise.resolve();
        refreshLocalShiftFact();
        refreshLocalDowntime();
        if (event.event_type === "excavator.shift.closed" && belongsToWorkingShift(event)) projectLocalShift();
        if (freeBucketController) freeBucketController.handleConfirmed(event, result || {});
        if (event.event_type === "excavator.shift.opened" && belongsToWorkingShift(event)) {
            var active = ledger && ledger.currentShift();
            if (active && active.status === "open" && active.server_shift_id) {
                shell.dataset.nativeShiftId = String(active.server_shift_id);
            }
        }
        if (event.event_type === "excavator.trip.loaded" || event.event_type === "excavator.free_bucket.loaded") {
            var tripId = result && result.server_ids ? result.server_ids.trip_id : "";
            // Both the card and the dump badge carry the event ID. The card
            // comes first in the DOM and must keep its marker until handled below.
            var badge = document.querySelector('[data-eo-dump-target] [data-eo-queue-truck][data-eo-offline-event-id="' + event.event_id + '"]');
            if (badge && tripId) {
                badge.dataset.tripId = String(tripId);
                delete badge.dataset.eoOfflineEventId;
                delete badge.dataset.eoLocalTripId;
                if (event.event_type === "excavator.free_bucket.loaded") {
                    bindFreeBucketDumpCardExpiry(shell);
                } else if (result.manual_preview_expires_at) {
                    badge.dataset.eoManualPreviewExpiresAt = result.manual_preview_expires_at;
                    bindManualDumpCardExpiry(shell, result.manual_preview_server_now);
                }
            }
            var confirmedCard = cardByTruckId(event.payload && event.payload.truck_id);
            if (result && result.load_already_recorded) {
                showExcavatorNotice("Эта погрузка уже сохранена.");
            }
            // A late or replayed receipt must not reopen a returned load or
            // replace the next trip on the same truck.
            if (confirmedCard && tripId && confirmedCard.dataset.eoOfflineEventId === event.event_id) {
                confirmedCard.dataset.eoOpenTripId = String(tripId);
                truckLoadProjections.delete(confirmedCard);
                delete confirmedCard.dataset.eoOfflineEventId;
                delete confirmedCard.dataset.eoLocalOpenTripId;
                if (confirmedCard.dataset.eoEquipmentState === "loaded_waiting_unload") {
                    confirmedCard.classList.remove("is-saved-on-device");
                    var status = confirmedCard.querySelector("span");
                    if (status) status.textContent = "на разгрузку";
                }
            }
        }
        if (event.event_type === "excavator.downtime.started") {
            var downtimeId = result && result.server_ids
                ? (result.server_ids.downtime_event_id || result.server_ids.downtime_id || "")
                : "";
            if (
                downtimeCard
                && downtimeId
                && String(downtimeCard.dataset.eoActiveDowntimeId || "") === String(event.local_downtime_id || event.event_id)
            ) {
                downtimeCard.dataset.eoActiveDowntimeId = String(downtimeId);
            }
        }
        var version = Number(result && (result.server_version || result.version) || 0);
        // POST подтверждает запись, но ещё не применение серверного HTML.
        // Единственный владелец сверки сохраняет pending при abort/фоне/жесте.
        if (window.AppRealtime && typeof window.AppRealtime.requestReconcile === "function") {
            window.AppRealtime.requestReconcile("offline_excavator_events_confirmed", version);
        }
        return Promise.resolve();
    };

    window.attendExcavatorFieldEvent = function (event, result) {
        if (event && event.event_type === "excavator.shift.opened" && belongsToWorkingShift(event)) projectLocalShift();
        refreshLocalShiftFact();
        refreshLocalDowntime();
        if (freeBucketController) freeBucketController.markAttention(event, result || {});
        if (event && result && (result.status === "conflict" || result.status === "invalid") &&
            (event.event_type === "excavator.trip.loaded" || event.event_type === "excavator.free_bucket.loaded")) {
            var card = cardByTruckId(event.payload && event.payload.truck_id);
            var projection = card && truckLoadProjections.get(card);
            if (projection && projection.eventId === event.event_id && card.dataset.eoOfflineEventId === event.event_id) {
                truckLoadProjections.delete(card);
                restoreTruckCard(card, projection.snapshot, false);
            }
            shell.querySelectorAll("[data-eo-queue-truck][data-eo-offline-event-id]").forEach(function (badge) {
                if (badge.dataset.eoOfflineEventId !== event.event_id || badge.dataset.tripId) return;
                var list = badge.parentElement;
                badge.remove();
                if (list) {
                    markLatestPendingTruckBadge(list);
                    ensureMutedPendingBadge(list);
                }
            });
        }
        if (event && event.event_type === "excavator.shift.closed" && result && result.code === "confirmation_required") {
            shiftCloseReview = Object.assign({}, event, {transport_result: result});
            if (shiftCloseReviewButton) shiftCloseReviewButton.hidden = false;
            if (shell.dataset.eoActiveTab === "shift") showShiftConfirmation(result, "", event.event_id);
            else showExcavatorNotice("Подтвердите показания закрытия в разделе «Смена».");
            return;
        }
        if (result && (result.code === "inactive_role" || result.code === "dependency_rejected")) return;
        var message = result && (result.message || result.error);
        if (event && event.event_type === "excavator.shift.opened"
            && shiftOpeningReviewButton && !shiftOpeningReviewButton.hidden) {
            message = "Открытие не подтверждено. Сверьте его во вкладке «Смена».";
        }
        showExcavatorNotice(message || "Действие осталось на телефоне. Подробности в разделе «Смена».");
        invalidateExcavatorWorkRefresh();
        if (window.AppRealtime && typeof window.AppRealtime.requestReconcile === "function") {
            window.AppRealtime.requestReconcile("offline_excavator_event_needs_review");
            return;
        }
        window.setTimeout(function () {
            refreshExcavatorWorkFromServer({preserveTab: true});
        }, 120);
    };

    if (fieldOutbox) {
        availableFieldEvents().then(function (events) {
            window.applyExcavatorPendingFieldEvents(events);
        }).catch(function () {
            renderExcavatorOfflineStatus({storage_failed: true, total: 0});
        });
    }

    function isFreeBucketCancelSwipe(state, deltaX, deltaY) {
        return Boolean(
            state
            && state.started
            && state.card
            && state.card.dataset.eoFreeBucket === "1"
            && state.card.dataset.eoFreeBucketDriverSelected !== "1"
            && state.card.dataset.eoFreeBucketUsed !== "1"
            && state.card.dataset.eoFreeBucketCancelPending !== "1"
            && deltaY <= -56
            && Math.abs(deltaY) >= Math.max(56, Math.abs(deltaX) * 1.25)
        );
    }

    tabs.forEach(function (tab) {
        tab.addEventListener("click", function () {
            var tabName = tab.dataset.eoTab;
            activateTab(tabName);
            scheduleExcavatorTabSettle(shell.dataset.eoActiveTab);
        });
    });

    var downtimeEdge = window.ExcavatorDowntimeEdge && window.ExcavatorDowntimeEdge.bind(shell, eventsScreen, function (name) {
        activateTab(name || "events");
        scheduleExcavatorTabSettle(shell.dataset.eoActiveTab);
    }, function (pointerId) {
        if (excavatorDashboardDrag) excavatorDashboardDrag.cancel(pointerId);
    });

    var excavatorDashboardDrag = window.ExcavatorDashboardDrag.attach({
        shell: shell,
        showComet: false,
        deferPickup: function (pointerId) { return downtimeEdge && downtimeEdge.tracksTruck(pointerId); },
        canDrag: canTruckLoad,
        isInactive: isInactiveTruck,
        isBlocked: isTruckLoadBlocked,
        onOpenDetail: function (card) {
            return openTruckDetailCard(card.dataset.eoTruckDetailId || card.dataset.truckId);
        },
        onSelect: selectTruck,
        onDrop: function (card, target) {
            selectDump(target.dataset.eoDumpTarget);
            postTruckLoaded(card, target);
        },
        isSpecialCancel: isFreeBucketCancelSwipe,
        onSpecialCancel: function (card) {
            if (freeBucketController && typeof freeBucketController.cancelAccepted === "function") {
                freeBucketController.cancelAccepted(card);
            }
        },
        haptic: window.excavatorHaptic
    });

    function bindExcavatorTruckCard(card) {
        // Realtime can render a bucket on the next shell while its shift is still importing.
        // Leave that card for the new dashboard, which owns the visible dump targets.
        if (excavatorDashboardDrag && shell.contains(card)) excavatorDashboardDrag.bind(card);
    }

    freeBucketController = window.ExcavatorFreeBucket && typeof window.ExcavatorFreeBucket.attachShell === "function"
        ? window.ExcavatorFreeBucket.attachShell({
            shell: shell,
            queueEvent: queueExcavatorFieldEvent,
            fieldOutbox: fieldOutbox,
            bindTruckCard: bindExcavatorTruckCard,
            showNotice: showExcavatorNotice,
            invalidateRefresh: invalidateExcavatorWorkRefresh
        })
        : null;
    shell.querySelectorAll("[data-eo-truck-card]").forEach(bindExcavatorTruckCard);

    shell.querySelectorAll("[data-eo-dump-select]").forEach(function (button) {
        button.addEventListener("click", function () {
            toggleDumpChoice(button);
        });
    });

    if (faceScreen && faceContent) {
        faceScreen.addEventListener("click", function (event) {
            if (faceContent.dataset.eoFaceSettingsAvailable === "true") return;
            var lockedRegion = event.target.closest(".mobile-face__content, .mobile-face__actions");
            if (!lockedRegion || !faceScreen.contains(lockedRegion)) return;
            event.preventDefault();
            playExcavatorSound("action_error");
            showExcavatorNotice("Смена не активна. Сначала начните смену.", { variant: "shift-lock" });
        });
    }

    if (eventsScreen) {
        eventsScreen.addEventListener("click", function (event) {
            if (eventsScreen.dataset.eoDowntimeAvailable === "true") return;
            var lockedRegion = event.target.closest(".eo-reason-grid, .mobile-downtime__actions");
            if (!lockedRegion || !eventsScreen.contains(lockedRegion)) return;
            event.preventDefault();
            playExcavatorSound("action_error");
            showExcavatorNotice("Смена не активна. Сначала начните смену.", { variant: "shift-lock" });
        });
    }

    if (workScreen) {
        workScreen.addEventListener("click", function (event) {
            if (workScreen.dataset.eoWorkAvailable === "true") return;
            var lockedRegion = event.target.closest(".eo-dashboard-truck-grid, .eo-dashboard-unload-grid");
            if (!lockedRegion || !workScreen.contains(lockedRegion)) return;
            event.preventDefault();
            playExcavatorSound("action_error");
            showExcavatorNotice("Смена не активна. Сначала начните смену.", { variant: "shift-lock" });
        });
    }

    function bindDumpTarget(target) {
        if (target.dataset.eoDumpBound) return;
        target.dataset.eoDumpBound = "true";
        target.addEventListener("dragover", function (event) {
            event.preventDefault();
            target.classList.add("is-drop-ready");
        });
        target.addEventListener("dragleave", function () {
            target.classList.remove("is-drop-ready");
        });
        target.addEventListener("drop", function (event) {
            event.preventDefault();
            target.classList.remove("is-drop-ready");
            if (!selectedTruck || !canTruckLoad(selectedTruck)) {
                return;
            }
            selectDump(target.dataset.eoDumpTarget);
            postTruckLoaded(selectedTruck, target);
        });
        target.addEventListener("click", function (event) {
            if (target.dataset.eoSuppressClick === "1") {
                event.preventDefault();
                return;
            }
        });
    }
    shell.querySelectorAll("[data-eo-dump-target]").forEach(bindDumpTarget);

    if (window.ExcavatorDumpReturnSwipe) {
        shell.__eoDumpReturnSwipeController = window.ExcavatorDumpReturnSwipe.attach({
            shell: shell,
            targetSelector: "[data-eo-dump-target]",
            holdMs: 560,
            onHold: openDumpQueueModal,
            onReturn: returnLastTruckFromDump
        });
    }

    shell.querySelectorAll("[data-eo-dump-queue-close]").forEach(function (button) {
        button.addEventListener("click", closeDumpQueueModal);
    });

    function projectAutomaticTransfer(event) {
        var payload = event.payload || {};
        var reason = Array.from(downtimeReasonButtons).find(function (button) {
            return button.dataset.eoDowntimeReasonId === String(payload.automatic_downtime_reason_id);
        });
        if (!reason) return;
        applyActiveDowntime({
            active: true,
            event_id: event.event_id,
            reason_id: reason.dataset.eoDowntimeReasonId,
            started_at: event.occurred_at,
            active_counts_towards_shift: true,
            equipment_state_code: reason.dataset.eoEquipmentState || "transfer"
        });
    }

    function postDowntimeAction(payload) {
        if (typeof window.isAppRoleReadonly === "function" && window.isAppRoleReadonly()) {
            return Promise.reject(new Error("Роль неактивна — доступен только просмотр"));
        }
        var action = String(payload && payload.action || "");
        var eventType = action === "close" ? "excavator.downtime.ended" : "excavator.downtime.started";
        var activeDowntimeReference = downtimeCard ? String(downtimeCard.dataset.eoActiveDowntimeId || "") : "";
        var serverDowntimeId = /^\d+$/.test(activeDowntimeReference) ? Number(activeDowntimeReference) : null;
        var localDowntimeId = action === "close" && !serverDowntimeId ? activeDowntimeReference : "";
        var reasonButton = action === "start" ? shell.querySelector(
            '[data-eo-downtime-reason-id="' + String(payload.reason_id || "") + '"]'
        ) : null;
        return queueExcavatorFieldEvent(eventType, {
            reason_id: payload && payload.reason_id ? Number(payload.reason_id) : null,
            reason_name: reasonButton ? reasonButton.dataset.eoReasonName : "",
            comment: String(payload && payload.comment || ""),
            downtime_id: serverDowntimeId,
            local_downtime_id: localDowntimeId || null
        }, {
            idPrefix: action === "close" ? "excavator-downtime-end" : "excavator-downtime-start",
            dependencyTypes: ["excavator.downtime.started", "excavator.downtime.ended", "excavator.work_context.changed"],
            localDowntimeIdFromEvent: action !== "close",
            localDowntimeId: localDowntimeId || null
        }).then(function (event) {
            if (action === "close") {
                return {
                    ok: true,
                    active: false,
                    event_id: event.event_id,
                    shift_total_seconds: downtimeCard ? downtimeCard.dataset.eoShiftDowntimeSeconds || 0 : 0,
                    local_saved: true
                };
            }
            var reasonStatusMatch = reasonButton ? reasonButton.className.match(/status-([a-z]+)/) : null;
            return {
                ok: true,
                active: true,
                event_id: event.event_id,
                reason_id: payload.reason_id,
                started_at: event.occurred_at,
                elapsed_seconds: 0,
                shift_total_seconds: downtimeCard ? downtimeCard.dataset.eoShiftDowntimeSeconds || 0 : 0,
                active_counts_towards_shift: true,
                status_key: reasonStatusMatch ? reasonStatusMatch[1] : "yellow",
                equipment_state_code: reasonButton ? reasonButton.dataset.eoEquipmentState || "waiting" : "waiting",
                local_saved: true
            };
        });
    }

    var downtimeStatusSyncGeneration = 0;
    function syncDowntimeStatus() {
        if (!eventsScreen || eventsScreen.dataset.eoDowntimeAvailable !== "true") {
            return Promise.resolve(null);
        }
        if (downtimeActionPending || hasFreshExcavatorFieldEvents()) return Promise.resolve(null);
        downtimeStatusSyncGeneration += 1;
        var generation = downtimeStatusSyncGeneration;
        return fetch(shell.dataset.eoDowntimeUrl + "?_eo_status=" + Date.now(), {
            method: "GET",
            credentials: "same-origin",
            cache: "no-store",
            headers: {
                "Accept": "application/json",
                "X-Requested-With": "XMLHttpRequest"
            }
        }).then(function (response) {
            if (!response.ok) throw new Error("Не удалось обновить простой");
            return response.json();
        }).then(function (payload) {
            if (
                generation !== downtimeStatusSyncGeneration
                || downtimeActionPending
                || hasFreshExcavatorFieldEvents()
                || !shell.isConnected
                || document.querySelector("[data-eo-shell]") !== shell
            ) {
                return null;
            }
            if (Array.isArray(payload.downtime_intervals)) serverDowntimeIntervals = payload.downtime_intervals;
            if (payload.active) {
                applyActiveDowntime(payload);
            } else {
                clearActiveDowntime(payload);
            }
            return payload;
        }).catch(function () {
            return null;
        });
    }

    downtimeReasonButtons.forEach(function (button) {
        button.addEventListener("click", function (event) {
            event.preventDefault();
            if (downtimeActionPending || button.disabled || button.getAttribute("aria-disabled") === "true") return;
            var previousSelectedReason = shell.querySelector("[data-eo-downtime-reason-id].is-selected");
            var previousDowntimeValue = downtimeInput ? downtimeInput.value : "";
            downtimeReasonButtons.forEach(function (item) {
                item.classList.remove("is-selected");
            });
            button.classList.add("is-selected");
            if (downtimeInput) {
                downtimeInput.value = button.dataset.eoReason || "";
            }
            if (button.dataset.eoDowntimeReasonId) {
                invalidateExcavatorWorkRefresh();
                downtimeStatusSyncGeneration += 1;
                downtimeActionPending = true;
                button.disabled = true;
                button.classList.add("is-pending");
                var reasonLabel = button.querySelector("[data-eo-reason-label]");
                if (reasonLabel) reasonLabel.textContent = "Запускаю";
                postDowntimeAction({
                    action: "start",
                    reason_id: button.dataset.eoDowntimeReasonId,
                    client_action_id: generateClientActionId("excavator-downtime")
                }).then(function (payload) {
                    playExcavatorVoice("action_ok", "voice_downtime_started");
                    applyActiveDowntime(payload);
                    refreshLocalDowntime();
                    if (window.AppRealtime && typeof window.AppRealtime.wake === "function") {
                        try {
                            window.AppRealtime.wake("excavator_downtime_saved");
                        } catch (error) {
                            /* Сохранение уже подтверждено сервером; realtime лишь ускоряет синхронизацию. */
                        }
                    }
                }, function (error) {
                    playExcavatorVoice("action_error", "voice_action_failed");
                    downtimeReasonButtons.forEach(function (item) {
                        item.classList.remove("is-selected");
                    });
                    if (previousSelectedReason) previousSelectedReason.classList.add("is-selected");
                    if (downtimeInput) downtimeInput.value = previousDowntimeValue;
                    showExcavatorNotice(error.message || "Простой не сохранен");
                }).finally(function () {
                    downtimeActionPending = false;
                    button.disabled = !eventsScreen || eventsScreen.dataset.eoDowntimeAvailable !== "true";
                    button.classList.remove("is-pending");
                    if (reasonLabel) reasonLabel.textContent = button.dataset.eoReasonName || button.dataset.eoReason || "Причина простоя";
                });
            }
        });
    });

    var applySettings = shell.querySelector("[data-eo-apply-settings]");
    if (applySettings) {
        function markFaceDraftChanged(event) {
            if (faceSettingsPending) return;
            syncCoordinateControls();
            event.target.removeAttribute("aria-invalid");
            faceDraftTouched = true;
            updateApplySettingsState();
        }

        shell.querySelectorAll("[data-eo-loading-source], [data-eo-face-horizon], [data-eo-face-block]").forEach(function (input) {
            input.addEventListener("input", markFaceDraftChanged);
            input.addEventListener("change", markFaceDraftChanged);
        });
        var settingsRockSelect = shell.querySelector("[data-eo-rock-select]");
        if (settingsRockSelect) {
            settingsRockSelect.addEventListener("change", markFaceDraftChanged);
        }
        updateApplySettingsState();

        function setApplySettingsLabel(text) {
            var label = applySettings.querySelector("[data-mobile-shift-label]");
            if (label) {
                label.textContent = text;
            } else {
                applySettings.textContent = text;
            }
        }

        var facePressStarted = false;
        applySettings.addEventListener("pointerdown", function () { facePressStarted = true; });
        applySettings.addEventListener("pointercancel", function () { facePressStarted = false; });
        applySettings.addEventListener("click", function (event) {
            event.preventDefault();
            // The shift hold can complete while a finger is still on the same spot.
            var freshPress = facePressStarted || event.detail === 0;
            facePressStarted = false;
            if ((needsFaceConfirmation() && !freshPress)
                || applySettings.disabled || applySettings.classList.contains("is-pending")) {
                return;
            }
            if (typeof window.isAppRoleReadonly === "function" && window.isAppRoleReadonly()) return;
            var ids = syncDumpPointInputs();
            var rockSelect = shell.querySelector("[data-eo-rock-select]");
            var horizonInput = shell.querySelector("[data-eo-face-horizon]");
            var blockInput = shell.querySelector("[data-eo-face-block]");
            var guidedStart = needsFaceConfirmation();
            if (guidedStart) {
                var looseRock = rockSelect && rockSelect.selectedOptions && rockSelect.selectedOptions[0]
                    && rockSelect.selectedOptions[0].textContent.trim().toLowerCase() === "рыхлая порода";
                var fields = [
                    [pointMode() ? null : horizonInput, "Укажите горизонт", function (value) { return /^[0-9]+$/.test(value); }],
                    [pointMode() || looseRock ? null : blockInput, "Укажите блок", function (value) { return /^[0-9]+$/.test(value); }],
                    [rockSelect, "Выберите породу", Boolean]
                ];
                var firstInvalid = null;
                fields.forEach(function (field) {
                    var control = field[0];
                    if (control && !field[2](control.value)) {
                        control.setAttribute("aria-invalid", "true");
                        if (!firstInvalid) firstInvalid = field;
                    }
                });
                if (firstInvalid) {
                    firstInvalid[0].focus();
                    showExcavatorNotice(firstInvalid[1]);
                    return;
                }
                if (!ids.length) {
                    if (dumpChoiceButtons.length) dumpChoiceButtons[0].focus();
                    showExcavatorNotice("Выберите хотя бы одну точку разгрузки");
                    return;
                }
                if (appliedExcavatorSettingsSnapshot === currentExcavatorSettingsSnapshot()
                    && ids.every(function (id) { return persistedDumpPointIds[id]; })) {
                    recordFaceConfirmation();
                    faceConfirmed = true;
                    updateApplySettingsState();
                    activateTab("trucks");
                    return;
                }
            }
            if (!settingsUrl || !rockSelect || !ids.length) {
                playExcavatorSound("action_error");
                showExcavatorNotice("Выберите породу и хотя бы одну точку разгрузки");
                setApplySettingsLabel("Применить настройки");
                return;
            }
            var payload = {
                client_action_id: generateClientActionId("excavator-settings"),
                shift_id: shiftId,
                rock_type_id: rockSelect.value || "",
                dump_point_ids: ids,
                loading_source: pointMode() ? "point" : "face",
                loading_point_id: pointMode() ? selectedLoadingPoint().value : "",
                loading_point: pointMode() ? selectedLoadingPoint().textContent : "",
                loading_horizon: !pointMode() && horizonInput ? horizonInput.value : "",
                loading_block: !pointMode() && blockInput ? blockInput.value : ""
            };
            invalidateExcavatorWorkRefresh();
            setFaceSettingsPending(true);
            applySettings.disabled = true;
            applySettings.classList.add("is-pending");
            applySettings.setAttribute("aria-disabled", "true");
            setApplySettingsLabel("Сохраняю");
            var previousFace = JSON.parse(appliedExcavatorSettingsSnapshot || "{}");
            var movesPoint = Boolean(previousFace.loadingPoint || payload.loading_point)
                && Boolean(previousFace.loadingPoint || previousFace.loadingHorizon)
                && Boolean(payload.loading_point || payload.loading_horizon)
                && (previousFace.loadingPointId || "") !== payload.loading_point_id;
            var movesFace = movesPoint || (previousFace.loadingHorizon && payload.loading_horizon
                && previousFace.loadingHorizon !== normalizeFaceSetting(payload.loading_horizon))
                || (previousFace.loadingBlock && payload.loading_block
                    && previousFace.loadingBlock !== normalizeFaceSetting(payload.loading_block));
            var transfer = movesFace && Array.from(downtimeReasonButtons).find(function (button) {
                return button.dataset.eoReasonName === "Перегон экскаватора";
            });
            if (transfer) {
                payload.automatic_downtime_reason_id = transfer.dataset.eoDowntimeReasonId;
                payload.automatic_downtime_reason_name = transfer.dataset.eoReasonName;
            }
            queueExcavatorFieldEvent("excavator.work_context.changed", payload, {
                idPrefix: "excavator-settings",
                localDowntimeIdFromEvent: Boolean(transfer),
                dependencyTypes: ["excavator.work_context.changed"]
            }).then(function (event) {
                playExcavatorVoice("action_ok", "voice_face_settings_saved");
                applyLocalFaceContext(payload);
                if (transfer) {
                    projectAutomaticTransfer(event);
                    refreshLocalDowntime();
                }
                if (guidedStart) {
                    recordFaceConfirmation();
                    faceConfirmed = true;
                }
                setFaceSettingsPending(false);
                applySettings.classList.remove("is-pending");
                updateApplySettingsState();
                activateTab(transfer && !guidedStart ? "events" : "trucks");
            }, function (error) {
                playExcavatorVoice("action_error", "voice_action_failed");
                setFaceSettingsPending(false);
                applySettings.classList.remove("is-pending");
                updateApplySettingsState();
                showExcavatorNotice(error.message || "Настройки не сохранены");
            });
        });
    }

    function parseShiftNumber(value) {
        var normalized = String(value || "").trim().replace(/\s+/g, "").replace(",", ".");
        if (!normalized) return null;
        var parsed = Number(normalized);
        return Number.isFinite(parsed) ? parsed : NaN;
    }

    function clearShiftErrors() {
        if (shiftFormError) {
            shiftFormError.hidden = true;
            shiftFormError.textContent = "";
        }
        shell.querySelectorAll("[data-eo-shift-field]").forEach(function (field) {
            field.classList.remove("has-error");
        });
        shell.querySelectorAll("[data-eo-shift-field-error]").forEach(function (node) {
            node.textContent = "";
        });
    }

    function showShiftErrors(message, fieldErrors) {
        playExcavatorVoice("action_error", "voice_action_failed");
        clearShiftErrors();
        if (shiftFormError) {
            shiftFormError.textContent = compactExcavatorNotice(message || "Проверьте показания.");
            shiftFormError.hidden = false;
        }
        Object.keys(fieldErrors || {}).forEach(function (name) {
            var field = shell.querySelector('[data-eo-shift-field="' + name + '"]');
            var errorNode = shell.querySelector('[data-eo-shift-field-error="' + name + '"]');
            if (field) field.classList.add("has-error");
            if (errorNode) errorNode.textContent = fieldErrors[name];
        });
        var firstErrorField = shell.querySelector("[data-eo-shift-field].has-error");
        var firstErrorInput = firstErrorField ? firstErrorField.querySelector("input") : null;
        window.requestAnimationFrame(function () {
            if (firstErrorInput) {
                try {
                    firstErrorInput.focus({preventScroll: true});
                } catch (error) {
                    firstErrorInput.focus();
                }
            }
        });
    }

    function calculatedShiftFuelLiters() {
        var percent = parseShiftNumber(shiftFuelInput && shiftFuelInput.value);
        var capacity = parseShiftNumber(shiftFuelInput && shiftFuelInput.dataset.eoFuelCapacity);
        if (percent === null || Number.isNaN(percent) || capacity === null || Number.isNaN(capacity)) {
            return null;
        }
        return Math.round(capacity * percent / 100);
    }

    function updateShiftFuelLiters() {
        if (!shiftFuelLiters) return;
        var liters = calculatedShiftFuelLiters();
        shiftFuelLiters.textContent = liters === null ? "—" : String(liters);
    }

    function validateShiftReadings(showErrors) {
        var errors = {};
        var fuel = parseShiftNumber(shiftFuelInput && shiftFuelInput.value);
        var hours = parseShiftNumber(shiftHoursInput && shiftHoursInput.value);
        var startHours = parseShiftNumber(shiftHoursInput && shiftHoursInput.dataset.eoStartEngineHours);
        if (fuel === null || Number.isNaN(fuel)) errors.fuel = "Укажите корректное число.";
        else if (fuel < 0) errors.fuel = "Значение не может быть меньше нуля.";
        else if (!Number.isInteger(fuel)) errors.fuel = "Укажите целое количество процентов.";
        else if (fuel > 100 && !isShiftCloseAction()) errors.fuel = "Укажите значение от 0 до 100%.";
        if (hours === null || Number.isNaN(hours)) errors.engine_hours = "Укажите корректное число.";
        else if (hours < 0) errors.engine_hours = "Значение не может быть меньше нуля.";
        else if (!Number.isInteger(hours)) errors.engine_hours = "Укажите целое число без точки и запятой.";
        if (showErrors) {
            if (Object.keys(errors).length) showShiftErrors("Проверьте показания.", errors);
            else clearShiftErrors();
        }
        return { valid: Object.keys(errors).length === 0, fuel: fuel, fuelLiters: calculatedShiftFuelLiters(), hours: hours, startHours: startHours, errors: errors };
    }

    function updateShiftActionState() {
        var validation = validateShiftReadings(false);
        if (!shiftButton || shiftButton.classList.contains("is-pending")) return;
        if (typeof window.isAppRoleReadonly === "function" && window.isAppRoleReadonly()) return;
        var isSoftBlocked = shiftServerBlocked || !validation.valid;
        shiftButton.disabled = false;
        shiftButton.dataset.eoShiftReadingsValid = validation.valid ? "true" : "false";
        shiftButton.setAttribute("aria-disabled", isSoftBlocked ? "true" : "false");
        shiftButton.setAttribute(
            "aria-label",
            shiftServerBlocked
                ? (shiftBlockMessage || "Смена сейчас недоступна")
                : validation.valid
                    ? (isShiftCloseAction()
                        ? "Удерживайте 1 секунду, чтобы закрыть смену"
                        : "Удерживайте 1 секунду, чтобы начать смену")
                    : "Заполните показания. Нажмите, чтобы увидеть подсказку"
        );
    }

    var shiftConfirmation = null;
    var shiftConfirmationRequesting = false;

    function hideShiftConfirmation() {
        shiftConfirmation = null;
        shiftConfirmationRequesting = false;
        if (shiftConfirmationModal) shiftConfirmationModal.hidden = true;
        if (shiftConfirmationAccept) shiftConfirmationAccept.disabled = false;
        if (document.body) document.body.classList.remove("modal-open");
    }

    function renderShiftConfirmationWarnings(warnings) {
        if (!shiftConfirmationWarnings) return;
        while (shiftConfirmationWarnings.firstChild) {
            shiftConfirmationWarnings.removeChild(shiftConfirmationWarnings.firstChild);
        }
        (Array.isArray(warnings) ? warnings : []).forEach(function (warning) {
            var item = document.createElement("li");
            var title = document.createElement("strong");
            var message = document.createElement("span");
            item.dataset.warningCode = String(warning.code || "warning");
            title.textContent = String(warning.title || "Проверьте показание");
            message.textContent = String(warning.message || "Проверьте введённое значение.");
            item.appendChild(title);
            item.appendChild(message);
            shiftConfirmationWarnings.appendChild(item);
        });
    }

    function showShiftConfirmation(payload, actionKey, eventId) {
        if (!shiftConfirmationModal) {
            showShiftErrors(payload.error || "Проверьте показания.", {});
            return;
        }
        clearShiftErrors();
        shiftConfirmation = {
            eventId: eventId || "",
            token: String(payload.confirmation_token || ""),
            actionKey: actionKey,
            warnings: Array.isArray(payload.warnings) ? payload.warnings : []
        };
        renderShiftConfirmationWarnings(shiftConfirmation.warnings);
        shiftConfirmationModal.hidden = false;
        if (document.body) document.body.classList.add("modal-open");
        window.requestAnimationFrame(function () {
            if (shiftConfirmationBack) shiftConfirmationBack.focus({preventScroll: true});
        });
    }

    shell.addEventListener("excavator-local-shift-changed", function () {
        var active = ledger && ledger.currentShift();
        if (active && (active.opening_refusal || "") !== (shiftScreen.dataset.eoOpeningRefusal || "")) {
            projectLocalShift();
        }
    });

    if (shiftOpeningReviewButton) shiftOpeningReviewButton.addEventListener("click", function () {
        var active = ledger && ledger.currentShift();
        if (!active || shiftOpeningReviewButton.disabled || shiftOpeningReviewButton.hidden || !fieldOutbox) return;
        if (typeof window.isAppRoleReadonly === "function" && window.isAppRoleReadonly()) return;
        shiftOpeningReviewButton.disabled = true;
        fieldOutbox.reconcileRejectedOpening(active.open_event_id).catch(function (error) {
            renderShiftOpeningReview(ledger.currentShift(), window.eoExcavatorTransportEvents);
            showExcavatorNotice(error.message || "Не удалось сохранить сверку открытия смены.");
        });
    });

    if (shiftCloseReviewButton) shiftCloseReviewButton.addEventListener("click", function () {
        if (shiftCloseReview) showShiftConfirmation(shiftCloseReview.transport_result, "", shiftCloseReview.event_id);
    });

    [shiftFuelInput, shiftHoursInput].forEach(function (input) {
        if (!input) return;
        input.addEventListener("input", function () {
            hideShiftConfirmation();
            if (shiftScreen) shiftScreen.dataset.eoShiftDirty = "true";
            clearShiftErrors();
            updateShiftFuelLiters();
            updateShiftActionState();
        });
    });

    updateShiftFuelLiters();
    updateShiftActionState();

    var shiftPendingActionKey = "";
    var shiftPendingActionId = "";
    var shiftOtherRoleConfirmed = false;

    function resetShiftSubmissionUi(action) {
        shiftConfirmationRequesting = false;
        if (shiftConfirmationAccept) shiftConfirmationAccept.disabled = false;
        shiftButton.disabled = false;
        shiftButton.classList.remove("is-pending");
        if (shiftLabel) {
            shiftLabel.textContent = action === "close" ? "Закрыть смену" : "Начать смену";
        }
        updateShiftActionState();
    }

    function submitExcavatorShiftAction(options) {
        options = options || {};
        if (!shiftButton) {
            return Promise.resolve(false);
        }
        if (!ledger || !fieldOutbox) {
            showExcavatorNotice("Локальное хранилище недоступно");
            return Promise.resolve(false);
        }
        if (
            !shiftUrl
            || shiftButton.disabled
            || shiftButton.classList.contains("is-pending")
            || shiftServerBlocked
            || (typeof window.isAppRoleReadonly === "function" && window.isAppRoleReadonly())
        ) {
            return Promise.resolve(false);
        }
        var action = shiftButton.dataset.eoShiftAction || "toggle";
        var validation = validateShiftReadings(true);
        if (!validation.valid) {
            return Promise.resolve(false);
        }
        /* Одна открытая смена на сотрудника: смена в другой роли ещё открыта —
           после удержания спрашиваем «Завершить её и начать?», как у водителя,
           диспетчера и мастера; «да» добавляет подтверждение в запрос. */
        var otherRoleQuestion = action !== "close" ? (shiftButton.dataset.otherRoleShiftQuestion || "") : "";
        if (otherRoleQuestion && !shiftOtherRoleConfirmed && typeof window.openAppConfirmDialog === "function") {
            resetShiftHold();
            window.openAppConfirmDialog(otherRoleQuestion, function () {
                shiftOtherRoleConfirmed = true;
                submitExcavatorShiftAction();
            }, 0, shiftButton.dataset.otherRoleShiftAccept || "Завершить и начать");
            return Promise.resolve(false);
        }
        var shiftActionKey = [
            action,
            shell.dataset.eoShiftExcavatorId || shell.dataset.eoCurrentExcavatorId || "",
            shell.querySelector("[data-eo-shift-fuel]") ? shell.querySelector("[data-eo-shift-fuel]").value : "",
            shell.querySelector("[data-eo-shift-engine-hours]") ? shell.querySelector("[data-eo-shift-engine-hours]").value : ""
        ].join(":");
        if (options.expectedActionKey && options.expectedActionKey !== shiftActionKey) {
            hideShiftConfirmation();
            showShiftErrors("Показания изменились. Проверьте их и повторите закрытие смены.", {});
            return Promise.resolve(false);
        }
        if (shiftPendingActionKey !== shiftActionKey || !shiftPendingActionId) {
            shiftPendingActionKey = shiftActionKey;
            shiftPendingActionId = generateClientActionId("excavator-shift");
        }
        var payload = {
            action: action,
            confirm_face_on_start: action === "open",
            client_action_id: shiftPendingActionId,
            shift_id: shell.dataset.nativeShiftId || "",
            excavator_id: shell.dataset.eoShiftExcavatorId || shell.dataset.eoCurrentExcavatorId || "",
            fuel_percent: shell.querySelector("[data-eo-shift-fuel]") ? shell.querySelector("[data-eo-shift-fuel]").value : "",
            fuel: validation.fuelLiters === null ? "" : String(validation.fuelLiters),
            engine_hours: shell.querySelector("[data-eo-shift-engine-hours]") ? shell.querySelector("[data-eo-shift-engine-hours]").value : "",
            close_other_role_shift: !!shiftOtherRoleConfirmed
        };
        if (options.confirmationToken) {
            payload.confirmation_token = String(options.confirmationToken);
        }
        shiftOtherRoleConfirmed = false;
        resetShiftHold();
        shiftButton.disabled = true;
        shiftButton.classList.add("is-pending");
        if (shiftLabel) {
            shiftLabel.textContent = action === "close" ? "Закрываем смену" : "Открываем смену";
        }
        var shiftRequest = action === "close"
            ? queueExcavatorFieldEvent("excavator.shift.closed", {
                shift_id: Number(payload.shift_id || 0),
                excavator_id: Number(payload.excavator_id || 0),
                fuel_percent: payload.fuel_percent,
                fuel: payload.fuel,
                engine_hours: payload.engine_hours,
                confirmation_token: payload.confirmation_token || ""
            }, {
                idPrefix: "excavator-shift-close",
                noDependency: true
            }).then(function (event) { return {ok: true, local_saved: true, event_id: event.event_id}; })
            : shell.dataset.crewSlot ? fetch(shiftUrl, {
                method: "POST", credentials: "same-origin", cache: "no-store",
                headers: {"Content-Type": "application/json", "X-CSRFToken": csrfToken, "Accept": "application/json"},
                body: JSON.stringify(Object.assign({}, payload, {crew_slot_id: shell.dataset.crewSlot}))
            }).then(function (response) {
                return response.json().then(function (result) {
                    if (!response.ok || !result.ok) throw result;
                    return result;
                });
            }).catch(function (error) {
                if (error && error.error) throw error;
                throw new Error("Сервер не подтвердил начало смены. Проверьте связь и обновите экран.");
            })
            : queueExcavatorFieldEvent("excavator.shift.opened", Object.assign({}, payload, {
                shift_type: shell.dataset.eoAssignmentShiftType,
                assignment_id: Number(shell.dataset.eoStartAssignmentId || 0) || null
            }), {idPrefix: "excavator-shift-open", noDependency: true})
                .then(function (event) { return {ok: true, local_saved: true, event_id: event.event_id}; });
        return shiftRequest.then(function (result) {
            hideShiftConfirmation();
            playExcavatorVoice(
                action === "close" ? "shift_end" : "shift_start",
                action === "close" ? "voice_shift_closed" : "voice_shift_opened"
            );
            shiftPendingActionKey = "";
            shiftPendingActionId = "";
            if (shiftScreen) shiftScreen.dataset.eoShiftDirty = "false";
            clearShiftErrors();
            if (result && result.local_saved) {
                if (action === "close") {
                    applyLocalShiftClose();
                } else {
                    projectLocalShift();
                    activateTab("face");
                }
                return true;
            }
            if (action === "open") {
                var nextTab = result.confirm_face_on_start ? "face" : "trucks";
                shell.dataset.eoActiveTab = nextTab;
                rememberExcavatorTab(nextTab);
            }
            if (window.AppRealtime && typeof window.AppRealtime.wake === "function") {
                try {
                    window.AppRealtime.wake("excavator_shift_saved");
                } catch (error) {
                    /* Сервер уже сохранил смену; realtime только ускоряет обновление. */
                }
            }
            return refreshExcavatorWorkFromServer({
                preserveTab: true,
                pendingOwner: "shift",
                suppressAssignmentAlert: true
            }).then(function (applied) {
                if (!applied) {
                    window.location.reload();
                }
            }, function () {
                window.location.reload();
            });
        }, function (error) {
            if (error && error.confirmation_required === true && error.confirmation_token) {
                resetShiftSubmissionUi(action);
                showShiftConfirmation(error, shiftActionKey);
                return false;
            }
            hideShiftConfirmation();
            /* Экран отрисован до того, как в другой роли открыли смену:
               сервер сам прислал вопрос — задаём его и повторяем с ответом. */
            var otherRole = error && error.code === "other_role_shift_open" ? error.other_role_shift : null;
            if (otherRole && otherRole.question && typeof window.openAppConfirmDialog === "function") {
                resetShiftSubmissionUi(action);
                shiftButton.dataset.otherRoleShiftQuestion = otherRole.question;
                shiftButton.dataset.otherRoleShiftAccept = otherRole.accept_label || "Завершить и начать";
                window.openAppConfirmDialog(otherRole.question, function () {
                    shiftOtherRoleConfirmed = true;
                    submitExcavatorShiftAction();
                }, 0, otherRole.accept_label || "Завершить и начать");
                return false;
            }
            showShiftErrors(error.error || error.message || "Смена не сохранена", error.field_errors || {});
            resetShiftSubmissionUi(action);
            return false;
        });
    }

    if (shiftConfirmationBack) {
        shiftConfirmationBack.addEventListener("click", function () {
            var firstWarning = shiftConfirmation && shiftConfirmation.warnings.length
                ? shiftConfirmation.warnings[0]
                : null;
            var fieldName = firstWarning ? String(firstWarning.field || "") : "";
            var input = fieldName === "fuel" ? shiftFuelInput : shiftHoursInput;
            hideShiftConfirmation();
            if (input) input.focus({preventScroll: true});
        });
    }

    if (shiftConfirmationAccept) {
        shiftConfirmationAccept.addEventListener("click", function () {
            if (!shiftConfirmation || shiftConfirmationRequesting) return;
            var confirmation = shiftConfirmation;
            shiftConfirmationRequesting = true;
            shiftConfirmationAccept.disabled = true;
            shiftConfirmationModal.hidden = true;
            if (document.body) document.body.classList.remove("modal-open");
            if (confirmation.eventId) {
                fieldOutbox.confirmShiftClose(confirmation.eventId, confirmation.token).then(function () {
                    hideShiftConfirmation();
                    if (shiftCloseReviewButton) shiftCloseReviewButton.hidden = true;
                    showExcavatorNotice("Подтверждение сохранено.");
                }).catch(function (error) {
                    hideShiftConfirmation();
                    showExcavatorNotice(error.message || "Подтверждение не удалось сохранить.");
                });
                return;
            }
            submitExcavatorShiftAction({
                confirmationToken: confirmation.token,
                expectedActionKey: confirmation.actionKey
            });
        });
    }

    if (shiftButton) {
        shiftHoldController = window.MobileShiftHold.bind(shiftButton, {
            holdMs: currentShiftHoldMs,
            readyLabel: function () {
                return isShiftCloseAction() ? "Закрыть смену" : "Начать смену";
            },
            canStart: function () {
                return !shiftServerBlocked && validateShiftReadings(false).valid;
            },
            onBlockedPress: function () {
                if (shiftServerBlocked) {
                    playExcavatorVoice("action_error", "voice_action_failed");
                    showExcavatorNotice(shiftBlockMessage || "Смена сейчас недоступна.");
                    return;
                }
                validateShiftReadings(true);
            },
            onShortPress: function () {
                showExcavatorNotice(
                    isShiftCloseAction()
                        ? "Удерживайте 1 секунду, чтобы закрыть смену."
                        : "Удерживайте 1 секунду, чтобы начать смену."
                );
            },
            onComplete: submitExcavatorShiftAction
        });
    }

    if (closeEvent) {
        closeEvent.addEventListener("click", function (event) {
            event.preventDefault();
            if (
                downtimeActionPending
                || closeEvent.disabled
                || closeEvent.getAttribute("aria-disabled") === "true"
                || !downtimeCard
                || !downtimeCard.dataset.eoActiveDowntimeId
            ) return;

            invalidateExcavatorWorkRefresh();
            downtimeStatusSyncGeneration += 1;
            downtimeActionPending = true;
            closeEvent.disabled = true;
            closeEvent.classList.add("is-pending");
            closeEvent.setAttribute("aria-disabled", "true");
            if (closeEventLabel) closeEventLabel.textContent = "Завершаю";

            postDowntimeAction({
                action: "close",
                client_action_id: generateClientActionId("excavator-downtime-close")
            }).then(function (payload) {
                playExcavatorVoice("action_ok", "voice_downtime_finished");
                clearActiveDowntime(payload);
                refreshLocalDowntime();
                if (window.AppRealtime && typeof window.AppRealtime.wake === "function") {
                    try {
                        window.AppRealtime.wake("excavator_downtime_closed");
                    } catch (error) {
                        /* Серверный результат не откатывается из-за realtime-уведомления. */
                    }
                }
            }, function (error) {
                playExcavatorVoice("action_error", "voice_action_failed");
                showExcavatorNotice(error.message || "Простой не завершен");
                var canRetry = !!(
                    downtimeCard
                    && downtimeCard.dataset.eoActiveDowntimeId
                    && eventsScreen
                    && eventsScreen.dataset.eoDowntimeAvailable === "true"
                );
                closeEvent.disabled = !canRetry;
                closeEvent.classList.remove("is-pending");
                closeEvent.setAttribute("aria-disabled", canRetry ? "false" : "true");
                closeEvent.setAttribute("aria-label", canRetry ? "Завершить активный простой" : "Нет активного простоя");
                if (closeEventLabel) closeEventLabel.textContent = "Завершить простой";
            }).finally(function () {
                downtimeActionPending = false;
            });
        });
    }

    startDowntimeTimer({
        active: !!(downtimeCard && downtimeCard.dataset.eoActiveDowntimeId),
        reason_id: downtimeCard ? downtimeCard.dataset.eoActiveReasonId : "",
        active_counts_towards_shift: !!(downtimeCard && downtimeCard.dataset.eoActiveCountsTowardsShift === "true"),
        shift_total_seconds: downtimeCard ? downtimeCard.dataset.eoShiftDowntimeSeconds : 0
    });
    if (logoutButton) {
        window.MobileShiftHold.bind(logoutButton, {
            holdMs: logoutHoldMs,
            readyLabel: "Выйти",
            onShortPress: function () {
                showExcavatorNotice("Удерживайте кнопку");
            },
            onComplete: function () {
                logoutButton.classList.add("is-pending");
                logoutButton.disabled = true;
                if (logoutLabel) logoutLabel.textContent = "Выходим";
                var logoutUrl = logoutButton.dataset.eoLogoutUrl || "/logout/";
                if (typeof window.navigateAfterNativeConnectionStop === "function") {
                    window.navigateAfterNativeConnectionStop(logoutUrl);
                    return;
                }
                var stopPromise = window.NativeBackgroundConnection
                    && typeof window.NativeBackgroundConnection.stop === "function"
                    ? window.NativeBackgroundConnection.stop()
                    : null;
                Promise.resolve(stopPromise).finally(function () {
                    window.location.href = logoutUrl;
                });
            }
        });
    }
    if (selectedTruck && !canTruckLoad(selectedTruck)) {
        selectedTruck.classList.remove("is-selected");
        selectedTruck = null;
        if (assignmentInput) {
            assignmentInput.value = "";
        }
    }
    pickFirstActiveTruck();
    projectLocalShift();
    if (restoredFaceContext) {
        applyLocalFaceContext(restoredFaceContext);
        if (needsFaceConfirmation()) {
            faceConfirmed = true;
        }
        updateApplySettingsState();
    }
    // Copy only edited controls. The new server settings remain the baseline
    // for loads until the operator explicitly applies the draft.
    shell.captureWorkDrafts = function () {
        var draft = {};
        if (shiftScreen && (shiftScreen.dataset.eoShiftDirty === "true"
                || (shiftFormError && !shiftFormError.hidden) || shiftScreen.querySelector(".has-error"))) {
            draft.shift = {
                fuel: shiftFuelInput.value, hours: shiftHoursInput.value,
                error: shiftFormError && !shiftFormError.hidden ? shiftFormError.textContent : "",
                fields: {}
            };
            shiftScreen.querySelectorAll("[data-eo-shift-field-error]").forEach(function (node) {
                if (node.textContent) draft.shift.fields[node.dataset.eoShiftFieldError] = node.textContent;
            });
        }
        if (faceScreen && faceScreen.dataset.eoFaceDirty === "true") {
            var baseline = JSON.parse(appliedExcavatorSettingsSnapshot || "{}");
            var edited = JSON.parse(currentExcavatorSettingsSnapshot());
            draft.face = {};
            Object.keys(edited).forEach(function (key) {
                if (JSON.stringify(edited[key]) !== JSON.stringify(baseline[key])) draft.face[key] = edited[key];
            });
        }
        return draft.shift || draft.face ? draft : null;
    };
    function restoreShiftDraft(shift) {
        shiftFuelInput.value = shift.fuel;
        shiftHoursInput.value = shift.hours;
        shiftScreen.dataset.eoShiftDirty = "true";
        if (shiftFormError && shift.error) {
            shiftFormError.textContent = shift.error;
            shiftFormError.hidden = false;
        }
        shiftScreen.querySelectorAll("[data-eo-shift-field-error]").forEach(function (node) {
            var error = shift.fields[node.dataset.eoShiftFieldError];
            if (!error) return;
            node.textContent = error;
            node.closest("[data-eo-shift-field]").classList.add("has-error");
        });
        updateShiftFuelLiters();
        updateShiftActionState();
    }
    function restoreFaceDraft(face) {
        function restoreField(selector, value) {
            var input = shell.querySelector(selector);
            if (!input || value === undefined) return;
            if (input.options && !Array.from(input.options).some(function (option) { return option.value === value; })) return;
            input.value = value;
        }
        restoreField("[data-eo-loading-source]", face.loadingPointId);
        restoreField("[data-eo-face-horizon]", face.loadingHorizon);
        restoreField("[data-eo-face-block]", face.loadingBlock);
        restoreField("[data-eo-rock-select]", face.rockTypeId);
        syncCoordinateControls();
        if (face.dumpPointIds) {
            replaceDraftDumpPointIds(face.dumpPointIds);
            syncDumpPointInputs();
        }
        faceDraftTouched = true;
        updateApplySettingsState();
    }
    if (drafts && drafts.shift) restoreShiftDraft(drafts.shift);
    if (drafts && drafts.face) restoreFaceDraft(drafts.face);
    activateTab(restoredExcavatorTab(shell.dataset.eoActiveTab || "trucks"));
}
});
