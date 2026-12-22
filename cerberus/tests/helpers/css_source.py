"""The app stylesheet as one string, for tests that check rules in it."""

from pathlib import Path

APP_CSS_DIR = Path(__file__).resolve().parents[2] / "static" / "css" / "app"


def read_app_css() -> str:
    # File names start with their place in the cascade, so name order is load order.
    parts = sorted(APP_CSS_DIR.glob("*.css"))
    assert parts, f"no stylesheets in {APP_CSS_DIR}"
    return "\n".join(p.read_text(encoding="utf-8") for p in parts)
