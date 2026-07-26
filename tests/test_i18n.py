"""Catalogue-integrity tests for the GUI string catalogue.

These do not check translation *quality* -- they check the two ways a
catalogue silently breaks a window at runtime: a key that only exists in a
non-default language (so English shows a raw ``mode.cr``-style key), and a
placeholder that differs between languages (so ``str.format`` raises
KeyError deep inside a status-label update, on that language only).
"""

from __future__ import annotations

from string import Formatter

import pytest

from throttlehold.i18n import (
    DEFAULT_LANGUAGE,
    LANGUAGE_LABELS,
    TRANSLATIONS,
    Translator,
    available_languages,
)

_NON_DEFAULT = [code for code in TRANSLATIONS if code != DEFAULT_LANGUAGE]


def _fields(template: str) -> set[str]:
    return {name for _lit, name, _spec, _conv in Formatter().parse(template) if name}


def test_zh_tw_is_present() -> None:
    assert "zh-TW" in TRANSLATIONS
    assert "zh-TW" in LANGUAGE_LABELS


@pytest.mark.parametrize("code", _NON_DEFAULT)
def test_no_key_exists_only_outside_the_default_language(code: str) -> None:
    """Fallback runs default-ward only, so a key missing from English has
    nothing to fall back to and renders as its own raw key."""
    orphans = set(TRANSLATIONS[code]) - set(TRANSLATIONS[DEFAULT_LANGUAGE])
    assert not orphans, f"{code} defines keys English does not: {sorted(orphans)}"


@pytest.mark.parametrize("code", _NON_DEFAULT)
def test_placeholders_match_the_default_language(code: str) -> None:
    for key, template in TRANSLATIONS[code].items():
        assert _fields(template) == _fields(TRANSLATIONS[DEFAULT_LANGUAGE][key]), (
            f"{code} key '{key}' has different placeholders than {DEFAULT_LANGUAGE}"
        )


@pytest.mark.parametrize("code", list(TRANSLATIONS))
def test_every_language_has_a_display_name(code: str) -> None:
    assert LANGUAGE_LABELS.get(code)


def test_available_languages_lists_the_default_first() -> None:
    codes = [code for code, _display in available_languages()]
    assert codes[0] == DEFAULT_LANGUAGE
    assert set(codes) == set(TRANSLATIONS)


def test_unknown_language_degrades_to_default() -> None:
    tr = Translator("de")
    assert tr.language == DEFAULT_LANGUAGE
    assert tr("button.start") == TRANSLATIONS[DEFAULT_LANGUAGE]["button.start"]


def test_missing_key_falls_back_then_returns_the_key() -> None:
    tr = Translator("zh-TW")
    # Present in English only (window.title is not re-stated in zh-TW).
    assert tr("window.title") == "ThrottleHold"
    # Absent everywhere: render the key rather than raise mid-build.
    assert tr("nope.not.a.key") == "nope.not.a.key"


def test_enum_value_translates_known_states_and_passes_through_unknown() -> None:
    tr = Translator("zh-TW")
    assert tr.enum_value("holding") == "固定中"
    assert tr.enum_value("some-future-stage") == "some-future-stage"
