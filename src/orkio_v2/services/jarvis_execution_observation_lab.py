"""R09 read-only consumer of DG02 history and DG07 R07 synthetic outbox.
A dispatch record or inert catalog receipt is never a software completion.
The trusted composition supplies DG07 read ports; no writer is exposed here.
"""
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from typing import Callable

from .jarvis_mission_status_lab import MissionStateUnknown

_HEX = re.compile(r'[0-9a-f]{64}')
_GRANT = re.compile(r'[0-9a-f]{32}')


@dataclass(frozen=True)
class WorkerReadPorts:
    outbox_page: Callable
    read_receipt: Callable | None = None

    def __post_init__(self):
        if not callable(self.outbox_page) or (self.read_receipt is not None and not callable(self.read_receipt)):
            raise TypeError('DG07 read ports required')


def _unknown():
    raise MissionStateUnknown('JARVIS_EXECUTION_STATE_UNKNOWN')


def _synthetic_receipts(ports, items):
    """Verify existing, native DG07 rows; never accept a caller-supplied receipt."""
    m = items[0].mission
    assigned = {i.task.task_id: i for i in items}
    try:
        events = ports.outbox_page(m.tenant_id, m.mission_id, 0)
        if type(events) is not list or len(events) >= 100:
            _unknown()  # incomplete bounded page cannot establish absence
        seq = 0
        result = {}
        for event in events:
            if (type(event) is not dict or (event.get('tenant'), event.get('mission')) != (m.tenant_id, m.mission_id)
                    or type(event.get('seq')) is not int or event['seq'] != seq + 1):
                _unknown()
            seq = event['seq']
            if event.get('kind') != 'WorkCompleted':
                continue
            payload = json.loads(event['payload'])
            # Generic legacy completion has no artifact provenance. It must not
            # be rendered as either verified synthetic or software completion.
            if type(payload) is not dict or 'lab_authorization' not in payload:
                continue
            item = assigned.get(payload.get('task'))
            proof = payload['lab_authorization']
            fence = payload.get('fence')
            if (item is None or item.task.capability != 'catalog.read'
                    or type(proof) is not dict or set(proof) != {'approval_ref','intent_sha256','payload_sha256'}
                    or proof['payload_sha256'] != item.payload_sha256
                    or not _GRANT.fullmatch(proof['approval_ref']) or not _HEX.fullmatch(proof['intent_sha256'])
                    or type(fence) is not int or fence < 1 or type(payload.get('step')) is not int
                    or payload['step'] != 1 or type(payload.get('cost')) is not int or payload['cost'] != 0
                    or payload.get('execution_allowed') is not False or payload.get('receipt_id') != f'1:{fence}'):
                _unknown()
            tid = item.task.task_id
            if tid in result:
                _unknown()
            verified = False
            if ports.read_receipt is not None:
                row = ports.read_receipt(m.tenant_id, m.mission_id, tid, 1)
                if (type(row) is not dict or tuple(row.get(k) for k in ('tenant','mission','task','step','cost','final','yield_after','fence','receipt_id'))
                        != (m.tenant_id,m.mission_id,tid,1,0,1,0,fence,payload['receipt_id'])):
                    _unknown()
                verified = True
            evidence = [m.mission_id,tid,seq,payload]
            result[tid] = {'task_id':tid,'receipt_ref':payload['receipt_id'],
                           'receipt_readback_verified':verified,
                           'evidence_sha256':sha256(json.dumps(evidence,sort_keys=True,separators=(',', ':')).encode()).hexdigest()}
        return list(result.values())
    except MissionStateUnknown:
        raise
    except PermissionError:
        raise
    except Exception:
        _unknown()


class ExecutionObservationLab:
    def __init__(self, missions, ports=None):
        if ports is not None and type(ports) is not WorkerReadPorts:
            raise TypeError('trusted DG07 read ports required')
        self.missions, self.ports = missions, ports

    def read(self, *, request, journey_id):
        s = self.missions
        first = s.read(request=request, journey_id=journey_id)
        items = s.store.pending(request, journey_id)
        ids = tuple(i.task.task_id for i in items)
        if len(ids) != first['task_count'] or not ids:
            _unknown()
        mid = first['mission_id']
        def history():
            if s.store.dispatch_authority is None:
                return None
            rows = s.store.dispatch_history(request, mid)
            if type(rows) is not tuple or any(type(r) is not tuple or len(r)!=2 for r in rows) or tuple(r[0] for r in rows)!=ids:
                _unknown()
            if any(r[1] is not None and (type(r[1]) is not str or not r[1].strip()) for r in rows):
                _unknown()
            return rows
        h = history()
        # Without current DG02 recovery authority, don't read DG07 at all.
        receipts = _synthetic_receipts(self.ports, items) if self.ports is not None and h is not None else []
        if h != history() or items != s.store.pending(request, journey_id) or first != s.read(request=request, journey_id=journey_id):
            _unknown()
        count = sum(r[1] is not None for r in h) if h is not None else 0
        return {'schema_version':'dg04.jarvis-execution-observation.lab.v1',
                'journey_id':journey_id,'revision':first['revision'],'mission_id':mid,
                'request_id':first['request_id'],'persistence_receipt_id':first['receipt_id'],
                'task_count':len(ids),'dispatch_count':count,
                'dispatch_state':'not_observed' if h is None else 'dispatch_recorded' if count else 'no_dispatch_record',
                'worker_state':'synthetic_outbox_observed' if receipts else 'not_observed',
                'synthetic_receipts':receipts,'artifact_receipt_verified':False,
                'execution_allowed':False}
