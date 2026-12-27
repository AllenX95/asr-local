<script setup lang="ts">
import { EditorView, lineNumbers } from '@codemirror/view';
import { onBeforeUnmount, onMounted, ref, watch } from 'vue';
import {
  createMarkdownEditorState,
  resolveEditorSyncAction,
  type DocumentKey
} from './markdownEditorState';

const props = defineProps<{
  modelValue: string;
  documentKey?: DocumentKey;
  largeMode?: boolean;
}>();

const emit = defineEmits<{
  'update:modelValue': [value: string];
}>();

const host = ref<HTMLDivElement | null>(null);
let view: EditorView | null = null;
let activeDocumentKey: DocumentKey = props.documentKey;
let lastEmittedValue: string | null = props.modelValue;

function buildEditorState(doc: string) {
  return createMarkdownEditorState(doc, [
    lineNumbers(),
    EditorView.lineWrapping,
    EditorView.updateListener.of((update) => {
      if (update.docChanged) {
        const nextValue = update.state.doc.toString();
        lastEmittedValue = nextValue;
        emit('update:modelValue', nextValue);
      }
    })
  ]);
}

onMounted(() => {
  if (!host.value) {
    return;
  }

  activeDocumentKey = props.documentKey;
  lastEmittedValue = props.modelValue;
  view = new EditorView({
    parent: host.value,
    state: buildEditorState(props.modelValue)
  });
});

watch(
  [() => props.documentKey, () => props.modelValue],
  ([nextDocumentKey, nextValue]) => {
    if (!view) {
      activeDocumentKey = nextDocumentKey;
      lastEmittedValue = nextValue;
      return;
    }

    const action = resolveEditorSyncAction({
      previousDocumentKey: activeDocumentKey,
      nextDocumentKey,
      nextValue,
      lastEmittedValue,
      currentDoc: () => view!.state.doc.toString()
    });

    if (action.kind === 'reset_state') {
      activeDocumentKey = nextDocumentKey;
      lastEmittedValue = nextValue;
      view.setState(buildEditorState(nextValue));
      return;
    }

    if (action.kind === 'noop') {
      lastEmittedValue = nextValue;
      return;
    }

    lastEmittedValue = nextValue;
    view.dispatch({
      changes: {
        from: 0,
        to: view.state.doc.length,
        insert: nextValue
      }
    });
  }
);

onBeforeUnmount(() => {
  view?.destroy();
  view = null;
});
</script>

<template>
  <div ref="host" class="markdown-editor" :class="{ large: largeMode }" />
</template>
