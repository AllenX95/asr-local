import { defaultKeymap, history, historyKeymap } from '@codemirror/commands';
import { markdown } from '@codemirror/lang-markdown';
import { defaultHighlightStyle, syntaxHighlighting } from '@codemirror/language';
import { highlightSelectionMatches, searchKeymap } from '@codemirror/search';
import { EditorState, type Extension } from '@codemirror/state';
import { keymap } from '@codemirror/view';

export type DocumentKey = string | number | undefined;

export function createMarkdownEditorState(
  doc: string,
  extraExtensions: Extension[] = []
): EditorState {
  return EditorState.create({
    doc,
    extensions: [
      history(),
      markdown(),
      syntaxHighlighting(defaultHighlightStyle),
      highlightSelectionMatches(),
      keymap.of([...defaultKeymap, ...historyKeymap, ...searchKeymap]),
      ...extraExtensions
    ]
  });
}

export interface EditorSyncAction {
  kind: 'noop' | 'reset_state' | 'replace_doc';
}

export function resolveEditorSyncAction(params: {
  previousDocumentKey: DocumentKey;
  nextDocumentKey: DocumentKey;
  nextValue: string;
  lastEmittedValue: string | null;
  currentDoc: () => string;
}): EditorSyncAction {
  if (params.nextDocumentKey !== params.previousDocumentKey) {
    return { kind: 'reset_state' };
  }
  if (params.lastEmittedValue !== null && params.nextValue === params.lastEmittedValue) {
    return { kind: 'noop' };
  }
  if (params.nextValue === params.currentDoc()) {
    return { kind: 'noop' };
  }
  return { kind: 'replace_doc' };
}

export interface PreviewTimerApi {
  setTimeout: (callback: () => void, delayMs: number) => ReturnType<typeof globalThis.setTimeout>;
  clearTimeout: (timer: ReturnType<typeof globalThis.setTimeout>) => void;
}

export interface MarkdownPreviewScheduler {
  schedule: (content: string, documentKey: DocumentKey) => void;
  reset: (content: string, documentKey: DocumentKey) => void;
  cancel: () => void;
}

export function defaultPreviewDelayMs(content: string): number {
  return content.length > 2 * 1024 * 1024 ? 900 : 220;
}

export function createMarkdownPreviewScheduler(options: {
  initialDocumentKey: DocumentKey;
  onRender: (content: string) => void;
  delayForContent?: (content: string) => number;
  timers?: PreviewTimerApi;
}): MarkdownPreviewScheduler {
  const timers: PreviewTimerApi = options.timers ?? {
    setTimeout: (callback, delayMs) => globalThis.setTimeout(callback, delayMs),
    clearTimeout: (timer) => globalThis.clearTimeout(timer)
  };
  const delayForContent = options.delayForContent ?? defaultPreviewDelayMs;

  let activeDocumentKey: DocumentKey = options.initialDocumentKey;
  let pendingTimer: ReturnType<typeof globalThis.setTimeout> | undefined;
  let pendingToken = 0;

  function cancel(): void {
    pendingToken += 1;
    if (pendingTimer !== undefined) {
      timers.clearTimeout(pendingTimer);
      pendingTimer = undefined;
    }
  }

  function reset(content: string, documentKey: DocumentKey): void {
    activeDocumentKey = documentKey;
    cancel();
    options.onRender(content);
  }

  function schedule(content: string, documentKey: DocumentKey): void {
    if (documentKey !== activeDocumentKey) {
      reset(content, documentKey);
      return;
    }
    cancel();
    const token = pendingToken;
    const expectedKey = documentKey;
    pendingTimer = timers.setTimeout(() => {
      pendingTimer = undefined;
      if (token !== pendingToken || expectedKey !== activeDocumentKey) {
        return;
      }
      options.onRender(content);
    }, delayForContent(content));
  }

  return { schedule, reset, cancel };
}
