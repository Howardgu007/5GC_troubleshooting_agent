"""Retrieve and validate public signing keys from the configured issuer endpoint."""

import asyncio
import json
import logging
import ssl
from contextlib import asynccontextmanager, suppress
from time import monotonic
from urllib.parse import urlsplit

import httpx2
import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey


FETCH_TIMEOUT = 2
REFRESH_INTERVAL = 60
MAX_KEY_AGE = 300
MIN_FETCH_INTERVAL = 10
MAX_RESPONSE_BYTES = 65536
MAX_KEYS = 32
logger = logging.getLogger("uvicorn.error.run_access")


class KeyServiceUnavailableError(Exception):
    pass


class JwksKeys:
    def __init__(self, url: str, ca_file: str | None = None):
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or "#" in url
                or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url)
                or parsed.port == 0):
            raise ValueError("Configure an HTTPS JWKS URL with a host and without credentials or a fragment.")
        self.url = url
        self.tls = ssl.create_default_context(cafile=ca_file)
        self._keys: dict[str, RSAPublicKey] = {}
        self._loaded_at = float("-inf")
        self._last_attempt = float("-inf")
        self._in_flight: asyncio.Task[None] | None = None

    async def get(self, key_id: str) -> RSAPublicKey | None:
        if monotonic() - self._loaded_at < MAX_KEY_AGE and key_id in self._keys:
            return self._keys[key_id]
        await self._refresh()
        age = monotonic() - self._loaded_at
        if age < MAX_KEY_AGE and key_id in self._keys:
            return self._keys[key_id]
        if age < REFRESH_INTERVAL:
            return None
        raise KeyServiceUnavailableError

    @asynccontextmanager
    async def periodic_refresh(self):
        task = asyncio.create_task(self._refresh_periodically())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            if self._in_flight is not None and not self._in_flight.done():
                self._in_flight.cancel()
                with suppress(asyncio.CancelledError):
                    await self._in_flight

    async def _refresh_periodically(self) -> None:
        while True:
            await self._refresh()
            await asyncio.sleep(REFRESH_INTERVAL)

    async def _refresh(self) -> None:
        if self._in_flight is not None and not self._in_flight.done():
            await asyncio.shield(self._in_flight)
        elif monotonic() - self._last_attempt >= MIN_FETCH_INTERVAL:
            self._last_attempt = monotonic()
            self._in_flight = asyncio.create_task(self._update())
            await asyncio.shield(self._in_flight)

    async def _update(self) -> None:
        try:
            keys = await self._fetch()
        except (TimeoutError, httpx2.TimeoutException):
            reason = "timeout"
        except httpx2.HTTPStatusError:
            reason = "http_status"
        except (httpx2.RequestError, OSError):
            reason = "transport"
        except (jwt.PyJWTError, ValueError, TypeError, RecursionError):
            reason = "invalid_key_set"
        else:
            self._keys = keys
            self._loaded_at = monotonic()
            logger.info("jwks_refresh=success key_count=%d", len(keys))
            return
        age = int(monotonic() - self._loaded_at) if self._loaded_at != float("-inf") else "none"
        logger.warning("jwks_refresh=failed reason=%s cache_age_s=%s", reason, age)

    async def _fetch(self) -> dict[str, RSAPublicKey]:
        async with asyncio.timeout(FETCH_TIMEOUT), httpx2.AsyncClient(
            verify=self.tls, timeout=FETCH_TIMEOUT, trust_env=False, follow_redirects=False,
        ) as client:
            async with client.stream(
                "GET", self.url, headers={"Accept": "application/json", "Accept-Encoding": "identity"},
            ) as response:
                response.raise_for_status()
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ValueError("Invalid JWKS content encoding.")
                body = bytearray()
                async for chunk in response.aiter_raw(chunk_size=8192):
                    if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise ValueError("JWKS response is too large.")
                    body.extend(chunk)
        document = json.loads(body)
        keys = document.get("keys") if isinstance(document, dict) else None
        if not isinstance(keys, list) or len(keys) > MAX_KEYS:
            raise ValueError("Invalid JWKS key set.")
        result = {}
        seen = set()
        for item in keys:
            if not isinstance(item, dict):
                raise ValueError("Invalid JWKS key entry.")
            kid = item.get("kid")
            if kid is not None:
                if not valid_key_id(kid) or kid in seen:
                    raise ValueError("Invalid or duplicate JWKS key ID.")
                seen.add(kid)
            if (
                kid is None or item.get("kty") != "RSA" or item.get("use", "sig") != "sig"
                or item.get("alg", "RS256") != "RS256" or item.get("key_ops", ["verify"]) != ["verify"]
            ):
                continue
            # Published signing keys must contain only public RSA material.
            if any(field in item for field in ("d", "p", "q", "dp", "dq", "qi", "oth")):
                raise ValueError("Invalid public RSA key.")
            for field, limit in (("n", 1400), ("e", 12)):
                value = item.get(field)
                if not isinstance(value, str) or not 0 < len(value) <= limit:
                    raise ValueError("Invalid public RSA key.")
            key = jwt.PyJWK.from_dict(item, algorithm="RS256").key
            if not isinstance(key, RSAPublicKey) or key.key_size < 2048:
                raise ValueError("Invalid public RSA signing key.")
            result[kid] = key
        return result


def valid_key_id(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 128 and not any(
        char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value
    )
