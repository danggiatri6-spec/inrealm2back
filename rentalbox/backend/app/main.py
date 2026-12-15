"""FastAPI entry point for the SL Rental System."""
from __future__ import annotations

from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .config import CORS_ORIGINS
from .database import init_db
from .routers import group_bot, leases, sl_inworld, units


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="InRealm SL Rental System API",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(units.router)
app.include_router(leases.router)
app.include_router(sl_inworld.router)
app.include_router(group_bot.router)


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "inrealm-rentalbox"}
