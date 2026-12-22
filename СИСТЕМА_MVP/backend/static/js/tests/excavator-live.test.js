"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const path = require("node:path");
const source = fs.readFileSync(path.resolve(__dirname, "../excavator-live-v1.js"), "utf8");
const build = n => "excavator-mobile-shell-v" + n;
const flush = () => new Promise(resolve => setImmediate(resolve));

function setup() {
    const hash = "sha384-" + "A".repeat(64);
    const data = {host: "stable", integrity: {
        "js/excavator-work-runtime-v1.js": hash, "js/excavator-work-screen-v1.js": hash
    }};
    const body = {dataset: {appShellVersion: build(305), appContractVersion: "api", appRoleCode: "excavator_operator"}};
    const nodes = [], installed = [], listeners = {}, events = [], updates = [], wakes = [];
    let now = 100000;
    const state = {server: {liveHost: data.host, roleCode: "excavator_operator", shellVersion: build(306), appContractVersion: "api"}};
    const window = {
        setTimeout(fn) {fn();},
        addEventListener(name, callback) {listeners[name] = callback;},
        dispatchEvent(event) {events.push(event.detail.version);},
        AppPwaContractGuard: {
            getState: () => state,
            getRegistration: async () => ({update: () => updates.push(state.server.shellVersion)})
        },
        AppRealtime: {requestReconcile: reason => wakes.push(reason)},
        excavatorHasPendingWork: () => false
    };
    const document = {
        body, hidden: false,
        getElementById() {return {textContent: JSON.stringify(data)};},
        createElement() {return {dataset: {}, remove() {this.removed = true;}};},
        head: {appendChild(node) {nodes.push(node);}},
        querySelector() {return null;}
    };
    const previous = {isConnected: true, dataset: {eoInitialized: "1", eoServerShiftId: "7", eoAccessId: "A", eoEmployeeId: "E", eoCurrentExcavatorId: "528"}};
    vm.runInNewContext(source, {
        document, window, navigator: {onLine: true, serviceWorker: {}}, Date: {now: () => now},
        setTimeout(fn, delay) {if (!delay) fn();}, clearTimeout() {},
        CustomEvent: class {constructor(name, args) {this.detail = args.detail;}}
    });
    function observe(n = 306) {
        state.server.shellVersion = build(n);
        listeners["app-pwa-contract-state"]({detail: state});
    }
    function take(n = 306, props = {}, release = data) {
        return window.ExcavatorLive.take(previous, {dataset: {...previous.dataset, eoPwaVersion: build(n), ...props}}, release);
    }
    function loaded(node) {
        assert.equal(node.dataset.eoStage, "true");
        assert.equal(node.integrity, hash);
        node.installWorkModule = () => installed.push(node.src);
        node.onload();
    }
    return {window, body, state, document, observe, take, loaded, nodes, installed, events, updates, wakes,
        advance() {now += 16000;}};
}

test("two releases update code and worker without duplicate activation or navigation", async () => {
    const r = setup();
    for (const n of [306, 307]) {
        r.observe(n); r.observe(n);
        assert.equal(r.take(n), null);
        const [runtime, screen] = r.nodes.slice(-2);
        r.loaded(screen);
        await flush();
        assert.equal(r.take(n), null);
        r.loaded(runtime);
        await flush();
        assert.equal(r.installed.length, (n - 306) * 2);
        const release = r.take(n);
        release.start();
        assert.equal(r.body.dataset.appShellVersion, build(n - 1));
        release.finish();
        assert.equal(r.take(n), null);
        assert.equal(r.body.dataset.appShellVersion, build(n));
        assert.ok(runtime.removed && screen.removed);
    }
    assert.deepEqual(r.events, [build(306), build(307)]);
    assert.deepEqual(r.updates, r.events);
    assert.equal(r.installed.length, 4);
    assert.ok(r.installed[0].includes("runtime"));
});

test("do not swap across shift, role or access boundaries, while busy or awaiting an outbox receipt", async () => {
    const r = setup();
    r.observe(); r.take(); r.nodes.forEach(r.loaded); await flush();
    for (const key of ["eoAccessId", "eoEmployeeId", "eoServerShiftId", "eoCurrentExcavatorId"]) {
        assert.equal(r.take(306, {[key]: "other"}), null);
    }
    r.window.operationalOutboxPendingCount = 1;
    assert.equal(r.take(), null);
    r.window.operationalOutboxPendingCount = 0;
    r.window.excavatorHasPendingWork = () => true;
    assert.equal(r.take(), null);
    r.window.excavatorHasPendingWork = () => false;
    r.document.hidden = true;
    assert.equal(r.take(), null);
    r.document.hidden = false;
    assert.deepEqual(r.installed, []);
    const release = r.take();
    release.start(); release.finish();
    assert.deepEqual(r.events, [build(306)]);
});

test("missing or corrupt asset leaves the running code intact and permits retry", async () => {
    const r = setup();
    r.observe(); r.take();
    r.loaded(r.nodes[0]); r.nodes[1].onerror();
    await flush();
    assert.ok(r.nodes.every(node => node.removed));
    assert.deepEqual(r.installed, []);
    assert.equal(r.body.dataset.appShellVersion, build(305));
    r.take();
    assert.equal(r.nodes.length, 2);
    r.advance(); r.observe(); r.take();
    r.nodes.slice(-2).forEach(r.loaded); await flush();
    const update = r.take();
    update.start(); update.finish();
    assert.deepEqual(r.events, [build(306)]);
});

test("a superseded download cannot replace a newer release, mismatched hosts and contracts stay protected", async () => {
    const r = setup();
    assert.equal(r.take(304, {}, null), null);
    assert.equal(r.take(306, {}, {host: "incompatible"}), null);
    assert.equal(r.nodes.length, 0);
    for (const diff of [{roleCode: "driver"}, {liveHost: "other"}, {appContractVersion: "old"}, {shellVersion: "unknown"}]) {
        assert.equal(r.window.ExcavatorLive.compatible({...r.state.server, ...diff}), false);
    }
    r.observe(); r.take(); r.observe(307);
    r.nodes.forEach(r.loaded); await flush();
    assert.equal(r.body.dataset.appShellVersion, build(305));
    assert.ok(r.nodes.every(node => node.removed));
    r.take(307);
    r.nodes.slice(-2).forEach(r.loaded); await flush();
    assert.equal(r.take(307).version, build(307));
});
