const UPSTREAM_RELAY = 'https://fallguard-relay.marcoattck.workers.dev';

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname.startsWith('/api/')) {
      const targetUrl = `${UPSTREAM_RELAY}${url.pathname}${url.search}`;
      if (request.headers.get('Upgrade')?.toLowerCase() === 'websocket') {
        return fetch(targetUrl, request);
      }
      const headers = new Headers(request.headers);
      headers.delete('host');
      const init = {
        method: request.method,
        headers,
        redirect: 'manual',
      };
      if (request.method !== 'GET' && request.method !== 'HEAD') {
        init.body = request.body;
      }
      return fetch(targetUrl, init);
    }
    return env.ASSETS.fetch(request);
  },
};
