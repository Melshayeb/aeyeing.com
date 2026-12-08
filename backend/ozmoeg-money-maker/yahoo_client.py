#!/usr/bin/env python3
"""
OzMoEg Money Maker — Yahoo Finance Client (Overnight re-pricing fallback)

Fetches 1-minute bars with pre/post data and returns current price, previous
close, and change percentage. Used to re-price Alpaca/Tiingo-discovered tickers
because free Alpaca/Tiingo feeds give unreliable overnight prices for micro-caps.
"""
import json
import logging
import time
import urllib.request
from typing import Dict, Any, List, Optional

logger = logging.getLogger(__name__)

YAHOO_BASE = "https://query1.finance.yahoo.com/v8/finance/chart"

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


class YahooFinanceClient:
    """Thin Yahoo Finance client for overnight/pre-market price discovery."""

    def __init__(self, config: Dict[str, Any] = None):
        self.cfg = config or {}
        self.timeout = float(self.cfg.get('timeout', 10.0))
        self.sleep = float(self.cfg.get('rate_limit_sleep', 0.15))

    def _request(self, url: str) -> Optional[Dict]:
        try:
            req = urllib.request.Request(url, headers={
                'User-Agent': USER_AGENT,
                'Accept': 'application/json',
            })
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode('utf-8'))
        except Exception as e:
            logger.warning("Yahoo request failed: %s", e)
            return None

    def _parse_chart(self, data: Dict) -> Optional[Dict]:
        result = data.get('chart', {}).get('result', [None])[0]
        if not result:
            return None
        meta = result.get('meta', {})
        ts = result.get('timestamp', [])
        quotes = result.get('indicators', {}).get('quote', [{}])[0]
        closes = quotes.get('close', [])
        volumes = quotes.get('volume', [])

        last_price = None
        last_volume = 0
        last_ts = None
        for i, c in enumerate(reversed(closes)):
            if c is not None:
                last_price = c
                last_volume = volumes[-(i + 1)] if volumes else 0
                last_ts = ts[-(i + 1)] if ts else None
                break
        if last_price is None:
            return None

        # Sum all non-null volume candles to approximate session volume when the
        # last candle has zero volume (common in pre/post hours for thin stocks).
        total_volume = sum(v for v in volumes if v) if volumes else 0
        if total_volume > last_volume:
            last_volume = total_volume

        prev_close = meta.get('previousClose') or meta.get('chartPreviousClose') or 0
        regular_price = meta.get('regularMarketPrice') or 0
        regular_volume = meta.get('regularMarketVolume') or 0

        change_pct = ((last_price - prev_close) / prev_close * 100) if prev_close else 0.0

        return {
            'ticker': meta.get('symbol', ''),
            'symbol': meta.get('symbol', ''),
            'price': last_price,
            'pprice': last_price,
            'close': prev_close,
            'preClose': prev_close,
            'change_pct': change_pct,
            'changeRatio': change_pct / 100.0,
            'volume': last_volume or regular_volume,
            'regular_price': regular_price,
            'regular_volume': regular_volume,
            'last_timestamp': last_ts,
            'source': 'yahoo_overnight',
        }

    def get_quote(self, ticker: str, **kwargs) -> Optional[Dict]:
        url = f"{YAHOO_BASE}/{ticker.upper()}?interval=1m&range=2d&includePrePost=true"
        data = self._request(url)
        if not data:
            return None
        return self._parse_chart(data)

    def get_quotes(self, tickers: List[str], max_workers: int = 5, total_budget: float = 30.0, **kwargs) -> Dict[str, Dict]:
        """Fetch quotes for many tickers sequentially (Yahoo blocks/bans parallel scraping)."""
        quotes = {}
        start = time.time()
        for sym in tickers:
            q = self.get_quote(sym)
            if q:
                quotes[sym] = q
            if time.time() - start > total_budget:
                logger.warning("Yahoo get_quotes exceeded %.1fs budget, returning %d quotes", total_budget, len(quotes))
                break
            time.sleep(self.sleep)
        return quotes

    def active_gainer_loser(self, direction: str = 'gainer', rank_type: str = 'overnight', limit: int = 50, ticker_pool: List[str] = None, **kwargs) -> Dict[str, List[Dict]]:
        """Yahoo has no ranking endpoint. Return empty; used only for re-pricing."""
        return {"gainer_list": [], "loser_list": []}
