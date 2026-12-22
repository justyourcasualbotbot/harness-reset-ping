# harness-reset-ping

Low-overhead Linux `systemd --user` service that monitors AI coding harness quota resets and sends a minimal-token ping right after reset so the next quota window starts immediately.

## Why

Rolling weekly (or multi-day) quota windows typically only start counting down when you send your **first prompt after a reset**. If your quota resets while you're asleep or away, hours of the new cycle sit idle.

`harness-reset-ping` checks live quota with zero-token status queries, dynamically schedules a `systemd --user` timer to wake up right after reset (plus a small sync buffer), and sends a single minimal-token prompt from an empty working directory to kick off the new window.

## Supported Harnesses

| Harness | Directory | Status |
| --- | --- | --- |
| **Antigravity (`agy` / T3 Code managed)** | [`harnesses/antigravity/`](harnesses/antigravity/) | Ready |
| Other harnesses (Claude Code, Codex, etc.) | `harnesses/<name>/` | Planned |

---

## Antigravity Setup

### Features
- **Zero dependencies** — Python 3 standard library only.
- **Auto-discovery for T3 Code & standalone installs** — locates `~/.t3/tools/antigravity-acp/<arch>/active.json` (falling back to newest version, `agy` on `PATH`, or `~/.local/bin/agy`) and auto-detects T3-isolated OAuth profiles under `~/.t3/userdata/providers/antigravity/` (falling back to OS keyring / default `~/.gemini`).
- **CLI version compatibility** — uses `usage --json` on Antigravity CLI `v1.5.22+` and automatically falls back to `-p "/usage" --output-format json` (`0` tokens, `0` turns) on earlier releases (`v1.5.15+`).
- **Minimal-token ping** — runs from an empty working directory (`~/.cache/agy-reset-ping/empty-cwd`) with an isolated CLI home (no workspace files, user skills, or MCP servers), using the lightest model slug, minimum supported reasoning effort, `--disable-slash-commands`, and prompt `Reply with only: .`.
- **Dynamic self-rescheduling** — arms `agy-reset-ping.timer` via atomic unit writes:
  - Active window with `time_remaining > max_interval`: wakes up in `max_interval` hours (catches unexpected/early resets).
  - Active window with `time_remaining <= max_interval`: wakes up at `reset_time + sync_buffer`.
  - Reset window (`remaining_fraction >= 0.99`): guarded by a kernel `flock` lockfile and safety cooldown (`--cooldown-hours 6`), sends one minimal ping, sleeps 15s, re-queries usage, and arms the next wakeup.
  - Backend sync lag (`remaining_fraction < 0.99` after reset): retries in 60s, backing off to 30m once >15m past reset.
  - Transient/network errors: logs and retries in `--retry-minutes` (default `5`).

### Quick Install

```bash
./harnesses/antigravity/install.sh
```

Or install manually:

```bash
install -Dm755 harnesses/antigravity/agy_reset_ping.py ~/scripts/agy_reset_ping.py
install -Dm644 harnesses/antigravity/systemd/agy-reset-ping.service ~/.config/systemd/user/agy-reset-ping.service
install -Dm644 harnesses/antigravity/systemd/agy-reset-ping-boot.timer ~/.config/systemd/user/agy-reset-ping-boot.timer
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
# Only run start immediately if --dry-run shows your weekly timer is already active
# (otherwise it will send a real minimal ping to start the window):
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
| `--model` | auto | Ping model slug (defaults to `gemini-4-hydrogen-low` for `gemini`, `claude-sonnet-5-5-low` for `claude`). |
| `--max-interval-hours` | `12` | Max hours between checks while a weekly window is active (e.g. `6`, `12`, `24`). |
| `--sync-buffer-seconds` | `20` | Seconds after `reset_time` to wake up and ping. |
| `--cooldown-hours` | `6` | Minimum hours between pings (safety guard against double-pinging). |
| `--retry-minutes` | `5` | Retry interval for transient errors or delayed post-ping `reset_time`. |
| `--binary` | auto | Explicit path to the Antigravity CLI binary. |
| `--t3-instance` | auto | T3 Code Antigravity profile ID/path, or `none` to use default keyring/home. |
| `--timer-unit` | `agy-reset-ping.timer` | Target systemd user timer unit name. |
| `--service-unit` | `agy-reset-ping.service` | Target systemd user service unit name. |

#### Tracking Multiple Pools (e.g. Gemini + Claude)

Create a second service/boot-timer pair passing `--group claude --timer-unit agy-reset-ping-claude.timer --service-unit agy-reset-ping-claude.service`. Lockfiles and state files under `~/.cache/agy-reset-ping/` are automatically scoped per group.

### Operations

```bash
# View recent logs
journalctl --user -u agy-reset-ping.service -n 50 --no-pager

# Check next scheduled wakeup
systemctl --user list-timers --all 'agy-reset-ping*'
```
