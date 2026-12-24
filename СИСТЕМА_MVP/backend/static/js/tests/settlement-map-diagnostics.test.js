const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.resolve(__dirname, "../settlement-map-diagnostics.js"), "utf8");

function screenFixture() {
    function box(left, top, width, height) {
        return {
            offsetWidth: width, offsetHeight: height, clientWidth: width, clientHeight: height,
            scrollWidth: width, scrollHeight: height, overflowX: "visible", overflowY: "visible",
            getBoundingClientRect: () => ({left, top, width, height, right: left + width, bottom: top + height}),
        };
    }
    const bar = box(0, 0, 1200, 70);
    const buttons = [box(10, 4, 80, 48), box(95, 10, 72, 32)];
    bar.querySelectorAll = () => buttons;
    bar.querySelector = () => null;
    const floor = box(0, 110, 1200, 610);
    const tiles = [box(0, 110, 80, 60), box(1120, 660, 80, 60)];
    floor.querySelectorAll = () => tiles;
    floor.closest = () => null;
    const root = {
        querySelector: selector => selector === ".settlement-map-entry" ? bar : null,
        querySelectorAll: () => [floor], hasAttribute: () => false,
    };
    const window = {
        screen: {width: 1536, height: 864}, innerWidth: 1200, innerHeight: 720,
        devicePixelRatio: 1.25, getComputedStyle: node => node,
    };
    const document = {
        documentElement: box(0, 0, 1200, 720),
        querySelector: selector => selector === "[data-settlement-root]" ? root : null,
    };
    vm.runInNewContext(source, {window, document});
    return {measure: window.SettlementMapDiagnostics.measure, floor, root, buttons, tiles, document, box};
}

test("a second button row and hidden overflow are distinct from scrolling", () => {
    const {measure, buttons, tiles, floor, box} = screenFixture();
    assert.equal(measure().wrapped, false);
    assert.equal(measure().clipped, false);
    assert.equal(measure().scale, 125);
    buttons.push(box(60, 53, 90, 15));
    floor.parentElement = {...box(0, 100, 1200, 600), overflowY: "hidden", scrollHeight: 620};
    assert.equal(measure().wrapped, true);
    assert.equal(measure().clipped, true);
    assert.equal(measure().scroll_y, false);
    floor.parentElement.overflowY = "auto";
    assert.equal(measure().scroll_y, true);
    assert.equal(measure().scroll_x, false);
    floor.scrollWidth = 1220;
    floor.overflowX = "auto";
    tiles.push(box(1210, 110, 10, 60));
    assert.equal(measure().scroll_x, true);
});

test("hidden windows, closed maps and modal dialogs do not replace the last reading", () => {
    const {measure, document, root, floor} = screenFixture();
    root.hasAttribute = () => true;
    assert.equal(measure().view, "next");
    floor.closest = () => ({});
    assert.equal(measure().view, "saved");
    document.hidden = true;
    assert.equal(measure(), null);
    document.hidden = false;
    floor.offsetHeight = 0;
    assert.equal(measure(), null);
    floor.offsetHeight = 610;
    document.querySelector = selector => selector === "[data-settlement-root]" ? root : {};
    assert.equal(measure(), null);
});
