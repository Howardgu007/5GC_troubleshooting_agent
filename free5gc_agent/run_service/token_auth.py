"""Verify access tokens issued for the protected Run API."""

import os
from pathlib import Path

import jwt
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from pydantic import ValidationError

from .models import Identity


class InvalidAccessTokenError(Exception):
    pass


class TokenVerifier:
    def __init__(self, issuer: str, audience: str, key_id: str, public_key_pem: bytes):
        if not all(value and value == value.strip() for value in (issuer, audience, key_id)):
            raise ValueError("Configure nonempty issuer, audience and key ID for the Run API.")
        public_key = load_pem_public_key(public_key_pem)
        if not isinstance(public_key, RSAPublicKey) or public_key.key_size < 2048:
            raise ValueError("Configure an RSA public key of at least 2048 bits for the Run API.")
        self.issuer = issuer
        self.audience = audience
        self.key_id = key_id
        self.public_key = public_key

    @classmethod
    def from_environment(cls) -> "TokenVerifier":
        names = ("AGENT_RUN_TOKEN_ISSUER", "AGENT_RUN_TOKEN_AUDIENCE", "AGENT_RUN_TOKEN_KEY_ID",
                 "AGENT_RUN_TOKEN_PUBLIC_KEY")
        absent = [name for name in names if not os.environ.get(name)]
        if absent:
            raise ValueError("Configure protected Run API settings: " + ", ".join(absent))
        issuer, audience, key_id, pem_path = (os.environ[name] for name in names)
        return cls(issuer, audience, key_id, Path(pem_path).read_bytes())

    def verify(self, token: str) -> Identity:
        try:
            header = jwt.get_unverified_header(token)
            if header.get("typ") != "at+jwt" or header.get("kid") != self.key_id:
                raise InvalidAccessTokenError
            claims = jwt.decode(
                token, self.public_key, algorithms=["RS256"], issuer=self.issuer, audience=self.audience,
                options={"require": ["iss", "aud", "exp", "sub", "tenant_id"]},
            )
            for field in ("exp", "nbf", "iat"):
                if field in claims and type(claims[field]) is not int:
                    raise InvalidAccessTokenError
            tenant, actor = claims["tenant_id"], claims["sub"]
            identity = Identity(tenant_id=tenant, actor_id=actor)
            if (identity.tenant_id, identity.actor_id) != (tenant, actor):
                raise InvalidAccessTokenError
            if any(ord(char) < 32 or ord(char) == 127 for char in tenant + actor):
                raise InvalidAccessTokenError
            return identity
        except (jwt.InvalidTokenError, ValidationError, TypeError, ValueError, OverflowError):
            raise InvalidAccessTokenError from None
