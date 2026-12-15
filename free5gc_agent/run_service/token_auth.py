"""Verify access tokens issued for the protected Run API."""

import os
from contextlib import asynccontextmanager
from pathlib import Path

import jwt
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from pydantic import ValidationError

from .jwks import JwksKeys, valid_key_id
from .models import Identity


class InvalidAccessTokenError(Exception):
    pass


class TokenVerifier:
    def __init__(self, issuer: str, audience: str, keys: dict[str, RSAPublicKey] | JwksKeys):
        for setting, value in (("AGENT_RUN_TOKEN_ISSUER", issuer), ("AGENT_RUN_TOKEN_AUDIENCE", audience)):
            if not value or value != value.strip():
                raise ValueError("Configure a nonempty " + setting + " for the Run API.")
        self.issuer = issuer
        self.audience = audience
        self.keys = keys

    @classmethod
    def from_environment(cls) -> "TokenVerifier":
        issuer = os.environ.get("AGENT_RUN_TOKEN_ISSUER", "")
        audience = os.environ.get("AGENT_RUN_TOKEN_AUDIENCE", "")
        key_id = os.environ.get("AGENT_RUN_TOKEN_KEY_ID")
        pem_path = os.environ.get("AGENT_RUN_TOKEN_PUBLIC_KEY")
        jwks_url = os.environ.get("AGENT_RUN_TOKEN_JWKS_URL")
        ca_file = os.environ.get("AGENT_RUN_TOKEN_JWKS_CA_FILE") or None
        if jwks_url:
            if key_id or pem_path:
                raise ValueError("Choose exactly one Run API public key source.")
            return cls(issuer, audience, JwksKeys(jwks_url, ca_file))
        if not key_id or key_id != key_id.strip() or not pem_path or ca_file:
            raise ValueError(
                "Configure AGENT_RUN_TOKEN_JWKS_URL or both AGENT_RUN_TOKEN_KEY_ID and AGENT_RUN_TOKEN_PUBLIC_KEY."
            )
        public_key = load_pem_public_key(Path(pem_path).read_bytes())
        if not isinstance(public_key, RSAPublicKey) or public_key.key_size < 2048:
            raise ValueError("Configure an RSA public key of at least 2048 bits for the Run API.")
        return cls(issuer, audience, {key_id: public_key})

    @asynccontextmanager
    async def lifespan(self, _app):
        if isinstance(self.keys, JwksKeys):
            async with self.keys.periodic_refresh():
                yield
        else:
            yield

    async def verify(self, token: str) -> Identity:
        try:
            header = jwt.get_unverified_header(token)
            key_id = header.get("kid")
            if header.get("typ") != "at+jwt" or header.get("alg") != "RS256" or not isinstance(key_id, str):
                raise InvalidAccessTokenError
            if isinstance(self.keys, JwksKeys):
                if not valid_key_id(key_id):
                    raise InvalidAccessTokenError
                # Reject determinably invalid claims before making any issuer request.
                self._decode(token, None)
                public_key = await self.keys.get(key_id)
            else:
                public_key = self.keys.get(key_id)
            if public_key is None:
                raise InvalidAccessTokenError
            return self._decode(token, public_key)
        except (jwt.InvalidTokenError, ValidationError, TypeError, ValueError, OverflowError):
            raise InvalidAccessTokenError from None

    def _decode(self, token: str, key: RSAPublicKey | None) -> Identity:
        claims = jwt.decode(
            token, key or "", algorithms=["RS256"], issuer=self.issuer, audience=self.audience,
            options={"require": ["iss", "aud", "exp", "sub", "tenant_id"], "verify_signature": key is not None,
                     "verify_iss": True, "verify_aud": True, "verify_exp": True, "verify_nbf": True,
                     "verify_iat": True, "verify_sub": True},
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
