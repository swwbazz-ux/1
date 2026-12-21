"use strict";
const {excavatorScreenSource} = require("./excavator-screen-source");
const assert = require("node:assert/strict");
const {driverScreenSource} = require("./driver-screen-source");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const templates = process.env.ROLE_RECONCILIATION_TEMPLATE_ROOT || path.resolve(__dirname, "../../../templates");
const driver = driverScreenSource();
const excavator = excavatorScreenSource(path.join(templates, "trips/excavator_work.html"));
// The existing brace extractor understands comments and quoted braces; use it
// to execute the production functions, never a test copy of their algorithm.
const helperSource = fs.readFileSync(path.join(__dirname, "operational-fragment-runtime.test.js"), "utf8");
const helperStart = helperSource.indexOf("function extractBraceBlock(");
const helperEnd = helperSource.indexOf("\nfunction createExcavatorRefreshRuntime", helperStart);
const helperContext = {assert};
vm.runInNewContext(helperSource.slice(helperStart, helperEnd), helperContext);
const extract = (source, signature) => helperContext.extractBraceBlock(source, signature, signature);

function roleRuntime(role) {
    const driverRole = role === "driver";
    const source = driverRole ? driver : excavator;
    const selector = driverRole ? "[data-driver-shell]" : "[data-eo-shell]";
    let current;
    let requestCount = 0;
    let replacements = 0;
    let restored = 0;
    let version = 101;
    let badRoot = false;
    let bindFailure = false;
    let modal = false;
    let dirty = false;
    let serverShift = "528";
    let carried = null;
    let now = 0;
    const pending = [];
    const requestedVersions = [];
    const stored = [];
    const marks = [], proofs = [];
    function shell(loaded = false) {
        return {
            dataset: {activeTab: "manifest", eoActiveTab: "events", driverHasLoadedTrip: String(loaded), driverActiveTripId: loaded ? "810" : "", eoHasPendingFieldEvents: "false",
                eoServerShiftId: serverShift, eoCurrentExcavatorId: "5", eoAccessId: "6", eoEmployeeId: "7"},
            captureWorkDrafts() { return dirty ? {face: {loadingBlock: "249"}} : null; },
            contains: () => false,
            querySelector(q) {
                if (driverRole && q === "[data-driver-shift-close-form]" && dirty) return {dataset: {driverShiftDirty: "true"}};
                if (driverRole && q.includes(".is-touch-armed") && modal) return {};
                if (!driverRole && q === '[data-eo-screen="face"]' && dirty) return {hidden: this.dataset.eoActiveTab !== "face", dataset: {eoFaceDirty: "true"}};
                return null;
            },
            querySelectorAll: () => [],
            replaceWith(next) { replacements++; current = next; },
        };
    }
    current = shell();
    const document = {
        hidden: false,
        activeElement: null,
        body: {dataset: {operationalStateVersion: "100"}},
        querySelector(q) {
            if (q === selector) return current;
            if (!driverRole && q.includes(".eo-truck-card.is-pending") && modal) return {};
            return null;
        },
        getElementById: () => null,
        querySelectorAll: () => [],
    };
    const window = {
        sessionStorage: {setItem: (key, value) => stored.push([key, value])},
        AppRealtime: {markApplied: value => marks.push(value), reportTransportSuccess: proof => proofs.push(proof)},
        AppOperationalFragment: {
            request(_role, target) {
                assert.equal(_role, role);
                requestCount++;
                requestedVersions.push(target);
                return new Promise((resolve, reject) => pending.push({resolve, reject}));
            },
            parseRoot: () => badRoot ? null : shell(true),
            captureView: () => ({scroll: ++now}),
            restoreView(_shell, saved) {assert.ok(saved.scroll); restored++;},
        },
        bindDriverMobileShell() {if (bindFailure) throw new Error("DOM init failed");},
        bindMobileShiftScreens() {if (bindFailure) throw new Error("DOM init failed");},
        async initExcavatorWorkShell(drafts) { carried = drafts; },
    };
    const context = {
        window, document, Promise, Array,
        syncDriverTabMarkup: (root, tab) => {root.dataset.activeTab = tab;},
        playDriverDumpPointAlert() {}, playDriverAssignmentAlert() {}, playDriverReleaseOfferCue() {},
        readExcavatorAssignmentSnapshot: () => ({}), syncExcavatorAssignmentSnapshot() {},
        scheduleExcavatorViewportHeightSync() {},
    };
    const functions = driverRole ? [
        extract(source, "function isDriverOperationalRefreshUnsafe(shell)"),
        extract(source, "window.applyOperationalStateRefresh = function (context)"),
    ] : [
        "var excavatorWorkMutationGeneration = 0; var excavatorWorkRefreshRequestGeneration = 0; var excavatorWorkAppliedRequestGeneration = 0;",
        extract(source, "function hasFreshExcavatorFieldEvents()"),
        extract(source, "function isExcavatorRefreshUnsafe(options)"),
        extract(source, "function storeExcavatorRealtimeVersion(version)"),
        extract(source, "function refreshExcavatorWorkFromServer(options)"),
        extract(source, "window.applyOperationalStateRefresh = function (context)"),
    ];
    vm.runInNewContext(functions.join(";\n"), context);
    return {
        apply: (target = 101) => window.applyOperationalStateRefresh({version: target, events: [], foregroundReconcile: true}),
        resolve(index = pending.length - 1) {pending[index].resolve({version, html: "<main></main>"});},
        reject(index = pending.length - 1) {const error = new Error("first fragment interrupted"); error.name = "AbortError"; pending[index].reject(error);},
        setVersion(value) {version = value;}, setBadRoot(value) {badRoot = value;}, setBindFailure(value) {bindFailure = value;},
        setModal(value) {modal = value;}, setDirty(value) {dirty = value;},
        setServerShift(value) {serverShift = value;}, draft: () => carried,
        setHidden(value) {document.hidden = value;},
        replaceExternally() {current = shell();},
        setTab(value) {current.dataset[driverRole ? "activeTab" : "eoActiveTab"] = value;},
        tab: () => current.dataset[driverRole ? "activeTab" : "eoActiveTab"],
        loaded: () => current.dataset.driverHasLoadedTrip === "true",
        requestCount: () => requestCount, replacements: () => replacements, restored: () => restored,
        applied: () => Number(document.body.dataset.operationalStateVersion),
        requestedVersions, marks, stored, proofs, window,
    };
}

test("excavator: two hidden drafts survive without reverting a dispatcher's unrelated settings", () => {
    const inputs = {
        "[data-eo-face-block]": {value: "4"},
        "[data-eo-rock-select]": {value: "new-rock"},
    };
    const context = {
        shell: {querySelector: selector => inputs[selector]},
        faceScreen: {dataset: {eoFaceDirty: "true"}},
        shiftScreen: {dataset: {eoShiftDirty: "true"}, querySelectorAll: () => []},
        shiftFuelInput: {value: "65"}, shiftHoursInput: {value: "1824"}, shiftFormError: null,
        appliedExcavatorSettingsSnapshot: JSON.stringify({loadingBlock: "4", rockTypeId: "old-rock", dumpPointIds: ["1"]}),
        currentExcavatorSettingsSnapshot: () => JSON.stringify({loadingBlock: "249", rockTypeId: "old-rock", dumpPointIds: ["1"]}),
        syncCoordinateControls() {}, updateApplySettingsState() {}, updateShiftActionState() {}, updateShiftFuelLiters() {},
    };
    vm.runInNewContext([
        extract(excavator, "shell.captureWorkDrafts = function ()"),
        extract(excavator, "function restoreFaceDraft(face)"),
        extract(excavator, "function restoreShiftDraft(shift)"),
    ].join(";\n"), context);
    const drafts = context.shell.captureWorkDrafts();
    assert.deepEqual(Object.keys(drafts.face), ["loadingBlock"]);
    context.shiftFuelInput.value = context.shiftHoursInput.value = "";
    context.restoreFaceDraft(drafts.face);
    context.restoreShiftDraft(drafts.shift);
    assert.equal(inputs["[data-eo-face-block]"].value, "249");
    assert.equal(inputs["[data-eo-rock-select]"].value, "new-rock");
    assert.equal(context.shiftFuelInput.value, "65");
    assert.equal(context.shiftHoursInput.value, "1824");
});

test("excavator: Work receives successive assignments with a hidden draft, never across shifts", async () => {
    const r = roleRuntime("excavator");
    r.setTab("trucks");
    r.setDirty(true);
    for (const version of [101, 102]) {
        r.setVersion(version);
        const apply = r.apply(version);
        r.resolve();
        assert.equal((await apply).applied, true);
        assert.equal(r.draft().face.loadingBlock, "249");
        assert.equal(r.tab(), "trucks");
    }
    r.setServerShift("529");
    r.setVersion(103);
    const next = r.apply(103);
    r.resolve();
    assert.equal((await next).deferred, true);
    assert.equal(r.replacements(), 2);
    assert.equal(r.applied(), 102);
});

test("excavator: opening the draft during the fragment request protects active editing", async () => {
    const r = roleRuntime("excavator");
    r.setTab("trucks");
    r.setDirty(true);
    const apply = r.apply();
    r.setTab("face");
    r.resolve();
    assert.equal((await apply).deferred, true);
    assert.equal(r.replacements(), 0);
    assert.equal(r.applied(), 100);
});

for (const role of ["driver", "excavator"]) {
    test(`${role}: interrupted first fragment retains applied version and next truth restores loaded state`, async () => {
        const r = roleRuntime(role);
        const first = r.apply(); r.reject();
        assert.equal((await first).deferred, true);
        assert.equal(r.applied(), 100);
        assert.equal(r.replacements(), 0);
        const second = r.apply(); r.resolve();
        assert.equal((await second).applied, true);
        assert.equal(r.applied(), 101);
        assert.equal(r.loaded(), true);
        assert.equal(r.replacements(), 1);
    });
    test(`${role}: concurrent triggers share one fragment owner`, async () => {
        const r = roleRuntime(role);
        const first = r.apply(), second = r.apply();
        assert.equal(r.requestCount(), 1);
        r.resolve();
        assert.equal((await first).applied, true);
        assert.equal((await second).applied, true);
        assert.equal(r.replacements(), 1);
    });
    test(`${role}: wrong selector never acknowledges pending version`, async () => {
        const r = roleRuntime(role); r.setBadRoot(true);
        const apply = r.apply(); r.resolve();
        assert.equal((await apply).deferred, true);
        assert.equal(r.applied(), 100);
    });
    test(`${role}: initialization failure after replacement never acknowledges version`, async () => {
        const r = roleRuntime(role); r.setBindFailure(true);
        const apply = r.apply(); r.resolve();
        assert.equal((await apply).deferred, true);
        assert.equal(r.applied(), 100);
        assert.equal(r.replacements(), 1);
        r.setBindFailure(false);
        const retry = r.apply(); r.resolve();
        assert.equal((await retry).applied, true);
        assert.equal(r.applied(), 101);
    });
    test(`${role}: hidden page, open modal and dirty form defer without GET or replacement`, async () => {
        const r = roleRuntime(role);
        r.setHidden(true); assert.equal((await r.apply()).deferred, true);
        r.setHidden(false); r.setModal(true); assert.equal((await r.apply()).deferred, true);
        r.setModal(false); r.setDirty(true); assert.equal((await r.apply()).deferred, true);
        assert.equal(r.requestCount(), 0);
        r.setDirty(false); const apply = r.apply(); r.resolve();
        assert.equal((await apply).applied, true);
        assert.equal(r.requestCount(), 1);
    });
    test(`${role}: background entered during GET defers and leaves version pending`, async () => {
        const r = roleRuntime(role); const apply = r.apply();
        r.setHidden(true); r.resolve();
        assert.equal((await apply).deferred, true);
        assert.equal(r.applied(), 100);
        assert.equal(r.replacements(), 0);
    });
    test(`${role}: tab selected while GET runs and scroll snapshot survive replacement`, async () => {
        const r = roleRuntime(role); const apply = r.apply();
        r.setTab("shift"); r.resolve(); await apply;
        assert.equal(r.tab(), "shift"); assert.equal(r.restored(), 1);
    });
    test(`${role}: empty event delta still reconciles server truth and acknowledges actual payload version`, async () => {
        const r = roleRuntime(role); r.setVersion(105);
        const apply = r.apply(); r.resolve();
        assert.equal((await apply).version, 105);
        assert.equal(r.requestCount(), 1);
    });
}

test("driver: stale GET cannot overwrite a shell replaced by successful POST", async () => {
    const r = roleRuntime("driver"); const apply = r.apply();
    r.replaceExternally(); r.resolve();
    assert.equal((await apply).deferred, true);
    assert.equal(r.applied(), 100);
    assert.equal(r.replacements(), 0);
});

test("driver: same-owner newer target never claims the earlier fragment reflects that target", async () => {
    const r = roleRuntime("driver");
    const first = r.apply(101), later = r.apply(103);
    r.resolve();
    assert.equal((await first).version, 101);
    assert.equal((await later).version, 101);
    assert.equal(r.requestCount(), 1);
});

test("excavator POST acknowledgement maps server IDs but leaves DOM applied version unchanged", async () => {
    const badge = {dataset: {eoOfflineEventId: "event", eoLocalTripId: "local"}};
    const card = {dataset: {eoOfflineEventId: "event", eoLocalOpenTripId: "local"}};
    const requested = [];
    const document = {body: {dataset: {operationalStateVersion: "100"}}, querySelector: () => badge};
    const window = {AppRealtime: {requestReconcile: (...args) => requested.push(args)}, sessionStorage: {setItem() {}}, setTimeout() {}, clearTimeout() {}};
    const truckLoadProjections = new WeakMap([[card, {eventId: "event"}]]);
    const context = {window, document, Promise, freeBucketController: null, cardByTruckId: () => card, downtimeCard: null, truckLoadProjections, refreshLocalShiftFact() {}, refreshLocalDowntime() {}};
    vm.runInNewContext(extract(excavator, "window.confirmExcavatorFieldEvent = function (event, result)"), context);
    await window.confirmExcavatorFieldEvent({event_type: "excavator.trip.loaded", event_id: "event", payload: {truck_id: 8}}, {server_version: 101, server_ids: {trip_id: 810}});
    assert.equal(document.body.dataset.operationalStateVersion, "100");
    assert.equal(badge.dataset.tripId, "810");
    assert.equal(card.dataset.eoOpenTripId, "810");
    assert.equal(badge.dataset.eoLocalTripId, undefined);
    assert.equal(card.dataset.eoLocalOpenTripId, undefined);
    assert.equal(truckLoadProjections.has(card), false);
    assert.deepEqual(requested, [["offline_excavator_events_confirmed", 101]]);
});

test("driver outbox acknowledgement uses only common reconciliation owner", () => {
    const calls = [];
    const window = {AppRealtime: {requestReconcile: (...args) => calls.push(args)}, setTimeout() {}};
    const context = {window, driverOfflineContext() {}, renderDriverOfflineState() {}, playDriverVoice() {}, showDriverToast() {}};
    vm.runInNewContext(extract(driver, "function driverOfflineBindings()") + "\nvar bindings = driverOfflineBindings();", context);
    context.bindings.onConfirmed({event_type: "driver.trip.unloaded"}, {server_version: 109});
    assert.deepEqual(calls, [["driver_offline_event_confirmed", 109]]);
});

test("driver downtime acknowledgement records the server id and reconciles without a version", () => {
    // Версия не передаётся нарочно: опрос «после версии» не вернул бы наш же простой,
    // а он — доказательство для applyOperationalStateRefresh, что экран подменять не нужно.
    const calls = [];
    const window = {AppRealtime: {requestReconcile: (...args) => calls.push(args)}};
    const context = {window, driverOfflineContext() {}, renderDriverOfflineState() {}, playDriverVoice() {}, showDriverToast() {}};
    vm.runInNewContext(extract(driver, "function driverOfflineBindings()") + "\nvar bindings = driverOfflineBindings();", context);
    context.bindings.onConfirmed({event_type: "driver.downtime.ended"}, {server_version: 109, server_ids: {downtime_event_id: 59}});
    assert.deepEqual(calls, [["driver_offline_event_confirmed"]]);
    assert.deepEqual(Array.from(window.driverOwnDowntimeEventIds), ["59"]);
});

test("driver refresh skips the DOM when the fragment equals the applied snapshot", async () => {
    const r = roleRuntime("driver");
    r.window.driverFragmentSnapshot = () => ({full: "same", core: "same"});
    r.window.driverAppliedFragmentSnapshot = {full: "same", core: "same"};
    const first = r.apply(101);
    r.resolve();
    const result = await first;
    assert.equal(result.applied, true);
    assert.equal(result.skipped, "unchanged");
    assert.equal(r.replacements(), 0);
    assert.equal(r.applied(), 101);
});

test("driver refresh skips the DOM for its own confirmed downtime but not for foreign events", async () => {
    const r = roleRuntime("driver");
    let full = 0;
    r.window.driverFragmentSnapshot = () => ({full: "fresh-" + (++full), core: "core"});
    r.window.driverAppliedFragmentSnapshot = {full: "fresh-0", core: "core"};
    r.window.driverOwnDowntimeEventIds = ["59"];
    const own = [{version: 102, type: "downtime_changed", object_id: 59, payload: {event_id: 59}}];
    r.setVersion(102);
    const first = r.window.applyOperationalStateRefresh({version: 102, events: own, foregroundReconcile: true});
    r.resolve();
    assert.equal((await first).skipped, "own_downtime");
    assert.equal(r.replacements(), 0);
    assert.equal(r.window.driverDomBehindBaseline, true);
    const foreign = [{version: 103, type: "downtime_changed", object_id: 60, payload: {event_id: 60}}];
    r.setVersion(103);
    const second = r.window.applyOperationalStateRefresh({version: 103, events: foreign, foregroundReconcile: true});
    r.resolve();
    assert.equal((await second).skipped, undefined);
    assert.equal(r.replacements(), 1);
    assert.equal(r.window.driverDomBehindBaseline, false);
});

test("driver applies a newer catalog fragment delivered with an own downtime acknowledgement", async () => {
    const r = roleRuntime("driver");
    r.window.driverFragmentSnapshot = () => ({full: "archived-reason", core: "work"});
    r.window.driverAppliedFragmentSnapshot = {full: "active-reason", core: "work"};
    r.window.driverOwnDowntimeEventIds = ["59"];
    r.setVersion(103);
    const result = r.window.applyOperationalStateRefresh({
        version: 102, events: [{version: 102, type: "downtime_changed", object_id: 59}]
    });
    r.resolve();
    assert.equal((await result).skipped, undefined);
    assert.equal(r.replacements(), 1);
    assert.equal(r.applied(), 103);
});

test("driver refresh applies for real when a hidden tab was opened after an own downtime", async () => {
    const r = roleRuntime("driver");
    r.window.driverFragmentSnapshot = () => ({full: "same", core: "same"});
    r.window.driverAppliedFragmentSnapshot = {full: "same", core: "same"};
    r.window.driverForceFragmentApply = true;
    const first = r.apply(101);
    r.resolve();
    assert.equal((await first).skipped, undefined);
    assert.equal(r.replacements(), 1);
    assert.equal(r.window.driverForceFragmentApply, false);
});

for (const role of ["driver", "excavator"]) {
    test(`${role}: outbox count feeds common machine and empty queue never asserts transport success`, () => {
        const label = {textContent: ""}, count = {setAttribute() {}};
        const indicator = {querySelector: q => q.endsWith("label]") ? label : count};
        const current = {
            dataset: {},
            querySelector: q => q === ".driver-online" ? {setAttribute() {assert.fail("Queue renderer must not own connection status");}} : q.endsWith("label]") ? label : count,
        };
        const events = [], requests = [];
        const window = {
            dispatchEvent: event => events.push(event.detail),
            AppRealtime: {requestReconcile: reason => requests.push(reason)},
        };
        const context = {
            window,
            document: {querySelector: q => q === "[data-eo-offline-sync]" ? indicator : current},
            navigator: {onLine: true},
            CustomEvent: function (_type, options) {this.detail = options.detail;},
            driverOfflineEvents: [], applyDriverOfflineProjection() {},
        };
        const source = role === "driver" ? driver : excavator;
        const fn = role === "driver" ? "renderDriverOfflineState" : "renderExcavatorOfflineStatus";
        if (role === "excavator") vm.runInNewContext(extract(source, "function hasExcavatorParkedRoleEvents("), context);
        vm.runInNewContext(extract(source, `function ${fn}(`), context);
        context[fn]({pending: 2, total: 5, attention: 3, events: []});
        assert.equal(window.operationalOutboxPendingCount, 2);
        assert.equal(events[0].pendingCount, 2);
        if (role === "excavator") {
            assert.equal(label.textContent, "Действие сохранено");
            assert.equal(indicator.hidden, false);
        }
        context[fn]({pending: 0, total: 3, attention: 3, events: []});
        assert.equal(window.operationalOutboxPendingCount, 0);
        assert.equal(events[1].pendingCount, 0);
        assert.equal(label.textContent, role === "driver" ? "Онлайн" : "");
        if (role === "excavator") {
            assert.equal(indicator.hidden, true);
            assert.equal(events[1].reviewCount, 3);
        }
        assert.equal(requests.length, 1);
    });
}


test("Excavator only guards the screen while a recent first delivery is in progress", () => {
    const now = Date.parse("2026-12-07T03:15:00Z");
    const event = {occurred_at: new Date(now - 1000).toISOString(), sync_state: "syncing", attempt_count: 0};
    const window = {eoExcavatorTransportEvents: [event]};
    const context = {window, Date: {now: () => now, parse: Date.parse}};
    vm.runInNewContext(extract(excavator, "function hasFreshExcavatorFieldEvents()"), context);
    assert.equal(context.hasFreshExcavatorFieldEvents(), true);
    event.attempt_count = 1;
    assert.equal(context.hasFreshExcavatorFieldEvents(), false);
    event.attempt_count = 0;
    event.sync_state = "pending";
    event.occurred_at = new Date(now - 18000).toISOString();
    assert.equal(context.hasFreshExcavatorFieldEvents(), false);
    event.occurred_at = new Date(now - 1000).toISOString();
    event.sync_state = "conflict";
    assert.equal(context.hasFreshExcavatorFieldEvents(), false);
});

test("excavator direct fragment reports successful transport only after genuine DOM initialization", async () => {
    const r = roleRuntime("excavator"); r.setBindFailure(true);
    const failed = r.apply(); r.resolve(); await failed;
    assert.equal(r.proofs.length, 0);
    r.setBindFailure(false); const applied = r.apply(); r.resolve(); await applied;
    assert.equal(r.proofs.length, 1);
    assert.equal(r.proofs[0].channel, "fragment");
    assert.equal(r.proofs[0].serverVersion, 101);
});
