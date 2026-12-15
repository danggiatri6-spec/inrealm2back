"""Configuration for the SL Rental System backend."""
from __future__ import annotations

import os

DATABASE_URL: str = os.getenv("RENTAL_DATABASE_URL", "sqlite:///./rentalbox.db")
ADMIN_API_KEY: str = os.getenv("RENTAL_ADMIN_API_KEY", "dev-rental-admin-key")
SL_SHARED_SECRET: str = os.getenv("RENTAL_SL_SHARED_SECRET", "dev-sl-shared-secret")
SL_MAX_SKEW_SECONDS: int = int(os.getenv("RENTAL_SL_MAX_SKEW_SECONDS", "300"))
CORS_ORIGINS: list[str] = [
    o.strip() for o in os.getenv("RENTAL_CORS_ORIGINS", "*").split(",") if o.strip()
]

# Group Bot defaults (can be overridden dynamically in DB via /api/v1/group-bot/config)
GROUP_BOT_PROVIDER: str = os.getenv("RENTAL_GROUP_BOT_PROVIDER", "mock")
GROUP_BOT_ENDPOINT: str = os.getenv("RENTAL_GROUP_BOT_ENDPOINT", "")
GROUP_BOT_NAME: str = os.getenv("RENTAL_GROUP_BOT_NAME", "")
GROUP_BOT_API_KEY: str = os.getenv("RENTAL_GROUP_BOT_API_KEY", "")
GROUP_BOT_SECRET: str = os.getenv("RENTAL_GROUP_BOT_SECRET", "")
DEFAULT_GROUP_UUID: str = os.getenv("RENTAL_DEFAULT_GROUP_UUID", "")
DEFAULT_ROLE_UUID: str = os.getenv("RENTAL_DEFAULT_ROLE_UUID", "")

DEFAULT_NO_REZ_ROLE_UUID: str = os.getenv("RENTAL_DEFAULT_NO_REZ_ROLE_UUID", "")
