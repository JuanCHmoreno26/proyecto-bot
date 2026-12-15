"""Solana Paper Trading Bot v0.1 — simulated trading only.

Uses public market data from DEX Screener and read-only Solana RPC checks.
It NEVER signs transactions or connects to a wallet.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
DB_PATH = Path(os.getenv("BOT_DB_PATH", str(ROOT / "bot_data.sqlite3")))
DEX_BASE = "https://api.dexscreener.com"
SOLANA_RPC = os.getenv("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")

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

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("solana-paper-bot")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        result = float(value)
        return result if result == result else default
    except (TypeError, ValueError):
        return default


def parse_time_ms(value: Any) -> float | None:
    number = safe_float(value, -1)
    return number / 1000 if number > 0 else None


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
        base = raw.get("baseToken") or {}
        token_address = str(base.get("address") or "")
        price = safe_float(raw.get("priceUsd"))
        if not token_address or price <= 0:
            return None
        txns = raw.get("txns") or {}
        volume = raw.get("volume") or {}
        changes = raw.get("priceChange") or {}
        liquidity = raw.get("liquidity") or {}
        h1_txns = txns.get("h1") or {}
        return cls(
            token_address=token_address,
            symbol=str(base.get("symbol") or "UNKNOWN")[:20],
            name=str(base.get("name") or "Unknown")[:80],
            pair_address=str(raw.get("pairAddress") or ""),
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


class Store:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.init_schema()

    def init_schema(self) -> None:
        self.conn.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS bot_state (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS opportunities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                seen_at TEXT NOT NULL, token_address TEXT NOT NULL,
                symbol TEXT NOT NULL, decision TEXT NOT NULL,
                reason TEXT NOT NULL, score REAL NOT NULL,
                metrics_json TEXT NOT NULL
            );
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
            );
            CREATE TABLE IF NOT EXISTS snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                captured_at TEXT NOT NULL, cash REAL NOT NULL,
                equity REAL NOT NULL, open_positions INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);
            CREATE INDEX IF NOT EXISTS idx_opp_seen ON opportunities(seen_at);
            """
        )
        self.conn.commit()
        if self.get_state("cash") is None:
            self.set_state("cash", INITIAL_CASH)
        if self.get_state("initial_cash") is None:
            self.set_state("initial_cash", INITIAL_CASH)

    def get_state(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM bot_state WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_state(self, key: str, value: Any) -> None:
        self.conn.execute(
            "INSERT INTO bot_state(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )
        self.conn.commit()

    @property
    def cash(self) -> float:
        return safe_float(self.get_state("cash"), INITIAL_CASH)

    @cash.setter
    def cash(self, value: float) -> None:
        self.set_state("cash", round(value, 8))

    def add_opportunity(self, pair: MarketPair, decision: str, reason: str, score: float) -> None:
        self.conn.execute(
            "INSERT INTO opportunities(seen_at,token_address,symbol,decision,reason,score,metrics_json) "
            "VALUES(?,?,?,?,?,?,?)",
            (utc_now(), pair.token_address, pair.symbol, decision, reason, score,
             json.dumps(pair.metrics(), ensure_ascii=False)),
        )
        self.conn.commit()

    def open_positions(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM trades WHERE status='OPEN' ORDER BY id").fetchall()

    def has_traded(self, token_address: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM trades WHERE token_address=? LIMIT 1", (token_address,)
        ).fetchone() is not None

    def open_trade(self, pair: MarketPair, notional: float, slippage_pct: float) -> str:
        slip = slippage_pct / 100
        entry_price = pair.price_usd * (1 + slip)
        quantity = notional / entry_price
        entry_fee = notional * PAPER_FEE_PCT / 100
        if self.cash < notional + entry_fee:
            return "Insufficient virtual cash"
        self.cash = self.cash - notional - entry_fee
        self.conn.execute(
            "INSERT INTO trades(token_address,symbol,opened_at,entry_price,quantity,notional,"
            "entry_fee,last_price,status,slippage_pct) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (pair.token_address, pair.symbol, utc_now(), entry_price, quantity,
             notional, entry_fee, pair.price_usd, "OPEN", slippage_pct),
        )
        self.conn.commit()
        return "opened"

    def update_open_trade(self, row: sqlite3.Row, pair: MarketPair) -> None:
        self.conn.execute("UPDATE trades SET last_price=? WHERE id=?", (pair.price_usd, row["id"]))
        self.conn.commit()

    def close_trade(self, row: sqlite3.Row, market_price: float, reason: str, slippage_pct: float) -> None:
        exit_price = market_price * (1 - slippage_pct / 100)
        proceeds = row["quantity"] * exit_price
        exit_fee = proceeds * PAPER_FEE_PCT / 100
        self.cash = self.cash + proceeds - exit_fee
        pnl = proceeds - exit_fee - row["notional"] - row["entry_fee"]
        cost_basis = row["notional"] + row["entry_fee"]
        pnl_pct = (pnl / cost_basis * 100) if cost_basis else 0.0
        self.conn.execute(
            "UPDATE trades SET closed_at=?,exit_price=?,exit_fee=?,pnl_usd=?,pnl_pct=?,"
            "last_price=?,status='CLOSED',exit_reason=?,slippage_pct=? WHERE id=?",
            (utc_now(), exit_price, exit_fee, pnl, pnl_pct, market_price, reason, slippage_pct, row["id"]),
        )
        self.conn.commit()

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
        self.conn.commit()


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
            data = data.get("profiles") or data.get("data") or []
        return [x for x in data if isinstance(x, dict) and x.get("chainId") == "solana"] if isinstance(data, list) else []

    def pairs_for_token(self, address: str) -> list[dict[str, Any]]:
        data = self.get_json(f"{DEX_BASE}/token-pairs/v1/solana/{address}")
        return data if isinstance(data, list) else []

    def token_pair(self, address: str) -> MarketPair | None:
        raw_pairs = self.pairs_for_token(address)
        parsed = [MarketPair.from_dex(p) for p in raw_pairs]
        parsed = [p for p in parsed if p is not None]
        return max(parsed, key=lambda p: p.liquidity_usd) if parsed else None

    def solana_rpc(self, method: str, params: list[Any]) -> dict[str, Any]:
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        response = self.session.post(SOLANA_RPC, json=payload, timeout=20)
        response.raise_for_status()
        body = response.json()
        if "error" in body:
            raise RuntimeError(str(body["error"]))
        return body.get("result") or {}

    def basic_token_risk(self, mint: str) -> tuple[bool, str]:
        """Conservative read-only checks; unknown data blocks entry.

        Checks mint/freeze authority and a rough top-10 token-account share.
        Largest token accounts are NOT equivalent to unique wallet owners.
        LP lock and sellability are not verified by this lightweight check.
        """
        try:
            info = self.solana_rpc("getAccountInfo", [mint, {"encoding": "jsonParsed", "commitment": "confirmed"}])
            value = (info.get("value") or {})
            parsed = ((value.get("data") or {}).get("parsed") or {}).get("info") or {}
            if not parsed:
                return False, "Riesgo desconocido: RPC no devolvió datos parsed del mint"
            mint_authority = parsed.get("mintAuthority")
            freeze_authority = parsed.get("freezeAuthority")
            if mint_authority:
                return False, "Descartado: mint authority sigue activa"
            if freeze_authority:
                return False, "Descartado: freeze authority sigue activa"

            supply_result = self.solana_rpc("getTokenSupply", [mint, {"commitment": "confirmed"}])
            supply_info = supply_result.get("value") or {}
            supply = safe_float(supply_info.get("uiAmount"))
            if supply <= 0:
                return False, "Riesgo desconocido: suministro no disponible"
            largest_result = self.solana_rpc("getTokenLargestAccounts", [mint, {"commitment": "confirmed"}])
            accounts = (largest_result.get("value") or [])
            top10 = sum(safe_float(x.get("uiAmount")) for x in accounts[:10])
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
        except Exception as exc:
            return False, f"Riesgo desconocido: no se pudo verificar en Solana RPC ({exc})"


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

    def update_positions(self) -> None:
        for row in self.store.open_positions():
            try:
                pair = self.client.token_pair(row["token_address"])
                if not pair or pair.price_usd <= 0:
                    log.warning("Sin precio para posición %s; se conserva último precio", row["symbol"])
                    continue
                self.store.update_open_trade(row, pair)
                entry = row["entry_price"]
                change = (pair.price_usd / entry) - 1
                age_min = (datetime.now(timezone.utc) - datetime.fromisoformat(row["opened_at"])).total_seconds() / 60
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
                        reason = f"Volumen 5m cayó al menos {VOLUME_DROP_EXIT_PCT:.0f}% frente al promedio horario"
                if reason:
                    slip = estimate_paper_slippage(pair, row["notional"])
                    self.store.close_trade(row, pair.price_usd, reason, slip)
                    closed = self.store.conn.execute("SELECT pnl_usd,pnl_pct FROM trades WHERE id=?", (row["id"],)).fetchone()
                    log.info("CIERRE %s | PnL %+.2f USD (%+.2f%%) | %s", row["symbol"], closed["pnl_usd"], closed["pnl_pct"], reason)
            except Exception as exc:
                log.warning("No se pudo actualizar %s: %s", row["symbol"], exc)

    def scan(self) -> None:
        try:
            profiles = self.client.latest_profiles()
        except Exception as exc:
            log.error("No se pudo consultar DEX Screener: %s", exc)
            return
        seen_addresses: set[str] = set()
        scanned = 0
        for profile in profiles:
            address = str(profile.get("tokenAddress") or "")
            if not address or address in seen_addresses:
                continue
            seen_addresses.add(address)
            if self.store.has_traded(address):
                continue
            scanned += 1
            if scanned > MAX_CANDIDATES_PER_CYCLE:
                break
            try:
                pair = self.client.token_pair(address)
                if not pair:
                    continue
                passed, signal_reason, score = score_pair(pair)
                if not passed:
                    self.store.add_opportunity(pair, "FILTERED", signal_reason, score)
                    log.info("FILTRO %s | %s", pair.symbol, signal_reason)
                    continue
                risk_ok, risk_reason = self.client.basic_token_risk(pair.token_address)
                if not risk_ok:
                    self.store.add_opportunity(pair, "SKIPPED", risk_reason, score)
                    log.info("DESCARTE %s | %s", pair.symbol, risk_reason)
                    continue
                open_positions = self.store.open_positions()
                if len(open_positions) >= MAX_OPEN_POSITIONS:
                    reason = "Límite de posiciones abiertas alcanzado"
                    self.store.add_opportunity(pair, "SKIPPED", reason, score)
                    continue
                equity = self.store.equity()
                invested = sum(r["notional"] for r in open_positions)
                if invested + equity * POSITION_PCT > equity * MAX_TOTAL_EXPOSURE_PCT:
                    reason = "Límite de exposición total alcanzado"
                    self.store.add_opportunity(pair, "SKIPPED", reason, score)
                    continue
                notional = min(self.store.cash / (1 + PAPER_FEE_PCT / 100), equity * POSITION_PCT)
                if notional < 1:
                    self.store.add_opportunity(pair, "SKIPPED", "Capital virtual disponible menor a $1", score)
                    continue
                slip = estimate_paper_slippage(pair, notional)
                if slip > MAX_SLIPPAGE_PCT:
                    self.store.add_opportunity(pair, "SKIPPED", f"Deslizamiento simulado {slip:.2f}% supera límite", score)
                    continue
                result = self.store.open_trade(pair, notional, slip)
                if result == "opened":
                    self.store.add_opportunity(pair, "PAPER_BUY", f"{signal_reason}. Riesgo: {risk_reason}", score)
                    log.info("COMPRA SIMULADA %s | $%.2f | score %.1f", pair.symbol, notional, score)
                else:
                    self.store.add_opportunity(pair, "SKIPPED", result, score)
            except Exception as exc:
                log.warning("Error procesando %s: %s", address[:8], exc)
        log.info("Escaneo terminado. Perfiles Solana=%d; candidatos revisados=%d", len(profiles), scanned)

    def cycle(self) -> None:
        self.update_positions()
        self.scan()
        self.store.snapshot()
        log.info("Balance efectivo $%.2f | Equity $%.2f | Posiciones abiertas %d",
                 self.store.cash, self.store.equity(), len(self.store.open_positions()))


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
