"""CLI entry point for the clawmetry package."""

from __future__ import annotations
import sys
import os
from pathlib import Path


def _post_json(url, body, timeout=15):
    """POST JSON and return (result_dict, status).

    On 2xx: returns (parsed_json, 200).
    On HTTPError: returns ({"error": msg, "retry_after": int|None}, status_code).
    On other errors: returns ({"error": str(e)}, 0).
    """
    import urllib.request
    import urllib.error
    import json as _json

    data = _json.dumps(body).encode()
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return _json.loads(resp.read()), 200
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            payload = _json.loads(raw)
        except Exception:
            payload = {}
        return (
            {
                "error": payload.get("error") or raw[:200],
                "retry_after": payload.get("retry_after"),
            },
            e.code,
        )
    except Exception as e:
        return {"error": str(e)}, 0

# Auto-activate HTTP interceptor when CLAWMETRY_INTERCEPT=1
if os.environ.get("CLAWMETRY_INTERCEPT") == "1":
    try:
        from clawmetry import interceptor as _interceptor  # noqa: F401
    except Exception:
        pass


def _get_openclaw_dir():
    """Return the OpenClaw config directory, respecting CLAWMETRY_OPENCLAW_DIR env var."""
    import os

    return os.environ.get("CLAWMETRY_OPENCLAW_DIR", os.path.expanduser("~/.openclaw"))


def _is_sync_running() -> bool:
    """Check if clawmetry.sync is running — no pgrep needed."""
    import os

    try:
        import psutil

        for p in psutil.process_iter(["cmdline"]):
            try:
                cmd = " ".join(p.info.get("cmdline") or [])
                if "clawmetry.sync" in cmd or "clawmetry/sync.py" in cmd:
                    return True
            except Exception:
                pass
        return False
    except ImportError:
        pass
    try:
        for pid_str in os.listdir("/proc"):
            if not pid_str.isdigit():
                continue
            try:
                cmdline = open(f"/proc/{pid_str}/cmdline").read().replace("\x00", " ")
                if "clawmetry.sync" in cmdline or "clawmetry/sync.py" in cmdline:
                    return True
            except Exception:
                pass
    except Exception:
        pass
    return False


def _count_sync_daemons() -> int:
    """Return number of running clawmetry.sync processes (best-effort)."""
    import subprocess as _sp
    try:
        r = _sp.run(
            ["pgrep", "-f", "clawmetry.sync"],
            capture_output=True, text=True, check=False,
        )
        if r.returncode == 0:
            return len([l for l in r.stdout.splitlines() if l.strip()])
    except Exception:
        pass
    return 0


def _kill_sync_daemon() -> None:
    """Kill clawmetry.sync processes — no pkill needed."""
    import os
    import signal

    try:
        import psutil

        for p in psutil.process_iter(["pid", "cmdline"]):
            try:
                cmd = " ".join(p.info.get("cmdline") or [])
                if "clawmetry.sync" in cmd or "clawmetry/sync.py" in cmd:
                    os.kill(p.pid, signal.SIGTERM)
            except Exception:
                pass
        return
    except ImportError:
        pass
    try:
        for pid_str in os.listdir("/proc"):
            if not pid_str.isdigit():
                continue
            try:
                cmdline = open(f"/proc/{pid_str}/cmdline").read().replace("\x00", " ")
                if "clawmetry.sync" in cmdline or "clawmetry/sync.py" in cmdline:
                    os.kill(int(pid_str), signal.SIGTERM)
            except Exception:
                pass
    except Exception:
        pass
    # macOS without psutil + no /proc — fall back to pkill (universally
    # available on Darwin/Linux/BSD).
    import shutil as _sh
    import subprocess as _sp2
    if _sh.which("pkill"):
        _sp2.run(
            ["pkill", "-f", "clawmetry.sync"],
            check=False, capture_output=True,
        )


def _stop_existing_daemon() -> None:
    """Stop any running sync daemon, deregister old node, clear stale state."""
    import subprocess
    import platform
    import json
    from clawmetry.sync import STATE_FILE, LOG_FILE, CONFIG_FILE

    system = platform.system()

    # Read old config before stopping (to deregister old node_id)
    old_node_id = None
    old_api_key = None
    if CONFIG_FILE.exists():
        try:
            old_cfg = json.loads(CONFIG_FILE.read_text())
            old_node_id = old_cfg.get("node_id")
            old_api_key = old_cfg.get("api_key")
        except Exception:
            pass

    # Stop the daemon
    if system == "Darwin":
        label = "com.clawmetry.sync"
        plist = (
            __import__("pathlib").Path.home()
            / "Library"
            / "LaunchAgents"
            / f"{label}.plist"
        )
        subprocess.run(
            ["launchctl", "unload", str(plist)], check=False, capture_output=True
        )
    elif system == "Linux":
        if __import__("shutil").which("systemctl"):
            # Stop whichever scope owns it: --user (non-root) or system (root).
            for _scope in (["--user"], []):
                subprocess.run(
                    ["systemctl", *_scope, "stop", "clawmetry-sync"],
                    check=False,
                    capture_output=True,
                )
        # Belt-and-braces: also kill any bare background subprocess daemon.
        _kill_sync_daemon()

    # Send offline heartbeat for old node to deregister it from cloud
    if old_node_id and old_api_key:
        try:
            from clawmetry.sync import _post
            from datetime import datetime, timezone

            _post(
                "/ingest/heartbeat",
                {
                    "node_id": old_node_id,
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "status": "offline",
                    "platform": platform.system(),
                },
                old_api_key,
                timeout=5,
            )
        except Exception:
            pass  # Best effort

    # Clear stale state so the new daemon does a fresh initial sync
    if STATE_FILE.exists():
        STATE_FILE.unlink()
    # Clear old log so it's clean
    if LOG_FILE.exists():
        LOG_FILE.write_text("")


def _is_headless() -> bool:
    """True when webbrowser.open() almost certainly can't reach a GUI on THIS host.

    Used only to ORDER the auth flows, never as a hard gate: the headless path is
    an interactive paste prompt (not a timed wait), so a wrong guess can never
    hang the CLI. macOS/Windows always have a usable browser. On Linux, no
    DISPLAY/WAYLAND or an SSH session means the browser would open on a DIFFERENT
    machine (the loopback callback can't reach this box). CLAWMETRY_NO_BROWSER=1
    forces it (for users who know their box, and for the live test).
    """
    if os.environ.get("CLAWMETRY_NO_BROWSER") == "1":
        return True
    if sys.platform in ("darwin", "win32"):
        return False
    no_display = not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY")
    ssh = bool(os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY") or os.environ.get("SSH_CLIENT"))
    return no_display or ssh


def _start_daemon(config: dict, args) -> None:
    """Start the sync daemon (as background process or system service)."""

    system = __import__("platform").system()

    if getattr(args, "foreground", False):
        print("Running in foreground (Ctrl+C to stop)…")
        from clawmetry.sync import run_daemon

        run_daemon()
        return

    if system == "Darwin":
        _register_launchd(config)
    elif system == "Linux":
        _register_systemd(config)
    else:
        # Windows / fallback: subprocess
        _start_subprocess()


def _cmd_sync(args) -> None:
    """clawmetry sync — start the deferred sync daemon for an already-connected node."""
    import json
    from clawmetry.sync import CONFIG_FILE

    if not CONFIG_FILE.exists():
        print("❌  No clawmetry config found. Run `clawmetry connect` first.")
        sys.exit(1)

    try:
        config = json.loads(CONFIG_FILE.read_text())
    except Exception as e:
        print(f"❌  Could not read {CONFIG_FILE}: {e}")
        sys.exit(1)

    if not config.get("api_key"):
        print("❌  Config has no api_key. Run `clawmetry connect` first.")
        sys.exit(1)

    _verb = "Restarting" if getattr(args, "restart", False) else "Starting"
    print(f"  {_verb} sync daemon for {config.get('node_id', '<unknown>')}…")
    # _start_daemon already bootout+bootstraps (launchd) / restarts (systemd),
    # so it is itself a safe restart — `--restart` just makes the intent explicit.
    _start_daemon(config, args)
    if getattr(args, "restart", False):
        print("  ✅  Daemon restarted.")
    if not getattr(args, "foreground", False):
        print("  ✅  Sync daemon started.")


def _register_launchd(config: dict) -> None:
    from clawmetry.sync import LOG_FILE

    label = "com.clawmetry.sync"
    plist_path = (
        __import__("pathlib").Path.home()
        / "Library"
        / "LaunchAgents"
        / f"{label}.plist"
    )
    # Use the current interpreter (venv-aware) so the daemon finds clawmetry
    python = sys.executable
    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>             <string>{label}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{python}</string>
        <string>-m</string>
        <string>clawmetry.sync</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <!-- Issue #1310: gateway WS tap is opt-in (PR #1228) because
             OpenClaw upstream may not grant operator.read scope. Default
             ON in the daemon plist so Telegram/Signal/Slack channel
             messages reach DuckDB on a fresh install; the tap silently
             no-ops on scope rejection (with a single warning) so this
             can't make things worse. -->
        <key>CLAWMETRY_ENABLE_WS_TAP</key><string>1</string>
    </dict>
    <key>RunAtLoad</key>         <true/>
    <key>KeepAlive</key>         <true/>
    <key>StandardOutPath</key>   <string>{LOG_FILE}</string>
    <key>StandardErrorPath</key> <string>{LOG_FILE}</string>
    <key>ThrottleInterval</key>  <integer>30</integer>
</dict>
</plist>"""

    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_path.write_text(plist)
    import subprocess as _sp
    import os as _os

    uid = _os.getuid()
    # Use modern bootstrap (macOS 10.11+), fall back silently to legacy
    r = _sp.run(
        ["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)],
        capture_output=True,
        check=False,
    )
    if r.returncode != 0:
        _sp.run(
            ["launchctl", "load", "-w", str(plist_path)],
            capture_output=True,
            check=False,
        )
    print("  Running in the background. Your data is syncing to the cloud.")
    print("  To stop: clawmetry disconnect")


def _register_systemd(config: dict) -> None:
    from clawmetry.sync import LOG_FILE
    import subprocess
    import shutil
    import os as _os
    from pathlib import Path as _Path

    label = "clawmetry-sync"
    python = sys.executable  # current interpreter (venv-aware)
    # `systemctl --user` needs a per-user D-Bus session, which root over SSH on a
    # VPS usually does NOT have (enable --now then fails with "Failed to connect
    # to bus" and the daemon silently never starts). So for root we install a
    # SYSTEM service (persists across reboots + actually starts); non-root uses a
    # --user service. Either way we VERIFY it came up and fall back to a detached
    # background subprocess if systemd is unavailable / failed.
    try:
        _is_root = _os.geteuid() == 0
    except Exception:
        _is_root = False

    if _is_root:
        service_dir = _Path("/etc/systemd/system")
        wanted_by = "multi-user.target"
        scope = []            # system scope: `systemctl ...`
        extra_unit = "User=root\n"
    else:
        service_dir = _Path.home() / ".config" / "systemd" / "user"
        wanted_by = "default.target"
        scope = ["--user"]    # user scope: `systemctl --user ...`
        extra_unit = ""

    unit = f"""[Unit]
Description=ClawMetry Cloud Sync Daemon
After=network.target

[Service]
ExecStart={python} -m clawmetry.sync
# Issue #1310 — gateway WS tap default-on so Telegram/Signal/Slack
# channel messages reach DuckDB. Tap silently no-ops on scope rejection.
Environment=CLAWMETRY_ENABLE_WS_TAP=1
{extra_unit}Restart=always
RestartSec=30
StandardOutput=append:{LOG_FILE}
StandardError=append:{LOG_FILE}

[Install]
WantedBy={wanted_by}
"""

    _installed = False
    if shutil.which("systemctl"):
        try:
            service_dir.mkdir(parents=True, exist_ok=True)
            (service_dir / f"{label}.service").write_text(unit)
            subprocess.run(["systemctl", *scope, "daemon-reload"],
                           check=False, capture_output=True)
            subprocess.run(["systemctl", *scope, "enable", "--now", label],
                           check=False, capture_output=True)
            # Verify it actually started (systemd may have refused, e.g. no
            # --user bus). Give it a moment, then check active OR the process.
            import time as _t
            _t.sleep(1.0)
            _chk = subprocess.run(["systemctl", *scope, "is-active", label],
                                  capture_output=True, text=True)
            _installed = _chk.stdout.strip() == "active" or _is_sync_running()
        except Exception:
            _installed = False

    if _installed:
        _how = "system service" if _is_root else "user service"
        print(f"  Running in the background as a systemd {_how}. Your data is syncing to the cloud.")
        print("  To stop: clawmetry disconnect")
    else:
        if sys.stdout.isatty():
            print("  systemd unavailable here (container, or root with no --user session)")
            print("  — starting a background process instead…")
        _start_subprocess()


def _start_subprocess() -> None:
    import subprocess
    import shutil

    sync_script = str(__import__("pathlib").Path(__file__).parent / "sync.py")
    log_file = str(__import__("pathlib").Path.home() / ".clawmetry" / "sync.log")

    # Use setsid if available — ensures daemon survives kubectl exec session end
    cmd = (
        ["setsid", sys.executable, sync_script]
        if shutil.which("setsid")
        else [sys.executable, sync_script]
    )
    proc = subprocess.Popen(
        cmd,
        stdout=open(log_file, "a"),
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    print(f"✅  Sync daemon started (pid {proc.pid})")


def _cmd_uninstall() -> None:
    """clawmetry uninstall — fully remove clawmetry, stop daemons, delete all files."""
    import shutil
    import platform
    import subprocess
    from pathlib import Path
    from clawmetry.sync import CONFIG_FILE, STATE_FILE, LOG_FILE

    home = Path.home()
    system = platform.system()

    # Collect what will be removed
    items = []

    # 1. Daemons
    if system == "Darwin":
        plist = home / "Library" / "LaunchAgents" / "com.clawmetry.sync.plist"
        if plist.exists():
            items.append(("Daemon", f"launchd service: {plist}"))
    elif system == "Linux":
        svc = home / ".config" / "systemd" / "user" / "clawmetry-sync.service"
        if svc.exists():
            items.append(("Daemon", f"systemd service: {svc}"))
        if _is_sync_running():
            items.append(("Daemon", "Running sync process"))

    # 2. Config files
    clawmetry_dir = home / ".clawmetry"
    if clawmetry_dir.exists():
        items.append(("Config", f"Config directory: {clawmetry_dir}"))
    if CONFIG_FILE.exists():
        items.append(("Config", f"Cloud config: {CONFIG_FILE}"))
    if STATE_FILE.exists():
        items.append(("State", f"Sync state: {STATE_FILE}"))
    if LOG_FILE.exists():
        items.append(("Logs", f"Sync log: {LOG_FILE}"))

    # 3. Venv install paths
    venv_paths = [
        Path("/opt/clawmetry"),
        home / ".clawmetry",
    ]
    for vp in venv_paths:
        if vp.exists() and (vp / "bin" / "clawmetry").exists():
            items.append(("Install", f"Venv install: {vp}"))

    # 4. Symlinks
    symlinks = [
        Path("/usr/local/bin/clawmetry"),
        home / ".local" / "bin" / "clawmetry",
    ]
    for sl in symlinks:
        if sl.exists() or sl.is_symlink():
            items.append(("Symlink", f"Binary: {sl}"))

    # 6. pip package
    items.append(("Package", "pip package: clawmetry"))

    if not items:
        print("  Nothing to uninstall. ClawMetry does not appear to be installed.")
        return

    # Show confirmation
    print()
    print("  \033[1m\033[91m⚠️  ClawMetry Uninstall\033[0m")
    print("  \033[2m" + "─" * 50 + "\033[0m")
    print()
    print("  The following will be removed:")
    print()
    for category, detail in items:
        print(f"    \033[91m✗\033[0m  [{category}] {detail}")
    print()
    print("  \033[2mThis action is irreversible. Your local config will be")
    print("  permanently deleted.\033[0m")
    print()

    try:
        confirm = input("  Type 'uninstall' to confirm: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\n  Cancelled.")
        return

    if confirm != "uninstall":
        print("  Cancelled.")
        return

    print()

    # 1. Stop daemons
    if system == "Darwin":
        plist = home / "Library" / "LaunchAgents" / "com.clawmetry.sync.plist"
        if plist.exists():
            subprocess.run(
                ["launchctl", "unload", str(plist)], check=False, capture_output=True
            )
            plist.unlink()
            print("  ✅  Stopped and removed launchd daemon")
        # Belt-and-suspenders: kill any sync daemons started by hand (not via
        # launchd). Without this, install.sh's pkill is the only thing that takes
        # them down, which surfaces to the user as "Killed stray pre-existing
        # daemon" right after a 'clean' uninstall — undermining trust that
        # uninstall actually worked.
        _stray = _count_sync_daemons()
        if _stray > 0:
            _kill_sync_daemon()
            print(f"  ✅  Killed {_stray} stray sync process(es)")
    elif system == "Linux":
        _svcs = [home / ".config" / "systemd" / "user" / "clawmetry-sync.service",
                 __import__("pathlib").Path("/etc/systemd/system/clawmetry-sync.service")]
        if shutil.which("systemctl"):
            for _scope in (["--user"], []):  # --user (non-root) + system (root)
                subprocess.run(
                    ["systemctl", *_scope, "disable", "--now", "clawmetry-sync"],
                    check=False,
                    capture_output=True,
                )
        _stray = _count_sync_daemons()
        _kill_sync_daemon()
        for svc in _svcs:
            try:
                if svc.exists():
                    svc.unlink()
            except Exception:
                pass
        print("  ✅  Stopped and removed sync daemon" + (f" + {_stray} stray process(es)" if _stray else ""))

    # 2. Pip uninstall (BEFORE removing venv, since sys.executable may live there)
    print("  ⏳  Uninstalling pip package...")
    subprocess.run(
        [sys.executable, "-m", "pip", "uninstall", "-y", "clawmetry"],
        check=False,
        capture_output=True,
    )
    print("  ✅  Uninstalled clawmetry pip package")

    # 3. Remove config directory (includes venv)
    if clawmetry_dir.exists():
        shutil.rmtree(clawmetry_dir, ignore_errors=True)
        print(f"  ✅  Removed {clawmetry_dir}")

    # 4. Remove config/state/log files
    for f in [CONFIG_FILE, STATE_FILE, LOG_FILE]:
        if f.exists():
            f.unlink(missing_ok=True)
            print(f"  ✅  Removed {f}")

    # 5. Remove venv installs
    for vp in venv_paths:
        if vp.exists() and (vp / "bin" / "clawmetry").exists():
            try:
                shutil.rmtree(vp)
                print(f"  ✅  Removed {vp}")
            except PermissionError:
                subprocess.run(["sudo", "rm", "-rf", str(vp)], check=False)
                print(f"  ✅  Removed {vp} (sudo)")

    # 6. Remove symlinks
    for sl in symlinks:
        if sl.exists() or sl.is_symlink():
            try:
                sl.unlink()
                print(f"  ✅  Removed {sl}")
            except PermissionError:
                subprocess.run(["sudo", "rm", "-f", str(sl)], check=False)
                print(f"  ✅  Removed {sl} (sudo)")

    print()
    print("  \033[1m\033[92m✓ ClawMetry fully uninstalled.\033[0m")
    print("  \033[2mTo reinstall: run the installer again.\033[0m")
    print()


def _status_live_line(rows, prev, now):
    """Build the one-line live status from session rows. ``prev`` is the last
    ``(total_tokens, time)`` sample (or None); ``now`` is the current time.
    Returns ``(line, (total_tokens, now))``. Pure so it's unit-testable — the
    refresh loop is the only impure part. Live tokens/sec is the total-token
    delta over wall time (so it's ~0 when idle, and climbs while an agent works).
    """
    rows = rows or []
    tot_tok = sum(int(r.get("total_tokens") or 0) for r in rows)
    tot_cost = sum(float(r.get("cost_usd") or 0) for r in rows)
    cur, best = {}, ""
    for r in rows:
        k = r.get("last_active_at") or r.get("updated_at") or r.get("started_at") or ""
        if k >= best:
            best, cur = k, r
    _md = cur.get("metadata") if isinstance(cur.get("metadata"), dict) else {}
    model = cur.get("model") or _md.get("model") or "—"
    tps = 0.0
    if prev is not None and now > prev[1]:
        tps = max(0.0, (tot_tok - prev[0]) / (now - prev[1]))
    line = f"\U0001F99E {len(rows)} sessions · {tot_tok:,} tokens · ${tot_cost:,.4f} · {model} · {tps:,.0f} tok/s"
    return line, (tot_tok, now)


def _status_live() -> None:
    """clawmetry status --live — a refreshing one-line terminal status bar
    (sessions · tokens · cost · model · live tokens/sec), read from the running
    daemon's local store via the read-only proxy. Ctrl-C to exit."""
    import sys as _sys
    import time as _t
    from clawmetry.local_store import get_store
    try:
        store = get_store(read_only=True)
    except Exception as exc:
        print(f"  Cannot open the local store (is the sync daemon running?): {exc}")
        return
    print("ClawMetry live  ·  Ctrl-C to exit\n")
    prev = None
    try:
        while True:
            try:
                rows = store.query_sessions_table(limit=300) or []
            except Exception:
                rows = []
            line, prev = _status_live_line(rows, prev, _t.time())
            _sys.stdout.write("\r\033[2K" + line)
            _sys.stdout.flush()
            _t.sleep(2)
    except KeyboardInterrupt:
        _sys.stdout.write("\n")
        _sys.stdout.flush()


def _cmd_status(args) -> None:
    """clawmetry status — show local sync status."""
    if getattr(args, "live", False):
        _status_live()
        return
    import platform
    from clawmetry.sync import STATE_FILE, LOG_FILE

    print("ClawMetry Status\n" + "─" * 40)

    # Installed version
    try:
        import importlib.metadata as _md
        _cm_ver = _md.version("clawmetry")
    except Exception:
        _cm_ver = ""
    if _cm_ver:
        print(f"  Version:     {_cm_ver}")

    print("  Cloud sync:  ○  Local-only (no cloud account)")

    # Sync state
    if STATE_FILE.exists():
        try:
            import json

            st = json.loads(STATE_FILE.read_text())
            print(f"  Last sync:   {(st.get('last_sync') or '?')[:19]}")
            print(f"  Files seen:  {len(st.get('last_event_ids', {}))}")
        except Exception:
            pass

    print()
    print("  Runtimes:")
    print("    🦞 OpenClaw            ✅ syncing  (local)")

    # Daemon status
    system = platform.system()
    print()
    if system == "Darwin":
        import subprocess

        r = subprocess.run(
            ["launchctl", "list", "com.clawmetry.sync"], capture_output=True, text=True
        )
        if r.returncode == 0:
            print("  Daemon:      ✅  Running (launchd)")
        else:
            print("  Daemon:      ○  Not running")
    elif system == "Linux":
        import subprocess
        import shutil

        running = _is_sync_running()
        _how = ""
        if running and shutil.which("systemctl"):
            for _scope in (["--user"], []):
                try:
                    _a = subprocess.run(
                        ["systemctl", *_scope, "is-active", "clawmetry-sync"],
                        capture_output=True, text=True, timeout=5,
                    )
                    if _a.stdout.strip() == "active":
                        _how = " (systemd)" if _scope == [] else " (systemd --user)"
                        break
                except Exception:
                    pass
            if not _how:
                _how = " (background process)"
        print(
            f"  Daemon:      {'✅  Running' + _how if running else '○  Not running'}"
        )

    if LOG_FILE.exists():
        print(f"  Log:         {LOG_FILE}")
        lines = LOG_FILE.read_text(errors="replace").splitlines()[-3:]
        for ln in lines:
            print(f"    {ln}")


def _cmd_proxy(args) -> None:
    """clawmetry proxy — manage the enforcement proxy."""
    from clawmetry.proxy import (
        ProxyConfig,
        run_proxy,
        stop_proxy,
        proxy_status as _proxy_status,
        PROXY_CONFIG_FILE,
    )

    _is_tty = sys.stdout.isatty()

    def _c(code, text):
        return f"\033[{code}m{text}\033[0m" if _is_tty else text

    def BOLD(t):
        return _c("1", t)

    def GREEN(t):
        return _c("32", t)

    def CYAN(t):
        return _c("36", t)

    def DIM(t):
        return _c("2", t)

    def YELLOW(t):
        return _c("33", t)

    proxy_cmd = getattr(args, "proxy_cmd", None)

    if proxy_cmd == "start":
        config = ProxyConfig.load()

        # Apply CLI overrides
        if args.port is not None:
            config.port = args.port
        if args.host is not None:
            config.host = args.host
        if args.daily_budget is not None:
            config.budget.daily_usd = args.daily_budget
        if args.monthly_budget is not None:
            config.budget.monthly_usd = args.monthly_budget
        if args.no_loop_detection:
            config.loop_detection.enabled = False
        if args.log_requests:
            config.log_requests = True

        config.save()

        print()
        print(f"  {BOLD('🦞 ClawMetry Proxy')}")
        print()
        print(f"  Listening on {CYAN(f'http://{config.host}:{config.port}')}")
        print()
        print(f"  Budget:         {_format_budget(config, GREEN, YELLOW, DIM)}")
        print(
            f"  Loop detection: {GREEN('on') if config.loop_detection.enabled else DIM('off')}"
        )
        print(f"  Routing rules:  {len(config.routing_rules)}")
        print()
        print(f"  {BOLD('To activate, set in your environment:')}")
        print(f"    {CYAN(f'ANTHROPIC_BASE_URL=http://localhost:{config.port}')}")
        print(f"    {DIM('(OpenClaw will route all LLM calls through the proxy)')}")
        print()

        if not args.foreground:
            import subprocess

            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "clawmetry.proxy",
                    "--port",
                    str(config.port),
                    "--host",
                    config.host,
                ],
                stdout=open(str(PROXY_CONFIG_FILE.parent / "proxy.log"), "a"),
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            print(f"  {GREEN('✓')} Proxy started in background (pid {proc.pid})")
            _log_path = PROXY_CONFIG_FILE.parent / "proxy.log"
            print(f"  {DIM(f'Log: {_log_path}')} ")
            print()
        else:
            print("  Running in foreground (Ctrl+C to stop)")
            print()
            run_proxy(config, foreground=True)

    elif proxy_cmd == "stop":
        if stop_proxy():
            print(f"  {GREEN('✓')} Proxy stopped")
        else:
            print(f"  {DIM('Proxy is not running')}")

    elif proxy_cmd == "status":
        status = _proxy_status()
        if getattr(args, "as_json", False):
            import json

            print(json.dumps(status, indent=2))
            return

        if status.get("running"):
            print(f"  Proxy: {GREEN('running')} (pid {status['pid']})")
            try:
                import urllib.request
                import json

                config = ProxyConfig.load()
                url = f"http://{config.host}:{config.port}/proxy/status"
                with urllib.request.urlopen(url, timeout=3) as r:
                    detail = json.loads(r.read())
                print(f"  Uptime:    {_format_uptime(detail.get('uptime_seconds', 0))}")
                print(
                    f"  Requests:  {detail.get('requests_total', 0)} total, {detail.get('requests_blocked', 0)} blocked"
                )
                print(f"  Loops:     {detail.get('loops_detected', 0)} detected")
                b = detail.get("budget", {})
                if b.get("daily_limit", 0) > 0:
                    print(
                        f"  Daily:     ${b['daily_spent']:.2f} / ${b['daily_limit']:.2f}"
                    )
                if b.get("monthly_limit", 0) > 0:
                    print(
                        f"  Monthly:   ${b['monthly_spent']:.2f} / ${b['monthly_limit']:.2f}"
                    )
            except Exception:
                pass
        else:
            print(f"  Proxy: {DIM('not running')}")
            print(f"  Start with: {CYAN('clawmetry proxy start')}")

    elif proxy_cmd == "config":
        config = ProxyConfig.load()
        changed = False

        if args.daily_budget is not None:
            config.budget.daily_usd = args.daily_budget
            changed = True
        if args.monthly_budget is not None:
            config.budget.monthly_usd = args.monthly_budget
            changed = True
        if args.action is not None:
            config.budget.action = args.action
            changed = True
        if args.loop_detection is not None:
            config.loop_detection.enabled = args.loop_detection == "on"
            changed = True

        if changed:
            config.save()
            print(f"  {GREEN('✓')} Config updated")

        print(f"\n  {BOLD('Proxy Configuration')}")
        print(f"  {'─' * 40}")
        print(f"  Port:           {config.port}")
        print(f"  Host:           {config.host}")
        print(
            f"  Daily budget:   {'$' + str(config.budget.daily_usd) if config.budget.daily_usd > 0 else DIM('unlimited')}"
        )
        print(
            f"  Monthly budget: {'$' + str(config.budget.monthly_usd) if config.budget.monthly_usd > 0 else DIM('unlimited')}"
        )
        print(f"  Action:         {config.budget.action}")
        print(
            f"  Loop detection: {GREEN('on') if config.loop_detection.enabled else DIM('off')}"
        )
        print(f"  Routing rules:  {len(config.routing_rules)}")
        print(f"\n  Config file: {DIM(str(PROXY_CONFIG_FILE))}")
        print()

    else:
        print(f"\n  {BOLD('🦞 ClawMetry Proxy')} — enforcement layer for LLM API calls")
        print()
        print(f"  {BOLD('Commands:')}")
        print("    clawmetry proxy start    Start the proxy server")
        print("    clawmetry proxy stop     Stop the proxy server")
        print("    clawmetry proxy status   Show proxy status")
        print("    clawmetry proxy config   View/update proxy config")
        print()
        print(f"  {BOLD('Quick start:')}")
        print("    clawmetry proxy start --daily-budget 10")
        print("    export ANTHROPIC_BASE_URL=http://localhost:4100")
        print()


def _format_budget(config, GREEN, YELLOW, DIM):
    """Format budget display for CLI output."""
    parts = []
    if config.budget.daily_usd > 0:
        parts.append(f"${config.budget.daily_usd:.2f}/day")
    if config.budget.monthly_usd > 0:
        parts.append(f"${config.budget.monthly_usd:.2f}/mo")
    if parts:
        return f"{YELLOW(', '.join(parts))} ({config.budget.action})"
    return DIM("unlimited")


def _format_uptime(seconds):
    """Format uptime in human-readable form."""
    if seconds < 60:
        return f"{seconds:.0f}s"
    if seconds < 3600:
        return f"{seconds / 60:.0f}m"
    if seconds < 86400:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def _cmd_mcp(args) -> None:
    """Start the ClawMetry MCP server on stdio (refs #2859)."""
    from clawmetry.mcp_server import run
    run()


def _cmd_eval(args) -> None:
    """Run a golden eval suite (Phase 2 evals, refs #1619).

    Exit code is 0 on all-pass, 1 on any-fail. The CI integration template
    relies on that — see docs/EVALS_CI_INTEGRATION.md.
    """
    import json as _json
    from clawmetry import eval_suite_runner as esr

    # Phase 3 — regression replay path. Mutually exclusive with --suite
    # (the two flows produce different table shapes; mixing them in one
    # invocation only confuses CI logs).
    if getattr(args, "regression", False):
        _cmd_eval_regression(args)
        return

    if getattr(args, "list_suites", False):
        suites = esr.list_suites()
        if not suites:
            print(
                f"No suites found in {esr.SUITES_DIR}.\n"
                f"Create one (see docs/EVALS_CI_INTEGRATION.md) and try again."
            )
            sys.exit(0)
        print("Available suites:")
        for s in suites:
            print(f"  {s}")
        sys.exit(0)

    suite_arg = getattr(args, "suite", None)
    if not suite_arg:
        print(
            "Error: --suite is required (or pass --list to see what's available).",
            file=sys.stderr,
        )
        sys.exit(2)

    # Watch mode wraps the same single-shot pipeline; --json is honoured
    # on every iteration so the dev loop can be piped into jq.
    def _print_result(run):
        if getattr(args, "as_json", False):
            print(_json.dumps({
                "suite":   run.suite_name,
                "ran_at":  run.ran_at,
                "sha":     run.sha,
                "passed":  run.passed,
                "failed":  run.failed,
                "exit":    run.exit_code,
                "results": [r.to_dict() for r in run.results],
            }, indent=2))
        else:
            print(esr.format_table(run))

    persist = not getattr(args, "no_persist", False)

    if getattr(args, "watch", False):
        try:
            esr.watch_suite(
                suite_arg,
                on_run=_print_result,
                persist=persist,
            )
        except KeyboardInterrupt:
            print("\nWatch stopped.")
            sys.exit(0)
        return

    try:
        suite = esr.load_suite(suite_arg)
    except (FileNotFoundError, ValueError) as e:
        # Keep error one-line and readable (per feedback_simple_ui_for_nontechnical).
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(2)
    run = esr.run_suite(suite, persist=persist)
    _print_result(run)
    sys.exit(run.exit_code)


def _cmd_eval_regression(args) -> None:
    """Phase 3 evals — replay last week's failed sessions against current
    config. MANUAL invocation only: every replay costs API tokens, so the
    runner enforces a hard ceiling (CLAWMETRY_EVALS_REGRESSION_MAX or the
    --limit flag, defaulting to 10).

    Exit code mirrors the eval-suite convention:
        0 → ran cleanly (any mix of improved/same is fine)
        1 → at least one regressed/errored row (signal worth investigating)
    """
    import json as _json
    from clawmetry import eval_regression_replay as err

    # Parse --window into days. Reuse the tiny human-readable parser style
    # from routes/evals.py so flags + URL params behave the same.
    raw = (getattr(args, "window", None) or "7d").strip().lower()
    try:
        if raw.endswith("d"):
            window_days = int(float(raw[:-1]))
        elif raw.endswith("h"):
            window_days = max(1, int(float(raw[:-1]) // 24))
        else:
            window_days = int(float(raw))
    except (TypeError, ValueError):
        window_days = 7
    window_days = max(1, min(90, window_days))

    limit = getattr(args, "limit", None)
    if limit is None:
        limit = err.DEFAULT_REPLAY_BUDGET
    limit = max(1, int(limit))

    if not err.is_enabled():
        print(
            "Regression replay is disabled "
            "(CLAWMETRY_EVALS_REGRESSION_ENABLED=0).",
            file=sys.stderr,
        )
        sys.exit(2)

    print(
        f"Replaying up to {limit} failed session(s) from the last "
        f"{window_days}d... (manual cost-guarded run)",
        flush=True,
    )
    run = err.run_regression(window_days=window_days, limit=limit)

    if getattr(args, "as_json", False):
        print(_json.dumps({
            "ran_at":       run.ran_at,
            "window_days":  run.window_days,
            "tested":       run.tested,
            "improved":     run.improved,
            "regressed":    run.regressed,
            "same":         run.same,
            "errored":      run.errored,
            "results":      [r.to_dict() for r in run.results],
        }, indent=2))
    else:
        if not run.results:
            print("No failed sessions in the window. Nothing to replay.")
        else:
            for r in run.results:
                old_s = "-" if r.original_score is None else f"{r.original_score:.1f}"
                new_s = "-" if r.new_score is None else f"{r.new_score:.1f}"
                print(
                    f"  {r.status.upper():<10} {r.session_id[:24]:<24} "
                    f"{old_s} -> {new_s}  {r.reason[:60]}"
                )
            print()
            print(
                f"{run.improved} improved, {run.regressed} regressed, "
                f"{run.same} same, {run.errored} errored "
                f"({run.tested} tested over last {window_days}d)"
            )
    exit_code = 1 if (run.regressed > 0 or run.errored > 0) else 0
    sys.exit(exit_code)


def _cmd_verify_integrity(args) -> None:
    """clawmetry verify-integrity — walk the hash chain and report validity."""
    from clawmetry.local_store import get_store

    node_id = getattr(args, "node_id", None) or None
    print("ClawMetry Integrity Verify\n" + "─" * 40)

    try:
        store = get_store(read_only=True)
    except Exception as exc:
        print(f"  Error: cannot open local store — {exc}")
        raise SystemExit(1) from exc

    try:
        result = store.verify_integrity(node_id=node_id)
    except Exception as exc:
        print(f"  Error: verification failed — {exc}")
        raise SystemExit(1) from exc

    # When a sync daemon is running, ``get_store(read_only=True)`` returns a
    # proxy that forwards through HTTP. Older daemons (< 0.12.343) do not
    # have ``verify_integrity`` in their method allowlist and return None.
    # Degrade gracefully instead of crashing on ``result["status"]``.
    if result is None:
        print("  Result:      ?  Could not reach the running daemon's verifier.")
        print("               This usually means the daemon is older than the CLI.")
        print("               Restart the sync daemon to pick up the new wheel, then re-run.")
        raise SystemExit(2)

    status = result["status"]
    checked = result["checked"]
    pre_chain = result["pre_chain"]
    scope = result["node_id"]

    print(f"  Scope:       {scope}")
    print(f"  Checked:     {checked} stamped event(s)")
    if pre_chain:
        print(f"  Pre-chain:   {pre_chain} event(s) without hash (before integrity was enabled)")

    if status == "empty":
        print("  Result:      ○  No stamped events found")
        print("               (set CLAWMETRY_INTEGRITY=1 to enable stamping)")
    elif status == "valid":
        print(f"  Result:      ✅  VALID — chain intact across {checked} event(s)")
    else:
        broken_at = result["broken_at"]
        error = result["error"]
        print(f"  Result:      ❌  INVALID — {error}")
        print(f"  First break: {broken_at}")
        raise SystemExit(1)


def main() -> None:
    import argparse
    # --v2 opt-in flag for the React SPA scaffold (see clawmetry/v2/routes.py).
    # Strip it from argv so dashboard.main's argparse doesn't choke on it.
    # Sets the env var that dashboard.py checks at blueprint registration time.
    if "--v2-default" in sys.argv:
        sys.argv = [a for a in sys.argv if a != "--v2-default"]
        os.environ["CLAWMETRY_V2"] = "1"
        os.environ["CLAWMETRY_V2_DEFAULT"] = "1"
        print(
            "v2 at / (default) · v1 at /v1",
            flush=True,
        )
    elif "--v2" in sys.argv:
        sys.argv = [a for a in sys.argv if a != "--v2"]
        os.environ["CLAWMETRY_V2"] = "1"
        print(
            "v2 preview at http://localhost:8900/v2 · back to v1 at /",
            flush=True,
        )
    # --otel-export <url>: stream agent traces as OpenTelemetry GenAI spans to
    # any OTLP/HTTP collector (Datadog, Grafana, Honeycomb, your own).
    # Sets the env var clawmetry/otel_exporter.py reads at boot. Strip from argv
    # so dashboard.main's argparse doesn't choke on it. Accepts both
    # `--otel-export URL` and `--otel-export=URL`.
    _otel_ep = None
    for _i, _a in enumerate(list(sys.argv)):
        if _a == "--otel-export" and _i + 1 < len(sys.argv):
            _otel_ep = sys.argv[_i + 1]
            del sys.argv[_i:_i + 2]
            break
        if _a.startswith("--otel-export="):
            _otel_ep = _a.split("=", 1)[1]
            sys.argv.remove(_a)
            break
    if _otel_ep:
        os.environ["CLAWMETRY_OTEL_EXPORT_ENDPOINT"] = _otel_ep
        print(f"OpenTelemetry export ON → {_otel_ep} (GenAI semconv)", flush=True)
    # Tag this process as the dashboard BEFORE importing dashboard, so every
    # get_store() in dashboard.py (module-level + handlers) is barred from the
    # DuckDB writer — only the sync daemon writes. Set before the import or a
    # module-level open would race in before the gate is active. The daemon
    # (-m clawmetry.sync) never takes this path and calls mark_writer_owner(),
    # which overrides the gate.
    os.environ["CLAWMETRY_ROLE"] = "dashboard"
    from dashboard import main as dashboard_main

    # Windows: protect against closed/detached stdout/stderr before any library
    # (argparse colour detection, click._winconsole) calls fileno() on them.
    #
    # Scenarios that close standard handles:
    #   - pythonw.exe: GUI launcher; no console attached at all
    #   - Start-Process / Task Scheduler: CreateProcess with no console
    #   - Any launcher that closes handles before exec
    #
    # click._winconsole._is_console() calls f.fileno() → ValueError when closed.
    # NO_COLOR suppresses argparse / click colour paths (Python 3.14+).
    # We *also* replace closed handles with devnull sinks so later code is safe.
    if sys.platform == "win32":
        import io as _io

        os.environ.setdefault("NO_COLOR", "1")
        for _attr in ("stdout", "stderr"):
            _stream = getattr(sys, _attr, None)
            if _stream is None:
                try:
                    setattr(sys, _attr, open(os.devnull, "w", encoding="utf-8"))
                except OSError:
                    setattr(sys, _attr, _io.StringIO())
                continue
            try:
                _stream.fileno()
            except (AttributeError, ValueError, OSError):
                try:
                    setattr(sys, _attr, open(os.devnull, "w", encoding="utf-8"))
                except OSError:
                    setattr(sys, _attr, _io.StringIO())

    parser = argparse.ArgumentParser(prog="clawmetry", add_help=False)
    parser.add_argument(
        "--openclaw-dir",
        type=str,
        help="OpenClaw config directory (default: ~/.openclaw). Env: CLAWMETRY_OPENCLAW_DIR",
    )
    sub = parser.add_subparsers(dest="cmd")

    # sync — start the deferred sync daemon (for nodes connected with default deferred-sync behavior)
    p_sync = sub.add_parser(
        "sync", help="Start the sync daemon (local ingest)"
    )
    p_sync.add_argument(
        "--foreground", action="store_true", help="Run daemon in foreground"
    )
    p_sync.add_argument(
        "--restart", action="store_true",
        help="Restart the running daemon (bounces launchd/systemd; safe, no SIGKILL)",
    )

    # status
    p_status = sub.add_parser("status", help="Show local sync status")
    p_status.add_argument("--show-key", action="store_true", help="Reveal secret key")
    p_status.add_argument("--live", action="store_true", help="Live one-line status bar (sessions · tokens · cost · model · tok/s); Ctrl-C to exit")

    # proxy
    p_proxy = sub.add_parser(
        "proxy", help="Local enforcement proxy (budget, loops, routing)"
    )
    proxy_sub = p_proxy.add_subparsers(dest="proxy_cmd")

    p_proxy_start = proxy_sub.add_parser("start", help="Start the proxy server")
    p_proxy_start.add_argument("--port", type=int, help="Port (default: 4100)")
    p_proxy_start.add_argument(
        "--host", default=None, help="Bind host (default: 127.0.0.1)"
    )
    p_proxy_start.add_argument(
        "--foreground", action="store_true", help="Run in foreground"
    )
    p_proxy_start.add_argument(
        "--daily-budget", type=float, metavar="USD", help="Daily budget limit in USD"
    )
    p_proxy_start.add_argument(
        "--monthly-budget",
        type=float,
        metavar="USD",
        help="Monthly budget limit in USD",
    )
    p_proxy_start.add_argument(
        "--no-loop-detection", action="store_true", help="Disable loop detection"
    )
    p_proxy_start.add_argument(
        "--log-requests", action="store_true", help="Log all proxied requests"
    )

    proxy_sub.add_parser("stop", help="Stop the proxy server")

    p_proxy_status = proxy_sub.add_parser("status", help="Show proxy status")
    p_proxy_status.add_argument(
        "--json", action="store_true", dest="as_json", help="Output as JSON"
    )

    p_proxy_config = proxy_sub.add_parser("config", help="Show or update proxy config")
    p_proxy_config.add_argument(
        "--daily-budget", type=float, metavar="USD", help="Set daily budget"
    )
    p_proxy_config.add_argument(
        "--monthly-budget", type=float, metavar="USD", help="Set monthly budget"
    )
    p_proxy_config.add_argument(
        "--action", choices=["block", "warn", "downgrade"], help="Budget action"
    )
    p_proxy_config.add_argument(
        "--loop-detection", choices=["on", "off"], help="Toggle loop detection"
    )

    # eval — run a golden test suite (Phase 2 evals, refs #1619)
    p_eval = sub.add_parser(
        "eval",
        help="Run a golden eval suite (YAML in ~/.clawmetry/evals/)",
    )
    p_eval.add_argument(
        "--suite",
        metavar="NAME_OR_PATH",
        help="Suite name (e.g. customer_support) or absolute path to a YAML file",
    )
    p_eval.add_argument(
        "--list",
        action="store_true",
        dest="list_suites",
        help="List available suites and exit",
    )
    p_eval.add_argument(
        "--watch",
        action="store_true",
        help="Re-run on every change to the suite file (dev loop)",
    )
    p_eval.add_argument(
        "--no-persist",
        action="store_true",
        dest="no_persist",
        help="Do not write results to DuckDB (useful for dry runs)",
    )
    p_eval.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON instead of the table",
    )
    # Phase 3 (refs #1619) — regression replay of last week's failed sessions.
    # MANUAL invocation only by design (no cron): replay costs API tokens, so
    # the user opts in every time. ``--regression`` is mutually-exclusive with
    # ``--suite`` at the handler level.
    p_eval.add_argument(
        "--regression",
        action="store_true",
        dest="regression",
        help=(
            "Replay last week's failed sessions against the current "
            "config (manual cost-guarded; see --window / --limit)"
        ),
    )
    p_eval.add_argument(
        "--window",
        metavar="DURATION",
        default="7d",
        help="Lookback window for --regression (e.g. 7d, 14d; default 7d)",
    )
    p_eval.add_argument(
        "--limit",
        type=int,
        default=None,
        help=(
            "Hard ceiling on replays per --regression invocation "
            "(default: CLAWMETRY_EVALS_REGRESSION_MAX or 10)"
        ),
    )

    # verify-integrity — walk hash chain and report validity (Issue #2200)
    p_verify = sub.add_parser(
        "verify-integrity",
        help="Verify the tamper-evident hash chain for local events",
    )
    p_verify.add_argument(
        "--node-id",
        dest="node_id",
        default=None,
        help="Limit verification to a single node (default: all nodes)",
    )

    # Parse just the first token to decide if it's a sub-command or dashboard flag
    _subcmds = (
        "sync",
        "status",
        "proxy",
        "eval",
        "mcp",
        "uninstall",
        "verify-integrity",
    )
    if len(sys.argv) > 1 and sys.argv[1] in _subcmds:
        args = parser.parse_args()
        # Issue #322: Set OpenClaw config directory from CLI flag
        if getattr(args, "openclaw_dir", None):
            os.environ["CLAWMETRY_OPENCLAW_DIR"] = os.path.expanduser(args.openclaw_dir)

        if args.cmd == "sync":
            _cmd_sync(args)
        elif args.cmd == "status":
            _cmd_status(args)
        elif args.cmd == "proxy":
            _cmd_proxy(args)
        elif args.cmd == "eval":
            _cmd_eval(args)
        elif args.cmd == "mcp":
            _cmd_mcp(args)
        elif args.cmd == "uninstall":
            _cmd_uninstall()
        elif args.cmd == "verify-integrity":
            _cmd_verify_integrity(args)
    else:
        # Fall through to dashboard (handles --host, --port, --version, start, stop, etc.)
        # Tag this process as the dashboard so local_store.get_store() never
        # opens the DuckDB writer here — only the sync daemon writes. The
        # daemon (-m clawmetry.sync) doesn't take this path, and even if it
        # inherited the env it calls mark_writer_owner() which overrides.
        os.environ["CLAWMETRY_ROLE"] = "dashboard"
        dashboard_main()


if __name__ == "__main__":
    main()
