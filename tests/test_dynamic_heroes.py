"""Tests for dynamic hero fetching, portrait URLs, VMDL alias resolution, and log parsing."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from hero_data import HeroDataStore, _parse_api_heroes, _CACHE_SCHEMA_VERSION
from game_state import GamePhase, GameState, MatchMode, set_hero_store
from console_log import LogWatcher


class TestDynamicHeroFetching(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cache_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        set_hero_store(None)  # type: ignore[arg-type]
        self._tmp.cleanup()

    def test_parse_api_heroes_extracts_urls_and_aliases(self) -> None:
        sample = [
            {
                "id": 6,
                "class_name": "hero_atlas",
                "name": "Abrams",
                "player_selectable": True,
                "disabled": False,
                "hideout_rich_presence": "Investigating The Hideout",
                "images": {
                    "icon_hero_card": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/bull_card.png",
                },
                "models": {
                    "default_model": "models/heroes_wip/abrams/abrams.vmdl",
                },
            },
            {
                "id": 999,
                "class_name": "hero_futurebot",
                "name": "Future Bot",
                "player_selectable": True,
                "disabled": False,
                "hideout_rich_presence": "Charging In The Hideout",
                "images": {
                    "icon_hero_card": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/futurebot_card.png",
                },
                "models": {
                    "default_model": "models/heroes_staging/futurebot_v2/futurebot.vmdl",
                },
            },
            {
                # Disabled placeholder reusing a real hero's folder must NOT clobber aliases
                "id": 1000,
                "class_name": "hero_placeholder",
                "name": "Placeholder",
                "player_selectable": False,
                "disabled": True,
                "hideout_rich_presence": None,
                "images": {},
                "models": {
                    "default_model": "models/heroes_wip/abrams/abrams.vmdl",
                    "alt_model": "models/heroes_wip/gen_man/gen_man.vmdl",
                },
            },
        ]
        parsed, aliases, id_map = _parse_api_heroes(sample)
        self.assertIn("atlas", parsed)
        self.assertIn("futurebot", parsed)
        self.assertEqual(aliases.get("abrams"), "atlas")
        self.assertEqual(aliases.get("futurebot_v2"), "futurebot")
        self.assertEqual(aliases.get("futurebot"), None)  # already canonical
        self.assertNotIn("gen_man", aliases)
        self.assertEqual(id_map.get(6), "atlas")
        self.assertEqual(id_map.get(999), "futurebot")

    def test_live_api_fetch_and_cache_roundtrip(self) -> None:
        store = HeroDataStore(cache_dir=self.cache_dir)
        store.load()

        # Verify cache v2 was written
        cache_file = self.cache_dir / "heroes.json"
        self.assertTrue(cache_file.exists())
        cached = json.loads(cache_file.read_text(encoding="utf-8"))
        self.assertEqual(cached["schema_version"], _CACHE_SCHEMA_VERSION)
        self.assertGreaterEqual(len(cached["heroes"]), 40)

        # Verify new heroes resolve cleanly with HTTPS card URLs
        for codename, expected_name in [
            ("baba", "Baba"),
            ("nurse", "Nurse Harrow"),
            ("artist", "Violet"),
            ("chessmaster", "Solomon"),
            ("ratking", "Rat King"),
            ("unicorn", "Celeste"),
            ("familiar", "Rem"),
            ("werewolf", "Silver"),
            ("fencer", "Apollo"),
            ("necro", "Graves"),
        ]:
            self.assertEqual(store.display_name(codename), expected_name)
            img = store.discord_image(codename)
            self.assertIsNotNone(img)
            assert img is not None
            self.assertTrue(img.startswith("https://"), f"Expected URL for {codename}, got {img}")
            self.assertLessEqual(len(img), 256)

        # Verify VMDL aliases resolve to canonical hero
        self.assertEqual(store.display_name("abrams"), "Abrams")
        self.assertEqual(store.display_name("archer"), "Grey Talon")
        self.assertEqual(store.display_name("digger"), "Mo & Krill")
        self.assertEqual(store.display_name("doorman_v2"), "The Doorman")
        self.assertEqual(store.display_name("gigawatt_prisoner"), "Seven")

        # Reload from cache without network
        store2 = HeroDataStore(cache_dir=self.cache_dir, api_urls=["https://invalid.local/nope"])
        store2.load()
        self.assertEqual(store2.display_name("baba"), "Baba")
        self.assertTrue((store2.discord_image("baba") or "").startswith("https://"))

    def test_old_v1_cache_triggers_refresh(self) -> None:
        # Write a legacy v1 cache without schema_version or image_url
        cache_file = self.cache_dir / "heroes.json"
        cache_file.write_text(
            json.dumps({"inferno": {"name": "Infernus", "hideout_text": "Old", "asset_key": "hero_inferno"}}),
            encoding="utf-8",
        )
        store = HeroDataStore(cache_dir=self.cache_dir)
        store.load()
        # Should have refreshed from live API and upgraded cache schema
        upgraded = json.loads(cache_file.read_text(encoding="utf-8"))
        self.assertEqual(upgraded.get("schema_version"), _CACHE_SCHEMA_VERSION)
        self.assertTrue((store.discord_image("inferno") or "").startswith("https://"))

    def test_unknown_hero_triggers_background_refresh(self) -> None:
        refreshed = threading.Event()
        fake_api_response = [
            {
                "class_name": "hero_brandnew",
                "name": "Brand New",
                "player_selectable": True,
                "disabled": False,
                "hideout_rich_presence": "Arriving In The Hideout",
                "images": {
                    "icon_hero_card": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/brandnew_card.png",
                },
                "models": {
                    "default_model": "models/heroes_wip/brandnew_v1/brandnew.vmdl",
                },
            }
        ]

        store = HeroDataStore(cache_dir=self.cache_dir, on_refresh=refreshed.set)
        set_hero_store(store)
        state = GameState()

        with patch.object(store, "_http_get_json", return_value=fake_api_response):
            state.set_hero("brandnew_v1")
            self.assertTrue(refreshed.wait(timeout=3.0), "Background refresh did not fire")

        # After refresh, alias and hero data are populated
        self.assertEqual(store.display_name("brandnew_v1"), "Brand New")
        self.assertEqual(store.hideout_text("brandnew_v1"), "Arriving In The Hideout")
        self.assertEqual(
            store.discord_image("brandnew_v1"),
            "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/brandnew_card.png",
        )

    def test_offline_fallback_and_unknown_hero_image_none(self) -> None:
        store = HeroDataStore(cache_dir=self.cache_dir, api_urls=["https://nonexistent.invalid/heroes"])
        store.load()
        set_hero_store(store)

        # Fallback still knows Baba & Silver
        self.assertEqual(store.display_name("baba"), "Baba")
        self.assertTrue((store.discord_image("baba") or "").startswith("https://"))

        # Silver wolf form swap still returns special asset key
        state = GameState()
        state.set_hero("werewolf")
        self.assertTrue((state.hero_asset_name or "").startswith("https://"))
        state.is_transformed = True
        self.assertEqual(state.hero_asset_name, "hero_werewolf_wolf")

        # Completely unknown hero offline returns None for discord_image (falls back to deadlock_logo)
        self.assertIsNone(store.discord_image("totally_unknown_hero_xyz"))
        self.assertEqual(store.display_name("totally_unknown_hero_xyz"), "Totally Unknown Hero Xyz")

    def test_log_watcher_with_new_heroes(self) -> None:
        cfg = json.loads((SRC / "config.json").read_text(encoding="utf-8"))
        store = HeroDataStore(cache_dir=self.cache_dir)
        store.load()
        set_hero_store(store)

        state = GameState()
        state.enter_hideout()
        watcher = LogWatcher(
            log_path=self.cache_dir / "console.log",
            state=state,
            patterns=cfg["log_patterns"],
            hideout_maps=cfg["hideout_maps"],
            process_names=[],
            map_to_mode=cfg["map_to_mode"],
        )
        watcher._hideout_loaded = True

        # Switch hero in hideout via VMDL line (new hero Violet / artist)
        watcher._process_line("VMDL Camera Pose Success! models/heroes_wip/artist/artist.vmdl")
        self.assertEqual(state.hero_key, "artist")
        self.assertEqual(state.hero_display_name, "Violet")
        self.assertEqual(state.hero_hideout_text, "Painting In The Hideout")
        self.assertTrue((state.hero_asset_name or "").startswith("https://"))

        # Switch hero via server Loaded hero line (Baba)
        watcher._process_line("[Server] Loaded hero 88/hero_baba")
        self.assertEqual(state.hero_key, "baba")
        self.assertEqual(state.hero_display_name, "Baba")
        self.assertEqual(state.hero_hideout_text, "Hating Mildred In The Hideout")

        # Alias match in-match: abrams and atlas should normalize to the same canonical hero
        watcher._process_line("Lobby 123 for Match 456 created")
        watcher._process_line("VMDL Camera Pose Success! models/heroes_wip/abrams/abrams.vmdl")
        self.assertEqual(state.hero_key, "atlas")
        self.assertEqual(state.hero_display_name, "Abrams")

    def test_presence_payload_uses_dynamic_urls_and_safe_fallback(self) -> None:
        import types

        fake_pypresence = types.ModuleType("pypresence")
        fake_pypresence.Presence = object  # type: ignore[attr-defined]
        fake_pypresence.exceptions = types.SimpleNamespace(InvalidID=Exception)  # type: ignore[attr-defined]

        store = HeroDataStore(cache_dir=self.cache_dir)
        store.load()
        set_hero_store(store)

        with patch.dict(sys.modules, {"pypresence": fake_pypresence}):
            from presence import DiscordRPC

            rpc = DiscordRPC("1474302474474094634", {"logo": "deadlock_logo", "logo_text": "Deadlock"})

            # New hero in hideout
            state = GameState()
            state.enter_hideout()
            state.set_hero("baba")
            payload = rpc._build_presence(state)
            self.assertEqual(payload["details"], "Hating Mildred In The Hideout")
            self.assertEqual(
                payload["large_image"],
                "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/baba_card.png",
            )

            # New hero in match
            state.start_match(MatchMode.UNRANKED)
            state.set_hero("artist")
            payload = rpc._build_presence(state)
            self.assertEqual(payload["state"], "Playing as Violet")
            self.assertEqual(payload["small_image"], "deadlock_logo")
            self.assertEqual(payload["small_text"], "Violet")
            self.assertEqual(
                payload["large_image"],
                "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/artist_card.png",
            )

            # Unknown hero offline falls back to deadlock_logo
            offline_store = HeroDataStore(cache_dir=self.cache_dir, api_urls=["https://nonexistent.invalid/heroes"])
            set_hero_store(offline_store)
            state.hero_key = "brand_new_offline_hero"
            payload = rpc._build_presence(state)
            self.assertEqual(payload["large_image"], "deadlock_logo")


if __name__ == "__main__":
    unittest.main()
