import { path, pdf, readClaims, permittedDocuments } from './relay-core.mjs';

const empty = new Uint8Array();

function reply(status, type = 'text/plain', body = empty) {
  // Fixed-size bodies let the edge supply Content-Length for the TaskService client.
  return new Response(body, {
    status,
    headers: {
      'Content-Type': type,
      'Cache-Control': 'private, no-store, no-transform',
      'X-Content-Type-Options': 'nosniff',
    },
  });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const match = path.exec(url.pathname);
    if (url.protocol !== 'https:' || url.origin !== env.RELAY_ORIGIN || url.search || !match ||
        request.method !== 'POST' || request.headers.has('transfer-encoding') ||
        (request.headers.get('content-length') ?? '0') !== '0') return reply(404);

    const [, installation, tenant, operation] = match;
    // Cloudflare exposes the binding bundle as a secret, never in the code or response.
    let bindings;
    try {
      bindings = JSON.parse(env.RELAY_BINDINGS);
    } catch {
      return reply(404);
    }
    if (!Array.isArray(bindings)) return reply(404);
    const binding = bindings.find(item => item?.installation === installation && item.tenant === tenant);
    if (!binding) return reply(404);
    const claims = readClaims(request.headers.get('Authorization'), binding, operation);
    if (!claims) return reply(404);

    if (request.body !== null) {
      const reader = request.body.getReader();
      const { done } = await reader.read();
      if (!done) {
        await reader.cancel();
        return reply(404);
      }
    }

    const permitted = permittedDocuments(binding, claims);
    if (operation === 'list') {
      const metadata = permitted.slice(0, 50).map(({ id, title, category, issuedOn }) => ({ id, title, category, issuedOn }));
      return reply(200, 'application/json', new TextEncoder().encode(JSON.stringify(metadata)));
    }
    return permitted.some(document => document.id === claims.document)
      ? reply(200, 'application/pdf', pdf) : reply(404);
  },
};
