import logging
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from traceback import format_exception
from unittest.mock import Mock
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, make_url, text
from sqlalchemy.exc import OperationalError

from careeros_matching.adapters.http import Settings, create_app
from careeros_matching.adapters.postgresql.engine import create_database_engine
from careeros_matching.adapters.postgresql.migrations.runner import SqlMigrations
from careeros_matching.adapters.postgresql.store import SqlRecommendationStore
from careeros_matching.application.scoring import Actor


@pytest.fixture(params=["sqlite", "postgresql"])
def engine(request: pytest.FixtureRequest, tmp_path: object) -> Iterator[Engine]:
    if request.param == "postgresql":
        url = os.environ.get("TEST_MATCHING_DATABASE_URL")
        if url is None:
            pytest.skip("dedicated PostgreSQL test database unavailable")
        if make_url(url).database != "careeros_matching_test":
            pytest.fail("the migration test requires a dedicated careeros_matching_test database")
    else:
        url = f"sqlite:///{tmp_path}/recommendations.db"
    instance = create_engine(url)
    try:
        yield instance
    finally:
        instance.dispose()


def test_engine_omits_bind_values_from_sql_logs(caplog: pytest.LogCaptureFixture) -> None:
    marker = "synthetic-private-value"
    engine = create_database_engine("sqlite+pysqlite:///:memory:")
    try:
        with (
            caplog.at_level(logging.INFO, logger="sqlalchemy.engine"),
            engine.connect() as connection,
        ):
            assert (
                connection.execute(text("SELECT :value"), {"value": marker}).scalar_one() == marker
            )

        assert "SELECT ?" in caplog.text
        assert marker not in caplog.text
    finally:
        engine.dispose()


def test_migration_head_upgrade_replay_and_downgrade(engine: Engine) -> None:
    migrations = SqlMigrations(engine)
    migrations.apply_pending()
    migrations.apply_pending()
    assert migrations.verify()
    migrations.downgrade()
    assert not migrations.verify()


class IncompleteMigrations:
    applied = False

    def apply_pending(self) -> None:
        self.applied = True

    def verify(self) -> bool:
        return False


def settings() -> Settings:
    return Settings(
        oidc_issuer="https://id.example.invalid",
        oidc_audience="matching",
        oidc_jwks_url="https://id.example.invalid/jwks",
    )


def test_startup_refuses_an_incomplete_head(engine: Engine) -> None:
    runner = IncompleteMigrations()
    app = create_app(
        settings(), recommendation_store=SqlRecommendationStore(engine), migration_runner=runner
    )
    with pytest.raises(RuntimeError, match="expected head"), TestClient(app):
        pytest.fail("startup accepted an incomplete migration")
    assert runner.applied


class Identity:
    def verify(self, token: str) -> Actor:
        scopes = {
            "synthetic-projector": ("matching:recommendations:write",),
            "synthetic-reader": ("matching:recommendations:read",),
        }.get(token, ())
        return Actor(account_id=UUID(int=1), tenant_id=UUID(int=2), scopes=scopes)


def test_recommendation_read_redacts_persistence_failure(caplog: pytest.LogCaptureFixture) -> None:
    markers = ("synthetic-statement", "synthetic-parameter", "synthetic-driver-detail")
    failure = OperationalError(markers[0], {"value": markers[1]}, RuntimeError(markers[2]))
    store = Mock()
    store.transaction.side_effect = failure
    app = create_app(settings(), Identity(), recommendation_store=store, migration_runner=Mock())
    correlation_id = str(UUID(int=7))
    with TestClient(app) as api:
        response = api.get(
            "/v1/recommendations",
            headers={
                "Authorization": "Bearer synthetic-reader",
                "X-Correlation-ID": correlation_id,
            },
        )
        schema = api.get("/openapi.json").json()

    response_docs = schema["paths"]["/v1/recommendations"]["get"]["responses"]["503"]
    assert "application/problem+json" in response_docs["content"]
    assert (
        "correlationId"
        in response_docs["content"]["application/problem+json"]["schema"]["properties"]
    )

    assert response.status_code == 503
    assert response.headers["content-type"] == "application/problem+json"
    assert response.headers["x-correlation-id"] == correlation_id
    assert response.json()["correlationId"] == correlation_id
    assert response.json()["code"] == "PERSISTENCE_UNAVAILABLE"
    assert "persistence_failure" in caplog.text
    assert correlation_id in caplog.text
    for marker in markers:
        assert marker not in response.text
        assert marker not in caplog.text


def test_startup_redacts_persistence_failure() -> None:
    migrations = Mock()
    migrations.apply_pending.side_effect = OperationalError(
        "synthetic-statement", {"value": "synthetic-parameter"}, RuntimeError("synthetic-driver")
    )
    app = create_app(settings(), recommendation_store=Mock(), migration_runner=migrations)
    with (
        pytest.raises(RuntimeError, match="Persistence startup failed") as raised,
        TestClient(app),
    ):
        pytest.fail("startup accepted a persistence failure")
    assert "synthetic-" not in "".join(format_exception(raised.value))


def test_concurrent_redelivery_claims_one_projection(engine: Engine) -> None:
    migrations = SqlMigrations(engine)
    app = create_app(
        settings(),
        Identity(),
        recommendation_store=SqlRecommendationStore(engine),
        migration_runner=migrations,
    )
    payload: dict[str, object] = {
        "kind": "profile",
        "eventId": str(UUID(int=3)),
        "revision": 1,
        "occurredAt": "2026-11-26T10:00:00Z",
        "profile": {
            "accountId": str(UUID(int=1)),
            "tenantId": str(UUID(int=2)),
            "snapshotId": str(UUID(int=4)),
            "confirmedFacts": [],
        },
        "criteria": {"criteriaVersionId": str(UUID(int=5)), "threshold": 70},
    }
    path = "/v1/internal/recommendation-updates"
    try:
        with TestClient(app) as api, ThreadPoolExecutor(max_workers=2) as pool:

            def send(_: int) -> str:
                result = api.post(
                    path, headers={"Authorization": "Bearer synthetic-projector"}, json=payload
                )
                assert result.status_code == 200
                return str(result.json()["outcome"])

            assert sorted(pool.map(send, range(2))) == ["applied", "duplicate"]
            assert (
                api.post(path, headers={"Authorization": "Bearer other"}, json=payload).status_code
                == 403
            )
            assert (
                api.post(
                    path,
                    headers={"Authorization": "Bearer synthetic-projector"},
                    json={**payload, "revision": 2},
                ).status_code
                == 409
            )
    finally:
        migrations.downgrade()
