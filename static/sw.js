// Installable-PWA service worker.
//
// The server stamps every response `Cache-Control: no-cache` on purpose
// (see app/main.py's index() and _RevalidatingStaticFiles - the page asks
// for its scripts and stylesheet with a `?v=<hash>` stamp, but the paths do
// not change), so this worker keeps its own versioned cache rather than
// trusting HTTP caching, and stays network-first: an online visit always
// gets the live file, and the cache only rescues an offline or slow-cold-
// start load. Bump CACHE_NAME on any deploy that changes a listed asset.
//
// request.mode === 'navigate' is always passed straight through - this is
// the one line that matters most, since it guarantees this worker never
// intercepts the Cloudflare Access login redirect chain.
const CACHE_NAME = 'memory-agent-shell-v35';
// Not listed, on purpose: /static/vendor/material-symbols.json, the icon set
// behind folder icons. It is megabytes, it is asked for by a `?v=<hash>` URL
// the server answers `immutable`, and the browser's own cache keeps it. A
// fetch for it falls through this worker untouched.
const SHELL_ASSETS = [
  '/static/app.css',
  '/static/app.js',
  '/static/view.js',
  '/static/tasks.js',
  '/static/tables.js',
  '/static/sites.js',
  '/static/skills.js',
  '/static/schedules.js',
  '/static/iconpicker.js',
  '/static/costs.js',
  '/static/vendor/marked.min.js',
  '/static/vendor/roboto-flex-latin.woff2',
  '/static/manifest.json',
];

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE_NAME).then((cache) => cache.addAll(SHELL_ASSETS)));
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((names) => Promise.all(names.filter((name) => name !== CACHE_NAME).map((name) => caches.delete(name))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const { request } = event;
  const url = new URL(request.url);

  if (
    request.mode === 'navigate' ||
    url.pathname.startsWith('/api/') ||
    url.pathname.startsWith('/mcp/') ||
    url.pathname === '/healthz'
  ) {
    return;
  }
  if (!SHELL_ASSETS.includes(url.pathname)) {
    return;
  }

  event.respondWith(
    fetch(request)
      .then((response) => {
        // Keyed by path, not by the request: the page asks for
        // `app.js?v=<hash>` (main._stamped_index), and a key with the stamp
        // would miss the copies `install` stored under the plain path, and
        // would keep one entry per deploy for ever.
        if (response.ok) {
          const copy = response.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(url.pathname, copy));
        }
        return response;
      })
      // Offline, the copy held may be a deploy behind the page that asked.
      // That is the better of the two failures: the other is no stylesheet.
      .catch(() => caches.match(url.pathname))
  );
});
