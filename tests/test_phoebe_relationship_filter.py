import json

import pytest

from study_agent_mcp.tools import keeper_concept_sets


class _DummyMCP:
    def __init__(self) -> None:
        self.tools = {}

    def tool(self, name: str):
        def decorator(fn):
            self.tools[name] = fn
            return fn

        return decorator


def _phoebe_tool():
    mcp = _DummyMCP()
    keeper_concept_sets.register(mcp)
    return mcp.tools["phoebe_related_concepts"]


@pytest.mark.mcp
def test_phoebe_db_keeps_allowed_relationship_when_disallowed_appears_first(monkeypatch) -> None:
    tool = _phoebe_tool()

    class FakeResult:
        def mappings(self):
            return self

        def all(self):
            return [
                {
                    "source_concept_id": 192671,
                    "concept_id": 40480849,
                    "relationship_id": "Lexical via standard",
                    "concept_name": "Upper GI hemorrhage",
                    "domain_id": "Condition",
                    "vocabulary_id": "SNOMED",
                    "concept_class_id": "Disorder",
                    "standard_concept": "S",
                },
                {
                    "source_concept_id": 192671,
                    "concept_id": 40480849,
                    "relationship_id": "Ontology-descendant",
                    "concept_name": "Upper GI hemorrhage",
                    "domain_id": "Condition",
                    "vocabulary_id": "SNOMED",
                    "concept_class_id": "Disorder",
                    "standard_concept": "S",
                },
            ]

    class FakeConnection:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, stmt, params):
            return FakeResult()

    class FakeEngine:
        def connect(self):
            return FakeConnection()

    monkeypatch.setattr(keeper_concept_sets, "create_engine_with_dependencies", lambda *args, **kwargs: FakeEngine())
    monkeypatch.setenv("PHOEBE_PROVIDER", "db")
    monkeypatch.setenv("OMOP_DB_ENGINE", "postgresql://example")
    monkeypatch.setenv("PHOEBE_RELATIONSHIP_IDS", "Ontology-descendant")

    result = tool(concept_ids=[192671])

    assert result["count"] == 1
    assert result["concepts"][0]["conceptId"] == 40480849
    assert result["concepts"][0]["relationshipId"] == "Ontology-descendant"


@pytest.mark.mcp
def test_phoebe_hecate_keeps_allowed_relationship_for_duplicate_target_concept(monkeypatch) -> None:
    tool = _phoebe_tool()

    class FakeResponse:
        def __init__(self, body: bytes):
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self):
            return self._body

    def fake_urlopen(request, timeout=30):
        body = json.dumps(
            [
                {
                    "concept_id": 192671,
                    "results": [
                        {
                            "concept_id": 40480849,
                            "concept_name": "Upper GI hemorrhage",
                            "vocabulary_id": "SNOMED",
                            "relationship_id": "Lexical via standard",
                        },
                        {
                            "concept_id": 40480849,
                            "concept_name": "Upper GI hemorrhage",
                            "vocabulary_id": "SNOMED",
                            "relationship_id": "Ontology-descendant",
                        },
                    ],
                }
            ]
        ).encode("utf-8")
        return FakeResponse(body)

    monkeypatch.setattr(keeper_concept_sets.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("PHOEBE_PROVIDER", "hecate_api")

    result = tool(concept_ids=[192671], relationship_ids=["Ontology-descendant"])

    assert result["count"] == 1
    assert result["concepts"][0]["conceptId"] == 40480849
    assert result["concepts"][0]["relationshipId"] == "Ontology-descendant"


@pytest.mark.mcp
def test_phoebe_inline_filters_relationships_before_deduping() -> None:
    tool = _phoebe_tool()

    result = tool(
        concept_ids=[192671],
        relationship_ids=["Patient context"],
        related_concepts=[
            {"conceptId": 201, "conceptName": "Upper GI endoscopy", "relationshipId": "Lexical via standard"},
            {"conceptId": 201, "conceptName": "Upper GI endoscopy", "relationshipId": "Patient context"},
        ],
    )

    assert result["count"] == 1
    assert result["concepts"][0]["conceptId"] == 201
    assert result["concepts"][0]["relationshipId"] == "Patient context"


@pytest.mark.mcp
def test_phoebe_hecate_env_filter_keeps_allowed_relationship_across_sources(monkeypatch) -> None:
    tool = _phoebe_tool()

    class FakeResponse:
        def __init__(self, body: bytes):
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self):
            return self._body

    def fake_urlopen(request, timeout=30):
        body = json.dumps(
            [
                {
                    "concept_id": 100,
                    "results": [
                        {
                            "concept_id": 40480849,
                            "concept_name": "Upper GI hemorrhage",
                            "vocabulary_id": "SNOMED",
                            "relationship_id": "Lexical via standard",
                        }
                    ],
                },
                {
                    "concept_id": 200,
                    "results": [
                        {
                            "concept_id": 40480849,
                            "concept_name": "Upper GI hemorrhage",
                            "vocabulary_id": "SNOMED",
                            "relationship_id": "Patient context",
                        }
                    ],
                },
            ]
        ).encode("utf-8")
        return FakeResponse(body)

    monkeypatch.setattr(keeper_concept_sets.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("PHOEBE_PROVIDER", "hecate_api")
    monkeypatch.setenv("PHOEBE_RELATIONSHIP_IDS", "Patient context")

    result = tool(concept_ids=[100, 200])

    assert result["count"] == 1
    assert result["raw_count"] == 1
    assert result["concepts"][0]["conceptId"] == 40480849
    assert result["concepts"][0]["relationshipId"] == "Patient context"
    assert result["concepts"][0]["sourceConceptId"] == 200
