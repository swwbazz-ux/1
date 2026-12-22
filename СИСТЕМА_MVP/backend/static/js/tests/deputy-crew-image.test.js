"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(path.join(__dirname, "..", "deputy-crew-image.js"), "utf8");

function fixture({deny, empty, expired, differentUser, stale} = {}) {
    const source = {url: "/plans/12/excel/", id: 12, version: 3, access: "42"};
    const report = {
        date: "22.12.2026", generated: "22.12.2026 в 10:21", status: "Черновик",
        plan_id: 12, version: 3, access_id: differentUser ? 21 : 42,
        columns: ["Вид техники", "№", "День", "Ночь"],
        rows: empty ? [] : [
            {type: "Самосвал БелАЗ", number: "12", day: "Орлов В.Н.", night: "", repair: true},
            {type: "Самосвал NHL", number: "66", day: "", night: "Стажёр:\nПетров А.И."},
            {type: "Каток", number: "", day: "", night: "Смирнов И.В."}
        ]
    };
    const f = {source, notices: [], messages: [], downloads: [], requests: [], text: [], copies: [], writes: 0};
    const window = {};
    const document = {createElement: tag => {
        if (tag === "a") return {click() { f.downloads.push(this.download); }};
        assert.equal(tag, "canvas");
        return {
            getContext: () => ({
                fillRect() {}, scale() {}, measureText: text => ({width: text.length * 11}),
                fillText(text) { f.text.push(text); }
            }),
            toBlob(callback, type) { callback(new Blob(["data"], {type})); }
        };
    }};
    vm.runInNewContext(script, {
        document, window, location: {origin: "https://deputy.test"}, URL, AbortSignal,
        setTimeout: fn => fn(),
        fetch: async (url, options) => {
            f.requests.push([url.pathname + url.search, options.cache, options.method || "GET"]);
            return {ok: true, redirected: expired, json: async () => report};
        },
        ClipboardItem: class { constructor(value) { this.value = value; } },
        navigator: {clipboard: {async write([item]) {
            f.writes++;
            if (deny) throw new Error("Permission denied");
            f.copies.push(await item.value["image/png"]);
        }}}
    });
    f.run = () => window.deputyCrewImage(source, () => stale ? null : f.source,
        (message, error) => f.messages.push({message, error}),
        (message, options) => f.notices.push(options));
    return f;
}

test("PNG is requested once on the click and includes the final machine, shifts and repairs", async () => {
    const f = fixture();
    const completion = f.run();
    assert.equal(f.writes, 1, "clipboard.write must start before the first await");
    await completion;
    assert.deepEqual(f.requests, [["/plans/12/excel/?format=image", "no-store", "GET"]]);
    assert.equal(f.copies[0].type, "image/png");
    for (const text of ["Черновик", "В РЕМОНТЕ", "Орлов В.Н.", "Стажёр:", "Петров А.И.", "Каток", "Смирнов И.В."]) {
        assert.ok(f.text.includes(text), text);
    }
    assert.match(f.messages[0].message, /скопирована/);
    assert.deepEqual(f.downloads, []);
});

test("denied clipboard offers an explicit PNG download only for the same plan", async () => {
    const f = fixture({deny: true});
    await f.run();
    assert.deepEqual(f.downloads, []);
    assert.deepEqual(f.messages, []);
    assert.equal(f.notices[0].actionLabel, "Скачать PNG");
    f.notices[0].action();
    assert.deepEqual(f.downloads, ["Расстановка 22.12.2026.png"]);
    f.source = {...f.source, version: 4};
    f.notices[0].action();
    assert.equal(f.downloads.length, 1);
    assert.equal(f.messages[0].error, true);
});

test("no clipboard content or file on stale board, login redirect, account switch or empty fleet", async () => {
    for (const key of ["differentUser", "empty", "expired", "stale"]) {
        const f = fixture({[key]: true});
        await f.run();
        assert.equal(f.messages[0].error, true, key);
        assert.equal(f.copies.length + f.notices.length + f.downloads.length, 0, key);
    }
});
