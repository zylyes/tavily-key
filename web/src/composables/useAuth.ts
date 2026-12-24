import { reactive, readonly } from 'vue'
import {
  ApiError,
  getAuthToken,
  __getLastProbeErrorForTest,
  notifyAuthFailed,
  notifyAuthResolved,
  onUnauthorized,
  probeToken,
  setAuthToken,
} from '@/api/client'

/* ═══════════════════════════════════════════════════════════════
   useAuth —— 访问令牌状态、登录/登出、401 事件接线
   模块级单例。App.vue 挂载时调用 initAuth() 一次；
   LoginModal 用 login() 提交；视图无需关心鉴权（client 自动重试）。
   ═══════════════════════════════════════════════════════════════ */

interface AuthState {
  /** 当前是否要求输入令牌（有请求被 401 挂起） */
  required: boolean
  /** 登录失败提示（LoginModal 展示） */
  error: string
  /** login() 验证中 */
  busy: boolean
}

const state = reactive<AuthState>({
  required: false,
  error: '',
  busy: false,
})

let initialized = false

/** App.vue onMounted 调用一次：把 401 事件接到登录模态。 */
export function initAuth(): void {
  if (initialized) return
  initialized = true
  onUnauthorized(() => {
    state.error = ''
    state.required = true
  })
}

export function useAuth() {
  /**
   * 提交令牌：先探测后端是否接受，成功才持久化并放行挂起请求。
   * 返回是否成功；失败时 state.error 有提示。
   * 失败分支会主动拒绝当前 401 等待队列并清理定时器，避免挂起请求等满 30 秒。
   * 成功分支仍放行并重试全部请求。
   */
  async function login(candidate: string): Promise<boolean> {
    const token = candidate.trim()
    if (!token || state.busy) return false
    state.busy = true
    state.error = ''
    try {
      let ok: boolean
      try {
        ok = await probeToken(token)
      } catch (e) {
        if (e instanceof ApiError) {
          if (e.status === 503) {
            state.error = '服务不可用：未配置访问令牌或配置损坏，请联系管理员'
          } else if (e.status >= 500) {
            state.error = `服务异常（${e.status}）：${e.message || '请稍后重试'}`
          } else {
            state.error = e.message || '令牌无效或无法连接服务，请重试'
          }
        } else {
          state.error = e instanceof Error ? e.message : '令牌无效或无法连接服务，请重试'
        }
        notifyAuthFailed(state.error)
        return false
      }
      if (!ok) {
        const last = __getLastProbeErrorForTest()
        if (last && last.status === 503) {
          state.error = '服务不可用：未配置访问令牌或配置损坏，请联系管理员'
        } else if (last && last.status >= 500) {
          state.error = `服务异常（${last.status}）：${last.message || '请稍后重试'}`
        } else {
          state.error = '令牌无效或无法连接服务，请重试'
        }
        notifyAuthFailed(state.error)
        return false
      }
      setAuthToken(token)
      state.required = false
      notifyAuthResolved()
      return true
    } finally {
      state.busy = false
    }
  }

  /** 清除已存令牌（设置页「修改令牌」等场景；清除后下个 401 会再次弹窗） */
  function logout(): void {
    setAuthToken('')
  }

  return {
    state: readonly(state),
    token: getAuthToken,   // 函数引用：每次调用读最新值
    login,
    logout,
  }
}

// ── 测试专用 ──
export function __resetAuthForTest(): void {
  state.required = false
  state.error = ''
  state.busy = false
}
export function __resetAuthInitForTest(): void {
  initialized = false
}
export function __getAuthForTest(): { required: boolean; error: string; busy: boolean; initialized: boolean } {
  return { required: state.required, error: state.error, busy: state.busy, initialized }
}
