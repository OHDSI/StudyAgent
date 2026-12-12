import csv
import hashlib
from datetime import datetime
import io
import json
import logging
import os
import re
import time
import uuid
from copy import deepcopy
from threading import Lock, RLock
from typing import Any, Dict, List, Optional, Protocol

from pydantic import ValidationError

from .phenotype_recommendation_utils import PhenotypeRecommendationMixin

from study_agent_core.models import (
    CohortMethodsIntentSplitInput,
    CohortLintInput,
    ConceptSetDiffInput,
    ConceptSetPolicyProposal,
    ConceptSetProposalInput,
    ConceptSetProposalOutput,
    KeeperConceptSetsGenerateInput,
    KeeperProfilesGenerateInput,
    PhenotypeIntentSplitInput,
    PhenotypeImprovementsInput,
    PhenotypeRecommendationAdviceInput,
    PhenotypeRecommendationPlanInput,
    PhenotypeRecommendationsInput,
    WorkflowContextDialogueInput,
    PhenotypeMakeComputableInput,
    PhenotypeMakeComputableProposal,
    PhenotypeScopeDraft,
    PhenotypeConceptTermProposal,
)
from study_agent_core.workflow_context import normalize_workflow_context
from study_agent_core.tools import (
    cohort_methods_intent_split,
    cohort_lint,
    phenotype_intent_split,
    phenotype_improvements,
    phenotype_recommendation_advice,
    phenotype_recommendation_plan,
    phenotype_recommendations,
    propose_concept_set_diff,
    workflow_context_dialogue,
)
from .llm_client import (
    LLMCallResult,
    build_cohort_methods_intent_split_prompt,
    build_intent_split_prompt,
    build_recommendation_intent_facets_prompt,
    build_advice_prompt,
    build_workflow_context_dialogue_prompt,
    build_keeper_concept_set_prompt,
    build_improvements_prompt,
    build_keeper_prompt,
    build_lint_prompt,
    build_prompt,
    call_llm,
    coerce_llm_call_result,
    llm_result_payload,
)

logger = logging.getLogger("study_agent.acp.agent")

_TOPIC_TOKEN_RE = re.compile(r"[a-z0-9]+")


class MCPClient(Protocol):
    def list_tools(self) -> List[Dict[str, Any]]:
        ...

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        ...


class StudyAgent(PhenotypeRecommendationMixin):
    def __init__(
        self,
        mcp_client: Optional[MCPClient] = None,
        allow_core_fallback: bool = True,
        confirmation_required_tools: Optional[List[str]] = None,
    ) -> None:
        self._mcp_client = mcp_client
        self._allow_core_fallback = allow_core_fallback
        self._confirmation_required = set(confirmation_required_tools or [])
        # The configured chat model can be slow and is shared by threaded ACP
        # requests. Keep proposal mode deterministic and bounded to one call.
        self._phenotype_make_computable_llm_lock = Lock()
        # Large concept-review results are immutable, short-lived in-memory records.
        # They avoid returning hundreds of candidates through an interactive transcript.
        self._phenotype_review_sessions: Dict[str, Dict[str, Any]] = {}
        self._phenotype_review_sessions_lock = RLock()

        self._core_tools = {
            "propose_concept_set_diff": propose_concept_set_diff,
            "cohort_lint": cohort_lint,
            "phenotype_recommendation_plan": phenotype_recommendation_plan,
            "phenotype_recommendations": phenotype_recommendations,
            "phenotype_recommendation_advice": phenotype_recommendation_advice,
            "phenotype_improvements": phenotype_improvements,
            "phenotype_intent_split": phenotype_intent_split,
            "cohort_methods_intent_split": cohort_methods_intent_split,
            "workflow_context_dialogue": workflow_context_dialogue,
        }

        self._schemas = {
            "propose_concept_set_diff": ConceptSetDiffInput.model_json_schema(),
            "cohort_lint": CohortLintInput.model_json_schema(),
            "phenotype_recommendation_plan": PhenotypeRecommendationPlanInput.model_json_schema(),
            "phenotype_recommendations": PhenotypeRecommendationsInput.model_json_schema(),
            "phenotype_recommendation_advice": PhenotypeRecommendationAdviceInput.model_json_schema(),
            "phenotype_improvements": PhenotypeImprovementsInput.model_json_schema(),
            "phenotype_intent_split": PhenotypeIntentSplitInput.model_json_schema(),
            "cohort_methods_intent_split": CohortMethodsIntentSplitInput.model_json_schema(),
            "workflow_context_dialogue": WorkflowContextDialogueInput.model_json_schema(),
            "keeper_concept_sets_generate": KeeperConceptSetsGenerateInput.model_json_schema(),
            "keeper_profiles_generate": KeeperProfilesGenerateInput.model_json_schema(),
        }

    def _phenotype_review_ttl_seconds(self) -> int:
        return max(60, int(os.getenv("PHENOTYPE_REVIEW_SESSION_TTL_SECONDS", "1800")))

    def _prune_phenotype_review_sessions(self) -> None:
        now = time.monotonic()
        expired = [review_id for review_id, record in self._phenotype_review_sessions.items() if record["expires_at_monotonic"] <= now]
        for review_id in expired:
            self._phenotype_review_sessions.pop(review_id, None)

    def _store_phenotype_review_session(self, response: Dict[str, Any], *, direct_candidate_ids: set[int]) -> Dict[str, Any]:
        ttl_seconds = self._phenotype_review_ttl_seconds()
        review_id = uuid.uuid4().hex
        candidate_rows = deepcopy(response.get("concept_candidates") or [])
        plan = deepcopy(response.get("proposed_plan"))
        assessments = (plan or {}).get("candidate_assessments") or []
        now_wall = time.time()
        record = {
            "expires_at_monotonic": time.monotonic() + ttl_seconds,
            "expires_at_epoch": int(now_wall + ttl_seconds),
            "response": deepcopy(response),
            "candidate_rows": candidate_rows,
            "direct_candidate_ids": set(direct_candidate_ids),
            "assessment_count": len(assessments),
            "created_at_epoch": int(now_wall),
        }
        with self._phenotype_review_sessions_lock:
            self._prune_phenotype_review_sessions()
            self._phenotype_review_sessions[review_id] = record
        compact = {key: value for key, value in response.items() if key not in {"concept_candidates", "proposed_plan"}}
        compact.update({
            "review_delivery": "session",
            "review_id": review_id,
            "candidate_count": len(candidate_rows),
            "assessment_count": len(assessments),
            "assessment_scope": {
                "direct_candidate_count": len(direct_candidate_ids),
                "relationship_context_candidate_count": max(0, len(candidate_rows) - len(direct_candidate_ids)),
            },
            "proposed_plan_present": plan is not None,
            "review_expires_at_epoch": record["expires_at_epoch"],
            "review_expires_at": datetime.fromtimestamp(record["expires_at_epoch"]).astimezone().isoformat(timespec="seconds"),
            "review_urls": {
                "candidates": f"/flows/phenotype_make_computable/reviews/{review_id}/candidates",
                "candidates_csv": f"/flows/phenotype_make_computable/reviews/{review_id}/candidates.csv",
                "proposal": f"/flows/phenotype_make_computable/reviews/{review_id}/proposal",
                "manifest": f"/flows/phenotype_make_computable/reviews/{review_id}/manifest",
            },
        })
        return compact

    def _review_session(self, review_id: str) -> Optional[Dict[str, Any]]:
        with self._phenotype_review_sessions_lock:
            self._prune_phenotype_review_sessions()
            record = self._phenotype_review_sessions.get(review_id)
            return deepcopy(record) if record is not None else None

    def get_phenotype_review_candidates(self, review_id: str, offset: int = 0, limit: int = 100) -> Optional[Dict[str, Any]]:
        record = self._review_session(review_id)
        if record is None:
            return None
        rows = record["candidate_rows"]
        offset = max(0, int(offset))
        limit = max(1, min(500, int(limit)))
        return {
            "review_id": review_id,
            "total": len(rows),
            "offset": offset,
            "limit": limit,
            "candidates": rows[offset : offset + limit],
        }

    def get_phenotype_review_proposal(self, review_id: str) -> Optional[Dict[str, Any]]:
        record = self._review_session(review_id)
        if record is None:
            return None
        response = record["response"]
        return {
            "review_id": review_id,
            "proposed_plan": response.get("proposed_plan"),
            "proposal_validation_status": response.get("proposal_validation_status"),
            "proposal_validation_errors": response.get("proposal_validation_errors") or [],
            "proposal_advisories": response.get("proposal_advisories") or [],
            "concept_build": response.get("concept_build") or {},
            "concept_provenance": response.get("concept_provenance") or {},
            "diagnostics": response.get("diagnostics") or {},
        }

    def get_phenotype_review_manifest(self, review_id: str) -> Optional[Dict[str, Any]]:
        record = self._review_session(review_id)
        if record is None:
            return None
        response = record["response"]
        return {
            "schema_version": 1,
            "review_id": review_id,
            "created_at_epoch": record["created_at_epoch"],
            "created_at": datetime.fromtimestamp(record["created_at_epoch"]).astimezone().isoformat(timespec="seconds"),
            "review_expires_at_epoch": record["expires_at_epoch"],
            "review_expires_at": datetime.fromtimestamp(record["expires_at_epoch"]).astimezone().isoformat(timespec="seconds"),
            "narrative_statement": response.get("narrative_statement"),
            "scope": response.get("scope") or {},
            "concept_review_mode": response.get("concept_review_mode"),
            "concept_build_mode": (response.get("concept_build") or {}).get("mode"),
            "candidate_count": len(record["candidate_rows"]),
            "assessment_scope": {
                "direct_candidate_count": len(record["direct_candidate_ids"]),
                "relationship_context_candidate_count": max(0, len(record["candidate_rows"]) - len(record["direct_candidate_ids"])),
            },
            "concept_provenance": response.get("concept_provenance") or {},
        }

    @staticmethod
    def _standard_concept_status(value: Any) -> str:
        raw = str(value or "").strip().upper()
        if raw == "S":
            return "Standard"
        if raw == "C":
            return "Classification"
        if raw:
            return "Non-standard"
        return "Unknown"

    @staticmethod
    def _csv_cell(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, (dict, list)):
            value = json.dumps(value, sort_keys=True)
        value = str(value)
        return f"'{value}" if value.startswith(("=", "+", "-", "@")) else value

    def get_phenotype_review_csv(self, review_id: str) -> Optional[str]:
        record = self._review_session(review_id)
        if record is None:
            return None
        response = record["response"]
        plan = response.get("proposed_plan") or {}
        assessments = {int(row["concept_id"]): row for row in plan.get("candidate_assessments") or []}
        proposed_items: Dict[int, Dict[str, Any]] = {}
        proposed_set_names: Dict[int, str] = {}
        for concept_set in plan.get("concept_sets") or []:
            for item in concept_set.get("items") or []:
                proposed_items[int(item["concept_id"])] = item
                proposed_set_names[int(item["concept_id"])] = str(concept_set.get("name") or "")
        fields = [
            "concept_set_name", "concept_id", "concept_name", "domain", "vocabulary", "concept_class", "standard_concept", "standard_concept_status",
            "source_term", "source_stage", "relationship_evidence", "assessment_status", "precision_eligible", "assessment_rationale",
            "proposed_include_concept", "proposed_include_descendants", "proposed_include_mapped",
            "proposed_exclude_concept", "proposed_exclude_descendants", "proposed_exclude_mapped",
            "review_include_concept", "review_include_descendants", "review_include_mapped",
            "review_exclude_concepts", "review_exclude_descendants", "review_exclude_mapped", "review_notes",
        ]
        out = io.StringIO(newline="")
        writer = csv.DictWriter(out, fieldnames=fields)
        writer.writeheader()
        direct_ids = record["direct_candidate_ids"]
        for candidate in record["candidate_rows"]:
            concept_id = int(candidate.get("conceptId"))
            assessment = assessments.get(concept_id) or {}
            proposed = proposed_items.get(concept_id) or {}
            writer.writerow({
                "concept_set_name": proposed_set_names.get(concept_id, candidate.get("conceptSetName") or ""),
                "concept_id": concept_id,
                "concept_name": self._csv_cell(candidate.get("conceptName")),
                "domain": self._csv_cell(candidate.get("domainId")),
                "vocabulary": self._csv_cell(candidate.get("vocabularyId")),
                "concept_class": self._csv_cell(candidate.get("conceptClassId")),
                "standard_concept": self._csv_cell(candidate.get("standardConcept")),
                "standard_concept_status": self._standard_concept_status(candidate.get("standardConcept")),
                "source_term": self._csv_cell(candidate.get("sourceTerm")),
                "source_stage": self._csv_cell(candidate.get("sourceStage")),
                "relationship_evidence": self._csv_cell(candidate.get("relationshipEvidence") or candidate.get("relationshipId")),
                "assessment_status": "assessed" if assessment else ("not_assessed_retrieval_context" if concept_id not in direct_ids else "not_assessed"),
                "precision_eligible": assessment.get("precision_eligible", ""),
                "assessment_rationale": self._csv_cell(assessment.get("rationale")),
                "proposed_include_concept": "x" if proposed and not proposed.get("is_excluded") else "",
                "proposed_include_descendants": "x" if proposed and not proposed.get("is_excluded") and proposed.get("include_descendants") else "",
                "proposed_include_mapped": "x" if proposed and not proposed.get("is_excluded") and proposed.get("include_mapped") else "",
                "proposed_exclude_concept": "x" if proposed and proposed.get("is_excluded") else "",
                "proposed_exclude_descendants": "x" if proposed and proposed.get("is_excluded") and proposed.get("include_descendants") else "",
                "proposed_exclude_mapped": "x" if proposed and proposed.get("is_excluded") and proposed.get("include_mapped") else "",
                "review_include_concept": "", "review_include_descendants": "", "review_include_mapped": "",
                "review_exclude_concepts": "", "review_exclude_descendants": "", "review_exclude_mapped": "", "review_notes": "",
            })
        return out.getvalue()

    def _deliver_phenotype_review(
        self,
        response: Dict[str, Any],
        *,
        review_delivery: str,
        direct_candidate_ids: set[int],
    ) -> Dict[str, Any]:
        candidate_count = len(response.get("concept_candidates") or [])
        use_session = review_delivery == "session" or (review_delivery == "auto" and candidate_count > 10)
        if not use_session:
            response["review_delivery"] = "inline"
            response["candidate_count"] = candidate_count
            response["assessment_count"] = len(((response.get("proposed_plan") or {}).get("candidate_assessments") or []))
            return response
        return self._store_phenotype_review_session(response, direct_candidate_ids=direct_candidate_ids)

    @staticmethod
    def _compact_phenotype_assessment_candidates(candidates: List[Dict[str, Any]], allowed_ids: set[int]) -> List[Dict[str, Any]]:
        fields = ("conceptId", "conceptName", "domainId", "vocabularyId", "conceptClassId", "standardConcept", "sourceTerm", "sourceStage", "relationshipEvidence", "relationshipId", "sourceConceptId")
        return [
            {field: row.get(field) for field in fields if row.get(field) not in (None, "", [], {})}
            for row in candidates
            if row.get("conceptId") not in (None, "") and int(row["conceptId"]) in allowed_ids
        ]

    def _debug_enabled(self) -> bool:
        return os.getenv("STUDY_AGENT_DEBUG", "0") == "1"

    def _log_debug(self, message: str) -> None:
        if self._debug_enabled():
            logger.debug(message)

    def _llm_diagnostics(
        self,
        result: Optional[LLMCallResult],
        *,
        include_response_content: bool = True,
    ) -> Dict[str, Any]:
        """Return LLM call metadata, optionally including verbose response payloads.

        ``LLM_LOG_RESPONSE`` is useful for server-side troubleshooting, but raw model
        text can be much larger than the structured proposal already returned by an
        ACP flow. Interactive API responses can opt out of duplicate payloads.
        """
        if result is None:
            return {
                "llm_status": "disabled",
                "llm_duration_seconds": 0.0,
                "llm_error": "llm_result_missing",
                "llm_parse_stage": None,
                "llm_schema_valid": False,
            }
        diagnostics = {
            "llm_status": result.status,
            "llm_duration_seconds": result.duration_seconds,
            "llm_error": result.error,
            "llm_parse_stage": result.parse_stage,
            "llm_schema_valid": bool(result.schema_valid) if result.schema_valid is not None else result.status == "ok",
            "llm_request_mode": result.request_mode,
        }
        if result.missing_keys:
            diagnostics["llm_missing_keys"] = result.missing_keys
        if include_response_content and os.getenv("LLM_LOG_RESPONSE", "0") == "1":
            diagnostics["llm_raw_response"] = result.raw_response
            diagnostics["llm_content_text"] = result.content_text
        return diagnostics

    def _timed_tool_call(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        started = time.perf_counter()
        result = self.call_tool(name=name, arguments=arguments)
        duration = time.perf_counter() - started
        full_result = result.get("full_result") or {}
        count = full_result.get("count")
        if count is None and isinstance(full_result.get("concepts"), list):
            count = len(full_result.get("concepts") or [])
        logger.debug(
            "keeper tool_call name=%s seconds=%.2f status=%s result_error=%s count=%s",
            name,
            duration,
            result.get("status"),
            full_result.get("error"),
            count,
        )
        return result

    def _fallback_reason_for_llm(self, result: Optional[LLMCallResult]) -> str:
        if result is None:
            return "llm_empty_result"
        mapping = {
            "timeout": "llm_timeout",
            "http_error": "llm_http_error",
            "transport_error": "llm_transport_error",
            "json_parse_failed": "llm_json_parse_failed",
            "schema_mismatch": "llm_schema_mismatch",
            "disabled": "llm_disabled",
        }
        return mapping.get(result.status, "llm_empty_result")

    def _dedupe_concepts(self, concepts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        deduped: List[Dict[str, Any]] = []
        seen: set[Any] = set()
        for concept in concepts or []:
            concept_id = concept.get("conceptId")
            if concept_id in (None, ""):
                continue
            if concept_id in seen:
                continue
            seen.add(concept_id)
            deduped.append(concept)
        return deduped

    def _extract_keeper_concept_ids(self, result: Optional[LLMCallResult]) -> tuple[list[int], Optional[str]]:
        if result is None:
            return [], None
        parsed_any = result.parsed_content
        if isinstance(parsed_any, list):
            extracted = []
            for concept in parsed_any:
                if not isinstance(concept, dict):
                    continue
                value = concept.get("conceptId", concept.get("concept_id"))
                try:
                    extracted.append(int(value))
                except (TypeError, ValueError):
                    continue
            if extracted:
                return extracted, "top_level_array"
            return [], None
        if not isinstance(parsed_any, dict):
            return [], None
        parsed = parsed_any
        ids = parsed.get("conceptId")
        if ids not in (None, "") and not isinstance(ids, list):
            try:
                return [int(ids)], "scalar_conceptId"
            except (TypeError, ValueError):
                return [], None
        if isinstance(ids, list):
            extracted: list[int] = []
            for value in ids:
                try:
                    extracted.append(int(value))
                except (TypeError, ValueError):
                    continue
            return extracted, None

        concepts = parsed.get("concepts")
        if isinstance(concepts, list):
            extracted = []
            for concept in concepts:
                if not isinstance(concept, dict):
                    continue
                value = concept.get("conceptId", concept.get("concept_id"))
                try:
                    extracted.append(int(value))
                except (TypeError, ValueError):
                    continue
            if extracted:
                return extracted, "concepts_array"
        return [], None

    def _call_llm(self, prompt: str, required_keys: Optional[List[str]] = None) -> LLMCallResult:
        try:
            return coerce_llm_call_result(call_llm(prompt, required_keys=required_keys))
        except TypeError:
            return coerce_llm_call_result(call_llm(prompt))

    def _hydrate_phenotype_summaries(
        self,
        phenotype_ids: List[str],
        thin_candidates: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        thin_by_id = {row.get("phenotype_id"): row for row in thin_candidates if row.get("phenotype_id")}
        hydrated: List[Dict[str, Any]] = []
        for phenotype_id in phenotype_ids:
            thin = dict(thin_by_id.get(phenotype_id) or {})
            summary_result = self.call_tool(
                name="phenotype_fetch_summary",
                arguments={"phenotype_id": phenotype_id},
            )
            full = summary_result.get("full_result") or {}
            summary_payload: Dict[str, Any] = {}
            if isinstance(full.get("summary"), dict):
                summary_payload = dict(full.get("summary") or {})
            elif isinstance(full.get("content"), dict):
                summary_payload = dict(full.get("content") or {})
            elif isinstance(full, dict) and full.get("phenotype_id") == phenotype_id:
                summary_payload = dict(full)
            if summary_result.get("status") == "ok" and not full.get("error") and summary_payload:
                row = dict(thin)
                row.update(summary_payload)
                if not row.get("name"):
                    row["name"] = row.get("phenotype_name") or ""
                hydrated.append(row)
                continue
            if thin:
                hydrated.append(thin)
        return hydrated

    def list_tools(self) -> List[Dict[str, Any]]:
        ...

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        ...


    def __init__(
        self,
        mcp_client: Optional[MCPClient] = None,
        allow_core_fallback: bool = True,
        confirmation_required_tools: Optional[List[str]] = None,
    ) -> None:
        self._mcp_client = mcp_client
        self._allow_core_fallback = allow_core_fallback
        self._confirmation_required = set(confirmation_required_tools or [])
        # The configured chat model can be slow and is shared by threaded ACP
        # requests. Keep proposal mode deterministic and bounded to one call.
        self._phenotype_make_computable_llm_lock = Lock()
        # Large concept-review results are immutable, short-lived in-memory records.
        # They avoid returning hundreds of candidates through an interactive transcript.
        self._phenotype_review_sessions: Dict[str, Dict[str, Any]] = {}
        self._phenotype_review_sessions_lock = RLock()

        self._core_tools = {
            "propose_concept_set_diff": propose_concept_set_diff,
            "cohort_lint": cohort_lint,
            "phenotype_recommendation_plan": phenotype_recommendation_plan,
            "phenotype_recommendations": phenotype_recommendations,
            "phenotype_recommendation_advice": phenotype_recommendation_advice,
            "phenotype_improvements": phenotype_improvements,
            "phenotype_intent_split": phenotype_intent_split,
        }

        self._schemas = {
            "propose_concept_set_diff": ConceptSetDiffInput.model_json_schema(),
            "cohort_lint": CohortLintInput.model_json_schema(),
            "phenotype_recommendation_plan": PhenotypeRecommendationPlanInput.model_json_schema(),
            "phenotype_recommendations": PhenotypeRecommendationsInput.model_json_schema(),
            "phenotype_recommendation_advice": PhenotypeRecommendationAdviceInput.model_json_schema(),
            "phenotype_improvements": PhenotypeImprovementsInput.model_json_schema(),
            "phenotype_intent_split": PhenotypeIntentSplitInput.model_json_schema(),
            "keeper_concept_sets_generate": KeeperConceptSetsGenerateInput.model_json_schema(),
            "keeper_profiles_generate": KeeperProfilesGenerateInput.model_json_schema(),
        }

    def _debug_enabled(self) -> bool:
        return os.getenv("STUDY_AGENT_DEBUG", "0") == "1"

    def _log_debug(self, message: str) -> None:
        if self._debug_enabled():
            logger.debug(message)

    def _llm_diagnostics(
        self,
        result: Optional[LLMCallResult],
        *,
        include_response_content: bool = True,
    ) -> Dict[str, Any]:
        """Return LLM call metadata, optionally including verbose response payloads.

        ``LLM_LOG_RESPONSE`` is useful for server-side troubleshooting, but raw model
        text can be much larger than the structured proposal already returned by an
        ACP flow. Interactive API responses can opt out of duplicate payloads.
        """
        if result is None:
            return {
                "llm_status": "disabled",
                "llm_duration_seconds": 0.0,
                "llm_error": "llm_result_missing",
                "llm_parse_stage": None,
                "llm_schema_valid": False,
            }
        diagnostics = {
            "llm_status": result.status,
            "llm_duration_seconds": result.duration_seconds,
            "llm_error": result.error,
            "llm_parse_stage": result.parse_stage,
            "llm_schema_valid": bool(result.schema_valid) if result.schema_valid is not None else result.status == "ok",
            "llm_request_mode": result.request_mode,
        }
        if result.missing_keys:
            diagnostics["llm_missing_keys"] = result.missing_keys
        if include_response_content and os.getenv("LLM_LOG_RESPONSE", "0") == "1":
            diagnostics["llm_raw_response"] = result.raw_response
            diagnostics["llm_content_text"] = result.content_text
        return diagnostics

    def _timed_tool_call(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        started = time.perf_counter()
        result = self.call_tool(name=name, arguments=arguments)
        duration = time.perf_counter() - started
        full_result = result.get("full_result") or {}
        count = full_result.get("count")
        if count is None and isinstance(full_result.get("concepts"), list):
            count = len(full_result.get("concepts") or [])
        logger.debug(
            "keeper tool_call name=%s seconds=%.2f status=%s result_error=%s count=%s",
            name,
            duration,
            result.get("status"),
            full_result.get("error"),
            count,
        )
        return result

    def _fallback_reason_for_llm(self, result: Optional[LLMCallResult]) -> str:
        if result is None:
            return "llm_empty_result"
        mapping = {
            "timeout": "llm_timeout",
            "http_error": "llm_http_error",
            "transport_error": "llm_transport_error",
            "json_parse_failed": "llm_json_parse_failed",
            "schema_mismatch": "llm_schema_mismatch",
            "disabled": "llm_disabled",
        }
        return mapping.get(result.status, "llm_empty_result")

    def _dedupe_concepts(self, concepts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        deduped: List[Dict[str, Any]] = []
        seen: set[Any] = set()
        for concept in concepts or []:
            concept_id = concept.get("conceptId")
            if concept_id in (None, ""):
                continue
            if concept_id in seen:
                continue
            seen.add(concept_id)
            deduped.append(concept)
        return deduped

    def _extract_keeper_concept_ids(self, result: Optional[LLMCallResult]) -> tuple[list[int], Optional[str]]:
        if result is None:
            return [], None
        parsed_any = result.parsed_content
        if isinstance(parsed_any, list):
            extracted = []
            for concept in parsed_any:
                if not isinstance(concept, dict):
                    continue
                value = concept.get("conceptId", concept.get("concept_id"))
                try:
                    extracted.append(int(value))
                except (TypeError, ValueError):
                    continue
            if extracted:
                return extracted, "top_level_array"
            return [], None
        if not isinstance(parsed_any, dict):
            return [], None
        parsed = parsed_any
        ids = parsed.get("conceptId")
        if ids not in (None, "") and not isinstance(ids, list):
            try:
                return [int(ids)], "scalar_conceptId"
            except (TypeError, ValueError):
                return [], None
        if isinstance(ids, list):
            extracted: list[int] = []
            for value in ids:
                try:
                    extracted.append(int(value))
                except (TypeError, ValueError):
                    continue
            return extracted, None

        concepts = parsed.get("concepts")
        if isinstance(concepts, list):
            extracted = []
            for concept in concepts:
                if not isinstance(concept, dict):
                    continue
                value = concept.get("conceptId", concept.get("concept_id"))
                try:
                    extracted.append(int(value))
                except (TypeError, ValueError):
                    continue
            if extracted:
                return extracted, "concepts_array"
        return [], None

    def _call_llm(self, prompt: str, required_keys: Optional[List[str]] = None) -> LLMCallResult:
        try:
            return coerce_llm_call_result(call_llm(prompt, required_keys=required_keys))
        except TypeError:
            return coerce_llm_call_result(call_llm(prompt))

    def _hydrate_phenotype_summaries(
        self,
        phenotype_ids: List[str],
        thin_candidates: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        thin_by_id = {row.get("phenotype_id"): row for row in thin_candidates if row.get("phenotype_id")}
        hydrated: List[Dict[str, Any]] = []
        for phenotype_id in phenotype_ids:
            thin = dict(thin_by_id.get(phenotype_id) or {})
            summary_result = self.call_tool(
                name="phenotype_fetch_summary",
                arguments={"phenotype_id": phenotype_id},
            )
            full = summary_result.get("full_result") or {}
            summary_payload: Dict[str, Any] = {}
            if isinstance(full.get("summary"), dict):
                summary_payload = dict(full.get("summary") or {})
            elif isinstance(full.get("content"), dict):
                summary_payload = dict(full.get("content") or {})
            elif isinstance(full, dict) and full.get("phenotype_id") == phenotype_id:
                summary_payload = dict(full)
            if summary_result.get("status") == "ok" and not full.get("error") and summary_payload:
                row = dict(thin)
                row.update(summary_payload)
                if not row.get("name"):
                    row["name"] = row.get("phenotype_name") or ""
                hydrated.append(row)
                continue
            if thin:
                hydrated.append(thin)
        return hydrated

    def _compact_text_value(self, value: Any, limit: int = 180) -> str:
        if value in (None, ""):
            return ""
        if isinstance(value, list):
            text = ", ".join(str(item) for item in value if item not in (None, ""))
        elif isinstance(value, dict):
            try:
                text = json.dumps(value, ensure_ascii=True, sort_keys=True)
            except TypeError:
                text = str(value)
        else:
            text = str(value)
        if len(text) > limit:
            return text[:limit] + f"... [truncated {len(text) - limit} chars]"
        return text

    def _build_compact_planning_candidates(self, candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        compact_rows: List[Dict[str, Any]] = []
        for row in candidates:
            if not isinstance(row, dict):
                continue
            compact_rows.append(
                {
                    "phenotype_id": row.get("phenotype_id"),
                    "source_dataset": row.get("source_dataset") or "",
                    "name": row.get("name") or row.get("phenotype_name") or "",
                    "short_description": self._compact_text_value(row.get("short_description"), limit=180),
                    "primary_clinical_topic": self._compact_text_value(row.get("primary_clinical_topic"), limit=120),
                    "phenotype_role": self._compact_text_value(row.get("phenotype_role"), limit=48),
                    "care_setting_scope": self._compact_text_value(row.get("care_setting_scope"), limit=64),
                    "population_scope": self._compact_text_value(row.get("population_scope"), limit=120),
                    "target_vs_context_conditions": self._compact_text_value(row.get("target_vs_context_conditions"), limit=220),
                    "exclude_from_primary_topic_match": self._compact_text_value(row.get("exclude_from_primary_topic_match"), limit=180),
                    "recommendation_summary": self._compact_text_value(row.get("recommendation_summary"), limit=220),
                    "retrieval_keywords": (row.get("retrieval_keywords") or [])[:6],
                    "executable_definition_status": row.get("executable_definition_status") or "",
                    "execution_readiness_score": row.get("execution_readiness_score"),
                    "score": row.get("score"),
                    "score_dense": row.get("score_dense"),
                    "score_sparse": row.get("score_sparse"),
                }
            )
        return compact_rows

    def _topic_tokens(self, value: Any) -> set[str]:
        if value in (None, ""):
            return set()
        if isinstance(value, dict):
            text = " ".join(str(part) for part in value.values() if part not in (None, ""))
        elif isinstance(value, list):
            text = " ".join(str(part) for part in value if part not in (None, ""))
        else:
            text = str(value)
        return {token for token in _TOPIC_TOKEN_RE.findall(text.lower()) if len(token) > 1}

    def _flatten_text(self, value: Any) -> str:
        if value in (None, ""):
            return ""
        if isinstance(value, dict):
            return " ".join(self._flatten_text(part) for part in value.values())
        if isinstance(value, list):
            return " ".join(self._flatten_text(part) for part in value)
        return str(value).strip().lower()

    def _topic_overlap_score(self, query_tokens: set[str], candidate_tokens: set[str]) -> float:
        if not query_tokens or not candidate_tokens:
            return 0.0
        overlap = query_tokens & candidate_tokens
        if not overlap:
            return 0.0
        coverage = len(overlap) / max(1, len(query_tokens))
        precision = len(overlap) / max(1, len(candidate_tokens))
        return (coverage * 2.0) + precision

    def _normalize_clinical_topic_aliases(self, study_intent: str, aliases: Any) -> List[str]:
        if not isinstance(aliases, list):
            return []
        original_text = self._flatten_text(study_intent)
        original_tokens = self._topic_tokens(study_intent)
        normalized: List[str] = []
        seen: set[str] = set()
        for value in aliases:
            alias = self._flatten_text(value)
            if not alias or alias in seen or alias == original_text:
                continue
            alias_tokens = self._topic_tokens(alias)
            if len(alias_tokens) < 1 or len(alias_tokens) > 8:
                continue
            if alias in {"disease", "condition", "diagnosis", "bleeding", "infection", "disorder", "event"}:
                continue
            if len(alias) > 80:
                continue
            if original_tokens and alias_tokens and alias_tokens == original_tokens:
                continue
            normalized.append(alias)
            seen.add(alias)
            if len(normalized) >= 5:
                break
        return normalized

    def _best_alias_overlap(
        self,
        alias_tokens_list: List[tuple[str, set[str]]],
        candidate_tokens: set[str],
    ) -> tuple[float, str]:
        best_score = 0.0
        best_alias = ""
        for alias, alias_tokens in alias_tokens_list:
            score = self._topic_overlap_score(alias_tokens, candidate_tokens)
            if score > best_score:
                best_score = score
                best_alias = alias
        return best_score, best_alias

    def _effective_intent_facets(self, study_intent: str, intent_facets: Dict[str, Any]) -> Dict[str, Any]:
        effective = dict(intent_facets or {})
        text = self._flatten_text(study_intent)
        role_cues_list = [self._flatten_text(item) for item in (effective.get("role_cues") or []) if item not in (None, "")]
        care_setting_cues_list = [self._flatten_text(item) for item in (effective.get("care_setting_cues") or []) if item not in (None, "")]
        population_cues_list = [self._flatten_text(item) for item in (effective.get("population_cues") or []) if item not in (None, "")]

        phenotype_role = self._flatten_text(effective.get("phenotype_role"))
        if phenotype_role in {"", "unknown"}:
            if any(cue in {"medication", "drug", "medication_based", "drug_based"} for cue in role_cues_list):
                effective["phenotype_role"] = "medication_based"
            elif any(cue == "procedure" for cue in role_cues_list):
                effective["phenotype_role"] = "procedure"
            elif any(cue == "diagnosis" for cue in role_cues_list):
                effective["phenotype_role"] = "diagnosis"

        care_setting = self._flatten_text(effective.get("care_setting"))
        if care_setting in {"", "unknown", "any"}:
            if any(cue == "outpatient" for cue in care_setting_cues_list):
                effective["care_setting"] = "outpatient"
            elif any(cue == "inpatient" for cue in care_setting_cues_list):
                effective["care_setting"] = "inpatient"
            elif any(cue in {"ed", "emergency"} for cue in care_setting_cues_list):
                effective["care_setting"] = "ed"

        if any(phrase in text for phrase in ("medication-based", "drug-based", "based on medication", "based on medications", "based on a medication", "based on drug", "based on drugs")):
            effective["phenotype_role"] = "medication_based"
        if any(phrase in text for phrase in ("outpatient", "ambulatory", "clinic", "office visit")):
            effective["care_setting"] = "outpatient"
        elif any(phrase in text for phrase in ("inpatient", "hospitalized", "hospitalisation", "hospitalization", "admission", "hospital stay")):
            effective["care_setting"] = "inpatient"
        elif any(phrase in text for phrase in ("emergency department", "urgent care")):
            effective["care_setting"] = "ed"

        population_cue = self._flatten_text(effective.get("population_cue"))
        if any(cue == "veterans" or cue == "veteran" for cue in population_cues_list) and "veteran" not in population_cue:
            effective["population_cue"] = (effective.get("population_cue") or "").strip() + ("; veterans" if effective.get("population_cue") else "veterans")
        if any(cue == "va" for cue in population_cues_list) and "va" not in population_cue:
            effective["population_cue"] = (effective.get("population_cue") or "").strip() + ("; va" if effective.get("population_cue") else "va")
        if any(token in text for token in ("veteran", "veterans")) and "veteran" not in population_cue:
            effective["population_cue"] = (effective.get("population_cue") or "").strip() + ("; veterans" if effective.get("population_cue") else "veterans")
        if " va " in f" {text} " and "va" not in population_cue:
            effective["population_cue"] = (effective.get("population_cue") or "").strip() + ("; va" if effective.get("population_cue") else "va")
        if any(token in self._flatten_text(effective.get("population_cue")) for token in ("veteran", "va")):
            effective["geography_coding_preference"] = effective.get("geography_coding_preference") or "va"

        raw_aliases = (
            effective.get("clinical_topic_aliases")
            or effective.get("condition_aliases")
            or effective.get("topic_aliases")
            or []
        )
        effective["clinical_topic_aliases"] = self._normalize_clinical_topic_aliases(
            study_intent=study_intent,
            aliases=raw_aliases,
        )

        return effective

    def _is_explicit_procedure_intent(self, study_intent: str, intent_facets: Dict[str, Any]) -> bool:
        text = self._flatten_text(study_intent)
        inferred_role = self._flatten_text(intent_facets.get("phenotype_role"))
        if inferred_role == "procedure":
            return True
        return any(token in text for token in ("repair", "surgery", "surgical", "procedure", "bypass", "post op", "post-op", "postoperative"))

    def _is_explicit_hospitalization_intent(self, study_intent: str, intent_facets: Dict[str, Any]) -> bool:
        text = self._flatten_text(study_intent)
        care_setting = self._flatten_text(intent_facets.get("care_setting"))
        if care_setting == "inpatient":
            return True
        return any(token in text for token in ("hospitalized", "hospitalisation", "hospitalization", "rehospitalization", "rehospitalisation", "inpatient", "admission", "hospital stay"))

    def _candidate_metadata_priority(
        self,
        row: Dict[str, Any],
        intent_facets: Dict[str, Any],
        search_rank: int,
        study_intent: str = "",
        recommendation_role: Optional[str] = None,
        workflow_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        topic_tokens = self._topic_tokens(intent_facets.get("condition_or_topic"))
        alias_tokens_list = [
            (alias, self._topic_tokens(alias))
            for alias in (intent_facets.get("clinical_topic_aliases") or [])
            if alias not in (None, "")
        ]
        role = self._flatten_text(row.get("phenotype_role"))
        care_setting = self._flatten_text(intent_facets.get("care_setting"))
        candidate_care_setting = self._flatten_text(row.get("care_setting_scope"))
        primary_topic_tokens = self._topic_tokens(row.get("primary_clinical_topic"))
        context_tokens = self._topic_tokens(row.get("target_vs_context_conditions"))
        population_scope = self._flatten_text(row.get("population_scope"))
        population_cue = self._flatten_text(intent_facets.get("population_cue"))
        exclude_tags = self._flatten_text(row.get("exclude_from_primary_topic_match"))
        source_dataset = self._flatten_text(row.get("source_dataset"))
        signals_text = self._flatten_text(row.get("signals"))
        name_text = self._flatten_text(row.get("name") or row.get("phenotype_name"))
        short_description = self._flatten_text(row.get("short_description"))
        recommendation_summary = self._flatten_text(row.get("recommendation_summary"))
        retrieval_keywords = self._flatten_text(row.get("retrieval_keywords"))
        combined_text = " ".join(
            part for part in (name_text, short_description, recommendation_summary, signals_text, retrieval_keywords) if part
        )
        procedure_focus_text = " ".join(
            part for part in (
                name_text,
                self._flatten_text(row.get("primary_clinical_topic")),
                role,
            ) if part
        )
        reasons: List[Dict[str, Any]] = []

        score = 0.0
        explicit_procedure_intent = self._is_explicit_procedure_intent(study_intent=study_intent, intent_facets=intent_facets)

        topic_score = self._topic_overlap_score(topic_tokens, primary_topic_tokens)
        if topic_score:
            delta = topic_score * 8.0
            score += delta
            reasons.append({"kind": "topic_primary", "delta": round(delta, 4), "detail": row.get("primary_clinical_topic") or ""})
        context_score = self._topic_overlap_score(topic_tokens, context_tokens)
        if context_score:
            delta = context_score * 2.5
            score += delta
            reasons.append({"kind": "topic_context", "delta": round(delta, 4), "detail": self._compact_text_value(row.get("target_vs_context_conditions"), limit=120)})

        alias_primary_score, matched_primary_alias = self._best_alias_overlap(alias_tokens_list, primary_topic_tokens)
        if alias_primary_score > topic_score and matched_primary_alias:
            delta = alias_primary_score * 7.0
            score += delta
            reasons.append({
                "kind": "dynamic_clinical_alias_match",
                "delta": round(delta, 4),
                "detail": {"alias": matched_primary_alias, "field": "primary_clinical_topic", "topic": row.get("primary_clinical_topic") or ""},
            })
        alias_context_score, matched_context_alias = self._best_alias_overlap(alias_tokens_list, context_tokens)
        if alias_context_score > context_score and matched_context_alias:
            delta = alias_context_score * 2.0
            score += delta
            reasons.append({
                "kind": "dynamic_clinical_alias_context",
                "delta": round(delta, 4),
                "detail": {"alias": matched_context_alias, "field": "target_vs_context_conditions"},
            })

        best_topic_score = max(topic_score, alias_primary_score)
        best_context_score = max(context_score, alias_context_score)
        if topic_tokens and best_topic_score <= 0.0 and best_context_score > 0.0:
            score -= 3.0
            reasons.append({"kind": "context_without_primary", "delta": -3.0, "detail": "topic only matched context fields"})

        intent_role = self._flatten_text(intent_facets.get("phenotype_role"))
        if topic_tokens and best_topic_score <= 0.0 and best_context_score <= 0.0:
            score -= 8.0
            reasons.append({"kind": "topic_mismatch", "delta": -8.0, "detail": row.get("primary_clinical_topic") or ""})
        if intent_role == "diagnosis":
            if "diagnos" in role or role in {"condition", "case"}:
                score += 4.0
                reasons.append({"kind": "role_match", "delta": 4.0, "detail": row.get("phenotype_role") or ""})
            if any(token in role for token in ("procedure", "surgery", "repair")):
                score -= 4.5
                reasons.append({"kind": "role_penalty_procedure", "delta": -4.5, "detail": row.get("phenotype_role") or ""})
            if any(token in role for token in ("severity", "complication", "outcome", "screen", "risk_score")):
                score -= 3.0
                reasons.append({"kind": "role_penalty_non_diagnosis", "delta": -3.0, "detail": row.get("phenotype_role") or ""})
            if any(token in role for token in ("covariate", "comorbid")):
                score -= 3.5
                reasons.append({"kind": "role_penalty_covariate", "delta": -3.5, "detail": row.get("phenotype_role") or ""})
            if "visit" in role:
                score -= 2.5
                reasons.append({"kind": "role_penalty_visit", "delta": -2.5, "detail": row.get("phenotype_role") or ""})
            if (not explicit_procedure_intent) and any(token in procedure_focus_text for token in ("repair", "surgery", "surgical", "bypass", "post op", "post-op", "postoperative")):
                score -= 6.0
                reasons.append({"kind": "disease_vs_procedure_mismatch", "delta": -6.0, "detail": row.get("name") or row.get("primary_clinical_topic") or ""})
            if source_dataset == "ohdsi_phenotype_library" and any(token in procedure_focus_text for token in ("repair", "surgery", "surgical", "bypass", "post op", "post-op", "postoperative")):
                score -= 2.0
                reasons.append({"kind": "native_ohdsi_cannot_override_procedure", "delta": -2.0, "detail": row.get("source_dataset") or ""})

        if intent_role == "medication_based":
            medication_text = any(token in combined_text for token in ("medication", "drug", "med codes", "insulin", "metformin", "antidiabetic", "meglitinide", "prescription", "therapy"))
            medication_signal = "has_code_system:medication" in signals_text or medication_text
            recommendation_role_text = self._flatten_text(recommendation_role)
            focus_stop_tokens = {
                "new", "users", "user", "prior", "exposure", "index", "date", "days", "day", "before",
                "after", "first", "prescription", "dispensing", "with", "without", "therapy", "treated",
                "initiators", "initiator", "cohort", "patients", "patient", "use", "using", "the", "and",
                "for", "from", "in", "medication", "drug", "newuser", "prioruse", "no", "of"
            }
            intent_focus_tokens = {
                token for token in self._topic_tokens(study_intent)
                if token not in focus_stop_tokens and not token.isdigit()
            }
            intent_focus_preview = sorted(intent_focus_tokens)[:6]
            candidate_focus_text = " ".join(
                part for part in (
                    name_text,
                    self._flatten_text(row.get("primary_clinical_topic")),
                    retrieval_keywords,
                ) if part
            )
            candidate_focus_tokens = self._topic_tokens(candidate_focus_text)
            if "medication" in role or "drug" in role:
                score += 8.0
                reasons.append({"kind": "role_match_medication", "delta": 8.0, "detail": row.get("phenotype_role") or ""})
            elif "diagnos" in role or role in {"condition", "case"}:
                score -= 6.0
                reasons.append({"kind": "role_penalty_plain_diagnosis", "delta": -6.0, "detail": row.get("phenotype_role") or ""})
            elif any(token in role for token in ("covariate", "comorbid")):
                score -= 3.5
                reasons.append({"kind": "role_penalty_covariate_for_medication", "delta": -3.5, "detail": row.get("phenotype_role") or ""})
            if medication_signal:
                score += 4.5
                reasons.append({"kind": "medication_evidence", "delta": 4.5, "detail": row.get("name") or row.get("short_description") or ""})
            else:
                score -= 4.0
                reasons.append({"kind": "missing_medication_evidence", "delta": -4.0, "detail": row.get("name") or row.get("short_description") or ""})
            if any(token in role for token in ("procedure", "screen", "severity", "outcome")):
                score -= 3.5
                reasons.append({"kind": "role_penalty_non_medication", "delta": -3.5, "detail": row.get("phenotype_role") or ""})
            if intent_focus_tokens and recommendation_role_text in {"target", "comparator"}:
                focus_overlap = self._topic_overlap_score(intent_focus_tokens, candidate_focus_tokens)
                if focus_overlap > 0.0:
                    delta = focus_overlap * 12.0
                    score += delta
                    reasons.append({
                        "kind": f"{recommendation_role_text}_focus_match",
                        "delta": round(delta, 4),
                        "detail": {"intent_tokens": intent_focus_preview},
                    })
                else:
                    score -= 7.5
                    reasons.append({
                        "kind": f"{recommendation_role_text}_focus_mismatch",
                        "delta": -7.5,
                        "detail": {"intent_tokens": intent_focus_preview},
                    })
                if workflow_type == "cohort_methods":
                    if recommendation_role_text == "comparator":
                        score += 1.5
                        reasons.append({"kind": "workflow_comparator_bias", "delta": 1.5, "detail": workflow_type})
                    elif recommendation_role_text == "target":
                        score += 1.0
                        reasons.append({"kind": "workflow_target_bias", "delta": 1.0, "detail": workflow_type})

        if care_setting and care_setting != "any":
            if candidate_care_setting and care_setting in candidate_care_setting:
                score += 2.0
                reasons.append({"kind": "care_setting_match", "delta": 2.0, "detail": row.get("care_setting_scope") or ""})
            elif candidate_care_setting and candidate_care_setting not in {"any", "unspecified"}:
                score -= 1.5
                reasons.append({"kind": "care_setting_penalty", "delta": -1.5, "detail": row.get("care_setting_scope") or ""})

        if population_cue and population_scope:
            if "veteran" in population_cue and "veteran" in population_scope:
                score += 1.0
                reasons.append({"kind": "population_match_veteran", "delta": 1.0, "detail": row.get("population_scope") or ""})
            if "va" in population_cue and "va" in population_scope:
                score += 1.0
                reasons.append({"kind": "population_match_va", "delta": 1.0, "detail": row.get("population_scope") or ""})
        if "va" in population_cue and "va_cipher" in source_dataset:
            score += 0.75
            reasons.append({"kind": "source_match_va", "delta": 0.75, "detail": row.get("source_dataset") or ""})

        if "context" in exclude_tags:
            score -= 2.0
            reasons.append({"kind": "exclude_context", "delta": -2.0, "detail": row.get("exclude_from_primary_topic_match") or []})
        if "comorbid" in exclude_tags or "covariate" in exclude_tags:
            score -= 3.0
            reasons.append({"kind": "exclude_comorbidity", "delta": -3.0, "detail": row.get("exclude_from_primary_topic_match") or []})
        if any(token in exclude_tags for token in ("procedure", "surgery", "post-op", "postop")):
            score -= 4.0
            reasons.append({"kind": "exclude_procedure", "delta": -4.0, "detail": row.get("exclude_from_primary_topic_match") or []})
        if any(token in exclude_tags for token in ("severity", "complication", "outcome", "screen")):
            score -= 2.5
            reasons.append({"kind": "exclude_non_diagnosis", "delta": -2.5, "detail": row.get("exclude_from_primary_topic_match") or []})

        if "withdrawn" in signals_text or "[w]" in name_text:
            score -= 12.0
            reasons.append({"kind": "status_withdrawn", "delta": -12.0, "detail": row.get("signals") or row.get("name") or ""})
        if "prediction" in signals_text or "prediction" in name_text:
            score -= 4.0
            reasons.append({"kind": "status_prediction", "delta": -4.0, "detail": row.get("signals") or row.get("name") or ""})
        if "screening" in role or "screening" in name_text:
            score -= 2.5
            reasons.append({"kind": "screening_penalty", "delta": -2.5, "detail": row.get("name") or row.get("phenotype_role") or ""})

        readiness_delta = float(row.get("execution_readiness_score") or 0.0) * 0.25
        score += readiness_delta
        reasons.append({"kind": "execution_readiness", "delta": round(readiness_delta, 4), "detail": row.get("execution_readiness_score")})
        rank_delta = max(0.0, 5.0 - float(search_rank)) * 0.02
        score += rank_delta
        reasons.append({"kind": "search_rank_tiebreak", "delta": round(rank_delta, 4), "detail": search_rank})

        return {
            "metadata_score": score,
            "retrieval_score": float(row.get("score") or 0.0),
            "reasons": reasons,
        }

    def _normalize_metadata_exclusions(self, exclude_metadata: Optional[Dict[str, Any]]) -> Dict[str, List[str]]:
        normalized: Dict[str, List[str]] = {}
        if not isinstance(exclude_metadata, dict):
            return normalized
        for key, raw_values in exclude_metadata.items():
            if key in (None, ""):
                continue
            values = raw_values if isinstance(raw_values, list) else [raw_values]
            cleaned = []
            for value in values:
                value_text = self._flatten_text(value)
                if value_text:
                    cleaned.append(value_text)
            if cleaned:
                normalized[str(key)] = sorted(set(cleaned))
        return normalized

    def _candidate_exclusion_reason(self, row: Dict[str, Any], exclude_metadata: Dict[str, List[str]]) -> Optional[str]:
        if not isinstance(row, dict) or not exclude_metadata:
            return None
        for key, disallowed_values in exclude_metadata.items():
            row_value = self._flatten_text(row.get(key))
            if row_value and row_value in set(disallowed_values or []):
                return f"{key}={row_value}"
        return None

    def _apply_metadata_exclusions(
        self,
        candidates: List[Dict[str, Any]],
        exclude_metadata: Optional[Dict[str, Any]],
    ) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
        normalized = self._normalize_metadata_exclusions(exclude_metadata)
        if not normalized:
            return list(candidates or []), {
                "requested": {},
                "excluded_ids": [],
                "excluded_reasons": {},
                "remaining_count": len(candidates or []),
            }
        kept: List[Dict[str, Any]] = []
        excluded_ids: List[str] = []
        excluded_reasons: Dict[str, str] = {}
        for row in candidates or []:
            if not isinstance(row, dict):
                continue
            reason = self._candidate_exclusion_reason(row, normalized)
            phenotype_id = str(row.get("phenotype_id") or "")
            if reason:
                if phenotype_id:
                    excluded_ids.append(phenotype_id)
                    excluded_reasons[phenotype_id] = reason
                continue
            kept.append(row)
        diagnostics = {
            "requested": normalized,
            "excluded_ids": excluded_ids,
            "excluded_reasons": excluded_reasons,
            "remaining_count": len(kept),
        }
        return kept, diagnostics

    def _rerank_planning_candidates(
        self,
        candidates: List[Dict[str, Any]],
        intent_facets: Dict[str, Any],
        study_intent: str = "",
        recommendation_role: Optional[str] = None,
        workflow_type: Optional[str] = None,
    ) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        ranked_rows: List[tuple[float, float, int, Dict[str, Any], Dict[str, Any]]] = []
        for index, row in enumerate(candidates):
            if not isinstance(row, dict):
                continue
            priority = self._candidate_metadata_priority(
                row=row,
                intent_facets=intent_facets,
                search_rank=index,
                study_intent=study_intent,
                recommendation_role=recommendation_role,
                workflow_type=workflow_type,
            )
            metadata_score = float(priority.get("metadata_score") or 0.0)
            retrieval_score = float(priority.get("retrieval_score") or 0.0)
            ranked_rows.append((metadata_score, retrieval_score, -index, row, priority))
        ranked_rows.sort(reverse=True)
        ranked_candidates: List[Dict[str, Any]] = []
        rerank_diagnostics: List[Dict[str, Any]] = []
        for rank_index, (metadata_score, retrieval_score, original_position, row, priority) in enumerate(ranked_rows, start=1):
            ranked_candidates.append(row)
            rerank_diagnostics.append(
                {
                    "rank": rank_index,
                    "original_rank": (-original_position) + 1,
                    "phenotype_id": row.get("phenotype_id"),
                    "name": row.get("name") or row.get("phenotype_name") or "",
                    "metadata_score": round(metadata_score, 4),
                    "retrieval_score": round(retrieval_score, 4),
                    "phenotype_role": row.get("phenotype_role") or "",
                    "primary_clinical_topic": row.get("primary_clinical_topic") or "",
                    "care_setting_scope": row.get("care_setting_scope") or "",
                    "exclude_from_primary_topic_match": row.get("exclude_from_primary_topic_match") or [],
                    "reasons": priority.get("reasons") or [],
                }
            )
        return ranked_candidates, rerank_diagnostics

    def _validate_final_recommendation_payload(
        self,
        llm_payload: Optional[Dict[str, Any]],
        catalog_rows: List[Dict[str, Any]],
    ) -> tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        diagnostics: Dict[str, Any] = {
            "rejected": False,
            "reason": None,
            "invalid_ids": [],
            "duplicate_ids": [],
            "allowed_ids": [row.get("phenotype_id") for row in catalog_rows if row.get("phenotype_id")],
        }
        if not isinstance(llm_payload, dict):
            return llm_payload, diagnostics

        raw_recs = llm_payload.get("phenotype_recommendations")
        if not isinstance(raw_recs, list):
            diagnostics["rejected"] = True
            diagnostics["reason"] = "missing_recommendations"
            return {"plan": llm_payload.get("plan"), "phenotype_recommendations": []}, diagnostics

        if not raw_recs:
            diagnostics["rejected"] = True
            diagnostics["reason"] = "empty_recommendations"
            return {"plan": llm_payload.get("plan"), "phenotype_recommendations": []}, diagnostics

        allowed_set = set(diagnostics["allowed_ids"])
        seen: set[str] = set()
        invalid_ids: List[str] = []
        duplicate_ids: List[str] = []
        valid_unique = 0

        for rec in raw_recs:
            if not isinstance(rec, dict):
                continue
            phenotype_id = rec.get("phenotype_id")
            if phenotype_id in (None, ""):
                continue
            phenotype_id = str(phenotype_id)
            if phenotype_id not in allowed_set:
                invalid_ids.append(phenotype_id)
                continue
            if phenotype_id in seen:
                duplicate_ids.append(phenotype_id)
                continue
            seen.add(phenotype_id)
            valid_unique += 1

        diagnostics["invalid_ids"] = sorted(set(invalid_ids))
        diagnostics["duplicate_ids"] = sorted(set(duplicate_ids))
        diagnostics["valid_unique_count"] = valid_unique
        if diagnostics["invalid_ids"] or diagnostics["duplicate_ids"] or valid_unique <= 0:
            diagnostics["rejected"] = True
            if diagnostics["invalid_ids"]:
                diagnostics["reason"] = "invalid_ids"
            elif diagnostics["duplicate_ids"]:
                diagnostics["reason"] = "duplicate_ids"
            else:
                diagnostics["reason"] = "no_valid_recommendations"
            return {"plan": llm_payload.get("plan"), "phenotype_recommendations": []}, diagnostics

        return llm_payload, diagnostics

    def _build_compact_final_candidates(self, candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        compact_rows: List[Dict[str, Any]] = []
        for row in candidates or []:
            if not isinstance(row, dict):
                continue
            compact_rows.append(
                {
                    "phenotype_id": row.get("phenotype_id"),
                    "source_dataset": row.get("source_dataset"),
                    "name": row.get("name") or row.get("phenotype_name") or "",
                    "short_description": row.get("short_description") or "",
                    "primary_clinical_topic": row.get("primary_clinical_topic") or "",
                    "phenotype_role": row.get("phenotype_role") or "",
                    "care_setting_scope": row.get("care_setting_scope") or "",
                    "population_scope": row.get("population_scope") or "",
                    "recommendation_summary": row.get("recommendation_summary") or "",
                    "executable_definition_status": row.get("executable_definition_status") or "",
                    "execution_readiness_score": row.get("execution_readiness_score"),
                    "score": row.get("score"),
                }
            )
        return compact_rows

    def _build_client_ranked_candidates(self, candidates: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
        """Return a bounded, presentation-safe ranked-candidate slice for review."""
        ranked: List[Dict[str, Any]] = []
        for rank, row in enumerate(candidates[: max(0, limit)], start=1):
            if not isinstance(row, dict) or row.get("phenotype_id") in (None, ""):
                continue
            ranked.append(
                {
                    "rank": rank,
                    "phenotype_id": str(row.get("phenotype_id")),
                    "phenotype_name": row.get("name") or row.get("phenotype_name") or "",
                    "source_dataset": row.get("source_dataset") or "",
                    "short_description": row.get("short_description") or "",
                    "long_description": row.get("long_description") or "",
                    "methodology_summary": row.get("methodology_summary") or "",
                    "recommendation_summary": row.get("recommendation_summary") or "",
                    "computability_status": self._recommendation_computability_status(row),
                    "executable_definition_status": row.get("executable_definition_status") or "",
                    "execution_readiness_score": row.get("execution_readiness_score"),
                    "source_status": self._recommendation_source_status(row),
                    "signals": row.get("signals") or [],
                    "adaptation_notes": row.get("adaptation_notes") or "",
                }
            )
        return ranked

    def _default_final_recommendation_plan(self, study_intent: str) -> str:
        return "Rank phenotypes matching the study intent."

    def _default_final_recommendation_justification(self, row: Dict[str, Any]) -> str:
        phenotype_role = self._flatten_text(row.get("phenotype_role")).replace("_", " ") or "phenotype"
        name = row.get("phenotype_name") or row.get("name") or "selected phenotype"
        justification = f"Selected from the top reranked shortlisted candidates as a clinically aligned {phenotype_role} match."
        if len(justification) > 200:
            return "Selected from the top reranked shortlisted candidates as a clinically aligned match."
        return justification

    @staticmethod
    def _recommendation_computability_status(row: Dict[str, Any]) -> str:
        status = str(row.get("executable_definition_status") or "").strip().lower()
        if status == "native_ohdsi":
            return "circe_available"
        if status in {"codes_only", "narrative_only", "non_ohdsi_logic_only"}:
            return "conversion_required"
        return "not_computable"

    @staticmethod
    def _recommendation_source_status(row: Dict[str, Any]) -> str:
        provenance = row.get("provenance")
        if isinstance(provenance, dict) and str(provenance.get("status") or "").strip():
            return str(provenance.get("status")).strip()
        for signal in row.get("signals") or []:
            text = str(signal or "").strip()
            if text.lower().startswith("status:"):
                return text.split(":", 1)[1].strip()
        return ""

    def _build_deterministic_final_payload(
        self,
        llm_payload: Optional[Dict[str, Any]],
        catalog_rows: List[Dict[str, Any]],
        max_results: int,
        study_intent: str,
    ) -> tuple[Dict[str, Any], Dict[str, Any]]:
        selected_rows = [row for row in catalog_rows[: max(0, max_results)] if isinstance(row, dict)]
        selected_ids = [str(row.get("phenotype_id")) for row in selected_rows if row.get("phenotype_id") not in (None, "")]
        selected_set = set(selected_ids)
        explanation_by_id: Dict[str, Dict[str, Any]] = {}
        duplicate_ids: List[str] = []
        invalid_ids: List[str] = []

        if isinstance(llm_payload, dict):
            raw_recs = llm_payload.get("phenotype_recommendations")
            if isinstance(raw_recs, list):
                for rec in raw_recs:
                    if not isinstance(rec, dict):
                        continue
                    phenotype_id = rec.get("phenotype_id")
                    if phenotype_id in (None, ""):
                        continue
                    phenotype_id = str(phenotype_id)
                    if phenotype_id not in selected_set:
                        invalid_ids.append(phenotype_id)
                        continue
                    if phenotype_id in explanation_by_id:
                        duplicate_ids.append(phenotype_id)
                        continue
                    explanation_by_id[phenotype_id] = rec

        recommendations: List[Dict[str, Any]] = []
        matched_ids: List[str] = []
        defaulted_ids: List[str] = []
        for row in selected_rows:
            phenotype_id = str(row.get("phenotype_id") or "")
            if not phenotype_id:
                continue
            llm_rec = explanation_by_id.get(phenotype_id) or {}
            justification = llm_rec.get("justification") if isinstance(llm_rec.get("justification"), str) else ""
            confidence = llm_rec.get("confidence")
            if not justification.strip():
                justification = self._default_final_recommendation_justification(row)
                defaulted_ids.append(phenotype_id)
            else:
                matched_ids.append(phenotype_id)
            if not isinstance(confidence, (int, float)):
                confidence = None
            recommendations.append(
                {
                    "phenotype_id": phenotype_id,
                    "phenotype_name": row.get("phenotype_name") or row.get("name") or "",
                    "justification": justification[:200],
                    "confidence": float(confidence) if isinstance(confidence, (int, float)) else None,
                    "computability_status": self._recommendation_computability_status(row),
                    "executable_definition_status": row.get("executable_definition_status") or "",
                    "execution_readiness_score": row.get("execution_readiness_score"),
                    "source_dataset": row.get("source_dataset") or "",
                    "source_status": self._recommendation_source_status(row),
                    "signals": row.get("signals") or [],
                    "adaptation_notes": row.get("adaptation_notes") or "",
                    "long_description": row.get("long_description") or "",
                    "methodology_summary": row.get("methodology_summary") or "",
                    "recommendation_summary": row.get("recommendation_summary") or "",
                }
            )

        plan = ""
        if isinstance(llm_payload, dict) and isinstance(llm_payload.get("plan"), str):
            plan = llm_payload.get("plan") or ""
        if not plan.strip():
            plan = self._default_final_recommendation_plan(study_intent)

        payload = {
            "plan": plan[:300],
            "phenotype_recommendations": recommendations,
        }
        diagnostics = {
            "selected_ids": selected_ids,
            "matched_llm_ids": matched_ids,
            "defaulted_ids": defaulted_ids,
            "invalid_llm_ids": sorted(set(invalid_ids)),
            "duplicate_llm_ids": sorted(set(duplicate_ids)),
            "used_llm_justification_count": len(matched_ids),
            "used_default_justification_count": len(defaulted_ids),
        }
        return payload, diagnostics

    def list_tools(self) -> List[Dict[str, Any]]:
        if self._mcp_client is not None:
            return self._mcp_client.list_tools()

        return [
            {
                "name": name,
                "description": "Core tool (fallback when MCP is unavailable).",
                "input_schema": schema,
            }
            for name, schema in self._schemas.items()
        ]

    def call_tool(self, name: str, arguments: Dict[str, Any], confirm: bool = False) -> Dict[str, Any]:
        if name in self._confirmation_required and not confirm:
            return {
                "status": "needs_confirmation",
                "tool": name,
                "warnings": ["Tool execution requires confirmation."],
            }

        if self._mcp_client is not None:
            try:
                result = self._mcp_client.call_tool(name, arguments)
                normalized = self._normalize_result(result)
                return self._wrap_result(name, normalized, warnings=[])
            except Exception as exc:
                return {
                    "status": "error",
                    "tool": name,
                    "warnings": [f"MCP tool call failed: {exc}"],
                }

        if not self._allow_core_fallback:
            return {
                "status": "error",
                "tool": name,
                "warnings": ["MCP client unavailable and core fallback disabled."],
            }

        if name not in self._core_tools:
            return {
                "status": "error",
                "tool": name,
                "warnings": ["Unknown tool name."],
            }

        try:
            result = self._core_tools[name](**arguments)
            normalized = self._normalize_result(result)
            return self._wrap_result(name, normalized, warnings=["Used core fallback (no MCP client)."])
        except Exception as exc:
            return {
                "status": "error",
                "tool": name,
                "warnings": [f"Core tool call failed: {exc}"],
            }

    def run_phenotype_catalog_search_flow(
        self,
        query: str,
        top_k: int = 20,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """Return deterministic phenotype-library search results without LLM ranking.

        This is intentionally distinct from ``phenotype_recommendation``: callers
        explicitly browse local catalog material and choose a phenotype themselves.
        """
        query = str(query or "").strip()
        if not query:
            return {"status": "error", "error": "missing_query"}
        if self._mcp_client is None:
            return {"status": "error", "error": "MCP client unavailable"}
        result = self.call_tool(
            name="phenotype_search",
            arguments={"query": query, "top_k": max(1, min(int(top_k), 100)), "offset": max(0, int(offset))},
        )
        full = result.get("full_result") or {}
        if result.get("status") != "ok" or full.get("error") or not isinstance(full.get("results"), list):
            return {"status": "error", "error": "phenotype_catalog_search_failed", "details": result}
        candidates: List[Dict[str, Any]] = []
        for row in full.get("results") or []:
            if not isinstance(row, dict) or row.get("phenotype_id") in (None, ""):
                continue
            candidates.append({
                "phenotype_id": str(row.get("phenotype_id")),
                "phenotype_name": row.get("phenotype_name") or row.get("name") or "",
                "source_dataset": row.get("source_dataset") or row.get("source") or "",
                "short_description": row.get("short_description") or row.get("description") or "",
                "computability_status": self._recommendation_computability_status(row),
            })
        return {
            "status": "ok",
            "query": query,
            "mode": "deterministic_catalog_search",
            "candidates": candidates,
            "count": len(candidates),
            "offset": max(0, int(offset)),
        }

    def run_phenotype_recommendation_flow(
        self,
        study_intent: str,
        top_k: Optional[int] = None,
        max_results: Optional[int] = None,
        candidate_limit: Optional[int] = None,
        candidate_offset: Optional[int] = None,
        recommendation_role: Optional[str] = None,
        workflow_type: Optional[str] = None,
        exclude_metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if not study_intent:
            return {"status": "error", "error": "missing study_intent"}
        if self._mcp_client is None:
            return {"status": "error", "error": "MCP client unavailable"}
        if top_k is None:
            top_k = int(os.getenv("LLM_RECOMMENDATION_TOP_K", "20"))
        if max_results is None:
            max_results = int(os.getenv("LLM_RECOMMENDATION_MAX_RESULTS", "3"))
        recommendation_role = (str(recommendation_role or "").strip().lower() or None)
        workflow_type = (str(workflow_type or "").strip().lower() or None)
        exclude_metadata = exclude_metadata if isinstance(exclude_metadata, dict) else {}

        search_args = {"query": study_intent, "top_k": top_k}
        if candidate_offset is not None:
            search_args["offset"] = int(candidate_offset)

        self._log_debug(f"phenotype_recommendation: phenotype_search start top_k={top_k} offset={candidate_offset or 0}")
        search_result = self.call_tool(
            name="phenotype_search",
            arguments=search_args,
        )
        self._log_debug(f"phenotype_recommendation: phenotype_search end status={search_result.get('status')}")
        if search_result.get("status") != "ok":
            return {
                "status": "error",
                "error": "phenotype_search_failed",
                "details": search_result,
            }

        full = search_result.get("full_result") or {}
        if full.get("error"):
            payload = {
                "status": "error",
                "error": full.get("error"),
                "details": full,
            }
            if full.get("error") == "phenotype_index_unavailable":
                payload["hint"] = (
                    "Set PHENOTYPE_INDEX_DIR to the phenotype_index directory "
                    "(prefer an absolute path) and verify catalog.jsonl exists."
                )
            return payload
        if "results" not in full and full.get("content"):
            return {
                "status": "error",
                "error": "phenotype_search_failed",
                "details": full,
            }

        retrieved_candidates = full.get("results") or []
        retrieved_count = len(retrieved_candidates)
        all_candidates, exclusion_diagnostics = self._apply_metadata_exclusions(retrieved_candidates, exclude_metadata)
        exclusion_count = len(exclusion_diagnostics)
        if candidate_limit is None:
            candidate_limit = int(os.getenv("LLM_CANDIDATE_LIMIT", "5"))
        candidate_limit = max(0, int(candidate_limit))
        pre_truncation_count = len(all_candidates)
        self._log_debug(
            "phenotype_recommendation: search candidate counts "
            f"before={pre_truncation_count} shortlist_limit={candidate_limit}"
        )

        self._log_debug("phenotype_recommendation: intent prompt bundle fetch start")
        intent_prompt_bundle = self.call_tool(
            name="phenotype_prompt_bundle",
            arguments={"task": "phenotype_recommendation_intent_facets"},
        )
        self._log_debug(
            f"phenotype_recommendation: intent prompt bundle fetch end status={intent_prompt_bundle.get('status')}"
        )
        intent_prompt_full = intent_prompt_bundle.get("full_result") or {}
        if intent_prompt_bundle.get("status") != "ok" or intent_prompt_full.get("error"):
            return {
                "status": "error",
                "error": "phenotype_prompt_bundle_failed",
                "details": intent_prompt_bundle,
            }

        intent_prompt = build_recommendation_intent_facets_prompt(
            overview=intent_prompt_full.get("overview", ""),
            spec=intent_prompt_full.get("spec", ""),
            output_schema=intent_prompt_full.get("output_schema", {}),
            study_intent=study_intent,
        )
        self._log_debug(f"phenotype_recommendation: intent llm start prompt_chars={len(intent_prompt)}")
        intent_llm_result = self._call_llm(
            intent_prompt,
            required_keys=["plan", "intent_facets", "reasoning_notes"],
        )
        self._log_debug(
            "phenotype_recommendation: intent llm end "
            f"status={intent_llm_result.status} seconds={intent_llm_result.duration_seconds:.2f} parse_stage={intent_llm_result.parse_stage}"
        )
        intent_payload = llm_result_payload(intent_llm_result) or getattr(intent_llm_result, "parsed_content", None) or {}
        raw_intent_facets = intent_payload.get("intent_facets")
        intent_facets = raw_intent_facets if isinstance(raw_intent_facets, dict) else {}
        effective_intent_facets = self._effective_intent_facets(study_intent=study_intent, intent_facets=intent_facets)
        if recommendation_role:
            effective_intent_facets["recommendation_role"] = recommendation_role
        if workflow_type:
            effective_intent_facets["workflow_type"] = workflow_type
        raw_intent_notes = intent_payload.get("reasoning_notes")
        if isinstance(raw_intent_notes, list):
            intent_reasoning_notes = [str(note) for note in raw_intent_notes if note not in (None, "")]
        elif isinstance(raw_intent_notes, str) and raw_intent_notes.strip():
            intent_reasoning_notes = [raw_intent_notes.strip()]
        else:
            intent_reasoning_notes = []
        intent_result = {
            "plan": str(intent_payload.get("plan") or "Extract recommendation intent facets from the study intent."),
            "intent_facets": intent_facets,
            "reasoning_notes": intent_reasoning_notes,
            "mode": "llm" if intent_payload else "stub",
        }

        self._log_debug("phenotype_recommendation: plan prompt bundle fetch start")
        plan_prompt_bundle = self.call_tool(
            name="phenotype_prompt_bundle",
            arguments={"task": "phenotype_recommendation_plan"},
        )
        self._log_debug(
            f"phenotype_recommendation: plan prompt bundle fetch end status={plan_prompt_bundle.get('status')}"
        )
        plan_prompt_full = plan_prompt_bundle.get("full_result") or {}
        if plan_prompt_bundle.get("status") != "ok" or plan_prompt_full.get("error"):
            return {
                "status": "error",
                "error": "phenotype_prompt_bundle_failed",
                "details": plan_prompt_bundle,
            }

        planning_budget = self._resolve_recommendation_budget(
            max_results=max_results,
            candidate_limit=candidate_limit,
            available_candidates=len(all_candidates),
        )
        planning_window = planning_budget["planning_window"]
        planning_seed_candidates = all_candidates[:planning_window]
        planning_candidate_ids = [row.get("phenotype_id") for row in planning_seed_candidates if row.get("phenotype_id")]
        planning_hydrated = self._hydrate_phenotype_summaries(planning_candidate_ids, planning_seed_candidates)
        planning_ranked, planning_rerank_diagnostics = self._rerank_planning_candidates(
            planning_hydrated,
            effective_intent_facets,
            study_intent=study_intent,
            recommendation_role=recommendation_role,
            workflow_type=workflow_type,
        )
        planning_budget = self._resolve_recommendation_budget(
            max_results=max_results,
            candidate_limit=candidate_limit,
            available_candidates=len(all_candidates),
            ranked_count=len(planning_ranked),
        )
        planning_top_band = planning_budget["planning_top_band"]
        planner_allowed_candidates = planning_ranked[:planning_top_band] if planning_top_band else []
        planning_candidates = self._build_compact_planning_candidates(planner_allowed_candidates)
        self._log_debug(
            "phenotype_recommendation: planning hydration "
            f"candidates={len(planning_candidate_ids)} hydrated={len(planning_hydrated)} planner_allowed={len(planning_candidates)}"
        )

        plan_prompt = build_prompt(
            overview=plan_prompt_full.get("overview", ""),
            spec=plan_prompt_full.get("spec", ""),
            output_schema=plan_prompt_full.get("output_schema", {}),
            study_intent=study_intent,
            candidates=planning_candidates,
            max_results=max_results,
            task="phenotype_recommendation_plan",
            extra_dynamic={
                "maxShortlist": candidate_limit,
                "intent_facets": effective_intent_facets,
            },
        )
        self._log_debug(
            f"phenotype_recommendation: plan llm start prompt_chars={len(plan_prompt)} candidate_count={len(planning_candidates)}"
        )
        plan_llm_result = self._call_llm(
            plan_prompt,
            required_keys=["plan", "intent_facets", "shortlist_ids", "needs_more_search", "reasoning_notes"],
        )
        self._log_debug(
            "phenotype_recommendation: plan llm end "
            f"status={plan_llm_result.status} seconds={plan_llm_result.duration_seconds:.2f} parse_stage={plan_llm_result.parse_stage}"
        )
        plan_llm_payload = llm_result_payload(plan_llm_result)
        planning = phenotype_recommendation_plan(
            study_intent=study_intent,
            catalog_rows=planning_candidates,
            max_shortlist=candidate_limit,
            llm_result=plan_llm_payload,
        )

        planner_shortlist_ids = planning.get("shortlist_ids") or []
        shortlist_ids, shortlist_enforcement = self._enforce_shortlist_against_rerank(
            shortlist_ids=planner_shortlist_ids,
            ranked_candidates=planning_ranked,
            intent_facets=effective_intent_facets,
            study_intent=study_intent,
            max_results=max_results,
            max_shortlist=candidate_limit,
        )
        if shortlist_enforcement.get("enforced"):
            planning["shortlist_ids"] = shortlist_ids
        hydrated_candidates = self._hydrate_phenotype_summaries(shortlist_ids, all_candidates)
        planning["reasoning_notes"] = self._build_shortlist_reasoning_notes(
            shortlist_rows=hydrated_candidates,
            intent_facets=effective_intent_facets,
            shortlist_enforcement=shortlist_enforcement,
        )
        self._log_debug(
            "phenotype_recommendation: candidate hydration "
            f"shortlist={len(shortlist_ids)} hydrated={len(hydrated_candidates)}"
        )

        selected_candidates = [row for row in hydrated_candidates[: max(0, max_results)] if isinstance(row, dict)]
        strict_role_match_kind = None
        role_match_candidate_ids: List[str] = []
        selected_role_match_ids: List[str] = []
        if (
            workflow_type == "cohort_methods"
            and recommendation_role in {"target", "comparator"}
            and self._flatten_text(effective_intent_facets.get("phenotype_role")) == "medication_based"
        ):
            strict_role_match_kind = f"{recommendation_role}_focus_match"
            role_match_candidate_ids = [
                str(item.get("phenotype_id"))
                for item in planning_rerank_diagnostics
                if any(
                    isinstance(reason, dict) and reason.get("kind") == strict_role_match_kind
                    for reason in (item.get("reasons") or [])
                )
                and item.get("phenotype_id") not in (None, "")
            ]
            if role_match_candidate_ids:
                selected_candidates = [
                    row for row in selected_candidates
                    if str(row.get("phenotype_id") or "") in set(role_match_candidate_ids)
                ]
                selected_role_match_ids = [str(row.get("phenotype_id") or "") for row in selected_candidates if row.get("phenotype_id") not in (None, "")]
            else:
                selected_candidates = []
        compact_final_candidates = self._build_compact_final_candidates(selected_candidates)

        skip_final_reason = None
        final_prompt = ""
        if not compact_final_candidates:
            skip_final_reason = "no_direct_role_match" if strict_role_match_kind else "no_viable_candidates_after_rerank"
            self._log_debug(f"phenotype_recommendation: final llm skipped reason={skip_final_reason}")
            llm_result = LLMCallResult(
                status=f"skipped_{skip_final_reason}",
                duration_seconds=0.0,
                error=skip_final_reason,
                parse_stage="skipped",
                request_mode="chat_completions",
                schema_valid=False,
            )
        else:
            self._log_debug("phenotype_recommendation: final prompt bundle fetch start")
            prompt_bundle = self.call_tool(
                name="phenotype_prompt_bundle",
                arguments={"task": "phenotype_recommendations"},
            )
            self._log_debug(f"phenotype_recommendation: final prompt bundle fetch end status={prompt_bundle.get('status')}")
            prompt_full = prompt_bundle.get("full_result") or {}
            if prompt_bundle.get("status") != "ok" or prompt_full.get("error"):
                return {
                    "status": "error",
                    "error": "phenotype_prompt_bundle_failed",
                    "details": prompt_bundle,
                }

            final_prompt = build_prompt(
                overview=prompt_full.get("overview", ""),
                spec=prompt_full.get("spec", ""),
                output_schema=prompt_full.get("output_schema", {}),
                study_intent=study_intent,
                candidates=compact_final_candidates,
                max_results=max_results,
                task="phenotype_recommendations",
                extra_dynamic={"intent_facets": effective_intent_facets},
            )
            self._log_debug(
                f"phenotype_recommendation: final llm start prompt_chars={len(final_prompt)} candidate_count={len(compact_final_candidates)}"
            )
            llm_result = self._call_llm(final_prompt, required_keys=["plan", "phenotype_recommendations"])
            self._log_debug(
                "phenotype_recommendation: final llm end "
                f"status={llm_result.status} seconds={llm_result.duration_seconds:.2f} parse_stage={llm_result.parse_stage}"
            )

        catalog_rows = []
        for row in selected_candidates:
            if not isinstance(row, dict):
                continue
            catalog_rows.append(
                {
                    "phenotype_id": row.get("phenotype_id"),
                    "phenotype_name": row.get("name") or row.get("phenotype_name") or "",
                    "name": row.get("name") or row.get("phenotype_name") or "",
                    "short_description": row.get("short_description"),
                    "primary_clinical_topic": row.get("primary_clinical_topic"),
                    "phenotype_role": row.get("phenotype_role"),
                    "source_dataset": row.get("source_dataset"),
                    "executable_definition_status": row.get("executable_definition_status"),
                    "execution_readiness_score": row.get("execution_readiness_score"),
                    "provenance": row.get("provenance"),
                    "signals": row.get("signals") or [],
                    "adaptation_notes": row.get("adaptation_notes"),
                    "long_description": row.get("long_description"),
                    "methodology_summary": row.get("methodology_summary"),
                    "recommendation_summary": row.get("recommendation_summary"),
                }
            )
        llm_payload = llm_result_payload(llm_result)
        validated_llm_payload, final_validation = self._validate_final_recommendation_payload(llm_payload, catalog_rows)
        if final_validation.get("rejected"):
            self._log_debug(
                "phenotype_recommendation: final validation rejected "
                f"reason={final_validation.get('reason')} invalid_ids={final_validation.get('invalid_ids')} duplicates={final_validation.get('duplicate_ids')}"
            )

        deterministic_llm_payload, final_deterministic = self._build_deterministic_final_payload(
            llm_payload=llm_payload,
            catalog_rows=catalog_rows,
            max_results=max_results,
            study_intent=study_intent,
        )
        effective_final_payload = None if llm_payload is None else deterministic_llm_payload
        core_result = phenotype_recommendations(
            protocol_text=study_intent,
            catalog_rows=catalog_rows,
            max_results=max_results,
            llm_result=effective_final_payload,
        )
        deterministic_rows = {
            str(row.get("phenotype_id")): row
            for row in deterministic_llm_payload.get("phenotype_recommendations") or []
            if isinstance(row, dict) and row.get("phenotype_id") not in (None, "")
        }
        for recommendation in core_result.get("phenotype_recommendations") or []:
            if not isinstance(recommendation, dict):
                continue
            metadata = deterministic_rows.get(str(recommendation.get("phenotype_id") or ""))
            if not metadata:
                continue
            for key in (
                "computability_status",
                "executable_definition_status",
                "execution_readiness_score",
                "source_dataset",
                "source_status",
                "signals",
                "adaptation_notes",
                "long_description",
                "methodology_summary",
                "recommendation_summary",
            ):
                recommendation[key] = metadata.get(key)
        llm_used = bool(final_deterministic.get("used_llm_justification_count"))
        if llm_used:
            fallback_reason = None
            fallback_mode = None
        else:
            if skip_final_reason:
                fallback_reason = skip_final_reason
                fallback_mode = core_result.get("mode")
            else:
                fallback_reason = self._fallback_reason_for_llm(llm_result) if llm_payload is None else "llm_explanations_unusable"
                fallback_mode = "stub" if llm_payload is None else core_result.get("mode")
        if fallback_reason:
            self._log_debug(f"phenotype_recommendation: fallback chosen reason={fallback_reason} mode={fallback_mode}")

        final_diagnostics = self._llm_diagnostics(llm_result)
        planning_diagnostics = self._llm_diagnostics(plan_llm_result)
        intent_diagnostics = self._llm_diagnostics(intent_llm_result)
        diagnostics = dict(final_diagnostics)
        diagnostics["intent_facets"] = intent_diagnostics
        diagnostics["planning"] = planning_diagnostics
        diagnostics["planning_rerank"] = {
            "intent_facets_raw": intent_facets,
            "intent_facets_effective": effective_intent_facets,
            "recommendation_role": recommendation_role,
            "workflow_type": workflow_type,
            "candidate_count": len(planning_rerank_diagnostics),
            "planner_allowed_count": len(planning_candidates),
            "planner_allowed_ids": [row.get("phenotype_id") for row in planner_allowed_candidates if row.get("phenotype_id")],
            "shortlist_enforcement": shortlist_enforcement,
            "candidates": planning_rerank_diagnostics,
        }
        diagnostics["candidate_exclusions"] = exclusion_diagnostics
        diagnostics["effective_limits"] = {
            "top_k": top_k,
            "candidate_offset": candidate_offset or 0,
            "candidate_limit": candidate_limit,
            "max_results": max_results,
            "planning_window": planning_window,
            "planning_top_band": planning_top_band,
            "strict_top_k": shortlist_enforcement.get("strict_top_k"),
        }
        diagnostics["stage_counts"] = {
            "retrieved": retrieved_count,
            "after_metadata_exclusions": len(all_candidates),
            "metadata_excluded": exclusion_count,
            "planning_window": len(planning_seed_candidates),
            "planning_reranked": len(planning_ranked),
            "planner_allowed": len(planning_candidates),
            "shortlist": len(shortlist_ids),
            "hydrated_shortlist": len(hydrated_candidates),
            "selected_for_final": len(selected_candidates),
            "final_recommendations": len(core_result.get("phenotype_recommendations") or []),
        }
        diagnostics["role_match_gate"] = {
            "required_kind": strict_role_match_kind,
            "matched_candidate_ids": role_match_candidate_ids,
            "selected_candidate_ids": selected_role_match_ids if selected_role_match_ids else [str(row.get("phenotype_id") or "") for row in selected_candidates if row.get("phenotype_id") not in (None, "")],
            "skip_reason": skip_final_reason,
        }
        diagnostics["final_validation"] = final_validation
        diagnostics["final_deterministic"] = final_deterministic
        diagnostics["final"] = final_diagnostics

        return {
            "status": "ok",
            "search": full,
            "intent_facets": intent_result,
            "planning": planning,
            "llm_used": llm_used,
            "llm_status": llm_result.status,
            "fallback_reason": fallback_reason,
            "fallback_mode": fallback_mode,
            "candidate_limit": candidate_limit,
            "candidate_offset": candidate_offset or 0,
            "recommendation_role": recommendation_role,
            "workflow_type": workflow_type,
            "candidate_count": len(hydrated_candidates),
            "candidate_count_before_truncation": pre_truncation_count,
            "plan_prompt_length_chars": len(plan_prompt),
            "prompt_length_chars": len(final_prompt),
            "recommendations": core_result,
            # This is the bounded, agent-planned shortlist for client review—not
            # the earlier deterministic rerank window.
            "ranked_candidates": self._build_client_ranked_candidates(hydrated_candidates, candidate_limit),
            # The broader retrieval-ranked slice remains available as a distinct,
            # explicitly non-agent-endorsed review surface.
            "retrieval_ranked_candidates": self._build_client_ranked_candidates(planning_ranked, planning_window),
            "diagnostics": diagnostics,
        }

    @staticmethod
    def _composition_seed(snapshot: Dict[str, Any], presentation: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Return narrowly recognized, unconfirmed composition guidance only."""
        source = snapshot.get("source_payload") if isinstance(snapshot.get("source_payload"), dict) else {}
        algorithm = source.get("algorithm") if isinstance(source.get("algorithm"), dict) else {}
        text = " ".join(str(value or "") for value in (snapshot.get("title"), source.get("description"), algorithm.get("algorithmDesc"), presentation.get("plain_language_summary"))).lower()
        if "ace" not in text or "cough" not in text:
            return None
        return {
            "composition_type": "exposure_followed_by_outcome", "status": "unconfirmed",
            "components": [{"role": "index_exposure", "label": "ACE inhibitor exposure", "evidence_source": "selected phenotype narrative"}, {"role": "follow_on_condition", "label": "Cough", "evidence_source": "selected phenotype narrative"}],
            "relationship": {"type": "follows", "anchor": "index_exposure", "target": "follow_on_condition", "window": "requires_user_confirmation"},
            "unresolved_decisions": ["ACE inhibitor concept policy", "post-exposure risk window", "baseline cough exclusion", "outcome occurrence rule", "case-only versus comparative design"],
            "emitter_support": {"status": "supported", "reason": "The deterministic emitter supports a reviewed Drug exposure followed by a reviewed Condition outcome within a confirmed window."},
            "guardrail": "This is review guidance only. It does not select concepts, merge Circe definitions, or emit a cohort definition.",
        }

    def _composition_component_recommendations(self, source_phenotype_id: str, composition_seed: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if not isinstance(composition_seed, dict):
            return []
        output: List[Dict[str, Any]] = []
        for component in composition_seed.get("components") or []:
            if not isinstance(component, dict) or component.get("role") != "follow_on_condition":
                continue
            query = str(component.get("label") or "").strip()
            if not query:
                continue
            result = self.call_tool("phenotype_search", {"query": query, "top_k": 3, "offset": 0})
            full = result.get("full_result") or {}
            candidates = []
            if result.get("status") == "ok" and not full.get("error"):
                for row in full.get("results") or []:
                    if isinstance(row, dict) and row.get("phenotype_id") != source_phenotype_id:
                        candidates.append({"phenotype_id": row.get("phenotype_id"), "phenotype_name": row.get("name") or row.get("phenotype_name") or "", "source_dataset": row.get("source_dataset") or "", "computability_status": self._recommendation_computability_status(row), "short_description": row.get("short_description") or ""})
            for candidate in candidates[:3]:
                presented = self.call_tool("phenotype_present", {"phenotype_id": candidate["phenotype_id"]})
                presented_full = presented.get("full_result") or {}
                if presented.get("status") == "ok" and isinstance(presented_full.get("presentation"), dict):
                    candidate["presentation"] = dict(presented_full["presentation"])
            search_ok = result.get("status") == "ok" and not full.get("error")
            output.append({"role": component["role"], "query": query, "candidates": candidates[:3], "status": "ok" if search_ok and candidates else "no_candidates" if search_ok else "unavailable"})
        return output

    def run_phenotype_conversion_prepare_flow(
        self,
        phenotype_id: str,
        recommendation_context: Optional[Dict[str, Any]] = None,
        check_vocabulary_database: bool = True,
        expected_domains: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Assemble immutable source evidence for a review-gated conversion or composition."""
        phenotype_id = str(phenotype_id or "").strip()
        if not phenotype_id:
            return {"status": "error", "error": "missing_phenotype_id"}
        if self._mcp_client is None:
            return {"status": "error", "error": "mcp_client_unavailable"}
        payloads: Dict[str, Dict[str, Any]] = {}
        for tool_name, arguments, key in (
            ("phenotype_fetch_source_snapshot", {"phenotype_id": phenotype_id}, "snapshot"),
            ("phenotype_present", {"phenotype_id": phenotype_id}, "presentation"),
            ("phenotype_conversion_readiness", {"phenotype_id": phenotype_id, "check_vocabulary_database": bool(check_vocabulary_database)}, "readiness"),
            ("phenotype_code_mapping_evidence", {"phenotype_id": phenotype_id, "check_vocabulary_database": bool(check_vocabulary_database), "expected_domains": [str(domain).strip() for domain in expected_domains or [] if str(domain).strip()]}, "mapping_evidence"),
        ):
            result = self.call_tool(name=tool_name, arguments=arguments)
            full = result.get("full_result") or {}
            if result.get("status") != "ok" or full.get("error") or not isinstance(full.get(key), dict):
                return {"status": "error", "error": "conversion_prepare_tool_failed", "tool": tool_name, "details": result}
            payloads[key] = dict(full[key])
        readiness = payloads["readiness"]
        action_class = str(readiness.get("action_class") or "not_supported")
        composition_seed = self._composition_seed(payloads["snapshot"], payloads["presentation"])
        return {"status": "ok", "phenotype_id": phenotype_id, "recommendation_context": recommendation_context if isinstance(recommendation_context, dict) else {}, "review_required": action_class != "direct", "source_snapshot": payloads["snapshot"], "presentation": payloads["presentation"], "readiness": readiness, "mapping_evidence": payloads["mapping_evidence"], "composition_seed": composition_seed, "component_recommendations": self._composition_component_recommendations(phenotype_id, composition_seed), "next_action": "use_directly" if action_class == "direct" else "start_review_gated_conversion" if action_class != "not_supported" else "inspect_evidence_or_create"}

    def run_phenotype_definition_flow(
        self,
        phenotype_id: str,
        allow_make_computable: bool = True,
        recommendation_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        phenotype_id = str(phenotype_id or "").strip()
        if not phenotype_id:
            return {"status": "error", "error": "missing_phenotype_id"}
        if self._mcp_client is None:
            return {"status": "error", "error": "mcp_client_unavailable"}

        summary_result = self.call_tool(name="phenotype_fetch_summary", arguments={"phenotype_id": phenotype_id})
        summary_full = summary_result.get("full_result") or {}
        summary = summary_full.get("summary") if isinstance(summary_full.get("summary"), dict) else summary_full.get("content") if isinstance(summary_full.get("content"), dict) else summary_full
        if summary_result.get("status") != "ok" or not isinstance(summary, dict) or summary_full.get("error"):
            return {"status": "error", "error": "phenotype_summary_fetch_failed", "details": summary_result}
        source_status = self._recommendation_computability_status(summary)
        name = summary.get("name") or summary.get("phenotype_name") or phenotype_id
        snapshot_result = self.call_tool(name="phenotype_fetch_source_snapshot", arguments={"phenotype_id": phenotype_id})
        snapshot_full = snapshot_result.get("full_result") or {}
        source_snapshot = snapshot_full.get("snapshot") if isinstance(snapshot_full.get("snapshot"), dict) else {}
        review_evidence = self._phenotype_review_evidence(summary, phenotype_id, name, source_status, source_snapshot)
        if source_status != "circe_available":
            return {
                "status": "unavailable",
                "phenotype_id": phenotype_id,
                "phenotype_name": name,
                "computability_status": source_status,
                "review_evidence": review_evidence,
                "error": "conversion_required" if source_status == "conversion_required" else "conversion_not_available",
                "message": "ACP cannot return a validated executable Circe definition without the review-gated conversion workflow.",
                "conversion": {"performed": False, "recommendation_context": recommendation_context if isinstance(recommendation_context, dict) else {}},
            }
        definition_result = self.call_tool(name="phenotype_fetch_definition", arguments={"phenotype_id": phenotype_id, "truncate": False})
        definition_full = definition_result.get("full_result") or {}
        circe_json = definition_full.get("definition") if isinstance(definition_full.get("definition"), dict) else definition_full.get("content") if isinstance(definition_full.get("content"), dict) else definition_full
        if definition_result.get("status") != "ok" or not isinstance(circe_json, dict) or definition_full.get("error"):
            return {"status": "unavailable", "phenotype_id": phenotype_id, "phenotype_name": name,
                    "computability_status": "not_computable", "review_evidence": review_evidence,
                    "error": "phenotype_definition_fetch_failed", "message": "Source evidence is available, but the indexed executable definition could not be retrieved.",
                    "conversion": {"performed": False}}
        if not isinstance(circe_json.get("PrimaryCriteria"), dict) or not isinstance(circe_json.get("ConceptSets"), list):
            return {"status": "unavailable", "phenotype_id": phenotype_id, "phenotype_name": name,
                    "computability_status": "not_computable", "review_evidence": review_evidence,
                    "error": "malformed_circe_definition", "message": "Indexed provider data is not a complete Circe definition.", "conversion": {"performed": False}}
        canonical = json.dumps(circe_json, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        return {
            "status": "ok", "phenotype_id": phenotype_id, "phenotype_name": name,
            "computability_status": "circe_available", "definition_source": "phenotype_library",
            "definition_revision": "indexed_artifact", "definition_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
            "review_evidence": review_evidence,
            "circe_json": circe_json,
            "conversion": {"performed": False, "source_phenotype_id": phenotype_id, "capr_code": None, "validation": {"status": "structural_passed", "messages": []}},
        }

    @staticmethod
    def _phenotype_review_evidence(
        summary: Dict[str, Any], phenotype_id: str, name: str, computability_status: str,
        source_snapshot: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Return bounded deterministic source evidence for a human review panel."""
        def clipped(value: Any, limit: int) -> str:
            value = str(value or "").strip()
            return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"

        def records(value: Any) -> List[Dict[str, Any]]:
            return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []

        code_systems = []
        for system in records(summary.get("code_systems"))[:10]:
            codes = system.get("codes") if isinstance(system.get("codes"), list) else []
            code_systems.append({
                "name": clipped(system.get("system_name") or system.get("name") or system.get("system_id"), 160),
                "code_count": len(codes),
                "labels": [clipped(label, 80) for label in system.get("labels", [])[:5] if str(label).strip()],
            })
        source_snapshot = source_snapshot if isinstance(source_snapshot, dict) else {}
        source_payload = source_snapshot.get("source_payload") if isinstance(source_snapshot.get("source_payload"), dict) else {}
        algorithm = source_payload.get("algorithm") if isinstance(source_payload.get("algorithm"), dict) else {}
        provenance = summary.get("provenance") if isinstance(summary.get("provenance"), dict) else {}
        publications = []
        for publication in records(provenance.get("publications"))[:3]:
            publications.append({
                "title": clipped(publication.get("title"), 320),
                "link": clipped(publication.get("link"), 800),
            })
        sources = []
        for source in provenance.get("sources", [])[:5] if isinstance(provenance.get("sources"), list) else []:
            if isinstance(source, list):
                sources.extend(clipped(item, 160) for item in source[:5] if str(item).strip())
            elif str(source).strip():
                sources.append(clipped(source, 160))
        source_authors = provenance.get("authors", []) if isinstance(provenance.get("authors"), list) else []
        if not source_authors and isinstance(algorithm.get("authors"), list):
            source_authors = [record.get("author", {}).get("name") if isinstance(record.get("author"), dict) else record.get("name") for record in algorithm.get("authors", []) if isinstance(record, dict)]
        acknowledgement = clipped(algorithm.get("publicationAcknowledgement"), 800)
        if acknowledgement and not publications:
            publications.append({"title": acknowledgement, "link": ""})
        algorithm_narrative = clipped(algorithm.get("algorithmDesc"), 2400)
        return {
            "phenotype_id": phenotype_id,
            "phenotype_name": clipped(name, 320),
            "source_dataset": clipped(summary.get("source_dataset"), 120),
            "computability_status": computability_status,
            "executable_definition_status": clipped(summary.get("executable_definition_status"), 120),
            "execution_readiness_score": summary.get("execution_readiness_score") if isinstance(summary.get("execution_readiness_score"), (int, float)) else None,
            "short_description": clipped(summary.get("short_description"), 800),
            "clinical_description": clipped(summary.get("long_description") or algorithm_narrative or summary.get("methodology_summary") or source_payload.get("description"), 2400),
            "methodology_summary": clipped(summary.get("methodology_summary") or algorithm_narrative, 1200),
            "population_description": clipped(algorithm.get("populationDesc"), 1200),
            "validation_description": clipped(algorithm.get("validationDescription"), 1200),
            "recommendation_summary": clipped(summary.get("recommendation_summary"), 800),
            "adaptation_notes": clipped(summary.get("adaptation_notes"), 1200),
            "code_systems": code_systems,
            "provenance": {
                "version": clipped(provenance.get("version") or source_snapshot.get("source_revision"), 120),
                "modified_at": clipped(provenance.get("modified_at") or source_snapshot.get("source_modified_at"), 120),
                "authors": [clipped(author, 160) for author in source_authors[:5] if str(author).strip()],
                "sources": sources[:10],
                "publications": publications,
            },
        }

    def run_cohort_methods_specs_recommendation_flow(
        self,
        analytic_settings_description: str,
        study_intent: str = "",
    ) -> Dict[str, Any]:
        import re as _re

        from study_agent_core.cohort_methods_spec_validation import (
            LLM_FILLED_SECTIONS,
            backfill_section_from_defaults,
            cohort_methods_spec_to_shell_recommendation,
            validate_section,
            validate_cohort_methods_spec,
        )

        if self._mcp_client is None:
            raise RuntimeError("MCP client unavailable")

        bundle = self.call_tool(name="cohort_methods_prompt_bundle", arguments={})
        if bundle.get("status") != "ok":
            raise RuntimeError(f"cohort_methods_prompt_bundle failed: {bundle}")
        bundle_full = bundle.get("full_result") or {}
        defaults_spec: Dict[str, Any] = bundle_full.get("defaults_spec", {})
        analysis_template: str = (
            bundle_full.get("analysis_specifications_template")
            or bundle_full.get("annotated_template", "")
        )
        json_field_descriptions: str = bundle_full.get("json_field_descriptions", "")
        instruction: str = bundle_full.get("instruction_template", "")
        output_style: str = bundle_full.get("output_style_template", "")

        defaults_snapshot: Dict[str, Any] = {}
        input_method = "typed_text"
        profile_name_default = "Recommended from free-text description"

        diagnostics: Dict[str, Any] = {
            "llm_parse_stage": "ok",
            "schema_valid": True,
            "failed_sections": [],
            "latency_ms": 0,
        }

        def _fallback(status: str, *, reason: Optional[str] = None) -> Dict[str, Any]:
            recommendation = cohort_methods_spec_to_shell_recommendation(
                cohort_methods_spec=defaults_spec,
                raw_description=analytic_settings_description or "",
                defaults_snapshot=defaults_snapshot,
                profile_name=defaults_spec.get("description") or defaults_spec.get("name") or profile_name_default,
                input_method=input_method,
                rec_status="backfilled",
            )
            if reason:
                diagnostics["reason"] = reason
            diagnostics["schema_valid"] = False
            return {
                "status": status,
                "recommendation": recommendation,
                "cohort_methods_specifications": defaults_spec,
                "section_rationales": {s: {"rationale": "", "confidence": "low"} for s in LLM_FILLED_SECTIONS},
                "diagnostics": diagnostics,
            }

        if not analytic_settings_description or not analytic_settings_description.strip():
            diagnostics["llm_parse_stage"] = "json_extract_failed"
            return _fallback("llm_parse_error", reason="analytic_settings_description is required")

        prompt_parts = [
            instruction,
            "",
            "<Text>",
            analytic_settings_description.strip(),
            "</Text>",
            "",
            "<Study Intent>",
            (study_intent or "").strip(),
            "</Study Intent>",
            "",
            "<Analysis Specifications Template>",
            analysis_template,
            "</Analysis Specifications Template>",
            "",
            "<JSON Fields Descriptions>",
            json_field_descriptions,
            "</JSON Fields Descriptions>",
            "",
            output_style,
        ]
        prompt = "\n".join(prompt_parts)

        llm_result = self._call_llm(prompt, required_keys=["specifications", "sectionRationales"])
        diagnostics.update(self._llm_diagnostics(llm_result))

        payload: Optional[Dict[str, Any]] = getattr(llm_result, "parsed_content", None)
        if payload is None:
            extract_source = getattr(llm_result, "content_text", None) or getattr(llm_result, "raw_response", None) or ""
            match = _re.search(r"```json\s*(\{.*?\})\s*```", extract_source, flags=_re.DOTALL)
            if match:
                try:
                    payload = json.loads(match.group(1))
                except Exception:
                    payload = None
                    diagnostics["llm_parse_stage"] = "json_decode_failed"
            else:
                diagnostics["llm_parse_stage"] = "json_extract_failed"

        if not isinstance(payload, dict) or "specifications" not in payload:
            return _fallback("llm_parse_error")

        spec = payload.get("specifications") or {}
        ok_top, missing = validate_cohort_methods_spec(spec)
        if not ok_top:
            diagnostics["llm_parse_stage"] = "schema_validation_failed"
            diagnostics["missing_keys"] = missing
            return _fallback("schema_validation_error")

        rationale_section_map = {
            "getDbCohortMethodDataArgs": "study_population",
            "createStudyPopArgs": "study_population",
            "propensityScoreAdjustment": "propensity_score_adjustment",
            "fitOutcomeModelArgs": "outcome_model",
        }
        rationales_in = payload.get("sectionRationales") or {}
        rationales_out: Dict[str, Dict[str, Any]] = {}
        for rationale_section in ("study_population", "time_at_risk", "propensity_score_adjustment", "outcome_model"):
            incoming = rationales_in.get(rationale_section) if isinstance(rationales_in, dict) else None
            if isinstance(incoming, dict):
                rationales_out[rationale_section] = {
                    "rationale": str(incoming.get("rationale", "")),
                    "confidence": incoming.get("confidence", "low") if incoming.get("confidence") in {"high", "medium", "low"} else "low",
                }
            else:
                rationales_out[rationale_section] = {"rationale": "", "confidence": "low"}

        for section in LLM_FILLED_SECTIONS:
            rationale_section = rationale_section_map.get(section, section)

            section_value = spec.get(section)
            if section == "propensityScoreAdjustment" and section not in spec:
                section_value = {
                    "trimByPsArgs": spec.get("trimByPsArgs"),
                    "matchOnPsArgs": spec.get("matchOnPsArgs"),
                    "stratifyByPsArgs": spec.get("stratifyByPsArgs"),
                    "createPsArgs": spec.get("createPsArgs"),
                }
            ok_sec, violations = validate_section(section, section_value)
            if not ok_sec:
                if section == "propensityScoreAdjustment" and section not in defaults_spec:
                    for ps_section in ("trimByPsArgs", "matchOnPsArgs", "stratifyByPsArgs", "createPsArgs"):
                        spec[ps_section] = deepcopy(defaults_spec.get(ps_section))
                else:
                    spec = backfill_section_from_defaults(spec, defaults_spec, section)
                diagnostics["failed_sections"].append(section)
                rationales_out[rationale_section] = {
                    "rationale": (rationales_out[rationale_section].get("rationale") or "") + f" [backfilled: {'; '.join(violations)}]",
                    "confidence": "low",
                }

        rec_status = "backfilled" if diagnostics["failed_sections"] else "received"
        recommendation = cohort_methods_spec_to_shell_recommendation(
            cohort_methods_spec=spec,
            raw_description=analytic_settings_description,
            defaults_snapshot=defaults_snapshot,
            profile_name=spec.get("description") or spec.get("name") or profile_name_default,
            input_method=input_method,
            rec_status=rec_status,
        )
        return {
            "status": "ok",
            "recommendation": recommendation,
            "cohort_methods_specifications": spec,
            "section_rationales": rationales_out,
            "diagnostics": diagnostics,
        }

    def run_phenotype_recommendation_advice_flow(
        self,
        study_intent: str,
    ) -> Dict[str, Any]:
        if not study_intent:
            return {"status": "error", "error": "missing study_intent"}
        if self._mcp_client is None:
            return {"status": "error", "error": "MCP client unavailable"}

        prompt_bundle = self.call_tool(
            name="phenotype_recommendation_advice",
            arguments={},
        )
        prompt_full = prompt_bundle.get("full_result") or {}
        if prompt_bundle.get("status") != "ok" or prompt_full.get("error"):
            return {
                "status": "error",
                "error": "phenotype_recommendation_advice_prompt_failed",
                "details": prompt_bundle,
            }

        prompt = build_advice_prompt(
            overview=prompt_full.get("overview", ""),
            spec=prompt_full.get("spec", ""),
            output_schema=prompt_full.get("output_schema", {}),
            study_intent=study_intent,
        )
        llm_result = self._call_llm(prompt, required_keys=["advice"])
        llm_payload = llm_result_payload(llm_result)
        core_result = phenotype_recommendation_advice(
            study_intent=study_intent,
            llm_result=llm_payload,
        )

        return {
            "status": "ok",
            "llm_used": llm_payload is not None,
            "llm_status": llm_result.status,
            "fallback_reason": None if llm_payload is not None else self._fallback_reason_for_llm(llm_result),
            "fallback_mode": None if llm_payload is not None else core_result.get("mode"),
            "advice": core_result,
            "diagnostics": self._llm_diagnostics(llm_result),
        }

    def run_phenotype_intent_split_flow(
        self,
        study_intent: str,
    ) -> Dict[str, Any]:
        if not study_intent:
            return {"status": "error", "error": "missing study_intent"}
        if self._mcp_client is None:
            return {"status": "error", "error": "MCP client unavailable"}
        prompt_bundle = self.call_tool(
            name="phenotype_intent_split",
            arguments={},
        )
        prompt_full = prompt_bundle.get("full_result") or {}
        if prompt_bundle.get("status") != "ok" or prompt_full.get("error"):
            return {
                "status": "error",
                "error": "phenotype_intent_split_prompt_failed",
                "details": prompt_bundle,
            }

        prompt = build_intent_split_prompt(
            overview=prompt_full.get("overview", ""),
            spec=prompt_full.get("spec", ""),
            output_schema=prompt_full.get("output_schema", {}),
            study_intent=study_intent,
        )
        self._log_debug("phenotype_intent_split: calling LLM")
        llm_result = self._call_llm(prompt, required_keys=["target_statement", "outcome_statement", "rationale"])
        self._log_debug(
            "phenotype_intent_split: LLM returned "
            f"status={llm_result.status} parse_stage={llm_result.parse_stage}"
        )
        llm_payload = llm_result_payload(llm_result)
        if llm_payload is None:
            return {
                "status": "error",
                "error": "llm_unavailable",
                "diagnostics": self._llm_diagnostics(llm_result),
            }
        core_result = phenotype_intent_split(
            study_intent=study_intent,
            llm_result=llm_payload,
        )

        return {
            "status": "ok",
            "llm_used": True,
            "llm_status": llm_result.status,
            "intent_split": core_result,
            "diagnostics": self._llm_diagnostics(llm_result),
        }

    def run_cohort_methods_intent_split_flow(
        self,
        study_intent: str,
    ) -> Dict[str, Any]:
        if not study_intent:
            return {"status": "error", "error": "missing study_intent"}
        if self._mcp_client is None:
            return {"status": "error", "error": "MCP client unavailable"}
        prompt_bundle = self.call_tool(
            name="cohort_methods_intent_split",
            arguments={},
        )
        prompt_full = prompt_bundle.get("full_result") or {}
        if prompt_bundle.get("status") != "ok" or prompt_full.get("error"):
            return {
                "status": "error",
                "error": "cohort_methods_intent_split_prompt_failed",
                "details": prompt_bundle,
            }

        prompt = build_cohort_methods_intent_split_prompt(
            overview=prompt_full.get("overview", ""),
            spec=prompt_full.get("spec", ""),
            output_schema=prompt_full.get("output_schema", {}),
            study_intent=study_intent,
        )
        self._log_debug("cohort_methods_intent_split: calling LLM")
        llm_result = self._call_llm(
            prompt,
            required_keys=[
                "status",
                "target_statement",
                "comparator_statement",
                "outcome_statement",
                "outcome_statements",
                "rationale",
            ],
        )
        self._log_debug(
            "cohort_methods_intent_split: LLM returned "
            f"status={llm_result.status} parse_stage={llm_result.parse_stage}"
        )
        llm_payload = llm_result_payload(llm_result)
        if llm_payload is None:
            return {
                "status": "error",
                "error": "llm_unavailable",
                "diagnostics": self._llm_diagnostics(llm_result),
            }
        core_result = cohort_methods_intent_split(
            study_intent=study_intent,
            llm_result=llm_payload,
        )
        if core_result.get("error"):
            return {
                "status": "error",
                "error": core_result.get("error"),
                "details": core_result,
                "diagnostics": self._llm_diagnostics(llm_result),
            }

        return {
            "status": "ok",
            "llm_used": True,
            "llm_status": llm_result.status,
            "intent_split": core_result,
            "diagnostics": self._llm_diagnostics(llm_result),
        }

    def run_workflow_context_dialogue_flow(
        self,
        user_prompt: str,
        study_intent: str = "",
        workflow_type: str = "",
        current_step: str = "",
        current_role: str = "",
        current_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if not user_prompt:
            return {"status": "error", "error": "missing user_prompt"}
        if self._mcp_client is None:
            return {"status": "error", "error": "MCP client unavailable"}
        prompt_bundle = self.call_tool(
            name="workflow_context_dialogue",
            arguments={},
        )
        prompt_full = prompt_bundle.get("full_result") or {}
        if prompt_bundle.get("status") != "ok" or prompt_full.get("error"):
            return {
                "status": "error",
                "error": "workflow_context_dialogue_prompt_failed",
                "details": prompt_bundle,
            }

        normalized_context = normalize_workflow_context(current_context)
        prompt = build_workflow_context_dialogue_prompt(
            overview=prompt_full.get("overview", ""),
            spec=prompt_full.get("spec", ""),
            output_schema=prompt_full.get("output_schema", {}),
            user_prompt=user_prompt,
            study_intent=study_intent,
            workflow_type=workflow_type,
            current_step=current_step,
            current_role=current_role,
            current_context=normalized_context,
        )
        self._log_debug("workflow_context_dialogue: calling LLM")
        llm_result = self._call_llm(
            prompt,
            required_keys=["answer", "current_step_guidance", "cautions", "suggested_next_actions", "follow_up_plan", "artifact_requests"],
        )
        self._log_debug(
            "workflow_context_dialogue: LLM returned "
            f"status={llm_result.status} parse_stage={llm_result.parse_stage}"
        )
        llm_payload = llm_result_payload(llm_result)
        core_result = workflow_context_dialogue(
            user_prompt=user_prompt,
            study_intent=study_intent,
            workflow_type=workflow_type,
            current_step=current_step,
            current_role=current_role,
            current_context=normalized_context,
            llm_result=llm_payload,
        )

        return {
            "status": "ok",
            "llm_used": llm_payload is not None,
            "llm_status": llm_result.status,
            "fallback_reason": None if llm_payload is not None else self._fallback_reason_for_llm(llm_result),
            "fallback_mode": None if llm_payload is not None else core_result.get("mode"),
            "dialogue": core_result,
            "diagnostics": self._llm_diagnostics(llm_result),
        }

    def run_concept_set_authoring_flow(
        self,
        user_prompt: str,
        current_context: Optional[Dict[str, Any]] = None,
        current_step: str = "strategy",
    ) -> Dict[str, Any]:
        """First, dialogue-only stage of review-gated concept-set authoring."""
        result = self.run_workflow_context_dialogue_flow(
            user_prompt=user_prompt,
            study_intent="Create a reviewable Atlas concept set",
            workflow_type="concept_set_authoring",
            current_step=current_step,
            current_role="concept_set_author",
            current_context=current_context or {},
        )
        result["flow"] = "concept_set_authoring"
        result["persistence_allowed"] = False
        return result

    def run_concept_set_proposal_flow(
        self,
        narrative_statement: str,
        clarification_answers: Optional[Dict[str, str]] = None,
        target_domain: str = "",
        atlas_constraints: Optional[Dict[str, Any]] = None,
        candidate_limit: int = 50,
    ) -> Dict[str, Any]:
        """Retrieve bounded, local-vocabulary review material without mutating a concept set."""
        request = ConceptSetProposalInput(
            narrative_statement=narrative_statement,
            clarification_answers=clarification_answers or {},
            target_domain=target_domain,
            atlas_constraints=atlas_constraints or {},
            candidate_limit=candidate_limit,
        )
        if self._mcp_client is None:
            return ConceptSetProposalOutput(
                status="unavailable",
                warnings=["MCP client unavailable; no vocabulary candidates were retrieved."],
            ).model_dump()
        retrieval_terms = [request.narrative_statement]
        bundle = self.call_tool("phenotype_make_computable_prompt_bundle", {})
        bundle_payload = bundle.get("full_result") or {}
        if bundle.get("status") == "ok" and not bundle_payload.get("error"):
            term_prompt = build_lint_prompt(
                bundle_payload.get("concept_terms_overview", ""),
                bundle_payload.get("concept_terms_spec", ""),
                bundle_payload.get("concept_terms_schema", {}),
                "concept_set_proposal_retrieval_terms",
                {"narrative_statement": request.narrative_statement, "clarification_answers": request.clarification_answers},
                max_kb=4,
            )
            with self._phenotype_make_computable_llm_lock:
                terms_result = self._call_llm(term_prompt, required_keys=["terms"])
            if terms_result.status == "ok":
                try:
                    retrieval_terms = PhenotypeConceptTermProposal.model_validate(terms_result.parsed_content).terms
                except ValidationError:
                    pass
        per_term_limit = max(1, request.candidate_limit // max(1, len(retrieval_terms)))
        candidates: List[Dict[str, Any]] = []
        seen_ids: set[int] = set()
        term_provenance: List[Dict[str, Any]] = []
        for term in retrieval_terms[:5]:
            result = self.call_tool("vocab_search_standard", {"query": term, "domains": [request.target_domain] if request.target_domain else None, "limit": per_term_limit})
            payload = result.get("full_result") or {}
            rows = payload.get("concepts") if isinstance(payload.get("concepts"), list) else []
            term_provenance.append({"term": term, "tool_status": result.get("status"), "matched_count": payload.get("matched_count"), "matched_count_status": payload.get("matched_count_status", "not_available"), "returned_count": len(rows), "limit": per_term_limit})
            for row in rows:
                concept_id = row.get("conceptId") if isinstance(row, dict) else None
                if concept_id in (None, "") or int(concept_id) in seen_ids:
                    continue
                if request.target_domain and str(row.get("domainId") or "") != request.target_domain:
                    continue
                seen_ids.add(int(concept_id))
                candidates.append(row)
                if len(candidates) >= request.candidate_limit:
                    break
            if len(candidates) >= request.candidate_limit:
                break
        proposed_items: List[Dict[str, Any]] = []
        warnings = ["Candidate retrieval is review material only; no inclusion, exclusion, descendant, or mapped policy has been approved."]
        unresolved_scope = any("uncertain" in str(value).casefold() for value in request.clarification_answers.values())
        if unresolved_scope:
            warnings.append("A structured scope answer remains uncertain; candidates are available for review but no provisional item policy was generated.")
        elif candidates:
            prompt_path = os.path.join(os.path.dirname(__file__), "..", "..", "mcp_server", "prompts", "concept_set_proposal", "spec_concept_set_policy.md")
            try:
                with open(prompt_path, encoding="utf-8") as handle:
                    policy_spec = handle.read()
                policy_prompt = build_lint_prompt("", policy_spec, {"type": "object"}, "concept_set_policy_proposal", {"narrative_statement": request.narrative_statement, "clarification_answers": request.clarification_answers, "candidates": candidates}, max_kb=24)
                with self._phenotype_make_computable_llm_lock:
                    policy_result = self._call_llm(policy_prompt, required_keys=["proposed_items", "warnings"])
                if policy_result.status == "ok":
                    proposed_items, policy_errors = self.validate_concept_set_policy_proposal(
                        policy_result.parsed_content, candidates, request.target_domain
                    )
                    if policy_errors:
                        warnings.append("The provisional policy was rejected because it did not match the retrieved candidate set.")
                else:
                    warnings.append("No provisional policy was generated; review the retrieved candidates manually.")
            except OSError:
                warnings.append("Concept-set policy prompt unavailable; review the retrieved candidates manually.")
        candidate_by_id = {int(row["conceptId"]): row for row in candidates if isinstance(row, dict) and row.get("conceptId") not in (None, "")}
        proposed_expression_items = []
        for item in proposed_items:
            candidate = candidate_by_id[item["concept_id"]]
            proposed_expression_items.append({"concept": {"CONCEPT_ID": item["concept_id"], "CONCEPT_NAME": candidate.get("conceptName", ""), "CONCEPT_CODE": candidate.get("conceptCode", ""), "DOMAIN_ID": candidate.get("domainId", ""), "VOCABULARY_ID": candidate.get("vocabularyId", ""), "CONCEPT_CLASS_ID": candidate.get("conceptClassId", ""), "STANDARD_CONCEPT": candidate.get("standardConcept")}, "isExcluded": item["is_excluded"], "includeDescendants": item["include_descendants"], "includeMapped": item["include_mapped"]})
        # Extension requests carry a WebAPI-derived saved base expression. Merge only
        # validated proposal policies; no implicit removal is permitted in this slice.
        raw_base = request.atlas_constraints.get("base_expression")
        base_items = raw_base.get("items", []) if isinstance(raw_base, dict) and isinstance(raw_base.get("items"), list) else []
        def expression_item_id(entry: Any) -> int | None:
            if not isinstance(entry, dict): return None
            value = entry.get("conceptId") or entry.get("concept_id") or entry.get("CONCEPT_ID")
            concept = entry.get("concept")
            if value is None and isinstance(concept, dict):
                value = concept.get("conceptId") or concept.get("concept_id") or concept.get("CONCEPT_ID")
            try: return int(value) if value is not None else None
            except (TypeError, ValueError): return None
        base_by_id = {concept_id: entry for entry in base_items if (concept_id := expression_item_id(entry)) is not None}
        proposed_by_id = {expression_item_id(entry): entry for entry in proposed_expression_items}
        expression_items = list(base_by_id.values())
        for concept_id, entry in proposed_by_id.items():
            if concept_id in base_by_id:
                expression_items[expression_items.index(base_by_id[concept_id])] = entry
            else:
                expression_items.append(entry)
        extension_diff: Dict[str, Any] = {}
        if base_items:
            def policy(entry: Dict[str, Any]) -> tuple[bool, bool, bool]:
                return (bool(entry.get("isExcluded", entry.get("is_excluded", False))), bool(entry.get("includeDescendants", entry.get("include_descendants", False))), bool(entry.get("includeMapped", entry.get("include_mapped", False))))
            additions = [item for item in proposed_items if item["concept_id"] not in base_by_id]
            changes = [item for item in proposed_items if item["concept_id"] in base_by_id and policy(proposed_by_id[item["concept_id"]]) != policy(base_by_id[item["concept_id"]])]
            extension_diff = {"base_item_count": len(base_items), "additions": additions, "policy_changes": changes, "removals": [], "note": "This proposal preserves all saved policies unless a validated policy change is shown. Removals require an explicit future review action."}
        validation: Dict[str, Any] = {
            "status": "not_requested" if not expression_items else "pending_acp_circer_validation",
            "expression": {"items": expression_items},
        }
        if expression_items:
            validator_items = [
                {
                    "concept_id": item["concept"]["CONCEPT_ID"],
                    "domain": item["concept"].get("DOMAIN_ID", request.target_domain),
                    "is_excluded": item["isExcluded"],
                    "include_descendants": item["includeDescendants"],
                    "include_mapped": item["includeMapped"],
                }
                for item in expression_items
            ]
            validation_result = self.call_tool(
                "concept_set_expression_validate",
                {"domain": request.target_domain, "items": validator_items},
            )
            validation_payload = validation_result.get("full_result") or {}
            validation = {
                "status": validation_payload.get("status", "unavailable"),
                "messages": validation_payload.get("messages", []),
                "wrapper": validation_payload.get("wrapper"),
                "r_environment": validation_payload.get("r_environment"),
                "expression": {"items": expression_items},
            }
            if validation_result.get("status") != "ok" or validation_payload.get("status") != "passed":
                warnings.append(
                    "The provisional expression did not pass ACP-side Capr/CirceR technical validation; review candidates, but do not approve this policy."
                )
        return ConceptSetProposalOutput(
            status="needs_concept_review",
            retrieval_terms=retrieval_terms[:5],
            candidate_provenance={
                "tool": "vocab_search_standard",
                "per_term": term_provenance,
                "returned_count": len(candidates),
                "limit": request.candidate_limit,
                "atlas_constraints": request.atlas_constraints,
                "target_domain": request.target_domain or "unspecified",
            },
            candidates=candidates,
            proposed_items=proposed_items,
            validation=validation,
            extension_diff=extension_diff,
            warnings=warnings,
        ).model_dump()

    @staticmethod
    def validate_concept_set_policy_proposal(
        proposal: Dict[str, Any], candidates: List[Dict[str, Any]], target_domain: str = "",
    ) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Fail closed unless every proposed policy refers to one retrieved candidate."""
        try:
            parsed = ConceptSetPolicyProposal.model_validate(proposal)
        except ValidationError as exc:
            return [], exc.errors(include_url=False, include_context=False, include_input=False)
        candidate_by_id = {
            int(row["conceptId"]): row
            for row in candidates
            if isinstance(row, dict) and row.get("conceptId") not in (None, "")
        }
        errors: List[Dict[str, Any]] = []
        seen_ids: set[int] = set()
        approved: List[Dict[str, Any]] = []
        for index, item in enumerate(parsed.proposed_items):
            candidate = candidate_by_id.get(item.concept_id)
            if candidate is None:
                errors.append({"loc": ("proposed_items", index, "concept_id"), "msg": "proposed_concept_not_in_retrieved_candidates", "concept_id": item.concept_id})
            elif target_domain and str(candidate.get("domainId") or "") != target_domain:
                errors.append({"loc": ("proposed_items", index, "concept_id"), "msg": "proposed_concept_domain_does_not_match_declared_domain", "concept_id": item.concept_id})
            elif str(candidate.get("standardConcept") or "") != "S":
                errors.append({"loc": ("proposed_items", index, "concept_id"), "msg": "proposed_concept_is_not_standard", "concept_id": item.concept_id})
            elif item.concept_id in seen_ids:
                errors.append({"loc": ("proposed_items", index, "concept_id"), "msg": "duplicate_proposed_concept_id", "concept_id": item.concept_id})
            else:
                seen_ids.add(item.concept_id)
                approved.append(item.model_dump())
        return approved, errors

    def run_concept_set_policy_review_flow(
        self,
        narrative_statement: str,
        target_domain: str,
        candidate_snapshot: Optional[List[Dict[str, Any]]] = None,
        reviewed_items: Optional[List[Dict[str, Any]]] = None,
        atlas_constraints: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Validate user-selected policy rows against a durable proposal candidate slice.

        This is deliberately retrieval-free: a browser may only stage policies for
        concepts supplied by the persisted proposal manifest.  It never infers a
        policy or silently expands the candidate universe.
        """
        candidates = [dict(row) for row in (candidate_snapshot or []) if isinstance(row, dict)]
        selected = [dict(row) for row in (reviewed_items or []) if isinstance(row, dict)]
        constraints = atlas_constraints or {}
        warnings = [
            "User-selected policy rows were validated against the retrieved candidate slice; no additional concepts were retrieved."
        ]
        if not candidates:
            return ConceptSetProposalOutput(
                status="needs_clarification",
                warnings=["The referenced candidate slice is unavailable. Request a new bounded proposal before staging policies."],
            ).model_dump()
        if not selected:
            return ConceptSetProposalOutput(
                status="needs_clarification",
                candidates=candidates,
                warnings=["Select at least one retrieved candidate and assign an explicit policy before validation."],
            ).model_dump()

        approved, policy_errors = self.validate_concept_set_policy_proposal(
            {"proposed_items": selected, "warnings": []}, candidates, target_domain,
        )
        if policy_errors:
            return ConceptSetProposalOutput(
                status="needs_clarification",
                candidates=candidates,
                warnings=["The staged policy contains a concept outside the retrieved candidate slice or does not meet the declared domain/standard-concept requirements."],
                validation={"status": "failed", "messages": policy_errors},
            ).model_dump()

        candidate_by_id = {
            int(row["conceptId"]): row
            for row in candidates
            if row.get("conceptId") not in (None, "")
        }
        proposed_expression_items = []
        for item in approved:
            candidate = candidate_by_id[item["concept_id"]]
            proposed_expression_items.append({
                "concept": {
                    "CONCEPT_ID": item["concept_id"],
                    "CONCEPT_NAME": candidate.get("conceptName", ""),
                    "CONCEPT_CODE": candidate.get("conceptCode", ""),
                    "DOMAIN_ID": candidate.get("domainId", ""),
                    "VOCABULARY_ID": candidate.get("vocabularyId", ""),
                    "CONCEPT_CLASS_ID": candidate.get("conceptClassId", ""),
                    "STANDARD_CONCEPT": candidate.get("standardConcept"),
                },
                "isExcluded": item["is_excluded"],
                "includeDescendants": item["include_descendants"],
                "includeMapped": item["include_mapped"],
            })

        raw_base = constraints.get("base_expression")
        base_items = raw_base.get("items", []) if isinstance(raw_base, dict) and isinstance(raw_base.get("items"), list) else []

        def expression_item_id(entry: Any) -> int | None:
            if not isinstance(entry, dict):
                return None
            value = entry.get("conceptId") or entry.get("concept_id") or entry.get("CONCEPT_ID")
            concept = entry.get("concept")
            if value is None and isinstance(concept, dict):
                value = concept.get("conceptId") or concept.get("concept_id") or concept.get("CONCEPT_ID")
            try:
                return int(value) if value is not None else None
            except (TypeError, ValueError):
                return None

        base_by_id = {concept_id: entry for entry in base_items if (concept_id := expression_item_id(entry)) is not None}
        selected_by_id = {expression_item_id(entry): entry for entry in proposed_expression_items}
        expression_items = list(base_by_id.values())
        for concept_id, entry in selected_by_id.items():
            if concept_id in base_by_id:
                expression_items[expression_items.index(base_by_id[concept_id])] = entry
            else:
                expression_items.append(entry)

        extension_diff: Dict[str, Any] = {}
        if base_items:
            def policy(entry: Dict[str, Any]) -> tuple[bool, bool, bool]:
                return (
                    bool(entry.get("isExcluded", entry.get("is_excluded", False))),
                    bool(entry.get("includeDescendants", entry.get("include_descendants", False))),
                    bool(entry.get("includeMapped", entry.get("include_mapped", False))),
                )
            additions = [item for item in approved if item["concept_id"] not in base_by_id]
            changes = [item for item in approved if item["concept_id"] in base_by_id and policy(selected_by_id[item["concept_id"]]) != policy(base_by_id[item["concept_id"]])]
            extension_diff = {
                "base_item_count": len(base_items),
                "additions": additions,
                "policy_changes": changes,
                "removals": [],
                "note": "The staged review preserves saved policies unless an explicit reviewed policy change is shown. Removals are not inferred.",
            }

        validator_items = [
            {
                "concept_id": item["concept"]["CONCEPT_ID"],
                "domain": item["concept"].get("DOMAIN_ID", target_domain),
                "is_excluded": item["isExcluded"],
                "include_descendants": item["includeDescendants"],
                "include_mapped": item["includeMapped"],
            }
            for item in expression_items
        ]
        validation_result = self.call_tool(
            "concept_set_expression_validate",
            {"domain": target_domain, "items": validator_items},
        )
        validation_payload = validation_result.get("full_result") or {}
        validation = {
            "status": validation_payload.get("status", "unavailable"),
            "messages": validation_payload.get("messages", []),
            "wrapper": validation_payload.get("wrapper"),
            "r_environment": validation_payload.get("r_environment"),
            "expression": {"items": expression_items},
        }
        if validation_result.get("status") != "ok" or validation_payload.get("status") != "passed":
            warnings.append("The staged policy did not pass ACP-side technical validation and cannot be applied to Selected.")

        return ConceptSetProposalOutput(
            status="needs_concept_review",
            retrieval_terms=[],
            candidate_provenance={
                "tool": "user_reviewed_candidate_slice",
                "candidate_count": len(candidates),
                "selected_count": len(approved),
                "target_domain": target_domain or "unspecified",
                "atlas_constraints": constraints,
            },
            candidates=candidates,
            proposed_items=approved,
            validation=validation,
            extension_diff=extension_diff,
            warnings=warnings,
        ).model_dump()

    def run_phenotype_improvements_flow(
        self,
        protocol_text: str,
        cohorts: List[Dict[str, Any]],
        characterization_previews: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        if self._mcp_client is None:
            return {"status": "error", "error": "MCP client unavailable"}
        prompt_bundle = self.call_tool(
            name="phenotype_prompt_bundle",
            arguments={"task": "phenotype_improvements"},
        )
        prompt_full = prompt_bundle.get("full_result") or {}
        if prompt_bundle.get("status") != "ok" or prompt_full.get("error"):
            return {
                "status": "error",
                "error": "phenotype_prompt_bundle_failed",
                "details": prompt_bundle,
            }

        if len(cohorts) > 1:
            cohorts = [cohorts[0]]
        prompt = build_improvements_prompt(
            overview=prompt_full.get("overview", ""),
            spec=prompt_full.get("spec", ""),
            output_schema=prompt_full.get("output_schema", {}),
            study_intent=protocol_text,
            cohorts=cohorts,
        )
        self._log_debug(f"phenotype_validation_review: final_prompt_chars={len(prompt)}")
        llm_result = coerce_llm_call_result(call_llm(prompt))
        llm_payload = llm_result_payload(llm_result)

        result = self.call_tool(
            name="phenotype_improvements",
            arguments={
                "protocol_text": protocol_text,
                "cohorts": cohorts,
                "characterization_previews": characterization_previews or [],
                "llm_result": llm_payload,
            },
        )
        if isinstance(result, dict):
            result.setdefault("llm_used", llm_payload is not None)
            result.setdefault("llm_status", llm_result.status)
            result.setdefault("diagnostics", self._llm_diagnostics(llm_result))
            result.setdefault("cohort_count", len(cohorts))
        return result

    def run_concept_sets_review_flow(
        self,
        concept_set: Any,
        study_intent: str,
    ) -> Dict[str, Any]:
        if self._mcp_client is None:
            return {"status": "error", "error": "MCP client unavailable"}
        prompt_bundle = self.call_tool(
            name="lint_prompt_bundle",
            arguments={"task": "concept_sets_review"},
        )
        prompt_full = prompt_bundle.get("full_result") or {}
        if prompt_bundle.get("status") != "ok" or prompt_full.get("error"):
            return {
                "status": "error",
                "error": "lint_prompt_bundle_failed",
                "details": prompt_bundle,
            }
        prompt = build_lint_prompt(
            overview=prompt_full.get("overview", ""),
            spec=prompt_full.get("spec", ""),
            output_schema=prompt_full.get("output_schema", {}),
            task="concept-sets-review",
            payload={"concept_set": concept_set, "study_intent": study_intent},
            max_kb=15,
        )
        llm_result = coerce_llm_call_result(call_llm(prompt))
        llm_payload = llm_result_payload(llm_result)
        result = self.call_tool(
            name="propose_concept_set_diff",
            arguments={
                "concept_set": concept_set,
                "study_intent": study_intent,
                "llm_result": llm_payload,
            },
        )
        if isinstance(result, dict):
            result.setdefault("llm_used", llm_payload is not None)
            result.setdefault("llm_status", llm_result.status)
            result.setdefault("diagnostics", self._llm_diagnostics(llm_result))
        return result

    def run_cohort_critique_general_design_flow(
        self,
        cohort: Dict[str, Any],
    ) -> Dict[str, Any]:
        if self._mcp_client is None:
            return {"status": "error", "error": "MCP client unavailable"}
        prompt_bundle = self.call_tool(
            name="phenotype_prompt_bundle",
            arguments={"task": "cohort_critique_general_design"},
        )
        prompt_full = prompt_bundle.get("full_result") or {}
        if prompt_bundle.get("status") != "ok" or prompt_full.get("error"):
            return {
                "status": "error",
                "error": "phenotype_prompt_bundle_failed",
                "details": prompt_bundle,
            }
        prompt = build_lint_prompt(
            overview=prompt_full.get("overview", ""),
            spec=prompt_full.get("spec", ""),
            output_schema=prompt_full.get("output_schema", {}),
            task="cohort-critique-general-design",
            payload={"cohort": cohort},
            max_kb=15,
        )
        llm_result = coerce_llm_call_result(call_llm(prompt))
        llm_payload = llm_result_payload(llm_result)
        result = self.call_tool(
            name="cohort_lint",
            arguments={
                "cohort": cohort,
                "llm_result": llm_payload,
            },
        )
        if isinstance(result, dict):
            result.setdefault("llm_used", llm_payload is not None)
            result.setdefault("llm_status", llm_result.status)
            result.setdefault("diagnostics", self._llm_diagnostics(llm_result))
        return result

    def run_phenotype_validation_review_flow(
        self,
        keeper_row: Dict[str, Any],
        disease_name: str,
    ) -> Dict[str, Any]:
        if self._mcp_client is None:
            return {"status": "error", "error": "MCP client unavailable"}
        if not disease_name:
            return {"status": "error", "error": "missing disease_name"}

        raw_keeper_row_chars = len(json.dumps(keeper_row or {}, ensure_ascii=True))
        self._log_debug(
            f"phenotype_validation_review: start disease_name={disease_name} keeper_row_chars={raw_keeper_row_chars}"
        )

        sanitize = self.call_tool(
            name="keeper_sanitize_row",
            arguments={"row": keeper_row},
        )
        sanitize_full = sanitize.get("full_result") or {}
        if sanitize.get("status") != "ok" or sanitize_full.get("error"):
            return {
                "status": "error",
                "error": "phi_detected",
                "details": sanitize,
            }
        sanitized_row = sanitize_full.get("sanitized_row") or {}
        sanitized_row_chars = len(json.dumps(sanitized_row or {}, ensure_ascii=True))
        self._log_debug(
            f"phenotype_validation_review: sanitized_row_chars={sanitized_row_chars}"
        )

        prompt_bundle = self.call_tool(
            name="keeper_prompt_bundle",
            arguments={"disease_name": disease_name},
        )
        prompt_full = prompt_bundle.get("full_result") or {}
        if prompt_bundle.get("status") != "ok" or prompt_full.get("error"):
            return {
                "status": "error",
                "error": "keeper_prompt_bundle_failed",
                "details": prompt_bundle,
            }

        build_prompt = self.call_tool(
            name="keeper_build_prompt",
            arguments={"disease_name": disease_name, "sanitized_row": sanitized_row},
        )
        build_full = build_prompt.get("full_result") or {}
        if build_prompt.get("status") != "ok" or build_full.get("error"):
            return {
                "status": "error",
                "error": "keeper_build_prompt_failed",
                "details": build_prompt,
            }

        system_prompt = prompt_full.get("system_prompt") or ""
        main_prompt = build_full.get("prompt") or ""
        self._log_debug(
            f"phenotype_validation_review: main_prompt_chars={len(main_prompt)} system_prompt_chars={len(system_prompt)}"
        )
        prompt = build_keeper_prompt(
            overview=prompt_full.get("overview", ""),
            spec=prompt_full.get("spec", ""),
            output_schema=prompt_full.get("output_schema", {}),
            system_prompt=system_prompt,
            main_prompt=main_prompt,
        )
        llm_result = coerce_llm_call_result(call_llm(prompt))
        llm_payload = llm_result_payload(llm_result)

        parsed = self.call_tool(
            name="keeper_parse_response",
            arguments={"llm_output": llm_payload},
        )
        if isinstance(parsed, dict):
            parsed.setdefault("llm_used", llm_payload is not None)
            parsed.setdefault("llm_status", llm_result.status)
            parsed.setdefault("diagnostics", self._llm_diagnostics(llm_result))
            parsed_full = parsed.get("full_result") or {}
            if parsed.get("status") != "ok" or parsed_full.get("error"):
                return {
                    "status": "error",
                    "error": "keeper_validation_response_invalid",
                    "details": parsed,
                }
        return parsed


    def _collect_case_causal_review_enrichment(
        self,
        sanitized_row: Dict[str, Any],
        source_type: str,
        adverse_event_name: str,
    ) -> Dict[str, Any]:
        tool_hints = sanitized_row.get("tool_hints") or {}
        requested = list(tool_hints.get("prefetch_expansions") or [])
        if not requested:
            return {"requested": [], "called": [], "results": {}}

        results: Dict[str, Any] = {}
        called: List[str] = []
        annotations = sanitized_row.get("annotations") or {}
        case_metadata = sanitized_row.get("case_metadata") or {}
        index_event = sanitized_row.get("index_event") or {}
        index_annotations = index_event.get("annotations") or {}
        candidate_items = list(sanitized_row.get("candidate_items") or [])
        case_id = sanitized_row.get("case_id") or ""
        report_lookup_key = (
            case_metadata.get("lookup_key")
            or case_metadata.get("report_lookup_key")
            or index_annotations.get("report_lookup_key")
            or annotations.get("report_lookup_key")
            or ""
        )
        adverse_event_meddra_id = (
            index_annotations.get("adverse_event_meddra_id")
            or index_annotations.get("meddra_id")
            or annotations.get("adverse_event_meddra_id")
            or ""
        )
        adverse_event_concept_id = (
            index_annotations.get("adverse_event_concept_id")
            or annotations.get("adverse_event_concept_id")
            or index_annotations.get("outcome_concept_id")
            or annotations.get("outcome_concept_id")
        )

        for tool_name in requested:
            if tool_name == "get_case_review_concept_set_domain":
                concept_set_id = annotations.get("concept_set_id")
                concept_set_version = annotations.get("concept_set_version")
                if not concept_set_id or concept_set_version in (None, ""):
                    continue
                domains = list(sanitized_row.get("candidate_items_by_domain") or {})[:3]
                tool_results = []
                for domain in domains:
                    tool_result = self.call_tool(
                        name=tool_name,
                        arguments={
                            "concept_set_id": concept_set_id,
                            "concept_set_version": concept_set_version,
                            "domain_name": domain,
                        },
                    )
                    tool_results.append(tool_result.get("full_result") or {})
                if tool_results:
                    results[tool_name] = tool_results
                    called.append(tool_name)
                continue

            if tool_name in {"get_case_review_drug_signal_details", "get_case_review_drug_label_details"}:
                drugs = [item for item in candidate_items if item.get("domain") == "drug_exposures"][:3]
                tool_results = []
                for item in drugs:
                    item_annotations = item.get("annotations") or {}
                    arguments: Dict[str, Any] = {
                        "source_type": source_type,
                        "adverse_event_name": adverse_event_name,
                        "source_record_id": item.get("source_record_id") or "",
                    }
                    if case_id:
                        arguments["case_id"] = case_id
                    value = (
                        item_annotations.get("report_lookup_key")
                        or report_lookup_key
                    )
                    if value not in (None, ""):
                        arguments["report_lookup_key"] = value
                    value = item_annotations.get("ingredient_concept_id")
                    if value not in (None, ""):
                        arguments["ingredient_concept_id"] = value
                    value = item_annotations.get("ingred_rxcui") or item_annotations.get("rxcui")
                    if value not in (None, ""):
                        arguments["ingred_rxcui"] = value
                    value = (
                        item_annotations.get("adverse_event_meddra_id")
                        or adverse_event_meddra_id
                    )
                    if value not in (None, ""):
                        arguments["adverse_event_meddra_id"] = value
                    value = (
                        item_annotations.get("adverse_event_concept_id")
                        or item_annotations.get("outcome_concept_id")
                        or adverse_event_concept_id
                    )
                    if value not in (None, ""):
                        arguments["adverse_event_concept_id"] = value
                    if tool_name == "get_case_review_drug_label_details":
                        value = item_annotations.get("mention_limit")
                        if value not in (None, ""):
                            arguments["mention_limit"] = value
                    tool_result = self.call_tool(name=tool_name, arguments=arguments)
                    tool_results.append(tool_result.get("full_result") or {})
                if tool_results:
                    results[tool_name] = tool_results
                    called.append(tool_name)
                continue

            if tool_name == "get_case_review_report_literature_stub":
                arguments = {
                    "source_type": source_type,
                    "case_id": case_id,
                }
                if report_lookup_key:
                    arguments["report_lookup_key"] = report_lookup_key
                tool_result = self.call_tool(name=tool_name, arguments=arguments)
                results[tool_name] = tool_result.get("full_result") or {}
                called.append(tool_name)
        return {"requested": requested, "called": called, "results": results}

    def run_case_causal_review_flow(
        self,
        adverse_event_name: str,
        case_row: Dict[str, Any],
        source_type: str,
        allowed_domains: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        if self._mcp_client is None:
            return {"status": "error", "error": "MCP client unavailable"}
        if not adverse_event_name:
            return {"status": "error", "error": "missing adverse_event_name"}
        if not isinstance(case_row, dict) or not case_row:
            return {"status": "error", "error": "missing case_row"}
        if source_type not in {"signal_validation", "patient_profile"}:
            return {"status": "error", "error": "invalid source_type"}

        sanitize = self.call_tool(
            name="case_causal_review_sanitize_row",
            arguments={"case_row": case_row, "allowed_domains": allowed_domains or []},
        )
        sanitize_full = sanitize.get("full_result") or {}
        if sanitize.get("status") != "ok" or sanitize_full.get("error"):
            return {
                "status": "error",
                "error": sanitize_full.get("error") or "case_causal_review_sanitize_row_failed",
                "details": sanitize,
            }
        sanitized_row = sanitize_full.get("sanitized_row") or {}
        enrichment = self._collect_case_causal_review_enrichment(
            sanitized_row,
            source_type=source_type,
            adverse_event_name=adverse_event_name,
        )

        prompt_bundle = self.call_tool(
            name="case_causal_review_prompt_bundle",
            arguments={"adverse_event_name": adverse_event_name, "source_type": source_type},
        )
        prompt_full = prompt_bundle.get("full_result") or {}
        if prompt_bundle.get("status") != "ok" or prompt_full.get("error"):
            return {
                "status": "error",
                "error": "case_causal_review_prompt_bundle_failed",
                "details": prompt_bundle,
            }

        build_prompt = self.call_tool(
            name="case_causal_review_build_prompt",
            arguments={
                "adverse_event_name": adverse_event_name,
                "sanitized_row": sanitized_row,
                "source_type": source_type,
                "allowed_domains": allowed_domains or [],
                "enrichment": enrichment.get("results") or {},
            },
        )
        build_full = build_prompt.get("full_result") or {}
        if build_prompt.get("status") != "ok" or build_full.get("error"):
            return {
                "status": "error",
                "error": "case_causal_review_build_prompt_failed",
                "details": build_prompt,
            }

        prompt = build_keeper_concept_set_prompt(
            overview=prompt_full.get("overview", ""),
            spec=prompt_full.get("spec", ""),
            output_schema=prompt_full.get("output_schema", {}),
            system_prompt=prompt_full.get("system_prompt", ""),
            payload=build_full.get("prompt_payload") or {},
            max_kb=18,
        )
        llm_result = self._call_llm(prompt, required_keys=["candidates_by_domain", "narrative", "mode"])
        llm_payload = llm_result_payload(llm_result)

        parsed = self.call_tool(
            name="case_causal_review_parse_response",
            arguments={
                "llm_output": llm_payload,
                "sanitized_row": sanitized_row,
                "allowed_domains": allowed_domains or [],
            },
        )
        parsed_full = parsed.get("full_result") or {}
        if parsed.get("status") != "ok" or parsed_full.get("error"):
            return {
                "status": "error",
                "error": "case_causal_review_parse_response_failed",
                "details": parsed,
            }

        diagnostics = dict(sanitize_full.get("diagnostics") or {})
        diagnostics["optional_enrichment"] = enrichment
        diagnostics.update(parsed_full.get("diagnostics") or {})
        diagnostics.update(self._llm_diagnostics(llm_result))

        return {
            "status": "ok",
            "flow_name": "case_causal_review",
            "mode": parsed_full.get("mode") or "case_causal_review",
            "candidates_by_domain": parsed_full.get("candidates_by_domain") or {},
            "narrative": parsed_full.get("narrative") or "",
            "diagnostics": diagnostics,
            "llm_used": llm_payload is not None,
            "llm_status": llm_result.status,
        }

    def run_keeper_concept_sets_generate_flow(
        self,
        phenotype: str,
        domain_keys: Optional[List[str]] = None,
        vocab_search_provider: str = "",
        phoebe_provider: str = "",
        candidate_limit: int = 50,
        min_record_count: int = 0,
        include_diagnostics: bool = True,
    ) -> Dict[str, Any]:
        if not phenotype:
            return {"status": "error", "error": "missing phenotype"}
        if self._mcp_client is None:
            return {"status": "error", "error": "MCP client unavailable"}

        bundle_result = self._timed_tool_call(
            name="keeper_concept_set_bundle",
            arguments={"phenotype": phenotype},
        )
        bundle_full = bundle_result.get("full_result") or {}
        if bundle_result.get("status") != "ok" or bundle_full.get("error"):
            return {
                "status": "error",
                "error": "keeper_concept_set_bundle_failed",
                "details": bundle_result,
            }

        domain_entries = bundle_full.get("domains") or []
        if domain_keys:
            selected = set(domain_keys)
            domain_entries = [entry for entry in domain_entries if entry.get("parameterName") in selected]
        if not domain_entries:
            return {"status": "error", "error": "no_domains_selected"}

        diagnostics: Dict[str, Any] = {
            "provider_overrides": {
                "vocab_search_provider": vocab_search_provider,
                "phoebe_provider": phoebe_provider,
            },
            "domains_requested": [entry.get("parameterName") for entry in domain_entries],
            "domain_runs": [],
        }
        concept_sets: List[Dict[str, Any]] = []
        domain_outputs: List[Dict[str, Any]] = []
        alternative_diagnosis_terms: List[str] = []

        for entry in domain_entries:
            domain_key = str(entry.get("parameterName") or "")
            logger.info("keeper_concept_sets_generate start domain=%s target=%s", domain_key, "Disease of interest")
            primary = self._run_keeper_concept_set_domain(
                phenotype=phenotype,
                domain_key=domain_key,
                target="Disease of interest",
                query_text=phenotype,
                vocab_search_provider=vocab_search_provider,
                phoebe_provider=phoebe_provider,
                candidate_limit=candidate_limit,
                min_record_count=min_record_count,
            )
            if primary.get("status") != "ok":
                return primary
            concept_sets.extend(primary.get("concepts", []))
            domain_outputs.append(primary.get("domain_output", {}))
            diagnostics["domain_runs"].append(primary.get("diagnostics", {}))
            logger.info(
                "keeper_concept_sets_generate end domain=%s target=%s concepts=%s",
                domain_key,
                "Disease of interest",
                len(primary.get("concepts", []) or []),
            )

            if domain_key == "alternativeDiagnosis":
                alternative_diagnosis_terms = primary.get("terms", []) or []
                continue

            if alternative_diagnosis_terms:
                alt_query = "\n- " + "\n- ".join(alternative_diagnosis_terms)
                logger.info("keeper_concept_sets_generate start domain=%s target=%s", domain_key, "Alternative diagnoses")
                secondary = self._run_keeper_concept_set_domain(
                    phenotype=phenotype,
                    domain_key=domain_key,
                    target="Alternative diagnoses",
                    query_text=alt_query,
                    vocab_search_provider=vocab_search_provider,
                    phoebe_provider=phoebe_provider,
                    candidate_limit=candidate_limit,
                    min_record_count=min_record_count,
                )
                if secondary.get("status") != "ok":
                    return secondary
                concept_sets.extend(secondary.get("concepts", []))
                domain_outputs.append(secondary.get("domain_output", {}))
                diagnostics["domain_runs"].append(secondary.get("diagnostics", {}))
                logger.info(
                    "keeper_concept_sets_generate end domain=%s target=%s concepts=%s",
                    domain_key,
                    "Alternative diagnoses",
                    len(secondary.get("concepts", []) or []),
                )

        result: Dict[str, Any] = {
            "status": "ok",
            "phenotype": phenotype,
            "concept_sets": concept_sets,
            "domains": domain_outputs,
            "llm_used": True,
            "mode": "llm_mcp",
        }
        if include_diagnostics:
            result["diagnostics"] = diagnostics
        return result

    def run_keeper_profiles_generate_flow(
        self,
        cohort_database_schema: str,
        cohort_table: str,
        cohort_definition_id: int,
        cdm_database_schema: str = "",
        sample_size: int = 20,
        person_ids: Optional[List[str]] = None,
        keeper_concept_sets: Optional[List[Dict[str, Any]]] = None,
        phenotype_name: str = "",
        use_descendants: bool = True,
        remove_pii: bool = True,
    ) -> Dict[str, Any]:
        if self._mcp_client is None:
            return {"status": "error", "error": "MCP client unavailable"}
        if not cohort_database_schema:
            return {"status": "error", "error": "missing cohort_database_schema"}
        if not cohort_table:
            return {"status": "error", "error": "missing cohort_table"}
        if not cohort_definition_id:
            return {"status": "error", "error": "missing cohort_definition_id"}
        if not cdm_database_schema:
            return {"status": "error", "error": "missing cdm_database_schema"}
        if not keeper_concept_sets:
            return {"status": "error", "error": "missing keeper_concept_sets"}

        extract_result = self.call_tool(
            name="keeper_profile_extract",
            arguments={
                "cdm_database_schema": cdm_database_schema,
                "cohort_database_schema": cohort_database_schema,
                "cohort_table": cohort_table,
                "cohort_definition_id": int(cohort_definition_id),
                "keeper_concept_sets": keeper_concept_sets,
                "sample_size": int(sample_size),
                "person_ids": person_ids or [],
                "phenotype_name": phenotype_name,
                "use_descendants": bool(use_descendants),
                "remove_pii": bool(remove_pii),
            },
        )
        extract_full = extract_result.get("full_result") or {}
        if extract_result.get("status") != "ok" or extract_full.get("error"):
            return {
                "status": "error",
                "error": "keeper_profile_extract_failed",
                "details": extract_result,
            }
        required_extract_fields = {
            "profile_records",
            "record_count",
            "sample_size_requested",
            "sample_size_returned",
            "sampling_mode",
            "connection_identity",
            "cohort_source",
        }
        missing_extract_fields = sorted(required_extract_fields - set(extract_full))
        if missing_extract_fields:
            return {
                "status": "error",
                "error": "keeper_profile_extract_incomplete_response",
                "missing_fields": missing_extract_fields,
                "details": extract_result,
            }

        rows_result = self.call_tool(
            name="keeper_profile_to_rows",
            arguments={
                "profile_records": extract_full.get("profile_records") or [],
                "remove_pii": bool(remove_pii),
            },
        )
        rows_full = rows_result.get("full_result") or {}
        if rows_result.get("status") != "ok" or rows_full.get("error"):
            return {
                "status": "error",
                "error": "keeper_profile_to_rows_failed",
                "details": rows_result,
            }

        return {
            "status": "ok",
            "phenotype_name": phenotype_name,
            "rows": rows_full.get("rows") or [],
            "row_count": int(rows_full.get("row_count") or 0),
            "sample_size_requested": int(extract_full.get("sample_size_requested") or sample_size),
            "sample_size_returned": int(extract_full.get("sample_size_returned") or 0),
            "diagnostics": {
                "record_count": int(extract_full.get("record_count") or 0),
                "sampling_mode": extract_full.get("sampling_mode") or "",
                "connection_identity": extract_full.get("connection_identity") or {},
                "cohort_source": extract_full.get("cohort_source") or {},
                "input_concept_set_count": int(extract_full.get("input_concept_set_count") or 0),
                "input_concept_set_counts_by_lane": extract_full.get("input_concept_set_counts_by_lane") or {},
                "elapsed_seconds": extract_full.get("elapsed_seconds"),
            },
        }

    def _run_keeper_concept_set_domain(
        self,
        phenotype: str,
        domain_key: str,
        target: str,
        query_text: str,
        vocab_search_provider: str,
        phoebe_provider: str,
        candidate_limit: int,
        min_record_count: int,
    ) -> Dict[str, Any]:
        logger.debug(
            "keeper domain start phenotype=%s domain=%s target=%s candidate_limit=%s min_record_count=%s",
            phenotype,
            domain_key,
            target,
            candidate_limit,
            min_record_count,
        )
        bundle_result = self._timed_tool_call(
            name="keeper_concept_set_bundle",
            arguments={"phenotype": phenotype, "domain_key": domain_key, "target": target},
        )
        bundle_full = bundle_result.get("full_result") or {}
        if bundle_result.get("status") != "ok" or bundle_full.get("error"):
            return {
                "status": "error",
                "error": "keeper_concept_set_bundle_failed",
                "details": bundle_result,
            }

        domain = bundle_full.get("domain") or {}
        domains = domain.get("domains") or []
        concept_classes = domain.get("conceptClasses") or []

        terms_prompt = build_keeper_concept_set_prompt(
            overview=bundle_full.get("overview", ""),
            spec=bundle_full.get("spec_generate_terms", ""),
            output_schema=bundle_full.get("output_schema_generate_terms", {}),
            system_prompt=bundle_full.get("term_generation_prompt", ""),
            payload={
                "phenotype": phenotype,
                "query_text": query_text,
                "domain_key": domain_key,
                "target": target,
            },
            max_kb=8,
        )
        terms_result = self._call_llm(terms_prompt, required_keys=["terms"])
        if terms_result.status != "ok":
            return {
                "status": "error",
                "error": "keeper_generate_terms_failed",
                "domain_key": domain_key,
                "target": target,
                "diagnostics": self._llm_diagnostics(terms_result),
            }
        terms_payload = llm_result_payload(terms_result) or {}
        terms = [str(term).strip() for term in (terms_payload.get("terms") or []) if str(term).strip()]
        logger.debug("keeper domain=%s target=%s generated_terms=%s vocab_search_provider=%s", domain_key, target, len(terms), vocab_search_provider)

        search_candidates: List[Dict[str, Any]] = []
        search_errors: List[Dict[str, Any]] = []
        for term in terms:
            search_result = self._timed_tool_call(
                name="vocab_search_standard",
                arguments={
                    "query": term,
                    "domains": domains,
                    "concept_classes": concept_classes,
                    "limit": candidate_limit,
                    "provider": vocab_search_provider,
                },
            )
            search_full = search_result.get("full_result") or {}
            if search_result.get("status") != "ok":
                return {
                    "status": "error",
                    "error": "vocab_search_standard_failed",
                    "domain_key": domain_key,
                    "target": target,
                    "details": search_result,
                }
            if search_full.get("error"):
                search_errors.append({"term": term, "error": search_full.get("error")})
                continue
            for concept in search_full.get("concepts") or []:
                enriched = dict(concept)
                enriched.setdefault("sourceTerm", term)
                enriched.setdefault("sourceStage", "vector_search")
                search_candidates.append(enriched)

        filtered_candidates = [
            concept
            for concept in search_candidates
            if concept.get("recordCount") is None or int(concept.get("recordCount") or 0) >= min_record_count
        ]
        logger.debug(
            "keeper domain=%s target=%s search_candidates=%s filtered_candidates=%s search_errors=%s",
            domain_key,
            target,
            len(search_candidates),
            len(filtered_candidates),
            len(search_errors),
        )
        standard_result = self._timed_tool_call(
            name="vocab_filter_standard_concepts",
            arguments={
                "concepts": filtered_candidates,
                "domains": domains,
                "concept_classes": concept_classes,
                "provider": "db" if vocab_search_provider == "generic_search_api" else "",
            },
        )
        standard_full = standard_result.get("full_result") or {}
        if standard_result.get("status") != "ok" or standard_full.get("error"):
            return {
                "status": "error",
                "error": "vocab_filter_standard_concepts_failed",
                "domain_key": domain_key,
                "target": target,
                "details": standard_result,
            }
        candidate_concepts = self._dedupe_concepts(standard_full.get("concepts") or [])
        logger.debug("keeper domain=%s target=%s standard_candidates=%s", domain_key, target, len(candidate_concepts))

        filter_prompt = build_keeper_concept_set_prompt(
            overview=bundle_full.get("overview", ""),
            spec=bundle_full.get("spec_filter_concepts", ""),
            output_schema=bundle_full.get("output_schema_filter_concepts", {}),
            system_prompt=bundle_full.get("concept_filter_prompt", ""),
            payload={
                "phenotype": phenotype,
                "query_text": query_text,
                "domain_key": domain_key,
                "target": target,
                "candidate_concepts": candidate_concepts,
            },
            max_kb=16,
        )
        filter_result = self._call_llm(filter_prompt, required_keys=["conceptId"])
        selected_ids, filter_salvage_mode = self._extract_keeper_concept_ids(filter_result)
        if filter_result.status != "ok" and not selected_ids:
            return {
                "status": "error",
                "error": "keeper_filter_concepts_failed",
                "domain_key": domain_key,
                "target": target,
                "diagnostics": self._llm_diagnostics(filter_result),
            }

        selected_result = self._timed_tool_call(
            name="vocab_fetch_concepts",
            arguments={
                "concept_ids": selected_ids,
                "concepts": candidate_concepts,
                "provider": "db" if vocab_search_provider == "generic_search_api" else "",
            },
        )
        selected_full = selected_result.get("full_result") or {}
        if selected_result.get("status") != "ok" or selected_full.get("error"):
            return {
                "status": "error",
                "error": "vocab_fetch_concepts_failed",
                "domain_key": domain_key,
                "target": target,
                "details": selected_result,
            }
        selected_concepts = self._dedupe_concepts(selected_full.get("concepts") or [])
        logger.debug("keeper domain=%s target=%s selected_initial=%s", domain_key, target, len(selected_concepts))

        pruned_initial = self._timed_tool_call(
            name="vocab_remove_descendants",
            arguments={"concepts": selected_concepts},
        )
        pruned_initial_full = pruned_initial.get("full_result") or {}
        if pruned_initial.get("status") != "ok" or pruned_initial_full.get("error"):
            return {
                "status": "error",
                "error": "vocab_remove_descendants_failed",
                "domain_key": domain_key,
                "target": target,
                "details": pruned_initial,
            }
        concepts_after_first_prune = self._dedupe_concepts(pruned_initial_full.get("concepts") or [])
        logger.debug(
            "keeper domain=%s target=%s after_first_prune=%s",
            domain_key,
            target,
            len(concepts_after_first_prune),
        )

        phoebe_result = self._timed_tool_call(
            name="phoebe_related_concepts",
            arguments={
                "concept_ids": [concept.get("conceptId") for concept in concepts_after_first_prune if concept.get("conceptId")],
                "provider": phoebe_provider,
            },
        )
        phoebe_full = phoebe_result.get("full_result") or {}
        if phoebe_result.get("status") != "ok":
            return {
                "status": "error",
                "error": "phoebe_related_concepts_failed",
                "domain_key": domain_key,
                "target": target,
                "details": phoebe_result,
            }
        related_concepts = phoebe_full.get("concepts") or []
        if not phoebe_full.get("error"):
            logger.debug(
                "keeper domain=%s target=%s phoebe_raw_related=%s phoebe_provider=%s",
                domain_key,
                target,
                len(related_concepts),
                phoebe_full.get("provider") or phoebe_provider or "",
            )
            filtered_related = self._timed_tool_call(
                name="vocab_filter_standard_concepts",
                arguments={
                    "concepts": related_concepts,
                    "domains": domains,
                    "concept_classes": concept_classes,
                    "provider": "db" if vocab_search_provider == "generic_search_api" else "",
                },
            )
            filtered_related_full = filtered_related.get("full_result") or {}
            if filtered_related.get("status") != "ok" or filtered_related_full.get("error"):
                return {
                    "status": "error",
                    "error": "vocab_filter_standard_concepts_failed",
                    "domain_key": domain_key,
                    "target": target,
                    "details": filtered_related,
                }
            filtered_related_concepts = filtered_related_full.get("concepts") or []
            related_concepts = self._dedupe_concepts([
                concept
                for concept in filtered_related_concepts
                if concept.get("recordCount") is None or int(concept.get("recordCount") or 0) >= min_record_count
            ])
            logger.debug(
                "keeper domain=%s target=%s phoebe_standard_related=%s phoebe_after_record_count=%s",
                domain_key,
                target,
                len(filtered_related_concepts),
                len(related_concepts),
            )
        else:
            related_concepts = []
        logger.debug("keeper domain=%s target=%s related_concepts=%s", domain_key, target, len(related_concepts))

        merged_result = self._timed_tool_call(
            name="vocab_add_nonchildren",
            arguments={"concepts": concepts_after_first_prune, "new_concepts": related_concepts},
        )
        merged_full = merged_result.get("full_result") or {}
        if merged_result.get("status") != "ok" or merged_full.get("error"):
            return {
                "status": "error",
                "error": "vocab_add_nonchildren_failed",
                "domain_key": domain_key,
                "target": target,
                "details": merged_result,
            }
        final_candidates = self._dedupe_concepts(merged_full.get("concepts") or [])
        logger.debug("keeper domain=%s target=%s merged_candidates=%s", domain_key, target, len(final_candidates))

        second_filter_prompt = build_keeper_concept_set_prompt(
            overview=bundle_full.get("overview", ""),
            spec=bundle_full.get("spec_filter_concepts", ""),
            output_schema=bundle_full.get("output_schema_filter_concepts", {}),
            system_prompt=bundle_full.get("concept_filter_prompt", ""),
            payload={
                "phenotype": phenotype,
                "query_text": query_text,
                "domain_key": domain_key,
                "target": target,
                "candidate_concepts": final_candidates,
                "stage": "post_phoebe_filter",
            },
            max_kb=16,
        )
        second_filter_result = self._call_llm(second_filter_prompt, required_keys=["conceptId"])
        final_ids, second_filter_salvage_mode = self._extract_keeper_concept_ids(second_filter_result)
        if second_filter_result.status != "ok" and not final_ids:
            return {
                "status": "error",
                "error": "keeper_filter_concepts_failed",
                "domain_key": domain_key,
                "target": target,
                "diagnostics": self._llm_diagnostics(second_filter_result),
            }

        final_fetch = self._timed_tool_call(
            name="vocab_fetch_concepts",
            arguments={
                "concept_ids": final_ids,
                "concepts": final_candidates,
                "provider": "db" if vocab_search_provider == "generic_search_api" else "",
            },
        )
        final_fetch_full = final_fetch.get("full_result") or {}
        if final_fetch.get("status") != "ok" or final_fetch_full.get("error"):
            return {
                "status": "error",
                "error": "vocab_fetch_concepts_failed",
                "domain_key": domain_key,
                "target": target,
                "details": final_fetch,
            }
        final_pruned = self._timed_tool_call(
            name="vocab_remove_descendants",
            arguments={"concepts": final_fetch_full.get("concepts") or []},
        )
        final_pruned_full = final_pruned.get("full_result") or {}
        if final_pruned.get("status") != "ok" or final_pruned_full.get("error"):
            return {
                "status": "error",
                "error": "vocab_remove_descendants_failed",
                "domain_key": domain_key,
                "target": target,
                "details": final_pruned,
            }
        final_concepts = []
        for concept in self._dedupe_concepts(final_pruned_full.get("concepts") or []):
            enriched = dict(concept)
            enriched["conceptSetName"] = domain_key
            enriched["target"] = target
            final_concepts.append(enriched)
        logger.info(
            "keeper domain complete phenotype=%s domain=%s target=%s final_concepts=%s",
            phenotype,
            domain_key,
            target,
            len(final_concepts),
        )

        diagnostics = {
            "domain_key": domain_key,
            "target": target,
            "llm_generate_terms": self._llm_diagnostics(terms_result),
            "llm_filter_initial": self._llm_diagnostics(filter_result),
            "llm_filter_final": self._llm_diagnostics(second_filter_result),
            "llm_filter_initial_salvage_mode": filter_salvage_mode,
            "llm_filter_final_salvage_mode": second_filter_salvage_mode,
            "search_errors": search_errors,
            "step_counts": [
                {"step": "generate_terms", "count": len(terms)},
                {"step": "vector_search_candidates", "count": len(search_candidates)},
                {"step": "standard_candidates", "count": len(candidate_concepts)},
                {"step": "selected_after_initial_filter", "count": len(selected_concepts)},
                {"step": "selected_after_first_prune", "count": len(concepts_after_first_prune)},
                {"step": "phoebe_related", "count": len(related_concepts)},
                {"step": "merged_candidates", "count": len(final_candidates)},
                {"step": "final_concepts", "count": len(final_concepts)},
            ],
        }
        domain_output = {
            "domain_key": domain_key,
            "target": target,
            "terms": terms,
            "concepts": final_concepts,
            "diagnostics": diagnostics["step_counts"],
        }
        return {
            "status": "ok",
            "terms": terms,
            "concepts": final_concepts,
            "domain_output": domain_output,
            "diagnostics": diagnostics,
        }

    @staticmethod
    def _phenotype_concept_set_requests(scope_data: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Turn explicit criterion-domain declarations into independently reviewable lanes.

        A scope may name an index criterion and supporting criteria such as an inpatient/ER
        visit restriction.  Keeping the lanes separate prevents a review CSV from silently
        combining concepts from different OMOP domains into one concept set.
        """
        declared = scope_data.get("criterion_domains") or {}
        declared_vocabularies = scope_data.get("criterion_vocabularies") or {}
        requests: List[Dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for label, domain in declared.items():
            name = str(label or "").strip()
            normalized_domain = str(domain or "").strip()
            if not name or not normalized_domain:
                continue
            # Visit setting unions are a small, controlled vocabulary convention, not
            # general natural-language parsing. Retain the full phrase and search each
            # explicit alternative under the same named review lane.
            queries = [name]
            if normalized_domain == "Visit" and " or " in name.casefold():
                queries.extend(part.strip() for part in re.split(r"\s+or\s+", name, flags=re.IGNORECASE) if part.strip())
            for query in queries:
                key = (name.casefold(), query.casefold(), normalized_domain.casefold())
                if key in seen:
                    continue
                seen.add(key)
                vocabulary_ids = declared_vocabularies.get(name, [])
                vocabulary_ids = [str(value).strip() for value in vocabulary_ids if str(value).strip()] if isinstance(vocabulary_ids, list) else []
                requests.append({"name": name, "query": query, "domains": [normalized_domain], "vocabulary_ids": vocabulary_ids})
        if not requests:
            query = str(scope_data.get("index_event") or "").strip()
            if query:
                requests.append({"name": query, "query": query, "domains": [], "vocabulary_ids": []})
        return requests

    def _retrieve_phenotype_concept_lanes(
        self, scope_data: Dict[str, Any], *, candidate_limit: int = 20
    ) -> tuple[List[Dict[str, Any]], Dict[str, Any], set[int]]:
        """Retrieve and hydrate candidates while retaining their explicit review lane."""
        requests = self._phenotype_concept_set_requests(scope_data)
        raw_candidates: List[Dict[str, Any]] = []
        search_runs: List[Dict[str, Any]] = []
        for request in requests:
            result = self.call_tool(
                "vocab_search_standard",
                {"query": request["query"], "domains": request["domains"] or None, "vocabulary_ids": request["vocabulary_ids"] or None, "limit": candidate_limit},
            )
            payload = result.get("full_result") or {}
            rows = payload.get("concepts") or []
            returned_count = int(payload.get("returned_count", len(rows)) or 0)
            matched_count = payload.get("matched_count")
            matched_count = int(matched_count) if matched_count not in (None, "") else None
            truncated = payload.get("truncated")
            if truncated is None and matched_count is not None:
                truncated = matched_count > returned_count
            search_runs.append({
                "concept_set_name": request["name"],
                "query": request["query"],
                "domains": request["domains"],
                "vocabulary_ids": request["vocabulary_ids"],
                "count": returned_count,
                "returned_count": returned_count,
                "matched_count": matched_count,
                "matched_count_status": payload.get("matched_count_status", "not_available"),
                "limit": int(payload.get("limit", candidate_limit) or candidate_limit),
                "truncated": truncated,
                "ordering": payload.get("ordering", "provider_defined"),
                "vocabulary_filter_status": payload.get("vocabulary_filter_status", "not_requested"),
                "status": result.get("status"),
            })
            for row in rows:
                candidate = dict(row)
                candidate["conceptSetName"] = request["name"]
                candidate["conceptSetDomain"] = request["domains"][0] if request["domains"] else ""
                candidate["sourceTerm"] = request["query"]
                candidate["sourceStage"] = "criterion_domain_search"
                raw_candidates.append(candidate)
            # A zero-result standard-concept search can still have a useful, valid
            # classification ancestor (for example ATC or MedDRA).  It is a
            # review-only fallback for Condition/Drug, never a mapped result or
            # automatic concept-set policy.
            if (
                not rows
                and not request["vocabulary_ids"]
                and len(request["domains"]) == 1
                and request["domains"][0] in {"Condition", "Drug"}
            ):
                classification_result = self.call_tool(
                    "vocab_search_classification_ancestors",
                    {"query": request["query"], "domains": request["domains"], "limit": candidate_limit},
                )
                classification_payload = classification_result.get("full_result") or {}
                classification_rows = classification_payload.get("concepts") or []
                classification_returned = int(classification_payload.get("returned_count", len(classification_rows)) or 0)
                classification_matched = classification_payload.get("matched_count")
                classification_matched = int(classification_matched) if classification_matched not in (None, "") else None
                classification_truncated = classification_payload.get("truncated")
                if classification_truncated is None and classification_matched is not None:
                    classification_truncated = classification_matched > classification_returned
                search_runs.append({
                    "concept_set_name": request["name"],
                    "query": request["query"],
                    "domains": request["domains"],
                    "vocabulary_ids": [],
                    "count": classification_returned,
                    "returned_count": classification_returned,
                    "matched_count": classification_matched,
                    "matched_count_status": classification_payload.get("matched_count_status", "not_available"),
                    "limit": int(classification_payload.get("limit", candidate_limit) or candidate_limit),
                    "truncated": classification_truncated,
                    "ordering": classification_payload.get("ordering", "provider_defined"),
                    "vocabulary_filter_status": "classification_fallback",
                    "candidate_kind": "classification_ancestor",
                    "status": classification_result.get("status"),
                })
                for row in classification_rows:
                    candidate = dict(row)
                    candidate["conceptSetName"] = request["name"]
                    candidate["conceptSetDomain"] = request["domains"][0]
                    candidate["sourceTerm"] = request["query"]
                    candidate["sourceStage"] = "classification_ancestor_fallback"
                    candidate["classificationAncestor"] = True
                    candidate["includeDescendantsSuggested"] = True
                    raw_candidates.append(candidate)
        # A concept can be found by several union terms. Keep one row per
        # (concept, review lane), recording all lexical evidence rather than creating
        # duplicate rows that could receive contradictory review policies.
        lane_candidates: Dict[tuple[int, str], Dict[str, Any]] = {}
        for row in raw_candidates:
            if row.get("conceptId") in (None, ""):
                continue
            key = (int(row["conceptId"]), str(row.get("conceptSetName") or ""))
            existing = lane_candidates.get(key)
            if existing is None:
                lane_candidates[key] = dict(row)
            else:
                terms = [term for term in str(existing.get("sourceTerm") or "").split(" | ") if term]
                if row.get("sourceTerm") and row["sourceTerm"] not in terms:
                    terms.append(str(row["sourceTerm"]))
                existing["sourceTerm"] = " | ".join(terms)
        lane_rows = list(lane_candidates.values())
        concept_ids = [int(row["conceptId"]) for row in lane_rows]
        hydrated = self.call_tool("vocab_fetch_concepts", {"concept_ids": concept_ids, "concepts": lane_rows}) if concept_ids else None
        hydrated_payload = (hydrated or {}).get("full_result") or {}
        hydrated_rows = hydrated_payload.get("concepts", lane_rows)
        metadata_by_id = {
            int(row["conceptId"]): row
            for row in hydrated_rows if row.get("conceptId") not in (None, "")
        }
        # Re-expand metadata onto frozen lane rows so a provider that deduplicates IDs
        # cannot erase the user-visible lane assignment.
        candidate_list = [
            {**row, **metadata_by_id.get(int(row["conceptId"]), {})}
            for row in lane_rows
        ]
        direct_candidate_ids = {int(row["conceptId"]) for row in candidate_list if row.get("conceptId") not in (None, "")}
        large_threshold = max(1, int(os.getenv("PHENOTYPE_CONCEPT_REVIEW_LARGE_MATCH_THRESHOLD", "500")))
        truncated_runs = [run for run in search_runs if run.get("truncated") is True]
        large_runs = [run for run in search_runs if (run.get("matched_count") or 0) >= large_threshold]
        provenance = {
            "tool": "vocab_search_standard",
            "query": str(scope_data.get("index_event") or ""),
            "search_runs": search_runs,
            "candidate_limit": candidate_limit,
            "truncated": bool(truncated_runs),
            "truncated_lanes": [run["concept_set_name"] for run in truncated_runs],
            "domains": sorted({domain for request in requests for domain in request["domains"]}),
            "tool_status": "ok" if all(run["status"] == "ok" for run in search_runs) else "unavailable",
            "metadata_tool": "vocab_fetch_concepts",
            "metadata_status": (hydrated or {}).get("status"),
        }
        if large_runs:
            provenance["large_result_guidance"] = {
                "threshold": large_threshold,
                "lanes": [
                    {"concept_set_name": run["concept_set_name"], "matched_count": run["matched_count"], "returned_count": run["returned_count"]}
                    for run in large_runs
                ],
                "message": "The lexical retrieval is bounded. Refine the clinical search frame or manage a broad concept set in OHDSI Atlas and submit its exported JSON or reviewed IDs for deterministic validation.",
            }
        return candidate_list, provenance, direct_candidate_ids

    @staticmethod
    def _normalize_db_drug_index_term(value: str) -> str:
        """Remove cohort-timing prose from a Drug term before advisory scope display.

        The DB vocabulary provider performs lexical concept-name retrieval.  Terms
        such as ``first dispensing of atomoxetine`` are valid cohort intent but
        poor lexical terms; entry timing is represented by ``entry_limit``.
        This is intentionally narrow and only applied to an LLM-proposed Drug
        index in a DB-backed deployment.
        """
        term = str(value or "").strip()
        if not term:
            return term
        patterns = (
            r"^(?:first|new|initial|earliest)\s+(?:dispensing|prescription|prescribing|drug exposure|exposure|use|treatment|administration)(?:\s+(?:of|for|to|with))?\s+",
            r"^(?:initiation|initiate|starting|start)\s+(?:of\s+)?",
        )
        for pattern in patterns:
            simplified = re.sub(pattern, "", term, flags=re.IGNORECASE).strip(" -,:;")
            if simplified and simplified != term:
                return simplified
        return term

    def _run_phenotype_scope_draft(self, narrative: str) -> Dict[str, Any]:
        """Return an advisory starting point for the explicit R or Atlas scope checklist."""
        if self._mcp_client is None:
            return {
                "status": "needs_clarification",
                "narrative_statement": narrative,
                "scope_draft": {
                    "status": "needs_clarification",
                    "rationale": "MCP prompt service unavailable.",
                    "warnings": ["Continue with the explicit scope checklist."],
                },
            }
        bundle = self.call_tool("phenotype_make_computable_prompt_bundle", {})
        bundle_payload = bundle.get("full_result") or {}
        if bundle.get("status") != "ok" or bundle_payload.get("error"):
            return {"status": "unavailable", "error": "scope_draft_prompt_bundle_failed", "details": bundle}
        capability_result = self.call_tool("vocab_search_capabilities", {})
        vocabulary_search_capabilities = (
            capability_result.get("full_result") or {}
            if capability_result.get("status") == "ok"
            else {"provider": "unavailable", "search_term_style": "provider_defined"}
        )
        prompt = build_lint_prompt(
            bundle_payload.get("scope_draft_overview", ""),
            bundle_payload.get("scope_draft_spec", ""),
            bundle_payload.get("scope_draft_schema", {}),
            "phenotype_make_computable_scope_draft",
            {
                "narrative_statement": narrative,
                "vocabulary_search_capabilities": vocabulary_search_capabilities,
            },
            max_kb=8,
        )
        with self._phenotype_make_computable_llm_lock:
            result = self._call_llm(prompt, required_keys=["status", "rationale", "warnings"])
        if result.status != "ok":
            return {"status": "unavailable", "error": "scope_draft_unavailable", "diagnostics": self._llm_diagnostics(result)}
        try:
            scope_draft = PhenotypeScopeDraft.model_validate(result.parsed_content).model_dump(exclude_none=True)
        except ValidationError as exc:
            return {
                "status": "unavailable",
                "error": "scope_draft_invalid",
                "scope_draft_errors": exc.errors(include_url=False, include_context=False, include_input=False),
                "diagnostics": self._llm_diagnostics(result),
            }
        if (
            vocabulary_search_capabilities.get("provider") == "db"
            and scope_draft.get("domain") == "Drug"
            and scope_draft.get("index_event")
        ):
            original_term = str(scope_draft["index_event"])
            simplified_term = self._normalize_db_drug_index_term(original_term)
            if simplified_term != original_term:
                scope_draft["index_event"] = simplified_term
                scope_draft.setdefault("warnings", []).append(
                    "The Drug index term was shortened to a clinical vocabulary-search term; "
                    "entry timing remains a separate checklist decision."
                )
        vocabulary_restriction = str(scope_draft.get("vocabulary_restriction") or "").strip()
        if vocabulary_restriction and vocabulary_restriction.casefold() not in narrative.casefold():
            scope_draft.pop("vocabulary_restriction", None)
            warnings = scope_draft.setdefault("warnings", [])
            warning = (
                "The advisory vocabulary restriction was omitted because the narrative did not explicitly name it."
            )
            if len(warnings) < 8:
                warnings.append(warning)
        return {
            "status": "needs_clarification",
            "narrative_statement": narrative,
            "scope_draft": scope_draft,
            "vocabulary_search_capabilities": vocabulary_search_capabilities,
            "questions": ["Review every scope value. This advisory draft does not confirm scope or select concepts."],
            "diagnostics": self._llm_diagnostics(result),
        }

    def run_phenotype_make_computable_flow(
        self,
        narrative_statement: str,
        confirmed_scope: bool = False,
        scope: Optional[Dict[str, Any]] = None,
        concept_review_mode: str = "required",
        concept_sets: Optional[List[Dict[str, Any]]] = None,
        concept_build_mode: str = "search_only",
        review_delivery: str = "auto",
        candidate_limit: int = 20,
        scope_draft: bool = False,
    ) -> Dict[str, Any]:
        try:
            request = PhenotypeMakeComputableInput(narrative_statement=narrative_statement, confirmed_scope=confirmed_scope, scope=scope or {}, concept_review_mode=concept_review_mode, concept_build_mode=concept_build_mode, review_delivery=review_delivery, candidate_limit=candidate_limit, concept_sets=concept_sets or [], scope_draft=scope_draft)
        except ValidationError as exc:
            errors = exc.errors(include_url=False, include_context=False, include_input=False)
            concept_set_errors = [error for error in errors if error.get("loc", (None,))[0] == "concept_sets"]
            if concept_set_errors:
                return {
                    "status": "needs_clarification",
                    "clarification_type": "invalid_concept_sets",
                    "concept_set_errors": concept_set_errors,
                    "questions": ["Provide each reviewed concept set as either policy-bearing items or direct integer concept IDs."],
                }
            return {
                "status": "needs_clarification",
                "clarification_type": "invalid_scope",
                "scope_errors": errors,
                "questions": ["Correct the declared v1 scope fields before requesting Capr emission."],
            }
        narrative = request.narrative_statement.strip()
        scope_data = request.scope.model_dump(exclude_none=True)
        concept_set_data = [concept_set.model_dump(exclude_none=True) for concept_set in request.concept_sets]
        if not narrative:
            return {"status": "error", "error": "missing_narrative_statement"}
        if not request.confirmed_scope and request.scope_draft:
            return self._run_phenotype_scope_draft(narrative)
        if request.concept_review_mode == "propose" and request.candidate_limit > 100:
            return {
                "status": "needs_clarification",
                "clarification_type": "proposal_candidate_limit_too_large",
                "questions": [
                    "LLM proposal mode is limited to 100 candidates per request. Use required review for a larger deterministic CSV session, or narrow the clinical search frame."
                ],
            }
        required_scope = ["index_event", "criterion_domains", "entry_limit", "prior_observation", "index_day_boundary", "windows", "exit_strategy"]
        missing = [key for key in required_scope if scope_data.get(key) in (None, "", [], {})]
        if not request.confirmed_scope or missing:
            return {"status": "needs_clarification", "narrative_statement": narrative, "required_scope_fields": required_scope, "missing_scope_fields": missing, "questions": ["Confirm the index event and whether it is the first qualifying event or first raw event.", "Confirm the OMOP domain for every clinical criterion.", "Confirm entry-event limit, observation/washout, index-day boundaries, temporal windows, and exit strategy."], "concept_review_mode": request.concept_review_mode}
        if scope_data.get("visit_overlap") and scope_data.get("visit_overlap_mode") not in {"entry", "attrition"}:
            return {
                "status": "needs_clarification",
                "narrative_statement": narrative,
                "required_scope_fields": [*required_scope, "visit_overlap_mode"],
                "missing_scope_fields": ["visit_overlap_mode"],
                "questions": ["Confirm whether the Visit overlap belongs in the qualifying entry event (`entry`) or is an attrition/inclusion restriction (`attrition`)."],
                "concept_review_mode": request.concept_review_mode,
            }
        if request.concept_review_mode == "required" and not concept_set_data:
            if self._mcp_client is None:
                return {"status": "error", "error": "MCP client unavailable"}
            candidate_list, concept_provenance, direct_candidate_ids = self._retrieve_phenotype_concept_lanes(
                scope_data, candidate_limit=request.candidate_limit
            )
            return self._deliver_phenotype_review(
                {"status": "needs_concept_review", "narrative_statement": narrative, "scope": scope_data, "concept_review_mode": request.concept_review_mode, "concept_candidates": candidate_list, "concept_provenance": concept_provenance},
                review_delivery=request.review_delivery,
                direct_candidate_ids=direct_candidate_ids,
            )
        if request.concept_review_mode == "propose" and not concept_set_data:
            domains = sorted({str(value) for value in scope_data.get("criterion_domains", {}).values() if value})
            query = str(scope_data.get("index_event") or narrative)
            bundle = self.call_tool("phenotype_make_computable_prompt_bundle", {})
            bundle_payload = bundle.get("full_result") or {}
            if bundle.get("status") != "ok" or bundle_payload.get("error"):
                return {"status": "unavailable", "error": "computable_prompt_bundle_failed", "details": bundle}

            concept_build: Dict[str, Any] = {"mode": request.concept_build_mode}
            ontology_descendant_pairs: List[Dict[str, int]] = []
            if request.concept_build_mode == "grounded":
                term_prompt = build_lint_prompt(
                    bundle_payload.get("concept_terms_overview", ""),
                    bundle_payload.get("concept_terms_spec", ""),
                    bundle_payload.get("concept_terms_schema", {}),
                    "phenotype_make_computable_concept_terms",
                    {"narrative_statement": narrative, "scope": scope_data, "index_event": query},
                    max_kb=4,
                )
                with self._phenotype_make_computable_llm_lock:
                    terms_result = self._call_llm(term_prompt, required_keys=["terms"])
                if terms_result.status != "ok":
                    return {
                        "status": "unavailable",
                        "error": "concept_term_generation_failed",
                        "diagnostics": self._llm_diagnostics(terms_result),
                    }
                try:
                    term_proposal = PhenotypeConceptTermProposal.model_validate(terms_result.parsed_content)
                except ValidationError as exc:
                    return {
                        "status": "unavailable",
                        "error": "concept_term_generation_invalid",
                        "term_validation_errors": exc.errors(include_url=False, include_context=False, include_input=False),
                        "diagnostics": self._llm_diagnostics(terms_result),
                    }
                search_terms: List[str] = []
                for term in [query, *term_proposal.terms]:
                    normalized = str(term).strip()
                    if normalized and normalized.casefold() not in {item.casefold() for item in search_terms}:
                        search_terms.append(normalized)
                search_terms = search_terms[:5]
                search_candidates: List[Dict[str, Any]] = []
                search_runs: List[Dict[str, Any]] = []
                for term_index, term in enumerate(search_terms):
                    search_result = self.call_tool(
                        "vocab_search_standard",
                        {"query": term, "domains": domains or None, "limit": 20},
                    )
                    search_payload = search_result.get("full_result") or {}
                    if search_result.get("status") != "ok" or search_payload.get("error"):
                        return {
                            "status": "unavailable",
                            "error": "concept_vocabulary_search_failed",
                            "details": search_result,
                            "term": term,
                        }
                    rows = search_payload.get("concepts") or []
                    search_runs.append({"term": term, "count": len(rows), "status": search_result.get("status")})
                    for row in rows:
                        enriched = dict(row)
                        enriched["sourceTerm"] = term
                        enriched["sourceStage"] = "index_event_search" if term_index == 0 else "term_expansion_search"
                        search_candidates.append(enriched)
                standard_result = self.call_tool(
                    "vocab_filter_standard_concepts",
                    {"concepts": search_candidates, "domains": domains or None},
                )
                standard_payload = standard_result.get("full_result") or {}
                if standard_result.get("status") != "ok" or standard_payload.get("error"):
                    return {
                        "status": "unavailable",
                        "error": "concept_standardization_failed",
                        "details": standard_result,
                    }
                raw_candidates = standard_payload.get("concepts") or []
                # Grounded mode searches several LLM-suggested terms. Keep the
                # proposal payload within the same bounded candidate contract as
                # search-only mode: every direct candidate needs an LLM
                # assessment, so passing the full union can exceed the model's
                # completion budget before it can produce a complete JSON plan.
                unique_raw_candidates: List[Dict[str, Any]] = []
                seen_raw_candidate_ids: set[int] = set()
                for row in raw_candidates:
                    concept_id = row.get("conceptId")
                    if concept_id in (None, ""):
                        continue
                    normalized_concept_id = int(concept_id)
                    if normalized_concept_id in seen_raw_candidate_ids:
                        continue
                    seen_raw_candidate_ids.add(normalized_concept_id)
                    unique_raw_candidates.append(row)
                    if len(unique_raw_candidates) >= request.candidate_limit:
                        break
                raw_candidates = unique_raw_candidates
                direct_candidate_ids = {int(row["conceptId"]) for row in raw_candidates if row.get("conceptId") not in (None, "")}
                relationship_ids = ["Ontology-descendant", "Patient context", "Lexical via standard"]
                raw_candidate_ids = [int(row.get("conceptId")) for row in raw_candidates if row.get("conceptId") not in (None, "")]
                relationship_expansion: Dict[str, Any] = {
                    "requested_relationship_ids": relationship_ids,
                    "status": "not_run",
                    "related_candidate_count": 0,
                }
                related_candidates: List[Dict[str, Any]] = []
                if raw_candidate_ids:
                    related_result = self.call_tool(
                        "phoebe_related_concepts",
                        {"concept_ids": raw_candidate_ids, "relationship_ids": relationship_ids},
                    )
                    related_payload = related_result.get("full_result") or {}
                    relationship_expansion.update({
                        "status": related_result.get("status"),
                        "provider": related_payload.get("provider"),
                        "raw_count": related_payload.get("raw_count"),
                        "controls": related_payload.get("controls"),
                    })
                    if related_result.get("status") == "ok" and not related_payload.get("error"):
                        related_rows = related_payload.get("concepts") or []
                        related_standard = self.call_tool(
                            "vocab_filter_standard_concepts",
                            {"concepts": related_rows, "domains": domains or None},
                        )
                        related_standard_payload = related_standard.get("full_result") or {}
                        if related_standard.get("status") == "ok" and not related_standard_payload.get("error"):
                            related_candidates = related_standard_payload.get("concepts") or []
                            relationship_expansion["standardization_status"] = related_standard.get("status")
                        else:
                            relationship_expansion["status"] = "standardization_unavailable"
                            relationship_expansion["error"] = related_standard_payload.get("error") or related_standard.get("warnings")
                        for related in related_rows:
                            if str(related.get("relationshipId") or "") != "Ontology-descendant":
                                continue
                            source_id = related.get("sourceConceptId")
                            descendant_id = related.get("conceptId")
                            if source_id not in (None, "") and descendant_id not in (None, ""):
                                ontology_descendant_pairs.append({
                                    "ancestor_concept_id": int(source_id),
                                    "descendant_concept_id": int(descendant_id),
                                })
                    else:
                        relationship_expansion["error"] = related_payload.get("error") or related_result.get("warnings")

                merged_candidates: Dict[int, Dict[str, Any]] = {}
                for row in [*raw_candidates, *related_candidates]:
                    if row.get("conceptId") in (None, ""):
                        continue
                    concept_id = int(row["conceptId"])
                    candidate = dict(row)
                    if candidate.get("relationshipId"):
                        candidate["sourceStage"] = "phoebe_related_concepts"
                    existing = merged_candidates.get(concept_id)
                    if existing is None:
                        merged_candidates[concept_id] = candidate
                    elif candidate.get("relationshipId"):
                        evidence = list(existing.get("relationshipEvidence") or [])
                        evidence.append({
                            "relationshipId": candidate.get("relationshipId"),
                            "sourceConceptId": candidate.get("sourceConceptId"),
                        })
                        existing["relationshipEvidence"] = evidence
                prehydrated_candidates = list(merged_candidates.values())
                concept_ids = [int(row["conceptId"]) for row in prehydrated_candidates]
                hydrated = self.call_tool("vocab_fetch_concepts", {"concept_ids": concept_ids, "concepts": prehydrated_candidates}) if concept_ids else None
                hydrated_payload = (hydrated or {}).get("full_result") or {}
                hydrated_candidates = hydrated_payload.get("concepts", prehydrated_candidates)
                candidate_list = []
                for candidate in hydrated_candidates:
                    concept_id = candidate.get("conceptId")
                    original = merged_candidates.get(int(concept_id)) if concept_id not in (None, "") else None
                    candidate_list.append({**(original or {}), **candidate})
                relationship_expansion["related_candidate_count"] = len(related_candidates)
                relationship_expansion["ontology_descendant_pair_count"] = len(ontology_descendant_pairs)
                concept_provenance = {
                    "tool": "grounded_vocabulary_pipeline",
                    "query": query,
                    "domains": domains,
                    "search_terms": search_terms,
                    "search_runs": search_runs,
                    "search_candidate_count": len(search_candidates),
                    "standard_candidate_count": len(raw_candidates),
                    "relationship_expansion": relationship_expansion,
                    "tool_status": standard_result.get("status"),
                    "metadata_tool": "vocab_fetch_concepts",
                    "metadata_status": (hydrated or {}).get("status"),
                }
                concept_build.update({
                    "terms": search_terms,
                    "term_diagnostics": self._llm_diagnostics(terms_result),
                    "relationship_expansion": relationship_expansion,
                    "step_counts": {
                        "search_candidates": len(search_candidates),
                        "standard_candidates": len(raw_candidates),
                        "related_candidates": len(related_candidates),
                        "hydrated_candidates": len(candidate_list),
                    },
                })
            else:
                candidates = self.call_tool("vocab_search_standard", {"query": query, "domains": domains or None, "limit": request.candidate_limit})
                candidate_payload = candidates.get("full_result") or {}
                raw_candidates = candidate_payload.get("concepts", [])
                direct_candidate_ids = {int(row["conceptId"]) for row in raw_candidates if row.get("conceptId") not in (None, "")}
                concept_ids = [int(row.get("conceptId")) for row in raw_candidates if row.get("conceptId") not in (None, "")]
                hydrated = self.call_tool("vocab_fetch_concepts", {"concept_ids": concept_ids, "concepts": raw_candidates}) if concept_ids else None
                hydrated_payload = (hydrated or {}).get("full_result") or {}
                candidate_list = hydrated_payload.get("concepts", raw_candidates)
                concept_provenance = {
                    "tool": "vocab_search_standard",
                    "query": query,
                    "domains": domains,
                    "tool_status": candidates.get("status"),
                    "metadata_tool": "vocab_fetch_concepts",
                    "metadata_status": (hydrated or {}).get("status"),
                }
                concept_build["step_counts"] = {"hydrated_candidates": len(candidate_list)}

            prompt = build_lint_prompt(
                bundle_payload.get("overview", ""),
                bundle_payload.get("spec", ""),
                bundle_payload.get("output_schema", {}),
                "phenotype_make_computable",
                {
                    "narrative_statement": narrative,
                    "scope": scope_data,
                    "concept_candidates": self._compact_phenotype_assessment_candidates(candidate_list, direct_candidate_ids),
                    "assessment_scope": {"direct_candidate_ids": sorted(direct_candidate_ids), "relationship_context_candidates_are_not_assessed": True},
                    "concept_build": concept_build,
                },
                max_kb=24,
            )
            with self._phenotype_make_computable_llm_lock:
                llm_result = self._call_llm(prompt, required_keys=["status", "scope_check", "candidate_assessments", "concept_sets", "cohort_plan", "assumptions", "warnings"])
            proposed_plan = None
            proposal_errors: List[Dict[str, Any]] = []
            proposal_advisories: List[Dict[str, Any]] = []
            if llm_result.status == "ok":
                try:
                    proposed_plan = PhenotypeMakeComputableProposal.model_validate(llm_result.parsed_content).model_dump(exclude_none=True)
                except ValidationError as exc:
                    proposal_errors = exc.errors(include_url=False, include_context=False, include_input=False)
            if proposed_plan is not None:
                candidate_by_id = {
                    int(candidate["conceptId"]): candidate
                    for candidate in candidate_list
                    if candidate.get("conceptId") not in (None, "")
                }
                candidate_ids = set(candidate_by_id)
                assessment_candidate_ids = candidate_ids & direct_candidate_ids
                assessment_by_id: Dict[int, Dict[str, Any]] = {}
                for assessment_index, assessment in enumerate(proposed_plan.get("candidate_assessments") or []):
                    concept_id = int(assessment["concept_id"])
                    if concept_id not in candidate_ids:
                        proposal_errors.append({
                            "loc": ("candidate_assessments", assessment_index, "concept_id"),
                            "msg": "assessment_concept_not_in_candidates",
                            "type": "value_error",
                        })
                    elif concept_id in assessment_by_id:
                        proposal_errors.append({
                            "loc": ("candidate_assessments", assessment_index, "concept_id"),
                            "msg": "duplicate_candidate_assessment",
                            "type": "value_error",
                        })
                    else:
                        assessment_by_id[concept_id] = assessment
                for concept_id in sorted(assessment_candidate_ids - set(assessment_by_id)):
                    proposal_errors.append({
                        "loc": ("candidate_assessments",),
                        "msg": "missing_candidate_assessment",
                        "type": "value_error",
                        "concept_id": concept_id,
                    })

                seen_ids = set()
                for set_index, concept_set in enumerate(proposed_plan.get("concept_sets") or []):
                    positive_items: List[Dict[str, Any]] = []
                    descendant_ancestor_ids: set[int] = set()
                    for item_index, item in enumerate(concept_set.get("items") or []):
                        concept_id = int(item["concept_id"])
                        if concept_id not in candidate_by_id:
                            proposal_errors.append({
                                "loc": ("concept_sets", set_index, "items", item_index, "concept_id"),
                                "msg": "proposed_concept_not_in_grounded_candidates",
                                "type": "value_error",
                            })
                        elif concept_id in seen_ids:
                            proposal_errors.append({
                                "loc": ("concept_sets", set_index, "items", item_index, "concept_id"),
                                "msg": "duplicate_proposed_concept_id",
                                "type": "value_error",
                            })
                        else:
                            seen_ids.add(concept_id)
                            candidate_domain = str(candidate_by_id[concept_id].get("domainId") or "")
                            if candidate_domain and item.get("domain") != candidate_domain:
                                proposal_errors.append({
                                    "loc": ("concept_sets", set_index, "items", item_index, "domain"),
                                    "msg": "proposed_concept_domain_mismatch",
                                    "type": "value_error",
                                })
                            assessment = assessment_by_id.get(concept_id)
                            if not item.get("is_excluded") and assessment is None:
                                proposal_errors.append({
                                    "loc": ("concept_sets", set_index, "items", item_index, "concept_id"),
                                    "msg": "proposed_concept_not_assessed_for_precision",
                                    "type": "value_error",
                                })
                            elif not item.get("is_excluded") and not assessment["precision_eligible"]:
                                proposal_errors.append({
                                    "loc": ("concept_sets", set_index, "items", item_index, "concept_id"),
                                    "msg": "proposed_concept_marked_precision_ineligible",
                                    "type": "value_error",
                                })
                            if not item.get("is_excluded"):
                                positive_items.append({"conceptId": concept_id})
                                if item.get("include_descendants"):
                                    descendant_ancestor_ids.add(concept_id)
                    active_descendant_pairs = [
                        pair
                        for pair in ontology_descendant_pairs
                        if pair["ancestor_concept_id"] in descendant_ancestor_ids
                    ]
                    if positive_items and active_descendant_pairs:
                        deduped = self.call_tool(
                            "vocab_remove_descendants",
                            {"concepts": positive_items, "ancestor_pairs": active_descendant_pairs},
                        )
                        deduped_payload = deduped.get("full_result") or {}
                        if deduped.get("status") != "ok" or deduped_payload.get("error"):
                            proposal_advisories.append({
                                "loc": ("concept_sets", set_index),
                                "msg": "hierarchy_redundancy_check_unavailable",
                                "type": "advisory",
                                "detail": "No hierarchy simplification was applied; every explicit reviewed policy is retained.",
                            })
                        else:
                            for concept_id in deduped_payload.get("removed_concept_ids") or []:
                                proposal_advisories.append({
                                    "loc": ("concept_sets", set_index, "items"),
                                    "msg": "explicit_child_covered_by_included_ancestor",
                                    "type": "advisory",
                                    "concept_id": concept_id,
                                    "detail": "Covered by an included-descendants ancestor under the current vocabulary hierarchy; retained as an explicit reviewed policy.",
                                })
                fatal_error_messages = {
                    "assessment_concept_not_in_candidates",
                    "proposed_concept_not_in_grounded_candidates",
                }
                if any(error.get("msg") in fatal_error_messages for error in proposal_errors):
                    proposed_plan = None
            proposal_validation_status = (
                "failed" if proposed_plan is None
                else "requires_review" if proposal_errors
                else "passed"
            )
            return self._deliver_phenotype_review(
                {
                    "status": "unavailable" if proposal_validation_status == "failed" else "needs_concept_review",
                    "narrative_statement": narrative,
                    "concept_review_mode": "propose",
                    "scope": scope_data,
                    "concept_build": concept_build,
                    "concept_candidates": candidate_list,
                    "concept_provenance": concept_provenance,
                    "proposed_plan": proposed_plan,
                    "proposal_validation_status": proposal_validation_status,
                    "llm_status": llm_result.status,
                    "proposal_validation_errors": proposal_errors,
                    "proposal_advisories": proposal_advisories,
                    "diagnostics": self._llm_diagnostics(llm_result, include_response_content=False),
                },
                review_delivery=request.review_delivery,
                direct_candidate_ids=direct_candidate_ids,
            )
        mixed_domain_sets = []
        for concept_set in concept_set_data:
            reviewed_items = concept_set.get("items") or concept_set.get("concepts") or []
            domains = sorted({str(item.get("domain") or item.get("domainId")) for item in reviewed_items if isinstance(item, dict) and (item.get("domain") or item.get("domainId"))})
            if len(domains) > 1:
                mixed_domain_sets.append({"concept_set_name": concept_set.get("name") or "unnamed concept set", "domains": domains})
        if mixed_domain_sets and not scope_data.get("multi_domain_entry_policy"):
            return {"status": "needs_clarification", "narrative_statement": narrative, "clarification_type": "mixed_domain_entry", "detected_concept_sets": mixed_domain_sets, "questions": ["Do all listed domains qualify for cohort entry, or is one domain supporting evidence only?", "If more than one domain qualifies, is the index the earliest qualifying event across those domains?", "Confirm the event-date basis for each qualifying domain and whether each reviewed concept family is appropriate for entry."], "decision_options": ["diagnosis_only", "any_qualifying_domain", "supporting_evidence_only"], "clarification_provenance": {"detected_from": "reviewed_concept_sets", "policy_field": "multi_domain_entry_policy"}}
        if self._mcp_client is None:
            return {"status": "error", "error": "MCP client unavailable"}
        emitted = self.call_tool("phenotype_make_computable_emit", {"scope": scope_data, "concept_sets": concept_set_data})
        emitted_payload = emitted.get("full_result") or {}
        source = emitted_payload.get("capr_code")
        entry_point = emitted_payload.get("entry_point")
        if emitted.get("status") != "ok" or not source:
            return {"status": "unavailable", "error": "capr_emission_failed", "details": emitted}
        validated = self.call_tool("phenotype_make_computable_validate", {"capr_code": source})
        result = validated.get("full_result") or {}
        if validated.get("status") != "ok" or result.get("status") != "passed":
            return {"status": "unavailable", "error": "capr_validation_failed", "validation": result}
        return {"status": "ok", "narrative_statement": narrative, "capr": {"filename": "phenotype_definition.R", "entry_point": entry_point, "source": source}, "circe_json": result.get("circe_json"), "validation": {"status": "passed", "messages": result.get("messages", []), "r_environment": result.get("r_environment")}}
    def _wrap_result(self, name: str, result: Dict[str, Any], warnings: List[str]) -> Dict[str, Any]:
        safe_summary = self._safe_summary(result)
        return {
            "status": "ok",
            "tool": name,
            "warnings": warnings,
            "safe_summary": safe_summary,
            "full_result": result,
        }

    def _normalize_result(self, result: Dict[str, Any]) -> Dict[str, Any]:
        if isinstance(result, dict) and "result" in result and isinstance(result["result"], dict):
            return result["result"]
        return result

    def _safe_summary(self, result: Dict[str, Any]) -> Dict[str, Any]:
        if "error" in result:
            return {"error": result.get("error")}

        summary = {"plan": result.get("plan")}
        for key in (
            "findings",
            "patches",
            "actions",
            "risk_notes",
            "phenotype_recommendations",
            "phenotype_improvements",
        ):
            if isinstance(result.get(key), list):
                summary[f"{key}_count"] = len(result.get(key) or [])
        return summary
