#!/usr/bin/env python3
"""
OzMoEg Money Maker — Tiingo 24x5 Consolidated Real-time Client

Uses Tiingo's /tiingo/equity/intraday/<ticker> endpoint (24x5 consolidated
real-time feed) for overnight/pre-market re-pricing. This endpoint is included
in the free Starter plan and provides better micro-cap extended-hours prices
than Alpaca free or Yahoo Finance.
"""
import json
import logging
import os
import re
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, List, Optional

logger = logging.getLogger(__name__)

TIINGO_BASE = "https://api.tiingo.com/tiingo/equity/intraday"


def _read_hermes_env() -> Dict[str, str]:
    """Read Hermes .env file for credentials."""
    env = {}
    home = Path.home()
    candidates = [
        home / 'AppData' / 'Local' / 'hermes' / '.env',
        home / '.hermes' / '.env',
    ]
    for p in candidates:
        if p.exists():
            try:
                for line in p.read_text(encoding='utf-8').splitlines():
                    line = line.strip()
                    if not line or line.startswith('#') or '=' not in line:
                        continue
                    k, v = line.split('=', 1)
                    env[k.strip()] = v.strip().strip('"').strip("'")
            except Exception as e:
                logger.warning("Failed to read Hermes .env %s: %s", p, e)
            break
    return env


class TiingoClient:
    """Tiingo 24x5 consolidated real-time client for overnight re-pricing."""

    def __init__(self, config: Dict[str, Any] = None):
        self.cfg = config or {}
        self.timeout = float(self.cfg.get('timeout', 15.0))
        self.sleep = float(self.cfg.get('rate_limit_sleep', 0.25))
        self.api_key = self.cfg.get('api_key') or _read_hermes_env().get('TIINGO_API_KEY') or os.environ.get('TIINGO_API_KEY')
        if not self.api_key:
            logger.warning("Tiingo API key not found")

    def _request(self, url: str, retries: int = 3) -> Optional[Dict]:
        for attempt in range(retries):
            try:
                req = urllib.request.Request(url, headers={
                    'Content-Type': 'application/json',
                    'Authorization': f'Token {self.api_key}'
                })
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    text = resp.read().decode('utf-8')
                    return json.loads(text)
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < retries - 1:
                    wait = 1.5 * (2 ** attempt)
                    logger.warning("Tiingo rate limited, retrying in %.1fs", wait)
                    time.sleep(wait)
                    continue
                logger.warning("Tiingo request failed: %s", e)
                return None
            except Exception as e:
                logger.warning("Tiingo request failed: %s", e)
                return None
        return None

    def _intraday_url(self, ticker: str) -> str:
        now = datetime.now(timezone.utc)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0).strftime('%Y-%m-%dT%H:%M:%S')
        end = now.strftime('%Y-%m-%dT%H:%M:%S')
        return f"{TIINGO_BASE}/{ticker.upper()}?startDate={start}Z&endDate={end}Z&resampleFreq=1min&columns=open,high,low,close,volume"

    def _parse(self, data: Any, ticker: str) -> Optional[Dict]:
        if not data or not isinstance(data, list):
            return None
        d = data[0] if data else None
        if not d:
            return None
        last = d.get('tngoLast') or d.get('close') or d.get('lqRefPrice')
        prev = d.get('prevClose') or 0
        if last is None or not prev:
            return None
        chg_pct = ((last - prev) / prev * 100)
        vol = d.get('volume') or 0
        return {
            'ticker': ticker,
            'symbol': ticker,
            'price': last,
            'pprice': last,
            'close': prev,
            'preClose': prev,
            'change_pct': chg_pct,
            'changeRatio': chg_pct / 100.0,
            'volume': vol,
            'last_timestamp': d.get('timestamp'),
            'source': 'tiingo_overnight',
            'lqBidPrice': d.get('lqBidPrice'),
            'lqAskPrice': d.get('lqAskPrice'),
        }

    def get_quote(self, ticker: str, **kwargs) -> Optional[Dict]:
        url = self._intraday_url(ticker)
        data = self._request(url)
        return self._parse(data, ticker)

    def get_quotes(self, tickers: List[str], max_workers: int = 5, total_budget: float = 30.0, **kwargs) -> Dict[str, Dict]:
        quotes = {}
        start = time.time()
        for sym in tickers:
            q = self.get_quote(sym)
            if q:
                quotes[sym] = q
            if time.time() - start > total_budget:
                logger.warning("Tiingo get_quotes exceeded %.1fs budget, returning %d quotes", total_budget, len(quotes))
                break
            time.sleep(self.sleep)
        return quotes

    def active_gainer_loser(self, direction: str = 'gainer', rank_type: str = 'overnight', limit: int = 50, ticker_pool: List[str] = None, **kwargs) -> Dict[str, List[Dict]]:
        """Tiingo free tier has no active gainers/losers scanner endpoint."""
        return {"gainer_list": [], "loser_list": []}
