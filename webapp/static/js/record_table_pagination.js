(() => {
    for (const container of document.querySelectorAll('[data-record-pagination]')) {
        const table = container.querySelector('table');
        const pageSize = container.querySelector('.record-page-size');
        const navigation = container.querySelector('.record-pagination');
        const prefix = container.dataset.recordPagination;
        let page = 1;

        function pageButton(label, target, disabled = false, current = false) {
            return `<li class="page-item${current ? ' active' : ''}">
                <button class="page-link" type="button" data-page="${target}"${disabled ? ' disabled' : ''}${current ? ' aria-current="page"' : ''}>${label}</button>
            </li>`;
        }

        function render() {
            const rows = table ? [...table.tBodies[0].rows] : [];
            const total = rows.filter((row) => row.hasAttribute('data-record-row')).length;
            const size = pageSize.value === 'all' ? Math.max(total, 1) : Number(pageSize.value);
            const pages = Math.max(1, Math.ceil(total / size));
            page = Math.min(page, pages);
            const offset = (page - 1) * size;
            const end = Math.min(offset + size, total);
            let index = 0;
            for (const row of rows) {
                // Stage rows follow their parent race, including after sorting.
                if (row.hasAttribute('data-record-row')) index++;
                row.classList.toggle('record-page-hidden', index <= offset || index > end);
            }
            document.getElementById(`${prefix}-result-start`).textContent = total ? offset + 1 : 0;
            document.getElementById(`${prefix}-result-end`).textContent = end;
            navigation.hidden = pages === 1;
            let buttons = pageButton('Previous', page - 1, page === 1);
            let last = 0;
            for (let number = 1; number <= pages; number++) {
                if (number !== 1 && number !== pages && Math.abs(number - page) > 2) continue;
                if (number > last + 1) buttons += '<li class="page-item disabled"><span class="page-link">…</span></li>';
                buttons += pageButton(number, number, false, number === page);
                last = number;
            }
            buttons += pageButton('Next', page + 1, page === pages);
            navigation.innerHTML = `<ul class="pagination mb-0 flex-wrap">${buttons}</ul>`;
        }

        pageSize.addEventListener('change', () => {
            page = 1;
            render();
        });
        navigation.addEventListener('click', (event) => {
            const button = event.target.closest('button[data-page]:enabled');
            if (!button) return;
            page = Number(button.dataset.page);
            render();
            navigation.querySelector('[aria-current="page"]').focus();
        });
        table?.addEventListener('table-sorted', () => {
            page = 1;
            render();
        });
        container.querySelector('[data-refresh-table]').addEventListener('click', () => window.location.reload());
        render();
    }
})();
