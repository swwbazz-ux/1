"use strict";
/* Матрица без сети 30.09.2026: разгрузка рейса машиниста удержанием ставила на
   круг следующий экскаватор («ЭКС-1»), а отпускание пальца (сброс удержания)
   тут же возвращало подпись, запомненную при привязке экрана («ККД»). После
   записанной разгрузки сброс подпись не трогает. */
const test = require("node:test");
const assert = require("node:assert/strict");
const {driverScreenSource} = require("./driver-screen-source");

const SOURCE = driverScreenSource();

test("the hold reset restores the ready label only when no unload was submitted", () => {
    const start = SOURCE.indexOf("unloadHoldGuard = window.createDriverRoleHoldGuard({");
    assert.notEqual(start, -1);
    const block = SOURCE.slice(start, SOURCE.indexOf("window.driverUnloadHoldGuard = unloadHoldGuard;", start));
    assert.match(block, /onStart: function \(\) \{[\s\S]*?unloadHoldSubmitted = false;/);
    assert.match(block, /if \(!unloadHoldSubmitted && dialLabel && resetLabel/);
    assert.match(block, /if \(!submitDriverUnloadOnce\(\)\) \{\s*unloadHoldGuard\.cancel\(\);\s*return;\s*\}\s*unloadHoldSubmitted = true;/);
});

test("saving an unload keeps only the matching trip's control disabled", () => {
    const start = SOURCE.indexOf("    var unloadRecovery = window.createDriverUnloadRecovery({");
    assert.notEqual(start, -1);
    const registration = SOURCE.slice(start, SOURCE.indexOf("    window.driverUnloadRecovery = unloadRecovery;", start));
    const createRecovery = new Function("window", "holdForm", "holdButton", "driverRoleIsReadonly",
        `var unloadSubmissionPending = true, unloadRecoveryStorage = null, unloadHoldGuard = null;
        ${registration}
        return unloadRecovery;`);

    const form = {dataset: {driverTripId: "41", driverUnloadSubmitting: "true"}, querySelector: () => null};
    const button = {disabled: true};
    const recovery = createRecovery({createDriverUnloadRecovery: options => options}, form, button, () => false);
    const saved = {type: "queued", tripId: "41"};

    recovery.onRecover(saved);
    assert.equal(form.dataset.driverUnloadSubmitting, undefined);
    assert.equal(button.disabled, true);

    form.dataset.driverTripId = "42";
    recovery.onRecover(saved);
    assert.equal(button.disabled, false);

    button.disabled = true;
    recovery.onRecover({type: "storage_failed"});
    assert.equal(button.disabled, false);
});
