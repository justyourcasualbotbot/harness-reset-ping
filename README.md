# harness-reset-ping

Low-overhead Linux `systemd --user` service that monitors AI coding harness quota resets and sends a minimal-token ping right after reset so the next quota window starts immediately.

## Why

Rolling weekly (or multi-day) quota windows typically only start counting down when you send your **first prompt after a reset**. If your quota resets while you're asleep or away, hours of the new cycle sit idle.

`harness-reset-ping` checks live quota with zero-token status queries, dynamically schedules a `systemd --user` timer to wake up right after reset (plus a small sync buffer), and sends a single minimal-token prompt from an empty working directory to kick off the new window.

## Requirements

- Linux with `systemd --user`
- **Python 3.10+** (standard library only, zero third-party dependencies)

## Supported Harnesses

| Harness | Directory | Status |
| --- | --- | --- |
| **Antigravity (`agy` / T3 Code managed)** | [`harnesses/antigravity/`](harnesses/antigravity/) | Ready |
| Other harnesses (Claude Code, Codex, etc.) | `harnesses/<name>/` | Planned |

---

## Antigravity Setup

### Features
- **Zero dependencies** — Python 3.10+ standard library only.
- **Auto-discovery for T3 Code & standalone installs** — locates `~/.t3/tools/antigravity-acp/<arch>/active.json` (falling back to newest version by semver/mtime, `agy` on `PATH`, or `~/.local/bin/agy`) and auto-detects T3-isolated OAuth profiles under `~/.t3/userdata/providers/antigravity/` (falling back to isolated file-backed `~/.gemini` token or OS keyring).
- **CLI version compatibility** — uses `usage --json` on Antigravity CLI `v1.5.22+` and automatically falls back to `-p "/usage" --output-format json` (`0` tokens, `0` turns) on earlier releases (`v1.5.15+`).
- **Minimal-token ping & isolation** — runs from an empty working directory outside `$HOME` (`$XDG_RUNTIME_DIR/agy-reset-ping-empty`, falling back to `/tmp/agy-reset-ping-empty-<uid>` with `0700` ownership/symlink checks) and an isolated `HOME` / `GEMINI_HOME` / `XDG_CONFIG_HOME` / `XDG_CACHE_HOME` so no repo files, `GEMINI.md`, user skills, or MCP servers are loaded.
- **Smart `--model` / `--effort` handling** — defaults to `gemini-helium-low` for `gemini` (and `claude-sonnet-5-5-low` for `claude`). When `--model` already includes an effort suffix (`-low`, `-medium`, `-high`, `-xhigh`, `-max`), `--effort` is omitted; for bare model slugs, `--effort low` is passed (never blindly passing `--effort none` from global `--help`). Also passes `--disable-slash-commands`, `--print-timeout 120s`, and `--max-turns 1` when supported by the CLI.
- **Dynamic self-rescheduling** — arms `agy-reset-ping.timer` via atomic unit writes:
  - Active window with `time_remaining > max_interval`: wakes up in `max_interval` hours (catches unexpected/early resets).
  - Active window with `time_remaining <= max_interval`: wakes up at `reset_time + sync_buffer`.
  - Reset window (`remaining_fraction >= 0.99`): guarded by an instance+group kernel `flock` lockfile and safety cooldown (`--cooldown-hours 6` on completed/timed-out pings; up to 3 fast `--retry-minutes` retries then 1h backoff on transient CLI failures; 30m backoff on quota-exhaustion errors).
  - Backend sync lag (`remaining_fraction < 0.99` after reset, even if `reset_time` is absent): retries every 60s for the first 15 minutes, then backs off to 30m.
  - Transient/network errors (including boot before networking is ready, since `network-online.target` is best-effort in `systemd --user`): logs and retries in `--retry-minutes` (default `5`).

### Quick Install & Safe Upgrades

```bash
./harnesses/antigravity/install.sh
```

`install.sh` always updates `~/scripts/agy_reset_ping.py`, but **preserves existing systemd unit files** under `~/.config/systemd/user/` so upgrades do not clobber customized flags. Pass `--force` to replace existing unit files:

```bash
./harnesses/antigravity/install.sh --force
```

To customize flags persistently without editing the unit file, create `~/.config/agy-reset-ping/env` (loaded via `EnvironmentFile=-%h/.config/agy-reset-ping/env`):

```ini
AGY_RESET_PING_EXTRA_ARGS=--max-interval-hours 6 --model gemini-helium-low
```

### Verify Safely (Zero Tokens)

Before enabling the service, verify binary/auth discovery and inspect your live quota:

```bash
python3 ~/scripts/agy_reset_ping.py --inspect
python3 ~/scripts/agy_reset_ping.py --list-models
python3 ~/scripts/agy_reset_ping.py --dry-run --schedule
```

### Enable & Arm

```bash
systemctl --user daemon-reload
systemctl --user enable agy-reset-ping-boot.timer
# WARNING: Starting immediately sends a real minimal ping if --dry-run shows
# the bucket is currently reset. Run start now only if the weekly timer is
# already active (or you intentionally want to trigger a ping):
systemctl --user start agy-reset-ping.service
systemctl --user enable agy-reset-ping.timer
```

To let user timers run on boot without an active login session, ensure linger is enabled:

```bash
loginctl show-user "$USER" -p Linger
# If Linger=no:
sudo loginctl enable-linger "$USER"
```

### Configuration & CLI Options

| Flag | Default | Description |
| --- | --- | --- |
| `--inspect` | off | Print detected binary, capabilities, auth mode, and live bucket JSON (zero tokens). |
| `--list-models` | off | List available models from the detected CLI (zero tokens). |
| `--dry-run` | off | Check live quota and print the planned decision/wakeup without pinging or modifying timers. |
| `--schedule` | off | Atomically write and restart the `systemd --user` dynamic timer. |
| `--group` | `gemini` | Quota pool to track (e.g. `gemini`, `claude`). |
| `--model` | auto | Ping model slug (defaults to `gemini-helium-low` for `gemini`, `claude-sonnet-5-5-low` for `claude`). |
| `--max-interval-hours` | `12` | Max hours between checks while a weekly window is active (e.g. `6`, `12`, `24`). |
| `--sync-buffer-seconds` | `20` | Seconds after `reset_time` to wake up and ping. |
| `--cooldown-hours` | `6` | Minimum hours between pings (safety guard against double-pinging). |
| `--retry-minutes` | `5` | Retry interval for transient errors or delayed post-ping `reset_time`. |
| `--binary` | auto | Explicit path to the Antigravity CLI binary. |
| `--t3-instance` | auto | T3 Code Antigravity profile ID/path, or `none` to use default keyring/home. |
| `--timer-unit` | `agy-reset-ping.timer` | Target systemd user timer unit name. |
| `--service-unit` | `agy-reset-ping.service` | Target systemd user service unit name. |

> **Why `gemini-helium-low`?** In Antigravity CLI, `low` is the lightest supported thinking tier (`low`, `medium`, `high`, `xhigh`, `max` — there is no `minimal` tier in the CLI catalog). Gemini Helium is Google's newer efficiency-class default across all plans (using >40% fewer output tokens than Hydrogen). If your catalog doesn't include Helium yet, pass `--model gemini-4-hydrogen-low`.

#### Tracking Multiple Pools or Profiles

Create a second service/boot-timer pair passing `--group claude --timer-unit agy-reset-ping-claude.timer --service-unit agy-reset-ping-claude.service`. Lockfiles and state files under `~/.cache/agy-reset-ping/` are automatically scoped by `<instance>-<group>`.

### Operations & Testing

```bash
# View recent logs
journalctl --user -u agy-reset-ping.service -n 50 --no-pager

# Check next scheduled wakeup
systemctl --user list-timers --all 'agy-reset-ping*'

# Run zero-dependency unit tests (zero tokens, mocked subprocesses)
python3 -m unittest discover -s tests -v
```
