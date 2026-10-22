const assert = require('node:assert/strict');
const {test} = require('node:test');
const fs = require('node:fs');
const vm = require('node:vm');

function filesContext(fetch) {
    const nodes = new Map();
    const ctx = vm.createContext({fetch, URLSearchParams, AbortController, setTimeout, clearTimeout, console,
        API_BASE: 'http://nas', getAuthToken: () => 'token', summaryTasksByHash: {},
        window: {addEventListener() {}, SmartNASState: {currentDirectory: '/', showingTrash: false}},
        document: {addEventListener() {}, getElementById: id => {
            if (!nodes.has(id)) nodes.set(id, {innerHTML: '', value: '', classList: {toggle() {}}});
            return nodes.get(id);
        }}});
    vm.runInContext(fs.readFileSync('web/js/files.js', 'utf8'), ctx);
    ctx.updateStats = ctx.renderBreadcrumb = ctx.applyFilterAndSort = () => {};
    return ctx;
}

test('new listing aborts the old request and only renders the latest result', async () => {
    let calls = 0, oldSignal;
    const ctx = filesContext(async (url, {signal}) => {
        if (++calls === 1) {
            oldSignal = signal;
            return new Promise((resolve, reject) => signal.addEventListener('abort', () => reject(signal.reason)));
        }
        return {ok: true, json: async () => ({total: 1, files: [{name: 'new.txt'}]})};
    });
    const old = ctx.fetchFileList();
    await ctx.fetchFileList();
    await old;
    assert.equal(oldSignal.aborted, true);
    assert.equal(ctx.window.SmartNASState.files[0].name, 'new.txt');
});

test('forward/back navigation uses opaque cursors and resets on directory change', async () => {
    const requests = [];
    const ctx = filesContext(async url => {
        requests.push(new URL(url).searchParams);
        return {ok: true, json: async () => ({total: 300, nextCursor: 'opaque-anchor', files: []})};
    });
    await ctx.fetchFileList();
    await ctx.changeFilePage(1);
    assert.equal(requests[1].get('cursor'), 'opaque-anchor');
    await ctx.changeFilePage(-1);
    assert.equal(requests[2].has('cursor'), false);
    ctx.window.SmartNASState.currentDirectory = '/new';
    await ctx.fetchFileList();
    assert.equal(requests[3].get('offset'), '0');
    assert.equal(requests[3].has('cursor'), false);
});

function pollContext(tasks, fetch) {
    const timers = new Map(), events = new Map();
    let id = 0;
    const ctx = vm.createContext({fetch, URLSearchParams, AbortController, console,
        getAuthToken: () => 'token', AGENT_BASE: 'http://agent', summaryTasksByHash: tasks, summaryPollTimer: null,
        document: {hidden: false, addEventListener: (name, callback) => events.set(name, callback)},
        showToast() {}, fetchFileList() {}, updateStats() {}, applyFilterAndSort() {},
        setTimeout: (callback, ms) => { timers.set(++id, {callback, ms}); return id; },
        clearTimeout: key => timers.delete(key)});
    vm.runInContext(fs.readFileSync('web/js/operations.js', 'utf8'), ctx);
    return {ctx, timers, events};
}

test('450 active tasks use three bounded compact requests, then stop polling', async () => {
    const tasks = Object.fromEntries(Array.from({length: 450}, (_, i) => [String(i), {id: String(i), hash: String(i), status: 'running'}]));
    const requests = [];
    const {ctx, timers} = pollContext(tasks, async url => {
        const params = new URL(url).searchParams;
        const ids = params.get('ids').split(',');
        requests.push(ids);
        assert.equal(params.get('compact'), 'true');
        return {ok: true, json: async () => ({tasks: ids.map(id => ({id, hash: id, status: 'success'}))})};
    });
    await ctx.pollSummaryTasks();
    assert.deepEqual(requests.map(ids => ids.length), [200, 200, 50]);
    assert.equal(timers.size, 0);
});

test('hidden pages skip polling and resume immediately when visible', async () => {
    let calls = 0;
    const {ctx, timers, events} = pollContext({a: {id: 'a', hash: 'a', status: 'running'}}, async () => {
        calls++;
        return {ok: true, json: async () => ({tasks: [{id: 'a', hash: 'a', status: 'success'}]})};
    });
    ctx.document.hidden = true;
    await ctx.pollSummaryTasks();
    assert.equal(calls, 0);
    assert.ok([...timers.values()].some(timer => timer.ms === 15000));
    ctx.document.hidden = false;
    events.get('visibilitychange')();
    await new Promise(setImmediate);
    assert.equal(calls, 1);
    assert.equal(timers.size, 0);
});

test('slow polling never overlaps and an old response cannot replace a retried task', async () => {
    let complete, calls = 0;
    const {ctx} = pollContext({a: {id: 'old', hash: 'a', status: 'running'}}, async () => {
        calls++;
        return new Promise(resolve => { complete = resolve; });
    });
    const pending = ctx.pollSummaryTasks();
    await ctx.pollSummaryTasks();
    assert.equal(calls, 1);
    ctx.summaryTasksByHash.a = {id: 'new', hash: 'a', status: 'pending'};
    complete({ok: true, json: async () => ({tasks: [{id: 'old', hash: 'a', status: 'success'}]})});
    await pending;
    assert.equal(ctx.summaryTasksByHash.a.id, 'new');
});
