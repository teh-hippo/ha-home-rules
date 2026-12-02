"""Manifest, translation parity, and enum option consistency tests."""

from __future__ import annotations

import json
from pathlib import Path

from custom_components.home_rules.entities import SELECTS, SENSORS

_COMP = Path(__file__).resolve().parents[1] / "custom_components" / "home_rules"


def test_manifest_classification_and_dependencies() -> None:
    manifest = json.loads((_COMP / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["integration_type"] == "service"
    assert manifest["iot_class"] == "calculated"
    assert "mobile_app" in manifest.get("after_dependencies", [])


def test_translations_match_strings_and_enum_options() -> None:
    strings = json.loads((_COMP / "strings.json").read_text(encoding="utf-8"))
    en = json.loads((_COMP / "translations" / "en.json").read_text(encoding="utf-8"))
    assert strings == en
    for desc in SENSORS:
        if desc.options is not None:
            translated = strings["entity"]["sensor"][desc.translation_key]["state"]
            assert set(desc.options) == set(translated)
    for select_desc in SELECTS:
        translated = strings["entity"]["select"][select_desc.translation_key]["state"]
        assert set(select_desc.options or []) == set(translated)
