from __future__ import annotations

import unittest
from unittest.mock import patch

from app.models.manager import ModelManager
from app.runtime.gpu_lifecycle import gpu_snapshot, release_gpu_resources


class _FakeCuda:
    def __init__(self) -> None:
        self.cleaned = False
        self.synchronize_calls = 0
        self.empty_cache_calls = 0

    def is_available(self) -> bool:
        return True

    def memory_allocated(self) -> int:
        return 123

    def memory_reserved(self) -> int:
        return 456

    def mem_get_info(self):
        return (789, 1_000)

    def synchronize(self) -> None:
        self.cleaned = True
        self.synchronize_calls += 1

    def empty_cache(self) -> None:
        self.cleaned = True
        self.empty_cache_calls += 1


class _FakeTorch:
    def __init__(self) -> None:
        self.cuda = _FakeCuda()

    @staticmethod
    def device(name: str) -> str:
        return name


class _Closable:
    def __init__(self) -> None:
        self.closed = 0
        self.moved_to: list[str] = []

    def to(self, device: str) -> None:
        self.moved_to.append(device)

    def close(self) -> None:
        self.closed += 1


class _CountingGate:
    def __init__(self) -> None:
        self.enters = 0

    def __enter__(self):
        self.enters += 1
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False


class GpuLifecycleTests(unittest.TestCase):
    def test_snapshot_is_safe_and_reports_cuda(self) -> None:
        snapshot = gpu_snapshot(_FakeTorch())
        self.assertEqual(snapshot["memory_allocated"], 123)
        self.assertEqual(snapshot["memory_reserved"], 456)
        self.assertEqual(snapshot["free"], 789)

    def test_release_is_idempotent_at_helper_boundary(self) -> None:
        resource = _Closable()
        torch = _FakeTorch()
        result = release_gpu_resources(resource, torch_module=torch, label="test")
        self.assertEqual(resource.closed, 1)
        self.assertEqual(result["label"], "test")
        self.assertTrue(torch.cuda.cleaned)

    def test_empty_model_manager_close_skips_gc_and_cuda_cleanup(self) -> None:
        torch = _FakeTorch()
        gate = _CountingGate()
        manager = ModelManager(execution_gate=gate)
        manager._torch = torch

        with patch("app.runtime.gpu_lifecycle.gc.collect") as gc_collect:
            manager.close_qwen_model()
            manager.close_qwen_model()
            manager.close_pyannote_pipeline()
            manager.close_pyannote_pipeline()
            manager.close_local_models()
            manager.close_local_models()

        gc_collect.assert_not_called()
        self.assertEqual(torch.cuda.synchronize_calls, 0)
        self.assertEqual(torch.cuda.empty_cache_calls, 0)
        self.assertEqual(gate.enters, 0)

    def test_loaded_model_manager_releases_once_and_subsequent_close_is_noop(self) -> None:
        torch = _FakeTorch()
        gate = _CountingGate()
        qwen = _Closable()
        pyannote = _Closable()
        manager = ModelManager(execution_gate=gate)
        manager._torch = torch
        manager._qwen_model = qwen
        manager._pyannote_pipeline = pyannote

        with patch("app.runtime.gpu_lifecycle.gc.collect") as gc_collect:
            manager.close_local_models()
            self.assertEqual(qwen.closed, 1)
            self.assertEqual(pyannote.closed, 1)
            self.assertEqual(pyannote.moved_to, ["cpu"])
            self.assertEqual(gate.enters, 1)
            self.assertEqual(gc_collect.call_count, 2)
            self.assertEqual(torch.cuda.synchronize_calls, 2)
            self.assertEqual(torch.cuda.empty_cache_calls, 2)

            # Second close on now-empty references must be a complete no-op.
            manager.close_local_models()
            self.assertEqual(gate.enters, 1)
            self.assertEqual(gc_collect.call_count, 2)
            self.assertEqual(torch.cuda.synchronize_calls, 2)
            self.assertEqual(torch.cuda.empty_cache_calls, 2)


if __name__ == "__main__":
    unittest.main()
