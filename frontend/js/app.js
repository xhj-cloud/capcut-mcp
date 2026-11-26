/**
 * Video AI Analyzer
 */
const API = '/api';
const $ = s => document.querySelector(s);
const $$ = s => document.querySelectorAll(s);

// 状态
const S = { folder: '', video: null, ws: null, clips: null };

// ==================== 初始化 ====================
document.addEventListener('DOMContentLoaded', () => {
    $$('.nav-btn').forEach(b => b.onclick = () => switchView(b.dataset.view));
    $('#upload-trigger-btn').onclick = () => switchView('upload');
    $('#refresh-btn').onclick = loadVideos;
    $('#search-input').oninput = debounce(loadVideos, 300);
    $('#new-folder-btn').onclick = () => { const n = prompt('文件夹名称:'); if (n) createFolder(n); };
    $('#upload-create-folder-btn').onclick = () => { const n = prompt('文件夹名称:'); if (n) createFolder(n).then(refreshFolderSelect); };
    $('#detail-modal .modal-overlay').onclick = closeDetail;
    $('#detail-modal .modal-close').onclick = closeDetail;

    initUpload();
    loadFolders();
    switchView('videos');
    checkHealth();
});

// ==================== 导航 ====================
function switchView(v) {
    $$('.nav-btn').forEach(b => b.classList.toggle('active', b.dataset.view === v));
    $$('.view').forEach(x => x.classList.toggle('active', x.id === 'view-' + v));
    if (v === 'videos') { loadFolders(); loadVideos(); }
    if (v === 'upload') refreshFolderSelect();
}

// ==================== 健康检查 ====================
async function checkHealth() {
    const d = $('#server-status .dot'), t = $('#server-status .status-text');
    d.className = 'dot checking'; t.textContent = '检查中...';
    try { const r = await fetch(API + '/health'); if (r.ok) { d.className = 'dot online'; t.textContent = '运行中'; } else throw 0; }
    catch { d.className = 'dot offline'; t.textContent = '离线'; }
}

// ==================== 文件夹 ====================
async function loadFolders() {
    try { const r = await fetch(API + '/videos/folders'); const d = await r.json();
        S.folders = d.folders || []; renderFolders(); } catch {}
}
function renderFolders() {
    const l = $('#folder-list'); let all = 0; S.folders.forEach(f => all += f.count);
    l.innerHTML = '<li class="folder-item ' + (S.folder === '' ? 'active' : '') + '" data-f="">📁 全部 <span class="folder-count">' + all + '</span></li>';
    S.folders.forEach(f => {
        if (f.name === '(根目录)') return;
        l.innerHTML += '<li class="folder-item ' + (S.folder === f.name ? 'active' : '') + '" data-f="' + f.name + '">📂 ' + f.name + ' <span class="folder-count">' + f.count + '</span><span class="folder-item-actions"><button data-del="' + f.name + '" title="删除空文件夹">✕</button></span></li>';
    });
    l.querySelectorAll('.folder-item').forEach(li => li.onclick = e => {
        if (e.target.closest('[data-del]')) return;
        S.folder = li.dataset.f; renderFolders(); loadVideos(); $('#view-title').textContent = S.folder ? '📂 ' + S.folder : '全部视频';
    });
    l.querySelectorAll('[data-del]').forEach(b => b.onclick = async e => {
        e.stopPropagation();
        try { await fetch(API + '/videos/folders/' + encodeURIComponent(b.dataset.del), { method: 'DELETE' }); loadFolders(); } catch { alert('删除失败(仅可删空文件夹)'); }
    });
}
async function createFolder(name) { await fetch(API + '/videos/folders', { method: 'POST', headers: { 'Content-Type': 'application/x-www-form-urlencoded' }, body: 'name=' + encodeURIComponent(name) }); loadFolders(); }
function refreshFolderSelect() {
    const s = $('#upload-folder-select'); s.innerHTML = '<option value="">(根目录)</option>';
    S.folders.forEach(f => { if (f.name !== '(根目录)') s.innerHTML += '<option value="' + f.name + '">' + f.name + '</option>'; });
}

// ==================== 视频列表 ====================
async function loadVideos() {
    const g = $('#video-grid'); const q = $('#search-input').value || '';
    try {
        const r = await fetch(API + '/videos?folder=' + encodeURIComponent(S.folder) + '&search=' + encodeURIComponent(q));
        S.videos = (await r.json()).videos || []; renderVideos(g);
    } catch { g.innerHTML = '<p class="empty-state">❌ 加载失败</p>'; }
}
function renderVideos(g) {
    if (!S.videos.length) { g.innerHTML = '<p class="empty-state">📭 暂无视频</p>'; return; }
    g.innerHTML = S.videos.map(v => {
        var num = v.video_number ? '<span class="video-number-badge">' + v.video_number + '</span>' : '';
        var tag = v.folder ? '<span class="video-folder-tag">📂 ' + v.folder + '</span>' : '';
        var badge = v.has_analysis ? '<span style="color:var(--success);font-size:0.75rem;">✅ 已分析</span>' : '<span style="color:var(--text-muted);font-size:0.75rem;">⏳ 未分析</span>';
        return '<div class="video-card" data-id="' + v.id + '"><div class="video-card-thumb">🎬</div><div class="video-card-body"><div class="video-card-name">' + num + tag + v.original_name + '</div><div class="video-card-meta">' +
            (v.duration_seconds ? '<span>⏱ ' + fmtDur(v.duration_seconds) + '</span>' : '') + (v.resolution ? '<span>📐 ' + v.resolution + '</span>' : '') + badge +
            '</div></div><div class="video-card-actions"><button class="btn btn-primary open-btn">打开</button><button class="btn btn-danger del-btn">删除</button></div></div>';
    }).join('');
    g.querySelectorAll('.open-btn').forEach(b => b.onclick = e => { e.stopPropagation(); openDetail(S.videos.find(v => v.id === b.closest('.video-card').dataset.id)); });
    g.querySelectorAll('.del-btn').forEach(b => b.onclick = async e => {
        e.stopPropagation(); var vid = b.closest('.video-card').dataset.id;
        if (confirm('删除此视频及分析？')) { await fetch(API + '/videos/' + vid, { method: 'DELETE' }); loadVideos(); loadFolders(); }
    });
    g.querySelectorAll('.video-card').forEach(c => c.onclick = () => openDetail(S.videos.find(v => v.id === c.dataset.id)));
}

// ==================== 上传 ====================
function initUpload() {
    var a = $('#upload-area'), fi = $('#file-input'), sfi = $('#select-file-btn');
    var fdi = $('#folder-input'), sfdi = $('#select-folder-btn');
    sfi.onclick = () => fi.click(); sfdi.onclick = () => fdi.click();
    a.ondragover = e => { e.preventDefault(); a.classList.add('dragover'); };
    a.ondragleave = () => a.classList.remove('dragover');
    a.ondrop = e => { e.preventDefault(); a.classList.remove('dragover'); uploadDone([].slice.call(e.dataTransfer.files)); };
    fi.onchange = () => { uploadDone([].slice.call(fi.files)); };
    fdi.onchange = () => {
        var fs = [].slice.call(fdi.files).filter(f => f.type.startsWith('video/'));
        if (!fs.length) return alert('无视频文件');
        if (confirm('找到 ' + fs.length + ' 个视频，确认上传？')) uploadBatch(fs);
    };
    $('#server-import-btn').onclick = async () => {
        var p = $('#server-path-input').value.trim(); if (!p) return alert('请输入路径');
        var f = $('#upload-folder-select').value;
        var r = await fetch(API + '/videos/import-folder', { method: 'POST', headers: { 'Content-Type': 'application/x-www-form-urlencoded' }, body: 'source_path=' + encodeURIComponent(p) + '&target_folder=' + encodeURIComponent(f) });
        var d = await r.json(); if (r.ok) { alert('导入 ' + d.imported + ' 个视频'); loadFolders(); loadVideos(); } else alert('失败: ' + (d.detail || ''));
    };
}
async function uploadDone(files) {
    if (files.length > 1) { await uploadBatch(files); return; }
    await uploadOne(files[0]);
    var pa = $('#upload-progress'), pf = $('#upload-progress-fill');
    pf.style.width = '100%'; setTimeout(function() { pa.classList.add('hidden'); pf.style.width = '0%'; }, 2000);
    loadFolders(); loadVideos(); refreshFolderSelect();
}
function uploadOne(file) {
    return new Promise(function(resolve) {
        var pa = $('#upload-progress'), pf = $('#upload-progress-fill'), st = $('#upload-status-text');
        pa.classList.remove('hidden'); st.textContent = file.name;
        var fd = new FormData(); fd.append('file', file); fd.append('folder', $('#upload-folder-select').value);
        var x = new XMLHttpRequest(); x.open('POST', API + '/videos/upload');
        x.upload.onprogress = function(e) { if (e.lengthComputable) { var p = Math.round(e.loaded / e.total * 100); pf.style.width = p + '%'; st.textContent = file.name + ' (' + p + '%)'; } };
        x.onload = function() {
            if (x.status === 200) { pf.style.width = '100%'; st.textContent = '✅ ' + file.name; }
            else { st.textContent = '❌ 上传失败'; }
            resolve();
        };
        x.onerror = function() { st.textContent = '❌ 网络错误'; resolve(); };
        x.send(fd);
    });
}
async function uploadBatch(files) {
    var pa = $('#upload-progress'), pf = $('#upload-progress-fill'), st = $('#upload-status-text');
    pa.classList.remove('hidden');
    for (var i = 0; i < files.length; i++) { st.textContent = (i + 1) + '/' + files.length + ': ' + files[i].name; pf.style.width = Math.round(i / files.length * 100) + '%'; await uploadOne(files[i]); }
    pf.style.width = '100%'; st.textContent = '✅ 完成 ' + files.length + ' 个'; setTimeout(function() { pa.classList.add('hidden'); }, 3000);
    loadFolders(); loadVideos(); refreshFolderSelect();
}

// ==================== 详情弹窗 ====================
function openDetail(v) {
    if (!v) return; S.video = v; S.clips = null;
    $('#detail-title').textContent = (v.video_number ? v.video_number + ' ' : '') + v.original_name;
    $('#detail-modal').classList.remove('hidden');

    var html = '<div class="detail-info">' +
        (v.video_number ? '<p>🔢 ' + v.video_number + '</p>' : '') +
        (v.folder ? '<p>📂 ' + v.folder + '</p>' : '') +
        '<p>⏱ ' + (v.duration_seconds ? fmtDur(v.duration_seconds) : '未知') + ' | 📐 ' + (v.resolution || '未知') + ' | 💾 ' + fmtSize(v.size_bytes) + '</p></div>';

    if (v.has_analysis) {
        html += '<div class="result-tabs" style="margin-top:16px;">' +
            '<button class="tab-btn active" data-t="summary">📊 摘要</button>' +
            '<button class="tab-btn" data-t="frames">🖼️ 逐帧</button>' +
            '<button class="tab-btn" data-t="clips">✂️ 剪辑</button></div>' +
            '<div id="tab-summary" class="tab-content active" style="min-height:200px;"><p style="color:var(--text-muted);text-align:center;padding:40px;">加载中...</p></div>' +
            '<div id="tab-frames" class="tab-content"></div>' +
            '<div id="tab-clips" class="tab-content"><div id="clips-area" style="text-align:center;padding:30px;"><p>AI 识别精彩片段并导出剪辑</p><button class="btn btn-primary" style="margin-top:12px;" onclick="doClipSuggest()">🤖 AI 推荐</button></div></div>' +
            '<div style="text-align:center;margin-top:20px;"><button class="btn btn-primary btn-large" onclick="reanalyze()">🔄 重新分析</button></div>';
        loadResults(v.id);
    } else {
        html += '<div class="analysis-options" style="margin-top:16px;">' +
            '<div class="form-group"><label>帧间隔(秒)</label><input type="number" id="a-interval" value="1" min="1" max="60"></div>' +
            '<div class="form-group"><label>最大帧数</label><input type="number" id="a-maxframes" value="300" min="1" max="1000"></div>' +
            '<div class="form-group"><label>自定义提示词(可选)</label><textarea id="a-prompt" rows="2"></textarea></div></div>' +
            '<div style="text-align:center;margin-top:16px;"><button id="start-analysis-btn" class="btn btn-primary btn-large" onclick="startAnalysis()">🚀 开始分析</button></div>';
    }

    $('#detail-body').innerHTML = html;

    $$('.tab-btn').forEach(function(b) {
        b.onclick = function() {
            $$('.tab-btn').forEach(function(x) { x.classList.toggle('active', x === b); });
            $$('.tab-content').forEach(function(x) { x.classList.toggle('active', x.id === 'tab-' + b.dataset.t); });
        };
    });
}

function closeDetail() { $('#detail-modal').classList.add('hidden'); if (S.ws) { S.ws.close(); S.ws = null; } S.video = null; }

async function reanalyze() {
    var v = S.video; if (!v) return;
    if (!confirm('删除旧报告重新分析？')) return;
    try { await fetch(API + '/analysis/results/' + v.id, { method: 'DELETE' }); } catch {}
    S.video.has_analysis = false;
    openDetail(S.video);
    startAnalysis();
}

// ==================== 分析 ====================
async function startAnalysis() {
    var v = S.video; if (!v) return;
    var body = { video_id: v.id, frame_interval: parseInt($('#a-interval') ? $('#a-interval').value : 1), max_frames: parseInt($('#a-maxframes') ? $('#a-maxframes').value : 300), custom_prompt: $('#a-prompt') ? $('#a-prompt').value.trim() || null : null };
    try {
        var r = await fetch(API + '/analysis/start', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
        var d = await r.json(); if (!r.ok) throw new Error(d.detail || '启动失败');
        showProgress();
    } catch (e) { alert('分析启动失败: ' + e.message); }
}
function showProgress() {
    $('#detail-body').innerHTML = '<div style="padding:20px;"><div class="progress-bar large"><div class="progress-fill" id="a-fill" style="width:0%"></div></div><div class="progress-info"><span id="a-pct">0%</span><span id="a-msg">启动中...</span></div><div style="text-align:center;margin-top:16px;"><button id="stop-analysis-btn" class="btn btn-danger">⏹ 停止</button></div></div>';
    $('#stop-analysis-btn').onclick = async function() {
        await fetch(API + '/analysis/cancel/' + S.video.id, { method: 'POST' });
        if (S.ws) { S.ws.close(); S.ws = null; }
        openDetail(S.video);
    };
    connectWS(S.video.id);
}
function connectWS(vid) {
    if (S.ws) S.ws.close();
    var ws = new WebSocket((location.protocol === 'https:' ? 'wss' : 'ws') + '://' + location.host + API + '/analysis/ws/' + vid);
    S.ws = ws;
    ws.onmessage = function(e) {
        var d = JSON.parse(e.data);
        var fill = $('#a-fill'); if (fill) fill.style.width = (d.progress || 0) + '%';
        var pct = $('#a-pct'); if (pct) pct.textContent = Math.round(d.progress || 0) + '%';
        var msg = $('#a-msg'); if (msg) msg.textContent = d.message || '';
        if (d.status === 'completed') { ws.close(); S.video.has_analysis = true; openDetail(S.video); loadVideos(); }
        if (d.status === 'error') { ws.close(); alert('分析失败: ' + (d.message || '')); openDetail(S.video); }
    };
    ws.onerror = function() { pollStatus(vid); };
}
async function pollStatus(vid) {
    var p = async function() {
        try {
            var r = await fetch(API + '/analysis/status/' + vid); var d = await r.json();
            var fill = $('#a-fill'); if (fill) fill.style.width = (d.progress || 0) + '%';
            var pct = $('#a-pct'); if (pct) pct.textContent = Math.round(d.progress || 0) + '%';
            var msg = $('#a-msg'); if (msg) msg.textContent = d.message || '';
            if (d.status === 'completed') { S.video.has_analysis = true; openDetail(S.video); loadVideos(); return; }
            if (d.status === 'error') { alert('分析失败: ' + (d.message || '')); openDetail(S.video); return; }
            setTimeout(p, 2000);
        } catch { setTimeout(p, 3000); }
    }; p();
}

// ==================== 结果 ====================
async function loadResults(vid) {
    try {
        var r = await fetch(API + '/analysis/results/' + vid); var d = await r.json();
        if (d.markdown) $('#tab-summary').innerHTML = mdRender(d.markdown);
        if (d.json_data && d.json_data.frame_descriptions) {
            $('#tab-frames').innerHTML = d.json_data.frame_descriptions.map(function(f) {
                return '<div class="frame-item"><div class="frame-time">⏱ [' + f.timestamp_display + '] #' + f.frame_index + '</div><div class="frame-desc">' + f.description + '</div></div>';
            }).join('');
        }
    } catch { $('#tab-summary').innerHTML = '<p style="color:var(--danger);text-align:center;padding:40px;">加载失败</p>'; }
}

// ==================== 剪辑 ====================
async function doClipSuggest() {
    var v = S.video; if (!v) return;
    var a = $('#clips-area'); a.innerHTML = '<p style="padding:30px;">🤖 AI 分析中...</p>';
    try {
        var r = await fetch(API + '/clips/suggest', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ video_id: v.id }) });
        var d = await r.json(); if (!r.ok) throw new Error(d.detail || '失败');
        if (!d.clips || !d.clips.length) { a.innerHTML = '<p style="padding:20px;color:var(--warning);">⚠️ 未识别出合适片段 <button class="btn btn-secondary" style="margin-left:8px;" onclick="doClipSuggest()">🔄 重试</button></p>'; return; }
        var td = d.clips.reduce(function(s, c) { return s + (c.end - c.start); }, 0);
        a.innerHTML = '<div class="clips-summary">✅ ' + d.clips.length + ' 个片段，总 ' + Math.round(td) + '秒</div>' +
            d.clips.map(function(c) { return '<div class="clip-card"><div class="clip-card-header"><span class="clip-time">⏱ ' + fmtDur(c.start) + '→' + fmtDur(c.end) + '</span><span class="clip-duration">' + Math.round(c.end - c.start) + 's</span></div><div class="clip-title">' + c.title + '</div></div>'; }).join('') +
            '<div style="text-align:center;margin-top:16px;"><button id="extract-btn" class="btn btn-primary btn-large">✂️ 导出剪辑</button> <button class="btn btn-secondary" onclick="doClipSuggest()">🔄 重试</button></div>';
        S.clips = d.clips;
        var eb = $('#extract-btn'); if (eb) eb.onclick = doExtract;
    } catch (e) { a.innerHTML = '<p style="color:var(--danger);padding:20px;">❌ ' + e.message + '</p>'; }
}
async function doExtract() {
    var v = S.video; if (!v || !S.clips) return;
    var a = $('#clips-area'); a.innerHTML = '<p style="padding:30px;">⏳ 剪辑中...</p>';
    try {
        var r = await fetch(API + '/clips/extract', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ video_id: v.id, clips: S.clips }) });
        var d = await r.json();
        var h = '<div class="clips-summary">🎉 导出 ' + d.success_count + '/' + d.total + ' 个</div><ul class="clip-download-list">';
        d.clips.forEach(function(c) {
            if (c.success) h += '<li><span>✂️ ' + c.title + ' <span style="color:var(--text-muted);font-size:0.8rem;">' + fmtDur(c.start) + '→' + fmtDur(c.end) + '</span></span><a href="' + API + '/clips/download/' + v.id + '/' + c.output_name + '" class="btn btn-secondary btn-sm" download>⬇ 下载</a></li>';
            else h += '<li style="color:var(--danger);">❌ ' + c.title + '</li>';
        });
        h += '</ul><p style="font-size:0.8rem;color:var(--text-muted);margin-top:8px;">📁 ' + d.output_dir + '</p>';
        a.innerHTML = h;
    } catch (e) { a.innerHTML = '<p style="color:var(--danger);padding:20px;">❌ ' + e.message + '</p>'; }
}

// ==================== 工具 ====================
function fmtDur(s) { var m = Math.floor(s / 60), sec = Math.floor(s % 60); return m + ':' + String(sec).padStart(2, '0'); }
function fmtSize(b) { var u = ['B', 'KB', 'MB', 'GB']; var s = b, i = 0; while (s >= 1024 && i < u.length - 1) { s /= 1024; i++; } return s.toFixed(1) + ' ' + u[i]; }
function debounce(fn, d) { var t; return function() { var a = arguments, c = this; clearTimeout(t); t = setTimeout(function() { fn.apply(c, a); }, d); }; }
function mdRender(md) {
    return md.replace(/^### (.+)/gm, '<h3>$1</h3>').replace(/^## (.+)/gm, '<h2>$1</h2>').replace(/^# (.+)/gm, '<h1>$1</h1>')
        .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>').replace(/\*(.+?)\*/g, '<em>$1</em>').replace(/`([^`]+)`/g, '<code>$1</code>')
        .replace(/^- (.+)/gm, '<li>$1</li>').replace(/---/g, '<hr>').replace(/\n\n/g, '<br><br>');
}
