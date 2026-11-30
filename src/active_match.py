"""
Fallback live-match detector powered by api.deadlock-api.com/v1/matches/active.

When Deadlock is running without `-condebug` (so console.log does not exist),
this poller detects the local player's Steam3 account_id automatically (from
Steam's Windows Registry ActiveUser, Steam's loginusers.vdf, or an explicit
config override) and polls `/v1/matches/active?account_ids=<id>` so live
matches still show the hero, portrait, game mode, and match timer on Discord.

Whenever console.log becomes available, the poller automatically yields control
to LogWatcher so there is zero conflict with instant local log parsing.
"""

from __future__ import annotations

import json
import logging
import platform
import re
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable

from game_state import GamePhase, GameState, MatchMode
from hero_data import HeroDataStore

logger = logging.getLogger(__name__)

_STEAMID64_BASE = 76561197960265728
_DEFAULT_ACTIVE_MATCH_URL = "https://api.deadlock-api.com/v1/matches/active"
_TIMEOUT_SECONDS = 10
_USER_AGENT = "DeadlockRPC/1.6"

# ActiveMatchGameMode / ActiveMatchMode -> internal MatchMode
_GAME_MODE_MAP: dict[str, MatchMode] = {
    "kecitadelgamemodestreetbrawl": MatchMode.STREET_BRAWL,
    "kecitadelgamemodesandbox":     MatchMode.SANDBOX,
}

_MATCH_MODE_MAP: dict[str, MatchMode] = {
    "unranked":           MatchMode.UNRANKED,
    "ranked":             MatchMode.RANKED,
    "herolabs":           MatchMode.HERO_LABS,
    "privatelobby":       MatchMode.PRIVATE_LOBBY,
    "coopbot":            MatchMode.BOT_MATCH,
    "tutorial":           MatchMode.TUTORIAL,
    "newplayerplacement": MatchMode.CALIBRATION,
}


# ── Steam account_id auto-detection ───────────────────────────────────────────

def normalize_steam_account_id(value: int | str | None) -> int | None:
    """
    Convert a Steam3 account_id, SteamID64, or '[U:1:12345]' string to a
    32-bit Steam3 account_id integer. Returns None if invalid/empty.
    """
    if value is None:
        return None
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        m = re.search(r"\[U:1:(\d+)\]", s, re.IGNORECASE)
        if m:
            s = m.group(1)
        try:
            num = int(s)
        except ValueError:
            return None
    elif isinstance(value, int) and not isinstance(value, bool):
        num = value
    else:
        return None

    if num <= 0:
        return None
    if num >= _STEAMID64_BASE:
        num -= _STEAMID64_BASE
    if 0 < num <= 0xFFFFFFFF:
        return num
    return None


def _account_id_from_windows_registry() -> int | None:
    """Read the currently signed-in Steam3 account_id from Windows Registry."""
    if platform.system() != "Windows":
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam\ActiveProcess") as key:
            active_user, _ = winreg.QueryValueEx(key, "ActiveUser")
            return normalize_steam_account_id(active_user)
    except Exception:
        return None


def parse_loginusers_vdf(text: str) -> int | None:
    """
    Parse Steam's config/loginusers.vdf and return the Steam3 account_id of
    the MostRecent (or latest-timestamp) logged-in user.
    """
    # Match each top-level "<steamid64>" { ... } block
    block_re = re.compile(r'"(\d{15,20})"\s*\{([^}]*)\}', re.DOTALL)
    best_id: int | None = None
    best_ts: int = -1

    for m in block_re.finditer(text):
        steamid64 = m.group(1)
        body = m.group(2)
        account_id = normalize_steam_account_id(steamid64)
        if not account_id:
            continue

        most_recent = re.search(r'"MostRecent"\s+"1"', body, re.IGNORECASE)
        if most_recent:
            return account_id

        ts_match = re.search(r'"Timestamp"\s+"(\d+)"', body, re.IGNORECASE)
        ts = int(ts_match.group(1)) if ts_match else 0
        if ts > best_ts:
            best_ts = ts
            best_id = account_id

    return best_id


def _account_id_from_loginusers_vdf() -> int | None:
    """Locate Steam's loginusers.vdf across Windows and Linux."""
    candidates: list[Path] = []
    system = platform.system()

    if system == "Windows":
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
                        candidates.append(Path(val) / "config" / "loginusers.vdf")
                except OSError:
                    continue
        except Exception:
            pass
        candidates += [
            Path(r"C:\Program Files (x86)\Steam\config\loginusers.vdf"),
            Path(r"C:\Program Files\Steam\config\loginusers.vdf"),
        ]
    elif system == "Linux":
        home = Path.home()
        candidates = [
            home / ".steam/steam/config/loginusers.vdf",
            home / ".local/share/Steam/config/loginusers.vdf",
        ]

    for vdf_path in candidates:
        if vdf_path.exists():
            try:
                account_id = parse_loginusers_vdf(vdf_path.read_text(encoding="utf-8", errors="replace"))
                if account_id:
                    return account_id
            except Exception:
                continue
    return None


def detect_steam_account_id(explicit_id: int | str | None = None) -> int | None:
    """Resolve the local player's Steam3 account_id via config, registry, or loginusers.vdf."""
    for candidate in (
        normalize_steam_account_id(explicit_id),
        _account_id_from_windows_registry(),
        _account_id_from_loginusers_vdf(),
    ):
        if candidate:
            return candidate
    return None


# ── Active match mapping ──────────────────────────────────────────────────────

def parse_match_mode(match: dict) -> MatchMode:
    """Map ActiveMatch API fields to our internal MatchMode enum."""
    game_mode = str(match.get("game_mode_parsed") or "").strip().lower()
    if game_mode in _GAME_MODE_MAP:
        return _GAME_MODE_MAP[game_mode]

    match_mode = str(match.get("match_mode_parsed") or "").strip().lower()
    if match_mode in _MATCH_MODE_MAP:
        return _MATCH_MODE_MAP[match_mode]

    players = match.get("players") or []
    if len(players) >= 9:
        return MatchMode.UNRANKED
    if 5 <= len(players) <= 8:
        return MatchMode.STREET_BRAWL
    return MatchMode.UNKNOWN


# ── Poller ────────────────────────────────────────────────────────────────────

class ActiveMatchPoller:
    """
    Polls `/v1/matches/active?account_ids=<id>` as a fallback whenever
    Deadlock is running without an active console.log.
    """

    def __init__(
        self,
        state: GameState,
        hero_store: HeroDataStore,
        has_active_log: Callable[[], bool],
        account_id_provider: Callable[[], int | None],
        on_state_change: Callable[[GameState], None] | None = None,
        api_url: str = _DEFAULT_ACTIVE_MATCH_URL,
        poll_interval: float = 20.0,
    ) -> None:
        self.state = state
        self.hero_store = hero_store
        self._has_active_log = has_active_log
        self._account_id_provider = account_id_provider
        self._on_state_change = on_state_change
        self._api_url = api_url.rstrip("/")
        self._poll_interval = max(10.0, float(poll_interval))

        self._stop_event = threading.Event()
        self._active_match_id: int | None = None
        self._logged_fallback_notice = False

    def start(self) -> None:
        """Blocking poll loop. Run in a daemon thread."""
        while not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception as e:
                logger.debug("Active match poll error: %s", e)
            self._stop_event.wait(self._poll_interval)

    def stop(self) -> None:
        self._stop_event.set()

    def poll_once(self) -> bool:
        """
        Run a single fallback poll cycle. Returns True if GameState changed.
        """
        # Only run when Deadlock is running
        if self.state.phase == GamePhase.NOT_RUNNING:
            self._active_match_id = None
            self._logged_fallback_notice = False
            return False

        # Yield immediately whenever console.log is actively streaming
        if self._has_active_log():
            self._active_match_id = None
            self._logged_fallback_notice = False
            return False

        account_id = self._account_id_provider()
        if not account_id:
            return False

        if not self._logged_fallback_notice:
            logger.info(
                "console.log not active — using Deadlock API fallback for account %d (every %ds)",
                account_id,
                int(self._poll_interval),
            )
            self._logged_fallback_notice = True

        matches = self._fetch_active_matches(account_id)
        if matches is None:
            return False  # network/API error — keep current state

        match = self._find_player_match(matches, account_id)
        if match is None:
            return self._handle_no_active_match()

        return self._apply_active_match(match, account_id)

    def _fetch_active_matches(self, account_id: int) -> list[dict] | None:
        url = f"{self._api_url}?account_ids={account_id}"
        headers = {"User-Agent": _USER_AGENT, "Accept": "application/json"}
        try:
            try:
                import requests
                resp = requests.get(url, headers=headers, timeout=_TIMEOUT_SECONDS)
                resp.raise_for_status()
                data = resp.json()
            except ImportError:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=_TIMEOUT_SECONDS) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            return data if isinstance(data, list) else []
        except Exception as e:
            logger.debug("Active match API request failed: %s", e)
            return None

    @staticmethod
    def _find_player_match(matches: list[dict], account_id: int) -> dict | None:
        """Find the most recent still-running match containing account_id."""
        candidates: list[dict] = []
        for m in matches:
            if not isinstance(m, dict):
                continue
            if m.get("winning_team") is not None or m.get("winning_team_parsed") is not None:
                continue
            players = m.get("players") or []
            if any(isinstance(p, dict) and p.get("account_id") == account_id for p in players):
                candidates.append(m)
        if not candidates:
            return None
        candidates.sort(key=lambda x: x.get("start_time") or 0, reverse=True)
        return candidates[0]

    def _apply_active_match(self, match: dict, account_id: int) -> bool:
        old_phase = self.state.phase
        old_hero = self.state.hero_key
        old_mode = self.state.match_mode
        old_start = self.state.match_start_time

        match_id = match.get("match_id")
        players = match.get("players") or []
        player = next((p for p in players if isinstance(p, dict) and p.get("account_id") == account_id), None)

        mode = parse_match_mode(match)
        start_time = match.get("start_time")
        if isinstance(start_time, (int, float)) and start_time > 0:
            self.state.match_start_time = float(start_time)

        self.state.player_count = len(players)
        self.state.start_match(mode)

        if player and isinstance(player.get("hero_id"), int):
            codename = self.hero_store.codename_by_id(player["hero_id"])
            if codename:
                self.state.set_hero(codename)

        self._active_match_id = match_id if isinstance(match_id, int) else -1

        changed = (
            self.state.phase != old_phase
            or self.state.hero_key != old_hero
            or self.state.match_mode != old_mode
            or self.state.match_start_time != old_start
        )
        if changed and self._on_state_change:
            self._on_state_change(self.state)
        return changed

    def _handle_no_active_match(self) -> bool:
        if self._active_match_id is None:
            return False
        self._active_match_id = None
        if self.state.phase in (GamePhase.IN_MATCH, GamePhase.MATCH_INTRO):
            self.state.hero_key = None
            self.state.enter_main_menu()
            if self._on_state_change:
                self._on_state_change(self.state)
            return True
        return False
