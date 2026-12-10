import assert from 'node:assert/strict';
import { createHmac } from 'node:crypto';
import { resolve } from 'node:path';
import test from 'node:test';
import { pathToFileURL } from 'node:url';

const { default: worker } = await import(pathToFileURL(resolve(process.env.RELAY_BUILD, 'relay-worker.mjs')));
const origin = 'https://taskservice-ziemer-synthetic-relay.test.workers.dev';
const binding = {
  installation: '1c6b5b67-ac01-4fe6-9751-9af566075342',
  tenant: '65359e68-dda7-42d7-a560-6f4363c40540',
  tenantReference: 'ziemer-synthetic-canary',
  secret: Buffer.alloc(32, 1).toString('base64url'),
};
const { installation, tenant, tenantReference } = binding;
const doc = { id: '00db20e4-035a-48ec-bb2f-deed0337c7f7', title: 'Synthetic TaskService ERP Invoice',
  category: 'invoice', issuedOn: '2026-01-01' };
binding.documents = [{ ...doc, customerNumber: 'ZIEMER-CANARY',
  contacts: [{ reference: 'ziemer-canary', role: 'primary' }] }];
const environment = { RELAY_ORIGIN: origin, RELAY_BINDINGS: JSON.stringify([binding]) };
const route = `/synthetic-relay/v1/installations/${installation}/tenants/${tenant}/documents/`;

function token(operation, claims = {}, key = binding.secret) {
  const payload = Buffer.from(JSON.stringify({
    audience: 'erp-relay-synthetic-v1', installation, tenant, tenantReference, operation,
    expires: Math.floor(Date.now() / 1000) + 25,
    role: 'primary', categories: ['invoice'], document: operation === 'download' ? doc.id : null,
    customerNumber: 'ZIEMER-CANARY', contactReference: 'ziemer-canary', ...claims,
  })).toString('base64url');
  return `Bearer ${payload}.${createHmac('sha256', Buffer.from(key, 'base64url')).update(payload, 'ascii').digest('base64url')}`;
}

function request(operation, proof, url = origin + route + operation, options = {}) {
  const headers = proof ? { Authorization: proof } : {};
  return worker.fetch(new Request(url, { method: 'POST', headers, ...options }), environment);
}

test('lists only public metadata and returns the connector PDF', async () => {
  const list = await request('list', token('list'));
  assert.equal(list.status, 200);
  assert.equal(list.headers.get('Content-Type'), 'application/json');
  assert.match(list.headers.get('Cache-Control'), /no-store/);
  assert.deepEqual(await list.json(), [doc]);
  const pdf = await request('download', token('download'));
  assert.equal(pdf.status, 200);
  assert.equal(pdf.headers.get('Content-Type'), 'application/pdf');
  const bytes = Buffer.from(await pdf.arrayBuffer()).toString();
  assert.match(bytes, /^%PDF-1\.4\n/);
  assert.match(bytes, /startxref\n\d+\n%%EOF\n$/);
});

test('rejects anonymous, malformed, wrongly signed, expired, and overlong proofs', async () => {
  const invalid = [undefined, 'Bearer malformed', token('list', {}, Buffer.alloc(32, 2).toString('base64url')),
    token('list', { expires: Math.floor(Date.now() / 1000) - 1 }),
    token('list', { expires: Math.floor(Date.now() / 1000) + 90 }),
    token('list', { audience: 'erp-relay' })];
  for (const proof of invalid) {
    const response = await request('list', proof);
    assert.equal(response.status, 404);
    assert.equal(await response.text(), '');
  }
});

test('rejects mismatched installation, tenant, external reference, operation, and document', async () => {
  const other = '9c976073-2961-463d-addb-c6865cb41aeb';
  for (const claims of [{ installation: other }, { tenant: other }, { tenantReference: 'foreign' },
    { operation: 'list' }, { document: other }]) {
    assert.equal((await request('download', token('download', claims))).status, 404);
  }
  assert.equal((await request('list', token('list'), origin + route.replace(tenant, other) + 'list')).status, 404);
});

test('confines the PDF to the assigned customer, contact, role, and category', async () => {
  for (const claims of [{ customerNumber: 'other' }, { contactReference: 'other' },
    { role: 'contact' }, { categories: ['report'] }]) {
    assert.deepEqual(await (await request('list', token('list', claims))).json(), []);
    assert.equal((await request('download', token('download', claims))).status, 404);
  }
});

test('rejects other origins, query strings, methods and request bodies', async () => {
  const proof = token('list');
  assert.equal((await request('list', proof, 'https://other.invalid' + route + 'list')).status, 404);
  assert.equal((await request('list', proof, origin + route + 'list?foo=bar')).status, 404);
  assert.equal((await request('list', proof, undefined, { method: 'GET' })).status, 404);
  assert.equal((await request('list', proof, undefined, { body: 'unexpected' })).status, 404);
});
