document.addEventListener('DOMContentLoaded', function () {
    const sidebarToggle = document.getElementById('sidebarToggle');
    const sidebar = document.getElementById('sidebar');

    if (!sidebarToggle || !sidebar) {
        return;
    }

    const mobile = window.matchMedia('(max-width: 860px)');
    const firstLink = sidebar.querySelector('a[href], button');
    let lastFocused = document.activeElement;

    document.addEventListener('focusin', function (event) {
        lastFocused = event.target;
    });

    const syncSidebar = function (open, restoreFocus = false) {
        const mobileOpen = mobile.matches && open;
        if (mobile.matches && !mobileOpen && (restoreFocus || sidebar.contains(document.activeElement))) {
            sidebarToggle.focus();
        }
        sidebar.classList.toggle('is-open', mobileOpen);
        sidebar.inert = mobile.matches && !mobileOpen;
        sidebarToggle.setAttribute('aria-expanded', String(!mobile.matches || mobileOpen));
        if (mobileOpen) {
            firstLink?.focus({ preventScroll: true });
        }
    };

    sidebarToggle.addEventListener('click', function () {
        syncSidebar(!sidebar.classList.contains('is-open'), true);
    });

    sidebar.addEventListener('click', function (event) {
        if (mobile.matches && event.target.closest('.nav-item')) {
            syncSidebar(false, true);
        }
    });

    document.addEventListener('click', function (event) {
        const clickInsideSidebar = sidebar.contains(event.target);
        const clickToggle = sidebarToggle.contains(event.target);

        if (mobile.matches && sidebar.classList.contains('is-open') && !clickInsideSidebar && !clickToggle) {
            syncSidebar(false, true);
        }
    });

    document.addEventListener('keydown', function (event) {
        if (event.key === 'Escape' && mobile.matches && sidebar.classList.contains('is-open')) {
            event.preventDefault();
            syncSidebar(false, true);
        }
    });

    mobile.addEventListener('change', function () {
        // CSS can hide the focused control before the media change event runs.
        const focused = document.activeElement === document.body ? lastFocused : document.activeElement;
        syncSidebar(false, mobile.matches && sidebar.contains(focused));
        if (!mobile.matches && focused === sidebarToggle) {
            firstLink?.focus();
        }
    });
    syncSidebar(false);
});
