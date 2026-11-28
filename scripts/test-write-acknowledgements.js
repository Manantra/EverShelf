#!/usr/bin/env node
'use strict';

/**
 * Regression tests for frontend write acknowledgements.
 *
 * Uses the actual functions extracted from app.js with stubbed API calls.
 * No network, real browser, or database is required.
 *
 * Run: node scripts/test-write-acknowledgements.js
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const app = fs.readFileSync(path.join(__dirname, '../assets/js/app.js'), 'utf8');

function extract(start, end) {
    const a = app.indexOf(start);
    assert.notEqual(a, -1, 'Missing start anchor: ' + start);
    const b = app.indexOf(end, a + start.length);
    assert.notEqual(b, -1, 'Missing end anchor: ' + end);
    return app.slice(a, b);
}

const replaySource = extract(
    'async function _syncOfflineQueue() {',
    '// ─── Overlay show / hide'
);
const removeSource = extract(
    'async function removeBringItem(idx) {',
    'let _shoppingTemplatesCache'
);

async function runReplay(ops, apiImpl) {
    let remaining = JSON.parse(JSON.stringify(ops));
    const calls = [], toasts = [];
    let sequence = 0;
    const context = {
        _offlineWithQueueLock: task => task(),
        _offlineQueueReadStrict: () => JSON.parse(JSON.stringify(remaining)),
        _offlineQueueSet: q => { remaining = JSON.parse(JSON.stringify(q)); },
        _offlineNewOpId: () => 'test-' + ++sequence,
        _offlineQueueStorageBlocked: false,
        _offlineQueueReadError: false,
        _renderOfflineBanner: () => {},
        showToast: (...args) => toasts.push(args),
        t: key => key,
        api: async (action, params, method, body) => {
            calls.push({ action, body });
            return apiImpl(action, body, calls.length);
        },
    };
    const actions = extract(
        'const _EXACTLY_ONCE_ACTIONS = new Set(',
        'const _onlineWriteInFlight = new Map();');
    const run = vm.runInNewContext(actions + replaySource + '\n_syncOfflineQueue;', context);
    const synced = await run();
    return { synced, remaining, calls, toasts };
}

async function testReplay() {
    const update = { action: 'inventory_update', body: { id: 7, quantity: 2 } };

    let r = await runReplay([update], async () => ({ success: false, error: 'database_busy' }));
    assert.equal(r.synced, 0, 'A rejected write must not count as synchronized');
    assert.equal(r.remaining.length, 1, 'A rejected write must remain queued');

    r = await runReplay([update], async () => ({ success: true }));
    assert.equal(r.synced, 1);
    assert.equal(r.remaining.length, 0);

    r = await runReplay([update], async () => ({ success: true, _offline: true }));
    assert.equal(r.synced, 0, 'An optimistic offline response is not a server acknowledgement');
    assert.equal(r.remaining.length, 1);

    r = await runReplay([update], async () => { throw new Error('network offline'); });
    assert.equal(r.synced, 0);
    assert.equal(r.remaining.length, 1);

    r = await runReplay([update], async () => ({ success: false, error: 'invalid_response' }));
    assert.equal(r.synced, 0);
    assert.equal(r.remaining.length, 1);

    const create = { action: 'inventory_add', body: { id: -5, product_id: 7, quantity: 1 } };
    const dependent = { action: 'inventory_update', body: { id: -5, quantity: 2 } };
    r = await runReplay([create, dependent], async (action) => (
        action === 'inventory_add'
            ? { success: false, error: 'database_busy' }
            : { success: true }
    ));
    assert.equal(r.synced, 0, 'Do not replay dependent writes after a failed create');
    assert.equal(r.remaining.length, 2, 'Both the create and its dependent edit must be retained');
    assert.equal(r.calls.length, 1, 'Do not send an unresolved negative ID to the server');

    r = await runReplay([create, dependent], async (action) => (
        action === 'inventory_add'
            ? { success: true, id: 91 }
            : { success: true }
    ));
    assert.equal(r.synced, 2);
    assert.equal(r.remaining.length, 0);
    assert.equal(r.calls[1].body.id, 91, 'Resolve temporary IDs only after confirmed create');

    r = await runReplay([create, dependent], async (action) => (
        action === 'inventory_add'
            ? { success: true, id: 91 }
            : { success: false, error: 'database_busy' }
    ));
    assert.equal(r.synced, 1, 'A failed follow-up edit is not synchronized');
    assert.equal(r.remaining.length, 1);
    assert.equal(r.remaining[0].body.id, 91, 'Retain the real ID when an edit fails after a successful create');
    const retried = await runReplay(r.remaining, async () => ({ success: true }));
    assert.equal(retried.synced, 1, 'Persisted real ID must replay on the next attempt');
    assert.equal(retried.remaining.length, 0);

    // An offline edit based on a stale snapshot must remain queued, with a
    // durable conflict marker. Later edits of the same row must not overtake.
    r = await runReplay([
        { action: 'inventory_update', body: { id: 7, quantity: 3,
            expected_inventory: { quantity: 2 } } },
        { action: 'inventory_update', body: { id: 7, quantity: 4,
            expected_inventory: { quantity: 3 } } },
        { action: 'inventory_update', body: { id: 8, quantity: 9 } },
    ], async (_, body) => body.id === 7
        ? { success: false, error: 'inventory_conflict' }
        : { success: true });
    assert.equal(r.synced, 1, 'Unrelated inventory rows may still sync');
    assert.equal(r.remaining.length, 2, 'Both conflicting dependent edits remain queued');
    assert.equal(r.remaining[0]._needsReview, true, 'First edit has a persistent review marker');
    assert.equal(r.calls.length, 2, 'Second edit of conflicting row was not sent');
    const paused = await runReplay(r.remaining, async () => {
        throw new Error('Conflict must not replay automatically');
    });
    assert.equal(paused.calls.length, 0, 'Review-required edits never auto-replay on startup');
    assert.equal(paused.remaining.length, 2);
}

async function testBringAddAcknowledgement() {
    const source = extract('async function addSeasonalSuggestion(name) {',
        'async function removeSeasonalOutOfSeason(');
    for (const success of [false, true]) {
        const toasts = [];
        let reloads = 0;
        const context = {
            api: async () => ({ success, error: success ? undefined : 'unconfirmed' }),
            showLoading: () => {}, showToast: (...args) => toasts.push(args),
            t: key => key, shoppingListUUID: 'qa-list',
            loadShoppingList: async () => { reloads++; },
        };
        const add = vm.runInNewContext(source + '\naddSeasonalSuggestion;', context);
        await add('Reis');
        assert.equal(toasts.at(-1)[1], success ? 'success' : 'error');
        assert.equal(reloads, success ? 1 : 0);
    }
    // A partial Bring batch must remain available for review, never be
    // acknowledged as fully synced or automatically replayed on startup.
    const op = { action: 'shopping_add', body: { items: [{name:'Reis'}, {name:'Bohnen'}] } };
    const partial = await runReplay([op], async () => ({
        success: false, added: 1, updated: 0, skipped: 0, errors: ['Bohnen'],
        error: 'Some Bring! changes could not be confirmed',
    }));
    assert.equal(partial.synced, 0);
    assert.equal(partial.remaining.length, 1);
    assert.equal(partial.remaining[0]._needsReview, true);
    const paused = await runReplay(partial.remaining, async () => {
        throw new Error('Partial batch must not automatically replay');
    });
    assert.equal(paused.calls.length, 0);
}

async function runRemove(reply) {
    const shoppingItems = [{ name: 'Passierte', rawName: 'Passierte tomaten' }];
    const toasts = [];
    let reloads = 0;
    const context = {
        shoppingItems,
        shoppingListUUID: 'internal-list',
        loadShoppingList: async () => { reloads++; },
        document: { getElementById: () => null },
        api: async () => reply,
        _markBringPurchased: () => {},
        _offlineShoppingCacheSet: () => {},
        _offlineQueueGet: () => [{ action: 'shopping_remove' }],
        renderShoppingItems: () => {},
        showToast: (text, level) => toasts.push({ text, level }),
        t: key => key,
        logOperation: () => {},
        loadShoppingCount: () => {},
    };
    const remove = vm.runInNewContext(removeSource + '\nremoveBringItem;', context);
    await remove(0);
    return { shoppingItems, toasts, reloads };
}

async function testRemove() {
    let r = await runRemove({ success: true, removed: 0 });
    assert.equal(r.shoppingItems.length, 1, 'Do not hide an item when the server removed nothing');
    assert.equal(r.toasts.at(-1)?.level, 'error', 'Do not show a success toast for a no-op');

    r = await runRemove({ success: true, removed: 1 });
    assert.equal(r.shoppingItems.length, 0);
    assert.equal(r.toasts.at(-1)?.level, 'success');

    r = await runRemove({ success: true, removed: true }); // Bring! transport
    assert.equal(r.shoppingItems.length, 0);

    r = await runRemove({ success: false, error: 'database_busy' });
    assert.equal(r.shoppingItems.length, 1);
    assert.equal(r.toasts.at(-1)?.level, 'error');

    r = await runRemove({ success: true, _offline: true, _queued: true });
    assert.equal(r.shoppingItems.length, 0, 'Optimistic offline removal may update local state');
    assert.notEqual(r.toasts.at(-1)?.level, 'success', 'Queued is not persisted');
}

async function testBringMigrationAcknowledgement() {
    const source = extract('async function migrateBringNames(btn) {','async function addSmartToBring() {');
    for (const success of [false,true]) {
        const toasts = [];
        const status = {style:{},textContent:''};
        const button = {disabled:false};
        let reloads = 0;
        const context = {
            _isShoppingBringMode: () => true,
            document: {getElementById: () => status},
            api: async () => ({success,migrated:1,skipped:0,errors:success?0:1,error:'unconfirmed'}),
            showToast: (...args) => toasts.push(args),
            t: key => key,
            loadShoppingList: () => {reloads++;},
        };
        const migrate = vm.runInNewContext(source+'\nmigrateBringNames;',context);
        await migrate(button);
        assert.equal(toasts.at(-1)[1],success?'success':'error');
        assert.equal(reloads,1,'partial result refreshes list without confirming success');
        assert.equal(button.disabled,false);
        if (!success) assert.ok(status.textContent.includes('shopping.migration_error_suffix'));
    }
}

(async () => {
    await testReplay();
    await testRemove();
    await testBringAddAcknowledgement();
    await testBringMigrationAcknowledgement();
    console.log('All write acknowledgement regression tests passed.');
})().catch(err => {
    console.error(err);
    process.exitCode = 1;
});
