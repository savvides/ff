"""Execution engine, mode resolution, and Rich renderers for the QA system."""

from __future__ import annotations

import json
import os
import time
from typing import Any, Callable, Dict, List, Optional

from rich.console import Console

from ff.output import (
    emit_json,
    get_console,
    is_json,
    is_plain,
    render_line,
    render_panel,
    render_table,
    serialize_value,
)
from ff.qa.models import QACheck, QAInvariantError, QAReport
from ff.qa.validators import (
    validate_ask,
    validate_cleanup,
    validate_draft,
    validate_lineup,
    validate_comparison,
    validate_weekly_waivers,
    validate_movers,
    validate_news,
    validate_news_review,
    validate_picks,
    validate_power,
    validate_prospect_board,
    validate_rookie_mock,
    validate_roster,
    validate_setup,
    validate_standings,
    validate_trade,
    validate_values,
    validate_waivers,
    validate_window,
)

VALIDATOR_MAP: Dict[str, Callable[..., List[QACheck]]] = {
    "setup": validate_setup,
    "roster": validate_roster,
    "power": validate_power,
    "picks": validate_picks,
    "values": validate_values,
    "trade": validate_trade,
    "movers": validate_movers,
    "lineup": validate_lineup,
    "compare": validate_comparison,
    "weekly_waivers": validate_weekly_waivers,
    "cleanup": validate_cleanup,
    "news": validate_news,
    "news_review": validate_news_review,
    "waivers": validate_waivers,
    "draft": validate_draft,
    "prospect_board": validate_prospect_board,
    "rookie_mock": validate_rookie_mock,
    "standings": validate_standings,
    "window": validate_window,
    "ask": validate_ask,
}

def get_qa_mode() -> str:
    """Resolve the active QA mode from the FF_QA environment variable.

    Returns:
        'off': checks run silently (default).
        'summary': prints a 1-line verification footer after command execution.
        'verbose': prints a full tabular inspection of every invariant check.
        'strict': raises QAInvariantError on any invariant failure.
    """
    raw = os.getenv("FF_QA", "").strip().lower()
    if raw in ("1", "true", "summary", "on"):
        return "summary"
    if raw in ("verbose", "detail"):
        return "verbose"
    if raw == "strict":
        return "strict"
    return "off"


def run_qa(command_name: str, **kwargs: Any) -> QAReport:
    """Execute domain invariants for the given command and generate a QAReport."""
    start = time.perf_counter()
    validator = VALIDATOR_MAP.get(command_name)

    if validator is not None:
        try:
            checks = validator(**kwargs)
        except Exception as exc:
            checks = [QACheck(name=f"{command_name} Exception", passed=False, message=str(exc))]
    else:
        checks = [QACheck(name=f"{command_name} Unknown", passed=True, message="No validator registered")]

    duration_ms = (time.perf_counter() - start) * 1000.0
    report = QAReport.from_checks(command_name, checks, duration_ms=duration_ms)

    mode = get_qa_mode()
    if mode == "strict" and not report.passed:
        raise QAInvariantError(command_name, report.errors)

    return report



def _emit_qa_json(payload: Any, console: Optional[Console]) -> None:
    if console is not None and console.record:
        con = get_console(console)
        con.print(json.dumps(serialize_value(payload), indent=2), markup=False, highlight=False)
    else:
        emit_json(payload)


def render_qa_footer(
    report: QAReport,
    console: Optional[Console] = None,
    mode: Optional[str] = None,
) -> None:
    """Render the post-command QA status footer to the console."""
    resolved_mode = mode or get_qa_mode()

    if resolved_mode == "off":
        if not report.passed:
            if is_json():
                _emit_qa_json(report, console)
                return
            if is_plain():
                render_line(
                    f"WARNING: QA Invariant Warning in {report.command}: "
                    f"{len(report.errors)} issue(s) detected",
                    markup=False,
                    console=console,
                )
            else:
                render_line(
                    f"[dim red]⚠ QA Invariant Warning in {report.command}: "
                    f"{len(report.errors)} issue(s) detected[/]",
                    console=console,
                )
        return

    if is_json():
        _emit_qa_json(report, console)
        return

    if resolved_mode in ("summary", "strict"):
        if report.passed:
            if is_plain():
                render_line(
                    f"PASS: QA: {report.checks_passed} checks passed ({report.duration_ms:.1f}ms)",
                    markup=False,
                    console=console,
                )
            else:
                render_line(
                    f"[dim green]✔ QA: {report.checks_passed} checks passed ({report.duration_ms:.1f}ms)[/]",
                    console=console,
                )
        else:
            if is_plain():
                render_line(
                    f"FAIL: QA: {report.checks_failed}/{len(report.checks)} "
                    f"checks failed ({report.duration_ms:.1f}ms)",
                    markup=False,
                    console=console,
                )
                for err in report.errors:
                    render_line(f"  - {err}", markup=False, console=console)
            else:
                render_line(
                    f"[bold red]✖ QA: {report.checks_failed}/{len(report.checks)} "
                    f"checks failed ({report.duration_ms:.1f}ms)[/]",
                    console=console,
                )
                for err in report.errors:
                    render_line(f"  [red]• {err}[/]", console=console)
        if report.warnings:
            for warn in report.warnings:
                if is_plain():
                    render_line(f"  - {warn}", markup=False, console=console)
                else:
                    render_line(f"  [yellow]• {warn}[/]", console=console)

    elif resolved_mode == "verbose":
        rows = []
        for c in report.checks:
            if c.passed:
                status = "[green]PASS[/]"
                details = f"[dim]{c.message or 'OK'}[/]"
            elif c.is_warning:
                status = "[yellow]WARN[/]"
                details = f"[yellow]{c.message}[/]"
            else:
                status = "[bold red]FAIL[/]"
                details = f"[red]{c.message}[/]"
            rows.append((status, c.name, details))

        render_table(
            f"QA Inspection — {report.command} ({report.duration_ms:.1f}ms)",
            (
                {"header": "status", "justify": "center", "width": 8},
                {"header": "check name", "style": "bold"},
                "details",
            ),
            rows,
            show_edge=False,
            console=console,
        )


def render_qa_full_report(
    reports: List[QAReport],
    console: Optional[Console] = None,
) -> None:
    """Render a comprehensive multi-command QA health scorecard."""
    total_checks = sum(len(r.checks) for r in reports)
    total_passed = sum(r.checks_passed for r in reports)
    total_failed = sum(r.checks_failed for r in reports)
    total_duration = sum(r.duration_ms for r in reports)

    all_passed = all(r.passed for r in reports)

    if is_json():
        _emit_qa_json(
            {
                "passed": all_passed,
                "total_checks": total_checks,
                "checks_passed": total_passed,
                "checks_failed": total_failed,
                "total_duration_ms": round(total_duration, 2),
                "reports": reports,
            },
            console,
        )
        return

    rows = []
    for r in reports:
        status = "[green]PASS[/]" if r.passed else "[bold red]FAIL[/]"
        notes = (
            f"[red]{len(r.errors)} errors[/]"
            if r.errors
            else ("[yellow]warnings[/]" if r.warnings else "[dim]clean[/]")
        )
        rows.append((
            r.command,
            status,
            str(r.checks_passed),
            str(r.checks_failed),
            f"{r.duration_ms:.1f}ms",
            notes,
        ))

    render_table(
        f"QA Health Scorecard — {len(reports)} Commands Audited",
        (
            {"header": "command", "style": "bold"},
            ("status", "center"),
            ("passed", "right"),
            ("failed", "right"),
            ("latency", "right"),
            "notes",
        ),
        rows,
        console=console,
    )

    badge = (
        "[bold green]ALL INVARIANTS PASSED[/]"
        if all_passed
        else "[bold red]INVARIANT FAILURES DETECTED[/]"
    )
    render_panel(
        f"Result: {badge}\n"
        f"Checks: [green]{total_passed} passed[/] / [red]{total_failed} failed[/] ({total_checks} total)\n"
        f"Total Audit Latency: [cyan]{total_duration:.1f}ms[/]",
        title="QA Summary",
        console=console,
    )
