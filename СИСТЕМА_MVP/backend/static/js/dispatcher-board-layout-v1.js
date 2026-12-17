/* Dispatcher desktop board layout.
   Owns only ordering, empty placeholders and responsive garage/grid presentation.
   Commands, assignment state, drag-and-drop and realtime remain outside this module. */
(function (global, document) {
    "use strict";

    function createDispatcherBoardLayout(options) {
        options = options || {};
        var hostDocument = options.document || document;

        function getDesktopEquipmentSortNumber(tile) {
            if (!tile) return 999999;
            var candidates = [
                tile.dataset.excavatorSlot,
                tile.dataset.equipmentSort,
                tile.dataset.equipmentNumber,
                tile.dataset.equipmentName
            ];
            for (var index = 0; index < candidates.length; index += 1) {
                var match = String(candidates[index] || "").match(/\d+/);
                if (match) return parseInt(match[0], 10);
            }
            var label = tile.querySelector("strong");
            var number = label && label.textContent.match(/\d+/);
            return number ? parseInt(number[0], 10) : 999999;
        }

        function getDesktopEquipmentSortLabel(tile) {
            if (!tile) return "";
            return String(tile.dataset.equipmentName || (tile.textContent || "")).trim();
        }

        function compareDesktopEquipmentTiles(a, b) {
            var numberDiff = getDesktopEquipmentSortNumber(a) - getDesktopEquipmentSortNumber(b);
            if (numberDiff !== 0) return numberDiff;
            return getDesktopEquipmentSortLabel(a).localeCompare(getDesktopEquipmentSortLabel(b), "ru", { numeric: true });
        }

        function sortEquipmentList(container, selector) {
            if (!container) return;
            Array.from(container.querySelectorAll(selector))
                .sort(compareDesktopEquipmentTiles)
                .forEach(function (tile, index) {
                    // Техника идёт перед пустыми местами. Уже стоящие на месте
                    // плитки не отсоединяем при каждом обновлении состояния.
                    var current = container.children[index];
                    if (current !== tile) container.insertBefore(tile, current || null);
                });
        }

        var garageRows = 12;

        function fillGarageSlots(garage, kind, count) {
            if (!garage) return;
            var slots = garage.querySelectorAll(".is-placeholder");
            for (var index = count; index < slots.length; index += 1) {
                slots[index].remove();
            }
            for (var next = slots.length; next < count; next += 1) {
                var slot = hostDocument.createElement("article");
                slot.className = kind === "truck"
                    ? "dispatcher-truck-tile is-placeholder"
                    : "dispatcher-equipment-tile dispatcher-excavator-garage-tile status-empty is-placeholder";
                slot.setAttribute("aria-hidden", "true");
                slot.innerHTML = '<img src="/static/img/equipment/' + kind + '-gray.png" alt="">';
                garage.appendChild(slot);
            }
        }

        // Подсказка не выбирает место в очереди и не запускает назначение.
        var clearSlotHint = null;
        function hintExcavators() {
            if (clearSlotHint) clearSlotHint();
            var garage = hostDocument.querySelector("[data-dispatcher-excavator-garage]");
            if (!garage) return;
            var events = new AbortController();
            var timer = global.setTimeout(clear, 4400);
            function clear() {
                global.clearTimeout(timer);
                events.abort();
                garage.classList.remove("is-showing-excavators");
                clearSlotHint = null;
            }
            clearSlotHint = clear;
            garage.classList.add("is-showing-excavators");
            // Снимаем подсветку до захвата карточки мышью или пальцем.
            ["pointerdown", "keydown", "visibilitychange"].forEach(function (type) {
                hostDocument.addEventListener(type, clear, {capture: true, signal: events.signal});
            });
        }

        function refreshSlotHints(board, hasExcavators) {
            var grid = board.querySelector("[data-complex-slots]");
            if (!grid || !hostDocument.querySelector("[data-excavator-slot-hints]")) return;
            var enabled = hasExcavators && board.dataset.dispatcherShiftOpen === "true";
            if (!enabled && clearSlotHint) clearSlotHint();
            grid.querySelectorAll(".dispatcher-complex-card.status-empty").forEach(function (slot) {
                var button = slot.querySelector(".dispatcher-slot-hint");
                if (!enabled) {
                    if (button) button.remove();
                    return;
                }
                if (button) return;
                button = hostDocument.createElement("button");
                button.type = "button";
                button.className = "dispatcher-slot-hint";
                button.setAttribute("aria-label", "Подсветить экскаваторы в гараже для переноса на поле");
                button.addEventListener("click", hintExcavators);
                slot.appendChild(button);
            });
        }

        function refreshExcavatorGarage() {
            var board = hostDocument.querySelector(".dispatcher-board");
            var excavatorGarage = hostDocument.querySelector("[data-dispatcher-excavator-garage]");
            if (!board || !excavatorGarage) return;
            var garage = excavatorGarage.querySelector(".dispatcher-excavators");
            sortEquipmentList(garage, ".dispatcher-excavator-garage-tile:not(.is-placeholder)");
            var activeTiles = excavatorGarage.querySelectorAll("[data-garage-item='excavator']:not(.is-assigned)");
            board.classList.toggle("is-excavator-garage-empty", activeTiles.length === 0);
            refreshSlotHints(board, activeTiles.length > 0);
            var occupied = excavatorGarage.querySelectorAll(".dispatcher-excavator-garage-tile:not(.is-placeholder)");
            fillGarageSlots(garage, "excavator", Math.max(0, garageRows - occupied.length));
        }

        function refreshTruckGarage() {
            var board = hostDocument.querySelector(".dispatcher-board");
            if (!board) return;
            var garage = hostDocument.querySelector(".dispatcher-trucks");
            sortEquipmentList(garage, "[data-garage-item='truck']:not(.is-placeholder)");
            if (!garage) return;
            var freeTrucks = garage.querySelectorAll("[data-garage-item='truck']:not(.is-assigned)");
            board.classList.toggle("is-truck-garage-empty", freeTrucks.length === 0);
            fillGarageSlots(garage, "truck", Math.max(0, garageRows - freeTrucks.length));
        }

        // Запоминаем только порядок действующих комплексов. Состав задаёт сервер.
        var slotsKey = "dispatcher:complex-slots:v1";
        var complexOrder = null;

        function readComplexOrder() {
            try {
                var stored = JSON.parse(global.localStorage.getItem(slotsKey));
                if (Array.isArray(stored)) return stored;
            } catch (_) { /* Доступ к хранилищу может быть отключён. */ }
            return [];
        }

        function arrangeComplexSlots(active, empty) {
            if (!complexOrder) complexOrder = readComplexOrder();
            var remaining = new Map(active.map(function (card) { return [card.dataset.equipmentId, card]; }));
            var ordered = [];
            // Пропуски старой раскладки и выбывшие машины не занимают места.
            complexOrder.forEach(function (id) {
                if (!remaining.has(id)) return;
                ordered.push(remaining.get(id));
                remaining.delete(id);
            });
            remaining.forEach(function (card) { ordered.push(card); });
            var next = ordered.map(function (card) { return card.dataset.equipmentId; });
            if (next.length !== complexOrder.length || next.some(function (id, index) { return complexOrder[index] !== id; })) {
                complexOrder = next;
                try {
                    global.localStorage.setItem(slotsKey, JSON.stringify(next));
                } catch (_) { /* До перезагрузки используем раскладку в памяти. */ }
            }
            var visible = Math.max(9, Math.ceil(active.length / 3) * 3);
            ordered.concat(empty).forEach(function (card, index) {
                // Сохраняем исходный порядок DOM для сверки с фрагментом при автообновлении.
                if (card.dataset.complexSlot !== String(index)) {
                    card.style.setProperty("order", String(index));
                    card.dataset.complexSlot = String(index);
                }
                card.classList.toggle("is-reserve-row", index >= visible);
                card.classList.toggle("is-next-row", active.length === visible && index >= visible && index < visible + 3);
            });
        }

        function normalizeComplexGrid() {
            var grid = hostDocument.querySelector(".dispatcher-zone-grid");
            if (!grid) return;
            var cards = Array.from(grid.querySelectorAll(".dispatcher-complex-card"));
            var stableOrder = grid.dataset.stableComplexOrder !== undefined;
            function complexNumber(card) {
                var number = String(card.dataset.zoneLabel || card.dataset.excavatorSlot || "").match(/\d+/);
                return number ? Number(number[0]) : 9999;
            }
            function compareText(left, right) {
                if (left === right) return 0;
                return left < right ? -1 : 1;
            }
            function sortWeight(card) {
                if (card.classList.contains("status-red") || card.classList.contains("status-danger")) return 0;
                if (card.classList.contains("status-orange")) return 1;
                if (card.classList.contains("status-yellow") || card.classList.contains("status-risk")) return 2;
                if (card.classList.contains("status-blue")) return 3;
                if (card.classList.contains("status-green") || card.classList.contains("status-normal")) return 4;
                return 5;
            }
            var active = cards
                .filter(function (card) { return !card.classList.contains("status-empty"); })
                .sort(function (a, b) {
                    if (stableOrder) {
                        return complexNumber(a) - complexNumber(b) ||
                            compareText(a.dataset.zoneLabel || "", b.dataset.zoneLabel || "") ||
                            compareText(a.dataset.equipmentId || "", b.dataset.equipmentId || "");
                    }
                    var statusDiff = sortWeight(a) - sortWeight(b);
                    if (statusDiff !== 0) return statusDiff;
                    return (parseInt(a.dataset.excavatorSlot || "999", 10) || 999) - (parseInt(b.dataset.excavatorSlot || "999", 10) || 999);
                });
            var empty = cards.filter(function (card) { return card.classList.contains("status-empty"); });
            if (grid.dataset.complexSlots !== undefined) {
                arrangeComplexSlots(active, empty);
                return;
            }
            var ordered = active.concat(empty);
            if (ordered.every(function (card, index) { return card === cards[index]; })) return;
            ordered.forEach(function (card) { grid.appendChild(card); });
        }

        return {
            sortEquipmentList: sortEquipmentList,
            refreshTruckGarage: refreshTruckGarage,
            refreshExcavatorGarage: refreshExcavatorGarage,
            normalizeComplexGrid: normalizeComplexGrid
        };
    }

    global.createDispatcherBoardLayout = createDispatcherBoardLayout;
})(window, document);
