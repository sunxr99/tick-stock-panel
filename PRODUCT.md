# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Stack

- Frontend: React 18, TypeScript, Vite, TanStack Query, Tailwind CSS, and ECharts/lightweight-charts.
- Backend: Python 3.11+, FastAPI, Polars, DuckDB, and Parquet.
- Data and application layers include provider capability routing, services, REST/SSE APIs, and a browser-based dashboard.

## Users

Independent A-share quantitative researchers and developers who self-host the workbench to explore market data, screen securities, build or compare strategies, monitor signals, and run historical research. The repository describes the project as intended for users comfortable with technical setup, not beginners.

## Product Purpose

Tick Stock Panel (TSP) brings A-share data access, screening, analysis, monitoring, and backtesting into one self-hosted research workspace. Its purpose is to help users iterate on research workflows using configurable data sources and shared analytical pipelines. It is a research tool, not a brokerage, investment product, or market-display replacement.

## Positioning

The product combines dataset-level data-source capability routing with a local research workflow spanning screening, minute-level strategy execution, monitoring, analysis, and backtesting. Users can combine or replace providers according to declared capabilities while keeping application workflows and data contracts centralized.

## Operating Context

- The product is operated as a self-hosted application; Docker deployment is documented.
- Users configure data sources, credentials, capability detection, AI interfaces, monitoring, and extensions in Settings.
- Research workflows include screening, backtesting, candidate review, and explicit publication of selected mining candidates; candidates are not automatically enabled as production strategies.

## Capabilities and Constraints

- Core workflows cover A-share market data, watchlists, stock and sector analysis, screening, market-regime and abnormal-move monitoring, factor/strategy backtesting, and factor mining.
- Data sources and analysis extensions are intended to remain replaceable and extensible through the provider and extension mechanisms.
- Preserve financial data contracts: trading dates and Beijing time, raw versus adjusted prices, percentage units, and provider capabilities must remain explicit and consistent.
- The product does not provide built-in AI stock picks or limit-up predictions and must not be presented as investment advice or a trading/market-display product.
- The user confirmed the README's intended non-commercial-use restriction. However, the README says commercial use is prohibited while the repository's `LICENSE` is MIT, which permits commercial use. The intended legal terms and precedence remain unresolved; do not claim a definitive legal interpretation until the maintainer clarifies them.

## Brand Commitments

- Product name: Tick Stock Panel (TSP); the README also describes it as an A-share intelligent quantitative research workbench.
- Preserve the project's self-hosted, research-oriented positioning and its statement that it is an independent personal open-source project, not affiliated with official market-data or trading platforms.
- Do not position it as an investment or market-display product, or claim AI stock-picking capability.

## Evidence on Hand

- `README.md` documents product scope, workflows, technical architecture, and screenshots under `screenshots/`.
- `docs/strategy.md`, `docs/mining.md`, `docs/market-phase.md`, and `docs/` feature guides document research and domain behavior.
- `frontend/src/router.tsx` and `frontend/src/pages/` contain the web application routes and workflows; backend services and APIs implement data and research behavior.
- Do not invent customers, testimonials, audited performance results, or investment outcomes.

## Product Principles

1. Keep data-source selection capability-based and provider-neutral.
2. Preserve explicit financial units, price-adjustment conventions, trading dates, and timezone boundaries.
3. Keep research, monitoring, and backtesting reproducible; mining candidates require explicit publication.
4. Treat AI as research assistance, never as an automatic recommendation or strategy-publishing authority.
5. Keep product scope self-hosted and focused on A-share quantitative research.
