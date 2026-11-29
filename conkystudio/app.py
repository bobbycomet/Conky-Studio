"""QApplication bootstrap -- applies Griffin Dark once, globally, at startup."""
from __future__ import annotations

import os
import sys

from PyQt6.QtCore import QUrl
from PyQt6.QtWidgets import QApplication
from PyQt6.QtGui import QIcon

from conkystudio.i18n import install_translators
from conkystudio.store import consume_argv_ocs_urls, try_forward_to_running_instance
from conkystudio.theme import build_qss
from conkystudio.update_checker import APP_VERSION
import conkystudio.nodes  # noqa: F401 -- populates the node registry as a side effect
from conkystudio.ui.main_window import MainWindow


def _project_path_from_args(args):
    """First project file in the arguments, also as a file:// URI (%U in the .desktop file)."""
    for arg in args:
        if arg.startswith("file:"):
            return QUrl(arg).toLocalFile()
        if arg.startswith("-") or "://" in arg:
            continue  # unknown flags and other links (ocs://) are not project files
        return os.path.abspath(arg)
    return None


def main(argv=None) -> int:
    argv = sys.argv if argv is None else argv
    app = QApplication(argv)
    app.setApplicationName("Conky Studio")
    app.setApplicationVersion(APP_VERSION)
    install_translators(app)
    app.setStyleSheet(build_qss())
    app.setStyle("Fusion")  # base platform style Griffin Dark's QSS is layered over

    # An ocs:// link from the browser goes to the Studio that is already open.
    args = app.arguments()[1:]
    ocs_urls = consume_argv_ocs_urls(args)
    if ocs_urls and all(try_forward_to_running_instance(u) for u in ocs_urls):
        return 0

    window = MainWindow()
    window.show()
    # app.arguments() has Qt's own options (-platform, -style, ...) already removed.
    path = _project_path_from_args(args)
    if path:
        window.open_project_path(path)
    for url in ocs_urls:
        window.install_ocs_url(url)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
