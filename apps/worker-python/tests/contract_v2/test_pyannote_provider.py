from __future__ import annotations

import unittest
from types import SimpleNamespace

from app.pipeline.pyannote_provider import PyannoteDiarizationProvider


class _Annotation:
    def __init__(self, tracks):
        self.tracks = tracks

    def itertracks(self, yield_label=True):
        del yield_label
        return iter(self.tracks)


class _Pipeline:
    def __init__(self, result):
        self.result = result

    def __call__(self, payload):
        self.payload = payload
        return self.result


class _Manager:
    def __init__(self, result):
        self.torch = SimpleNamespace(from_numpy=lambda value: SimpleNamespace(unsqueeze=lambda axis: value))
        self.pipeline = _Pipeline(result)
        self.closed = 0

    def get_pyannote_pipeline(self):
        return self.pipeline

    def close_pyannote_pipeline(self):
        self.closed += 1


class PyannoteProviderTests(unittest.TestCase):
    def test_prefers_exclusive_speaker_annotation(self):
        exclusive = _Annotation([(SimpleNamespace(start=0.2, end=1.4), None, "SPEAKER_A")])
        fallback = _Annotation([(SimpleNamespace(start=2.0, end=3.0), None, "SPEAKER_B")])
        manager = _Manager(SimpleNamespace(exclusive_speaker_diarization=exclusive, speaker_diarization=fallback))
        provider = PyannoteDiarizationProvider(model_manager=manager)
        turns = provider.diarize(audio=object(), sample_rate=16_000, uri="x.wav", total_ms=5_000)
        self.assertEqual([(item.speaker, item.start_ms, item.end_ms) for item in turns], [("SPEAKER_A", 200, 1400)])
        provider.close()
        self.assertEqual(manager.closed, 1)

    def test_empty_annotation_falls_back_to_one_speaker(self):
        manager = _Manager(SimpleNamespace(speaker_diarization=_Annotation([])))
        turns = PyannoteDiarizationProvider(model_manager=manager).diarize(
            audio=object(), sample_rate=16_000, uri="x.wav", total_ms=5_000
        )
        self.assertEqual([(item.speaker, item.start_ms, item.end_ms) for item in turns], [("Speaker 1", 0, 5000)])

    def test_single_pass_embedding_computes_frames_once_skips_silent_and_restores(self):
        import numpy as np
        import torch

        class _SlidingWindow:
            duration = 10.0

        class _BinarySegs:
            def __init__(self, data: np.ndarray) -> None:
                self.data = data
                self.sliding_window = _SlidingWindow()

            def __iter__(self):
                for idx in range(self.data.shape[0]):
                    yield (idx, self.data[idx])

        class _FakeWeSpeaker:
            def __init__(self) -> None:
                self.frame_calls = 0
                self.frame_batch_sizes: list[int] = []

            def forward_frames(self, waveforms: torch.Tensor) -> torch.Tensor:
                self.frame_calls += 1
                self.frame_batch_sizes.append(int(waveforms.shape[0]))
                # Simple deterministic frame features derived from waveform
                return waveforms.mean(dim=-1, keepdim=True).expand(-1, 4, 5).clone()

            def forward_embedding(self, frames: torch.Tensor, weights: torch.Tensor) -> torch.Tensor:
                w_sum = weights.sum(dim=-1, keepdim=True)
                out = torch.full((frames.shape[0], 4), float("nan"), dtype=torch.float32)
                active = (w_sum.squeeze(-1) > 0)
                if active.any():
                    out[active] = frames[active].mean(dim=-1) * w_sum[active]
                return out

        emb_model = _FakeWeSpeaker()
        # 3 chunks, 5 frames, 3 speakers:
        # chunk 0: speaker 0 active, speaker 2 active
        # chunk 1: completely silent (all zero -> skipped!)
        # chunk 2: speaker 1 active
        seg_data = np.zeros((3, 5, 3), dtype=np.float32)
        seg_data[0, :, 0] = 1.0
        seg_data[0, :2, 2] = 1.0
        seg_data[2, :3, 1] = 1.0
        bin_segs = _BinarySegs(seg_data)

        class _AudioIO:
            def crop(self, _file, chunk_idx, mode="pad"):
                del mode
                return torch.full((1, 160), float(chunk_idx + 1), dtype=torch.float32), 16_000

        captured: dict[str, object] = {}

        class _RichPipeline:
            def __init__(self) -> None:
                self.training = False
                self.embedding_batch_size = 32
                self._audio = _AudioIO()
                self._embedding = SimpleNamespace(
                    model_=emb_model,
                    device=torch.device("cpu"),
                    dimension=4,
                    min_num_samples=16,
                    sample_rate=16_000,
                )

            def get_embeddings(self, file, binary_segmentations, exclude_overlap=False, hook=None):
                raise AssertionError("stock get_embeddings should have been bypassed by single-pass")

            def __call__(self, payload):
                captured["embeddings"] = self.get_embeddings(payload, bin_segs, exclude_overlap=True)
                return SimpleNamespace(
                    exclusive_speaker_diarization=_Annotation(
                        [(SimpleNamespace(start=0.0, end=1.0), None, "SPEAKER_0")]
                    )
                )

        pipeline = _RichPipeline()
        orig_method = pipeline.get_embeddings

        class _TorchManager:
            def __init__(self) -> None:
                self.torch = torch
                self._dtype = "float32"

            def get_pyannote_pipeline(self):
                return pipeline

            def close_pyannote_pipeline(self):
                pass

        turns = PyannoteDiarizationProvider(model_manager=_TorchManager()).diarize(
            audio=np.zeros(16_000, dtype=np.float32),
            sample_rate=16_000,
            uri="test.wav",
            total_ms=1_000,
        )
        self.assertEqual(len(turns), 1)
        # Original get_embeddings must be restored cleanly after diarize().
        self.assertEqual(pipeline.get_embeddings, orig_method)
        # Only 1 forward_frames call covering the 2 active chunks (chunk 1 skipped!).
        self.assertEqual(emb_model.frame_calls, 1)
        self.assertEqual(emb_model.frame_batch_sizes, [2])
        embs = captured["embeddings"]
        self.assertEqual(embs.shape, (3, 3, 4))
        self.assertTrue(np.all(np.isnan(embs[1])))
        self.assertTrue(np.all(np.isnan(embs[0, 1])))
        self.assertFalse(np.any(np.isnan(embs[0, 0])))
        self.assertFalse(np.any(np.isnan(embs[2, 1])))

    def test_single_pass_restores_get_embeddings_on_error(self):
        import numpy as np
        import torch

        class _FailingRichPipeline:
            def __init__(self) -> None:
                self.training = False
                self.embedding_batch_size = 32
                self._audio = SimpleNamespace(crop=lambda *a, **k: (torch.zeros(1, 16), 16_000))
                self._embedding = SimpleNamespace(
                    model_=SimpleNamespace(forward_frames=lambda x: x, forward_embedding=lambda f, weights=None: f),
                    device=torch.device("cpu"),
                    dimension=4,
                    min_num_samples=16,
                    sample_rate=16_000,
                )

            def get_embeddings(self, *args, **kwargs):
                return None

            def __call__(self, _payload):
                raise RuntimeError("boom")

        pipeline = _FailingRichPipeline()
        orig = pipeline.get_embeddings
        manager = SimpleNamespace(torch=torch, _dtype="float32", get_pyannote_pipeline=lambda: pipeline)
        with self.assertRaisesRegex(RuntimeError, "boom"):
            PyannoteDiarizationProvider(model_manager=manager).diarize(
                audio=np.zeros(160, dtype=np.float32),
                sample_rate=16_000,
                uri="boom.wav",
                total_ms=10,
            )
        self.assertEqual(pipeline.get_embeddings, orig)


if __name__ == "__main__":
    unittest.main()
