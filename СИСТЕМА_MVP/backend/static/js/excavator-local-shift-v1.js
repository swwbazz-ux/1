(function (root) {
    "use strict";

    var DB_NAME = "copper-excavator-local-shifts-v1";
    var DB_VERSION = 1;
    var STORE_NAME = "states";
    var STORAGE_PREFIX = "excavator-local-shift-v1:";
    var LOAD_TYPES = ["excavator.trip.loaded", "excavator.free_bucket.loaded"];
    var writeTails = new Map();
    var DELIVERY_TIMEOUT_MS = 2500;
    var DELIVERY_RETRY_MS = 4000;

    function withDeadline(operation) {
        var timeout;
        return Promise.race([
            Promise.resolve().then(operation),
            new Promise(function (_, reject) {
                timeout = setTimeout(function () { reject(new Error("Тайм-аут очереди отправки.")); }, DELIVERY_TIMEOUT_MS);
            })
        ]).finally(function () { clearTimeout(timeout); });
    }

    function clone(value) {
        return JSON.parse(JSON.stringify(value));
    }

    function canonical(value) {
        if (Array.isArray(value)) return value.map(canonical);
        if (value && typeof value === "object") {
            return Object.keys(value).sort().reduce(function (result, key) {
                if (typeof value[key] !== "undefined") result[key] = canonical(value[key]);
                return result;
            }, {});
        }
        return value;
    }

    function sameEvent(left, right) {
        return JSON.stringify(canonical(left)) === JSON.stringify(canonical(right));
    }

    function requestPromise(request) {
        return new Promise(function (resolve, reject) {
            request.onsuccess = function () { resolve(request.result); };
            request.onerror = function () { reject(request.error || new Error("IndexedDB unavailable")); };
        });
    }

    function indexedAdapter(indexedDB, storageId) {
        var dbPromise = new Promise(function (resolve, reject) {
            var request;
            try { request = indexedDB.open(DB_NAME, DB_VERSION); } catch (error) { reject(error); return; }
            request.onupgradeneeded = function () {
                if (!request.result.objectStoreNames.contains(STORE_NAME)) {
                    request.result.createObjectStore(STORE_NAME, {keyPath: "storage_id"});
                }
            };
            request.onsuccess = function () { resolve(request.result); };
            request.onerror = function () { reject(request.error || new Error("IndexedDB unavailable")); };
        });

        function transaction(mode, operation) {
            return dbPromise.then(function (db) {
                return new Promise(function (resolve, reject) {
                    var tx;
                    try { tx = db.transaction(STORE_NAME, mode); } catch (error) { reject(error); return; }
                    var result;
                    try { result = operation(tx.objectStore(STORE_NAME)); } catch (error) { reject(error); return; }
                    tx.oncomplete = function () { resolve(result); };
                    tx.onerror = function () { reject(tx.error || new Error("IndexedDB write failed")); };
                    tx.onabort = function () { reject(tx.error || new Error("IndexedDB write aborted")); };
                });
            });
        }

        return {
            kind: "indexedDB",
            read: function () {
                return dbPromise.then(function (db) {
                    return requestPromise(db.transaction(STORE_NAME, "readonly").objectStore(STORE_NAME).get(storageId));
                }).then(function (row) { return row ? clone(row.state) : null; });
            },
            write: function (state) {
                return transaction("readwrite", function (store) {
                    store.put({storage_id: storageId, state: clone(state)});
                });
            }
        };
    }

    function localStorageAdapter(storage, storageId) {
        if (!storage) throw new Error("localStorage unavailable");
        var key = STORAGE_PREFIX + storageId;
        return {
            kind: "localStorage",
            read: function () {
                return Promise.resolve().then(function () {
                    var raw = storage.getItem(key);
                    return raw ? JSON.parse(raw) : null;
                });
            },
            write: function (state) {
                return Promise.resolve().then(function () {
                    storage.setItem(key, JSON.stringify(state));
                });
            }
        };
    }

    function createStorage(options, storageId) {
        if (options.adapter) return Promise.resolve(options.adapter);
        var fallback;
        try { fallback = localStorageAdapter(options.localStorage, storageId); } catch (error) { fallback = null; }
        if (!options.indexedDB) {
            if (!fallback) return Promise.reject(new Error("Локальное хранилище недоступно."));
            return fallback.read().then(function () { return fallback; }).catch(function () {
                throw new Error("Локальное хранилище недоступно.");
            });
        }
        var indexed = indexedAdapter(options.indexedDB, storageId);
        return withDeadline(function () { return indexed.read(); }).then(function () {
            if (!fallback) return indexed;
            return {
                kind: "indexedDB+localStorage-fallback",
                read: function () {
                    return Promise.allSettled([withDeadline(indexed.read), fallback.read()]).then(function (results) {
                        var values = results.filter(function (result) {
                            return result.status === "fulfilled" && result.value;
                        }).map(function (result) { return result.value; });
                        if (!values.length) return null;
                        values.sort(function (left, right) {
                            return Date.parse(right.updated_at || "") - Date.parse(left.updated_at || "");
                        });
                        return clone(values[0]);
                    });
                },
                write: function (state) {
                    return Promise.allSettled([
                        withDeadline(function () { return indexed.write(state); }),
                        fallback.write(state)
                    ]).then(function (results) {
                        if (results.some(function (result) { return result.status === "fulfilled"; })) return;
                        throw new Error("Локальное хранилище недоступно.");
                    });
                }
            };
        }).catch(function () {
            if (!fallback) throw new Error("Локальное хранилище недоступно.");
            return fallback.read().then(function () { return fallback; }).catch(function () {
                throw new Error("Локальное хранилище недоступно.");
            });
        });
    }

    function emptyState(identity) {
        return {
            schema_version: 1,
            identity: clone(identity),
            current_local_shift_id: "",
            next_sequence: 1,
            shifts: []
        };
    }

    function eventLocalShiftId(event) {
        return String(event && (event.local_shift_id || (event.payload || {}).local_shift_id) || "");
    }

    function findShift(state, localShiftId) {
        return (state.shifts || []).find(function (shift) {
            return String(shift.local_shift_id) === String(localShiftId || "");
        }) || null;
    }

    function eventEntry(shift, eventId) {
        return (shift.events || []).find(function (entry) {
            return String(entry.event && entry.event.event_id || "") === String(eventId || "");
        }) || null;
    }

    function volumeNumber(value) {
        if (value === null || value === undefined || value === "") return null;
        var parsed = Number(String(value).replace(",", "."));
        return Number.isFinite(parsed) ? parsed : null;
    }

    function loadFacts(shift) {
        var cancelled = {};
        var confirmedTrips = new Map();
        (shift.events || []).forEach(function (entry) {
            if (!entry || !entry.event || entry.delivery_state === "rejected" || entry.event.event_type !== "excavator.trip.loaded.cancelled") return;
            var payload = entry.event.payload || {};
            [payload.source_load_event_id, payload.load_event_id, payload.local_trip_id, entry.event.local_trip_id]
                .filter(Boolean).forEach(function (value) { cancelled[String(value)] = true; });
        });
        return (shift.events || []).filter(function (entry) {
            return entry && entry.event && entry.delivery_state !== "rejected" && LOAD_TYPES.indexOf(entry.event.event_type) >= 0;
        }).map(function (entry) {
            var event = entry.event;
            var payload = event.payload || {};
            return {
                event_id: event.event_id,
                local_trip_id: event.local_trip_id || payload.local_trip_id || "",
                occurred_at: event.occurred_at,
                truck_id: payload.truck_id || null,
                truck_number: payload.truck_number || "",
                fleet_code: payload.local_fleet_code || "unknown",
                dump_point_id: payload.dump_point_id || null,
                rock_type_id: payload.rock_type_id,
                loading_point: payload.loading_point,
                loading_horizon: payload.loading_horizon,
                loading_block: payload.loading_block,
                dump_point: payload.dump_point_name || "Точка не определена",
                volume_m3: volumeNumber(payload.local_volume_m3),
                tonnage: volumeNumber(payload.local_tonnage),
                server_trip_id: entry.server_ids && entry.server_ids.trip_id || null,
                confirmed_version: Number(entry.server_result && entry.server_result.version || 0),
                cancelled: Boolean(cancelled[String(event.event_id)] || cancelled[String(event.local_trip_id || "")])
            };
        }).filter(function (fact) {
            if (!fact.server_trip_id) return true;
            var existing = confirmedTrips.get(fact.server_trip_id);
            if (existing) {
                existing.cancelled = existing.cancelled || fact.cancelled;
                return false;
            }
            confirmedTrips.set(fact.server_trip_id, fact);
            return true;
        });
    }

    function cancelledServerTrips(shift, facts) {
        var tripIds = new Set();
        (shift && shift.events || []).forEach(function (entry) {
            var event = entry && entry.event;
            if (!event || entry.delivery_state === "rejected" || event.event_type !== "excavator.trip.loaded.cancelled") return;
            var tripId = event.trip_id || (event.payload || {}).trip_id || (entry.server_ids || {}).trip_id;
            if (tripId) tripIds.add(String(tripId));
        });
        (facts || []).forEach(function (fact) {
            if (fact.cancelled && fact.server_trip_id) tripIds.add(String(fact.server_trip_id));
        });
        return tripIds;
    }

    function mergeDowntimeIntervals(serverIntervals, shift) {
        var intervals = new Map((serverIntervals || []).map(function (row) {
            return [String(row.id), clone(row)];
        }));
        var localKeys = new Map();
        function closeOpenIntervals(time, except) {
            intervals.forEach(function (item, key) {
                if (key !== except && !item.ended_at && Date.parse(item.started_at) <= Date.parse(time)) {
                    item.ended_at = time;
                }
            });
        }
        (shift && shift.events || []).forEach(function (entry) {
            var event = entry.event;
            if (!event || entry.delivery_state === "rejected") return;
            var payload = event.payload || {};
            var time = event.occurred_at;
            var serverId = entry.server_ids && entry.server_ids.downtime_event_id;
            if (event.event_type === "excavator.downtime.started"
                || (event.event_type === "excavator.work_context.changed" && payload.automatic_downtime_reason_id)) {
                var key = String(serverId || event.event_id);
                localKeys.set(event.event_id, key);
                if (event.local_downtime_id) localKeys.set(event.local_downtime_id, key);
                closeOpenIntervals(time, key);
                if (!intervals.has(key)) {
                    intervals.set(key, {
                        id: key,
                        reason_id: payload.reason_id || payload.automatic_downtime_reason_id,
                        reason: payload.reason_name || payload.automatic_downtime_reason_name || "Простой",
                        started_at: time
                    });
                }
            } else if (event.event_type === "excavator.downtime.ended") {
                var reference = event.local_downtime_id || payload.local_downtime_id || payload.active_downtime_id;
                var interval = intervals.get(String(serverId || payload.downtime_id || localKeys.get(reference) || reference));
                if (interval && !interval.ended_at) interval.ended_at = time;
            } else if (event.event_type === "excavator.shift.closed" || LOAD_TYPES.indexOf(event.event_type) >= 0) {
                closeOpenIntervals(time);
            }
        });
        return intervals;
    }

    function downtimeSeconds(item, start, end) {
        return Math.max(0, Math.floor((
            Math.min(end, item.ended_at ? Date.parse(item.ended_at) : end)
            - Math.max(start, Date.parse(item.started_at))
        ) / 1000));
    }

    function mergeHourlyDowntime(hour, intervals) {
        if (!intervals.size && hour.downtimes) return;
        var start = Date.parse(hour.period.start);
        var end = Date.parse(hour.period.end);
        var rows = new Map();
        intervals.forEach(function (item) {
            var seconds = downtimeSeconds(item, start, end);
            if (!seconds) return;
            var key = String(item.reason_id || item.reason);
            var row = rows.get(key) || {reason: item.reason, duration_seconds: 0};
            row.duration_seconds += seconds;
            rows.set(key, row);
        });
        var label = function (seconds) { return seconds < 60 && seconds > 0 ? "<1 мин" : Math.floor(seconds / 60) + " мин"; };
        var duration = 0;
        var values = Array.from(rows.values());
        values.forEach(function (row) {
            row.duration_label = label(row.duration_seconds);
            duration += row.duration_seconds;
        });
        hour.downtimes = {rows: values, total_seconds: duration, total_label: label(duration), is_empty: !values.length};
    }

    function twoDigits(value) {
        return String(value).padStart(2, "0");
    }

    function localHourPayload(code, title, start, end) {
        return {
            code: code,
            title: title,
            period: {
                start: start.toISOString(),
                end: end.toISOString(),
                label: twoDigits(start.getHours()) + ":" + twoDigits(start.getMinutes()) + "–" + twoDigits(end.getHours()) + ":" + twoDigits(end.getMinutes())
            },
            rows: [],
            totals: {belaz: 0, nhl: 0, trip_count: 0, volume_m3: 0},
            source_trip_count: 0,
            source_trip_ids: [],
            server_coverage: false,
            unclassified_trip_count: 0,
            unknown_volume_trip_count: 0,
            is_empty: true
        };
    }

    function emptyHourlyReport(shift, capturedAt) {
        var now = new Date(capturedAt || Date.now());
        var currentStart = new Date(now.getTime());
        currentStart.setMinutes(0, 0, 0);
        var previousStart = new Date(currentStart.getTime() - 3600000);
        return {
            schema_version: 2,
            generated_at: now.toISOString(),
            freshness_label: "Данные на " + twoDigits(now.getHours()) + ":" + twoDigits(now.getMinutes()),
            excavator: {id: shift ? shift.equipment_id : null, name: "Экскаватор"},
            work_date: now.toLocaleDateString("ru-RU", {day: "numeric", month: "long"}),
            hours: [
                localHourPayload("current", "Текущий час", currentStart, now),
                localHourPayload("previous", "Предыдущий час", previousStart, currentStart)
            ],
            data_quality: {unclassified_trip_count: 0, unknown_dump_point_trip_count: 0, complete: true}
        };
    }

    function rebasedHourlyReport(serverPayload, shift, capturedAt) {
        var target = emptyHourlyReport(shift, capturedAt);
        if (!serverPayload || serverPayload.schema_version !== 2 || !Array.isArray(serverPayload.hours)) {
            return target;
        }
        target.excavator = clone(serverPayload.excavator || target.excavator);
        target.work_date = target.work_date || serverPayload.work_date;
        target.data_quality = clone(serverPayload.data_quality || target.data_quality);
        target.server_generated_at = serverPayload.generated_at || "";
        target.server_coverage_until = serverPayload.generated_at || "";
        target.hours = target.hours.map(function (wanted) {
            var wantedStart = Date.parse(wanted.period.start || "");
            var source = serverPayload.hours.find(function (hour) {
                return Date.parse(hour && hour.period && hour.period.start || "") === wantedStart;
            });
            if (!source) {
                wanted.server_coverage = false;
                return wanted;
            }
            var merged = clone(source);
            merged.server_coverage = source.period.end;
            if (source.volume_m3 != null) merged.totals.volume_m3 = source.volume_m3;
            merged.code = wanted.code;
            merged.title = wanted.title;
            merged.period = clone(wanted.period);
            merged.rows = Array.isArray(merged.rows) ? merged.rows : [];
            merged.source_trip_ids = Array.isArray(merged.source_trip_ids) ? merged.source_trip_ids : [];
            merged.source_event_ids = Array.isArray(merged.source_event_ids) ? merged.source_event_ids : [];
            return merged;
        });
        target.generated_at = new Date(capturedAt || Date.now()).toISOString();
        target.freshness_label = serverPayload.freshness_label || target.freshness_label;
        return target;
    }

    function mergeFact(hour, fact, direction) {
        var fleet = fact.fleet_code === "belaz" || fact.fleet_code === "nhl" ? fact.fleet_code : "unknown";
        hour.source_trip_count = Math.max(0, Number(hour.source_trip_count || 0) + direction);
        hour.is_empty = hour.source_trip_count === 0;
        hour.totals = hour.totals || {belaz: 0, nhl: 0, trip_count: 0};
        if (fleet === "unknown") {
            hour.unclassified_trip_count = Math.max(0, Number(hour.unclassified_trip_count || 0) + direction);
        } else {
            var pointId = fact.dump_point_id === null || fact.dump_point_id === "" ? null : Number(fact.dump_point_id);
            var row = (hour.rows || []).find(function (item) {
                return String(item.dump_point_id || "") === String(pointId || "");
            });
            if (!row && direction > 0) {
                row = {dump_point_id: pointId, dump_point: fact.dump_point, belaz: 0, nhl: 0};
                hour.rows.push(row);
            }
            if (row) {
                row[fleet] = Math.max(0, Number(row[fleet] || 0) + direction);
                if (!row.belaz && !row.nhl) hour.rows = hour.rows.filter(function (item) { return item !== row; });
            }
            hour.totals[fleet] = Math.max(0, Number(hour.totals[fleet] || 0) + direction);
            hour.totals.trip_count = Math.max(0, Number(hour.totals.trip_count || 0) + direction);
        }
        var volume = volumeNumber(fact.volume_m3);
        if (volume === null) {
            hour.unknown_volume_trip_count = Math.max(0, Number(hour.unknown_volume_trip_count || 0) + direction);
        } else {
            hour.totals.volume_m3 = Math.max(0, Number(hour.totals.volume_m3 || 0) + (direction * volume));
        }
    }

    function mergeHourlyReport(serverPayload, shift, facts, capturedAt) {
        var payload = rebasedHourlyReport(serverPayload, shift, capturedAt);
        var coveredTrips = {};
        var coveredEvents = {};
        var cancelledTrips = cancelledServerTrips(shift, facts);
        var removedEvents = new Set();
        var removedTrips = new Set();
        (payload.hours || []).forEach(function (hour) {
            hour.rows = Array.isArray(hour.rows) ? hour.rows : [];
            (hour.source_trip_ids || []).forEach(function (id) { coveredTrips[String(id)] = hour; });
            (hour.source_event_ids || []).forEach(function (id) { coveredEvents[String(id)] = hour; });
            (hour.source_trip_facts || []).forEach(function (fact) {
                var tripId = String(fact.server_trip_id);
                if (!cancelledTrips.has(tripId) || removedTrips.has(tripId)) return;
                mergeFact(hour, fact, -1);
                removedTrips.add(tripId);
                if (fact.event_id) removedEvents.add(String(fact.event_id));
            });
        });
        (facts || []).forEach(function (fact) {
            var eventId = String(fact.event_id || "");
            var tripId = String(fact.server_trip_id || "");
            var coveredHour = coveredEvents[eventId] || coveredTrips[tripId];
            var cancelled = fact.cancelled || cancelledTrips.has(tripId);
            if (coveredHour) {
                if (cancelled && !removedTrips.has(tripId) && !removedEvents.has(eventId)) {
                    mergeFact(coveredHour, fact, -1);
                    if (tripId) removedTrips.add(tripId);
                }
                return;
            }
            if (cancelled) return;
            var occurred = Date.parse(fact.occurred_at || "");
            var hour = (payload.hours || []).find(function (candidate) {
                var start = Date.parse(candidate.period && candidate.period.start || "");
                var end = Date.parse(candidate.period && candidate.period.end || "");
                return Number.isFinite(occurred) && occurred >= start && occurred < end;
            });
            var coveredBySnapshot = hour && hour.server_coverage
                && occurred < Date.parse(hour.server_coverage)
                && fact.confirmed_version > 0 && fact.confirmed_version <= Number(serverPayload && serverPayload.version || 0);
            if (hour && !coveredBySnapshot) mergeFact(hour, fact, 1);
        });
        var serverIntervals = (serverPayload && serverPayload.hours || []).flatMap(function (hour) {
            return hour.downtime_intervals || [];
        });
        var intervals = mergeDowntimeIntervals(serverIntervals, shift);
        payload.hours.forEach(function (hour) { mergeHourlyDowntime(hour, intervals); });
        payload.local_projection = {
            local_shift_id: shift ? shift.local_shift_id : "",
            retained_event_count: facts ? facts.length : 0,
            generated_at: new Date(capturedAt || Date.now()).toISOString()
        };
        return payload;
    }

    // Same scope as completed_face_queryset on the server. An empty coordinate
    // imposes no filter, and named loading points do not use coordinates.
    function matchesDumpFace(load, face) {
        if (face.rockTypeId && String(load.rock_type_id) !== String(face.rockTypeId)) return false;
        if ((load.loading_point || "") !== (face.loadingPoint || "")) return false;
        if (face.loadingPoint) return true;
        return (!face.loadingHorizon || String(load.loading_horizon) === face.loadingHorizon)
            && (!face.loadingBlock || String(load.loading_block) === face.loadingBlock);
    }

    function mergeShiftSummary(serverProjection, shift, face) {
        var projection = serverProjection || {};
        var coveredTrips = {};
        var coveredEvents = {};
        (projection.source_trip_ids || []).forEach(function (id) { coveredTrips[String(id)] = true; });
        (projection.source_event_ids || []).forEach(function (id) { coveredEvents[String(id)] = true; });
        var result = {
            trip_count: Math.max(0, Number(projection.trip_count || 0)),
            volume_m3: Math.max(0, Number(projection.volume_m3 || 0)),
            tonnage: Math.max(0, Number(projection.tonnage || 0)),
            unknown_volume_trip_count: 0,
            unknown_tonnage_trip_count: 0,
            local_shift_id: shift ? shift.local_shift_id : ""
        };
        var facts = shift ? loadFacts(shift) : [];
        var cancelledTrips = cancelledServerTrips(shift, facts);
        var removedTrips = new Set();
        var counts = {};
        function countAtDump(load, amount) {
            if (!face || !load.dump_point_id || !matchesDumpFace(load, face)) return;
            var id = String(load.dump_point_id);
            counts[id] = (counts[id] || 0) + amount;
        }
        if (face) {
            result.dump_counts = counts;
            (projection.dump_groups || []).forEach(function (group) {
                countAtDump(group, group.trip_ids.filter(function (id) {
                    return !cancelledTrips.has(String(id));
                }).length);
            });
        }
        Object.entries(projection.source_trip_volumes_m3 || {}).forEach(function (entry) {
            var tripId = entry[0];
            if (!cancelledTrips.has(tripId)) return;
            result.trip_count = Math.max(0, result.trip_count - 1);
            result.volume_m3 = Math.max(0, result.volume_m3 - (volumeNumber(entry[1]) || 0));
            result.tonnage = Math.max(0, result.tonnage - (volumeNumber((projection.source_trip_tonnage || {})[tripId]) || 0));
            removedTrips.add(tripId);
        });
        facts.forEach(function (fact) {
            var tripId = String(fact.server_trip_id || "");
            if (removedTrips.has(tripId)) return;
            var isCovered = Boolean(
                coveredEvents[String(fact.event_id || "")]
                || coveredTrips[tripId]
            );
            var cancelled = fact.cancelled || cancelledTrips.has(tripId);
            if (isCovered !== cancelled) return;
            if (!isCovered && fact.confirmed_version > 0
                && fact.confirmed_version <= Number(projection.version || 0)) return;
            var direction = cancelled ? -1 : 1;
            countAtDump(fact, direction);
            result.trip_count = Math.max(0, result.trip_count + direction);
            var volume = volumeNumber(fact.volume_m3);
            if (volume === null) {
                result.unknown_volume_trip_count = Math.max(
                    0,
                    result.unknown_volume_trip_count + direction
                );
            } else {
                result.volume_m3 = Math.max(0, result.volume_m3 + (direction * volume));
            }
            if (fact.tonnage === null) {
                result.unknown_tonnage_trip_count = Math.max(0, result.unknown_tonnage_trip_count + direction);
            } else {
                result.tonnage = Math.max(0, result.tonnage + direction * fact.tonnage);
            }
        });
        return result;
    }

    function createLedger(options) {
        options = options || {};
        var identity = {
            access_id: Number(options.accessId || 0),
            actor_id: Number(options.actorId || 0),
            role_code: String(options.roleCode || "excavator_operator"),
            device_id: String(options.deviceId || "")
        };
        var storageId = [identity.role_code, identity.access_id, identity.device_id].join(":");
        var storagePromise = createStorage(options, storageId);
        var state = null;
        var readyPromise = null;
        var outbox = options.outbox || null;
        var delivery = null;
        var deliveryRequested = false;
        var startupReconciliation = true;
        var knownTransportEvents = new Set();
        var deliveryRetry;

        function persist() {
            return storagePromise.then(function (storage) {
                var previous = Date.parse(state.updated_at || "") || 0;
                state.updated_at = new Date(Math.max(Date.now(), previous + 1)).toISOString();
                return storage.write(state).then(function () {
                    if (typeof options.onChange === "function") options.onChange(clone(state));
                    return clone(state);
                });
            });
        }

        function validIdentity(stored) {
            if (!stored || !stored.identity) return false;
            return Number(stored.identity.access_id || 0) === identity.access_id
                && Number(stored.identity.actor_id || 0) === identity.actor_id
                && String(stored.identity.role_code || "") === identity.role_code
                && String(stored.identity.device_id || "") === identity.device_id;
        }

        function applyConfirmation(event, result) {
            var shift = findShift(state, eventLocalShiftId(event));
            if (!shift) return false;
            var entry = eventEntry(shift, event.event_id);
            if (!entry) return false;
            if (entry.delivery_state === "confirmed" && sameEvent(entry.server_result, result)) return false;
            entry.delivery_state = "confirmed";
            entry.confirmed_at = new Date().toISOString();
            entry.server_ids = clone(result && result.server_ids || {});
            entry.server_result = clone(result || {});
            if (event.event_type === "excavator.shift.opened" && entry.server_ids.shift_id) {
                shift.server_shift_id = Number(entry.server_ids.shift_id);
                shift.server_version = Number(result.version || 0);
                shift.server_opened_at = result.effective_occurred_at || result.opened_at || "";
            }
            if (event.event_type === "excavator.shift.closed") shift.server_closed = true;
            return true;
        }

        function applyRefusal(event, result) {
            if (result.status !== "conflict" && result.status !== "invalid") return false;
            var shift = findShift(state, eventLocalShiftId(event));
            var entry = shift && eventEntry(shift, event.event_id);
            if (!entry || entry.delivery_state === "confirmed") return false;
            entry.delivery_state = "rejected";
            entry.server_result = clone(result);
            return true;
        }

        function withWrite(operation) {
            function refreshAndWrite() {
                return ready().then(function () { return storagePromise; }).then(function (storage) {
                    return storage.read();
                }).then(function (stored) {
                    if (validIdentity(stored)) state = stored;
                    return operation();
                });
            }
            var locks = options.locks || (root.navigator && root.navigator.locks);
            var result = (writeTails.get(storageId) || Promise.resolve()).then(function () {
                return locks ? locks.request(STORAGE_PREFIX + storageId, refreshAndWrite) : refreshAndWrite();
            });
            writeTails.set(storageId, result.catch(function () {}));
            return result;
        }

        function pendingEntries() {
            return state.shifts.flatMap(function (shift) { return shift.events || []; }).filter(function (entry) {
                return entry.delivery_state === "awaiting_outbox" || entry.delivery_state === "queued";
            }).sort(function (left, right) { return left.event.sequence - right.event.sequence; });
        }

        function scheduleDeliveryRetry() {
            if (!outbox) return;
            clearTimeout(deliveryRetry);
            deliveryRetry = setTimeout(function () { recoverDelivery().catch(function () {}); }, DELIVERY_RETRY_MS);
            if (deliveryRetry && typeof deliveryRetry.unref === "function") deliveryRetry.unref();
        }

        function recoverDelivery() {
            if (!outbox || typeof outbox.queue !== "function") return Promise.resolve();
            deliveryRequested = true;
            if (delivery) return delivery;
            clearTimeout(deliveryRetry);
            delivery = ready().then(async function () {
                var failure = false;
                while (deliveryRequested) {
                    deliveryRequested = false;
                    failure = false;
                    if (startupReconciliation && typeof outbox.confirmed === "function") {
                        var receipts = await withDeadline(function () { return outbox.confirmed(); }).catch(function () { return null; });
                        if (receipts) {
                            if (receipts.length) await withWrite(function () {
                                var changed = false;
                                receipts.forEach(function (item) {
                                    if (item && item.event) changed = applyConfirmation(item.event, item.result || {}) || changed;
                                });
                                if (changed) return persist();
                            });
                            startupReconciliation = false;
                        } else failure = true;
                    }
                    var entries = clone(pendingEntries()).filter(function (entry) {
                        return !knownTransportEvents.has(entry.event.event_id);
                    });
                    var deliveryStates = new Map();
                    for (var entry of entries) {
                        var event = entry.event;
                        var queued;
                        try {
                            queued = await withDeadline(function () { return outbox.queue(event, {preserveOccurredAt: true}); });
                        } catch (error) {
                            failure = true;
                            break;
                        }
                        deliveryStates.set(event.event_id, queued || {});
                    }
                    if (deliveryStates.size) await withWrite(function () {
                        var changed = false;
                        pendingEntries().forEach(function (item) {
                            var result = deliveryStates.get(item.event.event_id);
                            if (!result) return;
                            if (result.sync_state === "confirmed" && result.server_result) {
                                changed = applyConfirmation(item.event, result.server_result) || changed;
                            } else if (result.sync_state === "conflict" || result.sync_state === "invalid") {
                                changed = applyRefusal(item.event, result.transport_result || {
                                    status: result.sync_state, code: result.last_error_code
                                }) || changed;
                            } else if (item.delivery_state !== "queued") {
                                item.delivery_state = "queued";
                                changed = true;
                            }
                        });
                        if (changed) return persist();
                    });
                    deliveryStates.forEach(function (_, eventId) { knownTransportEvents.add(eventId); });
                    if (typeof options.onDeliveryReady === "function") options.onDeliveryReady();
                }
                if (failure) scheduleDeliveryRetry();
            }).catch(function (error) {
                scheduleDeliveryRetry();
                throw error;
            }).finally(function () { delivery = null; });
            return delivery;
        }

        function ready() {
            if (readyPromise) return readyPromise;
            readyPromise = storagePromise.then(function (storage) { return storage.read(); }).then(function (stored) {
                state = validIdentity(stored) ? stored : emptyState(identity);
                state.shifts = Array.isArray(state.shifts) ? state.shifts : [];
                return clone(state);
            });
            return readyPromise;
        }

        function currentShift() {
            return state ? findShift(state, state.current_local_shift_id) : null;
        }

        function openingRefusal(shift) {
            if (!shift || shift.server_shift_id || !shift.open_event_id) return null;
            var entry = eventEntry(shift, shift.open_event_id);
            return entry && entry.delivery_state === "rejected" ? (entry.server_result || {}) : null;
        }

        function ensureImportedServerShift(serverShift) {
            var active = currentShift();
            var serverVersion = Number(serverShift && serverShift.version || 0);
            var authoritative = serverShift && serverShift.authoritative && serverVersion >= Number(active && active.server_version || 0);
            if (!serverShift || !serverShift.id) {
                if (authoritative && active && active.server_shift_id && active.status === "open") {
                    active.status = "closed";
                    active.server_closed = true;
                    var closedAt = Number(serverShift.closed_shift_id) === Number(active.server_shift_id) ? serverShift.closed_at : "";
                    active.closed_at = closedAt || serverShift.observed_at || new Date().toISOString();
                    return persist().then(function () { return active; });
                }
                return Promise.resolve(null);
            }
            var serverId = Number(serverShift.id);
            var replacesRefusedOpening = openingRefusal(active) && authoritative
                && Number(serverShift.equipment_id) === Number(active.equipment_id);
            if (active && active.status === "open" && active.server_shift_id !== serverId
                && (!active.server_shift_id || !authoritative) && !replacesRefusedOpening) {
                return Promise.resolve(active);
            }
            var existing = (state.shifts || []).find(function (shift) {
                return Number(shift.server_shift_id || 0) === serverId;
            });
            if (existing) {
                if (existing.status !== "closed") state.current_local_shift_id = existing.local_shift_id;
                return Promise.resolve(existing);
            }
            var localId = "server-shift:" + serverId;
            var imported = {
                local_shift_id: localId,
                open_event_id: "",
                equipment_id: Number(serverShift.equipment_id || 0),
                opened_at: serverShift.opened_at || new Date().toISOString(),
                readings: {},
                status: "open",
                server_shift_id: serverId,
                server_version: serverVersion,
                imported: true,
                events: []
            };
            if (authoritative && active && active.status === "open" && active.server_shift_id
                && active.server_shift_id !== serverId) {
                active.status = "closed";
                active.server_closed = true;
                active.closed_at = serverShift.observed_at || new Date().toISOString();
            }
            state.shifts.push(imported);
            state.current_local_shift_id = localId;
            return persist().then(function () { return imported; });
        }

        function recordEvent(event) {
            var stateBeforeWrite = clone(state);
            var localShiftId = eventLocalShiftId(event);
            var shift = findShift(state, localShiftId);
            var existing = shift && eventEntry(shift, event.event_id);
            if (existing) {
                if (!sameEvent(existing.event, event)) return Promise.reject(new Error("Локальный ID уже занят другим действием."));
                return Promise.resolve(existing);
            }
            if (event.event_type === "excavator.shift.opened") {
                if (!localShiftId || localShiftId !== event.event_id) {
                    return Promise.reject(new Error("Открытие смены должно иметь устойчивый локальный ID."));
                }
                var active = currentShift();
                if (active && active.status === "open" && !openingRefusal(active)) {
                    return Promise.reject(new Error("Текущая смена уже открыта на телефоне."));
                }
                shift = shift || {
                    local_shift_id: localShiftId,
                    open_event_id: event.event_id,
                    equipment_id: Number(event.equipment_id || (event.payload || {}).excavator_id || 0),
                    opened_at: event.occurred_at,
                    readings: {
                        fuel: (event.payload || {}).fuel,
                        fuel_percent: (event.payload || {}).fuel_percent,
                        engine_hours: (event.payload || {}).engine_hours
                    },
                    status: "open",
                    server_shift_id: null,
                    events: []
                };
                if (!findShift(state, localShiftId)) state.shifts.push(shift);
                state.current_local_shift_id = localShiftId;
            }
            if (!shift) return Promise.reject(new Error("Локальная смена для действия не найдена."));
            var entry = {event: clone(event), delivery_state: "awaiting_outbox", saved_at: new Date().toISOString()};
            shift.events.push(entry);
            state.next_sequence = Math.max(Number(state.next_sequence || 1), Number(event.sequence || 0) + 1);
            if (event.event_type === "excavator.work_context.changed") shift.context_event_id = event.event_id;
            if (event.event_type === "excavator.shift.closed") {
                shift.status = "closed";
                shift.closed_at = event.occurred_at;
                shift.close_event_id = event.event_id;
            }
            return persist().then(function () { return entry; }).catch(function (error) {
                // The in-memory projection is authoritative only after at least
                // one durable adapter committed the complete next state.
                state = stateBeforeWrite;
                throw error;
            });
        }

        function recordAndQueue(event) {
            return withWrite(function () {
                // Reserve the sequence in the same local write as the envelope.
                // Starting above the previous counter also preserves legacy queue order.
                var prepared = Object.assign({}, event);
                var existingShift = findShift(state, eventLocalShiftId(prepared));
                var existing = existingShift && eventEntry(existingShift, prepared.event_id);
                if (!prepared.sequence) {
                    prepared.sequence = existing ? existing.event.sequence : Math.max(Date.now() * 1000, state.next_sequence || 1);
                }
                return recordEvent(prepared).then(function (entry) { return entry.event; });
            }).then(function (prepared) {
                recoverDelivery().catch(function () {});
                return clone(prepared);
            });
        }

        function confirm(event, result) {
            return withWrite(function () {
                if (!applyConfirmation(event, result || {})) return false;
                return persist().then(function () { return true; });
            }).catch(function (error) {
                startupReconciliation = true;
                scheduleDeliveryRetry();
                throw error;
            });
        }

        function refuse(event, result) {
            return withWrite(function () {
                if (!applyRefusal(event, result)) return false;
                return persist().then(function () { return true; });
            }).catch(function (error) {
                knownTransportEvents.delete(event.event_id);
                scheduleDeliveryRetry();
                throw error;
            });
        }

        function snapshot() {
            return ready().then(function () { return clone(state); });
        }

        function nextSequence() {
            return ready().then(function () {
                var maximum = Number(state.next_sequence || 1) - 1;
                (state.shifts || []).forEach(function (shift) {
                    (shift.events || []).forEach(function (entry) {
                        maximum = Math.max(maximum, Number(entry && entry.event && entry.event.sequence || 0));
                    });
                });
                return maximum + 1;
            });
        }

        function events() {
            return ready().then(function () {
                var result = [];
                (state.shifts || []).forEach(function (shift) {
                    (shift.events || []).forEach(function (entry) {
                        if (entry && entry.event) result.push(clone(entry.event));
                    });
                });
                return result;
            });
        }

        function facts(localShiftId) {
            return ready().then(function () {
                var shift = findShift(state, localShiftId || state.current_local_shift_id);
                return shift ? loadFacts(shift) : [];
            });
        }

        function workContext(localShiftId) {
            return ready().then(function () {
                var shift = findShift(state, localShiftId || state.current_local_shift_id);
                if (!shift) return null;
                var entry = (shift.events || []).filter(function (item) {
                    return item && item.event && item.event.event_type === "excavator.work_context.changed";
                }).sort(function (left, right) {
                    return Number(right.event.sequence || 0) - Number(left.event.sequence || 0);
                })[0];
                return entry ? clone(entry.event.payload || {}) : null;
            });
        }

        function getEvent(eventId) {
            return ready().then(function () {
                var found = null;
                (state.shifts || []).some(function (shift) {
                    var entry = eventEntry(shift, eventId);
                    if (!entry) return false;
                    found = clone(entry.event);
                    return true;
                });
                return found;
            });
        }

        function storageKind() {
            return storagePromise.then(function (storage) { return storage.kind || "custom"; });
        }

        function hourlyReport(serverPayload, capturedAt, localShiftId) {
            return ready().then(function () {
                var shift = findShift(state, localShiftId || state.current_local_shift_id);
                if (!shift) return mergeHourlyReport(serverPayload, null, [], capturedAt);
                var nearbyShifts = state.shifts.filter(function (candidate) {
                    return Number(candidate.equipment_id) === Number(shift.equipment_id);
                });
                var facts = nearbyShifts.flatMap(loadFacts);
                var timeline = Object.assign({}, shift, {
                    events: nearbyShifts.flatMap(function (candidate) { return candidate.events || []; })
                });
                return mergeHourlyReport(serverPayload, timeline, facts, capturedAt);
            });
        }

        function shiftSummary(serverProjection, localShiftId, face) {
            return ready().then(function () {
                var shift = findShift(state, localShiftId || state.current_local_shift_id);
                return mergeShiftSummary(serverProjection, shift, face);
            });
        }

        function downtimeSummary(serverIntervals, capturedAt, pendingEvents) {
            return ready().then(function () {
                var shift = currentShift();
                var captured = capturedAt || Date.now();
                var started = shift ? Date.parse(shift.opened_at) : captured;
                var ended = shift && shift.closed_at ? Math.min(captured, Date.parse(shift.closed_at)) : captured;
                var totals = {};
                var total = 0;
                var active = null;
                var timeline = shift && Object.assign({}, shift, {
                    events: shift.events.concat((pendingEvents || []).filter(function (event) {
                        return !eventLocalShiftId(event) && shift.server_shift_id
                            && Number(event.shift_id) === Number(shift.server_shift_id)
                            && ["pending", "syncing"].indexOf(event.sync_state) >= 0;
                    }).map(function (event) {
                        return {event: event};
                    })).sort(function (left, right) { return left.event.sequence - right.event.sequence; })
                });
                mergeDowntimeIntervals(serverIntervals, timeline).forEach(function (item) {
                    var itemStarted = Date.parse(item.started_at);
                    if (itemStarted < started || itemStarted > ended) return;
                    var seconds = downtimeSeconds(item, started, ended);
                    totals[item.reason_id] = (totals[item.reason_id] || 0) + seconds;
                    total += seconds;
                    if (shift && shift.status === "open" && !item.ended_at
                        && (!active || itemStarted >= Date.parse(active.started_at))) active = item;
                });
                return {active: active, shift_total_seconds: total, reason_totals: totals};
            });
        }

        return {
            ready: ready,
            currentShift: function () {
                var shift = currentShift();
                if (!shift) return null;
                var projection = clone(shift);
                var refusal = openingRefusal(shift);
                if (refusal) {
                    if (projection.status === "open") projection.status = "unconfirmed";
                    projection.opening_refusal = String(refusal.code || "opening_refused");
                }
                return projection;
            },
            ensureImportedServerShift: function (value) { return withWrite(function () { return ensureImportedServerShift(value); }); },
            recordAndQueue: recordAndQueue,
            confirm: confirm,
            refuse: refuse,
            recoverDelivery: recoverDelivery,
            pendingEvents: function () {
                return ready().then(function () { return clone(pendingEntries().map(function (entry) { return entry.event; })); });
            },
            snapshot: snapshot,
            nextSequence: nextSequence,
            events: events,
            facts: facts,
            workContext: workContext,
            getEvent: getEvent,
            hourlyReport: hourlyReport,
            shiftSummary: shiftSummary,
            downtimeSummary: downtimeSummary,
            storageKind: storageKind
        };
    }

    root.createExcavatorLocalShiftLedger = createLedger;
    if (typeof module !== "undefined") module.exports = createLedger;
})(typeof window !== "undefined" ? window : globalThis);
