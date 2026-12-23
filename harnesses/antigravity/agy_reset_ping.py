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
import math
import os
import platform
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


CACHE_DIR = Path.home() / ".cache" / "agy-reset-ping"
CLI_HOME_BASE = CACHE_DIR / "cli-home"
SYSTEMD_USER_DIR = Path.home() / ".config" / "systemd" / "user"
T3_TOOLS_DIR = Path.home() / ".t3" / "tools" / "antigravity-acp"
T3_USERDATA_DIR = Path.home() / ".t3" / "userdata" / "providers" / "antigravity"

DEFAULT_PING_PROMPT = "Reply with only: ."
DEFAULT_MODELS_BY_GROUP = {
    "gemini": "gemini-helium-low",
    "claude": "claude-sonnet-5-5-low",
    "3p": "claude-sonnet-5-5-low",
}
POST_PING_SLEEP_SECONDS = 15
SYNC_LAG_SHORT_RETRY_SECONDS = 60
SYNC_LAG_BACKOFF_SECONDS = 30 * 60
SYNC_LAG_ESCALATION_THRESHOLD_SECONDS = 15 * 60
MIN_TIMER_LEAD_SECONDS = 10
MAX_FAST_PING_FAILURES = 3
PING_FAILURE_BACKOFF_SECONDS = 60 * 60
QUOTA_EXHAUSTED_BACKOFF_SECONDS = 30 * 60

VALID_EFFORT_LEVELS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})
SAFE_EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")
MODEL_EFFORT_SUFFIX_RE = re.compile(
    r"-(none|minimal|low|medium|high|xhigh|max)$", re.IGNORECASE
)
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
STRICT_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-+].*)?$")
UNIT_NAME_RE = re.compile(r"^[A-Za-z0-9@._-]+$")
FRACTIONAL_ISO_RE = re.compile(r"(\d{2}:\d{2}:\d{2})\.(\d+)")
EXPECTED_JSON_KEYS = frozenset({"groups", "command", "data", "response", "status", "usage"})
QUOTA_ERROR_PATTERNS = (
    "exhausted your quota",
    "quota exhausted",
    "usage limit reached",
    "weekly limit",
    "prepaid balance is insufficient",
)


class PingError(RuntimeError):
    """Structured error raised when a minimal ping fails."""

    def __init__(self, message: str, *, kind: str, returncode: int | None = None) -> None:
        super().__init__(message)
        self.kind = kind  # "timeout", "quota_exhausted", "failed"
        self.returncode = returncode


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


def sanitize_systemd_text(value: str) -> str:
    cleaned = re.sub(r"[\r\n\x00-\x1f\x7f]+", " ", value).strip()
    return cleaned or "default"


def strip_ansi(text: str) -> str:
    return ANSI_ESCAPE_RE.sub("", text)


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"

    # Python 3.10 fromisoformat() only accepts 0, 3, or 6 fractional digits.
    # Normalize arbitrary-length RFC 3339 fractional seconds to 6 digits.
    def _norm_frac(match: re.Match[str]) -> str:
        frac = match.group(2)
        if len(frac) < 6:
            frac = frac.ljust(6, "0")
        elif len(frac) > 6:
            frac = frac[:6]
        return f"{match.group(1)}.{frac}"

    text = FRACTIONAL_ISO_RE.sub(_norm_frac, text, count=1)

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


def model_has_effort_suffix(model: str) -> bool:
    return bool(MODEL_EFFORT_SUFFIX_RE.search(model.strip()))


@dataclass
class CliCapabilities:
    version: str
    supports_usage_subcommand: bool
    supports_disable_slash_commands: bool
    supports_print_timeout: bool
    supports_max_turns: bool
    supports_effort: bool
    min_effort: str | None
    supported_effort_levels: tuple[str, ...] = ()


@dataclass
class AuthProfile:
    mode: str  # "t3-isolated", "default-isolated", or "default"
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


def ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    return path


def parse_semver_key(name: str) -> tuple[bool, tuple[int, ...]]:
    """Parse strict semver directory names without misclassifying hex hashes."""
    match = STRICT_SEMVER_RE.match(name.strip())
    if not match:
        return False, ()
    parts = tuple(int(g) for g in match.groups() if g is not None)
    return True, parts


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

    # 1. T3 Code managed Antigravity binary (prefer active.json release, then semver/mtime)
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
                def _bin_sort_key(path: Path) -> tuple[bool, tuple[int, ...], float]:
                    is_sv, sv_tuple = parse_semver_key(path.parent.name)
                    try:
                        mtime = path.stat().st_mtime
                    except OSError:
                        mtime = 0.0
                    return (is_sv, sv_tuple, mtime)

                version_bins.sort(key=_bin_sort_key, reverse=True)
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
        standalone_token = Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        if standalone_token.is_file():
            return AuthProfile(
                mode="default-isolated",
                instance_id="default",
                token_path=standalone_token,
                isolated_home=CLI_HOME_BASE / "default",
            )
        return AuthProfile(mode="default", instance_id="default", token_path=None, isolated_home=None)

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
        standalone_token = Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        if standalone_token.is_file():
            return AuthProfile(
                mode="default-isolated",
                instance_id="default",
                token_path=standalone_token,
                isolated_home=CLI_HOME_BASE / "default",
            )
        return AuthProfile(mode="default", instance_id="default", token_path=None, isolated_home=None)

    isolated_home = CLI_HOME_BASE / sanitize_slug(instance_id)
    return AuthProfile(
        mode="t3-isolated",
        instance_id=instance_id,
        token_path=token_path,
        isolated_home=isolated_home,
    )


def atomic_replace_symlink(link_path: Path, target_path: Path) -> None:
    tmp_link = link_path.parent / f".{link_path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    try:
        os.symlink(str(target_path), str(tmp_link))
        os.replace(str(tmp_link), str(link_path))
    except Exception:
        try:
            if tmp_link.is_symlink() or tmp_link.exists():
                tmp_link.unlink()
        except OSError:
            pass
        raise


def prepare_auth_env(auth: AuthProfile) -> dict[str, str]:
    env = os.environ.copy()
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    env["NO_COLOR"] = "1"

    if auth.mode in ("t3-isolated", "default-isolated") and auth.isolated_home and auth.token_path:
        ensure_private_dir(CACHE_DIR)
        ensure_private_dir(CLI_HOME_BASE)
        ensure_private_dir(auth.isolated_home)
        cli_dir = ensure_private_dir(auth.isolated_home / ".gemini" / "antigravity-cli")
        xdg_config = ensure_private_dir(auth.isolated_home / ".config")
        xdg_cache = ensure_private_dir(auth.isolated_home / ".cache")

        link_path = cli_dir / "antigravity-oauth-token"
        needs_link = False
        if link_path.is_symlink():
            try:
                if link_path.resolve() != auth.token_path.resolve():
                    needs_link = True
            except OSError:
                needs_link = True
        elif link_path.exists():
            # A previous CLI OAuth refresh replaced the symlink with a regular file.
            try:
                src_mtime = auth.token_path.stat().st_mtime
                dst_mtime = link_path.stat().st_mtime
                if src_mtime >= dst_mtime:
                    log(
                        "WARN",
                        f"Isolated token at {link_path} was replaced by a regular file; "
                        f"re-linking to newer source token {auth.token_path}.",
                    )
                    needs_link = True
                else:
                    log(
                        "WARN",
                        f"Isolated token at {link_path} was replaced by a newer regular file "
                        f"(token refresh divergence from {auth.token_path}); keeping newer copy.",
                    )
            except OSError:
                needs_link = True
        else:
            needs_link = True

        if needs_link:
            atomic_replace_symlink(link_path, auth.token_path)

        env["HOME"] = str(auth.isolated_home)
        env["GEMINI_HOME"] = str(auth.isolated_home / ".gemini")
        env["XDG_CONFIG_HOME"] = str(xdg_config)
        env["XDG_CACHE_HOME"] = str(xdg_cache)
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
        env["AGY_ACP_FORCE_FILE_STORAGE"] = "1"
    else:
        log(
            "INFO",
            "Using default OS keyring/home auth mode; HOME and GEMINI_HOME cannot be isolated "
            "(user-level ~/.gemini configs/MCPs may be visible to the CLI).",
        )

    return env


def ensure_empty_cwd() -> Path:
    """Return a private, empty working directory outside $HOME."""
    uid = os.getuid()
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    candidate: Path | None = None

    if runtime_dir:
        rt_path = Path(runtime_dir)
        try:
            rt_st = os.lstat(rt_path)
            if (
                stat.S_ISDIR(rt_st.st_mode)
                and not stat.S_ISLNK(rt_st.st_mode)
                and rt_st.st_uid == uid
            ):
                candidate = rt_path / "agy-reset-ping-empty"
        except OSError:
            candidate = None

    if candidate is None:
        candidate = Path(tempfile.gettempdir()) / f"agy-reset-ping-empty-{uid}"

    try:
        st = os.lstat(candidate)
    except FileNotFoundError:
        candidate.mkdir(mode=0o700, parents=False, exist_ok=True)
        st = os.lstat(candidate)

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(f"Refusing to use non-directory or symlink as empty cwd: {candidate}")
    if st.st_uid != uid:
        raise RuntimeError(
            f"Refusing to use empty cwd {candidate} owned by uid {st.st_uid} (expected {uid})"
        )
    os.chmod(candidate, 0o700)
    return candidate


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
    version = strip_ansi(ver_res.stdout or ver_res.stderr or "unknown").strip().splitlines()
    version_str = version[0].strip() if version else "unknown"

    help_res = run_cli(binary, ["--help"], env, timeout=20)
    help_text = strip_ansi((help_res.stdout or "") + "\n" + (help_res.stderr or ""))

    supports_usage = bool(re.search(r"^\s+usage\s+", help_text, re.MULTILINE))
    supports_disable_slash = "--disable-slash-commands" in help_text
    supports_print_timeout = "--print-timeout" in help_text
    supports_max_turns = "--max-turns" in help_text
    supports_effort = bool(re.search(r"(?:^|\s)--effort(?:\s|=|,|$)", help_text, re.MULTILINE))

    parsed_levels: list[str] = []
    if supports_effort:
        effort_line_match = re.search(r"(?:^|\s)--effort[^\n]*", help_text, re.MULTILINE)
        if effort_line_match:
            line = effort_line_match.group(0)
            for group_text in re.findall(r"\(([^)]+)\)", line):
                stripped_group = group_text.strip().lower()
                if stripped_group.startswith("default"):
                    continue
                tokens = [
                    tok.strip().lower()
                    for tok in re.split(r"[|,/\s]+", stripped_group)
                    if tok.strip()
                ]
                # Require every token in the parenthetical to be an allowlisted effort level
                # so descriptive notes like "(default: medium)" are never mistaken for the enum.
                if tokens and all(tok in VALID_EFFORT_LEVELS for tok in tokens):
                    parsed_levels = tokens
                    break

    # Never blindly pick "none" or "minimal" from global --help because individual
    # Antigravity models (e.g. Gemini Helium/Hydrogen, Claude 5.5) start at "low".
    min_effort: str | None = None
    if supports_effort:
        for candidate in SAFE_EFFORT_ORDER:
            if candidate in parsed_levels:
                min_effort = candidate
                break
        if min_effort is None:
            min_effort = "low"

    return CliCapabilities(
        version=version_str,
        supports_usage_subcommand=supports_usage,
        supports_disable_slash_commands=supports_disable_slash,
        supports_print_timeout=supports_print_timeout,
        supports_max_turns=supports_max_turns,
        supports_effort=supports_effort,
        min_effort=min_effort,
        supported_effort_levels=tuple(parsed_levels),
    )


def extract_json_object(
    text: str,
    preferred_keys: frozenset[str] = EXPECTED_JSON_KEYS,
) -> dict[str, Any]:
    cleaned = strip_ansi(text).strip()
    if not cleaned:
        raise RuntimeError("Empty output when JSON was expected")

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []
    idx = 0
    length = len(cleaned)
    while idx < length:
        brace = cleaned.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end_offset = decoder.raw_decode(cleaned, brace)
            if isinstance(obj, dict):
                candidates.append(obj)
                idx = end_offset
                continue
        except json.JSONDecodeError:
            pass
        idx = brace + 1

    if not candidates:
        raise RuntimeError(f"Could not parse JSON from CLI output: {cleaned[:400]!r}")

    # Prefer the last dict containing expected schema keys (so stray warning dicts
    # earlier in stdout are skipped in favor of the actual payload).
    preferred = [c for c in candidates if preferred_keys.intersection(c.keys())]
    if preferred:
        return preferred[-1]
    return candidates[-1]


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
            err_preview = strip_ansi((res.stderr or "") + "\n" + (res.stdout or "")).strip()[:400]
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


def _group_matches_tokens(grp: dict[str, Any], tokens: tuple[str, ...]) -> bool:
    gname = str(grp.get("name", "")).lower()
    buckets = grp.get("buckets") or []
    bucket_ids = [str(b.get("id", "")).lower() for b in buckets if isinstance(b, dict)]
    return any(tok in gname for tok in tokens) or any(
        any(tok in bid for tok in tokens) for bid in bucket_ids
    )


def match_weekly_bucket(
    payload: dict[str, Any],
    target_group: str,
    now: datetime,
) -> QuotaBucket:
    groups = extract_groups(payload)
    if not groups:
        raise RuntimeError("No quota groups found in usage JSON")

    needle = target_group.strip().lower()
    alias_map: dict[str, tuple[str, ...]] = {
        "gemini": (),
        "claude": ("3p", "gpt"),
        "3p": ("claude", "gpt"),
        "gpt": ("3p", "claude"),
    }
    aliases = alias_map.get(needle, ())

    # Pass 1: direct target group match before falling back to aliases
    matched_group: dict[str, Any] | None = None
    for grp in groups:
        if _group_matches_tokens(grp, (needle,)):
            matched_group = grp
            break

    # Pass 2: alias fallback (e.g. "claude" -> "3p-weekly" in combined pool)
    if matched_group is None and aliases:
        for grp in groups:
            if _group_matches_tokens(grp, aliases):
                matched_group = grp
                break

    if matched_group is None:
        available = [str(g.get("name", "<unnamed>")) for g in groups]
        raise RuntimeError(
            f"Quota group {target_group!r} not found. Available groups: {available}"
        )

    buckets = [b for b in (matched_group.get("buckets") or []) if isinstance(b, dict)]
    weekly: dict[str, Any] | None = None

    # Pass 1: exact window == "weekly"
    for b in buckets:
        if str(b.get("window", "")).strip().lower() == "weekly":
            weekly = b
            break

    # Pass 2: fallback substring match on bucket id/name
    if weekly is None:
        for b in buckets:
            bid = str(b.get("id", "")).lower()
            bname = str(b.get("name", "")).lower()
            if "weekly" in bid or "weekly" in bname:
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
        if isinstance(reset_in_secs, (int, float)) and math.isfinite(reset_in_secs) and reset_in_secs > 0:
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
    return DEFAULT_MODELS_BY_GROUP.get(group.strip().lower(), "gemini-helium-low")


def effective_effort_for_model(model: str, caps: CliCapabilities) -> str | None:
    """Return --effort value to pass, or None when model slug already encodes effort."""
    if model_has_effort_suffix(model):
        return None
    if not caps.supports_effort:
        return None
    return caps.min_effort


def list_models(binary: Path, env: dict[str, str]) -> str:
    res = run_cli(binary, ["models"], env, timeout=60)
    if res.returncode != 0:
        err = strip_ansi((res.stderr or "") + "\n" + (res.stdout or "")).strip()
        raise RuntimeError(f"'models' failed (rc={res.returncode}): {err}")
    # Strip carriage-return spinner frames and ANSI codes from output
    lines: list[str] = []
    for raw_line in strip_ansi(res.stdout).splitlines():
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
    effort = effective_effort_for_model(model, caps)
    cmd = [
        "-p",
        DEFAULT_PING_PROMPT,
        "--model",
        model,
        "--output-format",
        "json",
    ]
    if effort is not None:
        cmd.extend(["--effort", effort])
    if caps.supports_disable_slash_commands:
        cmd.append("--disable-slash-commands")
    if caps.supports_print_timeout:
        cmd.extend(["--print-timeout", "120s"])
    if caps.supports_max_turns:
        cmd.extend(["--max-turns", "1"])

    cwd = ensure_empty_cwd()
    log(
        "INFO",
        f"Sending minimal ping: model={model} effort={effort or 'model-embedded'} cwd={cwd}",
    )
    try:
        res = run_cli(binary, cmd, env, timeout=150)
    except subprocess.TimeoutExpired as exc:
        raise PingError(f"Minimal ping timed out after 150s: {exc}", kind="timeout") from exc

    if res.returncode != 0:
        err = strip_ansi((res.stderr or "") + "\n" + (res.stdout or "")).strip()[:500]
        lower_err = err.lower()
        if res.returncode == 3 or any(pat in lower_err for pat in QUOTA_ERROR_PATTERNS):
            raise PingError(
                f"Minimal ping rejected due to quota exhaustion (rc={res.returncode}): {err}",
                kind="quota_exhausted",
                returncode=res.returncode,
            )
        raise PingError(
            f"Minimal ping failed (rc={res.returncode}): {err}",
            kind="failed",
            returncode=res.returncode,
        )

    try:
        data = extract_json_object(res.stdout)
    except RuntimeError:
        data = {"raw_stdout": strip_ansi(res.stdout).strip()[:300]}

    usage = data.get("usage") if isinstance(data, dict) else None
    log(
        "INFO",
        f"Minimal ping completed. response={str(data.get('response', '')).strip()!r} usage={usage}",
    )
    return data


def state_file_path(group: str, instance_id: str | None = None) -> Path:
    inst = sanitize_slug(instance_id) if instance_id else "default"
    return CACHE_DIR / f"state-{inst}-{sanitize_slug(group)}.json"


def legacy_state_file_path(group: str) -> Path:
    return CACHE_DIR / f"state-{sanitize_slug(group)}.json"


def lock_file_path(group: str, instance_id: str | None = None) -> Path:
    inst = sanitize_slug(instance_id) if instance_id else "default"
    return CACHE_DIR / f"lock-{inst}-{sanitize_slug(group)}.lock"


def load_state(group: str, instance_id: str | None = None) -> dict[str, Any]:
    path = state_file_path(group, instance_id)
    if not path.is_file():
        legacy = legacy_state_file_path(group)
        if legacy.is_file():
            path = legacy
        else:
            return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(group: str, state: dict[str, Any], instance_id: str | None = None) -> None:
    ensure_private_dir(CACHE_DIR)
    path = state_file_path(group, instance_id)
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
        ensure_private_dir(self.path.parent)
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
    desc_group = sanitize_systemd_text(group)

    unit_content = (
        "[Unit]\n"
        f"Description=Dynamic wakeup timer for Antigravity weekly quota reset ({desc_group})\n"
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
            hint = ""
            if not os.environ.get("XDG_RUNTIME_DIR"):
                hint = (
                    " (Hint: XDG_RUNTIME_DIR is unset; in non-login shells/cron set "
                    f"XDG_RUNTIME_DIR=/run/user/{os.getuid()})"
                )
            raise RuntimeError(
                f"Command {' '.join(cmd)!r} failed (rc={res.returncode}): {err}{hint}"
            )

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


def _validate_unit_name(name: str, flag: str, suffix: str) -> None:
    if (
        not name
        or not name.endswith(suffix)
        or ".." in name
        or "/" in name
        or "\\" in name
        or not UNIT_NAME_RE.match(name)
    ):
        raise ValueError(
            f"{flag} must be a safe systemd unit filename ending in {suffix} "
            f"(allowed chars: A-Za-z0-9@._-, no path traversal): {name!r}"
        )


def validate_args(args: argparse.Namespace) -> None:
    float_checks = (
        ("--max-interval-hours", args.max_interval_hours, True),
        ("--sync-buffer-seconds", args.sync_buffer_seconds, False),
        ("--cooldown-hours", args.cooldown_hours, False),
        ("--retry-minutes", args.retry_minutes, True),
    )
    for flag, val, strict_positive in float_checks:
        if not math.isfinite(val):
            raise ValueError(f"{flag} must be a finite number")
        if strict_positive and val <= 0:
            raise ValueError(f"{flag} must be > 0")
        if not strict_positive and val < 0:
            raise ValueError(f"{flag} must be >= 0")

    if not args.group or not args.group.strip():
        raise ValueError("--group must not be empty")
    if any(ch in args.group for ch in ("\n", "\r", "\x00")):
        raise ValueError("--group must not contain newlines or control characters")

    _validate_unit_name(args.timer_unit, "--timer-unit", ".timer")
    _validate_unit_name(args.service_unit, "--service-unit", ".service")


def _ping_cooldown_remaining(
    state: dict[str, Any],
    now: datetime,
    cooldown_hours: float,
) -> tuple[bool, datetime | None, float]:
    """Return (in_cooldown, last_ping_dt, remaining_seconds) for ping outcomes that require full cooldown."""
    last_status = state.get("last_ping_status")
    # Non-timeout CLI failures and quota-exhausted rejections use their own retry/backoff logic
    # instead of triggering a full 6-hour lockout.
    if last_status in ("failed", "quota_exhausted"):
        return False, None, 0.0

    last_ping_dt = parse_iso_utc(state.get("last_ping_started_utc") or state.get("last_ping_utc"))
    if last_ping_dt is None:
        return False, None, 0.0

    cooldown = timedelta(hours=cooldown_hours)
    remaining = (cooldown - (now - last_ping_dt)).total_seconds()
    return remaining > 0, last_ping_dt, max(0.0, remaining)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        validate_args(args)
    except ValueError as exc:
        log("ERROR", str(exc))
        return 2

    model_slug = args.model or default_model_for_group(args.group)
    ensure_private_dir(CACHE_DIR)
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

    try:
        auth = discover_auth_profile(args.t3_instance)
    except Exception as exc:
        log("ERROR", f"Auth discovery failed: {exc}")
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

    lock: ProcessLock | None = None
    if not args.inspect and not args.dry_run:
        lock = ProcessLock(lock_file_path(args.group, auth.instance_id))
        if not lock.acquire():
            log("WARN", f"Another agy_reset_ping instance holds lock {lock.path}; exiting cleanly.")
            return 0

    try:
        return run_monitor(args, model_slug, auth)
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


def run_monitor(
    args: argparse.Namespace,
    model_slug: str,
    auth: AuthProfile | None = None,
) -> int:
    binary = discover_binary(args.binary)
    if auth is None:
        auth = discover_auth_profile(args.t3_instance)
    env = prepare_auth_env(auth)
    caps = inspect_capabilities(binary, env)
    eff = effective_effort_for_model(model_slug, caps)

    log(
        "INFO",
        f"Environment: binary={binary} version={caps.version} auth={auth.mode}"
        + (f" t3_instance={auth.instance_id}" if auth.instance_id else "")
        + f" group={args.group} model={model_slug} effort={eff or 'model-embedded'}"
        + f" usage_cmd={'usage' if caps.supports_usage_subcommand else '-p /usage'}",
    )

    payload, used_cmd = query_usage(binary, caps, env)
    now = utc_now()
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
                "max_turns": caps.supports_max_turns,
                "effort_flag": caps.supports_effort,
                "supported_effort_levels": list(caps.supported_effort_levels),
                "min_effort": caps.min_effort,
                "effective_effort_for_model": eff,
            },
            "auth": {
                "mode": auth.mode,
                "instance_id": auth.instance_id,
                "token_path": str(auth.token_path) if auth.token_path else None,
                "isolated_home": str(auth.isolated_home) if auth.isolated_home else None,
            },
            "usage_query_method": used_cmd,
            "selected_model": model_slug,
            "empty_cwd": str(ensure_empty_cwd()),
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

    state = load_state(args.group, auth.instance_id)
    next_wakeup: datetime
    reason: str
    exit_code = 0

    # Case 1: Weekly timer is already active
    if bucket.reset_time is not None and time_remaining is not None and time_remaining > 0:
        state["consecutive_ping_failures"] = 0
        state.pop("sync_lag_first_seen_utc", None)
        state["last_known_reset_utc"] = fmt_utc(bucket.reset_time)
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
        state.pop("sync_lag_first_seen_utc", None)
        in_cooldown, last_ping_dt, rem_cd = _ping_cooldown_remaining(state, now, args.cooldown_hours)

        if args.dry_run:
            if in_cooldown and last_ping_dt is not None:
                log(
                    "INFO",
                    f"[DRY-RUN] Bucket is reset (remaining={bucket.remaining_fraction * 100:.2f}%), "
                    f"but safety cooldown is active ({rem_cd / 60:.1f}m remaining). Would skip ping.",
                )
                delay_s = min(args.retry_minutes * 60, max(MIN_TIMER_LEAD_SECONDS, rem_cd + 5))
                next_wakeup = now + timedelta(seconds=delay_s)
            else:
                log(
                    "INFO",
                    f"[DRY-RUN] Bucket is reset (remaining={bucket.remaining_fraction * 100:.2f}%). "
                    f"Would send minimal ping with model={model_slug} "
                    f"effort={eff or 'model-embedded'}, "
                    f"sleep {POST_PING_SLEEP_SECONDS}s, and re-query usage.",
                )
                next_wakeup = now + timedelta(hours=args.max_interval_hours)
            reason = "dry_run_reset_detected"
        elif in_cooldown and last_ping_dt is not None:
            elapsed_since_ping = (now - last_ping_dt).total_seconds()
            log(
                "WARN",
                f"Bucket appears reset (remaining={bucket.remaining_fraction * 100:.2f}%), "
                f"but safety cooldown ({args.cooldown_hours}h) blocks pinging "
                f"(last_ping={fmt_utc(last_ping_dt)}, {rem_cd / 60:.1f}m remaining).",
            )
            # Retry quickly during the first 30m after a ping in case reset_time is still populating;
            # afterward check every 30m or right after cooldown expiry (without overshooting).
            if elapsed_since_ping < 30 * 60:
                delay_s = min(args.retry_minutes * 60, max(MIN_TIMER_LEAD_SECONDS, rem_cd + 5))
            else:
                delay_s = min(30 * 60, max(MIN_TIMER_LEAD_SECONDS, rem_cd + 5))
            next_wakeup = now + timedelta(seconds=delay_s)
            reason = "cooldown_active_retry"
        else:
            # Record ping start timestamp before invoking the model so a crash/timeout
            # still protects against double-pinging.
            state["last_ping_started_utc"] = fmt_utc(now)
            state["last_ping_utc"] = fmt_utc(now)
            state["last_ping_model"] = model_slug
            state["last_ping_status"] = "started"
            save_state(args.group, state, auth.instance_id)

            try:
                ping_result = send_minimal_ping(binary, caps, env, model_slug)
            except PingError as exc:
                log("ERROR", str(exc))
                state["last_ping_status"] = exc.kind
                if exc.kind == "timeout":
                    next_wakeup = utc_now() + timedelta(minutes=args.retry_minutes)
                    reason = "ping_timeout_cooldown_active"
                elif exc.kind == "quota_exhausted":
                    next_wakeup = utc_now() + timedelta(seconds=QUOTA_EXHAUSTED_BACKOFF_SECONDS)
                    reason = "ping_quota_exhausted_backoff"
                else:
                    failures = int(state.get("consecutive_ping_failures", 0)) + 1
                    state["consecutive_ping_failures"] = failures
                    if failures <= MAX_FAST_PING_FAILURES:
                        next_wakeup = utc_now() + timedelta(minutes=args.retry_minutes)
                        reason = f"ping_failed_retry_{failures}"
                    else:
                        next_wakeup = utc_now() + timedelta(seconds=PING_FAILURE_BACKOFF_SECONDS)
                        reason = "ping_failed_backoff_1h"
                exit_code = 1
            else:
                state["last_ping_status"] = "completed"
                state["consecutive_ping_failures"] = 0
                if isinstance(ping_result, dict) and "usage" in ping_result:
                    state["last_ping_usage"] = ping_result["usage"]
                save_state(args.group, state, auth.instance_id)

                log("INFO", f"Sleeping {POST_PING_SLEEP_SECONDS}s before re-querying usage...")
                time.sleep(POST_PING_SLEEP_SECONDS)

                post_payload, _ = query_usage(binary, caps, env)
                post_now = utc_now()
                post_bucket = match_weekly_bucket(post_payload, args.group, post_now)
                bucket = post_bucket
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
        if bucket.reset_time is not None:
            elapsed_past = max(0.0, (now - bucket.reset_time).total_seconds())
            state.pop("sync_lag_first_seen_utc", None)
        else:
            first_seen = parse_iso_utc(state.get("sync_lag_first_seen_utc"))
            if first_seen is None:
                # Seed from recent last_known_reset_utc only if it is within the short-retry window;
                # otherwise anchor at now so stale prior-week reset times never skip 60s retries.
                last_known = parse_iso_utc(state.get("last_known_reset_utc"))
                if (
                    last_known is not None
                    and 0 <= (now - last_known).total_seconds() <= SYNC_LAG_ESCALATION_THRESHOLD_SECONDS
                ):
                    first_seen = last_known
                else:
                    first_seen = now
                if not args.dry_run:
                    state["sync_lag_first_seen_utc"] = fmt_utc(first_seen)
            elapsed_past = max(0.0, (now - first_seen).total_seconds())

        if elapsed_past <= SYNC_LAG_ESCALATION_THRESHOLD_SECONDS:
            next_wakeup = now + timedelta(seconds=SYNC_LAG_SHORT_RETRY_SECONDS)
            reason = "sync_lag_short_retry_60s"
        else:
            next_wakeup = now + timedelta(seconds=SYNC_LAG_BACKOFF_SECONDS)
            reason = "sync_lag_backoff_30m"
        log(
            "WARN",
            f"Reset time passed/absent but remaining_fraction={bucket.remaining_fraction * 100:.2f}% < 99% "
            f"(elapsed_past_s={elapsed_past:.0f}). "
            f"Decision={reason} next_wakeup={fmt_utc(next_wakeup)}",
        )

    if not args.dry_run:
        state["last_check_utc"] = fmt_utc(utc_now())
        state["last_remaining_fraction"] = bucket.remaining_fraction
        state["last_reset_time_utc"] = fmt_utc(bucket.reset_time) if bucket.reset_time else None
        state["last_decision"] = reason
        state["last_scheduled_wakeup_utc"] = fmt_utc(next_wakeup)
        save_state(args.group, state, auth.instance_id)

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

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
