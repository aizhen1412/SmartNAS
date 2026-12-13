let chatAbortController = null;

function toggleAssistant(show, remember = true) {
    const visible = show ?? document.body.classList.contains('ai-closed');
    document.body.classList.toggle('ai-closed', !visible);
    document.getElementById('assistantToggle').setAttribute('aria-expanded', String(visible));
    if (remember) localStorage.setItem('smartnas-assistant', visible ? 'open' : 'closed');
}

function showWelcome() {
    const history = document.getElementById('chatHistory');
    releaseThumbnails(history);
    history.replaceChildren(document.getElementById('chatWelcome').content.cloneNode(true));
}

function askSuggestion(button) {
    if (!getAuthToken()) return openModal('loginModal');
    document.getElementById('chatInput').value = button.querySelector('span').textContent;
    sendChatMessage();
}

function handleChatKeyPress(event) {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
        event.preventDefault();
        sendChatMessage();
    }
}

function stopChatGeneration() {
    chatAbortController?.abort();
}

function setChatGenerating(generating) {
    document.getElementById('chatSendBtn').classList.toggle('hidden', generating);
    document.getElementById('chatStopBtn').classList.toggle('hidden', !generating);
    document.getElementById('chatInput').disabled = generating;
    document.querySelector('[title="新对话"]').disabled = generating;
}

function addSources(turn, sources) {
    const seen = new Set();
    for (const {hash, filename, source} of sources) {
        if (!/^[a-f0-9]{64}$/i.test(hash) || seen.has(hash) || !filename) continue;
        seen.add(hash);
        const button = document.createElement('button');
        button.className = 'source-card';
        button.disabled = !previewTag(filename);
        if (!button.disabled) {
            button.title = '预览 ' + filename;
            button.onclick = () => previewByHash(hash);
        }
        const detail = button.disabled ? '暂不支持预览' : source === 'opened' ? '已读取 · 点击预览' : '点击预览';
        button.innerHTML = `<span class="thumb">${coverContent(filename, hash)}</span>
            <span class="source-info"><span class="source-name">${escapeHtml(filename)}</span>
            <small>第 ${seen.size} 项 · ${detail}</small></span>${button.disabled ? '' : '<i class="fas fa-eye"></i>'}`;
        turn.append(button);
    }
    observeThumbnails(turn);
}

async function sendChatMessage() {
    const input = document.getElementById('chatInput');
    const prompt = input.value.trim();
    if (!prompt || chatAbortController) return;
    const token = getAuthToken();
    if (!token) return openModal('loginModal');
    const history = document.getElementById('chatHistory');
    history.querySelector('.welcome')?.remove();
    const mine = document.createElement('div');
    mine.className = 'chat-turn mine';
    mine.textContent = prompt;
    const turn = document.createElement('div');
    turn.className = 'chat-turn waiting';
    const text = document.createElement('span');
    text.className = 'ai-text';
    text.textContent = '云吞正在思考…';
    turn.append(text);
    history.append(mine, turn);
    history.scrollTop = history.scrollHeight;
    input.value = '';
    input.style.height = '';
    chatAbortController = new AbortController();
    setChatGenerating(true);
    let answer = '', complete = false;
    try {
        const state = window.SmartNASState;
        const response = await fetch(AGENT_BASE + '/api/agent/chat/stream', {
            method: 'POST', signal: chatAbortController.signal,
            headers: {'Content-Type': 'application/json', Authorization: 'Bearer ' + token},
            body: JSON.stringify({prompt,
                visible: state.showingTrash ? [] : state.files.map(file => file.hash),
                directory: state.showingTrash ? null : state.currentDirectory
            })
        });
        if (!response.ok) throw new Error(response.status === 401 ? '请重新登录' : '助手暂时无法连接，请稍后重试');
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        while (!complete) {
            const {value, done} = await reader.read();
            if (done) throw new Error('连接中断，请重试');
            buffer += decoder.decode(value, {stream: true});
            const lines = buffer.split('\n');
            buffer = lines.pop();
            for (const line of lines) {
                if (!line.startsWith('data:')) continue;
                const event = JSON.parse(line.slice(5));
                if (event.type === 'error') throw new Error(event.message || '回答失败');
                if (event.type === 'status' && !answer) text.textContent = event.message;
                if (event.type === 'replace') {
                    answer = event.content;
                    text.textContent = answer;
                    turn.classList.remove('waiting');
                }
                if (event.type === 'delta') {
                    answer += event.content;
                    text.textContent = answer;
                    turn.classList.remove('waiting');
                }
                if (event.type === 'done') {
                    complete = true;
                    const sources = event.sources || [];
                    if (sources.length && sources.every(s => ['catalog','exact'].includes(s.source))
                            && answer.includes('[来源 ')) text.textContent = answer.split('\n')[0];
                    if (event.proposal?.id) showFileProposal(turn, event.proposal);
                    else addSources(turn, sources);
                }
            }
            history.scrollTop = Math.min(history.scrollHeight, turn.offsetTop - history.offsetTop - 10);
        }
    } catch (error) {
        text.textContent = error.name === 'AbortError' ? '已停止接收回答' : (error.message || '连接失败，请重试').slice(0, 240);
    } finally {
        turn.classList.remove('waiting');
        chatAbortController = null;
        setChatGenerating(false);
        if (!document.querySelector('dialog[open]') && !document.body.classList.contains('ai-closed')) input.focus({preventScroll: true});
    }
}

async function clearChatHistory() {
    const token = getAuthToken();
    if (!token || chatAbortController) return;
    try {
        const res = await fetch(AGENT_BASE + '/api/agent/clear_history', {
            method: 'POST', headers: {Authorization: 'Bearer ' + token}
        });
        if (!res.ok) throw new Error();
        showWelcome();
        document.getElementById('chatInput').value = '';
    } catch { showToast('暂时无法新建对话', true); }
}

function showFileProposal(turn, proposal) {
    const {id, action, target, create, files} = proposal;
    const folder = action === 'delete_folder';
    const deleting = action === 'delete' || folder;
    const card = dialogText(turn, 'div', '', 'proposal-card');
    const list = dialogText(card, 'ul', '');
    if (folder) {
        const entry = dialogText(list, 'li', '');
        dialogText(entry, 'strong', target);
        dialogText(entry, 'small', '包含 ' + proposal.folderCount + ' 个子文件夹、' + proposal.fileCount + ' 个文件');
    }
    for (const file of files) {
        const entry = dialogText(list, 'li', '');
        dialogText(entry, 'strong', file.name);
        dialogText(entry, 'small', file.directory === '/' ? '根目录' : file.directory);
    }
    if (!deleting) dialogText(card, 'p', (create ? '将新建并移动至 ' : '移动至 ') + target, 'destination');
    const controls = dialogText(card, 'div', '', 'proposal-buttons');
    const cancel = dialogText(controls, 'button', '取消', 'ghost-btn');
    const approve = dialogText(controls, 'button', deleting ? '核对删除' : '确认移动', deleting ? 'danger-btn' : 'primary-btn');
    const status = turn.querySelector('.ai-text');
    let decided = false;
    async function decide(confirmed) {
        if (decided) return;
        decided = true;
        controls.remove();
        status.textContent = confirmed ? '正在处理…' : '已取消，文件未改动。';
        try {
            const res = await fetch(AGENT_BASE + '/api/agent/actions/decision', {
                method:'POST', headers:{Authorization:'Bearer ' + getAuthToken(), 'Content-Type':'application/json'},
                body: JSON.stringify({id, confirmed})
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || '操作失效，请刷新后重试。');
            status.textContent = data.message;
            const current = window.SmartNASState.currentDirectory;
            if (data.removedFolder && (current === data.removedFolder || current.startsWith(data.removedFolder + '/'))) {
                window.SmartNASState.currentDirectory = data.removedFolder.slice(0, data.removedFolder.lastIndexOf('/')) || '/';
            }
        } catch (error) {
            if (confirmed) status.textContent = error instanceof TypeError ? '连接中断，请查看操作记录核对结果。' : error.message;
        } finally {
            card.remove();
            if (confirmed) { fetchFileList(); refreshUsage(); }
        }
    }
    cancel.onclick = () => decide(false);
    approve.onclick = () => {
        if (!deleting) return decide(true);
        const view = driveDialog('confirm-dialog', '移入回收站？', 'fa-trash-can');
        view.caption.textContent = folder ? '请核对整个文件夹的删除范围' : '请核对云吞选中的 ' + files.length + ' 个文件';
        view.body.append(list.cloneNode(true));
        dialogText(view.body, 'p', folder ? '整个文件夹及所含文件将移入回收站，可一起恢复。' : '确认后文件会移入回收站，可从回收站恢复。');
        const no = dialogText(view.footer, 'button', '取消', 'ghost-btn');
        const yes = dialogText(view.footer, 'button', '确认移入回收站', 'danger-btn');
        no.onclick = () => view.dialog.close();
        yes.onclick = () => view.dialog.close('confirmed');
        view.dialog.addEventListener('close', () => decide(view.dialog.returnValue === 'confirmed'), {once:true});
        no.focus();
    };
    if (deleting) approve.click();
}
