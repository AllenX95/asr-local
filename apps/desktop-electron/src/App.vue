<script setup lang="ts">
import { computed, defineAsyncComponent, onMounted, watch } from 'vue';
import NavRail from './components/NavRail.vue';
import WorkflowView from './features/workflow/WorkflowView.vue';
import { useAppStore } from './stores/appStore';
import { useWorkflowStore } from './stores/workflowStore';
import { ElectronWorkflowRuntime } from './workflows/adapters/electronWorkflowRuntime';

const store = useAppStore();
const workflowStore = useWorkflowStore();
const MarkdownView = defineAsyncComponent(() => import('./features/markdown/MarkdownView.vue'));
const HistoryView = defineAsyncComponent(() => import('./features/history/HistoryView.vue'));
const SettingsView = defineAsyncComponent(() => import('./features/settings/SettingsView.vue'));

const currentView = computed(() => {
  switch (store.activeView) {
    case 'workflow':
      return WorkflowView;
    case 'transcript':
    case 'summary':
      return MarkdownView;
    case 'history':
      return HistoryView;
    case 'settings':
      return SettingsView;
    default:
      return WorkflowView;
  }
});

watch(
  () => store.appInfo?.runtime_status ?? null,
  (status) => {
    workflowStore.syncInitialRuntimeStatus(status);
  },
  { immediate: true }
);

watch(
  [
    () => workflowStore.isReady,
    () => workflowStore.initializing,
    () => workflowStore.runtimeStatus,
    () => workflowStore.startupError,
    () => workflowStore.capabilities
  ],
  ([isReady, initializing, runtimeStatus, startupError, capabilities]) => {
    if (capabilities) {
      store.syncRuntimeHealth(capabilities as unknown as Record<string, unknown>, '');
    } else if (startupError) {
      store.syncRuntimeHealth(null, startupError);
    }

    if (runtimeStatus?.state === 'error' || runtimeStatus?.state === 'unavailable' || startupError) {
      const title = runtimeStatus?.state === 'unavailable' ? '转录服务不可用' : '转录服务启动失败';
      const detail = runtimeStatus?.detail || startupError || '请查看诊断日志或前往“设置”重新检测 Runtime。';
      store.setError(title, detail);
      return;
    }

    if (!isReady && (initializing || runtimeStatus?.state === 'starting')) {
      store.setStatus('正在启动转录服务', runtimeStatus?.detail || '正在启动 Python Runtime 并核对任务目录权限…');
      return;
    }

    if (isReady && ['正在启动转录服务', '转录服务启动失败', '转录服务不可用', 'Workflow Runtime 启动失败'].includes(store.statusTitle)) {
      store.setStatus('准备就绪', '选择音频文件后开始本地工作流。');
    }
  },
  { immediate: true }
);

onMounted(() => {
  void workflowStore.configure(new ElectronWorkflowRuntime()).catch(() => {
    // Concrete failure state is surfaced via workflowStore.startupError and status bar.
  });
  void store.initialize();
});
</script>

<template>
  <div class="app-shell">
    <NavRail />
    <main class="main-surface">
      <MarkdownView
        v-if="store.activeView === 'transcript' || store.activeView === 'summary'"
        :mode="store.activeView"
      />
      <component v-else :is="currentView" />
    </main>
    <footer class="status-bar" :class="{ danger: Boolean(store.error) }">
      <strong>{{ store.statusTitle }}</strong>
      <span>{{ store.statusDetail }}</span>
    </footer>
  </div>
</template>
