"""Core domain models for Robbo Obibok v2."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class Collection:
    id: str
    name: str
    extensions: list[str]
    archive_path: str
    cache_file: str
    volume: int = 100
    flip_tag: str = ""
    icon: str = ""
    footer: str = ""
    color: int = 0x00FF00


FLIP_ORDER: list[str] = [
    "hvsc",
    "asma",
    "modarchive",
    "ay",
    "ym",
    "tiny",
    "pouet",
    "kgen",
    "party",
    "priv",
    "legacy",
]

COLLECTIONS: dict[str, Collection] = {
    "hvsc": Collection(
        id="hvsc",
        name="C64 SID (HVSC)",
        extensions=["sid"],
        archive_path="hvsc/C64Music",
        cache_file="hvsc_cache_local.json",
        volume=120,
        flip_tag="🟣HVSC",
        icon="🟣",
        footer="C64 SID Radio",
        color=0x9B59B6,
    ),
    "asma": Collection(
        id="asma",
        name="Atari SAP (ASMA)",
        extensions=["sap"],
        archive_path="asma",
        cache_file="asma_cache_local.json",
        volume=100,
        flip_tag="🟢ASMA",
        icon="🟢",
        footer="ASMA Radio",
        color=0x2ECC71,
    ),
    "modarchive": Collection(
        id="modarchive",
        name="Tracker Modules (ModArchive)",
        extensions=["mod", "xm", "s3m", "it"],
        archive_path="modarchive",
        cache_file="modarchive_cache_local.json",
        volume=100,
        flip_tag="🟠Mod",
        icon="🟠",
        footer="ModArchive Radio",
        color=0xE67E22,
    ),
    "ay": Collection(
        id="ay",
        name="ZX Spectrum AY",
        extensions=["ay"],
        archive_path="ay",
        cache_file="ay_cache_local.json",
        volume=100,
        flip_tag="🔵AY",
        icon="🔵",
        footer="ZX Spectrum Radio",
        color=0x3498DB,
    ),
    "ym": Collection(
        id="ym",
        name="Atari ST YM",
        # Natywnie przez ym.so — input plugin audacious oparty o ST-Sound
        # (projekt ~/ym-plugin). GME nigdy nie miał YM2149; plugin ładuje
        # YM5/YM6 oraz warianty LHa wprost z bufora. Kolekcja trzyma
        # oryginalne .ym w archiwum/ym/.
        extensions=["ym"],
        archive_path="ym",
        cache_file="ym_cache_local.json",
        volume=100,
        flip_tag="🎹YM",
        icon="🎹",
        footer="Atari ST YM Radio",
        color=0xF1C40F,
    ),
    "tiny": Collection(
        id="tiny",
        name="Tiny Music (Demoscene)",
        extensions=["mod", "xm", "it", "s3m", "med", "dmf"],
        archive_path="tiny",
        cache_file="tiny_cache_local.json",
        volume=100,
        flip_tag="🎵Tiny",
        icon="🎵",
        footer="Tiny Music Radio",
        color=0x1ABC9C,
    ),
    "kgen": Collection(
        id="kgen",
        name="Keygen Music",
        extensions=["mod", "xm", "it", "s3m"],
        archive_path="kgen",
        cache_file="kgen_cache_local.json",
        volume=100,
        flip_tag="🔊KGen",
        icon="🔊",
        footer="Keygen Music Radio",
        color=0xE74C3C,
    ),
    "pouet": Collection(
        id="pouet",
        name="Scena (Pouet/Demozoo)",
        extensions=["mod", "xm", "it", "s3m", "med", "dmf"],
        archive_path="pouet",
        cache_file="pouet_cache_local.json",
        volume=100,
        flip_tag="🎛️POUET",
        icon="🎛️",
        footer="Demoscene Modules Radio",
        color=0xF39C12,
    ),
    "party": Collection(
        id="party",
        name="Party Music (Compos)",
        extensions=[
            "sid",
            "sap",
            "ay",
            "ym",
            "mod",
            "xm",
            "it",
            "s3m",
            "med",
            "dmf",
            "nsf",
            "vgm",
            "vgz",
            "snd",
            "sndh",
        ],
        archive_path="party",
        cache_file="party_cache_local.json",
        volume=100,
        flip_tag="🎪PARTY",
        icon="🎪",
        footer="Party Music Radio",
        color=0xE91E63,
    ),
    "legacy": Collection(
        id="legacy",
        name="Party Legacy (Compo History)",
        extensions=[
            "sid",
            "sap",
            "ay",
            "ym",
            "mod",
            "xm",
            "it",
            "s3m",
            "med",
            "dmf",
            "nsf",
            "vgm",
            "vgz",
            "snd",
            "sndh",
        ],
        archive_path="legacy",
        cache_file="legacy_cache_local.json",
        volume=100,
        flip_tag="🏛️LEGACY",
        icon="🏛️",
        footer="Party Legacy Radio",
        color=0x8E44AD,
    ),
    "priv": Collection(
        id="priv",
        name="Priv (local)",
        extensions=[
            "sap",
            "sid",
            "ay",
            "ym",
            "mod",
            "xm",
            "it",
            "s3m",
            "med",
            "dmf",
            "nsf",
            "vgm",
            "vgz",
            "snd",
            "sndh",
        ],
        archive_path="priv",
        cache_file="priv_cache_local.json",
        volume=100,
        flip_tag="🔒PRIV",
        icon="🔒",
        footer="Priv Radio",
        color=0x16A085,
    ),
}


@dataclass(slots=True)
class PlaybackState:
    guild_id: int = 0
    collection_mode: str = "asma"
    tracks: list[str] = field(default_factory=list)
    queue: list[str] = field(default_factory=list)
    queue_collection_ids: list[str] = field(default_factory=list)
    position: int = 0
    current_track: str = ""
    current_collection_id: str = ""
    is_playing: bool = False
    is_looping: bool = False
    voice_channel_id: int | None = None
    history: list[str] = field(default_factory=list)
    played_count: int = 0
    skipped_tracks: int = 0
    queue_owner_user_id: int = 0
    search_results: list[str] = field(default_factory=list)
    search_collection_id: str = ""
