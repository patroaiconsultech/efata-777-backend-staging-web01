import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from hashlib import sha256

from orkio_v2.business_finance.business_case import build_case
from orkio_v2.business_finance.task_prd import (Feature, OwnedSyntheticCase, produce, inspect, task_spec)
from orkio_v2.runtime.mission_store_lab import MissionStore
from orkio_v2.services.jarvis_gateway_lab import JarvisGatewayLab
from test_dg02_mission_store_r06 import Fixtures
from test_dg05_planning_c04 import BRIEF, DAY, inputs
from efata_dg03_lab import factory


class TaskPRDTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case = build_case(BRIEF, inputs(), DAY, task_spec(), (), DAY, 'SYNTHETIC_FIXTURE')

    def setUp(self):
        tmp=TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.a=Fixtures(); self.g=JarvisGatewayLab(sessions=self.a,authority=self.a)
        self.s=MissionStore(Path(tmp.name)/'mission.db',gateway=self.g,authority=self.a)
        jid=self.g.start(request=self.a.request,turn_id='turn')['journey_id']
        self.g.confirm(request=self.a.request,journey_id=jid)
        self.item=self.s.admit(self.a.request,jid)[0]
        self.owned=OwnedSyntheticCase(self.a.context.tenant_id,self.a.context.user_id,self.case)

    def make(self):return produce(self.owned,turn=self.a.context,item=self.item)
    def read(self,p,r):return inspect(p,receipt=r,turn=self.a.context,item=self.item)

    def test_valid_dg02_to_dg03(self):
        p,r=self.make(); prd=self.read(p,r)
        self.assertEqual(prd.features,tuple(Feature));self.assertFalse(prd.execution_allowed)
        self.assertEqual(prd.scope.mission_id,self.item.mission.mission_id)
        self.assertEqual(prd.scope.work_sha256,self.item.payload_sha256)
        self.assertEqual(self.make(),(p,r));self.assertEqual(len(prd.premise_trace),3)
        self.assertEqual(prd.spec,task_spec())
        results=factory.evaluate(factory.generate(dict(prd.spec.task_transition.transitions)))
        self.assertEqual(len(results),4);self.assertTrue(all(x['actual']==x['expected'] for x in results))
        d=json.loads(p);self.assertNotIn('plan',d);self.assertNotIn('financial_statements',d)
        self.assertFalse(d['financial_execution_authorized'])

    def test_case_scope_before_financial_validation(self):
        for field in ('tenant_id','user_id'):
            with self.subTest(field=field),self.assertRaises(PermissionError):
                produce(replace(self.owned,**{field:'other'},case=None),turn=self.a.context,item=self.item)

    def test_cross_tenant_and_mission_consumer(self):
        p,r=self.make()
        for field in ('tenant_id','user_id','thread_id','execution_id','request_id','turn_owner_agent_id'):
            with self.subTest(field=field),self.assertRaises(PermissionError):
                inspect(p,receipt=r,turn=replace(self.a.context,**{field:'other'}),item=self.item)
        # Even a coherent second tenant context + mission cannot use the original receipt.
        other=replace(self.item,mission=replace(self.item.mission,tenant_id='other'))
        with self.assertRaises(PermissionError):inspect(p,receipt=r,turn=replace(self.a.context,tenant_id='other'),item=other)
        with self.assertRaises(PermissionError):inspect(p,receipt=r,turn=self.a.context,item=replace(self.item,mission=replace(self.item.mission,mission_id='other')))
        with self.assertRaises(PermissionError):inspect(p,receipt=r,turn=self.a.context,item=replace(self.item,payload_sha256='a'*64))

    def test_invalid_premise_missing_bindings(self):
        scenarios=inputs(); first=replace(scenarios[0],assumptions=replace(scenarios[0].assumptions,bindings=()))
        bad=build_case(BRIEF,(first,*scenarios[1:]),DAY,task_spec(),(),DAY,'SYNTHETIC_FIXTURE')
        with self.assertRaisesRegex(ValueError,'assumption bindings'):
            produce(replace(self.owned,case=bad),turn=self.a.context,item=self.item)

    def test_invalid_case_and_approval(self):
        for kw in ({'observation_class':'DECLARED_OBSERVATION'},{'execution_authorized':True},{'spec':replace(task_spec(),goal='arbitrary instruction')}):
            with self.subTest(kw=kw),self.assertRaises(ValueError):
                produce(replace(self.owned,case=replace(self.case,**kw)),turn=self.a.context,item=self.item)

    def test_tamper_and_rehash_do_not_change_catalog(self):
        p,r=self.make()
        for key,val in (('execution_allowed',True),('financial_execution_authorized',1),('features',['payments']),('approval','fake'),('premise_trace',[]),('requirements',[])):
            d=json.loads(p);d[key]=val;bad=json.dumps(d,sort_keys=True,ensure_ascii=True,separators=(',',':'))
            with self.subTest(key=key),self.assertRaises(ValueError):self.read(bad,r)
            with self.assertRaises(ValueError):self.read(bad,replace(r,prd_sha256=sha256(bad.encode()).hexdigest()))

    def test_fail_closed_context(self):
        for turn,item in ((replace(self.a.context,ownership_locked=False),self.item),(replace(self.a.context,internal_persistence_allowed=False),self.item),(self.a.context,replace(self.item,state='cancelled'))):
            with self.assertRaises(PermissionError):produce(self.owned,turn=turn,item=item)

    def test_consumer_invalid_receipt_and_noncanonical(self):
        p,r=self.make()
        with self.assertRaises(ValueError):self.read(p,replace(r,case_sha256='0'*64))
        with self.assertRaises(ValueError):self.read(' '+p,replace(r,prd_sha256=sha256((' '+p).encode()).hexdigest()))
        with self.assertRaises(PermissionError):self.read(p,None)

    def test_first_observable_contract_gap(self):
        from orkio_v2.business_finance.business_case import export_case, inspect_prd
        previous=export_case(self.case)
        self.assertNotIn('scope',json.loads(previous.prd_json))
        # The old reader has no tenant/mission parameter. It checks integrity only.
        self.assertEqual(inspect_prd(previous.prd_json,previous.prd_sha256,previous.business_case_sha256),task_spec())
        p,r=self.make()
        self.assertEqual(json.loads(p)['scope']['tenant_id'],self.a.context.tenant_id)
        # A context flag alone is never an execution grant in this producer.
        p2,r2=produce(self.owned,turn=replace(self.a.context,execution_allowed=True),item=self.item)
        self.assertEqual((p,r),(p2,r2))
        self.assertFalse(self.read(p,r).execution_allowed)
