(function () {
    "use strict";

    var shell = document.querySelector("[data-admin-theme]");
    var themeToggle = document.querySelector("[data-admin-theme-toggle]");

    function setTheme(theme) {
        if (!shell) return;
        var isNight = theme === "night";
        shell.classList.toggle("admin-night", isNight);
        shell.classList.toggle("admin-day", !isNight);
        if (themeToggle) {
            themeToggle.setAttribute("data-theme-icon", isNight ? "moon" : "sun");
            themeToggle.setAttribute("aria-label", isNight ? "Включить дневную тему" : "Включить ночную тему");
            themeToggle.setAttribute("title", isNight ? "Дневной режим" : "Ночной режим");
        }
        try {
            window.localStorage.setItem("admin-theme", isNight ? "night" : "day");
        } catch (error) {}
    }

    var savedTheme = "day";
    try {
        savedTheme = window.localStorage.getItem("admin-theme") || "day";
    } catch (error) {}
    setTheme(savedTheme);

    if (themeToggle) {
        themeToggle.addEventListener("click", function () {
            setTheme(shell && shell.classList.contains("admin-night") ? "day" : "night");
        });
    }

    var root = document.querySelector("[data-deputy-planning-root]");
    var dataNode = document.getElementById("deputy-planning-data");
    if (!root || !dataNode) return;
    var phone = window.deputyPlacementPhone?.(root, shell);

    var state;
    try {
        state = JSON.parse(dataNode.textContent || "{}");
    } catch (error) {
        state = {};
    }

    var nameOrder = new Intl.Collator("ru", { sensitivity: "base" });

    function normalizeState(payload) {
        payload = payload && typeof payload === "object" ? payload : {};
        payload.plan = payload.plan || {};
        payload.role = payload.role || {};
        payload.endpoints = payload.endpoints || {};
        payload.summary = payload.summary || {};
        payload.temporary_transfer = payload.temporary_transfer || {};
        payload.categories = Array.isArray(payload.categories) ? payload.categories : [];
        payload.employees = Array.isArray(payload.employees) ? payload.employees : [];
        payload.factual_candidates = Array.isArray(payload.factual_candidates) ? payload.factual_candidates : [];
        payload.booked_drivers = Array.isArray(payload.booked_drivers) ? payload.booked_drivers : [];
        payload.employees.forEach(function (employee) {
            employee.eligible_positions = Array.isArray(employee.eligible_positions)
                ? employee.eligible_positions
                : ["primary"];
        });
        payload.rows = Array.isArray(payload.rows) ? payload.rows : [];
        payload.temporary_transfer.candidates = Array.isArray(payload.temporary_transfer.candidates)
            ? payload.temporary_transfer.candidates
            : [];
        payload.temporary_transfer.target_specializations = Array.isArray(payload.temporary_transfer.target_specializations)
            ? payload.temporary_transfer.target_specializations
            : [];
        payload.temporary_transfer.watch_periods = Array.isArray(payload.temporary_transfer.watch_periods)
            ? payload.temporary_transfer.watch_periods
            : [];
        return payload;
    }

    state = normalizeState(state);

    var categoryNav = root.querySelector("[data-category-nav]");
    var workDate = root.querySelector("[data-work-date]");
    var searchInput = root.querySelector("[data-planning-search]");
    var employeePool = root.querySelector("[data-employee-pool-drop]");
    var employeeList = root.querySelector("[data-employee-list]");
    var employeeEmpty = root.querySelector("[data-employee-empty]");
    var availableCount = root.querySelector("[data-available-count]");
    var board = root.querySelector("[data-assignment-board]");
    var boardEmpty = root.querySelector("[data-board-empty]");
    var boardEmptyLabel = boardEmpty ? boardEmpty.textContent : "";
    var seatGuide = root.querySelector("[data-seat-guide]");
    var seatPerson = root.querySelector("[data-seat-person]");
    var seatStatus = root.querySelector("[data-seat-status]");
    var seatRemove = root.querySelector("[data-seat-remove]");
    var seatCancel = root.querySelector("[data-seat-cancel]");
    var seatMachineTools = root.querySelector("[data-seat-machine-tools]");
    var seatMachineFilter = root.querySelector("[data-seat-machine-filter]");
    var seatMachineCount = root.querySelector("[data-seat-machine-count]");
    var seatConfirmDialog = document.querySelector("[data-seat-confirm-dialog]");
    var swapShiftsDialog = document.querySelector("[data-swap-shifts-dialog]");
    var swapRequest = null;
    var filterButtons = Array.prototype.slice.call(root.querySelectorAll("[data-row-filter]"));
    var brigadeButtons = Array.prototype.slice.call(root.querySelectorAll("[data-brigade-filter]"));
    var summaryCounts = Array.prototype.slice.call(root.querySelectorAll("[data-summary-count]"));
    var autosaveState = root.querySelector("[data-autosave-state]");
    var autosaveText = root.querySelector("[data-autosave-text]");
    var exportButtons = root.querySelectorAll("[data-export-excel]");
    var imageButton = root.querySelector("[data-copy-crew-image]");
    var copyingImage = false;
    var publishButton = root.querySelector("[data-publish-button]");
    var publishTitle = document.getElementById("deputy-publish-title");
    var temporaryTransferOpenButton = root.querySelector("[data-temporary-transfer-open]");
    var candidateDialog = document.querySelector("[data-candidate-dialog]");
    var candidateContext = document.querySelector("[data-candidate-context]");
    var candidateSearchInput = document.querySelector("[data-candidate-search]");
    var candidateSearchClear = document.querySelector("[data-candidate-search-clear]");
    var candidateCount = document.querySelector("[data-candidate-count]");
    var candidateList = document.querySelector("[data-candidate-list]");
    var clearSlotButton = document.querySelector("[data-clear-slot]");
    var factualCandidatesControl = document.querySelector("[data-factual-candidates-control]");
    var factualCandidates = document.querySelector("[data-factual-candidates]");
    var photoDialog = document.querySelector("[data-photo-dialog]");
    var photoImage = document.querySelector("[data-photo-image]");
    var photoCaption = document.querySelector("[data-photo-caption]");
    var recordDialog = document.querySelector("[data-record-dialog]");
    var recordKicker = document.querySelector("[data-record-kicker]");
    var recordTitle = document.querySelector("[data-record-title]");
    var recordSubtitle = document.querySelector("[data-record-subtitle]");
    var recordVisual = document.querySelector("[data-record-visual]");
    var recordAssignment = document.querySelector("[data-record-assignment]");
    var recordFields = document.querySelector("[data-record-fields]");
    var recordActions = document.querySelector("[data-record-actions]");
    var recordDutyForm = document.querySelector("[data-record-duty-form]");
    var recordDutySubmit = recordDutyForm && recordDutyForm.querySelector("button[type=submit]");
    var recordDutyPrompt = document.querySelector("[data-record-duty-prompt]");
    var recordDutyRemoval = document.querySelector("[data-record-duty-removal]");
    var recordDutyError = document.querySelector("[data-record-duty-error]");
    var publishDialog = document.querySelector("[data-publish-dialog]");
    var publishSummary = document.querySelector("[data-publish-summary]");
    var publishConfirm = document.querySelector("[data-publish-confirm]");
    var temporaryTransferDialog = document.querySelector("[data-temporary-transfer-dialog]");
    var temporaryTransferForm = document.querySelector("[data-temporary-transfer-form]");
    var temporaryTransferEmployee = document.querySelector("[data-temporary-transfer-employee]");
    var temporaryTransferSpecialization = document.querySelector("[data-temporary-transfer-specialization]");
    var temporaryTransferWatchPeriod = document.querySelector("[data-temporary-transfer-watch-period]");
    var temporaryTransferReason = document.querySelector("[data-temporary-transfer-reason]");
    var temporaryTransferSubmit = document.querySelector("[data-temporary-transfer-submit]");
    var toast = document.querySelector("[data-deputy-toast]");
    var notice = document.querySelector("[data-deputy-notice]");
    var noticeTitle = notice && notice.querySelector("[data-notice-title]");
    var noticeMessage = notice && notice.querySelector("[data-notice-message]");
    var noticeAction = notice && notice.querySelector("[data-notice-action]");
    var noticeClose = notice && notice.querySelector("[data-notice-close]");
    var categoryRequest = null;
    var peopleSearch = null;
    var pausedPanels = [];
    var currentFilter = "all";
    var currentBrigade = state.brigades && state.brigades.length === 2 ? "watch" : "all";
    var currentSlot = null;
    var candidateEmployees = [];
    var equipmentRowNodes = new Map();
    var employeeCardNodes = new Map();
    var rosterExpiryTimer;
    var nextRosterExpiry = Infinity;
    var boardBody = board && board.querySelector("tbody");
    var activeEquipmentId = "";
    var dragSourceEquipmentId = "";
    var dragTargetEquipmentId = "";
    var saving = false;
    var toastTimer = null;
    var dragPayload = null;
    var pickedSeat = null;
    var seatTargets = new WeakMap();
    var seatsDecorated = false;
    var dragExpandedBoard = false;
    var hoveredSeat = null;
    var pendingSeatChange = null;
    var dragPreview = null;
    var dragPreviewFrame = null;
    var dragPreviewPoint = null;
    var dragPreviewWidth = 0;
    var dragPreviewHeight = 0;
    var transparentDragImage = null;
    var noticeActionHandler = null;

    function textValue(value) {
        return value === null || value === undefined ? "" : String(value);
    }

    function employeeName(employee) {
        return textValue(employee && (employee.full_name || employee.name || employee.label)) || "Сотрудник";
    }

    function employeeMeta(employee) {
        var position = textValue(employee && (
            employee.position_label || employee.role_label || employee.position || employee.meta
        ));
        var contractor = textValue(employee && employee.contractor_label);
        var until = textValue(employee && employee.contractor_access_until_label);
        if (!contractor) return position;
        return [position, "Подрядчик: " + contractor + (until ? " · допуск по " + until : "")]
            .filter(Boolean)
            .join(" · ");
    }

    function employeePhoto(employee) {
        return textValue(employee && (employee.photo_url || employee.photo));
    }

    function employeeInitials(employee) {
        var provided = textValue(employee && employee.initials);
        if (provided) return provided;
        return employeeName(employee).split(/\s+/).filter(Boolean).slice(0, 2).map(function (part) {
            return part.charAt(0);
        }).join("").toUpperCase() || "??";
    }

    function employeePresence(employee) {
        var presence = employee && employee.presence && typeof employee.presence === "object"
            ? employee.presence
            : {};
        var status = textValue(presence.status_code || presence.status) || "not_registered";
        return {
            status: status,
            label: textValue(presence.status_label || presence.label) || "Не подключался",
            lastSeenTime: textValue(presence.last_seen_time),
            clientBadges: Array.isArray(presence.client_badges) ? presence.client_badges : []
        };
    }

    function createPresenceBadge(employee, showClients) {
        var presence = employeePresence(employee);
        var wrapper = createElement("span", "application-presence is-compact deputy-presence");
        wrapper.setAttribute("data-application-presence", presence.status);
        wrapper.setAttribute("aria-label", "Приложение: " + presence.label);
        wrapper.setAttribute("title", "Приложение: " + presence.label);

        var line = createElement("span", "application-presence__line");
        line.appendChild(createElement("i", "application-presence__dot is-" + presence.status));
        line.appendChild(createElement("b", "is-" + presence.status, presence.label));
        if (presence.lastSeenTime) {
            line.appendChild(createElement("time", "", presence.lastSeenTime));
        }
        wrapper.appendChild(line);

        if (showClients !== false && presence.clientBadges.length) {
            var clients = createElement(
                "small",
                "application-presence__clients admin-live-client-badges"
            );
            clients.setAttribute("aria-label", "Вариант приложения");
            presence.clientBadges.forEach(function (client) {
                var label = textValue(client.label) || "Приложение";
                if (presence.clientBadges.length > 1 && client.app_label) {
                    label = textValue(client.app_label) + " · " + label;
                }
                if (client.version) label += " · " + textValue(client.version);
                clients.appendChild(createElement(
                    "em",
                    "application-presence__client admin-live-client-badge is-" + textValue(client.kind),
                    label
                ));
            });
            wrapper.appendChild(clients);
        }
        return wrapper;
    }

    function normalizeSearch(value) {
        return textValue(value).normalize("NFKC").trim().replace(/\s+/g, " ")
            .toLocaleLowerCase("ru").replace(/ё/g, "е");
    }

    function employeeSearchRank(employee, rawQuery) {
        var query = normalizeSearch(rawQuery);
        if (!query) return 0;

        var name = normalizeSearch(employeeName(employee));
        var nameParts = name.split(" ").filter(Boolean);
        var surname = nameParts[0] || "";
        if (surname === query || name === query) return 0;
        if (surname.indexOf(query) === 0 || name.indexOf(query) === 0) return 1;

        for (var exactIndex = 1; exactIndex < nameParts.length; exactIndex += 1) {
            if (nameParts[exactIndex] === query) return 2 + exactIndex;
        }
        for (var prefixIndex = 1; prefixIndex < nameParts.length; prefixIndex += 1) {
            if (nameParts[prefixIndex].indexOf(query) === 0) return 5 + prefixIndex;
        }

        var queryParts = query.split(" ").filter(Boolean);
        if (queryParts.length > 1 && queryParts.every(function (queryPart) {
            return nameParts.some(function (namePart) { return namePart.indexOf(queryPart) === 0; });
        })) {
            return 10;
        }
        if (name.indexOf(query) !== -1) return 12;

        var details = normalizeSearch([employeeMeta(employee), employee && employee.phone].map(textValue).join(" "));
        return details.indexOf(query) !== -1 ? 20 : null;
    }

    function rankedEmployeeMatches(employees, query) {
        return employees.map(function (employee, index) {
            return { employee: employee, rank: employeeSearchRank(employee, query), index: index };
        }).filter(function (match) {
            return match.rank !== null;
        }).sort(function (left, right) {
            return left.rank - right.rank
                || nameOrder.compare(employeeName(left.employee), employeeName(right.employee))
                || left.index - right.index;
        });
    }

    function activeRosterExtensionUntil(employee) {
        return Date.parse(employee.extension_expires_at) <= Date.now() ? "" : employee.extension_until;
    }

    function inDeputyRoster(employee) {
        var brigades = state.brigades || [];
        return brigades.length !== 2
            || Boolean(activeRosterExtensionUntil(employee)) || employee.in_deputy_watch === true;
    }

    function appendEmployeeBadges(container, employee) {
        window.renderNewcomer?.(container, employee.newcomer);
        var extensionUntil = activeRosterExtensionUntil(employee);
        if (extensionUntil) {
            var badge = createElement("span", "deputy-extension-badge", "На продлении до " + extensionUntil);
            badge.setAttribute("data-expires-at", employee.extension_expires_at || "");
            container.appendChild(badge);
        }
    }

    function employeeMatchesBrigade(employee) {
        if (!inDeputyRoster(employee)) return false;
        if (currentBrigade === "watch" || currentBrigade === "all") return true;
        return textValue(employee && employee.brigade_code) === currentBrigade;
    }

    function equipmentSearchRank(row, rawQuery) {
        var query = normalizeSearch(rawQuery);
        if (!query) return 0;
        var equipment = row.equipment || {};
        var label = normalizeSearch(equipment.label);
        if (label === query) return 0;
        if (label.indexOf(query) === 0) return 1;
        if (label.indexOf(query) !== -1) return 2;

        var details = normalizeSearch([equipment.model_label, equipment.status_label, row.attention]
            .map(textValue).join(" "));
        if (details.indexOf(query) !== -1) return 3;

        var equipmentParts = normalizeSearch([equipment.label, equipment.model_label, equipment.status_label, row.attention]
            .map(textValue).join(" ")).split(" ").filter(Boolean);
        var queryParts = query.split(" ").filter(Boolean);
        return queryParts.length > 1 && queryParts.every(function (queryPart) {
            return equipmentParts.some(function (equipmentPart) {
                return equipmentPart.indexOf(queryPart) === 0;
            });
        }) ? 4 : null;
    }

    function rowSearchRank(row, query) {
        var ranks = [equipmentSearchRank(row, query)];
        (row.slots || []).forEach(function (slot) {
            if (slot.employee) ranks.push(employeeSearchRank(slot.employee, query));
            if (slot.reported_name) ranks.push(employeeSearchRank({full_name: slot.reported_name}, query));
            if (slot.secondary_employee) ranks.push(employeeSearchRank(slot.secondary_employee, query));
        });
        ranks = ranks.filter(function (rank) { return rank !== null; });
        return ranks.length ? Math.min.apply(Math, ranks) : null;
    }

    function personMatchesSearch(employee, query) {
        return employee && inDeputyRoster(employee) && peopleSearch.matches(employeeName(employee), query);
    }

    function crewMatchesSearch(slot, query) {
        return personMatchesSearch(slot.employee, query)
            || personMatchesSearch(slot.secondary_employee, query)
            || (slot.reported_name && slot.reported_in_deputy_watch && peopleSearch.matches(slot.reported_name, query));
    }

    function freeEmployees() {
        if (!state.endpoints.off_equipment_transfer) return state.employees;
        var regular = new Set(state.employees.map(employee => employee.id));
        var pending = state.factual_candidates.filter(employee =>
            employee.specialization_choices?.length && !regular.has(employee.id));
        if (!pending.length) return state.employees;
        return state.employees.concat(pending.map(employee => Object.assign({}, employee, {
            eligible_positions: [...new Set(employee.specialization_choices.flatMap(choice => choice.positions))]
        }))).sort((a, b) => nameOrder.compare(a.full_name, b.full_name));
    }

    function searchContext() {
        var query = currentQuery();
        var pool = freeEmployees();
        var brigadeEmployees = pool.filter(employeeMatchesBrigade);
        var hit = peopleSearch && peopleSearch.target();
        if (hit && hit.place.role === state.role.code) {
            var free = hit.place.chooseCategory ? Object.assign({}, hit.person, {chooseCategory: true}) :
                pool.find(employee => employee.id === hit.person.id && inDeputyRoster(employee));
            if (free && hit.person.choice_roles?.length > 1) {
                free = Object.assign({}, free, {choice_roles: hit.person.choice_roles});
            }
            return {
                query: query, brigadeEmployees: brigadeEmployees, employeeMode: !hit.place.equipment,
                employeeMatches: free ? [{employee: free}] : [],
                rowMatches: state.rows.filter(function (row) {
                    return row.equipment.id === hit.place.equipment;
                }).map(function (row) { return {row: row}; })
            };
        }
        if (query && peopleSearch) {
            var matchingFree = brigadeEmployees.filter(function (employee) {
                return personMatchesSearch(employee, query);
            });
            var matchingRows = state.rows.filter(rowMatchesFilter).filter(function (row) {
                return equipmentSearchRank(row, query) !== null || row.slots.some(function (slot) {
                    return crewMatchesSearch(slot, query);
                });
            });
            return {
                query: query, brigadeEmployees: brigadeEmployees,
                employeeMode: matchingFree.length > 0,
                employeeMatches: matchingFree.map(function (employee) { return {employee: employee}; }),
                rowMatches: matchingRows.map(function (row) { return {row: row}; })
            };
        }
        var employeeMatches = query ? rankedEmployeeMatches(brigadeEmployees, query) : [];
        var rowMatches = query ? state.rows.filter(rowMatchesFilter).map(function (row) {
            return { row: row, rank: rowSearchRank(row, query) };
        }).filter(function (match) {
            return match.rank !== null;
        }) : [];
        var bestRowRank = rowMatches.length
            ? Math.min.apply(Math, rowMatches.map(function (match) { return match.rank; }))
            : null;
        var employeeMode = Boolean(
            query
            && employeeMatches.length
            && (bestRowRank === null || employeeMatches[0].rank <= bestRowRank)
        );
        return {
            query: query,
            brigadeEmployees: brigadeEmployees,
            employeeMatches: employeeMatches,
            rowMatches: rowMatches,
            employeeMode: employeeMode
        };
    }

    function createElement(tag, className, content) {
        var element = document.createElement(tag);
        if (className) element.className = className;
        if (content !== undefined && content !== null) element.textContent = textValue(content);
        return element;
    }

    function openDialog(dialog) {
        if (!dialog) return;
        if (typeof dialog.showModal === "function") {
            if (!dialog.open) dialog.showModal();
        } else {
            dialog.setAttribute("open", "");
        }
    }

    function closeDialog(dialog, options) {
        if (!dialog) return;
        var preserveEquipmentActive = Boolean(options && options.preserveEquipmentActive);
        var candidateWasOpen = dialog === candidateDialog && Boolean(dialog.open || dialog.hasAttribute("open"));
        if (dialog === candidateDialog) {
            if (preserveEquipmentActive) {
                dialog.setAttribute("data-preserve-equipment-active", "true");
            } else {
                dialog.removeAttribute("data-preserve-equipment-active");
            }
        }
        if (typeof dialog.close === "function" && dialog.open) {
            dialog.close();
        } else {
            dialog.removeAttribute("open");
        }
        if (candidateWasOpen && !preserveEquipmentActive) clearActiveEquipmentRow();
    }

    function equipmentRowId(row) {
        return textValue(row && row.equipment && row.equipment.id);
    }

    function syncEquipmentRowState(rowId) {
        var entry = equipmentRowNodes.get(rowId);
        if (!entry) return;
        var rowNode = entry.node;
        var isActive = rowId === activeEquipmentId;
        var isDragSource = rowId === dragSourceEquipmentId;
        var isDropTarget = rowId === dragTargetEquipmentId;
        var interactionLabel = isDropTarget ? "Сюда" : (isDragSource ? "Отсюда" : (isActive ? "Выбрано" : ""));
        var stateBadge = rowNode.querySelector(".deputy-equipment-state");
        rowNode.classList.toggle("is-active-equipment", isActive);
        rowNode.classList.toggle("is-drag-source", isDragSource);
        rowNode.classList.toggle("is-drop-target", isDropTarget);
        if (isActive) {
            rowNode.setAttribute("aria-current", "true");
        } else {
            rowNode.removeAttribute("aria-current");
        }
        if (stateBadge) {
            stateBadge.textContent = interactionLabel || "Выбрано";
            stateBadge.classList.toggle("is-visible", Boolean(interactionLabel));
        }
    }

    function setActiveEquipmentRow(row) {
        var nextId = equipmentRowId(row);
        var previousId = activeEquipmentId;
        if (previousId === nextId) return;
        activeEquipmentId = nextId;
        syncEquipmentRowState(previousId);
        syncEquipmentRowState(nextId);
    }

    function clearActiveEquipmentRow() {
        setActiveEquipmentRow(null);
    }

    function setDragTargetEquipmentRow(row) {
        var nextId = equipmentRowId(row);
        var previousId = dragTargetEquipmentId;
        if (previousId === nextId) return;
        dragTargetEquipmentId = nextId;
        syncEquipmentRowState(previousId);
        syncEquipmentRowState(nextId);
    }

    function clearDragTargetEquipmentRow(row) {
        if (row && dragTargetEquipmentId !== equipmentRowId(row)) return;
        setDragTargetEquipmentRow(null);
    }

    function temporaryTransferData() {
        return state.temporary_transfer || {};
    }

    function canRequestTemporaryTransfer() {
        var transfer = temporaryTransferData();
        return Boolean(
            mutationAllowed()
            &&
            state.plan.editable
            && state.endpoints.temporary_transfer_request
            && transfer.available
            && transfer.candidates.length
            && transfer.target_specializations.length
            && transfer.watch_periods.length
        );
    }

    function appendSelectOption(select, value, label) {
        if (!select) return;
        var option = document.createElement("option");
        option.value = value;
        option.textContent = label;
        select.appendChild(option);
    }

    function populateTemporaryTransferForm() {
        var transfer = temporaryTransferData();
        if (!temporaryTransferEmployee || !temporaryTransferSpecialization || !temporaryTransferWatchPeriod) return;

        temporaryTransferEmployee.innerHTML = "";
        appendSelectOption(temporaryTransferEmployee, "", "Выберите сотрудника");
        transfer.candidates.forEach(function (employee) {
            var label = employeeName(employee);
            var meta = employeeMeta(employee);
            appendSelectOption(
                temporaryTransferEmployee,
                textValue(employee.id),
                meta ? label + " · " + meta : label
            );
        });

        temporaryTransferSpecialization.innerHTML = "";
        appendSelectOption(temporaryTransferSpecialization, "", "Выберите специализацию");
        transfer.target_specializations.forEach(function (specialization) {
            appendSelectOption(
                temporaryTransferSpecialization,
                textValue(specialization.id),
                textValue(specialization.name)
            );
        });

        temporaryTransferWatchPeriod.innerHTML = "";
        appendSelectOption(temporaryTransferWatchPeriod, "", "Выберите вахту");
        transfer.watch_periods.forEach(function (period) {
            appendSelectOption(
                temporaryTransferWatchPeriod,
                textValue(period.id),
                textValue(period.label) + " · до " + textValue(period.ends_on_label)
            );
        });
        if (temporaryTransferReason) temporaryTransferReason.value = "";
    }

    function updateTemporaryTransferButton() {
        if (!temporaryTransferOpenButton) return;
        var enabled = canRequestTemporaryTransfer() && !saving;
        temporaryTransferOpenButton.disabled = !enabled;
        temporaryTransferOpenButton.classList.toggle("is-disabled", !enabled);
        temporaryTransferOpenButton.title = enabled
            ? "Запросить ОУП временный перевод сотрудника на эту вахту"
            : "Запрос доступен для текущего черновика, если есть подходящие сотрудники и действующая вахта";
    }

    function openTemporaryTransferDialog() {
        if (!canRequestTemporaryTransfer()) {
            showToast("Запрос временного перевода сейчас недоступен.", true);
            return;
        }
        populateTemporaryTransferForm();
        openDialog(temporaryTransferDialog);
    }

    function canRequestTransferFor(employeeId) {
        return canRequestTemporaryTransfer() && temporaryTransferData().candidates.some(function (employee) {
            return employee.id === employeeId;
        });
    }

    function openTransferFor(employeeId) {
        if (!planEditable() || saving || !canRequestTransferFor(employeeId)) return;
        openTemporaryTransferDialog();
        temporaryTransferEmployee.value = textValue(employeeId);
        var targets = temporaryTransferData().target_specializations;
        if (targets.length === 1) temporaryTransferSpecialization.value = textValue(targets[0].id);
    }

    function showToast(message, isError) {
        if (!toast) return;
        window.clearTimeout(toastTimer);
        toast.textContent = message;
        toast.classList.toggle("is-error", Boolean(isError));
        toast.hidden = false;
        toastTimer = window.setTimeout(function () {
            toast.hidden = true;
        }, isError ? 6000 : 3200);
    }

    function hideNotice() {
        if (!notice) return;
        notice.hidden = true;
        noticeActionHandler = null;
        if (noticeAction) {
            noticeAction.hidden = true;
            noticeAction.textContent = "Обновить данные";
        }
    }

    function showNotice(message, options) {
        if (!notice) {
            showToast(message, true);
            return;
        }
        options = options || {};
        if (noticeTitle) noticeTitle.textContent = options.title || "Назначение не изменено";
        if (noticeMessage) noticeMessage.textContent = message || "Повторите действие.";
        noticeActionHandler = typeof options.action === "function" ? options.action : null;
        if (noticeAction) {
            noticeAction.hidden = !noticeActionHandler;
            noticeAction.textContent = options.actionLabel || "Обновить данные";
        }
        notice.hidden = false;
    }

    function updateAutosave(mode, message) {
        if (!autosaveState || !autosaveText) return;
        autosaveState.classList.toggle("is-saving", mode === "saving");
        autosaveState.classList.toggle("is-error", mode === "error");
        autosaveText.textContent = message;
    }

    function savedPlacementLabel() {
        if (state.plan.watch_read_only) return "Только просмотр";
        if (root.hasAttribute("data-deputy-snapshot")) return "Опубликованная версия";
        var label = state.plan.housing_preparation ? "План сохранён" : "Черновик сохранён";
        return state.plan.updated_at_label ? label + " · " + state.plan.updated_at_label : label;
    }

    function currentQuery() {
        return normalizeSearch(searchInput && searchInput.value);
    }

    function contractAllowsMutation() {
        var guard = window.AppPwaContractGuard;
        if (!guard || typeof guard.getState !== "function") return false;
        var contractState = guard.getState();
        return Boolean(contractState && contractState.locked === false);
    }

    function roleAllowsMutation() {
        return !(
            typeof window.isAppRoleReadonly === "function"
            && window.isAppRoleReadonly()
        );
    }

    function mutationAllowed() {
        return contractAllowsMutation() && roleAllowsMutation();
    }

    function contractLockedError() {
        var error = new Error(
            "Рабочее приложение обновляется. Изменения временно заблокированы."
        );
        error.code = "app_contract_locked";
        return error;
    }

    function planEditable() {
        return Boolean(
            mutationAllowed()
            && state.plan.editable
            && state.endpoints.slot
        );
    }

    function sourceForEmployee(employee) {
        var assignment = employee && employee.assignment && typeof employee.assignment === "object" ? employee.assignment : {};
        return {
            source_equipment_id: employee && (employee.source_equipment_id || assignment.equipment_id) || null,
            source_shift_type: employee && (employee.source_shift_type || assignment.shift_type) || null,
            source_position: employee && employee.source_position || null
        };
    }

    function employeeCanFillPosition(employee, position) {
        var positions = employee && Array.isArray(employee.eligible_positions)
            ? employee.eligible_positions
            : ["primary"];
        return positions.indexOf(position) !== -1;
    }

    function availableReserve(employee) {
        return employee.is_reserve === true && !employee.busy && !employee.disabled
            && !sourceForEmployee(employee).source_equipment_id && inDeputyRoster(employee);
    }

    function currentWatchBoard() {
        return state.plan.id && state.plan.work_date && state.plan.work_date === categoryNav?.dataset.currentDate
            && !state.plan.housing_preparation && !state.plan.return_for && !state.plan.watch_read_only
            && !root.hasAttribute("data-deputy-snapshot");
    }

    function seatOccupant(target) {
        return target.position === "secondary" ? target.slot.secondary_employee
            : target.slot.employee || reportedOccupant(target.slot)
                || (target.slot.reported_name ? { full_name: target.slot.reported_name, reported: true } : null);
    }

    function sourceSeat(employee) {
        var assignment = sourceForEmployee(employee);
        if (!assignment.source_equipment_id) return null;
        var source = findSlot(assignment.source_equipment_id, assignment.source_shift_type, assignment.source_position);
        var occupant = source && seatOccupant(source);
        return occupant && occupant.id && textValue(occupant.id) === textValue(employee.id) ? source : null;
    }

    function shiftLabel(slot) {
        return phone?.active ? (slot.shift_type === "day" ? "День" : "Ночь") : slot.label;
    }

    function seatLabel(target) {
        var equipment = target.row.equipment;
        var role = target.position === "secondary"
            ? target.slot.secondary_label || state.secondary_employee_label
            : state.role.primary_label || state.role.label;
        return [equipment.type_label, equipment.label].filter(Boolean).join(" ")
            + " · " + shiftLabel(target.slot) + (role ? " · " + role : "");
    }

    function seatBlockReason(choice, target) {
        var employee = choice.employee;
        var occupant = seatOccupant(target);
        if (target.position === "primary" && target.slot.truck_origin) {
            return "Сначала отмените пересадку на тягач.";
        }
        if (occupant && occupant.id && textValue(occupant.id) === textValue(employee.id)) {
            return "Сотрудник уже на этом месте.";
        }
        if (employee.reported && (target.position !== "primary" || occupant)) {
            return "Для сотрудника с пометкой выберите свободное основное место.";
        }
        if (!choice.factual && !choice.specializationId && !employeeCanFillPosition(employee, target.position)) {
            return "Специализация сотрудника не подходит для этого места.";
        }
        if (choice.source && occupant && !occupant.reported && !employeeCanFillPosition(occupant, choice.source.position)) {
            return employeeName(occupant) + " не подходит на исходное место. Выберите свободное место.";
        }
        return "";
    }

    function seatVerb(choice, target) {
        var occupant = seatOccupant(target);
        if (occupant) return choice.source && !occupant.reported && !choice.factual ? "Поменять местами" : "Заменить";
        return choice.source ? "Пересадить" : "Назначить";
    }

    function machineNumberKey(value) {
        return normalizeSearch(textValue(value).replace(/№/g, ""))
            .replace(/\d+/g, function (digits) { return digits.replace(/^0+(?=\d)/, ""); });
    }

    function filterSeatMachines() {
        if (!seatMachineFilter) return;
        var query = machineNumberKey(seatMachineFilter.value);
        var visible = 0;
        equipmentRowNodes.forEach(function (entry) {
            var hide = !entry.number.includes(query);
            if (entry.node.hidden !== hide) entry.node.hidden = hide;
            if (!hide) visible++;
        });
        seatMachineCount.textContent = visible + " из " + equipmentRowNodes.size;
        if (boardEmpty) {
            boardEmpty.textContent = query && !visible
                ? "Техника с таким номером не найдена. Проверьте номер или очистите поле."
                : boardEmptyLabel;
            boardEmpty.hidden = visible > 0;
        }
    }

    function selectedSeatControl() {
        if (pickedSeat.control.isConnected) return pickedSeat.control;
        // A live name search or a brigade filter can replace the original badge.
        return root.querySelector('[data-seat-select="' + pickedSeat.employee.id + '"]');
    }

    function updateSeatGuide(message) {
        if (!seatGuide) return;
        var choice = pickedSeat || dragPayload;
        seatGuide.hidden = !planEditable() || !choice;
        seatGuide.classList.toggle("has-choice", Boolean(choice));
        seatGuide.classList.toggle("is-picking-seat", Boolean(pickedSeat));
        seatPerson.hidden = !choice;
        seatPerson.textContent = choice ? employeeName(choice.employee) : "";
        var guidance = "";
        if (dragExpandedBoard) guidance = "Показаны все машины. Отпустите карточку на нужном месте.";
        else if (choice?.source && pickedSeat) guidance = "Сейчас: " + seatLabel(choice.source) + ". Выберите новое место.";
        else if (choice) guidance = "Укажите место в смене. Подходящие места подсвечены.";
        if (phone?.active && pickedSeat) {
            guidance = (choice.source ? "№ " + choice.source.row.equipment.label + " · " + shiftLabel(choice.source.slot) + " → " : "")
                + "Выберите место";
        }
        seatStatus.textContent = message || guidance;
        seatRemove.hidden = !(pickedSeat && pickedSeat.source);
        seatCancel.hidden = !pickedSeat;
        if (seatMachineTools) seatMachineTools.hidden = !pickedSeat;
    }

    function updateSeatTargets() {
        var choice = pickedSeat || dragPayload;
        updateSeatGuide();
        if (!choice && !seatsDecorated) return;
        seatsDecorated = Boolean(choice);
        root.querySelectorAll(".deputy-crew-position").forEach(function (node) {
            var target = seatTargets.get(node);
            var reason = choice && seatBlockReason(choice, target);
            var available = Boolean(choice && !reason);
            node.classList.toggle("is-seat-target", available);
            node.classList.toggle("is-seat-unavailable", Boolean(choice) && !available);
            var action = node.querySelector(".deputy-slot-action");
            if (!action) return;
            var label = pickedSeat ? (available ? seatVerb(choice, target) : "Недоступно") : target.actionLabel;
            if (phone?.active && pickedSeat?.source && pickedSeat.source.slot === target.slot &&
                    pickedSeat.source.position === target.position) label = "Сейчас здесь";
            action.textContent = label;
            action.setAttribute("aria-label", pickedSeat
                ? (reason || label) + " · " + seatLabel(target) : target.actionDescription);
        });
        if (pickedSeat) {
            var control = selectedSeatControl();
            if (control) {
                pickedSeat.control = control;
                control.setAttribute("aria-pressed", "true");
            }
        }
    }

    function restoreSeatView(choice) {
        if (choice.previousFilter !== currentFilter) {
            currentFilter = choice.previousFilter;
            renderSearch();
        }
        if (choice.previousView) phone.restore(choice.previousView, peopleSearch);
    }

    function clearPickedSeat(restoreFocus) {
        if (!pickedSeat) return;
        var control = selectedSeatControl();
        var choice = pickedSeat;
        pickedSeat = null;
        if (control) control.setAttribute("aria-pressed", "false");
        if (seatMachineFilter && seatMachineFilter.value) {
            seatMachineFilter.value = "";
            filterSeatMachines();
        }
        updateSeatTargets();
        if (!restoreFocus) return;
        restoreSeatView(choice);
        if (!choice.previousView) (control?.isConnected ? control : searchInput)?.focus();
    }

    function pickSeatEmployee(employee, control, keyboard) {
        if (!planEditable() || saving || categoryRequest) return;
        if (pickedSeat && pickedSeat.control === control) {
            clearPickedSeat(false);
            return;
        }
        clearPickedSeat(false);
        pickedSeat = { employee: employee, source: sourceSeat(employee), control: control, previousFilter: currentFilter };
        pickedSeat.previousView = phone?.startPick(peopleSearch?.target());
        if (currentQuery() || currentFilter !== "all") {
            if (peopleSearch) peopleSearch.clear(true);
            else if (searchInput) searchInput.value = "";
            currentFilter = "all";
            filterButtons.forEach(function (button) {
                var active = button.getAttribute("data-row-filter") === "all";
                button.classList.toggle("is-active", active);
                button.setAttribute("aria-pressed", String(active));
            });
            renderSearch();
        }
        updateSeatTargets();
        filterSeatMachines();
        // A mouse user can type the number immediately. A tap leaves room for the shift buttons.
        if (seatMachineFilter && !phone?.active && (keyboard || window.matchMedia?.("(hover: hover) and (pointer: fine)").matches)) {
            seatMachineFilter.focus();
        }
    }

    function choiceStillAvailable(choice) {
        return choice.source ? Boolean(sourceSeat(choice.employee)) : inDeputyRoster(choice.employee);
    }

    function appendFactualNotice(content, employee) {
        var note = createElement("div", "deputy-factual-notice");
        var issue = employee.specialization_issue || "Специализация не указана";
        note.appendChild(createElement("strong", "", issue));
        if (employee.specialization_name) {
            note.appendChild(createElement("span", "", "Сейчас — " + employee.specialization_name));
        }
        var required = temporaryTransferData().target_specializations.map(function (spec) { return spec.name; });
        note.appendChild(createElement("span", "", "Для этой техники — " + (required.join(", ") || state.role.label)));
        content.appendChild(note);
        content.appendChild(createElement("p", "deputy-seat-write-note",
            "Запись сохранится в черновике. Техника в приложении сотрудника не изменится даже после публикации."));
        if (canRequestTransferFor(employee.id)) {
            var transfer = createElement("button", "deputy-factual-transfer", "Запросить временный перевод в ОУП");
            transfer.type = "button";
            transfer.addEventListener("click", function () {
                if (pendingSeatChange?.choice?.employee !== employee) return;
                pendingSeatChange = null;
                closeDialog(seatConfirmDialog);
                openTransferFor(employee.id);
            });
            content.appendChild(transfer);
        }
    }

    function showSeatConfirmation(title, outcomes, action, callback, choice) {
        if (!seatConfirmDialog) return;
        var content = seatConfirmDialog.querySelector("[data-seat-confirm-content]");
        seatConfirmDialog.querySelector("[data-seat-confirm-title]").textContent = title;
        seatConfirmDialog.querySelector("[data-seat-confirm-submit]").textContent = action;
        content.replaceChildren();
        outcomes.forEach(function (outcome) {
            var row = createElement("div", "deputy-seat-outcome");
            row.appendChild(createElement("strong", "", employeeName(outcome.employee)));
            row.appendChild(createElement("span", "", outcome.destination));
            content.appendChild(row);
        });
        if (choice?.factual) {
            appendFactualNotice(content, choice.employee);
        } else if (choice?.employee?.is_reserve && !state.plan.housing_preparation) {
            content.appendChild(createElement("p", "deputy-seat-write-note",
                "Изменение сохранится в черновике. Сотрудник останется в резерве, пока назначение не вступит в силу."));
        } else {
            content.appendChild(createElement("p", "deputy-seat-write-note",
                state.plan.housing_preparation ? "Изменение сохранится в плане вахты." : "Изменение сохранится в черновике. Для ввода в работу опубликуйте его."));
        }
        pendingSeatChange = { planId: state.plan.id, version: state.plan.version, run: callback, choice: choice };
        openDialog(seatConfirmDialog);
    }

    function requestSeatChange(choice, target) {
        if (!planEditable() || saving || categoryRequest || !choiceStillAvailable(choice)) return;
        var reason = seatBlockReason(choice, target);
        if (reason) {
            showNotice(reason);
            return;
        }
        var employee = choice.employee;
        var choices = choicesForCrewPosition(employee, target.position);
        if (choices.length && !choice.specializationId && !choice.factual) {
            openSpecializationChoice(employee, target, choices);
            return;
        }
        var occupant = seatOccupant(target);
        var action = seatVerb(choice, target);
        var source = sourceForEmployee(employee);
        source.move_reported = Boolean(employee.reported);
        if (employee.truck_move) {
            source.truck_move = employee.truck_move;
            action = "Пересадить";
        }
        if (target.position === "primary" && target.slot.employee?.id && !choice.factual
                && !choice.specializationId && availableReserve(employee) && currentWatchBoard()) {
            source.replace_person = target.slot.employee.id;
            source.replace_date = state.plan.work_date;
        }
        function commit() {
            if (source.replace_person && !state.employees.some(item => item.id === employee.id && availableReserve(item))) {
                showNotice("Сотрудник недоступен для этой подмены. Выберите другого сотрудника.");
                return;
            }
            setActiveEquipmentRow(target.row);
            saveSlot(target.row, target.slot, employee.id, source, target.position, choice.factual,
                choice.specializationId, employeeName(employee) + " → " + seatLabel(target));
        }
        if (!occupant && !phone?.active && !choice.factual && !source.truck_move) {
            commit();
            return;
        }
        var destination = source.truck_move ? employee.assigned_label + " → тягач №" + target.row.equipment.label
            + (target.slot.shift_type === "night" ? ", ночь" : ", день")
            : seatLabel(target);
        var outcomes = [{ employee: employee, destination: destination }];
        if (occupant) {
            var displacedDestination = action === "Поменять местами" ? seatLabel(choice.source)
                : (occupant.reported ? "Запись о фактическом составе будет снята."
                    : "Назначение будет снято. Сотрудник освободится.");
            outcomes.push({ employee: occupant, destination: displacedDestination });
        }
        if (choice.factual) action = occupant ? "Заменить в расстановке" : "Указать в расстановке";
        showSeatConfirmation(action + "?", outcomes, action, commit, choice);
    }

    function requestSeatRemoval(target, choice) {
        var occupant = seatOccupant(target);
        if (!planEditable() || saving || !occupant) return;
        var origin = target.position === "primary" && target.slot.truck_origin;
        showSeatConfirmation(origin ? "Отменить пересадку?" : "Снять с техники?", [
            { employee: occupant, destination: origin ? "Вернётся в черновике на прежнее место · " + origin
                : seatLabel(target) + " — место освободится." }
        ], origin ? "Вернуть на самосвал" : "Снять с техники", function () {
            setActiveEquipmentRow(target.row);
            saveSlot(target.row, target.slot, null, null, target.position, false, null,
                employeeName(occupant) + (origin ? " — пересадка отменена." : " — назначение снято."));
        }, choice);
    }

    function openPhoto(employee) {
        var photo = employeePhoto(employee);
        if (!photo || !photoDialog || !photoImage) return;
        var name = employeeName(employee);
        photoImage.src = photo;
        photoImage.alt = "Фото " + name;
        if (photoCaption) photoCaption.textContent = name;
        openDialog(photoDialog);
    }

    function createAvatar(employee, interactive) {
        var photo = employeePhoto(employee);
        var canOpenPhoto = Boolean(photo && interactive !== false);
        var avatar = createElement(canOpenPhoto ? "button" : "span", "deputy-avatar");
        if (photo) {
            var image = document.createElement("img");
            image.src = photo;
            image.alt = "";
            image.draggable = false;
            avatar.appendChild(image);
            if (canOpenPhoto) {
                avatar.type = "button";
                avatar.setAttribute("aria-label", "Открыть фото " + employeeName(employee));
                avatar.title = "Открыть фото";
                avatar.addEventListener("click", function (event) {
                    event.preventDefault();
                    event.stopPropagation();
                    openPhoto(employee);
                });
            } else {
                avatar.setAttribute("aria-hidden", "true");
            }
        } else {
            avatar.textContent = employeeInitials(employee);
            avatar.setAttribute("aria-hidden", "true");
        }
        return avatar;
    }

    function appendRecordField(label, value, modifier) {
        value = textValue(value).trim();
        if (!recordFields || !value) return;
        var item = createElement("div", "deputy-record-field" + (modifier ? " " + modifier : ""));
        item.appendChild(createElement("dt", "", label));
        item.appendChild(createElement("dd", "", value));
        recordFields.appendChild(item);
        return item.lastElementChild;
    }

    function prepareRecordDialog(kicker, title, subtitle) {
        if (!recordDialog || !recordFields || !recordVisual) return false;
        closeDialog(candidateDialog);
        closeDialog(photoDialog);
        recordDialog.classList.remove("is-specialization", "is-employee");
        recordAssignment.hidden = true;
        if (recordDutyForm) recordDutyForm.hidden = true;
        recordVisual.replaceChildren();
        recordFields.replaceChildren();
        const arrival = recordDialog.querySelector("[data-arrival-actions]");
        if (arrival) arrival.hidden = true;
        if (recordActions) {
            recordActions.querySelectorAll("[data-review-action]").forEach(function (action) { action.remove(); });
        }
        if (recordKicker) recordKicker.textContent = kicker;
        if (recordTitle) recordTitle.textContent = title;
        window.renderNewcomer?.(recordTitle?.parentElement, "");
        if (recordSubtitle) recordSubtitle.textContent = subtitle || "";
        return true;
    }

    function updateRecordDutyFields() {
        var fields = recordDutyForm.elements;
        var status = fields.status.value;
        var reserve = status === "reserve";
        [fields.shift_type, fields.location].forEach(function (field) {
            if (reserve) field.value = "";
            field.disabled = !status || reserve;
            field.closest("label").hidden = field.disabled;
        });
        fields.location.required = status === "other_work";
        var locationHint = fields.location.required ? "обязательно" : "по желанию";
        recordDutyForm.querySelector("[data-duty-shift-hint]").textContent = fields.shift_type.disabled ? "" : "можно уточнить позже";
        recordDutyForm.querySelector("[data-duty-location-hint]").textContent = fields.location.disabled ? "" : locationHint;
        var prompt = "";
        if (!status) prompt = "Выберите состояние для перевода.";
        else if (fields.location.required && !fields.location.value.trim()) prompt = "Укажите, где и чем занят сотрудник.";
        if (recordDutyPrompt.textContent !== prompt) recordDutyPrompt.textContent = prompt;
        recordDutyPrompt.hidden = !prompt;
        recordDutySubmit.disabled = Boolean(prompt) || saving || !planEditable();
    }

    function prepareRecordDuty(employeeId, shiftType) {
        if (!recordDutyForm || !employeeId || !planEditable() || !state.endpoints.off_equipment_transfer) return;
        recordDutyForm.reset();
        recordDutyForm.dataset.employeeId = employeeId;
        recordDutyForm.dataset.planId = state.plan.id;
        recordDutyForm.dataset.planVersion = state.plan.version;
        recordDutyForm.dataset.workDate = state.plan.work_date;
        recordDutyForm.elements.shift_type.value = shiftType || "";
        recordDutyRemoval.hidden = !shiftType;
        recordDutyError.hidden = true;
        recordDutyForm.hidden = false;
        updateRecordDutyFields();
    }

    function openEmployeeRecord(employee, assignmentLabel, shiftType) {
        if (!employee || !prepareRecordDialog("Карточка сотрудника", employeeName(employee), employeeMeta(employee))) return;
        recordDialog.classList.add("is-employee");
        recordVisual.appendChild(createAvatar(employee, false));
        window.renderNewcomer?.(recordTitle?.parentElement, employee.newcomer);
        recordAssignment.hidden = false;
        var date = recordAssignment.querySelector("time");
        date.dateTime = state.plan.work_date;
        date.textContent = state.plan.work_date_label || state.plan.work_date;
        recordAssignment.querySelector("[data-record-posting]").textContent = assignmentLabel || (employee.is_reserve ? "Резерв" : "Свободен");
        recordAssignment.querySelector("[data-record-brigade]").textContent = employee.brigade_label || "Не указана";
        var rotation = textValue(employee.rotation_label).trim();
        if (rotation.toLocaleLowerCase("ru") === textValue(employee.brigade_label).trim().toLocaleLowerCase("ru")) rotation = "";
        appendRecordField("График работы", rotation || "Не указан");
        var phone = appendRecordField("Телефон", employee.phone || "Не указан");
        if (employee.phone && /\d/.test(employee.phone)) {
            var link = createElement("a", "", employee.phone);
            link.href = "tel:" + employee.phone.replace(/[^\d+]/g, "");
            phone.replaceChildren(link);
        }
        appendRecordField("Кадровый статус", employee.status_label || "Активен");
        var presence = employeePresence(employee);
        var connection = appendRecordField("Связь с приложением", presence.label);
        if (presence.clientBadges.length) {
            connection.appendChild(createElement("small", "deputy-record-clients",
                presence.clientBadges.map(function (client) {
                    return (textValue(client.label) || "Приложение")
                        + (client.version ? " · " + textValue(client.version) : "");
                }).join(", ")
            ));
        }
        if (state.plan.arrival_url && (state.plan.unconfirmed || []).includes(employee.id)) {
            window.prepareArrivalDecision(recordDialog, state.plan.arrival_url, employee.id, state.plan.arrival_revision,
                false, async function (decision) {
                    closeDialog(recordDialog);
                    await switchCategory(new URL(location.href), true);
                    showToast(decision === "confirm" ? "Заезд подтверждён" : "Сотрудник отмечен как не заезжающий");
                });
        }
        if (employee.can_change_off_equipment && inDeputyRoster(employee)) prepareRecordDuty(employee.id, shiftType);
        openDialog(recordDialog);
    }

    function addReviewAction(label, callback, primary) {
        if (!recordActions) return;
        var action = createElement("button", "admin-button " + (primary ? "admin-button-primary" : "admin-button-secondary"), label);
        action.type = "button";
        action.setAttribute("data-review-action", "");
        action.addEventListener("click", function () {
            if (!planEditable() || saving) return;
            closeDialog(recordDialog);
            callback();
        });
        recordActions.insertBefore(action, recordActions.lastElementChild);
    }

    function choicesForCrewPosition(employee, position) {
        return (employee.specialization_choices || []).filter(function (choice) {
            return choice.positions.indexOf(position) !== -1;
        });
    }

    function openSpecializationChoice(employee, target, choices) {
        var context = [target.row.equipment.label, target.slot.label].join(" · ");
        if (!prepareRecordDialog("Специализация", employeeName(employee), context)) return;
        recordDialog.classList.add("is-specialization");
        recordVisual.appendChild(createAvatar(employee, false));
        window.renderNewcomer?.(recordTitle?.parentElement, employee.newcomer);
        appendRecordField("Кадровая должность", employee.position_label);
        appendRecordField("Производственная специализация", "Выбранная специализация сохранится в карточке сотрудника для следующих смен.", "is-summary");
        choices.forEach(function (choice) {
            addReviewAction("Сохранить «" + choice.name + "» и назначить", function () {
                requestSeatChange({ employee: employee, source: sourceSeat(employee), specializationId: choice.id }, target);
            }, choices.length === 1);
        });
        if (target.position === "primary") {
            addReviewAction("Указать только в расстановке", function () {
                requestSeatChange({ employee: employee, source: sourceSeat(employee), factual: true }, target);
            });
        }
        openDialog(recordDialog);
    }

    function openSpecializationReview(row, slot) {
        var review = slot.specialization_review || {};
        var choices = choicesForCrewPosition(review, "primary");
        var equipment = row.equipment || {};
        var context = [equipment.type_label, equipment.label, slot.label].filter(Boolean).join(" · ");
        if (!prepareRecordDialog("Специализация", slot.reported_name, context)) return;
        window.renderNewcomer?.(recordTitle?.parentElement, slot.specialization_review?.newcomer);
        recordDialog.classList.add("is-specialization");
        recordVisual.appendChild(createAvatar({full_name: slot.reported_name}, false));

        var required = review.required || state.role.label;
        if (review.warning) {
            var reason = review.current
                ? "Действующая специализация не подходит для этого места."
                : "В карточке сотрудника не сохранена производственная специализация.";
            appendRecordField("Почему появилась пометка", reason + " Для этой техники требуется «" + required + "».", "is-summary is-warning");
        } else if (review.can_assign) {
            appendRecordField("Можно назначить", "Специализация подходит. Нажмите «Назначить сотрудника», затем опубликуйте расстановку.", "is-summary");
        } else {
            appendRecordField("Результат проверки", review.issue || (review.employee_id
                ? "Сотрудник подходит для этого места." : "Требуется сверка карточки сотрудника."), "is-summary");
        }
        appendRecordField("Штатная должность", review.position || "Не указана");
        var savedSpecialization = review.base === undefined ? review.current : review.base;
        appendRecordField("Специализация в карточке", savedSpecialization || "Не указана");
        if (review.current && review.current !== savedSpecialization) {
            appendRecordField("Действующая специализация", review.current);
        }
        if (review.suggested) appendRecordField("По умолчанию для должности", review.suggested);
        if (!review.warning) appendRecordField("Требуется для техники", required);
        if (review.warning) {
            var help = choices.length
                ? "Сотрудник указан только в расстановке. Если это его постоянная работа, выберите специализацию и подтвердите назначение."
                : "Сотрудник указан только в расстановке. Для назначения техники в приложении попросите ОУП проверить специализацию или согласовать временный перевод.";
            appendRecordField("Что делать", help, "is-summary");
        }
        if (planEditable()) {
            if (review.can_assign) {
                addReviewAction("Назначить сотрудника", function () {
                    saveSlot(row, slot, review.employee_id, null, "primary");
                }, true);
            } else if (choices.length) {
                choices.forEach(function (choice) {
                    addReviewAction("Сохранить «" + choice.name + "» и назначить", function () {
                        saveSlot(row, slot, review.employee_id, null, "primary", false, choice.id);
                    }, choices.length === 1);
                });
            } else if (canRequestTransferFor(review.employee_id)) {
                addReviewAction("Запросить перевод", function () {
                    openTransferFor(review.employee_id);
                });
            }
            addReviewAction("Заменить сотрудника", function () {
                openCandidatePicker(row, slot, "primary");
            });
        }
        if (review.can_change_off_equipment) prepareRecordDuty(review.employee_id, slot.shift_type);
        openDialog(recordDialog);
    }

    function equipmentIcon(item) {
        var image = document.createElement("img");
        image.src = item.icon_url;
        image.alt = "";
        image.draggable = false;
        if (item.is_active === false) image.classList.add("is-unavailable");
        return image;
    }

    function equipmentCaption(equipment) {
        var caption = equipment.model_label || equipment.type_label;
        return caption === equipment.label ? "" : caption;
    }

    function openEquipmentRecord(row) {
        var equipment = row && row.equipment || {};
        if (!prepareRecordDialog("Карточка техники", equipment.label || "Техника", equipmentCaption(equipment))) return;
        if (equipment.icon_url) {
            recordVisual.appendChild(equipmentIcon(equipment));
        } else {
            recordVisual.textContent = "Т";
        }
        appendRecordField("Вид техники", equipment.type_label || "Не указан");
        appendRecordField("Модель", equipment.model_label || "Не указана");
        appendRecordField("Статус", equipment.status_label || (equipment.is_active ? "Активна в справочнике" : "Неактивна"));
        appendRecordField("Серийный номер", equipment.serial_number || "Не указан");
        appendRecordField("Принадлежность", equipment.ownership_label || "Не указана");
        (row.slots || []).forEach(function (slot) {
            appendRecordField(slot.label || "Смена", slot.employee ? employeeName(slot.employee) : (slot.reported_name ? slot.reported_name + (slot.specialization_review && slot.specialization_review.warning ? " · Специализация отличается" : "") : "Не назначен"));
            if (state.role.supports_secondary === false) return;
            appendRecordField(
                (slot.label || "Смена") + " · " + (slot.secondary_label || state.secondary_employee_label || "Дополнительный участник"),
                slot.secondary_employee ? employeeName(slot.secondary_employee) : "Не назначен"
            );
        });
        openDialog(recordDialog);
    }

    function pauseCategoryControls() {
        if (pausedPanels.length) return;
        var toolbar = categoryNav.parentElement;
        var panels = Array.from(root.children).concat(Array.from(toolbar.children));
        pausedPanels = panels.filter(function (panel) {
            return panel !== toolbar && panel !== categoryNav && panel !== searchInput?.parentElement && !panel.inert;
        });
        pausedPanels.forEach(function (panel) { panel.inert = true; });
        root.setAttribute("aria-busy", "true");
    }

    function resumeCategoryControls() {
        pausedPanels.forEach(function (panel) { panel.inert = false; });
        pausedPanels = [];
        root.removeAttribute("aria-busy");
    }

    async function switchCategory(url, fromHistory) {
        finishDrag();
        clearPickedSeat(false);
        if (categoryRequest) categoryRequest.abort();
        var controller = new AbortController();
        categoryRequest = controller;
        var api = new URL(categoryNav.dataset.placementUrl, location.origin);
        api.search = url.search;
        pauseCategoryControls();
        updateAutosave("saving", "Загружаю расстановку…");
        try {
            var response = await fetch(api, {credentials: "same-origin", cache: "no-store",
                headers: {"Accept": "application/json"}, signal: controller.signal});
            if (controller !== categoryRequest) return;
            if (response.status === 403 || response.redirected) {
                location.assign(url.href);
                return;
            }
            if (!response.ok) throw Error();
            var result = await response.json();
            if (controller !== categoryRequest) return;
            var payload = result.payload;
            if (textValue(result.access_id) !== categoryNav.dataset.accessId ||
                result.current_date !== categoryNav.dataset.currentDate ||
                Boolean(payload.plan?.watch_read_only) !== Boolean(state.plan.watch_read_only) ||
                JSON.stringify(payload.brigades) !== JSON.stringify(state.brigades)) {
                location.assign(url.href);
                return;
            }
            clearActiveEquipmentRow();
            currentSlot = null;
            hideNotice();
            applyPayload(payload, false);
            if (!fromHistory && url.href !== location.href) history.pushState(null, "", url.href);
            updateAutosave("saved", savedPlacementLabel());
            return true;
        } catch (error) {
            if (controller !== categoryRequest || controller.signal.aborted) return;
            if (fromHistory) {
                location.reload();
                return;
            }
            updateAutosave("error", "Не удалось загрузить вкладку");
            showNotice("Проверьте связь и попробуйте ещё раз.", {title: "Вкладка не открылась"});
        } finally {
            if (controller === categoryRequest) {
                categoryRequest = null;
                resumeCategoryControls();
                updatePublishButton();
            }
        }
    }

    if (categoryNav && categoryNav.dataset.placementUrl) {
        categoryNav.addEventListener("click", function (event) {
            var link = event.target.closest("a[href]");
            if (!link || event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey ||
                event.shiftKey || event.altKey || link.target || !window.AbortController) return;
            if (saving) {
                event.preventDefault();
                showToast("Дождитесь сохранения расстановки.");
                return;
            }
            if (link.hasAttribute("data-off-equipment-link")) return;
            event.preventDefault();
            if (peopleSearch) peopleSearch.clear(true);
            switchCategory(new URL(link.href), false);
        });
        window.addEventListener("popstate", function () {
            if (saving || document.querySelector("dialog[open]") || !window.AbortController) {
                location.reload();
                return;
            }
            if (peopleSearch) peopleSearch.clear(true);
            switchCategory(new URL(location.href), true);
        });
    }

    function renderCategories() {
        if (!categoryNav || (root.hasAttribute("data-deputy-snapshot") && !state.plan.return_for && !state.plan.watch_read_only)) return;
        categoryNav.replaceChildren();
        categoryNav.hidden = false;
        state.categories.forEach(function (category) {
            var link = createElement("a", "", "");
            link.href = category.url || "#";
            if (category.icon_url) link.appendChild(equipmentIcon(category));
            link.appendChild(createElement("strong", "", category.label || category.code));
            var statusLabel = state.plan.housing_preparation ? "План"
                : (category.status === "published" ? "Публикация" : category.status_label || "Черновик");
            var categoryStatus = createElement(
                "small",
                "deputy-category-status",
                state.plan.return_for ? statusLabel : statusLabel + " · r" + textValue(category.revision || 1)
            );
            var categoryDetail = categoryStatus.textContent;
            if (category.published_at_label) categoryDetail += " · " + category.published_at_label;
            link.title = categoryDetail;
            link.setAttribute("aria-label", (category.label || category.code) + " · " + categoryDetail);
            link.setAttribute("data-category-status", category.status || "");
            link.appendChild(categoryStatus);
            var isActive = Boolean(category.active || category.is_active || category.code === state.role.code);
            link.classList.toggle("is-active", isActive);
            if (isActive) link.setAttribute("aria-current", "page");
            if (!category.url) {
                link.addEventListener("click", function (event) { event.preventDefault(); });
            }
            categoryNav.appendChild(link);
        });
        if (categoryNav.dataset.offEquipmentUrl) {
            var offEquipmentLink = createElement("a", "", "");
            offEquipmentLink.href = categoryNav.dataset.offEquipmentUrl;
            offEquipmentLink.setAttribute("data-off-equipment-link", "");
            offEquipmentLink.appendChild(createElement("strong", "", "Без техники"));
            categoryNav.appendChild(offEquipmentLink);
        }
        var current = categoryNav.querySelector('[aria-current="page"]');
        if (current && categoryNav.scrollWidth > categoryNav.clientWidth) {
            var navBox = categoryNav.getBoundingClientRect();
            var currentBox = current.getBoundingClientRect();
            if (currentBox.right > navBox.right) categoryNav.scrollLeft += currentBox.right - navBox.right;
            else if (currentBox.left < navBox.left) categoryNav.scrollLeft += currentBox.left - navBox.left;
        }
    }

    function renderSummary() {
        if (workDate && state.plan.work_date_label) workDate.textContent = textValue(state.plan.work_date_label);
        summaryCounts.forEach(function (node) {
            var key = node.getAttribute("data-summary-count");
            node.textContent = textValue(state.summary[key] || 0);
        });
    }

    function moveDragPreview(event) {
        if (!dragPreview || !event || typeof event.clientX !== "number" || typeof event.clientY !== "number") return;
        dragPreviewPoint = { x: event.clientX, y: event.clientY };
        if (dragPreviewFrame === null) {
            dragPreviewFrame = window.requestAnimationFrame(paintDragPreview);
        }
    }

    function paintDragPreview() {
        dragPreviewFrame = null;
        if (!dragPreview || !dragPreviewPoint) return;
        var padding = 8;
        var left = Math.min(dragPreviewPoint.x + 16, window.innerWidth - dragPreviewWidth - padding);
        var top = Math.min(dragPreviewPoint.y + 16, window.innerHeight - dragPreviewHeight - padding);
        dragPreview.style.transform = "translate3d(" + Math.max(padding, left) + "px, " + Math.max(padding, top) + "px, 0)";
    }

    function clearDropHighlights() {
        Array.prototype.slice.call(root.querySelectorAll(".is-drag-over")).forEach(function (node) {
            node.classList.remove("is-drag-over");
        });
    }

    function removeDragPreview() {
        if (dragPreviewFrame !== null) window.cancelAnimationFrame(dragPreviewFrame);
        dragPreviewFrame = null;
        dragPreviewPoint = null;
        if (dragPreview) {
            dragPreview.remove();
            dragPreview = null;
        }
        if (transparentDragImage) {
            transparentDragImage.remove();
            transparentDragImage = null;
        }
    }

    function applyDragPreviewTheme(preview) {
        if (!preview || !shell || typeof window.getComputedStyle !== "function") return;
        var styles = window.getComputedStyle(shell);
        [
            "--admin-panel",
            "--admin-ink",
            "--admin-line",
            "--admin-green",
            "--admin-green-soft",
            "--admin-muted"
        ].forEach(function (token) {
            var value = styles.getPropertyValue(token).trim();
            if (value) preview.style.setProperty(token, value);
        });
    }

    function finishDrag() {
        if (!dragPayload && !dragPreview && !dragSourceEquipmentId && !dragTargetEquipmentId) return;
        Array.prototype.slice.call(root.querySelectorAll(".is-dragging")).forEach(function (node) {
            node.classList.remove("is-dragging");
        });
        clearDropHighlights();
        var previousSourceId = dragSourceEquipmentId;
        dragSourceEquipmentId = "";
        clearDragTargetEquipmentRow();
        syncEquipmentRowState(previousSourceId);
        removeDragPreview();
        dragPayload = null;
        hoveredSeat = null;
        if (dragExpandedBoard) {
            dragExpandedBoard = false;
            renderBoard(true);
        }
        updateSeatTargets();
    }

    function createDragPreview(employee, event) {
        removeDragPreview();
        var preview = createElement("div", "deputy-drag-preview is-visible");
        preview.appendChild(createAvatar(employee, false));
        var main = createElement("span", "deputy-employee-main");
        main.appendChild(createElement("strong", "", employeeName(employee)));
        main.appendChild(createElement("small", "", employeeMeta(employee) || "Сотрудник"));
        main.appendChild(createPresenceBadge(employee, false));
        preview.appendChild(main);
        applyDragPreviewTheme(preview);
        document.body.appendChild(preview);
        dragPreview = preview;
        dragPreviewWidth = preview.offsetWidth || 280;
        dragPreviewHeight = preview.offsetHeight || 56;
        preview.style.left = "0px";
        preview.style.top = "0px";
        moveDragPreview(event);

        transparentDragImage = createElement("span", "deputy-transparent-drag-image");
        document.body.appendChild(transparentDragImage);
        return transparentDragImage;
    }

    function bindDragSource(node, employee) {
        var assigned = Boolean(sourceForEmployee(employee).source_equipment_id);
        function canDrag() {
            return planEditable() && (assigned || inDeputyRoster(employee)) && !employee.disabled && !employee.busy;
        }
        node.draggable = canDrag();
        node.classList.toggle("is-disabled", !node.draggable && Boolean(employee.disabled || employee.busy));
        if (!node.draggable) return;
        node.addEventListener("dragstart", function (event) {
            if (!canDrag() || saving || categoryRequest) {
                if (event.preventDefault) event.preventDefault();
                finishDrag();
                return;
            }
            clearPickedSeat(false);
            var source = sourceSeat(employee);
            if (assigned && !source) {
                event.preventDefault();
                return;
            }
            dragPayload = {
                employee: employee,
                source: source
            };
            dragSourceEquipmentId = source ? equipmentRowId(source.row) : "";
            syncEquipmentRowState(dragSourceEquipmentId);
            node.classList.add("is-dragging");
            dragExpandedBoard = equipmentRowNodes.size < state.rows.length && Boolean(currentQuery() || currentFilter !== "all");
            if (dragExpandedBoard) renderBoard(true);
            updateSeatTargets();
            if (event.dataTransfer) {
                event.dataTransfer.effectAllowed = "move";
                event.dataTransfer.setData("text/plain", textValue(employee.id));
                event.dataTransfer.setDragImage(createDragPreview(employee, event), 0, 0);
            }
        });
        node.addEventListener("drag", moveDragPreview);
        node.addEventListener("dragend", finishDrag);
    }

    function markArrival(card, main, employee) {
        if (!(state.plan.unconfirmed || []).includes(Number(employee.id))) return;
        card.classList.add("arrival-missing");
        main.appendChild(createElement("small", "arrival-label", "Нет в списке заезда"));
    }

    function createEmployeeCard(employee) {
        var card = createElement("article", "deputy-employee-card");
        card.setAttribute("data-search-employee", employee.id);
        card.setAttribute("role", "listitem");
        var canAssign = inDeputyRoster(employee) && !employee.chooseCategory;
        card.appendChild(createAvatar(employee));
        var main = createElement("span", "deputy-employee-main");
        var details = createElement(canAssign ? "button" : "strong", canAssign ? "deputy-employee-details" : "", employeeName(employee));
        if (canAssign) {
            details.type = "button";
            details.setAttribute("aria-label", "Открыть карточку сотрудника: " + employeeName(employee));
            details.addEventListener("click", function () { openEmployeeRecord(employee); });
        }
        main.appendChild(details);
        if (employee.choice_roles?.length > 1) {
            main.appendChild(createElement("small", "", "Выберите вид техники"));
            var routes = createElement("span", "deputy-role-choices");
            state.categories.filter(category => employee.choice_roles.includes(category.code)).forEach(category => {
                var tab = createElement("button", "admin-button admin-button-secondary", category.label);
                tab.type = "button";
                if (category.code === state.role.code && !employee.chooseCategory) tab.setAttribute("aria-current", "true");
                tab.addEventListener("click", () => peopleSearch.reveal(employee, {role: category.code}));
                routes.appendChild(tab);
            });
            main.appendChild(routes);
            if (employee.chooseCategory) {
                appendEmployeeBadges(main, employee);
                card.appendChild(main);
                return card;
            }
        }
        var positionLabel = employeeMeta(employee) || "Сотрудник";
        if (employee.is_reserve) positionLabel = "Резерв · " + positionLabel;
        var position = createElement("small", "", positionLabel);
        position.title = positionLabel;
        main.appendChild(position);
        appendEmployeeBadges(main, employee);
        markArrival(card, main, employee);
        if (canAssign && card.classList.contains("arrival-missing")) {
            card.addEventListener("click", event => {
                if (!event.target.closest("button, a")) openEmployeeRecord(employee);
            });
        }
        card.appendChild(main);
        if (!canAssign) {
            main.appendChild(createElement("small", "", "Бригада " + employee.brigade_code + " · только просмотр"));
            return card;
        }
        if (employee.specialization_choices?.length) {
            main.appendChild(createElement("small", "deputy-choice-note", "Уточните специализацию при назначении"));
        } else main.appendChild(createPresenceBadge(employee, false));
        bindDragSource(card, employee);
        if (card.draggable) card.appendChild(createSeatChoice(employee,
            employee.choice_roles?.length ? "Выбрать машину" : "Выбрать", "deputy-employee-pick"));
        return card;
    }

    function createSeatChoice(employee, label, className) {
        var control = createElement("button", "deputy-seat-choice " + className);
        control.type = "button";
        control.setAttribute("data-seat-select", employee.id);
        control.setAttribute("aria-pressed", "false");
        control.setAttribute("aria-label", label + " · " + employeeName(employee));
        var handle = createElement("span", "deputy-seat-grip", "⠿");
        handle.setAttribute("aria-hidden", "true");
        control.appendChild(handle);
        control.appendChild(createElement("span", "", label));
        control.addEventListener("click", function (event) { pickSeatEmployee(employee, control, event.detail === 0); });
        return control;
    }

    function reconcileChildren(container, nodes) {
        var wanted = new Set(nodes);
        Array.from(container.children).forEach(function (node) {
            if (!wanted.has(node)) node.remove();
        });
        nodes.forEach(function (node, index) {
            var current = container.children[index] || null;
            if (current !== node) container.insertBefore(node, current);
        });
    }

    function renderEmployees(reuseNodes, context) {
        if (!employeeList) return;
        context = context || searchContext();
        var visible = context.brigadeEmployees;
        if (context.query && context.employeeMode) {
            visible = context.employeeMatches.map(function (match) { return match.employee; });
        } else if (context.query && !context.rowMatches.length) {
            visible = [];
        }
        var nextEmployeeNodes = new Map();
        var cards = visible.map(function (employee) {
            var id = textValue(employee.id);
            var fingerprint = JSON.stringify([employee, activeRosterExtensionUntil(employee), (state.plan.unconfirmed || []).includes(employee.id)]);
            var previous = reuseNodes && employeeCardNodes.get(id);
            var node = previous && previous.fingerprint === fingerprint ? previous.node : createEmployeeCard(employee);
            nextEmployeeNodes.set(id, { node: node, fingerprint: fingerprint });
            return node;
        });
        employeeCardNodes = nextEmployeeNodes;
        if (reuseNodes) reconcileChildren(employeeList, cards);
        else employeeList.replaceChildren.apply(employeeList, cards);
        employeeList.hidden = visible.length === 0;
        if (availableCount) {
            availableCount.textContent = context.query && context.employeeMode
                ? (peopleSearch && peopleSearch.target() ? textValue(visible.length) : visible.length + " из " + context.brigadeEmployees.length)
                : (context.query && !context.rowMatches.length
                    ? "0 из " + context.brigadeEmployees.length
                    : textValue(context.brigadeEmployees.length));
        }
        if (employeeEmpty) {
            employeeEmpty.hidden = visible.length !== 0;
            employeeEmpty.textContent = context.query
                ? "Среди свободных сотрудников совпадений нет."
                : ((currentBrigade === "all" || currentBrigade === "watch") ? "Свободных сотрудников нет." : "В бригаде " + currentBrigade + " свободных сотрудников нет.");
        }
    }

    function scheduleRosterExpiry() {
        window.clearTimeout(rosterExpiryTimer);
        nextRosterExpiry = Infinity;
        var now = Date.now();
        function considerExpiry(employee) {
            if (!employee || !employee.extension_expires_at) return;
            var expiry = Date.parse(employee.extension_expires_at);
            if (expiry > now && expiry < nextRosterExpiry) nextRosterExpiry = expiry;
        }
        state.employees.concat(state.factual_candidates).forEach(considerExpiry);
        state.rows.forEach(function (row) {
            (row.slots || []).forEach(function (slot) {
                considerExpiry(slot.employee);
                considerExpiry(slot.secondary_employee);
                considerExpiry(slot.specialization_review);
            });
        });
        if (Number.isFinite(nextRosterExpiry)) {
            rosterExpiryTimer = window.setTimeout(refreshExpiredRoster, Math.min(nextRosterExpiry - now, 2147483647));
        }
    }

    function refreshExpiredRoster() {
        if (Date.now() >= nextRosterExpiry && Number.isFinite(nextRosterExpiry)) {
            if (dragPayload) {
                window.clearTimeout(rosterExpiryTimer);
                rosterExpiryTimer = window.setTimeout(refreshExpiredRoster, 300);
                return;
            }
            if (pickedSeat && !choiceStillAvailable(pickedSeat)) clearPickedSeat(false);
            if (boardBody) boardBody.querySelectorAll(".deputy-extension-badge").forEach(function (badge) {
                if (Date.parse(badge.getAttribute("data-expires-at")) <= Date.now()) badge.remove();
            });
            renderEmployees(true);
            if (candidateDialog && candidateDialog.open) renderCandidatePicker();
        }
        scheduleRosterExpiry();
    }

    function rowHasConflict(row) {
        return Boolean(row.conflict || (row.slots || []).some(function (slot) {
            return slot.conflict || slot.secondary_conflict;
        }));
    }

    function rowHasChanged(row) {
        return Boolean(row.changed || (row.slots || []).some(function (slot) {
            return slot.changed || slot.secondary_changed;
        }));
    }

    function rowIsUnfilled(row) {
        return (row.slots || []).some(function (slot) { return !slot.employee; });
    }

    function rowIsAssigned(row) {
        return (row.slots || []).some(function (slot) {
            return Boolean(slot.employee || slot.secondary_employee);
        });
    }

    function rowMatchesFilter(row) {
        if (currentFilter === "assigned") return rowIsAssigned(row);
        if (currentFilter === "unfilled") return rowIsUnfilled(row);
        if (currentFilter === "conflict") return rowHasConflict(row);
        if (currentFilter === "changed") return rowHasChanged(row);
        return true;
    }

    function neutralStatus(label) {
        return ["", "исправен", "исправна", "активен", "активна", "в работе", "норма"].indexOf(textValue(label).trim().toLocaleLowerCase("ru")) !== -1;
    }

    function attentionLabel(row) {
        if (typeof row.attention === "string") return row.attention;
        if (row.issue) return textValue(row.issue);
        if (rowHasConflict(row)) return "Конфликт назначения";
        return "";
    }

    function createEquipmentCell(row) {
        var equipment = row.equipment || {};
        var wrapper = createElement("div", "deputy-equipment-cell");
        if (equipment.is_robot) wrapper.classList.add("is-robot");
        wrapper.tabIndex = 0;
        wrapper.setAttribute("role", "button");
        wrapper.setAttribute("aria-label", "Открыть карточку техники " + textValue(equipment.label)
            + (equipment.is_in_repair ? ", в ремонте" : ""));
        wrapper.title = "Двойной клик — открыть карточку техники";
        if (equipment.icon_url) {
            var iconWrap = createElement("span", "deputy-equipment-icon");
            iconWrap.appendChild(equipmentIcon(equipment));
            wrapper.appendChild(iconWrap);
        }
        var main = createElement("span", "deputy-equipment-main");
        main.appendChild(createElement("strong", "", equipment.label || "Техника"));
        var caption = equipmentCaption(equipment);
        if (caption) main.appendChild(createElement("small", "", caption));
        var stateBadge = createElement("span", "deputy-equipment-state", "Выбрано");
        stateBadge.setAttribute("aria-hidden", "true");
        main.appendChild(stateBadge);
        var issue = attentionLabel(row);
        var status = textValue(equipment.status_label);
        if (equipment.is_in_repair) {
            main.appendChild(createElement("span", "deputy-repair-badge", "В ремонте"));
        }
        var note = issue || (!equipment.is_in_repair && !neutralStatus(status) ? status : "");
        if (note) {
            var noteNode = createElement("span", "deputy-equipment-note" + (rowHasConflict(row) ? " is-danger" : ""), note);
            main.appendChild(noteNode);
        }
        wrapper.appendChild(main);
        wrapper.addEventListener("click", function () {
            if (phone?.active && !pickedSeat) openEquipmentRecord(row);
        });
        wrapper.addEventListener("dblclick", function (event) {
            if (phone?.active) return;
            event.preventDefault();
            openEquipmentRecord(row);
        });
        wrapper.addEventListener("keydown", function (event) {
            if (event.key !== "Enter") return;
            event.preventDefault();
            openEquipmentRecord(row);
        });
        return wrapper;
    }

    function renderCandidatePicker() {
        if (!candidateList || !currentSlot) return;
        var query = normalizeSearch(candidateSearchInput && candidateSearchInput.value);
        var tractorSearch = query && currentSlot.position === "primary" && state.role.code === "crew_tractor";
        var matchesScope = tractorSearch ? inDeputyRoster : employeeMatchesBrigade;
        var visibleEmployees = candidateEmployees.filter(matchesScope);
        var reserves = new Set(visibleEmployees.filter(availableReserve));
        if (tractorSearch) {
            state.booked_drivers.filter(matchesScope).forEach(function (employee) {
                visibleEmployees.push(employee);
            });
        }
        var factualOnly = new Set();
        state.factual_candidates.filter(matchesScope).forEach(function (employee) {
            if (choicesForCrewPosition(employee, currentSlot.position).length) {
                visibleEmployees.push(employee);
            } else if (currentSlot.position === "primary") {
                factualOnly.add(employee);
                if (query || factualCandidates?.checked) visibleEmployees.push(employee);
            }
        });
        if (factualCandidatesControl) factualCandidatesControl.hidden = Boolean(query) || !factualOnly.size;
        var candidates = rankedEmployeeMatches(visibleEmployees, query).map(function (match) {
            return match.employee;
        });
        if (reserves.size && seatOccupant(currentSlot)) {
            candidates.sort((a, b) => Number(reserves.has(b)) - Number(reserves.has(a)));
        }
        candidateList.replaceChildren();
        if (candidateCount) {
            candidateCount.textContent = query
                ? "Найдено: " + candidates.length
                : "Кандидатов: " + visibleEmployees.length;
        }
        if (candidateSearchClear) candidateSearchClear.hidden = !query;
        candidates.forEach(function (employee) {
            var button = createElement("button", "deputy-candidate");
            button.type = "button";
            button.disabled = Boolean(employee.disabled || employee.busy || (employee.truck_move && seatOccupant(currentSlot)));
            button.appendChild(createAvatar(employee, false));
            var main = createElement("span", "deputy-employee-main");
            main.appendChild(createElement("strong", "", employeeName(employee)));
            var detail = employee.busy_reason || employee.assigned_label || employeeMeta(employee) || "Сотрудник";
            if (reserves.has(employee)) detail = "Резерв · " + detail;
            else if (phone?.active && !button.disabled && !employee.assigned_label && !employee.busy_reason &&
                    state.employees.includes(employee)) detail = "Свободен · " + detail;
            main.appendChild(createElement("small", "", detail));
            appendEmployeeBadges(main, employee);
            var choices = choicesForCrewPosition(employee, currentSlot.position);
            var factual = factualOnly.has(employee);
            if (choices.length) {
                main.appendChild(createElement("small", "", "Можно сохранить специализацию при назначении"));
            } else if (factual) {
                main.appendChild(createElement("small", "deputy-candidate-issue", employee.specialization_issue));
            }
            button.appendChild(main);
            if (employee.truck_move && !button.disabled) {
                button.appendChild(createElement("span", "deputy-factual-action", "Пересадить"));
            } else if (employee.truck_move) {
                main.appendChild(createElement("small", "deputy-candidate-issue",
                    "Для пересадки выберите свободное место на тягаче."));
            } else if (employee.busy && employee.assigned_label) {
                main.appendChild(createElement("small", "deputy-candidate-issue",
                    "Сначала освободите прежнее место."));
            } else if (factual && !button.disabled) {
                button.appendChild(createElement("span", "deputy-factual-action", "В расстановку"));
            } else if (!choices.length) {
                button.appendChild(createPresenceBadge(employee));
            }
            button.addEventListener("click", function () {
                if (button.disabled || !currentSlot) return;
                var target = currentSlot;
                var choice = { employee: employee, source: sourceSeat(employee), factual: factual };
                closeDialog(candidateDialog, { preserveEquipmentActive: true });
                if (choices.length) {
                    openSpecializationChoice(employee, target, choices);
                    return;
                }
                requestSeatChange(choice, target);
            });
            candidateList.appendChild(button);
        });
        if (!candidates.length) {
            var emptyMessage;
            if (query) {
                emptyMessage = "По вашему запросу сотрудники не найдены.";
            } else {
                emptyMessage = currentBrigade === "all" || currentBrigade === "watch"
                    ? "Свободных сотрудников нет."
                    : "В бригаде " + currentBrigade + " подходящих сотрудников нет.";
            }
            candidateList.appendChild(createElement("p", "deputy-empty-state", emptyMessage));
        }
        candidateList.scrollTop = 0;
    }

    function clearCandidateSearch(restoreFocus) {
        if (!candidateSearchInput) return;
        candidateSearchInput.value = "";
        renderCandidatePicker();
        if (restoreFocus && typeof candidateSearchInput.focus === "function") {
            candidateSearchInput.focus({ preventScroll: true });
        }
    }

    function focusFirstCandidate() {
        if (!candidateList) return false;
        var candidate = Array.prototype.slice.call(candidateList.querySelectorAll(".deputy-candidate"))
            .find(function (item) { return !item.disabled; });
        if (!candidate || typeof candidate.focus !== "function") return false;
        candidate.focus({ preventScroll: true });
        return true;
    }

    function openCandidatePicker(row, slot, position) {
        if (!planEditable() || saving || !candidateDialog || !candidateList) return;
        position = position === "secondary" ? "secondary" : "primary";
        var employeeKey = position === "secondary" ? "secondary_employee" : "employee";
        currentSlot = { row: row, slot: slot, position: position };
        setActiveEquipmentRow(row);
        if (candidateContext) {
            candidateContext.textContent = seatLabel(currentSlot);
        }
        var candidatesById = new Map();
        state.employees.filter(function (employee) {
            return employeeCanFillPosition(employee, position);
        }).forEach(function (employee) {
            candidatesById.set(textValue(employee.id), employee);
        });
        state.rows.forEach(function (candidateRow) {
            (candidateRow.slots || []).forEach(function (candidateSlot) {
                [
                    { key: "employee", position: "primary", label: state.role.primary_label || (state.role.code === "driver" ? "Водитель" : "Машинист") },
                    { key: "secondary_employee", position: "secondary", label: candidateSlot.secondary_label || state.secondary_employee_label }
                ].forEach(function (assignment) {
                    var assigned = candidateSlot[assignment.key];
                    if (!assigned || !employeeCanFillPosition(assigned, position)) return;
                    if (assignment.position === "primary" && candidateSlot.truck_origin) return;
                    var assignedEmployee = Object.assign({}, assigned, {
                        source_equipment_id: candidateRow.equipment && candidateRow.equipment.id,
                        source_shift_type: candidateSlot.shift_type,
                        source_position: assignment.position,
                        assigned_label: [candidateRow.equipment && (phone?.active ? "№ " : "") + candidateRow.equipment.label, shiftLabel(candidateSlot), assignment.label]
                            .filter(Boolean).join(" · ")
                    });
                    candidatesById.set(textValue(assignedEmployee.id), assignedEmployee);
                });
            });
        });
        candidateEmployees = Array.from(candidatesById.values());
        if (factualCandidates) factualCandidates.checked = false;
        if (candidateSearchInput) candidateSearchInput.value = "";
        renderCandidatePicker();
        var candidateTitle = candidateDialog.querySelector("#deputy-candidate-title");
        candidateTitle.textContent = seatOccupant(currentSlot) ? "Кого назначить вместо сотрудника?" : "Кого назначить?";
        if (clearSlotButton) clearSlotButton.hidden = !(slot[employeeKey] || (position === "primary" && slot.reported_name));
        openDialog(candidateDialog);
        var coarseMobilePointer = window.matchMedia
            && window.matchMedia("(max-width: 720px) and (pointer: coarse)").matches;
        if (candidateSearchInput && !phone?.active && !coarseMobilePointer && typeof candidateSearchInput.focus === "function") {
            candidateSearchInput.focus({ preventScroll: true });
        }
    }

    function findSlot(equipmentId, shiftType, position) {
        var matched = null;
        state.rows.some(function (row) {
            if (textValue(row.equipment && row.equipment.id) !== textValue(equipmentId)) return false;
            var slot = (row.slots || []).find(function (candidate) {
                return textValue(candidate.shift_type) === textValue(shiftType);
            });
            if (!slot) return false;
            matched = { row: row, slot: slot, position: position === "secondary" ? "secondary" : "primary" };
            return true;
        });
        return matched;
    }

    function openRequestedReplacement() {
        // The app contract can still be checking the server when this page first renders.
        if (!/^#reserve-/.test(location.hash) || !contractAllowsMutation()) return;
        var url = new URL(location.href);
        var params = url.searchParams;
        var candidate = /^#reserve-([1-9][0-9]*)$/.exec(url.hash);
        var equipment = params.get("replace_equipment");
        var shift = params.get("replace_shift");
        var person = params.get("replace_person");
        var date = params.get("replace_date");
        var keys = ["replace_equipment", "replace_shift", "replace_person", "replace_date"];
        var unique = keys.every(key => params.getAll(key).length === 1);
        keys.forEach(key => params.delete(key));
        history.replaceState(history.state, "", url.pathname + url.search);

        if (!candidate || !unique || !["day", "night"].includes(shift)
                || !currentWatchBoard() || date !== state.plan.work_date
                || params.has("housing") || params.has("plan") || params.has("return_for")
                || (params.has("role") && params.get("role") !== state.role.code)
                || (params.has("date") && params.get("date") !== date)
                || !planEditable() || !seatConfirmDialog) {
            showNotice("Откройте подбор замены заново в действующей расстановке своей вахты.");
            return;
        }
        if (saving || categoryRequest || pickedSeat || dragPayload || currentQuery() || document.querySelector("dialog[open]")) return;
        // Never pass a vacant seat to requestSeatChange. On desktop that would assign immediately.
        var target = findSlot(equipment, shift, "primary");
        if (!target?.slot.employee?.id || textValue(target.slot.employee.id) !== person
                || !inDeputyRoster(target.slot.employee) || target.slot.reported_name) {
            showNotice("Состав экипажа изменился. Выберите выбывшего сотрудника заново.");
            return;
        }
        var employee = state.employees.find(item => textValue(item.id) === candidate[1]);
        if (!employee || !availableReserve(employee) || !employeeMatchesBrigade(employee)
                || !employeeCanFillPosition(employee, "primary")) {
            showNotice("Сотрудник недоступен для этой подмены. Выберите другого сотрудника.");
            return;
        }
        requestSeatChange({employee: employee, source: null}, target);
    }

    function reportedOccupant(slot) {
        var review = slot.specialization_review || {};
        if (!slot.reported_name || !review.employee_id) return null;
        return {id: review.employee_id, full_name: slot.reported_name, position: review.position,
            newcomer: review.newcomer,
            extension_until: review.extension_until, extension_expires_at: review.extension_expires_at,
            reported: true, eligible_positions: ["primary"]};
    }

    function createCrewPosition(row, slot, position) {
        var isSecondary = position === "secondary";
        var employeeKey = isSecondary ? "secondary_employee" : "employee";
        var employee = slot[employeeKey];
        var reportedName = !employee && !isSecondary && slot.reported_name;
        var review = slot.specialization_review || {};
        var occupant = employee || (reportedName && (reportedOccupant(slot) || {full_name: reportedName, position: review.position}));
        var changed = isSecondary ? slot.secondary_changed : slot.changed;
        var conflict = isSecondary ? slot.secondary_conflict : slot.conflict;
        var issue = isSecondary ? slot.secondary_issue : slot.issue;
        var positionLabel = isSecondary
            ? (slot.secondary_label || state.secondary_employee_label || "Дополнительный участник")
            : (state.role.primary_label || (state.role.code === "driver" ? "Водитель" : "Машинист"));
        var button = createElement("div", "deputy-crew-position is-" + position);
        button.setAttribute("data-seat-key", slot.shift_type + ":" + position);
        if (isSecondary && state.role.secondary_kind) button.dataset.crewKind = state.role.secondary_kind;
        var target = { row: row, slot: slot, position: position };
        seatTargets.set(button, target);
        function actOnSeat() {
            if (!pickedSeat) {
                if (!isSecondary && slot.truck_origin) {
                    requestSeatRemoval(target);
                    return;
                }
                openCandidatePicker(row, slot, position);
                return;
            }
            var reason = seatBlockReason(pickedSeat, target);
            if (reason) {
                updateSeatGuide(reason);
                return;
            }
            var choice = pickedSeat;
            clearPickedSeat(false);
            requestSeatChange(choice, target);
        }
        if (occupant) {
            button.setAttribute("data-search-employee", employee ? employee.id : review.employee_id);
            button.setAttribute("data-search-equipment", row.equipment.id);
            button.setAttribute("data-search-shift", slot.shift_type);
            button.setAttribute("data-search-position", position);
        }
        button.classList.toggle("is-disabled", !planEditable());
        button.classList.toggle("has-employee", Boolean(occupant));
        button.classList.toggle("has-conflict", Boolean(conflict));
        button.appendChild(createElement("span", "deputy-crew-position-label", positionLabel));

        if (occupant) {
            button.appendChild(createAvatar(occupant));
            var person = createElement("button", "deputy-slot-person");
            person.type = "button";
            person.setAttribute("aria-label", "Открыть карточку сотрудника: " + employeeName(occupant));
            var main = createElement("span", "deputy-employee-main");
            main.appendChild(createElement("strong", "", employeeName(occupant)));
            main.appendChild(createElement("small", isSecondary ? "deputy-crew-label" : "", isSecondary ? positionLabel : employeeMeta(occupant) || positionLabel));
            markArrival(button, main, occupant);
            appendEmployeeBadges(main, occupant);
            person.appendChild(main);
            var flags = createElement("span", "deputy-slot-flags");
            if (reportedName) {
                var warning = !slot.specialization_review || review.warning;
                var label = review.can_assign ? "Можно назначить" : "Фактический состав";
                if (warning) label = review.current === "" ? "Специализация не указана" : "Специализация отличается";
                var badge = createElement("span", "deputy-specialization-review" + (warning ? "" : " is-resolved"));
                badge.appendChild(createElement("span", "deputy-review-label", label));
                badge.appendChild(createElement("span", "deputy-review-symbol", warning ? "!" : "Ф"));
                flags.appendChild(badge);
                person.classList.add("has-specialization-review");
                person.title = label + " — открыть пояснение";
                person.setAttribute("aria-label", label + ": " + reportedName);
                person.setAttribute("data-role-readonly-safe", "");
                person.addEventListener("click", function () { openSpecializationReview(row, slot); });
            } else {
                flags.appendChild(createPresenceBadge(employee));
            }
            if (changed) {
                var changeFlag = createElement("span", "deputy-slot-flag", "Изм.");
                changeFlag.title = "Назначение изменено";
                flags.appendChild(changeFlag);
            }
            if (conflict) flags.appendChild(createElement("span", "deputy-slot-flag is-conflict", "!"));
            person.appendChild(flags);
            button.appendChild(person);
            var moveEmployee = occupant.id
                ? Object.assign({}, occupant, {
                    source_equipment_id: row.equipment && row.equipment.id,
                    source_shift_type: slot.shift_type,
                    source_position: position
                }) : null;
            var stagedMove = !isSecondary && slot.truck_origin;
            if (moveEmployee && !stagedMove) bindDragSource(button, moveEmployee);
            if (employee) {
                var equipmentLabel = [row.equipment.type_label, row.equipment.label].filter(Boolean).join(" ");
                var assignmentLabel = [equipmentLabel, slot.label, positionLabel].filter(Boolean).join(" · ");
                person.addEventListener("click", function () { openEmployeeRecord(employee, assignmentLabel, slot.shift_type); });
            }
            if (planEditable()) {
                var controls = createElement("div", "deputy-slot-controls");
                if (button.draggable) controls.appendChild(createSeatChoice(moveEmployee, "Пересадить", "deputy-slot-move"));
                target.actionLabel = stagedMove ? "Отменить" : "Заменить";
                target.actionDescription = (stagedMove ? "Отменить пересадку" : "Заменить сотрудника") + " · " + seatLabel(target);
                var editButton = createElement("button", "deputy-slot-edit deputy-slot-action", target.actionLabel);
                editButton.type = "button";
                editButton.setAttribute("aria-label", target.actionDescription);
                editButton.addEventListener("click", actOnSeat);
                controls.appendChild(editButton);
                button.appendChild(controls);
            }
        } else if (root.hasAttribute("data-deputy-snapshot")) {
            button.appendChild(createElement("span", "deputy-slot-unassigned", isSecondary ? "Свободно" : "Не назначен"));
        } else {
            target.actionLabel = isSecondary ? "Добавить" : "Назначить";
            target.actionDescription = "Назначить сотрудника: " + textValue(slot.label) + " · " + positionLabel
                + " · " + row.equipment.label;
            var emptyAction = createElement("button", "deputy-slot-empty deputy-slot-action", target.actionLabel);
            if (isSecondary) emptyAction.setAttribute("data-extra-seat", state.role.secondary_kind === "assistant" ? "Помощник" : positionLabel);
            emptyAction.type = "button";
            emptyAction.disabled = !planEditable();
            emptyAction.setAttribute("aria-label", target.actionDescription);
            emptyAction.addEventListener("click", actOnSeat);
            button.appendChild(emptyAction);
        }
        if (issue) button.appendChild(createElement("span", "deputy-slot-issue", issue));
        button.addEventListener("click", function (event) {
            if (pickedSeat && !phone?.active && !event.target.closest("button")) actOnSeat();
        });
        button.addEventListener("dragover", function (event) {
            if (!dragPayload || !planEditable() || saving) return;
            if (hoveredSeat !== button) {
                hoveredSeat = button;
                updateSeatGuide(seatBlockReason(dragPayload, target) || seatVerb(dragPayload, target) + " · " + seatLabel(target));
            }
            if (!button.classList.contains("is-seat-target")) return;
            event.preventDefault();
            if (!button.classList.contains("is-drag-over")) button.classList.add("is-drag-over");
            setDragTargetEquipmentRow(row);
            if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
        });
        button.addEventListener("dragleave", function (event) {
            if (event.relatedTarget && button.contains(event.relatedTarget)) return;
            button.classList.remove("is-drag-over");
            clearDragTargetEquipmentRow(row);
            if (hoveredSeat === button) {
                hoveredSeat = null;
                updateSeatGuide();
            }
        });
        button.addEventListener("drop", function (event) {
            if (!dragPayload || !planEditable() || saving) return;
            event.preventDefault();
            var choice = dragPayload;
            var reason = seatBlockReason(choice, target);
            finishDrag();
            if (!reason) requestSeatChange(choice, target);
        });
        return button;
    }

    function createSlot(row, slot) {
        var wrapper = createElement("div", "deputy-slot");
        wrapper.appendChild(createCrewPosition(row, slot, "primary"));
        if (state.role.supports_secondary !== false) wrapper.appendChild(createCrewPosition(row, slot, "secondary"));
        return wrapper;
    }

    function renderBoard(reuseNodes, context) {
        if (!boardBody) return;
        context = context || searchContext();
        var rows = state.rows.filter(rowMatchesFilter);
        if (context.query && (!context.employeeMode || (peopleSearch && !peopleSearch.target()))) {
            rows = context.rowMatches.map(function (match) { return match.row; });
        }
        if (dragExpandedBoard) {
            // Keep the grabbed row under the pointer and append the destinations hidden by search.
            var shown = new Set(rows.map(equipmentRowId));
            rows = rows.concat(state.rows.filter(function (row) { return !shown.has(equipmentRowId(row)); }));
        }
        if (boardEmpty) boardEmpty.hidden = rows.length > 0;

        var nextRowNodes = new Map();
        var rebuiltIds = [];
        var rowNodes = rows.map(function (row) {
            var id = equipmentRowId(row);
            var fingerprint = JSON.stringify(row);
            var previous = reuseNodes && equipmentRowNodes.get(id);
            var entry = previous;
            if (!previous || previous.fingerprint !== fingerprint) {
                entry = { node: createEquipmentRow(row), fingerprint: fingerprint, number: machineNumberKey(row.equipment.label) };
                rebuiltIds.push(id);
            }
            nextRowNodes.set(id, entry);
            return entry.node;
        });
        equipmentRowNodes = nextRowNodes;
        if (reuseNodes) reconcileChildren(boardBody, rowNodes);
        else boardBody.replaceChildren.apply(boardBody, rowNodes);
        rebuiltIds.forEach(syncEquipmentRowState);
        if (pickedSeat) filterSeatMachines();
    }

    function createEquipmentRow(row) {
        var tr = document.createElement("tr");
        tr.classList.add("deputy-equipment-row");
        tr.classList.toggle("is-in-repair", Boolean(row.equipment.is_in_repair));
        tr.setAttribute("data-equipment-id", equipmentRowId(row));
        tr.classList.toggle("has-attention", Boolean(row.attention || row.issue));
        tr.classList.toggle("has-conflict", rowHasConflict(row));
        tr.addEventListener("pointerdown", function () { setActiveEquipmentRow(row); });
        tr.addEventListener("focusin", function () { setActiveEquipmentRow(row); });
        var equipmentCell = document.createElement("td");
        equipmentCell.appendChild(createEquipmentCell(row));
        tr.appendChild(equipmentCell);
        [0, 1].forEach(function (index) {
            var slot = (row.slots || [])[index] || {
                shift_type: index === 0 ? "day" : "night",
                label: index === 0 ? "Смена 1" : "Смена 2",
                employee: null
            };
            var cell = document.createElement("td");
            cell.appendChild(createSlot(row, slot));
            tr.appendChild(cell);
        });
        return tr;
    }

    function updatePublishButton() {
        root.querySelectorAll("[data-swap-shifts]").forEach(function (button) {
            button.hidden = !canSwapShifts();
            button.disabled = saving || Boolean(categoryRequest);
        });
        if (recordDialog && recordDialog.open && recordDutyForm && !recordDutyForm.hidden) updateRecordDutyFields();
        if (imageButton) {
            imageButton.disabled = copyingImage || !imageSource() || !window.deputyCrewImage;
        }
        exportButtons.forEach(function (exportButton) {
            var canExport = Boolean(state.plan.id && state.endpoints.export && !saving);
            var withContractors = exportButton.getAttribute("data-export-excel") === "contractors";
            exportButton.href = canExport ? state.endpoints.export + (withContractors ? "?contractors=1" : "") : "#";
            exportButton.classList.toggle("is-disabled", !canExport);
            exportButton.setAttribute("aria-disabled", canExport ? "false" : "true");
            exportButton.tabIndex = canExport ? 0 : -1;
            exportButton.title = canExport
                ? (withContractors ? "Своя и подрядная техника" : "Только своя техника") + " без ПРМ и тестовых машин"
                : (saving ? "Дождитесь завершения сохранения" : "Экспорт недоступен");
        });
        if (!publishButton) return;
        publishButton.hidden = Boolean(state.plan.housing_preparation || root.hasAttribute("data-deputy-snapshot"));
        if (publishButton.hidden) return;
        var conflicts = Number(state.summary.conflict_count || 0);
        var canPublish = Boolean(
            mutationAllowed()
            && state.plan.editable
            && state.endpoints.publish
            && !saving
            && conflicts === 0
        );
        publishButton.disabled = !canPublish;
        var futureDraft = state.plan.editable && !state.endpoints.publish;
        publishButton.textContent = futureDraft
            ? (state.plan.watch_publication ? "Публикация с начала вахты" : "Публикация в дату смены")
            : state.plan.editable
                ? (state.plan.watch_publication ? "Опубликовать на вахту" : "Опубликовать")
                : "Опубликовано";
        if (conflicts > 0) {
            publishButton.title = "Сначала устраните конфликты";
        } else if (!state.endpoints.publish) {
            publishButton.title = futureDraft ? "Черновик можно редактировать. Публикация доступна в указанные сутки." : "Публикация недоступна";
        } else {
            publishButton.removeAttribute("title");
        }
    }

    function renderAll(reuseNodes) {
        renderCategories();
        renderSummary();
        var context = searchContext();
        renderEmployees(reuseNodes, context);
        scheduleRosterExpiry();
        renderBoard(reuseNodes, context);
        updateSeatTargets();
        markSearchBadge();
        updatePublishButton();
        updateTemporaryTransferButton();
        root.dispatchEvent(new Event("deputy:placement-rendered"));
    }

    function csrfToken() {
        var input = root.querySelector("input[name='csrfmiddlewaretoken']");
        if (input && input.value) return input.value;
        var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : "";
    }

    async function postJson(url, body) {
        if (!mutationAllowed()) {
            throw contractLockedError();
        }
        var response = await window.fetch(url, {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRFToken": csrfToken()
            },
            body: JSON.stringify(body)
        });
        var result;
        try {
            result = await response.json();
        } catch (error) {
            result = { ok: false, error: "Сервер вернул некорректный ответ." };
        }
        if (!response.ok || !result.ok) {
            if (response.status === 403 && result.code === "watch_read_only") {
                // A tab opened before the handover can no longer edit this watch.
                state.plan.editable = false;
                location.replace(location.href);
            }
            var requestError = new Error(result.error || result.message || "Не удалось сохранить изменения.");
            requestError.payload = result.payload;
            requestError.code = result.code || "";
            throw requestError;
        }
        return result.payload;
    }

    function applyPayload(payload, reuseNodes) {
        var nextState = normalizeState(payload);
        var sameBoard = state.plan.id === nextState.plan.id
            && state.plan.editable === nextState.plan.editable
            && state.role.code === nextState.role.code;
        if (pickedSeat && (!sameBoard || state.plan.version !== nextState.plan.version)) clearPickedSeat(false);
        if (peopleSearch && !categoryRequest && currentQuery()) peopleSearch.clear(true);
        if (JSON.stringify(state.brigade_filters) !== JSON.stringify(nextState.brigade_filters)) {
            updateBrigadeFilters(nextState);
        }
        state = nextState;
        renderAll(reuseNodes && sameBoard);
        root.dispatchEvent(new Event("deputy:placement-changed"));
    }

    async function saveSlot(row, slot, employeeId, source, position, allowFactual, specializationId, feedback) {
        if (
            saving
            || !mutationAllowed()
            || !state.plan.editable
            || !state.endpoints.slot
        ) return;
        saving = true;
        updateAutosave("saving", "Сохраняю…");
        updatePublishButton();
        var body = {
            plan_id: state.plan.id,
            expected_version: state.plan.version,
            equipment_id: row.equipment && row.equipment.id,
            shift_type: slot.shift_type,
            employee_id: employeeId === null ? null : employeeId,
            position: position === "secondary" ? "secondary" : "primary"
        };
        if (allowFactual) body.factual = true;
        if (specializationId) body.specialization_id = specializationId;
        if (source && source.move_reported) body.move_reported = true;
        if (source?.truck_move) body.truck_move = source.truck_move;
        if (source && source.source_equipment_id) body.source_equipment_id = source.source_equipment_id;
        if (source && source.source_shift_type) body.source_shift_type = source.source_shift_type;
        if (source?.replace_person) {
            body.replace_person = source.replace_person;
            body.replace_date = source.replace_date;
        }
        var focusedControl = document.activeElement;
        var hadBoardFocus = Boolean(focusedControl && board && board.contains(focusedControl));
        try {
            var payload = await postJson(state.endpoints.slot, body);
            applyPayload(payload, true);
            hideNotice();
            updateAutosave("saved", savedPlacementLabel());
            if (feedback) showToast(feedback + (specializationId ? ". Специализация сохранена." : ""), false);
            var rowEntry = equipmentRowNodes.get(equipmentRowId(row));
            var updatedSeat = rowEntry && rowEntry.node.querySelector('[data-seat-key="' + slot.shift_type + ":" + body.position + '"]');
            phone?.saved(updatedSeat);
            if (hadBoardFocus && !focusedControl.isConnected && document.activeElement === document.body) {
                var nextControl = updatedSeat && updatedSeat.querySelector(".deputy-slot-action");
                if (nextControl) nextControl.focus({ preventScroll: true });
            }
        } catch (error) {
            if (error.payload) applyPayload(error.payload);
            updateAutosave("error", "Не сохранено");
            var shouldReload = ["stale_version", "stale_baseline", "plan_work_date_closed", "specialization_choice_changed"].indexOf(error.code) !== -1;
            var title = error.code === "plan_work_date_closed"
                ? "Производственные сутки завершены"
                : (shouldReload ? "Данные изменились" : "Назначение не изменено");
            showNotice(error.message, {
                title: title,
                actionLabel: shouldReload ? "Обновить данные" : "",
                action: shouldReload ? function () {
                    if (categoryNav && window.AbortController) switchCategory(new URL(location.href), false);
                    else window.location.reload();
                } : null
            });
        } finally {
            saving = false;
            updatePublishButton();
        }
    }

    async function submitRecordDuty(event) {
        event.preventDefault();
        if (saving || !planEditable() || recordDutyForm.hidden || recordDutySubmit.disabled) return;
        var fields = new FormData(recordDutyForm);
        var selection = recordDutyForm.dataset;
        saving = true;
        recordDutySubmit.disabled = true;
        recordDutyError.hidden = true;
        updateAutosave("saving", "Публикую статус…");
        updatePublishButton();
        try {
            var payload = await postJson(state.endpoints.off_equipment_transfer, {
                plan_id: Number(selection.planId),
                expected_plan_version: Number(selection.planVersion),
                work_date: selection.workDate,
                employee_id: Number(selection.employeeId),
                status: fields.get("status"),
                shift_type: fields.get("shift_type") || "",
                location: fields.get("location") || ""
            });
            closeDialog(recordDialog);
            applyPayload(payload, true);
            updateAutosave("saved", "Статус опубликован");
            showToast("Сотрудник переведён во вкладку «Без техники».", false);
        } catch (error) {
            recordDutyError.textContent = error.message;
            recordDutyError.hidden = false;
            updateAutosave("error", "Статус не опубликован");
        } finally {
            saving = false;
            updatePublishButton();
        }
    }

    function bindWatchWorkspaces() {
        var workspaces = document.querySelector("[data-deputy-watch-workspaces]");
        if (!workspaces) return;
        var source = workspaces.querySelector("[data-deputy-watch-source]");
        var current = workspaces.querySelector("[data-deputy-watch-current]");
        var dialog = document.querySelector("[data-deputy-watch-dialog]");
        var dragType = "application/x-deputy-watch";
        var transfer;
        var opening = 0;
        // The new watch opens on its next editable draft. Acknowledge the
        // completed publication once in this tab, without storing crew data.
        var noticeKey = "deputy:watch-published:" + categoryNav?.dataset.accessId;
        try {
            var until = sessionStorage.getItem(noticeKey);
            if (until) sessionStorage.removeItem(noticeKey);
            if (Number(until) > Date.now() && current?.getAttribute("aria-current") === "page") {
                showToast("Расстановка всей вахты опубликована.");
            }
        } catch (_) { /* Storage may be disabled in the installed app. */ }

        var next = workspaces.querySelector('[aria-describedby="deputy-watch-instructions"]');
        if (next) {
            var showHint = function () { workspaces.classList.remove("is-hint-dismissed"); };
            next.addEventListener("mouseenter", showHint);
            next.addEventListener("focus", showHint);
            document.addEventListener("keydown", function (event) {
                if (event.key === "Escape") workspaces.classList.add("is-hint-dismissed");
            });
        }

        root.addEventListener("deputy:placement-rendered", function () {
            if (!state.role.code) return;
            workspaces.querySelectorAll("[data-deputy-watch-link]").forEach(function (link) {
                var url = new URL(link.href);
                url.searchParams.set("role", state.role.code);
                link.href = url.href;
            });
        });
        workspaces.addEventListener("click", function (event) {
            if (!event.target.closest("[data-deputy-watch-link]") || !(saving || categoryRequest)) return;
            event.preventDefault();
            showToast("Дождитесь загрузки или сохранения расстановки.");
        });
        if (!source || !current || !dialog) return;

        var status = dialog.querySelector("[data-deputy-watch-transfer-status]");
        var confirm = dialog.querySelector("[data-deputy-watch-confirm]");
        var sourceName = source.querySelector("strong").textContent;
        var closeButtons = dialog.querySelectorAll("[data-deputy-watch-close]");
        closeButtons.forEach(function (button) {
            button.addEventListener("click", function () { if (!saving) closeDialog(dialog); });
        });
        dialog.addEventListener("cancel", function (event) {
            if (saving) event.preventDefault();
        });

        async function previewTransfer() {
            if (dialog.open || saving || categoryRequest) return;
            var attempt = ++opening;
            transfer = null;
            confirm.hidden = true;
            status.textContent = "Сверяем обе расстановки…";
            openDialog(dialog);

            var sourceUrl = new URL(source.href);
            var api = source.dataset.watchTransferUrl;
            try {
                var response = await fetch(api, {credentials: "same-origin", cache: "no-store",
                    headers: {"Accept": "application/json"}});
                if (!dialog.open || attempt !== opening) return;
                if (response.status === 404) {
                    status.textContent = "Карта заезда изменилась или закрыта. Откройте свежую расстановку.";
                    return;
                }
                var result = await response.json();
                if (!dialog.open || attempt !== opening) return;
                if (!response.ok || response.redirected) {
                    status.textContent = result.error || "Не удалось проверить вахты. Обновите расстановку.";
                    return;
                }
                var candidate = result.payload;
                if (textValue(result.access_id) !== categoryNav.dataset.accessId
                    || textValue(candidate.board_id) !== sourceUrl.searchParams.get("housing")) {
                    throw Error();
                }

                if (candidate.reason) {
                    status.textContent = candidate.reason;
                } else if (!mutationAllowed()) {
                    status.textContent = "Приложение временно заблокировало изменения. Откройте его заново.";
                } else {
                    if (candidate.publish_all !== true || candidate.incoming !== sourceName || typeof candidate.snapshot !== "string"
                        || candidate.outgoing !== current.querySelector("strong").textContent) {
                        status.textContent = "Вахты изменились. Обновите расстановку.";
                        return;
                    }
                    status.replaceChildren();
                    function watchRow(label, name, count) {
                        var row = createElement("span", "deputy-watch-result");
                        row.append(createElement("span", "", label), createElement("strong", "", name),
                            createElement("span", "", "Назначений: " + count));
                        status.appendChild(row);
                    }
                    watchRow("Действующая вахта", candidate.incoming, candidate.assignment_count);
                    watchRow("Следующий заезд", candidate.outgoing, candidate.outgoing_count);
                    if (candidate.emptied.length) {
                        status.appendChild(createElement("strong", "deputy-watch-empty",
                            "Останутся без экипажей: " + candidate.emptied.join(", ") + "."));
                    }
                    status.append("Сразу опубликуем обе смены по всей технике (" + candidate.equipment_count
                        + " ед.). Пустые места останутся свободными. Открытые смены продолжатся без изменений."
                        + crewAccessNotice());
                    transfer = candidate.snapshot;
                    confirm.hidden = false;
                }
            } catch (error) {
                if (!dialog.open || attempt !== opening) return;
                status.textContent = "Не удалось открыть план. Проверьте связь и попробуйте ещё раз.";
            }
        }

        source.setAttribute("aria-keyshortcuts", "Shift+Enter");
        source.addEventListener("keydown", function (event) {
            if (event.key === "Enter" && event.shiftKey) {
                event.preventDefault();
                previewTransfer();
            }
        });
        source.addEventListener("dragstart", function (event) {
            if (saving || categoryRequest || !event.dataTransfer) {
                event.preventDefault();
                return;
            }
            event.dataTransfer.setData(dragType, source.href);
            event.dataTransfer.effectAllowed = "move";
            current.classList.add("is-watch-drop-target");
        });
        source.addEventListener("dragend", function () { current.classList.remove("is-watch-drop-target"); });
        current.addEventListener("dragover", function (event) {
            if (!event.dataTransfer?.types.includes(dragType)) return;
            event.preventDefault();
            event.dataTransfer.dropEffect = "move";
        });
        current.addEventListener("drop", function (event) {
            if (event.dataTransfer?.getData(dragType) !== source.href) return;
            event.preventDefault();
            current.classList.remove("is-watch-drop-target");
            previewTransfer();
        });
        confirm.addEventListener("click", async function () {
            if (!transfer || saving || !dialog.open) return;
            saving = true;
            confirm.hidden = true;
            closeButtons.forEach(function (button) { button.disabled = true; });
            status.textContent = "Публикуем расстановку всей вахты…";
            try {
                await postJson(source.dataset.watchTransferUrl, {snapshot: transfer, publish_all: true});
                try {
                    sessionStorage.setItem(noticeKey, String(Date.now() + 60000));
                } catch (_) { /* Navigation must still work without storage. */ }
                location.assign(current.href);
            } catch (error) {
                status.textContent = error.message || "Не удалось поменять вахты. Обновите расстановку.";
            } finally {
                saving = false;
                closeButtons.forEach(function (button) { button.disabled = false; });
                transfer = null;
            }
        });
    }

    function crewAccessNotice() {
        return " Проверим специализации и подготовим недостающие доступы к приложениям водителя и машиниста. Блокировки сохранятся.";
    }

    function openPublishConfirmation() {
        if (
            !publishDialog
            || !mutationAllowed()
            || !state.plan.editable
            || saving
        ) return;
        var unfilled = Number(state.summary.unfilled_count || 0);
        var watch = state.plan.watch_publication;
        if (publishTitle) publishTitle.textContent = watch ? "Опубликовать расстановку на вахту?" : "Опубликовать расстановку?";
        if (publishSummary && state.plan.truck_moves) {
            publishSummary.textContent = "Тягачи · " + state.plan.work_date_label + " · свободных мест " + unfilled;
            state.plan.truck_moves.labels.forEach(function (label) {
                publishSummary.appendChild(createElement("span", "deputy-seat-outcome", label));
            });
            publishSummary.appendChild(createElement("span", "", "Другие правки самосвалов останутся в черновике."
                + " Проверим доступы водителей. Блокировки сохранятся."));
        } else if (publishSummary && watch) {
            publishSummary.textContent = watch.label + " · " + watch.categories
                + ". Назначения действуют с учётом дат каждого сотрудника.";
        } else if (publishSummary) {
            var publishObject = (state.role.category_label || state.role.label)
                + " · производственные сутки " + state.plan.work_date_label
                + " · ревизия r" + textValue(state.plan.revision || 1) + ". ";
            publishSummary.textContent = publishObject + (unfilled > 0
                ? "Останутся незаполненные слоты: " + unfilled + ". Карточки сотрудников будут обновлены по текущей расстановке."
                : "После публикации назначения и карточки сотрудников будут обновлены.");
        }
        if (publishSummary && !state.plan.truck_moves && (watch || ["driver", "crew_tractor", "excavator_operator"].includes(state.role.code))) {
            publishSummary.textContent += crewAccessNotice();
        }
        openDialog(publishDialog);
    }

    function canSwapShifts() {
        return Boolean(swapShiftsDialog && planEditable() && state.endpoints.swap_shifts
            && !root.hasAttribute("data-deputy-snapshot"));
    }

    async function exchangeShifts(preview) {
        if (!canSwapShifts() || saving || categoryRequest) return;
        var endpoint = state.endpoints.swap_shifts;
        var request = {plan_id: state.plan.id, expected_version: state.plan.version, preview: preview};
        if (!preview) {
            if (!swapRequest || swapRequest.planId !== request.plan_id ||
                swapRequest.version !== request.expected_version) return;
            request.versions = swapRequest.versions;
            closeDialog(swapShiftsDialog);
        }
        saving = true;
        updatePublishButton();
        try {
            var result = await postJson(endpoint, request);
            if (preview) {
                swapRequest = {planId: request.plan_id, version: request.expected_version, versions: result.versions};
                swapShiftsDialog.querySelector("[data-swap-shifts-scope]").textContent = result.scope;
                swapShiftsDialog.querySelector("[data-swap-shifts-note]").textContent = state.plan.housing_preparation
                    ? "Смены поменяются в плане выбранной вахты."
                    : "Смены поменяются в черновике. Для ввода в работу опубликуйте расстановку.";
                openDialog(swapShiftsDialog);
            } else {
                applyPayload(result);
                hideNotice();
                updateAutosave("saved", savedPlacementLabel());
                showToast("Смены поменялись по всей технике.", false);
            }
        } catch (error) {
            var stale = ["stale_version", "plan_work_date_closed"].includes(error.code);
            showNotice(error.message, {
                title: "Обмен сменами не выполнен",
                actionLabel: stale ? "Обновить данные" : "",
                action: stale ? function () { window.location.reload(); } : null
            });
        } finally {
            saving = false;
            updatePublishButton();
        }
    }

    if (swapShiftsDialog) {
        root.addEventListener("click", function (event) {
            if (event.target.closest("[data-swap-shifts]")) exchangeShifts(true);
        });
        swapShiftsDialog.querySelector("[data-swap-shifts-cancel]").addEventListener("click", function () {
            closeDialog(swapShiftsDialog);
        });
        swapShiftsDialog.querySelector("[data-swap-shifts-submit]").addEventListener("click", function () {
            exchangeShifts(false);
        });
        swapShiftsDialog.addEventListener("close", function () {
            if (swapShiftsDialog.open) return;
            swapRequest = null;
            var trigger = Array.from(root.querySelectorAll("[data-swap-shifts]:enabled")).find(function (button) {
                return button.getClientRects().length > 0;
            });
            if (trigger) trigger.focus({preventScroll: true});
        });
    }

    async function publishPlan() {
        if (
            saving
            || !mutationAllowed()
            || !state.plan.editable
            || !state.endpoints.publish
        ) return;
        closeDialog(publishDialog);
        saving = true;
        updateAutosave("saving", "Публикую…");
        updatePublishButton();
        try {
            var payload = await postJson(state.endpoints.publish, {
                plan_id: state.plan.id,
                expected_version: state.plan.version,
                watch_versions: state.plan.watch_publication?.versions,
                truck_moves: state.plan.truck_moves?.token
            });
            if (payload.placement_redirect) {
                location.assign(payload.placement_redirect);
                return;
            }
            applyPayload(payload);
            hideNotice();
            if (payload.publication_unchanged) {
                updateAutosave("saved", "Расстановка без изменений");
                showToast("Расстановка уже опубликована.", false);
            } else {
                updateAutosave("saved", "Расстановка опубликована");
                showToast("Расстановка опубликована. Карточки сотрудников обновлены.", false);
            }
        } catch (error) {
            if (error.payload) applyPayload(error.payload);
            updateAutosave("error", "Не опубликовано");
            var shouldReload = ["stale_version", "stale_baseline", "plan_work_date_closed"].indexOf(error.code) !== -1;
            showNotice(error.message, {
                title: shouldReload ? "Данные изменились" : "Расстановка не опубликована",
                actionLabel: shouldReload ? "Обновить данные" : "",
                action: shouldReload ? function () { window.location.reload(); } : null
            });
        } finally {
            saving = false;
            updatePublishButton();
        }
    }

    async function submitTemporaryTransferRequest(event) {
        event.preventDefault();
        if (
            saving
            || !mutationAllowed()
            || !canRequestTemporaryTransfer()
        ) return;
        var employeeId = temporaryTransferEmployee && temporaryTransferEmployee.value;
        var specializationId = temporaryTransferSpecialization && temporaryTransferSpecialization.value;
        var watchPeriodId = temporaryTransferWatchPeriod && temporaryTransferWatchPeriod.value;
        if (!employeeId || !specializationId || !watchPeriodId) {
            showToast("Выберите сотрудника, специализацию и вахту.", true);
            return;
        }
        saving = true;
        if (temporaryTransferSubmit) temporaryTransferSubmit.disabled = true;
        updateTemporaryTransferButton();
        try {
            var payload = await postJson(state.endpoints.temporary_transfer_request, {
                plan_id: state.plan.id,
                employee_id: Number(employeeId),
                target_specialization_id: Number(specializationId),
                watch_period_id: Number(watchPeriodId),
                reason: temporaryTransferReason ? temporaryTransferReason.value.trim() : ""
            });
            applyPayload(payload);
            closeDialog(temporaryTransferDialog);
            showToast("Запрос передан в ОУП. После одобрения подтвердите назначение в расстановке.", false);
        } catch (error) {
            showToast(error.message || "Не удалось отправить запрос в ОУП.", true);
        } finally {
            saving = false;
            if (temporaryTransferSubmit) temporaryTransferSubmit.disabled = false;
            updateTemporaryTransferButton();
        }
    }

    filterButtons.forEach(function (button) {
        button.addEventListener("click", function () {
            clearPickedSeat(false);
            currentFilter = button.getAttribute("data-row-filter") || "all";
            if (peopleSearch && currentQuery()) {
                peopleSearch.clear(true);
                renderSearch();
                return;
            }
            filterButtons.forEach(function (item) {
                var active = item === button;
                item.classList.toggle("is-active", active);
                item.setAttribute("aria-pressed", active ? "true" : "false");
            });
            renderBoard();
            if (pickedSeat) updateSeatTargets();
        });
    });

    function bindBrigadeFilter(button) {
        button.addEventListener("click", function () {
            currentBrigade = button.getAttribute("data-brigade-filter") || "all";
            if (peopleSearch && currentQuery()) {
                peopleSearch.clear(true);
                renderBoard(true);
                markSearchBadge();
            }
            brigadeButtons.forEach(function (item) {
                var active = item === button;
                item.classList.toggle("is-active", active);
                item.setAttribute("aria-pressed", active ? "true" : "false");
            });
            closeDialog(candidateDialog);
            renderEmployees();
        });
    }
    brigadeButtons.forEach(bindBrigadeFilter);

    function updateBrigadeFilters(payload) {
        var group = root.querySelector(".deputy-brigade-switch");
        if (!group) return;
        var numbers = payload.brigade_filters || [];
        if (currentBrigade !== "all" && currentBrigade !== "watch" && !numbers.includes(currentBrigade)) {
            currentBrigade = (payload.brigades || []).length === 2 ? "watch" : "all";
        }
        brigadeButtons.forEach(function (button) {
            var value = button.dataset.brigadeFilter;
            if (value !== "all" && value !== "watch") button.remove();
        });
        numbers.forEach(function (number) {
            var button = document.createElement("button");
            button.type = "button";
            button.dataset.brigadeFilter = number;
            button.textContent = number;
            group.appendChild(button);
            bindBrigadeFilter(button);
        });
        brigadeButtons = Array.from(group.querySelectorAll("[data-brigade-filter]"));
        brigadeButtons.forEach(function (button) {
            var active = button.dataset.brigadeFilter === currentBrigade;
            button.classList.toggle("is-active", active);
            button.setAttribute("aria-pressed", String(active));
        });
    }

    var mobileShiftButtons = Array.from(root.querySelectorAll("[data-mobile-shift]"));

    function showBoardShift(shift) {
        board.setAttribute("data-visible-shift", shift);
        mobileShiftButtons.forEach(function (button) {
            button.setAttribute("aria-pressed", String(button.dataset.mobileShift === shift));
        });
    }

    mobileShiftButtons.forEach(function (button) {
        button.addEventListener("click", function () {
            if (peopleSearch && board.hasAttribute("data-found-shift")
                && board.getAttribute("data-found-shift") !== button.dataset.mobileShift) {
                peopleSearch.clear(true);
                renderSearch();
            }
            showBoardShift(button.dataset.mobileShift);
        });
    });

    function markSearchBadge() {
        if (!peopleSearch) return;
        board.removeAttribute("data-found-shift");
        root.querySelectorAll(".is-person-search-hit").forEach(function (node) {
            node.classList.remove("is-person-search-hit");
        });
        var markedNames = new Set();
        root.querySelectorAll(".deputy-planning-workspace mark.employee-search-highlight").forEach(function (mark) {
            markedNames.add(mark.parentNode);
        });
        markedNames.forEach(function (name) { name.textContent = name.textContent; });
        var hit = peopleSearch.target();
        var rowFilter = currentFilter;
        var brigadeFilter = currentBrigade;
        if (hit && hit.place.role === state.role.code) {
            var row = state.rows.find(function (item) { return item.equipment.id === hit.place.equipment; });
            var free = !hit.place.equipment && state.employees.find(function (item) { return item.id === hit.person.id; });
            if (row && !rowMatchesFilter(row)) rowFilter = "all";
            if (free && !employeeMatchesBrigade(free)) {
                brigadeFilter = state.brigades.length === 2 ? "watch" : "all";
            }
        }
        function reflectFilter(buttons, attribute, selected) {
            buttons.forEach(function (button) {
                var active = button.getAttribute(attribute) === selected;
                button.classList.toggle("is-active", active);
                button.setAttribute("aria-pressed", String(active));
            });
        }
        reflectFilter(filterButtons, "data-row-filter", rowFilter);
        reflectFilter(brigadeButtons, "data-brigade-filter", brigadeFilter);
        if (!hit || hit.place.role !== state.role.code) {
            var query = currentQuery();
            if (query) root.querySelectorAll(".deputy-planning-workspace [data-search-employee] .deputy-employee-main strong")
                .forEach(function (name) { peopleSearch.highlight(name, query); });
            return;
        }
        var selector = '[data-search-employee="' + hit.person.id + '"]';
        if (hit.place.equipment) {
            selector += '[data-search-equipment="' + hit.place.equipment + '"][data-search-shift="' +
                hit.place.shift + '"][data-search-position="' + hit.place.position + '"]';
        } else selector += ".deputy-employee-card";
        var badge = root.querySelector(selector);
        if (badge) {
            phone?.reveal(Boolean(hit.place.equipment));
            badge.classList.add("is-person-search-hit");
            var name = badge.querySelector(".deputy-employee-main strong");
            if (name) peopleSearch.highlight(name, currentQuery());
            if (hit.place.equipment) {
                board.setAttribute("data-found-shift", hit.place.shift);
                showBoardShift(hit.place.shift);
            }
        }
        return badge;
    }

    function renderSearch() {
        var context = searchContext();
        renderEmployees(true, context);
        renderBoard(true, context);
        if (pickedSeat) updateSeatTargets();
        markSearchBadge();
        root.dispatchEvent(new Event("deputy:placement-rendered"));
    }

    async function loadSearchPeople() {
        // A report opened by revision must show only employees of that snapshot.
        if (root.hasAttribute("data-deputy-snapshot")) {
            var people = new Map();
            state.rows.forEach(function (row) {
                row.slots.forEach(function (slot) {
                    var primary = slot.employee || (slot.reported_name && {
                        id: slot.specialization_review.employee_id, full_name: slot.reported_name
                    });
                    [primary, slot.secondary_employee].forEach(function (employee, index) {
                        if (!employee) return;
                        if (!people.has(employee.id)) people.set(employee.id, Object.assign({}, employee, {places: []}));
                        people.get(employee.id).places.push({role: state.role.code, equipment: row.equipment.id,
                            number: row.equipment.label, shift: slot.shift_type, position: index ? "secondary" : "primary"});
                    });
                });
            });
            return Array.from(people.values());
        }
        var response = await fetch(searchInput.dataset.peopleUrl, {credentials: "same-origin", cache: "no-store"});
        if (!response.ok) throw Error();
        var result = await response.json();
        if (textValue(result.access_id) !== categoryNav.dataset.accessId) throw Error();
        return result.people;
    }

    if (searchInput && window.deputyPeopleSearch && searchInput.dataset.peopleUrl) {
        function categoryFor(code) { return state.categories.find(function (item) { return item.code === code; }); }
        peopleSearch = window.deputyPeopleSearch({
            phone: phone,
            root: shell || root,
            input: searchInput, query: currentQuery, normalize: normalizeSearch, role: function () { return state.role.code; },
            quickSearchBlocked: function () { return saving || Boolean(categoryRequest || dragPayload || pickedSeat); },
            secondaryUrl: () => state.endpoints?.secondary, accessId: categoryNav.dataset.accessId,
            load: loadSearchPeople, render: renderSearch, findBadge: markSearchBadge, busy: function () { return saving; },
            isSnapshot: function () { return new URL(location.href).searchParams.has("plan"); },
            categoryLabel: function (code) { return categoryFor(code)?.label || code; },
            categoryUrl: function (code) { return categoryFor(code)?.url || location.href; },
            offEquipmentUrl: function (person) {
                var url = new URL(categoryNav.dataset.offEquipmentUrl, location.origin);
                url.searchParams.set("q", person.full_name);
                url.hash = "duty-employee-" + person.id;
                return url.href;
            },
            navigate: function (code) { return switchCategory(new URL(categoryFor(code).url, location.origin), false); },
            cancelNavigation: function () { if (categoryRequest) categoryRequest.abort(); },
            hasLocalMatches: function () {
                var context = searchContext();
                return context.rowMatches.length || context.employeeMatches.length;
            }
        });
    } else if (searchInput) {
        searchInput.addEventListener("input", renderSearch);
    }
    root.addEventListener("deputy:open-shift-conflict", function (event) {
        var conflict = event.detail;
        if (saving || categoryRequest || dragPayload) {
            showToast("Дождитесь сохранения или завершите текущее действие.", true);
            return;
        }
        if (conflict.needs_publish) {
            var category = state.categories.find(function (item) { return item.code === conflict.role; });
            if (category && conflict.role !== state.role.code) switchCategory(new URL(category.url, location.origin), false);
            else publishButton.focus();
            return;
        }
        if (peopleSearch) peopleSearch.reveal({id: conflict.employee_id, full_name: conflict.employee}, conflict);
    });

    if (factualCandidates) factualCandidates.addEventListener("change", renderCandidatePicker);
    if (candidateSearchInput) {
        candidateSearchInput.addEventListener("input", renderCandidatePicker);
        candidateSearchInput.addEventListener("keydown", function (event) {
            if (event.key === "Escape" && normalizeSearch(candidateSearchInput.value)) {
                event.preventDefault();
                event.stopPropagation();
                clearCandidateSearch(true);
                return;
            }
            if (event.key !== "Enter" && event.key !== "ArrowDown") return;
            if (focusFirstCandidate()) event.preventDefault();
        });
    }
    if (candidateSearchClear) {
        candidateSearchClear.addEventListener("click", function () {
            clearCandidateSearch(true);
        });
    }

    if (seatCancel) seatCancel.addEventListener("click", function () { clearPickedSeat(true); });
    if (seatMachineFilter) {
        seatMachineFilter.addEventListener("input", filterSeatMachines);
        seatMachineFilter.addEventListener("keydown", function (event) {
            if (event.key !== "Enter" || event.isComposing || !pickedSeat) return;
            event.preventDefault();
            if (phone?.active) {
                seatMachineFilter.blur();
                return;
            }
            var targets = board.querySelectorAll("tr:not([hidden]) .is-seat-target .deputy-slot-action");
            var first = Array.from(targets).find(function (action) { return action.getClientRects().length > 0; });
            if (first) first.focus();
        });
    }
    if (searchInput) searchInput.addEventListener("input", function () { clearPickedSeat(false); });
    if (seatRemove) {
        seatRemove.addEventListener("click", function () {
            if (!pickedSeat || !pickedSeat.source) return;
            var source = sourceSeat(pickedSeat.employee);
            var choice = pickedSeat;
            var control = pickedSeat.control;
            clearPickedSeat(false);
            if (source) {
                if (control.isConnected) control.focus({ preventScroll: true });
                requestSeatRemoval(source, choice);
            }
        });
    }
    if (seatConfirmDialog) {
        seatConfirmDialog.querySelector("[data-seat-confirm-cancel]").addEventListener("click", function () {
            closeDialog(seatConfirmDialog);
        });
        seatConfirmDialog.addEventListener("close", function () {
            if (seatConfirmDialog.open) return;
            var cancelled = pendingSeatChange;
            pendingSeatChange = null;
            if (cancelled?.choice?.previousView && cancelled.planId === state.plan.id &&
                    cancelled.version === state.plan.version && planEditable()) restoreSeatView(cancelled.choice);
        });
        seatConfirmDialog.querySelector("[data-seat-confirm-submit]").addEventListener("click", function () {
            var change = pendingSeatChange;
            pendingSeatChange = null;
            closeDialog(seatConfirmDialog);
            if (change && change.planId === state.plan.id && change.version === state.plan.version && planEditable()) {
                change.run();
            } else if (change) {
                showNotice("Расстановка изменилась. Выберите место ещё раз.");
            }
        });
    }
    document.addEventListener("keydown", function (event) {
        if (event.key !== "Escape" || document.querySelector("dialog[open]")) return;
        if (pickedSeat) {
            event.preventDefault();
            clearPickedSeat(true);
        }
    });

    if (employeePool) {
        employeePool.addEventListener("dragover", function (event) {
            if (!planEditable() || saving || !dragPayload || !dragPayload.source) return;
            event.preventDefault();
            if (!employeePool.classList.contains("is-drag-over")) {
                employeePool.classList.add("is-drag-over");
                updateSeatGuide("Снять с техники · " + seatLabel(dragPayload.source));
            }
            if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
        });
        employeePool.addEventListener("dragleave", function (event) {
            if (!event.relatedTarget || !employeePool.contains(event.relatedTarget)) {
                employeePool.classList.remove("is-drag-over");
                if (dragPayload) updateSeatGuide();
            }
        });
        employeePool.addEventListener("drop", function (event) {
            if (!planEditable() || saving || !dragPayload || !dragPayload.source) return;
            event.preventDefault();
            var source = sourceSeat(dragPayload.employee);
            finishDrag();
            if (source) requestSeatRemoval(source);
        });
    }

    Array.prototype.slice.call(document.querySelectorAll("[data-dialog-close]")).forEach(function (button) {
        button.addEventListener("click", function () { closeDialog(candidateDialog); });
    });
    Array.prototype.slice.call(document.querySelectorAll("[data-photo-close]")).forEach(function (button) {
        button.addEventListener("click", function () { closeDialog(photoDialog); });
    });
    Array.prototype.slice.call(document.querySelectorAll("[data-record-close]")).forEach(function (button) {
        button.addEventListener("click", function () { closeDialog(recordDialog); });
    });
    if (recordDutyForm) {
        recordDutyForm.addEventListener("input", function () {
            recordDutyError.hidden = true;
            updateRecordDutyFields();
        });
        recordDutyForm.addEventListener("submit", submitRecordDuty);
    }
    Array.prototype.slice.call(document.querySelectorAll("[data-publish-cancel]")).forEach(function (button) {
        button.addEventListener("click", function () { closeDialog(publishDialog); });
    });
    Array.prototype.slice.call(document.querySelectorAll("[data-temporary-transfer-cancel]")).forEach(function (button) {
        button.addEventListener("click", function () { closeDialog(temporaryTransferDialog); });
    });

    if (clearSlotButton) {
        clearSlotButton.addEventListener("click", function () {
            if (!currentSlot) return;
            var target = currentSlot;
            closeDialog(candidateDialog, { preserveEquipmentActive: true });
            requestSeatRemoval(target);
        });
    }
    bindWatchWorkspaces();
    var auxActions = root.querySelector("[data-deputy-aux-actions]");
    if (auxActions) {
        auxActions.addEventListener("keydown", function (event) {
            if (event.key !== "Escape" || !auxActions.open) return;
            event.stopPropagation();
            auxActions.open = false;
            auxActions.querySelector("summary").focus();
        });
        document.addEventListener("click", function (event) {
            if (auxActions.open && !auxActions.contains(event.target)) auxActions.open = false;
        });
        auxActions.addEventListener("click", function (event) {
            var action = event.target.closest("a, button");
            if (action && action.getAttribute("aria-disabled") !== "true") auxActions.open = false;
        });
    }
    if (publishButton) publishButton.addEventListener("click", openPublishConfirmation);
    if (temporaryTransferOpenButton) {
        temporaryTransferOpenButton.addEventListener("click", openTemporaryTransferDialog);
    }
    if (temporaryTransferForm) {
        temporaryTransferForm.addEventListener("submit", submitTemporaryTransferRequest);
    }
    exportButtons.forEach(function (exportButton) {
        exportButton.addEventListener("click", function (event) {
            if (!saving && state.plan.id && state.endpoints.export) return;
            event.preventDefault();
            if (saving) showToast("Дождитесь завершения сохранения.", false);
        });
    });
    function imageSource() {
        if (saving || categoryRequest || !state.plan.id || !state.endpoints.export) return null;
        return {url: state.endpoints.export, id: state.plan.id, version: state.plan.version,
            access: categoryNav?.dataset.accessId};
    }

    if (imageButton) imageButton.addEventListener("click", async function () {
        var source = imageSource();
        if (copyingImage || !source || !window.deputyCrewImage) return;
        copyingImage = true;
        imageButton.disabled = true;
        imageButton.setAttribute("aria-busy", "true");
        try {
            await window.deputyCrewImage(source, imageSource, showToast, showNotice);
        } finally {
            copyingImage = false;
            imageButton.removeAttribute("aria-busy");
            updatePublishButton();
        }
    });
    if (publishConfirm) publishConfirm.addEventListener("click", publishPlan);
    if (noticeClose) noticeClose.addEventListener("click", hideNotice);
    if (noticeAction) {
        noticeAction.addEventListener("click", function () {
            var handler = noticeActionHandler;
            hideNotice();
            if (handler) handler();
        });
    }

    if (photoDialog) {
        photoDialog.addEventListener("click", function (event) {
            if (event.target === photoDialog) closeDialog(photoDialog);
        });
    }
    if (recordDialog) {
        recordDialog.addEventListener("click", function (event) {
            if (event.target === recordDialog) closeDialog(recordDialog);
        });
    }
    if (candidateDialog) {
        candidateDialog.addEventListener("close", function () {
            if (candidateDialog.hasAttribute("data-preserve-equipment-active")) {
                candidateDialog.removeAttribute("data-preserve-equipment-active");
                return;
            }
            clearActiveEquipmentRow();
        });
        candidateDialog.addEventListener("click", function (event) {
            if (event.target === candidateDialog) closeDialog(candidateDialog);
        });
    }
    if (publishDialog) {
        publishDialog.addEventListener("click", function (event) {
            if (event.target === publishDialog) closeDialog(publishDialog);
        });
    }
    if (temporaryTransferDialog) {
        temporaryTransferDialog.addEventListener("click", function (event) {
            if (event.target === temporaryTransferDialog) closeDialog(temporaryTransferDialog);
        });
    }
    document.addEventListener("keydown", function (event) {
        if (event.key === "Escape" && photoDialog && photoDialog.open) closeDialog(photoDialog);
        if (event.key === "Escape" && notice && !notice.hidden) hideNotice();
    });
    document.addEventListener("pointerdown", function (event) {
        if (!event.target || typeof event.target.closest !== "function") return;
        if (event.target.closest(".deputy-equipment-row")) return;
        if (candidateDialog && candidateDialog.contains(event.target)) return;
        if (recordDialog && recordDialog.contains(event.target)) return;
        if (photoDialog && photoDialog.contains(event.target)) return;
        clearActiveEquipmentRow();
    });
    document.addEventListener("focusin", function (event) {
        if (!event.target || typeof event.target.closest !== "function") return;
        if (event.target.closest(".deputy-equipment-row")) return;
        if (candidateDialog && candidateDialog.contains(event.target)) return;
        if (recordDialog && recordDialog.contains(event.target)) return;
        if (photoDialog && photoDialog.contains(event.target)) return;
        clearActiveEquipmentRow();
    });
    document.addEventListener("dragover", moveDragPreview);
    document.addEventListener("drop", finishDrag);

    var lastMutationAllowed = mutationAllowed();
    function handleMutationAvailabilityChange() {
        var allowed = mutationAllowed();
        if (allowed === lastMutationAllowed) return;
        lastMutationAllowed = allowed;
        if (!allowed) {
            finishDrag();
            clearPickedSeat(false);
            currentSlot = null;
            closeDialog(candidateDialog);
            closeDialog(seatConfirmDialog);
            clearActiveEquipmentRow();
            closeDialog(publishDialog);
            closeDialog(temporaryTransferDialog);
        }
        renderEmployees();
        renderBoard();
        updateSeatTargets();
        updatePublishButton();
        updateTemporaryTransferButton();
        if (allowed) openRequestedReplacement();
    }

    window.addEventListener(
        "app-pwa-contract-state",
        handleMutationAvailabilityChange
    );
    window.addEventListener(
        "active-role-state-changed",
        handleMutationAvailabilityChange
    );

    document.addEventListener("visibilitychange", function () {
        if (!document.hidden && Date.now() >= nextRosterExpiry) refreshExpiredRoster();
    });

    updateAutosave("saved", savedPlacementLabel());
    renderAll();
    openRequestedReplacement();

    var requestedPerson = /^#pick-([1-9][0-9]*)$/.exec(location.hash);
    if (requestedPerson && peopleSearch && !new URL(location.href).searchParams.has("plan")) {
        history.replaceState(history.state, "", location.pathname + location.search);
        var requestedPlan = state.plan.id;
        loadSearchPeople().then(function (people) {
            if (currentQuery() || categoryRequest || pickedSeat || dragPayload || saving ||
                state.plan.id !== requestedPlan || document.querySelector("dialog[open]")) return;
            var person = people.find(item => String(item.id) === requestedPerson[1]);
            if (!person || person.off_equipment || person.places.length) {
                showNotice("Состав изменился. Найдите сотрудника ещё раз.");
                return;
            }
            return peopleSearch.reveal(person);
        }).catch(() => showNotice("Не удалось открыть карточку. Повторите поиск."));
    }
})();
