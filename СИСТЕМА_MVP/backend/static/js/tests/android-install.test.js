"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(path.join(__dirname, "../android-install.js"), "utf8");

for (const initialState of ["hidden", "visible"]) {
    test("APK starts once when visible, initially " + initialState, () => {
        let downloads = 0;
        const link = { click() { downloads++; } };
        const document = new EventTarget();
        document.visibilityState = initialState;
        document.getElementById = id => id === "download" ? link : {};
        vm.runInNewContext(script, { document });
        assert.equal(downloads, initialState === "visible" ? 1 : 0);

        for (const state of ["visible", "hidden", "visible"]) {
            document.visibilityState = state;
            document.dispatchEvent(new Event("visibilitychange"));
            assert.equal(downloads, 1);
        }
        link.click();
        assert.equal(downloads, 2);
    });
}
