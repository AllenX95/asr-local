from __future__ import annotations

from types import SimpleNamespace
import unittest

from app.workflow.runtime_plan import (
    HardwareSnapshot,
    RuntimePlanError,
    profile_hardware,
    resolve_cuda_batch_profile,
    resolve_runtime_plan,
)


class RuntimePlanTests(unittest.TestCase):
    def test_auto_uses_cpu_when_cuda_is_unavailable(self) -> None:
        plan = resolve_runtime_plan("auto", HardwareSnapshot(cpu_count=8, cuda_available=False))
        self.assertEqual(plan.resolved_device, "cpu")
        self.assertEqual(plan.dtype, "float32")
        self.assertEqual(plan.workflow_capacity, 3)

    def test_forced_cuda_does_not_silently_fallback(self) -> None:
        with self.assertRaises(RuntimePlanError):
            resolve_runtime_plan("cuda", HardwareSnapshot(cpu_count=8, cuda_available=False))

    def test_auto_warns_when_gpu_headroom_is_insufficient(self) -> None:
        plan = resolve_runtime_plan("auto", HardwareSnapshot(cpu_count=8, cuda_available=True, free_vram_mb=512), estimated_model_memory_mb=2048)
        self.assertEqual(plan.resolved_device, "cpu")
        self.assertTrue(plan.warnings)

    def test_cuda_dtype_uses_bfloat16_when_supported(self) -> None:
        plan = resolve_runtime_plan("auto", HardwareSnapshot(cpu_count=8, cuda_available=True, free_vram_mb=4096, bf16_supported=True))
        self.assertEqual(plan.resolved_device, "cuda:0")
        self.assertEqual(plan.dtype, "bfloat16")

    def test_cuda_batch_profile_scales_by_total_vram(self) -> None:
        high = resolve_cuda_batch_profile(
            HardwareSnapshot(cpu_count=8, cuda_available=True, free_vram_mb=14_000, total_vram_mb=16_310, bf16_supported=True)
        )
        self.assertEqual(high.target_batch_size, 8)
        self.assertEqual(high.hard_batch_size, 8)
        self.assertEqual(high.candidate_window_size, 32)
        self.assertEqual(high.first_window_size, 4)
        self.assertEqual(high.max_total_audio_ms, 128_000)
        self.assertEqual(high.max_duration_times_count_ms, 128_000)

        # 8 GB GPU and unknown-VRAM or CPU stay on conservative Phase 2 limits.
        for snapshot in (
            HardwareSnapshot(cpu_count=8, cuda_available=True, free_vram_mb=6_000, total_vram_mb=8_192),
            HardwareSnapshot(cpu_count=8, cuda_available=True, free_vram_mb=6_000, total_vram_mb=None),
            HardwareSnapshot(cpu_count=8, cuda_available=False, total_vram_mb=16_384),
        ):
            low = resolve_cuda_batch_profile(snapshot)
            self.assertEqual(low.target_batch_size, 4)
            self.assertEqual(low.candidate_window_size, 16)
            self.assertEqual(low.first_window_size, 4)
            self.assertEqual(low.max_total_audio_ms, 120_000)

    def test_profile_hardware_captures_total_and_free_vram_mb(self) -> None:
        fake_torch = SimpleNamespace(
            cuda=SimpleNamespace(
                is_available=lambda: True,
                get_device_name=lambda _idx: "Fake RTX 16GB",
                is_bf16_supported=lambda: True,
                mem_get_info=lambda _idx: (12 * 1024 * 1024 * 1024, 16 * 1024 * 1024 * 1024),
            )
        )
        hw = profile_hardware(fake_torch)
        self.assertEqual(hw.free_vram_mb, 12 * 1024)
        self.assertEqual(hw.total_vram_mb, 16 * 1024)
        self.assertTrue(hw.bf16_supported)


if __name__ == "__main__":
    unittest.main()
