# StreamFrame Bot

A macOS bot that automatically watches Warframe Twitch drop streams so you can earn drops hands-free. It opens each stream in Chrome when it goes live, keeps the laptop awake while watching, closes the stream once all drops have been earned, and sends native macOS notifications throughout.

## How it works

### Finding streams

Every 5 minutes the bot fetches the same stream schedule that [streamframe.fyi](https://streamframe.fyi) uses — a publicly available Google Sheets CSV. It looks for streams whose description contains timed drops in the format `Drop @ 30 mins`, `Drop 1 @ 60 mins`, etc. Streams without timed drops (e.g. TennoCon panels) are ignored.

### Watching a stream

When a stream with timed drops goes live, the bot opens the Twitch URL in a **dedicated Chrome window** (not a tab in an existing window, to prevent Chrome from throttling the stream).

The watch duration is driven by live drop progress rather than a fixed timer:

1. When the stream opens, the bot queries Twitch's API to get the actual remaining watch time and sets a deadline accordingly.
2. Every 5 minutes, it re-queries and updates the deadline based on how many minutes are still needed.
3. When the API reports zero minutes remaining, the stream closes immediately.

If the API is unavailable, the bot falls back to keeping the stream open for **2× the longest drop milestone** (e.g. drops at 30/60/90 minutes → 180 minute fallback window).

### Closing

When all drops are earned the bot closes the Chrome window it opened. It matches windows by Twitch channel URL, so all other Chrome windows — including any you opened yourself — are left untouched.

### Stream ends before drops complete

If the stream's scheduled end time passes while drops are still in progress, the bot enters a grace period of **2× the remaining watch time** to allow for streams that run over. For example, if the stream ends at 21:00 with 15 minutes of drops still needed, the bot waits until 21:30. If drops still haven't completed by then, it sends a notification, closes the stream, and gives up.

---

## Handling sleep

The bot uses two mechanisms to handle the laptop going to sleep.

### Staying awake during a stream (caffeinate)

Whenever a stream is open, the bot runs macOS's built-in `caffeinate` utility in the background. This prevents the laptop from going to idle sleep or sleep on AC power for the duration of the stream. Once the stream closes and no others are active, `caffeinate` stops and normal sleep behavior resumes.

### Waking up before a stream starts (pmset)

If the laptop is already asleep when a stream is about to start, `caffeinate` can't help — the machine needs to wake up first. The bot handles this by scheduling a macOS wake event via `pmset schedule wake` for 3 minutes before each upcoming stream (within the next 24 hours). When the scheduled time arrives, macOS wakes the laptop, the bot's background service detects the live stream, opens Chrome, and `caffeinate` takes over to keep it awake.

This requires a one-time setup step so `pmset` can run without prompting for a password (see setup below).

---

## Notifications

The bot sends native macOS Notification Center banners (via `osascript`) for the following events:

| Event | Notification |
|---|---|
| A stream is opened | `Stream Opened — <stream name>` |
| A drop is ready to claim | `Claim Your Drop! — <drop name>` |
| A stream ended before drops completed | `Drops Incomplete — <stream name> ended before all drops were earned` |
| Schedule fetch fails 3 times in a row | `Error — Failed to fetch stream schedule` |

Notifications appear in the top-right corner of your screen and in Notification Center. If they aren't showing up, check **System Settings → Notifications → Script Editor** and make sure alerts or banners are enabled.

---

## Requirements

- macOS
- Python 3.9+
- Google Chrome
- Your Twitch account linked to your Warframe account at [warframe.com/user](https://www.warframe.com/user)
- Logged into Twitch in Chrome (required for drop progress tracking)

Install dependencies:

```bash
pip install browser-cookie3 requests certifi
```

---

## Setup

### 1. Install dependencies

```bash
pip install browser-cookie3 requests certifi
```

### 2. Install as a background service

This registers the bot with macOS's `launchd` so it starts automatically at login and restarts itself if it ever crashes:

```bash
python3 bot.py --install
```

### 3. Enable wake-from-sleep (optional but recommended)

This is a one-time step that allows the bot to schedule wake events without needing your password each time:

```bash
python3 bot.py --setup-wake
```

You will be prompted for your macOS password once. After that, the bot handles everything automatically.

---

## Usage

| Command | Description |
|---|---|
| `python3 bot.py` | Run the bot continuously in the foreground |
| `python3 bot.py --install` | Install as a login service (recommended) |
| `python3 bot.py --uninstall` | Remove the login service |
| `python3 bot.py --setup-wake` | One-time setup for wake-from-sleep |
| `python3 bot.py --dry-run` | Show what the bot would do without opening Chrome |
| `python3 bot.py --once` | Run one check cycle and exit (good for testing) |
| `python3 bot.py -v` | Verbose/debug logging |

### Checking if the bot is running

```bash
launchctl list | grep streamframe
```

A line with a PID (first number) means it's running. A `-` means it's not.

### Viewing logs

```bash
tail -f bot.log
```

### Restarting after changes

If you edit `bot.py`, restart the service to pick up the changes:

```bash
launchctl unload ~/Library/LaunchAgents/com.streamframe.bot.plist
launchctl load   ~/Library/LaunchAgents/com.streamframe.bot.plist
```

---

## Files

| Path | Description |
|---|---|
| `bot.py` | The bot |
| `bot.log` | Runtime log |
| `state.json` | Tracks open streams and scheduled wake events |
| `~/Library/LaunchAgents/com.streamframe.bot.plist` | launchd service definition (created by `--install`) |
| `/etc/sudoers.d/streamframe-bot` | Passwordless sudo rule for `pmset` (created by `--setup-wake`) |
