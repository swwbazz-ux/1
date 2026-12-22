"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const templates = path.resolve(__dirname, "../../../templates");
const base = fs.readFileSync(path.join(templates, "base.html"), "utf8");
const policy = fs.readFileSync(path.join(templates, "includes/dispatcher_realtime.js"), "utf8");
const screens = base.match(/screens:\s*(\[[\s\S]*?\]),\s*customRefreshPaths:/)[1];

function configure(pathname, {document = {querySelector: () => null}, handler, ...runtime} = {}) {
    const location = new URL(pathname, "https://dispatcher.localhost");
    const config = {screens: vm.runInNewContext(screens), observerPollIntervalMs: 15000};
    const window = {
        AppRealtimeConfig: config, applyOperationalStateRefresh: handler, getSelection: () => null,
        AppOperationalFragment: {captureView() {}, restoreView() {}}
    };
    vm.runInNewContext(policy, {
        document, window, location, URL, URLSearchParams, AbortController, setTimeout, clearTimeout, ...runtime
    });
    const screen = config.screens.find(item => new RegExp(item.path).test(pathname));
    return {screen, refresh: window.applyOperationalStateRefresh};
}

test("dispatcher keeps live handlers and the connection indicator never tracks pending data", () => {
    const handler = () => {};
    for (const uri of ["/dispatcher/control/", "/dispatcher/shift-reports/trucks/", "/reports/shift-analytics/"]) {
        const {screen, refresh} = configure(uri, {handler});
        assert.equal(screen.mode, "custom", uri);
        assert.equal(screen.transportIndicator, true, uri);
        assert.equal(refresh, handler);
    }
    for (const uri of ["/dispatcher/new/", "/reports/new/"]) {
        const {screen, refresh} = configure(uri);
        assert.equal(screen.mode, "connection", uri);
        assert.equal(screen.transportIndicator, true, uri);
        assert.equal(screen.persistDeliveryCursor, false);
        assert.equal(refresh, undefined);
    }
});

test("dispatcher refreshes existing result lists without replacing the editor", () => {
    for (const [uri, marker] of [
        ["/dispatcher/catalog/excavators/", ".dispatcher-catalog-list"],
        ["/dispatcher/catalog/downtimes/driver/", "[data-catalog-order-list]"],
        ["/dispatcher/catalog/dump-points/", "[data-catalog-order-list]"],
        ["/reports/templates/", ".table-wrap"],
        ["/reports/volume/", ".management-linked-report-content"],
        ["/dispatcher/shift-log/", ".dispatcher-analytics-grid"],
    ]) {
        const document = {querySelector: selector => selector.includes(marker), querySelectorAll: () => []};
        const {screen, refresh} = configure(uri, {document});
        assert.equal(screen.mode, "custom", uri);
        assert.equal(screen.transportIndicator, true);
        assert.equal(screen.persistDeliveryCursor, false);
        assert.equal(typeof refresh, "function");
    }
});

test("dispatcher reports keep the old results during input and stale responses, then refresh in place", async () => {
    let focused = false, replacements = 0, serverVersion = 2;
    const current = {
        querySelector: () => null, querySelectorAll: () => [], isEqualNode: () => false,
        replaceWith(next) { assert.equal(next, fresh); replacements++; }
    };
    const fresh = {querySelector: () => null, querySelectorAll: () => []};
    const document = {
        querySelector: selector => selector.includes(".dispatcher-reports-layout") ? current : null,
        querySelectorAll: selector => selector.includes(".dispatcher-reports-layout") ? [current] : [],
        activeElement: {matches: () => focused, closest: () => null}
    };
    let onResponse = () => { focused = true; };
    const {screen, refresh} = configure("/dispatcher/reports/", {
        document,
        fetch: async () => ({
            ok: true, headers: {get: () => "text/html"},
            text: async () => { onResponse(); return "report"; }
        }),
        DOMParser: class {
            parseFromString() {
                return {
                    body: {dataset: {operationalStateVersion: serverVersion}},
                    querySelectorAll: selector => selector.includes(".dispatcher-reports-layout") ? [fresh] : []
                };
            }
        },
    });
    assert.equal(screen.mode, "custom");
    assert.equal(screen.transportIndicator, true);
    const context = {version: 2, isCurrentSnapshot: v => v === 2};
    assert.equal((await refresh(context)).deferred, true);
    focused = false;
    onResponse = () => {};
    assert.equal((await refresh({...context, isCurrentSnapshot: () => false})).deferred, true);
    serverVersion = 1;
    assert.equal((await refresh(context)).deferred, true);
    assert.equal(replacements, 0);
    serverVersion = 0; // Обычные отчёты без метки версии.
    assert.equal((await refresh(context)).applied, true);
    assert.equal(replacements, 1);
});

test("dispatcher background refresh follows the applied period and waits while filters are changing", async () => {
    const location = new URL("https://dispatcher.localhost/dispatcher/reports/");
    const form = new EventTarget();
    form.fields = {date: "2026-12-14", shift_type: "day"};
    const layout = {querySelector: () => null, isEqualNode: () => true};
    const document = {
        querySelector: selector => selector === "[data-report-period]" ? form
            : selector.includes(".dispatcher-reports-layout") ? layout : null,
        querySelectorAll: selector => selector.includes(".dispatcher-reports-layout") ? [layout] : [form],
        body: {dataset: {}}
    };
    const requests = [];
    const {refresh} = configure(location.pathname, {
        document, location,
        FormData: class { constructor(node) { return node.fields; } },
        DOMParser: class { parseFromString() { return document; } },
        fetch: async url => {
            requests.push(url.search);
            return {ok: true, headers: {get: () => "text/html"}, text: async () => "report"};
        }
    });
    const context = {version: 0, isCurrentSnapshot: () => true};
    form.fields = {date: "2026-12-15", shift_type: "night"};
    assert.equal((await refresh(context)).deferred, true);
    assert.equal(requests.length, 0);
    location.search = "?date=2026-12-15&shift_type=night";
    form.dispatchEvent(new Event("report-period:applied"));
    assert.equal((await refresh(context)).applied, true);
    assert.deepEqual(requests, [location.search]);
});
