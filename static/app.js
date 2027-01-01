// Three panes, one page: the KB tree (left), a renderer (centre), chat
// (right). State lives on the server: a turn is submitted, then streamed. A
// dropped connection replays from Last-Event-ID rather than losing the turn,
// so closing a laptop mid-answer costs nothing - and a full reload resumes by
// asking for the same turn id again, which replays its whole history because
// a fresh EventSource carries no Last-Event-ID of its own.

// --- elements ----------------------------------------------------------

const layout = document.getElementById('layout');
const navFileList = document.getElementById('file-list');
const content = document.getElementById('content');
const chatLog = document.getElementById('log');
const form = document.getElementById('form');
const input = document.getElementById('input');
const send = document.getElementById('send');
const hint = document.getElementById('hint');
const planToggle = document.getElementById('plan-toggle');
const previews = document.getElementById('previews');
const viewerContextBox = document.getElementById('viewer-context');
const filepicker = document.getElementById('filepicker');
const conversationPicker = document.getElementById('conversation-picker');
const newChatBtn = document.getElementById('new-chat');
const stopBtn = document.getElementById('stop');
const kbSearchInput = document.getElementById('kb-search-input');
const kbSearchResults = document.getElementById('kb-search-results');
const navPane = document.getElementById('nav');
const mainPane = document.querySelector('main');
const chatPane = document.getElementById('chat');
const paneTabs = document.querySelectorAll('.pane-tabs button');

let pendingImages = []; // [{dataUrl, mediaType, base64}]
let pendingFiles = [];  // [{name, size, base64}]

// Mirrors MAX_UPLOAD_BYTES in app/config.py. The server is the authority and
// answers 413; this only exists so the user learns before a 10 MB upload.
const MAX_FILE_BYTES = 10 * 1024 * 1024;

// Mirrors _MAX_SELECTION_CHARS in app/main.py. The server is the authority
// and truncates independently; this just avoids shipping bytes for nothing.
const MAX_SELECTION_CHARS = 4000;

// The conversation is the unit now, not the turn - see docs/decisions/0017.
// One EventSource per conversation, opened once and left open: a reload
// replays the whole thing from seq 0 (Postgres/the in-process tail), not just
// whatever turn happened to be running. `myEmail` labels which bubbles are
// "you" in a household-shared conversation where more than one person's
// messages can appear in the same log.
let myEmail = null;
let activeConversationId = null;
let es = null;
let turnUI = null; // the in-progress (or most recently finished) turn's UI state

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

// --- icons ---------------------------------------------------------------
//
// Material Symbols (Rounded, weight 400; Apache 2.0), as path data rather than
// the icon font: the font is megabytes and this page uses fifteen glyphs.
// Built with createElementNS, never innerHTML, and always aria-hidden - the
// button around an icon carries the label. Static markup in index.html asks
// for one with `data-icon`, hydrated once below, so a path lives in one place.
const ICONS = {
  arrow_back: 'M313-450l224 224q9 9 9 21t-9 21q-9 9-21 9t-21-9L217-462q-9-9-9-18t9-18l278-278q9-9 21-9t21 9q9 9 9 21t-9 21L313-510h447q13 0 21.5 8.5T790-480q0 13-8.5 21.5T760-450H313Z',
  arrow_upward: 'M450-686 223-459q-9 9-21 9t-21-9q-9-9-9-21t9-21l278-278q5-5 10-7t11-2q6 0 11 2t10 7l278 278q9 9 9 21t-9 21q-9 9-21 9t-21-9L510-686v496q0 13-8.5 21.5T480-160q-13 0-21.5-8.5T450-190v-496Z',
  article: 'M180-120q-24 0-42-18t-18-42v-600q0-24 18-42t42-18h600q24 0 42 18t18 42v600q0 24-18 42t-42 18H180Zm0-60h600v-600H180v600Zm0-600v600-600Zm127 501h215q12.75 0 21.38-8.68 8.62-8.67 8.62-21.5 0-12.82-8.62-21.32-8.63-8.5-21.38-8.5H307q-12.75 0-21.37 8.68-8.63 8.67-8.63 21.5 0 12.82 8.63 21.32 8.62 8.5 21.37 8.5Zm0-171h346q12.75 0 21.38-8.68 8.62-8.67 8.62-21.5 0-12.82-8.62-21.32-8.63-8.5-21.38-8.5H307q-12.75 0-21.37 8.68-8.63 8.67-8.63 21.5 0 12.82 8.63 21.32 8.62 8.5 21.37 8.5Zm0-171h346q12.75 0 21.38-8.68 8.62-8.67 8.62-21.5 0-12.82-8.62-21.32-8.63-8.5-21.38-8.5H307q-12.75 0-21.37 8.68-8.63 8.67-8.63 21.5 0 12.82 8.63 21.32 8.62 8.5 21.37 8.5Z',
  attach_file: 'M728-326q0 103-72.18 174.5-72.17 71.5-175 71.5Q378-80 305.5-151.5T233-326v-380q0-72.5 51.5-123.25T408-880q72 0 123.5 50.75T583-706v360q0 42-30 72t-72.5 30q-42.5 0-72.5-29.67-30-29.68-30-72.33v-340q0-12.75 8.68-21.38 8.67-8.62 21.5-8.62 12.82 0 21.32 8.62 8.5 8.63 8.5 21.38v340q0 17 12.5 29.5t30.64 12.5q18.14 0 30-12.5T523-346v-360q0-48-33.5-81t-81.71-33q-48.21 0-81.5 33.06T293-706v380q0 78 54.97 132T481-140q77.92 0 132.46-54Q668-248 668-326v-360q0-12.75 8.68-21.38 8.67-8.62 21.5-8.62 12.82 0 21.32 8.62 8.5 8.63 8.5 21.38v360Z',
  auto_stories: 'M467-172.5q-6-1.5-11-5.5-44-29-93.57-45.5Q312.87-240 260-240q-42 0-82.5 11T100-198q-21 11-40.5-1T40-234v-482q0-11 5.5-21T62-752q46-24 96-36t102-12q58 0 113.5 15T480-740v506q51-33 107-49.5T700-300q36 0 78.5 7t81.5 29v-505q9.89 3.75 19.44 7.87Q889-757 898-752q10 6 16 15.68 6 9.67 6 20.32v482q0 23-19.5 35t-40.5 1q-37-20-77.5-31T700-240q-52.87 0-102.43 16.5Q548-207 504-178q-5 4-11 5.5t-13 1.5q-7 0-13-1.5ZM565-349q-8 6-16.5 2.5T540-360v-314q0-2.86 1-5.36 1-2.5 3-4.64l230-230q7-7 16.5-3.46T800-904v344q0 3-1.43 5.8T795-549L565-349Zm-145 85v-439q-34-19-79-28t-81-9q-47 0-87.5 10T100-704.47V-264q35-17 75.5-26.5t85-9.5q44.5 0 84.5 9.5t75 26.5Zm0 0v-439 439Z',
  bookmark: 'm480-240-196 84q-30 13-57-4.76-27-17.75-27-50.24v-574q0-24 18-42t42-18h440q24 0 42 18t18 42v574q0 32.49-27 50.24Q706-143 676-156l-196-84Zm0-64 220 93v-574H260v574l220-93Zm0-481H260h440-220Z',
  checklist: 'M560-680h240q17 0 28.5 11.5T840-640q0 17-11.5 28.5T800-600H560q-17 0-28.5-11.5T520-640q0-17 11.5-28.5T560-680Zm0 320h240q17 0 28.5 11.5T840-320q0 17-11.5 28.5T800-280H560q-17 0-28.5-11.5T520-320q0-17 11.5-28.5T560-360ZM241-560l-86-85q-12-12-12-28t12-28q12-12 28-12t28 12l29 29 113-113q12-12 28-12t28 12q12 12 12 28t-12 28L297-560q-12 12-28 12t-28-12Zm0 320-86-85q-12-12-12-28t12-28q12-12 28-12t28 12l29 29 113-113q12-12 28-12t28 12q12 12 12 28t-12 28L297-240q-12 12-28 12t-28-12Z',
  chat: 'M240-240 131-131q-14 14-32.5 6.34Q80-132.31 80-152v-668q0-24 18-42t42-18h680q24 0 42 18t18 42v520q0 24-18 42t-42 18H240Zm-26-60h606v-520H140v600l74-80Zm-74 0v-520 520Zm130-99h253q12.75 0 21.38-8.68 8.62-8.67 8.62-21.5 0-12.82-8.62-21.32-8.63-8.5-21.38-8.5H270q-12.75 0-21.37 8.68-8.63 8.67-8.63 21.5 0 12.82 8.63 21.32 8.62 8.5 21.37 8.5Zm0-130h420q12.75 0 21.38-8.68 8.62-8.67 8.62-21.5 0-12.82-8.62-21.32-8.63-8.5-21.38-8.5H270q-12.75 0-21.37 8.68-8.63 8.67-8.63 21.5 0 12.82 8.63 21.32 8.62 8.5 21.37 8.5Zm0-130h420q12.75 0 21.38-8.68 8.62-8.67 8.62-21.5 0-12.82-8.62-21.32-8.63-8.5-21.38-8.5H270q-12.75 0-21.37 8.68-8.63 8.67-8.63 21.5 0 12.82 8.63 21.32 8.62 8.5 21.37 8.5Z',
  close: 'M480-438 270-228q-9 9-21 9t-21-9q-9-9-9-21t9-21l210-210-210-210q-9-9-9-21t9-21q9-9 21-9t21 9l210 210 210-210q9-9 21-9t21 9q9 9 9 21t-9 21L522-480l210 210q9 9 9 21t-9 21q-9 9-21 9t-21-9L480-438Z',
  description: 'M349-250h262q12.75 0 21.38-8.68 8.62-8.67 8.62-21.5 0-12.82-8.62-21.32-8.63-8.5-21.38-8.5H349q-12.75 0-21.37 8.68-8.63 8.67-8.63 21.5 0 12.82 8.63 21.32 8.62 8.5 21.37 8.5Zm0-170h262q12.75 0 21.38-8.68 8.62-8.67 8.62-21.5 0-12.82-8.62-21.32-8.63-8.5-21.38-8.5H349q-12.75 0-21.37 8.68-8.63 8.67-8.63 21.5 0 12.82 8.63 21.32 8.62 8.5 21.37 8.5ZM220-80q-24 0-42-18t-18-42v-680q0-24 18-42t42-18h336q12.44 0 23.72 5T599-862l183 183q8 8 13 19.28 5 11.28 5 23.72v496q0 24-18 42t-42 18H220Zm331-584v-156H220v680h520v-494H581q-12.75 0-21.37-8.63Q551-651.25 551-664ZM220-820v186-186 680-680Z',
  edit_square: 'M180-120q-24 0-42-18t-18-42v-600q0-24 18-42t42-18h333q15 0 22.5 9.32t7.5 20.5q0 11.18-7.68 20.68-7.69 9.5-22.32 9.5H180v600h600v-336q0-15 9.32-22.5t20.5-7.5q11.18 0 20.68 7.5T840-516v336q0 24-18 42t-42 18H180Zm300-360Zm-120 90v-115q0-12.44 5-23.72T378-548l364-364q9-9 20-13t22-4q11 0 22.32 4.5Q817.63-920 827-911l83 84q8.61 8.96 13.3 19.78 4.7 10.83 4.7 22.02 0 11.2-4.5 22.7T910-742L548-378q-8 8-19.28 13-11.28 5-23.72 5H390q-12.75 0-21.37-8.63Q360-377.25 360-390Zm508-395-84-84 84 84ZM420-420h85l253-253-43-42-43-42-252 251v86Zm295-295-43-42 43 42 43 42-43-42Z',
  folder: 'M140-160q-24 0-42-18.5T80-220v-520q0-23 18-41.5t42-18.5h256q12.44 0 23.72 5t19.37 13.09L481-740h339q23 0 41.5 18.5T880-680v460q0 23-18.5 41.5T820-160H140Zm0-60h680v-460H456l-60-60H140v520Zm0 0v-520 520Z',
  image: 'M180-120q-24 0-42-18t-18-42v-600q0-24 18-42t42-18h600q24 0 42 18t18 42v600q0 24-18 42t-42 18H180Zm0-60h600v-600H180v600Zm0 0v-600 600Zm86-97h429q8.5 0 12.75-8t-.75-16L590-457q-5-6-12-6t-12 6L446-302l-81-111q-5-6-12-6t-12 6l-86 112q-6 8-1.75 16t12.75 8Z',
  public: 'M324-111.5Q251-143 197-197t-85.5-127Q80-397 80-480t31.5-156Q143-709 197-763t127-85.5Q397-880 480-880t156 31.5Q709-817 763-763t85.5 127Q880-563 880-480t-31.5 156Q817-251 763-197t-127 85.5Q563-80 480-80t-156-31.5ZM437-141v-82q-35 0-59-26t-24-61v-44L149-559q-5 20-7 39.5t-2 39.5q0 130 84.5 227T437-141Zm294-108q44-48 66.5-107.5T820-480q0-106-58-192.5T607-799v18q0 35-24 61t-59 26h-87v87q0 17-13.5 28T393-568h-83v88h258q17 0 28 13t11 30v127h43q29 0 51 17t30 44Z',
  open_in_new: 'M180-120q-24 0-42-18t-18-42v-600q0-24 18-42t42-18h249q12.75 0 21.38 8.68 8.62 8.67 8.62 21.5 0 12.82-8.62 21.32-8.63 8.5-21.38 8.5H180v600h600v-249q0-12.75 8.68-21.38 8.67-8.62 21.5-8.62 12.82 0 21.32 8.62 8.5 8.63 8.5 21.38v249q0 24-18 42t-42 18H180Zm600-617L403-360q-9 9-21 8.5t-21-9.5q-9-9-9-21t9-21l377-377H549q-12.75 0-21.37-8.68-8.63-8.67-8.63-21.5 0-12.82 8.63-21.32 8.62-8.5 21.37-8.5h261q12.75 0 21.38 8.62Q840-822.75 840-810v261q0 12.75-8.68 21.37-8.67 8.63-21.5 8.63-12.82 0-21.32-8.63-8.5-8.62-8.5-21.37v-188Z',
  refresh: 'M480-160q-133 0-226.5-93.5T160-480q0-133 93.5-226.5T480-800q85 0 149 34.5T740-671v-99q0-13 8.5-21.5T770-800q13 0 21.5 8.5T800-770v194q0 13-8.5 21.5T770-546H576q-13 0-21.5-8.5T546-576q0-13 8.5-21.5T576-606h138q-38-60-97-97t-137-37q-109 0-184.5 75.5T220-480q0 109 75.5 184.5T480-220q75 0 140-39.5T717-366q5-11 16.5-16.5t22.5-.5q12 5 16 16.5t-1 23.5q-39 84-117.5 133.5T480-160Z',
  search: 'M378-329q-108.16 0-183.08-75Q120-479 120-585t75-181q75-75 181.5-75t181 75Q632-691 632-584.85 632-542 618-502q-14 40-42 75l242 240q9 8.56 9 21.78T818-143q-9 9-22.22 9-13.22 0-21.78-9L533-384q-30 26-69.96 40.5Q423.08-329 378-329Zm-1-60q81.25 0 138.13-57.5Q572-504 572-585t-56.87-138.5Q458.25-781 377-781q-82.08 0-139.54 57.5Q180-666 180-585t57.46 138.5Q294.92-389 377-389Z',
  smart_toy: 'M147-376q-45 0-76-31.21T40-483q0-44.58 31.21-75.79Q102.42-590 147-590v-123q0-24 18-42t42-18h166q0-45 31-76t76-31q45 0 76 31.21T587-773h166q24 0 42 18t18 42v123q45 0 76 31.21T920-483q0 44.58-31.21 75.79Q857.58-376 813-376v196q0 24-18 42t-42 18H207q-24 0-42-18t-18-42v-196Zm224.5-111.74q11.5-11.73 11.5-28.5 0-16.76-11.74-28.26-11.73-11.5-28.5-11.5-16.76 0-28.26 11.74-11.5 11.73-11.5 28.5 0 16.76 11.74 28.26 11.73 11.5 28.5 11.5 16.76 0 28.26-11.74Zm274 0q11.5-11.73 11.5-28.5 0-16.76-11.74-28.26-11.73-11.5-28.5-11.5-16.76 0-28.26 11.74-11.5 11.73-11.5 28.5 0 16.76 11.74 28.26 11.73 11.5 28.5 11.5 16.76 0 28.26-11.74ZM342-285h276q12.75 0 21.38-8.68 8.62-8.67 8.62-21.5 0-12.82-8.62-21.32-8.63-8.5-21.38-8.5H342q-12.75 0-21.37 8.68-8.63 8.67-8.63 21.5 0 12.82 8.63 21.32 8.62 8.5 21.37 8.5ZM207-180h546v-533H207v533Zm273-267Z',
  stop: 'M240-300v-360q0-24.75 17.63-42.38Q275.25-720 300-720h360q24.75 0 42.38 17.62Q720-684.75 720-660v360q0 24.75-17.62 42.37Q684.75-240 660-240H300q-24.75 0-42.37-17.63Q240-275.25 240-300Zm60 0h360v-360H300v360Zm180-180Z',
  table: 'M180-120q-24 0-42-18t-18-42v-600q0-24 18-42t42-18h600q24 0 42 18t18 42v600q0 24-18 42t-42 18H180Zm270-250H180v190h270v-190Zm60 0v190h270v-190H510Zm-60-60v-190H180v190h270Zm60 0h270v-190H510v190ZM180-680h600v-100H180v100Z',
};
const SVG_NS = 'http://www.w3.org/2000/svg';

function iconFromPath(d) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('viewBox', '0 -960 960 960');
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('focusable', 'false');
  svg.classList.add('icon');
  const path = document.createElementNS(SVG_NS, 'path');
  path.setAttribute('d', typeof d === 'string' ? d : '');
  svg.appendChild(path);
  return svg;
}

function icon(name) {
  return iconFromPath(ICONS[name]);
}

// --- folder icons (the icons amendment in docs/decisions/0018) -------------
//
// A folder may carry an icon: `view.icon` in its VIEW.md, a NAME in the
// vendored Material Symbols set. The name is only ever a key into that set -
// looked up in a Map, and if it is not there the plain folder is drawn. No
// name becomes markup, a class, an id or a URL, and the path data drawn comes
// from the set's own file, which ships in the image, never from the wiki.
//
// The set is one 2.8 MB file (about 800 KB on the wire), so it is not part of
// the page and not in the service worker's cache: it is fetched the first
// time a folder with an icon is drawn or the picker is opened, by a
// `?v=<hash>` URL the server answers `immutable`, and the browser keeps it.
// Until it arrives, and if it never does, every folder is the plain folder.
const ICON_SET_URL = document.body.dataset.iconSet || '';
let iconSet = null;        // Map: icon name -> path data, once loaded
let iconSetLoading = null; // the fetch in flight, shared by everyone waiting
let dirIcons = new Map();  // folder path -> icon name, as the server gave it
// Every folder-icon button on screen, so one can be redrawn when its folder's
// icon changes or the set arrives. Kept here rather than found by a selector:
// a selector would have to be built from a path.
let folderIconSlots = [];

function loadIconSet() {
  if (iconSet) return Promise.resolve(iconSet);
  if (!iconSetLoading) {
    iconSetLoading = (async () => {
      if (!ICON_SET_URL) throw new Error('no icon set');
      // The default cache mode, unlike every /api call here: this is the one
      // response the browser is meant to keep.
      const res = await fetch(ICON_SET_URL);
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const data = await res.json();
      const loaded = new Map();
      Object.entries((data && data.icons) || {}).forEach(([name, d]) => {
        if (typeof d === 'string') loaded.set(name, d);
      });
      if (!loaded.size) throw new Error('empty icon set');
      iconSet = loaded;
      // Whoever asked - a folder being drawn, or the picker after a first
      // failure - every folder on screen can now show its icon.
      repaintFolderIcons();
      return loaded;
    })();
    // A failure is not remembered: the next folder drawn, or the picker's
    // "Try again", asks afresh.
    iconSetLoading.catch(() => { iconSetLoading = null; });
  }
  return iconSetLoading;
}

function folderIconSvg(path) {
  const name = dirIcons.get(path);
  const d = iconSet && typeof name === 'string' ? iconSet.get(name) : undefined;
  return typeof d === 'string' ? iconFromPath(d) : icon('folder');
}

function repaintFolderIcons() {
  folderIconSlots = folderIconSlots.filter((slot) => slot.btn.isConnected);
  folderIconSlots.forEach((slot) => slot.btn.replaceChildren(folderIconSvg(slot.path)));
}

// Fetch the set if some folder needs it (it redraws them). Quiet on failure: the
// folders stay plain, and the picker is where a failure is said.
function wantIconSet() {
  if (iconSet || !dirIcons.size) return;
  loadIconSet().catch(() => {});
}

// The icon of one folder, as a button that opens the picker. `scope` is
// 'tree' or 'page', so a rebuilt tree can drop its own buttons.
function folderIconButton(path, name, scope) {
  const btn = el('button', 'folder-icon');
  btn.type = 'button';
  btn.title = 'Change icon';
  btn.setAttribute('aria-label', 'Change the icon of ' + (kbFmt(name) || 'this folder'));
  btn.setAttribute('aria-haspopup', 'dialog');
  btn.appendChild(folderIconSvg(path));
  btn.addEventListener('click', (e) => {
    e.preventDefault();
    e.stopPropagation();
    openFolderIconPicker(path, name);
  });
  folderIconSlots.push({ path, btn, scope });
  return btn;
}

async function saveFolderIcon(path, name) {
  let res = null;
  try {
    res = await fetch('/api/kb/icon', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path, icon: name }),
    });
  } catch { /* reported below */ }
  if (!res) return { ok: false, message: 'Could not reach the server.' };
  if (!res.ok) return { ok: false, message: await responseDetail(res, 'HTTP ' + res.status) };
  if (name) dirIcons.set(path, name);
  else dirIcons.delete(path);
  repaintFolderIcons();
  return { ok: true };
}

function openFolderIconPicker(path, name) {
  iconPicker.open({
    title: 'Icon for ' + (kbFmt(name) || 'this folder'),
    current: dirIcons.get(path) || null,
    loadSet: loadIconSet,
    draw: iconFromPath,
    onChoose: (chosen) => saveFolderIcon(path, chosen),
  });
}

document.querySelectorAll('[data-icon]').forEach((slot) => slot.appendChild(icon(slot.dataset.icon)));

// An icon-only remove button, for chips and thumbnails.
function closeButton(label) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.title = label;
  btn.setAttribute('aria-label', label);
  btn.appendChild(icon('close'));
  return btn;
}

function humanSize(bytes) {
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1024 * 1024) return Math.round(bytes / 1024) + ' KB';
  return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
}

// --- resizable panes ----------------------------------------------------

const TREE_MIN = 160, TREE_MAX = 480, TREE_DEFAULT = 240;
const CHAT_MIN = 320, CHAT_MAX = 720, CHAT_DEFAULT = 420;

function loadWidth(key, fallback, min, max) {
  const raw = Number(localStorage.getItem(key));
  return Number.isFinite(raw) && raw >= min && raw <= max ? raw : fallback;
}

let treeWidth = loadWidth('memory-agent:tree-width', TREE_DEFAULT, TREE_MIN, TREE_MAX);
let chatWidth = loadWidth('memory-agent:chat-width', CHAT_DEFAULT, CHAT_MIN, CHAT_MAX);

function applyPaneWidths() {
  layout.style.setProperty('--tree-w', treeWidth + 'px');
  layout.style.setProperty('--chat-w', chatWidth + 'px');
}
applyPaneWidths();

const gutterTree = document.getElementById('gutter-tree');
const gutterChat = document.getElementById('gutter-chat');

// --- collapsing a sidebar into its own gutter (desktop only - the mobile
// carousel below replaces this with the tab strip, and CSS keeps a pane
// that was left collapsed on desktop visible once the breakpoint hides the
// gutters). A collapsed pane's gutter stays on screen as a thin drawer
// handle rather than disappearing with it, which is what makes it
// discoverable again without a separate header button. -------------------

function loadFlag(key) { return localStorage.getItem(key) === '1'; }

let hideTree = loadFlag('memory-agent:hide-tree');
let hideChat = loadFlag('memory-agent:hide-chat');

function applyPaneToggles() {
  layout.classList.toggle('no-tree', hideTree);
  layout.classList.toggle('no-chat', hideChat);
  gutterTree.classList.toggle('collapsed', hideTree);
  gutterTree.setAttribute('aria-expanded', String(!hideTree));
  gutterTree.title = hideTree ? 'Show the wiki pane' : 'Hide the wiki pane';
  gutterChat.classList.toggle('collapsed', hideChat);
  gutterChat.setAttribute('aria-expanded', String(!hideChat));
  gutterChat.title = hideChat ? 'Show chat' : 'Hide chat';
}
applyPaneToggles();

function toggleTree() {
  hideTree = !hideTree;
  localStorage.setItem('memory-agent:hide-tree', hideTree ? '1' : '0');
  applyPaneToggles();
}
function toggleChat() {
  hideChat = !hideChat;
  localStorage.setItem('memory-agent:hide-chat', hideChat ? '1' : '0');
  applyPaneToggles();
}

// `side: 'right'` is the chat gutter: chat sits to the RIGHT of it, so
// dragging right must shrink it rather than grow it, which is the opposite
// sign from the tree gutter's own drag. The same handle now also collapses
// its pane - a plain click (no meaningful pointer movement) toggles it,
// while an actual drag still resizes exactly as before; a keyboard user gets
// the same toggle via Enter/Space, since a <div role="separator"> has no
// built-in activation the way the header button it replaced did.
const CLICK_SLOP = 4;
function makeResizable(gutter, get, set, min, max, storageKey, side, toggleCollapse) {
  gutter.addEventListener('pointerdown', (e) => {
    gutter.setPointerCapture(e.pointerId);
    gutter.classList.add('dragging');
    const startX = e.clientX;
    const startWidth = get();
    let moved = false;

    function onMove(ev) {
      const raw = ev.clientX - startX;
      if (Math.abs(raw) > CLICK_SLOP) moved = true;
      const delta = side === 'right' ? -raw : raw;
      set(Math.min(max, Math.max(min, startWidth + delta)));
      applyPaneWidths();
    }
    function onUp() {
      gutter.classList.remove('dragging');
      gutter.removeEventListener('pointermove', onMove);
      gutter.removeEventListener('pointerup', onUp);
      if (moved) localStorage.setItem(storageKey, String(get()));
      else toggleCollapse();
    }
    gutter.addEventListener('pointermove', onMove);
    gutter.addEventListener('pointerup', onUp);
  });
  gutter.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    e.preventDefault();
    toggleCollapse();
  });
}

makeResizable(
  gutterTree,
  () => treeWidth, (v) => { treeWidth = v; },
  TREE_MIN, TREE_MAX, 'memory-agent:tree-width',
  undefined, toggleTree,
);
makeResizable(
  gutterChat,
  () => chatWidth, (v) => { chatWidth = v; },
  CHAT_MIN, CHAT_MAX, 'memory-agent:chat-width', 'right',
  toggleChat,
);

// --- mobile: swiping between the three panes ------------------------------
//
// Native CSS scroll-snap (app.css's 820px breakpoint) rather than a touch
// gesture handler - momentum, rubber-banding and accessibility come for
// free, and there is nothing to conflict with the tree's own scrolling.

const MOBILE_QUERY = matchMedia('(max-width: 820px)');
const PANE_ELS = { nav: navPane, main: mainPane, chat: chatPane };
const PANE_ORDER = ['nav', 'main', 'chat'];

function goToPane(name) {
  const target = PANE_ELS[name];
  if (target) target.scrollIntoView({ behavior: 'smooth', inline: 'start', block: 'nearest' });
}

function activePaneName() {
  const idx = Math.round(layout.scrollLeft / Math.max(1, layout.clientWidth));
  return PANE_ORDER[Math.min(PANE_ORDER.length - 1, Math.max(0, idx))];
}

function updateActiveTab() {
  const active = activePaneName();
  paneTabs.forEach((btn) => btn.classList.toggle('active', btn.dataset.pane === active));
  if (active === 'main') clearArticleDot();
}

paneTabs.forEach((btn) => btn.addEventListener('click', () => goToPane(btn.dataset.pane)));
layout.addEventListener('scroll', updateActiveTab);
updateActiveTab();

// A dot on the Article tab when the centre pane changed while some other
// pane was on screen - without it, the auto-navigate-on-write behavior
// (docs/decisions/0016) silently does nothing once that pane is off-screen.
function markArticleDot() {
  if (!MOBILE_QUERY.matches || activePaneName() === 'main') return;
  const btn = document.querySelector('.pane-tabs button[data-pane="main"]');
  // On the icon, not the button: a Material badge hangs off the icon's corner.
  if (btn && !btn.querySelector('.pane-dot')) btn.querySelector('.pane-icon').appendChild(el('span', 'pane-dot'));
}
function clearArticleDot() {
  document.querySelector('.pane-tabs .pane-dot')?.remove();
}

// A human clicking a link is an explicit request to view its target, unlike
// openInPane's agent-write case above (docs/decisions/0016) - so this always
// jumps the mobile carousel to the Article pane, no dot-only fallback.
function goToArticleOnMobile() {
  if (MOBILE_QUERY.matches) goToPane('main');
}

// Auto-scroll only while already at the bottom, so dragging a gutter or
// scrolling up to reread something does not get yanked back down by the next
// streamed token.
let stickToBottom = true;
chatLog.addEventListener('scroll', () => {
  stickToBottom = chatLog.scrollHeight - chatLog.scrollTop - chatLog.clientHeight < 40;
});
function scroll() {
  if (stickToBottom) chatLog.scrollTop = chatLog.scrollHeight;
}

// --- the KB tree (left pane) --------------------------------------------
//
// Carried over from the former standalone /kb page essentially unchanged;
// the one addition is that opening a file now also updates the URL via
// history.pushState instead of only the hash, and a caller can ask for a
// specific path to be selected once the tree finishes loading.

let knownKbFiles = new Set(); // populated by loadFiles, read by linkifyKbPaths
let dirNodes = new Map(); // dirPath -> {children, toggle}, populated by loadFiles, read by expandAncestors
// Directories under skills/ and retired-skills/. They have no tree node, and
// a link to one must still be recognised as a real path (normaliseKbPath).
let skillsDirs = new Set();
// Every directory the pane's files sit in, `wiki` itself included: it has no
// row any more (the pane's title stands in for it), and a link to it or to
// `memory/wiki` must still be recognised as a real path (normaliseKbPath).
let knownKbDirs = new Set();

// --- paths the Skills view owns -------------------------------------------
//
// `skills/` and `retired-skills/` at the workspace root are not in the tree
// or the root index: the Skills view lists every file in them (the amendment
// in docs/decisions/0018). That is only acceptable if every path under them
// still OPENS, so this is the one place that says where such a path goes,
// and openKbPath, openKbFile and openKbDir all ask it first - a chat link,
// an agent write followed into the pane, a search hit, a /kb/skills/... deep
// link and a card's link land in the Skills view whichever door they use.
//
// A location in that view: {} is the list, {name} a skill's page, {name,
// tier, file} one file of a skill (`tier` is 'kb', 'retired' or 'image'),
// {loose} a file that belongs to no skill. Chosen from a Map, never built.
const SKILLS_FOLDERS = new Map([['skills', 'kb'], ['retired-skills', 'retired']]);

function skillsLocOf(path) {
  if (typeof path !== 'string') return null;
  const clean = path.replace(/^\/+|\/+$/g, '');
  const parts = clean.split('/');
  const tier = SKILLS_FOLDERS.get(parts[0]);
  if (!tier) return null;
  if (parts.length === 1) return {};
  const name = parts[1];
  // Directly in the folder, a markdown file is loose and anything else is a
  // skill's directory - `v1.2` is a name, and the listing is markdown only.
  if (parts.length === 2) return /\.md$/i.test(name) ? { loose: clean } : { name };
  const file = parts.slice(2).join('/');
  // A skill's own SKILL.md is its page; a directory inside one is its page too.
  if (!/\.[a-z0-9]+$/i.test(file) || (tier === 'kb' && file === 'SKILL.md')) return { name };
  return { name, tier, file };
}

// Renders the tree, and *only* the tree. It used to also decide what the
// centre pane showed, which is why opening one file reloaded the whole
// listing, why the ↻ button navigated you away from what you were reading,
// and why a directory deep link fell through to whatever files[0] happened to
// be. Choosing the pane is openKbPath()'s job now.
// Why a wiki request failed, in the pane that failed. "Failed to load." alone
// cannot tell a server error from a timeout from an exception in the render
// path, and on a phone there is no console to ask - so the reason is said
// where the reader already is. textContent only: the text is an HTTP status
// or an exception message, neither of which is markup.
function failureDetail(reason) {
  return el('div', 'empty fail-detail', String(reason).slice(0, 200));
}

// The agent guide is the one file with its own button: it sits beside
// `wiki/`, not in it, and shapes every turn. Compared, never built.
const AGENT_GUIDE_PATH = 'AGENT_GUIDE.md';
const WIKI_DIR = 'wiki';
const navGuideBtn = document.getElementById('open-agent-guide');

// What the pane draws, as two lists: the files under `wiki/`, whose folders
// are the pane's top level, and everything else, which goes in the "Outside
// the wiki" group. The server makes the split (kbview.tree_files), where a
// test holds that every path has exactly one place; the fallback is for a
// page newer than the server it is talking to, and says the same thing.
function splitTreeFiles(listing) {
  const t = listing.tree;
  if (t && !Array.isArray(t) && Array.isArray(t.wiki) && Array.isArray(t.outside)) {
    return { wiki: t.wiki, outside: t.outside };
  }
  const drawn = Array.isArray(t) ? t : listing.files.filter((f) => !skillsLocOf(f));
  const wiki = [];
  const outside = [];
  drawn.forEach((f) => {
    if (f === AGENT_GUIDE_PATH) return;
    (f.startsWith(WIKI_DIR + '/') && f.length > WIKI_DIR.length + 1 ? wiki : outside).push(f);
  });
  return { wiki, outside };
}

// Files that describe a directory rather than sit in it: reached through the
// directory's own row, so not drawn as its children. At the top of the wiki
// that row is the pane's title, which opens the wiki's guide and index; a
// SKILL.md there has no row to be reached through, so it is drawn. At the
// top of the outside group nothing has a row, so nothing is left out.
const DESCRIBES_ITS_DIR = new Set(['GUIDE.md', 'SKILL.md', 'VIEW.md']);
const WIKI_TOP_UNDRAWN = new Set(['GUIDE.md', 'VIEW.md']);
const NONE_UNDRAWN = new Set();

async function loadFiles() {
  navFileList.innerHTML = '<div class="empty">Loading…</div>';
  let files;
  let split;
  try {
    const ctrl = new AbortController();
    const timeout = setTimeout(() => ctrl.abort(), 8000);
    const res = await fetch('/api/kb/files', { cache: 'no-store', signal: ctrl.signal });
    clearTimeout(timeout);
    if (!res.ok) {
      navFileList.innerHTML = '<div class="empty">Not mounted.</div>';
      navFileList.appendChild(failureDetail('file list: HTTP ' + res.status));
      return;
    }
    const listing = await res.json();
    files = listing.files;
    split = splitTreeFiles(listing);
    // Folder path -> icon name. Null when the server could not read them, and
    // absent from a server older than this page: plain folders either way.
    const sent = listing.icons && typeof listing.icons === 'object' ? listing.icons : {};
    dirIcons = new Map(Object.entries(sent).filter(([, name]) => typeof name === 'string'));
  } catch (e) {
    navFileList.innerHTML = '<div class="empty">Failed to load — <a href="#" onclick="loadFiles();return false">retry</a></div>';
    navFileList.appendChild(failureDetail(
      e && e.name === 'AbortError' ? 'file list: no answer after 8s' : 'file list: ' + (e && e.message || e)));
    return;
  }
  // Every file, the Skills view's included: a link in chat to a skill file
  // still has to resolve, and openKbPath sends it to that view.
  knownKbFiles = new Set(files);
  dirNodes = new Map();
  skillsDirs = new Set();
  knownKbDirs = new Set();
  files.forEach((f) => {
    const parts = f.split('/');
    const dirs = skillsLocOf(f) ? skillsDirs : knownKbDirs;
    for (let i = 1; i < parts.length; i++) dirs.add(parts.slice(0, i).join('/'));
  });
  if (navGuideBtn) {
    const has = knownKbFiles.has(AGENT_GUIDE_PATH);
    navGuideBtn.disabled = !has;
    navGuideBtn.title = has ? 'Agent guide' : 'No agent guide yet';
  }
  // A replayed conversation can finish its turns before this list arrives,
  // and linkifyKbPaths does nothing without it. Safe to run again: it never
  // relinks a link.
  queueMicrotask(() => linkifyKbPaths(chatLog));

  // A recursive tree: { dirs: Map(name -> node), files: [path], path }. A
  // Map, because a folder's name comes from the store and `constructor` or
  // `__proto__` as a key of a plain object is a folder that never appears.
  const newNode = (path) => ({ dirs: new Map(), files: [], path });
  // `skip` leading components are the root's own path and get no node: the
  // wiki's root is `wiki`, so `wiki/recipes/x.md` lands in a top-level
  // `recipes` whose path is still `wiki/recipes`.
  function addToTree(root, fullPath, skip) {
    const parts = fullPath.split('/');
    let node = root;
    for (let i = skip; i < parts.length - 1; i++) {
      let child = node.dirs.get(parts[i]);
      if (!child) {
        child = newNode(parts.slice(0, i + 1).join('/'));
        node.dirs.set(parts[i], child);
      }
      node = child;
    }
    node.files.push(fullPath);
  }
  const fileSet = knownKbFiles;
  const wikiRoot = newNode(WIKI_DIR);
  const outsideRoot = newNode('');
  split.wiki.forEach((f) => {
    // Never dropped for being in the wrong list: a path the server called
    // wiki that is not under `wiki/` is drawn outside it.
    if (f.startsWith(WIKI_DIR + '/')) addToTree(wikiRoot, f, 1);
    else addToTree(outsideRoot, f, 0);
  });
  split.outside.forEach((f) => addToTree(outsideRoot, f, 0));

  // Un-nest a skill's references/ child into the skill folder itself: the
  // tree still reflects the real filesystem shape underneath, this just
  // changes how a skill directory's node is rendered. A folder inside
  // references/ whose name the skill folder already uses stays where it is,
  // rather than replacing its namesake and taking that one's files with it.
  function hoistReferences(node) {
    node.dirs.forEach(hoistReferences);
    const ref = node.dirs.get('references');
    if (!ref || !fileSet.has(node.path + '/SKILL.md')) return;
    node.files.push(...ref.files);
    ref.files = [];
    [...ref.dirs.keys()].forEach((name) => {
      if (node.dirs.has(name)) return;
      node.dirs.set(name, ref.dirs.get(name));
      ref.dirs.delete(name);
    });
    if (!ref.dirs.size) node.dirs.delete('references');
  }
  wikiRoot.dirs.forEach(hoistReferences);
  outsideRoot.dirs.forEach(hoistReferences);

  // One guide span per ancestor level, before the toggle/label of every row -
  // a folder that has more siblings below it (guides entry `true`) draws a
  // connecting line through all of its descendants' rows; a last child
  // (`false`) leaves that column blank once its own subtree starts, the same
  // way a file explorer's tree stops a branch's line where the branch ends.
  function renderRowGuides(el, guides) {
    guides.forEach(hasLine => {
      const g = document.createElement('span');
      g.className = hasLine ? 'tree-guide' : 'tree-guide tree-guide-empty';
      el.appendChild(g);
    });
  }

  // `topClass` is the class of a folder row at depth 0: a wiki folder reads
  // as a section, one outside the wiki as an ordinary muted folder.
  function renderNode(node, container, depth, guides, undrawn, topClass) {
    const dirEntries = [...node.dirs.keys()].sort().map(name => ({ name, dir: node.dirs.get(name) }));
    const fileEntries = node.files.slice().sort()
      .filter(f => !undrawn.has(f.split('/').pop()))
      .map(f => ({ file: f }));
    // One combined, ordered list: "is this the last row in this container"
    // has to account for files coming after dirs, not just siblings within
    // one or the other, since that's what decides whether this row's guide
    // column keeps a line running past its own descendants.
    const entries = dirEntries.concat(fileEntries);

    entries.forEach((entry, i) => {
      const isLast = i === entries.length - 1;

      if (entry.dir) {
        const child = entry.dir;
        const dirPath = child.path;

        const skillPath = dirPath + '/SKILL.md';
        // A skill directory's index genuinely *is* its SKILL.md - the folder is
        // one document plus its references, not a collection - so it keeps the
        // behaviour it has always had. Everything else opens a directory view.
        const isSkillDir = fileSet.has(skillPath);

        // Every directory is a collapsible header that starts collapsed -
        // expandAncestors() opens the path to whichever file ends up active
        // instead.
        const header = document.createElement('div');
        header.className = depth === 0 ? topClass : 'dir-header';
        renderRowGuides(header, guides);
        const toggle = document.createElement('span');
        toggle.className = 'dir-toggle collapsed';
        const label = document.createElement('span');
        label.className = 'label';
        label.textContent = entry.name;
        header.appendChild(toggle);
        header.appendChild(folderIconButton(dirPath, entry.name, 'tree'));
        header.appendChild(label);
        // Always set, including for a directory with no guide of its own. It
        // used to be set only when there was a file to open, which left exactly
        // the directories that now gain a view unable to ever show as active.
        header.dataset.path = isSkillDir ? skillPath : dirPath;

        const children = document.createElement('div');
        children.className = 'dir-children collapsed';

        // The chevron only expands/collapses and the folder icon opens the icon
        // picker; the rest of the row opens the directory's view, so everything
        // that highlights on hover does something.
        toggle.onclick = (e) => {
          e.stopPropagation();
          const collapsed = children.classList.toggle('collapsed');
          toggle.classList.toggle('collapsed', collapsed);
        };
        header.onclick = () => {
          if (isSkillDir) openKbFile(skillPath);
          else openKbDir(dirPath);
          goToArticleOnMobile();
        };

        dirNodes.set(dirPath, { children, toggle });

        container.appendChild(header);
        renderNode(child, children, depth + 1, guides.concat(!isLast), DESCRIBES_ITS_DIR, topClass);
        container.appendChild(children);
      } else {
        const f = entry.file;
        const base = f.split('/').pop();
        const name = base.replace(/\.md$/, '');
        const a = document.createElement('a');
        renderRowGuides(a, guides);
        // No chevron-width spacer here, deliberately - a file has nothing to
        // toggle, so its label starts right where a same-depth directory's
        // chevron does, not where that directory's label does. Giving it the
        // same spacer used to push files a whole column deeper than their
        // sibling directories, reading as though they nested one level in.
        const label = document.createElement('span');
        label.className = 'label';
        label.textContent = name;
        // Sits in the column a sibling directory's chevron occupies, so the
        // rule above still holds: a file is never indented past its siblings.
        a.appendChild(icon('description'));
        a.appendChild(label);
        a.href = '#';
        a.dataset.path = f;
        a.onclick = (e) => { e.preventDefault(); openKbFile(f); goToArticleOnMobile(); };
        container.appendChild(a);
      }
    });
  }

  navFileList.innerHTML = '';
  folderIconSlots = folderIconSlots.filter((slot) => slot.scope !== 'tree');
  // The wiki's own children are the top level; the `wiki` row is not drawn,
  // and the pane's title stands in for it. An empty wiki is said, including
  // when there are files outside it below: "nothing drawn here" must not be
  // the only sign.
  if (split.wiki.length) {
    renderNode(wikiRoot, navFileList, 0, [], WIKI_TOP_UNDRAWN, 'section-header');
    // Only the two files the title opens: the wiki exists, and has no row.
    if (!navFileList.childElementCount) {
      navFileList.appendChild(el('div', 'empty', 'No pages yet.'));
    }
  } else {
    navFileList.appendChild(el('div', 'empty', 'The wiki is empty.'));
  }
  if (outsideRoot.dirs.size || outsideRoot.files.length) {
    const group = el('div', 'tree-outside');
    group.setAttribute('role', 'group');
    const heading = el('div', 'tree-group-label', 'Outside the wiki');
    heading.id = 'tree-outside-label';
    heading.title = 'Files at the top of the knowledge base, beside the wiki folder';
    group.setAttribute('aria-labelledby', heading.id);
    group.appendChild(heading);
    renderNode(outsideRoot, group, 0, [], NONE_UNDRAWN, 'dir-header');
    navFileList.appendChild(group);
  }

  // The tree was just rebuilt, so whatever is on screen lost its highlight.
  // Specs are cached per directory and an agent write may have changed one,
  // so the cache goes with it.
  specCache = new Map();
  if (currentPane && (currentPane.kind === 'kb' || currentPane.kind === 'kbdir')) {
    setActiveTreeLink(currentPane.path);
  }
  // The listing is the newest word on every folder's icon, the open page's
  // included.
  repaintFolderIcons();
  wantIconSet();
}

function expandAncestors(path) {
  if (!path) return;
  const parts = path.split('/');
  let prefix = '';
  for (let i = 0; i < parts.length - 1; i++) {
    prefix = prefix ? prefix + '/' + parts[i] : parts[i];
    const node = dirNodes.get(prefix);
    if (node) {
      node.children.classList.remove('collapsed');
      node.toggle.classList.remove('collapsed');
    }
  }
}

// The pane's title carries `wiki` and the guide button `AGENT_GUIDE.md`, so
// each lights up when its target is what the centre pane shows - the title
// standing in for the `wiki` row that is no longer drawn.
function setActiveTreeLink(path) {
  expandAncestors(path);
  document.querySelectorAll('nav a, nav .dir-header, nav .section-header, .nav-title, .nav-guide').forEach(el =>
    el.classList.toggle('active', el.dataset.path === path));
}

function openWikiHome() {
  openKbDir(WIKI_DIR);
  goToArticleOnMobile();
}

function openAgentGuide() {
  if (!knownKbFiles.has(AGENT_GUIDE_PATH)) return;
  openKbFile(AGENT_GUIDE_PATH);
  goToArticleOnMobile();
}

// --- wiki search (app/search.py) -----------------------------------------
//
// Ranks; it never lists - the same tool the agent reaches for as
// mcp__wiki__search, over GET /api/kb/search. A blank box shows the normal
// file tree; typing swaps #file-list for a ranked hit list, and clearing
// the box swaps back. Snippets carry `**bold**` markers from Postgres'
// ts_headline, turned into <mark> via DOM nodes built with textContent -
// never innerHTML on server-returned text, same posture as the rest of
// this file toward untrusted content.

let searchDebounce = null;
let searchSeq = 0;

function renderSnippetInto(container, snippet) {
  const parts = String(snippet || '').split('**');
  parts.forEach((part, i) => {
    if (i % 2 === 1) {
      container.appendChild(el('mark', null, part));
    } else if (part) {
      container.appendChild(document.createTextNode(part));
    }
  });
}

async function runKbSearch(query) {
  const seq = ++searchSeq;
  if (!query.trim()) {
    kbSearchResults.hidden = true;
    kbSearchResults.innerHTML = '';
    navFileList.hidden = false;
    return;
  }
  navFileList.hidden = true;
  kbSearchResults.hidden = false;
  kbSearchResults.innerHTML = '<div class="empty">Searching…</div>';
  let data;
  try {
    const res = await fetch('/api/kb/search?q=' + encodeURIComponent(query), { cache: 'no-store' });
    if (!res.ok) throw new Error(res.status);
    data = await res.json();
  } catch (e) {
    if (seq !== searchSeq) return;
    kbSearchResults.innerHTML = '<div class="empty">Search failed.</div>';
    return;
  }
  if (seq !== searchSeq) return;
  kbSearchResults.innerHTML = '';
  if (data.state === 'unavailable') {
    kbSearchResults.appendChild(el('div', 'empty', 'Search is unavailable.'));
    return;
  }
  if (!data.hits.length) {
    kbSearchResults.appendChild(el('div', 'empty', 'No matches yet.'));
    return;
  }
  data.hits.forEach(hit => {
    const a = el('a', 'search-hit');
    a.href = '#';
    const pathLine = el('span', 'path', hit.path);
    if (hit.heading) pathLine.appendChild(el('span', 'heading', ' · ' + hit.heading));
    a.appendChild(pathLine);
    const snippetLine = el('span', 'snippet');
    renderSnippetInto(snippetLine, hit.snippet);
    a.appendChild(snippetLine);
    // openKbFile sends a hit under skills/ to the Skills view itself.
    a.onclick = (e) => { e.preventDefault(); openKbFile(hit.path); goToArticleOnMobile(); };
    kbSearchResults.appendChild(a);
  });
  if (data.state === 'lexical') {
    kbSearchResults.appendChild(
      el('div', 'search-note', 'Wording match only; semantic ranking is off.')
    );
  }
}

if (kbSearchInput) {
  kbSearchInput.addEventListener('input', () => {
    clearTimeout(searchDebounce);
    const query = kbSearchInput.value;
    searchDebounce = setTimeout(() => runKbSearch(query), 250);
  });
}

// --- sanitising rendered markdown ---------------------------------------
//
// Untrusted content reaches this renderer from more than one place: KB pages
// the agent writes after reading a fetched web page, and uploaded documents
// "someone sent". Script executing on this origin is not a stolen cookie, it
// is a confused deputy holding an agent that can write the wiki and answer
// its own permission prompts - so raw HTML and non-http(s) URLs are refused
// rather than trusted. See docs/decisions/0016.

function escapeHtml(s) {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}
marked.use({ renderer: { html: ({ text }) => escapeHtml(text) } });

const SAFE_URL_SCHEMES = new Set(['http:', 'https:', 'mailto:']);
function sanitizeRenderedLinks(container) {
  container.querySelectorAll('a[href], img[src]').forEach((node) => {
    const attr = node.hasAttribute('href') ? 'href' : 'src';
    const raw = node.getAttribute(attr);
    if (!raw) return;
    let url;
    try { url = new URL(raw, location.href); } catch { node.removeAttribute(attr); return; }
    if (!SAFE_URL_SCHEMES.has(url.protocol)) node.removeAttribute(attr);
  });
}

// True only for a scheme-less reference ("people/brian.md", "../x.md") - an
// absolute URI with any scheme (http:, mailto:, tel:, ...) is left for the
// browser, not treated as a KB path. Without this, a mailto: link (which
// does not start with "http") was wired as if it were a workspace path.
const HAS_SCHEME = /^[a-z][a-z0-9+.-]*:/i;

// Resolves a relative link the way a browser resolves a relative <a href>
// against its own page - "../x" and "y/z.md" mean what a normal markdown
// reader expects, relative to the directory the linking content lives in.
// `baseDir` is '' for chat, which has no directory of its own: the agent is
// told (see app/agent.py) to write the full workspace-relative path there
// instead. The synthetic https: origin is just a resolver; only the
// resulting path is used.
function resolveKbHref(href, baseDir) {
  // The directory is a path, not URL text: one named `a?b#c` or `50%` would
  // otherwise turn into a query, a fragment or a bad escape.
  const base = 'https://kb.invalid/' + (baseDir ? baseDir.split('/').map(encodeURIComponent).join('/') + '/' : '');
  let url;
  try { url = new URL(href, base); } catch { return href; }
  return decodeURIComponent(url.pathname.replace(/^\/+/, ''));
}

async function toggleChecklistItem(path, index, checked) {
  const res = await fetch('/api/kb/checkbox', {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ path, index, checked }),
  });
  if (!res.ok) throw new Error(String(res.status));
}

// Task-list checkboxes in a KB article write straight back to the file they
// came from - marked renders them disabled, this makes them live. `index` is
// each box's position among ALL checkboxes in the rendered document, which is
// the same order kb.toggle_checkbox scans the raw file in: fenced code is
// never rendered as a real <input> either, so the two counts agree without
// either side having to know about the other's skip logic.
function wireChecklistCheckboxes(prose, path) {
  const boxes = Array.from(prose.querySelectorAll('input[type=checkbox]'));
  if (!boxes.length) return;

  // A page of tick boxes is a job with an end, so it says how far along it is.
  // Counted from the boxes on screen, which are the same boxes the server
  // counts (see kb.toggle_checkbox) - never from a number stored anywhere.
  let progress = null;
  if (boxes.length > 1) {
    progress = el('div', 'checklist-progress');
    progress.setAttribute('role', 'progressbar');
    progress.setAttribute('aria-valuemin', '0');
    progress.setAttribute('aria-valuemax', String(boxes.length));
    const track = el('div', 'checklist-track');
    track.appendChild(el('div', 'checklist-fill'));
    progress.appendChild(track);
    progress.appendChild(el('span', 'checklist-count'));
    const firstHeading = prose.querySelector('h1');
    if (firstHeading) firstHeading.after(progress);
    else prose.prepend(progress);
  }
  const refresh = () => {
    let done = 0;
    boxes.forEach((box) => {
      if (box.checked) done += 1;
      const item = box.closest('li');
      if (item) item.classList.toggle('is-done', box.checked);
    });
    if (!progress) return;
    progress.setAttribute('aria-valuenow', String(done));
    progress.classList.toggle('complete', done === boxes.length);
    progress.querySelector('.checklist-fill').style.width = (100 * done / boxes.length) + '%';
    progress.querySelector('.checklist-count').textContent = `${done} of ${boxes.length} done`;
  };

  boxes.forEach((box, index) => {
    box.disabled = false;
    box.classList.add('checklist-box');
    const item = box.closest('li');
    if (item) item.classList.add('checklist-item');
    box.addEventListener('change', async () => {
      const checked = box.checked;
      box.disabled = true;
      refresh();
      try {
        await toggleChecklistItem(path, index, checked);
      } catch {
        box.checked = !checked;
      } finally {
        box.disabled = false;
        refresh();
      }
    });
  });
  refresh();
}

// The agent is told to write chat links relative to the workspace root, and
// does not always: it has written `memory/wiki/x.md` (the workspace's own
// name prefixed, so memory/memory/...), the absolute `/mnt/kb/memory/...` it
// used in its tool call, and `/kb/...` copied from the URL bar. Each strip is
// tried only when the path as written names nothing, and the first candidate
// the tree knows wins - so a real top-level `kb/` directory is never stripped.
const KB_PREFIXES = [/^\/+/, /^mnt\/kb\//, /^memory\//, /^kb\//];
function isKnownKbPath(p) {
  const dir = p.replace(/\/+$/, '');
  return knownKbFiles.has(p) || knownKbDirs.has(dir) || skillsDirs.has(dir);
}
function normaliseKbPath(p) {
  if (!p || isKnownKbPath(p)) return p;
  let candidate = p;
  for (const prefix of KB_PREFIXES) {
    candidate = candidate.replace(prefix, '');
    if (isKnownKbPath(candidate)) return candidate;
  }
  return p;
}

// A link to another chat, as the agent is told to write one after searching
// earlier conversations: `/?c=<id>`. The id is what the server mints
// (uuid4().hex), so anything else is left to be treated as a wiki path.
const CHAT_LINK = /^\/?\?c=([0-9a-f]{32})$/;
// A household table, or one row of it: /tables/<name> and /tables/<name>/<id>
// (docs/decisions/0032). Recognised before a link is read as a wiki path, in
// chat and in a page alike, and opened in the centre pane without a reload.
const TABLE_LINK = /^\/tables(?:\/([a-z][a-z0-9_]{0,39})(?:\/([^/?#]+))?)?\/?$/;

function tableLinkOf(href) {
  const m = href && String(href).match(TABLE_LINK);
  if (!m) return null;
  let row = null;
  // A hand-typed `%` must not break the click.
  try { row = m[2] ? decodeURIComponent(m[2]) : null; } catch { row = null; }
  return { name: m[1] || null, row };
}

// A public site's own page here: /sites and /sites/<name>. Opened in place,
// like a table.
const SITE_LINK = /^\/sites(?:\/([a-z][a-z0-9-]{1,39}))?\/?$/;

function siteLinkOf(href) {
  const m = href && String(href).match(SITE_LINK);
  return m ? { name: m[1] || null } : null;
}

function wireRelativeKbLinks(container, baseDir) {
  container.querySelectorAll('a').forEach(a => {
    const href = a.getAttribute('href');
    const chat = !baseDir && href && href.match(CHAT_LINK);
    if (chat) {
      a.href = '/?c=' + chat[1];
      // Switched in place rather than followed: a navigation would reload the
      // page and drop whatever is typed in the composer.
      a.onclick = (e) => {
        e.preventDefault();
        if (chat[1] !== activeConversationId) openConversation(chat[1]);
      };
      return;
    }
    const table = tableLinkOf(href);
    if (table) {
      a.href = tablesUrl(table.name, table.row);
      a.onclick = (e) => {
        e.preventDefault();
        openTables(table.name, table.row);
        goToArticleOnMobile();
      };
      return;
    }
    const site = siteLinkOf(href);
    if (site) {
      a.href = sitesUrl(site.name);
      a.onclick = (e) => {
        e.preventDefault();
        openSites(site.name);
        goToArticleOnMobile();
      };
      return;
    }
    if (href && !HAS_SCHEME.test(href)) {
      const resolved = resolveKbHref(href, baseDir || '');
      a.href = '#';
      // Normalised at click time, not here: chat re-renders on every streamed
      // chunk, which can be before the tree has loaded. Chat only - an
      // article's relative links mean what they say.
      a.onclick = (e) => {
        e.preventDefault();
        openKbPath(baseDir ? resolved : normaliseKbPath(resolved));
        goToArticleOnMobile();
      };
    }
  });
}

// Full re-parse of the whole raw markdown source into `container`, through
// the same sanitizer as the KB pane. Used for chat text too, where `raw` is
// the accumulated buffer so far rather than a complete message - re-running
// this on every streamed chunk is what lets `**`/`` ` ``/lists render instead
// of showing up literally, at the cost of a moment's flicker on an
// unterminated construct (an open code fence, a half-typed `**`) that
// self-corrects on the next chunk. Chat has no directory of its own, so
// links resolve against the workspace root.
function renderMarkdownInto(container, raw) {
  container.innerHTML = marked.parse(raw);
  sanitizeRenderedLinks(container);
  wireRelativeKbLinks(container, '');
}

// --- the centre pane: KB articles, agent writes, uploads ----------------

// {kind: 'kb', path, filePath} | {kind: 'kbdir', path, filePath} |
// {kind: 'upload', url, name, filePath}. `filePath` is the real KB file
// whose content is actually on screen, or null when nothing specific is -
// for a plain file it's the same as `path`; for a directory showing its own
// GUIDE.md, `path` is the directory but `filePath` is the guide (see
// openKbDir). Auto-attach and the file chip key off `filePath`, not `kind`.
let currentPane = null;

// The open file is attached automatically (see agent._viewer_context_note) -
// this only remembers that ONE path was dismissed, so navigating away and
// back re-offers it rather than a dismissal following you around the wiki.
let viewerContextDismissedPath = null;

// What's about to be attached, rendered as two independently-managed chips
// in the same box - each function touches only its own element so re-
// rendering one (e.g. on navigation) never wipes out the other.
let fileChipEl = null;
let selectionChipEl = null;

function updateViewerContextBoxVisibility() {
  viewerContextBox.hidden = !viewerContextBox.hasChildNodes();
}

function renderViewerContextChip() {
  fileChipEl?.remove();
  fileChipEl = null;
  const path = currentPane && currentPane.filePath;
  if (path && path !== viewerContextDismissedPath) {
    fileChipEl = el('div', 'file-chip');
    fileChipEl.title = 'Sent with your next message so the agent knows what you’re looking at';
    fileChipEl.appendChild(icon('description'));
    fileChipEl.appendChild(el('span', 'name', path));
    const btn = closeButton('Don’t attach this file');
    btn.onclick = () => {
      viewerContextDismissedPath = path;
      renderViewerContextChip();
    };
    fileChipEl.appendChild(btn);
    viewerContextBox.appendChild(fileChipEl);
  }
  updateViewerContextBoxVisibility();
  // Every pane change comes through here, and "which file is on screen" is
  // exactly what decides whether there is something to edit.
  updateEditButton();
}

// A highlight in the article pane, captured the moment it's made (see the
// selectionchange listener below) rather than read fresh at send time -
// clicking into the composer's <textarea> collapses the page's own
// selection, which used to destroy it before Send ever ran.
let pendingSelection = null;
const SELECTION_PREVIEW_CHARS = 60;

// Keeps the text visually marked too, independent of the browser's own
// Selection: a Range object added here renders via ::highlight() in
// app.css for as long as we hold onto it, even after document.getSelection()
// itself has collapsed to nothing (the same click that does that). Feature-
// detected - a browser without the CSS Custom Highlight API just never gets
// the visual persistence; the captured text and its chip work exactly the
// same either way.
const pendingSelectionHighlight = (typeof Highlight === 'function' && CSS.highlights)
  ? new Highlight()
  : null;
if (pendingSelectionHighlight) CSS.highlights.set('viewer-context-selection', pendingSelectionHighlight);

function clearPendingSelection() {
  pendingSelection = null;
  pendingSelectionHighlight?.clear();
  renderSelectionChip();
}

function renderSelectionChip() {
  selectionChipEl?.remove();
  selectionChipEl = null;
  if (pendingSelection) {
    const preview = pendingSelection.length > SELECTION_PREVIEW_CHARS
      ? pendingSelection.slice(0, SELECTION_PREVIEW_CHARS) + '…'
      : pendingSelection;
    selectionChipEl = el('div', 'file-chip');
    selectionChipEl.title = 'Sent with your next message as a quoted excerpt';
    selectionChipEl.appendChild(icon('bookmark'));
    selectionChipEl.appendChild(el('span', 'name', '“' + preview + '”'));
    const btn = closeButton('Don’t attach this highlight');
    btn.onclick = clearPendingSelection;
    selectionChipEl.appendChild(btn);
    viewerContextBox.appendChild(selectionChipEl);
  }
  updateViewerContextBoxVisibility();
}

// Scoped to the article container: a selection made anywhere else (the
// composer, the tree, past chat messages) is ignored entirely, which is what
// lets a captured highlight survive a click into the textarea to type a
// reply - that click never fires this handler in the first place.
function handleSelectionChange() {
  const sel = document.getSelection();
  if (!sel || !content.contains(sel.anchorNode)) return;
  if (sel.isCollapsed) {
    clearPendingSelection(); // an explicit click-to-deselect inside the article
    return;
  }
  const text = sel.toString().trim().slice(0, MAX_SELECTION_CHARS);
  if (!text) {
    clearPendingSelection();
    return;
  }
  pendingSelection = text;
  pendingSelectionHighlight?.clear();
  pendingSelectionHighlight?.add(sel.getRangeAt(0).cloneRange());
  renderSelectionChip();
}
document.addEventListener('selectionchange', handleSelectionChange);

// --- editing the open page by hand ---------------------------------------
//
// A plain textarea over the page's markdown BODY; frontmatter never reaches
// the browser and the server puts it back byte for byte (kb.write_kb_body).
// Saving does not start a turn and is not refused while one runs: `sha` is
// the hash of the body this editor started from, and the server answers 409
// if the page has moved on since, instead of overwriting whatever the agent
// or someone else wrote. The diff then arrives in the chat as a `kb_edit`
// event like everything else. See docs/decisions/0026.

const editBtn = document.getElementById('edit-page');
// {path, returnTo, sha, original, area, status, save, saving}
let editing = null;
// The pane token startEdit took, while it waits for the page's source and
// `editing` is not set yet. The editor is drawn in whatever pane it was
// opened from, and in the Skills view that pane stays current underneath it,
// so anything that redraws that view in place must know an editor is up or
// on its way: see editorHoldsPane.
let editorOpeningSeq = null;

// True while the centre pane is the editor's, or about to be. A navigation
// bumps paneSeq, which ends "about to be" without anyone clearing it.
function editorHoldsPane() {
  return !!editing || editorOpeningSeq === paneSeq;
}

// Mirrors kb.edit_refusal. The server is the authority; this only keeps the
// button from offering something that would be refused.
function canEditPath(path) {
  return !!path && path.split('/').pop() !== 'VIEW.md';
}

function editorDirty() {
  return !!editing && editing.area.value !== editing.original;
}

function updateEditButton() {
  // The Skills view draws its own Edit beside each file it shows in full: a
  // built-in skill's page holds one file that can be edited and one that
  // cannot, and one button above both would not say which it meant.
  editBtn.hidden = !!editing || !currentPane || currentPane.kind === 'skills'
    || !canEditPath(currentPane.filePath);
}

// Where the centre pane is, in a form that can be reopened: a wiki path, or
// a location in the Skills view. The editor returns to it, and an undo
// redraws it.
function paneLocation() {
  if (!currentPane) return { path: '' };
  if (currentPane.kind === 'skills') return { skills: currentPane.loc || {} };
  if (currentPane.kind === 'tables') return { tables: { name: currentPane.tableName, row: currentPane.rowId } };
  if (currentPane.kind === 'sites') return { sites: { name: currentPane.siteName } };
  return { path: currentPane.path || '' };
}
function reopenLocation(where, opts) {
  if (where && where.skills) return openSkills(where.skills, opts);
  if (where && where.tables) return openTables(where.tables.name, where.tables.row, opts);
  if (where && where.sites) return openSites(where.sites.name, opts);
  return openKbPath((where && where.path) || '', opts);
}
function locationUrl(where) {
  if (where && where.tables) return tablesUrl(where.tables.name, where.tables.row);
  if (where && where.sites) return sitesUrl(where.sites.name);
  return where && where.skills ? skillsUrl(where.skills) : pathToKbUrl((where && where.path) || '');
}

// Called before anything replaces the centre pane. False means "stay": the
// person has typed something and chose not to throw it away.
function leaveEditor() {
  if (!editing) return true;
  if (editorDirty() && !confirm('Discard your unsaved changes to ' + editing.path + '?')) return false;
  editing = null;
  return true;
}

function editorStatus(text, isError) {
  if (!editing) return;
  editing.status.textContent = text;
  editing.status.classList.toggle('err', !!isError);
}

async function responseDetail(res, fallback) {
  try { return (await res.json()).detail || fallback; } catch { return fallback; }
}

// `target` is a wiki path when the Skills view asks for one of its files;
// the app-bar button edits whatever file the pane shows.
async function startEdit(target) {
  const path = typeof target === 'string' ? target : (currentPane && currentPane.filePath);
  if (editing || !currentPane || !canEditPath(path)) return;
  const returnTo = paneLocation();
  // Takes the pane token, so a render still in flight cannot paint over the
  // editor once it is up.
  const seq = ++paneSeq;
  editorOpeningSeq = seq; // before the first await
  editBtn.disabled = true;
  let source;
  try {
    const res = await fetch('/api/kb/source?path=' + encodeURIComponent(path), { cache: 'no-store' });
    if (!res.ok) throw new Error(await responseDetail(res, 'could not open this page for editing'));
    source = await res.json();
  } catch (e) {
    if (seq === paneSeq) content.prepend(el('div', 'edit-error', e.message));
    return;
  } finally {
    editBtn.disabled = false;
    if (editorOpeningSeq === seq) editorOpeningSeq = null;
  }
  if (seq !== paneSeq) return;

  const box = el('div', 'editor');
  const bar = el('div', 'editor-bar');
  bar.appendChild(el('span', 'editor-path', path));
  const status = el('span', 'editor-status', '');
  status.setAttribute('role', 'status');
  bar.appendChild(status);
  const cancel = el('button', 'text-btn', 'Cancel');
  cancel.type = 'button';
  const save = el('button', 'filled-btn', 'Save');
  save.type = 'button';
  bar.appendChild(cancel);
  bar.appendChild(save);
  const area = el('textarea', 'editor-area');
  area.value = source.body;
  area.spellcheck = true;
  area.setAttribute('aria-label', 'Markdown for ' + path);
  box.appendChild(bar);
  box.appendChild(area);

  editing = { path, returnTo, sha: source.sha, original: area.value, area, status, save, saving: false };
  cancel.onclick = cancelEdit;
  save.onclick = saveEdit;
  area.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') { e.preventDefault(); saveEdit(); }
    else if (e.key === 'Escape') { e.preventDefault(); cancelEdit(); }
  });
  content.innerHTML = '';
  content.appendChild(box);
  updateEditButton();
  area.focus();
}

function cancelEdit() {
  const ed = editing;
  if (!ed || !leaveEditor()) return;
  reopenLocation(ed.returnTo, { push: false });
}

async function saveEdit() {
  const ed = editing;
  if (!ed || ed.saving) return;
  ed.saving = true;
  ed.save.disabled = true;
  editorStatus('Saving…', false);
  try {
    const res = await fetch('/api/kb/file', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        path: ed.path, body: ed.area.value, base_sha: ed.sha,
        conversation_id: activeConversationId,
      }),
    });
    if (!res.ok) throw new Error(await responseDetail(res, 'save failed: ' + res.status));
  } catch (e) {
    // The text stays exactly where it is: a refused save must never cost
    // someone what they typed.
    ed.saving = false;
    ed.save.disabled = false;
    if (editing === ed) editorStatus(e.message, true);
    return;
  }
  if (editing !== ed) return;
  editing = null;
  reopenLocation(ed.returnTo, { push: false });
}

editBtn.addEventListener('click', () => startEdit());
window.addEventListener('beforeunload', (e) => { if (editorDirty()) e.preventDefault(); });

// --- hand edits in the chat ----------------------------------------------

// edit_id -> its card, so `kb_edit_undone` can find it. Reset per conversation.
let editCards = new Map();

// A collapsed diff. textContent per line, never innerHTML: a diff is page
// content, and page content is untrusted here for the reasons the sanitiser
// above gives.
function diffDetails(d, label) {
  const details = el('details', 'edit-diff');
  details.appendChild(el('summary', '', label));
  const pre = el('pre');
  for (const line of String(d.diff || '').split('\n')) {
    const cls = line.startsWith('@@') ? 'hunk'
      : line.startsWith('+') ? 'add'
      : line.startsWith('-') ? 'del' : 'ctx';
    pre.appendChild(el('span', cls, line + '\n'));
  }
  details.appendChild(pre);
  if (d.truncated) details.appendChild(el('div', 'verdict', 'Diff cut short - open the page for the rest.'));
  return details;
}

function buildEditCard(d) {
  const card = el('div', 'edit-card');
  const head = el('div', 'edit-head');
  head.appendChild(document.createTextNode(
    (d.actor === myEmail ? 'You' : displayNameFor(d.actor)) + ' edited '));
  const link = el('a', '', d.path);
  link.href = '#';
  link.onclick = (e) => { e.preventDefault(); openKbPath(d.path); goToArticleOnMobile(); };
  head.appendChild(link);
  head.appendChild(el('span', 'edit-counts', '+' + (d.added || 0) + ' −' + (d.removed || 0)));
  card.appendChild(head);

  card.appendChild(diffDetails(d, 'Show changes'));

  if (d.undoable) {
    const btn = el('button', 'revert', 'Undo this edit');
    btn.type = 'button';
    btn.onclick = async () => {
      btn.disabled = true;
      btn.textContent = 'Undoing…';
      let res = null;
      try {
        res = await fetch('/api/kb/edits/' + d.edit_id + '/undo', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ conversation_id: activeConversationId }),
        });
      } catch { /* reported below */ }
      if (res && res.ok) {
        markEditUndone(d.edit_id);
        // The page on screen is now stale - but never yank an open editor.
        if (!editing && currentPane && currentPane.filePath === d.path) {
          reopenLocation(paneLocation(), { push: false });
        } else if (skillsLocOf(d.path)) {
          refreshSkillsIfOpen();
        }
        return;
      }
      btn.textContent = 'Undo this edit';
      btn.disabled = false;
      card.querySelector('.undo-error')?.remove();
      card.appendChild(el('div', 'verdict undo-error',
        res ? await responseDetail(res, 'undo failed') : 'undo failed'));
    };
    card.appendChild(btn);
  }
  return card;
}

function markEditUndone(editId, actor) {
  const card = editCards.get(editId);
  if (!card || card.classList.contains('undone')) return;
  card.classList.add('undone');
  const btn = card.querySelector('button.revert');
  if (btn) btn.remove();
  card.querySelector('.undo-error')?.remove();
  let note = 'Undone';
  if (actor && actor !== myEmail) note += ' (by ' + displayNameFor(actor) + ')';
  card.appendChild(el('div', 'verdict', note));
}

// --- the agent's changes to its own skills ---------------------------------
//
// A reflection that changed a skill says so with one card per skill: what it
// did, the diff, and an Undo that puts back that skill alone. The other undo
// for a self-edit is Revert, which resets the whole wiki to that moment.

// change_id -> its card, so `skill_change_undone` can find it. Reset per
// conversation.
let skillCards = new Map();

function buildSkillChangeCard(d) {
  const card = el('div', 'edit-card skill-change');
  const files = d.files || [];
  const head = el('div', 'edit-head');
  if (d.retired) {
    // Moved out of skills/, so there is no file at the old path to open: the
    // name is text, and the diff below is the whole skill as it was.
    head.appendChild(document.createTextNode(
      'The agent retired its skill ' + (d.skill || '') + ' (moved to retired-skills/)'));
  } else {
    head.appendChild(document.createTextNode('The agent changed its skill '));
    const link = el('a', '', d.skill || 'a skill');
    link.href = '#';
    const first = files.length ? files[0].path : '';
    link.onclick = (e) => { e.preventDefault(); if (first) { openKbPath(first); goToArticleOnMobile(); } };
    head.appendChild(link);
  }
  const added = files.reduce((n, f) => n + (f.added || 0), 0);
  const removed = files.reduce((n, f) => n + (f.removed || 0), 0);
  head.appendChild(el('span', 'edit-counts', '+' + added + ' −' + removed));
  card.appendChild(head);
  if (d.summary) card.appendChild(el('div', 'skill-summary', d.summary));

  for (const f of files) {
    let label = 'Show changes';
    if (d.retired) label = 'Show the skill as it was';
    else if (files.length > 1 || f.created) label = (f.created ? 'New file: ' : 'Changes to ') + f.path;
    card.appendChild(diffDetails(f, label));
  }

  if (d.undoable) {
    const btn = el('button', 'revert', 'Undo this change');
    btn.type = 'button';
    btn.title = 'Put this skill back as it was. Nothing else is rolled back.';
    btn.onclick = async () => {
      btn.disabled = true;
      btn.textContent = 'Undoing…';
      let res = null;
      try {
        res = await fetch('/api/skills/changes/' + d.change_id + '/undo', { method: 'POST' });
      } catch { /* reported below */ }
      if (res && res.ok) {
        markSkillChangeUndone(d.change_id);
        if (!editing && currentPane && files.some((f) => f.path === currentPane.filePath)) {
          reopenLocation(paneLocation(), { push: false });
        }
        return;
      }
      btn.textContent = 'Undo this change';
      btn.disabled = false;
      card.querySelector('.undo-error')?.remove();
      card.appendChild(el('div', 'verdict undo-error',
        res ? await responseDetail(res, 'undo failed') : 'undo failed'));
    };
    card.appendChild(btn);
  }
  return card;
}

function markSkillChangeUndone(changeId, by) {
  const card = skillCards.get(changeId);
  if (!card || card.classList.contains('undone')) return;
  card.classList.add('undone');
  card.querySelector('button.revert')?.remove();
  card.querySelector('.undo-error')?.remove();
  card.appendChild(el('div', 'verdict', 'Undone' + (by ? ' by ' + by : '')
    + ' - the skill is back as it was, and the agent is told not to try this again'));
}

// Hand edits a revert of this turn would also roll back, from the server:
// the edit may have been logged beside another conversation, which this chat
// never sees. A revert is a workspace-wide reset, so the person clicking it
// should hear that before it happens rather than find out afterwards.
async function confirmRevert(turnId) {
  let edits;
  let undos;
  let tableChanges = [];
  try {
    const res = await fetch('/api/turns/' + turnId + '/revert-preview', { cache: 'no-store' });
    if (!res.ok) throw new Error(String(res.status));
    const body = await res.json();
    edits = body.edits || [];
    undos = body.skill_undos || [];
    // null means the server could not look, which is said rather than hidden.
    tableChanges = body.table_changes === null ? null : (body.table_changes || []);
  } catch {
    return confirm('Could not check whether reverting this turn would also roll back '
      + 'hand edits to the wiki. Revert anyway?');
  }
  if (!edits.length && !undos.length && tableChanges && !tableChanges.length) return true;
  const parts = [];
  if (edits.length) {
    const lines = edits.map((e) => e.path + ' (' + (e.actor === myEmail ? 'you' : displayNameFor(e.actor)) + ')');
    parts.push('Reverting this turn also rolls back hand edits made since it started:\n\n'
      + Array.from(new Set(lines)).join('\n'));
  }
  if (undos.length) {
    // An undo takes no savepoint, so the reset puts the skill back as the
    // agent's change left it - while its card goes on saying "undone".
    const lines = undos.map((u) => u.summary || u.skill);
    parts.push('It also brings back skill changes that were undone since it started:\n\n'
      + Array.from(new Set(lines)).join('\n'));
  }
  if (tableChanges === null) {
    parts.push('Could not check for changes to tables since this turn started. '
      + 'A revert never undoes those; use Undo in the Tables view.');
  } else if (tableChanges.length) {
    // A savepoint is the wiki's files. Tables are not in it.
    const lines = tableChanges.map((c) => c.summary || ('change #' + c.id));
    parts.push('Reverting does NOT undo changes to tables made since this turn started. '
      + 'Undo those from their cards or the Tables view:\n\n'
      + Array.from(new Set(lines)).slice(0, 12).join('\n'));
  }
  return confirm(parts.join('\n\n') + '\n\nRevert anyway?');
}

function pathToKbUrl(path) {
  return '/kb/' + path.split('/').map(encodeURIComponent).join('/');
}

// --- the weekly 1:1's landing view --------------------------------------
//
// /1on1 is where the calendar reminder points. It opens the questions folder
// in the centre pane with one button above it. Opening the link sends
// nothing: a URL that posted a message would let any link make the agent act
// as whoever tapped it, so the conversation starts on a click and not before.
const ONE_ON_ONE_URL = '/1on1';
const ONE_ON_ONE_PATH = 'wiki/questions';
const ONE_ON_ONE_OPENER = "Let's do our 1:1.";
const oneOnOneBar = document.getElementById('one-on-one-bar');
const oneOnOneNote = document.getElementById('one-on-one-note');
const startOneOnOneBtn = document.getElementById('start-one-on-one');
let oneOnOneLanding = location.pathname === ONE_ON_ONE_URL;

// Read off `currentPane`, and called wherever that is assigned: the tree,
// search and a card all change the pane without going through openKbPath,
// and a bar left above some other page would start a 1:1 from the wrong view.
function updateOneOnOneBar() {
  oneOnOneBar.hidden = !(oneOnOneLanding && currentPane
    && currentPane.kind === 'kbdir' && currentPane.path === ONE_ON_ONE_PATH);
}

function initialKbPathFromUrl() {
  if (location.pathname === ONE_ON_ONE_URL) return ONE_ON_ONE_PATH;
  const m = location.pathname.match(/^\/kb\/(.+)$/);
  if (m) return decodeURIComponent(m[1]);
  const hash = decodeURIComponent(location.hash.slice(1));
  return hash || null;
}
const initialKbPath = initialKbPathFromUrl();

// Two navigations can be in flight at once - a click while a directory fetch
// is still running - and the slower one must not paint over the newer one.
// Every pane render takes a token before its first await and gives up if the
// token has moved on. The directory fetch is heavier than a file read, so it
// is the one that loses these races.
let paneSeq = 0;

// A path with an extension is a file; anything else is a directory. Every
// entry in the listing ends in `.md` and directories carry no dots, so this
// decides without consulting the tree - which matters because a deep link is
// rendered before `loadFiles()` has finished populating `knownKbFiles`.
function isFilePath(path) {
  return /\.[a-z0-9]+$/i.test(path);
}

function parentDirOf(path) {
  const cut = path.lastIndexOf('/');
  return cut === -1 ? '' : path.slice(0, cut);
}

// One entry point for every navigation. `GUIDE.md` and `VIEW.md` describe a
// directory rather than living in it, so opening either opens the directory
// itself - which also means an agent write to a spec lands the reader on the
// thing it changed instead of on the config that changed it.
function openKbPath(path, opts) {
  if (path === null || path === undefined) return;
  const inSkills = skillsLocOf(path);
  if (inSkills) return openSkillsPath(inSkills, opts);
  const base = path.split('/').pop();
  if (base === 'GUIDE.md' || base === 'VIEW.md') {
    return openKbDir(parentDirOf(path), opts);
  }
  return isFilePath(path) ? openKbFile(path, opts) : openKbDir(path, opts);
}

function setPaneUrl(path, opts) {
  if (opts && opts.push === false) return;
  history.pushState({}, '', pathToKbUrl(path));
}

// The directory's own spec, cached per directory. A file at that level needs
// its parent's `page:` block to draw its header chips, and without a cache
// every tree click would pay for a second request. Cleared by loadFiles(),
// which is what runs after an agent write.
let specCache = new Map();

async function specForDir(dir) {
  if (specCache.has(dir)) return specCache.get(dir);
  let spec = null;
  try {
    const res = await fetch('/api/kb/spec?path=' + encodeURIComponent(dir), { cache: 'no-store' });
    if (res.ok) spec = await res.json();
  } catch { /* a missing spec is the common case, not an error */ }
  specCache.set(dir, spec);
  return spec;
}

async function openKbFile(path, opts) {
  if (!path) return;
  // Not only openKbPath: the tree, a search hit and the directory fallback
  // call this directly, and a skills path must not open as an article
  // through any of them.
  const inSkills = skillsLocOf(path);
  if (inSkills) return openSkillsPath(inSkills, opts);
  if (!leaveEditor()) return;
  const seq = ++paneSeq;
  currentPane = { kind: 'kb', path, filePath: path };
  updateOneOnOneBar();
  renderViewerContextChip();
  clearPendingSelection();
  setActiveTreeLink(path);
  setPaneUrl(path, opts);
  content.innerHTML = '<div class="prose"><div class="empty">Loading…</div></div>';
  try {
    const res = await fetch('/api/kb/file?path=' + encodeURIComponent(path), { cache: 'no-store' });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const { content: body, fields } = await res.json();
    if (seq !== paneSeq) return;
    const prose = el('div', 'prose');
    if (path.endsWith('.md')) {
      prose.innerHTML = marked.parse(body);
      sanitizeRenderedLinks(prose);
      wireRelativeKbLinks(prose, parentDirOf(path));
      wireChecklistCheckboxes(prose, path);
    } else {
      // Never markdown, never innerHTML: a non-.md KB file (the agent wrote
      // a .txt or .csv) is shown as literal text.
      const pre = el('pre');
      pre.textContent = body;
      prose.appendChild(pre);
    }
    content.innerHTML = '';

    // The field header goes above the prose, and is fetched after it so a
    // directory with no spec costs the reader nothing in time-to-first-paint.
    const spec = await specForDir(parentDirOf(path));
    if (seq !== paneSeq) return;
    if (spec) renderPageHeader(fields || {}, spec.page, spec.view, content);
    content.appendChild(prose);
  } catch (e) {
    if (seq !== paneSeq) return;
    content.innerHTML = '<div class="prose"><div class="empty">Failed to load.</div></div>';
    content.firstChild.appendChild(failureDetail('page: ' + (e && e.message || e)));
  }
}

async function openKbDir(path, opts) {
  const inSkills = skillsLocOf(path || '');
  if (inSkills) return openSkillsPath(inSkills, opts);
  if (!leaveEditor()) return;
  const dir = (path || '').replace(/^\/+|\/+$/g, '');
  const seq = ++paneSeq;
  currentPane = { kind: 'kbdir', path: dir, filePath: null };
  updateOneOnOneBar();
  renderViewerContextChip();
  clearPendingSelection();
  setActiveTreeLink(dir);
  setPaneUrl(dir, opts);
  content.innerHTML = '<div class="prose"><div class="empty">Loading…</div></div>';

  let data;
  let missing = false;
  try {
    const res = await fetch('/api/kb/dir?path=' + encodeURIComponent(dir), { cache: 'no-store' });
    missing = res.status === 404;
    if (!res.ok) throw new Error('HTTP ' + res.status);
    data = await res.json();
  } catch (err) {
    if (seq !== paneSeq) return;
    // `/static` is cached independently of the image, so a new app.js can meet
    // an old server that has no directory route at all. Falling back to the
    // guide keeps the pane useful instead of blaming the reader for it.
    const guide = dir ? dir + '/GUIDE.md' : 'AGENT_GUIDE.md';
    if (knownKbFiles.has(guide)) return openKbFile(guide, { push: false });
    // The pane's title opens `wiki` whether or not there is one yet, and the
    // server's 404 means exactly "no such folder": said as that, not as a
    // failure. Any other answer is still a failure and still says why.
    if (missing && dir === WIKI_DIR) {
      content.innerHTML = '';
      const prose = el('div', 'prose');
      prose.appendChild(el('div', 'empty', 'The wiki is empty. Ask for something to be written down and it will appear here.'));
      content.appendChild(prose);
      return;
    }
    content.innerHTML = '<div class="prose"><div class="empty">Failed to load.</div></div>';
    content.firstChild.appendChild(failureDetail('directory: ' + (err && err.message || err)));
    return;
  }
  if (seq !== paneSeq) return;

  specCache.set(dir, { view: data.view, page: data.page });
  // The guide's own path, from the server - never reconstructed client-side
  // (root's guide is AGENT_GUIDE.md, not GUIDE.md, and getting that wrong
  // here is exactly the class of bug this fixes). The guide's content is
  // genuinely on screen below, so it's what auto-attach should offer.
  currentPane.filePath = data.guide ? data.guide.path : null;
  renderViewerContextChip();

  content.innerHTML = '';
  folderIconSlots = folderIconSlots.filter((slot) => slot.scope !== 'page');
  // This answer is newer than the tree's listing: take the folder's icon
  // from it, so the page and its tree row cannot disagree.
  if (dir) {
    if (data.view && typeof data.view.icon === 'string') dirIcons.set(dir, data.view.icon);
    else dirIcons.delete(dir);
    repaintFolderIcons();
    wantIconSet();
  }
  const openEntry = (p) => { openKbPath(p); goToArticleOnMobile(); };
  // Arriving for the 1:1, the questions are what the link promised: the
  // index goes above the folder's guide, which is otherwise several screens
  // of rules on a phone before the first question.
  const indexFirst = oneOnOneLanding && dir === ONE_ON_ONE_PATH;
  if (indexFirst) renderDirView(data, content, openEntry);
  let guideProse = null;
  if (data.guide && data.guide.content) {
    guideProse = el('div', 'prose');
    guideProse.innerHTML = marked.parse(data.guide.content);
    sanitizeRenderedLinks(guideProse);
    wireRelativeKbLinks(guideProse, dir);
    content.appendChild(guideProse);
  }
  if (!indexFirst) renderDirView(data, content, openEntry);
  if (dir) renderDirTitle(dir, guideProse);
}

// The folder's icon, before its name at the top of its page, and the second
// door to the picker. A guide that opens with a heading is already the
// folder's name on the page, so the icon goes in front of that; a folder with
// no guide, or one that starts with prose, gets a heading that is its name.
function renderDirTitle(dir, guideProse) {
  const name = dir.split('/').pop();
  const btn = folderIconButton(dir, name, 'page');
  const first = guideProse && guideProse.firstElementChild;
  if (first && first.tagName === 'H1') {
    first.classList.add('kbdir-title');
    first.prepend(btn);
    return;
  }
  const heading = el('h1', 'kbdir-title');
  heading.appendChild(btn);
  heading.appendChild(document.createTextNode(kbFmt(name)));
  const prose = el('div', 'prose');
  prose.appendChild(heading);
  content.prepend(prose);
}

const UPLOAD_IMAGE_EXT = new Set(['.png', '.jpg', '.jpeg', '.gif', '.webp']);
const UPLOAD_TEXT_EXT = new Set(['.md', '.txt', '.csv', '.json']);

function extOf(name) {
  const m = /\.[^.]+$/.exec(name || '');
  return m ? m[0].toLowerCase() : '';
}

// `url` may be a local blob: URL (the composer already has the bytes, no
// round-trip needed) or the /api/uploads/... route (a reload has only the
// event, not the bytes).
async function openUpload({ url, name }) {
  if (!leaveEditor()) return;
  currentPane = { kind: 'upload', url, name, filePath: null };
  updateOneOnOneBar();
  renderViewerContextChip();
  clearPendingSelection();
  setActiveTreeLink(null);
  const ext = extOf(name);
  const prose = el('div', 'prose');
  if (UPLOAD_IMAGE_EXT.has(ext)) {
    const img = document.createElement('img');
    img.src = url;
    img.alt = name;
    prose.appendChild(img);
  } else if (UPLOAD_TEXT_EXT.has(ext)) {
    prose.innerHTML = '<div class="empty">Loading…</div>';
    content.innerHTML = '';
    content.appendChild(prose);
    try {
      const res = await fetch(url, { cache: 'no-store' });
      if (!res.ok) throw new Error(res.status);
      const pre = el('pre');
      pre.textContent = await res.text();
      prose.innerHTML = '';
      prose.appendChild(pre);
    } catch {
      prose.innerHTML = '<div class="empty">Failed to load.</div>';
    }
    return;
  } else {
    // An opaque type is a download, never a render - see _upload_media_type
    // in app/main.py, which is what actually enforces this on the wire.
    const notice = el('div', 'empty');
    const link = document.createElement('a');
    link.href = url;
    link.textContent = 'Download ' + name;
    notice.appendChild(link);
    prose.appendChild(notice);
  }
  content.innerHTML = '';
  content.appendChild(prose);
}

function openInPane(target) {
  if (!target) return;
  // On mobile the centre pane is a swipe away rather than always visible, so
  // a write that navigates it needs a signal that survives being off-screen.
  markArticleDot();
  // An agent write follows itself into the pane - but not over text someone
  // is in the middle of typing, and not behind a confirm() they did not ask
  // for. The editor says so instead, and a save will be refused if it was
  // this very page that changed.
  if (editorDirty()) {
    if (target.kind === 'kb') editorStatus('The agent just changed ' + target.path, false);
    return;
  }
  if (target.kind === 'kb') {
    // Open first, refresh the tree second, and only when the tree has never
    // heard of this path - an agent write that created a file needs a new
    // listing, but an edit to an existing one does not, and rebuilding the
    // tree is what used to make following a write feel like a page load.
    openKbPath(target.path);
    if (!knownKbFiles.has(target.path)) {
      knownKbFiles.add(target.path);
      loadFiles();
    }
    return;
  }
  if (target.kind === 'upload') { openUpload(target); return; }
}

// --- the Tasks view (docs/decisions/0024) ---------------------------------
//
// The household's task ledger, read-only, opened in the centre pane the way a
// plan is - not a fourth pane and not a pane tab: it is consulted now and
// then, not lived in, so it is reached from one button in the app bar and
// left by its own Close. In the centre pane rather than an overlay because
// that pane already has the history, the phone carousel and the "leave the
// editor first" rules, and because the chat stays beside it on a desktop,
// which is where a person asks the agent to change a task. Addressable as
// /tasks and /tasks/<id>. static/tasks.js paints; app/taskview.py decides
// what is shown and counts what is hidden.
//
// It shares that place with the Skills view (the Skills-view amendment in
// docs/decisions/0008): one area behind the one app-bar button, with a
// switcher above whichever section is showing. `openBackstage(section, id)`
// is the door to both; the button opens the section used last. /skills and
// /skills/<name> are addressable the same way, and static/skills.js paints.
//
// The Skills section is also where a skill's files are read and edited: the
// tree no longer shows skills/ or retired-skills/ (the amendment in
// docs/decisions/0018). `openSkills(loc)` opens the list, a skill, or one
// file of one; see skillsLocOf for what a location is.

const TASKS_FILTERS_KEY = 'memory-agent:tasks-filters';
const TASKS_DEFAULTS = { status: 'active', quiet: true, label: null, priority: null, filed_by: null, q: '', sort: 'priority' };
const openTasksBtn = document.getElementById('open-tasks');

function loadTaskFilters() {
  // Whatever was saved is only ever sent back as query parameters, which the
  // server normalises; this just keeps the shape.
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem(TASKS_FILTERS_KEY) || '{}') || {}; } catch { saved = {}; }
  const f = { ...TASKS_DEFAULTS };
  for (const key of Object.keys(TASKS_DEFAULTS)) {
    if (Object.prototype.hasOwnProperty.call(saved, key)) f[key] = saved[key];
  }
  return f;
}
let taskFilters = loadTaskFilters();
// Where Close goes: the wiki path the centre pane showed before the area
// opened. One value for both sections, since switching between them is not
// leaving.
let tasksReturnTo = null;
let taskSearchDebounce = null;

const BACKSTAGE_SECTION_KEY = 'memory-agent:backstage-section';

// The section the app-bar button opens: whichever was looked at last.
function lastBackstageSection() {
  let saved = null;
  try { saved = localStorage.getItem(BACKSTAGE_SECTION_KEY); } catch { saved = null; }
  return saved === 'skills' || saved === 'schedules' || saved === 'costs' ? saved : 'tasks';
}

// --- household tables (docs/decisions/0032) --------------------------------
//
// A group in the left pane and a view in the centre one. tables.js draws;
// this owns the fetches, the address bar and what happens after an edit.

let tablesNavState = { state: 'unknown', tables: [] };
let tableControls = { sort: null, desc: false, q: '' };
let tableSearchTimer = null;
// change id -> its chat card, so `table_change_undone` can find it. Reset per
// conversation.
let tableChangeCards = new Map();

function tablesUrl(name, row) {
  return '/tables' + (name ? '/' + encodeURIComponent(name) : '')
    + (name && row !== null && row !== undefined && row !== '' ? '/' + encodeURIComponent(row) : '');
}

function tablesRouteFromUrl() {
  const at = tableLinkOf(location.pathname);
  return at || null;
}

function tablesOpen(name) {
  return !!currentPane && currentPane.kind === 'tables'
    && (name === undefined || currentPane.tableName === name);
}

function tablesBody() {
  let wrap = content.firstElementChild;
  if (!wrap || !wrap.classList.contains('tables-view') || content.children.length !== 1) {
    wrap = kbEl('div', 'tables-view prose');
    content.textContent = '';
    content.appendChild(wrap);
  }
  return wrap;
}

async function tablesSend(method, url, body) {
  const res = await fetch(url, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {}),
  });
  if (!res.ok) {
    const err = new Error(await responseDetail(res, 'HTTP ' + res.status));
    err.status = res.status;
    throw err;
  }
  return res.json();
}

async function loadTablesNav() {
  const nav = document.getElementById('tables-nav');
  if (!nav) return;
  try {
    const data = await tasksFetch('/api/tables');
    tablesNavState = { state: data.state, tables: data.tables || [] };
  } catch {
    // The group stays as it was: a failed refresh must not make tables that
    // exist look as though they do not.
    if (tablesNavState.state === 'unknown') { nav.hidden = true; }
    return;
  }
  nav.hidden = tablesNavState.state !== 'ready';
  if (!nav.hidden) renderTablesNav(tablesNavState.tables, nav, tableHandlers);
}

// One refresh for a burst of events: replaying a conversation delivers every
// table change it ever held, and each would otherwise refetch the pane.
let tablesRefreshTimer = null;
function refreshTablesSoon() {
  clearTimeout(tablesRefreshTimer);
  tablesRefreshTimer = setTimeout(() => {
    loadTablesNav();
    // Not over an open cell editor: the row would be redrawn under the cursor.
    if (tablesOpen() && !content.querySelector('.table-edit')) loadTablesPane();
  }, 300);
}

async function undoTableChange(change, btn, note) {
  btn.disabled = true;
  note.textContent = '';
  try {
    await tablesSend('POST', '/api/tables/changes/' + encodeURIComponent(change.id) + '/undo',
      { conversation_id: activeConversationId });
  } catch (e) {
    btn.disabled = false;
    note.textContent = (e && e.message) || 'undo failed';
    return false;
  }
  markTableChangeUndone(change.id);
  loadTablesNav();
  if (tablesOpen()) loadTablesPane();
  return true;
}

const tableHandlers = {
  icon,
  isKbPath: (text) => knownKbFiles.has(text),
  isActive: (name) => tablesOpen(name),
  onOpenPath: (path) => { openKbPath(path); goToArticleOnMobile(); },
  onOpenTable: (name) => { openTables(name, null); goToArticleOnMobile(); },
  onOpenRow: (name, row) => openTables(name, row),
  onBack: () => openTables(currentPane && currentPane.rowId !== null ? currentPane.tableName : null, null),
  onRetry: () => loadTablesPane(),
  onSort: (column) => {
    tableControls = {
      ...tableControls,
      sort: column,
      desc: tableControls.sort === column ? !tableControls.desc : false,
    };
    loadTablesPane();
  },
  onSearch: (q) => {
    tableControls = { ...tableControls, q };
    clearTimeout(tableSearchTimer);
    tableSearchTimer = setTimeout(() => loadTablesPane(true), 200);
  },
  onSaveCell: async (row, column, value) => {
    const name = currentPane.tableName;
    await tablesSend('PATCH', '/api/tables/' + encodeURIComponent(name) + '/rows/' + encodeURIComponent(row.id),
      { column, value, v: row.v });
    await loadTablesPane();
  },
  onAddRow: async (pairs) => {
    const name = currentPane.tableName;
    // Sent as an object because that is what the route takes; built with
    // Object.fromEntries so a column called `__proto__` is a key, not a setter.
    await tablesSend('POST', '/api/tables/' + encodeURIComponent(name) + '/rows',
      { values: Object.fromEntries(pairs) });
    loadTablesNav();
    await loadTablesPane();
  },
  onDeleteRow: async (row) => {
    const name = currentPane.tableName;
    if (!confirm('Delete this row from ' + name + '? It can be undone from the table\'s changes.')) {
      throw new Error('Not deleted.');
    }
    await tablesSend('DELETE', '/api/tables/' + encodeURIComponent(name) + '/rows/' + encodeURIComponent(row.id),
      { v: row.v });
    loadTablesNav();
    openTables(name, null);
  },
  onUndo: undoTableChange,
};

async function loadTablesPane(keepSearchFocus) {
  if (!tablesOpen()) return;
  const seq = paneSeq;
  const { tableName, rowId } = currentPane;
  const body = tablesBody();
  let data;
  try {
    if (!tableName) data = await tasksFetch('/api/tables');
    else if (rowId !== null) {
      data = await tasksFetch('/api/tables/' + encodeURIComponent(tableName) + '/rows/' + encodeURIComponent(rowId));
    } else {
      const params = new URLSearchParams();
      if (tableControls.sort) params.set('sort', tableControls.sort);
      if (tableControls.desc) params.set('desc', '1');
      if (tableControls.q) params.set('q', tableControls.q);
      data = await tasksFetch('/api/tables/' + encodeURIComponent(tableName) + '?' + params);
    }
  } catch (e) {
    if (seq !== paneSeq) return;
    if (e && e.status === 404 && tableName) {
      // A link to a row or table that has since gone says so; it is not an error.
      renderTableGone(body, rowId !== null
        ? 'This row no longer exists.' : 'There is no table called ' + tableName + '.', {
        ...tableHandlers,
        onBack: () => openTables(rowId !== null ? tableName : null, null),
      });
      return;
    }
    renderTablesError(body, e && e.message, tableHandlers);
    return;
  }
  if (seq !== paneSeq || !tablesOpen()) return;
  if (!tableName) {
    if (data.state === 'off') {
      renderTablesError(body, 'Tables are not set up in this deployment.', { ...tableHandlers, onRetry: null });
      return;
    }
    renderTablesList(data, body, tableHandlers);
  } else if (rowId !== null) {
    renderRowView(data, body, tableHandlers);
  } else {
    const typing = keepSearchFocus && document.activeElement && document.activeElement.closest
      && document.activeElement.closest('.tasks-search');
    const caret = typing ? document.activeElement.selectionStart : null;
    const { search } = renderTableView(data, body, tableHandlers);
    if (typing) { search.focus(); search.setSelectionRange(caret, caret); }
  }
}

async function openTables(name, row, opts) {
  if (!leaveEditor()) return;
  ++paneSeq; // a page still loading must not land on top of the table
  const rowId = name && row !== null && row !== undefined && row !== '' ? String(row) : null;
  if (!tablesOpen(name || null)) tableControls = { sort: null, desc: false, q: '' };
  currentPane = { kind: 'tables', tableName: name || null, rowId, filePath: null };
  updateOneOnOneBar();
  renderViewerContextChip();
  clearPendingSelection();
  setActiveTreeLink(null);
  updateEditButton();
  if (!(opts && opts.push === false)) history.pushState({}, '', tablesUrl(name, rowId));
  mainPane.scrollTop = 0;
  const nav = document.getElementById('tables-nav');
  if (nav && !nav.hidden) renderTablesNav(tablesNavState.tables, nav, tableHandlers);
  tablesBody().replaceChildren(kbEl('div', 'empty', 'Loading…'));
  await loadTablesPane();
}

// --- public sites (docs/decisions/0032) ------------------------------------
//
// A group in the left pane and a view in the centre one. sites.js draws; this
// owns the fetches, the address bar, and the frame onto the public app that
// shows a draft. Nothing the agent designed is drawn on this origin.

let sitesNavState = { state: 'unknown', sites: [] };
// site name -> { url, at }: a preview address is good for half an hour.
// publish id -> its chat card. Reset per conversation.
let siteCards = new Map();

function sitesUrl(name) {
  return '/sites' + (name ? '/' + encodeURIComponent(name) : '');
}

function sitesRouteFromUrl() {
  return siteLinkOf(location.pathname);
}

function sitesOpen(name) {
  return !!currentPane && currentPane.kind === 'sites'
    && (name === undefined || currentPane.siteName === name);
}

async function loadSitesNav() {
  const nav = document.getElementById('sites-nav');
  if (!nav) return;
  try {
    const data = await tasksFetch('/api/sites');
    sitesNavState = { state: data.state, sites: data.sites || [] };
  } catch {
    if (sitesNavState.state === 'unknown') nav.hidden = true;
    return;
  }
  nav.hidden = sitesNavState.state !== 'ready';
  if (!nav.hidden) renderSitesNav(sitesNavState.sites, nav, siteHandlers);
}

// `allow` is a person's press. Without it the server makes no address for a
// draft whose statements nobody has let a preview run: it answers the names
// of the reads, and this returns `{ needsClick, reads }` in place of a URL.
//
// The server is asked every time, and no address is kept here: an address is
// good only for the statements it was made for, and only the server knows
// whether the agent has changed them since. `allow` is the `draft` the
// server named when it asked, so a press allows what was on screen.
async function sitePreviewUrl(name, allow) {
  const minted = await tablesSend('POST', '/api/sites/' + encodeURIComponent(name) + '/preview',
    { allow: typeof allow === 'string' ? allow : '' });
  if (minted.needs_click) {
    return {
      needsClick: true,
      reads: Array.isArray(minted.reads) ? minted.reads : [],
      draft: typeof minted.draft === 'string' ? minted.draft : '',
    };
  }
  // Only ever a web address: it becomes a frame's src.
  if (!/^https?:\/\//.test(String(minted.url))) throw new Error('the preview address was not a web address');
  return minted.url;
}

// The draft, in a frame onto the public app. That app serves our wrapper
// page, which confines the agent's page in a second, sandboxed frame; this
// frame adds that it cannot navigate this window.
async function mountSitePreview(slot, name, allow) {
  if (!slot) return;
  let url;
  try { url = await sitePreviewUrl(name, allow); }
  catch (e) {
    slot.replaceChildren(kbEl('p', 'verdict', 'The preview could not be made: ' + ((e && e.message) || 'failed')));
    return;
  }
  if (!sitesOpen(name) || !slot.isConnected) return;
  if (url && url.needsClick) {
    // The draft's statements changed, and a preview runs its reads on real
    // rows. Nothing is loaded until someone here asks for it.
    const reads = url.reads.map((r) => kbFmt(r)).join(', ');
    const why = kbEl('p', 'verdict',
      'This draft reads your tables in a way nobody has looked at yet'
      + (reads ? ' (' + reads + ')' : '')
      + '. The statements are listed below. Showing the preview runs them.');
    const show = tableButton('text-btn', 'Show preview', () => mountSitePreview(slot, name, url.draft));
    slot.replaceChildren(why, show);
    return;
  }
  const frame = document.createElement('iframe');
  frame.className = 'site-preview-frame';
  frame.title = 'Preview of the draft';
  frame.setAttribute('sandbox', 'allow-scripts allow-same-origin allow-popups allow-popups-to-escape-sandbox');
  frame.setAttribute('referrerpolicy', 'no-referrer');
  frame.src = url;
  slot.replaceChildren(frame);
}

let siteSlots = null;

async function siteAct(url, body, btn, note) {
  if (btn) btn.disabled = true;
  if (note) note.textContent = '';
  try {
    return await tablesSend('POST', url, body);
  } catch (e) {
    if (btn) btn.disabled = false;
    if (note) note.textContent = (e && e.message) || 'that did not work';
    // Someone else decided it, or the draft moved: show what is true now.
    if (e && e.status === 409) setTimeout(() => { if (sitesOpen()) loadSitesPane(); }, 1500);
    return null;
  }
}

const siteHandlers = {
  icon,
  isActive: (name) => sitesOpen(name),
  onOpenSite: (name) => { openSites(name); goToArticleOnMobile(); },
  onBack: () => openSites(null),
  onRetry: () => loadSitesPane(),
  onCopy: async (address, note) => {
    try { await navigator.clipboard.writeText(String(address)); note.textContent = 'Copied'; }
    catch { note.textContent = 'Could not copy; select the address instead.'; }
  },
  onOpenAddress: (address) => {
    if (/^https?:\/\//.test(String(address))) window.open(String(address), '_blank', 'noopener,noreferrer');
  },
  onReloadPreview: () => {
    if (siteSlots && currentPane) mountSitePreview(siteSlots.previewSlot, currentPane.siteName);
  },
  onOpenPreview: async () => {
    if (!currentPane || !currentPane.siteName) return;
    // Its own address: the one in the frame is used up by nothing, but a
    // second tab outlives this page.
    try {
      // Pressed by a person, but "open in a tab" is not "run the new
      // statements": a draft that needs the press gets it in the pane.
      const url = await sitePreviewUrl(currentPane.siteName);
      if (typeof url === 'string') window.open(url, '_blank', 'noopener,noreferrer');
      else if (siteSlots) mountSitePreview(siteSlots.previewSlot, currentPane.siteName);
    } catch {}
  },
  onDecide: async (review, decision, buttons, note) => {
    buttons.forEach((b) => { b.disabled = true; });
    const done = await siteAct('/api/site-proposals/' + encodeURIComponent(review.publish_id), { decision }, null, note);
    if (!done) { buttons.forEach((b) => { b.disabled = false; }); return; }
    markSiteCard(review.publish_id, done.decision, myEmail);
    loadSitesNav();
    if (done.change_id) refreshTablesSoon();
    if (sitesOpen()) loadSitesPane();
  },
  onPropose: async (audience, emails, btn, note) => {
    const name = currentPane && currentPane.siteName;
    if (!name) return;
    const asked = await siteAct('/api/sites/' + encodeURIComponent(name) + '/proposals', { audience, emails }, btn, note);
    if (asked && sitesOpen(name)) loadSitesPane();
  },
  onUnpublish: async (btn, note) => {
    const name = currentPane && currentPane.siteName;
    if (!name) return;
    const done = await siteAct('/api/sites/' + encodeURIComponent(name) + '/unpublish', {}, btn, note);
    if (done) { loadSitesNav(); if (sitesOpen(name)) loadSitesPane(); }
  },
  onRestore: async (version, btn, note) => {
    const name = currentPane && currentPane.siteName;
    if (!name) return;
    const done = await siteAct('/api/sites/' + encodeURIComponent(name) + '/restore', { version }, btn, note);
    if (done && sitesOpen(name)) loadSitesPane();
  },
};

function sitesBody() {
  let wrap = content.firstElementChild;
  if (!wrap || !wrap.classList.contains('sites-view') || content.children.length !== 1) {
    wrap = kbEl('div', 'tables-view sites-view prose');
    content.textContent = '';
    content.appendChild(wrap);
  }
  return wrap;
}

async function loadSitesPane() {
  if (!sitesOpen()) return;
  const seq = paneSeq;
  const name = currentPane.siteName;
  const body = sitesBody();
  let data;
  let review = null;
  try {
    data = await tasksFetch(name ? '/api/sites/' + encodeURIComponent(name) : '/api/sites');
    if (name && data.pending) {
      // What approving would publish, as the server holds it now.
      review = await tasksFetch('/api/site-proposals/' + encodeURIComponent(data.pending));
    }
  } catch (e) {
    if (seq !== paneSeq) return;
    if (e && e.status === 404 && name) {
      renderSiteGone(body, 'There is no site called ' + name + '.', siteHandlers);
      return;
    }
    renderSitesError(body, e && e.message, siteHandlers);
    return;
  }
  if (seq !== paneSeq || !sitesOpen(name)) return;
  if (!name) {
    siteSlots = null;
    if (data.state === 'off') {
      renderSitesError(body, 'Public sites are not set up in this deployment.', { ...siteHandlers, onRetry: null });
      return;
    }
    renderSitesList(data, body, siteHandlers);
    return;
  }
  // The frame reloads when the page is redrawn, which is the point: a
  // redraw follows a change to the draft.
  const wasPhone = !!(siteSlots && siteSlots.previewSlot.classList.contains('is-phone'));
  siteSlots = renderSiteView(data, body, siteHandlers);
  if (wasPhone) siteSlots.previewSlot.classList.add('is-phone');
  if (review) siteSlots.reviewSlot.appendChild(siteReview(review, siteHandlers));
  if (data.draft && data.draft.has_page) mountSitePreview(siteSlots.previewSlot, name);
}

async function openSites(name, opts) {
  if (!leaveEditor()) return;
  ++paneSeq;
  const wasOpen = sitesOpen(name || null);
  currentPane = { kind: 'sites', siteName: name || null, filePath: null };
  if (!wasOpen) siteSlots = null;
  updateOneOnOneBar();
  renderViewerContextChip();
  clearPendingSelection();
  setActiveTreeLink(null);
  updateEditButton();
  if (!(opts && opts.push === false)) history.pushState({}, '', sitesUrl(name));
  if (!wasOpen) {
    mainPane.scrollTop = 0;
    sitesBody().replaceChildren(kbEl('div', 'empty', 'Loading…'));
  }
  const nav = document.getElementById('sites-nav');
  if (nav && !nav.hidden) renderSitesNav(sitesNavState.sites, nav, siteHandlers);
  const tablesNav = document.getElementById('tables-nav');
  if (tablesNav && !tablesNav.hidden) renderTablesNav(tablesNavState.tables, tablesNav, tableHandlers);
  await loadSitesPane();
}

// A draft the agent just changed follows itself into the pane, so someone
// saying "make the title bigger" watches it happen. Deferred and re-checked,
// as a plan is, so a replayed conversation does not take the pane.
function followSiteDraft(name, ui) {
  loadSitesNav();
  setTimeout(() => {
    if (!ui || ui !== turnUI || ui.finished) return;
    markArticleDot();
    if (editorDirty() || oneOnOneLanding) return;
    if (sitesOpen(name)) loadSitesPane();
    else openSites(name);
  }, 400);
}

function markSiteCard(publishId, decision, actor, address) {
  const entry = siteCards.get(String(publishId));
  if (!entry || entry.decided) return;
  entry.decided = true;
  entry.card.classList.add('decided');
  const who = actor && actor !== myEmail ? ' by ' + displayNameFor(actor) : '';
  if (decision === 'published') {
    entry.status.textContent = 'Published' + who + '.' + (address ? ' ' + String(address) : '');
    entry.open.textContent = 'Open its page';
    entry.open.className = 'text-btn';
  } else if (decision === 'superseded') {
    entry.status.textContent = 'Replaced by a newer request.';
    entry.open.remove();
  } else {
    entry.status.textContent = 'Not published' + (who ? ' (turned down' + who + ')' : '') + '.';
    entry.open.remove();
  }
}

// The card a table change leaves in chat: what happened, and its own Undo.
// A Revert of the turn does not undo it - a savepoint is the wiki's files.
function buildTableChangeCard(d) {
  const card = el('div', 'edit-card table-change-card');
  const head = el('div', 'edit-head');
  head.appendChild(document.createTextNode('Tables: ' + String(d.summary || 'changed')));
  card.appendChild(head);
  (Array.isArray(d.lines) ? d.lines : []).slice(0, 12)
    .forEach((line) => card.appendChild(el('div', 'table-change-line', String(line))));
  const tables = Array.isArray(d.tables) ? d.tables : [];
  if (tables.length) {
    const open = el('button', 'text-btn', 'Open ' + String(tables[0]));
    open.type = 'button';
    open.onclick = () => { openTables(String(tables[0]), null); goToArticleOnMobile(); };
    card.appendChild(open);
  }
  const note = el('div', 'verdict undo-error');
  const btn = el('button', 'revert', 'Undo this change');
  btn.type = 'button';
  btn.onclick = () => undoTableChange({ id: d.id }, btn, note);
  card.appendChild(btn);
  card.appendChild(note);
  return card;
}

function markTableChangeUndone(id, actor) {
  const card = tableChangeCards.get(String(id));
  if (!card || card.classList.contains('undone')) return;
  card.classList.add('undone');
  card.querySelector('button.revert')?.remove();
  card.querySelector('.undo-error')?.remove();
  let note = 'Undone';
  if (actor && actor !== myEmail) note += ' (by ' + displayNameFor(actor) + ')';
  card.appendChild(el('div', 'verdict', note));
}

function backstageRouteFromUrl() {
  if (/^\/costs\/?$/.test(location.pathname)) return { section: 'costs', id: null };
  const m = location.pathname.match(/^\/(tasks|schedules)(?:\/([^/]+))?\/?$/);
  if (m) {
    let id = null;
    // A hand-typed `%` must not stop the page booting.
    try { id = m[2] ? decodeURIComponent(m[2]) : null; } catch { id = null; }
    return { section: m[1], id };
  }
  const loc = skillsLocFromUrl();
  return loc ? { section: 'skills', id: loc.name || null, loc } : null;
}

// /skills, /skills/<name>, /skills/<name>/<file...> (with ?tier=image or
// ?tier=retired when the file is not the knowledge base's), and
// /skills?file=<path> for a file that belongs to no skill.
const SKILL_FILE_TIERS_IN_URL = new Map([['image', 'image'], ['retired', 'retired'], ['kb', 'kb']]);
function skillsLocFromUrl() {
  const m = location.pathname.match(/^\/skills(?:\/([^/]+)(?:\/(.+?))?)?\/?$/);
  if (!m) return null;
  let params = null;
  let name = null;
  let file = null;
  // A hand-typed `%` must not stop the page booting.
  try {
    params = new URLSearchParams(location.search);
    name = m[1] ? decodeURIComponent(m[1]) : null;
    file = m[2] ? m[2].split('/').map(decodeURIComponent).join('/') : null;
  } catch { return {}; }
  if (!name) {
    // Only a path this view owns, and only as this view would route it.
    const loose = skillsLocOf(params.get('file') || '');
    return loose || {};
  }
  if (!file) return { name };
  return { name, tier: SKILL_FILE_TIERS_IN_URL.get(params.get('tier')) || 'kb', file };
}

function skillsUrl(loc) {
  if (!loc || (!loc.name && !loc.loose)) return '/skills';
  if (loc.loose) return '/skills?file=' + encodeURIComponent(loc.loose);
  let url = '/skills/' + encodeURIComponent(loc.name);
  if (loc.file) {
    url += '/' + loc.file.split('/').map(encodeURIComponent).join('/');
    if (loc.tier !== 'kb') url += '?tier=' + encodeURIComponent(loc.tier);
  }
  return url;
}

function backstageUrl(section, id, loc) {
  if (section === 'skills') return skillsUrl(loc || (id ? { name: id } : {}));
  if (section === 'costs') return '/costs';
  return '/' + (section === 'schedules' ? 'schedules' : 'tasks') + (id ? '/' + encodeURIComponent(id) : '');
}

// The switcher and, under it, the node a section paints into. Built once per
// visit to the area and reused, so a list refreshing in place keeps its
// scroll and its search focus exactly as it did before there was a switcher.
function backstageBody(section) {
  let wrap = content.firstElementChild;
  if (!wrap || !wrap.classList.contains('backstage') || content.children.length !== 1) {
    wrap = kbEl('div', 'backstage');
    wrap.appendChild(kbEl('div', 'backstage-head'));
    wrap.appendChild(kbEl('div', 'backstage-body'));
    content.textContent = '';
    content.appendChild(wrap);
  }
  renderBackstageSwitcher(wrap.firstElementChild, section, {
    onSection: (name) => openBackstage(name, null),
  });
  return wrap.lastElementChild;
}

function backstageLoading(section) {
  const body = backstageBody(section);
  body.textContent = '';
  const prose = kbEl('div', 'prose');
  prose.appendChild(kbEl('div', 'empty', 'Loading…'));
  body.appendChild(prose);
}

function taskQuery(f) {
  const params = new URLSearchParams();
  params.set('status', f.status || 'active');
  params.set('quiet', f.quiet ? '1' : '0');
  params.set('sort', f.sort || 'priority');
  if (f.label) params.set('label', f.label);
  if (Number.isInteger(f.priority)) params.set('priority', String(f.priority));
  if (f.filed_by) params.set('filed_by', f.filed_by);
  if (f.q) params.set('q', f.q);
  return params.toString();
}

function closeTasks() {
  const back = tasksReturnTo;
  tasksReturnTo = null;
  openKbPath(back || '');
}

const taskHandlers = {
  icon,
  onOpen: (id) => openTasks(id),
  onBack: () => openTasks(null),
  onClose: closeTasks,
  onRetry: () => openTasks(currentPane && currentPane.kind === 'tasks' ? currentPane.taskId : null, { push: false }),
  renderMarkdown: renderMarkdownInto,
  onChange: (patch, opts) => {
    taskFilters = { ...taskFilters, ...patch };
    localStorage.setItem(TASKS_FILTERS_KEY, JSON.stringify(taskFilters));
    clearTimeout(taskSearchDebounce);
    if (opts && opts.typing) {
      taskSearchDebounce = setTimeout(() => refreshTaskList(true), 250);
    } else {
      refreshTaskList(false);
    }
  },
};

async function openBackstage(section, id, opts) {
  if (!leaveEditor()) return;
  if (currentPane && (currentPane.kind === 'kb' || currentPane.kind === 'kbdir')) {
    tasksReturnTo = currentPane.path;
  }
  const skills = section === 'skills';
  const schedules = section === 'schedules';
  const costs = section === 'costs';
  ++paneSeq; // an article still loading must not land on top of the view
  // `loc` is where in the Skills view: the list, a skill, or one file.
  const loc = skills ? ((opts && opts.loc) || (id ? { name: id } : {})) : null;
  currentPane = skills
    ? { kind: 'skills', skillName: loc.name || null, loc, filePath: null }
    : schedules ? { kind: 'schedules', scheduleId: id || null, filePath: null }
    : costs ? { kind: 'costs', filePath: null }
    : { kind: 'tasks', taskId: id || null, filePath: null };
  try { localStorage.setItem(BACKSTAGE_SECTION_KEY, skills || schedules || costs ? section : 'tasks'); } catch { /* private mode */ }
  updateOneOnOneBar();
  renderViewerContextChip();
  clearPendingSelection();
  setActiveTreeLink(null);
  updateEditButton();
  if (!(opts && opts.push === false)) history.pushState({}, '', backstageUrl(section, id, loc));
  mainPane.scrollTop = 0;
  if (skills) await loadSkills(loc);
  else if (schedules) await loadSchedules(id || null);
  else if (costs) await loadCosts();
  else if (id) await loadTaskDetail(id);
  else await refreshTaskList(false);
}

function openTasks(taskId, opts) {
  return openBackstage('tasks', taskId, opts);
}

function openSkills(loc, opts) {
  const at = loc || {};
  return openBackstage('skills', at.name || null, { ...(opts || {}), loc: at });
}

// A wiki path that turned out to be the Skills view's. Arriving without a
// push (a /kb/skills/... deep link, or Back onto one) leaves the address bar
// on a wiki URL for a page that is not a wiki page, so it is corrected.
function openSkillsPath(loc, opts) {
  if (opts && opts.push === false && location.pathname.startsWith('/kb')) {
    history.replaceState({}, '', skillsUrl(loc));
  }
  return openSkills(loc, opts);
}

function showTasksLoading() {
  // Keep the list while it refreshes - the task list, not the Skills view
  // this may have been switched from.
  if (content.querySelector('.backstage-body > .tasks:not(.skills):not(.schedules)')) return;
  backstageLoading('tasks');
}

async function tasksFetch(url) {
  const res = await fetch(url, { cache: 'no-store' });
  if (!res.ok) {
    const err = new Error(await responseDetail(res, 'HTTP ' + res.status));
    err.status = res.status;
    throw err;
  }
  return res.json();
}

async function refreshTaskList(keepSearchFocus) {
  if (!currentPane || currentPane.kind !== 'tasks' || currentPane.taskId) return;
  const seq = paneSeq;
  showTasksLoading();
  let data;
  try {
    data = await tasksFetch('/api/tasks?' + taskQuery(taskFilters));
  } catch (e) {
    if (seq !== paneSeq) return;
    renderTasksError(backstageBody('tasks'), e && e.message, taskHandlers);
    return;
  }
  if (seq !== paneSeq || !currentPane || currentPane.kind !== 'tasks' || currentPane.taskId) return;
  // What the server understood, which is what gets saved: a stale saved
  // value it fell back from stops being resent.
  if (data.filters) {
    taskFilters = { ...TASKS_DEFAULTS, ...data.filters };
    localStorage.setItem(TASKS_FILTERS_KEY, JSON.stringify(taskFilters));
  }
  const typing = keepSearchFocus && document.activeElement && document.activeElement.closest
    && document.activeElement.closest('.tasks-search');
  const caret = typing ? document.activeElement.selectionStart : null;
  const { search } = renderTasksView(data, backstageBody('tasks'), taskHandlers);
  if (typing) {
    search.focus();
    search.setSelectionRange(caret, caret);
  }
}

async function loadTaskDetail(taskId) {
  const seq = paneSeq;
  backstageLoading('tasks');
  let data;
  try {
    data = await tasksFetch('/api/tasks/' + encodeURIComponent(taskId));
  } catch (e) {
    if (seq !== paneSeq) return;
    const message = e && e.status === 404 ? 'There is no task ' + taskId + '.' : (e && e.message);
    const missing = e && e.status === 404;
    renderTasksError(backstageBody('tasks'), message, {
      ...taskHandlers,
      heading: missing ? 'Not found.' : null,
      onRetry: missing ? null : taskHandlers.onRetry,
    });
    return;
  }
  if (seq !== paneSeq) return;
  renderTaskDetail(data, backstageBody('tasks'), taskHandlers);
}

// --- the Skills section ----------------------------------------------------

function skillsLocKey(loc) {
  const at = loc || {};
  return JSON.stringify([at.name || null, at.file ? at.tier : null, at.file || null, at.loose || null]);
}

function showingSkills(loc) {
  return !!currentPane && currentPane.kind === 'skills' && skillsLocKey(currentPane.loc) === skillsLocKey(loc);
}

// A skill file's markdown, through the same sanitiser every page gets. A
// knowledge-base file's relative links resolve against its own directory and
// open like any wiki link (so one to `references/x.md` comes back to this
// view). A built-in file has no wiki directory: a relative link that names
// another file of the same skill opens that file here, and any other is left
// as text that goes nowhere rather than aimed at a wiki page it never meant.
function renderSkillMarkdown(container, raw, ctx) {
  const file = (ctx && ctx.file) || {};
  container.innerHTML = marked.parse(raw);
  sanitizeRenderedLinks(container);
  if (file.tier !== 'image') {
    wireRelativeKbLinks(container, typeof file.kb_path === 'string' ? parentDirOf(file.kb_path) : '');
    return;
  }
  const skill = ctx && ctx.skill;
  const here = typeof file.file === 'string' ? parentDirOf(file.file) : '';
  container.querySelectorAll('a').forEach((a) => {
    const href = a.getAttribute('href');
    if (!href || HAS_SCHEME.test(href)) return;
    const target = resolveKbHref(href, here);
    a.href = '#';
    a.onclick = (e) => {
      e.preventDefault();
      // Checked against the files the server listed for this skill, at
      // click time: a link is followed only to a file that is there.
      const listed = currentPane && currentPane.kind === 'skills' && currentPane.imageFiles;
      if (!skill || !(listed instanceof Set) || !listed.has(target)) return;
      openSkills(target === 'SKILL.md' ? { name: skill } : { name: skill, tier: 'image', file: target });
    };
  });
}

const skillHandlers = {
  icon,
  onOpen: (name) => openSkills({ name }),
  onBack: () => openSkills({}),
  onBackToSkill: () => {
    const name = currentPane && currentPane.kind === 'skills' ? currentPane.skillName : null;
    openSkills(name ? { name } : {});
  },
  onClose: closeTasks,
  onRetry: () => openSkills(currentPane && currentPane.kind === 'skills' ? currentPane.loc : {}, { push: false }),
  renderMarkdown: renderSkillMarkdown,
  // `entry` is a file as GET /api/skills listed it. Its tier travels with
  // it, since one name can hold SKILL.md in the image and in the wiki.
  onOpenFile: (entry) => {
    const name = currentPane && currentPane.kind === 'skills' ? currentPane.skillName : null;
    if (!name || !entry || typeof entry.file !== 'string') return;
    openSkills({ name, tier: entry.tier === 'image' || entry.tier === 'retired' ? entry.tier : 'kb', file: entry.file });
  },
  onOpenLoose: (path) => openKbPath(path),
  // The page editor, unchanged: base_sha conflict, per-edit undo and the
  // kb_edit card in chat (docs/decisions/0026). It returns to this view.
  onEdit: (entry) => {
    if (entry && entry.tier !== 'image' && typeof entry.kb_path === 'string') startEdit(entry.kb_path);
  },
  // The same route the chat card's button uses. A refusal - the skill has
  // changed since, most often - comes back as its reason for the row to show.
  onUndo: async (changeId) => {
    const loc = currentPane && currentPane.kind === 'skills' ? currentPane.loc : {};
    let res = null;
    try {
      res = await fetch('/api/skills/changes/' + encodeURIComponent(changeId) + '/undo', { method: 'POST' });
    } catch { /* reported below */ }
    if (!res) return { ok: false, message: 'Could not reach the server.' };
    if (!res.ok) return { ok: false, message: await responseDetail(res, 'Undo failed (HTTP ' + res.status + ').') };
    markSkillChangeUndone(changeId);
    loadFiles(); // an undone creation or retirement changes what a link can name
    if (showingSkills(loc)) await loadSkills(loc, { quiet: true });
    return { ok: true };
  },
};

// The body of one skill file: {content} or {error}. A knowledge-base file is
// read by path like any page; a built-in one has its own read-only route.
async function fetchSkillDoc(name, entry) {
  const url = entry.tier === 'image'
    ? '/api/skills/source?skill=' + encodeURIComponent(name || '') + '&file=' + encodeURIComponent(entry.file)
    : '/api/kb/file?path=' + encodeURIComponent(entry.kb_path || '');
  try {
    const res = await fetch(url, { cache: 'no-store' });
    if (res.status === 404) return { error: 'There is no such file.' };
    if (!res.ok) return { error: await responseDetail(res, 'HTTP ' + res.status) };
    const body = await res.json();
    return typeof body.content === 'string' ? { content: body.content } : { error: 'The server sent no text.' };
  } catch (e) {
    return { error: String((e && e.message) || e) };
  }
}

// `quiet` redraws in place, without the Loading placeholder: after an undo,
// or when the conversation says a skill just changed.
//
// The editor opened from this view is drawn in this pane while the pane is
// still this view's, and startEdit bumps paneSeq BEFORE its own fetch - so a
// reload that starts after that bump passes the seq check and would paint
// over the editor, leaving `editing` set with nothing on screen. Hence
// editorHoldsPane, asked before starting and again after every await. A real
// navigation never meets it: openBackstage has already left the editor and
// moved paneSeq on.
async function loadSkills(loc, opts) {
  const at = loc || {};
  if (editorHoldsPane()) return;
  const seq = paneSeq;
  if (!(opts && opts.quiet)) backstageLoading('skills');
  let data;
  try {
    data = await tasksFetch('/api/skills' + (at.name ? '?skill=' + encodeURIComponent(at.name) : ''));
  } catch (e) {
    if (seq !== paneSeq || editorHoldsPane()) return;
    renderSkillsError(backstageBody('skills'), e && e.message, skillHandlers);
    return;
  }
  if (seq !== paneSeq || editorHoldsPane() || !showingSkills(at)) return;
  if (!at.name && !at.loose) {
    renderSkillsView(data, backstageBody('skills'), skillHandlers);
    return;
  }

  // Which files this page shows in full, then their bodies.
  const files = Array.isArray(data.files) ? data.files.filter((f) => f && typeof f === 'object') : [];
  let shown;
  let listed = true;
  if (at.loose) {
    const known = (Array.isArray(data.loose_files) ? data.loose_files : []).find((f) => f && f.path === at.loose);
    listed = !!known || !Array.isArray(data.loose_files);
    shown = [{
      file: at.loose, kind: 'other', tier: SKILLS_FOLDERS.get(at.loose.split('/')[0]) || 'kb',
      kb_path: at.loose, editable: !!known && known.editable === true,
    }];
  } else if (at.file) {
    const known = files.find((f) => f.tier === at.tier && f.file === at.file);
    listed = !!known || !Array.isArray(data.files);
    const folder = at.tier === 'retired' ? 'retired-skills' : 'skills';
    shown = [known || {
      file: at.file, kind: 'other', tier: at.tier,
      kb_path: at.tier === 'image' ? null : folder + '/' + at.name + '/' + at.file, editable: false,
    }];
  } else {
    shown = files.filter((f) => f.inline && typeof f.file === 'string');
  }
  currentPane.imageFiles = new Set(files.filter((f) => f.tier === 'image' && typeof f.file === 'string').map((f) => f.file));
  const docs = new Map();
  await Promise.all(shown.map(async (entry) => {
    docs.set(skillDocKey(entry.tier, entry.file), await fetchSkillDoc(at.name, entry));
  }));
  if (seq !== paneSeq || editorHoldsPane() || !showingSkills(at)) return;

  const body = backstageBody('skills');
  if (at.loose || at.file) {
    const entry = shown[0];
    renderSkillFile(entry, docs.get(skillDocKey(entry.tier, entry.file)), body, skillHandlers, {
      skill: at.name || null, title: at.loose || at.file, listed,
    });
  } else {
    renderSkillDetail(data, at.name, body, skillHandlers, docs);
  }
  // The wiki file whose text is on screen, for the "what you are looking at"
  // chip: the one that can be edited here, when there are two.
  const onScreen = shown.find((f) => typeof f.kb_path === 'string' && f.kb_path
    && docs.get(skillDocKey(f.tier, f.file)) && typeof docs.get(skillDocKey(f.tier, f.file)).content === 'string');
  currentPane.filePath = onScreen ? onScreen.kb_path : null;
  renderViewerContextChip();
}

// A skill changed or a change was undone while the view is open: it is the
// page that claims to say what the skills are, so it follows.
// Debounced: a conversation replayed from the start delivers every change
// it ever announced at once, and that is one refresh, not one each.
// Never over the editor, which is drawn in this pane while it is still the
// Skills view's.
let skillsRefreshTimer = null;
function refreshSkillsIfOpen() {
  if (!currentPane || currentPane.kind !== 'skills') return;
  clearTimeout(skillsRefreshTimer);
  skillsRefreshTimer = setTimeout(() => {
    if (!editorHoldsPane() && currentPane && currentPane.kind === 'skills') loadSkills(currentPane.loc, { quiet: true });
  }, 600);
}

// --- the Schedules section (docs/decisions/0030) --------------------------

function showingSchedules(id) {
  return !!currentPane && currentPane.kind === 'schedules' && (currentPane.scheduleId || null) === (id || null);
}

async function scheduleAction(id, method, suffix, body) {
  let res = null;
  try {
    res = await fetch('/api/schedules/' + encodeURIComponent(id) + suffix, {
      method,
      ...(body ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}),
    });
  } catch { /* reported below */ }
  if (!res) return { ok: false, message: 'Could not reach the server.' };
  if (!res.ok) return { ok: false, message: await responseDetail(res, 'HTTP ' + res.status) };
  return { ok: true };
}

async function afterScheduleAction(id, result) {
  if (result.ok && showingSchedules(id)) await loadSchedules(id, { quiet: true });
  return result;
}

const scheduleHandlers = {
  icon,
  onOpen: (id) => openBackstage('schedules', id),
  onBack: () => openBackstage('schedules', null),
  onClose: closeTasks,
  onRetry: () => openBackstage(
    'schedules', currentPane && currentPane.kind === 'schedules' ? currentPane.scheduleId : null, { push: false }),
  onEnable: async (id, on) => afterScheduleAction(id, await scheduleAction(id, 'POST', '', { enabled: on })),
  onRun: async (id) => afterScheduleAction(id, await scheduleAction(id, 'POST', '/run')),
  onChat: async (conversationId) => {
    openConversation(conversationId);
    goToPane('chat');
    return { ok: false, quiet: true }; // still on this view: the buttons come back
  },
  onDelete: async (id, name) => {
    if (!window.confirm('Delete the schedule "' + name + '"? Its chat stays.')) return { ok: false, quiet: true };
    const result = await scheduleAction(id, 'DELETE', '');
    if (result.ok && showingSchedules(id)) await openBackstage('schedules', null);
    return result;
  },
};

async function loadSchedules(id, opts) {
  const seq = paneSeq;
  if (!(opts && opts.quiet)) backstageLoading('schedules');
  let data;
  try {
    data = await tasksFetch('/api/schedules' + (id ? '/' + encodeURIComponent(id) : ''));
  } catch (e) {
    if (seq !== paneSeq) return;
    renderSchedulesError(backstageBody('schedules'), e && e.message, scheduleHandlers);
    return;
  }
  if (seq !== paneSeq || !showingSchedules(id)) return;
  if (id) renderScheduleDetail(data, backstageBody('schedules'), scheduleHandlers);
  else renderSchedulesView(data, backstageBody('schedules'), scheduleHandlers);
}

// --- the Costs view (static/costs.js, docs/decisions/0031) ---------------
//
// The knobs the server understands live in `costKnobs` and are sent as the
// query string; which measure the chart draws is this page's own, since
// every measure is already in the response.
const COSTS_KNOBS_KEY = 'memory-agent:costs-knobs';
const COSTS_FILTER_NAMES = ['kind', 'model', 'person', 'outcome'];
let costKnobs = {};
let costMetric = 'cost_usd';
let costData = null;
try {
  const saved = JSON.parse(localStorage.getItem(COSTS_KNOBS_KEY) || '{}');
  if (saved && typeof saved === 'object' && !Array.isArray(saved)) {
    ['range', 'bucket', 'group'].forEach((name) => { if (typeof saved[name] === 'string') costKnobs[name] = saved[name]; });
    if (typeof saved.metric === 'string') costMetric = saved.metric;
  }
} catch { /* a damaged value is the default view */ }

// A series keeps its colour while the filters change: slots are handed out
// in the order series are first seen under a grouping, and only reused once
// the grouping has more series than slots.
const costSlots = new Map();
function costSlotFor(group, key) {
  if (!costSlots.has(group)) costSlots.set(group, new Map());
  const slots = costSlots.get(group);
  if (!slots.has(key)) {
    if (slots.size >= 8) slots.clear();
    const taken = new Set(slots.values());
    let slot = 1;
    while (taken.has(slot)) slot += 1;
    slots.set(key, slot);
  }
  return slots.get(key);
}

function showingCosts() {
  return !!currentPane && currentPane.kind === 'costs';
}

function saveCostKnobs() {
  const { range, bucket, group } = costKnobs;
  try { localStorage.setItem(COSTS_KNOBS_KEY, JSON.stringify({ range, bucket, group, metric: costMetric })); } catch { /* private mode */ }
}

const costHandlers = {
  icon,
  get metric() { return costMetric; },
  slotFor: costSlotFor,
  onClose: closeTasks,
  onRetry: () => loadCosts(),
  onMetric: (metric) => {
    costMetric = metric;
    saveCostKnobs();
    if (costData && showingCosts()) renderCostsView(costData, backstageBody('costs'), costHandlers);
  },
  onChange: (patch) => {
    costKnobs = { ...costKnobs, ...patch };
    Object.keys(costKnobs).forEach((name) => { if (costKnobs[name] === null || costKnobs[name] === '') delete costKnobs[name]; });
    saveCostKnobs();
    loadCosts({ quiet: true });
  },
  onOpenChat: (id) => {
    if (id !== activeConversationId) openConversation(id);
    goToPane('chat');
  },
};

// Two quick knob changes are two requests, and the first may answer last.
let costLoads = 0;

async function loadCosts(opts) {
  const seq = paneSeq;
  const load = ++costLoads;
  const quiet = opts && opts.quiet && costData;
  // A refetch keeps the frame: the old figures dim until the new ones land.
  if (quiet) backstageBody('costs').classList.add('is-loading');
  else backstageLoading('costs');
  const params = new URLSearchParams();
  ['range', 'bucket', 'group', 'from', 'to', ...COSTS_FILTER_NAMES].forEach((name) => {
    if (typeof costKnobs[name] === 'string') params.set(name, costKnobs[name]);
  });
  let data;
  try {
    data = await tasksFetch('/api/costs/explore?' + params.toString());
  } catch (e) {
    if (seq !== paneSeq || load !== costLoads || !showingCosts()) return;
    costData = null;
    const body = backstageBody('costs');
    body.classList.remove('is-loading');
    renderCostsError(body, e && e.message, costHandlers);
    return;
  }
  if (seq !== paneSeq || load !== costLoads || !showingCosts()) return;
  // Dates the server did not take are not kept: sent again with every later
  // knob, they would switch the period by themselves on the day they became
  // valid.
  if ((costKnobs.from || costKnobs.to) && !(data && data.params && data.params.range === 'custom')) {
    delete costKnobs.from;
    delete costKnobs.to;
  }
  costData = data;
  const body = backstageBody('costs');
  body.classList.remove('is-loading');
  renderCostsView(data, body, costHandlers);
}

openTasksBtn.addEventListener('click', (e) => {
  e.preventDefault();
  openBackstage(lastBackstageSection(), null);
  goToArticleOnMobile();
});

window.addEventListener('popstate', () => {
  // push:false, or Back would push the entry it just popped and the button
  // would stop making progress.
  if (editorDirty()) {
    const staying = editing.returnTo;
    if (!leaveEditor()) {
      // Back was refused, but the URL has already moved: put it back.
      history.pushState({}, '', locationUrl(staying));
      return;
    }
  }
  const tableAt = tablesRouteFromUrl();
  if (tableAt) { openTables(tableAt.name, tableAt.row, { push: false }); return; }
  const siteAt = sitesRouteFromUrl();
  if (siteAt) { openSites(siteAt.name, { push: false }); return; }
  const backstageAt = backstageRouteFromUrl();
  if (backstageAt) { openBackstage(backstageAt.section, backstageAt.id, { push: false, loc: backstageAt.loc }); return; }
  openKbPath(initialKbPathFromUrl() || '', { push: false });
});

// --- linking a KB path mentioned in a reply -----------------------------
//
// Heuristic and deliberately simple: a reply is linkified against whatever
// the tree already knows about, once the turn finishes. Walks text nodes
// rather than rewriting a paragraph's full content, because a `.body` now
// holds real markdown-rendered HTML (bold, code, links, lists) that a
// textContent rebuild would silently discard - only the matched text node
// itself is replaced, everything around it is untouched. Built with DOM
// nodes rather than string-and-innerHTML, so this cannot itself become an
// injection vector no matter what text the agent wrote.
function kbLinkTo(path, text) {
  const a = document.createElement('a');
  a.href = '#';
  a.textContent = text;
  // openKbPath, not openInPane: that one is for the agent's own writes, and
  // over unsaved text it says the agent changed the page and opens nothing.
  a.onclick = (e) => { e.preventDefault(); openKbPath(path); goToArticleOnMobile(); };
  return a;
}

// A tool line's argument, when the whole of it names a page the tree knows:
// `read memory/wiki/x.md` opens x.md. Whole text only, so a search pattern or
// a shell command that merely mentions a path stays text.
function linkifyToolArgs(args) {
  if (args.querySelector('a')) return;
  const path = normaliseKbPath(args.textContent.trim());
  if (!knownKbFiles.has(path)) return;
  args.replaceChildren(kbLinkTo(path, args.textContent));
}

function linkifyKbPaths(container) {
  if (!knownKbFiles.size) return;
  container.querySelectorAll('.tool .args').forEach(linkifyToolArgs);
  // A path in backticks is how the agent most often names a file, and the
  // walker below rightly refuses code - so a code span whose WHOLE text is
  // a known file (after the same normalisation links get) becomes a link
  // around the code. Never inside <pre>: a block is source, not a mention.
  container.querySelectorAll('.body code').forEach((code) => {
    if (code.closest('pre') || code.closest('a')) return;
    const path = normaliseKbPath(code.textContent.trim());
    if (!knownKbFiles.has(path)) return;
    const a = kbLinkTo(path, '');
    code.replaceWith(a);
    a.appendChild(code);
  });
  container.querySelectorAll('.body').forEach((body) => {
    const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        // Never relink an existing link, and never touch code - a path
        // mentioned inside a code span/block is source text, not prose.
        for (let a = node.parentNode; a && a !== body; a = a.parentNode) {
          if (a.nodeName === 'A' || a.nodeName === 'CODE' || a.nodeName === 'PRE') {
            return NodeFilter.FILTER_REJECT;
          }
        }
        return NodeFilter.FILTER_ACCEPT;
      },
    });
    const nodes = [];
    let node;
    while ((node = walker.nextNode())) nodes.push(node);

    for (const textNode of nodes) {
      const text = textNode.nodeValue;
      const matches = [];
      for (const path of knownKbFiles) {
        // The prefixed forms first, so the longest match wins the overlap
        // check below and `memory/wiki/x.md` links whole, not from `wiki/`.
        for (const form of ['/mnt/kb/memory/' + path, 'memory/' + path, path]) {
          let idx = text.indexOf(form);
          while (idx !== -1) {
            matches.push({ idx, len: form.length, path });
            idx = text.indexOf(form, idx + form.length);
          }
        }
      }
      if (!matches.length) continue;
      matches.sort((a, b) => a.idx - b.idx || b.len - a.len);
      const kept = [];
      let cursor = -1;
      for (const m of matches) {
        if (m.idx < cursor) continue;
        kept.push(m);
        cursor = m.idx + m.len;
      }
      const frag = document.createDocumentFragment();
      let pos = 0;
      for (const m of kept) {
        if (m.idx > pos) frag.appendChild(document.createTextNode(text.slice(pos, m.idx)));
        frag.appendChild(kbLinkTo(m.path, text.slice(m.idx, m.idx + m.len)));
        pos = m.idx + m.len;
      }
      if (pos < text.length) frag.appendChild(document.createTextNode(text.slice(pos)));
      textNode.replaceWith(frag);
    }
  });
}

// --- attachments: composer preview, and the sent chip/thumbnail --------

// Images keep the vision path (inlined as content blocks); everything else is
// written to the agent's scratch directory and referenced by path. Splitting
// on the browser's own type is enough - the server does not care which list a
// thing arrived in beyond that.
function isImage(file) { return (file.type || '').startsWith('image/'); }

function readBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error('could not read ' + file.name));
    reader.onload = (ev) => {
      const dataUrl = ev.target.result;
      resolve({ dataUrl, base64: dataUrl.slice(dataUrl.indexOf(',') + 1) });
    };
    reader.readAsDataURL(file);
  });
}

async function acceptFile(file) {
  if (file.size > MAX_FILE_BYTES) {
    hint.textContent = file.name + ' is ' + humanSize(file.size) + ' — the limit is ' + humanSize(MAX_FILE_BYTES) + '.';
    return;
  }
  const { dataUrl, base64 } = await readBase64(file);
  if (isImage(file)) addImagePreview(dataUrl, file.type, base64);
  else addFilePreview(file.name, file.size, base64);
}

function addFilePreview(name, size, base64) {
  const entry = { name, size, base64 };
  pendingFiles.push(entry);

  const chip = el('div', 'file-chip');
  chip.appendChild(icon('attach_file'));
  chip.appendChild(el('span', 'name', name));
  chip.appendChild(el('span', 'size', humanSize(size)));
  const btn = closeButton('Remove attachment');
  btn.onclick = () => {
    const i = pendingFiles.indexOf(entry);
    if (i !== -1) pendingFiles.splice(i, 1);
    chip.remove();
  };
  chip.appendChild(btn);
  previews.appendChild(chip);
}

function addImagePreview(dataUrl, mediaType, base64) {
  const idx = pendingImages.length;
  pendingImages.push({ dataUrl, mediaType, base64 });

  const entry = pendingImages[pendingImages.length - 1];
  const thumb = document.createElement('div');
  thumb.className = 'img-thumb';
  const img = document.createElement('img');
  img.src = dataUrl;
  const btn = closeButton('Remove image');
  btn.onclick = () => {
    const i = pendingImages.indexOf(entry);
    if (i !== -1) pendingImages.splice(i, 1);
    thumb.remove();
  };
  thumb.appendChild(img);
  thumb.appendChild(btn);
  previews.appendChild(thumb);
}

// A base64 payload the browser already holds, as a data: URL - so viewing
// what you just attached costs no round-trip, and works even before the
// turn has a server-known upload URL.
function dataUrlFor(name, base64) {
  const ext = extOf(name);
  const mediaType = UPLOAD_IMAGE_EXT.has(ext) ? 'image/' + ext.slice(1) : 'application/octet-stream';
  return 'data:' + mediaType + ';base64,' + base64;
}

input.addEventListener('paste', (e) => {
  const items = e.clipboardData && e.clipboardData.items;
  if (!items) return;
  for (const item of items) {
    // 'string' items are the text being pasted; only files are attachments,
    // otherwise pasting ordinary text would be swallowed by preventDefault.
    if (item.kind !== 'file') continue;
    const file = item.getAsFile();
    if (!file) continue;
    e.preventDefault();
    acceptFile(file);
  }
});

document.getElementById('attach').addEventListener('click', () => filepicker.click());
filepicker.addEventListener('change', () => {
  for (const file of filepicker.files) acceptFile(file);
  // Reset, or picking the same file twice in a row fires no change event.
  filepicker.value = '';
});

// Drag-and-drop onto the composer. dragover must be cancelled or the browser
// navigates away to the dropped file, losing the conversation.
for (const type of ['dragenter', 'dragover']) {
  form.addEventListener(type, (e) => { e.preventDefault(); form.classList.add('dragover'); });
}
form.addEventListener('dragleave', (e) => {
  if (e.target === form) form.classList.remove('dragover');
});
form.addEventListener('drop', (e) => {
  e.preventDefault();
  form.classList.remove('dragover');
  for (const file of e.dataTransfer.files) acceptFile(file);
});

function addMessage(role, cls, who) {
  const wrap = el('div', 'msg ' + (cls || ''));
  const roleEl = el('div', 'role', who ? '' : role);
  if (who) {
    // A speaker name in a household-shared conversation: shown for a
    // message from someone other than the viewer, or an answer/decision made
    // by someone other than who was asked. See docs/decisions/0017.
    roleEl.appendChild(el('span', 'who', who));
  }
  wrap.appendChild(roleEl);
  const body = el('div', 'body', '');
  wrap.appendChild(body);
  chatLog.appendChild(wrap);
  scroll();
  return { wrap, body };
}

// --- the conversation: one persistent stream, many turns over its life ----
//
// A conversation is household-shared and long-lived (docs/decisions/0017),
// so unlike the old per-turn stream(), there is exactly ONE EventSource per
// open conversation, and it is never closed except by switching to another
// conversation. Turn boundaries within that one stream are detected from the
// events themselves: a `user_message` whose turn_id differs from the current
// one starts a fresh agent bubble (a NEW turn); one with the SAME turn_id is
// an injected follow-up into the turn already running - see
// app/agent.py's _input_stream. `turn_done`/`turn_failed` end it.

function freshTurnUI(turnId) {
  return {
    turnId, finished: false, stopped: false,
    msg: null, working: null, tick: null,
    toolLines: new Map(),   // tool_use id -> its .tool div - turn-scoped: a
                             // tool_result can land long after its run closed
    toolTargets: new Map(), // tool_use id -> its {kind, path}, if any
    forms: new Map(),       // request_id -> the ask/permission element
    agents: new Map(),      // agent key -> its <details> container
    lastAgentType: '',
    // currentBody/currentActivity: which of the turn's several blocks is
    // receiving new content right now. Exactly one is non-null at a time;
    // opening one closes the other, which is what keeps prose and activity
    // in true chronological order instead of two segregated columns.
    currentBody: null,      // the <div class="body"> currently receiving prose
    currentActivity: null,  // the <details class="activity"> currently open
    thought: null, todos: null, // reset on every new activity run - see below
    currentRaw: '',          // raw markdown source accumulated for currentBody
    newParaNext: true,      // insert a paragraph break before the next chunk
    hasTextDelta: false,    // true once the CLI streams at least one token
    unread: new Map(),      // message_uuid -> bubble of an injected message the
                            // agent has not read yet - see markUnread
  };
}

// The most recent "you" (or someone else's) message bubble, so a following
// `attachment` event has somewhere to put its chip. Attachments only ever
// follow the ONE user_message that started a fresh turn - an injected
// message cannot carry them (app/main.py refuses that combination) - so
// "most recent" is unambiguous.
let lastYouBubble = null; // {wrap, body, filesBox}

function ensureTurnUI(turnId) {
  if (turnUI && turnUI.turnId === turnId) return turnUI;
  turnUI = freshTurnUI(turnId);
  return turnUI;
}

function updateStopButton() {
  stopBtn.hidden = !(turnUI && !turnUI.finished);
}

function formatElapsed(seconds) {
  // Never negative, for a device whose clock is behind the server's.
  const s = Math.max(0, Math.round(seconds));
  return s < 60 ? s + 's' : Math.floor(s / 60) + 'm ' + (s % 60) + 's';
}

// `startedAt` is the server's start time in ms: a page that joins partway, by
// switching back or reloading, shows how long the turn has really been running.
function startAgentBubble(startedAt) {
  const msg = addMessage('agent', '');
  turnUI.msg = msg;
  // How a signal, flag or reflection that lands after the turn finished -
  // possibly long after, on a later visit - finds the turn it is about.
  msg.wrap.dataset.turnId = turnUI.turnId;
  // Pulsing indicator, with the elapsed time beside it. It stays for the
  // WHOLE turn and is removed only when it reaches a terminal state.
  //
  // It used to be removed on the first token instead, which read as
  // "finished" for the rest of the turn: after one sentence like "Reading
  // the CSV now." there could be minutes of real work - a long tool call, a
  // subagent, a long stretch of thinking - with nothing on screen moving.
  // The elapsed clock is the other half: it distinguishes "slow" from "hung"
  // without anyone having to guess.
  const working = el('div', 'working');
  const dots = el('div', 'thinking');
  for (let i = 0; i < 3; i++) dots.appendChild(el('span'));
  working.appendChild(dots);
  const elapsed = el('span', 'elapsed', '');
  working.appendChild(elapsed);
  msg.wrap.appendChild(working);
  turnUI.working = working;
  // The bubble addMessage() just built already has one <div class="body"> at
  // index 1 - reuse it for the turn's first stretch of prose rather than
  // creating a second one. A turn that never produces text before its first
  // tool call leaves it empty, which app.css hides (`.msg .body:empty`).
  turnUI.currentBody = msg.body;
  turnUI.currentRaw = '';
  const showElapsed = () => {
    elapsed.textContent = formatElapsed((Date.now() - startedAt) / 1000);
  };
  showElapsed();
  turnUI.tick = setInterval(showElapsed, 1000);
  updateStopButton();
}

// A message sent mid-turn waits in the CLI until the agent's current step
// ends, which can be a whole reply. Until `user_message_read` says the agent
// has taken it in, it is drawn as unread at the bottom of the log - true, and
// it keeps the reply still streaming above it from reading as an answer to it.
function markUnread(wrap, messageUuid) {
  wrap.classList.add('unread');
  wrap.appendChild(el('div', 'unread-note', 'Waiting: the agent will read this when it finishes its current step'));
  turnUI.unread.set(messageUuid, wrap);
  keepUnreadLast();
}

// Unread messages stay below everything else, including an agent bubble a
// read message just opened.
function keepUnreadLast() {
  for (const wrap of turnUI.unread.values()) chatLog.appendChild(wrap);
  scroll();
}

// A turn that ended without reading an injected message never answered it -
// stopped, timed out, or failed - and the bubble says so rather than
// sitting there looking like it is still on its way.
function settleUnread(ui) {
  for (const wrap of ui.unread.values()) {
    wrap.classList.remove('unread');
    wrap.classList.add('unanswered');
    const note = wrap.querySelector(':scope > .unread-note');
    if (note) note.textContent = 'Not answered: the turn ended before the agent read this';
  }
  ui.unread.clear();
}

// Once a message is placed where the agent read it (or where it arrived, for
// a conversation logged before message_uuid existed), everything the agent
// says next was said after it - often in answer to it. So the turn carries on in a NEW agent bubble below
// the message rather than back-filling the one above it, which used to leave
// the person's message at the very bottom, under the reply to it.
//
// The bubbles share one turnUI (one turn, one savepoint, one Stop), and each
// carries data-turn-id so turnWrap can find the turn's LAST one for the
// Revert/Flag actions and status lines. A bubble that had said nothing yet is
// moved below the message instead of being left behind as an empty shell.
function continueAgentBubble(userWrap) {
  if (!turnUI || !turnUI.msg || turnUI.finished) return;
  const prev = turnUI.msg.wrap;
  const said = [...prev.children].some((c) =>
    !c.classList.contains('role') && c !== turnUI.working
    && !c.classList.contains('turn-status')
    && !(c.classList.contains('body') && !c.textContent.trim() && !c.children.length));
  if (!said) {
    chatLog.insertBefore(prev, userWrap.nextSibling);
    turnUI.currentActivity = null;
    turnUI.newParaNext = true;
    scroll();
    return;
  }
  linkifyKbPaths(prev);
  const msg = addMessage('agent', '');
  msg.wrap.dataset.turnId = turnUI.turnId;
  if (turnUI.working) msg.wrap.appendChild(turnUI.working); // moves it
  // A status line drawn mid-turn (a failed savepoint) qualifies the whole
  // turn, so it follows the turn's last bubble, as finishTurn expects.
  const status = prev.querySelector(':scope > .turn-status');
  if (status) msg.wrap.appendChild(status);
  turnUI.msg = msg;
  turnUI.currentBody = msg.body;
  turnUI.currentActivity = null;
  turnUI.currentRaw = '';
  turnUI.newParaNext = false;
  turnUI.thought = null;
  turnUI.todos = null;
  scroll();
}

function appendText(raw) {
  if (!turnUI || !turnUI.msg) return;
  if (!turnUI.currentBody) {
    // Prose resuming after a run of tool activity: open a fresh bubble BELOW
    // it rather than back-filling the one the run interrupted. This is the
    // whole point - the answer ends up at the bottom, where the reader
    // already is, instead of above everything the turn did to produce it.
    turnUI.currentBody = el('div', 'body', '');
    turnUI.msg.wrap.insertBefore(turnUI.currentBody, turnUI.working);
    turnUI.currentActivity = null;
    turnUI.currentRaw = '';
    turnUI.newParaNext = false;
  }
  const text = raw.replace(/\\n/g, '\n');
  if (turnUI.newParaNext) {
    if (turnUI.currentRaw) turnUI.currentRaw += '\n\n';
    turnUI.newParaNext = false;
  }
  turnUI.currentRaw += text;
  // Full re-parse on every chunk, not an append: marked needs the whole
  // markdown source to get block structure (lists, code fences, bold) right,
  // not just the newest fragment. sanitizeRenderedLinks/wireRelativeKbLinks
  // must re-run here too - each innerHTML replace wipes their prior work.
  renderMarkdownInto(turnUI.currentBody, turnUI.currentRaw);
  scroll();
}

// Structured events carry a JSON payload; text ones stay raw strings.
const parse = (e) => { try { return JSON.parse(e.data); } catch { return null; } };

// The run of steps currently receiving tool/thinking/subagent/todo activity.
// Opening one ends the current prose bubble (see appendText) and resets
// thought/todos, which are per-run rather than per-turn: thinking or a plan
// update that resumes after a stretch of prose belongs to a NEW collapsed
// run, not a backfill of one already closed.
function activitySteps() {
  if (!turnUI.currentActivity) {
    const d = el('details', 'activity');
    d.appendChild(el('summary', '', ''));
    d.appendChild(el('div', 'steps'));
    turnUI.msg.wrap.insertBefore(d, turnUI.working);
    turnUI.currentActivity = d;
    turnUI.currentBody = null;
    turnUI.thought = null;
    turnUI.todos = null;
  }
  return turnUI.currentActivity.querySelector('.steps');
}

function summariseActivity(label) {
  const d = turnUI.currentActivity;
  if (!d) return;
  const n = d.querySelector('.steps').children.length;
  d.querySelector('summary').textContent =
    n + (n === 1 ? ' step' : ' steps') + (label ? ' — ' + label : '');
}

// Insert into the current turn's message, keeping the working indicator last
// so it always sits below the newest thing that happened rather than above.
// `into` bypasses the activity run entirely - used only to nest a tool call
// or thought INSIDE a subagent's own box, which stays flat internally rather
// than growing its own collapsed sub-runs.
function insert(node, into, label) {
  if (!turnUI || !turnUI.msg) return;
  if (into) { into.appendChild(node); scroll(); return; }
  activitySteps().appendChild(node);
  summariseActivity(label);
  scroll();
}

// Some things must stay visible without anyone expanding a run: a question
// or permission request needs a click, and burying it behind a disclosure
// could strand the turn waiting on an answer nobody sees. These are appended
// as top-level siblings and close whatever activity run was open, so the
// next tool call (or piece of prose) starts fresh below them.
function insertTop(node) {
  if (!turnUI || !turnUI.msg) return;
  turnUI.currentActivity = null;
  turnUI.msg.wrap.insertBefore(node, turnUI.working);
  scroll();
}

// Subagent output must never land in the reply, which is why the server tags
// it. Containers are keyed by whatever tag the event carries: agent_start
// reports the SDK's agent id while message events report the Task call's
// tool_use id, and those are different identifiers, so with several subagents
// running at once attribution between blocks can be wrong. What cannot go
// wrong is subagent text reaching the main paragraph. Turn-scoped like
// toolLines, not per-run: a subagent's box must stay findable by key across
// however many activity runs the turn ends up split into.
function agentBox(key) {
  if (!turnUI || !key) return null;
  if (!turnUI.agents.has(key)) {
    const label = 'subagent' + (turnUI.lastAgentType ? ': ' + turnUI.lastAgentType : '');
    const d = el('details', 'subagent');
    d.appendChild(el('summary', '', label + ' — working'));
    insert(d, null, label);
    turnUI.agents.set(key, d);
  }
  return turnUI.agents.get(key);
}

function displayNameFor(email) {
  if (!email) return 'Someone';
  const local = email.split('@')[0];
  return local.charAt(0).toUpperCase() + local.slice(1);
}

// Close out a turn whose terminal event never arrived. Not finishTurn: there
// is no outcome to report and nothing reliable to revert to, so this only
// stops the clock and says the turn ended.
function retireTurn(ui) {
  ui.finished = true;
  settleUnread(ui);
  clearInterval(ui.tick);
  if (ui.working) ui.working.remove();
  if (ui.msg) ui.msg.wrap.appendChild(el('div', 'body err', 'this turn was interrupted'));
}

// Which app a logged chat happened in, and which account there if it was said
// (app/outside.py). Text for `textContent`; both are what the caller sent.
const OUTSIDE_APPS = new Map([['claude.ai', 'claude.ai'], ['claude-code', 'Claude Code'], ['claude', 'Claude']]);
function outsideLabel(d) {
  const app = OUTSIDE_APPS.get(d.source) || String(d.source || 'another app');
  return d.account ? app + ' (' + d.account + ')' : app;
}

function finishTurn(d, failed) {
  // Idempotent, and stale-guarded: a duplicate `turn_done`/`turn_failed`
  // (a replay overlapping the live tail) or one for a turn that is no longer
  // the current one must not touch a bubble that already finished, or worse,
  // the WRONG bubble.
  if (!d || !turnUI || turnUI.turnId !== d.turn_id || turnUI.finished) return;
  turnUI.finished = true;
  settleUnread(turnUI);
  clearInterval(turnUI.tick);
  if (turnUI.working) turnUI.working.remove();
  if (failed) {
    turnUI.msg.wrap.appendChild(el('div', 'body err', d.error || 'the turn failed'));
  }
  // Where the clock was. Turns stopped before `stopped` was sent say so only
  // through their `status` event, and without a time.
  if (d.stopped || turnUI.stopped) {
    turnUI.msg.wrap.appendChild(el('div', 'stopped-note',
      d.stopped ? 'Stopped after ' + formatElapsed(d.seconds) : 'Stopped'));
  }
  linkifyKbPaths(turnUI.msg.wrap);
  // It ran in another Claude app and was logged here. There is no agent of
  // ours to flag. If it only talked there is nothing to revert either; if it
  // wrote to this wiki (`wrote`), the app took a savepoint first, and Revert
  // is what the household has over a model it was not watching
  // (app/outside_writes.py, docs/decisions/0034).
  if (d.outside) {
    const role = turnUI.msg.wrap.querySelector(':scope > .role');
    if (role) role.textContent = 'Claude'; // not this household's agent
    if (d.no_reply) turnUI.msg.wrap.appendChild(el('div', 'stopped-note', 'No reply was logged'));
    turnUI.msg.wrap.appendChild(el('div', 'stopped-note',
      (d.unlogged ? 'Written from ' : 'Logged from ') + outsideLabel(d)));
    if (d.wrote) {
      const actions = el('div', 'turn-actions');
      actions.appendChild(revertButton(d.turn_id));
      turnUI.msg.wrap.appendChild(actions);
    }
    updateStopButton();
    scroll();
    return;
  }
  // Every turn is wrapped in a TigerFS savepoint, so reverting is atomic —
  // and the undo is itself reversible.
  const btn = revertButton(d.turn_id);
  const actions = el('div', 'turn-actions');
  actions.appendChild(btn);
  actions.appendChild(flagButton(d.turn_id));
  turnUI.msg.wrap.appendChild(actions);
  // A status line drawn mid-turn (a failed savepoint) belongs under the
  // finished turn, not above its reply.
  const status = turnUI.msg.wrap.querySelector(':scope > .turn-status');
  if (status) turnUI.msg.wrap.appendChild(status);
  updateStopButton();
  scroll();
}

// --- reverting, which can reach further than the turn it is on ---------
//
// A savepoint is the whole wiki at the moment a turn started, so reverting
// an older turn also undoes every turn after it - anyone's. The server
// refuses (409 with `later`) until the request names exactly those turns,
// and this is where a person sees them first.

function laterTurnLabel(t) {
  const label = laterTurnName(t);
  // Its savepoint failed: the reset undoes it all the same, and nothing in
  // the revert history names it, so it says so (docs/decisions/0003).
  return t.no_savepoint ? label + ' (no savepoint was saved for this turn)' : label;
}

function laterTurnName(t) {
  if (t.kind === 'reflection') return 'A reflection (the agent editing its own skills)';
  if (t.kind === 'laptop') return 'A Claude Code session editing the wiki directly';
  if (t.kind === 'mcp') return 'A turn from a connected app (MCP)';
  if (t.kind !== 'turn') return 'Savepoint ' + t.savepoint;
  const when = t.when ? new Date(t.when).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : '';
  const where = t.conversation ? ' in “' + t.conversation + '”' : '';
  return (t.who || 'Someone') + (when ? ', ' + when : '') + where + (t.text ? ': “' + t.text + '”' : '');
}

async function postRevert(turnId, confirm) {
  const r = await fetch('/api/turns/' + turnId + '/revert', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(confirm ? { confirm } : {}),
  });
  let body = {};
  try { body = await r.json(); } catch {}
  return { r, body };
}

function revertButton(turnId) {
  const btn = el('button', 'revert', 'Revert this turn');
  const done = (r, body) => {
    btn.textContent = r.ok ? 'Reverted' : 'Revert failed';
    if (r.ok && body.signal_bead) statusLine(turnId, 'revert', 'Revert filed ' + body.signal_bead);
    if (!r.ok) {
      btn.disabled = false;
      if (r.status === 404) statusLine(turnId, 'revert', 'Could not revert: this turn is no longer on record');
      else if (body.detail) statusLine(turnId, 'revert', 'Could not revert: ' + body.detail);
    }
  };
  btn.onclick = async () => {
    btn.disabled = true;
    if (!(await confirmRevert(turnId))) { btn.disabled = false; return; }
    btn.textContent = 'Reverting…';
    const { r, body } = await postRevert(turnId);
    if (r.status !== 409 || !Array.isArray(body.later)) { done(r, body); return; }

    // Nothing has changed yet. Show what else would go, and ask.
    btn.textContent = 'Revert this turn';
    const box = el('div', 'revert-confirm');
    box.appendChild(el('div', 'verdict',
      'Reverting this turn puts the whole wiki back to how it was when this turn started, ' +
      'so it also undoes ' + (body.later.length === 1 ? 'this later turn:' : 'these ' + body.later.length + ' later turns:')));
    const list = el('ul');
    for (const t of body.later) list.appendChild(el('li', '', laterTurnLabel(t)));
    box.appendChild(list);
    if (body.unlisted) box.appendChild(el('div', 'verdict', body.unlisted));
    const go = el('button', 'revert danger', body.later.length === 1 ? 'Revert both' : 'Revert all of these');
    const cancel = el('button', 'revert', 'Cancel');
    const row = el('div', 'turn-actions');
    row.append(go, cancel);
    box.appendChild(row);
    cancel.onclick = () => { box.remove(); btn.disabled = false; };
    go.onclick = async () => {
      go.disabled = true; cancel.disabled = true;
      btn.textContent = 'Reverting…';
      const again = await postRevert(turnId, body.later.map((t) => t.savepoint));
      box.remove();
      // A turn that started since the list was drawn changes the list; the
      // server refuses rather than sweep it in, so ask again.
      if (again.r.status === 409 && Array.isArray(again.body.later)) { btn.disabled = false; btn.click(); return; }
      done(again.r, again.body);
    };
    (btn.closest('.turn-actions') || btn).after(box);
    scroll();
  };
  return btn;
}

// --- after the turn: flag, signal beads, reflection -------------------
//
// Everything here can arrive after `turn_done`, and on a later visit, as a
// replay - so it finds its turn by id rather than through turnUI, which by
// then belongs to some other turn.

// The LAST bubble of the turn: one with an injected message has several
// (continueAgentBubble), and its actions and status lines go under the end.
function turnWrap(turnId) {
  const all = chatLog.querySelectorAll(`.msg[data-turn-id="${CSS.escape(turnId)}"]`);
  return all.length ? all[all.length - 1] : null;
}

function turnStatusBox(turnId) {
  const wrap = turnWrap(turnId);
  if (!wrap) return null;
  let box = wrap.querySelector(':scope > .turn-status');
  if (!box) { box = el('div', 'turn-status'); wrap.appendChild(box); }
  return box;
}

// One line per key, rewritten in place: "Reflecting…" becomes the result
// rather than gaining a second line beneath it.
function statusLine(turnId, key, text) {
  const box = turnStatusBox(turnId);
  if (!box) return null;
  let line = box.querySelector(`:scope > [data-key="${key}"]`);
  if (!line) { line = el('div', 'status-line'); line.dataset.key = key; box.appendChild(line); }
  line.textContent = text;
  scroll();
  return line;
}

// A flag is "that was wrong" with nothing to roll back - the common case,
// since a wrong answer or a dead link writes no file. The note goes to the
// reflection directly, so nobody has to say it again in the thread.
function flagButton(turnId) {
  const btn = el('button', 'revert flag', 'Flag');
  btn.title = 'Tell the agent this reply was wrong, without reverting anything';
  btn.onclick = () => {
    btn.hidden = true;
    const form = el('form', 'flag-form');
    const input = el('textarea');
    input.rows = 2;
    input.maxLength = 2000;
    input.placeholder = 'What was wrong? (optional - reflection reads this)';
    const send = el('button', 'revert', 'Send flag');
    send.type = 'submit';
    const cancel = el('button', 'revert', 'Cancel');
    cancel.type = 'button';
    cancel.onclick = () => { form.remove(); btn.hidden = false; };
    const row = el('div', 'turn-actions');
    row.append(send, cancel);
    form.append(input, row);
    form.onsubmit = async (e) => {
      e.preventDefault();
      send.disabled = true; cancel.disabled = true; input.disabled = true;
      let detail = '';
      try {
        const r = await fetch('/api/turns/' + turnId + '/flag', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ note: input.value }),
        });
        if (r.ok) { form.remove(); btn.hidden = false; btn.disabled = true; btn.textContent = 'Flagged'; return; }
        try { detail = (await r.json()).detail || ''; } catch {}
        if (r.status === 404) detail = 'this turn is too old to flag';
      } catch (err) { detail = String(err && err.message || err); }
      send.disabled = false; cancel.disabled = false; input.disabled = false;
      statusLine(turnId, 'flag-error', 'Could not flag: ' + (detail || 'unknown error'));
    };
    // Below the button row, full width - inside it the box was squeezed
    // beside Revert.
    (btn.closest('.turn-actions') || btn).after(form);
    input.focus();
  };
  return btn;
}

// --- messages waiting for the agent ---------------------------------------

function queuedWrap(queueId) {
  return chatLog.querySelector(`.msg.queued[data-queue-id="${CSS.escape(String(queueId))}"]`);
}

// Put a message's text back in the composer - only into an empty box, so
// recovering one message never destroys a newer one being typed (the same
// rule as the failed-send path in the submit handler).
function putBackInComposer(text) {
  if (!text || input.value) return false;
  input.value = text;
  resizeTextarea();
  input.focus();
  return true;
}

// "your turn" to the person whose turn it is, their name to everyone else:
// the event is shared, so only the viewer's page can tell which.
function waitingText(d) {
  if (d.waiting_kind === 'turn_elsewhere' && d.waiting_actor) {
    return (d.waiting_actor === myEmail ? 'your' : displayNameFor(d.waiting_actor) + "'s")
      + ' turn in another conversation';
  }
  return d.waiting_for || 'the agent';
}

function drawQueued(d) {
  if (queuedWrap(d.queue_id)) return;
  const isMe = d.actor === myEmail;
  const { wrap, body } = addMessage(isMe ? 'you' : 'them', (isMe ? 'me' : 'other') + ' queued',
                                     isMe ? null : displayNameFor(d.actor));
  wrap.dataset.queueId = d.queue_id;
  // A decision's text was composed by the app from a card; cancelled or
  // dropped, the card is where it goes back to, not the composer.
  wrap.dataset.text = d.decision ? '' : (d.text || '');
  if (d.text) body.appendChild(el('p', '', d.text));
  const notes = [];
  if (d.images) notes.push('image attached');
  for (const name of d.files || []) notes.push(name);
  for (const note of notes) body.appendChild(el('div', 'msg-images-note', note));

  const bar = el('div', 'queue-status');
  bar.appendChild(el('span', 'queue-label', 'Queued · waiting for ' + waitingText(d)));
  const cancel = el('button', 'queue-action', 'Cancel');
  cancel.type = 'button';
  cancel.addEventListener('click', async () => {
    cancel.disabled = true;
    try {
      const r = await fetch('/api/conversations/' + encodeURIComponent(activeConversationId)
                            + '/queue/' + encodeURIComponent(d.queue_id), { method: 'DELETE' });
      // 409: it started (or someone else cancelled it) in the meantime; the
      // stream is about to say which, so the button just stays disabled.
      if (r.ok && isMe && !d.decision) putBackInComposer((await r.json()).text);
    } catch {
      cancel.disabled = false;
    }
  });
  bar.appendChild(cancel);
  wrap.appendChild(bar);
  scroll();
}

function settleQueued(queueId, label, offerResend) {
  const wrap = queuedWrap(queueId);
  if (!wrap) return;
  wrap.classList.remove('started');
  wrap.classList.add('settled');
  const bar = wrap.querySelector('.queue-status');
  if (!bar) return;
  bar.querySelector('.queue-label').textContent = label;
  bar.querySelector('.queue-action')?.remove();
  if (offerResend && wrap.classList.contains('me') && wrap.dataset.text) {
    const again = el('button', 'queue-action', 'Put back in composer');
    again.type = 'button';
    again.addEventListener('click', () => { if (putBackInComposer(wrap.dataset.text)) again.remove(); });
    bar.appendChild(again);
  }
}

function reflectionText(d) {
  // A review is a reflection on a turn that went well (agent.review_turn):
  // same machinery, different question, so it says which it is.
  const what = d.review ? 'Review' : 'Reflection';
  switch (d.state) {
    case 'started':
      return d.review ? 'Reviewing this turn for something worth keeping…'
        : 'Reflecting on this turn…';
    case 'waiting': return what + ' waiting' + (d.reason ? ': ' + d.reason : '…');
    case 'skipped': return what + ' skipped' + (d.reason ? ': ' + d.reason : '');
    // A message paused it (agent.preempt_reflection); what it had already
    // changed is kept, and it carries on once nothing is waiting.
    case 'paused':
      return what + ' paused for a message'
        + (d.summary && d.summary.length ? ' — kept: ' + d.summary.join('; ') : '')
        + '; it will carry on later';
    case 'resumed': return what + ' resumed…';
    case 'failed': return what + ' failed' + (d.error ? ': ' + d.error : '');
    case 'done':
      if (d.summary && d.summary.length) return what + ' changed ' + d.summary.join('; ');
      if (d.guide_gap) return what + ': no skill change; filed a guide-gap bead for a human';
      return d.review ? 'Review: nothing worth keeping' : 'Reflection: no changes';
    default: return what + ': ' + String(d.state || '');
  }
}

// What the reflection did, kept in the conversation log so it is still here
// on a later visit (the reflection turn's own buffer is evicted). Same
// collapsed-run look as in-turn activity; a failed step forces it open.
function reflectionTrace(turnId, trace) {
  const box = turnStatusBox(turnId);
  if (!box || !trace) return;
  box.querySelector(':scope > details.reflection-trace')?.remove();
  const d = el('details', 'activity reflection-trace');
  const steps = trace.steps || [];
  d.appendChild(el('summary', '', 'Reflection trace — ' + steps.length + (steps.length === 1 ? ' step' : ' steps')));
  const list = el('div', 'steps');
  for (const step of steps) {
    const label = LABELS[step.name] || String(step.name || '').toLowerCase();
    const line = el('div', 'tool', '→ ' + label + ' ');
    if (step.detail) {
      const args = el('span', 'detail args', step.detail);
      linkifyToolArgs(args);
      line.appendChild(args);
    }
    if (step.ok === false) {
      line.classList.add('failed');
      line.appendChild(el('span', 'detail', ' — failed' + (step.error ? ': ' + step.error : '')));
      d.classList.add('failed');
      d.open = true;
    }
    list.appendChild(line);
  }
  if (trace.text) {
    const said = el('div', 'body');
    renderMarkdownInto(said, trace.text);
    list.appendChild(said);
  }
  if (trace.truncated) list.appendChild(el('div', 'verdict', 'Trace shortened; the earliest steps were left out.'));
  d.appendChild(list);
  box.appendChild(d);
}

// --- plans: read, comment on, approve ------------------------------------
//
// A plan is a card in the conversation (`plan` event, app/plans.py), and
// unlike a question it is not answered into a running turn: the decision is
// posted to the conversation and becomes its next message, so a plan can be
// approved after its turn ended, after a reload, or by someone else. That is
// why these cards are keyed by plan id for the whole conversation rather
// than living in `turnUI.forms`, and why only a `plan_resolved` event - not
// the click - closes one.

let planCards = new Map();  // plan_id -> the card's state
let planMode = false;       // whether the next message is sent in plan mode

function setPlanMode(on) {
  planMode = !!on;
  planToggle.setAttribute('aria-pressed', planMode ? 'true' : 'false');
  planToggle.classList.toggle('on', planMode);
  input.placeholder = planMode ? 'Describe what to plan…' : 'Ask, or tell it something…';
}

// The parts of a rendered plan a comment can attach to: each list item, and
// each other top-level block. Plans are mostly lists, and "this step" is
// what people want to point at.
function planBlocks(body) {
  const blocks = [];
  for (const child of body.children) {
    if (child.tagName === 'UL' || child.tagName === 'OL') {
      blocks.push(...child.querySelectorAll('li'));
    } else {
      blocks.push(child);
    }
  }
  return blocks;
}

// A block's own words, for the quote a comment carries. Nested lists are
// left out - their items are blocks of their own.
function planQuote(block) {
  const copy = block.cloneNode(true);
  copy.querySelectorAll('ul, ol').forEach((n) => n.remove());
  const text = copy.textContent.replace(/\s+/g, ' ').trim();
  return text.length > 300 ? text.slice(0, 299) + '…' : text;
}

function buildPlanCard(d) {
  const box = el('article', 'plan-card');
  // Laid out as a page, like any other in this pane: a header that says
  // what this is and where it stands, then the plan as prose.
  // A div, not <header>: app.css styles the bare element as the app bar.
  const hero = el('div', 'plan-hero');
  const eyebrow = el('div', 'plan-eyebrow');
  eyebrow.appendChild(el('span', 'plan-tag', 'Plan'));
  const status = el('span', 'plan-status verdict', 'waiting for your review');
  eyebrow.appendChild(status);
  hero.appendChild(eyebrow);
  hero.appendChild(el('h1', 'plan-title', d.title || 'Proposed plan'));
  hero.appendChild(el('p', 'plan-lede',
    'Nothing has changed yet. Comment on any part, then approve it or send it back.'));
  box.appendChild(hero);

  const body = el('div', 'body plan-body');
  renderMarkdownInto(body, d.plan || '');
  box.appendChild(body);

  // The conversation is captured now: the card can still be on screen in the
  // reading pane after the chat has moved to another conversation.
  const card = { box, comments: [], decided: false, planId: d.plan_id,
                 conversationId: activeConversationId };

  // What the chat shows: the plan itself is read in the centre pane, where
  // there is room for it, and this is the way back to it.
  const chip = el('button', 'plan-chip');
  chip.type = 'button';
  chip.appendChild(el('span', 'plan-tag', 'Plan'));
  chip.appendChild(el('span', 'plan-chip-title', d.title || 'Proposed plan'));
  const chipStatus = el('span', 'plan-chip-status', 'waiting for you');
  chip.appendChild(chipStatus);
  chip.onclick = () => { openPlan(d.plan_id); goToArticleOnMobile(); };
  card.chip = chip;
  card.chipStatus = chipStatus;
  const footer = el('div', 'plan-footer');
  const note = document.createElement('textarea');
  note.rows = 1;
  note.placeholder = 'Anything else to change or keep in mind? (optional)';
  note.setAttribute('aria-label', 'Overall comment on the plan');
  const msg = el('div', 'plan-msg');
  msg.hidden = true;
  const actions = el('div', 'actions');
  const discard = el('button', 'deny', 'Discard');
  const revise = el('button', '', 'Send comments');
  const approve = el('button', 'allow', 'Approve');
  discard.type = revise.type = approve.type = 'button';

  const refresh = () => {
    const has = card.comments.length > 0 || note.value.trim() !== '';
    revise.disabled = !has;
    revise.textContent = card.comments.length
      ? 'Send ' + card.comments.length + (card.comments.length === 1 ? ' comment' : ' comments')
      : 'Send comments';
    approve.textContent = has ? 'Approve with notes' : 'Approve';
  };
  note.addEventListener('input', refresh);

  // One comment per block: a button that opens an editor under the block,
  // which becomes a note you can click to edit or remove.
  for (const block of planBlocks(body)) {
    const quote = planQuote(block);
    if (!quote) continue;
    block.classList.add('plan-block');
    const add = el('button', 'plan-comment-add');
    add.type = 'button';
    add.title = 'Comment on this';
    add.setAttribute('aria-label', 'Comment on: ' + quote.slice(0, 80));
    add.appendChild(icon('chat'));
    const slot = el('div', 'plan-comment-slot');
    // Inside a list item, so it stays with its step; after any other block.
    if (block.tagName === 'LI') {
      const nested = block.querySelector(':scope > ul, :scope > ol');
      block.insertBefore(slot, nested);
      block.insertBefore(add, block.firstChild);
    } else {
      block.after(slot);
      block.appendChild(add);
    }
    let entry = null;

    const showNote = () => {
      slot.replaceChildren();
      if (!entry) { add.hidden = false; return; }
      add.hidden = true;
      const saved = el('div', 'plan-comment');
      const text = el('button', 'plan-comment-text', entry.text);
      text.type = 'button';
      text.title = 'Edit this comment';
      text.onclick = () => { if (!card.decided) edit(); };
      const remove = el('button', 'plan-comment-remove');
      remove.type = 'button';
      remove.setAttribute('aria-label', 'Remove this comment');
      remove.appendChild(icon('close'));
      remove.onclick = () => {
        card.comments = card.comments.filter((c) => c !== entry);
        entry = null;
        showNote(); refresh();
      };
      saved.appendChild(text);
      saved.appendChild(remove);
      slot.appendChild(saved);
    };

    const edit = () => {
      add.hidden = true;
      slot.replaceChildren();
      const form = el('div', 'plan-comment-edit');
      const ta = document.createElement('textarea');
      ta.rows = 2;
      ta.placeholder = 'What should change here?';
      ta.setAttribute('aria-label', 'Comment');
      ta.value = entry ? entry.text : '';
      const row = el('div', 'actions');
      const cancel = el('button', '', 'Cancel');
      const save = el('button', 'allow', 'Add comment');
      cancel.type = save.type = 'button';
      cancel.onclick = showNote;
      save.onclick = () => {
        const value = ta.value.trim();
        if (!value) {
          if (entry) card.comments = card.comments.filter((c) => c !== entry);
          entry = null;
        } else if (entry) {
          entry.text = value;
        } else {
          entry = { quote, text: value };
          card.comments.push(entry);
        }
        showNote(); refresh();
      };
      // The decision bar is pinned over the foot of the pane, so an editor
      // opened near it has to be brought clear (scroll-margin in app.css).
      requestAnimationFrame(() => form.scrollIntoView({ block: 'nearest', behavior: 'smooth' }));
      // Ctrl/Cmd+Enter saves, as in most comment boxes; plain Enter is a
      // new line, since a comment is often more than one.
      ta.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) { e.preventDefault(); save.click(); }
        if (e.key === 'Escape') { e.preventDefault(); showNote(); }
      });
      row.appendChild(cancel);
      row.appendChild(save);
      form.appendChild(ta);
      form.appendChild(row);
      slot.appendChild(form);
      ta.focus();
    };
    add.onclick = edit;
  }

  const decide = async (decision) => {
    if (card.decided) return;
    for (const b of [discard, revise, approve]) b.disabled = true;
    msg.hidden = false;
    msg.textContent = 'sending…';
    let detail = '';
    let ok = false;
    try {
      const r = await fetch('/api/conversations/' + card.conversationId + '/plans/' + d.plan_id, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          decision,
          comments: card.comments.map((c) => ({ quote: c.quote, text: c.text })),
          note: note.value.trim(),
        }),
      });
      ok = r.ok;
      if (!ok) { try { detail = (await r.json()).detail || ''; } catch {} }
      else { try { card.pendingQueue = (await r.json()).queue_id || null; } catch {} }
    } catch {
      detail = 'could not reach the server';
    }
    if (ok) {
      // Approving is leaving plan mode, as it is in Claude Code: the next
      // thing typed is an ordinary message unless the toggle is set again.
      if (decision === 'approve') setPlanMode(false);
      // The card itself closes on `plan_resolved`, the same for whoever
      // clicked as for everyone else watching. A decision that had to queue
      // is not one yet: it is recorded when its message starts, and
      // cancelling that message in the chat hands the plan back.
      if (card.pendingQueue && !card.decided) {
        msg.textContent = 'Queued - this is sent when the agent is free. Cancel it in the chat to change your mind.';
      }
      return;
    }
    msg.textContent = detail || 'could not send that';
    if (!card.decided) {
      discard.disabled = approve.disabled = false;
      refresh();
    }
  };
  card.reopen = () => {
    discard.disabled = approve.disabled = false;
    refresh();
    msg.hidden = false;
    msg.textContent = 'That was not sent, so the plan is still waiting for you.';
  };
  discard.onclick = () => decide('reject');
  revise.onclick = () => decide('revise');
  approve.onclick = () => decide('approve');

  actions.appendChild(discard);
  actions.appendChild(revise);
  actions.appendChild(approve);
  footer.appendChild(note);
  footer.appendChild(msg);
  footer.appendChild(actions);
  box.appendChild(footer);
  card.status = status;
  refresh();
  return card;
}

const PLAN_VERDICTS = {
  approve: 'approved',
  revise: 'changes requested',
  reject: 'discarded',
  superseded: 'replaced by a newer plan',
};

function resolvePlanCard(d) {
  const card = planCards.get(d.plan_id);
  if (!card || card.decided) return;
  card.decided = true;
  card.box.classList.add('decided');
  // Open editors and the add buttons go; saved comments stay, read-only, so
  // the card still shows what was said about which step.
  card.box.querySelectorAll('.plan-comment-add, .plan-comment-edit, .plan-comment-remove')
    .forEach((n) => n.remove());
  let note = PLAN_VERDICTS[d.decision] || d.decision || 'decided';
  if (d.actor && d.actor !== myEmail) note += ` (by ${displayNameFor(d.actor)})`;
  card.status.textContent = note;
  card.status.dataset.decision = d.decision || '';
  card.chip.classList.add('decided');
  card.chipStatus.textContent = note;
}

// A decision that was queued and then cancelled or dropped never happened:
// give its plan back to be decided again.
function reopenPlanFor(queueId) {
  for (const card of planCards.values()) {
    if (card.pendingQueue !== queueId || card.decided) continue;
    card.pendingQueue = null;
    card.reopen();
  }
}

// --- a card of questions (mcp__ask__question_card) -----------------------
//
// The plan card's sibling, for the weekly 1:1's small factual gaps: several
// short questions answered at a person's own pace. Like a plan it outlives
// its turn and is answered by a POST that becomes the conversation's next
// message, so it lives in `planCards` - which gives it the reading pane, the
// queued-and-cancelled handback and the reset on a conversation switch for
// nothing. Only `questions_resolved` closes one. Every string from the
// agent goes in with textContent.

function buildQuestionCard(d) {
  const box = el('article', 'plan-card question-card');
  const hero = el('div', 'plan-hero');
  const eyebrow = el('div', 'plan-eyebrow');
  eyebrow.appendChild(el('span', 'plan-tag', 'Questions'));
  const status = el('span', 'plan-status verdict', 'waiting for you');
  eyebrow.appendChild(status);
  hero.appendChild(eyebrow);
  hero.appendChild(el('h1', 'plan-title', d.title || 'A few questions'));
  hero.appendChild(el('p', 'plan-lede',
    'Answer what you can. Anything left blank stays on the list for another time.'));
  box.appendChild(hero);

  const card = { box, decided: false, planId: d.card_id, status,
                 conversationId: activeConversationId };
  const chip = el('button', 'plan-chip');
  chip.type = 'button';
  chip.appendChild(el('span', 'plan-tag', 'Questions'));
  chip.appendChild(el('span', 'plan-chip-title', d.title || 'A few questions'));
  const chipStatus = el('span', 'plan-chip-status', 'waiting for you');
  chip.appendChild(chipStatus);
  chip.onclick = () => { openPlan(d.card_id); goToArticleOnMobile(); };
  card.chip = chip;
  card.chipStatus = chipStatus;

  const rows = [];
  const send = el('button', 'allow', 'Send answers');
  send.type = 'button';
  const touched = (row) => row.status !== 'answer' || row.field.value.trim() !== '';
  const refresh = () => {
    for (const row of rows) {
      row.item.classList.toggle('passed', row.status !== 'answer');
      row.field.disabled = row.status !== 'answer';
      row.skip.setAttribute('aria-pressed', row.status === 'skip' ? 'true' : 'false');
      row.never.setAttribute('aria-pressed', row.status === 'never' ? 'true' : 'false');
      for (const o of row.options) {
        const on = row.status === 'answer' && row.field.value.trim() === o.textContent;
        o.setAttribute('aria-pressed', on ? 'true' : 'false');
      }
    }
    send.disabled = card.sending || !rows.some(touched);
  };

  const list = el('div', 'q-list');
  for (const q of Array.isArray(d.questions) ? d.questions : []) {
    const item = el('section', 'q-item');
    item.appendChild(el('h2', 'q-text', q.question || ''));
    if (q.context) item.appendChild(el('p', 'q-context', q.context));
    const field = document.createElement('textarea');
    field.rows = 1;
    field.placeholder = 'Your answer';
    field.setAttribute('aria-label', q.question || 'Answer');
    const row = { id: q.id, status: 'answer', field, item, options: [] };
    const choices = Array.isArray(q.options) ? q.options : [];
    if (choices.length) {
      const opts = el('div', 'q-options');
      for (const choice of choices) {
        const o = el('button', 'q-option', String(choice));
        o.type = 'button';
        o.onclick = () => {
          row.status = 'answer';
          row.field.value = row.field.value.trim() === o.textContent ? '' : o.textContent;
          refresh();
        };
        row.options.push(o);
        opts.appendChild(o);
      }
      item.appendChild(opts);
    }
    field.addEventListener('input', refresh);
    item.appendChild(field);
    const pass = el('div', 'q-pass');
    row.skip = el('button', 'q-toggle', 'Skip for now');
    row.never = el('button', 'q-toggle', "Don't ask about this");
    row.skip.type = row.never.type = 'button';
    row.skip.onclick = () => { row.status = row.status === 'skip' ? 'answer' : 'skip'; refresh(); };
    row.never.onclick = () => { row.status = row.status === 'never' ? 'answer' : 'never'; refresh(); };
    pass.appendChild(row.skip);
    pass.appendChild(row.never);
    item.appendChild(pass);
    rows.push(row);
    list.appendChild(item);
  }
  box.appendChild(list);

  const footer = el('div', 'plan-footer');
  const msg = el('div', 'plan-msg');
  msg.hidden = true;
  const actions = el('div', 'actions');
  send.onclick = async () => {
    if (card.decided || card.sending) return;
    card.sending = true;
    refresh();
    msg.hidden = false;
    msg.textContent = 'Sending…';
    let ok = false; let detail = '';
    try {
      const r = await fetch('/api/conversations/' + card.conversationId + '/questions/' + d.card_id, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          answers: rows.filter(touched).map((row) => ({
            id: row.id, status: row.status,
            text: row.status === 'answer' ? row.field.value.trim() : '',
          })),
        }),
      });
      ok = r.ok;
      if (!ok) { try { detail = (await r.json()).detail || ''; } catch {} }
      else { try { card.pendingQueue = (await r.json()).queue_id || null; } catch {} }
    } catch {
      detail = 'could not reach the server';
    }
    if (ok) {
      // The card closes on `questions_resolved`, the same for whoever sent
      // as for everyone else watching. Answers that had to queue are not
      // sent yet, and cancelling them in the chat hands the card back.
      msg.textContent = card.pendingQueue && !card.decided
        ? 'Queued - this is sent when the agent is free. Cancel it in the chat to change your answers.'
        : 'Sent.';
      return;
    }
    msg.textContent = detail || 'could not send that';
    card.sending = false;
    refresh();
  };
  card.reopen = (why) => {
    card.sending = false;
    refresh();
    msg.hidden = false;
    msg.textContent = why || 'That was not sent, so these are still waiting for you.';
  };
  // Undo `resolveQuestionCard`: the turn carrying the answers did not
  // finish, so what was typed is still here and can be sent again.
  card.unresolve = (reverted) => {
    card.decided = false;
    card.pendingQueue = null;
    box.classList.remove('decided');
    box.querySelectorAll('.q-option, .q-toggle').forEach((n) => { n.disabled = false; });
    status.textContent = chipStatus.textContent = 'waiting for you';
    delete status.dataset.decision;
    chip.classList.remove('decided');
    card.reopen(reverted
      ? 'The turn that filed these was reverted, so they are here to change and send again.'
      : 'The agent did not finish with your answers, so they are here to send again.');
  };
  actions.appendChild(send);
  footer.appendChild(msg);
  footer.appendChild(actions);
  box.appendChild(footer);
  refresh();
  return card;
}

function resolveQuestionCard(d) {
  const card = planCards.get(d.card_id);
  if (!card || card.decided) return;
  card.decided = true;
  card.box.classList.add('decided');
  card.box.querySelectorAll('textarea, .q-option, .q-toggle').forEach((n) => { n.disabled = true; });
  let note = 'answered';
  if (d.actor && d.actor !== myEmail) note += ` (by ${displayNameFor(d.actor)})`;
  card.status.textContent = note;
  card.status.dataset.decision = 'approve';
  card.chip.classList.add('decided');
  card.chipStatus.textContent = note;
}

// Show a plan in the centre pane. The card's own node is moved there, not
// rebuilt, so comments typed before navigating away are still on it.
function openPlan(planId) {
  const card = planCards.get(planId);
  if (!card || !leaveEditor()) return;
  ++paneSeq; // an article still loading must not land on top of the plan
  currentPane = { kind: 'plan', planId, filePath: null };
  updateOneOnOneBar();
  renderViewerContextChip();
  clearPendingSelection();
  setActiveTreeLink(null);
  updateEditButton();
  const prose = el('div', 'prose');
  prose.appendChild(card.box);
  content.innerHTML = '';
  content.appendChild(prose);
}

// --- the two round-trips back into the running turn -------------------
//
// Both post to the turn that is still executing, and both are disabled by
// the matching resolution event — which also arrives when someone else
// answered first, or when the request timed out on the server.

async function resolveForm(path, body, box, verdict) {
  if (!turnUI) return;
  box.classList.add('resolved');
  const r = await fetch('/api/turns/' + turnUI.turnId + '/' + path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  let note = verdict;
  if (!r.ok) {
    let detail = '';
    try { detail = (await r.json()).detail || ''; } catch {}
    note = detail || 'could not send that';
  }
  box.appendChild(el('div', 'verdict', note));
  scroll();
}

// Set by "Always on this device" on a location card; cleared when the
// browser itself refuses. Per device on purpose - a phone and a laptop are
// different answers to "where am I".
const LOCATE_ALWAYS_KEY = 'locate-always';
// Turns this page itself sent a message into. "Always" answers only from the
// device you are actually talking on: a laptop left open at home would
// otherwise win the race against the phone in your hand, with a faster and
// wronger fix. In memory on purpose - after a reload the card asks instead.
const sentTurns = new Set();

function closeForm(e, timedOutNote, resolvedNote) {
  const d = parse(e); if (!d || !turnUI) return;
  const box = turnUI.forms.get(d.request_id);
  if (!box || box.classList.contains('resolved')) return;
  box.classList.add('resolved');
  let note = d.timeout ? timedOutNote : resolvedNote(d);
  // Named when it was not the person who was asked - either person may
  // answer a form either person can see. See docs/decisions/0017.
  if (!d.timeout && d.actor && d.actor !== myEmail) note += ` (by ${displayNameFor(d.actor)})`;
  box.appendChild(el('div', 'verdict', note));
  scroll();
}

const LABELS = { Bash: 'bash', Read: 'read', Write: 'write', Edit: 'edit',
                 Glob: 'glob', Grep: 'grep', WebSearch: 'web search',
                 WebFetch: 'web fetch', Task: 'delegate', TodoWrite: 'plan' };

function wireStreamHandlers(stream) {
  // Token-by-token streaming (requires --include-partial-messages support).
  stream.addEventListener('text_delta', (e) => {
    if (turnUI) turnUI.hasTextDelta = true;
    appendText(e.data);
  });
  // Full-turn text from AssistantMessage — used when streaming isn't
  // available, ignored if text_delta already delivered the content.
  stream.addEventListener('text', (e) => {
    if (turnUI && !turnUI.hasTextDelta) { turnUI.newParaNext = true; appendText(e.data); }
  });

  stream.addEventListener('agent_text', (e) => {
    const d = parse(e); if (!d) return;
    const box = agentBox(d.agent); if (!box) return;
    let p = box.querySelector('.agent-text');
    if (!p) { p = el('div', 'agent-text', ''); box.appendChild(p); box._raw = ''; }
    box._raw += (d.text || '').replace(/\\n/g, '\n');
    renderMarkdownInto(p, box._raw);
  });

  function thinkingInto() {
    if (!turnUI) return null;
    if (!turnUI.thought) {
      // Assigned AFTER insert(), not before: when this is the first step of a
      // new activity run, insert() opens the run, and opening a run resets
      // turnUI.thought - which used to null the box just created and throw on
      // the next line, losing the thought's text.
      const thought = el('details', 'thought');
      thought.appendChild(el('summary', '', 'thinking'));
      thought.appendChild(el('div', 'text', ''));
      insert(thought, null, 'thinking');
      turnUI.thought = thought;
    }
    return turnUI.thought.querySelector('.text');
  }
  stream.addEventListener('thinking_delta', (e) => {
    const t = thinkingInto(); if (t) t.textContent += e.data.replace(/\\n/g, '\n');
  });
  stream.addEventListener('thinking', (e) => {
    if (turnUI && !turnUI.thought) {
      const t = thinkingInto(); if (t) t.textContent = e.data.replace(/\\n/g, '\n');
    }
  });

  // Two events arrive per tool call, both carrying the same id: one the
  // instant the call starts (name only, from content_block_start) and one
  // when the assistant message completes (with the arguments). The first is
  // what makes a slow tool visible at all; the second fills it in. Keyed by
  // id so the line is updated rather than drawn twice.
  stream.addEventListener('tool_use', (e) => {
    const d = parse(e); if (!d || !turnUI) return;
    turnUI.newParaNext = true;   // next text starts a new paragraph
    let t = d.id ? turnUI.toolLines.get(d.id) : null;
    if (!t) {
      const label = LABELS[d.name] || String(d.name || '').toLowerCase();
      t = el('div', 'tool', '→ ' + label + ' ');
      if (d.id) turnUI.toolLines.set(d.id, t);
      insert(t, agentBox(d.agent), label);
    }
    if (d.detail) {
      // .args, not .detail: tool_result appends its own .detail span for a
      // failure, and this must never overwrite that.
      let args = t.querySelector('.args');
      if (!args) { args = el('span', 'detail args', ''); t.appendChild(args); }
      args.textContent = d.detail;
      linkifyToolArgs(args); // now, not at turn_done: a read is worth opening mid-turn
      scroll();
    }
    // Stashed, not acted on: the tool has not run yet, and a Write that then
    // fails must not move the centre pane. tool_result is what decides.
    if (d.id && d.target && d.target.kind) turnUI.toolTargets.set(d.id, d.target);
  });

  stream.addEventListener('tool_result', (e) => {
    const d = parse(e); if (!d || !turnUI) return;
    const line = turnUI.toolLines.get(d.id);
    if (line && !d.ok) {   // successes stay quiet; only failures speak up
      line.classList.add('failed');
      line.appendChild(el('span', 'detail', ' — failed' + (d.detail ? ': ' + d.detail : '')));
      // A failure must stay visible without anyone expanding the collapsed
      // run it happened inside - same reason .tool.failed exists on the line.
      const run = line.closest('details.activity');
      if (run) { run.classList.add('failed'); run.open = true; }
      scroll();
    }
    if (d.ok) {
      const target = turnUI.toolTargets.get(d.id);
      // The 1:1 link is a destination someone chose. Opening the newest
      // conversation replays its history, and a write replayed from last
      // week must not take the questions and the Start button away. Only
      // this, the agent's own writes: a link someone clicks still opens.
      // The landing ends with the first message sent, by Start or by hand.
      if (target && target.kind === 'site') followSiteDraft(String(target.name), turnUI);
      else if (target && !oneOnOneLanding) openInPane(target);
    }
  });

  stream.addEventListener('agent_start', (e) => {
    const d = parse(e); if (!d || !turnUI) return;
    turnUI.lastAgentType = d.agent_type || '';
    agentBox(d.agent_id);
  });
  stream.addEventListener('agent_stop', (e) => {
    const d = parse(e); if (!d || !turnUI) return;
    const box = turnUI.agents.get(d.agent_id);
    if (box) box.querySelector('summary').textContent =
      'subagent' + (d.agent_type ? ': ' + d.agent_type : '') + ' — done';
  });

  stream.addEventListener('todo', (e) => {
    const d = parse(e); if (!d || !turnUI || !Array.isArray(d.todos)) return;
    if (!turnUI.todos) {
      // After insert(), for the same reason as thinkingInto() above.
      const todos = el('div', 'todos');
      insert(todos, null, 'plan');
      turnUI.todos = todos;
    }
    turnUI.todos.innerHTML = '';
    for (const t of d.todos) {
      const mark = t.status === 'completed' ? '✓' : t.status === 'in_progress' ? '▸' : '·';
      const text = t.status === 'in_progress' ? (t.activeForm || t.content) : t.content;
      turnUI.todos.appendChild(el('div', 'item ' + (t.status || ''), mark + ' ' + text));
    }
    scroll();
  });

  // The message that starts (or steers) a turn - see the module comment
  // above. Rendered purely from the stream, for every person and every
  // reload alike: nothing is drawn client-side before this event confirms it
  // actually landed.
  stream.addEventListener('user_message', (e) => {
    const d = parse(e); if (!d) return;
    const isMe = d.actor === myEmail;
    const isNewTurn = !turnUI || turnUI.turnId !== d.turn_id;
    const { wrap, body } = addMessage(isMe ? 'you' : 'them', isMe ? 'me' : 'other',
                                       isMe ? null : displayNameFor(d.actor));
    if (d.text && (d.plan_ref || d.card_ref)) {
      // A decision on a plan: the server composed it from the comments, with
      // each commented passage as a blockquote. Through the same sanitizer
      // as everything else rendered here. Answers to a question card are
      // composed the same way, each question in bold above its answer.
      renderMarkdownInto(body, d.text);
    } else if (d.text) {
      const p = document.createElement('p');
      p.textContent = d.text;
      body.appendChild(p);
    }
    // Nobody typed this one: a schedule sent it (app/schedule.py).
    if (d.scheduled) body.appendChild(el('div', 'msg-plan-note', 'scheduled run: ' + d.scheduled));
    if (d.plan && !d.plan_ref) body.appendChild(el('div', 'msg-plan-note', 'sent in plan mode'));
    // Images are never persisted server-side (only sent as base64 content
    // blocks), so unlike a file attachment there is nothing to re-render
    // after a reload — see docs/decisions/0017.
    if (d.images) {
      const note = el('div', 'msg-images-note');
      note.appendChild(icon('image'));
      note.appendChild(document.createTextNode('image attached'));
      body.appendChild(note);
    }
    lastYouBubble = { wrap, body, filesBox: null };

    // Turns run one at a time, so a new turn means the previous one is over
    // even if its terminal event never came - a turn orphaned by a restart
    // earlier in this conversation's history, whose `turn_failed` the server
    // appends at the END of the log, after this. Without retiring it here its
    // bubble keeps the working indicator forever.
    if (isNewTurn && turnUI && !turnUI.finished) retireTurn(turnUI);
    ensureTurnUI(d.turn_id);
    // No start time on turns logged before it was sent; those are all over.
    if (isNewTurn) startAgentBubble(d.started_at ? d.started_at * 1000 : Date.now());
    else if (d.message_uuid && !turnUI.finished) markUnread(wrap, d.message_uuid);
    else continueAgentBubble(wrap); // from before message_uuid existed
  });

  // The CLI has started reading an injected message - see agent._mark_read.
  // Everything after this event was said after the agent saw it, so the
  // message moves here and the reply continues below it.
  stream.addEventListener('user_message_read', (e) => {
    const d = parse(e);
    if (!d || !turnUI || turnUI.turnId !== d.turn_id) return;
    for (const id of d.message_uuids || []) {
      const wrap = turnUI.unread.get(id);
      if (!wrap) continue;
      turnUI.unread.delete(id);
      wrap.classList.remove('unread');
      const note = wrap.querySelector(':scope > .unread-note');
      if (note) note.remove();
      chatLog.appendChild(wrap);
      continueAgentBubble(wrap);
    }
    keepUnreadLast();
  });

  // A message accepted while the agent was busy (app/outbox.py): drawn as a
  // muted bubble with Cancel until it starts, is cancelled, or is dropped by
  // a restart. Keyed by queue id, so replaying the log from seq 0 converges
  // on the same screen - a queued bubble whose `queue_started` follows is
  // hidden again, and the real `user_message` draws the message instead.
  stream.addEventListener('queued', (e) => {
    const d = parse(e); if (!d || !d.queue_id) return;
    drawQueued(d);
  });
  stream.addEventListener('queue_started', (e) => {
    const d = parse(e); if (!d || !d.queue_id) return;
    // Hidden, not removed: a start that then fails is followed by
    // queue_dropped, which has to find the bubble to say "Not sent".
    queuedWrap(d.queue_id)?.classList.add('started');
  });
  stream.addEventListener('queue_cancelled', (e) => {
    const d = parse(e); if (!d || !d.queue_id) return;
    reopenPlanFor(d.queue_id);
    settleQueued(d.queue_id, 'Cancelled' + (d.by && d.by !== myEmail ? ' by ' + displayNameFor(d.by) : ''), false);
  });
  stream.addEventListener('queue_dropped', (e) => {
    const d = parse(e); if (!d || !d.queue_id) return;
    reopenPlanFor(d.queue_id);
    settleQueued(d.queue_id, 'Not sent' + (d.reason ? ' — ' + d.reason : ''), true);
  });

  stream.addEventListener('attachment', (e) => {
    const d = parse(e); if (!d || !lastYouBubble) return;
    if (!lastYouBubble.filesBox) {
      lastYouBubble.filesBox = el('div', 'msg-files');
      lastYouBubble.body.appendChild(lastYouBubble.filesBox);
    }
    const chip = el('div', 'file-chip clickable');
    chip.appendChild(icon('attach_file'));
    chip.appendChild(el('span', 'name', d.name));
    chip.onclick = () => openUpload({ url: d.url, name: d.name });
    lastYouBubble.filesBox.appendChild(chip);
    scroll();
  });

  stream.addEventListener('ask', (e) => {
    const d = parse(e); if (!d || !turnUI) return;
    const box = el('div', 'ask');
    if (d.header) box.appendChild(el('div', 'sub', d.header));
    box.appendChild(el('div', 'q', d.question || ''));
    const type = d.multi_select ? 'checkbox' : 'radio';
    (d.options || []).forEach((opt, i) => {
      const label = el('label');
      const cb = document.createElement('input');
      cb.type = type; cb.name = 'opt-' + d.request_id; cb.value = opt;
      if (!d.multi_select && i === 0) cb.checked = true;
      label.appendChild(cb);
      label.appendChild(document.createTextNode(' ' + opt));
      box.appendChild(label);
    });
    const other = document.createElement('input');
    other.type = 'text';
    other.placeholder = (d.options || []).length ? 'or write your own…' : 'your answer…';
    box.appendChild(other);

    const actions = el('div', 'actions');
    const submit = el('button', 'primary', 'Answer');
    submit.onclick = () => {
      const picked = [...box.querySelectorAll('input[type=' + type + ']:checked')].map(i => i.value);
      resolveForm('answer', { request_id: d.request_id, answers: picked, notes: other.value.trim() },
                  box, 'answered');
    };
    actions.appendChild(submit);
    box.appendChild(actions);
    turnUI.forms.set(d.request_id, box);
    // Never collapsed - this needs a click, and burying it behind a
    // disclosure could strand the turn waiting on an answer nobody sees.
    insertTop(box);
  });

  // The agent asked where you are (mcp__ask__locate_user). One tap, or none
  // if this device was told "always" - and then only for the person whose
  // turn it is, so one person's standing consent never answers for another.
  stream.addEventListener('locate', (e) => {
    const d = parse(e); if (!d || !turnUI) return;
    const turnId = turnUI.turnId;
    const box = el('div', 'ask locate');
    box.appendChild(el('div', 'q', 'Share where you are?'));
    box.appendChild(el('div', 'sub', d.reason || 'The agent asked for your location.'));
    const status = el('div', 'verdict', '');
    status.hidden = true;

    const send = async (body, note) => {
      try {
        const r = await fetch('/api/turns/' + turnId + '/location', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ request_id: d.request_id, ...body }),
        });
        if (!r.ok) {
          try { note = (await r.json()).detail || note; } catch {}
        }
      } catch { note = 'could not send that'; }
      status.textContent = note;
      scroll();
    };
    const begin = (note) => {
      if (box.classList.contains('resolved')) return false;
      box.classList.add('resolved');
      status.hidden = false;
      status.textContent = note;
      return true;
    };
    const share = () => {
      if (!begin('finding you…')) return;
      if (!navigator.geolocation) {
        send({ error: 'this browser has no location support' }, 'no location available');
        return;
      }
      const found = (pos) => send({
        latitude: pos.coords.latitude,
        longitude: pos.coords.longitude,
        accuracy: pos.coords.accuracy,
        timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || '',
      }, 'location shared');
      const attempt = (precise) => navigator.geolocation.getCurrentPosition(found, (err) => {
        // 1 is PERMISSION_DENIED. A browser-level "no" outranks an earlier
        // "always", or this device would refuse silently on every request.
        if (err.code === 1) {
          localStorage.removeItem(LOCATE_ALWAYS_KEY);
          send({ declined: true }, 'location blocked in this browser');
        } else if (precise) {
          // GPS often cannot fix indoors. A network estimate is a worse
          // answer than a precise one and a far better one than none, and
          // the server tells the agent how coarse it is.
          attempt(false);
        } else {
          send({ error: err.code === 3 ? 'timed out' : 'position unavailable' },
               'could not find you');
        }
      }, { enableHighAccuracy: precise, timeout: precise ? 15000 : 10000, maximumAge: 60000 });
      attempt(true);
    };

    const actions = el('div', 'actions');
    const no = el('button', '', 'Not now');
    no.onclick = () => { if (begin('not shared')) send({ declined: true }, 'not shared'); };
    const always = el('button', '', 'Always on this device');
    always.onclick = () => { localStorage.setItem(LOCATE_ALWAYS_KEY, '1'); share(); };
    const once = el('button', 'primary', 'Share');
    once.onclick = share;
    actions.appendChild(no);
    actions.appendChild(always);
    actions.appendChild(once);
    box.appendChild(actions);
    box.appendChild(status);
    box.locateStatus = status;
    turnUI.forms.set(d.request_id, box);
    insertTop(box);

    // Without a click only when all of these hold: this device opted in, the
    // server says the turn is this person's alone (`for` is empty once
    // someone else has spoken in it), and this page sent a message into it.
    // Deferred, and re-checked against the turn: a reload replays this event
    // followed by its `located` or the turn's end, and a request that is
    // closed - or whose turn is over - must never read the device again.
    if (localStorage.getItem(LOCATE_ALWAYS_KEY) === '1' && d.for && d.for === myEmail
        && sentTurns.has(turnId)) {
      setTimeout(() => {
        if (turnUI && turnUI.turnId === turnId && !turnUI.finished) share();
      }, 400);
    }
  });

  stream.addEventListener('permission', (e) => {
    const d = parse(e); if (!d || !turnUI) return;
    const box = el('div', 'perm');
    box.appendChild(el('div', 'q', d.title || ('Allow ' + d.tool + '?')));
    const sub = [d.description, d.detail, d.blocked_path, d.reason].filter(Boolean).join(' — ');
    if (sub) box.appendChild(el('div', 'sub', sub));

    // Everything the call would send, not the one-line summary: this card is
    // where someone decides whether a draft or an event leaves. textContent
    // only, and a cut is stated with its size rather than left to look whole.
    if (Array.isArray(d.arguments) && d.arguments.length) {
      const args = el('div', 'args');
      for (const a of d.arguments) {
        if (!a || typeof a.value !== 'string') continue;
        const row = el('div', 'arg');
        row.appendChild(el('div', 'arg-name', String(a.name || '')));
        row.appendChild(el('div', 'arg-value', a.value));
        if (a.omitted) {
          row.appendChild(el('div', 'arg-cut',
            a.omitted + ' more characters are not shown here.'));
        }
        args.appendChild(row);
      }
      if (args.childNodes.length) box.appendChild(args);
    }

    const actions = el('div', 'actions');
    const allow = el('button', 'allow', 'Allow');
    const deny = el('button', 'deny', 'Deny');
    allow.onclick = () => resolveForm('permission',
      { request_id: d.request_id, decision: 'allow' }, box, 'allowed');
    deny.onclick = () => resolveForm('permission',
      { request_id: d.request_id, decision: 'deny' }, box, 'denied');
    actions.appendChild(allow);
    actions.appendChild(deny);
    box.appendChild(actions);
    turnUI.forms.set(d.request_id, box);
    insertTop(box);
  });

  // A plan the agent proposed (mcp__ask__propose_plan). Never collapsed,
  // for the reason a question is not - and it outlives its turn, so a
  // replayed one is still live until a `plan_resolved` says otherwise.
  stream.addEventListener('plan', (e) => {
    const d = parse(e); if (!d || !d.plan_id || planCards.has(d.plan_id)) return;
    const card = buildPlanCard(d);
    planCards.set(d.plan_id, card);
    const live = turnUI && turnUI.msg && turnUI.turnId === d.turn_id;
    if (live) insertTop(card.chip);
    else { chatLog.appendChild(card.chip); scroll(); }
    // A plan that just arrived follows itself into the reading pane, as an
    // agent write does. Deferred and re-checked so a replayed conversation
    // does not: there the turn's end and any decision follow in the same
    // burst, and a reload must not keep taking the pane away from the page
    // someone opened. The chip is always the way in.
    const ui = turnUI;
    setTimeout(() => {
      if (!live || ui !== turnUI || ui.finished || card.decided) return;
      if (planCards.get(d.plan_id) !== card) return;
      markArticleDot();
      if (editorDirty()) return;
      openPlan(d.plan_id);
    }, 400);
  });
  stream.addEventListener('plan_resolved', (e) => {
    const d = parse(e); if (d) resolvePlanCard(d);
  });
  // A card of questions: the same life as a plan, down to following itself
  // into the reading pane only when it has just arrived.
  stream.addEventListener('questions', (e) => {
    const d = parse(e); if (!d || !d.card_id || planCards.has(d.card_id)) return;
    const card = buildQuestionCard(d);
    planCards.set(d.card_id, card);
    const live = turnUI && turnUI.msg && turnUI.turnId === d.turn_id;
    if (live) insertTop(card.chip);
    else { chatLog.appendChild(card.chip); scroll(); }
    const ui = turnUI;
    setTimeout(() => {
      if (!live || ui !== turnUI || ui.finished || card.decided) return;
      if (planCards.get(d.card_id) !== card) return;
      markArticleDot();
      if (editorDirty()) return;
      openPlan(d.card_id);
    }, 400);
  });
  stream.addEventListener('questions_resolved', (e) => {
    const d = parse(e); if (d) resolveQuestionCard(d);
  });
  stream.addEventListener('questions_reopened', (e) => {
    const d = parse(e); if (!d) return;
    const card = planCards.get(d.card_id);
    if (card && card.decided && card.unresolve) card.unresolve(d.reverted);
  });
  // The agent removed a page (an answered question). Only while its turn is
  // live: a replayed conversation must not refetch for every old deletion,
  // and whatever is on screen then was loaded after it anyway.
  stream.addEventListener('kb_removed', (e) => {
    const d = parse(e); if (!d || !d.path) return;
    if (!turnUI || turnUI.turnId !== d.turn_id) return;
    // Deferred and re-checked, as a plan is: in a replay each turn is
    // current while its own events arrive, and its end follows in the same
    // burst, so only a turn still running after the wait is live.
    const ui = turnUI;
    setTimeout(() => {
      if (ui !== turnUI || ui.finished) return;
      loadFiles();
      if (skillsLocOf(d.path)) refreshSkillsIfOpen();
      if (!currentPane || editorDirty()) return;
      const showingDir = currentPane.kind === 'kbdir' && currentPane.path === d.dir;
      const showingPage = currentPane.kind === 'kb' && currentPane.path === d.path;
      if (showingDir || showingPage) openKbDir(d.dir || '', { push: false });
    }, 400);
  });

  stream.addEventListener('answered', (e) =>
    closeForm(e, 'nobody answered in time; the agent carried on', () => 'answered'));
  stream.addEventListener('located', (e) => {
    const d = parse(e); if (!d || !turnUI) return;
    const box = turnUI.forms.get(d.request_id);
    // This device may already have marked its own card resolved ("finding
    // you…") and then never got an answer out. The server's verdict is the
    // truth either way, so it overwrites rather than being skipped.
    if (box && box.classList.contains('resolved') && (d.timeout || d.cancelled)) {
      box.locateStatus.textContent = d.timeout
        ? 'no location arrived in time; the agent carried on' : 'the turn ended first';
      return;
    }
    closeForm(e, 'no location arrived in time; the agent carried on',
              (d) => d.cancelled ? 'the turn ended first'
                   : d.shared ? 'location shared' : 'not shared');
  });
  stream.addEventListener('permission_resolved', (e) =>
    closeForm(e, 'not approved in time; denied', (d) => d.decision === 'allow' ? 'allowed' : 'denied'));

  // A hand edit (PUT /api/kb/file). Not part of any turn, so it never touches
  // turnUI's state - but if a turn is running it is placed inside that turn's
  // bubble, in order, since that is when it happened.
  stream.addEventListener('kb_edit', (e) => {
    const d = parse(e); if (!d || !d.edit_id || editCards.has(d.edit_id)) return;
    const card = buildEditCard(d);
    editCards.set(d.edit_id, card);
    if (turnUI && !turnUI.finished && turnUI.msg) insertTop(card);
    else { chatLog.appendChild(card); scroll(); }
    // Someone edited a skill file by hand: the Skills view shows its text.
    if (skillsLocOf(d.path)) refreshSkillsIfOpen();
  });
  stream.addEventListener('kb_edit_undone', (e) => {
    const d = parse(e); if (d) markEditUndone(d.edit_id, d.actor);
  });
  // A change the agent made to a household table: placed in the turn that
  // made it, with its own Undo. The pane and the left group follow it.
  stream.addEventListener('table_change', (e) => {
    const d = parse(e); if (!d || d.id === undefined || tableChangeCards.has(String(d.id))) return;
    const card = buildTableChangeCard(d);
    tableChangeCards.set(String(d.id), card);
    if (turnUI && !turnUI.finished && turnUI.msg) insertTop(card);
    else { chatLog.appendChild(card); scroll(); }
    refreshTablesSoon();
  });
  // A request to publish a site. The card decides nothing: its button opens
  // the site's page, where the SQL is and where a person publishes.
  stream.addEventListener('site_publish_proposed', (e) => {
    const d = parse(e); if (!d || !d.publish_id || siteCards.has(String(d.publish_id))) return;
    // One site, one question: an older request for the same site lapsed.
    siteCards.forEach((entry, id) => { if (entry.site === d.site) markSiteCard(id, 'superseded'); });
    const entry = buildSiteCard(d, siteHandlers);
    entry.site = d.site;
    siteCards.set(String(d.publish_id), entry);
    const live = turnUI && !turnUI.finished && turnUI.msg;
    if (live) insertTop(entry.card);
    else { chatLog.appendChild(entry.card); scroll(); }
    if (live) followSiteDraft(String(d.site), turnUI);
  });
  stream.addEventListener('site_published', (e) => {
    const d = parse(e); if (!d) return;
    markSiteCard(d.publish_id, 'published', d.actor, d.address);
    loadSitesNav();
    if (sitesOpen(d.site)) loadSitesPane();
  });
  stream.addEventListener('site_publish_rejected', (e) => {
    const d = parse(e); if (!d) return;
    markSiteCard(d.publish_id, 'rejected', d.actor);
    if (sitesOpen(d.site)) loadSitesPane();
  });
  stream.addEventListener('table_change_undone', (e) => {
    const d = parse(e); if (!d) return;
    markTableChangeUndone(d.id, d.actor);
    refreshTablesSoon();
  });

  stream.addEventListener('status', (e) => {
    if (e.data === 'stopped' && turnUI) turnUI.stopped = true;
  });
  stream.addEventListener('turn_done', (e) => finishTurn(parse(e), false));
  stream.addEventListener('turn_failed', (e) => finishTurn(parse(e), true));

  // Auto-titling lands seconds after `turn_done`, from a background task -
  // see app/agent.py's _maybe_title_conversation. Only the picker option
  // needs updating; a full loadConversations() would reorder/flicker the
  // whole list for a change that touched exactly one row.
  // This turn's savepoint failed, said while it runs: it answers as usual
  // but cannot be reverted. `reason` is plain words from the server, never
  // git's own output.
  // From the app itself, about the schedule this chat belongs to.
  stream.addEventListener('schedule_note', (e) => {
    const d = parse(e); if (!d || !d.text) return;
    chatLog.appendChild(el('div', 'schedule-note', d.text));
    scroll();
  });
  stream.addEventListener('savepoint_failed', (e) => {
    const d = parse(e); if (!d || !d.turn_id) return;
    statusLine(d.turn_id, 'savepoint', 'This turn can’t be reverted: '
      + (d.reason || 'its savepoint could not be saved') + '.');
  });
  stream.addEventListener('signal', (e) => {
    const d = parse(e); if (!d || !d.turn_id) return;
    statusLine(d.turn_id, 'signal', 'Filed ' + (d.beads || []).join(', '));
  });
  stream.addEventListener('flag', (e) => {
    const d = parse(e); if (!d || !d.turn_id) return;
    statusLine(d.turn_id, 'flag', 'Flagged by ' + (d.by || 'someone')
      + (d.note ? ': ' + d.note : '') + (d.bead ? ' · ' + d.bead : ''));
    const btn = turnWrap(d.turn_id)?.querySelector('button.flag');
    if (btn) { btn.disabled = true; btn.textContent = 'Flagged'; }
  });
  stream.addEventListener('reflection', (e) => {
    const d = parse(e); if (!d || !d.turn_id) return;
    statusLine(d.turn_id, 'reflection', reflectionText(d));
    if (d.trace) reflectionTrace(d.turn_id, d.trace);
  });
  // Under the turn the reflection was about, like its status line. A turn
  // that is not on screen still gets its card: a change nobody was shown is
  // the failure the card exists to prevent.
  stream.addEventListener('skill_change', (e) => {
    const d = parse(e); if (!d || !d.change_id || skillCards.has(d.change_id)) return;
    const card = buildSkillChangeCard(d);
    skillCards.set(d.change_id, card);
    (turnStatusBox(d.turn_id || '') || chatLog).appendChild(card);
    scroll();
    refreshSkillsIfOpen();
  });
  stream.addEventListener('skill_change_undone', (e) => {
    const d = parse(e); if (d) markSkillChangeUndone(d.change_id, d.by);
    if (d) refreshSkillsIfOpen();
  });

  stream.addEventListener('title', (e) => {
    const d = parse(e); if (!d || !d.title) return;
    const opt = conversationOption(activeConversationId);
    if (opt) opt.textContent = d.title;
  });

  stream.onerror = () => {
    // EventSource reconnects on its own and the server replays from
    // Last-Event-ID, so a transient drop needs no handling here. CLOSED
    // means the browser gave up for good (e.g. a fatal auth failure).
    if (stream.readyState === EventSource.CLOSED) {
      hint.textContent = 'Lost the connection to this conversation. Reload to reconnect.';
    }
  };
}

stopBtn.addEventListener('click', async () => {
  if (!turnUI || turnUI.finished) return;
  stopBtn.disabled = true;
  try {
    const r = await fetch('/api/turns/' + turnUI.turnId + '/stop', { method: 'POST' });
    // A refused stop used to do nothing visible: the turn had just finished,
    // or a restart had already ended it and its `turn_failed` was still on
    // the way. Say so, rather than leave a button that seems broken.
    if (!r.ok) {
      let detail = '';
      try { detail = (await r.json()).detail || ''; } catch {}
      hint.textContent = r.status === 404
        ? 'That turn is no longer running here - it ended, or the server restarted.'
        : 'Could not stop: ' + (detail || 'status ' + r.status);
    }
  } catch {
    hint.textContent = 'Could not reach the server to stop the turn.';
  } finally {
    stopBtn.disabled = false;
  }
});

// --- the conversation list, and switching between conversations -----------

function initialConversationIdFromUrl() {
  const fromQuery = new URLSearchParams(location.search).get('c');
  if (fromQuery) return fromQuery;
  const m = location.pathname.match(/^\/c\/([^/]+)$/);
  return m ? decodeURIComponent(m[1]) : null;
}

function setConversationUrlParam(id) {
  const url = new URL(location.href);
  url.searchParams.set('c', id);
  history.replaceState({}, '', url.pathname + url.search + url.hash);
}

// Chats a scheduled run has left something in. What this device has seen is
// the server's own `news_at` per chat, not a time read off this device's
// clock, so a phone that is five minutes fast hides nothing.
const NEWS_SEEN_KEY = 'memory-agent:news-seen';
let newsById = new Map();

function newsSeen() {
  try { return new Map(Object.entries(JSON.parse(localStorage.getItem(NEWS_SEEN_KEY) || '{}'))); } catch { return new Map(); }
}

function drawNews() {
  const seen = newsSeen();
  let any = false;
  for (const opt of conversationPicker.options) {
    const label = opt.textContent.replace(/^● /, '');
    const news = newsById.get(opt.value);
    const fresh = !!news && seen.get(opt.value) !== news;
    any = any || fresh;
    opt.textContent = (fresh ? '● ' : '') + label;
  }
  conversationPicker.parentElement.classList.toggle('has-news', any);
  conversationPicker.title = any ? 'Conversations: a scheduled run has news' : 'Conversations';
}

function markNewsSeen(id) {
  const news = newsById.get(id);
  if (news) {
    const seen = newsSeen();
    seen.set(id, news);
    try { localStorage.setItem(NEWS_SEEN_KEY, JSON.stringify(Object.fromEntries(seen))); } catch { /* private mode */ }
  }
  drawNews();
}

// The list is otherwise read once, at boot, and a run happens while the page
// is in the background: look again when someone comes back to it.
async function refreshNews() {
  let list;
  try { list = (await (await fetch('/api/conversations')).json()).conversations || []; } catch { return; }
  newsById = new Map(list.filter((c) => c.news_at).map((c) => [c.id, c.news_at]));
  for (const c of list) {
    if (!c.news_at || conversationOption(c.id)) continue;
    const opt = document.createElement('option');
    opt.value = c.id;
    opt.textContent = c.title || 'Untitled';
    conversationPicker.appendChild(opt);
  }
  markNewsSeen(activeConversationId);
}
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') refreshNews();
});

async function loadConversations() {
  try {
    const { conversations } = await (await fetch('/api/conversations')).json();
    // A chat whose first message is still uploading is not in the list yet.
    const listed = new Set(conversations.map((c) => c.id));
    const kept = [...conversationPicker.querySelectorAll('option[data-used]')]
      .filter((opt) => !listed.has(opt.value));
    conversationPicker.replaceChildren(...kept);
    for (const c of conversations) {
      const opt = document.createElement('option');
      opt.value = c.id;
      opt.textContent = (c.source ? outsideLabel({ source: c.source, account: c.source_account }) + ' · ' : '')
        + (c.title || 'Untitled — ' + new Date(c.updated_at).toLocaleString());
      conversationPicker.appendChild(opt);
    }
    newsById = new Map(conversations.filter((c) => c.news_at).map((c) => [c.id, c.news_at]));
    drawNews();
    return conversations;
  } catch {
    return [];
  }
}

function conversationOption(id) {
  return conversationPicker.querySelector(`option[value="${CSS.escape(id)}"]`);
}

// The server saves a chat when something first happens in it, so one the list
// does not have is taken to be unused until an event or a send says otherwise.
// It may also be an old one the list leaves out, hence the plainer label.
function markConversationUsed(id) {
  const opt = conversationOption(id);
  if (!opt || !('unused' in opt.dataset)) return;
  delete opt.dataset.unused;
  opt.dataset.used = '';
  opt.textContent = 'This conversation';
}
// The only events that can be a conversation's first.
const FIRST_EVENTS = ['user_message', 'queued', 'kb_edit', 'kb_edit_undone', 'schedule_note'];

function openConversation(id) {
  if (es) { es.close(); es = null; }
  // Leaving a chat nothing happened in: it was never saved, so its entry goes.
  if (activeConversationId && activeConversationId !== id) {
    const left = conversationOption(activeConversationId);
    if (left && 'unused' in left.dataset) left.remove();
  }
  activeConversationId = id;
  // The clock goes with the bubble it is drawn in. Coming back replays the
  // turn and counts from its real start.
  if (turnUI) clearInterval(turnUI.tick);
  turnUI = null;
  lastYouBubble = null;
  editCards = new Map();
  skillCards = new Map();
  tableChangeCards = new Map();
  siteCards = new Map();
  planCards = new Map();
  // A plan left in the reading pane belongs to the conversation being left.
  if (currentPane && currentPane.kind === 'plan') openKbPath('', { push: false });
  chatLog.innerHTML = '';
  stopBtn.hidden = true;
  setConversationUrlParam(id);
  if (!conversationOption(id)) {
    // A direct link to a conversation the list happened not to include yet
    // (e.g. one just created, or a bookmark) - <select>.value silently
    // ignores an id with no matching <option>, so give it one.
    const opt = document.createElement('option');
    opt.value = id;
    opt.textContent = 'New chat';
    opt.dataset.unused = '';
    conversationPicker.prepend(opt);
  }
  conversationPicker.value = id;
  markNewsSeen(id);

  es = new EventSource('/api/conversations/' + id + '/events');
  // Before the handlers, so a replayed `title` has the last word on the label.
  for (const kind of FIRST_EVENTS) {
    es.addEventListener(kind, () => markConversationUsed(id), { once: true });
  }
  wireStreamHandlers(es);
}

conversationPicker.addEventListener('change', () => {
  if (conversationPicker.value) openConversation(conversationPicker.value);
});

newChatBtn.addEventListener('click', async () => {
  const res = await fetch('/api/conversations', { method: 'POST' });
  if (!res.ok) return;
  const { conversation_id } = await res.json();
  await loadConversations();
  openConversation(conversation_id);
});

// The landing is over once a message goes out: a reload should show the
// folder, not offer to start a second session, and from here the agent's
// writes follow into the pane as they do anywhere else.
function endOneOnOneLanding() {
  if (!oneOnOneLanding) return;
  oneOnOneLanding = false;
  updateOneOnOneBar();
  if (location.pathname === ONE_ON_ONE_URL) {
    history.replaceState({}, '', pathToKbUrl(ONE_ON_ONE_PATH) + location.search);
  }
}

// Kept across a failed start, so pressing the button again sends the opener
// to the conversation already made for it and does not leave an empty one.
let oneOnOneConversation = null;

startOneOnOneBtn.addEventListener('click', async () => {
  startOneOnOneBtn.disabled = true;
  try {
    if (!oneOnOneConversation) {
      const res = await fetch('/api/conversations', { method: 'POST' });
      if (!res.ok) throw new Error('could not start a conversation: ' + res.status);
      oneOnOneConversation = (await res.json()).conversation_id;
      await loadConversations();
    }
    const conversation_id = oneOnOneConversation;
    if (activeConversationId !== conversation_id) openConversation(conversation_id);
    // Posted directly, not through the composer: that would send whatever
    // draft, attachment or Plan setting it happened to hold along with it.
    const context = buildViewerContext();
    // A highlight belongs to the message someone is composing, not to this.
    if (context) delete context.selection;
    const sent = await fetch('/api/conversations/' + conversation_id + '/messages', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        message: ONE_ON_ONE_OPENER,
        ...(context ? { context } : {}),
      }),
    });
    if (!sent.ok) {
      let detail = '';
      try { detail = (await sent.json()).detail || ''; } catch {}
      throw new Error(detail || 'could not start the 1:1: ' + sent.status);
    }
    try { const d = await sent.json(); if (d.turn_id) sentTurns.add(d.turn_id); } catch {}
    // Only now: until the opener is accepted the bar is where a failure is
    // said, and the button is how to try again.
    endOneOnOneLanding();
    if (MOBILE_QUERY.matches) goToPane('chat');
  } catch (err) {
    oneOnOneNote.textContent = String(err.message || err);
    startOneOnOneBtn.disabled = false;
  }
});

async function boot() {
  try {
    const me = await (await fetch('/api/me')).json();
    myEmail = me.email;
    // An initial in a tonal circle, with the address beside it where there is
    // room (app.css drops the text on a phone and keeps the circle).
    const who = document.getElementById('who');
    who.textContent = '';
    who.title = me.email;
    who.appendChild(el('span', 'avatar', (me.email || '?').charAt(0).toUpperCase()));
    who.appendChild(el('span', 'who-email', me.email));
  } catch { document.getElementById('who').textContent = 'not signed in'; }
  try {
    const h = await (await fetch('/healthz')).json();
    const dot = document.getElementById('health');
    dot.classList.add(h.kb_mounted ? 'ok' : 'bad');
    dot.title = h.kb_mounted ? 'knowledge base mounted' : 'KNOWLEDGE BASE NOT MOUNTED';
    const warnings = [];
    if (!h.kb_mounted) warnings.push('Warning: the knowledge base is not mounted — answers will not use it.');
    // A connected service whose credential is dead or nearly dead. Said here
    // rather than only in /healthz because re-authorising is a chore somebody has
    // to remember, and nothing in this app schedules a reminder — so the next
    // best thing is telling whoever opens the page.
    const stale = [];
    for (const [name, s] of Object.entries(h.mcp_catalog || {})) {
      // days_left goes negative when Google still honours a grant we reckon
      // should already be gone — worth saying, but not as "-3d left".
      if (s.state === 'expired') stale.push(`${name} (expired)`);
      else if (s.state === 'expiring') stale.push(`${name} (${s.days_left < 0 ? 'overdue' : s.days_left + 'd left'})`);
    }
    if (stale.length) warnings.push(`Connected service access needs renewing: ${stale.join(', ')} — re-run scripts/google-auth.sh and set the secrets it prints.`);
    if (warnings.length) hint.textContent = warnings.join(' ');
  } catch {}

  // In parallel, not in sequence: the pane no longer needs the file list to
  // know what to show, so the reader gets their page without waiting on the
  // tree. An empty path is the workspace root, which is a directory view.
  loadFiles();
  loadTablesNav();
  loadSitesNav();
  const tasksAt = backstageRouteFromUrl();
  const tableAt = tablesRouteFromUrl();
  const siteAt = sitesRouteFromUrl();
  if (tableAt) openTables(tableAt.name, tableAt.row, { push: false });
  else if (siteAt) openSites(siteAt.name, { push: false });
  else if (tasksAt) openBackstage(tasksAt.section, tasksAt.id, { push: false, loc: tasksAt.loc });
  else openKbPath(initialKbPath || '', { push: false });

  const conversationList = await loadConversations();
  // A run lifts its chat to the top like any turn, but the chat to land in is
  // the last one a person was in; the picker's dot says a run has news.
  const lastUsed = conversationList.find((c) => !c.unattended);
  let target = initialConversationIdFromUrl() || (lastUsed && lastUsed.id);
  if (!target) {
    const res = await fetch('/api/conversations', { method: 'POST' });
    if (res.ok) target = (await res.json()).conversation_id;
  }
  if (target) openConversation(target);

  // Chat is the pane you came for; land there rather than on the tree, which
  // is what an unscrolled carousel would otherwise show. No smooth-scroll -
  // this is the initial position, not a navigation.
  // The 1:1 link is the exception: what it came to show is the questions.
  if (MOBILE_QUERY.matches) layout.scrollLeft = (oneOnOneLanding || tasksAt || tableAt || siteAt) ? mainPane.offsetLeft : layout.scrollWidth;
  updateActiveTab();
}

// --- composer: auto-grow, Enter-to-send, keyboard-safe viewport -----------

function resizeTextarea() {
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 160) + 'px';
}
input.addEventListener('input', resizeTextarea);

// Enter sends on a device with a real keyboard; on touch it stays a newline
// and Send is the only way to send, since an on-screen keyboard has no easy
// Shift+Enter. Read live rather than cached, so a tablet that gains a
// keyboard mid-session starts working immediately.
const ENTER_SENDS = matchMedia('(pointer: fine)');
input.addEventListener('keydown', (e) => {
  // isComposing / keyCode 229: an IME commits its candidate with Enter, and
  // swallowing that would send half a sentence.
  if (e.key !== 'Enter' || e.shiftKey || e.isComposing || e.keyCode === 229) return;
  if (!ENTER_SENDS.matches) return;
  e.preventDefault();
  form.requestSubmit(); // not .submit() - that bypasses the submit handler
});
send.title = ENTER_SENDS.matches ? 'Enter to send · Shift+Enter for a new line' : 'Send';

// iOS does not shrink 100dvh for an on-screen keyboard, so the composer ends
// up hidden behind it without this. visualViewport is the one API that
// actually reports the keyboard.
if (window.visualViewport) {
  const fitToKeyboard = () => {
    document.documentElement.style.setProperty('--app-h', window.visualViewport.height + 'px');
    // The bottom navigation bar must not wedge itself between the composer
    // and an open keyboard. Read from the viewport rather than from focus: a
    // tap on Send blurs the textarea on Android, and a bar that reappeared on
    // that blur would move Send out from under the finger mid-tap.
    // Pinch-zoom shrinks the visual viewport too, and is not a keyboard: a
    // zoomed article must keep its way back to the other panes.
    const vv = window.visualViewport;
    document.documentElement.classList.toggle(
      'keyboard-open', vv.scale < 1.05 && window.innerHeight - vv.height > 120);
    // iOS scrolls the outer (layout) viewport to reveal the focused field,
    // but the app is already sized to the visual viewport - that scroll is
    // pure damage on top of a fixed-height flex column.
    window.scrollTo(0, 0);
  };
  window.visualViewport.addEventListener('resize', fitToKeyboard);
  window.visualViewport.addEventListener('scroll', fitToKeyboard);
  fitToKeyboard();
}
// The keyboard opening can leave the log stranded mid-scroll; nudge it back
// to the bottom on focus, same as any other reason to autoscroll.
input.addEventListener('focus', scroll);

// Plan mode: the next message starts a read-only turn that ends with a plan
// to approve (app/plans.py). Kept for this page only, and off by default -
// a reload should never leave someone in a mode they cannot see they chose.
planToggle.addEventListener('click', () => { setPlanMode(!planMode); input.focus(); });

// What's currently open, plus a captured highlight if there is one.
// `pendingSelection` (see the selectionchange listener above) rather than a
// live window.getSelection() read: clicking into the composer's <textarea>
// to type this very message collapses the page's own selection, which used
// to destroy it before this function ever ran.
function buildViewerContext() {
  const context = {};
  const path = currentPane && currentPane.filePath;
  if (path && path !== viewerContextDismissedPath) {
    context.path = path;
  }
  if (pendingSelection) context.selection = pendingSelection;
  return Object.keys(context).length ? context : null;
}

form.addEventListener('submit', async (e) => {
  e.preventDefault();
  const text = input.value.trim();
  const images = pendingImages.slice();
  const files = pendingFiles.slice();
  const context = buildViewerContext();
  const conversationId = activeConversationId;
  if ((!text && !images.length && !files.length) || !conversationId) return;
  input.value = '';
  resizeTextarea();
  pendingImages = [];
  pendingFiles = [];
  previews.innerHTML = '';
  send.disabled = true;
  // Now, not when the answer arrives: it can be left while this is in flight.
  markConversationUsed(conversationId);

  try {
    const res = await fetch('/api/conversations/' + conversationId + '/messages', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        message: text,
        images: images.map(i => ({ media_type: i.mediaType, data: i.base64 })),
        files: files.map(f => ({ name: f.name, data: f.base64 })),
        ...(context ? { context } : {}),
        ...(planMode ? { plan: true } : {}),
      }),
    });
    if (res.ok) {
      try { const sent = await res.clone().json(); if (sent.turn_id) sentTurns.add(sent.turn_id); } catch {}
      // Typed "let's do our 1:1" instead of pressing Start: same thing.
      endOneOnOneLanding();
    }
    if (!res.ok) {
      // Surface the server's own reason. A rejected attachment answers 400
      // or 413 with a detail that names the file, and a full queue answers
      // 429 - "submit failed: 429" alone sends the user hunting for a
      // problem the server already described. A busy instance is not an
      // error any more: the message is queued (202) and the stream draws it.
      let detail = '';
      try { detail = (await res.json()).detail || ''; } catch {}
      throw new Error(detail || 'submit failed: ' + res.status);
    }
    // A highlight is a one-shot quote for this message, not a standing
    // attachment - cleared only once the send actually succeeded, so a
    // failed request leaves it in place for the retry.
    if (context && context.selection) {
      clearPendingSelection();
      window.getSelection()?.removeAllRanges();
    }
    // Nothing to render here: the `user_message` event on the stream is what
    // draws the bubble, for this sender exactly the same as for anyone else.
  } catch (err) {
    // Put the composer back so nothing pasted or typed is lost. Re-added
    // through the same helpers rather than by reassigning the arrays, so
    // each restored chip gets its remove button wired up again. The text is
    // only restored if the box is still empty - recovering the old message
    // must not destroy a newer one typed while the request was in flight.
    if (!input.value) input.value = text;
    resizeTextarea();
    for (const i of images) addImagePreview(i.dataUrl, i.mediaType, i.base64);
    for (const f of files) addFilePreview(f.name, f.size, f.base64);
    addMessage('error', '').body.classList.add('err');
    chatLog.lastChild.querySelector('.body').textContent = String(err);
  } finally {
    send.disabled = false;
  }
});

boot();

if ('serviceWorker' in navigator) {
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('/sw.js').catch((err) => {
      console.warn('SW registration failed:', err);
    });
  });
}
