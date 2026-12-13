function selectUpload() {
    if (!getAuthToken()) return openModal('loginModal');
    document.getElementById('fileInput').click();
}

function newFolder() {
    if (!getAuthToken()) return openModal('loginModal');
    openModal('folderModal');
    document.getElementById('folderName').focus();
}

async function refreshUsage() {
    try {
        const res = await fetch(API_BASE + '/api/stats', {headers: {Authorization: 'Bearer ' + getAuthToken()}});
        if (res.ok) document.getElementById('usage').textContent = '已使用 ' + fileSize((await res.json()).usage);
    } catch { /* Usage is optional when Core is busy. */ }
}

window.onload = async () => {
    const mobile = matchMedia('(max-width: 960px)');
    const panel = () => toggleAssistant(!mobile.matches && localStorage.getItem('smartnas-assistant') !== 'closed', false);
    panel();
    mobile.addEventListener('change', panel);
    showWelcome();
    initSorting();
    initResources();
    document.querySelectorAll('[data-kind]').forEach(button => {
        button.onclick = () => { chooseKind(button.dataset.kind); fetchFileList(); };
    });
    document.getElementById('chatInput').oninput = function() {
        this.style.height = 'auto';
        this.style.height = this.scrollHeight + 'px';
    };
    document.addEventListener('keydown', event => {
        if (event.isComposing || document.querySelector('dialog[open]')) return;
        const modal = document.querySelector('.modal.active');
        if (event.key === 'Escape') {
            if (modal) closeModal(modal.id);
            else if (document.querySelector('.action-menu.active')) closeActionMenu();
            else if (mobile.matches) toggleAssistant(false, false);
        } else if (event.key === '/' && !document.body.classList.contains('resource-page') && !modal && !event.ctrlKey && !event.metaKey &&
                !event.target.matches('input,textarea,select')) {
            event.preventDefault();
            document.getElementById('searchInput').focus();
        }
    });
    await loadRuntimeConfig();
    switchView(localStorage.getItem('smartnas-view') === 'rows' ? 'rows' : 'grid');
    checkAuth();
};
