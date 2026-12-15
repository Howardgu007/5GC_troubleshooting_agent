"""Run API acceptance with a disposable PostgreSQL database and HTTPS issuer."""

import hashlib
import ipaddress
import json
import os
import secrets
import ssl
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Barrier, Thread
from unittest.mock import patch
from uuid import uuid4

import jwt
import psycopg
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from free5gc_agent.run_service.access import change_case_grant
from free5gc_agent.run_service.api import protected_from_environment
from free5gc_agent.run_service.evidence_collection import EvidenceSources
from free5gc_agent.run_service.migrate import migrate
from free5gc_agent.run_service.models import Identity
from free5gc_agent.run_service.report_store import ReportStore
from free5gc_agent.run_service.review import review_once
from free5gc_agent.run_service.store import register_case_input
from free5gc_agent.run_service.worker import run_once
from free5gc_agent.run_service.worker_store import WorkerStore


ROOT = Path(__file__).resolve().parents[1]
CASE = json.loads((ROOT / "examples/amf-registration-case.json").read_text(encoding="utf-8"))
LOG = ROOT / "examples/amf-registration-sync-failure.log"
REQUEST = {"case_id": CASE["case_id"], "input_revision": "v1", "spec_version": "17.15.0"}
ISSUER = "https://run-issuer.example.invalid"
AUDIENCE = "stage-c-jwks-run-api"
TABLES = ("runs", "run_tasks", "idempotency_keys", "evidence_withdrawals")


class JwksEndpoint(ThreadingHTTPServer):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.server.requests.append(self.path)
            status, document, delay = self.server.response
            body = document if isinstance(document, bytes) else json.dumps(document).encode("utf-8")
            time.sleep(delay)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if status == 302:
                self.send_header("Location", "/unexpected")
            try:
                self.end_headers()
                self.wfile.write(body)
            except (ConnectionError, ssl.SSLError):
                pass  # A timeout fixture can outlive its TLS client.

        def log_message(self, _format, *_args):
            pass

    def __init__(self, directory):
        super().__init__(("127.0.0.1", 0), self.Handler)
        self.requests = []
        self.response = (200, {"keys": []}, 0)
        # A disposable self-signed certificate is the sole trust anchor for this server.
        signer = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Run JWKS test CA")])
        now = datetime.now(UTC)
        certificate = (
            x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(signer.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(True, False, False, False, False, True, True, None, None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(signer.public_key()), critical=False)
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]),
                           critical=False)
            .sign(signer, hashes.SHA256())
        )
        self.ca_file = directory / "issuer.pem"
        self.ca_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        private_key = directory / "issuer.key"
        private_key.write_bytes(signer.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        ))
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(self.ca_file, private_key)
        self.socket = tls.wrap_socket(self.socket, server_side=True)
        self.url = f"https://127.0.0.1:{self.server_port}/jwks"


class RunJwksTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cluster_dsn = os.environ.get("AGENT_RUN_TEST_DSN")
        if not cls.cluster_dsn:
            raise unittest.SkipTest("Set AGENT_RUN_TEST_DSN to an isolated PostgreSQL test database.")
        suffix = uuid4().hex
        database = "jwks_" + suffix
        roles = tuple(f"jwks_{role}_{suffix}" for role in ("api", "worker", "review"))
        password = secrets.token_hex(16)
        with psycopg.connect(cls.cluster_dsn, autocommit=True) as conn:
            for role in roles:
                conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(password),
                ))
                cls.addClassCleanup(cls.drop_object, "ROLE", role)
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
            cls.addClassCleanup(cls.drop_object, "DATABASE", database)
        cls.admin = make_conninfo(cls.cluster_dsn, dbname=database)
        cls.runtime, cls.worker, cls.reviewer = (
            make_conninfo(cls.admin, user=role, password=password) for role in roles
        )
        migrate(cls.admin, *roles)
        cls.signers = {kid: rsa.generate_private_key(public_exponent=65537, key_size=2048) for kid in ("K1", "K2")}

    @classmethod
    def drop_object(cls, kind, name):
        with psycopg.connect(cls.cluster_dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP {} {}").format(sql.SQL(kind), sql.Identifier(name)))

    def setUp(self):
        self.tenant = "jwks-" + uuid4().hex
        register_case_input(self.admin, Identity(tenant_id=self.tenant, actor_id="registrar"),
                            REQUEST["case_id"], "v1", {
                                "case": CASE,
                                "log": {"path": str(LOG), "sha256": hashlib.sha256(LOG.read_bytes()).hexdigest(),
                                        "origin": "synthetic"},
                            })
        self.grant("operator", "operator")
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.endpoint = JwksEndpoint(directory)
        worker = Thread(target=self.endpoint.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(self.endpoint.server_close)
        self.addCleanup(worker.join, 5)
        self.addCleanup(self.endpoint.shutdown)
        self.publish("K1")
        self.configuration = {
            "AGENT_RUN_DSN": self.runtime,
            "AGENT_RUN_REVIEWER_DSN": self.reviewer,
            "AGENT_RUN_TOKEN_ISSUER": ISSUER,
            "AGENT_RUN_TOKEN_AUDIENCE": AUDIENCE,
            "AGENT_RUN_TOKEN_KEY_ID": "",
            "AGENT_RUN_TOKEN_PUBLIC_KEY": "",
            "AGENT_RUN_TOKEN_JWKS_URL": self.endpoint.url,
            "AGENT_RUN_TOKEN_JWKS_CA_FILE": str(self.endpoint.ca_file),
        }

    def publish(self, *key_ids):
        self.endpoint.response = (200, {"keys": [
            {**jwt.algorithms.RSAAlgorithm.to_jwk(self.signers[kid].public_key(), as_dict=True),
             "kid": kid, "alg": "RS256", "use": "sig"}
            for kid in key_ids
        ]}, 0)

    def control_age(self):
        self.now = 100.0
        self.enterContext(patch("free5gc_agent.run_service.jwks.monotonic", lambda: self.now))

    def grant(self, actor, role, *, grant=True):
        change_case_grant(self.admin, Identity(tenant_id=self.tenant, actor_id=actor),
                          REQUEST["case_id"], role, grant=grant)

    def configured_api(self, **settings):
        with patch.dict(os.environ, self.configuration | settings):
            return protected_from_environment()

    def open_api(self, **settings):
        return self.enterContext(TestClient(self.configured_api(**settings)))

    def token(self, kid="K1", *, actor="operator", signer=None, header=None, **changes):
        claims = {"iss": ISSUER, "aud": AUDIENCE, "sub": actor, "tenant_id": self.tenant,
                  "exp": int((datetime.now(UTC) + timedelta(minutes=10)).timestamp()), **changes}
        return jwt.encode({key: value for key, value in claims.items() if value is not None},
                          self.signers[signer or kid], algorithm="RS256",
                          headers={"kid": kid, "typ": "at+jwt", **(header or {})})

    def submit(self, client, token, key="submit"):
        return client.post("/v1/runs", headers={**self.authorization(token), "Idempotency-Key": key},
                           json=REQUEST)

    @staticmethod
    def authorization(token):
        return {"Authorization": f"Bearer {token}"}

    def counts(self):
        with psycopg.connect(self.admin) as conn:
            return tuple(conn.execute(sql.SQL("SELECT COUNT(*) FROM agent_runs.{} WHERE tenant_id = %s").format(
                sql.Identifier(table),
            ), (self.tenant,)).fetchone()[0] for table in TABLES)

    def test_C_I01_issuer_contract_and_rejected_requests_leave_no_state(self):
        client = self.open_api()
        accepted = self.submit(client, self.token())
        self.assertEqual(accepted.status_code, 202, accepted.text)
        with psycopg.connect(self.admin) as conn:
            actor, = conn.execute("SELECT created_by FROM agent_runs.runs WHERE run_id = %s",
                                  (accepted.json()["run_id"],)).fetchone()
        self.assertEqual(actor, "operator")
        for invalid in (
            self.token(signer="K2"), self.token(header={"typ": "JWT"}), self.token(iss="wrong"),
            self.token(aud="wrong"), self.token(exp=1), self.token(tenant_id=None),
        ):
            response = self.submit(client, invalid, key="invalid")
            self.assertEqual(response.status_code, 401, response.text)
            self.assertEqual(response.headers["www-authenticate"], "Bearer")
        self.assertEqual(self.counts(), (1, 1, 1, 0))

    def test_C_I02_replaces_the_key_set_at_rotation_and_retirement(self):
        self.control_age()
        client = self.open_api()
        k1 = self.token()
        self.assertEqual(self.submit(client, k1).status_code, 202)
        self.publish("K1", "K2")
        self.now += 60
        k2 = self.token("K2")
        self.assertEqual(self.submit(client, k2).status_code, 200)
        self.assertEqual(self.submit(client, k1).status_code, 200)
        for keys in (("K2",), ()):
            self.publish(*keys)
            self.now += 60
            self.assertEqual(self.submit(client, self.token("unknown", signer="K2")).status_code, 401)
            self.assertEqual(self.submit(client, k1).status_code, 401)
            self.assertEqual(self.submit(client, k2).status_code, 200 if keys else 401)
        self.assertEqual(self.counts(), (1, 1, 1, 0))

    def test_C_I02_periodic_refresh_observes_removal_without_a_key_miss(self):
        with (
            patch("free5gc_agent.run_service.jwks.REFRESH_INTERVAL", 0.05),
            patch("free5gc_agent.run_service.jwks.MIN_FETCH_INTERVAL", 0.02),
            TestClient(self.configured_api()) as client,
        ):
            self.assertEqual(self.submit(client, self.token()).status_code, 202)
            self.publish("K2")
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if self.submit(client, self.token()).status_code == 401:
                    break
                time.sleep(0.02)
            else:
                self.fail("The API continued accepting a removed key after scheduled refresh.")
            self.assertEqual(self.submit(client, self.token("K2")).status_code, 200)

    def test_C_I03_outage_uses_cached_key_only_until_hard_expiry(self):
        self.control_age()
        client = self.open_api()
        token = self.token()
        accepted = self.submit(client, token)
        self.assertEqual(accepted.status_code, 202, accepted.text)
        self.endpoint.response = (503, {}, 0)
        self.now += 299
        self.assertEqual(self.submit(client, token).status_code, 200)
        self.now += 1
        response = self.submit(client, token, key="denied")
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertIn("x-request-id", response.headers)
        self.assertEqual(self.submit(client, self.token(aud="wrong")).status_code, 401)
        self.assertEqual(self.counts(), (1, 1, 1, 0))

        self.endpoint.response = (200, {"keys": []}, 2.4)
        cold = self.open_api()
        started = time.monotonic()
        response = self.submit(cold, token)
        self.assertEqual(response.status_code, 503, response.text)
        self.assertLess(time.monotonic() - started, 3)
        self.publish("K1")
        self.now += 10
        for recovery in (client, cold):
            replay = self.submit(recovery, token)
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertEqual(replay.json()["run_id"], accepted.json()["run_id"])
        self.assertEqual(self.counts(), (1, 1, 1, 0))

    def test_C_I04_jwks_fetches_are_coalesced_bounded_and_restricted(self):
        self.control_age()
        client = self.open_api()
        valid = self.token()
        self.assertEqual(self.submit(client, valid).status_code, 202)
        self.assertEqual(self.endpoint.requests, ["/jwks"])
        self.now += 10
        keys = self.endpoint.response[1]
        self.endpoint.response = (200, keys, 0.2)
        together = Barrier(6)

        def request(index):
            token = self.token(f"unknown-{index}", signer="K1",
                               header={"jku": self.endpoint.url + "-untrusted"})
            together.wait(timeout=5)
            return self.submit(client, token).status_code

        with ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(list(pool.map(request, range(6))), [401] * 6)
        self.assertEqual(self.endpoint.requests, ["/jwks", "/jwks"])
        self.assertEqual(self.submit(client, self.token("another", signer="K1")).status_code, 401)
        self.assertEqual(len(self.endpoint.requests), 2)

        self.now += 60
        unknown = self.token("new-key", signer="K1")
        for status, document in (
            (302, {}), (200, b"{not json"), (200, {"keys": keys["keys"] * 2}), (200, b" " * 65537),
        ):
            self.endpoint.response = (status, document, 0)
            before = len(self.endpoint.requests)
            self.assertEqual(self.submit(client, unknown).status_code, 503)
            self.assertEqual(self.endpoint.requests[before:], ["/jwks"])
            self.assertEqual(self.submit(client, valid).status_code, 200)
            self.now += 10
        self.publish("K1")
        untrusted = self.open_api(AGENT_RUN_TOKEN_JWKS_CA_FILE="")
        self.assertEqual(self.submit(untrusted, valid).status_code, 503)
        self.assertEqual(self.counts(), (1, 1, 1, 0))

    def test_C_I05_key_cache_does_not_cache_case_permissions(self):
        self.grant("operator", "viewer")
        self.grant("reviewer", "viewer")
        self.grant("reviewer", "reviewer")
        client = self.open_api()
        operator = self.token()
        review_headers = self.authorization(self.token(actor="reviewer"))
        accepted = self.submit(client, operator)
        self.assertEqual(accepted.status_code, 202)
        route = accepted.headers["location"]
        for _ in range(6):
            self.assertEqual(run_once(WorkerStore(self.worker, self.tenant))["outcome"], "completed")
        self.assertEqual(review_once(ReportStore(self.worker), self.tenant, EvidenceSources())["report_version"], 1)
        history = route + "/reports/1"
        operator_headers = self.authorization(operator)
        report = client.get(history, headers=operator_headers)
        self.assertEqual(report.status_code, 200)
        evidence, = report.json()["claims"]
        withdraw_path = route + f"/evidence/{evidence['evidence_id']}/withdraw"
        payload = {"operation_id": "review-jwks", "expected_revision": 0, "reason": "Test fixture"}

        self.assertEqual(self.submit(client, operator).status_code, 200)
        self.grant("operator", "operator", grant=False)
        self.assertEqual(self.submit(client, operator).status_code, 403)
        self.assertEqual(client.get(history, headers=operator_headers).status_code, 200)
        self.grant("operator", "viewer", grant=False)
        self.assertEqual(self.submit(client, operator).status_code, 404)
        self.assertEqual(client.get(history, headers=operator_headers).status_code, 404)
        self.grant("reviewer", "reviewer", grant=False)
        self.assertEqual(client.post(withdraw_path, headers=review_headers, json=payload).status_code, 403)
        self.grant("reviewer", "viewer", grant=False)
        self.assertEqual(client.post(withdraw_path, headers=review_headers, json=payload).status_code, 404)
        self.assertEqual(self.counts(), (1, 1, 1, 0))
        self.assertEqual(self.endpoint.requests, ["/jwks"])

    def test_C_I06_configuration_fails_closed(self):
        for settings in (
            {"AGENT_RUN_TOKEN_KEY_ID": "K1", "AGENT_RUN_TOKEN_PUBLIC_KEY": "static.pem"},
            {"AGENT_RUN_TOKEN_JWKS_URL": "http://127.0.0.1/jwks"},
            {"AGENT_RUN_TOKEN_JWKS_URL": "https://user:password@localhost/jwks"},
            {"AGENT_RUN_TOKEN_ISSUER": ""},
            {"AGENT_RUN_TOKEN_AUDIENCE": ""},
        ):
            with self.subTest(settings=tuple(settings)), self.assertRaises(ValueError):
                self.configured_api(**settings)

    def test_C_I06_diagnostic_status_and_log_redaction(self):
        self.endpoint.response = (503, {}, 0)
        marker = "do-not-log-" + uuid4().hex
        token = self.token(header={"jku": f"https://issuer.example.invalid/{marker}"})
        with self.assertLogs("uvicorn.error.run_access", level="INFO") as logged:
            client = self.open_api()
            path = "/v1/runs/" + str(uuid4()) + "?marker=" + marker
            unavailable = client.get(path, headers=self.authorization(token))
            rejected = client.get(path, headers=self.authorization("invalid"))
        self.assertEqual(unavailable.status_code, 503)
        self.assertEqual(rejected.status_code, 401)
        logs = "\n".join(logged.output)
        for response, result in ((unavailable, "dependency_unavailable"), (rejected, "rejected")):
            self.assertEqual(response.headers["cache-control"], "no-store")
            correlated = [line for line in logged.output if "request_id=" + response.headers["x-request-id"] in line]
            self.assertEqual(len(correlated), 1)
            self.assertIn(f"status={response.status_code} auth={result}", correlated[0])
        self.assertNotIn(marker, logs)
        self.assertNotIn(token, logs)
        self.assertEqual(self.counts(), (0, 0, 0, 0))
