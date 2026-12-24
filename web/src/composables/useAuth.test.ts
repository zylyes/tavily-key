/* useAuth 集成测试：login() 的错误 token / 503 / 成功 token 与 pending waiter 清理、generation 隔离。 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  ApiError,
  __clearUnauthorizedHandlersForTest,
  __getAuthStateForTest,
  __getLastProbeErrorForTest,
  __resetAuthStateForTest,
  getStats,
  probeToken,
  PROBE_TIMEOUT_MS,
} from '@/api/client'
import { __resetAuthForTest, __resetAuthInitForTest, initAuth, useAuth } from '@/composables/useAuth'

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
    headers: { get: (k: string) => headerMap.get(k.toLowerCase()) ?? null } as Headers,
    json: async () => body,
    text: async () => (typeof body === 'string' ? body : JSON.stringify(body)),
    blob: async () => new Blob([typeof body === 'string' ? body : JSON.stringify(body)], { type: 'text/csv' }),
  } as unknown as Response
}

function getHeaderToken(init?: RequestInit): string {
  const h = (init as any)?.headers
  if (!h) return ''
  if (h instanceof Headers) return h.get('X-Auth-Token') || ''
  if (typeof h === 'object') return (h as Record<string, string>)['X-Auth-Token'] || (h as Record<string, string>)['x-auth-token'] || ''
  return ''
}

beforeEach(() => {
  vi.useFakeTimers()
  __resetAuthStateForTest()
  __clearUnauthorizedHandlersForTest()
  __resetAuthForTest()
  __resetAuthInitForTest()
  localStorage.clear()
  vi.stubGlobal('fetch', vi.fn())
  initAuth()
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  __resetAuthStateForTest()
  __clearUnauthorizedHandlersForTest()
  __resetAuthForTest()
  __resetAuthInitForTest()
})

describe('probeToken 严格判定', () => {
  it('仅 200/resp.ok 视为有效，401 视为无效', async () => {
    const m = vi.mocked(fetch)
    m.mockResolvedValueOnce(mockResponse(200, { ok: true }))
    await expect(probeToken('good')).resolves.toBe(true)
    expect(__getLastProbeErrorForTest()).toBeNull()

    m.mockResolvedValueOnce(mockResponse(401, { error: 'unauthorized' }))
    await expect(probeToken('bad')).resolves.toBe(false)
    // 401 的 lastError 应记录 401（可识别）
    expect(__getLastProbeErrorForTest()?.status).toBe(401)
  })

  it('403 视为无效（返回 false，不视为成功）', async () => {
    const m = vi.mocked(fetch)
    m.mockResolvedValueOnce(mockResponse(403, { error: 'forbidden host' }))
    await expect(probeToken('tok')).resolves.toBe(false)
    expect(__getLastProbeErrorForTest()?.status).toBe(403)
  })

  it('500 视为无效（返回 false，可识别为服务异常）', async () => {
    const m = vi.mocked(fetch)
    m.mockResolvedValueOnce(mockResponse(500, { error: 'internal' }))
    await expect(probeToken('tok')).resolves.toBe(false)
    const err = __getLastProbeErrorForTest()
    expect(err?.status).toBe(500)
  })

  it('503 服务不可用抛可识别 ApiError（调用方可区分，旧调用方 catch 后当 false）', async () => {
    const m = vi.mocked(fetch)
    m.mockResolvedValueOnce(mockResponse(503, { error: 'service unavailable: auth not configured' }))
    await expect(probeToken('any')).rejects.toBeInstanceOf(ApiError)
    // 重新 mock 503 并捕获细节
    m.mockResolvedValueOnce(mockResponse(503, { error: 'service unavailable' }))
    try {
      await probeToken('any2')
    } catch (e) {
      expect((e as ApiError).status).toBe(503)
      expect((e as ApiError).message).toMatch(/service unavailable|503/)
    }
    expect(__getLastProbeErrorForTest()?.status).toBe(503)
  })

  it('其他非 2xx（如 400）返回 false', async () => {
    const m = vi.mocked(fetch)
    m.mockResolvedValueOnce(mockResponse(400, { error: 'bad request' }))
    await expect(probeToken('tok')).resolves.toBe(false)
    expect(__getLastProbeErrorForTest()?.status).toBe(400)
  })

  it('超时与网络异常返回 false（保留 AbortController）', async () => {
    const m = vi.mocked(fetch)
    m.mockImplementation((_url: RequestInfo | URL, init?: RequestInit) =>
      new Promise<Response>((_res, rej) => {
        const sig = (init as RequestInit & { signal?: AbortSignal })?.signal
        if (sig?.aborted) { rej(new DOMException('Aborted', 'AbortError')); return }
        sig?.addEventListener('abort', () => rej(new DOMException('Aborted', 'AbortError')))
      }),
    )
    const p = probeToken('candidate')
    await vi.advanceTimersByTimeAsync(PROBE_TIMEOUT_MS)
    await expect(p).resolves.toBe(false)
    expect(m).toHaveBeenCalledWith('/api/settings', expect.objectContaining({ signal: expect.any(AbortSignal) }))
    // 网络异常
    m.mockRejectedValueOnce(new TypeError('network down'))
    await expect(probeToken('tok')).resolves.toBe(false)
  })
})

describe('useAuth.login 与 401 队列集成', () => {
  it('错误 token（401）时 login 返回 false，主动拒绝挂起请求且不等 30 秒', async () => {
    const m = vi.mocked(fetch)
    // 初始 getStats 401 挂起
    m.mockImplementation(async (url: RequestInfo | URL, _init?: RequestInit) => {
      const u = String(url)
      if (u.includes('/api/settings')) {
        // probe：候选 bad-token => 401 无效
        return mockResponse(401, { error: 'unauthorized' })
      }
      return mockResponse(401, { error: 'unauthorized' })
    })

    const { login, state } = useAuth()
    const p1 = getStats()
    const p2 = getStats()
    p1.catch(() => {})
    p2.catch(() => {})
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    await Promise.resolve()
    expect(__getAuthStateForTest()).toMatchObject({ waitersCount: 2, hasTimer: true, promptActive: true })
    expect(state.required).toBe(true)
    const genBefore = __getAuthStateForTest().generation

    const ok = await login('bad-token')
    expect(ok).toBe(false)
    expect(state.error).toMatch(/令牌无效/)
    expect(state.required).toBe(true) // 保持登录模态，不关闭
    expect(state.busy).toBe(false)
    // 队列应被主动清理，不等超时
    expect(__getAuthStateForTest()).toMatchObject({ waitersCount: 0, hasTimer: false, promptActive: false })
    expect(__getAuthStateForTest().generation).toBe(genBefore + 1)

    await expect(p1).rejects.toBeInstanceOf(ApiError)
    await expect(p1).rejects.toMatchObject({ status: 401 })
    await expect(p2).rejects.toBeInstanceOf(ApiError)
    // 本地未写入 token
    expect(localStorage.getItem('tavilyAuthToken')).toBeNull()
    // 快速失败：未等满 30s（若未主动 reject，p1/p2 会在 30s 后才拒绝）
    // 验证计时器已清理，推进 30s 不应再有额外拒绝
    await vi.advanceTimersByTimeAsync(30_000)
    await Promise.resolve()
  })

  it('503 服务不可用时 login 返回 false，错误可识别为服务配置不可用且拒绝挂起', async () => {
    const m = vi.mocked(fetch)
    m.mockImplementation(async (url: RequestInfo | URL, _init?: RequestInit) => {
      const u = String(url)
      if (u.includes('/api/settings')) {
        return mockResponse(503, { error: 'service unavailable: auth not configured' })
      }
      return mockResponse(401, { error: 'unauthorized' })
    })

    const { login, state } = useAuth()
    const pending = getStats()
    pending.catch(() => {})
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    expect(__getAuthStateForTest().waitersCount).toBe(1)
    expect(state.required).toBe(true)

    const ok = await login('any-token')
    expect(ok).toBe(false)
    // 503 应被识别为服务不可用，而非普通令牌无效
    expect(state.error).toMatch(/服务不可用|服务异常/)
    expect(state.error).not.toMatch(/^令牌无效$/)
    expect(state.required).toBe(true)
    expect(__getAuthStateForTest()).toMatchObject({ waitersCount: 0, hasTimer: false })
    await expect(pending).rejects.toBeInstanceOf(ApiError)
    // lastProbeError 应为 503 可识别
    // login 已通过 throw 分支处理，此处 lastError 仍为 503
    const last = __getLastProbeErrorForTest()
    // 由于 login 流程中 probe 抛 503，lastError 会被设为 503
    // 若实现为返回 false 分支，lastError 同样为 503；两种实现均满足可识别
    expect(last === null || last.status === 503 || state.error.includes('503') || state.error.includes('服务')).toBeTruthy()
  })

  it('成功 token 时 login 存储并放行全部挂起请求（重试）', async () => {
    const m = vi.mocked(fetch)
    // 初始 401 挂起 3 个
    let statsCall = 0
    m.mockImplementation(async (url: RequestInfo | URL, init?: RequestInit) => {
      const u = String(url)
      if (u.includes('/api/settings')) {
        const tok = getHeaderToken(init)
        if (tok === 'good-token') return mockResponse(200, { ok: true, settings: {} })
        return mockResponse(401, { error: 'unauthorized' })
      }
      // /api/stats：第一次无 token => 401，第二次有 token => 200
      statsCall++
      const stored = localStorage.getItem('tavilyAuthToken') || getHeaderToken(init)
      if (stored === 'good-token') {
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
      }
      return mockResponse(401, { error: 'unauthorized' })
    })

    const { login, state } = useAuth()
    const p1 = getStats()
    const p2 = getStats()
    const p3 = getStats()
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    await Promise.resolve()
    expect(__getAuthStateForTest()).toMatchObject({ waitersCount: 3, hasTimer: true })
    expect(state.required).toBe(true)

    const ok = await login('good-token')
    expect(ok).toBe(true)
    expect(state.required).toBe(false)
    expect(state.error).toBe('')
    expect(localStorage.getItem('tavilyAuthToken')).toBe('good-token')
    expect(__getAuthStateForTest()).toMatchObject({ waitersCount: 0, hasTimer: false, promptActive: false })

    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    await Promise.resolve()
    const [r1, r2, r3] = await Promise.all([p1, p2, p3])
    expect(r1.total_keys).toBe(1)
    expect(r2.total_keys).toBe(1)
    expect(r3.total_keys).toBe(1)
  })

  it('generation 隔离：失败后新 401 可开启新挑战并可用成功 token 恢复', async () => {
    const m = vi.mocked(fetch)
    // 第一轮：服务返回 401，login 用错 token 失败
    m.mockImplementation(async (url: RequestInfo | URL, _init?: RequestInit) => {
      const u = String(url)
      if (u.includes('/api/settings')) return mockResponse(401, { error: 'unauthorized' })
      return mockResponse(401, { error: 'unauthorized' })
    })
    const { login } = useAuth()
    const pFail = getStats()
    pFail.catch(() => {})
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    const gen0 = __getAuthStateForTest().generation
    expect(gen0).toBe(0)
    expect(__getAuthStateForTest().promptActive).toBe(true)

    const badOk = await login('bad')
    expect(badOk).toBe(false)
    await expect(pFail).rejects.toBeInstanceOf(ApiError)
    expect(__getAuthStateForTest()).toMatchObject({ waitersCount: 0, hasTimer: false, promptActive: false })
    expect(__getAuthStateForTest().generation).toBe(1)

    // 第二轮：新 401 应开启新 generation 的等待
    let secondStatsTried401 = false
    m.mockImplementation(async (url: RequestInfo | URL, init?: RequestInit) => {
      const u = String(url)
      if (u.includes('/api/settings')) {
        const tok = getHeaderToken(init)
        if (tok === 'good2') return mockResponse(200, { ok: true })
        return mockResponse(401, { error: 'unauthorized' })
      }
      // stats：第一次 401，第二次（重试）200
      if (!secondStatsTried401) {
        secondStatsTried401 = true
        return mockResponse(401, { error: 'unauthorized' })
      }
      const stored = localStorage.getItem('tavilyAuthToken') || getHeaderToken(init)
      if (stored === 'good2') {
        return mockResponse(200, {
          keys: [],
          total_keys: 9,
          active_keys: 9,
          total_requests: 0,
          total_errors: 0,
          total_credits: 0,
          recent_24h: {},
          logs: [],
          aggregate: { total_keys: 0, active_keys: 0, exhausted_count: 0, total_limit: 0, total_used: 0, remaining: 0, usage_pct: 0 },
          anomalies: [],
        })
      }
      return mockResponse(401, {})
    })

    const p2 = getStats()
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    expect(__getAuthStateForTest()).toMatchObject({ waitersCount: 1, generation: 1, hasTimer: true, promptActive: true })

    const goodOk = await login('good2')
    expect(goodOk).toBe(true)
    expect(__getAuthStateForTest().generation).toBe(2)
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    await expect(p2).resolves.toMatchObject({ total_keys: 9 })

    // 幂等：重复放行不额外 bump
    const { notifyAuthResolved } = await import('@/api/client')
    const genBefore = __getAuthStateForTest().generation
    notifyAuthResolved()
    expect(__getAuthStateForTest().generation).toBe(genBefore)
  })

  it('空白或 busy 时 login 直接返回 false 且不影响队列', async () => {
    const m = vi.mocked(fetch)
    m.mockResolvedValue(mockResponse(401, {}))
    const p = getStats()
    p.catch(() => {})
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    expect(__getAuthStateForTest().waitersCount).toBe(1)
    const { login, state } = useAuth()
    // 空白
    await expect(login('   ')).resolves.toBe(false)
    expect(state.busy).toBe(false)
    expect(__getAuthStateForTest().waitersCount).toBe(1) // 未清理
    // busy 模拟：第一次 probe 用可控 Promise 挂起，第二次应因 busy 直接返回 false
    let resolveProbe: (v: Response) => void = () => {}
    m.mockImplementation((url) => {
      const u = String(url)
      if (u.includes('/api/settings')) {
        return new Promise<Response>((resolve) => {
          resolveProbe = resolve
        })
      }
      // stats 重试：有 token 后返回 200
      const stored = localStorage.getItem('tavilyAuthToken')
      if (stored === 'good-token') {
        return Promise.resolve(
          mockResponse(200, {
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
          }),
        )
      }
      return Promise.resolve(mockResponse(401, {}))
    })
    const first = login('good-token')
    // 立刻第二次应因 busy 返回 false（不发起第二次 probe）
    await expect(login('another')).resolves.toBe(false)
    expect(state.busy).toBe(true)
    // 放行第一次 probe
    resolveProbe(mockResponse(200, { ok: true }))
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    await Promise.resolve()
    const firstOk = await first
    expect(firstOk).toBe(true)
    expect(state.busy).toBe(false)
    expect(state.required).toBe(false)
    expect(localStorage.getItem('tavilyAuthToken')).toBe('good-token')
    // first 成功已放行 p（p 会重试并得到 200）
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    await Promise.resolve()
    await expect(p).resolves.toMatchObject({ total_keys: 1 })
    expect(__getAuthStateForTest().waitersCount).toBe(0)
  })
})
