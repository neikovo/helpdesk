"""Agent texts in Bulgarian (source) and English. Language: agent.toml `language`, else the Windows UI language."""
from __future__ import annotations

import ctypes
import locale
import sys

EN = {
    "ИТ Helpdesk": "IT Helpdesk",
    "Подай ИТ заявка": "Report an IT issue",
    "Подай заявка към ИТ": "Report an issue to IT",
    "Кратко описание *": "Short description *",
    "Подробности": "Details",
    "Категория": "Category",
    "Спешност": "Urgency",
    "Телефон за връзка": "Contact phone",
    "Имейл": "E-mail",
    "Приложи снимка на екрана": "Attach a screenshot",
    "Към заявката автоматично се добавят името на компютъра, IP, ОС и хардуер.":
        "The computer name, IP, OS and hardware are added to the request automatically.",
    "Изпрати": "Send",
    "Отказ": "Cancel",
    "Моля, опишете накратко проблема.": "Please describe the problem briefly.",
    "Заявката е приета под номер {n}.": "Your request was registered as {n}.",
    "ИТ отделът ще се свърже с вас.": "The IT department will contact you.",
    "Неуспешно изпращане:": "Sending failed:",
    "Опитайте отново или се обадете на ИТ.": "Please try again or call IT.",
    "Няма връзка със сървъра:": "Cannot reach the server:",
    "Моите ИТ заявки": "My IT requests",
    "Моите заявки": "My requests",
    "Номер": "Number",
    "Тема": "Subject",
    "Статус": "Status",
    "Обновена": "Updated",
    "Отвори в браузъра": "Open in browser",
    "Нямате заявки, подадени от този компютър.\nВсички заявки се виждат в портала.":
        "You have no requests sent from this computer.\nAll your requests are in the portal.",
    "Отвори портала": "Open the portal",
    "Изход": "Exit",
    "Друго": "Other",
    "Нормален": "Normal",
}

_lang = "bg"


def windows_ui_lang() -> str:
    if sys.platform == "win32":
        try:
            lcid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            return "bg" if (lcid & 0x3FF) == 0x02 else "en"  # 0x02 = LANG_BULGARIAN
        except Exception:  # noqa: BLE001
            pass
    loc = (locale.getlocale()[0] or "").lower()
    return "bg" if loc.startswith(("bg", "bulgarian")) else "en"


def set_lang(lang: str | None) -> str:
    global _lang
    lang = (lang or "").lower()[:2]
    _lang = lang if lang in ("bg", "en") else windows_ui_lang()
    return _lang


def get_lang() -> str:
    return _lang


def _(text: str) -> str:
    return EN.get(text, text) if _lang == "en" else text
