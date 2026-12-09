"""The document-type registry is the only place the shared pipeline learns about a type."""
import ast
from pathlib import Path

import pytest

from src.config import doc_types

ROOT = Path(__file__).resolve().parents[1]

# Shared code: must work for any registered type, so it may not import a type's own modules.
SHARED = ["src/eval/run_eval.py", "src/eval/ci_gate.py", "src/pipeline/lambda_handler.py",
          "src/ui/app.py", "src/ui/review.py"]
TYPE_SPECIFIC = ("src.schema.invoice", "src.agent.validators_invoice", "src.agent.loop",
                 "src.extract.textract_baseline", "src.extract.bedrock_structure",
                 "src.schema.cms1500", "src.agent.validators_cms1500", "src.agent.loop_cms1500",
                 "src.extract.cms1500_baseline", "src.extract.cms1500_structure", "src.extract.cms1500_queries",
                 "src.eval.score_cms1500")
TYPE_SPECIFIC_NAMES = {"score_invoice"}  # src.eval.score also holds the shared DocScore / aggregate


def test_every_type_is_complete():
    for dt in doc_types.all_types():
        fields = set(dt.schema.model_fields)
        assert set(dt.scalar_fields) <= fields and set(dt.number_fields) <= set(dt.scalar_fields)
        assert dt.table_field in fields
        assert set(dt.list_fields) <= fields and not set(dt.list_fields) & set(dt.scalar_fields)
        row_model = dt.schema.model_fields[dt.table_field].annotation.__args__[0]
        assert dt.table_columns == list(row_model.model_fields)
        assert dt.textract_method in ("analyze_expense", "analyze_document_queries")
        assert 0 < dt.auto_file_threshold <= 1 and dt.prompt_version and dt.agent_version
        for fn in (dt.baseline, dt.structure, dt.agent, dt.validate, dt.page_text, dt.score):
            assert callable(fn)


def test_unknown_type_is_rejected():
    with pytest.raises(KeyError, match="unknown document type"):
        doc_types.get("w2")


def test_shared_code_does_not_import_type_specific_modules():
    for rel in SHARED:
        tree = ast.parse((ROOT / rel).read_text())
        imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
        imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        bad = sorted(m for m in imported if m.startswith(TYPE_SPECIFIC))
        bad += sorted(a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
                      for a in n.names if a.name in TYPE_SPECIFIC_NAMES)
        assert not bad, f"{rel} imports {bad}; go through src.config.doc_types instead"


def test_build_parses_edited_values():
    inv = doc_types.get("invoice").build({"vendor_name": "A", "total": "12.50", "line_items": [],
                                          "confidence": 1.0})
    assert inv.total == 12.5


def test_changed_fields_works_for_any_schema():
    from src.ui.review import changed_fields
    before = {"patient_name": "A", "diagnosis_codes": ["E11.9"], "service_lines": [{"charge": 1.0}],
              "confidence": 0.5}
    after = {"patient_name": "A", "diagnosis_codes": ["E11.9", "I10"], "service_lines": [{"charge": 2.0}],
             "confidence": 1.0}
    assert changed_fields(before, after) == ["diagnosis_codes", "service_lines[1]"]
