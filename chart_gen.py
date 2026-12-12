import io
from datetime import datetime, timedelta, timezone
from typing import List, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates


def generate_price_chart_png(
    brand: str,
    title: str,
    snapshots: List[Tuple[datetime, int]],
    days: int = 365,
) -> bytes:
    """
    Generates a clean dark-mode PNG price history chart for 30D, 90D, 1Y (365D), or 2Y (730D).
    """
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    filtered = [
        (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt, price)
        for dt, price in snapshots
        if (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt) >= cutoff
    ]
    if not filtered:
        filtered = snapshots[-50:]

    dates = [x[0] for x in filtered]
    prices = [x[1] for x in filtered]

    low_p = min(prices)
    avg_p = int(round(sum(prices) / len(prices)))
    high_p = max(prices)
    curr_p = prices[-1]

    range_label = {30: "30 Days", 90: "90 Days", 365: "1 Year", 730: "2 Years"}.get(days, f"{days} Days")

    fig, ax = plt.subplots(figsize=(9, 4.8), dpi=140)
    fig.patch.set_facecolor("#0f172a")
    ax.set_facecolor("#111827")

    ax.plot(dates, prices, color="#f59e0b", linewidth=2.4, marker="o", markersize=4 if len(dates) <= 30 else 2, label=f"Selling Price (Now: ₹{curr_p:,})")
    ax.fill_between(dates, prices, min(prices) * 0.95, color="#f59e0b", alpha=0.12)

    ax.axhline(avg_p, color="#38bdf8", linestyle="--", linewidth=1.4, label=f"Average: ₹{avg_p:,}")
    ax.axhline(low_p, color="#34d399", linestyle=":", linewidth=1.5, label=f"All-Time Low: ₹{low_p:,}")

    short_title = (f"{brand} — {title}")[:65]
    ax.set_title(f"{short_title} ({range_label})", color="#f8fafc", fontsize=11.5, fontweight="bold", pad=12)
    ax.set_ylabel("Price (INR ₹)", color="#cbd5e1", fontsize=9.5)
    ax.tick_params(colors="#94a3b8", labelsize=8.5)
    ax.grid(color="#334155", alpha=0.35, linestyle="--", linewidth=0.6)

    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)
    for spine in ("bottom", "left"):
        ax.spines[spine].set_color("#334155")

    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b %y" if days >= 365 else "%d %b"))
    fig.autofmt_xdate(rotation=25)

    legend = ax.legend(loc="upper right", facecolor="#0f172a", edgecolor="#334155", fontsize=8.5)
    for text in legend.get_texts():
        text.set_color("#e2e8f0")

    ax.text(
        0.01,
        0.02,
        f"High: ₹{high_p:,} | Low: ₹{low_p:,} | Points: {len(prices)}",
        transform=ax.transAxes,
        color="#94a3b8",
        fontsize=8,
    )

    buf = io.BytesIO()
    plt.tight_layout()
    fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
    plt.close(fig)
    buf.seek(0)
    return buf.getvalue()
