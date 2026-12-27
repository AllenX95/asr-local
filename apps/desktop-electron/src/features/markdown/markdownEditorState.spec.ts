import { redo, undo, undoDepth } from '@codemirror/commands';
import { EditorState, type Transaction } from '@codemirror/state';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useAppStore } from '../../stores/appStore';
import {
  createMarkdownEditorState,
  createMarkdownPreviewScheduler,
  resolveEditorSyncAction,
  type DocumentKey
} from './markdownEditorState';

/**
 * Lightweight CodeMirror state driver mirroring MarkdownEditor.vue's exact
 * `view.setState(...)` / `view.dispatch(...)` lifecycle so Ctrl+Z / Ctrl+Y
 * history isolation across files can be exercised without a browser DOM.
 */
class EditorHarness {
  state: EditorState;
  activeDocumentKey: DocumentKey;
  lastEmittedValue: string | null;
  stateResetCount = 0;

  constructor(initialValue: string, initialDocumentKey: DocumentKey) {
    this.activeDocumentKey = initialDocumentKey;
    this.lastEmittedValue = initialValue;
    this.state = createMarkdownEditorState(initialValue);
  }

  get doc(): string {
    return this.state.doc.toString();
  }

  typeAtEnd(text: string): string {
    const tr = this.state.update({
      changes: { from: this.state.doc.length, insert: text }
    });
    this.state = tr.state;
    this.lastEmittedValue = this.doc;
    return this.doc;
  }

  undo(): boolean {
    let applied = false;
    const target = {
      state: this.state,
      dispatch: (tr: Transaction) => {
        this.state = tr.state;
        this.lastEmittedValue = this.doc;
        applied = true;
      }
    };
    undo(target);
    return applied;
  }

  redo(): boolean {
    let applied = false;
    const target = {
      state: this.state,
      dispatch: (tr: Transaction) => {
        this.state = tr.state;
        this.lastEmittedValue = this.doc;
        applied = true;
      }
    };
    redo(target);
    return applied;
  }

  syncProps(nextDocumentKey: DocumentKey, nextValue: string): 'noop' | 'reset_state' | 'replace_doc' {
    const action = resolveEditorSyncAction({
      previousDocumentKey: this.activeDocumentKey,
      nextDocumentKey,
      nextValue,
      lastEmittedValue: this.lastEmittedValue,
      currentDoc: () => this.doc
    });
    if (action.kind === 'reset_state') {
      this.activeDocumentKey = nextDocumentKey;
      this.lastEmittedValue = nextValue;
      this.state = createMarkdownEditorState(nextValue);
      this.stateResetCount += 1;
      return action.kind;
    }
    if (action.kind === 'replace_doc') {
      const tr = this.state.update({
        changes: { from: 0, to: this.state.doc.length, insert: nextValue }
      });
      this.state = tr.state;
    }
    this.lastEmittedValue = nextValue;
    return action.kind;
  }
}

describe('A12 Markdown editor document-scoped undo history & preview cancellation', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('prevents Ctrl+Z after switching from document A to B from restoring A or mutating A on save', async () => {
    const files = new Map<string, string>([
      ['E:/notes/a.md', 'Document A original'],
      ['E:/notes/b.md', 'Document B original']
    ]);
    vi.stubGlobal('window', {
      asrLocal: {
        invoke: vi.fn(async (command: string, args?: Record<string, unknown>) => {
          if (command === 'read_text_file') {
            const target = String(args?.path ?? '');
            const content = files.get(target) ?? '';
            return { path: target, content, size_bytes: content.length, modified_ms: 1 };
          }
          if (command === 'save_text_file') {
            const target = String(args?.path ?? '');
            const content = String(args?.content ?? '');
            files.set(target, content);
            return { path: target, size_bytes: content.length, modified_ms: 2 };
          }
          if (command === 'list_history_items') {
            return [];
          }
          return null;
        })
      }
    });

    const store = useAppStore();
    await store.loadMarkdownPath('E:/notes/a.md', true, 'summary');
    const editor = new EditorHarness(store.markdown.content, store.markdown.documentVersion);

    // Edit A (not saved)
    store.markdown.content = editor.typeAtEnd(' [edited A]');
    expect(editor.syncProps(store.markdown.documentVersion, store.markdown.content)).toBe('noop');
    expect(store.markdownDirty).toBe(true);
    expect(undoDepth(editor.state)).toBeGreaterThan(0);

    // Switch to B: documentVersion increments and resets CodeMirror undo history
    await store.loadMarkdownPath('E:/notes/b.md', true, 'summary');
    expect(editor.syncProps(store.markdown.documentVersion, store.markdown.content)).toBe('reset_state');
    expect(editor.stateResetCount).toBe(1);
    expect(undoDepth(editor.state)).toBe(0);

    // Pressing Ctrl+Z in B must NOT restore A's content
    expect(editor.undo()).toBe(false);
    expect(editor.doc).toBe('Document B original');
    store.markdown.content = editor.doc;

    // Saving B leaves A untouched and B without A's text
    await store.saveMarkdown();
    expect(files.get('E:/notes/b.md')).toBe('Document B original');
    expect(files.get('E:/notes/a.md')).toBe('Document A original');

    // Editing B still supports undo, redo, dirty detection, and managed revision path updates without resetting history
    store.markdown.content = editor.typeAtEnd(' + edit B');
    expect(editor.syncProps(store.markdown.documentVersion, store.markdown.content)).toBe('noop');
    expect(store.markdownDirty).toBe(true);

    // Simulate managed artifact "保存为新版本" updating path from v1 to v2 without opening another document
    store.setMarkdown('E:/notes/b--v2.md', store.markdown.content, true);
    expect(editor.syncProps(store.markdown.documentVersion, store.markdown.content)).toBe('noop');
    expect(editor.stateResetCount).toBe(1);
    expect(store.markdownDirty).toBe(false);

    // Undo and redo still work cleanly on B after saving
    expect(editor.undo()).toBe(true);
    expect(editor.doc).toBe('Document B original');
    expect(editor.redo()).toBe(true);
    expect(editor.doc).toBe('Document B original + edit B');
  });

  it('resets undo history even when switching to another file with identical content', async () => {
    const files = new Map<string, string>([
      ['E:/notes/a.md', 'Initial'],
      ['E:/notes/b.md', 'Initial edited']
    ]);
    vi.stubGlobal('window', {
      asrLocal: {
        invoke: vi.fn(async (command: string, args?: Record<string, unknown>) => {
          if (command === 'read_text_file') {
            const target = String(args?.path ?? '');
            const content = files.get(target) ?? '';
            return { path: target, content, size_bytes: content.length, modified_ms: 1 };
          }
          return null;
        })
      }
    });

    const store = useAppStore();
    await store.loadMarkdownPath('E:/notes/a.md', true, 'summary');
    const editor = new EditorHarness(store.markdown.content, store.markdown.documentVersion);

    // Edit A so its current text happens to equal B's exact content
    store.markdown.content = editor.typeAtEnd(' edited');
    expect(editor.doc).toBe('Initial edited');
    expect(undoDepth(editor.state)).toBeGreaterThan(0);

    // Switch to B whose content is identical to A's current buffer
    await store.loadMarkdownPath('E:/notes/b.md', true, 'summary');
    expect(store.markdown.content).toBe('Initial edited');
    expect(editor.syncProps(store.markdown.documentVersion, store.markdown.content)).toBe('reset_state');
    expect(undoDepth(editor.state)).toBe(0);
    expect(editor.undo()).toBe(false);
    expect(editor.doc).toBe('Initial edited');
  });

  it('cancels delayed preview from document A on switch or unmount so it never overwrites B', () => {
    vi.useFakeTimers();
    const rendered: string[] = [];
    const scheduler = createMarkdownPreviewScheduler({
      initialDocumentKey: 1,
      onRender: (content) => rendered.push(content)
    });

    // Typing in document A schedules a delayed preview
    scheduler.schedule('# Draft A', 1);
    expect(rendered).toEqual([]);

    // Switching to document B cancels A's timer and renders B immediately
    scheduler.reset('# Document B', 2);
    expect(rendered).toEqual(['# Document B']);

    vi.advanceTimersByTime(2_000);
    expect(rendered).toEqual(['# Document B']);

    // Typing in B then unmounting cancels pending timer
    scheduler.schedule('# Document B edited', 2);
    scheduler.cancel();
    vi.advanceTimersByTime(2_000);
    expect(rendered).toEqual(['# Document B']);
  });
});
