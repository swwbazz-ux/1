"use strict";
/* Путёвка водителя из событий телефона (владелец, 30.09.2026: «путёвка должна
   наполняться рейсами и простоями независимо от интернета и сервера»).
   Сценарий приёмки координатора: два рейса и простой без сети → перезапуск
   приложения без сети → путёвка та же → сервер вернулся → те же строки, без
   дублей, с серверными номерами. Отклонённые рейсы остаются в журнале
   событий для диагностики, время сервера только при доказанной поправке часов,
   граница смены, идущий простой, разгрузка рейса машиниста без сети. */
const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");

const {createDriverManifestLocal} = require(path.resolve(__dirname, "..", "driver-manifest-local-v1.js"));

const ACCESS = "7";
const LOCAL_SHIFT = "driver-shift-open:aaa";
const T0 = Date.parse("2026-09-30T00:00:00.000Z"); // 10:00 по Владивостоку

function at(minutes) { return new Date(T0 + minutes * 60000).toISOString(); }

function memoryStorage() {
    const values = new Map();
    return {
        getItem: (key) => (values.has(key) ? values.get(key) : null),
        setItem: (key, value) => values.set(key, String(value)),
        removeItem: (key) => values.delete(key),
        values,
    };
}

let sequence = 0;
function event(type, minutes, extra) {
    sequence += 1;
    return Object.assign({
        event_id: type.replace(/\./g, "-") + ":" + sequence,
        event_type: type,
        access_id: ACCESS,
        sequence,
        occurred_at: at(minutes),
        shift_id: null,
        local_shift_id: LOCAL_SHIFT,
        trip_id: null,
        local_trip_id: null,
        local_downtime_id: null,
        payload: {},
        context_snapshot: {},
        state: "pending",
    }, extra || {});
}

function manualLoad(minutes, point, pointName) {
    const e = event("driver.trip.loaded", minutes, {
        payload: {excavator_id: 54, dump_point_id: point, manual_control: true},
        context_snapshot: {excavator_label: "ЭКС-1", selected_dump_point_name: pointName},
    });
    e.local_trip_id = e.event_id;
    return e;
}
function manualComplete(load, minutes) {
    return event("driver.trip.manual_completed", minutes, {local_trip_id: load.local_trip_id, depends_on: [load.event_id]});
}
function downtimeStart(minutes, reasonId) {
    const e = event("driver.downtime.started", minutes, {payload: {reason_id: reasonId}});
    e.local_downtime_id = e.event_id;
    return e;
}
function downtimeEnd(start, minutes) {
    return event("driver.downtime.ended", minutes, {local_downtime_id: start.event_id, payload: {local_downtime_id: start.event_id}});
}

function node() { return {innerHTML: ""}; }

function shellFor({shiftId = LOCAL_SHIFT, open = true, page = null} = {}) {
    const trips = node();
    const downtimes = node();
    const timeline = node();
    const panel = {
        dataset: {},
        getAttribute(name) { return name === "data-driver-manifest-data" && page ? JSON.stringify(page) : null; },
        querySelector(selector) {
            if (selector === "[data-driver-report-trip-scroll]") return trips;
            if (selector === "[data-driver-report-downtime-scroll]") return downtimes;
            if (selector === "[data-driver-timeline]") return timeline;
            return null;
        },
    };
    const fact = {textContent: ""};
    const shell = {
        dataset: {driverAccessId: ACCESS, driverShiftOpen: open ? "true" : "false", driverShiftId: shiftId, driverShiftType: "day"},
        querySelector(selector) {
            if (selector === '[data-driver-tab-panel="manifest"]') return panel;
            if (selector.indexOf("[data-driver-downtime-reason-button][data-driver-downtime-reason-id") === 0) {
                return {dataset: {driverReasonLabel: selector.indexOf('"13"') >= 0 ? "Заправка" : "ОФР"}};
            }
            return null;
        },
        querySelectorAll(selector) { return selector === "[data-driver-shift-fact]" ? [fact] : []; },
    };
    return {shell, panel, trips, downtimes, timeline, fact};
}

function controller(storage, nowMinutes) {
    return createDriverManifestLocal({storage, now: () => T0 + nowMinutes * 60000});
}

function tripRows(view) {
    return [...view.trips.innerHTML.matchAll(/data-excavator="([^"]*)" data-dump-point="([^"]*)" data-count="(\d+)"/g)]
        .map((m) => `${m[1]}|${m[2]}|${m[3]}`);
}
function timelineIds(view, kind) {
    const attr = kind === "trip" ? "data-driver-trip-id" : "data-driver-downtime-id";
    return [...view.timeline.innerHTML.matchAll(new RegExp(attr + '="(\\d+)"', "g"))].map((m) => Number(m[1]));
}
function timelineRows(view) {
    return [...view.timeline.innerHTML.matchAll(/<strong>([^<]*)<\/strong>/g)].map((m) => m[1]);
}

function offlineScenario() {
    sequence = 0;
    const opened = event("driver.shift.opened", 0, {event_id: LOCAL_SHIFT, local_shift_id: LOCAL_SHIFT});
    const load1 = manualLoad(5, 1, "ККД");
    const done1 = manualComplete(load1, 20);
    const load2 = manualLoad(25, 3, "Отвал");
    const done2 = manualComplete(load2, 40);
    const start = downtimeStart(45, 13);
    const end = downtimeEnd(start, 55);
    return {opened, load1, done1, load2, done2, start, end, all: [opened, load1, done1, load2, done2, start, end]};
}

test("two trips and a downtime recorded offline fill the manifest, survive a restart and do not double when the server returns", () => {
    const storage = memoryStorage();
    const s = offlineScenario();

    // Без сети: события очереди.
    const first = controller(storage, 60);
    first.observe(s.all);
    const offline = shellFor();
    first.render(offline.shell);
    assert.deepEqual(tripRows(offline), []);
    assert.deepEqual(timelineRows(offline).filter((title) => title.startsWith("Рейс")), [
        "Рейс 01 · ЭКС-1 → ККД",
        "Рейс 02 · ЭКС-1 → Отвал",
    ]);
    assert.equal(offline.panel.dataset.driverReportTripTotal, "0");
    assert.equal(offline.panel.dataset.driverReportTripPending, "2");
    assert.match(offline.trips.innerHTML, /Ожидают сверки<\/span><strong>2<\/strong><\/div>.*Итого рейсов<\/span><strong>0<\/strong><\/div>$/);
    assert.match(offline.downtimes.innerHTML, /data-reason="Заправка" data-duration="10 мин\."/);
    assert.equal(offline.fact.textContent, "0 шт.");

    // Перезапуск без сети: новый экземпляр, страница из кэша без данных этой смены.
    const restarted = controller(storage, 61);
    const afterRestart = shellFor();
    restarted.render(afterRestart.shell);
    assert.deepEqual(tripRows(afterRestart), tripRows(offline));
    assert.equal(afterRestart.timeline.innerHTML, offline.timeline.innerHTML);
    assert.equal(afterRestart.panel.dataset.driverReportTripPending, "2");

    // Сервер вернулся: подтверждения с серверными номерами...
    const back = controller(storage, 70);
    back.confirmed(s.opened, {server_ids: {shift_id: 31}});
    back.confirmed(s.load1, {server_ids: {trip_id: 501, shift_id: 31}});
    back.confirmed(s.done1, {server_ids: {trip_id: 501}});
    back.confirmed(s.load2, {server_ids: {trip_id: 502, shift_id: 31}});
    back.confirmed(s.done2, {server_ids: {trip_id: 502}});
    back.confirmed(s.start, {server_ids: {downtime_event_id: 91}});
    back.confirmed(s.end, {server_ids: {downtime_event_id: 91}});
    // ...и свежая страница сервера с теми же рейсами и простоем.
    const page = {
        shift: {id: 31, local_id: LOCAL_SHIFT, opened_at: at(0), closed_at: null, truck_id: 10, shift_type: "day"},
        utc_offset_minutes: 600,
        trips: [
            {id: 501, local_ids: [s.load1.event_id, s.done1.event_id], status: "completed", excavator_id: 54, excavator: "1", dump_point_id: 1, dump_point: "ККД", loaded_at: at(5), completed_at: at(20), load_time_source: "driver_device", unload_time_source: "driver_device"},
            {id: 502, local_ids: [s.load2.event_id, s.done2.event_id], status: "completed", excavator_id: 54, excavator: "1", dump_point_id: 3, dump_point: "Отвал", loaded_at: at(25), completed_at: at(40), load_time_source: "driver_device", unload_time_source: "driver_device"},
        ],
        downtimes: [{id: 91, local_ids: [s.start.event_id], reason_id: 13, reason: "Заправка", started_at: at(45), ended_at: at(55)}],
        labels: {excavators: {"54": "1"}, reasons: {"13": "Заправка"}},
    };
    const online = shellFor({shiftId: "31", page});
    back.render(online.shell);
    assert.deepEqual(tripRows(online), ["1|ККД|1", "1|Отвал|1"], "same rows, server labels, no duplicates");
    assert.equal(online.panel.dataset.driverReportTripTotal, "2");
    assert.equal(online.panel.dataset.driverReportTripPending, "0");
    assert.deepEqual(timelineIds(online, "trip"), [501, 502]);
    assert.deepEqual(timelineIds(online, "downtime"), [91, 91]);
    assert.equal(timelineRows(online).length, 4, "two trips + downtime start/end, nothing twice");
});

test("a rejected trip is hidden from the manifest and remains in the local event log after a day", () => {
    const storage = memoryStorage();
    sequence = 0;
    const load = manualLoad(5, 1, "ККД");
    const done = manualComplete(load, 15);
    const first = controller(storage, 20);
    first.observe([load, done]);
    first.review(load, {status: "conflict", code: "stale_driver_manual_load", message: "Отклонено"});

    const later = controller(storage, 20 + 2 * 24 * 60);
    const view = shellFor();
    later.render(view.shell);
    assert.deepEqual(tripRows(view), []);
    assert.equal(view.panel.dataset.driverReportTripTotal, "0");
    assert.equal(view.panel.dataset.driverReportTripPending, "0");
    assert.doesNotMatch(view.trips.innerHTML, /Не принято сервером/);
    assert.deepEqual(timelineRows(view), []);
    assert.equal(later.journal(ACCESS).shifts[0].log.find(entry => entry.event_id === load.event_id).status, "rejected");
});

test("four rejected TMS-530 records never appear beside the three confirmed trips", () => {
    const c = controller(memoryStorage(), 90);
    sequence = 0;
    for (let minutes = 5; minutes < 45; minutes += 10) {
        const load = manualLoad(minutes, 1, "ККД");
        load.context_snapshot.excavator_label = "ТМС-530";
        c.observe([load, manualComplete(load, minutes + 5)]);
        c.review(load, {status: "conflict", code: "stale_driver_manual_load"});
    }
    const page = {
        shift: {id: 31, local_id: LOCAL_SHIFT, opened_at: at(0)},
        utc_offset_minutes: 600,
        trips: ["ТМС-530", "Cat-9", "Cat-9"].map((excavator, index) => ({
            id: 500 + index, local_ids: [], status: "completed", excavator,
            dump_point: "ККД", loaded_at: at(index * 10 + 45), completed_at: at(index * 10 + 52),
        })),
        downtimes: [],
    };
    const view = shellFor({shiftId: "31", page});
    c.render(view.shell);
    assert.equal(view.panel.dataset.driverReportTripTotal, "3");
    assert.equal(view.panel.dataset.driverReportTripPending, "0");
    assert.deepEqual(tripRows(view), ["ТМС-530|ККД|1", "Cat-9|ККД|2"]);
    assert.match(view.trips.innerHTML, /ТМС-530 ККД<\/span><strong>1<\/strong><\/div>.*Cat-9 ККД<\/span><strong>2<\/strong><\/div>.*Итого рейсов<\/span><strong>3<\/strong><\/div>$/);
    assert.doesNotMatch(view.trips.innerHTML, /Не принято сервером/);
    assert.equal(timelineRows(view).length, 3);
});

test("row time is the press time; the server time only when the server proved the phone clock wrong", () => {
    const storage = memoryStorage();
    sequence = 0;
    const load = manualLoad(5, 1, "ККД");
    const done = manualComplete(load, 15);
    const c = controller(storage, 30);
    c.observe([load, done]);
    c.confirmed(load, {server_ids: {trip_id: 7}});
    c.confirmed(done, {server_ids: {trip_id: 7}, device_clock_adjusted: true, effective_occurred_at: at(16)});
    const view = shellFor({page: {shift: {id: 1, local_id: LOCAL_SHIFT, opened_at: at(0)}, utc_offset_minutes: 600, trips: [], downtimes: [], labels: {}}});
    c.render(view.shell);
    assert.match(view.timeline.innerHTML, /<time>10:05<\/time><strong>Рейс 01 · ЭКС-1 → ККД<\/strong><span>10:05–10:16 · ожидает сверки · время сервера<\/span>/);
});

test("events of another shift never enter this shift's manifest", () => {
    const storage = memoryStorage();
    sequence = 0;
    const mine = manualLoad(5, 1, "ККД");
    const mineDone = manualComplete(mine, 10);
    const other = manualLoad(6, 3, "Отвал");
    other.local_shift_id = null;
    other.shift_id = 12;
    const otherDone = manualComplete(other, 9);
    otherDone.local_shift_id = null;
    otherDone.shift_id = 12;
    const c = controller(storage, 20);
    c.observe([mine, mineDone, other, otherDone]);
    const view = shellFor();
    c.render(view.shell);
    assert.equal(view.panel.dataset.driverReportTripPending, "1");
    assert.deepEqual(timelineRows(view), ["Рейс 01 · ЭКС-1 → ККД"]);
});

test("a running downtime counts up to now and the next reason closes the previous one", () => {
    const storage = memoryStorage();
    sequence = 0;
    const first = downtimeStart(0, 12);
    const second = downtimeStart(10, 13);
    const c = controller(storage, 40);
    c.observe([first, second]);
    const view = shellFor();
    c.render(view.shell);
    assert.match(view.downtimes.innerHTML, /data-reason="ОФР" data-duration="10 мин\."/);
    assert.match(view.downtimes.innerHTML, /data-reason="Заправка" data-duration="30 мин\."/);
    assert.match(view.downtimes.innerHTML, /Всего простоев<\/span><strong>40 мин\.</);
});

test("an excavator trip unloaded offline moves from pending into the confirmed total", () => {
    const storage = memoryStorage();
    sequence = 0;
    const page = {
        shift: {id: 31, local_id: "", opened_at: at(0), closed_at: null},
        utc_offset_minutes: 600,
        trips: [{id: 700, local_ids: [], status: "loaded_waiting_unload", excavator_id: 54, excavator: "1", dump_point_id: 1, dump_point: "ККД", loaded_at: at(10), completed_at: null, load_time_source: "excavator_device", unload_time_source: "unknown"}],
        downtimes: [],
        labels: {excavators: {"54": "1"}},
    };
    const unload = event("driver.trip.unloaded", 30, {local_shift_id: null, shift_id: 31, trip_id: 700, payload: {trip_id: 700}});
    const c = controller(storage, 31);
    c.observe([unload]);
    const offline = shellFor({shiftId: "31", page});
    c.render(offline.shell);
    assert.equal(offline.panel.dataset.driverReportTripTotal, "0");
    assert.equal(offline.panel.dataset.driverReportTripPending, "1");

    // A local rejection hides the unload, while the actual server trip stays visible.
    c.review(unload, {status: "conflict", code: "test_rejected_unload"});
    const afterRejection = shellFor({shiftId: "31", page});
    c.render(afterRejection.shell);
    assert.equal(afterRejection.panel.dataset.driverReportTripPending, "0");
    assert.deepEqual(timelineIds(afterRejection, "trip"), [700]);
    assert.match(afterRejection.timeline.innerHTML, /10:10–\.\.\./);
    assert.doesNotMatch(afterRejection.timeline.innerHTML, /не принято сервером/);

    c.confirmed(unload, {server_ids: {trip_id: 700}});
    const confirmedPage = Object.assign({}, page, {trips: [Object.assign({}, page.trips[0], {status: "completed", completed_at: at(30), local_ids: [unload.event_id]})]});
    const online = shellFor({shiftId: "31", page: confirmedPage});
    c.render(online.shell);
    assert.deepEqual(tripRows(online), ["1|ККД|1"]);
    assert.equal(online.panel.dataset.driverReportTripPending, "0");
    assert.equal(timelineRows(online).length, 1);

    const cancelledPage = Object.assign({}, confirmedPage, {
        trips: [Object.assign({}, confirmedPage.trips[0], {status: "cancelled", completed_at: null})],
    });
    const cancelled = shellFor({shiftId: "31", page: cancelledPage});
    c.render(cancelled.shell);
    assert.equal(cancelled.panel.dataset.driverReportTripTotal, "0");
    assert.equal(cancelled.panel.dataset.driverReportTripPending, "0");
    assert.match(cancelled.timeline.innerHTML, /отменён/);
});

test("the journal of a shift closed more than 7 days ago is dropped", () => {
    const storage = memoryStorage();
    sequence = 0;
    const load = manualLoad(5, 1, "ККД");
    const closed = event("driver.shift.closed", 60);
    const c = controller(storage, 70);
    c.observe([load, closed]);
    assert.equal(c.journal(ACCESS).shifts.length, 1);
    const later = controller(storage, 60 + 8 * 24 * 60);
    later.observe([event("driver.downtime.started", 60 + 8 * 24 * 60, {local_shift_id: "driver-shift-open:new", payload: {reason_id: 12}})]);
    const shifts = later.journal(ACCESS).shifts;
    assert.equal(shifts.length, 1);
    assert.ok(shifts[0].aliases.includes("l:driver-shift-open:new"));
});

test("a carryover trip loaded in the previous shift and unloaded in this one keeps its labels", () => {
    const storage = memoryStorage();
    sequence = 0;
    const previousShiftPage = {
        shift: {id: 22, local_id: "", opened_at: at(-600), closed_at: null},
        utc_offset_minutes: 600,
        trips: [{id: 127, local_ids: [], status: "loaded_waiting_unload", excavator_id: 54, excavator: "1", dump_point_id: 1, dump_point: "ККД", loaded_at: at(-10), completed_at: null, load_time_source: "excavator_device", unload_time_source: "unknown"}],
        downtimes: [],
        labels: {excavators: {"54": "1"}},
    };
    const unload = event("driver.trip.unloaded", 20, {trip_id: 127, payload: {trip_id: 127}});
    const c = controller(storage, 25);
    c.observe([unload]);
    const view = shellFor({page: previousShiftPage});
    c.render(view.shell);
    assert.equal(view.panel.dataset.driverReportTripPending, "1");
    assert.deepEqual(timelineRows(view), ["Рейс 01 · 1 → ККД"]);
});

test("a load that left without a point name gets it from the free-bucket catalog", () => {
    const storage = memoryStorage();
    sequence = 0;
    globalThis.DriverFreeBucket = {currentCatalog: () => ({excavators: [{id: 55, dump_points: [{id: 2, name: "СКДР"}]}]})};
    const load = manualLoad(5, 2, "");
    load.payload.excavator_id = 55;
    load.context_snapshot.excavator_label = "ЭКС-2";
    const done = manualComplete(load, 10);
    const c = controller(storage, 20);
    c.observe([load, done]);
    const view = shellFor();
    c.render(view.shell);
    delete globalThis.DriverFreeBucket;
    assert.equal(view.panel.dataset.driverReportTripPending, "1");
    assert.deepEqual(timelineRows(view), ["Рейс 01 · ЭКС-2 → СКДР"]);
});
