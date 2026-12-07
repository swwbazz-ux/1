(function (root) {
    "use strict";

    var DB_NAME = "copper-field-actions-v1";
    var DB_VERSION = 1;
    var STORE_NAME = "events";
    var LEGACY_PREFIX = "excavator-field-outbox-v1:";
    var RETRY_BASE_MS = 2000;
    // Карьер: связь бывает нестабильна без браузерного online/offline события
    // (сервер временно не отвечает, а не пропадает интерфейс) — окно старого
    // отказа 60 с держало «куда ехать» у водителя слишком долго. 80 машин с
    // повтором раз в 8 с — для сервера не нагрузка.
    var RETRY_MAX_MS = 8000;
    var DEFAULT_BATCH_SIZE = 25;

    function clone(value) {
        return JSON.parse(JSON.stringify(value));
    }

    function compareEvents(left, right) {
        return Number(left.sequence || 0) - Number(right.sequence || 0)
            || String(left.event_id || "").localeCompare(String(right.event_id || ""));
    }

    /* Метка этой загрузки страницы и монотонные часы. По ним видно, ушло ли
       событие сразу после создания или пролежало в очереди. Date.now() для
       этого не годится: именно его и переставляют вручную, а performance.now()
       к часам не привязан и назад не идёт. Метка страницы обязательна: после
       перезагрузки отсчёт performance.now() начинается заново, и без неё
       пролежавшее событие выглядело бы только что созданным. */
    var PAGE_SESSION = "page-" + Math.random().toString(36).slice(2) + "-" + Date.now().toString(36);
    var SENT_LIVE_WINDOW_MS = 10000;

    function monotonicNow() {
        var clock = root && root.performance;
        return (clock && typeof clock.now === "function") ? clock.now() : NaN;
    }

    function eventWasSentLive(event) {
        return event.created_session === PAGE_SESSION
            && isFinite(Number(event.created_mono))
            && (monotonicNow() - Number(event.created_mono)) < SENT_LIVE_WINDOW_MS;
    }

    function wireEvent(event) {
        var value = clone(event);
        delete value.sync_state;
        delete value.attempt_count;
        delete value.next_retry_at;
        delete value.last_error;
        delete value.last_error_code;
        delete value.created_session;
        delete value.created_mono;
        delete value.transport_result;
        delete value.shift_close_confirmation;
        delete value.reconcile_excavator_opening;
        return value;
    }

    function outgoingEvent(event) {
        /* Событие, ушедшее сразу после нажатия, сервер применяет по времени
           своей расписки: телефон не мог быть офлайн эти секунды, значит его
           час просто неверен, а не действие давнее. Флаг живёт на верхнем
           уровне, а не в payload: payload входит в отпечаток события, а при
           повторе очереди флаг обязан смениться — иначе сервер сочтёт повтор
           другим событием, и действие машиниста потеряется. */
        var value = wireEvent(event);
        if (eventWasSentLive(event)) value.sent_live = true;
        if (event.shift_close_confirmation) value.shift_close_confirmation = event.shift_close_confirmation;
        if (event.reconcile_excavator_opening === true) value.reconcile_excavator_opening = true;
        return value;
    }

    function canonicalValue(value) {
        if (Array.isArray(value)) return value.map(canonicalValue);
        if (value && typeof value === "object") {
            return Object.keys(value).sort().reduce(function (result, key) {
                if (typeof value[key] !== "undefined") result[key] = canonicalValue(value[key]);
                return result;
            }, {});
        }
        return value;
    }

    function sameWireEvent(left, right) {
        return JSON.stringify(canonicalValue(wireEvent(left))) ===
            JSON.stringify(canonicalValue(wireEvent(right)));
    }

    function recoverableDeviceClockConflict(event) {
        if (!event || event.sync_state !== "conflict") return false;
        return event.last_error_code === "device_clock_ahead"
            || /(часы|время) устройства.*опережа(ют|ет) сервер/i.test(String(event.last_error || ""));
    }

    function recoverableDependencyConflict(event) {
        if (!event || event.sync_state !== "conflict") return false;
        return event.last_error_code === "dependency_rejected"
            || /предыдущее (событие|связанное действие).*требует сверки/i.test(String(event.last_error || ""));
    }

    function recoverableRemovedRefusal(event) {
        if (!event || event.sync_state !== "conflict") return false;
        return event.event_type === "excavator.trip.loaded"
            && event.last_error_code === "post_unload_cooldown";
    }

    function confirmedOpeningReconciliation(confirmation) {
        var result = confirmation && confirmation.result;
        return Boolean(confirmation && confirmation.event
            && confirmation.event.event_type === "excavator.shift.opened"
            && result && (result.status === "accepted" || result.status === "deduplicated")
            && result.server_ids && result.server_ids.shift_id && result.server_ids.equipment_id
            && result.conflict_recovery && result.conflict_recovery.reason === "excavator_opening_reconciled");
    }

    function resumeReconciledOpeningDependents(events, confirmations) {
        var equipmentByOpening = new Map(confirmations.filter(confirmedOpeningReconciliation).map(function (item) {
            return [item.event.event_id, Number(item.result.server_ids.equipment_id)];
        }));
        if (!equipmentByOpening.size) return [];
        var queued = new Map(events.map(function (event) { return [event.event_id, event]; }));
        return events.slice().sort(compareEvents).filter(function (event) {
            var openingId = event.local_shift_id || (event.payload || {}).local_shift_id;
            if (!recoverableDependencyConflict(event) || !equipmentByOpening.has(openingId)
                || equipmentByOpening.get(openingId) !== Number(event.equipment_id)) return false;
            if ((event.depends_on || []).some(function (id) {
                var predecessor = queued.get(id);
                return predecessor && ["conflict", "invalid", "auth_required"].indexOf(predecessor.sync_state) >= 0;
            })) return false;
            event.sync_state = "pending";
            event.next_retry_at = 0;
            event.last_error_code = "";
            event.last_error = "";
            return true;
        });
    }

    function confirmedRemovedRefusalRecovery(confirmation) {
        var result = confirmation && confirmation.result;
        if (!result || (result.status !== "accepted" && result.status !== "deduplicated")) return false;
        var direct = result.conflict_recovery;
        var dependent = result.dependency_recovery;
        return Boolean(
            direct && direct.reason === "removed_refusal"
            || dependent && dependent.reason === "removed_refusal_chain"
        );
    }

    /* 409 inactive_role от ActiveRoleSessionMiddleware (users/middleware.py:197-251):
       роль переведена в просмотр, и POST /offline-events/sync/ отклонён до view —
       в теле только {ok:false, code, error}, без results. Это не сеть: повтор
       каждые 2-8 с ничего не изменит, а события при этом навсегда оставались
       «Ожидает отправки» и никогда не попадали в «Нужна сверка».
       Отправитель экрана отдаёт только текст отказа, поэтому распознаём и текст
       middleware; структурированный код (code/role_active) имеет приоритет. */
    var INACTIVE_ROLE_MARKER = /inactive_role|роль\s+неактивна/i;
    var INACTIVE_ROLE_MESSAGE = "Роль неактивна — доступен только просмотр";
    function inactiveRoleRefusal(error) {
        if (!error) return false;
        if (String(error.code || "") === "inactive_role") return true;
        if (error.role_active === false || error.roleActive === false) return true;
        return INACTIVE_ROLE_MARKER.test(String(error.message || error || ""));
    }

    function createLocalStorageAdapter(storage, queueKey, pendingKey) {
        var key = LEGACY_PREFIX + queueKey;
        var sequenceKey = key + ":sequence";
        var confirmedKey = key + ":confirmed";
        if (pendingKey) key = pendingKey;
        function read() {
            var parsed = JSON.parse(storage.getItem(key) || "[]");
            if (!Array.isArray(parsed)) throw new Error("Повреждена локальная очередь погрузок.");
            return parsed.sort(compareEvents);
        }
        function readConfirmed() {
            var parsed = JSON.parse(storage.getItem(confirmedKey) || "[]");
            if (!Array.isArray(parsed)) throw new Error("Повреждён журнал подтверждённых действий.");
            return parsed.sort(function (left, right) {
                return compareEvents(left.event || {}, right.event || {});
            });
        }
        return {
            kind: "localStorage",
            list: function () { return Promise.resolve(read()); },
            put: function (event) {
                var events = read();
                var index = events.findIndex(function (item) { return item.event_id === event.event_id; });
                if (index >= 0) events[index] = clone(event); else events.push(clone(event));
                storage.setItem(key, JSON.stringify(events.sort(compareEvents)));
                return Promise.resolve(clone(event));
            },
            remove: function (eventId) {
                storage.setItem(key, JSON.stringify(read().filter(function (item) {
                    return item.event_id !== eventId;
                })));
                return Promise.resolve();
            },
            confirmed: function () { return Promise.resolve(readConfirmed().map(clone)); },
            getConfirmed: function (eventId) {
                var record = readConfirmed().find(function (item) {
                    return item.event && item.event.event_id === eventId;
                });
                return Promise.resolve(record ? clone(record) : null);
            },
            confirm: function (event, result) {
                var records = readConfirmed().filter(function (item) {
                    return !item.event || item.event.event_id !== event.event_id;
                });
                records.push({event: clone(event), result: clone(result || {}), confirmed_at: new Date().toISOString()});
                storage.setItem(confirmedKey, JSON.stringify(records.sort(function (left, right) {
                    return compareEvents(left.event || {}, right.event || {});
                }).slice(-200)));
                storage.setItem(key, JSON.stringify(read().filter(function (item) {
                    return item.event_id !== event.event_id;
                })));
                return Promise.resolve();
            },
            replace: function (events) {
                storage.setItem(key, JSON.stringify(events.slice().sort(compareEvents)));
                return Promise.resolve();
            },
            nextSequence: function (minimum) {
                var current = Number(storage.getItem(sequenceKey) || 0);
                var next = Math.max(current, Number(minimum || 0)) + 1;
                storage.setItem(sequenceKey, String(next));
                return Promise.resolve(next);
            }
        };
    }

    function openIndexedDb(indexedDB) {
        return new Promise(function (resolve, reject) {
            var request;
            try { request = indexedDB.open(DB_NAME, DB_VERSION); } catch (error) { reject(error); return; }
            request.onupgradeneeded = function () {
                var db = request.result;
                if (!db.objectStoreNames.contains(STORE_NAME)) {
                    var store = db.createObjectStore(STORE_NAME, {keyPath: "storage_id"});
                    store.createIndex("queue_key", "queue_key", {unique: false});
                }
            };
            request.onsuccess = function () { resolve(request.result); };
            request.onerror = function () { reject(request.error || new Error("IndexedDB недоступна.")); };
        });
    }

    function idbRequest(request) {
        return new Promise(function (resolve, reject) {
            request.onsuccess = function () { resolve(request.result); };
            request.onerror = function () { reject(request.error || new Error("Ошибка локального хранилища.")); };
        });
    }

    function createIndexedDbAdapter(indexedDB, queueKey) {
        var dbPromise = openIndexedDb(indexedDB);
        var sequenceStorageId = queueKey + ":__sequence__";
        var confirmationQueueKey = queueKey + ":confirmations";
        function confirmationStorageId(eventId) {
            return queueKey + ":__confirmed__:" + eventId;
        }
        function transaction(mode, operation) {
            return dbPromise.then(function (db) {
                return new Promise(function (resolve, reject) {
                    var tx;
                    try { tx = db.transaction(STORE_NAME, mode); } catch (error) { reject(error); return; }
                    var result;
                    try { result = operation(tx.objectStore(STORE_NAME)); } catch (error) { reject(error); return; }
                    tx.oncomplete = function () { resolve(result); };
                    tx.onerror = function () { reject(tx.error || new Error("Ошибка локального хранилища.")); };
                    tx.onabort = function () { reject(tx.error || new Error("Запись в локальное хранилище отменена.")); };
                });
            });
        }
        return {
            kind: "indexedDB",
            list: function () {
                return dbPromise.then(function (db) {
                    var tx = db.transaction(STORE_NAME, "readonly");
                    var index = tx.objectStore(STORE_NAME).index("queue_key");
                    return idbRequest(index.getAll(queueKey)).then(function (rows) {
                        return rows.map(function (row) {
                            var event = clone(row.event);
                            return event;
                        }).sort(compareEvents);
                    });
                });
            },
            put: function (event) {
                var record = {storage_id: queueKey + ":" + event.event_id, queue_key: queueKey, event: clone(event)};
                return transaction("readwrite", function (store) { store.put(record); return clone(event); });
            },
            remove: function (eventId) {
                return transaction("readwrite", function (store) { store.delete(queueKey + ":" + eventId); });
            },
            confirmed: function () {
                return dbPromise.then(function (db) {
                    var tx = db.transaction(STORE_NAME, "readonly");
                    var index = tx.objectStore(STORE_NAME).index("queue_key");
                    return idbRequest(index.getAll(confirmationQueueKey)).then(function (rows) {
                        return rows.map(function (row) { return clone(row.confirmation); }).sort(function (left, right) {
                            return compareEvents(left.event || {}, right.event || {});
                        });
                    });
                });
            },
            getConfirmed: function (eventId) {
                return dbPromise.then(function (db) {
                    var tx = db.transaction(STORE_NAME, "readonly");
                    return idbRequest(tx.objectStore(STORE_NAME).get(confirmationStorageId(eventId))).then(function (row) {
                        return row ? clone(row.confirmation) : null;
                    });
                });
            },
            confirm: function (event, result) {
                return transaction("readwrite", function (store) {
                    store.put({
                        storage_id: confirmationStorageId(event.event_id),
                        queue_key: confirmationQueueKey,
                        confirmation: {
                            event: clone(event),
                            result: clone(result || {}),
                            confirmed_at: new Date().toISOString()
                        }
                    });
                    store.delete(queueKey + ":" + event.event_id);
                });
            },
            replace: function (events) {
                return dbPromise.then(function (db) {
                    return new Promise(function (resolve, reject) {
                        var tx = db.transaction(STORE_NAME, "readwrite");
                        var store = tx.objectStore(STORE_NAME);
                        var index = store.index("queue_key");
                        var cursor = index.openCursor(queueKey);
                        cursor.onsuccess = function () {
                            var current = cursor.result;
                            if (current) { current.delete(); current.continue(); return; }
                            events.forEach(function (event) {
                                store.put({
                                    storage_id: queueKey + ":" + event.event_id,
                                    queue_key: queueKey,
                                    event: clone(event)
                                });
                            });
                        };
                        cursor.onerror = function () { reject(cursor.error); };
                        tx.oncomplete = function () { resolve(); };
                        tx.onerror = function () { reject(tx.error); };
                        tx.onabort = function () { reject(tx.error); };
                    });
                });
            },
            nextSequence: function (minimum) {
                return dbPromise.then(function (db) {
                    return new Promise(function (resolve, reject) {
                        var tx = db.transaction(STORE_NAME, "readwrite");
                        var store = tx.objectStore(STORE_NAME);
                        var next = null;
                        var request = store.get(sequenceStorageId);
                        request.onsuccess = function () {
                            var current = request.result ? Number(request.result.sequence || 0) : 0;
                            next = Math.max(current, Number(minimum || 0)) + 1;
                            store.put({
                                storage_id: sequenceStorageId,
                                queue_key: queueKey + ":metadata",
                                sequence: next
                            });
                        };
                        request.onerror = function () { reject(request.error || new Error("Не удалось прочитать порядок действий.")); };
                        tx.oncomplete = function () { resolve(next); };
                        tx.onerror = function () { reject(tx.error || new Error("Не удалось сохранить порядок действий.")); };
                        tx.onabort = function () { reject(tx.error || new Error("Сохранение порядка действий отменено.")); };
                    });
                });
            }
        };
    }

    function createOutbox(options) {
        options = options || {};
        var queueKey = String(options.queueKey || options.accessId || "anonymous");
        var storage = options.localStorage;
        var legacyKey = LEGACY_PREFIX + queueKey;
        // v285 replaces its entire IndexedDB queue from legacyKey. Never expose a partial mirror there.
        var reserveKey = "excavator-field-journal-v2:" + queueKey;
        var legacy = createLocalStorageAdapter(storage, queueKey);
        var fallback = createLocalStorageAdapter(storage, queueKey, reserveKey);
        async function importLegacy(target, current) {
            var raw = storage.getItem(legacyKey);
            if (raw === null) return;
            var ids = new Set(current.map(function (e) { return e.event_id; }));
            for (var saved of await legacy.list()) {
                if (ids.has(saved.event_id) || await target.getConfirmed(saved.event_id)) continue;
                await target.put(saved);
                ids.add(saved.event_id);
                current.push(saved);
            }
            // Retire the old key only after every import committed.
            if (storage.getItem(legacyKey) !== raw) throw new Error("Очередь изменилась. Откройте приложение повторно.");
            storage.removeItem(legacyKey);
        }
        async function localOnly() {
            if (!options.indexedDB && (!storage || storage.getItem(reserveKey) === null)) return legacy;
            await importLegacy(fallback, await fallback.list());
            return fallback;
        }
        var adapterPromise;
        var running = null;
        var resumingInactiveRole = null;
        var retryTimer = null;
        var storageError = null;
        var batchSize = Math.max(1, Number(options.batchSize || DEFAULT_BATCH_SIZE));

        if (options.indexedDB) {
            var indexed = createIndexedDbAdapter(options.indexedDB, queueKey);
            adapterPromise = indexed.list().then(async function (current) {
                if (!storage) return indexed;
                await importLegacy(indexed, current);
                // A temporary IndexedDB outage can leave the receipt in localStorage.
                var confirmed = new Map((await fallback.confirmed()).map(c => [c.event.event_id, c]));
                for (var pending of current.slice()) {
                    var receipt = confirmed.get(pending.event_id);
                    if (receipt && sameWireEvent(pending, receipt.event)) {
                        await indexed.confirm(pending, receipt.result);
                        current.splice(current.indexOf(pending), 1);
                    }
                }
                function backup(event) {
                    var saved = clone(event);
                    // Recovery must request a fresh close challenge, never copy its token.
                    delete saved.transport_result;
                    delete saved.shift_close_confirmation;
                    return fallback.put(saved);
                }
                // Keep an independent copy until acknowledged, even when IndexedDB opens.
                var ids = new Set(current.map(function (event) { return event.event_id; }));
                for (var saved of await fallback.list()) {
                    if (ids.has(saved.event_id)) continue;
                    var localReceipt = confirmed.get(saved.event_id);
                    if (localReceipt && sameWireEvent(saved, localReceipt.event) && !await indexed.getConfirmed(saved.event_id)) {
                        await indexed.confirm(saved, localReceipt.result);
                    }
                    if (await indexed.getConfirmed(saved.event_id)) await fallback.remove(saved.event_id);
                    else await indexed.put(saved);
                }
                // A full journal must not strand events already durable before the upgrade.
                var unmirrored = new Set();
                for (var item of current) {
                    try { await backup(item); }
                    catch (error) {
                        if (error.name !== "QuotaExceededError") throw error;
                        unmirrored.add(item.event_id);
                    }
                }
                return Object.assign({}, indexed, {
                    put: async function (event) {
                        var previous = (await fallback.list()).find(function (e) { return e.event_id === event.event_id; });
                        try { await backup(event); }
                        catch (error) {
                            if (error.name !== "QuotaExceededError" || previous || !unmirrored.has(event.event_id)) throw error;
                            return indexed.put(event);
                        }
                        unmirrored.delete(event.event_id);
                        try { return await indexed.put(event); }
                        catch (error) {
                            if (previous) await fallback.put(previous);
                            else await fallback.remove(event.event_id);
                            throw error;
                        }
                    },
                    remove: async function (id) {
                        if ((await fallback.list()).some(e => e.event_id === id)) await fallback.remove(id);
                        unmirrored.delete(id);
                        return indexed.remove(id);
                    },
                    confirm: async function (event, result) {
                        await indexed.confirm(event, result);
                        if ((await fallback.list()).some(e => e.event_id === event.event_id)) await fallback.remove(event.event_id);
                        unmirrored.delete(event.event_id);
                    }
                });
            }, localOnly);
        } else adapterPromise = localOnly();

        function notify(events, extra) {
            if (typeof options.onChange !== "function") return;
            var summary = {
                total: events.length,
                pending: events.filter(function (event) { return event.sync_state === "pending" || event.sync_state === "syncing"; }).length,
                syncing: events.filter(function (event) { return event.sync_state === "syncing"; }).length,
                attention: events.filter(function (event) { return ["conflict", "invalid", "auth_required"].indexOf(event.sync_state) >= 0; }).length,
                storage_failed: !!storageError,
                storage_error: storageError ? String(storageError.message || storageError) : ""
            };
            options.onChange(summary, events.map(clone), extra || {});
        }

        function list() {
            return adapterPromise.then(function (adapter) { return adapter.list(); });
        }

        function allocateSequence(minimum) {
            return list().then(function (events) {
                var durableMaximum = events.reduce(function (maximum, event) {
                    return Math.max(maximum, Number(event.sequence || 0));
                }, Number(minimum || 0));
                return adapterPromise.then(function (adapter) {
                    return adapter.nextSequence(durableMaximum);
                });
            });
        }

        function persist(event) {
            return adapterPromise.then(function (adapter) { return adapter.put(event); }).catch(function (error) {
                if (error && error.name === "QuotaExceededError") {
                    error = new Error("Не удалось записать действие на телефоне. Недостаточно места. Не очищайте данные приложения.");
                }
                storageError = error;
                return list().catch(function () { return []; }).then(function (events) {
                    notify(events, {reason: "storage_error"});
                    throw error;
                });
            });
        }

        function remove(eventId) {
            return adapterPromise.then(function (adapter) { return adapter.remove(eventId); });
        }

        function confirmations() {
            return adapterPromise.then(function (adapter) { return adapter.confirmed(); });
        }

        function getConfirmed(eventId) {
            return adapterPromise.then(function (adapter) { return adapter.getConfirmed(eventId); });
        }

        function confirm(event, result) {
            return adapterPromise.then(function (adapter) { return adapter.confirm(event, result); });
        }

        function queue(event, queueOptions) {
            return list().then(function (events) {
                var existing = events.find(function (item) { return item.event_id === event.event_id; });
                if (existing) {
                    if (!sameWireEvent(existing, event)) {
                        throw new Error("Идентификатор события уже занят другим действием.");
                    }
                    return clone(existing);
                }
                return getConfirmed(event.event_id).then(function (acknowledged) {
                    if (acknowledged) {
                        if (!sameWireEvent(acknowledged.event, event)) {
                            throw new Error("Идентификатор события уже занят другим действием.");
                        }
                        return Object.assign(clone(acknowledged.event), {
                            sync_state: "confirmed",
                            server_result: clone(acknowledged.result || {})
                        });
                    }
                var stored = Object.assign({}, clone(event), {
                    sync_state: "pending",
                    attempt_count: Number(event.attempt_count || 0),
                    next_retry_at: Number(event.next_retry_at || 0),
                    last_error: String(event.last_error || ""),
                    created_session: queueOptions && queueOptions.preserveOccurredAt ? "" : PAGE_SESSION,
                    created_mono: monotonicNow()
                });
                return persist(stored).then(function () {
                    storageError = null;
                    return list().then(function (next) { notify(next, {reason: "queued", event: clone(stored)}); return clone(stored); });
                });
                });
            });
        }

        function updateEvent(eventId, patch) {
            return list().then(function (events) {
                var event = events.find(function (item) { return item.event_id === eventId; });
                if (!event) return null;
                return persist(Object.assign({}, event, patch)).then(function (updated) { return updated; });
            });
        }

        function retryDelay(attemptCount) {
            return Math.min(RETRY_MAX_MS, RETRY_BASE_MS * Math.pow(2, Math.max(0, Number(attemptCount || 1) - 1)));
        }

        function scheduleRetry(events) {
            if (retryTimer) { root.clearTimeout(retryTimer); retryTimer = null; }
            if (documentHidden() || (root.navigator && root.navigator.onLine === false)) return;
            var now = Date.now();
            var plan = deliveryPlan(events, now);
            var due = plan.batch.length ? now : plan.nextRetryAt;
            if (!due) return;
            retryTimer = root.setTimeout(function () { retryTimer = null; flush(); }, Math.max(250, due - now));
            if (retryTimer && typeof retryTimer.unref === "function") retryTimer.unref();
        }

        function documentHidden() {
            return !!(root.document && root.document.hidden);
        }

        function markRetry(event, errorText) {
            var attempts = Number(event.attempt_count || 0) + 1;
            return updateEvent(event.event_id, {
                sync_state: "pending",
                attempt_count: attempts,
                next_retry_at: Date.now() + retryDelay(attempts),
                last_error: String(errorText || "Сервер временно недоступен")
            });
        }

        /* Неактивная роль — состояние допуска, а не отказ события: записи не
           удаляем и не повторяем по таймеру. auth_required — существующий
           терминальный статус очереди: он уходит из «Ожидает отправки» в
           «Нужна сверка» и возобновляется при загрузке экрана с рабочей ролью
           или когда сервер подтвердил тот же действующий доступ на открытом
           экране (resumeInactiveRole). */
        function parkInactiveRole(events) {
            var chain = Promise.resolve();
            events.forEach(function (event) {
                chain = chain.then(function () {
                    return updateEvent(event.event_id, {
                        sync_state: "auth_required",
                        last_error_code: "inactive_role",
                        last_error: INACTIVE_ROLE_MESSAGE,
                        next_retry_at: 0
                    }).then(function () {
                        if (typeof options.onAttention === "function") {
                            options.onAttention(clone(event), {
                                event_id: event.event_id,
                                status: "auth_required",
                                code: "inactive_role",
                                message: INACTIVE_ROLE_MESSAGE
                            });
                        }
                    });
                });
            });
            return chain;
        }

        function requiresLocalShiftSupport(event) {
            return event.event_type === "excavator.shift.opened" || event.event_type === "excavator.work_context.changed";
        }

        function unsupportedLocalShift(event, status, code) {
            return requiresLocalShiftSupport(event) && status === "invalid" && code === "unsupported_event_type";
        }

        function deliveryPlan(events, now) {
            var blocked = Object.create(null);
            var batch = [];
            var deferred = false;
            var nextRetryAt = 0;
            events.forEach(function (event) {
                if (["conflict", "invalid", "auth_required"].indexOf(event.sync_state) >= 0) blocked[event.event_id] = true;
            });
            var ordered = events.slice().sort(compareEvents);
            for (var index = 0; index < ordered.length; index += 1) {
                var event = ordered[index];
                if (event.sync_state !== "pending") continue;
                var closing = event.event_type === "excavator.shift.closed";
                var retryAt = Number(event.next_retry_at || 0);
                var dependencyBlocked = (event.depends_on || []).some(function (dependency) { return blocked[dependency]; });
                if (retryAt > now || dependencyBlocked) {
                    if (!dependencyBlocked && (!nextRetryAt || retryAt < nextRetryAt)) nextRetryAt = retryAt;
                    blocked[event.event_id] = true;
                    deferred = true;
                    if (closing || requiresLocalShiftSupport(event)) break;
                    continue;
                }
                // Closing has an implicit dependency on the earlier work in the shift.
                if (closing && (batch.length || deferred)) break;
                batch.push(event);
                // A rolled-back server must acknowledge the new type before any later action.
                if (batch.length >= batchSize || closing || requiresLocalShiftSupport(event)) break;
            }
            return {batch: batch, nextRetryAt: nextRetryAt};
        }

        function markTerminalDependencyConflicts(events) {
            var rejected = Object.create(null);
            events.forEach(function (event) {
                if ((event.sync_state === "conflict" || event.sync_state === "invalid") &&
                    event.last_error_code !== "confirmation_required") {
                    rejected[event.event_id] = true;
                }
            });
            var affected = [];
            var ordered = events.slice().sort(compareEvents);
            var changed = true;
            while (changed) {
                changed = false;
                ordered.forEach(function (event) {
                    if (
                        event.sync_state === "pending"
                        && !rejected[event.event_id]
                        && (event.depends_on || []).some(function (dependency) { return rejected[dependency]; })
                    ) {
                        rejected[event.event_id] = true;
                        affected.push(event);
                        changed = true;
                    }
                });
            }
            var chain = Promise.resolve();
            affected.forEach(function (event) {
                chain = chain.then(function () {
                    var message = "Предыдущее связанное действие требует сверки.";
                    return updateEvent(event.event_id, {
                        sync_state: "conflict",
                        next_retry_at: 0,
                        last_error_code: "dependency_rejected",
                        last_error: message
                    }).then(function () {
                        if (typeof options.onAttention === "function") {
                            return options.onAttention(clone(event), {
                                event_id: event.event_id,
                                status: "conflict",
                                code: "dependency_rejected",
                                message: message
                            });
                        }
                    });
                });
            });
            return chain.then(list);
        }

        function applyResults(sent, payload) {
            var byId = Object.create(null);
            ((payload && payload.results) || []).forEach(function (result) { byId[String(result.event_id || "")] = result; });
            var chain = Promise.resolve();
            sent.forEach(function (event) {
                chain = chain.then(function () {
                    var result = byId[event.event_id];
                    if (!result) return markRetry(event, "Сервер не подтвердил событие.");
                    var status = String(result.status || "retry");
                    if (unsupportedLocalShift(event, status, result.code)) {
                        return markRetry(event, "Ожидаем совместимую версию сервера.");
                    }
                    if (status === "accepted" || status === "deduplicated") {
                        if (event.event_type === "excavator.shift.opened") {
                            var serverIds = result.server_ids || {};
                            if (!Number(serverIds.shift_id)
                                || ((serverIds.equipment_id || event.reconcile_excavator_opening)
                                    && Number(serverIds.equipment_id) !== Number(event.equipment_id))) {
                                return markRetry(event, "Сервер не подтвердил открытие смены на этой машине.");
                            }
                        }
                        if (
                            (event.event_type === "excavator.trip.loaded" || event.event_type === "excavator.free_bucket.loaded")
                            && !(result.server_ids && result.server_ids.trip_id)
                        ) {
                            return markRetry(event, "Сервер не вернул ID созданного рейса.");
                        }
                        return confirm(event, result).then(function () {
                            return list().then(function (remaining) {
                                if (!confirmedOpeningReconciliation({event: event, result: result})) return remaining;
                                var dependents = resumeReconciledOpeningDependents(remaining, [{event: event, result: result}]);
                                return Promise.all(dependents.map(persist)).then(function () { return remaining; });
                            }).then(function (remaining) {
                                notify(remaining, {reason: "confirmed", event: clone(event)});
                                if (typeof options.onConfirmed === "function") return options.onConfirmed(clone(event), clone(result));
                            });
                        }, function () {
                            // Keep the original action until its receipt is stored on the device.
                            return markRetry(event, "Не удалось сохранить подтверждение на телефоне. Повторим сверку.");
                        });
                    }
                    if (status === "conflict" || status === "invalid" || status === "auth_required") {
                        return updateEvent(event.event_id, {
                            sync_state: status,
                            last_error_code: String(result.code || ""),
                            last_error: String(result.message || result.error || status),
                            transport_result: result,
                            shift_close_confirmation: "",
                            reconcile_excavator_opening: false,
                            next_retry_at: 0
                        }).then(function () {
                            if (typeof options.onAttention === "function") return options.onAttention(clone(event), clone(result));
                        });
                    }
                    return markRetry(event, result.message || result.error || "Повторим отправку позже.");
                });
            });
            return chain;
        }

        function flush() {
            if (running) return running;
            running = list().then(function (events) {
                notify(events, {reason: "flush_start"});
                function drain() {
                    return list().then(markTerminalDependencyConflicts).then(function (current) {
                        var batch = deliveryPlan(current, Date.now()).batch;
                        if (!batch.length || documentHidden()) return current;
                        return Promise.all(batch.map(function (event) {
                            return updateEvent(event.event_id, {sync_state: "syncing"});
                        })).then(function () {
                            return list();
                        }).then(function (sending) {
                            notify(sending, {reason: "sending"});
                            var request;
                            try {
                                request = options.send(batch.map(outgoingEvent));
                            } catch (error) {
                                request = Promise.reject(error);
                            }
                            return Promise.resolve(request).then(function (payload) {
                                return applyResults(batch, payload);
                            }, function (error) {
                                if (inactiveRoleRefusal(error)) return parkInactiveRole(batch);
                                var chain = Promise.resolve();
                                batch.forEach(function (event) {
                                    chain = chain.then(function () { return markRetry(event, error.message || error); });
                                });
                                return chain;
                            });
                        }).then(drain);
                    });
                }
                return drain().then(function () {
                    return list().then(function (remaining) {
                        notify(remaining, {reason: "flush_end"});
                        scheduleRetry(remaining);
                        return remaining;
                    });
                });
            }).finally(function () { running = null; });
            return running;
        }

        function restore(restoreOptions) {
            restoreOptions = restoreOptions || {};
            return Promise.all([list(), confirmations()]).then(function (stored) {
                var events = stored[0];
                var confirmed = stored[1];
                resumeReconciledOpeningDependents(events, confirmed);
                var recoverable = Object.create(null);
                confirmed.forEach(function (confirmation) {
                    if (
                        confirmation.event && confirmation.event.event_id
                        && (confirmedRemovedRefusalRecovery(confirmation) || confirmation.event.event_type === "excavator.shift.closed")
                    ) {
                        recoverable[confirmation.event.event_id] = true;
                    }
                });
                events.forEach(function (event) {
                    var legacyCloseChallenge = event.event_type === "excavator.shift.closed"
                        && event.last_error_code === "confirmation_required" && !event.transport_result;
                    if (recoverableDeviceClockConflict(event) || recoverableRemovedRefusal(event) || legacyCloseChallenge
                        || unsupportedLocalShift(event, event.sync_state, event.last_error_code)) {
                        recoverable[event.event_id] = true;
                    }
                });
                var changed = true;
                while (changed) {
                    changed = false;
                    events.forEach(function (event) {
                        if (
                            recoverableDependencyConflict(event)
                            && !recoverable[event.event_id]
                            && (event.depends_on || []).some(function (dependency) { return recoverable[dependency]; })
                        ) {
                            recoverable[event.event_id] = true;
                            changed = true;
                        }
                    });
                }
                var chain = Promise.resolve();
                events.forEach(function (event) {
                    if (
                        event.sync_state === "syncing"
                        || (event.sync_state === "auth_required" && restoreOptions.resumeAuthRequired === true)
                        || recoverable[event.event_id]
                    ) {
                        event.sync_state = "pending";
                        event.next_retry_at = 0;
                        event.last_error_code = "";
                        event.last_error = "";
                    }
                    chain = chain.then(function () { return persist(event); });
                });
                return chain.then(function () { notify(events, {reason: "restored"}); scheduleRetry(events); return events.map(clone); });
            });
        }

        function discardUnsent(eventId) {
            return list().then(function (events) {
                var target = events.find(function (event) { return event.event_id === eventId; });
                if (!target || target.reconcile_excavator_opening === true
                    || Number(target.attempt_count || 0) > 0 || target.sync_state !== "pending") return false;
                if (events.some(function (event) { return (event.depends_on || []).indexOf(eventId) >= 0; })) return false;
                return remove(eventId).then(function () { return list(); }).then(function (remaining) {
                    notify(remaining, {reason: "discarded"}); return true;
                });
            });
        }

        function retryNow() {
            return list().then(function (events) {
                var chain = Promise.resolve();
                events.forEach(function (event) {
                    if (event.sync_state !== "pending") return;
                    chain = chain.then(function () {
                        return updateEvent(event.event_id, {next_retry_at: 0});
                    });
                });
                return chain.then(flush);
            });
        }

        function resumeInactiveRole() {
            if (resumingInactiveRole) return resumingInactiveRole;
            resumingInactiveRole = (running || Promise.resolve()).then(list).then(async function (events) {
                var resumed = false;
                for (var event of events) {
                    if (event.sync_state !== "auth_required" || event.last_error_code !== "inactive_role") continue;
                    await updateEvent(event.event_id, {
                        sync_state: "pending",
                        next_retry_at: 0,
                        last_error_code: "",
                        last_error: ""
                    });
                    resumed = true;
                }
                return resumed ? flush() : events;
            }).finally(function () { resumingInactiveRole = null; });
            return resumingInactiveRole;
        }

        function reconcileRejectedOpening(eventId) {
            if (running) return running.then(function () { return reconcileRejectedOpening(eventId); });
            return list().then(function (events) {
                var event = events.find(function (entry) { return entry.event_id === eventId; });
                if (!event || event.event_type !== "excavator.shift.opened" || event.sync_state !== "conflict"
                    || event.last_error_code !== "assignment_not_available") {
                    throw new Error("Состояние открытия смены уже изменилось.");
                }
                return updateEvent(eventId, {
                    sync_state: "pending",
                    next_retry_at: 0,
                    reconcile_excavator_opening: true
                });
            }).then(list).then(function (events) {
                notify(events, {reason: "opening_reconciliation_queued"});
                if (!root.navigator || root.navigator.onLine !== false) flush().catch(function () {});
            });
        }

        function confirmShiftClose(eventId, token) {
            return list().then(function (events) {
                var event = events.find(function (entry) { return entry.event_id === eventId; });
                if (!event || event.event_type !== "excavator.shift.closed" ||
                    event.last_error_code !== "confirmation_required" || !token) {
                    throw new Error("Подтверждение закрытия уже изменилось.");
                }
                return updateEvent(eventId, {
                    sync_state: "pending",
                    next_retry_at: 0,
                    last_error_code: "",
                    shift_close_confirmation: token
                });
            }).then(function () {
                if (!root.navigator || root.navigator.onLine !== false) flush().catch(function () {});
            });
        }

        return {
            ready: restore,
            queue: queue,
            flush: flush,
            pending: list,
            confirmed: confirmations,
            getServerMapping: function (eventId) {
                return getConfirmed(String(eventId || "")).then(function (record) {
                    return record && record.result ? clone(record.result.server_ids || null) : null;
                });
            },
            allocateSequence: allocateSequence,
            discardUnsent: discardUnsent,
            retryNow: retryNow,
            resumeInactiveRole: resumeInactiveRole,
            confirmShiftClose: confirmShiftClose,
            reconcileRejectedOpening: reconcileRejectedOpening,
            storageKind: function () { return adapterPromise.then(function (adapter) { return adapter.kind; }); }
        };
    }

    root.createExcavatorFieldOutbox = createOutbox;
    if (typeof module !== "undefined") module.exports = createOutbox;
})(typeof window !== "undefined" ? window : globalThis);
