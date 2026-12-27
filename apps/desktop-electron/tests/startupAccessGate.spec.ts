import { describe, expect, it, vi } from 'vitest'
import { StartupAccessGate } from '../electron/startupAccessGate'

describe('StartupAccessGate fail-closed startup & single-flight list reuse', () => {
  it('blocks file and workflow write operations while reconciliation is pending or failed', () => {
    const gate = new StartupAccessGate<{ items: unknown[] }>()
    expect(gate.state).toBe('pending')
    expect(() => gate.assertReady('save_text_file')).toThrow(/RUNTIME_INITIALIZING/)
    expect(() => gate.assertReady('read_text_file')).toThrow(/RUNTIME_INITIALIZING/)

    gate.markFailed(new Error('python handshake failed'))
    expect(gate.state).toBe('failed')
    expect(() => gate.assertReady('save_text_file')).toThrow(/RUNTIME_UNAVAILABLE/)
    expect(() => gate.assertReady('save_text_file')).toThrow(/python handshake failed/)

    gate.markReady()
    expect(gate.state).toBe('ready')
    expect(() => gate.assertReady('save_text_file')).not.toThrow()
  })

  it('reuses the in-flight startup reconciliation instead of issuing a second workflow.list', async () => {
    const gate = new StartupAccessGate<{ items: string[] }>()
    let resolveList: (value: { items: string[] }) => void = () => undefined
    const fetcher = vi.fn(() => new Promise<{ items: string[] }>((resolve) => { resolveList = resolve }))
    const onReconciled = vi.fn(async () => undefined)

    const background = gate.runStartupReconciliation({ fetcher, onReconciled })
    expect(() => gate.assertReady('save_text_file')).toThrow(/RUNTIME_INITIALIZING/)

    // Renderer mounts while startup is still running and invokes workflow_v2_list
    const rendererList = gate.consumeOrFetchList({ fetcher, onReconciled })
    expect(fetcher).toHaveBeenCalledTimes(1)

    resolveList({ items: ['wf_1'] })
    await expect(background).resolves.toEqual({ items: ['wf_1'] })
    await expect(rendererList).resolves.toEqual({ items: ['wf_1'] })
    expect(onReconciled).toHaveBeenCalledTimes(1)
    expect(gate.isReady()).toBe(true)
    expect(() => gate.assertReady('save_text_file')).not.toThrow()

    // Subsequent manual refresh fetches fresh data
    const nextFetcher = vi.fn(async () => ({ items: ['wf_1', 'wf_2'] }))
    await expect(gate.consumeOrFetchList({ fetcher: nextFetcher, onReconciled })).resolves.toEqual({ items: ['wf_1', 'wf_2'] })
    expect(nextFetcher).toHaveBeenCalledTimes(1)
    expect(onReconciled).toHaveBeenCalledTimes(2)
  })

  it('reuses an already-completed unconsumed startup result once for the renderer', async () => {
    const gate = new StartupAccessGate<{ items: string[] }>()
    const fetcher = vi.fn(async () => ({ items: ['wf_early'] }))
    const onReconciled = vi.fn(async () => undefined)

    await gate.runStartupReconciliation({ fetcher, onReconciled })
    expect(fetcher).toHaveBeenCalledTimes(1)

    // First renderer workflow_v2_list consumes the cached startup result
    await expect(gate.consumeOrFetchList({ fetcher, onReconciled })).resolves.toEqual({ items: ['wf_early'] })
    expect(fetcher).toHaveBeenCalledTimes(1)

    // Second call fetches fresh
    await expect(gate.consumeOrFetchList({ fetcher, onReconciled })).resolves.toEqual({ items: ['wf_early'] })
    expect(fetcher).toHaveBeenCalledTimes(2)
  })

  it('surfaces initial startup failure once to renderer without double-spawning, then retries on explicit recovery', async () => {
    const gate = new StartupAccessGate<{ items: string[] }>()
    const failingFetcher = vi.fn(async () => { throw new Error('boom') })
    const onReconciled = vi.fn(async () => undefined)
    const onError = vi.fn()

    await expect(gate.runStartupReconciliation({ fetcher: failingFetcher, onReconciled, onError })).rejects.toThrow('boom')
    expect(gate.state).toBe('failed')
    expect(onError).toHaveBeenCalledOnce()
    expect(() => gate.assertReady('save_text_file')).toThrow(/RUNTIME_UNAVAILABLE/)

    // First renderer mount consumes the startup failure instead of triggering a second cold boot
    const healthyFetcher = vi.fn(async () => ({ items: ['wf_recovered'] }))
    await expect(gate.consumeOrFetchList({ fetcher: healthyFetcher, onReconciled })).rejects.toThrow('boom')
    expect(healthyFetcher).not.toHaveBeenCalled()

    // Explicit user retry runs a fresh reconciliation and unlocks file access
    await expect(gate.consumeOrFetchList({ fetcher: healthyFetcher, onReconciled })).resolves.toEqual({ items: ['wf_recovered'] })
    expect(healthyFetcher).toHaveBeenCalledTimes(1)
    expect(gate.state).toBe('ready')
    expect(() => gate.assertReady('save_text_file')).not.toThrow()
  })
})
