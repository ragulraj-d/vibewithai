"""Renderers that produce a document: JSON, Markdown and HTML.

These share a property the terminal renderer does not: the output outlives the
run. It is committed as a CI artifact, pasted into a pull request, or served
from a dashboard, so it must be self-contained and free of terminal escapes.
"""

from __future__ import annotations

import html
import json
from typing import TYPE_CHECKING

from vibewithai.reports._shared import DISPLAY_LIMIT, ordered

if TYPE_CHECKING:
    from vibewithai.models import CommandResult

__all__ = ["render_html", "render_json", "render_markdown"]


def render_json(result: CommandResult, *, indent: int | None = 2) -> str:
    """Render a result as JSON.

    Args:
        result: The result to render.
        indent: Indentation, or ``None`` for a compact single line.

    Returns:
        JSON text, safe to log — it contains no credentials.
    """
    return json.dumps(result.to_dict(), indent=indent, default=str)


def render_markdown(result: CommandResult) -> str:
    """Render a result as Markdown, suitable for a PR comment or job summary.

    Args:
        result: The result to render.

    Returns:
        Markdown text.
    """
    icon = {"success": "✅", "warning": "⚠️", "failed": "❌", "error": "🛑", "skipped": "⏭️"}
    lines = [
        f"## {icon.get(result.status.value, '•')} `vibewithai {result.command}`",
        "",
        result.summary or "_no summary_",
        "",
    ]

    facts = [f"**Status:** {result.status.value}"]
    if result.score is not None:
        facts.append(f"**Score:** {result.score}/100")
    facts.append(f"**Time:** {result.duration:.2f}s")
    if result.provider:
        facts.append(f"**Provider:** {result.provider} ({result.model})")
    if result.cost_usd is not None and result.cost_usd > 0:
        facts.append(f"**Est. cost:** ${result.cost_usd:.4f}")
    facts.append(f"**Source:** {result.source.value}")
    lines.extend([" · ".join(facts), ""])

    if result.findings:
        counts = result.counts_by_severity
        summary = " · ".join(f"{count} {name}" for name, count in counts.items() if count)
        lines.extend([f"### Findings ({len(result.findings)})", "", summary, ""])
        lines.extend(["| Severity | Location | Issue |", "|---|---|---|"])
        for finding in ordered(result)[:DISPLAY_LIMIT]:
            location = f"`{finding.location}`" if finding.location else "—"
            title = finding.title.replace("|", "\\|")
            lines.append(f"| {finding.severity.value} | {location} | {title} |")
        if len(result.findings) > DISPLAY_LIMIT:
            lines.append(f"\n_…and {len(result.findings) - DISPLAY_LIMIT} more._")
        lines.append("")

    if result.suggestions:
        lines.extend(["### Suggestions", ""])
        lines.extend(
            f"- **{s.title}** ({s.effort} effort)" + (f" — {s.rationale}" if s.rationale else "")
            for s in result.suggestions
        )
        lines.append("")

    if result.warnings:
        lines.extend(["### Warnings", ""])
        lines.extend(f"- {w}" for w in result.warnings)
        lines.append("")

    if result.artifacts:
        lines.extend(["### Generated files", ""])
        lines.extend(
            f"- `{path}` ({len(content.splitlines())} lines)"
            for path, content in result.artifacts.items()
        )
        lines.append("")

    if result.error:
        lines.extend(
            [
                "### Error",
                "",
                f"**{result.error.get('code')}** — {result.error.get('message')}",
                "",
                f"_{result.error.get('remediation')}_",
                "",
            ]
        )
    return "\n".join(lines)


def render_html(result: CommandResult) -> str:
    """Render a result as a self-contained HTML page.

    No external stylesheets or scripts, so the file works from a CI artifact
    store, an email attachment or a local ``file://`` open.

    Args:
        result: The result to render.

    Returns:
        A complete HTML document.
    """
    colours = {
        "critical": "#b91c1c",
        "high": "#dc2626",
        "medium": "#d97706",
        "low": "#0891b2",
        "info": "#6b7280",
    }
    esc = html.escape

    rows = "".join(
        f'<tr><td><span class="sev" style="background:{colours[f.severity.value]}">'
        f"{f.severity.value}</span></td>"
        f"<td><code>{esc(str(f.location) if f.location else '—')}</code></td>"
        f"<td><strong>{esc(f.title)}</strong>"
        + (f'<div class="detail">{esc(f.detail)}</div>' if f.detail else "")
        + f'<div class="src">{esc(f.source)}</div></td></tr>'
        for f in ordered(result)[:DISPLAY_LIMIT]
    )

    score = (
        f'<div class="metric"><div class="value">{result.score}</div>'
        f'<div class="label">score / 100</div></div>'
        if result.score is not None
        else ""
    )

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>vibewithai {esc(result.command)}</title>
<style>
  :root {{ color-scheme: light dark; --bg:#fff; --fg:#111827; --muted:#6b7280;
           --line:#e5e7eb; --card:#f9fafb; }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --bg:#0b0f19; --fg:#e5e7eb; --muted:#9ca3af; --line:#1f2937; --card:#111827; }}
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:2rem 1.25rem; background:var(--bg); color:var(--fg);
          font:15px/1.6 ui-sans-serif,system-ui,-apple-system,Segoe UI,sans-serif; }}
  main {{ max-width:60rem; margin:0 auto; }}
  h1 {{ font-size:1.5rem; margin:0 0 .25rem; }}
  .summary {{ color:var(--muted); margin-bottom:1.5rem; }}
  .metrics {{ display:flex; gap:1rem; flex-wrap:wrap; margin-bottom:2rem; }}
  .metric {{ background:var(--card); border:1px solid var(--line); border-radius:.5rem;
             padding:.75rem 1.25rem; min-width:7rem; }}
  .value {{ font-size:1.5rem; font-weight:600; }}
  .label {{ font-size:.75rem; color:var(--muted); text-transform:uppercase;
            letter-spacing:.04em; }}
  .table-wrap {{ overflow-x:auto; border:1px solid var(--line); border-radius:.5rem; }}
  table {{ border-collapse:collapse; width:100%; min-width:34rem; }}
  th, td {{ text-align:left; padding:.6rem .75rem; border-bottom:1px solid var(--line);
            vertical-align:top; }}
  th {{ font-size:.75rem; text-transform:uppercase; color:var(--muted);
        letter-spacing:.04em; }}
  tr:last-child td {{ border-bottom:none; }}
  code {{ font:13px ui-monospace,SFMono-Regular,Menlo,monospace; }}
  .sev {{ color:#fff; padding:.1rem .5rem; border-radius:.25rem; font-size:.72rem;
          text-transform:uppercase; letter-spacing:.03em; white-space:nowrap; }}
  .detail {{ color:var(--muted); font-size:.875rem; margin-top:.25rem; }}
  .src {{ color:var(--muted); font-size:.72rem; margin-top:.25rem; }}
  footer {{ margin-top:2rem; color:var(--muted); font-size:.8rem; }}
</style></head>
<body><main>
  <h1>vibewithai {esc(result.command)}</h1>
  <p class="summary">{esc(result.summary or "no summary")}</p>
  <div class="metrics">
    <div class="metric"><div class="value">{esc(result.status.value)}</div>
      <div class="label">status</div></div>
    {score}
    <div class="metric"><div class="value">{len(result.findings)}</div>
      <div class="label">findings</div></div>
    <div class="metric"><div class="value">{result.execution_time:.2f}s</div>
      <div class="label">duration</div></div>
  </div>
  <div class="table-wrap"><table>
    <thead><tr><th>Severity</th><th>Location</th><th>Issue</th></tr></thead>
    <tbody>{rows or '<tr><td colspan="3">No findings.</td></tr>'}</tbody>
  </table></div>
  <footer>Generated by vibewithai
    {f"· {esc(result.provider)} / {esc(result.model or '')}" if result.provider else ""}
    · {esc(result.created_at.isoformat(timespec="seconds"))}</footer>
</main></body></html>
"""
