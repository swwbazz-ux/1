import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { setTimeout as sleep } from "node:timers/promises";
import vm from "node:vm";
import { test } from "node:test";

const source = await readFile(new URL(
    "../profiles/mining_master_tablet/assets/tablet/field-transport.js", import.meta.url
), "utf8");
const endpoint = "/mining-master/tablet/field-sync/";
const statePath = "/realtime/state/?include_events=1&role_app_code=mining_master";

async function waitFor(check) {
    const until = Date.now() + 3000;
    while (!check() && Date.now() < until) await sleep(5);
    assert.ok(check(), "expected transport state");
}

function tablet(t, { streamEnabled = true } = {}) {
    const window = new EventTarget();
    const document = Object.assign(new EventTarget(), { hidden: false, cookie: "" });
    const actor = {
        id: 4, access_id: 7, generation: "verified", key: "phone:master", role: "mining_master",
        verified: true, grant_until: new Date(Date.now() + 60000).toISOString(),
    };
    const shift = { is_open: true, local_shift_id: "local7", server_id: 37 };
    let version = 80;
    let projection = {
        actor, shift, device_id: "tablet", outbox: [], server_version: version,
        sync: { needs_reconcile: false },
    };
    const requests = [];
    const trace = [];
    let writer, signal, snapshotPause;
    const frame = (part) => writer.enqueue(new TextEncoder().encode(part));
    window.ReadableStream = ReadableStream;
    window.CopperFieldPage = { postMessage: (message) => trace.push(JSON.parse(message)) };
    window.FieldLedger = {
        read: async () => structuredClone(projection),
        deviceIdentity: async () => ({ device_id: projection.device_id }),
        getTicket: async () => "device-admission",
        signSnapshotRead: async () => ({ event: { type: "snapshot.read" } }),
        signStreamRead: async (_, challenge, __, shiftId) => ({ event: { challenge, shiftId, type: "stream.read" } }),
        signBoardRead: async (_, challenge, __, shiftId) => ({ event: { challenge, shift_id: shiftId, type: "board.read" } }),
        ingest: async (snapshot,{receiptEpoch}) => {
            if(receiptEpoch!==(projection.sync.receipt_epoch??0))return null;
            projection.server_version = snapshot.server_version;
        },
        flush: async () => {},
        retry: async () => {},
        reconcile: async () => projection,
    };
    window.fetch = async (path, init) => {
        const url = new URL(path, "https://mining-master.localhost");
        const body = init?.body && JSON.parse(init.body);
        requests.push({ route: url.pathname, body });
        if (url.pathname === "/realtime/state/") return Response.json({}, { status: 401 });
        if (url.pathname === "/realtime/stream/") {
            if (!streamEnabled) return new Response(null, { status: 404 });
            assert.deepEqual(body, {
                protocol: "master-field/2", ticket: "device-admission",
                event: { challenge: "nonce", shiftId: 37, type: "stream.read" },
            });
            assert.equal(init.headers["X-CSRFToken"], "csrf");
            signal = init.signal;
            return new Response(new ReadableStream({
                start(controller) {
                    writer = controller;
                    signal.addEventListener("abort", () => writer.error(signal.reason), { once: true });
                    frame('event: heartbeat\ndata: {"ver');
                    frame(`sion":${version}}\n\n`);
                },
            }), { headers: { "Content-Type": "text/event-stream" } });
        }
        assert.equal(url.pathname, endpoint);
        if (url.searchParams.has("challenge")) return Response.json({
            protocol: "master-field/2", csrf_token: "csrf", challenge: "nonce", server_time: new Date().toISOString(),
        });
        if (body?.op === "board") return Response.json({
            contract: "operational-fragment-v1", screen: "dispatcher", version,
            html: '<section class="dispatcher-board"><button class="is-free-bucket-temporary"></button></section>',
        }, { headers: { "X-Operational-Fragment": "operational-fragment-v1" } });
        if (body?.op === "snapshot") {
            const server_version = version;
            if (snapshotPause) {
                const pause = snapshotPause;
                snapshotPause = undefined;
                await pause();
            }
            return Response.json({
                protocol: "master-field/2", snapshot: { actor, shift, server_version, live: {}, inventory: {} },
            });
        }
        return Response.json({ code: "authentication_required" }, { status: 403 });
    };
    const timers = new Set();
    const keep = (scheduler) => (...args) => {
        const id = scheduler(...args);
        timers.add(id);
        return id;
    };
    vm.runInNewContext(source, {
        window, document, CustomEvent, Response, AbortController, TextDecoder, URL, URLSearchParams,
        location: new URL("https://mining-master.localhost"), performance,
        setTimeout: keep(setTimeout), clearTimeout, setInterval: keep(setInterval),
    });
    t.after(() => {
        window.dispatchEvent(new Event("pagehide"));
        for (const id of timers) clearTimeout(id);
    });
    return {
        transport: window.FieldTransport, requests, trace, signal: () => signal, version: () => projection.server_version,
        state: () => projection,
        change(next) {
            version = next;
            frame(`event: change\ndata: {"version":${next}}\n\n`);
        },
        pauseNextSnapshot() {
            let resume;
            const release = new Promise(resolve => { resume = resolve; });
            const started = new Promise(resolve => {
                snapshotPause = () => { resolve(); return release; };
            });
            return { started, resume };
        },
        disconnect() { writer.close(); },
        lock() {
            projection = { ...projection, locked: true };
            window.dispatchEvent(new Event("fieldledgerchange"));
        },
    };
}

test("uses the independent grant, suppresses remote polls and refreshes on a streamed change", async (t) => {
    const a = tablet(t);
    await a.transport.refresh();
    await waitFor(() => a.transport.status.sse);
    const initial = await a.transport.personalRealtime(statePath);
    assert.equal((await initial.json()).version, 80);
    assert.equal(a.requests.filter(({ route }) => route === "/realtime/state/").length, 0);
    a.change(81);
    await waitFor(() => a.version() === 81);
    await waitFor(() => a.trace.some(({ phase }) => phase === "applied"));
    assert.deepEqual(a.trace.filter(({ op }) => op === "field_sse"), [
        { op: "field_sse", phase: "change", version: 81 },
        { op: "field_sse", phase: "applied", version: 81 },
    ]);
    a.lock();
    await waitFor(() => a.signal().aborted && !a.transport.status.sse);
});

test("coalesces events arriving during a read and skips cookie checks for an active signed stream", async (t) => {
    const a = tablet(t);
    await a.transport.refresh();
    await waitFor(() => a.transport.status.sse);
    const before = a.requests.length;
    const paused = a.pauseNextSnapshot();
    a.change(81);
    await paused.started;
    a.change(82);
    a.change(83);
    await waitFor(() => a.trace.some(row => row.phase === "change" && row.version === 83));
    paused.resume();
    await waitFor(() => a.trace.some(row => row.phase === "applied" && row.version === 83));
    assert.equal(a.version(), 83);
    assert.deepEqual(a.requests.slice(before).map(({ route, body }) => [route, body?.op]), [
        [endpoint, undefined], [endpoint, "snapshot"],
        [endpoint, undefined], [endpoint, "snapshot"],
    ]);
    assert.ok(!a.trace.some(row => row.phase === "applied" && row.version === 82));
});

test("a receipt arriving during fallback polling keeps the authenticated shift", async (t) => {
    const a = tablet(t, {streamEnabled: false});
    await a.transport.refresh();
    a.state().sync.needs_reconcile=true;
    const paused=a.pauseNextSnapshot();
    const request=a.transport.personalRealtime(statePath);
    await paused.started;
    a.state().sync.receipt_epoch=1;
    paused.resume();
    assert.equal((await request).status,503);
    const retry=await a.transport.personalRealtime(statePath);
    assert.equal(retry.status,200);
    assert.equal((await retry.json()).authenticated,true);
});

test("a disconnected stream leaves signed snapshots on the established fallback", async (t) => {
    const a = tablet(t);
    await a.transport.refresh();
    await waitFor(() => a.transport.status.sse);
    a.disconnect();
    await waitFor(() => !a.transport.status.sse);
    assert.equal((await (await a.transport.personalRealtime(statePath)).json()).version, 80);
    assert.equal(a.requests.at(-1).route, "/realtime/state/");
});

test("an older server rejecting the stream still supports the tablet's ordinary exchange", async (t) => {
    const a = tablet(t, { streamEnabled: false });
    await a.transport.refresh();
    await waitFor(() => a.requests.some(({ route }) => route === "/realtime/stream/"));
    assert.equal(a.transport.status.sse, false);
    assert.equal((await (await a.transport.personalRealtime(statePath)).json()).version, 80);
});

test("reads the canonical board for its signed shift without a session cookie", async (t) => {
    const a = tablet(t);
    const state = a.state();
    const response = await a.transport.readBoardFragment(state);
    assert.match((await response.json()).html, /is-free-bucket-temporary/);
    assert.deepEqual(a.requests.at(-1).body, {
        protocol: "master-field/2", op: "board", ticket: "device-admission",
        event: { challenge: "nonce", shift_id: 37, type: "board.read" },
    });
    assert.equal(await a.transport.readBoardFragment({ ...state, outbox: [{ id: "pending" }] }), null);
    const read = a.transport.readBoardFragment(state);
    a.lock();
    await assert.rejects(read, { code: "board_scope_changed" });
});

test("a partial event receipt remains subject to the request deadline", async () => {
    const window = new EventTarget();
    const document = Object.assign(new EventTarget(), { hidden: true, cookie: "csrftoken=local" });
    const event = { id: "event-1", actor_key: "master", actor_generation: "shift", actor_id: 1, actor_access_id: 2 };
    let deadline, requestSignal, receiptReady, bodyStarted;
    const readingBody = new Promise(resolve => { bodyStarted = resolve; });
    const completed = new Promise(resolve => { receiptReady = resolve; });
    window.fetch = async (_, init) => {
        requestSignal = init.signal;
        return {
            status: 200,
            ok: true,
            headers: new Headers({ "Content-Type": "application/json" }),
            json() {
                bodyStarted();
                return new Promise((_, reject) => {
                    requestSignal.addEventListener("abort", () => reject(requestSignal.reason), { once: true });
                });
            }
        };
    };
    window.FieldLedger = {
        read: async () => ({ outbox: [event], locked: true }),
        getTicket: async () => "local-ticket",
        flush: async send => { receiptReady(await send(event, {})); },
        deviceIdentity: async () => { throw Error("end of fixture"); }
    };
    vm.runInNewContext(source, {
        window, document, CustomEvent, Response, AbortController, URL, URLSearchParams, performance,
        location: new URL("http://localhost"),
        setTimeout(fn, ms) { deadline = { fn, ms }; return deadline; },
        clearTimeout(id) { if (id === deadline) deadline = undefined; },
        setInterval() {}
    });
    const refresh = window.FieldTransport.refresh();
    await readingBody;
    await refresh;
    assert.equal(deadline?.ms, 7500);
    deadline.fn();
    const receipt = await completed;
    assert.equal(requestSignal.aborted, true);
    assert.equal(receipt.status, "retry");
    assert.equal(receipt.id, event.id);
});
