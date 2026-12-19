"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");

const BACKEND = path.resolve(__dirname, "..", "..", "..");
const DETAIL_SOURCE = fs.readFileSync(
    path.join(BACKEND, "static", "js", "dispatcher-detail-v1.js"),
    "utf8"
);

test("detail runtime owns the HTML escaping helper used by dynamic card markup", () => {
    assert.match(DETAIL_SOURCE, /function escapeHtml\(value\) \{/);
    assert.match(DETAIL_SOURCE, /return String\(value \|\| ""\)\.replace\(\/\[&<>"'\]\/g/);
});

const vm = require("node:vm");
const comparison = vm.runInNewContext("(" + DETAIL_SOURCE.slice(
    DETAIL_SOURCE.indexOf("function truckTripComparison("),
    DETAIL_SOURCE.indexOf("function renderTruckShiftReport(")
) + ")");

function completed(minutes) {
    return {status_code: "completed", load_order: 0, unload_order: minutes * 60};
}

test("Самосвал 43 — только завершённые рейсы короче среднего по смене", () => {
    const trips = [3, 10, 20, 27].map(completed);
    const result = comparison([...trips,
        {...completed(1), status_code: "loaded_waiting_unload"},
        {...completed(100), status_code: "cancelled"},
        {...completed(30), load_order: null}, {...completed(3), unload_order: null}, completed(-3)
    ]);
    assert.equal(result.average, "15 мин 0 с");
    assert.deepEqual(trips.map(result.below), [true, true, false, false]);
    assert.equal(result.duration(trips[1]), "10 мин 0 с");
});

test("Нет подсветки при равенстве среднему или недостатке данных", () => {
    assert.equal(comparison([]), null);
    assert.equal(comparison([completed(3)]), null);
    const rows = [10, 15, 20].map(completed);
    assert.deepEqual(rows.map(comparison(rows).below), [true, false, false]);
    const equal = [completed(10), completed(10)];
    assert.deepEqual(equal.map(comparison(equal).below), [false, false]);
});
