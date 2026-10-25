import os
import sys
import json
import re
import time
import queue
import atexit
import socket
import shutil
import hashlib
import importlib.util
import sqlite3
import tempfile
import threading
import subprocess
import unicodedata
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple, Callable, NamedTuple
from urllib.parse import urlparse, parse_qs
try:
    from platformdirs import user_config_dir, user_data_dir
    from rich.console import Console, Group
    from rich.padding import Padding
    from rich.progress_bar import ProgressBar
    from rich.rule import Rule
    from rich.spinner import Spinner
    from rich.table import Table
    from rich.text import Text
    from yt_dlp import YoutubeDL
except ImportError as e:
    sys.exit(f"Missing Python package: {e.name}\n  pip install rich yt-dlp platformdirs")
if os.name == "nt":
    import msvcrt
else:
    import select
    import termios
    import tty
APP_NAME   = "music-cli"
SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_DIR = Path(user_config_dir(APP_NAME))
DATA_DIR   = Path(user_data_dir(APP_NAME))
CONFIG_DIR.mkdir(parents=True, exist_ok=True)
DATA_DIR.mkdir(parents=True, exist_ok=True)
ACCENT = "cyan"
MUTED  = "grey58"
FAINT  = "grey27"
console = Console(highlight=False)
def say(text: str, style: str = MUTED):
    console.print(Text(f"  {text}", style=style))
def fail(text: str):
    console.print(Text(f"  ✕  {text}", style="red"))
WARNED = False
def warn(text: str):
    global WARNED
    WARNED = True
    console.print(Text(f"  !  {text}", style="yellow"))
def pause():
    say("Press Enter to continue")
    input()
def hint_text(pairs, indent: int = 2) -> Text:
    t = Text(" " * indent, no_wrap=True, overflow="ellipsis")
    for i, (key, label) in enumerate(pairs):
        if i:
            t.append("   ")
        t.append(key, style=ACCENT)
        t.append(f" {label}", style=MUTED)
    return t
def migrate_legacy():
    for name, dest in (("config.json", CONFIG_DIR / "config.json"),
                       ("music.db",    DATA_DIR / "music.db")):
        old = SCRIPT_DIR / name
        if old.exists() and not dest.exists():
            shutil.copy2(old, dest)
def default_music_dir() -> Path:
    if os.name == "nt":
        music = Path.home() / "Music"
    elif sys.platform == "darwin":
        music = Path.home() / "Music"
    else:
        xdg = os.environ.get("XDG_MUSIC_DIR")
        music = Path(xdg) if xdg else Path.home() / "Music"
    music.mkdir(parents=True, exist_ok=True)
    return music
def sanitize(title: str) -> str:
    bad = '\\/:*?"<>|'
    s = "".join(c for c in title
                if c not in bad and unicodedata.category(c)[0] != "C")
    return s.strip(" .") or "untitled"
def video_id(url: str) -> str:
    p = urlparse(url)
    q = parse_qs(p.query)
    if q.get("v"):
        return q["v"][0]
    tail = p.path.rstrip("/").rsplit("/", 1)[-1]
    return tail or hashlib.md5(url.encode()).hexdigest()[:11]
def file_stem(title: str, url: str) -> str:
    return f"{sanitize(title)} [{sanitize(video_id(url))}]"
def fmt(s) -> str:
    s = int(s) if s else 0
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"
AUDIO_FORMATS  = ("opus", "m4a", "mp3", "flac", "wav", "vorbis", "aac")
AUDIO_EXT      = {"vorbis": "ogg"}
THUMB_FORMATS  = ("opus", "m4a", "mp3", "flac", "vorbis")
REPEAT_MODES   = ("off", "one", "all")
CONFIG_VERSION = 2
def _int_range(lo: int, hi: int):
    def parse(v):
        try:
            n = int(v)
        except ValueError:
            raise ValueError("must be a whole number") from None
        if not lo <= n <= hi:
            raise ValueError(f"must be between {lo} and {hi}")
        return n
    return parse
def _choice(options):
    def parse(v):
        v = str(v).strip().lower()
        if v not in options:
            raise ValueError("choose one of: " + ", ".join(options))
        return v
    return parse
def _bool(v):
    v = str(v).strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    raise ValueError("enter yes or no")
def _dir(v):
    try:
        p = Path(str(v)).expanduser()
        p.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise ValueError(f"cannot use that directory ({e.strerror or e})") from None
    return str(p)
def _command(v):
    v = str(v).strip()
    if not v or not shutil.which(v):
        raise ValueError("command not found on PATH")
    return v
def _text(v):
    v = str(v).strip()
    if not v:
        raise ValueError("must not be empty")
    return v
def _cookies(v):
    v = str(v).strip().strip("'\"")
    if v.lower() in ("", "none", "off", "clear", "remove"):
        return ""
    p = Path(v).expanduser()
    if not p.is_file():
        raise ValueError("file not found (enter 'none' to clear)")
    try:
        head = p.read_text(encoding="utf-8", errors="ignore")[:4096]
    except OSError as e:
        raise ValueError(f"cannot read that file ({e.strerror or e})") from None
    if "\t" not in head and "# Netscape HTTP Cookie File" not in head:
        raise ValueError("not a Netscape-format cookies.txt file")
    return str(p.resolve())
SCHEMA = {
    "download_dir":   _dir,
    "audio_format":   _choice(AUDIO_FORMATS),
    "audio_quality":  _text,
    "player":         _command,
    "search_limit":   _int_range(1, 25),
    "search_timeout": _int_range(5, 120),
    "history_length": _int_range(5, 200),
    "volume":         _int_range(0, 130),
    "repeat_mode":    _choice(REPEAT_MODES),
    "auto_download":  _bool,
    "cookies_file":   _cookies,
    "embed_thumbnail": _bool,
}
LABELS = {
    "download_dir":   "Download folder",
    "audio_format":   "Audio format",
    "audio_quality":  "Audio quality",
    "player":         "Player",
    "search_limit":   "Search results",
    "search_timeout": "Search timeout",
    "history_length": "History length",
    "volume":         "Volume",
    "repeat_mode":    "Repeat mode",
    "auto_download":  "Auto-download",
    "cookies_file":   "Cookies file",
    "embed_thumbnail": "Embed thumbnail",
}
SETTING_HELP = {
    "download_dir":   "Folder for downloaded songs",
    "audio_format":   ", ".join(AUDIO_FORMATS),
    "audio_quality":  "yt-dlp format selector",
    "player":         "mpv executable name or path",
    "search_limit":   "1 to 25 results per search",
    "search_timeout": "5 to 120 seconds",
    "history_length": "5 to 200 entries",
    "volume":         "0 to 130, applied immediately",
    "repeat_mode":    ", ".join(REPEAT_MODES),
    "auto_download":  "yes or no",
    "cookies_file":   "optional cookies.txt for age-restricted videos; 'none' clears",
    "embed_thumbnail": "cover art in downloads; opus, flac, vorbis need mutagen",
}
def display_value(key: str, value: Any) -> str:
    if isinstance(value, bool):
        return "on" if value else "off"
    if key == "volume":
        return f"{value}%"
    if key == "search_timeout":
        return f"{value} s"
    if key == "cookies_file" and not value:
        return "not set"
    return str(value)
@contextmanager
def raw_keys():
    if os.name == "nt" or not sys.stdin.isatty():
        yield
        return
    fd  = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
_SPECIAL = {" ": "SPACE", "\r": "ENTER", "\n": "ENTER", "\t": "TAB",
            "\x7f": "BS", "\x08": "BS", "\x1b": "ESC", "#": "SHARP"}
_ARROWS  = {"A": "UP", "B": "DOWN", "C": "RIGHT", "D": "LEFT", "H": "HOME", "F": "END"}
_TILDE   = {"1": "HOME", "2": "INS", "3": "DEL", "4": "END",
            "5": "PGUP", "6": "PGDWN", "7": "HOME", "8": "END"}
_MODS    = {"2": "shift+", "3": "alt+", "4": "shift+alt+",
            "5": "ctrl+", "6": "ctrl+shift+", "7": "ctrl+alt+"}
_WIN_KEYS = {72: "UP", 80: "DOWN", 75: "LEFT", 77: "RIGHT", 73: "PGUP",
             81: "PGDWN", 71: "HOME", 79: "END", 82: "INS", 83: "DEL"}
def _key_name(ch: str) -> Optional[str]:
    if not ch:
        return None
    if ch in _SPECIAL:
        return _SPECIAL[ch]
    if ord(ch) < 32:
        return f"ctrl+{chr(ord(ch) + 96)}"
    return ch
def _read_more(fd: int, wait: float = 0.03) -> str:
    if select.select([fd], [], [], wait)[0]:
        return os.read(fd, 1).decode(errors="ignore")
    return ""
def read_key(timeout: float) -> Optional[str]:
    if not sys.stdin.isatty():
        time.sleep(timeout)
        return None
    if os.name == "nt":
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):
                    return _WIN_KEYS.get(ord(msvcrt.getwch()))
                return _key_name(ch)
            time.sleep(0.02)
        return None
    fd = sys.stdin.fileno()
    if not select.select([fd], [], [], timeout)[0]:
        return None
    raw = os.read(fd, 1)
    if not raw:
        raise KeyboardInterrupt
    if raw[0] >= 0xC0:
        extra = 1 if raw[0] < 0xE0 else 2 if raw[0] < 0xF0 else 3
        while extra and select.select([fd], [], [], 0.05)[0]:
            raw += os.read(fd, 1)
            extra -= 1
    ch = raw.decode(errors="ignore")
    if ch != "\x1b":
        return _key_name(ch)
    nxt = _read_more(fd)
    if not nxt:
        return "ESC"
    if nxt == "O":
        return _ARROWS.get(_read_more(fd))
    if nxt == "[":
        params = ""
        while True:
            c = _read_more(fd)
            if not c:
                return None
            if "@" <= c <= "~":
                break
            params += c
        parts  = params.split(";")
        prefix = _MODS.get(parts[1], "") if len(parts) > 1 else ""
        name   = _TILDE.get(parts[0]) if c == "~" else _ARROWS.get(c)
        return prefix + name if name else None
    name = _key_name(nxt)
    return f"alt+{name}" if name else None
class Config:
    DEFAULTS = {
        "audio_format":   "opus",
        "audio_quality":  "bestaudio[acodec=opus]/bestaudio",
        "player":         "mpv",
        "search_limit":   5,
        "search_timeout": 20,
        "history_length": 20,
        "volume":         100,
        "repeat_mode":    "off",
        "auto_download":  True,
        "cookies_file":   "",
        "embed_thumbnail": False,
        "config_version": CONFIG_VERSION,
    }
    def __init__(self):
        self.path  = CONFIG_DIR / "config.json"
        self._data = self._load()
    def _load(self) -> Dict[str, Any]:
        base = {**self.DEFAULTS, "download_dir": str(default_music_dir())}
        if not self.path.exists():
            return base
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict):
                raise json.JSONDecodeError("not an object", "", 0)
        except json.JSONDecodeError:
            warn("Config is corrupted. Using defaults.")
            return base
        ver = saved.get("config_version", 1)
        if not isinstance(ver, int) or ver < 2:
            saved.pop("embed_thumbnail", None)
            if saved.get("audio_format") == "mp3":
                saved["audio_format"] = "opus"
        for key, value in saved.items():
            parser = SCHEMA.get(key)
            if parser is None:
                base[key] = value
                continue
            try:
                base[key] = parser(str(value))
            except ValueError as err:
                warn(f"Ignoring saved {key}: {err}")
        base["config_version"] = CONFIG_VERSION
        return base
    def save(self):
        self.path.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)
    def set(self, key: str, value: Any):
        self._data[key] = value
        self.save()
class DB:
    def __init__(self, path: Path):
        self.path = path
        with self._conn() as c:
            c.executescript('''
                CREATE TABLE IF NOT EXISTS songs (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    url         TEXT UNIQUE NOT NULL,
                    url_hash    TEXT UNIQUE NOT NULL,
                    title       TEXT NOT NULL,
                    uploader    TEXT,
                    duration    INTEGER,
                    local_path  TEXT,
                    downloaded  INTEGER DEFAULT 0,
                    played_at   TEXT,
                    last_played TEXT,
                    play_count  INTEGER DEFAULT 1
                );
            ''')
    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()
    def record_play(self, url, title, uploader, duration, local_path=None):
        h   = hashlib.md5(url.encode()).hexdigest()[:12]
        now = datetime.now().isoformat()
        with self._conn() as c:
            if c.execute('SELECT 1 FROM songs WHERE url_hash=?', (h,)).fetchone():
                c.execute(
                    '''UPDATE songs
                       SET last_played=?, play_count=play_count+1,
                           local_path=COALESCE(?, local_path),
                           downloaded=CASE WHEN ? IS NOT NULL THEN 1 ELSE downloaded END
                       WHERE url_hash=?''',
                    (now, local_path, local_path, h)
                )
            else:
                c.execute(
                    '''INSERT INTO songs
                       (url, url_hash, title, uploader, duration, local_path,
                        downloaded, played_at, last_played)
                       VALUES (?,?,?,?,?,?,?,?,?)''',
                    (url, h, title, uploader, duration, local_path,
                     1 if local_path else 0, now, now)
                )
    def record_download(self, url, title, uploader, duration, path):
        h = hashlib.md5(url.encode()).hexdigest()[:12]
        with self._conn() as c:
            if c.execute('SELECT 1 FROM songs WHERE url_hash=?', (h,)).fetchone():
                c.execute('UPDATE songs SET local_path=?, downloaded=1 WHERE url_hash=?', (path, h))
            else:
                c.execute(
                    '''INSERT INTO songs
                       (url, url_hash, title, uploader, duration, local_path,
                        downloaded, play_count)
                       VALUES (?,?,?,?,?,?,1,0)''',
                    (url, h, title, uploader, duration, path)
                )
    def set_local_path(self, url, path):
        with self._conn() as c:
            c.execute('UPDATE songs SET local_path=?, downloaded=1 WHERE url=?', (path, url))
    def search_local(self, q) -> List[Dict]:
        with self._conn() as c:
            rows = c.execute(
                'SELECT * FROM songs WHERE LOWER(title) LIKE ? ORDER BY last_played DESC',
                (f"%{q.lower()}%",)
            ).fetchall()
        return [dict(r) for r in rows]
    def downloaded(self) -> List[Dict]:
        with self._conn() as c:
            rows = c.execute(
                'SELECT * FROM songs WHERE downloaded=1 AND local_path IS NOT NULL ORDER BY last_played DESC, id DESC'
            ).fetchall()
        return [dict(r) for r in rows if Path(r['local_path']).exists()]
    def history(self, limit=20) -> List[Dict]:
        with self._conn() as c:
            rows = c.execute(
                'SELECT * FROM songs WHERE last_played IS NOT NULL ORDER BY last_played DESC LIMIT ?', (limit,)
            ).fetchall()
        return [dict(r) for r in rows]
    def by_url(self, url) -> Optional[Dict]:
        with self._conn() as c:
            r = c.execute('SELECT * FROM songs WHERE url=?', (url,)).fetchone()
        return dict(r) if r else None
class MpvIPC:
    def __init__(self, path: str):
        self.path  = path
        self.dead  = False
        self._sock = None
        self._rf   = None
        self._wf   = None
        self._buf  = b""
    def connect(self, timeout=5.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                if os.name == "nt":
                    self._rf = open(self.path, "rb", buffering=0)
                    self._wf = open(self.path, "wb", buffering=0)
                else:
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    try:
                        s.connect(self.path)
                    except OSError:
                        s.close()
                        raise
                    self._sock = s
                return True
            except OSError:
                self.close()
                time.sleep(0.1)
        return False
    def send(self, data: bytes):
        if self._wf:
            self._wf.write(data)
        else:
            self._sock.sendall(data)
    def readline(self) -> bytes:
        if self._rf:
            return self._rf.readline()
        while b"\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                return b""
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        return line
    def close(self):
        for name in ("_sock", "_rf", "_wf"):
            h = getattr(self, name)
            setattr(self, name, None)
            try:
                if h:
                    h.close()
            except OSError:
                pass
class MpvController:
    PROPS = ("time-pos", "duration", "pause", "volume", "mute")
    def __init__(self, cmd: str, volume: int = 100, cookies: str = ""):
        self.cmd    = cmd
        self.volume = volume
        self.cookies = cookies
        self.proc: Optional[subprocess.Popen] = None
        self.ipc: Optional[MpvIPC] = None
        self.events: "queue.Queue" = queue.Queue()
        self.state: Dict[str, Any] = {}
        self._lock  = threading.Lock()
        self.sock   = (rf"\\.\pipe\{APP_NAME}-{os.getpid()}" if os.name == "nt"
                       else str(Path(tempfile.gettempdir()) / f"{APP_NAME}-{os.getpid()}.sock"))
    def alive(self) -> bool:
        return (self.proc is not None and self.proc.poll() is None
                and self.ipc is not None and not self.ipc.dead)
    def start(self) -> str:
        if self.alive():
            return "ok"
        self._cleanup()
        args = [
            self.cmd, "--idle=yes", "--no-config", "--no-video",
            "--force-window=no", "--no-terminal", f"--volume={self.volume}",
            f"--log-file={os.devnull}", f"--input-ipc-server={self.sock}",
        ]
        if self.cookies and Path(self.cookies).is_file():
            args.append(f"--ytdl-raw-options=cookies=%{len(self.cookies.encode())}%{self.cookies}")
        try:
            self.proc = subprocess.Popen(
                args, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        except FileNotFoundError:
            return "missing"
        except OSError:
            return "fail"
        ipc = MpvIPC(self.sock)
        if not ipc.connect():
            self._cleanup()
            return "fail"
        self.ipc    = ipc
        self.events = queue.Queue()
        self.state  = {}
        threading.Thread(target=self._reader, args=(ipc, self.events, self.state),
                         daemon=True).start()
        for i, prop in enumerate(self.PROPS, 1):
            self.command("observe_property", i, prop)
        return "ok"
    @staticmethod
    def _reader(ipc: MpvIPC, events: "queue.Queue", state: Dict[str, Any]):
        try:
            while True:
                line = ipc.readline()
                if not line:
                    break
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                ev = d.get("event")
                if ev == "property-change":
                    state[d.get("name")] = d.get("data")
                elif ev == "end-file":
                    events.put(("end", d.get("reason")))
        except (OSError, ValueError):
            pass
        finally:
            ipc.dead = True
            events.put(("dead", None))
    def command(self, *args) -> bool:
        if not self.ipc:
            return False
        try:
            with self._lock:
                self.ipc.send((json.dumps({"command": list(args)}) + "\n").encode())
            return True
        except OSError:
            return False
    def reset(self):
        self.state.clear()
        while True:
            try:
                self.events.get_nowait()
            except queue.Empty:
                break
    def _cleanup(self):
        if self.ipc:
            self.ipc.close()
            self.ipc = None
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
        self.proc = None
        if os.name != "nt":
            try:
                os.unlink(self.sock)
            except OSError:
                pass
    def shutdown(self):
        if self.proc and self.proc.poll() is None:
            self.command("quit")
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        self._cleanup()
class QuietLogger:
    """Keeps yt-dlp from writing over the full-screen display."""
    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass
HEAD_H = 4
FOOT_H = 3
class TUI:
    """Owns the full-screen terminal session (alternate screen + raw keys)."""
    def __init__(self):
        self._stack: Optional[ExitStack] = None
        self._screen = None
    def __enter__(self):
        self._stack = ExitStack()
        self._screen = self._stack.enter_context(console.screen(hide_cursor=True))
        self._stack.enter_context(raw_keys())
        return self
    def __exit__(self, *exc):
        if self._stack:
            self._stack.close()
        self._stack = self._screen = None
        return False
    def draw(self, renderable):
        if self._screen is not None:
            self._screen.update(renderable)
tui = TUI()
def printable(key: Optional[str]) -> Optional[str]:
    if key == "SPACE":
        return " "
    if key == "SHARP":
        return "#"
    if key and len(key) == 1 and key.isprintable():
        return key
    return None
def clean_error(e) -> str:
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e)).replace("\n", " ").strip()
    msg = msg.replace("ERROR: ", "")
    msg = re.sub(r"^\[[^\]]+\]\s*[\w-]+:\s*", "", msg)
    return msg.split(". ")[0].rstrip(".")[:160]
def header_lines(player: "Player", crumbs) -> List:
    left = Text("  music", style=f"bold {ACCENT}", no_wrap=True)
    for c in crumbs:
        left.append("  ›  ", style=FAINT)
        left.append(c if len(c) <= 40 else c[:39] + "…", style=MUTED)
    parts = []
    if player.queue:
        parts.append(f"{len(player.queue)} queued")
    if player.cfg.get("repeat_mode") != "off":
        parts.append(f"repeat {player.cfg.get('repeat_mode')}")
    parts.append(f"vol {player.cfg.get('volume')}%")
    right = Text("  ·  ".join(parts) + "  ", style=MUTED, no_wrap=True)
    bar = Table.grid(expand=True)
    bar.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
    bar.add_column(justify="right", no_wrap=True)
    bar.add_row(left, right)
    return [Text(), bar, Padding(Rule(style=FAINT), (0, 2)), Text()]
def compose(player: "Player", crumbs, body: List, status: Optional[Text] = None, hints=()):
    """Header on top, hints pinned to the bottom, body in between."""
    head = header_lines(player, crumbs)
    foot = [status if status is not None else Text(), hint_text(hints), Text()]
    block = Group(*body)
    used = len(console.render_lines(block, pad=False)) if body else 0
    room = console.size.height - len(head) - len(foot) - used
    return Group(*head, block, *([Text()] * max(0, room)), *foot)
def busy(player: "Player", crumbs, text: str, fn: Callable, cancellable: bool = True):
    """Run fn in a thread behind a spinner. Returns (finished, value)."""
    box: Dict[str, Any] = {}
    def work():
        try:
            box["value"] = fn()
        except Exception as e:
            box["error"] = e
    t = threading.Thread(target=work, daemon=True)
    t.start()
    spinner = Spinner("dots", text=Text(text, style=MUTED), style=ACCENT)
    hints = (("esc", "cancel"),) if cancellable else ()
    while t.is_alive():
        tui.draw(compose(player, crumbs,
                         [Text(), Padding(spinner.render(time.monotonic()), (0, 0, 0, 2))],
                         hints=hints))
        try:
            key = read_key(0.08)
        except KeyboardInterrupt:
            key = "ESC"
        if cancellable and key == "ESC":
            return False, None
    return True, box.get("value")
def notice(player: "Player", crumbs, title: str, lines=(), style: str = "red", icon: str = "✕"):
    body = [Text(), Text.assemble((f"  {icon}  ", style), (title, "bold"))]
    body.append(Text())
    for line in lines:
        body.append(Padding(Text(line, style=MUTED), (0, 2, 0, 5)))
    time.sleep(0.25)
    try:
        while read_key(0) is not None:
            pass
        while True:
            tui.draw(compose(player, crumbs, body, hints=(("any key", "continue"),)))
            if read_key(0.3):
                return
    except KeyboardInterrupt:
        return
class NowPlaying:
    KEYS = (("← →", "seek"), ("space", "pause"), ("9 0", "volume"),
            ("n", "next"), ("q", "stop"))
    def __init__(self, player: "Player", title: str, uploader: str, duration, source: str):
        self.player   = player
        self.title    = title
        self.uploader = uploader
        self.duration = duration
        self.source   = source
        self.stage    = "loading"
    def signature(self):
        st  = self.player.mpv.state
        pos = st.get("time-pos")
        return (None if pos is None else int(pos), bool(st.get("pause")),
                st.get("volume"), bool(st.get("mute")), self.stage,
                len(self.player.queue), tuple(console.size))
    def render(self):
        st     = self.player.mpv.state
        pos    = st.get("time-pos")
        dur    = st.get("duration") or self.duration or 0
        paused = bool(st.get("pause"))
        vol    = st.get("volume")
        muted  = bool(st.get("mute"))
        width  = console.size.width
        bar_w  = max(16, min(56, width - 26))
        head = Text(no_wrap=True, overflow="ellipsis")
        head.append(f"  {'⏸' if paused else '▶'}  ", style=ACCENT)
        head.append(self.title, style="bold")
        sub = Text(f"     {self.uploader}" if self.uploader else "",
                   style=MUTED, no_wrap=True, overflow="ellipsis")
        if pos is None:
            bar   = ProgressBar(pulse=True, width=bar_w, style=FAINT, pulse_style=ACCENT)
            clock = Text(self.stage, style=MUTED)
        else:
            total = dur if dur else max(pos, 1)
            bar   = ProgressBar(total=total, completed=min(pos, total), width=bar_w,
                                style=FAINT, complete_style=ACCENT, finished_style=ACCENT)
            clock = Text(f"{fmt(pos)} / {fmt(dur)}" if dur else fmt(pos), style=MUTED)
        row = Table.grid(padding=(0, 2))
        row.add_row(bar, clock)
        parts = []
        if muted:
            parts.append("muted")
        elif vol is not None:
            parts.append(f"vol {vol:.0f}%")
        parts.append(self.source)
        info = Text("     " + "  ·  ".join(parts), style=MUTED, no_wrap=True)
        body = [Text(), head, sub, Text(), Padding(row, (0, 0, 0, 5)), Text(), info]
        q = self.player.queue
        if q:
            more = f"  +{len(q) - 1} more" if len(q) > 1 else ""
            body += [Text(), Text(f"     Up next  {q[0]['title']}{more}",
                                  style=MUTED, no_wrap=True, overflow="ellipsis")]
        return compose(self.player, ("now playing",), body, None, self.KEYS)
class Player:
    def __init__(self, config: Config, db: DB):
        self.cfg = config
        self.db  = db
        self.download_dir = Path(config.get("download_dir"))
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.queue: List[Dict] = []
        self.mpv = MpvController(config.get("player"), config.get("volume"),
                                 config.get("cookies_file"))
        self.last_error = ""
        self._inflight: set = set()
        self._threads: List[threading.Thread] = []
        atexit.register(self.mpv.shutdown)
    def apply_setting(self, key: str, value: Any):
        if key == "volume":
            self.mpv.volume = value
            if self.mpv.alive():
                self.mpv.command("set_property", "volume", value)
        elif key == "player":
            self.mpv.shutdown()
            self.mpv.cmd = value
        elif key == "download_dir":
            self.download_dir = Path(value)
            self.download_dir.mkdir(parents=True, exist_ok=True)
        elif key == "cookies_file":
            self.mpv.shutdown()
            self.mpv.cookies = value
    def _ydl_opts(self, **opts) -> Dict[str, Any]:
        cookies = self.cfg.get("cookies_file")
        if cookies and Path(cookies).is_file():
            opts["cookiefile"] = cookies
        opts["logger"] = QuietLogger()
        return opts
    def yt_search(self, query, limit=5) -> List[Dict]:
        opts = self._ydl_opts(
            quiet=True, no_warnings=True, extract_flat=True,
            skip_download=True, socket_timeout=self.cfg.get("search_timeout"),
        )
        try:
            with YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
            return [e for e in (info or {}).get("entries", []) if e]
        except Exception:
            return []
    def search(self, query) -> Tuple[List[Dict], List[Dict]]:
        return self.db.search_local(query), self.yt_search(query, self.cfg.get("search_limit"))
    def _local(self, url) -> Optional[str]:
        e = self.db.by_url(url)
        if e and e.get("local_path") and Path(e["local_path"]).exists():
            return e["local_path"]
        return None
    def _stream_url(self, url) -> Optional[str]:
        opts = self._ydl_opts(
            quiet=True, no_warnings=True, skip_download=True,
            format=self.cfg.get("audio_quality"), socket_timeout=15,
        )
        try:
            with YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            return info.get("url") or (info.get("requested_formats") or [{}])[0].get("url")
        except Exception as e:
            self.last_error = clean_error(e)
            return None
    def download(self, url, title, on_progress=None) -> Optional[str]:
        stem  = file_stem(title, url)
        codec = self.cfg.get("audio_format")
        ext   = AUDIO_EXT.get(codec, codec)
        out   = self.download_dir / f"{stem}.{ext}"
        if out.exists():
            return str(out)
        def hook(d):
            if on_progress and d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                if total:
                    on_progress(d.get("downloaded_bytes", 0) / total * 100)
        pps = [
            {"key": "FFmpegExtractAudio", "preferredcodec": codec},
            {"key": "FFmpegMetadata", "add_metadata": True},
        ]
        thumb = bool(self.cfg.get("embed_thumbnail")) and codec in THUMB_FORMATS and (
            codec in ("mp3", "m4a") or importlib.util.find_spec("mutagen") is not None)
        if thumb:
            pps = ([{"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"}]
                   + pps + [{"key": "EmbedThumbnail"}])
        opts = self._ydl_opts(
            format=self.cfg.get("audio_quality"),
            outtmpl=str(self.download_dir / f"{stem.replace('%', '%%')}.%(ext)s"),
            quiet=True, no_warnings=True, noprogress=True,
            progress_hooks=[hook],
            writethumbnail=thumb,
            postprocessors=pps,
        )
        try:
            with YoutubeDL(opts) as ydl:
                code = ydl.download([url])
            return str(out) if code == 0 and out.exists() else None
        except Exception as e:
            self.last_error = clean_error(e)
            return None
    def is_downloading(self, url) -> bool:
        return url in self._inflight
    def download_async(self, track: Dict, on_done: Callable[[Optional[str]], None]) -> bool:
        url = track["url"]
        if url in self._inflight:
            return False
        self._inflight.add(url)
        def work():
            path = None
            try:
                path = self.download(url, track["title"])
                if path:
                    self.db.record_download(url, track["title"], track["uploader"],
                                            track["duration"], path)
            finally:
                self._inflight.discard(url)
                on_done(path)
        t = threading.Thread(target=work, daemon=True)
        self._threads.append(t)
        t.start()
        return True
    def _bg_download(self, url, title):
        if url in self._inflight:
            return
        self._inflight.add(url)
        def work():
            try:
                path = self.download(url, title)
                if path:
                    self.db.set_local_path(url, path)
            finally:
                self._inflight.discard(url)
        t = threading.Thread(target=work, daemon=True)
        self._threads.append(t)
        t.start()
    def wait_downloads(self):
        pending = [t for t in self._threads if t.is_alive()]
        if pending:
            busy(self, ("exit",), "Finishing downloads",
                 lambda: [t.join() for t in pending])
    def enqueue(self, track: Dict):
        self.queue.append(track)
    def play(self, url, title, uploader="", duration=0):
        item: Optional[Dict] = {"url": url, "title": title,
                                "uploader": uploader, "duration": duration}
        played: List[Dict] = []
        failed: List[Tuple[str, str]] = []
        fails = 0
        while item:
            mode   = self.cfg.get("repeat_mode")
            status = self._play_one(**item)
            if status in ("stop", "missing"):
                self.queue.clear()
                if status == "missing":
                    failed.append((item["title"], self.last_error))
                break
            if status == "fail":
                failed.append((item["title"], self.last_error))
                fails += 1
            else:
                fails = 0
            if fails >= 3:
                break
            if mode == "one" and (status == "ok" or (status == "skip" and not self.queue)):
                continue
            if mode == "all":
                played.append(item)
            if not self.queue and mode == "all" and played:
                self.queue, played = played, []
            item = self.queue.pop(0) if self.queue else None
        if failed:
            self._report(failed)
    def _report(self, failed: List[Tuple[str, str]]):
        title, err = failed[-1]
        lines = []
        if len(failed) > 1:
            lines.append(f"{len(failed)} tracks failed to play. The last error was:")
        lines.append(err or "Playback failed.")
        low = (err or "").lower()
        if "sign in" in low or "cookie" in low:
            if self.cfg.get("cookies_file"):
                lines.append("Your cookies file may have expired. Export a fresh one and "
                             "set it again under Settings.")
            else:
                lines.append("Tip: add a cookies file under Settings → Cookies file "
                             "to play age-restricted videos.")
        short = title if len(title) <= 48 else title[:47] + "…"
        notice(self, ("now playing",), f"Couldn't play {short}", lines)
    def _play_one(self, url, title, uploader="", duration=0) -> str:
        self.last_error = ""
        local = self._local(url)
        self.db.record_play(url, title, uploader, duration, local)
        view = NowPlaying(self, title, uploader, duration, "saved" if local else "streaming")
        tui.draw(view.render())
        if local:
            return self._mpv(local, view)
        if self.cfg.get("auto_download"):
            self._bg_download(url, title)
        view.stage = "loading stream"
        tui.draw(view.render())
        try:
            stream = self._stream_url(url)
        except KeyboardInterrupt:
            return "stop"
        status = self._mpv(stream, view) if stream else "fail"
        if status == "fail":
            view.stage = "retrying"
            tui.draw(view.render())
            status = self._mpv(url, view)
        return status
    def _mpv(self, target, view: NowPlaying) -> str:
        started = self.mpv.start()
        if started == "missing":
            self.last_error = "mpv was not found. Install it from https://mpv.io"
            return "missing"
        if started != "ok":
            self.last_error = "Could not start mpv."
            return "fail"
        self.mpv.reset()
        view.stage = "buffering"
        if not self.mpv.command("loadfile", target, "replace"):
            return "fail"
        return self._watch(view)
    def _watch(self, view: NowPlaying) -> str:
        last = None
        try:
            while True:
                result = self._poll_events()
                if result:
                    return result
                key = read_key(0.2)
                if key in ("n", "q", "Q", "ESC", "ctrl+c"):
                    self.mpv.command("stop")
                    self._await_end()
                    return "skip" if key == "n" else "stop"
                if key:
                    self.mpv.command("keypress", key)
                sig = view.signature()
                if sig != last or sig[0] is None:
                    tui.draw(view.render())
                    last = sig
        except KeyboardInterrupt:
            self.mpv.command("stop")
            self._await_end()
            return "stop"
    def _poll_events(self) -> Optional[str]:
        while True:
            try:
                kind, info = self.mpv.events.get_nowait()
            except queue.Empty:
                return None
            if kind == "dead":
                return "fail"
            if kind == "end":
                if info == "redirect":
                    continue
                if info == "eof":
                    return "ok"
                return "fail" if info == "error" else "skip"
    def _await_end(self):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                kind, _ = self.mpv.events.get(timeout=0.2)
            except queue.Empty:
                continue
            if kind in ("end", "dead"):
                return
def check_deps():
    missing = [c for c in ("mpv", "ffmpeg") if not shutil.which(c)]
    if missing:
        console.print()
        fail(f"Missing: {', '.join(missing)}")
        say("mpv     https://mpv.io")
        say("ffmpeg  https://ffmpeg.org")
        console.print()
        sys.exit(1)
def song_url(r) -> Optional[str]:
    if r.get("url"):
        return r["url"]
    vid = r.get("id") or r.get("video_id")
    return f"https://www.youtube.com/watch?v={vid}" if vid else None
def to_track(r: Dict) -> Dict:
    return {
        "url":      song_url(r),
        "title":    r.get("title") or "?",
        "uploader": r.get("uploader") or r.get("channel") or "",
        "duration": r.get("duration_seconds") or r.get("duration") or 0,
    }
def merge_results(offline, online) -> List[Dict]:
    combined, seen = [], set()
    for rows in (offline, online):
        for r in rows:
            key = song_url(r) or r.get("title", "")
            if key in seen:
                continue
            seen.add(key)
            local = r.get("local_path")
            r["_source"] = "offline" if local and Path(local).exists() else "online"
            combined.append(r)
    return combined
class Screen:
    """Base for full-screen views: draw when something changed, batch keys."""
    def __init__(self, app: "App", crumbs=()):
        self.app    = app
        self.player = app.player
        self.crumbs = crumbs
        self.done   = False
        self.result: Any = None
        self.rev    = 0
        self._flash = ("", MUTED, 0.0)
    def flash(self, text: str, style: str = MUTED, secs: float = 3.5):
        self._flash = (text, style, time.monotonic() + secs)
        self.rev += 1
    def flash_text(self) -> Tuple[str, str]:
        text, style, until = self._flash
        if text and time.monotonic() < until:
            return text, style
        return "", MUTED
    def render(self):
        raise NotImplementedError
    def on_key(self, key: str):
        pass
    def on_interrupt(self):
        self.done = True
    def run(self):
        last = None
        while not self.done:
            sig = (self.rev, tuple(console.size), self.flash_text()[0])
            if sig != last:
                tui.draw(self.render())
                last = sig
            try:
                key = read_key(0.15)
                while key is not None and not self.done:
                    self.on_key(key)
                    self.rev += 1
                    key = read_key(0)
            except KeyboardInterrupt:
                self.on_interrupt()
                self.rev += 1
        return self.result
class Col(NamedTuple):
    title: str
    get: Callable[[Dict], Any]
    width: Optional[int] = None
    style: str = ""
    justify: str = "left"
    show_at: int = 0
class ListScreen(Screen):
    """Scrollable, filterable list. Enter selects; letter keys trigger bindings."""
    def __init__(self, app, crumbs, source: Callable[[], List[Dict]], columns: List[Col], *,
                 select_label: str = "play", on_select: Optional[Callable] = None,
                 bindings: Optional[Dict[str, Tuple[str, Callable, bool]]] = None,
                 filterable: bool = True, empty: str = "Nothing here yet.",
                 legend: Optional[Text] = None, pick: bool = False,
                 start: int = 0, show_header: bool = True):
        super().__init__(app, crumbs)
        self.source       = source
        self.cols         = columns
        self.select_label = select_label
        self.on_select    = on_select
        self.bindings     = bindings or {}
        self.filterable   = filterable
        self.empty        = empty
        self.legend       = legend
        self.pick         = pick
        self.show_header  = show_header
        self.query        = ""
        self.filtering    = False
        self.index        = start
        self.offset       = 0
        self.items: List[Dict] = []
        self.view:  List[Dict] = []
        self.refresh()
    @staticmethod
    def _match(item: Dict, tokens: List[str]) -> bool:
        hay = f"{item.get('title') or ''} {item.get('uploader') or item.get('channel') or ''}".lower()
        return all(t in hay for t in tokens)
    def refresh(self):
        self.items = list(self.source())
        tokens = self.query.lower().split()
        self.view = [i for i in self.items if self._match(i, tokens)] if tokens else self.items
        self.index = max(0, min(self.index, len(self.view) - 1))
    def current(self) -> Optional[Dict]:
        return self.view[self.index] if self.view else None
    def _room(self) -> int:
        extra = (1 if self.show_header else 0) + (1 if (self.filtering or self.query) else 0)
        return max(1, console.size.height - HEAD_H - FOOT_H - extra)
    def _move(self, delta: int):
        if self.view:
            self.index = max(0, min(len(self.view) - 1, self.index + delta))
    def on_key(self, key: str):
        if self.filtering:
            return self._filter_key(key)
        if key in ("UP", "k"):
            self._move(-1)
        elif key in ("DOWN", "j"):
            self._move(1)
        elif key == "PGUP":
            self._move(-self._room())
        elif key == "PGDWN":
            self._move(self._room())
        elif key in ("HOME", "g"):
            self.index = 0
        elif key in ("END", "G"):
            self.index = max(0, len(self.view) - 1)
        elif key == "ENTER":
            self._activate()
        elif key == "/" and self.filterable:
            self.filtering = True
        elif key == "ESC" and self.query:
            self.query = ""
            self.refresh()
        elif key in ("ESC", "LEFT", "q", "Q"):
            self.done = True
        elif key in self.bindings:
            _, fn, needs_item = self.bindings[key]
            item = self.current()
            if item is None and needs_item:
                return
            fn(item)
            self.refresh()
    def _filter_key(self, key: str):
        if key in ("UP", "DOWN", "PGUP", "PGDWN"):
            self._move({"UP": -1, "DOWN": 1}.get(key, 0) or
                       (-self._room() if key == "PGUP" else self._room()))
            return
        if key == "ESC":
            self.query, self.filtering = "", False
        elif key == "ENTER":
            self.filtering = False
            return
        elif key == "BS":
            if self.query:
                self.query = self.query[:-1]
            else:
                self.filtering = False
        elif key == "ctrl+u":
            self.query = ""
        else:
            ch = printable(key)
            if ch is None:
                return
            self.query += ch
        self.index = 0
        self.offset = 0
        self.refresh()
    def _activate(self):
        item = self.current()
        if item is None:
            return
        if self.pick:
            self.result, self.done = item, True
        elif self.on_select:
            self.on_select(item)
            self.refresh()
    def hints(self):
        if self.filtering:
            return (("type", "filter"), ("enter", "keep"), ("esc", "clear"))
        h = [("↑↓", "move"), ("enter", "choose" if self.pick else self.select_label)]
        h += [(k, b[0]) for k, b in self.bindings.items()]
        if self.filterable:
            h.append(("/", "filter"))
        h.append(("esc", "back"))
        return h
    def footer_override(self) -> Optional[Text]:
        return None
    def _scroll(self, room: int):
        if self.index < self.offset:
            self.offset = self.index
        elif self.index >= self.offset + room:
            self.offset = self.index - room + 1
        self.offset = max(0, min(self.offset, max(0, len(self.view) - room)))
    def _table(self, room: int):
        t = Table.grid(expand=True, padding=(0, 1))
        t.add_column(width=1)
        cols = [c for c in self.cols if console.size.width >= c.show_at]
        for c in cols:
            t.add_column(width=c.width, ratio=None if c.width else 1,
                         no_wrap=True, overflow="ellipsis", justify=c.justify)
        if self.show_header:
            t.add_row("", *[Text(c.title, style=FAINT) for c in cols])
        for n, item in enumerate(self.view[self.offset:self.offset + room]):
            sel   = (self.offset + n == self.index)
            cells = []
            for j, c in enumerate(cols):
                v = c.get(item)
                if isinstance(v, Text):
                    cells.append(v)
                    continue
                style = f"bold {ACCENT}" if (j == 0 and sel) else c.style
                cells.append(Text("" if v is None else str(v), style=style))
            t.add_row(Text("›", style=ACCENT) if sel else Text(" "), *cells)
        return Padding(t, (0, 2))
    def render(self):
        room = self._room()
        self._scroll(room)
        body: List = []
        if self.filtering or self.query:
            line = Text("  / ", style=ACCENT, no_wrap=True)
            line.append(self.query, style="bold")
            if self.filtering:
                line.append("█", style=ACCENT)
            line.append(f"   {len(self.view)} of {len(self.items)}", style=FAINT)
            body.append(line)
        if self.view:
            body.append(self._table(room))
        else:
            msg = "No matches." if self.query else self.empty
            body += [Text(), Text(f"  {msg}", style=MUTED)]
        status = self.footer_override()
        if status is None:
            text, style = self.flash_text()
            if text:
                status = Text(f"  {text}", style=style, no_wrap=True, overflow="ellipsis")
            else:
                status = Text("  ", no_wrap=True, overflow="ellipsis")
                if self.view:
                    status.append(f"{self.index + 1} of {len(self.view)}", style=FAINT)
                if self.legend is not None:
                    status.append("      ")
                    status.append_text(self.legend)
        return compose(self.player, self.crumbs, body, status, self.hints())
class HomeScreen(Screen):
    MENU = ("Library", "History", "Queue", "Settings", "Quit")
    def __init__(self, app: "App"):
        super().__init__(app, ())
        self.query = ""
        self.index = 0
        self.saved = 0
        self._count()
    def _count(self):
        self.saved = len(self.app.db.downloaded())
    def detail(self, name: str) -> str:
        if name == "Library" and self.saved:
            return f"{self.saved} saved"
        if name == "Queue" and self.player.queue:
            return f"{len(self.player.queue)} queued"
        return ""
    def on_interrupt(self):
        self.done = True
    def on_key(self, key: str):
        if key == "ctrl+d":
            self.done = True
        elif key == "ENTER":
            q = self.query.strip()
            if q:
                self.query = ""
                self.app.search(q)
            else:
                self._open(self.MENU[self.index])
            self._count()
        elif key == "ESC":
            if self.query:
                self.query = ""
            else:
                self.done = True
        elif key == "BS":
            self.query = self.query[:-1]
        elif key == "ctrl+u":
            self.query = ""
        elif key in ("UP", "DOWN") and not self.query:
            step = -1 if key == "UP" else 1
            self.index = (self.index + step) % len(self.MENU)
        else:
            ch = printable(key)
            if ch is not None and not (ch == " " and not self.query):
                self.query += ch
    def _open(self, name: str):
        a = self.app
        if name == "Library":
            a.open_library()
        elif name == "History":
            a.open_history()
        elif name == "Queue":
            a.open_queue()
        elif name == "Settings":
            a.open_settings()
        elif name == "Quit":
            self.done = True
    def render(self):
        typing = bool(self.query)
        field = Text("  ", no_wrap=True, overflow="ellipsis")
        if typing:
            field.append(self.query, style="bold")
            field.append("█", style=ACCENT)
        else:
            field.append("█", style=ACCENT)
            field.append(" Type a song or artist", style=FAINT)
        menu = Table.grid(padding=(0, 1))
        menu.add_column(width=1)
        menu.add_column(width=12, no_wrap=True)
        menu.add_column(no_wrap=True)
        for i, name in enumerate(self.MENU):
            sel = (i == self.index and not typing)
            label_style = f"bold {ACCENT}" if sel else (FAINT if typing else "")
            menu.add_row(Text("›", style=ACCENT) if sel else Text(" "),
                         Text(name, style=label_style),
                         Text(self.detail(name), style=FAINT if typing else MUTED))
        body = [Text(), Text("  Search", style="bold"), Text(), field,
                Text(), Text(), Padding(menu, (0, 0, 0, 2))]
        hints = ((("enter", "search"), ("esc", "clear")) if typing else
                 (("type", "to search"), ("↑↓", "menu"), ("enter", "open"), ("esc", "quit")))
        text, style = self.flash_text()
        status = Text(f"  {text}", style=style) if text else None
        return compose(self.player, (), body, status, hints)
class SettingsScreen(ListScreen):
    CHOICES = {"audio_format": AUDIO_FORMATS, "repeat_mode": REPEAT_MODES}
    RANGES  = {"search_limit": (1, 25), "search_timeout": (5, 120),
               "history_length": (5, 200), "volume": (0, 130)}
    def __init__(self, app: "App"):
        cfg = app.config
        super().__init__(
            app, ("settings",),
            lambda: [{"key": k} for k in SCHEMA],
            [Col("Setting", lambda i: LABELS[i["key"]], 18),
             Col("Value",   lambda i: display_value(i["key"], cfg.get(i["key"])), 30, ACCENT),
             Col("",        lambda i: SETTING_HELP[i["key"]], None, FAINT, show_at=100)],
            select_label="edit", on_select=self._enter, filterable=False)
        self.edit: Optional[Dict[str, str]] = None
    def _commit(self, key: str, raw: Any) -> Optional[str]:
        try:
            value = SCHEMA[key](str(raw))
        except ValueError as err:
            return str(err)
        self.app.config.set(key, value)
        self.player.apply_setting(key, value)
        self.flash(f"{LABELS[key]}  ·  {display_value(key, value)}", "green")
        return None
    def _enter(self, item: Dict):
        key = item["key"]
        cur = self.app.config.get(key)
        if isinstance(cur, bool):
            self._commit(key, not cur)
        elif key in self.CHOICES:
            choice = pick_option(self.app, ("settings", LABELS[key]), list(self.CHOICES[key]), cur)
            if choice is not None:
                self._commit(key, choice)
        else:
            self.edit = {"key": key, "buf": "" if cur in (None, "") else str(cur), "error": ""}
    def _adjust(self, key: str, direction: int):
        cfg = self.app.config
        cur = cfg.get(key)
        if isinstance(cur, bool):
            new: Any = not cur
        elif key in self.CHOICES:
            opts = list(self.CHOICES[key])
            new = opts[(opts.index(cur) + direction) % len(opts)] if cur in opts else opts[0]
        elif key in self.RANGES:
            lo, hi = self.RANGES[key]
            step = 5 if key == "volume" else 1
            new = max(lo, min(hi, cur + direction * step))
        else:
            return
        err = self._commit(key, new)
        if err:
            self.flash(err, "red")
    def on_key(self, key: str):
        if self.edit is not None:
            return self._edit_key(key)
        if key in ("LEFT", "RIGHT"):
            item = self.current()
            if item:
                self._adjust(item["key"], -1 if key == "LEFT" else 1)
            return
        if key == "SPACE":
            item = self.current()
            if item and isinstance(self.app.config.get(item["key"]), bool):
                self._adjust(item["key"], 1)
            return
        super().on_key(key)
    def _edit_key(self, key: str):
        e = self.edit
        assert e is not None
        e["error"] = ""
        if key == "ESC":
            self.edit = None
        elif key == "ENTER":
            err = self._commit(e["key"], e["buf"])
            if err:
                e["error"] = err
            else:
                self.edit = None
        elif key == "BS":
            e["buf"] = e["buf"][:-1]
        elif key == "ctrl+u":
            e["buf"] = ""
        else:
            ch = printable(key)
            if ch is not None:
                e["buf"] += ch
    def on_interrupt(self):
        if self.edit is not None:
            self.edit = None
        else:
            self.done = True
    def hints(self):
        if self.edit is not None:
            return (("enter", "save"), ("esc", "cancel"), ("ctrl+u", "clear"))
        return (("↑↓", "move"), ("enter", "edit"), ("← →", "adjust"), ("esc", "back"))
    def footer_override(self) -> Optional[Text]:
        if self.edit is None:
            return None
        k = self.edit["key"]
        t = Text(f"  {LABELS[k]} › ", style=ACCENT, no_wrap=True, overflow="ellipsis")
        t.append(self.edit["buf"], style="bold")
        t.append("█", style=ACCENT)
        err = self.edit["error"]
        t.append("   " + (err or SETTING_HELP[k]), style="red" if err else FAINT)
        return t
def pick_option(app: "App", crumbs, options: List[str], current: Any) -> Optional[str]:
    items = [{"title": o} for o in options]
    scr = ListScreen(app, crumbs, lambda: items, [Col("Option", lambda i: i["title"])],
                     pick=True, filterable=False, show_header=False,
                     start=options.index(current) if current in options else 0)
    chosen = scr.run()
    return chosen["title"] if chosen else None
class App:
    def __init__(self, config: Config, db: DB, player: Player):
        self.config = config
        self.db     = db
        self.player = player
    def home(self):
        HomeScreen(self).run()
    def search(self, query: str):
        p = self.player
        crumbs = ("search", query)
        finished, out = busy(p, crumbs, f"Searching for {query}", lambda: p.search(query))
        if not finished:
            return
        offline, online = out or ([], [])
        combined = merge_results(offline, online)
        if not combined:
            notice(p, crumbs, "No results",
                   ["Check your connection or try a different search."],
                   style="yellow", icon="!")
            return
        def badge(r: Dict) -> Text:
            if r.get("_source") == "offline":
                return Text("●", style="green")
            if p.is_downloading(song_url(r) or ""):
                return Text("↓", style=ACCENT)
            return Text("○", style=FAINT)
        def queue_it(item: Dict):
            p.enqueue(to_track(item))
            scr.flash(f"Queued  {item.get('title') or '?'}")
        def download(item: Dict):
            track = to_track(item)
            if not track["url"]:
                scr.flash("Could not resolve the URL.", "red")
                return
            if item.get("_source") == "offline":
                scr.flash("Already saved.")
                return
            def done(path: Optional[str]):
                if path:
                    item["_source"] = "offline"
                    scr.flash(f"Saved  {track['title']}", "green")
                else:
                    detail = f"  ·  {p.last_error}" if p.last_error else ""
                    scr.flash(f"Download failed{detail}", "red", 8)
            if p.download_async(track, done):
                scr.flash(f"Downloading  {track['title']}")
            else:
                scr.flash("Already downloading.")
        def play(item: Dict):
            track = to_track(item)
            if not track["url"]:
                scr.flash("Could not resolve the URL.", "red")
                return
            p.play(**track)
        legend = Text.assemble(("●", "green"), (" saved   ", MUTED),
                               ("○", FAINT), (" online   ", MUTED),
                               ("↓", ACCENT), (" downloading", MUTED))
        scr = ListScreen(
            self, crumbs, lambda: combined,
            [Col("Title",  lambda r: r.get("title") or "?"),
             Col("Artist", lambda r: r.get("uploader") or r.get("channel") or "", 24, MUTED, show_at=72),
             Col("Time",   lambda r: fmt(r.get("duration_seconds") or r.get("duration"))
                                     if (r.get("duration_seconds") or r.get("duration")) else "—",
                 7, MUTED, "right"),
             Col("",       badge, 1)],
            on_select=play, filterable=False, legend=legend,
            bindings={"a": ("queue", queue_it, True), "d": ("download", download, True)})
        scr.run()
    def open_library(self):
        p = self.player
        def queue_it(item: Dict):
            p.enqueue(to_track(item))
            scr.flash(f"Queued  {item.get('title') or '?'}")
        scr = ListScreen(
            self, ("library",), self.db.downloaded,
            [Col("Title",  lambda s: s.get("title") or "?"),
             Col("Artist", lambda s: s.get("uploader") or "", 24, MUTED, show_at=72),
             Col("Time",   lambda s: fmt(s.get("duration")) if s.get("duration") else "—",
                 7, MUTED, "right")],
            on_select=lambda s: p.play(**to_track(s)),
            bindings={"a": ("queue", queue_it, True)},
            empty="No saved songs yet. Press d on a search result to save it.")
        scr.run()
    def open_history(self):
        p = self.player
        def queue_it(item: Dict):
            p.enqueue(to_track(item))
            scr.flash(f"Queued  {item.get('title') or '?'}")
        def played(s: Dict) -> str:
            try:
                return datetime.fromisoformat(s["last_played"]).strftime("%b %d  %H:%M")
            except Exception:
                return "—"
        scr = ListScreen(
            self, ("history",), lambda: self.db.history(self.config.get("history_length")),
            [Col("Title",  lambda s: s.get("title") or "?"),
             Col("Artist", lambda s: s.get("uploader") or "", 24, MUTED, show_at=72),
             Col("Played", played, 14, MUTED, show_at=56)],
            on_select=lambda s: p.play(**to_track(s)),
            bindings={"a": ("queue", queue_it, True)},
            empty="Nothing played yet.")
        scr.run()
    def open_queue(self):
        p = self.player
        def remove(_item):
            del p.queue[scr.index]
        def clear(_item):
            p.queue.clear()
        def play_from(_item):
            p.play(**p.queue.pop(scr.index))
        scr = ListScreen(
            self, ("queue",), lambda: p.queue,
            [Col("Title",  lambda q: q.get("title") or "?"),
             Col("Artist", lambda q: q.get("uploader") or "", 24, MUTED, show_at=72),
             Col("Time",   lambda q: fmt(q.get("duration")) if q.get("duration") else "—",
                 7, MUTED, "right")],
            on_select=play_from, filterable=False,
            bindings={"x": ("remove", remove, True), "c": ("clear", clear, False)},
            empty="The queue is empty. Press a on any song to add it.")
        scr.run()
    def open_settings(self):
        SettingsScreen(self).run()
    def quick_play(self, query: str) -> Optional[str]:
        p = self.player
        finished, results = busy(p, ("search", query), f"Searching for {query}",
                                 lambda: p.yt_search(query, limit=self.config.get("search_limit")))
        if not finished:
            return None
        if not results:
            return "No results. Check your connection or try a different query."
        track = to_track(merge_results([], results)[0])
        if not track["url"]:
            return "Could not resolve the URL."
        p.play(**track)
        return None
def main():
    check_deps()
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("music-cli needs an interactive terminal.")
    migrate_legacy()
    config = Config()
    if WARNED:
        pause()
    db     = DB(DATA_DIR / "music.db")
    player = Player(config, db)
    app    = App(config, db, player)
    query   = " ".join(sys.argv[1:]).strip()
    one_shot = bool(query) and not sys.argv[1].startswith("--")
    error: Optional[str] = None
    with tui:
        if one_shot:
            error = app.quick_play(query)
        else:
            app.home()
        player.wait_downloads()
    if error:
        console.print()
        fail(error)
        console.print()
        sys.exit(1)
if __name__ == "__main__":
    main()
