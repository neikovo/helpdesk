"""Satisfaction survey (task 14): signed one-click links in the "resolved" mail and on the ticket page."""
from __future__ import annotations

from itsdangerous import BadSignature, URLSafeSerializer

SALT = "helpdesk-rating"


def make_token(cfg, ticket_id: int) -> str:
    return URLSafeSerializer(cfg.secret_key, salt=SALT).dumps(int(ticket_id))


def read_token(cfg, token: str) -> int | None:
    try:
        value = URLSafeSerializer(cfg.secret_key, salt=SALT).loads(token)
        return int(value)
    except (BadSignature, ValueError, TypeError):
        return None


def rate_url(cfg, ticket_id: int, score: int | None = None) -> str:
    base = cfg["server"]["base_url"].rstrip("/")
    url = f"{base}/rate/{make_token(cfg, ticket_id)}"
    return f"{url}?score={score}" if score else url
