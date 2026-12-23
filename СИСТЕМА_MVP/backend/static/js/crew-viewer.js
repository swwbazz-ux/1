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
        if (entry) {
            install.hidden = false;
            const ios = /iPhone|iPad|iPod/.test(navigator.userAgent)
                || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
            if (ios) help.querySelector('[data-android]').hidden = true;
            if (/Android/.test(navigator.userAgent)) help.querySelector('[data-ios]').hidden = true;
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
                status.textContent = 'Когда значок появится на главном экране, откройте «Расстановку» и войдите в приложение.';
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
                    status.textContent = 'Дождитесь появления значка «Расстановка» и откройте приложение.';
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
        let found = 0;
        for (const group of board.querySelectorAll('[data-group]')) {
            let count = 0;
            for (const row of group.querySelectorAll('[data-machine]')) {
                row.hidden = (category && category !== group.dataset.group) || !normalize(row.textContent).includes(query);
                if (!row.hidden) count++;
            }
            group.hidden = !count;
            found += count;
        }
        board.querySelector('table').hidden = !found;
        board.querySelector('[data-missing]').hidden = !!found;
    }

    function prepareBoard() {
        const tools = board.querySelector('[data-tools]');
        if (tools) tools.hidden = false;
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
        filterRows();
    }

    function warn(message) {
        notice.hidden = !message;
        notice.textContent = message;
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
                }
            }
            prepareBoard();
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
        if (event.target.matches('[data-search], [data-category], [data-moves] input')) filterRows();
    });
    board.addEventListener('click', event => {
        if (event.target.closest('[data-refresh]')) {
            event.preventDefault();
            refresh();
        }
        if (event.target.closest('[data-clear]')) {
            const input = board.querySelector('[data-search]');
            input.value = '';
            board.querySelector('[data-category]').value = '';
            filterRows();
            input.focus();
        }
    });
    prepareBoard();
    window.addEventListener('pageshow', event => {
        if (event.persisted) window.location.reload();
    });
    window.addEventListener('offline', () => warn('Нет связи. Показаны данные с последней загрузки.'));
    if (!live) window.addEventListener('online', () => warn(''));
    if (live) {
        window.addEventListener('online', refresh);
        window.setInterval(refresh, 60000);
        document.addEventListener('visibilitychange', () => {
            if (!document.hidden && Date.now() - lastUpdated > 15000) refresh();
        });
    }
})();
