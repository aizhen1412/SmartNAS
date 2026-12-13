let resourceTimer;
let resourceRequest;

function openResources() {
    if (location.hash !== '#resources') location.hash = 'resources';
    if (!getAuthToken()) openModal('loginModal');
}

function exitResources() {
    if (location.hash !== '#resources') return;
    history.replaceState(null, '', location.pathname + location.search);
    syncResourcePage();
}

function syncResourcePage() {
    const active = location.hash === '#resources' && Boolean(getAuthToken());
    document.body.classList.toggle('resource-page', active);
    document.getElementById('resources').hidden = !active;
    document.getElementById('resourceViewBtn').classList.toggle('active', active);
    if (active) {
        document.getElementById('filesViewBtn').classList.remove('active');
        document.getElementById('trashViewBtn').classList.remove('active');
    } else renderBreadcrumb();
    clearInterval(resourceTimer);
    if (active && !document.hidden) {
        updateResources();
        resourceTimer = setInterval(updateResources, 5000);
    } else resourceRequest?.abort();
}

function initResources() {
    window.addEventListener('hashchange', syncResourcePage);
    document.addEventListener('visibilitychange', syncResourcePage);
    document.getElementById('reloadStats').onclick = updateResources;
}

async function updateResources() {
    if (resourceRequest || document.getElementById('resources').hidden) return;
    const request = resourceRequest = new AbortController();
    const timeout = setTimeout(() => request.abort(), 8500);
    const reload = document.getElementById('reloadStats');
    const status = document.getElementById('sampleTime');
    reload.disabled = true;
    try {
        const opts = {signal: request.signal, headers:{Authorization:'Bearer ' + getAuthToken()}};
        const response = await fetch(AGENT_BASE + '/api/agent/resources', opts);
        if (response.status === 401) return logout();
        if (!response.ok) throw new Error();
        const data = await response.json();
        if (request.signal.aborted) return;
        renderResources(data);
        status.textContent = new Date(data.sampledAt).toLocaleTimeString('zh-CN', {hour12:false}) + ' 更新 · 每 5 秒刷新';
        status.classList.remove('stale');
    } catch {
        status.textContent = '数据更新失败，稍后自动重试';
        status.classList.add('stale');
    } finally {
        clearTimeout(timeout);
        resourceRequest = null;
        reload.disabled = false;
    }
}

function renderResources({cpu, memory, storage, gpus, uptime}) {
    const byId = id => document.getElementById(id);
    const pct = n => n == null ? '—' : Number(n.toFixed(1)) + '%';
    const width = n => Math.max(0, Math.min(100, n ?? 0)) + '%';
    const size = bytes => bytes >= 2 ** 40 ? (bytes / 2 ** 40).toFixed(2) + ' TiB' : (bytes / 2 ** 30).toFixed(1) + ' GiB';
    const card = (label, value, icon, detail, note) => `
        <article class="metric-card">
            <div><h2><i class="fas fa-${icon}"></i>${label}</h2>
            <strong>${detail}</strong><small>${note}</small></div>
            <div class="meter-ring" style="--amount:${width(value)}"><b>${pct(value)}</b></div>
        </article>`;
    const used = memory.total - memory.available;
    byId('processor').textContent = cpu.name;
    byId('uptime').textContent = `已运行 ${Math.floor(uptime / 86400)} 天 ${Math.floor(uptime / 3600) % 24} 小时 ${Math.floor(uptime / 60) % 60} 分`;
    document.querySelector('#metrics .overview').innerHTML =
        card('CPU', cpu.percent, 'microchip', cpu.threads + ' 线程', '处理器使用率') +
        card('内存', 100 * used / memory.total, 'memory', size(used) + ' / ' + size(memory.total), '可用 ' + size(memory.available)) +
        card('存储空间', 100 * storage.used / storage.total, 'hard-drive', size(storage.used) + ' / ' + size(storage.total), '数据盘可用 ' + size(storage.available));
    byId('gpuCount').textContent = gpus.length + ' 张';
    const bar = (label, value, detail) => `
        <div class="gpu-bar"><div>${label}<b>${detail}</b></div>
        <div class="meter-track"><div style="width:${width(value)}"></div></div></div>`;
    document.querySelector('#metrics .gpu-grid').innerHTML = gpus.map(gpu => {
        const vram = gpu.totalMiB && gpu.usedMiB != null ? 100 * gpu.usedMiB / gpu.totalMiB : null;
        const detail = vram == null ? '—' : size(gpu.usedMiB * 1048576) + ' / ' + size(gpu.totalMiB * 1048576);
        return `<article class="gpu-card">
            <header><span>GPU ${gpu.index}</span><h3>${escapeHtml(gpu.name)}</h3></header>
            ${bar('使用率', gpu.percent, pct(gpu.percent))}
            ${bar('显存', vram, detail)}
            <footer><span><i class="fas fa-temperature-half"></i>${gpu.temperature ?? '—'} °C</span>
            <span><i class="fas fa-bolt"></i>${gpu.power == null ? '—' : Math.round(gpu.power)} W</span></footer>
        </article>`;
    }).join('') || '<p>未检测到可读取状态的 NVIDIA 显卡。</p>';
    byId('metrics').hidden = false;
}
