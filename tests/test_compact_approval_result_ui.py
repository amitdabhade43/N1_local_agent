from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_operation_result_uses_compact_summary_instead_of_generic_result_table():
    source = (ROOT / "static" / "agui-ui.js").read_text(encoding="utf-8")
    branch = source.split('if (spec.component === "operation_result") {', 1)[1].split(
        '\n    }\n    const wrap = el("section", "ninja-genui");', 1
    )[0]
    assert 'ninja-operation-status' in branch
    assert 'ninja-operation-summary' in branch
    assert 'Technical details' in branch
    assert 'metricCard("Records"' not in branch
    assert 'ninja-genui-tablewrap' not in branch


def test_completed_approval_hides_review_controls_but_keeps_raw_response_collapsed():
    source = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    assert ".approval-card-complete>.approval-details,.approval-card-complete>.approval-controls{display:none}" in source
    assert "card.classList.add('approval-card-complete')" in source
    assert "rawSummary.textContent='View API response'" in source
    assert "raw.append(rawSummary,rawPre)" in source
