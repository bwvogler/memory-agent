// node --test deploy/terraform/modules/entry/
//
// The Worker under Node, which has the same Request, Response and WebCrypto.
// Tokens are signed with a key made here; the team's key endpoint is a
// function. Every address is invented.
import assert from 'node:assert/strict';
import { beforeEach, test } from 'node:test';

import { forgetKeys, handle } from './worker.mjs';

const TEAM = 'team.cloudflareaccess.example';
const AUD = 'a'.repeat(64);
const ENTRY = 'https://app.example.org';
const TABLE = {
  households: [
    ['smiths', 'smiths.example.org'],
    ['joneses', 'joneses.example.org'],
    ['lees', 'lees.example.org'],
  ],
  members: {
    'alex@example.org': [0],
    'sam@example.org': [0, 1],
    'kim@example.org': [2],
  },
};
const ENV = { TEAM_DOMAIN: TEAM, AUD, HOUSEHOLDS: JSON.stringify(TABLE) };
const NOW = 1_800_000_000_000;

const b64url = (bytes) => Buffer.from(bytes).toString('base64url');

async function keyPair(kid) {
  const pair = await crypto.subtle.generateKey(
    { name: 'RSASSA-PKCS1-v1_5', modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]), hash: 'SHA-256' },
    true,
    ['sign', 'verify'],
  );
  const jwk = await crypto.subtle.exportKey('jwk', pair.publicKey);
  return { kid, privateKey: pair.privateKey, jwk: { ...jwk, kid } };
}

const team = await keyPair('team-key');
const other = await keyPair('team-key'); // same id, not the team's key

async function token(claims = {}, { key = team, header = {} } = {}) {
  const head = b64url(JSON.stringify({ alg: 'RS256', kid: key.kid, typ: 'JWT', ...header }));
  const body = b64url(
    JSON.stringify({
      iss: `https://${TEAM}`,
      aud: [AUD],
      exp: NOW / 1000 + 600,
      nbf: NOW / 1000 - 10,
      email: 'alex@example.org',
      ...claims,
    }),
  );
  const signature = await crypto.subtle.sign('RSASSA-PKCS1-v1_5', key.privateKey, new TextEncoder().encode(`${head}.${body}`));
  return `${head}.${body}.${b64url(new Uint8Array(signature))}`;
}

let certCalls = 0;
const certsOf = (...keys) => async (url) => {
  certCalls += 1;
  assert.equal(url, `https://${TEAM}/cdn-cgi/access/certs`);
  return Response.json({ keys: keys.map((k) => k.jwk) });
};

async function ask(path, jwt, { method = 'GET', fetcher = certsOf(team), env = ENV } = {}) {
  const headers = jwt ? { 'Cf-Access-Jwt-Assertion': jwt } : {};
  return handle(new Request(`${ENTRY}${path}`, { method, headers }), env, fetcher, () => NOW);
}

beforeEach(() => {
  forgetKeys();
  certCalls = 0;
});

test('a member of one household is sent to it', async () => {
  const r = await ask('/', await token());
  assert.equal(r.status, 302);
  assert.equal(r.headers.get('Location'), 'https://smiths.example.org/');
  assert.equal(r.headers.get('Cache-Control'), 'no-store');
});

test('the path and query travel with them', async () => {
  const r = await ask('/kb/wiki/recipes/soup.md?c=abc&x=1', await token());
  assert.equal(r.headers.get('Location'), 'https://smiths.example.org/kb/wiki/recipes/soup.md?c=abc&x=1');
});

test('the address in the token is matched without regard to case', async () => {
  const r = await ask('/1on1', await token({ email: 'Alex@Example.org' }));
  assert.equal(r.headers.get('Location'), 'https://smiths.example.org/1on1');
});

test('no path can move the redirect off the household host', async () => {
  for (const path of ['//evil.example', '/\\evil.example', '/\\\\evil.example/x', '//evil.example/%2f..', '/@evil.example']) {
    const r = await ask(path, await token());
    assert.equal(r.status, 302, path);
    assert.equal(new URL(r.headers.get('Location')).host, 'smiths.example.org', path);
  }
});

test('a member of several is shown theirs and nobody else\'s', async () => {
  const r = await ask('/tasks?x=<b>', await token({ email: 'sam@example.org' }));
  assert.equal(r.status, 200);
  const html = await r.text();
  assert.match(html, /href="https:\/\/smiths\.example\.org\/tasks\?x=%3Cb%3E">smiths</);
  assert.match(html, /href="https:\/\/joneses\.example\.org\/tasks\?x=%3Cb%3E">joneses</);
  assert.doesNotMatch(html, /lees/);
  assert.doesNotMatch(html, /\w@\w/); // no address, theirs or anyone's
  assert.doesNotMatch(html, /<b>/);
  assert.match(r.headers.get('Content-Security-Policy'), /default-src 'none'/);
});

test('a household name is escaped in the picker', async () => {
  const table = { households: [['<i>a</i>', 'a.example.org'], ['b&c', 'b.example.org']], members: { 'alex@example.org': [0, 1] } };
  const r = await ask('/', await token(), { env: { ...ENV, HOUSEHOLDS: JSON.stringify(table) } });
  const html = await r.text();
  assert.doesNotMatch(html, /<i>/);
  assert.match(html, /b&#38;c/);
});

const REFUSAL = 'This address is not a member of a household here.\n';

async function refused(response) {
  assert.equal(response.status, 403);
  const body = await response.text();
  assert.equal(body, REFUSAL);
  assert.equal(response.headers.get('Location'), null);
}

test('a signed-in address in no household is refused, and told nothing', async () => {
  await refused(await ask('/', await token({ email: 'stranger@example.org' })));
});

test('an address that is only an object\'s own property name is not a member', async () => {
  for (const email of ['constructor', '__proto__', 'toString@', 'constructor@x']) {
    await refused(await ask('/', await token({ email })));
  }
});

test('no token is refused without asking for keys', async () => {
  await refused(await ask('/', null));
  assert.equal(certCalls, 0);
});

test('a token signed by another key is refused', async () => {
  await refused(await ask('/', await token({}, { key: other })));
});

test('a token with its claims changed after signing is refused', async () => {
  const [head, , signature] = (await token()).split('.');
  const forged = b64url(JSON.stringify({ iss: `https://${TEAM}`, aud: [AUD], exp: NOW / 1000 + 600, email: 'kim@example.org' }));
  await refused(await ask('/', `${head}.${forged}.${signature}`));
});

test('a token for another application, team or time is refused', async () => {
  await refused(await ask('/', await token({ aud: ['b'.repeat(64)] })));
  await refused(await ask('/', await token({ aud: 'b'.repeat(64) })));
  await refused(await ask('/', await token({ iss: 'https://other.cloudflareaccess.example' })));
  await refused(await ask('/', await token({ exp: NOW / 1000 - 1 })));
  await refused(await ask('/', await token({ exp: undefined })));
  await refused(await ask('/', await token({ nbf: NOW / 1000 + 3600 })));
});

test('an unsigned or differently signed token is refused', async () => {
  const [head, body] = (await token()).split('.');
  const none = b64url(JSON.stringify({ alg: 'none', kid: 'team-key' }));
  await refused(await ask('/', `${none}.${body}.`));
  await refused(await ask('/', `${head}.${body}.`));
  await refused(await ask('/', await token({}, { header: { alg: 'HS256' } })));
  await refused(await ask('/', 'not.a.token'));
  await refused(await ask('/', 'nonsense'));
});

test('a service token, which has no email, is not a person', async () => {
  await refused(await ask('/', await token({ email: undefined, common_name: 'abc.access' })));
});

test('an audience that was never set matches nothing', async () => {
  await refused(await ask('/', await token({ aud: [''] }), { env: { ...ENV, AUD: '' } }));
  await refused(await ask('/', await token({ aud: undefined }), { env: { ...ENV, AUD: undefined } }));
});

test('a table that cannot be read sends nobody anywhere', async () => {
  await refused(await ask('/', await token(), { env: { ...ENV, HOUSEHOLDS: 'not json' } }));
  const bad = { households: [['smiths', 'evil.example/x?']], members: { 'alex@example.org': [0, 7] } };
  await refused(await ask('/', await token(), { env: { ...ENV, HOUSEHOLDS: JSON.stringify(bad) } }));
});

test('the connector path answers 404, signed in or not', async () => {
  for (const path of ['/mcp', '/mcp/', '/mcp/anything']) {
    const r = await ask(path, await token());
    assert.equal(r.status, 404, path);
    assert.equal(r.headers.get('Location'), null);
  }
  assert.equal((await ask('/mcp', null)).status, 404);
  // A path that only starts with the same letters is an ordinary one.
  assert.equal((await ask('/mcpx', await token())).status, 302);
});

test('anything but a read is refused before the token is looked at', async () => {
  const r = await ask('/api/conversations', await token(), { method: 'POST' });
  assert.equal(r.status, 405);
  assert.equal(certCalls, 0);
});

test('the old service worker is answered in place, with one that removes itself', async () => {
  const r = await ask('/sw.js', null);
  assert.equal(r.status, 200);
  assert.match(r.headers.get('Content-Type'), /javascript/);
  assert.match(await r.text(), /registration\.unregister\(\)/);
});

test('the team\'s keys are fetched once and kept', async () => {
  const fetcher = certsOf(team);
  await ask('/', await token(), { fetcher });
  await ask('/', await token(), { fetcher });
  assert.equal(certCalls, 1);
});

test('a key id not held is looked for again, since keys rotate', async () => {
  const next = await keyPair('next-key');
  await ask('/', await token(), { fetcher: certsOf(team) });
  const r = await ask('/', await token({}, { key: next }), { fetcher: certsOf(team, next) });
  assert.equal(r.status, 302);
  assert.equal(certCalls, 2);
});

test('keys that cannot be fetched are a 503, not a refusal and not a pass', async () => {
  const down = async () => new Response('no', { status: 500 });
  const r = await ask('/', await token(), { fetcher: down });
  assert.equal(r.status, 503);
  assert.equal(r.headers.get('Location'), null);
});
