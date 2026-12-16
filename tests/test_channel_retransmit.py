"""Tests for modules.channel_retransmit (repeater-echo verification and re-send)."""

from __future__ import annotations

import asyncio
from configparser import ConfigParser
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from modules.channel_retransmit import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_VERIFY_TIMEOUT,
    MAX_VERIFY_TIMEOUT,
    ChannelRetransmitVerifier,
)
from modules.transmission_tracker import TransmissionTracker


def _chan(text, idx=1):
    """A received GRP_TXT that decrypted on channel ``idx`` to ``text``."""
    return {
        "payload_type": 5,
        "payload_hex": "",
        "channel_idx": idx,
        "channel_text": text,
        "channel_message": text,
    }


def _hear_repeat(tracker, command_id, *, text="hello", channel_idx=1, hash_="hash01", prefix="7e"):
    """Record a send under *command_id* and mark it heard relayed by *prefix*."""
    record = tracker.record_transmission(
        text, "general", "channel", command_id=command_id, channel_idx=channel_idx
    )
    tracker.match_packet_hash(hash_, record.timestamp, _chan(text, channel_idx))
    tracker.record_repeat(hash_, repeater_prefix=prefix)
    return record


@pytest.fixture
def verifier_bot(mock_logger):
    """Mock bot carrying a real TransmissionTracker and a mock CommandManager."""
    bot = Mock()
    bot.logger = mock_logger
    bot.meshcore = None
    bot.prefix_hex_chars = 2
    bot.config = ConfigParser()
    bot.config.add_section("Bot")
    bot.config.set("Bot", "bot_name", "TestBot")
    bot.transmission_tracker = TransmissionTracker(bot)
    bot.command_manager = Mock()
    bot.command_manager.send_channel_message = AsyncMock(return_value=True)
    return bot


def _verifier(bot) -> ChannelRetransmitVerifier:
    return ChannelRetransmitVerifier(bot)


class TestSettings:
    """[Bot] channel_verify_timeout / channel_verify_max_retries parsing."""

    def test_defaults(self, verifier_bot):
        v = _verifier(verifier_bot)
        assert v._verify_timeout() == DEFAULT_VERIFY_TIMEOUT == 15.0
        assert v._max_retries() == DEFAULT_MAX_RETRIES == 1

    def test_timeout_is_capped_so_the_tracker_can_still_match(self, verifier_bot):
        verifier_bot.config.set("Bot", "channel_verify_timeout", "120")
        assert _verifier(verifier_bot)._verify_timeout() == MAX_VERIFY_TIMEOUT == 25.0

    def test_zero_or_negative_timeout_disables_verification(self, verifier_bot):
        verifier_bot.config.set("Bot", "channel_verify_timeout", "0")
        assert _verifier(verifier_bot)._verify_timeout() == 0.0
        verifier_bot.config.set("Bot", "channel_verify_timeout", "-5")
        assert _verifier(verifier_bot)._verify_timeout() == 0.0

    def test_invalid_values_fall_back_to_defaults(self, verifier_bot):
        verifier_bot.config.set("Bot", "channel_verify_timeout", "abc")
        verifier_bot.config.set("Bot", "channel_verify_max_retries", "xyz")
        v = _verifier(verifier_bot)
        assert v._verify_timeout() == DEFAULT_VERIFY_TIMEOUT
        assert v._max_retries() == DEFAULT_MAX_RETRIES

    def test_negative_retries_clamp_to_zero(self, verifier_bot):
        verifier_bot.config.set("Bot", "channel_verify_max_retries", "-1")
        assert _verifier(verifier_bot)._max_retries() == 0


class TestSchedule:
    """When schedule() starts a verification task and when it does not."""

    def test_disabled_when_timeout_zero(self, verifier_bot):
        verifier_bot.config.set("Bot", "channel_verify_timeout", "0")
        v = _verifier(verifier_bot)
        assert v.schedule(channel="general", content="hello", command_id="c1", scope=None, timestamp=None) is None

    def test_no_tracker_returns_none(self, verifier_bot):
        verifier_bot.transmission_tracker = None
        assert _verifier(verifier_bot).schedule(
            channel="general", content="hello", command_id="c1", scope=None, timestamp=None
        ) is None

    def test_mock_tracker_is_not_accepted(self, verifier_bot):
        """A bare Mock has every attribute; only a real tracker reports repeats."""
        verifier_bot.transmission_tracker = Mock()
        assert _verifier(verifier_bot).schedule(
            channel="general", content="hello", command_id="c1", scope=None, timestamp=None
        ) is None

    def test_missing_command_id_returns_none(self, verifier_bot):
        assert _verifier(verifier_bot).schedule(
            channel="general", content="hello", command_id=None, scope=None, timestamp=None
        ) is None


class TestVerifyAndResend:
    """The background wait / check / re-send loop."""

    @pytest.mark.asyncio
    async def test_relay_heard_means_no_resend(self, verifier_bot):
        bot = verifier_bot
        v = _verifier(bot)
        _hear_repeat(bot.transmission_tracker, "c1")

        with patch("modules.channel_retransmit.asyncio.sleep", new_callable=AsyncMock):
            task = v.schedule(channel="general", content="hello", command_id="c1", scope=None, timestamp=None)
            await task

        bot.command_manager.send_channel_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_echo_resends_max_retries_with_same_frame(self, verifier_bot):
        bot = verifier_bot
        v = _verifier(bot)
        ts = object()

        with patch("modules.channel_retransmit.asyncio.sleep", new_callable=AsyncMock) as sleep:
            task = v.schedule(
                channel="general", content="hello", command_id="c1", scope="#west", timestamp=ts
            )
            await task

        # One wait per send: 1 initial + 2 re-sends.
        assert sleep.await_count == DEFAULT_MAX_RETRIES + 1
        assert bot.command_manager.send_channel_message.await_count == DEFAULT_MAX_RETRIES

        for call in bot.command_manager.send_channel_message.await_args_list:
            args, kwargs = call
            assert args == ("general", "hello")
            assert kwargs["command_id"] == "c1"
            assert kwargs["timestamp"] is ts  # bit-identical re-send
            assert kwargs["scope"] == "#west"
            assert kwargs["skip_user_rate_limit"] is True
            assert kwargs["rate_limit_key"] is None
            assert kwargs["skip_channel_rate_limit"] is True
            assert kwargs["_skip_retransmit_verify"] is True
            assert kwargs["_is_retransmit"] is True

        # Final give-up is logged, as is the missing relay and the planned re-send.
        warnings = " ".join(str(c) for c in bot.logger.warning.call_args_list)
        assert "no repeater relay heard within" in warnings
        assert "repeats: 0" in warnings
        assert "resending the same frame (1/1)" in warnings
        assert f"no repeater relay heard after {DEFAULT_MAX_RETRIES + 1} send(s)" in warnings

    @pytest.mark.asyncio
    async def test_echo_after_first_resend_stops_the_loop(self, verifier_bot):
        bot = verifier_bot
        v = _verifier(bot)
        tracker = bot.transmission_tracker
        served = {"n": 0}

        async def fake_sleep(_seconds):
            served["n"] += 1
            if served["n"] == 2:
                # The relay of the first re-send is heard during the second wait.
                _hear_repeat(tracker, "c1")

        with patch("modules.channel_retransmit.asyncio.sleep", side_effect=fake_sleep):
            task = v.schedule(channel="general", content="hello", command_id="c1", scope=None, timestamp=None)
            await task

        assert served["n"] == 2
        assert bot.command_manager.send_channel_message.await_count == 1

    @pytest.mark.asyncio
    async def test_failed_resend_stops_the_loop(self, verifier_bot):
        bot = verifier_bot
        bot.command_manager.send_channel_message = AsyncMock(return_value=False)
        v = _verifier(bot)

        with patch("modules.channel_retransmit.asyncio.sleep", new_callable=AsyncMock) as sleep:
            task = v.schedule(channel="general", content="hello", command_id="c1", scope=None, timestamp=None)
            await task

        assert sleep.await_count == 1
        assert bot.command_manager.send_channel_message.await_count == 1

    @pytest.mark.asyncio
    async def test_zero_retries_checks_and_logs_only(self, verifier_bot):
        bot = verifier_bot
        bot.config.set("Bot", "channel_verify_max_retries", "0")
        v = _verifier(bot)

        with patch("modules.channel_retransmit.asyncio.sleep", new_callable=AsyncMock) as sleep:
            task = v.schedule(channel="general", content="hello", command_id="c1", scope=None, timestamp=None)
            await task

        assert sleep.await_count == 1
        bot.command_manager.send_channel_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cancel_pending_cancels_in_flight_waits(self, verifier_bot):
        bot = verifier_bot
        v = _verifier(bot)

        task = v.schedule(channel="general", content="hello", command_id="c1", scope=None, timestamp=None)
        assert task is not None
        v.cancel_pending()
        with pytest.raises(asyncio.CancelledError):
            await task
        bot.command_manager.send_channel_message.assert_not_awaited()


# ---------------------------------------------------------------------------
# Integration with CommandManager.send_channel_message
# ---------------------------------------------------------------------------


def _make_manager(bot):
    """CommandManager with mocked PluginLoader, as in test_command_manager.py."""
    with patch("modules.command_manager.PluginLoader") as loader_class:
        loader = Mock()
        loader.load_all_plugins = Mock(return_value={})
        loader_class.return_value = loader
        from modules.command_manager import CommandManager

        manager = CommandManager(bot)
        bot.command_manager = manager
        return manager


@pytest.fixture
def manager_bot(mock_logger):
    """Mock bot able to complete a real CommandManager.send_channel_message."""
    from meshcore import EventType

    bot = Mock()
    bot.logger = mock_logger
    bot.bot_root = Path("/tmp")
    bot._local_root = None
    bot.config = ConfigParser()
    bot.config.add_section("Bot")
    bot.config.set("Bot", "bot_name", "TestBot")
    bot.config.add_section("Channels")
    bot.config.set("Channels", "monitor_channels", "general")
    bot.config.add_section("Keywords")
    bot.meshcore = None
    bot.is_radio_zombie = False
    bot.is_radio_offline = False
    bot.rate_limiter = Mock()
    bot.rate_limiter.can_send = Mock(return_value=True)
    bot.bot_tx_rate_limiter = Mock()
    bot.bot_tx_rate_limiter.wait_for_tx = AsyncMock(return_value=None)
    bot.tx_delay_ms = 0
    bot.connected = True
    bot.prefix_hex_chars = 2
    bot.channel_sent_listeners = []
    bot.transmission_tracker = TransmissionTracker(bot)
    bot.channel_manager = Mock()
    bot.channel_manager.get_channel_number = Mock(return_value=0)
    bot.meshcore = Mock()
    bot.meshcore.commands = Mock()
    bot.meshcore.commands.send_chan_msg = AsyncMock(
        return_value=Mock(type=EventType.OK, payload={})
    )
    bot.meshcore.commands.set_flood_scope = AsyncMock(
        return_value=Mock(type=EventType.OK)
    )
    return bot


class TestCommandManagerIntegration:
    """send_channel_message hands each successful send to the verifier."""

    @pytest.mark.asyncio
    async def test_successful_send_schedules_background_verification(self, manager_bot):
        bot = manager_bot
        manager = _make_manager(bot)
        seen = []

        async def listener(event, metadata=None):
            seen.append(event.payload)

        bot.channel_sent_listeners.append(listener)

        with patch("modules.channel_retransmit.asyncio.sleep", new_callable=AsyncMock):
            assert await manager.send_channel_message("general", "hello") is True
            tasks = list(manager.channel_retransmit._tasks)
            assert len(tasks) == 1
            await asyncio.gather(*tasks)
            for _ in range(3):
                await asyncio.sleep(0)

        # Initial send + 2 re-sends, all with the same frame timestamp.
        calls = bot.meshcore.commands.send_chan_msg.await_args_list
        assert len(calls) == 1 + DEFAULT_MAX_RETRIES
        timestamps = {call.kwargs["timestamp"] for call in calls}
        assert len(timestamps) == 1
        assert all(call.args == (0, "hello") for call in calls)

        # The listener fired for the original send only, not for re-sends.
        assert len(seen) == 1
        assert seen[0] == {"channel_idx": 0, "text": "TestBot: hello"}

    @pytest.mark.asyncio
    async def test_skip_flag_suppresses_verification(self, manager_bot):
        bot = manager_bot
        manager = _make_manager(bot)
        result = await manager.send_channel_message(
            "general", "hello", _skip_retransmit_verify=True
        )
        assert result is True
        assert manager.channel_retransmit._tasks == set()
        assert bot.meshcore.commands.send_chan_msg.await_count == 1

    @pytest.mark.asyncio
    async def test_retransmit_does_not_fire_listeners(self, manager_bot):
        bot = manager_bot
        manager = _make_manager(bot)
        seen = []

        async def listener(event, metadata=None):
            seen.append(event.payload)

        bot.channel_sent_listeners.append(listener)
        assert await manager.send_channel_message(
            "general", "hello", _skip_retransmit_verify=True, _is_retransmit=True
        ) is True
        for _ in range(3):
            await asyncio.sleep(0)
        assert seen == []

    @pytest.mark.asyncio
    async def test_same_second_sends_get_distinct_command_ids(self, manager_bot):
        bot = manager_bot
        manager = _make_manager(bot)
        await manager.send_channel_message("general", "one")
        await manager.send_channel_message("general", "two")
        ids = [
            record.command_id
            for records in bot.transmission_tracker.pending_transmissions.values()
            for record in records
        ]
        assert len(ids) == 2
        assert len(set(ids)) == 2
        manager.channel_retransmit.cancel_pending()
        await asyncio.sleep(0)
