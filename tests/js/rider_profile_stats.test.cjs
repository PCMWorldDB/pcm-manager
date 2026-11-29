const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {JSDOM} = require('jsdom');

const webapp = path.join(__dirname, '../../webapp');
const template = fs.readFileSync(path.join(webapp, 'templates/stat_list_detail.html'), 'utf8');
const editScript = [...template.matchAll(/<script>([\s\S]*?)<\/script>/g)]
    .map((match) => match[1])
    .find((script) => script.includes('const changedValues = new Map();'))
    .replace('{{ can_update_stats|tojson }}', 'true');
const stepControls = fs.readFileSync(path.join(webapp, 'static/js/stat_input_controls.js'), 'utf8');
const profileStyles = template.match(/{% block styles %}([\s\S]*?){% endblock %}/)[1]
    .replace('{{ super() }}', '');

test('rider stat changes stay visible without hover and show Save & Submit until reverted', async (t) => {
    const {window} = new JSDOM(`<!doctype html><style>${profileStyles}</style><body>
        <form id="stat-delta-form" data-show-on-change hidden>
            <input id="stat-delta-changes-json" name="changes_json" type="hidden">
            <button id="save-stat-delta-btn" type="submit" disabled>Save &amp; Submit</button>
        </form>
        <div class="rider-stat-table">
            <div class="stat-input-row">
                <span class="delta-display"></span>
                <input class="stat-input" type="number" min="50" max="85" step="1" value="72"
                       data-rider-id="1" data-stat-name="mo" data-original-value="70" data-saved-value="72">
            </div>
        </div>`, {runScripts: 'outside-only'});
    t.after(() => window.close());
    const ready = new Promise((resolve) => window.document.addEventListener('DOMContentLoaded', resolve));
    window.eval(stepControls);
    window.eval(editScript);
    await ready;

    const find = (selector) => window.document.querySelector(selector);
    const form = find('#stat-delta-form');
    const save = find('#save-stat-delta-btn');
    const increase = find('[aria-label="Increase mo"]');
    const decrease = find('[aria-label="Decrease mo"]');
    assert.equal(increase.disabled, false);
    assert.equal(decrease.disabled, false);
    assert.equal(form.hidden, true);
    assert.equal(save.disabled, true);

    increase.click();
    assert.equal(find('.stat-input').value, '73');
    assert.equal(window.getComputedStyle(find('.stat-input')).visibility, 'visible');
    assert.equal(find('.delta-display').textContent, '+3');
    assert.equal(window.getComputedStyle(find('.delta-display')).visibility, 'visible');
    assert.notEqual(window.getComputedStyle(find('.delta-display')).opacity, '0');
    assert.equal(window.getComputedStyle(increase.parentElement).visibility, 'hidden');
    assert.equal(form.hidden, false);
    assert.equal(save.disabled, false);
    assert.deepEqual(JSON.parse(form.elements.changes_json.value), [{
        first_cycling_rider_id: 1, stat_name: 'mo', original_value: 70, final_value: 73,
        is_confilict_override: false,
    }]);

    decrease.click();
    assert.equal(find('.stat-input').value, '72');
    assert.equal(form.hidden, true);
    assert.equal(save.disabled, true);
    assert.deepEqual(JSON.parse(form.elements.changes_json.value), []);
});
