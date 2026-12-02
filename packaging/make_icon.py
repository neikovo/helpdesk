"""Writes packaging/helpdesk.ico (same blue "!" as the tray icon)."""
from pathlib import Path

from helpdesk_agent.agent import make_icon_image

out = Path(__file__).with_name("helpdesk.ico")
make_icon_image().resize((256, 256)).save(out, sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (256, 256)])
print(out)
