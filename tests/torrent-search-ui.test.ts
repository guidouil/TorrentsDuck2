import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';
import { transpile } from 'typescript';
import { afterEach, describe, expect, it, vi } from 'vitest';

function memoryStorage() {
  const values = new Map<string, string>();
  return {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => { values.set(key, value); },
    removeItem: (key: string) => { values.delete(key); }
  };
}

function mountSearch(api: ReturnType<typeof vi.fn>, enabled = true, options: { storage?: Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>; userId?: string } = {}) {
  let mount = () => () => {};
  let derived = 0;
  const effects: (() => void)[] = [];
  const script = readFileSync(new URL('../src/routes/(app)/search/+page.svelte', import.meta.url), 'utf8').split('<script lang="ts">')[1].split('</script>')[0].replace(/^\s*import .+;\s*$/gm, '');
  const context: Record<string, any> = {
    api, setTimeout, clearTimeout, URLSearchParams,
    localStorage: options.storage ?? memoryStorage(),
    $t: { torrentAdded: 'Added', searchSizeRange: 'Invalid size range' },
    $props: () => ({ data: { user: { id: options.userId ?? 'member', role: 'member', canManageSources: false } } }),
    onMount: (callback: () => () => void) => { mount = callback; },
    $state: (value: unknown) => value,
    $effect: (callback: () => void) => { effects.push(callback); },
    $derived: (value: unknown) => Array.isArray(value) && derived++ === 0 ? enabled ? [{ id: 'source', installed: true, enabled: true }] : [] : value
  };
  runInNewContext(transpile(`${script}\nglobalThis.search = { startSearch, poll, add, applyFilters, query: (value, selectedSource = '') => { query = value; source = selectedSource; }, controls: (value) => { sort = value.sort; minSeeders = value.minSeeders; minSize = value.minSize; maxSize = value.maxSize; currentPage = value.page ?? 1; }, state: () => ({ query, source, searchId, results, total, running, starting, fetching, interrupted, searched, error, added, adding, notice, currentPage, sort, minSeeders, minSize, maxSize, filters, truncated, diagnostic, sourceDiagnostics }) };`), context);
  const flushEffects = () => { for (const effect of effects) effect(); };
  return { ...context.search, mount: () => { const unmount = mount(); flushEffects(); return unmount; }, flushEffects, event: { preventDefault: vi.fn() } };
}

function defaultAPI() {
  return vi.fn().mockImplementation(async (url: string, options?: RequestInit) => {
    if (url === '/api/search/sources') return { sources: [], canManage: false };
    if (url === '/api/search' && options?.method === 'POST') return { id: 'current' };
    if (url.startsWith('/api/search?')) return { results: [], total: 0, running: false };
    return { ok: true };
  });
}

afterEach(() => vi.useRealTimers());

describe('torrent search lifecycle', () => {
  it('ignores empty searches and searches without enabled sources', async () => {
    const api = defaultAPI();
    const empty = mountSearch(api);
    empty.query(' \n ');
    await empty.startSearch(empty.event);
    const unavailable = mountSearch(api, false);
    unavailable.query('Ubuntu');
    await unavailable.startSearch(unavailable.event);
    expect(api).not.toHaveBeenCalled();
  });

  it('prevents duplicate submissions and deletes a job returned after navigation away', async () => {
    let complete!: (value: { id: string }) => void;
    const api = defaultAPI().mockImplementation(async (url: string, options?: RequestInit) => {
      if (url === '/api/search/sources') return { sources: [], canManage: false };
      if (options?.method === 'POST') return new Promise((resolve) => { complete = resolve; });
      return { ok: true };
    });
    const search = mountSearch(api);
    const unmount = search.mount();
    search.query('Ubuntu');
    const pending = search.startSearch(search.event);
    await search.startSearch(search.event);
    expect(api.mock.calls.filter(([, options]) => options?.method === 'POST')).toHaveLength(1);
    unmount();
    complete({ id: 'late-job' });
    await pending;
    expect(api).toHaveBeenCalledWith('/api/search', expect.objectContaining({ method: 'DELETE', body: JSON.stringify({ id: 'late-job' }) }));
    expect(api.mock.calls.some(([url]) => url.startsWith('/api/search?'))).toBe(false);
  });

  it('ignores a previous result request after a newer search starts', async () => {
    let complete!: (value: unknown) => void;
    const api = defaultAPI().mockImplementation(async (url: string, options?: RequestInit) => {
      if (url.includes('id=old')) return new Promise((resolve) => { complete = resolve; });
      if (options?.method === 'POST') return { id: 'new' };
      return { results: [{ name: 'new result' }], total: 1, running: false };
    });
    const search = mountSearch(api);
    const oldRequest = search.poll('old', 0);
    search.query('Ubuntu');
    await search.startSearch(search.event);
    complete({ results: [{ name: 'old result' }], total: 1, running: true });
    await oldRequest;
    expect(search.state().results).toEqual([{ name: 'new result' }]);
    expect(search.state().running).toBe(false);
  });

  it('cancels polling and keeps the current search on unmount', async () => {
    vi.useFakeTimers();
    const api = defaultAPI().mockImplementation(async (url: string, options?: RequestInit) => {
      if (url === '/api/search/sources') return { sources: [], canManage: false };
      if (options?.method === 'POST') return { id: 'running' };
      if (url.startsWith('/api/search?')) return { results: [], total: 0, running: true };
      return { ok: true };
    });
    const search = mountSearch(api);
    const unmount = search.mount();
    search.query('Ubuntu');
    await search.startSearch(search.event);
    expect(vi.getTimerCount()).toBe(1);
    unmount();
    await vi.advanceTimersByTimeAsync(2000);
    expect(api.mock.calls.filter(([url]) => url.startsWith('/api/search?'))).toHaveLength(1);
    expect(api.mock.calls.some(([, options]) => options?.method === 'DELETE')).toBe(false);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('restores the saved page, results and draft filters without starting another search', async () => {
    const storage = memoryStorage();
    const result = { name: 'Ubuntu', size: 2 * 1024 ** 3, seeders: 12, leechers: 1, url: 'magnet:?xt=urn:btih:0123456789012345678901234567890123456789', descriptionUrl: '', source: 'Example', publishedAt: null };
    const page = { results: [result], total: 250, running: false, truncated: true };
    const api = defaultAPI().mockImplementation(async (url: string, options?: RequestInit) => {
      if (url === '/api/search/sources') return { sources: [{ id: 'source', installed: true, enabled: true }], canManage: false };
      if (url === '/api/search' && options?.method === 'POST') return { id: 'current' };
      if (url.startsWith('/api/search?')) return page;
      return { ok: true };
    });
    const first = mountSearch(api, true, { storage });
    const leave = first.mount();
    first.query('Ubuntu', 'source');
    await first.startSearch(first.event);
    first.controls({ sort: 'date', minSeeders: 5, minSize: 1.5, maxSize: 4 });
    await first.applyFilters();
    await first.add(result);
    first.controls({ sort: 'name', minSeeders: -1, minSize: 2, maxSize: 5, page: 3 });
    first.flushEffects();
    leave();

    let complete!: (value: typeof page) => void;
    const resumedAPI = defaultAPI().mockImplementation(async (url: string) => {
      if (url === '/api/search/sources') return { sources: [{ id: 'source', installed: true, enabled: true }], canManage: false };
      return new Promise((resolve) => { complete = resolve; });
    });
    const restored = mountSearch(resumedAPI, true, { storage });
    const leaveRestored = restored.mount();
    expect(restored.state()).toMatchObject({
      query: 'Ubuntu', source: 'source', searchId: 'current', results: [result], total: 250,
      searched: true, currentPage: 3, sort: 'name', minSeeders: -1, minSize: 2, maxSize: 5,
      filters: { sort: 'date', minSeeders: 5, minSize: 1.5 * 1024 ** 3, maxSize: 4 * 1024 ** 3 },
      truncated: true, added: [result.url]
    });
    const [url] = resumedAPI.mock.calls.find(([url]) => url.startsWith('/api/search?'))!;
    expect(Object.fromEntries(new URL(`http://localhost${url}`).searchParams)).toEqual({
      id: 'current', offset: '200', sort: 'date', minSeeders: '5', minSize: String(1.5 * 1024 ** 3), maxSize: String(4 * 1024 ** 3)
    });
    expect(resumedAPI.mock.calls.some(([, options]) => options?.method === 'POST')).toBe(false);
    complete(page);
    await vi.waitFor(() => expect(restored.state().fetching).toBe(false));
    expect(restored.state().source).toBe('source');
    leaveRestored();
  });

  it('returns to all sources when the saved source has been disabled', async () => {
    const storage = memoryStorage();
    const first = mountSearch(defaultAPI(), true, { storage });
    const leave = first.mount();
    await Promise.resolve();
    first.query('Ubuntu', 'source');
    first.flushEffects();
    leave();
    const api = defaultAPI().mockImplementation(async (url: string, options?: RequestInit) => {
      if (url === '/api/search/sources') return { sources: [{ id: 'source', installed: true, enabled: false }, { id: 'other', installed: true, enabled: true }], canManage: false };
      if (options?.method === 'POST') return { id: 'current' };
      return { results: [], total: 0, running: false, truncated: false };
    });
    const restored = mountSearch(api, true, { storage });
    const leaveRestored = restored.mount();
    await vi.waitFor(() => expect(restored.state().source).toBe(''));
    expect(restored.state().query).toBe('Ubuntu');
    await restored.startSearch(restored.event);
    expect(api).toHaveBeenCalledWith('/api/search', { method: 'POST', body: JSON.stringify({ query: 'Ubuntu' }) });
    leaveRestored();
  });

  it('resumes polling a running search after returning to the page', async () => {
    vi.useFakeTimers();
    const storage = memoryStorage();
    const api = defaultAPI().mockImplementation(async (url: string, options?: RequestInit) => {
      if (url === '/api/search/sources') return { sources: [], canManage: false };
      if (options?.method === 'POST') return { id: 'running' };
      if (url.startsWith('/api/search?')) return { results: [], total: 0, running: true, truncated: false };
      return { ok: true };
    });
    const first = mountSearch(api, true, { storage });
    const leave = first.mount();
    first.query('Ubuntu');
    await first.startSearch(first.event);
    first.flushEffects();
    leave();
    api.mockClear();
    const restored = mountSearch(api, true, { storage });
    const leaveRestored = restored.mount();
    await vi.advanceTimersByTimeAsync(1500);
    expect(api.mock.calls.filter(([url]) => url.startsWith('/api/search?'))).toHaveLength(2);
    expect(api.mock.calls.some(([, options]) => options?.method === 'POST')).toBe(false);
    expect(restored.state().running).toBe(true);
    leaveRestored();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('keeps saved searches separate between accounts in the same browser', () => {
    const storage = memoryStorage();
    const first = mountSearch(defaultAPI(), true, { storage, userId: 'alice' });
    const leave = first.mount();
    first.query('Ubuntu');
    first.flushEffects();
    leave();
    const other = mountSearch(defaultAPI(), true, { storage, userId: 'bob' });
    const leaveOther = other.mount();
    expect(other.state()).toMatchObject({ query: '', results: [], searchId: '', searched: false });
    leaveOther();
    const restored = mountSearch(defaultAPI(), true, { storage, userId: 'alice' });
    const leaveRestored = restored.mount();
    expect(restored.state().query).toBe('Ubuntu');
    leaveRestored();
  });

  it.each(['{broken', 'null', '{"query":23,"results":{}}'])('ignores invalid saved state: %s', (value) => {
    const storage = memoryStorage();
    storage.setItem('torrentduck.search.v1:member', value);
    const api = defaultAPI();
    const search = mountSearch(api, true, { storage });
    const leave = search.mount();
    expect(search.state()).toMatchObject({ query: '', searchId: '', results: [], currentPage: 1, searched: false });
    expect(api.mock.calls.some(([url]) => url.startsWith('/api/search?'))).toBe(false);
    leave();
  });

  it('still searches when browser storage is unavailable', async () => {
    const storage = {
      getItem: () => { throw new Error('Storage blocked'); },
      setItem: () => { throw new Error('Quota exceeded'); },
      removeItem: () => { throw new Error('Storage blocked'); }
    };
    const api = defaultAPI();
    const search = mountSearch(api, true, { storage });
    const leave = search.mount();
    search.query('Ubuntu');
    await search.startSearch(search.event);
    expect(() => search.flushEffects()).not.toThrow();
    expect(search.state()).toMatchObject({ searchId: 'current', error: '', searched: true });
    leave();
  });

  it('keeps cached results when the restored job has expired', async () => {
    const storage = memoryStorage();
    const result = { name: 'Ubuntu', size: 1, seeders: 1, leechers: 0, url: 'search:current:0', descriptionUrl: '', source: 'Example', publishedAt: null };
    const api = defaultAPI().mockImplementation(async (url: string, options?: RequestInit) => {
      if (url === '/api/search/sources') return { sources: [], canManage: false };
      if (options?.method === 'POST') return { id: 'current' };
      return { results: [result], total: 1, running: false, truncated: false };
    });
    const first = mountSearch(api, true, { storage });
    const leave = first.mount();
    first.query('Ubuntu');
    await first.startSearch(first.event);
    first.flushEffects();
    leave();
    const expiredAPI = defaultAPI().mockImplementation(async (url: string) => {
      if (url === '/api/search/sources') return { sources: [], canManage: false };
      throw Object.assign(new Error('Search expired'), { status: 404 });
    });
    const restored = mountSearch(expiredAPI, true, { storage });
    const leaveRestored = restored.mount();
    await vi.waitFor(() => expect(restored.state().searchId).toBe(''));
    expect(restored.state()).toMatchObject({ query: 'Ubuntu', results: [result], searched: true, interrupted: true, running: false });
    expiredAPI.mockClear();
    await restored.add(result);
    expect(expiredAPI).not.toHaveBeenCalled();
    leaveRestored();
  });

  it('allows retrying a failed add and marks only successful additions', async () => {
    const api = defaultAPI().mockRejectedValueOnce(new Error('Disk reserve')).mockResolvedValue({ ok: true });
    const search = mountSearch(api);
    const result = { url: 'magnet:?xt=urn:btih:0123456789012345678901234567890123456789' };
    await search.add(result);
    expect(search.state()).toMatchObject({ added: [], adding: '', error: 'Disk reserve' });
    await search.add(result);
    await search.add(result);
    expect(api).toHaveBeenCalledTimes(2);
    expect(api).toHaveBeenLastCalledWith('/api/torrents', { method: 'POST', body: JSON.stringify({ source: result.url }) });
    expect(search.state()).toMatchObject({ added: [result.url], notice: 'Added' });
  });

  it('requests global sorting and size filters in bytes from the first page', async () => {
    const api = defaultAPI();
    const search = mountSearch(api);
    search.query('Ubuntu');
    await search.startSearch(search.event);
    search.controls({ sort: 'date', minSeeders: 5, minSize: 1.5, maxSize: 4, page: 3 });
    search.applyFilters();
    const [url] = api.mock.calls.at(-1)!;
    const params = new URL(`http://localhost${url}`).searchParams;
    expect(Object.fromEntries(params)).toEqual({ id: 'current', offset: '0', sort: 'date', minSeeders: '5', minSize: String(1.5 * 1024 ** 3), maxSize: String(4 * 1024 ** 3) });
    expect(search.state().currentPage).toBe(1);
  });

  it('keeps the current query when the minimum size exceeds the maximum', async () => {
    const api = defaultAPI();
    const search = mountSearch(api);
    search.query('Ubuntu');
    await search.startSearch(search.event);
    api.mockClear();
    search.controls({ sort: 'seeders', minSize: 4, maxSize: 1 });
    search.applyFilters();
    expect(api).not.toHaveBeenCalled();
    expect(search.state().error).toBe('Invalid size range');
  });

  it('preserves a source diagnostic alongside results from healthy sources', async () => {
    const diagnostics = [{ source: 'Example', message: 'Unsupported format', diagnostic: 'Safe report' }];
    const api = defaultAPI().mockResolvedValue({ results: [{ name: 'Ubuntu' }], total: 1, running: false, diagnostics });
    const search = mountSearch(api);
    await search.poll('current', 0);
    expect(search.state()).toMatchObject({ results: [{ name: 'Ubuntu' }], sourceDiagnostics: diagnostics });
  });

  it('keeps the protected torrent-add diagnostic without including the result token', async () => {
    const api = defaultAPI();
    const search = mountSearch(api);
    search.query('Ubuntu');
    await search.startSearch(search.event);
    api.mockRejectedValue(Object.assign(new Error('Source failed'), { diagnostic: 'Safe report' }));
    await search.add({ url: 'search:private-token:0' });
    expect(search.state()).toMatchObject({ diagnostic: 'Safe report', error: 'Source failed' });
    expect(search.state().diagnostic).not.toContain('private-token');
  });
});
