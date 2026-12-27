export type StartupReconciliationState = 'pending' | 'ready' | 'failed'

export interface StartupGateOptions<T> {
  fetcher: () => Promise<T>
  onReconciled: (result: T) => Promise<void>
  onError?: (error: unknown) => void
}

/**
 * Coordinates single-flight startup reconciliation between Electron Main and
 * the renderer while failing closed on path-grant-dependent file operations
 * until output roots and managed artifact paths have been verified.
 */
export class StartupAccessGate<T = unknown> {
  private _state: StartupReconciliationState = 'pending'
  private _lastError: string | null = null
  private inFlight: Promise<T> | null = null
  private initialCache: ({ ok: true; result: T; consumed: boolean } | { ok: false; error: unknown; consumed: boolean }) | null = null

  get state(): StartupReconciliationState {
    return this._state
  }

  get lastError(): string | null {
    return this._lastError
  }

  isReady(): boolean {
    return this._state === 'ready'
  }

  markReady(): void {
    this._state = 'ready'
    this._lastError = null
  }

  markFailed(reason: unknown): void {
    if (this._state !== 'ready') {
      this._state = 'failed'
    }
    this._lastError = reason instanceof Error ? reason.message : String(reason)
  }

  invalidateInitialCache(): void {
    this.initialCache = null
  }

  assertReady(operation: string): void {
    if (this._state === 'ready') return
    if (this._state === 'pending') {
      throw new Error(`RUNTIME_INITIALIZING: 正在启动转录服务并核对目录权限与受管文件清单，请稍候完成（已拦截 ${operation}）`)
    }
    const detail = this._lastError ? `：${this._lastError}` : ''
    throw new Error(`RUNTIME_UNAVAILABLE: 转录服务未就绪，目录权限与受管文件清单尚未核对完成，已拦截 ${operation}${detail}`)
  }

  async runStartupReconciliation(options: StartupGateOptions<T>): Promise<T> {
    if (this.inFlight) {
      return this.inFlight
    }
    if (this._state === 'failed') {
      this._state = 'pending'
      this._lastError = null
    }
    let task: Promise<T> | undefined
    task = (async () => {
      try {
        const result = await options.fetcher()
        await options.onReconciled(result)
        this._state = 'ready'
        this._lastError = null
        this.initialCache = { ok: true, result, consumed: false }
        return result
      } catch (error) {
        this.markFailed(error)
        this.initialCache = { ok: false, error, consumed: false }
        options.onError?.(error)
        throw error
      } finally {
        if (this.inFlight === task) {
          this.inFlight = null
        }
      }
    })()
    this.inFlight = task
    return task
  }

  async consumeOrFetchList(options: StartupGateOptions<T>): Promise<T> {
    if (this.inFlight) {
      try {
        const result = await this.inFlight
        if (this.initialCache && !this.initialCache.consumed) {
          this.initialCache.consumed = true
        }
        return result
      } catch (error) {
        if (this.initialCache && !this.initialCache.consumed) {
          this.initialCache.consumed = true
        }
        throw error
      }
    }
    if (this.initialCache && !this.initialCache.consumed) {
      this.initialCache.consumed = true
      if (this.initialCache.ok) {
        return this.initialCache.result
      }
      throw this.initialCache.error
    }
    if (this._state !== 'ready') {
      const result = await this.runStartupReconciliation(options)
      if (this.initialCache && !this.initialCache.consumed) {
        this.initialCache.consumed = true
      }
      return result
    }
    const result = await options.fetcher()
    await options.onReconciled(result)
    this.markReady()
    return result
  }
}
