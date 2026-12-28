// The Tasks view: the household's task ledger, read-only, in the centre pane.
// See the amendment in docs/decisions/0024.
//
// PURE, the way view.js is and for the same reason: no pytest tier executes the
// served JavaScript, so the only test this code gets is a browser check that
// calls `renderTasksView`/`renderTaskDetail` directly with hostile input and
// asserts on the DOM. Nothing here fetches, reads a global or touches history;
// app.js owns all of that and passes callbacks in `h`.
//
// Deciding what is shown is not done here either. `app/taskview.py` filters,
// sorts and - the part that matters - counts what each filter hid, where
// pytest can see it. This file draws those counts; it never computes one.
//
// The rules view.js states hold for task data too, which is agent-written and
// may quote a fetched page or an email: DOM nodes and `textContent` only;
// every short value through `kbFmt` (bounded at 200 characters, controls and
// bidi overrides stripped); no class or id derived from a value; no field ever
// becomes an href - a related task opens through a button that calls
// `h.onOpen(id)`; and anything keyed by untrusted text goes through a Map.
// The description and notes are the one place markdown is rendered, through
// `h.renderMarkdown`, which is app.js's sanitising renderer - the one every
// wiki page goes through.
//
// Loaded after view.js (for kbEl/kbFmt) and before app.js.

const TASK_STATUS_NAMES = new Map([
  ['open', 'open'],
  ['in_progress', 'in progress'],
  ['deferred', 'deferred'],
  ['closed', 'closed'],
]);
// The chip's class is chosen from this fixed table by the status, never built
// from it: a status the table does not know gets the plain class.
const TASK_STATUS_CLASS = new Map([
  ['open', 'task-status is-open'],
  ['in_progress', 'task-status is-progress'],
  ['deferred', 'task-status is-quiet'],
  ['closed', 'task-status is-quiet'],
]);
const TASK_STATUS_CHOICES = [
  ['active', 'Open work'],
  ['ready', 'Ready'],
  ['in_progress', 'In progress'],
  ['open', 'Open'],
  ['deferred', 'Deferred'],
  ['closed', 'Closed'],
  ['all', 'Every status'],
];
const TASK_SORT_CHOICES = [
  ['priority', 'Priority, then oldest'],
  ['newest', 'Newest first'],
  ['updated', 'Recently updated'],
];
const TASK_MAX_TAGS = 8;

function taskStatusName(status) {
  return TASK_STATUS_NAMES.get(status) || kbFmt(status) || 'unknown';
}

function taskChoiceName(choices, value) {
  const found = choices.find(([v]) => v === value);
  return found ? found[1] : kbFmt(value);
}

// "3d ago" from an ISO timestamp. `now` is passed in so a check can pin it.
function taskAge(iso, now) {
  const then = Date.parse(iso);
  if (!Number.isFinite(then)) return '';
  const secs = Math.max(0, (now - then) / 1000);
  if (secs < 3600) return Math.max(1, Math.round(secs / 60)) + 'm ago';
  if (secs < 86400) return Math.round(secs / 3600) + 'h ago';
  if (secs < 86400 * 60) return Math.round(secs / 86400) + 'd ago';
  return Math.round(secs / (86400 * 30)) + 'mo ago';
}

function taskDate(iso) {
  const then = Date.parse(iso);
  return Number.isFinite(then) ? new Date(then).toLocaleString() : '';
}

function taskPriority(value) {
  return Number.isInteger(value) && value >= 0 && value <= 4 ? 'P' + value : 'P?';
}

function taskTags(labels) {
  const tags = kbEl('span', 'kbview-tags');
  (Array.isArray(labels) ? labels : []).map(kbFmt).filter(Boolean).slice(0, TASK_MAX_TAGS)
    .forEach((label) => tags.appendChild(kbEl('span', 'kbview-tag', label)));
  return tags;
}

function taskButton(cls, text, onClick, iconNode) {
  const btn = kbEl('button', cls);
  btn.type = 'button';
  if (iconNode) btn.appendChild(iconNode);
  if (text) btn.appendChild(document.createTextNode(text));
  btn.addEventListener('click', onClick);
  return btn;
}

function taskSelect(label, value, options, onPick) {
  const wrap = kbEl('label', 'tasks-select');
  wrap.appendChild(kbEl('span', 'tasks-select-label', label));
  const select = document.createElement('select');
  options.forEach(([optionValue, text]) => {
    const option = document.createElement('option');
    option.value = optionValue;
    option.textContent = text;
    select.appendChild(option);
  });
  select.value = value;
  select.addEventListener('change', () => onPick(select.value));
  wrap.appendChild(select);
  return wrap;
}

// The heading every Tasks screen shares, with the one way out: Close goes back
// to whatever the centre pane showed before. The view is not one of the three
// panes, so it needs its own exit rather than a tab to leave by.
function taskHeader(title, h, back) {
  const bar = kbEl('div', 'tasks-bar');
  if (back) bar.appendChild(taskButton('text-btn tasks-back', 'All tasks', back, h.icon && h.icon('arrow_back')));
  bar.appendChild(kbEl('h1', 'tasks-title', title));
  const close = taskButton('icon-btn tasks-close', '', h.onClose, h.icon && h.icon('close'));
  close.title = 'Close tasks';
  close.setAttribute('aria-label', 'Close tasks');
  bar.appendChild(close);
  return bar;
}

function taskImportNote(ledger) {
  const state = ledger && ledger.import;
  if (state === 'done' || state === 'none' || state === undefined) return null;
  return kbEl(
    'div', 'kbview-warning',
    'The old ledgers have not all been copied in yet (import: ' + kbFmt(state) +
    '), so this list may be missing tasks filed before the move.',
  );
}

// What one hidden-count entry says, and the change that undoes it. Every
// active filter gets one, even at zero, because it is still on.
function taskHiddenLine(entry, filters) {
  const n = Number.isInteger(entry.count) ? entry.count : 0;
  switch (entry.filter) {
    case 'quiet':
      return [n + ' deferred / signal ' + (n === 1 ? 'task' : 'tasks') + ' hidden', 'Show them', { quiet: false }];
    case 'status':
      return [n + ' hidden by status: ' + taskChoiceName(TASK_STATUS_CHOICES, filters.status), 'Every status', { status: 'all' }];
    case 'label':
      return [n + ' hidden by label: ' + kbFmt(filters.label), 'Any label', { label: null }];
    case 'priority':
      return [n + ' hidden by priority: ' + taskPriority(filters.priority), 'Any priority', { priority: null }];
    case 'filed_by':
      return [n + ' hidden by filer: ' + kbFmt(filters.filed_by), 'Anyone', { filed_by: null }];
    case 'q':
      return [n + ' not matching “' + kbFmt(filters.q) + '”', 'Clear search', { q: '' }];
    default:
      return null;
  }
}

function taskRow(task, h, now) {
  const row = kbEl('button', 'task-row');
  row.type = 'button';
  row.appendChild(kbEl('span', 'task-priority', taskPriority(task.priority)));
  const main = kbEl('span', 'task-main');
  main.appendChild(kbEl('span', 'task-row-title', kbFmt(task.title) || '(untitled)'));
  const meta = kbEl('span', 'task-meta');
  meta.appendChild(kbEl('span', 'task-id', kbFmt(task.id)));
  meta.appendChild(kbEl('span', TASK_STATUS_CLASS.get(task.status) || 'task-status', taskStatusName(task.status)));
  if (task.open_blockers > 0) {
    meta.appendChild(kbEl('span', 'task-blocked', 'blocked by ' + task.open_blockers));
  } else if (task.ready) {
    meta.appendChild(kbEl('span', 'task-ready', 'ready'));
  }
  if (task.filed_by) meta.appendChild(kbEl('span', '', 'by ' + kbFmt(task.filed_by)));
  const age = taskAge(task.created_at, now);
  if (age) meta.appendChild(kbEl('span', '', age));
  main.appendChild(meta);
  if (Array.isArray(task.labels) && task.labels.length) main.appendChild(taskTags(task.labels));
  row.appendChild(main);
  const id = task.id;
  row.addEventListener('click', () => h.onOpen(id));
  return row;
}

// The list, its filters and its account of what they hide. `data` is the
// GET /api/tasks response; `h` is {onChange(patch), onOpen(id), onClose(),
// icon(name), now}.
function renderTasksView(data, container, h) {
  const now = h.now || Date.now();
  const f = data.filters || {};
  const facets = data.facets || {};
  const root = kbEl('div', 'tasks');
  root.appendChild(taskHeader('Tasks', h, null));
  root.appendChild(kbEl('p', 'tasks-sub', 'Read-only. The agent files and updates these; ask it in the chat to change one.'));
  const importNote = taskImportNote(data.ledger);
  if (importNote) root.appendChild(importNote);

  // --- the filters
  const tools = kbEl('div', 'tasks-tools');
  const search = kbEl('div', 'nav-search tasks-search');
  if (h.icon) search.appendChild(h.icon('search'));
  const input = document.createElement('input');
  input.type = 'search';
  input.placeholder = 'Search titles and descriptions…';
  input.setAttribute('aria-label', 'Search tasks');
  input.autocomplete = 'off';
  input.value = f.q || '';
  input.addEventListener('input', () => h.onChange({ q: input.value }, { typing: true }));
  search.appendChild(input);
  tools.appendChild(search);

  const selects = kbEl('div', 'tasks-selects');
  const statusCounts = new Map(Object.entries(facets.status || {}));
  const statusOptions = TASK_STATUS_CHOICES.map(([value, text]) => {
    let count;
    if (value === 'ready') count = facets.ready;
    else if (statusCounts.has(value)) count = statusCounts.get(value);
    return [value, Number.isInteger(count) ? text + ' (' + count + ')' : text];
  });
  selects.appendChild(taskSelect('Status', f.status || 'active', statusOptions, (v) => h.onChange({ status: v })));

  // Facets arrive as [name, count] pairs, not objects keyed by name: a label
  // is free text a turn wrote, and `__proto__` is a label like any other.
  const pairs = (list) => (Array.isArray(list) ? list : [])
    .filter((p) => Array.isArray(p) && typeof p[0] === 'string');
  const labelOptions = [['', 'Any label']].concat(
    pairs(facets.labels).map(([name, count]) => [name, kbFmt(name) + ' (' + count + ')']));
  if (f.label && !labelOptions.some(([v]) => v === f.label)) labelOptions.push([f.label, kbFmt(f.label) + ' (0)']);
  selects.appendChild(taskSelect('Label', f.label || '', labelOptions, (v) => h.onChange({ label: v || null })));

  const priorityOptions = [['', 'Any priority']].concat(
    (Array.isArray(facets.priority) ? facets.priority : [[0], [1], [2], [3], [4]])
      .map(([p, count]) => [String(p), taskPriority(p) + (Number.isInteger(count) ? ' (' + count + ')' : '')]));
  selects.appendChild(taskSelect(
    'Priority', Number.isInteger(f.priority) ? String(f.priority) : '', priorityOptions,
    (v) => h.onChange({ priority: v === '' ? null : Number(v) }),
  ));

  const filerOptions = [['', 'Anyone']].concat(
    pairs(facets.filed_by).map(([name, count]) => [name, kbFmt(name) + ' (' + count + ')']));
  if (f.filed_by && !filerOptions.some(([v]) => v === f.filed_by)) filerOptions.push([f.filed_by, kbFmt(f.filed_by) + ' (0)']);
  selects.appendChild(taskSelect('Filed by', f.filed_by || '', filerOptions, (v) => h.onChange({ filed_by: v || null })));

  selects.appendChild(taskSelect('Sort', f.sort || 'priority', TASK_SORT_CHOICES, (v) => h.onChange({ sort: v })));
  tools.appendChild(selects);

  // The toggle that hides the evidence. A filter chip in M3 terms: pressed
  // means "hiding", which is the default.
  const quietCount = Number.isInteger(facets.quiet) ? facets.quiet : 0;
  const toggle = taskButton(
    'tasks-toggle',
    'Hide deferred & signal tasks (' + quietCount + ')',
    () => h.onChange({ quiet: !f.quiet }),
  );
  toggle.setAttribute('aria-pressed', f.quiet ? 'true' : 'false');
  tools.appendChild(toggle);
  root.appendChild(tools);

  // --- what is hidden, said rather than implied (ADR 0018's rule, kept)
  const summary = kbEl('div', 'tasks-summary');
  summary.appendChild(kbEl(
    'p', 'tasks-count',
    'Showing ' + data.shown + ' of ' + data.total + (data.total === 1 ? ' task.' : ' tasks.'),
  ));
  const hidden = Array.isArray(data.hidden) ? data.hidden : [];
  if (hidden.length) {
    const list = kbEl('ul', 'tasks-hidden');
    hidden.forEach((entry) => {
      const line = taskHiddenLine(entry, f);
      if (!line) return;
      const [text, undoText, patch] = line;
      const item = kbEl('li', 'tasks-hidden-item');
      item.appendChild(kbEl('span', '', text));
      item.appendChild(taskButton('text-btn', undoText, () => h.onChange(patch)));
      list.appendChild(item);
    });
    summary.appendChild(list);
  }
  root.appendChild(summary);

  // --- the tasks
  const tasks = Array.isArray(data.tasks) ? data.tasks : [];
  if (tasks.length) {
    const list = kbEl('ul', 'tasks-list');
    tasks.forEach((task) => {
      const item = kbEl('li', 'tasks-item');
      item.appendChild(taskRow(task, h, now));
      list.appendChild(item);
    });
    root.appendChild(list);
  } else {
    root.appendChild(kbEl(
      'p', 'kbview-empty',
      data.total ? 'No task matches these filters. The lines above say what each one hid.' : 'The ledger is empty.',
    ));
  }

  container.textContent = '';
  container.appendChild(root);
  return { search: input };
}

function taskRelated(title, items, h) {
  const section = kbEl('section', 'task-related');
  section.appendChild(kbEl('h2', '', title));
  const list = kbEl('ul', 'tasks-list');
  items.forEach((other) => {
    const item = kbEl('li', 'tasks-item');
    const row = kbEl('button', 'task-row task-link');
    row.type = 'button';
    const main = kbEl('span', 'task-main');
    main.appendChild(kbEl('span', 'task-row-title', kbFmt(other.title) || '(not in this ledger)'));
    const meta = kbEl('span', 'task-meta');
    meta.appendChild(kbEl('span', 'task-id', kbFmt(other.id)));
    if (other.status) {
      meta.appendChild(kbEl('span', TASK_STATUS_CLASS.get(other.status) || 'task-status', taskStatusName(other.status)));
    }
    main.appendChild(meta);
    row.appendChild(main);
    if (other.title) {
      const id = other.id;
      row.addEventListener('click', () => h.onOpen(id));
    } else {
      // An edge to an id this table does not hold (another prefix, an
      // external reference) blocks nothing and has nothing to open.
      row.disabled = true;
    }
    item.appendChild(row);
    list.appendChild(item);
  });
  section.appendChild(list);
  return section;
}

// One task in full. `data` is the GET /api/tasks/{id} response; `h` is
// {onOpen(id), onBack(), onClose(), renderMarkdown(node, raw), icon(name), now}.
function renderTaskDetail(data, container, h) {
  const task = (data && data.task) || {};
  const now = h.now || Date.now();
  const root = kbEl('div', 'tasks');
  root.appendChild(taskHeader(kbFmt(task.title) || '(untitled)', h, h.onBack));
  const importNote = taskImportNote(data && data.ledger);
  if (importNote) root.appendChild(importNote);

  const fields = kbEl('dl', 'kbview-fields');
  const field = (label, value) => {
    if (value === null || value === undefined || value === '') return;
    fields.appendChild(kbEl('dt', 'kbview-field-label', label));
    const dd = kbEl('dd', 'kbview-field-value');
    if (value instanceof Node) dd.appendChild(value);
    else dd.textContent = value;
    fields.appendChild(dd);
  };
  field('ID', kbFmt(task.id));
  field('Status', taskStatusName(task.status) + (task.status === 'closed' && task.close_reason ? ' — ' + kbFmt(task.close_reason) : ''));
  field('Priority', taskPriority(task.priority));
  field('Type', kbFmt(task.issue_type));
  if (Array.isArray(task.labels) && task.labels.length) field('Labels', taskTags(task.labels));
  field('Filed by', kbFmt(task.filed_by));
  field('Created', task.created_at ? taskDate(task.created_at) + ' (' + taskAge(task.created_at, now) + ')' : '');
  field('Updated', taskDate(task.updated_at));
  field('Closed', taskDate(task.closed_at));
  if (task.open_blockers > 0) field('Blocked by', task.open_blockers + ' open ' + (task.open_blockers === 1 ? 'task' : 'tasks'));
  const card = kbEl('div', 'kbview-chips task-fields');
  card.appendChild(fields);
  root.appendChild(card);

  const description = kbEl('div', 'task-description');
  if (typeof task.description === 'string' && task.description.trim()) {
    h.renderMarkdown(description, task.description);
  } else {
    description.appendChild(kbEl('p', 'kbview-blank', 'No description.'));
  }
  root.appendChild(description);

  const blockedBy = Array.isArray(task.blocked_by) ? task.blocked_by : [];
  const blocks = Array.isArray(task.blocks) ? task.blocks : [];
  if (blockedBy.length) root.appendChild(taskRelated('Blocked by', blockedBy, h));
  if (blocks.length) root.appendChild(taskRelated('Blocks', blocks, h));

  const notes = Array.isArray(task.notes) ? task.notes : [];
  const notesSection = kbEl('section', 'task-notes');
  notesSection.appendChild(kbEl('h2', '', notes.length ? 'Notes (' + notes.length + ')' : 'Notes'));
  if (!notes.length) notesSection.appendChild(kbEl('p', 'kbview-blank', 'No notes.'));
  // Oldest first, as the server returns them: a note answers the ones before.
  notes.forEach((note) => {
    const item = kbEl('article', 'task-note');
    const byline = [kbFmt(note.author) || 'unknown', taskDate(note.at)].filter(Boolean).join(' · ');
    item.appendChild(kbEl('div', 'task-note-by', byline));
    const body = kbEl('div', 'task-note-body');
    h.renderMarkdown(body, typeof note.body === 'string' ? note.body : '');
    item.appendChild(body);
    notesSection.appendChild(item);
  });
  root.appendChild(notesSection);

  container.textContent = '';
  container.appendChild(root);
}

// A ledger that could not be read, said as that - never drawn as an empty list.
function renderTasksError(container, message, h) {
  const root = kbEl('div', 'tasks');
  root.appendChild(taskHeader('Tasks', h, null));
  const box = kbEl('div', 'kbview-warning');
  box.appendChild(kbEl('strong', '', h.heading || 'The task ledger could not be read.'));
  box.appendChild(kbEl('span', '', kbFmt(message) || 'Unknown error.'));
  root.appendChild(box);
  if (h.onRetry) root.appendChild(taskButton('filled-btn', 'Try again', h.onRetry));
  container.textContent = '';
  container.appendChild(root);
}
