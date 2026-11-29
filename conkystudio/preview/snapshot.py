"""
preview.png for a built theme, drawn by the real Conky.

The theme's confs are started on a private, invisible Xvfb server, every
Conky window is grabbed and the windows are laid out on a dark backdrop
the way they sit on the screen. Nothing is shown on the user's desktop,
also from a Wayland session: the copies get an X11-only overlay conf and
an environment without WAYLAND_DISPLAY.

Xvfb is optional. Without it (or without conky) take_snapshot() just
returns False. The X11 client part is a few requests over the server's
Unix socket, so no extra Python or system library is needed.

The picture may end up in a shared theme, so it never shows the user's
own details: Conky runs on a copy of the theme where the host name, user
name, Wi-Fi name, public IP and weather are fixed sample values.

Conky picks a 32-bit ARGB window only when a compositor is running; we
own the _NET_WM_CM_S0 selection ourselves, so Conky draws with real
alpha and the grab is blended here (premultiplied OVER). Conky < 1.25 or
a missing ARGB visual fall back to pseudo-transparency over the black
root, which still shows the HUD.
"""
from __future__ import annotations

import atexit
import os
import select
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time

BACKDROP = (0x1E, 0x21, 0x27)
PADDING = 16
MAX_SIDE = 640
WAIT_LIMIT = 6.0  # seconds from start until we grab whatever is there
SOFTWARE_TAG = "Conky Studio"

_lock = threading.Lock()
_live_groups: set[int] = set()


def available() -> bool:
    return bool(shutil.which("Xvfb") and shutil.which("conky"))


def settle_time(update_interval: float) -> float:
    """How long to let Conky draw once its windows are up. Studio gauges
    ease towards their value, which takes about a second and a half."""
    return min(max(2 * update_interval, 1.5), 3.0)


SAMPLE_LUA = """-- Conky Studio thumbnail: sample values instead of the user's own
local real_parse = conky_parse
local SAMPLE = {
    nodename = 'my-pc', nodename_short = 'my-pc', user_names = 'user',
    wireless_essid = 'HomeWiFi', addr = '192.168.1.20', addrs = '192.168.1.20',
}
function conky_parse(s)
    s = tostring(s):gsub('%${%s*([%w_]+)[^}]*}', function(v) return SAMPLE[v] end)
    return real_parse(s)
end
"""

SAMPLE_ENV = {"USER": "user", "LOGNAME": "user", "HOSTNAME": "my-pc"}

SAMPLE_SCRIPTS = {
    "public_ip": {"ip": "203.0.113.7"},
    "weather": {
        "status": "ok", "city": "Berlin", "condition": "Partly cloudy", "category": "cloud",
        "temp_f": "59", "feels": "+57°F", "humidity": "72%", "wind": "↗11km/h", "precip": "0.0mm",
    },
}


def _sample_script(family: str, values: dict) -> str:
    """Stand-in for a generated family script: same cache file and --key
    output, fixed values, no network."""
    kv = "".join(f"{k}={v}\n" for k, v in values.items())
    cases = "".join(f"    {k}) echo '{v}' ;;\n" for k, v in values.items())
    return (
        "#!/usr/bin/env bash\n"
        'CACHE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/.runtime-cache"\n'
        'mkdir -p "$CACHE_DIR"\n'
        f"printf '%s' '{kv}' > \"$CACHE_DIR/{family}.cache\"\n"
        'case "$2" in\n' + cases + "esac\n"
    )


def _sample_copy(theme_dir: str, dest: str) -> None:
    """Copy the theme (without its runtime cache) and swap in sample data."""
    shutil.copytree(theme_dir, dest, symlinks=True,
                    ignore=shutil.ignore_patterns(".runtime-cache", "preview.png", "*.tmp.png"))
    cache = os.path.join(dest, ".runtime-cache")
    os.makedirs(cache, exist_ok=True)
    for family, values in SAMPLE_SCRIPTS.items():
        script = os.path.join(dest, "scripts", f"{family}.sh")
        if os.path.exists(script):
            os.remove(script)
            with open(script, "w", encoding="utf-8") as fh:
                fh.write(_sample_script(family, values))
            os.chmod(script, 0o755)
            # daemon mode reads the cache without running the script
            with open(os.path.join(cache, f"{family}.cache"), "w", encoding="utf-8") as fh:
                fh.write("".join(f"{k}={v}\n" for k, v in values.items()))


def _lua_str(text: str) -> str:
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n") + "'"


def overlay_conf(conf_path: str, sample_lua: str = "") -> str:
    """The theme's conf, kept in the foreground on X11 only."""
    extra = ""
    if sample_lua:
        extra = f"c.lua_load = {_lua_str(sample_lua + ' ')} .. (c.lua_load or '')\n"
    return (
        "-- Conky Studio: thumbnail copy on a hidden X server\n"
        f"dofile({_lua_str(conf_path)})\n"
        "local c = conky.config\n" + extra +
        "c.background = false\n"
        "c.xinerama_head = nil\n"
        "c.own_window_type = 'normal'\n"
        "c.output_backend = 'x11'\n"
        "c.out_to_x = true\n"
        "c.out_to_wayland = false\n"
    )


def _kill_group(proc: subprocess.Popen) -> None:
    """Stop a process started with start_new_session=True and its children."""
    try:
        pgid = proc.pid  # session leader: pgid == pid
        os.killpg(pgid, signal.SIGTERM)
        try:
            proc.wait(1.0)
        except subprocess.TimeoutExpired:
            pass
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(1.0)
    except subprocess.TimeoutExpired:
        pass
    _live_groups.discard(proc.pid)


@atexit.register
def _kill_leftovers() -> None:
    for pgid in list(_live_groups):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def _auth_record(display_num: str, cookie: bytes) -> bytes:
    """An .Xauthority FamilyWild entry with a MIT-MAGIC-COOKIE-1."""
    out = struct.pack(">H", 0xFFFF)
    for field in (b"", display_num.encode(), b"MIT-MAGIC-COOKIE-1", cookie):
        out += struct.pack(">H", len(field)) + field
    return out


def _pad(n: int) -> int:
    return (4 - n % 4) % 4


class _XConn:
    """Just enough of the X11 protocol to own a selection and grab windows."""

    def __init__(self, display_num: str, cookie: bytes):
        path = f"/tmp/.X11-unix/X{display_num}"
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        try:
            self.sock.connect(path)
        except OSError:
            self.sock.close()
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(5)
            self.sock.connect("\0" + path)
        name = b"MIT-MAGIC-COOKIE-1"
        self.sock.sendall(
            struct.pack("<BxHHHHxx", 0x6C, 11, 0, len(name), len(cookie))
            + name + b"\0" * _pad(len(name)) + cookie + b"\0" * _pad(len(cookie))
        )
        head = self._read(8)
        extra = self._read(struct.unpack_from("<H", head, 6)[0] * 4)
        if head[0] != 1:
            raise OSError("X server refused the connection")
        self.id_base, self.id_mask = struct.unpack_from("<II", extra, 4)
        vendor_len = struct.unpack_from("<H", extra, 16)[0]
        n_formats = extra[21]
        if extra[22] != 0:
            raise OSError("big-endian X server images are not handled")
        off = 32 + vendor_len + _pad(vendor_len)
        self.bpp = {extra[off + i * 8]: extra[off + i * 8 + 1] for i in range(n_formats)}
        off += n_formats * 8
        self.root = struct.unpack_from("<I", extra, off)[0]
        self.seq = 0
        self.next_id = 0

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def _read(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise OSError("X server closed the connection")
            buf += chunk
        return buf

    def _request(self, data: bytes, reply: bool) -> bytes | None:
        self.sock.sendall(data)
        self.seq = (self.seq + 1) & 0xFFFF
        if not reply:
            return None
        while True:
            pkt = self._read(32)
            if pkt[0] == 1:
                length = struct.unpack_from("<I", pkt, 4)[0]
                return pkt + self._read(length * 4) if length else pkt
            if pkt[0] == 0:
                if struct.unpack_from("<H", pkt, 2)[0] == self.seq:
                    return None  # this request failed (e.g. the window went away)
                continue  # an error from an earlier request without a reply
            # an event: we select none, but skip anything that arrives

    def sync(self) -> None:
        self._request(struct.pack("<BxH", 43, 1), reply=True)  # GetInputFocus

    def own_compositor_selection(self) -> None:
        wid = self.id_base | (self.next_id & self.id_mask)
        self.next_id += 1
        # CreateWindow: 1x1, InputOnly, never mapped
        self._request(struct.pack("<BBHIIhhHHHHII", 1, 0, 8, wid, self.root,
                                  0, 0, 1, 1, 0, 2, 0, 0), reply=False)
        name = b"_NET_WM_CM_S0"
        rep = self._request(struct.pack("<BBHHxx", 16, 0, 2 + (len(name) + _pad(len(name))) // 4,
                                        len(name)) + name + b"\0" * _pad(len(name)), reply=True)
        atom = struct.unpack_from("<I", rep, 8)[0]
        self._request(struct.pack("<BxHIII", 22, 4, wid, atom, 0), reply=False)
        self.sync()

    def mapped_windows(self) -> list[int]:
        rep = self._request(struct.pack("<BxHI", 15, 2, self.root), reply=True)
        if rep is None:
            return []
        count = struct.unpack_from("<H", rep, 16)[0]
        out = []
        for wid in struct.unpack_from(f"<{count}I", rep, 32):
            attrs = self._request(struct.pack("<BxHI", 3, 2, wid), reply=True)
            # map-state 2 = Viewable; class 1 = InputOutput
            if attrs and attrs[26] == 2 and struct.unpack_from("<H", attrs, 12)[0] == 1:
                out.append(wid)
        return out

    def grab(self, wid: int):
        """(x, y, width, height, depth, BGRA bytes) or None."""
        geo = self._request(struct.pack("<BxHI", 14, 2, wid), reply=True)
        if geo is None:
            return None
        depth = geo[1]
        x, y, w, h = struct.unpack_from("<hhHH", geo, 12)
        if w == 0 or h == 0 or self.bpp.get(depth) != 32:
            return None
        rep = self._request(struct.pack("<BBHIhhHHI", 73, 2, 5, wid, 0, 0, w, h, 0xFFFFFFFF),
                            reply=True)
        if rep is None or len(rep) < 32 + w * h * 4:
            return None
        return x, y, w, h, depth, rep[32:32 + w * h * 4]


def _has_content(bgra: bytes) -> bool:
    return bgra.count(bgra[:4]) * 4 != len(bgra)


def _start_xvfb(tmp: str, width: int, height: int, cookie: bytes):
    auth = os.path.join(tmp, "Xauthority")
    with open(auth, "wb") as fh:
        fh.write(_auth_record("", cookie))
    rfd, wfd = os.pipe()
    try:
        proc = subprocess.Popen(
            ["Xvfb", "-displayfd", str(wfd), "-auth", auth, "-noreset", "-nolisten", "tcp",
             "-br", "-screen", "0", f"{width}x{height}x24"],
            pass_fds=(wfd,), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
    finally:
        os.close(wfd)
    _live_groups.add(proc.pid)
    num = b""
    deadline = time.monotonic() + 5
    try:
        while not num.endswith(b"\n") and time.monotonic() < deadline:
            ready, _, _ = select.select([rfd], [], [], 0.2)
            if ready:
                chunk = os.read(rfd, 16)
                if not chunk:
                    break
                num += chunk
    finally:
        os.close(rfd)
    num_s = num.decode(errors="replace").strip()
    if not num_s.isdigit():
        _kill_group(proc)
        return None, "", ""
    with open(auth, "wb") as fh:
        fh.write(_auth_record(num_s, cookie))
    return proc, num_s, auth


def _compose(shots: list, out_path: str) -> bool:
    from PyQt6.QtCore import QRect, Qt
    from PyQt6.QtGui import QColor, QImage, QPainter

    x0 = min(s[0] for s in shots)
    y0 = min(s[1] for s in shots)
    x1 = max(s[0] + s[2] for s in shots)
    y1 = max(s[1] + s[3] for s in shots)
    canvas = QImage(x1 - x0 + 2 * PADDING, y1 - y0 + 2 * PADDING,
                    QImage.Format.Format_ARGB32_Premultiplied)
    canvas.fill(QColor(*BACKDROP))
    p = QPainter(canvas)
    for x, y, w, h, depth, bgra in shots:
        pos = (x - x0 + PADDING, y - y0 + PADDING)
        if depth == 32:
            img = QImage(bgra, w, h, w * 4, QImage.Format.Format_ARGB32_Premultiplied)
            # Conky draws some pixels with colour > alpha, which a compositor
            # simply adds. Do the same: dst * (1 - a), then a saturating add.
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationOut)
            p.drawImage(*pos, img)
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)
            p.drawImage(*pos, img)
        else:
            img = QImage(bgra, w, h, w * 4, QImage.Format.Format_RGB32)
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
            p.drawImage(*pos, img)
    p.end()
    out = canvas.convertToFormat(QImage.Format.Format_RGB32)
    if max(out.width(), out.height()) > MAX_SIDE:
        out = out.scaled(MAX_SIDE, MAX_SIDE, Qt.AspectRatioMode.KeepAspectRatio,
                         Qt.TransformationMode.SmoothTransformation)
    out.setText("Software", SOFTWARE_TAG)
    tmp_path = out_path + ".tmp.png"
    if not out.save(tmp_path, "PNG"):
        return False
    os.replace(tmp_path, out_path)
    return True


def take_snapshot(theme_dir: str, conf_names: list[str], out_path: str, *,
                  screen: tuple[int, int] = (1920, 1080), update_interval: float = 1.0) -> bool:
    """Render the theme's confs on a hidden X server and save out_path.
    Blocking (about a second); False when it could not be done."""
    if not available() or not conf_names:
        return False
    theme_dir = os.path.abspath(theme_dir)
    with _lock:
        tmp = tempfile.mkdtemp(prefix="conky-studio-shot-")
        os.chmod(tmp, 0o700)
        xvfb = None
        conn = None
        conkys: list[subprocess.Popen] = []
        try:
            cookie = os.urandom(16)
            xvfb, num, auth = _start_xvfb(tmp, screen[0], screen[1], cookie)
            if xvfb is None:
                return False
            conn = _XConn(num, cookie)
            conn.own_compositor_selection()

            env = dict(os.environ)
            for key in ("WAYLAND_DISPLAY", "WAYLAND_SOCKET", "LD_LIBRARY_PATH", "LD_PRELOAD"):
                env.pop(key, None)
            env.update(DISPLAY=f":{num}", XAUTHORITY=auth, XDG_SESSION_TYPE="x11",
                       XDG_RUNTIME_DIR=tmp, **SAMPLE_ENV)
            copy_dir = os.path.join(tmp, "theme")
            _sample_copy(theme_dir, copy_dir)
            sample_lua = os.path.join(tmp, "sample.lua")
            with open(sample_lua, "w", encoding="utf-8") as fh:
                fh.write(SAMPLE_LUA)
            start = time.monotonic()
            for i, name in enumerate(conf_names):
                overlay = os.path.join(tmp, f"overlay_{i}.conf")
                with open(overlay, "w", encoding="utf-8") as fh:
                    fh.write(overlay_conf(os.path.join(copy_dir, name), sample_lua))
                with open(os.path.join(tmp, f"conky_{i}.log"), "wb") as log:
                    proc = subprocess.Popen(
                        ["conky", "-c", overlay], cwd=copy_dir, env=env,
                        stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                conkys.append(proc)
                _live_groups.add(proc.pid)

            deadline = start + WAIT_LIMIT
            windows: list[int] = []
            while time.monotonic() < deadline:
                windows = conn.mapped_windows()
                alive = [c for c in conkys if c.poll() is None]
                if len(windows) >= len(conf_names) or not alive:
                    break
                time.sleep(0.05)
            if not windows:
                return False
            time.sleep(max(0.0, min(settle_time(update_interval), deadline - time.monotonic())))

            shots = []
            for wid in conn.mapped_windows():
                shot = conn.grab(wid)
                if shot and _has_content(shot[5]):
                    shots.append(shot)
            if not shots:
                return False
            return _compose(shots, out_path)
        except (OSError, ValueError, struct.error, shutil.Error):
            return False
        finally:
            for proc in conkys:
                _kill_group(proc)
            if conn is not None:
                conn.close()
            if xvfb is not None:
                _kill_group(xvfb)
            shutil.rmtree(tmp, ignore_errors=True)


def take_snapshot_async(*args, **kwargs) -> threading.Thread | None:
    """take_snapshot() in a background thread, so a build never waits on it."""
    if not available():
        return None
    t = threading.Thread(target=take_snapshot, args=args, kwargs=kwargs,
                         name="conky-studio-snapshot", daemon=True)
    t.start()
    return t
