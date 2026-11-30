"""Tests for the /v1/matches/active API fallback and Steam account_id detection."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from active_match import (
    ActiveMatchPoller,
    normalize_steam_account_id,
    parse_loginusers_vdf,
    parse_match_mode,
)
from game_state import GamePhase, GameState, MatchMode, set_hero_store
from hero_data import HeroDataStore


class TestActiveMatchFallback(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cache_dir = Path(self._tmp.name)
        self.store = HeroDataStore(cache_dir=self.cache_dir, api_urls=["https://nonexistent.invalid/heroes"])
        set_hero_store(self.store)

    def tearDown(self) -> None:
        set_hero_store(None)  # type: ignore[arg-type]
        self._tmp.cleanup()

    def test_normalize_steam_account_id(self) -> None:
        self.assertEqual(normalize_steam_account_id(1232389685), 1232389685)
        self.assertEqual(normalize_steam_account_id("1232389685"), 1232389685)
        self.assertEqual(normalize_steam_account_id("[U:1:1232389685]"), 1232389685)
        # SteamID64 -> Steam3
        self.assertEqual(normalize_steam_account_id(76561197960265728 + 1232389685), 1232389685)
        self.assertEqual(normalize_steam_account_id(str(76561197960265728 + 42)), 42)
        self.assertIsNone(normalize_steam_account_id(""))
        self.assertIsNone(normalize_steam_account_id(0))
        self.assertIsNone(normalize_steam_account_id("not-an-id"))

    def test_parse_loginusers_vdf(self) -> None:
        sample_vdf = '''
        "users"
        {
            "76561197960265828"
            {
                "AccountName"   "older_user"
                "MostRecent"    "0"
                "Timestamp"     "1700000000"
            }
            "76561199192655413"
            {
                "AccountName"   "active_user"
                "MostRecent"    "1"
                "Timestamp"     "1790000000"
            }
        }
        '''
        self.assertEqual(parse_loginusers_vdf(sample_vdf), 1232389685)

    def test_parse_match_mode(self) -> None:
        self.assertEqual(
            parse_match_mode({"game_mode_parsed": "KECitadelGameModeStreetBrawl", "match_mode_parsed": "Unranked"}),
            MatchMode.STREET_BRAWL,
        )
        self.assertEqual(
            parse_match_mode({"game_mode_parsed": "KECitadelGameModeNormal", "match_mode_parsed": "Ranked"}),
            MatchMode.RANKED,
        )
        self.assertEqual(
            parse_match_mode({"game_mode_parsed": "KECitadelGameModeNormal", "match_mode_parsed": "Unranked"}),
            MatchMode.UNRANKED,
        )
        self.assertEqual(
            parse_match_mode({"game_mode_parsed": "KECitadelGameModeNormal", "match_mode_parsed": "CoopBot"}),
            MatchMode.BOT_MATCH,
        )
        self.assertEqual(
            parse_match_mode({"game_mode_parsed": "KECitadelGameModeNormal", "match_mode_parsed": "NewPlayerPlacement"}),
            MatchMode.CALIBRATION,
        )

    def test_hero_store_codename_by_id(self) -> None:
        self.assertEqual(self.store.codename_by_id(88), "baba")
        self.assertEqual(self.store.codename_by_id(86), "artist")
        self.assertEqual(self.store.codename_by_id(1), "inferno")

    def test_poller_updates_state_and_resets_when_match_ends(self) -> None:
        state = GameState()
        state.enter_main_menu()
        notifications: list[GamePhase] = []

        poller = ActiveMatchPoller(
            state=state,
            hero_store=self.store,
            has_active_log=lambda: False,
            account_id_provider=lambda: 1232389685,
            on_state_change=lambda s: notifications.append(s.phase),
        )

        fake_match = [
            {
                "match_id": 999001,
                "start_time": 1796037000,
                "winning_team": None,
                "game_mode_parsed": "KECitadelGameModeNormal",
                "match_mode_parsed": "Unranked",
                "players": [
                    {"account_id": 1232389685, "team": 0, "hero_id": 88},
                    {"account_id": 42, "team": 1, "hero_id": 1},
                ],
            }
        ]

        with patch.object(poller, "_fetch_active_matches", return_value=fake_match):
            changed = poller.poll_once()

        self.assertTrue(changed)
        self.assertEqual(state.phase, GamePhase.IN_MATCH)
        self.assertEqual(state.match_mode, MatchMode.UNRANKED)
        self.assertEqual(state.hero_key, "baba")
        self.assertEqual(state.hero_display_name, "Baba")
        self.assertEqual(state.match_start_time, 1796037000.0)
        self.assertTrue((state.hero_asset_name or "").startswith("https://"))
        self.assertEqual(notifications, [GamePhase.IN_MATCH])

        # Match ends -> API returns empty list -> state returns to MAIN_MENU
        with patch.object(poller, "_fetch_active_matches", return_value=[]):
            changed = poller.poll_once()

        self.assertTrue(changed)
        self.assertEqual(state.phase, GamePhase.MAIN_MENU)
        self.assertIsNone(state.hero_key)
        self.assertEqual(notifications, [GamePhase.IN_MATCH, GamePhase.MAIN_MENU])

    def test_poller_yields_when_console_log_is_active(self) -> None:
        state = GameState()
        state.enter_hideout()
        state.set_hero("inferno")

        poller = ActiveMatchPoller(
            state=state,
            hero_store=self.store,
            has_active_log=lambda: True,
            account_id_provider=lambda: 1232389685,
        )

        with patch.object(poller, "_fetch_active_matches") as mock_fetch:
            changed = poller.poll_once()
            self.assertFalse(changed)
            mock_fetch.assert_not_called()

        self.assertEqual(state.phase, GamePhase.HIDEOUT)
        self.assertEqual(state.hero_key, "inferno")


if __name__ == "__main__":
    unittest.main()
