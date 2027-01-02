"""Helpers de presentación para el ciclo de escaneo (/scan).

Dos niveles visuales, sin tocar la lógica de decisión:

  * phase()   -> cabecera con icono:  🔎 Phase 1/3: <acción>
  * task*()   -> subtask sin icono, indentada: "  - <verbo/estado> — <detalle>"

Regla: solo phase() emite icono. task*() nunca.
"""

from __future__ import annotations

SCORE_THRESHOLD = 60

# Flecha = dirección (LONG/SHORT/neutro); el color del score = confianza.
_ARROWS = {"LONG": "▲", "SHORT": "▼"}


def phase(icon: str, n: int, action: str) -> str:
    """Cabecera de fase: una sola línea, el único sitio que emite icono."""
    return f"{icon} Phase {n}/3: {action}"


def task(msg: str) -> str:
    """Subtask: sin icono, indentada 2 espacios, guion simple."""
    return f"  - {msg}"


def task_ok(msg: str) -> str:
    return f"  - OK — {msg}"


def task_fail(msg: str) -> str:
    return f"  - FAIL — {msg}"


def task_skip(msg: str) -> str:
    return f"  - SKIP — {msg}"


def score_badge(score: float, threshold: float = SCORE_THRESHOLD) -> str:
    """Semáforo del score: 🟢 ≥80, 🟡 60-79, 🔴 <60 (texto si no hay color)."""
    if score >= 80:
        return "🟢 alto"
    if score >= threshold:
        return "🟡 medio"
    return "🔴 bajo"


def direction_arrow(direction: str) -> str:
    return _ARROWS.get(direction, "▬")


def opportunity_block(rows, threshold: float = SCORE_THRESHOLD) -> str:
    """Tabla de oportunidades: flecha + score coloreado, sin ●●●."""
    lines = [
        f"Opportunities (score ≥ {threshold:.0f} — reply /open <n|ticker> [leverage]):"
    ]
    for i, r in enumerate(rows, 1):
        arrow = direction_arrow(r.get("direction", ""))
        badge = score_badge(r.get("score", 0), threshold)
        lines.append(
            f"{i}.  {arrow} {str(r.get('symbol', '')):<20} "
            f"{str(r.get('direction', '')):<5} score {r.get('score')} {badge}   "
            f"close {r.get('hold', '?')}"
        )
    return "\n".join(lines)
