"""Terminal summary card renderer with clean non-TTY plain-text degradation."""

from __future__ import annotations

import os
import sys

from .scorecard import Scorecard, Verdict

_ANSI_RESET = "\x1b[0m"
_ANSI_BOLD = "\x1b[1m"
_ANSI_GREEN = "\x1b[32m"
_ANSI_RED = "\x1b[31m"
_ANSI_YELLOW = "\x1b[33m"
_ANSI_CYAN = "\x1b[36m"


def _should_use_color(use_color: bool | None) -> bool:
    if use_color is not None:
        return use_color
    if os.environ.get("NO_COLOR"):
        return False
    try:
        return bool(sys.stdout.isatty())
    except Exception:
        return False


def _colorize(text: str, code: str, enabled: bool) -> str:
    return f"{code}{text}{_ANSI_RESET}" if enabled else text


def render_terminal_card(scorecard: Scorecard, *, use_color: bool | None = None) -> str:
    """Render a compact ASCII/ANSI result card for a Scorecard."""
    color = _should_use_color(use_color)
    verdict_color = {
        Verdict.PASS: _ANSI_GREEN,
        Verdict.FAIL: _ANSI_RED,
        Verdict.WARN: _ANSI_YELLOW,
        Verdict.INCONCLUSIVE: _ANSI_YELLOW,
        Verdict.INVALID: _ANSI_RED,
    }.get(scorecard.verdict, _ANSI_CYAN)

    border = "=" * 72
    sep = "-" * 72
    verdict_badge = _colorize(f"[{scorecard.verdict.value}]", _ANSI_BOLD + verdict_color, color)
    header = _colorize(f"{scorecard.test_id} | {scorecard.title}", _ANSI_BOLD + _ANSI_CYAN, color)

    lines: list[str] = [
        border,
        f"{header}  {verdict_badge}",
        sep,
        f"Summary : {scorecard.summary}",
    ]

    if scorecard.checks:
        lines.append("Checks  :")
        for chk in scorecard.checks:
            tag = _colorize("PASS", _ANSI_GREEN, color) if chk.passed else _colorize("FAIL", _ANSI_RED, color)
            lines.append(f"  [{tag}] {chk.name}: actual={chk.actual} (expected {chk.expected})")

    if scorecard.artifacts:
        lines.append("Artifacts:")
        for key, path in sorted(scorecard.artifacts.items()):
            lines.append(f"  - {key}: {path}")

    lines.append(border)
    return "\n".join(lines)
