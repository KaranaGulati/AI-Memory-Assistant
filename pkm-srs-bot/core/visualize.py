"""
Spaced repetition visualization — generates charts of upcoming review schedule
and study history. Outputs PNG images for Telegram.
"""

import io
import logging
from collections import Counter
from datetime import date, timedelta

import matplotlib
matplotlib.use("Agg")  # Non-interactive backend for server use
import matplotlib.pyplot as plt
import matplotlib.dates as mdates

from sheets.reader import get_all_records, _get_latest_by_note

logger = logging.getLogger(__name__)

# Consistent style
COLORS = {
    "primary": "#4A90D9",
    "overdue": "#E74C3C",
    "today": "#2ECC71",
    "future": "#3498DB",
    "bg": "#1E1E2E",
    "text": "#CDD6F4",
    "grid": "#45475A",
    "accent": "#F5C211",
}


def generate_schedule_chart(sheet_id: str) -> io.BytesIO | None:
    """
    Generate a bar chart showing the number of notes due each day
    for the next 14 days, plus overdue notes.
    Returns a BytesIO PNG image, or None if no data.
    """
    today = date.today()
    latest_by_note = _get_latest_by_note(sheet_id)

    if not latest_by_note:
        return None

    # Count notes per day (including overdue grouped into "Overdue")
    day_counts = Counter()
    overdue_count = 0

    for record in latest_by_note.values():
        if record.status not in ("Active", "Intensive"):
            continue
        if record.next_revision_date is None:
            continue

        if record.next_revision_date < today:
            overdue_count += 1
        elif record.next_revision_date <= today + timedelta(days=13):
            day_counts[record.next_revision_date] += 1

    if not day_counts and overdue_count == 0:
        return None

    # Build data for 14 days
    dates = [today + timedelta(days=i) for i in range(14)]
    counts = [day_counts.get(d, 0) for d in dates]
    labels = [d.strftime("%b %d") for d in dates]

    # Color bars: today = green, others = blue
    bar_colors = []
    for d in dates:
        if d == today:
            bar_colors.append(COLORS["today"])
        else:
            bar_colors.append(COLORS["future"])

    # Create figure
    fig, ax = plt.subplots(figsize=(10, 4.5), dpi=120)
    try:
        fig.patch.set_facecolor(COLORS["bg"])
        ax.set_facecolor(COLORS["bg"])

        # Add overdue bar at the left if any
        if overdue_count > 0:
            all_labels = ["Overdue"] + labels
            all_counts = [overdue_count] + counts
            all_colors = [COLORS["overdue"]] + bar_colors
        else:
            all_labels = labels
            all_counts = counts
            all_colors = bar_colors

        bars = ax.bar(range(len(all_labels)), all_counts, color=all_colors,
                      edgecolor="none", width=0.7)

        # Add count labels on top of bars
        for bar, count in zip(bars, all_counts):
            if count > 0:
                ax.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + 0.1,
                        str(count), ha="center", va="bottom",
                        fontsize=10, fontweight="bold", color=COLORS["text"])

        # Styling
        ax.set_xticks(range(len(all_labels)))
        ax.set_xticklabels(all_labels, rotation=45, ha="right",
                           fontsize=8, color=COLORS["text"])
        ax.set_ylabel("Notes Due", fontsize=10, color=COLORS["text"])
        ax.set_title("Upcoming Review Schedule", fontsize=14,
                     fontweight="bold", color=COLORS["text"], pad=12)
        ax.tick_params(axis="y", colors=COLORS["text"], labelsize=9)
        ax.grid(axis="y", alpha=0.3, color=COLORS["grid"])
        ax.set_axisbelow(True)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.spines["bottom"].set_color(COLORS["grid"])
        ax.spines["left"].set_color(COLORS["grid"])

        # Force integer y-axis
        ax.yaxis.set_major_locator(plt.MaxNLocator(integer=True))

        # Legend
        from matplotlib.patches import Patch
        legend_items = [Patch(facecolor=COLORS["today"], label="Today")]
        if overdue_count > 0:
            legend_items.insert(0, Patch(facecolor=COLORS["overdue"], label="Overdue"))
        legend_items.append(Patch(facecolor=COLORS["future"], label="Upcoming"))
        ax.legend(handles=legend_items, loc="upper right", fontsize=8,
                  facecolor=COLORS["bg"], edgecolor=COLORS["grid"],
                  labelcolor=COLORS["text"])

        plt.tight_layout()

        # Save to BytesIO
        buf = io.BytesIO()
        fig.savefig(buf, format="png", facecolor=fig.get_facecolor(),
                    bbox_inches="tight")
        buf.seek(0)
        return buf
    finally:
        plt.close(fig)


def generate_score_history_chart(sheet_id: str) -> io.BytesIO | None:
    """
    Generate a line chart showing score trends over time across all notes.
    Returns a BytesIO PNG image, or None if no data.
    """
    records = get_all_records(sheet_id)

    # Filter to actual study sessions with scores
    study_sessions = [
        r for r in records
        if r.session_type in ("Study", "Revision", "Intensive")
        and (r.theoretical_score > 0 or r.mcq_score > 0)
    ]

    if len(study_sessions) < 2:
        return None

    # Sort by date
    study_sessions.sort(key=lambda r: (r.date_studied, r.note_name))

    # Group by date — average scores per day
    from collections import defaultdict
    daily_theo: dict[date, list[float]] = defaultdict(list)
    daily_mcq: dict[date, list[float]] = defaultdict(list)

    for r in study_sessions:
        if r.theoretical_score > 0:
            daily_theo[r.date_studied].append(r.theoretical_score)
        if r.mcq_score > 0:
            daily_mcq[r.date_studied].append(r.mcq_score)

    all_dates = sorted(set(daily_theo.keys()) | set(daily_mcq.keys()))

    theo_avgs = [
        sum(daily_theo[d]) / len(daily_theo[d]) * 100
        if d in daily_theo else None
        for d in all_dates
    ]
    mcq_avgs = [
        sum(daily_mcq[d]) / len(daily_mcq[d]) * 100
        if d in daily_mcq else None
        for d in all_dates
    ]

    # Create figure
    fig, ax = plt.subplots(figsize=(10, 4.5), dpi=120)
    try:
        fig.patch.set_facecolor(COLORS["bg"])
        ax.set_facecolor(COLORS["bg"])

        # Plot lines (skip None values)
        theo_dates = [d for d, v in zip(all_dates, theo_avgs) if v is not None]
        theo_vals = [v for v in theo_avgs if v is not None]
        mcq_dates = [d for d, v in zip(all_dates, mcq_avgs) if v is not None]
        mcq_vals = [v for v in mcq_avgs if v is not None]

        if theo_vals:
            ax.plot(theo_dates, theo_vals, "o-", color=COLORS["primary"],
                    linewidth=2, markersize=6, label="Theoretical", alpha=0.9)
        if mcq_vals:
            ax.plot(mcq_dates, mcq_vals, "s-", color=COLORS["accent"],
                    linewidth=2, markersize=6, label="MCQ", alpha=0.9)

        # Styling
        ax.set_ylabel("Score (%)", fontsize=10, color=COLORS["text"])
        ax.set_title("Score Trends Over Time", fontsize=14,
                     fontweight="bold", color=COLORS["text"], pad=12)
        ax.set_ylim(0, 105)
        ax.tick_params(axis="both", colors=COLORS["text"], labelsize=9)
        ax.grid(axis="y", alpha=0.3, color=COLORS["grid"])
        ax.set_axisbelow(True)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.spines["bottom"].set_color(COLORS["grid"])
        ax.spines["left"].set_color(COLORS["grid"])

        # Format x-axis dates
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %d"))
        ax.xaxis.set_major_locator(mdates.DayLocator(interval=max(1, len(all_dates) // 7)))
        plt.setp(ax.xaxis.get_majorticklabels(), rotation=45, ha="right")

        ax.legend(loc="lower right", fontsize=9, facecolor=COLORS["bg"],
                  edgecolor=COLORS["grid"], labelcolor=COLORS["text"])

        plt.tight_layout()

        buf = io.BytesIO()
        fig.savefig(buf, format="png", facecolor=fig.get_facecolor(),
                    bbox_inches="tight")
        buf.seek(0)
        return buf
    finally:
        plt.close(fig)
