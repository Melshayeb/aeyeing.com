#!/usr/bin/env python3
"""
OzMoEg Money Maker — Alpaca Market Data Client (Overnight fallback)

Provides US stock quotes and a synthetic gainer/loser ranking during the
overnight session (20:00-04:00 ET) when Webull does not supply data.

Uses Alpaca's free Market Data API with feed=overnight.
Credentials are read from Hermes .env first, config.yaml second.
"""
import logging
import os
import time
from pathlib import Path
from typing import Dict, Any, List, Optional
import requests

logger = logging.getLogger(__name__)

DATA_URL = "https://data.alpaca.markets"


def _load_hermes_env(path: Optional[Path] = None) -> Dict[str, str]:
    """Read Hermes .env for credentials."""
    env = {}
    p = path or (Path.home() / "AppData/Local/hermes/.env")
    if not p.exists():
        p = Path.home() / ".hermes/.env"
    if not p.exists():
        return env
    try:
        with open(p, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                env[k.strip()] = v.strip().strip('"').strip("'")
    except Exception as e:
        logger.warning("Failed to read Hermes .env %s: %s", p, e)
    return env


class AlpacaClient:
    """Thin Alpaca market-data client for overnight scanning."""

    def __init__(self, config: Dict[str, Any]):
        self.cfg = config or {}
        env = _load_hermes_env()
        self.api_key = env.get("ALPACA_API_KEY") or self.cfg.get("api_key") or os.getenv("ALPACA_API_KEY", "")
        self.api_secret = env.get("ALPACA_API_SECRET") or self.cfg.get("api_secret") or os.getenv("ALPACA_API_SECRET", "")
        self.feed = self.cfg.get("feed", "overnight")
        self.timeout = float(self.cfg.get("timeout", 8.0))
        self.rate_limit_sleep = float(self.cfg.get("rate_limit_sleep", 0.5))
        if not self.api_key or not self.api_secret:
            logger.warning("Alpaca API key/secret not configured — overnight data will be unavailable")
        else:
            masked = self.api_key[:4] + "..." if len(self.api_key) > 4 else ""
            logger.info("Alpaca client initialised (key=%s, feed=%s)", masked, self.feed)

    def _headers(self) -> Dict[str, str]:
        return {
            "APCA-API-KEY-ID": self.api_key,
            "APCA-API-SECRET-KEY": self.api_secret,
            "Accept": "application/json",
        }

    def _request(self, endpoint: str, params: Optional[Dict] = None) -> Optional[Dict]:
        """Make a GET request to Alpaca data API."""
        if not self.api_key or not self.api_secret:
            return None
        url = f"{DATA_URL}{endpoint}"
        try:
            resp = requests.get(url, headers=self._headers(), params=params or {}, timeout=self.timeout)
            if resp.status_code == 429:
                logger.warning("Alpaca rate limit hit — sleeping %.1fs", self.rate_limit_sleep)
                time.sleep(self.rate_limit_sleep)
                resp = requests.get(url, headers=self._headers(), params=params or {}, timeout=self.timeout)
            if resp.status_code != 200:
                logger.warning("Alpaca request failed %s: %s %s", endpoint, resp.status_code, resp.text[:200])
                return None
            return resp.json()
        except Exception as e:
            logger.warning("Alpaca request error %s: %s", endpoint, e)
            return None

    def get_quote(self, ticker: str, **kwargs) -> Optional[Dict]:
        """Return latest overnight quote for a single ticker."""
        data = self._request(f"/v2/stocks/{ticker.upper()}/snapshot", {"feed": self.feed})
        if not data:
            return None
        snap = data.get("latestTrade") or data.get("dailyBar") or data.get("prevDailyBar")
        prev = data.get("prevDailyBar") or {}
        last = data.get("latestTrade") or {}
        if not last and snap:
            last = snap
        if not last or not prev:
            return None
        price = float(last.get("p", 0) or 0)
        prev_close = float(prev.get("c", 0) or 0)
        volume = int(last.get("v", 0) or data.get("dailyBar", {}).get("v", 0) or 0)
        change_pct = ((price - prev_close) / prev_close * 100) if prev_close else 0.0
        return {
            "ticker": ticker.upper(),
            "symbol": ticker.upper(),
            "price": price,
            "pprice": price,
            "close": prev_close,
            "preClose": prev_close,
            "change_pct": change_pct,
            "changeRatio": change_pct / 100.0,
            "volume": volume,
            "name": ticker.upper(),  # Alpaca snapshot does not include name
            "source": "alpaca_overnight",
        }

    def get_quotes(self, tickers: List[str], max_workers: int = 5, total_budget: float = 12.0, ticker_ids: Dict[str, int] = None, **kwargs) -> Dict[str, Dict]:
        """Fetch snapshots for many tickers in batches.

        Alpaca snapshots endpoint accepts comma-separated symbols. We batch to
        keep URL length reasonable and respect rate limits.
        """
        if not tickers or not self.api_key:
            return {}
        tickers = sorted(set(t.upper() for t in tickers if t))
        batch_size = int(self.cfg.get("snapshot_batch_size", 80))
        quotes = {}
        start = time.time()
        for i in range(0, len(tickers), batch_size):
            batch = tickers[i:i + batch_size]
            syms = ",".join(batch)
            data = self._request("/v2/stocks/snapshots", {"symbols": syms, "feed": self.feed})
            if not data:
                continue
            for sym, snap in data.items():
                try:
                    last = snap.get("latestTrade") or {}
                    prev = snap.get("prevDailyBar") or {}
                    if not last or not prev:
                        continue
                    price = float(last.get("p", 0) or 0)
                    prev_close = float(prev.get("c", 0) or 0)
                    volume = int(last.get("v", 0) or snap.get("dailyBar", {}).get("v", 0) or 0)
                    change_pct = ((price - prev_close) / prev_close * 100) if prev_close else 0.0
                    quotes[sym] = {
                        "ticker": sym,
                        "symbol": sym,
                        "price": price,
                        "pprice": price,
                        "close": prev_close,
                        "preClose": prev_close,
                        "change_pct": change_pct,
                        "changeRatio": change_pct / 100.0,
                        "volume": volume,
                        "name": sym,
                        "source": "alpaca_overnight",
                    }
                except Exception as e:
                    logger.debug("Alpaca snapshot parse failed for %s: %s", sym, e)
            if i + batch_size < len(tickers):
                time.sleep(0.15)  # gentle pacing between batches
            if time.time() - start > total_budget:  # rough budget guard
                break
        return quotes

    def active_gainer_loser(self, direction: str = "gainer", rank_type: str = "overnight",
                            limit: int = 50, ticker_pool: Optional[List[str]] = None,
                            num: int = None, **kwargs) -> Optional[Dict[str, List]]:
        """Return a Webull-format gainer/loser dict from Alpaca overnight snapshots.

        ticker_pool: list of tickers to scan. If None, a small default universe is used.
        """
        if num is not None:
            limit = num
        if not ticker_pool:
            ticker_pool = self.cfg.get("default_universe", [])
        if not ticker_pool:
            logger.warning("Alpaca active_gainer_loser called with no ticker_pool")
            return {"gainer_list": [], "loser_list": []}

        quotes = self.get_quotes(ticker_pool)
        if not quotes:
            return {"gainer_list": [], "loser_list": []}

        items = []
        for sym, q in quotes.items():
            price = q["price"]
            change_pct = q["change_pct"]
            if price <= 0:
                continue
            items.append({
                "ticker": sym,
                "symbol": sym,
                "name": sym,
                "close": str(q["close"]),
                "preClose": q["close"],
                "price": price,
                "pprice": price,
                "changeRatio": change_pct / 100.0,
                "change_pct": change_pct,
                "volume": q["volume"],
                "source": "alpaca_overnight",
            })

        gainers = sorted([i for i in items if i["change_pct"] > 0], key=lambda x: x["change_pct"], reverse=True)[:limit]
        losers = sorted([i for i in items if i["change_pct"] < 0], key=lambda x: x["change_pct"])[:limit]
        return {"gainer_list": gainers, "loser_list": losers}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    client = AlpacaClient({})
    # Quick test with a known ticker
    q = client.get_quote("AAPL")
    print(q)
