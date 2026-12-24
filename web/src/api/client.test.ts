/* client.ts 鉴权队列测试：并发等待、成功放行、超时拒绝、generation 幂等、probeToken 超时与网络异常、Blob 复用。 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  ApiError,
  AUTH_TIMEOUT_MS,
  PROBE_TIMEOUT_MS,
  __getAuthStateForTest,
  __resetAuthStateForTest,
  getStats,
  exportLogsCsv,
  onUnauthorized,
  notifyAuthResolved,
  notifyAuthFailed,
  probeToken,
} from '@/api/client'

// 辅助：构造最小 Response 替身（满足 request / probeToken / requestBlob 所需字段）
function mockResponse(
  status: number,
  body: unknown = null,
  headers: Record<string, string> = {},
): Response {
  const ok = status >= 200 && status < 300
  const headerMap = new Map(Object.entries(headers).map(([k, v]) => [k.toLowerCase(), v]))
  return {
    status,
    ok,
    headers: {
      get: (k: string) => headerMap.get(k.toLowerCase()) ?? null,
    } as Headers,
    json: async () => body,
    text: async () => (typeof body === 'string' ? body : JSON.stringify(body)),
    blob: async () => new Blob([typeof body === 'string' ? body : JSON.stringify(body)], { type: 'text/csv' }),
  } as unknown as Response
}

beforeEach(() => {
  vi.useFakeTimers()
  __resetAuthStateForTest()
  localStorage.clear()
  vi.stubGlobal('fetch', vi.fn())
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  __resetAuthStateForTest()
})

describe('401 等待队列', () => {
  it('并发 401 仅触发一次 onUnauthorized，登录成功后全部重试并成功', async () => {
    const onAuth = vi.fn()
    const off = onUnauthorized(onAuth)
    const fetchMock = vi.mocked(fetch)

    // 3 次首轮 401，成功放行后 3 次 200（带 Stats 最小体）
    let call = 0
    fetchMock.mockImplementation(async () => {
      call++
      if (call <= 3) return mockResponse(401, { error: 'unauthorized' })
      return mockResponse(200, {
        keys: [],
        total_keys: 0,
        active_keys: 0,
        total_requests: 0,
        total_errors: 0,
        total_credits: 0,
        recent_24h: {},
        logs: [],
        aggregate: { total_keys: 0, active_keys: 0, exhausted_count: 0, total_limit: 0, total_used: 0, remaining: 0, usage_pct: 0 },
        anomalies: [],
      })
    })

    const p1 = getStats()
    const p2 = getStats()
    const p3 = getStats()

    // 让首轮 fetch 结算并进入 waitForAuth
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    await Promise.resolve()

    expect(onAuth).toHaveBeenCalledTimes(1)
    expect(__getAuthStateForTest()).toMatchObject({ promptActive: true, waitersCount: 3, hasTimer: true })

    // 登录成功放行
    notifyAuthResolved()
    // 放行后的 rawFetch 需要一轮微任务
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    await Promise.resolve()

    const [r1, r2, r3] = await Promise.all([p1, p2, p3])
    expect(r1.total_keys).toBe(0)
    expect(r2.total_keys).toBe(0)
    expect(r3.total_keys).toBe(0)
    expect(__getAuthStateForTest()).toMatchObject({ promptActive: false, waitersCount: 0, hasTimer: false })
    // 6 次 fetch：各一次 401 + 各一次重试 200
    expect(fetchMock).toHaveBeenCalledTimes(6)

    off()
  })

  it('超时后以 ApiError 401 拒绝所有等待者并清理定时器/标记', async () => {
    const fetchMock = vi.mocked(fetch)
    fetchMock.mockResolvedValue(mockResponse(401, { error: 'unauthorized' }))

    const p1 = getStats()
    const p2 = getStats()
    // 预先标记为已处理，避免计时器触发时的 unhandledRejection 警告
    p1.catch(() => {})
    p2.catch(() => {})

    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()

    expect(__getAuthStateForTest()).toMatchObject({ promptActive: true, waitersCount: 2, hasTimer: true })

    // 推进到超时前一刻仍 pending
    await vi.advanceTimersByTimeAsync(AUTH_TIMEOUT_MS - 10)
    // 等待微任务确保未提前 reject
    await Promise.resolve()
    expect(__getAuthStateForTest().hasTimer).toBe(true)

    // 触发超时
    await vi.advanceTimersByTimeAsync(10)
    await Promise.resolve()
    await Promise.resolve()

    await expect(p1).rejects.toBeInstanceOf(ApiError)
    await expect(p1).rejects.toMatchObject({ status: 401 })
    await expect(p2).rejects.toBeInstanceOf(ApiError)
    // 鉴权标记与定时器已清理，不死锁
    expect(__getAuthStateForTest()).toMatchObject({ promptActive: false, waitersCount: 0, hasTimer: false })
  })

  it('超时后后续请求可开启新一轮等待（generation 隔离）', async () => {
    const fetchMock = vi.mocked(fetch)
    fetchMock.mockResolvedValue(mockResponse(401, { error: 'unauthorized' }))

    const p1 = getStats()
    p1.catch(() => {})
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    const genBefore = __getAuthStateForTest().generation
    expect(genBefore).toBe(0)
    await vi.advanceTimersByTimeAsync(AUTH_TIMEOUT_MS)
    await Promise.resolve()
    await expect(p1).rejects.toBeInstanceOf(ApiError)
    const mid = __getAuthStateForTest()
    expect(mid.generation).toBe(1)
    expect(mid.promptActive).toBe(false)

    // 新 401 应该触发新 generation 的新等待
    const onAuth = vi.fn()
    const off = onUnauthorized(onAuth)
    fetchMock.mockClear()
    // 新轮：先 401，再成功
    let c = 0
    fetchMock.mockImplementation(async () => {
      c++
      if (c === 1) return mockResponse(401, {})
      return mockResponse(200, {
        keys: [],
        total_keys: 1,
        active_keys: 1,
        total_requests: 0,
        total_errors: 0,
        total_credits: 0,
        recent_24h: {},
        logs: [],
        aggregate: { total_keys: 0, active_keys: 0, exhausted_count: 0, total_limit: 0, total_used: 0, remaining: 0, usage_pct: 0 },
        anomalies: [],
      })
    })
    const p2 = getStats()
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    expect(__getAuthStateForTest()).toMatchObject({ promptActive: true, waitersCount: 1, generation: 1, hasTimer: true })
    expect(onAuth).toHaveBeenCalledTimes(1)

    notifyAuthResolved()
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    await expect(p2).resolves.toMatchObject({ total_keys: 1 })
    expect(__getAuthStateForTest().generation).toBe(2)
    // 幂等：重复 resolve 不影响新 generation
    notifyAuthResolved()
    expect(__getAuthStateForTest().generation).toBe(2)

    off()
  })

  it('notifyAuthFailed 主动拒绝所有等待者（可识别 ApiError）', async () => {
    const fetchMock = vi.mocked(fetch)
    fetchMock.mockResolvedValue(mockResponse(401, {}))
    const p1 = getStats()
    const p2 = getStats()
    p1.catch(() => {})
    p2.catch(() => {})
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    expect(__getAuthStateForTest().waitersCount).toBe(2)

    notifyAuthFailed('令牌无效')
    await Promise.resolve()
    await Promise.resolve()

    await expect(p1).rejects.toMatchObject({ status: 401, message: '令牌无效' })
    await expect(p2).rejects.toMatchObject({ status: 401 })
    expect(__getAuthStateForTest()).toMatchObject({ promptActive: false, waitersCount: 0, hasTimer: false })
    // 幂等：重复 failed 不额外 bump generation
    const gen = __getAuthStateForTest().generation
    notifyAuthFailed()
    expect(__getAuthStateForTest().generation).toBe(gen)
  })

  it('requestBlob 401 同样受队列约束：成功放行返回 Blob，超时则抛 ApiError', async () => {
    const fetchMock = vi.mocked(fetch)
    // 首轮 401，成功重试返回带 header 的 blob
    let n = 0
    fetchMock.mockImplementation(async () => {
      n++
      if (n === 1) return mockResponse(401, {})
      return mockResponse(200, 'a,b\n1,2', { 'content-disposition': 'attachment; filename="logs.csv"' })
    })
    const blobP = exportLogsCsv({ limit: 1 })
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    expect(__getAuthStateForTest().waitersCount).toBe(1)
    notifyAuthResolved()
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    const res = await blobP
    expect(res.filename).toBe('logs.csv')
    expect(res.blob).toBeInstanceOf(Blob)

    // 超时路径
    __resetAuthStateForTest()
    n = 0
    fetchMock.mockImplementation(async () => mockResponse(401, {}))
    const blobP2 = exportLogsCsv({ limit: 1 })
    blobP2.catch(() => {})
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    await vi.advanceTimersByTimeAsync(AUTH_TIMEOUT_MS)
    await Promise.resolve()
    await expect(blobP2).rejects.toBeInstanceOf(ApiError)
    await expect(blobP2).rejects.toMatchObject({ status: 401 })
    expect(__getAuthStateForTest().hasTimer).toBe(false)
  })

  it('并发超时：全部以同一超时错误拒绝，不残留定时器', async () => {
    const fetchMock = vi.mocked(fetch)
    fetchMock.mockResolvedValue(mockResponse(401, {}))
    const ps = [getStats(), getStats(), getStats(), getStats()]
    for (const p of ps) p.catch(() => {})
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    expect(__getAuthStateForTest().waitersCount).toBe(4)
    await vi.advanceTimersByTimeAsync(AUTH_TIMEOUT_MS)
    await Promise.resolve()
    await Promise.resolve()
    for (const p of ps) {
      await expect(p).rejects.toBeInstanceOf(ApiError)
    }
    expect(__getAuthStateForTest()).toMatchObject({ waitersCount: 0, hasTimer: false, promptActive: false })
  })
})

describe('probeToken', () => {
  it('200 视为有效，401 视为无效', async () => {
    const fetchMock = vi.mocked(fetch)
    fetchMock.mockResolvedValueOnce(mockResponse(200, {}))
    await expect(probeToken('tok')).resolves.toBe(true)
    expect(fetchMock).toHaveBeenCalledWith('/api/settings', expect.objectContaining({ headers: expect.any(Object) }))

    fetchMock.mockResolvedValueOnce(mockResponse(401, {}))
    await expect(probeToken('bad')).resolves.toBe(false)
  })

  it('超时通过 AbortController 取消并返回 false（定时器已清理）', async () => {
    const fetchMock = vi.mocked(fetch)
    // 支持 signal abort 的挂起 fetch
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) =>
      new Promise<Response>((_resolve, reject) => {
        const sig = (init as RequestInit & { signal?: AbortSignal })?.signal
        if (sig?.aborted) {
          reject(new DOMException('Aborted', 'AbortError'))
          return
        }
        sig?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
        // 永不 resolve，等待 abort
      }),
    )

    const p = probeToken('candidate')
    // 推进到 PROBE 超时
    await vi.advanceTimersByTimeAsync(PROBE_TIMEOUT_MS)
    await expect(p).resolves.toBe(false)
    expect(fetchMock).toHaveBeenCalledWith('/api/settings', expect.objectContaining({ signal: expect.any(AbortSignal) }))
  })

  it('网络异常仍返回 false', async () => {
    const fetchMock = vi.mocked(fetch)
    fetchMock.mockRejectedValueOnce(new TypeError('network down'))
    await expect(probeToken('tok')).resolves.toBe(false)

    fetchMock.mockRejectedValueOnce(new DOMException('Aborted', 'AbortError'))
    await expect(probeToken('tok')).resolves.toBe(false)
  })

  it('带 AbortController signal 调用且成功时定时器已清理（后续 probe 仍可用）', async () => {
    const fetchMock = vi.mocked(fetch)
    fetchMock.mockImplementation(async (_input: RequestInfo | URL, init?: RequestInit) => {
      expect((init as RequestInit & { signal?: AbortSignal })?.signal).toBeInstanceOf(AbortSignal)
      return mockResponse(200, { ok: true })
    })
    await expect(probeToken('tok')).resolves.toBe(true)
    // 紧接着另一个 probe 仍应成功，说明前一个定时器已清理未干扰
    fetchMock.mockResolvedValueOnce(mockResponse(401, {}))
    await expect(probeToken('bad')).resolves.toBe(false)
  })
})
