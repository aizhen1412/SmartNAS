        // --- 模态框逻辑 ---
        function openModal(id) {
            document.getElementById(id).classList.add('active');
        }
        function closeModal(id) {
            document.getElementById(id).classList.remove('active');
            // 清空输入框
            const inputs = document.getElementById(id).querySelectorAll('input');
            inputs.forEach(input => input.value = '');
        }

        const APP_PROTOCOL = window.location.protocol === 'https:' ? 'https:' : 'http:';
        const APP_HOST = window.location.hostname || 'localhost';
        const API_BASE = window.location.origin;
        let AGENT_BASE = API_BASE;
        const runtimeConfig = window.SmartNASState.runtimeConfig;

        async function loadRuntimeConfig() {
            try {
                const response = await fetch(`${API_BASE}/api/config`);
                if (!response.ok) return;
                const config = await response.json();
                if (response.headers.get('X-SmartNAS-Agent') === 'same-origin') AGENT_BASE = API_BASE;
                else if (config.agentPort) AGENT_BASE = `${APP_PROTOCOL}//${APP_HOST}:${config.agentPort}`;
                runtimeConfig.uploadChunkSize = config.uploadChunkSize || runtimeConfig.uploadChunkSize;
                runtimeConfig.uploadConcurrency = config.uploadConcurrency || runtimeConfig.uploadConcurrency;
                runtimeConfig.webCryptoLimit = config.webCryptoLimit || runtimeConfig.webCryptoLimit;
            } catch (error) {
                console.warn('运行时配置加载失败，使用默认值', error);
            }
        }

        function showToast(msg, isError = false) {
            const toast = document.getElementById('toast');
            document.getElementById('toastMsg').innerText = msg;
            toast.style.backgroundColor = isError ? '#ef4444' : '#374151';
            toast.classList.remove('translate-y-20', 'opacity-0');
            setTimeout(() => {
                toast.classList.add('translate-y-20', 'opacity-0');
            }, 3000);
        }

        // --- 核心逻辑：UI 更新 ---
        let summaryTasksByHash = {};
        let summaryPollTimer = null;
        let pendingMoveFolderPath = '';
        let pendingRename = null;

        function checkAuth() {
            const user = localStorage.getItem('username');
            const token = getAuthToken();
            const userInfoDiv = document.getElementById('user-info');
            updateChatAuthState(Boolean(user && token));

            if (user && token) {
                userInfoDiv.innerHTML = `
                    <div class="user-account" title="${escapeHtml(user)}">
                        <span class="avatar">${escapeHtml(user[0].toUpperCase())}</span>
                        <span class="account-name">${escapeHtml(user)}</span>
                        <button onclick="logout()" class="icon-btn" title="注销"><i class="fas fa-arrow-right-from-bracket"></i></button>
                    </div>`;
                refreshUsage();
                syncResourcePage();
                fetchFileList(); // 登录状态下加载文件
                loadSummaryTasks();
                ensureMissingSummaries();
                ensureSearchIndex();
            } else {
                userInfoDiv.innerHTML = `
                    <button onclick="openModal('loginModal')" class="ghost-btn h-10 px-4 text-sm font-bold">登录</button>
                `;
                document.getElementById('file-list').innerHTML = '<div class="empty"><i class="fas fa-lock"></i><button class="primary-btn" onclick="openModal(&quot;loginModal&quot;)">登录查看我的文件</button></div>';
            }
        }

        function logout() {
            localStorage.removeItem('username');
            localStorage.removeItem('token');
            localStorage.removeItem('smartnas_token');
            location.reload(); // 刷新页面恢复初始状态
        }

        function getAuthToken() {
            const token = localStorage.getItem('token') || localStorage.getItem('smartnas_token');
            if (token && !localStorage.getItem('token')) {
                localStorage.setItem('token', token);
            }
            return token;
        }

        function updateChatAuthState(isAuthed) {
            const input = document.getElementById('chatInput');
            const sendButton = document.getElementById('chatSendBtn');
            if (!input || !sendButton) return;

            input.disabled = !isAuthed;
            input.placeholder = isAuthed ? '想找什么？问问云吞' : '登录后使用云吞';
            sendButton.disabled = !isAuthed;
            sendButton.classList.toggle('cursor-not-allowed', !isAuthed);
            sendButton.classList.toggle('opacity-50', !isAuthed);
        }

        // --- 核心逻辑：获取文件列表 ---
        async function submitLogin() {
            const user = document.getElementById('loginUser').value.trim();
            const pwd = document.getElementById('loginPwd').value;
            if (!user || !pwd) {
                showToast("用户名和密码不能为空", true);
                return;
            }
            try {
                const response = await fetch(`${API_BASE}/login`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ user, password: pwd })
                });
                if (response.ok) {
                    localStorage.setItem('username', user); // 核心：保存登录态
                    const data = await response.json();
                    localStorage.setItem('token', data.token); // 保存 JWT token
                    closeModal('loginModal');
                    checkAuth(); // 立即更新 UI
                } else {
                    showToast("登录失败，请检查用户名或密码", true);
                }
            } catch (e) {
                console.error(e);
                showToast("网络请求失败", true);
            }
        }
