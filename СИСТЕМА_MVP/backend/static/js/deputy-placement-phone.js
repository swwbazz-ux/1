// The same board, filters and permissions are used at every size.
window.deputyPlacementPhone = function (root, shell) {
    "use strict";
    if (!root.querySelector("[data-phone-toggle]")) return;
    const media = window.matchMedia("(orientation: landscape) and (max-width: 1100px) and (max-height: 540px)");
    const toggles = root.querySelectorAll("[data-phone-toggle]");
    const tools = root.querySelector(".deputy-phone-tools");
    const categories = root.querySelector("[data-category-nav]");
    const search = root.querySelector("[data-planning-search]");
    const searchPlaceholder = search.placeholder;
    const board = root.querySelector("[data-assignment-board]");
    const pool = root.querySelector("[data-employee-list]");
    const guide = root.querySelector("[data-seat-guide]");
    const candidateSearch = shell.querySelector("[data-candidate-search]");
    const categoryToggle = root.querySelector(".phone-category");
    const categoryStatus = root.querySelector("[data-phone-status]");
    const saveState = root.querySelector("[data-autosave-state]");
    const viewport = window.visualViewport;
    const groups = [".deputy-planning-scope", ".deputy-board-summary", ".deputy-toolbar-actions"]
        .map(selector => ({element: root.querySelector(selector), anchor: document.createComment(selector)}));
    const panels = {
        menu: shell.querySelector(".deputy-console-header"),
        categories,
        people: root.querySelector(".deputy-employee-pool"),
        tools
    };
    const watch = shell.querySelector('.deputy-watch-card[aria-current="page"] strong');
    if (watch) root.querySelector("[data-phone-watch]").textContent = watch.textContent.split("·").pop().trim();
    for (const toggle of toggles) {
        const name = toggle.dataset.phoneToggle;
        const panel = panels[name];
        if (!panel.id) panel.id = "deputy-phone-" + name;
        toggle.setAttribute("aria-controls", panel.id);
        toggle.addEventListener("click", () => {
            const next = shell.dataset.phonePanel === name ? "" : name;
            if (search.value && (name === "people" || !root.querySelector(".deputy-search-results").hidden)) {
                search.value = "";
                search.dispatchEvent(new Event("input", {bubbles: true}));
            }
            open(next);
        });
    }

    function open(name) {
        if (name) shell.dataset.phonePanel = name;
        else delete shell.dataset.phonePanel;
        tools.hidden = name !== "tools";
        for (const toggle of toggles) {
            toggle.setAttribute("aria-expanded", String(name === toggle.dataset.phoneToggle));
        }
    }

    function showStatus() {
        if (!media.matches) return;
        const status = categories.querySelector('[aria-current="page"] .deputy-category-status');
        const busy = saveState?.matches(".is-saving, .is-error");
        categoryStatus.textContent = busy ? saveState.querySelector("[data-autosave-text]").textContent
            : (status?.textContent.split(" · ")[0] || "");
    }

    function refresh() {
        if (!media.matches) return;
        const label = categories.querySelector('[aria-current="page"] strong');
        root.querySelector("[data-phone-category]").textContent = label?.textContent || "Техника";
        categoryToggle.hidden = categories.hidden;
        showStatus();
        root.querySelector("[data-phone-free]").textContent = root.querySelector("[data-available-count]").textContent;
        const filter = root.querySelector('[data-row-filter][aria-pressed="true"]');
        const filtered = filter && filter.dataset.rowFilter !== "all";
        const more = root.querySelector(".phone-more");
        more.classList.toggle("is-filtered", Boolean(filtered));
        more.querySelector("span").textContent = filtered ? filter.querySelector("span").textContent : "Ещё";
        more.setAttribute("aria-label", filtered ? "Фильтр · " + more.querySelector("span").textContent : "Фильтры и действия");
    }

    function fitKeyboard() {
        if (!media.matches || !viewport || viewport.scale !== 1) return;
        document.body.style.setProperty("--phone-height", Math.round(viewport.height) + "px");
        document.body.classList.toggle("deputy-short-view", viewport.height < 255);
    }

    function layout() {
        const active = media.matches;
        open("");
        document.body.classList.toggle("deputy-phone-layout", active);
        for (const toggle of toggles) {
            toggle.hidden = !active || (toggle.dataset.phoneToggle === "people" && root.hasAttribute("data-deputy-snapshot"));
        }
        // Move the existing controls, preserving all listeners and in-flight requests.
        for (const {element, anchor} of groups) {
            if (active) {
                element.before(anchor);
                tools.append(element);
            } else if (anchor.isConnected) anchor.replaceWith(element);
        }
        if (guide) {
            guide.querySelector("[data-seat-remove]").textContent = active ? "Снять" : "Снять с техники";
            guide.querySelector("[data-seat-cancel]").textContent = active ? "Отмена" : "Отменить выбор";
            guide.querySelector("[data-seat-machine-filter]").placeholder = active ? "№ машины" : "№ 24";
        }
        if (!active) {
            document.body.style.removeProperty("--phone-height");
            document.body.classList.remove("deputy-short-view");
        }
        search.placeholder = active ? "ФИО или № машины" : searchPlaceholder;
        fitKeyboard();
        refresh();
    }

    root.addEventListener("deputy:placement-rendered", refresh);
    if (saveState) new MutationObserver(showStatus).observe(saveState, {attributes: true, attributeFilter: ["class"]});
    root.addEventListener("click", event => {
        if (!media.matches) return;
        if (event.target.closest("[data-brigade-filter]")) {
            refresh();
            open("people");
        } else if (event.target.closest("[data-category-nav] a, [data-row-filter], [data-open-newcomers], [data-open-secondary]")) {
            refresh();
            open("");
        }
    });
    search.addEventListener("input", () => {
        if (media.matches && (shell.dataset.phonePanel !== "people" || /\d/.test(search.value))) open("");
    });
    shell.addEventListener("keydown", event => {
        if (media.matches && event.key === "Enter" && !event.isComposing &&
                (event.target === search || event.target === candidateSearch)) event.target.blur();
    });
    document.addEventListener("keydown", event => {
        if (event.key !== "Escape" || !shell.dataset.phonePanel || document.querySelector("dialog[open]")) return;
        const toggle = root.querySelector('[data-phone-toggle][aria-expanded="true"]');
        open("");
        toggle?.focus({preventScroll: true});
    });
    root.addEventListener("dragstart", event => {
        if (media.matches && event.target.closest("[data-employee-list], [data-assignment-board]")) {
            event.preventDefault();
            event.stopPropagation();
        }
    }, true);
    media.addEventListener("change", layout);
    viewport?.addEventListener("resize", fitKeyboard);
    layout();

    return {
        get active() { return media.matches; },
        reveal(assigned) {
            if (media.matches) open(assigned ? "" : "people");
        },
        startPick(hit) {
            if (!media.matches) return;
            const from = {panel: shell.dataset.phonePanel, query: search.value, hit, list: pool.scrollTop, top: board.scrollTop};
            open("");
            return from;
        },
        restore(from, peopleSearch) {
            if (from.hit) {
                peopleSearch.reveal(from.hit.person, from.hit.place, true, from.query);
            } else if (from.query) {
                search.value = from.query;
                search.dispatchEvent(new Event("input", {bubbles: true}));
            }
            if (media.matches) open(from.panel);
            refresh();
            board.scrollTop = from.top;
            pool.scrollTop = from.list;
        },
        saved(node) {
            if (!media.matches || !node) return;
            node.scrollIntoView({block: "center"});
            node.classList.add("phone-saved");
            setTimeout(() => node.classList.remove("phone-saved"), 3500);
        }
    };
};
