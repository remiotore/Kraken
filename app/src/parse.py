"""Parser de la tabla macro del MCP y helpers de formato.

Puro: no depende de app.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional


def _parse_intensity(raw: str) -> int:
    raw = raw.strip()
    if raw == "0":
        return 0
    return min(max(raw.count("●"), 0), 5)


def parse_macro_table(markdown: str) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    for line in markdown.strip().splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 5:
            continue
        if cells[0].lower() == "ticker" or set(cells[0]) <= {"-", ":"}:
            continue
        rows.append({
            "ticker": cells[0],
            "direction": cells[1].upper(),
            "intensity": _parse_intensity(cells[2]),
            "hold": cells[3],
            "exit": cells[4],
        })
    return rows


def _na(value: Any, decimals: Optional[int] = None) -> str:
    if value is None:
        return "—"
    if decimals is not None:
        return f"{value:.{decimals}f}"
    return str(value)
