import asyncio
import base64
import hmac
import hashlib
import json
import logging
import uuid
import ipaddress
import math
import os
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, model_validator

from .config import settings
from .database import init_db, connect
from .exchanges import registry, EXCHANGE_IDS, ExchangeRateLimitCooldown
from .scanner import scan
from .paper import open_trade, close_trade, journal, account
from .risk import risk_manager
from .backtest import run_backtest
from .walk_forward import run_walk_forward_backtest
from .position_monitor import run_position_monitor, POLL_INTERVAL_SECONDS
from .metrics import position_pnl, position_risk, trading_cost_rate
from .futures import liquidation_price, margin_snapshot
from .advisor import analyze_closed_trade_history
from .ai_providers import ProviderUnavailableError, get_provider, provider_catalog
from .version import APP_VERSION
from .ml_shadow import ShadowModelError, load_artifact, run_shadow_prediction
from .vike_live import scan_vike_candidates, technical_rank_score, vike_event_key, VikeMarketDataError
from .vike_api import router as vike_research_router


@asynccontextmanager
async def lifespan(app):
    _require_dashboard_credentials()
    init_db()
    stop_monitor = asyncio.Event()
    monitor_task = asyncio.create_task(
        run_position_monitor(stop_monitor), name="paper-position-monitor"
    )
    try:
        yield
    finally:
        stop_monitor.set()
        try:
            # Do not let a slow exchange request stall application shutdown.
            await asyncio.wait_for(monitor_task, timeout=20)
        except asyncio.TimeoutError:
            monitor_task.cancel()
            await asyncio.gather(monitor_task, return_exceptions=True)
        await registry.close()


app = FastAPI(
    title=settings.app_name,
    version=APP_VERSION,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


app.include_router(vike_research_router)

logger = logging.getLogger(__name__)


def _dashboard_credentials():
    """Read dashboard credentials from process env, falling back to loaded .env settings."""
    return (
        os.getenv("DASHBOARD_USERNAME", settings.dashboard_username),
        os.getenv("DASHBOARD_PASSWORD", settings.dashboard_password),
    )


def _require_dashboard_credentials():
    username, password = _dashboard_credentials()
    if not username or not password:
        raise RuntimeError("DASHBOARD_USERNAME and DASHBOARD_PASSWORD must both be configured.")


def _load_open_positions():
    with connect() as db:
        return [dict(row) for row in db.execute(
            "SELECT * FROM trades WHERE status='OPEN' ORDER BY id DESC"
        ).fetchall()]


def _load_opportunity_signals():
    with connect() as db:
        return [dict(row) for row in db.execute(
            "SELECT * FROM signals WHERE archived_at IS NULL ORDER BY id DESC LIMIT 100"
        ).fetchall()]


def _load_risk_snapshot():
    with connect() as db:
        today_realized = float(db.execute(
            "SELECT COALESCE(SUM(pnl), 0) AS total FROM trades "
            "WHERE status='CLOSED' AND date(closed_at)=date('now')"
        ).fetchone()["total"] or 0)
        snapshot = db.execute(
            "SELECT starting_equity FROM daily_equity_snapshots WHERE trading_date=date('now')"
        ).fetchone()
        realized_all = float(db.execute(
            "SELECT COALESCE(SUM(pnl), 0) AS total FROM trades WHERE status='CLOSED'"
        ).fetchone()["total"] or 0)
    return today_realized, dict(snapshot) if snapshot else None, realized_all


@app.exception_handler(ExchangeRateLimitCooldown)
async def exchange_rate_limit_handler(request: Request, exc: ExchangeRateLimitCooldown):
    retry_after = str(max(1, int(exc.retry_after)))
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": str(exc),
            "exchange": exc.exchange_id,
            "upstream_status": exc.status_code,
            "retry_after_seconds": int(retry_after),
        },
        headers={
            "Retry-After": retry_after,
            "X-Exchange-RateLimit-Status": str(exc.status_code),
        },
    )


# Process-local rolling-window counters. Render currently runs one service
# instance for this deployment. Use a shared Redis/Key Value store before
# increasing the instance count so every instance enforces the same limit.
_AUTH_FAILURES: dict[str, deque[float]] = {}
_AUTH_FAILURE_BUCKET_LIMIT = 4096


def _auth_client_ip(request: Request) -> str:
    # Render is fronted by Cloudflare. Only trust Cloudflare's client-IP header
    # when its per-request Ray header is also present; ignore raw X-Forwarded-For
    # because clients can supply that header themselves.
    forwarded_ip = request.headers.get("cf-connecting-ip", "").strip()
    if request.headers.get("cf-ray") and forwarded_ip:
        try:
            return ipaddress.ip_address(forwarded_ip).compressed
        except ValueError:
            pass
    return request.client.host if request.client else "unknown"


def _prune_auth_failures(now: float) -> None:
    cutoff = now - float(settings.auth_rate_limit_window_seconds)
    for client_ip, attempts in list(_AUTH_FAILURES.items()):
        while attempts and attempts[0] <= cutoff:
            attempts.popleft()
        if not attempts:
            _AUTH_FAILURES.pop(client_ip, None)
    if len(_AUTH_FAILURES) > _AUTH_FAILURE_BUCKET_LIMIT:
        oldest = sorted(
            _AUTH_FAILURES.items(),
            key=lambda item: item[1][0] if item[1] else now,
        )
        for client_ip, _ in oldest[:len(_AUTH_FAILURES) - _AUTH_FAILURE_BUCKET_LIMIT]:
            _AUTH_FAILURES.pop(client_ip, None)


def _auth_retry_after(client_ip: str, now: float) -> int:
    _prune_auth_failures(now)
    attempts = _AUTH_FAILURES.get(client_ip)
    maximum = int(settings.auth_rate_limit_max_attempts)
    if not attempts or len(attempts) < maximum:
        return 0
    remaining = float(settings.auth_rate_limit_window_seconds) - (now - attempts[0])
    return max(1, int(math.ceil(remaining)))


def _record_auth_failure(client_ip: str, now: float) -> int:
    _prune_auth_failures(now)
    attempts = _AUTH_FAILURES.setdefault(client_ip, deque())
    attempts.append(now)
    return _auth_retry_after(client_ip, now)


@app.middleware("http")
async def dashboard_auth_and_security_headers(request: Request, call_next):
    # Health checks stay public. The external scheduler may use a separate,
    # narrowly scoped token for only the durable Vike cycle-start POST.
    cron_token = os.getenv("VIKE_CRON_TRIGGER_TOKEN", "")
    is_cron_trigger = (
        request.method == "POST"
        and request.url.path == "/api/vike/research/cycle"
        and bool(cron_token)
    )
    cron_header = request.headers.get("x-vike-cron-token", "")
    cron_token_valid = (
        is_cron_trigger
        and bool(cron_header)
        and hmac.compare_digest(cron_header.encode("utf-8"), cron_token.encode("utf-8"))
    )

    if request.url.path not in ("/api/health", "/api/ready") and not cron_token_valid:
        username, password = _dashboard_credentials()
        if not username or not password:
            return JSONResponse(
                {"detail": "Dashboard credentials are not configured."},
                status_code=503,
            )

        client_ip = _auth_client_ip(request)
        retry_after = _auth_retry_after(client_ip, time.monotonic())
        if retry_after:
            return JSONResponse(
                {"detail": "Too many failed authentication attempts. Try again later."},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )

        header = request.headers.get("authorization", "")
        supplied_user = supplied_password = ""
        if header.startswith("Basic "):
            try:
                decoded = base64.b64decode(header[6:], validate=True).decode("utf-8")
                supplied_user, supplied_password = decoded.split(":", 1)
            except (ValueError, UnicodeDecodeError):
                pass

        # compare_digest accepts bytes for non-ASCII values. Comparing str values
        # containing non-ASCII characters raises TypeError in Python.
        valid_user = hmac.compare_digest(
            supplied_user.encode("utf-8"), username.encode("utf-8")
        )
        valid_password = hmac.compare_digest(
            supplied_password.encode("utf-8"), password.encode("utf-8")
        )
        if not (valid_user and valid_password):
            retry_after = _record_auth_failure(client_ip, time.monotonic())
            headers = {"WWW-Authenticate": 'Basic realm="AI Crypto Trader"'}
            status_code = 401
            detail = "Authentication required."
            if retry_after:
                status_code = 429
                detail = "Too many failed authentication attempts. Try again later."
                headers["Retry-After"] = str(retry_after)
            return JSONResponse({"detail": detail}, status_code=status_code, headers=headers)

        _AUTH_FAILURES.pop(client_ip, None)

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    return response


class PaperOpen(BaseModel):
    exchange: str = settings.default_exchange
    symbol: str = Field(min_length=3, max_length=30)
    market_type: str = "spot"
    side: str
    entry: float = Field(gt=0, allow_inf_nan=False)
    stop: float = Field(gt=0, allow_inf_nan=False)
    target: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    leverage: float = Field(default=1.0, ge=1, allow_inf_nan=False)
    funding_rate: float | None = Field(default=None, ge=-0.02, le=0.02, allow_inf_nan=False)
    funding_interval_hours: float | None = Field(default=None, gt=0, le=24, allow_inf_nan=False)
    maintenance_margin_rate: float | None = Field(default=None, gt=0, lt=0.2, allow_inf_nan=False)
    liquidation_fee_rate: float | None = Field(default=None, ge=0, lt=0.05, allow_inf_nan=False)
    signal_id: int | None = None

    @model_validator(mode="after")
    def validate_trade(self):
        if self.exchange not in EXCHANGE_IDS:
            raise ValueError("Unsupported exchange")
        if self.market_type not in ("spot", "futures"):
            raise ValueError("market_type must be spot or futures")
        if self.side not in ("LONG", "SHORT"):
            raise ValueError("side must be LONG or SHORT")
        if self.market_type == "spot" and self.side == "SHORT":
            raise ValueError("SHORT paper positions are not supported for spot markets")
        if self.market_type == "spot" and self.leverage != 1.0:
            raise ValueError("Spot paper positions do not support leverage")
        if self.market_type == "futures" and self.leverage > settings.max_futures_leverage:
            raise ValueError("Requested leverage exceeds MAX_FUTURES_LEVERAGE")
        if self.side == "LONG" and self.stop >= self.entry:
            raise ValueError("LONG stop must be below entry")
        if self.side == "SHORT" and self.stop <= self.entry:
            raise ValueError("SHORT stop must be above entry")
        if self.target is not None:
            if self.side == "LONG" and self.target <= self.entry:
                raise ValueError("LONG target must be above entry")
            if self.side == "SHORT" and self.target >= self.entry:
                raise ValueError("SHORT target must be below entry")
        return self


class PaperClose(BaseModel):
    exit_price: float = Field(gt=0, allow_inf_nan=False)


class MLShadowPredictionRequest(BaseModel):
    symbol: str = Field(min_length=6, max_length=12)
    side: str
    timeframe: str
    market_scope: str
    signal_time_ms: int = Field(strict=True)
    feature_available_time_ms: int = Field(strict=True)
    htf_1h_close_time_ms: int = Field(strict=True)
    htf_4h_close_time_ms: int = Field(strict=True)
    raw_features: dict[str, float]
    event_key: str = Field(min_length=16, max_length=128)

    @model_validator(mode="after")
    def validate_shadow_request(self):
        if self.side not in ("LONG", "SHORT"):
            raise ValueError("side must be LONG or SHORT")
        if self.timeframe != "15m":
            raise ValueError("Vike shadow model requires 15m events")
        if self.market_scope != "BINANCE_USDM_PERPETUAL":
            raise ValueError(
                "SCOPE_MISMATCH: this reviewed Logistic Regression artifact is "
                "Binance USD-M only; Bybit requires an independently trained and validated artifact."
            )
        if not self.raw_features:
            raise ValueError("raw_features are required")
        return self


@app.get("/api/health")
def health():
    """Liveness only: confirms the web process can answer HTTP requests."""
    return {"status": "ok", "version": APP_VERSION, "mode": "paper-only"}


@app.get("/api/ready")
def readiness():
    """Readiness check: verify PostgreSQL/SQLite connectivity and required schema."""
    try:
        with connect() as db:
            for table in ("signals", "trades", "daily_equity_snapshots", "ml_shadow_predictions", "vike_shadow_observations"):
                db.execute(f"SELECT 1 FROM {table} LIMIT 0")
    except Exception:
        # Do not disclose connection strings, hostnames, or database error details.
        return JSONResponse(
            {"status": "not_ready", "database": "unavailable"},
            status_code=503,
        )
    return {"status": "ready", "database": "ok", "version": APP_VERSION}


@app.get("/api/ml-shadow/status")
def ml_shadow_status(market_scope: str = "BYBIT_LINEAR_PERPETUAL"):
    """Read-only diagnostic status; never enables inference or changes trade decisions."""
    from .ml_shadow_diagnostics import diagnose_shadow_readiness

    artifact_path = settings.ml_shadow_model_path or None
    base64_artifact = os.getenv("ML_SHADOW_MODEL_JSON_BASE64", "").strip()
    configured = bool(artifact_path or base64_artifact)
    artifact = None
    artifact_error = None
    if configured:
        try:
            artifact, _ = load_artifact(artifact_path)
        except ShadowModelError as exc:
            artifact_error = str(exc)

    diagnostic = diagnose_shadow_readiness(
        enabled=bool(settings.ml_shadow_mode_enabled),
        artifact_configured=configured,
        artifact=artifact,
        artifact_error=artifact_error,
        requested_market_scope=market_scope,
    )
    return {
        **diagnostic,
        "enabled": bool(settings.ml_shadow_mode_enabled),
        "artifact_configured": configured,
        "artifact_valid": artifact is not None,
        "model_version": artifact.get("model_version") if artifact else None,
        "mode": "diagnostic_only",
        "trade_decision_changed": False,
    }


@app.get("/api/ml-shadow/predictions")
def ml_shadow_predictions(limit: int = 100, offset: int = 0):
    """Read-only audit view of diagnostic predictions."""
    if limit < 1 or limit > 500 or offset < 0 or offset > 1_000_000:
        raise HTTPException(400, "limit must be 1..500 and offset must be non-negative")
    with connect() as db:
        rows = db.execute(
            "SELECT id,created_at,event_key,model_version,artifact_sha256,symbol,side,timeframe,"
            "signal_time_ms,probability,features_sha256,payload "
            "FROM ml_shadow_predictions ORDER BY id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        try:
            item["prediction"] = json.loads(item.pop("payload"))
        except (TypeError, json.JSONDecodeError):
            item["prediction"] = None
        items.append(item)
    return {"items": items, "limit": limit, "offset": offset}


@app.post("/api/ml-shadow/predict")
def ml_shadow_predict(body: MLShadowPredictionRequest):
    """Record one diagnostic prediction; never invokes paper-trade or order code."""
    if not settings.ml_shadow_mode_enabled:
        raise HTTPException(409, "ML Shadow Mode is disabled.")
    artifact_path = settings.ml_shadow_model_path or None
    if not (artifact_path or os.getenv("ML_SHADOW_MODEL_JSON_BASE64", "").strip()):
        raise HTTPException(503, "ML shadow model artifact is not configured.")
    try:
        result = run_shadow_prediction(body.model_dump(), artifact_path)
    except ShadowModelError as exc:
        message = str(exc)
        status_code = 503 if ("missing" in message or "not configured" in message) else 422
        raise HTTPException(status_code=status_code, detail=message)
    # A direct API prediction must be attached to an existing, identity-matching
    # Opportunity. It may not create orphan predictions or infer an event identity.
    from .vike_research import ensure_research_schema
    ensure_research_schema()
    candidate_identity = {
        "symbol": result["symbol"],
        "side": result["side"],
        "timeframe": result["timeframe"],
        "signal_time_ms": result["signal_time_ms"],
        "source_exchange": "binance_usdm",
        "market_scope": body.market_scope,
    }
    expected_event_key = vike_event_key(candidate_identity)
    if not hmac.compare_digest(body.event_key, expected_event_key):
        raise HTTPException(422, "event_key does not match the prediction identity.")
    features_json = json.dumps(result["features"], sort_keys=True, separators=(",", ":"), allow_nan=False)
    features_sha256 = hashlib.sha256(features_json.encode("utf-8")).hexdigest()
    result["event_key"] = body.event_key
    audit_payload = json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False)
    with connect() as db:
        parent = db.execute(
            "SELECT event_key,symbol,side,timeframe,signal_time_ms,source_exchange,market_scope "
            "FROM vike_opportunity_events WHERE event_key=?",
            (body.event_key,),
        ).fetchone()
        if parent is None:
            raise HTTPException(409, "event_key has no persisted Vike Opportunity parent.")
        parent = dict(parent)
        if any((
            parent["symbol"] != result["symbol"],
            parent["side"] != result["side"],
            parent["timeframe"] != result["timeframe"],
            int(parent["signal_time_ms"]) != int(result["signal_time_ms"]),
            str(parent["source_exchange"]).lower() != "binance_usdm",
            str(parent["market_scope"]).upper() != body.market_scope,
        )):
            raise HTTPException(409, "event_key parent identity or market scope does not match prediction.")
        cursor = db.execute(
            "INSERT INTO ml_shadow_predictions(model_version,artifact_sha256,symbol,side,timeframe,"
            "signal_time_ms,probability,features_sha256,payload,event_key) "
            "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING RETURNING id",
            (result["model_version"], result["artifact_sha256"], result["symbol"], result["side"],
             result["timeframe"], result["signal_time_ms"], result["probability"],
             features_sha256, audit_payload, body.event_key),
        )
        inserted = cursor.fetchone()
        if inserted is None:
            raise HTTPException(409, "A prediction for this event and model already exists.")
        prediction_id = inserted["id"]
    return {**result, "prediction_id": prediction_id, "features_sha256": features_sha256}


@app.get("/api/exchanges")
def exchanges():
    return {
        "exchanges": list(EXCHANGE_IDS),
        "default_exchange": settings.default_exchange,
        "connection": "public market data only",
    }


@app.get("/api/instruments/{exchange}/{symbol:path}")
async def instrument(exchange, symbol, market_type="spot"):
    if exchange not in EXCHANGE_IDS:
        raise HTTPException(400, "Unsupported exchange")
    if market_type not in ("spot", "futures"):
        raise HTTPException(400, "market_type must be spot or futures")
    try:
        return await registry.market_spec(exchange, symbol, market_type)
    except ExchangeRateLimitCooldown:
        raise
    except Exception as exc:
        raise HTTPException(400, f"Unable to resolve exchange instrument: {exc}")


def _ticker_age_seconds(ticker):
    """Return the exchange quote age when the venue supplied a timestamp."""
    raw_timestamp = ticker.get("timestamp")
    if raw_timestamp is None:
        return None
    try:
        timestamp = float(raw_timestamp)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Exchange returned an invalid ticker timestamp") from exc
    if not math.isfinite(timestamp) or timestamp <= 0:
        raise ValueError("Exchange returned an invalid ticker timestamp")
    # CCXT timestamps are normally milliseconds, but accept epoch seconds too.
    if timestamp > 100_000_000_000:
        timestamp /= 1000.0
    return max(0.0, time.time() - timestamp)


@app.get("/api/markets/{exchange}/{symbol:path}")
async def market(exchange, symbol, market_type="spot"):
    if exchange not in EXCHANGE_IDS:
        raise HTTPException(400, "Unsupported exchange")
    if market_type not in ("spot", "futures"):
        raise HTTPException(400, "market_type must be spot or futures")
    try:
        resolved_symbol = await registry.resolve_symbol(exchange, symbol, market_type)
        ticker = await registry.ticker(exchange, resolved_symbol, market_type)
        quote_age = _ticker_age_seconds(ticker)
        max_quote_age = float(settings.position_monitor_max_price_age_seconds)
        if quote_age is not None and quote_age > max_quote_age:
            raise ValueError(
                f"Exchange quote is stale ({quote_age:.1f}s old; maximum accepted age is "
                f"{max_quote_age:.0f}s). Refresh the market data and review the setup again."
            )
        return {
            "exchange": exchange, "symbol": resolved_symbol, "market_type": market_type,
            "last": ticker.get("last"), "bid": ticker.get("bid"),
            "ask": ticker.get("ask"), "base_volume": ticker.get("baseVolume"),
            "timestamp": ticker.get("timestamp"),
            "quote_age_seconds": quote_age,
            "maximum_accepted_ticker_age_seconds": max_quote_age,
            "maximum_entry_deviation_pct": settings.paper_entry_max_deviation_pct,
        }
    except ExchangeRateLimitCooldown:
        raise
    except Exception as exc:
        raise HTTPException(502, str(exc))


@app.get("/api/candles/{exchange}/{symbol:path}")
async def market_candles(
    exchange,
    symbol,
    market_type="spot",
    timeframe="1h",
    limit: int = 80,
):
    """Return a bounded set of public OHLCV candles for the dashboard chart."""
    supported_timeframes = {
        "1m", "3m", "5m", "15m", "30m", "1h", "2h",
        "4h", "6h", "12h", "1d", "1w",
    }
    if exchange not in EXCHANGE_IDS:
        raise HTTPException(400, "Unsupported exchange")
    if market_type not in ("spot", "futures"):
        raise HTTPException(400, "market_type must be spot or futures")
    if timeframe not in supported_timeframes:
        raise HTTPException(400, "Unsupported candle timeframe")
    if limit < 20 or limit > 200:
        raise HTTPException(400, "Candle limit must be between 20 and 200")
    try:
        resolved_symbol = await registry.resolve_symbol(
            exchange, symbol, market_type
        )
        raw_candles = await registry.ohlcv(
            exchange, resolved_symbol, timeframe, limit, market_type
        )
        candles = []
        for candle in raw_candles:
            if not isinstance(candle, (list, tuple)) or len(candle) < 6:
                continue
            try:
                timestamp = int(candle[0])
                open_price, high, low, close, volume = (
                    float(value) for value in candle[1:6]
                )
            except (TypeError, ValueError, OverflowError):
                continue
            values = (open_price, high, low, close, volume)
            if not all(math.isfinite(value) for value in values):
                continue
            if min(open_price, high, low, close) <= 0 or volume < 0:
                continue
            if low > min(open_price, close) or high < max(open_price, close):
                continue
            if high < low:
                continue
            candles.append({
                "timestamp": timestamp,
                "open": open_price,
                "high": high,
                "low": low,
                "close": close,
                "volume": volume,
            })
        return {
            "exchange": exchange,
            "symbol": resolved_symbol,
            "market_type": market_type,
            "timeframe": timeframe,
            "candles": candles,
        }
    except ExchangeRateLimitCooldown:
        raise
    except Exception as exc:
        raise HTTPException(502, str(exc))


@app.get("/api/backtest")
async def backtest(
    exchange=settings.default_exchange, symbol="BTC/USDT", market_type="spot",
    timeframe="1h", limit: int = 1000,
    volume_ratio_threshold: float | None = None,
    leverage: float = 1.0,
    funding_rate: float | None = None,
    funding_interval_hours: float | None = None,
    maintenance_margin_rate: float | None = None,
    liquidation_fee_rate: float | None = None,
):
    if exchange not in EXCHANGE_IDS:
        raise HTTPException(400, "Unsupported exchange")
    if market_type not in ("spot", "futures"):
        raise HTTPException(400, "market_type must be spot or futures")
    if limit < 53 or limit > 5000:
        raise HTTPException(400, "limit must be between 53 and 5000 so 52 closed candles remain after excluding the forming candle")
    if volume_ratio_threshold is not None and (
        not math.isfinite(volume_ratio_threshold) or volume_ratio_threshold < 0
    ):
        raise HTTPException(400, "volume_ratio_threshold must be finite and non-negative")
    try:
        resolved_symbol = await registry.resolve_symbol(exchange, symbol, market_type)
        # Both Spot and Futures sizing must use the selected venue's real amount
        # precision and amount/cost limits.
        instrument = await registry.market_spec(
            exchange, resolved_symbol, market_type
        )
        candles, candle_meta = await registry.ohlcv_with_metadata(
            exchange, resolved_symbol, timeframe, limit, market_type
        )
        # The final exchange candle may still be forming; never use it for signals.
        closed_candles = candles[:-1]
        if len(closed_candles) < 52:
            return JSONResponse(status_code=422, content={
                "detail": "Exchange returned too few closed candles for a backtest.",
                "exchange": exchange,
                "symbol": resolved_symbol,
                "market_type": market_type,
                "timeframe": timeframe,
                "candle_data": candle_meta,
                "requested_candles": candle_meta["requested"],
                "received_candles": candle_meta["received"],
                "candle_shortfall": candle_meta["shortfall"],
                "usable_closed_candles": len(closed_candles),
            })
        return {
            "exchange": exchange,
            "symbol": resolved_symbol,
            "market_type": market_type,
            "timeframe": timeframe,
            "candle_data": candle_meta,
            "requested_candles": candle_meta["requested"],
            "received_candles": candle_meta["received"],
            "candle_shortfall": candle_meta["shortfall"],
            **await run_in_threadpool(
                run_backtest, closed_candles, settings.paper_starting_balance, instrument,
                volume_ratio_threshold,
                leverage=leverage,
                funding_rate=funding_rate,
                funding_interval_hours=funding_interval_hours,
                maintenance_margin_rate=maintenance_margin_rate,
                liquidation_fee_rate=liquidation_fee_rate,
            ),
        }
    except ExchangeRateLimitCooldown:
        raise
    except Exception as exc:
        raise HTTPException(400, str(exc))


_WALK_FORWARD_TIMEFRAME_MS = {
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "2h": 7_200_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}


@app.get("/api/walk-forward")
async def walk_forward(
    exchange=settings.default_exchange,
    symbol="BTC/USDT",
    market_type="spot",
    timeframe="1h",
    limit: int = 1500,
    train_bars: int = 250,
    validation_bars: int = 100,
    test_bars: int = 100,
    step_bars: int = 100,
    warmup_bars: int = 50,
    purge_bars: int = 20,
    embargo_bars: int | None = None,
    max_holding_bars: int = 20,
    window_mode: str = "rolling",
    max_folds: int = 10,
    volume_ratio_threshold: float | None = None,
    max_missing_bars: int = 0,
    leverage: float = 1.0,
    funding_rate: float | None = None,
    funding_interval_hours: float | None = None,
    maintenance_margin_rate: float | None = None,
    liquidation_fee_rate: float | None = None,
):
    """Run a chronological, paper-only walk-forward evaluation on public OHLCV."""
    if exchange not in EXCHANGE_IDS:
        raise HTTPException(400, "Unsupported exchange")
    if market_type not in ("spot", "futures"):
        raise HTTPException(400, "market_type must be spot or futures")
    if timeframe not in _WALK_FORWARD_TIMEFRAME_MS:
        raise HTTPException(400, "Unsupported timeframe")
    if limit < 53 or limit > 5000:
        raise HTTPException(400, "limit must be between 53 and 5000")
    try:
        resolved_symbol = await registry.resolve_symbol(exchange, symbol, market_type)
        instrument = await registry.market_spec(exchange, resolved_symbol, market_type)
        candles, candle_meta = await registry.ohlcv_with_metadata(
            exchange, resolved_symbol, timeframe, limit, market_type
        )
        # The final exchange candle may still be forming; exclude it completely.
        closed_candles = candles[:-1]
        if candle_meta.get("shortfall", 0) > 0:
            return JSONResponse(status_code=422, content={
                "detail": "Exchange returned fewer candles than requested; "
                          "walk-forward folds require the complete requested window.",
                "exchange": exchange,
                "symbol": resolved_symbol,
                "timeframe": timeframe,
                "candle_data": candle_meta,
            })
        result = await run_in_threadpool(
            run_walk_forward_backtest,
            closed_candles,
            train_bars=train_bars,
            validation_bars=validation_bars,
            test_bars=test_bars,
            step_bars=step_bars,
            warmup_bars=warmup_bars,
            purge_bars=purge_bars,
            embargo_bars=embargo_bars,
            max_holding_bars=max_holding_bars,
            window_mode=window_mode,
            max_folds=max_folds,
            starting_balance=settings.paper_starting_balance,
            instrument=instrument,
            volume_ratio_threshold=volume_ratio_threshold,
            expected_candle_ms=_WALK_FORWARD_TIMEFRAME_MS[timeframe],
            max_missing_bars=max_missing_bars,
            leverage=leverage,
            funding_rate=funding_rate,
            funding_interval_hours=funding_interval_hours,
            maintenance_margin_rate=maintenance_margin_rate,
            liquidation_fee_rate=liquidation_fee_rate,
        )
        return {
            "exchange": exchange,
            "symbol": resolved_symbol,
            "market_type": market_type,
            "timeframe": timeframe,
            "candle_data": candle_meta,
            "requested_candles": candle_meta["requested"],
            "received_candles": candle_meta["received"],
            "candle_shortfall": candle_meta["shortfall"],
            **result,
        }
    except ExchangeRateLimitCooldown:
        raise
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    except Exception as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/scan")
async def run_scan(exchange=settings.default_exchange, market_type="spot", symbols=None, timeframe="1h"):
    if exchange not in EXCHANGE_IDS:
        raise HTTPException(400, "Unsupported exchange")
    if market_type not in ("spot", "futures"):
        raise HTTPException(400, "market_type must be spot or futures")
    if symbols and len([s for s in symbols.split(",") if s.strip()]) > 20:
        raise HTTPException(400, "A scan can contain at most 20 symbols")
    try:
        return {"results": await scan(
            exchange, [s.strip() for s in symbols.split(",") if s.strip()] if symbols else None,
            market_type, timeframe
        )}
    except ExchangeRateLimitCooldown:
        raise
    except Exception as exc:
        raise HTTPException(400, str(exc))


async def _vike_scan_impl(
    symbols: str | None = None,
    request_id: str | None = None,
    *,
    collect: bool,
):
    request_id = request_id.strip() if isinstance(request_id, str) else ""
    if not request_id or len(request_id) > 80:
        request_id = uuid.uuid4().hex
    """Scan and technically rank live Vike events; optional model telemetry is isolated."""
    requested = [item.strip().upper().replace("/", "") for item in symbols.split(",") if item.strip()] if symbols else None
    try:
        # Collection is explicitly selected by the route wrapper. GET is read-only.
        if collect:
            candidates = await scan_vike_candidates(requested)
        else:
            candidates = await scan_vike_candidates(requested, collect=False)
        model_artifact = None
        model_state = "DISABLED"
        if settings.ml_shadow_mode_enabled:
            if not settings.ml_shadow_model_path and not os.getenv("ML_SHADOW_MODEL_JSON_BASE64", "").strip():
                model_state = "ARTIFACT_NOT_CONFIGURED"
            else:
                try:
                    model_artifact, _ = load_artifact(settings.ml_shadow_model_path or None)
                    model_state = "READY"
                except ShadowModelError:
                    model_state = "ARTIFACT_INVALID"

        ranked = []
        new_observations = 0
        model_predictions_recorded = 0
        for candidate in candidates:
            if candidate.get("status") == "DATA_UNAVAILABLE" or "raw_features" not in candidate:
                ranked.append(candidate)
                continue

            ranking = technical_rank_score(candidate)
            candidate["technical_score"] = ranking["score"]
            candidate["technical_score_components"] = ranking["components"]
            candidate["ranking_policy"] = ranking["policy"]
            candidate["model_probability"] = None
            candidate["model_version"] = None
            candidate["shadow_status"] = model_state

            prediction = None
            if model_state == "READY":
                try:
                    prediction = run_shadow_prediction(candidate, settings.ml_shadow_model_path)
                    candidate["model_probability"] = float(prediction["probability"])
                    candidate["model_version"] = prediction["model_version"]
                    candidate["shadow_status"] = "MODEL_PREDICTION_AVAILABLE"
                except ShadowModelError:
                    candidate["shadow_status"] = "MODEL_INPUT_REJECTED"

            event_key = vike_event_key(candidate)
            candidate["event_key"] = event_key
            if prediction:
                prediction["event_key"] = event_key
            # Interactive scans are read-only for linked Vike research tables.
            # Durable Opportunity -> Shadow writes belong to the research cycle,
            # where the parent event is verified before any child row is inserted.
            candidate["shadow_persistence"] = "RESEARCH_CYCLE_ONLY"
            ranked.append(candidate)

        opportunity_rows = [item for item in ranked if "technical_score" in item]
        opportunity_rows.sort(key=lambda item: (-item["technical_score"], item["symbol"], item["side"]))
        for rank, item in enumerate(opportunity_rows, 1):
            item["rank"] = rank
        other_rows = [item for item in ranked if "technical_score" not in item]
        results = opportunity_rows + other_rows
        return {
            "results": results,
            "candidate_count": len(opportunity_rows),
            "ranked_count": len(opportunity_rows),
            "new_observations": new_observations,
            "model_predictions_recorded": model_predictions_recorded,
            "model_shadow_status": model_state,
            "ranking_policy": "Transparent technical heuristic; model probability is telemetry only and never changes ranking.",
            "selection_policy": "No automatic selection or trade authorization.",
            "diagnostic_only": True,
            "trade_decision_changed": False,
            "trading_enabled": False,
        }
    except VikeMarketDataError as exc:
        logger.warning("Vike scan upstream data failure request_id=%s error_type=%s", request_id, type(exc).__name__)
        raise HTTPException(502, {"code": "VIKE_MARKET_DATA_UNAVAILABLE", "message": str(exc), "request_id": request_id})
    except ShadowModelError as exc:
        logger.warning("Vike scan shadow failure request_id=%s error_type=%s", request_id, type(exc).__name__)
        raise HTTPException(422, {"code": "VIKE_SHADOW_INPUT_ERROR", "message": str(exc), "request_id": request_id})
    except ExchangeRateLimitCooldown:
        logger.warning("Vike scan exchange cooldown request_id=%s", request_id)
        raise
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Unexpected Vike scan failure request_id=%s", request_id)
        raise HTTPException(502, {
            "code": "VIKE_SCAN_INTERNAL_ERROR",
            "message": "Vike scan failed unexpectedly; inspect server logs using request_id.",
            "request_id": request_id,
        })


@app.post("/api/vike/scan")
async def vike_ai_scan(
    symbols: str | None = None,
    request_id: str | None = Header(default=None, alias="X-Request-ID"),
):
    """Collection-backed scan retained for explicit POST callers and direct tests."""
    return await _vike_scan_impl(symbols, request_id, collect=True)


@app.get("/api/vike/scan")
async def vike_ai_scan_readonly(
    request: Request,
    symbols: str | None = None,
    request_id: str | None = Header(default=None, alias="X-Request-ID"),
):
    """Read-only scan over already-persisted canonical candles."""
    return await _vike_scan_impl(symbols, request_id, collect=False)


@app.get("/api/vike/observations")
def vike_shadow_observations(limit: int = 50, offset: int = 0):
    """Read-only journal of unique Vike opportunity observations and pending outcomes."""
    if limit < 1 or limit > 200 or offset < 0 or offset > 1_000_000:
        raise HTTPException(400, "limit must be 1..200 and offset must be non-negative")
    with connect() as db:
        rows = db.execute(
            "SELECT id,created_at,event_key,symbol,side,timeframe,signal_time_ms,technical_score,"
            "features_sha256,model_probability,model_version,artifact_sha256,observation_status,"
            "outcome_status,payload FROM vike_shadow_observations ORDER BY signal_time_ms DESC,id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        total = db.execute("SELECT COUNT(*) AS total FROM vike_shadow_observations").fetchone()["total"]
    items = []
    for row in rows:
        item = dict(row)
        try:
            item["observation"] = json.loads(item.pop("payload"))
        except (TypeError, json.JSONDecodeError):
            item["observation"] = None
        items.append(item)
    return {"items": items, "total": total, "limit": limit, "offset": offset,
            "outcome_note": "PENDING means no forward outcome has been independently measured yet."}


@app.get("/api/ai/providers")
def ai_provider_options():
    """Return safe provider availability metadata for the dashboard."""
    return provider_catalog(settings.ai_choose_best_provider)


@app.post("/api/ai/recommendations")
async def ai_recommendations(
    exchange=settings.default_exchange,
    market_type="spot",
    symbols=None,
    timeframe="1h",
    provider: str | None = None,
):
    """Scan public markets and rank candidates through the selected advisory provider."""
    selected_provider = str(provider or settings.ai_choose_best_provider).strip().lower()
    try:
        adapter = get_provider(selected_provider)
    except ProviderUnavailableError as exc:
        raise HTTPException(503, str(exc))

    scan_result = await run_scan(exchange, market_type, symbols, timeframe)
    try:
        result = await run_in_threadpool(
            adapter.recommend,
            scan_result["results"], market_type, timeframe,
        )
        result["provider"] = {
            "id": adapter.provider_id,
            "name": adapter.display_name,
            "contract_version": 1,
        }
        result["execution"] = "Advisory only; no orders are placed automatically."
        return result
    except ProviderUnavailableError as exc:
        raise HTTPException(503, str(exc))
    except Exception as exc:
        logger.exception("AI Choose Best provider failed: %s", adapter.provider_id)
        raise HTTPException(500, f"AI Choose Best provider could not rank opportunities: {exc}")


@app.get("/api/signals")
def signals(limit: int = 100, offset: int = 0):
    limit = max(1, min(limit, 500))
    offset = max(0, min(offset, 1_000_000))
    with connect() as db:
        rows = db.execute(
            "SELECT * FROM signals WHERE archived_at IS NULL ORDER BY id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        total = db.execute(
            "SELECT COUNT(*) AS total FROM signals WHERE archived_at IS NULL"
        ).fetchone()["total"]
    return {"signals": [dict(row) for row in rows], "pagination": {
        "limit": limit, "offset": offset, "total": total,
        "has_more": offset + len(rows) < total,
    }}


@app.get("/api/account")
async def get_account():
    data = await run_in_threadpool(account)
    positions_data = await get_positions()
    priced = [p for p in positions_data["positions"] if p.get("unrealized_pnl") is not None]
    missing = len(priced) != len(positions_data["positions"])
    unrealized = sum(float(p["unrealized_pnl"]) for p in priced)
    data.update({
        "unrealized_pnl": unrealized,
        "equity": float(data["starting_balance"]) + float(data["realized_pnl"]) + unrealized,
        "unpriced_open_positions": len(positions_data["positions"]) - len(priced),
        "equity_is_partial": missing,
        "unrealized_pnl_note": "Net estimate includes configured entry/exit fees and slippage; positions without live prices are excluded." if missing else "Net unrealized estimate includes configured fees and slippage; not an exchange account balance.",
    })
    return data


@app.get("/api/opportunities")
async def opportunities(limit: int = 12):
    """Latest distinct scanner setups, refreshed with current public ticker prices."""
    rows = await run_in_threadpool(_load_opportunity_signals)
    latest = []
    seen = set()
    for row in rows:
        key = (row["exchange"], row["symbol"], row["market_type"], row["timeframe"])
        if key in seen:
            continue
        seen.add(key)
        latest.append(row)
        if len(latest) >= max(1, min(limit, 30)):
            break

    async def mark_signal(row):
        try:
            ticker = await registry.ticker(row["exchange"], row["symbol"], row["market_type"])
            last = ticker.get("last")
            if last is None or float(last) <= 0:
                raise ValueError("No valid live price")
            return {
                "exchange": row["exchange"], "symbol": row["symbol"],
                "market_type": row["market_type"], "timeframe": row["timeframe"],
                "signal": row["signal"], "trend": row["trend"], "score": row["score"],
                "rsi": row["rsi"], "live_price": float(last),
                "signal_price": row["price"], "price_timestamp": ticker.get("timestamp"),
                "price_error": None,
            }
        except Exception as exc:
            return {
                "exchange": row["exchange"], "symbol": row["symbol"],
                "market_type": row["market_type"], "timeframe": row["timeframe"],
                "signal": row["signal"], "trend": row["trend"], "score": row["score"],
                "rsi": row["rsi"], "live_price": None, "signal_price": row["price"],
                "price_timestamp": None,
                "price_error": str(exc),
                "price_error_status": 429 if isinstance(exc, ExchangeRateLimitCooldown) else None,
                "retry_after_seconds": exc.retry_after if isinstance(exc, ExchangeRateLimitCooldown) else None,
            }

    marked = await __import__("asyncio").gather(*(mark_signal(row) for row in latest))
    marked.sort(key=lambda item: (int(item["score"] or 0), item["live_price"] is not None), reverse=True)
    return {"opportunities": marked}



@app.get("/api/positions")
async def get_positions():
    """Return positions marked to the latest public last-traded price.

    Stop/target checks are periodic best-effort paper monitoring, not exchange
    orders, a guaranteed execution service, or real-time protection. Paper exit
    price is the last-traded price observed by the monitor; a gap can produce a
    materially different result from the configured stop/target level.
    """
    rows = await run_in_threadpool(_load_open_positions)

    async def mark_position(row):
        try:
            ticker = await registry.ticker(
                row["exchange"], row["symbol"], row["market_type"]
            )
            last = ticker.get("last")
            if last is None or not math.isfinite(float(last)) or float(last) <= 0:
                raise ValueError("Exchange did not return a valid last price")
            last = float(last)
            funding_paid = float(row.get("funding_paid") or 0)
            pnl_metrics = position_pnl(
                row["entry"], row["quantity"], row["side"], last,
                row.get("contract_size", 1.0), row.get("contract_type", "spot"),
                funding_paid=funding_paid,
            )
            unrealized = pnl_metrics["unrealized_pnl"]
            margin_metrics = {}
            if row["market_type"] == "futures" and row.get("contract_type") in ("linear", "inverse"):
                current_liquidation = liquidation_price(
                    row["entry"], row["quantity"], row["contract_size"],
                    row["contract_type"], row["side"], row.get("leverage", 1.0),
                    row.get("maintenance_margin_rate", settings.paper_futures_maintenance_margin_rate),
                    trading_cost_rate(),
                    row.get("liquidation_fee_rate", settings.paper_futures_liquidation_fee_rate),
                    funding_paid,
                )
                margin_metrics = margin_snapshot(
                    row["entry"], last, row["quantity"], row["contract_size"],
                    row["contract_type"], row["side"], row.get("leverage", 1.0),
                    row.get("maintenance_margin_rate", settings.paper_futures_maintenance_margin_rate),
                    row.get("initial_margin", 0.0), unrealized,
                    current_liquidation, funding_paid,
                )
                margin_metrics["liquidation_price"] = current_liquidation
                margin_metrics["funding_events"] = int(row.get("funding_events") or 0)
            stop_gap = abs(last - float(row["stop"]))
            stop_span = abs(float(row["entry"]) - float(row["stop"]))
            target = row.get("target")
            target_gap = abs(last - float(target)) if target is not None else None
            target_span = abs(float(target) - float(row["entry"])) if target is not None else None
            stop_proximity = max(0.0, 1.0 - stop_gap / stop_span) if stop_span else 0.0
            target_proximity = max(0.0, 1.0 - target_gap / target_span) if target_gap is not None and target_span else None
            alert = None
            exit_reason = None
            if margin_metrics.get("is_liquidated"):
                alert = "LIQUIDATION_REACHED"
                exit_reason = "LIQUIDATION"
            elif (row["side"] == "LONG" and last <= float(row["stop"])) or (row["side"] == "SHORT" and last >= float(row["stop"])):
                alert = "STOP_REACHED"
                exit_reason = "STOP"
            elif target is not None and ((row["side"] == "LONG" and last >= float(target)) or (row["side"] == "SHORT" and last <= float(target))):
                alert = "TARGET_REACHED"
                exit_reason = "TARGET"
            elif stop_proximity >= 0.8:
                alert = "NEAR_STOP"
            elif target_proximity is not None and target_proximity >= 0.8:
                alert = "NEAR_TARGET"
            # This endpoint is read-only: the independent server monitor is
            # the sole automatic SL/TP closer. Keep alerts visible while it
            # processes the same observed market price.
            return {
                **row,
                **margin_metrics,
                "status": row["status"],
                "exit_reason": exit_reason,
                "exit_result": None,
                "live_price": last,
                **pnl_metrics,
                "stop_distance": stop_gap,
                "stop_distance_pct": stop_gap / last * 100,
                "target_distance": target_gap,
                "target_distance_pct": (target_gap / last * 100) if target_gap is not None else None,
                "stop_proximity_pct": stop_proximity * 100,
                "target_proximity_pct": target_proximity * 100 if target_proximity is not None else None,
                "alert": alert,
                "price_timestamp": ticker.get("timestamp"),
                "price_error": None,
            }
        except Exception as exc:
            return {
                **row,
                "live_price": None,
                "unrealized_pnl": None,
                "unrealized_pnl_pct": None,
                "price_timestamp": None,
                "price_error": str(exc),
                "price_error_status": 429 if isinstance(exc, ExchangeRateLimitCooldown) else None,
                "retry_after_seconds": exc.retry_after if isinstance(exc, ExchangeRateLimitCooldown) else None,
            }

    return {
        "positions": await __import__("asyncio").gather(
            *(mark_position(row) for row in rows)
        ),
        "monitoring_note": (
            "Periodic best-effort checks of public last-traded prices; not real-time, "
            "not guaranteed, and no exchange stop/target orders are placed."
        ),
        "monitor_interval_seconds": POLL_INTERVAL_SECONDS,
        "maximum_accepted_ticker_age_seconds": settings.position_monitor_max_price_age_seconds,
        "exit_price_model": "observed last-traded price at the monitor poll; gaps can cross the configured level",
    }


@app.get("/api/risk")
async def risk():
    marked = await get_positions()
    positions = marked["positions"]
    prices_complete = all(p.get("unrealized_pnl") is not None for p in positions)
    floating = sum(float(p["unrealized_pnl"]) for p in positions if p.get("unrealized_pnl") is not None)
    today_realized, snapshot, realized_all = await run_in_threadpool(_load_risk_snapshot)
    daily_start = float(snapshot["starting_equity"]) if snapshot else settings.paper_starting_balance + realized_all - today_realized
    daily_pnl = today_realized + floating
    open_risk = sum(position_risk(p["entry"], p["stop"], p["quantity"], p.get("contract_size", 1.0), p.get("contract_type", "spot")) for p in positions)
    sizing_equity = settings.paper_starting_balance + realized_all
    equity = sizing_equity + floating
    remaining_daily_loss = max(0.0, daily_start * risk_manager.max_daily_loss_pct / 100 + daily_pnl)
    available_open_risk = max(0.0, sizing_equity * risk_manager.max_open_risk_pct / 100 - open_risk)
    return {
        "risk_per_trade_pct": risk_manager.risk_pct,
        "max_open_risk_pct": risk_manager.max_open_risk_pct,
        "max_daily_loss_pct": risk_manager.max_daily_loss_pct,
        "max_position_notional_pct": risk_manager.max_notional_pct,
        "max_open_trades": settings.max_open_trades,
        "open_trades": len(positions),
        "open_risk": open_risk,
        "realized_pnl": realized_all,
        "unrealized_pnl": floating,
        "equity": equity,
        "available_open_risk": available_open_risk,
        "daily_pnl": daily_pnl,
        "remaining_daily_loss": remaining_daily_loss,
        "prices_complete": prices_complete,
        "status": "BLOCKED" if not prices_complete or remaining_daily_loss <= 0 or len(positions) >= settings.max_open_trades else "ACTIVE",
        "futures_margin_used": sum(float(p.get("initial_margin") or 0) for p in positions),
        "max_futures_margin_pct": settings.max_futures_margin_pct,
        "max_futures_leverage": settings.max_futures_leverage,
        "paper_futures_default_funding_rate": settings.paper_futures_default_funding_rate,
        "paper_futures_funding_interval_hours": settings.paper_futures_funding_interval_hours,
        "paper_futures_maintenance_margin_rate": settings.paper_futures_maintenance_margin_rate,
        "paper_futures_liquidation_fee_rate": settings.paper_futures_liquidation_fee_rate,
        "paper_entry_max_deviation_pct": settings.paper_entry_max_deviation_pct,
        "paper_signal_max_age_seconds": settings.paper_signal_max_age_seconds,
        "reward_risk_ratio": settings.reward_risk_ratio,
    }


@app.post("/api/paper/open")
async def paper_open(body: PaperOpen):
    try:
        # Resolve the exact venue instrument and obtain a fresh public quote again
        # at submit time; the quote used when reviewing a setup may already have moved.
        instrument = await registry.market_spec(body.exchange, body.symbol, body.market_type)
        resolved_symbol = instrument.get("symbol", body.symbol)
        ticker = await registry.ticker(body.exchange, resolved_symbol, body.market_type)
        last = ticker.get("last")
        if last is None or not math.isfinite(float(last)) or float(last) <= 0:
            raise ValueError("Exchange returned an invalid market price")
        last = float(last)
        quote_age = _ticker_age_seconds(ticker)
        max_quote_age = float(settings.position_monitor_max_price_age_seconds)
        if quote_age is not None and quote_age > max_quote_age:
            raise HTTPException(
                status_code=503,
                detail=(
                    f"Exchange quote is stale ({quote_age:.1f}s old; maximum accepted age is "
                    f"{max_quote_age:.0f}s). Wait for a fresh quote and review the setup again."
                ),
            )

        # The ticket's Entry is the reviewed reference quote. Reject material drift
        # rather than silently opening at a stale signal price.
        reviewed_entry = float(body.entry)
        deviation_pct = abs(reviewed_entry - last) / last * 100
        max_deviation_pct = float(settings.paper_entry_max_deviation_pct)
        if deviation_pct > max_deviation_pct:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Market price moved {deviation_pct:.3f}% since the setup was reviewed "
                    f"(maximum allowed drift {max_deviation_pct:.3f}%). No trade was opened. "
                    "Click Review setup again to refresh Entry, Stop Loss and Take Profit."
                ),
            )

        # If the market moved slightly within the allowed drift, shift Entry, Stop
        # and any manual Target together so the original risk/reward distances remain intact.
        stop_distance = abs(reviewed_entry - float(body.stop))
        target_distance = (
            None if body.target is None else abs(float(body.target) - reviewed_entry)
        )
        if body.side == "LONG":
            current_stop = last - stop_distance
            current_target = None if target_distance is None else last + target_distance
        else:
            current_stop = last + stop_distance
            current_target = None if target_distance is None else last - target_distance
        if current_stop <= 0 or (current_target is not None and current_target <= 0):
            raise HTTPException(
                status_code=422,
                detail="The refreshed market quote makes the reviewed Stop or Target invalid. Review the setup again.",
            )

        marked = await get_positions()
        positions = marked["positions"]
        prices_complete = all(p.get("unrealized_pnl") is not None for p in positions)
        floating_pnl = sum(float(p["unrealized_pnl"]) for p in positions if p.get("unrealized_pnl") is not None)
        trade_data = body.model_dump()
        trade_data.update({
            "symbol": resolved_symbol,
            "entry": last,
            "stop": current_stop,
            "target": current_target,
        })
        return await run_in_threadpool(
            open_trade,
            **trade_data,
            unrealized_pnl=floating_pnl,
            prices_complete=prices_complete,
            instrument=instrument,
        )
    except ExchangeRateLimitCooldown:
        raise
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"Unable to validate/open paper trade: {exc}")


@app.post("/api/paper/{trade_id}/close")
async def paper_close(trade_id: int, body: PaperClose):
    try:
        return await run_in_threadpool(close_trade, trade_id, body.exit_price)
    except ExchangeRateLimitCooldown:
        raise
    except ValueError as exc:
        detail = str(exc)
        status_code = 404 if "not found" in detail.lower() else 422
        raise HTTPException(status_code, detail)
    except Exception:
        # Database and unexpected runtime failures are server errors, not 404s.
        raise HTTPException(500, "Unable to close this paper trade due to an internal error.")


@app.get("/api/journal")
def get_journal(limit: int = 100, offset: int = 0):
    """Paginated paper trade and signal history; old signals are soft archived."""
    return journal(limit=max(1, min(limit, 500)), offset=max(0, min(offset, 1_000_000)))


@app.get("/", response_class=HTMLResponse)
def dashboard():
    return (Path(__file__).parent / "dashboard.html").read_text(encoding="utf-8")

