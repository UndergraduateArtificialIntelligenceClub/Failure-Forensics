import re
from functools import lru_cache
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import PyJWK, PyJWKClient
from jwt.exceptions import (
    InvalidTokenError,
    PyJWKClientConnectionError,
    PyJWKClientError,
    PyJWTError,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.database import DatabaseSession
from app.models import ApiKey

API_KEY_HASHER = PasswordHasher()
API_KEY_PATTERN = re.compile(
    r"ff_([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
    r"\.([A-Za-z0-9_-]{43})"
)
ingestion_bearer = HTTPBearer(auto_error=False, scheme_name="IngestionApiKey")
management_bearer = HTTPBearer(
    auto_error=False, scheme_name="ManagementAccessToken", bearerFormat="JWT"
)


# Tolerated clock difference between Auth0 and this API for exp, nbf and iat.
MANAGEMENT_CLOCK_SKEW_SECONDS = 30
# Seconds a fetched JWK set is reused, and the minimum gap between refreshes
# forced by an unknown key ID (PyJWT >= 2.14 enforces the cooldown).
MANAGEMENT_JWKS_LIFESPAN_SECONDS = 300
MANAGEMENT_JWKS_REFRESH_COOLDOWN_SECONDS = 30


@lru_cache(maxsize=1)
def management_jwks(issuer: str) -> PyJWKClient:
    return PyJWKClient(
        f"{issuer}.well-known/jwks.json",
        timeout=5,
        lifespan=MANAGEMENT_JWKS_LIFESPAN_SECONDS,
        cooldown_duration=MANAGEMENT_JWKS_REFRESH_COOLDOWN_SECONDS,
    )


def management_auth_unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Management authentication is unavailable",
    )


def invalid_management_token() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid management access token",
        headers={"WWW-Authenticate": "Bearer"},
    )


def management_signing_key(issuer: str, kid: str) -> PyJWK:
    """Return the issuer's signing key for ``kid``.

    Raises 401 when the provider's key set is usable but has no key with this ID,
    and 503 when the key set cannot be fetched or contains no usable signing keys.
    """
    client = management_jwks(issuer)
    try:
        return client.get_signing_key(kid)
    except PyJWKClientConnectionError:
        raise management_auth_unavailable() from None
    except PyJWKClientError:
        # Either the key ID is unknown, or the key set has no signing keys.
        pass
    except (PyJWTError, ValueError):
        # Malformed JWK set (PyJWKSetError, PyJWKError) or a non-JSON response.
        raise management_auth_unavailable() from None

    try:
        client.get_signing_keys()
    except (PyJWTError, ValueError):
        raise management_auth_unavailable() from None
    raise invalid_management_token()


def require_management_user(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Depends(management_bearer)
    ],
) -> str:
    """Authenticate an API access token and return the Auth0 user ID."""
    settings = Settings()
    issuer = settings.auth0_issuer.strip()
    audience = settings.auth0_audience.strip()
    try:
        issuer_url = urlsplit(issuer)
        if (
            issuer_url.scheme != "https"
            or not issuer_url.hostname
            or issuer != f"https://{issuer_url.hostname}/"
            or not audience
        ):
            raise management_auth_unavailable()
    except ValueError:
        raise management_auth_unavailable() from None

    try:
        if credentials is None:
            raise InvalidTokenError
        token = credentials.credentials
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if header.get("alg") != "RS256" or not isinstance(kid, str):
            raise InvalidTokenError
        # Raises its own 401 or 503, which the handlers below do not catch.
        key = management_signing_key(issuer, kid)
        claims = jwt.decode(
            token,
            key.key,
            algorithms=["RS256"],
            issuer=issuer,
            audience=audience,
            leeway=MANAGEMENT_CLOCK_SKEW_SECONDS,
            options={"require": ["iss", "aud", "exp", "sub"]},
        )
        subject = claims["sub"]
        if (
            not isinstance(subject, str)
            or not subject.strip()
            or subject.endswith("@clients")
            or claims.get("gty") == "client-credentials"
            or claims.get("sub_profile", "user") != "user"
        ):
            raise InvalidTokenError
        return subject
    except (PyJWTError, TypeError, ValueError, OverflowError):
        raise invalid_management_token() from None


ManagementUser = Annotated[str, Depends(require_management_user)]


def validate_ingestion_key(session: Session, token: str) -> UUID | None:
    """Resolve a live API key to its project from the database on every call."""
    match = API_KEY_PATTERN.fullmatch(token)
    if match is None:
        return None

    key_id, secret = match.groups()
    key = session.execute(
        select(ApiKey.project_id, ApiKey.key_hash).where(
            ApiKey.id == UUID(key_id), ApiKey.revoked_at.is_(None)
        )
    ).one_or_none()
    if key is None:
        return None

    try:
        API_KEY_HASHER.verify(key.key_hash, secret)
    except (InvalidHashError, VerificationError):
        return None
    return key.project_id


def require_ingestion_project(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Depends(ingestion_bearer)
    ],
    session: DatabaseSession,
) -> UUID:
    """Return the authenticated project UUID that owns every row a batch writes.

    See "API keys > Ingestion (KAN-39)" in docs/design/data-model.md.
    """
    if credentials is not None:
        project_id = validate_ingestion_key(session, credentials.credentials)
        if project_id is not None:
            return project_id
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid API key",
        headers={"WWW-Authenticate": "Bearer"},
    )
