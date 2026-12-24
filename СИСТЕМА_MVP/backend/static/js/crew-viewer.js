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

    // Keep an installed /crew/ app on its original host. New installs use
    // the separate origin even when following an old shared link.
    if (entry && !standalone && page.dataset.installUrl) {
        window.location.replace(page.dataset.installUrl);
        return;
    }

    if ('serviceWorker' in navigator) {
        navigator.serviceWorker.register(page.dataset.worker, {scope: page.dataset.scope}).catch(() => {});
    }

    if (entry && standalone) {
        page.querySelector('[data-install-options]').hidden = true;
        login.textContent = 'Войти в приложение';
        window.location.replace(login.href);
        return;
    }

    if (!standalone && install) {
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

    // The preference belongs to this browser. Never persist the roster.
    const layoutKey = 'crew-viewer-columns';
    const wide = matchMedia('(min-width: 1100px)');
    const printMedia = matchMedia('print');
    let printing = false;
    let columns = '2';
    try {
        if (localStorage.getItem(layoutKey) === '1') columns = '1';
    } catch { /* Storage is optional in private windows. */ }

    // Move the existing rows, so filters, exports and selected history events
    // always operate on one copy of each machine or person in the original order.
    function joinTables(pane) {
        const [left, right] = pane.querySelectorAll(':scope > table');
        if (right) {
            const tail = right.querySelector('[data-continuation]');
            if (tail) {
                left.lastElementChild.append(...tail.rows);
                tail.remove();
            }
            left.append(...right.tBodies);
            right.remove();
        }
        pane.classList.remove('paired');
        return left;
    }

    function pairTables(pane, left, rows) {
        pane.classList.add('paired');
        const cut = Math.ceil(rows.length / 2);

        const right = left.cloneNode(false);
        right.append(left.querySelector('colgroup').cloneNode(true), left.tHead.cloneNode(true));
        const first = rows[cut];
        const section = first.parentElement;
        const sections = Array.from(left.tBodies);
        const following = sections.slice(sections.indexOf(section) + 1);
        if (first.previousElementSibling) {
            const tail = section.cloneNode(false);
            tail.dataset.continuation = '';
            tail.append(...Array.from(section.rows).slice(first.sectionRowIndex));
            right.append(tail);
        } else {
            right.append(section);
        }
        right.append(...following);
        left.after(right);
    }

    function layoutTables() {
        const pane = board.querySelector('[data-table-pane]');
        if (!pane) return;
        const sections = [pane, ...pane.querySelectorAll('[data-reserve]')];
        const tables = sections.map(joinTables).filter(table => table && !table.hidden && !table.parentElement.hidden);
        const controls = board.querySelector('[data-layout]');
        if (!controls) return;
        controls.hidden = !document.fullscreenElement && (!wide.matches || !tables.length);
        const expand = controls.querySelector('[data-fullscreen]');
        expand.hidden = !document.fullscreenEnabled;
        expand.title = document.fullscreenElement ? 'Выйти из полноэкранного режима (Esc)' : 'На весь экран';
        expand.setAttribute('aria-label', expand.title);
        for (const button of controls.querySelectorAll('[data-columns]')) {
            button.setAttribute('aria-pressed', String(button.dataset.columns === columns));
        }
        if (!wide.matches || columns !== '2' || printing || printMedia.matches) return;
        for (const table of tables) {
            const rows = table.querySelectorAll('tbody tr:not([hidden])');
            if (rows.length > 1) pairTables(table.parentElement, table, rows);
        }
    }

    function filterReserve(query, include) {
        const reserve = board.querySelector('[data-reserve]');
        if (!reserve) return 0;
        let found = 0;
        for (const row of reserve.querySelectorAll('[data-reserve-person]')) {
            const [job, name] = row.cells;
            row.hidden = !include || ![job.textContent, job.title, name.textContent]
                .some(value => normalize(value).includes(query));
            if (!row.hidden) found++;
        }
        reserve.hidden = !found;
        reserve.querySelector('[data-reserve-count]').textContent = found;
        return found;
    }

    function filterRows() {
        const input = board.querySelector('[data-search]');
        const query = normalize(input?.value || '');
        // A garage number must not match an interval or a journal clock.
        const byNumber = /^\d+$/.test(query);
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
                    || (byNumber
                        ? ![row.dataset.target, row.dataset.previous].some(name => normalize(name || '').includes(query))
                        : !normalize(row.textContent).includes(query));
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
        const pane = board.querySelector('[data-table-pane]');
        if (pane.classList.contains('paired')) joinTables(pane);
        const fleet = board.querySelector('[data-fleet]');
        const repairsOnly = desktop.matches && fleet?.querySelector('[data-repairs]').checked;
        let repairs = 0;
        let totalRows = 0;
        let found = 0;
        for (const group of board.querySelectorAll('[data-group]')) {
            let count = 0;
            for (const row of group.querySelectorAll('[data-machine]')) {
                totalRows++;
                const match = (!category || category === group.dataset.group)
                    && normalize(byNumber ? row.cells[1].textContent : row.textContent).includes(query);
                const repair = row.classList.contains('repair');
                if (repair && (match || category === 'reserve')) repairs++;
                row.hidden = !match || (repairsOnly && !repair);
                if (!row.hidden) count++;
            }
            group.hidden = !count;
            found += count;
        }
        const table = pane.querySelector(':scope > table');
        if (table) table.hidden = !found;
        const reserved = filterReserve(query, !repairsOnly && !byNumber && (!category || category === 'reserve'));
        const empty = !found && !reserved;
        board.querySelector('[data-missing]').hidden = !empty;
        board.querySelector('[data-print]').disabled = empty;
        board.querySelector('[data-filter-info]').hidden = empty || !(category || query || repairsOnly);
        board.querySelector('[data-found]').textContent = [
            found ? 'Показано ' + found + ' из ' + totalRows : '',
            reserved ? 'В резерве ' + reserved : '',
        ].filter(Boolean).join(' · ');
        if (fleet) {
            for (const button of fleet.querySelectorAll('[data-fleet-code]')) {
                button.setAttribute('aria-pressed', String(category === button.dataset.fleetCode));
            }
            fleet.querySelector('[data-repair-count]').textContent = repairs;
        }
        layoutTables();
    }

    let markedMachine = '';

    function markRow(row, marked) {
        const button = row.querySelector('.row-time');
        row.classList.toggle('marked', marked);
        button.setAttribute('aria-pressed', String(marked));
        if (row.closest('.overview') && row.querySelector('.period')) {
            row.classList.toggle('show-time', marked);
            button.setAttribute('aria-expanded', String(marked));
        } else {
            row.classList.remove('show-time');
            button.removeAttribute('aria-expanded');
        }
    }

    function selectRow(row) {
        const previous = board.querySelector('tr.marked');
        if (previous) markRow(previous, false);
        markedMachine = row?.dataset.machine || '';
        if (row) {
            markRow(row, true);
            row.querySelector('.row-time').focus({preventScroll: true});
            row.scrollIntoView({block: 'nearest'});
        }
    }

    function prepareBoard() {
        const times = board.querySelector('[data-times]');
        if (times) {
            const sheet = times.closest('.sheet');
            const periods = sheet.querySelectorAll('.period');
            times.hidden = !periods.length;
            // An unannotated period always means an assignment, never an
            // opened shift. Keep the original text for print and screen readers.
            if (periods.length) sheet.classList.add('overview');
        }
        for (const row of board.querySelectorAll('[data-machine]')) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'row-time';
            const action = row.querySelector('.period') ? 'Выделить строку и показать время' : 'Выделить строку';
            button.setAttribute('aria-label', action + ' · ' + row.dataset.machine);
            row.cells[1].append(button);
            markRow(row, row.dataset.machine === markedMachine);
        }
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
        const changed = notice.hidden !== !message;
        notice.hidden = !message;
        notice.textContent = message;
        if (changed) layoutTables();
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
            if (selected.closest('[data-entry]').dataset.entry === 'reserve') {
                board.querySelector('[data-reserve]:not([hidden])')?.scrollIntoView({block: 'center'});
            }
            const row = Array.from(board.querySelectorAll('[data-machine]')).find(el => el.dataset.machine === target);
            if (row) {
                row.classList.add('at-event');
                row.scrollIntoView({block: 'center'});
            }
        }
    }

    function applyFilters() {
        if (markedMachine) selectRow(null);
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
            const headerBottom = oldPane?.querySelector('thead')?.getBoundingClientRect().height || 0;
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
                    const repairs = board.querySelector('[data-repairs]');
                    if (repairs) repairs.checked = !!repairsOnly;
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
        if (event.target.matches('[data-repairs]') && board.querySelector('[data-category]').value === 'reserve') {
            board.querySelector('[data-category]').value = '';
        }
        if (event.target.matches('[data-category]') && event.target.value === 'reserve') {
            const repairs = board.querySelector('[data-repairs]');
            if (repairs) repairs.checked = false;
        }
        if (event.target.matches('[data-search], [data-category], [data-repairs], [data-moves] input')) applyFilters();
    });
    board.addEventListener('click', event => {
        const times = event.target.closest('[data-times]');
        if (times) {
            const sheet = times.closest('.sheet');
            const compact = sheet.classList.toggle('overview');
            times.setAttribute('aria-pressed', String(!compact));
            times.title = compact ? 'Показать интервалы по Владивостоку. Для одной машины нажмите на строку' : 'Вернуться к сводной таблице';
            for (const row of sheet.querySelectorAll('[data-machine]')) markRow(row, false);
            markedMachine = '';
            layoutTables();
            sheet.querySelector('.at-event')?.scrollIntoView({block: 'center'});
            return;
        }
        const row = event.target.closest('[data-machine]');
        if (row && desktop.matches && (!event.detail || window.getSelection()?.isCollapsed)) {
            selectRow(row.classList.contains('marked') ? null : row);
            return;
        }
        if (event.target.closest('[data-fullscreen]')) {
            const action = document.fullscreenElement
                ? document.exitFullscreen() : document.documentElement.requestFullscreen();
            action.catch(() => warn('Браузер не разрешил полноэкранный режим.'));
            return;
        }
        const choice = event.target.closest('[data-columns]');
        if (choice && choice.dataset.columns !== columns) {
            columns = choice.dataset.columns;
            try { localStorage.setItem(layoutKey, columns); } catch { /* Use this page only. */ }
            layoutTables();
            const pane = board.querySelector('[data-table-pane]');
            pane.scrollTop = 0;
            pane.querySelector('.at-event')?.scrollIntoView({block: 'center'});
        }
        const link = event.target.closest('[data-entry] a');
        if (link) {
            const moves = board.querySelector('[data-moves] input')?.checked;
            const index = Array.from(link.closest('ol').children).indexOf(link.parentElement);
            const anchor = link.closest('[data-entry]').dataset.entry === 'reserve' ? 'reserve-title' : 'sheet-title';
            link.hash = desktop.matches ? 'entry-' + index + (moves ? '-moves' : '') : anchor;
        }
        const group = event.target.closest('[data-fleet-code]');
        if (group) {
            board.querySelector('[data-category]').value = group.dataset.fleetCode;
            if (group.dataset.fleetCode === 'reserve') board.querySelector('[data-repairs]').checked = false;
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
        if (desktop.matches && event.key === 'Escape' && markedMachine) selectRow(null);
        if (desktop.matches && event.target.matches('.row-time') && ['ArrowDown', 'ArrowUp'].includes(event.key)) {
            const rows = [...event.target.closest('table').querySelectorAll('[data-machine]:not([hidden])')];
            const next = rows.indexOf(event.target.closest('tr')) + (event.key === 'ArrowDown' ? 1 : -1);
            event.preventDefault();
            if (rows[next]) selectRow(rows[next]);
            return;
        }
        if (!desktop.matches || document.fullscreenElement || event.key !== '/' || event.ctrlKey || event.altKey || event.metaKey ||
                event.target.closest('input, select, textarea, [contenteditable]')) return;
        const input = board.querySelector('[data-search]');
        if (input) {
            event.preventDefault();
            input.select();
        }
    });
    prepareBoard();
    arrangeWorkspace();
    let resizeFrame;
    window.addEventListener('resize', () => {
        cancelAnimationFrame(resizeFrame);
        resizeFrame = requestAnimationFrame(layoutTables);
    });
    window.addEventListener('beforeprint', () => {
        printing = true;
        layoutTables();
    });
    window.addEventListener('afterprint', () => {
        printing = false;
        layoutTables();
    });
    printMedia.addEventListener('change', layoutTables);
    document.addEventListener('fullscreenchange', layoutTables);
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
