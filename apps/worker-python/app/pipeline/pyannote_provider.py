"""Pyannote speaker-turn provider for the shared local pipeline."""

from __future__ import annotations

from contextlib import nullcontext
import logging
import math
from typing import Any

import numpy as np

from app.pipeline.interfaces import ProgressCallback
from app.pipeline.segment_types import DiarizationTurn


LOGGER = logging.getLogger("asr_local.worker.pyannote")


def _should_use_bf16_for_pyannote(
    *,
    device: Any,
    torch_module: Any,
    model_manager: Any,
) -> bool:
    if getattr(device, "type", "") != "cuda":
        return False
    explicit_dtype = getattr(model_manager, "_dtype", None)
    if explicit_dtype in {"float16", "float32"}:
        return False
    cuda = getattr(torch_module, "cuda", None)
    bf16_check = getattr(cuda, "is_bf16_supported", None)
    if not callable(bf16_check):
        return False
    try:
        return bool(bf16_check())
    except Exception:
        return False


def _build_single_pass_get_embeddings(
    pipeline: Any,
    *,
    torch_module: Any,
    model_manager: Any,
):
    """Build a chunk-level single-pass replacement for ``pipeline.get_embeddings``.

    Stock Pyannote 4.x duplicates each audio chunk across every local speaker
    slot (including empty slots) and runs the full WeSpeaker ResNet backbone
    3-4x on the exact same waveform.  When the embedding model exposes
    ``forward_frames`` and ``forward_embedding``, we compute shared frame
    features once per active chunk and pool per speaker, producing identical
    embeddings (and using BF16 autocast on BF16-capable CUDA GPUs).
    """

    orig_get_embeddings = getattr(pipeline, "get_embeddings", None)
    emb_wrapper = getattr(pipeline, "_embedding", None)
    audio_io = getattr(pipeline, "_audio", None)
    emb_model = getattr(emb_wrapper, "model_", None)
    if (
        not callable(orig_get_embeddings)
        or emb_wrapper is None
        or audio_io is None
        or emb_model is None
        or not callable(getattr(emb_model, "forward_frames", None))
        or not callable(getattr(emb_model, "forward_embedding", None))
        or not callable(getattr(audio_io, "crop", None))
        or not callable(getattr(torch_module, "inference_mode", None))
        or not callable(getattr(torch_module, "stack", None))
        or not callable(getattr(torch_module, "from_numpy", None))
    ):
        return None

    device = getattr(emb_wrapper, "device", None)
    emb_dim = getattr(emb_wrapper, "dimension", None)
    min_num_samples = getattr(emb_wrapper, "min_num_samples", None)
    sample_rate = getattr(emb_wrapper, "sample_rate", None)
    if device is None or emb_dim is None or min_num_samples is None or sample_rate is None:
        return None

    use_bf16 = _should_use_bf16_for_pyannote(
        device=device,
        torch_module=torch_module,
        model_manager=model_manager,
    )
    amp_module = getattr(torch_module, "amp", None)
    autocast_fn = getattr(amp_module, "autocast", None)
    bfloat16_dtype = getattr(torch_module, "bfloat16", None)
    if use_bf16 and (not callable(autocast_fn) or bfloat16_dtype is None):
        use_bf16 = False

    def single_pass_get_embeddings(
        file: Any,
        binary_segmentations: Any,
        exclude_overlap: bool = False,
        hook: Any = None,
    ) -> np.ndarray:
        if getattr(pipeline, "training", False):
            return orig_get_embeddings(
                file,
                binary_segmentations,
                exclude_overlap=exclude_overlap,
                hook=hook,
            )

        duration = binary_segmentations.sliding_window.duration
        num_chunks, num_frames, num_speakers = binary_segmentations.data.shape

        if exclude_overlap:
            num_samples = duration * sample_rate
            min_num_frames = math.ceil(num_frames * min_num_samples / num_samples)
            clean_frames = 1.0 * (
                np.sum(binary_segmentations.data, axis=2, keepdims=True) < 2
            )
            clean_data = binary_segmentations.data * clean_frames
        else:
            min_num_frames = -1
            clean_data = binary_segmentations.data

        out_embeddings = np.full(
            (num_chunks, num_speakers, int(emb_dim)),
            np.nan,
            dtype=np.float32,
        )

        active_chunks: list[tuple[int, Any, Any]] = []
        for chunk_idx, (chunk, masks) in enumerate(binary_segmentations):
            clean_masks = clean_data[chunk_idx]
            masks_f32 = np.nan_to_num(masks, nan=0.0).astype(np.float32, copy=False)
            clean_f32 = np.nan_to_num(clean_masks, nan=0.0).astype(np.float32, copy=False)
            used = np.empty((num_speakers, num_frames), dtype=np.float32)
            any_active = False
            for speaker_idx in range(num_speakers):
                clean_mask = clean_f32[:, speaker_idx]
                raw_mask = masks_f32[:, speaker_idx]
                chosen = clean_mask if np.sum(clean_mask) > min_num_frames else raw_mask
                used[speaker_idx] = chosen
                if np.sum(chosen) > 0:
                    any_active = True
            if not any_active:
                continue
            waveform, _ = audio_io.crop(file, chunk, mode="pad")
            active_chunks.append((chunk_idx, waveform, torch_module.from_numpy(used)))

        batch_size = max(1, int(getattr(pipeline, "embedding_batch_size", 32)))
        batch_count = math.ceil(len(active_chunks) / batch_size) if active_chunks else 0
        if hook is not None:
            hook("embeddings", None, total=batch_count, completed=0)

        amp_ctx = (
            autocast_fn("cuda", dtype=bfloat16_dtype)
            if use_bf16
            else nullcontext()
        )
        non_blocking = getattr(device, "type", "") == "cuda"
        with torch_module.inference_mode(), amp_ctx:
            for batch_num, start in enumerate(range(0, len(active_chunks), batch_size), start=1):
                batch = active_chunks[start : start + batch_size]
                chunk_indices = [item[0] for item in batch]
                waveform_batch = torch_module.stack([item[1] for item in batch], dim=0).to(
                    device, non_blocking=non_blocking
                )
                mask_batch = torch_module.stack([item[2] for item in batch], dim=0).to(
                    device, non_blocking=non_blocking
                )
                frame_features = emb_model.forward_frames(waveform_batch)
                for speaker_idx in range(num_speakers):
                    speaker_weights = mask_batch[:, speaker_idx, :]
                    speaker_embeddings = emb_model.forward_embedding(
                        frame_features,
                        weights=speaker_weights,
                    )
                    out_embeddings[chunk_indices, speaker_idx, :] = (
                        speaker_embeddings.float().cpu().numpy()
                    )
                if hook is not None:
                    hook("embeddings", None, total=batch_count, completed=batch_num)

        if hook is not None:
            hook("embeddings", out_embeddings)
        return out_embeddings

    return single_pass_get_embeddings, use_bf16, device


class PyannoteDiarizationProvider:
    def __init__(self, *, model_manager: Any, execution_gate=None) -> None:
        self.model_manager = model_manager
        self.execution_gate = execution_gate
        self._pipeline = None

    def diarize(
        self,
        *,
        audio: Any,
        sample_rate: int,
        uri: str,
        total_ms: int,
        progress: ProgressCallback | None = None,
    ) -> list[DiarizationTurn]:
        if progress:
            progress({"phase": "diarization_loading", "detail": "正在加载 Pyannote 说话人模型"})
        # Loading, device movement performed by the manager, and inference
        # must not overlap the shared Qwen CUDA call.  The gate is intentionally
        # released before returning to the caller; no Future is awaited here.
        with self._gate_context():
            self._pipeline = self.model_manager.get_pyannote_pipeline()
            if progress:
                progress({"phase": "diarizing", "detail": "正在分析说话人时间轴"})
            waveform = self.model_manager.torch.from_numpy(audio).unsqueeze(0)
            payload = {"waveform": waveform, "sample_rate": sample_rate, "uri": uri}
            orig_get_embeddings = getattr(self._pipeline, "get_embeddings", None)
            patched = _build_single_pass_get_embeddings(
                self._pipeline,
                torch_module=self.model_manager.torch,
                model_manager=self.model_manager,
            )
            if patched is not None:
                fast_get_embeddings, use_bf16, emb_device = patched
                LOGGER.info(
                    "pyannote single-pass embedding enabled | device=%s | bf16=%s | batch_size=%s",
                    emb_device,
                    use_bf16,
                    getattr(self._pipeline, "embedding_batch_size", 32),
                )
                self._pipeline.get_embeddings = fast_get_embeddings
            try:
                diarization = self._pipeline(payload)
            finally:
                if patched is not None:
                    self._pipeline.get_embeddings = orig_get_embeddings
            annotation = getattr(diarization, "exclusive_speaker_diarization", None)
            if annotation is None:
                annotation = getattr(diarization, "speaker_diarization", diarization)

            turns: list[DiarizationTurn] = []
            for turn, _, speaker in annotation.itertracks(yield_label=True):
                start_ms = max(0, int(round(float(turn.start) * 1000)))
                end_ms = min(total_ms, int(round(float(turn.end) * 1000)))
                if end_ms > start_ms:
                    turns.append(DiarizationTurn(str(speaker), start_ms, end_ms))

        if not turns:
            LOGGER.warning("pyannote returned no speaker turns | uri=%s", uri)
            return [DiarizationTurn("Speaker 1", 0, total_ms)] if total_ms > 0 else []
        return turns

    def close(self) -> None:
        close = getattr(self.model_manager, "close_pyannote_pipeline", None)
        if callable(close):
            # ModelManager already owns the same gate when it was constructed
            # by ChunkedLocalTranscriber. Avoid requiring custom test gates to
            # be re-entrant while still covering managers without an internal
            # gate here.
            if getattr(self.model_manager, "execution_gate", None) is self.execution_gate:
                close()
            else:
                with self._gate_context():
                    close()
        self._pipeline = None

    def _gate_context(self):
        return self.execution_gate if self.execution_gate is not None else nullcontext()
