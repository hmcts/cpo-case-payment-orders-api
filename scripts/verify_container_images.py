#!/usr/bin/env python3
"""Exercise the packaged Java application against disposable PostgreSQL and identity services.

Run ./gradlew bootJar first, then:
  python3 scripts/verify_container_images.py --acr-login --compose-volume

Requires Docker with BuildKit, Python 3, OpenSSL, and (with --acr-login) Azure CLI.
Identity responses are test fixtures; no live HMCTS credentials or services are used.
"""

import argparse
import base64
import hashlib
import hmac
import http.server
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid


def encoded(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def json_bytes(value):
    return json.dumps(value, separators=(",", ":")).encode()


def serve_identity(fixture):
    jwks = json.loads(Path(fixture).read_text())

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            status = 200
            if self.path == "/o/.well-known/openid-configuration":
                body = {"issuer": "http://identity:8080/o", "jwks_uri": "http://identity:8080/o/jwks"}
            elif self.path == "/o/jwks":
                body = jwks
            elif self.path == "/s2s/health":
                body = {"status": "UP"}
            elif self.path == "/o/userinfo" and self.headers.get("Authorization", "").startswith("Bearer "):
                body = {"uid": "container-smoke-user", "sub": "container-smoke-user", "roles": ["caseworker-test"]}
                print("AUTHENTICATED IDAM USERINFO", flush=True)
            elif self.path == "/s2s/details" and self.headers.get("Authorization"):
                body = "xui_webapp"
            else:
                status, body = 404, {"error": "unexpected identity request"}
            data = body.encode() if isinstance(body, str) else json_bytes(body)
            self.send_response(status)
            self.send_header("Content-Type", "text/plain" if isinstance(body, str) else "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

        def do_POST(self):
            # Keep synthetic Application Insights traffic inside the test network.
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(200)
            self.end_headers()

    http.server.ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()


def request(base, method, path, expected, headers=None, body=None):
    req = urllib.request.Request(base + path, data=json_bytes(body) if body is not None else None,
                                 headers={"Content-Type": "application/json", **(headers or {})}, method=method)
    try:
        response = urllib.request.urlopen(req, timeout=15)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        data = response.read()
        if response.code != expected:
            raise AssertionError(f"{method} {path}: expected {expected}, got {response.code}: {data[:1000]!r}")
        return json.loads(data) if data else None


def wait_for(check, description, timeout=180):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except (OSError, AssertionError, urllib.error.URLError) as error:
            last = error
        time.sleep(1)
    raise RuntimeError(f"Timed out waiting for {description}: {last}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve-identity", metavar="JWKS", help=argparse.SUPPRESS)
    parser.add_argument("--platform", action="append", choices=["linux/arm64", "linux/amd64"])
    parser.add_argument("--acr-login", action="store_true", help="Use existing Azure sign-in in a temporary Docker config")
    parser.add_argument("--compose-volume", action="store_true", help="Also verify PostgreSQL 15.19 named-volume reuse")
    parser.add_argument("--output", type=Path, help="Directory for application logs and results")
    options = parser.parse_args()
    if options.serve_identity:
        serve_identity(options.serve_identity)
        return

    repo = Path(__file__).resolve().parents[1]
    artifact = repo / "build/libs/cpo-case-payment-orders-api.jar"
    if not artifact.is_file():
        parser.error("Run ./gradlew bootJar first")
    prefix = "cpo-image-smoke-" + uuid.uuid4().hex[:10]
    output = options.output or Path(tempfile.mkdtemp(prefix=prefix + "-results-"))
    output.mkdir(parents=True, exist_ok=True)
    resources, images = [], []
    docker = ["docker"]
    results = {"postgresql": "15.19", "platforms": {}, "artifact_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest()}

    def command(*args, check=True, **kwargs):
        result = subprocess.run(docker + list(args), capture_output=True, text=True, **kwargs)
        if check and result.returncode:
            raise RuntimeError(f"docker {args[0]} failed:\n{result.stdout}\n{result.stderr}")
        return (result.stdout + (result.stderr if args[0] == "logs" else "")).strip()

    def container(name, *args):
        resources.append(name)
        return command("run", "--detach", "--name", name, *args)

    with tempfile.TemporaryDirectory(prefix=prefix + "-") as temporary:
        root = Path(temporary)
        network = prefix + "-network"
        volume = prefix + "-volume"
        try:
            if options.acr_login:
                host = command("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
                config = root / "docker"
                config.mkdir()
                plugin_dirs = [str(Path.home() / ".docker/cli-plugins"),
                               "/Applications/Docker.app/Contents/Resources/cli-plugins"]
                (config / "config.json").write_text(json.dumps({"cliPluginsExtraDirs": plugin_dirs}))
                docker[:] = ["docker", "--config", str(config), "--host", host]
                token = json.loads(subprocess.check_output(
                    ["az", "acr", "login", "--name", "hmctsprod", "--expose-token", "--output", "json"], text=True))
                command("login", token["loginServer"], "--username", "00000000-0000-0000-0000-000000000000",
                        "--password-stdin", input=token["accessToken"])
                del token

            command("network", "create", network)
            password = secrets.token_urlsafe(24)
            db_env = ["--env", "POSTGRES_USER=smoke", "--env", "POSTGRES_DB=smoke",
                      "--env", "POSTGRES_PASSWORD=" + password]
            database = prefix + "-db"
            container(database, "--network", network, "--network-alias", "db", *db_env, "postgres:15.19")
            wait_for(lambda: "accepting connections" in command("exec", database, "pg_isready", "-h", "127.0.0.1", "-U", "smoke",
                                                                "-d", "smoke", check=False), "PostgreSQL 15.19")

            key = root / "key.pem"
            subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048",
                            "-pkeyopt", "rsa_keygen_pubexp:65537", "-out", str(key)],
                           capture_output=True, check=True)
            modulus = subprocess.check_output(["openssl", "rsa", "-in", str(key), "-modulus", "-noout"], text=True)
            jwks = {"keys": [{"kty": "RSA", "kid": "container-smoke", "use": "sig", "alg": "RS256",
                              "n": encoded(bytes.fromhex(modulus.strip().split("=", 1)[1])), "e": "AQAB"}]}
            fixture = root / "jwks.json"
            fixture.write_text(json.dumps(jwks))
            telemetry = root / "app-insights-connection-string"
            telemetry.write_text("InstrumentationKey=" + str(uuid.uuid4())
                                 + ";IngestionEndpoint=http://identity:8080/;LiveEndpoint=http://identity:8080/")
            identity = prefix + "-identity"
            container(identity, "--network", network, "--network-alias", "identity",
                      "--mount", f"type=bind,src={Path(__file__).resolve()},dst=/fixture/server.py,readonly",
                      "--mount", f"type=bind,src={fixture},dst=/fixture/jwks.json,readonly",
                      "python:3.13-alpine", "python", "/fixture/server.py", "--serve-identity", "/fixture/jwks.json")

            now = int(time.time())
            claims = {"sub": "container-smoke-user", "tokenName": "access_token", "iss": "http://identity:8080/o",
                      "iat": now, "exp": now + 3600}
            unsigned = encoded(json_bytes({"alg": "RS256", "kid": "container-smoke"})) + "." + encoded(json_bytes(claims))
            signature = subprocess.check_output(["openssl", "dgst", "-sha256", "-sign", str(key)], input=unsigned.encode())
            bearer = unsigned + "." + encoded(signature)
            service = encoded(json_bytes({"alg": "HS256"})) + "." + encoded(json_bytes({"sub": "xui_webapp", "exp": now + 3600}))
            service += "." + encoded(hmac.new(secrets.token_bytes(32), service.encode(), hashlib.sha256).digest())
            headers = {"Authorization": "Bearer " + bearer, "ServiceAuthorization": service}

            context = root / "context"
            (context / "build/libs").mkdir(parents=True)
            (context / "lib").mkdir()
            shutil.copy2(repo / "Dockerfile", context / "Dockerfile")
            shutil.copy2(artifact, context / "build/libs" / artifact.name)
            shutil.copy2(repo / "lib/applicationinsights.json", context / "lib/applicationinsights.json")
            for platform in options.platform or ["linux/arm64", "linux/amd64"]:
                architecture = platform.split("/")[1]
                image, app = prefix + ":" + architecture, prefix + "-" + architecture
                print(f"Building and starting {platform}", flush=True)
                command("build", "--platform", platform, "-t", image, str(context),
                        env={**os.environ, "DOCKER_BUILDKIT": "1"})
                images.append(image)
                settings = {"s2s": {"authorizations": {"xui": {"id": "xui_webapp", "permission": "CRUD"}}}}
                environment = {
                    "CPO_CASE_PAYMENT_ORDERS_DB_HOST": "db", "CPO_CASE_PAYMENT_ORDERS_DB_PORT": "5432",
                    "CPO_CASE_PAYMENT_ORDERS_DB_NAME": "smoke", "CPO_CASE_PAYMENT_ORDERS_DB_USERNAME": "smoke",
                    "CPO_CASE_PAYMENT_ORDERS_DB_PASSWORD": password,
                    "IDAM_API_URL": "http://identity:8080", "IDAM_OIDC_URL": "http://identity:8080",
                    "OIDC_ISSUER": "http://identity:8080/o", "S2S_URL": "http://identity:8080/s2s",
                    "CPO_S2S_AUTHORISED_SERVICES": "xui_webapp", "SPRING_APPLICATION_JSON": json.dumps(settings),
                    "JDK_JAVA_OPTIONS": "-Duser.timezone=Pacific/Honolulu",
                }
                env_args = [arg for item in environment.items() for arg in ("--env", "=".join(item))]
                before_identity = command("logs", identity).count("AUTHENTICATED IDAM USERINFO")
                container(app, "--platform", platform, "--memory", "1g", "--network", network,
                          "-p", "127.0.0.1::4457",
                          "--mount", f"type=bind,src={telemetry},dst=/mnt/secrets/cpo/app-insights-connection-string,readonly",
                          *env_args, image)
                try:
                    state = json.loads(command("inspect", app))[0]
                    bindings = state["NetworkSettings"]["Ports"].get("4457/tcp")
                    if not bindings:
                        raise RuntimeError(f"Application has no published port: {state['State']}\n"
                                           + command("logs", app, check=False)[-4000:])
                    base = "http://127.0.0.1:" + bindings[0]["HostPort"]
                    wait_for(lambda: request(base, "GET", "/health", 200).get("status") == "UP", platform + " application", 240)
                    request(base, "GET", "/case-payment-orders?case_ids=9511425043588823", 401)
                    payload = {"case_id": "9511425043588823", "action": "created", "responsible_party": "smoke",
                               "order_reference": "2021-1122334455667"}
                    before = time.time() - 2
                    created = request(base, "POST", "/case-payment-orders", 201, headers, payload)
                    identifier = created["id"]
                    updated = request(base, "PUT", "/case-payment-orders", 202, headers,
                                      {**payload, "id": identifier, "action": "updated"})
                    from datetime import datetime
                    for response in (created, updated):
                        timestamp = datetime.fromisoformat(response["created_timestamp"].replace("Z", "+00:00")).timestamp()
                        assert before <= timestamp <= time.time() + 2, response
                    response = request(base, "GET", "/case-payment-orders?ids=" + identifier, 200, headers)
                    assert "updated" in json.dumps(response), response
                    request(base, "DELETE", "/case-payment-orders?ids=" + identifier, 204, headers)
                    assert command("logs", identity).count("AUTHENTICATED IDAM USERINFO") > before_identity
                    results["platforms"][platform] = {"health": "UP", "unauthenticated": 401,
                                                       "authenticated_crud": "passed", "timezone": "Pacific/Honolulu"}
                    print(f"PASS {platform}: packaged application, migrations, health, authenticated CRUD, UTC timestamps", flush=True)
                finally:
                    (output / (architecture + ".log")).write_text(command("logs", app, check=False))
                    command("rm", "--force", "--volumes", app, check=False)
                (output / "results.json").write_text(json.dumps(results, indent=2) + "\n")

            if options.compose_volume:
                print("Checking PostgreSQL 15.19 named-volume reuse", flush=True)
                compose_env = {**os.environ, "DB_NAME": "smoke", "DB_USERNAME": "smoke", "DB_PASSWORD": password}
                compose = json.loads(command("compose", "-f", str(repo / "docker-compose.yml"), "config", "--format", "json",
                                             env=compose_env))["services"]["cpo-db"]
                assert compose["image"] == "postgres:15.19", "Qualify database version changes before updating this check"
                mount = compose["volumes"][0]
                assert mount["type"] == "volume" and mount["target"] == "/var/lib/postgresql/data"
                compose_args = [arg for item in compose["environment"].items() for arg in ("--env", "=".join(item))]
                command("volume", "create", volume)
                name = prefix + "-compose"
                for round_number in (1, 2):
                    container(name, "--network", network, *compose_args,
                              "--mount", f"type=volume,src={volume},dst={mount['target']}", compose["image"])
                    wait_for(lambda: "accepting connections" in command("exec", name, "pg_isready", "-h", "127.0.0.1", "-U", "smoke",
                                                                        "-d", "smoke", check=False), "PostgreSQL 15.19")
                    if round_number == 1:
                        command("exec", name, "psql", "-U", "smoke", "-d", "smoke", "-v", "ON_ERROR_STOP=1", "-c",
                                "CREATE TABLE preserved (id int); INSERT INTO preserved VALUES (42);")
                    else:
                        assert command("exec", name, "psql", "-U", "smoke", "-d", "smoke", "-Atc", "SELECT id FROM preserved") == "42"
                    command("rm", "--force", "--volumes", name)
                results["compose_postgres1519_volume_reuse"] = "passed"
                print("PASS PostgreSQL 15.19: data survives container replacement in the same named volume", flush=True)
            (output / "results.json").write_text(json.dumps(results, indent=2) + "\n")
            print(f"Results and application logs: {output}", flush=True)
        finally:
            for name in reversed(resources):
                command("rm", "--force", "--volumes", name, check=False)
            command("network", "rm", network, check=False)
            if options.compose_volume:
                command("volume", "rm", volume, check=False)
            for image in images:
                command("image", "rm", image, check=False)


if __name__ == "__main__":
    main()
