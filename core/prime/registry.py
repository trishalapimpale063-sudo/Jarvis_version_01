"""Local allowlist. Never evaluate a manifest command or scan for executable plugins."""
from dataclasses import dataclass
from pathlib import Path
import json
import hashlib
import os
import sys
import threading

from .sdk import AgentManifest, decode
from .approved import DIGESTS

ROOT = Path(__file__).resolve().parents[2]
AGENTS = ROOT.parent / "Agents"
VERSIONS = dict.fromkeys(("atlas", "titan", "forge", "oracle", "nexus", "athena", "quantum", "muse",
                          "sentinel", "chronos"), "1.0.0")
VERSIONS.update(muse="1.1.0", chronos="1.1.0")

# Explicit analytical capabilities. New manifest entries receive no grant.
TOOLS = {key: frozenset(names.split()) for key, names in {
    "atlas": "financial_calculator ratio_calculator break_even scenario_comparison statement_analyzer budget_analyzer citation_validator report_generator",
    "athena": "algorithm_trace approximate assessment balance bond_order combinatorics constant_lookup curriculum differentiate dimensional_analysis document_search equation_solver expand expression_evaluator factor first_principles flashcard formal_charge formula_registry identity_checker integrate matrix molecular_mass physics practice practice_exam practice_validator revision statistics stoichiometry study_plan teach unit_conversion visualization",
    "chronos": "project quick coordinate workflow critical-path schedule simulate priority conflicts recurrence knowledge risks study model_consult",
    "forge": "architecture dependencies documentation source_reader debug quality repository_scan symbols knowledge",
    "muse": "accessibility_checker color_converter contrast_calculator creative_reference design_brief design_package design_tokens hub_validator layout_validator model_consult palette_generator scene_validator spacing_scale timeline_builder timeline_validator token_validator typography_scale",
    "nexus": "argument_analyzer assumption_tracker consequence_analyzer constraint_filter cost_benefit_calculator cross_agent_report_comparator decision_tree_builder dependency_graph_builder devils_advocate expected_value_calculator experiment_designer first_principles_analyzer pairwise_comparison pareto_analysis premortem_analyzer problem_decomposer regret_matrix resource_allocation_analyzer reversibility_assessor risk_register_builder roadmap_generator scenario_comparator sensitivity_analyzer specialist_report_reviewer weighted_decision_matrix",
    "oracle": "research_planner document_parser search_provider academic_lookup source_deduplicator local_knowledge_retrieval source_metadata claim_extractor evidence_classifier citation_validator contradiction_analyzer document_comparison report_generator",
    "quantum": "analytical_report_generator correlation_calculator data_quality_auditor data_schema_validator dataset_loader descriptive_statistics experiment_designer failure_analyzer feature_analyzer hypothesis_test method_reference missing_value_analyzer model_comparison_engine model_evaluator multi_agent_experiment_analyzer routing_recommender specialist_evaluation_runner statistical_test_selector visualization_generator",
    "sentinel": "android api authentication authorization cloud dependencies injection permissions privacy remediation source threat-model tools model_consult",
    "titan": "business_calculator business_idea_validator business_model_analyzer business_report_generator business_risk_evaluator competitor_comparison_builder customer_segmentation_assistant market_sizing_calculator marketing_metric_calculator opportunity_comparator pricing_scenario_calculator product_prioritization_calculator roadmap_generator strategic_framework_generator",
}.items()}


@dataclass(frozen=True)
class Package:
    manifest: AgentManifest
    directory: Path
    python: Path

    def fingerprint(self):
        folder = self.directory / self.manifest.agent_id
        digest = hashlib.sha256()
        for path in sorted(folder.rglob("*")):
            if "__pycache__" in path.parts:
                continue
            if path.resolve() != path:
                raise ValueError("Redirected specialist resource")
            if path.is_file():
                digest.update(path.relative_to(folder).as_posix().encode() + b"\0"
                              + hashlib.sha256(path.read_bytes()).digest())
        metadata = self.directory / "pyproject.toml"
        if metadata.resolve() != metadata:
            raise ValueError("Redirected specialist metadata")
        digest.update(metadata.read_bytes())
        return digest.hexdigest()

    def verify(self):
        if self.fingerprint() != DIGESTS[self.manifest.agent_id]:
            raise ValueError("Specialist package differs from the reviewed source")


class Registry:
    def __init__(self, root=AGENTS, settings=None):
        self.root = Path(root).resolve()
        self.settings = Path(settings or ROOT / "config" / "prime-agents.json")
        self.lock = threading.RLock()
        self.health = {}
        self.disabled = set()
        self.local_models = {}
        if self.settings.exists():
            try:
                doc = decode(self.settings.read_text(encoding="utf-8"))
                rows = doc["disabled"]
                if not isinstance(rows, list) or not set(rows) <= VERSIONS.keys():
                    raise ValueError
                self.disabled = set(rows)
                assignments = doc.get("local_models", {})
                if not isinstance(assignments, dict) or not assignments.keys() <= VERSIONS.keys() or not all(
                        isinstance(v, str) and 0 < len(v) <= 128 for v in assignments.values()):
                    raise ValueError("Invalid model assignment")
                self.local_models = assignments
            except (ValueError, OSError, TypeError, KeyError):
                self.disabled = set(VERSIONS)  # malformed local policy fails closed

    def enable(self, agent, enabled):
        if agent not in VERSIONS:
            raise ValueError("Unknown specialist")
        with self.lock:
            disabled = self.disabled - {agent} if enabled else self.disabled | {agent}
            self._save(disabled, self.local_models)
            self.disabled = disabled

    def _save(self, disabled, models):
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.settings.with_suffix(".tmp")
        tmp.write_text(json.dumps({"disabled": sorted(disabled), "local_models": models}), encoding="utf-8")
        os.replace(tmp, self.settings)

    def assign_local(self, agent, model):
        if agent not in VERSIONS:
            raise ValueError("Unknown specialist")
        with self.lock:
            assignments = self.local_models.copy()
            if model:
                assignments[agent] = model
            else:
                assignments.pop(agent, None)
            self._save(self.disabled, assignments)
            self.local_models = assignments

    def package(self, agent):
        if agent not in VERSIONS:
            raise ValueError("Unknown specialist")
        directory = self.root / ("ALTAS" if agent == "atlas" else agent.upper())
        paths = [directory, directory / agent, directory / agent / "__init__.py",
                 directory / agent / "agent.json", directory / "agent.json"]
        if any(p.resolve() != p for p in paths):
            raise ValueError("Redirected package path")
        root_doc = decode(paths[-1].read_text(encoding="utf-8"))
        if root_doc != decode(paths[-2].read_text(encoding="utf-8")):
            raise ValueError("Manifest copies disagree")
        manifest = AgentManifest.parse(root_doc, agent, VERSIONS[agent])
        if not TOOLS[agent] <= set(manifest.tools):
            raise ValueError("Approved tools missing from manifest")
        python = directory / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        return Package(manifest, directory, python if python.is_file() else Path(sys.executable))

    def state(self, agent):
        with self.lock:
            if agent in self.disabled:
                return "DISABLED"
            try:
                self.package(agent)
            except OSError:
                return "UNAVAILABLE"
            except (KeyError, TypeError, ValueError):
                return "INCOMPATIBLE"
            return self.health.get(agent, "UNCHECKED")

    def record(self, agent, state):
        with self.lock:
            self.health[agent] = state
