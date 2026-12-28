from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import logging
import sys
import time
from datetime import datetime
from typing import Any

from app.ipc.v2 import ProtocolError, decode_request, encode_event, encode_response
from app.config import project_root, state_dir
from app.workflow.registry import WorkflowRegistry
from app.workflow.supervisor import WorkflowSupervisor
from app.workflow.secrets import (
    CredentialError,
    CredentialTimeoutError,
    EphemeralSecretBroker,
    SecretRequest,
)


LOGGER = logging.getLogger("asr_local.worker.runtime")


class BrokerSecretProvider:
    """Bridges a just-in-time secret request to the desktop over contract v2."""

    def __init__(self, *, broker: EphemeralSecretBroker | None = None) -> None:
        self.broker = broker or EphemeralSecretBroker()
        self.on_request = None
        self.on_granted = None
        self._pending: dict[str, asyncio.Future[str]] = {}
        self._pending_attempts: dict[str, tuple[str, str]] = {}

    async def provide(self, *, workflow_id: str, attempt_id: str, profile: dict[str, Any], purpose: str) -> str:
        request = self.broker.request(workflow_id=workflow_id, attempt_id=attempt_id, profile=profile, purpose=purpose)
        future = asyncio.get_running_loop().create_future()
        self._pending[request.secret_request_id] = future
        self._pending_attempts[request.secret_request_id] = (workflow_id, attempt_id)
        if self.on_request is not None:
            await self.on_request({**request.as_event_data(), "workflow_id": request.workflow_id, "attempt_id": request.attempt_id})
        try:
            expires_at = datetime.fromisoformat(request.expires_at.replace("Z", "+00:00"))
            timeout_seconds = max(
                0.0,
                expires_at.timestamp() - self.broker.clock().timestamp(),
            )
            try:
                return await asyncio.wait_for(future, timeout=timeout_seconds)
            except TimeoutError as exc:
                raise CredentialTimeoutError("secret request expired before a grant was provided") from exc
        finally:
            self._pending.pop(request.secret_request_id, None)
            self._pending_attempts.pop(request.secret_request_id, None)
            self.broker.revoke(request.secret_request_id)

    def cancel_attempt(self, workflow_id: str, attempt_id: str) -> bool:
        cancelled = False
        for request_id, identity in list(self._pending_attempts.items()):
            if identity != (workflow_id, attempt_id):
                continue
            future = self._pending.get(request_id)
            if future is not None and not future.done():
                future.set_exception(CredentialError("secret request cancelled"))
                cancelled = True
            self.broker.revoke(request_id)
        return cancelled

    async def grant(self, params: dict[str, Any]) -> dict[str, Any]:
        if params.get("lease_scope") != "attempt":
            raise ValueError("CREDENTIAL_REJECTED: unsupported lease scope")
        secret = self.broker.provide(
            secret_request_id=params["secret_request_id"],
            workflow_id=params["workflow_id"],
            attempt_id=params["expected_attempt_id"],
            profile_id=params["profile_id"],
            profile_version=params["profile_version"],
            credential_ref=params["credential_ref"],
            purpose=params["purpose"],
            provider_binding_sha256=params["provider_binding_sha256"],
            secret=params["secret"],
        )
        future = self._pending.get(params["secret_request_id"])
        if future is None:
            raise ValueError("CREDENTIAL_REJECTED: secret request is not pending")
        if not future.done():
            future.set_result(secret)
        if self.on_granted is not None:
            await self.on_granted(params["workflow_id"], params["expected_attempt_id"])
        return {"accepted": True, "secret_request_id": params["secret_request_id"]}

    async def reject(self, params: dict[str, Any]) -> dict[str, Any]:
        if params.get("lease_scope") != "attempt":
            raise ValueError("CREDENTIAL_REJECTED: unsupported lease scope")
        future = self._pending.get(params["secret_request_id"])
        if future is None:
            raise ValueError("CREDENTIAL_REJECTED: secret request is not pending")
        self.broker.reject(
            secret_request_id=params["secret_request_id"],
            workflow_id=params["workflow_id"],
            attempt_id=params["expected_attempt_id"],
            profile_id=params["profile_id"],
            profile_version=params["profile_version"],
            credential_ref=params["credential_ref"],
            purpose=params["purpose"],
            provider_binding_sha256=params["provider_binding_sha256"],
        )
        if not future.done():
            future.set_exception(
                CredentialError(
                    f"{params['code']}: {params['message']}"
                )
            )
        return {"accepted": True, "secret_request_id": params["secret_request_id"]}


class V2StdioServer:
    def __init__(self, *, pipeline_mode: str = "auto") -> None:
        self.registry = WorkflowRegistry(state_dir() / "registry.sqlite3")
        self.secret_provider = BrokerSecretProvider()
        self.requested_pipeline_mode = pipeline_mode
        self.pipeline_mode = resolve_pipeline_mode(pipeline_mode)
        self.startup_error: dict[str, Any] | None = None
        self._gpu_dispatcher = None
        # The server owns a dispatcher only while production construction is
        # still in progress.  Once the production transcriber is returned,
        # its close() owns the dispatcher and server shutdown must not race it.
        self._gpu_dispatcher_owned = False
        self._shared_cuda_manager = None
        self._gpu_execution_gate = None
        if self.pipeline_mode == "production":
            try:
                self._preload_production_dependencies()
                self.supervisor = self._production_supervisor()
            except (ImportError, OSError, RuntimeError) as exc:
                # A production factory may fail after publishing a dispatcher
                # reference but before returning the transcriber (including a
                # factory-level exception probe).  Close only while the server
                # still owns that reference; a transferred dispatcher is
                # closed by the production transcriber instead.
                if self._gpu_dispatcher_owned and self._gpu_dispatcher is not None:
                    try:
                        self._gpu_dispatcher.close()
                    finally:
                        self._gpu_dispatcher = None
                        self._gpu_dispatcher_owned = False
                self.startup_error = _production_startup_error(exc)
                self.supervisor = WorkflowSupervisor(self.registry, event_sink=self._emit_event)
        else:
            self.supervisor = WorkflowSupervisor(self.registry, event_sink=self._emit_event)
        self.secret_provider.on_request = self.supervisor.mark_waiting_for_secret
        self.secret_provider.on_granted = self.supervisor.mark_secret_granted
        self.handshaken = False
        self.stopping = False
        self._stdout_lock = asyncio.Lock()
        self._defer_events = False
        self._deferred_events: list[dict[str, Any]] = []

    def _preload_production_dependencies(self) -> None:
        """Initialize native inference imports on the process main thread.

        Importing torch/transformers for the first time from an asyncio worker
        thread can deadlock with optional dependency initialization on Windows.
        Production startup pays this cost once before any executor thread or
        workflow can exist.
        """
        started = time.perf_counter()
        LOGGER.info("preloading production inference dependencies on main thread")
        import torch
        from pyannote.audio import Pipeline
        from qwen_asr import Qwen3ASRModel

        self._preloaded_inference_dependencies = (torch, Pipeline, Qwen3ASRModel)
        LOGGER.info("production inference dependencies ready | elapsed_seconds=%.3f", time.perf_counter() - started)

    def _production_supervisor(self) -> WorkflowSupervisor:
        """Load native adapters only after production mode is selected.

        The v2 protocol must remain available in auto/fake mode on machines
        that do not have the optional inference stack installed. Keeping these
        imports behind the mode boundary also lets explicit production errors
        be returned as protocol responses instead of killing stdout at import
        time.
        """
        from app.pipeline.cloud_asr import CloudAsrTranscriber
        from app.pipeline.chunked_local import ChunkedLocalTranscriber
        from app.pipeline.router import ProfileRoutingTranscriber
        from app.models.manager import ModelManager
        from app.pipeline.segment_types import RuntimeKey
        from app.runtime.gpu_batch_scheduler import GpuBatchDispatcher, GpuExecutionGate
        from app.workflow.runtime_plan import profile_hardware, resolve_cuda_batch_profile
        from app.summary.openai_compatible import OpenAICompatibleSummaryGenerator

        dispatcher = None
        transferred = False
        try:
            # One process owns one CUDA Qwen runtime.  The model remains
            # lazy-loaded by the dispatcher, but its manager/key are fixed at
            # runtime creation so workflows cannot silently mix model paths,
            # devices, or dtypes.
            preloaded = getattr(self, "_preloaded_inference_dependencies", (None,))
            hardware = profile_hardware(preloaded[0] if preloaded else None)
            if hardware.cuda_available:
                dtype = "bfloat16" if hardware.bf16_supported else "float16"
                gate = GpuExecutionGate()
                shared_manager = ModelManager(
                    resolved_device="cuda:0",
                    dtype=dtype,
                    execution_gate=gate,
                )
                batch_profile = resolve_cuda_batch_profile(hardware)
                hard_batch_size = min(
                    batch_profile.hard_batch_size,
                    int(shared_manager.local_asr_max_batch_size()),
                )
                target_batch_size = min(batch_profile.target_batch_size, hard_batch_size)
                runtime_key = RuntimeKey(
                    model_name="qwen3_asr_1_7b",
                    model_path=str(shared_manager.qwen_path),
                    device="cuda:0",
                    dtype=dtype,
                )
                dispatcher = GpuBatchDispatcher(
                    shared_manager,
                    runtime_key,
                    target_batch_size=target_batch_size,
                    hard_batch_size=hard_batch_size,
                    candidate_window_size=batch_profile.candidate_window_size,
                    max_total_audio_ms=batch_profile.max_total_audio_ms,
                    max_duration_times_count_ms=batch_profile.max_duration_times_count_ms,
                    execution_gate=gate,
                )
                LOGGER.info(
                    "configured shared CUDA ASR dispatcher | total_vram_mb=%s | target_batch_size=%s | hard_batch_size=%s | candidate_window_size=%s | budget_ms=%s",
                    getattr(hardware, "total_vram_mb", None),
                    target_batch_size,
                    hard_batch_size,
                    batch_profile.candidate_window_size,
                    batch_profile.max_total_audio_ms,
                )
                self._gpu_execution_gate = gate
                self._shared_cuda_manager = shared_manager
                self._gpu_dispatcher = dispatcher
                self._gpu_dispatcher_owned = True

            qwen_transcriber = ChunkedLocalTranscriber(
                batch_executor=dispatcher,
                execution_gate=self._gpu_execution_gate,
            )
            production_transcriber = ProfileRoutingTranscriber(
                cloud=CloudAsrTranscriber(secret_provider=self.secret_provider),
                qwen=qwen_transcriber,
            )
            supervisor = WorkflowSupervisor(
                self.registry,
                transcriber=production_transcriber,
                summary_generator=OpenAICompatibleSummaryGenerator(secret_provider=self.secret_provider),
                event_sink=self._emit_event,
            )
            # The returned transcriber now owns dispatcher close.  Keep the
            # server reference for diagnostics, but do not close it ahead of
            # the transcriber during normal runtime shutdown.
            transferred = True
            self._gpu_dispatcher_owned = False
            return supervisor
        except BaseException:
            # Construction can fail after the dispatcher thread has started
            # (for example while wiring a profile or supervisor).  Until the
            # production transcriber is successfully returned, the server is
            # its owner and must close it directly and idempotently.
            if dispatcher is not None and not transferred:
                try:
                    dispatcher.close()
                finally:
                    if self._gpu_dispatcher is dispatcher:
                        self._gpu_dispatcher = None
                    self._gpu_dispatcher_owned = False
            raise

    async def run(self) -> int:
        try:
            while not self.stopping:
                raw_line = await asyncio.to_thread(sys.stdin.buffer.readline)
                if not raw_line:
                    break
                if not raw_line.strip():
                    continue
                await self._handle_line(raw_line)
        finally:
            # EOF and an exception in the stdio loop must release a production
            # dispatcher even when no workflow ever called supervisor.start().
            await self._shutdown_runtime()
            self.registry.close()
        return 0

    async def _shutdown_runtime(self) -> None:
        supervisor = self.supervisor
        transcriber = getattr(supervisor, "transcriber", None)
        direct_close_completed = False
        try:
            if getattr(supervisor, "_started", False):
                await supervisor.shutdown(interrupt=True)
            else:
                close = getattr(transcriber, "close", None)
                if getattr(supervisor, "_transcriber_closed", False):
                    direct_close_completed = True
                elif callable(close):
                    result = close()
                    if inspect.isawaitable(result):
                        await result
                    direct_close_completed = True
                    try:
                        setattr(supervisor, "_transcriber_closed", True)
                    except Exception:
                        pass
        finally:
            try:
                # If supervisor.shutdown itself failed before marking the
                # adapter closed, make one last idempotent direct close
                # attempt.
                if not direct_close_completed and not getattr(supervisor, "_transcriber_closed", False):
                    close = getattr(transcriber, "close", None)
                    if callable(close):
                        result = close()
                        if inspect.isawaitable(result):
                            await result
            finally:
                # This branch is only reachable for a dispatcher that was
                # never transferred to a production transcriber.  A
                # successfully wired transcriber owns the dispatcher and is
                # intentionally excluded.  Keep it in an inner finally so a
                # broken transcriber close cannot leak an untransferred GPU
                # runtime during EOF/error shutdown.
                if getattr(self, "_gpu_dispatcher_owned", False) and getattr(self, "_gpu_dispatcher", None) is not None:
                    close = getattr(self._gpu_dispatcher, "close", None)
                    if callable(close):
                        close()
                    self._gpu_dispatcher_owned = False

    async def _handle_line(self, raw_line: bytes) -> None:
        request_id = "unknown"
        operation_id: str | None = None
        try:
            message = decode_request(raw_line)
            request_id = message.get("request_id", request_id)
            operation_id = message.get("operation_id")
            if self.startup_error is not None:
                await self._respond(request_id, ok=False, error=self.startup_error, operation_id=operation_id)
                return
            if not self.handshaken:
                if message["method"] != "runtime.hello":
                    raise ProtocolError("HANDSHAKE_REQUIRED", "runtime.hello must be the first request.", [], {})
                # Reconcile persisted active workflows before acknowledging the
                # runtime.  Electron subscribes before hello/list, so the
                # resulting interrupted events cannot be missed and a process
                # crash never leaves stale `running` state in the UI.
                await self.supervisor.start()
                self.handshaken = True
                await self._respond(
                    request_id,
                    ok=True,
                    result={
                        "selected_version": 2,
                        "worker_instance_id": "worker-v2-instance",
                        "store_instance_id": "workflow-store-v2",
                        "runtime_version": "0.2.0",
                        "capabilities": capabilities(
                            requested_pipeline_mode=self.requested_pipeline_mode,
                            resolved_pipeline_mode=self.pipeline_mode,
                        ),
                    },
                )
                return
            self._defer_events = True
            result = await self._dispatch(message)
            await self._respond(request_id, ok=True, result=result, operation_id=operation_id)
            await self._flush_deferred_events()
        except ProtocolError as exc:
            await self._respond(request_id, ok=False, error=exc.as_error(), operation_id=operation_id)
            await self._flush_deferred_events()
        except Exception as exc:  # pragma: no cover - exercised through integration smoke
            await self._respond(
                request_id,
                ok=False,
                error={
                    "code": _error_code(exc),
                    "message": str(exc),
                    "retryable": False,
                    "field_errors": [],
                    "details": {},
                    "diagnostic_id": "diag-v2-server",
                },
                operation_id=operation_id,
            )
            await self._flush_deferred_events()

    async def _dispatch(self, message: dict[str, Any]) -> dict[str, Any]:
        method = message["method"]
        params = message["params"]
        if method == "runtime.hello":
            return {"selected_version": 2}
        if method == "runtime.capabilities":
            return capabilities(
                requested_pipeline_mode=self.requested_pipeline_mode,
                resolved_pipeline_mode=self.pipeline_mode,
            )
        if method == "prompt.preview":
            return _prompt_preview(params)
        if method == "workflow.submit":
            return await self.supervisor.submit(params["draft"], operation_id=message["operation_id"])
        if method == "workflow.resummarize":
            return await self.supervisor.resummarize(params, operation_id=message["operation_id"])
        if method == "workflow.list":
            statuses = set(params.get("statuses", [])) or None
            return {"items": await self.supervisor.list(statuses), "next_cursor": None}
        if method == "workflow.get":
            snapshot = await self.supervisor.get(params["workflow_id"])
            return {"snapshot": snapshot, "timeline": self.supervisor.registry.timeline(params["workflow_id"], params.get("timeline_limit", 200)), "attempt_history": []}
        if method == "workflow.clear":
            return await self.supervisor.clear(params, operation_id=message["operation_id"])
        if method == "workflow.control":
            before = await self.supervisor.get(params["workflow_id"])
            result = await self.supervisor.control(params, operation_id=message["operation_id"])
            if params["action"] == "cancel" and before["status"] == "waiting_for_secret":
                self.secret_provider.cancel_attempt(params["workflow_id"], params["expected_attempt_id"])
            return result
        if method == "workflow.retry":
            return await self.supervisor.retry(params, operation_id=message["operation_id"])
        if method == "artifact.register_revision":
            return await self.supervisor.register_revision(params, operation_id=message["operation_id"])
        if method == "secret.provide":
            return await self.secret_provider.grant(params)
        if method == "secret.reject":
            return await self.secret_provider.reject(params)
        if method == "runtime.shutdown":
            active_workflow_ids = [item["workflow_id"] for item in self.supervisor.registry.active_snapshots()]
            await self.supervisor.shutdown(interrupt=params.get("mode") == "interrupt")
            self.stopping = True
            return {"state": "interrupting" if params.get("mode") == "interrupt" else "draining", "active_workflow_ids": active_workflow_ids}
        raise ValueError(f"UNSUPPORTED_METHOD: {method}")

    async def _respond(self, request_id: str, *, ok: bool, result: Any = None, error: dict[str, Any] | None = None, operation_id: str | None = None) -> None:
        raw = encode_response(request_id, ok=ok, result=result, error=error, operation_id=operation_id)
        async with self._stdout_lock:
            sys.stdout.buffer.write(raw)
            sys.stdout.buffer.flush()

    async def _emit_event(self, payload: dict[str, Any]) -> None:
        if self._defer_events:
            self._deferred_events.append(payload)
            return
        raw = encode_event(payload)
        async with self._stdout_lock:
            sys.stdout.buffer.write(raw)
            sys.stdout.buffer.flush()

    async def _flush_deferred_events(self) -> None:
        self._defer_events = False
        pending = self._deferred_events
        self._deferred_events = []
        for payload in pending:
            await self._emit_event(payload)


def capabilities(*, requested_pipeline_mode: str = "auto", resolved_pipeline_mode: str | None = None) -> dict[str, Any]:
    readiness = _model_readiness()
    return {
        "methods": [
            "runtime.capabilities",
            "prompt.preview",
            "workflow.submit",
            "workflow.resummarize",
            "workflow.list",
            "workflow.get",
            "workflow.clear",
            "workflow.control",
            "workflow.retry",
            "artifact.register_revision",
            "secret.provide",
            "secret.reject",
            "runtime.shutdown",
        ],
        "pipeline_profiles": ["pyannote_qwen3_asr", "cloud_asr"],
        "max_inflight_workflows": 3,
        "event_recovery": "snapshot_reconcile",
        "secret_transport": "ephemeral_grant",
        "max_message_bytes": 1048576,
        "pipeline_mode": {
            "requested": requested_pipeline_mode,
            "resolved": resolved_pipeline_mode or resolve_pipeline_mode(requested_pipeline_mode),
        },
        "model_readiness": readiness,
    }


def _model_readiness() -> dict[str, Any]:
    try:
        from app.runtime.env import environment_snapshot

        snapshot = environment_snapshot()
        models = snapshot.get("models", {})
        optional = snapshot.get("optional_modules", {})
        return {
            "qwen": {
                "model_exists": bool(models.get("qwen3_asr_1_7b", {}).get("exists")),
                "runtime_ready": bool(optional.get("qwen_asr")),
            },
            "pyannote": {
                "model_exists": bool(models.get("pyannote_speaker_diarization", {}).get("exists")),
                "runtime_ready": bool(optional.get("torch") and optional.get("pyannote.audio")),
            },
        }
    except Exception as exc:
        return {"error": str(exc)}


def resolve_pipeline_mode(requested: str) -> str:
    """Resolve the safe v2 default without hiding an explicit operator choice.

    ``auto`` selects production when the configured default Qwen + Pyannote
    runtime dependencies are present. A missing optional dependency or
    model keeps the desktop usable for UI/recovery testing, while explicit
    ``production`` still fails loudly when the operator requests it.
    """
    if requested in {"fake", "production"}:
        return requested
    if requested != "auto":
        raise ValueError(f"unsupported pipeline mode: {requested}")
    try:
        from app.runtime.env import environment_snapshot

        snapshot = environment_snapshot()
        qwen = snapshot["models"]["qwen3_asr_1_7b"]
        pyannote = snapshot["models"]["pyannote_speaker_diarization"]
        optional = snapshot["optional_modules"]
        torch_runtime = snapshot.get("torch_runtime")
        torch_ready = (
            bool(torch_runtime.get("available"))
            if isinstance(torch_runtime, dict)
            else bool(optional.get("torch"))
        )
        native_ready = (
            bool(qwen.get("exists"))
            and bool(pyannote.get("exists"))
            and torch_ready
            and bool(optional.get("qwen_asr"))
            and bool(optional.get("pyannote.audio"))
            and importlib.util.find_spec("soundfile") is not None
        )
    except Exception:
        native_ready = False
    return "production" if native_ready else "fake"


def _prompt_preview(params: dict[str, Any]) -> dict[str, Any]:
    prompt_input = params.get("prompt_input", {})
    profile = str(params.get("pipeline_profile", "pyannote_qwen3_asr"))
    parts = ["请准确转写音频内容，保留原意、专有名词和自然段落，不要添加音频中不存在的信息。"]
    if prompt_input.get("recording_background"):
        parts.append(f"录音背景：\n{prompt_input['recording_background']}")
    if prompt_input.get("hotwords"):
        parts.append("热词提示：" + "、".join(str(word) for word in prompt_input["hotwords"]))
    if prompt_input.get("extra_instruction"):
        parts.append(str(prompt_input["extra_instruction"]).strip())
    compiled_text = "\n\n".join(parts)
    import hashlib

    return {
        "compiler_id": "qwen-prompt",
        "compiler_version": 1,
        "base_template_version": "qwen-segment-v1",
        "compiled_text": compiled_text,
        "sha256": hashlib.sha256(compiled_text.encode("utf-8")).hexdigest(),
        "warnings": [],
    }


def _error_code(error: Exception) -> str:
    explicit_code = getattr(error, "code", None)
    if isinstance(explicit_code, str) and explicit_code:
        return explicit_code
    message = str(error)
    for code in ("STALE_ATTEMPT", "SEQUENCE_CONFLICT", "INVALID_TRANSITION", "CONTROL_NOT_SUPPORTED", "WORKFLOW_NOT_TERMINAL", "NOT_FOUND", "CREDENTIAL_REJECTED", "CREDENTIAL_TIMEOUT", "CREDENTIAL_REQUIRED", "SOURCE_NOT_FOUND", "SOURCE_UNREADABLE", "SOURCE_CHANGED", "OUTPUT_CONFLICT", "SUMMARY_INPUT_TOO_LARGE", "SUMMARY_RESULT_UNKNOWN", "MODEL_SNAPSHOT_MISMATCH", "RUNTIME_KEY_MISMATCH", "CLOUD_PROFILE_REQUIRED", "UNSUPPORTED_PIPELINE_PROFILE"):
        if code in message:
            return code
    return "INTERNAL"


def _production_startup_error(error: Exception) -> dict[str, Any]:
    dependency = getattr(error, "name", None) or "the native inference runtime"
    return {
        "code": "DEPENDENCY_MISSING" if isinstance(error, ImportError) else "RUNTIME_INIT_FAILED",
        "message": f"Local ASR production runtime cannot start: {dependency}",
        "retryable": False,
        "field_errors": [],
        "details": {
            "dependency": dependency,
            "hint": "Install the worker's inference dependencies in the configured Python runtime and restart the desktop app.",
        },
        "diagnostic_id": "diag-v2-missing-dependency",
    }


def run_v2_stdio(*, pipeline_mode: str = "auto") -> int:
    return asyncio.run(V2StdioServer(pipeline_mode=pipeline_mode).run())
