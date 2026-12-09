"""Registry of document types. The pipeline, eval harness, Lambda and review app read this.

Adding a document type = one entry here pointing at its schema, Textract method (and queries),
structuring prompt, validators, agent, scorer and auto-file threshold, plus a labeled data set.
No other module branches on the type name.

Each entry holds references to functions in that type's own modules; nothing type-specific is
duplicated here. Heavy modules are imported lazily so that importing the registry stays cheap
(the Lambda and the CI gate import it before setting up anything else).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from pydantic import BaseModel


@dataclass(frozen=True)
class DocType:
    name: str                                  # S3 key segment and data folder name, e.g. "invoice"
    label: str                                 # shown in the UI type picker
    schema: type[BaseModel]                    # the target structure (ground truth uses it too)
    scalar_fields: list[str]                   # single-value fields: scored per field, editable in the UI
    number_fields: list[str]                   # scalar fields the UI parses as numbers
    table_field: str                           # the repeating rows (line items, service lines)
    table_columns: list[str]
    textract_method: str                       # "analyze_expense" | "analyze_document_queries"
    prompt_version: str                        # frozen structuring prompt used for reported numbers
    agent_version: str                         # correction step version (logged with every record)
    auto_file_threshold: float                 # chosen on dev, reported on held-out
    baseline: Callable[[dict], BaseModel]      # approach 1: Textract output mapped to the schema, no LLM
    structure: Callable[..., tuple[BaseModel, dict]]   # approach 2: (doc_id, textract, allow_call) -> (doc, log)
    agent: Callable[..., Any]                  # approach 3: (doc_id, textract, allow_call, version) -> AgentResult
    validate: Callable[..., list]              # (doc, page_text, response=textract) -> failures
    page_text: Callable[[dict], str]           # Textract response -> plain page text for checks
    score: Callable[..., Any]                  # (doc_id, pred, truth) -> DocScore
    textract_queries: list[dict] = field(default_factory=list)  # for analyze_document_queries
    textract_queries_version: str | None = None  # frozen queries version; part of the Textract cache record
    list_fields: list[str] = field(default_factory=list)  # lists of codes, edited as comma-separated text
    eval_agent_approach: str = "agent"         # run_eval approach that matches the deployed agent (CI gate)

    def build(self, fields: dict) -> BaseModel:
        """Schema instance from plain values (as edited in the review app)."""
        return self.schema.model_validate(fields)


def _invoice() -> DocType:
    from src.agent.loop import AGENT_VERSION, AUTO_FILE_THRESHOLD_V2, process_invoice
    from src.agent.validators_invoice import page_text_from_textract, validate_invoice
    from src.eval.score import score_invoice
    from src.extract.bedrock_structure import PROMPT_VERSION, structure_invoice
    from src.extract.textract_baseline import textract_to_invoice
    from src.schema.invoice import SCALAR_FIELDS, Invoice

    return DocType(
        name="invoice",
        label="Invoice (accounts payable)",
        schema=Invoice,
        scalar_fields=list(SCALAR_FIELDS),
        number_fields=["subtotal", "tax", "total"],
        table_field="line_items",
        table_columns=["description", "quantity", "unit_price", "amount"],
        textract_method="analyze_expense",
        prompt_version=PROMPT_VERSION,
        agent_version=AGENT_VERSION,
        auto_file_threshold=AUTO_FILE_THRESHOLD_V2,
        baseline=textract_to_invoice,
        structure=structure_invoice,
        agent=process_invoice,
        validate=validate_invoice,
        page_text=page_text_from_textract,
        score=score_invoice,
        eval_agent_approach="agent_v2",
    )


def _cms1500() -> DocType:
    from src.agent.loop_cms1500 import AGENT_VERSION, AUTO_FILE_THRESHOLD, process_claim
    from src.agent.validators_cms1500 import page_text_from_textract, validate_claim
    from src.eval.score_cms1500 import score_claim
    from src.extract.cms1500_baseline import queries_to_claim
    from src.extract.cms1500_queries import CMS1500_QUERIES, QUERIES_VERSION
    from src.extract.cms1500_structure import PROMPT_VERSION, structure_claim
    from src.schema.cms1500 import SCALAR_FIELDS, Cms1500Claim

    return DocType(
        name="cms1500",
        label="Medical claim (CMS-1500)",
        schema=Cms1500Claim,
        scalar_fields=list(SCALAR_FIELDS),
        number_fields=["total_charge"],
        table_field="service_lines",
        table_columns=["date_of_service", "place_of_service", "procedure_code", "modifiers",
                       "diagnosis_pointer", "charge", "units"],
        textract_method="analyze_document_queries",
        prompt_version=PROMPT_VERSION,
        agent_version=AGENT_VERSION,
        auto_file_threshold=AUTO_FILE_THRESHOLD,
        baseline=queries_to_claim,
        structure=structure_claim,
        agent=process_claim,
        validate=validate_claim,
        page_text=page_text_from_textract,
        score=score_claim,
        textract_queries=list(CMS1500_QUERIES),
        textract_queries_version=QUERIES_VERSION,
        list_fields=["diagnosis_codes"],
    )


_FACTORIES: dict[str, Callable[[], DocType]] = {"invoice": _invoice, "cms1500": _cms1500}
_LOADED: dict[str, DocType] = {}

DOC_TYPE_NAMES: list[str] = list(_FACTORIES)


def get(name: str) -> DocType:
    """The config for one document type. Raises KeyError for an unknown type."""
    if name not in _FACTORIES:
        raise KeyError(f"unknown document type {name!r}; known: {', '.join(DOC_TYPE_NAMES)}")
    if name not in _LOADED:
        _LOADED[name] = _FACTORIES[name]()
    return _LOADED[name]


def all_types() -> list[DocType]:
    return [get(n) for n in DOC_TYPE_NAMES]
