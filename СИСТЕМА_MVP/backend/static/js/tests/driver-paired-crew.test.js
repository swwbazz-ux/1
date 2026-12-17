const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function request(file, begin, end, result, context) {
    const source = fs.readFileSync(path.join(__dirname, "..", file), "utf8");
    const start = source.indexOf(begin);
    const stop = source.indexOf(end, start);
    assert.ok(start >= 0 && stop > start);
    return vm.runInNewContext(source.slice(start, stop) + "\n" + result, context);
}

test("driver with a partner needs server confirmation even if the device queue works", async () => {
    const calls = [];
    const submit = () => request("driver-shift-v1.js", "var submitPromise = localShift",
        "Promise.resolve(submitPromise)", "submitPromise", {
            shiftKind: "shift-open", form: {dataset: {crewSlot: "7"}},
            localShift: {open() { calls.push("queue"); }},
            window: {submitDriverFormInPlace(form, options) {
                assert.equal(options.fallbackToNavigation, false);
                calls.push("post");
                return Promise.resolve(false);
            }}
        });
    assert.equal(await submit(), false);
    assert.deepEqual(calls, ["post"]);
});

test("excavator paired start sends the seat, never invents success on timeout or conflict", async () => {
    const submit = fetch => request("excavator-work-screen-v1.js", "var shiftRequest = action",
        "return shiftRequest.then", "shiftRequest", {
            action: "open", shell: {dataset: {crewSlot: "25"}}, shiftUrl: "/shift/",
            csrfToken: "test", payload: {action: "open"}, fetch,
            queueExcavatorFieldEvent() { assert.fail("queued a paired opening"); }
        });
    await assert.rejects(submit(async () => { throw new Error("offline"); }), /не подтвердил/);
    await assert.rejects(submit(async () => ({ok: false, json: async () => ({error: "busy"})})),
        error => error.error === "busy");
    const result = await submit(async (url, options) => {
        assert.equal(JSON.parse(options.body).crew_slot_id, "25");
        assert.equal(options.method, "POST");
        return {ok: true, json: async () => ({ok: true, shift_id: 17})};
    });
    assert.equal(result.shift_id, 17);
});
