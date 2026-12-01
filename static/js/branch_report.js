(() => {
    const whatsappLink = document.querySelector('.branch-report-whatsapp');
    const downloadLink = whatsappLink?.closest('.branch-report-actions').querySelector('.branch-report-download');
    if (!downloadLink) return;

    let whatsappTab;
    let lastOpen = -Infinity;
    whatsappLink.addEventListener('click', (event) => {
        if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.defaultPrevented) return;

        if (whatsappTab && !whatsappTab.closed) {
            event.preventDefault();
            whatsappTab.focus();
            return;
        }

        const now = performance.now();
        // A cross-origin site can sever the tab reference. Still suppress rapid repeat clicks.
        if (now - lastOpen < 1000) {
            event.preventDefault();
            return;
        }
        lastOpen = now;

        const tab = window.open(whatsappLink.href, '_blank');
        if (!tab) return; // Keep the direct link available if script-opened tabs are blocked.

        event.preventDefault();
        tab.opener = null;
        whatsappTab = tab;
        downloadLink.click();
    });
})();
