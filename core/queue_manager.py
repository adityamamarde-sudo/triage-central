"""
TriageCentral: Layer 6 Dynamic Priority Queue Engine (Phase 4)
Implements mathematically rigorous, deterministic dispatch priority ranking
with starvation prevention and guaranteed stable tie-breaking.

Priority Formula:
    Wait_Seconds = min(MAX_WAIT_SECONDS, max(0, Now - Arrival_Time))
    Boost = 1.2 if (needs_human_review or state == 'ESCALATED') else 1.0
    Rank_Score = min(MAX_RANK_SCORE, Urgency_Score * (1 + alpha * Wait_Seconds) * Boost)

Deterministic Tie-Breaking Order:
    1. Highest Rank Score (descending)
    2. Highest Raw Clinical Urgency Score (descending - safety floor)
    3. Earliest Arrival Time (ascending - FIFO fairness)
    4. Lexicographical Call ID (ascending - deterministic tie-breaker)
"""

import time
from typing import Dict, List, Tuple
from core.config import settings

def calculate_call_metrics(call: Dict = None, now: float = None,
                           urgency_score: float = None,
                           arrival_time: float = None,
                           needs_human_review: bool = False,
                           state: str = "RECEIVED") -> Tuple[float, float]:
    """
    Computes dynamic wait time and rank score for an emergency call.
    Accepts either a call dict or individual keyword arguments.
    Guarantees raw clinical urgency is strictly preserved while wait factor prevents starvation.
    """
    current_ts = now if now is not None else time.time()
    
    if call is not None:
        arrival_ts = call.get("arrival_time", current_ts)
        urgency = float(call.get("urgency_score", 1.0))
        needs_review = bool(call.get("needs_human_review", False))
        st = call.get("state", "RECEIVED")
    else:
        arrival_ts = arrival_time if arrival_time is not None else current_ts
        urgency = float(urgency_score if urgency_score is not None else 1.0)
        needs_review = bool(needs_human_review)
        st = state
    
    elapsed_sec = max(0.0, current_ts - arrival_ts)
    wait_sec = min(settings.MAX_WAIT_SECONDS, elapsed_sec)
    alpha = float(getattr(settings, "QUEUE_ALPHA", 0.05))
    
    # Uncertainty / Human Review or Escalation boost
    is_escalated = st in ("ESCALATED", "CALL_BACK_PENDING", "RECONNECTED_CALLBACK", "CALLBACK_FAILED", "PENDING_HANDOVER")
    boost = 1.2 if (needs_review or is_escalated) else 1.0
    
    raw_rank = urgency * (1.0 + alpha * wait_sec) * boost
    capped_rank = min(settings.MAX_RANK_SCORE, round(raw_rank, 2))
    
    return capped_rank, round(wait_sec, 1)

def queue_sort_key(call: Dict) -> Tuple[float, float, float, str]:
    """
    Deterministic multi-factor tie-breaking key.
    Tuple: (-rank_score, -urgency_score, arrival_time, call_id)
    """
    rank_score = float(call.get("rank_score", 0.0))
    urgency_score = float(call.get("urgency_score", 1.0))
    arrival_time = float(call.get("arrival_time", 0.0))
    call_id = str(call.get("call_id", ""))
    
    return (-rank_score, -urgency_score, arrival_time, call_id)

def sort_priority_queue(calls: List[Dict], now: float = None) -> List[Dict]:
    """
    Updates rank scores and deterministically orders active calls.
    """
    current_ts = now if now is not None else time.time()
    for c in calls:
        r_score, w_sec = calculate_call_metrics(c, now=current_ts)
        c["rank_score"] = r_score
        c["wait_seconds"] = w_sec
        
    return sorted(calls, key=queue_sort_key)

def partition_and_rank_calls(calls: List[Dict], now: float = None) -> Dict[str, List[Dict]]:
    """
    Partitions raw database rows into CAD operational categories with deterministic ranking.
    """
    current_ts = now if now is not None else time.time()
    
    active_queue = []
    hold_hopper = []
    dispatched_list = []
    closed_list = []
    
    for c in calls:
        r_score, w_sec = calculate_call_metrics(c, now=current_ts)
        c["rank_score"] = r_score
        c["wait_seconds"] = w_sec
        
        state = c.get("state", "INTAKE")
        if state in ("RECEIVED", "INTAKE", "PROCESSING", "TRIAGED", "NEEDS_HUMAN_REVIEW", "CALL_BACK_PENDING",
                     "CALLBACK_ATTEMPTED", "CALLBACK_FAILED", "RECONNECTED_CALLBACK", "PENDING_HANDOVER",
                     "QUEUED", "IN_PROGRESS", "ESCALATED"):
            active_queue.append(c)
        elif state in ("HELD_FOR_REVIEW", "SCREENING"):
            hold_hopper.append(c)
        elif state == "DISPATCHED":
            dispatched_list.append(c)
        else:
            closed_list.append(c)
            
    active_queue.sort(key=queue_sort_key)
    hold_hopper.sort(key=queue_sort_key)
    dispatched_list.sort(key=lambda x: x.get("dispatched_time", x.get("arrival_time", 0)), reverse=True)
    closed_list.sort(key=lambda x: x.get("arrival_time", 0), reverse=True)
    
    return {
        "active_queue": active_queue,
        "hold_hopper": hold_hopper,
        "dispatched_list": dispatched_list,
        "closed_list": closed_list,
        "total_count": len(calls)
    }
