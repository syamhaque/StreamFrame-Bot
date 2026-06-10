#!/usr/bin/env python3
"""StreamFrame Bot — automatically watches Warframe Twitch drops streams on macOS."""

import argparse
import csv
import io
import json
import logging
import os
import re
import ssl
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.error import URLError
from urllib.request import Request, urlopen

# Data source: the same Google Sheets CSV that streamframe.fyi reads
CSV_URL = (
    "https://docs.google.com/spreadsheets/d/e/"
    "2PACX-1vQcJWZc9LXpAjKWbMNFrI7Gbry3GfkfsK55k8Mp3EW65rIJhAZZG0W9WGwgrSwAB5J8iaVTeKFWh2Or"
    "/pub?output=csv"
)

# Twitch GQL — same endpoint the website uses
TWITCH_GQL_URL = "https://gql.twitch.tv/gql"
TWITCH_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"

_BOT_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(_BOT_DIR, "state.json")
PLIST_LABEL = "com.streamframe.bot"
PLIST_PATH = os.path.expanduser(f"~/Library/LaunchAgents/{PLIST_LABEL}.plist")
SUDOERS_FILE = "/etc/sudoers.d/streamframe-bot"

WAKE_ADVANCE_MINS = 3   # wake this many minutes before a stream starts

CHECK_INTERVAL = 300  # seconds between CSV polls and inventory checks (5 min)

log = logging.getLogger("streamframe")

# Holds the caffeinate subprocess while streams are open (prevents sleep)
_caffeinate_proc: subprocess.Popen | None = None


# ── Logging ───────────────────────────────────────────────────────────────────

def setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(os.path.join(_BOT_DIR, "bot.log")),
        ],
    )


# ── Notifications ─────────────────────────────────────────────────────────────

def notify(title: str, message: str) -> None:
    """Send a macOS notification. Fails silently if osascript is unavailable."""
    script = (
        f'display notification "{message}" '
        f'with title "StreamFrame Bot" '
        f'subtitle "{title}" '
        f'sound name "Submarine"'
    )
    subprocess.run(["osascript", "-e", script], capture_output=True)


# ── SSL / HTTP helpers ────────────────────────────────────────────────────────

def _ssl_context() -> ssl.SSLContext:
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


# ── CSV parsing ───────────────────────────────────────────────────────────────

def fetch_streams() -> list[dict]:
    req = Request(CSV_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(req, timeout=30, context=_ssl_context()) as r:
        return list(csv.DictReader(io.StringIO(r.read().decode("utf-8"))))


def parse_drop_times(description: str) -> list[int]:
    """Return sorted list of drop milestone times in minutes, e.g. [30, 60, 90]."""
    return sorted(
        int(m) for m in re.findall(r"Drop\s*\d*\s*@\s*(\d+)\s*mins?", description, re.I)
    )


def stream_key(stream: dict) -> str:
    return f"{stream['Subject']}|{stream['Start Date']}|{stream['Start Time']}"


# ── State ─────────────────────────────────────────────────────────────────────

def load_state() -> dict:
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


# ── Sleep prevention (caffeinate) ────────────────────────────────────────────

def _start_caffeinate() -> None:
    """Prevent idle sleep while streams are open so Twitch drops keep accumulating."""
    global _caffeinate_proc
    if _caffeinate_proc is None or _caffeinate_proc.poll() is not None:
        # -i = prevent idle sleep, -s = prevent sleep on AC power
        _caffeinate_proc = subprocess.Popen(["caffeinate", "-is"])
        log.info("Sleep prevention active (caffeinate running)")


def _stop_caffeinate() -> None:
    """Allow sleep again once no streams are being watched."""
    global _caffeinate_proc
    if _caffeinate_proc and _caffeinate_proc.poll() is None:
        _caffeinate_proc.terminate()
        _caffeinate_proc = None
        log.info("Sleep prevention stopped (no active streams)")


# ── launchd service install / uninstall ───────────────────────────────────────

def _install_service() -> None:
    python = sys.executable
    bot = os.path.abspath(__file__)
    log_file = os.path.join(_BOT_DIR, "bot.log")
    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{PLIST_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{python}</string>
        <string>{bot}</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>{log_file}</string>
    <key>StandardErrorPath</key>
    <string>{log_file}</string>
    <key>WorkingDirectory</key>
    <string>{os.path.dirname(bot)}</string>
</dict>
</plist>
"""
    os.makedirs(os.path.dirname(PLIST_PATH), exist_ok=True)
    with open(PLIST_PATH, "w") as f:
        f.write(plist)

    result = subprocess.run(["launchctl", "load", PLIST_PATH], capture_output=True, text=True)
    if result.returncode == 0:
        print(f"Service installed and started.")
        print(f"  Plist: {PLIST_PATH}")
        print(f"  Logs:  {log_file}")
        print(f"  The bot will now start automatically at login.")
    else:
        print(f"Plist written to {PLIST_PATH} but launchctl load failed:")
        print(result.stderr or result.stdout)
        print("Try running manually: launchctl load", PLIST_PATH)


def _uninstall_service() -> None:
    if not os.path.exists(PLIST_PATH):
        print(f"No service found at {PLIST_PATH}")
        return
    subprocess.run(["launchctl", "unload", PLIST_PATH], capture_output=True)
    os.remove(PLIST_PATH)
    print("Service removed. The bot will no longer start at login.")


# ── Scheduled wake via pmset ──────────────────────────────────────────────────

def _setup_wake_sudo() -> None:
    """
    Grant the bot permission to schedule wake events without a password prompt.
    Writes a sudoers rule then verifies it works.
    """
    import getpass
    user = getpass.getuser()
    rule = f"{user} ALL=(ALL) NOPASSWD: /usr/bin/pmset\n"

    print("This writes a sudoers rule so the bot can schedule wake events automatically.")
    print(f"  File: {SUDOERS_FILE}")
    print(f"  Rule: {rule.strip()}")
    print()

    result = subprocess.run(
        ["sudo", "tee", SUDOERS_FILE],
        input=rule.encode(),
        capture_output=True,
    )
    if result.returncode != 0:
        print("Failed to write sudoers rule:")
        print(result.stderr.decode())
        return

    # Lock down permissions (sudoers files must be 0440)
    subprocess.run(["sudo", "chmod", "0440", SUDOERS_FILE], check=True)

    # Verify it works
    test = subprocess.run(
        ["sudo", "-n", "pmset", "-g", "sched"],
        capture_output=True, text=True,
    )
    if test.returncode == 0:
        print("Done! The bot can now schedule wake events without a password.")
    else:
        print("Sudoers rule written but verification failed — check /etc/sudoers.d/streamframe-bot")


def _schedule_wake(wake_at: datetime, title: str) -> bool:
    """
    Ask macOS to wake from sleep at wake_at (UTC datetime).
    Uses `sudo -n pmset schedule wake` — requires the sudoers rule from --setup-wake.
    Returns True on success.
    """
    local_str = wake_at.astimezone().strftime("%m/%d/%Y %H:%M:%S")
    result = subprocess.run(
        ["sudo", "-n", "pmset", "schedule", "wake", local_str],
        capture_output=True, text=True,
    )
    if result.returncode == 0:
        log.info(f"Wake scheduled at {local_str} (local) for '{title}'")
        return True
    else:
        err = result.stderr.strip()
        if "sudo" in err.lower() or "password" in err.lower():
            log.warning(
                "Cannot schedule wake — run `python3 bot.py --setup-wake` once to enable this"
            )
        else:
            log.debug(f"pmset schedule failed: {err}")
        return False


def _ensure_wake_scheduled(streams: list[dict], state: dict, now: datetime) -> None:
    """
    For each upcoming stream with timed drops starting in the next 24 hours,
    schedule a macOS wake event WAKE_ADVANCE_MINS before it starts.
    Tracks which streams have had wakes scheduled in the state file.
    """
    for stream in streams:
        try:
            start = datetime.fromisoformat(
                f"{stream['Start Date']}T{stream['Start Time']}:00+00:00"
            )
        except (ValueError, KeyError):
            continue

        if not parse_drop_times(stream.get("Description", "")):
            continue

        time_until = start - now
        # Only schedule for streams starting in the future but within 24 hours
        if not (timedelta(minutes=WAKE_ADVANCE_MINS) < time_until <= timedelta(hours=24)):
            continue

        wake_key = f"wake_scheduled:{stream_key(stream)}"
        if wake_key in state:
            continue  # already scheduled

        wake_at = start - timedelta(minutes=WAKE_ADVANCE_MINS)
        if _schedule_wake(wake_at, stream["Subject"]):
            state[wake_key] = {"title": stream["Subject"], "wake_at": wake_at.isoformat()}
            save_state(state)

    # Purge stale wake entries for streams that are now in the past
    stale = [k for k, v in state.items()
             if k.startswith("wake_scheduled:")
             and datetime.fromisoformat(v["wake_at"]) < now - timedelta(hours=1)]
    for k in stale:
        del state[k]
    if stale:
        save_state(state)


# ── Browser control (macOS / Chrome via AppleScript) ─────────────────────────

def open_url_in_chrome(url: str) -> None:
    log.info(f"Opening in new window: {url}")
    script = f"""
    tell application "Google Chrome"
        set w to make new window
        set URL of active tab of w to "{url}"
    end tell
    """
    result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    if result.returncode != 0:
        log.warning(f"AppleScript failed: {result.stderr.strip()}")
        log.info("Falling back to Chrome --new-window")
        subprocess.Popen(
            ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "--new-window", url]
        )


def close_chrome_tab(url: str) -> None:
    """Close every Chrome tab whose URL contains the Twitch channel path."""
    fragment = re.sub(r"https?://(www\.)?", "", url).rstrip("/")
    script = f"""
    tell application "Google Chrome"
        repeat with w in windows
            set ts to tabs of w
            repeat with i from (count ts) to 1 by -1
                if URL of (item i of ts) contains "{fragment}" then
                    close (item i of ts)
                end if
            end repeat
        end repeat
    end tell
    """
    result = subprocess.run(["osascript", "-e", script], capture_output=True)
    if result.returncode == 0:
        log.info(f"Closed Chrome tab for: {url}")
    else:
        log.warning(
            f"AppleScript close failed (Chrome may not be open): "
            f"{result.stderr.decode().strip()}"
        )


# ── Twitch inventory check via GQL ────────────────────────────────────────────

def _get_twitch_auth_token() -> str | None:
    """
    Extract the Twitch auth-token cookie directly from Chrome's cookie store.
    No separate login or browser session needed — uses your existing Chrome session.
    Requires: pip install browser-cookie3
    """
    try:
        import browser_cookie3
        for cookie in browser_cookie3.chrome(domain_name=".twitch.tv"):
            if cookie.name == "auth-token":
                log.debug("Found Twitch auth-token in Chrome cookies")
                return cookie.value
        log.debug("auth-token cookie not found in Chrome — are you logged into Twitch in Chrome?")
    except ImportError:
        log.debug("browser-cookie3 not installed — skipping inventory check (pip install browser-cookie3)")
    except Exception as e:
        log.debug(f"Could not read Chrome cookies: {e}")
    return None


# GraphQL query to list in-progress drop campaigns and their watch progress
_DROPS_QUERY = """
{
  currentUser {
    inventory {
      dropCampaignsInProgress {
        id
        name
        timeBasedDrops {
          requiredMinutesWatched
          self {
            currentMinutesWatched
            isClaimed
          }
        }
      }
    }
  }
}
"""


def get_drop_status() -> tuple[int, list[str]] | None:
    """
    Query Twitch's GQL API for current drop progress.

    Returns (remaining_minutes, claimable_drop_names), where:
      remaining_minutes  — minutes still needed to earn all in-progress drops (0 = all earned)
      claimable_drop_names — drops that are fully earned but not yet claimed

    Returns None if the check could not be performed.
    """
    token = _get_twitch_auth_token()
    if not token:
        return None

    try:
        import requests
    except ImportError:
        log.debug("requests not installed — skipping GQL check (pip install requests)")
        return None

    try:
        import certifi
        verify = certifi.where()
    except ImportError:
        verify = True

    try:
        resp = requests.post(
            TWITCH_GQL_URL,
            json=[{"query": _DROPS_QUERY}],
            headers={
                "Client-Id": TWITCH_CLIENT_ID,
                "Authorization": f"OAuth {token}",
                "Content-Type": "application/json",
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
            },
            timeout=15,
            verify=verify,
        )
        resp.raise_for_status()
        data = resp.json()

        campaigns = (
            data[0]
            .get("data", {})
            .get("currentUser", {})
            .get("inventory", {})
            .get("dropCampaignsInProgress", [])
        ) or []

        max_remaining = 0
        claimable = []

        for campaign in campaigns:
            for drop in campaign.get("timeBasedDrops") or []:
                s = drop.get("self") or {}
                watched = s.get("currentMinutesWatched", 0)
                required = drop.get("requiredMinutesWatched", 0)
                is_claimed = s.get("isClaimed", False)

                if is_claimed:
                    continue

                remaining = max(0, required - watched)
                if remaining == 0:
                    claimable.append(drop.get("name") or campaign.get("name") or "Drop")
                else:
                    log.info(
                        f"Inventory [{campaign['name']}]: "
                        f"{watched}/{required} min watched — {remaining} min remaining"
                    )
                    max_remaining = max(max_remaining, remaining)

        return (max_remaining, claimable)

    except Exception as e:
        log.warning(f"GQL inventory check failed: {e}")
        return None


# ── Core bot loop ─────────────────────────────────────────────────────────────

def run_bot(dry_run: bool = False, once: bool = False) -> None:
    state = load_state()
    consecutive_fetch_errors = 0

    log.info("Bot running. Press Ctrl-C to stop.")

    while True:
        now = datetime.now(timezone.utc)

        # ── Fetch schedule ─────────────────────────────────────────────────────
        try:
            streams = fetch_streams()
            log.debug(f"Fetched {len(streams)} streams from schedule")
            if consecutive_fetch_errors > 0:
                consecutive_fetch_errors = 0
        except URLError as e:
            consecutive_fetch_errors += 1
            log.error(f"Failed to fetch schedule: {e}")
            if consecutive_fetch_errors == 3:
                notify("Error", "Failed to fetch stream schedule 3 times in a row")
            if once:
                return
            time.sleep(CHECK_INTERVAL)
            continue

        # ── Schedule wake events for upcoming streams ──────────────────────────
        if not dry_run:
            _ensure_wake_scheduled(streams, state, now)

        # ── Open new live streams ──────────────────────────────────────────────
        for stream in streams:
            try:
                start = datetime.fromisoformat(
                    f"{stream['Start Date']}T{stream['Start Time']}:00+00:00"
                )
                stream_end = datetime.fromisoformat(
                    f"{stream['End Date']}T{stream['End Time']}:00+00:00"
                )
            except (ValueError, KeyError):
                continue

            drop_times = parse_drop_times(stream.get("Description", ""))
            if not drop_times:
                continue

            key = stream_key(stream)
            url = stream["Location"]
            fallback_close_at = start + timedelta(minutes=max(drop_times) * 2)

            if start <= now < fallback_close_at and key not in state:
                log.info(
                    f"LIVE: '{stream['Subject']}'"
                    f" | drops at {drop_times} mins"
                    f" | {url}"
                )
                if not dry_run:
                    open_url_in_chrome(url)
                    _start_caffeinate()
                    notify("Stream Opened", f"{stream['Subject']} — watching for drops")

                    # Set initial close_at from GQL remaining time; fall back to 2x formula
                    status = get_drop_status()
                    if status is not None:
                        remaining, claimable = status
                        if remaining > 0:
                            close_at = min(now + timedelta(minutes=remaining), fallback_close_at)
                            log.info(f"GQL: {remaining} min remaining — closing at {close_at.strftime('%H:%M')} UTC")
                        else:
                            close_at = now + timedelta(minutes=1)  # drops already done, close soon
                    else:
                        close_at = fallback_close_at
                        log.info(f"GQL unavailable — falling back to {close_at.strftime('%H:%M')} UTC")

                    state[key] = {
                        "title": stream["Subject"],
                        "url": url,
                        "opened_at": now.isoformat(),
                        "close_at": close_at.isoformat(),
                        "fallback_close_at": fallback_close_at.isoformat(),
                        "stream_end": stream_end.isoformat(),
                        "drop_times": drop_times,
                        "notified_claimable": [],
                    }
                    save_state(state)
                else:
                    log.info("[DRY RUN] Would open stream and track it")

        # ── Update in-progress streams via GQL ────────────────────────────────
        for key in list(state):
            entry = state[key]
            # Skip wake-schedule tracking entries
            if key.startswith("wake_scheduled:"):
                continue

            now = datetime.now(timezone.utc)
            close_at = datetime.fromisoformat(entry["close_at"])
            fallback_close_at = datetime.fromisoformat(
                entry.get("fallback_close_at", entry["close_at"])
            )

            # Hard cap: close if fallback window elapsed regardless of GQL
            if now >= fallback_close_at:
                log.info(f"Fallback close time reached for '{entry['title']}' — closing")
                if not dry_run:
                    close_chrome_tab(entry["url"])
                del state[key]
                save_state(state)
                continue

            if dry_run:
                continue

            status = get_drop_status()
            if status is not None:
                remaining, claimable = status

                # Notify for newly claimable drops
                already_notified = entry.get("notified_claimable", [])
                for drop_name in claimable:
                    if drop_name not in already_notified:
                        log.info(f"Drop ready to claim: {drop_name}")
                        notify("Claim Your Drop!", drop_name)
                        already_notified.append(drop_name)
                entry["notified_claimable"] = already_notified

                if remaining == 0:
                    log.info(f"All drops earned for '{entry['title']}' — closing")
                    close_chrome_tab(entry["url"])
                    del state[key]
                    save_state(state)
                    if not state:
                        _stop_caffeinate()
                    continue

                # Drops still in progress — check whether the stream has ended
                stream_end = datetime.fromisoformat(entry["stream_end"])
                if now >= stream_end:
                    if "post_end_close_at" not in entry:
                        # First check after stream's scheduled end — grant remaining * 2 grace period
                        post_end_close_at = now + timedelta(minutes=remaining * 2)
                        entry["post_end_close_at"] = post_end_close_at.isoformat()
                        # Extend the fallback cap so it doesn't fire before the grace period
                        entry["fallback_close_at"] = max(
                            fallback_close_at, post_end_close_at
                        ).isoformat()
                        log.info(
                            f"Stream ended with {remaining} min remaining for '{entry['title']}'"
                            f" — waiting until {post_end_close_at.strftime('%H:%M')} UTC"
                        )
                        save_state(state)
                    else:
                        post_end_close_at = datetime.fromisoformat(entry["post_end_close_at"])
                        if now >= post_end_close_at:
                            log.warning(
                                f"Grace period expired — drops not completed for '{entry['title']}'"
                            )
                            notify(
                                "Drops Incomplete",
                                f"{entry['title']} ended before all drops were earned",
                            )
                            close_chrome_tab(entry["url"])
                            del state[key]
                            save_state(state)
                            if not [v for k, v in state.items() if not k.startswith("wake_scheduled:")]:
                                _stop_caffeinate()
                            continue
                    # Don't update close_at dynamically once the stream has ended —
                    # the post_end_close_at is the real deadline now
                else:
                    # Stream still live — update close_at based on remaining watch time
                    new_close_at = min(now + timedelta(minutes=remaining), fallback_close_at)
                    if new_close_at != close_at:
                        log.info(
                            f"'{entry['title']}': {remaining} min remaining"
                            f" — updated close to {new_close_at.strftime('%H:%M')} UTC"
                        )
                        entry["close_at"] = new_close_at.isoformat()
                        save_state(state)

            elif now >= close_at:
                # GQL unavailable and current close_at elapsed — close
                log.info(f"Watch time elapsed for '{entry['title']}' — closing")
                close_chrome_tab(entry["url"])
                del state[key]
                save_state(state)

        # ── Stop caffeinate if nothing is being watched ────────────────────────
        active = [v for k, v in state.items() if not k.startswith("wake_scheduled:")]
        if not active and not dry_run:
            _stop_caffeinate()

        watching = [v["title"] for v in active]
        log.info(f"Watching: {watching}" if watching else "Not watching anything currently")

        if once:
            return

        log.info(f"Next check in {CHECK_INTERVAL}s (Ctrl-C to stop)")
        time.sleep(CHECK_INTERVAL)


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    ap = argparse.ArgumentParser(
        description="StreamFrame drops bot — auto-watches Warframe Twitch streams for drops",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python3 bot.py               # run continuously
  python3 bot.py --once        # check once and exit (good for testing)
  python3 bot.py --dry-run     # see what would be opened without touching Chrome
  python3 bot.py -v            # verbose/debug output

Dependencies (all optional — core timing works with stdlib only):
  pip install browser-cookie3 requests certifi
  - browser-cookie3: reads your Twitch login from Chrome for inventory checks
  - requests: makes the Twitch GQL API call for inventory checks
  - certifi: SSL certificates for macOS Python
""",
    )
    ap.add_argument("--install", action="store_true", help="Install as a login service (runs automatically, survives reboots)")
    ap.add_argument("--uninstall", action="store_true", help="Remove the login service")
    ap.add_argument("--setup-wake", action="store_true", help="One-time setup: allow the bot to schedule wake-from-sleep events")
    ap.add_argument("--dry-run", action="store_true", help="Print actions without opening/closing Chrome tabs")
    ap.add_argument("--once", action="store_true", help="Run one check cycle and exit")
    ap.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")
    args = ap.parse_args()

    if args.install:
        _install_service()
        return
    if args.uninstall:
        _uninstall_service()
        return
    if args.setup_wake:
        _setup_wake_sudo()
        return

    setup_logging(args.verbose)
    run_bot(dry_run=args.dry_run, once=args.once)


if __name__ == "__main__":
    main()
