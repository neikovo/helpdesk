"""Collect every translatable Bulgarian string in the server (templates + Python)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "helpdesk"
# _("...") / _('...') / N_("...") - the source texts contain no quotes or escapes.
# Also flash(request, "...") / flash_t(request, "...") / T(request)("..."), which translate their argument.
PAT = re.compile(r"""(?:\bN?_\(|\bflash(?:_t)?\(request,|\bT\(request\)\()\s*(?:"([^"]*)"|'([^']*)')""")


def keys() -> set[str]:
    out = set()
    files = list(ROOT.glob("*.py")) + list((ROOT / "templates").glob("*.html"))
    for f in files:
        if f.name == "i18n_en.py":
            continue
        for m in PAT.finditer(f.read_text(encoding="utf-8")):
            k = m.group(1) if m.group(1) is not None else m.group(2)
            if re.search("[А-Яа-я]", k):
                out.add(k)
    return out


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    for k in sorted(keys()):
        print(repr(k))
