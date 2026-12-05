(function () {
    "use strict";

    var modal = null;
    var content = null;
    var subtitle = null;
    var opener = null;
    var inFlight = null;
    var requestGeneration = 0;
    var refreshQueued = false;
    var refreshTimer = 0;
    var retryScheduled = false;
    var requestTimeoutMs = 8000;
    var retryDelayMs = 15000;
    var historyOwned = false;
    var closing = false;
    var OPEN_STATE_KEY = "eoHourlyReport";

    function shell() {
        return document.querySelector("[data-eo-shell]");
    }

    function currentExcavatorId() {
        var current = shell();
        return current ? String(current.dataset.eoCurrentExcavatorId || "") : "";
    }

    function cacheKey() {
        return "eo-hourly-report-v3:" + currentExcavatorId();
    }

    function safeCacheRead() {
        try {
            var value = localStorage.getItem(cacheKey());
            var payload = value ? JSON.parse(value) : null;
            return payload && payload.schema_version === 2 && Array.isArray(payload.hours) ? payload : null;
        } catch (error) {
            return null;
        }
    }

    function safeCacheWrite(payload) {
        try {
            localStorage.setItem(cacheKey(), JSON.stringify(payload));
        } catch (error) {}
    }

    function clearNode(node) {
        while (node && node.firstChild) node.removeChild(node.firstChild);
    }

    function element(tag, className, text) {
        var node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined) node.textContent = String(text);
        return node;
    }

    function renderState(message) {
        clearNode(content);
        content.appendChild(element("div", "eo-hourly-report__state", message));
    }

    function appendCell(row, tag, text, className, scope) {
        var cell = element(tag, className || "", text);
        if (scope) cell.scope = scope;
        row.appendChild(cell);
        return cell;
    }

    function tripWord(count) {
        var value = Math.abs(Number(count) || 0) % 100;
        var tail = value % 10;
        if (value > 10 && value < 20) return "рейсов";
        if (tail === 1) return "рейс";
        if (tail > 1 && tail < 5) return "рейса";
        return "рейсов";
    }

    function renderDowntimeSection(hour) {
        if (!Object.prototype.hasOwnProperty.call(hour, "downtimes")) return null;
        var downtime = hour.downtimes || {};
        var rows = Array.isArray(downtime.rows) ? downtime.rows : [];
        var section = element("section", "eo-hourly-report__downtimes");
        section.setAttribute("aria-label", hour.title + ": простои");

        var header = element("header", "eo-hourly-report__downtime-header");
        header.appendChild(element("strong", "", "Простои"));
        header.appendChild(element(
            "span",
            "eo-hourly-report__downtime-total",
            downtime.total_label || "0 мин"
        ));
        section.appendChild(header);

        if (!rows.length) {
            section.appendChild(element("p", "eo-hourly-report__downtime-empty", "Простоев нет"));
            return section;
        }

        var list = element("div", "eo-hourly-report__downtime-list");
        rows.forEach(function (downtimeRow) {
            var row = element("div", "eo-hourly-report__downtime-row");
            row.appendChild(element("span", "", downtimeRow.reason));
            row.appendChild(element("strong", "", downtimeRow.duration_label));
            list.appendChild(row);
        });
        section.appendChild(list);
        return section;
    }

    function renderHourBlock(hour) {
        var period = hour.period;
        var rows = hour.rows || [];
        var belazTotal = Number(hour.totals && hour.totals.belaz) || 0;
        var nhlTotal = Number(hour.totals && hour.totals.nhl) || 0;
        var showNhl = nhlTotal > 0;
        var classifiedTotal = Number(hour.totals && hour.totals.trip_count) || 0;
        var unknownTotal = Number(hour.unclassified_trip_count) || 0;
        var accentClass = hour.code === "current" ? "is-current-hour" : "is-previous-hour";
        var block = element("section", "eo-hourly-report__hour " + accentClass);
        if (!showNhl) block.classList.add("is-no-nhl");
        block.setAttribute("aria-label", hour.title + " " + period.label);

        var heading = element("header", "eo-hourly-report__hour-header");
        var headingText = element("div", "eo-hourly-report__hour-heading");
        headingText.appendChild(element("strong", "", hour.title));
        var interval = element("time", "", period.label);
        interval.dateTime = period.start || "";
        headingText.appendChild(interval);
        heading.appendChild(headingText);
        heading.appendChild(element(
            "span",
            "eo-hourly-report__hour-total",
            classifiedTotal + " " + tripWord(classifiedTotal)
        ));
        block.appendChild(heading);

        if (hour.is_empty) {
            block.appendChild(element(
                "p",
                "eo-hourly-report__hour-empty",
                hour.server_coverage === false ? "На телефоне за этот час рейсов нет" : "За этот час рейсов нет"
            ));
        } else if (!rows.length) {
            block.appendChild(element(
                "p",
                "eo-hourly-report__hour-empty is-incomplete",
                "Есть отправки, но тип техники требует уточнения"
            ));
        } else {
            var table = element("table", "eo-hourly-report__table");
            table.setAttribute("aria-label", hour.title + ": отправки по назначенным точкам и типам самосвалов");
            var colgroup = document.createElement("colgroup");
            colgroup.appendChild(document.createElement("col"));
            colgroup.appendChild(document.createElement("col"));
            if (showNhl) colgroup.appendChild(document.createElement("col"));
            table.appendChild(colgroup);

            var thead = document.createElement("thead");
            var header = document.createElement("tr");
            appendCell(header, "th", "Куда отправлены", "", "col");
            appendCell(header, "th", "БелАЗ", "", "col");
            if (showNhl) appendCell(header, "th", "NHL", "", "col");
            thead.appendChild(header);
            table.appendChild(thead);

            var tbody = document.createElement("tbody");
            rows.forEach(function (hourRow) {
                var row = document.createElement("tr");
                appendCell(row, "th", hourRow.dump_point, "", "row");
                appendCell(row, "td", hourRow.belaz || "—");
                if (showNhl) appendCell(row, "td", hourRow.nhl || "—");
                tbody.appendChild(row);
            });
            table.appendChild(tbody);

            var tfoot = document.createElement("tfoot");
            var totalRow = element("tr", "eo-hourly-report__total-row");
            appendCell(totalRow, "th", "Итого", "", "row");
            appendCell(totalRow, "td", belazTotal);
            if (showNhl) appendCell(totalRow, "td", nhlTotal);
            tfoot.appendChild(totalRow);
            table.appendChild(tfoot);
            block.appendChild(table);
        }

        if (unknownTotal) {
            block.appendChild(element(
                "p",
                "eo-hourly-report__unknown",
                unknownTotal + " " + tripWord(unknownTotal) + " требуют уточнения типа самосвала"
            ));
        }
        if (hour.server_coverage === false) {
            block.appendChild(element("p", "eo-hourly-report__note", "Данные сервера за этот час ещё не получены."));
        }
        var downtimeSection = renderDowntimeSection(hour);
        if (downtimeSection) block.appendChild(downtimeSection);
        return block;
    }

    function renderCurrentReport(snapshot, state) {
        var ledger = window.eoExcavatorLocalShiftLedger;
        if (!ledger || !ledger.currentShift()) {
            renderPayload(snapshot, state);
            return Promise.resolve(Boolean(snapshot));
        }
        var generation = requestGeneration;
        return ledger.hourlyReport(snapshot).then(function (payload) {
            if (generation !== requestGeneration || !modal || modal.hidden) return false;
            if (!snapshot) payload.excavator.name = window.document.querySelector(".eo-equipment-label")?.textContent.trim() || "Экскаватор";
            renderPayload(payload, state === "ready" ? state : "local");
            return true;
        }).catch(function () {
            if (snapshot && generation === requestGeneration) renderPayload(snapshot, state);
            return Boolean(snapshot);
        });
    }

    function renderPayload(payload, state) {
        if (!modal || modal.hidden || !payload || payload.schema_version !== 2 || !Array.isArray(payload.hours)) return;
        clearNode(content);
        subtitle.textContent = (payload.excavator ? payload.excavator.name : "Экскаватор")
            + " · " + (payload.work_date || "");

        if (state !== "ready") {
            var label = state === "refreshing" ? "Обновляем сводку" : "Сводка пока не обновилась";
            if (state === "offline") label = "Нет связи";
            if (state === "local") label = "Учёт на телефоне";
            var cachedAt = state === "local" && payload.server_generated_at
                ? "Серверные данные на " + new Date(payload.server_generated_at).toLocaleTimeString("ru-RU", {hour: "2-digit", minute: "2-digit"})
                : payload.freshness_label || "Время последнего обновления неизвестно";
            content.appendChild(element("p", "eo-hourly-report__offline", label + " · " + cachedAt.toLowerCase()));
        }

        payload.hours.forEach(function (hour) {
            content.appendChild(renderHourBlock(hour));
        });

        var meta = element("div", "eo-hourly-report__meta");
        meta.appendChild(element("span", "", "По времени погрузки"));
        var freshness = element("time", "", payload.freshness_label || "");
        freshness.dateTime = payload.generated_at || "";
        meta.appendChild(freshness);
        content.appendChild(meta);
    }

    function clearScheduledRefresh() {
        window.clearTimeout(refreshTimer);
        refreshTimer = 0;
        retryScheduled = false;
    }

    function scheduleReportRefresh(delay, retry) {
        clearScheduledRefresh();
        retryScheduled = retry;
        refreshTimer = window.setTimeout(function () { requestReport(); }, delay);
    }

    function scheduleHourRefresh(payload) {
        var currentHour = payload.hours.find(function (hour) { return hour.code === "current"; });
        if (!currentHour || !currentHour.period) return;
        var start = Date.parse(currentHour.period.start || "");
        var generated = Date.parse(payload.generated_at || "");
        if (!Number.isFinite(start) || !Number.isFinite(generated)) return;
        var delay = Math.max(1000, Math.min((start + 3600000) - generated + 750, 3600750));
        scheduleReportRefresh(delay, false);
    }

    function requestReport() {
        if (!modal || modal.hidden) return Promise.resolve(false);
        if (inFlight) {
            refreshQueued = true;
            return inFlight;
        }
        var url = modal.dataset.eoHourlyReportUrl;
        if (!url) {
            renderState("Почасовой отчёт временно недоступен");
            return Promise.resolve(false);
        }
        clearScheduledRefresh();
        var generation = ++requestGeneration;
        var controller = typeof AbortController === "function" ? new AbortController() : null;
        modal._eoHourlyAbortController = controller;
        modal.dataset.eoHourlyLoading = "true";
        var timeoutId;
        var responseDeadline = new Promise(function (resolve, reject) {
            timeoutId = window.setTimeout(function () {
                reject(new Error("Сводка пока не обновилась"));
                if (controller) controller.abort();
            }, requestTimeoutMs);
        });
        var responsePayload = fetch(url, {
            method: "GET",
            credentials: "same-origin",
            cache: "no-store",
            headers: {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
            signal: controller ? controller.signal : undefined
        }).then(function (response) {
            return response.json().catch(function () { return {}; }).then(function (payload) {
                if (!response.ok || !payload.ok) {
                    var error = new Error(payload.error || "Не удалось загрузить отчёт");
                    error.status = response.status;
                    throw error;
                }
                return payload;
            });
        });
        inFlight = Promise.race([responsePayload, responseDeadline]).then(function (payload) {
            if (generation !== requestGeneration || modal.hidden) return false;
            if (payload.schema_version !== 2 || !Array.isArray(payload.hours)) {
                throw new Error("Получена несовместимая версия почасового отчёта");
            }
            safeCacheWrite(payload);
            renderCurrentReport(payload, "ready");
            modal.dataset.eoHourlyState = "ready";
            if (refreshQueued) {
                scheduleReportRefresh(250, false);
            } else {
                scheduleHourRefresh(payload);
            }
            return true;
        }).catch(function (error) {
            if (error && error.name === "AbortError") return false;
            if (generation !== requestGeneration || modal.hidden) return false;
            var cached = safeCacheRead();
            var state = navigator.onLine === false ? "offline" : "stale";
            renderCurrentReport(cached, state).then(function (shown) {
                if (shown || requestGeneration !== generation || modal.hidden) return;
                renderState(state === "offline"
                    ? "Нет связи. Сохранённого отчёта пока нет."
                    : (error.message || "Почасовой отчёт временно недоступен"));
            });
            modal.dataset.eoHourlyState = cached ? state : "error";
            scheduleReportRefresh(retryDelayMs, true);
            return false;
        }).finally(function () {
            window.clearTimeout(timeoutId);
            if (generation !== requestGeneration) return;
            modal.dataset.eoHourlyLoading = "false";
            modal._eoHourlyAbortController = null;
            inFlight = null;
            refreshQueued = false;
        });
        return inFlight;
    }

    function setUnderlyingBlocked(blocked) {
        var current = shell();
        if (!current) return;
        if (blocked) {
            current.setAttribute("inert", "");
            current.setAttribute("aria-hidden", "true");
        } else {
            current.removeAttribute("inert");
            current.removeAttribute("aria-hidden");
        }
    }

    function onLiveUpdate(event) {
        if (modal && !modal.hidden) {
            setUnderlyingBlocked(true);
            if (!retryScheduled || event.type !== "operational-state-refresh-applied") {
                requestReport();
            }
        }
    }

    function onLocalChange() {
        renderCurrentReport(safeCacheRead(), "local");
    }

    function bindOpenLifecycle() {
        window.addEventListener("excavator-local-shift-changed", onLocalChange);
        window.addEventListener("online", onLiveUpdate);
        window.addEventListener("native-connectivity-resume", onLiveUpdate);
        window.addEventListener("operational-state-refresh-applied", onLiveUpdate);
    }

    function unbindOpenLifecycle() {
        window.removeEventListener("excavator-local-shift-changed", onLocalChange);
        window.removeEventListener("online", onLiveUpdate);
        window.removeEventListener("native-connectivity-resume", onLiveUpdate);
        window.removeEventListener("operational-state-refresh-applied", onLiveUpdate);
    }

    function finishClose() {
        if (!modal || modal.hidden) return;
        requestGeneration += 1;
        refreshQueued = false;
        if (modal._eoHourlyAbortController) modal._eoHourlyAbortController.abort();
        modal._eoHourlyAbortController = null;
        inFlight = null;
        clearScheduledRefresh();
        modal.hidden = true;
        modal.setAttribute("aria-hidden", "true");
        document.body.classList.remove("eo-hourly-report-open");
        setUnderlyingBlocked(false);
        unbindOpenLifecycle();
        historyOwned = false;
        closing = false;
        var focusTarget = document.querySelector("[data-eo-hourly-report-open]") || opener;
        if (focusTarget && typeof focusTarget.focus === "function") focusTarget.focus();
        opener = null;
    }

    function requestClose() {
        if (!modal || modal.hidden || closing) return;
        if (historyOwned && history.state && history.state[OPEN_STATE_KEY]) {
            closing = true;
            history.back();
        } else {
            finishClose();
        }
    }

    function openReport(button) {
        if (!modal || !modal.hidden) {
            if (modal) modal.querySelector("[data-eo-hourly-report-close]").focus();
            return;
        }
        if (typeof window.excavatorRoundControlFeedback === "function") {
            window.excavatorRoundControlFeedback({sound: false});
        }
        opener = button;
        closing = false;
        modal.hidden = false;
        modal.setAttribute("aria-hidden", "false");
        document.body.classList.add("eo-hourly-report-open");
        setUnderlyingBlocked(true);
        bindOpenLifecycle();
        var cached = safeCacheRead();
        modal.dataset.eoHourlyState = "refreshing";
        renderState("Открываем сводку…");
        if (!(history.state && history.state[OPEN_STATE_KEY])) {
            var state = Object.assign({}, history.state || {});
            state[OPEN_STATE_KEY] = true;
            history.pushState(state, "", location.href);
            historyOwned = true;
        }
        modal.querySelector("[data-eo-hourly-report-close]").focus();
        requestReport();
        var generation = requestGeneration;
        renderCurrentReport(cached, navigator.onLine === false ? "offline" : "refreshing").then(function (shown) {
            if (!shown && generation === requestGeneration && !modal.hidden) renderState("Загружаем рейсы…");
        });
    }

    function init() {
        modal = document.querySelector("[data-eo-hourly-report-modal]");
        if (!modal || modal.dataset.eoHourlyBound === "true") return;
        modal.dataset.eoHourlyBound = "true";
        content = modal.querySelector("[data-eo-hourly-report-content]");
        subtitle = modal.querySelector("[data-eo-hourly-report-subtitle]");

        document.addEventListener("click", function (event) {
            var openButton = event.target.closest && event.target.closest("[data-eo-hourly-report-open]");
            if (openButton) {
                event.preventDefault();
                openReport(openButton);
                return;
            }
            if (!modal.hidden && event.target.closest && event.target.closest("[data-eo-hourly-report-dismiss]")) {
                event.preventDefault();
                requestClose();
            }
        });
        document.addEventListener("keydown", function (event) {
            var openButton = event.target.closest && event.target.closest("[data-eo-hourly-report-open]");
            if (modal.hidden && openButton && (event.key === "Enter" || event.key === " ")) {
                event.preventDefault();
                openReport(openButton);
                return;
            }
            if (!modal.hidden && event.key === "Escape") {
                event.preventDefault();
                requestClose();
                return;
            }
            if (!modal.hidden && event.key === "Tab") {
                var focusable = [
                    modal.querySelector("[data-eo-hourly-report-close]"),
                    modal.querySelector(".eo-hourly-report__return")
                ].filter(Boolean);
                if (!focusable.length) return;
                var first = focusable[0];
                var last = focusable[focusable.length - 1];
                if (event.shiftKey && document.activeElement === first) {
                    event.preventDefault();
                    last.focus();
                } else if (!event.shiftKey && document.activeElement === last) {
                    event.preventDefault();
                    first.focus();
                }
            }
        });
        window.addEventListener("popstate", function () {
            if (!modal.hidden) finishClose();
        });
    }

    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init, {once: true});
    else init();

    window.ExcavatorHourlyReport = {
        init: init,
        refresh: requestReport,
        isOpen: function () { return Boolean(modal && !modal.hidden); }
    };
})();
