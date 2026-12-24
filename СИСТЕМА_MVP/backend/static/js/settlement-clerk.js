(function () {
    "use strict";

    var root = document.querySelector("[data-settlement-root]");
    if (!root) return;

    var listedExtensions = new Set(JSON.parse(root.querySelector('#settlement-listed-extension-ids')?.textContent || '[]').map(String));
    const liveExtensions = new Set(JSON.parse(root.querySelector('#settlement-live-extension-ids')?.textContent || '[]').map(String));

    var state = {
        dormitory: "5",
        floor: "1",
        search: ""
    };
    var mapList = root.querySelector("#settlement-map-list");
    // Planned places never carry an occupancy id. Only the check-in form creates a stay.
    const activeTools = root.querySelector("[data-active-seat-tools]");
    const watchPlaces = new Map();
    function readWatchPlaces() {
        watchPlaces.clear();
        for (const seat of root.querySelectorAll('[data-map-mode-panel="saved"] [data-layout-bed]')) {
            if (seat.dataset.preparationName && !seat.hasAttribute("data-watch-checked-in")) {
                seat.dataset.newcomerLabel = seat.querySelector(".newcomer-badge")?.title || "";
                watchPlaces.set(seat.dataset.layoutBed, seat.dataset);
            }
        }
    }
    readWatchPlaces();
    const visiblePlaces = new Map();
    var preparationFloors = root.querySelector("template[data-preparation-floors]");
    var currentFloors = preparationFloors ? document.createDocumentFragment() : null;
    var rooms, dormitorySections, floorSections;
    var showingPreparation = false;

    function readMap() {
        rooms = Array.from(mapList.querySelectorAll("[data-room-card]"));
        dormitorySections = Array.from(mapList.querySelectorAll("[data-dormitory-section]"));
        floorSections = Array.from(mapList.querySelectorAll("[data-floor-section]"));
    }

    readMap();
    var watchExtensionDetails = root.querySelector("[data-watch-extensions]");
    var watchExtensionStateNode = root.querySelector("#settlement-watch-extension-state");
    var watchExtensionList = root.querySelector("[data-watch-extension-list]");
    var watchExtensionCount = root.querySelector("[data-watch-extension-count]");
    var watchExtensionEmpty = root.querySelector("[data-watch-extension-empty]");
    var searchInput = root.querySelector("[data-settlement-search]");
    var residentFinder = root.querySelector("#settlement-resident-finder");
    const returnSetup = root.querySelector("dialog[data-return-layout]");
    var preparationEditor = root.querySelector("[data-preparation-dialog]") || returnSetup;
    var directoryQuery = null, directoryResults = [], directoryStatus = "", directoryTimer;
    var directoryRequest = 0;
    var quickSearchOrigin = null;
    var renderRoomOptions = bindSearchList(searchInput, root.querySelector("[data-room-popup]"), refreshRoomOptions, showFoundRoom);
    var renderResidentOptions = bindSearchList(residentFinder, root.querySelector("[data-resident-popup]"), refreshResidentSearch, showResidentBed, highlightSearchList);
    var residentMatches = [];
    var chosenRoomId = "";
    var chosenResidentId = "";
    var panel = root.querySelector("[data-room-panel]");
    var panelBackdrop = root.querySelector("[data-room-panel-backdrop]");
    var panelClose = root.querySelector("[data-room-panel-close]");
    var panelKind = panel.querySelector("[data-panel-kind]");
    var panelRoomLink = panel.querySelector("[data-panel-room-link]");
    var panelEmployeeLink = panel.querySelector("[data-panel-employee-link]");
    var panelTrigger = null;
    var employeePanel = root.querySelector("[data-employee-panel]");
    var employeePanelBackdrop = root.querySelector("[data-employee-panel-backdrop]");
    var employeePanelClose = root.querySelector("[data-employee-panel-close]");
    var employeePanelTitle = root.querySelector("[data-employee-panel-title]");
    var employeePanelBody = root.querySelector("[data-employee-panel-body]");
    var residentBegin = root.querySelector("[data-resident-begin]");
    var residentCheckout = root.querySelector("[data-resident-checkout]");
    var confirmCheckout = root.querySelector("[data-confirm-checkout]");
    var residentBedActions = root.querySelector("[data-resident-bed-actions]");
    var residentMoveButton = root.querySelector("[data-resident-move]");
    var residentWorkHint = root.querySelector("[data-resident-work-hint]");
    var residentIssues = root.querySelector("[data-resident-issues]");
    var residentSwapButton = root.querySelector("[data-resident-swap]");
    var residentSourceBed = null;
    var residentEditForm = root.querySelector("[data-resident-card-form]");
    var residentCardActions = root.querySelector("[data-resident-card-actions]");
    var residentCardStart = root.querySelector("[data-resident-card-start]");
    var residentCardFeedback = root.querySelector("[data-resident-card-feedback]");
    var openedResident = null;
    var residentCardRequest = 0;
    var residentCardSaving = false;
    var panelTitle = root.querySelector("[data-room-panel-title]");
    var panelLocation = root.querySelector("[data-room-panel-location]");
    var panelStatus = root.querySelector("[data-room-panel-status]");
    var roomTransferToggle = root.querySelector("[data-room-transfer-toggle]");
    var roomTransferMessage = root.querySelector("[data-room-transfer-message]");
    var panelOccupiedCount = root.querySelector("[data-room-occupied-count]");
    var panelFreeCount = root.querySelector("[data-room-free-count]");
    var panelFreeLabel = root.querySelector("[data-room-free-label]");
    var panelBeds = root.querySelector("[data-room-panel-beds]");
    var placementHint = root.querySelector("[data-placement-hint]");
    var placementPanel = root.querySelector("[data-placement-panel]");
    var settlementForm = root.querySelector("[data-settlement-form]");
    var employeeSearch = root.querySelector("[data-employee-search]");
    var employeeResults = root.querySelector("[data-employee-results]");
    var selectedEmployeeCard = root.querySelector("[data-selected-employee]");
    var selectedEmployeeName = root.querySelector("[data-selected-employee-name]");
    var selectedEmployeeMeta = root.querySelector("[data-selected-employee-meta]");
    var selectedEmployeeCurrentPlace = root.querySelector("[data-selected-employee-current-place]");
    var selectedEmployeeTargetPlace = root.querySelector("[data-selected-employee-target-place]");
    var assignmentType = root.querySelector("[data-assignment-type-select]");
    var assignmentEnd = root.querySelector("[data-assignment-end]");
    var assignmentEndInput = root.querySelector("[data-assignment-end-input]");
    var settleButton = root.querySelector("[data-settle-button]");
    var rosterException = settlementForm.querySelector("[data-category-exception-confirmation]");
    var approveRosterException = rosterException.querySelector("[data-category-exception-checkbox]");
    var rosterCategoryException = "";
    var placementTitle = root.querySelector("[data-placement-title]");
    var occupiedActions = root.querySelector("[data-occupied-actions]");
    var relocateButton = root.querySelector("[data-relocate-button]");
    var releaseButton = root.querySelector("[data-release-button]");
    var placementFeedback = root.querySelector("[data-placement-feedback]");
    var relocationModal = root.querySelector("[data-relocation-modal]");
    var relocationModalBackdrop = root.querySelector("[data-relocation-modal-backdrop]");
    var relocationModalContent = root.querySelector("[data-relocation-modal-content]");
    var relocationModalClose = root.querySelector("[data-relocation-modal-close]");
    var relocationModalCancel = root.querySelector("[data-relocation-modal-cancel]");
    var autoPreviewModal = root.querySelector("[data-auto-preview-modal]");
    var autoPreviewModalBackdrop = root.querySelector("[data-auto-preview-modal-backdrop]");
    var autoPreviewModalOpen = root.querySelector("[data-auto-preview-modal-open]");
    var autoPreviewModalClose = root.querySelector("[data-auto-preview-modal-close]");
    var autoPreviewModalCancel = root.querySelector("[data-auto-preview-modal-cancel]");
    var autoLoading = root.querySelector("[data-auto-loading]");
    var autoFeedback = root.querySelector("[data-auto-feedback]");
    var autoEmpty = root.querySelector("[data-auto-empty]");
    var autoContent = root.querySelector("[data-auto-content]");
    var autoCohort = root.querySelector("[data-auto-cohort]");
    var autoStage = root.querySelector("[data-auto-stage]");
    var autoResult = root.querySelector("[data-auto-result]");
    var autoCalculateButton = root.querySelector("[data-auto-calculate]");
    var autoConfirmButton = root.querySelector("[data-auto-confirm]");
    var autoShiftActions = root.querySelector("[data-auto-shift-actions]");
    var autoShiftButtons = Array.from(root.querySelectorAll("[data-auto-apply-shift]"));
    var mapModeButtons = Array.from(root.querySelectorAll("[data-map-mode]"));
    var mapModePanels = Array.from(root.querySelectorAll("[data-map-mode-panel]"));
    var watchTemplateButton = root.querySelector("[data-watch-template-open]");
    var fileActions = Array.from(root.querySelectorAll("a[data-preparation-href]")).map(function (link) {
        return {link: link, current: link.getAttribute("href")};
    });
    var vacancyToggle = root.querySelector("[data-vacancy-toggle]");
    var planMap = root.querySelector("[data-plan-map]");
    var planStatus = root.querySelector("[data-plan-status]");
    var planLists = root.querySelector("[data-plan-lists]");
    var planUnresolved = root.querySelector("[data-plan-unresolved]");
    var planExcluded = root.querySelector("[data-plan-excluded]");
    var planHistory = root.querySelector("[data-plan-history]");
    var unsettledPanelToggles = Array.from(root.querySelectorAll("[data-unsettled-panel-toggle]"));
    const liveButtons = Array.from(root.querySelectorAll("[data-live-list]"));
    const liveFeedback = root.querySelector("[data-live-feedback]");
    let liveGroup = "unsettled";
    let liveSaving = false;
    var unsettledPanel = root.querySelector("[data-unsettled-panel]");
    var unsettledPanelClose = root.querySelector("[data-unsettled-panel-close]");
    var unsettledSearch = root.querySelector("[data-unsettled-search]");
    var unsettledVisibleCount = root.querySelector("[data-unsettled-visible-count]");
    var unsettledFilterEmpty = root.querySelector("[data-unsettled-filter-empty]");
    var unsettledEmployees = Array.from(root.querySelectorAll("[data-unsettled-employee]"));
    var unsettledShiftButtons = Array.from(root.querySelectorAll("[data-unsettled-shift-filter]"));
    var controlPanel = root.querySelector("[data-control-panel]");
    var controlStatus = root.querySelector("[data-control-status]");
    var controlMessage = root.querySelector("[data-control-message]");
    var controlAcquireButton = root.querySelector("[data-control-acquire]");
    var controlReleaseButton = root.querySelector("[data-control-release]");
    var swapDialog = root.querySelector("[data-swap-dialog]");
    var swapPersonTemplate = swapDialog.querySelector("[data-swap-person-template]").content;
    var swapTitle = swapDialog.querySelector("#settlement-swap-title");
    var swapPicker = swapDialog.querySelector("[data-swap-picker]");
    var swapSearch = swapDialog.querySelector("#settlement-swap-search");
    var swapResults = swapDialog.querySelector("[data-swap-results]");
    var swapEmpty = swapDialog.querySelector("[data-swap-empty]");
    var swapPlan = swapDialog.querySelector("[data-swap-plan]");
    var swapActions = swapDialog.querySelector("[data-swap-actions]");
    var swapBack = swapDialog.querySelector("[data-swap-back]");
    var swapCancel = swapDialog.querySelector("[data-swap-cancel]");
    var mapNotice = root.querySelector("[data-map-notice]");
    var noticeTimer;

    function clearMapNotice() {
        clearTimeout(noticeTimer);
        mapNotice.replaceChildren();
    }

    function showMapNotice(message, isError, personnelNumber) {
        clearMapNotice();
        mapNotice.classList.toggle("is-error", Boolean(isError));
        mapNotice.append(message);
        if (personnelNumber) mapNotice.append(" ", personnelNumber);
        noticeTimer = setTimeout(clearMapNotice, isError ? 6000 : 2500);
    }

    root.addEventListener("settlement:map-notice", function (event) {
        showMapNotice(event.detail.message, event.detail.isError);
    });
    root.addEventListener("settlement:map-mode-changed", clearMapNotice);
    var swapError = swapDialog.querySelector("[data-swap-error]");
    var swapWarning = "";
    var swapConfirm = swapDialog.querySelector("[data-swap-confirm]");
    var swapSource = null;
    var swapTarget = null;
    var activeRoom = null;
    var selectedBed = null;
    var selectedEmployee = null;
    var relocationSourceBed = null;
    var moveSource = null;
    let livePick = null;
    let activeMove = null;
    var movePicker = root.querySelector("[data-move-picker]");
    var moveHint = root.querySelector("[data-move-hint]");
    var moveReason = root.querySelector("[data-relocation-reason-input]");
    var searchTimer = null;
    var searchSequence = 0;
    var saving = false;
    var roomTransferPending = false;
    var unsettledShift = "all";
    var unsettledPanelTrigger = null;
    var autoPreviewOpenOnceKey = "settlement:auto-preview-open-once";
    var autoStatePayload = null;
    var autoMutationInFlight = false;
    var autoReadSequence = 0;
    var activeMapMode = "current";
    var watchExtensionState = null;
    var watchExtensionClockOffset = 0;
    var watchExtensionTimer = null;
    var watchExtensionInFlight = false;
    var planDragSource = null;
    var controlHeld = false;
    var projectCheckinNode = document.getElementById("settlement-project-checkin");
    var projectCheckin = projectCheckinNode ? JSON.parse(projectCheckinNode.textContent) : null;
    var controlState = "free";
    var controlActionInFlight = false;
    var heartbeatInFlight = false;
    var controlRefreshPending = false;
    var heartbeatTimer = null;
    var heartbeatRetryCount = 0;
    var heartbeatRecoveryPending = false;
    var controlAccessDenied = false;
    var heartbeatRetryDelays = [2500, 6000];
    var rosterPlacement = root.querySelector("[data-roster-placement]");
    var checkinStart = root.querySelector("[data-checkin-start]");
    var checkin = window.createSettlementBedCheckin && window.createSettlementBedCheckin(
        root.querySelector("[data-bed-checkin]"), function (result, bed) {
            if (projectCheckin && projectCheckin.bed === bed.dataset.bedId) {
                if (projectCheckin.token.startsWith("housing:")) {
                    var employeeId = projectCheckin.subject.split(":")[1];
                    var actions = root.querySelector("[data-housing-active-work] [data-housing-row-actions='" + employeeId + "']");
                    if (actions) {
                        actions.querySelectorAll("a, button").forEach(function (action) { action.hidden = true; });
                        actions.querySelector("[data-housing-checked-in]").hidden = false;
                    }
                }
                projectCheckin = null;
                var url = new URL(window.location.href);
                url.searchParams.delete("arrival_project");
                window.history.replaceState(window.history.state, "", url);
            }
            updateMapAfterSettlement(result, bed);
        }
    );

    function hasFloorSelection(dormitory, floor) {
        return floorSections.some(function (section) {
            return (
                section.dataset.dormitory === String(dormitory)
                && section.dataset.floorSection === String(floor)
            );
        });
    }

    function firstFloorForDormitory(dormitory) {
        var section = floorSections.find(function (candidate) {
            return candidate.dataset.dormitory === String(dormitory);
        });
        return section ? section.dataset.floorSection : null;
    }

    function syncMapSelectionButtons() {
        root.querySelectorAll("[data-dorm-filter]").forEach(function (button) {
            var active = button.dataset.dormFilter === state.dormitory;
            button.classList.toggle("is-active", active);
            button.setAttribute("aria-pressed", String(active));
        });
        root.querySelectorAll("[data-floor-filter]").forEach(function (button) {
            var active = button.dataset.floorFilter === state.floor;
            button.classList.toggle("is-active", active);
            button.setAttribute("aria-pressed", String(active));
        });
    }

    function restoreMapSelection() {
        var params = new URLSearchParams(window.location.search);
        var requestedDormitory = params.get("dormitory");
        var requestedFloor = params.get("floor");
        if (hasFloorSelection(requestedDormitory, requestedFloor)) {
            state.dormitory = requestedDormitory;
            state.floor = requestedFloor;
        } else {
            state.dormitory = "5";
            state.floor = firstFloorForDormitory(state.dormitory) || "1";
        }
        syncMapSelectionButtons();
    }

    function persistMapSelection() {
        var url = new URL(window.location.href);
        url.searchParams.set("dormitory", state.dormitory);
        url.searchParams.set("floor", state.floor);
        window.history.replaceState({}, "", url.pathname + url.search + url.hash);
    }

    function normalizeSearch(value) {
        return String(value || "").trim().toLocaleLowerCase("ru-RU");
    }

    function showUnsettledPhotoFallback(card) {
        var photo = card.querySelector("[data-unsettled-photo]");
        var fallback = card.querySelector("[data-unsettled-photo-fallback]");
        if (photo) photo.hidden = true;
        if (fallback) fallback.hidden = false;
    }

    function loadUnsettledEmployeePhoto(card) {
        var photo = card.querySelector("[data-unsettled-photo]");
        var fallback = card.querySelector("[data-unsettled-photo-fallback]");
        if (!photo) return;
        var photoUrl = String(photo.dataset.photoUrl || "").trim();
        showUnsettledPhotoFallback(card);
        if (!photoUrl || photo.dataset.photoFailed === photoUrl) return;
        if (photo.dataset.photoSource === photoUrl && photo.complete && photo.naturalWidth) {
            photo.hidden = false;
            if (fallback) fallback.hidden = true;
            return;
        }
        photo.onload = function () {
            if (photo.dataset.photoSource !== photoUrl || !photo.naturalWidth) return;
            photo.dataset.photoFailed = "";
            photo.hidden = false;
            if (fallback) fallback.hidden = true;
        };
        photo.onerror = function () {
            if (photo.dataset.photoSource !== photoUrl) return;
            photo.dataset.photoFailed = photoUrl;
            showUnsettledPhotoFallback(card);
        };
        photo.dataset.photoSource = photoUrl;
        if (photo.getAttribute("src") !== photoUrl) {
            photo.setAttribute("src", photoUrl);
        }
    }

    function liveListButton(group) {
        return group === "unsettled" ? unsettledPanelToggles.find(button => button.dataset.listTitle)
            : liveButtons.find(button => button.dataset.liveList === group);
    }

    async function changeLiveGroup(card, action) {
        if (liveSaving || !action) return;
        if (!controlHeld) {
            liveFeedback.textContent = "Для изменения статуса нажмите «Начать работу» на карте.";
            return;
        }
        liveSaving = true;
        liveFeedback.textContent = "Сохраняем…";
        try {
            const response = await fetch(unsettledPanel.dataset.liveStatusUrl, {
                method: "POST", headers: {"X-CSRFToken": csrfToken()}, credentials: "same-origin",
                body: new URLSearchParams({scope: unsettledPanel.dataset.liveScope, group: card.dataset.liveGroup, action,
                    employee: card.dataset.employeeId, revision: unsettledPanel.dataset.liveRevision}),
            });
            const payload = await response.json();
            if (!response.ok || !payload.revision) throw new Error(payload.error || "Обновите карту.");
            unsettledPanel.dataset.liveRevision = payload.revision;
            card.dataset.liveGroup = payload.group;
            updateLiveCounters();
            renderUnsettledEmployees();
            refreshResidentSearch();
            const list = liveListButton(payload.group);
            liveFeedback.textContent = card.dataset.employeeName + " · " +
                (list ? "теперь в списке «" + list.dataset.listTitle + "»" : "отметка снята");
        } catch (error) {
            liveFeedback.textContent = error.message || "Не удалось изменить список. Обновите карту.";
        } finally {
            liveSaving = false;
        }
    }

    function updateLiveCounters() {
        for (const button of [...liveButtons, ...unsettledPanelToggles]) {
            const group = button.dataset.liveList || "unsettled";
            const counter = button.querySelector("b");
            // The navigation tab also opens this drawer, but has no counter.
            if (!counter) continue;
            const total = unsettledEmployees.filter(row => row.dataset.liveGroup === group).length;
            if (counter.dataset.actualCount !== undefined) counter.dataset.actualCount = total;
            else counter.textContent = total;
        }
    }

    function startLivePick(card) {
        if (saving || liveSaving || !checkin || activeMapMode !== "current") return;
        if (!controlHeld) {
            liveFeedback.textContent = "Для заселения нажмите «Начать работу» на карте.";
            return;
        }
        const data = card.dataset;
        if (!data.employeeId || !["unsettled", "outside"].includes(data.liveGroup)) return;
        endMovePicker();
        closeUnsettledPanel(false);
        livePick = {id: "employee:" + data.employeeId, name: data.employeeName,
            personnel_number: data.employeeNumber, position_label: data.employeePosition, category_label: data.employeeCategory};
        root.classList.add("is-picking-move");
        movePicker.querySelector("[data-move-person]").replaceChildren(
            livePick.name + " ", window.settlementPersonnelNumber(livePick.personnel_number)
        );
        moveHint.textContent = "Нажмите свободную койку, проверьте данные и нажмите «Заселить».";
        movePicker.hidden = false;
        movePicker.querySelector("[data-move-cancel]").focus({preventScroll: true});
    }

    function renderUnsettledEmployees() {
        var query = normalizeSearch(unsettledSearch ? unsettledSearch.value : "");
        var visible = 0;
        unsettledEmployees.forEach(function (card) {
            var searchMatch = !query || normalizeSearch(card.dataset.searchText).includes(query);
            var shiftMatch = unsettledShift === "all" || card.dataset.shift === unsettledShift;
            card.hidden = !(searchMatch && shiftMatch && card.dataset.liveGroup === liveGroup);
            if (!card.hidden) {
                const pick = card.querySelector("[data-live-pick]");
                if (pick) pick.hidden = !["unsettled", "outside"].includes(liveGroup);
                const select = card.querySelector("[data-live-transfer]");
                if (select) {
                    for (const option of select.options) option.hidden = option.value === liveGroup;
                    card.querySelector("[data-live-return]").hidden = ["unsettled", "outside"].includes(liveGroup);
                }
                visible += 1;
                loadUnsettledEmployeePhoto(card);
            }
        });
        if (unsettledVisibleCount) unsettledVisibleCount.textContent = String(visible);
        if (unsettledFilterEmpty) unsettledFilterEmpty.hidden = visible !== 0;
    }

    function closeUnsettledPanel(restoreFocus) {
        if (!unsettledPanel) return;
        unsettledPanel.hidden = true;
        unsettledPanel.setAttribute("aria-hidden", "true");
        unsettledPanelToggles.forEach(function (toggle) {
            toggle.hidden = false;
            toggle.removeAttribute("tabindex");
            toggle.setAttribute("aria-expanded", "false");
            toggle.setAttribute(
                "aria-label",
                "Открыть панель нерасселённых сотрудников"
            );
        });
        document.body.classList.remove("settlement-unsettled-panel-open");
        if (restoreFocus !== false && unsettledPanelTrigger) unsettledPanelTrigger.focus();
        unsettledPanelTrigger?.setAttribute("aria-expanded", "false");
        unsettledPanelTrigger = null;
    }

    function openUnsettledPanel(trigger) {
        if (!unsettledPanel) return;
        endMovePicker();
        closePanel();
        unsettledPanelTrigger = trigger || unsettledPanelToggles[0] || null;
        liveGroup = trigger?.dataset.liveList || "unsettled";
        if (liveFeedback) {
            liveFeedback.textContent = "";
            unsettledPanel.querySelector("h2").textContent = trigger.dataset.listTitle || "Нерасселённые";
            unsettledPanel.querySelector('[data-temporary-scope="unsettled"]').click();
            unsettledPanel.querySelector(".settlement-temporary-scope").hidden = liveGroup !== "unsettled";
            unsettledSearch.value = "";
            unsettledShiftButtons.find(button => button.dataset.unsettledShiftFilter === "all").click();
            trigger.setAttribute("aria-expanded", "true");
        }
        unsettledPanel.hidden = false;
        unsettledPanel.setAttribute("aria-hidden", "false");
        unsettledPanelToggles.forEach(function (toggle) {
            if (liveFeedback) return;
            toggle.hidden = true;
            toggle.setAttribute("tabindex", "-1");
            toggle.setAttribute("aria-expanded", "true");
            toggle.setAttribute(
                "aria-label",
                "Открыть панель нерасселённых сотрудников"
            );
        });
        document.body.classList.add("settlement-unsettled-panel-open");
        renderUnsettledEmployees();
        if (unsettledSearch) unsettledSearch.focus();
    }

    function toggleUnsettledPanel(event) {
        if (!unsettledPanel) return;
        if (!unsettledPanel.hidden && liveFeedback && unsettledPanelTrigger !== event.currentTarget) {
            closeUnsettledPanel(false);
        }
        if (unsettledPanel.hidden) {
            openUnsettledPanel(event.currentTarget);
        } else {
            closeUnsettledPanel(true);
        }
    }

    function shortPersonName(value) {
        var parts = String(value || "").trim().split(/\s+/).filter(Boolean);
        if (!parts.length || String(value).trim() === "Не указано") return "";
        if (parts.length === 1) return parts[0];
        var initials = parts.slice(1, 3).map(function (part) {
            return part.charAt(0).toUpperCase() + ".";
        }).join("");
        return parts[0] + " " + initials;
    }

    function personInitials(value) {
        var parts = String(value || "").trim().split(/\s+/).filter(Boolean);
        if (!parts.length || String(value).trim() === "Не указано") return "";
        return parts.slice(0, 2).map(function (part) {
            return part.charAt(0).toUpperCase();
        }).join("");
    }

    function compactShiftLabel(value) {
        var label = String(value || "").trim();
        if (!label || label === "Не указано") return "?";
        if (label === "День") return "Д";
        if (label === "Ночь") return "Н";
        return "?";
    }

    function syncWatchPlaces() {
        if (showingPreparation) return;
        const taken = new Set();
        for (const {dataset: data} of mapList.querySelectorAll('[data-bed][data-occupied="true"]')) {
            taken.add(data.occupantId ? "employee:" + data.occupantId : "external:" + data.residentId);
        }
        visiblePlaces.clear();
        for (const bed of mapList.querySelectorAll("[data-bed]")) {
            const plan = watchPlaces.get(bed.dataset.bedId);
            if (!plan) {
                if (bed.hasAttribute("data-watch-place")) {
                    bed.removeAttribute("data-watch-place");
                    renderMapBed(bed);
                }
                continue;
            }
            const key = plan.preparationPerson ? "employee:" + plan.preparationPerson : "external:" + plan.layoutExternal;
            const show = !bed.disabled && isTransferredBed(bed) && bed.dataset.occupied !== "true" && !taken.has(key);
            if (show) {
                visiblePlaces.set(bed.dataset.bedId, bed);
                taken.add(key);
            }
            if (bed.hasAttribute("data-watch-place") !== show) {
                bed.toggleAttribute("data-watch-place", show);
                renderMapBed(bed);
            }
        }
    }

    function watchPlace(bed) {
        return bed?.hasAttribute("data-watch-place") && bed.dataset.occupied !== "true"
            ? watchPlaces.get(bed.dataset.bedId) : null;
    }

    function renderBedHoverCard(bed, occupied, plan) {
        var hoverCard = bed.querySelector("[data-bed-hover-card]");
        if (!occupied && !plan) {
            if (hoverCard) hoverCard.remove();
            return;
        }

        if (!hoverCard) {
            hoverCard = document.createElement("span");
            hoverCard.className = "settlement-bed-hover-card";
            hoverCard.setAttribute("data-bed-hover-card", "");
            hoverCard.setAttribute("aria-hidden", "true");
            bed.appendChild(hoverCard);
        }

        if (plan) {
            hoverCard.replaceChildren(element("strong", "", plan.preparationName));
            if (plan.preparationNumber) hoverCard.append(window.settlementPersonnelNumber(plan.preparationNumber));
            const profile = [plan.layoutCategory, plan.layoutPosition].filter(Boolean).join(" · ");
            if (profile) hoverCard.append(element("span", "", profile));
            if (plan.layoutWork) hoverCard.append(element("span", "", plan.layoutWork));
            hoverCard.append(element("strong", "", ["Место по плану", plan.shiftLabel].filter(Boolean).join(" · ")));
            if (bed.hasAttribute("data-extension-listed")) hoverCard.append(element("strong", "", "На продлении"));
            hoverCard.append(element("span", "", "Заселение ещё не оформлено"));
            return;
        }

        var name = document.createElement("strong");
        name.textContent = bed.dataset.occupantName || "";
        var shift = document.createElement("strong");
        var shiftText = bed.dataset.tooltipShiftLabel || bed.dataset.shiftLabel;
        shift.textContent = !shiftText || shiftText === "Смена не указана" ? "Смена не указана" : "Смена: " + shiftText;
        hoverCard.replaceChildren(name, window.settlementPersonnelNumber(bed.dataset.personnelNumber));
        var profile = [bed.dataset.categoryLabel, bed.dataset.jobLabel].filter(Boolean).join(" · ");
        if (profile) hoverCard.appendChild(element("span", "", profile));
        if (bed.dataset.tooltipWorkLabel && bed.dataset.workCaption !== "Должность") {
            var work = document.createElement("span");
            work.textContent = bed.dataset.tooltipWorkLabel;
            hoverCard.appendChild(work);
        }
        hoverCard.appendChild(shift);
        if (bed.dataset.shiftConflict) hoverCard.appendChild(element("strong", "", bed.dataset.shiftConflict));
        if (bed.dataset.assignmentWarning) hoverCard.appendChild(element("strong", "", bed.dataset.assignmentWarning));
        if (bed.dataset.categoryException) hoverCard.appendChild(element("strong", "", bed.dataset.categoryException));
        if (bed.dataset.onExtension === "true" || bed.hasAttribute("data-extension-listed")) {
            var extension = document.createElement("span");
            extension.className = "settlement-bed-extension-label";
            extension.textContent = bed.dataset.onExtension === "true" ? "На продлении" : "В списке продлёнщиков из Excel";
            hoverCard.appendChild(extension);
        }
    }

    function isTransferredBed(bed) {
        var room = bed && bed.closest("[data-room-card]");
        return Boolean(
            room
            && room.dataset.transferStatus === "transferred"
            && room.classList.contains("is-transferred")
        );
    }

    function hasMovableSeat(bed) {
        return bed.dataset.occupied === "true" || Boolean(activeTools && watchPlace(bed));
    }

    function syncBedDragHandle(bed) {
        var dragHandle = bed.querySelector("[data-bed-photo-slot]");
        if (!dragHandle) return;
        if ((bed.hasAttribute("data-preparation-bed") || controlHeld) && hasMovableSeat(bed) && isTransferredBed(bed) && !bed.disabled) {
            dragHandle.setAttribute("data-bed-drag-handle", "");
            dragHandle.setAttribute("draggable", "true");
        } else {
            dragHandle.removeAttribute("data-bed-drag-handle");
            dragHandle.removeAttribute("draggable");
        }
    }

    function renderMapBed(bed) {
        var occupied = bed.dataset.occupied === "true";
        const plan = watchPlace(bed);
        const listed = showingPreparation ? listedExtensions : liveExtensions;
        bed.toggleAttribute("data-extension-listed", listed.has(occupied ? bed.dataset.occupantId : plan?.preparationPerson));
        var unavailable = !isTransferredBed(bed) || Boolean(bed.disabled);
        const displayed = occupied || Boolean(plan);
        if (!occupied) window.renderNewcomer?.(bed, plan?.newcomerLabel, true);
        const displayName = plan ? plan.preparationName : bed.dataset.occupantName;
        if (plan) bed.dataset.watchShift = plan.preparationShift;
        else delete bed.dataset.watchShift;
        bed.toggleAttribute("data-watch-itr", plan?.layoutCategory === "ИТР");
        var occupantName = shortPersonName(displayName);
        var shiftLabel = compactShiftLabel(plan ? plan.shiftLabel : bed.dataset.shiftLabel);
        var avatar = bed.querySelector("[data-bed-avatar-initial]");
        var emptyIcon = bed.querySelector("[data-bed-empty-icon]");
        var person = bed.querySelector("[data-bed-person-label]");
        var status = bed.querySelector("[data-bed-status]");
        var shift = bed.querySelector("[data-bed-shift-badge]");
        var label = [
            bed.dataset.dormitoryLabel,
            bed.dataset.floorLabel,
            bed.dataset.roomLabel,
            "блок " + bed.dataset.blockLabel,
            bed.dataset.positionLabel
        ];
        if (occupied) {
            label.push("занято", bed.dataset.occupantName);
            if (bed.dataset.categoryLabel === "ИТР") label.push("ИТР");
            label.push("смена: " + (bed.dataset.shiftLabel || "Не указано"));
            if (bed.dataset.shiftConflict) label.push(bed.dataset.shiftConflict);
            if (bed.dataset.assignmentWarning) label.push(bed.dataset.assignmentWarning);
            if (bed.dataset.categoryException) label.push(bed.dataset.categoryException);
            if (bed.dataset.onExtension === "true") label.push("на продлении");
            else if (bed.hasAttribute("data-extension-listed")) label.push("в списке продлёнщиков из Excel");
        } else if (plan) {
            label.push("место по плану", displayName, "нет действующего проживания");
        } else {
            label.push(unavailable ? "недоступно" : "свободно");
        }
        const stage = bed.querySelector(".newcomer-badge")?.title;
        if (stage) label.push(stage);
        bed.setAttribute("aria-label", label.join(", "));
        bed.dataset.bedState = unavailable ? "unavailable" : (occupied ? "occupied" : plan ? "planned" : "free");
        bed.classList.toggle("is-occupied", displayed);
        bed.classList.toggle("is-free", !displayed);
        syncBedDragHandle(bed);
        if (avatar) {
            avatar.textContent = personInitials(displayName);
            avatar.hidden = !displayed;
        }
        if (emptyIcon) emptyIcon.hidden = displayed;
        if (person) {
            person.textContent = occupantName;
            person.hidden = !displayed;
        }
        if (status) {
            status.textContent = unavailable ? "Недоступна" : "Свободна";
            status.hidden = displayed;
        }
        if (shift) {
            shift.textContent = shiftLabel;
            shift.hidden = !displayed || !shiftLabel;
        }
        renderBedHoverCard(bed, occupied, plan);

        renderBedPhoto(bed, occupied);
    }

    function renderBedPhoto(bed, occupied) {
        var photoUrl = occupied ? String(bed.dataset.occupantPhotoUrl || "").trim() : "";
        var photo = bed.querySelector("[data-bed-photo-image]");
        var photoFallback = bed.querySelector("[data-bed-photo-fallback]");

        function showPhotoFallback() {
            if (photo) {
                photo.classList.remove("is-loaded");
            }
            if (photoFallback) photoFallback.hidden = false;
            bed.classList.remove("has-photo");
            bed.classList.toggle("no-photo", occupied || bed.hasAttribute("data-watch-place"));
        }

        showPhotoFallback();
        if (!photo) return;
        photo.onload = null;
        photo.onerror = null;
        if (!photoUrl) {
            photo.removeAttribute("src");
            photo.dataset.photoSource = "";
            return;
        }
        var floorSection = bed.closest("[data-floor-section]");
        if (floorSection && floorSection.hidden) return;

        photo.dataset.photoSource = photoUrl;
        photo.onload = function () {
            if (photo.dataset.photoSource !== photoUrl) return;
            if (String(bed.dataset.occupantPhotoUrl || "").trim() !== photoUrl) return;
            if (!photo.naturalWidth) return;
            photo.classList.add("is-loaded");
            if (photoFallback) photoFallback.hidden = true;
            bed.classList.add("has-photo");
            bed.classList.remove("no-photo");
        };
        photo.onerror = function () {
            if (photo.dataset.photoSource !== photoUrl) return;
            showPhotoFallback();
        };
        if (photo.getAttribute("src") !== photoUrl) {
            photo.setAttribute("src", photoUrl);
        } else if (photo.complete && photo.naturalWidth) {
            photo.onload();
        }
    }

    function selectFilter(buttons, activeButton, key, value) {
        buttons.forEach(function (button) {
            var active = button === activeButton;
            button.classList.toggle("is-active", active);
            button.setAttribute("aria-pressed", String(active));
        });
        state[key] = value;
        if (key === "dormitory" && !hasFloorSelection(state.dormitory, state.floor)) {
            state.floor = firstFloorForDormitory(state.dormitory) || "1";
            syncMapSelectionButtons();
        }
        if (key === "dormitory" || key === "floor") persistMapSelection();
        applyFilters();
    }

    function matchesRoom(room) {
        var dormitoryMatch = room.dataset.dormitory === state.dormitory;
        var floorMatch = room.dataset.floor === state.floor;
        var searchMatch = /^\d+$/.test(state.search)
            ? Number(room.dataset.roomNumber) === Number(state.search)
            : String(room.dataset.search || "").includes(state.search);
        return dormitoryMatch && floorMatch && searchMatch && (!chosenRoomId || room.dataset.roomId === chosenRoomId);
    }

    function selectedFloorRooms() {
        return rooms.filter(function (room) {
            return (
                room.dataset.dormitory === state.dormitory
                && room.dataset.floor === state.floor
            );
        });
    }

    function updateSelectionSummary() {
        syncWatchPlaces();
        // The active watch contains all dormitories and floors, including hidden ones.
        const vacancies = vacancyToggle?.querySelector("[data-vacancy-count]");
        if (vacancies) {
            const total = mapList.querySelectorAll(
                '[data-room-card][data-transfer-status="transferred"] [data-bed][data-occupied="false"]:not([data-watch-place])'
            ).length;
            if (vacancies.textContent !== String(total)) vacancies.textContent = String(total);
        }

        const guestCount = root.querySelector("[data-preparation-external-count]");
        if (guestCount) {
            guestCount.hidden = false;
            guestCount.textContent = mapList.querySelectorAll(showingPreparation
                ? '[data-preparation-external]:not([data-preparation-external=""])'
                : '[data-bed][data-occupied="true"][data-occupant-id=""]').length;
        }
        var floor = floorSections.find(function (section) { return !section.hidden; });
        if (!floor) return;
        var selectedRooms = selectedFloorRooms();
        var transferredRooms = selectedRooms.filter(function (room) {
            return room.dataset.transferStatus === "transferred";
        });
        var occupiedBeds = 0;
        var freeBeds = 0;
        var plannedBeds = 0;
        var unavailableBeds = 0;

        selectedRooms.forEach(function (room) {
            var beds = Array.from(room.querySelectorAll("[data-bed]"));
            if (room.dataset.transferStatus !== "transferred") {
                unavailableBeds += beds.length;
                return;
            }
            const {occupied, planned, free} = roomCounts(room);
            occupiedBeds += occupied;
            plannedBeds += planned;
            freeBeds += free;
        });
        const planCount = floor.querySelector("[data-planned-bed-count]");
        if (planCount) {
            planCount.closest("article").hidden = !plannedBeds;
            planCount.textContent = String(plannedBeds);
        }

        var counts = {
            "selected-room-count": selectedRooms.length,
            "selected-transferred-room-count": transferredRooms.length,
            "free-bed-count": freeBeds,
            "occupied-bed-count": occupiedBeds,
            "selected-unavailable-bed-count": unavailableBeds
        };
        Object.keys(counts).forEach(function (key) {
            var node = floor.querySelector("[data-" + key + "]");
            var value = String(counts[key]);
            if (node && node.textContent !== value) node.textContent = value;
        });
    }

    const compactToggles = root.querySelectorAll("[data-map-tools-toggle], [data-map-lists-toggle]");
    function closeCompactMenus() {
        compactToggles.forEach(button => {
            if (button.getAttribute("aria-expanded") === "true") button.setAttribute("aria-expanded", "false");
        });
    }
    // Both the next watch and saved previews can enter the DOM after page load.
    root.addEventListener("click", event => {
        const button = event.target.closest("[data-floor-legend-toggle], [data-map-tools-toggle], [data-map-lists-toggle]");
        if (button) {
            const open = button.getAttribute("aria-expanded") !== "true";
            closeCompactMenus();
            button.setAttribute("aria-expanded", String(open));
        } else if (event.target.closest("[data-map-mode], [data-next-plan], [data-map-mode-panel]") &&
                   !event.target.closest(".settlement-watch-extensions")) {
            closeCompactMenus();
        }
    });
    root.addEventListener("keydown", event => {
        if (event.key !== "Escape" || event.defaultPrevented || event.target.closest("dialog, [role=dialog], details[open]")) return;
        const open = Array.from(compactToggles).find(button => button.offsetWidth && button.getAttribute("aria-expanded") === "true");
        if (open) {
            closeCompactMenus();
            open.focus();
        }
    });

    function applyFilters() {
        dormitorySections.forEach(function (section) {
            section.hidden = section.dataset.dormitorySection !== state.dormitory;
        });
        floorSections.forEach(function (section) {
            section.hidden = (
                section.dataset.dormitory !== state.dormitory
                || section.dataset.floorSection !== state.floor
            );
        });
        floorSections.filter(function (section) {
            return !section.hidden;
        }).forEach(function (section) {
            section.querySelectorAll("[data-bed]").forEach(renderMapBed);
        });

        highlightRooms();
        root.querySelectorAll("[data-plan-room]").forEach(function (room) {
            room.hidden = (
                room.dataset.dormitory !== state.dormitory
                || room.dataset.floor !== state.floor
            );
        });
        if (activeRoom && !panel.hidden && !selectedFloorRooms().includes(activeRoom)) closePanel();
        updateSelectionSummary();
        if (showingPreparation) root.dispatchEvent(new Event("settlement:map-floor-updated"));
    }

    function highlightRooms() {
        rooms.forEach(function (room) {
            var match = matchesRoom(room);
            var selectedFloor = room.dataset.dormitory === state.dormitory && room.dataset.floor === state.floor;
            room.classList.toggle("is-room-match", Boolean(state.search) && match);
            room.classList.toggle("is-filter-muted", selectedFloor && !match);
            room.setAttribute("data-filter-match", String(match));
        });
    }

    function bindSearchList(input, popup, refresh, choose, pointToList) {
        if (!input || !popup) return function () {};
        var list = popup.querySelector('[role="listbox"]');
        var empty = popup.querySelector('[role="status"]');
        var matches = [];
        var active = -1;
        function close() {
            popup.hidden = true;
            input.setAttribute("aria-expanded", "false");
            input.removeAttribute("aria-activedescendant");
            active = -1;
            if (pointToList) pointToList(null);
        }
        input.addEventListener("focus", refresh);
        input.addEventListener("click", function () {
            quickSearchOrigin = null;
            if (popup.hidden && input.value) refresh();
        });
        input.addEventListener("blur", function () {
            quickSearchOrigin = null;
            close();
        });
        input.addEventListener("keydown", function (event) {
            if (event.key === "Escape" && !popup.hidden) {
                event.preventDefault();
                close();
                if (quickSearchOrigin) {
                    var origin = quickSearchOrigin;
                    input.blur();
                    origin.focus({preventScroll: true});
                }
            } else if (event.key === "Enter" && !popup.hidden && matches.length) {
                event.preventDefault();
                choose(matches[Math.max(active, 0)]);
            } else if ((event.key === "ArrowDown" || event.key === "ArrowUp") && input.value.trim()) {
                if (popup.hidden) refresh();
                if (!matches.length) return;
                event.preventDefault();
                if (active >= 0) list.children[active].setAttribute("aria-selected", "false");
                if (event.key === "ArrowDown") active = (active + 1) % matches.length;
                else active = active <= 0 ? matches.length - 1 : active - 1;
                var option = list.children[active];
                option.setAttribute("aria-selected", "true");
                input.setAttribute("aria-activedescendant", option.id);
                option.scrollIntoView({block: "nearest"});
                if (pointToList) pointToList(matches[active].listButton);
            }
        });
        function commonList() {
            const button = matches[0]?.listButton;
            return button && matches.every(match => match.listButton === button) ? button : null;
        }
        if (pointToList) {
            list.addEventListener("pointerover", event => {
                const option = event.target.closest("[data-match-index]");
                if (!popup.hidden && option) pointToList(matches[Number(option.dataset.matchIndex)]?.listButton);
            });
            list.addEventListener("pointerleave", () => {
                if (!popup.hidden) pointToList(matches[active]?.listButton || commonList());
            });
        }
        list.addEventListener("pointerdown", function (event) {
            if (event.target.closest('[role="option"]')) event.preventDefault();
        });
        list.addEventListener("click", function (event) {
            var option = event.target.closest("[data-match-index]");
            if (option) choose(matches[Number(option.dataset.matchIndex)]);
        });
        return function render(items, describe) {
            close();
            matches = items;
            list.replaceChildren();
            if (!input.value.trim() || document.activeElement !== input) return;
            matches.forEach(function (match, index) {
                var option = element("div");
                option.id = list.id + "-" + index;
                option.dataset.matchIndex = String(index);
                option.setAttribute("role", "option");
                option.setAttribute("aria-selected", "false");
                if (match.disabled) option.setAttribute("aria-disabled", "true");
                var labels = describe(match);
                var heading = element("strong", "settlement-person-identity", labels.name);
                if ("number" in labels) heading.append(window.settlementPersonnelNumber(labels.number));
                option.append(heading);
                const row = match.bed || match.layoutBed || match.unsettled ||
                    match.choice?.closest("[data-preparation-watch-row], [data-preparation-queue-row]");
                const stage = row?.querySelector(".newcomer-badge")?.title;
                window.renderNewcomer?.(option, match.person?.newcomer || match.newcomer || stage);
                if (labels.profile) option.append(labels.profile);
                option.append(element("small", "", labels.context));
                list.appendChild(option);
            });
            empty.hidden = matches.length > 0;
            popup.hidden = false;
            popup.scrollTop = 0;
            if (pointToList) {
                popup.style.setProperty("--search-space-above", Math.max(100, input.getBoundingClientRect().top - 12) + "px");
                pointToList(commonList());
            }
            input.setAttribute("aria-expanded", "true");
        };
    }

    function refreshRoomOptions() {
        var query = state.search;
        var numeric = /^\d+$/.test(query);
        var matches = query ? rooms.filter(function (room) {
            return numeric ? room.dataset.roomNumber.startsWith(query) : String(room.dataset.search || "").includes(query);
        }) : [];
        matches.sort(function (left, right) {
            return Number(left.dataset.roomNumber) - Number(right.dataset.roomNumber)
                || Number(left.dataset.dormitory) - Number(right.dataset.dormitory)
                || Number(left.dataset.floor) - Number(right.dataset.floor);
        });
        renderRoomOptions(matches, function (room) {
            return {name: "Комната " + room.dataset.roomNumber, context: "КИС-" + room.dataset.dormitory + " · " + room.dataset.floor + " этаж"};
        });
    }

    function showFoundRoom(room) {
        if (!room.isConnected) {
            var id = room.dataset.roomId;
            room = rooms.find(function (current) { return current.dataset.roomId === id; });
            if (!room) return refreshRoomOptions();
        }
        chosenRoomId = room.dataset.roomId;
        state.search = room.dataset.roomNumber;
        searchInput.value = state.search;
        showMapFloor(room);
        var header = room.querySelector("[data-room-open]");
        header.focus({preventScroll: true});
        room.scrollIntoView({block: "nearest", inline: "nearest"});
    }

    function residentSearchName(value) {
        return normalizeSearch(value).replace(/ё/g, "е").replace(/\s+/g, " ");
    }

    function rankedResidentMatches(query) {
        if (!query) return [];
        var tokens = query.split(" ");
        var matches = [];
        root.querySelectorAll('[data-room-card] [data-occupied="true"]').forEach(function (bed) {
            var name = residentSearchName(bed.dataset.occupantName);
            var surname = name.split(" ", 1)[0];
            var number = residentSearchName(bed.dataset.personnelNumber);
            var numberMatch = Boolean(number && number.startsWith(query));
            var nameMatch = tokens.length === 1
                ? surname.startsWith(query)
                : tokens.every(function (token) { return name.includes(token); });
            if (!nameMatch && !numberMatch) return;
            var rank = 3;
            if (name === query || number === query) rank = 0;
            else if (surname === tokens[0]) rank = 1;
            else if (surname.startsWith(tokens[0]) || numberMatch) rank = 2;
            matches.push({bed: bed, name: name, number: number, rank: rank});
        });
        return matches.sort(function (left, right) {
            return left.rank - right.rank || left.name.localeCompare(right.name, "ru") || left.number.localeCompare(right.number, "ru");
        });
    }

    function layoutMatches(map, query) {
        if (!map || !query) return [];
        const tokens = query.split(" ");
        return Array.from(map.querySelectorAll("[data-layout-bed][data-preparation-name]")).filter(bed => {
            const name = residentSearchName(bed.dataset.preparationName);
            return name && (tokens.every(token => name.includes(token))
                || residentSearchName(bed.dataset.preparationNumber).startsWith(query));
        });
    }

    function describeLayoutBed(bed) {
        const data = bed.dataset;
        const shift = ["День", "Ночь"].includes(data.shiftLabel) ? data.shiftLabel : "";
        return {name: data.preparationName, number: data.preparationNumber,
            profile: searchProfile(data.layoutCategory, data.layoutPosition, data.layoutWork || shift),
            context: "В плане · " + data.preparationPlace};
    }

    function revealLayoutBed(bed) {
        bed.closest("[data-preparation-map]").dispatchEvent(new CustomEvent("settlement:show-layout-bed", {detail: bed}));
    }

    function bindLayoutSearch(map) {
        const input = map.querySelector("[data-layout-search]");
        const render = bindSearchList(input, map.querySelector("[data-resident-popup]"), refresh, bed => {
            input.blur();
            revealLayoutBed(bed);
        });
        function refresh() {
            render(layoutMatches(map, residentSearchName(input.value)), describeLayoutBed);
        }
        input.addEventListener("input", refresh);
    }
    root.querySelectorAll("[data-preparation-map]").forEach(bindLayoutSearch);

    // A current stay takes precedence over a saved bed for the same person, including external residents.
    function currentCandidates(query) {
        const known = new Set();
        mapList.querySelectorAll('[data-occupied="true"]').forEach(({dataset: data}) => {
            known.add(data.occupantId ? "employee:" + data.occupantId : "external:" + data.residentId);
        });
        const items = [];
        const button = root.querySelector('[data-map-mode="saved"]');
        for (const bed of layoutMatches(root.querySelector('[data-map-mode-panel="saved"]'), query)) {
            const data = bed.dataset;
            const key = data.preparationPerson ? "employee:" + data.preparationPerson : "external:" + data.layoutExternal;
            if (known.has(key)) continue;
            known.add(key);
            items.push({layoutBed: bed, listButton: button});
        }
        for (const card of unsettledEmployees) {
            const data = card.dataset;
            if (!data.liveGroup) continue;
            if (!known.has("employee:" + data.employeeId) && residentSearchName(data.searchText).includes(query)) {
                const listButton = liveListButton(data.liveGroup);
                if (listButton) items.push({unsettled: card, listButton});
            }
        }
        return items;
    }

    function searchProfile(category, position, detail) {
        var profile = element("span", "settlement-search-profile");
        var badge = element("span", "settlement-queue-category", category || "Категория не указана");
        badge.classList.toggle("is-itr", category === "ИТР");
        profile.append(badge, " ", position || "Должность не указана");
        if (detail) profile.append(element("span", "settlement-search-detail", " · " + detail));
        return profile;
    }
    window.settlementSearchProfile = searchProfile;

    var highlightedList = null;
    function highlightSearchList(button) {
        if (highlightedList === button) return;
        highlightedList?.classList.remove("is-search-list-match");
        highlightedList = button;
        highlightedList?.classList.add("is-search-list-match");
    }

    // Use the leaders of the displayed boards. Either watch can be the incoming one.
    function searchWatchLabel(label) {
        if (!label) return "Вахта не определена";
        for (const button of mapModeButtons) {
            const [watch, surname] = (button.querySelector("strong")?.title || "").split(" · ");
            if (watch !== label || !surname || surname === "вакансия") continue;
            if (/(ов|ев|ёв|ин|ын)$/i.test(surname)) return "Вахта " + surname + "а";
            if (/(ова|ева|ёва|ина|ына)$/i.test(surname)) return "Вахта " + surname.slice(0, -1) + "ой";
            if (/(ский|цкий)$/i.test(surname)) return "Вахта " + surname.slice(0, -2) + "ого";
            return "Вахта · " + surname;
        }
        return label + " · руководитель не указан";
    }
    window.settlementSearchWatchLabel = searchWatchLabel;

    function preparationCandidates(query) {
        var candidates = [];
        const profiles = new Map(directoryResults.map(person => [person.id, person]));
        const pendingButton = root.querySelector("[data-watch-pending-open]");
        const outsideButton = root.querySelector("[data-preparation-watch-open]");
        const queueButton = root.querySelector("[data-preparation-queue-open]");
        var known = new Set();
        mapList.querySelectorAll('[data-occupied="true"]').forEach(bed => known.add(bed.dataset.occupantId));
        // One employee can also be an unverified suggestion for an Excel row.
        // Keep that warning, but never let a suggestion override their actual list.
        const byEmployee = new Map();
        const tokens = query.split(" ");
        root.querySelectorAll('[data-queue-key], [data-watch-person], [data-watch-status="return"]').forEach(choice => {
            const data = choice.dataset;
            const pending = data.watchStatus === "return";
            const employeeId = pending ? data.employee : data.queuePerson;
            if (employeeId) known.add(employeeId);
            const name = residentSearchName(data.queueName);
            const number = residentSearchName(data.queueNumber || "");
            if (!tokens.every(part => name.includes(part)) && !number.startsWith(query)) return;
            const imported = Boolean(data.queueKey);
            const unverified = data.queueVerify === "true";
            const priority = pending ? 3 : !imported ? 1 : unverified ? 0 : 2;
            // Rows without a directory ID are separate, even when their names match.
            const key = employeeId || choice;
            const previous = byEmployee.get(key);
            if (previous && previous.priority >= priority) {
                previous.verify ||= unverified;
                return;
            }
            byEmployee.set(key, {choice, employeeId, pending, imported, priority, verify: unverified || previous?.verify});
        });
        byEmployee.forEach(({choice, employeeId, pending, imported, verify}) => {
            const data = choice.dataset;
            const row = choice.closest("[data-preparation-watch-row]")?.dataset;
            const profile = profiles.get("employee:" + employeeId);
            const watch = row?.watchLabel || profile?.watch_label;
            const brigade = row?.brigade || profile?.brigade;
            const groupButton = pending && data.watchReason
                ? root.querySelector('[data-watch-group-open="' + data.watchReason + '"]') : pendingButton;
            const listButton = pending ? groupButton : imported ? queueButton : outsideButton;
            const listName = pending ? groupButton?.dataset?.listTitle || "Заезд не подтверждён"
                : imported ? "Нерасселённые" : "Вне списка заезда";
            const details = [listName, brigade && "Бригада №" + brigade];
            if (watch) details.unshift(searchWatchLabel(watch));
            else if (profile) details.push("Вахта не определена");
            if (verify) details.push(imported ? "сверьте с ОУП" : "Совпадение в Excel · сверьте с ОУП");
            if (data.queueAssigned) details.push("подтвердить койку в плане");
            else if (!employeeId) details.push("требуется сверка");
            candidates.push({choice, listButton, pending, newcomer: profile?.newcomer, context: details.filter(Boolean).join(" · ")});
        });
        directoryResults.forEach(person => {
            var id = String(person.id).replace(/^employee:/, "");
            if (!String(person.id).startsWith("employee:") || known.has(id)) return;
            var details = [];
            if (person.watch_matches === false) details.push("Другая вахта по карточке: " + searchWatchLabel(person.watch_label));
            else if (person.watch_label) details.push(searchWatchLabel(person.watch_label));
            else details.push("Вахта по карточке не определена");
            if (person.can_pick === false) details.unshift(person.pick_reason || "Подбор койки недоступен");
            else details.unshift("Ручной подбор");
            if (person.brigade) details.push("Бригада №" + person.brigade);
            candidates.push({context: details.join(" · "), person: {id, name: person.name, number: person.personnel_number, newcomer: person.newcomer,
                context: details.concat(person.schedule || []).join(" · "),
                category: person.category_label, position: person.position_label}, disabled: person.can_pick === false});
        });
        return candidates;
    }

    function updateDirectoryQuery(query) {
        if (directoryQuery === query) return;
        directoryQuery = query;
        var request = ++directoryRequest;
        clearTimeout(directoryTimer);
        directoryResults = [];
        directoryStatus = "";
        if (!query || query.length < 2) return;
        directoryStatus = "Поиск по справочнику сотрудников…";
        directoryTimer = setTimeout(async function () {
            var url = new URL(preparationEditor.dataset.preparationSearch, window.location.origin);
            url.searchParams.set("q", query);
            url.searchParams.set("preparation", preparationEditor.dataset.preparationBoard);
            if (returnSetup) url.searchParams.set("previous", "1");
            try {
                var response = await fetch(url, {credentials: "same-origin", cache: "no-store", headers: {Accept: "application/json"}});
                if (!response.ok || response.redirected) throw new Error();
                var payload = await response.json();
                if (request !== directoryRequest) return;
                directoryResults = payload.results;
                directoryStatus = "";
            } catch {
                if (request !== directoryRequest) return;
                directoryStatus = "Справочник недоступен. Поиск только по карте и спискам.";
            }
            refreshResidentSearch();
        }, 170);
    }

    function refreshResidentSearch() {
        if (!residentFinder) return;
        var query = residentSearchName(residentFinder.value);
        mapList.querySelectorAll(".is-resident-match").forEach(bed => bed.classList.remove("is-resident-match"));
        residentMatches = rankedResidentMatches(query);
        residentMatches.forEach(function (match) {
            var highlighted = chosenResidentId
                ? match.bed.dataset.residentId === chosenResidentId
                : match.rank === residentMatches[0].rank;
            match.bed.classList.toggle("is-resident-match", highlighted);
        });
        updateDirectoryQuery(showingPreparation && document.activeElement === residentFinder ? query : "");
        var items = residentMatches;
        if (showingPreparation && query) items = items.concat(preparationCandidates(query));
        else if (activeMapMode === "current" && query) {
            items = items.concat(currentCandidates(query));
            if (items.length === 1 && items[0].layoutBed) {
                visiblePlaces.get(items[0].layoutBed.dataset.layoutBed)?.classList.add("is-resident-match");
            }
        }
        var directoryFeedback = root.querySelector("[data-preparation-search-status]");
        if (directoryFeedback) {
            directoryFeedback.hidden = !directoryStatus;
            directoryFeedback.textContent = directoryStatus;
        }
        renderResidentOptions(items, function (match) {
            if (match.layoutBed) {
                const labels = describeLayoutBed(match.layoutBed);
                labels.context = "Только в плане · " + match.layoutBed.dataset.preparationPlace;
                return labels;
            }
            if (match.unsettled) {
                const data = match.unsettled.dataset;
                return {name: data.employeeName, number: data.employeeNumber,
                    context: match.listButton.dataset.listTitle + " · " + data.employeePosition};
            }
            if (match.choice) {
                var data = match.choice.dataset;
                var plan = match.choice.querySelector("[data-plan-label]") ||
                    match.choice.closest("[data-preparation-watch-row], [data-preparation-queue-row]")?.querySelector("[data-plan-label]");
                var assignment = plan?.textContent.trim();
                return {name: data.queueName, number: data.queueNumber, context: match.context,
                    profile: searchProfile(data.queueCategory, data.queuePosition, assignment === "Смена не указана" ? "" : assignment)};
            }
            if (match.person) {
                var person = match.person;
                return {name: person.name, number: person.number, context: match.context,
                    profile: searchProfile(person.category, person.position)};
            }
            var bed = match.bed.dataset;
            var location = [bed.dormitoryLabel, bed.floorLabel, bed.roomLabel, "блок " + bed.blockLabel, bed.positionLabel].join(" · ");
            var work = bed.workCaption !== "Должность" ? bed.tooltipWorkLabel : "";
            var shift = ["День", "Ночь"].includes(bed.shiftLabel) ? bed.shiftLabel : "";
            return {name: bed.occupantName, number: bed.personnelNumber, context: location,
                profile: bed.occupantId ? searchProfile(bed.categoryLabel, bed.jobLabel, [work, shift].filter(Boolean).join(" · "))
                    : element("span", "settlement-search-profile", work || "Внешний жилец")};
        });
        if (showingPreparation && directoryStatus) root.querySelector("[data-resident-search-empty]").hidden = true;
    }

    function showMapFloor(room) {
        state.dormitory = room.dataset.dormitory;
        state.floor = room.dataset.floor;
        syncMapSelectionButtons();
        persistMapSelection();
        applyFilters();
    }

    root.addEventListener("settlement:show-prepared-guest", event => {
        const bed = event.detail;
        if (showingPreparation && mapList.contains(bed) && bed.dataset.preparationExternal) {
            showResidentBed({bed});
        }
    });

    function showResidentBed(match) {
        if (match.disabled) return;
        const place = match.layoutBed && visiblePlaces.get(match.layoutBed.dataset.layoutBed);
        if (place) {
            residentFinder.value = match.layoutBed.dataset.preparationName;
            residentFinder.blur();
            showMapFloor(place.closest("[data-room-card]"));
            refreshResidentSearch();
            place.classList.add("is-resident-match");
            place.focus({preventScroll: true});
            place.scrollIntoView({block: "nearest", inline: "nearest"});
            return;
        }
        if (match.layoutBed || match.unsettled) {
            residentFinder.blur();
            match.listButton.click();
            if (match.layoutBed) {
                revealLayoutBed(match.layoutBed);
            } else {
                unsettledSearch.value = match.unsettled.dataset.employeeName;
                unsettledShiftButtons.find(button => button.dataset.unsettledShiftFilter === "all").click();
                match.unsettled.scrollIntoView({block: "nearest"});
            }
            return;
        }
        if (match.choice || match.person) {
            if (!showingPreparation || (match.choice && !match.choice.isConnected)) return refreshResidentSearch();
            residentFinder.blur();
            // The pending row's action changes the plan. Search may only reveal it.
            if (match.pending) {
                match.listButton.click();
                match.choice.scrollIntoView({block: "center"});
                match.choice.focus({preventScroll: true});
            } else if (match.choice) match.choice.click();
            else root.dispatchEvent(new CustomEvent("settlement:pick-preparation-person", {detail: match.person}));
            return;
        }
        var bed = match.bed;
        showMapFloor(bed.closest("[data-room-card]"));
        chosenResidentId = bed.dataset.residentId;
        residentFinder.value = bed.dataset.occupantName;
        residentFinder.blur();
        refreshResidentSearch();
        bed.focus({preventScroll: true});
        bed.scrollIntoView({block: "nearest", inline: "nearest"});
    }

    function element(tagName, className, text) {
        var node = document.createElement(tagName);
        if (className) node.className = className;
        if (text !== undefined) node.textContent = text;
        return node;
    }

    function renderWatchExtensions(entries) {
        var markedOccupancies = new Set(entries.map(function (entry) { return String(entry.occupancy_id); }));
        if (!showingPreparation) rooms.forEach(function (room) {
            room.querySelectorAll('[data-occupied="true"]').forEach(function (bed) {
                var onExtension = markedOccupancies.has(bed.dataset.occupancyId);
                if (onExtension === (bed.dataset.onExtension === "true")) return;
                bed.dataset.onExtension = String(onExtension);
                renderMapBed(bed);
            });
        });

        var items = entries.map(function (entry) {
            var item = element("li");
            item.append(
                element("strong", "", entry.name),
                window.settlementPersonnelNumber(entry.personnel_number),
                element("small", "", entry.location + " · по " + entry.ends_on)
            );
            return item;
        });
        watchExtensionList.replaceChildren(...items);
        watchExtensionCount.textContent = showingPreparation ? "—" : String(items.length);
        watchExtensionEmpty.hidden = items.length > 0;
    }

    function updateWatchExtensions() {
        window.clearTimeout(watchExtensionTimer);
        if (!watchExtensionState || document.hidden) return;
        var now = Date.now() + watchExtensionClockOffset;
        renderWatchExtensions(watchExtensionState.entries.filter(function (entry) {
            return Date.parse(entry.expires_at) > now;
        }));
        var refreshAt = Date.parse(watchExtensionState.refresh_at);
        if (refreshAt <= now) {
            refreshWatchExtensions();
            refreshAt = now + 60000;
        }
        watchExtensionTimer = window.setTimeout(updateWatchExtensions, refreshAt - now);
    }

    function acceptWatchExtensions(payload, requestedAt) {
        var serverTime = Date.parse(payload.server_time);
        if (!Number.isFinite(serverTime) || !Number.isFinite(Date.parse(payload.refresh_at)) || !Array.isArray(payload.entries)) return;
        watchExtensionClockOffset = serverTime - (requestedAt + Date.now()) / 2;
        watchExtensionState = payload;
        updateWatchExtensions();
    }

    async function refreshWatchExtensions() {
        if (!watchExtensionState || document.hidden || watchExtensionInFlight) return;
        watchExtensionInFlight = true;
        var requestedAt = Date.now();
        try {
            var response = await fetch(root.dataset.watchExtensionsUrl, {cache: "no-store"});
            if (response.ok && !response.redirected) {
                acceptWatchExtensions(await response.json(), requestedAt);
            }
        } catch (error) {
            // The deadlines already received from the server still apply offline.
        } finally {
            watchExtensionInFlight = false;
        }
    }

    function resumeWatchExtensions() {
        updateWatchExtensions();
        refreshWatchExtensions();
    }

    function addBedDetail(list, label, value, badge) {
        var item = document.createElement("div");
        item.appendChild(element("dt", "", label));
        var definition = element("dd", "", value || (badge ? "" : "Не указано"));
        if (badge) definition.append(badge);
        item.appendChild(definition);
        list.appendChild(item);
    }

    function bedLabel(bed) {
        return "Блок " + bed.dataset.blockLabel + " · " + bed.dataset.positionLabel;
    }

    window.settlementRoomResidentSummary = function (room, container) {
        var categories = new Map(), jobs = new Map();
        room.querySelectorAll('[data-bed][data-occupied="true"]').forEach(function (item) {
            var category = item.dataset.categoryLabel || "Категория не указана";
            categories.set(category, (categories.get(category) || 0) + 1);
            if (item.dataset.jobLabel) jobs.set(item.dataset.jobLabel, (jobs.get(item.dataset.jobLabel) || 0) + 1);
        });
        var counts = Array.from(categories, ([label, count]) => label + " × " + count);
        const planned = room.querySelectorAll("[data-watch-place]").length;
        if (planned) counts.push("по плану × " + planned);
        var label = (room.dataset.roomType === "itr" ? "Комната ИТР. " : "") +
            (counts.length ? "В комнате: " + counts.join(", ") : "В комнате пока никого.");
        if (!jobs.size) {
            container.textContent = label;
            return;
        }
        var expanded = container.querySelector("details")?.open && container.dataset.roomId === room.dataset.roomId;
        var details = document.createElement("details");
        details.open = Boolean(expanded);
        details.appendChild(element("summary", "", label + " · Должности (" + jobs.size + ")"));
        for (const [job, count] of jobs) details.appendChild(element("div", "", job + " × " + count));
        container.dataset.roomId = room.dataset.roomId;
        container.replaceChildren(details);
    };

    function renderBedCards() {
        if (!activeRoom || !panelBeds) return;
        window.settlementRoomResidentSummary(activeRoom, panel.querySelector("[data-room-resident-summary]"));
        window.settlementRoomIssues(panel.querySelector("[data-room-issues]"), activeRoom, selectedBed);
        panelBeds.replaceChildren();
        var beds = selectedBed ? [selectedBed] : activeRoom.querySelectorAll("[data-bed]");
        beds.forEach(function (bed) {
            var occupied = bed.dataset.occupied === "true";
            var available = isTransferredBed(bed);
            const plan = watchPlace(bed);
            if (selectedBed && !occupied) return;
            var card = element(
                selectedBed ? "article" : "button",
                "settlement-room-bed-card " + (occupied || plan ? "is-occupied" : available ? "is-free" : "")
            );
            card.dataset.panelBedId = bed.dataset.bedId;
            if (!selectedBed) {
                card.type = "button";
                var main = element("span", "settlement-room-bed-card-main");
                main.appendChild(element("strong", "", bedLabel(bed)));
                main.appendChild(element("span", "", occupied ? "Занято" : plan ? "По плану" : available ? "Свободно" : "Недоступно"));
                card.appendChild(main);
                card.addEventListener("click", function () { openRoom(activeRoom, bed); });
            }
            if (occupied) {
                var details = document.createElement("dl");
                addBedDetail(details, "Жилец", bed.dataset.occupantName);
                addBedDetail(details, "Табельный номер", "", window.settlementPersonnelNumber(bed.dataset.personnelNumber, {label: false}));
                addBedDetail(details, "День / ночь", bed.dataset.tooltipShiftLabel || bed.dataset.shiftLabel);
                if (bed.dataset.shiftConflict) addBedDetail(details, "Конфликт смен", bed.dataset.shiftConflict);
                addBedDetail(details, "Категория и должность", [bed.dataset.categoryLabel, bed.dataset.jobLabel].filter(Boolean).join(" · "));
                if (bed.dataset.workCaption !== "Должность") addBedDetail(details, bed.dataset.workCaption || "Назначение", bed.dataset.workLabel);
                if (bed.dataset.assignmentWarning) addBedDetail(details, "Требует внимания", bed.dataset.assignmentWarning);
                if (bed.dataset.categoryException) addBedDetail(details, "Исключение при заселении", bed.dataset.categoryException);
                addBedDetail(details, "Закрепление", bed.dataset.assignmentTypeLabel);
                if (bed.dataset.stayStart) {
                    addBedDetail(details, "Заселение на койку", bed.dataset.stayStart);
                    addBedDetail(details, "Выезд с койки", bed.dataset.stayEnd || "Дата не указана");
                }
                card.appendChild(details);
            }
            if (plan) card.append(element("strong", "", plan.preparationName));
            panelBeds.appendChild(card);
        });
    }

    function resetEmployeeSelection() {
        setRosterCategoryException();
        selectedEmployee = null;
        if (selectedEmployeeCard) selectedEmployeeCard.hidden = true;
        if (selectedEmployeeName) selectedEmployeeName.textContent = "";
        if (selectedEmployeeMeta) selectedEmployeeMeta.textContent = "";
        if (selectedEmployeeCurrentPlace) {
            selectedEmployeeCurrentPlace.textContent = "";
            selectedEmployeeCurrentPlace.hidden = true;
        }
        if (selectedEmployeeTargetPlace) {
            selectedEmployeeTargetPlace.textContent = "";
            selectedEmployeeTargetPlace.hidden = true;
        }
        if (employeeResults) {
            employeeResults.hidden = true;
            employeeResults.replaceChildren();
        }
        if (employeeSearch) employeeSearch.value = "";
        if (assignmentType) assignmentType.value = "";
        if (assignmentEndInput) assignmentEndInput.value = "";
        updateAssignmentEndVisibility();
        updateSettleButton();
    }

    function resetRelocation() {
        relocationSourceBed = null;
        if (moveReason) {
            moveReason.required = false;
            moveReason.value = "";
            moveReason.closest("label").hidden = true;
        }
        if (assignmentType) {
            assignmentType.disabled = false;
            assignmentType.closest("label").hidden = false;
        }
        if (panel) panel.classList.remove("is-relocating-with-target");
        resetEmployeeSelection();
    }

    function bedLocation(bed) {
        if (!bed) return "";
        return [
            bed.dataset.dormitoryLabel,
            bed.dataset.floorLabel,
            bed.dataset.roomLabel,
            "блок " + bed.dataset.blockLabel,
            bed.dataset.positionLabel
        ].filter(Boolean).join(", ");
    }

    function swapParticipant(bed) {
        return {
            bed: bed,
            occupancyId: Number(bed.dataset.occupancyId),
            bedId: bed.dataset.bedId,
            name: bed.dataset.occupantName
        };
    }

    function canSwapWith(bed) {
        return swapSource && bed !== swapSource.bed && isTransferredBed(bed)
            && !bed.disabled && bed.dataset.occupied === "true" && Number(bed.dataset.occupancyId);
    }

    function startBedSwap(bed, destination) {
        if (!controlHeld || saving || swapDialog.open || !bed || !isTransferredBed(bed) || !Number(bed.dataset.occupancyId)) return;
        swapSource = swapParticipant(bed);
        clearMapNotice();
        closePanel();
        if (destination) {
            if (canSwapWith(destination)) openSwapConfirmation(destination);
            else swapSource = null;
            return;
        }
        var badge = swapPersonTemplate.querySelector("[data-swap-badge]").cloneNode(true);
        showSwapBadge(badge, bed);
        swapPicker.querySelector("[data-swap-picked-badge]").replaceChildren(badge);
        swapPicker.querySelector("[data-swap-picked-name]").replaceChildren(
            swapSource.name, window.settlementPersonnelNumber(bed.dataset.personnelNumber)
        );
        swapPicker.querySelector("[data-swap-picked-address]").textContent = bedLocation(bed);
        swapSearch.value = "";
        showSwapPicker();
    }

    function showSwapPicker() {
        if (saving) return;
        swapTarget = null;
        swapTitle.textContent = "С кем поменять местами?";
        swapPicker.hidden = false;
        swapPlan.hidden = swapActions.hidden = swapError.hidden = true;
        renderSwapMatches();
        if (!swapDialog.open) swapDialog.showModal();
        swapSearch.focus();
    }

    function renderSwapMatches() {
        var query = residentSearchName(swapSearch.value);
        var matches = rankedResidentMatches(query).filter(function (match) { return canSwapWith(match.bed); });
        swapResults.replaceChildren(...matches.map(function (match) {
            var item = element("li");
            var button = element("button", "settlement-swap-match");
            button.type = "button";
            var heading = element("strong", "settlement-person-identity", match.bed.dataset.occupantName);
            heading.append(window.settlementPersonnelNumber(match.bed.dataset.personnelNumber));
            button.append(heading, element("span", "", bedLocation(match.bed)));
            button.addEventListener("click", function () { openSwapConfirmation(match.bed); });
            item.append(button);
            return item;
        }));
        swapResults.hidden = !matches.length;
        swapEmpty.hidden = !query || Boolean(matches.length);
        swapEmpty.textContent = swapEmpty.hidden ? "" : "Жильцы не найдены. Проверьте фамилию.";
    }

    function showSwapBadge(badge, bed) {
        var visual = bed.querySelector("[data-bed-photo-slot]").cloneNode(true);
        visual.removeAttribute("data-bed-drag-handle");
        visual.removeAttribute("draggable");
        badge.append(visual, bed.querySelector("[data-bed-shift-badge]").cloneNode(true),
            bed.querySelector(".settlement-bed-warning").cloneNode(true));
        ["shiftLabel", "onExtension", "assignmentWarning", "categoryException", "causeOccupancy", "occupantPhotoUrl"].forEach(function (key) {
            if (key in bed.dataset) badge.dataset[key] = bed.dataset[key];
        });
        renderBedPhoto(badge, true);
    }

    function showSwapAddress(container, bed) {
        var labels = bed.dataset;
        container.append(
            element("span", "swap-floor", labels.dormitoryLabel + " · " + labels.floorLabel),
            element("span", "swap-place", labels.roomLabel + " · койка " + labels.bedNumber)
        );
    }

    function setSwapWarning(confirmation) {
        swapWarning = confirmation || "";
        swapConfirm.textContent = swapWarning ? "Поменять с предупреждением" : "Да, поменять";
    }

    function openSwapConfirmation(bed) {
        if (saving || !controlHeld || !canSwapWith(bed)) return;
        setSwapWarning();
        swapTarget = swapParticipant(bed);
        var entries = [[swapSource, swapTarget], [swapTarget, swapSource]].map(function (pair) {
            var item = swapPersonTemplate.firstElementChild.cloneNode(true);
            item.querySelector("[data-swap-name]").replaceChildren(
                pair[0].name, window.settlementPersonnelNumber(pair[0].bed.dataset.personnelNumber)
            );
            showSwapBadge(item.querySelector("[data-swap-badge]"), pair[0].bed);
            showSwapAddress(item.querySelector("[data-swap-current]"), pair[0].bed);
            showSwapAddress(item.querySelector("[data-swap-next]"), pair[1].bed);
            return item;
        });
        swapDialog.querySelector("[data-swap-addresses]").replaceChildren(...entries);
        swapTitle.textContent = "Поменять жильцов местами?";
        swapBack.hidden = !swapDialog.open;
        swapPicker.hidden = swapError.hidden = true;
        swapPlan.hidden = swapActions.hidden = false;
        if (!swapDialog.open) swapDialog.showModal();
        swapCancel.focus();
    }

    function cancelBedSwap() {
        if (saving) return;
        swapSource = swapTarget = null;
        if (swapDialog.open) swapDialog.close();
        refreshResidentSearch();
    }

    async function submitBedSwap() {
        if (!swapSource || !swapTarget || saving) return;
        if (!controlHeld) {
            swapError.textContent = "Управление завершено. Начните работу заново.";
            swapError.hidden = false;
            return;
        }
        saving = swapConfirm.disabled = true;
        swapError.hidden = true;
        try {
            var response = await fetch(root.dataset.occupancyCreateUrl, {
                method: "POST",
                credentials: "same-origin",
                headers: {"Content-Type": "application/json", "X-CSRFToken": csrfToken()},
                body: JSON.stringify({
                    action: "swap",
                    first_occupancy_id: swapSource.occupancyId, first_bed_id: swapSource.bedId,
                    second_occupancy_id: swapTarget.occupancyId, second_bed_id: swapTarget.bedId,
                    category_exception: swapWarning
                })
            });
            var body = await response.json();
            if (!response.ok || !body.ok) {
                setSwapWarning(body.category_exception);
                throw new Error(body.error || "Не удалось выполнить обмен.");
            }
            updateBedOccupancy(swapTarget.bed, body.placements[0].occupancy);
            updateBedOccupancy(swapSource.bed, body.placements[1].occupancy);
            residentFinder.value = "";
            updateShiftConflicts();
            updateSelectionSummary();
            refreshWatchExtensions();
            showMapNotice("Жильцы поменялись местами.");
            swapDialog.close();
            swapSource = swapTarget = null;
            refreshResidentSearch();
        } catch (error) {
            swapError.textContent = error.message || "Не удалось выполнить обмен.";
            swapError.hidden = false;
        } finally {
            saving = swapConfirm.disabled = false;
        }
    }

    root.querySelector("[data-swap-start]").addEventListener("click", function () { startBedSwap(selectedBed); });
    swapSearch.addEventListener("input", renderSwapMatches);
    swapBack.addEventListener("click", showSwapPicker);
    swapCancel.addEventListener("click", cancelBedSwap);
    swapDialog.querySelector("[data-swap-close]").addEventListener("click", cancelBedSwap);
    swapDialog.addEventListener("cancel", function (event) {
        event.preventDefault();
        cancelBedSwap();
    });
    swapConfirm.addEventListener("click", submitBedSwap);

    function updateRelocationDetails() {
        var hasTarget = Boolean(
            relocationSourceBed
            && selectedBed
            && selectedBed.dataset.occupied !== "true"
        );
        if (panel) panel.classList.toggle("is-relocating-with-target", hasTarget);
        if (selectedEmployeeCurrentPlace) {
            selectedEmployeeCurrentPlace.textContent = relocationSourceBed
                ? "Текущее место: " + bedLocation(relocationSourceBed)
                : "";
            selectedEmployeeCurrentPlace.hidden = !relocationSourceBed;
        }
        if (selectedEmployeeTargetPlace) {
            selectedEmployeeTargetPlace.textContent = hasTarget
                ? "Новое место: " + bedLocation(selectedBed)
                : "";
            selectedEmployeeTargetPlace.hidden = !hasTarget;
        }
    }

    function updateAssignmentEndVisibility() {
        if (!assignmentEnd || !assignmentEndInput || !assignmentType) return;
        var temporary = !relocationSourceBed && assignmentType.value === "temporary";
        assignmentEnd.hidden = !temporary;
        assignmentEndInput.required = temporary;
        if (!temporary) assignmentEndInput.value = "";
    }

    function updateEmployeeSearchAvailability() {
        if (!employeeSearch) return;
        var label = employeeSearch.closest(".settlement-employee-search");
        if (label) label.hidden = Boolean(relocationSourceBed);
    }

    function showFeedback(message, isError) {
        if (!placementFeedback) return;
        placementFeedback.textContent = message;
        placementFeedback.classList.toggle("is-error", Boolean(isError));
        placementFeedback.hidden = !message;
    }

    function setRosterCategoryException(confirmation = "") {
        rosterCategoryException = confirmation;
        rosterException.hidden = !confirmation;
        approveRosterException.checked = false;
        settleButton.textContent = relocationSourceBed ? "Переселить" : "Заселить";
    }

    function updatePlacementPanel() {
        if (!placementHint || !settlementForm) return;
        var freeBed = selectedBed && isTransferredBed(selectedBed) && selectedBed.dataset.occupied !== "true";
        var proposal = freeBed && projectCheckin && selectedBed.dataset.bedId === projectCheckin.bed
            ? projectCheckin : null;
        if (checkin) checkin.select((controlHeld || proposal) && freeBed && !relocationSourceBed ? selectedBed : null,
            relocationSourceBed ? null : proposal, controlHeld);
        syncCheckinStart();
        if (activeTools) {
            const seat = !relocationSourceBed && !proposal && watchPlace(selectedBed);
            activeTools.hidden = !seat || !controlHeld;
            if (!activeTools.hidden) {
                activeTools.querySelector("[data-seat-shift]").value = seat.preparationShift;
                checkin?.selectPerson({
                    id: seat.preparationPerson ? "employee:" + seat.preparationPerson : "resident:" + seat.layoutExternal,
                    name: seat.preparationName, personnel_number: seat.preparationNumber,
                    category_label: seat.layoutCategory, position_label: seat.layoutPosition,
                });
            }
        }
        if (rosterPlacement && relocationSourceBed) rosterPlacement.open = true;
        updateRelocationDetails();
        showFeedback("", false);
        settlementForm.hidden = true;
        placementHint.hidden = false;
        if (occupiedActions) occupiedActions.hidden = true;
        updateEmployeeSearchAvailability();

        if (activeRoom && activeRoom.dataset.transferStatus !== "transferred") {
            if (placementTitle) placementTitle.textContent = "Заселение сотрудника";
            placementHint.textContent = "Комната не передана. Заселение в неё недоступно.";
            return;
        }
        if (!controlHeld) {
            if (placementTitle) placementTitle.textContent = "Действия недоступны";
            placementHint.textContent = "Сначала начните работу и дождитесь подтверждения управления.";
            return;
        }

        if (!selectedBed) {
            if (placementTitle) {
                placementTitle.textContent = relocationSourceBed
                    ? "Переселение сотрудника"
                    : "Заселение сотрудника";
            }
            placementHint.textContent = relocationSourceBed
                ? "Выберите свободное койко-место для переселения выбранного сотрудника."
                : "Выберите свободное койко-место в переданной комнате.";
            return;
        }
        if (selectedBed.dataset.occupied === "true") {
            if (placementTitle) placementTitle.textContent = "Действия с размещением";
            placementHint.textContent = "Это койко-место занято. Можно переселить сотрудника или освободить место.";
            if (occupiedActions) occupiedActions.hidden = false;
            return;
        }
        if (placementTitle) {
            placementTitle.textContent = relocationSourceBed
                ? "Переселение сотрудника"
                : "Заселение сотрудника";
        }
        placementHint.hidden = true;
        settlementForm.hidden = false;
        if (settleButton && !approveRosterException.checked) {
            settleButton.textContent = relocationSourceBed ? "Переселить" : "Заселить";
        }
        if (relocationSourceBed && selectedEmployeeCard) {
            selectedEmployeeCard.hidden = false;
        }
        if (employeeSearch && !relocationSourceBed && (!rosterPlacement || rosterPlacement.open)) employeeSearch.focus();
    }

    function selectBed(bed) {
        var changed = selectedBed !== bed;
        if (selectedBed) {
            selectedBed.classList.remove("is-selected");
            selectedBed.setAttribute("aria-pressed", "false");
        }
        selectedBed = bed;
        if (bed) {
            bed.classList.add("is-selected");
            bed.setAttribute("aria-pressed", "true");
        }
        if (changed && rosterPlacement && !relocationSourceBed) rosterPlacement.open = false;
        if (changed && !relocationSourceBed) resetEmployeeSelection();
    }

    function roomCounts(room) {
        var beds = Array.from(room.querySelectorAll("[data-bed]"));
        var occupied = beds.filter(function (bed) {
            return bed.dataset.occupied === "true";
        }).length;
        const planned = beds.filter(bed => bed.hasAttribute("data-watch-place")).length;
        return {occupied, planned, free: beds.length - occupied - planned};
    }

    function renderRoom(room) {
        var counts = roomCounts(room);
        var transferred = room.dataset.transferStatus === "transferred";
        room.dataset.occupiedBeds = String(counts.occupied);
        room.dataset.freeBeds = String(counts.free);
        var roomLabel = "Комната " + room.dataset.roomNumber;
        panel.dataset.panelView = selectedBed ? "bed" : "room";
        panelKind.textContent = selectedBed ? "Действующее расселение" : "Комната";
        panelTitle.textContent = selectedBed ? bedLabel(selectedBed) : roomLabel;
        panelRoomLink.hidden = !selectedBed;
        panelRoomLink.textContent = roomLabel;
        panelEmployeeLink.hidden = !selectedBed || !Number(selectedBed.dataset.residentId);
        panelLocation.textContent = "КИС-" + room.dataset.dormitory + " · " + room.dataset.floor + " этаж";
        const plan = watchPlace(selectedBed);
        const note = panel.querySelector("[data-watch-place-note]");
        note.hidden = !plan;
        note.textContent = plan ? "Место по плану — " + plan.preparationName +
            (plan.preparationNumber ? " · Таб. № " + plan.preparationNumber : "") : "";
        const planned = panel.querySelector("[data-room-planned]");
        planned.hidden = !counts.planned;
        planned.textContent = " · " + counts.planned + " по плану";
        panelStatus.textContent = transferred ? "Передана" : "Не передана";
        if (roomTransferToggle) roomTransferToggle.setAttribute("aria-checked", String(transferred));
        panelOccupiedCount.textContent = String(counts.occupied);
        panelFreeCount.textContent = String(counts.free);
        if (panelFreeLabel) panelFreeLabel.textContent = transferred ? "свободно" : "недоступно";
        renderBedCards();
        updatePlacementPanel();
    }

    function openRoom(room, bed) {
        closeUnsettledPanel(false);
        if (activeRoom !== room || panel.hidden) showRoomTransferMessage("");
        if (!bed) room.removeAttribute("data-room-conflict-unseen");
        if (panel.hidden) panelTrigger = bed || room.querySelector("[data-room-open]");
        activeRoom = room;
        selectBed(bed);
        panel.hidden = false;
        panel.setAttribute("aria-hidden", "false");
        panelBackdrop.hidden = false;
        renderRoom(room);
        updateSettleButton();
        panel.querySelector(".settlement-room-panel-body").scrollTop = 0;
        panelTitle.focus({preventScroll: true});
    }

    function showRoomTransferMessage(message, isError) {
        if (!roomTransferMessage) return;
        roomTransferMessage.hidden = !message;
        roomTransferMessage.textContent = message;
        roomTransferMessage.classList.toggle("is-error", Boolean(isError));
    }

    async function changeRoomTransfer() {
        if (!activeRoom || roomTransferPending || saving || relocationSourceBed) return;
        var room = activeRoom;
        var transferStatus = room.dataset.transferStatus === "transferred" ? "not_transferred" : "transferred";
        var failure = "Не удалось изменить статус комнаты. Повторите попытку.";
        roomTransferPending = true;
        roomTransferToggle.disabled = true;
        showRoomTransferMessage("Сохраняем статус комнаты…");
        try {
            var response = await fetch(root.dataset.roomTransferUrl, {
                method: "POST",
                credentials: "same-origin",
                headers: {"X-CSRFToken": csrfToken()},
                body: new URLSearchParams({room: room.dataset.roomId, status: transferStatus})
            });
            var payload = await response.json().catch(function () { return {}; });
            if (!response.ok) {
                if (activeRoom === room) showRoomTransferMessage(payload.error || failure, true);
                return;
            }
            var fragment = document.createElement("template");
            fragment.innerHTML = payload.room_card || "";
            var updatedRoom = fragment.content.firstElementChild;
            if (!updatedRoom || updatedRoom.dataset.roomId !== room.dataset.roomId) throw new Error(failure);
            rooms[rooms.indexOf(room)] = updatedRoom;
            room.replaceWith(updatedRoom);
            if (activeRoom === room) {
                activeRoom = updatedRoom;
                if (panelTrigger && room.contains(panelTrigger)) {
                    panelTrigger = panelTrigger.matches("[data-bed]")
                        ? updatedRoom.querySelector('[data-bed-id="' + CSS.escape(panelTrigger.dataset.bedId) + '"]')
                        : updatedRoom.querySelector("[data-room-open]");
                }
                if (selectedBed && room.contains(selectedBed)) {
                    selectBed(updatedRoom.querySelector('[data-bed-id="' + CSS.escape(selectedBed.dataset.bedId) + '"]'));
                }
                renderRoom(updatedRoom);
                showRoomTransferMessage("");
            }
            applyFilters();
        } catch (error) {
            if (activeRoom === room) showRoomTransferMessage(failure, true);
        } finally {
            roomTransferPending = false;
            roomTransferToggle.disabled = false;
        }
    }

    function closePanel() {
        if (!panel.hidden && panelTrigger && panelTrigger.isConnected) panelTrigger.focus({preventScroll: true});
        panelTrigger = null;
        selectBed(null);
        if (checkin) checkin.select(null);
        panel.hidden = true;
        panel.setAttribute("aria-hidden", "true");
        panelBackdrop.hidden = true;
        resetRelocation();
    }

    function closeRelocationModal(force) {
        if (saving && force !== true) return;
        if (!relocationModal || relocationModal.hidden) return;
        relocationModal.hidden = true;
        relocationModal.setAttribute("aria-hidden", "true");
        if (relocationModalBackdrop) relocationModalBackdrop.hidden = true;
        document.body.classList.remove("settlement-relocation-modal-open");
        if (rosterPlacement && settlementForm) rosterPlacement.appendChild(settlementForm);
        else if (placementPanel && settlementForm) placementPanel.appendChild(settlementForm);
        if (placementPanel && placementFeedback) placementPanel.appendChild(placementFeedback);
        if (selectedBed) {
            selectedBed.classList.remove("is-selected");
            selectedBed.setAttribute("aria-pressed", "false");
            selectedBed.focus({preventScroll: true});
            selectedBed = null;
        }
        resetRelocation();
    }

    function openRelocationModal() {
        if (!relocationModal || !relocationModalBackdrop || !relocationModalContent) return;
        panel.hidden = true;
        panel.setAttribute("aria-hidden", "true");
        panelBackdrop.hidden = true;
        relocationModalContent.appendChild(settlementForm);
        relocationModalContent.appendChild(placementFeedback);
        relocationModal.hidden = false;
        relocationModal.setAttribute("aria-hidden", "false");
        relocationModalBackdrop.hidden = false;
        document.body.classList.add("settlement-relocation-modal-open");
        (moveReason && moveReason.required ? moveReason : relocationModalCancel).focus();
    }

    function setAutoPreviewModal(open) {
        if (!autoPreviewModal || !autoPreviewModalBackdrop) return;
        autoPreviewModal.hidden = !open;
        autoPreviewModal.setAttribute("aria-hidden", String(!open));
        autoPreviewModalBackdrop.hidden = !open;
        document.body.classList.toggle("settlement-auto-preview-modal-open", open);
        if (autoPreviewModalOpen) autoPreviewModalOpen.setAttribute("aria-expanded", String(open));
    }

    function markAutoPreviewOpenOnce() {
        try {
            window.sessionStorage.setItem(autoPreviewOpenOnceKey, "1");
        } catch (error) {
            // The calculation still works when session storage is unavailable.
        }
    }

    var autoReasonLabels = {
        cohort_not_approved: "Состав заезда ещё не утверждён.",
        resolver_not_configured: "Для этого случая ещё не настроено правило размещения.",
        resident_inactive: "Карточка жильца неактивна.",
        incomplete_authoritative_context: "Не хватает подтверждённых исходных данных.",
        stale_calendar_relation: "Календарное основание устарело.",
        invalid_existing_binding: "Существующее закрепление противоречит текущим данным.",
        no_compatible_place: "Подходящее свободное место не найдено.",
        equal_priority_conflict: "Найдено несколько равноприоритетных вариантов.",
        hard_rule_conflict: "Размещение нарушает обязательное правило.",
        not_approved: "Состав заезда не утверждён.",
        invalid_state: "Операция недоступна в текущем состоянии.",
        stale_source: "Исходные данные изменились. Выполните расчёт заново.",
        concurrent_confirmation: "Результат уже изменён другой операцией.",
        incomplete_result: "Результат расчёта неполон.",
        stale_preview: "Подтверждённый результат устарел. Выполните расчёт заново.",
        incomplete_preview: "Подтверждённый результат неполон.",
        hard_conflict: "Фактическое расселение изменилось и конфликтует с результатом.",
        manual_replacement_confirmation_required: "Нужно отдельно подтвердить замену ручных изменений."
    };
    var autoSourceLabels = {
        binding: "Закрепление",
        equipment: "Техника",
        position: "Должность",
        residual: "Свободный остаток"
    };

    function autoShortCode(code) {
        var parts = String(code || "").split(".");
        return parts[parts.length - 1] || "unknown";
    }

    function autoSetFeedback(message, kind, code) {
        if (!autoFeedback) return;
        autoFeedback.hidden = !message;
        autoFeedback.className = "settlement-auto-feedback" + (kind ? " is-" + kind : "");
        autoFeedback.textContent = "";
        if (!message) return;
        autoFeedback.appendChild(element("strong", "", message));
    }

    function autoSyncButtons() {
        var preview = autoStatePayload && autoStatePayload.preview;
        var canMutate = controlHeld && !autoMutationInFlight;
        if (autoCalculateButton) {
            autoCalculateButton.disabled = !canMutate || !autoStatePayload || autoStatePayload.state === "no_cohort";
        }
        if (autoConfirmButton) {
            autoConfirmButton.hidden = !preview || preview.status !== "draft";
            autoConfirmButton.disabled = !canMutate;
        }
        autoShiftButtons.forEach(function (button) {
            var shiftState = preview && preview.shift_apply && preview.shift_apply[button.dataset.autoApplyShift];
            button.disabled = !canMutate || !shiftState || shiftState.status !== "ready";
        });
        syncPlanInteractivity();
    }

    function autoSummaryCard(label, value, className) {
        var card = element("article", className || "");
        card.appendChild(element("span", "", label));
        card.appendChild(element("strong", "", String(value)));
        return card;
    }

    function autoResidentLabel(resident) {
        var label = resident.name + " · " + resident.kind_label;
        if (resident.organization) label += " · " + resident.organization;
        return label;
    }

    function autoDateLabel(value) {
        if (!value) return "—";
        var parts = String(value).split("-");
        return parts.length === 3 ? parts[2] + "." + parts[1] + "." + parts[0] : value;
    }

    const hasSavedLayout = Boolean(root.querySelector('[data-map-mode-panel="saved"]'));
    const hasReturnLayout = Boolean(root.querySelector("[data-return-layout]"));

    function exportMode() {
        if (activeMapMode === "saved") return "watch";
        if (activeMapMode === "next") return hasReturnLayout ? "return" : showingPreparation ? "next" : "";
        return "";
    }

    const nextPlan = root.querySelector("[data-next-plan]");
    const nextSnapshot = root.querySelector("[data-next-snapshot]");
    let loadingPlan;
    function closeNextSnapshot() {
        loadingPlan?.abort();
        if (!nextPlan) return;
        nextPlan.classList.remove("is-active");
        nextPlan.setAttribute("aria-pressed", "false");
        nextSnapshot.hidden = true;
        nextSnapshot.replaceChildren();
    }
    // Read the incoming watch on demand, including edits made since the page opened.
    nextPlan?.addEventListener("click", async () => {
        if (!showingPreparation || loadingPlan) return;
        if (!nextSnapshot.hidden) {
            setMapMode("next");
            return;
        }
        const controller = new AbortController();
        loadingPlan = controller;
        nextPlan.setAttribute("aria-busy", "true");
        try {
            const response = await fetch(nextPlan.dataset.previewUrl, {
                credentials: "same-origin", cache: "no-store", signal: controller.signal,
            });
            if (!response.ok || response.redirected) throw new Error();
            const fragment = document.createElement("template");
            fragment.innerHTML = await response.text();
            if (controller.signal.aborted || !showingPreparation) return;
            const map = fragment.content.querySelector("[data-preparation-map]");
            if (!map) throw new Error();
            nextSnapshot.replaceChildren(map);
            bindLayoutSearch(map);
            root.dispatchEvent(new CustomEvent("settlement:bind-layout", {detail: map}));
            root.querySelector('[data-map-mode-panel="current"]').hidden = true;
            nextSnapshot.hidden = false;
            nextPlan.classList.add("is-active");
            nextPlan.setAttribute("aria-pressed", "true");
        } catch {
            if (!controller.signal.aborted) showMapNotice("Не удалось открыть план следующей вахты. Обновите карту.", true);
        } finally {
            loadingPlan = null;
            nextPlan.removeAttribute("aria-busy");
        }
    });

    function setMapMode(mode) {
        closeNextSnapshot();
        // Old links with mode=watch point to the active tab. Only an explicit saved link opens the snapshot.
        const nextMode = mode === "saved" && hasSavedLayout ? "saved" : mode === "next" ? "next" : "current";
        if (nextMode !== activeMapMode) {
            if (!panel.hidden) closePanel();
            if (openedResident) closeEmployeePanel(false);
            if (unsettledPanel && !unsettledPanel.hidden) closeUnsettledPanel(false);
        }
        activeMapMode = nextMode;
        const showPreparation = Boolean(preparationFloors && activeMapMode === "next");
        if (showPreparation !== showingPreparation) {
            const previousFloor = floorSections.find(section => !section.hidden);
            const previousScroller = previousFloor?.querySelector(".settlement-floor-scroll");
            const previousLegend = previousFloor?.querySelector("[data-floor-legend-toggle]");
            const scrollPosition = previousScroller && {
                left: previousScroller.scrollLeft,
                top: previousScroller.scrollTop,
                behavior: "instant",
            };
            const source = showPreparation ? preparationFloors.content : currentFloors;
            const target = showPreparation ? currentFloors : preparationFloors.content;
            target.append(...mapList.childNodes);
            mapList.append(source);
            showingPreparation = showPreparation;
            root.toggleAttribute("data-showing-preparation", showingPreparation);
            readMap();
            mapMutation++;
            chosenRoomId = "";
            chosenResidentId = "";
            searchInput.value = state.search = "";
            residentFinder.value = "";
            refreshRoomOptions();
            refreshResidentSearch();
            applyFilters();
            updateShiftConflicts();
            const selectedFloor = floorSections.find(section => !section.hidden);
            if (previousLegend) {
                selectedFloor?.querySelector("[data-floor-legend-toggle]")?.setAttribute(
                    "aria-expanded", previousLegend.getAttribute("aria-expanded")
                );
            }
            if (scrollPosition) {
                selectedFloor?.querySelector(".settlement-floor-scroll")?.scrollTo(scrollPosition);
            }
            root.dispatchEvent(new Event("settlement:map-mode-changed"));
        }
        const currentExcel = root.querySelector("[data-current-excel]");
        fileActions.forEach(function (item) {
            const mode = exportMode();
            item.link.href = mode === "next" ? item.link.dataset.preparationHref : item.current + (mode ? "?mode=" + mode : "");
        });
        const liveDate = root.querySelector("[data-watch-current-date]");
        const arrivalDate = root.querySelector("[data-watch-arrival-date]");
        liveDate.hidden = showingPreparation;
        if (arrivalDate) arrivalDate.hidden = !showingPreparation;
        root.querySelectorAll("[data-unsettled-panel-toggle], [data-external-residents-toggle]").forEach(function (control) {
            control.disabled = showingPreparation && !control.hasAttribute("data-external-residents-toggle");
            control.title = control.disabled ? "Доступно для действующей вахты" : "";
            const count = control.querySelector("[data-unsettled-toggle-count]");
            if (count) {
                if (showingPreparation && count.dataset.actualCount === undefined) {
                    count.dataset.actualCount = count.textContent;
                    count.textContent = "—";
                } else if (!showingPreparation && count.dataset.actualCount !== undefined) {
                    count.textContent = count.dataset.actualCount;
                    delete count.dataset.actualCount;
                }
            }
        });
        root.querySelectorAll("[data-live-list], [data-live-extension-group]").forEach(button => {
            button.hidden = activeMapMode !== "current";
        });
        const preparationQueue = root.querySelector("[data-preparation-queue-open]");
        const watchPeople = root.querySelector("[data-preparation-watch-open]");
        if (watchPeople) {
            watchPeople.hidden = !showingPreparation;
            root.querySelectorAll("[data-watch-group-open]").forEach(button => {
                button.hidden = !showingPreparation;
            });
            root.querySelector("label[for='settlement-resident-finder'] span").textContent = showingPreparation
                ? "Фамилия сотрудника или табельный номер" : "Фамилия жильца или табельный номер во всех общежитиях";
            root.querySelector("[data-resident-search-empty]").textContent = showingPreparation
                ? "Сотрудники не найдены." : "На карте совпадений нет. Для заселения выберите свободную койку.";
        }
        if (preparationQueue) {
            preparationQueue.hidden = !showingPreparation;
            root.querySelector(".settlement-resident-lists [data-unsettled-panel-toggle]").hidden = showingPreparation;
        }
        if (currentExcel) currentExcel.hidden = activeMapMode === "next" && !exportMode();
        const housingWork = root.querySelector("#housing-watch-work");
        if (housingWork) housingWork.hidden = activeMapMode === "next";
        const preparationExtensions = root.querySelector("[data-next-extension-group]");
        if (preparationExtensions) {
            preparationExtensions.hidden = !showingPreparation;
            if (!showingPreparation) preparationExtensions.querySelector("details").open = false;
        }
        if (nextPlan) nextPlan.hidden = !showingPreparation;
        if (watchExtensionDetails) {
            watchExtensionDetails.hidden = activeMapMode === "next";
            if (watchExtensionDetails.hidden) watchExtensionDetails.open = false;
            if (watchExtensionCount) watchExtensionCount.textContent = watchExtensionList.children.length;
        }
        if (watchTemplateButton) watchTemplateButton.hidden = activeMapMode !== "current" && !showingPreparation;
        mapModeButtons.forEach(function (button) {
            if (button.dataset.mapMode === "saved") button.hidden = showingPreparation;
            var active = button.dataset.mapMode === activeMapMode;
            button.classList.toggle("is-active", active);
            button.setAttribute("aria-pressed", String(active));
        });
        mapModePanels.forEach(function (section) {
            section.hidden = section.dataset.mapModePanel !== (showingPreparation ? "current" : activeMapMode);
        });
        clearDragState();
        clearPlanDragState();
        if (activeMapMode !== "current") {
            endMovePicker();
            cancelBedSwap();
            if (activeMapMode === "next" && !showingPreparation && !hasReturnLayout) loadAutoState(autoCohort && autoCohort.value, 0);
        }
    }

    // Previous places share the main map. Only an explicit date confirmation creates the next draft.
    if (returnSetup) {
        const people = root.querySelector("[data-preparation-watch-list]");
        const setupForm = returnSetup.querySelector("form");
        function prepare(resume = "", step = "") {
            people.close();
            setupForm.elements.resume.value = resume;
            setupForm.elements.next_step.value = step;
            if (!returnSetup.open) returnSetup.showModal();
        }
        root.addEventListener("click", event => {
            if (!showingPreparation || returnSetup.open) return;
            const trigger = event.target.closest("[data-preparation-watch-open], [data-watch-group-open]");
            if (trigger) {
                const code = trigger.dataset.watchGroupOpen || "";
                people.querySelectorAll("[data-watch-group]").forEach(group => {
                    group.hidden = group.dataset.watchGroup !== code;
                });
                people.querySelector("#preparation-watch-title").textContent = trigger.dataset.listTitle || "Вне списка заезда";
                people.showModal();
                return;
            }
            const action = event.target.closest("[data-return-start], [data-preparation-bed], [data-room-open], " +
                "[data-preparation-queue-open], [data-preparation-extensions], [data-external-residents-toggle], " +
                "[data-watch-person], [data-watch-switch], [data-watch-template-open]");
            if (!action) return;
            event.preventDefault();
            event.stopImmediatePropagation();
            if (action.hasAttribute("data-preparation-extensions")) prepare("", "extensions");
            else if (action.hasAttribute("data-preparation-queue-open")) prepare("", "excel");
            else if (action.hasAttribute("data-external-residents-toggle")) prepare("guests");
            else if (action.hasAttribute("data-watch-template-open")) prepare("template");
            else if (action.dataset.preparationBed) prepare("bed:" + action.dataset.preparationBed);
            else prepare(action.closest("[data-preparation-watch-row]") ? "outside" : "");
        }, true);
        root.addEventListener("settlement:pick-preparation-person", () => prepare("outside"));
        root.addEventListener("settlement:preparation-move", event => prepare("bed:" + event.detail.source.dataset.bedId));
    }

    function setVacancyFocus(active) {
        root.classList.toggle("is-focusing-vacancies", active);
        vacancyToggle?.setAttribute("aria-pressed", String(active));
    }

    vacancyToggle?.addEventListener("click", function () {
        setVacancyFocus(!root.classList.contains("is-focusing-vacancies"));
    });

    const copyListButton = root.querySelector("[data-max-copy-url]");
    if (copyListButton) {
        const dialog = root.querySelector("[data-max-copy-dialog]");
        const field = dialog.querySelector("textarea");
        let pending;
        dialog.querySelector("button").addEventListener("click", () => dialog.close());
        dialog.addEventListener("close", () => { field.value = ""; });
        function updateCopyHint() {
            const mode = exportMode();
            const scope = mode === "next" ? "только комнаты с назначениями следующей вахты"
                : mode === "return" ? "только комнаты с назначениями по прежним местам"
                : "только фактически заселённые в действующей вахте";
            copyListButton.title = "Скопировать для МАКС — " + scope;
        }
        updateCopyHint();
        root.addEventListener("settlement:map-mode-changed", () => {
            pending?.abort();
            updateCopyHint();
        });

        copyListButton.addEventListener("click", async () => {
            if (pending) return;
            const mode = exportMode();
            const planned = mode === "next" || mode === "return";
            const url = copyListButton.dataset.maxCopyUrl + (planned ? "?mode=" + mode : "");
            pending = new AbortController();
            copyListButton.disabled = true;
            copyListButton.setAttribute("aria-busy", "true");
            try {
                const response = await fetch(url, {
                    cache: "no-store", credentials: "same-origin", signal: pending.signal,
                    headers: {Accept: "application/json"},
                });
                if (response.status === 403 || response.redirected) {
                    showMapNotice("Нет доступа к списку. Войдите в приложение заново.", true);
                    return;
                }
                if (!response.ok) throw new Error();
                const {text} = await response.json();
                if (pending.signal.aborted || exportMode() !== mode) return;
                if (typeof text !== "string") throw new Error();
                if (!text.trim()) {
                    showMapNotice(planned ? "В плане пока нет назначенных коек." : "Заселённых мест пока нет.");
                    return;
                }
                try {
                    await navigator.clipboard.writeText(text);
                } catch {
                    if (pending.signal.aborted) return;
                    field.value = text;
                    dialog.showModal();
                    field.focus();
                    field.select();
                    return;
                }
                if (!pending.signal.aborted) showMapNotice("Список скопирован. Вставьте его в группу МАКС.");
            } catch {
                if (!pending.signal.aborted) showMapNotice("Не удалось получить список. Повторите копирование.", true);
            } finally {
                pending = null;
                copyListButton.disabled = false;
                copyListButton.removeAttribute("aria-busy");
            }
        });
    }

    if (watchTemplateButton) {
        const dialog = root.querySelector("[data-watch-template-dialog]");
        const form = dialog.querySelector("form");
        const name = form.elements.namedItem("name");
        const period = form.elements.namedItem("period_id");
        const save = form.querySelector("button[type='submit']");
        const close = dialog.querySelector("[data-watch-template-close]");
        const result = dialog.querySelector("[data-watch-template-result]");
        const receipt = dialog.querySelector("[data-watch-template-receipt]");
        const heading = dialog.querySelector("h2");
        let templateUrl = form.action;
        const formTitle = heading.textContent;
        const history = dialog.querySelector("[data-watch-template-history]");
        const list = history.querySelector("ul");
        let workDate;
        let loading = 0;

        function templateLink(template) {
            const link = element("a", "", template.name + " · " + template.saved_at);
            link.href = template.url;
            return link;
        }

        watchTemplateButton.addEventListener("click", async function () {
            const request = ++loading;
            templateUrl = form.action + (showingPreparation ? "?mode=next" : "");
            heading.textContent = formTitle;
            form.hidden = false;
            receipt.hidden = true;
            save.disabled = true;
            history.hidden = true;
            period.parentElement.hidden = true;
            name.value = "";
            result.textContent = "Загружаем…";
            dialog.showModal();
            try {
                const response = await fetch(templateUrl, {cache: "no-store"});
                if (!response.ok) throw new Error("Не удалось загрузить шаблоны. Откройте окно заново.");
                const data = await response.json();
                if (request !== loading || !dialog.open) return;
                workDate = data.work_date;
                form.dataset.preparationRevision = data.preparation_revision ?? "";
                name.value = data.default_name;
                period.replaceChildren(new Option("Без привязки к календарю", ""));
                data.periods.forEach(item => period.add(new Option(item.name, item.id)));
                if (data.periods.length === 1) period.selectedIndex = 1;
                period.parentElement.hidden = data.periods.length === 0;
                list.replaceChildren(...data.recent.map(function (item) {
                    const row = element("li", "");
                    row.append(templateLink(item));
                    return row;
                }));
                history.hidden = data.recent.length === 0;
                result.textContent = "";
                save.disabled = false;
            } catch (error) {
                if (request === loading) result.textContent = error.message;
            }
        });
        close.addEventListener("click", () => dialog.close());
        receipt.querySelector("[data-template-done]").addEventListener("click", () => dialog.close());
        dialog.addEventListener("cancel", event => { if (close.disabled) event.preventDefault(); });
        form.addEventListener("submit", async function (event) {
            event.preventDefault();
            if (save.disabled) return;
            save.disabled = close.disabled = true;
            name.disabled = period.disabled = true;
            save.textContent = "Сохраняем…";
            result.textContent = "";
            try {
                const response = await fetch(templateUrl, {
                    method: "POST",
                    headers: {"Content-Type": "application/json", "X-CSRFToken": csrfToken()},
                    body: JSON.stringify({
                        name: name.value, period_id: period.value ? Number(period.value) : null, work_date: workDate,
                        preparation_revision: form.dataset.preparationRevision
                    })
                });
                const data = await response.json().catch(() => null);
                if (!data) throw new Error("Сервер не подтвердил сохранение. Попробуйте ещё раз.");
                if (!response.ok) throw new Error(data.error || "Не удалось сохранить шаблон.");
                receipt.querySelector("[data-template-name]").textContent = data.template.name;
                receipt.querySelector("[data-template-stats]").textContent = data.template.saved_at +
                    " · Занятых коек " + data.occupied_beds + " · Коек с отметками " + data.marked_beds;
                receipt.querySelector("[data-template-link]").href = data.template.url;
                heading.textContent = data.created ? "Шаблон сохранён" : "Этот шаблон уже сохранён";
                form.hidden = history.hidden = true;
                receipt.hidden = false;
                dialog.scrollTop = 0;
                heading.focus();
            } catch (error) {
                result.textContent = error instanceof TypeError ? "Нет ответа от сервера. Проверьте связь и повторите сохранение." : error.message;
            } finally {
                name.disabled = period.disabled = close.disabled = false;
                save.disabled = form.hidden;
                save.textContent = "Сохранить шаблон";
            }
        });
    }

    function planResidentCard(row) {
        var card = element("article", "settlement-plan-resident");
        card.dataset.planResident = String(row.resident.id);
        card.dataset.planEditable = String(Boolean(row.editable));
        card.dataset.planDraggable = String(Boolean(row.editable && !row.excluded));
        card.dataset.planApplied = String(Boolean(row.shift_applied));
        card.dataset.planResidentName = row.resident.name;
        var heading = element("div", "settlement-plan-resident-heading");
        heading.appendChild(element("strong", "", row.resident.name));
        heading.appendChild(window.settlementPersonnelNumber(row.resident.personnel_number));
        heading.appendChild(element("span", "settlement-plan-shift", row.work_shift_label));
        card.appendChild(heading);
        if (row.manually_changed) {
            card.appendChild(element("small", "settlement-plan-manual", "Изменено вручную"));
        }
        if (row.original_place) {
            card.appendChild(element("small", "", "Исходное место: " + row.original_place));
        }
        if (row.shift_applied) {
            card.appendChild(element("small", "settlement-plan-readonly", "Смена уже применена. Используйте переселение на карте текущей вахты."));
        }
        var actions = element("div", "settlement-plan-resident-actions");
        if (!row.shift_applied && !row.excluded) {
            var exclude = element("button", "", "Исключить из плана");
            exclude.type = "button";
            exclude.dataset.planExclude = String(row.resident.id);
            actions.appendChild(exclude);
        }
        if (row.can_restore) {
            var restore = element("button", "", "Вернуть исходное решение");
            restore.type = "button";
            restore.dataset.planRestore = String(row.resident.id);
            actions.appendChild(restore);
        }
        if (actions.children.length) card.appendChild(actions);
        return card;
    }

    function renderPlanList(container, title, rows, kind) {
        if (!container) return;
        container.replaceChildren();
        var section = element("section", "settlement-plan-side-list is-" + kind);
        section.appendChild(element("h3", "", title));
        if (!rows.length) {
            section.appendChild(element("p", "settlement-plan-list-empty", "Список пуст."));
        }
        rows.forEach(function (row) {
            var card = planResidentCard(row);
            card.appendChild(element("p", "settlement-plan-reason", row.reason));
            section.appendChild(card);
        });
        container.appendChild(section);
    }

    function renderPlanHistory(rows) {
        if (!planHistory) return;
        planHistory.replaceChildren();
        var section = element("section", "settlement-plan-history");
        section.appendChild(element("h3", "", "История точечных изменений"));
        if (!rows.length) {
            section.appendChild(element("p", "settlement-plan-list-empty", "Ручных изменений ещё нет."));
        }
        rows.forEach(function (row) {
            var item = element("article", "settlement-plan-history-item");
            item.appendChild(element("strong", "", row.action + " · " + row.resident));
            item.appendChild(window.settlementPersonnelNumber(row.personnel_number));
            item.appendChild(element("span", "", row.work_shift));
            item.appendChild(element("span", "", row.previous_place + " → " + row.new_place));
            item.appendChild(element("small", "", row.actor + " · " + new Date(row.created_at).toLocaleString("ru-RU")));
            item.appendChild(element("p", "", "Причина: " + row.reason));
            section.appendChild(item);
        });
        planHistory.appendChild(section);
    }

    function renderPlanMap(preview) {
        if (!planMap) return;
        planMap.replaceChildren();
        var plan = preview && preview.effective_plan;
        if (planLists) planLists.hidden = !plan;
        if (!plan) {
            if (planStatus) {
                planStatus.textContent = preview && preview.status === "draft"
                    ? "Подтвердите рассчитанный план, чтобы открыть плановую карту."
                    : "Нет утверждённого состава заезда или подтверждённого плана.";
            }
            return;
        }
        if (planStatus) {
            planStatus.textContent = controlHeld
                ? "Переместить в плане: перетащите жильца на нужную койку и укажите причину."
                : "План доступен для просмотра. Начните работу, чтобы вносить изменения.";
        }
        var placementsByBed = {};
        plan.placements.forEach(function (row) {
            placementsByBed[String(row.target_physical_bed_id)] = row;
        });
        plan.rooms.forEach(function (room) {
            var roomCard = element("article", "settlement-plan-room");
            roomCard.dataset.planRoom = room.stable_id;
            roomCard.dataset.dormitory = room.dormitory;
            roomCard.dataset.floor = String(room.floor);
            roomCard.appendChild(element("h3", "", room.display));
            var bedList = element("div", "settlement-plan-beds");
            room.beds.forEach(function (bed) {
                var bedNode = element("div", "settlement-plan-bed");
                bedNode.dataset.planBed = bed.stable_id;
                bedNode.dataset.targetCalendarSlotId = String(bed.target_calendar_slot_id || "");
                bedNode.dataset.targetPhysicalBedId = String(bed.target_physical_bed_id || "");
                bedNode.classList.toggle("is-unavailable", !bed.target_calendar_slot_id);
                bedNode.appendChild(element("span", "settlement-plan-bed-label", "Койка " + bed.display));
                var placement = placementsByBed[String(bed.target_physical_bed_id)];
                if (placement) bedNode.appendChild(planResidentCard(placement));
                bedList.appendChild(bedNode);
            });
            roomCard.appendChild(bedList);
            planMap.appendChild(roomCard);
        });
        renderPlanList(planUnresolved, "Требуют проверки", plan.unresolved, "unresolved");
        renderPlanList(planExcluded, "Исключены из плана", plan.excluded, "excluded");
        renderPlanHistory(plan.history);
        syncPlanInteractivity();
        applyFilters();
    }

    function syncPlanInteractivity() {
        root.querySelectorAll("[data-plan-resident]").forEach(function (card) {
            var editable = card.dataset.planEditable === "true";
            var allowed = controlHeld && editable && !autoMutationInFlight;
            if (allowed && card.dataset.planDraggable === "true") {
                card.setAttribute("draggable", "true");
            } else {
                card.removeAttribute("draggable");
            }
            card.querySelectorAll("button").forEach(function (button) {
                button.disabled = !allowed;
            });
        });
        root.querySelectorAll("[data-plan-bed]").forEach(function (bed) {
            bed.classList.toggle(
                "is-drop-disabled",
                !controlHeld || autoMutationInFlight || !bed.dataset.targetCalendarSlotId
            );
        });
    }

    function clearPlanDragState() {
        root.querySelectorAll(".is-plan-drag-source, .is-plan-drop-target").forEach(function (node) {
            node.classList.remove("is-plan-drag-source", "is-plan-drop-target");
        });
        planDragSource = null;
    }

    function askPlanReason() {
        var value = window.prompt("Причина изменения");
        if (value === null) return null;
        value = String(value).trim();
        if (!value) {
            if (planStatus) planStatus.textContent = "Причина изменения обязательна.";
            return null;
        }
        return value;
    }

    function runPlanCorrection(url, payload) {
        if (!controlHeld || autoMutationInFlight) return;
        if (planStatus) planStatus.textContent = "Сохраняем точечное изменение…";
        runAutoMutation(url, payload)
            .then(function (body) {
                if (!body) return null;
                return loadAutoState(autoCohort && autoCohort.value, 0);
            })
            .catch(function (error) {
                if (planStatus) planStatus.textContent = error.message || "Изменение не сохранено.";
            });
    }

    function renderAutoShiftState(preview) {
        if (!autoShiftActions) return;
        autoShiftActions.hidden = !preview;
        ["night", "day"].forEach(function (workShift) {
            var state = preview && preview.shift_apply && preview.shift_apply[workShift];
            var card = root.querySelector('[data-auto-shift-card="' + workShift + '"]');
            var message = root.querySelector('[data-auto-shift-message="' + workShift + '"]');
            var counts = root.querySelector('[data-auto-shift-counts="' + workShift + '"]');
            if (!card || !message || !counts) return;
            card.className = state ? "is-" + state.status : "is-not-ready";
            counts.hidden = true;
            counts.textContent = "";
            if (!state || state.status === "not_ready") {
                message.textContent = "Сначала подтвердите актуальный результат.";
            } else if (state.status === "too_early") {
                message.textContent = "Можно применить не раньше " + autoDateLabel(state.allowed_date) + ".";
            } else if (state.status === "ready") {
                message.textContent = "Готово к применению с " + autoDateLabel(state.allowed_date) + ".";
            } else if (state.status === "applied") {
                message.textContent = "Применено " + new Date(state.applied_at).toLocaleString("ru-RU") + ".";
                counts.hidden = false;
                [["Создано", state.counts.created], ["Сохранено", state.counts.reused], ["Заменено автоматически", state.counts.replaced_auto], ["Заменено вручную", state.counts.replaced_manual], ["Без места", state.counts.unresolved]].forEach(function (row) {
                    counts.appendChild(autoSummaryCard(row[0], row[1]));
                });
            }
        });
    }

    function renderAutoPreview(preview) {
        if (!autoStage || !autoResult) return;
        autoStage.textContent = "";
        autoResult.textContent = "";
        if (!preview) {
            autoStage.appendChild(element("p", "settlement-auto-preview-empty", "Расчёт ещё не выполнен. Выберите состав и запустите расчёт."));
            renderAutoShiftState(null);
            autoSyncButtons();
            return;
        }
        var statusLabels = {draft: "Черновик", confirmed: "Подтверждён", superseded: "Заменён"};
        var heading = element("div", "settlement-auto-run-heading");
        var title = element("div", "");
        title.appendChild(element("strong", "", "Расчёт № " + preview.version));
        title.appendChild(element("span", "", "Создан " + new Date(preview.created_at).toLocaleString("ru-RU") + " · " + preview.created_by));
        heading.appendChild(title);
        heading.appendChild(element("span", "settlement-auto-status is-" + preview.status, statusLabels[preview.status] || preview.status));
        autoStage.appendChild(heading);
        var summary = element("section", "settlement-auto-preview-summary");
        summary.appendChild(autoSummaryCard("Участников", preview.member_count));
        summary.appendChild(autoSummaryCard("Размещено", preview.placement_count, "is-success"));
        summary.appendChild(autoSummaryCard("Без места", preview.unresolved_count, preview.unresolved_count ? "is-conflict" : ""));
        autoStage.appendChild(summary);
        if (preview.stale) {
            autoSetFeedback("Результат устарел. Выполните расчёт заново.", "warning", "settlement.preview.stale_source");
        }
        if (preview.placements.length) {
            var placed = element("section", "settlement-auto-list");
            placed.appendChild(element("h3", "", "Предлагаемое размещение"));
            preview.placements.forEach(function (row) {
                var item = element("article", "settlement-auto-row");
                var copy = element("div", "");
                copy.appendChild(element("strong", "", autoResidentLabel(row.resident)));
                copy.appendChild(window.settlementPersonnelNumber(row.resident.personnel_number));
                copy.appendChild(element("span", "", row.room + " · койка " + row.bed));
                copy.appendChild(element("small", "", row.arrival_at + " — " + row.departure_at));
                item.appendChild(copy);
                item.appendChild(element("b", "", autoSourceLabels[row.source] || row.source));
                placed.appendChild(item);
            });
            autoResult.appendChild(placed);
        }
        if (preview.unresolved.length) {
            var unresolved = element("section", "settlement-auto-list is-unresolved");
            unresolved.appendChild(element("h3", "", "Пока без места"));
            preview.unresolved.forEach(function (row) {
                var item = element("article", "settlement-auto-row");
                var copy = element("div", "");
                copy.appendChild(element("strong", "", autoResidentLabel(row.resident)));
                copy.appendChild(window.settlementPersonnelNumber(row.resident.personnel_number));
                copy.appendChild(element("span", "", row.reason || "Требуется уточнение данных."));
                item.appendChild(copy);
                unresolved.appendChild(item);
            });
            autoResult.appendChild(unresolved);
        }
        renderAutoShiftState(preview);
        renderPlanMap(preview);
        autoSyncButtons();
    }

    function renderAutoState(payload) {
        autoStatePayload = payload;
        if (autoLoading) autoLoading.hidden = true;
        if (autoEmpty) autoEmpty.hidden = payload.state !== "no_cohort";
        if (autoContent) autoContent.hidden = payload.state === "no_cohort";
        if (payload.state === "no_cohort") {
            renderPlanMap(null);
            autoSyncButtons();
            return;
        }
        if (autoCohort) {
            var selected = String(payload.selected_cohort_id || "");
            autoCohort.textContent = "";
            payload.cohorts.forEach(function (cohort) {
                var period = cohort.watch_period;
                var option = new Option(
                    period.name + " · " + period.starts_on + " — " + period.ends_on + " · v" + cohort.version + " · " + cohort.member_count + " чел.",
                    String(cohort.id),
                    false,
                    String(cohort.id) === selected
                );
                autoCohort.appendChild(option);
            });
        }
        renderAutoPreview(payload.preview);
    }

    function autoResponseError(response, payload) {
        var error = new Error(payload && payload.error ? payload.error : "Не удалось выполнить операцию авторасселения.");
        error.code = payload && payload.code ? payload.code : "";
        error.details = payload && payload.details ? payload.details : {};
        error.httpStatus = response.status;
        error.status = payload && payload.status ? payload.status : "";
        return error;
    }

    function loadAutoState(cohortId, retryCount) {
        if (!root.dataset.autoStateUrl) return Promise.resolve();
        var sequence = ++autoReadSequence;
        if (autoLoading) autoLoading.hidden = false;
        var url = root.dataset.autoStateUrl;
        if (cohortId) url += "?cohort_id=" + encodeURIComponent(cohortId);
        return fetch(url, {credentials: "same-origin", headers: {"X-Requested-With": "XMLHttpRequest"}})
            .then(function (response) {
                return response.json().then(function (payload) {
                    if (!response.ok || !payload.ok) throw autoResponseError(response, payload);
                    return payload;
                });
            })
            .then(function (payload) {
                if (sequence !== autoReadSequence) return;
                autoSetFeedback("", "", "");
                renderAutoState(payload);
            })
            .catch(function (error) {
                if (sequence !== autoReadSequence) return;
                if ((retryCount || 0) < 1 && !error.httpStatus) {
                    return loadAutoState(cohortId, (retryCount || 0) + 1);
                }
                if (autoLoading) autoLoading.hidden = true;
                autoSetFeedback(error.message || "Не удалось загрузить состояние авторасселения.", "error", error.code || "network_error");
            });
    }

    function runAutoMutation(url, payload) {
        if (autoMutationInFlight || !controlHeld) return Promise.resolve(null);
        autoMutationInFlight = true;
        autoSyncButtons();
        return fetch(url, {
            method: "POST",
            credentials: "same-origin",
            headers: {"Content-Type": "application/json", "X-CSRFToken": csrfToken(), "X-Requested-With": "XMLHttpRequest"},
            body: JSON.stringify(payload)
        })
            .then(function (response) {
                return response.json().then(function (body) {
                    if (!response.ok || !body.ok) throw autoResponseError(response, body);
                    return body;
                });
            })
            .then(function (body) {
                if (body && body.preview && autoStatePayload) {
                    autoStatePayload.preview = body.preview;
                    renderAutoPreview(body.preview);
                }
                autoSetFeedback("Операция выполнена.", "success", "");
                return body;
            })
            .catch(function (error) {
                if (String(error.code).indexOf("settlement.control.") === 0) {
                    setControlState(error.status === "busy" ? "busy" : "lost", error.message);
                }
                autoSetFeedback(autoReasonLabels[autoShortCode(error.code)] || error.message, error.httpStatus === 409 ? "warning" : "error", error.code || "network_error");
                throw error;
            })
            .finally(function () {
                autoMutationInFlight = false;
                autoSyncButtons();
            });
    }

    function calculateAutoPreview() {
        if (!autoCohort || !autoCohort.value) return;
        autoSetFeedback("Выполняем расчёт…", "progress", "");
        runAutoMutation(root.dataset.autoCreateUrl, {cohort_id: Number(autoCohort.value)}).catch(function () {});
    }

    function confirmAutoPreview() {
        var preview = autoStatePayload && autoStatePayload.preview;
        if (!preview || !window.confirm("Подтвердить результат? Он будет зафиксирован, но фактическая карта ещё не изменится.")) return;
        autoSetFeedback("Фиксируем результат…", "progress", "");
        runAutoMutation(root.dataset.autoConfirmUrl, {run_id: preview.id}).catch(function () {});
    }

    function applyAutoPreviewShift(workShift, confirmReplaceManual) {
        var preview = autoStatePayload && autoStatePayload.preview;
        var shiftState = preview && preview.shift_apply && preview.shift_apply[workShift];
        if (!preview || !shiftState || shiftState.status !== "ready") return;
        var label = workShift === "night" ? "ночную" : "дневную";
        if (!confirmReplaceManual && !window.confirm("Применить " + label + " смену к карте фактического расселения?")) return;
        autoSetFeedback("Применяем " + label + " смену…", "progress", "");
        var url = workShift === "night" ? root.dataset.autoApplyNightUrl : root.dataset.autoApplyDayUrl;
        runAutoMutation(url, {run_id: preview.id, confirm_replace_manual: Boolean(confirmReplaceManual)})
            .then(function (body) {
                if (!body) return;
                markAutoPreviewOpenOnce();
                window.setTimeout(function () { window.location.reload(); }, 700);
            })
            .catch(function (error) {
                if (autoShortCode(error.code) !== "manual_replacement_confirmation_required") return;
                var count = Number(error.details.manual_occupancy_count || 0);
                var message = "Будет заменено ручных размещений: " + count + ".\n\nРучные изменения сохранятся в истории. Изменения затронут только выбранный период и смену.";
                if (window.confirm(message + "\n\nЗаменить ручные изменения и применить?")) {
                    applyAutoPreviewShift(workShift, true);
                }
            });
    }

    function consumeAutoPreviewOpenOnce() {
        try {
            if (window.sessionStorage.getItem(autoPreviewOpenOnceKey) !== "1") return false;
            window.sessionStorage.removeItem(autoPreviewOpenOnceKey);
            return true;
        } catch (error) {
            return false;
        }
    }

    function closeEmployeePanel(restoreFocus = true) {
        if (!employeePanel || !employeePanelBackdrop) return;
        residentCardRequest += 1;
        openedResident = null;
        employeePanel.hidden = true;
        employeePanel.setAttribute("aria-hidden", "true");
        employeePanelBackdrop.hidden = true;
        if (restoreFocus && residentSourceBed?.isConnected) residentSourceBed.focus({preventScroll: true});
        residentSourceBed = null;
    }

    function residentInput(name, value, {type = "text", maxLength, required = false} = {}) {
        var input = document.createElement("input");
        input.name = name;
        input.type = type;
        input.value = value || "";
        input.required = required;
        if (maxLength) input.maxLength = maxLength;
        return input;
    }

    function assignmentIssue(warning) {
        const advice = {
            "Не назначены техника и смена": "Попросите замначальника участка указать в расстановке смену и машину. Если сотрудник работает без техники, это тоже нужно отметить.",
            "Не назначена техника": "Смена известна. Попросите замначальника участка указать в расстановке машину или работу без техники.",
            "Не указана смена": "Уточните у замначальника участка, работает ли сотрудник днём или ночью.",
            "Смена требует уточнения": "Уточните у замначальника участка смену для работы без техники.",
            "Найдено несколько назначений": "Попросите замначальника участка сверить назначения и оставить верное в расстановке.",
            "Сверьте назначение техники с новой сменой": "Смена жильца и смена на технике различаются. Сверьте обе с замначальником участка и исправьте ошибочное назначение."
        };
        return {
            title: warning,
            text: advice[warning] || "Уточните назначение у замначальника участка и сверьте расстановку.",
            assignment: true,
            missingShift: ["Не назначены техника и смена", "Не указана смена", "Смена требует уточнения"].includes(warning)
        };
    }

    function placementIssues(beds, planned) {
        const issues = [];
        const seen = new Set();
        for (const bed of beds) {
            const conflict = bed.dataset.shiftConflict;
            const block = bed.closest("[data-bed-block-size]");
            if (conflict && block && !seen.has(block)) {
                seen.add(block);
                const places = Array.from(block.querySelectorAll("[data-bed]"))
                    .filter(item => item.dataset.shiftConflict && item.dataset.shiftLabel === bed.dataset.shiftLabel)
                    .map(item => item.dataset.bedNumber);
                const action = planned ? "нажмите «Сменить койку в плане» у одного из жильцов" :
                    "переселите одного из жильцов или обменяйте койки";
                issues.push({
                    title: conflict,
                    text: "Сверьте смены на койках " + places.join(", ") + ". Если всё верно, " + action +
                        ". В каждом блоке должно остаться не больше двух человек в одну смену."
                });
            }
            const exception = bed.dataset.categoryException;
            if (!exception) continue;
            const reason = exception.replace(/^Заселено с исключением\.\s*/, "");
            const shiftOnly = reason === "Официальная смена сотрудника требует уточнения в расстановке.";
            const missingCategory = reason.includes("Уточните категорию кадровой должности");
            let title = "Заселение с исключением";
            let text = reason;
            if (shiftOnly) {
                text = "При заселении не подтвердили смену. Сверьте её с замначальником участка.";
            } else if (missingCategory) {
                text = "Не у всех жильцов определена категория. Попросите кадровую службу проверить должности жильцов.";
            } else if (reason.includes("предназначена для ИТР")) {
                title = "Рабочий в комнате для ИТР";
                text = "Если исключение больше не нужно, подберите комнату для рабочих.";
            } else if (reason.includes("Рабочих и ИТР")) {
                title = "Рабочие и ИТР в одной комнате";
                text = "Сверьте категории жильцов. Если исключение больше не нужно, подберите комнату для той же категории.";
            }
            issues.push({
                title: title + " · " + bed.dataset.bedNumber, text,
                details: !shiftOnly && text !== reason ? reason : ""
            });
        }
        return issues;
    }

    // Polling must not collapse details, interrupt editing or repeatedly announce the same issue.
    const issueSignatures = new WeakMap();
    function showIssues(container, issues) {
        const signature = JSON.stringify(issues);
        if (issueSignatures.get(container) === signature) return;
        issueSignatures.set(container, signature);
        container.hidden = !issues.length;
        container.replaceChildren(...issues.map(issue => {
            const row = element("div", "settlement-map-issue" + (issue.assignment ? " is-assignment" : ""));
            const icon = element("span", "settlement-map-issue-icon", "!");
            icon.setAttribute("aria-hidden", "true");
            row.append(icon, element("strong", "", issue.title), element("span", "", issue.text));
            if (issue.details) {
                const details = element("details");
                details.append(element("summary", "", "Причина исключения"), element("span", "", issue.details));
                row.appendChild(details);
            }
            if (issue.editShift) {
                const edit = element("button", "settlement-bed-prep-secondary", "Указать смену");
                edit.type = "button";
                edit.addEventListener("click", () => {
                    residentEditForm.querySelector("[data-resident-shift]").open = true;
                    residentEditForm.querySelector("[data-watch-shift-choices] input")?.focus();
                });
                row.appendChild(edit);
            }
            return row;
        }));
    }

    window.settlementRoomIssues = function (container, room, bed, planned = false) {
        showIssues(container, placementIssues(bed ? [bed] : room.querySelectorAll("[data-bed]"), planned));
    };

    function showResidentIssues(resident, bed, editing) {
        const issues = placementIssues(bed ? [bed] : [], false);
        const warning = resident.work_assignment?.assignment_warning;
        const schedule = resident.watch_shift_edit;
        if (warning) {
            const issue = assignmentIssue(warning);
            if (!issues.length && bed) issue.text = "Койка закреплена. " + issue.text;
            if (issue.missingShift && resident.editable && schedule && controlHeld) {
                if (schedule.unavailable_reason) issue.text += " " + schedule.unavailable_reason;
                else if (schedule.periods?.length || schedule.until_checkout || schedule.until_move_out) {
                    issue.editShift = !editing;
                }
            }
            issues.push(issue);
        }
        showIssues(residentIssues, editing ? [] : issues);
    }

    function updateResidentWorkFields(assignment = {}) {
        var values = {
            shift: [assignment.tooltip_shift_label || assignment.shift_label || "Не указана",
                assignment.work_caption === "Техника" && assignment.work_label].filter(Boolean).join(" · "),
            equipment: assignment.work_caption === "Техника" ? assignment.work_label : ""
        };
        employeePanelBody.querySelectorAll("[data-resident-work]").forEach(function (field) {
            var value = values[field.dataset.residentWork];
            field.textContent = value || "";
            field.hidden = field.previousElementSibling.hidden = !value;
        });
    }

    function addStayTimeControl(field, fillNow = false) {
        const clock = new Intl.DateTimeFormat("sv-SE", {
            timeZone: "Asia/Vladivostok", year: "numeric", month: "2-digit", day: "2-digit",
            hour: "2-digit", minute: "2-digit", hourCycle: "h23"
        });
        const now = element("button", "settlement-bed-prep-secondary", "Сейчас");
        now.type = "button";
        now.title = "Подставить текущее время по Владивостоку";
        const currentTime = () => clock.format(new Date()).replace(" ", "T");
        if (fillNow) field.value = currentTime();
        now.addEventListener("click", function () {
            field.value = currentTime();
            field.dispatchEvent(new Event("input", {bubbles: true}));
        });
        field.after(now);
        window.settlementTimes?.mount(field, fillNow ? "checkout" : "arrival", {
            after: now, bedStart: openedResident?.stay_edit?.bed_start, busy: () => residentCardSaving
        });
    }

    function clearStayConflict() {
        employeePanelBody.querySelector("[data-stay-conflict]")?.remove();
        residentEditForm.querySelector("[type=submit]").textContent = "Сохранить";
    }

    function showStayConflict(message, conflict) {
        clearStayConflict();
        const panel = element("section", "settlement-stay-conflict");
        panel.dataset.stayConflict = "";
        panel.tabIndex = -1;
        panel.setAttribute("role", "alert");
        panel.append(element("strong", "", message));
        for (const row of conflict.rows) panel.append(element("div", "", row));
        let target = panel;
        if (conflict.token) {
            const time = document.createElement("input");
            time.id = "resident-handover-time";
            time.type = "datetime-local";
            time.min = conflict.min;
            time.max = conflict.max;
            time.required = true;
            const label = element("label", "", "Дата и время передачи койки");
            label.htmlFor = time.id;
            const hint = element("div", "", conflict.range);
            hint.id = "resident-handover-hint";
            time.setAttribute("aria-describedby", hint.id);
            const confirm = element("label", "settlement-checkout-confirm");
            const check = document.createElement("input");
            check.type = "checkbox";
            check.required = true;
            const offer = conflict.offer;
            if (offer?.release) {
                const label = offer.shift === "night" ? "Ночная смена" : "Дневная смена";
                const local = value => value.slice(0, 10).split("-").reverse().join(".") + " " + value.slice(11);
                panel.append(element("div", "", label + " · освобождение " + local(offer.release)
                    + " · автобус " + local(offer.bus) + ". Если время отличается, исправьте его."));
                time.value = offer.release;
            }
            check.disabled = !time.validity.valid;
            time.addEventListener("input", function () {
                check.checked = false;
                check.disabled = !time.validity.valid;
            });
            confirm.append(check, "Подтверждаю передачу койки в указанное время");
            panel.dataset.token = conflict.token;
            residentEditForm.querySelector("[type=submit]").textContent = "Сохранить передачу и заезд";
            panel.append(element("div", "", conflict.planned_only
                ? "Укажите, когда жилец освободил койку. Плановый выезд сохранится."
                : "Если жилец освободил койку перед сменой, укажите этот момент. Его выезд с вахты сохранится."),
                label, time, hint, confirm);
            if (conflict.choices?.length) {
                window.settlementTimes?.mount(time, "handover", {
                    choices: conflict.choices, min: conflict.min, max: conflict.max, busy: () => residentCardSaving
                });
            }
            target = time;
        }
        employeePanelBody.append(panel);
        target.focus({preventScroll: true});
        panel.scrollIntoView({block: "center"});
    }

    function residentWatchShiftChange(watch, form, initialShift, initialDate) {
        if (!watch || !form.watch_shift_type || !form.watch_shift_start) return null;
        const periodId = watch.until_checkout || watch.until_move_out ? null :
            Number(form.watch_shift_period || watch.watch_id);
        if (form.watch_shift_type === initialShift && form.watch_shift_start === initialDate &&
            periodId === watch.watch_id) return null;
        return {
            watch_id: periodId, expected_revision: watch.revision,
            effective_on: form.watch_shift_start, shift_type: form.watch_shift_type
        };
    }

    function renderResidentPanel(resident, checkout = false) {
        if (!employeePanelBody || !employeePanelTitle) return;
        employeePanelTitle.textContent = resident.full_name;
        employeePanelBody.replaceChildren();
        const editable = resident.editable && controlHeld;
        const stay = editable && resident.stay_edit;
        const submit = residentEditForm.querySelector("[type=submit]");
        submit.textContent = "Сохранить";
        residentEditForm.dataset.mode = checkout ? "checkout" : editable ? "ready" : "read";
        residentCardActions.hidden = !checkout;
        const heading = element("div", "settlement-resident-location");
        heading.append(window.settlementPersonnelNumber(resident.personnel_number));
        if (resident.residence) {
            const place = element("strong", "", resident.residence.replace(/ \(KIS[^)]+\)$/, ""));
            place.title = resident.residence;
            heading.append(place);
        }
        employeePanelBody.append(heading);
        if (checkout) {
            const time = residentInput("checkout_at", "", {type: "datetime-local", required: true});
            const rows = [["Фактический выезд", "", time, "settlement-stay-time"]];
            if (stay.checkout_reason_required) {
                rows.push(["Причина выезда", "", residentInput("checkout_reason", "", {required: true, maxLength: 255})]);
            }
            employeePanelBody.append(element("p", "settlement-resident-warning",
                "Койка освободится в указанное время по Владивостоку. Если жилец уехал раньше, исправьте время."),
                residentDetails(rows));
            addStayTimeControl(time, true);
        } else {
            if (resident.stay_period) renderStay(resident, stay);
            renderResidentShift(resident, editable);
            renderResidentProfile(resident, editable);
        }
        updateResidentWorkFields(resident.work_assignment);
        syncResidentCardControls();
    }

    function residentDetails(fields) {
        const details = element("dl", "settlement-employee-panel-details");
        fields.forEach(function (row) {
            var [label, value, input, cssClass, workField] = row;
            var term = element("dt", "");
            var definition = element("dd", cssClass || "");
            if (input && input.hasAttribute("data-watch-shift-choices")) {
                term.id = "resident-card-shift-label";
                term.textContent = label;
                definition.appendChild(input);
            } else if (input) {
                input.id = "resident-card-" + input.name;
                var labelElement = element("label", "", label);
                labelElement.htmlFor = input.id;
                term.appendChild(labelElement);
                definition.appendChild(input);
            } else if (label === "Табельный номер") {
                term.textContent = label;
                definition.append(window.settlementPersonnelNumber(resident.personnel_number, {label: false}));
            } else {
                term.textContent = label;
                definition.textContent = value;
            }
            if (workField) definition.dataset.residentWork = workField;
            details.append(term, definition);
        });
        return details;
    }

    function residentSection(label, value, key) {
        const group = element("details", "settlement-resident-section");
        const summary = element("summary", "");
        const info = element("span", "", value || "");
        summary.append(element("strong", "", label), info);
        group.dataset.residentSection = key;
        group.append(summary);
        employeePanelBody.append(group);
        return group;
    }

    function renderStay(resident, stay) {
        const start = stay && residentInput("stay_start", stay.start, {type: "datetime-local", required: true});
        const fields = [[resident.is_external ? "Заезд" : "Заезд на вахту",
            resident.site_arrival || resident.stay_period.start, start, stay ? "settlement-stay-time" : ""]];
        if (resident.bed_handover) {
            fields.push(["Передача койки", resident.bed_handover.at]);
            if (resident.bed_handover.departure) fields.push(["Выезд предыдущего жильца", resident.bed_handover.departure]);
            else if (resident.bed_handover.bus) fields.push(["Автобус по расписанию", resident.bed_handover.bus]);
            if (resident.stay_period.start !== resident.bed_handover.at) {
                fields.push(["Заселение на койку", resident.stay_period.start]);
            }
        } else if (resident.site_arrival && resident.site_arrival !== resident.stay_period.start) {
            fields.push(["Заселение на койку", resident.stay_period.start]);
        }
        employeePanelBody.append(residentDetails(fields));
        if (start) addStayTimeControl(start);
        const plan = resident.stay_period.end || "Не указан";
        if (stay && stay.end_editable) {
            const group = residentSection("Плановый выезд", plan, "plan");
            const end = residentInput("stay_end", stay.end, {type: "datetime-local", required: stay.end_required});
            group.append(residentDetails([["Дата и время", "", end]]));
            window.settlementTimes?.mount(end, "plan", {bedStart: stay.bed_start, busy: () => residentCardSaving});
            group.open = stay.end_required && !stay.end;
        } else if (resident.stay_period.end) {
            employeePanelBody.append(residentDetails([["Плановый выезд", plan]]));
        }
        employeePanelBody.append(element("small", "settlement-resident-clock", "Время по Владивостоку"));
    }

    function renderResidentShift(resident, editing) {
        const fields = [];
        let afterRender;
        var schedule = resident.watch_shift_edit;
        var savedStart = resident.work_assignment?.shift_effective_on;
        const canSetShift = editing && !schedule?.unavailable_reason &&
            (schedule?.periods?.length || schedule?.until_checkout || schedule?.until_move_out);
        if (savedStart && (!canSetShift || savedStart < schedule.min_date)) {
            fields.push(["Текущая смена с", autoDateLabel(savedStart)]);
        }
        if (editing && schedule?.unavailable_reason) {
            fields.push(["Рабочая смена", schedule.unavailable_reason]);
        } else if (canSetShift) {
            var initialShift = {День: "day", Ночь: "night"}[resident.work_assignment?.shift_label] || "";
            residentEditForm.dataset.initialWatchShift = initialShift;
            var shiftChoices = element("div", "settlement-resident-shift-choices");
            shiftChoices.dataset.watchShiftChoices = "";
            shiftChoices.setAttribute("role", "radiogroup");
            shiftChoices.setAttribute("aria-labelledby", "resident-card-shift-label");
            Object.entries({day: "День", night: "Ночь"}).forEach(function ([value, label]) {
                var radio = residentInput("watch_shift_type", value, {type: "radio"});
                radio.checked = value === initialShift;
                var choice = element("label", "settlement-resident-shift-choice is-" + value);
                choice.append(radio, element("span", "", label));
                shiftChoices.appendChild(choice);
            });
            var periodSelect = document.createElement("select");
            periodSelect.name = "watch_shift_period";
            periodSelect.add(new Option("Выберите вахту", ""));
            schedule.periods.forEach(function (period) {
                periodSelect.add(new Option(period.label, period.id));
            });
            periodSelect.value = schedule.watch_id || "";
            var initialDate = savedStart && savedStart >= schedule.min_date ? savedStart : "";
            residentEditForm.dataset.initialWatchDate = initialDate;
            var shiftDate = residentInput("watch_shift_start", initialDate, {type: "date"});
            var datePicked = false;
            var arrivalButtons = (schedule.arrival_dates || []).map(function (day) {
                var button = element("button", "settlement-bed-prep-secondary", autoDateLabel(day).slice(0, 5));
                button.type = "button";
                button.title = "Начало смены " + autoDateLabel(day);
                button.dataset.startDate = day;
                button.addEventListener("click", function () {
                    shiftDate.value = day;
                    shiftDate.dispatchEvent(new Event("input", {bubbles: true}));
                });
                return button;
            });
            const fromArrival = element("button", "settlement-bed-prep-secondary", "С заезда");
            fromArrival.type = "button";
            fromArrival.addEventListener("click", function () {
                shiftDate.value = fromArrival.dataset.startDate;
                shiftDate.dispatchEvent(new Event("input", {bubbles: true}));
            });
            function syncWatchShiftFields() {
                var shift = shiftChoices.querySelector(":checked")?.value;
                var period = schedule.until_checkout ||
                    schedule.periods.find(function (item) { return String(item.id) === periodSelect.value; });
                var changed = shift !== initialShift || periodSelect.value !== String(schedule.watch_id || "");
                periodSelect.disabled = !shift || schedule.periods.length < 2;
                periodSelect.required = !periodSelect.disabled && (changed || shiftDate.value !== initialDate);
                shiftDate.disabled = !shift || (!period && !schedule.until_move_out);
                shiftDate.required = !shiftDate.disabled && (changed || Boolean(initialDate));
                shiftDate.min = period?.start_date || schedule.min_date;
                shiftDate.max = period?.end_date || "";
                const arrival = residentEditForm.elements.stay_start?.value.slice(0, 10);
                fromArrival.dataset.startDate = arrival || "";
                fromArrival.hidden = !arrival || arrival < shiftDate.min || (shiftDate.max && arrival > shiftDate.max);
                fromArrival.disabled = shiftDate.disabled;
                fromArrival.textContent = arrival ? "С заезда " + autoDateLabel(arrival).slice(0, 5) : "";
                fromArrival.setAttribute("aria-pressed", String(Boolean(arrival && shiftDate.value === arrival)));
                arrivalButtons.forEach(function (button) {
                    var day = button.dataset.startDate;
                    button.hidden = day === arrival || day < shiftDate.min || (shiftDate.max && day > shiftDate.max);
                    button.disabled = shiftDate.disabled;
                    button.setAttribute("aria-pressed", String(shiftDate.value === day));
                });
                [periodSelect, shiftDate].forEach(function (field) {
                    var definition = field.parentElement;
                    if (definition) definition.hidden = definition.previousElementSibling.hidden = !shift;
                });
            }
            shiftChoices.addEventListener("change", function (event) {
                if (!datePicked) shiftDate.value = event.target.value === initialShift ? initialDate : schedule.work_date;
                syncWatchShiftFields();
            });
            shiftDate.addEventListener("input", function () {
                datePicked = true;
                syncWatchShiftFields();
            });
            periodSelect.addEventListener("change", syncWatchShiftFields);
            fields.push(["Рабочая смена", "", shiftChoices]);
            if (schedule.until_checkout) fields.push(["До планового выезда", schedule.until_checkout.end_label]);
            else if (schedule.until_move_out) fields.push(["Срок действия", "До фактического выселения"]);
            else if (schedule.periods.length > 1) fields.push(["До конца вахты", "", periodSelect]);
            else fields.push(["До конца вахты", schedule.periods[0].end_label]);
            fields.push(["Дата начала смены", "", shiftDate, "settlement-shift-start"]);
            afterRender = function () {
                shiftDate.after(fromArrival, ...arrivalButtons);
                residentEditForm.elements.stay_start?.addEventListener("input", syncWatchShiftFields);
                syncWatchShiftFields();
            };
        }
        if (schedule?.pending_label) {
            fields.push(["Запланированная смена", schedule.pending_label]);
        }
        const group = residentSection("Смена", "", "shift");
        group.dataset.residentShift = "";
        const info = group.querySelector("summary span");
        info.dataset.residentWork = "shift";
        if (fields.length) group.append(residentDetails(fields));
        else group.replaceWith(residentDetails([["Смена", "", null, "", "shift"]]));
        afterRender?.();
    }

    function renderResidentProfile(resident, editable) {
        const externalEdit = editable && resident.is_external;
        const fields = [];
        if (externalEdit) {
            fields.push(["ФИО", "", residentInput("full_name", resident.full_name, {maxLength: 255, required: true})],
                ["Табельный номер", "", residentInput("external_personnel_number", resident.personnel_number, {maxLength: 64})]);
        }
        if (resident.is_external) {
            var sex;
            if (externalEdit) {
                sex = document.createElement("select");
                sex.name = "sex";
                sex.add(new Option("Мужской", "male"));
                sex.add(new Option("Женский", "female"));
                sex.value = resident.external_sex;
            }
            fields.push(
                ["Тип жильца", resident.resident_type_label],
                ["Организация", resident.organization,
                    externalEdit && residentInput("organization", resident.organization, {maxLength: 255, required: true})],
                ["Должность", resident.position_title || "Не указана",
                    externalEdit && residentInput("position_title", resident.position_title, {maxLength: 255})],
                ["Пол", resident.external_sex === "female" ? "Женский" : "Мужской", sex]
            );
        } else {
            fields.push(
                ["Должность", resident.position],
                ["Категория для расселения", resident.settlement_category_label || "Не указана"],
                ["Подразделение", resident.department],
                ["График", resident.work_schedule],
                ["Бригада", resident.brigade],
                ["Пол", resident.sex]
            );
        }
        fields.push(["Телефон", resident.phone || "Не указан",
            externalEdit && residentInput("phone", resident.phone, {type: "tel", maxLength: 64})]);
        const note = residentSection("Заметка", resident.housing_note || (editable ? "Добавить" : "Нет заметки"), "note");
        if (editable) {
            const text = document.createElement("textarea");
            text.name = "housing_note";
            text.setAttribute("aria-label", "Заметка по проживанию");
            text.value = resident.housing_note || "";
            text.maxLength = 3000;
            text.rows = 3;
            note.append(text);
        } else note.append(element("p", "settlement-resident-card-note", resident.housing_note));
        const profileLabel = resident.is_external ? resident.organization : resident.brigade;
        const profile = residentSection(resident.is_external ? "Данные жильца" : "Данные сотрудника",
            !profileLabel || /^Не указан/i.test(profileLabel) ? "Подробнее" : profileLabel, "profile");
        profile.append(residentDetails(fields));
        if (externalEdit) {
            // Validate optional edits to the profile only when it is being edited.
            for (const field of profile.querySelectorAll("input, select")) {
                if (field.required) {
                    field.required = false;
                    field.dataset.required = "true";
                }
            }
        }
    }

    function residentCardUrl(id) {
        return root.dataset.residentDetailUrl.replace("/0/", "/" + id + "/");
    }

    function showResidentCardFeedback(text, error) {
        residentCardFeedback.textContent = text;
        residentCardFeedback.hidden = !text;
        residentCardFeedback.classList.toggle("is-error", Boolean(error));
    }

    async function fetchResidentCard(id, options) {
        var response = await fetch(residentCardUrl(id), options);
        var payload = await response.json();
        if (!response.ok || !payload.ok) {
            if (options?.method === "POST" && payload.code?.startsWith("settlement.control.")) {
                const accessError = controlRequestError(response, payload);
                applyControlledControlError(accessError);
                throw accessError;
            }
            const error = new Error(payload.error || "Не удалось загрузить данные жильца.");
            error.stayConflict = payload.stay_conflict;
            throw error;
        }
        return payload.resident;
    }

    async function openResidentPanel(id, bed = null) {
        if (!employeePanel || !id) return;
        var request = ++residentCardRequest;
        openedResident = null;
        residentSourceBed = bed;
        closePanel();
        employeePanelBody.hidden = false;
        employeePanelBody.replaceChildren();
        employeePanelTitle.textContent = "Карточка жильца";
        residentCardActions.hidden = residentBegin.hidden = residentBedActions.hidden = true;
        residentCheckout.hidden = confirmCheckout.hidden = true;
        residentMoveButton.hidden = residentSwapButton.hidden = true;
        residentWorkHint.hidden = true;
        showIssues(residentIssues, []);
        employeePanelBody.closest(".settlement-employee-panel-body").scrollTop = 0;
        employeePanel.hidden = employeePanelBackdrop.hidden = false;
        employeePanel.setAttribute("aria-hidden", "false");
        employeePanelClose.focus();
        showResidentCardFeedback("Загружаем карточку…");
        try {
            var resident = await fetchResidentCard(id);
            if (request !== residentCardRequest) return;
            openedResident = resident;
            renderResidentPanel(resident);
            showResidentCardFeedback("");
        } catch (error) {
            if (request === residentCardRequest) showResidentCardFeedback("Не удалось открыть карточку жильца.", true);
        }
    }

    function syncResidentCardControls() {
        var bed = residentSourceBed;
        var hasMovableBed = bed?.isConnected && isTransferredBed(bed) && bed.dataset.occupied === "true"
            && Number(bed.dataset.residentId) === openedResident?.id;
        if (!openedResident) return;
        const editing = !residentCardActions.hidden;
        const checkout = residentEditForm.dataset.mode === "checkout";
        const canMove = controlHeld && !saving && !checkout && hasMovableBed;
        residentMoveButton.hidden = residentSwapButton.hidden = !canMove;
        residentCheckout.hidden = checkout || !controlHeld || !openedResident.stay_edit;
        residentBedActions.hidden = checkout || !hasMovableBed;
        // Keep the focused field in place when the first keystroke reveals Save.
        for (const action of [residentMoveButton, residentSwapButton, residentCheckout, residentBedActions]) {
            action.disabled = editing || residentCardSaving;
        }
        residentBegin.hidden = controlHeld || editing || !openedResident.editable;
        residentBegin.disabled = !controlAcquireButton || controlAcquireButton.disabled;
        residentWorkHint.hidden = residentBegin.hidden;
        showResidentIssues(openedResident, hasMovableBed ? bed : null, checkout);
        const submit = residentEditForm.querySelector("[type=submit]");
        submit.hidden = !controlHeld || checkout;
        submit.disabled = residentCardSaving || submit.hidden;
        confirmCheckout.hidden = !controlHeld || !checkout;
        confirmCheckout.disabled = residentCardSaving || confirmCheckout.hidden;
        residentCardStart.hidden = controlHeld;
        residentCardStart.disabled = residentBegin.disabled;
    }

    function residentChanged(event) {
        if (!openedResident || residentCardSaving) return;
        if (["stay_start", "stay_end"].includes(event.target.name)) clearStayConflict();
        const section = event.target.closest("[data-resident-section]");
        if (section) {
            section.dataset.changed = "true";
            for (const required of section.querySelectorAll("[data-required]")) required.required = true;
            const summary = section.querySelector("summary span");
            summary.textContent = "Изменено";
            summary.hidden = false;
        }
        if (residentCardActions.hidden) {
            showResidentCardFeedback("");
            residentCardActions.hidden = false;
            syncResidentCardControls();
        }
    }

    if (residentEditForm) {
        residentEditForm.addEventListener("input", residentChanged);
        residentEditForm.addEventListener("invalid", function (event) {
            const group = event.target.closest("details");
            if (group) group.open = true;
        }, true);
        residentBegin.addEventListener("click", acquireControl);
        residentCheckout.addEventListener("click", function () {
            if (!controlHeld || !openedResident?.stay_edit || !residentCardActions.hidden || residentCardSaving) return;
            showResidentCardFeedback("");
            renderResidentPanel(openedResident, true);
            residentEditForm.elements.checkout_at.focus();
        });
        residentBedActions.addEventListener("click", function () {
            var bed = residentSourceBed;
            if (!bed?.isConnected || Number(bed.dataset.residentId) !== openedResident?.id) return;
            closeEmployeePanel(false);
            openRoom(bed.closest("[data-room-card]"), bed);
        });
        [[residentMoveButton, startMovePicker], [residentSwapButton, startBedSwap]].forEach(function ([button, action]) {
            button.addEventListener("click", function () {
                var bed = residentSourceBed;
                if (!controlHeld || saving || !bed?.isConnected || !isTransferredBed(bed)
                    || Number(bed.dataset.residentId) !== openedResident?.id) return;
                closeEmployeePanel(false);
                action(bed);
            });
        });
        residentCardStart.addEventListener("click", acquireControl);
        residentEditForm.querySelector("[data-resident-card-cancel]").addEventListener("click", function () {
            if (residentCardSaving) return;
            renderResidentPanel(openedResident);
            showResidentCardFeedback("");
            employeePanelClose.focus({preventScroll: true});
        });
        residentEditForm.addEventListener("submit", async function (event) {
            event.preventDefault();
            if (!openedResident || residentCardActions.hidden || residentCardSaving || !controlHeld) return;
            const checkout = residentEditForm.dataset.mode === "checkout";
            if (checkout !== (event.submitter === confirmCheckout)) return;
            var request = residentCardRequest;
            var changes = Object.fromEntries(new FormData(residentEditForm));
            // Never resubmit the rest of the profile when correcting just one value.
            for (const section of employeePanelBody.querySelectorAll("[data-resident-section]:not([data-changed])")) {
                for (const field of section.querySelectorAll("[name]")) delete changes[field.name];
            }
            changes.revision = openedResident.revision;
            var watchChange = residentWatchShiftChange(openedResident.watch_shift_edit, changes,
                residentEditForm.dataset.initialWatchShift, residentEditForm.dataset.initialWatchDate);
            if (watchChange) changes.watch_shift = watchChange;
            delete changes.watch_shift_type;
            delete changes.watch_shift_period;
            delete changes.watch_shift_start;
            var oldStay = openedResident.stay_edit;
            if (oldStay) {
                var start = changes.stay_start ?? oldStay.start;
                var end = changes.stay_end ?? oldStay.end;
                if (checkout) {
                    changes.checkout = {
                        at: changes.checkout_at, reason: changes.checkout_reason || "",
                        confirmed: event.submitter === confirmCheckout
                    };
                }
                if (changes.checkout || start !== oldStay.start || end !== oldStay.end) {
                    changes.stay = {
                        occupancy_id: oldStay.occupancy_id, version: oldStay.version,
                        start: start, end: end
                    };
                    const transfer = employeePanelBody.querySelector("[data-stay-conflict][data-token]");
                    if (transfer) {
                        changes.stay.handover = {
                            at: transfer.querySelector("input[type=datetime-local]").value,
                            confirmed: transfer.querySelector("input[type=checkbox]").checked,
                            token: transfer.dataset.token
                        };
                    }
                }
                delete changes.stay_start;
                delete changes.stay_end;
                delete changes.checkout_at;
                delete changes.checkout_reason;
            }
            residentCardSaving = true;
            syncResidentCardControls();
            showResidentCardFeedback("Сохраняем…");
            try {
                var resident = await fetchResidentCard(openedResident.id, {
                    method: "POST",
                    headers: {"Content-Type": "application/json", "X-CSRFToken": csrfToken()},
                    body: JSON.stringify(changes)
                });
                if (controlHeld && changes.stay && changes.stay.start !== oldStay.start && !resident.is_external) {
                    window.settlementTimes?.remember(changes.stay.start);
                }
                var feedback = changes.stay?.handover ? "Заезд и передача койки сохранены" : "Данные сохранены";
                if (resident.checked_out) {
                    feedback = "Выезд оформлен " + resident.checked_out.at + " по Владивостоку. Койка освобождена.";
                    const bed = mapList.querySelector('[data-bed][data-occupancy-id="' + oldStay.occupancy_id + '"]');
                    if (bed) clearBedOccupancy(bed);
                    if (activeTools && resident.checked_out.board_revision) {
                        try {
                            await refreshActivePlan(resident.checked_out.board_revision);
                        } catch {
                            feedback += " Обновите карту, чтобы сверить план вахты.";
                        }
                    }
                    updateSelectionSummary();
                    updateShiftConflicts();
                    root.dispatchEvent(new Event("settlement:checked-in"));
                    refreshWatchExtensions();
                }
                root.querySelectorAll('[data-bed][data-resident-id="' + resident.id + '"]').forEach(function (bed) {
                    bed.dataset.occupantName = resident.full_name;
                    bed.dataset.personnelNumber = resident.personnel_number || "";
                    if (resident.stay_edit && Number(bed.dataset.occupancyId) === resident.stay_edit.occupancy_id) {
                        bed.dataset.stayStart = resident.stay_period.start;
                        bed.dataset.stayEnd = resident.stay_period.end;
                    }
                    if (changes.watch_shift) {
                        bed.dataset.shiftLabel = resident.work_assignment.shift_label;
                        bed.dataset.tooltipShiftLabel = resident.work_assignment.tooltip_shift_label;
                        bed.dataset.assignmentWarning = resident.work_assignment.assignment_warning;
                    }
                    if (resident.is_external) {
                        bed.dataset.workLabel = bed.dataset.tooltipWorkLabel = resident.organization;
                    }
                    renderMapBed(bed);
                });
                if (changes.watch_shift) updateShiftConflicts();
                refreshResidentSearch();
                if (request !== residentCardRequest) return;
                openedResident = resident;
                renderResidentPanel(resident);
                showResidentCardFeedback(feedback);
                employeePanelClose.focus({preventScroll: true});
            } catch (error) {
                if (request !== residentCardRequest) return;
                if (error.stayConflict && changes.stay &&
                    (residentEditForm.elements.stay_start?.value ?? oldStay.start) === changes.stay.start &&
                    (residentEditForm.elements.stay_end?.value ?? oldStay.end) === changes.stay.end) {
                    showResidentCardFeedback("");
                    showStayConflict(error.message, error.stayConflict);
                } else {
                    showResidentCardFeedback(error.message, true);
                    residentCardFeedback.scrollIntoView({block: "nearest"});
                }
            } finally {
                residentCardSaving = false;
                syncResidentCardControls();
            }
        });
    }

    function employeeMeta(employee) {
        var meta = element("small", "settlement-person-identity");
        var work = employee.work_label !== employee.position_label ? employee.work_label : "";
        meta.append(window.settlementPersonnelNumber(employee.personnel_number));
        if (employee.employee_id) meta.append(searchProfile(employee.category_label, employee.position_label));
        meta.append([employee.shift_label, work].filter(Boolean).join(" · "));
        return meta;
    }

    function chooseEmployee(employee) {
        selectedEmployee = employee;
        selectedEmployeeName.textContent = employee.full_name;
        selectedEmployeeMeta.replaceChildren(employeeMeta(employee));
        selectedEmployeeCard.hidden = false;
        employeeResults.hidden = true;
        employeeSearch.value = employee.full_name;
        updateSettleButton();
    }

    function renderEmployeeResults(employees) {
        employeeResults.replaceChildren();
        if (!employees.length) {
            employeeResults.appendChild(element(
                "p",
                "settlement-placement-hint",
                "Активные незаселённые сотрудники не найдены."
            ));
        } else {
            employees.forEach(function (employee) {
                var button = element("button", "settlement-employee-result");
                button.type = "button";
                button.appendChild(element("strong", "", employee.full_name));
                button.appendChild(employeeMeta(employee));
                button.addEventListener("click", function () {
                    chooseEmployee(employee);
                });
                employeeResults.appendChild(button);
            });
        }
        employeeResults.hidden = false;
    }

    function runEmployeeSearch() {
        var query = employeeSearch.value.trim();
        selectedEmployee = null;
        selectedEmployeeCard.hidden = true;
        updateSettleButton();
        if (query.length < 2) {
            employeeResults.hidden = true;
            employeeResults.replaceChildren();
            return;
        }

        searchSequence += 1;
        var requestSequence = searchSequence;
        fetch(root.dataset.employeeSearchUrl + "?q=" + encodeURIComponent(query), {
            headers: {"X-Requested-With": "XMLHttpRequest"}
        })
            .then(function (response) {
                return response.json().then(function (payload) {
                    if (!response.ok) throw new Error(payload.error || "Не удалось выполнить поиск.");
                    return payload;
                });
            })
            .then(function (payload) {
                if (requestSequence !== searchSequence) return;
                renderEmployeeResults(payload.results || []);
            })
            .catch(function (error) {
                if (requestSequence !== searchSequence) return;
                showFeedback(error.message || "Не удалось выполнить поиск.", true);
            });
    }

    function updateSettleButton() {
        if (!settleButton) return;
        var temporaryNeedsEnd = (
            !relocationSourceBed
            && assignmentType
            && assignmentType.value === "temporary"
            && (!assignmentEndInput || !assignmentEndInput.value)
        );
        settleButton.disabled = Boolean(
            !controlHeld
            || saving
            || !selectedEmployee
            || !selectedBed
            || !assignmentType
            || (!relocationSourceBed && !assignmentType.value)
            || (rosterCategoryException && !approveRosterException.checked)
            || (moveReason && moveReason.required && !moveReason.value.trim())
            || temporaryNeedsEnd
        );
    }

    function configureRelocation(sourceBed, destinationBed) {
        if (
            !controlHeld
            || !sourceBed
            || !isTransferredBed(sourceBed)
            || sourceBed.dataset.occupied !== "true"
            || saving
        ) return;
        if (!destinationBed || destinationBed.disabled || !isTransferredBed(destinationBed)
            || destinationBed.dataset.occupied === "true") return;
        clearMapNotice();
        closeUnsettledPanel(false);
        activeRoom = destinationBed.closest("[data-room-card]");
        relocationSourceBed = sourceBed;
        selectBed(destinationBed);
        selectedEmployee = {
            id: Number(sourceBed.dataset.residentId),
            resident_id: Number(sourceBed.dataset.residentId),
            employee_id: Number(sourceBed.dataset.occupantId),
            full_name: sourceBed.dataset.occupantName,
            personnel_number: sourceBed.dataset.personnelNumber || "Не указан",
            category_label: sourceBed.dataset.categoryLabel,
            position_label: sourceBed.dataset.jobLabel,
            shift_label: sourceBed.dataset.shiftLabel,
            work_label: sourceBed.dataset.workLabel
        };
        if (!Number(sourceBed.dataset.occupancyId) || !selectedEmployee.id) {
            showFeedback("Не удалось определить точное текущее размещение.", true);
            resetRelocation();
            return;
        }
        if (selectedEmployeeName) selectedEmployeeName.textContent = selectedEmployee.full_name;
        if (selectedEmployeeMeta) selectedEmployeeMeta.replaceChildren(employeeMeta(selectedEmployee));
        if (selectedEmployeeCard) selectedEmployeeCard.hidden = false;
        if (assignmentType) {
            assignmentType.value = sourceBed.dataset.assignmentType || "";
            // Переселение сохраняет тип закрепления исходной записи.
            assignmentType.disabled = true;
            assignmentType.closest("label").hidden = true;
        }
        if (moveReason) {
            moveReason.required = sourceBed.dataset.assignmentType === "temporary_unapproved";
            moveReason.closest("label").hidden = !moveReason.required;
            moveReason.value = "";
        }
        updateAssignmentEndVisibility();
        renderBedCards();
        updatePlacementPanel();
        updateSettleButton();
        openRelocationModal();
    }

    async function refreshActivePlan(revision) {
        const response = await fetch(activeTools.dataset.mapUrl, {credentials: "same-origin", cache: "no-store"});
        if (!response.ok) throw new Error();
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        const updated = page.querySelector("[data-unsettled-panel]");
        const selector = '[data-map-mode-panel="saved"] [data-preparation-map]';
        const layout = root.querySelector(selector);
        const fresh = page.querySelector(selector);
        if (!fresh || updated?.dataset.liveRevision !== String(revision)
            || page.querySelector("[data-active-seat-tools]")?.dataset.saveUrl !== activeTools.dataset.saveUrl) {
            throw new Error();
        }
        // Keep the selected floor, scroll, draft and active search intact.
        const cells = new Map(Array.from(fresh.querySelectorAll("[data-layout-bed]"), el => [el.dataset.layoutBed, el]));
        for (const cell of layout.querySelectorAll("[data-layout-bed]")) {
            const next = cells.get(cell.dataset.layoutBed);
            if (!next) throw new Error();
            if (!cell.isEqualNode(next)) cell.replaceWith(next);
        }
        for (const label of ['[data-map-mode="saved"]', ".settlement-layout-title"]) {
            root.querySelector(label).textContent = page.querySelector(label).textContent;
        }
        layout.dispatchEvent(new Event("settlement:layout-updated"));
        readWatchPlaces();
        const rows = updated.querySelector("[data-unsettled-list]");
        unsettledPanel.querySelector("[data-unsettled-list]").replaceChildren(...rows.children);
        unsettledEmployees = Array.from(unsettledPanel.querySelectorAll("[data-unsettled-employee]"));
        unsettledPanel.dataset.liveRevision = revision;
        updateLiveCounters();
        renderUnsettledEmployees();
        if (!showingPreparation) {
            syncWatchPlaces();
            applyFilters();
            updateShiftConflicts();
            refreshResidentSearch();
        }
    }

    function confirmSeatChange(action, bed, source) {
        const person = watchPlace(source || bed);
        if (!person || !controlHeld || liveSaving || saving) return;
        const params = new URLSearchParams({
            scope: "active", revision: unsettledPanel.dataset.liveRevision, action,
            bed: bed.dataset.bedId, source_bed: source?.dataset.bedId || "",
            shift: activeTools.querySelector("[data-seat-shift]").value,
        });
        async function submit() {
            if (liveSaving || saving || !controlHeld || activeMapMode !== "current") return;
            liveSaving = true;
            closePanel();
            let saved = false;
            try {
                const response = await fetch(activeTools.dataset.saveUrl, {
                    method: "POST", headers: {"X-CSRFToken": csrfToken()}, credentials: "same-origin", body: params,
                });
                const payload = await response.json();
                if (!response.ok || !payload.revision) throw new Error(payload.error || "Обновите карту.");
                saved = true;
                await refreshActivePlan(payload.revision);
                showMapNotice("План действующей вахты обновлён.");
            } catch (error) {
                showMapNotice(saved ? "Изменение сохранено. Обновите карту." : error.message, true);
            } finally {
                liveSaving = false;
            }
        }
        if (action === "shift") return submit();
        const other = source && watchPlace(bed);
        const title = !source ? "Убрать из плана" : other ? "Поменять местами" : "Перенести";
        const message = !source ? "Снять назначение на " + bedLocation(bed) + " для " + person.preparationName + "?"
            : person.preparationName + " → " + bedLocation(bed) + (other
                ? "\n" + other.preparationName + " → " + bedLocation(source) : "");
        if (window.openAppConfirmDialog) window.openAppConfirmDialog(message, submit, 0, title, {title});
        else if (window.confirm(message)) submit();
    }

    activeTools?.addEventListener("click", event => {
        const action = event.target.closest("[data-seat-action]")?.dataset.seatAction;
        const plan = watchPlace(selectedBed);
        if (!action || !plan || !controlHeld || liveSaving || saving) return;
        if (action !== "move") return confirmSeatChange(action, selectedBed);
        const source = selectedBed;
        closePanel();
        activeMove = source;
        movePicker.querySelector("[data-move-person]").textContent = plan.preparationName;
        moveHint.textContent = "Выберите свободную койку или другое место с отметкой «План» для обмена.";
        movePicker.hidden = false;
        root.classList.add("is-picking-move");
        movePicker.querySelector("[data-move-cancel]").focus({preventScroll: true});
    });

    function endMovePicker() {
        if (!moveSource && !livePick && !activeMove) return;
        activeMove = null;
        moveSource = null;
        livePick = null;
        movePicker.hidden = true;
        root.classList.remove("is-picking-move");
    }

    function startMovePicker(bed) {
        if (!controlHeld || saving || !bed || !isTransferredBed(bed) || !Number(bed.dataset.occupancyId)) return;
        closeUnsettledPanel(false);
        closePanel();
        livePick = null;
        moveSource = bed;
        clearMapNotice();
        root.classList.add("is-picking-move");
        movePicker.querySelector("[data-move-person]").replaceChildren(
            "Переселение · " + bed.dataset.occupantName + " ", window.settlementPersonnelNumber(bed.dataset.personnelNumber)
        );
        moveHint.textContent = "Выберите койку. Свободная — переселить, занятая — предложить обмен.";
        movePicker.hidden = false;
        root.querySelector('.settlement-toolbar [data-dorm-filter][aria-pressed="true"]').focus();
    }

    function cancelMovePicker() {
        var source = moveSource;
        endMovePicker();
        if (source) {
            showMapFloor(source.closest("[data-room-card]"));
            source.focus();
        }
    }

    function csrfToken() {
        var input = settlementForm.querySelector("input[name='csrfmiddlewaretoken']");
        if (input && input.value) return input.value;
        var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : "";
    }

    function stopHeartbeatTimer() {
        if (heartbeatTimer !== null) {
            window.clearTimeout(heartbeatTimer);
            heartbeatTimer = null;
        }
    }

    function syncCheckinStart() {
        if (!checkinStart) return;
        checkinStart.hidden = !selectedBed || !isTransferredBed(selectedBed) || selectedBed.dataset.occupied === "true" || controlHeld;
        checkinStart.disabled = !controlAcquireButton || controlAcquireButton.disabled;
    }

    const checkinDialog = root.querySelector("[data-watch-checkin-dialog]");
    root.querySelector("[data-watch-checkin-open]")?.addEventListener("click", () => checkinDialog.showModal());

    function syncControlInteractivity() {
        if (checkinDialog) {
            checkinDialog.querySelector("[type=submit]").disabled = !controlHeld;
            checkinDialog.querySelector("[data-watch-checkin-hint]").hidden = controlHeld;
        }
        if (controlAcquireButton) {
            controlAcquireButton.disabled = Boolean(
                controlHeld
                || controlActionInFlight
                || heartbeatInFlight
                || heartbeatRecoveryPending
                || controlAccessDenied
            );
        }
        if (controlReleaseButton) {
            controlReleaseButton.disabled = Boolean(
                !controlHeld || controlActionInFlight || heartbeatInFlight
            );
        }
        if (relocateButton) relocateButton.disabled = Boolean(!controlHeld || saving);
        if (releaseButton) releaseButton.disabled = Boolean(!controlHeld || saving);
        autoSyncButtons();
        updateSettleButton();
        syncCheckinStart();
        syncResidentCardControls();
    }

    function setControlState(nextState, message) {
        var labels = {
            free: "Управление не начато",
            held: "Вы управляете расселением",
            busy: "Управление занято другим сотрудником",
            lost: "Связь с управлением потеряна"
        };
        var previouslyHeld = controlHeld;
        controlState = labels[nextState] ? nextState : "lost";
        controlHeld = controlState === "held";
        root.dataset.controlState = controlState;
        root.classList.toggle("is-control-held", controlHeld);
        if (controlPanel) controlPanel.dataset.controlState = controlState;
        if (controlStatus) controlStatus.textContent = labels[controlState];
        if (controlMessage) controlMessage.textContent = message || "";
        if (previouslyHeld !== controlHeld) {
            if (!controlHeld) {
                window.settlementTimes?.clear();
                clearDragState();
                endMovePicker();
            }
            root.querySelectorAll("[data-bed]").forEach(syncBedDragHandle);
            if (placementHint && settlementForm) updatePlacementPanel();
            if (openedResident && residentCardActions.hidden && !residentCardSaving) renderResidentPanel(openedResident);
        }
        syncControlInteractivity();
    }

    function controlRequestError(response, payload) {
        var error = new Error(
            payload && payload.error
                ? payload.error
                : "Не удалось подтвердить управление расселением."
        );
        error.controlCode = payload && payload.code ? payload.code : "";
        error.controlStatus = payload && payload.status ? payload.status : "";
        error.httpStatus = response.status;
        error.isControlled = Boolean(error.controlCode || response.status === 403);
        return error;
    }

    function postControl(url) {
        return fetch(url, {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "X-CSRFToken": csrfToken(),
                "X-Requested-With": "XMLHttpRequest"
            }
        }).then(function (response) {
            return response.json()
                .catch(function () { return {}; })
                .then(function (payload) {
                    if (!response.ok) throw controlRequestError(response, payload);
                    return payload;
                });
        });
    }

    function scheduleHeartbeat(expiresAt) {
        stopHeartbeatTimer();
        heartbeatRetryCount = 0;
        heartbeatRecoveryPending = false;
        var expiresAtMs = Date.parse(expiresAt || "");
        var remainingMs = Number.isFinite(expiresAtMs) ? expiresAtMs - Date.now() : 60000;
        var delay = Math.max(1000, Math.min(45000, Math.floor(remainingMs / 2)));
        heartbeatTimer = window.setTimeout(heartbeatControl, delay);
    }

    function applyControlledControlError(error) {
        stopHeartbeatTimer();
        heartbeatRetryCount = 0;
        heartbeatRecoveryPending = false;
        if (error.httpStatus === 403) {
            controlAccessDenied = true;
            setControlState("lost", "Текущая сессия больше не допускает управление расселением.");
            return;
        }
        controlAccessDenied = false;
        if (
            error.controlCode === "settlement.control.busy"
            || error.controlCode === "settlement.control.session_mismatch"
        ) {
            setControlState("busy", error.message);
            return;
        }
        const freeMessage = error.controlCode === "settlement.control.not_held" ? "" : error.message;
        setControlState("free", freeMessage);
    }

    function scheduleHeartbeatRetry() {
        stopHeartbeatTimer();
        if (heartbeatRetryCount >= heartbeatRetryDelays.length) {
            heartbeatRecoveryPending = false;
            setControlState(
                "lost",
                "Не удалось восстановить связь. Можно повторить подключение вручную."
            );
            return;
        }
        var delay = heartbeatRetryDelays[heartbeatRetryCount];
        heartbeatRetryCount += 1;
        heartbeatRecoveryPending = true;
        setControlState("lost", "Проверяем связь с управлением повторно…");
        heartbeatTimer = window.setTimeout(function () {
            heartbeatTimer = null;
            heartbeatRecoveryPending = false;
            heartbeatControl();
        }, delay);
    }

    function refreshControlState() {
        if (heartbeatInFlight || controlActionInFlight) {
            controlRefreshPending = true;
            return;
        }
        heartbeatControl();
    }

    function finishControlRequest() {
        syncControlInteractivity();
        if (controlRefreshPending) {
            controlRefreshPending = false;
            heartbeatControl();
        }
    }

    function heartbeatControl() {
        if (heartbeatInFlight || controlActionInFlight) return;
        stopHeartbeatTimer();
        heartbeatInFlight = true;
        syncControlInteractivity();
        postControl(root.dataset.controlHeartbeatUrl)
            .then(function (payload) {
                controlAccessDenied = false;
                setControlState("held", "Управление подтверждено. Изменяющие действия доступны.");
                scheduleHeartbeat(payload.expires_at);
            })
            .catch(function (error) {
                if (error.isControlled) {
                    applyControlledControlError(error);
                    return;
                }
                scheduleHeartbeatRetry();
            })
            .finally(function () {
                heartbeatInFlight = false;
                finishControlRequest();
            });
    }

    function acquireControl() {
        if (controlHeld || controlActionInFlight || heartbeatInFlight || controlAccessDenied) return;
        stopHeartbeatTimer();
        controlActionInFlight = true;
        heartbeatRetryCount = 0;
        heartbeatRecoveryPending = false;
        syncControlInteractivity();
        postControl(root.dataset.controlAcquireUrl)
            .then(function (payload) {
                setControlState("held", "Управление получено. Изменяющие действия доступны.");
                scheduleHeartbeat(payload.expires_at);
            })
            .catch(function (error) {
                if (error.isControlled) {
                    applyControlledControlError(error);
                    return;
                }
                scheduleHeartbeatRetry();
            })
            .finally(function () {
                controlActionInFlight = false;
                finishControlRequest();
            });
    }

    function releaseControl() {
        if (!controlHeld || controlActionInFlight || heartbeatInFlight) return;
        stopHeartbeatTimer();
        controlActionInFlight = true;
        syncControlInteractivity();
        postControl(root.dataset.controlReleaseUrl)
            .then(function () {
                heartbeatRetryCount = 0;
                heartbeatRecoveryPending = false;
                setControlState("free", "Работа завершена. Карта доступна только для просмотра.");
            })
            .catch(function (error) {
                if (error.isControlled) {
                    applyControlledControlError(error);
                    return;
                }
                scheduleHeartbeatRetry();
            })
            .finally(function () {
                controlActionInFlight = false;
                finishControlRequest();
            });
    }

    function initializeControlLifecycle() {
        controlAccessDenied = false;
        heartbeatRecoveryPending = false;
        setControlState("free", "Проверяем состояние текущей сессии…");
        heartbeatControl();
    }

    var mapMutation = 0;
    function updateBedOccupancy(destination, occupancy) {
        mapMutation += 1;
        destination.dataset.occupied = "true";
        destination.dataset.occupancyId = String(occupancy.id || "");
        destination.dataset.stayStart = occupancy.stay_period?.start || "";
        destination.dataset.stayEnd = occupancy.stay_period?.end || "";
        destination.dataset.residentId = String(occupancy.resident_id || "");
        destination.dataset.occupantId = String(occupancy.employee_id || "");
        window.renderNewcomer?.(destination, occupancy.newcomer, true);
        destination.dataset.occupantName = occupancy.occupant_name;
        destination.dataset.personnelNumber = occupancy.personnel_number || "";
        destination.dataset.occupantPhotoUrl = occupancy.photo_url || "";
        destination.dataset.shiftLabel = occupancy.shift_label;
        destination.dataset.tooltipShiftLabel = occupancy.tooltip_shift_label || occupancy.shift_label;
        destination.dataset.onExtension = occupancy.on_extension ? "true" : "false";
        destination.dataset.assignmentWarning = occupancy.assignment_warning || "";
        destination.dataset.categoryException = occupancy.category_exception || "";
        destination.dataset.categoryLabel = occupancy.category_label || "";
        destination.dataset.jobLabel = occupancy.position_label || "";
        destination.dataset.workLabel = occupancy.work_label;
        destination.dataset.workCaption = occupancy.work_caption || "";
        destination.dataset.tooltipWorkLabel = occupancy.tooltip_work_label || "";
        destination.dataset.assignmentTypeLabel = occupancy.assignment_type_label;
        destination.dataset.assignmentType = occupancy.assignment_type || "";
        destination.classList.remove("is-free");
        destination.classList.add("is-occupied");
        renderMapBed(destination);
    }

    function clearBedOccupancy(bed) {
        mapMutation += 1;
        bed.dataset.occupied = "false";
        bed.dataset.occupancyId = "";
        delete bed.dataset.stayStart;
        delete bed.dataset.stayEnd;
        bed.dataset.residentId = "";
        bed.dataset.occupantId = "";
        window.renderNewcomer?.(bed, "");
        bed.dataset.occupantName = "";
        bed.dataset.personnelNumber = "";
        bed.dataset.occupantPhotoUrl = "";
        bed.dataset.shiftLabel = "";
        bed.dataset.tooltipShiftLabel = "";
        delete bed.dataset.onExtension;
        bed.dataset.workLabel = "";
        bed.dataset.tooltipWorkLabel = "";
        bed.dataset.assignmentWarning = "";
        bed.dataset.categoryException = "";
        bed.dataset.assignmentTypeLabel = "";
        bed.dataset.assignmentType = "";
        bed.classList.remove("is-occupied");
        bed.classList.add("is-free");
        bed.dataset.categoryLabel = "";
        bed.dataset.jobLabel = "";
        bed.dataset.workCaption = "";
        renderMapBed(bed);
    }

    function updateMapAfterSettlement(payload, destination, source) {
        clearDragState();
        if (source) clearBedOccupancy(source);
        updateBedOccupancy(destination, payload.occupancy);
        const id = destination.dataset.occupantId;
        if (id && !showingPreparation) {
            const row = unsettledEmployees.find(item => item.dataset.employeeId === id);
            if (row && ["unsettled", "outside"].includes(row.dataset.liveGroup)) {
                row.dataset.liveGroup = "";
                updateLiveCounters();
                renderUnsettledEmployees();
            }
        }
        updateShiftConflicts();

        updateSelectionSummary();
        refreshResidentSearch();
        if (activeRoom && !panel.hidden && (activeRoom.contains(destination) || activeRoom.contains(source || null))) renderRoom(activeRoom);
        if (!source) root.dispatchEvent(new Event("settlement:checked-in"));
        refreshWatchExtensions();
    }

    function submitPlacement() {
        if (!controlHeld || !selectedBed || !selectedEmployee || (!relocationSourceBed && !assignmentType.value) || saving) return;
        if (relocationSourceBed && !Number(relocationSourceBed.dataset.occupancyId)) {
            showFeedback("Не удалось определить точное текущее размещение.", true);
            return;
        }
        var destination = selectedBed;
        var source = relocationSourceBed;
        var employee = selectedEmployee;
        var confirmedException = approveRosterException.checked ? rosterCategoryException : "";
        saving = true;
        updateSettleButton();
        showFeedback("Сохраняем заселение…", false);

        var temporaryMove = source && source.dataset.assignmentType === "temporary_unapproved";
        fetch(temporaryMove ? root.dataset.temporaryRelocateUrl : root.dataset.occupancyCreateUrl, {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": csrfToken(),
                "X-Requested-With": "XMLHttpRequest"
            },
            body: JSON.stringify(temporaryMove ? {
                occupancy_id: Number(source.dataset.occupancyId),
                bed_stable_id: destination.dataset.bedId,
                reason: moveReason.value.trim(),
                category_exception: confirmedException
            } : relocationSourceBed ? {
                action: "relocate",
                occupancy_id: Number(relocationSourceBed.dataset.occupancyId),
                bed_stable_id: selectedBed.dataset.bedId,
                category_exception: confirmedException
            } : {
                action: "settle",
                resident_id: employee.id,
                bed_stable_id: selectedBed.dataset.bedId,
                assignment_type: assignmentType.value,
                category_exception: confirmedException,
                ends_at: assignmentEndInput && assignmentEndInput.value
                    ? new Date(assignmentEndInput.value).toISOString()
                    : null
            })
        })
            .then(function (response) {
                return response.json().then(function (payload) {
                    if (!response.ok) {
                        if (selectedBed === destination && selectedEmployee === employee && relocationSourceBed === source) {
                            setRosterCategoryException(payload.category_exception);
                        }
                        var message = payload.error || "Не удалось сохранить заселение.";
                        if (payload.code === "settlement.bed.interval_overlap" || payload.code === "settlement_bed_occupied") {
                            message += " Выберите другую свободную койку на карте.";
                        }
                        throw new Error(message);
                    }
                    return payload;
                });
            })
            .then(function (payload) {
                updateMapAfterSettlement(payload, destination, source);
                if (temporaryMove) root.dispatchEvent(new Event("settlement:checked-in"));
                if (source && relocationSourceBed === source) {
                    closeRelocationModal(true);
                    showMapNotice(destination.dataset.occupantName + " · " + bedLocation(destination), false,
                        window.settlementPersonnelNumber(destination.dataset.personnelNumber));
                    destination.focus({preventScroll: true});
                    destination.scrollIntoView({block: "nearest", inline: "nearest"});
                } else if (selectedBed === destination) {
                    closePanel();
                }
            })
            .catch(function (error) {
                showFeedback(error.message || "Не удалось сохранить заселение.", true);
                if (!rosterException.hidden) rosterException.scrollIntoView({block: "nearest"});
            })
            .finally(function () {
                saving = false;
                updateSettleButton();
            });
    }

    function confirmPlacement() {
        if (!controlHeld || !selectedBed || !selectedEmployee || !assignmentType.value || saving) return;
        var destination = [
            selectedBed.dataset.dormitoryLabel,
            selectedBed.dataset.floorLabel,
            selectedBed.dataset.roomLabel,
            "блок " + selectedBed.dataset.blockLabel,
            selectedBed.dataset.positionLabel
        ].join(", ");
        var relocating = Boolean(relocationSourceBed);
        if (approveRosterException.checked) {
            submitPlacement();
            return;
        }
        var message = (relocating ? "Переселить " : "Заселить ")
            + selectedEmployee.full_name + " в " + destination + "?";
        if (typeof window.openAppConfirmDialog === "function") {
            window.openAppConfirmDialog(
                message,
                submitPlacement,
                0,
                relocating ? "Переселить" : "Заселить",
                {title: relocating ? "Подтвердите переселение" : "Подтвердите заселение"}
            );
            return;
        }
        if (window.confirm(message)) submitPlacement();
    }

    function submitRelease() {
        if (!controlHeld || !selectedBed || selectedBed.dataset.occupied !== "true" || saving) return;
        var occupancyId = Number(selectedBed.dataset.occupancyId);
        if (!occupancyId) {
            showFeedback("Не удалось определить точное текущее размещение.", true);
            return;
        }
        saving = true;
        if (releaseButton) releaseButton.disabled = true;
        if (relocateButton) relocateButton.disabled = true;
        showFeedback("Освобождаем койко-место…", false);
        fetch(root.dataset.occupancyCreateUrl, {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": csrfToken(),
                "X-Requested-With": "XMLHttpRequest"
            },
            body: JSON.stringify({
                action: "release",
                occupancy_id: occupancyId
            })
        })
            .then(function (response) {
                return response.json().then(function (payload) {
                    if (!response.ok) throw new Error(payload.error || "Не удалось освободить койко-место.");
                    return payload;
                });
            })
            .then(function () {
                showFeedback("Койко-место освобождено. Обновляем карту…", false);
                window.location.reload();
            })
            .catch(function (error) {
                showFeedback(error.message || "Не удалось освободить койко-место.", true);
            })
            .finally(function () {
                saving = false;
                syncControlInteractivity();
            });
    }

    function confirmRelease() {
        if (!controlHeld || !selectedBed || selectedBed.dataset.occupied !== "true" || saving) return;
        var bed = selectedBed;
        var occupancyId = bed.dataset.occupancyId;
        function releaseConfirmedBed() {
            if (selectedBed !== bed || bed.dataset.occupancyId !== occupancyId) {
                showFeedback("Размещение изменилось. Проверьте койку перед освобождением.", true);
                return;
            }
            submitRelease();
        }
        var message = "Освободить " + bedLabel(selectedBed) + " и завершить текущее размещение?";
        if (typeof window.openAppConfirmDialog === "function") {
            window.openAppConfirmDialog(
                message,
                releaseConfirmedBed,
                1,
                "Освободить",
                {title: "Подтвердите освобождение"}
            );
            return;
        }
        if (window.confirm(message)) releaseConfirmedBed();
    }

    mapModeButtons.forEach(function (button) {
        button.addEventListener("click", function () {
            setMapMode(button.dataset.mapMode);
            var url = new URL(window.location.href);
            if (activeMapMode !== "current") url.searchParams.set("mode", activeMapMode);
            else url.searchParams.delete("mode");
            url.searchParams.delete("bed");
            window.history.replaceState({}, "", url.pathname + url.search + url.hash);
        });
    });

    [
        ["[data-dorm-filter]", "dormitory", "dormFilter"],
        ["[data-floor-filter]", "floor", "floorFilter"]
    ].forEach(function (definition) {
        var selector = definition[0];
        var stateKey = definition[1];
        var datasetKey = definition[2];
        var buttons = Array.from(root.querySelectorAll(selector));
        buttons.forEach(function (button) {
            button.addEventListener("click", function () {
                selectFilter(buttons, button, stateKey, button.dataset[datasetKey]);
            });
        });
    });

    document.addEventListener("keydown", function (event) {
        if (event.defaultPrevented || event.ctrlKey || event.altKey || event.metaKey || event.isComposing
            || dragSourceBed || relocationSourceBed || moveSource || livePick || activeMove
            || !/^[0-9\p{L}]$/u.test(event.key)) return;

        const layout = root.querySelector("[data-map-mode-panel]:not([hidden]) [data-preparation-map]");
        if (!layout && !showingPreparation && activeMapMode !== "current") return;
        const roomField = layout ? layout.querySelector("[data-layout-room-search]") : searchInput;
        const personField = layout ? layout.querySelector("[data-layout-search]") : residentFinder;
        var input = /^\d$/.test(event.key) ? roomField : personField;
        var target = event.target;
        if (!input || target === input) return;
        var switchingSearch = quickSearchOrigin && (target === roomField || target === personField);
        if (!(target instanceof HTMLElement) || target.isContentEditable
            || (!switchingSearch && target.closest('input, textarea, select, [role="textbox"], [role="combobox"], [role="listbox"], [role="menu"]'))
            || (!root.contains(target) && target !== document.body && target !== document.documentElement)) return;

        var overlays = document.querySelectorAll('dialog[open], [role="dialog"]:not([hidden]), [data-unsettled-panel]:not([hidden]), [data-employee-panel]:not([hidden])');
        if (Array.from(overlays).some(function (overlay) { return overlay.getClientRects().length > 0; })) return;

        var origin = quickSearchOrigin || target;
        event.preventDefault();
        input.focus();
        quickSearchOrigin = origin;
        input.value = event.key;
        input.setSelectionRange(input.value.length, input.value.length);
        input.dispatchEvent(new Event("input", {bubbles: true}));
    });

    if (searchInput) {
        searchInput.addEventListener("input", function () {
            var query = searchInput.value.trim().toLowerCase();
            var number = /^(?:№\s*)?0*(\d+)$/.exec(query);
            state.search = number ? number[1] : query;
            chosenRoomId = "";
            if (state.search && residentFinder && residentFinder.value) {
                residentFinder.value = "";
                chosenResidentId = "";
                refreshResidentSearch();
            }
            highlightRooms();
            refreshRoomOptions();
        });
    }

    if (residentFinder) {
        residentFinder.addEventListener("input", function () {
            chosenResidentId = "";
            if (residentFinder.value && state.search) {
                state.search = "";
                chosenRoomId = "";
                searchInput.value = "";
                highlightRooms();
            }
            refreshResidentSearch();
        });
    }

    root.addEventListener("click", function (event) {
        var bed = event.target.closest("[data-bed]");
        if (showingPreparation && (bed || event.target.closest("[data-room-open]"))) return;
        if (activeMove && (bed || event.target.closest("[data-room-open]"))) {
            if (!bed || bed === activeMove || bed.disabled || !isTransferredBed(bed) || bed.dataset.occupied === "true"
                || bed.matches(".is-reserve, .is-prepared") || projectCheckin?.bed === bed.dataset.bedId) {
                moveHint.textContent = "Выберите свободную койку или другое место с отметкой «План».";
                return;
            }
            const source = activeMove;
            endMovePicker();
            confirmSeatChange("move", bed, source);
            return;
        }
        if (livePick && (bed || event.target.closest("[data-room-open]"))) {
            if (!bed || bed.disabled || !isTransferredBed(bed) || !bed.classList.contains("is-free")
                || bed.matches(".is-reserve, .is-prepared") || projectCheckin?.bed === bed.dataset.bedId) {
                moveHint.textContent = "Выберите свободную койку без назначения и резерва.";
                return;
            }
            const person = livePick;
            endMovePicker();
            openRoom(bed.closest("[data-room-card]"), bed);
            checkin.selectPerson(person);
            return;
        }
        if (moveSource && (bed || event.target.closest("[data-room-open]"))) {
            if (!bed || bed === moveSource || bed.disabled || !isTransferredBed(bed) || (activeTools && watchPlace(bed))
                || (bed.dataset.occupied !== "true" && (bed.matches(".is-reserve, .is-prepared") ||
                    projectCheckin?.bed === bed.dataset.bedId))) {
                moveHint.textContent = "Выберите другую доступную койку или жильца для обмена.";
                return;
            }
            const origin = moveSource;
            endMovePicker();
            if (bed.dataset.occupied === "true") startBedSwap(origin, bed);
            else configureRelocation(origin, bed);
            return;
        }
        if (bed) {
            if (bed.dataset.occupied === "true" && Number(bed.dataset.residentId) && activeMapMode === "current") {
                openResidentPanel(Number(bed.dataset.residentId), bed);
            } else {
                openRoom(bed.closest("[data-room-card]"), bed);
            }
            return;
        }
        var roomButton = event.target.closest("[data-room-open]");
        if (roomButton) openRoom(roomButton.closest("[data-room-card]"), null);
    });

    root.querySelectorAll("[data-bed]").forEach(function (bed) {
        renderMapBed(bed);
        if (isTransferredBed(bed) && !bed.disabled) {
            bed.setAttribute("aria-pressed", "false");
        }
    });

    function updateShiftConflicts(previousShifts) {
        root.querySelectorAll("[data-room-card]").forEach(function (room) {
            var messages = [];
            var conflicts = [];
            room.querySelectorAll("[data-bed-block-size]").forEach(function (block) {
                var beds = Array.from(block.querySelectorAll("[data-bed]"));
                var occupied = beds.filter(bed => bed.dataset.occupied === "true");
                var reasons = new Map();
                ["День", "Ночь"].forEach(function (shift) {
                    var group = occupied.filter(bed => bed.dataset.shiftLabel === shift);
                    if (group.length < 3) return;
                    var reason = "Блок " + group[0].dataset.blockLabel + ": " + group.length +
                        (shift === "День" ? " в дневную смену" : " в ночную смену");
                    messages.push(reason);
                    group.forEach(bed => reasons.set(bed, reason));
                });
                beds.forEach(function (bed) {
                    var reason = reasons.get(bed) || "";
                    if (reason || bed.dataset.categoryException) {
                        conflicts.push([bed.dataset.bedId, bed.dataset.residentId, reason, bed.dataset.categoryException]);
                    }
                    var before = previousShifts && previousShifts.get(bed.dataset.occupancyId);
                    var changed = before && (before === "День" || before === "Ночь") && before !== bed.dataset.shiftLabel;
                    if (!reason || bed.dataset.causeOccupancy !== bed.dataset.occupancyId) {
                        delete bed.dataset.causeOccupancy;
                        delete bed.dataset.shiftChange;
                    }
                    if (changed) {
                        bed.classList.remove("shift-just-changed");
                        void bed.offsetWidth;
                        bed.classList.add("shift-just-changed");
                    }
                    if (changed && reason) {
                        bed.dataset.causeOccupancy = bed.dataset.occupancyId;
                        bed.dataset.shiftChange = before + " → " + bed.dataset.shiftLabel;
                    }
                    var explanation = reason;
                    if (reason && bed.dataset.shiftChange) explanation += ". Смена изменилась: " + bed.dataset.shiftChange;
                    if ((bed.dataset.shiftConflict || "") !== explanation) {
                        bed.dataset.shiftConflict = explanation;
                        renderMapBed(bed);
                    }
                });
            });
            room.classList.toggle("has-shift-conflict", messages.length > 0);
            if (room.querySelector('[data-category-exception]:not([data-category-exception=""])')) {
                messages.push("Заселение с исключением");
            }
            var signature = conflicts.length ? JSON.stringify(conflicts) : "";
            if (signature !== (room.dataset.conflictSignature || "")) {
                if (room.hasAttribute("data-room-conflict-unseen")) {
                    room.removeAttribute("data-room-conflict-unseen");
                    if (signature && !room.hidden) void room.offsetWidth;
                }
                room.dataset.conflictSignature = signature;
                room.toggleAttribute("data-room-conflict-unseen", Boolean(signature));
            }
            var header = room.querySelector("[data-room-open]");
            if (header) {
                var description = messages.join(". ");
                header.title = description;
                if (description) header.setAttribute("aria-description", description);
                else header.removeAttribute("aria-description");
            }
        });
    }

    root.addEventListener("settlement:crew-updated", function (event) {
        if (!showingPreparation) return;
        event.detail.forEach(bed => renderMapBed(bed));
        updateShiftConflicts();
        applyFilters();
    });
    root.addEventListener("settlement:preparation-updated", function (event) {
        if (!showingPreparation) return;
        renderMapBed(event.detail.bed);
        updateShiftConflicts();
        refreshResidentSearch();
        updateSelectionSummary();
    });
    root.addEventListener("settlement:preparation-people-updated", function () {
        directoryQuery = null;
        refreshResidentSearch();
    });

    var assignmentsPending = false;
    function canRefreshMap() {
        var focused = document.activeElement;
        return !showingPreparation && !document.hidden && !saving && !dragSourceBed && !moveSource && !livePick && !activeMove && !liveSaving
            && !residentCardSaving && (!openedResident || (residentCardActions.hidden && !residentEditForm.querySelector("details[open]")))
            && (!relocationModal || relocationModal.hidden)
            && !document.querySelector("dialog[open], .app-confirm-modal:not([hidden])")
            && !(focused && root.contains(focused) && focused.matches("input:not([type=search]), textarea, select"));
    }

    async function refreshPublishedAssignments() {
        if (!root.dataset.assignmentsUrl || assignmentsPending || !canRefreshMap()) return;
        assignmentsPending = true;
        var initialMutation = mapMutation;
        try {
            var response = await fetch(root.dataset.assignmentsUrl, {cache: "no-store"});
            if (!response.ok) return;
            var snapshot = await response.json();
            if (!snapshot.beds || !canRefreshMap() || initialMutation !== mapMutation) return;
            var previous = new Map();
            var changedRooms = new Set();
            var changedOccupancy = false;
            var changedSelectedBed = false;
            root.querySelectorAll("[data-room-card] [data-bed][data-bed-id]").forEach(function (bed) {
                var oldId = bed.dataset.occupancyId || "";
                var id = snapshot.bedOccupancies ? snapshot.bedOccupancies[bed.dataset.bedId] : oldId;
                var fields = snapshot.beds[id];
                if (!fields && (id || !snapshot.bedOccupancies || !oldId)) return;
                var room = bed.closest("[data-room-card]");
                if (oldId !== (id || "")) {
                    changedOccupancy = true;
                    if (bed === selectedBed) changedSelectedBed = true;
                } else {
                    previous.set(id, bed.dataset.shiftLabel);
                }
                if (!fields) {
                    changedRooms.add(room);
                    clearBedOccupancy(bed);
                    return;
                }
                if (Object.keys(fields).some(key => bed.dataset[key] !== fields[key])) {
                    changedRooms.add(room);
                    Object.assign(bed.dataset, fields);
                    renderMapBed(bed);
                }
                if (openedResident && String(openedResident.id) === bed.dataset.residentId) {
                    openedResident.work_assignment = {
                        shift_label: fields.shiftLabel,
                        shift_effective_on: fields.shiftEffectiveOn,
                        tooltip_shift_label: fields.tooltipShiftLabel,
                        work_caption: fields.workCaption,
                        work_label: fields.workLabel,
                        assignment_warning: fields.assignmentWarning
                    };
                    if (residentCardActions.hidden && !residentEditForm.querySelector("details[open]") &&
                        !residentEditForm.contains(document.activeElement)) renderResidentPanel(openedResident);
                }
            });
            updateShiftConflicts(previous);
            if (openedResident) syncResidentCardControls();
            if (changedOccupancy) {
                refreshResidentSearch();
                updateSelectionSummary();
            }
            if (changedRooms.has(activeRoom) && !panel.hidden) {
                if (changedSelectedBed) {
                    selectBed(selectedBed);
                    showFeedback("Размещение на этой койке обновлено.", false);
                } else {
                    renderBedCards();
                }
            }
        } catch {
            // Retry on the next poll or on return to the tab.
        } finally {
            assignmentsPending = false;
        }
    }
    updateShiftConflicts();
    window.setInterval(refreshPublishedAssignments, 15000);
    document.addEventListener("visibilitychange", refreshPublishedAssignments);
    window.addEventListener("focus", refreshPublishedAssignments);

    var dragSourceBed = null;
    var dropTargetBed = null;
    var dragTab = null;
    var dragTabTimer = null;

    function setDragTab(button) {
        if (button === dragTab) return;
        clearTimeout(dragTabTimer);
        if (dragTab) dragTab.classList.remove("is-drag-hover");
        dragTab = button;
        if (!button || button.getAttribute("aria-pressed") === "true") return;
        button.classList.add("is-drag-hover");
        dragTabTimer = setTimeout(function () {
            if (dragSourceBed && (showingPreparation || controlHeld && activeMapMode === "current")) button.click();
            button.classList.remove("is-drag-hover");
        }, 450);
    }

    function setDropTarget(bed) {
        if (dropTargetBed === bed) return;
        if (dropTargetBed) dropTargetBed.classList.remove("is-drop-target");
        dropTargetBed = bed;
        if (dropTargetBed) dropTargetBed.classList.add("is-drop-target");
    }

    function clearDragState() {
        setDragTab(null);
        root.classList.remove("is-dragging-resident");
        if (dragSourceBed) dragSourceBed.classList.remove("is-drag-source");
        dragSourceBed = null;
        setDropTarget(null);
    }

    root.addEventListener("dragstart", function (event) {
        if (event.target.closest("[data-plan-resident], [data-watch-drag]")) return;
        var handle = event.target.closest("[data-bed-drag-handle]");
        var bed = handle && handle.closest("[data-bed]");
        if ((!controlHeld && !showingPreparation) || moveSource || livePick || activeMove || swapSource || !bed
            || !isTransferredBed(bed) || !hasMovableSeat(bed) || saving || liveSaving) {
            event.preventDefault();
            return;
        }
        dragSourceBed = bed;
        root.classList.add("is-dragging-resident");
        bed.classList.add("is-drag-source");
        event.dataTransfer.effectAllowed = "move";
        event.dataTransfer.setData("text/plain", bed.dataset.bedId);
        event.dataTransfer.setData("application/x-settlement-bed", bed.dataset.bedId);
    });

    root.addEventListener("dragover", function (event) {
        if (!dragSourceBed) return;
        var tab = event.target.closest(".settlement-toolbar [data-dorm-filter], .settlement-toolbar [data-floor-filter]");
        setDragTab(tab);
        if (tab) {
            event.preventDefault();
            event.dataTransfer.dropEffect = "none";
            setDropTarget(null);
            return;
        }
        var bed = event.target.closest("[data-bed]");
        if (
            (!controlHeld && !showingPreparation)
            || !bed
            || bed === dragSourceBed
            || !isTransferredBed(bed)
            || bed.disabled
            || bed.closest("[data-floor-section]").hidden
        ) {
            setDropTarget(null);
            return;
        }
        event.preventDefault();
        event.dataTransfer.dropEffect = "move";
        setDropTarget(bed);
    });

    root.addEventListener("drop", function (event) {
        var targetBed = event.target.closest("[data-bed]");
        if (
            (!controlHeld && !showingPreparation)
            || !dragSourceBed
            || !targetBed
            || targetBed === dragSourceBed
            || !isTransferredBed(targetBed)
            || targetBed.disabled
            || targetBed.closest("[data-floor-section]").hidden
        ) return;
        event.preventDefault();
        var sourceBed = dragSourceBed;
        clearDragState();
        if (showingPreparation) {
            root.dispatchEvent(new CustomEvent("settlement:preparation-move", {detail: {source: sourceBed, target: targetBed}}));
            return;
        }
        if (activeTools && watchPlace(sourceBed)) {
            if (targetBed.dataset.occupied === "true" || targetBed.matches(".is-reserve, .is-prepared")
                || projectCheckin?.bed === targetBed.dataset.bedId) {
                showMapNotice("Место занято или зарезервировано. Выберите другую койку.", true);
            } else {
                confirmSeatChange("move", targetBed, sourceBed);
            }
            return;
        }
        if (activeTools && watchPlace(targetBed)) {
            showMapNotice("Место назначено другому человеку. Сначала перенесите его в плане.", true);
            return;
        }
        if (targetBed.dataset.occupied === "true") startBedSwap(sourceBed, targetBed);
        else configureRelocation(sourceBed, targetBed);
    });

    root.addEventListener("dragend", clearDragState);
    root.addEventListener("dragleave", function (event) {
        if (dragTab && dragTab.contains(event.target) && !dragTab.contains(event.relatedTarget)) setDragTab(null);
    });

    root.addEventListener("dragstart", function (event) {
        var card = event.target.closest("[data-plan-resident]");
        if (
            !card
            || !controlHeld
            || autoMutationInFlight
            || card.dataset.planDraggable !== "true"
            || activeMapMode !== "next"
        ) return;
        planDragSource = card;
        card.classList.add("is-plan-drag-source");
        event.dataTransfer.effectAllowed = "move";
        event.dataTransfer.setData("text/plain", card.dataset.planResident);
        event.dataTransfer.setData("application/x-settlement-plan-resident", card.dataset.planResident);
    });

    root.addEventListener("dragover", function (event) {
        var target = event.target.closest("[data-plan-bed]");
        if (
            !target
            || !planDragSource
            || !controlHeld
            || autoMutationInFlight
            || activeMapMode !== "next"
            || !target.dataset.targetCalendarSlotId
            || target.contains(planDragSource)
        ) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = "move";
        root.querySelectorAll(".is-plan-drop-target").forEach(function (node) {
            if (node !== target) node.classList.remove("is-plan-drop-target");
        });
        target.classList.add("is-plan-drop-target");
    });

    root.addEventListener("drop", function (event) {
        var target = event.target.closest("[data-plan-bed]");
        if (
            !target
            || !planDragSource
            || !controlHeld
            || autoMutationInFlight
            || activeMapMode !== "next"
            || !target.dataset.targetCalendarSlotId
            || target.contains(planDragSource)
        ) return;
        event.preventDefault();
        var residentId = Number(planDragSource.dataset.planResident);
        clearPlanDragState();
        var reason = askPlanReason();
        if (!reason) return;
        runPlanCorrection(root.dataset.autoMoveUrl, {
            run_id: autoStatePayload.preview.id,
            resident_id: residentId,
            target_calendar_slot_id: Number(target.dataset.targetCalendarSlotId),
            target_physical_bed_id: Number(target.dataset.targetPhysicalBedId),
            reason: reason
        });
    });

    root.addEventListener("dragend", clearPlanDragState);

    if (planLists) {
        planLists.addEventListener("dragover", function (event) {
            if (event.target.closest("[data-plan-bed]")) event.preventDefault();
        });
    }

    root.addEventListener("click", function (event) {
        var exclude = event.target.closest("[data-plan-exclude]");
        var restore = event.target.closest("[data-plan-restore]");
        if (!exclude && !restore) return;
        if (!controlHeld || autoMutationInFlight || activeMapMode !== "next") return;
        var reason = askPlanReason();
        if (!reason) return;
        runPlanCorrection(
            exclude ? root.dataset.autoExcludeUrl : root.dataset.autoRestoreUrl,
            {
                run_id: autoStatePayload.preview.id,
                resident_id: Number((exclude || restore).dataset[exclude ? "planExclude" : "planRestore"]),
                reason: reason
            }
        );
    });

    panelClose.addEventListener("click", closePanel);
    panelRoomLink.addEventListener("click", function () { openRoom(activeRoom, null); });
    panelEmployeeLink.addEventListener("click", function () {
        if (selectedBed) openResidentPanel(Number(selectedBed.dataset.residentId), selectedBed);
    });
    root.addEventListener("settlement:open-resident-card", function (event) {
        openResidentPanel(Number(event.detail.residentId));
    });
    if (roomTransferToggle) roomTransferToggle.addEventListener("click", changeRoomTransfer);
    panelBackdrop.addEventListener("click", closePanel);
    if (employeePanelClose) employeePanelClose.addEventListener("click", closeEmployeePanel);
    if (employeePanelBackdrop) employeePanelBackdrop.addEventListener("click", closeEmployeePanel);
    if (relocationModalClose) relocationModalClose.addEventListener("click", closeRelocationModal);
    if (relocationModalCancel) relocationModalCancel.addEventListener("click", closeRelocationModal);
    if (relocationModalBackdrop) relocationModalBackdrop.addEventListener("click", closeRelocationModal);
    if (autoPreviewModalOpen) autoPreviewModalOpen.addEventListener("click", function () {
        setAutoPreviewModal(true);
        loadAutoState(autoCohort && autoCohort.value, 0);
    });
    if (autoPreviewModalClose) autoPreviewModalClose.addEventListener("click", function () {
        setAutoPreviewModal(false);
    });
    if (autoPreviewModalCancel) autoPreviewModalCancel.addEventListener("click", function () {
        setAutoPreviewModal(false);
    });
    if (autoCohort) autoCohort.addEventListener("change", function () {
        loadAutoState(autoCohort.value, 0);
    });
    if (autoCalculateButton) autoCalculateButton.addEventListener("click", calculateAutoPreview);
    if (autoConfirmButton) autoConfirmButton.addEventListener("click", confirmAutoPreview);
    autoShiftButtons.forEach(function (button) {
        button.addEventListener("click", function () {
            applyAutoPreviewShift(button.dataset.autoApplyShift, false);
        });
    });
    if (autoPreviewModalBackdrop) autoPreviewModalBackdrop.addEventListener("click", function () {
        setAutoPreviewModal(false);
    });
    if (relocateButton) relocateButton.addEventListener("click", function () { startMovePicker(selectedBed); });
    if (movePicker) movePicker.querySelector("[data-move-cancel]").addEventListener("click", cancelMovePicker);
    if (moveReason) moveReason.addEventListener("input", updateSettleButton);
    root.addEventListener("settlement:choose-move-bed", function (event) {
        var id = Number(event.detail.occupancyId);
        if (id > 0) startMovePicker(root.querySelector('[data-bed][data-occupancy-id="' + id + '"]'));
    });
    if (releaseButton) releaseButton.addEventListener("click", confirmRelease);
    root.addEventListener("settlement:refresh-control", refreshControlState);
    if (controlAcquireButton) controlAcquireButton.addEventListener("click", acquireControl);
    if (controlReleaseButton) controlReleaseButton.addEventListener("click", releaseControl);
    [...unsettledPanelToggles, ...liveButtons].forEach(function (toggle) {
        toggle.addEventListener("click", toggleUnsettledPanel);
    });
    if (liveFeedback) {
        unsettledPanel.addEventListener("change", event => {
            const transfer = event.target.closest("[data-live-transfer]");
            if (!transfer) return;
            changeLiveGroup(transfer.closest("[data-unsettled-employee]"), transfer.value);
            transfer.value = "";
        });
        unsettledPanel.addEventListener("click", event => {
            const pick = event.target.closest("[data-live-pick]");
            if (pick) startLivePick(pick.closest("[data-unsettled-employee]"));
            const button = event.target.closest("[data-live-return]");
            if (button) changeLiveGroup(button.closest("[data-unsettled-employee]"), "return");
        });
    }
    if (unsettledPanelClose) {
        unsettledPanelClose.addEventListener("click", function () {
            closeUnsettledPanel(true);
        });
    }
    if (unsettledSearch) {
        unsettledSearch.addEventListener("input", renderUnsettledEmployees);
    }
    unsettledShiftButtons.forEach(function (button) {
        button.addEventListener("click", function () {
            unsettledShift = button.dataset.unsettledShiftFilter;
            unsettledShiftButtons.forEach(function (candidate) {
                var active = candidate === button;
                candidate.classList.toggle("is-active", active);
                candidate.setAttribute("aria-pressed", String(active));
            });
            renderUnsettledEmployees();
        });
    });
    document.addEventListener("keydown", function (event) {
        if (event.key !== "Escape") return;
        if (unsettledPanel && !unsettledPanel.hidden) {
            closeUnsettledPanel(true);
        } else if (autoPreviewModal && !autoPreviewModal.hidden) {
            setAutoPreviewModal(false);
        } else if (relocationModal && !relocationModal.hidden) {
            closeRelocationModal();
        } else if (employeePanel && !employeePanel.hidden) {
            closeEmployeePanel();
        } else if (!panel.hidden) {
            closePanel();
        } else if (moveSource) {
            cancelMovePicker();
        }
    });
    employeeSearch.addEventListener("input", function () {
        window.clearTimeout(searchTimer);
        searchTimer = window.setTimeout(runEmployeeSearch, 220);
    });
    assignmentType.addEventListener("change", function () {
        updateAssignmentEndVisibility();
        updateSettleButton();
    });
    if (assignmentEndInput) {
        assignmentEndInput.addEventListener("input", updateSettleButton);
    }
    settlementForm.addEventListener("input", function (event) {
        if (event.target === approveRosterException) {
            var action = relocationSourceBed ? "Переселить" : "Заселить";
            settleButton.textContent = approveRosterException.checked ? action + " с предупреждением" : action;
            updateSettleButton();
            return;
        }
        setRosterCategoryException();
        updateSettleButton();
    });
    settlementForm.addEventListener("submit", function (event) {
        event.preventDefault();
        if (relocationSourceBed) {
            submitPlacement();
            return;
        }
        confirmPlacement();
    });

    restoreMapSelection();
    applyFilters();
    var entryParams = new URLSearchParams(window.location.search);
    setMapMode(entryParams.get("mode"));
    if (showingPreparation && !returnSetup && entryParams.has("resume")) {
        const action = entryParams.get("resume");
        const selectors = {guests: "[data-external-residents-toggle]", outside: "[data-preparation-watch-open]",
            template: "[data-watch-template-open]"};
        const resumeURL = new URL(location.href);
        resumeURL.searchParams.delete("resume");
        history.replaceState(history.state, "", resumeURL);
        window.addEventListener("load", () => {
            if (!showingPreparation) return;
            if (action.startsWith("bed:")) {
                const item = mapList.querySelector('[data-preparation-bed="' + CSS.escape(action.slice(4)) + '"]');
                if (item) {
                    showMapFloor(item.closest("[data-room-card]"));
                    item.click();
                }
            } else if (Object.hasOwn(selectors, action)) root.querySelector(selectors[action])?.click();
        }, {once: true});
    }
    if ((showingPreparation || activeMapMode === "current") && entryParams.get("vacancies") === "1") setVacancyFocus(true);
    var requestedBed = entryParams.get("bed");
    if (requestedBed && showingPreparation) {
        const plannedBed = mapList.querySelector('[data-preparation-bed="' + CSS.escape(requestedBed) + '"]');
        if (plannedBed && plannedBed.dataset.occupantId === entryParams.get("resident")) {
            showResidentBed({bed: plannedBed});
        }
    }
    if (requestedBed && activeMapMode === "current") {
        var proposedBed = root.querySelector('#settlement-map-list [data-bed-id="' + CSS.escape(requestedBed) + '"]');
        if (proposedBed) {
            showMapFloor(proposedBed.closest("[data-room-card]"));
            proposedBed.classList.add("is-proposed-bed");
            if (projectCheckin && projectCheckin.bed === requestedBed) {
                openRoom(proposedBed.closest("[data-room-card]"), proposedBed);
            } else {
                proposedBed.focus({preventScroll: true});
            }
            proposedBed.scrollIntoView({block: "nearest", inline: "nearest"});
            proposedBed.addEventListener("blur", function () { proposedBed.classList.remove("is-proposed-bed"); }, {once: true});
        }
    }
    if (watchExtensionStateNode) {
        acceptWatchExtensions(JSON.parse(watchExtensionStateNode.textContent), Date.now());
        document.addEventListener("visibilitychange", resumeWatchExtensions);
        document.addEventListener("resume", resumeWatchExtensions);
        window.addEventListener("focus", resumeWatchExtensions);
        window.addEventListener("pageshow", resumeWatchExtensions);
        window.addEventListener("online", resumeWatchExtensions);
    }
    initializeControlLifecycle();
    if (consumeAutoPreviewOpenOnce()) {
        setAutoPreviewModal(true);
        loadAutoState("", 0);
    }
}());
