const assert = require('node:assert/strict');
const test = require('node:test');

const createLedger = require('../excavator-local-shift-v1.js');

function clone(value) {
    return JSON.parse(JSON.stringify(value));
}

function memoryAdapter(seed) {
    let value = seed ? clone(seed) : null;
    return {
        kind: 'memory',
        read: async () => value ? clone(value) : null,
        write: async (next) => { value = clone(next); },
        inspect: () => value ? clone(value) : null,
    };
}

function fakeIndexedDatabase() {
    const rows = new Map();
    let created = false;
    return {
        open() {
            const request = {};
            queueMicrotask(() => {
                const database = {
                    objectStoreNames: {contains: () => created},
                    createObjectStore() { created = true; },
                    transaction() {
                        const tx = {
                            objectStore() {
                                return {
                                    get(key) {
                                        const read = {};
                                        queueMicrotask(() => {
                                            read.result = rows.get(key) || undefined;
                                            if (read.onsuccess) read.onsuccess();
                                        });
                                        return read;
                                    },
                                    put(row) {
                                        rows.set(row.storage_id, clone(row));
                                        queueMicrotask(() => { if (tx.oncomplete) tx.oncomplete(); });
                                    },
                                };
                            },
                        };
                        return tx;
                    },
                };
                request.result = database;
                if (!created && request.onupgradeneeded) request.onupgradeneeded();
                if (request.onsuccess) request.onsuccess();
            });
            return request;
        },
    };
}

function fakeOutbox(options = {}) {
    const pending = new Map();
    const confirmed = [];
    let fail = Boolean(options.fail);
    return {
        queue: async (event) => {
            if (fail) throw new Error('queue unavailable');
            const existing = pending.get(event.event_id);
            if (existing) assert.deepEqual(existing, event);
            pending.set(event.event_id, clone(event));
            return Object.assign(clone(event), {sync_state: 'pending'});
        },
        confirmed: async () => clone(confirmed),
        confirm(event, result) {
            pending.delete(event.event_id);
            confirmed.push({event: clone(event), result: clone(result), confirmed_at: new Date().toISOString()});
        },
        setFail(value) { fail = value; },
        events: () => Array.from(pending.values()).map(clone),
    };
}

function create(options = {}) {
    return createLedger(Object.assign({
        adapter: memoryAdapter(),
        outbox: fakeOutbox(),
        accessId: 7,
        actorId: 12,
        roleCode: 'excavator_operator',
        deviceId: 'off-c1-device',
    }, options));
}

function opening(id = 'shift-local-1', sequence = 1, at = '2026-09-29T00:05:00.000Z') {
    return {
        event_id: id,
        event_type: 'excavator.shift.opened',
        format_version: 1,
        actor_id: 12,
        access_id: 7,
        role_code: 'excavator_operator',
        device_id: 'off-c1-device',
        local_shift_id: id,
        shift_id: 0,
        equipment_id: 7,
        occurred_at: at,
        sequence,
        depends_on: [],
        payload: {local_shift_id: id, excavator_id: 7, fuel: '3500', fuel_percent: '50', engine_hours: '1200'},
    };
}

function load(open, id, sequence, at, changes = {}) {
    const localTripId = `trip-${id}`;
    return {
        event_id: id,
        event_type: changes.event_type || 'excavator.trip.loaded',
        format_version: 1,
        actor_id: 12,
        access_id: 7,
        role_code: 'excavator_operator',
        device_id: 'off-c1-device',
        local_shift_id: open.local_shift_id,
        shift_id: 0,
        equipment_id: 7,
        local_trip_id: localTripId,
        occurred_at: at,
        sequence,
        depends_on: [open.event_id],
        payload: Object.assign({
            local_shift_id: open.local_shift_id,
            truck_id: sequence,
            truck_number: String(sequence),
            dump_point_id: 4,
            dump_point_name: 'Дробилка',
            local_fleet_code: 'belaz',
            local_volume_m3: '49.40',
        }, changes.payload || {}),
    };
}

test('OFF-01: open and first load are durable before any server response', async () => {
    const ledger = create();
    const open = opening();
    const first = load(open, 'load-1', 2, '2026-09-29T00:10:00.000Z');

    await ledger.recordAndQueue(open);
    await ledger.recordAndQueue(first);

    const current = ledger.currentShift();
    assert.equal(current.status, 'open');
    assert.equal(current.local_shift_id, open.event_id);
    assert.equal(current.server_shift_id, null);
    assert.equal((await ledger.facts()).length, 1);
    const report = await ledger.hourlyReport(null, Date.parse('2026-09-29T00:15:00.000Z'));
    assert.equal(report.hours[0].totals.trip_count, 1);
    assert.equal(report.hours[0].totals.volume_m3, 49.4);
});

test('OFF-02/OFF-03: a failed or lost transport write is recovered with the exact envelope', async () => {
    const adapter = memoryAdapter();
    const unavailable = fakeOutbox({fail: true});
    const first = create({adapter, outbox: unavailable});
    const open = opening();

    await first.recordAndQueue(open);
    assert.equal(first.currentShift().status, 'open');
    assert.equal(unavailable.events().length, 0);

    const restoredOutbox = fakeOutbox();
    const restarted = create({adapter, outbox: restoredOutbox});
    await restarted.ready();
    await restarted.recoverDelivery();

    assert.equal(restoredOutbox.events().length, 1);
    assert.deepEqual(restoredOutbox.events()[0], open);
    assert.equal(restarted.currentShift().opened_at, open.occurred_at);
});

test('lagging transport does not wait before saving two consecutive actions or reopening the ledger', async () => {
    const adapter = memoryAdapter();
    let finishQueue;
    let queuedFirst;
    const outbox = {
        queue: async (event, options) => {
            assert.equal(options.preserveOccurredAt, true);
            if (!queuedFirst) {
                queuedFirst = event;
                await new Promise(resolve => { finishQueue = resolve; });
            }
            return {sync_state: 'pending'};
        },
    };
    const ledger = create({adapter, outbox});
    const open = opening();
    await ledger.recordAndQueue(open);
    await ledger.recordAndQueue(load(open, 'load-while-queue-hangs', 2, '2026-09-29T00:10:00Z'));
    const restart = create({adapter});
    assert.deepEqual((await restart.events()).map(event => event.event_id), [open.event_id, 'load-while-queue-hangs']);
    assert.equal(restart.currentShift().status, 'open');
    finishQueue();
    await ledger.recoverDelivery();
});

test('two clients writing to the same ledger retain both actions and allocate distinct sequence numbers', async () => {
    const adapter = memoryAdapter();
    const first = create({adapter, outbox: null});
    const open = opening();
    await first.recordAndQueue(open);
    const second = create({adapter, outbox: null});
    await second.ready();
    const actionA = {...load(open, 'a', 2, '2026-09-29T00:10:00Z'), sequence: undefined};
    const actionB = {...load(open, 'b', 2, '2026-09-29T00:11:00Z'), sequence: undefined};
    const saved = await Promise.all([first.recordAndQueue(actionA), second.recordAndQueue(actionB)]);
    assert.ok(saved[0].sequence > open.sequence);
    assert.ok(saved[1].sequence > saved[0].sequence);
    const retry = await first.recordAndQueue(actionA);
    assert.equal(retry.sequence, saved[0].sequence);
    await assert.rejects(first.recordAndQueue({...actionA, payload: {local_shift_id: open.local_shift_id}}), /Локальный ID/);
    const restart = create({adapter, outbox: null});
    assert.deepEqual((await restart.events()).map(event => event.event_id), [open.event_id, 'a', 'b']);
});

test('receipts remove refused loads, count a shared trip once and honor a newer server snapshot', async () => {
    const adapter = memoryAdapter();
    const ledger = create({adapter, outbox: null});
    const open = opening();
    const until = Date.parse('2026-09-29T00:30:00Z');
    await ledger.recordAndQueue(open);
    const first = load(open, 'first', 2, '2026-09-29T00:09:00Z');
    const repeated = load(open, 'repeated', 3, '2026-09-29T00:10:00Z');
    const refused = load(open, 'refused', 4, '2026-09-29T00:11:00Z');
    for (const event of [first, repeated, refused]) await ledger.recordAndQueue(event);
    await ledger.confirm(first, {server_ids: {trip_id: 91}, version: 10});
    await ledger.confirm(repeated, {server_ids: {trip_id: 91}, version: 10, load_already_recorded: true});
    await ledger.refuse(refused, {status: 'conflict', code: 'test_refusal'});
    const restart = create({adapter, outbox: null});
    assert.equal((await restart.hourlyReport(null, until)).hours[0].totals.trip_count, 1);
    assert.equal((await restart.shiftSummary(null)).trip_count, 1);
    assert.equal((await restart.events()).length, 4);
    const snapshot = await create({outbox: null}).hourlyReport(null, until);
    snapshot.version = 11;
    assert.equal((await restart.hourlyReport(snapshot, until)).hours[0].totals.trip_count, 0);
    assert.equal((await restart.shiftSummary({version: 11, trip_count: 0})).trip_count, 0);
});

test('OFF-02/OFF-09: restart keeps the local shift usable while delivery storage is still unavailable', async () => {
    const adapter = memoryAdapter();
    const first = create({adapter, outbox: fakeOutbox({fail: true})});
    const open = opening('shift-awaiting-delivery');
    await first.recordAndQueue(open);

    const restarted = create({adapter, outbox: fakeOutbox({fail: true})});
    await restarted.ready();

    assert.equal(restarted.currentShift().local_shift_id, open.event_id);
    const snapshot = await restarted.snapshot();
    assert.equal(snapshot.shifts[0].events[0].delivery_state, 'awaiting_outbox');
    assert.deepEqual(snapshot.shifts[0].events[0].event, open);
});

test('OFF-04/OFF-05: 35 loads, cancellation, hour boundary and more than 200 receipts do not truncate facts', async (t) => {
    const ledger = create();
    const open = opening();
    const startedAt = process.hrtime.bigint();
    await ledger.recordAndQueue(open);
    for (let index = 0; index < 235; index += 1) {
        const minute = index % 60;
        const hour = index < 35 ? (index < 20 ? '00' : '01') : '03';
        const event = load(open, `load-${index}`, index + 2, `2026-09-29T${hour}:${String(minute).padStart(2, '0')}:00.000Z`, {
            payload: {local_volume_m3: index === 2 ? '' : '49.40'},
        });
        await ledger.recordAndQueue(event);
        if (index === 0) await ledger.recordAndQueue(event);
    }
    const cancel = {
        event_id: 'cancel-1', event_type: 'excavator.trip.loaded.cancelled', format_version: 1,
        actor_id: 12, access_id: 7, role_code: 'excavator_operator', device_id: 'off-c1-device',
        local_shift_id: open.local_shift_id, shift_id: 0, equipment_id: 7,
        local_trip_id: 'trip-load-1', occurred_at: '2026-09-29T01:20:00.000Z', sequence: 500,
        depends_on: ['load-1'], payload: {local_shift_id: open.local_shift_id, source_load_event_id: 'load-1'},
    };
    await ledger.recordAndQueue(cancel);

    const facts = await ledger.facts();
    assert.equal(facts.length, 235);
    assert.equal(facts.filter((fact) => fact.cancelled).length, 1);
    const report = await ledger.hourlyReport(null, Date.parse('2026-09-29T01:30:00.000Z'));
    assert.equal(report.hours[0].totals.trip_count, 10);
    assert.equal(report.hours[1].totals.trip_count, 19);
    assert.equal(report.hours[1].unknown_volume_trip_count, 1);
    const shiftSummary = await ledger.shiftSummary(null);
    assert.equal(shiftSummary.trip_count, 234);
    assert.equal(shiftSummary.unknown_volume_trip_count, 1);
    assert.ok(Math.abs(shiftSummary.volume_m3 - (233 * 49.4)) < 0.001);
    const elapsedMs = Number(process.hrtime.bigint() - startedAt) / 1e6;
    t.diagnostic(`235 durable loads plus cancellation: ${elapsedMs.toFixed(1)} ms in Node memory adapter`);
    assert.ok(elapsedMs < 5000, `local write path took ${elapsedMs.toFixed(1)} ms`);
});

test('OFF-04/OFF-07: a controlled full shift across midnight retains separate hourly and shift totals', async () => {
    const ledger = create();
    const open = opening('night-shift', 1, '2026-09-29T09:00:00.000Z');
    await ledger.recordAndQueue(open);
    await ledger.recordAndQueue(load(open, 'before-midnight', 2, '2026-09-29T14:59:00.000Z'));
    await ledger.recordAndQueue(load(open, 'after-midnight', 3, '2026-09-29T15:01:00.000Z'));
    await ledger.recordAndQueue({
        event_id: 'night-shift-close', event_type: 'excavator.shift.closed', format_version: 1,
        actor_id: 12, access_id: 7, role_code: 'excavator_operator', device_id: 'off-c1-device',
        local_shift_id: open.local_shift_id, shift_id: 0, equipment_id: 7,
        occurred_at: '2026-09-29T21:00:00.000Z', sequence: 4,
        depends_on: ['after-midnight'],
        payload: {local_shift_id: open.local_shift_id, fuel: '3300', engine_hours: '1212'},
    });

    const restarted = create({adapter: memoryAdapter(await ledger.snapshot()), outbox: fakeOutbox()});
    await restarted.ready();
    const summary = await restarted.shiftSummary(null, open.local_shift_id);
    const report = await restarted.hourlyReport(null, Date.parse('2026-09-29T15:30:00.000Z'), open.local_shift_id);

    assert.equal(summary.trip_count, 2);
    assert.equal(summary.volume_m3, 98.8);
    assert.equal(report.hours[0].totals.trip_count, 1);
    assert.equal(report.hours[1].totals.trip_count, 1);
    assert.equal((await restarted.snapshot()).shifts[0].status, 'closed');
});

test('OFF-06: a free-bucket load remains a fact independently of card TTL', async () => {
    const ledger = create();
    const open = opening();
    await ledger.recordAndQueue(open);
    const first = load(open, 'free-load-1', 2, '2026-09-29T00:10:00.000Z', {event_type: 'excavator.free_bucket.loaded'});
    await ledger.recordAndQueue(first);

    const restarted = create({adapter: memoryAdapter(await ledger.snapshot()), outbox: fakeOutbox()});
    await restarted.ready();

    assert.equal((await restarted.facts()).length, 1);
    assert.equal((await restarted.facts())[0].event_id, first.event_id);
});

test('OFF-07: a pending close does not mix two consecutive local shifts', async () => {
    const ledger = create();
    const first = opening('shift-a', 1, '2026-09-29T00:00:00.000Z');
    await ledger.recordAndQueue(first);
    await ledger.recordAndQueue(load(first, 'load-a', 2, '2026-09-29T00:10:00.000Z'));
    await ledger.recordAndQueue({
        event_id: 'close-a', event_type: 'excavator.shift.closed', format_version: 1,
        actor_id: 12, access_id: 7, role_code: 'excavator_operator', device_id: 'off-c1-device',
        local_shift_id: 'shift-a', shift_id: 0, equipment_id: 7, occurred_at: '2026-09-29T01:00:00.000Z',
        sequence: 3, depends_on: ['load-a'], payload: {local_shift_id: 'shift-a', fuel: '3400', engine_hours: '1201'},
    });
    const second = opening('shift-b', 4, '2026-09-29T01:01:00.000Z');
    await ledger.recordAndQueue(second);
    await ledger.recordAndQueue(load(second, 'load-b', 5, '2026-09-29T01:10:00.000Z'));

    const snapshot = await ledger.snapshot();
    assert.equal(snapshot.shifts.length, 2);
    assert.equal(snapshot.shifts[0].status, 'closed');
    assert.equal(snapshot.shifts[0].events.filter((entry) => entry.event.event_type.includes('.loaded')).length, 1);
    assert.equal(snapshot.shifts[1].status, 'open');
    assert.equal((await ledger.facts('shift-b')).length, 1);
});

test('OFF-08: receipt mapping does not remove facts and covering server projection does not double count', async () => {
    const outbox = fakeOutbox();
    const ledger = create({outbox});
    const open = opening();
    const fact = load(open, 'load-covered', 2, '2026-09-29T00:10:00.000Z');
    await ledger.recordAndQueue(open);
    await ledger.recordAndQueue(fact);
    await ledger.confirm(open, {server_ids: {shift_id: 81}, effective_occurred_at: open.occurred_at});
    await ledger.confirm(fact, {server_ids: {trip_id: 901, shift_id: 81}});

    const server = await ledger.hourlyReport(null, Date.parse('2026-09-29T00:15:00.000Z'));
    server.hours[0].rows = [{dump_point_id: 4, dump_point: 'Дробилка', belaz: 1, nhl: 0}];
    server.hours[0].totals = {belaz: 1, nhl: 0, trip_count: 1, volume_m3: '49.40'};
    server.hours[0].source_trip_count = 1;
    server.hours[0].source_trip_ids = [901];
    server.hours[0].is_empty = false;
    const merged = await ledger.hourlyReport(server, Date.parse('2026-09-29T00:15:00.000Z'));
    const shiftSummary = await ledger.shiftSummary({
        trip_count: 1,
        volume_m3: '49.40',
        source_trip_ids: [901],
    });

    assert.equal(ledger.currentShift().server_shift_id, 81);
    assert.equal((await ledger.facts()).length, 1);
    assert.equal(merged.hours[0].totals.trip_count, 1);
    assert.equal(merged.hours[0].totals.volume_m3, '49.40');
    assert.equal(shiftSummary.trip_count, 1);
    assert.equal(shiftSummary.volume_m3, 49.4);
});

test('OFF-09: IndexedDB failure falls back, both storages unavailable reject without false success', async () => {
    const values = new Map();
    const storage = {
        getItem: (key) => values.has(key) ? values.get(key) : null,
        setItem: (key, value) => values.set(key, String(value)),
    };
    const brokenIndexedDB = {open() { throw new Error('idb blocked'); }};
    const fallback = createLedger({
        indexedDB: brokenIndexedDB, localStorage: storage, outbox: fakeOutbox(),
        accessId: 7, actorId: 12, roleCode: 'excavator_operator', deviceId: 'off-c1-device',
    });
    await fallback.ready();
    assert.equal(await fallback.storageKind(), 'localStorage');
    await fallback.recordAndQueue(opening());

    const unavailable = createLedger({
        indexedDB: brokenIndexedDB,
        localStorage: {getItem() { throw new Error('blocked'); }, setItem() { throw new Error('blocked'); }},
        outbox: fakeOutbox(), accessId: 8, actorId: 12, roleCode: 'excavator_operator', deviceId: 'off-c1-device',
    });
    await assert.rejects(unavailable.ready(), /хранилище недоступно/i);
});

test('a cancellation of a previously confirmed trip updates both cached reports exactly once', async () => {
    const adapter = memoryAdapter();
    const ledger = create({adapter});
    const open = opening();
    const recorded = load(open, 'confirmed-load', 2, '2026-09-29T00:10:00.000Z');
    await ledger.recordAndQueue(open);
    await ledger.recordAndQueue(recorded);
    await ledger.confirm(recorded, {server_ids: {trip_id: 901, shift_id: 81}});
    const capturedAt = Date.parse('2026-09-29T00:25:00.000Z');
    const server = await ledger.hourlyReport(null, capturedAt);
    Object.assign(server.hours[0], {
        rows: [{dump_point_id: 4, dump_point: 'Дробилка', belaz: 2, nhl: 0}],
        totals: {belaz: 2, nhl: 0, trip_count: 2, volume_m3: 89.4},
        source_trip_count: 2,
        source_trip_ids: [901, 902],
        source_event_ids: [recorded.event_id],
        source_trip_facts: [
            {server_trip_id: 901, event_id: recorded.event_id, dump_point_id: 4, fleet_code: 'belaz', volume_m3: '49.4'},
            {server_trip_id: 902, dump_point_id: 4, fleet_code: 'belaz', volume_m3: '40'},
        ],
    });
    const cancel = Object.assign(
        load(open, 'cancel-confirmed', 3, '2026-09-29T00:20:00.000Z', {event_type: 'excavator.trip.loaded.cancelled'}),
        {trip_id: 901, local_trip_id: null},
    );
    await ledger.recordAndQueue(cancel);
    const restarted = create({adapter});
    const hour = (await restarted.hourlyReport(server, capturedAt)).hours[0];
    const summary = await restarted.shiftSummary({
        trip_count: 2,
        volume_m3: '89.4',
        source_trip_ids: [901, 902],
        source_trip_volumes_m3: {901: '49.4', 902: '40'},
    });
    assert.equal(hour.totals.trip_count, 1);
    assert.equal(hour.rows[0].belaz, 1);
    assert.ok(Math.abs(hour.totals.volume_m3 - 40) < 1e-9);
    assert.equal(summary.trip_count, 1);
    assert.ok(Math.abs(summary.volume_m3 - 40) < 1e-9);
});

test('named downtime replaces the cached active reason and survives restart across an hour boundary', async () => {
    const adapter = memoryAdapter();
    const ledger = create({adapter});
    const open = opening();
    await ledger.recordAndQueue(open);
    const capturedAt = Date.parse('2026-09-29T01:06:00.000Z');
    const cachedAt = Date.parse('2026-09-29T00:50:00.000Z');
    const cached = await ledger.hourlyReport(null, cachedAt);
    const cachedInterval = {id: 55, reason_id: 3, reason: 'Ожидание самосвалов', started_at: '2026-09-29T00:40:00.000Z'};
    cached.hours[0].downtime_intervals = [cachedInterval];

    const start = {...open,
        event_id: 'start-fuel', event_type: 'excavator.downtime.started', sequence: 2,
        occurred_at: '2026-09-29T00:58:00.000Z', payload: {
            local_shift_id: open.local_shift_id, reason_id: 4, reason_name: 'Заправка',
        },
    };
    const finish = {...start,
        event_id: 'end-fuel', event_type: 'excavator.downtime.ended', sequence: 3,
        occurred_at: '2026-09-29T01:03:00.000Z', local_downtime_id: start.event_id,
    };
    await ledger.recordAndQueue(start);
    await ledger.recordAndQueue(finish);

    const restarted = create({adapter});
    const summary = await restarted.downtimeSummary([cachedInterval], capturedAt);
    assert.equal(summary.active, null);
    assert.deepEqual(summary.reason_totals, {3: 1080, 4: 300});
    assert.equal(summary.shift_total_seconds, 1380);
    const report = await restarted.hourlyReport(cached, capturedAt);
    assert.deepEqual(report.hours.map(hour => hour.downtimes.total_seconds), [180, 1200]);
    assert.equal(report.hours[0].downtimes.rows[0].reason, 'Заправка');
});

test('existing pending downtime contributes to the imported shift without changing its envelope', async () => {
    const ledger = create();
    await ledger.ensureImportedServerShift({id: 81, equipment_id: 7, opened_at: '2026-09-29T00:05:00.000Z'});
    const pending = [{
        event_id: 'prior-app-downtime', sequence: 10, shift_id: 81, sync_state: 'pending',
        event_type: 'excavator.downtime.started', occurred_at: '2026-09-29T00:11:00.000Z',
        payload: {reason_id: 4, reason_name: 'Заправка'},
    }];
    const original = clone(pending);
    const totals = await ledger.downtimeSummary([], Date.parse('2026-09-29T00:13:00.000Z'), pending);
    assert.equal(totals.shift_total_seconds, 120);
    assert.equal(totals.active.id, pending[0].event_id);
    assert.deepEqual(pending, original);
    assert.deepEqual(await ledger.events(), []);
});

test('a confirmed automatic transfer uses the same interval as the server report', async () => {
    const ledger = create();
    const open = opening();
    await ledger.recordAndQueue(open);
    const transfer = {...open,
        event_id: 'changed-face-transfer', event_type: 'excavator.work_context.changed', sequence: 2,
        occurred_at: '2026-09-29T00:12:00.000Z', payload: {
            local_shift_id: open.local_shift_id, automatic_downtime_reason_id: 7,
            automatic_downtime_reason_name: 'Перегон',
        },
    };
    await ledger.recordAndQueue(transfer);
    await ledger.confirm(transfer, {server_ids: {shift_id: 81, downtime_event_id: 91}});
    const until = Date.parse('2026-09-29T00:14:00.000Z');
    const summary = await ledger.downtimeSummary([
        {id: 91, reason_id: 7, started_at: transfer.occurred_at},
    ], until);
    assert.equal(summary.shift_total_seconds, 120);
    assert.equal(summary.active.id, 91);
});

test('OFF-09: successful IndexedDB writes are mirrored for a later fallback-only restart', async () => {
    const values = new Map();
    const storage = {
        getItem: (key) => values.has(key) ? values.get(key) : null,
        setItem: (key, value) => values.set(key, String(value)),
    };
    const first = createLedger({
        indexedDB: fakeIndexedDatabase(), localStorage: storage, outbox: fakeOutbox(),
        accessId: 7, actorId: 12, roleCode: 'excavator_operator', deviceId: 'off-c1-device',
    });
    await first.ready();
    await first.recordAndQueue(opening());
    assert.equal(await first.storageKind(), 'indexedDB+localStorage-fallback');

    const restarted = createLedger({
        indexedDB: {open() { throw new Error('idb unavailable after restart'); }},
        localStorage: storage, outbox: fakeOutbox(),
        accessId: 7, actorId: 12, roleCode: 'excavator_operator', deviceId: 'off-c1-device',
    });
    await restarted.ready();

    assert.equal(await restarted.storageKind(), 'localStorage');
    assert.equal(restarted.currentShift().local_shift_id, 'shift-local-1');
});

test('OFF-10: another identity cannot open the stored ledger', async () => {
    const adapter = memoryAdapter();
    const first = create({adapter});
    await first.recordAndQueue(opening());
    const other = createLedger({
        adapter, outbox: fakeOutbox(), accessId: 8, actorId: 99,
        roleCode: 'excavator_operator', deviceId: 'other-device',
    });
    await other.ready();
    assert.equal(other.currentShift(), null);
    assert.equal((await other.snapshot()).shifts.length, 0);
});

test('OFF-08: a stale server shift cannot replace a newer unmapped local shift', async () => {
    const adapter = memoryAdapter();
    const outbox = fakeOutbox();
    const ledger = create({adapter, outbox});
    const open = opening('local-shift-newer');

    await ledger.recordAndQueue(open);
    await ledger.ensureImportedServerShift({
        id: 998,
        equipment_id: open.equipment_id,
        opened_at: '2026-09-28T20:00:00.000Z',
    });

    const current = ledger.currentShift();
    assert.equal(current.local_shift_id, open.event_id);
    assert.equal(current.server_shift_id, null);
    assert.equal((await ledger.snapshot()).shifts.length, 1);
});

test('OFF-C1-R1 C2: a stale cached hour is rebased and includes the next durable load', async () => {
    const ledger = create();
    const open = opening('rebased-shift', 1, '2026-09-29T00:00:00.000Z');
    await ledger.recordAndQueue(open);
    const cached = await ledger.hourlyReport(null, Date.parse('2026-09-29T00:05:00.000Z'));
    await ledger.recordAndQueue(load(open, 'rebased-load', 2, '2026-09-29T00:06:00.000Z'));

    const report = await ledger.hourlyReport(cached, Date.parse('2026-09-29T00:15:00.000Z'));

    assert.equal(report.hours[0].period.start, '2026-09-29T00:00:00.000Z');
    assert.equal(report.hours[0].totals.trip_count, 1);
    assert.equal(report.hours[0].totals.volume_m3, 49.4);
});

test('OFF-C1-R1 C2: server source event evidence prevents a lost receipt from doubling a fact', async () => {
    const ledger = create();
    const open = opening('lost-receipt-shift', 1, '2026-09-29T00:00:00.000Z');
    const fact = load(open, 'lost-receipt-load', 2, '2026-09-29T00:06:00.000Z');
    await ledger.recordAndQueue(open);
    await ledger.recordAndQueue(fact);
    const server = await ledger.hourlyReport(null, Date.parse('2026-09-29T00:15:00.000Z'));
    server.hours[0].rows = [{dump_point_id: 4, dump_point: 'Дробилка', belaz: 1, nhl: 0}];
    server.hours[0].totals = {belaz: 1, nhl: 0, trip_count: 1, volume_m3: '49.40'};
    server.hours[0].source_trip_count = 1;
    server.hours[0].source_trip_ids = [901];
    server.hours[0].source_event_ids = [fact.event_id];
    server.hours[0].is_empty = false;

    const hourly = await ledger.hourlyReport(server, Date.parse('2026-09-29T00:15:00.000Z'));
    const summary = await ledger.shiftSummary({
        trip_count: 1,
        volume_m3: '49.40',
        source_trip_ids: [901],
        source_event_ids: [fact.event_id],
    });

    assert.equal(hourly.hours[0].totals.trip_count, 1);
    assert.equal(summary.trip_count, 1);
    assert.equal((await ledger.facts()).length, 1);
});

test('OFF-C1-R1 C4: a failed durable write rolls back memory and transport failure keeps ledger usable', async () => {
    const failingAdapter = {
        kind: 'failing',
        read: async () => null,
        write: async () => { throw new Error('quota exceeded'); },
    };
    const unsaved = create({adapter: failingAdapter});
    await unsaved.ready();
    await assert.rejects(unsaved.recordAndQueue(opening('unsaved-open')), /quota exceeded/);
    assert.equal(unsaved.currentShift(), null);

    const adapter = memoryAdapter();
    const first = create({adapter, outbox: fakeOutbox({fail: true})});
    await first.recordAndQueue(opening('transport-independent-open'));
    const restarted = create({
        adapter,
        outbox: {
            confirmed: async () => { throw new Error('transport receipt db unavailable'); },
            queue: async () => { throw new Error('transport queue db unavailable'); },
        },
    });
    await restarted.ready();
    assert.equal(restarted.currentShift().local_shift_id, 'transport-independent-open');
});

test('OFF-C1-R1 C8: face context is durable, restart-safe and remains bound to its shift', async () => {
    const adapter = memoryAdapter();
    const first = create({adapter});
    const open = opening('face-context-shift');
    const context = {
        event_id: 'face-context-event', event_type: 'excavator.work_context.changed', format_version: 1,
        actor_id: 12, access_id: 7, role_code: 'excavator_operator', device_id: 'off-c1-device',
        local_shift_id: open.local_shift_id, shift_id: 0, equipment_id: 7,
        occurred_at: '2026-09-29T00:06:00.000Z', sequence: 2, depends_on: [open.event_id],
        payload: {
            local_shift_id: open.local_shift_id,
            rock_type_id: 9,
            dump_point_ids: [4, 5],
            loading_horizon: '777',
            loading_block: '8',
        },
    };
    await first.recordAndQueue(open);
    await first.recordAndQueue(context);

    const restarted = create({adapter, outbox: fakeOutbox()});
    await restarted.ready();
    assert.deepEqual(await restarted.workContext(open.local_shift_id), context.payload);
    assert.deepEqual((await restarted.events()).map((event) => event.event_id), [open.event_id, context.event_id]);
    assert.equal(await restarted.nextSequence(), 3);
});

test('a refused opening is unconfirmed after restart and the same receipt restores its queue', async () => {
    const adapter = memoryAdapter();
    const outbox = fakeOutbox();
    const first = create({adapter, outbox});
    const open = opening('first-rejected-opening');
    const pending = load(open, 'queued-after-start', 2, '2026-09-29T00:10:00.000Z');

    await first.recordAndQueue(open);
    await first.recordAndQueue(pending);
    await first.refuse(open, {status: 'conflict', code: 'assignment_not_available'});

    const restored = create({adapter, outbox});
    await restored.ready();
    assert.equal(restored.currentShift().status, 'unconfirmed');
    assert.equal(restored.currentShift().opening_refusal, 'assignment_not_available');
    assert.equal(restored.currentShift().server_shift_id, null);
    assert.deepEqual((await restored.pendingEvents()).map(event => event.event_id), [pending.event_id]);

    await restored.confirm(open, {
        status: 'deduplicated', server_ids: {shift_id: 501, equipment_id: 7},
        opened_at: open.occurred_at, version: 74,
    });
    const recovered = restored.currentShift();
    assert.equal(recovered.status, 'open');
    assert.equal(recovered.opening_refusal, undefined);
    assert.equal(recovered.local_shift_id, open.event_id);
    assert.equal(recovered.server_shift_id, 501);
    assert.equal(recovered.opened_at, open.occurred_at);
    assert.deepEqual((await restored.pendingEvents()).map(event => event.event_id), [pending.event_id]);
});

test('a hard refusal does not block a fresh opening or attach its queued facts to it', async () => {
    const ledger = create();
    const rejected = opening('old-rejected-opening');
    const oldAction = load(rejected, 'old-action-kept', 2, '2026-09-29T00:10:00.000Z');
    await ledger.recordAndQueue(rejected);
    await ledger.recordAndQueue(oldAction);
    await ledger.refuse(rejected, {status: 'conflict', code: 'opening_reconciliation_unavailable'});

    const replacement = opening('another-opening', 3, '2026-09-29T00:20:00.000Z');
    await ledger.recordAndQueue(replacement);
    assert.equal(ledger.currentShift().local_shift_id, replacement.event_id);
    assert.equal(ledger.currentShift().status, 'open');
    assert.equal((await ledger.snapshot()).shifts.length, 2);
    assert.equal((await ledger.getEvent(oldAction.event_id)).local_shift_id, rejected.event_id);
});

test('dump counters survive offline restart, lost replies and replay for both load paths', async () => {
    const adapter = memoryAdapter();
    const ledger = create({adapter});
    const open = opening();
    const face = {rockTypeId: '5', loadingHorizon: '125', loadingBlock: '4'};
    const payload = {rock_type_id: 5, loading_horizon: '125', loading_block: '4', dump_point_id: 4};
    const normal = load(open, 'normal', 2, open.occurred_at, {payload});
    const bucket = load(open, 'bucket', 3, open.occurred_at, {payload, event_type: 'excavator.free_bucket.loaded'});
    const counts = async (storage, projection) => (await storage.shiftSummary(projection, null, face)).dump_counts;
    await ledger.recordAndQueue(open);
    await ledger.recordAndQueue(normal);
    assert.deepEqual(await counts(ledger, null), {4: 1});
    await ledger.recordAndQueue(bucket);
    const restarted = create({adapter});
    assert.deepEqual(await counts(restarted, null), {4: 2});
    const server = {
        version: 3, trip_count: 2, source_trip_ids: [71, 72], source_event_ids: ['normal', 'bucket'],
        source_trip_volumes_m3: {71: '49.4', 72: '49.4'},
        dump_groups: [{...payload, trip_ids: [71, 72]}],
    };
    // A snapshot can arrive before either receipt, or after both.
    assert.deepEqual(await counts(restarted, server), {4: 2});
    for (const [event, id] of [[normal, 71], [bucket, 72]]) {
        const receipt = {status: 'accepted', server_ids: {trip_id: id}, version: 3};
        await restarted.confirm(event, receipt);
        await restarted.confirm(event, {...receipt, status: 'deduplicated'});
        assert.deepEqual(await counts(restarted, server), {4: 2});
        assert.deepEqual(await counts(restarted, {version: 2, dump_groups: []}), {4: 2});
    }
    assert.deepEqual(await counts(restarted, {...server, source_event_ids: []}), {4: 2});
    const cancel = {...load(open, 'undo', 4, open.occurred_at), trip_id: 72,
        event_type: 'excavator.trip.loaded.cancelled', payload: {source_load_event_id: 'bucket'}};
    await restarted.recordAndQueue(cancel);
    assert.deepEqual(await counts(restarted, server), {4: 1});
    assert.deepEqual(await counts(restarted, null), {4: 1});
    await restarted.refuse(cancel, {status: 'conflict'});
    assert.deepEqual(await counts(restarted, server), {4: 2});
});

test('dump counts are scoped to applied face, rock, dump and shift, with rejected loads excluded', async () => {
    const ledger = create({adapter: memoryAdapter()});
    const open = opening();
    const face = {rockTypeId: '5', loadingHorizon: '125', loadingBlock: '4'};
    const payload = {rock_type_id: '5', loading_horizon: '125', loading_block: '4', dump_point_id: 4};
    const snapshot = {trip_count: 2, source_trip_ids: [1, 2], dump_groups: [
        {...payload, trip_ids: [1]}, {...payload, dump_point_id: 8, loading_point: 'P', trip_ids: [2]},
    ]};
    await ledger.recordAndQueue(open);
    for (const [idx, changes] of [{}, {dump_point_id: 7}, {rock_type_id: '6'}, {loading_block: '8'},
        {loading_horizon: '70'}, {loading_point: 'P'}, {loading_point: 'Q'}].entries()) {
        await ledger.recordAndQueue(load(open, 'load-' + idx, idx + 2, open.occurred_at, {payload: {...payload, ...changes}}));
    }
    const rejected = load(open, 'invalid', 10, open.occurred_at, {payload});
    await ledger.recordAndQueue(rejected);
    await ledger.refuse(rejected, {status: 'invalid'});
    const current = await ledger.shiftSummary(snapshot, null, face);
    assert.equal(current.trip_count, 9);
    assert.deepEqual(current.dump_counts, {4: 2, 7: 1});
    assert.deepEqual((await ledger.shiftSummary(snapshot, null, {...face, loadingPoint: 'P'})).dump_counts, {4: 1, 8: 1});
    assert.deepEqual((await ledger.shiftSummary(snapshot, null, {...face, rockTypeId: '6'})).dump_counts, {4: 1});
    assert.deepEqual((await ledger.shiftSummary(null, 'another-shift', face)).dump_counts, {});
});
