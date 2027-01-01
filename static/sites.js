// The Sites view: public sites the household has made, in the centre pane.
// See docs/decisions/0032.
//
// PURE, the way tables.js is and for the same reason: no pytest tier executes
// the served JavaScript, so the only test this code gets is a browser check
// that calls these functions directly with hostile input and asserts on the
// DOM. Nothing here fetches, reads a global or touches history; app.js owns
// all of that and passes callbacks in `h`.
//
// Everything a site is made of was written by the agent: its title, its
// statements' names and SQL, its notes. So: DOM nodes and `textContent` only;
// no class or id derived from a value; no value becomes an href. A site's
// address opens through a button that calls back into app.js, and the page
// the agent designed is never drawn here at all: the preview is a frame onto
// another origin, which app.js makes from an address the server minted.
//
// Loaded after view.js (for kbEl/kbClean) and tables.js (for tableButton,
// tableHeader, tableWhen, tableChecks), and before app.js.

const SITE_STATE = new Map([
  ['published', 'Published'],
  ['draft', 'Draft, not published'],
  ['unpublished', 'Unpublished'],
]);

function siteAudience(audience, emails) {
  if (audience === 'emails') {
    const n = Array.isArray(emails) ? emails.length : Number(emails) || 0;
    return 'Only ' + n + (n === 1 ? ' named person' : ' named people') + ', signed in with Google';
  }
  return 'Anyone who has the link and signs in with Google';
}

function siteVersions(site) {
  if (site.latest === null || site.latest === undefined) return 'No page yet';
  if (site.published_version === null || site.published_version === undefined) {
    return 'Draft is version ' + site.latest;
  }
  if (site.state !== 'published') return 'Draft is version ' + site.latest;
  if (site.latest === site.published_version) return 'Visitors see version ' + site.published_version;
  return 'Visitors see version ' + site.published_version + '; the draft is version ' + site.latest;
}

// The address as text with Copy and Open beside it. Never an <a href>.
function siteAddress(site, h) {
  const row = kbEl('div', 'site-address');
  row.appendChild(kbEl('code', 'site-address-text', site.address));
  const copied = kbEl('span', 'verdict');
  row.appendChild(tableButton('text-btn', 'Copy', () => h.onCopy(site.address, copied)));
  if (site.state === 'published') {
    row.appendChild(tableButton('text-btn', 'Open', () => h.onOpenAddress(site.address),
      h.icon && h.icon('open_in_new')));
  }
  row.appendChild(copied);
  return row;
}

function renderSitesError(container, message, h) {
  container.replaceChildren(tableHeader('Sites', h));
  container.appendChild(kbEl('p', 'verdict', message || 'The sites could not be loaded.'));
  if (h.onRetry) container.appendChild(tableButton('text-btn', 'Try again', h.onRetry));
}

function renderSitesList(data, container, h) {
  container.replaceChildren(tableHeader('Sites', h));
  container.appendChild(kbEl('p', 'verdict',
    'Pages people outside the household can open with a link. The agent designs one; a person publishes it.'));
  const sites = Array.isArray(data.sites) ? data.sites : [];
  if (!sites.length) {
    container.appendChild(kbEl('p', 'empty',
      'No sites yet. Ask in chat, for example: "make a page the neighbours can use to borrow our tools".'));
    return;
  }
  const ul = kbEl('ul', 'site-list');
  sites.forEach((site) => {
    const li = kbEl('li', 'site-item');
    const open = tableButton('site-item-open', '', () => h.onOpenSite(site.name));
    open.appendChild(kbEl('span', 'site-item-title', site.title || site.name));
    open.appendChild(kbEl('span', site.state === 'published' ? 'site-state is-live' : 'site-state',
      SITE_STATE.get(site.state) || 'Draft'));
    li.appendChild(open);
    li.appendChild(kbEl('div', 'site-item-meta', siteVersions(site)));
    li.appendChild(siteAddress(site, h));
    ul.appendChild(li);
  });
  container.appendChild(ul);
}

// One statement: what the DATABASE said it touches, in words, then the SQL
// itself. The name comes last and muted: the agent chose it.
function siteStatement(statement) {
  const li = kbEl('li', 'site-statement');
  const head = kbEl('div', 'site-statement-head');
  head.appendChild(kbEl('span', 'site-statement-does', statement.does || ''));
  head.appendChild(kbEl('span', 'site-statement-name',
    (statement.kind === 'write' ? 'changes data' : 'reads') + ' · called "' + kbClean(statement.name) + '"'));
  li.appendChild(head);
  if (statement.kind === 'write' && !statement.visitor) {
    li.appendChild(kbEl('div', 'site-statement-warn',
      'Not limited to the visitor\'s own rows: anyone who can use the site can run this on any row it matches.'));
  }
  const params = statement.params && typeof statement.params === 'object'
    ? Object.keys(statement.params) : [];
  if (params.length) {
    li.appendChild(kbEl('div', 'site-statement-meta',
      'The page supplies: ' + params.map((p) => kbClean(p)).join(', ')));
  }
  const pre = kbEl('pre', 'site-sql');
  pre.textContent = String(statement.sql || '');
  li.appendChild(pre);
  return li;
}

function siteStatements(statements, empty) {
  const list = Array.isArray(statements) ? statements : [];
  if (!list.length) return kbEl('p', 'verdict', empty);
  const ul = kbEl('ul', 'site-statements');
  list.forEach((s) => ul.appendChild(siteStatement(s)));
  return ul;
}

// A request to publish, as a person decides it. Drawn from what the SERVER
// holds for that request, fetched when it is shown: `review` is that answer.
// `h.onDecide(review, 'publish' | 'reject', buttons, note)` does the call.
function siteReview(review, h) {
  const box = kbEl('section', 'site-review');
  box.appendChild(kbEl('h2', '', 'Publish this site?'));
  if (review.decision) {
    const said = new Map([
      ['published', 'This was published.'],
      ['rejected', 'This was turned down. Nothing was published.'],
      ['superseded', 'The draft has changed since this was asked, so it no longer applies.'],
    ]);
    box.appendChild(kbEl('p', 'verdict', said.get(review.decision) || 'This has been decided.'));
    return box;
  }
  const facts = kbEl('dl', 'site-facts');
  const fact = (label, value) => {
    facts.appendChild(kbEl('dt', '', label));
    facts.appendChild(kbEl('dd', '', value));
  };
  fact('What', 'Version ' + review.version + ' of ' + kbClean(review.title || review.site)
    + (review.first_time ? '. It has not been public before.' : ', in place of what visitors see now.'));
  fact('Address', review.address || '');
  fact('Who can use it', siteAudience(review.audience, review.emails));
  box.appendChild(facts);
  if (review.audience === 'emails' && Array.isArray(review.emails)) {
    const who = kbEl('ul', 'site-emails');
    review.emails.slice(0, 200).forEach((email) => who.appendChild(kbEl('li', '', email)));
    box.appendChild(who);
  }

  if (review.restructure) {
    const change = kbEl('div', 'site-restructure');
    change.appendChild(kbEl('h3', '', 'It also changes your tables'));
    change.appendChild(kbEl('p', '', review.restructure_summary || ''));
    const pre = kbEl('pre', 'site-sql');
    pre.textContent = String(review.restructure);
    change.appendChild(pre);
    change.appendChild(kbEl('p', 'verdict',
      'This runs when you publish, and can be undone from the Tables view like any table change.'));
    box.appendChild(change);
  }

  box.appendChild(kbEl('h3', '', 'Everything a visitor\'s page will be able to do'));
  box.appendChild(kbEl('p', 'verdict',
    'This list is the site\'s whole access to your tables. The first line of each is what the database says it touches.'));
  box.appendChild(siteStatements(review.statements, 'Nothing: the page can read and change no data.'));

  const found = Array.isArray(review.findings) ? review.findings : [];
  box.appendChild(kbEl('h3', '', 'What the checks found'));
  if (!found.length) box.appendChild(kbEl('p', 'verdict', 'Nothing.'));
  else {
    const ul = kbEl('ul', 'site-findings');
    found.forEach((f) => {
      const li = kbEl('li', f.severity === 'problem' ? 'site-finding is-problem' : 'site-finding');
      li.appendChild(kbEl('span', 'site-finding-kind', f.severity === 'problem' ? 'Problem' : f.severity === 'warning' ? 'Warning' : 'Note'));
      li.appendChild(kbEl('span', '', f.detail || ''));
      ul.appendChild(li);
    });
    box.appendChild(ul);
  }

  const bar = kbEl('div', 'site-review-actions');
  const note = kbEl('span', 'verdict');
  const buttons = [];
  const yes = tableButton('filled-btn', 'Publish', () => h.onDecide(review, 'publish', buttons, note));
  const no = tableButton('text-btn', 'Not now', () => h.onDecide(review, 'reject', buttons, note));
  buttons.push(yes, no);
  bar.appendChild(yes);
  bar.appendChild(no);
  bar.appendChild(note);
  box.appendChild(bar);
  return box;
}

// Asking to publish from the page itself: who may use it, then the same
// review the agent's request shows. `h.onPropose(audience, emails, button, note)`.
function sitePublishForm(data, h) {
  const form = kbEl('form', 'site-publish-form');
  form.appendChild(kbEl('h2', '', data.site.state === 'published' ? 'Publish the new draft' : 'Publish'));
  const choice = (value, label, checked) => {
    const wrap = kbEl('label', 'site-choice');
    const input = kbEl('input');
    input.type = 'radio';
    input.name = 'audience';
    input.value = value;
    input.checked = checked;
    wrap.appendChild(input);
    wrap.appendChild(document.createTextNode(' ' + label));
    form.appendChild(wrap);
    return input;
  };
  const named = data.site.audience === 'emails';
  choice('link', 'Anyone who has the link and signs in with Google', !named);
  const some = choice('emails', 'Only these people (one email address per line)', named);
  const box = kbEl('textarea', 'site-emails-input');
  box.rows = 3;
  box.setAttribute('aria-label', 'Email addresses, one per line');
  box.value = (Array.isArray(data.site.allowed_emails) ? data.site.allowed_emails : []).join('\n');
  form.appendChild(box);
  const note = kbEl('span', 'verdict');
  const go = kbEl('button', 'filled-btn', 'Review and publish');
  go.type = 'submit';
  form.appendChild(go);
  form.appendChild(note);
  form.addEventListener('submit', (e) => {
    e.preventDefault();
    const emails = box.value.split(/[\s,;]+/).filter(Boolean);
    h.onPropose(some.checked ? 'emails' : 'link', some.checked ? emails : [], go, note);
  });
  return form;
}

function siteActivity(activity) {
  const section = kbEl('section', 'site-activity');
  section.appendChild(kbEl('h2', '', 'Who has opened it'));
  if (!activity) {
    section.appendChild(kbEl('p', 'verdict', 'Who has opened it could not be read just now.'));
    return section;
  }
  const people = Array.isArray(activity.people) ? activity.people : [];
  if (!people.length) {
    section.appendChild(kbEl('p', 'verdict', 'Nobody yet.'));
    return section;
  }
  const wrap = kbEl('div', 'table-scroll');
  const table = kbEl('table', 'hh-table');
  const head = kbEl('tr');
  ['Who', 'Opened', 'Changes made', 'First', 'Last'].forEach((t) => head.appendChild(kbEl('th', '', t)));
  const thead = kbEl('thead');
  thead.appendChild(head);
  table.appendChild(thead);
  const body = kbEl('tbody');
  people.forEach((p) => {
    const tr = kbEl('tr');
    const who = kbEl('td');
    who.appendChild(kbEl('div', '', p.name || '(no name)'));
    who.appendChild(kbEl('div', 'table-change-meta', p.email || ''));
    tr.appendChild(who);
    tr.appendChild(kbEl('td', 'is-number', String(p.opens || 0)));
    tr.appendChild(kbEl('td', 'is-number', String(p.writes || 0)));
    tr.appendChild(kbEl('td', '', tableWhen(p.first_at)));
    tr.appendChild(kbEl('td', '', tableWhen(p.last_at)));
    body.appendChild(tr);
  });
  table.appendChild(body);
  wrap.appendChild(table);
  section.appendChild(wrap);
  return section;
}

function siteHistory(data, h) {
  const section = kbEl('section', 'site-history');
  section.appendChild(kbEl('h2', '', 'Versions'));
  const versions = Array.isArray(data.versions) ? data.versions : [];
  if (!versions.length) {
    section.appendChild(kbEl('p', 'verdict', 'None yet.'));
    return section;
  }
  const ul = kbEl('ul', 'table-change-list');
  versions.forEach((v, i) => {
    const li = kbEl('li', 'table-change');
    const head = kbEl('div', 'table-change-head');
    let label = 'Version ' + v.n;
    if (v.n === data.site.published_version && data.site.state === 'published') label += ' (what visitors see)';
    else if (i === 0) label += ' (the draft)';
    head.appendChild(kbEl('span', 'table-change-summary', label));
    head.appendChild(kbEl('span', 'table-change-meta', tableWhen(v.created_at)));
    li.appendChild(head);
    if (v.note) li.appendChild(kbEl('div', 'table-change-line', v.note));
    if (i > 0) {
      const note = kbEl('span', 'verdict');
      const btn = tableButton('text-btn', 'Make this the draft again', () => h.onRestore(v.n, btn, note));
      li.appendChild(btn);
      li.appendChild(note);
    }
    ul.appendChild(li);
  });
  section.appendChild(ul);
  return section;
}

// A site's page. Returns `{ previewSlot, reviewSlot }`: app.js puts the frame
// and the pending request's review into them, since both need a fetch.
function renderSiteView(data, container, h) {
  const site = data.site || {};
  container.replaceChildren(tableHeader(site.title || site.name || 'Site', h, h.onBack, 'Sites'));

  const status = kbEl('div', 'site-status');
  status.appendChild(kbEl('span', site.state === 'published' ? 'site-state is-live' : 'site-state',
    SITE_STATE.get(site.state) || 'Draft'));
  status.appendChild(kbEl('span', 'site-item-meta', siteVersions(site)));
  if (site.state === 'published') {
    status.appendChild(kbEl('span', 'site-item-meta', siteAudience(site.audience, site.allowed_emails)));
  }
  container.appendChild(status);
  container.appendChild(siteAddress(site, h));

  const reviewSlot = kbEl('div', 'site-review-slot');
  container.appendChild(reviewSlot);

  const preview = kbEl('section', 'site-preview');
  const bar = kbEl('div', 'site-preview-bar');
  bar.appendChild(kbEl('h2', '', 'Preview of the draft'));
  const previewSlot = kbEl('div', 'site-preview-slot');
  if (data.draft && data.draft.has_page) {
    bar.appendChild(tableButton('text-btn', 'Phone', () => previewSlot.classList.toggle('is-phone')));
    bar.appendChild(tableButton('text-btn', 'Reload', h.onReloadPreview, h.icon && h.icon('refresh')));
    bar.appendChild(tableButton('text-btn', 'New tab', h.onOpenPreview, h.icon && h.icon('open_in_new')));
    preview.appendChild(bar);
    preview.appendChild(kbEl('p', 'verdict',
      'Only you can see this. It shows real rows, and nothing you do in it is saved.'));
    preview.appendChild(previewSlot);
  } else {
    preview.appendChild(bar);
    preview.appendChild(kbEl('p', 'verdict', 'No page yet. Ask in chat for one.'));
  }
  container.appendChild(preview);

  const actions = kbEl('section', 'site-actions');
  const canAsk = data.draft && data.draft.has_page && !data.pending
    && (data.ahead || site.state !== 'published');
  if (canAsk) actions.appendChild(sitePublishForm(data, h));
  if (site.state === 'published') {
    const note = kbEl('span', 'verdict');
    const btn = tableButton('text-btn site-unpublish', 'Unpublish', () => {
      if (btn.dataset.armed !== '1') {
        btn.dataset.armed = '1';
        btn.textContent = 'Unpublish: take it down now';
        note.textContent = 'The address will stop working for everyone. Click again to confirm.';
        return;
      }
      h.onUnpublish(btn, note);
    });
    actions.appendChild(btn);
    actions.appendChild(note);
  }
  container.appendChild(actions);

  const access = kbEl('details', 'site-access');
  const draftStatements = data.draft ? data.draft.statements : [];
  access.appendChild(kbEl('summary', '',
    'What the draft can read and change (' + (Array.isArray(draftStatements) ? draftStatements.length : 0) + ')'));
  access.appendChild(siteStatements(draftStatements, 'Nothing: the page can read and change no data.'));
  container.appendChild(access);
  if (Array.isArray(data.published_statements) && data.ahead) {
    const live = kbEl('details', 'site-access');
    live.appendChild(kbEl('summary', '',
      'What visitors\' pages can read and change now (' + data.published_statements.length + ')'));
    live.appendChild(siteStatements(data.published_statements, 'Nothing.'));
    container.appendChild(live);
  }

  container.appendChild(tableChecks(data.checks));
  container.appendChild(siteActivity(data.activity));
  container.appendChild(siteHistory(data, h));
  return { previewSlot, reviewSlot };
}

function renderSiteGone(container, message, h) {
  container.replaceChildren(tableHeader('Sites', h, h.onBack, 'Sites'));
  container.appendChild(kbEl('p', 'empty', message));
}

function renderSitesNav(sites, container, h) {
  container.replaceChildren();
  container.appendChild(tableButton('tree-group-label table-nav-title', 'Sites', () => h.onOpenSite(null)));
  (Array.isArray(sites) ? sites : []).forEach((site) => {
    const a = tableButton('table-nav-row', '', () => h.onOpenSite(site.name), h.icon && h.icon('public'));
    a.appendChild(kbEl('span', 'label', site.title || site.name));
    a.title = kbClean(site.title || site.name);
    if (h.isActive && h.isActive(site.name)) a.classList.add('active');
    container.appendChild(a);
  });
}

// The card a request to publish leaves in chat. It decides nothing: the
// button opens the site's page, where the SQL is. `d` is the event; nothing
// in it is trusted for what would be published.
function buildSiteCard(d, h) {
  const card = kbEl('div', 'edit-card site-card');
  card.appendChild(kbEl('div', 'edit-head', 'Publish "' + kbClean(d.title || d.site) + '"?'));
  const n = Number(d.statements) || 0;
  card.appendChild(kbEl('div', 'table-change-line',
    'Version ' + d.version + ' · ' + n + (n === 1 ? ' statement' : ' statements') + ' · '
    + siteAudience(d.audience, d.emails)));
  if (d.restructure) card.appendChild(kbEl('div', 'table-change-line', 'Also changes tables: ' + d.restructure));
  const found = Array.isArray(d.findings) ? d.findings : [];
  if (found.length) {
    card.appendChild(kbEl('div', 'table-change-line',
      'The checks found ' + found.length + (found.length === 1 ? ' thing' : ' things') + ' to look at.'));
  }
  const status = kbEl('div', 'verdict site-card-status', 'Nothing is public until someone publishes it.');
  const open = tableButton('filled-btn', 'Review and publish', () => h.onOpenSite(d.site));
  card.appendChild(open);
  card.appendChild(status);
  return { card, status, open };
}
