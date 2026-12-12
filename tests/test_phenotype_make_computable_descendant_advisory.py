import pytest

from study_agent_acp.agent import StudyAgent
from study_agent_acp.llm_client import LLMCallResult
from study_agent_mcp.tools import keeper_concept_sets
from study_agent_mcp.tools.phenotype_make_computable import _load_bundle


class _DummyToolRegistry:
    def __init__(self) -> None:
        self.tools = {}

    def tool(self, name: str):
        def decorator(fn):
            self.tools[name] = fn
            return fn

        return decorator


def _real_vocab_remove_descendants():
    registry = _DummyToolRegistry()
    keeper_concept_sets.register(registry)
    return registry.tools["vocab_remove_descendants"]


class _HierarchyMcp:
    def __init__(self, search_concepts, related_concepts):
        self._search_concepts = search_concepts
        self._related_concepts = related_concepts
        self._remove_descendants = _real_vocab_remove_descendants()
        self.calls = []

    def list_tools(self):
        return []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if name == "phenotype_make_computable_prompt_bundle":
            return _load_bundle()
        if name == "vocab_search_standard":
            return {"concepts": list(self._search_concepts)}
        if name == "vocab_filter_standard_concepts":
            return {
                "concepts": list(arguments["concepts"]),
                "count": len(arguments["concepts"]),
                "provider": "db",
            }
        if name == "phoebe_related_concepts":
            return {
                "concepts": list(self._related_concepts),
                "count": len(self._related_concepts),
                "provider": "db",
                "controls": {"applied_relationship_ids": ["Ontology-descendant"]},
            }
        if name == "vocab_fetch_concepts":
            return {"concepts": list(arguments["concepts"]), "provider": "db"}
        if name == "vocab_remove_descendants":
            return self._remove_descendants(**arguments)
        raise AssertionError(f"Unexpected tool call: {name}")


def _scope():
    return {
        "index_event": "Parent condition",
        "criterion_domains": {"Parent condition": "Condition"},
        "entry_limit": "First",
        "prior_observation": 0,
        "index_day_boundary": "included",
        "windows": "none",
        "exit_strategy": "observation",
    }


@pytest.mark.acp
def test_no_descendant_advisory_when_ancestor_has_include_descendants_false():
    mcp = _HierarchyMcp(
        search_concepts=[
            {"conceptId": 1, "conceptName": "Parent condition", "domainId": "Condition", "standardConcept": "S"},
        ],
        related_concepts=[
            {
                "conceptId": 2,
                "conceptName": "Child condition",
                "domainId": "Condition",
                "standardConcept": "S",
                "relationshipId": "Ontology-descendant",
                "sourceConceptId": 1,
            },
        ],
    )
    agent = StudyAgent(mcp_client=mcp)
    responses = iter([
        LLMCallResult(status="ok", parsed_content={"terms": ["Parent condition"]}),
        LLMCallResult(status="ok", parsed_content={
            "status": "ok",
            "scope_check": {},
            "candidate_assessments": [
                {"concept_id": 1, "precision_eligible": True, "rationale": "parent matches"},
                {"concept_id": 2, "precision_eligible": True, "rationale": "child matches"},
            ],
            "concept_sets": [
                {
                    "name": "Parent",
                    "domain": "Condition",
                    "items": [
                        {"concept_id": 1, "domain": "Condition", "include_descendants": False, "include_mapped": False, "is_excluded": False},
                        {"concept_id": 2, "domain": "Condition", "include_descendants": False, "include_mapped": False, "is_excluded": False},
                    ],
                }
            ],
            "cohort_plan": {
                "mode": "condition_entry",
                "entry_limit": "First",
                "prior_observation_days": 0,
                "exit_strategy": "observation",
                "era_days": 0,
            },
            "assumptions": [],
            "warnings": [],
        }),
    ])
    agent._call_llm = lambda prompt, required_keys=None: next(responses)

    result = agent.run_phenotype_make_computable_flow(
        "earliest parent condition",
        True,
        _scope(),
        "propose",
        concept_build_mode="grounded",
    )

    assert result["status"] == "needs_concept_review"
    assert result["proposal_validation_status"] == "passed"
    assert result["proposal_advisories"] == []


@pytest.mark.acp
def test_descendant_advisory_flags_only_children_of_descendant_including_ancestors():
    mcp = _HierarchyMcp(
        search_concepts=[
            {"conceptId": 1, "conceptName": "Parent A", "domainId": "Condition", "standardConcept": "S"},
            {"conceptId": 10, "conceptName": "Parent B", "domainId": "Condition", "standardConcept": "S"},
        ],
        related_concepts=[
            {
                "conceptId": 2,
                "conceptName": "Child A",
                "domainId": "Condition",
                "standardConcept": "S",
                "relationshipId": "Ontology-descendant",
                "sourceConceptId": 1,
            },
            {
                "conceptId": 20,
                "conceptName": "Child B",
                "domainId": "Condition",
                "standardConcept": "S",
                "relationshipId": "Ontology-descendant",
                "sourceConceptId": 10,
            },
        ],
    )
    agent = StudyAgent(mcp_client=mcp)
    responses = iter([
        LLMCallResult(status="ok", parsed_content={"terms": ["Parent condition"]}),
        LLMCallResult(status="ok", parsed_content={
            "status": "ok",
            "scope_check": {},
            "candidate_assessments": [
                {"concept_id": 1, "precision_eligible": True, "rationale": "parent A"},
                {"concept_id": 2, "precision_eligible": True, "rationale": "child A"},
                {"concept_id": 10, "precision_eligible": True, "rationale": "parent B"},
                {"concept_id": 20, "precision_eligible": True, "rationale": "child B"},
            ],
            "concept_sets": [
                {
                    "name": "Mixed ancestors",
                    "domain": "Condition",
                    "items": [
                        {"concept_id": 1, "domain": "Condition", "include_descendants": False, "include_mapped": False, "is_excluded": False},
                        {"concept_id": 2, "domain": "Condition", "include_descendants": False, "include_mapped": False, "is_excluded": False},
                        {"concept_id": 10, "domain": "Condition", "include_descendants": True, "include_mapped": False, "is_excluded": False},
                        {"concept_id": 20, "domain": "Condition", "include_descendants": False, "include_mapped": False, "is_excluded": False},
                    ],
                }
            ],
            "cohort_plan": {
                "mode": "condition_entry",
                "entry_limit": "First",
                "prior_observation_days": 0,
                "exit_strategy": "observation",
                "era_days": 0,
            },
            "assumptions": [],
            "warnings": [],
        }),
    ])
    agent._call_llm = lambda prompt, required_keys=None: next(responses)

    result = agent.run_phenotype_make_computable_flow(
        "earliest parent condition",
        True,
        _scope(),
        "propose",
        concept_build_mode="grounded",
    )

    advisories = [
        advisory["concept_id"]
        for advisory in result["proposal_advisories"]
        if advisory["msg"] == "explicit_child_covered_by_included_ancestor"
    ]
    assert advisories == [20]


@pytest.mark.acp
def test_no_descendant_advisory_when_ancestor_is_excluded():
    mcp = _HierarchyMcp(
        search_concepts=[
            {"conceptId": 1, "conceptName": "Parent condition", "domainId": "Condition", "standardConcept": "S"},
        ],
        related_concepts=[
            {
                "conceptId": 2,
                "conceptName": "Child condition",
                "domainId": "Condition",
                "standardConcept": "S",
                "relationshipId": "Ontology-descendant",
                "sourceConceptId": 1,
            },
        ],
    )
    agent = StudyAgent(mcp_client=mcp)
    responses = iter([
        LLMCallResult(status="ok", parsed_content={"terms": ["Parent condition"]}),
        LLMCallResult(status="ok", parsed_content={
            "status": "ok",
            "scope_check": {},
            "candidate_assessments": [
                {"concept_id": 1, "precision_eligible": False, "rationale": "parent excluded"},
                {"concept_id": 2, "precision_eligible": True, "rationale": "child included"},
            ],
            "concept_sets": [
                {
                    "name": "Excluded parent",
                    "domain": "Condition",
                    "items": [
                        {"concept_id": 1, "domain": "Condition", "include_descendants": True, "include_mapped": False, "is_excluded": True},
                        {"concept_id": 2, "domain": "Condition", "include_descendants": False, "include_mapped": False, "is_excluded": False},
                    ],
                }
            ],
            "cohort_plan": {
                "mode": "condition_entry",
                "entry_limit": "First",
                "prior_observation_days": 0,
                "exit_strategy": "observation",
                "era_days": 0,
            },
            "assumptions": [],
            "warnings": [],
        }),
    ])
    agent._call_llm = lambda prompt, required_keys=None: next(responses)

    result = agent.run_phenotype_make_computable_flow(
        "earliest parent condition",
        True,
        _scope(),
        "propose",
        concept_build_mode="grounded",
    )

    assert result["proposal_advisories"] == []
