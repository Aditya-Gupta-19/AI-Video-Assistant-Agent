"""Verify Clerk session tokens using instance JWKS and an explicit origin allowlist."""

from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated
from urllib.parse import urlsplit

import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt.exceptions import PyJWKClientConnectionError, PyJWTError

from app.config import settings

bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class Session:
    subject: str
    expires_at: int


@lru_cache(maxsize=4)
def signing_keys(issuer: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(f"{issuer}/.well-known/jwks.json", lifespan=300, timeout=4)


def verified_session(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> Session:
    if credentials is None or len(credentials.credentials) > 8192:
        raise HTTPException(401, "Sign in to continue.", headers={"WWW-Authenticate": "Bearer"})
    issuer = settings.clerk_issuer.rstrip("/")
    config = urlsplit(issuer)
    if (
        config.scheme != "https" or not config.hostname or config.path
        or config.username or config.password or config.query or config.fragment
        or not settings.clerk_authorized_parties
    ):
        raise HTTPException(503, "Session verification is unavailable.")
    try:
        token = credentials.credentials
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
            raise jwt.InvalidTokenError("Unsupported key or algorithm")
        key = signing_keys(issuer).get_signing_key_from_jwt(token).key
        audience = settings.clerk_audience or None
        claims = jwt.decode(
            token, key, algorithms=["RS256"], issuer=issuer, audience=audience,
            options={
                "require": ["iss", "sub", "sid", "exp", "iat", "nbf", "azp"],
                "verify_aud": audience is not None,
            },
        )
        if (
            claims["azp"] not in settings.clerk_authorized_parties
            or claims.get("sts", "active") != "active"
            or not isinstance(claims["sid"], str) or not claims["sid"].strip()
            or not claims["sub"].strip()
        ):
            raise jwt.InvalidTokenError("Session is out of scope")
        return Session(claims["sub"], int(claims["exp"]))
    except PyJWKClientConnectionError:
        raise HTTPException(503, "Session verification is temporarily unavailable.") from None
    except PyJWTError:
        raise HTTPException(
            401, "Sign in again to continue.", headers={"WWW-Authenticate": "Bearer"}
        ) from None


def owner(session: Annotated[Session, Depends(verified_session)]) -> str:
    return session.subject
