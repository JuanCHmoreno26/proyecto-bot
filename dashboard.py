
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

# --------------------------- Configuracion ---------------------------
ROOT = Path(__file__).resolve().parent

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except ImportError:
    pass

DB_PATH = Path(os.getenv("BOT_DB_PATH", str(ROOT / "bot_data.sqlite3")))
if not DB_PATH.is_absolute():
    DB_PATH = (ROOT / DB_PATH).resolve()

POLL_SECONDS = max(30, int(os.getenv("POLL_SECONDS", "60")))
REFRESH_SECONDS = 10
PAPER_SLIPPAGE_PCT = max(0.0, float(os.getenv("PAPER_SLIPPAGE_PCT", "0.30")))
PAPER_FEE_PCT = max(0.0, float(os.getenv("PAPER_FEE_PCT", "0.25")))

try:
    LOCAL_TZ = ZoneInfo("America/Bogota")
except Exception:
    LOCAL_TZ = timezone.utc

st.set_page_config(
    page_title="Solana Paper Bot",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.title("📈 Solana Paper Trading Bot")
st.caption(
    "Centro de control · Datos de mercado · Operaciones simuladas · "
    "Sin billeteras ni transacciones reales"
)

with st.sidebar:
    st.header("🎛️ Centro de control")
    st.info("MODO SIMULACIÓN · PAPER TRADING")
    st.caption("No firma ni envía transacciones a la blockchain.")
    st.divider()
    st.write(f"**Escáner:** cada {POLL_SECONDS} segundos")
    st.write(f"**Dashboard:** cada {REFRESH_SECONDS} segundos")
    st.divider()
    st.subheader("Base de datos")
    st.code(DB_PATH.name, language=None)
    st.caption("No muevas ni elimines la base de datos mientras el bot esté funcionando.")
    st.divider()
    st.markdown("[🔎 Explorar DEX Screener](https://dexscreener.com/solana)")
    st.markdown("[🔗 Consultar Solscan](https://solscan.io/)")


# --------------------------- Funciones ---------------------------
def number(value: object, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if pd.notna(result) else default
    except (TypeError, ValueError):
        return default


def money(value: float) -> str:
    return f"${value:,.2f}"


def parse_utc(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)
        return result.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def local_time(value: object) -> str:
    result = parse_utc(value)
    return result.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S") if result else "—"


def localize_columns(frame: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    result = frame.copy()
    for column in columns:
        if column in result.columns:
            result[column] = result[column].apply(local_time)
    return result


def load_tables():
    """Lee las tablas reales de bot.py en modo solo lectura."""
    if not DB_PATH.exists():
        raise FileNotFoundError(str(DB_PATH))

    uri = DB_PATH.resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True, timeout=10) as con:
        con.row_factory = sqlite3.Row
        rows = con.execute("SELECT key, value FROM bot_state").fetchall()
        state = {row["key"]: row["value"] for row in rows}
        trades = pd.read_sql_query("SELECT * FROM trades ORDER BY id DESC", con)
        opportunities = pd.read_sql_query(
            "SELECT id, seen_at, token_address, symbol, decision, reason, score "
            "FROM opportunities ORDER BY id DESC LIMIT 1000", con
        )
        snapshots = pd.read_sql_query(
            "SELECT * FROM snapshots ORDER BY id ASC", con
        )
    return state, trades, opportunities, snapshots


def profit_factor(pnl: pd.Series) -> float:
    gains = float(pnl[pnl > 0].sum())
    losses = abs(float(pnl[pnl < 0].sum()))
    if losses:
        return gains / losses
    return float("inf") if gains > 0 else 0.0


# ----------------------- Panel con refresco -----------------------
@st.fragment(run_every=REFRESH_SECONDS)
def live_dashboard() -> None:
    try:
        state, trades, opportunities, snapshots = load_tables()
    except FileNotFoundError:
        st.warning("No existe bot_data.sqlite3. Inicia el motor con start_panel.bat.")
        return
    except (sqlite3.Error, pd.errors.DatabaseError, OSError) as exc:
        st.error(f"No se pudo leer la base de datos: {exc}")
        st.info("Comprueba la ruta de bot_data.sqlite3 y que no se haya movido la carpeta.")
        return

    # Capital y operaciones
    initial = number(state.get("initial_cash"), 133.70)
    cash = number(state.get("cash"), initial)

    if not trades.empty and "status" in trades.columns:
        opened = trades[trades["status"] == "OPEN"].copy()
        closed = trades[trades["status"] == "CLOSED"].copy()
    else:
        opened, closed = pd.DataFrame(), pd.DataFrame()

    if not opened.empty:
        needed = {"quantity", "last_price", "notional", "entry_fee", "entry_price"}
        missing = needed - set(opened.columns)
        if missing:
            st.error("Faltan columnas en trades: " + ", ".join(sorted(missing)))
            return

        for col in needed:
            opened[col] = pd.to_numeric(opened[col], errors="coerce").fillna(0.0)

        opened["market_value"] = opened["quantity"] * opened["last_price"]
        exit_price = opened["last_price"] * (1 - PAPER_SLIPPAGE_PCT / 100)
        proceeds = opened["quantity"] * exit_price
        exit_fee = proceeds * PAPER_FEE_PCT / 100
        opened["estimated_net_pnl"] = (
            proceeds - exit_fee - opened["notional"] - opened["entry_fee"]
        )
        opened["variation_pct"] = 0.0
        valid_entry = opened["entry_price"] > 0
        opened.loc[valid_entry, "variation_pct"] = (
            opened.loc[valid_entry, "last_price"] /
            opened.loc[valid_entry, "entry_price"] - 1
        ) * 100

        market_value = float(opened["market_value"].sum())
        floating_pnl = float(opened["estimated_net_pnl"].sum())
    else:
        market_value, floating_pnl = 0.0, 0.0

    # Equidad marcada a mercado: misma definición que Store.equity() en bot.py.
    equity = cash + market_value
    return_pct = (equity / initial - 1) * 100 if initial > 0 else 0.0

    if not closed.empty and "pnl_usd" in closed.columns:
        pnl = pd.to_numeric(closed["pnl_usd"], errors="coerce").fillna(0.0)
        realized_pnl = float(pnl.sum())
        wins, losses = pnl[pnl > 0], pnl[pnl < 0]
        win_rate = len(wins) / len(closed) * 100
        pf = profit_factor(pnl)
        avg_win = float(wins.mean()) if not wins.empty else 0.0
        avg_loss = float(losses.mean()) if not losses.empty else 0.0
    else:
        realized_pnl, win_rate, pf, avg_win, avg_loss = 0.0, 0.0, 0.0, 0.0, 0.0

    # Pulso real: bot.py agrega un snapshot al terminar cada ciclo.
    latest = snapshots.iloc[-1] if not snapshots.empty else None
    last_cycle = parse_utc(latest.get("captured_at")) if latest is not None else None
    age = max(0, (datetime.now(timezone.utc) - last_cycle).total_seconds()) if last_cycle else None
    stale_after = max(180, POLL_SECONDS * 3)

    if age is None:
        st.warning("⏳ Aún no hay ciclos registrados. El panel está conectado, pero no puede confirmar actividad del motor.")
    elif age <= stale_after:
        st.success(
            f"🟢 Último ciclo reciente · hace {int(age)} s · "
            f"{last_cycle.astimezone(LOCAL_TZ).strftime('%H:%M:%S')} (hora Colombia)"
        )
    else:
        st.warning(f"🟠 Sin actividad reciente · último ciclo hace {int(age / 60)} min. Revisa bot.log o la terminal.")

    # Indicadores superiores
    st.subheader("📊 Indicadores principales")
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Capital inicial", money(initial))
    c2.metric("Equity actual", money(equity), f"{return_pct:+.2f}%")
    c3.metric("Efectivo disponible", money(cash))
    c4.metric("PnL realizado", f"{realized_pnl:+,.2f} USD")
    c5.metric("Posiciones abiertas", str(len(opened)), f"PnL flotante est. {floating_pnl:+.2f} USD")

    tab_summary, tab_positions, tab_trades, tab_opps, tab_system = st.tabs(
        ["📊 Resumen", "🟢 Posiciones", "📚 Operaciones", "🔎 Oportunidades", "⚙️ Sistema"]
    )

    # Resumen y rendimiento
    with tab_summary:
        st.subheader("Evolución del capital")
        if not snapshots.empty and {"captured_at", "equity"}.issubset(snapshots.columns):
            chart = snapshots[["captured_at", "equity"]].copy()
            chart["equity"] = pd.to_numeric(chart["equity"], errors="coerce")
            chart["captured_at"] = pd.to_datetime(
                chart["captured_at"], errors="coerce", utc=True
            ).dt.tz_convert(LOCAL_TZ)
            chart = chart.dropna(subset=["captured_at", "equity"]).set_index("captured_at")
            if not chart.empty:
                st.line_chart(chart["equity"], height=300)
            else:
                st.info("Todavía no hay datos suficientes para el gráfico.")
        else:
            st.info("El gráfico aparecerá después del primer ciclo del bot.")

        st.divider()
        st.subheader("Rendimiento de la estrategia")
        a, b, c, d, e = st.columns(5)
        a.metric("Operaciones cerradas", str(len(closed)))
        b.metric("Tasa de acierto", f"{win_rate:.2f}%")
        c.metric("Profit factor", "∞" if pf == float("inf") else f"{pf:.2f}")
        d.metric("Ganancia media", f"{avg_win:+.2f} USD")
        e.metric("Pérdida media", f"{avg_loss:+.2f} USD")

        if not opportunities.empty:
            counts = opportunities.groupby("decision").size().rename("Cantidad").reset_index()
            st.subheader("Decisiones del escáner · últimas 1.000 evaluaciones")
            st.dataframe(counts, use_container_width=True, hide_index=True)
        st.caption("La tasa de acierto no basta: revisa también PnL neto, comisiones, deslizamiento y pérdidas máximas.")

    # Posiciones abiertas
    with tab_positions:
        st.subheader("Posiciones abiertas")
        if opened.empty:
            st.info("No hay posiciones abiertas en este momento.")
        else:
            cols = [
                "id", "symbol", "entry_price", "last_price", "notional",
                "market_value", "estimated_net_pnl", "variation_pct", "opened_at",
            ]
            view = opened[[c for c in cols if c in opened.columns]].copy()
            view = localize_columns(view, ["opened_at"])
            view = view.rename(columns={
                "id": "ID", "symbol": "Token", "entry_price": "Precio entrada",
                "last_price": "Último precio", "notional": "Invertido USD",
                "market_value": "Valor actual USD", "estimated_net_pnl": "PnL neto estimado USD",
                "variation_pct": "Variación %", "opened_at": "Abierta (Colombia)",
            })
            st.dataframe(view, use_container_width=True, hide_index=True)
            st.caption("PnL flotante estimado con la comisión y el deslizamiento configurados; el cierre real puede variar.")
            st.download_button(
                "📥 Descargar posiciones CSV",
                opened.to_csv(index=False).encode("utf-8-sig"),
                "posiciones_abiertas.csv", "text/csv",
            )

    # Historial
    with tab_trades:
        st.subheader("Historial de operaciones")
        if trades.empty:
            st.info("Todavía no hay operaciones simuladas.")
        else:
            status = st.selectbox("Filtrar por estado", ["Todas", "OPEN", "CLOSED"], key="trade_status_filter")
            view = trades.copy()
            if status != "Todas" and "status" in view.columns:
                view = view[view["status"] == status]
            display = localize_columns(view, ["opened_at", "closed_at"])
            st.dataframe(display, use_container_width=True, hide_index=True)
            st.download_button(
                "📥 Descargar historial CSV",
                view.to_csv(index=False).encode("utf-8-sig"),
                "historial_operaciones.csv", "text/csv",
            )

    # Oportunidades
    with tab_opps:
        st.subheader("Oportunidades detectadas y descartadas")
        st.caption("Se muestran las últimas 1.000 evaluaciones. Un token puede repetirse porque el escáner lo revisa en ciclos distintos.")
        if opportunities.empty:
            st.info("Aún no hay oportunidades registradas.")
        else:
            left, right = st.columns([1, 2])
            options = ["Todas"] + sorted(opportunities["decision"].dropna().astype(str).unique().tolist())
            with left:
                decision = st.selectbox("Filtrar decisión", options, key="opportunity_decision_filter")
            with right:
                search = st.text_input("Buscar símbolo o dirección", placeholder="Ej.: BONK o dirección del token")

            view = opportunities.copy()
            if decision != "Todas":
                view = view[view["decision"] == decision]
            if search.strip():
                needle = search.strip()
                by_symbol = view["symbol"].astype(str).str.contains(needle, case=False, na=False, regex=False)
                by_address = view["token_address"].astype(str).str.contains(needle, case=False, na=False, regex=False)
                view = view[by_symbol | by_address]

            display = localize_columns(view, ["seen_at"]).rename(columns={"seen_at": "Fecha (Colombia)"})
            st.dataframe(display, use_container_width=True, hide_index=True)
            st.download_button(
                "📥 Descargar oportunidades CSV",
                view.to_csv(index=False).encode("utf-8-sig"),
                "oportunidades.csv", "text/csv",
            )

    # Sistema
    with tab_system:
        st.subheader("Estado del sistema")
        x, y, z = st.columns(3)
        x.metric("Intervalo del escáner", f"{POLL_SECONDS} s")
        y.metric("Actualización del panel", f"{REFRESH_SECONDS} s")
        z.metric("Posiciones abiertas", str(len(opened)))
        st.divider()
        st.write("**Último ciclo registrado (hora Colombia)**")
        st.write(local_time(latest.get("captured_at")) if latest is not None else "Sin ciclos registrados.")
        if latest is not None and "open_positions" in latest.index:
            st.write(f"Posiciones abiertas en ese ciclo: {latest.get('open_positions', '—')}")
        st.divider()
        st.write("**Ubicación de la base de datos**")
        st.code(str(DB_PATH), language=None)
        if DB_PATH.exists():
            st.write(f"Tamaño del archivo principal: {DB_PATH.stat().st_size / (1024 * 1024):.2f} MB")
        st.write("**Archivos útiles**")
        st.markdown(
            "- `bot.log`: salida del motor, si el lanzador la genera.\n"
            "- `bot_error.log`: errores del proceso, si el lanzador los genera.\n"
            "- `bot.pid`: identificador del proceso iniciado por el lanzador."
        )
        st.warning("Este proyecto solo simula operaciones. Los filtros no garantizan que un token sea seguro; las comisiones y el deslizamiento son supuestos de simulación.")


live_dashboard()
