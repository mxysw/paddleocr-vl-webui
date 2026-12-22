const API_BASE = 'api';
const HISTORY_KEY = 'pandocr.jobs.v1';
const DRAFT_KEY = 'pandocr.draft.v1';
const QUEUE_LIMIT = 20;
const RESULT_LIMIT = 5;
const REQUEST_TIMEOUT = 15000;

const element = (id) => document.getElementById(id);
const queueSection = element('processing-queue');
const queueList = element('queue-list');
const resultsContainer = element('results-container');
const emptyResults = resultsContainer.innerHTML;
const jobSelect = element('job-select');
const startBtn = element('start-btn');
const fileInput = element('file-input');
const queueFilter = element('queue-filter');
const uploadStatus = element('upload-status');
const concurrencyInput = element('concurrency-input');
const concurrencyApply = element('concurrency-apply');

let selectedFiles = [];
let history = loadHistory();
let selectedId = history[0]?.id || null;
let draft = loadDraft();
let uploadId = draft?.id || null;
let needsDraftRestore = Boolean(uploadId);
let uploading = false;
let queueOffset = 0;
let resultOffset = 0;
let resultGroupKey = '';
let resultGroupComplete = false;
const resultCards = new Map();
let concurrencyState = null;
let concurrencyDirty = false;
let concurrencySaving = false;
let revision = 0;
let currentJob = null;

function loadHistory() {
    try {
        const data = JSON.parse(localStorage.getItem(HISTORY_KEY) || '[]');
        return Array.isArray(data) ? data.filter(entry => /^[a-f0-9]{32}$/.test(entry.id)) : [];
    } catch {
        return [];
    }
}

function loadDraft() {
    try {
        const data = JSON.parse(localStorage.getItem(DRAFT_KEY) || 'null');
        return data && /^[a-f0-9]{32}$/.test(data.id) ? data : null;
    } catch {
        return null;
    }
}

function saveDraft() {
    draft = uploadId ? {
        id: uploadId,
        ranges: selectedFiles.filter(source => source.status === 'ready' && source.is_pdf)
            .map(source => ({ id: source.id, start: source.start, end: source.end })),
    } : null;
    try {
        if (draft) localStorage.setItem(DRAFT_KEY, JSON.stringify(draft));
        else localStorage.removeItem(DRAFT_KEY);
    } catch {
        // Uploaded files and submitted tasks remain stored by the server.
    }
}

function rememberJob(id, name) {
    history = [{ id, name }, ...history.filter(entry => entry.id !== id)];
    try {
        localStorage.setItem(HISTORY_KEY, JSON.stringify(history));
    } catch {
        // A running job remains available until the browser closes.
        uploadStatus.textContent = '浏览器无法保存历史任务，请保留任务编号：' + id;
    }
    renderHistory();
}

function renderHistory() {
    jobSelect.replaceChildren();
    for (const entry of history) {
        const option = document.createElement('option');
        option.value = entry.id;
        option.textContent = entry.name;
        option.title = entry.id;
        jobSelect.append(option);
    }
    if (selectedId) jobSelect.value = selectedId;
    queueSection.classList.toggle('hidden', history.length === 0);
}

function newId() {
    return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
}

function apiPath(id, suffix = '') {
    return API_BASE + '/jobs/' + id + suffix;
}

async function requestJson(url, options = {}) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), REQUEST_TIMEOUT);
    try {
        const response = await fetch(url, { ...options, cache: 'no-store', signal: controller.signal });
        const data = await response.json();
        if (!response.ok) {
            const error = new Error(typeof data.detail === 'string' ? data.detail : 'HTTP ' + response.status);
            error.status = response.status;
            throw error;
        }
        return data;
    } catch (error) {
        if (error.name === 'AbortError') throw new Error('状态请求超时，稍后自动重连');
        throw error;
    } finally {
        clearTimeout(timer);
    }
}

function connectionStatus(connected, message) {
    element('model-status-dot').className = 'dot ' + (connected ? 'connected' : 'error');
    element('model-status-text').textContent = message;
}

function setNote(target, message, warning = false) {
    target.textContent = message;
    target.classList.toggle('warning', warning);
}

function countSelectedPages() {
    const ready = selectedFiles.filter(source => source.status === 'ready');
    const pages = ready.reduce((total, source) => total + (source.is_pdf ? source.end - source.start + 1 : 1), 0);
    element('selected-files-text').textContent = selectedFiles.length + ' 个文件 · 已选 ' + pages + ' 页';
}

function clampPage(value, count) {
    return Math.min(count, Math.max(1, Math.round(value)));
}

function bindPageRange(card, source) {
    const startInput = card.querySelector('.range-start');
    const endInput = card.querySelector('.range-end');
    const handleA = card.querySelector('.range-handle-a');
    const handleB = card.querySelector('.range-handle-b');
    const track = card.querySelector('.dual-range');
    const caption = card.querySelector('.page-range-caption');
    const count = source.page_count;
    let a = source.start;
    let b = source.end;
    let startHandle = 'a';

    for (const control of [startInput, endInput, handleA, handleB]) {
        control.max = count;
        control.disabled = uploading || count === 1;
    }
    card.querySelector('.range-total').textContent = count;

    function sync(persist = false) {
        source.start = Math.min(a, b);
        source.end = Math.max(a, b);
        startInput.value = source.start;
        endInput.value = source.end;
        handleA.value = a;
        handleB.value = b;
        if (a < b) startHandle = 'a';
        else if (b < a) startHandle = 'b';
        const aIsStart = startHandle === 'a';
        handleA.setAttribute('aria-label', aIsStart ? '起始页' : '结束页');
        handleB.setAttribute('aria-label', aIsStart ? '结束页' : '起始页');
        const span = Math.max(1, count - 1);
        track.style.setProperty('--range-start', (source.start - 1) / span * 100 + '%');
        track.style.setProperty('--range-end', (count === 1 ? 100 : (source.end - 1) / span * 100) + '%');
        const chosen = source.end - source.start + 1;
        caption.textContent = '已选择 ' + chosen + ' 页 / 共 ' + count + ' 页';
        if (persist) {
            countSelectedPages();
            saveDraft();
        }
    }

    function move(handle, value) {
        if (handle === 'a') a = clampPage(value, count);
        else b = clampPage(value, count);
        handleA.style.zIndex = handle === 'a' ? 2 : 1;
        handleB.style.zIndex = handle === 'b' ? 2 : 1;
        sync(true);
    }

    handleA.addEventListener('input', () => move('a', Number(handleA.value)));
    handleB.addEventListener('input', () => move('b', Number(handleB.value)));
    track.addEventListener('pointerdown', event => {
        if (event.target !== track || uploading || count === 1 || event.button !== 0) return;
        const bounds = track.getBoundingClientRect();
        const value = clampPage(1 + (event.clientX - bounds.left - 8) / Math.max(1, bounds.width - 16) * (count - 1), count);
        move(Math.abs(a - value) <= Math.abs(b - value) ? 'a' : 'b', value);
    });

    function commitNumber(input, isStart) {
        const value = Number(input.value);
        if (input.value === '' || !Number.isFinite(value)) {
            sync();
            return;
        }
        const aIsStart = startHandle === 'a';
        move(isStart === aIsStart ? 'a' : 'b', value);
    }

    startInput.addEventListener('change', () => commitNumber(startInput, true));
    endInput.addEventListener('change', () => commitNumber(endInput, false));
    for (const input of [startInput, endInput]) {
        input.addEventListener('keydown', event => {
            if (event.key === 'Enter') input.blur();
        });
    }
    const all = card.querySelector('.range-all-btn');
    all.disabled = uploading || count === 1;
    all.addEventListener('click', () => {
        a = 1;
        b = count;
        startHandle = 'a';
        sync(true);
    });
    sync();
}

function updateSelection() {
    element('selected-files').classList.toggle('hidden', selectedFiles.length === 0);
    countSelectedPages();
    startBtn.disabled = uploading || needsDraftRestore || !selectedFiles.length || selectedFiles.some(source => source.status !== 'ready');
    element('browse-btn').disabled = uploading || needsDraftRestore;
    element('clear-selection-btn').disabled = uploading;

    const fragment = document.createDocumentFragment();
    for (const source of selectedFiles) {
        const clone = element('selected-file-template').content.cloneNode(true);
        const title = clone.querySelector('.selected-file-name');
        title.textContent = source.name;
        title.title = source.name;
        const remove = clone.querySelector('.remove-source-btn');
        remove.disabled = uploading;
        remove.addEventListener('click', () => removeSelected(source.id));
        const status = clone.querySelector('.selected-file-status');
        if (source.status === 'ready') {
            status.textContent = source.is_pdf ? 'PDF · 共 ' + source.page_count + ' 页' : '图片 · 1 页';
            if (source.is_pdf) {
                clone.querySelector('.pdf-page-range').classList.remove('hidden');
                bindPageRange(clone, source);
            }
        } else if (source.status === 'error') {
            setNote(status, source.error, true);
            const retry = clone.querySelector('.retry-upload-btn');
            retry.classList.remove('hidden');
            retry.disabled = uploading;
            retry.addEventListener('click', () => uploadSelected([source]));
        } else {
            status.textContent = source.status === 'uploading' ? '正在上传文件并读取页数…' : '等待上传';
        }
        fragment.append(clone);
    }
    element('selected-file-list').replaceChildren(fragment);
}

function addFiles(files) {
    if (uploading || needsDraftRestore) return;
    const accepted = Array.from(files).filter(file => /\.(pdf|png|jpe?g|webp)$/i.test(file.name));
    if (!accepted.length) {
        setNote(uploadStatus, '请选择 PDF、PNG、JPG 或 WEBP 文件。', true);
        return;
    }
    uploadId ||= newId();
    const sources = accepted.map(file => ({ id: newId(), name: file.name, file, status: 'pending' }));
    selectedFiles.push(...sources);
    saveDraft();
    uploadSelected(sources);
}

function uploadSource(id, source) {
    return new Promise((resolve, reject) => {
        const request = new XMLHttpRequest();
        const form = new FormData();
        form.append('file', source.file, source.name);
        request.open('PUT', apiPath(id, '/sources/' + source.id));
        request.responseType = 'json';
        request.timeout = 30 * 60 * 1000;
        request.upload.onprogress = (event) => {
            if (event.lengthComputable) {
                setNote(uploadStatus, '上传 ' + source.name + ' · ' + Math.round(event.loaded / event.total * 100) + '%');
            }
        };
        request.upload.onload = () => setNote(uploadStatus, '文件上传完成，正在读取页数...');
        request.onload = () => {
            if (request.status >= 200 && request.status < 300 && request.response) {
                resolve(request.response);
            } else {
                reject(new Error(request.response?.detail || '上传文件失败，HTTP ' + request.status));
            }
        };
        request.onerror = () => reject(new Error('文件上传连接中断，请重试上传。'));
        request.ontimeout = () => reject(new Error('文件上传或页数读取超时，请重试上传。'));
        request.send(form);
    });
}

function readySource(metadata, range) {
    const count = metadata.page_count;
    const start = clampPage(Number.isFinite(range?.start) ? range.start : 1, count);
    const end = clampPage(Number.isFinite(range?.end) ? range.end : count, count);
    return { ...metadata, status: 'ready', start: Math.min(start, end), end: Math.max(start, end) };
}

async function uploadSelected(sources) {
    if (uploading || !uploadId) return;
    uploading = true;
    try {
        for (const source of sources) {
            source.status = 'uploading';
            updateSelection();
            try {
                const metadata = await uploadSource(uploadId, source);
                Object.assign(source, readySource(metadata), { file: null, error: null });
            } catch (error) {
                source.status = 'error';
                source.error = error.message;
            }
            saveDraft();
        }
        const errors = selectedFiles.some(source => source.status === 'error');
        setNote(uploadStatus, errors ? '有文件上传失败，请重试或移除该文件。' : '文件已上传，请选择解析页码范围。', errors);
    } finally {
        uploading = false;
        updateSelection();
    }
}

function showSubmittedJob(job, message) {
    selectedFiles = [];
    uploadId = null;
    needsDraftRestore = false;
    saveDraft();
    rememberJob(job.id, job.name);
    selectJob(job.id);
    setNote(uploadStatus, message);
}

async function restoreDraft() {
    uploading = true;
    updateSelection();
    setNote(uploadStatus, '正在恢复已上传文件...');
    try {
        const data = await requestJson(apiPath(uploadId, '/sources'));
        if (!data.job.draft) {
            showSubmittedJob(data.job, '任务已创建，正在恢复进度');
            return;
        }
        const ranges = new Map((Array.isArray(draft?.ranges) ? draft.ranges : [])
            .filter(range => range && /^[a-f0-9]{32}$/.test(range.id)).map(range => [range.id, range]));
        selectedFiles = data.sources.map(source => readySource(source, ranges.get(source.id)));
        needsDraftRestore = false;
        saveDraft();
        setNote(uploadStatus, '已恢复上传文件和选页范围。');
    } catch (error) {
        if (error.status === 404) {
            uploadId = null;
            needsDraftRestore = false;
            saveDraft();
            setNote(uploadStatus, '上次上传未完成，请重新选择文件。', true);
        } else {
            setNote(uploadStatus, '恢复上传文件失败，稍后自动重连。', true);
        }
    } finally {
        uploading = false;
        updateSelection();
    }
}

async function removeSelected(sourceId = null) {
    if (uploading || !uploadId) return;
    uploading = true;
    updateSelection();
    try {
        const query = sourceId ? '?source_id=' + sourceId : '';
        await requestJson(apiPath(uploadId, '/sources' + query), { method: 'DELETE' });
        selectedFiles = sourceId ? selectedFiles.filter(source => source.id !== sourceId) : [];
        if (!selectedFiles.length) uploadId = null;
        saveDraft();
        setNote(uploadStatus, '');
    } catch (error) {
        setNote(uploadStatus, error.message, true);
    } finally {
        uploading = false;
        updateSelection();
    }
}

function pageRange(source) {
    if (!source.is_pdf) return null;
    if (source.start === 1 && source.end === source.page_count) return 'all';
    return source.start === source.end ? String(source.start) : source.start + '-' + source.end;
}

async function startProcessing() {
    if (startBtn.disabled || !uploadId) return;
    const id = uploadId;
    const payload = {
        sources: selectedFiles.map(source => ({ source_id: source.id, page_range: pageRange(source) })),
        useChartRecognition: element('chart-recognition-switch').checked,
        useDocUnwarping: element('doc-unwarping-switch').checked,
        useDocOrientationClassify: element('doc-orientation-switch').checked,
    };
    uploading = true;
    updateSelection();
    setNote(uploadStatus, '正在创建指定页码的解析任务...');
    try {
        const job = await requestJson(apiPath(id, '/start'), {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
        });
        showSubmittedJob(job, '已创建 ' + job.total + ' 个页面任务');
    } catch (error) {
        setNote(uploadStatus, error.message, true);
        // The server can have committed the page tasks even when the response was lost.
        try {
            const job = await requestJson(apiPath(id));
            if (!job.draft) showSubmittedJob(job, '任务已创建，正在恢复进度');
        } catch {
            // Keep the same draft ID for a manual retry.
        }
    } finally {
        uploading = false;
        updateSelection();
    }
}

function selectJob(id) {
    selectedId = id;
    currentJob = null;
    queueOffset = 0;
    resultOffset = 0;
    resultGroupKey = '';
    resultGroupComplete = false;
    resultCards.clear();
    queueFilter.value = 'unfinished';
    queueList.replaceChildren();
    resultsContainer.innerHTML = emptyResults;
    resultsContainer.scrollTop = 0;
    element('download-all-btn').disabled = true;
    element('result-pagination').classList.add('hidden');
    element('retry-all-btn').classList.add('hidden');
    element('resume-btn').classList.add('hidden');
    jobSelect.value = id;
    setNote(element('job-status'), '正在读取任务状态...');
    refresh();
}

function duration(seconds) {
    const total = Math.max(0, Math.round(seconds || 0));
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor(total % 3600 / 60);
    const rest = total % 60;
    return (hours ? hours + ' 小时 ' : '') + (minutes ? minutes + ' 分 ' : '') + rest + ' 秒';
}

function updateConcurrencyControls() {
    const value = Number(concurrencyInput.value);
    const valid = concurrencyState && Number.isInteger(value) && value >= 1 && value <= concurrencyState.max_concurrency;
    concurrencyInput.disabled = !concurrencyState || concurrencySaving;
    concurrencyApply.disabled = !valid || !concurrencyDirty || concurrencySaving;
}

function showConcurrencyError(message) {
    const note = element('concurrency-error');
    note.textContent = message;
    note.classList.toggle('hidden', !message);
}

function renderConcurrency(config) {
    if (concurrencySaving) return;
    concurrencyState = config;
    concurrencyInput.max = config.max_concurrency;
    if (!concurrencyDirty || Number(concurrencyInput.value) === config.concurrency) {
        if (concurrencyDirty) showConcurrencyError('');
        concurrencyInput.value = config.concurrency;
        concurrencyDirty = false;
    }
    const draining = config.active_concurrency > config.concurrency;
    const message = '目标 ' + config.concurrency + ' · 当前处理中 ' + config.active_concurrency
        + (draining ? '（正在降低并发，等待在途页面完成）' : '');
    setNote(element('concurrency-status'), message, draining);
    updateConcurrencyControls();
}

function editConcurrency() {
    if (!concurrencyState) return;
    const value = Number(concurrencyInput.value);
    concurrencyDirty = value !== concurrencyState.concurrency;
    const valid = Number.isInteger(value) && value >= 1 && value <= concurrencyState.max_concurrency;
    showConcurrencyError(valid ? '' : '请输入 1 至 ' + concurrencyState.max_concurrency + ' 之间的整数。');
    updateConcurrencyControls();
}

async function applyConcurrency() {
    if (concurrencyApply.disabled) return;
    const value = Number(concurrencyInput.value);
    concurrencySaving = true;
    updateConcurrencyControls();
    showConcurrencyError('');
    try {
        const config = await requestJson(API_BASE + '/settings/concurrency', {
            method: 'PUT', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ concurrency: value }),
        });
        concurrencyDirty = false;
        concurrencySaving = false;
        renderConcurrency(config);
        refresh();
    } catch (error) {
        showConcurrencyError(error.message);
    } finally {
        concurrencySaving = false;
        updateConcurrencyControls();
    }
}

function renderSummary(job) {
    const count = job.counts;
    const percent = job.total ? Math.round((count.succeeded + count.failed) / job.total * 100) : 0;
    element('progress-text').textContent = '成功 ' + count.succeeded + ' / 失败 ' + count.failed + ' / 剩余 ' + job.remaining + ' / 共 ' + job.total;
    element('job-progress').setAttribute('aria-valuenow', percent);
    element('job-progress-bar').style.width = percent + '%';
    queueSection.classList.toggle('processing', job.remaining > 0 && !job.paused_reason);
    const message = job.paused_reason
        ? '解析已暂停（OCR 服务连续异常）：' + job.paused_reason
        : job.remaining
            ? '待处理 ' + count.pending + ' · 处理中 ' + count.running + ' · 等待重试 ' + count.retry_wait
            : count.failed ? '任务结束，仍有 ' + count.failed + ' 页失败' : '全部页面解析完成';
    setNote(element('job-status'), message, Boolean(job.paused_reason) || count.failed > 0);
    renderConcurrency(job);
    let timing = '并发数 ' + job.concurrency + ' · 全局处理中 ' + job.active_concurrency;
    if (job.average_seconds !== null) timing += ' · 平均每页 ' + duration(job.average_seconds);
    if (job.remaining && job.estimated_seconds !== null) timing += ' · 预计剩余 ' + duration(job.estimated_seconds);
    element('job-timing').textContent = timing;
    element('retry-all-btn').classList.toggle('hidden', count.failed === 0);
    element('resume-btn').classList.toggle('hidden', !job.paused_reason);
    element('download-all-btn').disabled = count.succeeded === 0;
}

function pageTitle(page) {
    return page.source_page === null ? page.source_name : page.source_name + ' (第 ' + page.source_page + ' 页)';
}

function pageStatus(page, job) {
    if (page.state === 'running') {
        return '正在处理 · ' + duration(job.server_time - page.started_at) + ' · 第 ' + page.attempts + ' 次';
    }
    if (page.state === 'retry_wait') {
        return '等待重试 · ' + page.attempts + '/' + job.max_attempts + ' 次';
    }
    if (page.state === 'succeeded') return '完成 · ' + duration(page.duration);
    if (page.state === 'failed') return '失败 · ' + page.attempts + ' 次';
    return '待处理';
}

function pagination(prefix, offset, limit, total) {
    element(prefix + '-prev').disabled = offset === 0;
    element(prefix + '-next').disabled = offset + limit >= total;
    element(prefix + '-page-label').textContent = total
        ? (offset + 1) + '–' + Math.min(offset + limit, total) + ' / ' + total
        : '0 / 0';
}

function renderQueue(job, data) {
    const fragment = document.createDocumentFragment();
    for (const page of data.pages) {
        const clone = element('queue-item-template').content.cloneNode(true);
        const card = clone.querySelector('.queue-item');
        const title = clone.querySelector('.file-name');
        title.textContent = pageTitle(page);
        title.title = title.textContent;
        clone.querySelector('.queue-document-icon').textContent = page.source_page === null ? 'IMG' : 'PDF';
        clone.querySelector('.file-status').textContent = pageStatus(page, job);
        if (page.state === 'running') card.classList.add('processing');
        if (page.state === 'succeeded') card.classList.add('completed');
        if (page.state === 'failed') card.classList.add('error');
        const errorNote = clone.querySelector('.page-error');
        if (page.error && ['failed', 'retry_wait'].includes(page.state)) {
            errorNote.textContent = page.error;
            errorNote.classList.remove('hidden');
        }
        const retry = clone.querySelector('.retry-page-btn');
        if (page.state === 'failed') {
            retry.classList.remove('hidden');
            retry.addEventListener('click', () => retryPages(page.number));
        }
        fragment.append(clone);
    }
    if (!data.pages.length) {
        const note = document.createElement('p');
        note.className = 'task-note';
        note.textContent = '当前筛选没有页面';
        fragment.append(note);
    }
    queueList.replaceChildren(fragment);
    pagination('queue', queueOffset, QUEUE_LIMIT, data.total);
}

function renderMarkdown(target, markdown) {
    if (!window.marked) {
        target.textContent = markdown;
        target.style.whiteSpace = 'pre-wrap';
        return;
    }
    const template = document.createElement('template');
    template.innerHTML = marked.parse(markdown);
    template.content.querySelectorAll('script,style,iframe,object,embed,link,meta,base,form,svg,math').forEach(node => node.remove());
    for (const node of template.content.querySelectorAll('*')) {
        for (const attribute of [...node.attributes]) {
            if (attribute.name.toLowerCase().startsWith('on') ||
                (['src', 'href', 'xlink:href', 'action', 'formaction'].includes(attribute.name.toLowerCase()) &&
                    /^(?:javascript|vbscript):/i.test(attribute.value.replace(/[\u0000-\u0020]/g, '')))) {
                node.removeAttribute(attribute.name);
            }
        }
    }
    target.replaceChildren(template.content);
}

async function copyMarkdown(text, button) {
    try {
        if (navigator.clipboard?.writeText) {
            await navigator.clipboard.writeText(text);
        } else {
            const input = document.createElement('textarea');
            input.value = text;
            input.style.position = 'fixed';
            input.style.opacity = '0';
            document.body.append(input);
            try {
                input.select();
                if (!document.execCommand('copy')) throw new Error('复制失败');
            } finally {
                input.remove();
            }
        }
        button.title = '已复制';
    } catch {
        button.title = '复制失败，请手动选择文本';
    }
}

function updateResultPlaceholder(card, page, job) {
    card.querySelector('.result-page-status').textContent = pageStatus(page, job);
    const error = card.querySelector('.result-page-error');
    error.textContent = page.error || '';
    error.classList.toggle('hidden', !page.error || !['failed', 'retry_wait'].includes(page.state));
}

function createResultCard(page, job) {
    const clone = element('result-card-template').content.cloneNode(true);
    const card = clone.querySelector('.result-card');
    card.dataset.pageNumber = page.number;
    clone.querySelector('.page-number').textContent = pageTitle(page);
    const copy = clone.querySelector('.copy-btn');
    if (page.state === 'succeeded') {
        clone.querySelector('.image-preview img').src = page.preview_url;
        const markdown = page.markdown || '(无内容)';
        renderMarkdown(clone.querySelector('.markdown-preview'), markdown);
        copy.addEventListener('click', () => copyMarkdown(markdown, copy));
    } else {
        card.classList.add('result-placeholder');
        copy.classList.add('hidden');
        const status = document.createElement('p');
        status.className = 'result-page-status';
        const error = document.createElement('p');
        error.className = 'result-page-error hidden';
        card.querySelector('.card-body').replaceChildren(status, error);
        updateResultPlaceholder(card, page, job);
    }
    return card;
}

function renderResults(data, job, groupKey) {
    const groupChanged = resultGroupKey !== groupKey;
    const top = resultsContainer.getBoundingClientRect().top;
    const anchor = groupChanged ? null : Array.from(resultCards.entries())
        .find(([, entry]) => entry.node.getBoundingClientRect().bottom > top);
    const anchorTop = anchor ? anchor[1].node.getBoundingClientRect().top : 0;

    if (groupChanged) {
        resultCards.clear();
        resultsContainer.replaceChildren();
        resultGroupKey = groupKey;
    }
    if (!data.pages.length) {
        resultsContainer.innerHTML = emptyResults;
        resultCards.clear();
        resultGroupComplete = false;
        return;
    }
    if (!resultCards.size) resultsContainer.replaceChildren();

    for (const page of data.pages) {
        const previous = resultCards.get(page.number);
        if (previous && previous.state === page.state && previous.finishedAt === page.finished_at) {
            if (page.state !== 'succeeded') updateResultPlaceholder(previous.node, page, job);
            continue;
        }
        const card = createResultCard(page, job);
        if (previous) previous.node.replaceWith(card);
        else resultsContainer.append(card);
        resultCards.set(page.number, { node: card, state: page.state, finishedAt: page.finished_at });
    }
    resultGroupComplete = data.pages.every(page => page.state === 'succeeded');
    if (groupChanged) resultsContainer.scrollTop = 0;
    else if (anchor) {
        const current = resultCards.get(anchor[0]);
        if (current) resultsContainer.scrollTop += current.node.getBoundingClientRect().top - anchorTop;
    }
}

function renderResultPagination(job) {
    element('result-pagination').classList.toggle('hidden', job.total === 0);
    pagination('result', resultOffset, RESULT_LIMIT, job.total);
    if (job.total) element('result-page-label').textContent = '任务页 ' + element('result-page-label').textContent;
    const latestOffset = job.latest_succeeded_number ? Math.floor((job.latest_succeeded_number - 1) / RESULT_LIMIT) * RESULT_LIMIT : 0;
    element('result-latest').disabled = !job.latest_succeeded_number || latestOffset === resultOffset;
}

async function fetchResultGroup(id, groupKey, offset) {
    if (resultGroupKey === groupKey && resultGroupComplete) return null;
    const url = apiPath(id, '/pages?status=all&offset=' + offset + '&limit=' + RESULT_LIMIT);
    if (resultGroupKey !== groupKey) return requestJson(url + '&include_markdown=true');
    // Poll only page metadata until an additional page in this group has completed.
    const data = await requestJson(url);
    const needsMarkdown = data.pages.some(page => {
        const previous = resultCards.get(page.number);
        return page.state === 'succeeded' && (!previous || previous.state !== 'succeeded' || previous.finishedAt !== page.finished_at);
    });
    return needsMarkdown ? requestJson(url + '&include_markdown=true') : data;
}

function clampOffset(offset, limit, total) {
    return Math.max(0, Math.min(offset, Math.max(0, Math.floor((total - 1) / limit) * limit)));
}

function goToResultGroup(offset) {
    if (!currentJob) return;
    const next = clampOffset(offset, RESULT_LIMIT, currentJob.total);
    if (next === resultOffset) return;
    resultOffset = next;
    refresh();
}

async function refresh() {
    const id = selectedId;
    const version = ++revision;
    if (!id) {
        try {
            const config = await requestJson(API_BASE + '/settings/concurrency');
            if (version === revision) {
                connectionStatus(true, '任务服务已连接');
                renderConcurrency(config);
            }
        } catch {
            if (version === revision) connectionStatus(false, '任务服务连接失败');
        }
        return;
    }
    try {
        const job = await requestJson(apiPath(id));
        if (version !== revision || id !== selectedId) return;
        currentJob = job;
        connectionStatus(true, '任务服务已连接');
        renderSummary(job);
        const filter = queueFilter.value;
        const queueTotal = filter === 'unfinished' ? job.remaining : filter === 'failed' ? job.counts.failed : job.total;
        queueOffset = clampOffset(queueOffset, QUEUE_LIMIT, queueTotal);
        resultOffset = clampOffset(resultOffset, RESULT_LIMIT, job.total);
        const key = id + ':' + resultOffset;
        const queueUrl = apiPath(id, '/pages?status=' + filter + '&offset=' + queueOffset + '&limit=' + QUEUE_LIMIT);
        const [queueData, resultData] = await Promise.all([
            requestJson(queueUrl),
            fetchResultGroup(id, key, resultOffset),
        ]);
        if (version !== revision || id !== selectedId) return;
        renderQueue(job, queueData);
        if (resultData) {
            renderResults(resultData, job, key);
        }
        renderResultPagination(job);
    } catch (error) {
        if (version !== revision || id !== selectedId) return;
        if (error.status === 404) {
            connectionStatus(true, '任务服务已连接');
            setNote(element('job-status'), '任务尚未创建或记录不存在。若上传中断，请重新选择原文件。', true);
        } else {
            connectionStatus(false, '连接中断，自动重连中');
            setNote(element('job-status'), error.message + '，已提交任务由后端继续处理。', true);
        }
    }
}

async function retryPages(number) {
    if (!selectedId) return;
    const id = selectedId;
    try {
        await requestJson(apiPath(id, '/retry' + (number ? '?number=' + number : '')), { method: 'POST' });
        if (id !== selectedId) return;
        queueFilter.value = 'unfinished';
        queueOffset = 0;
        refresh();
    } catch (error) {
        setNote(element('job-status'), error.message, true);
    }
}

async function resumeJob() {
    if (!selectedId) return;
    const id = selectedId;
    try {
        await requestJson(apiPath(id, '/resume'), { method: 'POST' });
        if (id === selectedId) refresh();
    } catch (error) {
        setNote(element('job-status'), error.message, true);
    }
}

function downloadResults() {
    if (!currentJob?.counts.succeeded || !selectedId) return;
    const link = document.createElement('a');
    link.href = apiPath(selectedId, '/download');
    link.download = '';
    document.body.append(link);
    link.click();
    link.remove();
}

function setupEvents() {
    const dropZone = element('drop-zone');
    dropZone.addEventListener('dragover', event => {
        event.preventDefault();
        dropZone.classList.add('drag-over');
    });
    dropZone.addEventListener('dragleave', () => dropZone.classList.remove('drag-over'));
    dropZone.addEventListener('drop', event => {
        event.preventDefault();
        dropZone.classList.remove('drag-over');
        addFiles(event.dataTransfer.files);
    });
    element('browse-btn').addEventListener('click', () => fileInput.click());
    fileInput.addEventListener('change', () => {
        addFiles(fileInput.files);
        fileInput.value = '';
    });
    element('clear-selection-btn').addEventListener('click', () => removeSelected());
    startBtn.addEventListener('click', startProcessing);
    concurrencyInput.addEventListener('input', editConcurrency);
    concurrencyInput.addEventListener('keydown', event => {
        if (event.key === 'Enter') applyConcurrency();
    });
    concurrencyApply.addEventListener('click', applyConcurrency);
    jobSelect.addEventListener('change', () => selectJob(jobSelect.value));
    queueFilter.addEventListener('change', () => {
        queueOffset = 0;
        refresh();
    });
    element('queue-prev').addEventListener('click', () => { queueOffset -= QUEUE_LIMIT; refresh(); });
    element('queue-next').addEventListener('click', () => { queueOffset += QUEUE_LIMIT; refresh(); });
    element('result-prev').addEventListener('click', () => goToResultGroup(resultOffset - RESULT_LIMIT));
    element('result-next').addEventListener('click', () => goToResultGroup(resultOffset + RESULT_LIMIT));
    element('result-latest').addEventListener('click', () => {
        if (currentJob?.latest_succeeded_number) goToResultGroup(Math.floor((currentJob.latest_succeeded_number - 1) / RESULT_LIMIT) * RESULT_LIMIT);
    });
    element('retry-all-btn').addEventListener('click', () => retryPages());
    element('resume-btn').addEventListener('click', resumeJob);
    element('download-all-btn').addEventListener('click', downloadResults);
}

async function poll() {
    if (needsDraftRestore && !uploading) await restoreDraft();
    await refresh();
    setTimeout(poll, 2000);
}

document.addEventListener('DOMContentLoaded', () => {
    renderHistory();
    updateSelection();
    setupEvents();
    poll();
});

