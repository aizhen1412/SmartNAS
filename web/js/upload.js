        let activeUpload = null;

        function cancelUpload() { activeUpload?.abort(); }

        function hashInWorker(file, signal, progress) {
            return new Promise((resolve, reject) => {
                const worker = new Worker('/assets/js/hash-worker.js');
                const finish = (error, hash) => {
                    worker.terminate();
                    signal.removeEventListener('abort', cancel);
                    error ? reject(error) : resolve(hash);
                };
                const cancel = () => finish(new DOMException('Upload cancelled', 'AbortError'));
                signal.addEventListener('abort', cancel, {once: true});
                if (signal.aborted) { cancel(); return; }
                worker.onerror = () => finish(new Error('文件校验线程失败'));
                worker.onmessage = ({data}) => {
                    if (data.error) finish(new Error(data.error));
                    else if (data.hash) finish(null, data.hash);
                    else progress(data.processed, data.total);
                };
                worker.postMessage({file, webCryptoLimit: runtimeConfig.webCryptoLimit});
            });
        }

        function uploadDelay(ms, signal) {
            return new Promise((resolve, reject) => {
                const abort = () => { clearTimeout(timer); reject(new DOMException('Cancelled', 'AbortError')); };
                const timer = setTimeout(() => { signal.removeEventListener('abort', abort); resolve(); }, ms);
                signal.addEventListener('abort', abort, {once: true});
                if (signal.aborted) abort();
            });
        }

        // A chunk may take several seconds through an SSH tunnel. Report bytes
        // while the browser sends them, but only commit progress after the ACK.
        function sendChunk(url, options, signal, onProgress) {
            return new Promise((resolve, reject) => {
                const xhr = new XMLHttpRequest();
                const abort = () => xhr.abort();
                xhr.open('POST', url);
                for (const [key, value] of Object.entries(options.headers)) xhr.setRequestHeader(key, value);
                xhr.upload.onprogress = event => onProgress(event.loaded);
                xhr.onload = () => resolve({
                    status: xhr.status, ok: xhr.status >= 200 && xhr.status < 300,
                    statusText: xhr.statusText, text: async () => xhr.responseText
                });
                xhr.onerror = () => reject(new TypeError('网络连接中断'));
                xhr.onabort = () => reject(new DOMException('Cancelled', 'AbortError'));
                xhr.onloadend = () => signal.removeEventListener('abort', abort);
                signal.throwIfAborted();
                signal.addEventListener('abort', abort, {once: true});
                onProgress(0);
                xhr.send(options.body);
            });
        }

        async function uploadRequest(url, options, stage, timeoutMs = 120000, onProgress = null) {
            for (let attempt = 0; ; attempt++) {
                options.signal.throwIfAborted();
                const controller = new AbortController();
                const cancel = () => controller.abort();
                let timedOut = false;
                options.signal.addEventListener('abort', cancel, {once: true});
                const timer = setTimeout(() => { timedOut = true; controller.abort(); }, timeoutMs);
                let retryError;
                try {
                    const response = onProgress && typeof XMLHttpRequest !== 'undefined'
                        ? await sendChunk(url, options, controller.signal, onProgress)
                        : await fetch(url, {...options, signal: controller.signal});
                    const retryable = response.status === 429 || response.status >= 500;
                    try { return await readUploadResponse(response, stage); }
                    catch (error) { error.retryable = retryable; throw error; }
                } catch (error) {
                    if (options.signal.aborted) throw new DOMException('Upload cancelled', 'AbortError');
                    retryError = timedOut ? new Error(`${stage}超时，请检查网络或重试续传`) : error;
                    if ((!timedOut && (error.name === 'AbortError' || error.retryable === false)) || attempt >= 2)
                        throw retryError;
                } finally {
                    clearTimeout(timer);
                    options.signal.removeEventListener('abort', cancel);
                }
                if (retryError) await uploadDelay(500 * (2 ** attempt), options.signal);
            }
        }

        async function uploadFile(input) {
            const token = getAuthToken();
            if (!token) { showToast('请先登录', true); return; }
            if (activeUpload) { showToast('请先完成或取消当前上传', true); return; }
            const file = input.files[0];
            if (!file) return;
            const controller = new AbortController();
            activeUpload = controller;
            const signal = controller.signal;
            input.disabled = true;
            const panel = document.getElementById('upload-progress');
            const label = document.getElementById('upload-status');
            panel.hidden = false;
            const status = text => { label.textContent = text; };
            const concurrency = Math.max(1, Math.min(6, runtimeConfig.uploadConcurrency));
            // Balance medium files across the available connections, keeping
            // the configured chunk size for large transfers and short files.
            const mib = 1024 * 1024;
            const chunkSize = file.size >= 8 * mib
                ? Math.min(runtimeConfig.uploadChunkSize, Math.ceil(file.size / concurrency / mib) * mib)
                : runtimeConfig.uploadChunkSize;
            const total = Math.ceil(file.size / chunkSize);
            const directory = window.SmartNASState.currentDirectory;
            const auth = {Authorization: `Bearer ${token}`};
            let workers = [];
            const began = performance.now();
            try {
                const hash = await hashInWorker(file, signal, (done, bytes) => {
                    status(`校验 ${bytes ? Math.floor(done / bytes * 100) : 100}%`);
                });
                status('检查断点与秒传…');
                const init = await uploadRequest(`${API_BASE}/api/upload/init?${new URLSearchParams({
                    hash, total, size: file.size, chunkSize
                })}`, {headers: auth, signal}, '初始化上传');
                const missing = init.status === 'exists' ? [] : (init.missing || []);
                let next = 0;
                let completedBytes = file.size - missing.reduce((sum, i) => sum + Math.min(chunkSize, file.size - i * chunkSize), 0);
                const resumedBytes = completedBytes;
                const started = performance.now();
                const sending = new Map();
                const showProgress = () => {
                    const bytes = completedBytes + Array.from(sending.values()).reduce((a, b) => a + b, 0);
                    const seconds = (performance.now() - started) / 1000;
                    const speed = seconds > 0.1 ? (bytes - resumedBytes) / seconds / 1048576 : 0;
                    const pct = Math.min(99, Math.floor(bytes / Math.max(file.size, 1) * 100));
                    status(`上传 ${pct}% · ${(bytes / mib).toFixed(1)} / ${(file.size / mib).toFixed(1)} MiB` +
                        (speed > 0 ? ` · ${speed.toFixed(2)} MiB/s` : '') + (bytes === file.size ? ' · 等待服务器确认' : ''));
                };
                const worker = async () => {
                    while (next < missing.length) {
                        signal.throwIfAborted();
                        const index = missing[next++];
                        const chunk = file.slice(index * chunkSize, Math.min((index + 1) * chunkSize, file.size));
                        await uploadRequest(`${API_BASE}/api/upload/chunk`, {
                            method: 'POST', signal,
                            headers: {...auth, 'File-Hash': hash, 'Chunk-Index': index},
                            body: chunk
                        }, `分片 ${index + 1}`, 120000, bytes => {
                            sending.set(index, Math.min(bytes, chunk.size));
                            showProgress();
                        });
                        sending.delete(index);
                        completedBytes += chunk.size;
                        showProgress();
                    }
                };
                workers = Array.from({length: Math.min(concurrency, missing.length)}, worker);
                await Promise.all(workers);
                const sent = performance.now();
                status('合并、校验并提交…');
                const committed = await uploadRequest(`${API_BASE}/api/upload/merge`, {
                    method: 'POST', signal,
                    headers: {...auth, 'File-Name': encodeURIComponent(file.name), 'File-Hash': hash,
                        'Total-Chunks': total, 'File-Size': file.size, Directory: encodeURIComponent(directory)}
                }, '提交文件', 900000);
                const ended = performance.now();
                const elapsed = (ended - began) / 1000;
                const speed = (file.size - resumedBytes) / mib / Math.max(0.001, (sent - started) / 1000);
                showToast(init.status === 'exists' ? '秒传完成' :
                    `上传完成 · ${elapsed.toFixed(1)} 秒` + (speed > 0 ? ` · ${speed.toFixed(2)} MiB/s` : ''));
                console.info('SmartNAS 上传耗时 (ms)', {prepare: Math.round(started - began),
                    transfer: Math.round(sent - started), commit: Math.round(ended - sent)});
                fetchFileList();
                refreshUsage();
                if (committed.needsSummary !== false && isSummarizableFile(file.name)) startSummarizeByHash(hash, {silent: true});
            } catch (error) {
                const cancelled = signal.aborted;
                controller.abort();
                await Promise.allSettled(workers);
                showToast(cancelled ? '上传已取消；重选同一文件可续传，已开始的服务端提交可能仍会完成' : `上传失败：${error.message}`, !cancelled);
            } finally {
                activeUpload = null;
                input.disabled = false;
                input.value = '';
                panel.hidden = true;
            }
        }

        async function readUploadResponse(response, stage) {
            const text = await response.text();
            let data = null;
            if (text) {
                try {
                    data = JSON.parse(text);
                } catch (error) {
                    if (response.ok) {
                        throw new Error(`${stage}失败: 服务器返回了无效响应`);
                    }
                }
            }

            if (!response.ok) {
                const detail = data?.error || data?.message || text || response.statusText || "未知错误";
                throw new Error(`${stage}失败 (${response.status}): ${detail}`);
            }
            return data || {};
        }

        const SHA256_CONSTANTS = new Uint32Array([
            0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5,
            0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
            0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3,
            0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
            0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc,
            0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
            0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
            0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
            0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13,
            0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
            0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3,
            0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
            0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5,
            0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
            0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208,
            0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2
        ]);

        class Sha256 {
            constructor() {
                this.state = new Uint32Array([
                    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
                    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19
                ]);
                this.buffer = new Uint8Array(64);
                this.words = new Uint32Array(64);
                this.bufferLength = 0;
                this.bytesHashed = 0;
                this.finished = false;
            }

            update(data) {
                if (this.finished) throw new Error("SHA-256 hasher is already finalized");

                this.bytesHashed += data.length;
                let position = 0;

                if (this.bufferLength > 0) {
                    const needed = 64 - this.bufferLength;
                    const available = Math.min(needed, data.length);
                    this.buffer.set(data.subarray(0, available), this.bufferLength);
                    this.bufferLength += available;
                    position += available;
                    if (this.bufferLength === 64) {
                        this.hashBlock(this.buffer, 0);
                        this.bufferLength = 0;
                    }
                }

                while (position + 64 <= data.length) {
                    this.hashBlock(data, position);
                    position += 64;
                }

                if (position < data.length) {
                    this.buffer.set(data.subarray(position), 0);
                    this.bufferLength = data.length - position;
                }
                return this;
            }

            hashBlock(data, offset) {
                const words = this.words;
                for (let i = 0; i < 16; i++) {
                    const j = offset + i * 4;
                    words[i] = (
                        (data[j] << 24) |
                        (data[j + 1] << 16) |
                        (data[j + 2] << 8) |
                        data[j + 3]
                    ) >>> 0;
                }

                for (let i = 16; i < 64; i++) {
                    const x = words[i - 15];
                    const y = words[i - 2];
                    const s0 = ((x >>> 7) | (x << 25)) ^ ((x >>> 18) | (x << 14)) ^ (x >>> 3);
                    const s1 = ((y >>> 17) | (y << 15)) ^ ((y >>> 19) | (y << 13)) ^ (y >>> 10);
                    words[i] = (words[i - 16] + s0 + words[i - 7] + s1) >>> 0;
                }

                let [a, b, c, d, e, f, g, h] = this.state;
                for (let i = 0; i < 64; i++) {
                    const sum1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
                    const choice = (e & f) ^ (~e & g);
                    const temp1 = (h + sum1 + choice + SHA256_CONSTANTS[i] + words[i]) >>> 0;
                    const sum0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
                    const majority = (a & b) ^ (a & c) ^ (b & c);
                    const temp2 = (sum0 + majority) >>> 0;

                    h = g;
                    g = f;
                    f = e;
                    e = (d + temp1) >>> 0;
                    d = c;
                    c = b;
                    b = a;
                    a = (temp1 + temp2) >>> 0;
                }

                this.state[0] = (this.state[0] + a) >>> 0;
                this.state[1] = (this.state[1] + b) >>> 0;
                this.state[2] = (this.state[2] + c) >>> 0;
                this.state[3] = (this.state[3] + d) >>> 0;
                this.state[4] = (this.state[4] + e) >>> 0;
                this.state[5] = (this.state[5] + f) >>> 0;
                this.state[6] = (this.state[6] + g) >>> 0;
                this.state[7] = (this.state[7] + h) >>> 0;
            }

            digest() {
                if (!this.finished) {
                    const bytesHashed = this.bytesHashed;
                    let length = this.bufferLength;
                    this.buffer[length++] = 0x80;

                    if (length > 56) {
                        this.buffer.fill(0, length, 64);
                        this.hashBlock(this.buffer, 0);
                        length = 0;
                    }
                    this.buffer.fill(0, length, 56);

                    const bitLengthHigh = Math.floor(bytesHashed / 0x20000000);
                    const bitLengthLow = (bytesHashed << 3) >>> 0;
                    this.buffer[56] = bitLengthHigh >>> 24;
                    this.buffer[57] = bitLengthHigh >>> 16;
                    this.buffer[58] = bitLengthHigh >>> 8;
                    this.buffer[59] = bitLengthHigh;
                    this.buffer[60] = bitLengthLow >>> 24;
                    this.buffer[61] = bitLengthLow >>> 16;
                    this.buffer[62] = bitLengthLow >>> 8;
                    this.buffer[63] = bitLengthLow;
                    this.hashBlock(this.buffer, 0);
                    this.finished = true;
                }

                const result = new Uint8Array(32);
                for (let i = 0; i < this.state.length; i++) {
                    result[i * 4] = this.state[i] >>> 24;
                    result[i * 4 + 1] = this.state[i] >>> 16;
                    result[i * 4 + 2] = this.state[i] >>> 8;
                    result[i * 4 + 3] = this.state[i];
                }
                return result;
            }

            hex() {
                return Array.from(this.digest())
                    .map(byte => byte.toString(16).padStart(2, '0'))
                    .join('');
            }
        }

        async function calculateFileHash(file, onProgress) {
            // 中小文件交给浏览器原生加密实现，通常显著快于 JS/WASM 增量循环。
            const WEB_CRYPTO_LIMIT = runtimeConfig.webCryptoLimit;
            if (globalThis.crypto?.subtle && file.size <= WEB_CRYPTO_LIMIT) {
                const digest = await globalThis.crypto.subtle.digest("SHA-256", await file.arrayBuffer());
                if (onProgress) onProgress(file.size, file.size);
                return Array.from(new Uint8Array(digest))
                    .map(byte => byte.toString(16).padStart(2, '0'))
                    .join('');
            }

            const wasmAvailable = Boolean(globalThis.hashwasm?.createSHA256);
            const HASH_CHUNK_SIZE = wasmAvailable ? 16 * 1024 * 1024 : 4 * 1024 * 1024;
            const hasher = wasmAvailable ? await globalThis.hashwasm.createSHA256() : new Sha256();
            if (wasmAvailable) hasher.init();

            let pendingRead = file.size > 0
                ? file.slice(0, Math.min(HASH_CHUNK_SIZE, file.size)).arrayBuffer()
                : null;
            for (let offset = 0; offset < file.size; offset += HASH_CHUNK_SIZE) {
                const end = Math.min(offset + HASH_CHUNK_SIZE, file.size);
                const chunk = new Uint8Array(await pendingRead);
                const nextEnd = Math.min(end + HASH_CHUNK_SIZE, file.size);
                pendingRead = end < file.size ? file.slice(end, nextEnd).arrayBuffer() : null;
                hasher.update(chunk);
                if (onProgress) onProgress(end, file.size);
            }

            if (file.size === 0 && onProgress) onProgress(0, 0);
            return wasmAvailable ? hasher.digest("hex") : hasher.hex();
        }
