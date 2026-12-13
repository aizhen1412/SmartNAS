// The media URL stays fixed. HttpOnly file-scoped cookies are renewed separately.
class PreviewSession {
    constructor(hash, onStatus, onReady) {
        this.hash = hash;
        this.onStatus = onStatus;
        this.onReady = onReady;
        this.expiresAt = 0;
        this.timer = null;
        this.pending = null;
        this.controller = null;
        this.closed = false;
    }

    refresh(force = false) {
        if (this.closed) return Promise.resolve(false);
        if (this.pending) return this.pending;
        if (!force && this.expiresAt - Date.now() > 120000) return Promise.resolve(true);
        this.pending = this.renew().finally(() => { this.pending = null; });
        return this.pending;
    }

    async renew() {
        clearTimeout(this.timer);
        this.controller = new AbortController();
        const timeout = setTimeout(() => this.controller?.abort(), 15000);
        try {
            const token = localStorage.getItem('token') || localStorage.getItem('smartnas_token');
            if (!token) throw new Error('登录已失效，请返回网盘登录后重试');
            const params = new URLSearchParams({hash: this.hash, purpose: 'preview', cookie: '1',
                secure: location.protocol === 'https:' ? '1' : '0'});
            if (this.expiresAt) params.set("renew", "1");
            const response = await fetch(`/api/transfer-ticket?${params}`, {
                method: 'POST', credentials: 'same-origin', signal: this.controller.signal,
                headers: {Authorization: `Bearer ${token}`}
            });
            if (!response.ok) throw new Error(response.status === 401 ? '登录已过期，请重新登录' :
                response.status === 404 ? '文件已删除或不可访问' : `续期失败 (${response.status})`);
            const data = await response.json();
            if (this.closed) return false;
            this.expiresAt = Date.now() + data.expiresIn * 1000;
            this.onStatus('预览已连接，凭证自动续期', false);
            this.onReady();
            this.timer = setTimeout(() => this.refresh(true), Math.max(1000, data.expiresIn * 1000 - 120000));
            return true;
        } catch (error) {
            if (!this.closed) {
                this.onStatus(error.name === 'AbortError' ? '连接超时，可重试' : error.message, true);
                this.timer = setTimeout(() => this.refresh(true), 30000);
            }
            return false;
        } finally {
            clearTimeout(timeout);
            this.controller = null;
        }
    }

    close() {
        this.closed = true;
        clearTimeout(this.timer);
        this.controller?.abort();
    }
}

async function fetchPreviewInfo(hash, timeoutMs = 15000) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), timeoutMs);
    try {
        const token = localStorage.getItem('token') || localStorage.getItem('smartnas_token');
        const response = await fetch(`/api/file-info?${new URLSearchParams({hash})}`, {
            headers: {Authorization: `Bearer ${token}`}, signal: controller.signal
        });
        if (!response.ok) throw new Error('无法读取文件信息，请确认登录状态');
        return await response.json();
    } catch (error) {
        if (controller.signal.aborted) throw new Error('读取文件信息超时，请重试');
        throw error;
    } finally {
        clearTimeout(timeout);
    }
}

// Use one native modal surface. The header and footer never scroll off screen.
function driveDialog(kind, title, icon) {
    const dialog = document.createElement('dialog');
    dialog.className = 'drive-dialog ' + kind;
    dialog.setAttribute('aria-label', title);
    dialog.innerHTML = `<header><span class="dialog-icon"><i class="fas ${icon}"></i></span>
        <div class="dialog-heading"><h2></h2><p></p></div>
        <button class="icon-btn dismiss" title="关闭" aria-label="关闭" autofocus><i class="fas fa-xmark"></i></button>
        </header><section class="dialog-body"></section><footer></footer>`;
    dialog.querySelector('h2').textContent = title;
    dialog.querySelector('.dismiss').onclick = () => dialog.close();
    dialog.addEventListener('click', event => {
        if (event.target !== dialog) return;
        const r = dialog.getBoundingClientRect();
        if (event.clientX < r.left || event.clientX > r.right || event.clientY < r.top || event.clientY > r.bottom) dialog.close();
    });
    dialog.addEventListener('close', () => dialog.remove(), {once: true});
    document.body.append(dialog);
    dialog.showModal();
    return {dialog, body: dialog.querySelector('section'), heading: dialog.querySelector('h2'),
        caption: dialog.querySelector('p'), footer: dialog.querySelector('footer')};
}

function dialogText(parent, tag, value, className = '') {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = value;
    parent.append(node);
    return node;
}

function closeButton(view) {
    const button = dialogText(view.footer, 'button', '关闭', 'ghost-btn');
    button.onclick = () => view.dialog.close();
}

async function showFullSummary(hash) {
    const view = driveDialog('summary-dialog', '文件摘要', 'fa-wand-magic-sparkles');
    closeButton(view);
    view.body.textContent = '正在读取摘要…';
    try {
        const data = await fetchPreviewInfo(hash);
        if (!view.dialog.open) return;
        view.caption.textContent = data.name;
        view.body.replaceChildren();
        const lines = (data.summary || '暂无摘要').trim().split(/\r?\n/);
        for (const line of lines) {
            const text = line.trim().replace(/^#{1,6}\s*/, '').replace(/\*\*/g, '');
            if (!text || text === '文件摘要') continue;
            const match = text.match(/^(主题|一句话主题|关键点|内容概述|主要内容|关键词|结论|总结|拍摄信息|画面描述)[：:]\s*(.*)$/);
            if (match) {
                dialogText(view.body, 'h3', match[1]);
                if (match[2]) dialogText(view.body, 'p', match[2]);
            } else if (/^[-*•]\s*/.test(text)) {
                dialogText(view.body, 'p', text.replace(/^[-*•]\s*/, ''), 'bullet');
            } else {
                dialogText(view.body, 'p', text);
            }
        }
    } catch (error) { view.body.textContent = error.message; }
}

function previewTag(name) {
    if (!name || !name.includes('.')) return '';
    const ext = name.split('.').pop().toLowerCase();
    return ['mp4','webm'].includes(ext) ? 'video' :
        ['mp3','wav','m4a'].includes(ext) ? 'audio' :
        ['jpg','jpeg','png','gif','webp'].includes(ext) ? 'img' :
        ['pdf','txt'].includes(ext) ? 'iframe' :
        ['md','csv','json','xml','html','htm','log'].includes(ext) ? 'pre' : '';
}

// Only retain compressed variants in this tab. A fresh ticket is required for
// each view (including cache hits), while speculative fetches never log a view.
const photoCache = new Map();
let photoOwnerToken = '';

function photoEdge() {
    const pixels = Math.max(Math.min(innerWidth * .94, 1160), innerHeight * .9) * devicePixelRatio;
    return pixels > 1440 ? 2048 : 1440;
}

function directPhoto(file) {
    return /\.gif$/i.test(file.name) || (file.rawSize > 0 && file.rawSize <= 384 * 1024);
}

function rememberPhoto(key, blob) {
    photoCache.delete(key);
    photoCache.set(key, blob);
    let bytes = 0;
    for (const item of photoCache.values()) bytes += item.size;
    while (photoCache.size > 12 || bytes > 16 * 1024 * 1024) {
        const oldest = photoCache.keys().next().value;
        bytes -= photoCache.get(oldest).size;
        photoCache.delete(oldest);
    }
}

function openPhotoGallery(view, file, images) {
    const {dialog, body, heading, caption, footer} = view;
    const token = getAuthToken();
    if (token !== photoOwnerToken) {
        photoCache.clear();
        photoOwnerToken = token;
    }
    const pending = new Map();
    const edge = photoEdge();
    function requestPhoto(hash, preload = false) {
        const key = hash + '/' + edge;
        if (photoCache.has(key)) {
            const blob = photoCache.get(key);
            rememberPhoto(key, blob);
            return Promise.resolve(blob);
        }
        if (pending.has(hash)) return pending.get(hash).promise;
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 18000);
        const promise = fetch(AGENT_BASE + '/api/agent/thumbnail/' + hash + '?edge=' + edge, {
            headers: {Authorization: 'Bearer ' + token}, signal: controller.signal,
            priority: preload ? 'low' : 'high'
        }).then(async res => {
            if (res.status === 204) return null;
            if (!res.ok) throw new Error('无法读取高清预览');
            const blob = await res.blob();
            if (!controller.signal.aborted && token === getAuthToken() && token === photoOwnerToken) {
                rememberPhoto(key, blob);
            }
            return blob;
        }).finally(() => {
            clearTimeout(timeout);
            if (pending.get(hash)?.controller === controller) pending.delete(hash);
        });
        pending.set(hash, {controller, promise});
        return promise;
    }
    function abortExcept(hash) {
        for (const [id, entry] of pending) {
            if (id === hash) continue;
            entry.controller.abort();
            pending.delete(id);
        }
    }
    const original = dialogText(footer, 'button', '查看原图', 'ghost-btn photo-original');
    dialog.querySelector('.dismiss').before(original);
    const prev = dialogText(footer, 'button', '上一张', 'ghost-btn');
    const count = dialogText(footer, 'small', '');
    const next = dialogText(footer, 'button', '下一张', 'ghost-btn');
    const retry = dialogText(footer, 'button', '重试', 'ghost-btn');
    let index = images.findIndex(image => image.hash === file.hash);
    if (index < 0) {
        images = [file];
        index = 0;
    }
    if (images.length === 1) {
        prev.hidden = next.hidden = count.hidden = true;
        closeButton(view);
    }
    let session, timer, loading;
    function cancel() {
        clearTimeout(timer);
        session?.close();
        if (loading) loading.removeAttribute('src');
        loading = null;
    }
    function dispose() {
        cancel();
        abortExcept();
        window.removeEventListener('pagehide', dispose);
    }
    dialog.addEventListener('close', dispose, {once:true});
    window.addEventListener('pagehide', dispose);
    prev.onclick = () => select(index - 1);
    next.onclick = () => select(index + 1);
    retry.onclick = () => select(index);
    dialog.addEventListener('keydown', e => {
        if (e.key === 'ArrowLeft') prev.click();
        if (e.key === 'ArrowRight') next.click();
    });

    async function prefetch(access) {
        for (const neighbour of [images[index + 1], images[index - 1]]) {
            if (!neighbour || directPhoto(neighbour)) continue;
            if (access !== session || access.closed || document.hidden || !dialog.open || activeUpload || navigator.connection?.saveData ||
                /2g/.test(navigator.connection?.effectiveType || '') || token !== getAuthToken()) return;
            try { await requestPhoto(neighbour.hash, true); }
            catch { return; }
        }
    }
    function select(position) {
        cancel();
        index = position;
        const current = images[index];
        const {hash, name} = current;
        abortExcept(hash);
        prev.disabled = index === 0;
        next.disabled = index === images.length - 1;
        count.textContent = (index + 1) + ' / ' + images.length;
        heading.textContent = heading.title = name;
        caption.textContent = '正在加载…';
        original.hidden = directPhoto(current);
        original.disabled = true;
        retry.hidden = true;
        body.classList.remove('photo-zoom');
        body.replaceChildren();
        const thumb = document.querySelector('img[data-thumb="' + hash + '"]')?.thumbnailBlob;
        if (thumb) {
            const small = new Image();
            const url = URL.createObjectURL(thumb);
            small.onload = small.onerror = () => URL.revokeObjectURL(url);
            small.alt = name;
            small.src = url;
            body.append(small);
        }
        const valid = () => session === access && !access.closed && dialog.open && token === getAuthToken();
        function failure(message) {
            caption.textContent = message;
            retry.hidden = false;
        }
        async function show(full) {
            original.disabled = full;
            retry.hidden = true;
            caption.textContent = full ? '正在加载原图…' : '正在加载高清预览…';
            let url;
            const photo = new Image();
            loading = photo;
            const active = () => valid() && loading === photo;
            try {
                const blob = full ? null : await requestPhoto(hash);
                if (!active()) return;
                if (blob) url = URL.createObjectURL(blob);
                photo.alt = name;
                photo.src = url || '/api/preview?' + new URLSearchParams({hash});
                await photo.decode();
                if (!active()) return;
                const dimensions = photo.naturalWidth + ' × ' + photo.naturalHeight;
                caption.textContent = (blob ? '高清预览' : '原图') + ' · ' + dimensions;
                if (!blob) {
                    original.hidden = true;
                    photo.className = 'full-photo';
                    photo.title = '点击切换实际尺寸';
                    photo.onclick = () => body.classList.toggle('photo-zoom');
                }
                photo.dataset.quality = blob ? 'hd' : 'original';
                body.replaceChildren(photo);
                loading = null;
                timer = setTimeout(() => prefetch(access), 350);
            } catch {
                if (active()) {
                    photoCache.delete(hash + '/' + edge);
                    failure(full ? '原图加载失败' : '高清预览失败，可查看原图');
                    original.disabled = false;
                }
            } finally {
                if (url) URL.revokeObjectURL(url);
            }
        }
        original.onclick = () => {
            clearTimeout(timer);
            abortExcept();
            show(true);
        };
        const access = session = new PreviewSession(hash, (message, error) => {
            if (error && valid()) {
                clearTimeout(timer);
                abortExcept();
                loading = null;
                body.replaceChildren();
                original.disabled = true;
                failure(message);
            }
        }, () => {
            if (!valid() || loading || body.querySelector('img[data-quality]')) return;
            show(directPhoto(current));
        });
        access.refresh(true);
    }
    select(index);
}

let previewRequest = 0;
async function openPreviewDialog(hash) {
    const sequence = ++previewRequest;
    const file = window.SmartNASState.files.find(f => f.hash === hash);
    if (file && !previewTag(file.name)) return;
    const metadata = file && previewTag(file.name) === 'img' ? file : await fetchPreviewInfo(hash);
    if (sequence !== previewRequest || !previewTag(metadata.name)) return;
    const view = driveDialog('preview-dialog', '文件预览', 'fa-eye');
    const {dialog, body, heading, caption, footer} = view;
    body.id = 'viewer';
    caption.textContent = '正在加载…';
    if (previewTag(metadata.name) === 'img') {
        const state = window.SmartNASState;
        const images = state.showingTrash ? [] : state.files.filter(f => previewTag(f.name) === 'img');
        return openPhotoGallery(view, {...metadata, hash}, images);
    }
    closeButton(view);
    const retry = dialogText(footer, 'button', '重新加载', 'ghost-btn');
    retry.hidden = true;
    renderPreview(hash, {body, heading, caption, retry, dialog}, metadata);
}

async function renderPreview(hash, {body, heading, caption, retry, dialog}, metadata) {
    if (!/^[a-f0-9]{64}$/i.test(hash)) { caption.textContent = '文件无效'; return; }
    const lifetime = new AbortController();
    const options = {signal: lifetime.signal};
    let media, session;
    function cleanup() {
        lifetime.abort();
        session?.close();
        if (media) {
            media.pause?.();
            media.removeAttribute('src');
            media.load?.();
            media.remove();
        }
    }
    if (dialog) dialog.addEventListener('close', cleanup, {once: true});
    window.addEventListener('pagehide', cleanup, options);
    try {
        const {name} = metadata || await fetchPreviewInfo(hash);
        if (lifetime.signal.aborted || (dialog && !dialog.open)) return;
        heading.textContent = heading.title = name;
        const ext = name.split('.').pop().toLowerCase();
        const tag = previewTag(name);
        if (!tag) {
            caption.textContent = '暂不支持直接预览此格式';
            body.textContent = '可返回文件列表下载查看';
            return;
        }
        const url = '/api/preview?' + new URLSearchParams({hash});
        media = document.createElement(tag);
        media.title = name;
        if (tag === 'iframe' && ext !== 'pdf') media.setAttribute('sandbox', '');
        if (tag === 'video' || tag === 'audio') {
            media.controls = true;
            media.preload = 'metadata';
            for (const event of ['play', 'seeking', 'stalled']) media.addEventListener(event, () => session.refresh(), options);
        }
        const fail = () => {
            caption.textContent = '加载失败，请检查文件或网络连接';
            retry.hidden = false;
        };
        media.addEventListener('error', fail, options);
        const show = async () => {
            if (lifetime.signal.aborted || media.getAttribute('src')) return;
            if (tag !== 'pre') { media.src = url; return; }
            try {
                const res = await fetch(url, {signal: lifetime.signal, headers: {Range: 'bytes=0-524287'}});
                if (!res.ok) throw new Error();
                media.textContent = await res.text();
                if (Number(res.headers.get('Content-Range')?.split('/')[1]) > 524288)
                    caption.textContent = '仅展示前 512 KB';
            } catch { if (!lifetime.signal.aborted) fail(); }
        };
        session = new PreviewSession(hash, (message, error) => {
            caption.textContent = error ? message : ext.toUpperCase() + ' · 文件预览';
            retry.hidden = !error;
        }, show);
        body.append(media);
        window.addEventListener('online', () => session.refresh(true), options);
        document.addEventListener('visibilitychange', () => { if (!document.hidden) session.refresh(); }, options);
        await session.refresh(true);
    } catch (error) {
        caption.textContent = error.message;
        retry.hidden = false;
    }
    retry.onclick = () => {
        cleanup();
        retry.hidden = true;
        renderPreview(hash, {body, heading, caption, retry, dialog});
    };
}

async function showActivity() {
    if (!getAuthToken()) return openModal('loginModal');
    const view = driveDialog('activity-dialog', '操作记录', 'fa-clock-rotate-left');
    view.caption.textContent = '当前账号 · 按时间从新到旧';
    const labels = {upload:'上传', move:'移动', trash:'移入回收站', restore:'恢复', purge:'永久删除',
        rename:'重命名', mkdir:'新建文件夹', rmdir:'删除文件夹', folder_change:'变更文件夹',
        download:'请求下载', preview:'请求预览'};
    const more = dialogText(view.footer, 'button', '加载更多', 'ghost-btn');
    closeButton(view);
    let offset = 0;
    async function load() {
        more.disabled = true;
        try {
            const res = await fetch(API_BASE + '/api/v1/activity?offset=' + offset,
                {headers: {Authorization: 'Bearer ' + getAuthToken()}});
            if (!res.ok) throw new Error();
            const {events, more: hasMore} = await res.json();
            for (const event of events) {
                const row = dialogText(view.body, 'article', '');
                dialogText(row, 'strong', labels[event.kind] || event.kind);
                dialogText(row, 'time', new Date(event.time).toLocaleString('zh-CN', {hour12:false}));
                dialogText(row, 'p', event.path + (event.destination ? '  →  ' + event.destination : ''));
            }
            offset += events.length;
            if (!offset) view.body.textContent = '暂时还没有操作记录。';
            more.hidden = !hasMore;
        } catch { more.textContent = '加载失败，点击重试'; }
        finally { more.disabled = false; }
    }
    more.onclick = load;
    await load();
}

if (typeof document !== 'undefined' && document.getElementById('viewer')) {
    renderPreview(new URLSearchParams(location.search).get('hash') || '', {
        body: document.getElementById('viewer'), heading: document.getElementById('name'),
        caption: document.getElementById('status'), retry: document.getElementById('retry')
    });
}
