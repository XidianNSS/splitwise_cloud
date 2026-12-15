from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from datetime import datetime, timedelta

import httpx
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import EdgeSession, RuntimeBinding, RuntimeSlot, ScheduleTask
from app.services.decode_server_process_manager import inspect_slot_process, stop_slot_process
from app.services.managed_cloud_slot_cleanup_service import clear_slot_ownership, stop_and_clear_managed_cloud_slot
from app.services.model_registry import canonicalize_model_type
from app.services.runtime_control_service import fetch_runtime_state, unload_runtime_slot
from app.services.runtime_state_transition_service import (
    transition_runtime_binding,
    transition_runtime_slot,
)
from app.services.schedule_orchestrator import get_schedule_effect_lock


logger = logging.getLogger("RuntimeSlotReconcileService")

_ACTIVE_TASK_STATUSES = {"accepted", "running"}
_ACTIVE_TASK_PHASES = {"strategy", "loading", "completed"}
_FINISHED_SESSION_STATUSES = {"closed", "expired"}
_FINISHED_BINDING_STATUSES = {"released"}
_FINISHED_TASK_STATUSES = {"failed", "completed"}


def _release_grace_deadline() -> datetime | None:
    if settings.RUNTIME_RELEASE_GRACE_SECONDS <= 0:
        return None
    return datetime.utcnow() + timedelta(seconds=settings.RUNTIME_RELEASE_GRACE_SECONDS)


def _release_grace_active(slot: RuntimeSlot) -> bool:
    return slot.idle_deadline is not None and slot.idle_deadline > datetime.utcnow()


def _protect_ready_released_slot(
    db: Session,
    slot: RuntimeSlot,
    *,
    active_request_count: int,
    runtime_model_type: str | None,
    runtime_task_id: str | None,
) -> RuntimeSlot | None:
    if settings.RUNTIME_RELEASE_GRACE_SECONDS <= 0:
        return None
    if slot.idle_deadline is not None and not _release_grace_active(slot):
        return None
    deadline = slot.idle_deadline or _release_grace_deadline()
    if deadline is None:
        return None
    return transition_runtime_slot(
        db,
        slot,
        process_state="running",
        slot_state="retained",
        model_state="ready",
        active_request_count=active_request_count,
        model_type=runtime_model_type or slot.model_type,
        owner_session_id=None,
        owner_binding_id=None,
        task_id=None,
        integrity_status="healthy",
        confirmation_status="passed",
        idle_deadline=deadline,
        process_idle_deadline=None,
        last_used_at=datetime.utcnow(),
    )


def _get_session(db: Session, session_id: str | None) -> EdgeSession | None:
    if not session_id:
        return None
    return db.query(EdgeSession).filter(EdgeSession.session_id == session_id).first()


def _get_binding(db: Session, binding_id: str | None) -> RuntimeBinding | None:
    if not binding_id:
        return None
    return db.query(RuntimeBinding).filter(RuntimeBinding.binding_id == binding_id).first()


def _get_task(db: Session, task_id: str | None) -> ScheduleTask | None:
    if not task_id:
        return None
    return db.query(ScheduleTask).filter(ScheduleTask.task_id == task_id).first()


def _task_is_active(task: ScheduleTask | None) -> bool:
    if task is None:
        return False
    if task.status not in _ACTIVE_TASK_STATUSES:
        return False
    return task.phase in _ACTIVE_TASK_PHASES


def _slot_is_active_loading(slot: RuntimeSlot, task: ScheduleTask | None) -> bool:
    if slot.slot_state != 'bound':
        return False
    if slot.model_state != 'loading':
        return False
    return _task_is_active(task)


async def _edge_runtime_route_has_ready_cloud_peer(
    db: Session,
    slot: RuntimeSlot,
    state: dict,
    *,
    runtime_model_type: str | None,
) -> bool:
    """Return whether a retained Edge route still points to a ready Cloud peer."""
    if slot.role != "edge":
        return True
    runtime_route = state.get("runtime_route")
    if not isinstance(runtime_route, dict):
        return False
    cloud_slot_id = str(runtime_route.get("cloud_slot_id") or "").strip()
    if not cloud_slot_id:
        return False

    cloud_slot = (
        db.query(RuntimeSlot)
        .filter(RuntimeSlot.slot_id == cloud_slot_id)
        .first()
    )
    if cloud_slot is None or cloud_slot.role != "cloud":
        return False

    route_control_url = str(runtime_route.get("cloud_control_url") or "").strip()
    route_grpc_target = str(
        runtime_route.get("cloud_decode_grpc_target") or ""
    ).strip()
    if not route_control_url or not cloud_slot.control_url:
        return False
    if route_control_url != cloud_slot.control_url:
        return False
    if not route_grpc_target or not cloud_slot.grpc_target:
        return False
    if route_grpc_target != cloud_slot.grpc_target:
        return False

    try:
        cloud_state = await fetch_runtime_state(cloud_slot)
    except Exception:
        return False

    cloud_ready = bool(cloud_state.get("ready"))
    cloud_draining = bool(cloud_state.get("draining"))
    cloud_model_type = cloud_state.get("model_type")
    cloud_task_id = cloud_state.get("task_id")
    runtime_task_id = state.get("task_id")
    if not cloud_ready or cloud_draining:
        return False
    if not runtime_model_type or not cloud_model_type:
        return False
    if canonicalize_model_type(runtime_model_type) != canonicalize_model_type(cloud_model_type):
        return False
    if not runtime_task_id or not cloud_task_id or runtime_task_id != cloud_task_id:
        return False
    return True


def _clear_slot_ownership(db: Session, slot: RuntimeSlot, *, process_state: str | None = None) -> RuntimeSlot:
    if slot.role == 'cloud' and bool(getattr(slot, 'spawned_by_scheduler', 0)) and process_state == 'stopped':
        cleared_slot, _ = stop_and_clear_managed_cloud_slot(db, slot)
        return cleared_slot
    return clear_slot_ownership(db, slot, process_state=process_state)


def _mark_task_failed_if_active(db: Session, task: ScheduleTask | None, message: str) -> None:
    if task is None or not _task_is_active(task):
        return
    task.status = 'failed'
    task.error_detail = message
    task.message = message
    task.queue_status = 'done'
    task.queue_position = 0
    task.updated_at = datetime.utcnow()
    db.add(task)


def _release_binding(db: Session, binding: RuntimeBinding | None) -> None:
    if binding is None:
        return
    if binding.status not in _FINISHED_BINDING_STATUSES:
        transition_runtime_binding(
            db,
            binding,
            status="released",
            commit=False,
        )


def _startup_deadline_active(slot: RuntimeSlot) -> bool:
    return slot.startup_deadline is not None and slot.startup_deadline > datetime.utcnow()


def _recover_expired_cloud_startup(
    db: Session,
    slot: RuntimeSlot,
    binding: RuntimeBinding | None,
    task: ScheduleTask | None,
    message: str,
) -> RuntimeSlot:
    expected_pid = slot.process_pid
    if expected_pid is not None:
        stop_slot_process(slot.slot_id, process_pid=expected_pid)
    now = datetime.utcnow()
    failure_count = int(slot.startup_failure_count or 0) + 1
    delay = min(
        settings.CLOUD_SLOT_STARTUP_BACKOFF_BASE_SECONDS * (2 ** max(0, failure_count - 1)),
        settings.CLOUD_SLOT_STARTUP_BACKOFF_MAX_SECONDS,
    )
    if binding is not None and binding.cloud_slot_id == slot.slot_id:
        transition_runtime_binding(
            db,
            binding,
            cloud_slot_id=None,
            status="pending",
            commit=False,
        )
    if task is not None and _task_is_active(task):
        task.status = "accepted"
        task.phase = "loading"
        task.queue_status = "waiting_cloud_slot"
        task.queue_position = 0
        task.cloud_slot_id = None
        task.allocated_cloud_slot_id = None
        task.spawned_cloud_slot = None
        task.edge_status = "waiting"
        task.cloud_status = "waiting"
        task.message = message
        task.edge_message = "等待可用的边端 runtime slot"
        task.cloud_message = "cloud slot 启动失败，等待退避后重试"
        task.updated_at = now
        db.add(task)
    slot = transition_runtime_slot(
        db,
        slot,
        process_state="stopped",
        slot_state="free",
        model_state="empty",
        owner_session_id=None,
        owner_binding_id=None,
        model_type=None,
        task_id=None,
        process_pid=None,
        control_url=None,
        grpc_target=None,
        startup_deadline=None,
        startup_failure_count=failure_count,
        retry_after=now + timedelta(seconds=delay),
        last_error=message[:2000],
        confirmation_status="none",
        last_used_at=now,
    )
    db.commit()
    return slot


async def _reconcile_spawned_cloud_slot(db: Session, slot: RuntimeSlot) -> RuntimeSlot:
    session = _get_session(db, slot.owner_session_id)
    binding = _get_binding(db, slot.owner_binding_id)
    task = _get_task(db, slot.task_id)
    has_owner_binding = bool(slot.owner_binding_id)
    has_owner_session = bool(slot.owner_session_id)

    binding_released = has_owner_binding and (
        binding is None or binding.status in _FINISHED_BINDING_STATUSES
    )
    session_finished = has_owner_session and (
        session is None or session.status in _FINISHED_SESSION_STATUSES
    )
    task_active = _task_is_active(task)
    slot_active_loading = _slot_is_active_loading(slot, task)
    task_finished = task is not None and task.status in _FINISHED_TASK_STATUSES
    process_alive = inspect_slot_process(slot.slot_id) is not None
    if not process_alive and slot.process_pid:
        try:
            import os
            os.kill(slot.process_pid, 0)
        except OSError:
            process_alive = False
        else:
            process_alive = True

    startup_loading = slot.process_state == "starting" and slot_active_loading
    if startup_loading and slot.startup_deadline is None:
        return transition_runtime_slot(
            db,
            slot,
            startup_deadline=datetime.utcnow() + timedelta(seconds=settings.CLOUD_SLOT_STARTUP_TIMEOUT_SECONDS),
            last_used_at=datetime.utcnow(),
        )
    if startup_loading and _startup_deadline_active(slot):
        return slot
    if startup_loading:
        return _recover_expired_cloud_startup(
            db,
            slot,
            binding,
            task,
            f"cloud slot {slot.slot_id} 启动超过 {settings.CLOUD_SLOT_STARTUP_TIMEOUT_SECONDS:g} 秒，已退避重试",
        )

    if not process_alive:
        if slot_active_loading:
            return transition_runtime_slot(
                db,
                slot,
                process_state='starting',
                slot_state='bound',
                model_state='loading',
                last_used_at=datetime.utcnow(),
            )
        if task_active:
            _mark_task_failed_if_active(db, task, f'cloud slot {slot.slot_id} 进程已丢失，任务已失败')
        if binding is not None:
            _release_binding(db, binding)
        return _clear_slot_ownership(db, slot, process_state='stopped')

    base_url = slot.control_url.removesuffix('/load_strategy') if slot.control_url else ''
    health_ok = False
    if base_url:
        try:
            async with httpx.AsyncClient(timeout=3.0, trust_env=False) as client:
                response = await client.get(f'{base_url}/health')
                response.raise_for_status()
            health_ok = True
        except httpx.HTTPError:
            health_ok = False

    if not health_ok:
        if slot_active_loading:
            return transition_runtime_slot(
                db,
                slot,
                process_state='starting',
                slot_state='bound',
                model_state='loading',
                last_used_at=datetime.utcnow(),
            )
        if task_active:
            _mark_task_failed_if_active(db, task, f'cloud slot {slot.slot_id} 健康检查失败，任务已失败')
        if binding is not None:
            _release_binding(db, binding)
        cleared_slot, stopped_ok = stop_and_clear_managed_cloud_slot(db, slot)
        if stopped_ok:
            return cleared_slot
        return cleared_slot

    try:
        state = await fetch_runtime_state(slot)
    except Exception:
        if slot_active_loading:
            return transition_runtime_slot(
                db,
                slot,
                process_state='starting',
                slot_state='bound',
                model_state='loading',
                last_used_at=datetime.utcnow(),
            )
        return transition_runtime_slot(
            db,
            slot,
            process_state='failed',
            slot_state='needs_reconcile',
            model_state='failed',
            last_used_at=datetime.utcnow(),
        )

    if state.get('pending_request_count') or state.get('draining'):
        return slot
    active_request_count = int(state.get('active_request_count') or 0)
    ready = bool(state.get('ready'))
    draining = bool(state.get('draining'))
    runtime_model_type = state.get('model_type')
    runtime_task_id = state.get('task_id')

    # backend 托管的 warm cloud slot：
    # 进程已启动，但还没有绑定 session / binding / task，也还没加载模型。
    # 这种 slot 应该保持 running/free/empty，等待后续 /load_strategy，
    # 不能因为 owner 为空就被 reconcile 清理掉。
    if (
        bool(getattr(slot, "spawned_by_scheduler", 0))
        and slot.slot_state == "free"
        and not slot.owner_binding_id
        and not slot.owner_session_id
        and not slot.task_id
        and active_request_count == 0
        and not ready
        and not draining
        and not runtime_model_type
        and not runtime_task_id
    ):
        return transition_runtime_slot(
            db,
            slot,
            process_state="running",
            slot_state="free",
            model_state="empty",
            active_request_count=0,
            model_type=None,
            task_id=None,
            last_used_at=datetime.utcnow(),
        )

    if (
        bool(getattr(slot, "spawned_by_scheduler", 0))
        and not slot.owner_binding_id
        and not slot.owner_session_id
        and ready
        and active_request_count == 0
        and not draining
        and (runtime_model_type or runtime_task_id)
    ):
        protected_slot = _protect_ready_released_slot(
            db,
            slot,
            active_request_count=active_request_count,
            runtime_model_type=runtime_model_type,
            runtime_task_id=runtime_task_id,
        )
        if protected_slot is not None:
            return protected_slot
        try:
            await unload_runtime_slot(db, slot, **({"observed_task_id": runtime_task_id} if settings.TASK_SCOPED_UNLOAD else {}), reason=f'reconcile orphan retained slot {slot.slot_id}')
            return db.query(RuntimeSlot).filter(RuntimeSlot.slot_id == slot.slot_id).first()
        except Exception:
            return transition_runtime_slot(
                db,
                slot,
                process_state='failed',
                slot_state='needs_reconcile',
                model_state='failed',
                last_used_at=datetime.utcnow(),
            )

    if binding_released or session_finished:
        if ready and active_request_count == 0 and (runtime_model_type or runtime_task_id):
            if binding is not None:
                _release_binding(db, binding)
            protected_slot = _protect_ready_released_slot(
                db,
                slot,
                active_request_count=active_request_count,
                runtime_model_type=runtime_model_type,
                runtime_task_id=runtime_task_id,
            )
            if protected_slot is not None:
                return protected_slot
            try:
                await unload_runtime_slot(db, slot, **({"observed_task_id": runtime_task_id} if settings.TASK_SCOPED_UNLOAD else {}), reason=f'reconcile release for slot {slot.slot_id}')
                return db.query(RuntimeSlot).filter(RuntimeSlot.slot_id == slot.slot_id).first()
            except Exception:
                return transition_runtime_slot(
                    db,
                    slot,
                    process_state='failed',
                    slot_state='needs_reconcile',
                    model_state='failed',
                    last_used_at=datetime.utcnow(),
                )
        return _clear_slot_ownership(db, slot, process_state='stopped')
    if task_finished and active_request_count == 0 and not ready and not runtime_model_type and not runtime_task_id:
        return transition_runtime_slot(
            db,
            slot,
            process_state='running',
            slot_state='bound' if slot.owner_binding_id else 'free',
            model_state='empty',
            active_request_count=0,
            last_used_at=datetime.utcnow(),
        )
    if not ready and not runtime_model_type and active_request_count == 0 and not slot.owner_binding_id:
        return _clear_slot_ownership(db, slot, process_state='running')
    return transition_runtime_slot(
        db,
        slot,
        process_state='running',
        slot_state='bound' if slot.owner_binding_id else 'free',
        model_state='draining' if draining else ('ready' if ready else 'empty'),
        active_request_count=active_request_count,
        model_type=runtime_model_type or slot.model_type,
        task_id=runtime_task_id or slot.task_id,
        integrity_status='healthy' if ready else slot.integrity_status,
        confirmation_status='passed' if ready else slot.confirmation_status,
        last_used_at=datetime.utcnow(),
    )


def _poll_slot_snapshot(slot: RuntimeSlot) -> tuple:
    return tuple(getattr(slot, name) for name in (
        'owner_session_id', 'owner_binding_id', 'task_id', 'model_type',
        'slot_state', 'model_state', 'process_state', 'process_pid',
        'control_url', 'grpc_target', 'active_request_count',
        'integrity_status', 'confirmation_status', 'updated_at',
    ))


async def _reconcile_base_or_edge_slot(db: Session, slot: RuntimeSlot) -> RuntimeSlot:
    # Network I/O may overlap a new allocation or an in-progress checkpoint hash.
    snapshot = _poll_slot_snapshot(slot)
    try:
        state = await fetch_runtime_state(slot)
    except Exception:
        state = None
    db.refresh(slot)
    if snapshot != _poll_slot_snapshot(slot):
        return slot
    session = _get_session(db, slot.owner_session_id)
    binding = _get_binding(db, slot.owner_binding_id)
    task = _get_task(db, slot.task_id)
    for record in (session, binding, task):
        if record is not None:
            db.refresh(record)
    binding_released = binding is None or binding.status in _FINISHED_BINDING_STATUSES
    session_finished = session is None or session.status in _FINISHED_SESSION_STATUSES
    task_finished = task is not None and task.status in _FINISHED_TASK_STATUSES
    loading = _slot_is_active_loading(slot, task) and not binding_released and not session_finished
    if state is None:
        if loading:
            # The runtime's own load/confirmation deadline remains authoritative.
            return slot
        if binding_released or session_finished or task_finished:
            if binding is not None:
                _release_binding(db, binding)
            return _clear_slot_ownership(db, slot, process_state='failed')
        return transition_runtime_slot(
            db,
            slot,
            process_state='failed',
            slot_state='needs_reconcile',
            model_state='failed',
            last_used_at=datetime.utcnow(),
        )
    if loading and (not state.get('ready') or state.get('task_id') != slot.task_id):
        # A reply from the previously resident model cannot own the new task.
        return slot

    if state.get('pending_request_count') or state.get('draining'):
        return slot
    active_request_count = int(state.get('active_request_count') or 0)
    ready = bool(state.get('ready'))
    draining = bool(state.get('draining'))
    runtime_model_type = state.get('model_type')
    runtime_task_id = state.get('task_id')

    if binding_released or session_finished:
        if ready and active_request_count == 0 and (runtime_model_type or runtime_task_id):
            ready_cloud_peer = await _edge_runtime_route_has_ready_cloud_peer(
                db,
                slot,
                state,
                runtime_model_type=runtime_model_type,
            )
            if binding is not None:
                _release_binding(db, binding)
            if ready_cloud_peer:
                protected_slot = _protect_ready_released_slot(
                    db,
                    slot,
                    active_request_count=active_request_count,
                    runtime_model_type=runtime_model_type,
                    runtime_task_id=runtime_task_id,
                )
                if protected_slot is not None:
                    return protected_slot
            try:
                await unload_runtime_slot(db, slot, **({"observed_task_id": runtime_task_id} if settings.TASK_SCOPED_UNLOAD else {}), reason=f'reconcile release for slot {slot.slot_id}')
                refreshed = db.query(RuntimeSlot).filter(RuntimeSlot.slot_id == slot.slot_id).first()
                return transition_runtime_slot(
                    db,
                    refreshed,
                    process_state='running',
                    last_used_at=datetime.utcnow(),
                )
            except Exception:
                return transition_runtime_slot(
                    db,
                    slot,
                    process_state='failed',
                    slot_state='needs_reconcile',
                    model_state='failed',
                    last_used_at=datetime.utcnow(),
                )
        return transition_runtime_slot(
            db,
            slot,
            process_state='running',
            slot_state='free',
            model_state='empty',
            owner_session_id=None,
            owner_binding_id=None,
            model_type=None,
            task_id=None,
            active_request_count=0,
            integrity_status='unknown',
            confirmation_status='none',
            last_used_at=datetime.utcnow(),
        )

    if not ready and not runtime_model_type and active_request_count == 0 and not slot.owner_binding_id:
        return transition_runtime_slot(
            db,
            slot,
            process_state='running',
            slot_state='free',
            model_state='empty',
            active_request_count=0,
            integrity_status='unknown',
            confirmation_status='none',
            last_used_at=datetime.utcnow(),
        )

    return transition_runtime_slot(
        db,
        slot,
        process_state='running',
        slot_state='bound' if slot.owner_binding_id else 'free',
        model_state='draining' if draining else ('ready' if ready else 'empty'),
        active_request_count=active_request_count,
        model_type=runtime_model_type or slot.model_type,
        task_id=runtime_task_id or slot.task_id,
        integrity_status='healthy' if ready else slot.integrity_status,
        confirmation_status='passed' if ready else slot.confirmation_status,
        last_used_at=datetime.utcnow(),
    )


async def reconcile_runtime_slot(db: Session, slot: RuntimeSlot) -> RuntimeSlot:
    owner = slot.owner_session_id
    if owner:
        lock = get_schedule_effect_lock(owner)
        if lock.locked():
            return slot
        async with lock:
            db.refresh(slot)
            if slot.owner_session_id != owner:
                return slot
            return await _reconcile_slot(db, slot)
    return await _reconcile_slot(db, slot)


async def _reconcile_slot(db: Session, slot: RuntimeSlot) -> RuntimeSlot:
    if slot.role == 'cloud' and bool(getattr(slot, 'spawned_by_scheduler', 0)):
        return await _reconcile_spawned_cloud_slot(db, slot)
    return await _reconcile_base_or_edge_slot(db, slot)


async def reconcile_all_runtime_slots(
    db: Session,
    *,
    failed_slots: list[dict[str, str]] | None = None,
) -> list[str]:
    """逐个对账 runtime slot，并隔离单个 slot 的意外异常。

    常见的 runtime 网络异常由 ``reconcile_runtime_slot`` 转换为明确的 slot
    状态。这里处理更外层的数据库、进程管理或实现异常，确保一个坏 slot
    不会阻止后续 slot 被检查。
    """
    slot_ids = [slot.slot_id for slot in db.query(RuntimeSlot).order_by(RuntimeSlot.slot_id.asc()).all()]
    reconciled: list[str] = []
    for slot_id in slot_ids:
        try:
            slot = db.query(RuntimeSlot).filter(RuntimeSlot.slot_id == slot_id).first()
            if slot is None:
                continue
            await reconcile_runtime_slot(db, slot)
            reconciled.append(slot_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            with suppress(Exception):
                db.rollback()
            error = f"{type(exc).__name__}: {exc}"[:512]
            if failed_slots is not None:
                failed_slots.append({"slot_id": slot_id, "error": error})
            logger.exception("runtime slot 对账失败，已跳过当前 slot: slot_id=%s", slot_id)
    return reconciled
