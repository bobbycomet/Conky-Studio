import os
import threading
import zipfile

from conkystudio.manager import installer
from conkystudio.preview import snapshot


def _theme(tmp_path):
    theme = tmp_path / "Theme"
    theme.mkdir()
    (theme / "conky.conf").write_text("conky.text = [[x]]\n")
    return str(theme)


def test_export_refuses_while_the_preview_is_still_drawn(tmp_path, monkeypatch):
    theme = _theme(tmp_path)
    release = threading.Event()
    job = threading.Thread(target=release.wait, daemon=True)
    job.start()
    monkeypatch.setitem(snapshot._jobs, snapshot._job_key(theme), job)
    monkeypatch.setattr(snapshot, "JOB_LIMIT", 0.05)
    monkeypatch.setattr(snapshot.wait_for, "__defaults__", (0.05,))
    out = tmp_path / "out.zip"
    assert installer.export_theme_zip(theme, str(out)) is False
    assert not out.exists()
    release.set()
    job.join()


def test_export_goes_ahead_when_nothing_is_pending(tmp_path):
    theme = _theme(tmp_path)
    out = tmp_path / "out.zip"
    assert installer.export_theme_zip(theme, str(out)) is True
    with zipfile.ZipFile(out) as z:
        assert "Theme/conky.conf" in z.namelist()
