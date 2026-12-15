"""Controller runtime: one container guest per execution, models only through the bound local gateway."""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from documents.model_access import ModelUnavailable

from agent.client import DeepError, ModelNotStarted
from agent.core_program import CoreRuntime
from agent.execution.budget import TASK_SECONDS
from agent.execution.isolation import ContainerRuntime, RuntimeConfig, local_gateway


@contextmanager
def _queued(slot, context):
    deadline = time.monotonic() + TASK_SECONDS
    while True:
        context.raise_if_cancelled()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DeepError("deep_timeout")
        if slot.acquire(timeout=min(remaining, 0.1)):
            break
    try:
        context.raise_if_cancelled()
        yield
    finally:
        slot.release()


@contextmanager
def runtime_from_env(
    settings,
    objects,
    *,
    model_access_for_request=None,
    model_identity_for_request=None,
    snapshot_for_request=None,
    suite_for_revision=None,
    model_call_log_for_request=None,
    checkpoints_for_request=None,
):
    """``model_call_log_for_request(spec)`` keeps the execution's model call records (#360); without it none are kept."""
    if os.environ.get("PPAP_DEEP_RUNTIME", "") != "container-only":
        raise ValueError("PPAP_DEEP_RUNTIME must explicitly select container-only")
    profile = os.environ.get("PPAP_DEEP_SANDBOX_PROFILE", "")
    if profile not in {"off", "ppap"}:
        raise ValueError("PPAP_DEEP_SANDBOX_PROFILE must explicitly select off or ppap")
    state = Path("/run/ppap-isolation")
    policy = settings.deep_execution_policy()
    if policy.sandbox_profile != profile:
        raise ValueError("Deep runtime profile differs from the configured execution policy")
    slot = threading.Lock()

    def unavailable():
        raise ModelUnavailable()

    # This inert default cannot send: every production grant requires a host
    # binding. Neither global endpoint nor active user is rebound between jobs.
    with local_gateway(
        state / "gateway.sock",
        upstream="https://unconfigured.invalid",
        model="unconfigured",
        provider_key=unavailable,
        require_binding=True,
    ) as gateway:
        config = RuntimeConfig(state=state, gateway_socket=gateway.socket_path, gateway_host="127.0.0.1", **policy.model_dump())
        bootstrap = ContainerRuntime(config)
        bootstrap.recover()

        class TenantModelRuntime:
            def ready(self):
                return bootstrap.ready()

            def execute(self, spec, files, *, context):
                log = None
                if spec is not None and model_call_log_for_request is not None:
                    try:
                        log = model_call_log_for_request(spec)
                    except Exception:  # noqa: BLE001 - records are kept beside the audit, never in its way
                        log = None
                if log is not None:
                    # Requests the gateway records itself serve the task the guest last reported.
                    forward = context.on_progress

                    def on_progress(state):
                        log.progress(state)
                        forward(state)

                    context.on_progress = on_progress
                try:
                    return self._invoke(spec, context, lambda semantic, runtime: semantic.execute(spec, files, context=context), log)
                finally:
                    if log is not None:
                        log.close()

            def _invoke(self, spec, context, operation, log=None):
                with _queued(slot, context):
                    if bootstrap.degraded:
                        raise DeepError("deep_runtime_unavailable")
                    expected = dict(spec.model_identity) if spec is not None else None

                    def resolve_access(purpose):
                        # The product callback returns the model for this use only while
                        # the tenant's selection still equals the frozen identity.
                        if spec is None or model_access_for_request is None:
                            raise ModelUnavailable()
                        return model_access_for_request(spec, purpose)

                    runtime = None
                    try:
                        # Metadata reads do not require a key. Pure native work
                        # remains available, but queued configuration changes do
                        # not silently alter an already accepted operation.
                        if spec is not None:
                            try:
                                if model_identity_for_request is None or model_identity_for_request(spec) != expected:
                                    raise ModelUnavailable()
                            except ModelUnavailable:
                                # Dispatch may already be persisted, but no
                                # guest or provider request has started here.
                                raise ModelNotStarted() from None
                        selected = settings.deep_execution_policy(expected)
                        checkpoints = checkpoints_for_request(spec) if spec is not None and checkpoints_for_request else None
                        runtime = ContainerRuntime(
                            RuntimeConfig(state=state, gateway_socket=gateway.socket_path, gateway_host="127.0.0.1", **selected.model_dump()),
                            model_grant_binding=lambda execution_id: gateway.http.grants.bind(execution_id, expected or {}, resolve_access, log, checkpoints),
                            checkpoints=checkpoints,
                        )
                        semantic = CoreRuntime(runtime, snapshot_for_request, suite_for_revision, objects=objects, checkpoints=checkpoints)
                        return operation(semantic, runtime)
                    except ModelUnavailable:
                        raise DeepError("model_unavailable") from None
                    finally:
                        # Leases retain their own resolver, identity and upstream
                        # connection even if a late HTTP handler is still draining.
                        gateway.http.grants.revoke_all()
                        if runtime is not None and runtime.degraded:
                            bootstrap.degraded = True

        yield TenantModelRuntime()
