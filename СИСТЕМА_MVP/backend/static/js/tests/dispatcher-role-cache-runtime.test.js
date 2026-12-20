"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const worker = fs.readFileSync(path.resolve(__dirname, "../../..", "trips/dispatcher_pwa.py"), "utf8")
    .split('DISPATCHER_SERVICE_WORKER_JS = r"""')[1].split('"""')[0];

test("общий URL пульта не сохраняет чужую смену и не показывает её без сети", async () => {
    const origin = "https://portal.test";
    const board = origin + "/dispatcher/control/";
    const asset = origin + "/static/js/dispatcher-board-v1.js";
    const entries = new Map([[board, "internal"], [board + "?shift=1", "another"], [asset, "script"]]);
    let current = "contractor A";
    const handlers = {};
    const cache = {
        keys: async () => Array.from(entries.keys(), url => ({url})),
        delete: async key => entries.delete(key.url),
        addAll: async requests => {
            assert.ok(requests.every(request => request.url !== board));
        },
        put: async key => assert.fail("Личные данные не должны попасть в кэш " + key.url),
        match: async () => assert.fail("Пульт требует проверки прав на сервере"),
    };
    vm.runInNewContext(worker, {
        self: {
            location: {origin}, skipWaiting() {}, clients: {claim() {}},
            addEventListener(name, fn) { handlers[name] = fn; },
        },
        caches: {open: async () => cache, keys: async () => []},
        URL, Response,
        Request: class { constructor(url) { this.url = new URL(url, origin).href; } },
        async fetch() {
            if (!current) throw new Error("offline");
            return new Response(current);
        },
    });
    function emit(name, request) {
        let task;
        handlers[name]({request, waitUntil(p) { task = p; }, respondWith(p) { task = p; }});
        return task;
    }
    await emit("install");
    await emit("activate");
    assert.deepEqual([...entries.keys()], [asset]);
    const request = {method: "GET", url: board, mode: "navigate", headers: new Headers()};
    assert.equal(await (await emit("fetch", request)).text(), "contractor A");
    current = "contractor B";
    assert.equal(await (await emit("fetch", request)).text(), "contractor B");
    current = null;
    assert.equal((await emit("fetch", request)).status, 503);
    assert.deepEqual([...entries.keys()], [asset]);
});
