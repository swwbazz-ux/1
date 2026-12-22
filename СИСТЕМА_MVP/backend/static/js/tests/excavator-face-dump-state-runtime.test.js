"use strict";

const {excavatorScreenSource} = require("./excavator-screen-source");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

test("an older worker gets one guarded retry when the open server build returns", () => {
    let calls = 0, listener;
    const window = {
        addEventListener: (_, fn) => { listener = fn; },
        AppPwaContractGuard: {retryRecovery: async () => { calls++; }}
    };
    const js = fs.readFileSync(path.join(__dirname, "../excavator-work-runtime-v1.js"), "utf8");
    vm.runInNewContext(js.slice(js.indexOf("var retriedRestoredWorker"), js.indexOf("function readExcavatorViewportMetrics")), {window});
    const shell = n => ({shellVersion: "excavator-mobile-shell-v" + n});
    const send = changes => listener({detail: {
        locked:true, serverMatches:true, javascriptMatches:true, update:{exhausted:true},
        serviceWorker:shell(285), expected:shell(288), ...changes
    }});
    send({serverUnavailable:true});
    send({serverMatches:false});
    send({serviceWorker:shell(289)});
    send({javascriptMatches:false});
    send({update:{exhausted:false}});
    assert.equal(calls, 0);
    send({});
    send({});
    assert.equal(calls, 1);
    send({ready:true, locked:false});
    send({});
    assert.equal(calls, 2);
});

const FACE_CSS_PATH = path.resolve(
    __dirname,
    "..",
    "..",
    "css",
    "mobile-face-unified-v1.css"
);
const TEMPLATE_SOURCE = excavatorScreenSource().replace(/\r\n?/g, "\n");
const FACE_CSS_SOURCE = fs.readFileSync(FACE_CSS_PATH, "utf8");


function extractBraceBlock(source, signature, label, fromIndex = 0) {
    const start = source.indexOf(signature, fromIndex);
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
            if (escaped) escaped = false;
            else if (character === "\\") escaped = true;
            else if (character === quote) quote = "";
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
        if (character === "{") depth += 1;
        if (character === "}") {
            depth -= 1;
            if (depth === 0) return source.slice(start, index + 1);
        }
    }
    assert.fail(`${label} closing brace was not found.`);
}


function extractDumpStateSource() {
    const startMarker =
        '    var dumpChoiceButtons = Array.prototype.slice.call(shell.querySelectorAll("[data-eo-dump-select]"));';
    const endMarker = "    function snapshotTruckCard(card)";
    const start = TEMPLATE_SOURCE.indexOf(startMarker);
    const end = TEMPLATE_SOURCE.indexOf(endMarker, start);
    assert.notEqual(start, -1, "Production dump-state start marker was not found.");
    assert.notEqual(end, -1, "Production dump-state end marker was not found.");
    return TEMPLATE_SOURCE.slice(start, end);
}


class FakeClassList {
    constructor(names = []) {
        this.names = new Set(names);
    }

    add(name) {
        this.names.add(name);
    }

    remove(name) {
        this.names.delete(name);
    }

    contains(name) {
        return this.names.has(name);
    }

    toggle(name, force) {
        const enabled = force === undefined ? !this.names.has(name) : Boolean(force);
        if (enabled) this.names.add(name);
        else this.names.delete(name);
        return enabled;
    }
}


class FakeElement {
    constructor({classes = [], dataset = {}, value = ""} = {}) {
        this.attributes = new Map();
        this.classList = new FakeClassList(classes);
        this.dataset = {...dataset};
        this.disabled = false;
        this.textContent = "";
        this.value = value;
    }

    getAttribute(name) {
        return this.attributes.has(name) ? this.attributes.get(name) : null;
    }

    setAttribute(name, value) {
        this.attributes.set(name, String(value));
    }
}


function dumpButton(id, name, {persisted = false, selected = false} = {}) {
    return new FakeElement({
        classes: selected ? ["is-selected"] : [],
        dataset: {
            eoDumpName: name,
            eoDumpPersisted: persisted ? "true" : "false",
            eoDumpSelect: String(id),
        },
    });
}


function createRuntime({refreshResult = true} = {}) {
    const points = [
        dumpButton(1, "Буферный склад", {persisted: true, selected: true}),
        dumpButton(2, "ККД"),
        dumpButton(3, "Отвал"),
    ];
    const applySettings = new FakeElement({
        dataset: {
            eoSettingsApplied: "false",
            eoSettingsAvailable: "true",
        },
    });
    applySettings.querySelector = () => null;
    const rockSelect = new FakeElement({value: "7"});
    const horizonInput = new FakeElement({value: "75"});
    const blockInput = new FakeElement({value: "52"});
    const faceControls = [rockSelect, horizonInput, blockInput];
    const faceScreen = new FakeElement();
    const faceContent = new FakeElement({dataset: {eoFaceSettingsAvailable: "true"}});
    const dumpPointsInput = new FakeElement();
    const dumpInput = new FakeElement({value: "1"});
    const shell = {
        dataset: {},
        querySelector(selector) {
            const controls = {
                "[data-eo-apply-settings]": applySettings,
                "[data-eo-rock-select]": rockSelect,
                "[data-eo-face-horizon]": horizonInput,
                "[data-eo-face-block]": blockInput,
            };
            return controls[selector] || null;
        },
        querySelectorAll(selector) {
            if (selector === "[data-eo-dump-select]") return points;
            if (selector === "[data-eo-loading-source], [data-eo-face-horizon], [data-eo-face-block], [data-eo-rock-select]") {
                return faceControls;
            }
            assert.fail(`Unexpected production selector: ${selector}`);
        },
    };
    const notices = [];
    const activatedTabs = [];
    const refreshCalls = [];
    const sandbox = {
        context: {localRecounts: []},
        refreshLocalShiftFact() { sandbox.context.localRecounts.push(Array.from(sandbox.context.persistedIds())); },
        guidedStart: false,
        guidedSettingsSaved: null,
        needsFaceConfirmation: () => false,
        rememberExcavatorTab() {},
        shell,
        faceScreen,
        faceContent,
        dumpPointsInput,
        dumpInput,
        applySettings,
        ids: ["1"],
        window: {},
        showExcavatorNotice(message) {
            notices.push(message);
        },
        playExcavatorSound() {
            return Promise.resolve(true);
        },
        playExcavatorVoice() {
            return Promise.resolve(true);
        },
        setApplySettingsLabel(text) {
            applySettings.textContent = text;
        },
        refreshExcavatorWorkFromServer(options) {
            refreshCalls.push(options || {});
            return Promise.resolve(refreshResult);
        },
        activateTab(tab) {
            shell.dataset.eoActiveTab = tab;
            activatedTabs.push(tab);
        },
    };

    vm.runInNewContext(
        `
        ${extractDumpStateSource()}
        context.render = renderDumpChoiceStates;
        context.toggle = toggleDumpChoice;
        context.selectedIds = selectedDumpPointIds;
        context.persistedIds = function () { return Object.keys(persistedDumpPointIds).sort(); };
        context.setPending = setFaceSettingsPending;
        context.success = applyLocalFaceContext;
        `,
        sandbox,
        {filename: "templates/trips/excavator_work.html#face-dump-state"}
    );

    return {
        ...sandbox.context,
        activatedTabs,
        applySettings,
        dumpInput,
        dumpPointsInput,
        notices,
        points,
        refreshCalls,
        shell,
    };
}


function assertState(button, expected) {
    assert.equal(button.dataset.eoDumpState, expected.state);
    assert.equal(button.classList.contains("is-selected"), expected.selected);
    assert.equal(button.classList.contains("is-dump-applied"), expected.applied);
    assert.equal(button.classList.contains("is-dump-pending"), expected.pendingAdd);
    assert.equal(button.classList.contains("is-dump-pending-remove"), expected.pendingRemove);
    assert.equal(button.getAttribute("aria-pressed"), expected.selected ? "true" : "false");
}


test("Face dump choices distinguish applied, pending-add and pending-remove states", () => {
    const runtime = createRuntime();
    const [applied, added] = runtime.points;

    assertState(applied, {
        state: "applied",
        selected: true,
        applied: true,
        pendingAdd: false,
        pendingRemove: false,
    });
    assert.match(applied.getAttribute("aria-label"), /Активная точка разгрузки/);

    runtime.toggle(added);
    assertState(added, {
        state: "pending-add",
        selected: true,
        applied: false,
        pendingAdd: true,
        pendingRemove: false,
    });
    assert.match(added.getAttribute("aria-label"), /Будет добавлена после применения/);

    runtime.toggle(applied);
    assertState(applied, {
        state: "pending-remove",
        selected: false,
        applied: false,
        pendingAdd: false,
        pendingRemove: true,
    });
    assert.match(applied.getAttribute("aria-label"), /Будет отключена после применения/);
    assert.deepEqual(Array.from(runtime.selectedIds()), ["2"]);
    assert.equal(runtime.dumpPointsInput.value, "2");
    assert.deepEqual(runtime.notices, []);
});


test("Local work grid follows dispatch order immediately and retains pending truck queues", () => {
    const runtime = createRuntime();
    const card = id => ({dataset: {eoDumpTarget: id}, querySelector: () => null});
    const queue = card("3");
    const regular = card("1");
    const added = card("2");
    const grid = {
        children: [regular, queue, added],
        classList: new FakeClassList(),
        querySelector(selector) {
            return this.children.find(el => selector === '[data-eo-dump-target="' + el.dataset.eoDumpTarget + '"]');
        },
        querySelectorAll() { return this.children.filter(el => !el.hidden); },
        insertBefore(el, before) {
            this.children.splice(this.children.indexOf(el), 1);
            this.children.splice(this.children.indexOf(before), 0, el);
        },
    };
    const query = runtime.shell.querySelector.bind(runtime.shell);
    runtime.shell.querySelector = selector => selector === ".eo-dashboard-unload-grid" ? grid : query(selector);
    runtime.shell.dataset.eoCatalogOrdered = "true";
    runtime.success({dump_point_ids: [1, 3, 2]});
    assert.deepEqual(grid.children.map(el => el.dataset.eoDumpTarget), ["1", "2", "3"]);
    assert.equal(grid.children[2], queue);
    assert.equal(runtime.dumpInput.value, "1");
});

test("Saving Face on the phone canonicalizes destination IDs into the persisted green set", async () => {
    const runtime = createRuntime();

    await runtime.success({
        dump_point_ids: [2, 3],
        work_context_changed: false,
        active_downtime_reason: "",
    });

    assert.deepEqual(runtime.localRecounts, [["2", "3"]]);
    assert.deepEqual(Array.from(runtime.persistedIds()), ["2", "3"]);
    assert.deepEqual(Array.from(runtime.selectedIds()), ["2", "3"]);
    assertState(runtime.points[0], {
        state: "idle",
        selected: false,
        applied: false,
        pendingAdd: false,
        pendingRemove: false,
    });
    runtime.points.slice(1).forEach((button) => {
        assertState(button, {
            state: "applied",
            selected: true,
            applied: true,
            pendingAdd: false,
            pendingRemove: false,
        });
        assert.equal(button.dataset.eoDumpPersisted, "true");
    });
    assert.equal(runtime.points[0].dataset.eoDumpPersisted, "false");
    assert.equal(runtime.dumpPointsInput.value, "2,3");
    assert.equal(runtime.dumpInput.value, "2");
    assert.equal(runtime.refreshCalls.length, 0);
});


test("Face state classes own the requested green, yellow and neutral visual contracts", () => {
    assert.match(
        FACE_CSS_SOURCE,
        /\.is-dump-applied\s*\{[^}]*border-color:\s*#67e854[^}]*color:\s*#7df06c/s
    );
    assert.match(
        FACE_CSS_SOURCE,
        /\.is-dump-pending\s*\{[^}]*border-color:\s*#ffd52a[^}]*color:\s*#ffe063/s
    );
    assert.match(
        FACE_CSS_SOURCE,
        /\.is-dump-pending-remove\s*\{[^}]*background:\s*rgba\(7,\s*18,\s*23,[^)]+\)[^}]*color:\s*#aab7bd[^}]*box-shadow:\s*none/s
    );
});

test("local recount replaces the badge once across cached and refreshed screens", () => {
    const badge = {
        dataset: {}, textContent: "7",
        setAttribute(name, value) { this[name] = value; },
    };
    const target = {dataset: {eoDumpTarget: "4"}, querySelector(selector) {
        assert.equal(selector, ".eo-dashboard-unload-top small");
        return badge;
    }};
    const shell = {querySelectorAll(selector) {
        assert.equal(selector, "[data-eo-dump-target]");
        return [target];
    }};
    const render = vm.runInNewContext(
        "(" + extractBraceBlock(TEMPLATE_SOURCE, "function renderDumpCounts(", "dump counter") + ")", {shell}
    );
    render({4: 1}, true);
    render({4: 1}, true);
    assert.equal(badge.textContent, "8");
    render({4: 8}, false);
    assert.equal(badge.textContent, "8");
    assert.equal(badge["aria-label"], "Рейсов: 8");
    render({7: 2}, false);
    assert.equal(badge.textContent, "0");
});
