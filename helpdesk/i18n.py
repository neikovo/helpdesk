"""Two-language UI (Bulgarian source text, English catalog).

The Bulgarian text itself is the message key: _("Заявки") -> "Tickets" in English. Text with values uses
str.format placeholders: _("Заявка {n} е регистрирана.").format(n=...). Strings that are translated later
(label tables) are marked with N_() so the catalog test can find them.
"""
from __future__ import annotations

from typing import Callable

from .i18n_en import EN

LANGS = {"bg": "Български", "en": "English"}
DEFAULT_LANG = "bg"


def N_(text: str) -> str:
    """Mark a string for translation without translating it now."""
    return text


def norm_lang(lang: str | None, default: str = DEFAULT_LANG) -> str:
    lang = (lang or "").lower()[:2]
    return lang if lang in LANGS else default


def translate(text: str, lang: str) -> str:
    if lang == "en" and text:
        return EN.get(text, text)
    return text


def gettext(lang: str) -> Callable[[str], str]:
    lang = norm_lang(lang)
    return lambda text: translate(text, lang)


def category_label(cfg, category: str, lang: str) -> str:
    """Categories are stored in Bulgarian; config may give an English list ([categories] en = [...])."""
    if lang != "en":
        return category
    en_list = cfg["categories"].get("en") or []
    bg_list = cfg.categories
    if len(en_list) == len(bg_list) and category in bg_list:
        return en_list[bg_list.index(category)]
    return EN.get(category, category)


def sla_name(cfg, priority: str, lang: str) -> str:
    sla = cfg["sla"].get(priority) or {}
    if lang == "en":
        return sla.get("name_en") or EN.get(sla.get("name", ""), sla.get("name", priority))
    return sla.get("name", priority)


def human_span(seconds: float, lang: str) -> str:
    m = int(max(0, seconds) // 60)
    en = lang == "en"
    if m < 60:
        return f"{m} min" if en else f"{m} мин"
    h = m // 60
    if h < 48:
        return f"{h} h {m % 60} min" if en else f"{h} ч {m % 60} мин"
    return f"{h // 24} d {h % 24} h" if en else f"{h // 24} дни {h % 24} ч"


def fmt_hours(h: float | None, lang: str) -> str:
    if h is None:
        return "-"
    en = lang == "en"
    if h < 1:
        return f"{round(h * 60)} min" if en else f"{round(h * 60)} мин"
    if h < 48:
        return f"{h:.1f} h" if en else f"{h:.1f} ч"
    return f"{h / 24:.1f} days" if en else f"{h / 24:.1f} дни"
