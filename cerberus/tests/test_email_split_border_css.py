from pathlib import Path

from tests.helpers.css_source import read_app_css


CSS = read_app_css()


def _rule(selector: str) -> str:
    return CSS.split(selector, 1)[1].split("}", 1)[0]


def test_email_split_document_pane_drops_duplicate_border():
    rule = _rule("body.email-doc-split-active.doc-view .doc-editor-pane {")
    assert "border-left: none;" in rule


def test_email_split_panel_keeps_visible_seam():
    # The theme draws a border on every .modal-content; the split must not drop it.
    rule = _rule(".modal.email-snap-left .modal-content {")
    assert "border-right" not in rule
    assert "border: none" not in rule
    theme = (Path(__file__).parents[1] / "static/jarvis-v2/surfaces.css").read_text(encoding="utf-8")
    assert "1px solid" in theme.split("body.jx2-active .modal-content {", 1)[1].split("}", 1)[0]
