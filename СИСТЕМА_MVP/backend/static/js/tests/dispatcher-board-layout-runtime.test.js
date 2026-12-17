"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const LAYOUT_SOURCE = fs.readFileSync(
    path.resolve(__dirname, "..", "dispatcher-board-layout-v1.js"),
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

    toggle(className, force) {
        const enabled = force === undefined ? !this.values.has(className) : Boolean(force);
        if (enabled) this.values.add(className);
        else this.values.delete(className);
        return enabled;
    }
}

class StyleStub {
    constructor() {
        this.values = new Map();
    }

    setProperty(name, value) {
        this.values.set(name, value);
    }

    getPropertyValue(name) {
        return this.values.get(name) || "";
    }
}

function dataKey(attributeName) {
    return String(attributeName).replace(/^data-/, "").replace(/-([a-z])/g, (_, letter) => letter.toUpperCase());
}

function nodeMatches(node, selector) {
    if (!node) return false;
    if (selector.includes(":not(.is-assigned)") && node.classList.contains("is-assigned")) return false;
    if (selector.includes(":not(.is-placeholder)") && node.classList.contains("is-placeholder")) return false;
    const plainSelector = selector.replace(/:not\([^)]*\)/g, "");
    if (plainSelector.startsWith(".")) {
        const classes = plainSelector.split(".").filter(Boolean);
        return classes.every((className) => node.classList.contains(className));
    }
    const attributes = [...plainSelector.matchAll(/\[data-([\w-]+)(?:=(?:"([^"]*)"|'([^']*)'))?\]/g)];
    if (!attributes.length) return false;
    return attributes.every((match) => {
        const expected = match[2] ?? match[3];
        const value = node.dataset[dataKey(match[1])];
        return expected === undefined ? value !== undefined : value === expected;
    });
}

class ElementStub extends EventTarget {
    constructor({dataset = {}, classNames = [], textContent = ""} = {}) {
        super();
        this.dataset = {...dataset};
        this.classList = new ClassListStub(classNames);
        this.style = new StyleStub();
        this.children = [];
        this.parentNode = null;
        this.removed = false;
        this.textContent = textContent;
        this.innerHTML = "";
    }

    get className() {
        return [...this.classList.values].join(" ");
    }

    set className(value) {
        this.classList = new ClassListStub(String(value || "").split(/\s+/).filter(Boolean));
    }

    setAttribute(name, value) {
        if (name.startsWith("data-")) this.dataset[dataKey(name)] = String(value);
    }

    appendChild(node) {
        if (node.parentNode) node.parentNode.removeChild(node);
        node.parentNode = this;
        this.children.push(node);
        return node;
    }

    insertBefore(node, referenceNode) {
        if (node.parentNode) node.parentNode.removeChild(node);
        node.parentNode = this;
        const index = this.children.indexOf(referenceNode);
        if (index === -1) this.children.push(node);
        else this.children.splice(index, 0, node);
        return node;
    }

    removeChild(node) {
        const index = this.children.indexOf(node);
        if (index !== -1) this.children.splice(index, 1);
        node.parentNode = null;
    }

    remove() {
        if (this.parentNode) this.parentNode.removeChild(this);
        this.removed = true;
    }

    querySelector(selector) {
        return this.querySelectorAll(selector)[0] || null;
    }

    querySelectorAll(selector) {
        const result = [];
        const visit = (node) => {
            node.children.forEach((child) => {
                if (!child.removed && nodeMatches(child, selector)) result.push(child);
                visit(child);
            });
        };
        visit(this);
        return result;
    }
}

class DocumentStub extends EventTarget {
    constructor() {
        super();
        this.activeRoot = null;
    }

    setActiveRoot(node) {
        this.activeRoot = node;
    }

    createElement() {
        return new ElementStub();
    }

    querySelector(selector) {
        return this.querySelectorAll(selector)[0] || null;
    }

    querySelectorAll(selector) {
        if (!this.activeRoot) return [];
        const result = [];
        const visit = (node) => {
            if (!node.removed && nodeMatches(node, selector)) result.push(node);
            node.children.forEach(visit);
        };
        visit(this.activeRoot);
        return result;
    }
}

function makeTruck(number, options = {}) {
    return new ElementStub({
        dataset: {
            garageItem: "truck",
            equipmentSort: String(number),
            equipmentName: options.name || "Самосвал " + number,
        },
        classNames: ["dispatcher-truck-tile"].concat(options.assigned ? ["is-assigned"] : []),
        textContent: options.name || "Самосвал " + number,
    });
}

function makeBoardFixture() {
    const board = new ElementStub({classNames: ["dispatcher-board"]});
    const truckGarage = new ElementStub({classNames: ["dispatcher-trucks"]});
    const excavatorGarage = new ElementStub({dataset: {dispatcherExcavatorGarage: ""}});
    const excavatorList = new ElementStub({classNames: ["dispatcher-excavators"]});
    const grid = new ElementStub({classNames: ["dispatcher-zone-grid"]});
    excavatorGarage.appendChild(excavatorList);
    board.appendChild(truckGarage);
    board.appendChild(excavatorGarage);
    board.appendChild(grid);
    return {board, truckGarage, excavatorGarage, excavatorList, grid};
}

function createHarness(localStorage) {
    const document = new DocumentStub();
    const context = {window: {localStorage, setTimeout, clearTimeout}, document, AbortController};
    vm.runInNewContext(LAYOUT_SOURCE, context, {filename: "dispatcher-board-layout-v1.js"});
    const layout = context.window.createDispatcherBoardLayout({document});
    return {
        document,
        layout,
        activate(fixture) {
            document.setActiveRoot(fixture.board);
        },
    };
}

function fixtureWithSlots(ids, capacity = 15) {
    const fixture = makeBoardFixture();
    fixture.grid.dataset.stableComplexOrder = "";
    fixture.grid.dataset.complexSlots = "";
    for (let index = 0; index < capacity; index++) {
        const id = ids[index];
        fixture.grid.appendChild(new ElementStub({
            classNames: ["dispatcher-complex-card", id ? "status-normal" : "status-empty"],
            dataset: id ? {equipmentId: String(id), zoneLabel: "К-" + id} : {},
        }));
    }
    return fixture;
}

function visualOrder(fixture) {
    return fixture.grid.children.slice().sort((a, b) =>
        Number(a.style.getPropertyValue("order")) - Number(b.style.getPropertyValue("order"))
    ).map(card => card.dataset.zoneLabel || "+");
}

test("возврат К-8 из гаража восстанавливает числовой порядок без пропусков и перестановки узлов", () => {
    const ids = Array.from({length: 10}, (_, i) => i + 10);
    const screen = createHarness();
    const before = fixtureWithSlots([5, 8, ...ids]);
    screen.activate(before);
    screen.layout.normalizeComplexGrid();
    assert.equal(before.grid.children.filter(c => c.classList.contains("is-reserve-row")).length, 3);
    const reduced = fixtureWithSlots([5, ...ids.slice(0, 3), ...ids.slice(7)]);
    screen.activate(reduced);
    screen.layout.normalizeComplexGrid();
    assert.deepEqual(visualOrder(reduced).slice(0, 8), ["К-5", "К-10", "К-11", "К-12", "К-17", "К-18", "К-19", "+"]);
    assert.equal(reduced.grid.children[7].dataset.complexSlot, "7");
    assert.equal(reduced.grid.children.filter(c => c.classList.contains("is-reserve-row")).length, 6);
    const returned = reduced.grid.children[7];
    returned.className = "dispatcher-complex-card status-normal";
    returned.dataset.equipmentId = "8";
    returned.dataset.zoneLabel = "К-8";
    screen.layout.normalizeComplexGrid();
    assert.equal(reduced.grid.children[7], returned);
    assert.equal(returned.dataset.complexSlot, "1");
    assert.deepEqual(visualOrder(reduced).slice(0, 9), ["К-5", "К-8", "К-10", "К-11", "К-12", "К-17", "К-18", "К-19", "+"]);
});

test("старая раскладка, смена статуса и перезагрузка не нарушают порядок по номеру комплекса", () => {
    const storage = {getItem: () => JSON.stringify(["3", null, "9", "2", "3", "1"])};
    for (const app of [createHarness(storage), createHarness(storage)]) {
        const board = fixtureWithSlots([1, 2, 3, 4]);
        const labels = ["К-ТМС-530", "К-8", "К-CAT-9", "К-99"];
        labels.forEach((label, index) => { board.grid.children[index].dataset.zoneLabel = label; });
        app.activate(board);
        for (const status of ["normal", "red", "orange", "normal"]) {
            board.grid.children[3].className = "dispatcher-complex-card status-" + status;
            app.layout.normalizeComplexGrid();
            assert.deepEqual(visualOrder(board).slice(0, 5), ["К-8", "К-CAT-9", "К-99", "К-ТМС-530", "+"]);
        }
    }
});

test("при заполненном поле для переноса подготовлен один ряд, запрет хранилища не мешает", () => {
    const app = createHarness({getItem() { throw Error("blocked"); }, setItem() { throw Error("blocked"); }});
    const ids = Array.from({length: 9}, (_, i) => i + 10);
    const full = fixtureWithSlots(ids);
    app.activate(full);
    app.layout.normalizeComplexGrid();
    assert.equal(full.grid.children.filter(c => c.classList.contains("is-next-row")).length, 3);
    const after = fixtureWithSlots([8, ...ids]);
    app.activate(after);
    app.layout.normalizeComplexGrid();
    assert.equal(after.grid.children[0].dataset.complexSlot, "0");
    assert.equal(after.grid.children[9].dataset.complexSlot, "9");
    assert.equal(after.grid.children[10].dataset.complexSlot, "10");
    assert.ok(after.grid.children.every(c => !c.classList.contains("is-next-row")));
});

test("сортировка читает подпись только при отсутствии номера в данных", () => {
    const {layout} = createHarness();
    const rack = new ElementStub();
    const numbered = makeTruck(10);
    numbered.querySelector = () => { throw new Error("Номер уже известен"); };
    const fallback = makeTruck("", {name: "Самосвал"});
    let queries = 0;
    fallback.querySelector = selector => {
        assert.equal(selector, "strong");
        queries += 1;
        return {textContent: "№ 8"};
    };
    rack.appendChild(numbered);
    rack.appendChild(fallback);
    layout.sortEquipmentList(rack, ".dispatcher-truck-tile");
    assert.equal(rack.children[0], fallback);
    assert.equal(queries, 1);
});

test("сортировка сохраняет плитки и ставит технику перед пустыми ячейками", () => {
    const {layout} = createHarness();
    const rack = new ElementStub();
    const truckTen = makeTruck(10, {name: "Яма"});
    const truckTwoBeta = makeTruck(2, {name: "Бета"});
    const truckTwoAlpha = makeTruck(2, {name: "Альфа"});
    const placeholder = new ElementStub({classNames: ["dispatcher-truck-tile", "is-placeholder"]});
    const empty = new ElementStub({classNames: ["complex-truck-empty"]});
    [truckTen, placeholder, truckTwoBeta, empty, truckTwoAlpha].forEach((node) => rack.appendChild(node));

    layout.sortEquipmentList(rack, ".dispatcher-truck-tile:not(.is-placeholder)");

    assert.deepEqual(rack.children, [truckTwoAlpha, truckTwoBeta, truckTen, placeholder, empty]);
    assert.equal(rack.children[0], truckTwoAlpha);
    assert.equal(rack.children[2], truckTen);
});

test("повторное обновление не вынимает неизменённые плитки и пустые места из гаража", () => {
    const harness = createHarness();
    const fixture = makeBoardFixture();
    harness.activate(fixture);
    const garage = fixture.truckGarage;
    garage.appendChild(makeTruck(30));
    garage.appendChild(makeTruck(12));
    harness.layout.refreshTruckGarage();
    const slots = garage.children.slice();
    let removes = 0;
    const removeChild = garage.removeChild.bind(garage);
    garage.removeChild = node => { removes++; removeChild(node); };
    harness.layout.refreshTruckGarage();
    assert.equal(removes, 0);
    assert.deepEqual(garage.children, slots);
    assert.equal(slots.length, 12);
    assert.equal(slots[0].dataset.equipmentSort, "12");
    const incoming = makeTruck(20);
    garage.appendChild(incoming);
    harness.layout.refreshTruckGarage();
    assert.deepEqual(garage.children.slice(0, 3), [slots[0], incoming, slots[1]]);
    assert.equal(garage.children.length, 12);
});

test("все комплексы сортируются до замеров, повторный расчёт сохраняет плитки и места", () => {
    const {layout, document, activate} = createHarness();
    const fixture = makeBoardFixture();
    activate(fixture);
    document.body = new ElementStub();
    const operations = [];
    for (let index = 0; index < 3; index++) {
        const rack = new ElementStub({classNames: ["complex-assigned-trucks"]});
        fixture.grid.appendChild(rack);
        rack.closest = () => null;
        rack.getAttribute = name => name === "data-truck-need" ? "4" : null;
        rack.clientHeight = 258;
        Object.defineProperty(rack, "clientWidth", {get() { operations.push("read"); return 372; }});
        for (const number of [2, 1, 3]) {
            const truck = makeTruck(number);
            truck.classList.add("complex-truck-tile");
            rack.appendChild(truck);
        }
        const insert = rack.insertBefore.bind(rack);
        rack.insertBefore = (tile, anchor) => { operations.push("insert"); insert(tile, anchor); };
    }
    const context = {window: {}, document, ResizeObserver: class {observe() {} disconnect() {}}};
    vm.runInNewContext(fs.readFileSync(path.resolve(__dirname, "..", "dispatcher-complex-truck-racks-v1.js"), "utf8"), context);
    const racks = context.window.createDispatcherComplexTruckRacks({sortEquipmentList: layout.sortEquipmentList});
    racks.refreshAll();
    assert.deepEqual(operations.slice(0, 6), ["insert", "insert", "insert", "read", "read", "read"]);
    for (const rack of fixture.grid.children) {
        assert.equal(rack.children[0].dataset.equipmentSort, "1");
        assert.equal(rack.children[3].className, "complex-truck-slot");
    }
    operations.length = 0;
    racks.refreshAll();
    assert.deepEqual(operations, ["read", "read", "read"]);
});

test("раскрытие гаража сужает ряд до края комплекса и сохраняет захваченную карточку на месте в DOM", () => {
    const {layout, document, activate} = createHarness();
    const fixture = makeBoardFixture();
    activate(fixture);
    document.body = new ElementStub();
    fixture.grid.classList.add("dispatcher-complexes");
    const rack = new ElementStub({classNames: ["complex-assigned-trucks"]});
    fixture.grid.appendChild(rack);
    rack.closest = () => null;
    rack.getAttribute = () => "7";
    rack.clientWidth = 378;
    rack.clientHeight = 198;
    for (let i = 1; i <= 7; i++) {
        const truck = makeTruck(i);
        truck.classList.add("complex-truck-tile");
        rack.appendChild(truck);
    }
    let resize;
    const observed = [];
    const context = {window: {}, document, ResizeObserver: class {
        constructor(callback) { resize = callback; }
        observe(node) { observed.push(node); }
        disconnect() {}
    }};
    vm.runInNewContext(fs.readFileSync(path.resolve(__dirname, "..", "dispatcher-complex-truck-racks-v1.js"), "utf8"), context);
    const racks = context.window.createDispatcherComplexTruckRacks({sortEquipmentList: layout.sortEquipmentList});
    racks.refreshAll();
    assert.ok(observed.includes(fixture.grid));
    const held = rack.children[3];
    held.classList.add("dispatcher-touch-lift");
    const slot = new ElementStub({classNames: ["dispatcher-touch-slot"]});
    rack.insertBefore(slot, held);
    const before = rack.children.slice();
    rack.clientWidth = 344;
    resize();
    const columns = Number(rack.style.getPropertyValue("--complex-truck-cols"));
    const width = parseInt(rack.style.getPropertyValue("--complex-truck-w"), 10);
    assert.ok(columns > 0 && columns * width + (columns - 1) * 6 <= rack.clientWidth);
    assert.equal(rack.children[3], slot);
    assert.equal(rack.children[4], held);
    assert.deepEqual(rack.children, before);
    assert.ok(!held.hidden);
});

test("гараж самосвалов считает только свободную технику и создаёт нужные пустые места", () => {
    const harness = createHarness();
    const fixture = makeBoardFixture();
    harness.activate(fixture);
    const freeTrucks = Array.from({length: 13}, (_, index) => makeTruck(index + 1));
    const assignedTruck = makeTruck(99, {assigned: true});
    const oldPlaceholder = new ElementStub({classNames: ["dispatcher-truck-tile", "is-placeholder"]});
    [...freeTrucks, assignedTruck, oldPlaceholder].forEach((node) => fixture.truckGarage.appendChild(node));

    harness.layout.refreshTruckGarage();

    assert.equal(oldPlaceholder.removed, true);
    assert.equal(fixture.board.classList.contains("is-truck-garage-empty"), false);
    assert.equal(fixture.truckGarage.querySelectorAll(".dispatcher-truck-tile.is-placeholder").length, 0);
    assert.equal(fixture.truckGarage.querySelectorAll("[data-garage-item='truck']:not(.is-assigned)").length, 13);

    Array.from({length: 24}, (_, index) => makeTruck(index + 101)).forEach((truck) => fixture.truckGarage.appendChild(truck));
    harness.layout.refreshTruckGarage();
    assert.equal(fixture.truckGarage.querySelectorAll("[data-garage-item='truck']:not(.is-assigned)").length, 37);
    assert.equal(fixture.board.style.getPropertyValue("--truck-garage-columns"), "");
    assert.equal(fixture.board.style.getPropertyValue("--truck-garage-scrollbar-w"), "");

    fixture.truckGarage.querySelectorAll("[data-garage-item='truck']:not(.is-assigned)").forEach((truck) => truck.remove());
    harness.layout.refreshTruckGarage();
    assert.equal(fixture.board.classList.contains("is-truck-garage-empty"), true);
    assert.equal(fixture.truckGarage.querySelectorAll(".dispatcher-truck-tile.is-placeholder").length, 12);
});

test("плюс подсказывает гараж без назначения, до захвата техники или закрытия смены", () => {
    const {layout, activate, document} = createHarness();
    const fixture = fixtureWithSlots([5], 3);
    const {board, grid, excavatorGarage, excavatorList} = fixture;
    activate(fixture);
    board.dataset.excavatorSlotHints = "";
    board.dataset.dispatcherShiftOpen = "true";
    const buttons = () => grid.querySelectorAll(".dispatcher-slot-hint");
    const lit = () => excavatorGarage.classList.contains("is-showing-excavators");
    layout.refreshExcavatorGarage();
    assert.equal(buttons().length, 0);

    excavatorList.appendChild(new ElementStub({
        dataset: {garageItem: "excavator", excavatorSlot: "8"},
        classNames: ["dispatcher-excavator-garage-tile"],
    }));
    layout.refreshExcavatorGarage();
    layout.refreshExcavatorGarage();
    assert.deepEqual(buttons().map(b => b.parentNode), grid.children.slice(1));
    buttons()[1].dispatchEvent(new Event("click"));
    assert.equal(lit(), true);
    assert.equal(grid.querySelectorAll(".status-empty").length, 2);
    document.dispatchEvent(new Event("pointerdown"));
    assert.equal(lit(), false);
    buttons()[0].dispatchEvent(new Event("click"));
    assert.equal(lit(), true);
    board.dataset.dispatcherShiftOpen = "false";
    layout.refreshExcavatorGarage();
    assert.equal(lit(), false);
    assert.equal(buttons().length, 0);
});

test("гараж экскаваторов сортирует свободные плитки и не считает назначенные", () => {
    const harness = createHarness();
    const fixture = makeBoardFixture();
    harness.activate(fixture);
    const assigned = new ElementStub({
        dataset: {garageItem: "excavator", excavatorSlot: "1"},
        classNames: ["dispatcher-excavator-garage-tile", "is-assigned"],
    });
    const fifth = new ElementStub({
        dataset: {garageItem: "excavator", excavatorSlot: "5"},
        classNames: ["dispatcher-excavator-garage-tile"],
    });
    const second = new ElementStub({
        dataset: {garageItem: "excavator", excavatorSlot: "2"},
        classNames: ["dispatcher-excavator-garage-tile"],
    });
    [assigned, fifth, second].forEach((node) => fixture.excavatorList.appendChild(node));

    harness.layout.refreshExcavatorGarage();

    assert.deepEqual(fixture.excavatorList.children.slice(0, 3), [assigned, second, fifth]);
    assert.equal(fixture.excavatorList.querySelectorAll(".is-placeholder").length, 9);
    assert.equal(fixture.board.classList.contains("is-excavator-garage-empty"), false);
    second.remove();
    fifth.remove();
    harness.layout.refreshExcavatorGarage();
    assert.equal(fixture.board.classList.contains("is-excavator-garage-empty"), true);
    assert.equal(fixture.excavatorList.children.length, 12);
});

test("оба пустых гаража готовы к сбросу и сохраняют 12 мест после ухода последней машины", () => {
    const {layout, activate} = createHarness();
    const fixture = makeBoardFixture();
    activate(fixture);
    for (const [kind, garage, refresh, tile] of [
        ["truck", fixture.truckGarage, layout.refreshTruckGarage, makeTruck(31)],
        ["excavator", fixture.excavatorList, layout.refreshExcavatorGarage, new ElementStub({
            dataset: {garageItem: "excavator", excavatorSlot: "8"},
            classNames: ["dispatcher-excavator-garage-tile"],
        })],
    ]) {
        const hidden = () => fixture.board.classList.contains("is-" + kind + "-garage-empty");
        const slots = () => garage.querySelectorAll(".is-placeholder");
        refresh();
        const initial = slots();
        assert.equal(hidden(), true);
        assert.equal(initial.length, 12);
        assert.ok(initial.every(node => node.innerHTML.includes(kind + "-gray.png") && !node.dataset.garageItem));
        garage.appendChild(tile);
        refresh();
        assert.equal(hidden(), false);
        assert.equal(garage.children[0], tile);
        assert.deepEqual(slots(), initial.slice(0, 11));
        tile.remove();
        refresh();
        assert.equal(hidden(), true);
        assert.equal(slots().length, 12);
        const empty = slots();
        refresh();
        assert.deepEqual(slots(), empty);
    }
});

test("сетка комплексов ставит риск выше нормы, а пустые карточки — в конец", () => {
    const harness = createHarness();
    const fixture = makeBoardFixture();
    harness.activate(fixture);
    const card = (slot, className) => new ElementStub({
        dataset: {excavatorSlot: String(slot)},
        classNames: ["dispatcher-complex-card", className],
    });
    const empty = card(1, "status-empty");
    const green = card(4, "status-green");
    const other = card(6, "status-gray");
    const blue = card(3, "status-blue");
    const yellow = card(2, "status-yellow");
    const orange = card(5, "status-orange");
    const red = card(7, "status-red");
    [empty, green, other, blue, yellow, orange, red].forEach((node) => fixture.grid.appendChild(node));

    harness.layout.normalizeComplexGrid();

    assert.deepEqual(fixture.grid.children, [red, orange, yellow, blue, green, other, empty]);
});

test("после fragment-замены layout работает с новой доской", () => {
    const harness = createHarness();
    const oldFixture = makeBoardFixture();
    oldFixture.truckGarage.appendChild(makeTruck(1));
    harness.activate(oldFixture);
    harness.layout.refreshTruckGarage();
    assert.equal(oldFixture.truckGarage.querySelectorAll(".is-placeholder").length, 11);

    const newFixture = makeBoardFixture();
    Array.from({length: 13}, (_, index) => makeTruck(index + 1)).forEach((truck) => newFixture.truckGarage.appendChild(truck));
    harness.activate(newFixture);
    harness.layout.refreshTruckGarage();

    assert.equal(newFixture.truckGarage.querySelectorAll(".is-placeholder").length, 0);
    assert.equal(newFixture.truckGarage.children.length, 13);
    assert.equal(oldFixture.truckGarage.querySelectorAll(".is-placeholder").length, 11);
});

test("на пульте номер сохраняет место при простое и возобновлении работы", () => {
    const harness = createHarness();
    const fixture = makeBoardFixture();
    fixture.grid.dataset.stableComplexOrder = "";
    harness.activate(fixture);
    const card = (number, status, id) => new ElementStub({
        dataset: {zoneLabel: "K-" + number, equipmentId: String(id)},
        classNames: ["dispatcher-complex-card", status],
    });
    const first = card("5", "status-blue", 1);
    const cat = card("CAT-9", "status-blue", 3);
    const tenth = card("10", "status-blue", 2);
    const empty = card("4", "status-empty", 0);
    [empty, cat, tenth, first].forEach(node => fixture.grid.appendChild(node));
    harness.layout.normalizeComplexGrid();
    assert.deepEqual(fixture.grid.children, [first, cat, tenth, empty]);

    fixture.grid.appendChild = () => { throw new Error("Уже упорядоченные карточки не должны перемещаться в DOM"); };
    for (const status of ["status-red", "status-orange", "status-blue"]) {
        tenth.className = "dispatcher-complex-card " + status;
        harness.layout.normalizeComplexGrid();
        assert.deepEqual(fixture.grid.children, [first, cat, tenth, empty]);
    }
});
