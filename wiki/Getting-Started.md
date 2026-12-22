# Getting Started

This guide walks you from cloning the repository to verifying the test suite and running your first deterministic paper-trading step.

## Prerequisites

* **Python 3.11 or 3.12** (tested in CI on both versions)
* **Git**
* **Recommended:** [`uv`](https://docs.astral.sh/uv/) for reproducible dependency installation from `uv.lock`
* **Optional:** Docker (uses the root `Dockerfile` with `python:3.11-slim` and `uv`)
* **TA-Lib native library:** `pyproject.toml` depends on `TA-Lib>=0.6.5` (newer wheels bundle binaries on most platforms; if installation fails on a custom OS/architecture, install the system TA-Lib C library first)

---

## 1. Clone and Install

```bash
git clone https://github.com/Hylmi123/Dandelion-Trade-Core.git
cd Dandelion-Trade-Core
```

### Option A — Recommended (`uv` + `uv.lock`)

```bash
uv sync --locked --extra dev
```

### Option B — Standard `pip` Virtual Environment

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -e ".[dev]"
```

### Option C — Docker

```bash
docker build -t dandelion-trade-core:latest .
docker run --rm --env-file .env.example dandelion-trade-core:latest
```

The container's default command runs `python -m pytest -v`.

---

## 2. Create Your Local Environment File (Optional Template)

Copy `.env.example` to `.env` if you want a local configuration template. Never commit `.env` to Git (it is ignored by `.gitignore`).

```bash
cp .env.example .env
```

> [!NOTE]
> Current Python modules do **not** read `os.environ` automatically. Instead, configuration is passed explicitly through frozen Pydantic models (`RiskConfig`, `PaperExecutionConfig`, `FuturesAdapterConfig`, `AllocatorConfig`, `LiveExecutorConfig`, `VaultConfig`, `ControlPlaneConfig`). The variables in `.env.example` serve as reference defaults for your runner script or deployment environment.

Key reference defaults in `.env.example`:

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `PAPER_INITIAL_BALANCE_USDT` | `10000.0` | Starting equity for paper trading |
| `PAPER_MAKER_FEE_RATE` | `0.0002` | `0.02%` maker fee |
| `PAPER_TAKER_FEE_RATE` | `0.0005` | `0.05%` taker fee |
| `PAPER_SLIPPAGE_BPS` | `2.0` | `2 bps` (`0.02%`) simulated slippage |
| `MAX_RISK_PER_TRADE_PCT` | `0.01` | `1%` account equity risked per trade |
| `MAX_ORDERBOOK_DEPTH_PCT` | `0.05` | Hard `5%` cap of L2 liquidity per wave |
| `ORDERBOOK_SPREAD_BAND_PCT` | `0.005` | `±0.5%` price band around mid-price |
| `BATCH_JITTER_MIN_MS` / `MAX_MS` | `50` / `300` | Randomized delay between wave batches |
| `LIMIT_ORDER_TIMEOUT_SEC` | `15` | Template timeout note (see note below) |
| `DEFAULT_EXCHANGE_ID` | `binanceusdm` | Default CCXT Futures venue |
| `EXCHANGE_SANDBOX_MODE` | `true` | Always start in testnet/sandbox mode |
| `VAULT_KMS_PROVIDER` | `local_dev_only` | Dev/test key provider warning |

> [!TIP]
> Notice that `LiveExecutorConfig.limit_order_timeout_ms` defaults to `3_000` ms (`3` seconds) in code, even though `.env.example` lists `LIMIT_ORDER_TIMEOUT_SEC=15`. Always pass your desired timeout explicitly when constructing `LiveExecutorConfig`.

---

## 3. Verify Your Installation

Run the same three checks enforced by GitHub Actions CI (`.github/workflows/ci.yml`):

```bash
uv run ruff check src tests
uv run mypy src
uv run pytest -v --cov=src --cov-fail-under=80
```

*(If you installed with `pip`, omit `uv run` while your `.venv` is activated.)*

If you accidentally run a global `pytest` outside your `.venv`, you will see `ModuleNotFoundError: No module named 'src'`. Always invoke `uv run pytest` or activate `.venv` first.

---

## 4. Run Your First Paper-Trading Step

The quickest way to understand `dandelion-trade-core` is to call `DeterministicTradingPipeline.process_step()`. It runs four steps in order:

1. Evaluates any open paper positions against the latest candle (worst-case Stop Loss checked before Take Profit).
2. Computes TA-Lib indicators (`EMA 50`, `EMA 200`, `RSI 14`, `ADX 14`, `ATR 14`) and L2 orderbook imbalance.
3. Scores the market from `0` to `100` using your `StrategyProfile`.
4. If the score triggers `BUY` or `SELL` (and no position is already open for that symbol), sizes the trade using ATR and the 5% liquidity cap, then opens a simulated order.

```python
from datetime import UTC, datetime, timedelta

from src import DeterministicTradingPipeline
from src.engine import build_default_trend_pullback_profile
from src.execution import PaperExecutionConfig
from src.models.schemas import Candle, OrderbookLevel, OrderbookSnapshot
from src.risk import RiskConfig

# 1. Build a deterministic strategy profile and configs
pipeline = DeterministicTradingPipeline(
    profile=build_default_trend_pullback_profile(),
    risk_config=RiskConfig(
        account_equity_usdt=10_000.0,
        max_risk_per_trade_pct=0.01,
        atr_sl_multiplier=2.0,
        atr_tp_multiplier=3.0,
        max_orderbook_depth_pct=0.05,
        min_notional_usdt=10.0,
    ),
    execution_config=PaperExecutionConfig(
        initial_balance_usdt=10_000.0,
        taker_fee_rate=0.0005,
        maker_fee_rate=0.0002,
        slippage_bps=1.0,
        allow_multiple_open_per_symbol=False,
    ),
    quantity_step=0.0001,
)

# 2. Supply timezone-aware UTC candles (200+ bars required for EMA 200)
start = datetime(2026, 12, 14, 0, 0, 0, tzinfo=UTC)
candles = [
    Candle(
        symbol="BTC/USDT:USDT",
        timeframe="15m",
        timestamp=start + timedelta(minutes=15 * i),
        open=40_000.0 + i * 20.0,
        high=40_120.0 + i * 20.0,
        low=39_900.0 + i * 20.0,
        close=40_010.0 + i * 20.0,
        volume=150.0,
    )
    for i in range(210)
]

# 3. Supply a sorted, uncrossed L2 orderbook snapshot
last_candle = candles[-1]
orderbook = OrderbookSnapshot(
    symbol=last_candle.symbol,
    timestamp=last_candle.timestamp,
    bids=(
        OrderbookLevel(price=last_candle.close - 1.0, quantity=15.0),
        OrderbookLevel(price=last_candle.close - 3.0, quantity=15.0),
    ),
    asks=(
        OrderbookLevel(price=last_candle.close + 1.0, quantity=20.0),
        OrderbookLevel(price=last_candle.close + 3.0, quantity=20.0),
    ),
)

# 4. Run one deterministic step
result = pipeline.process_step(candles, orderbook=orderbook)
print("Action:", result.decision.action.value)
print("Score:", result.decision.total_score, "/", result.decision.activation_threshold)
print("Notes:", result.notes)
print("Summary:", pipeline.get_performance_summary())
```

### Reading `PipelineStepResult`

* `result.indicators` — Exact `ema_50`, `ema_200`, `rsi_14`, `adx_14`, `atr_14`, `orderbook_imbalance`, and bid/ask liquidity within ±0.5%.
* `result.decision` — `BUY`, `SELL`, or `HOLD`, total score, and `breakdown` showing **why each rule passed or failed**.
* `result.sizing` — `None` on `HOLD` or when skipped; otherwise contains SL/TP prices, requested vs approved notional, and `capped_by_liquidity`.
* `result.closed_orders` — Paper orders closed on this candle by SL or TP.
* `result.opened_order` — Newly opened `PaperOrder`, if approved.
* `result.notes` — Human-readable summary of everything that happened during the step.

> [!NOTE]
> All timestamps in `dandelion-trade-core` **must be timezone-aware UTC** (`tzinfo=UTC`). Naive `datetime` objects raise `ValueError`.

---

## Next Steps

* Understand how the engine's pieces fit together in [Core Architecture](Core-Architecture.md).
* Customize your own scoring rules in [Strategy and Scoring](Strategy-and-Scoring.md).
