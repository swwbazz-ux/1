import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {resolve} from "node:path";
import {fileURLToPath} from "node:url";
import test from "node:test";
import vm from "node:vm";

const shell = fileURLToPath(new URL("../", import.meta.url));
const tabletPolicy = readFileSync(resolve(shell,
    "profiles/mining_master_tablet/assets/tablet/tablet-dispatcher-sounds.js"), "utf8");
const desktopSounds = readFileSync(resolve(shell,
    "../../СИСТЕМА_MVP/backend/static/js/dispatcher-sounds-v1.js"), "utf8");

function createRuntime(role = "mining_master") {
    function target() {
        const listeners = new Map();
        return {
            addEventListener(type, handler) {
                if (!listeners.has(type)) listeners.set(type, []);
                listeners.get(type).push(handler);
            },
            dispatchEvent(event) {
                for (const handler of listeners.get(event.type) || []) handler(event);
            },
        };
    }
    const document = {...target(), body: {dataset: {appRoleCode: role}},
        querySelectorAll: () => []};
    let contexts = 0;
    let tones = 0;
    const storage = new Map();
    const window = {
        ...target(),
        localStorage: {
            getItem: key => storage.get(key) ?? null,
            setItem: (key, value) => storage.set(key, value),
        },
        AudioContext: class {
            constructor() {
                contexts++;
                this.state = "running";
                this.currentTime = 0;
                this.destination = {};
            }
            createOscillator() {
                return {
                    frequency: {setValueAtTime() {}},
                    connect() {},
                    start() { tones++; },
                    stop() {},
                };
            }
            createGain() {
                return {gain: {setValueAtTime() {}, exponentialRampToValueAtTime() {}},
                    connect() {}};
            }
        },
    };
    const sandbox = vm.createContext({window, document});
    return {
        window,
        load: source => vm.runInContext(source, sandbox),
        count: () => ({contexts, tones}),
        async alerts() {
            window.dispatchEvent({type: "operational-state-connection",
                detail: {state: "lost", previousState: "ok"}});
            window.dispatchEvent({type: "dispatcher-action-error",
                detail: {role: "mining_master", code: "state_conflict"}});
            await new Promise(resolve => setImmediate(resolve));
        },
    };
}

test("the desktop dispatcher sound module plays the connection alert", async () => {
    const runtime = createRuntime("dispatcher");
    runtime.load(desktopSounds);
    await runtime.alerts();
    assert.ok(runtime.count().tones > 0);
});

test("the native tablet prevents dispatcher audio on live and cached pages", async () => {
    const runtime = createRuntime();
    runtime.load(tabletPolicy);
    runtime.load(desktopSounds);
    await runtime.alerts();
    assert.equal(await runtime.window.DispatcherSounds.play("attention"), false);
    assert.equal(await runtime.window.DispatcherSounds.setEnabled(true, true), false);
    assert.equal(runtime.window.DispatcherSounds.isEnabled(), false);
    assert.deepEqual(runtime.count(), {contexts: 0, tones: 0});
});

test("late native injection disables an already initialized dispatcher sound module", async () => {
    const runtime = createRuntime();
    runtime.load(desktopSounds);
    runtime.load(tabletPolicy);
    await runtime.alerts();
    assert.deepEqual(runtime.count(), {contexts: 0, tones: 0});
});

test("the sound policy is injected before the tablet's other runtime scripts", () => {
    const runtime = readFileSync(resolve(shell,
        "android/app/src/mining_master_tablet/java/ru/copperresources/mobile/TabletWebRuntime.java"), "utf8");
    const policy = runtime.indexOf('"tablet/tablet-dispatcher-sounds.js"');
    assert.ok(policy >= 0);
    assert.ok(policy < runtime.indexOf('"tablet/field-ledger.js"'));
});
