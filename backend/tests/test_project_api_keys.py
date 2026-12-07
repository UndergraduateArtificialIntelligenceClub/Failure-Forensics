import io
import json
import logging
import urllib.request
from collections.abc import Iterator
from email.message import Message
from pathlib import Path
from time import monotonic, time
from types import SimpleNamespace
from typing import Annotated, Any
from urllib.error import HTTPError, URLError
from uuid import UUID, uuid4

import jwt
import jwt.api_jwk
import jwt.jwk_set_cache
import jwt.jwks_client
import pytest
from alembic import command
from alembic.config import Config
from argon2 import PasswordHasher
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from jwt import PyJWKClient
from jwt.algorithms import RSAAlgorithm
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from testcontainers.community.postgres import PostgresContainer

from app.auth import (
    ManagementUser,
    management_jwks,
    require_ingestion_project,
    require_management_user,
)
from app.database import get_session
from app.main import app
from app.models import ApiKey, Project
from app.projects import router

ISSUER = "https://forensics-test.example/"
AUDIENCE = "https://forensics-api.example"


@pytest.fixture
def auth0(monkeypatch: pytest.MonkeyPatch) -> Iterator[rsa.RSAPrivateKey]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = RSAAlgorithm.to_jwk(private_key.public_key(), as_dict=True)

    def fetch_data(client: PyJWKClient) -> dict[str, object]:
        assert client.uri == f"{ISSUER}.well-known/jwks.json"
        return {"keys": [{**jwk, "kid": "local", "alg": "RS256", "use": "sig"}]}

    monkeypatch.setenv("AUTH0_ISSUER", ISSUER)
    monkeypatch.setenv("AUTH0_AUDIENCE", AUDIENCE)
    monkeypatch.setattr(PyJWKClient, "fetch_data", fetch_data)
    management_jwks.cache_clear()
    yield private_key
    management_jwks.cache_clear()


def user_token(
    key: rsa.RSAPrivateKey | str,
    claims: dict[str, object] | None = None,
    *,
    algorithm: str = "RS256",
    kid: str = "local",
) -> str:
    payload = {
        "iss": ISSUER,
        "aud": [AUDIENCE, f"{ISSUER}userinfo"],
        "sub": "auth0|alice",
        "exp": int(time()) + 300,
        **(claims or {}),
    }
    return jwt.encode(payload, key, algorithm=algorithm, headers={"kid": kid})


@pytest.fixture
def management_client() -> Iterator[TestClient]:
    auth_app = FastAPI()

    @auth_app.get("/management-identity")
    def identity(user: ManagementUser) -> dict[str, str]:
        return {"user": user}

    with TestClient(auth_app) as client:
        yield client


def test_management_accepts_verified_user(
    auth0: rsa.RSAPrivateKey, management_client: TestClient
) -> None:
    response = management_client.get(
        "/management-identity", headers={"Authorization": f"Bearer {user_token(auth0)}"}
    )
    assert response.status_code == 200
    assert response.json() == {"user": "auth0|alice"}


@pytest.mark.parametrize(
    "claims",
    [
        {"exp": 1},
        {"iss": "https://other-tenant.example/"},
        {"aud": "another-api"},
        {"sub": ""},
        {"sub": "client-id@clients"},
        {"gty": "client-credentials"},
        {"sub_profile": "ai_agent"},
    ],
)
def test_management_rejects_invalid_claims(
    auth0: rsa.RSAPrivateKey, management_client: TestClient, claims: dict[str, object]
) -> None:
    response = management_client.get(
        "/management-identity",
        headers={"Authorization": f"Bearer {user_token(auth0, claims)}"},
    )
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_management_rejects_missing_token_and_wrong_signature(
    auth0: rsa.RSAPrivateKey, management_client: TestClient
) -> None:
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    wrong_tokens = [
        user_token(other_key),
        user_token("test-only" * 4, algorithm="HS256"),
        f"ff_{uuid4()}." + "a" * 43,
    ]
    for token in wrong_tokens:
        response = management_client.get(
            "/management-identity", headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 401
    response = management_client.get(
        "/management-identity", headers={"X-User-ID": "auth0|alice"}
    )
    assert response.status_code == 401


class JwksEndpoint:
    """Stands in for the issuer's JWKS URL at the urllib layer.

    PyJWKClient's own fetch, JSON parsing, JWK set cache and refresh cooldown all
    run. ``response`` is a JSON-serializable payload, raw bytes, or an exception.
    """

    def __init__(self) -> None:
        self.fetches = 0
        self.now = 1_000.0
        self.response: object = URLError("no key set configured for this test")

    @staticmethod
    def key_set(*keys: tuple[str, rsa.RSAPrivateKey], use: str = "sig") -> object:
        return {
            "keys": [
                {
                    **RSAAlgorithm.to_jwk(key.public_key(), as_dict=True),
                    "kid": kid,
                    "alg": "RS256",
                    "use": use,
                }
                for kid, key in keys
            ]
        }

    def open(self, request: Any, *args: Any, **kwargs: Any) -> io.BytesIO:
        assert request.full_url == f"{ISSUER}.well-known/jwks.json"
        self.fetches += 1
        if isinstance(self.response, Exception):
            raise self.response
        if isinstance(self.response, bytes):
            return io.BytesIO(self.response)
        return io.BytesIO(json.dumps(self.response).encode())

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def jwks_http(
    monkeypatch: pytest.MonkeyPatch, management_client: TestClient
) -> Iterator[JwksEndpoint]:
    endpoint = JwksEndpoint()
    monkeypatch.setenv("AUTH0_ISSUER", ISSUER)
    monkeypatch.setenv("AUTH0_AUDIENCE", AUDIENCE)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", endpoint.open)
    clock = SimpleNamespace(monotonic=endpoint.monotonic)
    for module in (jwt.jwks_client, jwt.jwk_set_cache, jwt.api_jwk):
        # raising=False: a PyJWT without the cooldown fails the fetch-count
        # assertions instead of erroring in this fixture.
        monkeypatch.setattr(module, "time", clock, raising=False)
    management_jwks.cache_clear()
    yield endpoint
    management_jwks.cache_clear()


def management_status(client: TestClient, token: str | None) -> int:
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    return client.get("/management-identity", headers=headers).status_code


def test_jwks_cache_and_refresh_cooldown(
    jwks_http: JwksEndpoint, management_client: TestClient
) -> None:
    key = rsa.generate_private_key(65537, 2048)
    jwks_http.response = jwks_http.key_set(("local", key))

    for _ in range(10):
        assert management_status(management_client, user_token(key)) == 200
    assert jwks_http.fetches == 1  # cached JWK set

    forged = [user_token(key, kid=f"forged-{n}") for n in range(25)]
    assert {management_status(management_client, t) for t in forged} == {401}
    assert jwks_http.fetches == 1  # inside the cooldown: no refresh

    jwks_http.now += 31
    assert {management_status(management_client, t) for t in forged} == {401}
    assert jwks_http.fetches == 2  # one refresh per cooldown window

    rotated = rsa.generate_private_key(65537, 2048)
    jwks_http.response = jwks_http.key_set(("local", key), ("rotated", rotated))
    rotated_token = user_token(rotated, kid="rotated")
    assert management_status(management_client, rotated_token) == 401
    jwks_http.now += 31
    assert management_status(management_client, rotated_token) == 200
    assert jwks_http.fetches == 3  # rotated key picked up after the cooldown

    jwks_http.now += 301
    assert management_status(management_client, user_token(key)) == 200
    assert jwks_http.fetches == 4  # cached set expired after its lifespan


@pytest.mark.parametrize(
    "claims,expected",
    [
        ({"exp": -20}, 200),
        ({"exp": -40}, 401),
        ({"nbf": 20}, 200),
        ({"nbf": 40}, 401),
        ({"iat": 20}, 200),
        ({"iat": 40}, 401),
    ],
    ids=[
        "expired-20s",
        "expired-40s",
        "nbf-in-20s",
        "nbf-in-40s",
        "iat-in-20s",
        "iat-in-40s",
    ],
)
def test_clock_skew_tolerance(
    jwks_http: JwksEndpoint,
    management_client: TestClient,
    claims: dict[str, int],
    expected: int,
) -> None:
    key = rsa.generate_private_key(65537, 2048)
    jwks_http.response = jwks_http.key_set(("local", key))
    offset: dict[str, object] = {
        name: int(time()) + seconds for name, seconds in claims.items()
    }
    assert management_status(management_client, user_token(key, offset)) == expected


@pytest.mark.parametrize(
    "response",
    [
        URLError("connection refused"),
        TimeoutError("timed out"),
        HTTPError(f"{ISSUER}.well-known/jwks.json", 503, "down", Message(), None),
        b"<html>maintenance</html>",
        ["not", "an", "object"],
        {"keys": []},
        {"keys": [{"kty": "RSA", "kid": "local", "n": "AQAB", "e": "?"}]},
        "encryption-only",
    ],
    ids=[
        "unreachable",
        "timeout",
        "http-503",
        "non-json",
        "json-not-object",
        "empty-key-set",
        "unusable-key",
        "no-signing-keys",
    ],
)
def test_unusable_signing_keys_fail_closed_with_503(
    jwks_http: JwksEndpoint, management_client: TestClient, response: object
) -> None:
    key = rsa.generate_private_key(65537, 2048)
    if response == "encryption-only":
        response = jwks_http.key_set(("local", key), use="enc")
    jwks_http.response = response

    assert management_status(management_client, user_token(key)) == 503
    # Credentials are checked first, so a missing token never reaches the provider.
    fetches = jwks_http.fetches
    assert management_status(management_client, None) == 401
    assert jwks_http.fetches == fetches


def test_unknown_key_id_in_usable_set_is_401_and_outage_on_refresh_is_503(
    jwks_http: JwksEndpoint, management_client: TestClient
) -> None:
    key = rsa.generate_private_key(65537, 2048)
    jwks_http.response = jwks_http.key_set(("local", key))
    unknown = user_token(key, kid="unknown")

    assert management_status(management_client, unknown) == 401
    assert management_status(management_client, user_token(key, kid="local")) == 200

    jwks_http.response = URLError("connection refused")
    # Cached key set still verifies known keys during a provider outage.
    assert management_status(management_client, user_token(key)) == 200
    # Inside the cooldown no refresh is attempted, so the cached set decides.
    assert management_status(management_client, unknown) == 401
    # A refresh is needed for the unknown key ID and the provider is down.
    jwks_http.now += 31
    assert management_status(management_client, unknown) == 503


@pytest.fixture(scope="module")
def engine() -> Iterator[Engine]:
    with PostgresContainer("postgres:17-alpine", driver="psycopg") as postgres:
        engine = create_engine(postgres.get_connection_url(), hide_parameters=True)
        try:
            config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
            with engine.connect() as connection:
                config.attributes["connection"] = connection
                command.upgrade(config, "head")
            yield engine
        finally:
            engine.dispose()


@pytest.fixture
def test_app(engine: Engine) -> FastAPI:
    test_app = FastAPI()
    test_app.include_router(router)

    @test_app.get("/test-ingestion-authorization")
    def ingestion_authorization(
        project_id: Annotated[UUID, Depends(require_ingestion_project)],
    ) -> dict[str, UUID]:
        return {"project_id": project_id}

    def session_override() -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    test_app.dependency_overrides[get_session] = session_override
    test_app.dependency_overrides[require_management_user] = lambda: "alice"
    return test_app


@pytest.fixture
def client(test_app: FastAPI) -> Iterator[TestClient]:
    with TestClient(test_app) as client:
        yield client


def create_project(client: TestClient) -> str:
    response = client.post("/v1/projects", json={"name": "Demo", "retention_days": 30})
    assert response.status_code == 201
    assert response.json()["capture_policy"] == "metadata-only"
    return str(response.json()["id"])


@pytest.mark.parametrize(
    "issuer,audience", [("", AUDIENCE), (ISSUER, ""), ("http://issuer/", AUDIENCE)]
)
def test_management_fails_closed_without_configuration(
    monkeypatch: pytest.MonkeyPatch, issuer: str, audience: str
) -> None:
    monkeypatch.setenv("AUTH0_ISSUER", issuer)
    monkeypatch.setenv("AUTH0_AUDIENCE", audience)
    url = f"/v1/projects/{uuid4()}/api-keys"
    headers = {"X-User-ID": "alice", "Authorization": "Bearer unverified"}
    with TestClient(app) as client:
        responses = (
            client.post(
                "/v1/projects",
                json={"name": "Demo", "retention_days": 30},
                headers=headers,
            ),
            client.post(url, headers=headers),
            client.delete(f"{url}/{uuid4()}", headers=headers),
        )
    assert [response.status_code for response in responses] == [503, 503, 503]


def test_key_is_disclosed_once_and_only_hash_is_stored(
    client: TestClient, engine: Engine
) -> None:
    project_id = create_project(client)
    url = f"/v1/projects/{project_id}/api-keys"
    created = client.post(url)
    assert created.status_code == 201
    assert created.headers["cache-control"] == "no-store"
    data = created.json()
    assert set(data) == {"id", "project_id", "prefix", "created_at", "api_key"}
    token = data["api_key"]
    public_id, secret = token.split(".")
    assert public_id == f"ff_{data['id']}"
    assert len(secret) == 43

    with Session(engine) as session:
        project = session.get_one(Project, UUID(project_id))
        assert project.owner_user_id == "alice"
        stored = session.get_one(ApiKey, UUID(data["id"]))
        assert stored.prefix == data["prefix"] == public_id[:11]
        assert stored.revoked_at is None
        assert stored.key_hash.startswith("$argon2id$")
        assert stored.key_hash not in created.text
        assert PasswordHasher().verify(stored.key_hash, secret)

    next_key = client.post(url)
    assert next_key.status_code == 201
    assert token not in next_key.text
    assert next_key.json()["api_key"] != token
    revoked = client.delete(f"{url}/{data['id']}")
    assert revoked.status_code == 204
    assert revoked.content == b""


def test_validator_rejects_revoked_key_on_next_request(
    client: TestClient, engine: Engine
) -> None:
    project_id = create_project(client)
    url = f"/v1/projects/{project_id}/api-keys"
    created = client.post(url)
    assert created.status_code == 201
    data = created.json()
    token = data["api_key"]
    authorization_url = "/test-ingestion-authorization"
    headers = {"Authorization": f"Bearer {token}"}

    accepted = client.get(authorization_url, headers=headers)
    assert accepted.status_code == 200
    assert accepted.json() == {"project_id": project_id}

    public_id, secret = token.split(".")
    wrong_secret = ("A" if secret[0] != "A" else "B") + secret[1:]
    for invalid_token in (
        "malformed",
        f"{public_id}.{wrong_secret}",
        f"ff_{uuid4()}.{secret}",
    ):
        rejected = client.get(
            authorization_url, headers={"Authorization": f"Bearer {invalid_token}"}
        )
        assert rejected.status_code == 401
        assert rejected.headers["www-authenticate"] == "Bearer"
    assert client.get(authorization_url).status_code == 401

    key_url = f"{url}/{data['id']}"
    assert client.delete(key_url).status_code == 204
    revoked_at = monotonic()
    assert client.get(authorization_url, headers=headers).status_code == 401
    assert monotonic() - revoked_at < 60

    with Session(engine) as session:
        persisted = session.get_one(ApiKey, UUID(data["id"])).revoked_at
        assert persisted is not None
    assert client.delete(key_url).status_code == 204
    with Session(engine) as session:
        assert session.get_one(ApiKey, UUID(data["id"])).revoked_at == persisted


def test_cross_project_key_operations_return_not_found(
    client: TestClient, engine: Engine, test_app: FastAPI, auth0: rsa.RSAPrivateKey
) -> None:
    del test_app.dependency_overrides[require_management_user]
    alice_token = user_token(auth0)
    client.headers["Authorization"] = f"Bearer {alice_token}"
    alice_project = create_project(client)
    other_alice_project = create_project(client)
    bob_token = user_token(auth0, {"sub": "auth0|bob"})
    client.headers["Authorization"] = f"Bearer {bob_token}"
    bob_project = create_project(client)
    bob_url = f"/v1/projects/{bob_project}/api-keys"
    bob_key = client.post(bob_url)
    assert bob_key.status_code == 201
    bob_key_id = bob_key.json()["id"]

    client.headers["Authorization"] = f"Bearer {alice_token}"
    alice_url = f"/v1/projects/{alice_project}/api-keys"
    alice_key = client.post(alice_url)
    assert alice_key.status_code == 201
    alice_key_id = alice_key.json()["id"]

    denied = (
        client.post(bob_url),
        client.delete(f"{bob_url}/{bob_key_id}"),
        client.delete(f"{alice_url}/{bob_key_id}"),
        client.delete(f"/v1/projects/{other_alice_project}/api-keys/{alice_key_id}"),
    )
    for response in denied:
        assert response.status_code == 404
        assert response.json() == {"detail": "Not found"}

    with Session(engine) as session:
        assert (
            session.get_one(Project, UUID(alice_project)).owner_user_id == "auth0|alice"
        )
        for key_id in (alice_key_id, bob_key_id):
            assert session.get_one(ApiKey, UUID(key_id)).revoked_at is None


def test_debug_logs_exclude_key_material(
    client: TestClient,
    engine: Engine,
    test_app: FastAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Without hide_parameters, so the column type alone must keep the hash out of
    # logged parameters as well as logged result rows.
    unhidden = create_engine(engine.url, hide_parameters=False)

    def session_override() -> Iterator[Session]:
        with Session(unhidden) as session:
            yield session

    test_app.dependency_overrides[get_session] = session_override
    caplog.set_level(logging.DEBUG)
    # SQLAlchemy defaults its logger to WARN; enable it as an operator would.
    caplog.set_level(logging.DEBUG, logger="sqlalchemy.engine")
    try:
        project_id = create_project(client)
        url = f"/v1/projects/{project_id}/api-keys"
        created = client.post(url)
        assert created.status_code == 201
        data = created.json()
        token = data["api_key"]
        public_id, secret = token.split(".")
        authorization_url = "/test-ingestion-authorization"
        wrong_secret = ("A" if secret[0] != "A" else "B") + secret[1:]
        for bearer, expected in (
            (token, 200),
            (f"{public_id}.{wrong_secret}", 401),
        ):
            response = client.get(
                authorization_url, headers={"Authorization": f"Bearer {bearer}"}
            )
            assert response.status_code == expected
        assert client.delete(f"{url}/{data['id']}").status_code == 204
        revoked = client.get(
            authorization_url, headers={"Authorization": f"Bearer {token}"}
        )
        assert revoked.status_code == 401
    finally:
        unhidden.dispose()

    with Session(engine) as session:
        key_hash = str(session.get_one(ApiKey, UUID(data["id"])).key_hash)

    logs = caplog.text
    # The capture must have seen the key's INSERT parameters and SELECT rows.
    assert "INSERT INTO api_keys" in logs
    assert "SELECT api_keys.project_id, api_keys.key_hash" in logs
    assert "'key_hash': '<redacted>'" in logs  # INSERT parameters
    assert "Row (UUID(" in logs and "), '<redacted>')" in logs  # SELECT rows
    for material in (token, secret, key_hash, "$argon2"):
        assert material not in logs
