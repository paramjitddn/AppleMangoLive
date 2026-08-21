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
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional
from myQuant.utils.clock import market_timezone, now

# Default cache file path - exactly like angelalgo windsurf
DEFAULT_CACHE_PATH = os.path.join("smartapi", "symbol_cache.json")
DEFAULT_MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"


@dataclass(frozen=True)
class ContractMetadata:
    symbol: str
    token: str
    exchange: str
    lot_size: Optional[int]
    fresh: bool
    as_of: datetime
    reason: Optional[str] = None


def _master_cache_is_fresh(path: Path, current_time: datetime, max_age: float) -> bool:
    if not path.exists() or not path.is_file():
        return False
    try:
        modified = datetime.fromtimestamp(
            path.stat().st_mtime,
            tz=market_timezone(),
        )
        age = (current_time - modified).total_seconds()
        return 0.0 <= age <= max_age
    except (OSError, ValueError, TypeError):
        return False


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


def refresh_openapi_scrip_master(master_config: Mapping[str, Any]) -> dict[str, Any]:
    """Refresh the cloud-owned OpenAPI script master atomically.

    This is intentionally separate from ``refresh_symbol_cache``: the GUI's
    autocomplete cache is a compact symbol/token mapping, while the trading
    runtime requires the broker's complete OpenAPI contract list.
    """
    path = Path(str(master_config["cache_path"]))
    url = str(master_config["url"])
    timeout = float(master_config["request_timeout_seconds"])
    rows = _refresh_master(path, url, timeout)
    if not rows:
        raise ValueError("Scrip Master response contained no contract rows")
    refreshed_at = datetime.fromtimestamp(
        path.stat().st_mtime,
        tz=market_timezone(),
    )
    return {
        "path": str(path),
        "contracts": len(rows),
        "refreshed_at": refreshed_at.isoformat(),
    }


def resolve_contract_metadata(config: Mapping[str, Any]) -> ContractMetadata:
    """Refresh and validate the selected stream contract from broker metadata.

    This function is intentionally never called by FILE_PAPER composition.
    A stale/failed master remains observable, but is never entry-authorizing.
    """
    current_time = now()
    master_cfg = config["scrip_master"]
    path = Path(str(master_cfg["cache_path"]))
    max_age = float(master_cfg["max_age_seconds"])
    timeout = float(master_cfg["request_timeout_seconds"])
    url = str(master_cfg["url"])
    fresh = _master_cache_is_fresh(path, current_time, max_age)
    try:
        master_as_of = datetime.fromtimestamp(
            path.stat().st_mtime,
            tz=market_timezone(),
        )
    except OSError:
        master_as_of = current_time
    rows: list[Mapping[str, Any]] = []
    refresh_error: Optional[str] = None
    if not fresh:
        try:
            rows = _refresh_master(path, url, timeout)
            fresh = True
            master_as_of = datetime.fromtimestamp(
                path.stat().st_mtime,
                tz=market_timezone(),
            )
        except Exception as exc:
            refresh_error = f"SCRIP_MASTER_REFRESH_FAILED:{exc}"
    if not rows and path.exists():
        try:
            rows = _read_master(path)
        except Exception as exc:
            refresh_error = refresh_error or f"SCRIP_MASTER_READ_FAILED:{exc}"

    selected_symbol = str(config["instrument"]["symbol"]).strip()
    selected_token = str(config["instrument"].get("token", "")).strip()
    row = next(
        (
            candidate
            for candidate in rows
            if str(candidate.get("symbol", "")).strip() == selected_symbol
        ),
        None,
    )
    if row is None:
        return ContractMetadata(
            selected_symbol,
            selected_token,
            str(config["instrument"]["exchange"]),
            None,
            False,
            master_as_of,
            refresh_error or "SCRIP_MASTER_CONTRACT_NOT_FOUND",
        )

    broker_token = str(row.get("token", "")).strip()
    exchange = str(row.get("exch_seg", row.get("exchange", ""))).strip()
    try:
        lot_size = int(float(row.get("lotsize")))
    except (TypeError, ValueError):
        lot_size = None
    reason = refresh_error
    if not fresh:
        reason = reason or "SCRIP_MASTER_STALE"
    elif not broker_token or lot_size is None or lot_size <= 0:
        reason = reason or "SCRIP_MASTER_CONTRACT_METADATA_INVALID"
    elif selected_token and broker_token != selected_token:
        reason = "SCRIP_MASTER_TOKEN_MISMATCH"
    elif exchange and exchange != str(config["instrument"]["exchange"]).strip():
        reason = "SCRIP_MASTER_EXCHANGE_MISMATCH"
    return ContractMetadata(
        selected_symbol,
        broker_token or selected_token,
        exchange,
        lot_size,
        fresh and reason is None,
        master_as_of,
        reason,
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
        response = requests.get(url, timeout=60)
        response.raise_for_status()
        data = response.json()
        
        # Create simple symbol:token mapping exactly like angelalgo windsurf
        symbol_token_map = {}
        for entry in data:
            symbol = entry.get("symbol")
            token = entry.get("token")
            if symbol and token:
                symbol_token_map[symbol] = str(token)  # Ensure token is string
        
        # Save to cache in angelalgo windsurf format
        save_cache(symbol_token_map, path)
        
        print(f"âœ… Cached {len(symbol_token_map)} symbols to {path}")
        return symbol_token_map
        
    except Exception as e:
        print(f"âŒ Error fetching symbols: {e}")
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
        
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cache_data, f, indent=2)
            
        print(f"âœ… Symbol cache saved to {path}")
        
    except Exception as e:
        print(f"âŒ Error saving cache: {e}")

def refresh_symbol_cache(path: str = DEFAULT_CACHE_PATH) -> int:
    """
    Manually refresh the symbol cache.
    
    Returns:
        count (int): number of symbols cached
    """
    symbol_token_map = fetch_and_cache_symbols(path)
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
        print(f"âœ… Loaded {count} symbols into cache.")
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
