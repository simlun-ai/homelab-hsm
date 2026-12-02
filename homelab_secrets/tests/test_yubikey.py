"""Mocked OTP hardware; no real token or golden key is used."""

import io
import unittest
from collections.abc import Callable
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from threading import Event
from typing import NoReturn
from unittest.mock import MagicMock, Mock, patch

from yubikit.yubiotp import SLOT

from homelab_secrets import yubikey


class TokenTests(unittest.TestCase):
    def setUp(self) -> None:
        self.contexts = ExitStack()
        self.addCleanup(self.contexts.close)
        self.session = Mock()
        self.sleep = self.contexts.enter_context(patch.object(yubikey, "sleep"))
        self.err = self.contexts.enter_context(redirect_stderr(io.StringIO()))
        self.out = self.contexts.enter_context(redirect_stdout(io.StringIO()))

    def test_missing_or_multiple_tokens_rejected(self) -> None:
        for devices in ([], [Mock(), Mock()]):
            with (
                patch.object(yubikey, "list_otp_devices", return_value=devices),
                self.assertRaises(RuntimeError),
            ):
                with yubikey.token():
                    self.fail("Ambiguous device must not be selected")

    def test_token_connection_is_closed_and_firmware_checked(self) -> None:
        device = Mock()
        connection = Mock()
        manager = MagicMock()
        manager.__enter__.return_value = connection
        device.open_connection.return_value = manager
        with (
            patch.object(yubikey, "list_otp_devices", return_value=[device]),
            patch.object(yubikey, "YubiOtpSession", return_value=self.session),
        ):
            self.session.version = (2, 2, 0)
            with yubikey.token() as selected:
                self.assertIs(selected, self.session)
            self.session.version = (2, 1, 9)
            with self.assertRaises(RuntimeError), yubikey.token():
                pass
        self.assertEqual(manager.__exit__.call_count, 2)

    def test_response_uses_slot_two_and_status_only_on_stderr(self) -> None:
        self.session.calculate_hmac_sha1.return_value = b"r" * 20
        with patch.object(yubikey, "Timer") as timer:
            self.assertEqual(yubikey.respond(self.session, b"A" * 44), b"r" * 20)
        self.assertEqual(self.session.calculate_hmac_sha1.call_args.args[0], SLOT.TWO)
        timer.return_value.start.assert_called_once()
        timer.return_value.cancel.assert_called_once()
        timer.return_value.join.assert_called_once()
        self.assertEqual(self.out.getvalue(), "")
        self.assertIn("Touch received. Lift your finger.", self.err.getvalue())
        self.sleep.assert_called_once_with(1)
        self.assertNotIn("r" * 20, self.err.getvalue())

    def test_bad_challenge_never_queries_hardware(self) -> None:
        for challenge in (b"short", b"A" * 64, b"A" * 43, b"A" * 43 + b"\0"):
            with self.subTest(challenge=challenge), self.assertRaises(ValueError):
                yubikey.respond(self.session, challenge)
        self.session.calculate_hmac_sha1.assert_not_called()

    def test_response_size_and_exception_cleanup(self) -> None:
        self.session.calculate_hmac_sha1.return_value = b"short"
        with self.assertRaises(RuntimeError):
            yubikey.respond(self.session, b"A" * 44)
        self.session.calculate_hmac_sha1.side_effect = yubikey.TokenTimeout(
            "dummy private detail"
        )
        with (
            patch.object(yubikey, "Timer") as timer,
            self.assertRaises(yubikey.TokenTimeout),
        ):
            yubikey.respond(self.session, b"A" * 44)
        timer.return_value.cancel.assert_called_once()
        timer.return_value.join.assert_called_once()
        self.assertNotIn("Touch received", self.err.getvalue())
        self.sleep.assert_not_called()

    def test_no_touch_probe_waits_before_request_and_timeout_start(self) -> None:
        operations = Mock()
        operations.attach_mock(self.sleep, "pause")
        operations.attach_mock(self.session.calculate_hmac_sha1, "request")
        self.session.calculate_hmac_sha1.return_value = b"r" * 20
        with patch.object(yubikey, "Timer") as timer:
            operations.attach_mock(timer.return_value.start, "start_timeout")
            with self.assertRaises(RuntimeError):
                yubikey.require_no_response_without_touch(self.session)
        self.sleep.assert_called_once_with(2)
        self.assertEqual(
            [call[0] for call in operations.mock_calls],
            ["pause", "start_timeout", "request"],
        )
        self.assertEqual(self.out.getvalue(), "")
        self.assertIn("Remove your finger", self.err.getvalue())
        self.assertNotIn("r" * 20, self.err.getvalue())

    def test_interrupted_release_wait_never_requests_response(self) -> None:
        self.sleep.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            yubikey.require_no_response_without_touch(self.session)
        self.session.calculate_hmac_sha1.assert_not_called()

    def test_no_touch_probe_rejects_immediate_response(self) -> None:
        self.session.calculate_hmac_sha1.return_value = b"r" * 20
        with self.assertRaises(RuntimeError):
            yubikey.require_no_response_without_touch(self.session)

    def test_runtime_probe_skips_pause_when_touch_is_required(self) -> None:
        def pending(
            slot: SLOT, challenge: bytes, event: Event, keepalive: Callable[[int], None]
        ) -> NoReturn:
            self.assertEqual((slot, challenge), (SLOT.TWO, b"A" * 44))
            keepalive(yubikey.STATUS_UPNEEDED)
            self.assertTrue(event.is_set())
            raise yubikey.TokenTimeout("dummy private detail")

        self.session.calculate_hmac_sha1.side_effect = pending
        yubikey.require_no_response_without_touch(self.session, try_immediately=True)
        self.sleep.assert_not_called()
        self.session.calculate_hmac_sha1.assert_called_once()

    def test_runtime_probe_retries_once_after_an_immediate_response(self) -> None:
        def pending_after_retry(
            slot: SLOT, challenge: bytes, event: Event, keepalive: Callable[[int], None]
        ) -> bytes:
            self.assertEqual((slot, challenge), (SLOT.TWO, b"A" * 44))
            if self.session.calculate_hmac_sha1.call_count == 1:
                self.sleep.assert_not_called()
                return b"r" * 20
            self.sleep.assert_called_once_with(2)
            keepalive(yubikey.STATUS_UPNEEDED)
            self.assertTrue(event.is_set())
            raise yubikey.TokenTimeout("dummy private detail")

        self.session.calculate_hmac_sha1.side_effect = pending_after_retry
        yubikey.require_no_response_without_touch(self.session, try_immediately=True)
        self.assertEqual(self.session.calculate_hmac_sha1.call_count, 2)

    def test_runtime_probe_rejects_an_ungated_retry(self) -> None:
        self.session.calculate_hmac_sha1.return_value = b"r" * 20
        with self.assertRaises(RuntimeError):
            yubikey.require_no_response_without_touch(
                self.session, try_immediately=True
            )
        self.sleep.assert_called_once_with(2)
        self.assertEqual(self.session.calculate_hmac_sha1.call_count, 2)

    def test_no_touch_probe_requires_actual_touch_request(self) -> None:
        self.session.calculate_hmac_sha1.side_effect = yubikey.TokenTimeout(
            "dummy private detail"
        )
        with self.assertRaises(RuntimeError):
            yubikey.require_no_response_without_touch(self.session)

    def test_no_touch_probe_cancels_confirmed_touch_request(self) -> None:
        def pending(
            slot: SLOT, challenge: bytes, event: Event, keepalive: Callable[[int], None]
        ) -> NoReturn:
            self.assertEqual(slot, SLOT.TWO)
            keepalive(yubikey.STATUS_UPNEEDED)
            self.assertTrue(event.is_set())
            raise yubikey.TokenTimeout("dummy private detail")

        self.session.calculate_hmac_sha1.side_effect = pending
        yubikey.require_no_response_without_touch(self.session)
        self.assertNotIn("dummy private detail", self.err.getvalue())
