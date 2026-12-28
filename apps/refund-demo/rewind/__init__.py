"""Deterministic refund authorization and local SDK adapter for the Rewind demo."""

from .models import AgentProposal, Decision, MerchantPolicy, TrustedOrder, VerifiedIssue
from .policy import evaluate_refund
from .sdk_adapter import (
    DuplicateExecutionConflict,
    ExecutionResult,
    ExecutionStore,
    RewindClient,
    build_integration_example,
    describe_enforcement_outcome,
)

__all__ = [
    "AgentProposal", "Decision", "DuplicateExecutionConflict", "ExecutionResult",
    "ExecutionStore", "MerchantPolicy", "RewindClient", "TrustedOrder", "VerifiedIssue",
    "build_integration_example", "describe_enforcement_outcome", "evaluate_refund",
]
