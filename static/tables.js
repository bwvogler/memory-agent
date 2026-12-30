// The Tables view: the household's own tables, read and edited in the centre
// pane. See docs/decisions/0032.
//
// PURE, the way tasks.js is and for the same reason: no pytest tier executes
// the served JavaScript, so the only test this code gets is a browser check
// that calls these functions directly with hostile input and asserts on the
// DOM. Nothing here fetches, reads a global or touches history; app.js owns
// all of that and passes callbacks in `h`.
//
// Deciding what is shown is not done here. `app/tableview.py` sorts, searches,
// sums and counts what a search hid, where pytest can see it.
//
// A table's names and values are written by the agent, and with a published
// site by people outside the household. So: DOM nodes and `textContent` only;
// no class or id derived from a value; a row is a list of cells in column
// order, never looked up by a column's name; and no value ever becomes an
// href. A cell that names a wiki page, or points at a row of another table,
// opens through a button that calls back into app.js.
//
// Loaded after view.js (for kbEl/kbClean) and before app.js.

const TABLE_KIND_HINT = new Map([
  ['number', 'a number'],
  ['date', 'a date, like 2026-03-01'],
  ['bool', 'true or false'],
  ['list', 'a list, like {a,b}'],
  ['json', 'JSON'],
  ['text', ''],
]);

function tableButton(cls, text, onClick, iconNode) {
  const btn = kbEl('button', cls);
  btn.type = 'button';
  if (iconNode) btn.appendChild(iconNode);
  if (text) btn.appendChild(document.createTextNode(kbClean(text)));
  btn.addEventListener('click', onClick);
  return btn;
}

function tableHeader(title, h, back, backLabel) {
  const bar = kbEl('div', 'tasks-bar');
  if (back) bar.appendChild(tableButton('text-btn tasks-back', backLabel, back, h.icon && h.icon('arrow_back')));
  bar.appendChild(kbEl('h1', 'tasks-title', title));
  return bar;
}

function tableWhen(iso) {
  const then = Date.parse(iso);
  return Number.isFinite(then) ? new Date(then).toLocaleString() : '';
}

// One change, with its Undo where the server says one would work and the
// reason where it would not. `h.onUndo(change, button, note)` does the call.
function tableChangeItem(change, h) {
  const item = kbEl('li', 'table-change');
  const head = kbEl('div', 'table-change-head');
  head.appendChild(kbEl('span', 'table-change-summary', change.summary || '(no description)'));
  const who = change.actor_name ? change.actor_name + ', ' : '';
  head.appendChild(kbEl('span', 'table-change-meta', who + tableWhen(change.at)));
  item.appendChild(head);
  (Array.isArray(change.lines) ? change.lines : []).slice(0, 12)
    .forEach((line) => item.appendChild(kbEl('div', 'table-change-line', line)));
  if (change.sql) {
    const details = kbEl('details', 'table-change-sql');
    details.appendChild(kbEl('summary', '', 'Show the SQL'));
    details.appendChild(kbEl('pre', '', change.sql));
    item.appendChild(details);
  }
  const note = kbEl('div', 'verdict');
  if (change.undone) {
    note.textContent = 'Undone';
    item.appendChild(note);
  } else if (change.undoable) {
    const btn = tableButton('revert', change.kind === 'undo' ? 'Put it back' : 'Undo',
      () => h.onUndo(change, btn, note));
    item.appendChild(btn);
    item.appendChild(note);
  } else if (change.why_not) {
    note.textContent = change.why_not;
    item.appendChild(note);
  }
  return item;
}

function tableChanges(changes, h, title) {
  const section = kbEl('section', 'table-changes');
  section.appendChild(kbEl('h2', '', title));
  const list = Array.isArray(changes) ? changes : [];
  if (!list.length) {
    section.appendChild(kbEl('p', 'tasks-sub', 'No changes yet.'));
    return section;
  }
  const ul = kbEl('ul', 'table-change-list');
  list.forEach((change) => ul.appendChild(tableChangeItem(change, h)));
  section.appendChild(ul);
  return section;
}

function renderTablesError(container, message, h) {
  container.replaceChildren();
  container.appendChild(tableHeader('Tables', h, null));
  container.appendChild(kbEl('p', 'verdict', message || 'The tables could not be loaded.'));
  if (h.onRetry) container.appendChild(tableButton('text-btn', 'Try again', h.onRetry));
}

// The list of tables, and the newest changes to any of them.
function renderTablesList(data, container, h) {
  container.replaceChildren();
  container.appendChild(tableHeader('Tables', h, null));
  const tables = Array.isArray(data.tables) ? data.tables : [];
  if (!tables.length) {
    container.appendChild(kbEl('p', 'tasks-sub',
      'No tables yet. Ask in chat for one - "make a table for Christmas presents" - and it appears here.'));
  } else {
    const ul = kbEl('ul', 'tasks-list');
    tables.forEach((table) => {
      const li = kbEl('li', 'tasks-item');
      const row = tableButton('task-row', '', () => h.onOpenTable(table.name));
      const main = kbEl('span', 'task-main');
      main.appendChild(kbEl('span', 'task-row-title', table.name));
      const count = Number.isInteger(table.rows) ? table.rows : 0;
      const cols = (Array.isArray(table.columns) ? table.columns : []).slice(0, 8).map(kbClean).join(', ');
      main.appendChild(kbEl('span', 'task-meta', count + (count === 1 ? ' row' : ' rows') + (cols ? ' - ' + cols : '')));
      row.appendChild(main);
      li.appendChild(row);
      ul.appendChild(li);
    });
    container.appendChild(ul);
  }
  container.appendChild(tableChanges(data.changes, h, 'Recent changes'));
}

// A cell's display node. A link to a wiki page or to another table's row is a
// button; everything else is text.
function tableCellContent(cell, column, h) {
  if (cell.null) return kbEl('span', 'table-null', 'empty');
  const text = cell.text + (cell.cut ? '…' : '');
  if (column.links_to && !cell.cut) {
    return tableButton('table-link', text, (e) => {
      e.stopPropagation();
      h.onOpenRow(column.links_to, cell.text);
    });
  }
  if (!cell.cut && h.isKbPath && h.isKbPath(cell.text)) {
    return tableButton('table-link', text, (e) => {
      e.stopPropagation();
      h.onOpenPath(cell.text);
    });
  }
  return kbEl('span', '', text);
}

// Replaces a cell's content with an editor. Enter or leaving the box saves,
// Escape cancels. `save(value)` returns a promise that rejects with a message.
function tableEdit(host, cell, column, save, restore) {
  const multiline = column.kind === 'text' && (cell.text.length > 60 || cell.text.includes('\n'));
  const input = document.createElement(multiline ? 'textarea' : 'input');
  input.className = 'table-edit';
  input.value = cell.null ? '' : cell.text;
  const hint = TABLE_KIND_HINT.get(column.kind) || '';
  if (hint) input.placeholder = hint;
  input.setAttribute('aria-label', kbClean(column.name));
  let done = false;
  const finish = async (commit) => {
    if (done) return;
    done = true;
    if (!commit || input.value === (cell.null ? '' : cell.text)) { restore(); return; }
    input.disabled = true;
    try {
      await save(input.value);
    } catch (err) {
      done = false;
      input.disabled = false;
      input.classList.add('is-error');
      input.title = kbClean((err && err.message) || 'not saved');
      input.focus();
    }
  };
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { e.preventDefault(); finish(false); }
    if (e.key === 'Enter' && (!multiline || e.metaKey || e.ctrlKey)) { e.preventDefault(); finish(true); }
  });
  input.addEventListener('blur', () => finish(true));
  input.addEventListener('click', (e) => e.stopPropagation());
  host.replaceChildren(input);
  input.focus();
}

function tableChecks(checks) {
  const section = kbEl('section', 'table-checks');
  section.appendChild(kbEl('h2', '', 'Checks'));
  if (!Array.isArray(checks)) {
    section.appendChild(kbEl('p', 'verdict', 'The checks could not be run just now.'));
    return section;
  }
  const ul = kbEl('ul', 'table-check-list');
  checks.forEach((check) => {
    const li = kbEl('li', 'table-check');
    const found = Array.isArray(check.findings) ? check.findings : [];
    li.appendChild(kbEl('span', 'table-check-label', check.label));
    li.appendChild(kbEl('span', found.length ? 'table-check-result is-found' : 'table-check-result',
      found.length ? String(found.length) + ' found' : 'none'));
    found.slice(0, 20).forEach((f) => {
      const detail = kbEl('div', 'table-check-detail', f.detail);
      detail.appendChild(kbEl('span', 'table-check-fix', ' ' + (f.fix || '')));
      li.appendChild(detail);
    });
    ul.appendChild(li);
  });
  section.appendChild(ul);
  return section;
}

function tableAddForm(data, h) {
  const form = kbEl('form', 'table-add');
  form.appendChild(kbEl('h2', '', 'Add a row'));
  const inputs = [];
  data.columns.forEach((column) => {
    if (!column.editable) return;
    const label = kbEl('label', 'tasks-select');
    label.appendChild(kbEl('span', 'tasks-select-label', column.name + (column.required ? ' (required)' : '')));
    const input = document.createElement('input');
    input.type = 'text';
    input.placeholder = TABLE_KIND_HINT.get(column.kind) || '';
    label.appendChild(input);
    form.appendChild(label);
    inputs.push([column, input]);
  });
  const note = kbEl('div', 'verdict');
  const submit = kbEl('button', 'text-btn', 'Add row');
  submit.type = 'submit';
  form.appendChild(submit);
  form.appendChild(note);
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    // A list of pairs, not an object keyed by column names from the table.
    const values = inputs.filter(([, input]) => input.value !== '').map(([column, input]) => [column.name, input.value]);
    submit.disabled = true;
    note.textContent = '';
    try {
      await h.onAddRow(values);
    } catch (err) {
      note.textContent = kbClean((err && err.message) || 'not added');
      submit.disabled = false;
    }
  });
  return form;
}

// One table. Returns the search box so app.js can keep focus across a redraw.
function renderTableView(data, container, h) {
  container.replaceChildren();
  container.appendChild(tableHeader(data.name, h, h.onBack, 'All tables'));
  if (data.readonly) container.appendChild(kbEl('p', 'tasks-sub', data.readonly));
  if (data.truncated) {
    container.appendChild(kbEl('p', 'verdict',
      'Only the first ' + data.total + ' rows are loaded. Sums and searches cover those; ask in chat for the rest.'));
  }

  const tools = kbEl('div', 'tasks-tools');
  const searchWrap = kbEl('div', 'nav-search tasks-search');
  if (h.icon) searchWrap.appendChild(h.icon('search'));
  const search = document.createElement('input');
  search.type = 'search';
  search.placeholder = 'Search this table…';
  search.setAttribute('aria-label', 'Search this table');
  search.value = data.q || '';
  search.addEventListener('input', () => h.onSearch(search.value));
  searchWrap.appendChild(search);
  tools.appendChild(searchWrap);
  container.appendChild(tools);

  const summary = kbEl('div', 'tasks-summary');
  summary.appendChild(kbEl('p', 'tasks-count',
    data.shown === data.total ? data.total + (data.total === 1 ? ' row' : ' rows')
      : data.shown + ' of ' + data.total + ' rows'));
  const hidden = Array.isArray(data.hidden) ? data.hidden : [];
  if (hidden.length) {
    const ul = kbEl('ul', 'tasks-hidden');
    hidden.forEach((entry) => {
      const li = kbEl('li', 'tasks-hidden-item');
      li.appendChild(kbEl('span', '', entry.count + ' hidden by ' + entry.label));
      li.appendChild(tableButton('text-btn', 'Clear', () => h.onSearch('')));
      ul.appendChild(li);
    });
    summary.appendChild(ul);
  }
  container.appendChild(summary);

  const scroller = kbEl('div', 'table-scroll');
  const table = kbEl('table', 'hh-table');
  const thead = document.createElement('thead');
  const headRow = document.createElement('tr');
  data.columns.forEach((column) => {
    const th = document.createElement('th');
    th.scope = 'col';
    const arrow = data.sort === column.name ? (data.desc ? ' ↓' : ' ↑') : '';
    const btn = tableButton('table-sort', column.name + arrow, () => h.onSort(column.name));
    btn.title = kbClean(column.type);
    th.appendChild(btn);
    headRow.appendChild(th);
  });
  if (data.key) headRow.appendChild(document.createElement('th'));
  thead.appendChild(headRow);
  table.appendChild(thead);

  const tbody = document.createElement('tbody');
  data.rows.forEach((row) => {
    const tr = document.createElement('tr');
    row.cells.forEach((cell, i) => {
      const column = data.columns[i];
      const td = document.createElement('td');
      if (column.kind === 'number') td.className = 'is-number';
      const show = () => td.replaceChildren(tableCellContent(cell, column, h));
      show();
      if (column.editable && row.id !== null) {
        td.classList.add('is-editable');
        td.tabIndex = 0;
        const edit = () => {
          // A cell cut for length is edited on the row's own page, in full.
          if (cell.cut) { h.onOpenRow(data.name, row.id); return; }
          if (td.querySelector('.table-edit')) return;
          tableEdit(td, cell, column, (value) => h.onSaveCell(row, column.name, value), show);
        };
        td.addEventListener('click', edit);
        td.addEventListener('keydown', (e) => { if (e.key === 'Enter' && e.target === td) { e.preventDefault(); edit(); } });
      }
      tr.appendChild(td);
    });
    if (data.key) {
      const td = kbEl('td', 'table-open');
      const open = tableButton('icon-btn', '', () => h.onOpenRow(data.name, row.id), h.icon && h.icon('open_in_new'));
      open.title = 'Open this row';
      open.setAttribute('aria-label', 'Open this row');
      td.appendChild(open);
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);

  const totals = Array.isArray(data.totals) ? data.totals : [];
  if (totals.some((t) => t !== null && t !== undefined)) {
    const tfoot = document.createElement('tfoot');
    const tr = document.createElement('tr');
    data.columns.forEach((column, i) => {
      const td = kbEl('td', 'is-number', totals[i] === null || totals[i] === undefined ? '' : String(totals[i]));
      tr.appendChild(td);
    });
    if (data.key) tr.appendChild(document.createElement('td'));
    tfoot.appendChild(tr);
    table.appendChild(tfoot);
  }
  scroller.appendChild(table);
  container.appendChild(scroller);
  if (!data.rows.length) {
    container.appendChild(kbEl('p', 'tasks-sub', data.total ? 'No row matches.' : 'No rows yet.'));
  }

  if (!data.readonly) container.appendChild(tableAddForm(data, h));
  container.appendChild(tableChecks(data.checks));
  container.appendChild(tableChanges(data.changes, h, 'Changes to this table'));
  return { search };
}

// One row at its own address: every column, long text in full.
function renderRowView(data, container, h) {
  container.replaceChildren();
  container.appendChild(tableHeader(data.name + ' - row ' + kbClean(String(data.id)), h, h.onBack, data.name));
  const list = kbEl('dl', 'table-row-fields');
  data.cells.forEach((cell, i) => {
    const column = data.columns[i];
    list.appendChild(kbEl('dt', '', column.name));
    const dd = kbEl('dd', '');
    const show = () => dd.replaceChildren(tableCellContent(cell, column, h));
    show();
    if (column.editable) {
      dd.classList.add('is-editable');
      dd.tabIndex = 0;
      const edit = () => {
        if (dd.querySelector('.table-edit')) return;
        tableEdit(dd, cell, column, (value) => h.onSaveCell({ id: data.id, v: data.v }, column.name, value), show);
      };
      dd.addEventListener('click', edit);
      dd.addEventListener('keydown', (e) => { if (e.key === 'Enter' && e.target === dd) { e.preventDefault(); edit(); } });
    }
    list.appendChild(dd);
  });
  container.appendChild(list);
  if (!data.readonly) {
    const note = kbEl('div', 'verdict');
    const del = tableButton('revert', 'Delete this row', async () => {
      del.disabled = true;
      try {
        await h.onDeleteRow({ id: data.id, v: data.v });
      } catch (err) {
        note.textContent = kbClean((err && err.message) || 'not deleted');
        del.disabled = false;
      }
    });
    container.appendChild(del);
    container.appendChild(note);
  }
}

// A row or table that a link named and that is not there any more.
function renderTableGone(container, message, h) {
  container.replaceChildren();
  container.appendChild(tableHeader('Tables', h, h.onBack, 'All tables'));
  container.appendChild(kbEl('p', 'tasks-sub', message));
}

// The left pane's group: one row per table. Nothing is drawn when there are
// none and the feature is on, except the heading and a hint.
function renderTablesNav(tables, container, h) {
  container.replaceChildren();
  const heading = tableButton('tree-group-label table-nav-title', 'Tables', () => h.onOpenTable(null));
  container.appendChild(heading);
  (Array.isArray(tables) ? tables : []).forEach((table) => {
    const a = tableButton('table-nav-row', '', () => h.onOpenTable(table.name), h.icon && h.icon('table'));
    a.appendChild(kbEl('span', 'label', table.name));
    a.dataset.table = 'row';
    a.title = kbClean(table.name);
    if (h.isActive && h.isActive(table.name)) a.classList.add('active');
    container.appendChild(a);
  });
}
