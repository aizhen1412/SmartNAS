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

async function startPreview() {
    const hash = new URLSearchParams(location.search).get('hash') || '';
    const status = document.getElementById('status');
    const retry = document.getElementById('retry');
    if (!/^[a-fA-F0-9]{64}$/.test(hash)) { status.textContent = '文件参数无效'; return; }
    let media = null;
    let failed = false;
    const url = `/api/preview?${new URLSearchParams({hash})}`;
    const onReady = () => {
        if (!media) return;
        if (!media.getAttribute('src')) media.src = url;
        else if (failed) {
            failed = false;
            if (typeof media.load === 'function') {
                const position = Number.isFinite(media.currentTime) ? media.currentTime : 0;
                media.addEventListener('loadedmetadata', () => { media.currentTime = position; }, {once: true});
                media.load();
            } else media.src = url;
        }
    };
    const session = new PreviewSession(hash, (message, error) => {
        status.textContent = message;
        retry.hidden = !error;
    }, onReady);
    retry.onclick = () => { failed = true; session.refresh(true); };
    window.addEventListener('pagehide', () => session.close(), {once: true});
    window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });
    window.addEventListener('online', () => session.refresh(true));
    document.addEventListener('visibilitychange', () => { if (!document.hidden) session.refresh(); });
    try {
        const {name} = await fetchPreviewInfo(hash);
        document.getElementById('name').textContent = name;
        const ext = name.split('.').pop().toLowerCase();
        const tag = ['mp4', 'webm'].includes(ext) ? 'video' :
            ['mp3', 'wav', 'm4a'].includes(ext) ? 'audio' :
            ['jpg', 'jpeg', 'png', 'gif', 'webp'].includes(ext) ? 'img' : 'iframe';
        media = document.createElement(tag);
        if (tag === 'video' || tag === 'audio') {
            media.controls = true;
            media.preload = 'metadata';
            for (const event of ['play', 'seeking', 'stalled']) media.addEventListener(event, () => session.refresh());
        }
        if (tag === 'iframe' && ext !== 'pdf') media.setAttribute('sandbox', 'allow-same-origin');
        media.addEventListener('error', () => {
            failed = true;
            if (session.expiresAt - Date.now() <= 120000) session.refresh(true);
            else {
                status.textContent = '预览加载失败，可能是格式不支持或网络中断';
                retry.hidden = false;
            }
        });
        document.getElementById('viewer').appendChild(media);
        await session.refresh(true);
    } catch (error) {
        status.textContent = error.message;
        retry.hidden = false;
        retry.onclick = () => location.reload();
    }
}

if (typeof document !== 'undefined') startPreview();
