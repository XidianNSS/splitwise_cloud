"""Release both runtimes belonging to a completed schedule task."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import Device, EdgeSession, RuntimeBinding, RuntimeSlot, ScheduleTask
from app.services.prometheus_metrics import record_runtime_memory_release
from app.services.runtime_control_service import (
    INCOMPLETE_MANUAL_RELEASE,
    fetch_runtime_state,
    request_runtime_unload,
)
from app.services.runtime_dispatcher import extract_ip
from app.services.runtime_state_transition_service import (
    RuntimeAllocationIdentity,
    RuntimeSlotSnapshot,
    RuntimeTransitionConflict,
    transition_runtime_binding,
    transition_runtime_slot,
)
from app.services.schedule_orchestrator import get_schedule_effect_lock, promote_waiting_loading_task

logger = logging.getLogger(__name__)


def _check_runtime_states(states: list[dict], task_id: str) -> None:
    for state in states:
        if "pending_request_count" not in state:
            raise HTTPException(status_code=503, detail="边云运行时尚未更新手动释放功能")
        if state.get("draining") or state.get("active_request_count") or state["pending_request_count"]:
            raise HTTPException(status_code=409, detail="仍有推理请求，请等待完成后再释放模型")
        if state.get("task_id") == task_id:
            continue
        if not state.get("task_id") and not state.get("ready") and not state.get("model_type"):
            continue  # The same release may have already unloaded this side.
        raise HTTPException(status_code=409, detail="模型仍在加载或节点任务已变化，请刷新后重试")


async def release_session_model(db: Session, *, user_id: str, session_id: str, task_id: str) -> str:
    async with get_schedule_effect_lock(session_id):
        try:
            result = await _release_locked(db, user_id=user_id, session_id=session_id, task_id=task_id)
        except RuntimeTransitionConflict as exc:
            raise HTTPException(status_code=409, detail="模型分配状态已变化，请刷新后重试") from exc

    try:
        await promote_waiting_loading_task()
    except Exception:
        logger.exception("Could not advance the loading queue after task %s was released", task_id)
    return result


async def reclaim_idle_models(db: Session) -> int:
    """Use runtime activity rather than web session heartbeats."""
    if settings.MODEL_IDLE_SECONDS <= 0:
        return 0
    rows = db.query(RuntimeSlot.owner_session_id, RuntimeSlot.task_id).filter(
        RuntimeSlot.role == "edge", RuntimeSlot.slot_state == "bound",
        RuntimeSlot.task_id.isnot(None), RuntimeSlot.owner_session_id.isnot(None),
    ).all()
    released = 0
    for session_id, task_id in rows:
        db.rollback()
        async with get_schedule_effect_lock(session_id):
            task = db.get(ScheduleTask, task_id)
            if task is None or task.status != "completed":
                continue
            waiting = db.query(ScheduleTask.task_id).filter(
                ScheduleTask.queue_status == "waiting_cloud_slot", ScheduleTask.status == "accepted",
                ScheduleTask.edge_session_id != session_id,
            ).first()
            seconds = settings.MODEL_IDLE_SECONDS
            if waiting and settings.MODEL_IDLE_WAITING_SECONDS > 0:
                seconds = min(seconds, settings.MODEL_IDLE_WAITING_SECONDS)
            cutoff = datetime.utcnow() - timedelta(seconds=seconds)
            if not task.updated_at or task.updated_at > cutoff:
                continue
            try:
                result = await _release_locked(
                    db, user_id=task.openwebui_user_id, session_id=session_id, task_id=task_id,
                    idle_before=cutoff.replace(tzinfo=timezone.utc).timestamp(),
                )
                if result == "released":
                    logger.info("Released idle model task=%s idle_limit=%s", task_id, seconds)
                    released += 1
            except HTTPException as exc:
                db.rollback()
                if exc.status_code not in (403, 409):
                    logger.warning("Idle model release deferred for %s: %s", task_id, exc.detail)
    return released


async def _release_locked(db: Session, *, user_id: str, session_id: str, task_id: str,
                          idle_before: float | None = None) -> str:
    db.rollback()
    session = db.query(EdgeSession).filter(EdgeSession.session_id == session_id).first()
    if (
        session is None or session.status != "active" or session.openwebui_user_id != user_id
        or session.lease_expires_at <= datetime.utcnow()
    ):
        raise HTTPException(status_code=403, detail="协同会话已失效")
    task = db.get(ScheduleTask, task_id)
    if task is None or task.openwebui_user_id != user_id or task.edge_session_id != session_id:
        raise HTTPException(status_code=404, detail="未找到当前会话的调度任务")
    binding = db.get(RuntimeBinding, task.runtime_binding_id) if task.runtime_binding_id else None
    if binding is None or binding.session_id != session_id or binding.task_id != task_id:
        raise HTTPException(status_code=409, detail="调度任务缺少有效的边云资源绑定")
    slots = [db.get(RuntimeSlot, slot_id) if slot_id else None for slot_id in (binding.edge_slot_id, binding.cloud_slot_id)]
    identity = RuntimeAllocationIdentity(session_id, binding.binding_id, task_id)
    owned = [slot for slot in slots if slot and RuntimeAllocationIdentity.from_slot(slot) == identity]
    if binding.status == "released" and not owned:
        return "already_released"
    if task.status != "completed":
        raise HTTPException(status_code=409, detail="请在模型加载完成后释放")
    if binding.status != "binding" or [slot.role for slot in owned] != ["edge", "cloud"]:
        raise HTTPException(status_code=409, detail="这组边云资源已变更，请刷新模型状态")
    if (
        db.query(ScheduleTask.task_id)
        .filter(ScheduleTask.edge_session_id == session_id, ScheduleTask.status.in_(["accepted", "running"]))
        .first()
    ):
        raise HTTPException(status_code=409, detail="当前会话正在准备模型，请等待完成后再释放")
    snapshots = [RuntimeSlotSnapshot.from_slot(slot) for slot in owned]
    if any(
        slot.slot_state != "bound"
        or (slot.model_state not in {"ready", "empty"} and slot.last_error != INCOMPLETE_MANUAL_RELEASE)
        for slot in owned
    ):
        raise HTTPException(status_code=409, detail="边云模型状态正在变化，请稍后重试")

    device_values = db.query(Device.value).filter(
        Device.id.in_((session.edge_device_id, session.cloud_device_id))
    ).all()
    device_ips = [ip for (value,) in device_values if (ip := extract_ip(value))]

    try:
        states = await asyncio.gather(*(fetch_runtime_state(slot) for slot in owned))
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        logger.warning("Runtime state probe failed for manual release %s: %s", task_id, exc)
        raise HTTPException(status_code=503, detail="暂时无法确认两端状态，请稍后重试") from exc
    _check_runtime_states(states, task_id)
    if idle_before is not None and any((state.get("last_used_at") or 0) > idle_before for state in states):
        return "recently_used"
    db.refresh(session)
    if session.status != "active" or session.lease_expires_at <= datetime.utcnow():
        raise HTTPException(status_code=409, detail="协同会话已过期，请重新初始化")

    for slot, snapshot in zip(owned, snapshots, strict=True):
        transition_runtime_slot(
            db, slot, expected=snapshot, slot_state="unloading", model_state="draining",
            last_error=INCOMPLETE_MANUAL_RELEASE, commit=False,
        )
    db.commit()

    unloaded: set[str] = set()
    try:
        # Stop new edge prefill before releasing Cloud. Cloud still guards its
        # own active streams and the gap between finalize-prefill and decode.
        for slot in owned:
            reply = await request_runtime_unload(
                slot, reason="manual model release", expected_task_id=task_id,
                **({"idle_before": idle_before} if idle_before is not None else {}),
            )
            if reply.get("unloaded") is not True or reply.get("task_id") != task_id:
                raise RuntimeError("runtime did not confirm the requested task release")
            unloaded.add(slot.slot_id)
        for slot in owned:
            now = datetime.utcnow()
            transition_runtime_slot(
                db, slot, expected_allocation=identity, commit=False,
                slot_state="free", model_state="empty", owner_session_id=None, owner_binding_id=None,
                task_id=None, model_type=None, active_request_count=0, integrity_status="unknown",
                confirmation_status="none", idle_deadline=None, last_error=None, last_used_at=now,
                process_idle_deadline=(
                    now + timedelta(seconds=settings.CLOUD_SLOT_PROCESS_IDLE_TIMEOUT_SECONDS)
                    if slot.spawned_by_scheduler else None
                ),
            )
        transition_runtime_binding(db, binding, status="released", commit=False)
        db.commit()
    except BaseException as exc:
        db.rollback()
        for slot, snapshot in zip(owned, snapshots, strict=True):
            db.refresh(slot)
            if RuntimeAllocationIdentity.from_slot(slot) == identity and slot.slot_state == "unloading":
                transition_runtime_slot(
                    db, slot, expected_allocation=identity, commit=False, slot_state="bound",
                    model_state="empty" if slot.slot_id in unloaded else snapshot.model_state,
                )
        db.commit()
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 409:
            raise HTTPException(status_code=409, detail="节点仍有推理请求或任务正在变化，请稍后重试") from exc
        if isinstance(exc, (httpx.HTTPError, ValueError, RuntimeError)) and not isinstance(exc, RuntimeTransitionConflict):
            logger.warning("Incomplete manual release for task %s: %s", task_id, exc)
            raise HTTPException(status_code=503, detail="未能确认两端均已释放，请重试") from exc
        raise
    record_runtime_memory_release(device_ips)
    return "released"
