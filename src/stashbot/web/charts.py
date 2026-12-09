"""Server-rendered SVG charts for the dashboard (no chart library, no inline styles).

* 12 months income vs. expense: grouped bars on one axis, 4 px rounded data ends anchored at
  the baseline, 2 px gap between the pair, recessive grid, a full-height hover target per
  month with a native tooltip (``<title>``). Legend and a table view are in the template.
* Expenses by category: a ranked bar list (name, bar, amount, share) – easier to compare than
  a donut.

Colors come from CSS classes (``.s-income``/``.s-expense``) so light/dark mode switch in
``app.css``. Palette validated with the dataviz checks (blue/orange, both modes).
"""

from __future__ import annotations

from collections.abc import Sequence
from html import escape
from typing import Any

from markupsafe import Markup

from stashbot.core.money import format_cents

MONTHS_DE = ("Jan", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez")
WIDTH, HEIGHT = 720, 240
LEFT, RIGHT, TOP, BOTTOM = 70, 8, 12, 26
RADIUS = 4
PAIR_GAP = 2


def month_label(month: str, *, with_year: bool = False) -> str:
    label = MONTHS_DE[int(month[5:7]) - 1]
    return f"{label} {month[:4]}" if with_year else label


def nice_max(value: int) -> int:
    """Round the axis maximum up to 1/2/2.5/4/5 × 10^n cents (at least 10 €)."""
    value = max(value, 1000)
    magnitude = 1
    while magnitude * 10 <= value:
        magnitude *= 10
    for step in (1, 2, 2.5, 4, 5, 10):
        candidate = int(step * magnitude)
        if candidate >= value:
            return candidate
    return 10 * magnitude


def _bar(x: float, y: float, w: float, h: float, cls: str) -> str:
    """Bar with rounded top corners only (anchored to the baseline)."""
    if h <= 0:
        return ""
    r = min(RADIUS, h, w / 2)
    return (
        f'<path class="{cls}" d="M{x:.1f},{y + h:.1f}V{y + r:.1f}'
        f"Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f}H{x + w - r:.1f}"
        f'Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f}V{y + h:.1f}Z"/>'
    )


def _axis_amount(cents: int) -> str:
    euros = cents // 100
    if euros >= 10_000:
        return f"{euros // 1000} T€"
    return f"{euros:,} €".replace(",", ".")


def monthly_bars(
    series: Sequence[dict[str, Any]], currency: str, *, width: int = WIDTH, css_class: str = ""
) -> Markup:
    plot_w = width - LEFT - RIGHT
    plot_h = HEIGHT - TOP - BOTTOM
    top_value = nice_max(max([0, *(s["income"] for s in series), *(s["expense"] for s in series)]))
    parts = [
        f'<svg class="chart {css_class}" viewBox="0 0 {width} {HEIGHT}" role="img" '
        f'aria-label="Einnahmen und Ausgaben der letzten {len(series)} Monate">'
    ]
    for i in range(5):  # gridlines + y ticks
        value = top_value * i // 4
        y = TOP + plot_h - plot_h * i / 4
        cls = "baseline" if i == 0 else "grid"
        parts.append(
            f'<line class="{cls}" x1="{LEFT}" x2="{width - RIGHT}" y1="{y:.1f}" y2="{y:.1f}"/>'
        )
        parts.append(
            f'<text class="tick" x="{LEFT - 8}" y="{y + 4:.1f}" text-anchor="end">'
            f"{escape(_axis_amount(value))}</text>"
        )
    group = plot_w / max(len(series), 1)
    bar_w = min(16.0, (group - 10) / 2)
    for index, item in enumerate(series):
        gx = LEFT + index * group
        center = gx + group / 2
        title = (
            f"{month_label(item['month'], with_year=True)}: "
            f"Einnahmen {format_cents(item['income'], currency)}, "
            f"Ausgaben {format_cents(item['expense'], currency)}"
        )
        parts.append(f'<g class="month"><title>{escape(title)}</title>')
        parts.append(
            f'<rect class="hit" x="{gx:.1f}" y="{TOP}" width="{group:.1f}" height="{plot_h}"/>'
        )
        for offset, key, cls in ((-1, "income", "s-income"), (0, "expense", "s-expense")):
            h = plot_h * item[key] / top_value
            x = center + offset * (bar_w + PAIR_GAP / 2) + (PAIR_GAP / 2 if offset == 0 else 0)
            parts.append(_bar(x, TOP + plot_h - h, bar_w, h, cls))
        parts.append("</g>")
        parts.append(
            f'<text class="tick" x="{center:.1f}" y="{HEIGHT - 8}" text-anchor="middle">'
            f"{escape(month_label(item['month']))}</text>"
        )
    parts.append("</svg>")
    return Markup("".join(parts))


def category_rows(items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows for the ranked bar list: label, amount, share and bar length (0–100)."""
    total = sum(i["cents"] for i in items) or 1
    largest = max((i["cents"] for i in items), default=1) or 1
    rows = []
    for item in items:
        label = f"{item['icon']} {item['name']}" if item.get("icon") else item["name"]
        rows.append(
            {
                "label": label,
                "cents": item["cents"],
                "share": round(item["cents"] * 100 / total),
                "length": max(1.0, item["cents"] * 100 / largest),
            }
        )
    return rows


def meter(length: float) -> Markup:
    """A single bar for the ranked list (SVG attributes instead of inline styles).

    The SVG stretches to the column; ``vector-effect: non-scaling-stroke`` (CSS) keeps the
    8 px stroke and its round caps undistorted.
    """
    end = max(min(length, 100.0), 0.5) * 3  # viewBox is 300 wide
    return Markup(
        '<svg class="meter" viewBox="0 0 300 8" preserveAspectRatio="none" aria-hidden="true">'
        '<line class="track" x1="0" y1="4" x2="300" y2="4"/>'
        f'<line class="fill" x1="0" y1="4" x2="{end:.1f}" y2="4"/></svg>'
    )
