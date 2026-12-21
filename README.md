# plexbot

A Telegram bot that adds movies and shows to a Plex server on a Mac. You send it a title, it searches a torrent site, you tap the result you want, and the file ends up in your Plex library.

It is one Python file (`bot.py`). Apart from Playwright, which it uses for the site search, it only needs the standard library.

## What it does

1. You send a title. The bot opens the torrent site in headless Chromium, searches, and replies with up to 10 results as buttons showing size, seeders and release name.
2. You tap one, then answer whether it's a movie or a TV show.
3. The bot brings up a WireGuard tunnel, binds qBittorrent to it and adds the torrent. You can also send a magnet link or a `.torrent` file directly.
4. When the download finishes, the tunnel goes down and the video is moved into Plex. Movies go to `Title (Year)/Title (Year).ext`. Show episodes go to `Show/Season NN/Show - SNNENN.ext`, using the `S01E02` in each file name.
5. Audio tracks the TVs can't play directly (DTS, TrueHD and others) are re-encoded to EAC3 with ffmpeg, so Plex doesn't have to transcode. 7.1 is downmixed to 5.1. If the conversion fails, the original file is kept.
6. Plex rescans the library and the bot tells you it's done.

### Network

- The bot's own traffic, including Telegram and the site search, goes through [wireproxy](https://github.com/whyvl/wireproxy). It runs a WireGuard tunnel in userspace and exposes it as an HTTP proxy on `127.0.0.1:25345`. If the proxy is down, the search fails instead of going out directly.
- Torrents use a separate full tunnel (`wg-quick`) that is up only while a torrent is downloading. With no tunnel, qBittorrent is bound to `lo0`, so it can't reach the internet at all. UDP and DHT don't work through an HTTP or SOCKS proxy, which is why torrents need the full tunnel.
- If Tailscale was connected before the tunnel came up and dropped while it was up, the bot runs `tailscale up` afterwards.

## Commands

| Command | |
|---|---|
| any text | Search the torrent site |
| magnet link or `.torrent` file | Download it |
| `/menu` | Control panel with buttons for everything below |
| `/status` | Running downloads with progress, VPN IP, Plex and Tailscale state |
| `/disk` | Free space on the library drives |
| `/cancel` | Stop running downloads and delete partial files |
| `/vpn` | Restart wireproxy and report the public IP |
| `/plex_restart`, `/plex_stop`, `/plex_start` | Control Plex Media Server |
| `/site_url [url]` | Show the search site, or change it (saved to `.env`) |
| `/restart_bot` | Restart the bot (launchd starts it again) |
| `/restart_mac` | Reboot the Mac, after a confirmation |

Only Telegram users listed in `TELEGRAM_USER_IDS` get a reply. Messages from anyone else are ignored. Users in `TELEGRAM_GUEST_IDS` can search, download, `/status`, `/disk` and `/cancel`, but not run `/vpn`, `/plex_*`, `/restart_*`, `/site_url` or `/add_*`.

To join, a new person sends the bot "Hola". Every admin gets a message with their name and ID and two buttons, Add as guest and Add as admin. A tap adds them right away and saves the change to `.env`; no restart needed. Admins can also type `/add_guest <id>` or `/add_admin <id>`, which also changes the role of someone already added.

## Requirements

- macOS on Apple Silicon. Paths assume Homebrew in `/opt/homebrew`.
- `/usr/bin/python3` (3.9 or later) with Playwright:
  ```
  /usr/bin/python3 -m pip install --user playwright
  /usr/bin/python3 -m playwright install chromium
  ```
- Plex Media Server, running as the same user as the bot.
- qBittorrent with the Web UI on port 8080 and "bypass authentication for clients on localhost" turned on.
- Homebrew: `ffmpeg`, `wireguard-tools`, and `bash`. `wg-quick` needs a newer bash than the one macOS ships.
- A WireGuard VPN with two configs, one for wireproxy and one for the torrent tunnel. Each needs its own key so both tunnels can be up at once. The bot was written for Surfshark, but any WireGuard provider should work.
- Optional: Tailscale, if you reach Plex remotely.

## Setup

1. Copy `.env.example` to `.env` and fill it in. Get the bot token from [@BotFather](https://t.me/BotFather). To find your Telegram user ID, leave `TELEGRAM_USER_IDS` empty, message the bot, and look in `bot.log`.

2. Put the wireproxy binary in `bin/` and your WireGuard config where `wireproxy.conf` points (`WGConfig`).

3. Put the torrent tunnel config in `/etc/wireguard/torrent.conf`, owned by root. If HTTPS times out through the tunnel, add `MTU = 1200` to its `[Interface]` section.

4. Allow the bot's user to run the tunnel and the reboot without a password. Edit with `sudo visudo -f /etc/sudoers.d/plexbot` and replace `youruser`:
   ```
   youruser ALL=(root) NOPASSWD: /opt/homebrew/bin/bash /opt/homebrew/bin/wg-quick up /etc/wireguard/torrent.conf
   youruser ALL=(root) NOPASSWD: /opt/homebrew/bin/bash /opt/homebrew/bin/wg-quick down /etc/wireguard/torrent.conf
   youruser ALL=(root) NOPASSWD: /sbin/shutdown -r now
   ```

5. If you use Tailscale, run `tailscale up --accept-dns=false`. With MagicDNS on, DNS stopped working while the torrent tunnel was up.

6. Edit the paths in `com.plexbot.plist` and `com.plexbot.wireproxy.plist` to match where you put the bot. Then copy both to `~/Library/LaunchAgents/` and load them:
   ```
   launchctl load ~/Library/LaunchAgents/com.plexbot.wireproxy.plist
   launchctl load ~/Library/LaunchAgents/com.plexbot.plist
   ```
   Both start at login and restart if they exit. The bot runs under `caffeinate` so the Mac doesn't sleep.

The site search fills the page's search box and clicks its search button, then reads result rows that have a magnet link. If your site's page looks different, change `site_search()` in `bot.py`.

## Tests

```
python3 bot.py --test
```

The tests fake Telegram, qBittorrent, the tunnel and Tailscale, so nothing goes over the network. The audio conversion tests run the real ffmpeg. The run prints `ok` when everything passes.

## Files

| File | |
|---|---|
| `bot.py` | The bot |
| `.env.example` | Settings template; copy to `.env` |
| `wireproxy.conf` | wireproxy settings: which WireGuard config to use and the proxy port |
| `com.plexbot.plist`, `com.plexbot.wireproxy.plist` | launchd jobs |

`.env`, the WireGuard configs, logs and `bin/` are in `.gitignore`. They hold keys and tokens and must never be committed.
