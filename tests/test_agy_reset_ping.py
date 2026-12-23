"""Zero-dependency unit tests for harnesses/antigravity/agy_reset_ping.py."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "harnesses" / "antigravity"))

import agy_reset_ping as mod  # noqa: E402


def make_args(**overrides: object) -> argparse.Namespace:
    defaults = dict(
        inspect=False,
        list_models=False,
        dry_run=False,
        schedule=True,
        max_interval_hours=12.0,
        sync_buffer_seconds=20.0,
        cooldown_hours=6.0,
        retry_minutes=5.0,
        group="gemini",
        model="gemini-helium-low",
        binary="/fake/antigravity",
        t3_instance="inst1",
        timer_unit="agy-reset-ping.timer",
        service_unit="agy-reset-ping.service",
    )
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def make_caps(**overrides: object) -> mod.CliCapabilities:
    defaults = dict(
        version="1.5.15",
        supports_usage_subcommand=False,
        supports_disable_slash_commands=True,
        supports_print_timeout=True,
        supports_max_turns=False,
        supports_effort=True,
        min_effort="low",
        supported_effort_levels=("low", "medium", "high", "xhigh", "max"),
    )
    defaults.update(overrides)
    return mod.CliCapabilities(**defaults)


def make_usage_payload(
    *,
    remaining: float,
    reset_time: str | None,
    group_name: str = "Gemini Models",
    bucket_id: str = "gemini-weekly",
) -> dict:
    bucket: dict = {
        "id": bucket_id,
        "name": "Weekly Limit Remaining",
        "window": "weekly",
        "remaining_fraction": remaining,
    }
    if reset_time is not None:
        bucket["reset_time"] = reset_time
    return {
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": group_name,
                        "buckets": [bucket],
                    }
                ]
            },
        }
    }


class TestTimestampParsing(unittest.TestCase):
    def test_fractional_second_lengths(self) -> None:
        cases = [
            ("2026-12-22T20:07:58Z", 0),
            ("2026-12-22T20:07:58.5Z", 500000),
            ("2026-12-22T20:07:58.123Z", 123000),
            ("2026-12-22T20:07:58.123456Z", 123456),
            ("2026-12-22T20:07:58.123456789Z", 123456),
            ("2026-12-22T20:07:58.5+00:00", 500000),
            ("2026-12-22T20:07:58.123456789+02:00", 123456),
        ]
        for raw, expected_us in cases:
            with self.subTest(raw=raw):
                dt = mod.parse_iso_utc(raw)
                self.assertIsNotNone(dt)
                assert dt is not None
                self.assertEqual(dt.tzinfo, timezone.utc)
                self.assertEqual(dt.microsecond, expected_us)

    def test_naive_timestamp_treated_as_utc(self) -> None:
        dt = mod.parse_iso_utc("2026-12-22T20:07:58")
        self.assertEqual(dt, datetime(2026, 12, 22, 20, 7, 58, tzinfo=timezone.utc))

    def test_epoch_sentinel_and_invalid_strings(self) -> None:
        for raw in (
            None,
            "",
            "   ",
            "not-a-timestamp",
            "1970-01-01T00:00:00Z",
            "1970-01-01T00:00:00+00:00",
        ):
            with self.subTest(raw=raw):
                self.assertIsNone(mod.parse_iso_utc(raw))


class TestCapabilitiesAndPingFlags(unittest.TestCase):
    def _run_inspect_caps(self, help_text: str, version_text: str = "1.6.0") -> mod.CliCapabilities:
        responses = [
            subprocess.CompletedProcess(["bin", "--version"], 0, version_text, ""),
            subprocess.CompletedProcess(["bin", "--help"], 0, help_text, ""),
        ]
        with mock.patch.object(mod, "run_cli", side_effect=responses):
            return mod.inspect_capabilities(Path("/fake/bin"), {})

    def test_never_picks_none_from_global_help(self) -> None:
        caps = self._run_inspect_caps(
            "  --effort  Reasoning effort (none|minimal|low|medium|high|xhigh)\n"
            "  --disable-slash-commands  Disable slash commands\n"
            "  --max-turns  Max turns\n"
        )
        self.assertTrue(caps.supports_effort)
        self.assertEqual(caps.min_effort, "low")
        self.assertTrue(caps.supports_max_turns)
        self.assertTrue(caps.supports_disable_slash_commands)

    def test_ignores_default_text_in_effort_parens(self) -> None:
        caps = self._run_inspect_caps(
            "\x1b[32m  --effort  Reasoning effort (default: medium)\x1b[0m\n"
        )
        self.assertTrue(caps.supports_effort)
        self.assertEqual(caps.min_effort, "low")
        self.assertEqual(caps.supported_effort_levels, ())

    def test_ignores_non_allowlist_parenthetical_text(self) -> None:
        caps = self._run_inspect_caps("  --effort  Reasoning effort (auto-selected)\n")
        self.assertTrue(caps.supports_effort)
        self.assertEqual(caps.min_effort, "low")
        self.assertEqual(caps.supported_effort_levels, ())

    def test_missing_effort_flag(self) -> None:
        caps = self._run_inspect_caps("  --model  Model slug\n  usage  Show usage\n")
        self.assertFalse(caps.supports_effort)
        self.assertIsNone(caps.min_effort)
        self.assertTrue(caps.supports_usage_subcommand)

    def test_send_minimal_ping_omits_effort_for_suffixed_model(self) -> None:
        caps = make_caps(supports_max_turns=True)
        captured_cmd: list[str] = []

        def fake_run_cli(binary: Path, args: list[str], env: dict[str, str], timeout: int = 60):
            captured_cmd[:] = args
            return subprocess.CompletedProcess(args, 0, '{"response": ".", "usage": {"total_tokens": 5}}', "")

        with mock.patch.object(mod, "run_cli", side_effect=fake_run_cli):
            mod.send_minimal_ping(Path("/fake/bin"), caps, {}, "gemini-4-hydrogen-low")

        self.assertNotIn("--effort", captured_cmd)
        self.assertIn("--disable-slash-commands", captured_cmd)
        self.assertIn("--max-turns", captured_cmd)
        self.assertIn("--print-timeout", captured_cmd)

    def test_send_minimal_ping_includes_effort_low_for_bare_model(self) -> None:
        caps = make_caps(min_effort="low")
        captured_cmd: list[str] = []

        def fake_run_cli(binary: Path, args: list[str], env: dict[str, str], timeout: int = 60):
            captured_cmd[:] = args
            return subprocess.CompletedProcess(args, 0, '{"response": "."}', "")

        with mock.patch.object(mod, "run_cli", side_effect=fake_run_cli):
            mod.send_minimal_ping(Path("/fake/bin"), caps, {}, "gemini-helium")

        idx = captured_cmd.index("--effort")
        self.assertEqual(captured_cmd[idx + 1], "low")


class TestJsonExtraction(unittest.TestCase):
    def test_skips_stray_warning_dict_before_pretty_payload(self) -> None:
        noisy = (
            '\x1b[33mWARN {"debug": "cache miss"}\x1b[0m\n'
            "Loading quota...\n"
            "{\n"
            '  "groups": [\n'
            '    {"name": "Gemini Models", "buckets": []}\n'
            "  ]\n"
            "}\n"
        )
        obj = mod.extract_json_object(noisy)
        self.assertIn("groups", obj)
        self.assertEqual(obj["groups"][0]["name"], "Gemini Models")

    def test_empty_and_malformed_raise(self) -> None:
        with self.assertRaises(RuntimeError):
            mod.extract_json_object("   ")
        with self.assertRaises(RuntimeError):
            mod.extract_json_object("no json anywhere {broken")


class TestGroupAndBucketMatching(unittest.TestCase):
    def test_direct_group_match_beats_alias(self) -> None:
        now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
        payload = {
            "groups": [
                {
                    "name": "GPT Models",
                    "buckets": [
                        {
                            "id": "gpt-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 0.25,
                            "reset_time": "2026-12-25T00:00:00Z",
                        }
                    ],
                },
                {
                    "name": "Claude Models",
                    "buckets": [
                        {
                            "id": "claude-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 0.90,
                            "reset_time": "2026-12-26T00:00:00Z",
                        }
                    ],
                },
            ]
        }
        bucket = mod.match_weekly_bucket(payload, "claude", now)
        self.assertEqual(bucket.bucket_id, "claude-weekly")
        self.assertAlmostEqual(bucket.remaining_fraction, 0.90)

    def test_window_weekly_beats_substring_in_name(self) -> None:
        now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
        payload = {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "id": "gemini-5h",
                            "name": "Five Hour (counts toward weekly)",
                            "window": "5h",
                            "remaining_fraction": 0.5,
                            "reset_time": "2026-12-22T17:00:00Z",
                        },
                        {
                            "id": "gemini-pool",
                            "name": "Primary Pool",
                            "window": "weekly",
                            "remaining_fraction": 0.8,
                            "reset_time": "2026-12-28T00:00:00Z",
                        },
                    ],
                }
            ]
        }
        bucket = mod.match_weekly_bucket(payload, "gemini", now)
        self.assertEqual(bucket.bucket_id, "gemini-pool")
        self.assertAlmostEqual(bucket.remaining_fraction, 0.8)


class TestBinaryDiscovery(unittest.TestCase):
    def test_semver_sorts_numerically_and_hex_falls_back_to_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tools_dir = Path(tmp) / "antigravity-acp" / "linux-x64" / "versions"
            for ver, mtime in (("1.5.9", 2000), ("1.5.22", 1000)):
                p = tools_dir / ver / "antigravity"
                p.parent.mkdir(parents=True)
                p.write_text("#!/bin/sh\n", encoding="utf-8")
                p.chmod(0o755)
                os.utime(p, (mtime, mtime))

            with mock.patch.object(mod, "T3_TOOLS_DIR", Path(tmp) / "antigravity-acp"):
                found = mod.discover_binary(None)
            self.assertEqual(found.parent.name, "1.5.22")

        with tempfile.TemporaryDirectory() as tmp:
            tools_dir = Path(tmp) / "antigravity-acp" / "linux-x64" / "versions"
            older = tools_dir / "9999abcdef0123456789abcdef" / "antigravity"
            newer = tools_dir / "0001abcdef0123456789abcdef" / "antigravity"
            for p, mtime in ((older, 1000), (newer, 2000)):
                p.parent.mkdir(parents=True)
                p.write_text("#!/bin/sh\n", encoding="utf-8")
                p.chmod(0o755)
                os.utime(p, (mtime, mtime))

            with mock.patch.object(mod, "T3_TOOLS_DIR", Path(tmp) / "antigravity-acp"):
                found = mod.discover_binary(None)
            self.assertEqual(found.parent.name, "0001abcdef0123456789abcdef")


class TestStateMachine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cache_dir = Path(self._tmp.name) / "cache"
        self.auth = mod.AuthProfile(
            mode="t3-isolated",
            instance_id="inst1",
            token_path=None,
            isolated_home=None,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_with_mocks(
        self,
        *,
        now: datetime,
        usage_payloads: list[dict],
        args: argparse.Namespace | None = None,
        ping_side_effect: object = None,
    ) -> tuple[int, list[datetime], dict]:
        args = args or make_args()
        scheduled: list[datetime] = []

        def fake_schedule(wakeup_utc: datetime, **_kwargs: object) -> datetime:
            scheduled.append(wakeup_utc)
            return wakeup_utc

        query_returns = [(p, "-p /usage --output-format json") for p in usage_payloads]

        with (
            mock.patch.object(mod, "CACHE_DIR", self.cache_dir),
            mock.patch.object(mod, "discover_binary", return_value=Path("/fake/antigravity")),
            mock.patch.object(mod, "prepare_auth_env", return_value={"NO_COLOR": "1"}),
            mock.patch.object(mod, "inspect_capabilities", return_value=make_caps()),
            mock.patch.object(mod, "query_usage", side_effect=query_returns),
            mock.patch.object(mod, "utc_now", return_value=now),
            mock.patch.object(mod, "schedule_systemd_timer", side_effect=fake_schedule),
            mock.patch.object(mod.time, "sleep", return_value=None),
            mock.patch.object(
                mod,
                "send_minimal_ping",
                side_effect=ping_side_effect
                if ping_side_effect is not None
                else (lambda *_a, **_kw: {"response": ".", "usage": {"total_tokens": 4}}),
            ),
        ):
            rc = mod.run_monitor(args, args.model, self.auth)
            state = mod.load_state(args.group, self.auth.instance_id)
            return rc, scheduled, state

    def test_case1_active_gt_and_le_max_interval(self) -> None:
        now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
        # > 12h remaining -> now + 12h
        rc, sched, state = self._run_with_mocks(
            now=now,
            usage_payloads=[make_usage_payload(remaining=0.5, reset_time="2026-12-23T06:00:00Z")],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(sched[0], now + timedelta(hours=12))
        self.assertEqual(state["last_decision"], "active_capped_by_max_interval")

        # <= 12h remaining -> reset_time + 20s
        rc, sched, state = self._run_with_mocks(
            now=now,
            usage_payloads=[make_usage_payload(remaining=0.5, reset_time="2026-12-22T20:00:00Z")],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            sched[0], datetime(2026, 12, 22, 20, 0, 20, tzinfo=timezone.utc)
        )
        self.assertEqual(state["last_decision"], "active_post_reset_sync_buffer")

    def test_case2_ping_persists_post_bucket_not_stale_pre_ping(self) -> None:
        now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
        pre = make_usage_payload(remaining=1.0, reset_time="1970-01-01T00:00:00Z")
        post = make_usage_payload(remaining=0.995, reset_time="2026-12-29T12:00:15Z")
        rc, sched, state = self._run_with_mocks(now=now, usage_payloads=[pre, post])
        self.assertEqual(rc, 0)
        self.assertEqual(state["last_ping_status"], "completed")
        self.assertEqual(state["consecutive_ping_failures"], 0)
        self.assertAlmostEqual(state["last_remaining_fraction"], 0.995)
        self.assertEqual(state["last_reset_time_utc"], "2026-12-29T12:00:15Z")
        self.assertEqual(sched[0], now + timedelta(hours=12))

    def test_case2_non_timeout_failure_retries_instead_of_6h_lockout(self) -> None:
        now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
        reset_payload = make_usage_payload(remaining=1.0, reset_time="1970-01-01T00:00:00Z")

        # 1st transient failure -> 5m retry, not locked out for 6h
        rc1, sched1, state1 = self._run_with_mocks(
            now=now,
            usage_payloads=[reset_payload],
            ping_side_effect=mod.PingError("DNS failed", kind="failed", returncode=1),
        )
        self.assertEqual(rc1, 1)
        self.assertEqual(state1["last_ping_status"], "failed")
        self.assertEqual(state1["consecutive_ping_failures"], 1)
        self.assertEqual(sched1[0], now + timedelta(minutes=5))

        # 5 minutes later, ping is ALLOWED to retry and succeeds!
        later = now + timedelta(minutes=5)
        post = make_usage_payload(remaining=0.99, reset_time="2026-12-29T12:05:15Z")
        rc2, _sched2, state2 = self._run_with_mocks(
            now=later,
            usage_payloads=[reset_payload, post],
        )
        self.assertEqual(rc2, 0)
        self.assertEqual(state2["last_ping_status"], "completed")
        self.assertEqual(state2["consecutive_ping_failures"], 0)

    def test_case2_timeout_enforces_full_cooldown_and_quota_error_backs_off(self) -> None:
        now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
        reset_payload = make_usage_payload(remaining=1.0, reset_time="1970-01-01T00:00:00Z")

        # Timeout marks status="timeout" -> cooldown active on next run
        rc1, sched1, state1 = self._run_with_mocks(
            now=now,
            usage_payloads=[reset_payload],
            ping_side_effect=mod.PingError("timed out", kind="timeout"),
        )
        self.assertEqual(rc1, 1)
        self.assertEqual(state1["last_ping_status"], "timeout")
        self.assertEqual(sched1[0], now + timedelta(minutes=5))

        # 10m later, ping MUST be blocked by cooldown
        ping_called = False

        def fail_if_called(*_a: object, **_kw: object) -> dict:
            nonlocal ping_called
            ping_called = True
            return {}

        rc2, _sched2, state2 = self._run_with_mocks(
            now=now + timedelta(minutes=10),
            usage_payloads=[reset_payload],
            ping_side_effect=fail_if_called,
        )
        self.assertEqual(rc2, 0)
        self.assertFalse(ping_called)
        self.assertEqual(state2["last_decision"], "cooldown_active_retry")

        # Quota exhausted (rc=3) backs off 30 minutes
        with mock.patch.object(mod, "CACHE_DIR", self.cache_dir):
            mod.save_state("gemini", {}, "inst1")
        rc3, sched3, state3 = self._run_with_mocks(
            now=now,
            usage_payloads=[reset_payload],
            ping_side_effect=mod.PingError("quota exhausted", kind="quota_exhausted", returncode=3),
        )
        self.assertEqual(rc3, 1)
        self.assertEqual(state3["last_ping_status"], "quota_exhausted")
        self.assertEqual(sched3[0], now + timedelta(minutes=30))

    def test_case2_cooldown_expiry_does_not_overshoot(self) -> None:
        base = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
        with mock.patch.object(mod, "CACHE_DIR", self.cache_dir):
            mod.save_state(
                "gemini",
                {
                    "last_ping_started_utc": mod.fmt_utc(base),
                    "last_ping_status": "completed",
                },
                "inst1",
            )
        # 5h59m30s elapsed -> 30s remaining on 6h cooldown (less than 5m retry_minutes)
        now = base + timedelta(hours=5, minutes=59, seconds=30)
        reset_payload = make_usage_payload(remaining=1.0, reset_time="1970-01-01T00:00:00Z")
        rc, sched, state = self._run_with_mocks(now=now, usage_payloads=[reset_payload])
        self.assertEqual(rc, 0)
        self.assertEqual(state["last_decision"], "cooldown_active_retry")
        # Should schedule at rem_cd + 5 = 35s, NOT overshoot to 5 minutes!
        self.assertEqual(sched[0], now + timedelta(seconds=35))

    def test_case3_sync_lag_with_absent_reset_time_retries_60s_then_30m(self) -> None:
        t0 = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
        lag_payload = make_usage_payload(remaining=0.40, reset_time="1970-01-01T00:00:00Z")

        # First sight of sync lag -> 60s retry
        rc1, sched1, state1 = self._run_with_mocks(now=t0, usage_payloads=[lag_payload])
        self.assertEqual(rc1, 0)
        self.assertEqual(state1["last_decision"], "sync_lag_short_retry_60s")
        self.assertEqual(sched1[0], t0 + timedelta(seconds=60))
        self.assertEqual(state1["sync_lag_first_seen_utc"], mod.fmt_utc(t0))

        # 10m later -> still 60s retry
        t1 = t0 + timedelta(minutes=10)
        rc2, sched2, state2 = self._run_with_mocks(now=t1, usage_payloads=[lag_payload])
        self.assertEqual(rc2, 0)
        self.assertEqual(state2["last_decision"], "sync_lag_short_retry_60s")
        self.assertEqual(sched2[0], t1 + timedelta(seconds=60))

        # 16m after first sight -> escalates to 30m backoff
        t2 = t0 + timedelta(minutes=16)
        rc3, sched3, state3 = self._run_with_mocks(now=t2, usage_payloads=[lag_payload])
        self.assertEqual(rc3, 0)
        self.assertEqual(state3["last_decision"], "sync_lag_backoff_30m")
        self.assertEqual(sched3[0], t2 + timedelta(minutes=30))


class TestValidationAndIsolation(unittest.TestCase):
    def test_validate_args_rejects_nan_inf_traversal_and_newlines(self) -> None:
        # Valid baseline passes
        mod.validate_args(make_args())

        for bad in (
            dict(max_interval_hours=float("nan")),
            dict(max_interval_hours=float("inf")),
            dict(sync_buffer_seconds=float("nan")),
            dict(cooldown_hours=float("-inf")),
            dict(retry_minutes=float("nan")),
            dict(timer_unit="../evil.timer"),
            dict(timer_unit="sub/foo.timer"),
            dict(service_unit="foo\nbar.service"),
            dict(group="gemini\nExecStart=/bin/sh"),
            dict(group="   "),
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    mod.validate_args(make_args(**bad))

    def test_atomic_symlink_swap_and_xdg_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            tok = base / "t3" / "antigravity-oauth-token"
            tok.parent.mkdir(parents=True)
            tok.write_text("dummy", encoding="utf-8")
            iso_home = base / "cache" / "cli-home" / "inst1"
            auth = mod.AuthProfile(
                mode="t3-isolated",
                instance_id="inst1",
                token_path=tok,
                isolated_home=iso_home,
            )
            with (
                mock.patch.object(mod, "CACHE_DIR", base / "cache"),
                mock.patch.object(mod, "CLI_HOME_BASE", base / "cache" / "cli-home"),
            ):
                env = mod.prepare_auth_env(auth)

            self.assertEqual(env["NO_COLOR"], "1")
            self.assertEqual(env["HOME"], str(iso_home))
            self.assertEqual(env["XDG_CONFIG_HOME"], str(iso_home / ".config"))
            self.assertEqual(env["XDG_CACHE_HOME"], str(iso_home / ".cache"))
            link = iso_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), tok.resolve())

    def test_empty_cwd_rejects_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = Path(tmp)
            target = rt / "real"
            target.mkdir()
            (rt / "agy-reset-ping-empty").symlink_to(target)
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(rt)}):
                with self.assertRaises(RuntimeError):
                    mod.ensure_empty_cwd()


if __name__ == "__main__":
    unittest.main()
