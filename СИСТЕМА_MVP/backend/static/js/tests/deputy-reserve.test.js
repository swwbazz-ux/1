"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const {shortName, groups, candidates, requestBody} = require("../deputy-reserve.js");

const people = [
    {id: 1, name: "Фёдоров Пётр", profession: "Слесарь", reserved: true, version: "v1"},
    {id: 2, name: "Сидоров Сидор", profession: "Водитель", reserved: true, pending: true},
    {id: 3, name: "Анисимов Пётр", profession: "Слесарь", reserved: true},
    {id: 4, name: "Анисимов Павел", profession: "Слесарь", reserved: false, version: ""},
    {id: 5, name: "Фролов Иван", profession: "Электромонтёр", reserved: true}
];

test("Состав по профессиям разделяет свободных и резерв, оставляет черновик и однофамильцев", () => {
    assert.deepEqual(groups(people, true), [
        ["Водитель", [people[1]]],
        ["Слесарь", [people[2], people[0]]],
        ["Электромонтёр", [people[4]]]
    ]);
    assert.deepEqual(groups(people, false), [["Слесарь", [people[3]]]]);
    assert.deepEqual(groups([], true), []);
    assert.equal(shortName("  Фёдоров  Пётр  Иванович "), "Фёдоров П.И.");
    assert.equal(shortName("Орлов игорь сергеевич"), "Орлов И.С.");
    assert.equal(shortName("Сидоров"), "Сидоров");
});

test("Поиск по фамилии и профессии учитывает несколько частей, е и ё, регистр и пробелы", () => {
    assert.deepEqual(groups(people, true, "  СлЕс  ФЕДО  "), [["Слесарь", [people[0]]]]);
    assert.deepEqual(groups(people, true, "монтер"), [["Электромонтёр", [people[4]]]]);
    assert.deepEqual(groups(people, true, ".*"), []);
    assert.deepEqual(groups(people, false, "Фёдоров"), []);
});

test("Для подмены подходят только указанные сервером резервисты без места в черновике", () => {
    assert.deepEqual(candidates(people, {candidates: [2, "1", 1, 4, 17]}), [people[0]]);
    assert.deepEqual(candidates(people, {candidates: []}), []);
});

test("Постановка и отмена используют версию строки и токен списка без смены, работы и машины", () => {
    const date = "2026-12-24";
    const before = requestBody(date, {token: "before"}, people[3]);
    assert.deepEqual(Object.fromEntries(before), {
        work_date: date, employee_id: "4", expected_version: "", reserve_token: "before", status: "reserve"
    });
    const saved = {...people[3], reserved: true, version: "2026-12-24T05:30:07+00:00"};
    const undo = requestBody(date, {token: "after"}, saved);
    assert.deepEqual(Object.fromEntries(new URLSearchParams(undo.toString())), {
        work_date: date, employee_id: "4", expected_version: saved.version, reserve_token: "after", status: "cleared"
    });
});

test("Подмена на работе без техники передаёт серверу идентификатор работы и выбранного резервиста", () => {
    const body = requestBody("2026-12-24", {token: "v4"}, people[0], {id: "work-20", shift: "night"});
    assert.deepEqual(Object.fromEntries(body), {
        work_date: "2026-12-24", employee_id: "1", expected_version: "v1",
        reserve_token: "v4", status: "other_work", replacement_id: "work-20"
    });
});
