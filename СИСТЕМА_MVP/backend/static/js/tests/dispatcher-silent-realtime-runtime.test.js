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
        ["/dispatcher/catalog/downtimes/driver/", "[data-downtime-order-list]"],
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
