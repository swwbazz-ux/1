const test = require('node:test');
const assert = require('node:assert/strict');
const createOutbox = require('../excavator-field-outbox-v1.js');

function storage() {
    const values = new Map();
    return {
        getItem: key => values.has(key) ? values.get(key) : null,
        setItem: (key, value) => values.set(key, value),
        removeItem: key => values.delete(key),
    };
}

function fakeIndexedDB() {
    const records = new Map();
    let created = false;
    const copy = value => value == null ? value : JSON.parse(JSON.stringify(value));
    function requestResult(value) {
        const request = {};
        queueMicrotask(() => {
            request.result = copy(value);
            if (request.onsuccess) request.onsuccess();
        });
        return request;
    }
    function objectStore() {
        return {
            createIndex() {},
            index: () => ({
                getAll: queueKey => requestResult([...records.values()].filter(record => record.queue_key === queueKey)),
            }),
            get: key => requestResult(records.get(key)),
            put: record => { records.set(record.storage_id, copy(record)); },
            delete: key => { records.delete(key); },
        };
    }
    const db = {
        objectStoreNames: {contains: () => created},
        createObjectStore: () => { created = true; return objectStore(); },
        transaction: () => {
            const tx = {objectStore};
            queueMicrotask(() => queueMicrotask(() => { if (tx.oncomplete) tx.oncomplete(); }));
            return tx;
        },
    };
    return {
        open: () => {
            const request = {};
            queueMicrotask(() => {
                request.result = db;
                if (!created && request.onupgradeneeded) request.onupgradeneeded();
                if (request.onsuccess) request.onsuccess();
            });
            return request;
        },
    };
}

function loadEvent(id, sequence = 1) {
    return {
        event_id: id,
        event_type: 'excavator.trip.loaded',
        format_version: 1,
        occurred_at: '2026-09-13T10:00:00.000Z',
        sequence,
        depends_on: [],
        local_trip_id: 'local-' + id,
        payload: {truck_id: 63, excavator_id: 5, dump_point_id: 2},
    };
}

function accepted(event) {
    return {
        event_id: event.event_id,
        status: 'accepted',
        server_ids: {trip_id: 100 + Number(event.sequence || 0)},
    };
}

function downtimeEvent(id, type, sequence) {
    return {
        event_id: id,
        event_type: type,
        format_version: 1,
        occurred_at: '2026-09-13T10:00:00.000Z',
        sequence,
        depends_on: [],
        actor_id: 17,
        access_id: 7,
        role_code: 'excavator_operator',
        device_id: 'device-1',
        shift_id: 31,
        equipment_id: 5,
        trip_id: null,
        local_trip_id: null,
        local_downtime_id: null,
        payload: {},
    };
}

test('a recreated IndexedDB restores the ordered excavator queue without replaying confirmations', async () => {
    const localStorage = storage();
    const make = (queueKey='access-7') => createOutbox({localStorage, queueKey, indexedDB:fakeIndexedDB(),
        send:async events=>({results:events.map(accepted)})});
    const first = make();
    await first.ready();
    await first.queue({...loadEvent('face',4), event_type:'excavator.work_context.changed'});
    await first.queue({...loadEvent('load',5), depends_on:['face']});
    assert.deepEqual(await make('other').ready(), []);
    const next = make();
    assert.deepEqual((await next.ready()).map(e=>[e.event_id,e.sequence,e.depends_on]),
        [['face',4,[]],['load',5,['face']]]);
    await next.retryNow();
    assert.deepEqual(await next.pending(), []);
    assert.deepEqual(await make().ready(), []);
});

test('a quota failure keeps the prior event and the journal never copies a confirmation token', async () => {
    const localStorage = storage(), indexedDB = fakeIndexedDB();
    const options = {localStorage,indexedDB,queueKey:'quota',send:async events=>({results:events.map(e=>({
        event_id:e.event_id,status:'conflict',code:'confirmation_required',confirmation_token:'private-challenge'
    }))})};
    const box = createOutbox(options);
    await box.ready();
    await box.queue(downtimeEvent('close','excavator.shift.closed',1));
    await box.flush();
    assert.doesNotMatch(localStorage.getItem('excavator-field-journal-v2:quota'), /private-challenge/);
    const set = localStorage.setItem;
    localStorage.setItem = () => {throw new DOMException('quota', 'QuotaExceededError');};
    await assert.rejects(box.queue(loadEvent('two',2)), /Недостаточно места/);
    localStorage.setItem = set;
    assert.deepEqual((await box.pending()).map(e=>e.event_id), ['close']);
    const recovered = createOutbox({...options,indexedDB:fakeIndexedDB()});
    assert.deepEqual((await recovered.ready()).map(e=>e.event_id), ['close']);
});

test('durable event survives a failed send and a new outbox instance', async () => {
    const local = storage();
    const first = createOutbox({
        localStorage: local,
        queueKey: 'access-7',
        send: async () => { throw new Error('offline'); },
    });
    await first.queue(loadEvent('one'));
    await first.flush();
    assert.equal((await first.pending()).length, 1);

    let received;
    const restarted = createOutbox({
        localStorage: local,
        queueKey: 'access-7',
        send: async events => {
            received = events;
            return {ok: true, results: events.map(accepted)};
        },
    });
    const restored = await restarted.ready();
    assert.equal(restored[0].event_id, 'one');
    await restarted.retryNow();
    assert.equal(received[0].occurred_at, '2026-09-13T10:00:00.000Z');
    assert.deepEqual(await restarted.pending(), []);
});

test('a client shell update and offline reopen preserve a nonempty queue', async () => {
    const local = storage();
    const beforeUpdate = createOutbox({
        localStorage: local,
        queueKey: 'access-7',
        send: async () => { throw new Error('offline'); },
    });
    await beforeUpdate.queue(loadEvent('kept-through-update'));

    const afterUpdate = createOutbox({
        localStorage: local,
        queueKey: 'access-7',
        send: async () => { throw new Error('still offline'); },
    });
    const restored = await afterUpdate.ready();
    assert.equal(restored.length, 1);
    assert.equal(restored[0].event_id, 'kept-through-update');
    assert.equal(restored[0].sync_state, 'pending');
});

test('missing legacy sequence cannot move a restarted IndexedDB queue backwards', async () => {
    const indexedDB = fakeIndexedDB();
    const beforeRestart = createOutbox({
        indexedDB,
        localStorage: storage(),
        queueKey: 'access-7',
        send: async events => ({ok: true, results: events.map(accepted)}),
    });
    await beforeRestart.ready();
    await beforeRestart.queue(loadEvent('first', 41));

    const afterRestart = createOutbox({
        indexedDB,
        localStorage: storage(),
        queueKey: 'access-7',
        send: async events => ({ok: true, results: events.map(accepted)}),
    });
    const restored = await afterRestart.ready();
    assert.equal(restored[0].sequence, 41);
    const nextSequence = await afterRestart.allocateSequence();
    assert.equal(nextSequence, 42);
    const second = loadEvent('second', nextSequence);
    second.depends_on = ['first'];
    await afterRestart.queue(second);
    assert.deepEqual((await afterRestart.pending()).map(event => [event.event_id, event.sequence]), [
        ['first', 41],
        ['second', 42],
    ]);
    await afterRestart.flush();
    assert.equal(await afterRestart.allocateSequence(), 43);
});

test('same event id is idempotent only for an identical immutable wire event', async () => {
    const box = createOutbox({localStorage: storage(), queueKey: 'access-7', send: async () => ({})});
    const original = {
        ...loadEvent('same'),
        actor_id: 17,
        access_id: 7,
        role_code: 'excavator_operator',
        device_id: 'device-1',
        shift_id: 31,
        equipment_id: 5,
        trip_id: null,
    };
    await box.queue(original);
    const reorderedPayload = {
        ...original,
        payload: {dump_point_id: 2, excavator_id: 5, truck_id: 63},
    };
    assert.equal((await box.queue(reorderedPayload)).event_id, 'same');
    await assert.rejects(
        box.queue({...original, actor_id: 18}),
        /идентификатор события уже занят/i
    );
    await assert.rejects(
        box.queue({...original, payload: {...original.payload, dump_point_id: 9}}),
        /идентификатор события уже занят/i
    );
    assert.equal((await box.pending()).length, 1);
});

test('sequential loads retain order and dependency in one batch', async () => {
    const sent = [];
    const box = createOutbox({
        localStorage: storage(),
        queueKey: 'access-7',
        send: async events => {
            sent.push(events);
            return {ok: true, results: events.map(accepted)};
        },
    });
    const first = loadEvent('first', 10);
    const second = loadEvent('second', 11);
    second.depends_on = ['first'];
    second.payload.expected_open_trip_local_id = first.local_trip_id;
    await box.queue(second);
    await box.queue(first);
    await box.flush();
    assert.deepEqual(sent[0].map(event => event.event_id), ['first', 'second']);
    assert.deepEqual(sent[0][1].depends_on, ['first']);
    assert.equal(sent[0][1].payload.expected_open_trip_local_id, 'local-first');
    assert.equal('sync_state' in sent[0][0], false);
    assert.equal('attempt_count' in sent[0][0], false);
    assert.equal('next_retry_at' in sent[0][0], false);
});

test('offline downtime start and close share the exact local reference before sync', async () => {
    const sent = [];
    const box = createOutbox({
        localStorage: storage(),
        queueKey: 'access-7',
        send: async events => {
            sent.push(events);
            return {ok: true, results: events.map(event => ({
                event_id: event.event_id,
                status: 'accepted',
                server_ids: {downtime_event_id: 501},
            }))};
        },
    });
    const started = downtimeEvent('downtime-start', 'excavator.downtime.started', 1);
    started.local_downtime_id = started.event_id;
    started.payload.reason_id = 9;
    const ended = downtimeEvent('downtime-end', 'excavator.downtime.ended', 2);
    ended.local_downtime_id = started.event_id;
    ended.payload.local_downtime_id = started.event_id;
    ended.depends_on = [started.event_id];
    await box.queue(started);
    await box.queue(ended);
    await box.flush();
    assert.deepEqual(sent[0].map(event => event.event_id), ['downtime-start', 'downtime-end']);
    assert.equal(sent[0][0].local_downtime_id, 'downtime-start');
    assert.equal(sent[0][1].local_downtime_id, 'downtime-start');
    assert.deepEqual(sent[0][1].depends_on, ['downtime-start']);
});

test('a quick close after accepted start uses the confirmed server downtime id', async () => {
    const sent = [];
    const box = createOutbox({
        localStorage: storage(),
        queueKey: 'access-7',
        send: async events => {
            sent.push(events);
            return {ok: true, results: events.map(event => ({
                event_id: event.event_id,
                status: 'accepted',
                server_ids: {downtime_event_id: 501},
            }))};
        },
    });
    const started = downtimeEvent('downtime-start', 'excavator.downtime.started', 1);
    started.local_downtime_id = started.event_id;
    await box.queue(started);
    await box.flush();
    const ended = downtimeEvent('downtime-end', 'excavator.downtime.ended', 2);
    ended.payload.downtime_id = 501;
    await box.queue(ended);
    await box.flush();
    assert.equal(sent[1][0].payload.downtime_id, 501);
    assert.equal(sent[1][0].local_downtime_id, null);
    assert.deepEqual(sent[1][0].depends_on, []);
});

test('partial acknowledgement removes only exactly confirmed events', async () => {
    const box = createOutbox({
        localStorage: storage(),
        queueKey: 'access-7',
        send: async events => ({ok: true, results: [accepted(events[0])]}),
    });
    await box.queue(loadEvent('one', 1));
    await box.queue(loadEvent('two', 2));
    await box.flush();
    const pending = await box.pending();
    assert.equal(pending.length, 1);
    assert.equal(pending[0].event_id, 'two');
    assert.equal(pending[0].sync_state, 'pending');
});

test('accepted load without server trip id remains queued', async () => {
    const box = createOutbox({
        localStorage: storage(),
        queueKey: 'access-7',
        send: async events => ({ok: true, results: [{event_id: events[0].event_id, status: 'accepted'}]}),
    });
    await box.queue(loadEvent('one'));
    await box.flush();
    assert.equal((await box.pending()).length, 1);
});

test('accepted free-bucket load without server trip id remains queued', async () => {
    const box = createOutbox({
        localStorage: storage(),
        queueKey: 'access-7',
        send: async events => ({ok: true, results: [{event_id: events[0].event_id, status: 'accepted'}]}),
    });
    const event = loadEvent('free-bucket-load');
    event.event_type = 'excavator.free_bucket.loaded';
    event.depends_on = ['free-bucket-accept'];
    event.payload.free_bucket_acceptance_local_id = 'free-bucket-accept';
    await box.queue(event);
    await box.flush();
    const pending = await box.pending();
    assert.equal(pending.length, 1);
    assert.deepEqual(pending[0].depends_on, ['free-bucket-accept']);
});

test('confirmed free-bucket acceptance survives restart with identity and server mapping', async () => {
    const local = storage();
    const event = {
        event_id: 'free-accept-confirmed',
        event_type: 'excavator.free_bucket.accepted',
        format_version: 1,
        actor_id: 17,
        access_id: 7,
        role_code: 'excavator_operator',
        device_id: 'device-1',
        shift_id: 31,
        equipment_id: 5,
        trip_id: null,
        local_trip_id: null,
        local_downtime_id: null,
        occurred_at: '2026-09-14T10:00:00.000Z',
        sequence: 1,
        depends_on: [],
        payload: {truck_id: 63, truck_number: '63'},
    };
    const first = createOutbox({
        localStorage: local,
        queueKey: 'free-confirmed',
        send: async events => ({results: events.map(item => ({
            event_id: item.event_id,
            status: 'accepted',
            server_ids: {free_bucket_acceptance_id: 701},
        }))}),
    });
    await first.queue(event);
    await first.flush();
    assert.deepEqual(await first.pending(), []);

    const restarted = createOutbox({
        localStorage: local,
        queueKey: 'free-confirmed',
        send: async () => ({results: []}),
    });
    const [confirmation] = await restarted.confirmed();
    assert.equal(confirmation.event.event_id, event.event_id);
    assert.equal(confirmation.event.payload.truck_id, 63);
    assert.equal(confirmation.result.server_ids.free_bucket_acceptance_id, 701);
    assert.deepEqual(await restarted.getServerMapping(event.event_id), {free_bucket_acceptance_id: 701});

    const duplicate = await restarted.queue(event);
    assert.equal(duplicate.sync_state, 'confirmed');
    assert.deepEqual(duplicate.server_result.server_ids, {free_bucket_acceptance_id: 701});
    await assert.rejects(
        restarted.queue({...event, payload: {truck_id: 64, truck_number: '64'}}),
        /Идентификатор события уже занят/
    );
});

test('IndexedDB confirmation writes receipt and removes pending event in one restart-safe state', async () => {
    const indexedDB = fakeIndexedDB();
    const event = loadEvent('idb-confirmed-free', 1);
    event.event_type = 'excavator.free_bucket.accepted';
    event.local_trip_id = null;
    const first = createOutbox({
        indexedDB,
        localStorage: storage(),
        queueKey: 'free-idb-confirmed',
        send: async events => ({results: events.map(item => ({
            event_id: item.event_id,
            status: 'accepted',
            server_ids: {free_bucket_acceptance_id: 702},
        }))}),
    });
    await first.queue(event);
    await first.flush();

    const restarted = createOutbox({
        indexedDB,
        localStorage: storage(),
        queueKey: 'free-idb-confirmed',
        send: async () => ({results: []}),
    });
    assert.deepEqual(await restarted.pending(), []);
    assert.equal((await restarted.confirmed())[0].result.server_ids.free_bucket_acceptance_id, 702);
});

test('conflict and authorization outcomes remain for review and are not retried', async () => {
    let calls = 0;
    const box = createOutbox({
        localStorage: storage(),
        queueKey: 'access-7',
        send: async events => {
            calls += 1;
            return {ok: true, results: [{event_id: events[0].event_id, status: 'conflict', message: 'assignment changed'}]};
        },
    });
    await box.queue(loadEvent('one'));
    await box.flush();
    await box.flush();
    const pending = await box.pending();
    assert.equal(calls, 1);
    assert.equal(pending[0].sync_state, 'conflict');
    assert.equal(pending[0].last_error, 'assignment changed');
});

test('an old reviewed load does not block a new independent action after a lost acknowledgement', async () => {
    const attempts = [];
    let acceptedNewAction = false;
    const box = createOutbox({
        localStorage: storage(),
        queueKey: 'working-device',
        send: async events => {
            attempts.push(...events.map(event => JSON.parse(JSON.stringify(event))));
            if (events[0].event_id === 'old-review') {
                return {ok: true, results: [{event_id: 'old-review', status: 'conflict', code: 'new_load_confirmation_required'}]};
            }
            if (!acceptedNewAction) {
                acceptedNewAction = true;
                throw new Error('server accepted the action but its response was lost');
            }
            return {ok: true, results: events.map(event => ({
                event_id: event.event_id, status: 'deduplicated', server_ids: {downtime_id: 700},
            }))};
        },
    });
    await box.queue(loadEvent('old-review'));
    await box.flush();
    const action = downtimeEvent('new-independent-action', 'excavator.downtime.started', 2);
    await box.queue(action);
    await box.flush();
    await box.retryNow();
    const remaining = await box.pending();
    assert.deepEqual(remaining.map(event => [event.event_id, event.sync_state]), [['old-review', 'conflict']]);
    assert.equal(attempts.filter(event => event.event_id === 'old-review').length, 1);
    const sends = attempts.filter(event => event.event_id === action.event_id);
    assert.equal(sends.length, 2);
    for (const event of sends) {
        assert.equal(event.occurred_at, action.occurred_at);
        assert.equal(event.sequence, action.sequence);
        assert.deepEqual(event.payload, action.payload);
    }
    assert.equal((await box.confirmed()).filter(row => row.event.event_id === action.event_id).length, 1);
});

test('a pending event depending on a terminal conflict becomes attention instead of hanging', async () => {
    let calls = 0;
    const attention = [];
    const box = createOutbox({
        localStorage: storage(),
        queueKey: 'access-7',
        onAttention: (event, result) => attention.push([event.event_id, result.code]),
        send: async events => {
            calls += 1;
            return {
                ok: true,
                results: events.map(event => event.event_id === 'first'
                    ? {event_id: event.event_id, status: 'conflict', message: 'assignment changed'}
                    : {event_id: event.event_id, status: 'retry', message: 'dependency pending'}),
            };
        },
    });
    const first = loadEvent('first', 1);
    const second = loadEvent('second', 2);
    const third = loadEvent('third', 3);
    second.depends_on = ['first'];
    third.depends_on = ['second'];
    await box.queue(first);
    await box.queue(second);
    await box.queue(third);
    await box.flush();
    await box.flush();
    const pending = await box.pending();
    assert.equal(calls, 1);
    assert.deepEqual(pending.map(event => [event.event_id, event.sync_state]), [
        ['first', 'conflict'],
        ['second', 'conflict'],
        ['third', 'conflict'],
    ]);
    assert.equal(pending[1].last_error_code, 'dependency_rejected');
    assert.equal(pending[2].last_error_code, 'dependency_rejected');
    assert.deepEqual(attention.slice(-2), [
        ['second', 'dependency_rejected'],
        ['third', 'dependency_rejected'],
    ]);
});

test('rollback holds the ordered shift queue until the server supports the original IDs', async () => {
    const local = storage();
    const events = ['shift.opened', 'work_context.changed', 'trip.loaded', 'downtime.started', 'downtime.ended', 'shift.closed']
        .map((name, i) => ({...downtimeEvent('e'+i, 'excavator.'+name, i+1),
            depends_on: i ? ['e'+(i-1)] : [], sync_state: 'pending'}));
    local.setItem('excavator-field-outbox-v1:rollback', JSON.stringify(events));
    let supported = 0;
    const delivered = new Set();
    const requests = [];
    const box = createOutbox({localStorage: local, queueKey: 'rollback', send: async batch => {
        requests.push(batch.map(e => e.event_id));
        const results = batch.map(e => {
            if (e.sequence > supported) return {event_id:e.event_id,status:'invalid',code:'unsupported_event_type'};
            const status = delivered.has(e.event_id) ? 'deduplicated' : 'accepted';
            delivered.add(e.event_id);
            const serverIds = e.event_type === 'excavator.shift.opened'
                ? {shift_id: 31, equipment_id: e.equipment_id} : accepted(e).server_ids;
            return {event_id: e.event_id, status, server_ids: serverIds};
        });
        if (results[0].event_id === 'e1' && results[0].status === 'accepted') throw Error('lost reply');
        return {results};
    }});
    await box.ready();
    await box.flush();
    assert.deepEqual(requests, [['e0']]);
    assert.ok((await box.pending()).every(e => e.sync_state === 'pending'));
    supported = 1;
    await box.retryNow();
    assert.deepEqual(requests, [['e0'], ['e0'], ['e1']]);
    supported = 6;
    await box.retryNow();
    await box.retryNow();
    assert.deepEqual([...delivered], events.map(e => e.event_id));
    assert.deepEqual(requests.slice(3), [['e1'], ['e1'], ['e2','e3','e4'], ['e5']]);
    assert.deepEqual(await box.pending(), []);
});

test('reopen recovers only rollback refusals and their dependent conflicts', async () => {
    const local = storage();
    const rows = [
        ['work_context.changed','invalid','unsupported_event_type'],
        ['trip.loaded','conflict','dependency_rejected'],
        ['shift.opened','invalid','event_role_mismatch'],
        ['unknown','invalid','unsupported_event_type'],
        ['shift.opened','auth_required','unsupported_event_type'],
    ].map(([type,sync_state,last_error_code],i) => ({
        ...downtimeEvent('e'+i,'excavator.'+type,i+1),sync_state,last_error_code,depends_on:i===1?['e0']:[]
    }));
    local.setItem('excavator-field-outbox-v1:rollback', JSON.stringify(rows));
    const box = createOutbox({localStorage:local,queueKey:'rollback',send:async () => ({})});
    assert.deepEqual((await box.ready()).map(e=>e.sync_state), ['pending','pending','invalid','invalid','auth_required']);
});

test('an older persisted next shift resumes after the original close is confirmed', async () => {
    const local = storage();
    const close = downtimeEvent('old-close', 'excavator.shift.closed', 1);
    const next = {...downtimeEvent('next-open', 'excavator.shift.opened', 2), depends_on: [close.event_id]};
    local.setItem('excavator-field-outbox-v1:review', JSON.stringify([
        {...close, sync_state: 'conflict', last_error_code: 'confirmation_required'},
        {...next, sync_state: 'conflict', last_error_code: 'dependency_rejected'},
    ]));
    const sent = [];
    const box = createOutbox({
        localStorage: local, queueKey: 'review',
        send: async events => {
            sent.push(...events);
            return {results: events.map(event =>
                event.event_id === close.event_id && !event.shift_close_confirmation
                    ? {event_id: event.event_id, status: 'conflict', code: 'confirmation_required', confirmation_token: 'test-token'}
                    : {event_id: event.event_id, status: 'accepted', server_ids: {shift_id: 31}}
            )};
        },
    });
    await box.ready();
    await box.flush();
    assert.deepEqual(sent.map(event => event.event_id), [close.event_id]);
    assert.equal((await box.pending()).find(event => event.event_id === next.event_id).sync_state, 'pending');
    await box.confirmShiftClose(close.event_id, 'test-token');
    await box.flush();
    assert.deepEqual(sent.map(event => event.event_id), [close.event_id, close.event_id, next.event_id]);
    assert.equal(sent[1].sequence, close.sequence);
    assert.equal(sent[1].occurred_at, close.occurred_at);
    assert.deepEqual(await box.pending(), []);
});

test('restart retries a legacy device clock conflict and its dependency chain', async () => {
    const local = storage();
    const beforeUpdate = createOutbox({
        localStorage: local,
        queueKey: 'access-7',
        send: async events => ({
            ok: true,
            results: events.map(event => event.event_id === 'clock-first'
                ? {
                    event_id: event.event_id,
                    status: 'conflict',
                    message: 'Часы устройства заметно опережают сервер. Требуется сверка.',
                }
                : {
                    event_id: event.event_id,
                    status: 'conflict',
                    message: 'Предыдущее событие требует сверки или отклонено.',
                }),
        }),
    });
    const first = loadEvent('clock-first', 1);
    const second = loadEvent('clock-second', 2);
    second.depends_on = [first.event_id];
    await beforeUpdate.queue(first);
    await beforeUpdate.queue(second);
    await beforeUpdate.flush();
    assert.deepEqual((await beforeUpdate.pending()).map(event => event.sync_state), ['conflict', 'conflict']);

    let replayed = [];
    const afterUpdate = createOutbox({
        localStorage: local,
        queueKey: 'access-7',
        send: async events => {
            replayed = events.map(event => event.event_id);
            return {ok: true, results: events.map(accepted)};
        },
    });
    const restored = await afterUpdate.ready();
    assert.deepEqual(restored.map(event => [event.event_id, event.sync_state]), [
        ['clock-first', 'pending'],
        ['clock-second', 'pending'],
    ]);
    await afterUpdate.flush();
    assert.deepEqual(replayed, ['clock-first', 'clock-second']);
    assert.deepEqual(await afterUpdate.pending(), []);
});

test('restart retries a legacy post-unload cooldown refusal with the immutable event', async () => {
    const local = storage();
    const original = loadEvent('legacy-post-unload-cooldown', 17);
    original.occurred_at = '2026-10-02T01:02:03.000Z';
    const beforeUpdate = createOutbox({
        localStorage: local,
        queueKey: 'access-e2',
        send: async events => ({
            ok: true,
            results: events.map(event => ({
                event_id: event.event_id,
                status: 'conflict',
                code: 'post_unload_cooldown',
                message: 'Возвращается к экскаватору · 10 мин.',
            })),
        }),
    });
    await beforeUpdate.queue(original);
    await beforeUpdate.flush();
    assert.deepEqual((await beforeUpdate.pending()).map(event => [event.event_id, event.sync_state]), [
        [original.event_id, 'conflict'],
    ]);

    let replayed = [];
    const afterUpdate = createOutbox({
        localStorage: local,
        queueKey: 'access-e2',
        send: async events => {
            replayed = events.map(event => ({
                event_id: event.event_id,
                sequence: event.sequence,
                occurred_at: event.occurred_at,
                payload: event.payload,
            }));
            return {ok: true, results: events.map(accepted)};
        },
    });

    const restored = await afterUpdate.ready();
    assert.deepEqual(restored.map(event => [event.event_id, event.sync_state]), [
        [original.event_id, 'pending'],
    ]);
    await afterUpdate.flush();
    assert.deepEqual(replayed, [{
        event_id: original.event_id,
        sequence: original.sequence,
        occurred_at: original.occurred_at,
        payload: original.payload,
    }]);
    assert.deepEqual(await afterUpdate.pending(), []);
});

test('restart restores the full removed-cooldown chain with immutable envelopes', async () => {
    const local = storage();
    const root = loadEvent('removed-cooldown-root', 31);
    root.occurred_at = '2026-10-02T02:00:01.000Z';
    const child = loadEvent('removed-cooldown-child', 32);
    child.event_type = 'excavator.trip.loaded.cancelled';
    child.occurred_at = '2026-10-02T02:00:02.000Z';
    child.depends_on = [root.event_id];
    child.local_trip_id = root.local_trip_id;
    child.payload = {local_trip_id: root.local_trip_id, truck_id: root.payload.truck_id};
    const grandchild = loadEvent('removed-cooldown-grandchild', 33);
    grandchild.occurred_at = '2026-10-02T02:00:03.000Z';
    grandchild.depends_on = [child.event_id];
    const beforeUpdate = createOutbox({
        localStorage: local,
        queueKey: 'access-e2-r1-chain',
        send: async events => ({
            ok: true,
            results: events.map(event => ({
                event_id: event.event_id,
                status: 'conflict',
                code: event.event_id === root.event_id ? 'post_unload_cooldown' : 'dependency_rejected',
                message: 'legacy conflict',
            })),
        }),
    });
    for (const event of [root, child, grandchild]) await beforeUpdate.queue(event);
    await beforeUpdate.flush();
    assert.deepEqual((await beforeUpdate.pending()).map(event => event.sync_state), [
        'conflict', 'conflict', 'conflict',
    ]);

    const sent = [];
    const afterUpdate = createOutbox({
        localStorage: local,
        queueKey: 'access-e2-r1-chain',
        send: async events => {
            sent.push(...events);
            return {ok: true, results: events.map(accepted)};
        },
    });
    const restored = await afterUpdate.ready();
    assert.deepEqual(restored.map(event => [event.event_id, event.sync_state]), [
        [root.event_id, 'pending'],
        [child.event_id, 'pending'],
        [grandchild.event_id, 'pending'],
    ]);
    await afterUpdate.flush();
    assert.deepEqual(sent.map(event => ({
        event_id: event.event_id,
        occurred_at: event.occurred_at,
        sequence: event.sequence,
        depends_on: event.depends_on,
        payload: event.payload,
        local_recovery_marker: event.removed_refusal_root_ids,
    })), [root, child, grandchild].map(event => ({
        event_id: event.event_id,
        occurred_at: event.occurred_at,
        sequence: event.sequence,
        depends_on: event.depends_on,
        payload: event.payload,
        local_recovery_marker: undefined,
    })));
    assert.deepEqual(await afterUpdate.pending(), []);
});

test('confirmed removed-cooldown root recovers saved children after root left the queue', async () => {
    const local = storage();
    const queueKey = 'access-e2-r1-confirmed-root';
    const storageKey = 'excavator-field-outbox-v1:' + queueKey;
    const confirmedKey = storageKey + ':confirmed';
    const root = loadEvent('confirmed-removed-cooldown-root', 41);
    const child = loadEvent('confirmed-removed-cooldown-child', 42);
    child.depends_on = [root.event_id];
    const grandchild = loadEvent('confirmed-removed-cooldown-grandchild', 43);
    grandchild.depends_on = [child.event_id];
    const oldShell = createOutbox({
        localStorage: local,
        queueKey,
        send: async events => ({ok: true, results: events.map(event => ({
            event_id: event.event_id,
            status: 'conflict',
            code: event.event_id === root.event_id ? 'post_unload_cooldown' : 'dependency_rejected',
            message: 'legacy conflict',
        }))}),
    });
    for (const event of [root, child, grandchild]) await oldShell.queue(event);
    await oldShell.flush();

    const queue = JSON.parse(local.getItem(storageKey));
    local.setItem(storageKey, JSON.stringify(queue.filter(event => event.event_id !== root.event_id)));
    local.setItem(confirmedKey, JSON.stringify([{
        event: root,
        result: {
            event_id: root.event_id,
            status: 'accepted',
            server_ids: {trip_id: 141},
            conflict_recovery: {
                reason: 'removed_refusal',
                original_code: 'post_unload_cooldown',
                root_event_ids: [root.event_id],
            },
        },
    }]));

    const replayed = [];
    const restarted = createOutbox({
        localStorage: local,
        queueKey,
        send: async events => {
            replayed.push(...events.map(event => event.event_id));
            return {ok: true, results: events.map(accepted)};
        },
    });
    const restored = await restarted.ready();
    assert.deepEqual(restored.map(event => [event.event_id, event.sync_state]), [
        [child.event_id, 'pending'],
        [grandchild.event_id, 'pending'],
    ]);
    await restarted.flush();
    assert.deepEqual(replayed, [child.event_id, grandchild.event_id]);
    assert.deepEqual(await restarted.pending(), []);
});

test('confirmed removed-cooldown child after retry recovers its saved descendant on restart', async () => {
    const local = storage();
    const queueKey = 'access-e2-r2-confirmed-child';
    const storageKey = 'excavator-field-outbox-v1:' + queueKey;
    const confirmedKey = storageKey + ':confirmed';
    const root = loadEvent('confirmed-retry-root', 44);
    const child = loadEvent('confirmed-retry-child', 45);
    child.depends_on = [root.event_id];
    const grandchild = loadEvent('confirmed-retry-grandchild', 46);
    grandchild.depends_on = [child.event_id];
    const oldShell = createOutbox({
        localStorage: local,
        queueKey,
        send: async events => ({ok: true, results: events.map(event => ({
            event_id: event.event_id,
            status: 'conflict',
            code: event.event_id === root.event_id ? 'post_unload_cooldown' : 'dependency_rejected',
            message: 'legacy conflict',
        }))}),
    });
    for (const event of [root, child, grandchild]) await oldShell.queue(event);
    await oldShell.flush();

    const queue = JSON.parse(local.getItem(storageKey));
    local.setItem(storageKey, JSON.stringify(queue.filter(event => (
        event.event_id !== root.event_id && event.event_id !== child.event_id
    ))));
    local.setItem(confirmedKey, JSON.stringify([{
        event: child,
        result: {
            event_id: child.event_id,
            status: 'accepted',
            server_ids: {trip_id: 145},
            dependency_recovery: {
                reason: 'removed_refusal_chain',
                root_event_ids: [root.event_id],
            },
        },
    }]));

    const replayed = [];
    const restarted = createOutbox({
        localStorage: local,
        queueKey,
        send: async events => {
            replayed.push(...events);
            return {ok: true, results: events.map(accepted)};
        },
    });
    const restored = await restarted.ready();
    assert.deepEqual(restored.map(event => [event.event_id, event.sync_state]), [
        [grandchild.event_id, 'pending'],
    ]);
    await restarted.flush();
    assert.deepEqual(replayed.map(event => ({
        event_id: event.event_id,
        occurred_at: event.occurred_at,
        sequence: event.sequence,
        depends_on: event.depends_on,
        payload: event.payload,
    })), [{
        event_id: grandchild.event_id,
        occurred_at: grandchild.occurred_at,
        sequence: grandchild.sequence,
        depends_on: grandchild.depends_on,
        payload: grandchild.payload,
    }]);
    assert.deepEqual(await restarted.pending(), []);
});

test('lost root response and restart resend the same removed-cooldown chain', async () => {
    const local = storage();
    const root = loadEvent('lost-response-root', 51);
    const child = loadEvent('lost-response-child', 52);
    child.depends_on = [root.event_id];
    const beforeRestart = createOutbox({
        localStorage: local,
        queueKey: 'access-e2-r1-lost-response',
        send: async () => { throw new Error('response lost after server commit'); },
    });
    await beforeRestart.queue(root);
    await beforeRestart.queue(child);
    await beforeRestart.flush();
    const before = await beforeRestart.pending();
    assert.deepEqual(before.map(event => [event.event_id, event.sync_state]), [
        [root.event_id, 'pending'],
        [child.event_id, 'pending'],
    ]);

    const replayed = [];
    const restarted = createOutbox({
        localStorage: local,
        queueKey: 'access-e2-r1-lost-response',
        send: async events => {
            replayed.push(...events);
            return {ok: true, results: events.map(event => ({
                ...accepted(event),
                status: event.event_id === root.event_id ? 'deduplicated' : 'accepted',
            }))};
        },
    });
    await restarted.ready();
    await restarted.retryNow();
    assert.deepEqual(replayed.map(event => ({
        event_id: event.event_id,
        occurred_at: event.occurred_at,
        sequence: event.sequence,
        depends_on: event.depends_on,
        payload: event.payload,
    })), [root, child].map(event => ({
        event_id: event.event_id,
        occurred_at: event.occurred_at,
        sequence: event.sequence,
        depends_on: event.depends_on,
        payload: event.payload,
    })));
    assert.deepEqual(await restarted.pending(), []);
});

test('restart does not retry an unrelated terminal conflict', async () => {
    const local = storage();
    const before = createOutbox({
        localStorage: local,
        queueKey: 'access-7',
        send: async events => ({ok: true, results: events.map(event => ({
            event_id: event.event_id,
            status: 'conflict',
            code: 'assignment_context_changed',
            message: 'Назначение изменилось.',
        }))}),
    });
    await before.queue(loadEvent('real-conflict'));
    await before.flush();

    const after = createOutbox({localStorage: local, queueKey: 'access-7', send: async () => ({})});
    const restored = await after.ready();
    assert.equal(restored[0].sync_state, 'conflict');
    assert.equal(restored[0].last_error_code, 'assignment_context_changed');
});

test('concurrent flush calls share one network request', async () => {
    let release;
    let calls = 0;
    const box = createOutbox({
        localStorage: storage(),
        queueKey: 'access-7',
        send: events => {
            calls += 1;
            return new Promise(resolve => { release = () => resolve({ok: true, results: events.map(accepted)}); });
        },
    });
    await box.queue(loadEvent('one'));
    const first = box.flush();
    const second = box.flush();
    await new Promise(resolve => setImmediate(resolve));
    release();
    await Promise.all([first, second]);
    assert.equal(calls, 1);
});

test('failed durable write rejects the action before UI success', async () => {
    const broken = {
        getItem: () => null,
        setItem: () => { throw new Error('quota full'); },
        removeItem: () => {},
    };
    const box = createOutbox({localStorage: broken, queueKey: 'access-7', send: async () => ({})});
    await assert.rejects(box.queue(loadEvent('one')), /quota full/);
});

test('an unsent action can be discarded only while it has no dependants', async () => {
    const box = createOutbox({localStorage: storage(), queueKey: 'access-7', send: async () => ({})});
    const first = loadEvent('first', 1);
    const second = loadEvent('second', 2);
    second.depends_on = ['first'];
    await box.queue(first);
    await box.queue(second);
    assert.equal(await box.discardUnsent('first'), false);
    assert.equal(await box.discardUnsent('second'), true);
    assert.equal(await box.discardUnsent('first'), true);
});

test('flush drains a queue in bounded batches', async () => {
    const calls = [];
    const box = createOutbox({
        localStorage: storage(),
        queueKey: 'access-7',
        batchSize: 2,
        send: async events => {
            calls.push(events.map(event => event.event_id));
            return {ok: true, results: events.map(accepted)};
        },
    });
    for (let index = 1; index <= 5; index += 1) {
        await box.queue(loadEvent('event-' + index, index));
    }
    await box.flush();
    assert.deepEqual(calls, [['event-1', 'event-2'], ['event-3', 'event-4'], ['event-5']]);
    assert.deepEqual(await box.pending(), []);
});

test('retry backoff after repeated failures on a live connection never exceeds ten seconds', async () => {
    // Карьер: связь с сервером есть, но нестабильна (не браузерное online/offline
    // событие) — экспоненциальный откат не должен растягиваться до старых 60 с,
    // иначе водитель долго не видит, куда ехать, после погрузки машинистом.
    const box = createOutbox({
        localStorage: storage(),
        queueKey: 'access-backoff',
        send: async events => ({
            ok: true,
            results: events.map(event => ({event_id: event.event_id, status: 'retry'})),
        }),
    });
    await box.queue(loadEvent('flaky-network', 1));
    for (let attempt = 0; attempt < 6; attempt += 1) {
        await box.retryNow();
    }
    const [event] = await box.pending();
    const delay = Number(event.next_retry_at) - Date.now();
    assert.ok(delay <= 10000, `expected retry delay <= 10000ms, got ${delay}ms`);
});

test('an action becoming due at the end of a flush is retried automatically', async t => {
    const start = Date.parse('2026-09-13T10:00:00Z');
    t.mock.timers.enable({apis: ['Date', 'setTimeout'], now: start});
    const requests = [];
    const action = loadEvent('retry-due-during-drain');
    const box = createOutbox({
        localStorage: storage(), queueKey: 'ready-at-flush-end',
        send: async ([event]) => {
            requests.push([event.event_id, event.occurred_at]);
            return {results: [requests.length === 1 ? {event_id: event.event_id, status: 'retry'} : accepted(event)]};
        },
        onChange(_summary, events, extra) {
            if (extra.reason === 'flush_end' && requests.length === 1) {
                t.mock.timers.setTime(events[0].next_retry_at);
            }
        },
    });
    await box.queue(action);
    await box.flush();
    assert.equal(requests.length, 1);
    t.mock.timers.tick(250);
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(requests, [[action.event_id, action.occurred_at], [action.event_id, action.occurred_at]]);
    assert.deepEqual(await box.pending(), []);
    assert.equal((await box.confirmed()).length, 1);
});

test('a delayed event holds its dependents and shift close while an independent action can sync', async () => {
    const calls = [];
    let retryFirst = true;
    const box = createOutbox({
        localStorage: storage(),
        queueKey: 'access-7',
        batchSize: 1,
        send: async events => {
            calls.push(events[0].event_id);
            if (retryFirst) {
                retryFirst = false;
                return {ok: true, results: [{event_id: events[0].event_id, status: 'retry'}]};
            }
            return {ok: true, results: events.map(accepted)};
        },
    });
    await box.queue(loadEvent('first', 1));
    await box.queue({...loadEvent('second', 2), depends_on: ['first']});
    await box.queue(downtimeEvent('independent', 'excavator.downtime.started', 3));
    await box.queue({...loadEvent('close', 4), event_type: 'excavator.shift.closed'});
    await box.flush();
    assert.deepEqual(calls, ['first', 'independent']);
    assert.deepEqual((await box.pending()).map(event => event.event_id), ['first', 'second', 'close']);
    await box.retryNow();
    assert.deepEqual(calls, ['first', 'independent', 'first', 'second', 'close']);
});

test('a failed local receipt write retries the original action and does not strand the rest of the batch', async () => {
    const local = storage();
    const originalSet = local.setItem;
    let failReceiptWrite = true;
    local.setItem = (key, value) => {
        if (key.endsWith(':confirmed') && failReceiptWrite) {
            failReceiptWrite = false;
            throw new Error('Temporary receipt storage failure');
        }
        originalSet(key, value);
    };
    const received = new Map();
    const calls = [];
    const box = createOutbox({
        localStorage: local,
        queueKey: 'receipt-storage-failure',
        send: async events => {
            calls.push(events.map(event => event.event_id));
            return {ok: true, results: events.map(event => {
                const original = received.get(event.event_id);
                if (original) {
                    assert.deepEqual(event, original.event);
                    return {...original.receipt, status: 'deduplicated'};
                }
                const receipt = accepted(event);
                received.set(event.event_id, {event, receipt});
                return receipt;
            })};
        },
    });
    await box.queue(loadEvent('receipt-first', 1));
    await box.queue(loadEvent('receipt-second', 2));
    await box.flush();
    assert.deepEqual((await box.pending()).map(event => [event.event_id, event.sync_state]), [['receipt-first', 'pending']]);
    assert.deepEqual(await box.getServerMapping('receipt-second'), {trip_id: 102});
    await box.retryNow();
    assert.deepEqual(calls, [['receipt-first', 'receipt-second'], ['receipt-first']]);
    assert.deepEqual(await box.pending(), []);
    assert.deepEqual(await box.getServerMapping('receipt-first'), {trip_id: 101});
    assert.equal(received.size, 2);
});

test('offline restart retains auth review until a fresh authenticated page resumes it', async () => {
    const local = storage();
    const beforeLogin = createOutbox({
        localStorage: local,
        queueKey: 'access-7',
        send: async events => ({ok: false, results: events.map(event => ({
            event_id: event.event_id,
            status: 'auth_required',
        }))}),
    });
    await beforeLogin.queue(loadEvent('one'));
    await beforeLogin.flush();
    assert.equal((await beforeLogin.pending())[0].sync_state, 'auth_required');

    let calls = 0;
    const afterLogin = createOutbox({
        localStorage: local,
        queueKey: 'access-7',
        send: async events => {
            calls += 1;
            return {ok: true, results: events.map(accepted)};
        },
    });
    const stillBlocked = await afterLogin.ready();
    assert.equal(stillBlocked[0].sync_state, 'auth_required');
    assert.equal(calls, 0);
    const restored = await afterLogin.ready({resumeAuthRequired: true});
    assert.equal(restored[0].sync_state, 'pending');
    await afterLogin.flush();
    assert.equal(calls, 1);
    assert.deepEqual(await afterLogin.pending(), []);
});

/* OF-01 (T-020). Роль переведена в просмотр: middleware (users/middleware.py:197-251)
   отклоняет POST /offline-events/sync/ до view ответом 409 без results. Отправитель
   экрана отдаёт только текст отказа, поэтому клиент раньше считал это сетью и
   повторял пачку бесконечно, не переходя в «Нужна сверка». */
test('an inactive role parks the queue instead of retrying it forever', async () => {
    let calls = 0;
    const attention = [];
    const box = createOutbox({
        localStorage: storage(),
        queueKey: 'access-7',
        onAttention: (event, result) => attention.push([event.event_id, result.status, result.code]),
        send: async () => {
            calls += 1;
            throw new Error('Роль неактивна — доступен только просмотр');
        },
    });
    await box.queue(loadEvent('one'));
    await box.flush();
    const parked = await box.pending();
    assert.equal(calls, 1);
    assert.equal(parked.length, 1, 'запись не удалена');
    assert.equal(parked[0].sync_state, 'auth_required');
    assert.equal(parked[0].last_error_code, 'inactive_role');
    assert.equal(parked[0].next_retry_at, 0, 'повтор по таймеру не назначен');
    assert.deepEqual(attention, [['one', 'auth_required', 'inactive_role']], 'работник видит причину');

    await box.flush();
    await box.retryNow();
    assert.equal(calls, 1, 'бесконечного повтора нет');
    assert.equal((await box.pending()).length, 1, 'запись осталась на телефоне');
});

test('a structured inactive_role refusal parks the queue and resumes with a fresh page', async () => {
    const local = storage();
    const before = createOutbox({
        localStorage: local,
        queueKey: 'access-7',
        send: async () => {
            const refused = new Error('События не приняты.');
            refused.code = 'inactive_role';
            throw refused;
        },
    });
    await before.queue(loadEvent('one'));
    await before.flush();
    assert.equal((await before.pending())[0].sync_state, 'auth_required');

    let calls = 0;
    const after = createOutbox({
        localStorage: local,
        queueKey: 'access-7',
        send: async events => {
            calls += 1;
            return {ok: true, results: events.map(accepted)};
        },
    });
    await after.ready();
    assert.equal(calls, 0, 'пока роль неактивна, очередь не трогаем');
    await after.ready({resumeAuthRequired: true});
    await after.flush();
    assert.equal(calls, 1);
    assert.deepEqual(await after.pending(), []);
});

test('the restored role retries its parked event on the open page without a duplicate receipt', async () => {
    const source = loadEvent('receipt-lost-during-role-outage', 1);
    const returned = accepted(source);
    const attempts = [];
    let acceptedCount = 0;
    let active = true;
    const box = createOutbox({
        indexedDB: fakeIndexedDB(),
        localStorage: storage(),
        queueKey: 'same-access',
        send: async events => {
            if (events[0].event_id === source.event_id) {
                attempts.push(events[0]);
                if (!acceptedCount) {
                    acceptedCount += 1;
                    throw new Error('The server accepted the event; its reply was lost.');
                }
                if (!active) {
                    throw Object.assign(new Error('Read-only access'), {code: 'inactive_role'});
                }
                return {results: [{...returned, status: 'deduplicated'}]};
            }
            return {results: events.map(event => event.event_id === 'permanent-refusal'
                ? {event_id: event.event_id, status: 'conflict', code: 'downtime_reason_changed'}
                : {event_id: event.event_id, status: 'auth_required', code: 'actor_or_role_changed'})};
        },
    });
    await box.queue(loadEvent('permanent-refusal', 2));
    await box.queue(loadEvent('different-access', 3));
    await box.flush();
    await box.queue(source);
    await box.flush();
    active = false;
    await box.retryNow();
    assert.equal((await box.pending()).find(e => e.event_id === source.event_id).last_error_code, 'inactive_role');
    await box.flush();
    assert.equal(attempts.length, 2);

    active = true;
    await Promise.all([box.resumeInactiveRole(), box.resumeInactiveRole()]);
    assert.equal(acceptedCount, 1);
    assert.deepEqual(attempts.map(e => [e.event_id, e.occurred_at]), Array(3).fill([source.event_id, source.occurred_at]));
    assert.deepEqual(await box.getServerMapping(source.event_id), returned.server_ids);
    assert.deepEqual((await box.pending()).map(e => [e.event_id, e.sync_state, e.last_error_code]), [
        ['permanent-refusal', 'conflict', 'downtime_reason_changed'],
        ['different-access', 'auth_required', 'actor_or_role_changed'],
    ]);
});

test('confirmation callback observes the already updated queue count', async () => {
    let visibleCount = null;
    const summaries = [];
    const box = createOutbox({
        localStorage: storage(),
        queueKey: 'access-7',
        onChange: summary => summaries.push(summary.total),
        onConfirmed: () => { visibleCount = summaries.at(-1); },
        send: async events => ({ok: true, results: events.map(accepted)}),
    });
    await box.queue(loadEvent('one'));
    await box.flush();
    assert.equal(visibleCount, 0);
});

/* Часы машиниста 24.09.2026: телефон с отведёнными назад часами писал в базу
   своё время, а переключение причины простоя и вовсе отклонялось как «раньше
   начала». Событие, ушедшее сразу после нажатия, помечается для сервера:
   телефон не мог быть офлайн эти секунды, значит его час просто неверен. */
test('an event that left at once is marked so the server can use its own receipt', async () => {
    let received;
    const box = createOutbox({
        localStorage: storage(),
        queueKey: 'access-7',
        send: async events => { received = events; return {ok: true, results: events.map(accepted)}; },
    });

    await box.queue(loadEvent('live-one'));
    await box.flush();

    assert.equal(received.length, 1);
    assert.equal(received[0].sent_live, true);
    // Служебные метки остаются на телефоне и в отпечаток события не входят.
    assert.equal('created_session' in received[0], false);
    assert.equal('created_mono' in received[0], false);
});

test('an event that waited in the queue or survived a reload is not marked live', async () => {
    const local = storage();
    const queueKey = 'excavator-field-outbox-v1:access-7';
    const offline = createOutbox({
        localStorage: local,
        queueKey: 'access-7',
        send: async () => { throw new Error('offline'); },
    });
    await offline.queue(loadEvent('stale-one'));
    await offline.flush();

    // Перезагрузка страницы обнуляет отсчёт монотонных часов, поэтому метка
    // страницы обязана расходиться — иначе пролежавшее событие выглядело бы
    // только что созданным.
    const stored = JSON.parse(local.getItem(queueKey));
    stored[0].created_session = 'page-from-a-previous-load';
    local.setItem(queueKey, JSON.stringify(stored));

    let received;
    const reopened = createOutbox({
        localStorage: local,
        queueKey: 'access-7',
        send: async events => { received = events; return {ok: true, results: events.map(accepted)}; },
    });
    await reopened.ready();
    await reopened.retryNow();

    assert.equal(received.length, 1);
    assert.equal(received[0].event_id, 'stale-one');
    assert.equal('sent_live' in received[0], false);
});

test('startup-quota: old excavator load can still be delivered', async () => {
    const indexedDB = fakeIndexedDB(), localStorage = storage(), sent = [];
    const options = {indexedDB,queueKey:'upgrade',send:async events => {
        sent.push(...events.map(e=>e.event_id));
        return {results:events.map(accepted)};
    }};
    await createOutbox(options).queue(loadEvent('old',1));
    localStorage.setItem = () => { throw new DOMException('full','QuotaExceededError'); };
    const box = createOutbox({...options,localStorage});
    assert.deepEqual((await box.ready()).map(e=>e.event_id), ['old']);
    await assert.rejects(box.queue(loadEvent('new',2)), /Недостаточно места/);
    await box.retryNow();
    await box.retryNow();
    assert.deepEqual(sent, ['old']);
    assert.deepEqual(await box.pending(), []);
});

test('partial reserve stays invisible to v285 and imports legacy pending without reviving receipts', async () => {
    const indexedDB = fakeIndexedDB(), localStorage = storage(), sent = [];
    const options = { indexedDB, queueKey:'rollback', send:async events => {
        sent.push(...events.map(e=>e.event_id));
        return {results:events.map(accepted)};
    }};
    const old = createOutbox(options);
    await old.queue(loadEvent('done',1));
    await old.retryNow();
    await old.queue(loadEvent('one',2));
    const legacy = 'excavator-field-outbox-v1:rollback';
    const reserve = 'excavator-field-journal-v2:rollback';
    const legacyBox = createOutbox({...options,indexedDB:null,localStorage});
    await legacyBox.queue(loadEvent('done',1));
    await legacyBox.queue(loadEvent('two',3));
    const set = localStorage.setItem;
    localStorage.setItem = (key,value) => {
        if (key===reserve && JSON.parse(value).length>1) throw new DOMException('full','QuotaExceededError');
        set(key,value);
    };
    const make = () => createOutbox({...options,localStorage});
    assert.deepEqual((await make().ready()).map(e=>e.event_id), ['one','two']);
    assert.equal(localStorage.getItem(legacy), null);
    assert.deepEqual(JSON.parse(localStorage.getItem(reserve)).map(e=>e.event_id), ['one']);
    // v285 sees only IndexedDB. Its acknowledgement leaves a stale reserve entry.
    await createOutbox(options).retryNow();
    assert.deepEqual(await make().ready(), []);
    await make().retryNow();
    assert.deepEqual(sent, ['done','one','two']);
    assert.deepEqual(await createOutbox({...options,localStorage,indexedDB:fakeIndexedDB()}).ready(), []);
});

test('local confirmation during IndexedDB outage clears the unchanged primary event on return', async () => {
    const indexedDB = fakeIndexedDB(), localStorage = storage(), sent = [];
    const options = { indexedDB, localStorage, queueKey:'outage', send:async events => {
        sent.push(...events.map(e=>e.event_id));
        return {results:events.map(accepted)};
    }};
    await createOutbox(options).queue(loadEvent('saved',1));
    await createOutbox({...options,indexedDB:null}).retryNow();
    const back = createOutbox(options);
    assert.deepEqual(await back.ready(), []);
    await back.retryNow();
    assert.deepEqual(sent,['saved']);
});

test('explicit opening reconciliation survives a lost response and resumes only its own parked events', async () => {
    const localStorage = storage();
    const queueKey = 'reconcile-original-excavator-opening';
    const opening = {
        event_id: 'rejected-opening', event_type: 'excavator.shift.opened',
        format_version: 1, sequence: 1, equipment_id: 5, depends_on: [],
        occurred_at: '2026-12-05T21:46:00.000Z',
        local_shift_id: 'rejected-opening',
        payload: {local_shift_id: 'rejected-opening', fuel: '480', engine_hours: '80'},
    };
    const rough = loadEvent('its-parked-load', 2);
    const child = {...rough, equipment_id: 5, local_shift_id: opening.event_id, depends_on: [opening.event_id]};
    const foreign = {
        ...loadEvent('parked-in-other-shift', 3),
        equipment_id: 6, local_shift_id: 'other-opening', depends_on: [opening.event_id],
    };
    const old = createOutbox({
        localStorage, queueKey,
        send: async events => ({results: events.map(event => ({
            event_id: event.event_id, status: 'conflict', code: 'assignment_not_available',
        }))}),
    });
    for (const event of [opening, child, foreign]) await old.queue(event);
    await old.flush();
    assert.deepEqual((await old.pending()).map(event => event.last_error_code), [
        'assignment_not_available', 'dependency_rejected', 'dependency_rejected',
    ]);

    const firstWire = [];
    const working = createOutbox({
        localStorage, queueKey,
        send: async events => {
            firstWire.push(...events);
            throw new Error('Test response lost after server committed.');
        },
    });
    await working.ready();
    await working.flush();
    assert.deepEqual(firstWire, []);
    await assert.rejects(working.reconcileRejectedOpening(foreign.event_id), /уже изменилось/);
    await working.reconcileRejectedOpening(opening.event_id);
    await working.flush();

    assert.equal(firstWire.length, 1);
    assert.equal(firstWire[0].event_id, opening.event_id);
    assert.equal(firstWire[0].occurred_at, opening.occurred_at);
    assert.equal(firstWire[0].reconcile_excavator_opening, true);
    assert.equal(await working.discardUnsent(opening.event_id), false);

    const retries = [];
    const restarted = createOutbox({
        localStorage, queueKey,
        send: async events => {
            retries.push(...events);
            return {results: events.map(event => event.event_id === opening.event_id ? {
                event_id: event.event_id, status: 'deduplicated',
                server_ids: {shift_id: 84, equipment_id: 5},
                conflict_recovery: {reason: 'excavator_opening_reconciled', original_code: 'assignment_not_available'},
            } : accepted(event))};
        },
    });
    await restarted.ready();
    await restarted.retryNow();

    assert.deepEqual(retries.map(event => event.event_id), [opening.event_id, child.event_id]);
    assert.deepEqual(retries[0].payload, opening.payload);
    assert.equal(retries[0].reconcile_excavator_opening, true);
    assert.equal(retries[1].reconcile_excavator_opening, undefined);
    assert.deepEqual((await restarted.pending()).map(event => [event.event_id, event.last_error_code]), [
        [foreign.event_id, 'dependency_rejected'],
    ]);
    assert.deepEqual(await restarted.getServerMapping(opening.event_id), {shift_id: 84, equipment_id: 5});
});
