import { app, BrowserWindow, dialog, ipcMain, shell } from 'electron'
import { copyFile, mkdir, readFile, stat, writeFile } from 'node:fs/promises'
import { existsSync, statSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { ALLOWED_COMMANDS, DESKTOP_INVOKE_CHANNEL, RUNTIME_STATUS_EVENT_CHANNEL, WORKFLOW_EVENT_CHANNEL } from './channels.js'
import { WorkflowRuntimeClient } from './workflowRuntimeClient.js'
import { HostServices, freezeReferenceDocumentRequest, freezeReferenceDocumentRequests } from './hostServices.js'
import { resolveRuntimePaths } from './runtimePaths.js'
import { createSessionLogger } from './sessionLogger.js'
import { buildSecretProvideParams, buildSecretRejectParams } from './credentialGrant.js'
import { loadOutputPathGrants, saveOutputPathGrants, workflowArtifactPaths, workflowOutputRoot } from './outputPathGrants.js'
import { StartupAccessGate } from './startupAccessGate.js'
import { canonicalizeAccessPath, isPathWithinRoots } from './pathAccess.js'
import { withReferenceHotwordFailureLogging, type ReferenceHotwordFailureContext } from './referenceHotwordDiagnostics.js'
import {
  extractReferenceHotwords,
  ReferenceHotwordError,
  resolveTrustedReferenceHotwordProfile,
} from './referenceHotwords.js'

const appDir = path.dirname(fileURLToPath(import.meta.url))
const userDataDir = app.getPath('userData')
const paths = resolveRuntimePaths({ isPackaged: app.isPackaged, appDir, resourcesPath: process.resourcesPath, userDataDir, documentsDir: app.getPath('documents'), env: process.env, pathExists: existsSync })
const { projectRoot, desktopDir, workerDir, pythonExecutable, outputsDir, legacyOutputsDir } = paths
process.env.ASR_LOCAL_STATE_DIR = paths.stateDir
process.env.ASR_LOCAL_CONFIG_DIR = paths.configDir
process.env.ASR_LOCAL_OUTPUTS_DIR = paths.outputsDir
const logger = createSessionLogger(paths.logsDir)
process.env.ASR_LOCAL_WORKER_LOG ??= logger.paths.worker
if (!process.env.ASR_LOCAL_V2_PIPELINE_MODE) process.env.ASR_LOCAL_V2_PIPELINE_MODE = app.isPackaged ? 'production' : 'auto'
const runtime = new WorkflowRuntimeClient(projectRoot, { stderrSink: logger.workerStderr })
const host = new HostServices(projectRoot, paths.configDir, outputsDir, process.env.ASR_LOCAL_LEGACY_CONFIG_DIR, pythonExecutable, legacyOutputsDir)
logger.info('Electron session starting', { packaged: app.isPackaged, projectRoot, pythonExecutable, configDir: paths.configDir, stateDir: paths.stateDir, outputsDir, logsDir: paths.logsDir })
let mainWindow: BrowserWindow | null = null
let quitting = false
const grantedPaths = new Set<string>()
const selectedOutputRoots = new Set<string>()
const persistentOutputRoots = new Set<string>()
const managedArtifactPaths = new Set<string>()
const outputPathGrantsFile = path.join(userDataDir, 'output-path-grants.json')
const startupGate = new StartupAccessGate<unknown>()
let activeReferenceHotwordExtraction: { requestId: string; controller: AbortController } | null = null

function grantPath(target: string): string { const resolved = canonicalizeAccessPath(target); grantedPaths.add(resolved); return resolved }
function dialogDefaultDirectory(environmentVariable: string): string {
  const configured = process.env[environmentVariable]?.trim()
  return configured && existsSync(configured) ? configured : app.getPath('documents')
}
function grantOutputRoot(target: string): string {
  const resolved = canonicalizeAccessPath(target)
  selectedOutputRoots.add(resolved)
  return resolved
}
async function replaceOutputRootsFromSnapshots(snapshots: unknown[]): Promise<void> {
  const referencedRoots = snapshots.map(workflowOutputRoot).filter((root): root is string => root !== null)
  await saveOutputPathGrants(outputPathGrantsFile, referencedRoots)
  persistentOutputRoots.clear()
  for (const root of referencedRoots) persistentOutputRoots.add(root)
  managedArtifactPaths.clear()
  for (const snapshot of snapshots) {
    for (const artifactPath of workflowArtifactPaths(snapshot)) managedArtifactPaths.add(artifactPath)
  }
}
async function retainSnapshotPaths(snapshot: unknown): Promise<void> {
  for (const artifactPath of workflowArtifactPaths(snapshot)) managedArtifactPaths.add(artifactPath)
  const root = workflowOutputRoot(snapshot)
  if (!root) return
  if (!persistentOutputRoots.has(root)) {
    await saveOutputPathGrants(outputPathGrantsFile, [...persistentOutputRoots, root])
    persistentOutputRoots.add(root)
  }
  selectedOutputRoots.delete(root)
}
async function retainWorkflowResult(result: unknown): Promise<unknown> {
  await retainSnapshotPaths((result as { snapshot?: unknown } | null)?.snapshot)
  return result
}
function assertGrantedPath(target: string): string {
  const resolved = canonicalizeAccessPath(target)
  if (!grantedPaths.has(resolved)) throw new Error('REFERENCE_DOCUMENT_FORBIDDEN: file was not selected through the desktop file dialog')
  return resolved
}
function assertAllowedPath(target: string): string {
  const resolved = canonicalizeAccessPath(target)
  const roots = [projectRoot, userDataDir, outputsDir, ...(legacyOutputsDir ? [legacyOutputsDir] : []), ...persistentOutputRoots, ...selectedOutputRoots, ...grantedPaths]
  if (!isPathWithinRoots(resolved, roots)) throw new Error(`Path is outside approved locations: ${resolved}`)
  return resolved
}

function assertTrustedSender(event: Electron.IpcMainInvokeEvent): void {
  if (!mainWindow || event.sender !== mainWindow.webContents || event.senderFrame !== mainWindow.webContents.mainFrame) {
    throw new Error('Rejected IPC call from an untrusted sender')
  }
}

function requireString(args: Record<string, unknown>, key: string): string {
  const value = args[key]
  if (typeof value !== 'string') throw new Error(`${key} must be a string`)
  return value
}

function requireHotwordRequestId(args: Record<string, unknown>): string {
  const requestId = requireString(args, 'requestId')
  if (!/^[A-Za-z0-9_-]{1,80}$/u.test(requestId)) throw new Error('INVALID_REQUEST: requestId is invalid')
  return requestId
}

function listStartupWorkflowsOptions() {
  return {
    fetcher: () => runtime.request('workflow.list', { statuses: [], cursor: null, limit: 100 }),
    onReconciled: async (result: unknown) => {
      await replaceOutputRootsFromSnapshots(Array.isArray((result as { items?: unknown }).items) ? (result as { items: unknown[] }).items : [])
    },
    onError: (error: unknown) => {
      logger.error('Workflow path authorization reconciliation failed', { message: String(error) })
    },
  }
}

async function invoke(command: string, args: Record<string, unknown>): Promise<unknown> {
  switch (command) {
    case 'get_app_info': return { project_root: projectRoot, outputs_dir: outputsDir, legacy_desktop_dir: desktopDir, worker_dir: workerDir, contract_version: 'workflow-contract-v2', runtime_status: runtime.getRuntimeStatus(), logs: { directory: paths.logsDir, desktop_log_path: logger.paths.main, worker_log_path: logger.paths.worker, stdio_log_path: logger.paths.main } }
    case 'select_audio_file': {
      const result = await dialog.showOpenDialog(mainWindow!, {
        properties: ['openFile'],
        defaultPath: dialogDefaultDirectory('ASR_LOCAL_AUDIO_DEFAULT_DIR'),
        filters: [{ name: 'Audio and video', extensions: ['wav', 'mp3', 'm4a', 'aac', 'flac', 'ogg', 'opus', 'mp4', 'mov', 'mkv', 'webm'] }]
      })
      return result.canceled || !result.filePaths[0] ? null : grantPath(result.filePaths[0])
    }
    case 'select_markdown_file': {
      const isReferenceOnly = args.referenceOnly === true
      const multiple = args.multiple === true
      const extensions = isReferenceOnly ? ['md', 'markdown'] : ['md', 'markdown', 'txt']
      const result = await dialog.showOpenDialog(mainWindow!, {
        properties: multiple ? ['openFile', 'multiSelections'] : ['openFile'],
        ...(isReferenceOnly
          ? { defaultPath: dialogDefaultDirectory('ASR_LOCAL_REFERENCE_DEFAULT_DIR') }
          : {}),
        filters: [{ name: isReferenceOnly ? 'Markdown' : 'Markdown / 文本', extensions }]
      })
      if (multiple) return result.canceled ? [] : result.filePaths.map(grantPath)
      return result.canceled || !result.filePaths[0] ? null : grantPath(result.filePaths[0])
    }
    case 'select_output_dir': {
      const result = await dialog.showOpenDialog(mainWindow!, { properties: ['openDirectory', 'createDirectory'] })
      return result.canceled || !result.filePaths[0] ? null : grantOutputRoot(result.filePaths[0])
    }
    case 'read_text_file': {
      startupGate.assertReady('read_text_file')
      const filePath = assertAllowedPath(requireString(args, 'path')); const info = await stat(filePath); return { path: filePath, content: await readFile(filePath, 'utf8'), size_bytes: info.size, modified_ms: info.mtimeMs }
    }
    case 'save_text_file': {
      startupGate.assertReady('save_text_file')
      const filePath = assertAllowedPath(requireString(args, 'path')); const content = requireString(args, 'content')
      if (managedArtifactPaths.has(filePath)) throw new Error('MANAGED_ARTIFACT_IMMUTABLE: save a staged file and register a revision')
      await mkdir(path.dirname(filePath), { recursive: true }); await writeFile(filePath, content, 'utf8'); const info = await stat(filePath); return { path: filePath, size_bytes: info.size, modified_ms: info.mtimeMs }
    }
    case 'open_path': {
      startupGate.assertReady('open_path')
      const target = assertAllowedPath(requireString(args, 'path')); if (!existsSync(target)) throw new Error(`path does not exist: ${target}`)
      if (statSync(target).isFile()) shell.showItemInFolder(target)
      else { const error = await shell.openPath(target); if (error) throw new Error(error) }
      return null
    }
    case 'load_models_config': return host.loadModelsConfig()
    case 'save_model_paths': return host.saveModelPaths(args)
    case 'load_asr_profiles': return host.loadProfiles('asr')
    case 'save_asr_profile': return host.saveProfile('asr', args.profile as Record<string, unknown>)
    case 'delete_asr_profile': return host.deleteProfile('asr', requireString(args, 'name'))
    case 'load_summary_profiles': return host.loadProfiles('summary')
    case 'save_summary_profile': return host.saveProfile('summary', args.profile as Record<string, unknown>)
    case 'delete_summary_profile': return host.deleteProfile('summary', requireString(args, 'name'))
    case 'load_summary_templates': return host.loadTemplates()
    case 'save_summary_template': return host.saveTemplate(requireString(args, 'name'), requireString(args, 'prompt'))
    case 'delete_summary_template': return host.deleteTemplate(requireString(args, 'name'))
    case 'load_hotword_settings': return host.loadHotwordSettings()
    case 'save_hotword_settings': return host.saveHotwordSettings((args.settings ?? args) as Record<string, unknown>)
    case 'cancel_reference_hotwords': {
      const requestId = requireHotwordRequestId(args)
      if (!activeReferenceHotwordExtraction || activeReferenceHotwordExtraction.requestId !== requestId) {
        return { cancelled: false }
      }
      activeReferenceHotwordExtraction.controller.abort()
      return { cancelled: true }
    }
    case 'extract_reference_hotwords': {
      const diagnostic: ReferenceHotwordFailureContext = {
        stage: 'validation', startedAt: Date.now(), referencePath: args.referencePath, profileVersion: args.profileVersion,
      }
      let activeCall: { requestId: string; controller: AbortController } | null = null
      try {
        return await withReferenceHotwordFailureLogging(logger, diagnostic, async () => {
          const requestId = requireHotwordRequestId(args)
          diagnostic.requestId = requestId
          if (activeReferenceHotwordExtraction) throw new ReferenceHotwordError('busy')
          const controller = new AbortController()
          activeCall = { requestId, controller }
          activeReferenceHotwordExtraction = activeCall
          diagnostic.stage = 'document'
          const reference = await freezeReferenceDocumentRequest(
            { path: requireString(args, 'referencePath') },
            assertGrantedPath,
            { allowTextFiles: true },
          )
          if (!reference) throw new ReferenceHotwordError('reference_invalid')
          diagnostic.referenceSizeBytes = reference.size_bytes
          diagnostic.stage = 'profile'
          const profileId = requireString(args, 'profileId')
          const profileModel = typeof args.profileModel === 'string' ? args.profileModel.trim() : undefined
          const profileBaseUrl = typeof args.profileBaseUrl === 'string' ? args.profileBaseUrl.trim() : undefined
          if (profileModel) diagnostic.model = profileModel
          const profiles = await host.loadProfiles('summary')
          const trustedProfile = resolveTrustedReferenceHotwordProfile(
            profiles.profiles,
            profileId,
            args.profileVersion,
            { model: profileModel, baseUrl: profileBaseUrl },
          )
          diagnostic.model = trustedProfile.model
          let apiKey: string
          diagnostic.stage = 'credential'
          try {
            apiKey = await host.secretForProfile('summary', trustedProfile.id, trustedProfile.version, {
              model: trustedProfile.model, baseUrl: trustedProfile.baseUrl,
            })
          } catch {
            throw new ReferenceHotwordError('credential_unavailable')
          }
          diagnostic.stage = 'provider'
          return await extractReferenceHotwords({
            baseUrl: trustedProfile.baseUrl,
            apiKey,
            model: trustedProfile.model,
            document: reference,
            signal: controller.signal,
          })
        })
      } finally {
        if (activeCall && activeReferenceHotwordExtraction === activeCall) activeReferenceHotwordExtraction = null
      }
    }
    case 'list_history_items': return host.history(args.limit)
    case 'worker_health_check': return runtime.request('runtime.capabilities', {})
    case 'workflow_v2_capabilities': return runtime.request('runtime.capabilities', {})
    case 'workflow_v2_catalogs': return host.catalogs()
    case 'workflow_v2_prompt_preview': return runtime.request('prompt.preview', args.input as Record<string, unknown>)
    case 'workflow_v2_submit': {
      startupGate.assertReady('workflow_v2_submit')
      const draft = structuredClone(args.draft as Record<string, any>)
      assertAllowedPath(String(draft.source?.path ?? ''))
      assertAllowedPath(String(draft.output?.directory ?? ''))
      if (draft.summary && Object.prototype.hasOwnProperty.call(draft.summary, 'reference_document')) {
        draft.summary.reference_document = await freezeReferenceDocumentRequest(draft.summary.reference_document, assertGrantedPath)
      }
      if (draft.summary && Object.prototype.hasOwnProperty.call(draft.summary, 'reference_documents')) {
        draft.summary.reference_documents = await freezeReferenceDocumentRequests(draft.summary.reference_documents, assertGrantedPath)
      }
      const result = await runtime.request('workflow.submit', { draft: await host.trustedWorkflowDraft(draft) }, requireString(args, 'operationId'))
      return retainWorkflowResult(result)
    }
    case 'workflow_v2_resummarize': {
      startupGate.assertReady('workflow_v2_resummarize')
      const requestedSummary = structuredClone(args.summary as Record<string, any>)
      if (Object.prototype.hasOwnProperty.call(requestedSummary, 'reference_document')) {
        requestedSummary.reference_document = await freezeReferenceDocumentRequest(requestedSummary.reference_document, assertGrantedPath)
      }
      if (Object.prototype.hasOwnProperty.call(requestedSummary, 'reference_documents')) {
        requestedSummary.reference_documents = await freezeReferenceDocumentRequests(requestedSummary.reference_documents, assertGrantedPath)
      }
      const summary = await host.trustedSummaryRecipe(requestedSummary)
      const result = await runtime.request('workflow.resummarize', {
        source_workflow_id: requireString(args, 'sourceWorkflowId'),
        expected_attempt_id: requireString(args, 'expectedAttemptId'),
        expected_sequence: args.expectedSequence,
        input_artifact_id: requireString(args, 'inputArtifactId'),
        summary,
      }, requireString(args, 'operationId'))
      return retainWorkflowResult(result)
    }
    case 'workflow_v2_list': {
      const statuses = Array.isArray(args.statuses) ? args.statuses : []
      if (statuses.length === 0) {
        return startupGate.consumeOrFetchList(listStartupWorkflowsOptions())
      }
      return runtime.request('workflow.list', { statuses, cursor: null, limit: 100 })
    }
    case 'workflow_v2_get': return retainWorkflowResult(await runtime.request('workflow.get', { workflow_id: requireString(args, 'workflowId'), timeline_limit: args.timelineLimit ?? 200 }))
    case 'workflow_v2_clear': {
      const result = await runtime.request('workflow.clear', { workflow_id: requireString(args, 'workflowId') }, requireString(args, 'operationId'))
      const remaining = await runtime.request('workflow.list', { statuses: [], cursor: null, limit: 100 })
      await replaceOutputRootsFromSnapshots(Array.isArray((remaining as { items?: unknown }).items) ? (remaining as { items: unknown[] }).items : [])
      return result
    }
    case 'workflow_v2_control': return retainWorkflowResult(await runtime.request('workflow.control', { workflow_id: requireString(args, 'workflowId'), expected_attempt_id: requireString(args, 'expectedAttemptId'), action: requireString(args, 'action') }, requireString(args, 'operationId')))
    case 'workflow_v2_retry': return retainWorkflowResult(await runtime.request('workflow.retry', { workflow_id: requireString(args, 'workflowId'), expected_attempt_id: requireString(args, 'expectedAttemptId'), expected_sequence: args.expectedSequence, from_stage: requireString(args, 'fromStage'), input_artifact_id: args.inputArtifactId ?? null }, requireString(args, 'operationId')))
    case 'workflow_v2_register_revision': {
      startupGate.assertReady('workflow_v2_register_revision')
      return retainWorkflowResult(await runtime.request('artifact.register_revision', args.params as Record<string, unknown>, requireString(args, 'operationId')))
    }
    case 'workflow_v2_shutdown': await runtime.shutdown(); return { state: 'stopped', active_workflow_ids: [] }
    default: throw new Error(`Unsupported desktop command: ${command}`)
  }
}

async function createWindow(): Promise<void> {
  persistentOutputRoots.clear()
  for (const root of await loadOutputPathGrants(outputPathGrantsFile)) persistentOutputRoots.add(root)
  await host.initialize()
  const stateDir = process.env.ASR_LOCAL_STATE_DIR
  const legacyOutputs = legacyOutputsDir
  if (stateDir && legacyOutputs) {
    const source = path.join(legacyOutputs, '.workflow', 'registry.sqlite3')
    const target = path.join(stateDir, 'registry.sqlite3')
    if (!existsSync(target) && existsSync(source)) {
      await mkdir(stateDir, { recursive: true })
      await copyFile(source, target)
    }
  }
  const startupStartedAt = Date.now()
  mainWindow = new BrowserWindow({
    width: 1360, height: 900, minWidth: 1100, minHeight: 720, show: false, backgroundColor: '#f4f5f2',
    webPreferences: { preload: path.join(appDir, 'preload.cjs'), contextIsolation: true, nodeIntegration: false, sandbox: true },
  })
  mainWindow.on('closed', () => {
    activeReferenceHotwordExtraction?.controller.abort()
    activeReferenceHotwordExtraction = null
    mainWindow = null
  })
  const resetRendererZoom = () => {
    if (mainWindow && !mainWindow.isDestroyed()) mainWindow.webContents.setZoomFactor(1)
  }
  mainWindow.webContents.on('did-finish-load', () => {
    resetRendererZoom()
    const currentStatus = runtime.getRuntimeStatus()
    if (currentStatus && mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send(RUNTIME_STATUS_EVENT_CHANNEL, currentStatus)
    }
  })
  resetRendererZoom()
  mainWindow.once('ready-to-show', () => {
    if (!mainWindow || mainWindow.isDestroyed()) return
    mainWindow.maximize()
    mainWindow.show()
    logger.info('Main window ready to show', { elapsedMs: Date.now() - startupStartedAt })
  })
  mainWindow.webContents.setWindowOpenHandler(() => ({ action: 'deny' }))
  mainWindow.webContents.on('will-navigate', (event, url) => {
    const rendererUrl = process.env.ELECTRON_RENDERER_URL
    if (rendererUrl ? !url.startsWith(rendererUrl) : !url.startsWith('file:')) event.preventDefault()
  })
  // Start Python runtime and path-grant reconciliation in the background while
  // the protected window renders immediately. Renderer's initial workflow.list
  // reuses this single-flight task instead of starting a second bootstrap flow.
  void startupGate.runStartupReconciliation(listStartupWorkflowsOptions())
    .then(() => {
      logger.info('Workflow runtime and path grants ready', { elapsedMs: Date.now() - startupStartedAt })
    })
    .catch(() => {
      // Failure is already logged by listStartupWorkflowsOptions().onError and
      // surfaced to the renderer through runtime-status / workflow_v2_list.
    })
  const rendererUrl = process.env.ELECTRON_RENDERER_URL
  if (rendererUrl) await mainWindow.loadURL(rendererUrl)
  else await mainWindow.loadFile(path.join(desktopDir, 'dist', 'index.html'))
}

ipcMain.handle(DESKTOP_INVOKE_CHANNEL, async (event, command: unknown, args: unknown) => {
  assertTrustedSender(event)
  if (typeof command !== 'string' || !ALLOWED_COMMANDS.has(command)) throw new Error('Unsupported desktop command')
  if (args !== undefined && (typeof args !== 'object' || args === null || Array.isArray(args))) throw new Error('Desktop command args must be an object')
  return invoke(command, (args ?? {}) as Record<string, unknown>)
})

runtime.on('workflow-event', (payload: any) => {
  if (mainWindow && !mainWindow.isDestroyed()) mainWindow.webContents.send(WORKFLOW_EVENT_CHANNEL, payload)
  if (payload?.type !== 'credentials_required' || !payload?.data) return
  void host.credentialGrant(payload.data)
    .then(({ secret }) => runtime.request('secret.provide', buildSecretProvideParams(payload, secret)))
    .catch((error) => {
      logger.error('Credential grant rejected', {
        workflowId: String(payload.workflow_id ?? ''),
        attemptId: String(payload.attempt_id ?? ''),
        secretRequestId: String(payload.data.secret_request_id ?? ''),
        message: String(error),
      })
      console.error('Credential grant rejected:', error)
      void runtime.request('secret.reject', buildSecretRejectParams(payload))
        .catch((rejectError) => {
          logger.error('Credential rejection delivery failed', {
            workflowId: String(payload.workflow_id ?? ''),
            attemptId: String(payload.attempt_id ?? ''),
            secretRequestId: String(payload.data.secret_request_id ?? ''),
            message: String(rejectError),
          })
        })
    })
})
runtime.on('protocol-error', (error) => { logger.error('Workflow protocol error', { message: String(error) }); console.error(error) })
runtime.on('error', (error) => { startupGate.invalidateInitialCache(); logger.error('Workflow runtime error', { message: String(error) }); console.error(error) })
runtime.on('unavailable', (detail) => { startupGate.invalidateInitialCache(); logger.error('Workflow runtime unavailable', detail) })
runtime.on('runtime-status', (status) => {
  logger.info('Workflow runtime status', status)
  if (mainWindow && !mainWindow.isDestroyed()) mainWindow.webContents.send(RUNTIME_STATUS_EVENT_CHANNEL, status)
})

app.whenReady().then(createWindow)
app.on('window-all-closed', () => app.quit())
app.on('before-quit', (event) => {
  if (quitting) return
  event.preventDefault(); quitting = true
  void runtime.shutdown().finally(() => app.exit(0))
})
