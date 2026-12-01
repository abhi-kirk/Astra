"""
Telegram notifications.

The daily phone note, the weekly discovery ping, Autotrader alerts, and the
scorecard all go out through send(). A notification failure is logged and
swallowed so it never breaks the run.
"""

import logging

import requests
from telegramify_markdown import markdownify

from src import config

logger = logging.getLogger(__name__)

DASHBOARD_URL = "https://abhi-kirk.github.io/Astra/"
_API_URL = "https://api.telegram.org/bot{token}/sendMessage"


def send(text: str) -> bool:
    """POST a message to Telegram. Returns True on success, False on skip/failure."""
    token, chat_id = config.telegram.bot_token, config.telegram.chat_id
    if not token or not chat_id:
        logger.info("Telegram not configured (TELEGRAM_BOT_TOKEN/CHAT_ID unset) — skipping notification")
        return False
    try:
        resp = requests.post(
            _API_URL.format(token=token),
            json={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "MarkdownV2",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        resp.raise_for_status()
        logger.info("Telegram notification sent")
        return True
    except Exception:
        logger.error("Telegram notification failed — pipeline continues", exc_info=True)
        return False


def send_briefing(markdown: str) -> bool:
    """Send the short daily note (dips, new names, thesis breaks). Empty input stays quiet."""
    text = (markdown or "").strip()
    if not text:
        return False
    return send(markdownify(text))


# Skip reasons worth surfacing (a would-be trade that didn't happen); idempotent
# already-handled skips (2-segment "side:ticker") are routine noise and stay hidden.
_SKIP_LABELS = {
    "unfunded": "budget",
    "not_held": "not held",
    "bad_size": "bad size",
    "bad_qty": "bad size",
    "review_failed": "review failed",
}


def _fmt_placed(o: dict) -> str:
    """One order line with side, ticker, size ($ for buys, shares for sells) and fill state."""
    if o.get("side") == "sell" and o.get("rotation_for"):
        shares = o.get("shares")
        size = f"{shares:g} sh" if shares else ""
        status = o.get("status")
        bits = [b for b in (size, status) if b]
        tail = f" — {' · '.join(bits)}" if bits else ""
        return f"🔴 SOLD {o.get('ticker')} to fund {o['rotation_for']}{tail}"
    side = (o.get("side") or "").upper()
    arrow = "🟢" if o.get("side") == "buy" else "🔴"
    if o.get("side") == "buy":
        size = f"${o['dollars']:,.2f}" if o.get("dollars") else ""
    else:
        shares = o.get("shares")
        size = f"{shares:g} sh" if shares else ""
    status = o.get("status")
    bits = [b for b in (size, status) if b]
    tail = f" — {' · '.join(bits)}" if bits else ""
    return f"{arrow} {side} {o.get('ticker')}{tail}"


def _account_footer(acct: dict, placed: list) -> str | None:
    """Sleeve state line: equity · net P&L% · drawdown · cash reserve% · deployed/budget."""
    if not acct:
        return None
    parts = []
    if acct.get("equity") is not None:
        parts.append(f"${acct['equity']:,.0f} equity")
    if acct.get("net_pnl_pct") is not None:
        parts.append(f"{acct['net_pnl_pct']:+.1f}% P&L")
    dd = acct.get("drawdown_pct")
    if dd is not None and dd < 0:
        parts.append(f"{dd:.1f}% drawdown")
    if acct.get("cash_pct") is not None:
        parts.append(f"{acct['cash_pct']:.0f}% cash")
    deployed = sum(o.get("dollars") or 0 for o in placed if o.get("side") == "buy")
    budget = acct.get("budget")
    if deployed and budget:
        parts.append(f"${deployed:,.0f} deployed of ${budget:,.0f}")
    elif deployed:
        parts.append(f"${deployed:,.0f} deployed")
    return "💰 _Sleeve: " + " · ".join(parts) + "_" if parts else None


def notify_exploration(candidates: list[dict], themes_explored: int, already_tracked: int) -> bool:
    """Alert on the weekly discovery run: the new candidates ASTRA found (ticker, theme,
    conviction, rationale gist) or an explicit "nothing new" note so a quiet run is still
    visible on the phone instead of only a GitHub Action notification.

    Always sends. The daily note carries the one-line reason for the names worth reading;
    this message only says that the search ran.
    """
    n = len(candidates)
    screened = (
        f"Screened {themes_explored} theme{'s' if themes_explored != 1 else ''}; "
        f"{already_tracked} already known."
    )
    if n == 0:
        md = f"**Exploration.** No new names this week. {screened}"
        return send(markdownify(md))
    names = ", ".join((c.get("ticker") or "?") for c in candidates[:8])
    extra = f" and {n - 8} more" if n > 8 else ""
    md = (
        f"**Exploration.** {n} new name{'s' if n != 1 else ''}: {names}{extra}. "
        f"The daily note will mention up to two you don't already hold. {screened}"
    )
    return send(markdownify(md))


def notify_agent(summary: dict) -> bool:
    """Alert on an Autotrader run: real orders placed (with size + fill state), blocks
    (with the guardrail reason), and the resulting sleeve state; halt/abort/pause first.

    Only sends when something noteworthy happened (an order, a block, or a halt/pause)
    so routine no-op runs stay quiet. Dry-run placements are flagged as such.
    """
    placed = summary.get("placed") or []
    blocked = summary.get("blocked") or []
    failed = summary.get("failed") or []
    reasons = summary.get("block_reasons") or {}
    acct = summary.get("account") or {}
    dry = summary.get("dry_run")
    footer = f"[Open dashboard →]({DASHBOARD_URL})"

    if summary.get("aborted") == "account_read_failed":
        md = ("⚠️ **ASTRA Autotrader could not run** — the agentic Robinhood account couldn't be "
              "read. Most likely the OAuth token expired; re-authorize with "
              "`python -m src.agent_broker --bootstrap`. No trades until fixed.")
        return send(markdownify(md))
    if summary.get("aborted"):
        md = f"⚠️ **ASTRA Autotrader could not run** — {summary['aborted']}. No trades this run."
        return send(markdownify(md))
    if summary.get("halted"):
        # A multi-day breach alerts once, on the day it crosses the line.
        if summary.get("halt_new") is False:
            return False
        acct_line = _account_footer(acct, placed)
        md = ("🛑 **ASTRA Autotrader HALTED** — drawdown limit breached, so no orders went out. "
              "Trading resumes once P&L is back inside the limit.")
        if acct_line:
            md += f"\n{acct_line}"
        return send(markdownify(md))
    if "paused" in (summary.get("skipped") or []):
        return False  # paused is an intentional owner action — no alert needed

    # `failed` counts as noteworthy: an order the brain wanted was rejected by Robinhood. Without
    # it, a run where every placement failed had no placed/blocked entries and went out silently.
    # A halt clearing is noteworthy even when today's paper book has nothing to mirror.
    cleared = bool(summary.get("halt_cleared"))
    if not placed and not blocked and not failed and not cleared:
        return False  # nothing to report

    tag = " _(dry-run)_" if dry else ""
    lines = []
    if cleared:
        lines.append("▶️ **ASTRA Autotrader resumed** — P&L is back inside the drawdown limit.")
    lines.append(f"🤖 **ASTRA Autotrader**{tag}")
    lines += [_fmt_placed(o) for o in placed]
    for b in blocked:
        reason = reasons.get(b)
        ticker = b.split(":", 1)[-1]
        lines.append(f"⛔ {ticker} blocked — {reason}" if reason else f"⛔ {ticker} blocked")

    # Robinhood rejected the order (account gate, transient broker error, …). Distinct from a
    # `blocked` guardrail decision: ASTRA wanted this trade and could not get it placed.
    for f in failed:
        side, _, ticker = f.partition(":")
        lines.append(f"❌ {ticker or f} {side} FAILED to place")
    if failed and not placed:
        lines.append("_no orders placed this run — check the workflow log_")

    # Muted line for would-be trades that didn't happen (budget ran out, nothing to sell, …);
    # idempotent already-handled skips are omitted as routine.
    skips = []
    for s in (summary.get("skipped") or []):
        segs = s.split(":")
        if len(segs) >= 3 and segs[2] in _SKIP_LABELS:
            skips.append(f"{segs[1]} ({_SKIP_LABELS[segs[2]]})")
    if skips:
        lines.append(f"_skipped: {', '.join(skips)}_")

    acct_line = _account_footer(acct, placed)
    if acct_line:
        lines.append(acct_line)
    lines.append(footer)
    return send(markdownify("\n".join(lines)))


# ── Self-evaluation (src/scorecard.py) ────────────────────────────────────────
_VERDICT_EMOJI = {
    "SCALE": "📈", "TUNE": "🔧", "REVIEW": "🧠", "STEADY": "➖", "INSUFFICIENT_DATA": "⏳",
}
_VERDICT_HEADLINE = {
    "SCALE": "the record supports more capital",
    "TUNE": "good picks, weak execution",
    "REVIEW": "the picks themselves are lagging",
    "STEADY": "nothing stands out either way",
    "INSUFFICIENT_DATA": "too early to tell",
}
_TRACK_LABEL = {"paper": "Advisor (paper)", "autotrader": "Autotrader (real money)"}


def _pct(value: float | None, scale: float = 1.0, places: int = 1) -> str:
    return "n/a" if value is None else f"{value * scale:+.{places}f}%"


def notify_scorecard(result: dict, previous_verdict: str | None = None) -> bool:
    """Alert when ASTRA's own verdict on its track record CHANGES — never on a repeat.

    A daily "still not enough data" ping would be worthless and would train the alert to be
    ignored, costing exactly the signal this exists to deliver. `scorecard.should_notify` owns
    the decision; this function only formats, so a caller that reaches it has already decided
    the transition is worth sending.

    Every figure is reported with its uncertainty. A verdict here is an argument for moving real
    money, and a bare point estimate at these sample sizes would overstate what is known.
    """
    verdict = result.get("verdict", "")
    track = _TRACK_LABEL.get(result.get("track", ""), result.get("track", "?"))
    emoji = _VERDICT_EMOJI.get(verdict, "•")
    footer = f"[Open dashboard →]({DASHBOARD_URL})"

    lines = [f"{emoji} **ASTRA Scorecard — {track}**"]
    transition = f"{previous_verdict} → {verdict}" if previous_verdict else verdict
    lines.append(f"_{transition} — {_VERDICT_HEADLINE.get(verdict, '')}_")

    if verdict == "INSUFFICIENT_DATA":
        missing = result.get("missing") or []
        if missing:
            lines.append("Still waiting on: " + ", ".join(missing))
        if result.get("eta_days"):
            lines.append(f"At the current rate, about {result['eta_days']} more days.")
    else:
        lines.append(
            f"Execution: {_pct(result.get('exec_cum_excess_adj'), 100)} vs the S&P after "
            f"allowing for uninvested cash "
            f"({int(result.get('nav_days') or 0)} paired days, "
            f"{_pct(result.get('exec_ci_low'), 100)} … {_pct(result.get('exec_ci_high'), 100)})"
        )
        hit = result.get("pick_hit_rate")
        hit_txt = f"{hit * 100:.0f}% beat the S&P" if hit is not None else "hit rate n/a"
        lines.append(
            f"Picks: {hit_txt} over {int(result.get('pick_window_days') or 0)} days "
            f"({int(result.get('distinct_tickers') or 0)} companies, "
            f"avg {_pct(result.get('pick_clustered_excess'))} excess)"
        )

    for reason in (result.get("reasons") or []):
        lines.append(f"• {reason}")

    if verdict == "TUNE":
        for fp in ((result.get("diagnostic") or {}).get("fingerprints") or []):
            lines.append(f"🔍 _{fp.get('name')}_: {fp.get('detail')}")
        # Load-bearing: this module's whole promise is that it observes and never self-tunes.
        lines.append("_No settings were changed. This is a read-only observation._")

    lines.append(footer)
    return send(markdownify("\n".join(lines)))
