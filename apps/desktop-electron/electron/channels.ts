export const DESKTOP_INVOKE_CHANNEL = 'asr-local:desktop:invoke'
export const WORKFLOW_EVENT_CHANNEL = 'asr-local:workflow:event'
export const RUNTIME_STATUS_EVENT_CHANNEL = 'asr-local:runtime:status'

export const ALLOWED_COMMANDS = new Set([
  'get_app_info', 'select_audio_file', 'select_markdown_file', 'select_output_dir',
  'read_text_file', 'save_text_file', 'open_path', 'workflow_v2_capabilities',
  'load_models_config', 'save_model_paths', 'load_asr_profiles', 'save_asr_profile',
  'delete_asr_profile', 'load_summary_profiles', 'save_summary_profile',
  'delete_summary_profile', 'load_summary_templates', 'save_summary_template',
  'delete_summary_template', 'list_history_items',
  'load_hotword_settings', 'save_hotword_settings',
  'worker_health_check',
  'extract_reference_hotwords', 'cancel_reference_hotwords',
  'workflow_v2_catalogs', 'workflow_v2_prompt_preview', 'workflow_v2_submit',
  'workflow_v2_resummarize', 'workflow_v2_list', 'workflow_v2_get', 'workflow_v2_clear', 'workflow_v2_control',
  'workflow_v2_retry', 'workflow_v2_register_revision', 'workflow_v2_shutdown',
])
