"use strict";
/* T-031 B3c: вахтенная смена делопроизводителя в панели управления картой.
   Проверяем контракт по исходникам: маршруты берутся из data-атрибутов корня,
   кнопки скрыты и включаются только по состоянию с сервера (can_open /
   can_close / can_handover), причина требуется для приёма вахты, ошибки идут
   в панель управления, после открытия/приёма вахты карта берёт управление.
   Карта (settlement-clerk.js) и карточка койки не менялись. */
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const read = (relative) => fs.readFileSync(path.resolve(__dirname, relative), "utf8").replace(/\r\n/g, "\n");
const TEMPLATE = read("../../../templates/settlement/clerk_map.html");
const ROOM_CARD = read("../../../templates/settlement/_room_card.html");
const CSS = read("../../css/settlement-clerk.css");
const JS = read("../settlement-clerk-shift.js");
const MAP_JS = read("../settlement-clerk.js");

test("the desktop watch toolbar sizes the control group to its visible actions before wrapping", () => {
    const header = read("../../css/settlement-map-header.css");
    const desktop = header.slice(header.indexOf("@media (min-width: 1021px) and (min-height: 531px) {"));
    assert.match(TEMPLATE, /class="settlement-control-summary">\s*<i class="settlement-control-indicator"[^>]*><\/i>\s*<div class="settlement-control-copy" role="status"/);
    assert.match(desktop, /\.settlement-control-summary\s*\{[^}]*flex:\s*1 0 100%;/);
    assert.match(desktop, /\.settlement-map-entry \.settlement-control-panel\s*\{[^}]*flex:\s*1 1 min-content;/);
    assert.doesNotMatch(desktop, /\.settlement-control-panel\s*\{[^}]*flex:\s*1 1 \d+px/);
});

test("the resident card submits an explicit date change even for the same shift, never an unrelated edit", () => {
    const source = MAP_JS.slice(MAP_JS.indexOf("function residentWatchShiftChange("),
        MAP_JS.indexOf("function renderResidentPanel("));
    const change = require("node:vm").runInNewContext(source + "residentWatchShiftChange");
    const watch = {watch_id: null, revision: 6, until_move_out: true};
    const form = {watch_shift_type: "day", watch_shift_start: "2026-12-14", housing_note: "Тест"};
    assert.equal(change(watch, form, "day", "2026-12-14"), null);
    assert.equal(change(watch, {...form, watch_shift_start: ""}, "day", ""), null);
    for (const previous of ["", "2026-12-21"]) {
        assert.deepEqual({...change(watch, form, "day", previous)}, {
            watch_id: null, expected_revision: 6, effective_on: "2026-12-14", shift_type: "day"
        });
    }
    const calendar = {watch_id: 7, revision: 9};
    assert.equal(change(calendar, form, "night", "2026-12-14").watch_id, 7);
    assert.equal(change(calendar, {...form, watch_shift_period: "8"}, "day", "2026-12-14").watch_id, 8);
});

test("resident corrections preserve unrelated dates, and checkout requires its own button", () => {
    const source = MAP_JS.slice(MAP_JS.indexOf("function residentWatchShiftChange("),
        MAP_JS.indexOf("function renderResidentPanel("));
    const onSubmit = MAP_JS.indexOf('residentEditForm.addEventListener("submit"');
    const body = MAP_JS.slice(MAP_JS.indexOf("event.preventDefault();", onSubmit),
        MAP_JS.indexOf("residentCardSaving = true;", onSubmit));
    const confirmCheckout = {};
    const stay = {occupancy_id: 8, version: 3, start: "2026-12-15T11:39", end: "2027-01-14T10:00"};
    const run = (fields, mode, submitter) => require("node:vm").runInNewContext(
        source + "(function () {" + body + "return JSON.stringify(changes);})()", {
            event: {preventDefault() {}, submitter}, confirmCheckout,
            residentEditForm: {dataset: {mode}}, residentCardActions: {hidden: false},
            residentCardRequest: 1, residentCardSaving: false, controlHeld: true,
            FormData: function () { return Object.entries(fields); },
            openedResident: {revision: 2, stay_edit: stay, watch_shift_edit: {revision: 5}},
            employeePanelBody: {
                querySelector: () => null,
                querySelectorAll: selector => selector.includes(":not([data-changed])") ? [{
                    querySelectorAll: () => ["stay_end", "watch_shift_type", "watch_shift_start", "phone"]
                        .map(name => ({name}))
                }] : []
            }
        });
    const correction = {stay_start: "2026-12-13T14:39", stay_end: "", phone: "",
        watch_shift_type: "night", watch_shift_start: "2026-12-13"};
    assert.deepEqual(JSON.parse(run(correction, "ready", {})), {
        revision: 2, stay: {...stay, start: correction.stay_start}
    });
    const departure = {checkout_at: "2026-12-21T06:30"};
    assert.equal(run(departure, "checkout", null), undefined);
    assert.equal(run(departure, "ready", confirmCheckout), undefined);
    assert.deepEqual(JSON.parse(run(departure, "checkout", confirmCheckout)), {
        revision: 2, stay, checkout: {at: departure.checkout_at, reason: "", confirmed: true}
    });
});

test("room warnings distinguish shared shifts and category exceptions from missing crew data", () => {
    const source = MAP_JS.slice(MAP_JS.indexOf("function assignmentIssue("), MAP_JS.indexOf("const issueSignatures"));
    const {assignmentIssue, placementIssues} = require("node:vm").runInNewContext(
        source + "({assignmentIssue, placementIssues})"
    );
    const missing = assignmentIssue("Не назначены техника и смена");
    assert.ok(missing.missingShift);
    assert.match(missing.text, /замначальника участка/);
    assert.match(missing.text, /без техники/);
    assert.ok(assignmentIssue("Не указана смена").missingShift);
    assert.ok(assignmentIssue("Смена требует уточнения").missingShift);
    for (const reason of ["Не назначена техника", "Найдено несколько назначений",
        "Сверьте назначение техники с новой сменой"]) {
        const issue = assignmentIssue(reason);
        assert.equal(issue.title, reason);
        assert.equal(issue.missingShift, false);
        assert.match(issue.text, /замначальник/);
    }
    const block = {querySelectorAll: () => beds};
    const beds = ["А1", "А2", "А3"].map(bedNumber => ({
        dataset: {bedNumber, shiftLabel: "Ночь", shiftConflict: "Блок А: 3 в ночную смену"},
        closest: () => block
    }));
    assert.equal(placementIssues(beds, false).length, 1);
    assert.match(placementIssues(beds, true)[0].text, /Сменить койку в плане/);
    const reason = "Рабочих и ИТР размещают в разных комнатах.";
    beds[0].dataset.categoryException = "Заселено с исключением. " + reason;
    const issues = placementIssues([beds[0]], false);
    assert.equal(issues.length, 2);
    assert.match(issues[0].text, /А1, А2, А3/);
    assert.match(issues[1].title, /ИТР.*А1/);
    assert.equal(issues[1].details, reason);
    beds[0].dataset.shiftConflict = beds[0].dataset.categoryException = "";
    assert.equal(placementIssues([beds[0]], false).length, 0);
});

function searchFixture() {
    const opened = [];
    const row = (dataset) => ({
        dataset: {queueName: "Примеров Иван", ...dataset}, isConnected: true,
        closest: () => ({dataset: {watchLabel: "Вахта №2", brigade: "3"}}),
        click: () => assert.fail("Search must not confirm an arrival"),
        scrollIntoView() {}, focus() { opened.push(dataset.employee); },
    });
    const choices = [
        row({watchStatus: "return", employee: "17", queueNumber: "77"}),
        row({queuePerson: "18", queueNumber: "78"}),
    ];
    const source = (start, end) => MAP_JS.slice(MAP_JS.indexOf(start), MAP_JS.indexOf(end, MAP_JS.indexOf(start)));
    const {lookup, choose} = require("node:vm").runInNewContext(
        source("function searchWatchLabel(", "function updateDirectoryQuery(") +
        source("function showResidentBed(", "function element(") +
        "({lookup: preparationCandidates, choose: showResidentBed})", {
            window: {}, showingPreparation: true, residentFinder: {blur() {}},
            residentSearchName: value => value.toLowerCase(), mapList: {querySelectorAll: () => []},
            mapModeButtons: ["Вахта №2 · Косарев", "Вахта №1 · Арбузов"].map(title => ({querySelector: () => ({title})})),
            directoryResults: [{id: "employee:17"}, {id: "employee:18"}],
            root: {querySelectorAll: () => choices, querySelector: selector => ({selector, click: () => opened.push(selector)})},
        });
    return {choices, row, lookup, choose, opened};
}

test("unverified Excel matches keep the schedule button and one search result in either order", () => {
    const {lookup, choices, row} = searchFixture();
    const outside = choices[1];
    choices.push(row({queueKey: "excel-1", queueVerify: "true", queuePerson: "18", queueNumber: "78"}));
    for (const query of ["78", "примеров"]) {
        const matches = lookup(query);
        assert.equal(matches.length, query === "78" ? 1 : 2);
        const match = matches.find(item => item.choice === outside);
        assert.equal(match.listButton.selector, "[data-preparation-watch-open]");
        assert.match(match.context, /Вахта Косарева · Вне списка заезда .*сверьте с ОУП/);
        choices.reverse();
    }
});

test("search points to the specific postponed list without returning the employee", () => {
    const {lookup, choose, choices, opened} = searchFixture();
    for (const reason of ["sick", "study", "later"]) {
        choices[0].dataset.watchReason = reason;
        const [match] = lookup("77");
        choose(match);
        assert.equal(opened.shift(), '[data-watch-group-open="' + reason + '"]');
        assert.equal(opened.shift(), "17");
    }
});

test("Excel rows without a directory identity remain separate from namesakes", () => {
    const {lookup, choices, row} = searchFixture();
    choices.push(row({queueKey: "excel-1"}), row({queueKey: "excel-2"}));
    assert.equal(lookup("примеров").length, 4);
});

test("search reveals the pending employee without confirming an arrival or confusing a namesake", () => {
    const {lookup, choose, opened} = searchFixture();
    const matches = lookup("примеров");
    assert.equal(matches.length, 2);
    assert.equal(matches[0].context, "Вахта Косарева · Заезд не подтверждён · Бригада №3");
    assert.match(matches[1].context, /Вне списка заезда/);
    choose(matches[0]);
    assert.deepEqual(opened, ["[data-watch-pending-open]", "17"]);
});

test("live search uses occupied beds before saved places, keeping distinct namesakes and their lists", () => {
    const saved = [1, 2].map(id => ({dataset: {preparationPerson: String(id), preparationName: "Семёнов И.", preparationNumber: "90" + id}}));
    const query = require("node:vm").runInNewContext(
        MAP_JS.slice(MAP_JS.indexOf("function layoutMatches("), MAP_JS.indexOf("function describeLayoutBed(")) +
        MAP_JS.slice(MAP_JS.indexOf("function currentCandidates("), MAP_JS.indexOf("function searchProfile(")) + "currentCandidates", {
            root: {querySelector: () => ({querySelectorAll: () => saved})},
            mapList: {querySelectorAll: () => [{dataset: {occupantId: "1"}}]},
            residentSearchName: s => s.toLowerCase().replace(/ё/g, "е"),
            unsettledEmployees: [{dataset: {employeeId: "3", searchText: "Семенов А. 903", liveGroup: "sick"}}],
            liveListButton: code => code,
        });
    const results = query("семенов");
    assert.equal(results.length, 2);
    assert.equal(results[0].layoutBed, saved[1]);
    assert.equal(results[1].listButton, "sick");
    assert.equal(query("902")[0].layoutBed, saved[1]);
    assert.equal(query("901").length, 0);
});

test("live status counts ignore the header tab and remove a checked-in employee immediately", () => {
    const people = ["outside", "sick", "unsettled"].map(liveGroup => ({dataset: {liveGroup}}));
    const button = liveList => {
        const counter = {dataset: {}};
        return {dataset: {liveList}, querySelector: () => counter, counter};
    };
    const [outside, sick, waiting] = ["outside", "sick", undefined].map(button);
    const nav = {dataset: {}, querySelector: () => null};
    const update = require("node:vm").runInNewContext(
        MAP_JS.slice(MAP_JS.indexOf("function updateLiveCounters("), MAP_JS.indexOf("function startLivePick(")) +
        "updateLiveCounters", {liveButtons: [outside, sick], unsettledPanelToggles: [nav, waiting], unsettledEmployees: people});
    update();
    assert.deepEqual([outside, sick, waiting].map(b => b.counter.textContent), [1, 1, 1]);
    people[0].dataset.liveGroup = "";
    people[1].dataset.liveGroup = "unsettled";
    update();
    assert.deepEqual([outside, sick, waiting].map(b => b.counter.textContent), [0, 0, 2]);
});

test("watch places never replace existing stays or duplicate employees and guests on another bed", () => {
    const make = (bedId, residentId = "", occupantId = "") => ({
        dataset: {bedId, residentId, occupantId, occupied: residentId ? "true" : "false"},
        hasAttribute: key => key === "data-watch-place" && Boolean(bedsByPlace.has(bedId)),
        toggleAttribute: (key, on) => on ? bedsByPlace.add(bedId) : bedsByPlace.delete(bedId),
    });
    const bedsByPlace = new Set(), visiblePlaces = new Map();
    const beds = [make("A1"), make("A2"), make("A3", "7", "8"), make("B1", "9"), make("B2"), make("B3")];
    const watchPlaces = new Map([
        ["A1", {preparationPerson: "8"}], ["A2", {layoutExternal: "9"}],
        ["A3", {preparationPerson: "7"}], ["B2", {preparationPerson: "9"}],
        ["B3", {preparationPerson: "11"}],
    ]);
    const scope = {
        watchPlaces, visiblePlaces, showingPreparation: false,
        mapList: {querySelectorAll: selector => selector === "[data-bed]" ? beds : beds.filter(b => b.dataset.occupied === "true")},
        isTransferredBed: bed => bed.dataset.bedId !== "B3", renderMapBed() {},
    };
    const sync = require("node:vm").runInNewContext(
        MAP_JS.slice(MAP_JS.indexOf("function syncWatchPlaces("), MAP_JS.indexOf("function watchPlace(")) + "syncWatchPlaces", scope);
    const before = beds.map(bed => ({...bed.dataset}));
    sync();
    assert.deepEqual([...visiblePlaces.keys()], ["B2"]);
    assert.deepEqual([...bedsByPlace], ["B2"]);
    assert.deepEqual(beds.map(bed => bed.dataset), before);
    beds[2].dataset.occupied = "false";
    beds[3].dataset.occupied = "false";
    beds[4].dataset.occupied = "true";
    beds[4].dataset.occupantId = "10";
    sync();
    assert.deepEqual([...bedsByPlace], ["A1", "A2", "A3"]);
    scope.showingPreparation = true;
    beds[0].disabled = true;
    sync();
    assert.equal(bedsByPlace.has("A1"), true);
    scope.showingPreparation = false;
    sync();
    assert.equal(bedsByPlace.has("A1"), false);
});

test("compact panels and legends work on floors inserted after the initial render", () => {
    const listeners = {};
    function toggle() {
        return {
            expanded: "false", offsetWidth: 48,
            getAttribute(key) { assert.equal(key, "aria-expanded"); return this.expanded; },
            setAttribute(key, value) { assert.equal(key, "aria-expanded"); this.expanded = value; },
            focus() { this.focused = true; },
        };
    }
    const tools = toggle(), lists = toggle();
    const root = {
        querySelectorAll: () => [tools, lists],
        addEventListener(name, handler) { listeners[name] = handler; },
    };
    require("node:vm").runInNewContext(
        MAP_JS.slice(MAP_JS.indexOf("const compactToggles ="), MAP_JS.indexOf("function applyFilters(")), {root});
    const click = (key, button) => listeners.click({target: {closest: s => s.includes(key) ? button : null}});
    click("[data-map-tools-toggle]", tools);
    assert.equal(tools.expanded, "true");
    click("[data-map-lists-toggle]", lists);
    assert.deepEqual([tools.expanded, lists.expanded], ["false", "true"]);
    listeners.keydown({key: "Escape", target: {closest: () => null}});
    assert.equal(lists.focused, true);
    assert.equal(lists.expanded, "false");
    const legend = toggle();
    click("[data-floor-legend-toggle]", legend);
    assert.equal(legend.expanded, "true");
    click("[data-floor-legend-toggle]", legend);
    assert.equal(legend.expanded, "false");
    click("[data-map-tools-toggle]", tools);
    click("[data-map-mode]", {});
    assert.equal(tools.expanded, "false");
});

test("vacancy button counts the whole active map independently of the visible floor", () => {
    const total = {}, local = {};
    const floor = {hidden: false, querySelector: key => key === "[data-free-bed-count]" ? local : null};
    const bed = {dataset: {occupied: "false"}, hasAttribute: () => false};
    const room = {dataset: {transferStatus: "transferred"}, querySelectorAll: () => [bed]};
    let otherFloors = 8;
    const update = require("node:vm").runInNewContext(
        MAP_JS.slice(MAP_JS.indexOf("function updateSelectionSummary("), MAP_JS.indexOf("const compactToggles =")) + "updateSelectionSummary", {
            syncWatchPlaces() {},
            roomCounts: require("node:vm").runInNewContext(
                MAP_JS.slice(MAP_JS.indexOf("function roomCounts("), MAP_JS.indexOf("function renderRoom(")) + "roomCounts"),
            root: {querySelector: () => null}, floorSections: [floor], selectedFloorRooms: () => [room],
            vacancyToggle: {querySelector: () => total},
            mapList: {querySelectorAll(selector) {
                assert.equal(selector, '[data-room-card][data-transfer-status="transferred"] [data-bed][data-occupied="false"]:not([data-watch-place])');
                return {length: otherFloors + Number(bed.dataset.occupied === "false" && !bed.hasAttribute("data-watch-place"))};
            }},
        });
    update();
    assert.deepEqual([total.textContent, local.textContent], ["9", "1"]);
    bed.hasAttribute = key => key === "data-watch-place";
    update();
    assert.deepEqual([total.textContent, local.textContent], ["8", "0"]);
    bed.hasAttribute = () => false;
    bed.dataset.occupied = "true";
    update();
    assert.deepEqual([total.textContent, local.textContent], ["8", "0"]);
    floor.hidden = true;
    otherFloors = 0;
    update();
    assert.equal(total.textContent, "0");
});

test("saved watch totals use only transferred places in the selected plan, including hidden floors", () => {
    const source = read("../settlement-housing-watch.js");
    const counts = require("node:vm").runInNewContext(
        source.slice(source.indexOf("function updateLayoutCounts("), source.indexOf('root.querySelectorAll("[data-preparation-map]")')) + "updateLayoutCounts",
    );
    function floor(free, occupied, hidden) {
        const labels = {};
        const values = {
            "[data-layout-room]": 2, "[data-layout-room].is-transferred": 1,
            ".is-transferred .settlement-bed.is-free": free,
            ".is-transferred .settlement-bed.is-occupied": occupied,
            ".is-not-transferred .settlement-bed": 6,
        };
        return {hidden, labels, querySelectorAll: key => ({length: values[key]}),
            querySelector: key => (labels[key] = {})};
    }
    const first = floor(2, 4, false);
    const second = floor(5, 1, true);
    assert.equal(counts([first, second]), 7);
    assert.equal(first.labels["[data-free-bed-count]"].textContent, 2);
    assert.equal(second.labels["[data-occupied-bed-count]"].textContent, 1);
    assert.equal(first.labels["[data-selected-unavailable-bed-count]"].textContent, 6);
    assert.equal(counts([floor(0, 6, false)]), 0);
});

test("shift routes come from data attributes of the settlement root", () => {
    [
        "data-clerk-shift-state-url=\"{% url 'settlement_clerk_shift_state' %}\"",
        "data-clerk-shift-open-url=\"{% url 'settlement_clerk_shift_open' %}\"",
        "data-clerk-shift-close-url=\"{% url 'settlement_clerk_shift_close' %}\"",
        "data-clerk-shift-handover-url=\"{% url 'settlement_clerk_shift_handover' %}\""
    ].forEach((attribute) => {
        assert.match(TEMPLATE, new RegExp(attribute.replace(/[{}%[\]()]/g, "\\$&")), attribute);
    });
    assert.match(JS, /root\.dataset\.clerkShiftStateUrl/);
    assert.match(JS, /root\.dataset\.clerkShiftOpenUrl/);
    assert.match(JS, /root\.dataset\.clerkShiftCloseUrl/);
    assert.match(JS, /root\.dataset\.clerkShiftHandoverUrl/);
});

test("shift panel sits inside the existing control panel with three actions", () => {
    const panel = TEMPLATE.slice(
        TEMPLATE.indexOf('class="settlement-control-panel"'),
        TEMPLATE.indexOf('class="settlement-map-mode-panel"')
    );
    assert.ok(panel.length > 0, "control panel markup is present");
    assert.match(panel, /data-clerk-shift/);
    assert.match(panel, /data-clerk-shift-status/);
    assert.match(panel, /data-clerk-shift-watch/);
    assert.match(panel, /data-clerk-shift-open hidden disabled>Открыть смену</);
    assert.match(panel, /data-clerk-shift-close hidden disabled>Закрыть смену</);
    assert.match(panel, /data-clerk-shift-handover hidden disabled>Принять вахту</);
    // Существующие кнопки управления не менялись.
    assert.match(panel, /data-control-acquire disabled>Начать работу</);
    assert.match(panel, /data-control-release disabled>Завершить работу</);
    assert.match(panel, /data-control-feedback/);
});

test("only the actions allowed by the server state are shown", () => {
    assert.match(JS, /function shiftMode\(payload\)/);
    assert.match(JS, /if \(!payload \|\| blockedByWatch\(payload\)\) return "";/);
    assert.match(JS, /openShift && openShift\.is_mine && payload\.can_close\) return "close";/);
    assert.match(JS, /openShift && !openShift\.is_mine && payload\.can_handover\) return "handover";/);
    assert.match(JS, /!openShift && payload\.can_open\) return "open";/);
    assert.match(JS, /setHidden\(openButton, mode !== "open"\);/);
    assert.match(JS, /setHidden\(closeButton, mode !== "close"\);/);
    assert.match(JS, /setHidden\(handoverButton, mode !== "handover"\);/);
    assert.match(JS, /openButton\.disabled = mode !== "open";/);
    assert.match(JS, /closeButton\.disabled = mode !== "close";/);
    assert.match(JS, /handoverButton\.disabled = mode !== "handover";/);
});

test("watchnight status shows the watch, my shift and a foreign open shift", () => {
    assert.match(JS, /"Вахта: " \+ \(period\.name \|\| ""\)/);
    assert.match(JS, /"Смена открыта: " \+ \(openShift\.clerk_name \|\| ""\)/);
    assert.match(JS, /"Смена открыта другим делопроизводителем: "/);
    assert.match(JS, /var text = "Смена не открыта";/);
    assert.match(JS, /blockedByWatch\(state\.payload\)/);
});

test("handover requires a reason and close sends the shift id", () => {
    assert.match(JS, /var reason = askReason\("Причина приёма вахты"\);/);
    assert.match(JS, /if \(!reason\) return;/);
    assert.match(JS, /var value = window\.prompt\(question\);/);
    assert.match(JS, /\{reason: reason\},/);
    assert.match(JS, /shift_id: state\.payload\.open_shift\.id/);
    assert.match(JS, /root\.dataset\.clerkShiftCloseUrl, payload/);
});

test("after open or handover the map is asked to take control if the lease is free", () => {
    assert.match(JS, /function ensureControlLease\(\)/);
    assert.match(JS, /if \(root\.dataset\.controlState === "held"\) return;/);
    assert.match(JS, /if \(!acquireButton\.disabled\) \{\s+acquireButton\.click\(\);/);
    assert.match(JS, /return loadShiftState\(\)\.then\(ensureControlLease\);/);
    assert.match(JS, /if \(lease && lease\.acquired\) \{/);
    // Закрытие смены не тянет acquire за собой.
    const closeSource = JS.match(/function closeShift\(\) \{[\s\S]*?\n    \}\n/)[0];
    assert.doesNotMatch(closeSource, /ensureControlLease/);
});

test("shift errors are shown in the control panel", () => {
    assert.match(JS, /function showMessage\(message, isError\)/);
    assert.match(JS, /controlFeedback\.textContent = message;/);
    assert.match(JS, /error\.httpStatus = response\.status;/);
    assert.match(JS, /if \(error && error\.httpStatus === 409\) \{/);
    assert.match(JS, /showShiftError\(/);
    assert.match(JS, /"Не удалось загрузить состояние смены\."/);
    assert.doesNotMatch(JS, /innerHTML/);
    assert.doesNotMatch(JS, /style\.display/);
});

test("the map script and the room card were not changed for the shift panel", () => {
    assert.doesNotMatch(MAP_JS, /clerkShift|data-clerk-shift/);
    assert.doesNotMatch(ROOM_CARD, /clerk-shift|data-clerk-shift/);
    assert.match(JS, /root\.querySelector\("\[data-control-feedback\]"\)/);
    assert.match(JS, /root\.querySelector\("\[data-control-acquire\]"\)/);
});

test("new styles are additive and the map geometry is untouched", () => {
    assert.match(CSS, /\.settlement-clerk-shift \{/);
    assert.match(CSS, /\.settlement-clerk-shift-copy \{/);
    assert.match(CSS, /\.settlement-clerk-shift-actions button \{/);
    assert.match(CSS, /\.settlement-clerk-shift-actions button\[hidden\]/);
    assert.doesNotMatch(CSS, /--settlement-room-min-height:\s*\d+px/);
    assert.doesNotMatch(CSS, /--settlement-bed-card-min-height:\s*\d+px/);
});

test("bed confirmations use one non-blocking overlay outside the map layout", () => {
    const watch = read("../settlement-housing-watch.js");
    const styles = read("../../css/settlement-housing-watch.css");
    assert.equal(TEMPLATE.match(/data-map-notice/g)?.length, 1);
    assert.doesNotMatch(TEMPLATE, /data-preparation-status|data-swap-notice/);
    assert.match(styles, /\.settlement-map-notice \{[^}]*position: fixed;[^}]*pointer-events: none;/);
    assert.match(watch, /if \(!queueSelection\) notifyMap\(/);
    assert.match(watch, /notifyMap\("Состав комнаты изменился\. Обновите карту\.", true\)/);
    assert.match(watch, /new CustomEvent\("settlement:map-notice"/);
    assert.match(MAP_JS, /addEventListener\("settlement:map-notice"/);
    assert.match(MAP_JS, /clearTimeout\(noticeTimer\)/);
    assert.match(MAP_JS, /setTimeout\(clearMapNotice, isError \? 6000 : 2500\)/);
});

test("check-in, map, watch plan, preparation and clerk shift assets are versioned and load in order", () => {
    const mapIndex = TEMPLATE.indexOf("js/settlement-clerk.js");
    const shiftIndex = TEMPLATE.indexOf("js/settlement-clerk-shift.js");
    const externalIndex = TEMPLATE.indexOf("js/settlement-external-residents.js");
    assert.ok(mapIndex > 0 && shiftIndex > mapIndex, "shift panel loads after the map");
    assert.ok(externalIndex > shiftIndex, "external residents stay last");
    const checkinIndex = TEMPLATE.indexOf("js/settlement-bed-checkin.js");
    const watchIndex = TEMPLATE.indexOf("js/settlement-housing-watch.js");
    const turnoverIndex = TEMPLATE.indexOf("js/settlement-turnover.js");
    const prepIndex = TEMPLATE.indexOf("js/settlement-temporary-placement.js");
    assert.ok(checkinIndex >= 0 && checkinIndex < mapIndex);
    assert.ok(mapIndex < watchIndex && watchIndex < turnoverIndex && turnoverIndex < prepIndex && prepIndex < shiftIndex);
    const versionedScripts = TEMPLATE.match(/<script src="{% static 'js\/[^']+\.js' %\}\?v=\{\{ static_asset_release \}\}-[a-z0-9-]+">/g);
    assert.equal(versionedScripts?.length, 11);
    const diagnosticsIndex = TEMPLATE.indexOf("js/settlement-map-diagnostics.js");
    assert.ok(diagnosticsIndex > 0 && diagnosticsIndex < mapIndex);
    assert.ok(TEMPLATE.includes("{% block heartbeat_asset_suffix %}-clerk-layout-v1"));
    const timeIndex = TEMPLATE.indexOf("js/settlement-time-presets.js");
    assert.ok(timeIndex > 0 && timeIndex < checkinIndex);
    assert.match(TEMPLATE, /settlement-time-presets\.js[^\n]*-clock-v1/);
    assert.match(TEMPLATE, /settlement-turnover\.js[^\n]*-v2">/);
    assert.match(TEMPLATE, /settlement-turnover\.css[^\n]*-v2">/);
    assert.match(TEMPLATE, /settlement-housing-watch\.css[^\n]*-v23-watch-controls/);
    assert.match(TEMPLATE, /settlement-bed-checkin\.js[^\n]*-checkin-v11-clock/);
    assert.match(TEMPLATE, /settlement-clerk\.js[^\n]*-settlement-map-v90-clock/);
    assert.match(TEMPLATE, /settlement-floor-fit\.css[^\n]*-floor-fit-v1">/);
    assert.ok(TEMPLATE.indexOf("settlement-floor-fit.css") > TEMPLATE.indexOf("newcomer_assets.html"));
    assert.match(TEMPLATE, /Вне списка заезда <b data-preparation-watch-count>/);
    assert.match(TEMPLATE, /id="preparation-watch-title">Вне списка заезда</);
    assert.match(TEMPLATE, /settlement-housing-watch\.js[^\n]*-v26-watch-issue-help">/);
    assert.match(TEMPLATE, /settlement-temporary-placement\.js[^\n]*-settlement-map-v41-shared-map/);
    assert.match(TEMPLATE, /js\/settlement-clerk-shift\.js[\s\S]{0,90}settlement-map-v41/);
});
