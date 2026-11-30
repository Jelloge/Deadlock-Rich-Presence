from __future__ import annotations

import logging
import threading

from pypresence import Presence, exceptions as rpc_exceptions

from game_state import GamePhase, GameState, MatchMode

logger = logging.getLogger(__name__)

PARTY_MAX = 6


class DiscordRPC:

    def __init__(self, application_id: str, assets_config: dict):
        self.application_id = application_id
        self.assets = assets_config
        self.rpc: Presence | None = None
        self._connected = False
        self._last_update_hash: str | None = None
        self._lock = threading.RLock()

    def connect(self) -> bool:
        with self._lock:
            # Discord allows up to 10 IPC pipe slots (discord-ipc-0 ... discord-ipc-9).
            # Other presence apps (e.g. music players) may grab slot 0 first.
            # Iterate until we find a free pipe so we can co-exist with them.
            for pipe_id in range(10):
                try:
                    self.rpc = Presence(self.application_id, pipe=pipe_id)
                    self.rpc.connect()
                    self._connected = True
                    self._last_update_hash = None
                    logger.info("Connected to Discord RPC on pipe %d", pipe_id)
                    return True
                except Exception as e:
                    logger.debug("Pipe %d unavailable: %s", pipe_id, e)

            logger.debug("Could not connect to Discord on any IPC pipe.")
            self._connected = False
            self._last_update_hash = None
            return False

    def disconnect(self) -> None:
        with self._lock:
            if self.rpc and self._connected:
                try:
                    self.rpc.clear()
                    self.rpc.close()
                except Exception:
                    pass
            self._connected = False
            self._last_update_hash = None

    def ensure_connected(self) -> bool:
        with self._lock:
            if self._connected:
                return True
            return self.connect()

    def update(self, state: GameState) -> None:
        with self._lock:
            if not self.ensure_connected():
                return

            presence = self._build_presence(state)
            update_hash = f"{state.phase.name}:{presence}"
            if update_hash == self._last_update_hash:
                return

            try:
                assert self.rpc is not None
                if state.phase == GamePhase.NOT_RUNNING:
                    self.rpc.clear()
                else:
                    self.rpc.update(**presence)
                    logger.debug("Presence: %s", presence)
                self._last_update_hash = update_hash
            except rpc_exceptions.InvalidID:
                logger.error("Invalid Discord Application ID")
                self._mark_disconnected()
            except (
                getattr(rpc_exceptions, "PipeClosed", Exception),
                getattr(rpc_exceptions, "DiscordNotFound", Exception),
                ConnectionError,
                BrokenPipeError,
                OSError,
            ) as e:
                logger.warning("Discord connection lost (%s) — will reconnect automatically.", e)
                self._mark_disconnected()
            except Exception as e:
                logger.error("RPC error: %s", e)
                self._mark_disconnected()

    def _mark_disconnected(self) -> None:
        self._connected = False
        self._last_update_hash = None
        if self.rpc:
            try:
                self.rpc.close()
            except Exception:
                pass
            self.rpc = None

    def _build_presence(self, state: GameState) -> dict:
        if state.phase == GamePhase.NOT_RUNNING:
            return {}

        logo = self.assets.get("logo", "deadlock_logo")
        logo_text = self.assets.get("logo_text", "Deadlock")

        # Default layout:
        # Large image is the hero (or logo if no hero)
        p: dict = {
            "large_image": state.hero_asset_name or logo,
            "large_text": "Deadlock",
        }

        # Add small image for the hero name to appear cleanly as a badge hover
        if state.hero_display_name:
            p["small_image"] = logo
            p["small_text"] = state.hero_display_name
        if state.in_party:
            p["party_size"] = [state.party_size, PARTY_MAX]

        match state.phase:
            case GamePhase.MAIN_MENU:
                p["details"] = "Main Menu"
                p["large_image"] = logo
                p["large_text"] = logo_text
                p.pop("small_image", None)
                p.pop("small_text", None)

            case GamePhase.HIDEOUT:
                p["details"] = state.hero_hideout_text
                p["state"] = "Playing Solo (1 of 6)"
                p.pop("small_image", None)
                p.pop("small_text", None)

            case GamePhase.PARTY_HIDEOUT:
                p["details"] = state.hero_hideout_text
                p["state"] = f"Party of {state.party_size}"
                p.pop("small_image", None)
                p.pop("small_text", None)

            case GamePhase.IN_QUEUE:
                p["details"] = "Looking for Match..."
                if state.in_party:
                    p["state"] = f"In Queue (Party of {state.party_size})"
                if state.queue_start_time:
                    p["start"] = int(state.queue_start_time)

            case GamePhase.MATCH_INTRO:
                mode_str = state.mode_display()
                hero = state.hero_display_name
                if state.in_party:
                    p["details"] = f"{mode_str} · {hero}" if hero else mode_str
                    p["state"] = f"Party of {state.party_size}"
                elif hero:
                    p["details"] = mode_str
                    p["state"] = f"Playing as {hero}"
                else:
                    p["details"] = mode_str

            case GamePhase.IN_MATCH:
                mode_str = state.mode_display()
                hero = state.hero_display_name
                if state.in_party:
                    p["details"] = f"{mode_str} · {hero}" if hero else mode_str
                    p["state"] = f"Party of {state.party_size}"
                elif hero:
                    p["details"] = mode_str
                    p["state"] = f"Playing as {hero}"
                else:
                    p["details"] = mode_str
                if state.match_start_time and state.match_mode not in (MatchMode.SANDBOX, MatchMode.TUTORIAL):
                    p["start"] = int(state.match_start_time)

            case GamePhase.POST_MATCH:
                p["details"] = "Post-Match"

            case GamePhase.SPECTATING:
                p["details"] = "Spectating a Match"
                p["large_image"] = logo
                p["large_text"] = logo_text
                p.pop("small_image", None)
                p.pop("small_text", None)

        # Stable session timestamp
        if "start" not in p and state.session_start_time:
            p["start"] = int(state.session_start_time)

        return {k: v for k, v in p.items() if v is not None}
