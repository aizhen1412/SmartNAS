const assert = require('node:assert/strict');
const {test} = require('node:test');
const fs = require('node:fs');
const vm = require('node:vm');
const crypto = require('node:crypto');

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
