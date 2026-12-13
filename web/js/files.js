        let fileListSequence = 0;
        let fileListController = null;
        let fileOffset = 0;
        let fileTotal = 0;
        let fileSummaries = 0;
        let filePageCursors = [''];
        let fileNextCursor = '';
        let searchTimer;
        function searchFilesDebounced() {
            clearTimeout(searchTimer);
            searchTimer = setTimeout(() => fetchFileList(), 250);
        }
        function changeFilePage(delta) {
            if (delta > 0) {
                if (!fileNextCursor) return;
                filePageCursors[Math.floor(fileOffset / 100) + 1] = fileNextCursor;
            }
            fileOffset = Math.max(0, fileOffset + delta * 100);
            return fetchFileList(true);
        }
        async function fetchFileList(keepPage = false) {
            const token = getAuthToken(); // 拿 JWT token
            if (!token) return;
            if (!keepPage) { fileOffset = 0; filePageCursors = ['']; }
            const sequence = ++fileListSequence;
            if (fileListController) fileListController.abort();
            const controller = new AbortController();
            fileListController = controller;
            let timedOut = false;
            const timeout = setTimeout(() => { timedOut = true; controller.abort(); }, 15000);

            try {
                const response = await fetch(listUrl(), {
                    method: 'GET',
                    signal: controller.signal,
                    headers: { 'Authorization': `Bearer ${token}` }
                });

                if (response.status === 401 && token === getAuthToken()) return logout();
                if (!response.ok) throw new Error("服务器拒绝访问");

                const payload = await response.json();
                if (sequence !== fileListSequence || token !== getAuthToken()) return;
                fileTotal = payload.total || 0;
                fileNextCursor = payload.nextCursor || '';
                fileSummaries = payload.summaries || 0;
                window.SmartNASState.files = Array.isArray(payload) ? payload : (payload.files || []);
                window.SmartNASState.folders = Array.isArray(payload) ? [] : (payload.folders || []);
                updateStats();
                renderBreadcrumb();
                applyFilterAndSort();
                document.getElementById('file-pagination').innerHTML = !fileOffset && !fileNextCursor ? '' : `
                    <button onclick="changeFilePage(-1)" ${fileOffset === 0 ? 'disabled' : ''}>上一页</button>
                    <span>第 ${Math.floor(fileOffset / 100) + 1} 页 · 共 ${fileTotal} 个文件</span>
                    <button onclick="changeFilePage(1)" ${!fileNextCursor ? 'disabled' : ''}>下一页</button>`;
            } catch (e) {
                if (sequence !== fileListSequence) return;
                if (controller.signal.aborted && !timedOut) return;
                console.error("获取失败:", e);
                document.getElementById('file-list').lastMarkup = null;
                document.getElementById('file-list').innerHTML = `<div class="p-8 text-center text-red-400">${timedOut ? '列表加载超时，请重试' : '列表加载失败，请检查登录状态'}</div>`;
            } finally {
                clearTimeout(timeout);
                if (fileListController === controller) fileListController = null;
            }
        }

        let currentSortField = 'time'; // 默认按时间
        let currentSortDesc = true;    // 默认降序

        let fileKind = 'all';
        let viewMode = 'grid';
function initSorting() {
    const button = document.getElementById('sortChoice');
    const menu = document.getElementById('sortOptions');
    const options = [...menu.querySelectorAll('[data-sort]')];
    function select(option, refresh = true) {
        const [field, dir] = option.dataset.sort.split('-');
        currentSortField = field;
        currentSortDesc = dir === 'desc';
        document.getElementById('sortLabel').textContent = option.textContent;
        button.setAttribute('aria-label', '排序方式，' + option.textContent);
        button.classList.toggle('ascending', !currentSortDesc);
        for (const item of options) item.setAttribute('aria-checked', item === option);
        if (refresh) {
            localStorage.setItem('smartnas-sort', option.dataset.sort);
            fetchFileList();
        }
    }
    function toggle(open, focus = false) {
        button.setAttribute('aria-expanded', open);
        menu.hidden = !open;
        if (open) menu.querySelector('[aria-checked="true"]').focus({preventScroll:true});
        else if (focus) button.focus();
    }
    for (const option of options) {
        option.setAttribute('role', 'menuitemradio');
        option.tabIndex = -1;
        option.onclick = () => { select(option); toggle(false, true); };
    }
    select(options.find(item => item.dataset.sort === localStorage.getItem('smartnas-sort')) || options[0], false);
    button.onclick = () => toggle(menu.hidden);
    button.onkeydown = e => {
        if (['ArrowDown', 'ArrowUp'].includes(e.key)) { e.preventDefault(); toggle(true); }
    };
    menu.onkeydown = e => {
        let index = options.indexOf(document.activeElement);
        if (e.key === 'Escape') { e.stopPropagation(); toggle(false, true); return; }
        if (e.key === 'ArrowDown') index++;
        else if (e.key === 'ArrowUp') index--;
        else if (e.key === 'Home') index = 0;
        else if (e.key === 'End') index = options.length - 1;
        else return;
        e.preventDefault();
        options[(index + options.length) % options.length].focus();
    };
    function dismiss(e) {
        if (!menu.hidden && !button.parentElement.contains(e.target)) toggle(false);
    }
    document.addEventListener('pointerdown', dismiss);
    document.addEventListener('focusin', dismiss);
}

async function restoreFolder(batch) {
    try {
        const res = await fetch(API_BASE + '/api/folders/restore?' + new URLSearchParams({batch}), {
            method: 'POST', headers: {Authorization: 'Bearer ' + getAuthToken()}
        });
        if (!res.ok) throw new Error('无法恢复，请检查是否已有同名文件或相同内容');
        showToast('文件夹和所含文件已恢复');
        fetchFileList();
        refreshUsage();
    } catch (error) { showToast(error.message, true); }
}

        function switchView(mode) {
            viewMode = mode;
            localStorage.setItem('smartnas-view', mode);
            document.getElementById('gridView').setAttribute('aria-pressed', mode === 'grid');
            document.getElementById('listView').setAttribute('aria-pressed', mode === 'rows');
            if (getAuthToken()) applyFilterAndSort();
        }

        function chooseKind(kind) {
            fileKind = kind;
            document.querySelectorAll('[data-kind]').forEach(button => {
                button.classList.toggle('chosen', button.dataset.kind === kind);
                button.setAttribute('aria-pressed', button.dataset.kind === kind);
            });
        }

        function applyFilterAndSort() {
            renderFiles(window.SmartNASState.files);
        }

        function updateStats() {
            const activeTasks = Object.values(summaryTasksByHash).filter(t => ['pending', 'running', 'cancel_requested'].includes(t.status)).length;
            const statFiles = document.getElementById('statFiles');
            const statSummaries = document.getElementById('statSummaries');
            const statTasks = document.getElementById('statTasks');
            if (statFiles) statFiles.innerText = fileTotal + window.SmartNASState.folders.length;
            if (statSummaries) statSummaries.innerText = fileSummaries;
            if (statTasks) statTasks.innerText = activeTasks;
        }

        function listUrl() {
            const params = new URLSearchParams();
            params.set('dir', window.SmartNASState.currentDirectory);
            if (fileKind !== 'all') params.set('kind', fileKind);
            params.set('limit', '100');
            params.set('offset', String(fileOffset));
            const cursor = filePageCursors[Math.floor(fileOffset / 100)];
            if (cursor) params.set('cursor', cursor);
            params.set('sort', currentSortField);
            params.set('desc', currentSortDesc ? '1' : '0');
            params.set('q', document.getElementById('searchInput').value.trim());
            if (window.SmartNASState.showingTrash) params.set('deleted', '1');
            return `${API_BASE}/api/list?${params.toString()}`;
        }

        function renderBreadcrumb() {
            const el = document.getElementById('breadcrumb');
            const filesViewBtn = document.getElementById('filesViewBtn');
            const trashViewBtn = document.getElementById('trashViewBtn');
            if (!el) return;
            document.body?.classList.toggle("trash", window.SmartNASState.showingTrash);
            if (document.body?.classList.contains?.('resource-page')) return;
            if (filesViewBtn) filesViewBtn.classList.toggle('active', !window.SmartNASState.showingTrash);
            if (trashViewBtn) trashViewBtn.classList.toggle('active', window.SmartNASState.showingTrash);

            if (window.SmartNASState.showingTrash) {
                el.innerHTML = '<span class="font-semibold text-red-500"><i class="fas fa-trash-can mr-2"></i>回收站</span>';
                return;
            }

            const parts = window.SmartNASState.currentDirectory === '/' ? [] : window.SmartNASState.currentDirectory.split('/').filter(Boolean);
            let path = '';
            const crumbs = [`<button onclick="openDirectory('/')" class="hover:text-blue-600 font-semibold">全部文件</button>`];
            parts.forEach(part => {
                path += '/' + part;
                crumbs.push(`<button data-directory="${escapeHtml(path)}" class="hover:text-blue-600">${escapeHtml(part)}</button>`);
            });
            el.innerHTML = crumbs.join('<span class="mx-2 text-gray-300">/</span>');
        }

        function openDirectory(path) {
            exitResources();
            document.getElementById('searchInput').value = '';
            chooseKind('all');
            window.SmartNASState.currentDirectory = path || '/';
            window.SmartNASState.showingTrash = false;
            fetchFileList();
        }

        function toggleTrash() {
            window.SmartNASState.showingTrash = !window.SmartNASState.showingTrash;
            fetchFileList();
        }

        function setTrashView(value) {
            exitResources();
            document.getElementById('searchInput').value = '';
            chooseKind('all');
            window.SmartNASState.showingTrash = value;
            fetchFileList();
        }

        // 格式化时间戳显示
        function formatUploadTime(timestamp) {
            if (!timestamp) return '-';
            // C++ time_since_epoch().count() 可能是纳秒或微秒级别
            let ms = timestamp;
            if (timestamp > 1e15) ms = Math.floor(timestamp / 1000000); // ns to ms
            else if (timestamp > 1e12 && timestamp < 1e15) ms = Math.floor(timestamp / 1000); // us to ms
            else if (timestamp < 1e11) ms = timestamp * 1000; // s to ms

            const d = new Date(ms);
            return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
        }

        function escapeHtml(value) {
            return String(value || '')
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;')
                .replace(/'/g, '&#39;');
        }

        function cleanModelText(value) {
            return String(value || '').replace(/\*/g, '');
        }

        function getFileIcon(name) {
            const ext = (name.split('.').pop() || '').toLowerCase();
            if (['pdf'].includes(ext)) return 'fa-file-pdf text-red-500';
            if (['docx', 'doc'].includes(ext)) return 'fa-file-word text-blue-600';
            if (['xlsx', 'xls', 'csv'].includes(ext)) return 'fa-file-excel text-emerald-600';
            if (['pptx', 'ppt'].includes(ext)) return 'fa-file-powerpoint text-orange-500';
            if (['html', 'htm', 'json', 'txt', 'md', 'xml', 'svg', 'ipynb'].includes(ext)) return 'fa-file-lines text-slate-500';
            if (['png', 'jpg', 'jpeg', 'webp', 'gif', 'bmp', 'tiff', 'tif'].includes(ext)) return 'fa-file-image text-cyan-600';
            if (['mp4'].includes(ext)) return 'fa-file-video text-violet-600';
            if (['mp3', 'wav', 'm4a'].includes(ext)) return 'fa-file-audio text-fuchsia-600';
            if (['zip', 'epub'].includes(ext)) return 'fa-file-zipper text-amber-600';
            return 'fa-file text-slate-500';
        }

        function getFileTypeLabel(name) {
            const ext = (name.split('.').pop() || '').toLowerCase();
            if (!ext || ext === name.toLowerCase()) return '文件';
            const labels = {
                pdf: 'PDF',
                doc: 'DOC',
                docx: 'DOCX',
                xls: 'XLS',
                xlsx: 'XLSX',
                csv: 'CSV',
                ppt: 'PPT',
                pptx: 'PPTX',
                md: 'Markdown',
                txt: 'TXT',
                png: 'PNG',
                jpg: 'JPG',
                jpeg: 'JPEG',
                webp: 'WEBP',
                json: 'JSON',
                mp4: 'MP4',
                mp3: 'MP3',
                zip: 'ZIP'
            };
            return labels[ext] || ext.toUpperCase();
        }

        function isSummarizableFile(name) {
            const ext = (name.split('.').pop() || '').toLowerCase();
            return [
                'pdf', 'docx', 'pptx', 'xlsx', 'txt', 'csv', 'json', 'html', 'htm',
                'md', 'xml', 'epub', 'zip', 'ipynb',
                'jpg', 'jpeg', 'png', 'webp', 'gif', 'bmp', 'tiff', 'tif', 'svg',
                'wav', 'mp3', 'm4a', 'mp4'
            ].includes(ext);
        }

        function closeActionMenu() {
            const menu = document.getElementById('actionMenu');
            if (menu) menu.classList.remove('active');
        }

        function openFileMenu(hash, encodedName, canSummarize, event) {
            event.stopPropagation();
            const menu = document.getElementById('actionMenu');
            const name = decodeURIComponent(encodedName || '');
            if (window.SmartNASState.showingTrash) {
                menu.innerHTML = `
                    <button onclick="restoreByHash('${hash}'); closeActionMenu();"><i class="fas fa-rotate-left"></i>恢复</button>
                    <button class="danger" onclick="purgeByHash('${hash}'); closeActionMenu();"><i class="fas fa-fire"></i>永久删除</button>
                `;
            } else {
                menu.innerHTML = `
                    <button data-rename-hash="${escapeHtml(hash)}" data-name="${escapeHtml(name)}"><i class="fas fa-pen"></i>重命名</button>
                    <button class="danger" onclick="confirmDelete('${hash}'); closeActionMenu();"><i class="fas fa-trash"></i>移入回收站</button>
                `;
            }

            const rect = event.currentTarget.getBoundingClientRect();
            menu.style.top = `${Math.max(8, Math.min(rect.bottom + 8, window.innerHeight - 106))}px`;
            menu.style.left = `${Math.max(8, Math.min(rect.left - 145, window.innerWidth - 200))}px`;
            menu.classList.add('active');
        }

        function openFolderMenu(encodedPath, encodedName, event) {
            event.stopPropagation();
            const menu = document.getElementById('actionMenu');
            const path = decodeURIComponent(encodedPath);
            const name = decodeURIComponent(encodedName);
            const safePath = encodeURIComponent(path).replace(/'/g, '%27');
            const safeName = encodeURIComponent(name).replace(/'/g, '%27');
            menu.innerHTML = `
                <button onclick="renameFolder('${safePath}', '${safeName}'); closeActionMenu();"><i class="fas fa-pen"></i>重命名</button>
                <button onclick="moveFolderByPath('${safePath}'); closeActionMenu();"><i class="fas fa-folder-tree"></i>移动</button>
                <button class="danger" onclick="confirmFolderDelete('${safePath}'); closeActionMenu();"><i class="fas fa-trash"></i>删除</button>
            `;
            const rect = event.currentTarget.getBoundingClientRect();
            menu.style.top = `${Math.max(8, Math.min(rect.bottom + 8, window.innerHeight - 150))}px`;
            menu.style.left = `${Math.max(8, Math.min(rect.left - 145, window.innerWidth - 200))}px`;
            menu.classList.add('active');
        }

        document.addEventListener('click', closeActionMenu);
        document.addEventListener('click', event => {
            const button = event.target.closest('[data-directory], [data-rename-hash]');
            if (!button) return;
            if (button.dataset.directory !== undefined) openDirectory(button.dataset.directory);
            else { renameByHash(button.dataset.renameHash, encodeURIComponent(button.dataset.name)); closeActionMenu(); }
        });
        window.addEventListener('resize', closeActionMenu);

function fileSize(bytes) {
    if (!Number.isFinite(bytes)) return '';
    const unit = Math.min(4, Math.floor(Math.log(Math.max(1, bytes)) / Math.log(1024)));
    return (bytes / 1024 ** unit).toFixed(unit ? 1 : 0) + ' ' + ['B', 'KB', 'MB', 'GB', 'TB'][unit];
}

function coverContent(name, hash) {
    const icon = '<i class="far ' + getFileIcon(name) + '"></i>';
    return hash && /\.(jpe?g|png|webp|gif|bmp|tiff?)$/i.test(name)
        ? icon + '<img alt="" style="visibility:hidden" data-thumb="' + escapeHtml(hash) + '">' : icon;
}

let thumbObserver;
async function loadThumbnail(img) {
    if (!img.isConnected) return;
    const token = getAuthToken();
    try {
        const res = await fetch(AGENT_BASE + '/api/agent/thumbnail/' + encodeURIComponent(img.dataset.thumb),
            {headers: {Authorization: 'Bearer ' + token}});
        if (!res.ok) return;
        const blob = await res.blob();
        if (!img.isConnected || token !== getAuthToken()) return;
        img.thumbnailBlob = blob;
        const url = URL.createObjectURL(blob);
        img.onload = () => {
            URL.revokeObjectURL(url);
            if (img.naturalWidth < img.naturalHeight) img.classList.add('portrait');
            img.previousElementSibling.hidden = true;
            img.style.visibility = 'visible';
        };
        img.onerror = () => URL.revokeObjectURL(url);
        img.src = url;
    } catch { /* The file icon stays available when the preview service is offline. */ }
}

function observeThumbnails(root) {
    if (!thumbObserver && 'IntersectionObserver' in window) {
        thumbObserver = new IntersectionObserver(entries => {
            for (const entry of entries) if (entry.isIntersecting) {
                thumbObserver.unobserve(entry.target);
                loadThumbnail(entry.target);
            }
        }, {rootMargin: '150px'});
    }
    root.querySelectorAll('img[data-thumb]').forEach(img => thumbObserver ? thumbObserver.observe(img) : loadThumbnail(img));
}

function releaseThumbnails(root) {
    if (thumbObserver) root.querySelectorAll('img[data-thumb]').forEach(img => thumbObserver.unobserve(img));
}

function renderFiles(files) {
    const list = document.getElementById('file-list');
    const trash = window.SmartNASState.showingTrash;
    const folders = window.SmartNASState.folders;
    const encode = value => encodeURIComponent(value).replace(/'/g, '%27');
    const item = (file, folder) => {
        const name = escapeHtml(file.name);
        const hash = file.hash;
        const path = escapeHtml(file.path);
        const unavailable = !folder && !previewTag(file.name);
        const open = trash || unavailable ? 'disabled' : folder ? `data-directory="${path}"` : `onclick="previewByHash('${hash}')"`;
        const folderRestore = folder && trash && /^\d+$/.test(file.batch);
        const menu = folder ? `openFolderMenu('${encode(file.path)}','${encode(file.name)}',event)`
            : `openFileMenu('${hash}','${encode(file.name)}',${isSummarizableFile(file.name)},event)`;
        const cover = folder ? '<i class="fas fa-folder"></i>' : coverContent(file.name, trash ? '' : hash);
        const date = formatUploadTime(folder ? file.createdTime : file.uploadTime);
        const action = trash ? `<button class="icon-btn" title="恢复" onclick="restoreByHash('${hash}')"><i class="fas fa-rotate-left"></i></button>` :
            `<button class="icon-btn download" title="下载" onclick="downloadByHash('${hash}')"><i class="fas fa-download"></i></button>`;
        const status = summaryTasksByHash[hash]?.status;
        const summary = file.summary ? `<button class="icon-btn summary-ready" title="查看摘要" onclick="showFullSummary('${hash}')"><i class="fas fa-wand-magic-sparkles"></i></button>` :
            ['running','pending'].includes(status) ? '<i class="fas fa-spinner fa-spin summary-pill" title="生成摘要中"></i>' :
            status === 'failed' ? '<i class="fas fa-circle-exclamation summary-failed" title="摘要生成失败"></i>' : '';
        return `<article class="file-item ${folder ? 'folder' : ''}">
            <button class="cover" ${open} aria-label="${name}${unavailable ? '，暂不支持预览' : ''}">${cover}</button>
            <div class="file-details">
                <div class="file-info">
                    <button class="file-name" ${open} title="${name}">${name}</button>
                    <div class="file-meta" title="${date}">${folder ? '文件夹' : fileSize(file.rawSize)}<span class="dot"></span>${date.slice(0,10)}</div>
                </div>
                <div class="row-actions">${!folder && !trash ? summary : ''}${folder ? '' : action}
                    ${folderRestore ? `<button class="icon-btn" title="恢复整个文件夹" onclick="restoreFolder('${file.batch}')"><i class="fas fa-rotate-left"></i></button>` :
                    `<button class="icon-btn" title="更多" onclick="${menu}"><i class="fas fa-ellipsis"></i></button>`}
                </div>
            </div></article>`;
    };
    list.className = viewMode === 'rows' ? 'rows' : files.length === 4 && !folders.length ? 'quartet' : '';
    const empty = fileKind !== 'all' || document.getElementById('searchInput').value ? '没有匹配的文件' :
        (trash ? '回收站是空的' : '这里还没有文件，点击右上角上传');
    const html = folders.map(f => item(f, true)).join('') + files.map(f => item(f, false)).join('')
        || `<div class="empty"><i class="far fa-folder-open"></i>${empty}</div>`;
    if (list.lastMarkup === html) return;
    releaseThumbnails(list);
    list.innerHTML = html;
    list.lastMarkup = html;
    observeThumbnails(list);
}
