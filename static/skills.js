// The Skills view: every skill the agent is offered, how each is used, and the
// history of what the agent has done to them, in the centre pane beside the
// Tasks view. It replaced `memory/evolution.md` - see the Skills-view
// amendment in docs/decisions/0008.
//
// PURE, the way view.js and tasks.js are and for the same reason: no pytest
// tier executes the served JavaScript, so the only test this code gets is a
// browser check that calls `renderSkillsView`/`renderSkillDetail` directly
// with hostile input and asserts on the DOM. Nothing here fetches, reads a
// global or touches history; app.js owns all of that and passes callbacks in
// `h`. The one action, Undo, is `h.onUndo(changeId)`, which resolves to
// `{ok}` or `{ok: false, message}`.
//
// It is also where a skill's files are read: the file tree leaves `skills/`
// and `retired-skills/` to this view (the amendment in docs/decisions/0018),
// so a skill's page shows its instructions and lists every other file, and
// the list page lists what belongs to no skill. The file BODIES are fetched
// by app.js and handed in as `docs`; markdown is drawn only by
// `h.renderMarkdown(node, raw, ctx)`, app.js's sanitising renderer - this
// file never touches innerHTML. Whether a file may be edited is the server's
// `editable` (evolve.skill_files); a built-in file is never offered Edit
// here whatever that says. Opening a file is `h.onOpenFile(entry)`, editing
// one `h.onEdit(entry)`.
//
// Nothing is decided here either. Whether a change can still be undone, and
// whether a Revert rolled it back, is `evolve.annotate_log` in Python, where
// pytest can see it. This file draws `state` and `undoable`; it never works
// one out.
//
// The rules view.js states hold here too. A skill's name and description are
// agent-written, a summary quotes a skill, and an entry from the old file is
// whatever that file held: DOM nodes and `textContent` only; every short
// value through `kbFmt` (bounded at 200 characters, controls and bidi
// overrides stripped); no class or id derived from a value - a chip's class
// comes from a fixed Map; no field ever becomes an href - a skill opens
// through a button that calls `h.onOpen(name)`; and anything keyed by
// untrusted text goes through a Map.
//
// Loaded after view.js (kbEl/kbFmt) and tasks.js (taskButton/taskAge/taskDate)
// and before app.js.

const BACKSTAGE_SECTIONS = [
  ['tasks', 'Tasks'],
  ['skills', 'Skills'],
  ['schedules', 'Schedules'],
  ['costs', 'Costs'],
];

// The switcher above both views: one area, reached from one button in the app
// bar, with a section for each thing a person looks at behind the scenes. An
// M3 segmented button. `h.onSection(name)` is called for the other section;
// pressing the current one does nothing.
function renderBackstageSwitcher(container, active, h) {
  const group = kbEl('div', 'backstage-switch');
  group.setAttribute('role', 'group');
  group.setAttribute('aria-label', 'Behind the scenes');
  BACKSTAGE_SECTIONS.forEach(([name, label]) => {
    const btn = taskButton('backstage-seg', label, () => { if (name !== active) h.onSection(name); });
    btn.setAttribute('aria-pressed', name === active ? 'true' : 'false');
    group.appendChild(btn);
  });
  container.textContent = '';
  container.appendChild(group);
}

const SKILL_TIER_NAMES = new Map([
  ['image', 'built in'],
  ['seeded', 'knowledge base, shipped with the app'],
  ['kb', 'knowledge base'],
  ['retired', 'retired'],
]);
const SKILL_TIER_NOTES = new Map([
  ['image', 'Ships with the app. The agent cannot rewrite it; what it learns goes in an overlay file.'],
  ['seeded', 'Seeded into the knowledge base by the app. The agent may rewrite it and may not retire it.'],
  ['kb', 'Made in this knowledge base, by a person or by the agent. The agent may rewrite or retire it.'],
  ['retired', 'Moved out of skills/ by the agent, so no turn is offered it. Its files are kept under retired-skills/.'],
]);
// Chosen from this table by the state, never built from it.
const SKILL_STATE_CLASS = new Map([
  ['live', 'skill-state is-live'],
  ['undone', 'skill-state is-quiet'],
  ['rolled_back', 'skill-state is-quiet'],
  ['undo', 'skill-state is-quiet'],
  ['legacy', 'skill-state is-quiet'],
]);
const SKILL_MAX_BODY_CHARS = 20000;

function skillTierName(tier) {
  return SKILL_TIER_NAMES.get(tier) || kbFmt(tier) || 'unknown';
}

function skillCount(value) {
  return Number.isInteger(value) && value > 0 ? value : 0;
}

// "Read by 12 turns: 1 reverted, 2 flagged. Last read 3d ago." `usage` is the
// row GET /api/skills joined on, or null when no recorded turn read the skill.
function skillUsageText(usage, ledger, now) {
  if (ledger !== 'ready') return 'Turn records are not available here, so its use is unknown.';
  if (!usage || typeof usage !== 'object') return 'No recorded turn has read this.';
  const turns = skillCount(usage.turns);
  if (!turns) return 'No recorded turn has read this.';
  const went = [
    [skillCount(usage.reverted), 'reverted'],
    [skillCount(usage.flagged), 'flagged'],
    [skillCount(usage.errored), 'errored'],
    [skillCount(usage.max_turns), 'ran out of steps'],
  ].filter(([n]) => n).map(([n, word]) => n + ' ' + word);
  let text = 'Read by ' + turns + (turns === 1 ? ' turn' : ' turns');
  text += went.length ? ': ' + went.join(', ') + '.' : ', none reverted or flagged.';
  if (typeof usage.last_used === 'number' && Number.isFinite(usage.last_used)) {
    const age = taskAge(new Date(usage.last_used * 1000).toISOString(), now);
    if (age) text += ' Last read ' + age + '.';
  } else {
    text += ' Only reflections have read it.';
  }
  return text;
}

function skillHeader(title, h, back, backLabel) {
  const bar = kbEl('div', 'tasks-bar');
  if (back) bar.appendChild(taskButton('text-btn tasks-back', backLabel || 'All skills', back, h.icon && h.icon('arrow_back')));
  bar.appendChild(kbEl('h1', 'tasks-title', title));
  const close = taskButton('icon-btn tasks-close', '', h.onClose, h.icon && h.icon('close'));
  close.title = 'Close skills';
  close.setAttribute('aria-label', 'Close skills');
  bar.appendChild(close);
  return bar;
}

function skillRow(skill, ledger, h, now) {
  const row = kbEl('button', 'task-row skill-row');
  row.type = 'button';
  const main = kbEl('span', 'task-main');
  const top = kbEl('span', 'skill-row-top');
  top.appendChild(kbEl('span', 'task-row-title', kbFmt(skill.name) || '(unnamed)'));
  top.appendChild(kbEl('span', 'kbview-tag', skillTierName(skill.tier)));
  main.appendChild(top);
  const description = kbFmt(skill.description);
  if (description) main.appendChild(kbEl('span', 'skill-description', description));
  main.appendChild(kbEl('span', 'task-meta', skillUsageText(skill.usage, ledger, now)));
  row.appendChild(main);
  const name = skill.name;
  if (typeof name === 'string' && name) row.addEventListener('click', () => h.onOpen(name));
  else row.disabled = true;
  return row;
}

// What a row's state says in words. `row.state` is the server's.
function skillStateText(row) {
  switch (row.state) {
    case 'live': return row.unlogged ? 'in effect (recovered from its undo record)' : 'in effect';
    case 'undone': return 'undone' + (kbFmt(row.undone_by) ? ' by ' + kbFmt(row.undone_by) : '');
    case 'rolled_back': return 'rolled back by Revert';
    case 'undo': return 'an undo';
    case 'legacy': return 'from the old evolution.md';
    default: return kbFmt(row.state) || 'unknown';
  }
}

function skillLogRow(row, h, opts) {
  const item = kbEl('li', 'skill-log-item');
  const main = kbEl('div', 'skill-log-main');
  const summary = kbFmt(row.summary) || '(no summary)';
  let title = summary;
  if (row.kind === 'undo') title = (kbFmt(row.by) || 'Someone') + ' undid: ' + summary;
  main.appendChild(kbEl('div', 'skill-log-title', title));

  const meta = kbEl('div', 'task-meta');
  meta.appendChild(kbEl('span', SKILL_STATE_CLASS.get(row.state) || 'skill-state', skillStateText(row)));
  // An imported entry has no date of its own: its timestamp is the import's.
  const when = row.kind === 'legacy' ? '' : taskDate(row.at);
  if (when) meta.appendChild(kbEl('span', '', when));
  if (kbFmt(row.trigger)) meta.appendChild(kbEl('span', '', 'triggered by: ' + kbFmt(row.trigger)));
  if (row.kind === 'legacy' && row.rolled_back_at) meta.appendChild(kbEl('span', '', 'rolled back by Revert'));
  main.appendChild(meta);

  const name = row.skill;
  if (!opts.oneSkill && typeof name === 'string' && name) {
    const open = taskButton('text-btn skill-log-open', kbFmt(name), () => h.onOpen(name));
    open.title = 'Open this skill';
    main.appendChild(open);
  }

  if (typeof row.body === 'string' && row.body.trim()) {
    const details = kbEl('details', 'skill-log-body');
    details.appendChild(kbEl('summary', '', 'Show the entry'));
    const cut = row.body.length > SKILL_MAX_BODY_CHARS;
    details.appendChild(kbEl('pre', '', cut ? row.body.slice(0, SKILL_MAX_BODY_CHARS) : row.body));
    if (cut) details.appendChild(kbEl('p', 'kbview-blank', 'Cut at ' + SKILL_MAX_BODY_CHARS + ' characters.'));
    main.appendChild(details);
  }
  item.appendChild(main);

  const changeId = row.change_id;
  if (row.undoable === true && row.kind === 'change' && typeof changeId === 'string' && changeId) {
    const error = kbEl('div', 'skill-undo-error');
    error.setAttribute('role', 'alert');
    const btn = taskButton('text-btn skill-undo', 'Undo', async () => {
      btn.disabled = true;
      btn.textContent = 'Undoing…';
      error.textContent = '';
      let result = null;
      try { result = await h.onUndo(changeId); } catch { result = null; }
      if (result && result.ok) return; // app.js redraws the view
      btn.disabled = false;
      btn.textContent = 'Undo';
      // The server's own reason, e.g. that the skill has changed since.
      error.textContent = (result && typeof result.message === 'string' && result.message.slice(0, 400)) || 'Undo failed.';
    });
    btn.title = 'Put this skill back as it was before this change. Nothing else is rolled back.';
    item.appendChild(btn);
    main.appendChild(error);
  }
  return item;
}

// The history under a heading. `data.log === null` is "could not be read",
// drawn as that and never as an empty history.
function skillHistory(data, h, opts) {
  const section = kbEl('section', 'skill-history');
  section.appendChild(kbEl('h2', '', opts.oneSkill ? 'Changes to this skill' : 'History'));
  if (!Array.isArray(data.log)) {
    const box = kbEl('div', 'kbview-warning');
    box.appendChild(kbEl('strong', '', 'The history of changes could not be read.'));
    box.appendChild(kbEl('span', '', kbFmt(data.log_error) || 'Unknown error.'));
    section.appendChild(box);
    if (h.onRetry) section.appendChild(taskButton('filled-btn', 'Try again', h.onRetry));
    return section;
  }
  const rows = data.log;
  // Entries from the old evolution.md that name no single skill are on no
  // skill's page. A count that is missing or unreadable is "there may be
  // some", never "there are none".
  const older = opts.oneSkill ? skillOlderNote(data.log_unattributed) : '';
  if (!rows.length) {
    section.appendChild(kbEl(
      'p', 'kbview-empty',
      opts.oneSkill
        ? (older ? 'No change is recorded under this skill\'s name.' : 'The agent has not changed this skill.')
        : 'The agent has not changed any skill yet.',
    ));
    if (older) section.appendChild(kbEl('p', 'tasks-sub', older));
    return section;
  }
  const total = Number.isInteger(data.log_total) ? data.log_total : rows.length;
  section.appendChild(kbEl(
    'p', 'tasks-sub',
    total > rows.length
      ? 'Showing the newest ' + rows.length + ' of ' + total + ' entries.'
      : rows.length + (rows.length === 1 ? ' entry' : ' entries') + ', newest first.',
  ));
  const list = kbEl('ul', 'skill-log');
  rows.forEach((row) => {
    if (row && typeof row === 'object') list.appendChild(skillLogRow(row, h, opts));
  });
  section.appendChild(list);
  if (older) section.appendChild(kbEl('p', 'tasks-sub', older));
  return section;
}

// What a skill's own page says about old entries it cannot show. '' when the
// server counted and found none.
function skillOlderNote(count) {
  if (count === 0) return '';
  const full = 'the full history on the Skills page';
  if (Number.isInteger(count) && count > 0) {
    return count === 1
      ? '1 older entry from the old evolution.md names no single skill. It is in ' + full + ', and may be about this one.'
      : count + ' older entries from the old evolution.md name no single skill. They are in ' + full + ', and some may be about this one.';
  }
  return 'Older entries that name no single skill are only in ' + full + '; whether there are any could not be checked.';
}

// --- a skill's files ------------------------------------------------------

// Words for a file's kind and tier, chosen from these tables and never built
// from the value.
const SKILL_FILE_KINDS = new Map([
  ['instructions', 'instructions'],
  ['lessons', 'lessons'],
  ['reference', 'reference'],
  ['other', 'file'],
]);
const SKILL_FILE_TIERS = new Map([
  ['image', 'built in, read-only'],
  ['kb', 'knowledge base'],
  ['retired', 'retired copy'],
]);
const SKILL_BUILT_IN_NOTE = 'Built in. These instructions ship with the app and are read-only here: '
  + 'they change only by a change to the app\'s repository and a deploy.';
const SKILL_LESSONS_NOTE = 'The part of this skill that evolves. It is a file in the knowledge base: '
  + 'your edits, ordinary turns and the agent\'s reflections all land here, and the history below lists the agent\'s.';

// The key a file's body is handed in under. Tier and file together, since a
// name can hold the same file in the image and in the knowledge base.
function skillDocKey(tier, file) {
  return String(tier) + '\n' + String(file);
}

function skillFileEntries(data) {
  return Array.isArray(data.files) ? data.files.filter((f) => f && typeof f === 'object' && typeof f.file === 'string') : null;
}

// Edit is offered for a knowledge-base file the server calls editable, and
// for nothing else: never the image, whatever the entry claims.
function skillFileEditable(entry) {
  return !!entry && entry.editable === true && entry.tier !== 'image'
    && typeof entry.kb_path === 'string' && !!entry.kb_path;
}

function skillEditButton(entry, h) {
  const btn = taskButton('text-btn skill-edit', 'Edit', () => h.onEdit(entry));
  btn.title = 'Edit this file by hand';
  return btn;
}

// One file's body, or why there is none. `doc` is {content} or {error}; a
// body that could not be read says so and is never drawn as an empty file.
function skillDocBody(entry, doc, h, ctx) {
  const body = kbEl('div', 'skill-doc');
  if (!doc || typeof doc.content !== 'string') {
    const box = kbEl('div', 'kbview-warning');
    box.appendChild(kbEl('strong', '', 'This file could not be read.'));
    box.appendChild(kbEl('span', '', kbFmt(doc && doc.error) || 'Unknown error.'));
    body.appendChild(box);
    return body;
  }
  if (!doc.content.trim()) {
    body.appendChild(kbEl('p', 'kbview-blank', 'This file is empty.'));
    return body;
  }
  if (typeof h.renderMarkdown === 'function') h.renderMarkdown(body, doc.content, ctx);
  else body.appendChild(kbEl('pre', '', doc.content));
  return body;
}

// A titled part of a skill's page showing one file in full.
function skillInlineSection(title, entry, note, docs, h, name) {
  const section = kbEl('section', 'skill-part');
  const bar = kbEl('div', 'skill-part-bar');
  bar.appendChild(kbEl('h2', '', title));
  if (skillFileEditable(entry)) bar.appendChild(skillEditButton(entry, h));
  section.appendChild(bar);
  if (note) section.appendChild(kbEl('p', 'tasks-sub skill-part-note', note));
  const doc = docs instanceof Map ? docs.get(skillDocKey(entry.tier, entry.file)) : null;
  section.appendChild(skillDocBody(entry, doc, h, { skill: name, file: entry }));
  return section;
}

function skillFileRow(entry, h) {
  const row = kbEl('button', 'task-row skill-file-row');
  row.type = 'button';
  const main = kbEl('span', 'task-main');
  const top = kbEl('span', 'skill-row-top');
  top.appendChild(kbEl('span', 'task-row-title', kbFmt(entry.file) || '(unnamed)'));
  top.appendChild(kbEl('span', 'kbview-tag', SKILL_FILE_KINDS.get(entry.kind) || 'file'));
  top.appendChild(kbEl('span', 'kbview-tag', SKILL_FILE_TIERS.get(entry.tier) || kbFmt(entry.tier) || 'unknown'));
  main.appendChild(top);
  row.appendChild(main);
  row.addEventListener('click', () => h.onOpenFile(entry));
  return row;
}

// Instructions in full, a built-in skill's lessons in full under them, then
// every other file as a row. `data.files === null` is "could not be listed".
function skillFilesParts(data, skill, name, docs, h) {
  const parts = [];
  const files = skillFileEntries(data);
  if (!files) {
    const box = kbEl('div', 'kbview-warning');
    box.appendChild(kbEl('strong', '', 'This skill\'s files could not be listed.'));
    box.appendChild(kbEl('span', '', kbFmt(data.files_error) || 'Unknown error.'));
    parts.push(box);
    return parts;
  }
  const builtIn = !!skill && skill.tier === 'image';
  const instructions = files.find((f) => f.inline === 'instructions');
  if (instructions) {
    parts.push(skillInlineSection(
      'Instructions', instructions, instructions.tier === 'image' ? SKILL_BUILT_IN_NOTE : '', docs, h, name));
  } else if (skill) {
    const none = kbEl('section', 'skill-part');
    none.appendChild(kbEl('h2', '', 'Instructions'));
    none.appendChild(kbEl('p', 'kbview-blank', 'No SKILL.md is listed for this skill.'));
    parts.push(none);
  }
  const lessons = files.find((f) => f.inline === 'lessons');
  if (lessons) {
    parts.push(skillInlineSection('What it has learned', lessons, SKILL_LESSONS_NOTE, docs, h, name));
  } else if (builtIn) {
    const none = kbEl('section', 'skill-part');
    none.appendChild(kbEl('h2', '', 'What it has learned'));
    none.appendChild(kbEl('p', 'kbview-blank', 'No lessons file is listed in the knowledge base for this skill yet.'));
    parts.push(none);
  }
  const others = files.filter((f) => f !== instructions && f !== lessons);
  const section = kbEl('section', 'skill-files');
  section.appendChild(kbEl('h2', '', 'Files'));
  if (others.length) {
    const list = kbEl('ul', 'tasks-list');
    others.forEach((entry) => {
      const item = kbEl('li', 'tasks-item');
      item.appendChild(skillFileRow(entry, h));
      list.appendChild(item);
    });
    section.appendChild(list);
  } else {
    section.appendChild(kbEl('p', 'kbview-blank', 'This skill has no other files.'));
  }
  parts.push(section);
  return parts;
}

// What lies under skills/ and retired-skills/ and belongs to no skill, on
// the list page: with the skills' own pages, every file the tree no longer
// shows. null is "could not be listed", said as that.
function skillLooseFiles(data, h) {
  if (!Array.isArray(data.loose_files)) {
    const box = kbEl('div', 'kbview-warning');
    box.appendChild(kbEl('strong', '', 'Files outside any skill could not be listed.'));
    box.appendChild(kbEl('span', '', kbFmt(data.files_error) || 'Unknown error.'));
    return box;
  }
  const loose = data.loose_files.filter((f) => f && typeof f === 'object' && typeof f.path === 'string' && f.path);
  if (!loose.length) return null;
  const section = kbEl('section', 'skill-files');
  section.appendChild(kbEl('h2', '', 'Other files'));
  section.appendChild(kbEl('p', 'tasks-sub', 'Files under skills/ and retired-skills/ that belong to no skill.'));
  const list = kbEl('ul', 'tasks-list');
  loose.forEach((entry) => {
    const item = kbEl('li', 'tasks-item');
    const row = kbEl('button', 'task-row skill-file-row');
    row.type = 'button';
    const main = kbEl('span', 'task-main');
    main.appendChild(kbEl('span', 'task-row-title', kbFmt(entry.path)));
    row.appendChild(main);
    const path = entry.path;
    row.addEventListener('click', () => h.onOpenLoose(path));
    item.appendChild(row);
    list.appendChild(item);
  });
  section.appendChild(list);
  return section;
}

// One file, on its own page, with a way back. `entry` is the file as the
// server listed it ({file, kind, tier, kb_path, editable}); `opts` is
// {skill: its skill's name or null for a loose file, title, listed: false
// when the server's list does not hold it}. `doc` is {content} or {error}.
function renderSkillFile(entry, doc, container, h, opts) {
  const o = opts || {};
  const root = kbEl('div', 'tasks skills');
  const skill = typeof o.skill === 'string' && o.skill ? o.skill : null;
  root.appendChild(skillHeader(
    kbFmt(o.title) || kbFmt(entry.file) || '(unnamed)', h,
    skill ? h.onBackToSkill : h.onBack,
    skill ? 'Back to ' + (kbFmt(skill).slice(0, 60) || 'the skill') : 'All skills',
  ));
  const bar = kbEl('div', 'skill-part-bar');
  const tags = kbEl('span', 'skill-row-top');
  if (skill) tags.appendChild(kbEl('span', 'kbview-tag', SKILL_FILE_KINDS.get(entry.kind) || 'file'));
  tags.appendChild(kbEl('span', 'kbview-tag', SKILL_FILE_TIERS.get(entry.tier) || kbFmt(entry.tier) || 'unknown'));
  bar.appendChild(tags);
  if (skillFileEditable(entry)) bar.appendChild(skillEditButton(entry, h));
  root.appendChild(bar);
  if (entry.tier === 'image') root.appendChild(kbEl('p', 'tasks-sub skill-part-note', SKILL_BUILT_IN_NOTE));
  if (o.listed === false) {
    root.appendChild(kbEl('div', 'kbview-warning', 'This file is not in the list of this skill\'s files.'));
  }
  root.appendChild(skillDocBody(entry, doc, h, { skill, file: entry }));
  container.textContent = '';
  container.appendChild(root);
}

// Every skill, then the whole history. `data` is the GET /api/skills
// response; `h` is {onOpen(name), onClose(), onUndo(changeId), onRetry(),
// onOpenFile(entry), onOpenLoose(path), onEdit(entry), onBackToSkill(),
// renderMarkdown(node, raw, ctx), icon(name), now}.
function renderSkillsView(data, container, h) {
  const now = h.now || Date.now();
  const root = kbEl('div', 'tasks skills');
  root.appendChild(skillHeader('Skills', h, null));
  root.appendChild(kbEl(
    'p', 'tasks-sub',
    'What the agent knows how to do, and every change it has made to that. '
    + 'Undo puts one skill back as it was; nothing else is rolled back.',
  ));

  const skills = Array.isArray(data.skills) ? data.skills.filter((s) => s && typeof s === 'object') : [];
  if (skills.length) {
    const list = kbEl('ul', 'tasks-list');
    skills.forEach((skill) => {
      const item = kbEl('li', 'tasks-item');
      item.appendChild(skillRow(skill, data.ledger, h, now));
      list.appendChild(item);
    });
    root.appendChild(list);
  } else {
    root.appendChild(kbEl('p', 'kbview-empty', 'No skill is listed.'));
  }

  const loose = skillLooseFiles(data, h);
  if (loose) root.appendChild(loose);

  root.appendChild(skillHistory(data, h, { oneSkill: false }));
  container.textContent = '';
  container.appendChild(root);
}

// One skill: what it is, its instructions and files, and its own history.
// `data` is GET /api/skills?skill=<name>; `name` is the skill asked for,
// which may be one no longer listed. `docs` is a Map from `skillDocKey` to
// {content} or {error} for the files shown in full.
function renderSkillDetail(data, name, container, h, docs) {
  const now = h.now || Date.now();
  const skills = Array.isArray(data.skills) ? data.skills : [];
  const skill = skills.find((s) => s && typeof s === 'object' && s.name === name) || null;
  const root = kbEl('div', 'tasks skills');
  root.appendChild(skillHeader(kbFmt(name) || '(unnamed)', h, h.onBack));

  if (skill) {
    const fields = kbEl('dl', 'kbview-fields');
    const field = (label, value) => {
      if (!value) return;
      fields.appendChild(kbEl('dt', 'kbview-field-label', label));
      fields.appendChild(kbEl('dd', 'kbview-field-value', value));
    };
    field('Where it lives', skillTierName(skill.tier));
    field('', SKILL_TIER_NOTES.get(skill.tier) || '');
    field('Description', typeof skill.description === 'string' ? skill.description.slice(0, 1500) : '');
    field('Use', skillUsageText(skill.usage, data.ledger, now));
    const card = kbEl('div', 'kbview-chips task-fields');
    card.appendChild(fields);
    root.appendChild(card);
  } else {
    root.appendChild(kbEl(
      'div', 'kbview-warning',
      'No skill by this name is offered to the agent now. Anything recorded about it is below.',
    ));
  }

  skillFilesParts(data, skill, name, docs, h).forEach((part) => root.appendChild(part));

  root.appendChild(skillHistory(data, h, { oneSkill: true }));
  container.textContent = '';
  container.appendChild(root);
}

// The whole request failed, said as that.
function renderSkillsError(container, message, h) {
  const root = kbEl('div', 'tasks skills');
  root.appendChild(skillHeader('Skills', h, null));
  const box = kbEl('div', 'kbview-warning');
  box.appendChild(kbEl('strong', '', 'The skills could not be read.'));
  box.appendChild(kbEl('span', '', kbFmt(message) || 'Unknown error.'));
  root.appendChild(box);
  if (h.onRetry) root.appendChild(taskButton('filled-btn', 'Try again', h.onRetry));
  container.textContent = '';
  container.appendChild(root);
}
