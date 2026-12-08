'use strict';

const byId = (id) => document.getElementById(id);
const libraries = {
  product: { name: '产品资料库', mode: '混合检索' },
  delivery: { name: '交付手册库', mode: '文本检索' },
};
const statuses = {
  done: { label: '已完成', icon: 'check' },
  pending: { label: '待处理', icon: 'clock' },
  running: { label: '解析中', icon: 'refresh' },
  failed: { label: '失败', icon: 'x' },
};
const fileTypes = { pdf: 'PDF', docx: 'W', pptx: 'P', xlsx: 'X', md: 'MD', txt: 'TXT' };
const storageKey = 'yf-vision-rag:document-demo:v1';
const maxFileSize = 100 * 1024 * 1024;
const taskDuration = 6400;
const timeFormatter = new Intl.DateTimeFormat('sv-SE', {
  year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
  timeZone: 'Asia/Shanghai',
});

const model = loadModel();
const queues = { product: [], delivery: [] };
const uploadWorkers = new Set();
let library = 'product';
let view = 'documents';
let filter = 'all';
let sortNewest = true;
let detailId = null;
let noticeTimer;

function loadModel() {
  try {
    const saved = JSON.parse(localStorage.getItem(storageKey));
    if (Array.isArray(saved?.documents) && Array.isArray(saved?.tasks)) return saved;
  } catch {
    // The demo still works in browser sessions that disable localStorage.
  }

  const rows = [
    ['product', '产品使用手册.pdf', 12.6 * 1024 ** 2, 'done', '14:32'],
    ['product', '售后服务流程.docx', 2.3 * 1024 ** 2, 'done', '11:08'],
    ['product', '部署配置说明.md', 156 * 1024, 'pending', '10:47'],
    ['product', '视觉检索演示.pptx', 18.9 * 1024 ** 2, 'running', '10:30'],
    ['product', '历史接口文档.pdf', 7.4 * 1024 ** 2, 'failed', '09:58'],
    ['delivery', '项目交接清单.xlsx', 94 * 1024, 'done', '14:28'],
    ['delivery', '上线验收说明.docx', 814 * 1024, 'pending', '10:42'],
  ];
  const documents = rows.map(([kb, name, size, status, time], index) => ({
    id: 'sample-' + index,
    kb, name, size: Math.round(size), status,
    updated: Date.parse('2025-01-20T' + time + ':00+08:00'),
  }));
  const tasks = documents.filter((doc) => doc.status !== 'pending').map((doc) => ({
    id: 'task-' + doc.id, docId: doc.id, status: doc.status,
    updated: doc.updated,
    // Give the seeded in-progress example time to be inspected before it completes.
    started: doc.status === 'running' ? Date.now() : doc.updated,
    duration: doc.status === 'running' ? 45000 : taskDuration,
    phase: doc.status === 'running' ? '解析与切分' : doc.status === 'failed' ? '解析失败' : '索引已就绪',
    error: doc.status === 'failed' ? '示例解析任务失败，可从文档列表重试。' : '',
  }));
  return { documents, tasks };
}

function save() {
  try {
    localStorage.setItem(storageKey, JSON.stringify(model));
  } catch {
    // Keep the current session usable when storage is unavailable.
  }
}

function newId() {
  // Random bytes also work when the standalone file is opened without a server.
  return Array.from(crypto.getRandomValues(new Uint8Array(12)), (byte) => byte.toString(16).padStart(2, '0')).join('');
}

function escape(text) {
  return String(text).replace(/[&<>"']/g, (character) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[character]);
}

function icon(name) {
  return '<svg class="icon" aria-hidden="true"><use href="#i-' + name + '"/></svg>';
}

function suffix(name) {
  return name.split('.').pop().toLowerCase();
}

function formatSize(size) {
  if (size >= 1024 ** 2) return (size / 1024 ** 2).toFixed(1) + ' MB';
  if (size >= 1024) return Math.round(size / 1024) + ' KB';
  return size + ' B';
}

function timestamp(ms) {
  return '<time datetime="' + new Date(ms).toISOString() + '">' + timeFormatter.format(ms) + '</time>';
}

function fileLabel(name) {
  const type = suffix(name);
  const mark = Object.hasOwn(fileTypes, type) ? type : 'file';
  return '<div class="file-name"><span class="file-icon ' + mark + '" aria-hidden="true">' +
    (fileTypes[mark] || 'F') + '</span><span>' + escape(name) + '</span></div>';
}

function statusBadge(status) {
  return '<span class="status ' + status + '">' + icon(statuses[status].icon) + statuses[status].label + '</span>';
}

function detailsButton(doc) {
  return '<button type="button" class="icon-button" data-detail="' + escape(doc.id) +
    '" aria-label="查看 ' + escape(doc.name) + ' 的详情" title="查看详情">' + icon('eye') + '</button>';
}

function announce(message) {
  const notice = byId('notice');
  notice.textContent = message;
  notice.hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { notice.hidden = true; }, 3800);
}

function renderDocuments() {
  const docs = model.documents.filter((doc) => doc.kb === library);
  const counts = { all: docs.length, done: 0, pending: 0, running: 0, failed: 0 };
  for (const doc of docs) counts[doc.status] += 1;
  byId('document-count').textContent = docs.length + ' 个文档';
  byId('parse-pending').disabled = counts.pending === 0;

  // Keep the same filter controls while task updates arrive so keyboard focus stays visible.
  for (const button of byId('filters').children) {
    const key = button.dataset.filter;
    button.lastElementChild.textContent = counts[key];
    button.setAttribute('aria-pressed', String(filter === key));
  }
  const query = byId('search').value.trim().toLocaleLowerCase();
  const shown = docs.filter((doc) => (filter === 'all' || filter === doc.status) && doc.name.toLocaleLowerCase().includes(query));
  shown.sort((a, b) => sortNewest ? b.updated - a.updated : a.updated - b.updated);

  const focused = document.activeElement?.dataset;
  byId('document-rows').innerHTML = shown.map((doc) => {
    const canParse = doc.status === 'pending' || doc.status === 'failed';
    const action = canParse ? '<button type="button" class="text-button" data-parse="' + escape(doc.id) + '">' +
      (doc.status === 'failed' ? '重试' : '解析') + '</button>' : '';
    return '<tr><td>' + fileLabel(doc.name) + '</td><td class="number">' + formatSize(doc.size) +
      '</td><td>' + statusBadge(doc.status) + '</td><td>' + timestamp(doc.updated) +
      '</td><td><div class="row-actions">' + detailsButton(doc) + action + '</div></td></tr>';
  }).join('');
  restoreRowFocus(byId('document-rows'), focused);

  const hasFilters = filter !== 'all' || Boolean(query);
  byId('document-empty').hidden = shown.length !== 0;
  byId('empty-title').textContent = hasFilters ? '没有符合条件的文档' : '知识库暂无文档';
  byId('empty-description').textContent = hasFilters ? '试试修改关键词或切换状态。' : '选择文件或拖拽文件开始上传。';
  byId('clear-filters').hidden = !hasFilters;
  byId('sort-header').setAttribute('aria-sort', sortNewest ? 'descending' : 'ascending');
}

function restoreRowFocus(container, focused) {
  const docId = focused?.detail || focused?.parse;
  if (!docId || document.activeElement !== document.body) return;
  const rowButtons = [...container.querySelectorAll('button')];
  const replacement = rowButtons.find((button) => button.dataset.parse === focused.parse && focused.parse) ||
    rowButtons.find((button) => button.dataset.detail === docId);
  replacement?.focus({ preventScroll: true });
}

function renderTasks() {
  const docs = new Map(model.documents.filter((doc) => doc.kb === library).map((doc) => [doc.id, doc]));
  const tasks = model.tasks.filter((task) => docs.has(task.docId)).sort((a, b) => b.updated - a.updated);
  byId('task-count').textContent = tasks.length + ' 条';
  byId('task-empty').hidden = tasks.length !== 0;
  const focused = document.activeElement?.dataset;
  byId('task-rows').innerHTML = tasks.map((task) => {
    const doc = docs.get(task.docId);
    return '<tr><td>' + fileLabel(doc.name) + '</td><td>' + escape(task.phase) + '</td><td>' +
      statusBadge(task.status) + '</td><td>' + timestamp(task.updated) + '</td><td>' + detailsButton(doc) + '</td></tr>';
  }).join('');
  restoreRowFocus(byId('task-rows'), focused);
}

function renderDetail() {
  const doc = model.documents.find((item) => item.id === detailId);
  if (!doc) return;
  const recent = model.tasks.find((task) => task.docId === doc.id);
  const fields = [
    ['知识库', escape(libraries[doc.kb].name)],
    ['索引模式', escape(libraries[doc.kb].mode)],
    ['文件大小', formatSize(doc.size)],
    ['当前状态', statusBadge(doc.status)],
    ['更新时间', timestamp(doc.updated)],
  ];
  if (doc.hash) fields.push(['SHA-256', escape(doc.hash)]);
  if (recent) fields.push(['任务阶段', escape(recent.phase)]);
  if (recent?.error) fields.push(['任务反馈', escape(recent.error)]);
  byId('detail-content').innerHTML = '<div class="detail-file">' + fileLabel(doc.name) +
    '</div><dl class="detail-list">' + fields.map(([label, value]) => '<dt>' + label + '</dt><dd>' + value + '</dd>').join('') + '</dl>';
}

function renderCurrent() {
  if (view === 'documents') renderDocuments();
  else renderTasks();
  if (byId('detail').open) renderDetail();
}

function switchView(next) {
  view = next;
  const isDocuments = view === 'documents';
  const title = isDocuments ? '文档管理' : '任务记录';
  byId('page-title').textContent = title;
  byId('breadcrumb-current').textContent = title;
  document.title = title + ' · YF Vision RAG';
  byId('page-description').textContent = isDocuments ? '上传资料，跟踪解析进度，管理知识库文档。' : '查看当前知识库的解析与索引进度。';
  byId('documents-view').hidden = !isDocuments;
  byId('tasks-view').hidden = isDocuments;
  for (const button of document.querySelectorAll('.nav-item[data-view]')) {
    if (button.dataset.view === next) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  }
  renderCurrent();
}

function changeLibrary(next) {
  library = next;
  filter = 'all';
  byId('library').value = next;
  byId('search').value = '';
  setUploadMessage('');
  for (const button of document.querySelectorAll('[data-library]')) {
    button.setAttribute('aria-pressed', String(button.dataset.library === library));
  }
  renderQueue();
  renderCurrent();
}

function startParsing(docs) {
  const now = Date.now();
  for (const doc of docs) {
    doc.status = 'running';
    doc.updated = now;
    model.tasks.unshift({
      id: newId(), docId: doc.id, status: 'running', started: now, updated: now,
      duration: taskDuration, phase: '解析与切分',
    });
  }
  save();
  renderCurrent();
  announce('已发起 ' + docs.length + ' 项解析任务。');
}

function updateTasks() {
  const now = Date.now();
  let changed = false;
  for (const task of model.tasks) {
    if (task.status !== 'running') continue;
    const elapsed = now - task.started;
    if (elapsed >= task.duration) {
      const doc = model.documents.find((item) => item.id === task.docId);
      task.status = 'done';
      task.phase = '索引已就绪';
      task.updated = task.started + task.duration;
      if (doc) {
        doc.status = 'done';
        doc.updated = task.updated;
      }
      changed = true;
    } else if (elapsed >= task.duration * .6 && task.phase !== '构建索引') {
      task.phase = '构建索引';
      task.updated = now;
      changed = true;
    }
  }
  if (changed) {
    save();
    renderCurrent();
  }
}

function setUploadMessage(message) {
  const element = byId('upload-message');
  element.textContent = message;
  element.hidden = !message;
}

function addFiles(files) {
  const queue = queues[library];
  const errors = [];
  let accepted = 0;
  for (const file of files) {
    if (!file.name.includes('.') || !Object.hasOwn(fileTypes, suffix(file.name))) {
      errors.push(file.name + '：不支持该格式。');
    } else if (!file.size || file.size > maxFileSize) {
      errors.push(file.name + '：请选择大于 0 字节且不超过 100 MB 的文件。');
    } else {
      queue.push({ id: newId(), file, state: 'queued', offset: 0, hasher: null, digest: null });
      accepted += 1;
    }
  }
  setUploadMessage(errors.join('\n'));
  renderQueue();
  if (accepted) announce('已加入 ' + accepted + ' 个文件。');
}

const queueLabels = {
  queued: '等待开始', waiting: '排队中', uploading: '上传与校验中',
  paused: '已暂停', complete: '已登记，等待解析', duplicate: '内容重复，已跳过',
  error: '读取失败，可重试',
};

function renderQueue() {
  const queue = queues[library];
  byId('queue').hidden = queue.length === 0;
  byId('queue-count').textContent = queue.length + ' 个文件';
  byId('start-upload').disabled = !queue.some((entry) => entry.state === 'queued');
  const focused = byId('queue-list').contains(document.activeElement) ? document.activeElement.dataset : null;

  byId('queue-list').innerHTML = queue.map((entry) => {
    const { id, file, state, offset } = entry;
    const active = state === 'uploading';
    const showProgress = active || state === 'paused' || (state === 'waiting' && offset > 0);
    const percent = Math.floor(offset * 100 / file.size);
    const action = active ? ['pause', '暂停'] : state === 'paused' ? ['resume', '继续'] : state === 'error' ? ['resume', '重试'] : null;
    const button = (key, label) => '<button type="button" class="text-button" data-entry="' + id +
      '" data-queue-action="' + key + '" aria-label="' + label + ' ' + escape(file.name) + '">' + label + '</button>';
    const progress = showProgress ? ' · ' + percent + '%' : '';
    return '<li class="queue-entry" id="queue-' + id + '"><div>' + fileLabel(file.name) +
      '<small' + (state === 'error' ? ' class="queue-error"' : '') + '>' + formatSize(file.size) + ' · ' +
      queueLabels[state] + '<span>' + progress + '</span></small>' + (showProgress ? '<progress max="100" value="' + percent +
      '" aria-label="上传进度"></progress>' : '') + '</div>' +
      (action ? button(...action) : '') + (active ? '' : button('remove', '移除')) + '</li>';
  }).join('');

  if (focused && document.activeElement === document.body) {
    const buttons = [...byId('queue-list').querySelectorAll('[data-entry]')].filter((button) => button.dataset.entry === focused.entry);
    (buttons.find((button) => button.dataset.queueAction === focused.queueAction) || buttons[0])?.focus({ preventScroll: true });
  }
}

async function processQueue(kb) {
  if (uploadWorkers.has(kb)) return;
  uploadWorkers.add(kb);
  try {
    for (let item = queues[kb].find((entry) => entry.state === 'waiting'); item; item = queues[kb].find((entry) => entry.state === 'waiting')) {
      item.state = 'uploading';
      if (kb === library) renderQueue();
      try {
        await readFileInBlocks(item, kb);
      } catch {
        item.state = 'error';
        item.offset = 0;
        item.hasher = null;
        item.digest = null;
      }
      if (kb === library) renderQueue();
    }
  } finally {
    uploadWorkers.delete(kb);
  }
}

async function readFileInBlocks(item, kb) {
  const { file } = item;
  item.hasher ??= sha256.create();

  // Retain the hash and confirmed offset when paused. The delay lets small files
  // expose the same pause and resume states as larger ones during a demo.
  const blockSize = Math.min(2 * 1024 ** 2, Math.max(1, Math.ceil(file.size / 24)));
  while (item.offset < file.size) {
    const next = Math.min(item.offset + blockSize, file.size);
    await new Promise((resolve) => setTimeout(resolve, 72));
    if (item.state !== 'uploading') return;
    const block = await file.slice(item.offset, next).arrayBuffer();
    if (item.state !== 'uploading') return;
    item.hasher.update(block);
    item.offset = next;
    if (kb === library) {
      // Updating the meter in place keeps the pause button stable while it is clicked.
      const row = byId('queue-' + item.id);
      const percent = Math.floor(next * 100 / file.size);
      row.querySelector('progress').value = percent;
      row.querySelector('small span').textContent = ' · ' + percent + '%';
    }
  }
  item.digest = item.hasher.hex();
  item.hasher = null;
  const duplicate = model.documents.find((doc) => doc.kb === kb && doc.hash === item.digest);
  if (duplicate) {
    item.state = 'duplicate';
    if (kb === library) announce('内容重复，已跳过。现有文档为「' + duplicate.name + '」。');
    return;
  }
  item.state = 'complete';
  model.documents.push({
    id: newId(), kb, name: file.name, size: file.size, hash: item.digest, status: 'pending', updated: Date.now(),
  });
  save();
  if (kb === library) {
    renderCurrent();
    announce('「' + file.name + '」已登记，可以发起解析。');
  }
}

byId('filters').innerHTML = Object.entries({ all: { label: '全部' }, ...statuses }).map(([key, item]) =>
  '<button type="button" class="filter" data-filter="' + key + '" aria-pressed="false">' + item.label + '<span></span></button>'
).join('');
byId('search').addEventListener('input', renderDocuments);
byId('library').addEventListener('change', (event) => changeLibrary(event.target.value));
byId('choose-files').addEventListener('click', () => byId('file-input').click());
byId('file-input').addEventListener('change', (event) => {
  addFiles(event.target.files);
  event.target.value = '';
});
byId('clear-filters').addEventListener('click', () => {
  filter = 'all';
  byId('search').value = '';
  renderDocuments();
  byId('search').focus();
});
byId('sort-date').addEventListener('click', () => {
  sortNewest = !sortNewest;
  renderDocuments();
});
byId('parse-pending').addEventListener('click', () => {
  const pending = model.documents.filter((doc) => doc.kb === library && doc.status === 'pending');
  if (pending.length) startParsing(pending);
});
byId('start-upload').addEventListener('click', () => {
  for (const entry of queues[library]) {
    if (entry.state === 'queued') entry.state = 'waiting';
  }
  renderQueue();
  void processQueue(library);
});
byId('help').addEventListener('click', () => byId('help-dialog').showModal());
byId('detail').addEventListener('close', () => { detailId = null; });

const zone = byId('dropzone');
for (const name of ['dragenter', 'dragover']) {
  zone.addEventListener(name, (event) => {
    if (!event.dataTransfer.types.includes('Files')) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = 'copy';
    zone.classList.add('is-dragging');
  });
}
zone.addEventListener('dragleave', (event) => {
  if (!zone.contains(event.relatedTarget)) zone.classList.remove('is-dragging');
});
// Keep a misplaced file drop from navigating away and discarding the queue.
document.addEventListener('dragover', (event) => {
  if (event.dataTransfer.types.includes('Files')) event.preventDefault();
});
document.addEventListener('drop', (event) => {
  if (!event.dataTransfer.types.includes('Files')) return;
  event.preventDefault();
  zone.classList.remove('is-dragging');
  if (zone.contains(event.target)) addFiles(event.dataTransfer.files);
});

document.addEventListener('click', (event) => {
  const data = event.target.closest('button')?.dataset;
  if (!data) return;
  if (data.view) switchView(data.view);
  if (data.library) changeLibrary(data.library);
  if (data.filter) {
    filter = data.filter;
    renderDocuments();
  }
  if (data.detail) {
    detailId = data.detail;
    renderDetail();
    byId('detail').showModal();
  }
  if (data.parse) {
    const doc = model.documents.find((item) => item.id === data.parse && item.kb === library);
    if (doc && (doc.status === 'failed' || doc.status === 'pending')) startParsing([doc]);
  }
  if (data.queueAction) {
    const queue = queues[library];
    const item = queue.find((entry) => entry.id === data.entry);
    if (!item) return;
    if (data.queueAction === 'remove') queue.splice(queue.indexOf(item), 1);
    if (data.queueAction === 'pause') item.state = 'paused';
    if (data.queueAction === 'resume') {
      item.state = 'waiting';
      void processQueue(library);
    }
    renderQueue();
  }
});

switchView('documents');
updateTasks();
save();
setInterval(updateTasks, 400);
