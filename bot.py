"""Solana Paper Trading Bot v0.1 — simulated trading only.

Uses public market data from DEX Screener and read-only Solana RPC checks.
It NEVER signs transactions or connects to a wallet.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import sqlite3
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterator

import requests

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
DEX_BASE = "https://api.dexscreener.com"
SOLANA_RPC = os.getenv("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
SCHEMA_VERSION = 1


def resolve_db_path(raw_path: str | os.PathLike[str] | None = None) -> Path:
    value = os.getenv("BOT_DB_PATH", str(ROOT / "bot_data.sqlite3")) if raw_path is None else raw_path
    path = Path(value)
    if not path.is_absolute():
        path = (ROOT / path).resolve()
    return path


DB_PATH = resolve_db_path()

# All values below are configurable via .env. This is a paper strategy, not a
# recommendation and not a claim of a profitable edge.
INITIAL_CASH = float(os.getenv("INITIAL_CASH_USD", "133.70"))
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "60"))
MIN_LIQUIDITY_USD = float(os.getenv("MIN_LIQUIDITY_USD", "25000"))
MIN_VOLUME_1H_USD = float(os.getenv("MIN_VOLUME_1H_USD", "10000"))
MIN_TOKEN_AGE_MIN = int(os.getenv("MIN_TOKEN_AGE_MIN", "15"))
MAX_TOKEN_AGE_HOURS = float(os.getenv("MAX_TOKEN_AGE_HOURS", "12"))
MIN_PRICE_CHANGE_1H_PCT = float(os.getenv("MIN_PRICE_CHANGE_1H_PCT", "2"))
MAX_PRICE_CHANGE_1H_PCT = float(os.getenv("MAX_PRICE_CHANGE_1H_PCT", "50"))
MIN_BUY_SELL_RATIO = float(os.getenv("MIN_BUY_SELL_RATIO", "1.2"))
MIN_VOLUME_BURST = float(os.getenv("MIN_VOLUME_BURST", "1.5"))
MAX_TOP10_ACCOUNT_SHARE_PCT = float(os.getenv("MAX_TOP10_ACCOUNT_SHARE_PCT", "50"))
POSITION_PCT = float(os.getenv("POSITION_PCT", "0.05"))
MAX_OPEN_POSITIONS = int(os.getenv("MAX_OPEN_POSITIONS", "4"))
MAX_TOTAL_EXPOSURE_PCT = float(os.getenv("MAX_TOTAL_EXPOSURE_PCT", "0.20"))
STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "0.10"))
TAKE_PROFIT_PCT = float(os.getenv("TAKE_PROFIT_PCT", "0.20"))
MAX_HOLD_MINUTES = int(os.getenv("MAX_HOLD_MINUTES", "180"))
VOLUME_DROP_EXIT_PCT = float(os.getenv("VOLUME_DROP_EXIT_PCT", "60"))
PAPER_SLIPPAGE_PCT = float(os.getenv("PAPER_SLIPPAGE_PCT", "0.30"))
MAX_SLIPPAGE_PCT = float(os.getenv("MAX_SLIPPAGE_PCT", "2.0"))
PAPER_FEE_PCT = float(os.getenv("PAPER_FEE_PCT", "0.25"))
MAX_CANDIDATES_PER_CYCLE = int(os.getenv("MAX_CANDIDATES_PER_CYCLE", "10"))
TOKEN_CACHE_TTL_MINUTES = int(os.getenv("TOKEN_CACHE_TTL_MINUTES", "30"))
MISSING_PRICE_CLOSE_CYCLES = int(os.getenv("MISSING_PRICE_CLOSE_CYCLES", "3"))
RUG_EXIT_PRICE_FACTOR = float(os.getenv("RUG_EXIT_PRICE_FACTOR", "0.10"))
DEX_HEALTHCHECK_TOKEN = os.getenv(
    "DEX_HEALTHCHECK_TOKEN",
    "So11111111111111111111111111111111111111112",
)


def validate_config() -> None:
    if type(TOKEN_CACHE_TTL_MINUTES) is not int or TOKEN_CACHE_TTL_MINUTES < 1:
        raise ValueError("TOKEN_CACHE_TTL_MINUTES debe ser un entero positivo")
    if MISSING_PRICE_CLOSE_CYCLES < 1:
        raise ValueError("MISSING_PRICE_CLOSE_CYCLES debe ser >= 1")
    if not (0.0 <= RUG_EXIT_PRICE_FACTOR <= 1.0):
        raise ValueError("RUG_EXIT_PRICE_FACTOR debe estar entre 0 y 1")
    if not DEX_HEALTHCHECK_TOKEN.strip():
        raise ValueError("DEX_HEALTHCHECK_TOKEN no puede estar vacío")


validate_config()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("solana-paper-bot")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def cache_timestamp(value: str | datetime) -> str:
    timestamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    if timestamp.utcoffset() is None:
        raise ValueError("La fecha de caché debe incluir una zona horaria")
    return timestamp.astimezone(timezone.utc).isoformat(timespec="seconds")


def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError, OverflowError):
        return default


def is_valid_price(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    try:
        price = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(price) and price > 0


def sanitize_error(error: Any, max_length: int = 200) -> str:
    text = str(error)
    text = re.sub(r"(https?://[^\s?]+)\?[^\s]*", r"\1", text)
    text = re.sub(
        r"(?i)\b(api[_-]?key|token|secret|password)=([^&\s]+)",
        r"\1=***",
        text,
    )
    return text[:max_length]


def parse_time_ms(value: Any) -> float | None:
    number = safe_float(value, -1)
    return number / 1000 if number > 0 else None


class DexPayloadError(ValueError):
    """DEX returned an invalid response structure."""


def dex_number(value: Any) -> float:
    if type(value) not in (str, int, float):
        raise DexPayloadError("Campo numérico DEX inválido")
    try:
        return float(value)
    except (ValueError, OverflowError):
        raise DexPayloadError("Campo numérico DEX inválido") from None


@dataclass
class MarketPair:
    token_address: str
    symbol: str
    name: str
    pair_address: str
    price_usd: float
    liquidity_usd: float
    volume_m5: float
    volume_h1: float
    buys_h1: int
    sells_h1: int
    price_change_h1: float
    created_at: float | None
    url: str = ""

    @classmethod
    def from_dex(cls, raw: dict[str, Any]) -> "MarketPair | None":
        base = raw.get("baseToken")
        if not isinstance(base, dict) or not isinstance(base.get("address"), str) or not base["address"]:
            raise DexPayloadError("Falta la dirección del token base DEX")
        pair_address = raw.get("pairAddress")
        if not isinstance(pair_address, str) or not pair_address:
            raise DexPayloadError("Falta la dirección del par DEX")
        price = dex_number(raw.get("priceUsd"))
        for values, key in ((base, "symbol"), (base, "name"), (raw, "url")):
            if key in values and not isinstance(values[key], str):
                raise DexPayloadError("Campo de texto DEX inválido")

        # DEX may omit market metrics. If present, their structure and types matter.
        def section(parent: dict[str, Any], key: str) -> dict[str, Any]:
            value = parent.get(key, {})
            if not isinstance(value, dict):
                raise DexPayloadError("Sección de métricas DEX inválida")
            return value

        liquidity = section(raw, "liquidity")
        volume = section(raw, "volume")
        changes = section(raw, "priceChange")
        h1_txns = section(section(raw, "txns"), "h1")
        for values, keys in (
            (liquidity, ("usd",)), (volume, ("m5", "h1")), (changes, ("h1",)),
            (h1_txns, ("buys", "sells")), (raw, ("pairCreatedAt",)),
        ):
            for key in keys:
                if key in values:
                    dex_number(values[key])
        if not is_valid_price(price):
            return None
        return cls(
            token_address=base["address"],
            symbol=str(base.get("symbol") or "UNKNOWN")[:20],
            name=str(base.get("name") or "Unknown")[:80],
            pair_address=pair_address,
            price_usd=price,
            liquidity_usd=safe_float(liquidity.get("usd")),
            volume_m5=safe_float(volume.get("m5")),
            volume_h1=safe_float(volume.get("h1")),
            buys_h1=int(safe_float(h1_txns.get("buys"))),
            sells_h1=int(safe_float(h1_txns.get("sells"))),
            price_change_h1=safe_float(changes.get("h1")),
            created_at=parse_time_ms(raw.get("pairCreatedAt")),
            url=str(raw.get("url") or ""),
        )

    def metrics(self) -> dict[str, Any]:
        return asdict(self)


class ProviderStatus(str, Enum):
    FOUND = "FOUND"
    NOT_FOUND = "NOT_FOUND"
    INVALID_PRICE = "INVALID_PRICE"
    PROVIDER_ERROR = "PROVIDER_ERROR"
    MALFORMED = "MALFORMED"


@dataclass(frozen=True)
class TokenPairResult:
    status: ProviderStatus
    pair: MarketPair | None = None
    detail: str = ""

    @property
    def has_valid_price(self) -> bool:
        return (
            self.status is ProviderStatus.FOUND
            and self.pair is not None
            and is_valid_price(self.pair.price_usd)
        )


@dataclass
class CycleMetrics:
    profiles_count: int = 0
    unique_tokens: int = 0
    cache_hits: int = 0
    candidates_evaluated: int = 0
    provider_errors: int = 0
    malformed: int = 0
    empty_responses: int = 0
    missing_prices: int = 0
    rpc_errors: int = 0
    unexpected_errors: int = 0
    positions_consulted: int = 0
    health_ok: bool | None = None

    @property
    def degraded(self) -> bool:
        return (
            self.health_ok is False
            or self.provider_errors > 0
            or self.malformed > 0
            or self.rpc_errors > 0
        )

    @property
    def allows_confirmations(self) -> bool:
        """Only a verified, error-free cycle may buy or count price absences."""
        return self.health_ok is True and not self.degraded and not self.unexpected_errors


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA busy_timeout=30000")
            self.init_schema()
            self._ensure_initial_state()
        except Exception:
            self.conn.close()
            raise

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            try:
                self.conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        else:
            try:
                self.conn.execute("COMMIT")
            except Exception:
                try:
                    self.conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def init_schema(self) -> None:
        self._ensure_base_schema()
        self._apply_migrations()

    def _ensure_base_schema(self) -> None:
        with self._transaction():
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bot_state (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS opportunities (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    seen_at TEXT NOT NULL, token_address TEXT NOT NULL,
                    symbol TEXT NOT NULL, decision TEXT NOT NULL,
                    reason TEXT NOT NULL, score REAL NOT NULL,
                    metrics_json TEXT NOT NULL
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    token_address TEXT NOT NULL, symbol TEXT NOT NULL,
                    opened_at TEXT NOT NULL, closed_at TEXT,
                    entry_price REAL NOT NULL, exit_price REAL,
                    quantity REAL NOT NULL, notional REAL NOT NULL,
                    entry_fee REAL NOT NULL, exit_fee REAL DEFAULT 0,
                    pnl_usd REAL, pnl_pct REAL, last_price REAL NOT NULL,
                    status TEXT NOT NULL, exit_reason TEXT,
                    slippage_pct REAL NOT NULL
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    captured_at TEXT NOT NULL, cash REAL NOT NULL,
                    equity REAL NOT NULL, open_positions INTEGER NOT NULL
                )
                """
            )
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_opp_seen ON opportunities(seen_at)")

    def _user_version(self) -> int:
        row = self.conn.execute("PRAGMA user_version").fetchone()
        return int(row[0]) if row is not None else 0

    def _table_columns(self, table: str) -> set[str]:
        rows = self.conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(row[1]) for row in rows}

    def _migrate_to_v1(self) -> None:
        trade_columns = (
            ("pair_address", "TEXT"),
            ("last_price_at", "TEXT"),
            ("missing_price_cycles", "INTEGER NOT NULL DEFAULT 0"),
            ("missing_price_first_at", "TEXT"),
            ("price_status", "TEXT NOT NULL DEFAULT 'OK'"),
        )
        for column, definition in trade_columns:
            if column not in self._table_columns("trades"):
                self.conn.execute(f"ALTER TABLE trades ADD COLUMN {column} {definition}")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS detected_tokens (
                token_address TEXT PRIMARY KEY,
                symbol TEXT,
                pair_address TEXT,
                first_detected_at TEXT NOT NULL,
                last_detected_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                decision TEXT,
                reason TEXT,
                risk_json TEXT
            )
            """
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_detected_tokens_expires "
            "ON detected_tokens(expires_at)"
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cycles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL DEFAULT 'RUNNING',
                profiles_count INTEGER NOT NULL DEFAULT 0,
                unique_tokens INTEGER NOT NULL DEFAULT 0,
                cache_hits INTEGER NOT NULL DEFAULT 0,
                candidates_evaluated INTEGER NOT NULL DEFAULT 0,
                provider_errors INTEGER NOT NULL DEFAULT 0,
                empty_responses INTEGER NOT NULL DEFAULT 0,
                missing_prices INTEGER NOT NULL DEFAULT 0,
                rpc_errors INTEGER NOT NULL DEFAULT 0,
                notes TEXT
            )
            """
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cycles_started ON cycles(started_at)"
        )

    def _apply_migrations(self) -> None:
        version = self._user_version()
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"Esquema SQLite v{version} no soportado; máximo v{SCHEMA_VERSION}"
            )
        while version < SCHEMA_VERSION:
            target = version + 1
            with self._transaction():
                if target == 1:
                    self._migrate_to_v1()
                else:
                    raise RuntimeError(f"Migración desconocida: v{version} -> v{target}")
                self.conn.execute(f"PRAGMA user_version = {target}")
            version = target

    def _ensure_initial_state(self) -> None:
        with self._transaction():
            if self.get_state("cash") is None:
                self._set_state_value("cash", INITIAL_CASH)
            if self.get_state("initial_cash") is None:
                self._set_state_value("initial_cash", INITIAL_CASH)

    def get_state(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM bot_state WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def _set_state_value(self, key: str, value: Any) -> None:
        self.conn.execute(
            "INSERT INTO bot_state(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    def set_state(self, key: str, value: Any) -> None:
        with self._transaction():
            self._set_state_value(key, value)

    @property
    def cash(self) -> float:
        return safe_float(self.get_state("cash"), INITIAL_CASH)

    @cash.setter
    def cash(self, value: float) -> None:
        self.set_state("cash", round(value, 8))

    def add_opportunity(self, pair: MarketPair, decision: str, reason: str, score: float) -> None:
        self._insert_opportunity(pair.token_address, pair, decision, reason, score)

    def _insert_opportunity(
        self, address: str, pair: MarketPair | None, decision: str, reason: str, score: float
    ) -> None:
        self.conn.execute(
            "INSERT INTO opportunities(seen_at,token_address,symbol,decision,reason,score,metrics_json) "
            "VALUES(?,?,?,?,?,?,?)",
            (utc_now(), address, pair.symbol if pair else "UNKNOWN", decision, reason, score,
             json.dumps(pair.metrics() if pair else {}, ensure_ascii=False)),
        )

    def has_recent_evaluation(self, address: str, *, now: str | datetime | None = None) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM detected_tokens WHERE token_address=? AND expires_at>? "
            "AND decision IS NOT NULL",
            (address, cache_timestamp(now if now is not None else utc_now())),
        ).fetchone() is not None

    def record_token_evaluation(
        self,
        address: str,
        pair: MarketPair | None,
        decision: str,
        reason: str,
        score: float,
    ) -> str | None:
        """Commit an opportunity, its cache entry and any paper buy together."""
        if pair is not None and pair.token_address != address:
            raise ValueError("La dirección del par no coincide con el token evaluado")
        with self._transaction():
            return self._record_token_evaluation(address, pair, decision, reason, score)

    def _record_token_evaluation(
        self, address: str, pair: MarketPair | None, decision: str, reason: str, score: float
    ) -> str | None:
        now = cache_timestamp(utc_now())
        if self.has_traded(address) or self.has_recent_evaluation(address, now=now):
            return None
        if decision == "PAPER_BUY":
            if pair is None:
                raise ValueError("La compra simulada requiere un par")
            rejection = self._try_paper_entry(pair)
            if rejection is not None:
                decision, reason = "SKIPPED", rejection
        self._insert_opportunity(address, pair, decision, reason, score)
        expires_at = cache_timestamp(
            datetime.fromisoformat(now) + timedelta(minutes=TOKEN_CACHE_TTL_MINUTES)
        )
        self.conn.execute(
            "INSERT INTO detected_tokens(token_address,symbol,pair_address,"
            "first_detected_at,last_detected_at,expires_at,decision,reason) "
            "VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(token_address) DO UPDATE SET symbol=excluded.symbol, "
            "pair_address=excluded.pair_address, last_detected_at=excluded.last_detected_at, "
            "expires_at=excluded.expires_at, decision=excluded.decision, "
            "reason=excluded.reason, risk_json=NULL",
            (address, pair.symbol if pair else None, pair.pair_address if pair else None,
             now, now, expires_at, decision, reason),
        )
        return decision

    def _try_paper_entry(self, pair: MarketPair) -> str | None:
        """Try a paper buy within the evaluation transaction; return a rejection reason."""
        positions = self.open_positions()
        if len(positions) >= MAX_OPEN_POSITIONS:
            return "Límite de posiciones abiertas alcanzado"
        equity = self.equity()
        invested = sum(row["notional"] for row in positions)
        if invested + equity * POSITION_PCT > equity * MAX_TOTAL_EXPOSURE_PCT:
            return "Límite de exposición total alcanzado"
        notional = min(self.cash / (1 + PAPER_FEE_PCT / 100), equity * POSITION_PCT)
        if notional < 1:
            return "Capital virtual disponible menor a $1"
        slip = estimate_paper_slippage(pair, notional)
        if slip > MAX_SLIPPAGE_PCT:
            return f"Deslizamiento simulado {slip:.2f}% supera límite"
        result = self._open_trade(pair, notional, slip)
        return None if result == "opened" else result

    def clear_expired_evaluations(self) -> int:
        return self.conn.execute(
            "DELETE FROM detected_tokens WHERE expires_at<=?", (cache_timestamp(utc_now()),)
        ).rowcount

    def open_positions(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM trades WHERE status='OPEN' ORDER BY id").fetchall()

    def has_traded(self, token_address: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM trades WHERE token_address=? LIMIT 1", (token_address,)
        ).fetchone() is not None

    def open_trade(self, pair: MarketPair, notional: float, slippage_pct: float) -> str:
        with self._transaction():
            return self._open_trade(pair, notional, slippage_pct)

    def _open_trade(self, pair: MarketPair, notional: float, slippage_pct: float) -> str:
        if self.has_traded(pair.token_address):
            return "Token previamente operado"
        slip = slippage_pct / 100
        entry_price = pair.price_usd * (1 + slip)
        quantity = notional / entry_price
        entry_fee = notional * PAPER_FEE_PCT / 100
        cash = self.cash
        if cash < notional + entry_fee:
            return "Insufficient virtual cash"
        self._set_state_value("cash", round(cash - notional - entry_fee, 8))
        self.conn.execute(
            "INSERT INTO trades(token_address,symbol,opened_at,entry_price,quantity,notional,"
            "entry_fee,last_price,status,slippage_pct) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (pair.token_address, pair.symbol, utc_now(), entry_price, quantity,
             notional, entry_fee, pair.price_usd, "OPEN", slippage_pct),
        )
        return "opened"

    def update_open_trade(self, row: sqlite3.Row, pair: MarketPair) -> None:
        with self._transaction():
            self.conn.execute(
                "UPDATE trades SET last_price=?, last_price_at=?, pair_address=?, "
                "missing_price_cycles=0, missing_price_first_at=NULL, price_status='OK' "
                "WHERE id=? AND status='OPEN'",
                (pair.price_usd, utc_now(), pair.pair_address, row["id"]),
            )

    def record_missing_price(self, row: sqlite3.Row) -> int:
        with self._transaction():
            current = self.conn.execute(
                "SELECT status, missing_price_cycles, missing_price_first_at "
                "FROM trades WHERE id=?",
                (row["id"],),
            ).fetchone()
            if current is None or current["status"] != "OPEN":
                return 0
            cycles = int(current["missing_price_cycles"] or 0) + 1
            first_missing_at = current["missing_price_first_at"] or utc_now()
            self.conn.execute(
                "UPDATE trades SET missing_price_cycles=?, missing_price_first_at=?, "
                "price_status='MISSING' WHERE id=? AND status='OPEN'",
                (cycles, first_missing_at, row["id"]),
            )
            return cycles

    def record_missing_price_and_close(
        self, row: sqlite3.Row, close_after: int, rug_factor: float
    ) -> tuple[int, bool]:
        with self._transaction():
            return self._record_missing_price_and_close(row, close_after, rug_factor)

    def _record_missing_price_and_close(
        self, row: sqlite3.Row, close_after: int, rug_factor: float
    ) -> tuple[int, bool]:
        current = self.conn.execute(
            "SELECT status, missing_price_cycles, missing_price_first_at, "
            "last_price, entry_price, quantity, notional, entry_fee "
            "FROM trades WHERE id=?",
            (row["id"],),
        ).fetchone()
        if current is None or current["status"] != "OPEN":
            return 0, False
        cycles = int(current["missing_price_cycles"] or 0) + 1
        first_missing_at = current["missing_price_first_at"] or utc_now()
        if cycles >= close_after:
            last_valid = safe_float(current["last_price"])
            if not is_valid_price(last_valid):
                last_valid = safe_float(current["entry_price"])
            exit_price = last_valid * rug_factor
            proceeds = current["quantity"] * exit_price
            exit_fee = proceeds * PAPER_FEE_PCT / 100
            pnl = proceeds - exit_fee - current["notional"] - current["entry_fee"]
            cost_basis = current["notional"] + current["entry_fee"]
            pnl_pct = (pnl / cost_basis * 100) if cost_basis else 0.0
            cash = self.cash
            self._set_state_value("cash", round(cash + proceeds - exit_fee, 8))
            self.conn.execute(
                "UPDATE trades SET missing_price_cycles=?, missing_price_first_at=?, "
                "price_status='MISSING', closed_at=?, exit_price=?, exit_fee=?, "
                "pnl_usd=?, pnl_pct=?, status='CLOSED', exit_reason=?, "
                "slippage_pct=0 WHERE id=? AND status='OPEN'",
                (cycles, first_missing_at, utc_now(), exit_price, exit_fee,
                 pnl, pnl_pct, "Posible rug", row["id"]),
            )
            return cycles, True
        self.conn.execute(
            "UPDATE trades SET missing_price_cycles=?, missing_price_first_at=?, "
            "price_status='MISSING' WHERE id=? AND status='OPEN'",
            (cycles, first_missing_at, row["id"]),
        )
        return cycles, False

    def reset_missing_price(self, row: sqlite3.Row) -> None:
        with self._transaction():
            self.conn.execute(
                "UPDATE trades SET missing_price_cycles=0, missing_price_first_at=NULL, "
                "price_status='OK' WHERE id=? AND status='OPEN'",
                (row["id"],),
            )

    def set_price_status(self, trade_id: int, status: str) -> None:
        with self._transaction():
            self.conn.execute(
                "UPDATE trades SET price_status=? WHERE id=? AND status='OPEN'",
                (status, trade_id),
            )

    def close_trade(self, row: sqlite3.Row, market_price: float, reason: str, slippage_pct: float) -> None:
        exit_price = market_price * (1 - slippage_pct / 100)
        proceeds = row["quantity"] * exit_price
        exit_fee = proceeds * PAPER_FEE_PCT / 100
        pnl = proceeds - exit_fee - row["notional"] - row["entry_fee"]
        cost_basis = row["notional"] + row["entry_fee"]
        pnl_pct = (pnl / cost_basis * 100) if cost_basis else 0.0
        with self._transaction():
            current = self.conn.execute(
                "SELECT status FROM trades WHERE id=?", (row["id"],)
            ).fetchone()
            if current is None or current["status"] != "OPEN":
                return
            cash = self.cash
            self._set_state_value("cash", round(cash + proceeds - exit_fee, 8))
            self.conn.execute(
                "UPDATE trades SET closed_at=?,exit_price=?,exit_fee=?,pnl_usd=?,pnl_pct=?,"
                "last_price=?,status='CLOSED',exit_reason=?,slippage_pct=? WHERE id=?",
                (utc_now(), exit_price, exit_fee, pnl, pnl_pct, market_price, reason, slippage_pct, row["id"]),
            )

    def equity(self) -> float:
        mark = self.conn.execute(
            "SELECT COALESCE(SUM(quantity*last_price),0) AS value FROM trades WHERE status='OPEN'"
        ).fetchone()["value"]
        return self.cash + safe_float(mark)

    def snapshot(self) -> None:
        count = len(self.open_positions())
        self.conn.execute(
            "INSERT INTO snapshots(captured_at,cash,equity,open_positions) VALUES(?,?,?,?)",
            (utc_now(), self.cash, self.equity(), count),
        )

    def confirm_cycle_decisions(
        self,
        missing: list[sqlite3.Row],
        entries: list[tuple[MarketPair, str, float]],
        *,
        healthy: bool,
        scanned: bool,
        snapshot: bool,
    ) -> int:
        missing_count = 0
        rug_symbols = []
        buys = []
        balance = None
        # A failure in any deferred write, including the snapshot, rolls back
        # the entire batch. Verified price updates and normal exits are separate.
        with self._transaction():
            if healthy:
                for row in missing:
                    cycles, closed = self._record_missing_price_and_close(
                        row, MISSING_PRICE_CLOSE_CYCLES, RUG_EXIT_PRICE_FACTOR
                    )
                    missing_count += int(cycles > 0)
                    if closed:
                        rug_symbols.append(row["symbol"])
                for pair, reason, score in entries:
                    decision = self._record_token_evaluation(
                        pair.token_address, pair, "PAPER_BUY", reason, score
                    )
                    if decision == "PAPER_BUY":
                        buys.append((pair.symbol, score))
            else:
                self.conn.executemany(
                    "UPDATE trades SET price_status=? WHERE id=? AND status='OPEN'",
                    [("DEGRADED", row["id"]) for row in missing],
                )
            if scanned:
                self.clear_expired_evaluations()
            if snapshot:
                self.snapshot()
                balance = (self.cash, self.equity(), len(self.open_positions()))
        for symbol in rug_symbols:
            log.info("CIERRE POR POSIBLE RUG %s", symbol)
        for symbol, score in buys:
            log.info("COMPRA SIMULADA %s | score %.1f", symbol, score)
        if balance is not None:
            log.info("Balance efectivo $%.2f | Equity $%.2f | Posiciones abiertas %d", *balance)
        return missing_count

    def start_cycle(self) -> int:
        with self._transaction():
            cursor = self.conn.execute(
                "INSERT INTO cycles(started_at,status) VALUES(?, 'RUNNING')",
                (utc_now(),),
            )
            return int(cursor.lastrowid)

    def finish_cycle(
        self,
        cycle_id: int,
        *,
        status: str,
        profiles_count: int = 0,
        unique_tokens: int = 0,
        cache_hits: int = 0,
        candidates_evaluated: int = 0,
        provider_errors: int = 0,
        empty_responses: int = 0,
        missing_prices: int = 0,
        rpc_errors: int = 0,
        notes: str | None = None,
    ) -> None:
        with self._transaction():
            self.conn.execute(
                "UPDATE cycles SET finished_at=?, status=?, profiles_count=?, "
                "unique_tokens=?, cache_hits=?, candidates_evaluated=?, "
                "provider_errors=?, empty_responses=?, missing_prices=?, "
                "rpc_errors=?, notes=? WHERE id=?",
                (
                    utc_now(),
                    status,
                    profiles_count,
                    unique_tokens,
                    cache_hits,
                    candidates_evaluated,
                    provider_errors,
                    empty_responses,
                    missing_prices,
                    rpc_errors,
                    notes,
                    cycle_id,
                ),
            )


class RpcEvaluationError(Exception):
    """RPC did not provide enough information for a token risk decision."""


def rpc_mapping(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RpcEvaluationError("Estructura RPC inválida")
    return value


def rpc_amount(value: Any) -> float:
    if type(value) not in (int, float):
        raise RpcEvaluationError("Importe RPC inválido")
    amount = safe_float(value, -1)
    if amount < 0:
        raise RpcEvaluationError("Importe RPC inválido")
    return amount


class DataClient:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "SolanaPaperBot/0.1 (educational; paper trading)"})

    def get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        response = self.session.get(url, params=params, timeout=20)
        response.raise_for_status()
        return response.json()

    def latest_profiles(self) -> list[dict[str, Any]]:
        data = self.get_json(f"{DEX_BASE}/token-profiles/latest/v1")
        if isinstance(data, dict):
            data = data.get("profiles", data.get("data"))
        if not isinstance(data, list) or any(
            not isinstance(profile, dict) or not isinstance(profile.get("chainId"), str)
            for profile in data
        ):
            raise DexPayloadError("Estructura inesperada en perfiles DEX")
        return [profile for profile in data if profile["chainId"] == "solana"]

    def pairs_for_token(self, address: str) -> list[dict[str, Any]]:
        data = self.get_json(f"{DEX_BASE}/token-pairs/v1/solana/{address}")
        return data if isinstance(data, list) else []

    def token_pair(self, address: str) -> TokenPairResult:
        try:
            data = self.get_json(f"{DEX_BASE}/token-pairs/v1/solana/{address}")
        except (requests.exceptions.JSONDecodeError, json.JSONDecodeError, DexPayloadError):
            return TokenPairResult(
                ProviderStatus.MALFORMED,
                detail="Respuesta DEX inválida",
            )
        except requests.Timeout:
            return TokenPairResult(
                ProviderStatus.PROVIDER_ERROR,
                detail="Timeout",
            )
        except requests.HTTPError as exc:
            status_code = exc.response.status_code if exc.response is not None else "desconocido"
            return TokenPairResult(
                ProviderStatus.PROVIDER_ERROR,
                detail=f"HTTP {status_code}",
            )
        except (requests.RequestException, ConnectionError, TimeoutError):
            return TokenPairResult(
                ProviderStatus.PROVIDER_ERROR,
                detail="Error de transporte DEX",
            )

        if not isinstance(data, list):
            return TokenPairResult(
                ProviderStatus.MALFORMED,
                detail=f"Estructura inesperada: {type(data).__name__}",
            )
        if not data:
            return TokenPairResult(ProviderStatus.NOT_FOUND)

        parsed = []
        matching_invalid_price = False
        malformed = False
        for raw in data:
            base = raw.get("baseToken") if isinstance(raw, dict) else None
            if not isinstance(base, dict) or not isinstance(base.get("address"), str) or not base["address"]:
                malformed = True
                continue
            if base["address"] != address:
                continue
            try:
                pair = MarketPair.from_dex(raw)
            except DexPayloadError:
                malformed = True
                continue
            if pair is None:
                matching_invalid_price = True
            else:
                parsed.append(pair)
        if not parsed:
            if malformed or not matching_invalid_price:
                return TokenPairResult(
                    ProviderStatus.MALFORMED,
                    detail="No hay un par válido para el token solicitado",
                )
            return TokenPairResult(
                ProviderStatus.INVALID_PRICE,
                detail="Respuesta válida sin precio utilizable",
            )
        return TokenPairResult(
            ProviderStatus.FOUND,
            max(parsed, key=lambda pair: pair.liquidity_usd),
        )

    def solana_rpc(self, method: str, params: list[Any]) -> dict[str, Any]:
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        try:
            response = self.session.post(SOLANA_RPC, json=payload, timeout=20)
            response.raise_for_status()
            body = response.json()
        except (requests.RequestException, ConnectionError, TimeoutError, json.JSONDecodeError) as exc:
            raise RpcEvaluationError(f"Consulta RPC fallida para {method}") from exc
        if not isinstance(body, dict) or "error" in body or not isinstance(body.get("result"), dict):
            raise RpcEvaluationError(f"Respuesta RPC inválida para {method}")
        return body["result"]

    def basic_token_risk(self, mint: str) -> tuple[bool, str]:
        """Conservative read-only checks; unknown data blocks entry.

        Checks mint/freeze authority and a rough top-10 token-account share.
        Largest token accounts are NOT equivalent to unique wallet owners.
        LP lock and sellability are not verified by this lightweight check.
        """
        try:
            info = self.solana_rpc("getAccountInfo", [mint, {"encoding": "jsonParsed", "commitment": "confirmed"}])
            value = rpc_mapping(rpc_mapping(info).get("value"))
            parsed_data = rpc_mapping(rpc_mapping(value.get("data")).get("parsed"))
            parsed = rpc_mapping(parsed_data.get("info"))
            if not parsed or not {"mintAuthority", "freezeAuthority"} <= parsed.keys():
                raise RpcEvaluationError("RPC no devolvió autoridades del mint")
            mint_authority = parsed.get("mintAuthority")
            freeze_authority = parsed.get("freezeAuthority")
            for authority in (mint_authority, freeze_authority):
                if authority is not None and not is_valid_token_address(authority):
                    raise RpcEvaluationError("RPC devolvió una autoridad del mint inválida")
            if mint_authority is not None:
                return False, "Descartado: mint authority sigue activa"
            if freeze_authority is not None:
                return False, "Descartado: freeze authority sigue activa"

            supply_result = self.solana_rpc("getTokenSupply", [mint, {"commitment": "confirmed"}])
            supply_info = rpc_mapping(rpc_mapping(supply_result).get("value"))
            supply = rpc_amount(supply_info.get("uiAmount"))
            if supply <= 0:
                raise RpcEvaluationError("Suministro no disponible")
            largest_result = self.solana_rpc("getTokenLargestAccounts", [mint, {"commitment": "confirmed"}])
            accounts = rpc_mapping(largest_result).get("value")
            if not isinstance(accounts, list) or not accounts:
                raise RpcEvaluationError("Cuentas principales no disponibles")
            top10 = sum(rpc_amount(rpc_mapping(account).get("uiAmount")) for account in accounts[:10])
            concentration = top10 / supply * 100
            if concentration > MAX_TOP10_ACCOUNT_SHARE_PCT:
                return False, (
                    f"Descartado: top-10 cuentas concentran {concentration:.1f}% "
                    f"(aproximación; no agrupa por propietario)"
                )
            return True, (
                f"Controles básicos superados; top-10 cuentas {concentration:.1f}%. "
                "LP lock, holders agrupados y posibilidad real de venta NO verificados"
            )
        except (requests.RequestException, ConnectionError, TimeoutError, json.JSONDecodeError) as exc:
            raise RpcEvaluationError("Consulta RPC fallida") from exc


def is_valid_token_address(address: Any) -> bool:
    if not isinstance(address, str) or not 32 <= len(address) <= 44:
        return False
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    number = 0
    for character in address:
        digit = alphabet.find(character)
        if digit < 0:
            return False
        number = number * 58 + digit
    leading_zeroes = len(address) - len(address.lstrip("1"))
    return leading_zeroes + (number.bit_length() + 7) // 8 == 32


def score_pair(pair: MarketPair) -> tuple[bool, str, float]:
    now = time.time()
    if pair.price_usd <= 0:
        return False, "Precio no disponible", 0
    if pair.liquidity_usd < MIN_LIQUIDITY_USD:
        return False, f"Liquidez baja: ${pair.liquidity_usd:,.0f}", 0
    if pair.volume_h1 < MIN_VOLUME_1H_USD:
        return False, f"Volumen 1h insuficiente: ${pair.volume_h1:,.0f}", 0
    if pair.created_at is None:
        return False, "Antigüedad del par desconocida", 0
    age_min = (now - pair.created_at) / 60
    if age_min < MIN_TOKEN_AGE_MIN:
        return False, f"Par demasiado nuevo: {age_min:.0f} min", 0
    if age_min > MAX_TOKEN_AGE_HOURS * 60:
        return False, f"Par fuera de ventana: {age_min/60:.1f} h", 0
    if not (MIN_PRICE_CHANGE_1H_PCT <= pair.price_change_h1 <= MAX_PRICE_CHANGE_1H_PCT):
        return False, f"Cambio 1h fuera de rango: {pair.price_change_h1:.1f}%", 0
    if pair.sells_h1 <= 0:
        return False, "Sin ventas suficientes para medir presión compradora", 0
    ratio = pair.buys_h1 / max(pair.sells_h1, 1)
    if ratio < MIN_BUY_SELL_RATIO:
        return False, f"Relación compras/ventas baja: {ratio:.2f}", 0
    expected_m5 = pair.volume_h1 / 12 if pair.volume_h1 > 0 else 0
    burst = pair.volume_m5 / expected_m5 if expected_m5 > 0 else 0
    if burst < MIN_VOLUME_BURST:
        return False, f"Sin pico de volumen de 5m: {burst:.2f}x", 0

    # This is a proxy signal, NOT a true one-hour high breakout.
    score = min(100.0, 35 + min(pair.price_change_h1, 30) * 0.8 + min((ratio - 1) * 15, 20) + min((burst - 1) * 8, 20))
    reason = (
        f"Señal proxy: cambio 1h {pair.price_change_h1:.1f}%, "
        f"compras/ventas {ratio:.2f}, pico volumen 5m {burst:.2f}x; "
        "NO confirma ruptura del máximo horario"
    )
    return True, reason, score


def estimate_paper_slippage(pair: MarketPair, notional: float) -> float:
    """A deliberately simple constant paper-cost assumption, in percent."""
    return PAPER_SLIPPAGE_PCT


class PaperBot:
    def __init__(self, store: Store, client: DataClient):
        self.store = store
        self.client = client

    @staticmethod
    def _normalize_pair_result(result: Any, address: str | None = None) -> TokenPairResult:
        if isinstance(result, MarketPair):
            result = TokenPairResult(ProviderStatus.FOUND, result)
        if result is None:
            return TokenPairResult(ProviderStatus.NOT_FOUND)
        if not isinstance(result, TokenPairResult) or not isinstance(result.status, ProviderStatus):
            return TokenPairResult(ProviderStatus.MALFORMED)
        if result.status is not ProviderStatus.FOUND:
            return result if result.pair is None else TokenPairResult(ProviderStatus.MALFORMED)
        pair = result.pair
        if (not isinstance(pair, MarketPair) or not pair.token_address
                or (address is not None and pair.token_address != address)
                or type(pair.price_usd) not in (float, int)):
            return TokenPairResult(ProviderStatus.MALFORMED)
        if not result.has_valid_price:
            return TokenPairResult(ProviderStatus.INVALID_PRICE)
        return result

    def _evaluate_exit(self, row: sqlite3.Row, pair: MarketPair) -> None:
        entry = row["entry_price"]
        change = (pair.price_usd / entry) - 1
        age_min = (
            datetime.now(timezone.utc) - datetime.fromisoformat(row["opened_at"])
        ).total_seconds() / 60
        reason = None
        if change <= -STOP_LOSS_PCT:
            reason = f"Stop-loss alcanzado ({change*100:.1f}%)"
        elif change >= TAKE_PROFIT_PCT:
            reason = f"Objetivo de ganancia alcanzado ({change*100:.1f}%)"
        elif age_min >= MAX_HOLD_MINUTES:
            reason = f"Tiempo máximo de permanencia ({age_min:.0f} min)"
        else:
            avg_m5 = pair.volume_h1 / 12 if pair.volume_h1 > 0 else 0
            if avg_m5 > 0 and pair.volume_m5 <= avg_m5 * (1 - VOLUME_DROP_EXIT_PCT / 100):
                reason = (
                    f"Volumen 5m cayó al menos {VOLUME_DROP_EXIT_PCT:.0f}% "
                    "frente al promedio horario"
                )
        if reason:
            slip = estimate_paper_slippage(pair, row["notional"])
            self.store.close_trade(row, pair.price_usd, reason, slip)
            closed = self.store.conn.execute(
                "SELECT pnl_usd,pnl_pct FROM trades WHERE id=?", (row["id"],)
            ).fetchone()
            log.info(
                "CIERRE %s | PnL %+.2f USD (%+.2f%%) | %s",
                row["symbol"],
                closed["pnl_usd"],
                closed["pnl_pct"],
                reason,
            )

    def _query_pair(self, address: str) -> TokenPairResult:
        try:
            result = self.client.token_pair(address)
        except (requests.exceptions.JSONDecodeError, json.JSONDecodeError, DexPayloadError):
            return TokenPairResult(ProviderStatus.MALFORMED)
        except (requests.RequestException, ConnectionError, TimeoutError):
            return TokenPairResult(ProviderStatus.PROVIDER_ERROR)
        return self._normalize_pair_result(result, address)

    @staticmethod
    def _count_observation(metrics: CycleMetrics, result: TokenPairResult) -> None:
        if result.status in (ProviderStatus.NOT_FOUND, ProviderStatus.INVALID_PRICE):
            metrics.empty_responses += 1
        elif result.status is ProviderStatus.PROVIDER_ERROR:
            metrics.provider_errors += 1
        elif result.status is ProviderStatus.MALFORMED:
            metrics.malformed += 1

    def _healthcheck(self, metrics: CycleMetrics) -> None:
        result = self._query_pair(DEX_HEALTHCHECK_TOKEN)
        metrics.health_ok = result.has_valid_price
        self._count_observation(metrics, result)

    @contextmanager
    def _tracked_cycle(self) -> Iterator[CycleMetrics]:
        metrics = CycleMetrics()
        cycle_id = self.store.start_cycle()
        try:
            yield metrics
        except Exception as exc:
            metrics.unexpected_errors += 1
            log.error("Error inesperado en ciclo: %s", type(exc).__name__)
        except BaseException:
            metrics.unexpected_errors += 1
            raise
        finally:
            status = "INVALID" if metrics.unexpected_errors else ("DEGRADED" if metrics.degraded else "OK")
            health = {None: "not_run", True: "ok", False: "fail"}[metrics.health_ok]
            notes = (
                f"healthcheck={health}; consulted={metrics.positions_consulted}; "
                f"empty={metrics.empty_responses}; provider_errors={metrics.provider_errors}; "
                f"malformed={metrics.malformed}; unexpected={metrics.unexpected_errors}; "
                f"degraded={metrics.degraded}"
            )
            for attempt in range(3):
                try:
                    self.store.finish_cycle(
                        cycle_id,
                        status=status,
                        profiles_count=metrics.profiles_count,
                        unique_tokens=metrics.unique_tokens,
                        cache_hits=metrics.cache_hits,
                        candidates_evaluated=metrics.candidates_evaluated,
                        provider_errors=metrics.provider_errors + metrics.malformed,
                        empty_responses=metrics.empty_responses,
                        missing_prices=metrics.missing_prices,
                        rpc_errors=metrics.rpc_errors,
                        notes=notes,
                    )
                    break
                except Exception as exc:
                    code = getattr(exc, "sqlite_errorcode", 0) or 0
                    transient = isinstance(exc, sqlite3.OperationalError) and (
                        (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                        or (not code and str(exc) in ("database is locked", "database table is locked"))
                    )
                    if not transient or attempt == 2:
                        log.error("No se pudo finalizar el ciclo %s: %s", cycle_id, type(exc).__name__)
                        break

    def update_positions(self) -> None:
        with self._tracked_cycle() as metrics:
            self._healthcheck(metrics)
            missing = self._update_positions(metrics)
            self._confirm_cycle(metrics, missing, [])

    def _update_positions(self, metrics: CycleMetrics) -> list[sqlite3.Row]:
        missing = []
        for row in self.store.open_positions():
            try:
                metrics.positions_consulted += 1
                result = self._query_pair(row["token_address"])
                self._count_observation(metrics, result)
                if result.has_valid_price and result.pair is not None:
                    self.store.update_open_trade(row, result.pair)
                    self._evaluate_exit(row, result.pair)
                elif result.status in (ProviderStatus.NOT_FOUND, ProviderStatus.INVALID_PRICE):
                    missing.append(row)
                else:
                    self.store.set_price_status(row["id"], result.status.value)
            except Exception as exc:
                metrics.unexpected_errors += 1
                log.warning("Error inesperado al actualizar posición %s: %s",
                            row["id"], type(exc).__name__)
        return missing

    def _confirm_cycle(
        self,
        metrics: CycleMetrics,
        missing: list[sqlite3.Row],
        entries: list[tuple[MarketPair, str, float]],
        *,
        scanned: bool = False,
        snapshot: bool = False,
    ) -> None:
        metrics.missing_prices += self.store.confirm_cycle_decisions(
            missing, entries, healthy=metrics.allows_confirmations, scanned=scanned, snapshot=snapshot
        )

    def scan(self) -> None:
        with self._tracked_cycle() as metrics:
            self._healthcheck(metrics)
            entries = self._scan(metrics)
            self._confirm_cycle(metrics, [], entries, scanned=True)

    def _scan(self, metrics: CycleMetrics) -> list[tuple[MarketPair, str, float]]:
        entries = []
        try:
            profiles = self.client.latest_profiles()
        except (requests.exceptions.JSONDecodeError, json.JSONDecodeError, DexPayloadError):
            metrics.malformed += 1
            return entries
        except (requests.RequestException, ConnectionError, TimeoutError):
            metrics.provider_errors += 1
            return entries
        if not isinstance(profiles, list):
            metrics.malformed += 1
            log.warning("Estructura inesperada en perfiles DEX")
            return entries
        metrics.profiles_count = len(profiles)
        seen_addresses: set[str] = set()
        for profile in profiles:
            if not isinstance(profile, dict):
                metrics.malformed += 1
                continue
            address = profile.get("tokenAddress")
            if not is_valid_token_address(address) or address in seen_addresses:
                continue
            seen_addresses.add(address)
            if address == DEX_HEALTHCHECK_TOKEN:
                continue
            metrics.unique_tokens += 1
            if self.store.has_traded(address):
                continue
            if self.store.has_recent_evaluation(address):
                metrics.cache_hits += 1
                continue
            if metrics.candidates_evaluated >= MAX_CANDIDATES_PER_CYCLE:
                continue
            metrics.candidates_evaluated += 1
            try:
                entry = self._evaluate_candidate(address, metrics)
                if entry is not None:
                    entries.append(entry)
            except RpcEvaluationError as exc:
                metrics.rpc_errors += 1
                log.warning("No se pudo verificar riesgo de %s: %s", address[:8], type(exc).__name__)
            except Exception as exc:
                metrics.unexpected_errors += 1
                log.warning(
                    "Error procesando %s: %s",
                    address[:8],
                    type(exc).__name__,
                )
        log.info(
            "Escaneo terminado. Perfiles Solana=%d; candidatos revisados=%d",
            metrics.profiles_count, metrics.candidates_evaluated,
        )
        return entries

    def _evaluate_candidate(
        self, address: str, metrics: CycleMetrics
    ) -> tuple[MarketPair, str, float] | None:
        result = self._query_pair(address)
        self._count_observation(metrics, result)
        if result.status in (ProviderStatus.PROVIDER_ERROR, ProviderStatus.MALFORMED):
            return None
        pair = result.pair
        if pair is None:
            reason = (
                "Sin pares disponibles" if result.status is ProviderStatus.NOT_FOUND
                else "Sin precio utilizable"
            )
            self.store.record_token_evaluation(address, None, "FILTERED", reason, 0.0)
            return None
        passed, signal_reason, score = score_pair(pair)
        if not passed:
            if self.store.record_token_evaluation(address, pair, "FILTERED", signal_reason, score):
                log.info("FILTRO %s | %s", pair.symbol, signal_reason)
            return None
        try:
            risk = self.client.basic_token_risk(address)
        except (requests.RequestException, ConnectionError, TimeoutError, json.JSONDecodeError) as exc:
            raise RpcEvaluationError("Consulta RPC fallida") from exc
        if (not isinstance(risk, tuple) or len(risk) != 2
                or type(risk[0]) is not bool or not isinstance(risk[1], str)):
            raise RpcEvaluationError("Resultado de riesgo RPC inválido")
        risk_ok, risk_reason = risk
        if not risk_ok:
            if self.store.record_token_evaluation(address, pair, "SKIPPED", risk_reason, score):
                log.info("DESCARTE %s | Control de riesgo", pair.symbol)
            return None
        return pair, f"{signal_reason}. Riesgo: {risk_reason}", score

    def cycle(self) -> None:
        with self._tracked_cycle() as metrics:
            self._healthcheck(metrics)
            missing = self._update_positions(metrics)
            entries = self._scan(metrics)
            self._confirm_cycle(metrics, missing, entries, scanned=True, snapshot=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Bot Solana de paper trading (nunca envía órdenes reales)")
    parser.add_argument("--once", action="store_true", help="Ejecuta un solo ciclo y termina")
    parser.add_argument("--interval", type=int, default=POLL_SECONDS, help="Segundos entre ciclos (mínimo 30)")
    parser.add_argument("--reset", action="store_true", help="Borra la base de datos y reinicia el saldo virtual")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.reset and DB_PATH.exists():
        DB_PATH.unlink()
    store = Store(DB_PATH)
    bot = PaperBot(store, DataClient())
    log.info("SOLANA PAPER BOT v0.1 — SOLO SIMULACIÓN; NO USA BILLETERA NI FIRMA TRANSACCIONES")
    log.info("Saldo virtual inicial: $%.2f | DB: %s", safe_float(store.get_state("initial_cash")), DB_PATH)
    if args.once:
        bot.cycle()
        return 0
    interval = max(30, args.interval)
    try:
        while True:
            started = time.time()
            bot.cycle()
            time.sleep(max(5, interval - (time.time() - started)))
    except KeyboardInterrupt:
        log.info("Bot detenido por el usuario")
        return 0
    finally:
        store.conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
