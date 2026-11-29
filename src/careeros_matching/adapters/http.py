"""Versioned FastAPI matching boundary and composition root."""

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Literal, Protocol, Self
from uuid import UUID, uuid4

import httpx2
import jwt
from fastapi import FastAPI, HTTPException, Request, Response, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import OpenIdConnect
from fastapi.security.utils import get_authorization_scheme_param
from pydantic import AnyHttpUrl, Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.base import RequestResponseEndpoint

from careeros_matching.adapters.gateway import HttpRequirementGateway
from careeros_matching.adapters.postgresql.migrations.runner import SqlMigrations
from careeros_matching.adapters.postgresql.store import SqlRecommendationStore
from careeros_matching.adapters.recommendations import mount_recommendations
from careeros_matching.application.extraction import (
    ExtractionInput,
    ExtractionResponseInvalid,
    ExtractionResult,
    ExtractionUnavailable,
    ExtractRequirements,
    RequirementGateway,
)
from careeros_matching.application.recommendation import Recommendations, RecommendationStore
from careeros_matching.application.scoring import Actor, Denied, ScoreMatch, SnapshotNotFound
from careeros_matching.application.startup import MigrationRunner, StartRecommendations
from careeros_matching.domain.scoring import BaselineScorer, Contract, MatchInput, MatchResult


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", frozen=True)
    oidc_issuer: AnyHttpUrl
    oidc_audience: str = Field(min_length=1)
    oidc_jwks_url: AnyHttpUrl
    log_level: Literal["debug", "info", "warning", "error"] = "info"
    ai_gateway_url: AnyHttpUrl | None = None
    ai_gateway_token: SecretStr | None = None
    ai_gateway_timeout: float = Field(default=45, gt=0, le=240)
    matching_database_url: SecretStr | None = None

    @field_validator("oidc_issuer", "oidc_jwks_url", "ai_gateway_url")
    @classmethod
    def trusted_url(cls, url: AnyHttpUrl | None) -> AnyHttpUrl | None:
        if url is None:
            return url
        if url.username or url.password or url.query or url.fragment:
            raise ValueError("service URLs cannot include credentials, queries or fragments")
        if url.scheme != "https" and url.host not in {"localhost", "127.0.0.1", "[::1]"}:
            raise ValueError("service URLs require HTTPS outside local development")
        return url

    @model_validator(mode="after")
    def gateway_configuration(self) -> Self:
        if (self.ai_gateway_url is None) != (self.ai_gateway_token is None):
            raise ValueError("AI_GATEWAY_URL and AI_GATEWAY_TOKEN must be configured together")
        if (
            self.ai_gateway_token is not None
            and not self.ai_gateway_token.get_secret_value().strip()
        ):
            raise ValueError("AI_GATEWAY_TOKEN cannot be empty")
        return self

    @field_validator("matching_database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not value.get_secret_value().startswith("postgresql+psycopg://"):
            raise ValueError("MATCHING_DATABASE_URL must use PostgreSQL psycopg")
        return value


class Problem(Contract):
    type: str
    title: str
    status: int
    detail: str
    instance: str
    code: str
    correlation_id: UUID


class TokenVerifier(Protocol):
    def verify(self, token: str) -> Actor: ...


class OidcTokenVerifier:
    def __init__(self, jwks: jwt.PyJWKClient, issuer: str, audience: str) -> None:
        self._jwks = jwks
        self._issuer = issuer
        self._audience = audience

    def verify(self, token: str) -> Actor:
        try:
            claims = jwt.decode(
                token,
                self._jwks.get_signing_key_from_jwt(token),
                algorithms=["RS256"],
                issuer=self._issuer,
                audience=self._audience,
                options={"require": ["exp", "iat", "sub", "tenant_id"]},
            )
            scope = claims.get("scope", "")
            return Actor.model_validate(
                {
                    "account_id": claims["sub"],
                    "tenant_id": claims["tenant_id"],
                    "scopes": scope.split() if isinstance(scope, str) else [],
                }
            )
        except (jwt.PyJWTError, ValidationError):
            raise ValueError("invalid bearer token") from None


_PROBLEMS = {
    401: ("UNAUTHENTICATED", "A valid bearer token is required."),
    403: ("FORBIDDEN", "The required matching scope is missing."),
    404: ("SNAPSHOT_NOT_FOUND", "A requested snapshot is unavailable to the caller."),
    409: ("PROJECTION_CONFLICT", "The projection conflicts with an existing version or event."),
    422: ("VALIDATION_FAILED", "Invalid match input."),
    502: ("EXTRACTION_RESPONSE_INVALID", "Extraction provider response failed validation."),
    503: ("EXTRACTION_UNAVAILABLE", "Requirement extraction is temporarily unavailable."),
}


def create_app(
    settings: Settings | None = None,
    verifier: TokenVerifier | None = None,
    extractor: RequirementGateway | None = None,
    recommendation_store: RecommendationStore | None = None,
    migration_runner: MigrationRunner | None = None,
) -> FastAPI:
    config = settings or Settings()
    issuer = str(config.oidc_issuer).rstrip("/")
    token_verifier = verifier or OidcTokenVerifier(
        jwt.PyJWKClient(str(config.oidc_jwks_url), timeout=5), issuer, config.oidc_audience
    )
    oidc = OpenIdConnect(
        openIdConnectUrl=f"{issuer}/.well-known/openid-configuration", auto_error=False
    )
    scorer = BaselineScorer()
    scoring = ScoreMatch(scorer)
    upstream_client = None
    if (
        extractor is None
        and config.ai_gateway_url is not None
        and config.ai_gateway_token is not None
    ):
        upstream_client = httpx2.Client(timeout=config.ai_gateway_timeout, trust_env=False)
        extractor = HttpRequirementGateway(
            upstream_client, str(config.ai_gateway_url), config.ai_gateway_token.get_secret_value()
        )
    extraction = ExtractRequirements(extractor)
    engine = None
    if recommendation_store is None and config.matching_database_url is not None:
        engine = create_engine(
            config.matching_database_url.get_secret_value(),
            pool_pre_ping=True,
            hide_parameters=True,
        )
        recommendation_store, migration_runner = (
            SqlRecommendationStore(engine),
            SqlMigrations(engine),
        )
    if (recommendation_store is None) != (migration_runner is None):
        raise ValueError("recommendation storage requires a migration runner")
    startup = StartRecommendations(migration_runner) if migration_runner is not None else None
    recommendations = (
        Recommendations(recommendation_store, scorer, extraction)
        if recommendation_store is not None
        else None
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            if startup is not None:
                startup.execute()
            yield
        except SQLAlchemyError:
            raise RuntimeError("Persistence startup failed.") from None
        finally:
            if upstream_client is not None:
                upstream_client.close()
            if engine is not None:
                engine.dispose()

    logger = logging.getLogger("careeros.matching.http")
    logger.setLevel(config.log_level.upper())
    app = FastAPI(title="CareerOS Matching Service", version="1.3.0", lifespan=lifespan)

    @app.middleware("http")
    async def correlation(request: Request, call_next: RequestResponseEndpoint) -> Response:
        try:
            correlation_id = UUID(request.headers.get("X-Correlation-ID", ""))
        except ValueError:
            correlation_id = uuid4()
        request.state.correlation_id = correlation_id
        response = await call_next(request)
        response.headers["X-Correlation-ID"] = str(correlation_id)
        logger.info(
            json.dumps(
                {
                    "event": "request_completed",
                    "correlation_id": str(correlation_id),
                    "status": response.status_code,
                }
            )
        )
        return response

    @app.exception_handler(HTTPException)
    @app.exception_handler(RequestValidationError)
    @app.exception_handler(SQLAlchemyError)
    async def problem(request: Request, error: Exception) -> JSONResponse:
        status = error.status_code if isinstance(error, HTTPException) else 422
        code, detail = _PROBLEMS.get(
            status, ("REQUEST_FAILED", "The request could not be completed.")
        )
        if isinstance(error, SQLAlchemyError):
            status = 503
            code, detail = "PERSISTENCE_UNAVAILABLE", "The data store is temporarily unavailable."
            logger.warning(
                json.dumps(
                    {
                        "event": "persistence_failure",
                        "correlation_id": str(request.state.correlation_id),
                    }
                )
            )
        elif isinstance(error, HTTPException) and error.detail == "RECOMMENDATIONS_UNAVAILABLE":
            code, detail = "RECOMMENDATIONS_UNAVAILABLE", "Recommendation storage is unavailable."
        payload = Problem(
            type=f"urn:careeros:problem:{code.lower()}",
            title=code.replace("_", " ").title(),
            status=status,
            detail=detail,
            instance=f"urn:uuid:{uuid4()}",
            code=code,
            correlation_id=request.state.correlation_id,
        )
        return JSONResponse(
            payload.model_dump(mode="json", by_alias=True),
            status_code=status,
            media_type="application/problem+json",
            headers={"WWW-Authenticate": "Bearer"} if status == 401 else None,
        )

    @app.get("/health/live")
    def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready() -> dict[str, str]:
        return {"status": "ready"}

    def authenticate(
        token: Annotated[str | None, Security(oidc)],
    ) -> Actor:
        scheme, credentials = get_authorization_scheme_param(token or "")
        if scheme.lower() != "bearer" or not credentials:
            raise HTTPException(401)
        try:
            return token_verifier.verify(credentials)
        except ValueError:
            raise HTTPException(401) from None

    responses: dict[int | str, dict[str, object]] = {
        status: {
            "description": detail,
            "content": {"application/problem+json": {"schema": Problem.model_json_schema()}},
        }
        for status, (_, detail) in _PROBLEMS.items()
    }

    @app.post(
        "/v1/internal/matches/score",
        response_model=MatchResult,
        responses={
            status: problem
            for status, problem in responses.items()
            if status in (401, 403, 404, 422)
        },
    )
    def score(
        pair: MatchInput, actor: Annotated[Actor, Security(authenticate, scopes=["matching:score"])]
    ) -> MatchResult:
        try:
            return scoring.execute(actor, pair)
        except Denied:
            raise HTTPException(403) from None
        except SnapshotNotFound:
            raise HTTPException(404) from None

    @app.post(
        "/v1/internal/requirements/extract", response_model=ExtractionResult, responses=responses
    )
    def extract(
        command: ExtractionInput,
        request: Request,
        actor: Annotated[Actor, Security(authenticate, scopes=["matching:extract"])],
    ) -> ExtractionResult:
        try:
            return extraction.execute(actor, command, request.state.correlation_id)
        except Denied:
            raise HTTPException(403) from None
        except SnapshotNotFound:
            raise HTTPException(404) from None
        except ExtractionResponseInvalid:
            raise HTTPException(502) from None
        except ExtractionUnavailable:
            raise HTTPException(503) from None

    mount_recommendations(
        app,
        authenticate,
        recommendations,
        unavailable_response={
            "description": "Recommendation storage or extraction is temporarily unavailable.",
            "content": {
                "application/problem+json": {
                    "schema": Problem.model_json_schema(mode="serialization")
                }
            },
        },
    )
    return app
