"""DataForge Labs & Architecture Core (DF-052..059, DF-066, DF-068)."""

from .auto_repair import AutoRepairEngine, RepairProposal
from .budget_optimizer import BudgetCap, BudgetOptimizer
from .experiment_editor import BranchState, ExperimentEditor
from .intelligence_lab import STAGES, IntelligenceLabSession, StageRecord
from .mergekit_preview import execute_merge_preview_on_copy, preview_mergekit_plan
from .model_git import ENTITY_TABLES, ModelGitStore
from .multi_adapter import AdapterSpec, compose_adapters
from .node_graph import CycleDetectedError, NodeGraph, NodeSpec
from .studio_bridge import (
    compile_node_graph_recipes,
    gate_intelligence_stage,
    verify_adapter_composition_policy,
)

__all__ = [
    "ENTITY_TABLES",
    "STAGES",
    "AdapterSpec",
    "AutoRepairEngine",
    "BranchState",
    "BudgetCap",
    "BudgetOptimizer",
    "CycleDetectedError",
    "ExperimentEditor",
    "IntelligenceLabSession",
    "ModelGitStore",
    "NodeGraph",
    "NodeSpec",
    "RepairProposal",
    "StageRecord",
    "compile_node_graph_recipes",
    "compose_adapters",
    "execute_merge_preview_on_copy",
    "gate_intelligence_stage",
    "preview_mergekit_plan",
    "verify_adapter_composition_policy",
]
