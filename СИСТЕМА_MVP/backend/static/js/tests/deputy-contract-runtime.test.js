#!/usr/bin/env node
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROLE_APPS_MODULE_PATH = path.resolve(
    __dirname,
    "..",
    "..",
    "..",
    "users",
    "role_apps.py"
);
const ROLE_APPS_MODULE_SOURCE = fs.readFileSync(ROLE_APPS_MODULE_PATH, "utf8");

const backendRoot = path.resolve(__dirname, "../../..");
const deputyScriptPath = path.join(
    backendRoot,
    "static",
    "js",
    "deputy-mining-manager-v3.js"
);
const deputyWorkerPath = path.join(
    backendRoot,
    "assignments",
    "deputy_views.py"
);
const deputyScript = fs.readFileSync(deputyScriptPath, "utf8").replace(/\r\n/g, "\n");
const deputyWorkerModule = fs.readFileSync(deputyWorkerPath, "utf8");

class EventTargetStub {
    constructor() {
        this.listeners = new Map();
    }

    addEventListener(type, listener) {
        const listeners = this.listeners.get(type) || [];
        listeners.push(listener);
        this.listeners.set(type, listeners);
    }

    dispatchEvent(event) {
        const nextEvent = event || {};
        if (!nextEvent.type) {
            throw new Error("Event type is required");
        }
        if (!nextEvent.target) {
            nextEvent.target = this;
        }
        nextEvent.currentTarget = this;
        (this.listeners.get(nextEvent.type) || [])
            .slice()
            .forEach((listener) => listener.call(this, nextEvent));
        return !nextEvent.defaultPrevented;
    }
}

class ClassListStub {
    constructor() {
        this.values = new Set();
    }

    add(...names) {
        names.filter(Boolean).forEach((name) => this.values.add(name));
    }

    remove(...names) {
        names.forEach((name) => this.values.delete(name));
    }

    contains(name) {
        return this.values.has(name);
    }

    toggle(name, force) {
        const enabled = typeof force === "boolean"
            ? force
            : !this.values.has(name);
        if (enabled) {
            this.values.add(name);
        } else {
            this.values.delete(name);
        }
        return enabled;
    }

    setFromString(value) {
        this.values = new Set(String(value || "").split(/\s+/).filter(Boolean));
    }

    toString() {
        return Array.from(this.values).join(" ");
    }
}

function matchesSelector(element, selector) {
    if (!element || !selector) {
        return false;
    }
    if (selector.startsWith(".")) {
        return element.classList.contains(selector.slice(1));
    }
    if (selector.startsWith("#")) {
        return element.getAttribute("id") === selector.slice(1);
    }
    const attributeMatch = selector.match(
        /^(?:([a-zA-Z0-9_-]+))?\[([a-zA-Z0-9_-]+)(?:=['"]([^'"]*)['"])?\]$/
    );
    if (attributeMatch) {
        const [, tagName, attributeName, attributeValue] = attributeMatch;
        if (
            tagName
            && element.nodeName.toLowerCase() !== tagName.toLowerCase()
        ) {
            return false;
        }
        if (!element.hasAttribute(attributeName)) {
            return false;
        }
        return typeof attributeValue === "undefined"
            || element.getAttribute(attributeName) === attributeValue;
    }
    return element.nodeName.toLowerCase() === selector.toLowerCase();
}

class ElementStub extends EventTargetStub {
    constructor(nodeName = "div", attributes = {}) {
        super();
        this.nodeName = String(nodeName).toUpperCase();
        this.attributes = new Map();
        this.classList = new ClassListStub();
        this.children = [];
        this.parentNode = null;
        this.hidden = false;
        this.disabled = false;
        this.draggable = false;
        this.value = "";
        this.textContent = "";
        this.tabIndex = 0;
        this.style = {
            setProperty() {},
            removeProperty() {},
        };
        Object.entries(attributes).forEach(([name, value]) => {
            this.setAttribute(name, value);
        });
    }

    get className() {
        return this.classList.toString();
    }

    set className(value) {
        this.classList.setFromString(value);
    }

    setAttribute(name, value) {
        this.attributes.set(name, String(value));
    }

    getAttribute(name) {
        return this.attributes.has(name) ? this.attributes.get(name) : null;
    }

    hasAttribute(name) {
        return this.attributes.has(name);
    }

    removeAttribute(name) {
        this.attributes.delete(name);
    }

    appendChild(child) {
        child.parentNode = this;
        this.children.push(child);
        return child;
    }

    insertBefore(child, reference) {
        child.remove();
        const index = reference ? this.children.indexOf(reference) : this.children.length;
        child.parentNode = this;
        this.children.splice(index, 0, child);
        return child;
    }

    replaceChildren(...children) {
        this.children.forEach((child) => {
            child.parentNode = null;
        });
        this.children = [];
        children.forEach((child) => this.appendChild(child));
    }

    remove() {
        if (!this.parentNode) {
            return;
        }
        this.parentNode.children = this.parentNode.children.filter(
            (child) => child !== this
        );
        this.parentNode = null;
    }

    contains(candidate) {
        let current = candidate;
        while (current) {
            if (current === this) {
                return true;
            }
            current = current.parentNode;
        }
        return false;
    }

    querySelector(selector) {
        return this.querySelectorAll(selector)[0] || null;
    }

    querySelectorAll(selector) {
        const matches = [];
        function visit(node) {
            if (matchesSelector(node, selector)) {
                matches.push(node);
            }
            node.children.forEach(visit);
        }
        this.children.forEach(visit);
        return matches;
    }
}

class DocumentStub extends EventTargetStub {
    constructor() {
        super();
        this.cookie = "csrftoken=test-token";
        this.body = new ElementStub("body");
    }

    createElement(nodeName) {
        return new ElementStub(nodeName);
    }

    getElementById(id) {
        return this.body.querySelector(`#${id}`);
    }

    querySelector(selector) {
        if (matchesSelector(this.body, selector)) {
            return this.body;
        }
        return this.body.querySelector(selector);
    }

    querySelectorAll(selector) {
        const matches = this.body.querySelectorAll(selector);
        if (matchesSelector(this.body, selector)) {
            matches.unshift(this.body);
        }
        return matches;
    }
}

class StorageStub {
    constructor() {
        this.values = new Map();
    }

    getItem(key) {
        return this.values.has(key) ? this.values.get(key) : null;
    }

    setItem(key, value) {
        this.values.set(key, String(value));
    }
}

function planningPayload({assigned = false, version = 1} = {}) {
    const employee = {
        id: 101,
        full_name: "Иванов Иван",
        position_label: "Водитель",
    };
    return {
        plan: {
            id: 7,
            version,
            revision: 1,
            editable: true,
            work_date_label: "26.07.2026",
            updated_at_label: "",
        },
        role: {
            code: "driver",
            label: "Водители",
            category_label: "Самосвалы",
        },
        endpoints: {
            slot: "/deputy-mining-manager/api/slot/",
            publish: "/deputy-mining-manager/api/publish/",
            temporary_transfer_request: "/deputy-mining-manager/api/transfer/",
            export: "/deputy-mining-manager/export/7/",
        },
        summary: {
            conflict_count: 0,
            unfilled_count: assigned ? 1 : 2,
        },
        temporary_transfer: {
            available: false,
            candidates: [],
            target_specializations: [],
            watch_periods: [],
        },
        categories: [],
        employees: assigned ? [] : [employee],
        rows: [{
            equipment: {
                id: 501,
                label: "БЕЛАЗ 501",
                model_label: "БЕЛАЗ",
                status_label: "Исправен",
            },
            slots: [
                {
                    shift_type: "day",
                    label: "День",
                    employee: assigned ? employee : null,
                },
                {
                    shift_type: "night",
                    label: "Ночь",
                    employee: null,
                },
            ],
        }, {
            equipment: {id: 502, label: "БЕЛАЗ 502"},
            slots: [],
        }],
    };
}

function appendDataNode(document, payload) {
    const node = new ElementStub("script", {id: "deputy-planning-data"});
    node.textContent = JSON.stringify(payload);
    document.body.appendChild(node);
    return node;
}

function appendRootNode(document, attributeName, nodeName = "div") {
    const node = new ElementStub(nodeName, {[attributeName]: ""});
    document.body.appendChild(node);
    return node;
}

function createDeputyRuntime(options = {}) {
    const document = new DocumentStub();
    const window = new EventTargetStub();
    const shell = appendRootNode(document, "data-admin-theme");
    if (options.watchUrl) {
        const watches = appendRootNode(document, "data-deputy-watch-workspaces", "section");
        const link = watches.appendChild(new ElementStub("a", {"data-deputy-watch-link": ""}));
        link.href = options.watchUrl;
    }
    const root = appendRootNode(document, "data-deputy-planning-root", "main");
    appendDataNode(document, options.payload || planningPayload());

    const searchInput = new ElementStub("input", {"data-planning-search": ""});
    const employeePool = new ElementStub("section", {"data-employee-pool-drop": ""});
    const employeeList = new ElementStub("div", {"data-employee-list": ""});
    const employeeEmpty = new ElementStub("p", {"data-employee-empty": ""});
    const board = new ElementStub("div", {"data-assignment-board": ""});
    const table = board.appendChild(new ElementStub("table"));
    table.appendChild(new ElementStub("tbody"));
    board.appendChild(new ElementStub("p", {"data-board-empty": ""}));
    const machineFilter = new ElementStub("input", {"data-seat-machine-filter": ""});
    const machineCount = new ElementStub("output", {"data-seat-machine-count": ""});
    const guide = root.appendChild(new ElementStub("div", {"data-seat-guide": ""}));
    guide.appendChild(new ElementStub("span", {"data-seat-person": ""}));
    guide.appendChild(new ElementStub("span", {"data-seat-status": ""}));
    guide.appendChild(new ElementStub("button", {"data-seat-remove": ""}));
    guide.appendChild(new ElementStub("button", {"data-seat-cancel": ""}));
    const autosaveState = new ElementStub("span", {"data-autosave-state": ""});
    const autosaveText = new ElementStub("span", {"data-autosave-text": ""});
    const publishButton = new ElementStub("button", {"data-publish-button": ""});
    const exportButton = new ElementStub("a", {"data-export-excel": ""});

    [
        searchInput,
        employeePool,
        employeeList,
        employeeEmpty,
        board,
        machineFilter,
        machineCount,
        autosaveState,
        autosaveText,
        publishButton,
        exportButton,
    ].forEach((node) => root.appendChild(node));

    const fetchCalls = [];
    let locked = options.locked !== false;
    const contractGuard = {
        getState() {
            if (typeof options.getContractState === "function") {
                return options.getContractState();
            }
            return {locked};
        },
    };
    const fetchStub = async (url, init = {}) => {
        fetchCalls.push({url: String(url), init});
        return {
            ok: true,
            async json() {
                return {
                    ok: true,
                    payload: planningPayload({assigned: true, version: 2}),
                };
            },
        };
    };

    Object.assign(window, {
        document,
        AppPwaContractGuard: contractGuard,
        localStorage: new StorageStub(),
        innerWidth: 1280,
        innerHeight: 720,
        fetch: fetchStub,
        location: {href: "https://localhost/deputy-mining-manager/", hash: "", reload() {}},
        getComputedStyle() {
            return {getPropertyValue() { return ""; }};
        },
        setTimeout: options.setTimeout || (() => 1),
        clearTimeout: options.clearTimeout || (() => {}),
        requestAnimationFrame() { return 1; },
        cancelAnimationFrame() {},
        isAppRoleReadonly() {
            return false;
        },
    });

    const instrumentedSource = deputyScript.replace(
        "    updateAutosave(\"saved\", savedPlacementLabel());\n    renderAll();",
        "    window.__deputyContractTestHooks = {"
            + " postJson: postJson,"
            + " saveSlot: saveSlot,"
            + " planEditable: planEditable"
            + " };\n"
            + "    updateAutosave(\"saved\", savedPlacementLabel());\n    renderAll();"
    );
    assert.notEqual(
        instrumentedSource,
        deputyScript,
        "test hook marker no longer matches production deputy script"
    );
    vm.runInNewContext(
        instrumentedSource,
        {
            window,
            document,
            location: window.location,
            navigator: {},
            console,
            URL,
            Promise,
            Map,
            Set,
            JSON,
            Math,
            Number,
            Date: options.Date || Date,
            String,
            Boolean,
            Array,
            Object,
            Error,
            Event: class {
                constructor(type, options = {}) {
                    this.type = type;
                    this.bubbles = Boolean(options.bubbles);
                }
            },
            decodeURIComponent,
        },
        {filename: deputyScriptPath}
    );

    return {
        window,
        document,
        shell,
        root,
        searchInput,
        employeePool,
        employeeList,
        employeeEmpty,
        board,
        autosaveText,
        fetchCalls,
        setLocked(value) {
            locked = Boolean(value);
        },
        contractGuard,
        hooks: window.__deputyContractTestHooks,
    };
}

function dragEvent(type, payload) {
    const values = new Map();
    if (payload) {
        values.set("application/json", JSON.stringify(payload));
        if (payload.employeeId) {
            values.set("text/plain", String(payload.employeeId));
        }
    }
    return {
        type,
        clientX: 200,
        clientY: 160,
        defaultPrevented: false,
        dataTransfer: {
            effectAllowed: "",
            dropEffect: "",
            setData(key, value) {
                values.set(key, String(value));
            },
            getData(key) {
                return values.get(key) || "";
            },
            setDragImage() {},
        },
        preventDefault() {
            this.defaultPrevented = true;
        },
        stopPropagation() {},
        stopImmediatePropagation() {},
    };
}

async function flushPromises() {
    for (let index = 0; index < 12; index += 1) {
        await Promise.resolve();
    }
}

test(
    "locked deputy drag source stays inactive and artificial drop sends no request",
    async () => {
        const runtime = createDeputyRuntime({locked: true});
        const card = runtime.employeeList.querySelector(".deputy-employee-card");
        const slot = runtime.board.querySelector(".deputy-crew-position");
        const savedLabelBefore = runtime.autosaveText.textContent;

        assert.ok(card, "employee card was not rendered");
        assert.ok(slot, "planning slot was not rendered");
        assert.equal(card.draggable, false);

        slot.dispatchEvent(dragEvent("drop", {employeeId: 101}));
        await flushPromises();

        assert.equal(runtime.fetchCalls.length, 0);
        assert.equal(
            runtime.board.querySelector(".deputy-slot-person"),
            null,
            "locked drop changed the rendered plan"
        );
        assert.equal(runtime.autosaveText.textContent, savedLabelBefore);

        runtime.searchInput.value = "нет совпадений";
        runtime.searchInput.dispatchEvent({type: "input"});
        assert.equal(runtime.employeeList.hidden, true);
        assert.equal(runtime.fetchCalls.length, 0);

        runtime.searchInput.value = "";
        runtime.setLocked(false);
        runtime.window.dispatchEvent({
            type: "app-pwa-contract-state",
            detail: {locked: false},
        });
        const unlockedCard = runtime.employeeList.querySelector(
            ".deputy-employee-card"
        );
        assert.ok(unlockedCard, "safe live unlock did not rerender the board");
        assert.equal(unlockedCard.draggable, true);
    }
);

test("saveSlot and postJson both recheck a locked contract", async () => {
    const runtime = createDeputyRuntime({locked: true});
    const row = planningPayload().rows[0];
    const slot = row.slots[0];
    const savedLabelBefore = runtime.autosaveText.textContent;

    await runtime.hooks.saveSlot(row, slot, 101, null);
    await assert.rejects(
        runtime.hooks.postJson("/deputy-mining-manager/api/slot/", {}),
        (error) => error && error.code === "app_contract_locked"
    );

    assert.equal(runtime.fetchCalls.length, 0);
    assert.equal(runtime.autosaveText.textContent, savedLabelBefore);
});

test("sidebar presence shows the connection status without app badges", () => {
    const payload = planningPayload();
    payload.employees[0].presence = {
        status_code: "offline",
        status_label: "Нет связи",
        last_seen_time: "16:00:19",
        client_badges: [
            {app_label: "Руководство", label: "PWA", kind: "pwa"},
            {app_label: "Расстановка", label: "Браузер", kind: "browser"},
        ],
    };
    const runtime = createDeputyRuntime({payload});
    const card = runtime.employeeList.querySelector(".deputy-employee-card");

    assert.equal(card.querySelector(".application-presence__line").querySelector("b").textContent, "Нет связи");
    assert.equal(card.querySelector(".application-presence__clients"), null);
});

test("Excel link keeps the plan URL when the machine list is filtered", () => {
    const payload = planningPayload();
    const runtime = createDeputyRuntime({locked: false, payload});
    const link = runtime.root.querySelector("[data-export-excel]");
    runtime.searchInput.value = "99999";
    runtime.searchInput.dispatchEvent({type: "input"});
    assert.equal(link.href, payload.endpoints.export);
    assert.equal(link.getAttribute("aria-disabled"), "false");
    assert.equal(runtime.fetchCalls.length, 0);
});

test("expired extensions leave the other deputy's open sidebar", () => {
    const deadline = "2026-11-26T07:00:00+10:00";
    const cutoff = Date.parse(deadline);
    let now = cutoff - 1000;
    let timer;
    const payload = planningPayload();
    payload.brigades = ["3", "4"];
    payload.employees[0] = {
        ...payload.employees[0],
        brigade_code: "2",
        in_deputy_watch: false,
        extension_until: "25.11.2026",
        extension_expires_at: deadline,
    };
    // Both workers have brigade 2 but their 1C schedules belong to different watches.
    payload.employees.push({id: 102, full_name: "Свой сотрудник", brigade_code: "2", in_deputy_watch: true});
    const runtime = createDeputyRuntime({payload, locked: false, Date: {
        now() { return now; },
        parse(value) { return Date.parse(value); },
    }, setTimeout(callback, delay) {
        timer = {callback, delay};
        return 1;
    }});
    const cards = () => Array.from(runtime.employeeList.children);
    assert.equal(cards().length, 2);
    assert.ok(cards()[0].querySelector(".deputy-extension-badge"));
    const ownEmployeeCard = cards()[1];
    const equipmentRow = runtime.board.querySelector('[data-equipment-id="501"]');

    assert.equal(timer.delay, 1000);
    now = cutoff;
    timer.callback();

    assert.deepEqual(cards(), [ownEmployeeCard]);
    assert.equal(runtime.board.querySelector('[data-equipment-id="501"]'), equipmentRow);
    assert.equal(runtime.fetchCalls.length, 0);
});

test("a seated employee keeps their seat when the extension highlight expires", () => {
    const deadline = "2026-11-26T07:00:00+10:00";
    let now = Date.parse(deadline) - 1000;
    let timer;
    const payload = planningPayload({assigned: true});
    Object.assign(payload.rows[0].slots[0].employee, {
        extension_until: "25.11.2026",
        extension_expires_at: deadline,
    });
    const runtime = createDeputyRuntime({payload, locked: false, Date: {
        now() { return now; },
        parse: Date.parse,
    }, setTimeout(callback, delay) {
        timer = {callback, delay};
        return 1;
    }});
    const seat = runtime.board.querySelector(".deputy-slot-person");
    assert.equal(seat.querySelector(".deputy-extension-badge").textContent, "На продлении до 25.11.2026");
    assert.equal(timer.delay, 1000);
    now += 1000;
    timer.callback();
    assert.equal(runtime.board.querySelector(".deputy-slot-person"), seat);
    assert.equal(seat.querySelector(".deputy-extension-badge"), null);
    assert.equal(runtime.fetchCalls.length, 0);
});

test("unlocked deputy drag-and-drop persists exactly once", async () => {
    const runtime = createDeputyRuntime({locked: false});
    const card = runtime.employeeList.querySelector(".deputy-employee-card");
    const slot = runtime.board.querySelector(".deputy-crew-position");
    const unrelatedRow = runtime.board.querySelector('[data-equipment-id="502"]');

    assert.equal(card.draggable, true);
    card.dispatchEvent(dragEvent("dragstart"));
    slot.dispatchEvent(dragEvent("drop"));
    await flushPromises();

    assert.equal(runtime.fetchCalls.length, 1);
    assert.equal(runtime.fetchCalls[0].init.method, "POST");
    assert.equal(runtime.board.querySelector('[data-equipment-id="502"]'), unrelatedRow);
    assert.ok(
        runtime.board.querySelector(".deputy-slot-person"),
        "server payload was not applied after the single unlocked POST"
    );
});

test("the watch switcher above the planning root keeps the category and destination", () => {
    const runtime = createDeputyRuntime({watchUrl: "https://localhost/deputy-mining-manager/?housing=4"});
    const link = runtime.document.querySelector("[data-deputy-watch-link]");
    const params = new URL(link.href).searchParams;
    assert.equal(params.get("housing"), "4");
    assert.equal(params.get("role"), "driver");
    assert.equal(runtime.fetchCalls.length, 0);
});

test("choosing a machine number filters existing rows and cancel restores both shifts without writes", () => {
    const runtime = createDeputyRuntime({locked: false});
    const guide = runtime.root.querySelector("[data-seat-guide]");
    const select = runtime.employeeList.querySelector("[data-seat-select]");
    const filter = runtime.root.querySelector("[data-seat-machine-filter]");
    const count = runtime.root.querySelector("[data-seat-machine-count]");
    const boardEmpty = runtime.root.querySelector("[data-board-empty]");
    const first = runtime.board.querySelector('[data-equipment-id="501"]');
    const second = runtime.board.querySelector('[data-equipment-id="502"]');

    assert.equal(guide.hidden, true);
    select.dispatchEvent({type: "click", detail: 1});
    assert.equal(guide.hidden, false);
    assert.ok(guide.classList.contains("is-picking-seat"));
    assert.equal(count.textContent, "2 из 2");
    filter.value = "№ 00502";
    filter.dispatchEvent({type: "input"});
    assert.ok(first.hidden);
    assert.equal(second.hidden, false);
    assert.equal(count.textContent, "1 из 2");
    assert.ok(second.querySelector('[data-seat-key="day:primary"]'));
    assert.ok(second.querySelector('[data-seat-key="night:primary"]'));

    filter.value = "999";
    filter.dispatchEvent({type: "input"});
    assert.equal(count.textContent, "0 из 2");
    assert.equal(boardEmpty.hidden, false);
    select.dispatchEvent({type: "click", detail: 1});
    assert.equal(filter.value, "");
    assert.equal(guide.hidden, true);
    assert.equal(first.hidden || second.hidden, false);
    assert.ok(boardEmpty.hidden);
    assert.equal(select.getAttribute("aria-pressed"), "false");
    assert.equal(runtime.fetchCalls.length, 0);
});

test("native drag from a surname result reveals other machines until cancellation", () => {
    const runtime = createDeputyRuntime({locked: false, payload: planningPayload({assigned: true})});
    const guide = runtime.root.querySelector("[data-seat-guide]");
    runtime.searchInput.value = "Иванов";
    runtime.searchInput.dispatchEvent({type: "input"});
    const rows = () => runtime.board.querySelectorAll(".deputy-equipment-row");
    const sourceRow = rows()[0];
    assert.equal(rows().length, 1);
    const source = sourceRow.querySelector('[data-seat-key="day:primary"]');
    source.dispatchEvent(dragEvent("dragstart"));
    assert.equal(guide.hidden, false);
    assert.equal(guide.classList.contains("is-picking-seat"), false);
    assert.equal(rows().length, 2);
    assert.equal(rows()[0], sourceRow);
    assert.ok(rows()[1].querySelector(".is-seat-target"));
    source.dispatchEvent(dragEvent("dragend"));
    assert.equal(guide.hidden, true);
    assert.deepEqual(rows(), [sourceRow]);
    assert.equal(runtime.searchInput.value, "Иванов");
    assert.equal(runtime.fetchCalls.length, 0);
});

test("foreign drag data cannot change a seat in an editable plan", async () => {
    const runtime = createDeputyRuntime({locked: false});
    const seat = runtime.board.querySelector(".deputy-crew-position");
    const foreign = {employeeId: 101};
    const over = dragEvent("dragover", foreign);
    seat.dispatchEvent(over);
    assert.equal(over.defaultPrevented, false);
    assert.equal(seat.classList.contains("is-drag-over"), false);
    seat.dispatchEvent(dragEvent("drop", foreign));
    await flushPromises();
    assert.equal(runtime.fetchCalls.length, 0);
});

test("scoped deputy can drag an existing crew member from another watch", async () => {
    const payload = planningPayload({assigned: true});
    payload.brigades = ["3", "4"];
    payload.rows[0].slots[0].employee.brigade_code = "2";
    const runtime = createDeputyRuntime({payload, locked: false});
    const [source, , target] = runtime.board.querySelectorAll(".deputy-crew-position");

    assert.equal(source.draggable, true);
    source.dispatchEvent(dragEvent("dragstart"));
    target.dispatchEvent(dragEvent("drop"));
    await flushPromises();

    assert.equal(runtime.fetchCalls.length, 1);
    const body = JSON.parse(runtime.fetchCalls[0].init.body);
    assert.equal(body.employee_id, 101);
    assert.equal(body.source_shift_type, "day");
    assert.equal(body.shift_type, "night");
});

class CacheStub {
    constructor() {
        this.entries = new Map();
    }

    key(request) {
        return request && request.url ? request.url : String(request);
    }

    async put(request, response) {
        this.entries.set(this.key(request), response.clone());
    }

    async match(request) {
        const response = this.entries.get(this.key(request));
        return response ? response.clone() : undefined;
    }

    async keys() {
        return Array.from(this.entries.keys(), (url) => new Request(url));
    }

    async delete(request) {
        return this.entries.delete(this.key(request));
    }
}

function extractReleaseStaticWorkerHelper() {
    const match = ROLE_APPS_MODULE_SOURCE.match(
        /RELEASE_STATIC_SERVICE_WORKER_JS = r"""([\s\S]*?)"""/
    );
    assert.ok(match, "RELEASE_STATIC_SERVICE_WORKER_JS was not found");
    return match[1]
        .replaceAll("__STATIC_ASSET_RELEASE__", "ready-core-traffic-v7")
        .replaceAll(
            "__RELEASE_STATIC_PATHS__",
            JSON.stringify(["/static/css/app.css", "/static/js/realtime-client.js"])
        );
}

test("same release static request is fetched once and then served cache-first", async () => {
    const workerSource = extractReleaseStaticWorkerHelper();
    const cache = new CacheStub();
    let fetchCount = 0;
    const listeners = new Map();
    const context = {
        CACHE_NAME: "traffic-release-test-cache",
        self: {
            location: {origin: "https://driver.localhost"},
            addEventListener(type, listener) {
                listeners.set(type, listener);
            },
        },
        caches: {
            async open() {
                return cache;
            },
        },
        fetch: async (request) => {
            fetchCount += 1;
            return new Response(`release-body-${request.url}`);
        },
        Request,
        Response,
        URL,
        Set,
        Promise,
        console,
    };
    vm.runInNewContext(workerSource, context, {
        filename: "users/role_apps.py::RELEASE_STATIC_SERVICE_WORKER_JS",
    });
    const request = new Request(
        "https://driver.localhost/static/js/realtime-client.js"
        + "?v=ready-core-traffic-v7"
    );

    const first = await context.cacheFirstReleaseStatic(request);
    const second = await context.cacheFirstReleaseStatic(request);

    assert.equal(fetchCount, 1);
    assert.equal(await first.text(), await second.text());
});

function extractDeputyWorker() {
    const match = deputyWorkerModule.match(
        /DEPUTY_SERVICE_WORKER_JS_TEMPLATE = r"""([\s\S]*?)"""/
    );
    assert.ok(match, "DEPUTY_SERVICE_WORKER_JS_TEMPLATE was not found");
    return match[1]
        .replaceAll("__APP_CONTRACT_VERSION__", JSON.stringify("test-contract"))
        .replaceAll("__ROLE_CODE__", JSON.stringify("deputy_mining_manager"))
        .replaceAll(
            "__CACHE_NAME__",
            JSON.stringify("deputy-mining-manager-desktop-shell-test")
        );
}

test(
    "deputy static cache keeps the query string and never serves an old cache-buster",
    async () => {
        const workerSource = extractDeputyWorker();
        const cacheNameMatch = workerSource.match(
            /const CACHE_NAME = "([^"]+)";/
        );
        assert.ok(cacheNameMatch, "deputy worker CACHE_NAME was not found");
        const activeCacheName = cacheNameMatch[1];
        const cache = new CacheStub();
        const cacheNames = new Map();
        cacheNames.set(activeCacheName, cache);
        const listeners = new Map();
        const self = {
            location: {origin: "https://deputy.localhost"},
            clients: {async claim() {}},
            async skipWaiting() {},
            addEventListener(type, listener) {
                listeners.set(type, listener);
            },
        };
        const caches = {
            async open(name) {
                if (!cacheNames.has(name)) {
                    cacheNames.set(name, new CacheStub());
                }
                return cacheNames.get(name);
            },
            async keys() {
                return Array.from(cacheNames.keys());
            },
            async delete(name) {
                return cacheNames.delete(name);
            },
        };
        const context = {
            self,
            caches,
            fetch: async () => {
                throw new Error("offline");
            },
            Request,
            Response,
            URL,
            Set,
            Promise,
            console,
        };
        vm.runInNewContext(workerSource, context, {
            filename: "assignments/deputy_views.py::DEPUTY_SERVICE_WORKER_JS_TEMPLATE",
        });

        const oldUrl = (
            "https://deputy.localhost/static/js/"
            + "deputy-mining-manager-v3.js?v=old"
        );
        const newUrl = (
            "https://deputy.localhost/static/js/"
            + "deputy-mining-manager-v3.js?v=new"
        );
        const activeCache = await caches.open(activeCacheName);
        await activeCache.put(
            new Request(oldUrl.split("?")[0]),
            new Response("old-worker")
        );
        await activeCache.put(new Request(oldUrl), new Response("old-worker"));

        const oldResponse = await context.networkFirstStatic(
            new Request(oldUrl)
        );
        const newResponse = await context.networkFirstStatic(
            new Request(newUrl)
        );

        assert.equal(await oldResponse.text(), "old-worker");
        assert.equal(newResponse.status, 503);
        assert.notEqual(await newResponse.text(), "old-worker");
    }
);
