const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {JSDOM} = require('jsdom');

test('pagination counts primary records, keeps stages with their race, and preserves checked rows', (t) => {
    const dom = new JSDOM(`
        <div data-record-pagination="race">
            <span id="race-result-start"></span><span id="race-result-end"></span>
            <select class="record-page-size"><option value="2">2</option><option value="all">All</option></select>
            <button type="button" data-refresh-table>Refresh</button>
            <table><tbody>
                <tr data-record-row id="first"><td><input type="checkbox" checked></td></tr>
                <tr data-record-row id="second"><td>Second</td></tr>
                <tr id="stage" style="display: table-row"><td>Second stage</td></tr>
                <tr data-record-row id="third"><td>Third</td></tr>
            </tbody></table>
            <nav class="record-pagination" hidden></nav>
        </div>`, {runScripts: 'outside-only'});
    t.after(() => dom.window.close());
    const {document, Event} = dom.window;
    const find = (selector) => document.querySelector(selector);
    const visibleRows = () => [...document.querySelectorAll('tbody tr:not(.record-page-hidden)')].map((row) => row.id);
    const range = () => [find('#race-result-start').textContent, find('#race-result-end').textContent];
    dom.window.eval(fs.readFileSync(path.join(__dirname, '../../webapp/static/js/record_table_pagination.js'), 'utf8'));

    assert.deepEqual(visibleRows(), ['first', 'second', 'stage']);
    assert.deepEqual(range(), ['1', '2']);
    find('[data-page="2"]').click();
    assert.deepEqual(visibleRows(), ['third']);
    assert.deepEqual(range(), ['3', '3']);
    assert.equal(find('#first input').checked, true);

    find('tbody').prepend(find('#third'));
    find('table').dispatchEvent(new Event('table-sorted'));
    assert.deepEqual(visibleRows(), ['third', 'first']);
    assert.deepEqual(range(), ['1', '2']);
    find('.record-page-size').value = 'all';
    find('.record-page-size').dispatchEvent(new Event('change'));
    assert.deepEqual(visibleRows(), ['third', 'first', 'second', 'stage']);
    assert.deepEqual(range(), ['1', '3']);
    assert.equal(find('.record-pagination').hidden, true);
});
