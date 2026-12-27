export type ViewKey = 'workflow' | 'transcript' | 'summary' | 'history' | 'settings';
export type PipelineProfile = 'pyannote_qwen3_asr' | 'cloud_asr';

export interface AsrCloudProfile {
  id?: string;
  version?: number;
  name: string;
  base_url: string;
  model: string;
  api_key: string;
}

export interface AsrProfilesState {
  profiles: AsrCloudProfile[];
  last_profile: string | null;
}

export interface SessionLogPaths {
  directory: string;
  desktop_log_path: string;
  worker_log_path: string;
  stdio_log_path: string;
}

export interface AppInfo {
  project_root: string;
  outputs_dir: string;
  legacy_desktop_dir: string;
  worker_dir: string;
  contract_version: string;
  runtime_status?: {
    state: 'starting' | 'ready' | 'unavailable' | 'stopping' | 'stopped' | 'error';
    occurred_at: string;
    detail?: string;
    pid?: number;
  } | null;
  logs: SessionLogPaths | null;
}

export interface TextFile {
  path: string;
  content: string;
  size_bytes: number;
  modified_ms: number;
}

export interface SavedFile {
  path: string;
  size_bytes: number;
  modified_ms: number;
}

export interface ModelsConfig {
  project_root: string;
  config_path: string;
  raw: {
    model_root: string;
    qwen3_asr_1_7b: LocalModelConfig;
    pyannote_speaker_diarization: LocalModelConfig;
  };
  qwen_path: string;
  pyannote_path: string;
  qwen_exists: boolean;
  pyannote_exists: boolean;
}

export interface LocalModelConfig {
  path: string;
  required: boolean;
  description: string;
}

export interface SummaryProfile {
  id?: string;
  version?: number;
  name: string;
  base_url: string;
  model: string;
  api_key: string;
  has_api_key?: boolean;
  max_input_tokens: number;
  max_output_tokens: number;
}

export interface SummaryProfilesState {
  profiles: SummaryProfile[];
  last_profile: string | null;
}

export interface SummaryTemplate {
  id?: string;
  version?: number;
  name: string;
  prompt: string;
}

export interface HotwordSettings {
  profile_name: string;
  default_hotwords: string[];
}

export interface WorkflowSummaryProfile {
  id: string;
  version: number;
  name: string;
  base_url: string;
  model: string;
  max_input_tokens: number;
  max_output_tokens: number;
  auth_mode: 'none' | 'bearer';
  provider_binding_sha256: string;
}

export interface WorkflowSummaryTemplate {
  id: string;
  version: number;
  name: string;
  prompt: string;
}

export interface ExtractReferenceHotwordsRequest {
  requestId: string;
  referencePath: string;
  profileId: string;
  profileVersion: number;
  profileModel?: string;
  profileBaseUrl?: string;
}

export interface ReferenceHotwordExtractionResult {
  terms: string[];
  model: string;
  prompt_version: string;
  reference_sha256: string;
  reference_name: string;
  usage: { prompt_tokens?: number; completion_tokens?: number; total_tokens?: number } | null;
  rejected_count: number;
  elapsed_ms: number;
}

export interface WorkflowCatalogs {
  summary_profiles: WorkflowSummaryProfile[];
  summary_templates: WorkflowSummaryTemplate[];
}

export interface HistoryItem {
  id: string;
  kind: string;
  title: string;
  path: string;
  companion_json_path: string | null;
  modified_ms: number;
  size_bytes: number;
}
