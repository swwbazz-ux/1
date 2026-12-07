(function (root) {
    "use strict";

    var CATALOG_SCHEMA = "driver-free-bucket-catalog-v1";
    var STATE_SCHEMA = "driver-free-bucket-state-v1";
    var CATALOG_STALE_AFTER_MS = 60 * 60 * 1000;
    var pendingFragment = null;
    var currentController = null;

    function text(value) {
        return String(value == null ? "" : value).trim();
    }

    function positive(value) {
        value = Number(value);
        return Number.isInteger(value) && value > 0 ? value : null;
    }

    function clone(value) {
        return JSON.parse(JSON.stringify(value));
    }

    function readJsonScript(document, id) {
        var node = document && document.getElementById(id);
        if (!node) return null;
        try { return JSON.parse(node.textContent || "null"); } catch (error) { return null; }
    }

    function normalizeItem(item) {
        item = item || {};
        var id = positive(item.id || item.excavator_id);
        if (!id) return null;
        var dumpPoints = (Array.isArray(item.dump_points) ? item.dump_points : []).map(function (point) {
            point = point || {};
            var pointId = positive(point.id || point.dump_point_id);
            return pointId ? {
                id: pointId,
                name: text(point.name || point.dump_point),
                transport_distance_km: text(point.transport_distance_km)
            } : null;
        }).filter(Boolean);
        if (!dumpPoints.length && positive(item.dump_point_id)) {
            dumpPoints.push({
                id: positive(item.dump_point_id),
                name: text(item.dump_point),
                transport_distance_km: text(item.transport_distance_km)
            });
        }
        var primaryDumpPoint = dumpPoints[0] || {};
        var missingFields = Array.isArray(item.missing_fields) ? item.missing_fields.map(text).filter(Boolean) : [];
        return {
            id: id,
            label: text(item.label) || ("ЭКС-" + id),
            complex_label: text(item.complex_label),
            is_primary: item.is_primary === true || item.is_primary === "true",
            available: item.available === undefined
                ? missingFields.length === 0
                : item.available !== false && item.available !== "false",
            loading_point: text(item.loading_point),
            loading_horizon: text(item.loading_horizon),
            loading_block: text(item.loading_block),
            rock_type_id: positive(item.rock_type_id),
            rock_type: text(item.rock_type || item.rock_type_name),
            dump_point_id: positive(item.dump_point_id || primaryDumpPoint.id),
            dump_point: text(item.dump_point || primaryDumpPoint.name),
            dump_points: dumpPoints,
            transport_distance_km: text(item.transport_distance_km || primaryDumpPoint.transport_distance_km),
            placement_updated_at: text(item.placement_updated_at),
            missing_fields: missingFields
        };
    }

    function normalizeCatalog(value, stale) {
        value = value || {};
        if (value.schema && value.schema !== CATALOG_SCHEMA) return null;
        var items = (Array.isArray(value.excavators) ? value.excavators : []).map(normalizeItem).filter(Boolean);
        return {
            schema: CATALOG_SCHEMA,
            generated_at: text(value.generated_at),
            version: Number(value.version || 0),
            complete: value.complete === true,
            stale: stale === true || value.stale === true,
            missing_fields: Array.isArray(value.missing_fields) ? value.missing_fields.map(text).filter(Boolean) : [],
            primary_excavator_id: positive(value.primary_excavator_id),
            primary_assignment_label: text(value.primary_assignment_label),
            excavators: items
        };
    }

    function isAuthoritativeCatalog(value) {
        return !!(
            value
            && typeof value === "object"
            && !Array.isArray(value)
            && value.schema === CATALOG_SCHEMA
            && value.complete === true
            && Array.isArray(value.excavators)
        );
    }

    function catalogIsStale(value, windowObject, nowValue) {
        value = value || {};
        if (value.stale === true) return true;
        if (windowObject && windowObject.navigator && windowObject.navigator.onLine === false) return true;
        var generatedAt = Date.parse(value.generated_at || "");
        if (!generatedAt) return true;
        var now = Number(nowValue);
        if (!Number.isFinite(now)) now = Date.now();
        return now - generatedAt >= CATALOG_STALE_AFTER_MS;
    }

    function normalizeState(value) {
        value = value || {};
        var selection = normalizeItem(value.selection);
        return {
            schema: STATE_SCHEMA,
            generated_at: text(value.generated_at),
            version: Number(value.version || 0),
            active: value.active === true && !!selection,
            acceptance_id: positive(value.acceptance_id),
            acceptance_local_id: text(value.acceptance_local_id),
            status: text(value.status),
            can_cancel: value.can_cancel === true,
            selection: selection,
            sync_mode: text(value.sync_mode) || "confirmed",
            catalog_version: Number(value.catalog_version || value.version || 0),
            catalog_generated_at: text(value.catalog_generated_at)
        };
    }

    function stateIsNewer(candidate, baseline) {
        candidate = normalizeState(candidate);
        baseline = normalizeState(baseline);
        if (candidate.version !== baseline.version) return candidate.version > baseline.version;
        return (Date.parse(candidate.generated_at || "") || 0) > (Date.parse(baseline.generated_at || "") || 0);
    }

    /* То же принятие ковша (серверный или местный номер). */
    function sameAcceptance(state, ended) {
        if (!state || !ended) return false;
        return (!!ended.local_id && text(state.acceptance_local_id) === text(ended.local_id))
            || (!!positive(ended.id) && positive(state.acceptance_id) === positive(ended.id));
    }

    function resolveInstalledState(serverState, savedState) {
        var fresh = normalizeState(serverState);
        /* Телефон погасил именно это принятие (отмена или рейс под ковш): страница
           из кэша, нарисованная раньше, его не воскрешает. Раньше после отмены
           запись просто удалялась, и перезапуск без сети снова показывал ковш
           активным (матрица без сети, 30.09.2026). Новое принятие — другой номер. */
        if (savedState && savedState.ended_acceptance && fresh.active && sameAcceptance(fresh, savedState.ended_acceptance)) {
            return normalizeState({active: false, status: text(savedState.status) || "cancelled", sync_mode: "local"});
        }
        var saved = normalizeState(savedState);
        /* "review" значит сервер уже ОТКЛОНИЛ эту попытку — она не может быть
           достовернее свежего ответа сервера. Держать её как активную здесь
           означало бы застревать в отклонённом состоянии навсегда: ни выбрать
           новый экскаватор (select() не пускает, пока state.active), ни отменить
           (отменять то, чего сервер не подтверждает, нечего). Только "local"
           (ещё не отправлено) достаточно веская причина не доверять свежему
           ответу — оно ещё может дойти до сервера и стать реальным. */
        var savedIsPending = saved.sync_mode === "local";
        if (!fresh.active && saved.active && savedIsPending && stateIsNewer(saved, fresh)) return saved;
        return fresh;
    }

    function displaySnapshot(item) {
        item = normalizeItem(item);
        if (!item) return {};
        return {
            excavator_id: item.id,
            excavator_label: item.label,
            complex_label: item.complex_label,
            loading_point: item.loading_point,
            loading_horizon: item.loading_horizon,
            loading_block: item.loading_block,
            rock_type_id: item.rock_type_id,
            rock_type_name: item.rock_type,
            dump_points: clone(item.dump_points),
            placement_updated_at: item.placement_updated_at,
            missing_fields: clone(item.missing_fields),
            is_primary: item.is_primary
        };
    }

    function itemFromEvent(event, catalog) {
        var payload = event && event.payload || {};
        var snapshot = event && event.context_snapshot || payload.display || {};
        var id = positive(payload.excavator_id || snapshot.excavator_id);
        var fromCatalog = catalog && catalog.excavators.find(function (item) { return item.id === id; });
        return normalizeItem(Object.assign({}, fromCatalog || {}, snapshot, {
            id: id,
            label: snapshot.excavator_label || (fromCatalog && fromCatalog.label)
        }));
    }

    function createDriverFreeBucketController(options) {
        options = options || {};
        var windowObject = options.window || root;
        var document = options.document || windowObject.document;
        var storage = options.storage || windowObject.localStorage;
        var shell = options.shell;
        var outbox = options.outbox;
        var accessId = text(shell && shell.dataset.driverAccessId);
        var authGeneration = text(shell && shell.dataset.driverAuthGeneration);
        var shiftId = text(shell && shell.dataset.driverShiftId);
        var truckId = text(shell && shell.dataset.driverCurrentTruckId);
        var catalogKey = CATALOG_SCHEMA + ":" + accessId + ":" + authGeneration;
        /* Ключ — по смене, которая сейчас на экране: смена, открытая на
           телефоне без связи, несёт местный ID, и после её открытия ключ тоже
           её (а не смены, с которой страница была нарисована). */
        function stateKey() {
            var currentShift = text(shell && shell.dataset.driverShiftId) || shiftId;
            return STATE_SCHEMA + ":" + accessId + ":" + currentShift + ":" + truckId;
        }
        var trigger = shell && shell.querySelector('[data-mobile-dial-action="free-bucket"]');
        var sheet = shell && shell.querySelector("[data-driver-free-bucket-sheet]");
        var grid = shell && shell.querySelector("[data-driver-free-bucket-grid]");
        var message = shell && shell.querySelector("[data-driver-free-bucket-message]");
        var returnFocus = null;
        var catalog = null;
        var state = normalizeState(options.state || {});

        function storageRead(key) {
            if (!storage) return null;
            try { return JSON.parse(storage.getItem(key) || "null"); } catch (error) { return null; }
        }

        function storageWrite(key, value) {
            if (!storage) return false;
            try {
                storage.setItem(key, JSON.stringify(value));
                return true;
            } catch (error) {
                return false;
            }
        }

        function storageRemove(key) {
            if (!storage) return;
            try { storage.removeItem(key); } catch (error) {}
        }

        /* Состояние на телефоне: активный ковш — целиком; погашенный — след
           «это принятие закончено» (см. resolveInstalledState), который живёт
           под ключом смены, пока его не сменит новый выбор. */
        function persistState(previous) {
            var key = stateKey();
            if (state.active) {
                storageWrite(key, state);
                return;
            }
            if (previous && previous.active && (previous.acceptance_local_id || previous.acceptance_id)) {
                storageWrite(key, {
                    schema: STATE_SCHEMA,
                    active: false,
                    status: text(state.status) || "cancelled",
                    sync_mode: "local",
                    ended_acceptance: {local_id: text(previous.acceptance_local_id), id: positive(previous.acceptance_id)},
                    ended_at: new Date().toISOString()
                });
                return;
            }
            var saved = storageRead(key);
            if (!(saved && saved.ended_acceptance)) storageRemove(key);
        }

        function installCatalog(serverCatalog, reset) {
            var fresh = isAuthoritativeCatalog(serverCatalog)
                ? normalizeCatalog(serverCatalog, false)
                : null;
            var previous = catalog;
            var cached = catalog || normalizeCatalog(storageRead(catalogKey), true);
            if (fresh && !reset && cached && (
                fresh.version < cached.version
                || (fresh.version === cached.version && Date.parse(fresh.generated_at) < Date.parse(cached.generated_at))
            )) {
                fresh = cached;
            }
            if (fresh) {
                storageWrite(catalogKey, fresh);
                catalog = normalizeCatalog(
                    fresh,
                    catalogIsStale(fresh, windowObject, typeof options.now === "function" ? options.now() : options.now)
                );
            } else {
                catalog = normalizeCatalog(storageRead(catalogKey), true) || normalizeCatalog({}, true);
            }
            var changed = !previous || previous.primary_excavator_id !== catalog.primary_excavator_id
                || previous.complete !== catalog.complete
                || JSON.stringify(previous.excavators) !== JSON.stringify(catalog.excavators);
            if (changed || previous.stale !== catalog.stale) renderTiles();
            if (!previous || previous.primary_assignment_label !== catalog.primary_assignment_label) {
                setNode("[data-driver-free-bucket-primary-label]", catalog.primary_assignment_label || "—");
            }
            if (changed && typeof windowObject.CustomEvent === "function" && typeof windowObject.dispatchEvent === "function") {
                windowObject.dispatchEvent(new windowObject.CustomEvent("driver-free-bucket-catalog-changed"));
            }
            return catalog;
        }

        var catalogTarget = 0;
        var catalogRequest = null;
        var catalogRetry = null;
        var catalogFailures = 0;
        var catalogRevision = 0;
        var catalogReset = false;

        function refreshCatalog(version, reset) {
            var url = sheet && sheet.dataset.driverFreeBucketCatalogUrl;
            if (!url || !shell || shell.isConnected === false || typeof windowObject.fetch !== "function") return;
            if (reset) {
                catalogTarget = 0;
                catalogRevision += 1;
                catalogReset = true;
                if (catalogRetry !== null) windowObject.clearTimeout(catalogRetry);
                catalogRetry = null;
            }
            catalogTarget = Math.max(catalogTarget, Number(version || 0));
            if (catalogRequest || catalogRetry !== null || (windowObject.navigator && windowObject.navigator.onLine === false)) return;
            if (!catalogReset && catalog && !catalog.stale && catalog.version >= catalogTarget) return;

            var requested = catalogTarget;
            var revision = catalogRevision;
            var abort = windowObject.AbortController ? new windowObject.AbortController() : null;
            var timeout = abort ? windowObject.setTimeout(function () { abort.abort(); }, 8000) : null;
            var options = {credentials: "same-origin", cache: "no-store", headers: {Accept: "application/json"}};
            if (abort) options.signal = abort.signal;
            catalogRequest = Promise.resolve().then(function () {
                return windowObject.fetch(url, options);
            }).then(function (response) {
                if (response.status === 401 || response.status === 403 || response.redirected) return null;
                if (!response.ok) throw new Error("driver_catalog_unavailable");
                return response.json();
            }).then(function (response) {
                if (!response || shell.isConnected === false || revision !== catalogRevision
                    || text(response.access_id) !== accessId || text(response.auth_generation) !== authGeneration) return;
                if (!isAuthoritativeCatalog(response.catalog)) throw new Error("driver_catalog_invalid");
                if (Number(response.catalog.version) < catalogTarget) {
                    if (catalogTarget === requested) throw new Error("driver_catalog_behind");
                    return;
                }
                installCatalog(response.catalog, catalogReset);
                catalogReset = false;
                catalogFailures = 0;
            }).catch(function () {
                if (shell.isConnected === false || revision !== catalogRevision) return;
                catalogFailures += 1;
                catalogRetry = windowObject.setTimeout(function () {
                    catalogRetry = null;
                    refreshCatalog(catalogTarget);
                }, Math.min(15000, 1000 * Math.pow(2, catalogFailures - 1)));
            }).finally(function () {
                if (timeout !== null) windowObject.clearTimeout(timeout);
                catalogRequest = null;
                if (revision !== catalogRevision || catalogTarget > requested) refreshCatalog(catalogTarget);
            });
        }

        /* Последнее состояние, пришедшее С СЕРВЕРА (не местная проекция): к нему
           возвращается проекция, когда сервер отклонил местный выбор. */
        var lastServerState = normalizeState(options.state || {});

        function installState(serverState) {
            var fresh = normalizeState(serverState);
            lastServerState = fresh;
            var previous = state;
            state = resolveInstalledState(fresh, storageRead(stateKey()));
            persistState(previous);
            renderState();
            return state;
        }

        function setMessage(value, error) {
            if (!message) return;
            message.textContent = text(value);
            message.classList.toggle("is-error", error === true);
        }

        function tileMarkup(item) {
            var button = document.createElement("button");
            button.type = "button";
            button.className = "driver-free-bucket-tile";
            button.dataset.driverFreeBucketOption = "";
            button.dataset.excavatorId = String(item.id);
            button.dataset.excavatorLabel = item.label;
            button.dataset.complexLabel = item.complex_label;
            button.dataset.loadingHorizon = item.loading_horizon;
            button.dataset.loadingPoint = item.loading_point;
            button.dataset.loadingBlock = item.loading_block;
            button.dataset.rockType = item.rock_type;
            button.dataset.dumpPoint = item.dump_point;
            button.dataset.isPrimary = item.is_primary ? "true" : "false";
            // Длина номера — для подгонки кегля по ширине плитки (CSS), длинные подрядные
            // номера вроде «ЭКС-ПОДР-12» не должны переноситься по буквам.
            button.style.setProperty("--fb-len", String(String(item.label || "").length || 5));
            button.innerHTML = '<strong class="driver-free-bucket-tile-number"></strong>'
                + '<span class="driver-free-bucket-tile-routes" data-driver-free-bucket-tile-routes></span>'
                + '<span class="driver-free-bucket-tile-rock" data-driver-free-bucket-tile-rock></span>'
                + '<span class="driver-free-bucket-tile-status" data-driver-free-bucket-tile-status></span>';
            button.querySelector(".driver-free-bucket-tile-number").textContent = item.label;
            button.querySelector("[data-driver-free-bucket-tile-routes]").textContent = item.dump_points
                .map(function (point) { return point.name; }).filter(Boolean).join(" · ");
            button.querySelector("[data-driver-free-bucket-tile-rock]").textContent = item.rock_type;
            button.querySelector("[data-driver-free-bucket-tile-status]").textContent = tileStatusLabel(item, false, state);
            if (item.is_primary || !item.available) {
                button.disabled = true;
                button.setAttribute("aria-disabled", "true");
            }
            return button;
        }

        function renderTiles() {
            if (!grid || !catalog) return;
            var activeElement = document.activeElement;
            var focusedId = activeElement && activeElement.dataset && activeElement.dataset.excavatorId;
            var scrollTop = grid.scrollTop;
            grid.replaceChildren();
            if (!catalog.excavators.length) {
                var empty = document.createElement("p");
                empty.className = "driver-free-bucket-empty";
                empty.dataset.driverFreeBucketEmpty = "";
                empty.textContent = catalog.stale
                    ? "Локальный справочник экскаваторов ещё не загружен."
                    : "Нет активных экскаваторов.";
                grid.appendChild(empty);
            } else {
                catalog.excavators.forEach(function (item) { grid.appendChild(tileMarkup(item)); });
                renderTileStatuses();
            }
            var staleMessage = "Показан сохранённый справочник. Выбор будет проверен сервером.";
            if (catalog.stale && catalog.excavators.length && message && !message.textContent) setMessage(staleMessage, false);
            if (!catalog.stale && message && message.textContent === staleMessage) setMessage("", false);
            grid.scrollTop = scrollTop;
            if (focusedId && positive(focusedId) && sheet && !sheet.hidden) {
                focusWithoutScroll(grid.querySelector('[data-excavator-id="' + positive(focusedId) + '"]'));
            }
        }

        function rememberBaseline() {
            if (!shell || shell.dataset.driverFreeBucketBaselineReady === "true") return;
            ["excavator", "complex", "horizon", "block", "rock"].forEach(function (name) {
                var node = shell.querySelector("[data-driver-context-" + name + "]");
                if (node) shell.dataset["driverFreeBucketBaseline" + name[0].toUpperCase() + name.slice(1)] = node.textContent;
            });
            var dial = shell.querySelector("[data-driver-dial-label]");
            var note = shell.querySelector(".driver-work-note");
            if (dial) shell.dataset.driverFreeBucketBaselineDial = dial.textContent;
            if (note) shell.dataset.driverFreeBucketBaselineNote = note.textContent;
            shell.dataset.driverFreeBucketBaselineReady = "true";
        }

        function setNode(selector, value) {
            var node = shell && shell.querySelector(selector);
            if (node) node.textContent = value;
        }

        function setDialLabel(value) {
            var node = shell && shell.querySelector("[data-driver-dial-label]");
            if (!node) return;
            var label = text(value);
            node.textContent = label;
            node.dataset.driverDialRaw = label;
            delete node.dataset.driverDialFitKey;
            if (typeof windowObject.scheduleDriverDialLabelFit === "function") {
                windowObject.scheduleDriverDialLabelFit(true);
            }
        }

        var mainCardApplied = false;

        function applyMainCard(item) {
            rememberBaseline();
            if (!item) {
                // Возвращать исходные подписи есть смысл только после того, как модуль
                // сам их подменил: иначе каждая отрисовка состояния перетирала подпись
                // круга, которую во время простоя выставляет режим ожидания
                // («ОЖИДАНИЕ ПОГРУЗКИ» превращалось обратно в «НА ЗАГРУЗКУ»).
                if (!mainCardApplied) return;
                mainCardApplied = false;
                setNode("[data-driver-context-excavator]", shell.dataset.driverFreeBucketBaselineExcavator || "—");
                setNode("[data-driver-context-complex]", shell.dataset.driverFreeBucketBaselineComplex || "К-—");
                setNode("[data-driver-context-horizon]", shell.dataset.driverFreeBucketBaselineHorizon || "Горизонт —");
                setNode("[data-driver-context-block]", shell.dataset.driverFreeBucketBaselineBlock || "Блок —");
                setNode("[data-driver-context-rock]", shell.dataset.driverFreeBucketBaselineRock || "—");
                setDialLabel(shell.dataset.driverFreeBucketBaselineDial || "—");
                // Подпись круга во время ожидания принадлежит простою — её не трогаем.
                if (!shell.querySelector(".driver-work-dial-button.is-waiting-operation")) {
                    setNode(".driver-work-note", shell.dataset.driverFreeBucketBaselineNote || "НА ЗАГРУЗКУ");
                }
                return;
            }
            mainCardApplied = true;
            setNode("[data-driver-context-excavator]", item.label);
            setNode("[data-driver-context-complex]", item.complex_label || "К-—");
            setNode("[data-driver-context-horizon]", item.loading_point || ("Горизонт " + (item.loading_horizon || "—")));
            setNode("[data-driver-context-block]", item.loading_point ? "" : ("Блок " + (item.loading_block || "—")));
            setNode("[data-driver-context-rock]", item.rock_type || "—");
            // После погрузки круг показывает точку разгрузки текущего рейса.
            if (state.status === "used" || shell.dataset.driverHasOpenTrip === "true") {
                var tripNote = shell.querySelector(".driver-work-note");
                if (tripNote && tripNote.textContent === "ПОД СВОБОДНЫЙ КОВШ") {
                    tripNote.textContent = "ТОЧКА РАЗГРУЗКИ";
                }
                return;
            }
            setDialLabel(item.label);
            setNode(".driver-work-note", "ПОД СВОБОДНЫЙ КОВШ");
        }

        function renderTileStatuses() {
            var active = state.active && state.selection;
            if (grid) grid.querySelectorAll("[data-driver-free-bucket-option]").forEach(function (tile) {
                var selected = !!active && positive(tile.dataset.excavatorId) === state.selection.id;
                tile.classList.toggle("is-current", selected);
                if (selected) tile.setAttribute("aria-current", "true"); else tile.removeAttribute("aria-current");
                var status = tile.querySelector("[data-driver-free-bucket-tile-status]");
                var item = catalog && catalog.excavators.find(function (candidate) {
                    return candidate.id === positive(tile.dataset.excavatorId);
                });
                if (status) status.textContent = tileStatusLabel(item, selected, state);
            });
        }

        function renderState() {
            if (!shell) return;
            var active = state.active && state.selection;
            shell.dataset.driverFreeBucketActive = active ? "true" : "false";
            if (trigger) {
                trigger.classList.toggle("is-current", !!active);
                trigger.classList.toggle("is-local", !!active && state.sync_mode === "local");
                trigger.setAttribute("aria-haspopup", "dialog");
                trigger.setAttribute("aria-controls", "driver-free-bucket-dialog");
            }
            renderTileStatuses();
            var current = shell.querySelector("[data-driver-free-bucket-current]");
            if (current) current.hidden = !active;
            setNode("[data-driver-free-bucket-current-label]", active ? "Свободный ковш · " + state.selection.label : "");
            var chip = shell.querySelector("[data-driver-free-bucket-chip]");
            if (chip) {
                chip.hidden = !active;
                chip.textContent = active ? "Свободный ковш · " + state.selection.label : "";
                if (active) chip.title = chip.textContent; else chip.removeAttribute("title");
            }
            var sync = shell.querySelector("[data-driver-free-bucket-sync-state]");
            if (sync) {
                sync.textContent = state.sync_mode === "local"
                    ? "Действие сохранено"
                    : state.status === "used" ? "Погружен" : "Свободный ковш активен";
            }
            var remove = shell.querySelector("[data-driver-free-bucket-remove]");
            if (remove) remove.hidden = !active || state.status === "used";
            applyMainCard(active ? state.selection : null);
            if (typeof windowObject.CustomEvent === "function" && typeof windowObject.dispatchEvent === "function") {
                windowObject.dispatchEvent(new windowObject.CustomEvent("driver-free-bucket-state-changed", {
                    detail: {state: clone(state), catalog: clone(catalog)}
                }));
            }
        }

        function focusWithoutScroll(target) {
            if (!target || typeof target.focus !== "function") return;
            try {
                target.focus({ preventScroll: true });
            } catch (error) {
                target.focus();
            }
        }

        function setOpen(open) {
            if (!sheet) return;
            sheet.hidden = !open;
            if (trigger) trigger.setAttribute("aria-expanded", open ? "true" : "false");
            if (open) {
                returnFocus = document.activeElement;
                refreshCatalog(0);
                windowObject.requestAnimationFrame(function () {
                    /* Сначала выбранная плитка: querySelector со списком селекторов вернул бы
                       первую по порядку в разметке (обычно ЭКС-1), а не выбранную. */
                    var focus = sheet.querySelector(".driver-free-bucket-tile.is-current")
                        || sheet.querySelector("[data-driver-free-bucket-option], [data-driver-free-bucket-close]");
                    focusWithoutScroll(focus);
                    /* Экскаваторов может быть много и сетка прокручивается внутри окна:
                       выбранная плитка при открытии должна быть на виду (владелец, 28.09.2026). */
                    if (focus && focus.classList.contains("is-current") && typeof focus.scrollIntoView === "function") {
                        try { focus.scrollIntoView({block: "center", inline: "nearest"}); } catch (error) { focus.scrollIntoView(); }
                    }
                });
            } else if (returnFocus && typeof returnFocus.focus === "function") {
                focusWithoutScroll(returnFocus);
                returnFocus = null;
                if (windowObject.AppRealtime && typeof windowObject.AppRealtime.wake === "function") windowObject.AppRealtime.wake("driver_free_bucket_modal_closed");
            }
        }

        function selectedSpec(item) {
            if (typeof windowObject.createDriverFreeBucketSelectedEvent !== "function") throw new Error("offline_runtime_unavailable");
            return windowObject.createDriverFreeBucketSelectedEvent({
                truckId: positive(truckId),
                excavatorId: item.id,
                catalogVersion: catalog.version,
                catalogGeneratedAt: catalog.generated_at,
                contextSnapshot: displaySnapshot(item)
            });
        }

        function select(item) {
            /* Выбор закрыт, только пока ковш активен (выбран или погружен под
               ним). Погашенный после рейса («used», не активен) нового выбора не
               держит: раньше без сети второй свободный ковш взять было нельзя до
               свежего ответа сервера (матрица без сети C4, 30.09.2026). */
            if (!outbox || !item || item.is_primary || !item.available || state.active) return Promise.reject(new Error("free_bucket_unavailable"));
            var selectionCatalog = catalog;
            setMessage("Сохраняю выбор на телефоне…", false);
            return outbox.enqueue(selectedSpec(item)).then(function (event) {
                state = normalizeState({
                    active: true,
                    acceptance_local_id: event.event_id,
                    status: "requested",
                    can_cancel: true,
                    selection: item,
                    sync_mode: "local",
                    version: selectionCatalog.version,
                    generated_at: text(event.occurred_at) || new Date().toISOString(),
                    catalog_version: selectionCatalog.version,
                    catalog_generated_at: selectionCatalog.generated_at
                });
                storageWrite(stateKey(), state);
                setMessage("", false);
                renderState();
                setOpen(false);
                return event;
            }).catch(function (error) {
                setMessage(error.message === "offline_runtime_unavailable" ? "Локальное хранилище недоступно." : "Выбор не сохранён. Повторите.", true);
                throw error;
            });
        }

        function cancel() {
            if (!outbox || !state.active || state.status === "used") return Promise.resolve(null);
            setMessage("Сохраняю отмену на телефоне…", false);
            return outbox.pending().then(function (events) {
                var request = (events || []).slice().reverse().find(function (event) {
                    return event.event_type === "driver.free_bucket.selected"
                        && event.event_id === state.acceptance_local_id;
                });
                var requestRejected = !!request && ["conflict", "auth_required", "invalid"].indexOf(request.state) >= 0;
                if (requestRejected && !state.acceptance_id) {
                    // Сервер так и не принял выбор — отменять на сервере
                    // нечего. Ставить dependsOn на отклонённое событие давало
                    // dependency_rejected и снова "НУЖНА СВЕРКА" по кругу
                    // (26.09.2026, боевой afb373a5); теперь гасим локально
                    // без сетевого запроса.
                    return null;
                }
                if (typeof windowObject.createDriverFreeBucketCancelledEvent !== "function") throw new Error("offline_runtime_unavailable");
                /* Имя параметра — как у построителя (localAcceptanceId). Раньше
                   здесь было acceptanceLocalId: без серверного номера приёма (то
                   есть всегда без сети) построитель отказывал, и отмена ковша
                   не сохранялась — «Отмена не сохранена» (матрица C4, 30.09.2026). */
                return outbox.enqueue(windowObject.createDriverFreeBucketCancelledEvent({
                    acceptanceId: state.acceptance_id,
                    localAcceptanceId: state.acceptance_local_id,
                    dependsOn: (request && !requestRejected) ? [request.event_id] : []
                }));
            }).then(function (event) {
                var previous = state;
                state = normalizeState({active: false, status: "cancelled", sync_mode: "local"});
                persistState(previous);
                setMessage("", false);
                renderState();
                setOpen(false);
                return event;
            }).catch(function (error) {
                setMessage("Отмена не сохранена. Повторите.", true);
                throw error;
            });
        }

        // Локальный номер погрузки под текущее принятие — чтобы узнать завершение
        // именно этого рейса (см. правило «на один рейс» в project()).
        var bucketLoadLocalId = "";

        function project(events) {
            var projected = normalizeState(state);
            if (projected.sync_mode === "review") {
                // Хранилище/предыдущая установка ещё держит зависшее «на
                // сверке» состояние с ДО этой правки (26.09.2026) — сервер
                // его уже отклонил, ковша нет, гасим сразу же, до разбора
                // новых событий.
                projected = normalizeState({active: false, status: "cancelled", sync_mode: "local"});
            }
            (events || []).slice().sort(function (a, b) { return Number(a.sequence) - Number(b.sequence); }).forEach(function (event) {
                var rejected = ["conflict", "auth_required", "invalid"].indexOf(event.state) >= 0;
                if (event.event_type === "driver.free_bucket.selected" && positive(event.payload && event.payload.truck_id) === positive(truckId)) {
                    if (rejected) {
                        /* Старый отклонённый выбор (другое принятие) не трогает
                           текущий живой ковш. Записи «на сверке» лежат в очереди до
                           суток и идут по порядку раньше новых; когда новые выбор и
                           погрузка подтверждались и уходили из очереди, этот старый
                           отказ откатывал проекцию к серверному состоянию ДО выбора —
                           ковш гас через полсекунды после погрузки, и круг становился
                           синим, как в обычном ручном режиме (боевой Infinix,
                           29.09.2026, v367). */
                        if (projected.active && projected.acceptance_local_id !== event.event_id) return;
                        // Сервер не принял ЭТОТ выбор — местного ковша нет. Раньше
                        // это всё равно оставляло active:true с sync_mode "review"
                        // ("НУЖНА СВЕРКА") — самосвал застревал навсегда, ни выбрать
                        // заново, ни отменить было нельзя (26.09.2026, боевой afb373a5).
                        // Но отказ «уже выбран другой экскаватор»
                        // (free_bucket_target_changed) значит, что у сервера ЕСТЬ живой
                        // ковш — его состояние и есть истина. Гасить в «ковша нет»
                        // прятало принятие #4 (ЭКГ-15) на стенде 28.09.2026: плитка не
                        // светилась, а отменить было нельзя (cancel() требует active).
                        projected = lastServerState.active
                            ? normalizeState(lastServerState)
                            : normalizeState({active: false, status: "cancelled", sync_mode: "local"});
                        return;
                    }
                    var item = itemFromEvent(event, catalog);
                    if (!item) return;
                    projected = normalizeState({
                        active: true,
                        acceptance_local_id: event.event_id,
                        status: "requested",
                        can_cancel: true,
                        selection: item,
                        sync_mode: "local",
                        version: Number(event.payload && event.payload.catalog_version || 0),
                        generated_at: text(event.occurred_at),
                        catalog_version: Number(event.payload && event.payload.catalog_version || 0),
                        catalog_generated_at: text(event.payload && event.payload.catalog_generated_at)
                    });
                }
                if (event.event_type === "driver.free_bucket.cancelled") {
                    var cancelPayload = event.payload || {};
                    var cancelsCurrent = (
                        positive(cancelPayload.free_bucket_acceptance_id) === projected.acceptance_id
                        || (
                            text(cancelPayload.free_bucket_acceptance_local_id)
                            && text(cancelPayload.free_bucket_acceptance_local_id) === projected.acceptance_local_id
                        )
                        || (
                            projected.acceptance_local_id
                            && Array.isArray(event.depends_on)
                            && event.depends_on.indexOf(projected.acceptance_local_id) >= 0
                        )
                    );
                    if (!projected.active || !cancelsCurrent) return;
                    // Намерение водителя отменить — истина, даже если сама
                    // отмена не подтверждена сервером (в т.ч. dependency_rejected
                    // на уже отклонённый выбор — правило 1, замкнутый круг с
                    // "review" больше не создаётся).
                    projected = normalizeState({active: false, status: "cancelled", sync_mode: "local"});
                }
                /* Свободный ковш — на ОДИН рейс (владелец, 28.09.2026). Погрузка под
                   это принятие переводит право в «использовано» (отменять больше
                   нечего), а завершение этого рейса — разгрузка удержанием или
                   завершение ручного рейса с круга — гасит режим сразу, на телефоне,
                   не дожидаясь сервера: круг, барабан и кнопка ковша возвращаются к
                   основному назначению. Рейс узнаётся по локальному номеру погрузки
                   (ручной рейс) либо по факту: право уже «использовано» (сервер или
                   местная погрузка), а у самосвала один открытый рейс — его разгрузка
                   и есть разгрузка ковша. Отклонённые события не считаются. */
                if (rejected || !projected.active) return;
                if (event.event_type === "driver.trip.loaded") {
                    var loadPayload = event.payload || {};
                    var loadsThisBucket = (
                        (positive(loadPayload.free_bucket_acceptance_id) && positive(loadPayload.free_bucket_acceptance_id) === projected.acceptance_id)
                        || (text(loadPayload.free_bucket_acceptance_local_id) && text(loadPayload.free_bucket_acceptance_local_id) === projected.acceptance_local_id)
                    );
                    if (!loadsThisBucket) return;
                    bucketLoadLocalId = text(event.local_trip_id);
                    projected = normalizeState(Object.assign({}, projected, {status: "used", can_cancel: false, sync_mode: "local"}));
                    return;
                }
                if (event.event_type === "driver.trip.manual_completed" || event.event_type === "driver.trip.unloaded") {
                    var completesBucketTrip = (
                        (bucketLoadLocalId && text(event.local_trip_id) === bucketLoadLocalId)
                        || projected.status === "used"
                    );
                    if (!completesBucketTrip) return;
                    bucketLoadLocalId = "";
                    projected = normalizeState({active: false, status: "used", sync_mode: "local"});
                }
            });
            var previous = state;
            state = projected;
            persistState(previous);
            renderState();
            return clone(state);
        }

        function bind() {
            if (!shell || !sheet || !trigger) return false;
            rememberBaseline();
            trigger.setAttribute("aria-expanded", "false");
            trigger.addEventListener("click", function (event) { event.stopPropagation(); setOpen(true); });
            sheet.querySelectorAll("[data-driver-free-bucket-close]").forEach(function (button) {
                button.addEventListener("click", function () { setOpen(false); });
            });
            sheet.addEventListener("click", function (event) {
                if (event.target === sheet) return setOpen(false);
                var tile = event.target.closest && event.target.closest("[data-driver-free-bucket-option]");
                if (tile) {
                    var item = catalog.excavators.find(function (candidate) { return candidate.id === positive(tile.dataset.excavatorId); });
                    if (item) select(item).catch(function () {});
                    return;
                }
                if (event.target.closest && event.target.closest("[data-driver-free-bucket-remove]")) cancel().catch(function () {});
            });
            sheet.addEventListener("keydown", function (event) {
                if (event.key === "Escape") { event.preventDefault(); setOpen(false); }
            });
            installCatalog(options.catalog);
            installState(options.state);
            return true;
        }

        return {
            bind: bind,
            installCatalog: installCatalog,
            refreshCatalog: refreshCatalog,
            installState: installState,
            project: project,
            select: select,
            cancel: cancel,
            state: function () { return clone(state); },
            workDumpPoints: function () {
                var selection = state.active && state.selection;
                if (!selection) return null;
                var shellHasTrip = shell && shell.dataset.driverHasOpenTrip === "true";
                if (state.status === "used" || shellHasTrip) return clone(selection.dump_points);
                var item = catalog && catalog.complete && catalog.excavators.find(function (candidate) {
                    return candidate.id === selection.id;
                });
                var selectedVersion = Date.parse(selection.placement_updated_at) || 0;
                var catalogVersion = item && (Date.parse(item.placement_updated_at) || 0);
                if (item && item.dump_points.length && catalogVersion >= selectedVersion) {
                    return clone(item.dump_points);
                }
                return clone(selection.dump_points);
            },
            catalog: function () { return clone(catalog); },
            ownsShell: function (candidate) { return shell === candidate; }
        };
    }

    function tileStatusLabel(item, selected) {
        if (selected) return "Выбран";
        // Экскаватор основного закрепления: плитка выключена и подписана (владелец, 28.09.2026).
        if (item && item.is_primary) return "Основной";
        if (item && item.available === false) return "Недоступно";
        if (item && item.loading_point) return item.loading_point;
        return item && item.available && !item.loading_block ? "Блок не указан" : "";
    }

    function usableBrowserShell(documentObject, candidate) {
        if (!documentObject || !candidate || candidate.dataset.driverFreeBucketEnabled !== "true") return false;
        if (candidate.isConnected === false) return false;
        return candidate === documentObject.querySelector("[data-driver-shell]");
    }

    function bindBrowser(options) {
        options = options || {};
        var document = root.document;
        var shell = options.shell || document.querySelector("[data-driver-shell]");
        if (!usableBrowserShell(document, shell)) {
            currentController = null;
            if (!shell || shell === document.querySelector("[data-driver-shell]")) pendingFragment = null;
            return null;
        }
        var fragment = pendingFragment;
        pendingFragment = null;
        currentController = createDriverFreeBucketController({
            window: root,
            document: document,
            storage: root.localStorage,
            shell: shell,
            outbox: options.outbox || root.driverOfflineOutbox,
            catalog: fragment && fragment.catalog || readJsonScript(document, "driver-free-bucket-catalog-data"),
            state: fragment && fragment.state || readJsonScript(document, "driver-free-bucket-state-data")
        });
        currentController.bind();
        return currentController;
    }

    root.DriverFreeBucket = {
        bind: bindBrowser,
        receiveFragment: function (catalog, state) {
            pendingFragment = {catalog: catalog, state: state};
            if (currentController && isAuthoritativeCatalog(catalog)) currentController.installCatalog(catalog);
        },
        refreshCatalog: function (version, reset) {
            if (currentController) currentController.refreshCatalog(version, reset);
        },
        renderProjection: function (shell, events) {
            var activeShell = root.document.querySelector("[data-driver-shell]");
            var requestedShell = shell || activeShell;
            if (!usableBrowserShell(root.document, requestedShell)) {
                currentController = null;
                if (!requestedShell || requestedShell === activeShell) pendingFragment = null;
                return null;
            }
            if (!currentController || !currentController.ownsShell(requestedShell)) {
                currentController = bindBrowser({shell: requestedShell, outbox: root.driverOfflineOutbox});
            }
            return currentController ? currentController.project(events || []) : null;
        },
        currentState: function () {
            return currentController ? currentController.state() : null;
        },
        currentWorkDumpPoints: function () {
            return currentController ? currentController.workDumpPoints() : null;
        },
        currentCatalog: function () {
            return currentController ? currentController.catalog() : null;
        }
    };

    if (typeof module !== "undefined" && module.exports) {
        module.exports = {
            createDriverFreeBucketController: createDriverFreeBucketController,
            normalizeCatalog: normalizeCatalog,
            isAuthoritativeCatalog: isAuthoritativeCatalog,
            catalogIsStale: catalogIsStale,
            normalizeState: normalizeState,
            tileStatusLabel: tileStatusLabel,
            displaySnapshot: displaySnapshot,
            stateIsNewer: stateIsNewer,
            resolveInstalledState: resolveInstalledState
        };
    }
})(typeof window !== "undefined" ? window : globalThis);
