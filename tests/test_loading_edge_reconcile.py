"""Preserve a live allocation across slow checkpoint validation and stale polls."""
import asyncio
from datetime import datetime, timedelta
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
from app.db.database import Base
from app.models.models import EdgeSession, RuntimeBinding, RuntimeSlot, ScheduleTask
from app.services.runtime_slot_reconcile_service import reconcile_runtime_slot


class LoadingEdgeReconcileTest(unittest.TestCase):
    def setUp(self):
        self.engine=create_engine('sqlite://')
        Base.metadata.create_all(self.engine)
        self.db=sessionmaker(bind=self.engine)()
        self.addCleanup(self.engine.dispose);self.addCleanup(self.db.close)
        self.db.add(EdgeSession(session_id='session',openwebui_user_id='user',edge_device_id='edge',edge_ip='127.0.0.1',cloud_device_id='cloud',status='active',expires_at=datetime.utcnow()+timedelta(hours=2),lease_expires_at=datetime.utcnow()+timedelta(hours=2)))
        self.db.add(ScheduleTask(task_id='new',model_type='Llama-3.2-3B-Instruct',status='running',phase='loading'))
        self.db.add(RuntimeBinding(binding_id='binding',session_id='session',task_id='new',status='pending'))
        self.slot=RuntimeSlot(slot_id='edge-slot',role='edge',control_url='http://127.0.0.1:9001/load_strategy',grpc_target='127.0.0.1:51051',owner_session_id='session',owner_binding_id='binding',task_id='new',model_type='Llama-3.2-3B-Instruct',slot_state='bound',model_state='loading',process_state='running')
        self.db.add(self.slot);self.db.commit()

    def assert_preserved(self):
        self.db.refresh(self.slot)
        self.assertEqual((self.slot.slot_state,self.slot.model_state,self.slot.task_id,self.slot.owner_binding_id),('bound','loading','new','binding'))

    def test_loading_timeout_does_not_invalidate_allocation(self):
        with patch('app.services.runtime_slot_reconcile_service.fetch_runtime_state',new=AsyncMock(side_effect=TimeoutError('checkpoint hash'))):
            asyncio.run(reconcile_runtime_slot(self.db,self.slot))
        self.assert_preserved()

    def test_previous_resident_reply_cannot_overwrite_loading_task(self):
        old={'ready':True,'active_request_count':0,'task_id':'old','model_type':'Llama-3.2-1B-Instruct'}
        with patch('app.services.runtime_slot_reconcile_service.fetch_runtime_state',new=AsyncMock(return_value=old)):
            asyncio.run(reconcile_runtime_slot(self.db,self.slot))
        self.assert_preserved()

    def test_new_allocation_during_poll_ignores_the_old_result(self):
        async def poll(_slot):
            self.slot.task_id='replacement';self.slot.owner_binding_id='replacement-binding'
            self.db.commit()
            return {'ready':True,'active_request_count':0,'task_id':'old','model_type':'old'}
        with patch('app.services.runtime_slot_reconcile_service.fetch_runtime_state',new=AsyncMock(side_effect=poll)):
            asyncio.run(reconcile_runtime_slot(self.db,self.slot))
        self.db.refresh(self.slot)
        self.assertEqual((self.slot.task_id,self.slot.owner_binding_id,self.slot.model_state),('replacement','replacement-binding','loading'))


    def test_ready_callback_during_timed_out_poll_is_preserved(self):
        async def poll(_slot):
            self.slot.model_state='ready';self.db.commit()
            raise TimeoutError('older observation')
        with patch('app.services.runtime_slot_reconcile_service.fetch_runtime_state',new=AsyncMock(side_effect=poll)):
            asyncio.run(reconcile_runtime_slot(self.db,self.slot))
        self.db.refresh(self.slot)
        self.assertEqual((self.slot.slot_state,self.slot.model_state,self.slot.task_id),('bound','ready','new'))

    def test_current_loading_reply_then_timeout_keeps_loading_protection(self):
        loading={'ready':False,'draining':True,'active_request_count':0,'task_id':'new','model_type':self.slot.model_type}
        with patch('app.services.runtime_slot_reconcile_service.fetch_runtime_state',new=AsyncMock(side_effect=[loading,TimeoutError('slow hash')])):
            asyncio.run(reconcile_runtime_slot(self.db,self.slot))
            self.assert_preserved()
            asyncio.run(reconcile_runtime_slot(self.db,self.slot))
            self.assert_preserved()

    def test_failed_task_still_releases_ownership_on_timeout(self):
        task=self.db.query(ScheduleTask).filter_by(task_id='new').one();task.status='failed';self.db.commit()
        with patch('app.services.runtime_slot_reconcile_service.fetch_runtime_state',new=AsyncMock(side_effect=TimeoutError('dead'))):
            asyncio.run(reconcile_runtime_slot(self.db,self.slot))
        self.db.refresh(self.slot)
        self.assertIsNone(self.slot.owner_binding_id)
        self.assertEqual(self.db.query(RuntimeBinding).filter_by(binding_id='binding').one().status,'released')
