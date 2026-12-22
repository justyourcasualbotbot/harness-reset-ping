#!/usr/bin/env python3
"""
Antigravity weekly quota reset monitor and minimal-token reset pinger.

Monitors Antigravity's weekly quota bucket (zero-token usage check) and
dynamically schedules a systemd --user timer to wake up right after reset
so the next weekly timer begins immediately while burning minimal tokens.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


CACHE_DIR = Path.home() / ".cache" / "agy-reset-ping"
EMPTY_CWD = CACHE_DIR / "empty-cwd"
CLI_HOME_BASE = CACHE_DIR / "cli-home"
SYSTEMD_USER_DIR = Path.home() / ".config" / "systemd" / "user"
T3_TOOLS_DIR = Path.home() / ".t3" / "tools" / "antigravity-acp"
T3_USERDATA_DIR = Path.home() / ".t3" / "userdata" / "providers" / "antigravity"

DEFAULT_PING_PROMPT = "Reply with only: ."
DEFAULT_MODELS_BY_GROUP = {
    "gemini": "gemini-4-hydrogen-low",
    "claude": "claude-sonnet-5-5-low",
    "3p": "claude-sonnet-5-5-low",
}
POST_PING_SLEEP_SECONDS = 15
SYNC_LAG_SHORT_RETRY_SECONDS = 60
SYNC_LAG_BACKOFF_SECONDS = 30 * 60
SYNC_LAG_ESCALATION_THRESHOLD_SECONDS = 15 * 60
MIN_TIMER_LEAD_SECONDS = 10


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def fmt_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fmt_systemd_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def log(level: str, message: str) -> None:
    ts = utc_now().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    stream = sys.stderr if level in ("WARN", "ERROR") else sys.stdout
    print(f"{ts} [{level}] {message}", file=stream, flush=True)


def sanitize_slug(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", value.strip().lower()).strip("-")
    return slug or "default"


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    # Antigravity returns 1970-01-01T00:00:00Z when a weekly bucket timer has not started.
    if dt.timestamp() <= 86400:
        return None
    return dt


@dataclass
class CliCapabilities:
    version: str
    supports_usage_subcommand: bool
    supports_disable_slash_commands: bool
    supports_print_timeout: bool
    min_effort: str


@dataclass
class AuthProfile:
    mode: str  # "t3-isolated" or "default"
    instance_id: str | None
    token_path: Path | None
    isolated_home: Path | None


@dataclass
class QuotaBucket:
    group_name: str
    bucket_id: str
    bucket_name: str
    window: str
    remaining_fraction: float
    reset_time: datetime | None
    raw_reset_time: str | None
    description: str


def is_executable_file(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def arch_candidates() -> list[str]:
    machine = platform.machine().lower()
    mapping = {
        "x86_64": "linux-x64",
        "amd64": "linux-x64",
        "aarch64": "linux-arm64",
        "arm64": "linux-arm64",
    }
    preferred = mapping.get(machine)
    out: list[str] = []
    if preferred:
        out.append(preferred)
    if T3_TOOLS_DIR.is_dir():
        for entry in sorted(T3_TOOLS_DIR.iterdir()):
            if entry.is_dir() and entry.name not in out:
                out.append(entry.name)
    return out


def discover_binary(explicit_binary: str | None) -> Path:
    if explicit_binary:
        path = Path(explicit_binary).expanduser()
        if not is_executable_file(path):
            raise RuntimeError(f"Configured --binary is not executable: {path}")
        return path

    # 1. T3 Code managed Antigravity binary (prefer active.json release, then newest version)
    for arch in arch_candidates():
        arch_dir = T3_TOOLS_DIR / arch
        if not arch_dir.is_dir():
            continue

        active_json = arch_dir / "active.json"
        if active_json.is_file():
            try:
                active_data = json.loads(active_json.read_text(encoding="utf-8"))
                release_id = active_data.get("releaseId")
                if isinstance(release_id, str) and release_id:
                    candidate = arch_dir / "versions" / release_id / "antigravity"
                    if is_executable_file(candidate):
                        return candidate
            except (OSError, json.JSONDecodeError):
                pass

        versions_dir = arch_dir / "versions"
        if versions_dir.is_dir():
            version_bins = [
                p for p in versions_dir.glob("*/antigravity") if is_executable_file(p)
            ]
            if version_bins:
                version_bins.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                return version_bins[0]

        direct = arch_dir / "antigravity"
        if is_executable_file(direct):
            return direct

    # 2. Fallbacks: agy on PATH, ~/.local/bin/agy, antigravity on PATH
    for name in ("agy", "antigravity"):
        found = shutil.which(name)
        if found:
            path = Path(found)
            if is_executable_file(path):
                return path

    local_agy = Path.home() / ".local" / "bin" / "agy"
    if is_executable_file(local_agy):
        return local_agy

    raise RuntimeError(
        "Could not locate Antigravity CLI binary under ~/.t3/tools/antigravity-acp/, "
        "PATH (agy/antigravity), or ~/.local/bin/agy."
    )


def find_token_in_instance_dir(inst_dir: Path) -> Path | None:
    for rel in (
        Path("antigravity-acp") / "antigravity-oauth-token",
        Path("antigravity-cli") / "antigravity-oauth-token",
        Path("antigravity-oauth-token"),
    ):
        candidate = inst_dir / rel
        if candidate.is_file():
            return candidate
    return None


def discover_auth_profile(t3_instance: str | None) -> AuthProfile:
    if t3_instance is not None and t3_instance.strip().lower() == "none":
        return AuthProfile(mode="default", instance_id=None, token_path=None, isolated_home=None)

    token_path: Path | None = None
    instance_id: str | None = None

    if t3_instance:
        raw = Path(t3_instance).expanduser()
        if raw.is_file():
            token_path = raw
            instance_id = sanitize_slug(raw.parent.parent.name or raw.parent.name)
        elif raw.is_dir():
            token_path = find_token_in_instance_dir(raw)
            instance_id = sanitize_slug(raw.name)
        else:
            inst_dir = T3_USERDATA_DIR / t3_instance
            if inst_dir.is_dir():
                token_path = find_token_in_instance_dir(inst_dir)
                instance_id = sanitize_slug(inst_dir.name)
        if token_path is None:
            raise RuntimeError(
                f"Could not find antigravity-oauth-token for --t3-instance={t3_instance!r}"
            )
    elif T3_USERDATA_DIR.is_dir():
        candidates: list[tuple[float, str, Path]] = []
        for entry in T3_USERDATA_DIR.iterdir():
            if not entry.is_dir():
                continue
            found = find_token_in_instance_dir(entry)
            if found is not None:
                try:
                    mtime = found.stat().st_mtime
                except OSError:
                    mtime = 0.0
                candidates.append((mtime, entry.name, found))
        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            _, instance_id, token_path = candidates[0]

    if token_path is None or instance_id is None:
        return AuthProfile(mode="default", instance_id=None, token_path=None, isolated_home=None)

    isolated_home = CLI_HOME_BASE / sanitize_slug(instance_id)
    return AuthProfile(
        mode="t3-isolated",
        instance_id=instance_id,
        token_path=token_path,
        isolated_home=isolated_home,
    )


def prepare_auth_env(auth: AuthProfile) -> dict[str, str]:
    env = os.environ.copy()
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"

    if auth.mode == "t3-isolated" and auth.isolated_home and auth.token_path:
        cli_dir = auth.isolated_home / ".gemini" / "antigravity-cli"
        cli_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(auth.isolated_home, 0o700)

        link_path = cli_dir / "antigravity-oauth-token"
        needs_link = False
        if link_path.is_symlink():
            try:
                if link_path.resolve() != auth.token_path.resolve():
                    needs_link = True
            except OSError:
                needs_link = True
        elif link_path.exists():
            # If a previous CLI refresh replaced the symlink with a regular file,
            # re-link whenever T3's live token is newer (or equal).
            try:
                if auth.token_path.stat().st_mtime >= link_path.stat().st_mtime:
                    needs_link = True
            except OSError:
                needs_link = True
        else:
            needs_link = True

        if needs_link:
            if link_path.exists() or link_path.is_symlink():
                link_path.unlink()
            link_path.symlink_to(auth.token_path)

        env["HOME"] = str(auth.isolated_home)
        env["GEMINI_HOME"] = str(auth.isolated_home / ".gemini")
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
        env["AGY_ACP_FORCE_FILE_STORAGE"] = "1"

    return env


def ensure_empty_cwd() -> Path:
    EMPTY_CWD.mkdir(parents=True, exist_ok=True)
    return EMPTY_CWD


def run_cli(
    binary: Path,
    args: list[str],
    env: dict[str, str],
    timeout: int = 60,
) -> subprocess.CompletedProcess[str]:
    cwd = ensure_empty_cwd()
    return subprocess.run(
        [str(binary), *args],
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        check=False,
    )


def inspect_capabilities(binary: Path, env: dict[str, str]) -> CliCapabilities:
    ver_res = run_cli(binary, ["--version"], env, timeout=20)
    version = (ver_res.stdout or ver_res.stderr or "unknown").strip().splitlines()
    version_str = version[0].strip() if version else "unknown"

    help_res = run_cli(binary, ["--help"], env, timeout=20)
    help_text = (help_res.stdout or "") + "\n" + (help_res.stderr or "")

    supports_usage = bool(re.search(r"^\s+usage\s+", help_text, re.MULTILINE))
    supports_disable_slash = "--disable-slash-commands" in help_text
    supports_print_timeout = "--print-timeout" in help_text

    min_effort = "low"
    effort_match = re.search(r"--effort[^\n]*\(([^)]+)\)", help_text)
    if effort_match:
        levels = [item.strip().lower() for item in effort_match.group(1).split("|")]
        if "none" in levels:
            min_effort = "none"
        elif "low" in levels:
            min_effort = "low"
        elif levels:
            min_effort = levels[0]

    return CliCapabilities(
        version=version_str,
        supports_usage_subcommand=supports_usage,
        supports_disable_slash_commands=supports_disable_slash,
        supports_print_timeout=supports_print_timeout,
        min_effort=min_effort,
    )


def extract_json_object(text: str) -> dict[str, Any]:
    stripped = text.strip()
    if not stripped:
        raise RuntimeError("Empty output when JSON was expected")

    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # Fallback: scan lines in reverse or locate the last JSON object in output
    # (in case spinner/progress text preceded the JSON payload).
    for line in reversed(stripped.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue

    decoder = json.JSONDecoder()
    for idx in range(len(stripped)):
        if stripped[idx] == "{":
            try:
                obj, _ = decoder.raw_decode(stripped[idx:])
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                continue

    raise RuntimeError(f"Could not parse JSON from CLI output: {stripped[:400]!r}")


def query_usage(
    binary: Path,
    caps: CliCapabilities,
    env: dict[str, str],
) -> tuple[dict[str, Any], str]:
    commands: list[tuple[str, list[str]]] = []
    if caps.supports_usage_subcommand:
        commands.append(("usage --json", ["usage", "--json"]))
    commands.append(("-p /usage --output-format json", ["-p", "/usage", "--output-format", "json"]))

    last_err: Exception | None = None
    for label, cmd_args in commands:
        try:
            res = run_cli(binary, cmd_args, env, timeout=60)
        except subprocess.TimeoutExpired as exc:
            last_err = RuntimeError(f"Timed out running {label}: {exc}")
            continue

        if res.returncode != 0:
            err_preview = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()[:400]
            last_err = RuntimeError(
                f"Command {label!r} failed (rc={res.returncode}): {err_preview}"
            )
            continue

        try:
            payload = extract_json_object(res.stdout)
        except RuntimeError as exc:
            last_err = exc
            continue

        # Validate that the payload actually contains quota groups
        groups = extract_groups(payload)
        if groups is not None:
            return payload, label
        last_err = RuntimeError(
            f"Command {label!r} returned JSON without quota groups: {list(payload.keys())}"
        )

    assert last_err is not None
    raise last_err


def extract_groups(payload: dict[str, Any]) -> list[dict[str, Any]] | None:
    if isinstance(payload.get("groups"), list):
        return payload["groups"]
    cmd = payload.get("command")
    if isinstance(cmd, dict):
        data = cmd.get("data")
        if isinstance(data, dict) and isinstance(data.get("groups"), list):
            return data["groups"]
    data = payload.get("data")
    if isinstance(data, dict) and isinstance(data.get("groups"), list):
        return data["groups"]
    return None


def match_weekly_bucket(
    payload: dict[str, Any],
    target_group: str,
    now: datetime,
) -> QuotaBucket:
    groups = extract_groups(payload)
    if not groups:
        raise RuntimeError("No quota groups found in usage JSON")

    needle = target_group.strip().lower()
    alias_tokens = {
        "gemini": ("gemini",),
        "claude": ("claude", "3p", "gpt"),
        "3p": ("3p", "claude", "gpt"),
        "gpt": ("gpt", "3p", "claude"),
    }.get(needle, (needle,))

    matched_group: dict[str, Any] | None = None
    for grp in groups:
        gname = str(grp.get("name", "")).lower()
        buckets = grp.get("buckets") or []
        bucket_ids = [str(b.get("id", "")).lower() for b in buckets if isinstance(b, dict)]
        if any(tok in gname for tok in alias_tokens) or any(
            any(tok in bid for tok in alias_tokens) for bid in bucket_ids
        ):
            matched_group = grp
            break

    if matched_group is None:
        available = [str(g.get("name", "<unnamed>")) for g in groups]
        raise RuntimeError(
            f"Quota group {target_group!r} not found. Available groups: {available}"
        )

    buckets = matched_group.get("buckets") or []
    weekly: dict[str, Any] | None = None
    for b in buckets:
        if not isinstance(b, dict):
            continue
        window = str(b.get("window", "")).lower()
        bid = str(b.get("id", "")).lower()
        bname = str(b.get("name", "")).lower()
        if window == "weekly" or "weekly" in bid or "weekly" in bname:
            weekly = b
            break

    if weekly is None:
        raise RuntimeError(
            f"No weekly bucket found in group {matched_group.get('name')!r}"
        )

    raw_frac = weekly.get("remaining_fraction")
    if raw_frac is None:
        raise RuntimeError(f"Weekly bucket missing remaining_fraction: {weekly}")
    remaining_fraction = float(raw_frac)

    raw_reset = weekly.get("reset_time")
    reset_dt = parse_iso_utc(raw_reset if isinstance(raw_reset, str) else None)
    if reset_dt is None:
        reset_in_secs = weekly.get("reset_in_seconds")
        if isinstance(reset_in_secs, (int, float)) and reset_in_secs > 0:
            reset_dt = now + timedelta(seconds=float(reset_in_secs))

    return QuotaBucket(
        group_name=str(matched_group.get("name", target_group)),
        bucket_id=str(weekly.get("id", "")),
        bucket_name=str(weekly.get("name", "Weekly Limit Remaining")),
        window=str(weekly.get("window", "weekly")),
        remaining_fraction=remaining_fraction,
        reset_time=reset_dt,
        raw_reset_time=raw_reset if isinstance(raw_reset, str) else None,
        description=str(weekly.get("description", "")),
    )


def default_model_for_group(group: str) -> str:
    return DEFAULT_MODELS_BY_GROUP.get(group.strip().lower(), "gemini-4-hydrogen-low")


def list_models(binary: Path, env: dict[str, str]) -> str:
    res = run_cli(binary, ["models"], env, timeout=60)
    if res.returncode != 0:
        err = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()
        raise RuntimeError(f"'models' failed (rc={res.returncode}): {err}")
    # Strip carriage-return spinner frames from output
    lines: list[str] = []
    for raw_line in res.stdout.splitlines():
        cleaned = raw_line.split("\r")[-1].strip()
        if cleaned and not cleaned.endswith("Fetching available models..."):
            lines.append(cleaned)
    return "\n".join(lines)


def send_minimal_ping(
    binary: Path,
    caps: CliCapabilities,
    env: dict[str, str],
    model: str,
) -> dict[str, Any]:
    cmd = [
        "-p",
        DEFAULT_PING_PROMPT,
        "--model",
        model,
        "--effort",
        caps.min_effort,
        "--output-format",
        "json",
    ]
    if caps.supports_disable_slash_commands:
        cmd.append("--disable-slash-commands")
    if caps.supports_print_timeout:
        cmd.extend(["--print-timeout", "120s"])

    log("INFO", f"Sending minimal ping: model={model} effort={caps.min_effort} cwd={EMPTY_CWD}")
    res = run_cli(binary, cmd, env, timeout=150)
    if res.returncode != 0:
        err = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()[:500]
        raise RuntimeError(f"Minimal ping failed (rc={res.returncode}): {err}")

    try:
        data = extract_json_object(res.stdout)
    except RuntimeError:
        data = {"raw_stdout": res.stdout.strip()[:300]}

    usage = data.get("usage") if isinstance(data, dict) else None
    log("INFO", f"Minimal ping completed. response={str(data.get('response', '')).strip()!r} usage={usage}")
    return data


def state_file_path(group: str) -> Path:
    return CACHE_DIR / f"state-{sanitize_slug(group)}.json"


def lock_file_path(group: str) -> Path:
    return CACHE_DIR / f"lock-{sanitize_slug(group)}.lock"


def load_state(group: str) -> dict[str, Any]:
    path = state_file_path(group)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(group: str, state: dict[str, Any]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = state_file_path(group)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(CACHE_DIR))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class ProcessLock:
    """Kernel-managed flock lockfile (automatically released if process dies)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.fd: int | None = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        self.fd = fd
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"pid={os.getpid()} acquired_utc={fmt_utc(utc_now())}\n".encode("utf-8"))
        return True

    def release(self) -> None:
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None


def compute_active_wakeup(
    now: datetime,
    reset_time: datetime,
    max_interval_hours: float,
    sync_buffer_seconds: float,
) -> tuple[datetime, str]:
    max_interval = timedelta(hours=max_interval_hours)
    time_remaining = (reset_time - now).total_seconds()
    if time_remaining > max_interval.total_seconds():
        return now + max_interval, "active_capped_by_max_interval"
    return reset_time + timedelta(seconds=sync_buffer_seconds), "active_post_reset_sync_buffer"


def schedule_systemd_timer(
    wakeup_utc: datetime,
    timer_unit: str,
    service_unit: str,
    group: str,
    dry_run: bool,
) -> datetime:
    now = utc_now()
    min_allowed = now + timedelta(seconds=MIN_TIMER_LEAD_SECONDS)
    effective_wakeup = wakeup_utc if wakeup_utc >= min_allowed else min_allowed
    # Round up to next whole second so OnCalendar never lands in the past
    if effective_wakeup.microsecond > 0:
        effective_wakeup = (effective_wakeup + timedelta(seconds=1)).replace(microsecond=0)

    cal_expr = fmt_systemd_utc(effective_wakeup)
    timer_path = SYSTEMD_USER_DIR / timer_unit

    unit_content = (
        "[Unit]\n"
        f"Description=Dynamic wakeup timer for Antigravity weekly quota reset ({group})\n"
        "\n"
        "[Timer]\n"
        f"OnCalendar={cal_expr}\n"
        "AccuracySec=1s\n"
        "Persistent=true\n"
        f"Unit={service_unit}\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )

    if dry_run:
        log("INFO", f"[DRY-RUN] Would write {timer_path} with OnCalendar={cal_expr} (Unit={service_unit})")
        return effective_wakeup

    SYSTEMD_USER_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{timer_unit}.", dir=str(SYSTEMD_USER_DIR))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(unit_content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, timer_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    for cmd in (
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "restart", timer_unit],
    ):
        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            check=False,
        )
        if res.returncode != 0:
            err = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()
            raise RuntimeError(f"Command {' '.join(cmd)!r} failed (rc={res.returncode}): {err}")

    log("INFO", f"Armed {timer_unit} -> OnCalendar={cal_expr} (Unit={service_unit})")
    return effective_wakeup


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Monitor Antigravity weekly quota reset and trigger a minimal-token reset ping.",
    )
    p.add_argument("--inspect", action="store_true", help="Inspect detected binary, auth, and live weekly quota (zero tokens) and exit.")
    p.add_argument("--list-models", action="store_true", help="List available Antigravity models (zero tokens) and exit.")
    p.add_argument("--dry-run", action="store_true", help="Check live quota and compute next action/wakeup without pinging or modifying timers.")
    p.add_argument("--schedule", action="store_true", help="Atomically update and restart the systemd --user timer unit.")
    p.add_argument("--max-interval-hours", type=float, default=12.0, help="Maximum hours between checks when weekly timer is active (default: 12).")
    p.add_argument("--sync-buffer-seconds", type=float, default=20.0, help="Seconds after reset_time to wake up and ping (default: 20).")
    p.add_argument("--cooldown-hours", type=float, default=6.0, help="Minimum hours between pings to prevent repeated pings on schema/sync issues (default: 6).")
    p.add_argument("--retry-minutes", type=float, default=5.0, help="Retry delay in minutes on transient errors or unpopulated post-ping reset_time (default: 5).")
    p.add_argument("--group", default="gemini", help="Target quota group to track (e.g., gemini, claude; default: gemini).")
    p.add_argument("--model", default=None, help="Model slug for the minimal ping (defaults to lightest model for --group).")
    p.add_argument("--binary", default=None, help="Explicit path to the Antigravity CLI binary.")
    p.add_argument("--t3-instance", default=None, help="T3 Code Antigravity profile instance ID/path (or 'none' for default OS keyring/home).")
    p.add_argument("--timer-unit", default="agy-reset-ping.timer", help="systemd user timer unit filename (default: agy-reset-ping.timer).")
    p.add_argument("--service-unit", default="agy-reset-ping.service", help="systemd user service unit filename (default: agy-reset-ping.service).")
    return p


def validate_args(args: argparse.Namespace) -> None:
    if args.max_interval_hours <= 0:
        raise ValueError("--max-interval-hours must be > 0")
    if args.sync_buffer_seconds < 0:
        raise ValueError("--sync-buffer-seconds must be >= 0")
    if args.cooldown_hours < 0:
        raise ValueError("--cooldown-hours must be >= 0")
    if args.retry_minutes <= 0:
        raise ValueError("--retry-minutes must be > 0")
    if not args.timer_unit.endswith(".timer"):
        raise ValueError("--timer-unit must end with .timer")
    if not args.service_unit.endswith(".service"):
        raise ValueError("--service-unit must end with .service")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        validate_args(args)
    except ValueError as exc:
        log("ERROR", str(exc))
        return 2

    model_slug = args.model or default_model_for_group(args.group)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    ensure_empty_cwd()

    # Handle --list-models early without needing the scheduling lock
    if args.list_models:
        try:
            binary = discover_binary(args.binary)
            auth = discover_auth_profile(args.t3_instance)
            env = prepare_auth_env(auth)
            output = list_models(binary, env)
            print(output)
            return 0
        except Exception as exc:
            log("ERROR", f"--list-models failed: {exc}")
            return 1

    lock: ProcessLock | None = None
    if not args.inspect and not args.dry_run:
        lock = ProcessLock(lock_file_path(args.group))
        if not lock.acquire():
            log("WARN", f"Another agy_reset_ping instance holds lock {lock.path}; exiting cleanly.")
            return 0

    try:
        return run_monitor(args, model_slug)
    except Exception as exc:
        log("ERROR", f"Transient/unhandled error: {exc}")
        if args.schedule and not args.dry_run and not args.inspect:
            retry_at = utc_now() + timedelta(minutes=args.retry_minutes)
            try:
                schedule_systemd_timer(
                    retry_at,
                    timer_unit=args.timer_unit,
                    service_unit=args.service_unit,
                    group=args.group,
                    dry_run=False,
                )
            except Exception as sched_exc:
                log("ERROR", f"Failed to schedule retry timer: {sched_exc}")
        return 1
    finally:
        if lock is not None:
            lock.release()


def run_monitor(args: argparse.Namespace, model_slug: str) -> int:
    binary = discover_binary(args.binary)
    auth = discover_auth_profile(args.t3_instance)
    env = prepare_auth_env(auth)
    caps = inspect_capabilities(binary, env)

    log(
        "INFO",
        f"Environment: binary={binary} version={caps.version} auth={auth.mode}"
        + (f" t3_instance={auth.instance_id}" if auth.instance_id else "")
        + f" group={args.group} model={model_slug} effort={caps.min_effort}"
        + f" usage_cmd={'usage' if caps.supports_usage_subcommand else '-p /usage'}",
    )

    now = utc_now()
    payload, used_cmd = query_usage(binary, caps, env)
    bucket = match_weekly_bucket(payload, args.group, now)

    if args.inspect:
        summary = {
            "timestamp_utc": fmt_utc(now),
            "binary": str(binary),
            "version": caps.version,
            "capabilities": {
                "usage_subcommand": caps.supports_usage_subcommand,
                "disable_slash_commands": caps.supports_disable_slash_commands,
                "print_timeout": caps.supports_print_timeout,
                "min_effort": caps.min_effort,
            },
            "auth": {
                "mode": auth.mode,
                "instance_id": auth.instance_id,
                "token_path": str(auth.token_path) if auth.token_path else None,
                "isolated_home": str(auth.isolated_home) if auth.isolated_home else None,
            },
            "usage_query_method": used_cmd,
            "selected_model": model_slug,
            "bucket": {
                "group_name": bucket.group_name,
                "id": bucket.bucket_id,
                "name": bucket.bucket_name,
                "window": bucket.window,
                "remaining_fraction": bucket.remaining_fraction,
                "reset_time_utc": fmt_utc(bucket.reset_time) if bucket.reset_time else None,
                "raw_reset_time": bucket.raw_reset_time,
                "time_remaining_seconds": (
                    round((bucket.reset_time - now).total_seconds(), 1)
                    if bucket.reset_time
                    else None
                ),
            },
        }
        print(json.dumps(summary, indent=2))
        return 0

    time_remaining = (bucket.reset_time - now).total_seconds() if bucket.reset_time else None
    log(
        "INFO",
        f"Quota [{bucket.group_name} / {bucket.bucket_id}]: "
        f"remaining={bucket.remaining_fraction * 100:.2f}% "
        f"reset_time={fmt_utc(bucket.reset_time) if bucket.reset_time else 'none'} "
        f"time_remaining_s={f'{time_remaining:.0f}' if time_remaining is not None else 'none'}",
    )

    state = load_state(args.group)
    next_wakeup: datetime
    reason: str

    # Case 1: Weekly timer is already active
    if bucket.reset_time is not None and time_remaining is not None and time_remaining > 0:
        next_wakeup, reason = compute_active_wakeup(
            now,
            bucket.reset_time,
            args.max_interval_hours,
            args.sync_buffer_seconds,
        )
        log(
            "INFO",
            f"Weekly timer active ({time_remaining / 3600:.2f}h remaining). "
            f"Decision={reason} next_wakeup={fmt_utc(next_wakeup)}",
        )

    # Case 2: Reset time passed or absent AND remaining_fraction >= 0.99 -> ping needed
    elif bucket.remaining_fraction >= 0.99:
        last_ping_dt = parse_iso_utc(state.get("last_ping_utc"))
        cooldown = timedelta(hours=args.cooldown_hours)
        in_cooldown = last_ping_dt is not None and (now - last_ping_dt) < cooldown

        if args.dry_run:
            if in_cooldown and last_ping_dt is not None:
                rem_cd = (cooldown - (now - last_ping_dt)).total_seconds()
                log(
                    "INFO",
                    f"[DRY-RUN] Bucket is reset (remaining={bucket.remaining_fraction * 100:.2f}%), "
                    f"but safety cooldown is active ({rem_cd / 60:.1f}m remaining). Would skip ping.",
                )
                next_wakeup = now + timedelta(minutes=args.retry_minutes)
            else:
                log(
                    "INFO",
                    f"[DRY-RUN] Bucket is reset (remaining={bucket.remaining_fraction * 100:.2f}%). "
                    f"Would send minimal ping with model={model_slug} effort={caps.min_effort}, "
                    f"sleep {POST_PING_SLEEP_SECONDS}s, and re-query usage.",
                )
                next_wakeup = now + timedelta(hours=args.max_interval_hours)
            reason = "dry_run_reset_detected"
        elif in_cooldown and last_ping_dt is not None:
            elapsed_since_ping = (now - last_ping_dt).total_seconds()
            rem_cd = (cooldown - (now - last_ping_dt)).total_seconds()
            log(
                "WARN",
                f"Bucket appears reset (remaining={bucket.remaining_fraction * 100:.2f}%), "
                f"but safety cooldown ({args.cooldown_hours}h) blocks pinging "
                f"(last_ping={fmt_utc(last_ping_dt)}, {rem_cd / 60:.1f}m remaining).",
            )
            # Retry quickly during the first 30m after a ping in case reset_time is still populating;
            # afterward check every 30m or at cooldown expiry (whichever comes first).
            if elapsed_since_ping < 30 * 60:
                delay_s = args.retry_minutes * 60
            else:
                delay_s = min(30 * 60, max(args.retry_minutes * 60, rem_cd + 5))
            next_wakeup = now + timedelta(seconds=delay_s)
            reason = "cooldown_active_retry"
        else:
            # Record ping timestamp immediately before invoking the model so a crash/timeout
            # cannot cause repeated pings.
            state["last_ping_utc"] = fmt_utc(now)
            state["last_ping_model"] = model_slug
            state["last_ping_status"] = "started"
            save_state(args.group, state)

            ping_result = send_minimal_ping(binary, caps, env, model_slug)
            state["last_ping_status"] = "completed"
            if isinstance(ping_result, dict) and "usage" in ping_result:
                state["last_ping_usage"] = ping_result["usage"]
            save_state(args.group, state)

            log("INFO", f"Sleeping {POST_PING_SLEEP_SECONDS}s before re-querying usage...")
            time.sleep(POST_PING_SLEEP_SECONDS)

            post_now = utc_now()
            post_payload, _ = query_usage(binary, caps, env)
            post_bucket = match_weekly_bucket(post_payload, args.group, post_now)
            post_rem = (
                (post_bucket.reset_time - post_now).total_seconds()
                if post_bucket.reset_time
                else None
            )

            if post_bucket.reset_time is not None and post_rem is not None and post_rem > 0:
                next_wakeup, reason = compute_active_wakeup(
                    post_now,
                    post_bucket.reset_time,
                    args.max_interval_hours,
                    args.sync_buffer_seconds,
                )
                state["last_known_reset_utc"] = fmt_utc(post_bucket.reset_time)
                save_state(args.group, state)
                log(
                    "INFO",
                    f"Post-ping quota started: remaining={post_bucket.remaining_fraction * 100:.2f}% "
                    f"new_reset_time={fmt_utc(post_bucket.reset_time)}. "
                    f"Decision={reason} next_wakeup={fmt_utc(next_wakeup)}",
                )
            else:
                next_wakeup = post_now + timedelta(minutes=args.retry_minutes)
                reason = "post_ping_reset_time_pending"
                log(
                    "WARN",
                    f"Post-ping reset_time not populated yet "
                    f"(remaining={post_bucket.remaining_fraction * 100:.2f}%, "
                    f"raw_reset={post_bucket.raw_reset_time!r}). "
                    f"Retrying in {args.retry_minutes}m (cooldown protects against double-ping).",
                )

    # Case 3: Reset time passed (or absent), but remaining_fraction < 0.99 (backend sync lag)
    else:
        elapsed_past = (
            (now - bucket.reset_time).total_seconds()
            if bucket.reset_time is not None
            else None
        )
        if elapsed_past is not None and elapsed_past <= SYNC_LAG_ESCALATION_THRESHOLD_SECONDS:
            next_wakeup = now + timedelta(seconds=SYNC_LAG_SHORT_RETRY_SECONDS)
            reason = "sync_lag_short_retry_60s"
        else:
            next_wakeup = now + timedelta(seconds=SYNC_LAG_BACKOFF_SECONDS)
            reason = "sync_lag_backoff_30m"
        log(
            "WARN",
            f"Reset time passed/absent but remaining_fraction={bucket.remaining_fraction * 100:.2f}% < 99% "
            f"(elapsed_past_s={f'{elapsed_past:.0f}' if elapsed_past is not None else 'none'}). "
            f"Decision={reason} next_wakeup={fmt_utc(next_wakeup)}",
        )

    if not args.dry_run:
        state["last_check_utc"] = fmt_utc(utc_now())
        state["last_remaining_fraction"] = bucket.remaining_fraction
        state["last_reset_time_utc"] = fmt_utc(bucket.reset_time) if bucket.reset_time else None
        state["last_decision"] = reason
        state["last_scheduled_wakeup_utc"] = fmt_utc(next_wakeup)
        save_state(args.group, state)

    if args.schedule:
        schedule_systemd_timer(
            next_wakeup,
            timer_unit=args.timer_unit,
            service_unit=args.service_unit,
            group=args.group,
            dry_run=args.dry_run,
        )
    elif args.dry_run:
        log("INFO", f"[DRY-RUN] Computed next wakeup: {fmt_systemd_utc(next_wakeup)} (reason={reason})")

    return 0


if __name__ == "__main__":
    sys.exit(main())
