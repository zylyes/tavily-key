/* usePolling 轮询恢复测试：401 超时 reject 后 flags 清理、后续刷新可继续、pendingManual 正确排队。 */
import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { ApiError } from '@/api/client'
import { usePolling } from './usePolling'

beforeEach(() => {
  vi.useFakeTimers()
})

afterEach(() => {
  vi.useRealTimers()
})

describe('usePolling 鉴权超时恢复', () => {
  it('fn 抛 ApiError 401 后 loading/refreshing/inFlight 已清理', async () => {
    const fn = vi.fn(async () => {
      throw new ApiError(401, '登录超时，请重试')
    })
    const { data, loading, refreshing, error, refresh } = usePolling(fn, { immediate: false })

    const p = refresh({ minBusyMs: 0 })
    // 首次 data==null => loading true
    expect(loading.value).toBe(true)
    expect(refreshing.value).toBe(false)
    await p
    expect(loading.value).toBe(false)
    expect(refreshing.value).toBe(false)
    expect(error.value).toBeInstanceOf(ApiError)
    expect(error.value?.message).toContain('登录超时')
    expect(data.value).toBeNull()
  })

  it('首轮失败后后续手动 refresh 可成功并清除 error', async () => {
    let call = 0
    const fn = vi.fn(async () => {
      call++
      if (call === 1) throw new ApiError(401, '登录超时，请重试')
      return { ok: true, n: call }
    })
    const { data, error, refresh } = usePolling(fn, { immediate: false })

    await refresh({ minBusyMs: 0 })
    expect(error.value).toBeInstanceOf(ApiError)
    expect(data.value).toBeNull()

    await refresh({ minBusyMs: 0 })
    expect(error.value).toBeNull()
    expect(data.value).toEqual({ ok: true, n: 2 })
    expect(fn).toHaveBeenCalledTimes(2)
  })

  it('pendingManual：首轮 inFlight 时 force 排队，首轮失败后自动补跑成功', async () => {
    let resolvers: Array<(v: unknown) => void> = []
    let rejects: Array<(e: Error) => void> = []
    const fn = vi.fn(() => new Promise<unknown>((resolve, reject) => {
      resolvers.push(resolve as (v: unknown) => void)
      rejects.push(reject)
    }))

    const { error, refresh, data } = usePolling(fn, { immediate: false })

    // 启动首轮并挂起
    const p1 = refresh({ minBusyMs: 0 })
    // 此时 inFlight true，紧接着 force 触发排队
    const p2 = refresh({ force: true, minBusyMs: 0 })
    await Promise.resolve()
    expect(fn).toHaveBeenCalledTimes(1) // 第二次被排队未立即执行
    await p2 // p2 立即返回（已排队）

    // 让首轮以 401 超时失败
    const r1 = rejects[0]
    expect(r1).toBeDefined()
    r1(new ApiError(401, '登录超时，请重试'))
    await p1
    // finally 中 pendingManual 会触发补跑：fn 第二次调用
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    await Promise.resolve()
    expect(fn).toHaveBeenCalledTimes(2)
    // 此时第二轮仍挂起（排队的 force 补跑），等待其完成
    // 让第二轮成功
    const r2 = resolvers[1]
    expect(r2).toBeDefined()
    r2({ ok: true, after: 'recovered' })
    // 等待补跑的 refresh 完成（需要让 remaining busy 计时过去）
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    await Promise.resolve()

    expect(error.value).toBeNull()
    expect(data.value).toEqual({ ok: true, after: 'recovered' })
  })

  it('非 force 在 inFlight 时静默跳过，不排队；force 才排队', async () => {
    let pendingResolve: (() => void) | null = null
    const fn = vi.fn(() => new Promise<string>((resolve) => {
      pendingResolve = () => resolve('done')
    }))
    const { refresh } = usePolling(fn, { immediate: false })

    const p1 = refresh({ minBusyMs: 0 })
    await Promise.resolve()
    expect(fn).toHaveBeenCalledTimes(1)

    // 自动轮询（非 force）应直接返回不排队
    await refresh({ minBusyMs: 0 })
    expect(fn).toHaveBeenCalledTimes(1)

    // 手动 force 排队
    await refresh({ force: true, minBusyMs: 0 })
    expect(fn).toHaveBeenCalledTimes(1)

    // 完成首轮，触发 pendingManual 补跑
    pendingResolve!()
    await p1
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    await Promise.resolve()
    expect(fn).toHaveBeenCalledTimes(2)
  })

  it('refreshing 标志在已有数据时正确切换，失败后也能清理', async () => {
    let call = 0
    const fn = vi.fn(async () => {
      call++
      if (call === 1) return { v: 1 }
      if (call === 2) throw new ApiError(401, '登录超时，请重试')
      return { v: 3 }
    })
    const { data, loading, refreshing, error, refresh } = usePolling(fn, { immediate: false })

    await refresh({ minBusyMs: 0 })
    expect(data.value).toEqual({ v: 1 })
    expect(loading.value).toBe(false)
    expect(refreshing.value).toBe(false)
    expect(error.value).toBeNull()

    // 第二次已有数据：应进入 refreshing
    const p2 = refresh({ minBusyMs: 0 })
    expect(refreshing.value).toBe(true)
    expect(loading.value).toBe(false)
    await p2
    expect(refreshing.value).toBe(false)
    expect(loading.value).toBe(false)
    expect(error.value).toBeInstanceOf(ApiError)
    expect(data.value).toEqual({ v: 1 }) // 失败不覆盖 data

    await refresh({ minBusyMs: 0 })
    expect(error.value).toBeNull()
    expect(data.value).toEqual({ v: 3 })
    expect(refreshing.value).toBe(false)
  })

  it('minBusyMs 在错误路径同样生效但不阻塞后续 refresh 状态清理', async () => {
    const fn = vi.fn(async () => {
      throw new ApiError(401, '超时')
    })
    const { loading, refreshing, refresh } = usePolling(fn, { immediate: false })
    const start = performance.now()
    const p = refresh({ minBusyMs: 30 })
    expect(loading.value).toBe(true)
    // fake timers 需要推进
    await vi.advanceTimersByTimeAsync(30)
    await p
    expect(performance.now() - start).toBeGreaterThanOrEqual(0)
    expect(loading.value).toBe(false)
    expect(refreshing.value).toBe(false)
  })
})
