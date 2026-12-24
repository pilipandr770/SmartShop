"""Пресети дизайну: текст на акценті завжди читабельний, у всіх палітр є on_accent."""
from services.theme_presets import (
    THEME_PRESETS, get_theme, readable_on, with_custom_accent, _luminance,
)


def _contrast(a, b):
    la, lb = sorted([_luminance(a), _luminance(b)], reverse=True)
    return (la + 0.05) / (lb + 0.05)


def test_every_theme_has_readable_text_on_accent():
    for key in THEME_PRESETS:
        theme = get_theme(key)
        assert _contrast(theme["on_accent"], theme["accent"]) >= 4.5, key


def test_custom_accent_gets_matching_text_color():
    base = get_theme("emerald_dark")
    dark = with_custom_accent(base, "#1e3a8a")
    light = with_custom_accent(base, "#fde68a")
    assert dark["on_accent"] == "#ffffff"
    assert light["on_accent"] == "#0b1120"
    assert readable_on("#fff") == "#0b1120"
