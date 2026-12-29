// The folder-icon picker: a dialog with a search box and a grid of every icon
// in the vendored Material Symbols set (the icons amendment in
// docs/decisions/0018).
//
// PURE in the way tasks.js and skills.js are, and for the same reason: no
// pytest tier runs the served JavaScript, so a browser check drives this
// directly. Nothing here fetches or knows a route. app.js passes:
//
//   title        what the dialog is for, already bounded text
//   current      the folder's icon name now, or null
//   loadSet()    resolves to a Map of icon name -> SVG path data
//   draw(d)      builds one icon's <svg> from path data (createElementNS)
//   onChoose(n)  n is a name from the set, or null to clear; resolves to
//                {ok: true} or {ok: false, message}
//
// The set has about 3,900 icons, so the grid is virtualised: only the rows on
// screen (and two either side) exist as nodes, positioned by index inside a
// spacer as tall as the whole list. Focus stays on the grid, which is a
// listbox; the active option is named by `aria-activedescendant`, and every
// option carries its position in the full list, so a screen reader hears
// "42 of 3,949" although 40 nodes exist.
//
// A name is drawn as text and compared; it is never markup, a class or an id.
// An option's id is built from its index, which is a number this file counted.

const ICON_CELL_MIN = 92;   // px: the narrowest a cell may be
const ICON_ROW_HEIGHT = 84; // px: icon, two lines of name, padding
const ICON_OVERSCAN = 2;    // rows drawn beyond each edge of the viewport

// Which names a query matches, best first. Every word must appear in the
// name; a space and an underscore are the same thing, since a name is written
// `folder_open` and read "folder open". A name that starts with the first
// word comes before one that merely contains it. `names` is already sorted.
function iconPickerMatches(names, query) {
  const terms = String(query || '').toLowerCase().split(/[\s_]+/).filter(Boolean);
  if (!terms.length) return names.slice();
  const hits = names.filter((name) => terms.every((t) => name.includes(t)));
  const first = terms[0];
  const leading = hits.filter((name) => name.startsWith(first));
  return leading.concat(hits.filter((name) => !name.startsWith(first)));
}

function iconPickerLabel(name) {
  return name.replace(/_/g, ' ');
}

// One picker per page: the dialog's own nodes are in index.html, and this
// holds what the open one is showing. `open()` is the only door.
const iconPicker = (() => {
  let dialog = null;
  let parts = null;
  let opts = null;
  let set = null;       // Map name -> path data, once loaded
  let names = [];       // every name, sorted
  let matches = [];     // the names the grid is showing
  let active = 0;       // index into `matches`
  let cols = 1;
  let cellWidth = ICON_CELL_MIN;
  let saving = false;
  let frame = 0;
  let token = 0;        // moves on every open, so a late load paints nothing

  function wire() {
    if (parts) return true;
    dialog = document.getElementById('icon-picker');
    if (!dialog || typeof dialog.showModal !== 'function') return false;
    parts = {
      title: document.getElementById('icon-picker-title'),
      input: document.getElementById('icon-picker-input'),
      status: document.getElementById('icon-picker-status'),
      grid: document.getElementById('icon-picker-grid'),
      rows: document.getElementById('icon-picker-rows'),
      clear: document.getElementById('icon-picker-clear'),
      cancel: document.getElementById('icon-picker-cancel'),
      close: document.getElementById('icon-picker-close'),
    };
    parts.input.addEventListener('input', () => { filter(); });
    parts.input.addEventListener('keydown', (e) => {
      if (e.key === 'ArrowDown' || e.key === 'Enter') {
        e.preventDefault();
        if (matches.length) parts.grid.focus();
      }
    });
    parts.grid.addEventListener('keydown', onGridKey);
    parts.grid.addEventListener('scroll', schedule);
    parts.clear.addEventListener('click', () => choose(null));
    parts.cancel.addEventListener('click', () => dialog.close());
    parts.close.addEventListener('click', () => dialog.close());
    // A click on the scrim: the dialog element itself is the only target
    // outside its own padding box.
    dialog.addEventListener('click', (e) => { if (e.target === dialog) dialog.close(); });
    dialog.addEventListener('close', () => {
      token += 1;
      opts = null;
      matches = [];
      parts.rows.replaceChildren();
    });
    if (typeof ResizeObserver === 'function') {
      new ResizeObserver(() => { if (dialog.open) { layout(); draw(); } }).observe(parts.grid);
    }
    return true;
  }

  function say(text, retry) {
    parts.status.textContent = text;
    if (retry) {
      const again = document.createElement('button');
      again.type = 'button';
      again.className = 'text-btn';
      again.textContent = 'Try again';
      again.addEventListener('click', load);
      parts.status.appendChild(again);
    }
  }

  function count(n) {
    return n.toLocaleString() + (n === 1 ? ' icon' : ' icons');
  }

  function load() {
    const mine = token;
    say('Loading icons…');
    parts.grid.setAttribute('aria-busy', 'true');
    Promise.resolve().then(() => opts.loadSet()).then((loaded) => {
      if (mine !== token) return;
      set = loaded;
      names = [...set.keys()].sort();
      parts.grid.removeAttribute('aria-busy');
      filter(true);
    }).catch(() => {
      if (mine !== token) return;
      parts.grid.removeAttribute('aria-busy');
      // Said, with a way to ask again: a grid that stayed empty would read
      // as "there are no icons".
      say('The icons could not be loaded. ', true);
    });
  }

  // `fresh` is the first paint of an open picker: it starts on the folder's
  // current icon, so the grid opens where the choice already is.
  function filter(fresh) {
    if (!set) return;
    const query = parts.input.value;
    matches = iconPickerMatches(names, query);
    const at = fresh && opts.current ? matches.indexOf(opts.current) : -1;
    active = at === -1 ? 0 : at;
    if (!matches.length) say('No icon is called that.');
    else if (query.trim()) say(count(matches.length) + ' of ' + names.length.toLocaleString());
    else say(count(names.length));
    layout();
    parts.grid.scrollTop = 0;
    reveal();
    draw();
  }

  function layout() {
    const width = parts.grid.clientWidth;
    cols = Math.max(1, Math.floor(width / ICON_CELL_MIN));
    cellWidth = width / cols;
    parts.rows.style.height = (Math.ceil(matches.length / cols) * ICON_ROW_HEIGHT) + 'px';
  }

  function schedule() {
    if (frame) return;
    frame = requestAnimationFrame(() => { frame = 0; draw(); });
  }

  function option(index) {
    const name = matches[index];
    const node = document.createElement('div');
    node.className = index === active ? 'icon-option active' : 'icon-option';
    node.id = 'icon-option-' + index;
    node.setAttribute('role', 'option');
    node.setAttribute('aria-selected', name === opts.current ? 'true' : 'false');
    node.setAttribute('aria-setsize', String(matches.length));
    node.setAttribute('aria-posinset', String(index + 1));
    node.style.width = cellWidth + 'px';
    node.style.height = ICON_ROW_HEIGHT + 'px';
    node.style.transform = 'translate(' + ((index % cols) * cellWidth) + 'px, '
      + (Math.floor(index / cols) * ICON_ROW_HEIGHT) + 'px)';
    node.appendChild(opts.draw(set.get(name)));
    const label = document.createElement('span');
    label.className = 'icon-option-name';
    label.textContent = iconPickerLabel(name);
    node.appendChild(label);
    node.addEventListener('click', () => choose(name));
    return node;
  }

  function draw() {
    if (!opts || !set) return;
    const grid = parts.grid;
    const firstRow = Math.max(0, Math.floor(grid.scrollTop / ICON_ROW_HEIGHT) - ICON_OVERSCAN);
    const lastRow = Math.ceil((grid.scrollTop + grid.clientHeight) / ICON_ROW_HEIGHT) + ICON_OVERSCAN;
    const from = firstRow * cols;
    const to = Math.min(matches.length, lastRow * cols);
    const nodes = [];
    for (let i = from; i < to; i++) nodes.push(option(i));
    parts.rows.replaceChildren(...nodes);
    if (matches.length) grid.setAttribute('aria-activedescendant', 'icon-option-' + active);
    else grid.removeAttribute('aria-activedescendant');
  }

  // Scroll just far enough that the active option's row is on screen.
  function reveal() {
    const grid = parts.grid;
    const top = Math.floor(active / cols) * ICON_ROW_HEIGHT;
    if (top < grid.scrollTop) grid.scrollTop = top;
    else if (top + ICON_ROW_HEIGHT > grid.scrollTop + grid.clientHeight) {
      grid.scrollTop = top + ICON_ROW_HEIGHT - grid.clientHeight;
    }
  }

  function onGridKey(e) {
    if (!matches.length) return;
    const page = Math.max(1, Math.floor(parts.grid.clientHeight / ICON_ROW_HEIGHT)) * cols;
    const moves = new Map([
      ['ArrowRight', active + 1], ['ArrowLeft', active - 1],
      ['ArrowDown', active + cols], ['ArrowUp', active - cols],
      ['PageDown', active + page], ['PageUp', active - page],
      ['Home', 0], ['End', matches.length - 1],
    ]);
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      choose(matches[active]);
      return;
    }
    if (!moves.has(e.key)) return;
    e.preventDefault();
    // Up from the first row goes back to the search box, the way it came.
    if (e.key === 'ArrowUp' && active < cols) { parts.input.focus(); return; }
    active = Math.min(matches.length - 1, Math.max(0, moves.get(e.key)));
    reveal();
    draw();
  }

  async function choose(name) {
    if (saving || !opts) return;
    const mine = token;
    saving = true;
    dialog.classList.add('saving');
    say('Saving…');
    let result;
    try {
      result = await opts.onChoose(name);
    } catch {
      result = { ok: false, message: 'Could not reach the server.' };
    }
    saving = false;
    dialog.classList.remove('saving');
    if (mine !== token) return;
    if (result && result.ok) { dialog.close(); return; }
    say((result && result.message) || 'The icon could not be saved.');
  }

  function open(options) {
    if (!wire()) return false;
    if (dialog.open) dialog.close();
    opts = options;
    set = null;
    saving = false;
    parts.title.textContent = options.title;
    parts.input.value = '';
    parts.clear.disabled = !options.current;
    parts.rows.replaceChildren();
    parts.rows.style.height = '0px';
    dialog.showModal();
    parts.input.focus();
    load();
    return true;
  }

  return { open };
})();
