import pytest

import study_agent_acp.agent as agent_module
from study_agent_acp.agent import StudyAgent


class _StubMCPClient:
    def list_tools(self):
        return []

    def call_tool(self, name, arguments):
        if name == "phenotype_search":
            return {
                "results": [
                    {
                        "phenotype_id": "ohdsi:1",
                        "name": "Alpha",
                        "short_description": "A",
                        "source_dataset": "ohdsi_phenotype_library",
                        "executable_definition_status": "native_ohdsi",
                        "execution_readiness_score": 1.0,
                    },
                    {
                        "phenotype_id": "cipher:2",
                        "name": "Beta",
                        "short_description": "B",
                        "executable_definition_status": "codes_only",
                        "execution_readiness_score": 0.45,
                    },
                ]
            }
        if name == "phenotype_prompt_bundle":
            task = arguments["task"]
            return {
                "overview": f"overview {task}",
                "spec": f"spec {task}",
                "output_schema": {"type": "object", "title": task},
            }
        if name == "phenotype_fetch_summary":
            phenotype_id = arguments["phenotype_id"]
            return {
                "content": {
                    "phenotype_id": phenotype_id,
                    "name": "Alpha" if phenotype_id == "ohdsi:1" else "Beta",
                    "short_description": "summary",
                }
            }
        raise AssertionError(f"Unexpected tool call: {name}")


def _stub_llm(monkeypatch):
    calls = []

    def fake_llm(prompt, required_keys=None):
        calls.append(tuple(required_keys or ()))
        if len(calls) == 1:
            return {
                "plan": "Extract intent facets.",
                "intent_facets": {"phenotype_role": "diagnosis", "condition_or_topic": "alpha"},
                "reasoning_notes": ["Diagnosis intent."],
            }
        if len(calls) == 2:
            return {
                "plan": "Shortlist candidates.",
                "intent_facets": {"phenotype_role": "diagnosis"},
                "shortlist_ids": ["ohdsi:1"],
                "needs_more_search": False,
                "reasoning_notes": ["Keep native cohort."],
            }
        return {
            "plan": "Recommend candidate.",
            "phenotype_recommendations": [
                {"phenotype_id": "ohdsi:1", "phenotype_name": "Alpha", "justification": "Matches intent."}
            ],
        }

    monkeypatch.setattr(agent_module, "call_llm", fake_llm)


@pytest.mark.acp
def test_stage_counts_metadata_excluded_is_zero_when_none_excluded(monkeypatch):
    _stub_llm(monkeypatch)
    agent = StudyAgent(mcp_client=_StubMCPClient())

    result = agent.run_phenotype_recommendation_flow(
        study_intent="alpha condition",
        top_k=5,
        max_results=2,
        candidate_limit=2,
    )

    stage_counts = result["diagnostics"]["stage_counts"]
    assert stage_counts["retrieved"] == 2
    assert stage_counts["after_metadata_exclusions"] == 2
    assert stage_counts["metadata_excluded"] == 0


@pytest.mark.acp
def test_stage_counts_metadata_excluded_matches_excluded_ids(monkeypatch):
    _stub_llm(monkeypatch)
    agent = StudyAgent(mcp_client=_StubMCPClient())

    result = agent.run_phenotype_recommendation_flow(
        study_intent="alpha condition",
        top_k=5,
        max_results=2,
        candidate_limit=2,
        exclude_metadata={"executable_definition_status": ["codes_only"]},
    )

    stage_counts = result["diagnostics"]["stage_counts"]
    assert result["diagnostics"]["candidate_exclusions"]["excluded_ids"] == ["cipher:2"]
    assert stage_counts["retrieved"] == 2
    assert stage_counts["after_metadata_exclusions"] == 1
    assert stage_counts["metadata_excluded"] == 1
