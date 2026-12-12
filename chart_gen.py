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
    mrp: int = 0,
    final_payable: int = 0,
) -> bytes:
    """
    Pro dark-mode PNG price chart:
      - If < 2 snapshots exist yet (brand-new product), renders a crisp Deal Comparison Bar Chart
        (MRP vs Selling Price vs Final Payable Bill) with clear tracking note instead of an empty 1-dot axis!
      - If >= 2 snapshots exist, renders a full Price History Line Chart with High/Low date callouts,
        Average line, and All-Time Low line.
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

    short_title = f"{brand} — {title}"[:60]
    range_label = {30: "30 Days", 90: "90 Days", 365: "1 Year", 730: "2 Years"}.get(days, f"{days} Days")

    # ==================== CASE 1: BRAND NEW PRODUCT (1 DATA POINT) ====================
    if len(filtered) < 2:
        curr_p = filtered[-1][1] if filtered else 0
        mrp_val = max(mrp, curr_p)
        final_val = final_payable if final_payable > 0 else curr_p
        disc_pct = int(round(((mrp_val - curr_p) / mrp_val) * 100)) if mrp_val > 0 else 0
        started_str = (filtered[0][0] if filtered else now).strftime("%d %b %Y, %H:%M UTC")

        fig, ax = plt.subplots(figsize=(9, 4.8), dpi=140)
        fig.patch.set_facecolor("#0f172a")
        ax.set_facecolor("#111827")

        labels = ["Original MRP", "Live Ajio Price", "Final Checkout Bill"]
        values = [mrp_val, curr_p, final_val]
        colors = ["#64748b", "#f59e0b", "#10b981"]

        bars = ax.bar(labels, values, color=colors, width=0.48, edgecolor="#1e293b", linewidth=1.2)
        for bar, val in zip(bars, values):
            ax.text(
                bar.get_x() + bar.get_width() / 2,
                val + max(values) * 0.03,
                f"₹{val:,}",
                ha="center",
                va="bottom",
                color="#f8fafc",
                fontsize=11.5,
                fontweight="bold",
            )

        ax.set_ylim(0, max(values) * 1.25 if max(values) > 0 else 1000)
        ax.set_title(f"{short_title}  ({disc_pct}% OFF)", color="#f8fafc", fontsize=11.5, fontweight="bold", pad=14)
        ax.set_ylabel("Price (INR ₹)", color="#cbd5e1", fontsize=9.5)
        ax.tick_params(colors="#e2e8f0", labelsize=9.5)
        ax.grid(axis="y", color="#334155", alpha=0.35, linestyle="--", linewidth=0.6)
        for spine in ("top", "right"):
            ax.spines[spine].set_visible(False)
        for spine in ("bottom", "left"):
            ax.spines[spine].set_color("#334155")

        fig.text(
            0.5,
            0.02,
            f"Tracking started: {started_str}  •  Auto-checks build your {range_label} High/Low price graph over time!",
            ha="center",
            color="#94a3b8",
            fontsize=8.3,
        )

        buf = io.BytesIO()
        plt.tight_layout(rect=[0, 0.05, 1, 1])
        fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
        plt.close(fig)
        buf.seek(0)
        return buf.getvalue()

    # ==================== CASE 2: MULTI-POINT PRICE HISTORY GRAPH ====================
    dates = [x[0] for x in filtered]
    prices = [x[1] for x in filtered]

    low_idx = prices.index(min(prices))
    high_idx = prices.index(max(prices))
    low_p, low_dt = prices[low_idx], dates[low_idx]
    high_p, high_dt = prices[high_idx], dates[high_idx]
    avg_p = int(round(sum(prices) / len(prices)))
    curr_p = prices[-1]

    fig, ax = plt.subplots(figsize=(9, 4.8), dpi=140)
    fig.patch.set_facecolor("#0f172a")
    ax.set_facecolor("#111827")

    ax.plot(dates, prices, color="#f59e0b", linewidth=2.5, marker="o", markersize=4.5 if len(dates) <= 25 else 2, label=f"Ajio Price (Now: ₹{curr_p:,})")
    ax.fill_between(dates, prices, min(prices) * 0.92, color="#f59e0b", alpha=0.14)

    ax.axhline(avg_p, color="#38bdf8", linestyle="--", linewidth=1.4, label=f"Average: ₹{avg_p:,}")
    ax.axhline(low_p, color="#34d399", linestyle=":", linewidth=1.5, label=f"Lowest: ₹{low_p:,}")

    # Annotate Highest & Lowest with exact dates!
    ax.scatter([high_dt], [high_p], color="#f43f5e", s=55, zorder=5)
    ax.annotate(
        f"▲ High ₹{high_p:,}\n({high_dt.strftime('%d %b')})",
        xy=(high_dt, high_p),
        xytext=(0, 12),
        textcoords="offset points",
        ha="center",
        color="#fda4af",
        fontsize=8,
        fontweight="bold",
    )

    ax.scatter([low_dt], [low_p], color="#10b981", s=55, zorder=5)
    ax.annotate(
        f"▼ Low ₹{low_p:,}\n({low_dt.strftime('%d %b')})",
        xy=(low_dt, low_p),
        xytext=(0, -22),
        textcoords="offset points",
        ha="center",
        color="#6ee7b7",
        fontsize=8,
        fontweight="bold",
    )

    pad = max(50, int((high_p - low_p) * 0.25))
    ax.set_ylim(max(0, low_p - pad), high_p + pad)
    ax.set_title(f"{short_title} ({range_label})", color="#f8fafc", fontsize=11.5, fontweight="bold", pad=12)
    ax.set_ylabel("Price (INR ₹)", color="#cbd5e1", fontsize=9.5)
    ax.tick_params(colors="#94a3b8", labelsize=8.5)
    ax.grid(color="#334155", alpha=0.35, linestyle="--", linewidth=0.6)

    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)
    for spine in ("bottom", "left"):
        ax.spines[spine].set_color("#334155")

    span_hours = (dates[-1] - dates[0]).total_seconds() / 3600.0
    if span_hours < 48:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b %H:%M"))
    elif days >= 365:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b %y"))
    else:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b"))
    fig.autofmt_xdate(rotation=25)

    legend = ax.legend(loc="upper right", facecolor="#0f172a", edgecolor="#334155", fontsize=8.5)
    for text in legend.get_texts():
        text.set_color("#e2e8f0")

    buf = io.BytesIO()
    plt.tight_layout()
    fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
    plt.close(fig)
    buf.seek(0)
    return buf.getvalue()
