from __future__ import annotations

from dataclasses import dataclass
import os
from typing import Any


class RuntimePlanError(RuntimeError):
    code = "RESOURCE_EXHAUSTED"


HIGH_VRAM_BATCH_THRESHOLD_MB = 11_500


@dataclass(frozen=True, slots=True)
class HardwareSnapshot:
    cpu_count: int
    cuda_available: bool
    cuda_name: str | None = None
    free_memory_mb: int | None = None
    free_vram_mb: int | None = None
    bf16_supported: bool = False
    total_vram_mb: int | None = None


@dataclass(frozen=True, slots=True)
class CudaBatchProfile:
    target_batch_size: int
    hard_batch_size: int
    candidate_window_size: int
    first_window_size: int
    max_total_audio_ms: int
    max_duration_times_count_ms: int


@dataclass(frozen=True, slots=True)
class RuntimePlan:
    resolved_device: str
    dtype: str
    workflow_capacity: int
    asr_inference_capacity: int
    model_replicas: int
    reason: str
    warnings: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "resolved_device": self.resolved_device,
            "dtype": self.dtype,
            "workflow_capacity": self.workflow_capacity,
            "asr_inference_capacity": self.asr_inference_capacity,
            "model_replicas": self.model_replicas,
            "reason": self.reason,
            "warnings": list(self.warnings),
        }


def profile_hardware(torch_module: Any | None = None) -> HardwareSnapshot:
    if torch_module is None:
        try:
            import torch as torch_module  # type: ignore[no-redef]
        except Exception:
            torch_module = None
    cuda_available = False
    cuda_name = None
    free_vram_mb = None
    total_vram_mb = None
    bf16_supported = False
    if torch_module is not None:
        cuda_available = bool(torch_module.cuda.is_available())
        if cuda_available:
            cuda_name = str(torch_module.cuda.get_device_name(0))
            bf16_supported = bool(getattr(torch_module.cuda, "is_bf16_supported", lambda: False)())
            try:
                free_bytes, total_bytes = torch_module.cuda.mem_get_info(0)
                free_vram_mb = int(free_bytes / (1024 * 1024))
                total_vram_mb = int(total_bytes / (1024 * 1024))
            except Exception:
                free_vram_mb = None
                total_vram_mb = None
    return HardwareSnapshot(
        cpu_count=max(1, os.cpu_count() or 1),
        cuda_available=cuda_available,
        cuda_name=cuda_name,
        free_vram_mb=free_vram_mb,
        bf16_supported=bf16_supported,
        total_vram_mb=total_vram_mb,
    )


def resolve_cuda_batch_profile(hardware: Any) -> CudaBatchProfile:
    """Resolve safe CUDA batching limits from total device VRAM.

    GPUs with >= 12 GB total VRAM (>= 11,500 MiB reported by CUDA) comfortably
    run Qwen3-ASR 1.7B at batch=8, window=32, and a 128s audio budget (~5.0 GiB
    peak allocated).  Smaller or unknown-VRAM GPUs stay on the conservative
    Phase 2 profile (batch=4, window=16, 120s budget).
    """

    cuda_available = bool(getattr(hardware, "cuda_available", False))
    total_vram_mb = getattr(hardware, "total_vram_mb", None)
    if cuda_available and isinstance(total_vram_mb, (int, float)) and total_vram_mb >= HIGH_VRAM_BATCH_THRESHOLD_MB:
        return CudaBatchProfile(
            target_batch_size=8,
            hard_batch_size=8,
            candidate_window_size=32,
            first_window_size=4,
            max_total_audio_ms=128_000,
            max_duration_times_count_ms=128_000,
        )
    return CudaBatchProfile(
        target_batch_size=4,
        hard_batch_size=8,
        candidate_window_size=16,
        first_window_size=4,
        max_total_audio_ms=120_000,
        max_duration_times_count_ms=120_000,
    )


def resolve_runtime_plan(
    device_policy: str,
    hardware: HardwareSnapshot,
    *,
    workflow_capacity: int = 3,
    estimated_model_memory_mb: int = 2048,
) -> RuntimePlan:
    if device_policy not in {"auto", "cpu", "cuda"}:
        raise RuntimePlanError(f"unsupported device policy: {device_policy}")
    if workflow_capacity < 1:
        raise RuntimePlanError("workflow capacity must be positive")
    if device_policy == "cuda" and not hardware.cuda_available:
        raise RuntimePlanError("CUDA was forced but no CUDA device is available")

    warnings: list[str] = []
    if device_policy == "cuda":
        device = "cuda:0"
        reason = "forced_cuda"
    elif device_policy == "cpu":
        device = "cpu"
        reason = "forced_cpu"
    elif hardware.cuda_available and (hardware.free_vram_mb is None or hardware.free_vram_mb >= estimated_model_memory_mb):
        device = "cuda:0"
        reason = "auto_cuda_headroom"
    else:
        device = "cpu"
        reason = "auto_cpu_fallback"
        if hardware.cuda_available:
            warnings.append("CUDA was available but did not meet the configured memory headroom.")

    if device.startswith("cuda"):
        dtype = "bfloat16" if hardware.bf16_supported else "float16"
    else:
        dtype = "float32"
    asr_capacity = 1
    return RuntimePlan(device, dtype, workflow_capacity, asr_capacity, 1, reason, tuple(warnings))
