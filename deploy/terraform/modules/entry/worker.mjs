// The entry address (docs/decisions/0023, the entry-address amendment): one
// hostname an operator gives to everyone, which sends each signed-in person
// to their own household's address. It serves no household and forwards
// nothing; every answer is a redirect, a short page, or a refusal.
//
// Cloudflare Access stands in front of this Worker and has already signed
// the person in. The Worker does not take that on trust: it checks the
// Access token's signature, issuer, audience and expiry itself, so a request
// that reached it some other way (a workers.dev address, a preview) is
// refused like a stranger.
//
// Bindings, all written by Terraform:
//   TEAM_DOMAIN  <team>.cloudflareaccess.com
//   AUD          the entry Access application's audience tag
//   HOUSEHOLDS   a secret: {"households": [[name, host], ...],
//                "members": {email: [index, ...]}}
//
// No dependencies and no build step: the file is uploaded as it is.

const CERTS_TTL_MS = 10 * 60 * 1000;
const SKEW_SECONDS = 60;

let certs = { at: 0, keys: new Map() };

export default {
  fetch(request, env) {
    return handle(request, env);
  },
};

// `fetcher` and `now` are arguments so the tests can stand in for the
// network and the clock.
export async function handle(request, env, fetcher = fetch, now = Date.now) {
  const url = new URL(request.url);

  // A household that used to live at this address left a service worker
  // and its cache in its members' browsers. It passes page loads through,
  // so the redirect works with it there, but nothing would ever remove it:
  // a browser will not follow a redirect for a service worker's script. So
  // this one is answered in place, with a worker that removes itself.
  if (url.pathname === '/sw.js') return retiringServiceWorker();

  if (request.method !== 'GET' && request.method !== 'HEAD') {
    return text(405, 'This address only redirects. Use your household\'s own address.', { Allow: 'GET, HEAD' });
  }
  // A connector is configured with a household's own address: its token or
  // login belongs to that household's Access application, not this one.
  if (url.pathname === '/mcp' || url.pathname.startsWith('/mcp/')) {
    return text(404, 'There is no connector here. Use your household\'s own address.');
  }

  let email;
  try {
    email = await verifiedEmail(request, env, fetcher, now);
  } catch (e) {
    if (e instanceof Unavailable) return text(503, 'Sign-in could not be checked just now. Try again in a minute.');
    throw e;
  }
  if (email === null) return refusal();

  const mine = householdsOf(email, env);
  if (mine.length === 0) return refusal();
  if (mine.length === 1) {
    return new Response(null, {
      status: 302,
      headers: { Location: target(mine[0].host, url), ...COMMON },
    });
  }
  return picker(mine, url);
}

// --- Who is asking -------------------------------------------------------

class Unavailable extends Error {}

// The email in a valid Access token for this application, lowercased, or
// null for anything else. Null never says why.
async function verifiedEmail(request, env, fetcher, now) {
  const token = request.headers.get('Cf-Access-Jwt-Assertion');
  if (!token) return null;
  const parts = token.split('.');
  if (parts.length !== 3) return null;
  let header;
  let claims;
  let signature;
  try {
    header = JSON.parse(utf8(unbase64url(parts[0])));
    claims = JSON.parse(utf8(unbase64url(parts[1])));
    signature = unbase64url(parts[2]);
  } catch {
    return null;
  }
  if (!header || header.alg !== 'RS256' || typeof header.kid !== 'string') return null;
  if (!claims || typeof claims !== 'object') return null;

  const key = await signingKey(header.kid, env, fetcher, now);
  if (!key) return null;
  const signed = new TextEncoder().encode(`${parts[0]}.${parts[1]}`);
  const good = await crypto.subtle.verify('RSASSA-PKCS1-v1_5', key, signature, signed);
  if (!good) return null;

  const seconds = Math.floor(now() / 1000);
  if (claims.iss !== `https://${env.TEAM_DOMAIN}`) return null;
  const audiences = Array.isArray(claims.aud) ? claims.aud : [claims.aud];
  if (!env.AUD || !audiences.includes(env.AUD)) return null;
  if (typeof claims.exp !== 'number' || claims.exp <= seconds) return null;
  if (typeof claims.nbf === 'number' && claims.nbf > seconds + SKEW_SECONDS) return null;
  // A service token's JWT carries a common_name and no email: not a person.
  if (typeof claims.email !== 'string' || !claims.email.includes('@')) return null;
  return claims.email.toLowerCase();
}

// The team's published signing keys, kept for ten minutes. A key id not in
// the copy held is looked for once more, since the team rotates its keys.
async function signingKey(kid, env, fetcher, now) {
  const fresh = now() - certs.at < CERTS_TTL_MS;
  if (fresh && certs.keys.has(kid)) return certs.keys.get(kid);
  let body;
  try {
    const response = await fetcher(`https://${env.TEAM_DOMAIN}/cdn-cgi/access/certs`);
    if (!response.ok) throw new Error(`certs answered ${response.status}`);
    body = await response.json();
  } catch {
    if (certs.keys.has(kid)) return certs.keys.get(kid);
    throw new Unavailable();
  }
  const keys = new Map();
  for (const jwk of Array.isArray(body?.keys) ? body.keys : []) {
    if (jwk?.kty !== 'RSA' || typeof jwk.kid !== 'string') continue;
    try {
      keys.set(
        jwk.kid,
        await crypto.subtle.importKey(
          'jwk',
          { kty: 'RSA', n: jwk.n, e: jwk.e, alg: 'RS256', ext: true },
          { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' },
          false,
          ['verify'],
        ),
      );
    } catch {
      // One unreadable key does not cost the others.
    }
  }
  certs = { at: now(), keys };
  return keys.get(kid) ?? null;
}

// For the tests: forget the keys held.
export function forgetKeys() {
  certs = { at: 0, keys: new Map() };
}

// --- Whose household -----------------------------------------------------

// The households this address belongs to, as [{name, host}]. Looked up in a
// Map, because an object answers to names like `constructor` on its own.
function householdsOf(email, env) {
  let table;
  try {
    table = JSON.parse(env.HOUSEHOLDS);
  } catch {
    return [];
  }
  const members = new Map(Object.entries(table?.members ?? {}));
  const indexes = members.get(email);
  if (!Array.isArray(indexes)) return [];
  const found = [];
  for (const i of indexes) {
    const row = Array.isArray(table.households) ? table.households[i] : null;
    if (Array.isArray(row) && typeof row[0] === 'string' && HOST.test(row[1])) {
      found.push({ name: row[0], host: row[1] });
    }
  }
  return found;
}

const HOST = /^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$/;

// The same path and query on a household's host. The host comes from the
// table and never from the request, and the result is checked to be on it.
function target(host, url) {
  const origin = `https://${host}`;
  try {
    const there = new URL(url.pathname + url.search, origin);
    if (there.origin === origin) return there.href;
  } catch {
    // Fall through to the front page.
  }
  return `${origin}/`;
}

// --- What is answered ----------------------------------------------------

const COMMON = {
  'Cache-Control': 'no-store',
  'Referrer-Policy': 'no-referrer',
  'X-Content-Type-Options': 'nosniff',
  'X-Frame-Options': 'DENY',
};

function text(status, body, headers = {}) {
  return new Response(`${body}\n`, {
    status,
    headers: { 'Content-Type': 'text/plain; charset=utf-8', ...COMMON, ...headers },
  });
}

// The same words for a stranger, a bad token and an unknown address, and no
// household's name in any of them.
function refusal() {
  return text(403, 'This address is not a member of a household here.');
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
}

// Only the households this person belongs to, by name. Nothing else about
// them, and nothing about anyone else's.
function picker(mine, url) {
  const items = mine
    .map((h) => `<li><a href="${escapeHtml(target(h.host, url))}">${escapeHtml(h.name)}</a></li>`)
    .join('\n');
  const html = `<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Choose a household</title>
<style>
  body { font: 1rem/1.5 system-ui, sans-serif; max-width: 24rem; margin: 15vh auto; padding: 0 1rem; }
  h1 { font-size: 1.25rem; font-weight: 500; }
  ul { list-style: none; padding: 0; }
  a { display: block; padding: .75rem 1rem; margin: .5rem 0; border: 1px solid #8884; border-radius: .75rem; text-decoration: none; color: inherit; }
  a:hover, a:focus { background: #8882; }
  @media (prefers-color-scheme: dark) { body { background: #111; color: #eee; } }
</style>
<h1>Which household?</h1>
<ul>
${items}
</ul>
</html>
`;
  return new Response(html, {
    status: 200,
    headers: {
      'Content-Type': 'text/html; charset=utf-8',
      'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
      ...COMMON,
    },
  });
}

function retiringServiceWorker() {
  const script = `// This address no longer serves a household; it only redirects.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    for (const name of await caches.keys()) await caches.delete(name);
    await self.registration.unregister();
    for (const client of await self.clients.matchAll({ type: 'window' })) {
      client.navigate(client.url).catch(() => {});
    }
  })());
});
`;
  return new Response(script, {
    status: 200,
    headers: { 'Content-Type': 'text/javascript; charset=utf-8', ...COMMON },
  });
}

// --- Small things --------------------------------------------------------

function unbase64url(value) {
  if (!/^[A-Za-z0-9_-]*$/.test(value)) throw new Error('not base64url');
  const padded = value.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (value.length % 4)) % 4);
  const binary = atob(padded);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

function utf8(bytes) {
  return new TextDecoder('utf-8', { fatal: true }).decode(bytes);
}
