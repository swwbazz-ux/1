"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function fixture() {
    const children = [];
    const window = {};
    const document = {createElement: () => ({dataset: {}, remove() {
        children.splice(children.indexOf(this), 1);
    }})};
    const container = {
        querySelector(selector) {
            assert.equal(selector, ":scope > .newcomer-badge");
            return children.find(child => child.className === "newcomer-badge");
        },
        appendChild(node) { children.push(node); },
    };
    vm.runInNewContext(fs.readFileSync(path.resolve(__dirname, "../employee-newcomer.js"), "utf8"),
        {window, document});
    return {children, render: (...args) => window.renderNewcomer(container, ...args)};
}

test("При переселении меняется одна плашка, обозначение смены сохраняется", () => {
    const {children, render} = fixture();
    const shift = {className: "settlement-bed-shift", textContent: "Д"};
    children.push(shift);
    render("Вновь принят", true);
    assert.equal(children[1].textContent, "Принят");
    assert.equal(children[1].title, "Вновь принят");
    render("Вновь принята", true);
    assert.equal(children[1].textContent, "Принята");
    assert.equal(children[1].title, "Вновь принята");
    assert.equal(children[1].dataset.newcomer, "new");
    render("Первая вахта", true);
    assert.equal(children.length, 2);
    assert.equal(children[1].textContent, "1-я вахта");
    assert.equal(children[1].title, "Первая вахта");
    render("", true);
    assert.deepEqual(children, [shift]);
});

test("Повторное открытие карточки техники очищает статус предыдущего работника", () => {
    const {children, render} = fixture();
    render("Первая вахта");
    assert.equal(children[0].dataset.newcomer, "first");
    assert.equal(children[0].textContent, "Первая вахта");
    render(undefined);
    assert.equal(children.length, 0);
});
