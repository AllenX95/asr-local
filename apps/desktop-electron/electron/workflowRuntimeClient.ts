import { spawn, type ChildProcessWithoutNullStreams } from 'node:child_process'
import { createInterface } from 'node:readline'
import { existsSync } from 'node:fs'
import path from 'node:path'
import { EventEmitter } from 'node:events'

type PendingRequest = { resolve: (value: unknown) => void; reject: (error: Error) => void; timer: NodeJS.Timeout }
type ProtocolMessage = { kind?: string; request_id?: string; ok?: boolean; result?: unknown; error?: { code?: string; message?: string }; payload?: unknown }
export interface RuntimeStatusPayload {
  state: 'starting' | 'ready' | 'unavailable' | 'stopping' | 'stopped' | 'error'
  occurred_at: string
  detail?: string
  pid?: number
}

export class WorkflowRuntimeClient extends EventEmitter {
  private child: ChildProcessWithoutNullStreams | null = null
  private pending = new Map<string, PendingRequest>()
  private nextRequestId = 0
  private starting: Promise<void> | null = null
  private handshaken = false
  private shuttingDown = false
  private restartTimer: NodeJS.Timeout | null = null
  private restartAttemptedForOutage = false
  private latestStatus: RuntimeStatusPayload | null = null
  private startupRollbackChildren = new WeakSet<ChildProcessWithoutNullStreams>()

  constructor(private readonly projectRoot: string, private readonly options: { stderrSink?: (text: string) => void } = {}) { super() }

  getRuntimeStatus(): RuntimeStatusPayload | null {
    return this.latestStatus
  }

  private emitRuntimeStatus(status: RuntimeStatusPayload): void {
    this.latestStatus = status
    this.emit('runtime-status', status)
  }

  async request(method: string, params: Record<string, unknown>, operationId?: string): Promise<unknown> {
    await this.ensureStarted()
    return this.send(method, params, operationId)
  }

  async shutdown(): Promise<void> {
    this.shuttingDown = true
    if (this.restartTimer) {
      clearTimeout(this.restartTimer)
      this.restartTimer = null
    }
    const child = this.child
    if (!child) {
      this.handshaken = false
      this.shuttingDown = false
      return
    }
    const wasHandshaken = this.handshaken
    this.handshaken = false
    this.emitRuntimeStatus({ state: 'stopping', occurred_at: new Date().toISOString(), detail: '正在停止转录服务' })
    if (wasHandshaken) {
      try {
        await this.send('runtime.shutdown', { mode: 'interrupt', grace_ms: 10_000 }, undefined, 12_000)
      } catch {
        child.kill()
      }
    } else {
      const shutdownError = new Error('Workflow runtime stopped during startup')
      for (const pending of this.pending.values()) { clearTimeout(pending.timer); pending.reject(shutdownError) }
      this.pending.clear()
      child.kill()
    }
    await new Promise<void>((resolve) => {
      if (child.exitCode !== null) return resolve()
      const timer = setTimeout(() => { child.kill(); resolve() }, 2_000)
      child.once('exit', () => { clearTimeout(timer); resolve() })
    })
    const shutdownError = new Error('Workflow runtime stopped')
    for (const pending of this.pending.values()) { clearTimeout(pending.timer); pending.reject(shutdownError) }
    this.pending.clear()
    this.child = null
    this.handshaken = false
    this.emitRuntimeStatus({ state: 'stopped', occurred_at: new Date().toISOString(), detail: '转录服务已停止' })
    this.shuttingDown = false
  }

  private async ensureStarted(): Promise<void> {
    if (this.shuttingDown) {
      throw new Error('Workflow runtime is shutting down')
    }
    if (this.starting) {
      await this.starting
      return
    }
    if (this.child && this.child.exitCode === null) return
    this.starting = this.start().finally(() => { this.starting = null })
    await this.starting
  }

  private async start(): Promise<void> {
    this.handshaken = false
    this.emitRuntimeStatus({ state: 'starting', occurred_at: new Date().toISOString(), detail: '正在启动转录服务' })
    const workerDir = path.join(this.projectRoot, 'apps', 'worker-python')
    const configured = process.env.ASR_LOCAL_PYTHON?.trim()
    const packagedPython = path.join(this.projectRoot, 'runtime', 'python', 'python.exe')
    const localPython = path.join(workerDir, '.venv', 'Scripts', 'python.exe')
    const program = configured || (existsSync(packagedPython) ? packagedPython : existsSync(localPython) ? localPython : process.platform === 'win32' ? 'python' : 'python3')
    if (configured && !existsSync(configured)) throw new Error(`ASR_LOCAL_PYTHON does not exist: ${configured}`)
    const pipelineMode = process.env.ASR_LOCAL_V2_PIPELINE_MODE ?? (process.env.NODE_ENV === 'production' ? 'production' : 'auto')
    const child = spawn(program, ['-X', 'utf8', '-m', 'app.main', '--contract', 'v2', '--pipeline-mode', pipelineMode], {
      cwd: workerDir, windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'],
      env: {
        ...process.env,
        PYTHONUTF8: '1',
        PYTHONIOENCODING: 'utf-8',
        ASR_LOCAL_PROJECT_ROOT: this.projectRoot,
        ASR_LOCAL_STATE_DIR: process.env.ASR_LOCAL_STATE_DIR ?? path.join(this.projectRoot, 'outputs', '.workflow'),
        ASR_LOCAL_CONFIG_DIR: process.env.ASR_LOCAL_CONFIG_DIR ?? path.join(this.projectRoot, 'config'),
      },
    })
    this.child = child
    this.emitRuntimeStatus({ state: 'starting', occurred_at: new Date().toISOString(), detail: '正在启动转录服务，等待运行环境握手', pid: child.pid })
    child.stderr.setEncoding('utf8')
    child.stderr.on('data', (chunk: string) => {
      const text = `[workflow-v2] ${chunk}`
      this.options.stderrSink?.(text)
      process.stderr.write(text)
    })
    const stdoutReader = createInterface({ input: child.stdout, crlfDelay: Infinity })
    stdoutReader.on('line', (line) => this.handleLine(line))
    child.once('exit', (code, signal) => {
      stdoutReader.close()
      if (this.child === child) {
        this.child = null
        this.handshaken = false
      }
      const error = new Error(`Workflow runtime exited (code=${code}, signal=${signal})`)
      for (const pending of this.pending.values()) { clearTimeout(pending.timer); pending.reject(error) }
      this.pending.clear()
      const startupRollback = this.startupRollbackChildren.delete(child)
      if (this.shuttingDown || startupRollback) return
      this.emit('unavailable', { code, signal })
      this.emitRuntimeStatus({ state: 'unavailable', occurred_at: new Date().toISOString(), detail: `Python Runtime 意外退出 (code=${code}, signal=${signal})` })
      this.scheduleAutomaticRestart()
    })
    child.once('error', (error) => {
      stdoutReader.close()
      if (this.child === child) {
        this.child = null
        this.handshaken = false
      }
      for (const pending of this.pending.values()) { clearTimeout(pending.timer); pending.reject(error) }
      this.pending.clear()
      if (this.shuttingDown) return
      this.emit('error', error)
      this.emitRuntimeStatus({ state: 'error', occurred_at: new Date().toISOString(), detail: `Python Runtime 启动失败: ${error.message}` })
    })
    try {
      // Cold production imports can exceed the normal request timeout on Windows.
      const hello = await this.send('runtime.hello', { supported_versions: [2] }, undefined, 120_000) as { selected_version?: number; capabilities?: { pipeline_mode?: { resolved?: string } } }
      if (this.shuttingDown) {
        throw new Error('Workflow runtime stopped during startup')
      }
      if (hello.selected_version !== 2) throw new Error('Workflow runtime did not negotiate protocol version 2')
      if (pipelineMode === 'production' && hello.capabilities?.pipeline_mode?.resolved !== 'production') {
        throw new Error('Production workflow runtime did not resolve production pipeline mode')
      }
      this.handshaken = true
      this.emitRuntimeStatus({ state: 'ready', occurred_at: new Date().toISOString(), detail: '转录服务已就绪', pid: child.pid })
      this.restartAttemptedForOutage = false
    } catch (error) {
      const startupError = error instanceof Error ? error : new Error(String(error))
      this.handshaken = false
      this.startupRollbackChildren.add(child)
      if (this.child === child) this.child = null
      child.kill()
      for (const pending of this.pending.values()) {
        clearTimeout(pending.timer)
        pending.reject(startupError)
      }
      this.pending.clear()
      if (!this.shuttingDown) {
        this.emitRuntimeStatus({
          state: 'error',
          occurred_at: new Date().toISOString(),
          detail: 'Python Runtime 启动失败: ' + startupError.message,
        })
      }
      throw startupError
    }
  }

  private scheduleAutomaticRestart(): void {
    if (this.shuttingDown || this.restartTimer || this.restartAttemptedForOutage) return
    this.restartAttemptedForOutage = true
    this.emitRuntimeStatus({ state: 'starting', occurred_at: new Date().toISOString(), detail: 'Python Runtime 意外退出，正在自动重启' })
    this.restartTimer = setTimeout(() => {
      this.restartTimer = null
      if (this.shuttingDown || this.child) return
      void this.ensureStarted().catch(() => {
        // start() already emits a diagnostic runtime status. Keep the automatic
        // retry bounded to one attempt for this outage to avoid a crash loop.
      })
    }, 1_000)
  }

  private send(method: string, params: Record<string, unknown>, operationId?: string, timeoutMs = 30_000): Promise<unknown> {
    const child = this.child
    if (!child || child.exitCode !== null) return Promise.reject(new Error('Workflow runtime is not running'))
    const requestId = `req_electron_${++this.nextRequestId}`
    const message: Record<string, unknown> = { protocol: 'asr-local-workflow', protocol_version: 2, kind: 'request', request_id: requestId, method, params }
    if (operationId) message.operation_id = operationId
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => { this.pending.delete(requestId); reject(new Error(`Workflow request timed out: ${method}`)) }, timeoutMs)
      this.pending.set(requestId, { resolve, reject, timer })
      child.stdin.write(`${JSON.stringify(message)}\n`, 'utf8', (error) => {
        if (!error) return
        const pending = this.pending.get(requestId)
        if (!pending) return
        clearTimeout(pending.timer); this.pending.delete(requestId); reject(error)
      })
    })
  }

  private handleLine(line: string): void {
    let message: ProtocolMessage
    try { message = JSON.parse(line) as ProtocolMessage }
    catch { this.emit('protocol-error', new Error(`Non-JSON stdout from workflow runtime: ${line.slice(0, 200)}`)); return }
    if (message.kind === 'event') { this.emit('workflow-event', message.payload); return }
    if (!message.request_id) return
    const pending = this.pending.get(message.request_id)
    if (!pending) return
    clearTimeout(pending.timer); this.pending.delete(message.request_id)
    if (message.ok) pending.resolve(message.result)
    else pending.reject(new Error(`${message.error?.code ?? 'WORKFLOW_ERROR'}: ${message.error?.message ?? 'Unknown workflow error'}`))
  }
}
