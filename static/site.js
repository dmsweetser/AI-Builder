// === Stateless UI — All state comes from /api/state ===
// The UI is purely presentational. It fetches everything from the backend
// and renders accordingly. No localStorage, no client-side caching.

let _uiState = {};        // Current state payload from /api/state
let _pollInterval = null;  // Polling timer handle
let _showArchived = false; // Filter toggle (kept in memory only)
let currentProjectId = null; // Currently selected project
let chatId = null;         // Currently open chat
let AVAILABLE_TOOLS = [];  // All tool names (loaded from backend)
let TOOL_DEFINITIONS = {}; // tool_name → {description, parameters} (loaded from /api/tools/definitions)
let _loadingScreenEl = null; // Cached reference to loading screen element


// === Core State Fetch ===
async function fetchState() {
    try {
        const resp = await fetch('/api/state' + (_showArchived ? '?archived=true' : ''));
        if (resp.ok) {
            _uiState = await resp.json();
            return _uiState;
        }
    } catch (e) {
        console.error('State fetch failed:', e);
    }
    return _uiState;
}

// === Init ===
async function initUI() {
    await fetchState();

    fetch('/api/tools/status')
        .then(function(r) { return r.json(); })
        .then(function(toolStatus) {
            AVAILABLE_TOOLS = Object.keys(toolStatus).sort();
            // Also fetch full definitions for tooltips
            fetch('/api/tools/definitions')
                .then(function(r) { return r.json(); })
                .then(function(defs) { TOOL_DEFINITIONS = defs || {}; })
                .catch(function() {});
            var detailsSelector = document.getElementById('details-tool-selector');
            if (detailsSelector) {
                var projectId = document.getElementById('run-project-id')?.value;
                if (projectId) {
                    fetch('/api/projects/' + projectId + '/tools')
                        .then(function(r) { return r.json(); })
                        .then(function(toolData) {
                            buildToolSelector(toolData.disabled_tools || [], toolData.custom_tools || []);
                        }).catch(function() {});
                }
            }
            var addSelector = document.getElementById('add-tool-selector');
            if (addSelector) {
                buildToolSelectorForElement('add-tool-selector', []);
            }
        })
        .catch(function(err) { console.warn('Failed to load tools status:', err); });

    renderProjects();
    loadKBDomains();
    loadChats();

    if (_pollInterval) clearInterval(_pollInterval);
    _pollInterval = setInterval(async () => {
        await fetchState();
        const activePanel = document.querySelector('.panel.active');
        if (activePanel) {
            const panelId = activePanel.id;
            if (panelId === 'projects-panel' || panelId === 'project-details-panel') renderProjects();
             else if (panelId === 'chat-panel') loadChats();
        }
    }, 1000);

    // Fade out loading screen after minimum time or when state is ready
    setTimeout(() => {
        const ls = document.getElementById('loading-screen');
        if (ls) {
            ls.classList.add('fade-out');
        }
    }, 3000);

}

// === Tab Management ===
function showTab(tabName) {
    document.querySelectorAll('.panel').forEach(function(p) {
        p.classList.remove('active');
    });
    document.querySelectorAll('.tab-btn').forEach(function(b) {
        b.classList.remove('active');
        b.setAttribute('aria-selected', 'false');
        b.setAttribute('tabindex', '-1');
    });
    var panel = document.getElementById(tabName + '-panel');
    if (panel) panel.classList.add('active');
    document.querySelectorAll('.tab-btn').forEach(function(b) {
        if (b.getAttribute('data-tab') === tabName) {
            b.classList.add('active');
            b.setAttribute('aria-selected', 'true');
            b.setAttribute('tabindex', '0');
        }
    });
    if (tabName === 'settings') {
        loadSettingsUI();
        document.querySelector('.main-content').style.paddingBottom = '250px';
    }
    if (tabName === 'chat') loadChats();
    if (tabName === 'kb') loadKBDomains();
    if (tabName === 'logs') {
        loadLogs();
        populateLogSelectors();
    }
}
// === Project Form Toggle ===
function toggleCreateForm() {
    var form = document.getElementById('create-project-form');
    if (form) {
        var isVisible = form.style.display === 'block';
        form.style.display = isVisible ? 'none' : 'block';
    }
}

// === Project Management ===
function renderProjects() {
    var projectList = document.getElementById('project-list');
    if (!projectList) return;
    projectList.innerHTML = '';
    var projects = _uiState.projects || [];

    if (projects.length === 0) {
        projectList.innerHTML = '<div class="note">NO PROJECTS FOUND. ADD ONE BELOW.</div>';
        return;
    }

    projects.forEach(function(project) {
        var projectItem = document.createElement('div');
        projectItem.className = 'project-item';
        projectItem.id = 'proj-' + project.id;
        projectItem.onclick = function() { selectProject(project.id); };

        // Build header
        var header = document.createElement('div');
        header.className = 'project-item-header';
        var nameSpan = document.createElement('span');
        nameSpan.className = 'project-item-name';
        nameSpan.textContent = project.name || 'Untitled';
        header.appendChild(nameSpan);

        // Status badge
        var statusBadge = document.createElement('span');
        var isRunning = _uiState.running && _uiState.running.some(function(r) { return r.project_id === project.id; });
        var status = project.status || 'idle';
        if (isRunning) {
            status = 'running';
        }
        statusBadge.className = 'project-item-status';
        if (status === 'running') {
            statusBadge.classList.add('running');
            statusBadge.textContent = 'RUNNING';
        } else {
            statusBadge.classList.add('stopped');
            statusBadge.textContent = 'IDLE';
        }
        header.appendChild(statusBadge);
        projectItem.appendChild(header);

        // Build meta
        var meta = document.createElement('div');
        meta.className = 'project-item-meta';
        var pathSpan = document.createElement('span');
        pathSpan.className = 'project-item-path';
        pathSpan.textContent = project.rootDirectory || '';
        meta.appendChild(pathSpan);

        // Actions
        var actions = document.createElement('div');
        actions.className = 'project-item-actions';

        // VIEW button — always visible
        var viewBtn = document.createElement('button');
        viewBtn.className = 'btn btn-sm btn-info';
        viewBtn.textContent = '👁 VIEW';
        viewBtn.onclick = function(e) {
            e.stopPropagation();
            openViewInNewTab(project.id);
        };

        // RUN button
        var runBtn = document.createElement('button');
        runBtn.className = 'btn btn-sm btn-primary';
        runBtn.textContent = 'RUN';
        if (status === 'running') {
            runBtn.disabled = true;
            runBtn.style.opacity = '0.4';
            runBtn.style.cursor = 'not-allowed';
            runBtn.textContent = 'RUNNING';
        }
        runBtn.onclick = function(e) { e.stopPropagation(); runProjectFromList(project); };

        // STOP button — only when running
        var stopBtn = document.createElement('button');
        stopBtn.className = 'btn btn-sm btn-danger';
        stopBtn.textContent = 'STOP';
        stopBtn.onclick = function(e) { e.stopPropagation(); stopProject(project.id); };
        if (status === 'running') {
            actions.appendChild(viewBtn);
            actions.appendChild(runBtn);
            actions.appendChild(stopBtn);
        } else {
            actions.appendChild(viewBtn);
            actions.appendChild(runBtn);
            stopBtn.style.display = 'none';
            actions.appendChild(stopBtn);
        }

        // Archive button
        var archiveBtn = document.createElement('button');
        archiveBtn.className = 'btn btn-sm btn-secondary';
        archiveBtn.textContent = project.isArchived ? '📤' : '📦';
        archiveBtn.title = project.isArchived ? 'Unarchive' : 'Archive';
        archiveBtn.onclick = function(e) { e.stopPropagation(); archiveProject(project.id, project.isArchived, e.target); };
        actions.appendChild(archiveBtn);

        // Delete button
        var delBtn = document.createElement('button');
        delBtn.className = 'btn btn-sm btn-danger';
        delBtn.textContent = 'DEL';
        delBtn.onclick = function(e) { e.stopPropagation(); deleteProject(project.id); };
        actions.appendChild(delBtn);

        meta.appendChild(actions);
        projectItem.appendChild(meta);
        projectList.appendChild(projectItem);
    });
}

// Run a project by ID (used from details panel)
function runProject(projectId) {
    if (!projectId) { showNotification('No project selected.', 'warning'); return; }
    var project = (_uiState.projects || []).find(function(p) { return p.id === projectId; });
    if (!project) {
        fetch('/api/projects/' + projectId)
            .then(function(r) { return r.json(); })
            .then(function(proj) { _runProject(proj); })
            .catch(function(err) { showNotification('Failed to load project.', 'error'); });
    } else {
        _runProject(project);
    }
}

function _runProject(project) {
    // Always read the latest values from the form fields so that
    // unsaved edits (instructions, rootDirectory) are picked up even
    // when the in-memory _uiState is stale.
    var rootDir = document.getElementById('details-root-dir')?.value || project.rootDirectory || '';
    var instructions = document.getElementById('details-instructions')?.value || project.instructions || '';

    if (!rootDir) { showNotification('Please set a root directory first.', 'info'); return; }

    var runBtn = document.getElementById('details-run-btn');
    if (runBtn) { runBtn.disabled = true; runBtn.innerHTML = '<span class="run-spinner"></span> RUNNING...'; }

    // Persist the (possibly edited) project to disk BEFORE running so
    // that the project file reflects what the engine will actually use.
    // IMPORTANT: must wait for the save to complete before starting the run.
    saveProjectChanges()
        .then(function() {
            return fetch('/api/projects/' + project.id + '/run', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ project_id: project.id, rootDirectory: rootDir, instructions: instructions })
            });
        })
        .then(function(response) {
            if (!response.ok) throw new Error('Failed to start project run');
            return response.json();
        })
        .then(function(data) {
            if (data.error) throw new Error(data.error);
            openViewInNewTab(project.id);
            showNotification('Run started — VIEW opened.', 'success');
            fetchState();
        })
        .catch(function(err) {
            console.error('Project run error:', err);
            showNotification('Failed to start run: ' + err.message, 'error');
        })
        .finally(function() {
            if (runBtn) { runBtn.disabled = false; runBtn.innerHTML = 'RUN AI BUILDER'; }
        });
}

// Run a project directly from the project list
function runProjectFromList(project) {
    var rootDir = project.rootDirectory || '';
    var instructions = project.instructions || '';

    if (!rootDir) { showNotification('Please set a root directory first.', 'info'); return; }

    var runBtn = document.getElementById('details-run-btn');
    if (runBtn) { runBtn.disabled = true; runBtn.innerHTML = '<span class="run-spinner"></span> RUNNING...'; }

    fetch('/api/projects/' + project.id + '/run', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ project_id: project.id, rootDirectory: rootDir, instructions: instructions })
    })
    .then(function(response) {
        if (!response.ok) throw new Error('Failed to start project run');
        return response.json();
    })
    .then(function(data) {
        if (data.error) throw new Error(data.error);
        openViewInNewTab(project.id);
        showNotification('Run started — VIEW opened.', 'success');
        fetchState();
    })
    .catch(function(err) {
        console.error('Project run error:', err);
        showNotification('Failed to start run: ' + err.message, 'error');
    })
    .finally(function() {
        if (runBtn) { runBtn.disabled = false; runBtn.innerHTML = 'RUN AI BUILDER'; }
    });
}

function stopProject(projectId) {
    fetch('/api/projects/' + projectId + '/stop', { method: 'POST' }).catch(function() {});
    fetchState();
}

function selectProject(projectId) {
    currentProjectId = projectId;
    document.getElementById('projects-panel').classList.remove('active');
    document.getElementById('project-details-panel').classList.add('active');
    window.scrollTo(0, 0);

    var project = (_uiState.projects || []).find(function(p) { return p.id === projectId; });
    if (!project) {
        fetch('/api/projects/' + projectId)
            .then(function(r) { return r.json(); })
            .then(function(proj) {
                _populateProjectForm(proj);
            })
            .catch(function(err) {
                console.error('Failed to load project details:', err);
            });
    } else {
        _populateProjectForm(project);
    }
}

function _populateProjectForm(project) {
    var safeSet = function(id, val) { var el = document.getElementById(id); if (el) el.value = val; };
    safeSet('run-project-id', project.id);
    var nameEl = document.getElementById('details-project-name');
    if (nameEl) {
        nameEl.textContent = project.name || 'Untitled';
    }
    safeSet('details-project-name-form', project.name || '');
    safeSet('details-root-dir', project.rootDirectory || '');
    safeSet('details-instructions', project.instructions || '');

    // Load project tool preferences
    fetch('/api/projects/' + project.id + '/tools')
        .then(function(r) { return r.json(); })
        .then(function(toolData) {
            // If AVAILABLE_TOOLS hasn't loaded yet, poll until it does
            if (AVAILABLE_TOOLS.length === 0) {
                var attempts = 0;
                var retry = function() {
                    attempts++;
                    if (AVAILABLE_TOOLS.length > 0) {
                        buildToolSelector(toolData.disabled_tools || [], toolData.custom_tools || []);
                    } else if (attempts < 60) {
                        setTimeout(retry, 100);
                    } else {
                        // Timeout — render what we can
                        buildToolSelector(toolData.disabled_tools || [], toolData.custom_tools || []);
                    }
                };
                retry();
            } else {
                buildToolSelector(toolData.disabled_tools || [], toolData.custom_tools || []);
            }
        })
        .catch(function(err) {
            console.error('Failed to load project tools:', err);
            buildToolSelector(project.disabled_tools || [], []);
        });

    // Check for running engine
    var isRunning = _uiState.running && _uiState.running.some(function(r) { return r.project_id === project.id; });
    var liveBtn = document.getElementById('details-live-btn');
    var stopBtn = document.getElementById('details-stop-btn');
    if (liveBtn) liveBtn.style.display = 'inline-block';
    if (stopBtn) stopBtn.style.display = isRunning ? 'inline-block' : 'none';
}

function goBackToProjects() {
    saveProjectChanges().finally(function() {
        document.getElementById('project-details-panel').classList.remove('active');
        document.getElementById('projects-panel').classList.add('active');
        fetchState();
    });
}

function deleteProject(projectId) {
    if (!confirm('Are you sure you want to delete this project?')) return;
    fetch('/api/projects/' + projectId, { method: 'DELETE' })
        .then(function() { fetchState(); })
        .catch(function(err) { console.error('Failed to delete project:', err); });
}

function archiveProject(projectId, isArchived, btnEl) {
    var endpoint = isArchived ? 'unarchive' : 'archive';
    fetch('/api/projects/' + projectId + '/' + endpoint, { method: 'POST' })
        .then(function() { fetchState(); })
        .catch(function(err) { console.error('Failed to ' + endpoint + ' project:', err); });
}

function toggleArchived() {
    _showArchived = !_showArchived;
    var btn = document.getElementById('show-archived-btn');
    if (btn) btn.textContent = _showArchived ? 'HIDE ARCHIVED' : 'SHOW ARCHIVED';
    fetchState();
}

function saveProjectChanges() {
    var projectId = document.getElementById('run-project-id') ? document.getElementById('run-project-id').value : null;
    if (!projectId) return Promise.resolve();
    var formData = new FormData(document.getElementById('project-details-form'));
    var unchecked = document.querySelectorAll('#details-tool-selector input[type="checkbox"]:not(:checked)');
    var disabledTools = [];
    unchecked.forEach(function(cb) { disabledTools.push(cb.value); });
    // Save disabled_tools FIRST (chain via .then) so the project save sees the updated state
    var toolsPromise = fetch('/api/projects/' + projectId + '/tools', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({disabled_tools: disabledTools})
    }).then(function(r) { return r.json(); }).catch(function(err) { console.error('Failed to save project tools:', err); return {}; });
    // Save project data, then refresh state after BOTH complete
    return toolsPromise.then(function() {
        return fetch('/api/projects/' + projectId, { method: 'POST', body: formData })
            .then(function(res) { return res.json(); })
            .then(function(data) {
                if (data.status === 'saved') fetchState();
                return data;
            })
            .catch(function(err) { console.error('Failed to save project:', err); throw err; });
    });
}

// === Tool Selector ===
function buildToolSelector(disabledTools, customTools) {
    buildToolSelectorForElement('details-tool-selector', disabledTools, customTools);
}

// Build a tooltip string for a tool from its definition
function _buildToolTooltip(toolName) {
    var def = TOOL_DEFINITIONS[toolName];
    if (!def) return '';
    var parts = [];
    if (def.description) parts.push(def.description);
    if (def.parameters && Object.keys(def.parameters).length > 0) {
        var params = Object.keys(def.parameters).map(function(k) {
            return k + ': ' + def.parameters[k];
        });
        parts.push('Params: ' + params.join(', '));
    }
    return parts.join('\n\n');
}

// Build the inner HTML for a tool name with tooltip (if available)
function _toolNameHtml(toolName) {
    var tooltip = _buildToolTooltip(toolName);
    if (tooltip) {
        var escTooltip = tooltip.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
        return '<span class="tool-name-text" data-tooltip="' + escTooltip + '">' + escapeHtml(toolName) + '</span>';
    }
    return escapeHtml(toolName);
}

function buildToolSelectorForElement(elementId, disabledTools, customTools) {
    customTools = customTools || [];
    var container = document.getElementById(elementId);
    if (!container) return;
    var html = '';

    // Collect all tools: custom first, then built-in
    var allToolNames = [];

    if (customTools && customTools.length > 0) {
        html += '<div style="margin-bottom:12px;">';
        html += '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px;">' +
            '<span style="font-size:11px;font-weight:bold;color:var(--text-muted);">CUSTOM TOOLS (project-local)</span>' +
            '<span style="font-size:10px;color:var(--text-muted);width:70%;">' +
            '<button type="button" class="btn btn-xs btn-secondary" onclick="toggleAllToolCheckboxes(\'' + elementId + '\', true, \'custom\')" style="font-size:10px;padding:2px 6px;">CHECK ALL</button> ' +
            '<button type="button" class="btn btn-xs btn-secondary" onclick="toggleAllToolCheckboxes(\'' + elementId + '\', false, \'custom\')" style="font-size:10px;padding:2px 6px;">UNCHECK ALL</button>' +
            '</span></div>';
        html += '<div class="tool-selector-grid">';
        customTools.forEach(function(toolName) {
            allToolNames.push(toolName);
            var isChecked = disabledTools && disabledTools.indexOf(toolName) === -1;
            html += '<label class="tool-checkbox" style="display:flex;align-items:center;gap:6px;font-size:12px;padding:4px 8px;background:var(--muted);border-radius:4px;cursor:pointer;min-width:0;">' +
                '<input type="checkbox" class="tool-cb" data-toolname="' + escapeHtml(toolName) + '" value="' + toolName + '" data-tool-type="custom" ' + (isChecked ? 'checked' : '') + '>' +
                '<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1;">' + _toolNameHtml(toolName) + '</span> <span style="font-size:10px;color:var(--text-muted);white-space:nowrap;">(custom)</span></label>';
        });
        html += '</div></div>';
    }

    // Built-in tools section
    html += '<div style="margin-bottom:12px;">';
    html += '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px;">' +
        '<span style="font-size:11px;font-weight:bold;color:var(--text-muted);">BUILT-IN TOOLS</span>' +
        '<span style="font-size:10px;color:var(--text-muted);width:70%;">' +
        '<button type="button" class="btn btn-xs btn-secondary" onclick="toggleAllToolCheckboxes(\'' + elementId + '\', true, \'builtin\')" style="font-size:10px;padding:2px 6px;">CHECK ALL</button> ' +
        '<button type="button" class="btn btn-xs btn-secondary" onclick="toggleAllToolCheckboxes(\'' + elementId + '\', false, \'builtin\')" style="font-size:10px;padding:2px 6px;">UNCHECK ALL</button>' +
        '</span></div>';
    html += '<div class="tool-selector-grid">';
    var tools = (AVAILABLE_TOOLS && AVAILABLE_TOOLS.length > 0) ? AVAILABLE_TOOLS.slice().sort() : [];
    if (tools.length === 0) {
        html += '<div style="color:var(--text-muted);font-size:11px;padding:4px 0;">Loading tools...</div>';
    }
    tools.forEach(function(toolName) {
        allToolNames.push(toolName);
        var isChecked = disabledTools && disabledTools.indexOf(toolName) === -1;
        html += '<label class="tool-checkbox" style="display:flex;align-items:center;gap:6px;font-size:12px;padding:4px 8px;background:var(--muted);border-radius:4px;cursor:pointer;min-width:0;">' +
            '<input type="checkbox" class="tool-cb" data-toolname="' + escapeHtml(toolName) + '" value="' + toolName + '" data-tool-type="builtin" ' + (isChecked ? 'checked' : '') + '>' +
            '<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1;">' + _toolNameHtml(toolName) + '</span></label>';
    });
    html += '</div></div>';

    html += '<div style="color:var(--text-muted);font-size:11px;padding:4px 0;">Checked = enabled. Uncheck to disable.</div>';
    container.innerHTML = html;
}

// Toggle all checkboxes in a tool selector container
function toggleAllToolCheckboxes(elementId, checked, toolType) {
    var container = document.getElementById(elementId);
    if (!container) return;
    var checkboxes;
    if (toolType === 'custom') {
        checkboxes = container.querySelectorAll('.tool-cb[data-tool-type="custom"]');
    } else if (toolType === 'builtin') {
        checkboxes = container.querySelectorAll('.tool-cb[data-tool-type="builtin"]');
    } else {
        // Legacy: no toolType specified, toggle all (backward compat)
        checkboxes = container.querySelectorAll('.tool-cb');
    }
    checkboxes.forEach(function(cb) { cb.checked = checked; });
}

// === Chat ===
function loadChats() {
    fetch('/api/chats')
        .then(function(r) { return r.json(); })
        .then(function(chats) {
            var list = document.getElementById('chat-list');
            if (!list) return;
            list.innerHTML = '';
            if (!chats.length) { list.innerHTML = '<div class="note">NO CHATS FOUND.</div>'; return; }
            chats.forEach(function(chat) {
                var item = document.createElement('div');
                item.className = 'chat-item';
                var nameSpan = document.createElement('span');
                nameSpan.className = 'chat-item-name';
                nameSpan.textContent = chat.title || 'New Chat';
                item.appendChild(nameSpan);
                item.onclick = function() { openChat(chat.id); };
                list.appendChild(item);
            });
        })
        .catch(function(err) { console.error('Failed to load chats:', err); });
}

function newChat() {
    showTab('chat');
    fetch('/api/chats', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ timestamp: new Date().toISOString() }) })
        .then(function(r) { return r.json(); })
        .then(function(data) { loadChats(); openChat(data.id); })
        .catch(function(err) { console.error('Failed to create chat:', err); });
}

function openChat(id) {
    chatId = id;
    fetch('/api/chats/' + id)
        .then(function(r) { return r.json(); })
        .then(function(chat) {
            var log = document.getElementById('chat-log');
            var controls = document.getElementById('chat-controls-container');
            var input = document.getElementById('chat-input');
            var sendBtn = document.getElementById('send-chat-btn');
            if (log) {
                log.style.display = 'block';
                log.innerHTML = '';
                chat.messages.forEach(function(msg) {
                    var div = document.createElement('div');
                    div.className = 'chat-msg ' + (msg.role === 'user' ? 'user' : 'ai');
                    var roleLabel = msg.role === 'user' ? 'YOU' : 'AI';
                    var bodyDiv = document.createElement('div');
                    bodyDiv.className = 'chat-msg-body';
                    var msgContent = msg.content || '';
                    var msgImage = msg.image || '';
                    var bodyHtml = '';
                    if (msgContent) {
                        bodyHtml += '<div class="chat-msg-text">' + markdownToHtml(msgContent) + '</div>';
                    }
                    bodyDiv.innerHTML = bodyHtml;
                    var headerDiv = document.createElement('div');
                    headerDiv.className = 'chat-msg-header';
                    var roleSpan = document.createElement('span');
                    roleSpan.className = 'chat-msg-role';
                    roleSpan.textContent = roleLabel;
                    headerDiv.appendChild(roleSpan);
                    div.appendChild(headerDiv);
                    div.appendChild(bodyDiv);
                    var copyBtn = document.createElement('button');
                    copyBtn.className = 'copy-btn';
                    copyBtn.textContent = 'COPY';
                    copyBtn.onclick = function(e) { e.stopPropagation(); copyToClipboard(getChatMessageText(div), copyBtn); };
                    var bodyWrapper = document.createElement('div');
                    bodyWrapper.style.position = 'relative';
                    bodyWrapper.appendChild(bodyDiv);
                    bodyWrapper.appendChild(copyBtn);
                    div.appendChild(bodyWrapper);
                    log.appendChild(div);
                });
                log.scrollTop = log.scrollHeight;
            }
            var chatView = document.getElementById('chat-view');
            if (chatView) chatView.style.display = 'flex';
            if (controls) controls.style.display = 'flex';
            if (input) input.disabled = false;
            if (sendBtn) sendBtn.disabled = false;
            loadChats();
        })
        .catch(function(err) { console.error('Failed to load chat:', err); });
}

function sendChat() {
    var input = document.getElementById('chat-input');
    var content = input.value.trim();
    if (!content) return;
    var log = document.getElementById('chat-log');
    var sendBtn = document.getElementById('send-chat-btn');
    sendBtn.disabled = true;
    input.disabled = true;

    var userDiv = document.createElement('div');
    userDiv.className = 'chat-msg user';
    var userBody = document.createElement('div');
    userBody.className = 'chat-msg-body';
    userBody.innerHTML = '<div class="chat-msg-text">' + markdownToHtml(content) + '</div>';
    var userHeader = document.createElement('div');
    userHeader.className = 'chat-msg-header';
    var userRole = document.createElement('span');
    userRole.className = 'chat-msg-role';
    userRole.textContent = 'YOU';
    userHeader.appendChild(userRole);
    userDiv.appendChild(userHeader);
    var userCopyBtn = document.createElement('button');
    userCopyBtn.className = 'copy-btn';
    userCopyBtn.textContent = 'COPY';
    userCopyBtn.onclick = function(e) { e.stopPropagation(); copyToClipboard(getChatMessageText(userDiv), userCopyBtn); };
    var userBodyWrapper = document.createElement('div');
    userBodyWrapper.style.position = 'relative';
    userBodyWrapper.appendChild(userBody);
    userBodyWrapper.appendChild(userCopyBtn);
    userDiv.appendChild(userBodyWrapper);
    log.appendChild(userDiv);
    input.value = '';
    log.scrollTop = log.scrollHeight;

    // Create a placeholder div for the AI's streaming response
    var aiDiv = document.createElement('div');
    aiDiv.className = 'chat-msg ai';
    var aiHeader = document.createElement('div');
    aiHeader.className = 'chat-msg-header';
    var aiRole = document.createElement('span');
    aiRole.className = 'chat-msg-role';
    aiRole.textContent = 'AI';
    aiHeader.appendChild(aiRole);
    aiDiv.appendChild(aiHeader);
    var aiBodyDiv = document.createElement('div');
    aiBodyDiv.className = 'chat-msg-body';
    aiBodyDiv.innerHTML = '<div class="chat-msg-text"></div>';
    var aiBodyWrapper = document.createElement('div');
    aiBodyWrapper.style.position = 'relative';
    aiBodyWrapper.appendChild(aiBodyDiv);
    aiDiv.appendChild(aiBodyWrapper);
    log.appendChild(aiDiv);
    log.scrollTop = log.scrollHeight;

    var payload = { content: content };
    fetch('/api/chats/' + chatId + '/messages', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
    })
    .then(function(response) {
        var reader = response.body.getReader();
        var decoder = new TextDecoder();
        var buffer = '';
        function read() {
            reader.read().then(function(result) {
                var done = result.done;
                var value = result.value;
                if (done) { sendBtn.disabled = false; input.disabled = false; log.scrollTop = log.scrollHeight; loadChats(); return; }
                buffer += decoder.decode(value, { stream: true });
                if (aiBodyDiv) aiBodyDiv.innerHTML = markdownToHtml(buffer);
                log.scrollTop = log.scrollHeight;
                setTimeout(read, 0);
            });
        }
        read();
    })
    .catch(function(err) { console.error('Chat error:', err); sendBtn.disabled = false; input.disabled = false; });
}

// === Image Attachment === REMOVED

// Chat enter key handler
document.addEventListener('keydown', function(e) {
    if (e.key === 'Enter' && !e.shiftKey) {
        var chatInput = document.getElementById('chat-input');
        if (chatInput && document.activeElement === chatInput) {
            e.preventDefault();
            sendChat();
        }
    }
});

// === Settings ===
function loadSettingsUI() {
    var settings = _uiState.settings || {};
    var set = function(id, val) { var el = document.getElementById(id); if (el) el.value = val; };
    set('set-custom-endpoint-url', settings.custom_endpoint_url || '');
    set('set-custom-api-key', settings.custom_api_key || '');
    set('set-custom-model-name', settings.custom_model_name || '');
    var sslEl = document.getElementById('set-custom-verify-ssl');
    if (sslEl) sslEl.checked = settings.custom_verify_ssl;
    set('set-max-steps', settings.max_steps || '50');
    set('set-timeout', settings.timeout || '3600');
    set('set-max-tool-result-length', settings.max_tool_result_length || '10000');
    set('set-max-context-tokens', settings.max_context_tokens || '0');
    set('set-root-dir', settings.root_directory || '');
    set('set-jd-cli', settings.jd_cli_path || '');
    set('set-java-home', settings.java_home || '');
    set('set-dotnet-cli', settings.dotnet_cli_path || '');
    set('set-shared-tools-dir', settings.shared_tools_dir || '');
    set('set-shared-kb-path', settings.shared_kb_path || '');

}

// Poll the log endpoint and update the inline log panel
function saveSettings() {
    var settings = {
        root_directory: document.getElementById('set-root-dir').value,
        jd_cli_path: document.getElementById('set-jd-cli').value,
        java_home: document.getElementById('set-java-home').value,
        dotnet_cli_path: document.getElementById('set-dotnet-cli').value,
        custom_endpoint_url: document.getElementById('set-custom-endpoint-url').value,
        custom_api_key: document.getElementById('set-custom-api-key').value,
        custom_model_name: document.getElementById('set-custom-model-name').value,
        custom_verify_ssl: document.getElementById('set-custom-verify-ssl').checked,
        max_steps: document.getElementById('set-max-steps').value,
        timeout: document.getElementById('set-timeout').value,
        max_tool_result_length: document.getElementById('set-max-tool-result-length').value,
        max_context_tokens: document.getElementById('set-max-context-tokens').value,
        shared_tools_dir: document.getElementById('set-shared-tools-dir').value,
        shared_kb_path: document.getElementById('set-shared-kb-path').value
    };
    fetch('/api/settings', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(settings) })
        .then(function(r) { return r.json(); })
        .then(function(data) {
            if (data.status === 'saved') { fetchState(); showNotification('Settings saved! Changes will apply on next run.', 'info'); }
            else showNotification('Failed to save settings: ' + (data.error || 'Unknown error'), 'info');
        })
        .catch(function(err) { console.error('Failed to save settings:', err); showNotification('Failed to save settings.', 'info'); });
}

function closeActionsModal() { document.getElementById('actions-modal').style.display = 'none'; }

function showNotification(message, type) {
    // Simple console log — notification modal removed
    console.log('[' + (type || 'info').toUpperCase() + '] ' + message);
}

// === Bash Tool Management === REMOVED
function openViewInNewTab(projectId) {
    var url = '/view/' + projectId;
    window.open(url, '_blank');
}

// === Utility Functions ===
function escapeHtml(str) {
    if (!str) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
}

function formatMarkdown(text) {
    if (!text) return '';
    var lines = text.split('\n');
    var html = [];
    for (var i = 0; i < lines.length; i++) {
        var line = lines[i].trim();
        if (line === '') { html.push('<br>'); continue; }
        if (line.startsWith('### ')) { html.push('<strong>' + escapeHtml(line.slice(4)) + '</strong>'); continue; }
        if (line.startsWith('## ')) { html.push('<strong style="font-size:12px;">' + escapeHtml(line.slice(3)) + '</strong>'); continue; }
        if (line.startsWith('# ')) { html.push('<strong style="font-size:13px;">' + escapeHtml(line.slice(2)) + '</strong>'); continue; }
        if (line.startsWith('- ')) { html.push('<div style="margin-left:8px;">• ' + escapeHtml(line.slice(2)) + '</div>'); continue; }
        if (line.startsWith('`') && line.endsWith('`')) { html.push('<code>' + escapeHtml(line.slice(1, -1)) + '</code>'); continue; }
        html.push(escapeHtml(line));
    }
    return html.join('\n');
}

function copyToClipboard(text, buttonEl) {
    if (!text) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(function() {
            if (buttonEl) {
                var original = buttonEl.textContent;
                buttonEl.textContent = 'COPIED!';
                setTimeout(function() { buttonEl.textContent = original; }, 1500);
            }
        }).catch(function(err) { console.error('Copy failed:', err); });
    } else {
        var textarea = document.createElement('textarea');
        textarea.value = text;
        textarea.style.position = 'fixed';
        textarea.style.opacity = '0';
        document.body.appendChild(textarea);
        textarea.select();
        try {
            document.execCommand('copy');
            if (buttonEl) {
                var original = buttonEl.textContent;
                buttonEl.textContent = 'COPIED!';
                setTimeout(function() { buttonEl.textContent = original; }, 1500);
            }
        } catch (e) { console.error('Copy failed:', e); }
        document.body.removeChild(textarea);
    }
}

function getChatMessageText(msgElement) {
    var body = msgElement.querySelector('.chat-msg-body');
    if (!body) return '';
    return body.textContent || '';
}

function markdownToHtml(md) {
    if (!md) return '';
    // Extract fenced code blocks FIRST (raw), then escape the remaining
    // text before any markdown transform. The transforms only insert
    // tags we generate; user-supplied HTML is shown as literal text.
    var html = String(md);
    var codeBlocks = [];
    html = html.replace(/```([\s\S]*?)```/g, function(match, code) {
        var uniqueId = 'code-block-' + Math.random().toString(36).substr(2, 9);
        codeBlocks.push({ id: uniqueId, content: code.trim() });
        return '%%CODEBLOCK_' + uniqueId + '%%';
    });
    html = escapeHtml(html);
    html = html.replace(/`([^`]+)`/g, '<code>$1</code>');
    html = html.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>');
    html = html.replace(/\b\*(.+?)\*\b/g, '<em>$1</em>');
    html = html.replace(/^- (.+)$/gm, '<div style="margin-left:12px;">• $1</div>');
    html = html.replace(/\n\n/g, '<br><br>');
    html = html.replace(/\n/g, '<br>');
    codeBlocks.forEach(function(block) {
        var escaped = escapeHtml(block.content);
        var btnStyle = 'position:absolute;bottom:4px;right:4px;background:var(--wood);border:1px solid #000;padding:3px 8px;cursor:pointer;font-size:8px;color:#fff;z-index:10;border-radius:3px;font-family:\'Press Start 2P\',monospace;';
        html = html.replace('%%CODEBLOCK_' + block.id + '%%',
            '<div class="code-block-wrapper" data-code-id="' + block.id + '" style="position:relative;margin:4px 0;"><button class="pre-copy-btn" style="' + btnStyle + '">COPY</button><pre style="background:#111;padding:8px;border-radius:4px;overflow-x:auto;margin:0;"><code id="' + block.id + '" style="white-space:pre-wrap;">' + escaped + '</code></pre></div>');
    });
    return html;
}

// Event delegation for code block copy buttons
document.addEventListener('click', function(e) {
    var btn = e.target.closest('.pre-copy-btn');
    if (!btn) return;
    var wrapper = btn.closest('.code-block-wrapper');
    if (!wrapper) return;
    var codeId = wrapper.getAttribute('data-code-id');
    var el = document.getElementById(codeId);
    if (!el) return;
    var text = el.textContent || el.innerText || '';
    var decoded = text.replace(/&quot;/g, '"').replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>');
    var firstLineEnd = decoded.indexOf('\n');
    if (firstLineEnd !== -1) {
        decoded = decoded.substring(firstLineEnd + 1);
    }
    copyToClipboard(decoded, btn);
});

// === DOM Ready ===
document.addEventListener('DOMContentLoaded', function() {
    document.querySelectorAll('.tab-btn').forEach(function(btn) {
        btn.addEventListener('click', function() {
            var tabName = this.getAttribute('data-tab');
            showTab(tabName);
        });
    });

    var form = document.getElementById('add-project-form');
    if (form) {
        form.addEventListener('submit', function(e) {
            e.preventDefault();
            var formData = new FormData(this);
            var checkboxes = document.querySelectorAll('#add-tool-selector input[type="checkbox"]');
            var disabledTools = [];
            checkboxes.forEach(function(cb) {
                if (!cb.checked) {
                    disabledTools.push(cb.value);
                }
            });
            var formRef = this;
            fetch('/api/projects', { method: 'POST', body: formData })
                .then(function(res) { return res.json(); })
                .then(function(data) {
                    if (data.error) { showNotification('Error: ' + data.error, 'error'); }
                    else {
                        var pid = data.id;
                        if (pid && disabledTools.length > 0) {
                            fetch('/api/projects/' + pid + '/tools', {
                                method: 'POST',
                                headers: {'Content-Type': 'application/json'},
                                body: JSON.stringify({disabled_tools: disabledTools})
                            }).catch(function(err) { console.error('Failed to save disabled tools:', err); });
                        }
                        fetchState().then(function() {
                            renderProjects();
                        });
                        formRef.reset();
                        toggleCreateForm();
                    }
                })
                .catch(function(err) { console.error('Failed to create project:', err); });
        });
    }
});

// Initialize UI (script is at end of body, so DOMContentLoaded may have already fired)
if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initUI);
} else {
    initUI();
}

// ============================================================
// Knowledge Base Tab
// ============================================================
var _kbCurrentDomain = '';
var _kbCurrentProjectId = '';
var _kbShowArchived = false; // KB panel archived toggle

function toggleKBArchived() {
    _kbShowArchived = !_kbShowArchived;
    var btn = document.getElementById('kb-show-archived-btn');
    if (btn) btn.textContent = _kbShowArchived ? 'HIDE ARCHIVED' : 'SHOW ARCHIVED';
    loadKBEntries();
}

function loadKBDomains() {
    fetch('/api/kb/domains')
        .then(function(r) { return r.json(); })
        .then(function(domains) {
            var sel = document.getElementById('kb-domain-select');
            if (!sel) return;
            sel.innerHTML = '<option value="">Select domain...</option>';
            domains.forEach(function(d) {
                var opt = document.createElement('option');
                opt.value = d.domain + '|' + d.project_id;
                var parentLabel = d.parent_domain && d.parent_domain !== 'none' ? ' ↳ ' + d.parent_domain : '';
                opt.textContent = d.project_name + ' / ' + d.domain + ' (' + d.entry_count + ' entries)' + parentLabel;
                sel.appendChild(opt);
            });
        })
        .catch(function(err) {
            console.error('Failed to load KB domains:', err);
        });
}

function loadKBEntries() {
    var sel = document.getElementById('kb-domain-select');
    var val = sel.value;
    if (!val) {
        document.getElementById('kb-content').innerHTML = '<div class="loading">Select a domain to view knowledge base entries.</div>';
        _kbCurrentDomain = '';
        _kbCurrentProjectId = '';
        return;
    }
    var parts = val.split('|');
    var domain = parts[0];
    var projectId = parts[1];
    _kbCurrentDomain = domain;
    _kbCurrentProjectId = projectId;

    document.getElementById('kb-content').innerHTML = '<div class="loading">Loading entries...</div>';

    fetch('/api/kb/entries', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({domain: domain, project_id: projectId, show_archived: _kbShowArchived})
    })
    .then(function(r) {
        if (!r.ok) return r.text().then(function(text) { throw new Error(text); });
        return r.json();
    })
    .then(function(data) {
        renderKBContent(data);
    })
    .catch(function(err) {
        document.getElementById('kb-content').innerHTML = '<div class="loading">Error loading entries: ' + escapeHtml(err.message) + '</div>';
    });
}

function renderKBContent(data) {
    var container = document.getElementById('kb-content');
    var html = '';

    // Parent domain info
    if (data.parent_domain && data.parent_domain !== 'none') {
        html += '<div class="kb-map" style="border-color:var(--mc-gold);margin-bottom:8px;">';
        html += '<span style="font-size:9px;color:var(--mc-gold);">Parent domain: ' + escapeHtml(data.parent_domain) + '</span>';
        html += '</div>';
    }

    // Mental map
    if (data.map) {
        html += '<div class="kb-map">';
        html += '<h3>🗺️ ' + escapeHtml(data.map.title) + '</h3>';
        html += '<div class="kb-map-content" id="kb-map-view">' + formatMarkdown(data.map.content) + '</div>';
        html += '<div style="margin-top:8px;"><button class="btn btn-xs btn-secondary" onclick="editKBMap()">EDIT MAP</button></div>';
        html += '</div>';
    } else if (_kbCurrentDomain) {
        html += '<div class="kb-map">';
        html += '<h3>🗺️ Mental Map</h3>';
        html += '<div class="kb-map-content">No mental map yet for this domain.</div>';
        html += '<div style="margin-top:8px;"><button class="btn btn-xs btn-secondary" onclick="editKBMap()">CREATE MAP</button></div>';
        html += '</div>';
    }

    // Entries grouped by type
    if (data.entries && data.entries.length > 0) {
        var byType = {};
        data.entries.forEach(function(e) {
            if (!byType[e.type]) byType[e.type] = [];
            byType[e.type].push(e);
        });

        Object.keys(byType).sort().forEach(function(type) {
            html += '<div class="kb-type-section">';
            html += '<h3>' + escapeHtml(type.charAt(0).toUpperCase() + type.slice(1)) + ' (' + byType[type].length + ')</h3>';
            byType[type].forEach(function(e) {
                var archivedBadge = e.status === 'archived' ? ' <span style="font-size:9px;color:#e67e22;background:#fef5e7;padding:1px 4px;border-radius:2px;">ARCHIVED</span>' : '';
                html += '<div class="kb-entry">';
                html += '<div class="kb-entry-header">';
                html += '<strong>' + escapeHtml(e.title) + '</strong>' + archivedBadge;
                if (e.tags && e.tags.length > 0) {
                    html += ' <span class="kb-tags">';
                    e.tags.forEach(function(t) { html += '<span class="kb-tag">' + escapeHtml(t) + '</span>'; });
                    html += '</span>';
                }
                html += ' <span class="kb-meta">' + (e.created || '') + '</span>';
                var isArchived = e.status === 'archived';
                html += ' <button class="btn btn-xs ' + (isArchived ? 'btn-info' : 'btn-secondary') + '" onclick="archiveKBEntry(\'' + escapeHtml(e.filename) + '\', \'' + (isArchived ? 'unarchive' : 'archive') + '\')">' + (isArchived ? 'RESTORE' : 'ARCHIVE') + '</button>';
                html += '</div>';
                html += '<div class="kb-entry-content">' + formatMarkdown(e.content) + '</div>';
                html += '</div>';
            });
            html += '</div>';
        });
    } else if (!data.entries || data.entries.length === 0) {
        html += '<div class="loading">No entries yet. The agent will populate the KB as it works.</div>';
    }

    container.innerHTML = html;
}

function archiveKBEntry(filename, action) {
    if (!_kbCurrentDomain || !_kbCurrentProjectId) {
        showNotification('Please select a domain first.', 'error');
        return;
    }
    fetch('/api/kb/archive', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            domain: _kbCurrentDomain,
            project_id: _kbCurrentProjectId,
            filename: filename,
            action: action
        })
    })
    .then(function(r) { return r.json().then(function(d) { return {ok: r.ok, data: d}; }); })
    .then(function(res) {
        if (!res.ok || res.data.error) {
            showNotification((action === 'archive' ? 'Archive' : 'Restore') + ' failed: ' + (res.data.error || 'unknown error'), 'error');
            return;
        }
        showNotification('Entry ' + (action === 'archive' ? 'archived' : 'restored') + ': ' + filename, 'success');
        loadKBEntries();
    })
    .catch(function(err) {
        showNotification('Archive request failed: ' + err.message, 'error');
    });
}

function editKBMap() {
    if (!_kbCurrentDomain) {
        showNotification('Please select a domain first.', 'error');
        return;
    }
    var view = document.getElementById('kb-map-view');
    var container = document.querySelector('.kb-map');
    if (!container) return;
    // Fetch the raw file so the editor shows the exact body text.
    fetch('/api/kb/map?domain=' + encodeURIComponent(_kbCurrentDomain))
        .then(function(r) { return r.json(); })
        .then(function(data) {
            var raw = data.raw || '';
            // Strip frontmatter for editing — the server rebuilds it.
            var body = raw;
            if (raw.indexOf('---') === 0) {
                var parts = raw.split('---');
                if (parts.length >= 3) body = parts.slice(2).join('---').trim();
            }
            var editor = document.createElement('div');
            editor.innerHTML =
                '<textarea id="kb-map-editor" rows="16" style="width:100%;box-sizing:border-box;background:var(--mc-bg);color:var(--mc-text);border:2px solid var(--mc-border);padding:8px;font-family:monospace;font-size:11px;">' +
                escapeHtml(body) + '</textarea>' +
                '<div style="margin-top:8px;display:flex;gap:6px;">' +
                '<button class="btn btn-xs btn-info" onclick="saveKBMap()">SAVE MAP</button>' +
                '<button class="btn btn-xs btn-secondary" onclick="loadKBEntries()">CANCEL</button>' +
                '</div>';
            if (view) {
                view.replaceWith(editor);
            } else {
                container.appendChild(editor);
            }
            var ta = document.getElementById('kb-map-editor');
            if (ta) ta.focus();
        })
        .catch(function(err) {
            showNotification('Failed to load map for editing: ' + err.message, 'error');
        });
}

function saveKBMap() {
    var ta = document.getElementById('kb-map-editor');
    if (!ta || !_kbCurrentDomain) return;
    fetch('/api/kb/map', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            domain: _kbCurrentDomain,
            project_id: _kbCurrentProjectId,
            content: ta.value
        })
    })
    .then(function(r) { return r.json().then(function(d) { return {ok: r.ok, data: d}; }); })
    .then(function(res) {
        if (!res.ok || res.data.error) {
            showNotification('Map save failed: ' + (res.data.error || 'unknown error'), 'error');
            return;
        }
        showNotification('Mental map saved for domain: ' + _kbCurrentDomain, 'success');
        loadKBEntries();
    })
    .catch(function(err) {
        showNotification('Map save request failed: ' + err.message, 'error');
    });
}

function exportKB(format) {
    if (!_kbCurrentDomain || !_kbCurrentProjectId) {
        showNotification('Please select a domain first.', 'error');
        return;
    }

    fetch('/api/kb/export', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            domain: _kbCurrentDomain,
            project_id: _kbCurrentProjectId,
            format: format
        })
    })
    .then(function(r) { return r.json(); })
    .then(function(data) {
        if (data.error) {
            showNotification('Export failed: ' + data.error, 'error');
            return;
        }
        // Use blob download to avoid Windows path issues
        fetch('/api/kb/export/download?path=' + encodeURIComponent(data.path))
            .then(function(r) { return r.blob(); })
            .then(function(blob) {
                var url = URL.createObjectURL(blob);
                var a = document.createElement('a');
                a.href = url;
                a.download = data.filename || 'kb_export.' + (format === 'html' ? 'html' : format === 'confluence' ? 'txt' : 'md');
                document.body.appendChild(a);
                a.click();
                document.body.removeChild(a);
                URL.revokeObjectURL(url);
                showNotification('KB exported as ' + format.toUpperCase() + '.', 'success');
            })
            .catch(function(err) {
                // Fallback: try direct link download
                var a = document.createElement('a');
                a.href = '/kb_exports/' + data.filename;
                a.download = data.filename;
                a.click();
                showNotification('KB exported as ' + format.toUpperCase() + '.', 'success');
            });
    })
    .catch(function(err) {
        showNotification('Export failed: ' + err.message, 'error');
    });
}

function exportAllKB(format) {
    fetch('/api/kb/export', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            domain: '',
            project_id: '',
            format: 'all_' + format
        })
    })
    .then(function(r) { return r.json(); })
    .then(function(data) {
        if (data.error) {
            showNotification('Export failed: ' + data.error, 'error');
            return;
        }
        fetch('/api/kb/export/download?path=' + encodeURIComponent(data.path))
            .then(function(r) { return r.blob(); })
            .then(function(blob) {
                var url = URL.createObjectURL(blob);
                var a = document.createElement('a');
                a.href = url;
                a.download = data.filename || 'kb_all_export.' + (format === 'html' ? 'html' : format === 'confluence' ? 'txt' : 'md');
                document.body.appendChild(a);
                a.click();
                document.body.removeChild(a);
                URL.revokeObjectURL(url);
                showNotification('All KB domains exported as ' + format.toUpperCase() + '.', 'success');
            })
            .catch(function(err) {
                var a = document.createElement('a');
                a.href = '/kb_exports/' + data.filename;
                a.download = data.filename;
                a.click();
                showNotification('All KB domains exported as ' + format.toUpperCase() + '.', 'success');
            });
    })
    .catch(function(err) {
        showNotification('Export failed: ' + err.message, 'error');
    });
}

// ============================================================
// Logs Tab
// ============================================================
var _logsCache = [];
var _logsCacheType = '';

function loadLogs() {
    var sel = document.getElementById('log-type-select');
    var type = sel ? sel.value : 'app';
    var lines = document.getElementById('log-lines-input') ? document.getElementById('log-lines-input').value : 500;
    var content = document.getElementById('logs-content');

    if (!content) return;
    content.textContent = 'Loading logs...';

    var url = type === 'app'
        ? '/api/logs?lines=' + encodeURIComponent(lines)
        : '/api/logs/engine/' + encodeURIComponent(type) + '?lines=' + encodeURIComponent(lines);

    fetch(url)
        .then(function(r) { return r.json(); })
        .then(function(data) {
            if (data.error) {
                content.textContent = 'Error: ' + data.error;
                return;
            }
            _logsCache = data.lines || [];
            _logsCacheType = type;
            content.textContent = (data.lines || []).join('\n') || '(no log entries)';
            content.scrollTop = content.scrollHeight;
        })
        .catch(function(err) {
            content.textContent = 'Failed to load logs: ' + err.message;
        });
}

function populateLogSelectors() {
    var sel = document.getElementById('log-type-select');
    if (!sel) return;
    // Keep the first option (App Log), add project IDs
    var firstOpt = sel.options[0];
    sel.innerHTML = '';
    sel.appendChild(firstOpt);

    // Fetch project list and add each as a log option
    fetch('/api/projects')
        .then(function(r) { return r.json(); })
        .then(function(projects) {
            projects.forEach(function(p) {
                var opt = document.createElement('option');
                opt.value = p.id;
                opt.textContent = (p.name || p.id).substring(0, 30);
                sel.appendChild(opt);
            });
        })
        .catch(function() {});
}

function downloadLogs() {
    if (!_logsCache.length) {
        showNotification('No logs to download. Refresh first.', 'warning');
        return;
    }
    var text = _logsCache.join('\n');
    var blob = new Blob([text], {type: 'text/plain'});
    var url = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = url;
    a.download = 'ai_builder_' + _logsCacheType + '_' + new Date().toISOString().slice(0,10) + '.log';
    a.click();
    URL.revokeObjectURL(url);
}
