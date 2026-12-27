<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue';
import { ChevronDown, ChevronRight, Clock3, FolderOpen, Pause, Play, RefreshCw, RotateCcw, Square, Trash2 } from '@lucide/vue';
import { api } from '../../ipc/desktopClient';
import type { PipelineProfile, WorkflowCatalogs, WorkflowSummaryProfile, WorkflowSummaryTemplate } from '../../ipc/workerTypes';
import { useAppStore } from '../../stores/appStore';
import { useWorkflowStore } from '../../stores/workflowStore';
import { taskControlActions } from '../../workflows/taskControls';
import { chunkProgressLabel } from '../../workflows/progress';
import { artifactStagingPath, describeUtf8Content } from '../../workflows/artifactRevision';
import type { WorkflowDraft, WorkflowSnapshot } from '../../workflows/types';
import { nextBaseNameForAudioSelection } from './workflowNaming';
import { createTaskCenterState, toggleDiagnostics, toggleResummary } from './taskCenterState';
import {
  isSameReferenceHotwordRequest,
  formatReferenceHotwordError,
  matchingReferenceHotwordProfiles,
  mergeReferenceHotwords,
  parseHotwordInput,
  preferredReferenceHotwordProfileName,
  runReferenceHotwordBatch,
  type ReferenceHotwordBatchFailure,
  type ReferenceHotwordRequestIdentity,
} from './referenceHotwords';
import { buildWorkflowDraft } from './workflowDraft';

const appStore = useAppStore();
const workflowStore = useWorkflowStore();

const sourcePath = ref('');
const outputDir = ref('');
const baseName = ref('meeting');
const recordingBackground = ref('');
const hotwordsText = ref('');
const extraInstruction = ref('');
const devicePolicy = ref<'auto' | 'cpu' | 'cuda'>('auto');
const pipelineProfile = ref<Exclude<PipelineProfile, 'cloud_asr'>>('pyannote_qwen3_asr');
const selectedProfileName = ref('');
const selectedTemplateName = ref('');
const referenceMarkdownPaths = ref<string[]>([]);
const hotwordSourcePaths = ref<string[]>([]);
const hotwordReferenceToAdd = ref('');
const referenceHotwordProfileName = ref('');
const includeDefaultHotwords = ref(true);
const privacyConfirmed = ref(false);
const error = ref('');
const controlErrors = ref<Record<string, string>>({});
const submitting = ref(false);
const catalogs = ref<WorkflowCatalogs>({ summary_profiles: [], summary_templates: [] });
const editingArtifactId = ref<string | null>(null);
const artifactText = ref('');
const artifactError = ref('');
const artifactSaving = ref(false);
const refreshing = ref(false);
const clearingWorkflowId = ref<string | null>(null);
const recentExpanded = ref(true);
const recentVisibleCount = ref(6);
const taskCenterState = reactive(createTaskCenterState());
const resummaryProfileName = ref('');
const resummaryTemplateName = ref('');
const resummaryPrivacyConfirmed = ref(false);
const resummarizing = ref(false);
const referenceHotwordError = ref('');
const referenceHotwordNotice = ref('');
const referenceHotwordsBusy = ref(false);
const referenceHotwordCancelRequested = ref(false);
const referenceHotwordProgress = ref<{ index: number; total: number; path: string } | null>(null);
const referenceHotwordFailures = ref<ReferenceHotwordBatchFailure[]>([]);
const activeReferenceHotwordRequest = ref<ReferenceHotwordRequestIdentity | null>(null);
let viewUnmounted = false;
const manualHotwordCount = computed(() => parseHotwordInput(hotwordsText.value).length);
const defaultHotwords = computed(() => appStore.hotwordSettings.default_hotwords ?? []);
const effectiveHotwordCount = computed(() => {
  const merged = includeDefaultHotwords.value && defaultHotwords.value.length
    ? mergeReferenceHotwords(hotwordsText.value, defaultHotwords.value).text
    : hotwordsText.value;
  return parseHotwordInput(merged).length;
});
const pyannoteReady = computed(() => appStore.settings.models?.pyannote_exists ?? false);
const qwenReady = computed(() => appStore.settings.models?.qwen_exists ?? false);
const runtimeReadiness = computed(() => (appStore.settings.health?.model_readiness ?? null) as Record<string, any> | null);
const qwenRuntimeReady = computed(() => runtimeReadiness.value ? Boolean(runtimeReadiness.value.qwen?.runtime_ready) : true);

const availableProfiles = computed<WorkflowSummaryProfile[]>(() => {
  if (catalogs.value.summary_profiles.length) return catalogs.value.summary_profiles;
  return appStore.summaryProfiles.profiles.map((profile) => ({
    id: profile.id || `summary-profile-${profile.name}`,
    version: profile.version || 1,
    name: profile.name,
    base_url: profile.base_url,
    model: profile.model,
    max_input_tokens: profile.max_input_tokens,
    max_output_tokens: profile.max_output_tokens,
    auth_mode: (profile.has_api_key || profile.api_key.trim()) ? 'bearer' : 'none',
    provider_binding_sha256: `catalog:${profile.id}:v${profile.version}`,
  }));
});
const availableTemplates = computed<WorkflowSummaryTemplate[]>(() => {
  if (catalogs.value.summary_templates.length) return catalogs.value.summary_templates;
  return appStore.summaryTemplates.map((template) => ({
    id: template.id || `summary-template-${template.name}`,
    version: template.version || 1,
    name: template.name,
    prompt: template.prompt,
  }));
});
const selectedProfile = computed(() =>
  availableProfiles.value.find((profile) => profile.name === selectedProfileName.value) ?? null,
);
const referenceHotwordProfiles = computed(() => matchingReferenceHotwordProfiles(availableProfiles.value));
const selectedReferenceHotwordProfile = computed(() =>
  referenceHotwordProfiles.value.find((profile) => profile.name === referenceHotwordProfileName.value) ?? null,
);
const availableHotwordReferences = computed(() => referenceMarkdownPaths.value.filter((path) => !hotwordSourcePaths.value.includes(path)));
const referenceHotwordAuthorizationText = computed(() => {
  if (!hotwordSourcePaths.value.length) return '请选择用于提取热词的文本文件。';
  const profile = selectedReferenceHotwordProfile.value;
  if (!profile) {
    return '请先在设置中添加可用的模型 Profile 并配置 API Key（可在“热词提取配置”指定默认项）。';
  }
  if (profile.auth_mode !== 'bearer') {
    return `所选 Profile（${profile.name}）尚未配置 API Key。请在设置中填写并保存密钥。`;
  }
  return `将所选的 ${hotwordSourcePaths.value.length} 个文本文件依次发送到 ${profile.base_url}，使用模型 ${profile.model} 提取热词。`;
});
const selectedTemplate = computed(() =>
  availableTemplates.value.find((template) => template.name === selectedTemplateName.value) ?? null,
);
const resummaryProfile = computed(() =>
  availableProfiles.value.find((profile) => profile.name === resummaryProfileName.value) ?? null,
);
const resummaryTemplate = computed(() =>
  availableTemplates.value.find((template) => template.name === resummaryTemplateName.value) ?? null,
);
const resummaryProviderAuthorizationText = computed(() => {
  if (!resummaryProfile.value) return '';
  return `转录文本和原有参考速记（如有）将发送到 ${resummaryProfile.value.base_url}，使用模型 ${resummaryProfile.value.model}。`;
});
const providerAuthorizationText = computed(() => {
  const notices: string[] = [];
  if (selectedProfile.value) {
    notices.push(referenceMarkdownPaths.value.length
      ? `转录文本和参考速记将发送到 ${selectedProfile.value.base_url}，使用模型 ${selectedProfile.value.model}`
      : `转录文本将发送到 ${selectedProfile.value.base_url}，使用模型 ${selectedProfile.value.model}`);
  }
  return notices.length ? `${notices.join('；')}。` : '';
});
const pipelineLabel = computed(() => 'Qwen3-ASR');

watch(selectedProfileName, () => {
  privacyConfirmed.value = false;
});
watch(referenceMarkdownPaths, () => {
  privacyConfirmed.value = false;
});
watch(hotwordSourcePaths, () => {
  referenceHotwordError.value = '';
  referenceHotwordNotice.value = '';
  referenceHotwordFailures.value = [];
  cancelActiveReferenceHotwordRequest();
});
watch(() => {
  const profile = selectedReferenceHotwordProfile.value;
  return profile ? `${profile.name}:${profile.id}:${profile.version}:${profile.model}:${profile.base_url}` : '';
}, () => {
  referenceHotwordError.value = '';
  referenceHotwordNotice.value = '';
  referenceHotwordFailures.value = [];
  cancelActiveReferenceHotwordRequest();
});
watch(resummaryProfileName, () => {
  resummaryPrivacyConfirmed.value = false;
});
const selectedWorkflow = computed<WorkflowSnapshot | null>(() => {
  const id = workflowStore.selectedWorkflowId;
  return id ? workflowStore.workflowsById[id] ?? null : null;
});
const activeStatuses = new Set(['queued', 'running', 'paused', 'waiting_for_secret']);
const activeWorkflows = computed(() => workflowStore.workflows.filter((item) => activeStatuses.has(item.status)));
const recentWorkflows = computed(() => workflowStore.workflows.filter((item) => !activeStatuses.has(item.status)));
const visibleRecentWorkflows = computed(() => recentWorkflows.value.slice(0, recentVisibleCount.value));
const runningCount = computed(() => activeWorkflows.value.filter((item) => ['running', 'paused', 'waiting_for_secret'].includes(item.status)).length);
const queuedCount = computed(() => activeWorkflows.value.filter((item) => item.status === 'queued').length);

function syncReferenceHotwordProfileSelection(forceConfigured = false): void {
  const profiles = referenceHotwordProfiles.value;
  if (!profiles.length) {
    referenceHotwordProfileName.value = '';
    return;
  }
  const hasCurrent = profiles.some((profile) => profile.name === referenceHotwordProfileName.value);
  if (forceConfigured || !hasCurrent) {
    referenceHotwordProfileName.value = preferredReferenceHotwordProfileName(
      profiles,
      appStore.hotwordSettings.profile_name,
      selectedProfile.value,
    );
  }
}

async function reloadCatalogs(): Promise<void> {
  try {
    const value = await api.loadWorkflowCatalogs();
    catalogs.value = value;
    if (!selectedProfileName.value || !value.summary_profiles.some((profile) => profile.name === selectedProfileName.value)) {
      selectedProfileName.value = value.summary_profiles[0]?.name || '';
    }
    if (!selectedTemplateName.value || !value.summary_templates.some((template) => template.name === selectedTemplateName.value)) {
      selectedTemplateName.value = value.summary_templates[0]?.name || '';
    }
    syncReferenceHotwordProfileSelection();
  } catch (reason) {
    error.value = String(reason);
  }
}

watch(
  () => appStore.initialized,
  (initialized) => {
    if (!initialized) return;
    if (!outputDir.value) outputDir.value = appStore.appInfo?.outputs_dir || 'outputs';
    void reloadCatalogs();
    if (!selectedProfileName.value) selectedProfileName.value = availableProfiles.value[0]?.name || '';
    if (!selectedTemplateName.value) selectedTemplateName.value = availableTemplates.value[0]?.name || '';
    syncReferenceHotwordProfileSelection();
  },
  { immediate: true },
);

watch(
  () => appStore.hotwordSettings.profile_name,
  () => {
    syncReferenceHotwordProfileSelection(true);
  },
);

watch(
  () => appStore.summaryProfiles.profiles,
  () => {
    if (appStore.initialized) void reloadCatalogs();
  },
);

function cancelActiveReferenceHotwordRequest(): void {
  if (!referenceHotwordsBusy.value || referenceHotwordCancelRequested.value) return;
  referenceHotwordCancelRequested.value = true;
  const request = activeReferenceHotwordRequest.value;
  if (!request) return;
  void api.cancelReferenceHotwords(request.requestId).catch(() => undefined);
}

function cancelReferenceHotwordExtraction(): void {
  if (!referenceHotwordsBusy.value) return;
  referenceHotwordError.value = '';
  referenceHotwordNotice.value = '已请求取消提取，已完成的热词会保留。';
  cancelActiveReferenceHotwordRequest();
}

async function extractReferenceHotwords(): Promise<void> {
  const paths = [...hotwordSourcePaths.value];
  const profile = selectedReferenceHotwordProfile.value;
  if (!paths.length) {
    referenceHotwordError.value = '请先选择用于提取热词的文本文件。';
    return;
  }
  if (!profile) {
    referenceHotwordError.value = '请先在设置中添加可用的模型 Profile 并配置 API Key。';
    return;
  }
  if (profile.auth_mode !== 'bearer') {
    referenceHotwordError.value = `所选热词提取 Profile（${profile.name}）未配置 API Key，请到设置中填写并保存。`;
    return;
  }
  if (referenceHotwordsBusy.value || submitting.value) return;

  referenceHotwordError.value = '';
  referenceHotwordNotice.value = '';
  referenceHotwordFailures.value = [];
  referenceHotwordCancelRequested.value = false;
  referenceHotwordsBusy.value = true;
  let addedCount = 0;
  let rejectedCount = 0;
  try {
    const batch = await runReferenceHotwordBatch({
      paths,
      profileId: profile.id,
      profileVersion: profile.version,
      profileModel: profile.model,
      profileBaseUrl: profile.base_url,
      createRequestId: () => crypto.randomUUID(),
      extract: api.extractReferenceHotwords,
      shouldContinue: () => !viewUnmounted && !referenceHotwordCancelRequested.value
        && selectedReferenceHotwordProfile.value?.name === profile.name
        && selectedReferenceHotwordProfile.value?.id === profile.id
        && selectedReferenceHotwordProfile.value?.version === profile.version,
      onStart: (request, index, total) => {
        activeReferenceHotwordRequest.value = request;
        referenceHotwordProgress.value = { index: index + 1, total, path: request.referencePath };
      },
      onFinish: (request) => {
        if (isSameReferenceHotwordRequest(request, activeReferenceHotwordRequest.value)) activeReferenceHotwordRequest.value = null;
      },
      onSuccess: (result) => {
        const merged = mergeReferenceHotwords(hotwordsText.value, result.terms);
        hotwordsText.value = merged.text;
        addedCount += merged.added_count;
        rejectedCount += result.rejected_count + result.terms.length - merged.added_count;
      },
    });
    if (viewUnmounted) return;
    referenceHotwordFailures.value = batch.failures;
    const status = batch.cancelled ? '已取消批量提取' : '批量提取结束';
    referenceHotwordNotice.value = `${status}：成功 ${batch.completed} 个文件，失败 ${batch.failures.length} 个；新增 ${addedCount} 项，过滤无效或重复结果 ${rejectedCount} 项。`;
  } catch (reason) {
    if (!viewUnmounted) referenceHotwordError.value = formatReferenceHotwordError(reason);
  } finally {
    activeReferenceHotwordRequest.value = null;
    referenceHotwordProgress.value = null;
    referenceHotwordsBusy.value = false;
    referenceHotwordCancelRequested.value = false;
  }
}

onBeforeUnmount(() => {
  viewUnmounted = true;
  cancelActiveReferenceHotwordRequest();
});

async function chooseAudio(): Promise<void> {
  const selected = await api.selectAudioFile();
  if (selected) {
    baseName.value = nextBaseNameForAudioSelection(baseName.value, sourcePath.value, selected);
    sourcePath.value = selected;
  }
}

async function chooseOutputDir(): Promise<void> {
  const selected = await api.selectOutputDir();
  if (selected) outputDir.value = selected;
}

async function chooseReferenceMarkdown(): Promise<void> {
  const selected = await api.selectReferenceMarkdownFiles();
  if (!selected.length) return;
  const paths = [...new Set([...referenceMarkdownPaths.value, ...selected])];
  if (paths.length !== referenceMarkdownPaths.value.length) referenceMarkdownPaths.value = paths;
  if (!hotwordSourcePaths.value.length) addHotwordSources(selected.slice(0, 1));
}

function removeReferenceMarkdown(path: string): void {
  referenceMarkdownPaths.value = referenceMarkdownPaths.value.filter((item) => item !== path);
}

function addHotwordSources(paths: string[]): void {
  if (referenceHotwordsBusy.value) return;
  hotwordSourcePaths.value = [...new Set([...hotwordSourcePaths.value, ...paths])];
}

function addSelectedHotwordReference(): void {
  if (hotwordReferenceToAdd.value) addHotwordSources([hotwordReferenceToAdd.value]);
  hotwordReferenceToAdd.value = '';
}

function removeHotwordSource(path: string): void {
  if (referenceHotwordsBusy.value) return;
  hotwordSourcePaths.value = hotwordSourcePaths.value.filter((item) => item !== path);
}

async function chooseHotwordSources(): Promise<void> {
  const selected = await api.selectHotwordSourceFiles();
  if (selected.length) addHotwordSources(selected);
}

function buildDraft(): WorkflowDraft {
  const profile = selectedProfile.value;
  const template = selectedTemplate.value;
  if (!profile) throw new Error('请先在设置中创建一个总结模型 Profile。');
  if (!template) throw new Error('请先在设置中创建一个总结模板。');
  if (appStore.initialized && !pyannoteReady.value) throw new Error('未检测到 Pyannote 模型，请先在设置中配置模型路径。');
  if (appStore.initialized && (!qwenReady.value || !qwenRuntimeReady.value)) throw new Error('Qwen3-ASR 模型或 Python inference runtime 不可用，请检查依赖和模型路径。');
  return buildWorkflowDraft({
    baseName: baseName.value,
    sourcePath: sourcePath.value,
    pipelineProfile: pipelineProfile.value,
    devicePolicy: devicePolicy.value,
    recordingBackground: recordingBackground.value,
    hotwordsText: hotwordsText.value,
    defaultHotwords: includeDefaultHotwords.value ? defaultHotwords.value : [],
    extraInstruction: extraInstruction.value,
    profile,
    template,
    referenceMarkdownPaths: referenceMarkdownPaths.value,
    outputDir: outputDir.value,
  });
}

async function submit(): Promise<void> {
  error.value = '';
  if (referenceHotwordsBusy.value) {
    error.value = '请等待热词提取结束后再提交。';
    return;
  }
  if (!sourcePath.value.trim()) {
    error.value = '请选择音频文件。';
    return;
  }
  if (!selectedProfile.value || !privacyConfirmed.value) {
    error.value = '请确认转录文本和参考速记（如已选择）将发送到所选总结服务后再启动。';
    return;
  }
  submitting.value = true;
  try {
    await workflowStore.submit(buildDraft());
  } catch (reason) {
    error.value = String(reason);
  } finally {
    submitting.value = false;
  }
}

function canPause(snapshot: WorkflowSnapshot): boolean {
  return taskControlActions(snapshot.status).includes('pause');
}

function canResume(snapshot: WorkflowSnapshot): boolean {
  return taskControlActions(snapshot.status).includes('resume');
}

function canCancel(snapshot: WorkflowSnapshot): boolean {
  return taskControlActions(snapshot.status).includes('cancel');
}

async function control(action: 'pause' | 'resume' | 'cancel'): Promise<void> {
  const snapshot = selectedWorkflow.value;
  if (!snapshot) return;
  try {
    await workflowStore.control(snapshot.workflow_id, snapshot.attempt.attempt_id, action);
    delete controlErrors.value[snapshot.workflow_id];
  } catch (reason) {
    controlErrors.value[snapshot.workflow_id] = String(reason);
  }
}

async function retry(): Promise<void> {
  const snapshot = selectedWorkflow.value;
  if (!snapshot) return;
  try {
    await workflowStore.retry(
      snapshot.workflow_id,
      snapshot.attempt.attempt_id,
      snapshot.sequence,
      snapshot.recovery.recommended_retry_stage === 'summarizing' ? 'summarizing' : 'auto',
    );
    delete controlErrors.value[snapshot.workflow_id];
  } catch (reason) {
    error.value = String(reason);
  }
}

async function refresh(): Promise<void> {
  if (refreshing.value) return;
  refreshing.value = true;
  try {
    if (!workflowStore.isReady) {
      await workflowStore.retryStartup();
    } else {
      await workflowStore.refresh();
    }
  } catch (reason) {
    error.value = String(reason);
  } finally {
    refreshing.value = false;
  }
}

async function retryRuntimeStartup(): Promise<void> {
  error.value = '';
  try {
    await workflowStore.retryStartup();
  } catch (reason) {
    error.value = String(reason);
  }
}

function latestTranscript(snapshot: WorkflowSnapshot) {
  return snapshot.artifacts
    .filter((artifact) => ['transcript_markdown', 'transcript_json'].includes(artifact.kind) && !artifact.stale)
    .sort((left, right) => right.revision - left.revision || right.created_at.localeCompare(left.created_at))[0] ?? null;
}

function canResummarize(snapshot: WorkflowSnapshot): boolean {
  return ['completed', 'completed_with_warnings'].includes(snapshot.status) && Boolean(latestTranscript(snapshot));
}

function selectTask(workflowId: string): void {
  workflowStore.select(workflowStore.selectedWorkflowId === workflowId ? null : workflowId);
}

function showMoreRecent(): void {
  recentVisibleCount.value += 12;
}

function openResummary(snapshot: WorkflowSnapshot): void {
  const summary = snapshot.spec.summary as Record<string, any>;
  const profile = availableProfiles.value.find((item) => item.id === summary.profile_id && item.version === summary.profile_version)
    ?? availableProfiles.value[0];
  const template = availableTemplates.value.find((item) => item.id === summary.template?.id && item.version === summary.template?.version)
    ?? availableTemplates.value[0];
  resummaryProfileName.value = profile?.name ?? '';
  resummaryTemplateName.value = template?.name ?? '';
  resummaryPrivacyConfirmed.value = false;
  toggleResummary(taskCenterState, snapshot.workflow_id, true);
  error.value = '';
}

function closeResummary(): void {
  if (resummarizing.value) return;
  if (selectedWorkflow.value) toggleResummary(taskCenterState, selectedWorkflow.value.workflow_id, false);
}

async function resummarize(): Promise<void> {
  const snapshot = selectedWorkflow.value;
  const transcript = snapshot ? latestTranscript(snapshot) : null;
  if (!snapshot || !transcript || !resummaryProfile.value || !resummaryTemplate.value) return;
  if (!resummaryPrivacyConfirmed.value) {
    error.value = '请确认转录文本将发送到所选总结服务后再开始再总结。';
    return;
  }
  resummarizing.value = true;
  error.value = '';
  try {
    await workflowStore.resummarize({
      source_workflow_id: snapshot.workflow_id,
      expected_attempt_id: snapshot.attempt.attempt_id,
      expected_sequence: snapshot.sequence,
      input_artifact_id: transcript.artifact_id,
      summary: {
        profile_id: resummaryProfile.value.id,
        profile_version: resummaryProfile.value.version,
        template: { id: resummaryTemplate.value.id, version: resummaryTemplate.value.version },
      },
    });
    toggleResummary(taskCenterState, snapshot.workflow_id, false);
  } catch (reason) {
    error.value = String(reason);
  } finally {
    resummarizing.value = false;
  }
}

async function clearWorkflow(snapshot: WorkflowSnapshot): Promise<void> {
  if (!['completed', 'completed_with_warnings', 'failed', 'cancelled', 'interrupted'].includes(snapshot.status)) return;
  if (!window.confirm(`清除“${snapshot.spec.display_name}”的任务记录？\n\n已生成的转录、总结和其他输出文件会保留。`)) return;
  clearingWorkflowId.value = snapshot.workflow_id;
  try {
    await workflowStore.clear(snapshot.workflow_id);
  } catch (reason) {
    error.value = String(reason);
  } finally {
    clearingWorkflowId.value = null;
  }
}

async function editArtifact(artifactId: string): Promise<void> {
  const snapshot = selectedWorkflow.value;
  const artifact = snapshot?.artifacts.find((item) => item.artifact_id === artifactId);
  if (!artifact || !['transcript_markdown', 'final_summary_markdown'].includes(artifact.kind)) return;
  artifactError.value = '';
  try {
    const file = await api.readTextFile(artifact.path);
    editingArtifactId.value = artifact.artifact_id;
    artifactText.value = file.content;
  } catch (reason) {
    artifactError.value = String(reason);
  }
}

async function saveArtifactRevision(): Promise<void> {
  const snapshot = selectedWorkflow.value;
  const artifact = snapshot?.artifacts.find((item) => item.artifact_id === editingArtifactId.value);
  if (!snapshot || !artifact) return;
  artifactSaving.value = true;
  artifactError.value = '';
  try {
    const stagedPath = artifactStagingPath(artifact.path, snapshot.workflow_id);
    await api.saveTextFile(stagedPath, artifactText.value);
    const descriptor = await describeUtf8Content(artifactText.value);
    await workflowStore.registerRevision({
      workflow_id: snapshot.workflow_id,
      expected_attempt_id: snapshot.attempt.attempt_id,
      expected_sequence: snapshot.sequence,
      source_artifact_id: artifact.artifact_id,
      kind: artifact.kind as 'transcript_markdown' | 'final_summary_markdown',
      staged_path: stagedPath,
      size_bytes: descriptor.size_bytes,
      sha256: descriptor.sha256,
    });
    editingArtifactId.value = null;
    artifactText.value = '';
  } catch (reason) {
    artifactError.value = String(reason);
  } finally {
    artifactSaving.value = false;
  }
}

function statusLabel(snapshot: WorkflowSnapshot): string {
  if (snapshot.status === 'completed') return '已完成';
  if (snapshot.status === 'completed_with_warnings') return '已完成（有警告）';
  if (snapshot.status === 'failed') return '失败';
  if (snapshot.status === 'interrupted') return '已中断';
  if (snapshot.status === 'waiting_for_secret') return '等待凭据';
  if (snapshot.stage === 'transcribing') return '转录中';
  if (snapshot.stage === 'summarizing') return '总结中';
  if (snapshot.stage === 'writing_final') return '写入文件';
  return snapshot.status === 'queued' ? '排队中' : '准备中';
}

function visibleArtifacts(snapshot: WorkflowSnapshot) {
  return snapshot.artifacts.filter((artifact) => ['transcript_markdown', 'final_summary_markdown'].includes(artifact.kind));
}

function ratio(value: number | null | undefined): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? Math.max(0, Math.min(1, value)) : null;
}

function percent(value: number | null | undefined): string {
  const normalized = ratio(value);
  return normalized === null ? '等待进度数据' : `${Math.round(normalized * 100)}%`;
}

function formatDuration(value: number | null | undefined): string {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return '—';
  const totalSeconds = Math.floor(value / 1000);
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  return hours > 0
    ? `${String(hours).padStart(2, '0')}:${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`
    : `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;
}

function progressSummary(snapshot: WorkflowSnapshot): string {
  if (snapshot.status === 'queued') {
    const position = snapshot.progress.queue_position;
    return typeof position === 'number' ? `排队第 ${position + 1} 位` : '等待调度';
  }
  const chunks = chunkProgressLabel(snapshot.progress);
  return chunks ? `${statusLabel(snapshot)} · ${chunks}` : statusLabel(snapshot);
}

function updatedAt(snapshot: WorkflowSnapshot): string {
  const date = new Date(snapshot.timestamps.updated_at);
  return Number.isNaN(date.getTime()) ? snapshot.timestamps.updated_at : date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' });
}

function phaseLabel(value: string | null | undefined): string {
  const labels: Record<string, string> = {
    starting_transcription: '启动转录',
    cpu_waiting: '等待本地 CPU 通道',
    gpu_waiting: '等待本地 GPU 通道',
    audio_normalizing: '解码与标准化音频',
    dependency_importing: '加载运行依赖',
    diarization_loading: '加载 Pyannote 说话人模型',
    diarizing: '分析说话人时间轴',
    segmenting: '生成安全转录分块',
    model_loading: '加载 ASR 模型权重',
    processor_loading: '加载音频处理器',
    model_moving_to_device: '迁移模型到推理设备',
    feature_extracting: '提取音频特征',
    generating: '语音识别与说话人分析',
    formatting_transcript: '整理转录结果',
    transcribing: '按分块执行语音识别',
    releasing_model: '释放上一阶段模型资源',
    cloud_asr_request: '调用云端语音识别',
    legacy_transcription: '兼容转录流程',
  };
  return value ? labels[value] || value : '等待阶段信息';
}
</script>

<template>
  <section class="view-grid workflow-grid">
    <div class="panel form-panel">
      <header class="panel-header">
        <div>
          <h1>一键工作流</h1>
          <small class="field-hint">热词提取实验版</small>
          <p>上传录音 → {{ pipelineLabel }} 转录 → 选择模板总结 → 输出 Markdown。</p>
        </div>
        <button class="primary" type="button" :disabled="submitting || referenceHotwordsBusy || !workflowStore.isReady || !privacyConfirmed" @click="submit">
          <Play :size="17" />
          {{ submitting ? '提交中' : '开始一键处理' }}
        </button>
      </header>

      <div v-if="error" class="workflow-error">{{ error }}</div>
      <div v-if="workflowStore.startupError || (workflowStore.runtimeStatus && ['unavailable', 'error'].includes(workflowStore.runtimeStatus.state))" class="workflow-error">
        <div>Runtime 不可用：{{ workflowStore.runtimeStatus?.detail || workflowStore.startupError || '请查看 AppData/ASR Local/logs 中的诊断日志' }}</div>
        <div class="workflow-actions">
          <button type="button" :disabled="workflowStore.initializing" @click="retryRuntimeStartup">
            {{ workflowStore.initializing ? '重试中…' : '重试启动转录服务' }}
          </button>
          <button class="ghost" type="button" @click="appStore.setActiveView('settings')">前往设置检测 Runtime</button>
        </div>
      </div>

      <label>
        <span>音频文件</span>
        <div class="input-action">
          <input v-model="sourcePath" type="text" placeholder="选择或粘贴音频路径" />
          <button type="button" title="选择音频" @click="chooseAudio"><FolderOpen :size="17" /></button>
        </div>
      </label>

      <div class="two-col">
        <label>
          <span>输出目录</span>
          <div class="input-action">
            <input v-model="outputDir" type="text" />
            <button type="button" title="选择目录" @click="chooseOutputDir"><FolderOpen :size="17" /></button>
          </div>
        </label>
        <label>
          <span>输出文件名</span>
          <input v-model="baseName" type="text" />
        </label>
      </div>

      <div class="two-col">
        <label>
          <span>转录链路</span>
          <select v-model="pipelineProfile">
            <option value="pyannote_qwen3_asr">Pyannote + Qwen3-ASR（推荐）</option>
          </select>
          <small class="field-hint">先执行 Pyannote 说话人分析，再按安全分块使用 Qwen3-ASR 转录。</small>
        </label>
        <label>
          <span>推理设备</span>
          <select v-model="devicePolicy">
            <option value="auto">自动判断 CPU / GPU</option>
            <option value="cpu">强制 CPU</option>
            <option value="cuda">强制 CUDA（不可用时失败）</option>
          </select>
        </label>
        <label>
          <span>总结模型 Profile</span>
          <select v-model="selectedProfileName">
            <option value="">未选择</option>
            <option v-for="profile in availableProfiles" :key="profile.id" :value="profile.name">
              {{ profile.name }} · {{ profile.model }}
            </option>
          </select>
        </label>
      </div>

      <p class="field-hint">本地链路统一混音为单声道后执行 Pyannote 说话人分析。</p>

      <div v-if="selectedProfile" class="privacy-confirmation">
        <strong>云端总结授权</strong>
        <p>{{ providerAuthorizationText }}</p>
        <label class="checkbox-row">
          <input v-model="privacyConfirmed" type="checkbox" />
          <span>我确认已了解上述 provider、模型和文本出站范围，并授权本次任务使用。</span>
        </label>
      </div>

      <label>
        <span>总结模板</span>
        <select v-model="selectedTemplateName">
          <option value="">未选择</option>
          <option v-for="template in availableTemplates" :key="template.id" :value="template.name">
            {{ template.name }}
          </option>
        </select>
      </label>

      <div class="field-group reference-documents">
        <span>参考速记（可选）</span>
        <div v-for="path in referenceMarkdownPaths" :key="path" class="input-action">
          <input :value="path" :title="path" aria-label="参考速记文件" type="text" readonly />
          <button type="button" :aria-label="`移除参考速记 ${path}`" title="移除此参考速记" @click="removeReferenceMarkdown(path)"><Trash2 :size="17" /></button>
        </div>
        <button type="button" class="reference-add-button" @click="chooseReferenceMarkdown"><FolderOpen :size="17" /> 添加参考速记</button>
        <small class="field-hint">可选择多篇 Markdown 速记用于总结；总内容需符合总结模型的上下文限制。提交时会冻结内容，源文件之后的修改不会影响本次任务。</small>
      </div>

      <label>
        <span>录音背景</span>
        <textarea v-model="recordingBackground" rows="3" placeholder="例如：研发周会，参与人包括产品和工程团队。" />
      </label>

      <div class="two-col">
        <div class="field-group">
          <label>
            <span>热词（每行一个）</span>
            <textarea v-model="hotwordsText" rows="4" placeholder="Qwen\nASR Local" />
            <small class="field-hint">
              当次 {{ manualHotwordCount }} 项<template v-if="includeDefaultHotwords && defaultHotwords.length">，合并常驻后共 {{ effectiveHotwordCount }} 项</template>（已去重）
            </small>
          </label>
          <label v-if="defaultHotwords.length" class="checkbox-row">
            <input v-model="includeDefaultHotwords" type="checkbox" />
            <span>包含设置中的全局常驻热词（{{ defaultHotwords.length }} 项）</span>
          </label>
          <div class="privacy-confirmation">
            <label>
              <span>热词提取文本（已选 {{ hotwordSourcePaths.length }} 个）</span>
              <select v-model="hotwordReferenceToAdd" aria-label="从参考速记添加热词提取文件" :disabled="referenceHotwordsBusy || !availableHotwordReferences.length" @change="addSelectedHotwordReference">
                <option value="">从参考速记中添加</option>
                <option v-for="path in availableHotwordReferences" :key="path" :value="path">{{ path }}</option>
              </select>
            </label>
            <div class="hotword-source-actions">
              <button type="button" :disabled="referenceHotwordsBusy || !availableHotwordReferences.length" @click="addHotwordSources(availableHotwordReferences)">添加全部参考速记</button>
              <button type="button" :disabled="referenceHotwordsBusy" @click="chooseHotwordSources"><FolderOpen :size="17" /> 批量选择文本文件</button>
            </div>
            <div v-if="hotwordSourcePaths.length" class="hotword-source-list" aria-label="已选热词提取文件">
              <div v-for="path in hotwordSourcePaths" :key="path" class="input-action">
                <input :value="path" :title="path" aria-label="热词提取文件" type="text" readonly />
                <button type="button" :disabled="referenceHotwordsBusy" :aria-label="`移除热词提取文件 ${path}`" title="移除此文件" @click="removeHotwordSource(path)"><Trash2 :size="17" /></button>
              </div>
            </div>
            <small v-if="hotwordSourcePaths.length > 4" class="field-hint">向下滚动列表可查看其余文件。</small>
            <small class="field-hint">可从参考速记添加或批量选择 Markdown / TXT 文件。文件会依次提取，长文本会分段发送并合并热词，可能需要更长时间和产生更多用量。</small>
            <label v-if="referenceHotwordProfiles.length > 1">
              <span>热词提取 Profile</span>
              <select v-model="referenceHotwordProfileName" :disabled="referenceHotwordsBusy">
                <option value="">未选择</option>
                <option v-for="profile in referenceHotwordProfiles" :key="profile.name" :value="profile.name">
                  {{ profile.name }} · {{ profile.model }}
                </option>
              </select>
            </label>
            <strong v-else-if="selectedReferenceHotwordProfile">热词提取 Profile：{{ selectedReferenceHotwordProfile.name }}（{{ selectedReferenceHotwordProfile.model }}）</strong>
            <p>{{ referenceHotwordAuthorizationText }}</p>
            <button
              type="button"
              :disabled="!hotwordSourcePaths.length || !selectedReferenceHotwordProfile || selectedReferenceHotwordProfile.auth_mode !== 'bearer' || referenceHotwordsBusy || submitting"
              @click="extractReferenceHotwords"
            >
              {{ referenceHotwordProgress ? `正在提取 ${referenceHotwordProgress.index}/${referenceHotwordProgress.total}…` : '发送文本并提取热词' }}
            </button>
            <small v-if="referenceHotwordProgress" class="field-hint" role="status" :title="referenceHotwordProgress.path">当前文件：{{ referenceHotwordProgress.path }}</small>
            <button
              v-if="referenceHotwordsBusy"
              type="button"
              :disabled="referenceHotwordCancelRequested"
              @click="cancelReferenceHotwordExtraction"
            >
              {{ referenceHotwordCancelRequested ? '正在取消…' : '取消提取' }}
            </button>
            <div v-if="referenceHotwordError" class="workflow-error">{{ referenceHotwordError }}</div>
            <div v-if="referenceHotwordFailures.length" class="workflow-error hotword-failures" role="alert">
              <strong>以下文件提取失败：</strong>
              <div v-for="failure in referenceHotwordFailures" :key="failure.path">{{ failure.path }}：{{ failure.message }}</div>
            </div>
            <small v-if="referenceHotwordNotice" class="field-hint">{{ referenceHotwordNotice }}</small>
          </div>
        </div>
        <label class="transcription-instruction">
          <span>额外转录指令</span>
          <textarea v-model="extraInstruction" rows="4" placeholder="保留专有名词，不要编造内容。" />
        </label>
      </div>
    </div>

    <aside class="side-stack">
      <div class="panel task-center">
        <header class="task-center-header">
          <div>
            <h2>任务中心</h2>
            <small>最多并行 {{ workflowStore.capabilities?.max_inflight_workflows ?? '—' }} 个任务</small>
          </div>
          <button class="ghost icon-button" type="button" title="刷新任务" :disabled="refreshing || (!workflowStore.isReady && workflowStore.initializing)" @click="refresh">
            <RefreshCw :size="16" :class="{ spinning: refreshing }" />
          </button>
        </header>

        <div class="task-summary">
          <span><i class="status-dot running" />运行中 <strong>{{ runningCount }}</strong></span>
          <span><i class="status-dot queued" />排队中 <strong>{{ queuedCount }}</strong></span>
        </div>

        <ol class="task-list">
          <li
            v-for="snapshot in activeWorkflows"
            :key="snapshot.workflow_id"
            class="task-item"
            :class="{ selected: selectedWorkflow?.workflow_id === snapshot.workflow_id }"
          >
            <button class="task-row" type="button" @click="selectTask(snapshot.workflow_id)">
              <span class="task-identity">
                <strong>{{ snapshot.spec.display_name }}</strong>
                <small>{{ progressSummary(snapshot) }} · {{ updatedAt(snapshot) }}</small>
              </span>
              <span class="task-row-progress">
                <span>{{ percent(snapshot.progress.overall_ratio) }}</span>
                <ChevronDown v-if="selectedWorkflow?.workflow_id === snapshot.workflow_id" :size="16" />
                <ChevronRight v-else :size="16" />
              </span>
            </button>
            <div class="progress-track compact"><span :style="{ width: `${(ratio(snapshot.progress.overall_ratio) ?? 0) * 100}%` }" /></div>

            <div v-if="selectedWorkflow?.workflow_id === snapshot.workflow_id" class="task-expanded">
              <div class="progress-hero">
                <strong>{{ percent(snapshot.progress.overall_ratio) }}</strong>
                <div class="progress-track"><span :style="{ width: `${(ratio(snapshot.progress.overall_ratio) ?? 0) * 100}%` }" /></div>
              </div>
              <dl class="progress-details">
                <div><dt>当前阶段</dt><dd>{{ statusLabel(snapshot) }} · {{ percent(snapshot.progress.stage_ratio) }}</dd></div>
                <div v-if="snapshot.status === 'queued'"><dt>队列位置</dt><dd>{{ progressSummary(snapshot) }}</dd></div>
                <div v-if="chunkProgressLabel(snapshot.progress)"><dt>ASR 分块</dt><dd>{{ chunkProgressLabel(snapshot.progress) }}</dd></div>
                <div><dt>音频进度</dt><dd>{{ formatDuration(snapshot.progress.processed_ms) }} / {{ formatDuration(snapshot.progress.total_ms) }}</dd></div>
                <div><dt>当前步骤</dt><dd>{{ snapshot.progress.detail || '等待工作进程上报详细信息' }}</dd></div>
                <div v-if="snapshot.progress.phase"><dt>运行子阶段</dt><dd>{{ phaseLabel(snapshot.progress.phase) }}</dd></div>
                <div v-if="snapshot.progress.heartbeat_at"><dt>最后心跳</dt><dd><Clock3 :size="14" />{{ updatedAt({ ...snapshot, timestamps: { ...snapshot.timestamps, updated_at: snapshot.progress.heartbeat_at } }) }}</dd></div>
                <div><dt>更新时间</dt><dd><Clock3 :size="14" />{{ updatedAt(snapshot) }}</dd></div>
              </dl>
              <p v-if="snapshot.last_error" class="workflow-error">{{ snapshot.last_error.message }}</p>
              <p v-if="controlErrors[snapshot.workflow_id]" class="workflow-error">{{ controlErrors[snapshot.workflow_id] }}</p>
              <div class="workflow-actions">
                <button v-if="canPause(snapshot)" type="button" :disabled="Boolean(snapshot.control.pending_action)" @click="control('pause')"><Pause :size="15" />{{ snapshot.control.pending_action === 'pause' ? '暂停中' : '暂停' }}</button>
                <button v-if="canResume(snapshot)" type="button" :disabled="Boolean(snapshot.control.pending_action)" @click="control('resume')"><Play :size="15" />继续</button>
                <button v-if="canCancel(snapshot)" class="danger" type="button" :disabled="Boolean(snapshot.control.pending_action)" @click="control('cancel')"><Square :size="15" />{{ snapshot.control.pending_action === 'cancel' ? '取消中' : '取消' }}</button>
              </div>
            </div>
          </li>
          <li v-if="activeWorkflows.length === 0" class="empty-state">
            {{ !workflowStore.isReady && workflowStore.initializing ? '正在启动转录服务并加载任务记录…' : !workflowStore.isReady ? '转录服务未就绪，暂无法加载或提交任务。' : '当前没有运行或排队任务。' }}
          </li>
        </ol>

        <section v-if="recentWorkflows.length" class="recent-task-section">
          <button class="section-toggle" type="button" @click="recentExpanded = !recentExpanded">
            <span>最近任务 <strong>{{ recentWorkflows.length }}</strong></span>
            <ChevronDown v-if="recentExpanded" :size="16" />
            <ChevronRight v-else :size="16" />
          </button>
           <ol v-if="recentExpanded" class="task-list recent">
              <li v-for="snapshot in visibleRecentWorkflows" :key="snapshot.workflow_id" class="task-item terminal" :class="{ selected: selectedWorkflow?.workflow_id === snapshot.workflow_id }">
                <div class="task-row-shell">
                  <button class="task-row" type="button" @click="selectTask(snapshot.workflow_id)">
                   <span class="task-identity"><strong>{{ snapshot.spec.display_name }}</strong><small>{{ updatedAt(snapshot) }}</small></span>
                   <span class="task-row-progress">
                     <span class="status-badge" :data-status="snapshot.status">{{ statusLabel(snapshot) }}</span>
                     <ChevronDown v-if="selectedWorkflow?.workflow_id === snapshot.workflow_id" :size="16" />
                     <ChevronRight v-else :size="16" />
                   </span>
                 </button>
                </div>
                 <div v-if="selectedWorkflow?.workflow_id === snapshot.workflow_id" class="task-expanded terminal-detail">
                  <div class="terminal-actions">
                  <button v-if="['failed', 'completed', 'completed_with_warnings', 'interrupted'].includes(snapshot.status)" type="button" @click="retry"><RotateCcw :size="15" />重试</button>
                  <button v-if="canResummarize(snapshot)" type="button" @click="openResummary(snapshot)"><RotateCcw :size="15" />再总结</button>
                  <button class="clear-task" type="button" :disabled="clearingWorkflowId === snapshot.workflow_id" @click="clearWorkflow(snapshot)"><Trash2 :size="15" />{{ clearingWorkflowId === snapshot.workflow_id ? '清除中' : '清除记录' }}</button>
                </div>
                 <div v-if="taskCenterState.resummaryWorkflowId === snapshot.workflow_id" class="resummary-panel">
                  <strong>使用已有 transcript 再总结</strong>
                  <label>
                    <span>总结模型 Profile</span>
                    <select v-model="resummaryProfileName">
                      <option value="">未选择</option>
                      <option v-for="profile in availableProfiles" :key="profile.id" :value="profile.name">{{ profile.name }} · {{ profile.model }}</option>
                    </select>
                  </label>
                  <label>
                    <span>总结模板</span>
                    <select v-model="resummaryTemplateName">
                      <option value="">未选择</option>
                      <option v-for="template in availableTemplates" :key="template.id" :value="template.name">{{ template.name }}</option>
                    </select>
                  </label>
                  <div v-if="resummaryProfile" class="privacy-confirmation">
                    <strong>云端总结授权</strong>
                    <p>{{ resummaryProviderAuthorizationText }}</p>
                    <label class="checkbox-row">
                      <input v-model="resummaryPrivacyConfirmed" type="checkbox" />
                      <span>我确认已了解上述 provider、模型和文本出站范围，并授权本次再总结。</span>
                    </label>
                  </div>
                  <p class="field-hint">将复用本任务最新的 transcript，不会重新执行语音识别。</p>
                  <div class="workflow-actions">
                    <button type="button" :disabled="resummarizing || !resummaryProfile || !resummaryTemplate || !resummaryPrivacyConfirmed" @click="resummarize">{{ resummarizing ? '生成中' : '开始再总结' }}</button>
                    <button class="ghost" type="button" :disabled="resummarizing" @click="closeResummary">取消</button>
                  </div>
                </div>
                 <button class="diagnostics-toggle" type="button" @click="toggleDiagnostics(taskCenterState, snapshot.workflow_id)">
                   <span>产物与诊断信息</span><ChevronDown v-if="taskCenterState.diagnosticsWorkflowId === snapshot.workflow_id" :size="15" /><ChevronRight v-else :size="15" />
                 </button>
                 <div v-if="taskCenterState.diagnosticsWorkflowId === snapshot.workflow_id" class="diagnostics-content">
                  <div v-if="visibleArtifacts(snapshot).length" class="artifact-list">
                    <div v-for="artifact in visibleArtifacts(snapshot)" :key="artifact.artifact_id">
                      <strong>{{ artifact.kind }}</strong><span>{{ artifact.path }}{{ artifact.stale ? ' · 已过期' : '' }}</span><button type="button" @click="editArtifact(artifact.artifact_id)">编辑</button>
                    </div>
                  </div>
                  <ol v-if="snapshot.timeline?.length" class="workflow-timeline">
                    <li v-for="entry in snapshot.timeline.slice(-8).reverse()" :key="`${entry.sequence}-${entry.type}`"><strong>#{{ entry.sequence }} · {{ entry.type }}</strong><span>{{ entry.stage || '—' }} · {{ entry.occurred_at }}</span></li>
                  </ol>
                </div>
                <div v-if="editingArtifactId" class="artifact-editor">
                  <textarea v-model="artifactText" rows="10" />
                  <p v-if="artifactError" class="workflow-error">{{ artifactError }}</p>
                  <div class="workflow-actions"><button type="button" :disabled="artifactSaving" @click="saveArtifactRevision">{{ artifactSaving ? '保存中' : '保存为新版本' }}</button><button class="ghost" type="button" @click="editingArtifactId = null">取消</button></div>
                </div>
              </div>
              </li>
            </ol>
            <button v-if="recentExpanded && visibleRecentWorkflows.length < recentWorkflows.length" class="ghost recent-more" type="button" @click="showMoreRecent">
              显示更多（再加载 12 条）
            </button>
        </section>
      </div>
    </aside>
  </section>
</template>
