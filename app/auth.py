"""API key -> tenant. The authenticated key is the only source of tenant identity."""

import hashlib
from collections.abc import Iterator

from fastapi import Depends
from fastapi.security import APIKeyHeader
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import SessionLocal, Tenant
from app.errors import AppError

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def hash_api_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def get_db() -> Iterator[Session]:
    with SessionLocal() as db:
        yield db


def get_tenant(
    api_key: str | None = Depends(api_key_header), db: Session = Depends(get_db)
) -> Tenant:
    if not api_key:
        raise AppError(401, "missing_api_key", "X-API-Key header is required.")
    tenant = db.scalar(select(Tenant).where(Tenant.api_key_hash == hash_api_key(api_key)))
    if tenant is None:
        raise AppError(401, "invalid_api_key", "Invalid API key.")
    return tenant


def seed_tenants(db: Session, spec: str) -> list[str]:
    """Upsert tenants from "name:key,name:key". Only the key hash is stored."""
    names = []
    for item in filter(None, (p.strip() for p in spec.split(","))):
        name, sep, key = item.partition(":")
        if not sep or not name or len(key) < 16:
            raise ValueError("DEMO_TENANTS entries must be name:key with keys >= 16 chars")
        tenant = db.scalar(select(Tenant).where(Tenant.name == name))
        if tenant is None:
            db.add(Tenant(name=name, api_key_hash=hash_api_key(key)))
        else:
            tenant.api_key_hash = hash_api_key(key)
        names.append(name)
    db.commit()
    return names
