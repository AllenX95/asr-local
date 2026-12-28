import { safeStorage } from 'electron'
import { existsSync } from 'node:fs'
import { copyFile, lstat, mkdir, readFile, readdir, rename, stat, writeFile } from 'node:fs/promises'
import path from 'node:path'
import { createHash } from 'node:crypto'
import { spawn } from 'node:child_process'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'
import { resolveSummaryTokenLimits } from './summaryModelLimits.js'

const require = createRequire(import.meta.url)
const vendorTomlPath = path.join(path.dirname(fileURLToPath(import.meta.url)), 'vendor', 'toml', 'toml.js')
const TOML = (existsSync(vendorTomlPath) ? require(vendorTomlPath) : require('@iarna/toml')) as typeof import('@iarna/toml')

type JsonObject = Record<string, any>
const SUMMARY_TEMPLATE_CATALOG_VERSION = 20
const SUMMARY_POLICY_SNAPSHOT = Object.freeze({ id: 'asr-reference-mutual-check', version: 1 })

export interface ReferenceDocumentSnapshot {
  name: string
  content: string
  size_bytes: number
  sha256: string
}

function validateReferenceDocumentSnapshot(value: unknown): ReferenceDocumentSnapshot {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error('INVALID_REQUEST: reference_document must be an object or null')
  }
  const input = value as Record<string, unknown>
  if (Object.prototype.hasOwnProperty.call(input, 'path')) {
    throw new Error('INVALID_REQUEST: reference_document must be frozen by the desktop host')
  }
  const name = typeof input.name === 'string' ? input.name.trim() : ''
  const content = typeof input.content === 'string' ? input.content : null
  const sizeBytes = input.size_bytes
  const sha256 = typeof input.sha256 === 'string' ? input.sha256.toLowerCase() : ''
  if (!name || name.includes('/') || name.includes('\\') || !content || !Number.isSafeInteger(sizeBytes) || Number(sizeBytes) < 1 || !/^[a-f0-9]{64}$/u.test(sha256)) {
    throw new Error('INVALID_REQUEST: reference_document snapshot is invalid')
  }
  if (!/\.(?:md|markdown)$/iu.test(name)) {
    throw new Error('INVALID_REQUEST: reference_document must be Markdown')
  }
  const actualSize = Buffer.byteLength(content, 'utf8')
  if (actualSize !== sizeBytes) {
    throw new Error('INVALID_REQUEST: reference_document size does not match content')
  }
  if (createHash('sha256').update(content, 'utf8').digest('hex') !== sha256) {
    throw new Error('INVALID_REQUEST: reference_document sha256 does not match content')
  }
  return { name, content, size_bytes: actualSize, sha256 }
}

export async function readReferenceDocumentSnapshot(filePath: string, options: { allowTextFiles?: boolean } = {}): Promise<ReferenceDocumentSnapshot> {
  const resolved = path.resolve(filePath)
  const extension = options.allowTextFiles ? /\.(?:md|markdown|txt)$/iu : /\.(?:md|markdown)$/iu
  if (!extension.test(path.basename(resolved))) {
    throw new Error(options.allowTextFiles
      ? 'REFERENCE_DOCUMENT_INVALID: only .md, .markdown and .txt files are supported'
      : 'REFERENCE_DOCUMENT_INVALID: only .md and .markdown files are supported')
  }
  let info
  try {
    info = await lstat(resolved)
  } catch (error) {
    throw new Error(`REFERENCE_DOCUMENT_UNREADABLE: file does not exist: ${resolved}`, { cause: error })
  }
  if (!info.isFile()) {
    throw new Error('REFERENCE_DOCUMENT_INVALID: selected reference must be a regular file')
  }
  let bytes: Buffer
  try {
    bytes = await readFile(resolved)
  } catch (error) {
    throw new Error(`REFERENCE_DOCUMENT_UNREADABLE: cannot read file: ${resolved}`, { cause: error })
  }
  if (bytes.byteLength < 1) {
    throw new Error('REFERENCE_DOCUMENT_INVALID: reference document is empty')
  }
  let content: string
  try {
    // Preserve a valid UTF-8 BOM so the frozen content, byte size and digest
    // all describe exactly the bytes selected by the user.
    content = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes)
  } catch {
    throw new Error('REFERENCE_DOCUMENT_INVALID: reference document must be valid UTF-8')
  }
  if (!content.trim()) {
    throw new Error('REFERENCE_DOCUMENT_INVALID: reference document is empty')
  }
  return Object.freeze({
    name: path.basename(resolved),
    content,
    size_bytes: bytes.byteLength,
    sha256: createHash('sha256').update(bytes).digest('hex'),
  })
}

export async function freezeReferenceDocumentRequest(
  value: unknown,
  authorizePath: (requestedPath: string) => string | Promise<string>,
  options: { allowTextFiles?: boolean } = {},
): Promise<ReferenceDocumentSnapshot | null> {
  if (value === null) return null
  if (!value || typeof value !== 'object' || Array.isArray(value) || typeof (value as Record<string, unknown>).path !== 'string') {
    throw new Error('INVALID_REQUEST: reference_document must be null or contain a selected path')
  }
  const requestedPath = (value as Record<string, unknown>).path as string
  if (!requestedPath.trim()) throw new Error('INVALID_REQUEST: reference_document path must be non-empty')
  const authorizedPath = await authorizePath(requestedPath)
  return readReferenceDocumentSnapshot(authorizedPath, options)
}

export async function freezeReferenceDocumentRequests(
  value: unknown,
  authorizePath: (requestedPath: string) => string | Promise<string>,
): Promise<ReferenceDocumentSnapshot[]> {
  if (!Array.isArray(value)) throw new Error('INVALID_REQUEST: reference_documents must be an array')
  const snapshots: ReferenceDocumentSnapshot[] = []
  for (const item of value) {
    const snapshot = await freezeReferenceDocumentRequest(item, authorizePath)
    if (!snapshot) throw new Error('INVALID_REQUEST: reference_documents cannot contain null')
    snapshots.push(snapshot)
  }
  return snapshots
}

function validateReferenceDocuments(input: JsonObject): void {
  const hasSingle = Object.prototype.hasOwnProperty.call(input, 'reference_document')
  const hasMultiple = Object.prototype.hasOwnProperty.call(input, 'reference_documents')
  if (hasSingle && hasMultiple) throw new Error('INVALID_REQUEST: provide reference_document or reference_documents, not both')
  if (hasSingle && input.reference_document !== null) {
    input.reference_document = validateReferenceDocumentSnapshot(input.reference_document)
  }
  if (hasMultiple) {
    if (!Array.isArray(input.reference_documents)) throw new Error('INVALID_REQUEST: reference_documents must be an array')
    input.reference_documents = input.reference_documents.map(validateReferenceDocumentSnapshot)
  }
}
const defaultModel = (modelPath: string, required: boolean, description: string) => ({ path: modelPath, required, description })

async function readToml(filePath: string, fallback: JsonObject): Promise<JsonObject> {
  if (!existsSync(filePath)) return structuredClone(fallback)
  return TOML.parse(await readFile(filePath, 'utf8')) as JsonObject
}

async function writeToml(filePath: string, value: JsonObject): Promise<void> {
  await mkdir(path.dirname(filePath), { recursive: true })
  const temp = `${filePath}.tmp-${process.pid}`
  await writeFile(temp, TOML.stringify(value), 'utf8')
  await rename(temp, filePath)
}

function stableId(prefix: string, name: string): string {
  const normalized = name.trim().toLowerCase()
  const slug = normalized.replace(/[^a-z0-9_-]+/g, '-').replace(/^-+|-+$/g, '')
  if (slug) return `${prefix}${slug}`
  const digest = createHash('sha256').update(normalized || name).digest('hex').slice(0, 12)
  return `${prefix}legacy-${digest}`
}

function normalizedTemplateName(value: unknown): string {
  return String(value ?? '').trim().toLocaleLowerCase()
}

function migrateLegacySummaryTemplatePrompt(prompt: string): string {
  const balancedPriority = '转录稿与参考速记共同作为本次交流的证据来源，不存在无条件的全局优先级。'
  return prompt
    .replace(/^(\s*\d+\.\s*)以转录稿为主要依据，参考速记仅作辅助核对专名、数字、结论和行动项；参考速记可能不完整或有误，不是金标准。/gmu, `$1${balancedPriority}`)
    .replace('两者冲突时以转录稿为主', '两份材料共同作为证据，不预设全局优先级；名称校准不替换整句事实')
}

function catalogVersion(raw: JsonObject): number {
  const parsed = Number(raw.catalog_version ?? raw.template_catalog_version ?? 1)
  return Number.isInteger(parsed) && parsed > 0 ? parsed : 1
}

function canonicalTemplateRoot(raw: JsonObject, templates: JsonObject[], version: number): JsonObject {
  const next: JsonObject = { ...raw, templates, catalog_version: version }
  delete next.template_catalog_version
  return next
}

function providerBindingDigest(profile: JsonObject, authMode: string): string {
  const canonical = JSON.stringify({
    auth_mode: authMode,
    base_url: String(profile.base_url ?? '').trim(),
    model: String(profile.model ?? '').trim(),
    profile_id: String(profile.id ?? ''),
    profile_version: Math.max(Number(profile.version ?? 1), 1),
  })
  return createHash('sha256').update(canonical).digest('hex')
}

function decryptSecret(stored: unknown): string {
  if (typeof stored !== 'string' || !stored) return ''
  if (!stored.startsWith('safe-storage:v1:')) return ''
  try { return safeStorage.decryptString(Buffer.from(stored.slice('safe-storage:v1:'.length), 'base64')) } catch { return '' }
}

function encryptSecret(secret: string): string {
  if (!secret.trim()) return ''
  if (!safeStorage.isEncryptionAvailable()) throw new Error('OS secure storage is unavailable')
  return `safe-storage:v1:${safeStorage.encryptString(secret.trim()).toString('base64')}`
}

function normalizeProfile(raw: JsonObject, prefix: string): JsonObject {
  const name = String(raw.name ?? '').trim()
  const summaryLimits = prefix === 'summary-profile-'
    ? resolveSummaryTokenLimits(raw.model, raw.base_url, raw.max_input_tokens, raw.max_output_tokens)
    : {}
  return {
    id: String(raw.id ?? '').trim() || stableId(prefix, name),
    version: Math.max(Number(raw.version ?? 1), 1),
    name,
    base_url: String(raw.base_url ?? '').trim(),
    model: String(raw.model ?? '').trim(),
    api_key: '',
    has_api_key: Boolean(raw.encrypted_api_key),
    ...summaryLimits,
  }
}

function normalizedProfileRecord(raw: JsonObject, prefix: string): JsonObject {
  return { ...raw, ...normalizeProfile(raw, prefix) }
}

function normalizeHotwordList(input: unknown): string[] {
  const rawList = Array.isArray(input)
    ? input.map((item) => String(item ?? ''))
    : typeof input === 'string'
      ? input.split(/\r?\n/u)
      : []
  const terms: string[] = []
  const seen = new Set<string>()
  for (const item of rawList) {
    const term = item.trim()
    if (!term || /[\p{Cc}\p{Cf}]/u.test(term)) continue
    const key = term.normalize('NFKC').toLowerCase()
    if (seen.has(key)) continue
    seen.add(key)
    terms.push(term)
  }
  return terms
}

export class HostServices {
  private readonly configDir: string
  private readonly outputsRoot: string
  constructor(private readonly projectRoot: string, configDir?: string, outputsRoot?: string, private readonly legacyConfigDir?: string, private readonly pythonExecutable?: string, private readonly legacyOutputsRoot?: string) {
    this.configDir = configDir ?? path.join(projectRoot, 'config')
    this.outputsRoot = outputsRoot ?? path.join(projectRoot, 'outputs')
  }

  async initialize(): Promise<void> {
    await mkdir(this.configDir, { recursive: true })
    await mkdir(this.outputsRoot, { recursive: true })
    if (this.legacyConfigDir && path.resolve(this.legacyConfigDir) !== path.resolve(this.configDir)) {
      for (const name of ['models.toml', 'summary_templates.toml', 'asr_profiles.toml', 'summary_profiles.toml', 'hotword_settings.toml']) {
        const source = path.join(this.legacyConfigDir, name)
        const target = path.join(this.configDir, name)
        if (!existsSync(target) && existsSync(source)) await copyFile(source, target)
      }
      await this.migrateLegacyModelPaths()
    }
    const defaultsDir = path.join(this.projectRoot, 'config')
    for (const name of ['models.toml', 'summary_templates.toml']) {
      const target = path.join(this.configDir, name)
      const source = path.join(defaultsDir, name)
      if (!existsSync(target) && existsSync(source) && path.resolve(target) !== path.resolve(source)) await copyFile(source, target)
    }
    await this.migrateSummaryTemplates(defaultsDir)
    await this.migrateLegacySecrets('asr_profiles.toml')
    await this.migrateLegacySecrets('summary_profiles.toml')
  }

  private async migrateSummaryTemplates(defaultsDir: string): Promise<void> {
    const sourcePath = path.join(defaultsDir, 'summary_templates.toml')
    const targetPath = path.join(this.configDir, 'summary_templates.toml')
    if (path.resolve(sourcePath) === path.resolve(targetPath) || !existsSync(sourcePath) || !existsSync(targetPath)) return

    const source = await readToml(sourcePath, { templates: [], catalog_version: SUMMARY_TEMPLATE_CATALOG_VERSION })
    const target = await readToml(targetPath, { templates: [], catalog_version: 1 })
    const sourceVersion = catalogVersion(source)
    const targetVersion = catalogVersion(target)
    const needsUpgrade = sourceVersion > targetVersion
    const needsCanonicalize = Object.prototype.hasOwnProperty.call(target, 'template_catalog_version')
      || !Object.prototype.hasOwnProperty.call(target, 'catalog_version')
    if (!needsUpgrade && !needsCanonicalize) return

    const sourceTemplates = Array.isArray(source.templates) ? source.templates as JsonObject[] : []
    const targetTemplates = Array.isArray(target.templates) ? target.templates as JsonObject[] : []
    const matchedTargetIndexes = new Set<number>()
    const migrated = needsUpgrade ? sourceTemplates.map((item) => {
      const sourceId = String(item.id ?? '').trim()
      let index = sourceId
        ? targetTemplates.findIndex((candidate, candidateIndex) => !matchedTargetIndexes.has(candidateIndex) && String(candidate.id ?? '').trim() === sourceId)
        : -1
      if (index < 0) {
        const name = normalizedTemplateName(item.name)
        index = targetTemplates.findIndex((candidate, candidateIndex) => !matchedTargetIndexes.has(candidateIndex) && normalizedTemplateName(candidate.name) === name)
      }
      if (index >= 0) {
        matchedTargetIndexes.add(index)
        const targetTemplate = targetTemplates[index]
        const migratedTemplate = { ...targetTemplate, ...item }
        const targetTemplateVersion = Number.isInteger(Number(targetTemplate.version)) && Number(targetTemplate.version) > 0
          ? Number(targetTemplate.version)
          : 1
        const sourceTemplateVersion = Number.isInteger(Number(item.version)) && Number(item.version) > 0
          ? Number(item.version)
          : 1
        if (typeof targetTemplate.prompt === 'string') {
          migratedTemplate.prompt = migrateLegacySummaryTemplatePrompt(targetTemplate.prompt)
        }
        const promptChanged = migratedTemplate.prompt !== targetTemplate.prompt
        migratedTemplate.version = Math.max(targetTemplateVersion + (promptChanged ? 1 : 0), sourceTemplateVersion)
        return migratedTemplate
      }
      return { ...item }
    }) : targetTemplates
    const customTemplates = targetTemplates.filter((_, index) => !matchedTargetIndexes.has(index))
    const migratedTemplates = needsUpgrade ? [...migrated, ...customTemplates] : targetTemplates
    const nextVersion = Math.max(sourceVersion, targetVersion)
    const backupPath = `${targetPath}.pre-catalog-v${sourceVersion}.bak`
    if (!existsSync(backupPath)) await copyFile(targetPath, backupPath)
    await writeToml(targetPath, canonicalTemplateRoot(target, migratedTemplates, nextVersion))
  }

  private async migrateLegacyModelPaths(): Promise<void> {
    if (!this.legacyConfigDir) return
    const filePath = path.join(this.configDir, 'models.toml')
    if (!existsSync(filePath)) return
    const raw = await readToml(filePath, {})
    const legacyRoot = path.dirname(path.resolve(this.legacyConfigDir))
    let changed = false
    for (const key of ['qwen3_asr_1_7b', 'pyannote_speaker_diarization']) {
      const configured = String(raw[key]?.path ?? '').trim()
      if (!configured || path.isAbsolute(configured)) continue
      const absolute = path.resolve(legacyRoot, configured)
      if (!existsSync(absolute)) continue
      raw[key].path = absolute.replace(/\\/g, '/')
      changed = true
    }
    if (!changed) return
    const backup = `${filePath}.pre-electron.bak`
    if (!existsSync(backup)) await copyFile(filePath, backup)
    await writeToml(filePath, raw)
  }

  private async migrateLegacySecrets(name: string): Promise<void> {
    const filePath = path.join(this.configDir, name)
    if (!existsSync(filePath) || !this.pythonExecutable || process.platform !== 'win32') return
    const raw = await readToml(filePath, { profiles: [] })
    let changed = false
    for (const profile of raw.profiles ?? []) {
      const stored = String(profile.encrypted_api_key ?? '')
      if (!stored || stored.startsWith('safe-storage:v1:')) continue
      try {
        const plaintext = await this.decryptLegacyDpapi(stored)
        profile.encrypted_api_key = encryptSecret(plaintext)
        changed = true
      } catch (error) {
        console.warn(`Credential in ${name} requires manual re-entry:`, error instanceof Error ? error.message : String(error))
      }
    }
    if (!changed) return
    const backup = `${filePath}.pre-electron.bak`
    if (!existsSync(backup)) await copyFile(filePath, backup)
    await writeToml(filePath, raw)
  }

  private decryptLegacyDpapi(ciphertext: string): Promise<string> {
    const workerDir = path.join(this.projectRoot, 'apps', 'worker-python')
    return new Promise((resolve, reject) => {
      const child = spawn(this.pythonExecutable!, ['-X', 'utf8', '-m', 'app.diagnostics.dpapi'], { cwd: workerDir, windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'] })
      const stdout: Buffer[] = []; const stderr: Buffer[] = []
      child.stdout.on('data', (chunk: Buffer) => stdout.push(chunk)); child.stderr.on('data', (chunk: Buffer) => stderr.push(chunk))
      child.once('error', reject)
      child.once('exit', (code) => {
        if (code !== 0) { reject(new Error(`Legacy credential migration failed: ${Buffer.concat(stderr).toString('utf8').trim()}`)); return }
        try { resolve(Buffer.from(Buffer.concat(stdout).toString('ascii'), 'base64').toString('utf8')) } catch (error) { reject(error) }
      })
      child.stdin.end(ciphertext, 'ascii')
    })
  }

  async loadModelsConfig(): Promise<JsonObject> {
    const configPath = path.join(this.configDir, 'models.toml')
    const defaults = {
      model_root: 'models',
      qwen3_asr_1_7b: defaultModel('models/Qwen/Qwen3-ASR-1.7B', true, 'Manual local path for the downloaded Qwen3-ASR-1.7B model directory.'),
      pyannote_speaker_diarization: defaultModel('models/pyannote/speaker-diarization-community-1', true, 'Manual local path for the downloaded pyannote speaker diarization model directory.'),
    }
    const loaded = await readToml(configPath, defaults)
    const raw = {
      model_root: String(loaded.model_root ?? defaults.model_root),
      qwen3_asr_1_7b: { ...defaults.qwen3_asr_1_7b, ...(loaded.qwen3_asr_1_7b ?? {}) },
      pyannote_speaker_diarization: { ...defaults.pyannote_speaker_diarization, ...(loaded.pyannote_speaker_diarization ?? {}) },
    }
    const resolveModel = (entry: JsonObject) => path.isAbsolute(entry.path) ? entry.path : path.join(this.projectRoot, entry.path)
    const qwenPath = resolveModel(raw.qwen3_asr_1_7b)
    const pyannotePath = resolveModel(raw.pyannote_speaker_diarization)
    return { project_root: this.projectRoot, config_path: configPath, raw, qwen_path: qwenPath, pyannote_path: pyannotePath, qwen_exists: existsSync(qwenPath), pyannote_exists: existsSync(pyannotePath) }
  }

  async saveModelPaths(args: JsonObject): Promise<JsonObject> {
    const current = (await this.loadModelsConfig()).raw
    current.model_root = String(args.modelRoot ?? current.model_root).trim().replace(/\\/g, '/')
    current.qwen3_asr_1_7b.path = String(args.qwenPath).trim().replace(/\\/g, '/')
    current.pyannote_speaker_diarization.path = String(args.pyannotePath).trim().replace(/\\/g, '/')
    await writeToml(path.join(this.configDir, 'models.toml'), current)
    return this.loadModelsConfig()
  }

  async loadProfiles(kind: 'asr' | 'summary'): Promise<JsonObject> {
    const filePath = path.join(this.configDir, kind === 'asr' ? 'asr_profiles.toml' : 'summary_profiles.toml')
    const raw = await readToml(filePath, { profiles: [], last_profile: null })
    const prefix = kind === 'asr' ? 'cloud-asr-profile-' : 'summary-profile-'
    return { profiles: (raw.profiles ?? []).map((item: JsonObject) => normalizeProfile(item, prefix)).sort((a: JsonObject, b: JsonObject) => a.name.localeCompare(b.name)), last_profile: raw.last_profile || null }
  }

  async saveProfile(kind: 'asr' | 'summary', input: JsonObject): Promise<JsonObject> {
    const name = String(input.name ?? '').trim(); if (!name) throw new Error('profile name is empty')
    const filePath = path.join(this.configDir, kind === 'asr' ? 'asr_profiles.toml' : 'summary_profiles.toml')
    const raw = await readToml(filePath, { profiles: [], last_profile: null })
    const profiles = (raw.profiles ?? []) as JsonObject[]
    const index = profiles.findIndex((item) => String(item.name ?? '').toLowerCase() === name.toLowerCase())
    const previous = index >= 0 ? profiles[index] : null
    const prefix = kind === 'asr' ? 'cloud-asr-profile-' : 'summary-profile-'
    const secret = String(input.api_key ?? '').trim()
    const storedSecret = secret ? encryptSecret(secret) : String(previous?.encrypted_api_key ?? '')
    const next = {
      id: String(input.id ?? previous?.id ?? '').trim() || stableId(prefix, name),
      version: previous ? Math.max(Number(previous.version ?? 1), 1) + 1 : Math.max(Number(input.version ?? 1), 1),
      name,
      base_url: String(input.base_url ?? '').trim(),
      model: String(input.model ?? '').trim(),
      encrypted_api_key: storedSecret,
      ...(kind === 'summary' ? resolveSummaryTokenLimits(
        input.model, input.base_url,
        input.max_input_tokens ?? previous?.max_input_tokens,
        input.max_output_tokens ?? previous?.max_output_tokens,
      ) : {}),
    }
    if (index >= 0) profiles[index] = next; else profiles.push(next)
    profiles.sort((a, b) => String(a.name).localeCompare(String(b.name)))
    await writeToml(filePath, { last_profile: name, profiles })
    return this.loadProfiles(kind)
  }

  async deleteProfile(kind: 'asr' | 'summary', nameInput: string): Promise<JsonObject> {
    const filePath = path.join(this.configDir, kind === 'asr' ? 'asr_profiles.toml' : 'summary_profiles.toml')
    const raw = await readToml(filePath, { profiles: [], last_profile: null })
    const name = nameInput.trim().toLowerCase()
    raw.profiles = (raw.profiles ?? []).filter((item: JsonObject) => String(item.name ?? '').toLowerCase() !== name)
    if (String(raw.last_profile ?? '').toLowerCase() === name) raw.last_profile = raw.profiles[0]?.name ?? null
    await writeToml(filePath, raw)
    return this.loadProfiles(kind)
  }

  async secretForProfile(kind: 'asr' | 'summary', profileId: string, version: number, binding?: { model: string; baseUrl: string }): Promise<string> {
    const filePath = path.join(this.configDir, kind === 'asr' ? 'asr_profiles.toml' : 'summary_profiles.toml')
    const raw = await readToml(filePath, { profiles: [] })
    const prefix = kind === 'asr' ? 'cloud-asr-profile-' : 'summary-profile-'
    const matches = (raw.profiles ?? []).map((item: JsonObject) => normalizedProfileRecord(item, prefix)).filter((item: JsonObject) => item.id === profileId && item.version === version
      && (!binding || (item.model === binding.model && item.base_url === binding.baseUrl)))
    // Legacy settings may share an ID/version across different models. Bound
    // callers must resolve exactly one provider before decrypting its secret.
    const profile = binding && matches.length !== 1 ? undefined : matches[0]
    if (!profile) throw new Error('CREDENTIAL_REJECTED: profile snapshot not found')
    const secret = decryptSecret(profile.encrypted_api_key)
    if (!secret) throw new Error('CREDENTIAL_REJECTED: profile credential is unavailable or requires migration')
    return secret
  }

  async credentialGrant(requestData: JsonObject): Promise<{ secret: string; expectedBinding: string }> {
    const purpose = String(requestData.purpose ?? '')
    const kind = purpose === 'summary_api' ? 'summary' : purpose === 'cloud_asr' ? 'asr' : null
    if (!kind) throw new Error(`CREDENTIAL_REJECTED: unsupported purpose ${purpose}`)
    const filePath = path.join(this.configDir, kind === 'asr' ? 'asr_profiles.toml' : 'summary_profiles.toml')
    const raw = await readToml(filePath, { profiles: [] })
    const prefix = kind === 'asr' ? 'cloud-asr-profile-' : 'summary-profile-'
    const profile = (raw.profiles ?? []).map((item: JsonObject) => normalizedProfileRecord(item, prefix)).find((item: JsonObject) => item.id === String(requestData.profile_id) && item.version === Number(requestData.profile_version))
    if (!profile) throw new Error('CREDENTIAL_REJECTED: profile snapshot not found')
    const expectedBinding = providerBindingDigest(profile, 'bearer')
    if (requestData.provider_binding_sha256 !== expectedBinding) throw new Error('CREDENTIAL_REJECTED: provider binding does not match the submitted profile snapshot')
    const secret = decryptSecret(profile.encrypted_api_key)
    if (!secret) throw new Error('CREDENTIAL_REJECTED: profile credential is unavailable or requires migration')
    return { secret, expectedBinding }
  }

  async loadTemplates(): Promise<JsonObject[]> {
    const raw = await readToml(path.join(this.configDir, 'summary_templates.toml'), { templates: [] })
    return (raw.templates ?? []).map((item: JsonObject) => ({ id: String(item.id ?? '').trim() || stableId('summary-template-', String(item.name ?? '')), version: Math.max(Number(item.version ?? 1), 1), name: String(item.name ?? ''), prompt: String(item.prompt ?? '') }))
  }

  async saveTemplate(nameInput: string, promptInput: string): Promise<JsonObject[]> {
    const name = nameInput.trim(); if (!name) throw new Error('template name is empty')
    const filePath = path.join(this.configDir, 'summary_templates.toml'); const raw = await readToml(filePath, { templates: [], catalog_version: SUMMARY_TEMPLATE_CATALOG_VERSION }); const templates = Array.isArray(raw.templates) ? raw.templates as JsonObject[] : []
    const index = templates.findIndex((item) => String(item.name).toLowerCase() === name.toLowerCase()); const previous = index >= 0 ? templates[index] : null
    const next = { id: previous?.id || stableId('summary-template-', name), version: previous ? Math.max(Number(previous.version ?? 1), 1) + 1 : 1, name, prompt: promptInput.trim() }
    if (index >= 0) templates[index] = next; else templates.push(next); templates.sort((a, b) => String(a.name).localeCompare(String(b.name)))
    await writeToml(filePath, canonicalTemplateRoot(raw, templates, Math.max(catalogVersion(raw), SUMMARY_TEMPLATE_CATALOG_VERSION))); return this.loadTemplates()
  }

  async deleteTemplate(nameInput: string): Promise<JsonObject[]> {
    const filePath = path.join(this.configDir, 'summary_templates.toml'); const raw = await readToml(filePath, { templates: [], catalog_version: SUMMARY_TEMPLATE_CATALOG_VERSION }); const name = nameInput.trim().toLowerCase()
    const templates = (raw.templates ?? []).filter((item: JsonObject) => String(item.name).toLowerCase() !== name)
    await writeToml(filePath, canonicalTemplateRoot(raw, templates, Math.max(catalogVersion(raw), SUMMARY_TEMPLATE_CATALOG_VERSION))); return this.loadTemplates()
  }

  async loadHotwordSettings(): Promise<{ profile_name: string; default_hotwords: string[] }> {
    const raw = await readToml(path.join(this.configDir, 'hotword_settings.toml'), { profile_name: '', default_hotwords: [] })
    return {
      profile_name: String(raw.profile_name ?? '').trim(),
      default_hotwords: normalizeHotwordList(raw.default_hotwords),
    }
  }

  async saveHotwordSettings(input: JsonObject): Promise<{ profile_name: string; default_hotwords: string[] }> {
    const next = {
      profile_name: String(input.profile_name ?? '').trim(),
      default_hotwords: normalizeHotwordList(input.default_hotwords),
    }
    await writeToml(path.join(this.configDir, 'hotword_settings.toml'), next)
    return this.loadHotwordSettings()
  }

  async catalogs(): Promise<JsonObject> {
    const profiles = (await this.loadProfiles('summary')).profiles.map((profile: JsonObject) => { const authMode = profile.has_api_key ? 'bearer' : 'none'; return { ...profile, auth_mode: authMode, provider_binding_sha256: providerBindingDigest(profile, authMode) } })
    return { summary_profiles: profiles, summary_templates: await this.loadTemplates() }
  }

  async trustedSummaryRecipe(input: JsonObject): Promise<JsonObject> {
    const profileId = String(input.profile_id ?? '').trim()
    const profileVersion = Number(input.profile_version)
    const templateInput = input.template as JsonObject | undefined
    const templateId = String(templateInput?.id ?? '').trim()
    const templateVersion = Number(templateInput?.version)
    if (!profileId || !Number.isInteger(profileVersion) || profileVersion < 1 || !templateId || !Number.isInteger(templateVersion) || templateVersion < 1) {
      throw new Error('INVALID_REQUEST: summary profile and template identities are required')
    }
    const raw = await readToml(path.join(this.configDir, 'summary_profiles.toml'), { profiles: [] })
    const profile = (raw.profiles ?? [])
      .map((item: JsonObject) => normalizedProfileRecord(item, 'summary-profile-'))
      .find((item: JsonObject) => item.id === profileId && item.version === profileVersion)
    if (!profile) throw new Error('SUMMARY_PROFILE_NOT_FOUND: trusted profile version is unavailable')
    const template = (await this.loadTemplates()).find((item: JsonObject) => item.id === templateId && item.version === templateVersion)
    if (!template) throw new Error('SUMMARY_TEMPLATE_NOT_FOUND: trusted template version is unavailable')
    const authMode = profile.encrypted_api_key ? 'bearer' : 'none'
    const recipe: JsonObject = {
      profile_id: profile.id,
      profile_version: profile.version,
      base_url: String(profile.base_url ?? '').trim(),
      auth_mode: authMode,
      model: String(profile.model ?? '').trim(),
      model_source: 'profile_default',
      credential_ref: authMode === 'bearer' ? `summary:${profile.id}` : null,
      provider_binding_sha256: providerBindingDigest(profile, authMode),
      policy_snapshot: { ...SUMMARY_POLICY_SNAPSHOT },
      template: { id: template.id, version: template.version, name: template.name, prompt_snapshot: template.prompt },
      context_strategy: 'auto',
      input_token_budget: profile.max_input_tokens,
      max_output_tokens: profile.max_output_tokens,
    }
    const references = { ...input }
    validateReferenceDocuments(references)
    if (Object.prototype.hasOwnProperty.call(references, 'reference_document')) recipe.reference_document = references.reference_document
    if (Object.prototype.hasOwnProperty.call(references, 'reference_documents')) recipe.reference_documents = references.reference_documents
    return recipe
  }

  async trustedWorkflowDraft(input: JsonObject): Promise<JsonObject> {
    const draft = structuredClone(input)
    const requested = draft.summary ?? {}
    const raw = await readToml(path.join(this.configDir, 'summary_profiles.toml'), { profiles: [] })
    const profile = (raw.profiles ?? []).map((item: JsonObject) => normalizedProfileRecord(item, 'summary-profile-')).find((item: JsonObject) => item.id === String(requested.profile_id) && item.version === Number(requested.profile_version))
    if (!profile) throw new Error('SUMMARY_PROFILE_NOT_FOUND: trusted profile version is unavailable')
    const authMode = profile.encrypted_api_key ? 'bearer' : 'none'
    const templates = await this.loadTemplates()
    const template = templates.find((item) => item.id === requested.template?.id && item.version === requested.template?.version)
    if (!template) throw new Error('SUMMARY_TEMPLATE_NOT_FOUND: trusted template version is unavailable')
    validateReferenceDocuments(requested)
    draft.summary = {
      ...requested,
      profile_id: profile.id,
      profile_version: Math.max(Number(profile.version ?? 1), 1),
      base_url: String(profile.base_url ?? '').trim(),
      auth_mode: authMode,
      model: String(profile.model ?? '').trim(),
      input_token_budget: profile.max_input_tokens,
      max_output_tokens: profile.max_output_tokens,
      model_source: 'profile_default',
      credential_ref: authMode === 'bearer' ? `summary:${profile.id}` : null,
      provider_binding_sha256: providerBindingDigest(profile, authMode),
      policy_snapshot: { ...SUMMARY_POLICY_SNAPSHOT },
      template: { id: template.id, version: template.version, name: template.name, prompt_snapshot: template.prompt },
    }
    return draft
  }

  async history(limitInput: unknown): Promise<JsonObject[]> {
    const limit = limitInput == null ? 100 : Number(limitInput)
    if (!Number.isInteger(limit) || limit < 0) throw new Error('limit must be a non-negative integer')
    const roots = [this.outputsRoot, this.legacyOutputsRoot]
      .filter((root): root is string => Boolean(root && existsSync(root)))
      .map((root) => path.resolve(root))
    if (!roots.length) return []

    const items: JsonObject[] = []
    const skipped = new Set(['.jobs', '.staging', 'logs', 'webview2-data', 'node_modules', 'target'])
    const walk = async (root: string, directory: string): Promise<void> => {
      for (const entry of await readdir(directory, { withFileTypes: true })) {
        if (entry.isDirectory()) {
          if (!skipped.has(entry.name) && !entry.name.startsWith('cargo-target-')) await walk(root, path.join(directory, entry.name))
          continue
        }
        if (!entry.isFile() || path.extname(entry.name).toLowerCase() !== '.md') continue
        const filePath = path.join(directory, entry.name)
        const info = await stat(filePath)
        const relativeParts = path.relative(root, filePath).split(path.sep)
        const category = relativeParts.length > 1 ? relativeParts[relativeParts.length - 2] : ''
        const suffix = entry.name.endsWith('.summary.md') ? '.summary.md' : entry.name.endsWith('.draft.md') ? '.draft.md' : entry.name.endsWith('.transcript.md') ? '.transcript.md' : ''
        const kind = category === 'summary' || suffix === '.summary.md'
          ? 'summary'
          : category === 'transcripts' || suffix === '.transcript.md'
            ? 'transcript'
            : suffix === '.draft.md' ? 'draft' : 'markdown'
        const companion = kind === 'summary' || kind === 'transcript' ? filePath.slice(0, -3) + '.json' : null
        items.push({ id: filePath, kind, title: entry.name, path: filePath, companion_json_path: companion && existsSync(companion) ? companion : null, modified_ms: info.mtimeMs, size_bytes: info.size })
      }
    }
    for (const root of roots) await walk(root, root)
    const unique = new Map(items.map((item) => [item.path, item]))
    return [...unique.values()].sort((a, b) => b.modified_ms - a.modified_ms).slice(0, limit)
  }
}
