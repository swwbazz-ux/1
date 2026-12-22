"use strict";

const assert = require("node:assert/strict");
const {driverScreenSource} = require("./driver-screen-source");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");


const TEMPLATE_SOURCE = driverScreenSource();


function extractBraceBlock(source, signature, label) {
    const start = source.indexOf(signature);
    assert.notEqual(start, -1, `${label} signature was not found.`);
    const open = source.indexOf("{", start + signature.length);
    assert.notEqual(open, -1, `${label} opening brace was not found.`);
    let depth = 0;
    for (let index = open; index < source.length; index += 1) {
        if (source[index] === "{") depth += 1;
        if (source[index] === "}") depth -= 1;
        if (depth === 0) return source.slice(start, index + 1);
    }
    assert.fail(`${label} closing brace was not found.`);
}


function createClassList() {
    const values = new Set();
    return {
        toggle(name, force) {
            if (force) values.add(name);
            else values.delete(name);
        },
        contains(name) {
            return values.has(name);
        },
    };
}


function loadController() {
    const source = extractBraceBlock(
        TEMPLATE_SOURCE,
        "function createDriverReportDeliveryController(options)",
        "Driver report delivery controller"
    );
    const context = {};
    vm.runInNewContext(`${source}\ncontext.factory = createDriverReportDeliveryController;`, {context});
    return context.factory;
}


function createFixture({copyFails = false, showManualCopy, beginResult, buildFails, method} = {}) {
    const factory = loadController();
    const classList = createClassList();
    const button = {classList, dataset: {}, disabled: false};
    const title = {textContent: ""};
    const hint = {textContent: ""};
    const copied = [];
    const opened = [];
    const notices = [];
    let reportText = "Путёвка №1";
    let readonly = false;
    const controller = factory({
        button,
        title,
        hint,
        groupUrl: "https://max.ru/join/test-group",
        beginResult,
        buildText() {
            if (buildFails) throw new Error("local view");
            return reportText;
        },
        copyText(text) {
            copied.push(text);
            return copyFails ? Promise.reject(new Error("copy_failed")) : Promise.resolve(method);
        },
        showManualCopy,
        openGroup(url) {
            opened.push(url);
        },
        notify(message) {
            notices.push(message);
        },
        isReadonly() {
            return readonly;
        },
    });
    return {
        button,
        classList,
        copied,
        opened,
        notices,
        title,
        hint,
        controller,
        setReportText(value) {
            reportText = value;
        },
        setReadonly(value) {
            readonly = value;
        },
    };
}


test("Driver report uses one two-stage MAX delivery control with the configured group", () => {
    assert.match(TEMPLATE_SOURCE, /data-driver-report-delivery/);
    assert.match(TEMPLATE_SOURCE, /Подготовить путёвку/);
    assert.match(TEMPLATE_SOURCE, /Открыть группу/);
    assert.match(TEMPLATE_SOURCE, /https:\/\/max\.ru\/join\/haXmcD7Efa-2_dVX3_VLqfftNKU1QyMlnVTWgiQSDdE/);
    assert.doesNotMatch(TEMPLATE_SOURCE, /data-driver-report-share/);
    assert.doesNotMatch(TEMPLATE_SOURCE, /navigator\.share/);
    assert.match(TEMPLATE_SOURCE, /#471aff/);
    assert.match(TEMPLATE_SOURCE, /#9500ff/);
});


test("first tap copies the report and second tap opens MAX without copying twice", async () => {
    const fixture = createFixture();
    assert.equal(fixture.button.dataset.driverReportState, "prepare");
    assert.equal(fixture.title.textContent, "Подготовить путёвку");

    fixture.controller.handleClick();
    assert.equal(fixture.button.disabled, true);
    await new Promise((resolve) => setImmediate(resolve));

    assert.deepEqual(fixture.copied, ["Путёвка №1"]);
    assert.equal(fixture.button.disabled, false);
    assert.equal(fixture.button.dataset.driverReportState, "max");
    assert.equal(fixture.classList.contains("is-max-ready"), true);
    assert.equal(fixture.title.textContent, "Открыть группу");
    assert.equal(fixture.hint.textContent, "текст уже скопирован");

    fixture.controller.handleClick();
    assert.deepEqual(fixture.copied, ["Путёвка №1"]);
    assert.deepEqual(fixture.opened, ["https://max.ru/join/test-group"]);
});


test("changed report cannot open MAX until the fresh text is copied", async () => {
    const fixture = createFixture();
    fixture.controller.handleClick();
    await new Promise((resolve) => setImmediate(resolve));
    fixture.setReportText("Путёвка №2");

    fixture.controller.handleClick();
    assert.deepEqual(fixture.opened, []);
    assert.equal(fixture.button.dataset.driverReportState, "prepare");
    assert.equal(fixture.notices.at(-1), "Данные изменились. Подготовьте путёвку снова");

    fixture.controller.handleClick();
    await new Promise((resolve) => setImmediate(resolve));
    assert.deepEqual(fixture.copied, ["Путёвка №1", "Путёвка №2"]);
    assert.equal(fixture.button.dataset.driverReportState, "max");
});


test("clipboard failure keeps the control in the safe prepare state", async () => {
    const fixture = createFixture({copyFails: true});
    fixture.controller.handleClick();
    await new Promise((resolve) => setImmediate(resolve));

    assert.equal(fixture.button.disabled, false);
    assert.equal(fixture.button.dataset.driverReportState, "prepare");
    assert.equal(fixture.classList.contains("is-max-ready"), false);
    assert.deepEqual(fixture.opened, []);
    assert.equal(fixture.notices.at(-1), "Не удалось скопировать путёвку");
});


test("copy completion does not re-enable delivery after the screen becomes read-only", async () => {
    const fixture = createFixture();
    fixture.controller.handleClick();
    fixture.setReadonly(true);
    await new Promise((resolve) => setImmediate(resolve));

    assert.equal(fixture.button.dataset.driverReportState, "max");
    assert.equal(fixture.button.disabled, true);
    assert.deepEqual(fixture.opened, []);
});


function copyFixture(clipboard, command = () => true) {
    const source = extractBraceBlock(TEMPLATE_SOURCE, "function copyDriverReportText(text)", "Report clipboard");
    const attempts = [];
    let field;
    const document = {
        body: {appendChild(node) { field = node; }},
        createElement(tag) {
            assert.equal(tag, "textarea");
            return {
                setAttribute() {}, style: {}, focus() {}, select() {},
                setSelectionRange(start, end) { this.range = [start, end]; },
                remove() { field = null; }
            };
        },
        execCommand(action) {
            attempts.push({action, text: field.value, range: field.range});
            return command();
        },
    };
    const copy = vm.runInNewContext("(" + source + ")", {
        document, navigator: {clipboard}, window: {isSecureContext: true}
    });
    return {copy, attempts, hasField: () => Boolean(field)};
}


test("successful clipboard write does not copy twice", async () => {
    const writes = [];
    const f = copyFixture({writeText: async text => writes.push(text)});
    await f.copy("Путёвка");
    assert.deepEqual(writes, ["Путёвка"]);
    assert.deepEqual(f.attempts, []);
});


for (const [name, clipboard] of [
    ["API missing", undefined],
    ["asynchronous denial", {writeText: async () => { throw new Error("NotAllowedError"); }}],
    ["synchronous denial", {writeText() { throw new Error("SecurityError"); }}]
]) {
    test("report copies all lines by selection on " + name, async () => {
        const f = copyFixture(clipboard);
        const text = "Б-12\nРЕЙСЫ\nИтого рейсов: 2.\nПРОСТОИ\nПростоев нет";
        await f.copy(text);
        assert.deepEqual(f.attempts, [{action: "copy", text, range: [0, text.length]}]);
        assert.equal(f.hasField(), false);
    });
}


test("double denial rejects and removes the temporary field", async () => {
    for (const command of [() => false, () => { throw new Error("blocked"); }]) {
        const f = copyFixture({writeText: async () => { throw new Error("blocked"); }}, command);
        await assert.rejects(f.copy("Путёвка"));
        assert.equal(f.attempts.length, 1);
        assert.equal(f.hasField(), false);
    }
});


test("double denial offers manual text once, without claiming success or opening MAX", async () => {
    const manual = [];
    const fixture = createFixture({copyFails: true, showManualCopy: text => manual.push(text)});
    fixture.controller.handleClick();
    fixture.controller.handleClick();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(manual, ["Путёвка №1"]);
    assert.equal(fixture.button.dataset.driverReportState, "prepare");
    assert.equal(fixture.button.disabled, false);
    fixture.setReportText("Путёвка №2");
    fixture.controller.handleClick();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(manual, ["Путёвка №1", "Путёвка №2"]);
    assert.deepEqual(fixture.opened, []);
    assert.deepEqual(fixture.notices, []);
});


test("waybill outcomes differentiate copying, manual display, stale and failed preparation", async () => {
    for (const [options, expected] of [
        [{}, "copied"], [{method: "selection"}, "selection"],
        [{copyFails: true, showManualCopy: () => true}, "manual"],
        [{copyFails: true, showManualCopy: () => { throw new Error(); }}, "copy_failed"],
        [{buildFails: true}, "build_failed"]
    ]) {
        const outcomes = [];
        const fixture = createFixture({...options, beginResult: () => value => outcomes.push(value)});
        fixture.controller.handleClick();
        await new Promise(resolve => setImmediate(resolve));
        assert.deepEqual(outcomes, [expected]);
        assert.equal(fixture.button.disabled, false);
        assert.equal(fixture.opened.length, 0);
        if (expected === "copied") {
            fixture.controller.handleClick();
            assert.deepEqual(outcomes, ["copied"]);
            fixture.setReportText("Изменения");
            fixture.controller.handleClick();
            assert.deepEqual(outcomes, ["copied", "changed"]);
        }
    }
});

test("broken logging does not interrupt copy or MAX", async () => {
    const f = createFixture({beginResult: () => () => { throw new Error("storage"); }});
    f.controller.handleClick();
    await new Promise(resolve => setImmediate(resolve));
    f.controller.handleClick();
    assert.equal(f.opened.length, 1);
    assert.equal(f.copied.length, 1);
});

function waybillLog(storage, access, online = true, ack = "match") {
    const listeners = {}, sent = [];
    const win = {
        localStorage: storage, navigator: {onLine: online}, crypto: require("node:crypto").webcrypto,
        setTimeout, clearTimeout,
        addEventListener(type, cb) { listeners[type] = cb; },
        async fetch(url, opts) {
            assert.equal(url, "/driver/waybill-result/");
            const body = Object.fromEntries(opts.body);
            sent.push(body);
            if (ack === "lost") throw new Error("lost");
            return {status: 204, headers: {get: () => ack === "match" ? body.event : ""}};
        }
    };
    const doc = {body: {dataset: {}}, querySelector: sel => sel === "[data-driver-shell]"
        ? {dataset: {driverAccessId: access}} : {content: "test"}};
    const source = extractBraceBlock(TEMPLATE_SOURCE, "function createDriverWaybillLog(win, doc)", "waybill log");
    const log = vm.runInNewContext("(" + source + ")", {AbortController, URLSearchParams})(win, doc);
    return {log, sent, listeners, win};
}

test("disconnected result survives reload, stays with the same access and needs an exact receipt", async () => {
    const storage = {};
    Object.defineProperties(storage, {
        getItem: {value(key) {return this[key];}},
        removeItem: {value(key) {delete this[key];}},
        setItem: {value(key, value) {this[key] = value;}}
    });
    const tick = () => new Promise(resolve => setImmediate(resolve));
    const a = waybillLog(storage, "12", false);
    a.log.record("12", "31", "driver-mobile-shell-v405", "manual");
    assert.equal(a.sent.length, 0);
    const saved = JSON.parse(Object.values(storage)[0]);
    assert.deepEqual(Object.keys(saved).sort(), ["access", "at", "event", "outcome", "shift", "version"]);
    const other = waybillLog(storage, "13");
    await tick();
    assert.equal(other.sent.length, 0);
    for (const mode of ["lost", "missing", "match"]) {
        const b = waybillLog(storage, "12", true, mode);
        b.listeners["web-heartbeat-success"]();
        await tick();
        assert.equal(b.sent.length, 1);
        assert.deepEqual(b.sent[0], {...saved, at: String(saved.at)});
        assert.equal(Object.keys(storage).length, mode === "match" ? 0 : 1);
    }
});
