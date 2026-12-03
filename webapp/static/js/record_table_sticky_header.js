(() => {
    const toolbar = document.querySelector('.record-table-toolbar');
    const heading = toolbar?.parentElement.querySelector('.record-table-heading');
    if (!heading) return;

    const table = heading.closest('table');
    let frame = 0;
    let offset = 0;

    function positionHeading() {
        frame = 0;
        const bounds = heading.getBoundingClientRect();
        const naturalTop = bounds.top - offset;
        const targetTop = toolbar.getBoundingClientRect().bottom;
        const lastTop = table.getBoundingClientRect().bottom - bounds.height;
        const nextOffset = Math.max(0, Math.min(targetTop, lastTop) - naturalTop);
        if (nextOffset === offset) return;
        offset = nextOffset;
        // Keep the original header inside the horizontal scroller so its columns stay aligned.
        heading.style.setProperty('--record-heading-offset', `${offset}px`);
    }

    function schedulePosition() {
        if (!frame) frame = requestAnimationFrame(positionHeading);
    }

    window.addEventListener('scroll', schedulePosition, {passive: true});
    window.addEventListener('resize', schedulePosition);
    const resizeObserver = new ResizeObserver(schedulePosition);
    resizeObserver.observe(toolbar);
    resizeObserver.observe(table);
    positionHeading();
})();
