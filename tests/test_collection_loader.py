"""Tests for collections module."""

from __future__ import annotations

import json

import pytest

from src.collection_loader import (
    extract_metadata,
    flip_collection,
    get_collection,
    load_raw_paths,
    parse_sap_header,
    resolve_collection_for_filepath,
    resolve_collection_for_saved_track,
)
from src.models import COLLECTIONS, FLIP_ORDER


class TestCollectionRegistry:
    def test_all_collections_registered(self):
        assert len(COLLECTIONS) == 11
        for col_id in FLIP_ORDER:
            assert col_id in COLLECTIONS

    def test_collection_fields(self):
        for col_id, col in COLLECTIONS.items():
            assert col.id == col_id
            assert col.name
            assert col.extensions
            assert col.cache_file
            assert col.flip_tag

    def test_get_collection(self):
        hvsc = get_collection("hvsc")
        assert hvsc is not None
        assert hvsc.name == "C64 SID (HVSC)"
        assert hvsc.volume == 120

    def test_get_nonexistent_collection(self):
        assert get_collection("nonexistent") is None

    @pytest.mark.parametrize("filepath", ["path/to/SONG.YM", "path/to/song.ym"])
    def test_resolves_ym_case_insensitively(self, filepath):
        assert resolve_collection_for_filepath(filepath) == "ym"

    @pytest.mark.parametrize(
        "filepath",
        [
            "party/c64/Song.sid",
            "party/pc/song.xm",
            "archiwum/party/c64/Song.sid",
            "party/amiga/song.mod",
        ],
    )
    def test_resolves_party_paths(self, filepath):
        assert resolve_collection_for_filepath(filepath) == "party"


class TestFlipCollection:
    def test_flip_cycle(self):
        current = "asma"
        for _ in range(len(FLIP_ORDER)):
            current = flip_collection(current)
        assert current == "asma"

    def test_flip_from_unknown(self):
        assert flip_collection("unknown") == FLIP_ORDER[0]

    def test_flip_order(self):
        assert flip_collection("hvsc") == "asma"
        assert flip_collection("asma") == "modarchive"
        assert flip_collection("kgen") == "party"
        assert flip_collection("party") == "priv"
        assert flip_collection("priv") == "legacy"
        assert flip_collection("legacy") == "hvsc"


class TestLoadRawPaths:
    def test_load_raw_paths(self, tmp_path):
        cache = {"tracks": [{"path": "a.mod"}, {"path": "b.xm"}]}
        cache_file = tmp_path / "test_cache.json"
        cache_file.write_text(json.dumps(cache))

        col = COLLECTIONS["tiny"]
        original_cache = col.cache_file
        col.cache_file = str(cache_file)
        try:
            paths = load_raw_paths("tiny", str(tmp_path))
            assert paths == ["a.mod", "b.xm"]
        finally:
            col.cache_file = original_cache


class TestMetadataExtraction:
    def test_parse_sap_header(self, tmp_path):
        sap_content = b"SAP\n;AUTHOR Test Author\n;NAME Test Song\n;COPYRIGHT 2024\n"
        sap_file = tmp_path / "test.sap"
        sap_file.write_bytes(sap_content)
        meta = parse_sap_header(str(sap_file))
        assert meta.get("AUTHOR") == "Test Author"
        assert meta.get("NAME") == "Test Song"

    def test_parse_sap_nonexistent(self):
        meta = parse_sap_header("/nonexistent/file.sap")
        assert meta == {}

    def test_extract_metadata_sap(self, tmp_path):
        sap_content = b"SAP\n;AUTHOR Composer\n;NAME Track Name\n"
        sap_file = tmp_path / "track.sap"
        sap_file.write_bytes(sap_content)
        meta = extract_metadata(str(sap_file), "asma")
        assert meta.get("AUTHOR") == "Composer"

    def test_extract_metadata_unknown_format(self):
        meta = extract_metadata("/some/file.txt", "asma")
        assert meta == {}

    def test_extract_metadata_tracker_titles(self, tmp_path):
        fixtures = {
            "track.mod": b"MOD title".ljust(20, b"\0"),
            "track.xm": b"Extended Module: " + b"XM title".ljust(20, b"\0"),
            "track.s3m": b"S3M title".ljust(28, b"\0"),
            "track.it": b"IMPM" + b"IT title".ljust(26, b"\0"),
        }
        for filename, content in fixtures.items():
            (tmp_path / filename).write_bytes(content)

        assert extract_metadata(str(tmp_path / "track.mod"), "tiny")["NAME"] == "MOD title"
        assert extract_metadata(str(tmp_path / "track.xm"), "tiny")["NAME"] == "XM title"
        assert extract_metadata(str(tmp_path / "track.s3m"), "tiny")["NAME"] == "S3M title"
        assert extract_metadata(str(tmp_path / "track.it"), "tiny")["NAME"] == "IT title"


class TestCollectionResolution:
    def test_saved_track_prefers_unambiguous_filepath(self):
        assert resolve_collection_for_saved_track("music/song.sid", "asma", "hvsc") == "hvsc"

    def test_saved_track_prefers_saved_collection_for_ambiguous_module(self):
        assert resolve_collection_for_saved_track("music/song.mod", "tiny", "hvsc") == "tiny"

    def test_saved_track_falls_back_when_collection_is_unknown(self):
        assert resolve_collection_for_saved_track("music/song.xyz", "", "asma") == "asma"
