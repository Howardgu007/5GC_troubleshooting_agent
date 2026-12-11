"""Run the Kong acceptance matrix in one isolated Compose project."""

import argparse
import base64
import http.client
import json
import os
import secrets
import ssl
import subprocess
import tempfile
import time
from pathlib import Path
from uuid import uuid4


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
ISSUER = "https://kong-test-issuer.invalid"
AUDIENCE = "kong-run-test"
TENANT = "kong-acceptance"
KEY_ID = "kong-test"
REQUEST = {"case_id": "AMF-DEMO-001", "input_revision": "v1", "spec_version": "17.15.0"}
OFFICIAL_INPUTS = ("KONG_B7_SPEC_CHECKOUT", "KONG_B7_SPEC_CATALOG",
                   "AGENT_RUN_B7_FREE5GC_REPO", "AGENT_RUN_B7_AMF_REPO")


def run(args, *, env=None, input_data=None, check=True):
    result = subprocess.run(
        args, cwd=ROOT, env=env, input=input_data, capture_output=True, timeout=300,
    )
    if check and result.returncode:
        raise RuntimeError(f"{' '.join(args[:7])}: {result.stderr.decode(errors='replace')}")
    return result


def expect(status, response):
    actual, headers, body = response
    assert actual == status, f"expected HTTP {status}, got {actual}: {body!r}"
    return headers, body


def wait_for(probe, description, timeout=40):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := probe():
            return value
        time.sleep(0.4)
    raise AssertionError(f"Timed out waiting for {description}")


class Lab:
    def __init__(self, directory, official, check_jwks):
        self.directory = Path(directory)
        self.official = official
        self.check_jwks = check_jwks
        self.project = f"5gca-kong-{secrets.token_hex(5)}"
        self.image = os.environ.get("AGENT_IMAGE", f"5gca-kong-agent:{self.project}")
        self.own_image = "AGENT_IMAGE" not in os.environ
        self.files = [HERE / "compose.yaml"]
        self.fault = None
        passwords = {role: secrets.token_hex(24) for role in ("agent_admin", "run_api", "run_worker", "run_reviewer")}
        dsns = {role: f"postgresql://{role}:{password}@postgres:5432/agent_runs"
                for role, password in passwords.items()}
        self.env = {
            **os.environ,
            "AGENT_IMAGE": self.image,
            "KONG_TLS_DIR": str(self.directory),
            "KONG_GATEWAY_CONFIG": str(HERE / "kong.yaml"),
            "KONG_HOST_PORT": "",
            "AGENT_RUN_DSN": dsns["run_api"],
            "AGENT_RUN_WORKER_DSN": dsns["run_worker"],
            "AGENT_RUN_REVIEWER_DSN": dsns["run_reviewer"],
            "AGENT_RUN_ADMIN_DSN": dsns["agent_admin"],
            "AGENT_RUN_ADMIN_PASSWORD": passwords["agent_admin"],
            "AGENT_RUN_TOKEN_ISSUER": ISSUER,
            "AGENT_RUN_TOKEN_AUDIENCE": AUDIENCE,
            "AGENT_RUN_TOKEN_KEY_ID": KEY_ID,
            "AGENT_RUN_TENANT_ID": TENANT,
            "AGENT_RUN_QUEUE_LIMIT": "1",
            **{f"FIXTURE_{role.upper()}_PASSWORD": password for role, password in passwords.items()},
        }
        if official:
            self.files.append(HERE / "official-sources.yaml")
            for name in OFFICIAL_INPUTS:
                self.env[name] = str(Path(os.environ[name]).resolve(strict=True))

    def compose(self, *args, check=True):
        command = ["docker", "compose", "--project-name", self.project]
        files = [*self.files, self.fault] if self.fault else self.files
        for file in files:
            command.extend(("-f", str(file)))
        return run([*command, *args], env=self.env, check=check)

    def keys(self):
        base = self.directory
        run(["openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes", "-x509", "-days", "2",
             "-subj", "/CN=5GCAgent disposable test CA", "-keyout", str(base / "ca.key"),
             "-out", str(base / "ca.pem"), "-addext", "basicConstraints=critical,CA:TRUE",
             "-addext", "keyUsage=critical,keyCertSign,cRLSign"])
        self.issue_certificate("gateway", "run.localhost", "DNS:run.localhost,IP:127.0.0.1")
        if self.check_jwks:
            self.issue_certificate("jwks", "jwks", "DNS:jwks")
        run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048",
             "-out", str(base / "token.key")])
        run(["openssl", "pkey", "-in", str(base / "token.key"), "-pubout", "-out", str(base / "token-public.pem")])
        # The parent directory is private. Only these individually mounted files need container read access.
        (base / "token-public.pem").chmod(0o444)
        self.ssl = ssl.create_default_context(cafile=str(base / "ca.pem"))

    def issue_certificate(self, name, host, names):
        base = self.directory
        key, csr, certificate = (base / f"{name}.{extension}" for extension in ("key", "csr", "pem"))
        run(["openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={host}",
             "-keyout", str(key), "-out", str(csr)])
        extensions = base / f"{name}-ext.cnf"
        extensions.write_text(
            f"subjectAltName={names}\nextendedKeyUsage=serverAuth\n"
            "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n",
        )
        run(["openssl", "x509", "-req", "-in", str(csr), "-CA", str(base / "ca.pem"),
             "-CAkey", str(base / "ca.key"), "-CAcreateserial", "-days", "2",
             "-extfile", str(extensions), "-out", str(certificate)])
        for path in (key, certificate):
            path.chmod(0o444)

    def token(self, actor, *, expiry=None, audience=AUDIENCE, tenant=TENANT):
        def encode(data):
            return base64.urlsafe_b64encode(data).rstrip(b"=")

        head = {"alg": "RS256", "typ": "at+jwt", "kid": KEY_ID}
        claims = {"iss": ISSUER, "aud": audience, "tenant_id": tenant, "sub": actor,
                  "exp": int(time.time()) + 900 if expiry is None else expiry}
        signing_input = b".".join(encode(json.dumps(part, separators=(",", ":")).encode()) for part in (head, claims))
        signature = run(["openssl", "dgst", "-sha256", "-sign", str(self.directory / "token.key")],
                        input_data=signing_input).stdout
        return (signing_input + b"." + encode(signature)).decode()

    def request(self, method, path, *, bearer=None, key=None, body=None, host="run.localhost",
                chunked=False, context=None, extra=None):
        headers = {"Host": host, **(extra or {})}
        if bearer:
            headers["Authorization"] = "Bearer " + bearer
        if key:
            headers["Idempotency-Key"] = key
        if body is not None:
            headers["Content-Type"] = "application/json"
            if isinstance(body, dict):
                body = json.dumps(body).encode()
        connection = http.client.HTTPSConnection("127.0.0.1", self.port, timeout=15, context=context or self.ssl)
        try:
            connection.request(method, path, body, headers, encode_chunked=chunked)
            response = connection.getresponse()
            payload = response.read()
            try:
                payload = json.loads(payload)
            except (ValueError, UnicodeError):
                payload = payload[:300].decode(errors="replace")
            return response.status, {name.lower(): value for name, value in response.getheaders()}, payload
        finally:
            connection.close()

    def submit(self, bearer, key, **kwargs):
        return self.request("POST", "/v1/runs", bearer=bearer, key=key, body=REQUEST, **kwargs)

    def fixture(self, *args):
        credentials = []
        if args == ("init",):
            for role in ("RUN_API", "RUN_WORKER", "RUN_REVIEWER"):
                credentials.extend(("-e", f"FIXTURE_{role}_PASSWORD"))
        result = self.compose("run", "-T", "--rm", "--no-deps", *credentials,
                              "-v", f"{HERE / 'smoke_fixture.py'}:/fixture.py:ro", "admin", "/fixture.py", *args)
        return json.loads(result.stdout) if args == ("state",) else None

    def ready(self, *, authenticated=False):
        addr = self.compose("port", "kong", "8443").stdout.decode().strip()
        self.port = int(addr.rsplit(":", 1)[1])
        probe = f"/v1/runs/{uuid4()}"
        bearer = self.token("operator") if authenticated else None

        def available():
            try:
                status, headers, _ = self.request("GET", probe, bearer=bearer)
            except (OSError, http.client.HTTPException):
                return False
            return status == (404 if authenticated else 401) and "x-request-id" in headers

        wait_for(available, "HTTPS route to the protected application")

    def restart_gateway(self, config):
        self.env["KONG_GATEWAY_CONFIG"] = str(config)
        self.compose("run", "-T", "--rm", "--no-deps", "kong", "kong", "config", "parse",
                     "/run/kong-config/kong.yaml")
        self.compose("up", "-d", "--wait", "--wait-timeout", "60", "--no-deps", "--force-recreate", "kong")
        self.ready()

    def logs(self):
        return self.compose("logs", "--no-color", "kong", "run-api").stdout.decode(errors="replace")

    def start(self):
        self.keys()
        self.compose("config", "--quiet")
        if self.own_image:
            run(["docker", "build", "-t", self.image, "."], env=self.env)
        self.compose("up", "-d", "--wait", "--wait-timeout", "60", "postgres")
        self.fixture("init")
        self.compose("up", "-d", "--no-deps", "run-api")
        self.restart_gateway(HERE / "kong.yaml")
        if self.official:
            self.compose("up", "-d", "spec")

            def spec_ready():
                return self.compose("exec", "-T", "spec", "python", "-c",
                                    "import socket; socket.create_connection(('spec', 8765), 1).close()",
                                    check=False).returncode == 0

            wait_for(spec_ready, "read-only 3GPP MCP")

    def stop(self):
        self.compose("--profile", "*", "down", "-v", "--remove-orphans")
        if self.own_image:
            run(["docker", "image", "rm", self.image], env=self.env, check=False)

    def report(self, route, token, version):
        def published():
            response = self.request("GET", f"{route}/reports/{version}", bearer=token)
            return response[2] if response[0] == 200 else None

        return wait_for(published, f"report v{version}")

    def verify(self):
        operator = self.token("operator")
        viewer = self.token("viewer")
        reviewer = self.token("reviewer")
        try:
            self.request("GET", "/v1/runs", context=ssl.create_default_context())
        except ssl.SSLCertVerificationError:
            pass
        else:
            raise AssertionError("Untrusted test CA was accepted")
        headers, first = expect(202, self.submit(operator, "gateway-run"))
        route = headers["location"]
        assert route == f"/v1/runs/{first['run_id']}"
        assert expect(200, self.submit(operator, "gateway-run"))[1]["run_id"] == first["run_id"]
        self.compose("up", "-d", "worker")
        initial = self.report(route, operator, 1)
        domains = {row["domain"]: row["evidence_id"] for row in initial["claims"]}
        expected = {"log", "spec", "source", "history"} if self.official else {"log", "history"}
        assert set(domains) == expected, initial
        assert initial["status"] == ("references_verified" if self.official else "needs_review"), initial
        assert initial["root_cause"] == "undetermined"
        print("PASS C-K01 HTTPS submit, replay, and Worker report", flush=True)

        for method, path, host in (
            ("GET", "/docs", "run.localhost"), ("GET", "/openapi.json", "run.localhost"),
            ("DELETE", route, "run.localhost"), ("GET", route + "/other", "run.localhost"),
            ("GET", route, "wrong.localhost"), ("POST", route + "/reports", "run.localhost"),
        ):
            denied, _ = expect(404, self.request(method, path, bearer=operator, host=host))
            assert "x-request-id" not in denied
        for service in ("run-api", "postgres"):
            container = self.compose("ps", "-q", service).stdout.decode().strip()
            assert container
            bindings = run(["docker", "inspect", "--format", "{{json .HostConfig.PortBindings}}", container]).stdout
            assert not json.loads(bindings)
        network_probe = """
import socket
for host, port in [('run-api', 8080), ('postgres', 5432), ('kong', 8001), ('kong', 8100)]:
    try:
        with socket.create_connection((host, port), timeout=1):
            raise RuntimeError(f'{host}:{port} reachable on edge network')
    except OSError:
        pass
"""
        run(["docker", "run", "--rm", "--network", f"{self.project}_edge",
             "--entrypoint", "python", self.image, "-c", network_probe])
        print("PASS C-K02 route allowlist and network isolation", flush=True)

        state = self.fixture("state")
        for invalid in (self.token("operator", expiry=1), self.token("operator", audience="wrong"), None):
            expect(401, self.submit(invalid, "blocked", extra={"X-Actor-Id": "operator", "X-Tenant-Id": TENANT}))
        expect(404, self.request("GET", route, bearer=self.token("outsider")))
        withdrawn_domain = "spec" if self.official else "log"
        withdraw_path = f"{route}/evidence/{domains[withdrawn_domain]}/withdraw"
        withdrawal = {"operation_id": "review-source", "expected_revision": 0, "reason": "Smoke fixture"}
        expect(403, self.request("POST", withdraw_path, bearer=viewer, body=withdrawal))
        expect(409, self.request("POST", "/v1/runs", bearer=operator, key="gateway-run",
                                 body={**REQUEST, "spec_version": "17.16.0"}))
        assert self.fixture("state") == state
        event = expect(200, self.request("POST", withdraw_path, bearer=reviewer, body=withdrawal))[1]
        assert event["withdrawn_by"] == "reviewer"
        latest = self.report(route, operator, 2)
        assert latest["source_checks"][withdrawn_domain] == "no_active_evidence", latest
        expect(200, self.request("GET", route + "/reports/1", bearer=viewer))
        self.fixture("revoke", "viewer", "viewer")
        expect(404, self.request("GET", route + "/reports/1", bearer=viewer))
        print("PASS C-K03 authentication, authorization, withdrawal and latest grant check", flush=True)

        self.compose("stop", "worker")
        expect(202, self.submit(operator, "fill-queue"))
        state = self.fixture("state")
        unavailable, _ = expect(503, self.submit(operator, "queued-excess"))
        assert unavailable.get("retry-after") == "5"
        assert self.fixture("state") == state
        base_config = (HERE / "kong.yaml").read_text()
        limited = self.directory / "limited.yaml"
        limited.write_text(base_config.replace("minute: 12\n", "minute: 2\n"))
        limited.chmod(0o444)
        self.restart_gateway(limited)
        # Keep the request burst away from the fixed minute boundary.
        if time.time() % 60 > 56:
            time.sleep(61 - time.time() % 60)
        expect(200, self.submit(operator, "gateway-run"))
        expect(200, self.submit(operator, "gateway-run"))
        over, _ = expect(429, self.submit(operator, "limit-excess"))
        assert "x-request-id" not in over
        expect(200, self.request("GET", route, bearer=operator))
        assert self.fixture("state") == state
        print("PASS C-K04 edge 429, independent routes, and application queue 503", flush=True)

        self.restart_gateway(HERE / "kong.yaml")
        data = b"x" * 20000
        for body, chunked in ((data, False), ((data[:10000], data[10000:]), True)):
            expect(413, self.request("POST", "/v1/runs", bearer=operator, key="oversize", body=body, chunked=chunked))
        assert self.fixture("state") == state
        self.env["AGENT_RUN_QUEUE_LIMIT"] = "10"
        self.fault = self.directory / "fault.json"
        self.fault.write_text(json.dumps({"services": {"run-api": {
            "command": ["smoke_fixture:delayed_api", "--app-dir", "/run-test", "--factory", "--host", "0.0.0.0",
                        "--port", "8080", "--no-access-log", "--no-proxy-headers"],
            "volumes": [f"{HERE / 'smoke_fixture.py'}:/run-test/smoke_fixture.py:ro"],
        }}}))
        self.compose("up", "-d", "--no-deps", "--force-recreate", "run-api")
        timeout_config = self.directory / "timeout.yaml"
        timeout_config.write_text(base_config.replace("read_timeout: 10000", "read_timeout: 1000"))
        timeout_config.chmod(0o444)
        self.restart_gateway(timeout_config)
        expect(504, self.submit(operator, "gateway-timeout"))
        assert self.logs().count("timeout request reached upstream") == 1
        replay = expect(200, self.submit(operator, "gateway-timeout"))[1]
        assert self.logs().count("timeout request reached upstream") == 2
        assert replay["case_id"] == REQUEST["case_id"]
        after = self.fixture("state")
        assert after == {key: value + (key != "evidence_withdrawals") for key, value in state.items()}, after
        print("PASS C-K05 body sizes and timeout after commit with manual replay", flush=True)

        self.fault = None
        self.env["AGENT_RUN_QUEUE_LIMIT"] = "1"
        self.compose("up", "-d", "--no-deps", "--force-recreate", "run-api")
        self.restart_gateway(HERE / "kong.yaml")
        self.ready(authenticated=True)
        marker = "kong-log-" + secrets.token_hex(12)
        path = route + "/reports/2?marker=" + marker
        correlated, same = expect(200, self.request("GET", path, bearer=operator))
        assert same == latest
        rejected, _ = expect(401, self.request("GET", path, bearer="invalid-" + marker))
        assert correlated["cache-control"] == rejected["cache-control"] == "no-store"
        for header in ("x-kong-request-id", "x-request-id"):
            assert correlated[header] and rejected[header]
        logs = wait_for(
            lambda: self.correlated_logs((correlated, 200, "verified"), (rejected, 401, "rejected")),
            "paired request IDs and authorization outcomes",
        )
        assert marker not in logs and operator not in logs
        print("PASS C-K06 log correlation, redaction, and configuration rollback", flush=True)
        if self.check_jwks:
            self.verify_jwks(route, operator, latest)

    def verify_jwks(self, route, operator, latest):
        self.files.append(HERE / "jwks-fixture.yaml")
        self.compose("up", "-d", "jwks")
        self.compose("up", "-d", "--no-deps", "--force-recreate", "run-api")
        self.ready(authenticated=True)
        path = route + "/reports/2"
        state = self.fixture("state")
        assert expect(200, self.request("GET", path, bearer=operator))[1] == latest
        queued, _ = expect(503, self.submit(operator, "jwks-queue-full"))
        assert queued["retry-after"] == "5"
        assert any(f"request_id={queued['x-request-id']} " in line and "status=503 auth=verified" in line
                   for line in self.logs().splitlines())

        self.compose("stop", "jwks")
        # A fresh API process has no cached key, so the issuer outage is visible immediately.
        self.compose("up", "-d", "--no-deps", "--force-recreate", "run-api")
        self.ready()
        marker = "jwks-log-" + secrets.token_hex(12)
        unavailable, _ = expect(503, self.request("GET", path + "?marker=" + marker, bearer=operator))
        rejected, _ = expect(401, self.request("GET", path + "?marker=" + marker, bearer="invalid-" + marker))
        assert unavailable["cache-control"] == rejected["cache-control"] == "no-store"
        assert "retry-after" not in unavailable
        logs = wait_for(
            lambda: self.correlated_logs((unavailable, 503, "dependency_unavailable"), (rejected, 401, "rejected")),
            "correlated issuer outage and invalid credential",
        )
        assert marker not in logs and operator not in logs
        assert self.fixture("state") == state
        print("PASS C-I06 Kong JWKS, issuer outage, queue status, and log redaction", flush=True)

    def correlated_logs(self, *requests):
        logs = self.logs()
        lines = logs.splitlines()
        for headers, status, auth in requests:
            app_id = headers["x-request-id"]
            gateway_fields = f"gateway_id={headers['x-kong-request-id']} app_id={app_id} method=GET status={status} "
            app_result = f"status={status} auth={auth}"
            if not any(gateway_fields in line for line in lines):
                return None
            if not any(f"request_id={app_id} " in line and app_result in line for line in lines):
                return None
        return logs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--official", action="store_true", help="Require the official MCP and pinned Git input paths.")
    parser.add_argument("--jwks", action="store_true", help="Also exercise the protected JWKS entry through Kong.")
    args = parser.parse_args()
    missing = [name for name in OFFICIAL_INPUTS if not os.environ.get(name)]
    if args.official and missing:
        parser.error("Missing official inputs: " + ", ".join(missing))
    with tempfile.TemporaryDirectory(prefix="5gca-kong-") as directory:
        lab = Lab(directory, args.official, args.jwks)
        try:
            lab.start()
            lab.verify()
            print("PASS Kong acceptance (" + ("official four sources" if lab.official else "bundled log and history") + ")")
        except Exception:
            print(lab.compose("logs", "--no-color", "--tail", "40", "kong", "run-api", "worker",
                              check=False).stdout.decode(errors="replace"), flush=True)
            raise
        finally:
            lab.stop()


if __name__ == "__main__":
    main()
