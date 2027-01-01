"""Market data service."""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from app.data.csv_loader import load_ohlcv_csv


class MarketDataService:
    """Provide normalized historical market data."""

    def load_csv(self, path: str | Path) -> pd.DataFrame:
        """Load historical data from CSV."""

        return load_ohlcv_csv(path)
