/* KeysView 测试：别名 / 分组编辑交互（P1-4）。
   挂载真实 KeysView，mock 轮询与 API 客户端，验证：
   - 编辑按钮打开弹窗并预填 alias/group_name
   - 修改后保存 → updateKey 以 (masked, alias, group) 调用 + 成功提示 + 弹窗关闭
   - 保存失败 → 错误提示，弹窗保持打开 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import type { Component } from 'vue'

// vitest 的 vi.hoisted 回调运行在模块导入前，运行时由 vitest 提供 require
// （vite-node 注入）；此处仅补类型声明供 vue-tsc 通过。
declare const require: (id: string) => unknown

const { statsRef, toastMock } = vi.hoisted(() => {
  // eslint-disable-next-line @typescript-eslint/no-require-imports
  const { ref } = require('vue') as typeof import('vue')
  return {
    statsRef: ref<Record<string, unknown> | null>(null),
    toastMock: { info: vi.fn(), error: vi.fn(), success: vi.fn() },
  }
})

const api = vi.hoisted(() => ({
  getStats: vi.fn(),
  addKeys: vi.fn(),
  removeKey: vi.fn(),
  activateKey: vi.fn(),
  deactivateKey: vi.fn(),
  updateKey: vi.fn(),
  healthCheckOne: vi.fn(),
  syncUsageOne: vi.fn(),
}))

vi.mock('@/composables/useToast', () => ({ useToast: () => toastMock }))
vi.mock('@/api/client', () => api)
vi.mock('@/composables/usePolling', () => {
  // eslint-disable-next-line @typescript-eslint/no-require-imports
  const { ref } = require('vue') as typeof import('vue')
  return {
    usePolling: () => ({
      data: statsRef,
      loading: ref(false),
      refreshing: ref(false),
      error: ref(null),
      refresh: vi.fn(async () => undefined),
      start: () => undefined,
      stop: () => undefined,
    }),
  }
})

const MASKED = 'tvly-aaa1112****2333'

function makeStats(over: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    keys: [{
      masked: MASKED,
      is_active: true,
      is_exhausted: false,
      request_count: 10,
      error_count: 0,
      credits_used: 500,
      credits_limit: 1000,
      usage_pct: 50,
      last_used_at: 0,
      added_at: 0,
      last_error: '',
      plan: '',
      plan_usage: 0,
      plan_limit: 0,
      research_usage: 0,
      usage_synced_at: 0,
      alias: '生产',
      group_name: 'prod',
    }],
    total_keys: 1,
    active_keys: 1,
    total_requests: 10,
    total_errors: 0,
    total_credits: 500,
    recent_24h: {},
    logs: [],
    aggregate: { total_keys: 1, active_keys: 1, exhausted_count: 0, total_limit: 1000, total_used: 500, remaining: 500, usage_pct: 50 },
    anomalies: [],
    ...over,
  }
}

const STUBS: Record<string, Component | true> = {
  PageHeader: true,
  GlassCard: true,
  GBadge: true,
  GSelect: true,
  Skeleton: true,
  EmptyState: true,
  QuotaBar: true,
  OverviewBand: true,
  AnomalyDetailModal: true,
  BulkRunModal: true,
}

async function mountView(): Promise<ReturnType<typeof mount>> {
  statsRef.value = makeStats()
  return mount(await import('./KeysView.vue').then((m) => m.default), {
    attachTo: document.body,
    global: { stubs: STUBS, renderStubDefaultSlot: true },
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  api.updateKey.mockResolvedValue({ ok: true, key: { masked: MASKED, alias: '新别名', group_name: 'new' } })
  document.body.innerHTML = ''
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('KeysView 别名 / 分组编辑交互', () => {
  it('编辑按钮打开弹窗并预填当前 alias / group_name', async () => {
    const wrapper = await mountView()
    const editBtn = wrapper.find(`[aria-label="编辑 ${MASKED}"]`)
    expect(editBtn.exists()).toBe(true)
    await editBtn.trigger('click')
    await vi.waitFor(() => {
      expect(document.body.querySelector('.gmodal-dialog')).not.toBeNull()
    })
    const inputs = document.body.querySelectorAll<HTMLInputElement>('.gmodal-dialog input')
    expect(inputs).toHaveLength(2)
    expect(inputs[0].value).toBe('生产')     // alias 预填
    expect(inputs[1].value).toBe('prod')     // group 预填
    wrapper.unmount()
  })

  it('修改别名与分组后保存：updateKey 以 (masked, alias, group) 调用并成功提示', async () => {
    const wrapper = await mountView()
    await wrapper.find(`[aria-label="编辑 ${MASKED}"]`).trigger('click')
    await vi.waitFor(() => {
      expect(document.body.querySelector('.gmodal-dialog')).not.toBeNull()
    })
    const inputs = document.body.querySelectorAll<HTMLInputElement>('.gmodal-dialog input')
    // 触发 v-model 更新
    inputs[0].value = '测试账号'
    inputs[0].dispatchEvent(new Event('input'))
    inputs[1].value = 'dev'
    inputs[1].dispatchEvent(new Event('input'))
    const saveBtn = Array.from(document.body.querySelectorAll<HTMLButtonElement>('.gmodal-dialog button'))
      .find((b) => b.textContent?.includes('保存'))
    expect(saveBtn).toBeDefined()
    saveBtn!.click()
    await vi.waitFor(() => {
      expect(api.updateKey).toHaveBeenCalledWith(MASKED, '测试账号', 'dev')
    })
    expect(toastMock.success).toHaveBeenCalledWith(expect.stringContaining('已保存'))
    // 保存成功后弹窗关闭（mask 移除）
    await vi.waitFor(() => {
      expect(document.body.querySelector('.gmodal-mask')).toBeNull()
    })
    wrapper.unmount()
  })

  it('清空别名与分组：updateKey 收到空串', async () => {
    const wrapper = await mountView()
    await wrapper.find(`[aria-label="编辑 ${MASKED}"]`).trigger('click')
    await vi.waitFor(() => {
      expect(document.body.querySelector('.gmodal-dialog')).not.toBeNull()
    })
    const inputs = document.body.querySelectorAll<HTMLInputElement>('.gmodal-dialog input')
    inputs[0].value = ''
    inputs[0].dispatchEvent(new Event('input'))
    inputs[1].value = ''
    inputs[1].dispatchEvent(new Event('input'))
    const saveBtn = Array.from(document.body.querySelectorAll<HTMLButtonElement>('.gmodal-dialog button'))
      .find((b) => b.textContent?.includes('保存'))
    saveBtn!.click()
    await vi.waitFor(() => {
      expect(api.updateKey).toHaveBeenCalledWith(MASKED, '', '')
    })
    wrapper.unmount()
  })

  it('保存失败：错误提示，弹窗保持打开', async () => {
    api.updateKey.mockRejectedValue(new Error('network down'))
    const wrapper = await mountView()
    await wrapper.find(`[aria-label="编辑 ${MASKED}"]`).trigger('click')
    await vi.waitFor(() => {
      expect(document.body.querySelector('.gmodal-dialog')).not.toBeNull()
    })
    const saveBtn = Array.from(document.body.querySelectorAll<HTMLButtonElement>('.gmodal-dialog button'))
      .find((b) => b.textContent?.includes('保存'))
    saveBtn!.click()
    await vi.waitFor(() => {
      expect(toastMock.error).toHaveBeenCalledWith(expect.stringContaining('保存失败'))
    })
    expect(document.body.querySelector('.gmodal-mask')).not.toBeNull() // 弹窗未关闭
    wrapper.unmount()
  })
})
