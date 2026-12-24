(() => {
    'use strict';
    const page = document.body;
    const board = document.querySelector('[data-board]');
    const notice = document.querySelector('[data-notice]');
    const install = document.querySelector('[data-install]');
    const entry = page.hasAttribute('data-crew-entry');
    const login = page.querySelector('[data-crew-login]');
    const help = page.querySelector('[data-install-help]');
    const status = page.querySelector('[data-install-status]');
    const standalone = navigator.standalone || window.matchMedia(
        '(display-mode: standalone), (display-mode: fullscreen), (display-mode: minimal-ui)'
    ).matches;
    const live = page.hasAttribute('data-live');
    const desktop = window.matchMedia('(min-width: 1000px), (min-width: 800px) and (pointer: fine)');
    let running = false;
    let lastUpdated = Date.now();

    if ('serviceWorker' in navigator) {
        navigator.serviceWorker.register(page.dataset.worker, {scope: page.dataset.scope}).catch(() => {});
    }

    if (entry && standalone) {
        page.querySelector('[data-install-options]').hidden = true;
        login.textContent = 'Войти в приложение';
        window.location.replace(login.href);
        return;
    }

    if (!standalone) {
        let prompt;
        let installed = false;
        const ios = /iPhone|iPad|iPod/.test(navigator.userAgent)
            || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
        const android = /Android/.test(navigator.userAgent);
        const pc = !ios && !android && (desktop.matches || matchMedia('(pointer: fine)').matches);
        if (entry) {
            install.hidden = false;
            help.querySelector('[data-android]').hidden = ios || pc;
            help.querySelector('[data-ios]').hidden = android || pc;
            help.querySelector('[data-pc]').hidden = !pc;
            if (pc) {
                install.querySelector('[data-install-label]').textContent = 'Установить на компьютер';
                status.textContent = 'После установки откройте «Расстановку» в отдельном окне и войдите по номеру телефона.';
            }
        }
        window.addEventListener('beforeinstallprompt', event => {
            event.preventDefault();
            if (installed) return;
            prompt = event;
            install.hidden = false;
        });
        window.addEventListener('appinstalled', () => {
            installed = true;
            prompt = null;
            install.hidden = true;
            if (entry) {
                help.open = false;
                status.textContent = pc
                    ? 'Откройте «Расстановку» из списка приложений на компьютере и войдите в систему.'
                    : 'Когда значок появится на главном экране, откройте «Расстановку» и войдите в приложение.';
            }
        });
        install.addEventListener('click', async () => {
            const current = prompt;
            if (!current) {
                if (help) help.open = true;
                return;
            }
            prompt = null;
            install.disabled = true;
            try {
                await current.prompt();
                const choice = await current.userChoice;
                if (entry && !installed && choice.outcome === 'accepted') {
                    status.textContent = pc
                        ? 'Войдите в систему в окне приложения «Расстановка».'
                        : 'Дождитесь появления значка «Расстановка» и откройте приложение.';
                }
            } catch {
                if (help) help.open = true;
            } finally {
                install.disabled = false;
                install.hidden = installed || (!entry && !prompt);
            }
        });
    }
    if (entry) {
        window.addEventListener('pageshow', event => {
            if (event.persisted) window.location.reload();
        });
        return;
    }

    function normalize(value) {
        return value.toLocaleLowerCase('ru').replace(/ё/g, 'е').replace(/[\s.№-]/g, '');
    }

    function filterRows() {
        const input = board.querySelector('[data-search]');
        const query = normalize(input?.value || '');
        const category = board.querySelector('[data-category]')?.value || '';
        const journal = board.querySelector('.changes');
        if (journal) {
            const moves = journal.querySelector('[data-moves]');
            if (moves) moves.hidden = false;
            const movesOnly = moves?.querySelector('input').checked;
            let total = 0;
            let movesFound = 0;
            for (const row of journal.querySelectorAll('[data-entry]')) {
                row.hidden = (movesOnly && row.dataset.entry !== 'move')
                    || (category && category !== row.dataset.code && category !== row.dataset.from)
                    || !normalize(row.textContent).includes(query);
                if (!row.hidden) {
                    total++;
                    if (row.dataset.entry === 'move') movesFound++;
                }
            }
            journal.querySelector('[data-total]').textContent = total;
            if (moves) journal.querySelector('[data-move-total]').textContent = movesFound;
            journal.querySelector('[data-journal-empty]').hidden = !!total;
        }
        if (!input) return;
        const fleet = board.querySelector('[data-fleet]');
        const repairsOnly = desktop.matches && fleet?.querySelector('[data-repairs]').checked;
        let repairs = 0;
        let totalRows = 0;
        let found = 0;
        for (const group of board.querySelectorAll('[data-group]')) {
            let count = 0;
            for (const row of group.querySelectorAll('[data-machine]')) {
                totalRows++;
                const match = (!category || category === group.dataset.group) && normalize(row.textContent).includes(query);
                const repair = row.classList.contains('repair');
                if (match && repair) repairs++;
                row.hidden = !match || (repairsOnly && !repair);
                if (!row.hidden) count++;
            }
            group.hidden = !count;
            found += count;
        }
        board.querySelector('table').hidden = !found;
        board.querySelector('[data-missing]').hidden = !!found;
        board.querySelector('[data-print]').disabled = !found;
        board.querySelector('[data-filter-info]').hidden = !found || !(category || query || repairsOnly);
        board.querySelector('[data-found]').textContent = 'Показано ' + found + ' из ' + totalRows;
        if (fleet) {
            for (const button of fleet.querySelectorAll('[data-fleet-code]')) {
                button.setAttribute('aria-pressed', String(category === button.dataset.fleetCode));
            }
            fleet.querySelector('[data-repair-count]').textContent = repairs;
        }
    }

    function prepareBoard() {
        const tools = board.querySelector('[data-tools]');
        if (tools) {
            tools.hidden = false;
            board.querySelector('[data-print]').hidden = false;
            const fleet = board.querySelector('[data-fleet]');
            if (fleet) fleet.hidden = false;
        }
        const form = board.querySelector('.calendar');
        if (form) {
            const versions = form.elements.namedItem('at');
            const date = form.elements.date;
            const submit = form.querySelector('.show-date');
            function dateChanged() {
                const changed = date.value !== date.defaultValue;
                submit.hidden = !changed;
                if (versions) {
                    versions.disabled = changed;
                    versions.hidden = changed;
                }
            }
            date.addEventListener('input', dateChanged);
            dateChanged();
            if (versions) versions.addEventListener('change', () => form.requestSubmit());
        }
    }

    function warn(message) {
        notice.hidden = !message;
        notice.textContent = message;
    }

    // Both layouts share the same search and equipment selection. Never keep
    // a desktop-only filter active when a window is narrowed.
    function arrangeWorkspace() {
        const journal = board.querySelector('.changes');
        const repairs = board.querySelector('[data-repairs]');
        if (repairs && !desktop.matches) repairs.checked = false;
        if (journal) journal.open = desktop.matches;
        const choice = /^#entry-(\d+)(-moves)?$/.exec(location.hash);
        const moves = journal?.querySelector('[data-moves] input');
        if (moves && choice && desktop.matches) moves.checked = !!choice[2];
        filterRows();
        if (!desktop.matches || !journal) return;
        // The server selects a moment. Several machines can change at that
        // instant. Only the clicked entry determines the scroll destination.
        const entries = journal.querySelectorAll('[data-entry]');
        const selected = (choice && entries[choice[1]]?.querySelector('a[aria-current]'))
            || journal.querySelector('a[aria-current]');
        board.querySelector('.at-event')?.classList.remove('at-event');
        if (selected) {
            for (const link of journal.querySelectorAll('a[aria-current]')) {
                link.setAttribute('aria-current', String(link === selected));
            }
            selected.scrollIntoView({block: 'center'});
            const target = selected.closest('[data-entry]').dataset.target;
            const row = Array.from(board.querySelectorAll('[data-machine]')).find(el => el.dataset.machine === target);
            if (row) {
                row.classList.add('at-event');
                row.scrollIntoView({block: 'center'});
            }
        }
    }

    function applyFilters() {
        filterRows();
        const pane = board.querySelector('[data-table-pane]');
        if (pane) pane.scrollTop = 0;
        const journal = board.querySelector('.changes');
        if (journal) {
            journal.scrollTop = 0;
            journal.querySelector('ol').scrollTop = 0;
        }
    }

    async function refresh() {
        if (running || document.hidden) return;
        running = true;
        const button = board.querySelector('[data-refresh]');
        button?.setAttribute('aria-busy', 'true');
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 15000);
        try {
            const result = await fetch(window.location.href, {
                cache: 'no-store', credentials: 'same-origin', redirect: 'manual', signal: controller.signal,
            });
            if (result.type === 'opaqueredirect' || [401, 403].includes(result.status)) {
                page.replaceChildren();
                window.location.reload();
                return;
            }
            if (!result.ok) throw new Error('board unavailable');
            const update = new DOMParser().parseFromString(await result.text(), 'text/html');
            if (update.querySelector('[data-crew-entry]')) {
                page.replaceChildren();
                window.location.replace(update.querySelector('[data-crew-login]').href);
                return;
            }
            const next = update.querySelector('[data-board]');
            if (!next) throw new Error('unexpected document');
            if (update.querySelector('.account span')?.textContent !== page.querySelector('.account span')?.textContent) {
                window.location.reload();
                return;
            }
            const search = board.querySelector('[data-search]');
            const category = board.querySelector('[data-category]');
            const focused = document.activeElement;
            const repairsOnly = board.querySelector('[data-repairs]')?.checked;
            const oldPane = board.querySelector('[data-table-pane]');
            const scrollTop = oldPane?.scrollTop;
            // A new partner or repair can change the height of rows above
            // the one being read. Anchor the first visible machine.
            const headerBottom = oldPane?.querySelector('thead').getBoundingClientRect().height || 0;
            const top = scrollTop && oldPane.getBoundingClientRect().top + headerBottom;
            const anchor = scrollTop && Array.from(oldPane.querySelectorAll('[data-machine]:not([hidden])'))
                .find(row => row.getBoundingClientRect().bottom > top);
            const offset = anchor && anchor.getBoundingClientRect().top - oldPane.getBoundingClientRect().top;
            const fleetTop = board.querySelector('[data-fleet]')?.scrollTop;
            if (search && next.querySelector('[data-search]') &&
                    board.querySelector('.controls').textContent === next.querySelector('.controls').textContent) {
                // Keep the keyboard and selection intact during automatic updates.
                board.querySelector('.sheet').replaceWith(next.querySelector('.sheet'));
            } else {
                board.replaceChildren(...next.childNodes);
                const newSearch = board.querySelector('[data-search]');
                const newCategory = board.querySelector('[data-category]');
                if (newSearch && search) {
                    newSearch.value = search.value;
                    newCategory.value = category.value;
                    if (!newCategory.value) newCategory.selectedIndex = 0;
                    if (focused === search) newSearch.focus({preventScroll: true});
                    if (repairsOnly) board.querySelector('[data-repairs]').checked = true;
                }
            }
            prepareBoard();
            filterRows();
            const pane = board.querySelector('[data-table-pane]');
            if (pane && scrollTop) {
                const row = anchor && Array.from(pane.querySelectorAll('[data-machine]:not([hidden])'))
                    .find(item => item.dataset.machine === anchor.dataset.machine);
                pane.scrollTop = row ? row.getBoundingClientRect().top - pane.getBoundingClientRect().top - offset : scrollTop;
            }
            const fleet = board.querySelector('[data-fleet]');
            if (fleet && fleetTop) fleet.scrollTop = fleetTop;
            warn('');
            lastUpdated = Date.now();
        } catch {
            warn('Не удалось обновить расстановку. Показаны данные с последней загрузки.');
        } finally {
            clearTimeout(timer);
            button?.removeAttribute('aria-busy');
            running = false;
        }
    }

    board.addEventListener('input', event => {
        if (event.target.matches('[data-search], [data-category], [data-repairs], [data-moves] input')) applyFilters();
    });
    board.addEventListener('click', event => {
        const link = event.target.closest('[data-entry] a');
        if (link) {
            const moves = board.querySelector('[data-moves] input')?.checked;
            const index = Array.from(link.closest('ol').children).indexOf(link.parentElement);
            link.hash = desktop.matches ? 'entry-' + index + (moves ? '-moves' : '') : 'sheet-title';
        }
        const group = event.target.closest('[data-fleet-code]');
        if (group) {
            board.querySelector('[data-category]').value = group.dataset.fleetCode;
            applyFilters();
        }
        if (event.target.closest('[data-print]')) window.print();
        if (event.target.closest('[data-refresh]')) {
            event.preventDefault();
            refresh();
        }
        if (event.target.closest('[data-clear]')) {
            const input = board.querySelector('[data-search]');
            input.value = '';
            board.querySelector('[data-category]').value = '';
            for (const field of board.querySelectorAll('[data-repairs], [data-moves] input')) field.checked = false;
            applyFilters();
            input.focus();
        }
    });
    document.addEventListener('keydown', event => {
        if (!desktop.matches || event.key !== '/' || event.ctrlKey || event.altKey || event.metaKey ||
                event.target.closest('input, select, textarea, [contenteditable]')) return;
        const input = board.querySelector('[data-search]');
        if (input) {
            event.preventDefault();
            input.select();
        }
    });
    prepareBoard();
    arrangeWorkspace();
    desktop.addEventListener('change', arrangeWorkspace);
    if (!live) window.addEventListener('hashchange', arrangeWorkspace);
    window.addEventListener('pageshow', event => {
        if (event.persisted) window.location.reload();
    });
    window.addEventListener('offline', () => warn('Нет связи. Показаны данные с последней загрузки.'));
    if (!live) {
        // Check the open archive without reloading or recalculating a historical shift.
        const checkHistoryAccess = async () => {
            if (document.hidden || !navigator.onLine) return;
            try {
                const result = await fetch(window.location.href, {
                    method: 'HEAD', cache: 'no-store', redirect: 'manual'
                });
                if (result.type === 'opaqueredirect' || [401, 403].includes(result.status)) {
                    board.hidden = true;
                    window.location.reload();
                } else if (result.ok) warn('');
            } catch {
                warn('Нет связи. Показаны данные с последней загрузки.');
            }
        };
        window.addEventListener('online', checkHistoryAccess);
        document.addEventListener('visibilitychange', checkHistoryAccess);
        window.setInterval(checkHistoryAccess, 60000);
    }
    if (live) {
        window.addEventListener('online', refresh);
        window.setInterval(refresh, 60000);
        document.addEventListener('visibilitychange', () => {
            if (!document.hidden && Date.now() - lastUpdated > 15000) refresh();
        });
    }
})();
