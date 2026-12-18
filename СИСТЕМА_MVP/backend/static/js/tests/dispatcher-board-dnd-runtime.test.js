"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");


const DND_SOURCE = fs.readFileSync(
    path.resolve(__dirname, "..", "dispatcher-board-dnd-v1.js"),
    "utf8"
);


class ClassListStub {
    constructor(classNames = []) {
        this.values = new Set(classNames);
    }

    add(...classNames) {
        classNames.forEach((className) => this.values.add(className));
    }

    remove(...classNames) {
        classNames.forEach((className) => this.values.delete(className));
    }

    contains(className) {
        return this.values.has(className);
    }

    toggle(className, enabled) {
        if (enabled) this.add(className);
        else this.remove(className);
    }
}


class ElementStub {
    constructor({dataset = {}, classNames = []} = {}) {
        this.dataset = {...dataset};
        this.classList = new ClassListStub(classNames);
        this.listeners = new Map();
        this.selectorOne = new Map();
        this.selectorAll = new Map();
        this.parentNode = null;
        this.removed = false;
        this.className = "";
    }

    addEventListener(type, listener) {
        const listeners = this.listeners.get(type) || [];
        listeners.push(listener);
        this.listeners.set(type, listeners);
    }

    listenerCount(type) {
        return (this.listeners.get(type) || []).length;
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

    querySelector(selector) {
        return this.selectorOne.get(selector) || null;
    }

    querySelectorAll(selector) {
        return this.selectorAll.get(selector) || [];
    }

    setOne(selector, value) {
        this.selectorOne.set(selector, value);
        return this;
    }

    setAll(selector, values) {
        this.selectorAll.set(selector, values);
        return this;
    }

    cloneNode() {
        return new ElementStub();
    }

    remove() {
        this.removed = true;
    }
}


class DocumentStub {
    constructor() {
        this.selectorAll = new Map();
        this.nodes = [];
        this.body = {
            appended: [],
            appendChild: (node) => {
                node.parentNode = this.body;
                this.body.appended.push(node);
            },
        };
    }

    setAll(selector, nodes) {
        this.selectorAll.set(selector, nodes);
        nodes.forEach((node) => {
            if (!this.nodes.includes(node)) this.nodes.push(node);
        });
    }

    createElement() {
        const node = new ElementStub();
        node.style = {};
        node.setAttribute = (name, value) => { node[name] = value; };
        return node;
    }

    querySelectorAll(selector) {
        if (selector === ".dispatcher-drop-target") {
            return this.nodes.filter((node) => node.classList.contains("dispatcher-drop-target"));
        }
        return this.selectorAll.get(selector) || [];
    }
}


function dataTransfer() {
    const values = new Map();
    return {
        effectAllowed: "",
        dragImage: null,
        setData(key, value) {
            values.set(key, value);
        },
        setDragImage(node, x, y) {
            this.dragImage = {node, x, y};
        },
        getData(key) {
            return values.get(key);
        },
    };
}


async function flush() {
    await Promise.resolve();
    await new Promise((resolve) => setImmediate(resolve));
    await Promise.resolve();
}


function plain(value) {
    return JSON.parse(JSON.stringify(value));
}


function createHarness({shiftOpen = true, postResult = {}, autoConfirm = true} = {}) {
    const documentStub = new DocumentStub();
    const board = new ElementStub();
    const posts = [];
    const truckActions = [];
    const structuralCalls = [];
    const confirmations = [];
    const errors = [];
    const order = [];
    const context = {
        Promise,
        document: documentStub,
        window: {},
    };
    vm.runInNewContext(DND_SOURCE, context, {
        filename: "dispatcher-board-dnd-v1.js",
    });
    const dnd = context.window.createDispatcherBoardDnD({
        document: documentStub,
        post(url, payload, options) {
            posts.push({url, payload, options});
            if (postResult instanceof Error) return Promise.reject(postResult);
            return Promise.resolve(postResult);
        },
        moveExcavatorUrl: "/dispatcher/excavator/move/",
        assignTruckUrl: "/dispatcher/assign-truck/",
        getShiftOpen() {
            return shiftOpen;
        },
        getBoard() {
            return board;
        },
        getAssignmentStateId(tile) {
            return tile.dataset.haulAssignmentStateId || "0";
        },
        collectComplexAssignmentStates(card) {
            const states = {};
            card.querySelectorAll("[data-complex-truck='true']").forEach((truck) => {
                states[truck.dataset.equipmentId] = truck.dataset.haulAssignmentStateId || "0";
            });
            return states;
        },
        applyHaulAssignmentStates(response, card) {
            order.push("apply");
            const states = response.assignment_state_ids || {};
            card.querySelectorAll("[data-complex-truck='true']").forEach((truck) => {
                if (Object.prototype.hasOwnProperty.call(states, truck.dataset.equipmentId)) {
                    truck.dataset.haulAssignmentStateId = String(states[truck.dataset.equipmentId]);
                }
            });
        },
        applyDesktopTruckAction(response, action) {
            truckActions.push({response, action});
            return response;
        },
        refreshDesktopBoardAfterStructuralAction(response, fallback) {
            structuralCalls.push(response);
            if (typeof fallback === "function") fallback();
            return Promise.resolve(response);
        },
        activateDesktopComplexFromExcavatorTile(tile, zone) {
            order.push("activate:" + tile.dataset.equipmentId + ":" + (zone.dataset.zoneId || ""));
        },
        moveDesktopComplexToExcavatorGarage(card) {
            const trucks = card.querySelectorAll("[data-complex-truck='true']");
            order.push("move:" + card.dataset.equipmentId + ":" + trucks[0].dataset.haulAssignmentStateId);
        },
        handleStructuralError(error) {
            errors.push("structural:" + error.message);
        },
        showError(error) {
            errors.push("normal:" + error.message);
        },
        confirmDanger(options) {
            confirmations.push(options);
            if (autoConfirm) options.action();
        },
    });
    return {
        dnd,
        window: context.window,
        documentStub,
        board,
        posts,
        truckActions,
        structuralCalls,
        confirmations,
        errors,
        order,
    };
}


function bind(harness, {drags = [], complexDrops = [], excavatorGarageDrops = [], truckGarageDrops = []}) {
    harness.documentStub.setAll("[data-dispatcher-drag]", drags);
    harness.documentStub.setAll("[data-dispatcher-drop='complex']", complexDrops);
    harness.documentStub.setAll("[data-dispatcher-drop='excavator-garage']", excavatorGarageDrops);
    harness.documentStub.setAll("[data-dispatcher-drop='truck-garage']", truckGarageDrops);
    harness.dnd.bind();
}

test("палец двигает саму карточку за точку захвата при зуме, назначение происходит по месту отпускания", async () => {
    const harness = createHarness();
    const truck = new ElementStub({dataset: {dispatcherDrag: "truck", equipmentId: "31", equipmentName: "31"}});
    const canvas = {style: {getPropertyValue: name => name === "--dispatcher-canvas-scale" ? "0.4" : ""}};
    truck.closest = selector => {
        if (selector === "[data-dispatcher-canvas]") return canvas;
        return selector === "[data-dispatcher-phone-layout]" || selector === "[data-dispatcher-drag]" ? truck : null;
    };
    truck.style = {
        setProperty(name, value) { this[name] = value; },
        removeProperty(name) { delete this[name]; },
    };
    truck.getBoundingClientRect = () => truck.classList.contains("dispatcher-touch-lift")
        ? {left: 4, top: 2} : {left: 110, top: 90, width: 40, height: 28};
    let slot;
    truck.before = node => { slot = node; };
    truck.isConnected = true;
    const targets = ["5", "7"].map(equipmentId => {
        const tile = new ElementStub({dataset: {dispatcherDrop: "complex", equipmentId}});
        tile.closest = () => tile;
        tile.contains = () => false;
        return tile;
    });
    harness.documentStub.elementFromPoint = x => targets[x < 300 ? 0 : 1];
    let hold, frame;
    Object.assign(harness.window, {
        visualViewport: {scale: 2, offsetLeft: 80, offsetTop: 24, width: 422, height: 195},
        getComputedStyle() { return {gridArea: "auto", order: "0"}; },
        setTimeout(callback) { hold = callback; return 1; },
        clearTimeout() { hold = null; },
        requestAnimationFrame(callback) { frame = callback; return 1; },
        cancelAnimationFrame() { frame = null; },
    });
    bind(harness, {drags: [truck], complexDrops: targets});
    function touch(type, x, y = 110) {
        const point = {identifier: 1, clientX: x, clientY: y};
        const touches = type === "touchend" || type === "touchcancel" ? [] : [point];
        truck.dispatch(type, {target: truck, touches, changedTouches: [point]});
    }
    touch("touchstart", 120);
    assert.equal(truck.classList.contains("dispatcher-touch-pending"), true);
    touch("touchend", 120);
    assert.equal(truck.classList.contains("dispatcher-touch-pending"), false);
    assert.equal(slot, undefined);
    touch("touchstart", 120);
    hold();
    touch("touchend", 120);
    assert.equal(harness.posts.length, 0);
    touch("touchstart", 120);
    hold();
    assert.equal(slot.className, "dispatcher-touch-slot");
    assert.equal(truck.style["--drag-width"], "100px");
    assert.equal(truck.style["--drag-height"], "70px");
    assert.equal(truck.style.translate, "265px 220px");
    touch("touchmove", 180);
    frame();
    assert.equal(targets[0].classList.contains("dispatcher-drop-target"), true);
    assert.equal(truck.style.translate, "415px 220px");
    touch("touchmove", 230, 94);
    frame();
    assert.equal(truck.style.translate, "540px 180px");
    assert.equal(harness.documentStub.body.appended.length, 0);
    touch("touchmove", 250);
    touch("touchend", 320);
    await flush();
    assert.equal(frame, null);
    assert.equal(slot.removed, true);
    assert.equal(truck.style.translate, undefined);
    assert.equal(targets[0].classList.contains("dispatcher-drop-target"), false);
    assert.equal(harness.posts.length, 1);
    assert.equal(harness.posts[0].payload.excavator_id, "7");
    touch("touchstart", 120);
    hold();
    touch("touchmove", 240);
    touch("touchcancel", 120);
    assert.equal(frame, null);
    assert.equal(slot.removed, true);
    assert.equal(truck.style.translate, undefined);
    assert.equal(truck.classList.contains("dispatcher-touch-lift"), false);
    assert.equal(harness.posts.length, 1);
});


test("rebind не дублирует обработчик и самосвал назначается одним точным POST", async () => {
    const truck = new ElementStub({
        dataset: {dispatcherDrag: "truck", equipmentId: "10", equipmentName: "10", haulAssignmentStateId: "41"},
    });
    const complex = new ElementStub({
        dataset: {dispatcherDrop: "complex", equipmentId: "3", zoneId: "K-3"},
    });
    const harness = createHarness({postResult: {assignment_state_id: 77}});

    bind(harness, {drags: [truck], complexDrops: [complex]});
    bind(harness, {drags: [truck], complexDrops: [complex]});
    truck.dispatch("dragstart", {dataTransfer: dataTransfer()});
    complex.dispatch("drop");
    await flush();

    assert.equal(truck.listenerCount("dragstart"), 1);
    assert.equal(complex.listenerCount("drop"), 1);
    assert.equal(harness.posts.length, 1);
    assert.equal(harness.posts[0].url, "/dispatcher/assign-truck/");
    assert.deepEqual(plain(harness.posts[0].payload), {
        action: "assign",
        truck_id: "10",
        excavator_id: "3",
        expected_assignment_state_id: "41",
    });
    assert.equal(harness.truckActions.length, 1);
    assert.equal(harness.truckActions[0].action.type, "assign");
    assert.equal(harness.truckActions[0].action.truckTile, truck);
});


test("отпечаток передаёт обе версии и обновляет обе плитки только с сервера", async () => {
    const tile = new ElementStub({dataset: {
        dispatcherDrag: "bucket-home", complexTruck: "true", bucketTruckId: "54",
        haulAssignmentStateId: "71", freeBucketId: "81",
    }});
    const target = new ElementStub({dataset: {dispatcherDrop: "complex", equipmentId: "8"}});
    const harness = createHarness({postResult: {ok: true}});
    bind(harness, {drags: [tile], complexDrops: [target]});
    tile.dispatch("dragstart", {dataTransfer: dataTransfer()});
    target.dispatch("drop");
    await flush();
    assert.deepEqual(plain(harness.posts), [{
        url: "/dispatcher/assign-truck/",
        payload: {action: "assign_from_bucket", truck_id: "54", excavator_id: "8",
            expected_assignment_state_id: "71", expected_free_bucket_id: "81"},
        options: {queueOnNetworkFailure: false},
    }]);
    assert.equal(harness.structuralCalls.length, 1);
    assert.equal(harness.truckActions.length, 0);
    target.dataset.loadingSettingsBlocked = "true";
    assert.equal(harness.dnd.placeTile(tile, target), false);
    assert.equal(harness.dnd.placeTile(tile, new ElementStub({dataset: {dispatcherDrop: "truck-garage"}})), false);
    assert.equal(harness.posts.length, 1);
});

test("самосвал из комплекса возвращается в гараж с текущим токеном", async () => {
    const truck = new ElementStub({
        dataset: {
            dispatcherDrag: "truck",
            complexTruck: "true",
            equipmentId: "11",
            equipmentName: "11",
            haulAssignmentStateId: "53",
        },
    });
    const source = new ElementStub({dataset: {truckTransferStates: '{"11":53,"12":52}'}});
    truck.closest = (selector) => {
        assert.equal(selector, "[data-dispatcher-drop='complex']");
        return source;
    };
    const garage = new ElementStub({dataset: {dispatcherDrop: "truck-garage"}});
    const harness = createHarness({postResult: {assignment_state_id: 54}});

    bind(harness, {drags: [truck], truckGarageDrops: [garage]});
    harness.board.classList.add("is-truck-garage-empty");
    truck.dispatch("dragstart", {dataTransfer: dataTransfer()});
    assert.equal(harness.board.classList.contains("is-truck-dragging"), true);
    garage.contains = child => child === truck;
    garage.dispatch("dragenter");
    garage.dispatch("dragleave", {relatedTarget: truck});
    assert.equal(garage.classList.contains("dispatcher-drop-target"), true);
    garage.dispatch("drop");
    truck.dispatch("dragend");
    assert.equal(harness.board.classList.contains("is-truck-dragging"), false);
    await flush();

    assert.equal(harness.confirmations.length, 0);
    assert.equal(harness.posts.length, 1);
    assert.deepEqual(plain(harness.posts[0].payload), {
        action: "release",
        truck_id: "11",
        expected_assignment_state_id: "53",
    });
    assert.equal(harness.truckActions[0].action.type, "release");
    assert.equal(harness.truckActions[0].action.truckTile, truck);
    assert.deepEqual(JSON.parse(source.dataset.truckTransferStates), {"12": 52});
});


test("занятый комплекс, его самосвал и зазор принимают экскаватор в одну и ту же свободную ячейку", async () => {
    for (const over of ["complex", "truck", "gap"]) {
        const harness = createHarness({postResult: {ok: true}});
        const excavator = new ElementStub({dataset: {dispatcherDrag: "excavator", equipmentId: "8"}});
        const active = new ElementStub({dataset: {
            dispatcherDrag: "complex", dispatcherDrop: "complex", complexSlot: "0", equipmentId: "5",
            loadingSettingsBlocked: "true", truckTransferStates: '{"17":41}',
        }});
        const truck = new ElementStub({dataset: {dispatcherDrag: "truck", equipmentId: "17", complexTruck: "true"}});
        const first = new ElementStub({
            classNames: ["status-empty"], dataset: {dispatcherDrop: "complex", complexSlot: "1", zoneId: "empty-2"},
        });
        const grid = new ElementStub({dataset: {complexSlots: ""}}).setOne(".status-empty[data-complex-slot]", first);
        active.parentNode = first.parentNode = grid;
        truck.parentNode = active;
        harness.documentStub.setAll("[data-complex-slots]", [grid]);
        bind(harness, {drags: [excavator], complexDrops: [active, first]});
        harness.dnd.bind();
        assert.equal(grid.listenerCount("drop"), 1);
        const hit = {complex: active, truck, gap: grid}[over];
        const owner = hit === grid ? grid : active;
        excavator.dispatch("dragstart", {dataTransfer: dataTransfer()});
        assert.ok(owner.dispatch("dragover", {target: hit}).defaultPrevented);
        assert.ok(first.classList.contains("dispatcher-drop-target"));
        assert.ok(!active.classList.contains("dispatcher-drop-target"));
        owner.dispatch("drop", {target: hit});
        if (owner !== grid) assert.equal(grid.dispatch("drop", {target: hit}).defaultPrevented, false);
        excavator.dispatch("dragend");
        assert.ok(first.classList.contains("is-placing-excavator"));
        assert.ok(!active.classList.contains("is-placing-excavator"));
        assert.equal(harness.dnd.placeTile(excavator, grid), false);
        await flush();
        assert.equal(harness.posts.length, 1);
        assert.deepEqual(plain(harness.posts[0].payload), {excavator_id: "8", zone: "active", expected_zone: "inactive"});
        assert.equal(harness.confirmations.length, 0);
        assert.deepEqual(harness.order, ["activate:8:empty-2"]);
        assert.equal(active.dataset.truckTransferStates, '{"17":41}');
        assert.equal(active.dataset.equipmentId, "5");
        assert.equal(harness.dnd.placeTile(truck, grid), false);
        assert.equal(harness.dnd.placeTile(active, grid), false);
    }
});

test("свободная ячейка принимает только экскаватор из гаража и ждёт подтверждения", async () => {
    const slot = new ElementStub({
        classNames: ["status-empty"],
        dataset: {dispatcherDrop: "complex", complexSlot: "11", zoneId: "empty-12"},
    });
    const active = new ElementStub({dataset: {
        dispatcherDrop: "complex", dispatcherDrag: "complex", equipmentId: "5", complexSlot: "0", truckTransferStates: '{"1":2}',
    }});
    const excavator = new ElementStub({dataset: {dispatcherDrag: "excavator", equipmentId: "8"}});
    const truck = new ElementStub({dataset: {dispatcherDrag: "truck", equipmentId: "31"}});
    for (const postResult of [new Error("conflict"), {ok: true}]) {
        const harness = createHarness({postResult});
        assert.equal(harness.dnd.placeTile(truck, slot), false);
        assert.equal(harness.dnd.placeTile(active, slot), false);
        assert.equal(harness.dnd.placeTile(excavator, slot), true);
        const other = new ElementStub({dataset: {dispatcherDrag: "excavator", equipmentId: "9"}});
        assert.equal(harness.dnd.placeTile(other, slot), false);
        assert.equal(harness.dnd.placeTile(excavator, slot), false);
        assert.equal(harness.posts.length, 1);
        assert.equal(harness.structuralCalls.length, 0);
        await flush();
        assert.ok(!slot.classList.contains("is-placing-excavator"));
        assert.ok(!excavator.classList.contains("is-placing-excavator"));
        assert.equal(harness.structuralCalls.length, postResult.ok ? 1 : 0);
    }
});

test("перенос на двенадцатый плюс подсвечивает и заполняет свободное одиннадцатое место", async () => {
    const harness = createHarness({postResult: {ok: true}});
    const tile = new ElementStub({dataset: {dispatcherDrag: "excavator", equipmentId: "8"}});
    const makeSlot = (number) => new ElementStub({
        classNames: ["status-empty"],
        dataset: {dispatcherDrop: "complex", complexSlot: String(number - 1), zoneId: "empty-" + number},
    });
    const first = makeSlot(11);
    const last = makeSlot(12);
    const grid = new ElementStub({dataset: {complexSlots: ""}}).setOne(".status-empty[data-complex-slot]", first);
    first.parentNode = last.parentNode = grid;
    bind(harness, {drags: [tile], complexDrops: [first, last]});
    tile.dispatch("dragstart", {dataTransfer: dataTransfer()});
    assert.ok(last.dispatch("dragover").defaultPrevented);
    assert.ok(first.classList.contains("dispatcher-drop-target"));
    assert.ok(!last.classList.contains("dispatcher-drop-target"));
    last.dispatch("dragleave");
    assert.ok(!first.classList.contains("dispatcher-drop-target"));
    last.dispatch("dragover");
    last.dispatch("drop");
    assert.ok(!first.classList.contains("dispatcher-drop-target"));
    assert.ok(first.classList.contains("is-placing-excavator"));
    assert.ok(!last.classList.contains("is-placing-excavator"));
    await flush();
    assert.deepEqual(harness.order, ["activate:8:empty-11"]);
    assert.equal(harness.posts.length, 1);
});

test("дополнительный ряд доступен при переносе и убирается после отмены и отказа сервера", async () => {
    const harness = createHarness({postResult: new Error("conflict")});
    const excavator = new ElementStub({dataset: {dispatcherDrag: "excavator", equipmentId: "8"}});
    const slot = new ElementStub({
        classNames: ["status-empty", "is-next-row"],
        dataset: {dispatcherDrop: "complex", complexSlot: "14"},
    });
    const grid = new ElementStub();
    grid.clientHeight = 950;
    grid.scrollHeight = 1176;
    grid.getBoundingClientRect = () => ({top: 0, bottom: 950});
    grid.setOne(".status-empty[data-complex-slot]", slot);
    slot.offsetHeight = 228;
    slot.getBoundingClientRect = () => ({top: 948, bottom: 1176});
    let revealed = 0;
    slot.scrollIntoView = () => { revealed++; };
    harness.board.setOne("[data-complex-slots]", grid);
    bind(harness, {drags: [excavator], complexDrops: [slot]});
    excavator.dispatch("dragstart", {dataTransfer: dataTransfer()});
    assert.equal(revealed, 1);
    assert.ok(harness.board.classList.contains("is-excavator-dragging"));
    excavator.dispatch("dragend");
    assert.ok(!harness.board.classList.contains("is-excavator-dragging"));
    assert.equal(harness.posts.length, 0);
    excavator.dispatch("dragstart", {dataTransfer: dataTransfer()});
    slot.dispatch("drop");
    excavator.dispatch("dragend");
    assert.ok(slot.classList.contains("is-placing-excavator"));
    await flush();
    assert.ok(!slot.classList.contains("is-placing-excavator"));
    assert.deepEqual(harness.errors, ["structural:conflict"]);
});

test("экскаватор из гаража активируется структурной командой без offline queue", async () => {
    const excavator = new ElementStub({
        dataset: {dispatcherDrag: "excavator", equipmentId: "8", equipmentName: "8"},
    });
    const complex = new ElementStub({
        dataset: {dispatcherDrop: "complex", zoneId: "K-4"},
    });
    const harness = createHarness({postResult: {ok: true}});

    bind(harness, {drags: [excavator], complexDrops: [complex]});
    excavator.dispatch("dragstart", {dataTransfer: dataTransfer()});
    complex.dispatch("drop");
    await flush();

    assert.equal(harness.posts.length, 1);
    assert.equal(harness.posts[0].url, "/dispatcher/excavator/move/");
    assert.deepEqual(plain(harness.posts[0].payload), {
        excavator_id: "8",
        zone: "active",
        expected_zone: "inactive",
    });
    assert.deepEqual(plain(harness.posts[0].options), {queueOnNetworkFailure: false});
    assert.equal(harness.structuralCalls.length, 1);
    assert.deepEqual(harness.order, ["activate:8:K-4"]);
});


test("расформирование показывает штатные назначения и не предупреждает о сроке для пустого комплекса", () => {
    const garage = new ElementStub({dataset: {dispatcherDrop: "excavator-garage"}});
    for (const [count, trucks] of [[0, ""], [1, "1 самосвал"], [2, "2 самосвала"], [5, "5 самосвалов"], [11, "11 самосвалов"]]) {
        const states = Object.fromEntries(Array.from({length: count}, (_, i) => [i + 1, String(100 + i)]));
        const complex = new ElementStub({
            dataset: {
                dispatcherDrag: "complex", equipmentId: "40", equipmentName: "ОРС-40",
                truckTransferStates: JSON.stringify(states),
            },
        });
        const harness = createHarness({autoConfirm: false});
        assert.equal(harness.dnd.placeTile(complex, garage), true);
        const [confirmation] = harness.confirmations;
        assert.equal(confirmation.disband.excavator, "ОРС-40");
        assert.equal(confirmation.disband.trucks, trucks);
        assert.equal(confirmation.disband.timing.includes("до 5 минут"), count > 0);
        if (!count) assert.doesNotMatch(confirmation.message, /самосвал|минут|0 шт/i);
        assert.equal(harness.posts.length, 0);
    }
});


test("расформирование требует подтверждения и обновляет токены до local fallback", async () => {
    const truck = new ElementStub({
        dataset: {complexTruck: "true", equipmentId: "17", haulAssignmentStateId: "41"},
    });
    const complex = new ElementStub({
        dataset: {dispatcherDrag: "complex", equipmentId: "3", equipmentName: "3"},
    }).setAll("[data-complex-truck='true']", [truck]);
    const garage = new ElementStub({dataset: {dispatcherDrop: "excavator-garage"}});
    const harness = createHarness({
        autoConfirm: false,
        postResult: {assignment_state_ids: {17: 99}},
    });

    bind(harness, {drags: [complex], excavatorGarageDrops: [garage]});
    complex.dispatch("dragstart", {dataTransfer: dataTransfer()});
    garage.dispatch("drop");

    assert.equal(harness.confirmations.length, 1);
    assert.equal(harness.posts.length, 0, "без подтверждения опасная команда не уходит");
    assert.equal(harness.confirmations[0].disband.trucks, "1 самосвал");

    harness.confirmations[0].action();
    await flush();

    assert.equal(harness.posts.length, 1);
    assert.deepEqual(plain(harness.posts[0].payload), {
        excavator_id: "3",
        zone: "inactive",
        expected_zone: "active",
        expected_assignment_states: {17: "41"},
    });
    assert.deepEqual(plain(harness.posts[0].options), {queueOnNetworkFailure: false});
    assert.deepEqual(harness.order, ["apply", "move:3:99"]);
});


test("снятие всего комплекса требует подтверждения и отправляет release_complex", async () => {
    const truck = new ElementStub({
        dataset: {complexTruck: "true", equipmentId: "19", haulAssignmentStateId: "60"},
    });
    const complex = new ElementStub({
        dataset: {dispatcherDrag: "complex", equipmentId: "5", equipmentName: "5"},
    }).setAll("[data-complex-truck='true']", [truck]);
    const garage = new ElementStub({dataset: {dispatcherDrop: "truck-garage"}});
    const harness = createHarness({autoConfirm: false, postResult: {assignment_state_ids: {19: 61}}});

    bind(harness, {drags: [complex], truckGarageDrops: [garage]});
    complex.dataset.truckTransferStates = "{}";
    assert.equal(harness.dnd.placeTile(complex, garage), false);
    complex.dataset.truckTransferStates = '{"19":"60"}';
    complex.dataset.dispatcherDrop = "complex";
    complex.contains = node => node === truck;
    truck.dataset.dispatcherDrag = "truck";
    assert.equal(harness.dnd.placeTile(truck, complex), false);
    complex.dispatch("dragstart", {dataTransfer: dataTransfer()});
    garage.dispatch("drop");
    assert.equal(harness.posts.length, 0);
    assert.equal(harness.confirmations.length, 1);
    assert.equal(harness.confirmations[0].disband, undefined);
    complex.dataset.truckTransferStates = '{"19":"70","20":"71"}';
    truck.dataset.haulAssignmentStateId = "70";

    harness.confirmations[0].action();
    await flush();

    assert.deepEqual(plain(harness.posts[0].payload), {
        action: "release_complex",
        excavator_id: "5",
        expected_assignment_states: {19: "60"},
    });
    assert.deepEqual(plain(harness.posts[0].options), {queueOnNetworkFailure: false});
    assert.equal(harness.truckActions[0].action.type, "release_complex");
    assert.equal(harness.truckActions[0].action.complexCard, complex);
});


test("drag-session чистит ghost и подсветку, а закрытая смена не начинает действие", () => {
    const progress = new ElementStub();
    const complex = new ElementStub({
        dataset: {dispatcherDrag: "complex", equipmentId: "3", equipmentName: "3"},
    }).setOne(".equipment-progress-complex", progress);
    const garage = new ElementStub({dataset: {dispatcherDrop: "excavator-garage"}});
    const harness = createHarness();

    bind(harness, {drags: [complex], excavatorGarageDrops: [garage]});
    const transfer = dataTransfer();
    complex.dispatch("dragstart", {dataTransfer: transfer});
    garage.dispatch("dragover");

    assert.equal(complex.classList.contains("dispatcher-dragging"), true);
    assert.equal(harness.board.classList.contains("is-complex-dragging"), true);
    assert.equal(garage.classList.contains("dispatcher-drop-target"), true);
    assert.equal(harness.documentStub.body.appended.length, 1);
    assert.ok(transfer.dragImage);

    complex.dispatch("dragend");
    assert.equal(complex.classList.contains("dispatcher-dragging"), false);
    assert.equal(harness.board.classList.contains("is-complex-dragging"), false);
    assert.equal(garage.classList.contains("dispatcher-drop-target"), false);
    assert.equal(harness.documentStub.body.appended[0].removed, true);

    const closedTruck = new ElementStub({
        dataset: {dispatcherDrag: "truck", equipmentId: "10", equipmentName: "10"},
    });
    const closedHarness = createHarness({shiftOpen: false});
    bind(closedHarness, {drags: [closedTruck]});
    const start = closedTruck.dispatch("dragstart", {dataTransfer: dataTransfer()});
    assert.equal(start.defaultPrevented, true);
    assert.equal(closedHarness.posts.length, 0);
});


test("сброс после замены fragment не даёт старой плитке выполнить drop", () => {
    const staleTruck = new ElementStub({
        dataset: {dispatcherDrag: "truck", equipmentId: "10", equipmentName: "10", haulAssignmentStateId: "41"},
    });
    const staleComplex = new ElementStub({
        dataset: {dispatcherDrop: "complex", equipmentId: "3"},
    });
    const freshTruck = new ElementStub({
        dataset: {dispatcherDrag: "truck", equipmentId: "11", equipmentName: "11", haulAssignmentStateId: "42"},
    });
    const freshComplex = new ElementStub({
        dataset: {dispatcherDrop: "complex", equipmentId: "4"},
    });
    const harness = createHarness();

    bind(harness, {drags: [staleTruck], complexDrops: [staleComplex]});
    staleTruck.dispatch("dragstart", {dataTransfer: dataTransfer()});
    harness.dnd.resetSession();

    bind(harness, {drags: [freshTruck], complexDrops: [freshComplex]});
    freshComplex.dispatch("drop");
    assert.equal(harness.posts.length, 0);

    freshTruck.dispatch("dragstart", {dataTransfer: dataTransfer()});
    freshComplex.dispatch("drop");
    assert.equal(harness.posts.length, 1);
    assert.deepEqual(plain(harness.posts[0].payload), {
        action: "assign",
        truck_id: "11",
        excavator_id: "4",
        expected_assignment_state_id: "42",
    });
});


test("ошибка POST останавливает local action и проходит через верный recovery callback", async () => {
    const truck = new ElementStub({
        dataset: {dispatcherDrag: "truck", equipmentId: "10", equipmentName: "10", haulAssignmentStateId: "41"},
    });
    const complex = new ElementStub({
        dataset: {dispatcherDrop: "complex", equipmentId: "3"},
    });
    const harness = createHarness({postResult: new Error("offline")});

    bind(harness, {drags: [truck], complexDrops: [complex]});
    truck.dispatch("dragstart", {dataTransfer: dataTransfer()});
    complex.dispatch("drop");
    await flush();

    assert.deepEqual(harness.errors, ["normal:offline"]);
    assert.equal(harness.truckActions.length, 0);
});
