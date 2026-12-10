#!/usr/bin/env python3
"""
OzMoEg Money Maker — Full Pipeline Main Entry Point
1. Check kill switches
2. Fetch and enrich Webull gainers/losers
3. Apply momentum + bounce filters
4. For each candidate: technical analysis, news scoring, trade plan
5. Send high-quality Telegram alerts (if configured)
6. Update website JSON/HTML with full scan data
"""
import argparse
import logging
import sys
import json
import os
import hashlib
import time
import pytz
from pathlib import Path
from datetime import datetime, timezone as dt_timezone
from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from typing import Dict, Any, List, Optional

from kill_switch import load_config, is_enabled, component_enabled
from webull_client import WebullClient
from alpaca_client import AlpacaClient
from scanner import SmallCapScanner, _country_from_quote
from analyzer import TechnicalAnalyzer
from trade_planner import TradePlanner
from news_monitor import NewsMonitor
from tape_analyzer import TapeAnalyzer
from notifier import Notifier
from website_updater import WebsiteUpdater
from tiingo_client import TiingoClient
from state_store import NotificationState
from sec_filings import summarize_filings

# Configure logging
log_file = Path.home() / ".hermes/skills/ozmoeg-money-maker/logs/ozmoeg.log"
log_file.parent.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(log_file, encoding='utf-8')
    ]
)
logger = logging.getLogger(__name__)

SKILL_DIR = Path.home() / ".hermes/skills/ozmoeg-money-maker"
TELEGRAM_STATE_DIR = SKILL_DIR

# Telegram dedup state files. These are reset at the start of each US session
# (first scan after US market close) so tickers can re-alert the next day.
SENT_ALERTS_FILE = TELEGRAM_STATE_DIR / ".sent_alerts.json"
SUMMARY_TICKERS_FILE = TELEGRAM_STATE_DIR / ".summary_tickers.json"
CANDIDATE_STATE_FILE = TELEGRAM_STATE_DIR / ".candidate_telegram_state.json"

def _market_status_now(market: str = 'us', _now_override=None) -> str:
    """Return market status for US or AU.

    US: OPEN, PRE-MARKET, AFTER-HOURS, WEEKEND, CLOSED (ET clock).
    AU: OPEN, CLOSED, WEEKEND (ASX 10:00-16:00 AEST/AEDT).

    _now_override is an optional timezone-aware datetime for deterministic tests.
    """
    import pytz
    from datetime import datetime as _dt
    market = str(market).lower()
    if market == 'au':
        sydney = pytz.timezone('Australia/Sydney')
        now = _now_override if _now_override else _dt.now(sydney)
        if now.tzinfo is None:
            now = sydney.localize(now)
        weekday = now.weekday()
        minutes = now.hour * 60 + now.minute
        if weekday >= 5:
            return 'WEEKEND'
        if 600 <= minutes < 960:  # 10:00 - 16:00
            return 'OPEN'
        return 'CLOSED'
    # US
    et = pytz.timezone('America/New_York')
    now = _now_override if _now_override else _dt.now(et)
    if now.tzinfo is None:
        now = et.localize(now)
    weekday = now.weekday()
    minutes = now.hour * 60 + now.minute

    # 23/5 trading: active Sunday 21:00 ET through Friday 20:00 ET.
    # Python weekday: Mon=0, Fri=4, Sat=5, Sun=6
    if weekday == 4 and minutes >= 1200:  # Friday 20:00+ closes the week
        return 'WEEKEND'
    if weekday == 5:  # Saturday all day
        return 'WEEKEND'
    if weekday == 6 and minutes < 1260:  # Sunday before 21:00
        return 'WEEKEND'

    # Active phases
    if minutes >= 1260:  # 21:00-23:59 starts overnight session
        return 'OVERNIGHT'
    if minutes < 240:  # 00:00-03:59 continuation of overnight
        return 'OVERNIGHT'
    if minutes < 570:  # 04:00-09:29
        return 'PRE-MARKET'
    if minutes < 960:  # 09:30-15:59
        return 'OPEN'
    if minutes < 1200:  # 16:00-19:59
        return 'AFTER-HOURS'
    # 20:00-21:00 Mon-Thu = daily pause / CLOSED
    return 'CLOSED'

def _is_first_scan_after_us_market_close() -> bool:
    """
    Return True once per US trading day — the first scan after a US market close
    should reset Telegram dedup state so tickers can re-alert the next session.

    We store the last reset date (US ET date). If it differs from today's US ET
    date, we reset. This prevents repeated resets during the same session.
    """
    import pytz
    from datetime import datetime as _dt
    et = pytz.timezone('America/New_York')
    now = _dt.now(et)
    # Only reset on trading days (Mon-Fri). On weekends, leave state untouched.
    if now.weekday() >= 5:
        return False
    state_dir = Path.home() / '.hermes/skills/ozmoeg-money-maker'
    marker = state_dir / '.telegram_session_marker.json'
    today_str = now.strftime('%Y-%m-%d')
    try:
        data = json.loads(marker.read_text(encoding='utf-8'))
        last_reset_date = data.get('last_reset_date', '')
        return last_reset_date != today_str
    except FileNotFoundError:
        return True
    except Exception:
        return True

def _record_telegram_session_marker():
    """Persist today's US ET date as the latest Telegram dedup reset marker."""
    import pytz
    from datetime import datetime as _dt
    state_dir = Path.home() / '.hermes/skills/ozmoeg-money-maker'
    state_dir.mkdir(parents=True, exist_ok=True)
    marker = state_dir / '.telegram_session_marker.json'
    today_str = _dt.now(pytz.timezone('America/New_York')).strftime('%Y-%m-%d')
    marker.write_text(json.dumps({'last_reset_date': today_str}, indent=2), encoding='utf-8')

def _reset_telegram_state_after_close():
    """Clear Telegram dedup caches when a new US trading session starts."""
    if not _is_first_scan_after_us_market_close():
        return
    files_to_reset = [SENT_ALERTS_FILE, SUMMARY_TICKERS_FILE, CANDIDATE_STATE_FILE]
    for f in files_to_reset:
        if f.exists():
            try:
                f.unlink()
                logger.info("Reset Telegram state file: %s", f.name)
            except Exception as e:
                logger.warning("Failed to reset %s: %s", f.name, e)
    _record_telegram_session_marker()
    logger.info("Telegram dedup state reset for new US session")

def _market_status_label_for_telegram(market: str, status: str) -> str:
    """Return a user-friendly label for Telegram market-status notifications."""
    market = str(market).lower()
    if market == 'au':
        if status == 'OPEN':
            return 'ASX Open'
        if status == 'WEEKEND':
            return 'ASX Weekend Closed'
        return 'ASX Closed'
    return f"US Market {status}"
def _is_us_active_trading_window() -> bool:
    """
    Return True during the US 23/5 active window.

    Active window: Sunday 21:00 ET through Friday 20:00 ET, excluding the
    daily clearing pause Mon-Thu 20:00-21:00 ET. Derived from ET local time
    so both US and Australian DST changes are handled automatically.
    """
    import pytz
    from datetime import datetime as _dt
    et = pytz.timezone('America/New_York')
    et_now = _dt.now(et)
    weekday = et_now.weekday()
    minutes = et_now.hour * 60 + et_now.minute

    # Weekend boundaries
    if weekday == 4 and minutes >= 1200:  # Friday 20:00+
        return False
    if weekday == 5:  # Saturday
        return False
    if weekday == 6 and minutes < 1260:  # Sunday before 21:00
        return False

    # Daily pause Mon-Thu 20:00-21:00 ET
    if 1200 <= minutes < 1260:
        return False

    # Active: 21:00-23:59 or 00:00-19:59
    return minutes >= 1260 or minutes < 1200

def _get_phase_preview_window(_now_override=None) -> Optional[str]:
    """Return the upcoming market phase if currently inside a 30-min preview window.

    Preview windows are news-only watchlist generation slots that run before each
    US market phase so the Watchlist tab is always populated with catalyst tickers.
    ET-derived so US and Australian DST changes are handled automatically.

    Returns one of: 'OVERNIGHT', 'PRE-MARKET', 'OPEN', 'AFTER-HOURS', or None.
    """
    import pytz
    from datetime import datetime as _dt
    et = pytz.timezone('America/New_York')
    et_now = _now_override if _now_override else _dt.now(et)
    if et_now.tzinfo is None:
        et_now = et.localize(et_now)
    weekday = et_now.weekday()  # Mon=0 .. Sun=6
    minutes = et_now.hour * 60 + et_now.minute

    # Weekend boundaries match _market_status_now / _is_us_active_trading_window.
    if weekday == 4 and minutes >= 1200:  # Friday 20:00+
        return None
    if weekday == 5:  # Saturday
        return None
    if weekday == 6 and minutes < 1260:  # Sunday before 21:00
        return None

    # 30-minute preview windows before each active phase.
    if 1230 <= minutes < 1260:          # 20:30-20:59 -> overnight preview
        return 'OVERNIGHT'
    if weekday < 5 and 210 <= minutes < 240:  # 03:30-03:59 Mon-Fri -> pre-market preview
        return 'PRE-MARKET'
    if weekday < 5 and 540 <= minutes < 570:  # 09:00-09:29 Mon-Fri -> open preview
        return 'OPEN'
    if weekday < 5 and 930 <= minutes < 960:    # 15:30-15:59 Mon-Fri -> after-hours preview
        return 'AFTER-HOURS'
    return None


def _is_catalyst_watchlist_window() -> bool:
    """Return True during any 30-minute phase preview window.

    Kept for backward compatibility; the actual windows are defined in
    _get_phase_preview_window().
    """
    return _get_phase_preview_window() is not None

def _scan_allowed_minute(market: str, market_status: str) -> bool:
    """
    Return True only when the current wall-clock minute aligns with the allowed
    cadence for this market status.  The cron job fires every minute; this gate
    silently no-ops when the current phase does not need a scan.

    Rules (derived from ET market hours so US/AU DST changes are automatic):
    - US CLOSED/WEEKEND      : NO scans, EXCEPT during a 30-minute phase preview
                               window (e.g. 20:30-20:59 ET for overnight preview).
    - US PRE-MARKET          : every 1 minute.
    - US OPEN                : every 1 minute.
    - US AFTER-HOURS         : every 1 minute.
    - US OVERNIGHT           : every 1 minute.
    - AU OPEN                : any cron invocation while ASX is open is allowed.
    - AU CLOSED/WEEKEND      : NO scans.
    """
    from datetime import datetime as _dt
    import pytz
    sydney_now = _dt.now(pytz.timezone('Australia/Sydney'))
    minute = sydney_now.minute
    hour = sydney_now.hour
    weekday = sydney_now.weekday()

    market = str(market).lower()
    status = str(market_status).upper()

    if market == 'au':
        if status != 'OPEN' or weekday >= 5:
            return False
        # ASX is open 10:00-16:00 Sydney. The Hermes cron controls when scans run
        # (hourly during market hours), so any cron invocation while the market is
        # open is allowed. No minute boundary check is needed.
        return True

    if market == 'us':
        # Phase preview windows override CLOSED/WEEKEND gating so watchlists can be
        # generated 30 minutes before each market phase.
        if _get_phase_preview_window() is not None:
            return True
        if status in ('CLOSED', 'WEEKEND'):
            return False
        # 1-minute refresh across every active US phase (overnight, pre-market, open, after-hours).
        if status in ('OVERNIGHT', 'PRE-MARKET', 'OPEN', 'AFTER-HOURS'):
            return True
    return False


def _is_telegram_notification_allowed(market: str, market_status: str) -> bool:
    """
    Telegram notification policy:
    - US PRE-MARKET (active Sydney window ~18:00 until 09:30 ET): Telegram ON.
    - US OPEN: NO Telegram.
    - US AFTER-HOURS: NO Telegram.
    - US CLOSED/WEEKEND: NO Telegram and no scans.
    - AU: no Telegram (website-only refresh at 10:30 and 13:30 Sydney).
    """
    status = str(market_status).upper()
    market = str(market).lower()

    if market == 'us':
        return status == 'PRE-MARKET'

    if market == 'au':
        return False

    return False

def _change_pct_from_ranking(item: Dict) -> float:
    """Extract change percentage from a Webull ranking payload (legacy shape)."""
    if not isinstance(item, dict):
        return 0.0
    t = item.get('ticker', {}) if isinstance(item.get('ticker'), dict) else item
    values = item.get('values', {}) if isinstance(item, dict) else {}
    # Try explicit change ratio fields first (legacy decimals, e.g. 1.7365 = +73.65%)
    for key in ('changeRatio', 'change_ratio', 'change'):
        v = values.get(key) if isinstance(values, dict) else t.get(key)
        if v is None:
            v = t.get(key)
        if v is not None:
            try:
                fv = float(v)
                return (fv - 1) * 100 if fv > 1 else fv * 100
            except (TypeError, ValueError):
                continue
    # Derive from price vs close
    close = float(t.get('close', 0) or 0)
    price = float(t.get('pprice', 0) or values.get('price', 0) or 0)
    if close > 0 and price > 0:
        return (price - close) / close * 100
    return 0.0


def _extract_ticker_dict(stock: Dict) -> Dict:
    """Return the inner ticker dict from a Webull ranking payload."""
    t = stock.get('ticker', stock)
    return t if isinstance(t, dict) else {}
def _symbol(stock: Dict) -> str:
    """Return symbol from a Webull ranking payload."""
    t = _extract_ticker_dict(stock)
    return t.get('symbol', '') or stock.get('symbol', '')
def _name(stock: Dict) -> str:
    """Return company name from a Webull ranking payload."""
    t = _extract_ticker_dict(stock)
    return t.get('name', '') or _symbol(stock)
def _price(stock: Dict) -> float:
    """Return current/last price from a Webull ranking payload."""
    t = _extract_ticker_dict(stock)
    v = stock.get('values', {})
    price = float(v.get('price', 0) or t.get('pprice', 0) or t.get('close', 0) or 0)
    return price

def _change_pct(stock: Dict) -> float:
    """Compute change percentage from a Webull ranking payload.

    In extended-hours / pre-market mode, Webull exposes the current quote in
    `pprice` and the prior session close in `preClose`. The field `close` is the
    last regular-market trade. We compute the displayed change against the most
    relevant reference: preClose when the quote is in extended hours, otherwise
    the last regular close.
    """
    t = _extract_ticker_dict(stock)
    v = stock.get('values', {})
    close = float(t.get('close', 0) or 0)
    pre_close = float(t.get('preClose', 0) or 0)
    price = float(v.get('price', 0) or t.get('pprice', 0) or t.get('pPrice', 0) or t.get('close', 0) or 0)
    change_ratio = float(v.get('changeRatio', 0) or t.get('changeRatio', 0) or 0)
    pChRatio = float(v.get('pChRatio', 0) or t.get('pChRatio', 0) or 0)

    # Detect market phase from the scanner config if available, otherwise infer from quote shape.
    market_status = ''
    if 'market_status' in stock:
        market_status = str(stock.get('market_status', '')).upper()
    elif 'market_status' in (stock.get('scan_stats') or {}):
        market_status = str(stock.get('scan_stats', {}).get('market_status', '')).upper()
    is_extended = market_status in ('PRE-MARKET', 'AFTER-HOURS')

    # If no explicit market phase, infer: a live pPrice that differs from close means extended hours.
    if not market_status and price > 0 and close > 0 and abs(price - close) > 1e-9:
        is_extended = True

    if is_extended:
        # Webull extended-hours display uses pChRatio when available.
        if pChRatio:
            return pChRatio * 100 if abs(pChRatio) <= 10 else pChRatio
        if close > 0 and price > 0 and price != close:
            return (price - close) / close * 100
        if pre_close > 0 and price > 0:
            return (price - pre_close) / pre_close * 100
    else:
        # Regular session display uses changeRatio (last trade vs prior close).
        if change_ratio:
            return change_ratio * 100 if abs(change_ratio) <= 10 else change_ratio
        if pre_close > 0 and price > 0:
            return (price - pre_close) / pre_close * 100
        if close > 0 and price > 0:
            return (price - close) / close * 100

    return 0.0
def _volume(stock: Dict) -> int:
    """Return volume from a Webull ranking payload."""
    t = _extract_ticker_dict(stock)
    return int(t.get('volume', 0) or 0)
def _market_cap(stock: Dict) -> float:
    """Return market cap from a Webull ranking payload."""
    t = _extract_ticker_dict(stock)
    return float(t.get('marketValue', 0) or 0)

def _cap_size(mcap: float) -> str:
    """Classify market-cap tier for display badges (not a hard filter)."""
    if mcap <= 0:
        return ''
    if mcap < 50_000_000:
        return 'nano-cap'
    if mcap < 300_000_000:
        return 'micro-cap'
    return 'small-cap'

def _is_penny_stock(price: float) -> bool:
    """Penny-stock display flag: price under $1.00 (or A$1.00 for ASX)."""
    return price > 0 and price < 1.0

def _float_shares(stock: Dict) -> int:
    """Return float (outstanding shares proxy) from a Webull ranking payload.
    If Webull does not expose outstandingShares, fall back to market_cap / price
    so the website still shows a reasonable float proxy for display/filters."""
    t = _extract_ticker_dict(stock)
    fl = int(t.get('outstandingShares', 0) or t.get('totalShares', 0) or 0)
    if fl <= 0:
        mcap = _market_cap(stock)
        price = _price(stock)
        if mcap > 0 and price > 0:
            fl = int(round(mcap / price))
    return fl

def _country(stock: Dict) -> str:
    """Return origin country if already enriched."""
    t = _extract_ticker_dict(stock)
    return stock.get('country', '') or stock.get('_country', '') or t.get('_country', '') or t.get('country', '')
def _rvol(stock: Dict) -> float:
    """Return computed relative volume from the inner ticker dict if present."""
    t = stock.get('ticker', stock) if isinstance(stock, dict) else stock
    if isinstance(t, dict):
        return float(t.get('_rvol', t.get('rvol', stock.get('_rvol', stock.get('rvol', 0)))) or 0)
    return float(stock.get('_rvol', stock.get('rvol', 0)) or 0)
def _scan_reason(stock: Dict) -> str:
    """Return the filter reason attached by SmallCapScanner."""
    return stock.get('_scan_reason', '')
def _scan_passed(stock: Dict) -> bool:
    """Return whether the stock passed the scanner filter."""
    return bool(stock.get('_scan_passed', False))
def _format_market_time() -> str:
    """Return formatted market time string for logging/info."""
    sydney = pytz.timezone('Australia/Sydney')
    return datetime.now(sydney).strftime('%I:%M %p %Z')

def _build_phase_watchlist(config: Dict[str, Any], client: WebullClient, phase: str,
                           web_path: Path = None) -> List[Dict[str, Any]]:
    """
    Build a news-only watchlist for an upcoming market phase.

    - phase: 'OVERNIGHT', 'PRE-MARKET', 'OPEN', or 'AFTER-HOURS'.
    - News-only scoring (no bars, no tape momentum, no trade plans).
    - Seeds from the previous JSON's saved watchlists / pre_market_results / scan_results
      plus the Webull ranking endpoint most relevant to the target phase.
    """
    phase = str(phase).upper()
    scan_cfg = config.get('scanner', {})
    news_cfg = config.get('news', {})
    if web_path is None:
        web_path = Path.home() / 'Desktop/aeyeing.com/ozmoeg-latest.json'

    logger.info("=== Building %s preview watchlist ===", phase)

    universe_symbols = set()
    try:
        if web_path.exists():
            old_data = json.loads(web_path.read_text(encoding='utf-8'))
            # Seed from every saved watchlist and recent result set.
            for key in ['pre_market_watchlist', 'overnight_watchlist', 'open_watchlist',
                        'after_hours_watchlist', 'pre_market_results', 'scan_results']:
                for r in (old_data.get(key, []) or []):
                    t = r.get('ticker')
                    if t:
                        universe_symbols.add(str(t).upper())
    except Exception as e:
        logger.warning("Could not load previous watchlist universe: %s", e)

    # Pick a Webull ranking endpoint relevant to the upcoming phase.
    rank_map = {
        'OVERNIGHT': '1d',
        'PRE-MARKET': 'preMarket',
        'OPEN': 'preMarket',      # 09:00 ET is still pre-market; use pre-market gainers.
        'AFTER-HOURS': '1d',      # 15:30 ET: use daily gainers likely to continue after hours.
    }
    rank_type = rank_map.get(phase, '1d')
    try:
        resp = client.active_gainer_loser(direction='gainer', rank_type=rank_type) or {}
        # Fallback to daily gainers if the phase-specific endpoint is empty.
        if not resp.get('gainer_list') and rank_type != '1d':
            resp = client.active_gainer_loser(direction='gainer', rank_type='1d') or {}
        for item in resp.get('gainer_list', []) or []:
            t = item.get('ticker', item) if isinstance(item, dict) else item
            sym = t.get('symbol', '') if isinstance(t, dict) else (t if isinstance(t, str) else '')
            if sym:
                universe_symbols.add(str(sym).upper())
    except Exception as e:
        logger.warning("Could not fetch %s gainers for %s watchlist: %s", rank_type, phase, e)

    logger.info("%s watchlist universe size: %d", phase, len(universe_symbols))

    news_monitor = NewsMonitor(client, news_cfg)
    watchlist = []
    min_score = int(scan_cfg.get('catalyst_watchlist_min_news_score', 3))
    min_mkt = float(scan_cfg.get('catalyst_watchlist_min_mkt_cap', 1_000_000))
    max_mkt = float(scan_cfg.get('catalyst_watchlist_max_mkt_cap', 300_000_000))
    price_min = float(scan_cfg.get('extended_hours_price_min', 0.20))
    price_max = float(scan_cfg.get('extended_hours_price_max', 50.0))

    def _build_item(sym: str):
        try:
            analysis = news_monitor.analyze(sym)
            max_score = 0
            red_flags = analysis.get('red_flags', [])
            for h in analysis.get('headlines', []):
                s = h.get('score', 0)
                if isinstance(s, (int, float)):
                    max_score = max(max_score, int(s))
            if red_flags:
                return None
            if max_score < min_score:
                return None

            quote = {}
            try:
                quotes = client.get_quotes([sym], max_workers=2, ticker_ids={})
                quote = quotes.get(sym.upper(), {}) or {}
            except Exception:
                pass

            price = (
                float(quote.get('pprice') or 0)
                or float(quote.get('price') or 0)
                or float(quote.get('close') or 0)
                or float(quote.get('preClose') or 0)
                or 0
            )
            market_cap = float(quote.get('marketValue', 0) or 0)
            name = quote.get('name', '') or sym

            if price and not (price_min <= price <= price_max):
                return None
            if market_cap and not (min_mkt <= market_cap <= max_mkt):
                return None

            catalyst_headline = analysis.get('catalyst', '')
            if not catalyst_headline and analysis.get('headlines'):
                catalyst_headline = analysis['headlines'][0].get('title', '')

            return {
                'ticker': sym,
                'name': name,
                'status': 'WATCHLIST',
                'source': 'watchlist',
                'phase': phase,
                'price': price,
                'change_pct': 0.0,
                'volume': 0,
                'market_cap': market_cap,
                'scan_reason': f'{phase} catalyst score {max_score}/{min_score}',
                'scan_passed': True,
                'result': f'{phase} catalyst watchlist · score {max_score}',
                'news': analysis,
                'date': datetime.now().strftime('%Y-%m-%d'),
                'time': datetime.now().strftime('%H:%M:%S'),
                'catalyst_headline': catalyst_headline,
            }
        except Exception as e:
            logger.warning("Failed to build %s watchlist item for %s: %s", phase, sym, e)
            return None

    with ThreadPoolExecutor(max_workers=8) as ex:
        futures = [ex.submit(_build_item, sym) for sym in universe_symbols]
        for future in as_completed(futures):
            item = future.result(timeout=30)
            if item:
                watchlist.append(item)

    watchlist.sort(key=lambda x: max((h.get('score', 0) for h in x.get('news', {}).get('headlines', [])), default=0), reverse=True)
    watchlist = watchlist[:30]
    logger.info("%s watchlist completed: %d candidates", phase, len(watchlist))
    return watchlist

def _build_overnight_watchlist_from_scan(config: Dict[str, Any], client: WebullClient,
                                          all_gainers: List[Dict], all_losers: List[Dict],
                                          existing_watchlist: List[Dict]) -> List[Dict[str, Any]]:
    """
    Rebuild the OVERNIGHT watchlist during the actual overnight scan.

    Sources:
      - Current scan gainers/losers (from Alpaca/Yahoo re-pricing)
      - Existing preview watchlist items that still have recent news
      - News scoring filters out dead catalysts
    """
    phase = 'OVERNIGHT'
    scan_cfg = config.get('scanner', {})
    news_cfg = config.get('news', {})
    min_score = int(scan_cfg.get('catalyst_watchlist_min_news_score', 3))
    min_mkt = float(scan_cfg.get('catalyst_watchlist_min_mkt_cap', 1_000_000))
    max_mkt = float(scan_cfg.get('catalyst_watchlist_max_mkt_cap', 300_000_000))
    price_min = float(scan_cfg.get('extended_hours_price_min', 0.20))
    price_max = float(scan_cfg.get('extended_hours_price_max', 50.0))

    universe_symbols = set()
    for g in (all_gainers or []):
        t = g.get('ticker', '')
        if t:
            universe_symbols.add(str(t).upper())
    for l in (all_losers or []):
        t = l.get('ticker', '')
        if t:
            universe_symbols.add(str(t).upper())
    for w in (existing_watchlist or []):
        t = w.get('ticker', '')
        if t:
            universe_symbols.add(str(t).upper())

    logger.info("Rebuilding %s watchlist from %d scan symbols", phase, len(universe_symbols))

    news_monitor = NewsMonitor(client, news_cfg)
    watchlist = []

    for sym in universe_symbols:
        try:
            analysis = news_monitor.analyze(sym)
            max_score = 0
            red_flags = analysis.get('red_flags', [])
            for h in analysis.get('headlines', []):
                s = h.get('score', 0)
                if isinstance(s, (int, float)):
                    max_score = max(max_score, int(s))
            if red_flags:
                continue
            if max_score < min_score:
                continue

            price = 0.0
            market_cap = 0.0
            name = ''
            for g in (all_gainers or []) + (all_losers or []):
                if str(g.get('ticker', '')).upper() == sym:
                    price = float(g.get('price') or 0)
                    market_cap = float(g.get('market_cap') or 0)
                    name = g.get('name', '')
                    break
            if not price:
                try:
                    quotes = client.get_quotes([sym], max_workers=2, ticker_ids={})
                    quote = quotes.get(sym.upper(), {}) or {}
                    price = (
                        float(quote.get('pprice') or 0)
                        or float(quote.get('price') or 0)
                        or float(quote.get('close') or 0)
                        or float(quote.get('preClose') or 0)
                        or 0
                    )
                    market_cap = float(quote.get('marketValue', 0) or 0)
                    name = quote.get('name', '') or sym
                except Exception:
                    pass

            if price and not (price_min <= price <= price_max):
                continue
            if market_cap and not (min_mkt <= market_cap <= max_mkt):
                continue

            catalyst_headline = analysis.get('catalyst', '')
            if not catalyst_headline and analysis.get('headlines'):
                catalyst_headline = analysis['headlines'][0].get('title', '')

            watchlist.append({
                'ticker': sym,
                'name': name or sym,
                'status': 'WATCHLIST',
                'source': 'watchlist',
                'phase': phase,
                'price': price,
                'change_pct': 0.0,
                'volume': 0,
                'market_cap': market_cap,
                'scan_reason': f'{phase} catalyst score {max_score}/{min_score}',
                'scan_passed': True,
                'result': f'{phase} catalyst watchlist · score {max_score}',
                'news': analysis,
                'date': datetime.now().strftime('%Y-%m-%d'),
                'time': datetime.now().strftime('%H:%M:%S'),
                'catalyst_headline': catalyst_headline,
            })
        except Exception as e:
            logger.warning("Failed to rebuild %s watchlist item for %s: %s", phase, sym, e)

    watchlist.sort(key=lambda x: max((h.get('score', 0) for h in x.get('news', {}).get('headlines', [])), default=0), reverse=True)
    watchlist = watchlist[:30]
    logger.info("%s watchlist rebuilt: %d candidates", phase, len(watchlist))
    return watchlist


def _run_catalyst_watchlist(config: Dict[str, Any], args, client: WebullClient) -> Dict[str, Any]:
    """
    Backward-compatible catalyst watchlist run.
    Now generates the upcoming phase's preview watchlist using _build_phase_watchlist.
    """
    market = 'us'
    preview_phase = _get_phase_preview_window() or 'PRE-MARKET'
    web_path = Path.home() / 'Desktop/aeyeing.com/ozmoeg-latest.json'
    watchlist = _build_phase_watchlist(config, client, preview_phase, web_path)

    scan_stats = {
        'market': market,
        'market_status': 'CLOSED',
        'market_time': _format_market_time(),
        'total_scanned': len(watchlist),
        'gainers_scanned': len(watchlist),
        'losers_scanned': 0,
        'filter_pass_count': len(watchlist),
        'bounce_pass_count': 0,
        'bounce_results': [],
        'all_gainers': [],
        'all_losers': [],
        'pre_market_watchlist': watchlist,
        'phase_watchlists': {preview_phase: watchlist},
        'scan_time': time.time(),
    }

    website_updater = WebsiteUpdater(config.get('website_updater', {}), client)
    website_updater.update(watchlist, None, scan_stats)
    logger.info("Catalyst watchlist completed: %d candidates", len(watchlist))
    return {"scan_results": watchlist, "active_plan": None, "scan_stats": scan_stats, "sent_alerts_summary": []}

def _load_last_snapshot_tickers(client, repo_path: Path, limit: int = 80) -> Dict[str, list]:
    """Load tickers from the most recent successful snapshot so a flaky Webull ranking endpoint
    does not drop the whole watchlist.  Returns an empty dict if no snapshot exists."""
    try:
        snapshots = sorted(repo_path.glob('ozmoeg-latest_2*.json'))
        if not snapshots:
            return {"gainer_list": [], "loser_list": []}
        latest = snapshots[-1]
        data = json.loads(latest.read_text(encoding='utf-8'))
        gainers = data.get('all_gainers', []) or data.get('scan_results', []) or data.get('pre_market_results', [])
        # Convert result rows back to the Webull rank dict shape.
        out = {}
        if gainers:
            formatted = []
            for g in gainers[:limit]:
                sym = g.get('ticker') or g.get('symbol') or ''
                name = g.get('name', '')
                price = g.get('price', g.get('close', 0))
                formatted.append({
                    'ticker': {'symbol': sym, 'name': name, 'close': str(price)},
                    'symbol': sym,
                    'name': name,
                    'values': {'price': price, 'changeRatio': g.get('change_pct', 0) / 100.0 if g.get('change_pct') else 0},
                    'close': str(price),
                })
            out['gainer_list'] = formatted
        logger.info("Last-snapshot fallback returned %d gainers from %s", len(out.get('gainer_list', [])), latest.name)
        return out
    except Exception as e:
        logger.warning("Failed to load last snapshot tickers: %s", e)
        return {"gainer_list": [], "loser_list": []}


def _load_snapshot_ticker_index(repo_path: Path) -> Dict[str, Dict[str, Any]]:
    """Load the most recent scan snapshot and index tickers by symbol.

    Used to backfill name, market cap, float, country for Alpaca overnight quotes.
    """
    try:
        snapshots = sorted(repo_path.glob('ozmoeg-latest_2*.json'))
        if not snapshots:
            return {}
        latest = snapshots[-1]
        data = json.loads(latest.read_text(encoding='utf-8'))
        idx: Dict[str, Dict[str, Any]] = {}
        for key in ('all_gainers', 'all_losers', 'scan_results', 'pre_market_results',
                    'overnight_watchlist', 'open_watchlist', 'after_hours_watchlist'):
            for row in data.get(key, []) or []:
                if not isinstance(row, dict):
                    continue
                t = str(row.get('ticker') or row.get('symbol') or '').upper()
                if t and t not in idx:
                    idx[t] = row
        for rows in (data.get('phase_watchlists') or {}).values():
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                t = str(row.get('ticker') or row.get('symbol') or '').upper()
                if t and t not in idx:
                    idx[t] = row
        return idx
    except Exception as e:
        logger.warning("Failed to load snapshot ticker index: %s", e)
        return {}


def _enrich_overnight_from_snapshot(items: List[Dict], repo_path: Path) -> List[Dict]:
    """Backfill name, market cap, float, country for Alpaca overnight items.

    Alpaca market data does not include fundamentals, so we merge the last
    OzMoEg snapshot fields so the scanner filters and website display work.
    """
    if not items:
        return items
    idx = _load_snapshot_ticker_index(repo_path)
    for item in items:
        sym = str(item.get('ticker') or item.get('symbol') or '').upper()
        snap = idx.get(sym)
        # Normalise the ticker field to the Webull nested-dict shape so the
        # existing _extract_ticker_dict / _price helpers work unchanged.
        if isinstance(item.get('ticker'), str):
            item['symbol'] = sym
            item['ticker'] = {
                'symbol': sym,
                'name': item.get('name', sym),
                'volume': item.get('volume', 0),
                'price': item.get('price', 0),
                'pprice': item.get('price', 0),
                'close': item.get('close', 0),
                'preClose': item.get('close', 0),
                'changeRatio': item.get('change_pct', 0) / 100.0 if item.get('change_pct') else 0,
            }
        # Keep core Alpaca fields accessible at the top level.
        item['volume'] = item.get('volume', 0) or (snap.get('volume') if snap else 0)
        if item.get('change_pct'):
            item['changeRatio'] = item['change_pct'] / 100.0
        # Backfill from snapshot when available.
        if not snap:
            continue
        t = item['ticker']
        # Name
        item['name'] = snap.get('name') or item.get('name') or sym
        t['name'] = item['name']
        # Price reference: Alpaca 'close' is prev close, 'price' is current.
        item['pprice'] = item.get('price') or item.get('pprice') or snap.get('price')
        item['preClose'] = item.get('close') or snap.get('preClose') or snap.get('close')
        t['pprice'] = item['pprice']
        t['preClose'] = item['preClose']
        t['price'] = item['pprice']
        # Volume
        if item['volume'] <= 0 and snap.get('volume'):
            item['volume'] = snap['volume']
            t['volume'] = snap['volume']
        elif item['volume']:
            t['volume'] = item['volume']
        # Change ratio
        if item.get('changeRatio') is None and snap.get('change_pct'):
            item['changeRatio'] = snap['change_pct'] / 100.0
        if item.get('changeRatio'):
            t['changeRatio'] = item['changeRatio']
        # Market cap
        mcap = snap.get('market_cap') or snap.get('marketValue') or 0
        if mcap:
            item['marketValue'] = mcap
            item['market_cap'] = mcap
            t['marketValue'] = mcap
        # Float / outstanding shares
        fl = snap.get('float_shares') or snap.get('outstandingShares') or snap.get('totalShares') or 0
        if fl:
            item['outstandingShares'] = int(fl)
            item['float_shares'] = int(fl)
            t['outstandingShares'] = int(fl)
        # Country
        country = snap.get('country') or snap.get('_country')
        if country:
            item['country'] = country
            t['_country'] = country
    return items


def _build_overnight_universe(config: Dict[str, Any], repo_path: Path,
                         phase_watchlists: Dict[str, List[Dict[str, Any]]],
                         default_limit: int = 500) -> List[str]:
    """Build a ticker universe for Alpaca overnight scanning.

    Sources (in priority order):
      1. Explicit default_universe_file in config
      2. Tickers from the most recent successful scan snapshot
      3. Current phase watchlists
    """
    universe = set()
    # 1. optional static file
    universe_file = config.get('alpaca', {}).get('default_universe_file')
    if universe_file:
        try:
            p = Path(universe_file)
            if p.exists():
                for line in p.read_text(encoding='utf-8').splitlines():
                    t = line.strip().split('#')[0].strip().upper()
                    if t:
                        universe.add(t)
                logger.info("Loaded %d tickers from default_universe_file", len(universe))
        except Exception as e:
            logger.warning("Failed to read default_universe_file: %s", e)
    # 2. latest snapshot
    try:
        snapshots = sorted(repo_path.glob('ozmoeg-latest_2*.json'))
        if snapshots:
            latest = snapshots[-1]
            data = json.loads(latest.read_text(encoding='utf-8'))
            for key in ('all_gainers', 'all_losers', 'scan_results', 'pre_market_results'):
                for row in data.get(key, []) or []:
                    t = (row.get('ticker') or row.get('symbol'))
                    if t:
                        universe.add(str(t).upper())
            for key in ('overnight_watchlist', 'open_watchlist', 'after_hours_watchlist'):
                for row in data.get(key, []) or []:
                    t = (row.get('ticker') or row.get('symbol'))
                    if t:
                        universe.add(str(t).upper())
            for rows in (data.get('phase_watchlists') or {}).values():
                for row in rows or []:
                    t = (row.get('ticker') or row.get('symbol'))
                    if t:
                        universe.add(str(t).upper())
            logger.info("Loaded %d tickers from last snapshot %s", len(universe), latest.name)
    except Exception as e:
        logger.warning("Failed to load snapshot universe: %s", e)
    # 3. current phase watchlists
    for rows in phase_watchlists.values():
        for row in rows or []:
            t = (row.get('ticker') or row.get('symbol'))
            if t:
                universe.add(str(t).upper())
    result = sorted(universe)[:default_limit]
    logger.info("Overnight scanning universe: %d tickers", len(result))
    return result


def run_scan(config: Dict[str, Any], args) -> Dict[str, Any]:
    """Run single scanner cycle."""
    scan_type = config.get('scanner', {}).get('type', 'regular')  # 'regular' or 'bouncers'
    market = config.get('scanner', {}).get('market', 'us')
    market_status = _market_status_now(market)
    logger.info("=== Running OzMoEg %s Scan (Market=%s, Status=%s) ===", scan_type, market, market_status)

    # Reset Telegram dedup state at the start of a new US session (after market close)
    if str(market).lower() == 'us':
        _reset_telegram_state_after_close()

    # Check if this scan is allowed by cadence
    if not args.force and not _scan_allowed_minute(market, market_status):
        logger.info("Cadence gate: %s %s minute not aligned with schedule — skipping",
                    market.upper(), market_status)
        return {"skipped": True, "reason": "cadence gate"}

    # Re-apply overrides for US/AU mode and force mode effects (if any)
    if config.get('scanner', {}).get('market', 'us') != market:
        config['scanner']['market'] = market
        config['webull']['region_code'] = 18 if market == 'au' else 6
        config['webull']['market'] = market
        config.setdefault('news', {})['market'] = market

    # Merge active config merges for logging
    active_settings = {
        'market': market,
        'type': scan_type,
        'status': market_status,
        'force': bool(args.force)
    }

    try:
        # Get the client and run raw gainers / losers
        client = WebullClient(config.get('webull', {}))
        alpaca_client = AlpacaClient(config.get('alpaca', {}))

        # Determine scanning logic: pre-market and regular scan
        market_status_lower = market_status.lower()
        if market_status_lower in ('pre-market', 'after-hours'):
            # Special logic for extended-hours: lower news gate, relaxed TA
            pass

        # Phase preview watchlists: generate a news-only watchlist for the upcoming
        # market phase whenever we are inside a 30-minute preview window. These are
        # always generated, even when the market is currently active, so the Watchlist
        # tab is pre-populated before each phase transition.
        preview_phase = None
        phase_watchlists: Dict[str, List[Dict[str, Any]]] = {}
        if str(market).lower() == 'us':
            preview_phase = _get_phase_preview_window()
            if preview_phase:
                web_path = Path.home() / 'Desktop/aeyeing.com/ozmoeg-latest.json'
                phase_watchlists[preview_phase] = _build_phase_watchlist(config, client, preview_phase, web_path)

        # During CLOSED + a preview window (e.g. 20:30-20:59 ET for overnight preview)
        # there is no active market to scan, so run a watchlist-only update and exit.
        if market == 'us' and market_status == 'CLOSED' and preview_phase:
            scan_stats = {
                'market': market,
                'market_status': market_status,
                'market_time': _format_market_time(),
                'total_scanned': 0,
                'gainers_scanned': 0,
                'losers_scanned': 0,
                'filter_pass_count': len(phase_watchlists.get(preview_phase, [])),
                'bounce_pass_count': 0,
                'bounce_results': [],
                'all_gainers': [],
                'all_losers': [],
                'pre_market_watchlist': phase_watchlists.get(preview_phase, []),
                'phase_watchlists': phase_watchlists,
                'scan_time': time.time(),
            }
            website_updater = WebsiteUpdater(config.get('website_updater', {}), client)
            website_updater.update([], None, scan_stats)
            logger.info("Phase preview watchlist update completed: %s", preview_phase)
            return {"scan_results": [], "active_plan": None, "scan_stats": scan_stats, "sent_alerts_summary": []}

        # Determine the appropriate market-data client for the current market phase.
        market_status_lower = market_status.lower()

        # Overnight session (20:00-04:00 ET): Webull currently has no data, so use Alpaca.
        use_alpaca = market_status_lower == 'overnight' and alpaca_client.api_key
        if use_alpaca:
            logger.info("Overnight session detected — switching market-data client to Alpaca (feed=%s)", alpaca_client.feed)
            rank_client = alpaca_client
            # Build the overnight ticker universe from the last snapshot + phase watchlists.
            repo_path = Path(config.get('website_updater', {}).get('repo_path', 'C:/Users/elsha/Desktop/aeyeing.com'))
            overnight_universe = _build_overnight_universe(config, repo_path, phase_watchlists, default_limit=500)
            # Wrap Alpaca ranking so it uses our universe while keeping the same call signature.
            # Keep the real implementation to avoid recursion when we overwrite the instance method.
            _alpaca_impl = alpaca_client.active_gainer_loser
            def _alpaca_rank(direction, rank_type, attempts=2, **kwargs):
                try:
                    # The scanner sometimes passes `num`; normalise to `limit`.
                    limit = kwargs.pop('num', kwargs.pop('limit', 50))
                    resp = _alpaca_impl(direction=direction, rank_type=rank_type, limit=limit, ticker_pool=overnight_universe) or {"gainer_list": [], "loser_list": []}
                    # Backfill name/market-cap/float/country from last snapshot because Alpaca
                    # market data does not include fundamentals.
                    repo_path = Path(config.get('website_updater', {}).get('repo_path', 'C:/Users/elsha/Desktop/aeyeing.com'))
                    resp['gainer_list'] = _enrich_overnight_from_snapshot(resp.get('gainer_list', []), repo_path)
                    resp['loser_list'] = _enrich_overnight_from_snapshot(resp.get('loser_list', []), repo_path)
                    return resp
                except Exception as e:
                    logger.warning("Alpaca rank failed: %s (kwargs=%s)", e, kwargs)
                    return {"gainer_list": [], "loser_list": []}
            rank_client.active_gainer_loser = _alpaca_rank
        else:
            rank_client = client

        if market_status_lower == 'pre-market':
            rank_type = 'preMarket'
        elif market_status_lower == 'after-hours':
            rank_type = 'afterMarket'
        elif market_status_lower == 'open':
            rank_type = 'openMarket'
        elif market_status_lower == 'overnight':
            # Alpaca overnight feed is used; rank_type is cosmetic here.
            rank_type = 'overnight'
        elif market_status_lower == 'closed':
            rank_type = 'preMarket'  # try to get something during the watchlist gap; normal scan won't run here
        else:
            rank_type = 'openMarket'

        logger.info(f"Starting US scan at {_format_market_time()} (status={market_status}, rank={rank_type})")

        # Main scanner run with retry and daily fallback.
        def _fetch_rank(direction, rt, attempts=2):
            for attempt in range(attempts):
                try:
                    resp = rank_client.active_gainer_loser(direction=direction, rank_type=rt) or {"gainer_list": [], "loser_list": []}
                    if resp.get('gainer_list') or resp.get('loser_list'):
                        return resp
                except Exception as e:
                    logger.warning("%s fetch attempt %d failed (rank_type=%s): %s", direction, attempt+1, rt, e)
            return {"gainer_list": [], "loser_list": []}

        gainer_loser = _fetch_rank('gainer', rank_type)
        if not gainer_loser.get('gainer_list') and not gainer_loser.get('loser_list') and not use_alpaca:
            logger.info("Empty response from rank_type=%s — trying 1d fallback", rank_type)
            gainer_loser = _fetch_rank('gainer', '1d')
        if not gainer_loser.get('gainer_list') and not gainer_loser.get('loser_list'):
            if use_alpaca:
                logger.warning("Alpaca returned no overnight movers — falling back to last successful snapshot tickers")
            else:
                logger.warning("Webull ranking endpoints returned no data — falling back to last successful snapshot tickers")
            repo_path = Path(config.get('website_updater', {}).get('repo_path', 'C:/Users/elsha/Desktop/aeyeing.com'))
            gainer_loser = _load_last_snapshot_tickers(client, repo_path, limit=80)

        # Reduce depth during extended/overnight sessions to keep the 1-minute cadence.
        if market_status_lower in ('overnight', 'pre-market', 'after-hours'):
            all_gainers = gainer_loser.get('gainer_list', [])[:20]
            all_losers = []
        else:
            all_gainers = gainer_loser.get('gainer_list', [])[:40]
            all_losers = gainer_loser.get('loser_list', [])[:40]
        logger.info("Fetched %d gainers and %d losers", len(all_gainers), len(all_losers))

        # If we still have no losers but have gainers, ask for losers explicitly.
        if all_gainers and not all_losers:
            for loser_rank_type in (rank_type, '1d'):
                try:
                    loser_resp = rank_client.active_gainer_loser(direction='loser', rank_type=loser_rank_type) or {"gainer_list": [], "loser_list": []}
                    all_losers = loser_resp.get('loser_list', [])
                    logger.info("Explicit loser fetch (rank_type=%s) returned %d losers", loser_rank_type, len(all_losers))
                    if all_losers:
                        break
                except Exception as e:
                    logger.warning("Loser fetch failed (rank_type=%s): %s", loser_rank_type, e)

        # Build scanner, feeding the current market_status so that the scanner uses
        # the same relaxed/regular thresholds as the website promises. The explicit
        # setting overrides the scanner's own ET clock detection.
        scanner_cfg = config.get('scanner', {})
        scanner_cfg['market_status'] = market_status
        # During overnight, Webull individual quotes can be stale/spotty for micro-caps.
        # Use Yahoo Finance for broad re-pricing. Tiingo 24x5 is more accurate but currently
        # rate-limited on the free tier, so it is disabled by default; set
        # use_tiingo_fallback=True once quota resets or after upgrading.
        if use_alpaca:
            scanner_cfg['use_yahoo_fallback'] = True
            scanner_cfg['yahoo'] = {'timeout': 10.0, 'rate_limit_sleep': 0.15}
            scanner_cfg['use_tiingo_fallback'] = False
            scanner_cfg['tiingo'] = {'timeout': 15.0, 'rate_limit_sleep': 1.0}
            scanner_cfg['tiingo_top_n'] = 5
            scanner_cfg['tiingo_gainers_only'] = True
        scanner = SmallCapScanner(rank_client, scanner_cfg, config.get('webull', {}).get('region_code', 6), market)

        # Separate regular candidates from bounce candidates (bouncers)
        regular_candidates = []
        bounce_candidates = []
        all_gainers_output = []
        all_losers_output = []

        # Batch-enrich all gainers in one parallel quote call, then filter.
        enriched_gainers = scanner.enrich_gainers_with_quotes(all_gainers)
        for enriched in enriched_gainers:
            # Tag the phase so _change_pct does not infer extended-hours from a
            # stale close and inflate the displayed percentage 100x.
            enriched['market_status'] = market_status
            passed, reason = scanner._passes_filter_with_reason(enriched, mode='momentum')
            enriched['_scan_passed'] = passed
            enriched['_scan_reason'] = reason
            if passed:
                regular_candidates.append(enriched)

        # Enrich losers with quotes so _price/_change_pct use reliable data.
        enriched_losers = scanner.enrich_gainers_with_quotes(all_losers)

        # Bounce scanner pass (Option C — beaten-down losers; research-only, never alerted)
        for gainer in enriched_losers:
            gainer['market_status'] = market_status
            passed, reason = scanner._passes_filter_with_reason(gainer, mode='bounce')
            gainer['_scan_passed'] = passed
            gainer['_scan_reason'] = reason
            if passed:
                bounce_candidates.append(gainer)

        def _build_bounce_result(gainer: Dict) -> Dict:
            """Build a website-ready bounce result dict with all fields the bubble chart and tables expect."""
            ticker = _symbol(gainer)
            name = _name(gainer)
            sec_filings_summary = ''
            try:
                sec_filings_summary = summarize_filings(ticker, max_age_days=90, max_results=3)
            except Exception as e:
                logger.debug("SEC filings lookup failed for bounce %s: %s", ticker, e)
            return {
                'ticker': ticker,
                'name': name,
                'status': 'BOUNCE',
                'source': 'bounce',
                'price': _price(gainer),
                'change_pct': _change_pct(gainer),
                'volume': _volume(gainer),
                'market_cap': _market_cap(gainer),
                'float_shares': _float_shares(gainer),
                'country': _country(gainer),
                'cap_size': _cap_size(_market_cap(gainer)),
                'is_penny_stock': _is_penny_stock(_price(gainer)),
                'scan_reason': _scan_reason(gainer),
                'scan_passed': _scan_passed(gainer),
                'sec_filings': sec_filings_summary,
                'result': _scan_reason(gainer) or f"{('+' if _change_pct(gainer) >= 0 else '')}{_change_pct(gainer):.1f}%",
                'reason_note': 'bounce_research'
            }

        # Results list contains ALERT and CANDIDATE entries only.
        # Bounce candidates are research-only and live in bounce_results separately.
        scan_results = []

        # Create entries for bounce candidates (never alert) — keep them out of scan_results
        # so the bubble chart and main scanner table only show momentum setups.
        bounce_results_enriched = []
        for gainer in bounce_candidates:
            br = _build_bounce_result(gainer)
            bounce_results_enriched.append(br)

        # Store enriched gainer/loser payloads for the website bubble chart and tables.
        # Use enriched data so preClose/price are reliable and change_pct is meaningful.
        # Restrict to the scanner's small-cap universe so mega/large caps don't appear.
        # Only include true gainers (positive change) in the gainers list; losers belong in all_losers.
        max_bubble_mcap = float(config.get('scanner', {}).get('max_market_cap', 300_000_000))
        for gainer in enriched_gainers:
            mcap = _market_cap(gainer)
            cap_size = _cap_size(mcap)
            change_pct = _change_pct(gainer)
            if change_pct <= 0:
                continue
            if mcap > max_bubble_mcap or cap_size not in ('nano-cap', 'micro-cap', 'small-cap'):
                continue
            all_gainers_output.append({
                'ticker': _symbol(gainer),
                'name': _name(gainer),
                'price': _price(gainer),
                'change_pct': _change_pct(gainer),
                'volume': _volume(gainer),
                'rvol': _rvol(gainer),
                'market_cap': mcap,
                'float_shares': _float_shares(gainer),
                'cap_size': cap_size,
                'is_penny_stock': _is_penny_stock(_price(gainer)),
                'country': _country(gainer),
                'passed': _scan_passed(gainer),
                'reason': _scan_reason(gainer)
            })
        for gainer in enriched_losers:
            mcap = _market_cap(gainer)
            cap_size = _cap_size(mcap)
            change_pct = _change_pct(gainer)
            if change_pct >= 0:
                continue
            if mcap > max_bubble_mcap or cap_size not in ('nano-cap', 'micro-cap', 'small-cap'):
                continue
            all_losers_output.append({
                'ticker': _symbol(gainer),
                'name': _name(gainer),
                'price': _price(gainer),
                'change_pct': _change_pct(gainer),
                'volume': _volume(gainer),
                'rvol': _rvol(gainer),
                'market_cap': mcap,
                'float_shares': _float_shares(gainer),
                'cap_size': cap_size,
                'is_penny_stock': _is_penny_stock(_price(gainer)),
                'country': _country(gainer),
                'passed': _scan_passed(gainer),
                'reason': _scan_reason(gainer)
            })

        # During overnight, rebuild the OVERNIGHT watchlist from live scan results so it
        # does not stay frozen from the preview window for the entire session.
        if market_status_lower == 'overnight':
            phase_watchlists['OVERNIGHT'] = _build_overnight_watchlist_from_scan(
                config, client, all_gainers_output, all_losers_output,
                phase_watchlists.get('OVERNIGHT', [])
            )

        # Determine scan status — keys must match website_updater.py expectations
        scan_stats = {
            'us_filters': config.get('scanner', {}).get('us_filters', {}),
            'au_filters': config.get('scanner', {}).get('au_filters', {}),
            'market': market,
            'market_status': scanner.cfg.get('market_status', market_status).upper(),
            'market_time': _format_market_time(),
            'total_scanned': len(all_gainers),
            'gainers_scanned': len(all_gainers),
            'losers_scanned': len(all_losers),
            'filter_pass_count': len(regular_candidates),
            'bounce_pass_count': len(bounce_results_enriched),
            'bounce_results': bounce_results_enriched,
            'all_gainers': all_gainers_output,
            'all_losers': all_losers_output,
            'phase_watchlists': phase_watchlists,
            'scan_time': time.time()
        }

        # scan_results currently contains only momentum candidates (regular + exempt).
        # Convert them into ALERT/CANDIDATE rows with TA, news, and trade plans.
        
        # Create entries for regular candidates in parallel.
        # Each candidate still needs TA, news and a trade plan, but we run them
        # concurrently with a small thread pool instead of blocking sequentially.
        def _build_regular_result(gainer, bars_1m=None):
            ticker = _symbol(gainer)
            name = _name(gainer)

            # Technical analysis engine
            analyzer = TechnicalAnalyzer(config.get('analyzer', {}))
            analysis = analyzer.analyze(gainer)
            gainer['ta'] = analysis

            # News monitor and scoring
            news_monitor = NewsMonitor(client, config.get('news', {}))
            news_data = news_monitor.analyze(ticker)
            gainer['news'] = news_data

            # Build trade plan from quote fields
            planner = TradePlanner(config.get('strategy', {}))
            entry_price = _price(gainer)
            atr_val = analysis.get('atr', 0) or 0
            confidence = 'HIGH' if analysis.get('near_demand') else 'MED'
            account_balance = config.get('strategy', {}).get('account_balance', 10000.0)
            plan = planner.plan_trade(ticker, entry_price, atr_val, confidence=confidence, account_balance=account_balance)

            is_live_setup = (
                ticker and plan and
                (plan.get('entry_price') is not None or plan.get('entry') is not None) and
                (plan.get('stop_loss') is not None or plan.get('stop') is not None) and
                plan.get('targets') and
                plan.get('risk_reward') is not None
            )
            status = 'ALERT' if is_live_setup else 'CANDIDATE'

            # Build a concise result summary for the table
            entry = plan.get('entry') or plan.get('entry_price') or _price(gainer) or 0
            stop = plan.get('stop') or plan.get('stop_loss') or 0
            targets = plan.get('targets', {})
            t1 = targets.get('t1') if isinstance(targets, dict) else None
            t2 = targets.get('t2') if isinstance(targets, dict) else None
            t3 = targets.get('t3') if isinstance(targets, dict) else None
            change_str = f"{('+' if _change_pct(gainer) >= 0 else '')}{_change_pct(gainer):.1f}%"
            price_str = f"${float(entry):.2f}" if entry else '—'
            if status == 'ALERT' and entry and stop:
                result_summary = f"{change_str} · Entry {price_str} · T1 ${float(t1):.2f} · T2 ${float(t2):.2f} · T3 ${float(t3):.2f}" if t1 and t2 and t3 else change_str
            else:
                result_summary = _scan_reason(gainer) or change_str

            # Tape / volume indicator (15s proxy). Pass the inner ticker dict which holds
            # volume and average-volume fields enriched by the scanner quote batch.
            tape_analyzer = TapeAnalyzer(config.get('tape', {}))
            tape_data = tape_analyzer.analyze_ticker(ticker, bars_1m, gainer.get('ticker', gainer))
            gainer['tape'] = tape_data

            # Targeted AKAN-like filter: a US ALERT must have either a real catalyst or live
            # intraday tape momentum. Without either, it is a gap-and-fade CANDIDATE.
            # Additionally require a minimum dollar-volume threshold so low-conviction
            # micro-cap noise (e.g., corrupted float data) does not become an ALERT.
            if market == 'us' and status == 'ALERT':
                news_score = 0
                try:
                    news_score = int(news_data.get('max_score', 0) or 0)
                except (TypeError, ValueError):
                    news_score = 0
                price_velocity_pct = float(tape_data.get('price_velocity_pct', 0) or 0)
                volume_acceleration = float(tape_data.get('volume_acceleration', 0) or 0)
                large_bar_count = int(tape_data.get('large_bar_count', 0) or 0)
                rvol = float(tape_data.get('rvol', 0) or 0)
                buy_pressure_pct = float(tape_data.get('buy_pressure_pct', 0) or 0)
                recent_pct_of_adv = float(tape_data.get('recent_pct_of_adv', 0) or 0)
                has_price_move = price_velocity_pct >= 5.0 or large_bar_count >= 5
                has_volume_confirm = (
                    volume_acceleration >= 0.5 or
                    rvol >= 15.0 or
                    buy_pressure_pct >= 70.0 or
                    recent_pct_of_adv >= 200.0
                )
                tape_momentum = has_price_move and has_volume_confirm
                # Fresh news alone is not enough for an ALERT; it must also show live tape
                # movement (price velocity or large bars) so stale-news gaps don't sit in the
                # ALERT table waiting for momentum that may never arrive.
                has_price_movement = price_velocity_pct >= 5.0 or large_bar_count >= 5
                price = float(_price(gainer) or 0)
                volume = int(_volume(gainer) or 0)
                dollar_volume = price * volume
                min_alert_dollar_volume = float(config.get('scanner', {}).get('min_alert_dollar_volume', 1_000_000))
                if news_score == 0 and not tape_momentum:
                    status = 'CANDIDATE'
                    result_summary = _scan_reason(gainer) or change_str
                elif news_score > 0 and not has_price_movement:
                    status = 'CANDIDATE'
                    result_summary = f"News score {news_score} but no live price movement"
                elif news_score == 0 and tape_momentum and dollar_volume < min_alert_dollar_volume:
                    status = 'CANDIDATE'
                    result_summary = f"Tape momentum but low dollar volume ${dollar_volume:,.0f}"

            if market == 'us' and status == 'CANDIDATE':
                price_velocity_pct = float(tape_data.get('price_velocity_pct', 0) or 0)
                large_bar_count = int(tape_data.get('large_bar_count', 0) or 0)
                rvol = float(tape_data.get('rvol', 0) or 0)
                buy_pressure_pct = float(tape_data.get('buy_pressure_pct', 0) or 0)
                volume_acceleration = float(tape_data.get('volume_acceleration', 0) or 0)
                recent_pct_of_adv = float(tape_data.get('recent_pct_of_adv', 0) or 0)
                outstanding = float(_float_shares(gainer) or 0)
                current_volume = int(_volume(gainer) or 0)
                vfr = (current_volume / outstanding) if outstanding > 0 else 0.0
                min_vfr = float(config.get('scanner', {}).get('min_volume_float_ratio', 0.5))

                # A real mover must show live price action (large bars / price velocity) plus
                # meaningful volume confirmation. Tickers that sit with a big % gap but no
                # 1m movement are stale gap-and-fade and should drop from the list.
                # Fresh news alone can keep a ticker because it may be on the verge of moving.
                has_live_price_move = price_velocity_pct >= 5.0 or large_bar_count >= 5
                has_volume_confirm = (
                    rvol >= 2.0 or
                    volume_acceleration >= 0.5 or
                    buy_pressure_pct >= 70.0 or
                    recent_pct_of_adv >= 200.0 or
                    vfr >= min_vfr
                )
                has_fresh_news = bool(news_data.get('headlines')) and int(news_data.get('max_score', 0) or 0) > 0

                # Pre-market gaps often sit with stale 1m bars because there is no continuous tape.
                # Keep the candidate if it has either live tape momentum, fresh news, or a meaningful
                # pre-market price gap with confirming relative volume.
                change_pct = abs(_change_pct(gainer) or 0)
                is_premarket_gap = market_status.lower() == 'pre-market' and change_pct >= 15.0 and rvol >= 1.5
                is_alive = (has_live_price_move and has_volume_confirm) or has_fresh_news or is_premarket_gap
                if not is_alive:
                    logger.info("Dropping dead candidate %s: no live price movement (pv=%.2f%% bars=%d rvol=%.2f)",
                                ticker, price_velocity_pct, large_bar_count, rvol)
                    return None

            # Fetch recent SEC EDGAR filings only for ALERT rows to save time.
            # Candidates are filtered later and rarely need SEC context; BOUNCE rows are handled below.
            sec_filings_summary = ''
            if status == 'ALERT':
                try:
                    sec_filings_summary = summarize_filings(ticker, max_age_days=90, max_results=3)
                except Exception as e:
                    logger.debug("SEC filings lookup failed for %s: %s", ticker, e)

            return {
                'ticker': ticker,
                'name': name,
                'status': status,
                'source': 'regular',
                'price': _price(gainer),
                'change_pct': _change_pct(gainer),
                'volume': _volume(gainer),
                'market_cap': _market_cap(gainer),
                'float_shares': _float_shares(gainer),
                'country': _country(gainer),
                'cap_size': _cap_size(_market_cap(gainer)),
                'is_penny_stock': _is_penny_stock(_price(gainer)),
                'scan_reason': _scan_reason(gainer),
                'scan_passed': _scan_passed(gainer),
                'sec_filings': sec_filings_summary,
                'result': result_summary,
                'plan': plan,
                'ta': analysis,
                'news': news_data,
                'tape': tape_data,
                'date': datetime.now().strftime('%Y-%m-%d'),
                'time': datetime.now().strftime('%H:%M:%S'),
                'skip_news_check': (market_status.lower() in ('open', 'after-hours')),
                'red_flag': bool(news_data.get('red_flags') and len(news_data.get('red_flags')) > 0),
            }

        # Pre-fetch 1-minute bars for regular candidates to feed live tape momentum metrics.
        # Webull unauthenticated bars are often stale in pre-market, so we fall back to Yahoo Finance
        # 1m pre-market bars which carry live price action even when volume is not yet reported.
        bars_by_ticker: Dict[str, Any] = {}
        if market == 'us' and config.get('tape', {}).get('fetch_15s_bars', True):
            try:
                max_bars = int(config.get('tape', {}).get('bar_count', 40))
            except Exception:
                max_bars = 40

            def _is_bar_fresh(df):
                if df is None or (isinstance(df, (list, tuple)) and len(df) == 0):
                    return False
                if hasattr(df, 'empty') and df.empty:
                    return False
                try:
                    idx = df.index[-1] if hasattr(df.index, '__len__') else None
                    if idx is not None:
                        ts = pd.to_datetime(idx)
                        now_utc = pd.Timestamp.utcnow()
                        return (now_utc - ts).total_seconds() <= 600
                except Exception:
                    pass
                return False

            def _fetch_yahoo_bars(tkr):
                try:
                    import yfinance as yf
                    df = yf.Ticker(tkr).history(period='1d', interval='1m', prepost=True)
                    if df is not None and not df.empty:
                        # Normalize column names to lower case to match the tape analyzer's expectations.
                        df = df.rename(columns=str.lower).copy()
                        df['source'] = 'yahoo'
                        return tkr, df
                except Exception as e:
                    logger.debug("Yahoo bar fetch failed for %s: %s", tkr, e)
                return tkr, None

            def _fetch_bars(tkr):
                # Try Webull first for live volume-aware bars.
                try:
                    df = client.get_bars(tkr, interval='m1', count=max_bars)
                    if df is not None and _is_bar_fresh(df):
                        if 'source' not in df.columns:
                            df['source'] = 'webull'
                        return tkr, df
                except Exception as e:
                    logger.debug("Webull bar fetch failed for %s: %s", tkr, e)
                # Fall back to Yahoo Finance for live pre-market price action.
                return _fetch_yahoo_bars(tkr)

            # Cap concurrent bar fetches and enforce a hard total-time budget so
            # the scanner stays within the 1-minute cadence target. We only need
            # bars for the top candidates that may become ALERTs; the tape
            # analyzer already falls back to quote-based rvol when bars are absent.
            # Fetch 1m bars for regular candidates in all market phases, including PRE-MARKET.
            # Live tape momentum is required to keep the dead-ticker filter honest.
            max_bar_candidates = min(5, len(regular_candidates))
            bar_candidates = regular_candidates[:max_bar_candidates]
            bar_total_budget = 5  # seconds for the whole bar window
            with ThreadPoolExecutor(max_workers=3) as bar_ex:
                bar_futures = [bar_ex.submit(_fetch_bars, _symbol(g)) for g in bar_candidates]
                done, pending = wait(bar_futures, timeout=bar_total_budget)
                for future in done:
                    try:
                        tkr, df = future.result(timeout=1)
                        if df is not None:
                            bars_by_ticker[tkr] = df
                    except Exception as e:
                        logger.debug("Bar fetch future failed: %s", e)
                for fut in pending:
                    fut.cancel()
            logger.info("Fetched live 1m bars for %d/%d top regular candidates", len(bars_by_ticker), len(bar_candidates))

        # ── Top-gainer tape exemption (Option B) ─────────────────────────────
        # Tickers in the top-10 gainer list with >25% move that failed normal scanner
        # gates may still be explosive. Fetch 1m bars for them, run tape analysis, and
        # promote those with live tape momentum to CANDIDATE. They are dropped on the
        # next scan if momentum dies or they fall out of the top 10.
        exempt_candidates: List[Dict[str, Any]] = []
        if market == 'us':
            exempt_move_min = float(config.get('scanner', {}).get('exempt_min_change_pct', 25.0))
            exempt_top_n = int(config.get('scanner', {}).get('exempt_top_n', 10))
            exempt_momentum_min = float(config.get('scanner', {}).get('exempt_min_tape_momentum', 0.0))
            exempt_rvol_floor = float(config.get('tape', {}).get('dead_rvol_floor', 15.0))

            # Identify rejected top gainers not already normal candidates
            processed_tickers = {_symbol(g) for g in regular_candidates}
            top_gainers_sorted = sorted(
                all_gainers,
                key=lambda x: abs(_change_pct(x) or 0),
                reverse=True
            )
            exempt_gainers = [
                g for g in top_gainers_sorted[:exempt_top_n]
                if _symbol(g) not in processed_tickers
                and abs(_change_pct(g) or 0) > exempt_move_min
            ]

            if exempt_gainers:
                # Fetch 1m bars for exemption candidates (always, including PRE-MARKET)
                exempt_bar_budget = 5
                with ThreadPoolExecutor(max_workers=3) as bar_ex:
                    exempt_futures = [bar_ex.submit(_fetch_bars, _symbol(g)) for g in exempt_gainers]
                    done, pending = wait(exempt_futures, timeout=exempt_bar_budget)
                    for future in done:
                        try:
                            tkr, df = future.result(timeout=1)
                            if df is not None:
                                bars_by_ticker[tkr] = df
                        except Exception as e:
                            logger.debug("Exempt bar fetch future failed: %s", e)
                    for fut in pending:
                        fut.cancel()

                tape_analyzer = TapeAnalyzer(config.get('tape', {}))
                for g in exempt_gainers:
                    tkr = _symbol(g)
                    tape_data = tape_analyzer.analyze_ticker(tkr, bars_by_ticker.get(tkr), g.get('ticker', g))
                    price_velocity_pct = float(tape_data.get('price_velocity_pct', 0) or 0)
                    volume_acceleration = float(tape_data.get('volume_acceleration', 0) or 0)
                    large_bar_count = int(tape_data.get('large_bar_count', 0) or 0)
                    rvol = float(tape_data.get('rvol', 0) or 0)
                    buy_pressure_pct = float(tape_data.get('buy_pressure_pct', 0) or 0)
                    recent_pct_of_adv = float(tape_data.get('recent_pct_of_adv', 0) or 0)
                    current_dollar_volume = _price(g) * _volume(g)
                    tape_age_seconds = int(tape_data.get('stale_age_seconds', 0) or 0)
                    tape_is_fresh = not tape_data.get('stale', False) and tape_age_seconds < 1800
                    has_price_move = price_velocity_pct >= 5.0 or large_bar_count >= 5
                    has_volume_confirm = (
                        volume_acceleration >= 0.5 or
                        rvol >= exempt_rvol_floor or
                        buy_pressure_pct >= 70.0 or
                        recent_pct_of_adv >= 200.0 or
                        current_dollar_volume >= 5_000_000
                    )
                    has_momentum = has_price_move and has_volume_confirm
                    # Fallback: if Webull did not return usable bars but the ticker is a top
                    # gainer with enormous quote-level volume (RVOL + dollar volume), treat
                    # it as a genuine momentum play anyway. Bar data can be missing during
                    # pre-market for recent runners, but the quote-level move is real.
                    # Stale tape data (>30 min old) is rejected so dead tickers like PMN
                    # don't recycle just because they gapped hours ago.
                    strong_quote_momentum = (
                        not has_price_move and
                        tape_is_fresh and
                        (rvol >= 2.0 or current_dollar_volume >= 3_000_000)
                    )
                    if has_momentum or strong_quote_momentum:
                        g['_scan_passed'] = True
                        g['_scan_reason'] = f"Top gainer tape exempt ({_change_pct(g):.1f}%, rvol {tape_data.get('rvol', 0):.1f}x)"
                        g['tape'] = tape_data
                        exempt_candidates.append(g)
                        logger.info("Top-gainer tape exemption: %s +%.1f%% RVOL %.1fx", tkr, _change_pct(g), tape_data.get('rvol', 0) or 0)
                    else:
                        logger.info("Top-gainer tape exemption rejected %s: no momentum / stale tape", tkr)

        with ThreadPoolExecutor(max_workers=8) as ex:
            futures = [ex.submit(_build_regular_result, g, bars_by_ticker.get(_symbol(g))) for g in regular_candidates]
            for future in as_completed(futures):
                try:
                    result = future.result(timeout=30)
                    if result is not None:
                        scan_results.append(result)
                except Exception as e:
                    logger.warning("Failed to build regular result: %s", e)

        # Build results for exempt candidates in parallel with source tag
        def _build_exempt_result(gainer):
            ticker = _symbol(gainer)
            name = _name(gainer)
            analyzer = TechnicalAnalyzer(config.get('analyzer', {}))
            analysis = analyzer.analyze(gainer)
            news_monitor = NewsMonitor(client, config.get('news', {}))
            news_data = news_monitor.analyze(ticker)
            planner = TradePlanner(config.get('strategy', {}))
            entry_price = _price(gainer)
            atr_val = analysis.get('atr', 0) or 0
            confidence = 'HIGH' if analysis.get('near_demand') else 'MED'
            account_balance = config.get('strategy', {}).get('account_balance', 10000.0)
            plan = planner.plan_trade(ticker, entry_price, atr_val, confidence=confidence, account_balance=account_balance)
            tape_data = gainer.get('tape') or {}
            change_pct = _change_pct(gainer)
            change_str = f"{('+' if change_pct >= 0 else '')}{change_pct:.1f}%"
            sec_filings_summary = ''
            # Exempt top-gainer candidates are always CANDIDATE; skip SEC to speed up scans.
            return {
                'ticker': ticker,
                'name': name,
                'status': 'CANDIDATE',
                'source': 'top_gainer_exempt',
                'price': _price(gainer),
                'change_pct': change_pct,
                'volume': _volume(gainer),
                'market_cap': _market_cap(gainer),
                'float_shares': _float_shares(gainer),
                'country': _country(gainer),
                'cap_size': _cap_size(_market_cap(gainer)),
                'is_penny_stock': _is_penny_stock(_price(gainer)),
                'scan_reason': gainer.get('_scan_reason', f"Top gainer tape exempt ({change_str})"),
                'scan_passed': True,
                'sec_filings': sec_filings_summary,
                'result': f"Top-10 gainer tape momentum · {change_str}",
                'plan': plan,
                'ta': analysis,
                'news': news_data,
                'tape': tape_data,
                'date': datetime.now().strftime('%Y-%m-%d'),
                'time': datetime.now().strftime('%H:%M:%S'),
                'skip_news_check': (market_status.lower() in ('open', 'after-hours')),
                'red_flag': bool(news_data.get('red_flags') and len(news_data.get('red_flags')) > 0),
            }

        with ThreadPoolExecutor(max_workers=8) as ex:
            futures = [ex.submit(_build_exempt_result, g) for g in exempt_candidates]
            for future in as_completed(futures):
                try:
                    result = future.result(timeout=30)
                    if result is not None:
                        scan_results.append(result)
                except Exception as e:
                    logger.warning("Failed to build exempt result: %s", e)



        # Telegram is suppressed when market is closed and reduced to active-hours only.
        # ALERTs are sent as a pre-market summary; CANDIDATEs are reported individually
        # when the user has enabled candidate pass-through.
        sent_alerts_summary = []
        tg_allowed = _is_telegram_notification_allowed(market, market_status)
        if tg_allowed and market == 'us' and config.get('scanner', {}).get('enabled', True):
            notifier = Notifier(config)
            # Send a single pre-market summary of unique ALERT triggers instead of one message per ticker.
            summary_sent = notifier.send_pre_market_summary(scan_results, market=market, market_status=market_status)
            sent_alerts_summary.append({'summary': summary_sent})

            # Candidate pass-through: notify only for NEW candidates/triggers or re-entries.
            # Existing ones are summarized at the end to avoid Telegram noise every scan.
            if is_enabled(config, "telegram_candidate_notifications"):
                candidates = [r for r in (scan_results or []) if r.get('status') == 'CANDIDATE' and r.get('plan')]
                candidate_tickers = [c.get('ticker') for c in candidates]
                # Load previous candidate list from JSON lock file
                import json as _json
                CANDIDATE_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
                prev_state_path = CANDIDATE_STATE_FILE
                prev_state = {'candidates': []}
                if prev_state_path.exists():
                    try:
                        prev_state = _json.loads(prev_state_path.read_text(encoding='utf-8'))
                    except Exception:
                        prev_state = {'candidates': []}
                prev_candidates = set(prev_state.get('candidates', []))
                new_candidates = [c for c in candidates if c.get('ticker') not in prev_candidates]
                existing_candidates = [c.get('ticker') for c in candidates if c.get('ticker') in prev_candidates]
                # Send individual messages for new candidates
                for cand in new_candidates:
                    try:
                        if notifier.send_alert(cand, market=market, market_status=market_status):
                            cand['_telegram_sent'] = True
                            sent_alerts_summary.append({'candidate_new': cand.get('ticker')})
                    except Exception as e:
                        logger.warning("Candidate Telegram send failed for %s: %s", cand.get('ticker'), e)
                # Send a concise summary of existing candidates only when there is something new to report
                if new_candidates and existing_candidates:
                    summary_msg = f"Still candidates: {', '.join(existing_candidates)}"
                    try:
                        notifier.send_telegram(summary_msg, disable_notification=True)
                        sent_alerts_summary.append({'candidate_summary': existing_candidates})
                    except Exception as e:
                        logger.warning("Candidate summary Telegram send failed: %s", e)
                # Persist the full current candidate list so the next scan only reports genuinely new additions.
                current_candidate_tickers = [c.get('ticker') for c in candidates if c.get('ticker')]
                CANDIDATE_STATE_FILE.write_text(_json.dumps({'candidates': current_candidate_tickers}, indent=2), encoding='utf-8')
        elif not tg_allowed:
            logger.info("Telegram notifications suppressed: market=%s status=%s", market, market_status)

        # Update the website (html + json) with full scan data
        active_plan = None
        for result in scan_results:
            if result.get('status') == 'ALERT' and result.get('plan'):
                active_plan = result
                break
        website_updater = WebsiteUpdater(
            config.get('website_updater', {}),
            client
        )
        website_updater.update(
            scan_results, active_plan, scan_stats
        )
        logger.info("Website update completed successfully")
        return {"scan_results": scan_results, "active_plan": active_plan, "scan_stats": scan_stats, "sent_alerts_summary": sent_alerts_summary}
    except Exception as e:
        logger.error("Error in run_scan: %s", e)
        import traceback
        logger.error("Stack trace: %s", traceback.format_exc())
        try:
            safe_scan_stats = scan_stats if scan_stats is not None else {}
        except NameError:
            safe_scan_stats = {}
        return {"scan_results": [], "active_plan": None, "scan_stats": safe_scan_stats, "sent_alerts_summary": {}, "error": str(e)}
def main():
    parser = argparse.ArgumentParser(description='OzMoEg Money Maker Scanner')
    parser.add_argument('--mode', choices=['scan', 'paper', 'live'], default='scan',
                        help='Trading mode (default: scan)')
    parser.add_argument('--market', choices=['us', 'au'], default=None,
                        help='Market to scan (us or au)')
    parser.add_argument('--force', action='store_true',
                        help='Force scan regardless of cadence gating')
    parser.add_argument('--kill-status', action='store_true',
                        help='Show kill-switch status and exit')
    args = parser.parse_args()

    config = load_config()

    if args.market:
        config['scanner']['market'] = args.market
        config['webull']['region_code'] = 18 if args.market == 'au' else 6
        config['webull']['market'] = args.market
        config.setdefault('news', {})['market'] = args.market
    elif args.mode in ('us', 'au'):
        config['scanner']['market'] = args.mode
        config['webull']['region_code'] = 18 if args.mode == 'au' else 6
        config['webull']['market'] = args.mode
        config.setdefault('news', {})['market'] = args.mode

    if args.mode == 'paper':
        config['webull']['paper_mode'] = True
    elif args.mode == 'live':
        config['webull']['paper_mode'] = False

    if args.kill_status:
        from kill_switch import show_kill_status
        show_kill_status(config)
        return 0

    result = run_scan(config, args)

    if result.get('skipped'):
        logger.info("Scanner skipped: %s", result.get('reason'))
        print(f"\n⚠️ Scanner skipped: {result.get('reason')}")
        return 0

    if result.get('error'):
        logger.error("Scanner finished with error: %s", result['error'])
        print(f"\n❌ Scanner failed: {result['error']}")
        return 1

    return 0

if __name__ == "__main__":
    sys.exit(main())