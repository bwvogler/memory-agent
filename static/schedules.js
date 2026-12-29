// The Schedules view: what runs by itself, when, and how it has been going, in
// the centre pane beside Tasks and Skills (docs/decisions/0030).
//
// PURE, the way tasks.js and skills.js are and for the same reason: no pytest
// tier executes the served JavaScript, so a browser check calls
// `renderSchedulesView`/`renderScheduleDetail` directly with hostile input.
// Nothing here fetches or touches history; app.js passes callbacks in `h`.
// The actions - `h.onEnable(id, on)`, `h.onRun(id)`, `h.onDelete(id)` -
// resolve to `{ok}`, `{ok: false, message}`, or `{ok: false, quiet: true}`
// when there is nothing to report and nothing to redraw.
//
// There is no "New" button: a schedule is made by asking the agent, whose
// permission card shows the whole of it.
//
// A name and a prompt are agent-written, so: `textContent` only, short values
// through `kbFmt`, no class, id or href built from a value.

const SCHEDULE_RUN_STATES = new Map([
  ['started', 'running'],
  ['done', 'reported something'],
  ['quiet', 'nothing to report'],
  ['failed', 'failed'],
  ['stopped', 'stopped by a person'],
  ['interrupted', 'cut off by a restart'],
  ['skipped', 'skipped: the daily limit was reached'],
]);
const SCHEDULE_MAX_PROMPT_CHARS = 4000;

function scheduleRunState(state) {
  return SCHEDULE_RUN_STATES.get(state) || kbFmt(state) || 'unknown';
}

// "Next: 12 Jan 2027, 19:00" in the reader's own time zone; `when` beside it
// is in the schedule's.
function scheduleNextText(s) {
  if (!s.enabled) return kbFmt(s.paused_reason) ? 'Paused: ' + kbFmt(s.paused_reason) : 'Paused';
  if (!s.next_run_at) return 'Finished: it was to run once';
  if (Date.parse(s.next_run_at) <= Date.now()) return 'Due now';
  return 'Next: around ' + taskDate(s.next_run_at);
}

function scheduleHeader(title, h, back) {
  const bar = kbEl('div', 'tasks-bar');
  if (back) bar.appendChild(taskButton('text-btn tasks-back', 'All schedules', back, h.icon && h.icon('arrow_back')));
  bar.appendChild(kbEl('h1', 'tasks-title', title));
  const close = taskButton('icon-btn tasks-close', '', h.onClose, h.icon && h.icon('close'));
  close.title = 'Close schedules';
  close.setAttribute('aria-label', 'Close schedules');
  bar.appendChild(close);
  return bar;
}

function scheduleRow(s, h) {
  const row = kbEl('button', 'task-row');
  row.type = 'button';
  const main = kbEl('span', 'task-main');
  main.appendChild(kbEl('span', 'task-row-title', kbFmt(s.name) || '(unnamed)'));
  main.appendChild(kbEl('span', 'skill-description', 'Runs ' + kbFmt(s.when)));
  const meta = kbEl('span', 'task-meta');
  meta.appendChild(kbEl('span', s.enabled ? '' : 'task-blocked', scheduleNextText(s)));
  if (s.last_state) {
    meta.appendChild(kbEl('span', s.last_state === 'failed' ? 'task-blocked' : '',
      'Last run ' + taskAge(s.last_started_at, Date.now()) + ': ' + scheduleRunState(s.last_state)));
  }
  main.appendChild(meta);
  row.appendChild(main);
  row.addEventListener('click', () => h.onOpen(s.id));
  return row;
}

function renderSchedulesView(data, container, h) {
  const root = kbEl('div', 'tasks schedules');
  root.appendChild(scheduleHeader('Schedules', h, null));
  const schedules = Array.isArray(data.schedules) ? data.schedules : [];
  if (data.enabled === false) {
    const box = kbEl('div', 'kbview-warning');
    box.appendChild(kbEl('strong', '', 'Scheduled runs are turned off.'));
    box.appendChild(kbEl('span', '', 'Nothing below will run until SCHEDULE_MAX_RUNS_PER_DAY is above 0.'));
    root.appendChild(box);
  } else {
    root.appendChild(kbEl('p', 'schedules-note',
      'Things the agent does by itself. Ask it in chat to add or change one. '
      + 'Runs start around the time given, often an hour late and sometimes more.'));
  }
  if (!schedules.length) {
    root.appendChild(kbEl('div', 'empty', 'Nothing is scheduled.'));
  } else {
    const list = kbEl('div', 'tasks-list');
    schedules.forEach((s) => list.appendChild(scheduleRow(s, h)));
    root.appendChild(list);
  }
  container.textContent = '';
  container.appendChild(root);
}

function scheduleRunRow(run) {
  const item = kbEl('li', 'skill-log-item');
  const main = kbEl('div', 'skill-log-main');
  main.appendChild(kbEl('span', run.state === 'failed' ? 'skill-log-title task-blocked' : 'skill-log-title',
    scheduleRunState(run.state)));
  const meta = kbEl('span', 'task-meta');
  meta.appendChild(kbEl('span', '', taskDate(run.started_at)));
  if (run.retry) meta.appendChild(kbEl('span', '', 'second try'));
  main.appendChild(meta);
  if (run.error) main.appendChild(kbEl('span', 'skill-undo-error', kbFmt(run.error)));
  item.appendChild(main);
  return item;
}

function renderScheduleDetail(s, container, h) {
  const root = kbEl('div', 'tasks schedules');
  root.appendChild(scheduleHeader(kbFmt(s.name) || '(unnamed)', h, h.onBack));

  const facts = kbEl('div', 'task-meta schedule-facts');
  facts.appendChild(kbEl('span', '', 'Runs ' + kbFmt(s.when)));
  facts.appendChild(kbEl('span', s.enabled ? '' : 'task-blocked', scheduleNextText(s)));
  facts.appendChild(kbEl('span', '', 'Set up by ' + (kbFmt(s.created_by_name) || 'someone')));
  root.appendChild(facts);

  const error = kbEl('div', 'skill-undo-error');
  error.setAttribute('role', 'alert');
  const actions = kbEl('div', 'schedule-actions');
  const act = (label, cls, work) => {
    const btn = taskButton(cls, label, async () => {
      const buttons = [...actions.querySelectorAll('button')];
      buttons.forEach((b) => { b.disabled = true; });
      error.textContent = '';
      const result = await work();
      if (!result || result.ok) return; // app.js redrew the view
      buttons.forEach((b) => { b.disabled = false; });
      // `quiet`: nothing went wrong, the view just stays as it is.
      if (!result.quiet) error.textContent = kbFmt(result.message) || 'That did not work.';
    });
    actions.appendChild(btn);
  };
  if (s.enabled) {
    act('Run now', 'filled-btn', () => h.onRun(s.id));
    if (s.next_run_at) act('Pause', 'text-btn', () => h.onEnable(s.id, false));
  } else {
    act('Resume', 'filled-btn', () => h.onEnable(s.id, true));
  }
  if (s.last_state) act('Open its chat', 'text-btn', () => h.onChat(s.conversation_id));
  act('Delete', 'text-btn', () => h.onDelete(s.id, kbFmt(s.name)));
  root.appendChild(actions);
  root.appendChild(error);

  root.appendChild(kbEl('h2', '', 'What it asks for'));
  root.appendChild(kbEl('div', 'schedule-prompt', String(s.prompt || '').slice(0, SCHEDULE_MAX_PROMPT_CHARS)));

  root.appendChild(kbEl('h2', '', 'Recent runs'));
  const runs = Array.isArray(s.runs) ? s.runs : [];
  if (!runs.length) root.appendChild(kbEl('div', 'empty', 'It has not run yet.'));
  else {
    const list = kbEl('ul', 'skill-log');
    runs.forEach((run) => list.appendChild(scheduleRunRow(run)));
    root.appendChild(list);
  }
  container.textContent = '';
  container.appendChild(root);
}

function renderSchedulesError(container, message, h) {
  const root = kbEl('div', 'tasks schedules');
  root.appendChild(scheduleHeader('Schedules', h, null));
  const box = kbEl('div', 'kbview-warning');
  box.appendChild(kbEl('strong', '', 'The schedules could not be read.'));
  box.appendChild(kbEl('span', '', kbFmt(message) || 'Unknown error.'));
  root.appendChild(box);
  if (h.onRetry) root.appendChild(taskButton('filled-btn', 'Try again', h.onRetry));
  container.textContent = '';
  container.appendChild(root);
}
