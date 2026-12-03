const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {JSDOM} = require('jsdom');
const source = fs.readFileSync(path.join(__dirname, '../../webapp/static/js/data_manager.js'), 'utf8');

test('filtering keeps selected records and selects only the visible rows', (t) => {
    const dom = new JSDOM(`<form id="data-manager-records-form">
        <input type="search" id="data-manager-record-filter">
        <span id="data-manager-selected-count"></span>
        <button type="button" id="data-manager-clear-selection">Clear</button>
        <input type="checkbox" id="data-manager-select-all">
        <table><tbody>
            <tr data-group-record><td><input type="checkbox" name="target" value="1">Climber</td></tr>
            <tr data-group-record><td><input type="checkbox" name="target" value="2">Sprinter</td></tr>
            <tr data-group-record><td><input type="checkbox" name="target" value="3">Time trialist</td></tr>
        </tbody></table>
        <button name="action" value="fetch">Fetch</button>
    </form>`, {runScripts: 'outside-only'});
    t.after(() => dom.window.close());
    const {window} = dom;
    window.eval(source);
    const find = (selector) => window.document.querySelector(selector);
    const filter = find('#data-manager-record-filter');
    const selected = () => [...window.document.querySelectorAll('[name="target"]:checked')].map((box) => box.value);
    const applyFilter = (query) => {
        filter.value = query;
        filter.dispatchEvent(new window.Event('input', {bubbles: true}));
    };
    assert.equal(find('button[name="action"]').disabled, true);
    find('[name="target"]').click();
    applyFilter('sprint');
    assert.equal(find('[name="target"]').closest('tr').hidden, true);
    find('#data-manager-select-all').click();
    assert.deepEqual(selected(), ['1', '2']);
    assert.equal(find('#data-manager-selected-count').textContent, '2 selected');
    assert.equal(find('button[name="action"]').disabled, false);
    find('#data-manager-clear-selection').click();
    assert.deepEqual(selected(), []);
    assert.equal(find('button[name="action"]').disabled, true);
});

test('each external group toggles only its own call rows', (t) => {
    const dom = new JSDOM(`<table>${[1, 2].map((id) => `
        <tbody><tr><td><button class="external-group-toggle" aria-expanded="false"
            aria-controls="external-calls-${id}">(1)</button></td></tr></tbody>
        <tbody id="external-calls-${id}" hidden><tr><td>Call ${id}</td></tr></tbody>`).join('')}
    </table>`, {runScripts: 'outside-only'});
    t.after(() => dom.window.close());
    const {window} = dom;
    window.eval(source);
    const find = (selector) => window.document.querySelector(selector);
    const first = find('[aria-controls="external-calls-1"]');
    const firstCalls = find('#external-calls-1');
    const secondCalls = find('#external-calls-2');
    first.click();
    assert.equal(first.getAttribute('aria-expanded'), 'true');
    assert.equal(firstCalls.hidden, false);
    assert.equal(secondCalls.hidden, true);
    first.click();
    assert.equal(first.getAttribute('aria-expanded'), 'false');
    assert.equal(firstCalls.hidden, true);
});
