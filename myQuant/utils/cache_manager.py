"""
utils/cache_manager.py

Simple symbol/token cache manager replicating angelalgo windsurf approach
- Simple symbol:token mapping for fast lookup
- Direct fetch from Angel One API
- Compatible with GUI autocomplete
"""

import os
import json
import requests
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping
from myQuant.utils.clock import market_timezone, now
from myQuant.utils.contract_snapshot import (
    CONTRACT_SNAPSHOT_SCHEMA,
    hash_contract_row,
)

# Keep the one laptop master at the Panther project root regardless of the
# PowerShell directory from which the GUI is launched.
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CACHE_PATH = str(_PROJECT_ROOT / "smartapi" / "symbol_cache.json")
DEFAULT_MASTER_PATH = str(
    _PROJECT_ROOT / "smartapi" / "OpenAPIScripMaster.json"
)
DEFAULT_MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"


def _read_master(path: Path) -> list[Mapping[str, Any]]:
    with path.open("r", encoding="utf-8") as master_file:
        payload = json.load(master_file)
    if not isinstance(payload, list):
        raise ValueError("Scrip Master payload must be a list")
    return [row for row in payload if isinstance(row, Mapping)]


def _refresh_master(path: Path, url: str, timeout: float) -> list[Mapping[str, Any]]:
    response = requests.get(url, timeout=timeout)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, list):
        raise ValueError("Scrip Master response must be a list")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as master_file:
        json.dump(payload, master_file)
        master_file.flush()
        os.fsync(master_file.fileno())
    os.replace(temporary, path)
    return [row for row in payload if isinstance(row, Mapping)]


def _master_path_for_symbol_cache(path: str) -> Path:
    cache_path = Path(path)
    return cache_path.with_name("OpenAPIScripMaster.json")


def _normalize_tick_size(raw_value: Any, fallback: float) -> float:
    """Normalize Angel's paise-denominated master value to rupees."""
    try:
        parsed = float(raw_value)
    except (TypeError, ValueError):
        parsed = float(fallback)
    if parsed >= 1.0:
        parsed /= 100.0
    if parsed <= 0.0:
        raise ValueError("Selected contract has an invalid tick size")
    return parsed


def build_contract_snapshot_from_row(
    *,
    row: Mapping[str, Any],
    symbol: str,
    token: str,
    exchange: str,
    instrument_type: str,
    fallback_tick_size: float,
    master_as_of: datetime,
) -> dict[str, Any]:
    """Build one immutable session snapshot from one validated master row."""
    if master_as_of.tzinfo is None:
        raise ValueError("Scrip Master timestamp must be timezone-aware")

    selected_symbol = str(symbol).strip()
    selected_token = str(token).strip()
    selected_exchange = str(exchange).strip()
    row_symbol = str(row.get("symbol", "")).strip()
    row_token = str(row.get("token", "")).strip()
    if not selected_symbol or row_symbol != selected_symbol:
        raise ValueError("Selected symbol does not match the Scrip Master row")
    if not selected_token or row_token != selected_token:
        raise ValueError("Selected token does not match the Scrip Master row")

    broker_exchange = str(
        row.get("exch_seg", row.get("exchange", ""))
    ).strip()
    if not broker_exchange or broker_exchange != selected_exchange:
        raise ValueError(
            "Selected exchange does not match the Scrip Master contract"
        )
    try:
        lot_size = int(float(row.get("lotsize")))
    except (TypeError, ValueError) as exc:
        raise ValueError("Selected contract has an invalid lot size") from exc
    if lot_size <= 0:
        raise ValueError("Selected contract has an invalid lot size")

    tick_size = _normalize_tick_size(
        row.get("tick_size", row.get("ticksize")),
        fallback_tick_size,
    )
    broker_instrument_type = str(
        row.get("instrumenttype", instrument_type)
    ).strip()
    if not broker_instrument_type:
        raise ValueError("Selected contract has no instrument type")

    return {
        "schema_version": CONTRACT_SNAPSHOT_SCHEMA,
        "symbol": selected_symbol,
        "token": selected_token,
        "exchange": broker_exchange,
        "lot_size": lot_size,
        "tick_size": tick_size,
        "instrument_type": broker_instrument_type,
        "expiry": str(row.get("expiry", "")).strip() or None,
        "master_as_of": master_as_of.isoformat(),
        "source_row_sha256": hash_contract_row(row),
    }


def build_contract_snapshot_from_cache(
    *,
    symbol: str,
    token: str,
    exchange: str,
    instrument_type: str,
    fallback_tick_size: float,
    master_path: str = DEFAULT_MASTER_PATH,
) -> dict[str, Any]:
    """Build one immutable session snapshot from the local control-plane master."""
    path = Path(master_path)
    if not path.exists():
        raise FileNotFoundError(
            "Control-plane Scrip Master is missing; refresh it first"
        )
    rows = _read_master(path)
    selected_symbol = str(symbol).strip()
    selected_token = str(token).strip()
    selected_exchange = str(exchange).strip()
    matches = [
        candidate
        for candidate in rows
        if str(candidate.get("symbol", "")).strip() == selected_symbol
        and str(candidate.get("token", "")).strip() == selected_token
    ]
    if not matches:
        raise ValueError(
            "Selected symbol/token is not present in the control-plane Scrip Master; "
            "refresh and reselect it"
        )
    if len(matches) != 1:
        raise ValueError(
            "Selected symbol/token matches multiple Scrip Master rows"
        )
    master_as_of = datetime.fromtimestamp(
        path.stat().st_mtime,
        tz=market_timezone(),
    )
    return build_contract_snapshot_from_row(
        row=matches[0],
        symbol=selected_symbol,
        token=selected_token,
        exchange=selected_exchange,
        instrument_type=instrument_type,
        fallback_tick_size=fallback_tick_size,
        master_as_of=master_as_of,
    )

def load_symbol_cache(path: str = DEFAULT_CACHE_PATH) -> dict:
    """
    Load symbol-token mapping from cache exactly like angelalgo windsurf.
    
    Returns:
        symbol_token_map (dict): { 'NIFTY': '99926000', 'BANKNIFTY': '99926009', ... }
    """
    if not os.path.exists(path):
        # Try to fetch from online if cache doesn't exist
        print(f"Cache file not found at {path}, fetching from API...")
        return fetch_and_cache_symbols(path)
    
    try:
        with open(path, "r", encoding="utf-8") as f:
            cache_data = json.load(f)
        
        # Expect angelalgo windsurf format: {"timestamp": "...", "symbols": {"symbol": "token", ...}}
        if "symbols" in cache_data:
            symbols = cache_data["symbols"]
            # Return the simple symbol:token mapping
            return symbols if isinstance(symbols, dict) else {}
        else:
            # If old format, return empty and force refresh
            print("Old cache format detected, forcing refresh...")
            return fetch_and_cache_symbols(path)
            
    except Exception as e:
        print(f"Error loading cache: {e}")
        return fetch_and_cache_symbols(path)

def fetch_and_cache_symbols(path: str = DEFAULT_CACHE_PATH, url: str = DEFAULT_MASTER_URL) -> dict:
    """
    Fetch symbols from Angel One API and cache them using exact angelalgo windsurf format.
    
    Returns:
        symbol_token_map (dict): { 'NIFTY': '99926000', ... }
    """
    try:
        print("Fetching symbols from Angel One API...")
        master_path = _master_path_for_symbol_cache(path)
        data = _refresh_master(master_path, url, 60.0)
        if not data:
            raise ValueError("Scrip Master response contained no contract rows")
        
        # Create simple symbol:token mapping exactly like angelalgo windsurf
        symbol_token_map = {}
        for entry in data:
            symbol = entry.get("symbol")
            token = entry.get("token")
            if symbol and token:
                symbol_token_map[symbol] = str(token)  # Ensure token is string
        
        # Save to cache in angelalgo windsurf format
        save_cache(symbol_token_map, path)
        
        print(f"Cached {len(symbol_token_map)} symbols to {path}")
        return symbol_token_map
        
    except Exception as e:
        print(f"Error fetching symbols: {e}")
        return {}

def save_cache(symbol_token_map: dict, path: str = DEFAULT_CACHE_PATH):
    """Save symbol-token mapping to cache file in exact angelalgo windsurf format."""
    try:
        # Ensure directory exists
        cache_dir = os.path.dirname(path)
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)
        
        # Use exact format from angelalgo windsurf
        cache_data = {
            "timestamp": now().isoformat(),
            "symbols": symbol_token_map
        }
        
        temporary = f"{path}.tmp"
        with open(temporary, "w", encoding="utf-8") as f:
            json.dump(cache_data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)
            
        print(f"Symbol cache saved to {path}")
        
    except Exception as e:
        print(f"Error saving cache: {e}")
        raise

def refresh_symbol_cache(path: str = DEFAULT_CACHE_PATH) -> int:
    """
    Manually refresh the symbol cache.
    
    Returns:
        count (int): number of symbols cached
    """
    symbol_token_map = fetch_and_cache_symbols(path)
    if not symbol_token_map:
        raise RuntimeError("Scrip Master refresh returned no contracts")
    return len(symbol_token_map)

def get_token_for_symbol(symbol: str, path: str = DEFAULT_CACHE_PATH) -> str:
    """Get token for a specific symbol."""
    try:
        symbols = load_symbol_cache(path)
        return symbols.get(symbol, "")
    except:
        return ""

def get_symbols_list(path: str = DEFAULT_CACHE_PATH) -> list:
    """Get sorted list of all symbols."""
    try:
        symbols = load_symbol_cache(path)
        return sorted(symbols.keys())
    except:
        return []

def cache_last_refresh(path: str = DEFAULT_CACHE_PATH) -> str:
    """Return the timestamp of the last cache refresh."""
    if not os.path.exists(path):
        return "Never"
    try:
        with open(path, "r", encoding="utf-8") as f:
            cache_data = json.load(f)
        return cache_data.get("timestamp", "Unknown")
    except:
        return "Error reading cache"

# Test/CLI usage
if __name__ == "__main__":
    print("Testing cache manager (angelalgo windsurf style)...")
    symbols = load_symbol_cache()
    print(f"Loaded {len(symbols)} symbols")
    
    if symbols:
        # Show first 5 symbols
        for i, (symbol, token) in enumerate(symbols.items()):
            if i >= 5:
                break
            print(f"  {symbol}: {token}")
        
        print(f"Last refresh: {cache_last_refresh()}")
    else:
        print("No symbols loaded. Refreshing the cache...")
        count = refresh_symbol_cache()
        print(f"Refreshed cache with {count} symbols.")

def get_symbol_details(symbol: str, path: str = DEFAULT_CACHE_PATH) -> dict:
    """
    Retrieve a single symbol's details from cache (angelalgo windsurf style).
    Returns simple format: {"token": "99926000", "symbol": "NIFTY"}
    """
    symbols = load_symbol_cache(path)
    token = symbols.get(symbol, "")
    
    if token:
        return {"token": token, "symbol": symbol}
    else:
        return {}

def is_simple_format(path: str = DEFAULT_CACHE_PATH) -> bool:
    """
    Check if the cache uses simple format (symbol -> token) - angelalgo windsurf style.
    """
    try:
        symbols = load_symbol_cache(path)
        if symbols:
            first_value = next(iter(symbols.values()))
            return isinstance(first_value, str)
        return True  # Default to simple format
    except:
        return True

# Example CLI usage for manual refresh
if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "refresh":
        print("Refreshing Angel One SmartAPI symbol cache...")
        count = refresh_symbol_cache()
        print(f"Loaded {count} symbols into cache.")
        print(f"Last refresh: {cache_last_refresh()}")
    else:
        print("Testing cache manager (angelalgo windsurf style)...")
        symbols = load_symbol_cache()
        print(f"Loaded {len(symbols)} symbols")
        
        if symbols:
            # Show first 5 symbols
            for i, (symbol, token) in enumerate(symbols.items()):
                if i >= 5:
                    break
                print(f"  {symbol}: {token}")
            
            print(f"Last refresh: {cache_last_refresh()}")
        else:
            print("No symbols loaded. Refreshing the cache...")
            count = refresh_symbol_cache()
            print(f"✅ Refreshed cache with {count} symbols.")
