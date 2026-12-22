import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { GET, POST } from '../[...path]/route';

const fetchMock = vi.fn();
const headers = { host: 'localhost:3000' };

function ctx(path: string[]) {
  return { params: Promise.resolve({ path }) };
}

function lastUpstreamCall(): { url: string; init: RequestInit; headers: Headers } {
  const [url, init] = fetchMock.mock.calls.at(-1) as [string, RequestInit];
  return { url, init, headers: new Headers(init.headers) };
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  vi.stubEnv('MAPIG_BACKEND_URL', 'http://backend.test/');
  vi.stubEnv('MAPIG_API_KEY', 'secret-key');
  vi.stubEnv('VERCEL', '');
  vi.stubEnv('CORS_ORIGINS', 'http://localhost:3000, https://mapig.example.org');
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe('/api/mapig proxy route', () => {
  it('injects X-API-Key and forwards path, query, thread id and body', async () => {
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ ok: true }), {
        status: 201,
        headers: { 'content-type': 'application/json' },
      })
    );

    const req = new Request('http://app.test/api/mapig/v1/generate-items?debug=1', {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        'x-thread-id': 'thread-123',
        host: 'localhost:3000',
        origin: 'http://localhost:3000',
        'x-api-key': 'client-supplied',
        cookie: 'session=abc',
      },
      body: JSON.stringify({ construct_name: 'Grit' }),
    });
    const res = await POST(req, ctx(['v1', 'generate-items']));

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const { url, init, headers: sent } = lastUpstreamCall();
    expect(url).toBe('http://backend.test/v1/generate-items?debug=1');
    expect(init.method).toBe('POST');
    expect(sent.get('x-api-key')).toBe('secret-key');
    expect(sent.get('x-thread-id')).toBe('thread-123');
    expect(sent.get('origin')).toBeNull();
    expect(sent.get('content-type')).toBe('application/json');
    expect(sent.get('cookie')).toBeNull();
    expect(new TextDecoder().decode(init.body as ArrayBuffer)).toBe('{"construct_name":"Grit"}');
    expect(init.signal).toBe(req.signal);

    expect(res.status).toBe(201);
    expect(await res.json()).toEqual({ ok: true });
  });

  it('omits X-API-Key when MAPIG_API_KEY is unset', async () => {
    vi.stubEnv('MAPIG_API_KEY', '');
    fetchMock.mockResolvedValue(new Response('{"status":"ok"}', { status: 200 }));

    await GET(new Request('http://app.test/api/mapig/healthz', { headers }), ctx(['healthz']));

    const { url, headers: sent } = lastUpstreamCall();
    expect(url).toBe('http://backend.test/healthz');
    expect(sent.has('x-api-key')).toBe(false);
  });

  it('passes upstream error status and body through', async () => {
    fetchMock.mockResolvedValue(
      new Response('{"detail":"busy"}', {
        status: 429,
        headers: { 'content-type': 'application/json', 'retry-after': '5' },
      })
    );

    const res = await GET(
      new Request('http://app.test/api/mapig/v1/runs/abc/status', { headers }),
      ctx(['v1', 'runs', 'abc', 'status'])
    );

    expect(res.status).toBe(429);
    expect(res.headers.get('retry-after')).toBe('5');
    expect(await res.json()).toEqual({ detail: 'busy' });
  });

  it.each([
    [['admin']],
    [['v1']],
    [['docs']],
    [['openapi.json']],
    [['healthz', 'extra']],
    [['v1', '..', 'admin']],
    [['v1', 'setup']],
    [['v1', 'setup-status']],
    [['v1', 'SETUP']],
    [['v1', 'setup/']],
    [['v1', '%73etup']],
    [['v1/setup']],
  ])('rejects non-allowlisted path %j with 404', async (path) => {
    const res = await POST(new Request(`http://app.test/api/mapig/${path.join('/')}`, { method: 'POST' }), ctx(path));
    expect(res.status).toBe(404);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  async function statuses(host: string, origin?: string) {
    fetchMock.mockImplementation(async () => new Response('{}', { status: 200 }));
    const headers: Record<string, string> = origin === undefined ? { host } : { host, origin };
    const url = 'http://app.test/api/mapig/v1/run-evaluation';
    const get = await GET(new Request(url, { headers }), ctx(['v1', 'run-evaluation']));
    const post = await POST(new Request(url, { method: 'POST', headers }), ctx(['v1', 'run-evaluation']));
    return [get.status, post.status];
  }

  it.each([
    ['localhost:3001', 'http://localhost:3001'],
    ['127.0.0.1:3000', undefined],
    ['192.168.1.20:3000', 'http://192.168.1.20:3000'],
    ['[::1]:3000', 'http://[::1]:3000'],
    ['mapig.example.org', 'https://mapig.example.org'],
    ['localhost:3000', 'https://mapig.example.org'],
  ])('accepts host %s with origin %s', async (host, origin) => {
    expect(await statuses(host, origin)).toEqual([200, 200]);
  });

  it.each([
    ['rebound.example:3000', 'http://rebound.example:3000'],
    ['rebound.example:3000', undefined],
    ['127.0.0.1.rebound.example', undefined],
    ['localhost:3000', 'https://evil.example'],
    ['localhost:3000', 'http://localhost:81'],
    ['localhost:3000', 'null'],
    ['', undefined],
  ])('refuses host %s with origin %s', async (host, origin) => {
    vi.stubEnv('CORS_ORIGINS', 'https://mapig.example.org,');
    expect(await statuses(host, origin)).toEqual([403, 403]);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('accepts a listed page behind a proxy that rewrites the host', async () => {
    expect(await statuses('web:3000', 'https://mapig.example.org')).toEqual([200, 200]);
    expect(await statuses('web:3000')).toEqual([403, 403]);
    expect(await statuses('web:3000', 'http://web:3000')).toEqual([403, 403]);
  });

  it('reads the listed addresses with a trailing slash and ignores entries that are none', async () => {
    vi.stubEnv('CORS_ORIGINS', 'not an address, web:3000, https://mapig.example.org/');
    expect(await statuses('mapig.example.org')).toEqual([200, 200]);
    expect(await statuses('localhost:3000', 'https://mapig.example.org')).toEqual([200, 200]);
    expect(await statuses('web:3000', 'null')).toEqual([403, 403]);
    expect(await statuses('')).toEqual([403, 403]);
  });

  it('trusts the host on Vercel but still refuses another site', async () => {
    vi.stubEnv('VERCEL', '1');
    expect(await statuses('mapig.vercel.app', 'https://mapig.vercel.app')).toEqual([200, 200]);
    expect(await statuses('mapig.vercel.app', 'https://evil.example')).toEqual([403, 403]);
  });

  it('re-encodes path segments so an encoded slash cannot escape v1/', async () => {
    fetchMock.mockResolvedValue(new Response('{}', { status: 200 }));

    await GET(new Request('http://app.test/api/mapig/v1/runs/x', { headers }), ctx(['v1', 'runs', 'a/../../admin', 'status']));

    expect(lastUpstreamCall().url).toBe('http://backend.test/v1/runs/a%2F..%2F..%2Fadmin/status');
  });

  it('streams SSE through unbuffered with no-cache headers', async () => {
    const encoder = new TextEncoder();
    const upstreamBody = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(encoder.encode('data: {"type":"start"}\n\n'));
        controller.enqueue(encoder.encode('data: {"type":"complete"}\n\n'));
        controller.close();
      },
    });
    fetchMock.mockResolvedValue(
      new Response(upstreamBody, {
        status: 200,
        headers: { 'content-type': 'text/event-stream; charset=utf-8' },
      })
    );

    const res = await POST(
      new Request('http://app.test/api/mapig/v1/generate-items-stream', {
        method: 'POST',
        headers: { ...headers, 'content-type': 'application/json' },
        body: '{}',
      }),
      ctx(['v1', 'generate-items-stream'])
    );

    expect(res.status).toBe(200);
    expect(res.headers.get('content-type')).toBe('text/event-stream');
    expect(res.headers.get('cache-control')).toBe('no-cache, no-transform');
    expect(res.headers.get('x-accel-buffering')).toBe('no');
    // The upstream stream object is handed through as-is (no buffering).
    expect(res.body).toBe(upstreamBody);
    expect(await res.text()).toBe('data: {"type":"start"}\n\ndata: {"type":"complete"}\n\n');
  });

  it('returns 502 when the backend is unreachable', async () => {
    fetchMock.mockRejectedValue(new TypeError('fetch failed'));
    const errSpy = vi.spyOn(console, 'error').mockImplementation(() => {});

    const res = await GET(new Request('http://app.test/api/mapig/healthz', { headers }), ctx(['healthz']));

    expect(res.status).toBe(502);
    errSpy.mockRestore();
  });
});
