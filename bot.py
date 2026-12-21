#!/usr/bin/env python3
"""Telegram -> Plex: message a title, pick a torrent, it lands in your Plex library.

Source: the torrent site in SITE_URL, searched with Playwright (headless Chromium).
Stdlib plus Playwright. `python3 bot.py --test` runs the self-check.
"""
import json, os, re, shutil, subprocess, sys, threading, time, urllib.error, urllib.parse, urllib.request, uuid
from pathlib import Path


def load_env(path):
    """KEY=VALUE lines from .env; real environment variables win."""
    p = Path(path)
    for line in p.read_text().splitlines() if p.exists() else []:
        k, sep, v = line.partition("=")
        if sep and k.strip() and not k.strip().startswith("#"):
            os.environ.setdefault(k.strip(), v.strip().strip("'\""))


# --- configuration, read once at startup from .env / the environment ---
ENV_FILE = Path(__file__).with_name(".env")
load_env(ENV_FILE)
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
# only these Telegram user ids may talk to the bot; everyone else is ignored
ALLOWED ={int(x) for x in os.environ.get("TELEGRAM_USER_IDS", "").split(",") if x.strip()}
# guests may search, download, /status, /disk and /cancel, but not run the admin commands below
GUESTS = {int(x) for x in os.environ.get("TELEGRAM_GUEST_IDS", "").split(",") if x.strip()}
ALLOWED |= GUESTS
ADMIN_ONLY = {"/vpn", "/plex_restart", "/plex_stop", "/plex_start", "/restart_bot", "/restart_mac", "/site_url",
              "/add_guest", "/add_admin"}
# ponytail: one request per person per bot run, so a "Hola" spammer can't flood the admins
asked = set()  # unknown user ids whose "Hola" was already sent to the admins
MOVIES = Path(os.environ.get("PLEX_MOVIES_DIR", "~/Movies/Plex")).expanduser()
PLEX_URL = os.environ.get("PLEX_URL", "http://localhost:32400")
PLEX_TOKEN = os.environ.get("PLEX_TOKEN")
PLEX_SECTION = os.environ.get("PLEX_SECTION")
SHOWS = Path(os.environ["PLEX_SHOWS_DIR"]).expanduser() if os.environ.get("PLEX_SHOWS_DIR") else None
PLEX_SHOWS_SECTION = os.environ.get("PLEX_SHOWS_SECTION")
API = f"https://api.telegram.org/bot{TOKEN}/"
VIDEO = (".mp4", ".mkv", ".avi", ".m4v", ".mov", ".mpeg", ".mpg", ".ogv")
pending = {}  # chat_id -> ("pick", results) or ("kind", item)
active = {}  # chat_id -> running download jobs: {"stop", "name", "size", "done", "t0"}
PLEX_APP = "Plex Media Server"  # runs as the same user as this bot
# (command, description) pairs: registered as Telegram's "Menu" and listed in HELP
COMMANDS = [("menu", "🎛 Control panel"), ("status", "📊 Downloads, VPN and Plex"), ("disk", "💾 Free space"),
            ("cancel", "⏹ Stop running downloads"), ("vpn", "🔒 Restart the VPN"),
            ("plex_restart", "🎬 Restart Plex"), ("plex_stop", "⏹ Stop Plex"), ("plex_start", "▶️ Start Plex"),
            ("restart_bot", "🤖 Restart this bot"), ("restart_mac", "🖥 Restart the Mac mini"),
            ("site_url", "🔗 Show or change the torrent site")]
# control panel button rows: (label, command the tap sends)
PANEL = [[("📊 Status", "/status"), ("💾 Disk", "/disk")],
         [("⏹ Cancel downloads", "/cancel")],
         [("🎬 Restart Plex", "/plex_restart")],
         [("▶️ Start Plex", "/plex_start"), ("⏹ Stop Plex", "/plex_stop")],
         [("🔒 Restart VPN", "/vpn"), ("🔗 Torrent site", "/site_url")],
         [("🤖 Restart bot", "/restart_bot"), ("🖥 Restart Mac", "/restart_mac")]]
REBOOT = ["/usr/bin/sudo", "-n", "/sbin/shutdown", "-r", "now"]  # allowed by /etc/sudoers.d/plexbot
REBOOT_DELAY = 5  # lets the main loop confirm the message to Telegram, so it isn't replayed after the restart
BACK_NOTE = Path(__file__).with_name(".restarting")  # chat to tell "back online" after a planned restart
EXIT = os._exit  # launchd (KeepAlive) starts the bot again
HELP = "Send me a title to search, a magnet link or a .torrent file.\n" +"\n".join(f"/{c} - {d}" for c, d in COMMANDS)
GUEST_HELP = "Send me a title to search, a magnet link or a .torrent file.\n" + "\n".join(
    f"/{c} - {d}" for c, d in COMMANDS if "/" + c not in ADMIN_ONLY)
GUEST_PANEL = PANEL[:2]  # status, disk, cancel
# answers to "movie or show?" (English and Spanish) -> kind
KINDS = {"1": "movie", "movie": "movie", "film": "movie", "pelicula": "movie", "película": "movie",
         "2": "show", "show": "show", "tv": "show", "serie": "show", "series": "show"}


def get_json(url, data=None, timeout=60):
    """GET url (or POST data as a form when given) and parse the JSON reply."""
    body = urllib.parse.urlencode(data).encode() if data else None
    with urllib.request.urlopen(url, body, timeout=timeout) as r:
        return json.load(r)


def send(chat, text, buttons=None):
    """buttons: rows of (label, data); a tap comes back as if the user typed data."""
    data = {"chat_id": chat, "text": text}
    if buttons:
        data["reply_markup"] = json.dumps(
            {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]})
    get_json(API + "sendMessage", data)


def safe_name(s):
    """Strip characters that are illegal or risky in file names (also blocks ../ path tricks)."""
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", s).strip(" .") or "Untitled"


def plex_name(item):
    """'Title (Year)', the naming Plex uses to match movies; just 'Title' without a year."""
    t = safe_name(item["title"])
    return f"{t} ({item['year']})" if item["year"] else t


SXE = re.compile(r"[Ss](\d{1,2})[Ee](\d{1,3})")  # season/episode tag such as S01E02


def dest_for(item, kind, ext):
    """Movies: Title (Year)/Title (Year).ext. Shows: Show/Season NN/Show - SNNENN.ext.
    Season/episode come from SxxEyy in the title (place_torrent names each episode file that way)."""
    name = plex_name(item)
    if kind == "movie":
        return MOVIES / name / f"{name}{ext}"
    m = SXE.search(item["title"])
    show, s, e = safe_name(item["title"][:m.start()].strip(" -_.")) or name, int(m.group(1)), int(m.group(2))
    return SHOWS / show / f"Season {s:02d}" / f"{show} - S{s:02d}E{e:02d}{ext}"


def ask_kind(chat, item):
    """Ask movie or show; the answer arrives as the next message and handle() picks it up from pending."""
    pending[chat] = ("kind", item)
    send(chat, f"{plex_name(item)}\nIs this a movie or a TV show?", [[("🎬 Movie", "movie"), ("📺 TV show", "show")]])


class Cancelled(Exception):
    """Raised inside a download thread once the user sends /cancel."""


def cleanup(tmp, dest):
    """Remove a partial file and the folders we made for it, never the library roots."""
    if tmp:
        tmp.unlink(missing_ok=True)
    for d in (dest.parent, dest.parent.parent) if dest else ():
        if d in (MOVIES, SHOWS):
            break
        try:
            d.rmdir()  # only succeeds if empty
        except OSError:
            break


# --- making files play on the TVs without Plex transcoding ---
FFMPEG, FFPROBE ="/opt/homebrew/bin/ffmpeg", "/opt/homebrew/bin/ffprobe"  # launchd's PATH has no Homebrew
TV_AUDIO = {"aac", "ac3", "eac3", "mp3"}  # direct-plays on the LG and the Apple TV; DTS/TrueHD make Plex transcode
TV_VIDEO = {"h264", "hevc", "mjpeg", "png"}  # mjpeg/png = cover art
MUX = {".mkv": "matroska", ".mp4": "mp4", ".m4v": "mp4", ".mov": "mov"}  # kept as-is; other containers become .mkv


def probe(path):
    """List the file's streams (video/audio/subtitle) with codec and channel count, via ffprobe."""
    r = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "stream=codec_type,codec_name,channels",
                        "-of", "json", str(path)], capture_output=True, text=True, check=True)
    return json.loads(r.stdout)["streams"]


def audio_fix_cmd(src, out, fmt, streams):
    """ffmpeg command re-encoding only the audio tracks the TV can't play to EAC3; None if all are fine.
    Video and subtitles are copied untouched."""
    audio = [s for s in streams if s["codec_type"] == "audio"]
    bad = [i for i, s in enumerate(audio) if s.get("codec_name") not in TV_AUDIO]
    if not bad:
        return None
    # keep every video, audio and subtitle stream (and mkv attachments such as fonts), copied by default
    cmd = [FFMPEG, "-v", "error", "-nostats", "-nostdin", "-y", "-i", str(src),
           "-map", "0:v", "-map", "0:a", "-map", "0:s?"] + (["-map", "0:t?"] if fmt == "matroska" else []) + ["-c", "copy"]
    for i in bad:
        cmd += [f"-c:a:{i}", "eac3", f"-b:a:{i}", "640k"]
        if (audio[i].get("channels") or 0) > 6:  # ffmpeg's EAC3 encoder stops at 5.1
            cmd += [f"-ac:a:{i}", "6"]
    return cmd + ["-f", fmt, str(out)]


def run_cancellable(cmd, job):
    """Run cmd, checking every half second whether the job was cancelled; kill it if so."""
    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    while p.poll() is None:
        if job["stop"].is_set():
            p.kill()
            p.wait()
            raise Cancelled
        time.sleep(0.5)
    if p.returncode:
        raise RuntimeError(p.stderr.read().strip()[-300:] or f"ffmpeg exit {p.returncode}")


def tv_ready(job, tmp, dest):
    """Put a finished download in place, converting audio the TVs can't play.
    Returns (final path, note for the chat). If anything fails the original file is kept: Plex just transcodes it."""
    out, note = None, ""
    try:
        streams = probe(tmp)
        video = {s.get("codec_name") for s in streams if s["codec_type"] == "video"} - TV_VIDEO
        if video:
            note = f"\n⚠️ Video is {', '.join(sorted(map(str, video)))}: Plex may have to convert it while playing."
        final = dest if dest.suffix in MUX else dest.with_suffix(".mkv")
        out = final.with_name(final.name + ".fix")  # Plex ignores it until it's renamed
        cmd = audio_fix_cmd(tmp, out, MUX[final.suffix], streams)
        if cmd:
            job["name"] += " (converting audio)"
            run_cancellable(cmd, job)
            out.rename(final)
            tmp.unlink()
            return final, note + "\n🔊 Audio converted to EAC3 so it plays without transcoding."
    except BaseException as e:  # BaseException so a cancel also removes the half-written .fix file
        if out:
            out.unlink(missing_ok=True)
        if isinstance(e, Cancelled):
            raise
        note += f"\n⚠️ Couldn't convert the audio, kept the original: {e}"
    tmp.rename(dest)  # nothing to convert, or conversion failed: use the download as-is
    return dest, note


# --- torrents: qBittorrent, bound to a full Surfshark tunnel that is only up while torrents run ---
QB_URL = os.environ.get("QB_URL", "http://127.0.0.1:8080")
STAGING = Path(os.environ.get("TORRENTS_DIR") or MOVIES.parent / "Torrents")  # outside the Plex libraries
QB_PRIVATE = {"proxy_type": "None", "anonymous_mode": True, "lsd": False, "upnp": False}
QB_OFF = "lo0"  # qBittorrent is bound here while the tunnel is down: it can't reach anything, so nothing leaks
WG = ["/usr/bin/sudo", "-n", "/opt/homebrew/bin/bash", "/opt/homebrew/bin/wg-quick"]  # allowed by /etc/sudoers.d/plexbot
WG_CONF = "/etc/wireguard/torrent.conf"  # root-owned; its own Surfshark key, so wireproxy's tunnel keeps working
TAILSCALE = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
os.environ["TAILSCALE_BE_CLI"] = "1"  # without a terminal (launchd) the app binary tries to open its GUI instead
TUNNEL_WAIT = 30  # seconds for the tunnel to pass traffic (first handshake, DNS)
# shared tunnel state: how many torrents use it, its interface and IP, and whether Tailscale was on before
tunnel = {"users": 0, "iface": None, "ip": None, "tailscale": False}
tunnel_lock = threading.Lock()
# qBittorrent states meaning the download is complete (it's seeding or checking finished data)
QB_DONE = {"uploading", "pausedUP", "stoppedUP", "queuedUP", "stalledUP", "checkingUP", "forcedUP"}
QB_WAIT, TORRENT_POLL = 30, 10  # x2s for qBittorrent to start; seconds between progress checks
# where a release name stops being the title: a year, S01/S01E02, 1080p, or "complete"/"season"/"temporada"
REL = re.compile(r"[ ._\[(-]+(?:((?:19|20)\d\d)\b|[Ss]\d{1,2}(?:[Ee]\d+)?\b|\d{3,4}p\b|(?:complete|temporada|season)\b)", re.I)


def parse_release(name):
    """'Nueve.Reinas.2000.1080p.BluRay-X' -> {'title': 'Nueve Reinas', 'year': '2000'}."""
    name = re.sub(r"\.torrent$", "", name, flags=re.I)
    # first marker, skipping "years" more than a year ahead: 'Blade Runner 2049 (2017)' cuts at 2017
    # (a number at the very start, as in '2001.A.Space...', never matches: REL needs a separator before it)
    m = next((m for m in REL.finditer(name) if not m.group(1) or int(m.group(1)) <= time.localtime().tm_year + 1), None)
    title = re.sub(r"[._]+", " ", name[:m.start()] if m else name).strip()
    return {"title": title or name, "year": (m and m.group(1)) or ""}


def multipart(fields, files):
    """Encode a multipart/form-data body (to upload a .torrent file). Returns (body, Content-Type)."""
    b = uuid.uuid4().hex
    out = b"".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items())
    out += b"".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"; filename="x.torrent"\r\n'
                    f"Content-Type: application/x-bittorrent\r\n\r\n".encode() + v + b"\r\n" for k, v in files.items())
    return out + f"--{b}--\r\n".encode(), f"multipart/form-data; boundary={b}"


def qb(path, data=None, files=None):
    """Call qBittorrent's Web API. Form POST with data, multipart with files, GET with neither.
    Returns parsed JSON, or the plain text reply (e.g. 'Ok.')."""
    body, ctype = multipart(data or {}, files) if files is not None else (
        urllib.parse.urlencode(data).encode() if data else None, "application/x-www-form-urlencoded")
    req = urllib.request.Request(f"{QB_URL}/api/v2/{path}", body, {"Content-Type": ctype} if body else {})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
    return json.loads(raw) if raw[:1] in (b"[", b"{") else raw.decode()


def qb_ready():
    """Start qBittorrent if needed and wait for its Web UI."""
    for i in range(QB_WAIT):
        try:
            return qb("app/version")
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"qBittorrent answered {e.code}: in its Web UI settings, tick "
                               "'Bypass authentication for clients on localhost'") from e
        except OSError:
            if i == 0:
                subprocess.run(["/usr/bin/open", "-a", "qBittorrent"], capture_output=True)
            time.sleep(2)
    raise RuntimeError("qBittorrent didn't answer. Is its Web UI on, port 8080?")


def qb_bind(iface):
    """Bind qBittorrent to one network interface (the tunnel, or QB_OFF) and check it took."""
    want = {**QB_PRIVATE, "current_network_interface": iface}
    qb("app/setPreferences", {"json": json.dumps(want)})
    p = qb("app/preferences")
    bad = {k: p.get(k) for k, v in want.items() if p.get(k) != v}
    if bad:
        raise RuntimeError(f"qBittorrent didn't take the VPN settings, so I didn't start the torrent. It has: {bad}")


def tailscale_state():
    """'Running', 'Stopped', 'NeedsLogin'…, or None if the app doesn't answer."""
    r = None
    try:
        r = subprocess.run([TAILSCALE, "status", "--json"], capture_output=True, text=True, timeout=20)
        return json.loads(r.stdout).get("BackendState")
    except Exception as e:
        print(f"tailscale status: {e!r} rc={r and r.returncode} out={r and r.stdout[:300]!r} err={r and r.stderr[:300]!r}", flush=True)
        return None


def tailscale_running():
    return tailscale_state() == "Running"


def wg(action):
    """wg-quick up/down on the torrent tunnel config, through the sudo rule."""
    return subprocess.run(WG + [action, WG_CONF], capture_output=True, text=True, timeout=60)


def tunnel_ip(iface):
    """Public IP seen through the tunnel, once it passes traffic; None if it never does."""
    for _ in range(TUNNEL_WAIT):
        r = subprocess.run(["/usr/bin/curl", "-4s", "--max-time", "5", "--noproxy", "*",  # not via wireproxy
                            "--interface", iface, "https://api.ipify.org"], capture_output=True, text=True)
        if not r.returncode and r.stdout.strip():
            return r.stdout.strip()
        time.sleep(1)
    return None


def vpn_up():
    """Start the full Surfshark tunnel (UDP and DHT work through it) for one more torrent.
    Returns (utun name, public IP)."""
    with tunnel_lock:
        if not tunnel["users"]:  # first torrent: open the tunnel; later ones reuse it
            tunnel["tailscale"] = tailscale_running()
            wg("down")  # left over from a crash? start clean
            r = wg("up")
            m = re.search(r"Interface for \S+ is (utun\d+)", r.stderr)  # macOS picks the utun number
            if r.returncode or not m:
                raise RuntimeError(f"the Surfshark tunnel didn't start: {r.stderr.strip()[-300:]}{vpn_close()}")
            tunnel["iface"], tunnel["ip"] = m.group(1), tunnel_ip(m.group(1))
            if not tunnel["ip"]:
                raise RuntimeError(f"the Surfshark tunnel started but isn't passing traffic, so I closed it."
                                   f" (New Surfshark keys can take a few minutes to work.){vpn_close()}")
        tunnel["users"] += 1
        return tunnel["iface"], tunnel["ip"]


def vpn_close():
    """Cut qBittorrent off, stop the tunnel, bring Tailscale back. Returns warnings for the chat, or ""."""
    note = ""
    try:
        qb_bind(QB_OFF)
    except Exception as e:
        note += f"\n⚠️ Couldn't cut qBittorrent off the network: {e}"
    r = wg("down")
    if r.returncode and "is not a WireGuard interface" not in r.stderr:
        note += f"\n⚠️ Surfshark tunnel didn't stop: {r.stderr.strip()[-200:]}"
    if tunnel["tailscale"] and not tailscale_running():  # the tunnel can knock Tailscale off
        r = subprocess.run([TAILSCALE, "up"], capture_output=True, text=True, timeout=60)
        if r.returncode or not tailscale_running():
            note += f"\n⚠️ Tailscale didn't come back: {(r.stderr or r.stdout).strip()[-200:]}"
    return note


def vpn_down():
    """One torrent fewer; the last one closes the tunnel. Returns warnings for the chat, or ""."""
    with tunnel_lock:
        tunnel["users"] -= 1
        return "" if tunnel["users"] else vpn_close()


def vpn_cleanup():
    """At startup no torrent is running: close a tunnel left by a crash or restart, and bring Tailscale back."""
    try:
        qb_bind(QB_OFF)
    except Exception:
        pass  # qBittorrent not running: nothing to cut off
    if not wg("down").returncode and not tailscale_running():
        subprocess.run([TAILSCALE, "up"], capture_output=True, timeout=60)


def place_torrent(job, item, kind, t, files):
    """Move the finished torrent's video(s) into Plex like a normal download. Returns the note for the chat."""
    root, notes, left = Path(t["save_path"]), "", 0
    vids = [(root / f["name"], f["size"]) for f in files
            if f["name"].lower().endswith(VIDEO) and "sample" not in f["name"].lower()]
    if not vids:
        raise RuntimeError("no video file in the torrent")
    if kind == "movie":
        picks = [(max(vids, key=lambda v: v[1])[0], item)]  # largest = the film, not extras
    else:  # every episode file becomes its own Plex item, named after its SxxEyy
        show, picks = item["title"], []
        for v, _ in vids:
            m = SXE.search(v.name)
            if m:
                picks.append((v, {"title": f"{show} - {m.group(0)}", "year": ""}))
            else:
                left += 1
    for src, it in picks:
        dest = dest_for(it, kind, src.suffix.lower())
        if dest.exists():
            notes += f"\nAlready in Plex: {dest.name}"
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")  # Plex ignores .part until tv_ready renames it
        shutil.move(src, tmp)
        try:
            notes += tv_ready(job, tmp, dest)[1]
        except Cancelled:
            cleanup(tmp, dest)
            raise
    content = Path(t["content_path"])
    if left:
        notes += f"\n⚠️ {left} video(s) without S01E02-style names left in {content}"
    elif STAGING in content.parents:  # extras, samples, .nfo
        shutil.rmtree(content) if content.is_dir() else content.unlink(missing_ok=True)
    return notes


def download(chat, item, kind):
    """Runs in its own thread: tunnel up, add the torrent, wait for it, move it into Plex, tunnel down.
    item["torrent"] is a magnet link (str) or a .torrent file's bytes."""
    # the unique tag lets us find this torrent in qBittorrent among any others
    name, tag = plex_name(item), f"plexbot{time.time_ns()}"
    job = {"stop": threading.Event(), "name": name, "size": 0, "done": 0, "t0": time.time()}
    active.setdefault(chat, []).append(job)
    on_vpn = False

    def release():  # as soon as the download is over, so Tailscale and Plex get the normal network back
        nonlocal on_vpn
        if on_vpn:
            on_vpn = False
            if note := vpn_down():
                send(chat, f"Surfshark/Tailscale:{note}")
    try:
        if kind == "show" and not SHOWS:
            return send(chat, "PLEX_SHOWS_DIR isn't set in .env.")
        qb_ready()
        send(chat, "Starting the Surfshark tunnel…")
        iface, ip = vpn_up()
        on_vpn = True
        qb_bind(iface)
        send(chat, f"🔒 Tunnel up, torrent traffic leaves as {ip}.")
        STAGING.mkdir(parents=True, exist_ok=True)
        src, fields = item["torrent"], {"savepath": str(STAGING), "tags": tag, "autoTMM": "false"}
        if isinstance(src, bytes):
            qb("torrents/add", fields, {"torrents": src})
        else:
            qb("torrents/add", {**fields, "urls": src}, {})
        send(chat, f"Torrent started: {name}. I'll message you when it's in Plex. /cancel to stop.")
        misses = 0  # qBittorrent may take a moment to list a new torrent; give up after a few empty polls
        while True:
            if job["stop"].is_set():
                raise Cancelled
            ts = qb("torrents/info?" + urllib.parse.urlencode({"tag": tag}))
            if not ts:
                misses += 1
                if misses > 3:
                    raise RuntimeError("qBittorrent didn't keep the torrent (already added, or removed there?)")
            else:
                t = ts[0]
                job["size"], job["done"] = t["size"], t["downloaded"]
                if t["state"] in ("error", "missingFiles"):
                    raise RuntimeError(f"qBittorrent reports {t['state']}")
                if t["state"] in QB_DONE or t["progress"] >= 1:
                    break
            time.sleep(TORRENT_POLL)
        files = qb("torrents/files?" + urllib.parse.urlencode({"hash": t["hash"]}))
        qb("torrents/delete", {"hashes": t["hash"], "deleteFiles": "false"})  # stop seeding; we move the files
        release()
        item = {**item, **parse_release(t["name"])} if item["title"] == "Torrent" else item  # magnet had no name
        note = place_torrent(job, item, kind, t, files)
        section = PLEX_SECTION if kind == "movie" else PLEX_SHOWS_SECTION
        if PLEX_TOKEN and section:  # ask Plex to scan now instead of waiting for its next scheduled scan
            urllib.request.urlopen(f"{PLEX_URL}/library/sections/{section}/refresh?X-Plex-Token={PLEX_TOKEN}", timeout=30)
        send(chat, f"Added to Plex ✅ {name}{note}")
    except Cancelled:  # remove the torrent and its partial data from qBittorrent
        try:
            for t in qb("torrents/info?" + urllib.parse.urlencode({"tag": tag})):
                qb("torrents/delete", {"hashes": t["hash"], "deleteFiles": "true"})
        except Exception as e:
            print("torrent cancel:", e, flush=True)
        send(chat, f"Cancelled {name}.")
    except Exception as e:
        send(chat, f"Failed: {name}: {e}")
    finally:
        release()
        active[chat].remove(job)
# -----------------------------------------------------------------------------


# --- control panel commands: VPN, status, disk, Plex, restarts ---
# The "VPN" here is wireproxy, a separate always-on proxy for the bot's own web traffic (searches).
VPN_JOB = "com.plexbot.wireproxy"  # launchd label of the wireproxy job
VPN_WAIT = 5  # seconds for the WireGuard handshake after a restart


def restart_vpn(chat):
    """Restart wireproxy via launchd, then report the public IP seen through it."""
    try:
        n = sum(len(v) for v in active.values())
        send(chat, "Restarting VPN…" + (f" {n} running download(s) will fail." if n else ""))
        r = subprocess.run(["/bin/launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{VPN_JOB}"],
                           capture_output=True, text=True)
        if r.returncode:
            return send(chat, f"VPN restart failed: {r.stderr.strip() or r.returncode}")
        time.sleep(VPN_WAIT)
        ip = urllib.request.urlopen("https://api.ipify.org", timeout=20).read().decode()
        send(chat, f"VPN back up ✅ public IP {ip}")
    except Exception as e:  # if the VPN is down, this send fails too; the log still has it
        print("vpn restart:", e, flush=True)
        send(chat, f"VPN restarted but not passing traffic yet: {e}")


def human(b):
    """Bytes as TB, GB or MB."""
    return f"{b / 2**40:.2f} TB" if b >= 2**40 else f"{b / 2**30:.0f} GB" if b >= 2**30 else f"{b >> 20} MB"


def status_text():
    """/status: progress of every download (speed averaged since start), then VPN, tunnel, Plex, Tailscale."""
    lines = []
    for j in (j for jobs in active.values() for j in jobs):
        rate = j["done"] / max(time.time() - j["t0"], 1)
        pct = f"{100 * j['done'] // j['size']}%" if j["size"] else "?"
        left = f", ~{int((j['size'] - j['done']) / rate / 60) + 1} min left" if rate and j["size"] else ""
        lines.append(f"⬇️ {j['name']}: {pct} ({j['done'] >> 20}/{j['size'] >> 20} MB) at {int(rate) >> 10} KB/s{left}")
    lines = lines or ["No downloads running."]
    try:
        ip = urllib.request.urlopen("https://api.ipify.org", timeout=10).read().decode()  # urllib uses HTTPS_PROXY
        lines.append(f"🔒 VPN: up ({ip})" if os.environ.get("HTTPS_PROXY") else f"⚠️ VPN: not configured, public IP {ip}")
    except Exception as e:
        lines.append(f"⚠️ VPN: not passing traffic ({e})")
    if tunnel["users"]:
        lines.append(f"🧲 Torrent tunnel: up ({tunnel['ip']}) for {tunnel['users']} torrent(s)")
    lines.append("🎬 Plex: running" if plex_up() else "⚠️ Plex: not responding")
    ts = tailscale_state()
    lines.append("🛰 Tailscale: connected" if ts == "Running" else f"⚠️ Tailscale: {ts or 'not answering'}")
    return "\n".join(lines)


def plex_up():
    """True if Plex answers on its /identity endpoint."""
    try:
        urllib.request.urlopen(f"{PLEX_URL}/identity", timeout=5)
        return True
    except Exception:
        return False


def disk_text():
    """/disk: free space on the drive(s) holding the Plex libraries."""
    seen, lines = set(), []
    for d in (MOVIES, SHOWS):
        if not d:
            continue
        try:
            dev, u = os.stat(d).st_dev, shutil.disk_usage(d)
        except OSError as e:
            lines.append(f"⚠️ {d}: {e}")
            continue
        if dev not in seen:  # movies and shows on the same drive: show it once
            seen.add(dev)
            lines.append(f"💾 {d.parent if d.parent != Path('/Volumes') else d}: {human(u.free)} free of "
                         f"{human(u.total)} ({100 * u.used // u.total}% used)")
    return "\n".join(lines) or "No media folders configured."


def plex_stop():
    """Ask Plex to quit, wait up to 30 s for it to exit, then force it."""
    subprocess.run(["/usr/bin/pkill", "-x", PLEX_APP])
    for _ in range(30):
        if subprocess.run(["/usr/bin/pgrep", "-xq", PLEX_APP]).returncode:
            return
        time.sleep(1)
    subprocess.run(["/usr/bin/pkill", "-9", "-x", PLEX_APP])  # didn't quit gracefully in 30s


def plex_ctl(chat, action):
    """action is 'restart', 'stop' or 'start'. Start waits until Plex answers."""
    try:
        send(chat, {"restart": "Restarting Plex…", "stop": "Stopping Plex…", "start": "Starting Plex…"}[action])
        if action in ("stop", "restart"):
            plex_stop()
        if action == "stop":
            return send(chat, "Plex stopped ⏹️ /plex_start to bring it back.")
        r = subprocess.run(["/usr/bin/open", "-a", PLEX_APP], capture_output=True, text=True)
        if r.returncode:
            return send(chat, f"Plex {action} failed: {r.stderr.strip()}")
        for _ in range(PLEX_WAIT):
            if plex_up():
                return send(chat, "Plex is up ✅")
            time.sleep(2)
        send(chat, "Plex was started but isn't answering yet. Try /status in a minute.")
    except Exception as e:
        send(chat, f"Plex {action} failed: {e}")


PLEX_WAIT = 30  # x2s to wait for Plex to answer after start


def reboot(chat):
    """Restart the Mac. The note written first makes the bot say 'Back online' once it's up again."""
    BACK_NOTE.write_text(str(chat))
    r = subprocess.run(REBOOT, capture_output=True, text=True)
    if r.returncode:  # on success the Mac is going down; nothing more to say
        BACK_NOTE.unlink(missing_ok=True)
        send(chat, f"Restart failed: {r.stderr.strip()}\nIs /etc/sudoers.d/plexbot in place?")


def browse(url, fn):
    """Open url in headless Chromium and return fn(page). Imported here so the bot runs without Playwright.
    Goes through wireproxy (the VPN) when HTTPS_PROXY is set; if that proxy is down Chromium fails, never goes direct."""
    from playwright.sync_api import sync_playwright
    proxy = os.environ.get("HTTPS_PROXY")
    with sync_playwright() as p:
        browser = p.chromium.launch(proxy={"server": proxy} if proxy else None)
        try:
            page = browser.new_page()
            page.goto(url, timeout=30000)
            return fn(page)
        finally:
            browser.close()


# --- torrent site search ---
SITE_URL = os.environ.get("SITE_URL")
SITE_MAX = 10  # results offered as buttons


def site_search(query):
    """Type query in the site's search box, press its search button and read the result rows."""
    def scrape(page):
        page.get_by_role("searchbox", name="Search").fill(query)
        page.locator("input[type=submit][value='Pirate Search']").click()
        try:
            page.locator("tr a[href^='magnet:']").first.wait_for(timeout=15000)
        except Exception:  # Playwright's TimeoutError: no results
            return []
        # runs in the page: one {name, magnet, size, seeds} per result row that has a magnet link
        return page.eval_on_selector_all("tr:has(a[href^='magnet:'])", """rows => rows.map(r => {
            const td = r.querySelectorAll('td'), a = r.querySelector("a[href*='/torrent/']");
            return {name: (a || td[1]).textContent.trim(), magnet: r.querySelector("a[href^='magnet:']").href,
                    size: (td[4] || {}).textContent?.trim() || '?', seeds: (td[5] || {}).textContent?.trim() || '?'};
        })""")
    return browse(SITE_URL, scrape)[:SITE_MAX]


ENV_FILE = Path(__file__).with_name(".env")


def set_site_url(chat, url):
    """Show SITE_URL, or replace it in .env (other lines untouched) and in the running bot."""
    global SITE_URL
    if not url:
        return send(chat, f"Site: {SITE_URL or 'not set'}\nChange it with /site_url <url>")
    if not re.match(r"https?://\S+$", url):
        return send(chat, "That doesn't look like a URL. It must start with http:// or https://")
    lines = ENV_FILE.read_text().splitlines() if ENV_FILE.exists() else []
    kept = [l for l in lines if l.partition("=")[0].strip() != "SITE_URL"]
    ENV_FILE.write_text("\n".join(kept + [f"SITE_URL={url}"]) + "\n")  # an existing file keeps its permissions
    SITE_URL = os.environ["SITE_URL"] = url
    send(chat, f"✅ Site set to {url}")


def site_find(chat, query):
    """Search the site and offer the results as numbered buttons; the pick comes back through handle()."""
    if not query:
        return send(chat, "Send me a title to search.")
    if not SITE_URL:
        return send(chat, "No site set. Use /site_url <url> first.")
    try:
        rows = site_search(query)
    except ImportError:
        return send(chat, "Playwright isn't installed on the Mac mini.")
    except Exception as e:
        if "ERR_PROXY" in str(e) or "ERR_TUNNEL" in str(e):
            return send(chat, "The VPN isn't answering, so I didn't search. Try /vpn, then send the title again.")
        return send(chat, f"Browser error: {e}"[:4000])
    if not rows:
        return send(chat, f"No torrents found for “{query}”.")
    pending[chat] = ("pick", [{**parse_release(r["name"]), "torrent": r["magnet"]} for r in rows])
    send(chat, "Which one? (size · seeders · name)",  # labels cut to 64 chars to keep the buttons readable
         [[(f"{i}. {r['size']} · {r['seeds']}🌱 · {r['name']}"[:64], str(i))] for i, r in enumerate(rows, 1)])


def restart_bot(chat):
    """Exit; launchd starts the bot again and announce_back() reports it."""
    BACK_NOTE.write_text(str(chat))
    EXIT(0)


def announce_back():
    """After a planned restart (bot or Mac), tell the chat that asked for it."""
    if BACK_NOTE.exists():
        chat = int(BACK_NOTE.read_text())
        BACK_NOTE.unlink()
        send(chat, "Back online ✅")


# --- Telegram message routing ---
def handle(msg):
    """Route one message (or a button tap, passed in as text). Order: .torrent file, magnet link,
    commands, then the answer to a pending question, and anything left over is a new search.
    Slow work runs in threads so the polling loop keeps answering."""
    chat, uid = msg["chat"]["id"], msg.get("from", {}).get("id")
    if uid not in ALLOWED:
        if uid and msg.get("text", "").strip(" !¡.").lower() == "hola":
            return request_access(chat, msg["from"])
        return print(f"ignored message from user id {uid}", flush=True)
    doc, text = msg.get("document") or {}, msg.get("text", "").strip()
    if doc.get("file_name", "").lower().endswith(".torrent"):  # download the file from Telegram's servers
        path =get_json(API + "getFile", {"file_id": doc["file_id"]})["result"]["file_path"]
        with urllib.request.urlopen(f"https://api.telegram.org/file/bot{TOKEN}/{path}", timeout=60) as r:
            return ask_kind(chat, {**parse_release(doc["file_name"]), "torrent": r.read()})
    if text.lower().startswith("magnet:?"):  # dn= is the magnet's display name, if it has one
        dn =urllib.parse.parse_qs(urllib.parse.urlparse(text).query).get("dn", ["Torrent"])[0]
        return ask_kind(chat, {**parse_release(dn), "torrent": text})
    if not text:
        return
    # '/status@my_bot args' -> '/status' (groups add the bot's name); plain text is kept whole
    cmd = text.split()[0].lower().split("@")[0] if text.startswith("/") else text.lower()
    if cmd in ("/cancel", "cancel"):
        pending.pop(chat, None)
        for job in active.get(chat, []):
            job["stop"].set()
        n = len(active.get(chat, []))
        return send(chat, f"Cancelling {n} download(s)…" if n else "Nothing to cancel.")
    guest = uid in GUESTS
    if guest and cmd in ADMIN_ONLY:
        return send(chat, "Sorry, only admins can use that command.")
    if cmd in ("/add_guest", "/add_admin"):
        arg = (text.split() + [""])[1]
        if not arg.isdigit():
            return send(chat, f"Usage: {cmd} <user id>")
        return add_user(chat, uid, int(arg), cmd == "/add_guest")
    if cmd == "/vpn":
        return threading.Thread(target=restart_vpn, args=(chat,)).start()
    if cmd == "/status":
        return threading.Thread(target=lambda: send(chat, status_text())).start()
    if cmd == "/disk":
        return send(chat, disk_text())
    if cmd == "/site_url":
        return set_site_url(chat, (text.split(maxsplit=1) + [""])[1].strip())
    if cmd in ("/plex_restart", "/plex_stop", "/plex_start"):
        return threading.Thread(target=plex_ctl, args=(chat, cmd.split("_")[1])).start()
    if cmd == "/restart_bot":
        n = sum(len(v) for v in active.values())
        send(chat, "Restarting the bot…" + (f" {n} running download(s) will be lost." if n else ""))
        return threading.Timer(REBOOT_DELAY, restart_bot, args=(chat,)).start()
    if cmd == "/restart_mac":
        n = sum(len(v) for v in active.values())
        pending[chat] = ("reboot", time.time())
        return send(chat, "Restart the Mac mini? Plex, the bot and the VPN come back by themselves in a few minutes."
                    + (f" {n} running download(s) will be lost." if n else "") + "\nConfirm within 60 s.",
                    [[("✅ Yes, restart", "yes"), ("✖️ Cancel", "no")]])
    if text.startswith("/"):  # /start, /help, unknown commands
        return send(chat, GUEST_HELP, GUEST_PANEL) if guest else send(chat, HELP, PANEL)
    state, data = pending.pop(chat, (None, None))  # a question is answered once, whatever the reply
    if state == "reboot":  # anything but a timely yes cancels it
        if cmd in ("yes", "si", "sí") and not guest and time.time() - data < 60:  # in a group, a guest can't confirm
            send(chat, "Restarting the Mac mini… I'll be back in a few minutes.")
            return threading.Timer(REBOOT_DELAY, reboot, args=(chat,)).start()
        send(chat, "Restart cancelled.")
        if cmd in ("yes", "si", "sí", "no", "n"):
            return
    if state == "pick" and text.isdigit() and 1 <= int(text) <= len(data):
        return ask_kind(chat, data[int(text) - 1])
    if state == "kind":
        kind = KINDS.get(text.lower().split()[0])
        if kind:  # shows: episodes come from the SxxEyy in each file's name
            return threading.Thread(target=download, args=(chat, data, kind)).start()
    # anything else is a new search
    threading.Thread(target=site_find, args=(chat, text)).start()


def try_send(chat, text, buttons=None):
    """send() to someone who may never have opened a chat with the bot (Telegram refuses that)."""
    try:
        send(chat, text, buttons)
    except Exception as e:
        print(f"send to {chat}:", e, flush=True)


def request_access(chat, user):
    """An unknown user said "Hola": ask every admin, with buttons to let them in."""
    uid = user["id"]
    if uid in asked:
        return
    asked.add(uid)
    who = " ".join(filter(None, [user.get("first_name"), user.get("last_name")])) or "Someone"
    who += f" (@{user['username']})" if user.get("username") else ""
    for admin in ALLOWED - GUESTS:
        try_send(admin, f"👋 {who}, user id {uid}, wants to use the bot.",
                 [[("➕ Add as guest", f"/add_guest {uid}"), ("👑 Add as admin", f"/add_admin {uid}")]])
    try_send(chat, "Hola! I've asked the admins to let you in.")


def add_user(chat, by, uid, as_guest):
    """Add (or change the role of) a user, save it to .env and tell them."""
    if uid == by:
        return send(chat, "You can't change your own role.")
    (GUESTS.add if as_guest else GUESTS.discard)(uid)
    ALLOWED.add(uid)
    asked.discard(uid)
    save_users()
    set_menu(uid)
    role = "guest" if as_guest else "admin"
    send(chat, f"Added {uid} as {role} ✅")
    try_send(uid, f"You're in ✅ ({role}). Send me a title to search.", GUEST_PANEL if as_guest else PANEL)


def save_users():
    """Write the admin and guest lists back into .env, keeping every other line as it is."""
    vals = {"TELEGRAM_USER_IDS": ",".join(map(str, sorted(ALLOWED - GUESTS))),
            "TELEGRAM_GUEST_IDS": ",".join(map(str, sorted(GUESTS)))}
    out = []
    for line in ENV_FILE.read_text().splitlines() if ENV_FILE.exists() else []:
        k = line.partition("=")[0].strip()
        out.append(f"{k}={vals.pop(k)}" if k in vals else line)
    ENV_FILE.write_text("\n".join(out + [f"{k}={v}" for k, v in vals.items()]) + "\n")


GUEST_CMDS = json.dumps([{"command": c, "description": d} for c, d in COMMANDS if "/" + c not in ADMIN_ONLY])


def set_menu(uid):
    """A user's private chat id is their user id; groups keep the full menu. Guests get the short
    menu; admins get any per-chat menu deleted, so a promoted guest sees the full one again."""
    scope = json.dumps({"type": "chat", "chat_id": uid})
    try:
        if uid in GUESTS:
            get_json(API + "setMyCommands", {"commands": GUEST_CMDS, "scope": scope})
        else:
            get_json(API + "deleteMyCommands", {"scope": scope})
    except Exception as e:  # e.g. this user never opened a chat with the bot
        print(f"menu for {uid}:", e, flush=True)


def handle_button(q):
    """A tap on an inline button: treat its data as if the user had typed it."""
    if q.get("from", {}).get("id") not in ALLOWED:
        return
    get_json(API + "answerCallbackQuery", {"callback_query_id": q["id"]})  # stops the button's spinner
    m, data = q.get("message") or {}, q.get("data", "")
    chat = m.get("chat", {}).get("id")
    if not chat:
        return
    if not data.startswith("/"):  # answer to a question: drop its buttons so it can't be tapped twice
        get_json(API + "editMessageReplyMarkup", {"chat_id": chat, "message_id": m["message_id"]})
        if chat not in pending:
            return send(chat, "That question expired. Send the title again.")
    handle({"chat": {"id": chat}, "from": q["from"], "text": data})


def main():
    """Startup chores, then long-poll Telegram for updates forever."""
    if not TOKEN:
        sys.exit("Set TELEGRAM_TOKEN (from @BotFather).")
    if not ALLOWED:
        print("TELEGRAM_USER_IDS empty: message the bot and your id is printed here.", flush=True)
    try:  # the "Menu" button in Telegram
        get_json(API + "setMyCommands", {"commands": json.dumps([{"command": c, "description": d} for c, d in COMMANDS])})
    except Exception as e:
        print("setMyCommands:", e, flush=True)
    for uid in ALLOWED:
        set_menu(uid)
    try:
        announce_back()
    except Exception as e:
        print("announce_back:", e, flush=True)
    try:
        vpn_cleanup()
    except Exception as e:
        print("vpn_cleanup:", e, flush=True)
    offset = 0
    while True:
        try:
            # long poll: Telegram holds the request up to 50 s until something arrives
            for u in get_json(API + f"getUpdates?timeout=50&offset={offset}", timeout=70)["result"]:
                offset = u["update_id"] + 1  # confirms this update so it isn't sent again
                if "message" in u:
                    handle(u["message"])
                elif "callback_query" in u:
                    handle_button(u["callback_query"])
        except Exception as e:
            print("error:", e, flush=True)
            time.sleep(5)


def test():
    """Self-check (python3 bot.py --test). Fakes Telegram, qBittorrent, the tunnel and subprocesses;
    only ffmpeg/ffprobe run for real."""
    import io, tempfile
    global PLEX_TOKEN
    PLEX_TOKEN = None  # never ask the real Plex (from .env) to scan during tests
    assert safe_name('../a/b:c?') == "abc"
    assert safe_name(" ... ") == "Untitled"
    assert plex_name({"title": "M/A*S*H", "year": "1970"}) == "MASH (1970)"
    assert plex_name({"title": "Nosferatu", "year": ""}) == "Nosferatu"
    global SHOWS, MOVIES
    MOVIES, SHOWS = Path("/M"), Path("/S")
    assert dest_for({"title": "Nosferatu", "year": "1922"}, "movie", ".mp4") == Path("/M/Nosferatu (1922)/Nosferatu (1922).mp4")
    assert dest_for({"title": "Bonanza - S02E05", "year": ""}, "show", ".mkv") == Path("/S/Bonanza/Season 02/Bonanza - S02E05.mkv")
    assert KINDS.get("TV show".lower().split()[0]) == "show" and KINDS["1"] == "movie"
    real_download = download
    sent = []
    btns = []
    globals()["send"] = lambda c, t, buttons=None: sent.append(t) or btns.append(buttons)
    globals()["SITE_URL"] = "https://site.test"
    globals()["site_search"] = lambda q: [{"name": "A.2001.1080p", "magnet": "magnet:?a", "size": "1 GB", "seeds": "9"},
                                          {"name": "B.720p", "magnet": "magnet:?b", "size": "2 GB", "seeds": "3"}]
    got = []
    globals()["download"] = lambda c, item, kind: got.append((item.get("torrent"), kind))
    ALLOWED.add(7)
    msg = lambda t: handle({"chat": {"id": 1}, "from": {"id": 7}, "text": t})
    # a plain title searches the torrent site: results as buttons, then movie/show, then download
    msg("x")
    time.sleep(0.1)
    assert pending[1][0] == "pick" and btns[-1] == [[("1. 1 GB · 9🌱 · A.2001.1080p", "1")], [("2. 2 GB · 3🌱 · B.720p", "2")]]
    assert pending[1][1][0]["title"] == "A" and pending[1][1][0]["year"] == "2001"
    msg("2")
    assert pending[1][0] == "kind" and "movie or a TV show" in sent[-1]
    msg("TV show")
    time.sleep(0.1)
    assert got == [("magnet:?b", "show")] and 1 not in pending
    msg("x"); time.sleep(0.1); msg("1"); msg("movie")
    time.sleep(0.1)
    assert got[-1] == ("magnet:?a", "movie")
    globals()["site_search"] = lambda q: []
    msg("nothing"); time.sleep(0.1)
    assert sent[-1] == "No torrents found for “nothing”." and 1 not in pending
    globals()["SITE_URL"] = None
    msg("x"); time.sleep(0.1)
    assert sent[-1] == "No site set. Use /site_url <url> first."
    globals()["SITE_URL"] = "https://site.test"
    globals()["site_search"] = lambda q: [{"name": "A.2001.1080p", "magnet": "magnet:?a", "size": "1 GB", "seeds": "9"},
                                          {"name": "B.720p", "magnet": "magnet:?b", "size": "2 GB", "seeds": "3"}]
    orig = urllib.request.urlopen
    msg("/cancel")
    assert sent[-1] == "Nothing to cancel."
    msg("/start")
    assert all(f"/{c}" in sent[-1] for c, _ in COMMANDS)
    # /vpn: kickstarts the right launchd job, then reports the IP
    global VPN_WAIT
    VPN_WAIT, calls = 0, []
    orig_run = subprocess.run
    subprocess.run = lambda cmd, **k: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")
    urllib.request.urlopen = lambda *a, **k: io.BytesIO(b"146.70.1.2")
    restart_vpn(1)
    assert calls[0][-1] == f"gui/{os.getuid()}/com.plexbot.wireproxy" and calls[0][1:3] == ["kickstart", "-k"]
    assert sent[-1] == "VPN back up ✅ public IP 146.70.1.2"
    subprocess.run = lambda cmd, **k: subprocess.CompletedProcess(cmd, 113, "", "Could not find service")
    restart_vpn(1)
    assert sent[-1] == "VPN restart failed: Could not find service"
    # /status with a running download, VPN and Plex answering
    os.environ["HTTPS_PROXY"] = "http://127.0.0.1:1"
    urllib.request.urlopen = lambda *a, **k: io.BytesIO(b"146.70.1.2")
    active[1] = [{"stop": threading.Event(), "name": "Z", "size": 200 << 20, "done": 50 << 20, "t0": time.time() - 100}]
    st = status_text()
    assert re.search(r"Z: 25% \(50/200 MB\) at 51[12] KB/s, ~6 min left", st) and "VPN: up (146.70.1.2)" in st and "Plex: running" in st, st
    msg("/status@some_bot")
    time.sleep(0.1)
    assert sent[-1] == st
    active[1] = []

    def boom(*a, **k):
        raise OSError("down")
    urllib.request.urlopen = boom
    st = status_text()
    assert "No downloads running." in st and "VPN: not passing traffic (down)" in st and "Plex: not responding" in st
    assert "⚠️ Tailscale: not answering" in st, st  # subprocess.run is faked to print nothing here
    # /disk: two folders on the same drive are reported once
    MOVIES, SHOWS = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
    d = disk_text()
    assert d.count("💾") == 1 and "free of" in d and "% used" in d, d
    SHOWS = Path("/nonexistent-plexbot")
    assert "⚠️ /nonexistent-plexbot" in disk_text()
    MOVIES.rmdir()
    assert human(3 * 2**40) == "3.00 TB" and human(5 * 2**30) == "5 GB" and human(7 << 20) == "7 MB"
    # /plex_*: stop waits for exit, start opens the app and waits for Plex to answer
    global PLEX_WAIT
    PLEX_WAIT, calls = 1, []
    subprocess.run = lambda cmd, **k: calls.append(cmd) or subprocess.CompletedProcess(cmd, 1 if "pgrep" in cmd[0] else 0, "", "")
    urllib.request.urlopen = lambda *a, **k: io.BytesIO(b"")
    plex_ctl(1, "restart")
    assert [c[0] for c in calls] == ["/usr/bin/pkill", "/usr/bin/pgrep", "/usr/bin/open"] and sent[-1] == "Plex is up ✅", calls
    calls.clear()
    plex_ctl(1, "stop")
    assert [c[0] for c in calls] == ["/usr/bin/pkill", "/usr/bin/pgrep"] and sent[-1].startswith("Plex stopped")
    subprocess.run = lambda cmd, **k: subprocess.CompletedProcess(cmd, 1, "", "Unable to find application")
    msg("/plex_start")
    time.sleep(0.1)
    assert sent[-1] == "Plex start failed: Unable to find application", sent[-1]
    # /restart_mac: needs a YES within 60 s, then runs exactly the allowed sudo command
    global REBOOT_DELAY, BACK_NOTE, EXIT
    REBOOT_DELAY, calls = 0, []
    BACK_NOTE = Path(tempfile.mkdtemp()) / ".restarting"  # never touch the real note in tests
    subprocess.run = lambda cmd, **k: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")
    msg("/restart_mac")
    assert "Confirm within 60 s" in sent[-1] and btns[-1] == [[("✅ Yes, restart", "yes"), ("✖️ Cancel", "no")]] and not calls
    msg("YES")
    time.sleep(0.1)
    assert calls == [REBOOT] and sent[-1].startswith("Restarting the Mac mini") and BACK_NOTE.read_text() == "1"
    BACK_NOTE.unlink()
    calls.clear()
    msg("/restart_mac"); msg("no")
    assert sent[-1] == "Restart cancelled." and not calls
    msg("/restart_mac"); pending[1] = ("reboot", time.time() - 61); msg("yes")
    assert sent[-1] == "Restart cancelled." and not calls
    # guests: admin commands refused, reduced help, can't confirm someone else's reboot
    GUESTS.add(8); ALLOWED.add(8)
    gmsg = lambda t: handle({"chat": {"id": 1}, "from": {"id": 8}, "text": t})
    for c in ADMIN_ONLY:
        gmsg(c)
        assert sent[-1] == "Sorry, only admins can use that command." and not calls, c
    gmsg("/help")
    assert "/status" in sent[-1] and "/vpn" not in sent[-1] and btns[-1] == GUEST_PANEL
    msg("/restart_mac"); gmsg("yes")
    assert sent[-1] == "Restart cancelled." and not calls
    GUESTS.discard(8)
    # "Hola" from a stranger: admins get add buttons; a tap adds them and saves .env
    global ENV_FILE
    real_get_json, ENV_FILE = get_json, Path(tempfile.mkdtemp()) / ".env"
    ENV_FILE.write_text("TELEGRAM_TOKEN=x\nTELEGRAM_USER_IDS=7\n# keep me\n")
    menus = []
    globals()["get_json"] = lambda url, data=None, timeout=60: menus.append((url.rsplit("/", 1)[1], data)) or {}
    tos = []
    globals()["send"] = lambda c, t, buttons=None: tos.append(c) or sent.append(t) or btns.append(buttons)
    stranger = lambda t: handle({"chat": {"id": 99}, "from": {"id": 99, "first_name": "Ana", "username": "ana"}, "text": t})
    stranger("hi")
    assert not tos
    stranger("¡Hola!")
    assert 7 in tos and "Ana (@ana), user id 99" in sent[-2] and tos[-1] == 99
    assert ("👑 Add as admin", "/add_admin 99") in btns[-2][0]
    n = len(sent); stranger("hola"); assert len(sent) == n  # asked once per run
    GUESTS.add(8)
    gmsg("/add_admin 99")  # guests can't add people
    assert sent[-1] == "Sorry, only admins can use that command." and 99 not in ALLOWED
    msg("/add_guest 99")
    assert 99 in GUESTS and 99 in ALLOWED and sent[-2] == "Added 99 as guest ✅" and tos[-1] == 99
    env = lambda: dict(l.split("=", 1) for l in ENV_FILE.read_text().splitlines() if "=" in l)
    ids = lambda k: set(env()[k].split(","))
    assert ENV_FILE.read_text().startswith("TELEGRAM_TOKEN=x\nTELEGRAM_USER_IDS=") and "# keep me\n" in ENV_FILE.read_text()
    assert ids("TELEGRAM_GUEST_IDS") == {"8", "99"} and "7" in ids("TELEGRAM_USER_IDS") and menus[-1][0] == "setMyCommands"
    msg("/add_admin 99")
    assert 99 not in GUESTS and {"7", "99"} <= ids("TELEGRAM_USER_IDS") and ids("TELEGRAM_GUEST_IDS") == {"8"}
    assert menus[-1][0] == "deleteMyCommands"
    msg("/add_guest 7"); assert sent[-1] == "You can't change your own role." and 7 not in GUESTS
    msg("/add_guest abc"); assert sent[-1].startswith("Usage")
    globals()["get_json"] = real_get_json
    globals()["send"] = lambda c, t, buttons=None: sent.append(t) or btns.append(buttons)
    ALLOWED.discard(99)
    subprocess.run = lambda cmd, **k: subprocess.CompletedProcess(cmd, 1, "", "sudo: a password is required")
    msg("/restart_mac"); msg("si")
    time.sleep(0.1)
    assert sent[-1].startswith("Restart failed: sudo: a password is required"), sent[-1]
    assert not BACK_NOTE.exists()  # failed reboot must not leave a note
    # /restart_bot: exits after the delay, leaves a note, says "back online" on next start
    exits = []
    EXIT = exits.append
    msg("/restart_bot")
    time.sleep(0.1)
    assert exits == [0] and BACK_NOTE.read_text() == "1" and sent[-1] == "Restarting the bot…"
    announce_back()
    assert sent[-1] == "Back online ✅" and not BACK_NOTE.exists()
    announce_back()  # no note -> nothing sent (crash restarts stay quiet)
    assert sent[-1] == "Back online ✅" and len([x for x in sent if x == "Back online ✅"]) == 1
    BACK_NOTE.parent.rmdir()
    # buttons: panel, pick list, movie/show, taps routed like typed text, stale taps, strangers
    msg("/menu")
    assert sent[-1] == HELP and btns[-1] == PANEL
    assert all(len(d.encode()) <= 64 for row in PANEL for _, d in row)  # Telegram's callback_data limit
    assert {d for row in PANEL for _, d in row} == {f"/{c}" for c, _ in COMMANDS} - {"/menu"}  # every command on the panel
    api = []
    globals()["get_json"] = lambda url, data=None, **k: api.append((url.rsplit("/", 1)[1], data)) or {}
    tap = lambda data, mid=5, uid=7: handle_button({"id": "q", "from": {"id": uid}, "data": data,
                                                    "message": {"chat": {"id": 1}, "message_id": mid}})
    msg("x")
    time.sleep(0.1)
    assert btns[-1][1] == [("2. 2 GB · 3🌱 · B.720p", "2")]
    tap("2")
    assert api[0][0] == "answerCallbackQuery" and api[1] == ("editMessageReplyMarkup", {"chat_id": 1, "message_id": 5})
    assert pending[1][0] == "kind" and btns[-1] == [[("🎬 Movie", "movie"), ("📺 TV show", "show")]]
    tap("movie")
    time.sleep(0.1)
    assert got[-1] == ("magnet:?b", "movie")
    tap("show")  # same question tapped again later
    assert sent[-1] == "That question expired. Send the title again."
    api.clear()
    tap("/disk")  # panel buttons stay usable: no edit
    assert [a[0] for a in api] == ["answerCallbackQuery"] and sent[-1] == disk_text()
    n = len(sent)
    tap("/status", uid=666)
    assert len(sent) == n and len(api) == 1  # stranger: ignored completely
    subprocess.run, urllib.request.urlopen = orig_run, orig
    with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as f:
        f.write('# c\nPB_T1="a=b"\n\nPB_T2 = x \nbad line\n')
    os.environ["PB_T2"] = "keep"
    load_env(f.name)
    os.unlink(f.name)
    assert os.environ["PB_T1"] == "a=b" and os.environ["PB_T2"] == "keep"
    # audio fix: only bad tracks re-encoded, 7.1 downmixed to 5.1, fine files untouched
    st = [{"codec_type": "video", "codec_name": "hevc"}, {"codec_type": "audio", "codec_name": "aac", "channels": 2},
          {"codec_type": "audio", "codec_name": "truehd", "channels": 8}]
    c = audio_fix_cmd("i", "o", "matroska", st)
    assert c[c.index("-c:a:1"):c.index("-f")] == ["-c:a:1", "eac3", "-b:a:1", "640k", "-ac:a:1", "6"] and "-c:a:0" not in c
    assert audio_fix_cmd("i", "o", "mp4", st[:2]) is None and "0:t?" not in audio_fix_cmd("i", "o", "mp4", st)
    # real ffmpeg: DTS in .avi -> .mkv with EAC3; garbage keeps the original
    d = Path(tempfile.mkdtemp())
    src, dest = d / "M.avi.part", d / "M.avi"
    subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc=d=1:s=64x64", "-f", "lavfi", "-i",
                    "sine=d=1:r=48000", "-c:v", "mpeg4", "-c:a", "dca", "-strict", "-2", "-ac", "2", "-f", "avi", str(src)], check=True)
    job = {"stop": threading.Event(), "name": "M"}
    final, note = tv_ready(job, src, dest)
    assert final == d / "M.mkv" and sorted(p.name for p in d.iterdir()) == ["M.mkv"], list(d.iterdir())
    assert [s["codec_name"] for s in probe(final) if s["codec_type"] == "audio"] == ["eac3"]
    assert "Video is mpeg4" in note and "Audio converted" in note, note
    final.unlink()
    src.write_bytes(b"junk")
    final, note = tv_ready(job, src, dest)
    assert final == dest and dest.read_bytes() == b"junk" and "kept the original" in note, note
    dest.unlink()
    d.rmdir()
    job["stop"].set()
    try:
        run_cancellable([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "sine", "-f", "null", "-"], job)
        assert False, "should cancel"
    except Cancelled:
        pass
    # torrents: release names -> Plex names
    for rel, want in [("Nueve.Reinas.2000.1080p.BluRay.x264-GRP.torrent", ("Nueve Reinas", "2000")),
                      ("2001.A.Space.Odyssey.1968.720p", ("2001 A Space Odyssey", "1968")),
                      ("Blade Runner 2049 (2017) [1080p]", ("Blade Runner 2049", "2017")),
                      ("Los.Simuladores.S01.COMPLETE.720p", ("Los Simuladores", "")), ("Relatos Salvajes", ("Relatos Salvajes", ""))]:
        assert (lambda p: (p["title"], p["year"]))(parse_release(rel)) == want, (rel, parse_release(rel))
    body, ctype = multipart({"tags": "t"}, {"torrents": b"d8:announce"})
    assert ctype.split("=")[1].encode() in body and b'name="tags"\r\n\r\nt\r\n' in body and b"\r\n\r\nd8:announce\r\n" in body
    # magnet in chat -> movie/show question, carries the link
    msg("magnet:?xt=urn:btih:abc&dn=Nueve.Reinas.2000.1080p")
    assert pending[1][0] == "kind" and pending[1][1]["title"] == "Nueve Reinas" and pending[1][1]["torrent"].startswith("magnet:")
    msg("show")
    time.sleep(0.1)
    assert got[-1] == ("magnet:?xt=urn:btih:abc&dn=Nueve.Reinas.2000.1080p", "show") and 1 not in pending
    global STAGING, TORRENT_POLL
    # full torrent run against a fake qBittorrent and a fake tunnel/Tailscale
    MOVIES, SHOWS, STAGING = (Path(tempfile.mkdtemp()) for _ in range(3))
    (STAGING / "Pack/sub").mkdir(parents=True)
    for f, n in [("Pack/S.S01E01.mkv", 5), ("Pack/S.S01E02.mkv", 5), ("Pack/sample.mkv", 1), ("Pack/sub/x.nfo", 1)]:
        (STAGING / f).write_bytes(b"v" * n)
    ev, prefs, states, net = [], {}, iter(["metaDL", "downloading", "stalledUP"]), {"ts": "Running", "wg": False}

    def fake_qb(path, data=None, files=None):
        if path == "app/setPreferences":
            prefs.update(json.loads(data["json"]))
            return ev.append("bind " + prefs["current_network_interface"]) or "Ok."
        if path == "app/preferences":
            return prefs
        if path.startswith("torrents/info"):
            return [{"hash": "h", "name": "Los.Simuladores.S01", "state": next(states), "progress": 0, "size": 10,
                     "downloaded": 5, "save_path": str(STAGING), "content_path": str(STAGING / "Pack")}]
        if path.startswith("torrents/files"):
            return [{"name": f"Pack/{n}", "size": 5} for n in ("S.S01E01.mkv", "S.S01E02.mkv", "sample.mkv")] + [{"name": "Pack/sub/x.nfo", "size": 1}]
        ev.append(path)
        return "Ok."

    def fake_run(cmd, **k):
        out, err, rc = "", "", 0
        if cmd[:len(WG)] == WG:
            assert cmd[-1] == WG_CONF
            rc = 0 if (cmd[-2] == "up") != net["wg"] and not (cmd[-2] == "up" and net.get("broken")) else 1
            if cmd[-2] == "up" and not rc:
                net["wg"], err = True, "[#] wireguard-go utun\n[+] Interface for torrent is utun7\n"
                net["ts"] = "Stopped"  # pretend the tunnel knocked Tailscale off
            elif not rc:
                net["wg"] = False
            if not rc:
                ev.append("wg " + cmd[-2])
        elif cmd[0] == "/usr/bin/curl":
            assert cmd[cmd.index("--interface") + 1] == "utun7" and "--noproxy" in cmd
            rc, out = (0, "89.45.7.22") if net["wg"] and not net.get("dead") else (7, "")
        elif cmd[0] == TAILSCALE:
            if cmd[1] == "up":
                net["ts"] = "Running"
                ev.append("tailscale up")
            out = json.dumps({"BackendState": net["ts"]})
        else:
            return orig_run(cmd, **k)  # real ffprobe/ffmpeg for tv_ready
        return subprocess.CompletedProcess(cmd, rc, out, err)
    globals()["qb"], TORRENT_POLL = fake_qb, 0
    globals()["qb_ready"] = lambda: "v5"
    subprocess.run = fake_run
    real_download(1, {"title": "Los Simuladores", "year": "", "torrent": "magnet:?x"}, "show")
    assert sent[-1].startswith("Added to Plex ✅ Los Simuladores"), sent[-1]
    assert sorted(p.name for p in SHOWS.rglob("*.mkv")) == ["Los Simuladores - S01E01.mkv", "Los Simuladores - S01E02.mkv"]
    assert not (STAGING / "Pack").exists() and prefs["proxy_type"] == "None" and not net["wg"] and net["ts"] == "Running"
    assert ev == ["wg up", "bind utun7", "torrents/add", "torrents/delete", "bind lo0", "wg down", "tailscale up"], ev
    # two torrents share one tunnel; it closes after the last
    ev.clear()
    assert vpn_up() == vpn_up() == ("utun7", "89.45.7.22") and ev == ["wg up"]
    assert vpn_down() == "" and net["wg"] and vpn_down() == "" and ev[-2:] == ["wg down", "tailscale up"], ev
    # qBittorrent ignores the interface setting -> no torrent added, tunnel closed again
    ev.clear()
    globals()["qb"] = lambda path, data=None, files=None: ev.append(path) or ({} if path == "app/preferences" else "Ok.")
    real_download(1, {"title": "X", "year": "", "torrent": "magnet:?x"}, "movie")
    assert any("didn't take the VPN settings" in x for x in sent[-2:]) and "torrents/add" not in ev and "wg down" in ev, (sent[-2:], ev)
    # tunnel won't start -> no torrent added
    ev.clear()
    net["broken"] = True
    real_download(1, {"title": "X", "year": "", "torrent": "magnet:?x"}, "movie")
    assert "tunnel didn't start" in sent[-1] and "torrents/add" not in ev, sent[-1]
    # tunnel up but no traffic -> closed again, Tailscale restored, no torrent
    global TUNNEL_WAIT
    ev.clear()
    net.update(broken=False, dead=True, ts="Running")
    TUNNEL_WAIT, orig_sleep, time.sleep = 2, time.sleep, lambda s: None
    real_download(1, {"title": "X", "year": "", "torrent": "magnet:?x"}, "movie")
    time.sleep = orig_sleep
    assert "isn't passing traffic" in sent[-1] and "torrents/add" not in ev and not net["wg"], sent[-1]
    assert ev[-2:] == ["wg down", "tailscale up"] and tunnel["users"] == 0, ev
    subprocess.run = orig_run
    for d in (MOVIES, SHOWS, STAGING):
        shutil.rmtree(d)
    print("ok")


if __name__ == "__main__":
    test() if "--test" in sys.argv else main()
