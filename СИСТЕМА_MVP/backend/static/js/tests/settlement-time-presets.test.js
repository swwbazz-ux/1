"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const path = require("node:path");
const source = fs.readFileSync(path.join(__dirname, "../settlement-time-presets.js"), "utf8");

function fixture() {
    class Field extends EventTarget {
        constructor(value = "") {
            super();
            this.value = value;
            this.dataset = {};
            this.children = [];
        }
        setAttribute(name, value) { this[name] = value; }
        after(row) { this.row = row; }
        append(node) { this.children.push(node); }
        replaceChildren() { this.children = []; }
        remove() { this.removed = true; }
        click() { this.dispatchEvent(new Event("click")); }
        values() { return this.row.children.map(node => node.dataset.at); }
    }
    const window = {};
    const schedule = {dates: ["2026-12-13", "2026-12-14"], arrival: "14:00",
        planned: "2027-01-14", buses: ["10:00", "22:00"]};
    const document = {getElementById: () => ({textContent: JSON.stringify(schedule)}),
        createElement: () => new Field()};
    class Clock extends Date {
        constructor() { super("2026-12-14T05:10:00Z"); } // 15:10 in Vladivostok.
    }
    vm.runInNewContext(source, {window, document, Date: Clock, Event});
    return {api: window.settlementTimes, Field};
}

test("arrival is optional, a tap emits one normal edit and repetition is scoped to the current map", () => {
    const {api, Field} = fixture();
    const field = new Field("2026-12-14T09:00");
    api.remember("2026-12-13T14:39");
    api.mount(field, "arrival");
    assert.equal(field.value, "2026-12-14T09:00");
    assert.deepEqual(field.values(), ["2026-12-13T14:00", "2026-12-14T14:00", "2026-12-13T14:39"]);
    let calls = 0;
    field.addEventListener("input", e => { assert.ok(e.bubbles); calls++; });
    const button = field.row.children[2];
    assert.equal(button.type, "button");
    button.click();
    assert.equal(field.value, "2026-12-13T14:39");
    assert.equal(button["aria-pressed"], "true");
    assert.equal(calls, 1);
    api.clear();
    const next = new Field();
    api.mount(next, "arrival");
    assert.equal(next.values().length, 2);
    assert.equal(next.value, "");
});

test("checkout excludes future buses and times before occupying the bed", () => {
    const {api, Field} = fixture();
    const field = new Field("2026-12-14T15:10");
    api.mount(field, "checkout", {bedStart: "2026-12-13T18:00"});
    assert.deepEqual(field.values(), ["2026-12-14T10:00"]);
    field.value = "2026-12-13T20:00";
    field.dispatchEvent(new Event("input"));
    assert.deepEqual(field.values(), ["2026-12-13T22:00"]);
    field.row.children[0].click();
    assert.equal(field.value, "2026-12-13T22:00");
});

test("plan uses next watch when blank, then respects the selected date and only future times", () => {
    const {api, Field} = fixture();
    const field = new Field();
    api.mount(field, "plan");
    assert.deepEqual(field.values(), ["2027-01-14T10:00", "2027-01-14T22:00"]);
    field.value = "2026-12-14T19:00";
    field.dispatchEvent(new Event("input"));
    assert.deepEqual(field.values(), ["2026-12-14T22:00"]);
});

test("handover offers only server choices inside the overlap and never confirms by itself", () => {
    const {api, Field} = fixture();
    const field = new Field();
    api.mount(field, "handover", {choices: ["2026-12-13T18:00", "2026-12-14T06:00", "2026-12-14T11:00"],
        min: "2026-12-14T06:00", max: "2026-12-14T10:00"});
    assert.deepEqual(field.values(), ["2026-12-14T06:00"]);
    assert.equal(field.value, "");
    field.row.children[0].click();
    assert.equal(field.value, "2026-12-14T06:00");
});

test("a free-bed preset updates both controls before validation and detaches on closing", () => {
    const {api, Field} = fixture();
    const date = new Field(), timeField = new Field();
    const remove = api.mount(date, "arrival", {timeField});
    let snapshot;
    date.addEventListener("input", () => { snapshot = [date.value, timeField.value]; });
    date.row.children[0].click();
    assert.deepEqual(snapshot, ["2026-12-13", "14:00"]);
    remove();
    assert.ok(date.row.removed);
    date.value = "";
    date.dispatchEvent(new Event("input"));
    assert.equal(date.row.children[0]["aria-pressed"], "true");
});
