"""Expanded deployment dimensions and fixed-policy routing, no accelerator use."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from app.core.config import settings
from app.services.algorithm_dispatcher import resolve_runtime_decision
from app.services.model_registry import MODEL_REGISTRY, list_model_catalog


class ExpandedModelsTest(unittest.TestCase):
    def test_fixed_expanded_models_never_request_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            mapping = {}
            for size, layers, heads in [('1B',16,32),('3B',28,24)]:
                name = f'Llama-3.2-{size}-Instruct'
                path = Path(tmp) / (size+'.json')
                path.write_text(json.dumps({'model_type':name, 'layer_partitions':[
                    {'layer_id':i, 'head_assignments':[0]*(heads//2)+[1]*(heads//2),'ffn_assignment':1} for i in range(layers)]}))
                mapping[name] = str(path)
            with patch.object(settings,'FIXED_GENERATION_STRATEGY_FILES',json.dumps(mapping)):
                with patch('app.services.algorithm_dispatcher.request_algorithm_decision',new=AsyncMock(side_effect=AssertionError('Unexpected dynamic policy'))) as policy:
                    for name in mapping:
                        decision=asyncio.run(resolve_runtime_decision('expanded-test',name,name.lower(),{}))
                        self.assertEqual(decision['strategy_kind'],'fixed_layer_wise')
                        self.assertEqual(sum(p['edge_head_count'] for p in decision['layer_partitions']),sum(p['cloud_head_count'] for p in decision['layer_partitions']))
                    policy.assert_not_awaited()
                catalog={m['model_type']:m for m in list_model_catalog()}
                for name in mapping:
                    self.assertEqual(catalog[name]['deployment_mode'],'encrypted')
                    self.assertEqual(catalog[name]['strategy_kind'],'fixed_layer_wise')
        for key,width,head_dim,mem in [('llama-3.2-1b-instruct',2304,64,10240),('llama-3.2-3b-instruct',3312,128,20480)]:
            spec=MODEL_REGISTRY[key]
            self.assertEqual((spec['hidden_size'],spec['head_dim']),(width,head_dim))
            self.assertEqual(spec['cloud_min_free_gpu_mem_mb'],mem)
