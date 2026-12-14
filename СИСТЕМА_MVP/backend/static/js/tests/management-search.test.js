const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

function fixture() {
    const document = new EventTarget();
    const window = {};
    let modal = false;
    const body = {closest: () => null};
    const input = Object.assign(new EventTarget(), {
        value: '', isConnected: true, focus() { document.activeElement = input; },
        setSelectionRange() {}, scrollIntoView() {},
    });
    document.activeElement = body;
    document.querySelectorAll = () => modal ? [{getClientRects: () => [1]}] : [];
    const file = path.resolve(__dirname, '../management-search.js');
    vm.runInNewContext(fs.readFileSync(file, 'utf8'), {window, document, Event});
    const lifetime = new AbortController();
    window.bindManagementSearch(() => input, lifetime.signal);
    function press(key, time, options = {}) {
        const event = Object.assign(new Event('keydown', {cancelable: true}), {key}, options);
        Object.defineProperty(event, 'timeStamp', {value: time});
        document.dispatchEvent(event);
        return event.defaultPrevented;
    }
    return {press, input, document, lifetime, showDialog() { modal = true; }};
}

test('management search consumes one initial character and requires two separate Esc presses', () => {
    const {press, input, document} = fixture();
    let changes = 0;
    input.addEventListener('input', () => changes++);
    assert.ok(press('Ё', 1));
    assert.equal(input.value, 'Ё');
    assert.equal(document.activeElement, input);
    assert.equal(press('я', 2), false);
    assert.ok(press('Escape', 10));
    assert.ok(press('Escape', 50, {repeat: true}));
    assert.equal(input.value, 'Ё');
    assert.ok(press('Escape', 520));
    assert.equal(input.value, 'Ё');
    assert.ok(press('Escape', 1019));
    assert.equal(input.value, '');
    assert.equal(changes, 2);
});

test('native controls, shortcuts, composition and modal windows have priority', () => {
    const {press, document, input, showDialog} = fixture();
    for (const key of [' ', 'Enter', 'Tab', 'ArrowDown']) assert.equal(press(key, 1), false);
    for (const prop of ['ctrlKey', 'metaKey', 'altKey', 'isComposing']) {
        assert.equal(press('ф', 1, {[prop]: true}), false);
    }
    assert.equal(press('ф', 1, {keyCode: 229}), false);
    const body = document.activeElement;
    document.activeElement = {closest: () => true};
    assert.equal(press('ф', 1), false);
    document.activeElement = {isContentEditable: true};
    assert.equal(press('ф', 1), false);
    document.activeElement = body;
    showDialog();
    assert.equal(press('ф', 1), false);
    assert.equal(input.value, '');
});

test('leaving a tab releases its search shortcut', () => {
    const {press, input, lifetime} = fixture();
    lifetime.abort();
    assert.equal(press('5', 1), false);
    assert.equal(input.value, '');
});
