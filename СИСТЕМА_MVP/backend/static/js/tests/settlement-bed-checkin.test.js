"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../settlement-bed-checkin.js"), "utf8");

function formFixture() {
    const nodes = {};
    const node = key => nodes[key] ??= {
        value: "", dataset: {}, parentElement: {}, classList: {toggle() {}},
        addEventListener(event, callback) { this[event] = callback; },
        focus() { this.focused = true; }, replaceChildren() {}, setCustomValidity() {},
        setAttribute() {}, toggleAttribute() {}, querySelector: node, querySelectorAll: () => [],
        reset() {}, append() {},
    };
    const form = node("form");
    form.querySelectorAll = selector => selector === "details" ? [node("[data-checkin-dates]")] : [];
    const fields = form.elements = {namedItem: node};
    for (const key of ["arrival", "departure", "arrival_time", "departure_time", "basis", "confirm_itr", "csrfmiddlewaretoken"]) {
        fields[key] = node(key);
    }
    const room = {dataset: {roomNumber: "1", dormitory: "5", roomCapacity: "6"}, querySelector: () => null};
    const bed = {dataset: {bedNumber: "Б1", bedId: "KIS5-F1-R01-B1"}, closest: () => room};
    const posts = [];
    const window = {settlementPersonnelNumber() {}, settlementSearchProfile() {}};
    vm.runInNewContext(source, {
        window, queueMicrotask, clearTimeout, setTimeout,
        fetch: async (url, options) => {
            posts.push(JSON.parse(options.body));
            return {ok: true, json: async () => ({ok: true})};
        },
    });
    const app = window.createSettlementBedCheckin(form, () => {});
    return {node, fields, bed, app, posts, name: node("full_name"), submit: node('[type="submit"]'),
        dates: node("[data-checkin-dates]"), period: node("[data-checkin-period]")};
}

test("обычное заселение открывает поиск, Enter выбирает только однозначный результат", async () => {
    const {app, node, bed, name, submit, posts} = formFixture();
    app.select(bed);
    await Promise.resolve();
    assert.ok(name.focused);
    assert.equal(submit.textContent, "Заселить на 1Б-1");
    assert.equal(submit.disabled, true);
    const list = node("[data-checkin-results]");
    list.hidden = false;
    list.firstElementChild = {focus() { this.focused = true; }, click() {
        app.selectPerson({id: "resident:7", name: "Петров П. П."});
    }};
    const enter = {key: "Enter", preventDefault() { this.prevented = true; }};
    list.childElementCount = 2;
    name.keydown(enter);
    assert.ok(enter.prevented && list.firstElementChild.focused);
    assert.equal(submit.disabled, true);
    list.childElementCount = 1;
    name.keydown(enter);
    assert.equal(name.value, "Петров П. П.");
    assert.equal(submit.disabled, false);
    assert.equal(posts.length, 0);
    name.value = "";
    name.input();
    assert.equal(submit.disabled, true);
});

test("время по умолчанию видно в сводке, явное время попадает в проверку комнаты", async () => {
    const {app, bed, fields, period, dates, posts} = formFixture();
    app.select(bed);
    assert.equal(dates.open, false);
    assert.equal(period.textContent, "Сейчас · до выселения");
    assert.ok(fields.departure_time.disabled);
    fields.arrival.value = "2020-12-13";
    fields.departure.value = "2099-01-14";
    dates.input();
    assert.equal(period.textContent, "13.12.2020 07:00 · до 14.01.2099 07:00");
    assert.equal(fields.departure_time.disabled, false);
    fields.arrival_time.value = "14:39";
    fields.departure_time.value = "10:00";
    dates.input();
    assert.equal(period.textContent, "13.12.2020 14:39 · до 14.01.2099 10:00");
    app.selectPerson({id: "employee:1", name: "Тест"});
    await new Promise(resolve => setTimeout(resolve, 0));
    assert.equal(posts[0].arrival_time, "14:39");
    assert.equal(posts[0].departure_time, "10:00");
    fields.departure.value = "";
    dates.input();
    assert.equal(fields.departure_time.value, "");
    assert.ok(fields.departure_time.disabled);
});

test("утверждённый заезд сохраняет даты проекта, не запрашивает время и требует управление", async () => {
    const {app, bed, fields, dates, submit, posts} = formFixture();
    const project = {subject: "employee:1", name: "Тест", token: "check",
        arrival: "2026-12-13", today: "2026-12-14", departure: "2027-01-14"};
    app.select(bed, project, false);
    assert.ok(submit.disabled && fields.arrival_time.disabled && fields.departure_time.disabled);
    assert.ok(fields.arrival.readOnly && fields.departure.readOnly);
    assert.equal(dates.open, false);
    await new Promise(resolve => setTimeout(resolve, 0));
    assert.ok(submit.disabled);
    assert.equal(posts[0].arrival_project, "check");
    assert.ok(!("arrival_time" in posts[0]) && !("departure_time" in posts[0]));
    app.select(bed, {...project, departure: ""}, true);
    assert.ok(dates.open && fields.departure.required && !fields.departure.readOnly);
});
