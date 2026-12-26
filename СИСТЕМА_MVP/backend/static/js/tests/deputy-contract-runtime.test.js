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
        /^(?:([a-zA-Z0-9_-]+))?\[([a-zA-Z0-9_-]+)(?:=(?:['"]([^'"]*)['"]|([a-zA-Z0-9_-]+)))?\]$/
    );
    if (attributeMatch) {
        const [, tagName, attributeName, quoted, unquoted] = attributeMatch;
        const attributeValue = quoted ?? unquoted;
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
        this.dataset = {};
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

    append(...children) {
        children.forEach(child => this.appendChild(child));
    }

    get childElementCount() {
        return this.children.length;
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

function appendDialog(document, attributeName) {
    const dialog = appendRootNode(document, attributeName, "dialog");
    dialog.open = false;
    dialog.showModal = () => {
        dialog.open = true;
        dialog.setAttribute("open", "");
    };
    dialog.close = () => {
        dialog.open = false;
        dialog.removeAttribute("open");
        dialog.dispatchEvent({type: "close"});
    };
    return dialog;
}

function phoneStub(overrides = {}) {
    return {
        active: true,
        startPick() {},
        restore() {},
        reveal() {},
        saved() {},
        ...overrides,
    };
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
    if (options.currentDate) {
        const nav = root.appendChild(new ElementStub("nav", {"data-category-nav": ""}));
        nav.dataset.currentDate = options.currentDate;
    }
    options.setupDocument?.(document);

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
    const confirmation = appendDialog(document, "data-seat-confirm-dialog");
    confirmation.appendChild(new ElementStub("h2", {"data-seat-confirm-title": ""}));
    confirmation.appendChild(new ElementStub("div", {"data-seat-confirm-content": ""}));
    confirmation.appendChild(new ElementStub("button", {"data-seat-confirm-cancel": ""}));
    confirmation.appendChild(new ElementStub("button", {"data-seat-confirm-submit": ""}));
    const candidates = appendDialog(document, "data-candidate-dialog");
    candidates.appendChild(new ElementStub("h2", {id: "deputy-candidate-title"}));
    candidates.appendChild(new ElementStub("p", {"data-candidate-context": ""}));
    candidates.appendChild(new ElementStub("input", {"data-candidate-search": ""}));
    const other = candidates.appendChild(new ElementStub("label", {"data-factual-candidates-control": ""}));
    other.appendChild(new ElementStub("input", {"data-factual-candidates": ""}));
    candidates.appendChild(new ElementStub("div", {"data-candidate-list": ""}));
    if (options.phone) window.deputyPlacementPhone = () => options.phone;
    const autosaveState = new ElementStub("span", {"data-autosave-state": ""});
    const autosaveText = new ElementStub("span", {"data-autosave-text": ""});
    const publishButton = new ElementStub("button", {"data-publish-button": ""});
    const exportButton = new ElementStub("a", {"data-export-excel": "own"});
    const withContractors = new ElementStub("a", {"data-export-excel": "contractors"});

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
        withContractors,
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
                    payload: options.savedPayload || planningPayload({assigned: true, version: 2}),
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
        location: new URL(options.href || "https://localhost/deputy-mining-manager/"),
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
            + " prepareRecordDuty: prepareRecordDuty,"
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
            history: {replaceState(_state, _title, url) {
                window.location.href = new URL(url, window.location.href).href;
            }},
            FormData: options.FormData,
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
        confirmation,
        candidates,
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
    const extra = runtime.root.querySelectorAll("[data-export-excel]")[1];
    assert.equal(extra.href, payload.endpoints.export + "?contractors=1");
    assert.match(link.title, /без ПРМ и тестовых машин/);
    assert.match(extra.title, /без ПРМ и тестовых машин/);
    assert.equal(extra.getAttribute("aria-disabled"), "false");
    assert.equal(link.getAttribute("aria-disabled"), "false");
    assert.equal(runtime.fetchCalls.length, 0);
});

test("second seat labels follow the machine and single-seat machines offer no second slot", () => {
    for (const [kind, label] of [["assistant", "Помощник машиниста"], ["trainee", "Стажёр"], [null, ""]]) {
        const payload = planningPayload();
        Object.assign(payload.role, {secondary_kind: kind, supports_secondary: Boolean(kind)});
        payload.secondary_employee_label = label;
        if (kind) payload.rows[0].slots[1].secondary_employee = payload.employees.pop();
        const {board} = createDeputyRuntime({locked: false, payload});
        const seats = board.querySelector('[data-equipment-id="501"]').querySelectorAll(".is-secondary");
        assert.equal(seats.length, kind ? 2 : 0);
        if (!kind) continue;
        assert.equal(seats[0].querySelector(".deputy-crew-position-label").textContent, label);
        assert.equal(seats[1].dataset.crewKind, kind);
        assert.equal(seats[1].querySelector(".deputy-crew-label").textContent, label);
    }
});

test("secondary list copies full names or only selected columns for MAX in filtered row order", async () => {
    const document = new DocumentStub();
    const add = (parent, tag, attrs) => parent.appendChild(new ElementStub(tag, attrs));
    const opener = add(document.body, "button", {"data-open-secondary": ""});
    const dialog = add(document.body, "dialog", {id: "deputy-secondary"});
    dialog.showModal = () => { dialog.open = true; };
    dialog.close = () => { dialog.open = false; dialog.dispatchEvent({type: "close"}); };
    add(dialog, "button", {"data-secondary-close": ""});
    add(dialog, "button", {"data-secondary-retry": ""});
    add(dialog, "p", {role: "status"});
    const filters = add(dialog, "div");
    filters.className = "deputy-newcomer-filters";
    const groups = ["all", "trainee", "assistant"].map(kind => {
        const button = add(filters, "button", {"data-kind": kind});
        button.dataset.kind = kind;
        add(button, "strong");
        return button;
    });
    const shift = add(filters, "select", {"data-secondary-shift": ""});
    const copy = add(filters, "button", {"data-secondary-copy": ""});
    const copied = add(copy, "span", {"data-secondary-copied": ""});
    const manual = add(dialog, "label");
    manual.className = "deputy-secondary-manual";
    const field = add(manual, "textarea");
    let selected;
    field.focus = () => {};
    field.select = () => { selected = field.value; };
    const writes = [];
    const clipboard = {writeText: async text => { writes.push(text); }};
    const download = add(filters, "a", {"data-secondary-download": ""});
    const list = add(dialog, "div");
    list.className = "deputy-newcomer-list";
    const columns = ["full_name", "label", "machine", "shift_label"].map(value => {
        const input = add(list, "input", {"data-secondary-column": ""});
        input.value = value;
        input.checked = value === "full_name";
        return input;
    });
    const selectColumns = (...values) => {
        for (const column of columns) {
            column.checked = values.includes(column.value);
            column.dispatchEvent({type: "change"});
        }
    };
    const rows = add(list, "div", {"data-secondary-rows": ""});
    const seats = [
        {id: 21, full_name: "  Тестов-Юдин  Иван Иванович", kind: "trainee", role: "crew_bus", shift: "day",
            label: "Стажёр", machine: "Автобус № 3", shift_label: "День"},
        {id: 22, full_name: "Озёров Пётр\nАндреевич ", kind: "assistant", role: "excavator_operator", shift: "night",
            label: "Помощник", machine: "Экскаватор № 5", shift_label: "Ночь"},
        {id: 23, full_name: "Озёров Илья", kind: "trainee", role: "driver", shift: "day",
            label: "Стажёр", machine: "Самосвал № 7", shift_label: "День"}
    ];
    const window = {}, calls = [];
    const file = path.join(__dirname, "..", "deputy-secondary-crew.js");
    const fetch = async (url, opts) => {
        calls.push([url, opts.method || "GET"]);
        return {ok: true, json: async () => ({access_id: 3, rows: seats})};
    };
    vm.runInNewContext(fs.readFileSync(file, "utf8"), {
        window, document, fetch, location: {origin: "https://localhost"}, URL, AbortController,
        navigator: {clipboard}, setTimeout: () => 1, clearTimeout() {},
    });
    let hit;
    const ui = {root: document.body, accessId: "3", secondaryUrl: () => "/plans/7/secondary/"};
    window.deputySecondaryCrew(ui, (person, place) => { hit = [person.id, place.role, place.shift]; }, () => false);
    opener.dispatchEvent({type: "click"});
    await flushPromises();
    assert.deepEqual(groups.map(button => button.querySelector("strong").textContent), [3, 2, 1]);
    copy.dispatchEvent({type: "click"});
    await flushPromises();
    assert.deepEqual(writes, ["Тестов-Юдин Иван Иванович\nОзёров Пётр Андреевич\nОзёров Илья"]);
    assert.equal(copied.textContent, "Скопировано · 3");
    groups[1].dispatchEvent({type: "click"});
    assert.equal(copied.textContent, "");
    copy.dispatchEvent({type: "click"});
    await flushPromises();
    assert.equal(writes[1], "Тестов-Юдин Иван Иванович\nОзёров Илья");
    groups[2].dispatchEvent({type: "click"});
    shift.value = "day";
    shift.dispatchEvent({type: "change"});
    assert.equal(rows.childElementCount, 0);
    assert.equal(download.hidden, true);
    assert.equal(copy.hidden, true);
    copy.dispatchEvent({type: "click"});
    assert.equal(writes.length, 2);
    shift.value = "night";
    shift.dispatchEvent({type: "change"});
    assert.equal(rows.childElementCount, 1);
    assert.equal(download.hidden, false);
    assert.equal(download.href, "https://localhost/plans/7/secondary/?format=xlsx&kind=assistant&shift=night");
    assert.equal(copy.hidden, false);
    copy.dispatchEvent({type: "click"});
    await flushPromises();
    assert.equal(writes[2], "Озёров Пётр Андреевич");
    selectColumns();
    assert.equal(copy.disabled, true);
    assert.equal(copied.textContent, "");
    copy.dispatchEvent({type: "click"});
    assert.equal(writes.length, 3);
    selectColumns("shift_label", "machine");
    assert.equal(copy.disabled, false);
    copy.dispatchEvent({type: "click"});
    await flushPromises();
    assert.equal(writes[3], "Экскаватор № 5 · Ночь");
    selectColumns("full_name", "machine", "label", "shift_label");
    clipboard.writeText = async () => { throw Error("denied"); };
    copy.dispatchEvent({type: "click"});
    await flushPromises();
    assert.equal(copied.textContent, "");
    assert.equal(manual.hidden, false);
    assert.equal(selected, "Озёров Пётр Андреевич · Помощник · Экскаватор № 5 · Ночь");
    selectColumns("label");
    assert.equal(manual.hidden, true);
    assert.equal(field.value, "");
    let rejectWrite;
    clipboard.writeText = () => new Promise((_, reject) => { rejectWrite = reject; });
    copy.dispatchEvent({type: "click"});
    selectColumns("full_name");
    rejectWrite(Error("denied"));
    await flushPromises();
    assert.equal(manual.hidden, true);
    assert.equal(download.href, "https://localhost/plans/7/secondary/?format=xlsx&kind=assistant&shift=night");
    rows.children[0].dispatchEvent({type: "click"});
    assert.equal(manual.hidden, true);
    assert.equal(field.value, "");
    assert.deepEqual(hit, [22, "excavator_operator", "night"]);
    assert.equal(dialog.open, false);
    assert.deepEqual(calls, [["/plans/7/secondary/", "GET"]]);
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

test("phone ignores taps on the seat background and saves an empty seat only after confirmation", async () => {
    const saved = [];
    const phone = phoneStub({saved: (node) => saved.push(node)});
    const runtime = createDeputyRuntime({locked: false, phone});
    const {board, confirmation, employeeList, fetchCalls} = runtime;
    const select = employeeList.querySelector("[data-seat-select]");
    const seat = board.querySelector('[data-seat-key="day:primary"]');
    select.dispatchEvent({type: "click", detail: 1});
    seat.dispatchEvent({type: "click", detail: 1});
    assert.equal(select.getAttribute("aria-pressed"), "true");
    assert.equal(confirmation.open, false);
    assert.equal(fetchCalls.length, 0);

    seat.querySelector(".deputy-slot-action").dispatchEvent({type: "click"});
    assert.equal(confirmation.open, true);
    const outcome = confirmation.querySelector(".deputy-seat-outcome");
    assert.equal(outcome.querySelector("strong").textContent, "Иванов Иван");
    assert.match(outcome.querySelector("span").textContent, /501.*День/);
    assert.equal(fetchCalls.length, 0);
    assert.equal(saved.length, 0);

    const submit = confirmation.querySelector("[data-seat-confirm-submit]");
    submit.dispatchEvent({type: "click"});
    await flushPromises();
    assert.equal(confirmation.open, false);
    submit.dispatchEvent({type: "click"});
    assert.equal(fetchCalls.length, 1);
    assert.equal(fetchCalls[0].url, planningPayload().endpoints.slot);
    assert.equal(fetchCalls[0].init.method, "POST");
    assert.equal(saved.length, 1);
    assert.equal(saved[0], board.querySelector('[data-seat-key="day:primary"]'));
    assert.deepEqual(JSON.parse(fetchCalls[0].init.body), {
        plan_id: 7, expected_version: 1, equipment_id: 501,
        shift_type: "day", employee_id: 101, position: "primary",
    });
});

test("phone cancellation restores the previous view and never moves the selected driver", () => {
    const previous = {panel: "people", query: "Иванов", list: 60, top: 100};
    const restored = [];
    const phone = phoneStub({startPick: () => previous, restore: (view) => restored.push(view)});
    const runtime = createDeputyRuntime({locked: false, phone, payload: planningPayload({assigned: true})});
    const {root, board, confirmation, fetchCalls} = runtime;
    const source = board.querySelector('[data-seat-key="day:primary"]');
    source.querySelector("[data-seat-select]").dispatchEvent({type: "click", detail: 1});
    const filter = root.querySelector("[data-seat-machine-filter]");
    filter.value = "502";
    filter.dispatchEvent({type: "input"});
    assert.equal(board.querySelector('[data-equipment-id="501"]').hidden, true);
    root.querySelector("[data-seat-cancel]").dispatchEvent({type: "click"});
    assert.deepEqual(restored, [previous]);
    assert.equal(filter.value, "");
    assert.equal(root.querySelector("[data-seat-guide]").hidden, true);
    assert.equal(board.querySelector('[data-equipment-id="501"]').hidden, false);
    assert.equal(source.getAttribute("data-search-employee"), "101");
    assert.equal(confirmation.open, false);

    source.querySelector("[data-seat-select]").dispatchEvent({type: "click", detail: 1});
    const night = board.querySelector('[data-seat-key="night:primary"]');
    night.querySelector(".deputy-slot-action").dispatchEvent({type: "click"});
    assert.equal(confirmation.open, true);
    assert.equal(restored.length, 1);
    confirmation.querySelector("[data-seat-confirm-cancel]").dispatchEvent({type: "click"});
    assert.deepEqual(restored, [previous, previous]);
    assert.equal(fetchCalls.length, 0);
});

test("phone transfer keeps the source machine and shift and rechecks edit access before saving", async () => {
    const savedPayload = planningPayload({assigned: true, version: 2});
    const day = savedPayload.rows[0].slots[0];
    savedPayload.rows[1].slots = [
        {...day, employee: null},
        {...savedPayload.rows[0].slots[1], employee: day.employee},
    ];
    day.employee = null;
    for (const locked of [false, true]) {
        const runtime = createDeputyRuntime({
            locked: false, phone: phoneStub(), payload: planningPayload({assigned: true}), savedPayload,
        });
        const {board, confirmation, fetchCalls} = runtime;
        board.querySelector("[data-seat-select]").dispatchEvent({type: "click", detail: 1});
        const machine = board.querySelector('[data-equipment-id="502"]');
        const night = machine.querySelector('[data-seat-key="night:primary"]');
        night.querySelector(".deputy-slot-action").dispatchEvent({type: "click"});
        assert.equal(confirmation.open, true);
        assert.equal(fetchCalls.length, 0);
        runtime.setLocked(locked);
        confirmation.querySelector("[data-seat-confirm-submit]").dispatchEvent({type: "click"});
        await flushPromises();
        assert.equal(fetchCalls.length, locked ? 0 : 1);
        const assigned = board.querySelector('[data-search-employee="101"]');
        assert.equal(assigned.getAttribute("data-search-equipment"), locked ? "501" : "502");
        assert.equal(assigned.getAttribute("data-search-shift"), locked ? "day" : "night");
        if (!locked) {
            assert.deepEqual(JSON.parse(fetchCalls[0].init.body), {
                plan_id: 7, expected_version: 1, employee_id: 101, position: "primary",
                source_equipment_id: 501, source_shift_type: "day", equipment_id: 502, shift_type: "night",
            });
        }
    }
});

test("phone candidate search previews a night transfer and cancel discards the pending change", () => {
    const payload = planningPayload({assigned: true});
    payload.rows[0].slots[1].label = "Вторая смена";
    const runtime = createDeputyRuntime({locked: false, phone: phoneStub(), payload});
    const {board, candidates, confirmation, fetchCalls} = runtime;
    const search = candidates.querySelector("[data-candidate-search]");
    search.focus = () => assert.fail("opening the picker must leave the phone keyboard closed");
    const seat = board.querySelector('[data-seat-key="night:primary"]');
    seat.querySelector(".deputy-slot-action").dispatchEvent({type: "click"});
    assert.equal(candidates.open, true);
    assert.match(candidates.querySelector("[data-candidate-context]").textContent, /501.*Ночь/);
    search.value = "Иванов";
    search.dispatchEvent({type: "input"});
    candidates.querySelector(".deputy-candidate").dispatchEvent({type: "click"});
    assert.equal(candidates.open, false);
    assert.equal(confirmation.open, true);
    assert.match(confirmation.querySelector(".deputy-seat-outcome").querySelector("span").textContent, /501.*Ночь/);
    confirmation.querySelector("[data-seat-confirm-cancel]").dispatchEvent({type: "click"});
    assert.equal(confirmation.open, false);
    confirmation.querySelector("[data-seat-confirm-submit]").dispatchEvent({type: "click"});
    assert.equal(fetchCalls.length, 0);
    assert.equal(board.querySelector('[data-seat-key="day:primary"]').getAttribute("data-search-employee"), "101");
});

const reserveDay = "2026-07-26";
const reserveLink = "https://localhost/deputy-mining-manager/?role=driver"
    + "&replace_equipment=501&replace_shift=day&replace_person=101&replace_date=" + reserveDay + "#reserve-105";

function reservePayload() {
    const payload = planningPayload({assigned: true});
    payload.plan.work_date = reserveDay;
    payload.brigades = ["1", "2"];
    payload.rows[0].slots[0].employee.in_deputy_watch = true;
    payload.employees = [
        {id: 102, full_name: "Антонов Михаил", in_deputy_watch: true},
        {id: 103, full_name: "Другая Вахта", is_reserve: true, in_deputy_watch: false},
        {id: 104, full_name: "Только Помощник", is_reserve: true, in_deputy_watch: true, eligible_positions: ["secondary"]},
        {id: 105, full_name: "Яковлев Антон", is_reserve: true, in_deputy_watch: true, position_label: "Водитель"},
    ];
    return payload;
}

test("replacement puts eligible reserves first and keeps the watch, job and name filters", () => {
    for (const phone of [undefined, phoneStub()]) {
        const {board, candidates, confirmation, fetchCalls} = createDeputyRuntime({
            payload: reservePayload(), locked: false, phone, currentDate: reserveDay,
        });
        board.querySelector(".deputy-slot-edit").dispatchEvent({type: "click"});
        const people = () => candidates.querySelectorAll(".deputy-candidate");
        assert.deepEqual(people().map(button => button.querySelector("strong").textContent),
            ["Яковлев Антон", "Антонов Михаил", "Иванов Иван"]);
        assert.equal(people()[0].querySelector("small").textContent, "Резерв · Водитель");
        const search = candidates.querySelector("[data-candidate-search]");
        search.value = "антонов";
        search.dispatchEvent({type: "input"});
        assert.equal(people().length, 1);
        assert.equal(people()[0].querySelector("strong").textContent, "Антонов Михаил");
        search.value = "";
        search.dispatchEvent({type: "input"});
        people()[0].dispatchEvent({type: "click"});
        assert.equal(confirmation.open, true);
        confirmation.querySelector("[data-seat-confirm-cancel]").dispatchEvent({type: "click"});
        assert.equal(fetchCalls.length, 0);
    }
});

test("reserve links wait for app readiness, show both people and cancel without changing the crew", () => {
    const runtime = createDeputyRuntime({payload: reservePayload(), currentDate: reserveDay, href: reserveLink});
    const {board, confirmation, fetchCalls, window} = runtime;
    assert.equal(confirmation.open, false);
    runtime.setLocked(false);
    window.dispatchEvent({type: "app-pwa-contract-state"});
    assert.equal(confirmation.open, true);
    const outcomes = confirmation.querySelectorAll(".deputy-seat-outcome");
    assert.deepEqual(outcomes.map(row => row.querySelector("strong").textContent), ["Яковлев Антон", "Иванов Иван"]);
    assert.match(outcomes[0].querySelector("span").textContent, /501.*День.*Водител/);
    assert.match(confirmation.querySelector(".deputy-seat-write-note").textContent, /черновике.*останется в резерве/);
    assert.equal(window.location.href, reserveLink.split("&replace_")[0]);
    confirmation.querySelector("[data-seat-confirm-cancel]").dispatchEvent({type: "click"});
    confirmation.querySelector("[data-seat-confirm-submit]").dispatchEvent({type: "click"});
    assert.equal(fetchCalls.length, 0);
    assert.equal(board.querySelector('[data-seat-key="day:primary"]').getAttribute("data-search-employee"), "101");
});

test("manual confirmation of a night replacement posts exactly one guarded draft change", async () => {
    const payload = reservePayload();
    const [day, night] = payload.rows[0].slots;
    night.employee = day.employee;
    day.employee = null;
    const {confirmation, fetchCalls} = createDeputyRuntime({
        payload, locked: false, currentDate: reserveDay, phone: phoneStub(),
        href: reserveLink.replace("shift=day", "shift=night"),
    });
    assert.equal(fetchCalls.length, 0);
    assert.equal(confirmation.open, true);
    const submit = confirmation.querySelector("[data-seat-confirm-submit]");
    submit.dispatchEvent({type: "click"});
    submit.dispatchEvent({type: "click"});
    await flushPromises();
    assert.equal(fetchCalls.length, 1);
    assert.equal(fetchCalls[0].url, payload.endpoints.slot);
    assert.deepEqual(JSON.parse(fetchCalls[0].init.body), {
        plan_id: 7, expected_version: 1, equipment_id: 501, shift_type: "night", employee_id: 105,
        position: "primary", replace_person: 101, replace_date: reserveDay,
    });
});

test("an extension expiring while the reserve confirmation is open blocks the draft change", () => {
    const payload = reservePayload();
    const deadline = "2026-07-27T07:00:00+10:00";
    let now = Date.parse(deadline) - 1000;
    Object.assign(payload.employees[3], {
        in_deputy_watch: false, extension_until: "26.07.2026", extension_expires_at: deadline,
    });
    const {confirmation, fetchCalls} = createDeputyRuntime({
        payload, locked: false, currentDate: reserveDay, href: reserveLink, Date: {now: () => now, parse: Date.parse},
    });
    assert.equal(confirmation.open, true);
    now += 1000;
    confirmation.querySelector("[data-seat-confirm-submit]").dispatchEvent({type: "click"});
    assert.equal(fetchCalls.length, 0);
});

test("employee transfer clears and hides shift and work on reserve, preserving the removal warning", async () => {
    const payload = reservePayload();
    payload.endpoints.off_equipment_transfer = "/deputy-mining-manager/off-equipment/transfer/";
    let form, removal, submit;
    const runtime = createDeputyRuntime({
        payload, locked: false,
        setupDocument(document) {
            form = appendRootNode(document, "data-record-duty-form", "form");
            form.reset = () => {};
            form.elements = {status: {value: ""}};
            for (const name of ["shift_type", "location"]) {
                const label = form.appendChild(new ElementStub("label"));
                const field = label.appendChild(new ElementStub(name === "location" ? "input" : "select"));
                field.closest = () => label;
                form.elements[name] = field;
            }
            appendRootNode(document, "data-record-duty-prompt");
            appendRootNode(document, "data-record-duty-error");
            removal = appendRootNode(document, "data-record-duty-removal");
            form.appendChild(new ElementStub("small", {"data-duty-shift-hint": ""}));
            form.appendChild(new ElementStub("small", {"data-duty-location-hint": ""}));
            submit = form.appendChild(new ElementStub("button", {type: "submit"}));
        },
        FormData: class {
            constructor(node) { this.fields = node.elements; }
            get(name) { return this.fields[name].disabled ? null : this.fields[name].value; }
        },
    });
    runtime.hooks.prepareRecordDuty(101, "day");
    const setStatus = value => {
        form.elements.status.value = value;
        form.dispatchEvent({type: "input"});
    };
    setStatus("other_work");
    assert.equal(submit.disabled, true);
    assert.equal(form.elements.shift_type.value, "day");
    form.elements.location.value = "Мастерская";
    setStatus("reserve");
    for (const field of [form.elements.shift_type, form.elements.location]) {
        assert.equal(field.parentNode.hidden, true);
        assert.equal(field.disabled, true);
        assert.equal(field.value, "");
    }
    assert.equal(removal.hidden, false);
    assert.equal(submit.disabled, false);
    setStatus("other_work");
    assert.equal(form.elements.location.parentNode.hidden, false);
    assert.equal(submit.disabled, true);
    setStatus("reserve");
    form.dispatchEvent({type: "submit", preventDefault() {}});
    await flushPromises();
    assert.equal(runtime.fetchCalls.length, 1);
    assert.deepEqual(JSON.parse(runtime.fetchCalls[0].init.body), {
        plan_id: 7, expected_plan_version: 1, work_date: reserveDay,
        employee_id: 101, status: "reserve", shift_type: "", location: "",
    });
});

test("stale, unavailable or mismatched reserve links never assign to a vacant or different seat", () => {
    const scenarios = [
        options => {options.currentDate = "2026-07-27";},
        options => {options.payload.plan.work_date = "2026-07-27";},
        options => {options.payload.plan.housing_preparation = 7;},
        options => {options.payload.plan.watch_read_only = true;},
        options => {options.payload.plan.editable = false;},
        options => {options.payload.rows[0].slots[0].employee = null;},
        options => {options.payload.rows[0].slots[0].employee.in_deputy_watch = false;},
        options => {options.payload.rows[0].slots[0].reported_name = "Фактический работник";},
        options => {options.payload.employees[3].busy = true;},
        options => {options.href = reserveLink.replace("person=101", "person=102");},
        options => {options.href = reserveLink.replace("shift=day", "shift=night");},
        options => {options.href = reserveLink.replace("equipment=501", "equipment=999");},
        options => {options.href = reserveLink.replace("#reserve", "&replace_person=101#reserve");},
        options => {options.href = reserveLink.replace("#reserve", "&date=2026-07-27#reserve");},
        options => {options.href = reserveLink.replace("role=driver", "role=crew_bus");},
        ...[102, 103, 104, 999].map(id => options => {options.href = reserveLink.replace("105", id);}),
    ];
    for (const change of scenarios) {
        const options = {payload: reservePayload(), locked: false, currentDate: reserveDay, href: reserveLink};
        change(options);
        const {confirmation, fetchCalls} = createDeputyRuntime(options);
        assert.equal(confirmation.open, false, options.href);
        assert.equal(fetchCalls.length, 0, options.href);
    }
});

test("tractor search offers the truck driver's previous seat only by name, then asks before staging", async () => {
    for (const phone of [undefined, phoneStub()]) {
        for (const cancel of [true, false]) {
            const payload = planningPayload();
            payload.brigades = ["3", "4"];
            payload.role.code = "crew_tractor";
            payload.rows[0].equipment.label = "53";
            payload.booked_drivers = [
                {id: 102, full_name: "Ширяев К.В.", in_deputy_watch: true, assigned_label: "Самосвал №54, ночь",
                    truck_move: "from-truck"},
                {id: 103, full_name: "Ширяев А.А.", in_deputy_watch: false, assigned_label: "Самосвал №15, день"},
            ];
            const {board, candidates, confirmation, fetchCalls} = createDeputyRuntime({locked: false, phone, payload});
            board.querySelector('[data-seat-key="night:primary"]').querySelector(".deputy-slot-action")
                .dispatchEvent({type: "click"});
            assert.equal(candidates.querySelectorAll(".deputy-candidate").length, 0);
            const search = candidates.querySelector("[data-candidate-search]");
            search.value = "ширяев";
            search.dispatchEvent({type: "input"});
            const results = candidates.querySelectorAll(".deputy-candidate");
            assert.equal(results.length, 1);
            assert.equal(results[0].querySelector(".deputy-factual-action").textContent, "Пересадить");
            results[0].dispatchEvent({type: "click"});
            assert.equal(confirmation.open, true);
            assert.equal(fetchCalls.length, 0);
            assert.match(confirmation.querySelector(".deputy-seat-outcome").querySelector("span").textContent,
                /Самосвал №54, ночь → .*53/);
            if (cancel) confirmation.querySelector("[data-seat-confirm-cancel]").dispatchEvent({type: "click"});
            confirmation.querySelector("[data-seat-confirm-submit]").dispatchEvent({type: "click"});
            await flushPromises();
            assert.equal(fetchCalls.length, cancel ? 0 : 1);
            if (!cancel) assert.deepEqual(JSON.parse(fetchCalls[0].init.body), {
                plan_id: 7, expected_version: 1, equipment_id: 501, shift_type: "night",
                employee_id: 102, position: "primary", truck_move: "from-truck",
            });
        }
    }
});

function otherSpecializationPicker({phone, occupied = false, missing = false} = {}) {
    const payload = planningPayload({assigned: occupied});
    payload.brigades = ["3", "4"];
    const normal = occupied ? payload.rows[0].slots[0].employee : payload.employees[0];
    normal.in_deputy_watch = true;
    normal.full_name = "Фёдоров Иван";
    payload.factual_candidates = [{
        id: 102, full_name: "Фёдоров Борис", in_deputy_watch: true,
        specialization_name: missing ? "" : "Водитель КДМ",
        specialization_issue: missing ? "Специализация не указана" : "Специализация отличается",
    }, {
        id: 103, full_name: "Фёдоров Другой", in_deputy_watch: false,
    }];
    const runtime = createDeputyRuntime({locked: false, phone, payload});
    const seat = runtime.board.querySelector(occupied ? '[data-seat-key="day:primary"]' : '[data-seat-key="night:primary"]');
    seat.querySelector(".deputy-slot-action").dispatchEvent({type: "click"});
    return runtime;
}

test("surname search enables a mismatched primary candidate with a separate factual confirmation", async () => {
    for (const phone of [undefined, phoneStub()]) {
        const {candidates, confirmation, fetchCalls} = otherSpecializationPicker({phone});
        const search = candidates.querySelector("[data-candidate-search]");
        const toggle = candidates.querySelector("[data-factual-candidates-control]");
        assert.equal(toggle.hidden, false);
        assert.equal(candidates.querySelectorAll(".deputy-candidate").length, 1);
        search.value = "федо";
        search.dispatchEvent({type: "input"});
        assert.equal(toggle.hidden, true);
        const results = candidates.querySelectorAll(".deputy-candidate");
        assert.equal(results.length, 2);
        const target = results.find(item => item.querySelector(".deputy-factual-action"));
        assert.equal(target.querySelector("strong").textContent, "Фёдоров Борис");
        assert.equal(target.disabled, false);
        target.dispatchEvent({type: "click"});
        assert.equal(confirmation.open, true);
        assert.equal(fetchCalls.length, 0);
        const note = confirmation.querySelector(".deputy-factual-notice");
        assert.match(note.querySelector("strong").textContent, /Специализация отличается/);
        assert.match(note.querySelector("span").textContent, /Водитель КДМ/);
        assert.match(confirmation.querySelector(".deputy-seat-write-note").textContent, /в приложении/);
        assert.equal(confirmation.querySelector(".deputy-factual-transfer"), null);
        const submit = confirmation.querySelector("[data-seat-confirm-submit]");
        submit.dispatchEvent({type: "click"});
        submit.dispatchEvent({type: "click"});
        await flushPromises();
        assert.equal(fetchCalls.length, 1);
        assert.deepEqual(JSON.parse(fetchCalls[0].init.body), {
            plan_id: 7, expected_version: 1, equipment_id: 501,
            shift_type: "night", employee_id: 102, position: "primary", factual: true,
        });
    }
});

test("including other specializations keeps the normal candidate and never downgrades their assignment", async () => {
    const {candidates, confirmation, fetchCalls} = otherSpecializationPicker();
    const toggle = candidates.querySelector("[data-factual-candidates]");
    toggle.checked = true;
    toggle.dispatchEvent({type:"change"});
    const results = candidates.querySelectorAll(".deputy-candidate");
    assert.equal(results.length, 2);
    results.find(item => item.querySelector("strong").textContent === "Фёдоров Иван").dispatchEvent({type: "click"});
    await flushPromises();
    assert.equal(confirmation.open, false);
    assert.equal(fetchCalls.length, 1);
    const body = JSON.parse(fetchCalls[0].init.body);
    assert.equal(body.employee_id, 101);
    assert.equal(body.factual, undefined);
});

test("factual replacement shows both people and missing specialization, cancel makes no request", () => {
    const {candidates, confirmation, fetchCalls} = otherSpecializationPicker({occupied: true, missing: true});
    const search = candidates.querySelector("[data-candidate-search]");
    search.value = "Фёдоров Борис";
    search.dispatchEvent({type:"input"});
    candidates.querySelector(".deputy-candidate").dispatchEvent({type: "click"});
    const rows = confirmation.querySelectorAll(".deputy-seat-outcome");
    assert.deepEqual(rows.map(row => row.querySelector("strong").textContent), ["Фёдоров Борис", "Фёдоров Иван"]);
    assert.match(confirmation.querySelector(".deputy-factual-notice").querySelector("strong").textContent, /не указана/);
    confirmation.querySelector("[data-seat-confirm-cancel]").dispatchEvent({type:"click"});
    confirmation.querySelector("[data-seat-confirm-submit]").dispatchEvent({type:"click"});
    assert.equal(fetchCalls.length, 0);
});

test("desktop with the phone layout inactive still assigns an empty seat immediately", async () => {
    const phone = phoneStub({active: false});
    const runtime = createDeputyRuntime({locked: false, phone});
    runtime.employeeList.querySelector("[data-seat-select]").dispatchEvent({type: "click", detail: 1});
    const seat = runtime.board.querySelector('[data-seat-key="day:primary"]');
    seat.querySelector(".deputy-slot-action").dispatchEvent({type: "click"});
    await flushPromises();
    assert.equal(runtime.confirmation.open, false);
    assert.equal(runtime.fetchCalls.length, 1);
    assert.ok(runtime.board.querySelector(".deputy-slot-person"));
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
