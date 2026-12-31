"""Operator alerts: the one place that knows what an alert looks like.

Every alert is built and sent from here, so they all share the same window
line, length limit and plain-text rule. Adding an alert kind means adding one
function that takes an ``AlertContext``. Sending is best-effort: nothing here
raises, so an alert that can't be delivered never breaks a run or hides the
error it reports.
"""
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pytz import timezone

from telegram_sender import BotSender

LOCAL_TZ = timezone('Asia/Jerusalem')

_ALERT_ERROR_MAXLEN = 400
_UNKNOWN_WINDOW = "unknown window"


def format_window(start_date: datetime | None, end_date: datetime | None) -> str:
    """Human-readable local-time description of the window being processed."""
    if end_date is None:
        return _UNKNOWN_WINDOW
    end_str = end_date.astimezone(LOCAL_TZ).strftime('%Y-%m-%d %H:%M')
    if start_date is None:
        return f"up to {end_str} Israel"
    start_str = start_date.astimezone(LOCAL_TZ).strftime('%Y-%m-%d %H:%M')
    return f"{start_str} -> {end_str} Israel"


def format_failure_alert(error: BaseException | str, window: str, stage: str = "") -> str:
    """Short, phone-skimmable alert for a run that produced no digest."""
    if isinstance(error, BaseException):
        detail = f"{type(error).__name__}: {error}"
    else:
        detail = str(error)
    if len(detail) > _ALERT_ERROR_MAXLEN:
        detail = detail[:_ALERT_ERROR_MAXLEN] + "…"
    lines = ["🚨 Digest run FAILED — nothing was published.", f"Window: {window}"]
    if stage:
        lines.append(f"Stage: {stage}")
    lines.append(f"Error: {detail}")
    return "\n".join(lines)


def format_health_alert(
    issues: list[str],
    coverage: dict[str, Any],
    window: str,
    page_url: str | None = None,
) -> str:
    """Short, phone-skimmable alert for a digest that published but looks wrong."""
    total = coverage.get("total", 0)
    covered = coverage.get("covered", 0)
    pct = (100.0 * covered / total) if total else 0.0
    lines = [
        "⚠️ Digest published but looks wrong.",
        f"Window: {window}",
        f"Coverage: {covered}/{total} ({pct:.0f}%)",
    ]
    lines += [f"• {issue}" for issue in issues]
    if page_url:
        lines.append(f"Page: {page_url}")
    return "\n".join(lines)


@dataclass
class AlertContext:
    """Config and run state the alert functions need. Off entirely when ``chat_id`` is falsy.

    Set ``window`` as soon as the run's window is known; until then alerts say
    "unknown window". ``sender`` is the run's Telegram sender, None only when
    there is no BOT_TOKEN (dry runs). Each ``alert_*`` function returns True if
    the alert was sent.
    """
    chat_id: str | None
    window: str = _UNKNOWN_WINDOW
    sender: BotSender | None = None


async def alert_failed(ctx: AlertContext, error: BaseException | str, stage: str = "") -> bool:
    return await send_alert(ctx, format_failure_alert(error, ctx.window, stage))


async def alert_unhealthy(
    ctx: AlertContext, issues: list[str], coverage: dict[str, Any], page_url: str | None = None,
) -> bool:
    return await send_alert(ctx, format_health_alert(issues, coverage, ctx.window, page_url))


async def alert_no_messages(ctx: AlertContext) -> bool:
    return await send_alert(
        ctx,
        f"⚠️ No digest published.\nWindow: {ctx.window}\n"
        "No messages were fetched from any channel — quiet window, or a broken fetch.",
    )


async def alert_delivery_failed(ctx: AlertContext, destination: str, error: str) -> bool:
    return await send_alert(ctx, f"⚠️ {destination} delivery failed.\n{error}")


async def send_alert(ctx: AlertContext, text: str) -> bool:
    """Best-effort send of ``text``. Never raises.

    Sent as plain text on purpose: the digest message uses parse_mode='html',
    but alert bodies embed arbitrary exception text that would break HTML
    parsing and silently drop the alert.
    """
    if not ctx.chat_id:
        return False
    if ctx.sender is None:
        logging.error(f"Cannot send operator alert: BOT_TOKEN is not set. Alert text was: {text}")
        return False
    try:
        await ctx.sender.send(ctx.chat_id, text)
        logging.info(f"Operator alert sent to {ctx.chat_id}")
        return True
    except Exception as e:
        logging.error(
            f"Failed to send operator alert ({type(e).__name__}: {e}). "
            f"Alert text was: {text}"
        )
        return False
