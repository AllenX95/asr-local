from __future__ import annotations

from concurrent.futures import Future
import gc
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import weakref

import numpy as np

from app.pipeline.asr_batch import (
    NullTranscriptionError,
    is_cuda_oom_error,
    transcribe_with_isolation,
)
from app.pipeline.job_runner import (
    ASR_CUDA_CANDIDATE_WINDOW_SIZE,
    BatchAttemptCancelled,
    BatchOutcomeFatalError,
    transcribe_audio_batch,
    transcribe_segments,
)
from app.schemas import SpeakerSegment, TaskSpec
from app.pipeline.segment_types import BatchItemIdentity, Outcome, RuntimeKey
from app.runtime.gpu_batch_scheduler import (
    BatchCancelledError,
    BatchIdentityRoutingError,
    GpuBatchDispatcher,
    SchedulerClosedError,
)


class _FakeModel:
    def __init__(self, *, fail_index: int | None = None, fail_batch: bool = False) -> None:
        self.fail_index = fail_index
        self.fail_batch = fail_batch
        self.calls: list[tuple[int, ...]] = []

    def transcribe(self, *, audio, context, language, return_time_stamps):
        indexes = tuple(int(chunk[0][0]) for chunk in audio)
        self.calls.append(indexes)
        if self.fail_batch and len(indexes) > 1:
            raise RuntimeError("synthetic batch failure")
        if self.fail_index is not None and self.fail_index in indexes:
            raise RuntimeError(f"synthetic failure for {self.fail_index}")
        return [SimpleNamespace(text=f"segment-{index}", language="en") for index in indexes]


class AsrBatchContractTests(unittest.TestCase):
    def test_message_fallback_requires_cuda_and_out_of_memory(self) -> None:
        self.assertTrue(is_cuda_oom_error(RuntimeError("CUDA out of memory")))
        self.assertTrue(is_cuda_oom_error(RuntimeError("CUDA error: out of memory")))
        self.assertFalse(is_cuda_oom_error(RuntimeError("out of memory")))
        self.assertFalse(is_cuda_oom_error(RuntimeError("CUDA kernel failure")))

    def test_result_count_is_strict_even_for_single_item(self) -> None:
        model = _FakeModel()
        failures: dict[int, BaseException] = {}

        def invoke(_items):
            return []

        result = transcribe_with_isolation(
            model=model,
            inputs=[(1, [1])],
            invoke=invoke,
            job_id="job-count",
            failures=failures,
        )

        self.assertEqual(result, {1: None})
        self.assertIn(1, failures)
        self.assertIn("returned 0 result", str(failures[1]))

    def test_batch_failure_is_bisected_without_polluting_siblings(self) -> None:
        model = _FakeModel(fail_index=2)
        failures: dict[int, BaseException] = {}
        result = transcribe_audio_batch(
            model=model,
            batch_inputs=[
                (1, SpeakerSegment("s1", "Speaker 1", 0, 1, 1), [1]),
                (2, SpeakerSegment("s2", "Speaker 1", 1, 2, 1), [2]),
                (3, SpeakerSegment("s3", "Speaker 1", 2, 3, 1), [3]),
            ],
            sample_rate=16_000,
            context="",
            language=None,
            job_id="job-isolation",
            failures=failures,
        )

        self.assertEqual(result[1].text, "segment-1")
        self.assertIsNone(result[2])
        self.assertEqual(result[3].text, "segment-3")
        self.assertIn(2, failures)
        self.assertTrue(any(call == (1, 2, 3) for call in model.calls))
        self.assertTrue(any(call == (1,) for call in model.calls))
        self.assertTrue(any(call == (2,) for call in model.calls))

    def test_eight_item_oom_is_deterministically_isolated_8_4_2_1(self) -> None:
        identities = [("workflow-a", f"segment-{index:02d}") for index in range(8)]
        bad_identity = identities[6]
        calls: list[tuple[tuple[str, str], ...]] = []
        cache_clears: list[int] = []
        failures = {}

        def invoke(items):
            current = tuple(identity for identity, _audio in items)
            calls.append(current)
            if bad_identity in current:
                raise RuntimeError("CUDA out of memory")
            return [SimpleNamespace(identity=identity) for identity in current]

        result = transcribe_with_isolation(
            model=object(),
            inputs=[(identity, [index]) for index, identity in enumerate(identities)],
            invoke=invoke,
            job_id="job-eight",
            clear_cache=lambda: cache_clears.append(1),
            failures=failures,
        )

        self.assertEqual(
            calls,
            [
                tuple(identities),
                tuple(identities[:4]),
                tuple(identities[4:]),
                tuple(identities[4:6]),
                tuple(identities[6:]),
                (identities[6],),
                (identities[7],),
            ],
        )
        self.assertEqual(len(cache_clears), 4)
        self.assertEqual(set(result), set(identities))
        self.assertIsNone(result[bad_identity])
        self.assertEqual(set(failures), {bad_identity})
        self.assertIsNone(failures[bad_identity].__traceback__)
        for identity in identities:
            if identity != bad_identity:
                self.assertEqual(result[identity].identity, identity)

    def test_multiple_result_count_mismatch_is_bisected(self) -> None:
        failures = {}

        def invoke(items):
            if len(items) > 1:
                return [SimpleNamespace(identity=items[0][0])]
            return [SimpleNamespace(identity=items[0][0])]

        result = transcribe_with_isolation(
            model=object(),
            inputs=[(("wf", "a"), [1]), (("wf", "b"), [2])],
            invoke=invoke,
            job_id="job-count-many",
            failures=failures,
        )

        self.assertEqual(set(result), {("wf", "a"), ("wf", "b")})
        self.assertFalse(failures)

    def test_null_result_is_recorded_as_an_explicit_failure(self) -> None:
        failures = {}

        def invoke(_items):
            return [None]

        result = transcribe_with_isolation(
            model=object(),
            inputs=[(("wf", "null"), [1])],
            invoke=invoke,
            job_id="job-null",
            failures=failures,
        )

        self.assertIsNone(result[("wf", "null")])
        self.assertIsInstance(failures[("wf", "null")], NullTranscriptionError)

    def test_oom_clears_cache_but_keeps_model_for_recursive_retry(self) -> None:
        model = _FakeModel(fail_batch=True)
        cache_clears: list[int] = []

        def invoke(items):
            indexes = tuple(item[0] for item in items)
            if len(indexes) > 1:
                raise RuntimeError("CUDA out of memory")
            return [SimpleNamespace(text=f"segment-{indexes[0]}")]

        result = transcribe_with_isolation(
            model=model,
            inputs=[(1, [1]), (2, [2])],
            invoke=invoke,
            job_id="job-oom",
            clear_cache=lambda: cache_clears.append(1),
        )

        self.assertEqual(set(result), {1, 2})
        self.assertTrue(all(value is not None for value in result.values()))
        self.assertGreaterEqual(len(cache_clears), 1)

    def test_empty_audio_is_a_per_item_failure(self) -> None:
        model = _FakeModel()
        failures: dict[int, BaseException] = {}
        result = transcribe_audio_batch(
            model=model,
            batch_inputs=[
                (1, SpeakerSegment("s1", "Speaker 1", 0, 1, 1), []),
                (2, SpeakerSegment("s2", "Speaker 1", 1, 2, 1), [2]),
            ],
            sample_rate=16_000,
            context="",
            language=None,
            job_id="job-empty",
            failures=failures,
        )

        self.assertIsNone(result[1])
        self.assertEqual(result[2].text, "segment-2")
        self.assertIn(1, failures)
        self.assertEqual(model.calls, [(2,)])

    def test_discarded_fatal_outcome_is_not_treated_as_user_cancel(self) -> None:
        class Executor:
            target_batch_size = 4

            def submit_attempt(self, items):
                future = Future()
                future.set_result(
                    Outcome(
                        identity=items[0].identity,
                        error=RuntimeError("planner exploded"),
                        discarded=True,
                    )
                )
                return [future]

        with self.assertRaises(BatchOutcomeFatalError):
            transcribe_audio_batch(
                model=None,
                batch_inputs=[
                    (1, SpeakerSegment("segment-fatal", "Speaker 1", 0, 1_000, 1_000), [1]),
                ],
                sample_rate=16_000,
                context="",
                language=None,
                job_id="job-fatal",
                batch_executor=Executor(),
                workflow_id="wf-fatal",
                attempt_id="attempt-fatal",
            )

    def test_cancelled_outcome_is_the_only_discarded_user_cancel_path(self) -> None:
        class Executor:
            target_batch_size = 4

            def submit_attempt(self, items):
                future = Future()
                future.set_result(
                    Outcome(
                        identity=items[0].identity,
                        error=BatchCancelledError("cancelled"),
                        cancelled=True,
                        discarded=True,
                    )
                )
                return [future]

        with self.assertRaises(BatchAttemptCancelled):
            transcribe_audio_batch(
                model=None,
                batch_inputs=[
                    (1, SpeakerSegment("segment-cancel", "Speaker 1", 0, 1_000, 1_000), [1]),
                ],
                sample_rate=16_000,
                context="",
                language=None,
                job_id="job-cancel",
                batch_executor=Executor(),
                workflow_id="wf-cancel",
                attempt_id="attempt-cancel",
            )


class _StubModelManager:
    def __init__(
        self,
        model=None,
        *,
        batch_size: int = 4,
        max_batch_size: int = 8,
        runtime_key: RuntimeKey | None = None,
    ) -> None:
        self.model = model
        self._batch_size = batch_size
        self._max_batch_size = max_batch_size
        self._runtime_key = runtime_key or RuntimeKey(model_path="models/Qwen")
        self.clear_cache_calls = 0
        self.close_calls = 0

    def local_asr_model_name(self) -> str:
        return "Qwen/Qwen3-ASR-1.7B"

    def local_asr_batch_size(self) -> int:
        return self._batch_size

    def local_asr_max_batch_size(self) -> int:
        return self._max_batch_size

    def get_local_asr_model(self):
        return self.model

    def clear_cuda_cache(self) -> None:
        self.clear_cache_calls += 1

    def close_qwen_model(self) -> None:
        self.close_calls += 1

    def close_local_models(self) -> None:
        self.close_calls += 1

    def runtime_summary(self, include_device: bool = True) -> dict[str, str]:
        return {
            "device_map": self._runtime_key.device,
            "torch_dtype": self._runtime_key.dtype,
        }


def _make_segments_and_audio(
    durations_ms: list[int],
    *,
    sample_rate: int = 1_000,
    gap_ms: int = 500,
) -> tuple[list[SpeakerSegment], np.ndarray, int]:
    segments: list[SpeakerSegment] = []
    cursor = 0
    for idx, dur in enumerate(durations_ms, start=1):
        start_ms = cursor
        end_ms = start_ms + dur
        segments.append(
            SpeakerSegment(
                segment_id=f"segment-{idx:04d}",
                speaker=f"SPEAKER_{(idx - 1) % 3}",
                start_ms=start_ms,
                end_ms=end_ms,
                duration_ms=dur,
            )
        )
        cursor = end_ms + gap_ms
    total_ms = max(cursor, 1_000)
    total_samples = int(round(total_ms * sample_rate / 1000))
    audio = np.arange(total_samples, dtype=np.float32)
    return segments, audio, total_ms


def _make_task(root: Path, *, job_id: str = "job-win", terms: list[str] | None = None, force_external: bool = True) -> TaskSpec:
    return TaskSpec(
        job_id=job_id,
        source_path=root / "source.wav",
        output_dir=root,
        output_file_name="out.md",
        local_asr_model="qwen3_asr_1_7b",
        enable_speaker_diarization=False,
        force_external_diarization=force_external,
        terms=list(terms or []),
    )


class CandidateWindowAndStreamingTests(unittest.TestCase):
    def test_window_sizes_0_1_4_5_full_and_tail_preserve_first_4_original_order(self) -> None:
        for count in (0, 1, 4, 5, 20, 23):
            with self.subTest(segment_count=count):
                submitted_windows: list[list[tuple[str, int, int]]] = []

                class RecordingExecutor:
                    target_batch_size = 4
                    runtime_key = RuntimeKey(model_path="models/Qwen")

                    def submit_attempt(self, items):
                        submitted_windows.append(
                            [(item.identity.segment_id, item.identity.ordinal, int(item.duration_ms or 0)) for item in items]
                        )
                        futures = []
                        for item in items:
                            future: Future[Outcome] = Future()
                            future.set_result(
                                Outcome(
                                    identity=item.identity,
                                    result=SimpleNamespace(text=f"txt:{item.identity.segment_id}", language="zh"),
                                )
                            )
                            futures.append(future)
                        return futures

                # Alternating short/long durations to verify sorting behavior per window.
                durations = [1_000 if i % 2 == 0 else 7_000 + (i * 100) for i in range(count)]
                segments, audio, total_ms = _make_segments_and_audio(durations, sample_rate=1_000)
                progress_events: list[dict] = []
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    result = transcribe_segments(
                        _make_task(root, job_id=f"job-count-{count}", force_external=False),
                        audio=audio,
                        sample_rate=1_000,
                        speaker_segments=segments,
                        total_ms=total_ms,
                        job_dir=root,
                        emit=lambda _job_id, update: progress_events.append(update),
                        model_manager=_StubModelManager(),
                        batch_executor=RecordingExecutor(),
                        workflow_id=f"wf-{count}",
                        attempt_id="att-1",
                    )

                self.assertEqual([seg.segment_id for seg in result], [seg.segment_id for seg in segments])
                self.assertEqual([seg.text for seg in result], [f"txt:{seg.segment_id}" for seg in segments])
                transcribing_events = [e for e in progress_events if e.get("stage") == "transcribing"]
                self.assertEqual(
                    [e["current_segment_index"] for e in transcribing_events],
                    list(range(1, count + 1)),
                )
                self.assertTrue(all(e["batch_size"] == 4 for e in transcribing_events))

                if count == 0:
                    self.assertEqual(submitted_windows, [])
                elif count <= 4:
                    self.assertEqual(len(submitted_windows), 1)
                    self.assertEqual(
                        [item[0] for item in submitted_windows[0]],
                        [seg.segment_id for seg in segments],
                    )
                else:
                    # First window is always first 4 in original order.
                    self.assertEqual(
                        [item[0] for item in submitted_windows[0]],
                        [seg.segment_id for seg in segments[:4]],
                    )
                    # Subsequent windows are full candidate windows (16) + tail,
                    # grouped by 5s bucket in first-appearance order and sorted
                    # descending within each bucket.
                    expected_sizes = [4]
                    rem = count - 4
                    while rem > 0:
                        take = min(ASR_CUDA_CANDIDATE_WINDOW_SIZE, rem)
                        expected_sizes.append(take)
                        rem -= take
                    self.assertEqual([len(w) for w in submitted_windows], expected_sizes)
                    for window in submitted_windows[1:]:
                        buckets = [item[2] // 5_000 for item in window]
                        # Each bucket must appear as one contiguous run.
                        seen_buckets: set[int] = set()
                        prev_b: int | None = None
                        for b in buckets:
                            if b != prev_b:
                                self.assertNotIn(b, seen_buckets)
                                seen_buckets.add(b)
                                prev_b = b
                        # Within each bucket, durations are descending.
                        for b in seen_buckets:
                            b_durs = [item[2] for item in window if item[2] // 5_000 == b]
                            self.assertEqual(b_durs, sorted(b_durs, reverse=True))

    def test_batch_size_one_degrades_to_original_order_window_of_one(self) -> None:
        submitted_windows: list[list[str]] = []

        class RecordingExecutor:
            target_batch_size = 1
            runtime_key = RuntimeKey(model_path="models/Qwen")

            def submit_attempt(self, items):
                submitted_windows.append([item.identity.segment_id for item in items])
                futures = []
                for item in items:
                    f: Future[Outcome] = Future()
                    f.set_result(Outcome(identity=item.identity, result=SimpleNamespace(text=item.identity.segment_id, language="zh")))
                    futures.append(f)
                return futures

        segments, audio, total_ms = _make_segments_and_audio([1_000, 9_000, 2_000, 8_000, 3_000, 7_000], sample_rate=1_000)
        progress_events: list[dict] = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = transcribe_segments(
                _make_task(root, job_id="job-bs1", force_external=False),
                audio=audio,
                sample_rate=1_000,
                speaker_segments=segments,
                total_ms=total_ms,
                job_dir=root,
                emit=lambda _job_id, update: progress_events.append(update),
                model_manager=_StubModelManager(batch_size=1),
                batch_executor=RecordingExecutor(),
                workflow_id="wf-bs1",
                attempt_id="att-1",
            )
        self.assertEqual(submitted_windows, [[seg.segment_id] for seg in segments])
        self.assertEqual([seg.segment_id for seg in result], [seg.segment_id for seg in segments])
        transcribing = [e for e in progress_events if e.get("stage") == "transcribing"]
        self.assertTrue(all(e["batch_size"] == 1 for e in transcribing))

    def test_stable_descending_sort_preserves_original_order_for_equal_durations_and_cross_buckets(self) -> None:
        submitted: list[list[tuple[str, int]]] = []

        class RecordingExecutor:
            target_batch_size = 4
            runtime_key = RuntimeKey(model_path="models/Qwen")

            def submit_attempt(self, items):
                submitted.append([(item.identity.segment_id, int(item.duration_ms or 0)) for item in items])
                return [
                    self._done(Outcome(identity=item.identity, result=SimpleNamespace(text=item.identity.segment_id, language="zh")))
                    for item in items
                ]

            @staticmethod
            def _done(outcome: Outcome) -> Future[Outcome]:
                f: Future[Outcome] = Future()
                f.set_result(outcome)
                return f

        # First 4 (original): 1s, 6s, 2s, 11s
        # Next 8 (bucket first-appearance order: b0 (seg5=3s) -> b1 (seg6=8s) -> b2 (seg7=14s);
        # within each bucket stable descending by duration):
        durations = [1_000, 6_000, 2_000, 11_000, 3_000, 8_000, 14_000, 3_000, 2_000, 8_000, 3_000, 8_000]
        segments, audio, total_ms = _make_segments_and_audio(durations, sample_rate=1_000)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = transcribe_segments(
                _make_task(root, job_id="job-stable", force_external=False),
                audio=audio,
                sample_rate=1_000,
                speaker_segments=segments,
                total_ms=total_ms,
                job_dir=root,
                model_manager=_StubModelManager(),
                batch_executor=RecordingExecutor(),
                workflow_id="wf-stable",
                attempt_id="att-1",
            )
        self.assertEqual([seg.segment_id for seg in result], [seg.segment_id for seg in segments])
        self.assertEqual(
            [seg_id for seg_id, _dur in submitted[0]],
            ["segment-0001", "segment-0002", "segment-0003", "segment-0004"],
        )
        self.assertEqual(
            [seg_id for seg_id, _dur in submitted[1]],
            [
                "segment-0005",  # b0: 3s (tie #1, bucket appears first at pos 0)
                "segment-0008",  # b0: 3s (tie #2)
                "segment-0011",  # b0: 3s (tie #3)
                "segment-0009",  # b0: 2s
                "segment-0006",  # b1: 8s (tie #1, bucket appears second at pos 1)
                "segment-0010",  # b1: 8s (tie #2)
                "segment-0012",  # b1: 8s (tie #3)
                "segment-0007",  # b2: 14s (bucket appears third at pos 2)
            ],
        )

    def test_contiguous_prefix_streams_early_on_out_of_order_completion_and_never_jumps(self) -> None:
        # Window 1 (first 4 segments): original order [seg1, seg2, seg3, seg4]
        # Complete in order: seg3, seg1, seg4, seg2.
        # Expected progress emission timing:
        #   - after seg3 finishes: NOTHING emitted yet (seg1, seg2 incomplete)
        #   - after seg1 finishes: seg1 emitted immediately (BEFORE seg2/seg4!)
        #   - after seg4 finishes: STILL nothing new (seg2 incomplete)
        #   - after seg2 finishes: seg2, seg3, seg4 flush in strict order [2, 3, 4]
        futures_by_seg: dict[str, Future[Outcome]] = {}
        identities_by_seg: dict[str, BatchItemIdentity] = {}
        submitted_ready = threading.Event()

        class ControlledExecutor:
            target_batch_size = 4
            runtime_key = RuntimeKey(model_path="models/Qwen")

            def submit_attempt(self, items):
                result_futures = []
                for item in items:
                    f: Future[Outcome] = Future()
                    futures_by_seg[item.identity.segment_id] = f
                    identities_by_seg[item.identity.segment_id] = item.identity
                    result_futures.append(f)
                submitted_ready.set()
                return result_futures

        emitted: list[tuple[int, str, int]] = []
        emitted_event_1 = threading.Event()
        emitted_event_4 = threading.Event()

        def on_emit(_job_id: str, update: dict) -> None:
            if update.get("stage") == "transcribing" and "current_segment_index" in update:
                emitted.append(
                    (
                        update["current_segment_index"],
                        update["current_speaker_label"],
                        update["processed_ms"],
                    )
                )
                if update["current_segment_index"] == 1:
                    emitted_event_1.set()
                if update["current_segment_index"] == 4:
                    emitted_event_4.set()

        segments, audio, total_ms = _make_segments_and_audio([2_000, 1_000, 3_000, 4_000], sample_rate=1_000)
        holder: dict[str, object] = {}

        def run_worker() -> None:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                holder["result"] = transcribe_segments(
                    _make_task(root, job_id="job-stream", force_external=False),
                    audio=audio,
                    sample_rate=1_000,
                    speaker_segments=segments,
                    total_ms=total_ms,
                    job_dir=root,
                    emit=on_emit,
                    model_manager=_StubModelManager(),
                    batch_executor=ControlledExecutor(),
                    workflow_id="wf-stream",
                    attempt_id="att-1",
                )

        worker = threading.Thread(target=run_worker, daemon=True)
        worker.start()
        self.assertTrue(submitted_ready.wait(timeout=3))

        # Complete seg3 first -> must not jump ahead.
        futures_by_seg["segment-0003"].set_result(
            Outcome(identity=identities_by_seg["segment-0003"], result=SimpleNamespace(text="t3", language="zh"))
        )
        time.sleep(0.05)
        self.assertEqual(emitted, [])

        # Complete seg1 -> must emit seg1 immediately while seg2 & seg4 are still pending!
        futures_by_seg["segment-0001"].set_result(
            Outcome(identity=identities_by_seg["segment-0001"], result=SimpleNamespace(text="t1", language="zh"))
        )
        self.assertTrue(emitted_event_1.wait(timeout=3))
        self.assertEqual([row[0] for row in emitted], [1])
        self.assertEqual(emitted[0][2], segments[0].end_ms)

        # Complete seg4 -> still blocked on seg2.
        futures_by_seg["segment-0004"].set_result(
            Outcome(identity=identities_by_seg["segment-0004"], result=SimpleNamespace(text="t4", language="zh"))
        )
        time.sleep(0.05)
        self.assertEqual([row[0] for row in emitted], [1])

        # Complete seg2 -> seg2, seg3, seg4 flush in strict order.
        futures_by_seg["segment-0002"].set_result(
            Outcome(identity=identities_by_seg["segment-0002"], result=SimpleNamespace(text="t2", language="zh"))
        )
        self.assertTrue(emitted_event_4.wait(timeout=3))
        worker.join(timeout=3)
        self.assertFalse(worker.is_alive())
        self.assertEqual([row[0] for row in emitted], [1, 2, 3, 4])
        self.assertEqual([row[2] for row in emitted], [seg.end_ms for seg in segments])
        self.assertEqual([seg.text for seg in holder["result"]], ["t1", "t2", "t3", "t4"])

    def test_empty_audio_and_single_segment_error_stay_isolated_in_sorted_window(self) -> None:
        # 6 segments: first 4 original; second window has seg5 (empty) + seg6 (fails) + seg7 (succeeds)
        # Put empty audio at seg5 by setting start_ms == end_ms == total_ms with force_external=False.
        durations = [1_000, 1_000, 1_000, 1_000, 0, 2_000, 8_000]
        segments, audio, total_ms = _make_segments_and_audio(durations, sample_rate=1_000)

        class SelectiveErrorExecutor:
            target_batch_size = 4
            runtime_key = RuntimeKey(model_path="models/Qwen")

            def submit_attempt(self, items):
                futures = []
                for item in items:
                    f: Future[Outcome] = Future()
                    if item.identity.segment_id == "segment-0006":
                        f.set_result(Outcome(identity=item.identity, error=RuntimeError("single seg boom")))
                    else:
                        f.set_result(Outcome(identity=item.identity, result=SimpleNamespace(text=f"ok:{item.identity.segment_id}", language="zh")))
                    futures.append(f)
                return futures

        warnings: list[dict] = []
        progress_events: list[dict] = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = transcribe_segments(
                _make_task(root, job_id="job-mixed", force_external=False),
                audio=audio,
                sample_rate=1_000,
                speaker_segments=segments,
                total_ms=total_ms,
                job_dir=root,
                emit=lambda _job_id, update: progress_events.append(update),
                model_manager=_StubModelManager(),
                batch_executor=SelectiveErrorExecutor(),
                workflow_id="wf-mixed",
                attempt_id="att-1",
                warnings=warnings,
            )

        self.assertEqual([seg.segment_id for seg in result], [seg.segment_id for seg in segments])
        self.assertEqual(result[4].text, "")
        self.assertEqual(result[5].text, "")
        self.assertEqual(result[6].text, "ok:segment-0007")
        self.assertEqual([(w["segment_id"], w["code"]) for w in warnings], [
            ("segment-0005", "ASR_EMPTY_AUDIO"),
            ("segment-0006", "ASR_SEGMENT_FAILED"),
        ])

    def test_identity_mismatch_duplicate_and_wrong_future_count_raise_fatal_error(self) -> None:
        base_inputs = [
            (1, SpeakerSegment("s1", "Speaker 1", 0, 1_000, 1_000), [1, 2]),
            (2, SpeakerSegment("s2", "Speaker 1", 1_000, 2_000, 1_000), [3, 4]),
        ]

        # 1. Mismatched identity (swapped between futures)
        class SwappedIdentityExecutor:
            def submit_attempt(self, items):
                f0, f1 = Future(), Future()
                f0.set_result(Outcome(identity=items[1].identity, result=SimpleNamespace(text="wrong")))
                f1.set_result(Outcome(identity=items[0].identity, result=SimpleNamespace(text="wrong")))
                return [f0, f1]

        with self.assertRaises(BatchOutcomeFatalError):
            transcribe_audio_batch(
                model=None,
                batch_inputs=base_inputs,
                sample_rate=16_000,
                context="",
                language=None,
                job_id="job-mismatch",
                batch_executor=SwappedIdentityExecutor(),
                workflow_id="wf-1",
                attempt_id="att-1",
            )

        # 2. Duplicate future object
        class DuplicateFutureExecutor:
            def submit_attempt(self, items):
                f = Future()
                f.set_result(Outcome(identity=items[0].identity, result=SimpleNamespace(text="ok")))
                return [f, f]

        with self.assertRaises(BatchOutcomeFatalError):
            transcribe_audio_batch(
                model=None,
                batch_inputs=base_inputs,
                sample_rate=16_000,
                context="",
                language=None,
                job_id="job-dup-future",
                batch_executor=DuplicateFutureExecutor(),
                workflow_id="wf-1",
                attempt_id="att-1",
            )

        # 3. Missing future (count mismatch)
        class MissingFutureExecutor:
            def submit_attempt(self, items):
                f = Future()
                f.set_result(Outcome(identity=items[0].identity, result=SimpleNamespace(text="ok")))
                return [f]

        with self.assertRaises(BatchOutcomeFatalError):
            transcribe_audio_batch(
                model=None,
                batch_inputs=base_inputs,
                sample_rate=16_000,
                context="",
                language=None,
                job_id="job-missing-future",
                batch_executor=MissingFutureExecutor(),
                workflow_id="wf-1",
                attempt_id="att-1",
            )

    def test_scheduler_closed_and_routing_errors_propagate_not_warning_placeholder(self) -> None:
        for exc_cls in (SchedulerClosedError, BatchIdentityRoutingError):
            with self.subTest(error=exc_cls.__name__):
                class RaisingExecutor:
                    target_batch_size = 4
                    runtime_key = RuntimeKey(model_path="models/Qwen")

                    def submit_attempt(self, _items):
                        raise exc_cls("fatal runtime boundary error")

                segments, audio, total_ms = _make_segments_and_audio([1_000, 2_000], sample_rate=1_000)
                warnings: list[dict] = []
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    with self.assertRaises(exc_cls):
                        transcribe_segments(
                            _make_task(root, job_id="job-fatal-prop", force_external=False),
                            audio=audio,
                            sample_rate=1_000,
                            speaker_segments=segments,
                            total_ms=total_ms,
                            job_dir=root,
                            model_manager=_StubModelManager(),
                            batch_executor=RaisingExecutor(),
                            workflow_id="wf-prop",
                            attempt_id="att-1",
                            warnings=warnings,
                        )
                self.assertEqual(warnings, [])

    def test_four_30_4s_segments_still_obey_120s_dispatcher_budget(self) -> None:
        calls: list[int] = []

        class BudgetMockModel:
            def transcribe(self, *, audio, context, language, return_time_stamps):
                calls.append(len(audio))
                return [SimpleNamespace(text=f"dur-{len(chunk[0])}", language="zh") for chunk in audio]

        runtime_key = RuntimeKey(model_path="models/Qwen")
        manager = _StubModelManager(BudgetMockModel(), runtime_key=runtime_key)
        dispatcher = GpuBatchDispatcher(manager, runtime_key, coalesce_window_ms=0)
        try:
            # 8 segments of 30_000ms each with force_external_diarization=True -> ±200ms padding = 30_400ms
            # Window 0: first 4 (each ~30_400ms, 1st segment starts at 0 so 30_200ms, 4*30_400=121_600 > 120_000 -> split 3+1!)
            # Window 1: next 4 (each 30_400ms -> 4*30_400=121_600 > 120_000 -> split 3+1!)
            segments = []
            for idx in range(8):
                start = 500 + idx * 31_000
                segments.append(
                    SpeakerSegment(f"segment-{idx + 1:04d}", "Speaker 1", start, start + 30_000, 30_000)
                )
            total_ms = 500 + 8 * 31_000 + 500
            # Lightweight sample_rate=100 so audio array is tiny (~25k floats) while exact ms durations are 30_400ms.
            audio = np.zeros(int(total_ms * 100 / 1000), dtype=np.float32)
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                result = transcribe_segments(
                    _make_task(root, job_id="job-budget", force_external=True),
                    audio=audio,
                    sample_rate=100,
                    speaker_segments=segments,
                    total_ms=total_ms,
                    job_dir=root,
                    model_manager=manager,
                    batch_executor=dispatcher,
                    workflow_id="wf-budget",
                    attempt_id="att-1",
                )
            self.assertEqual(len(result), 8)
            self.assertTrue(all(batch_len <= 3 for batch_len in calls), f"unexpected batch sizes: {calls}")
            self.assertEqual(calls, [3, 1, 3, 1])
        finally:
            dispatcher.close()
        self.assertEqual(manager.close_calls, 1)

    def test_parallel_workflows_different_hotwords_cancel_retry_and_oom_isolation(self) -> None:
        # Tests:
        # 1. Two parallel workflows with distinct hotwords (context) sharing one GpuBatchDispatcher
        # 2. Cancel workflow B mid-run while A continues unaffected, then retry B with new attempt_id
        # 3. Inject one CUDA OOM on a multi-item batch to confirm recursive split & cache clear
        oom_triggered = False
        b_started = threading.Event()
        release_b = threading.Event()
        lock = threading.Lock()

        class ParallelMockModel:
            def transcribe(self, *, audio, context, language, return_time_stamps):
                nonlocal oom_triggered
                if any("HOTWORD_BETA" in ctx for ctx in context):
                    b_started.set()
                    release_b.wait(timeout=2.0)
                with lock:
                    if not oom_triggered and len(audio) > 1 and any("HOTWORD_ALPHA" in ctx for ctx in context):
                        oom_triggered = True
                        raise RuntimeError("CUDA out of memory")
                return [
                    SimpleNamespace(
                        text=f"ctx={ctx}|len={len(chunk[0])}",
                        language="zh",
                    )
                    for chunk, ctx in zip(audio, context)
                ]

        runtime_key = RuntimeKey(model_path="models/Qwen")
        manager = _StubModelManager(ParallelMockModel(), runtime_key=runtime_key)
        dispatcher = GpuBatchDispatcher(manager, runtime_key, coalesce_window_ms=10)
        try:
            durations = [1_000, 6_000, 2_000, 7_000, 1_500, 8_000, 2_500, 9_000, 3_000, 6_500]
            segs_a, audio_a, total_a = _make_segments_and_audio(durations, sample_rate=1_000)
            segs_b, audio_b, total_b = _make_segments_and_audio(durations, sample_rate=1_000)

            results: dict[str, object] = {}
            progress_a: list[int] = []

            def run_a() -> None:
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    results["a"] = transcribe_segments(
                        _make_task(root, job_id="wf-alpha", terms=["HOTWORD_ALPHA"], force_external=False),
                        audio=audio_a,
                        sample_rate=1_000,
                        speaker_segments=segs_a,
                        total_ms=total_a,
                        job_dir=root,
                        emit=lambda _id, upd: progress_a.append(upd["current_segment_index"])
                        if upd.get("stage") == "transcribing" and "current_segment_index" in upd
                        else None,
                        model_manager=manager,
                        batch_executor=dispatcher,
                        workflow_id="wf-alpha",
                        attempt_id="att-a1",
                    )

            def run_b(attempt_id: str, key: str) -> None:
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    try:
                        results[key] = transcribe_segments(
                            _make_task(root, job_id="wf-beta", terms=["HOTWORD_BETA"], force_external=False),
                            audio=audio_b,
                            sample_rate=1_000,
                            speaker_segments=segs_b,
                            total_ms=total_b,
                            job_dir=root,
                            model_manager=manager,
                            batch_executor=dispatcher,
                            workflow_id="wf-beta",
                            attempt_id=attempt_id,
                        )
                    except BatchAttemptCancelled:
                        results[key] = "cancelled"

            ta = threading.Thread(target=run_a, daemon=True)
            tb1 = threading.Thread(target=run_b, args=("att-b1", "b1"), daemon=True)
            ta.start()
            tb1.start()

            self.assertTrue(b_started.wait(timeout=3))
            dispatcher.cancel("wf-beta", "att-b1")
            release_b.set()

            ta.join(timeout=5)
            tb1.join(timeout=5)
            self.assertFalse(ta.is_alive())
            self.assertFalse(tb1.is_alive())
            self.assertEqual(results.get("b1"), "cancelled")

            # Verify A completed cleanly with its own hotwords and contiguous monotonic progress.
            a_segments = results["a"]
            self.assertEqual([seg.segment_id for seg in a_segments], [seg.segment_id for seg in segs_a])
            self.assertTrue(all("HOTWORD_ALPHA" in seg.text and "HOTWORD_BETA" not in seg.text for seg in a_segments))
            self.assertEqual(progress_a, list(range(1, len(segs_a) + 1)))
            self.assertGreaterEqual(manager.clear_cache_calls, 1)

            # Retry B with new attempt_id -> succeeds cleanly with its own hotwords.
            run_b("att-b2", "b2")
            b2_segments = results["b2"]
            self.assertEqual([seg.segment_id for seg in b2_segments], [seg.segment_id for seg in segs_b])
            self.assertTrue(all("HOTWORD_BETA" in seg.text and "HOTWORD_ALPHA" not in seg.text for seg in b2_segments))
        finally:
            dispatcher.close()
        self.assertEqual(manager.close_calls, 1)

    def test_window_releases_audio_references_after_completion(self) -> None:
        class SimpleModel:
            def transcribe(self, *, audio, context, language, return_time_stamps):
                return [SimpleNamespace(text="ok", language="zh") for _ in audio]

        runtime_key = RuntimeKey(model_path="models/Qwen")
        manager = _StubModelManager(SimpleModel(), runtime_key=runtime_key)
        dispatcher = GpuBatchDispatcher(manager, runtime_key, coalesce_window_ms=0)
        try:
            def run_once():
                segs, audio, total_ms = _make_segments_and_audio([1_000, 6_000, 2_000, 7_000, 1_500, 8_000], sample_rate=1_000)
                ref = weakref.ref(audio)
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    transcribe_segments(
                        _make_task(root, job_id="job-gc", force_external=False),
                        audio=audio,
                        sample_rate=1_000,
                        speaker_segments=segs,
                        total_ms=total_ms,
                        job_dir=root,
                        model_manager=manager,
                        batch_executor=dispatcher,
                        workflow_id="wf-gc",
                        attempt_id="att-1",
                    )
                return ref

            audio_ref = run_once()
            gc.collect()
            self.assertIsNone(audio_ref())
        finally:
            dispatcher.close()

    def test_high_vram_batch_eight_keeps_first_window_four_uses_window_32_and_128s_budget(self) -> None:
        submitted_window_sizes: list[int] = []
        model_calls: list[int] = []

        class HighVramModel:
            def transcribe(self, *, audio, context, language, return_time_stamps):
                model_calls.append(len(audio))
                return [SimpleNamespace(text=f"ok-{i}", language="zh") for i in range(len(audio))]

        runtime_key = RuntimeKey(model_path="models/Qwen")
        # Task-local manager still reports default local_asr_batch_size() == 4;
        # shared dispatcher owns high-VRAM tier target_batch_size=8, window=32, budget=128s.
        manager = _StubModelManager(HighVramModel(), batch_size=4, max_batch_size=8, runtime_key=runtime_key)
        dispatcher = GpuBatchDispatcher(
            manager,
            runtime_key,
            target_batch_size=8,
            hard_batch_size=8,
            candidate_window_size=32,
            max_total_audio_ms=128_000,
            max_duration_times_count_ms=128_000,
            coalesce_window_ms=0,
        )
        orig_submit = dispatcher.submit_attempt

        def spy_submit(items):
            submitted_window_sizes.append(len(items))
            return orig_submit(items)

        dispatcher.submit_attempt = spy_submit  # type: ignore[method-assign]
        try:
            # 40 segments: first 4 original (window 0 = 4), next 32 (window 1 = 32), tail 4 (window 2 = 4).
            durations = [2_000] * 40
            segs, audio, total_ms = _make_segments_and_audio(durations, sample_rate=1_000)
            progress_events: list[dict] = []
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                result = transcribe_segments(
                    _make_task(root, job_id="job-hv", force_external=False),
                    audio=audio,
                    sample_rate=1_000,
                    speaker_segments=segs,
                    total_ms=total_ms,
                    job_dir=root,
                    emit=lambda _id, upd: progress_events.append(upd),
                    model_manager=manager,
                    batch_executor=dispatcher,
                    workflow_id="wf-hv",
                    attempt_id="att-1",
                )
            self.assertEqual(len(result), 40)
            self.assertEqual(submitted_window_sizes, [4, 32, 4])
            # First window (4) -> 1 call of 4; second window (32) -> 4 calls of 8; tail (4) -> 1 call of 4.
            self.assertEqual(model_calls, [4, 8, 8, 8, 8, 4])
            transcribing = [e for e in progress_events if e.get("stage") == "transcribing" and "batch_size" in e]
            self.assertTrue(all(e["batch_size"] == 8 for e in transcribing))

            # Verify 128s budget packs 4 x 30.4s (121.6s <= 128s) into 1 batch, while 5 x 30.4s splits 4 + 1.
            model_calls.clear()
            long_segs = [
                SpeakerSegment(f"segment-{idx + 1:04d}", "Speaker 1", 500 + idx * 31_000, 500 + idx * 31_000 + 30_000, 30_000)
                for idx in range(9)
            ]
            long_total_ms = 500 + 9 * 31_000 + 500
            long_audio = np.zeros(int(long_total_ms * 100 / 1000), dtype=np.float32)
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                long_res = transcribe_segments(
                    _make_task(root, job_id="job-hv-long", force_external=True),
                    audio=long_audio,
                    sample_rate=100,
                    speaker_segments=long_segs,
                    total_ms=long_total_ms,
                    job_dir=root,
                    model_manager=manager,
                    batch_executor=dispatcher,
                    workflow_id="wf-hv-long",
                    attempt_id="att-1",
                )
            self.assertEqual(len(long_res), 9)
            # First window (4 x 30.4s) -> [4]; second window (5 x 30.4s) -> [4, 1].
            self.assertEqual(model_calls, [4, 4, 1])

            # Verify explicit lower manager limit (batch_size=2) is never bypassed.
            submitted_window_sizes.clear()
            low_manager = _StubModelManager(HighVramModel(), batch_size=2, max_batch_size=8, runtime_key=runtime_key)
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                transcribe_segments(
                    _make_task(root, job_id="job-low-cap", force_external=False),
                    audio=audio,
                    sample_rate=1_000,
                    speaker_segments=segs[:6],
                    total_ms=total_ms,
                    job_dir=root,
                    model_manager=low_manager,
                    batch_executor=dispatcher,
                    workflow_id="wf-low-cap",
                    attempt_id="att-1",
                )
            # First window capped to batch_size=2, subsequent uses dispatcher window (32) -> [2, 4].
            self.assertEqual(submitted_window_sizes, [2, 4])
        finally:
            dispatcher.close()


if __name__ == "__main__":
    unittest.main()
