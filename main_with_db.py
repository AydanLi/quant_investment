from __future__ import annotations

from config.settings import Config
from report.reporter import ReportGenerator
from services.experiment_runner import run_and_save_experiment
from storage.store import ResearchStore


def run_backtest_and_save(
    config: Config | None = None, *, scenario_name: str = "baseline_monthly_top3",
) -> None:
    config = config or Config()
    store = ResearchStore(db_url=config.db_url)
    try:
        store.init_db()
        print("Running trusted-data experiment...")
        result = run_and_save_experiment(config, scenario_name, store=store)
        print(f"Saved run_id={result.run_id} to {store.engine.url}")

        print("\n================ Backtest Summary ================")
        for key, value in result.summary.items():
            if isinstance(value, float):
                if "Equity" in key:
                    print(f"{key:<16}: ${value:,.2f}")
                elif key in {"Sharpe", "Sortino", "Avg Turnover"}:
                    print(f"{key:<16}: {value:.4f}")
                else:
                    print(f"{key:<16}: {value:.2%}")
            else:
                print(f"{key:<16}: {value}")
        print("==================================================")

        reporter = ReportGenerator(config)
        reporter.print_latest_signal(result.portfolio)
        if not result.orders.empty:
            print("Recent orders:")
            print(result.orders.tail(10).to_string(index=False))
        reporter.plot(result.portfolio, result.benchmark_prices)
    finally:
        store.close()


if __name__ == "__main__":
    run_backtest_and_save()
