/* Dispatcher desktop drag session.
   Owns one drag source, its visual state and all drop targets. Board DOM moves,
   server response application and realtime reconciliation stay injected. */
(function (global, document) {
    "use strict";

    function createDispatcherBoardDnD(options) {
        options = options || {};
        var rootDocument = options.document || document;
        var dispatcherPost = options.post;
        var dispatcherMoveExcavatorUrl = options.moveExcavatorUrl || "";
        var dispatcherAssignTruckUrl = options.assignTruckUrl || "";
        var getShiftOpen = options.getShiftOpen || function () { return false; };
        var getBoard = options.getBoard || function () { return null; };
        var getAssignmentStateId = options.getAssignmentStateId || function () { return "0"; };
        var collectComplexAssignmentStates = options.collectComplexAssignmentStates || function () { return {}; };
        var applyHaulAssignmentStates = options.applyHaulAssignmentStates || function () {};
        var applyDesktopTruckAction = options.applyDesktopTruckAction || function (response) { return response; };
        var refreshDesktopBoardAfterStructuralAction = options.refreshDesktopBoardAfterStructuralAction ||
            function (response, localFallback) {
                if (typeof localFallback === "function") localFallback();
                return Promise.resolve(response);
            };
        var activateDesktopComplexFromExcavatorTile = options.activateDesktopComplexFromExcavatorTile || function () {};
        var moveDesktopComplexToExcavatorGarage = options.moveDesktopComplexToExcavatorGarage || function () {};
        var handleDesktopOptimisticBoardError = options.handleStructuralError || function () {};
        var showDispatcherDnDError = options.showError || function () {};
        var requestDispatcherDesktopDangerConfirmation = options.confirmDanger || function () {};
        var draggedTile = null;
        var dragGhost = null;
        var touchDrag = null;

        function dispatcherShiftIsOpen() {
            return Boolean(getShiftOpen());
        }
        function clearDragGhost() {
            if (!dragGhost) return;
            dragGhost.remove();
            dragGhost = null;
        }
        function showDropGarages(tile) {
            var board = getBoard();
            if (!board) return;
            if (tile.dataset.dispatcherDrag === "complex") board.classList.add("is-complex-dragging");
            if (tile.dataset.dispatcherDrag === "excavator") {
                board.classList.add("is-excavator-dragging");
                var grid = board.querySelector("[data-complex-slots]");
                if (grid && grid.scrollHeight > grid.clientHeight) {
                    var bounds = grid.getBoundingClientRect();
                    var first = grid.querySelector(".status-empty[data-complex-slot]");
                    if (first && first.offsetHeight > 0) {
                        var rect = first.getBoundingClientRect();
                        if (rect.top < bounds.top - 1 || rect.bottom > bounds.bottom + 1) {
                            first.scrollIntoView({block: "nearest", inline: "nearest"});
                        }
                    }
                }
            }
            if (tile.dataset.complexTruck === "true" && tile.dataset.dispatcherDrag !== "bucket-home") {
                board.classList.add("is-truck-dragging");
            }
        }
        function liftTouchTile(session) {
            var tile = session.tile;
            var canvas = tile.closest("[data-dispatcher-canvas]");
            session.scale = (canvas && parseFloat(canvas.style.getPropertyValue("--dispatcher-canvas-scale"))) || 1;
            var rect = tile.getBoundingClientRect();
            var style = global.getComputedStyle(tile);
            // Оставляем место в сетке. Саму карточку поднимаем над её
            // прокручиваемым контейнером, не прерывая касание и не клонируя DOM.
            var slot = rootDocument.createElement("div");
            slot.className = "dispatcher-touch-slot";
            slot.setAttribute("aria-hidden", "true");
            slot.style.gridArea = style.gridArea;
            slot.style.order = style.order;
            session.slot = slot;
            tile.before(slot);
            if (tile.dataset.complexTruck === "true") {
                session.source = tile.closest("[data-dispatcher-drop='complex']");
                if (session.source) session.source.classList.add("dispatcher-touch-source");
            }
            tile.style.setProperty("--drag-width", rect.width / session.scale + "px");
            tile.style.setProperty("--drag-height", rect.height / session.scale + "px");
            tile.classList.add("dispatcher-dragging", "dispatcher-touch-lift");
            showDropGarages(tile);
            var origin = tile.getBoundingClientRect();
            session.anchorX = session.x - rect.left + origin.left;
            session.anchorY = session.y - rect.top + origin.top;
            moveTouchTile(session);
        }
        function moveTouchTile(session) {
            // clientX/Y и rect уже в одной системе координат при щипке.
            // Компенсируем только уменьшение холста самого пульта.
            var x = (session.x - session.anchorX) / session.scale;
            var y = (session.y - session.anchorY) / session.scale;
            session.tile.style.translate = x + "px " + y + "px";
        }
        function resetSession() {
            if (touchDrag) {
                touchDrag.tile.classList.remove("dispatcher-touch-pending");
                global.clearTimeout(touchDrag.timer);
                if (touchDrag.frame) global.cancelAnimationFrame(touchDrag.frame);
                if (touchDrag.slot) {
                    var tile = touchDrag.tile;
                    touchDrag.slot.remove();
                    if (touchDrag.source) touchDrag.source.classList.remove("dispatcher-touch-source");
                    tile.classList.remove("dispatcher-touch-lift", "is-over-target");
                    tile.style.removeProperty("--drag-width");
                    tile.style.removeProperty("--drag-height");
                    tile.style.removeProperty("translate");
                }
                touchDrag = null;
            }
            if (draggedTile) {
                draggedTile.classList.remove("dispatcher-dragging");
            }
            var board = getBoard();
            if (board) board.classList.remove("is-complex-dragging", "is-truck-dragging", "is-excavator-dragging");
            clearDragGhost();
            draggedTile = null;
            rootDocument.querySelectorAll(".dispatcher-drop-target").forEach(function (target) {
                target.classList.remove("dispatcher-drop-target");
            });
        }

        if (typeof rootDocument.addEventListener === "function") {
            rootDocument.addEventListener("touchstart", function (event) {
                if (touchDrag && event.touches.length > 1) resetSession();
            }, {capture: true, passive: true});
            rootDocument.addEventListener("visibilitychange", function () {
                if (touchDrag && rootDocument.hidden) resetSession();
            });
        }
        if (rootDocument.defaultView) {
            var cancelTouch = function () { if (touchDrag) resetSession(); };
            rootDocument.defaultView.addEventListener("orientationchange", cancelTouch);
            rootDocument.defaultView.addEventListener("blur", cancelTouch);
        }

        function bindTouchDrag(tile) {
            function getTouch(event) {
                return touchDrag && touchDrag.tile === tile &&
                    Array.from(event.changedTouches).find(function (touch) {
                        return touch.identifier === touchDrag.id;
                    });
            }

            function targetAt(x, y) {
                var hit = rootDocument.elementFromPoint(x, y);
                var target = hit && hit.closest("[data-dispatcher-drop], [data-complex-slots]");
                if (!target || target.contains(tile)) return null;
                target = placementTarget(tile, target);
                return canPlaceTile(tile, target) ? target : null;
            }

            tile.addEventListener("contextmenu", function (event) {
                if (tile.closest("[data-dispatcher-phone-layout]")) event.preventDefault();
            });
            tile.addEventListener("touchstart", function (event) {
                if (!tile.closest("[data-dispatcher-phone-layout]") ||
                    event.target.closest("[data-dispatcher-drag]") !== tile) return;
                if (event.touches.length !== 1) {
                    if (touchDrag) resetSession();
                    return;
                }
                var control = event.target.closest("button, a, input, select, textarea");
                if ((control && control !== tile) || !dispatcherShiftIsOpen() ||
                    tile.classList.contains("is-assigned") || tile.classList.contains("is-placeholder")) return;
                var touch = event.changedTouches[0];
                var session = {tile: tile, id: touch.identifier, x: touch.clientX, y: touch.clientY, target: null};
                session.startX = session.x;
                session.startY = session.y;
                if (touchDrag) resetSession();
                touchDrag = session;
                tile.classList.add("dispatcher-touch-pending");
                session.timer = global.setTimeout(function () {
                    if (!tile.isConnected || !dispatcherShiftIsOpen()) {
                        resetSession();
                        return;
                    }
                    draggedTile = tile;
                    tile.classList.remove("dispatcher-touch-pending");
                    liftTouchTile(session);
                }, 260);
            }, {passive: true});
            tile.addEventListener("touchmove", function (event) {
                var touch = getTouch(event);
                if (!touch) return;
                if (event.touches.length !== 1 || (!draggedTile &&
                    Math.hypot(touch.clientX - touchDrag.x, touch.clientY - touchDrag.y) > 8)) {
                    resetSession();
                    return;
                }
                if (!draggedTile) return;
                event.preventDefault();
                var session = touchDrag;
                session.x = touch.clientX;
                session.y = touch.clientY;
                if (session.frame) return;
                session.frame = global.requestAnimationFrame(function () {
                    if (touchDrag !== session) return;
                    session.frame = null;
                    var target = targetAt(session.x, session.y);
                    moveTouchTile(session);
                    if (target === session.target) return;
                    if (session.target) session.target.classList.remove("dispatcher-drop-target");
                    if (target) target.classList.add("dispatcher-drop-target");
                    tile.classList.toggle("is-over-target", Boolean(target));
                    session.target = target;
                });
            }, {passive: false});
            tile.addEventListener("touchend", function (event) {
                var touch = getTouch(event);
                if (!touch) return;
                // Гараж может раскрыться прямо под пальцем. Одно удержание не меняет расстановку.
                var moved = Math.hypot(touch.clientX - touchDrag.startX, touch.clientY - touchDrag.startY) > 4;
                var target = draggedTile === tile && moved && !event.touches.length ? targetAt(touch.clientX, touch.clientY) : null;
                if (draggedTile === tile) event.preventDefault();
                resetSession();
                if (target) placeTile(tile, target);
            }, {passive: false});
            tile.addEventListener("touchcancel", function (event) {
                if (getTouch(event)) resetSession();
            });
        }
        function bindDragTile(tile) {
            if (!tile || tile.dataset.dragBound === "true") return;
            tile.dataset.dragBound = "true";
            bindTouchDrag(tile);
            tile.addEventListener("dragstart", function (event) {
                if (touchDrag) {
                    event.preventDefault();
                    event.stopPropagation();
                    return;
                }
                if (!dispatcherShiftIsOpen()) {
                    event.preventDefault();
                    resetSession();
                    return;
                }
                if (tile.dataset.complexTruck === "true") event.stopPropagation();
                if (tile.classList.contains("is-assigned") || tile.classList.contains("is-placeholder")) {
                    event.preventDefault();
                    resetSession();
                    return;
                }
                draggedTile = tile;
                tile.classList.add("dispatcher-dragging");
                showDropGarages(tile);
                if (tile.dataset.dispatcherDrag === "complex") {
                    var progress = tile.querySelector(".equipment-progress-complex");
                    if (progress) {
                        dragGhost = progress.cloneNode(true);
                        dragGhost.className = "dispatcher-drag-ghost";
                        rootDocument.body.appendChild(dragGhost);
                        event.dataTransfer.setDragImage(dragGhost, 28, 28);
                    }
                }
                event.dataTransfer.effectAllowed = "move";
                event.dataTransfer.setData("text/plain", tile.dataset.equipmentName || "");
            });
            tile.addEventListener("dragend", function (event) {
                if (tile.dataset.complexTruck === "true") event.stopPropagation();
                resetSession();
            });
        }
        function postStructuralAssignment(payload) {
            return dispatcherPost(dispatcherAssignTruckUrl, payload, { queueOnNetworkFailure: false })
                .then(function (response) { return refreshDesktopBoardAfterStructuralAction(response); })
                .catch(handleDesktopOptimisticBoardError);
        }

        function bindRestore(button) {
            if (button.dataset.transferBound) return;
            button.dataset.transferBound = "true";
            button.addEventListener("keydown", function (event) { event.stopPropagation(); });
            button.addEventListener("dragstart", function (event) {
                event.preventDefault();
                event.stopPropagation();
            });
            button.addEventListener("click", function (event) {
                event.stopPropagation();
                if (!dispatcherShiftIsOpen() || button.disabled) return;
                button.disabled = true;
                var source = button.closest("[data-dispatcher-drop='complex']");
                postStructuralAssignment({
                    action: "restore_complex",
                    excavator_id: source.dataset.equipmentId,
                    transfer_id: button.dataset.truckTransferReturn
                }).finally(function () { button.disabled = false; });
            });
        }

        function updateTransferState(card, truckId, stateId) {
            if (!card || !card.dataset.truckTransferStates) return;
            var states = JSON.parse(card.dataset.truckTransferStates);
            if (stateId) {
                states[truckId] = stateId;
                var restore = card.querySelector("[data-truck-transfer-return]");
                if (restore) restore.remove();
            } else {
                delete states[truckId];
            }
            card.dataset.truckTransferStates = JSON.stringify(states);
        }

        // Для экскаватора из гаража всё поле ведёт к первому плюсу.
        // Для самосвалов и переноса состава важен конкретный комплекс.
        function placementTarget(tile, target) {
            if (!target || !tile || tile.dataset.dispatcherDrag !== "excavator") return target;
            var grid = target.dataset.dispatcherDrop === "complex" ? target.parentNode : target;
            if (!grid || grid.dataset.complexSlots === undefined) return target;
            return grid.querySelector(".status-empty[data-complex-slot]");
        }

        function canPlaceTile(tile, target) {
            if (!dispatcherShiftIsOpen() || !tile || !target ||
                tile.classList.contains("is-assigned") || tile.classList.contains("is-placeholder")) return false;
            var kind = tile.dataset.dispatcherDrag;
            var destination = target.dataset.dispatcherDrop;
            if (kind === "bucket-home" && destination !== "complex") return false;
            if (destination === "complex") {
                if (kind === "excavator") {
                    return !tile.classList.contains("is-placing-excavator") &&
                        !target.classList.contains("is-placing-excavator");
                }
                if (target.classList.contains("status-empty")) return false;
                if (tile.dataset.complexTruck === "true" && target.contains && target.contains(tile)) return false;
                if (target.dataset.loadingSettingsBlocked === "true") return false;
                if (kind === "bucket-home") {
                    return Boolean(tile.dataset.bucketTruckId && tile.dataset.freeBucketId && target.dataset.equipmentId);
                }
                if (kind === "complex") {
                    return Boolean(target.dataset.truckTransferStates && tile.dataset.equipmentId !== target.dataset.equipmentId &&
                        tile.dataset.truckTransferStates && tile.dataset.truckTransferStates !== "{}");
                }
                return kind === "truck" && Boolean(target.dataset.equipmentId);
            }
            if (destination === "excavator-garage") return kind === "complex";
            if (destination !== "truck-garage") return false;
            if (kind !== "complex") return tile.dataset.complexTruck === "true";
            return tile.dataset.truckTransferStates
                ? tile.dataset.truckTransferStates !== "{}"
                : Object.keys(collectComplexAssignmentStates(tile)).length > 0;
        }

        function placeTile(tile, target) {
            target = placementTarget(tile, target);
            if (!canPlaceTile(tile, target)) return false;
            var kind = tile.dataset.dispatcherDrag;
            var destination = target.dataset.dispatcherDrop;
            if (destination === "complex") {
                if (kind === "complex") {
                    var states = JSON.parse(tile.dataset.truckTransferStates);
                    var count = Object.keys(states).length;
                    requestDispatcherDesktopDangerConfirmation({
                        title: "Перевести самосвалы?",
                        message: tile.dataset.zoneLabel + " → " + target.dataset.zoneLabel + " · машин: " + count,
                        acceptLabel: "Перевести самосвалы",
                        action: function () {
                            postStructuralAssignment({
                                action: "transfer_complex",
                                excavator_id: tile.dataset.equipmentId,
                                target_excavator_id: target.dataset.equipmentId,
                                expected_assignment_states: states
                            });
                        }
                    });
                } else if (kind === "bucket-home") {
                    // Две плитки замещаются одним серверным фрагментом. Отпечаток не копируем.
                    postStructuralAssignment({
                        action: "assign_from_bucket",
                        truck_id: tile.dataset.bucketTruckId,
                        excavator_id: target.dataset.equipmentId,
                        expected_assignment_state_id: getAssignmentStateId(tile),
                        expected_free_bucket_id: tile.dataset.freeBucketId
                    });
                } else if (kind === "excavator") {
                    // До ответа удерживаем ряд и исключаем повторный сброс в то же место.
                    tile.classList.add("is-placing-excavator");
                    target.classList.add("is-placing-excavator");
                    dispatcherPost(dispatcherMoveExcavatorUrl, {
                        excavator_id: tile.dataset.equipmentId,
                        zone: "active",
                        expected_zone: "inactive"
                    }, { queueOnNetworkFailure: false }).then(function (response) {
                        return refreshDesktopBoardAfterStructuralAction(response, function () {
                            activateDesktopComplexFromExcavatorTile(tile, target);
                        });
                    }).catch(handleDesktopOptimisticBoardError).finally(function () {
                        tile.classList.remove("is-placing-excavator");
                        target.classList.remove("is-placing-excavator");
                    });
                } else {
                    var previousComplex = tile.dataset.complexTruck === "true" && tile.closest("[data-dispatcher-drop='complex']");
                    dispatcherPost(dispatcherAssignTruckUrl, {
                        action: "assign",
                        truck_id: tile.dataset.equipmentId,
                        excavator_id: target.dataset.equipmentId,
                        expected_assignment_state_id: getAssignmentStateId(tile)
                    }).then(function (response) {
                        if (response && !response.queued) {
                            updateTransferState(previousComplex, tile.dataset.equipmentId);
                            updateTransferState(target, tile.dataset.equipmentId, response.assignment_state_id);
                        }
                        return applyDesktopTruckAction(response, {
                            type: "assign", truckTile: tile, complexCard: target
                        });
                    }).catch(showDispatcherDnDError);
                }
                return true;
            }
            if (kind !== "complex") {
                var releasedFrom = tile.dataset.complexTruck === "true" && tile.closest("[data-dispatcher-drop='complex']");
                dispatcherPost(dispatcherAssignTruckUrl, {
                    action: "release",
                    truck_id: tile.dataset.equipmentId,
                    expected_assignment_state_id: getAssignmentStateId(tile)
                }).then(function (response) {
                    if (response && !response.queued) updateTransferState(releasedFrom, tile.dataset.equipmentId);
                    return applyDesktopTruckAction(response, { type: "release", truckTile: tile });
                }).catch(showDispatcherDnDError);
                return true;
            }
            // Состав должен совпадать с тем, который диспетчер видел при подтверждении.
            // Временно работающие под чужим ковшом машины остаются в штатной расстановке.
            var assignmentStates = tile.dataset.truckTransferStates
                ? JSON.parse(tile.dataset.truckTransferStates) : collectComplexAssignmentStates(tile);
            var truckCount = Object.keys(assignmentStates).length;
            if (destination === "excavator-garage") {
                var excavator = (tile.dataset.equipmentName || tile.dataset.excavatorSlot || tile.dataset.zoneLabel || "").trim();
                var truckLabel = "";
                var timing = "";
                if (truckCount) {
                    var form = new Intl.PluralRules("ru").select(truckCount);
                    truckLabel = truckCount + " " + ({one: "самосвал", few: "самосвала", many: "самосвалов"})[form];
                    timing = "Снятие " + (truckCount === 1 ? "назначения" : "назначений") + " займёт до 5 минут.";
                }
                requestDispatcherDesktopDangerConfirmation({
                    title: "Расформировать комплекс?",
                    message: "Вернуть в гараж экскаватор" + (excavator ? " " + excavator : "") +
                        (truckCount ? " и " + truckLabel + "? " + timing : "?"),
                    disband: {excavator: excavator, trucks: truckLabel, timing: timing},
                    acceptLabel: "Расформировать",
                    action: function () {
                        dispatcherPost(dispatcherMoveExcavatorUrl, {
                            excavator_id: tile.dataset.equipmentId,
                            zone: "inactive",
                            expected_zone: "active",
                            expected_assignment_states: assignmentStates
                        }, { queueOnNetworkFailure: false }).then(function (response) {
                            return refreshDesktopBoardAfterStructuralAction(response, function () {
                                applyHaulAssignmentStates(response, tile);
                                moveDesktopComplexToExcavatorGarage(tile);
                            });
                        }).catch(handleDesktopOptimisticBoardError);
                    }
                });
            } else {
                var name = (tile.dataset.equipmentName || "комплекс").trim();
                requestDispatcherDesktopDangerConfirmation({
                    title: "Снять все самосвалы?",
                    message: "Снять все самосвалы комплекса " + name + " (" + truckCount +
                        " шт.)? Экскаватор останется на месте, самосвалы уйдут в гараж через 5 минут.",
                    acceptLabel: "Снять самосвалы",
                    action: function () {
                        dispatcherPost(dispatcherAssignTruckUrl, {
                            action: "release_complex",
                            excavator_id: tile.dataset.equipmentId,
                            expected_assignment_states: assignmentStates
                        }, { queueOnNetworkFailure: false }).then(function (response) {
                            if (response && !response.queued && tile.dataset.truckTransferStates) {
                                tile.dataset.truckTransferStates = "{}";
                            }
                            return applyDesktopTruckAction(response, { type: "release_complex", complexCard: tile });
                        }).catch(showDispatcherDnDError);
                    }
                });
            }
            return true;
        }

        function bindDropTarget(target) {
            if (!target || target.dataset.dispatcherDropBound === "true") return;
            target.dataset.dispatcherDropBound = "true";
            function handleDropEvent(event) {
                // Сетка ловит только промежутки. События с карточек уже обработаны на них.
                if (target.dataset.complexSlots !== undefined && event.target !== target) return;
                var destination = placementTarget(draggedTile, target);
                if (!destination) return;
                if (event.type === "dragleave") {
                    if (event.relatedTarget && target.contains(event.relatedTarget)) return;
                    destination.classList.remove("dispatcher-drop-target");
                    return;
                }
                if (!canPlaceTile(draggedTile, destination)) return;
                event.preventDefault();
                if (event.type === "drop") {
                    destination.classList.remove("dispatcher-drop-target");
                    placeTile(draggedTile, destination);
                } else {
                    destination.classList.add("dispatcher-drop-target");
                }
            }
            ["dragenter", "dragover", "dragleave", "drop"].forEach(function (type) {
                target.addEventListener(type, handleDropEvent);
            });
        }
        function bind() {
            rootDocument.querySelectorAll("[data-dispatcher-drag]").forEach(bindDragTile);
            if (!dispatcherShiftIsOpen()) return;
            rootDocument.querySelectorAll("[data-truck-transfer-return]").forEach(bindRestore);
            rootDocument.querySelectorAll("[data-complex-slots]").forEach(bindDropTarget);
            rootDocument.querySelectorAll("[data-dispatcher-drop='complex']").forEach(bindDropTarget);
            rootDocument.querySelectorAll("[data-dispatcher-drop='excavator-garage']").forEach(bindDropTarget);
            rootDocument.querySelectorAll("[data-dispatcher-drop='truck-garage']").forEach(bindDropTarget);
        }

        return {
            bind: bind,
            bindDragTile: bindDragTile,
            placeTile: placeTile,
            resetSession: resetSession
        };
    }

    global.createDispatcherBoardDnD = createDispatcherBoardDnD;
})(window, document);
