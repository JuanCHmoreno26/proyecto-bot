# Solana Paper Trading Bot v0.1

Bot educativo de **paper trading** sobre tokens de Solana. Consulta datos públicos de mercado, evalúa reglas simples y registra compras/ventas simuladas en SQLite.

> **Seguridad:** esta versión NO conecta billeteras, NO guarda claves privadas, NO firma transacciones y NO puede comprar ni vender criptomonedas reales. No deposites fondos ni añadas claves privadas.

## Qué hace

- Obtiene perfiles recientes de tokens en Solana desde la API pública de DEX Screener.
- Consulta pares y métricas de precio, volumen, compras/ventas y liquidez.
- Aplica filtros de edad del par, liquidez, volumen, momentum y aceleración del volumen.
- Consulta el RPC público de Solana para verificar mint authority, freeze authority y una aproximación de concentración de las 10 mayores cuentas de token.
- Simula tamaño de posición dinámico (5% del equity por posición), máximo 4 posiciones y exposición total máxima del 20%.
- Simula stop-loss (-10%), take-profit (+20%), permanencia máxima (180 min) y salida por caída del volumen.
- Guarda oportunidades, decisiones, operaciones y snapshots en `bot_data.sqlite3`.
- Muestra resultados en un panel Streamlit.

## Importante: limitaciones de la señal v0.1

1. La regla de entrada usa momentum positivo de 1 hora y un pico relativo de volumen en 5 minutos como **proxy**. No confirma una ruptura real del máximo de la última hora. Para eso se necesita integrar y validar velas OHLCV.
2. La API de perfiles recientes de DEX Screener no es un feed exhaustivo de todos los tokens recién creados; los resultados dependen de lo que la plataforma publique.
3. La consulta RPC verifica autoridades del mint y calcula la concentración de las 10 mayores cuentas. Las cuentas no equivalen necesariamente a propietarios únicos.
4. No verifica de manera completa LP bloqueada/quemada, honeypot, posibilidad de venta, wallets relacionadas, snipers ni bundlers. Que la comprobación básica pase **no significa que el token sea seguro**.
5. Deslizamiento (0.30% por lado) y comisión (0.25% por lado) son supuestos de simulación configurables; no son una cotización de ejecución real.
6. No se ha realizado una prueba en vivo desde este entorno. En tu PC, el primer ciclo verificará conectividad y estructura actual de las respuestas API. Si un proveedor cambia su API o limita peticiones, quedará registrado en la terminal.
7. La estrategia es determinista y basada en reglas. Aunque el proyecto se plantea como base para un bot con IA, esta versión no llama a un modelo de lenguaje ni tiene una ventaja estadística demostrada.

## Requisitos

- Windows 10/11
- Python 3.11 o superior
- Conexión a Internet

Comprueba Python en CMD:

```bat
py --version
```

## Instalación y primera ejecución

1. Descomprime la carpeta `solana_paper_bot`.
2. Haz doble clic en `start_bot.bat`. La primera ejecución crea un entorno virtual e instala dependencias.
3. El bot consulta el mercado cada 60 segundos. La terminal mostrará filtros, descartes, compras simuladas y cierres.
4. Para detenerlo, pulsa `Ctrl + C` en la terminal.
5. Para hacer una sola prueba de conexión, ejecuta `start_once.bat` después de la instalación.
6. Para abrir el panel, ejecuta `start_dashboard.bat`.

## Configuración

Al iniciar, se crea `.env` desde `.env.example`. Puedes editar `.env` con el Bloc de notas. Las reglas actuales son deliberadamente conservadoras. No cambies muchos parámetros a la vez: registra una línea base primero y compara resultados.

Para reiniciar el saldo virtual y borrar el historial, abre CMD en esta carpeta y ejecuta:

```bat
.venv\Scripts\python bot.py --reset --once
```

**Aviso:** `--reset` elimina la base de datos local y el historial de simulación.

## Fuentes públicas

- DEX Screener API: https://docs.dexscreener.com/api/reference
- GeckoTerminal API docs (para futura integración OHLCV): https://api.geckoterminal.com/docs/index.html
- Solana: https://solana.com/developers/docs

## Cómo evaluaremos si funciona

No vamos a juzgarlo por una noche ni por el porcentaje de aciertos. Antes de plantear cualquier otra cosa, recopila al menos 7–14 días de datos simulados y revisa: PnL neto después de costos, expectativa por operación, profit factor, drawdown máximo, tamaño medio de ganancia/pérdida, operaciones no ejecutadas y calidad de los precios de entrada/salida.
