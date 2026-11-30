from __future__ import annotations
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import platform
import re
import signal
import sys
import threading
import time
from pathlib import Path

from game_state import GameState, set_hero_store
from console_log import LogWatcher
from condebug import launch as launch_deadlock
from presence import DiscordRPC
from systray import create_tray_icon
from hero_data import HeroDataStore
from active_match import ActiveMatchPoller, detect_steam_account_id
from updater import check_and_prompt as check_for_updates

_FROZEN = getattr(sys, "_MEIPASS", None)
BUNDLE_DIR = Path(_FROZEN) if _FROZEN else Path(__file__).parent
EXE_DIR = Path(sys.executable).parent if _FROZEN else Path(__file__).parent

LOG_DIR = EXE_DIR / "logs"
LOG_DIR.mkdir(exist_ok=True)

LOG_LEVEL = os.environ.get("DEADLOCK_RPC_LOG", "INFO").upper()

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        RotatingFileHandler(
            LOG_DIR / "deadlock_rpc.log",
            maxBytes=2 * 1024 * 1024,
            backupCount=2,
            encoding="utf-8",
        ),
    ],
)
logger = logging.getLogger("deadlock-rpc")
SCRIPT_DIR = BUNDLE_DIR

DEADLOCK_APP_ID = "1422450"


def _steam_install_path_from_registry() -> Path | None:
    """Read Steam's install path from the Windows Registry."""
    if platform.system() != "Windows":
        return None
    try:
        import winreg
        for hive, subkey in [
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam"),
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"),
        ]:
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    val, _ = winreg.QueryValueEx(key, "InstallPath")
                    p = Path(val)
                    if p.exists():
                        return p
            except OSError:
                continue
    except Exception:
        pass
    return None


def _steam_library_folders() -> list[Path]:
    """Return all Steam library folder paths from libraryfolders.vdf."""
    vdf_locations: list[Path] = []

    if platform.system() == "Windows":
        # Check the registry first, handles any custom Steam install location
        reg_path = _steam_install_path_from_registry()
        if reg_path:
            vdf_locations.append(reg_path / "steamapps" / "libraryfolders.vdf")
        vdf_locations += [
            Path(r"C:\Program Files (x86)\Steam\steamapps\libraryfolders.vdf"),
            Path(r"C:\Program Files\Steam\steamapps\libraryfolders.vdf"),
        ]
    elif platform.system() == "Linux":
        home = Path.home()
        vdf_locations = [
            home / ".steam/steam/steamapps/libraryfolders.vdf",
            home / ".local/share/Steam/steamapps/libraryfolders.vdf",
        ]
    else:
        return []

    for vdf_path in vdf_locations:
        if vdf_path.exists():
            try:
                text = vdf_path.read_text(errors="replace")
                return [Path(m.group(1)) for m in re.finditer(r'"path"\s+"([^"]+)"', text)]
            except Exception:
                pass
    return []


def find_deadlock_path(config: dict) -> Path | None:
    # 1. Explicit user override
    if config.get("deadlock_install_path"):
        p = Path(config["deadlock_install_path"])
        if p.exists() and (p / "game" / "citadel").exists():
            return p

    # 2. Check Steam appmanifest
    for lib in _steam_library_folders():
        manifest = lib / "steamapps" / f"appmanifest_{DEADLOCK_APP_ID}.acf"
        if manifest.exists():
            try:
                text = manifest.read_text(errors="replace")
                m = re.search(r'"installdir"\s+"([^"]+)"', text)
                if m:
                    p = lib / "steamapps" / "common" / m.group(1)
                    if p.exists() and (p / "game" / "citadel").exists():
                        return p
            except Exception:
                pass

    # 3. Hardcoded fallbacks
    system = platform.system()
    candidates: list[Path] = []

    if system == "Windows":
        candidates = [
            Path(r"C:\Program Files (x86)\Steam\steamapps\common\Deadlock"),
            Path(r"C:\Program Files\Steam\steamapps\common\Deadlock"),
            Path(r"D:\SteamLibrary\steamapps\common\Deadlock"),
            Path(r"E:\SteamLibrary\steamapps\common\Deadlock"),
            Path(r"C:\Steam\steamapps\common\Deadlock"),
            Path(r"D:\Steam\steamapps\common\Deadlock"),
            Path(r"E:\Steam\steamapps\common\Deadlock"),
        ]
    elif system == "Linux":
        home = Path.home()
        candidates = [
            home / ".steam/steam/steamapps/common/Deadlock",
            home / ".local/share/Steam/steamapps/common/Deadlock",
        ]

    # Prefer paths with the actual game executable
    exe_candidates = [
        Path("game") / "bin" / "win64" / "deadlock.exe",
        Path("game") / "bin" / "win64" / "project8.exe",
        Path("game") / "bin" / "linuxsteamrt64" / "deadlock",
        Path("game") / "bin" / "linuxsteamrt64" / "project8",  # future native build
    ]
    for c in candidates:
        if c.exists() and any((c / exe).exists() for exe in exe_candidates):
            return c

    for c in candidates:
        if c.exists() and (c / "game" / "citadel").exists():
            return c

    return None

class DeadlockRPC:

    def __init__(self, config: dict):
        self.config = config

        self.state = GameState()
        self.running = False

        # Load hero data from API (or cache)
        exe_dir = EXE_DIR
        self._hero_store = HeroDataStore(
            cache_dir=exe_dir / "cache",
            api_urls=self.config.get("hero_api_urls"),
            image_mode=self.config.get("hero_image_mode", "url"),
            on_refresh=self._on_heroes_refreshed,
        )
        self._hero_store.load()
        set_hero_store(self._hero_store)

        self.deadlock_path = find_deadlock_path(self.config)
        if self.deadlock_path:
            self.console_log_path = (
                self.deadlock_path / self.config.get("console_log_relative_path", "game/citadel/console.log")
            )
            logger.info("Deadlock: %s", self.deadlock_path)
            logger.info("Log: %s", self.console_log_path)
        else:
            logger.warning("Could not find Deadlock. Set deadlock_install_path in config.json.")
            self.console_log_path = None

        self.rpc = DiscordRPC(
            application_id=self.config["discord_application_id"],
            assets_config=self.config.get("discord_assets", {}),
        )

        self.watcher: LogWatcher | None = None
        self.watcher_thread: threading.Thread | None = None
        self.active_match_poller: ActiveMatchPoller | None = None
        self.active_match_thread: threading.Thread | None = None
        self._steam_account_id: int | None = detect_steam_account_id(
            self.config.get("steam_account_id")
        )
        if self._steam_account_id:
            logger.info("Detected Steam account ID: %d", self._steam_account_id)

    def start(self) -> None:
        self.running = True

        logger.info("Connecting to Discord...")
        if self.rpc.connect():
            logger.info("Connected to Discord")
        else:
            logger.warning("Discord not running yet — will auto-connect when Discord starts.")

        if not self.console_log_path:
            logger.error("No console log path. Cannot continue.")
            sys.exit(1)

        self.watcher = LogWatcher(
            log_path=self.console_log_path,
            state=self.state,
            patterns=self.config.get("log_patterns", {}),
            map_to_mode=self.config.get("map_to_mode", {}),
            hideout_maps=self.config.get("hideout_maps", ["dl_hideout"]),
            process_names=self.config.get("process_names", ["project8.exe", "deadlock.exe"]),
            resync_max_bytes=self.config.get("resync_max_bytes", 100 * 1024),
            on_state_change=self._on_state_change,
        )

        # log reader
        self.watcher_thread = threading.Thread(
            target=self.watcher.start,
            kwargs={"poll_interval": 1.0},
            daemon=True,
            name="log-watcher",
        )
        self.watcher_thread.start()

        # API fallback poller (activates automatically when console.log is unavailable)
        if self.config.get("active_match_fallback", True):
            self.active_match_poller = ActiveMatchPoller(
                state=self.state,
                hero_store=self._hero_store,
                has_active_log=lambda: bool(self.watcher and self.watcher.has_active_log),
                account_id_provider=self._resolve_account_id,
                on_state_change=self._on_state_change,
                api_url=self.config.get(
                    "active_match_api_url",
                    "https://api.deadlock-api.com/v1/matches/active",
                ),
                poll_interval=self.config.get("active_match_poll_interval_seconds", 20),
            )
            self.active_match_thread = threading.Thread(
                target=self.active_match_poller.start,
                daemon=True,
                name="active-match-fallback",
            )
            self.active_match_thread.start()

        # periodic RPC refresh
        update_interval = self.config.get("update_interval_seconds", 5)
        refresh_thread = threading.Thread(
            target=self._refresh_loop,
            args=(update_interval,),
            daemon=True,
            name="rpc-refresh",
        )
        refresh_thread.start()

    def _refresh_loop(self, interval: float) -> None:
        """Periodic RPC refresh (runs in its own thread)."""
        while self.running:
            try:
                self.rpc.update(self.state)
            except Exception as e:
                logger.error("Refresh error: %s", e)
            time.sleep(interval)

    def _resolve_account_id(self) -> int | None:
        """Return Steam3 account_id from LogWatcher, startup detection, or live Steam lookup."""
        if self.watcher and self.watcher.local_account_id:
            self._steam_account_id = self.watcher.local_account_id
            return self._steam_account_id
        if not self._steam_account_id:
            self._steam_account_id = detect_steam_account_id(self.config.get("steam_account_id"))
        return self._steam_account_id

    def stop(self) -> None:
        self.running = False
        if self.active_match_poller:
            self.active_match_poller.stop()
        if self.watcher:
            self.watcher.stop()
        self.rpc.disconnect()
        logger.info("Stopped.")

    def refresh_heroes(self) -> bool:
        """Manually refresh hero metadata from the API (e.g. from the tray menu)."""
        return self._hero_store.refresh()

    def _on_heroes_refreshed(self) -> None:
        """Re-resolve active hero and push updated Discord presence after an API refresh."""
        if self.state.hero_key:
            self.state.hero_key = self.state.normalize_hero_key(self.state.hero_key)
        if self.running:
            self.rpc.update(self.state)

    def _on_state_change(self, state: GameState) -> None:
        hero = state.hero_display_name or "—"
        mode = state.mode_display() if state.is_in_match else "—"
        logger.info(
            "%-15s | Hero: %-20s | Mode: %-15s | Map: %s",
            state.phase.name, hero, mode, state.map_name or "—"
        )
        self.rpc.update(state)

def resolve_config_path(raw_path: str, exe_dir: Path = EXE_DIR, bundle_dir: Path = BUNDLE_DIR) -> Path:
    """
    Resolve a config path, preferring the user-editable file next to the
    executable (`exe_dir`) before falling back to the bundled copy (`bundle_dir`).
    """
    p = Path(raw_path)
    if p.is_absolute():
        return p
    external = exe_dir / p
    if external.exists():
        return external
    return bundle_dir / p


def _is_deadlock_running(process_names: list[str]) -> bool:
    """Quick pre-launch check so we don't trigger a redundant Steam popup."""
    probe = LogWatcher(
        log_path=Path("."),
        state=GameState(),
        patterns={},
        hideout_maps=[],
        process_names=process_names,
    )
    return probe.is_game_running()


def main():
    raw_config = sys.argv[1] if len(sys.argv) > 1 else "config.json"
    config_path = resolve_config_path(raw_config)

    if not config_path.exists():
        logger.error("Config not found: %s", config_path)
        sys.exit(1)

    with open(config_path, encoding="utf-8") as f:
        cfg = json.load(f)
    if cfg.get("discord_application_id", "").startswith("YOUR_"):
        logger.error("Set your Discord Application ID in config.json")
        logger.info("Create one at https://discord.com/developers/applications")
        sys.exit(1)

    logger.info("Starting Deadlock Discord Rich Presence...")

    # Check for updates before anything else
    try:
        check_for_updates()
    except Exception as e:
        logger.debug("Update check error: %s", e)

    # Launch Deadlock with -condebug (skip if already running or disabled in config)
    if cfg.get("launch_game", True):
        proc_names = cfg.get("process_names", ["deadlock.exe", "project8.exe"])
        if _is_deadlock_running(proc_names):
            logger.info("Deadlock is already running — skipping Steam launch.")
        else:
            logger.info("Launching Deadlock via Steam with -condebug...")
            launch_deadlock()
    else:
        logger.info("launch_game is disabled — make sure -condebug is in your Steam launch options.")

    app = DeadlockRPC(cfg)

    # start the RPC
    app.start()

    # System tray or console fallback
    tray_icon = create_tray_icon(app)

    if tray_icon:
        logger.info("Running in system tray. Right-click the icon to see options.")
        try:
            tray_icon.run()
        except KeyboardInterrupt:
            pass
        finally:
            app.stop()
    else:
        # No tray available
        logger.info("Running in console mode. Press Ctrl+C to quit.")

        def handle_signal(sig, frame):
            app.running = False

        signal.signal(signal.SIGINT, handle_signal)
        signal.signal(signal.SIGTERM, handle_signal)

        try:
            while app.running:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        finally:
            app.stop()


if __name__ == "__main__":
    main()