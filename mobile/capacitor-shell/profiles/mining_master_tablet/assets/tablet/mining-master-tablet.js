/* APK-only presentation adapter. All operations stay in the existing role handlers. */
(function (global) {
    "use strict";
    var VERSION = "1.8.13";
    function supportsShell(version) {
        var match = /^mining-master-mobile-shell-v([0-9]+)$/.exec(version || "");
        return !!match && Number(match[1]) >= 165;
    }
    var RELATED_PATHS = [
        "/mining-master/tablet/dispatcher/reports/", "/mining-master/tablet/dispatcher/shift-log/", "/mining-master/tablet/dispatcher/management/",
        "/mining-master/tablet/dispatcher/mining-volumes/", "/mining-master/tablet/dispatcher/transport/", "/mining-master/tablet/dispatcher/downtimes/",
        "/mining-master/tablet/dispatcher/shift-reports/trucks/", "/mining-master/tablet/dispatcher/shift-reports/excavation/",
        "/mining-master/tablet/dispatcher/shift-reports/hourly/", "/mining-master/tablet/dispatcher/shift-reports/hourly-grid/",
        "/mining-master/tablet/reports/customer-daily/", "/mining-master/tablet/reports/shift-analytics/", "/mining-master/tablet/reports/volume/", "/mining-master/tablet/reports/templates/", "/mining-master/tablet/reports/downtimes/"
    ];
    var SOURCE = "[data-dispatcher-drag][data-equipment-id]";
    var EXCAVATORS = ".dispatcher-complex-card[data-dispatcher-drop='complex'][data-equipment-id][data-dispatcher-drop-bound='true']";
    var MODALS = ".app-confirm-modal:not([hidden]), .dispatcher-notice-modal:not([hidden]), [data-gd-equipment-detail]:not([hidden]), [data-mm-shift-plan-detail]:not([hidden])";

    function allowedLocation(location) {
        return location.protocol === "https:" && location.hostname === "mining-master.driverform.ru" &&
            (!location.port || location.port === "443") &&
            location.pathname.replace(/\/+$/, "") === "/mining-master/tablet";
    }
    function allowedRelatedLocation(location) {
        return location.protocol === "https:" && location.hostname === "mining-master.driverform.ru" &&
            (!location.port || location.port === "443") && RELATED_PATHS.indexOf(location.pathname) >= 0;
    }
    function snapshot(source, board) {
        return {
            source: source,
            board: board,
            kind: source.dataset.dispatcherDrag,
            id: source.dataset.equipmentId,
            assignment: source.dataset.haulAssignmentStateId || "",
            zone: source.dataset.placementZone || "",
            assignedZone: source.dataset.assignedZone || "",
            complexTruck: source.dataset.complexTruck || "",
            consumed: false
        };
    }
    function canDrop(selection, target, context) {
        if (!selection || selection.consumed || !context.compatible || !context.shiftOpen || !context.ownShiftOpen || context.observer || context.modalOpen) return false;
        var source = selection.source;
        if (!source || !source.isConnected || !target || !target.isConnected || !selection.board || !selection.board.isConnected) return false;
        if (context.board !== selection.board || !selection.board.contains(source) || !selection.board.contains(target)) return false;
        if (source.dataset.dragBound !== "true" || target.dataset.dispatcherDropBound !== "true") return false;
        if (source.classList.contains("is-placeholder") || source.classList.contains("is-assigned")) return false;
        if (source.dataset.equipmentId !== selection.id || source.dataset.dispatcherDrag !== selection.kind ||
            (source.dataset.haulAssignmentStateId || "") !== selection.assignment ||
            (source.dataset.placementZone || "") !== selection.zone ||
            (source.dataset.assignedZone || "") !== selection.assignedZone ||
            (source.dataset.complexTruck || "") !== selection.complexTruck) return false;
        var destination = target.dataset.dispatcherDrop;
        if (selection.kind === "excavator") return destination === "complex";
        if (selection.kind === "complex") return destination === "excavator-garage" || destination === "truck-garage";
        if (selection.kind !== "truck") return false;
        if (destination === "truck-garage") return source.dataset.complexTruck === "true";
        if (destination !== "complex" || !target.dataset.equipmentId) return false;
        return source.closest("[data-dispatcher-drop='complex']") !== target;
    }
    function dispatchExistingDrop(selection, target, context, constructors) {
        if (!canDrop(selection, target, context)) return false;
        var transfer = new constructors.DataTransfer();
        var source = selection.source;
        selection.consumed = true;
        var started = false;
        try {
            var start = new constructors.DragEvent("dragstart", { bubbles: true, cancelable: true, dataTransfer: transfer });
            source.dispatchEvent(start);
            started = true;
            if (start.defaultPrevented || !source.classList.contains("dispatcher-dragging")) return false;
            target.dispatchEvent(new constructors.DragEvent("dragover", { bubbles: true, cancelable: true, dataTransfer: transfer }));
            target.dispatchEvent(new constructors.DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: transfer }));
            return true;
        } finally {
            if (started) source.dispatchEvent(new constructors.DragEvent("dragend", { bubbles: true, cancelable: true, dataTransfer: transfer }));
        }
    }

    function dispatchPlacement(selection, target, context, browser) {
        if (typeof browser.placeDispatcherEquipment === "function") {
            if (!canDrop(selection, target, context)) return false;
            selection.consumed = true;
            return browser.placeDispatcherEquipment(selection.source, target);
        }
        // A preserved offline archive may still have the pre-upgrade board scripts.
        return dispatchExistingDrop(selection, target, context, browser);
    }

    function gripFeedback() {
        try {
            if (global.CopperFieldPage) global.CopperFieldPage.postMessage('{"op":"card_grip"}');
            else if (global.navigator.vibrate) global.navigator.vibrate(200);
        } catch (_) { /* Feedback is optional. */ }
    }

    var PREVIEW_PAINT = ["background", "border-width", "border-style", "border-color", "border-radius",
        "box-shadow", "color", "font", "font-variant-numeric", "letter-spacing", "text-align", "text-transform",
        "text-shadow", "white-space", "opacity", "filter", "overflow", "text-overflow", "object-fit",
        "object-position", "padding", "align-items", "justify-content", "z-index", "mask",
        "line-height", "overflow-wrap", "word-break"];
    function paintPreview(node, style) {
        PREVIEW_PAINT.forEach(function (property) {
            var value = style.getPropertyValue(property);
            if (value) node.style.setProperty(property, value);
        });
    }

    function paintPreviewContents(source, surface, rect, scaleX, scaleY) {
        var page = source.ownerDocument, view = page.defaultView;
        var style = view.getComputedStyle(source);
        var borderX = parseFloat(style.borderLeftWidth) || 0, borderY = parseFloat(style.borderTopWidth) || 0;
        paintPreview(surface, style);
        function paintPseudo(pseudo) {
            var effect = view.getComputedStyle(source, pseudo);
            if (effect.display === "none" || !effect.content.startsWith('"') || !effect.content.endsWith('"')) return;
            var layer = page.createElement("i");
            paintPreview(layer, effect);
            layer.textContent = effect.content.slice(1, -1);
            Object.assign(layer.style, { position: effect.position, display: effect.display,
                top: effect.top, right: effect.right, bottom: effect.bottom, left: effect.left,
                boxSizing: effect.boxSizing, transform: effect.transform });
            surface.appendChild(layer);
        }
        paintPseudo("::before");
        source.childNodes.forEach(function (child) {
            if (child.nodeType === 3) {
                surface.appendChild(child.cloneNode());
                return;
            }
            if (child.nodeType !== 1) return;
            var childStyle = view.getComputedStyle(child);
            if (childStyle.display === "contents") {
                var contents = page.createElement("span");
                contents.style.display = "contents";
                paintPreviewContents(child, contents, rect, scaleX, scaleY);
                surface.appendChild(contents);
                return;
            }
            var childRect = child.getBoundingClientRect();
            if (!childRect.width || !childRect.height || childStyle.visibility === "hidden") return;
            var visual = page.createElement(child.localName);
            if (child.localName === "img") { visual.src = child.currentSrc || child.src; visual.alt = ""; }
            paintPreviewContents(child, visual, childRect, scaleX, scaleY);
            Object.assign(visual.style, { position: "absolute", boxSizing: "border-box",
                display: childStyle.display === "inline" ? "block" : childStyle.display,
                margin: "0", minWidth: "0", minHeight: "0", maxWidth: "none", maxHeight: "none",
                left: (childRect.left - rect.left) / scaleX - borderX + "px",
                top: (childRect.top - rect.top) / scaleY - borderY + "px",
                width: childRect.width / scaleX + "px", height: childRect.height / scaleY + "px" });
            surface.appendChild(visual);
        });
        paintPseudo("::after");
    }

    function previewCard(source, ghost, rect) {
        var surface = source.ownerDocument.createElement("div");
        var width = source.offsetWidth, height = source.offsetHeight;
        var scaleX = rect.width / width, scaleY = rect.height / height;
        // Keep the visual copy outside the scaled and clipped board, in screen coordinates.
        paintPreviewContents(source, surface, rect, scaleX, scaleY);
        Object.assign(surface.style, { position: "relative", boxSizing: "border-box",
            width: width + "px", height: height + "px", isolation: "isolate",
            transformOrigin: "top left", transform: "scale(" + scaleX + "," + scaleY + ")" });
        Object.assign(ghost.style, { width: rect.width + "px", height: rect.height + "px" });
        ghost.inert = true;
        ghost.appendChild(surface);
    }

    function animateTabletClock(event) {
        if (event.type === "keydown" && event.key !== "Enter" && event.key !== " ") return;
        event.preventDefault();
        event.stopImmediatePropagation();
        if (event.repeat || global.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
        var ring = event.currentTarget.querySelector(".dispatcher-radial-clock-ring");
        if (!ring?.animate) return;
        ring.getAnimations().forEach(function (animation) { animation.cancel(); });
        ring.animate([{ transform: "rotate(0turn)" }, { transform: "rotate(1turn)" }],
            { duration: 720, easing: "ease-out" });
    }

    function prepareTabletHeader(topbar, undoButton) {
        if (!topbar) return;
        var clock = topbar.querySelector(".dispatcher-radial-clock");
        if (clock) {
            // Keep the time updater. A tap animates only the ring of the tablet clock.
            if (clock.classList.contains("is-music")) {
                try { global.sessionStorage.removeItem("dispatcher-radial-clock-music"); } catch (_) {}
            }
            setClass(clock, "is-music", false);
            setClass(clock, "is-music-stopping", false);
            for (var attribute of ["role", "tabindex", "aria-pressed", "title"]) setAttribute(clock, attribute, null);
            clock.addEventListener("click", animateTabletClock, true);
            clock.addEventListener("keydown", animateTabletClock, true);
        }
        var title = topbar.querySelector(".dispatcher-command-context > strong");
        if (title && title.textContent !== "Горный мастер") title.textContent = "Горный мастер";
        topbar.querySelector("[data-dispatcher-equipment-search-box]")?.remove();
        var period = topbar.querySelector(".dispatcher-command-shift-name");
        var date = topbar.querySelector(".dispatcher-command-date");
        if (period && date && period.textContent.trim() === date.textContent.trim()) period.remove();
        var name = topbar.querySelector(".dispatcher-active-badge:not(.is-muted) .dispatcher-active-text strong");
        if (name) {
            var full = name.textContent.trim(), parts = full.split(/\s+/u);
            var short = parts[0] + " " + parts.slice(1).map(function (part) {
                return /^(?:\p{L}\.)+$/u.test(part) ? part : part[0] + ".";
            }).join("");
            if (parts.length > 1 && short !== full) {
                name.title = full;
                name.textContent = short;
            }
        }
        var nav = topbar.querySelector(".dispatcher-nav");
        if (nav && !undoButton && !topbar.querySelector("[data-cr-mm-undo-placement]"))
            undoButton = createPlacementUndo(topbar.ownerDocument);
        if (nav && undoButton && undoButton.parentElement !== nav.parentElement) {
            topbar.querySelectorAll("[data-cr-mm-undo-placement]").forEach(function (button) {
                if (button !== undoButton) button.remove();
            });
            nav.after(undoButton);
        }
    }

    function createPlacementUndo(page, undo) {
        var button = page.createElement("button");
        button.type = "button";
        button.className = "cr-mm-undo-placement";
        button.dataset.crMmUndoPlacement = "";
        labelPlacementUndo(button, "");
        if (!undo) return button;
        button.addEventListener("click", async function () {
            if (button.disabled) return;
            button.setAttribute("aria-busy", "true");
            button.disabled = true;
            try { await undo(); }
            finally {
                button.removeAttribute("aria-busy");
                labelPlacementUndo(button, button.value);
            }
        });
        return button;
    }

    function labelPlacementUndo(button, label) {
        var text = "↶ " + (label || "Вернуть");
        var title = label || "Нет переноса для отмены";
        var disabled = !label || button.hasAttribute("aria-busy");
        if (button.value !== (label || "")) button.value = label || "";
        if (button.textContent !== text) button.textContent = text;
        if (button.title !== title) button.title = title;
        if (button.disabled !== disabled) button.disabled = disabled;
    }

    function mirrorTabletHeader(page, source) {
        for (var selector of [
            ".dispatcher-topbar .dispatcher-active-badge",
            ".dispatcher-topbar .dispatcher-command-context",
            ".dispatcher-topbar .dispatcher-radial-clock-face",
            "body > .app-connection-dot[data-connection-indicator]"
        ]) {
            var live = source.querySelector(selector), copy = page.querySelector(selector);
            if (!live) continue;
            if (copy && !copy.isEqualNode(live)) copy.replaceWith(page.importNode(live, true));
            else if (!copy && live.matches(".app-connection-dot")) page.body.append(page.importNode(live, true));
        }
        var shift = ".dispatcher-topbar .dispatcher-shift-slot .dispatcher-shift-button";
        var liveAction = source.querySelector(shift), action = page.querySelector(shift);
        if (liveAction && action && liveAction.value === action.value && action.disabled !== liveAction.disabled)
            action.disabled = liveAction.disabled;
    }

    // Keep the pending picture outside the selectors that identify real
    // equipment. The field journal and the draft still see the original board.
    function placementPreview(page, from, target) {
        var source = from.source, preview = page.createElement("div");
        if (from.kind === "truck") {
            var garage = target.dataset.dispatcherDrop === "truck-garage";
            var rack = garage ? target.querySelector(".dispatcher-trucks") :
                target.querySelector(".complex-assigned-trucks");
            if (!rack) return null;
            preview = source.cloneNode(true);
            [preview].concat(Array.from(preview.querySelectorAll("*"))).forEach(function (node) {
                for (var attr of Array.from(node.attributes)) {
                    if (attr.name.startsWith("data-") || ["id", "role", "tabindex", "title", "draggable"].includes(attr.name)) {
                        node.removeAttribute(attr.name);
                    }
                }
                if (node.tagName === "IMG") node.draggable = false;
            });
            preview.hidden = false;
            preview.classList.remove("cr-mm-grabbed", "dispatcher-dragging", "is-assigned");
            preview.classList.toggle("complex-truck-tile", !garage);
            if (garage) preview.dataset.crMmPreviewGarage = "";
            rack.insertBefore(preview, garage ? rack.querySelector(".is-placeholder, [data-cr-mm-garage-fill]") : null);
        } else {
            var slot = target.classList.contains("status-empty") ? target :
                target.closest(".dispatcher-zone-grid")?.querySelector(".status-empty:not(:has(> [data-cr-mm-preview-card]))");
            if (!slot || slot.querySelector(":scope > [data-cr-mm-preview-card]")) return null;
            var number = source.dataset.excavatorSlot || source.querySelector("strong")?.textContent.trim() ||
                source.dataset.equipmentName || source.dataset.equipmentId;
            preview.className = "cr-mm-preview-excavator";
            preview.textContent = "К-" + number.replace(/^[КK]-?/iu, "");
            slot.appendChild(preview);
        }
        preview.dataset.crMmPreviewCard = from.kind;
        preview.setAttribute("aria-hidden", "true");
        return preview;
    }

    function placementQueue(page, settled) {
        var view = page.defaultView, chain = Promise.resolve(), pending = 0, noticeTimer;
        var notice = page.createElement("div");
        notice.className = "cr-mm-placement-warning";
        notice.dataset.crMmPlacementWarning = "";
        notice.setAttribute("role", "status");
        notice.textContent = "Перенос не выполнен. Проверьте расстановку.";

        return function (from, target, commit, slot) {
            var source = from.source, preview = placementPreview(page, from, slot || target);
            source.setAttribute("data-cr-mm-preview-origin", "");
            pending += 1;
            page.documentElement.setAttribute("data-cr-mm-placement-pending", "");
            function finish(result) {
                preview?.remove();
                source.removeAttribute("data-cr-mm-preview-origin");
                if (--pending === 0) page.documentElement.removeAttribute("data-cr-mm-placement-pending");
                try {
                    try { if (typeof result === "function") result(); }
                    catch (_) { /* The journal can repaint from its saved state. */ }
                    if (result === false && !page.hidden && page.body.isConnected) {
                        page.body.appendChild(notice);
                        view.clearTimeout(noticeTimer);
                        noticeTimer = view.setTimeout(function () { notice.remove(); }, 3500);
                    }
                } finally { settled?.(); }
            }
            // Hold the visual preview only until the signed local write finishes.
            chain = chain.then(commit).then(finish, function () { finish(false); });
        };
    }

    function bindCardSwipe(options) {
        var page = options.document, ownerWindow = page.defaultView;
        var press = null, suppressClick = false, touchOwnsDrag = false;
        var place = placementQueue(page, options.settled);
        var listeners = new ownerWindow.AbortController(), signal = listeners.signal;
        function listen(type, handler) { page.addEventListener(type, handler, { capture: true, passive: false, signal: signal }); }
        function clear() {
            var previous = press;
            press = null;
            if (!previous) return;
            previous.nativeSources.forEach(function (source) {
                if (source.isConnected) source.draggable = true;
            });
            if (previous.item.kind === "truck") previous.pickup.removeAttribute("data-cr-mm-truck-press");
            if (!previous.ghost) return;
            previous.pickup.classList.remove("cr-mm-grabbed");
            previous.ghost.remove();
            if (previous.target) previous.target.classList.remove("cr-mm-drop-ready");
            options.finish();
        }
        listen("pointerdown", function (event) {
            if (!event.isPrimary) {
                if (press && event.pointerType === "touch") clear();
                return;
            }
            if (event.button !== 0) return;
            var preview = event.target.closest?.("[data-cr-mm-preview-card]");
            touchOwnsDrag = event.pointerType !== "mouse" && !!(preview || event.target.closest?.(SOURCE));
            if (!options.mouse && event.pointerType === "mouse") return;
            clear(); suppressClick = false;
            var item = preview ? null : options.source(event.target);
            if (!item || item.source.hasAttribute("data-cr-mm-preview-origin")) return;
            var pickup = item.source;
            var nativeSources = [];
            // A nested truck and its containing complex are both draggable in
            // the desktop board. The touch gesture owns the entire source chain.
            for (var source = pickup; source; source = source.parentElement?.closest(SOURCE)) {
                if (!source.draggable) continue;
                source.draggable = false;
                nativeSources.push(source);
            }
            press = { item: item, pickup: pickup, id: event.pointerId, x: event.clientX, y: event.clientY,
                pan: event.pointerType !== "mouse" && ownerWindow.getComputedStyle(pickup).touchAction === "pan-y",
                nativeSources: nativeSources };
            if (item.kind === "truck") pickup.setAttribute("data-cr-mm-truck-press", "");
        });
        // Android can emit a late HTML dragstart after pointercancel. Leave
        // programmatically dispatched drops and the desktop mouse path intact.
        listen("dragstart", function (event) {
            if (!touchOwnsDrag || !event.isTrusted || !event.target.closest?.(SOURCE)) return;
            event.preventDefault();
            event.stopImmediatePropagation();
        });
        listen("contextmenu", function (event) {
            if (press && press.pickup.contains(event.target)) event.preventDefault();
        });
        listen("pointermove", function (event) {
            if (!press || press.id !== event.pointerId) return;
            var source = press.pickup;
            if (!source.isConnected) { clear(); return; }
            if (!press.ghost) {
                var dx = Math.abs(event.clientX - press.x), dy = Math.abs(event.clientY - press.y);
                if (Math.hypot(dx, dy) < 8) return;
                if (press.pan && dx <= dy) { clear(); return; }
                var rect = source.getBoundingClientRect();
                if (!rect.width || !rect.height || !source.offsetWidth || !source.offsetHeight) { clear(); return; }
                press.ghost = page.createElement("div");
                press.ghost.className = "cr-mm-swipe-card";
                press.ghost.setAttribute("aria-hidden", "true");
                press.offsetX = 0; press.offsetY = 0;
                if (press.item.kind === "truck" || press.item.kind === "complex") {
                    press.ghost.classList.add("cr-mm-swipe-" + press.item.kind);
                    previewCard(source, press.ghost, rect);
                    press.offsetX = rect.left - press.x;
                    press.offsetY = rect.top - press.y;
                } else {
                    press.ghost.textContent = source.querySelector(".complex-name, .dispatcher-tile-number")?.textContent.trim() ||
                        source.dataset.equipmentName || source.dataset.equipmentId;
                }
                page.body.appendChild(press.ghost);
                source.classList.add("cr-mm-grabbed");
                try { source.setPointerCapture(event.pointerId); } catch (_) { /* Pointer may already have ended. */ }
                options.start(press.item);
                if (event.pointerType !== "mouse") gripFeedback();
            }
            var x = event.clientX, y = event.clientY;
            press.ghost.style.transform = "translate3d(" + (x + press.offsetX) + "px," + (y + press.offsetY) + "px,0)";
            options.track(press.item, x, y);
            var target = options.target(press.item, x, y);
            if (press.target !== target) {
                if (press.target) press.target.classList.remove("cr-mm-drop-ready");
                if (target) target.classList.add("cr-mm-drop-ready");
                press.target = target;
            }
            event.preventDefault();
        });
        listen("touchmove", function (event) {
            if (press?.ghost && event.cancelable) event.preventDefault();
        });
        listen("pointerup", function (event) {
            if (!press || press.id !== event.pointerId) return;
            try {
                if (press.ghost) {
                    suppressClick = true; event.preventDefault();
                    var item = press.item, target = options.target(item, event.clientX, event.clientY);
                    if (target && item.kind === "complex") options.drop(item, target);
                    else if (target) {
                        var prepared = options.prepareDrop(item, target);
                        place(item, target, prepared.commit, prepared.slot);
                    }
                }
            } finally {
                clear();
            }
        });
        function cancelPointer(event) { if (press && press.id === event.pointerId) clear(); }
        listen("pointercancel", cancelPointer);
        listen("lostpointercapture", function (event) {
            if (press && event.target === press.pickup) cancelPointer(event);
        });
        listen("visibilitychange", function () { if (page.hidden) clear(); });
        listen("click", function (event) {
            if ((!suppressClick && !event.target.closest?.("[data-cr-mm-preview-card]")) || !event.detail) return;
            suppressClick = false; event.preventDefault(); event.stopImmediatePropagation();
        });
        return { active: function () { return !!press?.ghost; }, cancel: clear,
            destroy: function () { listeners.abort(); clear(); } };
    }

    /* A single closing panel retains the screen until its transition completes.
       Activity only rearms timers; it never republishes unchanged DOM state. */
    function createPanelState(options) {
        var active = null, phase = "closed", desired = null, paused = false, dead = false, idle = null, motion = null;
        function stopIdle() { if (idle !== null) options.clearTimer(idle); idle = null; }
        function publish() { options.render({ active: active, phase: phase }); }
        function arm() {
            stopIdle();
            if (dead || paused || phase !== "open") return;
            idle = options.setTimer(function () {
                idle = null;
                if (options.blocked && options.blocked()) { setPaused(true); return; }
                request(null);
            }, 10000);
        }
        function request(side, immediate) {
            if (dead) return;
            desired = side || null;
            if (immediate && (active !== desired || phase === "closing")) {
                if (motion !== null) options.clearTimer(motion);
                motion = null;
                active = desired;
                phase = active ? "open" : "closed";
                publish(); arm();
                return;
            }
            if (phase === "closing") return;
            if (active === desired) { arm(); return; }
            stopIdle();
            if (active) {
                phase = "closing"; publish();
                motion = options.setTimer(function () {
                    motion = null; active = null; phase = "closed"; publish();
                    if (desired) { active = desired; phase = "open"; publish(); arm(); }
                }, 200);
            } else if (desired) { active = desired; phase = "open"; publish(); arm(); }
        }
        function setPaused(value) { if (paused === value || dead) return; paused = value; if (paused) stopIdle(); else arm(); }
        return { request: request, activity: arm, pause: setPaused,
            state: function () { return { active: active, phase: phase, paused: paused }; },
            destroy: function () { dead = true; stopIdle(); if (motion !== null) options.clearTimer(motion); motion = null; } };
    }

    /* Pure adapter exports let tests execute real server DnD handlers without HTTP. */
    if (typeof module !== "undefined" && module.exports) {
        module.exports = { allowedLocation: allowedLocation, allowedRelatedLocation: allowedRelatedLocation, snapshot: snapshot, canDrop: canDrop, dispatchExistingDrop: dispatchExistingDrop, dispatchPlacement: dispatchPlacement, createPanelState: createPanelState };
        return;
    }
    if (global.document && global.document.documentElement.hasAttribute("data-cr-saved-board")) {
        global.CopperMiningMasterTablet = { createPanelState: createPanelState, bindCardSwipe: bindCardSwipe, createPlacementUndo: createPlacementUndo, labelPlacementUndo: labelPlacementUndo, prepareTabletHeader: prepareTabletHeader, mirrorTabletHeader: mirrorTabletHeader };
        return;
    }
    if (global.CopperMiningMasterTablet) {
        global.CopperMiningMasterTablet.init();
        return;
    }
    var doc = global.document, board = null, compatible = false;
    var bound = false, queued = false, busyUntil = 0, edgePanels = null, foundTruckId = "";
    var reportTab = "";
    var truckSearchTimer = null, searchPresented = false;
    var TRUCKS = "[data-dispatcher-drag='truck'][data-equipment-id]";
    function setText(node, value) { if (node && node.textContent !== value) node.textContent = value; }
    /* Attribute no-ops still notify DOM observers. In particular, writing an
       unchanged disabled value wakes role-readonly, which republishes access
       attributes and can otherwise feed straight back into reconcile. */
    function setClass(node, name, enabled) {
        if (node.classList.contains(name) !== enabled) node.classList.toggle(name, enabled);
    }
    function setAttribute(node, name, value) {
        if (value === null) { if (node.hasAttribute(name)) node.removeAttribute(name); }
        else if (node.getAttribute(name) !== value) node.setAttribute(name, value);
    }
    function setBoolean(node, name, value) { if (node[name] !== value) node[name] = value; }
    function setStyle(node, name, value) {
        if (node.style.getPropertyValue(name) !== value) node.style.setProperty(name, value);
    }
    function isClockMutation(record) {
        var target = record.target;
        var element = target.nodeType === 1 ? target : target.parentElement;
        return Boolean(element?.closest(".dispatcher-radial-clock"));
    }
    function syncWorkplaceHeader() {
        var shell = doc.querySelector("[data-dispatcher-theme]");
        if (!shell) return;
        setClass(shell, "dispatcher-day", false);
        setClass(shell, "dispatcher-night", true);
    }
    function shiftIdentityKey(badge) {
        var photo = badge.querySelector("img");
        return JSON.stringify([badge.textContent.trim(), badge.title, photo && photo.getAttribute("src")]);
    }
    function shiftActionKey(slot) {
        // Compare the server command, not the rotating CSRF mask, a typed PIN or client binding markers.
        var controls = slot.querySelectorAll("form, button, input:not([name=csrfmiddlewaretoken]), select, option");
        return JSON.stringify(Array.from(controls, function (el) {
            return [el.tagName, el.name, el.type, el.getAttribute("action"), el.getAttribute("value"),
                el.getAttribute("data-confirm"), el.getAttribute("data-confirm-person"),
                el.getAttribute("data-confirm-date"), el.getAttribute("data-confirm-time"),
                el.hasAttribute("data-shared-shift-login-open"), el.tagName === "BUTTON" ? el.textContent.trim() : ""];
        }));
    }
    function syncShiftHeader(current, fresh, shiftChanged) {
        var oldBadge = current.querySelector(".dispatcher-topbar .dispatcher-active-badge");
        var newBadge = fresh.querySelector(".dispatcher-topbar .dispatcher-active-badge");
        var identityChanged = oldBadge && newBadge && shiftIdentityKey(oldBadge) !== shiftIdentityKey(newBadge);
        if (identityChanged) oldBadge.replaceWith(newBadge);
        var oldContext = current.querySelector(".dispatcher-topbar .dispatcher-command-context");
        var newContext = fresh.querySelector(".dispatcher-topbar .dispatcher-command-context");
        if (oldContext && newContext && oldContext.textContent !== newContext.textContent) oldContext.replaceWith(newContext);
        var oldSlot = current.querySelector(".dispatcher-topbar .dispatcher-shift-slot");
        var newSlot = fresh.querySelector(".dispatcher-topbar .dispatcher-shift-slot");
        if (oldSlot && newSlot && (shiftChanged || identityChanged || shiftActionKey(oldSlot) !== shiftActionKey(newSlot))) {
            oldSlot.replaceWith(newSlot);
            if (global.initAppConfirmForms) global.initAppConfirmForms();
            if (global.initSharedShiftLogin) global.initSharedShiftLogin(newSlot);
        }
        // Keep the same panel, navigation, utility controls and running clock.
        if (identityChanged) syncWorkplaceHeader();
    }
    var headerFragmentRuntime = null;
    function bindShiftHeaderFragments() {
        var runtime = global.AppOperationalFragment;
        if (headerFragmentRuntime === runtime || !runtime || typeof runtime.parseRoot !== "function" || !isCompatible()) return;
        var parse = runtime.parseRoot;
        runtime.parseRoot = function (html, selector) {
            var fresh = parse.apply(this, arguments);
            if (selector !== ".dispatcher-board" || !fresh) return fresh;
            var current = doc.querySelector(".dispatcher-board");
            var newHeader = fresh.querySelector(".dispatcher-topbar");
            if (!current || !newHeader) return fresh;
            // Bind shift forms from the trusted bundled binder even on a full board replacement.
            newHeader.querySelectorAll("script").forEach(function (script) { script.remove(); });
            prepareTabletHeader(newHeader);
            var shiftChanged = current.dataset.dispatcherShiftOpen !== fresh.dataset.dispatcherShiftOpen ||
                current.dataset.dispatcherOwnShiftOpen !== fresh.dataset.dispatcherOwnShiftOpen;
            // Realtime parses only after checking version and interaction safety; its synchronous
            // reconcile then copies the accepted board attributes (or installs the entire fresh board).
            Promise.resolve().then(function () {
                if (doc.querySelector(".dispatcher-board") === current &&
                    current.dataset.operationalStateVersion === fresh.dataset.operationalStateVersion &&
                    current.dataset.dispatcherShiftOpen === fresh.dataset.dispatcherShiftOpen &&
                    current.dataset.dispatcherOwnShiftOpen === fresh.dataset.dispatcherOwnShiftOpen) {
                    syncShiftHeader(current, fresh, shiftChanged);
                }
            });
            return fresh;
        };
        headerFragmentRuntime = runtime;
    }
    var complexLabels = new Intl.Collator("ru", { numeric: true });
    function syncComplexOrder() {
        // Keep server nodes and their drag handlers intact even when its status sort moves them.
        var entries = Array.from(board.querySelectorAll(".dispatcher-zone-grid > .dispatcher-complex-card"), function (card) {
            var label = card.dataset.excavatorSlot || card.dataset.zoneLabel || card.dataset.equipmentName || "";
            var digits = label.match(/\d+/);
            return { card: card, empty: card.classList.contains("status-empty"), number: digits ? Number(digits[0]) : Number.MAX_SAFE_INTEGER,
                label: label, key: card.dataset.equipmentId || card.dataset.zoneId || "" };
        });
        entries.sort(function (a, b) {
            return a.empty - b.empty || a.number - b.number || complexLabels.compare(a.label, b.label) || complexLabels.compare(a.key, b.key);
        }).forEach(function (entry, index) {
            setStyle(entry.card, "--cr-complex-order", String(index));
        });
    }
    function syncShiftNotices() {
        var enabled = doc.documentElement.matches(".cr-mm-tablet, .cr-mm-tablet-page");
        var successes = ".dispatcher-messages > .message.success, .dispatcher-shift-report-messages > .is-success, .management-linked-report-content > .message.success";
        doc.querySelectorAll(successes + ", .cr-mm-shift-notice").forEach(function (node) {
            var text = node.textContent.replace(/\s+/g, " ").trim();
            var redundant = enabled && node.matches(successes) && !node.matches(".error, .warning, .info, .is-error, .is-warning, .is-info") &&
                (/^Смена горного (?:диспетчера|мастера) (?:открыта|завершена)\.$/.test(text) ||
                 /^Смена горного мастера (?:открыта|начата)\. Расстановка унаследована\.$/.test(text));
            setClass(node, "cr-mm-shift-notice", redundant);
        });
    }
    var shiftPresentationBound = false;
    function bindShiftPresentation() {
        if (shiftPresentationBound) return;
        shiftPresentationBound = true;
        var root = doc.documentElement, layer = doc.createElement("div"), accent = null, frame = null, movingUntil = 0;
        layer.id = "cr-mm-shift-monochrome"; layer.setAttribute("aria-hidden", "true");
        doc.body.appendChild(layer);
        function queue() { if (frame === null) frame = global.requestAnimationFrame(update); }
        var cutout = null, startConfirmation = null;
        var confirmLifetime = new MutationObserver(function (records) {
            // Closing and immediately reopening the shared modal can happen before
            // the next paint. Its previous purpose ends at the first visible→hidden change.
            if (records.some(function (record) { return record.oldValue === null; })) {
                startConfirmation = null;
                confirmLifetime.disconnect();
                queue();
            }
        });
        // The common confirmation also serves unrelated actions. Only a real shift-start
        // submission that opened it synchronously opts that dialog into colour.
        doc.addEventListener("submit", function (event) {
            var modal = doc.getElementById("app-confirm-modal");
            if (!modal || modal.hidden) return;
            var opener = event.submitter;
            confirmLifetime.disconnect();
            startConfirmation = event.defaultPrevented && opener && opener.matches(".dispatcher-shift-button[name='action'][value='start_shift'][data-confirm]") ? modal : null;
            if (startConfirmation) confirmLifetime.observe(modal, { attributes: true, attributeFilter: ["hidden"], attributeOldValue: true });
            queue();
        });
        var cutoutResize = typeof global.ResizeObserver === "function" ? new global.ResizeObserver(queue) : null;
        function update() {
            frame = null;
            if (root.matches(".cr-mm-tablet, .cr-mm-tablet-page")) syncWorkplaceHeader();
            syncShiftNotices();
            var owner = root.classList.contains("cr-mm-tablet") && doc.querySelector(".dispatcher-board");
            var closed = owner ? owner.dataset.dispatcherShiftOpen === "false" :
                root.classList.contains("cr-mm-tablet-page") && !!doc.querySelector(".dispatcher-unified-topbar .dispatcher-active-badge.is-muted");
            setClass(root, "cr-mm-shift-closed", !!closed);
            var button = closed && (doc.querySelector(".tablet-personal-login-portal:not([hidden]) button[type=submit]") || doc.querySelector(".dispatcher-unified-topbar .dispatcher-shift-button[data-shared-shift-login-open], .dispatcher-unified-topbar .dispatcher-shift-button[name='action'][value='start_shift']"));
            if (button && (button.disabled || button.getAttribute("aria-disabled") === "true" || button.classList.contains("is-danger") || button.closest("[inert], [hidden]"))) button = null;
            var modal = closed && Array.prototype.some.call(doc.querySelectorAll(MODALS + ", dialog[open], [aria-modal=true]"), function (node) {
                return node.getClientRects().length && global.getComputedStyle(node).visibility !== "hidden";
            });
            var rect = button && button.getBoundingClientRect();
            if (rect) {
                var x = rect.left + rect.width / 2, y = rect.top + rect.height / 2;
                var hit = doc.elementFromPoint(x, y);
                if ((modal && !button.closest(".tablet-personal-login-portal")) || !rect.width || !rect.height || !hit || !(hit === button || button.contains(hit))) button = null;
            }
            if (accent !== button) {
                if (accent) setClass(accent, "cr-mm-shift-start-accent", false);
                accent = button;
                if (accent) {
                    setClass(accent, "cr-mm-shift-start-accent", true);
                }
            }
            if (startConfirmation && startConfirmation.hidden) startConfirmation = null;
            var common = doc.getElementById("app-confirm-modal");
            var startModal = common && !common.hidden ? startConfirmation : doc.querySelector(".tablet-personal-login-portal:not([hidden])");
            var dialog = closed && startModal && !startModal.hidden && startModal.querySelector(".app-confirm-dialog");
            var nextCutout = dialog || accent;
            if (cutout !== nextCutout) {
                if (cutoutResize) cutoutResize.disconnect();
                cutout = nextCutout;
                if (cutout && cutoutResize) cutoutResize.observe(cutout);
            }
            var clip = "none";
            if (cutout) {
                // Only the visible dialog (or the usual start button) keeps its natural
                // colours. The board outside its rounded outline remains monochrome.
                rect = cutout.getBoundingClientRect();
                var radius = Math.min(rect.width / 2, rect.height / 2,
                    (parseFloat(global.getComputedStyle(cutout).borderTopLeftRadius) || 0) * rect.width / (cutout.offsetWidth || rect.width));
                var l = rect.left, t = rect.top, r = rect.right, b = rect.bottom, a = radius;
                clip = 'path(evenodd, "M0 0H' + global.innerWidth + 'V' + global.innerHeight + 'H0Z M' + (l + a) + ' ' + t +
                    'H' + (r - a) + 'Q' + r + ' ' + t + ' ' + r + ' ' + (t + a) + 'V' + (b - a) + 'Q' + r + ' ' + b + ' ' + (r - a) + ' ' + b +
                    'H' + (l + a) + 'Q' + l + ' ' + b + ' ' + l + ' ' + (b - a) + 'V' + (t + a) + 'Q' + l + ' ' + t + ' ' + (l + a) + ' ' + t + 'Z")';
            }
            setStyle(layer, "clip-path", clip);
            if (closed && !doc.hidden && global.performance.now() < movingUntil) queue();
        }
        var observer = new MutationObserver(function (records) {
            if (records.some(function (record) {
                if (record.target === layer || isClockMutation(record)) return false;
                if (record.type === "attributes") return record.oldValue !== record.target.getAttribute(record.attributeName);
                var target = record.target.nodeType === 1 ? record.target : record.target.parentElement;
                if (target && target.closest(".dispatcher-messages, .dispatcher-shift-report-messages, .management-linked-report-content > .message")) return true;
                return Array.prototype.some.call(record.addedNodes, function (node) { return node.nodeType === 1; }) ||
                    Array.prototype.some.call(record.removedNodes, function (node) { return node.nodeType === 1; });
            })) queue();
        });
        observer.observe(root, { childList: true, characterData: true, subtree: true, attributes: true, attributeOldValue: true,
            attributeFilter: ["class", "hidden", "inert", "disabled", "aria-disabled", "style", "data-dispatcher-shift-open", "data-cr-panel-state"] });
        doc.addEventListener("transitionrun", function (event) {
            if (root.classList.contains("cr-mm-shift-closed") && event.target.matches &&
                event.target.matches(".dispatcher-topbar, .dispatcher-header-row, .dispatcher-canvas")) {
                movingUntil = global.performance.now() + 300; queue();
            }
        }, true);
        doc.addEventListener("transitionend", queue, true);
        doc.addEventListener("scroll", queue, true);
        doc.addEventListener("visibilitychange", queue);
        global.addEventListener("resize", queue);
        global.addEventListener("pageshow", queue);
        if (global.visualViewport) {
            // Body-level dialogs also appear on report pages without the board/IME layout.
            function syncDialogViewport() {
                var viewport = global.visualViewport;
                setStyle(root, "--cr-dialog-top", Math.max(0, viewport.offsetTop) + "px");
                setStyle(root, "--cr-dialog-bottom", Math.max(0, global.innerHeight - viewport.offsetTop - viewport.height) + "px");
                queue();
            }
            global.visualViewport.addEventListener("resize", syncDialogViewport);
            global.visualViewport.addEventListener("scroll", syncDialogViewport);
            syncDialogViewport();
        }
        queue();
    }
    function createEdgePanels(owner) {
        var canvas = owner.closest("[data-dispatcher-canvas]");
        var nodes = { top: owner.querySelector(":scope > .dispatcher-topbar"), bottom: doc.getElementById("cr-mm-toolbar"),
            left: owner.querySelector(":scope > .dispatcher-left"), right: owner.querySelector(":scope > .dispatcher-right") };
        if (!canvas || Object.keys(nodes).some(function (side) { return !nodes[side]; })) return null;
        var root = doc.documentElement, handles = {}, edges = {}, originals = {}, listeners = [], pointers = new Set();
        var dead = false, gesture = null, suppressClickUntil = 0, pendingReveal = null, pendingManual = null, pendingLayout = false;
        var nativeDrag = null, dragEpoch = 0, dragStartTimer = null;
        var fullHeight = global.innerHeight, fullWidth = global.innerWidth, layoutKey = "", frame = null, settle = null;
        var tileFrame = null, tileSample = null, pendingTiles = false;
        var garageLists = [];
        var reflowFrame = null, fieldSize = "", observedField = null, pendingField = false;
        var reservedSide = null, reservedWidth = 0;
        owner.querySelectorAll(".cr-mm-panel-backdrop").forEach(function (node) { node.remove(); });
        var labels = { top: "верхнюю панель", bottom: "нижнюю панель", left: "левую панель", right: "правую панель" };
        function listen(node, type, callback, capture) { node.addEventListener(type, callback, capture); listeners.push(function () { node.removeEventListener(type, callback, capture); }); }
        function editing() { return !!doc.activeElement && doc.activeElement.matches("input:not([type=button]):not([type=submit]):not([type=checkbox]):not([type=radio]), textarea, select, [contenteditable]:not([contenteditable=false])"); }
        function dialogOpen() {
            return Array.prototype.some.call(doc.querySelectorAll(MODALS + ", dialog[open], [aria-modal=true]"), function (node) {
                return node.getClientRects().length && global.getComputedStyle(node).visibility !== "hidden";
            });
        }
        function keyboardGeometry() {
            var viewport = global.visualViewport;
            var visibleBottom = Math.min(global.innerHeight, viewport ? viewport.offsetTop + viewport.height : global.innerHeight);
            var inset = global.innerWidth === fullWidth ? Math.max(0, fullHeight - visibleBottom) : 0;
            /* Both viewport signals can shrink for the same IME. Take their
               shared visible edge once; small system-bar changes stay ignored. */
            return inset > 120 ? { reserve: inset, toolbar: Math.max(0, global.innerHeight - visibleBottom) } : { reserve: 0, toolbar: 0 };
        }
        function keyboardOpen() { return keyboardGeometry().reserve > 0; }
        function syncKeyboardInsets() {
            var geometry = keyboardGeometry();
            setStyle(root, "--cr-panel-keyboard-inset", geometry.reserve + "px");
            setStyle(root, "--cr-panel-toolbar-inset", geometry.toolbar + "px");
        }
        function blocked() { return doc.hidden || pointers.size > 0 || !!nativeDrag || swipe?.active() || editing() || dialogOpen() || keyboardOpen(); }
        function scrollRevealed() {
            if (!pendingReveal || !pendingReveal.node.isConnected || !owner.contains(pendingReveal.node)) { pendingReveal = null; return; }
            var state = machine.state();
            if (!pendingReveal.side && state.phase === "closed" || pendingReveal.side === state.active && state.phase === "open") {
                pendingReveal.node.scrollIntoView({ block: "nearest", inline: "nearest" }); pendingReveal = null;
            }
        }
        function render(state) {
            var side = state.active === "left" || state.active === "right" ? state.active : null;
            if (reservedSide !== side) {
                reservedSide = side;
                reservedWidth = (parseFloat(owner.style.getPropertyValue("--cr-panel-tile-w")) || 88) + 22;
                setStyle(owner, "--cr-panel-side-w", reservedWidth + "px");
            }
            var track = state.active || "";
            if (root.getAttribute("data-cr-panel-open") !== track) {
                setAttribute(root, "data-cr-panel-open", track);
                // Wait for the new track before measuring racks.
                queueFieldLayout();
            }
            Object.keys(nodes).forEach(function (side) {
                var nodeState = state.active === side ? state.phase : "closed";
                setAttribute(nodes[side], "data-cr-panel-state", nodeState);
                setBoolean(nodes[side], "inert", nodeState !== "open");
                setAttribute(nodes[side], "aria-hidden", nodeState === "open" ? "false" : "true");
                setAttribute(handles[side], "aria-expanded", nodeState === "open" ? "true" : "false");
                setAttribute(handles[side], "aria-label", (nodeState === "open" ? "Скрыть " : "Показать ") + labels[side]);
                setBoolean(edges[side], "hidden", nodeState !== "closed");
            });
            if (pendingReveal && (state.phase === "open" || !pendingReveal.side && state.phase === "closed")) {
                global.requestAnimationFrame(function () { if (!dead) scrollRevealed(); });
            }
        }
        var machine = createPanelState({ render: render, blocked: blocked,
            setTimer: function (callback, delay) { return global.setTimeout(callback, delay); }, clearTimer: function (id) { global.clearTimeout(id); } });
        /* The desktop canvas also responds to window/visualViewport resize.
           Its variables remain server-owned. The APK uses separate dimensions,
           so even a same-size resize cannot briefly shrink the live truck racks. */
        var observedCanvas = null, serverCanvasMode = null;
        function keepCanvasMode() {
            if (dead) return;
            var mode = canvas.getAttribute("data-dispatcher-canvas");
            if (canvasObserver.takeRecords().length || mode !== "on") serverCanvasMode = mode;
            if (mode !== "on") {
                setAttribute(canvas, "data-dispatcher-canvas", "on");
                /* Consume only our own mode write, so it cannot replace the
                   last server mode that must be restored on fail-closed exit. */
                canvasObserver.takeRecords();
            }
        }
        var canvasObserver = new MutationObserver(function () { serverCanvasMode = canvas.getAttribute("data-dispatcher-canvas"); keepCanvasMode(); });
        function watchCanvas() {
            if (observedCanvas !== canvas) {
                canvasObserver.disconnect();
                if (observedCanvas) setAttribute(observedCanvas, "data-dispatcher-canvas", serverCanvasMode);
                observedCanvas = canvas; serverCanvasMode = canvas.getAttribute("data-dispatcher-canvas");
                canvasObserver.observe(canvas, { attributes: true, attributeFilter: ["data-dispatcher-canvas"] });
            }
            keepCanvasMode();
        }
        /* Desktop placeholders assume twelve rows. Fill the tablet's actual
           height with decorative slots; real equipment and drop zones stay
           server-owned. Reconcile counts only, so readiness can become quiet. */
        function fillGarages(height) {
            garageLists.forEach(function (list) {
                if (!list.clientHeight || !height) return;
                var gap = parseFloat(global.getComputedStyle(list).rowGap) || 0;
                var capacity = Math.max(1, Math.floor((list.clientHeight + gap) / (height + gap)));
                var realCount = Array.prototype.filter.call(list.querySelectorAll("[data-garage-item]:not(.is-placeholder)"), function (tile) { return tile.offsetHeight > 0; }).length;
                var wanted = Math.max(0, capacity - realCount);
                var slots = Array.prototype.slice.call(list.querySelectorAll("[data-cr-mm-garage-fill]"));
                while (slots.length > wanted) slots.pop().remove();
                var truck = list.classList.contains("dispatcher-trucks");
                while (slots.length < wanted) {
                    var slot = doc.createElement("article"), icon = doc.createElement("img");
                    slot.className = (truck ? "dispatcher-truck-tile" : "dispatcher-excavator-garage-tile") + " is-placeholder";
                    slot.setAttribute("data-cr-mm-garage-fill", ""); slot.setAttribute("aria-hidden", "true");
                    icon.src = "/static/img/equipment/" + (truck ? "truck" : "excavator") + "-gray.png"; icon.alt = "";
                    slot.appendChild(icon); list.appendChild(slot); slots.push(slot);
                }
            });
        }
        function syncTileSize() {
            tileFrame = null;
            if (dead) return;
            /* Native edge reveal intentionally changes available field width.
               It must also synchronise garage tiles while that drag is held. */
            if (blocked() && !nativeDrag) { pendingTiles = true; return; }
            pendingTiles = false;
            var sample = owner.querySelector(".dispatcher-complex-card .complex-truck-tile:not([hidden])");
            if (sample !== tileSample) {
                if (tileResize) tileResize.disconnect(); tileSample = sample;
                if (sample && tileResize) tileResize.observe(sample);
            }
            /* offset sizes exclude hover/drag transforms and include the same
               border box used by the real rack layout. Never write into a rack. */
            var width = sample && sample.offsetWidth, height = sample && sample.offsetHeight;
            if (!width || !height) {
                var rack = owner.querySelector(".complex-assigned-trucks"), styles = rack && global.getComputedStyle(rack);
                width = styles && parseFloat(styles.getPropertyValue("--complex-truck-w")) || 88;
                height = styles && parseFloat(styles.getPropertyValue("--complex-truck-h")) || 63;
            }
            setStyle(owner, "--cr-panel-tile-w", width + "px"); setStyle(owner, "--cr-panel-tile-h", height + "px");
            /* Reserve once before a side enters. A smaller post-reflow tile does
               not shrink the reserve again and feed a size/width feedback loop.
               A wider tile may only grow it so no content is clipped. */
            reservedWidth = reservedSide ? Math.max(reservedWidth, width + 22) : width + 22;
            setStyle(owner, "--cr-panel-side-w", reservedWidth + "px");
            setStyle(root, "--cr-panel-side-edge", reservedWidth * (Number(root.style.getPropertyValue("--cr-mm-scale")) || 1) + "px");
            fillGarages(height);
        }
        function scheduleTiles() { if (!dead && tileFrame === null) tileFrame = global.requestAnimationFrame(syncTileSize); }
        var tileResize = typeof global.ResizeObserver === "function" ? new global.ResizeObserver(scheduleTiles) : null;
        var tileObserver = new MutationObserver(scheduleTiles);
        var garageObserver = new MutationObserver(scheduleTiles);
        var garageResize = typeof global.ResizeObserver === "function" ? new global.ResizeObserver(scheduleTiles) : null;
        /* The server watches each rack, whose intrinsic width is cols × tile-w.
           A narrower parent card may therefore leave the rack unchanged and
           never notify it. Reuse the real control runtime's window-resize hook
           once per field size, so it recalculates columns and its existing +N. */
        function refreshFieldLayout() {
            reflowFrame = null;
            if (dead || !observedField || !observedField.isConnected) return;
            if (blocked() && !nativeDrag) { pendingField = true; return; }
            pendingField = false;
            var size = observedField.clientWidth + "x" + observedField.clientHeight;
            if (fieldSize === size) return;
            fieldSize = size; global.dispatchEvent(new global.Event("resize")); scheduleTiles();
        }
        function queueFieldLayout() { if (!dead && reflowFrame === null) reflowFrame = global.requestAnimationFrame(refreshFieldLayout); }
        var fieldResize = typeof global.ResizeObserver === "function" ? new global.ResizeObserver(queueFieldLayout) : null;
        function watchTiles() {
            tileObserver.disconnect(); if (tileResize) tileResize.disconnect(); tileSample = null;
            garageObserver.disconnect(); if (garageResize) garageResize.disconnect();
            var nextLists = Array.prototype.slice.call(owner.querySelectorAll(".dispatcher-excavators, .dispatcher-trucks"));
            garageLists.forEach(function (list) {
                if (nextLists.indexOf(list) < 0) list.querySelectorAll("[data-cr-mm-garage-fill]").forEach(function (slot) { slot.remove(); });
            });
            garageLists = nextLists;
            garageLists.forEach(function (list) {
                garageObserver.observe(list, { childList: true, subtree: true, attributes: true, attributeFilter: ["class", "hidden", "style"] });
                if (garageResize) garageResize.observe(list);
            });
            var grid = owner.querySelector(".dispatcher-zone-grid");
            if (grid) tileObserver.observe(grid, { childList: true, subtree: true, attributes: true, attributeFilter: ["style", "hidden"] });
            var field = owner.querySelector(".dispatcher-complexes");
            if (observedField !== field) {
                if (fieldResize) fieldResize.disconnect(); observedField = field; fieldSize = "";
                if (field && fieldResize) fieldResize.observe(field); queueFieldLayout();
            }
            if (tileFrame !== null) global.cancelAnimationFrame(tileFrame);
            syncTileSize();
        }
        function layout(force) {
            if (dead) return;
            keepCanvasMode();
            /* Android's transient system bars and IME change innerHeight during
               a gesture. Keep the readable canvas scale at a fixed width; the
               separate keyboard inset reduces only the visible field track. */
            var height = global.innerWidth === fullWidth ? Math.max(fullHeight, global.innerHeight) : global.innerHeight;
            var key = global.innerWidth + "x" + height;
            if (!force && layoutKey === key) { pendingLayout = false; return; }
            if (blocked()) { pendingLayout = true; return; }
            layoutKey = key; pendingLayout = false;
            fullWidth = global.innerWidth; fullHeight = height;
            /* Preserve readable tablet scale. The board reserves the open
               panel's track and lets the real field/rack layout use the rest.
               Do not remove the panel class to measure the old desktop grid:
               the server's ResizeObserver would recalculate every truck rack. */
            var referenceHeight = height < 640 ? 736 : Math.max(240, height - 64);
            var width = Math.max(1400, Math.round(1000 * global.innerWidth / referenceHeight));
            var scale = Math.min(global.innerWidth / width, referenceHeight / 1000);
            setStyle(root, "--cr-mm-scale", String(scale));
            setStyle(root, "--cr-panel-canvas-w", width + "px");
            setStyle(root, "--cr-panel-canvas-h", height / scale + "px");
            setStyle(root, "--cr-panel-canvas-vw", width / 100 + "px");
            setStyle(root, "--cr-panel-top-edge", "126px");
            setStyle(root, "--cr-mm-canvas-center", height / 2 + "px");
            setClass(root, "cr-mm-panels", true); setAttribute(root, "data-cr-panels-ready", "true"); syncKeyboardInsets(); scheduleTiles();
        }
        function refresh() {
            if (dead) return;
            syncPlacementUndo();
            /* Input pauses scale/rack work and panel switching, but its visible
               field must still end above the toolbar while the IME is open. */
            syncKeyboardInsets();
            setAttribute(root, "data-cr-panel-modal", dialogOpen() ? "true" : "false");
            var paused = blocked(); machine.pause(paused || !!reportTab);
            if (!paused) {
                if (pendingLayout) layout(false);
                if (pendingField) queueFieldLayout();
                if (pendingTiles) scheduleTiles();
                if (pendingManual) { var wanted = pendingManual.side; pendingManual = null; machine.request(wanted); }
                else if (pendingReveal) { machine.request(pendingReveal.side); scrollRevealed(); }
            }
        }
        function manualRequest(side) {
            if (reportTab) return;
            cancelTruckSearchTimer();
            pendingReveal = null; pendingManual = { side: side };
            if (editing()) doc.activeElement.blur();
            refresh();
        }
        function sideFor(node) { return nodes.left.contains(node) ? "left" : nodes.right.contains(node) ? "right" : null; }
        function finishNativeDrag() {
            dragEpoch += 1;
            if (dragStartTimer !== null) global.clearTimeout(dragStartTimer); dragStartTimer = null;
            if (!nativeDrag) return;
            nativeDrag = null; setAttribute(root, "data-cr-panel-native-drag", null);
            machine.request(null); refresh();
        }
        Object.keys(nodes).forEach(function (side) {
            var copiedPresentation = nodes[side].hasAttribute("data-cr-panel");
            originals[side] = { aria: copiedPresentation ? null : nodes[side].getAttribute("aria-hidden"), inert: copiedPresentation ? false : nodes[side].inert };
            setAttribute(nodes[side], "data-cr-panel", side);
            var handle = doc.createElement("button"); handle.type = "button"; handle.className = "cr-mm-panel-handle";
            handle.dataset.crPanelSide = side; handle.setAttribute("data-role-readonly-safe", "");
            var edge = doc.createElement("div"); edge.className = "cr-mm-panel-edge"; edge.dataset.crPanelSide = side; edge.setAttribute("aria-hidden", "true");
            handles[side] = handle; edges[side] = edge; doc.body.appendChild(edge); doc.body.appendChild(handle);
        });
        render(machine.state()); watchCanvas(); layout(true); watchTiles();
        function stop(event) { event.preventDefault(); event.stopImmediatePropagation(); }
        function click(event) {
            var handle = event.target.closest && event.target.closest(".cr-mm-panel-handle");
            if (handle) {
                stop(event);
                if (Date.now() < suppressClickUntil || dialogOpen()) return;
                var side = handle.dataset.crPanelSide, state = machine.state();
                manualRequest(state.active === side && state.phase === "open" ? null : side);
            }
        }
        function inward(side, dx, dy) { return side === "left" ? dx : side === "right" ? -dx : side === "top" ? dy : -dy; }
        function garageAtEdge(x, inset) {
            return x <= inset ? "left" : x >= global.innerWidth - inset ? "right" : null;
        }
        var undoButton = createPlacementUndo(doc, function () {
            if (!dialogOpen()) return global.FieldLiveActions?.undoPlacement?.();
        });
        function syncPlacementUndo() {
            if (!undoButton) return;
            prepareTabletHeader(nodes.top, undoButton);
            var state = context();
            labelPlacementUndo(undoButton, !reportTab && state.ownShiftOpen && !state.observer ?
                global.FieldLiveActions?.placementUndoLabel?.() : "");
            if (reportTab || nodes.top.hasAttribute("data-cr-mm-report-tab")) {
                setAttribute(nodes.top, "data-cr-mm-report-tab", reportTab || null);
                nodes.top.querySelectorAll(".dispatcher-nav > a[href]:not([data-cr-tv])").forEach(function (link) {
                    var href = new URL(link.href, global.location.href);
                    var selected = href.pathname === (reportTab || "/mining-master/tablet/") && !href.hash;
                    setClass(link, "is-active", selected);
                    setAttribute(link, "aria-current", selected ? "page" : null);
                });
            }
        }
        listen(global, "cr-mm-placement-undo-change", syncPlacementUndo);
        syncPlacementUndo();
        var swipe = bindCardSwipe({
            document: doc,
            source: function (node) {
                var source = node.closest?.(SOURCE);
                if (!source || !owner.contains(source) || !source.draggable || source.dataset.dragBound !== "true" ||
                    node.closest("button, input, select, textarea, a, .complex-truck-more")) return null;
                var state = context();
                if (!state.compatible || !state.shiftOpen || !state.ownShiftOpen || state.observer || dialogOpen()) return null;
                return snapshot(source, owner);
            },
            start: function (selection) {
                if (selection.id === foundTruckId) dismissTruckSearch();
                pendingReveal = null; pendingManual = null; machine.pause(true);
            },
            track: function (selection, x) {
                var side = garageAtEdge(x, 40);
                if (side && canDrop(selection, nodes[side].querySelector("[data-dispatcher-drop]"), context())) machine.request(side);
            },
            target: function (selection, x, y) {
                var side = garageAtEdge(x, 30), state = machine.state();
                var target = side && side === state.active && state.phase === "open" ?
                    nodes[side].querySelector("[data-dispatcher-drop]") :
                    doc.elementFromPoint(x, y)?.closest("[data-dispatcher-drop]");
                return canDrop(selection, target, context()) ? target : null;
            },
            drop: function (selection, target) { return dispatchPlacement(selection, target, context(), global); },
            prepareDrop: function (selection, target) {
                var destination = target.dataset.equipmentId, zone = target.dataset.zoneId;
                function shiftIdentity() {
                    var end = owner.querySelector('[data-confirm-variant="shift-end"]');
                    return end && [end.dataset.confirmDate, end.dataset.confirmTime, end.dataset.confirmPerson].join("|");
                }
                var shift = shiftIdentity();
                return { commit: function () {
                    if (shiftIdentity() !== shift || target.dataset.equipmentId !== destination || target.dataset.zoneId !== zone) return false;
                    var drop = function () { return dispatchPlacement(selection, target, context(), global); };
                    return global.FieldLiveActions?.commitPlacement ?
                        global.FieldLiveActions.commitPlacement(drop, selection, target) : drop();
                } };
            },
            settled: function () { doc.dispatchEvent(new global.Event("cr-mm-placement-settled")); },
            finish: function () { refresh(); machine.activity(); }
        });
        listen(doc, "pointerdown", function (event) {
            cancelTruckSearchTimer();
            pointers.add(event.pointerId); machine.pause(true);
            var start = event.target.closest && event.target.closest(".cr-mm-panel-handle, .cr-mm-panel-edge");
            if (start && event.isPrimary && event.button === 0 && !dialogOpen()) {
                var side = start.dataset.crPanelSide;
                gesture = { id: event.pointerId, start: start, side: side, x: event.clientX, y: event.clientY,
                    closing: machine.state().active === side, locked: false };
            }
        }, true);
        listen(doc, "pointermove", function (event) {
            if (!gesture || gesture.id !== event.pointerId) return;
            var dx = event.clientX - gesture.x, dy = event.clientY - gesture.y;
            var horizontal = gesture.side === "left" || gesture.side === "right", main = Math.abs(horizontal ? dx : dy), cross = Math.abs(horizontal ? dy : dx);
            if (!gesture.locked && cross > 12 && cross >= main) { gesture = null; return; }
            if (!gesture.locked && main > 12 && main > cross * 1.5) {
                gesture.locked = true; try { gesture.start.setPointerCapture(event.pointerId); } catch (_) { /* Cancelled pointer. */ }
            }
            if (gesture && gesture.locked) event.preventDefault();
        }, { passive: false });
        listen(doc, "pointerup", function (event) {
            if (gesture && gesture.id === event.pointerId) {
                var g = gesture; gesture = null;
                if (g.locked) {
                    var distance = inward(g.side, event.clientX - g.x, event.clientY - g.y);
                    suppressClickUntil = Date.now() + 450;
                    if (!g.closing && distance >= 40) manualRequest(g.side);
                    else if (g.closing && distance <= -40) manualRequest(null);
                    event.preventDefault();
                }
            }
            pointers.delete(event.pointerId); refresh(); machine.activity();
        }, { passive: false });
        listen(doc, "pointercancel", function (event) { gesture = null; pointers.delete(event.pointerId); refresh(); machine.activity(); }, true);
        /* Presentation bridge for the server's real HTML5 drag session. It
           exposes an existing drop target; it never dispatches a command/drop.
           A new task observes the result of the original dragstart handler
           (native dispatch may run microtasks between capture and target).
           Assigned trucks stop propagation; synchronous tap DnD ends first. */
        listen(doc, "dragstart", function (event) {
            var source = event.target.closest && event.target.closest(SOURCE), epoch = ++dragEpoch;
            if (!source || !owner.contains(source)) return;
            if (dragStartTimer !== null) global.clearTimeout(dragStartTimer);
            dragStartTimer = global.setTimeout(function () {
                dragStartTimer = null;
                if (dead || epoch !== dragEpoch || event.defaultPrevented || !source.isConnected || !source.classList.contains("dispatcher-dragging")) return;
                var state = context(); if (!state.compatible || !state.shiftOpen || state.observer || state.modalOpen) return;
                if (source.matches(TRUCKS) && source.dataset.equipmentId === foundTruckId) dismissTruckSearch();
                nativeDrag = snapshot(source, owner); pendingReveal = null; pendingManual = null;
                setAttribute(root, "data-cr-panel-native-drag", "true"); machine.pause(true);
            }, 0);
        }, true);
        function exposeNativeTarget(event) {
            if (!nativeDrag) return;
            if (!nativeDrag.source.isConnected || !nativeDrag.source.classList.contains("dispatcher-dragging")) { finishNativeDrag(); return; }
            var side = event.clientX <= 40 ? "left" : event.clientX >= global.innerWidth - 40 ? "right" : null;
            if (side) {
                var target = nodes[side].querySelector("[data-dispatcher-drop]");
                if (canDrop(nativeDrag, target, context())) { event.preventDefault(); machine.request(side); }
            }
        }
        listen(doc, "dragenter", exposeNativeTarget, true); listen(doc, "dragover", exposeNativeTarget, true);
        ["drop", "dragend"].forEach(function (type) { listen(doc, type, function () {
            dragEpoch += 1; Promise.resolve().then(function () { if (!dead) finishNativeDrag(); });
        }, true); });
        listen(doc, "click", click, true);
        function activity(event) {
            var active = machine.state().active;
            if (active && nodes[active].contains(event.target)) machine.activity();
            refresh();
        }
        ["click", "input", "change", "wheel", "scroll"].forEach(function (type) { listen(doc, type, activity, true); });
        listen(doc, "focusin", refresh, true);
        listen(doc, "focusout", function () { global.clearTimeout(settle); settle = global.setTimeout(refresh, 0); }, true);
        listen(doc, "keydown", function (event) {
            if (event.key === "Escape" && swipe.active()) { stop(event); swipe.cancel(); return; }
            if (nativeDrag && event.key === "Escape") return;
            if (event.key === "Escape" && machine.state().active && !dialogOpen()) {
                stop(event); var side = machine.state().active; manualRequest(null); handles[side].focus({ preventScroll: true });
            } else if (event.key === "Enter" && event.target.matches("[data-cr-mm-assign-truck]")) {
                event.preventDefault();
                doc.querySelector("[data-cr-mm-assign-excavator]").focus();
                refresh();
            } else activity(event);
        }, true);
        function resize() { pendingLayout = true; if (frame !== null) return; frame = global.requestAnimationFrame(function () { frame = null; refresh(); }); }
        listen(global, "resize", resize);
        if (global.visualViewport) { listen(global.visualViewport, "resize", resize); listen(global.visualViewport, "scroll", resize); }
        listen(doc, "visibilitychange", function () { if (doc.hidden) { pointers.clear(); gesture = null; pendingReveal = null; finishNativeDrag(); if (!reportTab) machine.request(null); } refresh(); });
        var observer = new MutationObserver(function (records) {
            if (records.some(function (record) { return !isClockMutation(record); })) refresh();
        });
        observer.observe(doc.body, { childList: true, subtree: true, attributes: true, attributeFilter: ["hidden", "open", "aria-hidden", "class"] });
        return {
            owner: owner, matches: function () { return owner.isConnected && nodes.top === owner.querySelector(":scope > .dispatcher-topbar") && nodes.left === owner.querySelector(":scope > .dispatcher-left") && nodes.right === owner.querySelector(":scope > .dispatcher-right") && nodes.bottom === doc.getElementById("cr-mm-toolbar") && garageLists.every(function (list) { return owner.contains(list); }); },
            adopt: function (next) {
                var boardChanged = owner !== next;
                var revealId = pendingReveal && pendingReveal.node.dataset.equipmentId;
                var revealKind = pendingReveal && pendingReveal.node.dataset.dispatcherDrag;
                var nextCanvas = next && next.closest("[data-dispatcher-canvas]");
                var replacements = next && { top: next.querySelector(":scope > .dispatcher-topbar"), left: next.querySelector(":scope > .dispatcher-left"), right: next.querySelector(":scope > .dispatcher-right") };
                if (!nextCanvas || nodes.bottom !== doc.getElementById("cr-mm-toolbar") || Object.keys(replacements).some(function (side) { return !replacements[side]; })) return false;
                if (boardChanged) swipe.cancel();
                ["tile-w", "tile-h", "side-w"].forEach(function (suffix) {
                    setStyle(next, "--cr-panel-" + suffix, owner.style.getPropertyValue("--cr-panel-" + suffix));
                });
                Object.keys(replacements).forEach(function (side) {
                    setAttribute(nodes[side], "data-cr-panel", null); setAttribute(nodes[side], "data-cr-panel-state", null);
                    setAttribute(nodes[side], "aria-hidden", originals[side].aria); setBoolean(nodes[side], "inert", originals[side].inert);
                    nodes[side] = replacements[side];
                    var copied = nodes[side].hasAttribute("data-cr-panel");
                    originals[side] = { aria: copied ? null : nodes[side].getAttribute("aria-hidden"), inert: copied ? false : nodes[side].inert };
                    setAttribute(nodes[side], "data-cr-panel", side);
                });
                var keepInput = machine.state().active === "bottom" && (editing() || keyboardOpen());
                finishNativeDrag();
                owner = next; this.owner = next; canvas = nextCanvas; pendingReveal = null;
                // A fragment can arrive while Find waits for the IME to hide.
                // Resolve the intended truck in the new board, never its old DOM.
                if (revealId && revealKind) {
                    var revealed = Array.prototype.find.call(next.querySelectorAll(SOURCE), function (node) {
                        return node.dataset.equipmentId === revealId && node.dataset.dispatcherDrag === revealKind &&
                            !node.classList.contains("is-placeholder") && !node.classList.contains("is-assigned");
                    });
                    if (revealed) pendingReveal = { node: revealed, side: sideFor(revealed) };
                }
                next.querySelectorAll(".cr-mm-panel-backdrop").forEach(function (node) { node.remove(); });
                watchCanvas(); watchTiles(); render(machine.state());
                if (boardChanged && !keepInput && !reportTab) machine.request(null);
                refresh(); return true;
            },
            layout: function () { layout(false); },
            revealTop: function () {
                root.setAttribute("data-cr-mm-snap-panels", "");
                machine.request("top", true);
                nodes.top.getBoundingClientRect();
                root.removeAttribute("data-cr-mm-snap-panels");
                refresh();
            },
            reveal: function (node) { pendingReveal = node ? { node: node, side: sideFor(node) } : null; refresh(); },
            cancelReveal: function () { pendingReveal = null; },
            selected: function (node) { if (sideFor(node)) { pendingReveal = null; machine.request(null); } },
            completeAction: function () { if (machine.state().active === "bottom") { pendingReveal = null; machine.request(null); } },
            escape: function () { return !!machine.state().active; },
            destroy: function () {
                swipe.destroy();
                undoButton.remove();
                if (dead) return; keepCanvasMode(); dead = true; machine.destroy(); observer.disconnect(); canvasObserver.disconnect(); tileObserver.disconnect(); garageObserver.disconnect(); if (garageResize) garageResize.disconnect(); if (tileResize) tileResize.disconnect(); if (fieldResize) fieldResize.disconnect(); listeners.forEach(function (off) { off(); });
                garageLists.forEach(function (list) { list.querySelectorAll("[data-cr-mm-garage-fill]").forEach(function (slot) { slot.remove(); }); });
                setAttribute(canvas, "data-dispatcher-canvas", serverCanvasMode);
                global.clearTimeout(settle); if (frame !== null) global.cancelAnimationFrame(frame);
                if (tileFrame !== null) global.cancelAnimationFrame(tileFrame);
                if (reflowFrame !== null) global.cancelAnimationFrame(reflowFrame);
                Object.keys(nodes).forEach(function (side) {
                    handles[side].remove(); edges[side].remove(); setAttribute(nodes[side], "data-cr-panel", null); setAttribute(nodes[side], "data-cr-panel-state", null);
                    setAttribute(nodes[side], "aria-hidden", originals[side].aria); setBoolean(nodes[side], "inert", originals[side].inert);
                });
                setClass(root, "cr-mm-panels", false); setAttribute(root, "data-cr-panel-open", null); setAttribute(root, "data-cr-panels-ready", null); setAttribute(root, "data-cr-panel-modal", null);
                nativeDrag = null; dragEpoch += 1; if (dragStartTimer !== null) global.clearTimeout(dragStartTimer); setAttribute(root, "data-cr-panel-native-drag", null);
                ["tile-w", "tile-h", "side-w"].forEach(function (suffix) { owner.style.removeProperty("--cr-panel-" + suffix); });
                ["top-edge", "side-edge", "canvas-w", "canvas-h", "canvas-vw", "keyboard-inset", "toolbar-inset"].forEach(function (suffix) { root.style.removeProperty("--cr-panel-" + suffix); });
            }
        };
    }
    function isCompatible() {
        if (!allowedLocation(global.location) || !doc.body.classList.contains("dispatcher-control-screen") || doc.body.classList.contains("mining-master-mobile-screen")) return false;
        if (doc.body.dataset.appRoleCode !== "mining_master" || !supportsShell(doc.body.dataset.appShellVersion)) return false;
        var shell = doc.querySelector(".dispatcher-shell");
        if (!shell || !doc.querySelector(".dispatcher-board .dispatcher-zone-grid") || !doc.querySelector(".dispatcher-nav a[href]")) return false;
        try {
            var move = new URL(shell.dataset.dispatcherMoveUrl, global.location.href), assign = new URL(shell.dataset.dispatcherAssignUrl, global.location.href);
            if (move.origin !== global.location.origin || assign.origin !== global.location.origin ||
                move.pathname !== "/mining-master/tablet/dispatcher/control/excavator/move/" || assign.pathname !== "/mining-master/tablet/dispatcher/control/truck/assign/") return false;
        } catch (_) { return false; }
        return typeof global.placeDispatcherEquipment === "function" ||
            (typeof global.DataTransfer === "function" && typeof global.DragEvent === "function");
    }
    function context() {
        return { compatible: compatible && isCompatible(), board: doc.querySelector(".dispatcher-board"),
            ownShiftOpen: !!board && board.dataset.dispatcherOwnShiftOpen === "true",
            shiftOpen: !!board && board.dataset.dispatcherShiftOpen === "true" && !board.classList.contains("is-readonly") && doc.body.dataset.roleAccessActive !== "false",
            observer: (doc.body.dataset.observerMode === "true" || doc.body.classList.contains("is-observer-mode")) && doc.body.dataset.observerControl !== "true",
            modalOpen: !!doc.querySelector(MODALS) };
    }
    function ensureToolbar() {
        if (doc.getElementById("cr-mm-toolbar")) return;
        var toolbar = doc.createElement("form");
        toolbar.id = "cr-mm-toolbar";
        toolbar.noValidate = true;
        toolbar.setAttribute("aria-label", "Назначение самосвала на экскаватор");
        [
            { kind: "truck", caption: "Самосвал" },
            { kind: "excavator", caption: "Экскаватор" }
        ].forEach(function (field) {
            if (field.kind === "excavator") {
                var arrow = doc.createElement("span");
                arrow.className = "cr-mm-assign-arrow"; arrow.textContent = "→"; arrow.setAttribute("aria-hidden", "true");
                toolbar.appendChild(arrow);
            }
            var label = doc.createElement("label");
            label.className = "cr-mm-assign-" + field.kind;
            var icon = doc.createElement("img");
            icon.src = "/static/img/equipment/" + field.kind + "-gray.png";
            icon.alt = "";
            label.appendChild(icon);
            var control = doc.createElement("span");
            control.className = "cr-mm-assign-control";
            var caption = doc.createElement("span");
            caption.textContent = field.caption;
            var input = doc.createElement(field.kind === "truck" ? "input" : "select");
            if (field.kind === "truck") {
                input.type = "text";
                input.inputMode = "decimal";
                input.enterKeyHint = "next";
                input.maxLength = 12;
                input.autocomplete = "off";
                input.placeholder = "Номер";
            }
            input.setAttribute("data-cr-mm-assign-" + field.kind, "");
            input.setAttribute("data-role-readonly-safe", "");
            control.appendChild(caption);
            control.appendChild(input);
            label.appendChild(control);
            toolbar.appendChild(label);
        });
        var submit = doc.createElement("button");
        submit.type = "submit";
        submit.textContent = "Найти";
        submit.setAttribute("data-cr-mm-assign-submit", "");
        submit.setAttribute("data-role-readonly-safe", "");
        toolbar.appendChild(submit);
        doc.body.appendChild(toolbar);
    }
    function equipmentName(node) {
        var heading = node.querySelector("h2");
        return (node.dataset.equipmentName || node.dataset.excavatorSlot || heading && heading.textContent || "").trim();
    }
    function equipmentCandidates(selector) {
        var ids = new Set();
        return Array.prototype.filter.call(board.querySelectorAll(selector), function (node) {
            if (!node.dataset.equipmentId || node.classList.contains("is-placeholder") || node.classList.contains("is-assigned") || ids.has(node.dataset.equipmentId)) return false;
            ids.add(node.dataset.equipmentId);
            return true;
        });
    }
    function refreshExcavatorNumbers() {
        var list = doc.querySelector("[data-cr-mm-assign-excavator]");
        if (!list) return;
        var choices = equipmentCandidates(EXCAVATORS).map(function (node) { return [node.dataset.equipmentId, equipmentName(node)]; });
        var source = JSON.stringify(choices);
        if (list.dataset.source === source) return;
        var previous = list.value;
        list.dataset.source = source;
        list.replaceChildren();
        var placeholder = doc.createElement("option");
        placeholder.value = ""; placeholder.textContent = "Выберите";
        list.appendChild(placeholder);
        choices.forEach(function (choice) {
            var option = doc.createElement("option");
            option.value = choice[0]; option.textContent = choice[1];
            list.appendChild(option);
        });
        list.value = choices.some(function (choice) { return choice[0] === previous; }) ? previous : "";
        list.setCustomValidity("");
        syncAssignmentButton();
    }
    function syncAssignmentButton() {
        var list = doc.querySelector("[data-cr-mm-assign-excavator]");
        var button = doc.querySelector("[data-cr-mm-assign-submit]");
        if (list && button) {
            var text = list.value ? "Назначить" : "Найти";
            if (button.textContent !== text) button.textContent = text;
        }
    }
    function cancelTruckSearchTimer() {
        if (truckSearchTimer !== null) global.clearTimeout(truckSearchTimer);
        truckSearchTimer = null;
    }
    function clearFoundTruck() {
        cancelTruckSearchTimer();
        searchPresented = false;
        foundTruckId = "";
        doc.querySelectorAll(".cr-mm-truck-hit").forEach(function (node) { node.classList.remove("cr-mm-truck-hit"); });
        if (edgePanels) edgePanels.cancelReveal();
    }
    function dismissTruckSearch() {
        var input = doc.querySelector("[data-cr-mm-assign-truck]");
        if (input) { input.value = ""; input.setCustomValidity(""); }
        clearFoundTruck();
    }
    function presentTruckSearch(truck, input) {
        clearFoundTruck();
        foundTruckId = truck.dataset.equipmentId;
        searchPresented = true;
        if (input.form.contains(doc.activeElement)) doc.activeElement.blur();
        showFoundTruck(truck, true);
    }
    function showFoundTruck(truck, reveal) {
        var rack = truck.closest(".complex-assigned-trucks");
        if (rack && truck.hidden) { rack.classList.add("cr-mm-expanded-rack"); updateRackControls(); }
        setClass(truck, "cr-mm-truck-hit", true);
        if (reveal && edgePanels) edgePanels.reveal(truck);
    }
    function refreshFoundTruck() {
        var truck = foundTruckId && equipmentCandidates(TRUCKS).find(function (node) { return node.dataset.equipmentId === foundTruckId; });
        board.querySelectorAll(".cr-mm-truck-hit").forEach(function (node) {
            if (node !== truck) node.classList.remove("cr-mm-truck-hit");
        });
        if (!foundTruckId) return;
        if (truck) showFoundTruck(truck, false);
        else if (searchPresented) dismissTruckSearch();
        else clearFoundTruck();
    }
    function previewTruckNumber(input) {
        clearFoundTruck();
        if (!compatible || !board || context().modalOpen) return;
        var value = input.value.trim();
        var matches = equipmentMatches(value, TRUCKS);
        if (matches.length !== 1) return;
        foundTruckId = matches[0].dataset.equipmentId;
        showFoundTruck(matches[0], false);
        if (matches[0].closest(".dispatcher-complex-card")) matches[0].scrollIntoView({ block: "nearest", inline: "nearest" });
        var destination = input.form.querySelector("[data-cr-mm-assign-excavator]");
        if (destination.value || !/^\d+$/.test(value)) return;
        // A complete short number may still be the beginning of another truck's
        // number. Let the operator finish it at any speed or explicitly tap Find.
        truckSearchTimer = global.setTimeout(function () {
            truckSearchTimer = null;
            if (board !== doc.querySelector(".dispatcher-board")) reconcile();
            if (!compatible || !input.isConnected || doc.activeElement !== input || destination.value || context().modalOpen || doc.hidden) return;
            var prefix = value.replace(/^0+(?=\d)/, "");
            if (equipmentCandidates(TRUCKS).some(function (node) {
                var suffix = equipmentName(node).match(/(\d+)\s*$/);
                var number = suffix && suffix[1].replace(/^0+(?=\d)/, "");
                return number && number !== prefix && number.startsWith(prefix);
            })) return;
            var current = equipmentMatches(input.value.trim(), TRUCKS);
            if (current.length === 1 && current[0].dataset.equipmentId === foundTruckId) presentTruckSearch(current[0], input);
        }, 900);
    }
    function assignmentError(input, text) {
        input.setCustomValidity(text);
        input.reportValidity();
        return null;
    }
    function equipmentMatches(value, selector) {
        if (!value) return [];
        var numeric = /^\d+$/.test(value);
        var number = value.replace(/^0+(?=\d)/, "");
        return equipmentCandidates(selector).filter(function (node) {
            var name = equipmentName(node);
            if (!numeric) return name.toLocaleLowerCase("ru") === value.toLocaleLowerCase("ru") || "№ " + name === value;
            var suffix = name.match(/(\d+)\s*$/);
            return suffix && suffix[1].replace(/^0+(?=\d)/, "") === number;
        });
    }
    function equipmentByNumber(input, selector, noun) {
        var value = input.value.trim();
        if (!value) return assignmentError(input, "Введите номер " + noun + ".");
        var number = value.replace(/^0+(?=\d)/, "");
        var matches = equipmentMatches(value, selector);
        if (!matches.length) return assignmentError(input, "Номер " + number + " не найден на пульте.");
        if (matches.length > 1) return assignmentError(input, "Номер " + number + " встречается несколько раз. Выберите самосвал на рабочем поле.");
        return matches[0];
    }
    function assignByNumbers(toolbar) {
        var truckInput = toolbar.querySelector("[data-cr-mm-assign-truck]");
        var excavatorInput = toolbar.querySelector("[data-cr-mm-assign-excavator]");
        truckInput.setCustomValidity("");
        excavatorInput.setCustomValidity("");
        var state = context();
        if (state.modalOpen) return;
        if (!excavatorInput.value) {
            var found = equipmentByNumber(truckInput, TRUCKS, "самосвала");
            if (!found) return;
            presentTruckSearch(found, truckInput);
            return;
        }
        if (Date.now() < busyUntil) return;
        if (!state.compatible || state.observer || doc.body.dataset.roleAccessActive === "false") {
            assignmentError(excavatorInput, "Назначение недоступно в режиме просмотра.");
            return;
        }
        if (!state.shiftOpen) {
            assignmentError(excavatorInput, "Для назначения откройте смену.");
            return;
        }
        var truck = equipmentByNumber(truckInput, TRUCKS, "самосвала");
        if (!truck) return;
        var excavator = equipmentCandidates(EXCAVATORS).find(function (node) { return node.dataset.equipmentId === excavatorInput.value; });
        if (!excavator) {
            assignmentError(excavatorInput, "Экскаватор больше недоступен. Выберите его заново.");
            refreshExcavatorNumbers();
            return;
        }
        if (truck.closest("[data-dispatcher-drop='complex']") === excavator) {
            assignmentError(excavatorInput, "Самосвал уже назначен на этот экскаватор.");
            return;
        }
        var assignment = snapshot(truck, board);
        if (!canDrop(assignment, excavator, state)) {
            assignmentError(excavatorInput, "Состояние техники изменилось. Повторите назначение.");
            return;
        }
        busyUntil = Date.now() + 1200;
        try {
            if (!dispatchPlacement(assignment, excavator, state, global)) {
                assignmentError(excavatorInput, "Назначение недоступно. Проверьте состояние техники.");
                return;
            }
            toolbar.reset(); syncAssignmentButton(); clearFoundTruck();
            if (toolbar.contains(doc.activeElement)) doc.activeElement.blur();
            if (edgePanels) edgePanels.completeAction();
        } catch (_) {
            assignmentError(excavatorInput, "Не удалось передать назначение. Проверьте состояние техники.");
        }
    }
    function fitCanvas() { if (edgePanels) edgePanels.layout(); else fitCanvasBase(); }
    function fitCanvasBase() {
        if (!compatible) return;
        var canvas = doc.querySelector("[data-dispatcher-canvas]"); if (!canvas) return;
        var height = Math.max(240, global.innerHeight - 64), designHeight = 1000;
        /* The keyboard reduces working height, not the readable size of every
           control. Keep the usual tablet scale and let the existing grids scroll. */
        var referenceHeight = global.innerHeight < 640 ? 736 : height;
        var width = Math.max(1400, Math.round(designHeight * global.innerWidth / referenceHeight));
        var scale = Math.min(global.innerWidth / width, referenceHeight / designHeight);
        var canvasHeight = Math.min(designHeight, height / scale);
        setAttribute(canvas, "data-dispatcher-canvas", "on");
        setStyle(canvas, "--dispatcher-canvas-w", width + "px"); setStyle(canvas, "--dispatcher-canvas-h", canvasHeight + "px");
        setStyle(canvas, "--dispatcher-canvas-scale", String(scale)); setStyle(canvas, "--gd-vw", width / 100 + "px"); setStyle(canvas, "--gd-vh", designHeight / 100 + "px");
        setStyle(doc.documentElement, "--cr-mm-scale", String(scale));
        setStyle(doc.documentElement, "--cr-mm-canvas-center", height / 2 + "px");
    }
    function updateRackControls() {
        if (!board) return;
        board.querySelectorAll(".complex-truck-more").forEach(function (more) {
            var rack = more.closest(".complex-assigned-trucks");
            var expanded = !!rack && rack.classList.contains("cr-mm-expanded-rack");
            setAttribute(more, "role", "button"); setAttribute(more, "tabindex", "0");
            setAttribute(more, "aria-expanded", expanded ? "true" : "false");
            setAttribute(more, "aria-label", expanded ? "Свернуть список самосвалов" : "Показать все самосвалы комплекса");
        });
    }
    function collapseRacks() {
        doc.querySelectorAll(".cr-mm-expanded-rack").forEach(function (rack) { rack.classList.remove("cr-mm-expanded-rack"); });
        updateRackControls();
    }
    function reconcile() {
        queued = false; if (!allowedLocation(global.location)) return;
        compatible = isCompatible();
        setClass(doc.documentElement, "cr-mm-incompatible", !compatible);
        if (!compatible) {
            clearFoundTruck();
            if (edgePanels) { edgePanels.destroy(); edgePanels = null; }
            collapseRacks(); setClass(doc.documentElement, "cr-mm-tablet", false);
            var toolbar = doc.getElementById("cr-mm-toolbar"); if (toolbar) toolbar.remove();
            if (!doc.getElementById("cr-mm-compatibility-warning")) {
                var warning = doc.createElement("main");
                warning.id = "cr-mm-compatibility-warning";
                warning.setAttribute("role", "alert");
                var title = doc.createElement("h1");
                title.textContent = "Требуется обновление приложения";
                warning.append(title);
                doc.body.prepend(warning);
            }
            return;
        }
        var warning = doc.getElementById("cr-mm-compatibility-warning"); if (warning) warning.remove();
        var next = doc.querySelector(".dispatcher-board");
        if (edgePanels && (edgePanels.owner !== next || !edgePanels.matches()) && !edgePanels.adopt(next)) { edgePanels.destroy(); edgePanels = null; }
        if (board !== next) { board = next; collapseRacks(); }
        setClass(doc.documentElement, "cr-mm-tablet", true);
        syncComplexOrder();
        ensureToolbar();
        refreshExcavatorNumbers();
        refreshFoundTruck();
        if (!edgePanels) edgePanels = createEdgePanels(board);
        fitCanvas();
    }
    function schedule() { if (!queued) { queued = true; global.requestAnimationFrame(reconcile); } }
    function bind() {
        if (bound) return; bound = true;
        // Dismiss on a completed tap, not pointerdown: a finger can still be
        // starting a scroll or a drag. Never cancel the control's own event.
        var tap = null;
        global.addEventListener("pointerdown", function (event) {
            tap = foundTruckId && event.isPrimary && event.button === 0 ?
                { id: event.pointerId, x: event.clientX, y: event.clientY } : null;
        }, true);
        global.addEventListener("pointercancel", function () { tap = null; }, true);
        global.addEventListener("pointerup", function (event) {
            var start = tap; tap = null;
            if (!foundTruckId || !start || start.id !== event.pointerId ||
                Math.hypot(event.clientX - start.x, event.clientY - start.y) > 12) return;
            if (doc.documentElement.dataset.crPanelOpen === "bottom" && event.target.closest("#cr-mm-toolbar")) {
                // A deliberate swipe back into the form resumes editing the
                // located truck, so the destination can be chosen without haste.
                searchPresented = false;
            } else dismissTruckSearch();
        }, true);
        doc.addEventListener("click", function (event) {
            if (!compatible || !event.target.closest) return;
            var more = event.target.closest(".complex-truck-more");
            if (more && board && board.contains(more) && !context().modalOpen) {
                event.preventDefault(); event.stopPropagation();
                var rack = more.closest(".complex-assigned-trucks");
                if (rack) { rack.classList.toggle("cr-mm-expanded-rack"); updateRackControls(); }
                return;
            }
        }, true);
        doc.addEventListener("submit", function (event) {
            if (event.target.id !== "cr-mm-toolbar") return;
            event.preventDefault();
            assignByNumbers(event.target);
        });
        doc.addEventListener("input", function (event) {
            if (event.target.matches("[data-cr-mm-assign-truck]")) { event.target.setCustomValidity(""); previewTruckNumber(event.target); }
        });
        doc.addEventListener("change", function (event) {
            if (event.target.matches("[data-cr-mm-assign-excavator]")) { event.target.setCustomValidity(""); syncAssignmentButton(); }
        });
        doc.addEventListener("keydown", function (event) {
            if ((event.key === "Enter" || event.key === " ") && event.target.matches(".complex-truck-more[role='button']")) { event.preventDefault(); event.stopPropagation(); event.target.click(); }
            if (event.key === "Escape" && !(edgePanels && edgePanels.escape())) collapseRacks();
        }, true);
        doc.addEventListener("visibilitychange", function () { if (doc.hidden) collapseRacks(); });
        global.addEventListener("pagehide", function () { collapseRacks(); if (edgePanels) { edgePanels.destroy(); edgePanels = null; } });
        global.addEventListener("resize", fitCanvas);
        if (global.visualViewport) global.visualViewport.addEventListener("resize", fitCanvas);
        var observer = new MutationObserver(function (records) {
            if (records.some(function (record) {
                if (isClockMutation(record)) return false;
                var node = record.target.nodeType === 1 ? record.target : record.target.parentElement;
                if (node && node.closest("#cr-mm-toolbar, #cr-mm-compatibility-warning")) return false;
                if (record.type === "attributes") return record.oldValue !== record.target.getAttribute(record.attributeName);
                return Array.prototype.some.call(record.addedNodes, function (child) { return child.nodeType === 1 && child.id !== "cr-mm-toolbar" && child.id !== "cr-mm-compatibility-warning"; }) ||
                    Array.prototype.some.call(record.removedNodes, function (child) { return child === board; });
            })) schedule();
        });
        observer.observe(doc.body, { childList: true, subtree: true, attributes: true, attributeOldValue: true, attributeFilter: ["data-dispatcher-shift-open", "data-role-access-active", "data-observer-mode", "data-observer-control", "data-app-role-code", "data-app-shell-version", "data-drag-bound", "data-dispatcher-drop-bound", "data-haul-assignment-state-id", "data-excavator-slot", "data-zone-label"] });
    }
    function init() {
        if (!allowedLocation(global.location) && !allowedRelatedLocation(global.location)) return;
        if (!doc.body || doc.readyState === "loading") { doc.addEventListener("DOMContentLoaded", init, { once: true }); return; }
        bindShiftPresentation();
        if (allowedRelatedLocation(global.location)) {
            if (edgePanels) { edgePanels.destroy(); edgePanels = null; }
            /* Report pages use the real viewport: Android clips the scrolling shell
               when it is nested inside the desktop transform canvas. No board actions. */
            var pageReady = doc.body.dataset.appRoleCode === "mining_master" &&
                supportsShell(doc.body.dataset.appShellVersion) &&
                doc.body.classList.contains("dispatcher-control-screen") &&
                !!doc.querySelector(".dispatcher-analytics-shell > .dispatcher-analytics-board");
            setClass(doc.documentElement, "cr-mm-tablet-page", pageReady);
            if (pageReady) {
                var reportHeader = doc.querySelector(".dispatcher-analytics-board > .dispatcher-topbar");
                var title = reportHeader?.querySelector(".dispatcher-command-context > strong");
                if (title && !title.dataset.crReportPrintTitle && title.textContent.trim() !== "Горный мастер") {
                    title.dataset.crReportPrintTitle = title.textContent.trim();
                }
                prepareTabletHeader(reportHeader);
                // Direct visits can arrive without the APK marker on a server-generated document.
                if (global.CopperFieldPage?.postMessage && doc.body.dataset.nativeApp !== "true") {
                    doc.body.dataset.nativeApp = "true";
                    var guard = global.AppPwaContractGuard;
                    if (guard) guard.registerJavaScript(guard.getState().javascriptVersion);
                }
            }
            return;
        }
        bindShiftHeaderFragments();
        bind(); reconcile();
    }
    function setReportHeader(tab) {
        reportTab = tab;
        if (!edgePanels) return false;
        edgePanels.revealTop();
        return true;
    }
    global.CopperMiningMasterTablet = { version: VERSION, init: init, createPanelState: createPanelState, bindCardSwipe: bindCardSwipe, createPlacementUndo: createPlacementUndo, labelPlacementUndo: labelPlacementUndo, prepareTabletHeader: prepareTabletHeader, mirrorTabletHeader: mirrorTabletHeader, setReportHeader: setReportHeader, showTop: function () { edgePanels?.revealTop(); }, cancel: function () { var toolbar = doc.getElementById("cr-mm-toolbar"); if (toolbar) toolbar.reset(); syncAssignmentButton(); clearFoundTruck(); } };
    init();
})(typeof window !== "undefined" ? window : globalThis);
