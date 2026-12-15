import sys
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.api.deps import get_current_openwebui_user_id, get_db
from app.api.v1.schedule import router
from app.models.models import Base, Device, EdgeSession, RuntimeBinding, RuntimeSlot, ScheduleTask
from app.services.startup_recovery_service import recover_runtime_ownership_on_startup


class ManualModelReleaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        patches = ExitStack()
        self.addCleanup(patches.close)
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        self.addCleanup(engine.dispose)
        self.db = Session(engine)
        self.addCleanup(self.db.close)

        expires = datetime.utcnow() + timedelta(hours=1)
        self.db.add_all([
            Device(id="edge", name="Edge", value="10.0.0.5:9001", device_type="edge"),
            Device(id="cloud", name="Cloud", value="10.0.0.6:9020", device_type="cloud"),
            EdgeSession(
                session_id="session", openwebui_user_id="alice", edge_device_id="edge",
                cloud_device_id="cloud", edge_ip="127.0.0.1", status="active",
                expires_at=expires, lease_expires_at=expires,
            ),
            ScheduleTask(
                task_id="task", openwebui_user_id="alice", edge_session_id="session",
                runtime_binding_id="binding", model_type="model", status="completed",
                phase="completed", queue_status="done",
            ),
            RuntimeBinding(
                binding_id="binding", session_id="session", task_id="task",
                edge_slot_id="edge", cloud_slot_id="cloud", status="binding",
            ),
            *[
                RuntimeSlot(
                    slot_id=role, role=role, process_state="running", slot_state="bound",
                    model_state="ready", owner_session_id="session", owner_binding_id="binding",
                    task_id="task", model_type="model",
                ) for role in ("edge", "cloud")
            ],
        ])
        self.db.commit()
        self.user_id = "alice"
        self.states = {
            role: dict(task_id="task", ready=True, model_type="model", draining=False,
                       active_request_count=0, pending_request_count=0)
            for role in ("edge", "cloud")
        }
        module = "app.services.manual_model_release"
        self.request = patches.enter_context(patch(
            f"{module}.request_runtime_unload", side_effect=self._unload,
        ))
        patches.enter_context(patch(
            f"{module}.fetch_runtime_state", side_effect=lambda slot: self.states[slot.role],
        ))
        self.promote = patches.enter_context(patch(f"{module}.promote_waiting_loading_task", new_callable=AsyncMock))
        self.record_release = patches.enter_context(patch(f"{module}.record_runtime_memory_release"))
        app = FastAPI()
        app.include_router(router)
        async def test_db():
            return self.db

        async def test_user():
            return self.user_id

        app.dependency_overrides[get_db] = test_db
        app.dependency_overrides[get_current_openwebui_user_id] = test_user
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
            headers={"Session-Id": "session"},
        )
        self.addAsyncCleanup(self.client.aclose)

    async def test_idle_uses_real_activity_and_preserves_session(self):
        from app.services.manual_model_release import reclaim_idle_models, settings
        import time
        self.db.get(ScheduleTask, "task").updated_at = datetime.utcnow() - timedelta(hours=1)
        self.db.commit()
        with patch.object(settings, "MODEL_IDLE_SECONDS", 60):
            self.states["edge"]["last_used_at"] = time.time()
            self.assertEqual(await reclaim_idle_models(self.db), 0)
            self.states["edge"]["last_used_at"] -= 90
            self.states["cloud"]["pending_request_count"] = 1
            self.assertEqual(await reclaim_idle_models(self.db), 0)
            self.request.assert_not_awaited()
            self.states["cloud"]["pending_request_count"] = 0
            self.assertEqual(await reclaim_idle_models(self.db), 1)
            self.assertEqual(self.db.query(EdgeSession).one().status, "active")
            self.assertTrue(all(c.kwargs["idle_before"] > 0 for c in self.request.await_args_list))

    async def _unload(self, slot, *, reason, expected_task_id, idle_before=None):
        self.assertEqual(expected_task_id, "task")
        self.assertEqual(slot.slot_state, "unloading")
        self.states[slot.role].update(task_id=None, ready=False, model_type=None)
        return {"unloaded": True, "task_id": expected_task_id}

    async def test_release_frees_both_slots_and_keeps_session(self):
        reply = await self.client.post("/tasks/task/release")
        self.assertEqual(reply.json(), {"status": "released", "task_id": "task"})
        self.assertEqual([call.args[0].role for call in self.request.await_args_list], ["edge", "cloud"])
        for role in ("edge", "cloud"):
            slot = self.db.get(RuntimeSlot, role)
            self.assertEqual((slot.slot_state, slot.model_state, slot.task_id), ("free", "empty", None))
        self.assertEqual(self.db.get(RuntimeBinding, "binding").status, "released")
        self.assertEqual(self.db.query(EdgeSession).one().status, "active")
        self.assertEqual(set(self.record_release.call_args.args[0]), {"10.0.0.5", "10.0.0.6"})
        recover_runtime_ownership_on_startup(self.db)
        self.assertEqual(self.db.get(ScheduleTask, "task").status, "completed")
        reply = await self.client.post("/tasks/task/release")
        self.assertEqual(reply.json()["status"], "already_released")
        self.assertEqual(self.request.await_count, 2)
        self.record_release.assert_called_once()

    async def test_load_or_inference_prevents_unloading_either_side(self):
        self.states["cloud"]["pending_request_count"] = 1
        reply = await self.client.post("/tasks/task/release")
        self.assertEqual(reply.status_code, 409)
        self.request.assert_not_awaited()
        self.promote.assert_not_awaited()
        self.assertEqual(self.db.get(RuntimeSlot, "edge").slot_state, "bound")

    async def test_another_user_cannot_release_the_task(self):
        self.user_id = "bob"
        reply = await self.client.post("/tasks/task/release")
        self.assertEqual(reply.status_code, 403)
        self.request.assert_not_awaited()

    async def test_partial_release_is_retryable(self):
        async def fail_cloud(slot, **kwargs):
            if slot.role == "cloud":
                raise httpx.ConnectError("unreachable")
            return await self._unload(slot, **kwargs)

        self.request.side_effect = fail_cloud
        reply = await self.client.post("/tasks/task/release")
        self.assertEqual(reply.status_code, 503)
        self.record_release.assert_not_called()
        self.assertEqual(self.db.get(RuntimeSlot, "edge").model_state, "empty")
        self.assertEqual(self.db.get(RuntimeSlot, "cloud").task_id, "task")
        self.assertEqual(self.db.get(RuntimeBinding, "binding").status, "binding")
        recover_runtime_ownership_on_startup(self.db)
        self.assertEqual(self.db.get(ScheduleTask, "task").status, "completed")
        self.request.side_effect = self._unload
        reply = await self.client.post("/tasks/task/release")
        self.assertEqual(reply.json()["status"], "released")
        self.assertEqual(self.db.get(RuntimeBinding, "binding").status, "released")
