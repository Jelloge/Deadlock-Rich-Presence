"""
Fetches hero data (names, hideout flavour text, portrait image URLs, and VMDL
model folder aliases) dynamically from the Deadlock API and caches it locally.

The API (https://api.deadlock-api.com/v1/assets/heroes?language=english) returns
hero objects with:
  - class_name: e.g. "hero_inferno"  (strip "hero_" prefix -> canonical codename)
  - name:       e.g. "Infernus"      (display name for Discord)
  - hideout_rich_presence: e.g. "Mixing Drinks In The Hideout"
  - images:     dict of direct HTTPS PNG/WEBP URLs (e.g. "icon_hero_card")
  - models:     dict of VMDL paths (used to auto-discover folder aliases like
                "abrams" -> "atlas" or "doorman_v2" -> "doorman")

Cache is stored in <exe_dir>/cache/heroes.json and refreshed every 24 h.
If an unrecognized hero appears in console.log (e.g. right after a game patch),
a rate-limited background refresh is triggered automatically.
Falls back to an embedded dataset when the API is unreachable.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable, TypedDict

logger = logging.getLogger(__name__)

# ── types ──────────────────────────────────────────────────────────────────────

class HeroInfo(TypedDict, total=False):
    id: int             # Numeric hero ID from Deadlock API (e.g. 1 for Infernus)
    name: str
    hideout_text: str   # maps to API field "hideout_rich_presence"
    asset_key: str      # Discord named-asset key, e.g. "hero_inferno"
    image_url: str      # Direct HTTPS portrait URL for Discord Rich Presence
    codename: str       # Canonical codename (without "hero_" prefix)


# ── constants ──────────────────────────────────────────────────────────────────

_CACHE_SCHEMA_VERSION = 3
_CACHE_TTL_SECONDS = 24 * 60 * 60       # 24 hours
_UNKNOWN_REFRESH_COOLDOWN = 5 * 60      # 5 minutes between unknown-hero refreshes
_TIMEOUT_SECONDS = 10
_DISCORD_MAX_IMAGE_URL_LEN = 256
_USER_AGENT = "DeadlockRPC/1.6"

_DEFAULT_API_URLS: tuple[str, ...] = (
    "https://api.deadlock-api.com/v1/assets/heroes?language=english",
)

# Preference order for Discord Rich Presence large_image URLs.
_IMAGE_FIELD_PRIORITY: tuple[str, ...] = (
    "icon_hero_card",
    "icon_image_small",
    "top_bar_vertical_image",
    "minimap_image",
)

_VMDL_HERO_RE = re.compile(r"models/heroes(?:_[a-z0-9]+)?/(\w+)/", re.IGNORECASE)
_IGNORED_VMDL_FOLDERS = frozenset({"gen_man", "generic", "placeholder", "default"})


# ── embedded fallback (keeps the app working when offline) ─────────────────────

_FALLBACK: dict[str, HeroInfo] = {
    "inferno":     {"name": "Infernus",      "hideout_text": "Mixing Drinks In The Hideout",                      "asset_key": "hero_inferno",     "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/inferno_card.png",     "codename": "inferno"},
    "gigawatt":    {"name": "Seven",         "hideout_text": "Plotting In The Hideout",                           "asset_key": "hero_gigawatt",    "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/gigawatt_card.png",    "codename": "gigawatt"},
    "hornet":      {"name": "Vindicta",      "hideout_text": "Plotting Against Hathorne In The Hideout",          "asset_key": "hero_hornet",      "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/hornet_card.png",      "codename": "hornet"},
    "ghost":       {"name": "Lady Geist",    "hideout_text": "Being Fabulous In The Hideout",                     "asset_key": "hero_ghost",       "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/spectre_card.png",     "codename": "ghost"},
    "atlas":       {"name": "Abrams",        "hideout_text": "Investigating The Hideout",                         "asset_key": "hero_atlas",       "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/bull_card.png",        "codename": "atlas"},
    "wraith":      {"name": "Wraith",        "hideout_text": "Gambling In The Hideout",                           "asset_key": "hero_wraith",      "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/wraith_card.png",      "codename": "wraith"},
    "forge":       {"name": "McGinnis",      "hideout_text": "Tinkering In The Hideout",                          "asset_key": "hero_forge",       "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/engineer_card.png",    "codename": "forge"},
    "chrono":      {"name": "Paradox",       "hideout_text": "Scheming In The Hideout",                           "asset_key": "hero_chrono",      "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/chrono_card.png",      "codename": "chrono"},
    "dynamo":      {"name": "Dynamo",        "hideout_text": "Pontificating in the Hideout",                      "asset_key": "hero_dynamo",      "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/sumo_card.png",        "codename": "dynamo"},
    "kelvin":      {"name": "Kelvin",        "hideout_text": "Chilling In The Hideout",                           "asset_key": "hero_kelvin",      "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/kelvin_card.png",      "codename": "kelvin"},
    "haze":        {"name": "Haze",          "hideout_text": "Sleep Walking In The Hideout",                      "asset_key": "hero_haze",        "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/haze_card.png",        "codename": "haze"},
    "astro":       {"name": "Holliday",      "hideout_text": "Solving Mysteries In The Hideout",                  "asset_key": "hero_astro",       "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/astro_card.png",       "codename": "astro"},
    "bebop":       {"name": "Bebop",         "hideout_text": "Ignoring Lash In The Hideout",                      "asset_key": "hero_bebop",       "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/bebop_card.png",       "codename": "bebop"},
    "nano":        {"name": "Calico",        "hideout_text": "Playing With Ava In The Hideout",                   "asset_key": "hero_nano",        "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/nano_card.png",        "codename": "nano"},
    "orion":       {"name": "Grey Talon",    "hideout_text": "Mourning In The Hideout",                           "asset_key": "hero_orion",       "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/archer_card.png",      "codename": "orion"},
    "krill":       {"name": "Mo & Krill",    "hideout_text": "Relaxing in the Hideout",                           "asset_key": "hero_krill",       "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/digger_card.png",      "codename": "krill"},
    "shiv":        {"name": "Shiv",          "hideout_text": "Playing With Knives In The Hideout",                "asset_key": "hero_shiv",        "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/shiv_card.png",        "codename": "shiv"},
    "tengu":       {"name": "Ivy",           "hideout_text": "Wishing the Arroyos were In The Hideout",           "asset_key": "hero_tengu",       "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/tengu_card.png",       "codename": "tengu"},
    "warden":      {"name": "Warden",        "hideout_text": "Training In The Hideout",                           "asset_key": "hero_warden",      "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/warden_card.png",      "codename": "warden"},
    "yamato":      {"name": "Yamato",        "hideout_text": "Reminiscing In The Hideout",                        "asset_key": "hero_yamato",      "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/yamato_card.png",      "codename": "yamato"},
    "lash":        {"name": "Lash",          "hideout_text": "Thinking About Lash In The Hideout",                "asset_key": "hero_lash",        "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/lash_card.png",        "codename": "lash"},
    "viscous":     {"name": "Viscous",       "hideout_text": "Wishing the Hideout Was The Cube",                  "asset_key": "hero_viscous",     "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/viscous_card.png",     "codename": "viscous"},
    "synth":       {"name": "Pocket",        "hideout_text": "Sulking In The Hideout",                            "asset_key": "hero_synth",       "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/synth_card.png",       "codename": "synth"},
    "mirage":      {"name": "Mirage",        "hideout_text": "Dreaming Of Wyoming In The Hideout",                "asset_key": "hero_mirage",      "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/mirage_card.png",      "codename": "mirage"},
    "viper":       {"name": "Vyper",         "hideout_text": "Making Pruno In The Hideout",                       "asset_key": "hero_viper",       "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/kali_card.png",        "codename": "viper"},
    "magician":    {"name": "Sinclair",      "hideout_text": "Working Magic In The Hideout",                      "asset_key": "hero_magician",    "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/magician_card.png",    "codename": "magician"},
    "vampirebat":  {"name": "Mina",          "hideout_text": "Grabbing A Bite In The Hideout",                    "asset_key": "hero_vampirebat",  "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/vampirebat_card.png",  "codename": "vampirebat"},
    "drifter":     {"name": "Drifter",       "hideout_text": "Prowling In The Hideout",                           "asset_key": "hero_drifter",     "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/drifter_card.png",     "codename": "drifter"},
    "priest":      {"name": "Venator",       "hideout_text": "Blessing Ammunition In The Hideout",                "asset_key": "hero_priest",      "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/priest_card.png",      "codename": "priest"},
    "frank":       {"name": "Victor",        "hideout_text": "Brooding In The Hideout",                           "asset_key": "hero_frank",       "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/frank_card.png",       "codename": "frank"},
    "bookworm":    {"name": "Paige",         "hideout_text": "Reading In The Hideout",                            "asset_key": "hero_bookworm",    "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/bookworm_card.png",    "codename": "bookworm"},
    "doorman":     {"name": "The Doorman",   "hideout_text": "At Your Service In The Hideout",                    "asset_key": "hero_doorman",     "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/doorman_card.png",     "codename": "doorman"},
    "punkgoat":    {"name": "Billy",         "hideout_text": "Ranting In The Hideout",                            "asset_key": "hero_punkgoat",    "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/punkgoat_card.png",    "codename": "punkgoat"},
    "necro":       {"name": "Graves",        "hideout_text": "Playing With The Dead In The Hideout",              "asset_key": "hero_necro",       "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/necro_card.png",       "codename": "necro"},
    "fencer":      {"name": "Apollo",        "hideout_text": "Striving Towards Perfection In The Hideout",        "asset_key": "hero_fencer",      "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/fencer_card.png",      "codename": "fencer"},
    "deadpack":    {"name": "Deadman Danny", "hideout_text": "Testing Fine Fairfax Products In The Hideout",      "asset_key": "hero_deadpack",    "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/deadpack_card.png",    "codename": "deadpack"},
    "familiar":    {"name": "Rem",           "hideout_text": "Having Sweet Dreams In The Hideout",                "asset_key": "hero_familiar",    "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/familiar_card.png",    "codename": "familiar"},
    "werewolf":    {"name": "Silver",        "hideout_text": "Figuring Out What Happened Last Night In The Hideout", "asset_key": "hero_werewolf", "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/werewolf_card.png",    "codename": "werewolf"},
    "unicorn":     {"name": "Celeste",       "hideout_text": "Cleaning Up Glitter In The Hideout",                "asset_key": "hero_unicorn",     "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/unicorn_card.png",     "codename": "unicorn"},
    "ratking":     {"name": "Rat King",      "hideout_text": "Wishing The Hideout Was On Long Island",            "asset_key": "hero_ratking",     "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/ratking_card.png",     "codename": "ratking"},
    "chessmaster": {"name": "Solomon",       "hideout_text": "Planning Moves In The Hideout",                     "asset_key": "hero_chessmaster", "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/chessmaster_card.png", "codename": "chessmaster"},
    "artist":      {"name": "Violet",        "hideout_text": "Painting In The Hideout",                           "asset_key": "hero_artist",      "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/artist_card.png",      "codename": "artist"},
    "nurse":       {"name": "Nurse Harrow",  "hideout_text": "Conducting Rounds In The Hideout",                  "asset_key": "hero_nurse",       "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/nurse_card.png",       "codename": "nurse"},
    "baba":        {"name": "Baba",          "hideout_text": "Hating Mildred In The Hideout",                     "asset_key": "hero_baba",        "image_url": "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/baba_card.png",        "codename": "baba"},
}

_FALLBACK_ALIASES: dict[str, str] = {
    "abrams":            "atlas",
    "archer":            "orion",
    "digger":            "krill",
    "doorman_v2":        "doorman",
    "geist":             "ghost",
    "gigawatt_prisoner": "gigawatt",
    "hornet_v3":         "hornet",
    "ivy":               "tengu",
    "kelvin_v2":         "kelvin",
    "magician_v2":       "magician",
    "mcginnis":          "forge",
    "mirage_v2":         "mirage",
    "pocket":            "synth",
    "silver":            "werewolf",
    "yamato_v2":         "yamato",
}

_FALLBACK_IDS: dict[int, str] = {
    1: "inferno", 2: "gigawatt", 3: "hornet", 4: "ghost", 6: "atlas",
    7: "wraith", 8: "forge", 10: "chrono", 11: "dynamo", 12: "kelvin",
    13: "haze", 14: "astro", 15: "bebop", 16: "nano", 17: "orion",
    18: "krill", 19: "shiv", 20: "tengu", 25: "warden", 27: "yamato",
    31: "lash", 35: "viscous", 50: "synth", 52: "mirage", 58: "viper",
    60: "magician", 63: "vampirebat", 64: "drifter", 65: "priest", 66: "frank",
    67: "bookworm", 69: "doorman", 72: "punkgoat", 76: "necro", 77: "fencer",
    78: "deadpack", 79: "familiar", 80: "werewolf", 81: "unicorn", 84: "ratking",
    85: "chessmaster", 86: "artist", 87: "nurse", 88: "baba",
}


# ── helpers ────────────────────────────────────────────────────────────────────

def _pick_image_url(images: dict | None) -> str:
    """Return the best Discord-compatible HTTPS image URL from the API images dict."""
    if not isinstance(images, dict):
        return ""
    for field in _IMAGE_FIELD_PRIORITY:
        url = images.get(field)
        if (
            isinstance(url, str)
            and url.startswith("https://")
            and len(url) <= _DISCORD_MAX_IMAGE_URL_LEN
        ):
            return url
    return ""


def _extract_vmdl_folders(models: dict | None) -> set[str]:
    """Extract VMDL hero folder names from the API hero's models dict."""
    folders: set[str] = set()
    if not isinstance(models, dict):
        return folders
    for value in models.values():
        if isinstance(value, str):
            m = _VMDL_HERO_RE.search(value)
            if m:
                folder = m.group(1).lower()
                if folder not in _IGNORED_VMDL_FOLDERS:
                    folders.add(folder)
    return folders


def _parse_api_heroes(heroes: list[dict]) -> tuple[dict[str, HeroInfo], dict[str, str], dict[int, str]]:
    """
    Parse the raw Deadlock API hero list into:
      - parsed: canonical codename -> HeroInfo
      - aliases: VMDL folder / display-name alias -> canonical codename
      - id_map: numeric hero_id -> canonical codename
    """
    parsed: dict[str, HeroInfo] = {}
    aliases: dict[str, str] = {}
    id_map: dict[int, str] = {}

    # Pass 1: canonical entries
    for hero in heroes:
        if not isinstance(hero, dict):
            continue
        class_name = str(hero.get("class_name") or "").strip().lower()
        name = str(hero.get("name") or "").strip()
        if not class_name or not name:
            continue

        codename = class_name.removeprefix("hero_")
        raw_hideout = hero.get("hideout_rich_presence")
        hideout_text = raw_hideout.strip() if isinstance(raw_hideout, str) and raw_hideout.strip() else "In the Hideout"

        # Preserve curated fallback flavour text if the API lacks one
        fallback_entry = _FALLBACK.get(codename)
        if hideout_text == "In the Hideout" and fallback_entry:
            fb_hideout = fallback_entry.get("hideout_text", "")
            if fb_hideout and fb_hideout != "In the Hideout":
                hideout_text = fb_hideout

        image_url = _pick_image_url(hero.get("images"))
        if not image_url and fallback_entry:
            image_url = fallback_entry.get("image_url", "")

        info = HeroInfo(
            name=name,
            hideout_text=hideout_text,
            asset_key=class_name,
            image_url=image_url,
            codename=codename,
        )
        raw_id = hero.get("id")
        if isinstance(raw_id, int):
            info["id"] = raw_id
            id_map[raw_id] = codename

        parsed[codename] = info

    # Pass 2: dynamic VMDL folder & display-name aliases from active playable heroes
    # (Skip disabled / placeholder heroes so they never clobber real heroes.)
    for hero in heroes:
        if not isinstance(hero, dict):
            continue
        if not hero.get("player_selectable") or hero.get("disabled"):
            continue
        class_name = str(hero.get("class_name") or "").strip().lower()
        name = str(hero.get("name") or "").strip()
        if not class_name or not name:
            continue

        codename = class_name.removeprefix("hero_")
        if codename not in parsed:
            continue

        for folder in _extract_vmdl_folders(hero.get("models")):
            if folder != codename and folder not in parsed:
                aliases.setdefault(folder, codename)

        # Safe alphanumeric display-name alias (e.g. "silver" -> "werewolf")
        name_slug = re.sub(r"[^a-z0-9]+", "", name.lower())
        if name_slug and name_slug != codename and name_slug not in parsed:
            aliases.setdefault(name_slug, codename)

    return parsed, aliases, id_map


# ── store ──────────────────────────────────────────────────────────────────────

class HeroDataStore:
    """
    Thread-safe store providing hero metadata (display name, hideout flavour
    text, portrait URL, and VMDL alias resolution).
    """

    def __init__(
        self,
        cache_dir: Path,
        api_urls: list[str] | tuple[str, ...] | None = None,
        image_mode: str = "url",
        on_refresh: Callable[[], None] | None = None,
    ) -> None:
        self._cache_path = cache_dir / "heroes.json"
        self._api_urls: tuple[str, ...] = tuple(api_urls) if api_urls else _DEFAULT_API_URLS
        self._image_mode = (image_mode or "url").lower()
        self._on_refresh = on_refresh

        self._lock = threading.RLock()
        self._data: dict[str, HeroInfo] = dict(_FALLBACK)
        self._aliases: dict[str, str] = dict(_FALLBACK_ALIASES)
        self._by_id: dict[int, str] = dict(_FALLBACK_IDS)
        self._last_refresh_attempt: float = 0.0
        self._refreshing: bool = False

    # ── public API ─────────────────────────────────────────────────────────────

    def load(self) -> None:
        """Load from fresh cache, or fetch from API. Silently falls back if unavailable."""
        if self._try_load_cache():
            return
        self._fetch_from_api()

    def refresh(self) -> bool:
        """Force an immediate refresh from the API. Returns True on success."""
        ok = self._fetch_from_api()
        if ok and self._on_refresh:
            try:
                self._on_refresh()
            except Exception as e:
                logger.debug("Hero refresh callback error: %s", e)
        return ok

    def refresh_if_unknown(self, codename: str) -> None:
        """
        Trigger a non-blocking, rate-limited background API refresh when a
        previously unseen hero codename appears (e.g. after a game update).
        """
        if self.get(codename) is not None:
            return

        now = time.time()
        with self._lock:
            if self._refreshing or (now - self._last_refresh_attempt) < _UNKNOWN_REFRESH_COOLDOWN:
                return
            self._refreshing = True
            self._last_refresh_attempt = now

        def _worker() -> None:
            try:
                logger.info("Unknown hero '%s' detected — refreshing hero data from API...", codename)
                ok = self._fetch_from_api()
                if ok and self._on_refresh:
                    self._on_refresh()
            except Exception as e:
                logger.debug("Background hero refresh error: %s", e)
            finally:
                with self._lock:
                    self._refreshing = False

        threading.Thread(target=_worker, daemon=True, name="hero-refresh").start()

    def codename_by_id(self, hero_id: int) -> str | None:
        """Resolve a numeric hero_id (e.g. from /v1/matches/active) to its canonical codename."""
        with self._lock:
            codename = self._by_id.get(hero_id)
        if codename is None:
            self.refresh_if_unknown(f"id:{hero_id}")
        return codename

    def resolve_codename(self, key: str) -> str | None:
        """Resolve a codename or VMDL alias to its canonical codename, or None if unknown."""
        norm = key.strip().lower().removeprefix("hero_")
        if not norm:
            return None
        with self._lock:
            if norm in self._data:
                return norm
            target = self._aliases.get(norm)
            if target and target in self._data:
                return target
        return None

    def get(self, codename: str) -> HeroInfo | None:
        """Return HeroInfo for a codename or VMDL alias (e.g. 'inferno' or 'abrams'), or None."""
        canonical = self.resolve_codename(codename)
        if canonical is None:
            return None
        with self._lock:
            return self._data.get(canonical)

    def display_name(self, codename: str) -> str:
        """Return display name, falling back to a title-cased version of the key."""
        info = self.get(codename)
        if info and info.get("name"):
            return info["name"]
        return codename.removeprefix("hero_").replace("_", " ").title()

    def hideout_text(self, codename: str) -> str:
        """Return the hideout presence text (e.g. 'Mixing Drinks In The Hideout')."""
        info = self.get(codename)
        if info and info.get("hideout_text") and info["hideout_text"] != "In the Hideout":
            return info["hideout_text"]
        return "In the Hideout"

    def discord_image(self, codename: str) -> str | None:
        """
        Return the image value for Discord Rich Presence `large_image`:
          - In 'url' mode (default): direct HTTPS portrait URL from the API,
            falling back to the named asset key if no URL is available.
          - In 'asset' mode: Discord Developer Portal named asset key.
          - Returns None for completely unknown heroes so presence.py falls
            back cleanly to the Deadlock logo instead of a broken asset key.
        """
        info = self.get(codename)
        if not info:
            return None
        if self._image_mode != "asset":
            url = info.get("image_url")
            if url:
                return url
        return info.get("asset_key") or None

    def asset_key(self, codename: str) -> str:
        """Return Discord named-asset key for the hero, e.g. 'hero_inferno'."""
        info = self.get(codename)
        if info and info.get("asset_key"):
            return info["asset_key"]
        return f"hero_{codename.lower().removeprefix('hero_')}"

    # ── private ────────────────────────────────────────────────────────────────

    def _try_load_cache(self) -> bool:
        """Return True if cache exists, matches the current schema, and is fresh."""
        if not self._cache_path.exists():
            return False
        try:
            stat = self._cache_path.stat()
            age = time.time() - stat.st_mtime
            if age > _CACHE_TTL_SECONDS:
                logger.debug("Hero cache is stale (%.0f h old), refreshing.", age / 3600)
                return False

            with open(self._cache_path, encoding="utf-8") as f:
                cached = json.load(f)

            if (
                not isinstance(cached, dict)
                or cached.get("schema_version") != _CACHE_SCHEMA_VERSION
                or not isinstance(cached.get("heroes"), dict)
                or not cached["heroes"]
            ):
                logger.info("Hero cache schema outdated, refreshing from API.")
                return False

            heroes: dict[str, HeroInfo] = cached["heroes"]
            aliases: dict[str, str] = cached.get("aliases") or {}
            raw_id_map: dict[str, str] = cached.get("id_map") or {}
            id_map: dict[int, str] = {}
            for k, v in raw_id_map.items():
                try:
                    id_map[int(k)] = v
                except (ValueError, TypeError):
                    continue

            with self._lock:
                self._data = {**_FALLBACK, **heroes}
                self._aliases = {**_FALLBACK_ALIASES, **aliases}
                self._by_id = {**_FALLBACK_IDS, **id_map}

            logger.info("Loaded hero data from cache (%d heroes, %d aliases).", len(self._data), len(self._aliases))
            return True
        except Exception as e:
            logger.warning("Failed to read hero cache: %s", e)
            return False

    def _http_get_json(self, url: str) -> list[dict]:
        """Fetch JSON from URL using requests (or urllib fallback)."""
        headers = {"User-Agent": _USER_AGENT, "Accept": "application/json"}
        try:
            import requests
            resp = requests.get(url, headers=headers, timeout=_TIMEOUT_SECONDS)
            resp.raise_for_status()
            return resp.json()
        except ImportError:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=_TIMEOUT_SECONDS) as resp:
                return json.loads(resp.read().decode("utf-8"))

    def _fetch_from_api(self) -> bool:
        """Fetch hero list from API and merge into store. Save to cache on success."""
        heroes: list[dict] | None = None
        last_err: Exception | None = None

        for url in self._api_urls:
            try:
                logger.info("Fetching hero data from %s ...", url)
                data = self._http_get_json(url)
                if isinstance(data, list) and data:
                    heroes = data
                    break
            except Exception as e:
                last_err = e
                logger.warning("Hero API fetch failed (%s): %s", url, e)

        if not heroes:
            logger.warning("Hero API unavailable, using fallback data (%s).", last_err or "empty response")
            return False

        parsed, aliases, id_map = _parse_api_heroes(heroes)
        if not parsed:
            logger.warning("API returned no parseable heroes, using fallback.")
            return False

        with self._lock:
            self._data = {**_FALLBACK, **parsed}
            self._aliases = {**_FALLBACK_ALIASES, **aliases}
            self._by_id = {**_FALLBACK_IDS, **id_map}

        logger.info("Loaded %d heroes (%d aliases) from API.", len(parsed), len(aliases))
        self._save_cache(parsed, aliases, id_map)
        return True

    def _save_cache(self, heroes: dict[str, HeroInfo], aliases: dict[str, str], id_map: dict[int, str]) -> None:
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "schema_version": _CACHE_SCHEMA_VERSION,
                "fetched_at": time.time(),
                "heroes": heroes,
                "aliases": aliases,
                "id_map": {str(k): v for k, v in id_map.items()},
            }
            with open(self._cache_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            logger.debug("Hero cache saved to %s", self._cache_path)
        except Exception as e:
            logger.warning("Could not save hero cache: %s", e)
