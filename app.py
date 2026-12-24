import getpass
import logging
import os
import sys

from core.icons import import_qtawesome, load_used_fonts

qta = import_qtawesome()
from PySide6.QtCore import QCoreApplication, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from core.bootstrap import build_services, build_ui
from infra.web_session import configure_web_engine_environment
from core.config import AppPaths
from core.single_instance import SingleInstance
from core.logging_setup import setup_logging
from infra import stall_watchdog
from infra.autostart import BACKGROUND_FLAG
from infra.restart import restart_app
from ui.login_window import LoginWindow

log = logging.getLogger("app")


def main() -> int:
    paths = AppPaths.detect()
    paths.ensure_dirs()
    setup_logging(paths)

    configure_web_engine_environment(os.environ)
    QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    watchdog = stall_watchdog.start_from_env()
    load_used_fonts()
    icon = qta.icon("fa5s.music", color="#03adb7")
    app.setWindowIcon(icon)

    guard = SingleInstance(f"ytmusic-client-{getpass.getuser()}")
    if not guard.claim():
        return 0

    services = build_services(paths)
    background = BACKGROUND_FLAG in sys.argv[1:] and QSystemTrayIcon.isSystemTrayAvailable()
    state = {"ui": None, "login": None}

    def bring_to_front():
        target = state["ui"].window if state["ui"] is not None else state["login"]
        if target is not None:
            target.showNormal()
            target.raise_()
            target.activateWindow()

    guard.activated.connect(bring_to_front)

    def release():
        services.session.save(wait=True)
        guard.release()

    def start_main_application():
        if state["ui"] is not None:
            return
        ui = build_ui(services, icon, restart=lambda: restart_app(release))
        state["ui"] = ui
        ui.window.resize(1240, 750)
        if background:
            ui.memory.start_hidden()
        else:
            ui.window.show()
        # after show: start's background network work competes for the GIL and delays the first paint
        ui.start(services)
        if state["login"] is not None:
            state["login"].close()
        services.warm_up()

    if background or services.auth.is_authenticated:
        start_main_application()
    else:
        login = LoginWindow(services.auth, icon, services.paths.web_profile_dir)
        login.login_success.connect(start_main_application)
        login.login_skipped.connect(start_main_application)
        login.closed.connect(lambda: app.quit() if state["ui"] is None else None)
        state["login"] = login
        login.show()

    exit_code = app.exec()
    if watchdog is not None:
        watchdog.stop()

    busy = services.shutdown()
    if busy:
        logging.shutdown()
        os._exit(exit_code)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
