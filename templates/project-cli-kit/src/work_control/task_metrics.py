"""Measured per-task receipts. Missing provider counters remain unknown."""
from __future__ import annotations
import hashlib
import json
import math
from datetime import datetime, timezone
from typing import Any


def provider_tokens(agent: str, stdout: str) -> dict:
    from .global_resources import observed_tokens
    def counters(usage):
        result=observed_tokens(usage)
        if not result or not isinstance(usage,dict): return result
        cached=usage.get('cached_input_tokens')
        if type(cached) in (int,float) and math.isfinite(cached) and 0<=cached<=1e12:
            result['cached_input_tokens']=cached
        return result
    if not isinstance(stdout,str) or len(stdout.encode('utf-8'))>8*1024*1024:
        return {}
    try:
        value=json.loads(stdout)
        events=value if isinstance(value,list) else [value]
    except (ValueError,RecursionError):
        events=[]
        for line in stdout.splitlines():
            try: events.append(json.loads(line))
            except (ValueError,RecursionError): continue
    completions=[e for e in events if isinstance(e,dict) and e.get('type')=='turn.completed']
    if agent=='codex' or (agent=='agy' and completions):
        if not completions: return {}
        # A single exec has one turn. Multiple anonymous counters may be replayed
        # cumulative snapshots, so do not sum or guess in that case.
        if len(completions)>1:
            ids=[e.get('turn_id') for e in completions]
            if not all(isinstance(i,str) and i for i in ids) or len(set(ids))!=len(ids): return {}
        measured=[counters(e.get('usage')) for e in completions]
        if not all(measured) or any(set(c)!=set(measured[0]) for c in measured): return {}
        return {k:sum(c[k] for c in measured) for k in measured[0]}
    records=[e for e in events if isinstance(e,dict) and isinstance(e.get('usage'),dict)]
    if len(records)!=1: return {}
    return counters(records[0]['usage'])


def _duration(value):
    return round(max(0,float(value)),3) if type(value) in (int,float) and math.isfinite(value) else None


def task_metrics(packet: Any, *, agent: str, stdout: str, state: str, exit_code: int,
                 final_text: str, receipt: dict, worker_seconds: float,
                 verification_seconds: float, execution_seconds: float) -> dict:
    selected=packet.route.get('selected',{})
    advice=getattr(packet,'advice',{}) or {}
    phases=dict(getattr(packet,'phase_times',{}) or {})
    phases.update(worker_seconds=_duration(worker_seconds),
                  verification_seconds=_duration(verification_seconds),
                  execution_seconds=_duration(execution_seconds))
    phases={k:_duration(v) for k,v in phases.items() if k.endswith('_seconds')}
    preparation=phases.get('preparation_seconds') or 0
    bridge=phases.get('bridge_seconds') or 0
    sandbox=phases.get('sandbox_seconds') or 0
    planner=phases.get('planner_seconds') or 0
    phases['accounted_phase_seconds']=round(preparation+bridge+sandbox+planner+max(0,execution_seconds),3)
    tokens=provider_tokens(agent,stdout)
    compact_bridge={k:advice.get(k) for k in ('status','reason','request_id','selected_advisor','provider',
        'actual_identity_evidence','actual_web_model','courier_usage','activity','effect','elapsed_seconds',
        'cache_hit','web_quota_remaining','web_quota_status','savings_proven') if k in advice}
    return {'schema':1,'observed_at':datetime.now(timezone.utc).isoformat(),
        'project':packet.project,'packet_id':packet.packet_id,
        'request_id':getattr(packet,'request_id','') or packet.packet_id,
        'parent_packet_id':packet.route.get('parent_task_id'),
        'resource':{k:selected.get(k) for k in ('agent','model','effort','pool','profile',
                    'account_pool_id','account_binding_id','account_binding_email')},
        'model_identity_basis':'controller requested model; not a provider attestation',
        'state':state,'exit_code':exit_code,'phase_times':phases,
        'worker_tokens':tokens or None,'worker_tokens_status':'measured' if tokens else 'not_reported',
        'bridge':compact_bridge,'web_model_tokens':None,'cost_usd':None,'savings_proven':False,
        'result':{'final_response_sha256':hashlib.sha256(final_text.encode('utf-8')).hexdigest(),
                  'final_response_chars':len(final_text),'verification_status':receipt.get('status'),
                  'verification_id':receipt.get('id'),'contract_hash':receipt.get('contract_hash'),
                  'checks':[{'id':c.get('id'),'passed':c.get('passed')} for c in receipt.get('checks',[])],
                  'artifact_hashes':receipt.get('artifact_hashes',{})}}
