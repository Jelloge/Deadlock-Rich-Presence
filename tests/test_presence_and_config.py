"""Tests for DiscordRPC reconnect/hash behavior, presence formatting, and config resolution."""

from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from game_state import GamePhase, GameState, MatchMode, set_hero_store
from hero_data import HeroDataStore


def _import_presence():
    """Import presence.DiscordRPC even if pypresence isn't installed in the host interpreter."""
    if "pypresence" in sys.modules:
        from presence import DiscordRPC
        return DiscordRPC
    try:
        from presence import DiscordRPC
        return DiscordRPC
    except ImportError:
        fake = types.ModuleType("pypresence")
        fake.Presence = object  # type: ignore[attr-defined]
        fake.exceptions = types.SimpleNamespace(  # type: ignore[attr-defined]
            InvalidID=type("InvalidID", (Exception,), {}),
            PipeClosed=type("PipeClosed", (Exception,), {}),
            DiscordNotFound=type("DiscordNotFound", (Exception,), {}),
        )
        sys.modules["pypresence"] = fake
        from presence import DiscordRPC
        return DiscordRPC


class TestPresenceAndConfig(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.store = HeroDataStore(cache_dir=self.tmp_dir, api_urls=["https://nonexistent.invalid/heroes"])
        set_hero_store(self.store)

    def tearDown(self) -> None:
        set_hero_store(None)  # type: ignore[arg-type]
        self._tmp.cleanup()

    def test_reconnect_resends_presence_after_pipe_error(self) -> None:
        DiscordRPC = _import_presence()
        rpc = DiscordRPC("1474302474474094634", {"logo": "deadlock_logo", "logo_text": "Deadlock"})

        fake_client = MagicMock()
        fake_client.update.side_effect = BrokenPipeError("Discord restarted")
        rpc.rpc = fake_client
        rpc._connected = True

        state = GameState()
        state.enter_hideout()
        state.set_hero("baba")

        # First update fails -> must mark disconnected and NOT cache hash
        rpc.update(state)
        self.assertFalse(rpc._connected)
        self.assertIsNone(rpc._last_update_hash)

        # Simulate reconnect succeeding on next update -> presence MUST be re-sent
        reconnected_client = MagicMock()

        def _fake_connect() -> bool:
            rpc.rpc = reconnected_client
            rpc._connected = True
            return True

        with patch.object(rpc, "connect", side_effect=_fake_connect):
            rpc.update(state)

        reconnected_client.update.assert_called_once()
        self.assertIsNotNone(rpc._last_update_hash)

        # Calling update again with unchanged state should be deduplicated
        rpc.update(state)
        reconnected_client.update.assert_called_once()

    def test_presence_details_no_leading_space_and_queue_timer(self) -> None:
        DiscordRPC = _import_presence()
        rpc = DiscordRPC("1474302474474094634", {"logo": "deadlock_logo", "logo_text": "Deadlock"})

        state = GameState()
        state.session_start_time = 1000.0
        state.enter_queue()
        state.queue_start_time = 2000.0
        payload = rpc._build_presence(state)
        self.assertEqual(payload["details"], "Looking for Match...")
        self.assertEqual(payload["start"], 2000)

        state.start_match(MatchMode.STREET_BRAWL)
        state.set_hero("baba")
        payload = rpc._build_presence(state)
        self.assertEqual(payload["details"], "Playing Street Brawl (4v4)")
        self.assertFalse(payload["details"].startswith(" "))
        self.assertEqual(payload["state"], "Playing as Baba")

    def test_resolve_config_path_prefers_exe_dir(self) -> None:
        _import_presence()
        import main

        exe_dir = self.tmp_dir / "exe"
        bundle_dir = self.tmp_dir / "bundle"
        exe_dir.mkdir()
        bundle_dir.mkdir()

        bundle_cfg = bundle_dir / "config.json"
        bundle_cfg.write_text("{}", encoding="utf-8")

        # Only bundle exists -> returns bundle copy
        self.assertEqual(
            main.resolve_config_path("config.json", exe_dir=exe_dir, bundle_dir=bundle_dir),
            bundle_cfg,
        )

        # External user-edited config exists -> prefers exe_dir copy
        exe_cfg = exe_dir / "config.json"
        exe_cfg.write_text('{"launch_game": false}', encoding="utf-8")
        self.assertEqual(
            main.resolve_config_path("config.json", exe_dir=exe_dir, bundle_dir=bundle_dir),
            exe_cfg,
        )


if __name__ == "__main__":
    unittest.main()
