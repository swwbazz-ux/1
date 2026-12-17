"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const {dispatcherScreenSource} = require("./dispatcher-screen-source");


const RUNTIME_SOURCE = [
    "dispatcher-control-v1.js",
    "dispatcher-board-v1.js",
    "dispatcher-board-actions-v1.js",
    "dispatcher-board-dnd-v1.js",
    "dispatcher-detail-v1.js",
].map((name) => fs.readFileSync(path.resolve(__dirname, "..", name), "utf8")).join("\n");
const REALTIME_SOURCE = fs.readFileSync(
    path.resolve(__dirname, "..", "dispatcher-realtime-v1.js"),
    "utf8"
);
const RECONCILER_SOURCE = fs.readFileSync(
    path.resolve(__dirname, "..", "dispatcher-fragment-reconciler-v1.js"),
    "utf8"
);
const ASSIGNMENT_STATE_SOURCE = fs.readFileSync(
    path.resolve(__dirname, "..", "dispatcher-haul-assignment-state-v1.js"),
    "utf8"
);
const MUTATIONS_SOURCE = fs.readFileSync(
    path.resolve(__dirname, "..", "dispatcher-board-mutations-v1.js"),
    "utf8"
);
const DND_SOURCE = fs.readFileSync(
    path.resolve(__dirname, "..", "dispatcher-board-dnd-v1.js"),
    "utf8"
);
const TEMPLATE_SOURCE = dispatcherScreenSource();


function extractBraceBlock(source, signature, label) {
    const start = source.indexOf(signature);
    assert.notEqual(start, -1, `${label} signature was not found.`);
    const open = source.indexOf("{", start + signature.length);
    assert.notEqual(open, -1, `${label} opening brace was not found.`);

    let depth = 0;
    let quote = "";
    let escaped = false;
    let lineComment = false;
    let blockComment = false;

    for (let index = open; index < source.length; index += 1) {
        const character = source[index];
        const next = source[index + 1] || "";
        if (lineComment) {
            if (character === "\n") lineComment = false;
            continue;
        }
        if (blockComment) {
            if (character === "*" && next === "/") {
                blockComment = false;
                index += 1;
            }
            continue;
        }
        if (quote) {
            if (escaped) {
                escaped = false;
            } else if (character === "\\") {
                escaped = true;
            } else if (character === quote) {
                quote = "";
            }
            continue;
        }
        if (character === "/" && next === "/") {
            lineComment = true;
            index += 1;
            continue;
        }
        if (character === "/" && next === "*") {
            blockComment = true;
            index += 1;
            continue;
        }
        if (character === "'" || character === '"' || character === "`") {
            quote = character;
            continue;
        }
        if (character === "{") {
            depth += 1;
        } else if (character === "}") {
            depth -= 1;
            if (depth === 0) return source.slice(start, index + 1);
        }
    }
    assert.fail(`${label} closing brace was not found.`);
}


class ClassListStub {
    constructor(classNames = []) {
        this.values = new Set(classNames);
    }

    contains(className) {
        return this.values.has(className);
    }

    add(...classNames) {
        classNames.forEach((className) => this.values.add(className));
    }

    remove(...classNames) {
        classNames.forEach((className) => this.values.delete(className));
    }
}


class ElementStub {
    constructor({dataset = {}, classNames = []} = {}) {
        this.dataset = {...dataset};
        this.classList = new ClassListStub(classNames);
        this.listeners = new Map();
    }

    addEventListener(type, listener) {
        const listeners = this.listeners.get(type) || [];
        listeners.push(listener);
        this.listeners.set(type, listeners);
    }

    dispatch(type, event = {}) {
        event.type = type;
        event.defaultPrevented = false;
        event.preventDefault = () => {
            event.defaultPrevented = true;
        };
        event.stopPropagation = () => {};
        for (const listener of this.listeners.get(type) || []) {
            listener.call(this, event);
        }
        return event;
    }

    querySelector() {
        return null;
    }
}


function createRuntime(initialShiftOpen, freshShiftOpen) {
    const tile = new ElementStub({
        dataset: {
            dispatcherDrag: "truck",
            equipmentId: "12",
            equipmentName: "Самосвал 12",
        },
    });
    const zone = new ElementStub({
        dataset: {
            dispatcherDrop: "complex",
            equipmentId: "34",
        },
    });
    const board = new ElementStub();
    const freshBoard = new ElementStub({
        dataset: {
            dispatcherShiftOpen: freshShiftOpen ? "true" : "false",
        },
        classNames: freshShiftOpen ? [] : ["is-readonly"],
    });
    const documentStub = {
        body: {
            appendChild() {},
        },
        querySelector(selector) {
            if (selector === ".dispatcher-board") return board;
            if (selector === "[data-dispatcher-excavator-garage]") return null;
            return null;
        },
        querySelectorAll(selector) {
            if (selector === "[data-dispatcher-drag]") return [tile];
            if (selector === "[data-equipment-card-id]") return [];
            if (selector === "[data-dispatcher-drop='complex']") return [zone];
            return [];
        },
    };
    const context = {
        console,
        document: documentStub,
        Promise,
        fetchCount: 0,
    };
    const syncSource = extractBraceBlock(
        RUNTIME_SOURCE,
        "function syncDispatcherShiftRuntime(freshBoard)",
        "Dispatcher shift runtime sync"
    );
    const assignmentStateFactorySource = extractBraceBlock(
        ASSIGNMENT_STATE_SOURCE,
        "function createDispatcherHaulAssignmentState()",
        "Haul assignment state factory"
    );
    const dndFactorySource = extractBraceBlock(
        DND_SOURCE,
        "function createDispatcherBoardDnD(options)",
        "Dispatcher drag-and-drop factory"
    );
    vm.runInNewContext(
        `
        var dispatcherShiftOpen = ${initialShiftOpen ? "true" : "false"};
        function dispatcherShiftIsOpen() { return dispatcherShiftOpen; }
        var board = null;
        var dispatcherAssignTruckUrl = "/dispatcher/assign-truck/";
        var dispatcherMoveExcavatorUrl = "/dispatcher/excavator/move/";
        function bindEquipmentCardTrigger() {}
        function dispatcherPost() {
            fetchCount += 1;
            return Promise.resolve({});
        }
        function applyDesktopTruckAction(response) { return response; }
        function showDispatcherDnDError(error) { throw error; }
        function handleDesktopOptimisticBoardError(error) { throw error; }
        function refreshDesktopBoardAfterStructuralAction(response) { return Promise.resolve(response); }
        function activateDesktopComplexFromExcavatorTile() {}
        function moveDesktopComplexToExcavatorGarage() {}
        ${syncSource}
        ${assignmentStateFactorySource}
        ${dndFactorySource}
        var dispatcherHaulAssignmentState = createDispatcherHaulAssignmentState();
        var dispatcherDnD = createDispatcherBoardDnD({
            document: document,
            post: dispatcherPost,
            moveExcavatorUrl: dispatcherMoveExcavatorUrl,
            assignTruckUrl: dispatcherAssignTruckUrl,
            getShiftOpen: dispatcherShiftIsOpen,
            getBoard: function () { return board; },
            getAssignmentStateId: dispatcherHaulAssignmentState.getStateId,
            collectComplexAssignmentStates: dispatcherHaulAssignmentState.collectComplexStates,
            applyHaulAssignmentStates: dispatcherHaulAssignmentState.applyStates,
            applyDesktopTruckAction: applyDesktopTruckAction,
            refreshDesktopBoardAfterStructuralAction: refreshDesktopBoardAfterStructuralAction,
            activateDesktopComplexFromExcavatorTile: activateDesktopComplexFromExcavatorTile,
            moveDesktopComplexToExcavatorGarage: moveDesktopComplexToExcavatorGarage,
            handleStructuralError: handleDesktopOptimisticBoardError,
            showError: showDispatcherDnDError
        });
        function bindDispatcherDesktopInteractions() {
            dispatcherDnD.bind();
        }
        `,
        context,
        {filename: "templates/trips/dispatcher_control.html#dispatcher-shift-runtime"}
    );
    context.syncDispatcherShiftRuntime(freshBoard);
    context.bindDispatcherDesktopInteractions();
    return {context, tile, zone};
}


function dragEvent() {
    return {
        dataTransfer: {
            effectAllowed: "",
            setData() {},
            setDragImage() {},
        },
    };
}


function createConflictRecoveryRuntime({refreshResults = [true]} = {}) {
    const timers = [];
    const refreshCalls = [];
    const wakes = [];
    const warnings = [];
    let unsafe = false;
    let reloads = 0;
    const dispatcherNotice = {hidden: true};
    const dispatcherNoticeMessage = {textContent: ""};
    class CustomEventMock {
        constructor(type, options = {}) {
            this.type = type;
            this.detail = options.detail || {};
        }
    }
    const functionSignatures = [
        "function wakeDispatcherConflictRecovery(reason)",
        "function scheduleDispatcherConflictRefresh(delayMs)",
        "function flushDispatcherConflictRefresh()",
        "function closeDispatcherNotice()",
        "function showDispatcherNotice(message)",
        "function showDispatcherDnDError(error)",
    ];
    const context = {
        Math,
        Number,
        Promise,
        CustomEvent: CustomEventMock,
        console: {warn(message) { warnings.push(message); }},
        dispatcherNotice,
        dispatcherNoticeMessage,
        dispatcherNoticeClose: null,
        dispatcherConflictRefreshPending: false,
        dispatcherConflictRefreshInFlight: null,
        dispatcherConflictRefreshTimer: null,
        dispatcherConflictRefreshApplyFailures: 0,
        dispatcherConflictRefreshRetryAfterFlight: false,
        window: {
            AppRealtime: {wake(reason) { wakes.push(reason); }},
            dispatchEvent() {},
            setTimeout(callback, delay) {
                timers.push({callback, delay});
                return timers.length;
            },
        },
        isDispatcherOperationalRefreshUnsafe() { return unsafe; },
        isMiningMasterMobilePage() { return false; },
        refreshMobileBoardFromServer() { throw new Error("mobile refresh is not expected"); },
        refreshDispatcherDesktopBoardFromServer(options) {
            refreshCalls.push(options);
            return Promise.resolve(refreshResults.shift());
        },
        reloadDispatcherBoardAsFallback() { reloads += 1; },
    };
    vm.runInNewContext(
        functionSignatures.map((signature) => extractBraceBlock(
            RUNTIME_SOURCE,
            signature,
            signature
        )).join("\n"),
        context,
        {filename: "dispatcher-control-v1.js#assignment-conflict-recovery"}
    );
    async function runNextTimer() {
        const timer = timers.shift();
        assert.ok(timer, "Expected a scheduled conflict recovery timer.");
        context.dispatcherConflictRefreshTimer = null;
        timer.callback();
        await new Promise((resolve) => setImmediate(resolve));
        await Promise.resolve();
        return timer.delay;
    }
    return {
        context,
        dispatcherNotice,
        dispatcherNoticeMessage,
        refreshCalls,
        wakes,
        warnings,
        timers,
        runNextTimer,
        setUnsafe(value) { unsafe = value; },
        reloadCount() { return reloads; },
    };
}


test("closed to open fragment enables dispatcher drag-and-drop without reload", async () => {
    const {context, tile, zone} = createRuntime(false, true);

    const dragStart = tile.dispatch("dragstart", dragEvent());
    zone.dispatch("drop");
    await Promise.resolve();

    assert.equal(context.dispatcherShiftOpen, true);
    assert.equal(dragStart.defaultPrevented, false);
    assert.equal(context.fetchCount, 1);
});


test("open to closed fragment blocks dispatcher drag-and-drop with fetch count zero", async () => {
    const {context, tile, zone} = createRuntime(true, false);

    const dragStart = tile.dispatch("dragstart", dragEvent());
    zone.dispatch("drop");
    await Promise.resolve();

    assert.equal(context.dispatcherShiftOpen, false);
    assert.equal(dragStart.defaultPrevented, true);
    assert.equal(context.fetchCount, 0);
});


test("fallback расформирования сохраняет новые версии назначений до переноса плиток", async () => {
    const placementTargetSource = extractBraceBlock(
        DND_SOURCE,
        "function placementTarget(tile, target)",
        "Dispatcher placement target"
    );
    const placeTileSource = extractBraceBlock(
        RUNTIME_SOURCE,
        "function placeTile(tile, target)",
        "Dispatcher placement command"
    );
    const structuralRefreshSource = extractBraceBlock(
        RUNTIME_SOURCE,
        "function refreshDesktopBoardAfterStructuralAction(response, localFallback)",
        "Dispatcher structural refresh"
    );
    const assignmentStateFactorySource = extractBraceBlock(
        ASSIGNMENT_STATE_SOURCE,
        "function createDispatcherHaulAssignmentState()",
        "Haul assignment state factory"
    );
    const garage = new ElementStub({dataset: {dispatcherDrop: "excavator-garage"}});
    const truck = new ElementStub({
        dataset: {equipmentId: "17", haulAssignmentStateId: "41", complexTruck: "true"},
    });
    const complexCard = new ElementStub({
        dataset: {dispatcherDrag: "complex", equipmentId: "3", equipmentName: "3"},
    });
    complexCard.querySelectorAll = () => [truck];
    const movedTokens = [];
    const posted = [];
    const context = {
        Promise,
        dispatcherMoveExcavatorUrl: "/dispatcher/excavator/move/",
        canPlaceTile() { return true; },
        dispatcherPost(url, payload, options) {
            posted.push({url, payload, options});
            return Promise.resolve({assignment_state_ids: {17: 99}});
        },
        refreshDispatcherDesktopBoardFromServer() {
            return Promise.resolve(false);
        },
        requestDispatcherDesktopDangerConfirmation(options) {
            options.action();
        },
        moveDesktopComplexToExcavatorGarage() {
            movedTokens.push(truck.dataset.haulAssignmentStateId);
        },
        handleDesktopOptimisticBoardError(error) {
            throw error;
        },
    };
    vm.runInNewContext(
        `
        ${assignmentStateFactorySource}
        var dispatcherHaulAssignmentState = createDispatcherHaulAssignmentState();
        var collectComplexAssignmentStates = dispatcherHaulAssignmentState.collectComplexStates;
        var applyHaulAssignmentStates = dispatcherHaulAssignmentState.applyStates;
        ${structuralRefreshSource}
        ${placementTargetSource}
        ${placeTileSource}
        `,
        context,
        {filename: "dispatcher-board-v1.js#inactive-complex-fallback"}
    );

    assert.equal(context.placeTile(complexCard, garage), true);
    await new Promise((resolve) => setImmediate(resolve));
    await Promise.resolve();

    assert.equal(posted.length, 1);
    assert.equal(posted[0].payload.expected_assignment_states["17"], "41");
    assert.deepEqual(Object.keys(posted[0].payload.expected_assignment_states), ["17"]);
    assert.equal(posted[0].options.queueOnNetworkFailure, false);
    assert.deepEqual(movedTokens, ["99"]);
});

test("empty complex fallback clears stale plan markers before the next fragment", () => {
    const resetSource = extractBraceBlock(
        MUTATIONS_SOURCE,
        "function resetDesktopComplexCardToEmpty(complexCard)",
        "Dispatcher empty complex reset"
    );
    const clearPlanSource = extractBraceBlock(
        MUTATIONS_SOURCE,
        "function clearComplexPlanPresentation(complexCard)",
        "Dispatcher empty complex plan presentation reset"
    );
    const styleValues = {
        "--complex-progress": "74%",
        "--complex-total-progress": "174%",
    };
    const removedAttributes = [];
    const complexCard = {
        className: "dispatcher-complex-card status-orange is-plan-overrun",
        dataset: {
            zoneId: "82",
            zoneLabel: "K-530",
            dispatcherDrag: "complex",
            equipmentId: "530",
            placementZone: "active",
            planStatus: "in_progress",
            planPercent: "74",
            planLoopPercent: "34",
            planCompletedLoops: "3",
            planProgressPhase: "amber",
            planMode: "loops",
            planValue: "400",
            planFact: "296",
            planUnit: "м³",
            planGroup: "Смена 1",
        },
        style: {
            setProperty(name, value) {
                styleValues[name] = value;
            },
        },
        classList: {remove() {}},
        removeAttribute(name) {
            removedAttributes.push(name);
        },
        innerHTML: "",
    };
    const context = {complexCard};

    vm.runInNewContext(`${clearPlanSource}\n${resetSource}\nresetDesktopComplexCardToEmpty(complexCard);`, context, {
        filename: "dispatcher-board-mutations-v1.js#empty-complex-plan-reset",
    });

    assert.equal(complexCard.className, "dispatcher-complex-card status-empty");
    assert.equal(complexCard.dataset.zoneId, "82");
    assert.equal(complexCard.dataset.dispatcherDrop, "complex");
    assert.equal(complexCard.dataset.placementZone, undefined);
    [
        "planStatus",
        "planPercent",
        "planLoopPercent",
        "planCompletedLoops",
        "planProgressPhase",
        "planMode",
        "planValue",
        "planFact",
        "planUnit",
        "planGroup",
    ].forEach((key) => assert.equal(complexCard.dataset[key], undefined, key));
    assert.equal(styleValues["--complex-progress"], "0%");
    assert.equal(styleValues["--complex-total-progress"], "0%");
    assert.deepEqual(removedAttributes.sort(), ["draggable", "role", "tabindex"]);
});

test("ошибка структурного переноса не оставляет необработанное отклонение при недоступном refresh", async () => {
    const errorHandlerSource = extractBraceBlock(
        RUNTIME_SOURCE,
        "function handleDesktopOptimisticBoardError(error)",
        "Dispatcher structural error handler"
    );
    const shown = [];
    const context = {
        Promise,
        showDispatcherDnDError(error) {
            shown.push(error.message);
        },
        refreshDispatcherDesktopBoardFromServer() {
            return Promise.reject(new Error("refresh offline"));
        },
    };
    vm.runInNewContext(errorHandlerSource, context);

    const result = await context.handleDesktopOptimisticBoardError(new Error("move offline"));

    assert.equal(result, null);
    assert.deepEqual(shown, ["move offline"]);
});


test("assignment conflict refreshes the dispatcher board once after the notice closes", async () => {
    const runtime = createConflictRecoveryRuntime();

    runtime.context.showDispatcherDnDError({
        message: "Состояние назначения самосвала изменилось.",
        conflict: true,
    });

    assert.equal(runtime.dispatcherNotice.hidden, false);
    assert.equal(runtime.dispatcherNoticeMessage.textContent, "Состояние назначения самосвала изменилось.");
    assert.equal(runtime.refreshCalls.length, 0, "The board must not mutate behind an active notice.");

    runtime.context.closeDispatcherNotice();
    assert.equal(runtime.dispatcherNotice.hidden, true);
    assert.equal(runtime.timers.length, 1);
    await runtime.runNextTimer();

    assert.equal(runtime.refreshCalls.length, 1);
    assert.equal(runtime.refreshCalls[0].forceFullBoard, true);
    assert.equal(runtime.context.dispatcherConflictRefreshPending, false);

    runtime.context.closeDispatcherNotice();
    assert.equal(runtime.timers.length, 0, "Closing the notice twice must not duplicate refreshes.");
});


test("assignment conflict waits until other unsafe dispatcher interaction is over", async () => {
    const runtime = createConflictRecoveryRuntime();
    runtime.context.showDispatcherDnDError({message: "conflict", conflict: true});
    runtime.setUnsafe(true);
    runtime.context.closeDispatcherNotice();

    await runtime.runNextTimer();
    assert.equal(runtime.refreshCalls.length, 0);
    assert.equal(runtime.timers.length, 1);
    assert.equal(runtime.timers[0].delay, 500);

    runtime.setUnsafe(false);
    await runtime.runNextTimer();
    assert.equal(runtime.refreshCalls.length, 1);
    assert.equal(runtime.context.dispatcherConflictRefreshPending, false);
});


test("unapplied conflict fragment retries once and then uses the existing reload fallback", async () => {
    const runtime = createConflictRecoveryRuntime({refreshResults: [false, false]});
    runtime.context.showDispatcherDnDError({message: "conflict", conflict: true});
    runtime.context.closeDispatcherNotice();

    await runtime.runNextTimer();
    assert.equal(runtime.refreshCalls.length, 1);
    assert.equal(runtime.reloadCount(), 0);
    assert.equal(runtime.timers.length, 1);

    await runtime.runNextTimer();
    assert.equal(runtime.refreshCalls.length, 2);
    assert.equal(runtime.reloadCount(), 1);
    assert.equal(runtime.context.dispatcherConflictRefreshPending, false);
    assert.deepEqual(runtime.wakes, [
        "dispatcher_conflict_fragment_not_applied",
        "dispatcher_conflict_fragment_not_applied",
    ]);
});


test("ordinary dispatcher error never schedules assignment reconciliation", () => {
    const runtime = createConflictRecoveryRuntime();
    runtime.context.showDispatcherDnDError({message: "Обычная ошибка", conflict: false});
    runtime.context.closeDispatcherNotice();

    assert.equal(runtime.dispatcherNoticeMessage.textContent, "Обычная ошибка");
    assert.equal(runtime.timers.length, 0);
    assert.equal(runtime.refreshCalls.length, 0);
});


test("fragment refresh synchronizes shift runtime before replacement and rebind", () => {
    const refreshSource = extractBraceBlock(
        REALTIME_SOURCE,
        "function refreshDispatcherDesktopBoardFromServer(refreshOptions)",
        "Dispatcher fragment refresh"
    );
    const parseIndex = refreshSource.indexOf("AppOperationalFragment.parseRoot");
    const syncIndex = refreshSource.indexOf("options.syncShiftRuntime(freshBoard)");
    const reconcileIndex = refreshSource.indexOf("reconcileDispatcherDesktopBoard(currentBoard, freshBoard)");
    const fallbackIndex = refreshSource.indexOf("currentBoard.replaceWith(freshBoard)");
    const bindIndex = refreshSource.indexOf("options.bindBoardInteractions()");

    assert.ok(parseIndex >= 0);
    assert.ok(syncIndex > parseIndex);
    assert.ok(reconcileIndex > syncIndex);
    assert.ok(fallbackIndex > reconcileIndex, "whole-board replacement is fallback-only");
    assert.ok(bindIndex > fallbackIndex);
    assert.match(
        TEMPLATE_SOURCE,
        /data-dispatcher-shift-open="\{% if dispatcher_header\.active_shift and not deputy_dispatcher_viewer %\}true/
    );
});

test("dispatcher fragment reconciliation is keyed by equipment and complex identity", () => {
    const reconcileSource = extractBraceBlock(
        RECONCILER_SOURCE,
        "function reconcileDispatcherDesktopBoard(currentBoard, freshBoard)",
        "Dispatcher keyed board reconciliation"
    );

    assert.match(reconcileSource, /\.dispatcher-excavators/);
    assert.match(reconcileSource, /\.dispatcher-zone-grid/);
    assert.match(reconcileSource, /\.dispatcher-trucks/);
    assert.match(reconcileSource, /key:\s*"equipmentId"/);
    assert.match(reconcileSource, /key:\s*"zoneId"/);
    assert.doesNotMatch(reconcileSource, /currentBoard\.replaceWith/);
});

test("смена ответственного обновляет имя и права, сохраняя поиск и черновик только для той же смены", () => {
    const window = {};
    vm.runInNewContext(RECONCILER_SOURCE, {window});
    const runtime = window.createDispatcherFragmentReconciler({document: {}});
    function board(owner, action, day, value = "") {
        const parts = {};
        function part(selector, outerHTML) {
            parts[selector] = {outerHTML, replaceWith(node) {
                node.replaceWith = this.replaceWith;
                parts[selector] = node;
            }};
            return parts[selector];
        }
        part(".dispatcher-command-identity", owner);
        part(".dispatcher-command-context", day);
        part(".dispatcher-equipment-search", "31");
        if (action !== null) {
            const slot = part(".dispatcher-shift-slot", action + value);
            slot.draft = value;
            slot.querySelector = selector => {
                if (selector === "form" && action) return {getAttribute: () => action};
                if (selector === "button" && action) return {type: "submit", value: "", dataset: {}};
                return null;
            };
        }
        const topbar = {querySelector: selector => parts[selector] || null};
        const region = {attributes: [], querySelectorAll: () => []};
        return {parts, attributes: [], querySelector: selector => selector === ".dispatcher-topbar" ? topbar : region};
    }
    const live = board("А", "/close/1", "День", "Пересменка");
    const search = live.parts[".dispatcher-equipment-search"];
    runtime.reconcileBoard(live, board("А", "/close/1", "Ночь"));
    assert.equal(live.parts[".dispatcher-command-context"].outerHTML, "Ночь");
    assert.equal(live.parts[".dispatcher-shift-slot"].draft, "Пересменка");
    runtime.reconcileBoard(live, board("Б", "/close/2", "Ночь"));
    assert.equal(live.parts[".dispatcher-command-identity"].outerHTML, "Б");
    assert.equal(live.parts[".dispatcher-shift-slot"].outerHTML, "/close/2");
    assert.equal(live.parts[".dispatcher-equipment-search"], search);
    runtime.reconcileBoard(live, board("Б", "", "Ночь"));
    assert.equal(live.parts[".dispatcher-shift-slot"].outerHTML, "");
    const viewer = board("А", null, "День");
    runtime.reconcileBoard(viewer, board("Б", "/close/2", "Ночь"));
    assert.equal(viewer.parts[".dispatcher-shift-slot"], undefined);
});

test("one changed truck replaces only that keyed tile", () => {
    const helperNames = [
        "function dispatcherNodeMarkup(node)",
        "function dispatcherMarkupFingerprint(markup)",
        "function seedDispatcherServerFingerprint(node)",
        "function seedDispatcherBoardFingerprints(boardNode)",
        "function dispatcherServerMarkupMatches(currentNode, freshNode)",
        "function syncDispatcherNodeAttributes(currentNode, freshNode)",
        "function dispatcherItemKey(node, keyName, index)",
        "function reconcileDispatcherKeyedRegion(currentBoard, freshBoard, definition)",
        "function syncDispatcherShiftHeader(currentTopbar, freshTopbar)",
        "function reconcileDispatcherDesktopBoard(currentBoard, freshBoard)",
    ];
    const helpers = helperNames.map((signature) => (
        extractBraceBlock(RECONCILER_SOURCE, signature, signature)
    )).join("\n");
    function node(markup, dataset = {}) {
        return {
            outerHTML: markup,
            dataset: {...dataset},
            attributes: [],
            replacements: [],
            children: {},
            lists: {},
            hasAttribute() { return false; },
            removeAttribute() {},
            setAttribute() {},
            querySelector(selector) { return this.children[selector] || null; },
            querySelectorAll(selector) { return this.lists[selector] || []; },
            replaceWith(replacement) { this.replacements.push(replacement); },
        };
    }
    const definitions = [
        [".dispatcher-excavators", ".dispatcher-equipment-tile", "equipmentId", "7"],
        [".dispatcher-zone-grid", ".dispatcher-complex-card[data-zone-id]", "zoneId", "2"],
        [".dispatcher-trucks", ".dispatcher-truck-tile[data-equipment-id]", "equipmentId", "15"],
    ];
    const currentBoard = node("board-old");
    const freshBoard = node("board-new");
    currentBoard.children[".dispatcher-topbar"] = node("topbar");
    freshBoard.children[".dispatcher-topbar"] = node("topbar");
    let changedTruck = null;
    definitions.forEach(([regionSelector, itemSelector, keyName, key]) => {
        const currentRegion = node(`${regionSelector}-old`);
        const freshRegion = node(`${regionSelector}-new`);
        const currentItem = node(
            regionSelector === ".dispatcher-trucks" ? "truck-old" : `${regionSelector}-same`,
            {[keyName]: key}
        );
        const freshItem = node(
            regionSelector === ".dispatcher-trucks" ? "truck-new" : `${regionSelector}-same`,
            {[keyName]: key}
        );
        currentRegion.lists[itemSelector] = [currentItem];
        freshRegion.lists[itemSelector] = [freshItem];
        currentBoard.children[regionSelector] = currentRegion;
        freshBoard.children[regionSelector] = freshRegion;
        if (regionSelector === ".dispatcher-trucks") changedTruck = currentItem;
    });
    const context = {Array, Math};
    vm.runInNewContext(helpers, context);

    definitions.forEach(([regionSelector, itemSelector]) => {
        const currentItem = currentBoard.children[regionSelector].lists[itemSelector][0];
        context.seedDispatcherServerFingerprint(currentItem);
        currentItem.outerHTML += "-runtime-mutated";
    });

    const result = context.reconcileDispatcherDesktopBoard(currentBoard, freshBoard);

    assert.equal(result, currentBoard);
    assert.equal(changedTruck.replacements.length, 1);
    assert.equal(currentBoard.replacements.length, 0);
    assert.equal(currentBoard.children[".dispatcher-topbar"].replacements.length, 0);
    assert.equal(
        currentBoard.children[".dispatcher-excavators"].lists[".dispatcher-equipment-tile"][0].replacements.length,
        0,
        "runtime-only DOM mutations must not replace an unchanged excavator tile"
    );
});

test("dispatcher downtime timer formats a live server interval", () => {
    const durationSource = extractBraceBlock(
        RUNTIME_SOURCE,
        "function formatDispatcherDowntimeDuration(totalSeconds)",
        "Dispatcher downtime duration formatter"
    );
    const context = {Math, Number, String};
    vm.runInNewContext(durationSource, context);

    assert.equal(context.formatDispatcherDowntimeDuration(0), "00:00:00");
    assert.equal(context.formatDispatcherDowntimeDuration(3661.9), "01:01:01");
    assert.equal(context.formatDispatcherDowntimeDuration(360005), "100:00:05");
});

test("dispatcher downtime close is explicit, direct and never queued offline", () => {
    const closeSource = extractBraceBlock(
        RUNTIME_SOURCE,
        "function closeDetailDowntime()",
        "Dispatcher downtime close"
    );
    const confirmSource = extractBraceBlock(
        RUNTIME_SOURCE,
        "function requestDetailDowntimeClose()",
        "Dispatcher downtime confirmation"
    );

    assert.match(closeSource, /fetch\(url/);
    assert.match(closeSource, /state_version/);
    assert.doesNotMatch(closeSource, /dispatcherPost|enqueueDispatcherSyncRequest/);
    assert.match(confirmSource, /openAppConfirmDialog/);
    assert.match(confirmSource, /будет зафиксирована в отчёте/);
    assert.match(TEMPLATE_SOURCE, /data-gd-detail-downtime-close/);
    assert.match(TEMPLATE_SOURCE, /data-dispatcher-downtime-close-url-template/);
});

test("завершение простоя не затрагивает другую карточку при смене техники", async () => {
    const source = ["closeDetailDowntime", "requestDetailDowntimeClose"].map(name =>
        extractBraceBlock(RUNTIME_SOURCE, "function " + name + "()", name)).join("\n");
    let confirm, finish, timer, closed = 0, posts = 0;
    const ctx = {
        detailLayer: {dataset: {gdDowntimeEventId: "4", gdRequestedVersion: "1"}},
        equipmentCards: {}, detailRequestToken: 1, detailDowntimeTimer: null,
        detailDowntimeClose: {}, detailDowntimeResult: {},
        dispatcherDowntimeCloseUrl: () => "/4/close/", getCsrfToken: () => "",
        closeEquipmentCard: () => closed++,
        fetch: () => { posts++; return new Promise(resolve => { finish = resolve; }); },
        window: {
            openAppConfirmDialog: (_, callback) => { confirm = callback; },
            setTimeout: callback => { timer = callback; },
        },
    };
    vm.runInNewContext(source, ctx);
    ctx.requestDetailDowntimeClose();
    ctx.detailRequestToken++;
    confirm();
    assert.equal(posts, 0);
    ctx.closeDetailDowntime();
    ctx.detailRequestToken++;
    ctx.detailDowntimeClose = {disabled: false, textContent: "Завершить простой"};
    finish({ok: true, json: async () => ({ok: true})});
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(ctx.detailDowntimeClose.textContent, "Завершить простой");
    assert.equal(timer, undefined);
    ctx.closeDetailDowntime();
    finish({ok: true, json: async () => ({ok: true})});
    await new Promise(resolve => setImmediate(resolve));
    ctx.detailRequestToken++;
    timer();
    assert.equal(closed, 0);
});
