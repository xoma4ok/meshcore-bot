#!/usr/bin/env python3
"""Wait for a repeater echo of an outbound channel message and resend when none is heard.

``send_channel_message`` succeeds when the companion firmware answers OK to the
frame; that only means the device queued the packet, not that any repeater
decoded it. A collision on the air leaves the sender none the wiser.
``TransmissionTracker`` already records every channel send and counts the
copies the radio later hears relayed by repeaters, so this module turns those
counts into a retry policy:

    [Bot] channel_verify_timeout      seconds to wait for a relay after a send
    [Bot] channel_verify_max_retries  re-sends allowed when none was heard

Verification runs as a background task: a command reply or a webhook response
is not held for the wait. A re-send is bit-identical to the first frame (same
timestamp), so a receiver can drop the duplicate by message identity, as DARC
MoWaS already does for its own retries.
"""

from __future__ import annotations

import asyncio
import configparser
import math
from typing import Any

from .transmission_tracker import TransmissionTracker

# [Bot] channel_verify_timeout default, in seconds.
DEFAULT_VERIFY_TIMEOUT = 15.0

# Upper bound for [Bot] channel_verify_timeout. TransmissionTracker attributes
# a heard repeat to a send only within match_window (30 s), so a longer wait
# would look for an echo that could no longer be matched to our record.
MAX_VERIFY_TIMEOUT = 25.0

# [Bot] channel_verify_max_retries default: re-sends after the first frame.
DEFAULT_MAX_RETRIES = 1


class ChannelRetransmitVerifier:
    """Background wait-for-relay and re-send for outbound channel messages."""

    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self.logger = bot.logger
        self._tasks: set[asyncio.Task[Any]] = set()

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    def _verify_timeout(self) -> float:
        """Seconds to wait for a relay; 0 disables verification altogether."""
        try:
            value = self.bot.config.getfloat(
                "Bot", "channel_verify_timeout", fallback=DEFAULT_VERIFY_TIMEOUT
            )
        except (ValueError, TypeError, configparser.Error):
            return DEFAULT_VERIFY_TIMEOUT
        # NaN fails every comparison, so it would slip past the cap below.
        if math.isnan(value) or value <= 0:
            return 0.0
        return min(value, MAX_VERIFY_TIMEOUT)

    def _max_retries(self) -> int:
        """Re-sends allowed when no relay was heard (0 = verify and log only)."""
        try:
            value = self.bot.config.getint(
                "Bot", "channel_verify_max_retries", fallback=DEFAULT_MAX_RETRIES
            )
        except (ValueError, TypeError, configparser.Error):
            return DEFAULT_MAX_RETRIES
        return max(0, value)

    # ------------------------------------------------------------------
    # Scheduling
    # ------------------------------------------------------------------

    def schedule(
        self,
        *,
        channel: str,
        content: str,
        command_id: str | None,
        scope: str | None,
        timestamp: Any,
    ) -> asyncio.Task[Any] | None:
        """Start background verification for one just-sent channel message.

        Returns the task (for shutdown and tests), or None when verification is
        disabled or there is nothing to verify: no command_id, no tracker that
        can report repeats, or no running event loop.
        """
        timeout = self._verify_timeout()
        if timeout <= 0 or not command_id or not channel:
            return None

        tracker = getattr(self.bot, "transmission_tracker", None)
        if not isinstance(tracker, TransmissionTracker):
            return None

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return None

        task = asyncio.create_task(
            self._verify_and_resend(
                channel=channel,
                content=content,
                command_id=command_id,
                scope=scope,
                timestamp=timestamp,
                timeout=timeout,
                max_retries=self._max_retries(),
                tracker=tracker,
            )
        )
        # Keep a reference so the task is not garbage-collected mid-wait.
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def cancel_pending(self) -> None:
        """Cancel in-flight verifications; called on shutdown."""
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()

    # ------------------------------------------------------------------
    # Verification loop
    # ------------------------------------------------------------------

    async def _verify_and_resend(
        self,
        *,
        channel: str,
        content: str,
        command_id: str,
        scope: str | None,
        timestamp: Any,
        timeout: float,
        max_retries: int,
        tracker: TransmissionTracker,
    ) -> None:
        """Wait *timeout* after each send; resend while no repeater echo is heard.

        Every attempt records its own transmission under the same command_id,
        and a repeat heard for any of them counts: the first echo ends the loop.
        """
        try:
            for attempt in range(max_retries + 1):
                await asyncio.sleep(timeout)
                info = tracker.get_repeat_info(command_id=command_id)
                if isinstance(info, dict) and info.get("repeat_count", 0) > 0:
                    prefixes = ", ".join(info.get("repeater_prefixes") or []) or "unknown path"
                    self.logger.info(
                        f"📡 Channel message to {channel}: repeater relay heard "
                        f"({info['repeat_count']} repeat(s) via {prefixes}); no resend needed"
                    )
                    return
                if attempt == max_retries:
                    break
                self.logger.warning(
                    f"📡 Channel message to {channel}: no repeater relay heard within "
                    f"{timeout:g}s (repeats: 0) — resending the same frame "
                    f"({attempt + 1}/{max_retries})"
                )
                ok = await self.bot.command_manager.send_channel_message(
                    channel,
                    content,
                    command_id=command_id,
                    # Continuation of an already-admitted message: do not charge
                    # the user or the channel cooldown for a re-send.
                    skip_user_rate_limit=True,
                    rate_limit_key=None,
                    skip_channel_rate_limit=True,
                    scope=scope,
                    # Bit-identical frame: same timestamp as the original.
                    timestamp=timestamp,
                    _skip_retransmit_verify=True,
                    _is_retransmit=True,
                )
                if not ok:
                    self.logger.warning(
                        f"Channel message to {channel}: retry {attempt + 1}/{max_retries} "
                        "failed to send; giving up"
                    )
                    return
            self.logger.warning(
                f"❌ Channel message to {channel}: no repeater relay heard after "
                f"{max_retries + 1} send(s) (repeats: 0, {timeout:g}s wait each); "
                "not resending again"
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.logger.warning(f"Channel echo verification for {channel} failed: {e}")
