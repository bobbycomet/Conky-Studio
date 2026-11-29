"""
preview/snapshot.py must never leave anything behind, even when Conky or
Xvfb hang. Run with: python3 tests/test_snapshot_cleanup.py (or pytest).

A fake "conky" (and, for one test, a fake "Xvfb") ignores SIGTERM, starts
a child that ignores it too, and sleeps. take_snapshot() has to give up
after its time limits, kill both process groups (SIGTERM, then SIGKILL)
and remove its temp folder. Every process the fakes start carries a
marker in its command line, so leftovers are found by that marker -- the
test never kills anything by name.

The real-Xvfb tests are skipped when Xvfb is not installed; the sandbox
variant is skipped when bwrap cannot run here.
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from conkystudio.preview import snapshot

HANG = """#!/bin/bash
# fake {name}: ignore SIGTERM, keep a child that ignores it too, sleep
trap '' TERM
bash -c "trap '' TERM; exec -a {marker}-child sleep 300" &
exec -a {marker} sleep 300
"""


class _Recorder(subprocess.Popen):
    """Popen that remembers every process group take_snapshot starts."""
    pgids: list = []

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        _Recorder.pgids.append(self.pid)


def _processes_with(marker: str) -> list:
    found = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                if marker.encode() in fh.read():
                    found.append(int(pid))
        except OSError:
            pass
    return found


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _run_hung(fake: str, *, sandbox: bool, need_real_xvfb: bool) -> None:
    if need_real_xvfb and not shutil.which("Xvfb"):
        print("SKIPPED (needs Xvfb)")
        return
    if sandbox and not snapshot.sandbox_available():
        print("SKIPPED (bwrap cannot run here)")
        return
    work = tempfile.mkdtemp(prefix="cs-hang-test-")
    marker = os.path.join(work, "bin", f"hung-{fake.lower()}")
    bin_dir = os.path.join(work, "bin")
    os.makedirs(bin_dir)
    for name in ("conky", "Xvfb") if fake == "Xvfb" else ("conky",):
        path = os.path.join(bin_dir, name)
        with open(path, "w") as fh:
            fh.write(HANG.format(name=name, marker=marker))
        os.chmod(path, 0o755)
    theme = os.path.join(work, "theme")
    os.makedirs(theme)
    with open(os.path.join(theme, "conky.conf"), "w") as fh:
        fh.write("conky.config = {}\nconky.text = [[x]]\n")
    shot_tmp = os.path.join(work, "tmp")
    os.makedirs(shot_tmp)

    saved = (os.environ["PATH"], tempfile.tempdir, snapshot.WAIT_LIMIT,
             snapshot.XVFB_LIMIT, snapshot.subprocess.Popen)
    os.environ["PATH"] = bin_dir + os.pathsep + os.environ["PATH"]
    tempfile.tempdir = shot_tmp
    snapshot.WAIT_LIMIT = 1.0
    snapshot.XVFB_LIMIT = 1.0
    snapshot.subprocess.Popen = _Recorder
    _Recorder.pgids = []
    try:
        started = time.monotonic()
        ok = snapshot.take_snapshot(theme, ["conky.conf"], os.path.join(theme, "preview.png"),
                                    sandbox=sandbox)
        took = time.monotonic() - started
    finally:
        (os.environ["PATH"], tempfile.tempdir, snapshot.WAIT_LIMIT,
         snapshot.XVFB_LIMIT, snapshot.subprocess.Popen) = saved
    try:
        assert ok is False, "a theme that never draws must not produce a preview"
        assert not os.path.exists(os.path.join(theme, "preview.png"))
        assert took < 15, f"took {took:.1f}s, the time limits did not apply"
        assert _Recorder.pgids, "nothing was started"
        if fake == "conky":
            assert len(_Recorder.pgids) == 2, f"expected Xvfb + conky, got {_Recorder.pgids}"
        time.sleep(0.2)
        left = [g for g in _Recorder.pgids if _group_alive(g)]
        assert not left, f"process groups still alive: {left}"
        stray = _processes_with(marker)
        assert not stray, f"processes of the fake {fake} still running: {stray}"
        assert not os.listdir(shot_tmp), f"temp folder left behind: {os.listdir(shot_tmp)}"
        assert not snapshot._live_groups, f"groups still tracked: {snapshot._live_groups}"
    finally:
        for pid in _processes_with(marker):  # by PID, only if an assert above failed
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        shutil.rmtree(work, ignore_errors=True)


def test_hung_xvfb_is_killed():
    _run_hung("Xvfb", sandbox=False, need_real_xvfb=False)


def test_hung_conky_is_killed():
    _run_hung("conky", sandbox=False, need_real_xvfb=True)


def test_hung_conky_in_sandbox_is_killed():
    _run_hung("conky", sandbox=True, need_real_xvfb=True)


def test_copy_drops_symlinks_leaving_the_theme():
    work = tempfile.mkdtemp(prefix="cs-copy-test-")
    try:
        theme = os.path.join(work, "theme")
        os.makedirs(os.path.join(theme, "images"))
        secret = os.path.join(work, "secret.txt")
        with open(secret, "w") as fh:
            fh.write("private")
        with open(os.path.join(theme, "images", "bg.png"), "w") as fh:
            fh.write("png")
        os.symlink(secret, os.path.join(theme, "notes.txt"))
        os.symlink(work, os.path.join(theme, "up"))
        os.symlink("images/bg.png", os.path.join(theme, "bg-link.png"))
        os.symlink(os.path.join(theme, "images"), os.path.join(theme, "pics"))
        dest = os.path.join(work, "copy")
        snapshot._copy_theme(theme, dest)
        assert not os.path.lexists(os.path.join(dest, "notes.txt"))
        assert not os.path.lexists(os.path.join(dest, "up"))
        link = os.path.join(dest, "bg-link.png")
        assert os.path.islink(link) and os.path.realpath(link).startswith(os.path.realpath(dest))
        pics = os.path.join(dest, "pics")
        assert os.path.islink(pics) and os.path.isfile(os.path.join(pics, "bg.png"))
        assert os.path.realpath(pics).startswith(os.path.realpath(dest))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_waits_for_the_first_drawn_frame():
    """Conky maps a tiny empty window first and draws only once its fonts
    are loaded (seconds on a cold cache). A grab of that empty window must
    not end the run: keep grabbing until real pixels show up."""
    try:
        import PyQt6.QtGui  # noqa: F401 -- _compose needs QImage
    except ImportError:
        print("SKIPPED (needs PyQt6)")
        return
    work = tempfile.mkdtemp(prefix="cs-frame-test-")
    bin_dir = os.path.join(work, "bin")
    os.makedirs(bin_dir)
    for name in ("conky", "Xvfb"):  # conky just sleeps; Xvfb is never run
        with open(os.path.join(bin_dir, name), "w") as fh:
            fh.write("#!/bin/sh\nexec sleep 30\n")
        os.chmod(os.path.join(bin_dir, name), 0o755)
    theme = os.path.join(work, "theme")
    os.makedirs(theme)
    with open(os.path.join(theme, "conky.conf"), "w") as fh:
        fh.write("conky.config = {}\n")
    out = os.path.join(work, "preview.png")
    drawn_at = time.monotonic() + 2.5  # later than settle_time()

    class FakeX:
        def __init__(self, *_a):
            pass

        def own_compositor_selection(self):
            pass

        def close(self):
            pass

        def mapped_windows(self):
            return [1]

        def grab(self, _wid):
            if time.monotonic() < drawn_at:  # the empty 5x5 first map
                return 0, 0, 5, 5, 32, b"\0\0\0\0" * 25
            px = b"\xff\xff\xff\xff" * 50 + b"\0\0\0\0" * 50
            return 0, 0, 10, 10, 32, px

    def fake_xvfb(_tmp, *_a):
        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        snapshot._live_groups.add(proc.pid)
        return proc, "99", os.path.join(_tmp, "Xauthority")

    saved = (os.environ["PATH"], snapshot._XConn, snapshot._start_xvfb, snapshot.WAIT_LIMIT)
    os.environ["PATH"] = bin_dir + os.pathsep + os.environ["PATH"]
    snapshot._XConn, snapshot._start_xvfb, snapshot.WAIT_LIMIT = FakeX, fake_xvfb, 6.0
    try:
        ok = snapshot.take_snapshot(theme, ["conky.conf"], out, sandbox=False,
                                    update_interval=0.1)
        assert ok, "gave up on the empty first frame instead of waiting for the drawn one"
        assert os.path.isfile(out)
        assert not snapshot._live_groups, f"groups still tracked: {snapshot._live_groups}"
    finally:
        (os.environ["PATH"], snapshot._XConn, snapshot._start_xvfb,
         snapshot.WAIT_LIMIT) = saved
        shutil.rmtree(work, ignore_errors=True)


def test_wait_for_returns_after_the_job():
    if not snapshot.available():
        print("SKIPPED (needs Xvfb and conky)")
        return
    assert snapshot.wait_for("/nonexistent/theme", timeout=0.1) is True
    seen = []
    snapshot.add_listener(lambda d, ok: seen.append((d, ok)))
    saved = snapshot.take_snapshot
    snapshot.take_snapshot = lambda *a, **kw: (time.sleep(0.5), True)[1]
    try:
        job = snapshot.start_job("/nonexistent/theme", ["conky.conf"], "/nonexistent/p.png",
                                 sandbox=False)
        assert job is not None
        assert snapshot.is_running("/nonexistent/theme")
        assert snapshot.start_job("/nonexistent/theme", ["conky.conf"], "/x.png",
                                  sandbox=False) is None, "a second job for the same theme started"
        assert snapshot.wait_for("/nonexistent/theme", timeout=5) is True
        assert seen == [("/nonexistent/theme", True)], seen
    finally:
        snapshot.take_snapshot = saved
        snapshot._listeners.clear()


if __name__ == "__main__":
    tests = [obj for name, obj in list(globals().items()) if name.startswith("test_") and callable(obj)]
    failures = 0
    for t in tests:
        try:
            t()
            print(f"PASS  {t.__name__}")
        except AssertionError as e:
            failures += 1
            print(f"FAIL  {t.__name__}: {e}")
    sys.exit(1 if failures else 0)
