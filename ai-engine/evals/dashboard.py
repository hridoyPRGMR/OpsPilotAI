"""Build a self-contained dashboard page: the template with the report data embedded."""

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from evals import gate

TEMPLATE = Path(__file__).parent / "dashboard.html"
_MARKER = "/*__DATA__*/null"


def build_dashboard(
    report: dict[str, Any], baseline: dict[str, Any] | None, *, template: Path = TEMPLATE
) -> str:
    """Embed the report, the baseline and the gate verdict into the HTML template.

    The verdict comes from ``gate.compare`` so the UI never re-implements the gate rules. It is
    ``None`` (and the page says so) when there is no baseline or it is not comparable.
    """
    checks = None
    if baseline is not None and gate.comparable(baseline, report) is None:
        checks = [asdict(c) for c in gate.compare(baseline, report)]
    payload = json.dumps(
        {"report": report, "baseline": baseline, "checks": checks}, ensure_ascii=False
    )
    # Keep report text (LLM output, questions) from ever closing the <script> element.
    payload = payload.replace("</", "<\\/").replace("<!--", "\\u003c!--")
    html = template.read_text(encoding="utf-8")
    if html.count(_MARKER) != 1:
        raise ValueError("dashboard template is missing its data marker.")
    return html.replace(_MARKER, payload)
