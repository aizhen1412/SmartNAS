const assert = require('node:assert/strict');
const {test} = require('node:test');
const fs = require('node:fs');
const vm = require('node:vm');
const crypto = require('node:crypto');

test('special directory and file names are passed as data rather than inline JavaScript', () => {
    const events = [];
    const nodes = new Map();
    const element = id => {
        if (!nodes.has(id)) nodes.set(id, {innerHTML: '', style: {}, classList: {toggle() {}, add() {}, remove() {}}});
        return nodes.get(id);
    };
    const ctx = vm.createContext({document: {getElementById: element,
        addEventListener: (name, callback) => events.push(callback)},
        window: {addEventListener() {}, innerWidth: 1000, innerHeight: 1000,
            SmartNASState: {currentDirectory: "/O'Reilly", showingTrash: false}},
        summaryTasksByHash: {}});
    vm.runInContext(fs.readFileSync('web/js/files.js', 'utf8'), ctx);
    ctx.renderBreadcrumb();
    assert.ok(element('breadcrumb').innerHTML.includes('data-directory="/O&#39;Reilly"'));
    assert.ok(!element('breadcrumb').innerHTML.includes("openDirectory('/O"));
    const name = "O'Reilly');test.txt";
    ctx.openFileMenu('a'.repeat(64), encodeURIComponent(name), false, {
        stopPropagation() {}, currentTarget: {getBoundingClientRect: () => ({bottom: 1, left: 1})}});
    assert.ok(element('actionMenu').innerHTML.includes('data-rename-hash='));
    assert.equal(element('actionMenu').innerHTML.match(/<button/g).length, 2);
    assert.ok(element('actionMenu').innerHTML.includes('移入回收站'));
    assert.ok(!element('actionMenu').innerHTML.includes('onclick="renameByHash('));
    let received;
    ctx.renameByHash = (hash, encoded) => { received = decodeURIComponent(encoded); };
    for (const listener of events) listener({target: {closest: () => ({dataset: {renameHash: 'a'.repeat(64), name}})}});
    assert.equal(received, name);
});

test('restore conflict displays a useful message and does not start a summary', async () => {
    let toast;
    let refreshed = false;
    const ctx = vm.createContext({API_BASE: 'http://nas', getAuthToken: () => 'token',
        fetch: async () => ({ok: false, status: 409}),
        showToast: (message, error) => { toast = {message, error}; },
        fetchFileList: () => { refreshed = true; },
        startSummarizeByHash: () => assert.fail('conflicting restore must not start a summary')});
    vm.runInContext(fs.readFileSync('web/js/operations.js', 'utf8'), ctx);
    await ctx.restoreByHash('a'.repeat(64));
    assert.equal(toast.message, '相同内容文件已存在，无法重复恢复');
    assert.equal(toast.error, true);
    assert.equal(refreshed, true);
});

test('preview metadata timeout covers headers and response body', async () => {
    for (const bodyStalls of [false, true]) {
        const ctx = vm.createContext({URLSearchParams, AbortController, setTimeout, clearTimeout,
            localStorage: {getItem: () => 'token'},
            fetch: async (url, {signal}) => {
                const stalled = () => new Promise((resolve, reject) => {
                    signal.addEventListener('abort', () => reject(new DOMException('timeout', 'AbortError')));
                });
                return bodyStalls ? {ok: true, json: stalled} : stalled();
            }});
        vm.runInContext(fs.readFileSync('web/js/preview.js', 'utf8'), ctx);
        await assert.rejects(() => ctx.fetchPreviewInfo('a'.repeat(64), 5), /读取文件信息超时/);
    }
});

test('preview metadata request clears its timeout on success and failure', async () => {
    const timers = new Set();
    const ctx = vm.createContext({URLSearchParams, AbortController,
        setTimeout: () => { const id = {}; timers.add(id); return id; },
        clearTimeout: id => timers.delete(id), localStorage: {getItem: () => 'token'},
        fetch: async () => ({ok: true, json: async () => ({name: 'test.pdf'})})});
    vm.runInContext(fs.readFileSync('web/js/preview.js', 'utf8'), ctx);
    assert.equal((await ctx.fetchPreviewInfo('a'.repeat(64))).name, 'test.pdf');
    assert.equal(timers.size, 0);
    ctx.fetch = async () => ({ok: false});
    await assert.rejects(() => ctx.fetchPreviewInfo('a'.repeat(64)), /无法读取文件信息/);
    assert.equal(timers.size, 0);
});

function uploadContext(extra = {}) {
    const context = vm.createContext({URLSearchParams, AbortController, DOMException, Blob,
        setTimeout, clearTimeout, performance, runtimeConfig: {webCryptoLimit: 0}, ...extra});
    vm.runInContext(fs.readFileSync('web/js/upload.js', 'utf8'), context);
    return context;
}

test('incremental fallback hash handles empty and multi-block files', async () => {
    const ctx = uploadContext();
    for (const text of ['', 'abc', 'hello'.repeat(10000)]) {
        const hash = await ctx.calculateFileHash(new Blob([text]));
        assert.equal(hash, crypto.createHash('sha256').update(text).digest('hex'));
    }
});

test('transient chunk errors retry but authentication failures do not', async () => {
    let calls = 0;
    const ctx = uploadContext({fetch: async () => {
        calls++;
        return new Response(calls < 3 ? '{"error":"busy"}' : '{"status":"ok"}', {status: calls < 3 ? 503 : 200});
    }});
    ctx.uploadDelay = async () => {};
    assert.equal((await ctx.uploadRequest('/chunk', {signal: new AbortController().signal}, 'test')).status, 'ok');
    assert.equal(calls, 3);
    calls = 0;
    ctx.fetch = async () => { calls++; return new Response('{}', {status: 401}); };
    await assert.rejects(() => ctx.uploadRequest('/chunk', {signal: new AbortController().signal}, 'test'));
    assert.equal(calls, 1);
});

test('cancelling hashing terminates the worker', async () => {
    let terminated = false;
    const ctx = uploadContext({Worker: class {
        postMessage() {}
        terminate() { terminated = true; }
    }});
    const controller = new AbortController();
    const hash = ctx.hashInWorker(new Blob(['abc']), controller.signal, () => {});
    controller.abort();
    await assert.rejects(hash, {name: 'AbortError'});
    assert.equal(terminated, true);
});

test('upload timeout retries with fresh signals and bounded attempts', async () => {
    const signals = [];
    const ctx = uploadContext({fetch: async (url, options) => {
        signals.push(options.signal);
        return await new Promise((resolve, reject) => options.signal.addEventListener('abort',
            () => reject(new DOMException('timeout', 'AbortError')), {once: true}));
    }});
    ctx.uploadDelay = async () => {};
    const owner = new AbortController();
    await assert.rejects(() => ctx.uploadRequest('/chunk', {signal: owner.signal}, '分片', 5), /超时/);
    assert.equal(signals.length, 3);
    assert.equal(new Set(signals).size, 3);
    assert.equal(owner.signal.aborted, false);
    assert.ok(signals.every(s => s.aborted));
});

test('cancellation aborts an in-flight upload without retry', async () => {
    const owner = new AbortController();
    let attempts = 0;
    const ctx = uploadContext({fetch: (url, options) => new Promise((resolve, reject) => {
        attempts++;
        options.signal.addEventListener('abort', () => reject(new DOMException('cancel', 'AbortError')));
        owner.abort();
    })});
    await assert.rejects(() => ctx.uploadRequest('/chunk', {signal: owner.signal}, '分片', 100), {name: 'AbortError'});
    assert.equal(attempts, 1);
});

test('timeout also covers reading an incomplete response body', async () => {
    let attempts = 0;
    const ctx = uploadContext({fetch: async (url, options) => {
        attempts++;
        return {ok: true, status: 200, text: () => new Promise((resolve, reject) => {
            options.signal.addEventListener('abort', () => reject(new DOMException('timeout', 'AbortError')));
        })};
    }});
    ctx.uploadDelay = async () => {};
    await assert.rejects(() => ctx.uploadRequest('/chunk', {signal: new AbortController().signal}, '分片', 5), /超时/);
    assert.equal(attempts, 3);
});

test('preview renews scoped cookies without changing the media URL', async () => {
    let now = 0;
    let calls = 0;
    let timerId = 0;
    const scheduled = new Map();
    const ctx = vm.createContext({URLSearchParams, AbortController, Date: {now: () => now},
        localStorage: {getItem: () => 'login-token'}, location: {protocol: 'https:'},
        setTimeout: (callback, ms) => { scheduled.set(++timerId, {callback, ms}); return timerId; },
        clearTimeout: id => scheduled.delete(id),
        fetch: async (url, options) => {
            calls++;
            assert.ok(url.includes('cookie=1'));
            assert.ok(url.includes('secure=1'));
            assert.ok(!url.includes('login-token'));
            assert.equal(options.credentials, 'same-origin');
            return {ok: true, json: async () => ({expiresIn: 900, ticket: 'scoped'})};
        }});
    vm.runInContext(fs.readFileSync('web/js/preview.js', 'utf8'), ctx);
    const Session = vm.runInContext('PreviewSession', ctx);
    const session = new Session('hash', () => {}, () => {});
    await Promise.all([session.refresh(true), session.refresh(true)]);
    assert.equal(calls, 1);
    assert.ok([...scheduled.values()].some(t => t.ms === 780000));
    now = 901000; // Simulate a sleeping/background tab beyond the old expiry.
    assert.equal(await session.refresh(), true);
    assert.equal(calls, 2);
    assert.equal(session.expiresAt, now + 900000);
    session.close();
    assert.equal(scheduled.size, 0);
    await session.refresh(true);
    assert.equal(calls, 2);
});

test('download uses scoped ticket URL without buffering a Blob or leaking login JWT', async () => {
    let clicked = '';
    const ctx = vm.createContext({URLSearchParams, API_BASE: 'http://nas', getAuthToken: () => 'login-secret',
        window: {}, document: {body: {appendChild() {}}, createElement: () => ({
            click() { clicked = this.href; }, remove() {}
        })}, fetch: async (url, options) => {
            assert.ok(url.includes('purpose=download'));
            assert.equal(options.headers.Authorization, 'Bearer login-secret');
            return {ok: true, json: async () => ({ticket: 'scoped-ticket'})};
        }});
    vm.runInContext(fs.readFileSync('web/js/operations.js', 'utf8'), ctx);
    await ctx.openTransfer('file-hash', 'download');
    assert.equal(clicked, 'http://nas/download?hash=file-hash&ticket=scoped-ticket');
    assert.ok(!clicked.includes('login-secret'));
});

test('file previews stay inside the existing page', async () => {
    let opened;
    const ctx = vm.createContext({
        document: {addEventListener() {}}, getAuthToken: () => 'login',
        openPreviewDialog: hash => { opened = hash; },
        window: {open: () => assert.fail('unexpected new tab')}
    });
    vm.runInContext(fs.readFileSync('web/js/operations.js', 'utf8'), ctx);
    await ctx.previewByHash('test-hash');
    assert.equal(opened, 'test-hash');
});

test('unsupported files never open a preview or display a toast', async () => {
    const hash = 'a'.repeat(64);
    const ctx = vm.createContext({window: {SmartNASState: {files: [{hash, name: 'table.xlsx'}]}}});
    vm.runInContext(fs.readFileSync('web/js/preview.js', 'utf8'), ctx);
    ctx.fetchPreviewInfo = async () => { throw new Error('should skip lookup'); };
    await ctx.openPreviewDialog(hash);
    ctx.window.SmartNASState.files = [];
    ctx.fetchPreviewInfo = async () => ({name: 'archive.zip'});
    await ctx.openPreviewDialog(hash);
    assert.equal(ctx.previewTag('PHOTO.JPG'), 'img');
    assert.equal(ctx.previewTag('report.xlsx'), '');
});

test('photo cache evicts by size and count and picks screen-sized variants', () => {
    const ctx = vm.createContext({innerWidth: 1280, innerHeight: 800, devicePixelRatio: 1});
    vm.runInContext(fs.readFileSync('web/js/preview.js', 'utf8'), ctx);
    assert.equal(ctx.photoEdge(), 1440);
    ctx.devicePixelRatio = 2;
    assert.equal(ctx.photoEdge(), 2048);
    assert.equal(ctx.directPhoto({name:'animation.GIF'}), true);
    assert.equal(ctx.directPhoto({name:'small.jpg', rawSize: 45000}), true);
    assert.equal(ctx.directPhoto({name:'large.jpg', rawSize: 15785762}), false);
    const cache = vm.runInContext('photoCache', ctx);
    for (let i = 0; i < 13; i++) ctx.rememberPhoto(i, {size: 500});
    assert.equal(cache.size, 12);
    assert.equal(cache.has(0), false);
    ctx.rememberPhoto('large', {size: 16 * 1024 * 1024});
    assert.equal(cache.size, 1);
    ctx.rememberPhoto('excess', {size: 17 * 1024 * 1024});
    assert.equal(cache.size, 0);
});

function batchContext() {
    const nodes = {};
    const element = id => nodes[id] ??= {
        items: [], append(item) { this.items.push(item); }, replaceChildren() { this.items = []; }
    };
    const summaries = [], messages = [];
    const ctx = uploadContext({
        window: {SmartNASState: {currentDirectory: '/photos'}},
        document: {getElementById: element, createElement: () => ({})},
        getAuthToken: () => 'user', fetchFileList() {}, refreshUsage() {},
        startSummarizeByHash: hash => summaries.push(hash), showToast: msg => messages.push(msg)
    });
    return {ctx, element, summaries, messages};
}

test('multi-select snapshots the folder, continues after failure and retries only failed files', async () => {
    const {ctx, element, summaries} = batchContext();
    const input = {value:'a', files:['a','b','c','copy'].map(name => ({name}))};
    const sent = [];
    ctx.uploadOne = async (file, directory, token, signal) => {
        assert.equal(directory, '/photos');
        assert.equal(token, 'user');
        assert.equal(signal.aborted, false);
        sent.push(file.name);
        ctx.window.SmartNASState.currentDirectory = '/elsewhere';
        if (file.name === 'b' && sent.length === 2) throw new Error('offline');
        return {hash:file.name === 'copy' ? 'a' : file.name, exists:file.name === 'copy', needsSummary:true};
    };
    await ctx.uploadFile(input);
    assert.equal(input.value, '');
    assert.deepEqual(sent, ['a','b','c','copy']);
    assert.deepEqual(summaries, ['a','c']);
    assert.match(element('upload-errors').items[0].textContent, /b.*offline/);
    assert.equal(element('uploadButton').disabled, false);
    await element('upload-retry').onclick();
    assert.deepEqual(sent, ['a','b','c','copy','b']);
    assert.equal(element('upload-issues').hidden, true);
    assert.equal(element('upload-retry').onclick, null);
});

test('cancelling a batch stops the current file and preserves completed items on retry', async () => {
    const {ctx, element} = batchContext();
    const sent = [];
    ctx.uploadOne = async (file, directory, token, signal) => {
        sent.push(file.name);
        if (sent.length === 2) ctx.cancelUpload();
        signal.throwIfAborted();
        return {hash:file.name};
    };
    await ctx.uploadFile({files:['a','b','c'].map(name => ({name}))});
    assert.deepEqual(sent, ['a','b']);
    assert.equal(element('upload-progress').hidden, true);
    await element('upload-retry').onclick();
    assert.deepEqual(sent, ['a','b','b','c']);
});
