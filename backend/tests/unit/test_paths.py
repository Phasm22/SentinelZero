"""Unit tests for path helpers."""
import os

import pytest

from src.config.paths import (
    get_scans_dir,
    make_named_scan_xml_path,
    make_scan_xml_path,
    resolve_scan_path,
)


def test_default_scans_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("SENTINEL_SCANS_DIR", raising=False)
    scans = get_scans_dir()
    assert scans.name == "scans"
    assert scans.exists()


def test_custom_scans_dir(tmp_path, monkeypatch):
    custom = tmp_path / "custom-scans"
    monkeypatch.setenv("SENTINEL_SCANS_DIR", str(custom))
    assert get_scans_dir() == custom
    assert custom.exists()


def test_make_scan_xml_path_relative_when_default(monkeypatch):
    monkeypatch.delenv("SENTINEL_SCANS_DIR", raising=False)
    stored, absolute = make_scan_xml_path("discovery scan", "2026-01-01_1200")
    assert stored.startswith("scans/")
    assert absolute.name == "discovery_scan_2026-01-01_1200.xml"


def test_resolve_scan_path_absolute_and_relative(tmp_path, monkeypatch):
    monkeypatch.delenv("SENTINEL_SCANS_DIR", raising=False)
    rel = resolve_scan_path("scans/foo.xml")
    assert rel is not None
    assert rel.name == "foo.xml"

    abs_file = tmp_path / "bar.xml"
    abs_file.write_text("x", encoding="utf-8")
    assert resolve_scan_path(str(abs_file)) == abs_file


def test_scan_xml_path_is_unique_per_scan(monkeypatch):
    """Two scans of one type in the same minute must not share an nmap -oX path.

    They did: the nightly Full TCP scan ran twice, both runs were handed
    scans/full_tcp_<date>_0300.xml, and the interleaved XML never parsed.
    """
    monkeypatch.delenv("SENTINEL_SCANS_DIR", raising=False)
    _, first = make_scan_xml_path("full tcp", "2026-12-31_0300", 167)
    _, second = make_scan_xml_path("full tcp", "2026-12-31_0300", 168)
    assert first != second
    assert first.name == "full_tcp_2026-12-31_0300_167.xml"
    assert second.name == "full_tcp_2026-12-31_0300_168.xml"


def test_scan_xml_filename_keeps_type_prefix_for_sync(monkeypatch):
    """sync._scan_type_from_filename matches on the type prefix, so keep it first."""
    monkeypatch.delenv("SENTINEL_SCANS_DIR", raising=False)
    _, path = make_scan_xml_path("full tcp", "2026-12-31_0300", 167)
    assert path.name.startswith("full_tcp_")

    from src.services.sync import _scan_type_from_filename

    assert _scan_type_from_filename(path.name) == _scan_type_from_filename(
        "full_tcp_2026-12-31_0300.xml"
    )


def test_scan_xml_path_without_id_is_unchanged(monkeypatch):
    """Artifacts with no scan row (pre-discovery, uploads) keep the old name."""
    monkeypatch.delenv("SENTINEL_SCANS_DIR", raising=False)
    _, path = make_scan_xml_path("discovery scan", "2026-01-01_1200")
    assert path.name == "discovery_scan_2026-01-01_1200.xml"
