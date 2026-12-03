(() => {
    const form = document.getElementById('data-manager-records-form');
    const filter = document.getElementById('data-manager-record-filter');
    const selectAll = document.getElementById('data-manager-select-all');
    const clear = document.getElementById('data-manager-clear-selection');
    const selectionCount = document.getElementById('data-manager-selected-count');
    const limit = 250;
    const rows = form ? [...form.querySelectorAll('[data-group-record]')] : [];
    if (filter) {
        filter.addEventListener('input', () => {
            const query = filter.value.trim().toLowerCase();
            for (const row of rows) row.hidden = !row.textContent.toLowerCase().includes(query);
        });
    }
    if (selectAll) {
        const boxes = [...form.querySelectorAll('input[name="target"]')];
        const actions = [...form.querySelectorAll('button[name="action"]')];
        const visibleBoxes = () => boxes.filter((box) => !box.closest('tr').hidden);
        const update = () => {
            const count = boxes.filter((box) => box.checked).length;
            const visible = visibleBoxes();
            const visibleCount = visible.filter((box) => box.checked).length;
            selectAll.disabled = visible.length === 0;
            selectAll.checked = visible.length > 0 && visibleCount === visible.length;
            selectAll.indeterminate = visibleCount > 0 && !selectAll.checked;
            selectionCount.textContent = `${count} selected`;
            clear.disabled = count === 0;
            for (const box of boxes) box.disabled = count >= limit && !box.checked;
            for (const action of actions) action.disabled = count === 0;
        };
        selectAll.addEventListener('change', () => {
            const visible = visibleBoxes();
            let count = boxes.filter((box) => box.checked).length;
            for (const box of visible) {
                if (!selectAll.checked) box.checked = false;
                else if (!box.checked && count < limit) {
                    box.checked = true;
                    count += 1;
                }
            }
            update();
        });
        clear.addEventListener('click', () => {
            for (const box of boxes) box.checked = false;
            update();
        });
        form.addEventListener('change', update);
        filter.addEventListener('input', update);
        update();
    }
    for (const button of document.querySelectorAll('button[data-bs-toggle="tab"][data-bs-target^="#data-group-"]')) {
        if (button.dataset.bsTarget === window.location.hash) bootstrap.Tab.getOrCreateInstance(button).show();
        button.addEventListener('shown.bs.tab', () => {
            window.history.replaceState(null, '', button.dataset.bsTarget);
        });
    }
    for (const button of document.querySelectorAll('.external-group-toggle')) {
        const rows = document.getElementById(button.getAttribute('aria-controls'));
        button.addEventListener('click', () => {
            rows.hidden = !rows.hidden;
            button.setAttribute('aria-expanded', String(!rows.hidden));
        });
    }
})();
