"""
unified_gui.py - Unified Trading Interface for both Backtesting and Live Trading

Provides a comprehensive GUI for:
- Configuring strategy parameters
- Running backtests
- Starting/stopping live trading
- Visualizing results
- Managing configurations

IMPORTANT: CollapsibleFrame Behavior Convention
==============================================
All indicators and risk components follow consistent checkbox behavior:
- CHECKED (✓) = Functionality ENABLED + Parameters VISIBLE (expanded)
- UNCHECKED (✗) = Functionality DISABLED + Parameters HIDDEN (collapsed)

This ensures uniform user experience across all sections where the checkbox
state directly controls both the logical enable/disable state AND the visual
expand/collapse state of parameter sections.
"""
import subprocess
import sys
import os
import time
import json
import threading
import logging
# --- INJECTION 1: CLOUD CONSTANTS ---
import requests
import websocket # pip install websocket-client
import threading

# Cloud Configuration
CLOUD_URL = "http://127.0.0.1:8000"
LIGHT_BROWN = "#D2B48C"  # Safety Color for Live/Cloud Mode
DEFAULT_BG = "#f0f0f0"   # Standard Gray for Local Mode

# --- OLD CLOUD CONFIG (REPLACED) ---
# CLOUD_URL = "http://YOUR_CLOUD_IP:8000"

# SSOT parameter options and human-readable labels
PARAM_OPTIONS = [
    'fast_ema', 'slow_ema', 'macd_fast', 'macd_slow', 
    'base_sl_points', 'trail_activation', 'trail_distance', 
    'price_buffer_points', 'filter_duration_seconds'
]
PARAM_LABELS = {
    'fast_ema': 'Fast EMA Period',
    'slow_ema': 'Slow EMA Period',
    'macd_fast': 'MACD Fast Period',
    'macd_slow': 'MACD Slow Period',
    'base_sl_points': 'Base Stop Loss (points)',
    'trail_activation': 'Trailing Stop Activation',
    'trail_distance': 'Trailing Stop Distance',
    'price_buffer_points': 'Price Filter Buffer',
    'filter_duration_seconds': 'Filter Duration (sec)'
}
from datetime import datetime
import numpy as np
import pytz
import pandas as pd
import numpy as np
from datetime import datetime
from copy import deepcopy
import copy
from functools import partial

import tkinter as tk
from tkinter import ttk, messagebox, simpledialog, filedialog  # <--- Added 'ttk' here

from types import MappingProxyType
from typing import Dict, Any, Mapping, Optional

from myQuant.utils.config_helper import (
    ConfigAccessor,
    RunProfile,
    create_config_from_defaults,
    config_to_json_dict,
    calculate_config_hash,
    validate_and_freeze_config,
    validate_config,
    freeze_config,
)
from myQuant.utils.cache_manager import (
    build_contract_snapshot_from_cache,
    load_symbol_cache,
    refresh_symbol_cache,
)
from myQuant.live.trader import LiveTrader
from myQuant.live.runtime_composition import (
    PRODUCTION_FACTORIES,
    build_runtime_components,
)
from myQuant.live.forward_test_results import ForwardTestResults

from myQuant.config.defaults import (
    DEFAULT_CONFIG, F38_B_POLICY, F38_B_SPECIAL_RESERVE, GUI_PAPER_DUMMY_CAPITAL,
    PROFILE_CONFIG, RUNTIME_DATA_DIR, STANDARD_FILE_POLICY,
)
from myQuant.utils.cloud_artifacts import download_and_acknowledge_manifest
from myQuant.utils.logger import (
    MarketTimeFormatter,
    format_lifecycle_banner,
    setup_from_config,
)
from myQuant.utils.clock import now
from myQuant.utils.time_utils import session_exit_cutoff

# Build, validate and freeze the canonical config (FAIL-FAST if defaults are invalid).
# This ensures setup_from_config receives a proper MappingProxyType.
base_cfg = create_config_from_defaults(RunProfile.FILE_PAPER)
validation = validate_config(base_cfg)
if not validation.get('valid', False):
    errs = validation.get('errors', []) or ["Unknown validation failure"]
    raise RuntimeError("DEFAULT_CONFIG validation failed:\n" + "\n".join(errs))
frozen_cfg = validate_and_freeze_config(base_cfg)
setup_from_config(frozen_cfg)
logger = logging.getLogger(__name__)


import queue

class BatchedGuiLogHandler(logging.Handler):
    """
    Thread-safe log handler that queues records for batched GUI updates.
    Prevents event loop flooding by decoupled emission.
    """
    
    MAX_PENDING_MESSAGES = 2000
    MAX_MESSAGE_CHARACTERS = 4000
    MAX_BATCH_MESSAGES = 100
    MAX_BATCH_CHARACTERS = 32000
    MAX_VISIBLE_LINES = 2000
    MAX_VISIBLE_CHARACTERS = 200000

    def __init__(self, text_widget):
        super().__init__()
        self.text_widget = text_widget
        self.log_queue = queue.Queue(maxsize=self.MAX_PENDING_MESSAGES)
        self._dropped_messages = 0
        
    def emit(self, record):
        """Enqueue formatted log record instead of direct GUI update"""
        try:
            msg = self.format(record)
            if len(msg) > self.MAX_MESSAGE_CHARACTERS:
                msg = msg[:self.MAX_MESSAGE_CHARACTERS] + " ... [GUI preview truncated]"
            try:
                self.log_queue.put_nowait(msg)
            except queue.Full:
                # Keep recent progress without blocking the simulation on the GUI.
                self.log_queue.get_nowait()
                self._dropped_messages += 1
                self.log_queue.put_nowait(msg)
        except Exception:
            self.handleError(record)

    def drain_batch(self):
        """Take a bounded preview batch; never hold a logging lock during Tk calls."""
        batch = []
        characters = 0
        self.acquire()
        try:
            if self._dropped_messages:
                batch.append(
                    f"[GUI preview skipped {self._dropped_messages} older messages; "
                    "file/workbook logging is unchanged.]"
                )
                self._dropped_messages = 0
            for _ in range(self.MAX_BATCH_MESSAGES):
                try:
                    message = self.log_queue.get_nowait()
                except queue.Empty:
                    break
                batch.append(message)
                characters += len(message)
                if characters >= self.MAX_BATCH_CHARACTERS:
                    break
        finally:
            self.release()
        return batch

# Alias for backward compatibility and to fix NameErrors where explicit replacement was missed
GuiLogHandler = BatchedGuiLogHandler


class CollapsibleFrame(ttk.Frame):
    """Collapsible frame that can hide/show content"""
    
    def __init__(self, parent, title, collapsed=False, parent_var=None, **kwargs):
        super().__init__(parent, **kwargs)
        self.collapsed = collapsed
        self.title = title
        self.parent_var = parent_var  # NEW: Reference to parent's enable variable
        self.saved_state = True  # NEW: Track state when parent disables
        
        # Create header frame with toggle button
        self.header_frame = ttk.Frame(self)
        self.header_frame.pack(fill='x', pady=(0,5))
        
        # Toggle button (arrow + title)  
        self.toggle_var = tk.BooleanVar(value=not collapsed)
        self.toggle_btn = ttk.Checkbutton(
            self.header_frame,
            text=f"{'▼' if not collapsed else '▶'} {self.title}",
            variable=self.toggle_var,
            command=self.toggle_content,
            style='CollapsibleHeader.TCheckbutton'
        )
        self.toggle_btn.pack(side='left')
        
        # Enable keyboard activation with Enter/Space
        self.toggle_btn.bind('<Return>', lambda e: self.toggle_content())
        self.toggle_btn.bind('<space>', lambda e: self.toggle_content())
        
        # Content frame
        self.content_frame = ttk.Frame(self)
        if not collapsed:
            self.content_frame.pack(fill='both', expand=True, padx=(20,0))
            # Set initial green color for enabled (expanded) sections
            self.toggle_btn.config(style='Enabled.TCheckbutton')
        else:
            # Set initial standard color for disabled (collapsed) sections
            self.toggle_btn.config(style='Disabled.TCheckbutton')

    def sync_with_parent(self):
        """
        Monitor parent enable/disable and cascade changes.
        Called when parent's enabled state changes.
        """
        if self.parent_var is None:
            return  # No parent to sync with
        
        parent_enabled = self.parent_var.get()
        
        if not parent_enabled:  # Parent disabled
            # Save current state before disabling
            self.saved_state = self.toggle_var.get()
            
            # Auto-disable this child
            self.toggle_var.set(False)
            
            # Collapse the content
            self.content_frame.pack_forget()
            
            # Change visual style to disabled
            self.toggle_btn.config(text=f"▶ {self.title}", style='Disabled.TCheckbutton')
            self._update_child_colors('Disabled.TLabel')
            
        else:  # Parent enabled
            # Restore to saved state
            if self.saved_state:
                # Was enabled before parent disabled - restore enabled state
                self.toggle_var.set(True)
                self.content_frame.pack(fill='both', expand=True, padx=(20,0))
                self.toggle_btn.config(text=f"▼ {self.title}", style='Enabled.TCheckbutton')
                self._update_child_colors('Enabled.TLabel')
            else:
                # Was disabled before parent disabled - keep disabled
                self.toggle_var.set(False)
                self.content_frame.pack_forget()
                self.toggle_btn.config(text=f"▶ {self.title}", style='Disabled.TCheckbutton')
                self._update_child_colors('Disabled.TLabel')

    def toggle_content(self):
        """Toggle visibility of content frame and update colors"""
        # Check parent state first
        if self.parent_var and not self.parent_var.get():
            # Parent disabled - don't toggle, just save state
            self.saved_state = self.toggle_var.get()
            return
        
        if self.toggle_var.get():
            self.content_frame.pack(fill='both', expand=True, padx=(20,0))
            self.toggle_btn.config(text=f"▼ {self.title}", style='Enabled.TCheckbutton')
            # Update all child labels to dark green when enabled
            self._update_child_colors('Enabled.TLabel')
        else:
            self.content_frame.pack_forget()
            self.toggle_btn.config(text=f"▶ {self.title}", style='Disabled.TCheckbutton')
            # Revert child labels to standard color when disabled
            self._update_child_colors('Parameter.TLabel')
    
    def _update_child_colors(self, style_name):
        """Update colors of all child labels in the content frame"""
        try:
            for widget in self.content_frame.winfo_children():
                if isinstance(widget, ttk.Label):
                    widget.configure(style=style_name)
                # Also check nested frames
                elif isinstance(widget, ttk.Frame):
                    for nested_widget in widget.winfo_children():
                        if isinstance(nested_widget, ttk.Label):
                            nested_widget.configure(style=style_name)
        except Exception:
            # Fail silently if color update fails - visual feedback is nice-to-have
            pass
    
    def get_content_frame(self):
        """Return the content frame for adding widgets"""
        return self.content_frame

# Add: canonical log filename from SSOT defaults (NO FALLBACKS)
# FAIL FAST if logging.logfile is missing from DEFAULT_CONFIG
try:
    LOG_FILENAME = DEFAULT_CONFIG['logging']['logfile']
except KeyError as e:
    raise RuntimeError(f"DEFAULT_CONFIG missing required logging.logfile: {e}")

def now_ist():
    """Return current time in India Standard Time using SSOT timezone"""
    return now()

class UnifiedTradingGUI(tk.Tk):
    
    def _initialize_all_variables(self):
        """Create minimal tkinter Variable placeholders from runtime_config (SSOT) — fail fast."""
        self.is_live = False
        self.telemetry_active = False
        self.cloud_paper_active = False
        # runtime_config is created in __init__ before this is called
        try:
            strategy_config = self.runtime_config['strategy']
            risk_config = self.runtime_config['risk']
            capital_config = self.runtime_config['capital']
            instrument_config = self.runtime_config['instrument']
            session_config = self.runtime_config['session']
            logging_config = self.runtime_config['logging']
            regime_detection_config = self.runtime_config.get('regime_detection', {})
            self.instrument_mappings = self.runtime_config.get('instrument_mappings', {})
        except KeyError as e:
            missing = str(e).strip("'")
            logger.error("DEFAULT_CONFIG missing required section/key: %s", missing)
            messagebox.showerror("Configuration Error", f"DEFAULT_CONFIG missing required section/key: {missing}")
            raise

        # Strategy toggles / params (placeholders)
        self.bt_use_ema_crossover = tk.BooleanVar(value=strategy_config['use_ema_crossover'])
        self.bt_use_macd = tk.BooleanVar(value=strategy_config['use_macd'])
        self.bt_use_vwap = tk.BooleanVar(value=strategy_config['use_vwap'])
        self.bt_use_rsi_filter = tk.BooleanVar(value=strategy_config['use_rsi_filter'])
        self.bt_use_htf_trend = tk.BooleanVar(value=strategy_config['use_htf_trend'])
        self.bt_use_bollinger_bands = tk.BooleanVar(value=strategy_config['use_bollinger_bands'])
        self.bt_use_stochastic = tk.BooleanVar(value=strategy_config['use_stochastic'])
        self.bt_use_atr = tk.BooleanVar(value=strategy_config['use_atr'])
        self.bt_use_consecutive_green = tk.BooleanVar(value=strategy_config['use_consecutive_green'])
        
        # Regime detection toggle
        self.bt_regime_detection_enabled = tk.BooleanVar(value=regime_detection_config.get('enabled', False))
        self.bt_vr_period_duration_seconds = tk.StringVar(value=str(regime_detection_config.get('vr_period_duration_seconds', 300)))
        self.bt_vr_use_previous_session = tk.BooleanVar(value=regime_detection_config.get('vr_use_previous_session', True))
        
        # Optional indicators visibility toggle (unchecked by default)
        self.bt_show_optional_indicators = tk.BooleanVar(value=False)

        self.bt_fast_ema = tk.StringVar(value=str(strategy_config['fast_ema']))
        self.bt_slow_ema = tk.StringVar(value=str(strategy_config['slow_ema']))
        self.bt_macd_fast = tk.StringVar(value=str(strategy_config['macd_fast']))
        self.bt_macd_slow = tk.StringVar(value=str(strategy_config['macd_slow']))
        self.bt_macd_signal = tk.StringVar(value=str(strategy_config['macd_signal']))
        self.bt_rsi_length = tk.StringVar(value=str(strategy_config['rsi_length']))
        self.bt_rsi_oversold = tk.StringVar(value=str(strategy_config['rsi_oversold']))
        self.bt_rsi_overbought = tk.StringVar(value=str(strategy_config['rsi_overbought']))
        self.bt_htf_period = tk.StringVar(value=str(strategy_config['htf_period']))
        self.bt_consecutive_green_bars = tk.StringVar(value=str(strategy_config['consecutive_green_bars']))
        
        # Control Base SL parameters
        self.bt_control_base_sl_enabled = tk.BooleanVar(value=strategy_config['Enable_control_base_sl_green_ticks'])
        self.bt_control_base_sl_green_ticks = tk.StringVar(value=str(strategy_config['control_base_sl_green_ticks']))

        # Risk placeholders (required — no fallbacks)
        self.bt_base_sl_points = tk.StringVar(value=str(risk_config['base_sl_points']))
        self.bt_use_trail_stop = tk.BooleanVar(value=risk_config['use_trail_stop'])
        self.bt_trail_activation = tk.StringVar(value=str(risk_config['trail_activation_points']))
        self.bt_trail_distance = tk.StringVar(value=str(risk_config['trail_distance_points']))
        self.bt_risk_per_trade_percent = tk.StringVar(value=str(risk_config['risk_per_trade_percent']))
        
        # Risk component control variables
        self.bt_use_stop_loss = tk.BooleanVar(value=True)  # Stop loss always enabled
        self.bt_use_take_profit = tk.BooleanVar(value=True)  # Take profit always enabled

        tp_points = risk_config['tp_points']
        self.bt_tp_points = [tk.StringVar(value=str(pt)) for pt in tp_points]
        tp_percents = risk_config['tp_percents']
        self.bt_tp_percents = [tk.StringVar(value=str(int(p * 100))) for p in tp_percents]

        # Instrument placeholders (required)
        self.bt_symbol = tk.StringVar(value=str(instrument_config['symbol']))
        self.bt_exchange = tk.StringVar(value=str(instrument_config['exchange']))
        # Get lot_size from instrument_mappings SSOT
        current_symbol = instrument_config['symbol']
        lot_size_from_ssot = self.instrument_mappings.get(current_symbol, {}).get('lot_size', 1)
        self.bt_lot_size = tk.StringVar(value=str(lot_size_from_ssot))

        # Capital placeholders (required)
        self.bt_dummy_capital = tk.StringVar(
            value=str(capital_config["dummy_capital"])
        )

        # Session placeholders (required)
        self.bt_is_intraday = tk.BooleanVar(value=session_config['is_intraday'])
        self.bt_session_start_hour = tk.StringVar(value=str(session_config['start_hour']))
        self.bt_session_start_min = tk.StringVar(value=str(session_config['start_min']))
        self.bt_session_end_hour = tk.StringVar(value=str(session_config['end_hour']))
        self.bt_session_end_min = tk.StringVar(value=str(session_config['end_min']))

        # Data / misc placeholders
        self.bt_data_file = tk.StringVar(value="")

        # Logger UI placeholders
        self.logger_levels = {}
        for logger_name in ["core.indicators", "core.researchStrategy", "utils.simple_loader"]:
            self.logger_levels[logger_name] = tk.StringVar(value="DEFAULT")

        # Noise filter placeholders (strategy section)
        self.bt_noise_filter_enabled = tk.BooleanVar(value=strategy_config['noise_filter_enabled'])
        self.bt_noise_filter_percentage = tk.StringVar(value=str(strategy_config['noise_filter_percentage'] * 100))

        # === ENTRY FILTERS PARENT ENABLE VARIABLE ===
        self.ft_entry_filters_enabled = tk.BooleanVar(value=True)
        
        # === EXIT FILTERS PARENT ENABLE VARIABLE ===
        self.ft_exit_filters_enabled = tk.BooleanVar(value=True)
        
        # === ADVANCED PARAMETERS PARENT ENABLE VARIABLE ===
        self.ft_advanced_params_enabled = tk.BooleanVar(value=False)  # Collapsed by default

        # === FORWARD TEST VARIABLES FROM RUNTIME_CONFIG (SSOT) ===
        
        # Forward Test Strategy toggles (from defaults.py)
        self.ft_use_ema_crossover = tk.BooleanVar(value=strategy_config['use_ema_crossover'])
        self.ft_use_macd = tk.BooleanVar(value=strategy_config['use_macd'])
        self.ft_regime_detection_enabled = tk.BooleanVar(value=regime_detection_config.get('enabled', False))
        self.ft_vr_trending_threshold = tk.StringVar(value=str(regime_detection_config.get('vr_trending_threshold', 1.8)))
        self.ft_vr_choppy_threshold = tk.StringVar(value=str(regime_detection_config.get('vr_choppy_threshold', 1.0)))
        self.ft_dynamic_regime_filter_enabled = tk.BooleanVar(value=risk_config.get('dynamic_regime_filter_enabled', False))
        self.ft_dynamic_regime_choppy_threshold = tk.StringVar(value=str(risk_config.get('dynamic_regime_choppy_threshold', 1.2)))
        self.ft_use_vwap = tk.BooleanVar(value=strategy_config['use_vwap'])
        self.ft_use_rsi_filter = tk.BooleanVar(value=strategy_config['use_rsi_filter'])
        self.ft_use_htf_trend = tk.BooleanVar(value=strategy_config['use_htf_trend'])
        self.ft_use_bollinger_bands = tk.BooleanVar(value=strategy_config['use_bollinger_bands'])
        self.ft_use_stochastic = tk.BooleanVar(value=strategy_config['use_stochastic'])
        self.ft_use_atr = tk.BooleanVar(value=strategy_config['use_atr'])

        # Forward Test Strategy parameters (from defaults.py)
        self.ft_fast_ema = tk.StringVar(value=str(strategy_config['fast_ema']))
        self.ft_slow_ema = tk.StringVar(value=str(strategy_config['slow_ema']))
        self.ft_macd_fast = tk.StringVar(value=str(strategy_config['macd_fast']))
        self.ft_macd_slow = tk.StringVar(value=str(strategy_config['macd_slow']))
        self.ft_macd_signal = tk.StringVar(value=str(strategy_config['macd_signal']))
        self.ft_rsi_length = tk.StringVar(value=str(strategy_config['rsi_length']))
        self.ft_rsi_oversold = tk.StringVar(value=str(strategy_config['rsi_oversold']))
        self.ft_rsi_overbought = tk.StringVar(value=str(strategy_config['rsi_overbought']))
        self.ft_htf_period = tk.StringVar(value=str(strategy_config['htf_period']))
        self.ft_consecutive_green_bars = tk.StringVar(value=str(strategy_config['consecutive_green_bars']))
        
        # Forward Test Control Base SL parameters
        self.ft_control_base_sl_enabled = tk.BooleanVar(value=strategy_config['Enable_control_base_sl_green_ticks'])
        self.ft_control_base_sl_green_ticks = tk.StringVar(value=str(strategy_config['control_base_sl_green_ticks']))

        # === ADVANCED DIRECTION FILTER VARIABLES (Forward Test) ===
        # === FAST HORIZON ADF VARIABLES (Forward Test) ===
        self.ft_adv_direction_filter_enabled = tk.BooleanVar(value=risk_config.get('adv_direction_filter_enabled', True))
        self.ft_adv_direction_filter_roc_period = tk.StringVar(value=str(risk_config.get('adv_direction_filter_roc_period', 20)))
        self.ft_adv_direction_filter_emergency_brake_velocity = tk.StringVar(value=str(risk_config.get('adv_direction_filter_emergency_brake_velocity', -3)))
        self.ft_adv_direction_filter_max_downward_velocity = tk.StringVar(value=str(risk_config.get('adv_direction_filter_max_downward_velocity', -2)))
        self.ft_adv_direction_filter_min_upward_velocity = tk.StringVar(value=str(risk_config.get('adv_direction_filter_min_upward_velocity', 0.0)))

        # === SLOW HORIZON DRIFT GATE VARIABLES (Independent) ===
        self.ft_adv_direction_filter_slow_roc_period = tk.StringVar(value=str(risk_config.get('adv_direction_filter_slow_roc_period', 1500)))
        self.ft_adv_direction_filter_slow_drift_velocity = tk.StringVar(value=str(risk_config.get('adv_direction_filter_slow_drift_velocity', -2.0)))
        self.ft_adv_direction_filter_slow_drift_enabled = tk.BooleanVar(value=risk_config.get('adv_direction_filter_slow_drift_enabled', False))
        self.ft_adv_direction_filter_slow_blocking_enabled = tk.BooleanVar(value=risk_config.get('adv_direction_filter_slow_blocking_enabled', True))


        # === MOMENTUM FILTER VARIABLES (Forward Test - SEPARATE ENTRY/EXIT) ===

        # NEW: Separate on/off controls for entry and exit
        self.ft_momentum_entry_filter_enabled = tk.BooleanVar(
            value=risk_config.get('momentum_entry_filter_enabled', True)
        )
        self.ft_momentum_exit_filter_enabled = tk.BooleanVar(
            value=risk_config.get('momentum_exit_filter_enabled', True)
        )

        # Keep existing parameters (thresholds and logging)
        self.ft_momentum_entry_min_strength = tk.StringVar(
            value=str(risk_config.get('momentum_entry_min_strength', 1.5))
        )
        self.ft_momentum_entry_min_quality = tk.StringVar(
            value=str(risk_config.get('momentum_entry_min_quality', 60.0))
        )
        self.ft_momentum_entry_periods = tk.StringVar(
            value=str(risk_config.get('momentum_entry_periods', 10))
        )
        self.ft_momentum_exit_min_quality = tk.StringVar(
            value=str(risk_config.get('momentum_exit_min_quality', 70.0))
        )
        self.ft_momentum_exit_min_pnl_threshold = tk.StringVar(
            value=str(risk_config.get('momentum_exit_min_pnl_threshold', -8.0))
        )
        self.ft_momentum_exit_check_interval = tk.StringVar(
            value=str(risk_config.get('momentum_exit_check_interval', 3))
        )
        self.ft_momentum_logging_enabled = tk.BooleanVar(

            value=risk_config.get('momentum_logging_enabled', True)
        )
        # === PHASE DETECTION (Gate 5) - ENTRY BOX VERSION ===
        self.ft_momentum_phase_detection_enabled = tk.BooleanVar(
            value=risk_config.get('momentum_phase_detection_enabled', False)
        )
        self.ft_momentum_acceleration_min = tk.StringVar(
            value=str(risk_config.get('momentum_acceleration_min', 0.15))
        )
        self.ft_momentum_acceleration_max = tk.StringVar(
            value=str(risk_config.get('momentum_acceleration_max', 2.5))
        )
        
        # NEW: Tunable Momentum Parameters
        self.ft_momentum_time_window_seconds = tk.StringVar(
            value=str(risk_config.get('momentum_time_window_seconds', 60))
        )
        self.ft_enable_optimized_momentum = tk.BooleanVar(
            value=risk_config.get('enable_optimized_momentum', True)
        )
        self.ft_momentum_exit_confirmation_ticks = tk.StringVar(
            value=str(risk_config.get('momentum_exit_confirmation_ticks', 7))
        )
        self.ft_momentum_log_every_n_ticks = tk.StringVar(
            value=str(risk_config.get('momentum_log_every_n_ticks', 100))
        )
        
        # NEW: Hysteresis Variables
        self.ft_momentum_decay_enabled = tk.BooleanVar(
            value=risk_config.get('momentum_decay_enabled', False)
        )
        self.ft_momentum_block_threshold_ticks = tk.StringVar(
            value=str(risk_config.get('momentum_block_threshold_ticks', 5))
        )
        self.ft_momentum_recovery_ticks_required = tk.StringVar(
            value=str(risk_config.get('momentum_recovery_ticks_required', 2))
        )

        # NEW: Instant Velocity Tuning (SSOT)
        self.ft_momentum_instant_velocity_lookback = tk.StringVar(
            value=str(risk_config.get('momentum_instant_velocity_lookback', 5))
        )

        # NEW: Green Tick Hysteresis Tuning (SSOT)
        self.ft_green_tick_tolerance_multiplier = tk.StringVar(
            value=str(risk_config.get('green_tick_tolerance_multiplier', 2.0))
        )
        self.ft_green_tick_reset_multiplier = tk.StringVar(
            value=str(risk_config.get('green_tick_reset_multiplier', 3.0))
        )

        # Anti-Peak Momentum Logic (APML) Variables
        self.ft_momentum_apml_enabled = tk.BooleanVar(
            value=risk_config.get('momentum_apml_enabled', True)
        )
        self.ft_momentum_apml_percentile_threshold = tk.IntVar(
            value=risk_config.get('momentum_apml_percentile_threshold', 80)
        )
        self.ft_momentum_apml_percentile_window = tk.IntVar(
            value=risk_config.get('momentum_apml_percentile_window', 50)
        )
        self.ft_momentum_apml_jerk_threshold = tk.DoubleVar(
            value=risk_config.get('momentum_apml_jerk_threshold', -0.05)
        )
        self.ft_momentum_apml_momentum_absolute = tk.DoubleVar(
            value=risk_config.get('momentum_apml_momentum_absolute', 0.75)
        )
        self.ft_momentum_apml_block_confidence = tk.DoubleVar(
            value=risk_config.get('momentum_apml_block_confidence', 0.70)
        )
        # Minimal Fix Smoothness Parameters
        self.ft_momentum_apml_absolute_smoothness = tk.DoubleVar(
            value=risk_config.get('momentum_apml_absolute_smoothness', 0.05)
        )
        self.ft_momentum_apml_block_smoothness = tk.DoubleVar(
            value=risk_config.get('momentum_apml_block_smoothness', 0.03)
        )

        # NEW: Context-Aware Exit Variables
        self.ft_momentum_exit_quality_by_pnl = tk.BooleanVar(
            value=risk_config.get('momentum_exit_quality_by_pnl', True)
        )
        self.ft_momentum_exit_quality_losing = tk.StringVar(
            value=str(risk_config.get('momentum_exit_quality_losing', 40.0))
        )
        self.ft_momentum_exit_quality_breakeven = tk.StringVar(
            value=str(risk_config.get('momentum_exit_quality_breakeven', 60.0))
        )
        self.ft_momentum_exit_quality_winning = tk.StringVar(
            value=str(risk_config.get('momentum_exit_quality_winning', 75.0))
        )
        self.ft_momentum_exit_quality_very_winning = tk.StringVar(
            value=str(risk_config.get('momentum_exit_quality_very_winning', 85.0))
        )

        # === DYNAMIC TP / CTS LEGS SELECTOR (Forward Test) ===
        self.ft_tp_levels = tk.StringVar(value=str(len(risk_config.get('tp_points', [5.0, 12.0, 15.0, 17.0]))))
        self.tp_entries = []  # Will be populated dynamically

        # Direction Filter
        self.ft_direction_filter_enabled = tk.BooleanVar(value=risk_config.get('direction_filter_enabled', False))
        self.ft_direction_filter_bucket_minutes = tk.StringVar(
            value=str(risk_config.get('direction_filter_bucket_minutes', 30))
        )
        self.ft_direction_filter_reference_type = tk.StringVar(value=risk_config.get('direction_filter_reference_type', 'hybrid'))

        # Forward Test Risk management (from defaults.py)
        self.ft_base_sl_enabled = tk.BooleanVar(value=risk_config['base_sl_enabled'])
        self.ft_zone_sizing = tk.BooleanVar(value=risk_config["zone_sizing"]["enabled"])
        self.ft_observe_f32 = tk.BooleanVar(value=risk_config["zone_sizing"]["f32_observation"]["enabled"])
        self.ft_use_stop_loss = self.ft_base_sl_enabled
        self.ft_base_sl_points = tk.StringVar(value=str(risk_config['base_sl_points']))
        self.ft_use_take_profit = tk.BooleanVar(value=True)  # Always enabled for live trading
        self.ft_cascading_cts_enabled = tk.BooleanVar(value=risk_config.get('cascading_cts_enabled', False))
        # Forward Test Tab - Support up to 6 TP / CTS legs
        ft_tp_points = risk_config.get('tp_points', [5.0, 12.0, 15.0, 17.0])
        self.ft_tp_points = []
        for i in range(6):  # Support up to 6 levels
            if i < len(ft_tp_points):
                self.ft_tp_points.append(tk.StringVar(value=str(ft_tp_points[i])))
            else:
                self.ft_tp_points.append(tk.StringVar(value="0.0"))
        ft_tp_percents = risk_config.get('tp_percents', [0.50, 0.30, 0.10, 0.10])
        self.ft_tp_percents = []
        for i in range(6):  # Support up to 6 levels
            if i < len(ft_tp_percents):
                self.ft_tp_percents.append(tk.StringVar(value=str(int(ft_tp_percents[i] * 100))))
            else:
                self.ft_tp_percents.append(tk.StringVar(value="0"))
        ft_cts_timers = risk_config.get('cts_timers_seconds', [75, 105, 120, 0, 0, 0])
        self.ft_cts_timers_seconds = []
        for i in range(6):
            if i < len(ft_cts_timers):
                self.ft_cts_timers_seconds.append(tk.StringVar(value=str(int(ft_cts_timers[i]))))
            else:
                self.ft_cts_timers_seconds.append(tk.StringVar(value="0"))
        self.ft_use_trail_stop = tk.BooleanVar(value=risk_config['use_trail_stop'])
        self.ft_trail_activation = tk.StringVar(value=str(risk_config['trail_activation_points']))
        self.ft_trail_distance = tk.StringVar(value=str(risk_config['trail_distance_points']))
        self.ft_risk_per_trade = tk.StringVar(value=str(risk_config['risk_per_trade_percent']))
        
        # Forward Test Price-Above-Exit Filter (from defaults.py)
        self.ft_price_above_exit_filter_enabled = tk.BooleanVar(value=risk_config['price_above_exit_filter_enabled'])
        self.ft_price_buffer_points = tk.StringVar(value=str(risk_config['price_buffer_points']))
        self.ft_filter_duration_seconds = tk.StringVar(value=str(risk_config['filter_duration_seconds']))
        self.ft_price_above_exit_use_price_condition = tk.BooleanVar(
            value=risk_config.get('price_above_exit_use_price_condition', True)
        )
        self.ft_price_above_exit_use_time_condition = tk.BooleanVar(
            value=risk_config.get('price_above_exit_use_time_condition', True)
        )
        self.ft_price_above_exit_release_mode = tk.StringVar(
            value=str(risk_config.get('price_above_exit_release_mode', 'any'))
        )

        # ------------------------------------------------------------------
        # Modular trigger pattern system (GUI state)
        # ------------------------------------------------------------------
        self.ft_trigger_pattern_families = copy.deepcopy(
            risk_config.get(
                'trigger_pattern_families',
                {
                    'failure_family': ['CTS1', 'CTS1-S', 'CTS1-H', 'CTS2', 'CTS2-S', 'CTS2-H', 'BSL', 'TSL'],
                    'cts_plain_family': ['CTS1', 'CTS2'],
                    'ctsl_soft_family': ['CTS1-S', 'CTS2-S'],
                    'ctsl_hard_family': ['CTS1-H', 'CTS2-H'],
                    'adverse_family': ['CTS1-S', 'CTS1-H', 'CTS2-S', 'CTS2-H', 'BSL'],
                    'severe_family': ['CTS1-H', 'CTS2-H', 'BSL'],
                    'tp_family': ['TP1', 'TP2', 'TP3'],
                    'tp2_exhaustion_family': ['TP2', 'BSL', 'CTS1-H', 'CTS2-H']
                }
            )
        )
        self.ft_bsl_trigger_patterns = copy.deepcopy(
            risk_config.get('bsl_trigger_patterns', [])
        )
        self.ft_pae_trigger_patterns = copy.deepcopy(
            risk_config.get('pae_trigger_patterns', [])
        )
        self.ft_reentry_trigger_patterns = copy.deepcopy(
            risk_config.get('reentry_trigger_patterns', [])
        )

        # Adaptive Stop Loss (module-local action on shared history)
        self.ft_adaptive_stop_loss_enabled = tk.BooleanVar(
            value=risk_config.get('adaptive_stop_loss_enabled', False)
        )
        self.ft_adaptive_stop_loss_default_points = tk.StringVar(
            value=str(risk_config.get('adaptive_stop_loss_default_points', risk_config.get('base_sl_points', 12.0)))
        )
        self.ft_adaptive_stop_loss_trigger_patterns = copy.deepcopy(
            risk_config.get('adaptive_stop_loss_trigger_patterns', [])
        )

        # UI bookkeeping for adaptive stop loss trigger rows
        self._adaptive_sl_trigger_pattern_row_vars = []
        self._adaptive_sl_trigger_pattern_rows_container = None

        # UI bookkeeping for dynamic trigger pattern editors
        self._bsl_trigger_pattern_row_vars = []
        self._pae_trigger_pattern_row_vars = []
        self._reentry_trigger_pattern_row_vars = []
        self._bsl_trigger_pattern_rows_container = None
        self._pae_trigger_pattern_rows_container = None
        self._reentry_trigger_pattern_rows_container = None

        # MFP Filter
        self.ft_mfp_enabled = tk.BooleanVar(value=risk_config.get('mfp_enabled', False))
        self.ft_mfp_buffer_points = tk.StringVar(value=str(risk_config.get('mfp_buffer_points', 4.0)))
        self.ft_mfp_filter_duration_seconds = tk.StringVar(value=str(risk_config.get('mfp_filter_duration_seconds', 600)))

        # Forward Test SL Regression (from defaults.py)
        self.ft_sl_regression_enabled = tk.BooleanVar(value=risk_config['sl_regression_enabled'])
        self.ft_max_base_sl = tk.StringVar(value=str(risk_config['max_base_sl']))
        self.ft_min_base_sl = tk.StringVar(value=str(risk_config['min_base_sl']))
        self.ft_sl_regression_step = tk.StringVar(value=str(risk_config['sl_regression_step']))
        self.ft_sl_regression_window_minutes = tk.StringVar(value=str(risk_config['sl_regression_window_minutes']))

        # Forward Test SL Position Sizing (new)
        # Enable/disable reduced position sizing after SL exit
        self.ft_sl_position_sizing_enabled = tk.BooleanVar(value=risk_config.get('sl_position_sizing_enabled', False))
        # Percentage of normal position to KEEP after SL exit (displayed as percent)
        # Note: config key is 'SL_position_size_pct' (percent to KEEP)
        self.ft_SL_position_size_pct = tk.DoubleVar(value=risk_config.get('SL_position_size_pct', 50.0))
        # Duration in seconds for which reduced sizing remains active after an SL exit
        self.ft_sl_position_sizing_duration = tk.IntVar(value=risk_config.get('sl_position_sizing_duration_seconds', 180))


        # BSL precursor-based pre-entry position sizing (config-driven)
        self.ft_bsl_precursor_sizing_enabled = tk.BooleanVar(value=risk_config.get('bsl_precursor_sizing_enabled', False))

        self.ft_bsl_precursor_level1_enabled = tk.BooleanVar(value=risk_config.get('bsl_precursor_level1_enabled', False))
        self.ft_bsl_precursor_level1_trigger_bucket = tk.StringVar(value=str(risk_config.get('bsl_precursor_level1_trigger_bucket', 'MEDIUM')))
        self.ft_bsl_precursor_level1_keep_size_pct = tk.DoubleVar(value=float(risk_config.get('bsl_precursor_level1_keep_size_pct', 50.0)))

        self.ft_bsl_precursor_level2_enabled = tk.BooleanVar(value=risk_config.get('bsl_precursor_level2_enabled', False))
        self.ft_bsl_precursor_level2_trigger_bucket = tk.StringVar(value=str(risk_config.get('bsl_precursor_level2_trigger_bucket', 'HIGH')))
        self.ft_bsl_precursor_level2_keep_size_pct = tk.DoubleVar(value=float(risk_config.get('bsl_precursor_level2_keep_size_pct', 20.0)))

        # Max Lots Cap (NEW)
        self.ft_max_lots_enabled = tk.BooleanVar(value=risk_config.get('max_lots_enabled', False))
        self.ft_max_lots = tk.StringVar(value=str(risk_config.get('max_lots', 20)))

        # Max Lots Cap on Loss (NEW - conditional capping during drawdown)
        self.ft_max_lots_cap_on_loss_enabled = tk.BooleanVar(
            value=risk_config.get("max_lots_cap_on_loss_enabled", False)
        )
        self.ft_max_lots_on_loss = tk.StringVar(
            value=str(risk_config.get("max_lots_on_loss", 2))
        )

        # Session Loss Limit
        self.ft_session_loss_limit_enabled = tk.BooleanVar(
            value=risk_config['session_loss_limit_enabled']
        )
        self.ft_session_loss_limit = tk.StringVar(
            value=str(risk_config['session_loss_limit'])
        )

        # Support & Resistance Filter
        sr_config = risk_config['support_resistance']
        self.ft_support_resistance_enabled = tk.BooleanVar(value=sr_config['enabled'])
        self.ft_sr_lookback_ticks = tk.StringVar(value=str(sr_config['lookback_ticks']))
        self.ft_sr_tolerance_mode = tk.StringVar(value=sr_config['tolerance_mode'])
        self.ft_sr_entry_tolerance = tk.StringVar(value=str(sr_config['entry_tolerance']))
        self.ft_sr_entry_tolerance_percent = tk.StringVar(value=str(sr_config['entry_tolerance_percent']))
        self.ft_sr_logging_enabled = tk.BooleanVar(value=sr_config['logging_enabled'])

        # Trade Time Limit - Auto-close positions after specified duration
        self.fttradetimelimitenabled = tk.BooleanVar(
            value=risk_config['trade_time_limit_enabled']
        )
        self.fttradetimelimitminutes = tk.StringVar(
            value=str(risk_config['trade_time_limit_minutes'])
        )
        self.fttradetimelimitloggingenabled = tk.BooleanVar(
            value=risk_config['trade_time_limit_logging_enabled']
        )

        # Entry EMA Separation GUI variables
        self.ft_entry_ema_separation_enabled = tk.BooleanVar(value=risk_config.get('entry_ema_separation_enabled'))
        self.ft_entry_ema_separation_threshold = tk.StringVar(value=str(risk_config.get('entry_ema_separation_threshold')))
        self.ft_entry_ema_persistence_ticks = tk.StringVar(value=str(risk_config.get('entry_ema_persistence_ticks')))

        # Session placeholders (required)
        self.ft_startup_warmup_minutes = tk.StringVar(
            value=str(session_config.get('startup_warmup_minutes', 3.5))
        )
        self.ft_is_intraday = tk.BooleanVar(value=session_config['is_intraday'])
        self.ft_session_start_hour = tk.StringVar(value=str(session_config['start_hour']))
        self.ft_session_start_min = tk.StringVar(value=str(session_config['start_min']))
        self.ft_session_end_hour = tk.StringVar(value=str(session_config['end_hour']))
        self.ft_session_end_min = tk.StringVar(value=str(session_config['end_min']))
        self.ft_one_hour_paper = tk.BooleanVar(
            value=PROFILE_CONFIG[RunProfile.STREAM_PAPER.value]["paper_one_hour_limit"],
        )
        self.ft_auto_stop_enabled = tk.BooleanVar(value=True)  # Default safety feature
        self.ft_max_trades_per_day = tk.StringVar(value=str(risk_config['max_positions_per_day']))
        self.ft_max_loss_per_day = tk.StringVar(value="500")  # UI-specific default
        
        # Session Trade Blocks (from defaults.py)
        self.ft_trade_block_enabled = tk.BooleanVar(value=session_config.get('trade_block_enabled', False))
        self.ft_trade_blocks = []  # List of dicts with StringVars for each block
        # Initialize from config if blocks exist
        for block in session_config.get('trade_blocks', []):
            self.ft_trade_blocks.append({
                'start_hour': tk.StringVar(value=str(block['start_hour'])),
                'start_min': tk.StringVar(value=str(block['start_min'])),
                'end_hour': tk.StringVar(value=str(block['end_hour'])),
                'end_min': tk.StringVar(value=str(block['end_min']))
            })

        # Forward Test Data Simulation (Optional)
        self.ft_use_file_simulation = tk.BooleanVar(value=False)  # Disabled by default - live trading is primary
        self.ft_data_file_path = tk.StringVar(value="")  # No file selected by default
        self.ft_data_sim_filename = tk.StringVar(value="")  # Custom filename for single-file data simulation results

        # Serial Simulation variables (multiple CSV files)
        self.ft_file_policy = tk.StringVar(value=STANDARD_FILE_POLICY)
        self.ft_f38_reserve = tk.StringVar(value=str(F38_B_SPECIAL_RESERVE))
        self.ft_file_apple_protection = tk.BooleanVar(
            value=PROFILE_CONFIG[RunProfile.FILE_PAPER.value]["file_apple_protection"],
        )
        self.ft_serial_enabled = tk.BooleanVar(value=False)
        self.ft_serial_folder = tk.StringVar(value="")
        self.ft_serial_max_files = tk.StringVar(value="75")
        self.ft_serial_phase_name = tk.StringVar(value="Serial Simulation")
        self.ft_serial_filename = tk.StringVar(value="")
        # Development invariant: Excel serial runs always retain evidence logs.
        self.ft_serial_attach_logs = tk.BooleanVar(value=True)
                # CSV‑only mode (skip Excel, produce only consolidated CSV)
        self.ft_serial_csv_only = tk.BooleanVar(value=False)
        
        # Forward Test Capital management (from defaults.py)
        self.ft_dummy_capital = tk.StringVar(
            value=str(capital_config["dummy_capital"])
        )
        # Get lot_size from instrument_mappings SSOT
        self.ft_lot_size = tk.StringVar(value=str(lot_size_from_ssot))

        # Forward Test source settings from the STREAM_PAPER defaults.
        source_config = create_config_from_defaults(
            RunProfile.STREAM_PAPER
        )["data_source"]
        self.ft_exchange = tk.StringVar(value=str(instrument_config['exchange']))
        self.ft_feed_type = tk.StringVar(
            value=str(source_config["feed_type"])
        )

        # Forward Test UI-only variables (status displays - can be hardcoded)
        self.ft_symbol = tk.StringVar()  # Selected dynamically
        self.ft_token = tk.StringVar()   # Selected dynamically
        self.ft_cache_status = tk.StringVar(value="Cache not loaded")

                # Throttling attributes
        self._last_result_update = 0.0
        self._pending_messages = []
        self._last_status_update = 0.0
        self._last_perf_update = 0.0
        self._perf_trade_counter = 0

        # === LIVE CLOUD TRADING SYMBOL STATE (SEPARATE FROM PAPER) ===
        self.live_symbol = tk.StringVar()
        self.live_token = tk.StringVar()
        self.live_cache_status = tk.StringVar(value="Cloud cache not loaded")
        self.live_symbols_listbox = None  # Will be created per-tab
        self.live_symbol_entry = None

        self.ft_connection_status = tk.StringVar(value="🔴 Disconnected")
        self.ft_trading_status = tk.StringVar(value="⏸️ Stopped")
        self.ft_current_price = tk.StringVar(value="--")
        self.ft_position_status = tk.StringVar(value="📭 No Position")
        self.ft_pnl_status = tk.StringVar(value="0.00")
        self.ft_capital_display = tk.StringVar(
            value=f"{capital_config['dummy_capital']:,.0f}"
        )
        self.ft_capital_label = tk.StringVar(value="Dummy Capital:")
        self.ft_trades_today = tk.StringVar(value=f"0/{risk_config['max_positions_per_day']}")
        self.ft_tick_count = tk.StringVar(value="0")
        self.bt_noise_filter_min_ticks = tk.StringVar(value=str(strategy_config['noise_filter_min_ticks']))
        
        # Instrument selection for Forward Test (dropdown-based)
        self.ft_instrument_type = tk.StringVar(value="NIFTY")  # Default to Nifty
        self.ft_available_instruments = list(self.instrument_mappings.keys())
        self.ft_selected_instrument_info = self.instrument_mappings.get("NIFTY", {})

        # mark placeholders ready
        self._widgets_initialized = True

    def __init__(self, master=None):
        super().__init__(master)
        self.title("Unified Trading System")
        self.geometry("1200x800")
        self.minsize(1000, 700)
        
        # === SINGLE POINT OF CONFIGURATION (FIXED FLOW) ===
        
        # 1. Build runtime config from defaults
        self.runtime_config = create_config_from_defaults(
            RunProfile.FILE_PAPER
        )
        self.runtime_config["capital"]["dummy_capital"] = GUI_PAPER_DUMMY_CAPITAL
        
        # 2. Initialize all GUI variables
        self._initialize_all_variables()
        
        # 3. Merge persisted user preferences
        self._merge_user_preferences_into_runtime_config()
        
        # 4. Initialize GUI variables from runtime_config
        self._initialize_variables_from_runtime_config()
        
        # 5. Logging configuration
        self.active_trader: Optional[LiveTrader] = None
        self.active_thread: Optional[threading.Thread] = None
        self.forward_test_results: Optional[ForwardTestResults] = None
        self._connection_status_queue: queue.SimpleQueue[
            tuple[str, Dict[str, Any]]
        ] = queue.SimpleQueue()
        self._cloud_artifact_transfer_lock = threading.Lock()
        self._cloud_artifact_retry_at = 0.0
        self._cloud_terminal_banner_shown = False
        
        # ⭐ CRITICAL: Create UI styles BEFORE creating any widgets
        self._create_ui_styles()
        
        # --- INJECTION 2: SYSTEM MODE VARIABLE ---
        self.system_mode = tk.StringVar(value="LOCAL") 

        # 6. Create GUI components and tabs
        self._create_gui_framework()
        # self._build_forward_test_tab()  <-- REMOVED: This was causing the double-build bug
        self._build_monitor_tab()
        self._build_log_tab()

        # Rebuild modular trigger editors now that widget containers exist
        try:
            self._restore_modular_trigger_state_from_risk_config(
                self.runtime_config.get('risk', {})
            )
            logger.info("Modular trigger pattern editors rebuilt after GUI creation")
        except Exception:
            logger.exception("Failed to rebuild modular trigger pattern editors after GUI creation")
        
        # 7. Initialize instrument selection
        self._initialize_instrument_selection()
        
        # 8. Register window close handler
        self.protocol("WM_DELETE_WINDOW", self._on_closing)
        
        # 9. Start log polling loop
        self._poll_log_queue()
        
        logger.info("GUI initialized successfully with runtime config")

    def _load_user_preferences(self):
        """Load user preferences from saved file"""
        prefs_file = "user_preferences.json"
        if os.path.exists(prefs_file):
            try:
                with open(prefs_file, 'r') as f:
                    prefs = json.load(f)
                self._apply_preferences_to_gui(prefs)
                logger.info("User preferences applied to GUI (legacy path)")
            except Exception:
                logger.exception("Failed to load user preferences (legacy path)")


    def _apply_preferences_to_gui(self, preferences):
        """Apply saved preferences to GUI controls - Complete implementation"""
        # Strategy parameters
        if 'strategy' in preferences:
            strategy_prefs = preferences['strategy']
            self._set_if_exists(self.bt_use_ema_crossover, 'use_ema_crossover', strategy_prefs)
            self._set_if_exists(self.bt_use_macd, 'use_macd', strategy_prefs)
            self._set_if_exists(self.bt_use_vwap, 'use_vwap', strategy_prefs)
            self._set_if_exists(self.bt_use_rsi_filter, 'use_rsi_filter', strategy_prefs)
            self._set_if_exists(self.bt_use_htf_trend, 'use_htf_trend', strategy_prefs)
            self._set_if_exists(self.bt_fast_ema, 'fast_ema', strategy_prefs)
            self._set_if_exists(self.bt_slow_ema, 'slow_ema', strategy_prefs)
            self._set_if_exists(self.bt_macd_fast, 'macd_fast', strategy_prefs)
            self._set_if_exists(self.bt_macd_slow, 'macd_slow', strategy_prefs)
            self._set_if_exists(self.bt_macd_signal, 'macd_signal', strategy_prefs)
    
        # Risk parameters - Complete implementation
        if 'risk' in preferences:
            risk_prefs = preferences['risk']
            self._set_if_exists(self.bt_base_sl_points, 'base_sl_points', risk_prefs)
            self._set_if_exists(self.bt_use_trail_stop, 'use_trail_stop', risk_prefs)
            self._set_if_exists(self.bt_trail_activation, 'trail_activation_points', risk_prefs)
            self._set_if_exists(self.bt_trail_distance, 'trail_distance_points', risk_prefs)
            # Handle TP points array
            if 'tp_points' in risk_prefs and len(risk_prefs['tp_points']) >= 4:
                for i, tp_var in enumerate(self.bt_tp_points[:4]):
                    tp_var.set(str(risk_prefs['tp_points'][i]))

            # Restore modular trigger families + pattern lists into FT GUI state
            self._restore_modular_trigger_state_from_risk_config(risk_prefs)

        # Capital settings
        if 'capital' in preferences:
            try:
                if "dummy_capital" in preferences["capital"]:
                    self.bt_dummy_capital.set(
                        str(preferences["capital"]["dummy_capital"])
                    )
            except Exception:
                pass


        # Instrument settings
        if 'instrument' in preferences:
            try:
                if 'symbol' in preferences['instrument']:
                    self.bt_symbol.set(preferences['instrument']['symbol'])
            except Exception:
                pass


        # Session settings
        if 'session' in preferences:
            try:
                s = preferences['session']
                if 'start_hour' in s:
                    self.bt_session_start_hour.set(str(s['start_hour']))
                if 'start_min' in s:
                    self.bt_session_start_min.set(str(s['start_min']))
                if 'end_hour' in s:
                    self.bt_session_end_hour.set(str(s['end_hour']))
                if 'end_min' in s:
                    self.bt_session_end_min.set(str(s['end_min']))
            except Exception:
                pass

    def _set_if_exists(self, var, key, prefs_dict):
        """Set tkinter variable if key exists in preferences"""
        if key in prefs_dict:
            try:
                if isinstance(var, tk.StringVar):
                    var.set(str(prefs_dict[key]))
                elif isinstance(var, tk.BooleanVar):
                    var.set(bool(prefs_dict[key]))
                elif isinstance(var, tk.IntVar):
                    var.set(int(prefs_dict[key]))
                elif isinstance(var, tk.DoubleVar):
                    var.set(float(prefs_dict[key]))
            except Exception:
                pass

    def _safe_float(self, value, default=0.0):
        """Safely convert to float with default fallback"""
        try:
            val = str(value).strip()
            return float(val) if val else default
        except (ValueError, TypeError):
            return default

    def _safe_int(self, value, default=0):
        """Safely convert to int with default fallback"""
        try:
            val = str(value).strip()
            return int(val) if val else default
        except (ValueError, TypeError):
            return default

    def save_user_preferences(self):
        """Save user preferences to JSON file"""
        try:
            # Explicitly capture current trigger state before any validation or diff computation.
            trigger_state = {
                'trigger_pattern_families': copy.deepcopy(self.ft_trigger_pattern_families),
                'bsl_trigger_patterns': copy.deepcopy(self.ft_bsl_trigger_patterns),
                'pae_trigger_patterns': copy.deepcopy(self.ft_pae_trigger_patterns),
                'reentry_trigger_patterns': copy.deepcopy(self.ft_reentry_trigger_patterns),
                'adaptive_stop_loss_trigger_patterns': copy.deepcopy(self.ft_adaptive_stop_loss_trigger_patterns)
            }

            prefs = self.build_config_from_gui()
            if prefs is None:
                prefs_file = "user_preferences.json"
                if os.path.exists(prefs_file):
                    with open(prefs_file, 'r') as f:
                        prefs = json.load(f)
                else:
                    prefs = {}

            prefs.setdefault('risk', {})
            prefs['risk'].update(trigger_state)

            diff = self._get_config_diff(prefs, DEFAULT_CONFIG)
            diff.setdefault('risk', {}).update(trigger_state)

            with open("user_preferences.json", "w") as f:
                json.dump(diff, f, indent=2)
            logger.info("✅ User preferences saved (trigger patterns explicitly persisted)")
        except Exception as e:
            logger.exception("❌ Failed to save user preferences")

    def _get_config_diff(self, current, defaults):
        """Extract only values that differ from defaults"""
        diff = {}

        for section, params in current.items():
            if not isinstance(params, dict):
                continue
            for k, v in params.items():
                # STRICT CONFIG ACCESS - fail fast if section/param missing from defaults
                default_v = defaults[section][k] if section in defaults and k in defaults[section] else None
                if v != default_v:
                    diff.setdefault(section, {})[k] = v

        return diff

    def build_config_from_gui(self):
        """Build complete configuration from current GUI state"""
        config = create_config_from_defaults(RunProfile.FILE_PAPER)

        # Update with current GUI values

        # Strategy settings
        config['strategy']['use_ema_crossover'] = self.bt_use_ema_crossover.get()
        config['strategy']['use_macd'] = self.bt_use_macd.get()
        config['strategy']['use_vwap'] = self.bt_use_vwap.get()
        config['strategy']['use_rsi_filter'] = self.bt_use_rsi_filter.get()
        config['strategy']['use_htf_trend'] = self.bt_use_htf_trend.get()
        config['strategy']['use_bollinger_bands'] = self.bt_use_bollinger_bands.get()
        config['strategy']['use_stochastic'] = self.bt_use_stochastic.get()
        config['strategy']['use_atr'] = self.bt_use_atr.get()
        config['strategy']['use_consecutive_green'] = self.bt_use_consecutive_green.get()
        
        # Regime detection settings
        config['regime_detection']['enabled'] = self.bt_regime_detection_enabled.get()
        try:
            config['regime_detection']['vr_period_duration_seconds'] = int(self.bt_vr_period_duration_seconds.get())
        except ValueError:
            raise ValueError("VR Period Duration must be a valid integer")
        config['regime_detection']['vr_use_previous_session'] = self.bt_vr_use_previous_session.get()

        # Convert string inputs to appropriate types
        config['strategy']['fast_ema'] = int(self.bt_fast_ema.get())
        config['strategy']['slow_ema'] = int(self.bt_slow_ema.get())
        config['strategy']['macd_fast'] = int(self.bt_macd_fast.get())
        config['strategy']['macd_slow'] = int(self.bt_macd_slow.get())
        config['strategy']['macd_signal'] = int(self.bt_macd_signal.get())
        # Consecutive Green Bars
        config['strategy']['consecutive_green_bars'] = int(self.bt_consecutive_green_bars.get())
        
        # Control Base SL settings
        config['strategy']['Enable_control_base_sl_green_ticks'] = self.bt_control_base_sl_enabled.get()
        config['strategy']['control_base_sl_green_ticks'] = int(self.bt_control_base_sl_green_ticks.get())

        # Add noise filter settings (no hardcoded defaults)
        config['strategy']['noise_filter_enabled'] = self.bt_noise_filter_enabled.get()
        config['strategy']['noise_filter_percentage'] = float(self.bt_noise_filter_percentage.get()) / 100.0  # Convert from percentage display
        config['strategy']['noise_filter_min_ticks'] = float(self.bt_noise_filter_min_ticks.get())

        # --- ADD THIS LINE ---
        config['strategy']['strategy_version'] = DEFAULT_CONFIG['strategy']['strategy_version']
        # ---------------------

        # Risk settings
        config['risk']['base_sl_points'] = float(self.bt_base_sl_points.get()) if self.bt_use_stop_loss.get() else 0.0
        config['risk']['use_trail_stop'] = self.bt_use_trail_stop.get()
        config['risk']['trail_activation_points'] = float(self.bt_trail_activation.get()) if self.bt_use_trail_stop.get() else 0.0
        config['risk']['trail_distance_points'] = float(self.bt_trail_distance.get()) if self.bt_use_trail_stop.get() else 0.0
        config['risk']['risk_per_trade_percent'] = float(self.bt_risk_per_trade_percent.get())

        config['risk']['direction_filter_enabled'] = self.ft_direction_filter_enabled.get()
        config['risk']['direction_filter_bucket_minutes'] = int(self.ft_direction_filter_bucket_minutes.get())
        config['risk']['direction_filter_reference_type'] = self.ft_direction_filter_reference_type.get()

        # Advanced Direction Filter - Fast Horizon
        config['risk']['adv_direction_filter_enabled'] = self.ft_adv_direction_filter_enabled.get()
        config['risk']['adv_direction_filter_roc_period'] = int(self.ft_adv_direction_filter_roc_period.get())
        config['risk']['adv_direction_filter_emergency_brake_velocity'] = float(self.ft_adv_direction_filter_emergency_brake_velocity.get())
        config['risk']['adv_direction_filter_max_downward_velocity'] = float(self.ft_adv_direction_filter_max_downward_velocity.get())
        config['risk']['adv_direction_filter_min_upward_velocity'] = float(self.ft_adv_direction_filter_min_upward_velocity.get())

        # Advanced Direction Filter - Slow Drift Gate (SDG)
        config['risk']['adv_direction_filter_slow_roc_period'] = float(self.ft_adv_direction_filter_slow_roc_period.get())
        config['risk']['adv_direction_filter_slow_drift_velocity'] = float(self.ft_adv_direction_filter_slow_drift_velocity.get())
        config['risk']['adv_direction_filter_slow_drift_enabled'] = self.ft_adv_direction_filter_slow_drift_enabled.get()
        config['risk']['adv_direction_filter_slow_blocking_enabled'] = self.ft_adv_direction_filter_slow_blocking_enabled.get()

        # NEW: Momentum Hysteresis
        config['risk']['momentum_decay_enabled'] = self.ft_momentum_decay_enabled.get()
        config['risk']['momentum_block_threshold_ticks'] = int(self.ft_momentum_block_threshold_ticks.get())
        config['risk']['momentum_recovery_ticks_required'] = int(self.ft_momentum_recovery_ticks_required.get())

        # Phase Detection Configuration
        config['risk']['momentum_phase_detection_enabled'] = self.ft_momentum_phase_detection_enabled.get()
        config['risk']['momentum_acceleration_min'] = float(self.ft_momentum_acceleration_min.get())
        config['risk']['momentum_acceleration_max'] = float(self.ft_momentum_acceleration_max.get())

        # APML Configuration
        config['risk']['momentum_apml_enabled'] = self.ft_momentum_apml_enabled.get()
        config['risk']['momentum_apml_percentile_threshold'] = int(
            self.ft_momentum_apml_percentile_threshold.get()
        )
        config['risk']['momentum_apml_percentile_window'] = int(
            self.ft_momentum_apml_percentile_window.get()
        )
        config['risk']['momentum_apml_jerk_threshold'] = float(
            self.ft_momentum_apml_jerk_threshold.get()
        )
        config['risk']['momentum_apml_momentum_absolute'] = float(
            self.ft_momentum_apml_momentum_absolute.get()
        )
        config['risk']['momentum_apml_block_confidence'] = float(
            self.ft_momentum_apml_block_confidence.get()
        )
        config['risk']['momentum_apml_absolute_smoothness'] = float(
            self.ft_momentum_apml_absolute_smoothness.get()
        )
        config['risk']['momentum_apml_block_smoothness'] = float(
            self.ft_momentum_apml_block_smoothness.get()
        )

        # NEW: Momentum Context-Aware Exits
        config['risk']['momentum_exit_quality_by_pnl'] = self.ft_momentum_exit_quality_by_pnl.get()
        config['risk']['momentum_exit_quality_losing'] = float(self.ft_momentum_exit_quality_losing.get())
        config['risk']['momentum_exit_quality_breakeven'] = float(self.ft_momentum_exit_quality_breakeven.get())
        config['risk']['momentum_exit_quality_winning'] = float(self.ft_momentum_exit_quality_winning.get())
        config['risk']['momentum_exit_quality_very_winning'] = float(self.ft_momentum_exit_quality_very_winning.get())
        
        # Missing parameters added
        config['risk']['momentum_exit_min_quality'] = float(self.ft_momentum_exit_min_quality.get())
        config['risk']['momentum_exit_min_pnl_threshold'] = float(self.ft_momentum_exit_min_pnl_threshold.get())
        config['risk']['momentum_exit_check_interval'] = int(self.ft_momentum_exit_check_interval.get())

        # Update take profit points and percentages from Forward Test tab (ft_ variables)
        # Only include active TP levels based on ft_tp_levels selector
        try:
            num_tp_levels = int(self.ft_tp_levels.get())
            if num_tp_levels < 1 or num_tp_levels > 6:
                num_tp_levels = 2  # Default to 4 levels if invalid
        except (ValueError, AttributeError):
            num_tp_levels = 2  # Default to 4 levels if error
        
        # Extract only the active TP / CTS legs (user-configured in visible UI)
        tp_points = [float(self.ft_tp_points[i].get()) for i in range(num_tp_levels)]
        tp_percents = [float(self.ft_tp_percents[i].get())/100.0 for i in range(num_tp_levels)]  # Convert from percentage display
        cts_timers_seconds = [int(float(self.ft_cts_timers_seconds[i].get())) for i in range(num_tp_levels)]
        config['risk']['tp_points'] = tp_points
        config['risk']['tp_percents'] = tp_percents
        config['risk']['cascading_cts_enabled'] = self.ft_cascading_cts_enabled.get()
        config['risk']['cts_timers_seconds'] = cts_timers_seconds

        # Capital settings
        config["capital"]["dummy_capital"] = float(
            self.bt_dummy_capital.get()
        )

        # Instrument settings (lot_size comes from instrument_mappings SSOT)
        config['instrument']['symbol'] = self.bt_symbol.get()
        config['instrument']['exchange'] = self.bt_exchange.get()
        
        # Get all instrument parameters from instrument_mappings SSOT - STRICT ACCESS (fail-fast if missing)
        current_symbol = config['instrument']['symbol']
        if current_symbol not in self.instrument_mappings:
            raise KeyError(f"Symbol '{current_symbol}' not found in instrument_mappings SSOT")
        
        instrument_info = self.instrument_mappings[current_symbol]
        
        # Required instrument parameters - fail-fast if any are missing
        required_params = ['lot_size', 'tick_size', 'exchange', 'type']
        for param in required_params:
            if param not in instrument_info:
                raise KeyError(f"{param} not found for symbol '{current_symbol}' in instrument_mappings SSOT")
        
        config['instrument']['lot_size'] = instrument_info['lot_size']
        config['instrument']['tick_size'] = instrument_info['tick_size']
        config['instrument']['instrument_type'] = instrument_info['type']
        # Note: exchange is already set from GUI, but verify it matches SSOT
        if config['instrument']['exchange'] != instrument_info['exchange']:
            logger.warning(f"Exchange mismatch: GUI={config['instrument']['exchange']}, SSOT={instrument_info['exchange']}")
            config['instrument']['exchange'] = instrument_info['exchange']  # SSOT wins

        # Session settings
        config['session']['is_intraday'] = self.bt_is_intraday.get()
        config['session']['start_hour'] = int(self.bt_session_start_hour.get())
        config['session']['start_min'] = int(self.bt_session_start_min.get())
        config['session']['end_hour'] = int(self.bt_session_end_hour.get())
        config['session']['end_min'] = int(self.bt_session_end_min.get())
        
        # Trade blocks configuration
        config['session']['trade_block_enabled'] = self.ft_trade_block_enabled.get()
        config['session']['trade_blocks'] = []
        for block in self.ft_trade_blocks:
            config['session']['trade_blocks'].append({
                'start_hour': int(block['start_hour'].get()),
                'start_min': int(block['start_min'].get()),
                'end_hour': int(block['end_hour'].get()),
                'end_min': int(block['end_min'].get())
            })

        # FIX: Ensure backtest section exists before setting data_path
        if 'backtest' not in config:
            config['backtest'] = {}
        
        # Set the data file path for the backtest runner
        config['backtest']['data_path'] = self.bt_data_file.get()

        # --- Ensure logging config is propagated to backtest config ---
        # Include logging defaults from DEFAULT_CONFIG
        config['logging'] = DEFAULT_CONFIG['logging'].copy()
 
        # Add logger level overrides from GUI
        log_level_overrides = {}
        if hasattr(self, 'logger_levels'):
            for logger_name, level_var in self.logger_levels.items():
                level = level_var.get()
                if level != "DEFAULT":  # Only add non-default values
                    log_level_overrides[logger_name] = level
 
        config['logging']['log_level_overrides'] = log_level_overrides
        # Tick logging disabled - using default value only
        config['logging']['tick_log_interval'] = DEFAULT_CONFIG['logging']['tick_log_interval']
 
        # FINAL: authoritative validation + freeze (GUI SSOT)
        try:
            validation = validate_config(config)
        except Exception as e:
            logger.exception("validate_config raised unexpected exception: %s", e)
            messagebox.showerror("Validation Error", f"Unexpected error during validation: {e}")
            return None

        if not validation.get('valid', False):
            errs = validation.get('errors', []) or ["Unknown validation failure"]
            messagebox.showerror("Configuration Validation Failed",
                                 "Please fix configuration issues:\n\n" + "\n".join(errs))
            return None

        try:
            frozen = validate_and_freeze_config(config)
        except Exception as e:
            logger.exception("freeze_config failed: %s", e)
            messagebox.showerror("Configuration Error", "Failed to freeze configuration. Aborting run.")
            return None

        # Ensure we actually received a MappingProxyType
        if not isinstance(frozen, MappingProxyType):
            logger.error("freeze_config did not return MappingProxyType; aborting run")
            messagebox.showerror("Configuration Error", "Configuration could not be frozen. Aborting run.")
            return None

        return frozen

    # --- Forward Test Tab ---
    def _build_forward_test_tab(self):
        frame = self.ft_tab
        
        # Build single forward test tab directly (no sub-notebook needed)
        self._build_ft_single_test_tab()

    def _build_ft_single_test_tab(self):
        """Build the single forward test tab (existing functionality)"""
        frame = self.ft_tab
        
        # Add scrollable frame for the main content
        canvas = tk.Canvas(frame, highlightthickness=0)
        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=canvas.yview)
        scrollable_frame = ttk.Frame(canvas)
        
        def _update_scroll_region(event=None):
            """Update scroll region with proper sizing to ensure all content is scrollable"""
            canvas.update_idletasks()
            canvas.configure(scrollregion=canvas.bbox("all"))
        
        scrollable_frame.bind("<Configure>", _update_scroll_region)
        
        canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        
        # Pack canvas and scrollbar
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        
        # Configure two-column layout in scrollable frame
        scrollable_frame.columnconfigure(0, weight=2)  # Left column (Narrower)
        scrollable_frame.columnconfigure(1, weight=3)  # Right column (Wider)
        
        # Create main container frames for two columns
        left_column = ttk.Frame(scrollable_frame)
        left_column.grid(row=0, column=0, sticky="nsew", padx=(5,2.5), pady=5)
        
        right_column = ttk.Frame(scrollable_frame)
        right_column.grid(row=0, column=1, sticky="nsew", padx=(2.5,5), pady=5)
        
        # Build left and right column content
        self._build_ft_left_column(left_column)
        self._build_ft_right_column(right_column)
        
        # Ensure scroll region is properly updated after all content is added
        canvas.update_idletasks()
        canvas.configure(scrollregion=canvas.bbox("all"))
        
        # Minimal Windows-only mousewheel handler (kept small per request)
        def _on_mousewheel(event):
            """Scroll canvas on Windows using event.delta."""
            try:
                canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
            except Exception:
                pass

        # Bind only to canvas (Windows) — minimal change requested
        canvas.bind('<MouseWheel>', _on_mousewheel)

    def _build_ft_left_column(self, parent):
        """Build the left column of forward test tab - critical controls and symbol management"""
        row = 0

        # === SYMBOL MANAGEMENT SECTION ===
        ttk.Label(parent, text="🔗 Symbol Management", style='SectionHeader.TLabel').grid(row=row, column=0, columnspan=2, sticky="w", pady=(12, 8))
        row += 1

        # Authentication Status
        ttk.Label(parent, text="SmartAPI: Auto (saved session) | Paper mode if no session", style='Info.TLabel').grid(row=row, column=0, columnspan=2, sticky="w", padx=8, pady=5)
        row += 1

        # Cache and Exchange in one row
        cache_frame = ttk.Frame(parent)
        cache_frame.grid(row=row, column=0, columnspan=2, sticky="ew", padx=8, pady=5)
        cache_frame.columnconfigure(1, weight=1)
        
        ttk.Button(cache_frame, text="Refresh Cache", command=self._ft_refresh_cache).grid(row=0, column=0, sticky="w")
        ttk.Label(cache_frame, textvariable=self.ft_cache_status, style='Note.TLabel').grid(row=0, column=1, sticky="w", padx=10)
        row += 1

        # Instrument Type Selection (new primary selector)
        instrument_frame = ttk.LabelFrame(parent, text="Instrument Selection")
        instrument_frame.grid(row=row, column=0, columnspan=2, sticky="ew", padx=5, pady=5)
        instrument_frame.columnconfigure(1, weight=1)

        ttk.Label(instrument_frame, text="Instrument:").grid(row=0, column=0, sticky="e", padx=8, pady=5)
        # Organize instruments by type for better UI
        organized_instruments = {
            "Index Options": ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"],
            "Stock Options": ["RELIANCE", "HDFCBANK", "ICICIBANK", "INFY", "TCS", "SBIN", "LT", "WIPRO", "MARUTI", "BHARTIARTL"],
            "Index Futures": ["NIFTYFUT", "BANKNIFTYFUT"],
            "Stock Futures": ["RELIANCEFUT"],
            "Cash Market": ["NIFTY_CASH", "BANKNIFTY_CASH", "RELIANCE_CASH", "HDFCBANK_CASH"]
        }
        
        # Flatten for dropdown but keep order
        instrument_values = []
        for category, instruments in organized_instruments.items():
            instrument_values.extend(instruments)
        
        instrument_combo = ttk.Combobox(instrument_frame, textvariable=self.ft_instrument_type, 
                                       values=instrument_values, width=20, state='readonly')
        instrument_combo.grid(row=0, column=1, sticky="w", padx=8, pady=5)
        instrument_combo.bind("<<ComboboxSelected>>", self._ft_on_instrument_change)

        # Display instrument info (lot size, exchange, type)
        info_frame = ttk.Frame(instrument_frame)
        info_frame.grid(row=1, column=0, columnspan=3, sticky="ew", padx=8, pady=5)
        
        ttk.Label(info_frame, text="Lot Size:").grid(row=0, column=0, sticky="e", padx=5)
        ttk.Entry(info_frame, textvariable=self.ft_lot_size, width=8, state="readonly").grid(row=0, column=1, padx=4)
        
        ttk.Label(info_frame, text="Exchange:").grid(row=0, column=2, sticky="e", padx=(15,5))
        exchanges = ["NSE_FO", "NSE_CM", "BSE_CM", "BSE_FO"]
        ttk.Combobox(info_frame, textvariable=self.ft_exchange, values=exchanges, width=10, state='readonly').grid(row=0, column=3, padx=4)
        
        ttk.Label(info_frame, text="Feed:").grid(row=0, column=4, sticky="e", padx=(15,5))
        feed_types = ["LTP", "Quote", "SnapQuote"]
        ttk.Combobox(info_frame, textvariable=self.ft_feed_type, values=feed_types, width=10, state='readonly').grid(row=0, column=5, padx=4)
        row += 1

        # Symbol selection (compact version - for specific symbol within instrument type)
        symbol_frame = ttk.LabelFrame(parent, text="Specific Symbol Selection")
        symbol_frame.grid(row=row, column=0, columnspan=2, sticky="ew", padx=5, pady=5)
        symbol_frame.columnconfigure(1, weight=1)

        ttk.Label(symbol_frame, text="Symbol:").grid(row=0, column=0, sticky="e", padx=8, pady=5)
        self.ft_symbol_entry = ttk.Entry(symbol_frame, textvariable=self.ft_symbol, width=25)
        self.ft_symbol_entry.grid(row=0, column=1, sticky="ew", padx=8, pady=5)
        ttk.Button(symbol_frame, text="Load", command=self._ft_load_symbols).grid(row=0, column=2, padx=8, pady=5)

        # Compact symbols listbox
        self.ft_symbols_listbox = tk.Listbox(symbol_frame, width=40, height=4)
        self.ft_symbols_listbox.grid(row=1, column=0, columnspan=3, sticky="ew", padx=8, pady=5)
        self.ft_symbols_listbox.bind("<<ListboxSelect>>", self._ft_update_symbol_details)

        # Token field (compact, read-only)
        ttk.Label(symbol_frame, text="Token:").grid(row=2, column=0, sticky="e", padx=8, pady=5)
        ttk.Entry(symbol_frame, textvariable=self.ft_token, width=15, state="readonly").grid(row=2, column=1, sticky="w", padx=8, pady=5)
        row += 1

        # Add separator between Symbol Management and Trading Controls
        self._add_grid_separator(parent, row)
        row += 1

        # === CONTROL BUTTONS SECTION (CRITICAL) ===
        ttk.Label(parent, text="🚀 Trading Controls", style='SectionHeader.TLabel').grid(row=row, column=0, columnspan=2, sticky="w", pady=(20, 10))
        row += 1
        forwardtestframe = parent


        button_frame = ttk.Frame(parent)
        button_frame.grid(row=row, column=0, columnspan=2, sticky="ew", pady=12)
        button_frame.columnconfigure((0,1,2,3), weight=1)
        
        ttk.Button(button_frame, text="🚀 Run Forward Test", command=self.ftrunforwardtest, style='RunBacktest.TButton').grid(row=0, column=0, padx=5, sticky="ew")
        ttk.Button(button_frame, text="⏹️ Stop Forward Test", command=self._ft_stop_forward_test).grid(row=0, column=1, padx=5, sticky="ew")

        def get_button_text():
            """Dynamically show button text based on mode."""
            if self.ft_serial_enabled.get():
                return "🎬 Run Serial Simulation"
            return "▶ Run Forward Test"

        self.ft_run_button_text = tk.StringVar(value=get_button_text())

        run_button = ttk.Button(button_frame, textvariable=self.ft_run_button_text, command=self.start_selected_execution)
        run_button.grid(row=0, column=2, padx=5, sticky="ew")

        # Update button text when serial mode changes
        def on_serial_toggle(*args):
            self.ft_run_button_text.set(get_button_text())

        self.ft_serial_enabled.trace("w", on_serial_toggle)

        ttk.Button(button_frame, text="📄 Export Results", command=self._ft_export_results).grid(row=0, column=3, padx=5, sticky="ew")
        ttk.Button(
            button_frame,
            text="Force Broker Reconciliation",
            command=self._ft_force_broker_reconciliation,
        ).grid(
            row=1,
            column=0,
            columnspan=4,
            padx=5,
            pady=(8, 0),
            sticky="ew",
        )
        row += 1

        # Add separator between Trading Controls and Live Status
        self._add_grid_separator(parent, row)
        row += 1

        # === LIVE STATUS SECTION (CRITICAL) ===
        ttk.Label(parent, text="📊 Live Trading Status", style='SectionHeader.TLabel').grid(row=row, column=0, columnspan=2, sticky="w", pady=(20, 10))
        row += 1

        # Compact status display
        status_frame = ttk.LabelFrame(parent, text="Current Status")
        status_frame.grid(row=row, column=0, columnspan=2, sticky="ew", padx=5, pady=5)
        status_frame.columnconfigure(1, weight=1)

        # Connection & Trading Status
        ttk.Label(status_frame, text="Connection:").grid(row=0, column=0, sticky="w", padx=8, pady=5)
        ttk.Label(status_frame, textvariable=self.ft_connection_status).grid(row=0, column=1, sticky="w", padx=8, pady=5)

        ttk.Label(status_frame, text="Trading:").grid(row=1, column=0, sticky="w", padx=8, pady=5)
        ttk.Label(status_frame, textvariable=self.ft_trading_status).grid(row=1, column=1, sticky="w", padx=8, pady=5)

        # Current Price & Position
        ttk.Label(status_frame, text="Price:").grid(row=2, column=0, sticky="w", padx=8, pady=5)
        ttk.Label(status_frame, textvariable=self.ft_current_price).grid(row=2, column=1, sticky="w", padx=8, pady=5)

        ttk.Label(status_frame, text="Position:").grid(row=3, column=0, sticky="w", padx=8, pady=5)
        ttk.Label(status_frame, textvariable=self.ft_position_status).grid(row=3, column=1, sticky="w", padx=8, pady=5)

        # P&L & Capital 
        ttk.Label(status_frame, text="P&L:").grid(row=4, column=0, sticky="w", padx=8, pady=5)
        self.ft_pnl_label = ttk.Label(status_frame, textvariable=self.ft_pnl_status)
        self.ft_pnl_label.grid(row=4, column=1, sticky="w", padx=8, pady=5)

        ttk.Label(status_frame, text="Capital:").grid(row=5, column=0, sticky="w", padx=8, pady=5)
        ttk.Label(status_frame, textvariable=self.ft_capital_display).grid(row=5, column=1, sticky="w", padx=8, pady=5)

        # Trades & Ticks
        ttk.Label(status_frame, text="Trades Today:").grid(row=6, column=0, sticky="w", padx=8, pady=5)
        ttk.Label(status_frame, textvariable=self.ft_trades_today).grid(row=6, column=1, sticky="w", padx=8, pady=5)

        ttk.Label(status_frame, text="Ticks:").grid(row=7, column=0, sticky="w", padx=8, pady=5)
        ttk.Label(status_frame, textvariable=self.ft_tick_count).grid(row=7, column=1, sticky="w", padx=8, pady=5)

    def build_position_recovery_subsection(self, parent):
        """Build Position Recovery After SL subsection for Entry Filters"""
        section = CollapsibleFrame(
            parent,
            "Position Recovery After SL",
            collapsed=not self.ft_sl_position_sizing_enabled.get()
        )
        section.grid(row=0, column=0, columnspan=2, sticky='ew', padx=5, pady=5)
        
        # Connect toggle to enable variable
        # Connect toggle to enable variable using TRACE for reliability
        def sync_position_recovery(*args):
            self.ft_sl_position_sizing_enabled.set(section.toggle_var.get())
        
        section.toggle_var.trace_add('write', sync_position_recovery)
        
        frame = section.get_content_frame()
        frame.columnconfigure(1, weight=1)
        
        row = 0
        # Keep [%] of normal position size
        ttk.Label(
            frame, 
            text="Keep [%] of normal position size", 
            style='Parameter.TLabel'
        ).grid(row=row, column=0, sticky='e', padx=8, pady=4)
        
        ttk.Entry(
            frame, 
            textvariable=self.ft_SL_position_size_pct, 
            width=6
        ).grid(row=row, column=1, sticky='w', padx=4, pady=4)
        
        ttk.Label(
            frame, 
            text="%", 
            foreground='grey'
        ).grid(row=row, column=2, sticky='w', padx=2, pady=4)
        
        row += 1
        
        # Duration
        ttk.Label(
            frame, 
            text="For [duration] seconds after SL exit", 
            style='Parameter.TLabel'
        ).grid(row=row, column=0, sticky='e', padx=8, pady=4)
        
        ttk.Entry(
            frame, 
            textvariable=self.ft_sl_position_sizing_duration, 
            width=6
        ).grid(row=row, column=1, sticky='w', padx=4, pady=4)
        
        ttk.Label(
            frame, 
            text="sec", 
            foreground='grey'
        ).grid(row=row, column=2, sticky='w', padx=2, pady=4)
        
        return section

    def build_bsl_precursor_sizing_subsection(self, parent):
       """Build BSL precursor-based pre-entry position sizing subsection."""
       section = CollapsibleFrame(
           parent,
           "BSL Precursor Sizing",
           collapsed=not self.ft_bsl_precursor_sizing_enabled.get()
       )
       section.grid(row=0, column=0, columnspan=2, sticky='ew', padx=5, pady=5)

       def sync_bsl_precursor_sizing(*args):
           self.ft_bsl_precursor_sizing_enabled.set(section.toggle_var.get())

       section.toggle_var.trace_add('write', sync_bsl_precursor_sizing)

       frame = section.get_content_frame()
       frame.columnconfigure(1, weight=1)
       frame.columnconfigure(3, weight=1)

       # Level 1 (Split across 2 rows for width constraints)
       ttk.Checkbutton(frame, text="Enable Level 1", variable=self.ft_bsl_precursor_level1_enabled).grid(row=0, column=0, columnspan=4, sticky='w', padx=8, pady=(4, 0))
       ttk.Label(frame, text="Trigger Bucket", style='Parameter.TLabel').grid(row=1, column=0, sticky='e', padx=4, pady=4)
       ttk.Combobox(frame, textvariable=self.ft_bsl_precursor_level1_trigger_bucket, values=["MEDIUM", "HIGH"], width=10, state='readonly').grid(row=1, column=1, sticky='w', padx=4, pady=4)
       ttk.Label(frame, text="Keep %", style='Parameter.TLabel').grid(row=1, column=2, sticky='e', padx=4, pady=4)
       ttk.Entry(frame, textvariable=self.ft_bsl_precursor_level1_keep_size_pct, width=8).grid(row=1, column=3, sticky='w', padx=4, pady=4)

       # Level 2 (Split across 2 rows for width constraints)
       ttk.Checkbutton(frame, text="Enable Level 2", variable=self.ft_bsl_precursor_level2_enabled).grid(row=2, column=0, columnspan=4, sticky='w', padx=8, pady=(8, 0))
       ttk.Label(frame, text="Trigger Bucket", style='Parameter.TLabel').grid(row=3, column=0, sticky='e', padx=4, pady=4)
       ttk.Combobox(frame, textvariable=self.ft_bsl_precursor_level2_trigger_bucket, values=["MEDIUM", "HIGH"], width=10, state='readonly').grid(row=3, column=1, sticky='w', padx=4, pady=4)
       ttk.Label(frame, text="Keep %", style='Parameter.TLabel').grid(row=3, column=2, sticky='e', padx=4, pady=4)
       ttk.Entry(frame, textvariable=self.ft_bsl_precursor_level2_keep_size_pct, width=8).grid(row=3, column=3, sticky='w', padx=4, pady=4)

       ttk.Label(
           frame,
           text="Normal position sizing remains unchanged. If BSL precursor risk reaches the configured bucket, size is reduced to the configured keep percentage.",
           foreground='grey',
           font=('TkDefaultFont', 8, 'italic'),
           wraplength=430,
           justify='left'
       ).grid(row=4, column=0, columnspan=4, sticky='ew', padx=8, pady=(8, 0))

       bsl_row = 5
       ttk.Label(
           frame,
           text="BSL Trigger Patterns",
           style='SectionHeader.TLabel'
       ).grid(row=bsl_row, column=0, columnspan=4, sticky='w', padx=5, pady=(12, 6))
       bsl_row += 1

       bsl_patterns_toolbar = ttk.Frame(frame)
       bsl_patterns_toolbar.grid(row=bsl_row, column=0, columnspan=4, sticky='ew', padx=5, pady=(0, 4))
       ttk.Button(
           bsl_patterns_toolbar,
           text="Add BSL Pattern",
           command=lambda: self._add_trigger_pattern_row("bsl")
       ).pack(side='left')
       ttk.Button(
           bsl_patterns_toolbar,
           text="Edit Families",
           command=self._open_trigger_pattern_family_editor
       ).pack(side='left', padx=(8, 0))
       bsl_row += 1

       self._bsl_trigger_pattern_rows_container = ttk.Frame(frame)
       self._bsl_trigger_pattern_rows_container.grid(
           row=bsl_row, column=0, columnspan=4, sticky='ew', padx=5, pady=(0, 8)
       )
       self._rebuild_bsl_trigger_pattern_rows()
       bsl_row += 1

       return section

    def build_max_lots_cap_subsection(self, parent):
        """
        Build Max Lots Cap subsection with TWO-TIER capping:
        - Tier 1: Standard max_lots_cap (always active if enabled)
        - Tier 2: max_lots_cap_on_loss (only active when daily_pnl < 0)
        """
        section = CollapsibleFrame(
            parent, 
            "Max Lots Cap (Position Size Limit)", 
            collapsed=not self.ft_max_lots_enabled.get()
        )
        
        # Sync toggle with enable variable
        def sync_max_lots(*args):
            self.ft_max_lots_enabled.set(section.toggle_var.get())
        section.toggle_var.trace_add("write", sync_max_lots)
        
        frame = section.get_content_frame()
        frame.columnconfigure(1, weight=1)
        
        row = 0
        
        # ==========================================
        # TIER 1: Standard Max Lots Cap
        # ==========================================
        ttk.Label(
            frame, 
            text="TIER 1: Standard Cap (Always Active)", 
            style="Subsection.TLabel",
            font=("TkDefaultFont", 9, "bold")
        ).grid(row=row, column=0, columnspan=3, sticky="w", padx=8, pady=(4, 2))
        row += 1
        
        ttk.Label(
            frame, 
            text="Max Lots", 
            style="Parameter.TLabel"
        ).grid(row=row, column=0, sticky="e", padx=8, pady=4)
        
        ttk.Entry(
            frame, 
            textvariable=self.ft_max_lots, 
            width=8
        ).grid(row=row, column=1, sticky="w", padx=4, pady=4)
        
        ttk.Label(
            frame, 
            text="lots", 
            foreground="grey"
        ).grid(row=row, column=2, sticky="w", padx=2, pady=4)
        row += 1
        
        # Help text for Tier 1
        ttk.Label(
            frame,
            text="Caps position size to this maximum (always applied if enabled)",
            foreground="grey",
            font=("TkDefaultFont", 8, "italic")
        ).grid(row=row, column=0, columnspan=3, sticky="w", padx=8, pady=(0, 8))
        row += 1
        
        # ==========================================
        # TIER 2: Max Lots Cap on Loss
        # ==========================================
        ttk.Label(
            frame, 
            text="TIER 2: Loss Cap (Active When Daily P&L < 0)", 
            style="Subsection.TLabel",
            font=("TkDefaultFont", 9, "bold")
        ).grid(row=row, column=0, columnspan=3, sticky="w", padx=8, pady=(8, 2))
        row += 1
        
        # Enable checkbox for loss cap
        ttk.Checkbutton(
            frame,
            text="Enable Loss Cap",
            variable=self.ft_max_lots_cap_on_loss_enabled
        ).grid(row=row, column=0, columnspan=2, sticky="w", padx=8, pady=4)
        row += 1
        
        ttk.Label(
            frame, 
            text="Max Lots on Loss", 
            style="Parameter.TLabel"
        ).grid(row=row, column=0, sticky="e", padx=8, pady=4)
        
        ttk.Entry(
            frame, 
            textvariable=self.ft_max_lots_on_loss, 
            width=8
        ).grid(row=row, column=1, sticky="w", padx=4, pady=4)
        
        ttk.Label(
            frame, 
            text="lots", 
            foreground="grey"
        ).grid(row=row, column=2, sticky="w", padx=2, pady=4)
        row += 1
        
        # Help text for Tier 2
        ttk.Label(
            frame,
            text="Further caps position size when in drawdown (applied AFTER standard cap)",
            foreground="grey",
            font=("TkDefaultFont", 8, "italic")
        ).grid(row=row, column=0, columnspan=3, sticky="w", padx=8, pady=(0, 4))
        row += 1
        
        # # ==========================================
        # # Example Scenario
        # # ==========================================
        # ttk.Separator(frame, orient="horizontal").grid(
        #     row=row, column=0, columnspan=3, sticky="ew", padx=8, pady=8
        # )
        # row += 1
        
        # ttk.Label(
        #     frame,
        #     text="Example Scenario:",
        #     font=("TkDefaultFont", 8, "bold"),
        #     foreground="grey"
        # ).grid(row=row, column=0, columnspan=3, sticky="w", padx=8, pady=(4, 2))
        # row += 1
        
        # example_text = (
        #     "• Calculated lots: 8 (from capital)\n"
        #     "• Tier 1 (Standard): 8 → 6 lots (if max_lots = 6)\n"
        #     "• Tier 2 (Loss Cap): 6 → 2 lots (if daily_pnl < 0 and max_lots_on_loss = 2)\n"
        #     "• Result: 2 lots used for entry"
        # )
        
        # ttk.Label(
        #     frame,
        #     text=example_text,
        #     foreground="grey",
        #     font=("TkDefaultFont", 8),
        #     justify="left"
        # ).grid(row=row, column=0, columnspan=3, sticky="w", padx=8, pady=(0, 8))
        
        return section

    def build_direction_filter_subsection(self, parent):
        """Build the Direction Filter subsection for Entry Filters"""
        section = CollapsibleFrame(
            parent,
            "Direction Filter",
            collapsed=not self.ft_direction_filter_enabled.get(),
            parent_var=self.ft_entry_filters_enabled
        )
        
        def sync_direction_filter_toggle():
            self.ft_direction_filter_enabled.set(section.toggle_var.get())

        original_command = section.toggle_content
        def combined_toggle():
            original_command()
            sync_direction_filter_toggle()

        section.toggle_btn.configure(command=combined_toggle)

        frame = section.get_content_frame()
        frame.columnconfigure(1, weight=1)
        row = 0

        ttk.Label(frame, text="Filter Type", style="Parameter.TLabel").grid(row=row, column=0, sticky='e', padx=8, pady=2)
        ttk.Combobox(
            frame, textvariable=self.ft_direction_filter_reference_type,
            values=['open', 'highest', 'hybrid'], state='readonly', width=10
        ).grid(row=row, column=1, sticky='w', padx=4, pady=2)
        row += 1

        ttk.Label(frame, text="Bucket Minutes", style="Parameter.TLabel").grid(row=row, column=0, sticky='e', padx=8, pady=2)
        ttk.Entry(frame, textvariable=self.ft_direction_filter_bucket_minutes, width=6).grid(row=row, column=1, sticky='w', padx=4, pady=2)
        row += 1



        return section

    def build_momentum_exit_filter_subsection(self, parent):
        """
        Build Momentum Exit Filter subsection for Exit Filters.
        
        Args:
            parent: Parent frame/container
        
        Returns:
            CollapsibleFrame object
        """
        section = CollapsibleFrame(
            parent,
            "Momentum Exit Filter",
            collapsed=not self.ft_momentum_exit_filter_enabled.get(),
            parent_var=self.ft_exit_filters_enabled  # Link to Exit Filters parent
        )
        
        # Connect toggle to enable variable
        def sync_momentum_exit():
            self.ft_momentum_exit_filter_enabled.set(section.toggle_var.get())
        
        original_command = section.toggle_content
        def combined_toggle():
            original_command()
            sync_momentum_exit()
        
        section.toggle_btn.configure(command=combined_toggle)
        
        frame = section.get_content_frame()
        frame.columnconfigure(1, weight=1)
        
        row = 0
        
        # Inner checkbox removed - controlled by header
        
        row += 1
        
        # Use PnL-Based Quality (Restored)
        # Inner checkbox removed - duplicate
        
        row += 1
        

        row += 1
        
        # === PnL-Based Quality Thresholds (Collapsible) ===
        pnl_quality_section = CollapsibleFrame(
            frame,
            "PnL-Based Quality Thresholds",
            collapsed=not self.ft_momentum_exit_quality_by_pnl.get(),
            parent_var=self.ft_exit_filters_enabled
        )
        pnl_quality_section.grid(row=row, column=0, columnspan=2, sticky='ew', padx=0, pady=5)
        
        # Sync toggle
        def sync_pnl_quality(*args):
            self.ft_momentum_exit_quality_by_pnl.set(pnl_quality_section.toggle_var.get())
        
        pnl_quality_section.toggle_var.trace_add('write', sync_pnl_quality)
        
        pnl_frame = pnl_quality_section.get_content_frame()
        pnl_frame.columnconfigure(1, weight=1)
        
        pnl_row = 0
        
        # Losing Quality
        ttk.Label(
            pnl_frame,
            text="Losing PnL Quality",
            style='Parameter.TLabel'
        ).grid(row=pnl_row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            pnl_frame,
            textvariable=self.ft_momentum_exit_quality_losing,
            width=6
        ).grid(row=pnl_row, column=1, sticky='w', padx=4, pady=2)
        
        ttk.Label(
            pnl_frame,
            text="%",
            foreground='grey'
        ).grid(row=pnl_row, column=2, sticky='w', padx=2, pady=2)
        
        pnl_row += 1
        
        # Breakeven Quality
        ttk.Label(
            pnl_frame,
            text="Breakeven Quality",
            style='Parameter.TLabel'
        ).grid(row=pnl_row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            pnl_frame,
            textvariable=self.ft_momentum_exit_quality_breakeven,
            width=6
        ).grid(row=pnl_row, column=1, sticky='w', padx=4, pady=2)
        
        ttk.Label(
            pnl_frame,
            text="%",
            foreground='grey'
        ).grid(row=pnl_row, column=2, sticky='w', padx=2, pady=2)
        
        pnl_row += 1
        
        # Winning Quality
        ttk.Label(
            pnl_frame,
            text="Winning Quality",
            style='Parameter.TLabel'
        ).grid(row=pnl_row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            pnl_frame,
            textvariable=self.ft_momentum_exit_quality_winning,
            width=6
        ).grid(row=pnl_row, column=1, sticky='w', padx=4, pady=2)
        
        ttk.Label(
            pnl_frame,
            text="%",
            foreground='grey'
        ).grid(row=pnl_row, column=2, sticky='w', padx=2, pady=2)
        
        pnl_row += 1
        
        # Very Winning Quality
        ttk.Label(
            pnl_frame,
            text="Very Winning Quality",
            style='Parameter.TLabel'
        ).grid(row=pnl_row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            pnl_frame,
            textvariable=self.ft_momentum_exit_quality_very_winning,
            width=6
        ).grid(row=pnl_row, column=1, sticky='w', padx=4, pady=2)
        
        ttk.Label(
            pnl_frame,
            text="%",
            foreground='grey'
        ).grid(row=pnl_row, column=2, sticky='w', padx=2, pady=2)
        
        row += 1
        
        # Separator
        ttk.Separator(frame, orient='horizontal').grid(
            row=row, column=0, columnspan=3, sticky='ew', pady=(8, 8)
        )
        
        row += 1
        
        # Check Interval
        ttk.Label(
            frame,
            text="Check Interval",
            style='Parameter.TLabel'
        ).grid(row=row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            frame,
            textvariable=self.ft_momentum_exit_check_interval,
            width=6
        ).grid(row=row, column=1, sticky='w', padx=4, pady=2)
        
        ttk.Label(
            frame,
            text="ticks",
            foreground='grey'
        ).grid(row=row, column=2, sticky='w', padx=2, pady=2)
        
        row += 1
        
        # Base Min Quality (Fallback)
        ttk.Label(
            frame,
            text="Base Min Quality (Fallback)",
            style='Parameter.TLabel'
        ).grid(row=row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            frame,
            textvariable=self.ft_momentum_exit_min_quality,
            width=6
        ).grid(row=row, column=1, sticky='w', padx=4, pady=2)
        
        ttk.Label(
            frame,
            text="%",
            foreground='grey'
        ).grid(row=row, column=2, sticky='w', padx=2, pady=2)
        
        row += 1
        
        # Min PnL Threshold
        ttk.Label(
            frame,
            text="Min PnL Threshold (Deep Loss Only)",
            style='Parameter.TLabel'
        ).grid(row=row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            frame,
            textvariable=self.ft_momentum_exit_min_pnl_threshold,
            width=6
        ).grid(row=row, column=1, sticky='w', padx=4, pady=2)
        
        row += 1
        
        # Check Interval (confirmation ticks)
        ttk.Label(
            frame,
            text="Check Interval (ticks)",
            style='Parameter.TLabel'
        ).grid(row=row, column=0, sticky='e', padx=8, pady=2)

        ttk.Entry(
            frame,
            textvariable=self.ft_momentum_exit_confirmation_ticks,
            width=6
        ).grid(row=row, column=1, sticky='w', padx=4, pady=2)

        row += 1

        # Logging section
        ttk.Separator(frame, orient='horizontal').grid(
            row=row, column=0, columnspan=3, sticky='ew', pady=(8, 8)
        )
        
        row += 1
        
        ttk.Checkbutton(
            frame,
            text="Enable Momentum Exit Logging",
            variable=self.ft_momentum_logging_enabled
        ).grid(row=row, column=0, columnspan=2, sticky='w', padx=8, pady=4)
        
        row += 1
        
        ttk.Label(
            frame,
            text="Log Every N Ticks",
            style='Parameter.TLabel'
        ).grid(row=row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            frame,
            textvariable=self.ft_momentum_log_every_n_ticks,
            width=6
        ).grid(row=row, column=1, sticky='w', padx=4, pady=2)

        return section

    def build_momentum_entry_filter_subsection(self, parent):
        """
        Build Momentum Entry Filter subsection for Entry Filters.
        
        Args:
            parent: Parent frame/container
        
        Returns:
            CollapsibleFrame object
        """
        section = CollapsibleFrame(
            parent,
            "Momentum Entry Filter",
            collapsed=not self.ft_momentum_entry_filter_enabled.get(),
            parent_var=self.ft_entry_filters_enabled
        )
        
        def sync_momentum_entry():
            self.ft_momentum_entry_filter_enabled.set(section.toggle_var.get())
        
        original_cmd = section.toggle_content
        def combined_toggle_me():
            original_cmd()
            sync_momentum_entry()
        
        section.toggle_btn.configure(command=combined_toggle_me)
        
        me_frame = section.get_content_frame()
        me_frame.columnconfigure(1, weight=1)
        
        me_row = 0
        
        # Enable Decay Hysteresis checkbox
        cb_decay = ttk.Checkbutton(
            me_frame,
            text="Enable Decay Hysteresis",
            variable=self.ft_momentum_decay_enabled
        )
        cb_decay.grid(row=me_row, column=0, columnspan=2, sticky='w', padx=8, pady=4)
        self._bind_checkbox_color(cb_decay, self.ft_momentum_decay_enabled)
        
        me_row += 1
        
        # Min Strength
        ttk.Label(
            me_frame,
            text="Min Strength",
            style='Parameter.TLabel'
        ).grid(row=me_row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            me_frame,
            textvariable=self.ft_momentum_entry_min_strength,
            width=6
        ).grid(row=me_row, column=1, sticky='w', padx=4, pady=2)
        
        me_row += 1

        # NEW: Instant Velocity Lookback
        ttk.Label(me_frame, text="Instant Vel Lookback:").grid(row=me_row, column=0, sticky='e', padx=8, pady=2)
        ttk.Entry(me_frame, textvariable=self.ft_momentum_instant_velocity_lookback, width=6).grid(row=me_row, column=1, sticky='w', padx=4, pady=2)
        ttk.Label(me_frame, text="ticks", foreground='grey').grid(row=me_row, column=2, sticky='w', padx=2, pady=2)
        
        me_row += 1
        
        # Min Quality
        ttk.Label(
            me_frame,
            text="Min Quality",
            style='Parameter.TLabel'
        ).grid(row=me_row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            me_frame,
            textvariable=self.ft_momentum_entry_min_quality,
            width=6
        ).grid(row=me_row, column=1, sticky='w', padx=4, pady=2)
        
        ttk.Label(
            me_frame,
            text="%",
            foreground='grey'
        ).grid(row=me_row, column=2, sticky='w', padx=2, pady=2)
        
        me_row += 1

        # Periods (Lookback)
        ttk.Label(
            me_frame,
            text="Periods (Lookback)",
            style='Parameter.TLabel'
        ).grid(row=me_row, column=0, sticky='e', padx=8, pady=2)

        ttk.Entry(
            me_frame,
            textvariable=self.ft_momentum_entry_periods,
            width=6
        ).grid(row=me_row, column=1, sticky='w', padx=4, pady=2)

        ttk.Label(
            me_frame,
            text="ticks",
            foreground='grey'
        ).grid(row=me_row, column=2, sticky='w', padx=2, pady=2)

        me_row += 1
        
        # Block Threshold
        ttk.Label(
            me_frame,
            text="Block Threshold",
            style='Parameter.TLabel'
        ).grid(row=me_row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            me_frame,
            textvariable=self.ft_momentum_block_threshold_ticks,
            width=6
        ).grid(row=me_row, column=1, sticky='w', padx=4, pady=2)
        
        ttk.Label(
            me_frame,
            text="ticks",
            foreground='grey'
        ).grid(row=me_row, column=2, sticky='w', padx=2, pady=2)
        
        me_row += 1
        
        # Recovery Ticks Required
        ttk.Label(
            me_frame,
            text="Recovery Ticks Required",
            style='Parameter.TLabel'
        ).grid(row=me_row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            me_frame,
            textvariable=self.ft_momentum_recovery_ticks_required,
            width=6
        ).grid(row=me_row, column=1, sticky='w', padx=4, pady=2)

        me_row += 1
        
        # Momentum Time Window
        ttk.Label(me_frame, text="Time Window (sec):", style="Parameter.TLabel").grid(
            row=me_row, column=0, sticky="e", padx=8, pady=2)
        ttk.Entry(me_frame, textvariable=self.ft_momentum_time_window_seconds, width=8).grid(
            row=me_row, column=1, sticky="w", padx=4, pady=2)
        me_row += 1

        # Enable Optimized Momentum
        cb_opt = ttk.Checkbutton(me_frame, text="Enable Optimized (Time-Window Mode)",
            variable=self.ft_enable_optimized_momentum)
        cb_opt.grid(row=me_row, column=0, columnspan=2, sticky="w", padx=8, pady=4)
        self._bind_checkbox_color(cb_opt, self.ft_enable_optimized_momentum)
        me_row += 1

        # === PHASE DETECTION (Gate 5) - COLLAPSIBLE ===

        phase_detection_section = CollapsibleFrame(
            me_frame,
            "Phase Detection (Gate 5) - Momentum Acceleration",
            collapsed=not self.ft_momentum_phase_detection_enabled.get(),
            parent_var=self.ft_entry_filters_enabled  # ✅ Correct parent
        )

        phase_detection_section.grid(row=me_row, column=0, columnspan=3, sticky='ew', padx=0, pady=5)
        me_row += 1

        # Sync toggle to enable variable
        def sync_phase_detection(*args):
            self.ft_momentum_phase_detection_enabled.set(phase_detection_section.toggle_var.get())

        phase_detection_section.toggle_var.trace_add('write', sync_phase_detection)

        phase_frame = phase_detection_section.get_content_frame()
        phase_frame.columnconfigure(1, weight=1)

        phase_row = 0

        # Min Acceleration (Trend Floor)
        ttk.Label(
            phase_frame,
            text="Min Acceleration (Trend Floor)",
            style='Parameter.TLabel'
        ).grid(row=phase_row, column=0, sticky='e', padx=8, pady=2)

        ttk.Entry(
            phase_frame,
            textvariable=self.ft_momentum_acceleration_min,
            width=6
        ).grid(row=phase_row, column=1, sticky='w', padx=4, pady=2)

        ttk.Label(
            phase_frame,
            text="(prevents flat market false positives)",
            font=('TkDefaultFont', 8),
            foreground='grey'
        ).grid(row=phase_row, column=2, sticky='w', padx=2, pady=2)

        phase_row += 1

        # Max Acceleration (Parabolic Cap)
        ttk.Label(
            phase_frame,
            text="Max Acceleration (Parabolic Cap)",
            style='Parameter.TLabel'
        ).grid(row=phase_row, column=0, sticky='e', padx=8, pady=2)

        ttk.Entry(
            phase_frame,
            textvariable=self.ft_momentum_acceleration_max,
            width=6
        ).grid(row=phase_row, column=1, sticky='w', padx=4, pady=2)

        ttk.Label(
            phase_frame,
            text="(blocks parabolic exhaustion)",
            font=('TkDefaultFont', 8),
            foreground='grey'
        ).grid(row=phase_row, column=2, sticky='w', padx=2, pady=2)

        phase_row += 1

        # Help text
        ttk.Label(
            phase_frame,
            text="Prevents entries during momentum exhaustion (dying trend) or parabolic moves (unsustainable acceleration). Entry-only filter - does NOT affect exits.",
            font=('TkDefaultFont', 8, 'italic'),
            foreground='grey',
            wraplength=400,
            justify='left'
        ).grid(row=phase_row, column=0, columnspan=3, sticky='ew', padx=8, pady=(8, 0))

        # ═══════════════════════════════════════════════════════════════════════════
        # APML (Anti-Peak Momentum Logic) - Gate 6
        # ═══════════════════════════════════════════════════════════════════════════

        # Separator before APML section
        ttk.Separator(me_frame, orient="horizontal").grid(
            row=me_row, column=0, columnspan=3, sticky='ew', pady=(8, 8)
        )
        me_row += 1

        # Section Header
        ttk.Label(me_frame, text="APML - Peak Detection (Gate 6)", 
                  font=("TkDefaultFont", 9, "bold")).grid(
            row=me_row, column=0, columnspan=3, sticky='w', pady=(12, 8)
        )
        me_row += 1

        # APML Enable Checkbox
        cb_apml = ttk.Checkbutton(
            me_frame,
            text="Enable APML (blocks entries at momentum peaks)",
            variable=self.ft_momentum_apml_enabled
        )
        cb_apml.grid(row=me_row, column=0, columnspan=3, sticky='w', padx=8, pady=4)
        self._bind_checkbox_color(cb_apml, self.ft_momentum_apml_enabled)
        me_row += 1

        # Percentile Threshold
        ttk.Label(me_frame, text="Percentile Threshold", style="Parameter.TLabel") \
            .grid(row=me_row, column=0, sticky='e', padx=8, pady=2)
        ttk.Entry(me_frame, textvariable=self.ft_momentum_apml_percentile_threshold, width=6) \
            .grid(row=me_row, column=1, sticky='w', padx=4, pady=2)
        ttk.Label(me_frame, text="%", foreground="grey") \
            .grid(row=me_row, column=2, sticky='w', padx=2, pady=2)
        me_row += 1

        # Percentile Window
        ttk.Label(me_frame, text="Percentile Window", style="Parameter.TLabel") \
            .grid(row=me_row, column=0, sticky='e', padx=8, pady=2)
        ttk.Entry(me_frame, textvariable=self.ft_momentum_apml_percentile_window, width=6) \
            .grid(row=me_row, column=1, sticky='w', padx=4, pady=2)
        ttk.Label(me_frame, text="ticks", foreground="grey") \
            .grid(row=me_row, column=2, sticky='w', padx=2, pady=2)
        me_row += 1

        # Jerk Threshold
        ttk.Label(me_frame, text="Jerk Threshold", style="Parameter.TLabel") \
            .grid(row=me_row, column=0, sticky='e', padx=8, pady=2)
        ttk.Entry(me_frame, textvariable=self.ft_momentum_apml_jerk_threshold, width=6) \
            .grid(row=me_row, column=1, sticky='w', padx=4, pady=2)
        ttk.Label(me_frame, text="(negative)", foreground="grey") \
            .grid(row=me_row, column=2, sticky='w', padx=2, pady=2)
        me_row += 1

        # Momentum Absolute
        ttk.Label(me_frame, text="Momentum Absolute", style="Parameter.TLabel") \
            .grid(row=me_row, column=0, sticky='e', padx=8, pady=2)
        ttk.Entry(me_frame, textvariable=self.ft_momentum_apml_momentum_absolute, width=6) \
            .grid(row=me_row, column=1, sticky='w', padx=4, pady=2)
        ttk.Label(me_frame, text="", foreground="grey") \
            .grid(row=me_row, column=2, sticky='w', padx=2, pady=2)
        me_row += 1

        # Block Confidence
        ttk.Label(me_frame, text="Block Confidence", style="Parameter.TLabel") \
            .grid(row=me_row, column=0, sticky='e', padx=8, pady=2)
        ttk.Entry(me_frame, textvariable=self.ft_momentum_apml_block_confidence, width=6) \
            .grid(row=me_row, column=1, sticky='w', padx=4, pady=2)
        ttk.Label(me_frame, text="(0-1)", foreground="grey") \
            .grid(row=me_row, column=2, sticky='w', padx=2, pady=2)
        me_row += 1

        # Absolute Smoothness (Minimal Fix)
        ttk.Label(me_frame, text="Absolute Smoothness:") \
            .grid(row=me_row, column=0, sticky='w', padx=(20, 5), pady=2)
        ttk.Entry(me_frame, textvariable=self.ft_momentum_apml_absolute_smoothness, width=6) \
            .grid(row=me_row, column=1, sticky='w', padx=5, pady=2)
        ttk.Label(me_frame, text="(±width, 0.02-0.15, default 0.05)", font=("Arial", 8)) \
            .grid(row=me_row, column=2, sticky='w', padx=5, pady=2)
        me_row += 1

        # Block Smoothness
        ttk.Label(me_frame, text="Block Smoothness:") \
            .grid(row=me_row, column=0, sticky='w', padx=(20, 5), pady=2)
        ttk.Entry(me_frame, textvariable=self.ft_momentum_apml_block_smoothness, width=6) \
            .grid(row=me_row, column=1, sticky='w', padx=5, pady=2)
        ttk.Label(me_frame, text="(±hysteresis, 0.02-0.08, default 0.03)", font=("Arial", 8)) \
            .grid(row=me_row, column=2, sticky='w', padx=5, pady=2)
        me_row += 1

        # Help text
        ttk.Label(
            me_frame,
            text="APML: Factor 3 (Absolute) smoothed with linear transition (Minimal Fix)",
            foreground="grey",
            font=("TkDefaultFont", 8)
        ).grid(row=me_row, column=0, columnspan=3, sticky='w', padx=8, pady=(4, 0))
        me_row += 1

        return section

    def build_sl_regression_subsection(self, parent):
        """
        Build SL Regression subsection for Exit Filters.
        
        Args:
            parent: Parent frame/container
        
        Returns:
            CollapsibleFrame object
        """
        section = CollapsibleFrame(
            parent,
            "SL Regression",
            collapsed=not self.ft_sl_regression_enabled.get(),
            parent_var=self.ft_exit_filters_enabled  # Link to Exit Filters parent
        )
        
        # Connect toggle to enable variable
        def sync_sl_regression():
            self.ft_sl_regression_enabled.set(section.toggle_var.get())
        
        original_command = section.toggle_content
        def combined_toggle():
            original_command()
            sync_sl_regression()
        
        section.toggle_btn.configure(command=combined_toggle)
        
        frame = section.get_content_frame()
        frame.columnconfigure(1, weight=1)
        
        row = 0
        
        # Inner checkbox removed - controlled by header
        
        row += 1
        
        # Max Base SL
        ttk.Label(
            frame,
            text="Max Base SL",
            style='Parameter.TLabel'
        ).grid(row=row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            frame,
            textvariable=self.ft_max_base_sl,
            width=6
        ).grid(row=row, column=1, sticky='w', padx=4, pady=2)
        
        ttk.Label(
            frame,
            text="pts",
            foreground='grey'
        ).grid(row=row, column=2, sticky='w', padx=2, pady=2)
        
        row += 1
        
        # Min Base SL
        ttk.Label(
            frame,
            text="Min Base SL",
            style='Parameter.TLabel'
        ).grid(row=row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            frame,
            textvariable=self.ft_min_base_sl,
            width=6
        ).grid(row=row, column=1, sticky='w', padx=4, pady=2)
        
        ttk.Label(
            frame,
            text="pts",
            foreground='grey'
        ).grid(row=row, column=2, sticky='w', padx=2, pady=2)
        
        row += 1
        
        # Step
        ttk.Label(
            frame,
            text="Step",
            style='Parameter.TLabel'
        ).grid(row=row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            frame,
            textvariable=self.ft_sl_regression_step,
            width=6
        ).grid(row=row, column=1, sticky='w', padx=4, pady=2)
        
        ttk.Label(
            frame,
            text="pts per regression",
            foreground='grey'
        ).grid(row=row, column=2, sticky='w', padx=2, pady=2)
        
        row += 1
        
        # Window
        ttk.Label(
            frame,
            text="Window",
            style='Parameter.TLabel'
        ).grid(row=row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            frame,
            textvariable=self.ft_sl_regression_window_minutes,
            width=6
        ).grid(row=row, column=1, sticky='w', padx=4, pady=2)
        
        ttk.Label(
            frame,
            text="minutes",
            foreground='grey'
        ).grid(row=row, column=2, sticky='w', padx=2, pady=2)
        
        row += 1
        
        # Help text
        ttk.Label(
            frame,
            text="Tightens stop loss over time if no new highs are set.",
            foreground='grey',
            font=('TkDefaultFont', 8, 'italic'),
            wraplength=400,
            justify='left'
        ).grid(row=row, column=0, columnspan=3, sticky='ew', padx=8, pady=(8, 0))
        
        return section

    def build_tp_table_subsection(self, parent):
        """
        Build 'Take Profit Levels Table' collapsible subsection.
        Displays TP points and percentages in a table format.
        Returns: CollapsibleFrame widget
        """
        section = CollapsibleFrame(
            parent,
            "Take Profit Levels",
            collapsed= False,
            parent_var=self.ft_exit_filters_enabled  # Parent: Exit Filters
        )
        
        # Main table frame
        table_frame = ttk.Frame(section.content_frame)
        table_frame.grid(row=0, column=0, columnspan=6, sticky='ew', padx=5, pady=5)
        
        # Header row
        ttk.Label(table_frame, text="Level", style='SectionHeader.TLabel').grid(
            row=0, column=0, sticky='w', padx=5, pady=5
        )
        ttk.Label(table_frame, text="Target (pts)", style='SectionHeader.TLabel').grid(
            row=0, column=1, sticky='w', padx=5, pady=5
        )
        ttk.Label(table_frame, text="Qty %", style='SectionHeader.TLabel').grid(
            row=0, column=2, sticky='w', padx=5, pady=5
        )
        ttk.Label(table_frame, text="CTS Timer (sec)", style='SectionHeader.TLabel').grid(
            row=0, column=3, sticky='w', padx=5, pady=5
        )
        ttk.Label(table_frame, text="Status", style='SectionHeader.TLabel').grid(
            row=0, column=4, sticky='w', padx=5, pady=5
        )
        
        # Data rows (up to 6 levels)
        for i in range(6):
            # Level number
            leg_label = "Entry → TP1" if i == 0 else f"TP{i} → TP{i+1}"
            ttk.Label(table_frame, text=leg_label).grid(
                row=i+1, column=0, sticky='w', padx=5, pady=3
            )
            
            # TP Points entry
            ttk.Entry(
                table_frame,
                textvariable=self.ft_tp_points[i],
                width=12
            ).grid(row=i+1, column=1, sticky='w', padx=5, pady=3)
            
            # TP Percentage entry
            ttk.Entry(
                table_frame,
                textvariable=self.ft_tp_percents[i],
                width=12
            ).grid(row=i+1, column=2, sticky='w', padx=5, pady=3)

            # CTS Timer entry
            ttk.Entry(
                table_frame,
                textvariable=self.ft_cts_timers_seconds[i],
                width=12
            ).grid(row=i+1, column=3, sticky='w', padx=5, pady=3)
            
            # Status indicator (shows if leg is active or empty)
            status_label = ttk.Label(
                table_frame,
                text="",
                style='Parameter.TLabel'
            )
            status_label.grid(row=i+1, column=4, sticky='w', padx=5, pady=3)
            
            # Trace variables to update status
            def make_update_status(index, label):
                def update_status(*args):
                    points = self.ft_tp_points[index].get()
                    percent = self.ft_tp_percents[index].get()
                    cts_timer = self.ft_cts_timers_seconds[index].get()
                    
                    # Show status based on values
                    if (
                        points and points != '0'
                        and percent and percent != '0'
                        and cts_timer and cts_timer != '0'
                    ):
                        label.config(text='✓ Active', foreground='green')
                    elif ((points and points != '0') or (percent and percent != '0') or (cts_timer and cts_timer != '0')):
                        label.config(text='⚠ Incomplete', foreground='orange')
                    else:
                        label.config(text='Empty', foreground='gray')
                
                return update_status
            
            self.ft_tp_points[i].trace('w', make_update_status(i, status_label))
            self.ft_tp_percents[i].trace('w', make_update_status(i, status_label))
            self.ft_cts_timers_seconds[i].trace('w', make_update_status(i, status_label))
            
            # Initial status update
            make_update_status(i, status_label)()
        
        # Info section at bottom
        info_frame = ttk.Frame(section.content_frame)
        info_frame.grid(row=1, column=0, columnspan=6, sticky='ew', padx=5, pady=10)
        
        # Number of active TP levels selector
        ttk.Label(info_frame, text="Active TP Levels").grid(
            row=0, column=0, sticky='w', padx=5, pady=5
        )
        ttk.Combobox(
            info_frame,
            textvariable=self.ft_tp_levels,
            values=['1', '2', '3', '4', '5', '6'],
            state='readonly',
            width=5
        ).grid(row=0, column=1, sticky='w', padx=5)

        ttk.Checkbutton(
            info_frame,
            text="Enable Cascading CTS",
            variable=self.ft_cascading_cts_enabled
        ).grid(row=0, column=2, sticky='w', padx=10, pady=5)

        ttk.Label(
            info_frame,
            text="(Only these legs will be used in trading)",
            foreground='gray'
        ).grid(row=0, column=3, columnspan=2, sticky='w', padx=10, pady=5)
        
        # Summary label
        summary_label = ttk.Label(info_frame, text="", foreground='blue')
        summary_label.grid(row=1, column=0, columnspan=5, sticky='w', padx=5, pady=5)
        
        # Function to update summary
        def update_summary(*args):
            try:
                num_levels = int(self.ft_tp_levels.get()) if self.ft_tp_levels.get() else 3
                active_legs = []
                
                for i in range(num_levels):
                    pt = self.ft_tp_points[i].get()
                    pc = self.ft_tp_percents[i].get()
                    cts = self.ft_cts_timers_seconds[i].get()
                    
                    if pt and pt != '0':
                        leg_label = "Entry→TP1" if i == 0 else f"TP{i}→TP{i+1}"
                        active_legs.append(f"{leg_label}: {pt}pts / {pc}% / CTS {cts}s")
                
                summary = f"Active: {num_levels} legs | CTS={'ON' if self.ft_cascading_cts_enabled.get() else 'OFF'}"
                if active_legs:
                    summary += f" | {', '.join(active_legs[:num_levels])}"
                
                summary_label.config(text=summary)
            except (ValueError, IndexError, AttributeError):
                summary_label.config(text="")
        
        # Trace all TP variables to update summary
        self.ft_tp_levels.trace('w', update_summary)
        self.ft_cascading_cts_enabled.trace('w', update_summary)
        for i in range(6):
            self.ft_tp_points[i].trace('w', update_summary)
            self.ft_tp_percents[i].trace('w', update_summary)
            self.ft_cts_timers_seconds[i].trace('w', update_summary)
        
        # Initial summary update
        update_summary()
        
        return section

    def _build_ft_right_column(self, parent):

        """Build the right column of forward test tab - strategy configuration and management sections"""

        risk_config = self.runtime_config['risk']

        row = 0

        # === Capital & Position Management ===
        # === CAPITAL SECTION ===
        # Using CollapsibleFrame
        capital_section = CollapsibleFrame(parent, "💰 Capital & Position Management", collapsed=False)
        capital_section.grid(row=row, column=0, columnspan=2, sticky="ew", padx=5, pady=5)
        
        capital_frame = capital_section.get_content_frame()
        capital_frame.columnconfigure(1, weight=1)
        
        cap_row = 0
        ttk.Label(capital_frame, text="Dummy Capital:").grid(row=cap_row, column=0, sticky="e", padx=8, pady=5)
        self.ft_dummy_capital_entry = ttk.Entry(
            capital_frame,
            textvariable=self.ft_dummy_capital,
            width=12,
        )
        self.ft_dummy_capital_entry.grid(
            row=cap_row,
            column=1,
            sticky="w",
            padx=4,
        )
        cap_row += 1

        row += 1
        self._add_grid_separator(parent, row)
        row += 1

        # === Risk Controls ===
        risk_frame = ttk.LabelFrame(parent, text="Risk Controls")
        risk_frame.grid(row=row, column=0, columnspan=2, sticky="ew", padx=5, pady=5)
        risk_frame.columnconfigure((1,3), weight=1)

        # Row 0: Stop Loss & Points | Risk %
        r_row = 0
        ttk.Checkbutton(risk_frame, text="Stop Loss", variable=self.ft_use_stop_loss).grid(row=r_row, column=0, sticky="w", padx=8, pady=5)
        
        sl_points_frame = ttk.Frame(risk_frame)
        sl_points_frame.grid(row=r_row, column=1, sticky="w", padx=4)
        ttk.Label(sl_points_frame, text="Pts:").pack(side='left')
        ttk.Entry(sl_points_frame, textvariable=self.ft_base_sl_points, width=6).pack(side='left', padx=2)
        
        ttk.Label(risk_frame, text="Risk/Trade:").grid(row=r_row, column=2, sticky="e", padx=5)
        
        risk_pct_frame = ttk.Frame(risk_frame)
        risk_pct_frame.grid(row=r_row, column=3, sticky="w", padx=4)
        ttk.Entry(risk_pct_frame, textvariable=self.ft_risk_per_trade, width=6).pack(side='left')
        ttk.Label(risk_pct_frame, text="% (0 = off)").pack(side='left')
        
        r_row += 1

        self.ft_zone_button = ttk.Checkbutton(
            risk_frame, text="Three-zone sizing", variable=self.ft_zone_sizing)
        self.ft_zone_button.grid(
            row=r_row, column=0, sticky="w", padx=8, pady=5)
        ttk.Label(risk_frame, text="First trade unchanged. See the file policy review for reserve and Zone C.").grid(
            row=r_row, column=1, columnspan=3, sticky="w", padx=4)
        r_row += 1

        ttk.Checkbutton(risk_frame, text="Observe F3.2 zones", variable=self.ft_observe_f32).grid(
            row=r_row, column=0, sticky="w", padx=8, pady=5)
        ttk.Label(risk_frame, text="Paper reports only. Works with three-zone sizing on or off.").grid(
            row=r_row, column=1, columnspan=3, sticky="w", padx=4)
        r_row += 1

        # Row 1: Take Profit (Simple)
        ttk.Checkbutton(risk_frame, text="Take Profit", variable=self.ft_use_take_profit).grid(row=r_row, column=0, sticky="w", padx=8, pady=5)
        ttk.Label(risk_frame, text="(details below)", foreground="gray", font=("TkDefaultFont", 8)).grid(row=r_row, column=1, columnspan=3, sticky='w', padx=5)
        
        r_row += 1

        # Row 2: Trailing Stop
        ttk.Checkbutton(risk_frame, text="Trailing Stop", variable=self.ft_use_trail_stop).grid(row=r_row, column=0, sticky="w", padx=8, pady=5)
        
        trail_frame = ttk.Frame(risk_frame)
        trail_frame.grid(row=r_row, column=1, columnspan=3, sticky="w", padx=4)
        
        ttk.Label(trail_frame, text="Act:").pack(side='left')
        ttk.Entry(trail_frame, textvariable=self.ft_trail_activation, width=6).pack(side='left', padx=(0,5))
        
        ttk.Label(trail_frame, text="Dist:").pack(side='left')
        ttk.Entry(trail_frame, textvariable=self.ft_trail_distance, width=6).pack(side='left', padx=(0,5))
        
        row += 1

        self.ft_daily_loss_percent = tk.StringVar(
            value=str(self.runtime_config['risk']['daily_loss_limit_percent'])
        )
        ttk.Label(parent, text="Daily loss allowance (% of starting capital):").grid(
            row=row, column=0, sticky='w', padx=10, pady=5)
        ttk.Entry(parent, textvariable=self.ft_daily_loss_percent, width=12).grid(
            row=row, column=1, sticky='w', padx=10, pady=5)
        row += 1

        # Legacy absolute session loss controls are retained for saved-config compatibility.
        # Session Loss Limit UI
        # CollapsibleFrame checkbox controls both visibility and enable/disable state
        session_loss_frame = CollapsibleFrame(parent, title="Session Loss Limit", 
                                             collapsed=not self.ft_session_loss_limit_enabled.get())
        # Legacy absolute loss fields no longer control the active engine.
        content = session_loss_frame.get_content_frame()
        
        # Connect CollapsibleFrame toggle to enable variable
        # Connect CollapsibleFrame toggle to enable variable using TRACE
        def sync_session_loss_limit(*args):
            self.ft_session_loss_limit_enabled.set(session_loss_frame.toggle_var.get())
        
        session_loss_frame.toggle_var.trace_add('write', sync_session_loss_limit)
        
        # Limit parameter - use enabled style if initially checked
        initial_style = 'Enabled.TLabel' if self.ft_session_loss_limit_enabled.get() else 'Parameter.TLabel'
        ttk.Label(content, text="Limit:", style=initial_style).grid(row=0, column=0, sticky='w', padx=10, pady=5)
        ttk.Entry(content, textvariable=self.ft_session_loss_limit, width=12
                 ).grid(row=0, column=1, sticky='w', padx=10, pady=5)
        row += 1
        
        # Trade Time Limit - Auto-close positions after specified duration
        trade_time_limit_frame = CollapsibleFrame(parent, "⏱️ Trade Time Limit", collapsed=not self.fttradetimelimitenabled.get())
        trade_time_limit_frame.grid(row=row, column=0, columnspan=2, sticky="ew", padx=5, pady=5)
        
        # Connect toggle to enable variable
        def sync_ttl(*args):
            self.fttradetimelimitenabled.set(trade_time_limit_frame.toggle_var.get())
        
        trade_time_limit_frame.toggle_var.trace_add('write', sync_ttl)
        
        ttl_content = trade_time_limit_frame.get_content_frame()
        ttl_content.columnconfigure(1, weight=1)

        # Time Limit Duration (minutes)
        ttk.Label(ttl_content, text="Max Hold Duration (minutes):").grid(
            row=0, column=0, sticky=tk.W, padx=5, pady=3
        )
        ttk.Entry(ttl_content, textvariable=self.fttradetimelimitminutes, width=12).grid(
            row=0, column=1, sticky=tk.W, padx=5, pady=3
        )
        ttk.Label(
            ttl_content,
            text=(
                "Range: "
                f"{risk_config['trade_time_limit_min_minutes']}-"
                f"{risk_config['trade_time_limit_max_minutes']} min"
            ),
            foreground="gray"
        ).grid(row=0, column=2, sticky=tk.W, padx=5, pady=3)

        # Debug Logging
        ttk.Checkbutton(
            ttl_content,
            text="Debug Logging (log TTL events)",
            variable=self.fttradetimelimitloggingenabled
        ).grid(row=1, column=0, columnspan=3, sticky=tk.W, padx=5, pady=3)

        row += 1
        self._add_grid_separator(parent, row)
        row += 1
        
        # === Strategy Configuration ===
        ttk.Label(parent, text="⚙️ Strategy Configuration", style='SectionHeader.TLabel').grid(row=row, column=0, columnspan=2, sticky="w", pady=(12, 8))
        row += 1

        # Indicator Toggles
        # Using CollapsibleFrame for consistency
        indicators_section = CollapsibleFrame(parent, "Indicators", collapsed=False)
        indicators_section.grid(row=row, column=0, columnspan=2, sticky="ew", padx=5, pady=5)
        
        indicators_frame = indicators_section.get_content_frame()
        indicators_frame.columnconfigure((0,1), weight=1)

        ttk.Checkbutton(indicators_frame, text="EMA Crossover", variable=self.ft_use_ema_crossover).grid(row=0, column=0, sticky="w", padx=4, pady=1)
        ttk.Checkbutton(indicators_frame, text="MACD", variable=self.ft_use_macd).grid(row=0, column=1, sticky="w", padx=4, pady=1)
        ttk.Checkbutton(indicators_frame, text="VWAP", variable=self.ft_use_vwap).grid(row=1, column=0, sticky="w", padx=4, pady=1)
        ttk.Checkbutton(indicators_frame, text="RSI Filter", variable=self.ft_use_rsi_filter).grid(row=1, column=1, sticky="w", padx=4, pady=1)
        ttk.Checkbutton(indicators_frame, text="HTF Trend", variable=self.ft_use_htf_trend).grid(row=2, column=0, sticky="w", padx=4, pady=1)
        ttk.Checkbutton(indicators_frame, text="Bollinger Bands", variable=self.ft_use_bollinger_bands).grid(row=2, column=1, sticky="w", padx=4, pady=1)
        ttk.Checkbutton(indicators_frame, text="Stochastic", variable=self.ft_use_stochastic).grid(row=3, column=0, sticky="w", padx=4, pady=1)
        ttk.Checkbutton(indicators_frame, text="ATR", variable=self.ft_use_atr).grid(row=3, column=1, sticky="w", padx=4, pady=1)
        row += 1

        # Parameters
        # Using CollapsibleFrame for consistency
        params_section = CollapsibleFrame(parent, "Strategy Parameters", collapsed=False)
        params_section.grid(row=row, column=0, columnspan=2, sticky="ew", padx=5, pady=5)
        
        params_frame = params_section.get_content_frame()

        # EMA Parameters
        ttk.Label(params_frame, text="Fast EMA:").grid(row=0, column=0, sticky="e", padx=4)
        ttk.Entry(params_frame, textvariable=self.ft_fast_ema, width=8).grid(row=0, column=1, padx=4)

        ttk.Label(params_frame, text="Slow EMA:").grid(row=0, column=2, sticky="e", padx=4)
        ttk.Entry(params_frame, textvariable=self.ft_slow_ema, width=8).grid(row=0, column=3, padx=4)

        # MACD Parameters
        ttk.Label(params_frame, text="MACD Fast:").grid(row=1, column=0, sticky="e", padx=4)
        ttk.Entry(params_frame, textvariable=self.ft_macd_fast, width=8).grid(row=1, column=1, padx=4)

        ttk.Label(params_frame, text="MACD Slow:").grid(row=1, column=2, sticky="e", padx=4)
        ttk.Entry(params_frame, textvariable=self.ft_macd_slow, width=8).grid(row=1, column=3, padx=4)

        ttk.Label(params_frame, text="MACD Signal:").grid(row=1, column=4, sticky="e", padx=4)
        ttk.Entry(params_frame, textvariable=self.ft_macd_signal, width=8).grid(row=1, column=5, padx=4)

        # RSI Parameters
        ttk.Label(params_frame, text="RSI Length:").grid(row=2, column=0, sticky="e", padx=4)
        ttk.Entry(params_frame, textvariable=self.ft_rsi_length, width=8).grid(row=2, column=1, padx=4)

        ttk.Label(params_frame, text="RSI Oversold:").grid(row=2, column=2, sticky="e", padx=4)
        ttk.Entry(params_frame, textvariable=self.ft_rsi_oversold, width=8).grid(row=2, column=3, padx=4)

        ttk.Label(params_frame, text="RSI Overbought:").grid(row=2, column=4, sticky="e", padx=4)
        ttk.Entry(params_frame, textvariable=self.ft_rsi_overbought, width=8).grid(row=2, column=5, padx=4)

        # HTF Parameters & Green Bars Req
        ttk.Label(params_frame, text="HTF Period:").grid(row=3, column=0, sticky="e", padx=4)
        ttk.Entry(params_frame, textvariable=self.ft_htf_period, width=8).grid(row=3, column=1, padx=4)
        
        ttk.Label(params_frame, text="Green Bars Req:").grid(row=3, column=2, sticky="e", padx=4)
        ttk.Entry(params_frame, textvariable=self.ft_consecutive_green_bars, width=8).grid(row=3, column=3, padx=4)
        
        # Control Base SL Parameters (Dedicated row to avoid crowding)
        ttk.Checkbutton(params_frame, text="Enable Control Base SL", 
                       variable=self.ft_control_base_sl_enabled).grid(row=4, column=0, columnspan=2, sticky="w", padx=4)
        
        ttk.Label(params_frame, text="Required Ticks:").grid(row=4, column=2, sticky="e", padx=4)
        ttk.Entry(params_frame, textvariable=self.ft_control_base_sl_green_ticks, width=8).grid(row=4, column=3, padx=4)
        
        ttk.Label(params_frame, text="(Normal uses 'Green Bars Req' above, Base SL uses higher value)", 
                 foreground='grey').grid(row=5, column=0, columnspan=6, sticky="w", padx=4, pady=(2,0))
        
        # --- NEW: Green Tick Hysteresis Tuning ---
        ttk.Label(params_frame, text="Green Tick Tol (xTick):").grid(row=6, column=0, sticky="e", padx=4)
        ttk.Entry(params_frame, textvariable=self.ft_green_tick_tolerance_multiplier, width=8).grid(row=6, column=1, padx=4)
        
        ttk.Label(params_frame, text="Reset Thresh (xTick):").grid(row=6, column=2, sticky="e", padx=4)
        ttk.Entry(params_frame, textvariable=self.ft_green_tick_reset_multiplier, width=8).grid(row=6, column=3, padx=4)
        
        ttk.Label(params_frame, text="(Hysteresis tuning)", foreground='grey').grid(row=6, column=4, columnspan=2, sticky="w", padx=4)

        row += 1
        self._add_grid_separator(parent, row)
        row += 1

        # ================================================================
        # COLUMN 1: Initial sections
        # ================================================================
        parent.columnconfigure(0, weight=1)
        parent.columnconfigure(1, weight=1)

        # Help text for Entry Filters
        ttk.Label(
            parent,
            text="AND Logic: All enabled conditions must pass for entry",
            foreground='grey',
            font=('TkDefaultFont', 8, 'italic')
        ).grid(row=row, column=0, sticky='w', padx=10, pady=(0, 10))
        
        row += 1
        
        # Container frame for all Entry Filter subsections
        entry_filters_container = ttk.Frame(parent)
        entry_filters_container.grid(row=row, column=0, sticky='ew', padx=10, pady=5)
        entry_filters_container.columnconfigure(0, weight=1)
        
        # Track Entry Filters subsections for cascading
        self.entry_filter_subsections = []

        ef_row = 0
        
        # === DIRECTION FILTER (SUBSECTION 1) ===
        direction_section = CollapsibleFrame(
            entry_filters_container,
            "Direction Filter",
            collapsed=not self.ft_direction_filter_enabled.get()
        )
        direction_section.grid(row=ef_row, column=0, sticky='ew', padx=0, pady=5)
        self.entry_filter_subsections.append(direction_section)
        
        # Connect toggle to enable variable using TRACE for reliability
        def sync_direction_filter(*args):
            self.ft_direction_filter_enabled.set(direction_section.toggle_var.get())
        
        direction_section.toggle_var.trace_add('write', sync_direction_filter)
        
        df_frame = direction_section.get_content_frame()
        df_frame.columnconfigure(1, weight=1)
        
        row_inner = 0
        ttk.Label(df_frame, text="Bucket Minutes", style="Parameter.TLabel").grid(row=row_inner, column=0, sticky='e', padx=8, pady=2)
        ttk.Entry(df_frame, textvariable=self.ft_direction_filter_bucket_minutes, width=6).grid(row=row_inner, column=1, sticky='w', padx=4, pady=2)
        
        ef_row += 1

        # === PRICE-ABOVE-EXIT FILTER (SUBSECTION 2) ===
        price_exit_section = CollapsibleFrame(
            entry_filters_container,
            "Price-Above-Exit Filter",
            collapsed=not self.ft_price_above_exit_filter_enabled.get()
        )
        price_exit_section.grid(row=ef_row, column=0, sticky='ew', padx=0, pady=5)
        self.entry_filter_subsections.append(price_exit_section)
        
        # Connect toggle to enable variable using TRACE for reliability
        def sync_price_exit_filter(*args):
            self.ft_price_above_exit_filter_enabled.set(price_exit_section.toggle_var.get())
        
        price_exit_section.toggle_var.trace_add('write', sync_price_exit_filter)
        
        pf_frame = price_exit_section.get_content_frame()
        pf_frame.columnconfigure(1, weight=1)
        
        pf_row = 0
        
        # Price Buffer (Added)
        ttk.Label(pf_frame, text="Price Buffer", style='Parameter.TLabel').grid(row=pf_row, column=0, sticky='e', padx=8, pady=4)
        pae_price_entry = ttk.Entry(pf_frame, textvariable=self.ft_price_buffer_points, width=8)
        pae_price_entry.grid(row=pf_row, column=1, sticky='w', padx=4, pady=4)
        ttk.Label(pf_frame, text="pts", foreground='grey').grid(row=pf_row, column=2, sticky='w', padx=2, pady=4)
        
        pf_row += 1

        ttk.Label(
            pf_frame,
            text="Duration",
            style='Parameter.TLabel'
        ).grid(row=pf_row, column=0, sticky='e', padx=8, pady=4)
        
        pae_duration_entry = ttk.Entry(
            pf_frame,
            textvariable=self.ft_filter_duration_seconds,
            width=8
        )
        pae_duration_entry.grid(row=pf_row, column=1, sticky='w', padx=4, pady=4)
        
        ttk.Label(
            pf_frame,
            text="sec",
            foreground='grey'
        ).grid(row=pf_row, column=2, sticky='w', padx=2, pady=4)

        pf_row += 1

        ttk.Checkbutton(
            pf_frame,
            text="Use Price Condition",
            variable=self.ft_price_above_exit_use_price_condition
        ).grid(row=pf_row, column=0, sticky='w', padx=5, pady=3)

        ttk.Checkbutton(
            pf_frame,
            text="Use Time Condition",
            variable=self.ft_price_above_exit_use_time_condition
        ).grid(row=pf_row, column=1, sticky='w', padx=5, pady=3)

        pf_row += 1

        pf_row += 1

        ttk.Label(pf_frame, text="Release Mode", style='Parameter.TLabel').grid(row=pf_row, column=0, sticky='e', padx=8, pady=3)
        ttk.Combobox(
            pf_frame,
            textvariable=self.ft_price_above_exit_release_mode,
            values=["any", "all"],
            state="readonly",
            width=10
        ).grid(row=pf_row, column=1, sticky='w', padx=4, pady=3)

        pf_row += 1

        ttk.Label(
            pf_frame,
            text="PAE Trigger Patterns",
            style='SectionHeader.TLabel'
        ).grid(row=pf_row, column=0, columnspan=3, sticky='w', padx=5, pady=(12, 6))
        pf_row += 1

        pae_patterns_toolbar = ttk.Frame(pf_frame)
        pae_patterns_toolbar.grid(row=pf_row, column=0, columnspan=3, sticky='ew', padx=5, pady=(0, 4))

        ttk.Button(
            pae_patterns_toolbar,
            text="Add PAE Pattern",
            command=lambda: self._add_trigger_pattern_row("pae")
        ).pack(side='left')
        ttk.Button(
            pae_patterns_toolbar,
            text="Edit Families",
            command=self._open_trigger_pattern_family_editor
        ).pack(side='left', padx=(8, 0))
        pf_row += 1

        self._pae_trigger_pattern_rows_container = ttk.Frame(pf_frame)
        self._pae_trigger_pattern_rows_container.grid(
            row=pf_row, column=0, columnspan=3, sticky='ew', padx=5, pady=(0, 8)
        )
        self._rebuild_pae_trigger_pattern_rows()
        pf_row += 1

        ttk.Label(
            pf_frame,
            text="Re-entry Trigger Patterns",
            style='SectionHeader.TLabel'
        ).grid(row=pf_row, column=0, columnspan=3, sticky='w', padx=5, pady=(12, 6))
        pf_row += 1

        ttk.Label(
            pf_frame,
            text=(
                "Custom sequence/history patterns for re-entry state detection. "
                "These are history-based triggers only. "
                "EMA9 slope, momentum quality, reclaim price, and cooldown remain separate live gates."
            ),
            style="Info.TLabel",
            wraplength=900,
            justify="left"
        ).grid(row=pf_row, column=0, columnspan=3, sticky="w", padx=5, pady=(0, 6))
        pf_row += 1

        reentry_patterns_toolbar = ttk.Frame(pf_frame)
        reentry_patterns_toolbar.grid(row=pf_row, column=0, columnspan=3, sticky='ew', padx=5, pady=(0, 4))

        ttk.Button(
            reentry_patterns_toolbar,
            text="+ Add Re-entry Pattern",
            command=lambda: (
                self.ft_reentry_trigger_patterns.append(self._default_reentry_trigger_pattern()),
                self._rebuild_reentry_trigger_pattern_rows()
            )
        ).pack(side='left')
        ttk.Button(
            reentry_patterns_toolbar,
            text="Edit Trigger Pattern Families",
            command=self._open_trigger_pattern_family_editor
        ).pack(side='left', padx=(8, 0))
        pf_row += 1

        self._reentry_trigger_pattern_rows_container = ttk.Frame(pf_frame)
        self._reentry_trigger_pattern_rows_container.grid(
            row=pf_row, column=0, columnspan=3, sticky='ew', padx=5, pady=(0, 8)
        )
        self._rebuild_reentry_trigger_pattern_rows()
        pf_row += 1

        def _sync_pae_condition_fields(*args):
            try:
                price_state = "normal" if self.ft_price_above_exit_use_price_condition.get() else "disabled"
                time_state = "normal" if self.ft_price_above_exit_use_time_condition.get() else "disabled"
                pae_price_entry.configure(state=price_state)
                pae_duration_entry.configure(state=time_state)
            except Exception:
                pass

        self.ft_price_above_exit_use_price_condition.trace_add('write', _sync_pae_condition_fields)
        self.ft_price_above_exit_use_time_condition.trace_add('write', _sync_pae_condition_fields)
        _sync_pae_condition_fields()
        
        ef_row += 1

        # === MFP (MOMENTUM FAILURE PRICE) FILTER (SUBSECTION 2B) ===
        mfp_section = CollapsibleFrame(
            entry_filters_container,
            "MFP (Momentum Failure Price) Filter",
            collapsed=not self.ft_mfp_enabled.get()
        )
        mfp_section.grid(row=ef_row, column=0, sticky='ew', padx=0, pady=5)
        self.entry_filter_subsections.append(mfp_section)

        def sync_mfp_filter(*args):
            self.ft_mfp_enabled.set(mfp_section.toggle_var.get())

        mfp_section.toggle_var.trace_add('write', sync_mfp_filter)

        mfp_frame = mfp_section.get_content_frame()
        mfp_frame.columnconfigure(1, weight=1)
        mfp_row = 0

        ttk.Label(mfp_frame, text="MFP Buffer", style='Parameter.TLabel').grid(row=mfp_row, column=0, sticky='e', padx=8, pady=4)
        ttk.Entry(mfp_frame, textvariable=self.ft_mfp_buffer_points, width=8).grid(row=mfp_row, column=1, sticky='w', padx=4, pady=4)
        ttk.Label(mfp_frame, text="pts", foreground='grey').grid(row=mfp_row, column=2, sticky='w', padx=2, pady=4)

        mfp_row += 1

        ttk.Label(mfp_frame, text="MFP Timeout", style='Parameter.TLabel').grid(row=mfp_row, column=0, sticky='e', padx=8, pady=4)
        ttk.Entry(mfp_frame, textvariable=self.ft_mfp_filter_duration_seconds, width=8).grid(row=mfp_row, column=1, sticky='w', padx=4, pady=4)
        ttk.Label(mfp_frame, text="sec", foreground='grey').grid(row=mfp_row, column=2, sticky='w', padx=2, pady=4)

        ef_row += 1

        # === MOMENTUM ENTRY FILTER (SUBSECTION 3) ===
        momentum_entry_section = self.build_momentum_entry_filter_subsection(entry_filters_container)
        momentum_entry_section.grid(row=ef_row, column=0, sticky='ew', padx=0, pady=5)
        self.entry_filter_subsections.append(momentum_entry_section)
        
        ef_row += 1

        # === ADVANCED DIRECTION FILTER (SUBSECTION 4) ===
        adv_dir_section = self.build_adv_direction_filter_subsection(entry_filters_container)
        adv_dir_section.grid(row=ef_row, column=0, sticky='ew', padx=0, pady=5)
        self.entry_filter_subsections.append(adv_dir_section)
        
        ef_row += 1

        ef_row += 1

        # --- End of column 1 entry filters (subsections 1–4 above) ---

        # ================================================================
        # COLUMN 2: Slow Drift Gate and all sections below
        # ================================================================
        parent.columnconfigure(0, weight=1)
        parent.columnconfigure(1, weight=1)

        col2_row = 0
        col2_frame = ttk.Frame(parent)
        col2_frame.grid(row=0, column=1, rowspan=999, sticky='nsew', padx=(5, 5), pady=0)
        col2_frame.columnconfigure(0, weight=1)

        # === SLOW DRIFT GATE (SUBSECTION 5 - NEW) ===
        slow_drift_section = self._build_slow_drift_subsection(col2_frame)
        slow_drift_section.grid(row=col2_row, column=0, sticky='ew', padx=0, pady=5)
        self.entry_filter_subsections.append(slow_drift_section)
        col2_row += 1

        

        # === POSITION RECOVERY AFTER SL (SUBSECTION 6) ===
        pos_recovery_section = self.build_position_recovery_subsection(col2_frame)
        pos_recovery_section.grid(row=col2_row, column=0, sticky='ew', padx=0, pady=5)
        self.entry_filter_subsections.append(pos_recovery_section)
        col2_row += 1

        # === BSL PRECURSOR SIZING (SUBSECTION 7) ===
        bsl_precursor_section = self.build_bsl_precursor_sizing_subsection(col2_frame)
        bsl_precursor_section.grid(row=col2_row, column=0, sticky='ew', padx=0, pady=5)
        self.entry_filter_subsections.append(bsl_precursor_section)
        col2_row += 1

        # === ADAPTIVE STOP LOSS (SUBSECTION 8 - NEW) ===
        adaptive_sl_section = self._build_adaptive_sl_section(col2_frame)
        adaptive_sl_section.grid(row=col2_row, column=0, sticky='ew', padx=0, pady=5)
        self.entry_filter_subsections.append(adaptive_sl_section)
        col2_row += 1

        # === MAX LOTS CAP (SUBSECTION 8) ===
        max_lots_section = self.build_max_lots_cap_subsection(col2_frame)
        max_lots_section.grid(row=col2_row, column=0, sticky='ew', padx=0, pady=5)
        self.entry_filter_subsections.append(max_lots_section)
        col2_row += 1

        row += 1
        
        # === Session Settings ===
        session_frame = ttk.LabelFrame(col2_frame, text="⏰ Session & Trading Hours")
        session_frame.grid(row=col2_row, column=0, sticky='ew', padx=5, pady=10)
        col2_row += 1

        # Session Timing Controls
        timing_frame = ttk.Frame(session_frame)
        timing_frame.pack(fill='x', padx=10, pady=(10, 5))

        ttk.Label(timing_frame, text="Start Time:").grid(row=0, column=0, sticky='w')
        ttk.Entry(timing_frame, textvariable=self.ft_session_start_hour, width=4).grid(row=0, column=1, padx=(5,0))
        ttk.Label(timing_frame, text=":").grid(row=0, column=2)
        ttk.Entry(timing_frame, textvariable=self.ft_session_start_min, width=4).grid(row=0, column=3)

        ttk.Label(timing_frame, text="End Time:").grid(row=0, column=4, sticky='w', padx=(20, 0))
        ttk.Entry(timing_frame, textvariable=self.ft_session_end_hour, width=4).grid(row=0, column=5, padx=(5,0))
        ttk.Label(timing_frame, text=":").grid(row=0, column=6)
        ttk.Entry(timing_frame, textvariable=self.ft_session_end_min, width=4).grid(row=0, column=7)

        # Startup Warmup
        warmup_frame = ttk.Frame(session_frame)
        warmup_frame.pack(fill='x', padx=10, pady=5)
        ttk.Label(warmup_frame, text="Startup Warmup (minutes):").pack(side='left')
        ttk.Entry(warmup_frame, textvariable=self.ft_startup_warmup_minutes, width=8).pack(side='left', padx=5)
        ttk.Checkbutton(
            session_frame, text="Stop Live Paper after 1 hour", variable=self.ft_one_hour_paper,
        ).pack(anchor="w", padx=10, pady=5)

        # Trade Blocks Section
        trade_blocks_widget = self._build_trade_blocks_section(session_frame)
        trade_blocks_widget.pack(fill='x', expand=True, padx=10, pady=(5, 10))

        self._add_grid_separator(col2_frame, col2_row)
        col2_row += 1

        # === EXIT FILTERS SECTION ===
        self._add_grid_separator(col2_frame, col2_row)
        col2_row += 1

        # Help text for Exit Filters
        ttk.Label(
            col2_frame,
            text="Evaluated in priority order during position hold",
            foreground='grey',
            font=('TkDefaultFont', 8, 'italic')
        ).grid(row=col2_row, column=0, sticky='w', padx=10, pady=(0, 10))
        col2_row += 1

        # Container frame for all Exit Filter subsections
        exit_filters_container = ttk.Frame(col2_frame)
        exit_filters_container.grid(row=col2_row, column=0, sticky='ew', padx=10, pady=5)
        exit_filters_container.columnconfigure(0, weight=1)
        col2_row += 1

        # Track Exit Filters subsections for cascading
        self.exit_filter_subsections = []

        ef_row = 0

        # 4. Take Profit Table
        tp_table_section = self.build_tp_table_subsection(exit_filters_container)
        tp_table_section.grid(row=ef_row, column=0, sticky='ew', padx=0, pady=5)
        self.exit_filter_subsections.append(tp_table_section)
        ef_row += 1

        # === MOMENTUM EXIT FILTER (SUBSECTION 1) ===
        momentum_exit_section = self.build_momentum_exit_filter_subsection(exit_filters_container)
        momentum_exit_section.grid(row=ef_row, column=0, sticky='ew', padx=0, pady=5)
        self.exit_filter_subsections.append(momentum_exit_section)
        ef_row += 1

        # === SL REGRESSION (SUBSECTION 3) ===
        sl_regression_section = self.build_sl_regression_subsection(exit_filters_container)
        sl_regression_section.grid(row=ef_row, column=0, sticky='ew', padx=0, pady=5)
        self.exit_filter_subsections.append(sl_regression_section)
        ef_row += 1

        

        # === ADVANCED PARAMETERS ===
        self._add_grid_separator(col2_frame, col2_row)
        col2_row += 1
        self._add_grid_separator(col2_frame, col2_row)
        col2_row += 1

        # Entry EMA Separation subsection
        ema_sep_section = self._build_entry_ema_separation_subsection(col2_frame)
        ema_sep_section.grid(row=col2_row, column=0, sticky='ew', padx=5, pady=5)
        col2_row += 1
        

        # === Market Regime Detection ===
        regime_collapsible = CollapsibleFrame(
            col2_frame,
            "Market Regime Detection",
            collapsed=not self.ft_regime_detection_enabled.get()
        )
        regime_collapsible.grid(row=col2_row, column=0, sticky='ew', padx=10, pady=12)
        col2_row += 1

        # === SUPPORT & RESISTANCE FILTER (SUBSECTION 5) ===
        sr_section = self.buildsupportresistancesubsection(col2_frame)
        sr_section.grid(row=col2_row, column=0, sticky='ew', padx=0, pady=5)
        self.entry_filter_subsections.append(sr_section)
        col2_row += 1

        # Connect toggle to enable variable
        def sync_regime():
            self.ft_regime_detection_enabled.set(regime_collapsible.toggle_var.get())

        original_command = regime_collapsible.toggle_content
        def combined_toggle():
            original_command()
            sync_regime()

        regime_collapsible.toggle_btn.configure(command=combined_toggle)

        regime_section = regime_collapsible.get_content_frame()
        regime_section.columnconfigure(1, weight=1)

        regime_row = 0

        # Inner checkbox removed - controlled by header

        # Description
        ttk.Label(regime_section, text="Automatically detects market regime (TRENDING/CHOPPY/TRANSITION) and adjusts strategy parameters",
                 foreground='grey').grid(row=regime_row, column=0, columnspan=4, sticky='w', pady=(0,10))
        regime_row += 1

        # Static Regime Thresholds
        cb_static = ttk.Checkbutton(regime_section, text="Enable Static Regime Thresholds",
                                   variable=self.ft_regime_detection_enabled)
        cb_static.grid(row=regime_row, column=0, columnspan=4, sticky='w', pady=(12, 8))
        self._bind_checkbox_color(cb_static, self.ft_regime_detection_enabled)
        regime_row += 1

        ttk.Label(regime_section, text="Trending Threshold (VR >):").grid(row=regime_row, column=0, sticky='e', padx=(0,5), pady=2)
        ttk.Entry(regime_section, textvariable=self.ft_vr_trending_threshold, width=8).grid(row=regime_row, column=1, sticky='w', pady=2)

        ttk.Label(regime_section, text="Choppy Threshold (VR <):").grid(row=regime_row, column=2, sticky='e', padx=(20,5), pady=2)
        ttk.Entry(regime_section, textvariable=self.ft_vr_choppy_threshold, width=8).grid(row=regime_row, column=3, sticky='w', pady=2)
        regime_row += 1

        # Separator line
        ttk.Separator(regime_section, orient='horizontal').grid(row=regime_row, column=0, columnspan=4, sticky='ew', pady=12)
        regime_row += 1

        # Dynamic Intraday Filter
        ttk.Label(regime_section, text="Dynamic Intraday Filter:",
                 font=('TkDefaultFont', 9, 'bold')).grid(row=regime_row, column=0, columnspan=4, sticky='w', pady=(12, 8))
        regime_row += 1

        cb_dynamic = ttk.Checkbutton(regime_section, text="Enable Dynamic Intraday VR Filter (blocks entries during choppy periods)",
                       variable=self.ft_dynamic_regime_filter_enabled)
        cb_dynamic.grid(row=regime_row, column=0, columnspan=4, sticky='w', pady=2)
        self._bind_checkbox_color(cb_dynamic, self.ft_dynamic_regime_filter_enabled)
        regime_row += 1

        ttk.Label(regime_section, text="Block Entry if VR <:").grid(row=regime_row, column=0, sticky='e', padx=(0,5), pady=2)
        ttk.Entry(regime_section, textvariable=self.ft_dynamic_regime_choppy_threshold, width=8).grid(row=regime_row, column=1, sticky='w', pady=2)
        regime_row += 1

        # Help text
        ttk.Label(regime_section,
                 text="Static: Daily regime classification at 9 AM | Dynamic: Real-time entry blocking during choppy periods",
                 foreground='grey', font=('TkDefaultFont', 8)).grid(row=regime_row, column=0, columnspan=4, sticky='w', pady=(10,0))

        self._add_grid_separator(col2_frame, col2_row)
        col2_row += 1



    def build_adv_direction_filter_subsection(self, parent):
        """
        Build Advanced Direction Filter subsection for Entry Filters.
        
        Args:
            parent: Parent frame/container
        
        Returns:
            CollapsibleFrame object
        """
        section = CollapsibleFrame(
            parent,
            "Advanced Direction Filter (ADF) - FAST Horizon (20 ticks)",
            collapsed=not self.ft_adv_direction_filter_enabled.get()
        )
        
        # Connect toggle to enable variable
        def sync_adv_direction():
            self.ft_adv_direction_filter_enabled.set(section.toggle_var.get())
        
        original_command = section.toggle_content
        def combined_toggle():
            original_command()
            sync_adv_direction()
        
        section.toggle_btn.configure(command=combined_toggle)
        
        frame = section.get_content_frame()
        frame.columnconfigure(1, weight=1)
        
        row = 0
        
        # Inner checkbox removed - controlled by header
        
        row += 1
        
        # ROC Period (Fast)
        ttk.Label(
            frame,
            text="ROC Period (Fast)",
            style='Parameter.TLabel'
        ).grid(row=row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            frame,
            textvariable=self.ft_adv_direction_filter_roc_period,
            width=6
        ).grid(row=row, column=1, sticky='w', padx=4, pady=2)
        
        ttk.Label(
            frame,
            text="ticks (20-30 optimal)",
            foreground='grey'
        ).grid(row=row, column=2, sticky='w', padx=2, pady=2)
        
        row += 1
        
        # Emergency Brake Velocity
        ttk.Label(
            frame,
            text="Emergency Brake Velocity",
            style='Parameter.TLabel'
        ).grid(row=row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            frame,
            textvariable=self.ft_adv_direction_filter_emergency_brake_velocity,
            width=6
        ).grid(row=row, column=1, sticky='w', padx=4, pady=2)
        
        ttk.Label(
            frame,
            text="ATR (e.g., -3.0)",
            foreground='grey'
        ).grid(row=row, column=2, sticky='w', padx=2, pady=2)
        
        row += 1
        
        # Max Downward Velocity
        ttk.Label(
            frame,
            text="Max Downward Velocity",
            style='Parameter.TLabel'
        ).grid(row=row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            frame,
            textvariable=self.ft_adv_direction_filter_max_downward_velocity,
            width=6
        ).grid(row=row, column=1, sticky='w', padx=4, pady=2)
        
        ttk.Label(
            frame,
            text="ATR (e.g., -2.0)",
            foreground='grey'
        ).grid(row=row, column=2, sticky='w', padx=2, pady=2)
        
        row += 1
        
        # Min Upward Velocity
        ttk.Label(
            frame,
            text="Min Upward Velocity",
            style='Parameter.TLabel'
        ).grid(row=row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            frame,
            textvariable=self.ft_adv_direction_filter_min_upward_velocity,
            width=6
        ).grid(row=row, column=1, sticky='w', padx=4, pady=2)
        
        ttk.Label(
            frame,
            text="ATR (disabled by default)",
            foreground='grey'
        ).grid(row=row, column=2, sticky='w', padx=2, pady=2)
        
        row += 1
        
        # Separator
        ttk.Separator(frame, orient='horizontal').grid(
            row=row, column=0, columnspan=3, sticky='ew', pady=(8, 8)
        )
        
        row += 1
        

        row += 1
        

        
        # Help text
        ttk.Label(
            frame,
            text="Prevents entry during fast downward reversals and sustained drift. All gates checked on tick arrival.",
            foreground='grey',
            font=('TkDefaultFont', 8, 'italic'),
            wraplength=400,
            justify='left'
        ).grid(row=row, column=0, columnspan=3, sticky='ew', padx=8, pady=(8, 0))
        
        return section

    def _build_slow_drift_subsection(self, parent):
        """
        Build Slow Drift Gate subsection for Entry Filters.
        
        Args:
            parent: Parent frame/container
        
        Returns:
            CollapsibleFrame object
        """
        section = CollapsibleFrame(
            parent,
            "Slow Drift Gate - SLOW Horizon (1500 ticks / ~25 min)",
            collapsed=not self.ft_adv_direction_filter_slow_drift_enabled.get()
        )
        
        # Connect toggle to enable variable
        def sync_slow_drift():
            self.ft_adv_direction_filter_slow_drift_enabled.set(section.toggle_var.get())
        
        original_command = section.toggle_content
        def combined_toggle():
            original_command()
            sync_slow_drift()
        
        section.toggle_btn.configure(command=combined_toggle)
        
        frame = section.get_content_frame()
        frame.columnconfigure(1, weight=1)
        
        row = 0
        
        # ROC Period (Slow)
        ttk.Label(
            frame,
            text="ROC Period (Slow)",
            style='Parameter.TLabel'
        ).grid(row=row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            frame,
            textvariable=self.ft_adv_direction_filter_slow_roc_period,
            width=6
        ).grid(row=row, column=1, sticky='w', padx=4, pady=2)
        
        ttk.Label(
            frame,
            text="ticks",
            foreground='grey'
        ).grid(row=row, column=2, sticky='w', padx=2, pady=2)
        
        row += 1
        
        # Drift Velocity
        ttk.Label(
            frame,
            text="Drift Velocity",
            style='Parameter.TLabel'
        ).grid(row=row, column=0, sticky='e', padx=8, pady=2)
        
        ttk.Entry(
            frame,
            textvariable=self.ft_adv_direction_filter_slow_drift_velocity,
            width=6
        ).grid(row=row, column=1, sticky='w', padx=4, pady=2)
        
        ttk.Label(
            frame,
            text="ATR (e.g., -2.0)",
            foreground='grey'
        ).grid(row=row, column=2, sticky='w', padx=2, pady=2)
        
        row += 1
        
        # Separator
        ttk.Separator(frame, orient="horizontal").grid(
            row=row, column=0, columnspan=3, sticky='ew', pady=(8, 8)
        )
        row += 1

        # Blocking Mode Checkbox
        cb_slow_blocking = ttk.Checkbutton(
            frame,
            text="Block entries when drift detected (not just warn)",
            variable=self.ft_adv_direction_filter_slow_blocking_enabled
        )
        cb_slow_blocking.grid(row=row, column=0, columnspan=3, sticky='w', padx=8, pady=4)
        self._bind_checkbox_color(cb_slow_blocking, self.ft_adv_direction_filter_slow_blocking_enabled)
        row += 1

        # Help text
        ttk.Label(
            frame,
            text="When enabled: Slow Drift BLOCKS entries | When disabled: Warns only",
            foreground="grey",
            font=("TkDefaultFont", 8)
        ).grid(row=row, column=0, columnspan=3, sticky='w', padx=8, pady=(4, 0))
        row += 1

        return section

    def buildsupportresistancesubsection(self, parent):
        """Build Support & Resistance configuration section."""
        section = CollapsibleFrame(
            parent,
            "Support & Resistance (SR)",
            collapsed=not self.ft_support_resistance_enabled.get()
        )
        
        # Connect toggle to enable variable using TRACE
        def sync_sr(*args):
            self.ft_support_resistance_enabled.set(section.toggle_var.get())
        
        section.toggle_var.trace_add('write', sync_sr)
        
        frame = section.get_content_frame()
        frame.columnconfigure(1, weight=1)
        
        row = 0
        
        # Lookback Ticks
        ttk.Label(frame, text="Lookback Ticks", style="Parameter.TLabel").grid(
            row=row, column=0, sticky="e", padx=8, pady=2
        )
        ttk.Spinbox(
            frame, from_=10, to=500, textvariable=self.ft_sr_lookback_ticks, width=8
        ).grid(row=row, column=1, sticky="w", padx=4, pady=2)
        row += 1
        
        # Tolerance Mode
        ttk.Label(frame, text="Tolerance Mode", style="Parameter.TLabel").grid(
            row=row, column=0, sticky="e", padx=8, pady=2
        )
        ttk.Combobox(
            frame, textvariable=self.ft_sr_tolerance_mode, 
            values=["fixed", "percentage"], state="readonly", width=12
        ).grid(row=row, column=1, sticky="w", padx=4, pady=2)
        row += 1
        
        # Fixed Tolerance
        ttk.Label(frame, text="Fixed Tolerance (pts)", style="Parameter.TLabel").grid(
            row=row, column=0, sticky="e", padx=8, pady=2
        )
        ttk.Spinbox(
            frame, from_=0.5, to=10.0, increment=0.5, 
            textvariable=self.ft_sr_entry_tolerance, width=8
        ).grid(row=row, column=1, sticky="w", padx=4, pady=2)
        row += 1
        
        # Percentage Tolerance
        ttk.Label(frame, text="Percentage (%)", style="Parameter.TLabel").grid(
            row=row, column=0, sticky="e", padx=8, pady=2
        )
        ttk.Spinbox(
            frame, from_=5, to=50, increment=1, 
            textvariable=self.ft_sr_entry_tolerance_percent, width=8
        ).grid(row=row, column=1, sticky="w", padx=4, pady=2)
        row += 1
        
        # Debug Logging
        ttk.Checkbutton(
            frame, text="Enable Debug Logging",
            variable=self.ft_sr_logging_enabled
        ).grid(row=row, column=0, columnspan=2, sticky="w", padx=8, pady=4)
        
        return section

    def _build_entry_ema_separation_subsection(self, parent):
        """Build Entry EMA Separation subsection for Advanced Parameters."""
        section = CollapsibleFrame(
            parent,
            "Entry EMA Separation",
            collapsed=not self.ft_entry_ema_separation_enabled.get()
        )

        def sync_ema_separation():
            self.ft_entry_ema_separation_enabled.set(section.toggle_var.get())

        original_command = section.toggle_content
        def combined_toggle():
            original_command()
            sync_ema_separation()

        section.toggle_btn.configure(command=combined_toggle)

        frame = section.get_content_frame()
        frame.columnconfigure(1, weight=1)
        row = 0

        ttk.Label(
            frame,
            text="Separation Threshold",
            style='Parameter.TLabel'
        ).grid(row=row, column=0, sticky='e', padx=8, pady=2)
        ttk.Entry(
            frame,
            textvariable=self.ft_entry_ema_separation_threshold,
            width=6
        ).grid(row=row, column=1, sticky='w', padx=4, pady=2)
        ttk.Label(
            frame,
            text="pts",
            foreground='grey'
        ).grid(row=row, column=2, sticky='w', padx=2, pady=2)
        row += 1

        ttk.Label(
            frame,
            text="Persistence Ticks",
            style='Parameter.TLabel'
        ).grid(row=row, column=0, sticky='e', padx=8, pady=2)
        ttk.Entry(
            frame,
            textvariable=self.ft_entry_ema_persistence_ticks,
            width=6
        ).grid(row=row, column=1, sticky='w', padx=4, pady=2)
        ttk.Label(
            frame,
            text="ticks",
            foreground='grey'
        ).grid(row=row, column=2, sticky='w', padx=2, pady=2)

        return section

    def _build_trade_blocks_section(self, parent):
        """Build Trade Blocks subsection (Restored functionality)."""
        section = CollapsibleFrame(
            parent,
            "Active Trade Blocks",  # Title restored to user preference
            collapsed=not self.ft_trade_block_enabled.get()
        )
    
        def sync_trade_blocks(*args):
            self.ft_trade_block_enabled.set(section.toggle_var.get())
    
        original_command = section.toggle_content
        def combined_toggle():
            original_command()
            sync_trade_blocks()
        section.toggle_btn.configure(command=combined_toggle)
    
        frame = section.get_content_frame()
        frame.columnconfigure(0, weight=1)
    
        # Create the container for block rows
        self.trade_blocks_container = ttk.Frame(frame)
        self.trade_blocks_container.grid(row=0, column=0, sticky="ew", padx=5, pady=5)
        self.trade_blocks_container.columnconfigure(0, weight=1)
    
        # Add the "Add Trade Block" button
        add_button = ttk.Button(
            frame,
            text="➕ Add Trade Block",
            command=self._add_trade_block_field
        )
        add_button.grid(row=1, column=0, sticky="w", padx=8, pady=8)
    
        # Populate with existing blocks
        self._refresh_trade_blocks_ui()

        return section

    def _build_adaptive_sl_section(self, parent):
        """Build Adaptive Stop Loss collapsible section."""
        section = CollapsibleFrame(
            parent,
            "Adaptive Stop Loss",
            collapsed=not self.ft_adaptive_stop_loss_enabled.get(),
        )

        def _sync_enabled(*_):
            self.ft_adaptive_stop_loss_enabled.set(section.toggle_var.get())

        orig = section.toggle_content
        def _combined():
            orig()
            _sync_enabled()
        section.toggle_btn.configure(command=_combined)

        frame = section.get_content_frame()
        frame.columnconfigure(1, weight=1)
        row = 0

        ttk.Label(frame, text="Default Base SL (pts)", style='Parameter.TLabel').grid(
            row=row, column=0, sticky='w', padx=5, pady=3
        )
        ttk.Entry(
            frame,
            textvariable=self.ft_adaptive_stop_loss_default_points,
            width=12
        ).grid(row=row, column=1, sticky='w', padx=5, pady=3)
        row += 1

        ttk.Label(
            frame,
            text="Adaptive SL Trigger Patterns",
            style='SectionHeader.TLabel'
        ).grid(row=row, column=0, columnspan=3, sticky='w', padx=5, pady=(12, 6))
        row += 1

        adaptive_sl_patterns_toolbar = ttk.Frame(frame)
        adaptive_sl_patterns_toolbar.grid(row=row, column=0, columnspan=3, sticky='ew', padx=5, pady=(0, 4))
        row += 1

        ttk.Button(
            adaptive_sl_patterns_toolbar,
            text="Add Adaptive SL Pattern",
            command=lambda: self._add_trigger_pattern_row("adaptive_sl")
        ).pack(side='left')

        ttk.Button(
            adaptive_sl_patterns_toolbar,
            text="Edit Families",
            command=self._open_trigger_pattern_family_editor
        ).pack(side='left', padx=(8, 0))

        self._adaptive_sl_trigger_pattern_rows_container = ttk.Frame(frame)
        self._adaptive_sl_trigger_pattern_rows_container.grid(
            row=row, column=0, columnspan=3, sticky='ew', padx=5, pady=(0, 8)
        )
        self._rebuild_adaptive_sl_trigger_pattern_rows()

        return section

    def _add_trade_block_field(self):
        """Add a new trade block time entry field"""
        # Create new block with default values
        new_block = {
            'start_hour': tk.StringVar(value="14"),
            'start_min': tk.StringVar(value="29"),
            'end_hour': tk.StringVar(value="14"),
            'end_min': tk.StringVar(value="55")
        }
        self.ft_trade_blocks.append(new_block)
        
        # Refresh UI to show new block
        self._refresh_trade_blocks_ui()

    def _remove_trade_block_field(self, block_index):
        """Remove a trade block field by index"""
        if 0 <= block_index < len(self.ft_trade_blocks):
            self.ft_trade_blocks.pop(block_index)
            self._refresh_trade_blocks_ui()

    def _refresh_trade_blocks_ui(self):
        """Refresh the trade blocks UI display"""
        # Clear existing widgets
        if not hasattr(self, 'trade_blocks_container'):
            return

        for widget in self.trade_blocks_container.winfo_children():
            widget.destroy()
        
        # If no blocks, show placeholder
        if not self.ft_trade_blocks:
            placeholder = ttk.Label(self.trade_blocks_container, 
                                   text="No active blocks. Click 'Add Trade Block' to create one.",
                                   foreground="gray", font=('TkDefaultFont', 9, 'italic'))
            placeholder.grid(row=0, column=0, sticky="w", padx=5, pady=5)
            return
        
        # Create UI for each block
        for idx, block in enumerate(self.ft_trade_blocks):
            block_frame = ttk.Frame(self.trade_blocks_container)
            block_frame.grid(row=idx, column=0, sticky="ew", padx=8, pady=5)
            
            # Block number label
            ttk.Label(block_frame, text=f"Block {idx + 1}:", font=('TkDefaultFont', 9, 'bold')).pack(side='left', padx=(0, 10))
            
            # Start time
            ttk.Label(block_frame, text="Start:").pack(side='left', padx=4)
            ttk.Entry(block_frame, textvariable=block['start_hour'], width=3).pack(side='left', padx=1)
            ttk.Label(block_frame, text=":").pack(side='left')
            ttk.Entry(block_frame, textvariable=block['start_min'], width=3).pack(side='left', padx=1)
            
            # End time
            ttk.Label(block_frame, text="End:").pack(side='left', padx=(10, 4))
            ttk.Entry(block_frame, textvariable=block['end_hour'], width=3).pack(side='left', padx=1)
            ttk.Label(block_frame, text=":").pack(side='left')
            ttk.Entry(block_frame, textvariable=block['end_min'], width=3).pack(side='left', padx=1)
            
            # Remove button
            ttk.Button(block_frame, text="❌", width=3, 
                       command=lambda i=idx: self._remove_trade_block_field(i)).pack(side='left', padx=(15, 0))

    def _validate_nested_config(self, config):
        """Validate the nested configuration structure"""
        required_sections = ['strategy', 'risk', 'capital', 'instrument', 'session']
        for section in required_sections:
            if section not in config:
                raise ValueError(f"Missing required configuration section: {section}")
        logger.info("Configuration validation passed")

    def _merge_user_preferences_into_runtime_config(self):
        """Load and merge user preferences into runtime_config BEFORE widget initialization"""
        prefs_file = "user_preferences.json"
        if os.path.exists(prefs_file):
            try:
                with open(prefs_file, 'r') as f:
                    content = f.read().strip()
                    if not content:
                        logger.warning(f"Empty preferences file: {prefs_file}")
                        return
                    user_prefs = json.loads(content)

                # Merge standard sections
                for section, params in user_prefs.items():
                    if section in self.runtime_config and isinstance(params, dict):
                        self.runtime_config[section].update(params)

                # Explicitly restore trigger state if present
                risk_prefs = user_prefs.get('risk', {})
                trigger_keys = [
                    'trigger_pattern_families',
                    'bsl_trigger_patterns',
                    'pae_trigger_patterns',
                    'adaptive_stop_loss_trigger_patterns'
                ]
                saved_triggers = {k: risk_prefs[k] for k in trigger_keys if k in risk_prefs}
                if saved_triggers:
                    self.runtime_config['risk'].update(saved_triggers)
                    logger.info("✅ Trigger pattern preferences merged into runtime config")

                logger.info(f"User preferences merged into runtime config from {prefs_file}")
            except Exception:
                logger.exception("Failed to merge user preferences into runtime config")

    def _bind_checkbox_color(self, checkbutton, variable):
        """
        Bind dynamic color changes to a checkbox based on its variable state.
        Checked (True) -> Green ('Enabled.TCheckbutton')
        Unchecked (False) -> Red ('Disabled.TCheckbutton')
        """
        def update_color(*args):
            if variable.get():
                checkbutton.configure(style='Enabled.TCheckbutton')
            else:
                checkbutton.configure(style='Disabled.TCheckbutton')
        
        # Initial state
        update_color()
        
        # Trace changes
        variable.trace('w', update_color)

    def _initialize_variables_from_runtime_config(self):
        """Initialize GUI variables systematically from runtime_config."""
        # Most tkinter variables are already initialized in _initialize_all_variables().
        # Modular trigger pattern structures need explicit restoration because they are
        # list/dict-backed GUI state plus dynamic row editors.
        try:
            risk_cfg = self.runtime_config.get('risk', {})
            self._restore_modular_trigger_state_from_risk_config(risk_cfg)
            logger.info("Modular trigger pattern state restored from runtime_config")
        except Exception:
            logger.exception("Failed to initialize modular trigger pattern state from runtime_config")

    def _on_paper_start(self) -> None:
        """
        Paper Test start handler.

        Reuses the existing forward-test entry point so behaviour matches the
        original Forward Test tab, including serial simulation and the
        configuration review dialog.
        """
        # Delegate to the original forward-test runner
        return self.ftrunforwardtest()

    def _create_gui_framework(self):
        self.notebook = ttk.Notebook(self)
        
        # 1. STRATEGY TAB (Formerly Forward Test)
        # Aliased to self.ft_tab so legacy code finds it
        self.tab_strategy = ttk.Frame(self.notebook)
        self.ft_tab = self.tab_strategy 
        self.notebook.add(self.tab_strategy, text=" ♟️ Strategy ")
        self._build_strategy_tab()

        # 2. PAPER TEST TAB (Default - Sim/Local)
        self.tab_paper = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_paper, text=" 📝 Paper Test ")
        self._build_paper_tab()
        
        # 3. LIVE CLOUD TRADING TAB (Restricted)
        self.tab_live = ttk.Frame(self.notebook, style='Live.TFrame')
        self.notebook.add(self.tab_live, text=" ☁️ Live Cloud Trading ")
        self._build_live_tab()
        
        # 4. MONITOR TAB
        # Defined as self.monitor_tab because _build_monitor_tab expects it
        self.monitor_tab = ttk.Frame(self.notebook)
        self.tab_monitor = self.monitor_tab # Alias for new code
        self.notebook.add(self.monitor_tab, text=" 📊 Monitor ")
        self._build_monitor_tab()

        # 5. LOGS TAB (Fixes 'AttributeError: has no attribute log_tab')
        self.log_tab = ttk.Frame(self.notebook)
        self.notebook.add(self.log_tab, text=" 📜 Logs ")
        # Note: _build_log_tab() is called separately in __init__, 
        # so we just need to create the frame here.

        # Set Paper Test as Hard Default
        self.notebook.select(self.tab_paper)
        self.notebook.pack(expand=1, fill="both", pady=(0, 15))

    def _build_symbol_management_frame(self, parent, context="paper"):
        """
        Creates Symbol Management UI exactly as it was in the original Forward Test Tab.
        """
        style_prefix = "Live." if context == "live" else ""
        
        # We need a unified row tracker since the original used grid
        row = 0

        # Create the main container frame without a label frame first, to match original style exactly
        # or use LabelFrame if preferred. We'll use the original grid approach inside 'frame'
        frame = ttk.Frame(parent, style=f'{style_prefix}TFrame')
        frame.pack(fill='x', pady=5, padx=5)
        if context == "paper":
            frame.columnconfigure(0, weight=1)
        
        # === SYMBOL MANAGEMENT SECTION ===
        ttk.Label(frame, text="🔗 Symbol Management", style=f'{style_prefix}SectionHeader.TLabel').grid(row=row, column=0, columnspan=2, sticky="w", pady=(12, 8))
        row += 1

        # Authentication Status
        ttk.Label(frame, text="SmartAPI: Auto (saved session) | Paper mode if no session", style=f'{style_prefix}Info.TLabel').grid(row=row, column=0, columnspan=2, sticky="w", padx=8, pady=5)
        row += 1

        # Cache and Exchange in one row
        cache_frame = ttk.Frame(frame, style=f'{style_prefix}TFrame')
        cache_frame.grid(row=row, column=0, columnspan=2, sticky="ew", padx=8, pady=5)
        cache_frame.columnconfigure(1, weight=1)
        
        ttk.Button(
            cache_frame,
            text=(
                "Update Live Scrip Master"
                if context == "live"
                else "Update Paper Scrip Master"
            ),
            command=self._live_refresh_cache if context == "live" else self._ft_refresh_cache,
        ).grid(row=0, column=0, sticky="w")
        
        # Tab-specific cache status
        if context == "live":
            if not hasattr(self, 'live_cache_status'): self.live_cache_status = tk.StringVar(value="Laptop Scrip Master not loaded")
            ttk.Label(cache_frame, textvariable=self.live_cache_status, style=f'{style_prefix}Note.TLabel').grid(row=0, column=1, sticky="w", padx=10)
        else:
            if not hasattr(self, 'ft_cache_status'): self.ft_cache_status = tk.StringVar(value="Laptop Scrip Master not loaded")
            ttk.Label(cache_frame, textvariable=self.ft_cache_status, style=f'{style_prefix}Note.TLabel').grid(row=0, column=1, sticky="w", padx=10)
        row += 1

        # Instrument Type Selection (new primary selector)
        instrument_frame = ttk.LabelFrame(frame, text="Instrument Selection", style=f'{style_prefix}TLabelframe')
        instrument_frame.grid(row=row, column=0, columnspan=2, sticky="ew", padx=5, pady=5)
        instrument_frame.columnconfigure(1, weight=1)

        ttk.Label(instrument_frame, text="Instrument:", style=f'{style_prefix}TLabel').grid(row=0, column=0, sticky="e", padx=8, pady=5)
        # Organize instruments by type for better UI
        organized_instruments = {
            "Index Options": ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"],
            "Stock Options": ["RELIANCE", "HDFCBANK", "ICICIBANK", "INFY", "TCS", "SBIN", "LT", "WIPRO", "MARUTI", "BHARTIARTL"],
            "Index Futures": ["NIFTYFUT", "BANKNIFTYFUT"],
            "Stock Futures": ["RELIANCEFUT"],
            "Cash Market": ["NIFTY_CASH", "BANKNIFTY_CASH", "RELIANCE_CASH", "HDFCBANK_CASH"]
        }
        
        # Flatten for dropdown but keep order
        instrument_values = []
        for category, instruments in organized_instruments.items():
            instrument_values.extend(instruments)
        
        if not hasattr(self, 'ft_instrument_type'): self.ft_instrument_type = tk.StringVar(value="NIFTY")
            
        instrument_combo = ttk.Combobox(instrument_frame, textvariable=self.ft_instrument_type, 
                                       values=instrument_values, width=16, state='readonly')
        instrument_combo.grid(row=0, column=1, sticky="w", padx=8, pady=5)
        instrument_combo.bind("<<ComboboxSelected>>", self._ft_on_instrument_change)

        ttk.Label(instrument_frame, text="Feed:", style=f'{style_prefix}TLabel').grid(row=0, column=2, sticky="e", padx=(8, 5), pady=5)
        feed_types = ["LTP", "Quote", "SnapQuote"]
        if not hasattr(self, 'ft_feed_type'): self.ft_feed_type = tk.StringVar()
        ttk.Combobox(instrument_frame, textvariable=self.ft_feed_type, values=feed_types, width=10, state='readonly').grid(row=0, column=3, sticky="w", padx=(4, 8), pady=5)

        # Display instrument info (lot size, exchange, type)
        info_frame = ttk.Frame(instrument_frame, style=f'{style_prefix}TFrame')
        info_frame.grid(row=1, column=0, columnspan=4, sticky="ew", padx=8, pady=5)
        
        ttk.Label(info_frame, text="Lot Size:", style=f'{style_prefix}TLabel').grid(row=0, column=0, sticky="e", padx=5)
        if not hasattr(self, 'ft_lot_size'): self.ft_lot_size = tk.StringVar()
        ttk.Entry(info_frame, textvariable=self.ft_lot_size, width=8, state="readonly").grid(row=0, column=1, padx=4)
        
        ttk.Label(info_frame, text="Exchange:", style=f'{style_prefix}TLabel').grid(row=0, column=2, sticky="e", padx=(15,5))
        exchanges = ["NSE_FO", "NSE_CM", "BSE_CM", "BSE_FO"]
        if not hasattr(self, 'ft_exchange'): self.ft_exchange = tk.StringVar(value="NFO")
        ttk.Combobox(info_frame, textvariable=self.ft_exchange, values=exchanges, width=10, state='readonly').grid(row=0, column=3, padx=4)
        
        row += 1

        # Symbol selection (compact version - for specific symbol within instrument type)
        symbol_frame = ttk.LabelFrame(frame, text="Specific Symbol Selection", style=f'{style_prefix}TLabelframe')
        symbol_frame.grid(row=row, column=0, columnspan=2, sticky="ew", padx=5, pady=5)
        symbol_frame.columnconfigure(1, weight=1)
        if context == "live":
            symbol_frame.columnconfigure(3, weight=1)

        ttk.Label(symbol_frame, text="Symbol:", style=f'{style_prefix}TLabel').grid(row=0, column=0, sticky="e", padx=8, pady=5)
        
        # Tab-specific symbol entry and load logic
        if context == "live":
            if not hasattr(self, 'live_symbol'): self.live_symbol = tk.StringVar()
            self.live_symbol_entry = ttk.Entry(symbol_frame, textvariable=self.live_symbol, width=25)
            self.live_symbol_entry.grid(row=0, column=1, sticky="ew", padx=8, pady=5)
            ttk.Button(symbol_frame, text="Load", command=self._live_load_symbols).grid(row=0, column=2, padx=8, pady=5)
            token_var = self.live_token
            update_callback = self._live_update_symbol_details
            
            # Token field (compact, read-only)
            ttk.Label(symbol_frame, text="Token:", style=f'{style_prefix}TLabel').grid(row=1, column=0, sticky="e", padx=8, pady=5)
            ttk.Entry(symbol_frame, textvariable=token_var, width=15, state="readonly").grid(row=1, column=1, sticky="w", padx=8, pady=5)

            # Compact symbols listbox (moved to the right)
            self.live_symbols_listbox = tk.Listbox(symbol_frame, width=30, height=3)
            self.live_symbols_listbox.grid(row=0, column=3, rowspan=2, sticky="nsew", padx=8, pady=5)
            self.live_symbols_listbox.bind("<<ListboxSelect>>", update_callback)
        else: # paper
            if not hasattr(self, 'ft_symbol'): self.ft_symbol = tk.StringVar()
            self.ft_symbol_entry = ttk.Entry(symbol_frame, textvariable=self.ft_symbol, width=25)
            self.ft_symbol_entry.grid(row=0, column=1, sticky="ew", padx=8, pady=5)
            ttk.Button(symbol_frame, text="Load", command=self._ft_load_symbols).grid(row=0, column=2, padx=8, pady=5)
            token_var = self.ft_token
            update_callback = self._ft_update_symbol_details

            # Token field (compact, read-only)
            ttk.Label(symbol_frame, text="Token:", style=f'{style_prefix}TLabel').grid(row=2, column=0, sticky="e", padx=8, pady=5)
            if not hasattr(self, 'ft_token'): self.ft_token = tk.StringVar()
            ttk.Entry(symbol_frame, textvariable=token_var, width=15, state="readonly").grid(row=2, column=1, sticky="w", padx=8, pady=5)

            # Keep the Paper symbol list below the Load controls to save width.
            self.ft_symbols_listbox = tk.Listbox(symbol_frame, width=30, height=3)
            self.ft_symbols_listbox.grid(row=1, column=0, columnspan=3, sticky="ew", padx=8, pady=5)
            self.ft_symbols_listbox.bind("<<ListboxSelect>>", update_callback)
        
        row += 1

        return frame

    def _build_strategy_tab(self):
        """Tab 1: Strategy Parameters Only"""
        frame = self.tab_strategy
        
        # Scrolling Canvas
        canvas = tk.Canvas(frame, highlightthickness=0)
        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=canvas.yview)
        scrollable_frame = ttk.Frame(canvas)
        
        scrollable_frame.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        # Enable mouse scroll for the Strategy tab canvas
        def _on_mousewheel(event):
            """Scroll canvas on Windows using event.delta."""
            try:
                canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
            except Exception:
                pass

        canvas.bind('<MouseWheel>', _on_mousewheel)
        scrollable_frame.bind_all('<MouseWheel>', _on_mousewheel)

        center_frame = ttk.Frame(scrollable_frame)
        center_frame.pack(fill='both', expand=True, padx=50, pady=20)
        
        ttk.Label(center_frame, text="Strategy & Risk Configuration", font=('Segoe UI', 16, 'bold', 'underline')).pack(pady=(0,20))
        
        # Inner frame to hold the grid so it doesn't conflict with the packed label
        grid_frame = ttk.Frame(center_frame)
        grid_frame.pack(fill='both', expand=True)

        # Reuse existing parameter builder
        self._build_ft_right_column(grid_frame) 

    def _ft_toggle_simulation_mode(self):
        """Toggle file simulation mode logic if needed."""
        if hasattr(self, 'ft_use_file_simulation') and hasattr(self, 'entry_data_file'):
            if self.ft_use_file_simulation.get():
                self.entry_data_file.config(state='normal')
            else:
                self.entry_data_file.config(state='disabled')
        pass

    def _browse_file(self):
        """Browse for a file and set the path to the entry widget."""
        file_path = filedialog.askopenfilename(
            title="Select Tick Data File",
            filetypes=(("CSV files", "*.csv"), ("All files", "*.*"))
        )
        if file_path:
            self.ft_data_file_path.set(file_path)

    def _ft_browse_data_file(self):
        """Browse for Forward Test simulation data file"""
        file = filedialog.askopenfilename(
            title="Select Data File for Simulation",
            filetypes=[
                ("CSV files", "*.csv"),
                ("LOG files", "*.log"), 
                ("All files", "*.*")
            ]
        )
        if file:
            self.ft_data_file_path.set(file)
            logger.info(f"Selected simulation data file: {file}")

    def _ft_browse_serial_folder(self):
        """Browse and select folder containing CSV files for serial simulation."""
        folder = filedialog.askdirectory(
            title="Select folder containing CSV files for serial simulation",
            initialdir=r"C:\Users\user\Desktop\BotResults"
        )
        if folder:
            self.ft_serial_folder.set(folder)
            logging.getLogger(__name__).info(f"Serial simulation folder selected: {folder}")

    def _build_simulation_controls_frame(self, parent):
        """
        Creates the COMPLETE Simulation Controls using ORIGINAL Bindings.
        Strictly follows the implementation from the previous version.
        """
        container = ttk.Frame(parent)
        container.pack(fill='both', expand=True, padx=10, pady=5)
        
        # ==================================================
        # The selector is shared by both file modes. The two Standard variables
        # stay untouched while their checkboxes show the required F38-B values.
        policy_row = ttk.Frame(container)
        policy_row.pack(fill="x", padx=10, pady=(0, 4))
        ttk.Label(policy_row, text="File policy").pack(side="left")
        selector = ttk.Combobox(
            policy_row, textvariable=self.ft_file_policy, width=10,
            values=(STANDARD_FILE_POLICY, F38_B_POLICY["name"]), state="disabled")
        selector.pack(side="left", padx=5)
        ttk.Label(policy_row, text="F38-B reserve (INR)").pack(side="left")
        reserve = ttk.Entry(policy_row, textvariable=self.ft_f38_reserve, width=10)
        reserve.pack(side="left", padx=5)
        protection = ttk.Checkbutton(
            container, text="Enforce APPLE 1D + 2C vetoes (file simulations only)",
            variable=self.ft_file_apple_protection,
        )
        protection.pack(anchor="w", padx=10, pady=(0, 5))
        self._bind_checkbox_color(protection, self.ft_file_apple_protection)
        required = tk.BooleanVar(value=True)

        def update_policy(*_):
            file_mode = self.ft_use_file_simulation.get() or self.ft_serial_enabled.get()
            selector.configure(state="readonly" if file_mode else "disabled")
            if not file_mode and self.ft_file_policy.get() != STANDARD_FILE_POLICY:
                self.ft_file_policy.set(STANDARD_FILE_POLICY)
            is_f38 = self.ft_file_policy.get() != STANDARD_FILE_POLICY
            reserve.configure(state="normal" if is_f38 else "disabled")
            for widget, original in ((protection, self.ft_file_apple_protection),
                                     (getattr(self, "ft_zone_button", None), self.ft_zone_sizing)):
                if widget is not None:
                    widget.configure(variable=required if is_f38 else original,
                                     state="disabled" if is_f38 else "normal")
            protection.configure(style="Enabled.TCheckbutton" if is_f38 or
                                 self.ft_file_apple_protection.get() else "Disabled.TCheckbutton")
            if hasattr(self, "btn_paper_start"):
                self.btn_paper_start.configure(text="START F38-B" if is_f38 else "START PAPER TEST")

        for variable in (self.ft_file_policy, self.ft_use_file_simulation, self.ft_serial_enabled):
            variable.trace_add("write", update_policy)
        update_policy()

        # 1. DATA SIMULATION SECTION
        # ==================================================
        sim_group = ttk.LabelFrame(container, text=" Data Simulation (Single File) ", style='TLabelframe')
        sim_group.pack(fill='x', pady=(0, 5))
        
        # Checkbox
        cb_sim = ttk.Checkbutton(sim_group, text="Use File Simulation (Backtest Mode)", 
                                variable=self.ft_use_file_simulation,
                                command=self._ft_toggle_simulation_mode)
        cb_sim.pack(anchor='w', padx=10, pady=2)
        self._bind_checkbox_color(cb_sim, self.ft_use_file_simulation)
        
        # File Selection Row
        file_row = ttk.Frame(sim_group)
        file_row.pack(fill='x', padx=25, pady=2)
        file_row.columnconfigure(1, weight=1)
        
        ttk.Label(file_row, text="Tick Data File:").grid(row=0, column=0, sticky='w')
        
        # Bind to ft_data_file_path to fix missing reference
        self.entry_data_file = ttk.Entry(file_row, textvariable=self.ft_data_file_path, width=1)
        self.entry_data_file.grid(row=0, column=1, sticky='ew', padx=5)
        
        ttk.Button(file_row, text="Browse...", command=self._ft_browse_data_file).grid(row=0, column=2)
        
        # Custom Simulation Name
        sim_name_row = ttk.Frame(sim_group)
        sim_name_row.pack(fill='x', padx=25, pady=2)
        sim_name_row.columnconfigure(1, weight=1)
        ttk.Label(sim_name_row, text="Custom Filename:").grid(row=0, column=0, sticky='w')
        ttk.Entry(sim_name_row, textvariable=self.ft_data_sim_filename, width=1).grid(row=0, column=1, sticky='ew', padx=5)
        ttk.Label(sim_name_row, text="(optional, .xlsx added automatically)", font=('TkDefaultFont', 8), foreground='gray').grid(row=1, column=1, sticky='w', padx=5)

        # ==================================================
        # 2. SERIAL SIMULATION SECTION
        # ==================================================
        serial_group = ttk.LabelFrame(container, text=" Serial Simulation (Batch Processing) ", style='TLabelframe')
        serial_group.pack(fill='x')
        
        # Checkbox
        cb_serial = ttk.Checkbutton(serial_group, text="Enable Serial Simulation", 
                                   variable=self.ft_serial_enabled)
        cb_serial.pack(anchor='w', padx=10, pady=2)
        self._bind_checkbox_color(cb_serial, self.ft_serial_enabled)
        
        # Folder Selection Row
        folder_row = ttk.Frame(serial_group)
        folder_row.pack(fill='x', padx=25, pady=2)
        folder_row.columnconfigure(1, weight=1)
        
        ttk.Label(folder_row, text="Folder with CSV Files:").grid(row=0, column=0, sticky='w')
        
        entry_folder = ttk.Entry(folder_row, textvariable=self.ft_serial_folder, width=1)
        entry_folder.grid(row=0, column=1, sticky='ew', padx=5)
        
        ttk.Button(folder_row, text="Browse Folder", command=self._ft_browse_serial_folder, width=14).grid(row=0, column=2, padx=(4, 0))

        # Phase Name and Max Files Row
        config_row = ttk.Frame(serial_group)
        config_row.pack(fill='x', padx=25, pady=2)
        config_row.columnconfigure(1, weight=1)
        
        ttk.Label(config_row, text="Phase Name:").grid(row=0, column=0, sticky='w')
        ttk.Entry(config_row, textvariable=self.ft_serial_phase_name, width=1).grid(row=0, column=1, sticky='ew', padx=5)
        
        ttk.Label(config_row, text="Max Files:").grid(row=0, column=2, padx=(15, 0))
        ttk.Entry(config_row, textvariable=self.ft_serial_max_files, width=8).grid(row=0, column=3, padx=5)
        ttk.Label(config_row, text="(blank = all)", foreground="gray", font=("TkDefaultFont", 8)).grid(row=1, column=3)

        # Results Filename Row
        custom_serial_row = ttk.Frame(serial_group)
        custom_serial_row.pack(fill='x', padx=25, pady=2)
        custom_serial_row.columnconfigure(1, weight=1)
        ttk.Label(custom_serial_row, text="Results Filename:").grid(row=0, column=0, sticky='w')
        ttk.Entry(custom_serial_row, textvariable=self.ft_serial_filename, width=1).grid(row=0, column=1, sticky='ew', padx=5)
        ttk.Label(custom_serial_row, text="(optional, .xlsx added)", foreground="gray", font=("TkDefaultFont", 8)).grid(row=1, column=1, sticky='w', padx=5)
        
        # Logs Checkbox
        # CSV-only output (lightweight)
        cb_csv_only = ttk.Checkbutton(
    serial_group,
        text="CSV‑only output (lightweight, no Excel)",
        variable=self.ft_serial_csv_only
)
        cb_csv_only.pack(anchor='w', padx=25, pady=2)
        self._bind_checkbox_color(cb_csv_only, self.ft_serial_csv_only)

        return container

    def _build_paper_tab(self):
        """Tab 2: Paper Test (Split Layout: Symbols Left | Sim Right)"""
        frame = self.tab_paper
        
        # Main Split Container
        split_frame = ttk.Frame(frame)
        split_frame.pack(fill='both', expand=True, padx=5, pady=5)
        
        # Configure Grid Weights
        split_frame.columnconfigure(0, weight=1, uniform="paper_columns")
        split_frame.columnconfigure(1, weight=1, uniform="paper_columns")
        
        # --- LEFT COLUMN: SYMBOL MANAGEMENT ---
        left_col = ttk.Frame(split_frame)
        left_col.grid(row=0, column=0, sticky='nsew', padx=5)
        
        self._build_symbol_management_frame(left_col, context="paper")
        
        # --- RIGHT COLUMN: FULL SIMULATION CONTROLS ---
        right_col = ttk.Frame(split_frame)
        right_col.grid(row=0, column=1, sticky='nsew', padx=5)
        
        self._build_simulation_controls_frame(right_col)
        
        # --- BOTTOM SECTION: EXECUTION ---
        # We place the Start Button at the bottom, spanning both columns
        btn_frame = ttk.Frame(frame)
        btn_frame.pack(fill="x", pady=5, padx=50)
        paper_action_frame = ttk.Frame(btn_frame)
        paper_action_frame.pack(fill="x")

        self.btn_cloud_paper_start = ttk.Button(
            paper_action_frame,
            text="START CLOUD PAPER",
            command=self.start_cloud_paper,
            style="RunBacktest.TButton",
        )
        self.btn_cloud_paper_start.pack(
            side="left",
            fill="x",
            expand=True,
            padx=(0, 5),
            ipady=10,
        )
        self.btn_paper_exit = ttk.Button(
            paper_action_frame,
            text="EXIT PAPER SESSION",
            command=self._on_paper_exit,
            state="disabled",
        )
        self.btn_paper_exit.pack(
            side="left",
            fill="x",
            expand=True,
            padx=(5, 0),
            ipady=10,
        )

        self.btn_paper_start = ttk.Button(
            paper_action_frame,
            text="START PAPER TEST",
            command=self._on_paper_start,
            style="RunBacktest.TButton",
        )
        self.btn_paper_start.pack(
            side="left",
            fill="x",
            expand=True,
            padx=(5, 0),
            ipady=10,
        )

        ttk.Label(
            btn_frame,
            text=(
                "START PAPER TEST runs locally; START CLOUD PAPER uses the "
                "EC2 STREAM_PAPER service."
            ),
            foreground="green",
            font=("Segoe UI", 10),
        ).pack(pady=5)

        self.btn_cloud_reports_download = ttk.Button(
            btn_frame,
            text="DOWNLOAD CLOUD REPORTS",
            command=self.download_cloud_reports,
        )
        self.btn_cloud_reports_download.pack(
            fill="x",
            pady=(5, 0),
            ipady=6,
        )

        ttk.Label(
            btn_frame,
            text="Downloads finalized EC2 reports and logs without starting a session.",
            foreground="blue",
            font=("Segoe UI", 10, "bold"),
        ).pack(pady=(4, 0))

        self.daily_risk_label = self._build_daily_risk_controls(btn_frame)
        self.after(500, self._refresh_daily_risk_display)

    def _build_daily_risk_controls(self, parent):
        risk_frame = ttk.Frame(parent)
        risk_frame.pack(fill="x", pady=8)
        label = ttk.Label(risk_frame, text="Daily risk: waiting for session", wraplength=900)
        label.pack(fill="x", pady=4)
        ttk.Button(risk_frame, text="Authorize Additional Allowance",
                   command=self._authorize_daily_risk).pack(side="left", padx=5)
        ttk.Button(risk_frame, text="Acknowledge Recovery",
                   command=self._acknowledge_daily_recovery).pack(side="left", padx=5)
        return label

    def _build_live_tab(self):
        """Tab 3: Live Cloud Trading"""
        frame = self.tab_live
        
        header = ttk.Label(frame, text=" LIVE CLOUD ENVIRONMENT ", font=('Segoe UI', 18, 'bold'), style='Live.TLabel', foreground="red")
        header.pack(pady=20)
        
        # 1. Symbol Management (Live Context - Independent)
        self._build_symbol_management_frame(frame, context="live")
        
        # 2. Safety Interlock
        gate_frame = ttk.LabelFrame(frame, text=" Safety Interlocks ", style='Live.TLabelframe')
        gate_frame.pack(fill='x', padx=5, pady=20)
        
        self.live_trading_enabled_var = tk.BooleanVar(value=False)
        
        cb_enable = ttk.Checkbutton(gate_frame, text="ARM SYSTEM FOR LIVE TRADING", 
                                  variable=self.live_trading_enabled_var,
                                  command=self._toggle_live_button)
        cb_enable.pack(anchor='center', pady=15)
        
        ttk.Label(gate_frame, text="Cloud live execution is locked. Rehearsal uses broker reads with order writes disabled.", 
                 style='Live.TLabel', foreground="red").pack(pady=(0,15))
        
        # 3. Live start/exit controls (start is initially disabled)
        live_action_frame = ttk.Frame(gate_frame, style="Live.TFrame")
        live_action_frame.pack(fill="x", padx=50, pady=10)
        self.btn_live_start = ttk.Button(
            live_action_frame,
            text="START CLOUD LIVE",
            command=lambda: self._trigger_execution("LIVE"),
            state="disabled",
        )
        self.btn_live_start.pack(
            side="left",
            fill="x",
            expand=True,
            padx=(0, 5),
            ipady=10,
        )
        self.btn_live_rehearsal = ttk.Button(
            live_action_frame, text="START LIVE REHEARSAL",
            command=lambda: self._trigger_execution("LIVE_REHEARSAL"),
        )
        self.btn_live_rehearsal.pack(side="left", fill="x", expand=True, padx=5, ipady=10)
        self.btn_live_exit = ttk.Button(
            live_action_frame,
            text="EXIT LIVE SESSION",
            command=self._on_live_exit,
            state="disabled",
        )
        self.btn_live_exit.pack(
            side="left",
            fill="x",
            expand=True,
            padx=(5, 0),
            ipady=10,
        )

        self.live_daily_risk_label = self._build_daily_risk_controls(gate_frame)

    def _toggle_live_button(self):
        self._set_session_control_state()

    def _set_session_control_state(self) -> None:
        """Keep start/exit controls aligned with the one active session."""
        trader = getattr(self, "active_trader", None)
        serial_active = bool(getattr(self, "_serial_simulation_active", False))
        cloud_paper_active = bool(getattr(self, "cloud_paper_active", False))
        scrip_master_refresh_active = bool(
            getattr(self, "_local_cache_refresh_active", False)
        )
        is_active = (trader is not None or serial_active or cloud_paper_active
                     or getattr(self, "_live_rehearsal_starting", False))
        profile = (
            trader.config["run_profile"]
            if trader is not None
            else (
                RunProfile.FILE_PAPER.value
                if serial_active
                else RunProfile.STREAM_PAPER.value
                if cloud_paper_active
                else None
            )
        )
        paper_profiles = {
            RunProfile.FILE_PAPER.value,
            RunProfile.STREAM_PAPER.value,
        }

        if hasattr(self, "btn_paper_start"):
            self.btn_paper_start.configure(
                state="disabled" if is_active else "normal"
            )
        if hasattr(self, "btn_cloud_paper_start"):
            self.btn_cloud_paper_start.configure(
                state=(
                    "disabled"
                    if is_active or scrip_master_refresh_active
                    else "normal"
                )
            )
        if hasattr(self, "btn_paper_exit"):
            self.btn_paper_exit.configure(
                state="normal" if profile in paper_profiles else "disabled"
            )
        if hasattr(self, "btn_live_start"):
            live_armed = bool(
                hasattr(self, "live_trading_enabled_var")
                and self.live_trading_enabled_var.get()
            )
            self.btn_live_start.configure(
                state="normal" if live_armed and not is_active else "disabled"
            )
        if hasattr(self, "btn_live_rehearsal"):
            self.btn_live_rehearsal.configure(
                state="disabled" if is_active or scrip_master_refresh_active else "normal")
        if hasattr(self, "btn_live_exit"):
            self.btn_live_exit.configure(
                text=("STOP LIVE REHEARSAL" if getattr(trader, "is_live_rehearsal", False) is True
                      else "EXIT LIVE SESSION"),
                state=(
                    "normal"
                    if profile == RunProfile.STREAM_LIVE.value
                    else "disabled"
                )
            )

    def _on_paper_exit(self) -> None:
        if getattr(self, "cloud_paper_active", False):
            if not messagebox.askyesno(
                "Confirm Cloud Paper Exit",
                "Request a graceful stop from the EC2 paper-trading service?",
                icon="warning",
            ):
                return
            try:
                response = requests.post(f"{CLOUD_URL}/stop", timeout=10)
                if response.status_code != 200:
                    messagebox.showerror(
                        "Cloud Stop Error",
                        f"EC2 refused the stop request: {response.text}",
                    )
                    return
                self._update_ft_result_box(
                    "Cloud paper stop requested; waiting for finalization.\n",
                    "live",
                )
            except Exception as exc:
                messagebox.showerror(
                    "Cloud Stop Error",
                    f"Could not reach the EC2 paper service:\n{exc}",
                )
            return
        if getattr(self, "_serial_simulation_active", False):
            if not messagebox.askyesno(
                "Confirm Paper Exit",
                "Stop the serial simulation after the current file completes?",
                icon="warning",
            ):
                return
            self._serial_stop_event.set()
            self._update_ft_status(
                connection="Disconnecting...",
                trading="Stopping after current file...",
            )
            self._update_ft_result_box(
                "Manual Paper Session Exit requested; finishing the current file.\n",
                "live",
            )
            return
        self._request_active_session_exit(
            expected_profiles={
                RunProfile.FILE_PAPER.value,
                RunProfile.STREAM_PAPER.value,
            }
        )

    def _on_live_exit(self) -> None:
        self._request_active_session_exit(
            expected_profiles={RunProfile.STREAM_LIVE.value}
        )

    def _trigger_execution(self, mode):
        """
        Unified Start Logic with Pre-Flight Checks.
        Modes are PAPER, LIVE and LIVE_REHEARSAL.
        """
        if (getattr(self, "active_trader", None) is not None
                or getattr(self, "_live_rehearsal_starting", False)
                or getattr(self, "_serial_simulation_active", False)
                or getattr(self, "cloud_paper_active", False)):
            messagebox.showerror("Error", "A session is already running! Stop it first.")
            return

        rehearsal = mode == "LIVE_REHEARSAL"
        live = rehearsal or mode == "LIVE"
        if live:
            if self.ft_use_file_simulation.get():
                messagebox.showerror(
                    "Invalid Live Data Source",
                    "Live launch cannot use a selected file.",
                )
                return
            if not rehearsal and not messagebox.askyesno(
                "Update Scrip Master",
                "Update Scrip Master",
                icon="warning",
            ):
                return
            selected_profile = RunProfile.STREAM_LIVE
        else:
            selected_profile = (
                RunProfile.FILE_PAPER
                if self.ft_use_file_simulation.get()
                else RunProfile.STREAM_PAPER
            )

        try:
            config = self._ft_build_config_from_gui(selected_profile=selected_profile)
        except (KeyError, OSError, TypeError, ValueError) as error:
            messagebox.showerror("Session Configuration", str(error))
            return
        if not config:
            return
            
        # 2. PRE-FLIGHT CHECK (The Safety Step)
        if live:
            # A. Switch to Strategy Tab so user sees config
            self.notebook.select(self.tab_strategy)
            self.update_idletasks()
            
            # B. Show Summary Dialog (This is your existing Pre-Flight Summary)
            if not self._show_config_review_dialog(config):
                # User Cancelled -> Go back to Live Tab
                self.notebook.select(self.tab_live)
                return
                
            # C. Final Confirmation
            symbol = config["instrument"]["symbol"]
            confirmation = (
                f"Rehearse {symbol} with Angel One account and market data?\n\n"
                "Order writes are disabled. If a usable session is unavailable, "
                "the GUI may sign in and affect another session using this app."
                if rehearsal else f"Initialize locked STREAM_LIVE runtime for {symbol}?"
            )
            if not messagebox.askyesno("FINAL CONFIRMATION", confirmation):
                self.notebook.select(self.tab_live)
                return

        try:
            if rehearsal:
                self._live_rehearsal_starting = True
                self._set_session_control_state()
            else:
                components = build_runtime_components(config, PRODUCTION_FACTORIES)
                self.active_trader = LiveTrader(config, components)

            def run_triggered_session():
                trader = self.active_trader
                try:
                    if rehearsal:
                        from myQuant.live.rehearsal import build_live_rehearsal

                        trader = build_live_rehearsal(config)
                        self.active_trader = trader
                        self.after(0, self._update_ft_result_box,
                                   "Live rehearsal starting. Angel One order writes are disabled.\n", "live")
                    self.after(0, self._set_session_control_state)
                    trader.start()
                except Exception as exc:
                    logger.exception("Trading session failed: %s", exc)
                    self.after(
                        0,
                        lambda error=exc: messagebox.showerror(
                            "Runtime Error",
                            str(error),
                        ),
                    )
                finally:
                    self.after(
                        0,
                        lambda: self._on_trading_session_finished(trader),
                    )

            self.active_thread = threading.Thread(
                target=run_triggered_session,
                daemon=True,
            )
            self.active_thread.start()
        except Exception as e:
            self._live_rehearsal_starting = False
            self.active_trader = None
            self.active_thread = None
            self._set_session_control_state()
            messagebox.showerror("Runtime Error", str(e))

    def _build_optional_indicators_group(self, parent):
        """Optional indicators with toggle functionality: HTF, RSI, Bollinger Bands, Stochastic, ATR"""
        # Find next available row
        used_rows = [int(child.grid_info()['row']) for child in parent.grid_slaves() if child.grid_info()]
        row_start = max(used_rows) + 1 if used_rows else 0
        
        # Optional indicators group header with checkbox
        header_frame = ttk.Frame(parent)
        header_frame.grid(row=row_start, column=0, columnspan=6, sticky='ew', pady=(10,5))
        header_frame.columnconfigure(1, weight=1)
        
        # Checkbox to toggle optional indicators visibility
        self.optional_indicators_checkbox = ttk.Checkbutton(
            header_frame, 
            text="🔧 OPTIONAL INDICATORS", 
            variable=self.bt_show_optional_indicators,
            style='GroupHeader.TCheckbutton',
            command=self._toggle_optional_indicators_visibility
        )
        self.optional_indicators_checkbox.grid(row=0, column=0, sticky='w')
        
        # Container for optional indicators (initially visible if checkbox is checked)
        self.optional_indicators_frame = ttk.Frame(parent)
        self.optional_indicators_frame.grid(row=row_start + 1, column=0, columnspan=6, sticky='ew', padx=5)
        self.optional_indicators_frame.columnconfigure(0, weight=1)
        
        # RSI Filter with parameters
        row = 0
        rsi_section = CollapsibleFrame(self.optional_indicators_frame, "RSI Filter", collapsed=not self.bt_use_rsi_filter.get())
        rsi_section.grid(row=row, column=0, columnspan=6, sticky='ew', padx=0, pady=5)
        rsi_frame = rsi_section.get_content_frame()
        rsi_frame.columnconfigure((1,3,5), weight=1)
        
        # Connect CollapsibleFrame toggle to indicator enable/disable
        rsi_section.toggle_btn.configure(command=lambda: self._sync_collapsible_with_indicator('rsi_filter', rsi_section))
        
        # RSI Parameters - use enabled style if initially checked
        initial_style = 'Enabled.TLabel' if self.bt_use_rsi_filter.get() else 'Parameter.TLabel'
        ttk.Label(rsi_frame, text="Period:", style=initial_style).grid(row=0, column=0, sticky='e', padx=(0,5))
        self.rsi_length_entry = ttk.Entry(rsi_frame, textvariable=self.bt_rsi_length, width=6, style='Standard.TEntry')
        self.rsi_length_entry.grid(row=0, column=1, sticky='w', padx=(0,10))
        
        ttk.Label(rsi_frame, text="Oversold:", style=initial_style).grid(row=0, column=2, sticky='e', padx=(0,5))
        self.rsi_oversold_entry = ttk.Entry(rsi_frame, textvariable=self.bt_rsi_oversold, width=6, style='Standard.TEntry')
        self.rsi_oversold_entry.grid(row=0, column=3, sticky='w', padx=(0,10))
        
        ttk.Label(rsi_frame, text="Overbought:", style=initial_style).grid(row=0, column=4, sticky='e', padx=(0,5))
        self.rsi_overbought_entry = ttk.Entry(rsi_frame, textvariable=self.bt_rsi_overbought, width=6, style='Standard.TEntry')
        self.rsi_overbought_entry.grid(row=0, column=5, sticky='w')
        
        # Store section reference for collapsing
        self.rsi_filter_section = rsi_section
        
        # HTF Trend Filter with parameters
        row += 1
        htf_section = CollapsibleFrame(self.optional_indicators_frame, "Higher Timeframe Trend", collapsed=not self.bt_use_htf_trend.get())
        htf_section.grid(row=row, column=0, columnspan=6, sticky='ew', padx=0, pady=5)
        htf_frame = htf_section.get_content_frame()
        htf_frame.columnconfigure((1,3), weight=1)
        
        # Connect CollapsibleFrame toggle to indicator enable/disable
        htf_section.toggle_btn.configure(command=lambda: self._sync_collapsible_with_indicator('htf_trend', htf_section))
        
        # HTF Parameters - use enabled style if initially checked
        initial_style = 'Enabled.TLabel' if self.bt_use_htf_trend.get() else 'Parameter.TLabel'
        ttk.Label(htf_frame, text="HTF Period:", style=initial_style).grid(row=0, column=0, sticky='e', padx=(0,5))
        self.htf_period_entry = ttk.Entry(htf_frame, textvariable=self.bt_htf_period, width=8, style='Standard.TEntry')
        self.htf_period_entry.grid(row=0, column=1, sticky='w')
        
        # Store section reference for collapsing
        self.htf_trend_section = htf_section
        
        # Bollinger Bands (placeholder - parameters would be added here)
        row += 1
        bb_section = CollapsibleFrame(self.optional_indicators_frame, "Bollinger Bands", collapsed=not self.bt_use_bollinger_bands.get())
        bb_section.grid(row=row, column=0, columnspan=6, sticky='ew', padx=0, pady=5)
        bb_frame = bb_section.get_content_frame()
        
        # Connect CollapsibleFrame toggle to indicator enable/disable
        bb_section.toggle_btn.configure(command=lambda: self._sync_collapsible_with_indicator('bollinger_bands', bb_section))
        
        # BB message - use enabled style if initially checked
        initial_style = 'Enabled.TLabel' if self.bt_use_bollinger_bands.get() else 'Parameter.TLabel'
        ttk.Label(bb_frame, text="Bollinger Bands parameters (to be implemented)", 
                 style=initial_style, foreground='grey').grid(row=0, column=0, sticky='w', pady=5)
        
        # Store section reference for collapsing
        self.bollinger_bands_section = bb_section
        
        # Stochastic (placeholder)
        row += 1
        stoch_section = CollapsibleFrame(self.optional_indicators_frame, "Stochastic", collapsed=not self.bt_use_stochastic.get())
        stoch_section.grid(row=row, column=0, columnspan=6, sticky='ew', padx=0, pady=5)
        stoch_frame = stoch_section.get_content_frame()
        
        # Connect CollapsibleFrame toggle to indicator enable/disable
        stoch_section.toggle_btn.configure(command=lambda: self._sync_collapsible_with_indicator('stochastic', stoch_section))
        
        # Stochastic message - use enabled style if initially checked
        initial_style = 'Enabled.TLabel' if self.bt_use_stochastic.get() else 'Parameter.TLabel'
        ttk.Label(stoch_frame, text="Stochastic parameters (to be implemented)", 
                 style=initial_style, foreground='grey').grid(row=0, column=0, sticky='w', pady=5)
        
        # Store section reference for collapsing
        self.stochastic_section = stoch_section
        
        # ATR (placeholder)
        row += 1
        atr_section = CollapsibleFrame(self.optional_indicators_frame, "Average True Range", collapsed=not self.bt_use_atr.get())
        atr_section.grid(row=row, column=0, columnspan=6, sticky='ew', padx=0, pady=5)
        atr_frame = atr_section.get_content_frame()
        
        # Connect CollapsibleFrame toggle to indicator enable/disable
        atr_section.toggle_btn.configure(command=lambda: self._sync_collapsible_with_indicator('atr', atr_section))
        
        # ATR message - use enabled style if initially checked
        initial_style = 'Enabled.TLabel' if self.bt_use_atr.get() else 'Parameter.TLabel'
        ttk.Label(atr_frame, text="ATR parameters (to be implemented)", 
                 style=initial_style, foreground='grey').grid(row=0, column=0, sticky='w', pady=5)
        
        # Store section reference for collapsing
        self.atr_section = atr_section
        
        # Set initial visibility based on checkbox state
        self._toggle_optional_indicators_visibility()

        # Market Regime Detection section (as a standard LabelFrame)
        regime_frame = ttk.LabelFrame(parent, text="Market Regime Detection")
        regime_frame.grid(row=row_start + 2, column=0, columnspan=6, sticky='ew', padx=5, pady=(18, 10))

        # Enable/Disable Checkbox
        ttk.Checkbutton(regime_frame, text="Enable Market Regime Detection",
                        variable=self.bt_regime_detection_enabled).grid(row=0, column=0, columnspan=3, sticky='w', padx=5, pady=5)

        # Regime detection info
        ttk.Label(regime_frame, text="Automatically detects market regime (TRENDING/CHOPPY/TRANSITION) and adjusts strategy parameters",
                  foreground='grey').grid(row=1, column=0, columnspan=3, sticky='w', padx=8, pady=5)
        ttk.Label(regime_frame, text="Thresholds: VR > 1.8 = TRENDING, VR < 1.0 = CHOPPY, else TRANSITION",
                  foreground='grey').grid(row=2, column=0, columnspan=3, sticky='w', padx=8, pady=5)
        
        # VR Period Duration (time window)
        regime_row = 3
        ttk.Label(regime_frame, text="VR Period Duration (seconds):").grid(row=regime_row, column=0, sticky='w', padx=8, pady=5)
        vr_period_entry = ttk.Entry(regime_frame, textvariable=self.bt_vr_period_duration_seconds, width=10)
        vr_period_entry.grid(row=regime_row, column=1, sticky='w', padx=8, pady=5)
        ttk.Label(regime_frame, text="(Default: 300 = 5 minutes)", foreground='grey').grid(row=regime_row, column=2, sticky='w', padx=8, pady=5)
        
        # Use Previous Session Data
        regime_row += 1
        ttk.Checkbutton(regime_frame, text="Use Previous Session Data for VR Calculation",
                        variable=self.bt_vr_use_previous_session).grid(row=regime_row, column=0, columnspan=3, sticky='w', padx=8, pady=5)

    def _toggle_optional_indicators_visibility(self):
        """Toggle the visibility of optional indicators based on checkbox state"""
        if self.bt_show_optional_indicators.get():
            self.optional_indicators_frame.grid()
        else:
            self.optional_indicators_frame.grid_remove()


    def _build_instrument_section(self, parent):
        """Instrument and capital settings - collapsible"""  
        section = CollapsibleFrame(
            parent,
            "Instrument, Dummy Capital & Risk",
            collapsed=False,
        )
        content = section.get_content_frame()
        content.columnconfigure(1, weight=1)
        content.columnconfigure(3, weight=1)
        
        # Instrument and capital settings
        settings = [
            ("Symbol:", self.bt_symbol, 15, False),
            ("Exchange:", self.bt_exchange, 10, False),  
            ("Lot Size:", self.bt_lot_size, 8, True),  # Read-only (from SSOT)
            ("Dummy Capital:", self.bt_dummy_capital, 15, False),
            (
                "Risk per Trade (%; 0 = off):",
                self.bt_risk_per_trade_percent,
                8,
                False,
            ),
        ]
        
        for i, (label, var, width, readonly) in enumerate(settings):
            row, col_pair = divmod(i, 2)
            base_col = col_pair * 2
            ttk.Label(content, text=label).grid(row=row, column=base_col, sticky='e', padx=8, pady=5)
            state = "readonly" if readonly else "normal"
            ttk.Entry(content, textvariable=var, width=width, state=state).grid(row=row, column=base_col+1, sticky='w', padx=(0,15), pady=2)
        
        section.pack(fill='x', pady=(0,10))

    def _build_session_section(self, parent):
        """Session timing - collapsible"""
        section = CollapsibleFrame(parent, "Session Settings", collapsed=True)
        content = section.get_content_frame()
        
        # Time settings
        time_frame = ttk.Frame(content)
        time_frame.pack(fill='x', pady=5)
        
        ttk.Label(time_frame, text="Start:").grid(row=0, column=0, sticky='e', padx=5)
        ttk.Entry(time_frame, textvariable=self.bt_session_start_hour, width=4).grid(row=0, column=1, padx=4)
        ttk.Label(time_frame, text=":").grid(row=0, column=2)
        ttk.Entry(time_frame, textvariable=self.bt_session_start_min, width=4).grid(row=0, column=3, padx=4)
        
        ttk.Label(time_frame, text="End:").grid(row=0, column=4, sticky='e', padx=(15,5))
        ttk.Entry(time_frame, textvariable=self.bt_session_end_hour, width=4).grid(row=0, column=5, padx=4)
        ttk.Label(time_frame, text=":").grid(row=0, column=6)
        ttk.Entry(time_frame, textvariable=self.bt_session_end_min, width=4).grid(row=0, column=7, padx=4)
        
        ttk.Checkbutton(content, text="Intraday Trading", variable=self.bt_is_intraday).pack(anchor='w', pady=(10,0))
        
        section.pack(fill='x', pady=(0,10))

    def _build_results_section(self, parent):
        """Results display - always visible"""
        section = CollapsibleFrame(parent, "Backtest Results", collapsed=True)
        content = section.get_content_frame()
        
        # Results text box
        self.bt_result_box = tk.Text(content, height=15, state='disabled', wrap='word', font=('Consolas', 14))
        results_scroll = ttk.Scrollbar(content, orient="vertical", command=self.bt_result_box.yview)
        self.bt_result_box.configure(yscrollcommand=results_scroll.set)
        
        self.bt_result_box.pack(side='left', fill='both', expand=True)
        results_scroll.pack(side='right', fill='y')
        
        section.pack(fill='both', expand=True, pady=(0,10))

    def _create_ui_styles(self):
        """Create comprehensive standardized styles for all UI elements"""
        style = ttk.Style()
        
        # === FONT STANDARDS ===
        # Main title: 12pt bold (section headers)
        # Subheading: 10pt bold (group headers, indicator names) 
        # Body text: 9pt normal (labels, descriptions)
        # Input fields: 9pt normal (entries, consistent with labels)
        # Small text: 8pt normal (notes, hints)

        # LIVE TRADING STYLES (Purple Warning Theme)
        PURPLE_BG = "#E6E6FA" # Lavender
        style.configure('Live.TFrame', background=PURPLE_BG)
        style.configure('Live.TLabel', background=PURPLE_BG, foreground="black")
        style.configure('Live.TLabelframe', background=PURPLE_BG, foreground="purple")
        style.configure('Live.TLabelframe.Label', background=PURPLE_BG, foreground="purple", font=('Segoe UI', 12, 'bold'))

        
        # === SECTION HEADERS ===
        style.configure('SectionHeader.TLabel', 
                       font=('Segoe UI',15, 'bold', 'underline'), 
                       foreground='darkblue')
        
        style.configure('SectionHeader.TCheckbutton', 
                       font=('Segoe UI', 14, 'bold', 'underline'), 
                       foreground='darkblue')
        
        # === GROUP HEADERS ===  
        style.configure('GroupHeader.TLabel', 
                       font=('Segoe UI', 15, 'bold', 'underline'), 
                       foreground='darkblue')
        
        # === GROUP HEADER CHECKBUTTONS ===
        style.configure('GroupHeader.TCheckbutton', 
                       font=('Segoe UI', 15, 'bold', 'underline'), 
                       foreground='darkblue')
        
        # === LABELFRAME HEADERS ===
        style.configure('TLabelframe.Label', 
                       font=('Segoe UI', 17, 'bold', 'underline'), 
                       foreground='darkblue')
        
        # === INDICATOR LABELS ===
        style.configure('Indicator.TLabel', 
                       font=('Segoe UI', 15, 'bold'), 
                       foreground='#1a5f7a')
        
        # === STANDARD LABELS ===
        style.configure('Standard.TLabel', 
                       font=('Segoe UI', 16), 
                       foreground='brown')
        
        # === PARAMETER LABELS ===
        style.configure('Parameter.TLabel', 
                       font=('Segoe UI', 16), 
                       foreground='#333333')
        
        # === INPUT ENTRIES ===
        style.configure('Standard.TEntry', 
                       font=('Segoe UI', 16))
        
        # === BUTTONS ===
        style.configure('Standard.TButton', 
                       font=('Segoe UI', 16))
        
        # === RUN BACKTEST BUTTON ===
        style.configure('RunBacktest.TButton', 
                       font=('Segoe UI', 18, 'bold'))  # Double size button (9*2=18)
        
        # === CHECKBUTTONS ===
        style.configure('Standard.TCheckbutton', 
                       font=('Segoe UI', 16))
        
        # === NOTEBOOK TABS ===
        style.configure('TNotebook.Tab', 
                       font=('Segoe UI', 18, 'bold'))  # Double size tabs (9*2=18)
        
        # === COLLAPSIBLE FRAME HEADERS ===
        style.configure('CollapsibleHeader.TCheckbutton', 
                       font=('Segoe UI', 16, 'bold', 'underline'),
                       foreground='red')
        
        # === ENABLED/ACTIVE STATES (LIGHTER GREEN) ===
        style.configure('Enabled.TCheckbutton', 
                       font=('Segoe UI', 16, 'bold', 'underline' ),
                       foreground='#4CAF50')  # Even lighter green for enabled functionality
        
        style.configure('Enabled.TLabel', 
                       font=('Segoe UI', 14, 'bold'),
                       foreground='green')  # Even lighter green for enabled parameter labels
        
        style.configure('EnabledGroup.TLabel', 
                       font=('Segoe UI', 15, 'bold'),
                       foreground='darkblue')  # Even lighter green for enabled group headers
        
        # === SMALL TEXT/NOTES ===
        style.configure('Note.TLabel', 
                       font=('Segoe UI', 14), 
                       foreground='#666666')
        
        # === SEPARATORS/GRID LINES ===
        style.configure('Separator.TSeparator', 
                       background='#CCCCCC',
                       borderwidth=1,
                       relief='solid')
        
        style.configure('SectionSeparator.TFrame', 
                       background='#CCCCCC',
                       relief='solid',
                       borderwidth=1)
        
        # === INFO TEXT ===
        style.configure('Info.TLabel', 
                       font=('Segoe UI', 15), 
                       foreground='#0066cc')
        
        # === DISABLED ELEMENTS ===
        style.configure('Disabled.TLabel', 
                       font=('Segoe UI', 16), 
                       foreground='#999999')
        
        style.configure('Disabled.TEntry', 
                       font=('Segoe UI', 14),
                       fieldbackground='lightgray')
        
        style.configure('Disabled.TCheckbutton', 
                       font=('Segoe UI', 14, 'bold', 'underline'),
                       foreground='red')  # Red to indicate disabled/off state

    def _add_section_separator(self, parent, pady=12):
        """Add a visual separator line between sections"""
        separator = ttk.Separator(parent, orient='horizontal', style='Separator.TSeparator')
        separator.pack(fill='x', pady=pady, padx=40)
        return separator
    
    def _add_grid_separator(self, parent, row, column=0, columnspan=2, pady=(10,10)):
        """Add a visual separator line in a grid-based layout"""
        separator = ttk.Separator(parent, orient='horizontal', style='Separator.TSeparator')
        separator.grid(row=row, column=column, columnspan=columnspan, sticky='ew', pady=pady, padx=40)
        return separator
    
    def _add_grid_frame(self, parent, pady=(10,10)):
        """Add a frame with grid-like borders for section separation"""
        grid_frame = ttk.Frame(parent, style='SectionSeparator.TFrame', height=2)
        grid_frame.pack(fill='x', pady=pady, padx=10)
        return grid_frame

    def _sync_collapsible_with_regime_detection(self, section):
        """Sync regime detection CollapsibleFrame state with enable variable"""
        is_checked = section.toggle_var.get()
        self.bt_regime_detection_enabled.set(is_checked)
        
        # Update label styles based on enabled state
        for widget in section.get_content_frame().winfo_children():
            if isinstance(widget, ttk.Label):
                if is_checked:
                    widget.configure(style='Enabled.TLabel')
                else:
                    widget.configure(style='Parameter.TLabel')
    
    def _sync_collapsible_with_indicator(self, group_name, section):
        """Sync CollapsibleFrame state with indicator enable/disable variable and colors"""
        # Get the appropriate variable name
        if group_name == 'consecutive_green':
            var_name = 'bt_use_consecutive_green'
        elif group_name == 'control_base_sl':
            var_name = 'bt_control_base_sl_enabled'
        elif group_name in ['stop_loss', 'take_profit']:
            var_name = f'bt_use_{group_name}'
        elif group_name == 'trail_stop':
            var_name = 'bt_use_trail_stop'
        else:
            var_name = f'bt_use_{group_name}'
        
        # Get the checkbox variable
        checkbox_var = getattr(self, var_name)
        
        # Sync the checkbox variable with the CollapsibleFrame state
        # When section is expanded (toggle_var = True), indicator should be enabled
        # When section is collapsed (toggle_var = False), indicator should be disabled
        checkbox_var.set(section.toggle_var.get())
        
        # Call the original toggle_content to handle the expand/collapse AND color changes
        section.toggle_content()
        
        # Additional visual feedback: Update any group headers if they exist
        self._update_group_header_colors(group_name, section.toggle_var.get())
    
    def _update_group_header_colors(self, group_name, is_enabled):
        """Update group header colors based on enabled state"""
        try:
            # Find and update group headers related to this functionality
            group_headers = {
                'ema_crossover': '� INDICATORS',
                'macd': '� INDICATORS', 
                'vwap': '📊 INDICATORS',
                'consecutive_green': '📊 INDICATORS',
                'rsi_filter': '🔧 OPTIONAL INDICATORS',
                'htf_trend': '🔧 OPTIONAL INDICATORS',
                'bollinger_bands': '� OPTIONAL INDICATORS',
                'stochastic': '� OPTIONAL INDICATORS',
                'atr': '🔧 OPTIONAL INDICATORS'
            }
            
            if group_name in group_headers:
                header_text = group_headers[group_name]
                style = 'EnabledGroup.TLabel' if is_enabled else 'GroupHeader.TLabel'
                
                # Find the header widget and update its style
                # This is a best-effort update for visual consistency
                self._find_and_update_header_style(header_text, style)
                
        except Exception:
            # Visual feedback is nice-to-have, don't break functionality if it fails
            pass
    
    def _find_and_update_header_style(self, header_text, style):
        """Find header widget by text and update its style"""
        try:
            # This is a helper method to find specific header labels
            # Implementation can be enhanced as needed for specific cases
            pass
        except Exception:
            pass

    def _create_action_buttons(self, parent):
        """Action buttons at top of interface"""
        button_frame = ttk.Frame(parent)
        button_frame.grid(row=0, column=0, columnspan=2, sticky='ew', pady=(12, 15))
        
    def _build_monitor_tab(self):
        """Build the dedicated monitoring tab for forward test visual feedback"""
        frame = self.monitor_tab
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)
        
        # Header with status info
        header_frame = ttk.Frame(frame)
        header_frame.grid(row=0, column=0, sticky="ew", padx=10, pady=12)
        header_frame.columnconfigure(1, weight=1)
        
        ttk.Label(header_frame, text="🚀 Forward Test - Live Monitor", style='SectionHeader.TLabel').grid(row=0, column=0, sticky="w")
        
        # Status summary in header
        status_summary = ttk.Frame(header_frame)
        status_summary.grid(row=0, column=1, sticky="e")
        
        ttk.Label(status_summary, text="Status:").grid(row=0, column=0, padx=5)
        self.monitor_trading_status = tk.StringVar(value="⏸️ Stopped")
        ttk.Label(status_summary, textvariable=self.monitor_trading_status, style='Enabled.TLabel').grid(row=0, column=1, padx=5)
        
        ttk.Label(status_summary, text="P&L:").grid(row=0, column=2, padx=(15,5))
        self.monitor_pnl_status = tk.StringVar(value="0.00") 
        self.monitor_pnl_label = ttk.Label(status_summary, textvariable=self.monitor_pnl_status)
        self.monitor_pnl_label.grid(row=0, column=3, padx=5)

        # Main monitoring content with tabs
        monitor_notebook = ttk.Notebook(frame)
        monitor_notebook.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0,10))
        
        # Live Updates Tab
        live_frame = ttk.Frame(monitor_notebook)
        monitor_notebook.add(live_frame, text="📊 Live Updates")
        
        live_frame.columnconfigure(0, weight=1)
        live_frame.rowconfigure(0, weight=1)
        
        # Create the text boxes for monitoring (shared with popup window)
        if not hasattr(self, 'ft_result_box'):
            self.ft_result_box = tk.Text(live_frame, height=25, state='disabled', wrap='word', font=('Consolas', 14))
        
        ft_results_scroll = ttk.Scrollbar(live_frame, orient="vertical", command=self.ft_result_box.yview)
        self.ft_result_box.configure(yscrollcommand=ft_results_scroll.set)
        
        self.ft_result_box.grid(row=0, column=0, sticky='nsew', padx=(0,2))
        ft_results_scroll.grid(row=0, column=1, sticky='ns')

        # Signals Tab
        signals_frame = ttk.Frame(monitor_notebook)
        monitor_notebook.add(signals_frame, text="🎯 Trading Signals")
        
        signals_frame.columnconfigure(0, weight=1)
        signals_frame.rowconfigure(0, weight=1)
        
        if not hasattr(self, 'ft_signals_box'):
            self.ft_signals_box = tk.Text(signals_frame, height=25, state='disabled', wrap='word', font=('Consolas', 14))
        
        signals_scroll = ttk.Scrollbar(signals_frame, orient="vertical", command=self.ft_signals_box.yview)
        self.ft_signals_box.configure(yscrollcommand=signals_scroll.set)
        
        self.ft_signals_box.grid(row=0, column=0, sticky='nsew', padx=(0,2))
        signals_scroll.grid(row=0, column=1, sticky='ns')

        # Performance Tab
        perf_frame = ttk.Frame(monitor_notebook)
        monitor_notebook.add(perf_frame, text="📈 Performance")
        
        perf_frame.columnconfigure(0, weight=1)
        perf_frame.rowconfigure(0, weight=1)
        
        if not hasattr(self, 'ft_performance_box'):
            self.ft_performance_box = tk.Text(perf_frame, height=25, state='disabled', wrap='word', font=('Consolas', 14))
        
        perf_scroll = ttk.Scrollbar(perf_frame, orient="vertical", command=self.ft_performance_box.yview)
        self.ft_performance_box.configure(yscrollcommand=perf_scroll.set)
        
        self.ft_performance_box.grid(row=0, column=0, sticky='nsew', padx=(0,2))
        perf_scroll.grid(row=0, column=1, sticky='ns')

        # Status Details Tab
        status_frame = ttk.Frame(monitor_notebook)
        monitor_notebook.add(status_frame, text="📋 Status Details")
        
        status_frame.columnconfigure(0, weight=1)
        status_frame.rowconfigure(0, weight=1)
        
        # Detailed status display
        status_detail_frame = ttk.LabelFrame(status_frame, text="Detailed Trading Status")
        status_detail_frame.grid(row=0, column=0, sticky="nsew", padx=10, pady=12)
        status_detail_frame.columnconfigure(1, weight=1)
        
        # Connection details
        ttk.Label(status_detail_frame, text="Connection Status:", style='GroupHeader.TLabel').grid(row=0, column=0, columnspan=2, sticky="w", pady=(12, 15))
        
        ttk.Label(status_detail_frame, text="SmartAPI:").grid(row=1, column=0, sticky="w", padx=10)
        ttk.Label(status_detail_frame, textvariable=self.ft_connection_status).grid(row=1, column=1, sticky="w", padx=10)
        
        ttk.Label(status_detail_frame, text="Symbol:").grid(row=2, column=0, sticky="w", padx=10)
        ttk.Label(status_detail_frame, textvariable=self.ft_symbol).grid(row=2, column=1, sticky="w", padx=10)
        
        # Trading details  
        ttk.Label(status_detail_frame, text="Trading Details:", style='GroupHeader.TLabel').grid(row=3, column=0, columnspan=2, sticky="w", pady=(20, 15))
        
        ttk.Label(status_detail_frame, text="Current Price:").grid(row=4, column=0, sticky="w", padx=10)
        ttk.Label(status_detail_frame, textvariable=self.ft_current_price).grid(row=4, column=1, sticky="w", padx=10)
        
        ttk.Label(status_detail_frame, text="Position:").grid(row=5, column=0, sticky="w", padx=10)
        ttk.Label(status_detail_frame, textvariable=self.ft_position_status).grid(row=5, column=1, sticky="w", padx=10)
        
        ttk.Label(
            status_detail_frame,
            textvariable=self.ft_capital_label,
        ).grid(row=6, column=0, sticky="w", padx=10)
        ttk.Label(status_detail_frame, textvariable=self.ft_capital_display).grid(row=6, column=1, sticky="w", padx=10)
        
        ttk.Label(status_detail_frame, text="Trades Today:").grid(row=7, column=0, sticky="w", padx=10)
        ttk.Label(status_detail_frame, textvariable=self.ft_trades_today).grid(row=7, column=1, sticky="w", padx=10)
        
        ttk.Label(status_detail_frame, text="Ticks Processed:").grid(row=8, column=0, sticky="w", padx=10)
        ttk.Label(status_detail_frame, textvariable=self.ft_tick_count).grid(row=8, column=1, sticky="w", padx=10)

    def _build_log_tab(self):
        """Build the logging tab"""
        frame = self.log_tab
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        
        # Create control frame for buttons
        control_frame = ttk.Frame(frame)
        control_frame.grid(row=1, column=0, columnspan=2, sticky="ew", padx=5, pady=(0, 5))
        
        # Add clear button
        clear_btn = ttk.Button(control_frame, text="Clear Logs", command=self._clear_logs)
        clear_btn.pack(side="left", padx=(0, 10))
        
        # Add log level info
        ttk.Label(control_frame, text="Showing INFO level and above").pack(side="right")
        
        # Create scrolled text widget for logs
        self.log_text = tk.Text(frame, wrap="word", state="disabled", 
                               bg="white", fg="black", font=("Consolas", 13))
        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scrollbar.set)
        
        self.log_text.grid(row=0, column=0, sticky="nsew", padx=5, pady=5)
        scrollbar.grid(row=0, column=1, sticky="ns", pady=5)
        
        # Set up GUI log handler to display logs in this text widget
        self._setup_gui_logging()
        
        # Add initial message to show that logging is active
        self._append_initial_log_message()

    def _setup_gui_logging(self):
        """Set up GUI log handler to display logs in the text widget"""
        try:
            # Create and configure GUI log handler
            self.gui_log_handler = GuiLogHandler(self.log_text)
            
            # Set formatter to match other handlers
            formatter = MarketTimeFormatter(
                "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
            )
            self.gui_log_handler.setFormatter(formatter)
            
            # Set level to INFO to avoid too much debug noise in GUI
            self.gui_log_handler.setLevel(logging.INFO)
            
            # Add handler to root logger
            root_logger = logging.getLogger()
            root_logger.addHandler(self.gui_log_handler)
            
        except Exception as e:
            logger.error(f"Failed to setup GUI logging: {e}")
    
    def _append_initial_log_message(self):
        """Add initial message to log tab to show it's working"""
        try:
            self.log_text.configure(state="normal")
            init_msg = f"GUI Log initialized at {now().strftime('%Y-%m-%d %H:%M:%S')}"
            self.log_text.insert(tk.END, f"{init_msg}\n")
            self.log_text.insert(tk.END, "=" * 50 + "\n")
            self.log_text.configure(state="disabled")
            
            # Test log message to verify handler is working
            logger.info("GUI log display is now active")
            
        except Exception as e:
            logger.error(f"Failed to add initial log message: {e}")

    def _clear_logs(self):
        """Clear the log display in the GUI"""
        try:
            self.log_text.configure(state="normal")
            self.log_text.delete(1.0, tk.END)
            self.log_text.configure(state="disabled")
            
            # Add a cleared message
            self._append_initial_log_message()
            
        except Exception as e:
            logger.error(f"Failed to clear logs: {e}")

    def _get_gui_log_text(self):
        """Get all log text from the GUI Logs tab for Excel export"""
        try:
            # Get all text from the log widget
            log_text = self.log_text.get("1.0", "end-1c").strip()
            return log_text
        except Exception as e:
            logger.error(f"Failed to get GUI log text: {e}")
            return f"Error retrieving log text: {e}"

    def _ft_refresh_cache(self):
        """Refresh the laptop master used by Paper stream selection."""
        self._start_laptop_scrip_master_refresh(self.ft_cache_status)

    def _live_refresh_cache(self) -> None:
        """Refresh the same laptop master used by Live selection."""
        self._start_laptop_scrip_master_refresh(self.live_cache_status)

    def _start_laptop_scrip_master_refresh(
        self,
        status_var: tk.StringVar,
    ) -> None:
        """Start one non-blocking laptop refresh shared by both tabs."""
        if getattr(self, "_local_cache_refresh_active", False):
            return
        self._local_cache_refresh_active = True
        self._set_session_control_state()
        status_var.set("Refreshing laptop Scrip Master...")
        threading.Thread(
            target=self._laptop_scrip_master_refresh_worker,
            args=(status_var,),
            daemon=True,
        ).start()

    def _laptop_scrip_master_refresh_worker(
        self,
        status_var: tk.StringVar,
    ) -> None:
        try:
            contracts = refresh_symbol_cache()
            status = f"Laptop Scrip Master refreshed: {contracts:,} contracts"
            self.after(
                0,
                self._complete_laptop_cache_refresh,
                status_var,
                status,
                None,
            )
        except Exception as exc:
            logger.error("Laptop Scrip Master refresh failed: %s", exc)
            self.after(
                0,
                self._complete_laptop_cache_refresh,
                status_var,
                None,
                str(exc),
            )

    def _complete_laptop_cache_refresh(
        self,
        status_var: tk.StringVar,
        status: Optional[str],
        error: Optional[str],
    ) -> None:
        self._local_cache_refresh_active = False
        self._set_session_control_state()
        if error is not None:
            status_var.set(f"Laptop refresh failed: {error}")
            messagebox.showerror("Scrip Master", error)
            return
        status_var.set(status or "Laptop Scrip Master refreshed")

    def _ft_load_symbols(self):
        """Load and filter symbols based on user input"""
        try:
            symbol_filter = self.ft_symbol.get().strip().upper()
            if not symbol_filter:
                messagebox.showwarning("Input Required", "Please enter a symbol filter")
                return
                
            # Load symbol cache
            cache = load_symbol_cache()
            if not cache:
                messagebox.showerror("Cache Error", "Symbol cache not loaded. Please refresh cache first.")
                return
                
            # Filter symbols
            matching_symbols = [symbol for symbol in cache.keys() if symbol_filter in symbol]
            
            # Clear and populate listbox
            self.ft_symbols_listbox.delete(0, tk.END)
            for symbol in sorted(matching_symbols)[:100]:  # Limit to 100 results
                self.ft_symbols_listbox.insert(tk.END, symbol)
                
            self.ft_cache_status.set(f"Found {len(matching_symbols)} matches for '{symbol_filter}'")
            logger.info(f"Loaded {len(matching_symbols)} symbols matching '{symbol_filter}'")
            
        except Exception as e:
            self.ft_cache_status.set(f"Symbol loading failed: {e}")
            logger.error(f"Symbol loading failed: {e}")

    def _live_load_symbols(self):
        """Load and filter symbols based on user input for LIVE tab"""
        try:
            symbol_filter = self.live_symbol.get().strip().upper()
            if not symbol_filter:
                messagebox.showwarning("Input Required", "Please enter a symbol filter")
                return
            cache = load_symbol_cache()
            if not cache:
                messagebox.showerror("Cache Error", "Symbol cache not loaded. Please refresh cache first.")
                return
            matching_symbols = [symbol for symbol in cache.keys() if symbol_filter in symbol]
            self.live_symbols_listbox.delete(0, tk.END)
            for symbol in sorted(matching_symbols)[:100]:
                self.live_symbols_listbox.insert(tk.END, symbol)
            self.live_cache_status.set(f"Found {len(matching_symbols)} matches for '{symbol_filter}'")
            logger.info(f"Loaded {len(matching_symbols)} symbols matching '{symbol_filter}' for live tab")
        except Exception as e:
            self.live_cache_status.set(f"Symbol loading failed: {e}")
            logger.error(f"Live symbol loading failed: {e}")

    def _live_update_symbol_details(self, event):
        """Update symbol details when selection changes for LIVE tab"""
        try:
            selection = self.live_symbols_listbox.curselection()
            if not selection:
                return
            selected_symbol = self.live_symbols_listbox.get(selection[0])
            self.live_symbol.set(selected_symbol)
            self.live_token.set("")
            cache = load_symbol_cache()
            if cache and selected_symbol in cache:
                token = cache[selected_symbol]
                self.live_token.set(str(token))
                logger.info(f"Live selected symbol: {selected_symbol}, Token: {token}")
            else:
                logger.warning(f"Token not found for live symbol: {selected_symbol}")
        except Exception as e:
            logger.warning(f"Live symbol details update error: {e}")
            self.live_token.set("")

    def _ft_update_symbol_details(self, event):
        """Update symbol details when selection changes"""
        try:
            selection = self.ft_symbols_listbox.curselection()
            if not selection:
                return
                
            selected_symbol = self.ft_symbols_listbox.get(selection[0])
            self.ft_symbol.set(selected_symbol)
            
            # Clear token first
            self.ft_token.set("")
            
            # Load token information
            cache = load_symbol_cache()
            if cache and selected_symbol in cache:
                # cache[selected_symbol] is the token string directly (simple mapping)
                token = cache[selected_symbol]
                self.ft_token.set(str(token))
                logger.info(f"Selected symbol: {selected_symbol}, Token: {token}")
            else:
                logger.warning(f"Token not found for symbol: {selected_symbol}")
            
        except Exception as e:
            logger.warning(f"Symbol details update error: {e}")
            self.ft_token.set("")

    def _selected_paper_contract(self) -> tuple[str, str]:
        """Return the highlighted Paper contract resolved from the current cache."""
        selection = self.ft_symbols_listbox.curselection()
        if not selection:
            raise ValueError(
                "Select a contract from the Paper symbol list before starting"
            )

        symbol = str(self.ft_symbols_listbox.get(selection[0])).strip()
        cache = load_symbol_cache()
        token = str(cache.get(symbol, "")).strip() if cache else ""
        if not token:
            raise ValueError(
                "Selected Paper contract is not present in the current symbol cache; "
                "load the symbols and select it again"
            )

        # Keep the displayed values synchronized with the authoritative list row.
        self.ft_symbol.set(symbol)
        self.ft_token.set(token)
        return symbol, token

    def _ft_on_instrument_change(self, event=None):
        """Callback when instrument type is changed in dropdown"""
        try:
            selected_instrument = self.ft_instrument_type.get()
            if selected_instrument in self.instrument_mappings:
                instrument_info = self.instrument_mappings[selected_instrument]
                
                # Update lot size automatically - STRICT ACCESS (fail-fast if missing)
                if 'lot_size' not in instrument_info:
                    raise KeyError(f"lot_size not found for instrument '{selected_instrument}' in instrument_mappings SSOT")
                self.ft_lot_size.set(str(instrument_info['lot_size']))
                
                # Update exchange - STRICT ACCESS (fail-fast if missing)
                if 'exchange' not in instrument_info:
                    raise KeyError(f"exchange not found for instrument '{selected_instrument}' in instrument_mappings SSOT")
                new_exchange = instrument_info['exchange']
                if new_exchange != self.ft_exchange.get():
                    self.ft_exchange.set(new_exchange)
                
                # Store selected instrument info for configuration building
                self.ft_selected_instrument_info = instrument_info
                
                # Clear symbol and token since we changed instrument type
                self.ft_symbol.set("")
                self.ft_token.set("")
                
                # Update cache status
                self.ft_cache_status.set(f"Select instrument: {selected_instrument}")
                
                logger.info(f"Instrument changed to {selected_instrument}: lot_size={instrument_info.get('lot_size')}, exchange={new_exchange}")
                
        except Exception as e:
            logger.warning(f"Instrument change error: {e}")

    def _initialize_instrument_selection(self):
        """Initialize instrument selection with default values after GUI is built"""
        try:
            # Trigger the instrument change callback to set initial values
            self._ft_on_instrument_change()
            logger.info("Instrument selection initialized with default NIFTY settings")
        except Exception as e:
            logger.warning(f"Failed to initialize instrument selection: {e}")

    def _ft_build_config_from_gui(
        self,
        is_serial_override=False,
        selected_profile=None,
    ):
        """Build forward test specific configuration from GUI state - FRESH BUILD EVERY TIME"""
        logger.info("Building fresh configuration from current GUI state...")
        
        # 🚀 FRESH BUILD: Start with clean defaults, no caching
        file_selected = (
            self.ft_use_file_simulation.get() or is_serial_override
        )
        if selected_profile is None:
            # Paper is the safe default for every implicit configuration build.
            # STREAM_LIVE must be selected explicitly by the dedicated, armed
            # live execution path below.
            if file_selected:
                selected_profile = RunProfile.FILE_PAPER
            else:
                selected_profile = RunProfile.STREAM_PAPER

        if (
            selected_profile is RunProfile.STREAM_LIVE
            and file_selected
        ):
            raise ValueError(
                "STREAM_LIVE cannot launch while a file data source is selected"
            )

        config_dict = create_config_from_defaults(
            selected_profile, file_policy=self.ft_file_policy.get())
        is_f38 = "file_policy" in config_dict
        if selected_profile is RunProfile.STREAM_PAPER:
            config_dict["paper_one_hour_limit"] = self.ft_one_hour_paper.get()
        
        # 1. INSTRUMENT SELECTION (Primary - determines lot_size from SSOT)
        selected_instrument = self.ft_instrument_type.get()
        
        if selected_instrument not in self.instrument_mappings:
            raise KeyError(
                f"FATAL: Instrument '{selected_instrument}' not found in instrument_mappings SSOT. "
                f"Available: {list(self.instrument_mappings.keys())}"
            )
        
        instrument_info = self.instrument_mappings[selected_instrument]
        
        # Get metadata from SSOT - STRICT ACCESS
        required_params = ["lot_size", "tick_size", "exchange", "type"]
        for param in required_params:
            if param not in instrument_info:
                raise KeyError(
                    f"FATAL: {param} not found for instrument '{selected_instrument}' "
                    f"in instrument_mappings SSOT"
                )
        
        config_dict["instrument"]["lot_size"] = instrument_info["lot_size"]
        config_dict["instrument"]["tick_size"] = instrument_info["tick_size"]
        # Store instrument key (NIFTY, BANKNIFTY, etc.) not type (Index Options)
        config_dict["instrument"]["instrument_type"] = selected_instrument
        
        # 2. EXCHANGE/INSTRUMENT TYPE (Secondary - F&O vs Cash)
        config_dict["instrument"]["exchange"] = self.ft_exchange.get()
        
        # 3. SYMBOL SELECTION (Only required for live trading, not data simulation)
        is_file_simulation = self.ft_use_file_simulation.get()
        is_serial_simulation = self.ft_serial_enabled.get() or is_serial_override
        is_simulation_mode = is_file_simulation or is_serial_simulation

        if selected_profile is RunProfile.STREAM_LIVE:
            user_symbol = self.live_symbol.get().strip()
            user_token = self.live_token.get().strip()
        elif selected_profile is RunProfile.STREAM_PAPER and not is_simulation_mode:
            # STREAM_PAPER must use the highlighted Paper-list contract.  Resolve
            # its token from the freshly loaded cache so visual selection and
            # snapshot validation cannot diverge.
            try:
                user_symbol, user_token = self._selected_paper_contract()
            except ValueError as exc:
                messagebox.showerror("Paper Contract Selection", str(exc))
                return None
        else:
            user_symbol = self.ft_symbol.get().strip()
            user_token = self.ft_token.get().strip()
        
        # Only validate symbol/token for live trading (not data simulation or serial simulation)
        if not is_simulation_mode:
            # Live trading mode - require symbol and token
            if not user_symbol:
                raise ValueError("FATAL: Symbol must be selected from cache before starting live trading")
            if not user_token:
                raise ValueError("FATAL: Token must be available for selected symbol in live trading")
        else:
            # Data simulation or serial simulation - use placeholder values
            if not user_symbol:
                user_symbol = "DataFile"
            if not user_token:
                user_token = "0"
        
        # OPTIONAL: Validate symbol compatibility with selected instrument (LIVE TRADING ONLY)
        # This is a soft validation - ask user confirmation if mismatch detected
        if not is_simulation_mode and not user_symbol.startswith(selected_instrument):
            mismatch_msg = (
                f"Symbol Compatibility Warning\n\n"
                f"Selected Symbol: {user_symbol}\n"
                f"Selected Instrument: {selected_instrument}\n\n"
                f"The symbol '{user_symbol}' does not appear to match "
                f"the selected instrument '{selected_instrument}'.\n\n"
                f"This may result in incorrect lot size calculations or trading parameters.\n\n"
                f"Do you want to proceed anyway?"
            )
            
            user_choice = messagebox.askyesno(
                "Symbol Mismatch Warning", 
                mismatch_msg,
                icon='warning'
            )
            
            if not user_choice:
                logger.info(f"User cancelled live trading due to symbol mismatch: {user_symbol} vs {selected_instrument}")
                return None
            else:
                logger.warning(
                    f"User confirmed proceeding with mismatched symbol '{user_symbol}' "
                    f"for instrument '{selected_instrument}'"
                )
        
        config_dict["instrument"]["symbol"] = user_symbol
        config_dict["instrument"]["token"] = user_token
        if config_dict["data_source"]["kind"] == "BROKER_STREAM":
            try:
                contract_snapshot = build_contract_snapshot_from_cache(
                    symbol=user_symbol,
                    token=user_token,
                    exchange=config_dict["instrument"]["exchange"],
                    instrument_type=instrument_info["type"],
                    fallback_tick_size=float(instrument_info["tick_size"]),
                )
            except Exception as exc:
                logger.error("Contract snapshot creation failed: %s", exc)
                messagebox.showerror("Scrip Master", str(exc))
                return None
            config_dict["instrument"]["contract_snapshot"] = contract_snapshot
            config_dict["instrument"]["lot_size"] = contract_snapshot["lot_size"]
            config_dict["instrument"]["tick_size"] = contract_snapshot["tick_size"]
            # ConfigAccessor reads the selected instrument mapping. Bind that
            # mapping to the exact immutable contract for this session.
            selected_mapping = config_dict["instrument_mappings"][
                selected_instrument
            ]
            selected_mapping["lot_size"] = contract_snapshot["lot_size"]
            selected_mapping["tick_size"] = contract_snapshot["tick_size"]
        
        # Update strategy parameters from forward test GUI
        config_dict['strategy']['use_ema_crossover'] = self.ft_use_ema_crossover.get()
        config_dict['strategy']['use_macd'] = self.ft_use_macd.get()
        config_dict['strategy']['use_vwap'] = self.ft_use_vwap.get()
        config_dict['strategy']['use_rsi_filter'] = self.ft_use_rsi_filter.get()
        config_dict['strategy']['use_htf_trend'] = self.ft_use_htf_trend.get()
        config_dict['strategy']['use_bollinger_bands'] = self.ft_use_bollinger_bands.get()
        config_dict['strategy']['use_stochastic'] = self.ft_use_stochastic.get()
        config_dict['strategy']['use_atr'] = self.ft_use_atr.get()
        
        # Regime detection settings
        config_dict['regime_detection']['enabled'] = self.ft_regime_detection_enabled.get()
        config_dict['regime_detection']['vr_trending_threshold'] = float(self.ft_vr_trending_threshold.get())
        config_dict['regime_detection']['vr_choppy_threshold'] = float(self.ft_vr_choppy_threshold.get())
        # Forward test uses same VR parameters as backtest (from defaults)
        try:
            config_dict['regime_detection']['vr_period_duration_seconds'] = int(self.bt_vr_period_duration_seconds.get())
        except ValueError:
            raise ValueError("VR Period Duration must be a valid integer")
        config_dict['regime_detection']['vr_use_previous_session'] = self.bt_vr_use_previous_session.get()
        
        # Update dynamic regime filter from forward test GUI
        config_dict['risk']['dynamic_regime_filter_enabled'] = self.ft_dynamic_regime_filter_enabled.get()
        config_dict['risk']['dynamic_regime_choppy_threshold'] = float(self.ft_dynamic_regime_choppy_threshold.get())
        
        # Update strategy parameters from forward test GUI
        config_dict['strategy']['fast_ema'] = int(self.ft_fast_ema.get())
        config_dict['strategy']['slow_ema'] = int(self.ft_slow_ema.get())
        config_dict['strategy']['macd_fast'] = int(self.ft_macd_fast.get())
        config_dict['strategy']['macd_slow'] = int(self.ft_macd_slow.get())
        config_dict['strategy']['macd_signal'] = int(self.ft_macd_signal.get())
        config_dict['strategy']['rsi_length'] = int(self.ft_rsi_length.get())
        config_dict['strategy']['rsi_oversold'] = float(self.ft_rsi_oversold.get())
        config_dict['strategy']['rsi_overbought'] = float(self.ft_rsi_overbought.get())
        config_dict['strategy']['htf_period'] = int(self.ft_htf_period.get())
        config_dict['strategy']['consecutive_green_bars'] = int(self.ft_consecutive_green_bars.get())
        
        # Control Base SL parameters from forward test GUI
        config_dict['strategy']['control_base_sl_enabled'] = self.ft_control_base_sl_enabled.get()
        config_dict['strategy']['control_base_sl_green_ticks'] = int(self.ft_control_base_sl_green_ticks.get())
        
        # Update risk management from forward test GUI
        config_dict['risk']['base_sl_enabled'] = bool(self.ft_base_sl_enabled.get())
        config_dict['risk']['base_sl_points'] = float(self.ft_base_sl_points.get())
        config_dict['risk']['use_trail_stop'] = self.ft_use_trail_stop.get()
        if not is_f38:
            config_dict["risk"]["zone_sizing"]["enabled"] = self.ft_zone_sizing.get()
        config_dict["risk"]["zone_sizing"]["f32_observation"]["enabled"] = (
            selected_profile is not RunProfile.STREAM_LIVE and self.ft_observe_f32.get()
        )
        config_dict['risk']['trail_activation_points'] = float(self.ft_trail_activation.get()) if self.ft_use_trail_stop.get() else 0.0
        config_dict['risk']['trail_distance_points'] = float(self.ft_trail_distance.get()) if self.ft_use_trail_stop.get() else 0.0
        config_dict['risk']['risk_per_trade_percent'] = float(self.ft_risk_per_trade.get())
        
        # Update Price-Above-Exit Filter from forward test GUI
        config_dict['risk']['price_above_exit_filter_enabled'] = self.ft_price_above_exit_filter_enabled.get()
        config_dict['risk']['price_buffer_points'] = float(self.ft_price_buffer_points.get())
        config_dict['risk']['filter_duration_seconds'] = int(float(self.ft_filter_duration_seconds.get()))
        config_dict['risk']['price_above_exit_use_price_condition'] = self.ft_price_above_exit_use_price_condition.get()
        config_dict['risk']['price_above_exit_use_time_condition'] = self.ft_price_above_exit_use_time_condition.get()
        config_dict['risk']['price_above_exit_release_mode'] = self.ft_price_above_exit_release_mode.get().strip().lower()

        # Modular trigger patterns
        self._sync_trigger_pattern_models_from_ui("bsl")
        self._sync_trigger_pattern_models_from_ui("pae")
        self._sync_trigger_pattern_models_from_ui("reentry")
        self._sync_trigger_pattern_models_from_ui("adaptive_sl")
        config_dict['risk']['trigger_pattern_families'] = copy.deepcopy(self.ft_trigger_pattern_families)
        config_dict['risk']['bsl_trigger_patterns'] = copy.deepcopy(self.ft_bsl_trigger_patterns)
        config_dict['risk']['pae_trigger_patterns'] = copy.deepcopy(self.ft_pae_trigger_patterns)
        config_dict['risk']['reentry_trigger_patterns'] = copy.deepcopy(self.ft_reentry_trigger_patterns)
        config_dict['risk']['adaptive_stop_loss_enabled'] = self.ft_adaptive_stop_loss_enabled.get()
        config_dict['risk']['adaptive_stop_loss_default_points'] = float(self.ft_adaptive_stop_loss_default_points.get())
        config_dict['risk']['adaptive_stop_loss_trigger_patterns'] = copy.deepcopy(
            self.ft_adaptive_stop_loss_trigger_patterns
        )

        # MFP Filter
        config_dict['risk']['mfp_enabled'] = self.ft_mfp_enabled.get()
        config_dict['risk']['mfp_buffer_points'] = float(self.ft_mfp_buffer_points.get())
        config_dict['risk']['mfp_filter_duration_seconds'] = int(self.ft_mfp_filter_duration_seconds.get())

        # Direction Filter
        config_dict["risk"]["direction_filter_enabled"] = self.ft_direction_filter_enabled.get()
        config_dict['risk']['direction_filter_bucket_minutes'] = int(self.ft_direction_filter_bucket_minutes.get())
        config_dict['risk']['direction_filter_reference_type'] = self.ft_direction_filter_reference_type.get()


        # Update SL Regression from forward test GUI
        config_dict['risk']['sl_regression_enabled'] = self.ft_sl_regression_enabled.get()
        config_dict['risk']['max_base_sl'] = float(self.ft_max_base_sl.get())
        config_dict['risk']['min_base_sl'] = float(self.ft_min_base_sl.get())
        config_dict['risk']['sl_regression_step'] = float(self.ft_sl_regression_step.get())
        config_dict['risk']['sl_regression_window_minutes'] = int(self.ft_sl_regression_window_minutes.get())

        # Entry EMA Separation configuration
        config_dict['risk']['entry_ema_separation_enabled'] = self.ft_entry_ema_separation_enabled.get()
        config_dict['risk']['entry_ema_separation_threshold'] = float(self.ft_entry_ema_separation_threshold.get())
        config_dict['risk']['entry_ema_persistence_ticks'] = int(self.ft_entry_ema_persistence_ticks.get())

        # === MOMENTUM FILTER CONFIGURATION (Forward Test) ===

        try:
            # NEW: Separate entry/exit control flags
            config_dict['risk']['momentum_entry_filter_enabled'] = self.ft_momentum_entry_filter_enabled.get()
            config_dict['risk']['momentum_exit_filter_enabled'] = self.ft_momentum_exit_filter_enabled.get()
            
            # Entry filter parameters
            config_dict['risk']['momentum_entry_min_strength'] = float(self.ft_momentum_entry_min_strength.get())
            config_dict['risk']['momentum_entry_min_quality'] = float(self.ft_momentum_entry_min_quality.get())
            config_dict['risk']['momentum_entry_periods'] = int(self.ft_momentum_entry_periods.get())
            
            # Exit filter parameters
            config_dict['risk']['momentum_exit_min_quality'] = float(self.ft_momentum_exit_min_quality.get())
            config_dict['risk']['momentum_exit_check_interval'] = int(self.ft_momentum_exit_check_interval.get())

            # Hysteresis parameters
            config_dict['risk']['momentum_decay_enabled'] = self.ft_momentum_decay_enabled.get()
            config_dict['risk']['momentum_block_threshold_ticks'] = int(self.ft_momentum_block_threshold_ticks.get())
            config_dict['risk']['momentum_recovery_ticks_required'] = int(self.ft_momentum_recovery_ticks_required.get())

            # NEW: Hysteresis & Tuning
            config_dict['risk']['momentum_instant_velocity_lookback'] = int(self.ft_momentum_instant_velocity_lookback.get())
            config_dict['risk']['green_tick_tolerance_multiplier'] = float(self.ft_green_tick_tolerance_multiplier.get())
            config_dict['risk']['green_tick_reset_multiplier'] = float(self.ft_green_tick_reset_multiplier.get())

            # APML Configuration
            config_dict['risk']['momentum_apml_enabled'] = self.ft_momentum_apml_enabled.get()
            config_dict['risk']['momentum_apml_percentile_threshold'] = int(
                self.ft_momentum_apml_percentile_threshold.get()
            )
            config_dict['risk']['momentum_apml_percentile_window'] = int(
                self.ft_momentum_apml_percentile_window.get()
            )
            config_dict['risk']['momentum_apml_jerk_threshold'] = float(
                self.ft_momentum_apml_jerk_threshold.get()
            )
            config_dict['risk']['momentum_apml_momentum_absolute'] = float(
                self.ft_momentum_apml_momentum_absolute.get()
            )
            config_dict['risk']['momentum_apml_block_confidence'] = float(
                self.ft_momentum_apml_block_confidence.get()
            )

            # Context-Aware Exit parameters
            config_dict['risk']['momentum_exit_quality_by_pnl'] = self.ft_momentum_exit_quality_by_pnl.get()
            config_dict['risk']['momentum_exit_quality_losing'] = float(self.ft_momentum_exit_quality_losing.get())
            config_dict['risk']['momentum_exit_quality_breakeven'] = float(self.ft_momentum_exit_quality_breakeven.get())
            config_dict['risk']['momentum_exit_quality_winning'] = float(self.ft_momentum_exit_quality_winning.get())
            config_dict['risk']['momentum_exit_quality_very_winning'] = float(self.ft_momentum_exit_quality_very_winning.get())
            config_dict['risk']['momentum_exit_min_pnl_threshold'] = float(self.ft_momentum_exit_min_pnl_threshold.get())
            
            # Logging options
            config_dict['risk']['momentum_logging_enabled'] = self.ft_momentum_logging_enabled.get()
            config_dict['risk']['momentum_log_every_n_ticks'] = int(self.ft_momentum_log_every_n_ticks.get())

            # === PHASE DETECTION PARAMETERS (Gate 5) ===
            config_dict['risk']['momentum_phase_detection_enabled'] = self.ft_momentum_phase_detection_enabled.get()
            config_dict['risk']['momentum_acceleration_min'] = float(self.ft_momentum_acceleration_min.get())
            config_dict['risk']['momentum_acceleration_max'] = float(self.ft_momentum_acceleration_max.get())

            # DIFF 3: Config mapping
            config_dict['risk']['momentum_time_window_seconds'] = int(self.ft_momentum_time_window_seconds.get())
            config_dict['risk']['enable_optimized_momentum'] = self.ft_enable_optimized_momentum.get()
            config_dict['risk']['momentum_exit_confirmation_ticks'] = int(self.ft_momentum_exit_confirmation_ticks.get())
            logger.info(
                f"[CONFIG] Momentum Filter: entry_enabled={config_dict['risk']['momentum_entry_filter_enabled']}, "
                f"exit_enabled={config_dict['risk']['momentum_exit_filter_enabled']}, "
                f"entry_quality={config_dict['risk']['momentum_entry_min_quality']}%, "
                f"exit_quality={config_dict['risk']['momentum_exit_min_quality']}%"
            )
    
        except ValueError as e:
            raise ValueError(f"Momentum Filter: All numeric fields required - {e}")

        # === ADVANCED DIRECTION FILTER (CORRECTED KEYS) ===
        try:
            # FIX: Use full parameter names to match liveStrategy.py expectations
            # === FAST HORIZON ADF ===
            config_dict['risk']['adv_direction_filter_enabled'] = self.ft_adv_direction_filter_enabled.get()
            config_dict['risk']['adv_direction_filter_roc_period'] = int(self.ft_adv_direction_filter_roc_period.get())
            config_dict['risk']['adv_direction_filter_emergency_brake_velocity'] = float(self.ft_adv_direction_filter_emergency_brake_velocity.get())
            config_dict['risk']['adv_direction_filter_max_downward_velocity'] = float(self.ft_adv_direction_filter_max_downward_velocity.get())
            config_dict['risk']['adv_direction_filter_min_upward_velocity'] = float(self.ft_adv_direction_filter_min_upward_velocity.get())
            
            if config_dict['risk']['adv_direction_filter_enabled']:
                logger.info(
                    f"[CONFIG] ADF (FAST): "
                    f"ROC={config_dict['risk']['adv_direction_filter_roc_period']} ticks, "
                    f"MaxDown={config_dict['risk']['adv_direction_filter_max_downward_velocity']}x ATR, "
                    f"Emergency={config_dict['risk']['adv_direction_filter_emergency_brake_velocity']}x ATR"
                )
            else:
                logger.info("[CONFIG] ADF (FAST): DISABLED")
            
            # === SLOW HORIZON DRIFT GATE ===
            config_dict['risk']['adv_direction_filter_slow_roc_period'] = float(self.ft_adv_direction_filter_slow_roc_period.get())
            config_dict['risk']['adv_direction_filter_slow_drift_velocity'] = float(self.ft_adv_direction_filter_slow_drift_velocity.get())
            config_dict['risk']['adv_direction_filter_slow_drift_enabled'] = self.ft_adv_direction_filter_slow_drift_enabled.get()
            config_dict['risk']['adv_direction_filter_slow_blocking_enabled'] = self.ft_adv_direction_filter_slow_blocking_enabled.get()
            
            if config_dict['risk']['adv_direction_filter_slow_drift_enabled']:
                logger.info(
                    f"[CONFIG] Slow Drift (SLOW): "
                    f"ROC={config_dict['risk']['adv_direction_filter_slow_roc_period']} ticks (~{config_dict['risk']['adv_direction_filter_slow_roc_period']/60:.0f} min), "
                    f"Drift={config_dict['risk']['adv_direction_filter_slow_drift_velocity']}x ATR, "
                    f"Blocking={'ENABLED' if config_dict['risk']['adv_direction_filter_slow_blocking_enabled'] else 'DISABLED (Warn only)'}"
                )
            else:
                logger.info("[CONFIG] Slow Drift (SLOW): DISABLED")
            
        except ValueError as e:
            raise ValueError(f"Advanced Direction Filter: All numeric fields required - {e}")

        # SL Position Sizing (from Forward Test tab)
        config_dict['risk']['sl_position_sizing_enabled'] = self.ft_sl_position_sizing_enabled.get()
        config_dict['risk']['SL_position_size_pct'] = self.ft_SL_position_size_pct.get()
        config_dict['risk']['sl_position_sizing_duration_seconds'] = self.ft_sl_position_sizing_duration.get()

        # BSL precursor-based pre-entry position sizing
        config_dict['risk']['bsl_precursor_sizing_enabled'] = self.ft_bsl_precursor_sizing_enabled.get()
        config_dict['risk']['bsl_precursor_level1_enabled'] = self.ft_bsl_precursor_level1_enabled.get()
        config_dict['risk']['bsl_precursor_level1_trigger_bucket'] = self.ft_bsl_precursor_level1_trigger_bucket.get()
        config_dict['risk']['bsl_precursor_level1_keep_size_pct'] = float(self.ft_bsl_precursor_level1_keep_size_pct.get())
        config_dict['risk']['bsl_precursor_level2_enabled'] = self.ft_bsl_precursor_level2_enabled.get()
        config_dict['risk']['bsl_precursor_level2_trigger_bucket'] = self.ft_bsl_precursor_level2_trigger_bucket.get()
        config_dict['risk']['bsl_precursor_level2_keep_size_pct'] = float(self.ft_bsl_precursor_level2_keep_size_pct.get())

        # Max Lots Cap
        config_dict['risk']['max_lots_enabled'] = self.ft_max_lots_enabled.get()
        config_dict['risk']['max_lots'] = int(self.ft_max_lots.get())

        # Max Lots Cap on Loss (NEW - conditional capping during drawdown)
        config_dict["risk"]["max_lots_cap_on_loss_enabled"] = self.ft_max_lots_cap_on_loss_enabled.get()
        config_dict["risk"]["max_lots_on_loss"] = int(self.ft_max_lots_on_loss.get())

        # Session Loss Limit
        config_dict['risk']['daily_loss_limit_percent'] = float(self.ft_daily_loss_percent.get())
        config_dict['risk']['session_loss_limit_enabled'] = False
        config_dict['risk']['session_loss_limit'] = int(self.ft_session_loss_limit.get())

        # Support & Resistance Filter
        config_dict['risk']['support_resistance'] = {
            'enabled': self.ft_support_resistance_enabled.get(),
            'lookback_ticks': int(self.ft_sr_lookback_ticks.get()),
            'tolerance_mode': self.ft_sr_tolerance_mode.get(),
            'entry_tolerance': float(self.ft_sr_entry_tolerance.get()),
            'entry_tolerance_percent': float(self.ft_sr_entry_tolerance_percent.get()),
            'logging_enabled': self.ft_sr_logging_enabled.get()
        }

        # Trade Time Limit configuration
        config_dict['risk']['trade_time_limit_enabled'] = self.fttradetimelimitenabled.get()
        config_dict['risk']['trade_time_limit_minutes'] = float(self.fttradetimelimitminutes.get())
        config_dict['risk']['trade_time_limit_logging_enabled'] = self.fttradetimelimitloggingenabled.get()

        # Trade Time Limit validation
        if self.fttradetimelimitenabled.get():
            try:
                ttl_minutes = float(self.fttradetimelimitminutes.get())
                ttl_min = float(
                    config_dict['risk']['trade_time_limit_min_minutes']
                )
                ttl_max = float(
                    config_dict['risk']['trade_time_limit_max_minutes']
                )
                if not ttl_min <= ttl_minutes <= ttl_max:
                    raise ValueError(
                        "Trade Time Limit must be "
                        f"{ttl_min:g}-{ttl_max:g} minutes, got {ttl_minutes}"
                    )
            except ValueError as e:
                raise ValueError(f"Trade Time Limit configuration error: {e}")
            
            logger.info(
                f"CONFIG Trade Time Limit: {ttl_minutes} min, "
                f"logging={self.fttradetimelimitloggingenabled.get()}"
            )

        # Update take profit from forward test GUI
        # === TAKE PROFIT CONFIGURATION (Dynamic 1-6 levels) ===
        if self.ft_use_take_profit.get():
            try:
                tp_count = int(self.ft_tp_levels.get())
                if not 1 <= tp_count <= 6:
                    tp_count = 3  # Default to 3 if invalid

                tp_points_list = []
                tp_percents_list = []
                cts_timers_list = []

                for i in range(tp_count):
                    point_raw = self.ft_tp_points[i].get()
                    percent_raw = self.ft_tp_percents[i].get()
                    cts_raw = self.ft_cts_timers_seconds[i].get()

                    if point_raw and point_raw != '0':
                        tp_points_list.append(float(point_raw))
                        tp_percents_list.append(float(percent_raw) / 100.0)
                        cts_timers_list.append(int(float(cts_raw)))

                config_dict['risk']['tp_points'] = tp_points_list
                config_dict['risk']['tp_percents'] = tp_percents_list
                config_dict['risk']['cascading_cts_enabled'] = self.ft_cascading_cts_enabled.get()
                config_dict['risk']['cts_timers_seconds'] = cts_timers_list
                logger.info(f"[CONFIG] Profit legs: count={len(tp_points_list)}, points={tp_points_list}, percents={tp_percents_list}, cts={cts_timers_list}, cts_enabled={self.ft_cascading_cts_enabled.get()}")
            except ValueError as e:
                raise ValueError(f"Take Profit / CTS Configuration: All numeric fields required - {e}")
        else:
            config_dict['risk']['tp_points'] = []
            config_dict['risk']['tp_percents'] = []
            config_dict['risk']['cascading_cts_enabled'] = False
            config_dict['risk']['cts_timers_seconds'] = []




        # Update session management from forward test GUI
        config_dict['session']['startup_warmup_minutes'] = float(self.ft_startup_warmup_minutes.get())
        config_dict['session']['is_intraday'] = self.ft_is_intraday.get()
        config_dict['session']['start_hour'] = int(self.ft_session_start_hour.get())
        config_dict['session']['start_min'] = int(self.ft_session_start_min.get())
        config_dict['session']['end_hour'] = int(self.ft_session_end_hour.get())
        config_dict['session']['end_min'] = int(self.ft_session_end_min.get())
        config_dict['session']['auto_stop_enabled'] = self.ft_auto_stop_enabled.get()
        config_dict['session']['max_loss_per_day'] = float(self.ft_max_loss_per_day.get())
        
        # Update trade blocks from forward test GUI
        config_dict['session']['trade_block_enabled'] = self.ft_trade_block_enabled.get()
        config_dict['session']['trade_blocks'] = []
        for block in self.ft_trade_blocks:
            config_dict['session']['trade_blocks'].append({
                'start_hour': int(block['start_hour'].get()),
                'start_min': int(block['start_min'].get()),
                'end_hour': int(block['end_hour'].get()),
                'end_min': int(block['end_min'].get())
            })

        # Fix: Set max trades in the correct location that strategy expects
        config_dict['risk']['max_positions_per_day'] = int(self.ft_max_trades_per_day.get())
        
        # 🚀 LOG FRESH CONFIG: Verify GUI values are captured
        logger.info(f"   Max Trades/Day: {config_dict['risk']['max_positions_per_day']} (from GUI: {self.ft_max_trades_per_day.get()})")
        logger.info(f"   Symbol: {config_dict['instrument']['symbol']}")
        if selected_profile is not RunProfile.STREAM_LIVE:
            logger.info(
                f"   Dummy Capital: {self.ft_dummy_capital.get()}"
            )

        if selected_profile is RunProfile.FILE_PAPER:
            if not is_f38:
                config_dict["file_apple_protection"] = self.ft_file_apple_protection.get()
            # A serial batch has no single input. Each file binds its own path.
            config_dict["data_source"]["filepath"] = (
                "" if is_f38 and is_serial_simulation else self.ft_data_file_path.get()
            )
            logger.info(
                "   Data Source: File Simulation (%s)",
                config_dict["data_source"]["filepath"],
            )
        else:
            config_dict["data_source"]["exchange_type"] = (
                self.ft_exchange.get()
            )
            config_dict["data_source"]["feed_type"] = (
                self.ft_feed_type.get().upper()
            )
            logger.info("   Data Source: Live WebStream")


    


        # Update capital management from forward test GUI
        if "dummy_capital" in config_dict["capital"]:
            config_dict["capital"]["dummy_capital"] = float(
                self.ft_dummy_capital.get()
            )

        # Update instrument settings from forward test GUI (lot_size comes from SSOT, not GUI)
        # Note: lot_size is read-only and sourced from instrument_mappings

        # Validate and freeze the forward test configuration
        try:
            # 🚀 FINAL CONFIRMATION: Log complete config summary
            logger.info("F38-B file paper configuration" if is_f38 else "✅ Fresh Configuration Ready for Forward Test:")
            logger.info(f"   📊 Strategy: Max Trades = {config_dict['risk']['max_positions_per_day']}")
            logger.info(
                "   Capital Provider: %s",
                config_dict["capital"]["kind"],
            )
            logger.info(f"   📈 Symbol: {config_dict['instrument']['symbol']}")
            logger.info(f"   🏢 Exchange: {config_dict['instrument']['exchange']}")
            if config_dict['session']['trade_block_enabled'] and config_dict['session']['trade_blocks']:
                logger.info(f"   ⏰ Trade Blocks: {len(config_dict['session']['trade_blocks'])} active")
                for idx, block in enumerate(config_dict['session']['trade_blocks'], 1):
                    logger.info(f"      Block #{idx}: {block['start_hour']:02d}:{block['start_min']:02d}-{block['end_hour']:02d}:{block['end_min']:02d}")
            
            if is_f38:
                try:
                    reserve = float(self.ft_f38_reserve.get())
                except ValueError as exc:
                    raise ValueError("Enter the F38-B reserve in rupees, including 0 if unused.") from exc
                config_dict["risk"]["zone_sizing"]["special_reserve"] = reserve
            frozen_config = validate_and_freeze_config(config_dict)
            logger.info("🔒 Configuration frozen and validated successfully")
            return frozen_config
            
        except Exception as e:
            logger.exception(f"Forward test config validation failed: {e}")
            messagebox.showerror("Configuration Error", f"Failed to validate forward test config: {e}")
            return None



    def _poll_log_queue(self):
        """
        Periodically drain the log queue and update the GUI.
        This runs in the main thread (event loop) and prevents flooding.
        """
        try:
            self._drain_connection_status_queue()
            log_handler = getattr(self, "gui_log_handler", None)
            
            if log_handler:
                batch = log_handler.drain_batch()
                
                if batch:
                    # Single GUI update for the whole batch
                    if log_handler.text_widget and log_handler.text_widget.winfo_exists():
                        log_handler.text_widget.configure(state="normal")
                        log_handler.text_widget.insert(tk.END, "\n".join(batch) + "\n")
                        log_handler.text_widget.delete(
                            "1.0", f"end-{log_handler.MAX_VISIBLE_CHARACTERS + 1}c"
                        )
                        line_count = int(log_handler.text_widget.index("end-1c").split(".")[0])
                        if line_count > log_handler.MAX_VISIBLE_LINES:
                            log_handler.text_widget.delete(
                                "1.0", f"{line_count - log_handler.MAX_VISIBLE_LINES + 1}.0"
                            )
                        log_handler.text_widget.configure(state="disabled")
                        log_handler.text_widget.see(tk.END)
                        
        except Exception:
            # Ignore errors to prevent crash loop
            pass
        finally:
            # Re-schedule polling (100ms interval)
            self.after(100, self._poll_log_queue)

    def validate_acceleration_min(self, value):
        """Validate minimum acceleration value is within acceptable range (0.05-0.50)"""
        try:
            val = float(value)
            return 0.05 <= val <= 0.50
        except (ValueError, TypeError):
            return False

    def validate_acceleration_max(self, value):
        """Validate maximum acceleration value is within acceptable range (0.30-1.00)"""
        try:
            val = float(value)
            return 0.30 <= val <= 1.00
        except (ValueError, TypeError):
            return False

    # --- INJECTION 4: VISUAL SAFETY LOGIC ---

    def _build_mode_tab(self):
        """Builds the Safety Switch Tab with a Hidden Cloud Button"""
        frame = ttk.Frame(self.mode_tab)
        frame.pack(fill='both', expand=True, padx=50, pady=50)

        ttk.Label(frame, text="Select Operation Environment", font=('Segoe UI', 22, 'bold')).pack(pady=20)

        # --- SELECTION GROUP ---
        mode_group = ttk.LabelFrame(frame, text=" Execution Mode ")
        mode_group.pack(fill='x', pady=20, ipady=10)

        # Option 1: LOCAL (Default)
        rb_local = ttk.Radiobutton(
            mode_group, text="LOCAL FORWARD TEST (Safe)",
            variable=self.system_mode, value="LOCAL",
            command=self._on_mode_change
        )
        rb_local.pack(anchor='w', padx=50, pady=10)

        # Option 2: CLOUD PAPER (Triggers the visual change)
        rb_cloud = ttk.Radiobutton(
            mode_group, text="CLOUD PAPER TEST (STREAM_PAPER)",
            variable=self.system_mode, value="CLOUD",
            command=self._on_mode_change
        )
        rb_cloud.pack(anchor='w', padx=50, pady=10)

        # --- HIDDEN CLOUD EXECUTION FRAME ---
        # This frame holds the Start Button and is initially HIDDEN
        self.cloud_execution_frame = ttk.LabelFrame(frame, text=" ☁️ CLOUD PAPER COMMAND CENTER ")

        # The Specific Cloud Button
        self.btn_cloud_start = ttk.Button(
            self.cloud_execution_frame,
            text="☁️ START CLOUD PAPER",
            command=self.start_cloud_paper,
            style='RunBacktest.TButton'
        )
        self.btn_cloud_start.pack(fill='x', padx=50, pady=30, ipady=10)

        ttk.Label(self.cloud_execution_frame,
                 text="Paper execution only; no broker orders will be placed.",
                 foreground="green", font=('Segoe UI', 12, 'bold')).pack(pady=(0, 20))

        # Status Label (Always visible at bottom)
        self.lbl_mode_status = ttk.Label(frame, text="CURRENT MODE: LOCAL", font=('Segoe UI', 16, 'bold'), foreground="green")
        self.lbl_mode_status.pack(side='bottom', pady=40)

    def _on_mode_change(self):
        """Handles Visibility and Safety Colors"""
        mode = self.system_mode.get()
        style = ttk.Style()

        if mode == "CLOUD":
            # 1. TURN GUI LIGHT BROWN (Safety)
            style.configure('TFrame', background=LIGHT_BROWN)
            style.configure('TLabel', background=LIGHT_BROWN)
            style.configure('TLabelframe', background=LIGHT_BROWN)
            style.configure('TLabelframe.Label', background=LIGHT_BROWN)
            self.configure(background=LIGHT_BROWN)

            # 2. Update Status Text
            if hasattr(self, 'lbl_mode_status'):
                self.lbl_mode_status.config(text="MODE: CLOUD PAPER TEST - READY", foreground="blue")

            # 3. SHOW THE CLOUD BUTTON FRAME
            if hasattr(self, 'cloud_execution_frame'):
                self.cloud_execution_frame.pack(fill='x', pady=20, ipady=10, after=self.lbl_mode_status)
            if hasattr(self, "ft_dummy_capital_entry"):
                self.ft_dummy_capital_entry.configure(state="normal")
            if hasattr(self, "ft_capital_label"):
                self.ft_capital_label.set("Dummy Capital:")
            threading.Thread(
                target=self._sync_completed_cloud_artifacts_once,
                daemon=True,
            ).start()

        else:
            # 1. REVERT TO GRAY
            style.configure('TFrame', background=DEFAULT_BG)
            style.configure('TLabel', background=DEFAULT_BG)
            style.configure('TLabelframe', background=DEFAULT_BG)
            style.configure('TLabelframe.Label', background=DEFAULT_BG)
            self.configure(background=DEFAULT_BG)

            # 2. Update Status Text
            if hasattr(self, 'lbl_mode_status'):
                self.lbl_mode_status.config(text="MODE: LOCAL SIMULATION", foreground="green")

            # 3. HIDE THE CLOUD BUTTON FRAME
            if hasattr(self, 'cloud_execution_frame'):
                self.cloud_execution_frame.pack_forget()
            if hasattr(self, "ft_dummy_capital_entry"):
                self.ft_dummy_capital_entry.configure(state="normal")
            if hasattr(self, "ft_capital_label"):
                self.ft_capital_label.set("Dummy Capital:")

    def _start_telemetry_loop(self):
        """Listen to Cloud Logs"""
        def listen():
            ws_url = CLOUD_URL.replace("http", "ws") + "/logs"
            def on_msg(ws, msg):
                # Send to your existing log box
                self.after(0, lambda: self._update_ft_result_box(msg + "\n", "live"))
            
            ws = websocket.WebSocketApp(ws_url, on_message=on_msg)
            ws.run_forever()
            
        t = threading.Thread(target=listen, daemon=True)
        t.start()

    # --- INJECTION 5: HYBRID EXECUTION LOGIC ---
    def start_cloud_paper(self) -> None:
        """Start STREAM_PAPER on EC2 using the current Paper Test controls."""
        if getattr(self, "_live_rehearsal_starting", False):
            messagebox.showinfo("Live Rehearsal", "Stop the live rehearsal before starting Cloud Paper.")
            return
        if getattr(self, "_local_cache_refresh_active", False):
            messagebox.showwarning(
                "Scrip Master Refresh",
                "Wait for the laptop Scrip Master refresh to complete before "
                "starting Cloud Paper.",
            )
            return
        self.start_selected_execution(execution_mode="CLOUD")

    def download_cloud_reports(self) -> None:
        """Download finalized cloud artifacts without starting a session."""
        self.btn_cloud_reports_download.configure(state="disabled")
        self.append_log(
            format_lifecycle_banner(
                "Cloud Report Recovery Requested",
                "Checking EC2 for finalized reports and logs.",
                "No trading session will be started.",
            )
        )
        threading.Thread(
            target=self._download_cloud_reports_worker,
            daemon=True,
        ).start()

    def _download_cloud_reports_worker(self) -> None:
        try:
            response = requests.get(f"{CLOUD_URL}/status", timeout=5)
            response.raise_for_status()
            status_data = response.json()
            manifest = list(status_data.get("artifacts", []))
            cloud_run = status_data.get("cloud_run")
            if cloud_run and not cloud_run.get("finalization_complete", False):
                self.after(
                    0,
                    self.append_log,
                    format_lifecycle_banner(
                        "Cloud Reports Not Ready",
                        f"Run: {cloud_run.get('run_id', 'unknown')}",
                        "EC2 has not recorded complete session finalization.",
                        "No files were deleted; retry after finalization completes.",
                    ),
                )
                return
            if not manifest:
                if cloud_run and cloud_run.get("transfer_complete", False):
                    detail = "All run artifacts were already verified and downloaded."
                else:
                    detail = "EC2 has no finalized reports or logs awaiting download."
                self.after(
                    0,
                    self.append_log,
                    format_lifecycle_banner(
                        "No Cloud Reports Available",
                        detail,
                        "No trading session was started.",
                    ),
                )
                return
            transferred = self._transfer_cloud_artifacts(manifest)
            if transferred and cloud_run:
                if not self._confirm_cloud_run_transfer_complete(
                    cloud_run.get("run_id")
                ):
                    self.after(
                        0,
                        self.append_log,
                        format_lifecycle_banner(
                            "Cloud Run Verification Pending",
                            "Files were processed, but the final run-level "
                            "confirmation is not yet available.",
                            "Use Download Cloud Reports again to recheck.",
                        ),
                    )
        except Exception as exc:
            logger.error("Manual cloud artifact recovery failed: %s", exc)
            self.after(
                0,
                self.append_log,
                format_lifecycle_banner(
                    "Cloud Report Recovery Failed",
                    str(exc),
                    "EC2 copies were retained. No trading session was started.",
                ),
            )
        finally:
            self.after(
                0,
                lambda: self.btn_cloud_reports_download.configure(state="normal"),
            )

    def start_selected_execution(self, execution_mode: Optional[str] = None) -> None:
        mode = execution_mode or self.system_mode.get()
        
        # 1. Build Config (Uses the existing Paper Test controls)
        # Cloud execution is deliberately paper-only in this command. The
        # dedicated live tab is the only path that can request STREAM_LIVE.
        if mode == "CLOUD":
            if self.ft_use_file_simulation.get() or self.ft_serial_enabled.get():
                messagebox.showerror(
                    "Invalid Cloud Data Source",
                    "Cloud paper testing requires the broker STREAM_PAPER data "
                    "source. Disable file/serial simulation first.",
                )
                return
            config = self._ft_build_config_from_gui(
                selected_profile=RunProfile.STREAM_PAPER
            )
        else:
            config = self._ft_build_config_from_gui()
        if not config: return

        # 2. Safety Confirmation
        confirmation_text = (
            "Start CLOUD PAPER execution on the EC2 server?\n\n"
            "This uses STREAM_PAPER and will not place broker orders."
            if mode == "CLOUD"
            else f"Start {mode} execution?"
        )
        if not messagebox.askyesno("Confirm Execution", confirmation_text):
            return

        # 3. BRANCHING LOGIC
        if mode == "LOCAL":
            # --- PATH A: LOCAL EXECUTION ---
            try:
                from live.trader import UnifiedForwardTestRunner
                self.active_trader = UnifiedForwardTestRunner(config)
                # Run in thread to keep GUI alive
                t = threading.Thread(target=self.active_trader.run, daemon=True)
                t.start()
                self._update_ft_result_box("🚀 Local Simulation Started.\n", "live")
            except ImportError:
                messagebox.showerror("Error", "Local trader.py not found!")

        elif mode == "CLOUD":
            # --- PATH B: CLOUD PAPER EXECUTION ---
            try:
                # Send Config to Server
                payload = config_to_json_dict(config)
                resp = requests.post(f"{CLOUD_URL}/start", json=payload, timeout=5)
                if resp.status_code == 200:
                    self.cloud_paper_active = True
                    self._cloud_run_id = resp.json().get("run_id")
                    self._cloud_terminal_banner_shown = False
                    self._cloud_transfer_incomplete_banner_shown = False
                    self._update_ft_result_box(
                        "☁️ Cloud STREAM_PAPER session started.\n", "live"
                    )
                    self._set_session_control_state()
                    self.start_telemetry_loop()
                else:
                    messagebox.showerror("Cloud Error", f"Server refused start: {resp.text}")
            except Exception as e:
                messagebox.showerror("Connection Error", f"Is the Server running?\n{e}")

    def start_telemetry_loop(self):
        """Initializes the background sync thread."""
        self.telemetry_active = True
        
        # 1. Existing Status Poller (PnL, Active Positions)
        threading.Thread(target=self._sync_with_cloud, daemon=True).start()
        
        # 2. NEW: Real-time Log Streamer
        # We run this in a separate thread because it's a persistent connection
        threading.Thread(target=self._connect_log_stream, daemon=True).start()

    def _connect_log_stream(self):
        """Maintains a persistent WebSocket connection for logs."""
        # Convert HTTP URL to WS URL (e.g., http://1.2.3.4:8000 -> ws://1.2.3.4:8000/logs)
        ws_url = CLOUD_URL.replace("http", "ws") + "/logs"
        
        def on_message(ws, message):
            # Schedule the GUI update on the main thread
            self.after(0, self.append_log, message)

        def on_error(ws, error):
            self.after(0, self.append_log, f"⚠️ STREAM ERROR: {error}")

        def on_close(ws, close_status_code, close_msg):
            self.after(0, self.append_log, "🔌 LOG STREAM DISCONNECTED.")
            
        def on_open(ws):
            self.after(0, self.append_log, "✅ LOG STREAM CONNECTED: Receiving Live Data...")

        # Automatic Reconnection Loop
        while self.telemetry_active:
            try:
                self.ws = websocket.WebSocketApp(
                    ws_url,
                    on_open=on_open,
                    on_message=on_message,
                    on_error=on_error,
                    on_close=on_close
                )
                self.ws.run_forever()
                
                # If run_forever exits, wait before reconnecting
                if self.telemetry_active:
                    time.sleep(5)
                    self.after(0, self.append_log, "🔄 Attempting to reconnect log stream...")
            except Exception as e:
                self.after(0, self.append_log, f"❌ CONNECTION FAILED: {e}")
                time.sleep(10)

    def append_log(self, message):
        """Appends text to the ScrolledText widget (Thread-Safe)."""
        # Assumes your log widget is named self.log_area or similar
        # Adjust 'self.log_text' to match your actual widget variable name in noCamel1.py
        try:
            self.log_text.configure(state='normal')
            self.log_text.insert(tk.END, message + "\n")
            self.log_text.see(tk.END) # Auto-scroll to bottom
            self.log_text.configure(state='disabled')
        except AttributeError:
            # Fallback if widget name is different
            print(f"GUI LOG: {message}")

    def _sync_with_cloud(self):
        """Polls cloud status and updates GUI elements."""
        while self.telemetry_active:
            try:
                response = requests.get(f"{CLOUD_URL}/status", timeout=2)
                if response.status_code == 200:
                    data = response.json()
                    # Update GUI safely using .after()
                    self._cloud_daily_risk = data.get("daily_risk", {})
                    self._cloud_recovery_required = data.get("recovery_required", False)
                    self.after(0, self._update_display, data)

                    if data.get("status") in {"stopped", "failed"}:
                        cloud_run = data.get("cloud_run")
                        if cloud_run and not cloud_run.get(
                            "finalization_complete",
                            False,
                        ):
                            time.sleep(1)
                            continue
                        if not getattr(self, "_cloud_terminal_banner_shown", False):
                            self._cloud_terminal_banner_shown = True
                            self.after(
                                0,
                                self.append_log,
                                format_lifecycle_banner(
                                    f"Cloud Paper {data.get('status')}",
                                    "Trading has ended on EC2.",
                                    "Finalized reports and logs will now be downloaded.",
                                ),
                            )
                        artifacts_transferred = self._transfer_cloud_artifacts(
                            data.get("artifacts", [])
                        )
                        if not artifacts_transferred:
                            time.sleep(1)
                            continue
                        if cloud_run and not self._confirm_cloud_run_transfer_complete(
                            cloud_run.get("run_id")
                        ):
                            if not getattr(
                                self,
                                "_cloud_transfer_incomplete_banner_shown",
                                False,
                            ):
                                self._cloud_transfer_incomplete_banner_shown = True
                                self.after(
                                    0,
                                    self.append_log,
                                    format_lifecycle_banner(
                                        "Cloud Transfer Not Yet Complete",
                                        "EC2 has not acknowledged every artifact in this run.",
                                        "Polling will continue; unverified EC2 files are retained.",
                                    ),
                                )
                            time.sleep(1)
                            continue
                        logger.info("TELEMETRY SYNC: Cloud engine stopped session. Stopping local poll.")
                        self.telemetry_active = False
                        self.cloud_paper_active = False
                        self.after(0, self._set_session_control_state)
                else:
                    logger.warning(f"TELEMETRY WARNING: Received HTTP {response.status_code} from Cloud.")
            except Exception as e:
                logger.error(f"TELEMETRY ERROR: Connection lost during sync: {e}")

            time.sleep(1) # Frequency of updates

    def _sync_completed_cloud_artifacts_once(self) -> None:
        """Recover completed artifacts when Cloud mode is selected later."""
        try:
            response = requests.get(f"{CLOUD_URL}/status", timeout=5)
            response.raise_for_status()
            self._transfer_cloud_artifacts(
                response.json().get("artifacts", [])
            )
        except Exception as exc:
            logger.info("Cloud artifact recovery is not currently available: %s", exc)

    def _confirm_cloud_run_transfer_complete(self, expected_run_id) -> bool:
        """Confirm that EC2 recorded every artifact acknowledgement."""
        try:
            response = requests.get(f"{CLOUD_URL}/status", timeout=5)
            response.raise_for_status()
            cloud_run = response.json().get("cloud_run")
            if cloud_run is None:
                # Backward compatibility while a laptop or EC2 upgrade is
                # being rolled through separately.
                return True
            if expected_run_id and cloud_run.get("run_id") != expected_run_id:
                return False
            return bool(cloud_run.get("transfer_complete", False))
        except Exception as exc:
            logger.warning(
                "Unable to confirm cloud run transfer completion: %s",
                exc,
            )
            return False

    def _transfer_cloud_artifacts(self, manifest) -> bool:
        """Download a completed manifest and acknowledge only verified files."""
        manifest = list(manifest or [])
        if not manifest:
            return True
        if time.monotonic() < self._cloud_artifact_retry_at:
            return False
        if not self._cloud_artifact_transfer_lock.acquire(blocking=False):
            return False
        try:
            local_root = RUNTIME_DATA_DIR / "Cloud Paper"
            self.after(
                0,
                self.append_log,
                format_lifecycle_banner(
                    "Downloading Cloud Reports And Logs",
                    f"Files ready: {len(manifest)}",
                    f"Destination: {local_root}",
                    "Each file will be verified before its EC2 copy is deleted.",
                ),
            )
            logger.warning(
                "Cloud artifact download starting | files=%d | destination=%s",
                len(manifest),
                local_root,
            )
            downloaded = download_and_acknowledge_manifest(
                CLOUD_URL,
                manifest,
                local_root,
            )
            self._cloud_artifact_retry_at = 0.0
            for index, path in enumerate(downloaded, start=1):
                self.after(
                    0,
                    self.append_log,
                    f"✅ CLOUD FILE SAVED [{index}/{len(downloaded)}]: {path}",
                )
            self.after(
                0,
                self.append_log,
                format_lifecycle_banner(
                    "Cloud Report Download Complete",
                    f"Verified files downloaded: {len(downloaded)}",
                    f"Saved under: {local_root}",
                    "EC2 copies were deleted only after successful verification.",
                ),
            )
            logger.warning(
                "Cloud artifact download complete | files=%d | destination=%s",
                len(downloaded),
                local_root,
            )
            return True
        except Exception as exc:
            self._cloud_artifact_retry_at = time.monotonic() + 10.0
            logger.error("Cloud artifact transfer failed; EC2 copy retained: %s", exc)
            self.after(
                0,
                self.append_log,
                format_lifecycle_banner(
                    "Cloud Report Download Failed - Retry Pending",
                    str(exc),
                    "The EC2 copies have been retained and will not be deleted.",
                ),
            )
            return False
        finally:
            self._cloud_artifact_transfer_lock.release()

    def _update_display(self, data):
        """Thread-safe update of tkinter labels."""
        # Example: Update PnL label (Replace with your actual label names)
        pnl = data.get('pnl', 0.0)
        if hasattr(self, 'ft_pnl_label'):
            self.ft_pnl_label.config(text=f"{pnl:,.2f}", foreground="green" if pnl >= 0 else "red")

        # Update status indicator
        status = data.get('status', 'OFFLINE')

        params = data.get('params', {})
        if params.get('run_profile') in {
            RunProfile.FILE_PAPER.value,
            RunProfile.STREAM_PAPER.value,
        }:
            status_text = f"STATUS: {status} (PAPER)"
            color = "blue" # Blue for Paper, Green for Live
        else:
            status_text = f"STATUS: {status}"
            color = "green" if status == "running" else "red"

        if hasattr(self, 'ft_trading_status'):
            self.ft_trading_status.set(status_text)
        
        if hasattr(self, 'status_label'):
            self.status_label.config(text=status_text, foreground=color)

    def ftrunforwardtest(self):
        """Run forward test with current configuration using frozen config"""
        if (
            getattr(self, "active_trader", None) is not None
            or getattr(self, "_serial_simulation_active", False)
            or getattr(self, "_live_rehearsal_starting", False)
        ):
            messagebox.showerror(
                "Session Already Active",
                "A trading session is already active or stopping. "
                "Wait for its exit to complete before starting another.",
            )
            return

        if self.ft_file_policy.get() != STANDARD_FILE_POLICY and not self.ft_serial_enabled.get():
            if not self.ft_use_file_simulation.get() or not os.path.isfile(self.ft_data_file_path.get()):
                messagebox.showerror("File Policy", "Select an existing tick file for F38-B.")
                return

        # ===== CHECK FOR SERIAL SIMULATION MODE FIRST =====
        if self.ft_serial_enabled.get():
            self._run_serial_simulation()
            return

        try:
            # Validate symbol/token ONLY for live trading (not needed for data simulation)
            if not self.ft_use_file_simulation.get():  # Live trading requires symbols/tokens
                if not self.ft_symbol.get().strip():
                    messagebox.showerror("Missing Symbol", "Please select a symbol for live trading")
                    return
                    
                if not self.ft_token.get().strip():
                    messagebox.showerror("Missing Token", "Please select a valid symbol with token information for live trading")
                    return
            
            # Validate phase detection parameters if enabled
            if self.ft_momentum_phase_detection_enabled.get():
                min_val = self.ft_momentum_acceleration_min.get().strip()
                max_val = self.ft_momentum_acceleration_max.get().strip()

                if not self.validate_acceleration_min(min_val):
                    messagebox.showerror("Invalid Input", "Min Acceleration must be 0.05-0.50\nYou entered: " + min_val)
                    return

                if not self.validate_acceleration_max(max_val):
                    messagebox.showerror("Invalid Input", "Max Acceleration must be 0.30-1.00\nYou entered: " + max_val)
                    return

                if float(min_val) >= float(max_val):
                    messagebox.showerror("Invalid Input", "Min Acceleration must be less than Max Acceleration")
                    return


            # 🚀 BUILD FRESH CONFIG: Always build from current GUI state
            logger.info("Building fresh forward test configuration...")
            try:
                ft_frozen_config = self._ft_build_config_from_gui()
            except Exception as e:
                logger.error(f"Configuration build failed: {e}")
                import traceback
                logger.debug(f"Traceback: {traceback.format_exc()}")
                raise e
            if ft_frozen_config is None:
                logger.warning("❌ Forward test aborted: configuration validation failed")
                return
            
            # 🚀 CONFIRM FRESH CONFIG: Log key parameters user will see
            logger.info("🎯 Forward Test Starting with Fresh Configuration:")
            logger.info(f"   Max Trades/Day: {ft_frozen_config['risk']['max_positions_per_day']}")
            logger.info(f"   Symbol: {ft_frozen_config['instrument']['symbol']}")
            logger.info(f"   Run Profile: {ft_frozen_config['run_profile']}")
            if ft_frozen_config['data_source']['kind'] == "FILE":
                logger.info(f"   Data: File Simulation ({ft_frozen_config['data_source']['filepath']})")
            else:
                logger.info(f"   Data: Live WebStream")
            
            # Verify we have a proper frozen config
            if not isinstance(ft_frozen_config, MappingProxyType):
                logger.error("Forward test config is not properly frozen")
                messagebox.showerror("Configuration Error", "Forward test configuration is not properly frozen")
                return
            
            # Import LiveTrader here to avoid circular imports
            try:
                from ..live.trader import LiveTrader
            except ImportError as e:
                logger.error(f"Failed to import LiveTrader: {e}")
                messagebox.showerror("Import Error", f"Could not import LiveTrader: {e}")
                return
            
            # Initialize status displays
            self._update_ft_status(
                connection="🟡 Connecting...",
                trading="⏸️ Preparing...",
                price="--",
                position="📭 No Position",
                pnl=0.0,
                tick_count=0
            )
            
            # Clear previous results in all tabs
            for tab_name, box_attr in [("live", "ft_result_box"), ("signals", "ft_signals_box"), ("performance", "ft_performance_box")]:
                if hasattr(self, box_attr):
                    box = getattr(self, box_attr)
                    box.config(state="normal")
                    box.delete(1.0, tk.END)
                    box.config(state="disabled")
            
            # Determine data source mode and show confirmation
            if self.ft_use_file_simulation.get():
                data_source_msg = "📁 FILE DATA SIMULATION"
                data_detail_msg = f"Historical file: {self.ft_data_file_path.get()}"
                warning_msg = "\n⚠️ This will use HISTORICAL data, not live market prices!"
            else:
                data_source_msg = "🌐 LIVE WEBSTREAM TRADING" 
                data_detail_msg = f"Live market feed: {self.ft_feed_type.get()}"
                warning_msg = "\n⚠️ This will connect to LIVE market data streams!"
            
            # Build configuration text BEFORE showing dialog (we'll need it for Excel export)
            config_text = self._build_config_summary(ft_frozen_config, data_source_msg, data_detail_msg, warning_msg)
            
            # 🔍 DEBUG: Log config_text generation
            logger.info(f"🔍 GUI generated config_text - type: {type(config_text)}, length: {len(config_text) if config_text else 0}")
            if config_text:
                logger.info(f"✅ config_text generated successfully - first 100 chars: {config_text[:100]}")
            else:
                logger.error(f"❌ config_text is empty or None: {repr(config_text)}")
            
            # Get custom filename if provided (for data simulation)
            custom_filename = self.ft_data_sim_filename.get().strip() if self.ft_data_sim_filename.get().strip() else None
            logger.info(f"Custom filename for data simulation: {custom_filename if custom_filename else 'Not specified - will use auto-generated name'}")
            
            # Show comprehensive configuration review dialog
            confirmed = self._show_config_review_dialog(ft_frozen_config, data_source_msg, data_detail_msg, warning_msg)
            
            if not confirmed:
                logger.info("Forward test cancelled by user")
                return
            
            # Add initial message
            self._update_ft_result_box(f"🚀 Starting forward test for {self.ft_symbol.get()}...\n", "live")
            
            # Reconfigure logging with actual user configuration (not just defaults)
            logger.info("🔄 Reconfiguring logging with user settings from GUI...")
            setup_from_config(ft_frozen_config)
            logger.info("✅ Logging reconfigured with fresh user configuration")
            
            # Create LiveTrader with frozen config and dialog text
            try:
                components = build_runtime_components(
                    ft_frozen_config,
                    PRODUCTION_FACTORIES,
                )
                trader = LiveTrader(
                    ft_frozen_config,
                    components,
                    dialog_text=config_text,
                    customfilename=custom_filename or "",
                )
                logger.info(
                    "Trading runtime uses the authoritative engine event loop"
                )
                # Set GUI notification callback for connection status
                trader.set_gui_notification_callback(self._show_connection_status_alert)

            except Exception as e:
                logger.error(f"Failed to create LiveTrader: {e}")
                messagebox.showerror("LiveTrader Error", f"Could not create LiveTrader: {e}")
                return
            
            # FILE_PAPER result timing begins at the first input event.
            self.forward_test_results = None
            trader.set_results_gui_instance(self)
            
            # Start forward test in background thread to avoid blocking GUI
            import threading
            def run_forward_test():
                try:
                    logger.info(f"Starting forward test for {self.ft_symbol.get()} with frozen configuration")
                    
                    # The engine owns the full lifecycle until this call returns.
                    self.after(0, lambda: self._update_ft_status(
                        connection="Connected",
                        trading="Active"
                    ))
                    self.after(0, self._set_session_control_state)
                    
                    # Start the trader with performance callback
                    performance_callback = lambda trader: self.after(0, lambda: self._update_performance_summary(trader))
                    trader.start(run_once=False, result_box=self.ft_result_box, performance_callback=performance_callback)
                    
                    # Final performance summary after the blocking engine loop exits.
                    self.after(0, lambda: self._update_performance_summary(trader))
                    
                except Exception as e:
                    logger.exception(f"Forward test thread failed: {e}")
                    # Update GUI from thread safely
                    self.after(0, lambda error=e: self._update_ft_result_box(f"ERROR: Forward test failed: {error}\n", "live"))
                    self.after(0, lambda: self._update_ft_status(
                        connection="Disconnected",
                        trading="Failed"
                    ))
                finally:
                    self.after(
                        0,
                        lambda: self._on_trading_session_finished(trader),
                    )
            
            # Store trader and thread references for proper cleanup
            self.active_trader = trader
            self.active_thread = threading.Thread(target=run_forward_test, daemon=True)
            self.active_thread.start()
            self._set_session_control_state()
            
            logger.info(f"Forward test initiated for {self.ft_symbol.get()} with frozen MappingProxyType config")
            
        except Exception as e:
            logger.exception(f"Forward test failed: {e}")
            messagebox.showerror("Forward Test Error", f"Failed to start forward test: {e}")

    def _run_serial_simulation(self):
        """Run serial simulation on multiple CSV files with common configuration."""
        import os
        import logging
        from pathlib import Path

        logger = logging.getLogger(__name__)

        # Validate folder
        folder_path = self.ft_serial_folder.get().strip()
        if not folder_path:
            messagebox.showerror("Missing Folder", "Please select a folder containing CSV files for serial simulation.")
            return

        if not os.path.exists(folder_path):
            messagebox.showerror("Invalid Folder", f"Folder does not exist:\n{folder_path}")
            return

        # Count CSV files
        csv_files = [f for f in os.listdir(folder_path) if f.endswith('.csv')]
        if not csv_files:
            messagebox.showerror("No CSV Files", f"No CSV files found in folder:\n{folder_path}")
            return

        # Validate max files
        try:
            max_files_str = self.ft_serial_max_files.get().strip()
            max_files = None
            if max_files_str:
                max_files = int(max_files_str)
                if max_files <= 0:
                    raise ValueError("must be positive")
        except ValueError:
            messagebox.showerror("Invalid Max Files", "Max files must be a positive integer.")
            return

        files_to_process = min(len(csv_files), max_files) if max_files else len(csv_files)

        # Get phase name
        phase_name = self.ft_serial_phase_name.get().strip()
        if not phase_name:
            phase_name = "Serial Simulation"

        # Build configuration first to show it in the dialog
        logger.info("Building fresh forward test configuration for serial simulation...")
        try:
            ft_frozen_config = self._ft_build_config_from_gui(is_serial_override=True)
        except (KeyError, TypeError, ValueError) as exc:
            messagebox.showerror("Session Configuration", str(exc))
            return
        if ft_frozen_config is None:
            logger.warning("Serial simulation aborted - configuration validation failed")
            return

        # Show confirmation dialog
        data_source_msg = "SERIAL SIMULATION (BATCH PROCESSING)"
        data_detail_msg = f"Folder: {folder_path} ({files_to_process} of {len(csv_files)} files)"
        warning_msg = f"Phase Name: {phase_name}\nThis will use HISTORICAL data from multiple CSV files."
        
        confirmed = self._show_config_review_dialog(
            ft_frozen_config,
            data_source_msg,
            data_detail_msg,
            warning_msg,
            confirm_button_text="Start Serial Simulation"
        )

        if not confirmed:
            logger.info("Serial simulation cancelled by user")
            return

        if ft_frozen_config is None:
            logger.warning("Serial simulation aborted - configuration validation failed")
            return

        # Build config summary text for export
        data_source_msg = "FILE DATA SIMULATION - SERIAL"
        data_detail_msg = f"Folder: {os.path.basename(folder_path)}"
        warning_msg = "Historical data, not live"

        config_text = self._build_config_summary(
            ft_frozen_config,
            data_source_msg=data_source_msg,
            data_detail_msg=data_detail_msg,
            warning_msg=warning_msg
        )

        logger.info(f"Configuration text built for serial simulation ({len(config_text)} characters)")

        # Get custom filename
        custom_filename = self.ft_serial_filename.get().strip() if self.ft_serial_filename.get().strip() else None
        # Read all Tk values before handing work to the simulation thread.
        csv_only = bool(self.ft_serial_csv_only.get())
        logger.info(f"Custom filename: {custom_filename if custom_filename else 'Auto-generated'}")

        import threading
        self._serial_stop_event = threading.Event()
        stop_event = self._serial_stop_event
        completion_queue = queue.Queue(maxsize=1)
        self._serial_simulation_active = True

        def run_simulation():
            """Run simulation in background thread."""
            results_file = None
            error = None
            try:
                from myQuant.live.serial_simulator import run_serial_simulation

                logger.info(f"Starting serial simulation - {phase_name}")
                logger.info(f"Folder: {folder_path}")
                logger.info(f"Max files: {max_files if max_files else 'All'}")

                results_file = run_serial_simulation(
                    folder_path=folder_path,
                    frozen_config=ft_frozen_config,
                    dialog_text=config_text,
                    max_files=max_files,
                    phase_name=phase_name,
                    output_dir=r"C:\Users\user\Desktop\BotResults\SerialSimulation",
                    trader_output_dir=r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis",
                    csv_only=csv_only,
                    attach_logs=True,
                    custom_filename=custom_filename,
                    stop_event=stop_event,
                )
            except Exception as e:
                error = str(e)
                logger.exception(f"Serial simulation failed: {e}")
            finally:
                completion_queue.put_nowait((results_file, error))

        # Run in background thread
        sim_thread = threading.Thread(target=run_simulation, daemon=True)
        self.active_thread = sim_thread
        self._set_session_control_state()
        try:
            sim_thread.start()
        except Exception:
            self._on_serial_simulation_finished()
            raise
        self._update_ft_status(connection="File simulation", trading="Serial simulation running")
        self.after(100, self._poll_serial_simulation_completion, completion_queue)

    def _poll_serial_simulation_completion(self, completion_queue) -> None:
        """Receive worker completion on the GUI thread, independently of log traffic."""
        try:
            results_file, error = completion_queue.get_nowait()
        except queue.Empty:
            self.after(100, self._poll_serial_simulation_completion, completion_queue)
            return
        self._on_serial_simulation_finished()
        if error is not None:
            self._update_ft_status(connection="Disconnected", trading="Failed")
            self.append_log(f"Serial simulation failed: {error}")
        else:
            self.append_log(f"Serial simulation finished. Results: {results_file}")

    def _on_serial_simulation_finished(self) -> None:
        """Release the Paper controls when the selected serial run ends."""
        if not getattr(self, "_serial_simulation_active", False):
            return
        self._serial_simulation_active = False
        self.active_thread = None
        self._update_ft_status(
            connection="Disconnected",
            trading="Stopped",
        )
        self._set_session_control_state()
    
    def _update_ft_result_box(self, message, tab="live"):
        """Thread-safe update of forward test result boxes"""
        # Throttle to 1 Hz – buffer messages, flush once per second
        now = time.time()
        if now - self._last_result_update >= 1.0:
            if self._pending_messages:
                message = "".join(self._pending_messages) + message
                self._pending_messages.clear()
            self._last_result_update = now
        else:
            self._pending_messages.append(message)
            return

        try:
            target_box = None  # Initialize target_box to None
            if tab == "live" and hasattr(self, 'ft_result_box'):
                target_box = self.ft_result_box
            elif tab == "signals" and hasattr(self, 'ft_signals_box'):
                target_box = self.ft_signals_box
            elif tab == "performance" and hasattr(self, 'ft_performance_box'):
                target_box = self.ft_performance_box
            
            if target_box:
                target_box.config(state="normal")
                target_box.insert(tk.END, message)
                target_box.see(tk.END)
                target_box.config(state="disabled")
        except Exception as e:
            logger.warning(f"Failed to update forward test {tab} box: {e}")
    def _show_connection_status_alert(
        self,
        status: str,
        details: Mapping[str, Any],
    ) -> None:
        self._connection_status_queue.put(
            (str(status), dict(details))
        )

    def _drain_connection_status_queue(self) -> None:
        try:
            while True:
                status, details = (
                    self._connection_status_queue.get_nowait()
                )
                self._render_connection_status_alert(
                    status,
                    details,
                )
        except queue.Empty:
            pass

    def _render_connection_status_alert(
        self,
        status: str,
        details: Mapping[str, Any],
    ) -> None:
        try:
            message = details.get("message", "Connection status changed")
            action = details.get("action", "unknown")
            
            # Create top-level window with red background
            alert_window = tk.Toplevel(self)
            alert_window.title("Connection Status")
            alert_window.configure(bg="red")
            alert_window.geometry("500x150")
            alert_window.attributes("-topmost", True)  # Keep on top
            
            # Center the window
            alert_window.update_idletasks()
            x = (alert_window.winfo_screenwidth() // 2) - (500 // 2)
            y = (alert_window.winfo_screenheight() // 2) - (150 // 2)
            alert_window.geometry(f"500x150+{x}+{y}")
            
            # Message label with white text on red background
            message_label = tk.Label(
                alert_window,
                text=message,
                bg="red",
                fg="white",
                font=("Arial", 12, "bold"),
                wraplength=450,
                justify="center"
            )
            message_label.pack(pady=20, padx=40)
            
            # Action label
            if action == "reconnecting":
                action_text = "🔄 Attempting to reconnect..."
            elif action == "restored":
                action_text = "✅ Connection restored"
            elif action == "halted":
                action_text = "🛑 Trading halted"
            elif action == "warning":
                action_text = "⚠️ Warning: Stale price detected"
            elif action == "recovery_ack_required":
                action_text = "Recovery review required; entries paused"
            else:
                action_text = f"Status: {action}"
            
            action_label = tk.Label(
                alert_window,
                text=action_text,
                bg="red",
                fg="white",
                font=("Arial", 10),
            )
            action_label.pack(pady=12)
            
            # Auto-close after 5 seconds for non-critical messages
            if action in ["restored", "warning"]:
                alert_window.after(5000, alert_window.destroy)
            elif action == "recovery_ack_required":
                def acknowledge_recovery():
                    if self.active_trader is not None:
                        self.active_trader.request_recovery_acknowledgement()
                    alert_window.destroy()

                acknowledge_button = tk.Button(
                    alert_window,
                    text="Acknowledge Recovery Review",
                    command=acknowledge_recovery,
                    bg="darkred",
                    fg="white",
                    font=("Arial", 10, "bold"),
                )
                acknowledge_button.pack(pady=12)
            else:
                # For critical messages, add close button
                close_button = tk.Button(
                    alert_window,
                    text="Close",
                    command=alert_window.destroy,
                    bg="darkred",
                    fg="white",
                    font=("Arial", 10, "bold")
                )
                close_button.pack(pady=12)
        
        except Exception as e:
            logger.error(f"Failed to show connection alert: {e}")

    def _update_ft_status(self, connection=None, trading=None, price=None, position=None, pnl=None, tick_count=None, 
                         capital_value=None, trades_today=None, max_trades=None):
        # Throttle to 1 Hz
        now = time.time()
        if now - self._last_status_update < 1.0:
            return
        self._last_status_update = now
        """Update forward test status indicators across all interfaces"""
        try:
            if connection is not None and hasattr(self, 'ft_connection_status'):
                self.ft_connection_status.set(connection)
            # ... rest of method (keep all existing code)
            
            if trading is not None:
                if hasattr(self, 'ft_trading_status'):
                    self.ft_trading_status.set(trading)
                # Also update monitor tab status
                if hasattr(self, 'monitor_trading_status'):
                    self.monitor_trading_status.set(trading)
                    
            if price is not None and hasattr(self, 'ft_current_price'):
                self.ft_current_price.set(f"{price:.2f}" if isinstance(price, (int, float)) else str(price))
            
            if position is not None and hasattr(self, 'ft_position_status'):
                self.ft_position_status.set(position)
            
            if pnl is not None:
                pnl_text = f"{pnl:.2f}" if isinstance(pnl, (int, float)) else str(pnl)
                
                # Update main tab P&L
                if hasattr(self, 'ft_pnl_status') and hasattr(self, 'ft_pnl_label'):
                    self.ft_pnl_status.set(pnl_text)
                    # Color code P&L: green for profit, red for loss
                    if isinstance(pnl, (int, float)):
                        color = '#4CAF50' if pnl > 0 else 'red' if pnl < 0 else 'black'
                        self.ft_pnl_label.configure(foreground=color)
                
                # Update monitor tab P&L
                if hasattr(self, 'monitor_pnl_status') and hasattr(self, 'monitor_pnl_label'):
                    self.monitor_pnl_status.set(pnl_text)
                    if isinstance(pnl, (int, float)):
                        color = '#4CAF50' if pnl > 0 else 'red' if pnl < 0 else 'black'
                        self.monitor_pnl_label.configure(foreground=color)
            
            if tick_count is not None and hasattr(self, 'ft_tick_count'):
                self.ft_tick_count.set(str(tick_count))
            
            if capital_value is not None and hasattr(self, 'ft_capital_display'):
                capital_text = f"{capital_value:,.0f}" if isinstance(capital_value, (int, float)) else str(capital_value)
                self.ft_capital_display.set(capital_text)
            
            if trades_today is not None and hasattr(self, 'ft_trades_today'):
                max_val = max_trades if max_trades is not None else self.ft_max_trades_per_day.get()
                self.ft_trades_today.set(f"{trades_today}/{max_val}")
                
        except Exception as e:
            logger.warning(f"Failed to update forward test status: {e}")
        
    def _update_performance_summary(self, trader=None):
        """
        Update performance tab with comprehensive trading results.
        Throttled: max once per 5 seconds OR every 10 trades.
        """
        try:
            now = time.time()
            self._perf_trade_counter += 1
            if trader and hasattr(trader, 'position_manager'):
                self._perf_trade_counter = len(trader.position_manager.completed_trades)
            # Throttle: update if interval passed or every 10 trades
            if (now - self._last_perf_update < 5.0 and
                self._perf_trade_counter % 10 != 0):
                return
            self._last_perf_update = now

            if not hasattr(self, 'ft_performance_box'):
                return
                
            if not trader or not hasattr(trader, 'position_manager'):
                return
                
            # Get performance data from position manager
            perf_data = trader.position_manager.get_performance_summary()
            
            # Generate performance report
            performance_text = self._generate_performance_report(perf_data, trader.position_manager)
            
            # Update performance tab
            self.ft_performance_box.config(state="normal")
            self.ft_performance_box.delete(1.0, tk.END)
            self.ft_performance_box.insert(1.0, performance_text)
            self.ft_performance_box.config(state="disabled")
            
        except Exception as e:
            logger.warning(f"Failed to update performance summary: {e}")
    def _generate_performance_report(self, perf_data, position_manager):
        """Generate comprehensive performance report text"""
        
        lines = []
        lines.append("=" * 80)
        lines.append("                          PERFORMANCE SUMMARY")
        lines.append("=" * 80)
        lines.append("")
        
        # Overall Statistics
        lines.append("OVERALL STATISTICS")
        lines.append("-" * 40)
        lines.append(f"Total Trades:        {perf_data['total_trades']}")
        lines.append(f"Winning Trades:      {perf_data['winning_trades']}")
        lines.append(f"Losing Trades:       {perf_data['losing_trades']}")
        lines.append(f"Win Rate:            {perf_data['win_rate']:.1f}%")
        lines.append("")
        
        # Financial Summary
        lines.append("FINANCIAL SUMMARY")
        lines.append("-" * 40)
        lines.append(f"Total P&L:           {perf_data['total_pnl']:,.2f}")
        lines.append(f"Average Win:         {perf_data['avg_win']:,.2f}")
        lines.append(f"Average Loss:        {perf_data['avg_loss']:,.2f}")
        lines.append(f"Largest Win:         {perf_data['max_win']:,.2f}")
        lines.append(f"Largest Loss:        {perf_data['max_loss']:,.2f}")
        lines.append(f"Profit Factor:       {perf_data['profit_factor']:.2f}")
        lines.append(f"Total Commission:    {perf_data['total_commission']:,.2f}")
        lines.append("")
        
        # Dummy Capital Performance
        lines.append("DUMMY CAPITAL PERFORMANCE")
        lines.append("-" * 40)
        dummy_capital = float(
            position_manager.config["capital"]["dummy_capital"]
        )
        lines.append(f"Dummy Capital:       {dummy_capital:,.2f}")
        lines.append("")
        
        # Trade Details (if any trades exist)
        if perf_data['total_trades'] > 0:
            lines.append("RECENT TRADES")
            lines.append("-" * 40)
            
            # Show last few completed trades
            completed_trades = position_manager.completed_trades
            recent_trades = completed_trades[-5:] if len(completed_trades) > 5 else completed_trades
            
            for i, trade in enumerate(recent_trades, 1):
                result = "WIN" if trade.net_pnl > 0 else "LOSS"
                lines.append(f"Trade {len(completed_trades) - len(recent_trades) + i}: "
                           f"{result} - {trade.net_pnl:,.2f} "
                           f"(Entry: {trade.entry_price:.2f}, Exit: {trade.exit_price:.2f})")
            
            if len(completed_trades) > 5:
                lines.append(f"... and {len(completed_trades) - 5} earlier trades")
        else:
            lines.append("TRADE STATUS")
            lines.append("-" * 40)
            lines.append("No completed trades yet")
            
            # Show current position if any
            if hasattr(position_manager, 'current_position') and position_manager.current_position:
                pos = position_manager.current_position
                lines.append(f"Current Position: {pos.side} {pos.quantity} @ {pos.entry_price:.2f}")
                lines.append(f"Unrealized P&L: {pos.unrealized_pnl:,.2f}")
        
        lines.append("")
        lines.append("=" * 80)
        
        return "\n".join(lines)
    
    def _daily_risk_target(self):
        owner = getattr(self, "active_trader", None)
        if owner is not None:
            return getattr(owner, "trader", owner), False
        return None, getattr(self, "cloud_paper_active", False) or self.system_mode.get() == "CLOUD"

    def _current_daily_risk(self) -> dict:
        trader, cloud = self._daily_risk_target()
        if trader is not None:
            risk = trader.position_manager.daily_risk_status
        elif cloud:
            risk = getattr(self, "_cloud_daily_risk", {})
        else:
            return getattr(self, "_last_daily_risk", {})
        if risk.get("initialized") or risk.get("paused"):
            self._last_daily_risk = risk
        return risk

    def _refresh_daily_risk_display(self) -> None:
        risk = self._current_daily_risk()
        reason = risk.get("blocker") or risk.get("reason")
        if risk.get("initialized"):
            warning = "WARNING RETAINED | " if risk["warning"] else ""
            trusted = risk["valuation_trusted"]
            state = "ENTRIES PAUSED" if risk["paused"] or not trusted else "Allowance available"
            remaining = risk["remaining"]
            remaining_text = "unavailable" if remaining is None else f"{remaining:,.2f}"
            text = (f"{warning}{state} | Start {risk['starting_capital']:,.2f} | "
                    f"Original {risk['original_limit']:,.2f} | Authorized {risk['authorized_limit']:,.2f} | "
                    f"Assessed P&L {risk['assessed_pnl']:,.2f} | Left {remaining_text}")
            if not trusted:
                text += " | Valuation untrusted"
            if reason:
                text += " | " + reason
        else:
            text = "Daily risk: " + (reason or "waiting for session")
        self.daily_risk_label.configure(text=text)
        live_label = getattr(self, "live_daily_risk_label", None)
        if live_label is not None:
            live_label.configure(text=text)
        self.after(500, self._refresh_daily_risk_display)

    def _authorize_daily_risk(self) -> None:
        import uuid
        trader, cloud = self._daily_risk_target()
        risk = self._current_daily_risk()
        if not risk.get('warning'):
            messagebox.showinfo("Daily Allowance", "There is no daily risk warning to review.")
            return
        amount = simpledialog.askfloat("Additional Daily Allowance",
            f"Original allowance: {risk['original_limit']:,.2f}\n"
            f"Authorized allowance: {risk['authorized_limit']:,.2f}\n"
            "Enter the ADDITIONAL monetary amount you authorize:", parent=self, minvalue=0.01)
        if amount is None:
            return
        from myQuant.core.daily_risk import DailyRisk
        try:
            amount = DailyRisk.positive(amount, "additional allowance")
        except ValueError as exc:
            messagebox.showerror("Daily Allowance", str(exc))
            return
        if not messagebox.askyesno("Confirm Additional Allowance",
                f"Increase today's authorized loss allowance by {amount:,.2f}?\n"
                "The original warning will remain visible.", parent=self):
            return
        if self._daily_risk_target() != (trader, cloud):
            messagebox.showinfo("Daily Allowance", "The active session changed. Review its daily risk before authorizing.")
            return
        payload = {"amount": amount, "request_id": uuid.uuid4().hex,
                   "trading_date": risk["trading_date"]}
        if cloud:
            self._send_risk_command("/risk/allowance", payload)
        elif trader is not None and trader.is_running:
            trader.request_daily_allowance(amount, payload["request_id"], payload["trading_date"])
            logger.info("Daily allowance queued date=%s request_id=%s amount=%s",
                        payload["trading_date"], payload["request_id"], amount)
        else:
            messagebox.showinfo("Daily Allowance", "No active engine. Authorization was not submitted.")

    def _acknowledge_daily_recovery(self) -> None:
        trader, cloud = self._daily_risk_target()
        if not messagebox.askyesno("Recovery Review",
                "Have you reviewed the recovered position?\n"
                "This does not increase the daily allowance.", parent=self):
            return
        if self._daily_risk_target() != (trader, cloud):
            messagebox.showinfo("Recovery Review", "The active session changed. Review recovery again.")
            return
        if cloud:
            self._send_risk_command("/recovery/ack", {})
        elif trader is not None and trader.is_running:
            trader.request_recovery_acknowledgement()

    def _send_risk_command(self, route: str, payload: dict) -> None:
        def worker() -> None:
            try:
                response = requests.post(f"{CLOUD_URL}{route}", json=payload, timeout=5)
                response.raise_for_status()
                self.after(0, self.append_log, "Risk command queued; verify the updated daily risk status.")
            except Exception as exc:
                self.after(0, messagebox.showerror, "Risk command", str(exc))
        threading.Thread(target=worker, daemon=True).start()

    def _ft_force_broker_reconciliation(self):
        trader = self.active_trader
        if trader is None or not trader.is_running:
            messagebox.showinfo(
                "Broker Reconciliation",
                "No active trading session is running.",
            )
            return
        if trader.config["run_profile"] != "STREAM_LIVE":
            messagebox.showinfo(
                "Broker Reconciliation",
                "Broker reconciliation applies only to STREAM_LIVE.",
            )
            return
        trader.request_force_reconciliation()
        broker = trader.broker_account_status(now()).summary()
        positions = ", ".join(f"{row['symbol']} {row['net_quantity']:+d}" for row in broker["positions"] or ())
        working = ", ".join(f"{row['order_id']} ({row['status']})" for row in broker["working_orders"] or ())
        status = "Verified" if broker["verified"] else broker["blocker"]
        observed = broker["observed_at"]
        if observed:
            label = "observed" if broker["current"] else "last verified"
            status = f"{status} | {label} {observed} | position {positions or 'zero'} | working {working or 'none'}"
        self._update_ft_result_box(
            f"Broker {status}\nBroker reconciliation requested.\n",
            "live",
        )

    def _request_active_session_exit(
        self,
        *,
        expected_profiles=None,
        confirm: bool = True,
    ) -> bool:
        """Request an engine-owned exit without exporting on the GUI thread."""
        trader = getattr(self, "active_trader", None)
        if trader is None:
            if confirm:
                messagebox.showinfo(
                    "No Active Session",
                    "No trading session is currently running.",
                )
            return False

        profile = trader.config["run_profile"]
        if expected_profiles is not None and profile not in expected_profiles:
            messagebox.showerror(
                "Different Session Active",
                f"The active session is {profile}; use its matching exit control.",
            )
            return False

        rehearsal = getattr(trader, "is_live_rehearsal", False) is True
        mode_label = "Live rehearsal" if rehearsal else (
            "Live" if profile == RunProfile.STREAM_LIVE.value else "Paper")
        exit_detail = ("This stops monitoring. Existing Angel One orders and positions require "
                       "management at the broker." if rehearsal else
                       "The bot will block new entries, flatten any open position using "
                       "a trusted price, disconnect the feed, flush telemetry, and export "
                       "the workbook before reporting completion.")
        if confirm and not messagebox.askyesno(
            f"Confirm {mode_label} Exit",
            f"Exit the {mode_label.lower()} session?\n\n{exit_detail}",
            icon="warning",
        ):
            logger.info("Session exit cancelled by the user")
            return False

        reason = f"Manual {mode_label} Session Exit"
        self._update_ft_status(
            connection="Disconnecting...",
            trading="Stopping safely...",
        )
        self._update_ft_result_box(
            f"{reason} requested; waiting for graceful completion.\n",
            "live",
        )
        queued = trader.stop(reason=reason)
        if not queued and not trader.wait_until_stopped(timeout=0):
            logger.warning(
                "Session exit could not be queued because the engine is not running"
            )
        self._set_session_control_state()
        return queued

    def _on_trading_session_finished(self, trader: Optional[LiveTrader]) -> None:
        """Publish the engine's final result and then release GUI references."""
        if getattr(self, "active_trader", None) is not trader:
            return
        self._live_rehearsal_starting = False
        if trader is None:
            self.active_thread = None
            self._set_session_control_state()
            return

        if getattr(trader, "is_live_rehearsal", False) is True:
            details = "\n".join(trader.finalization_errors)
            if not details:
                details = ("Broker account verified flat and settled."
                           if trader.wait_until_stopped(timeout=0) else "Startup did not complete.")
            self._update_ft_result_box(f"Live rehearsal stopped. {details}\n", "live")
        else:
            if trader.last_export_path:
                self._update_ft_result_box(
                    f"Workbook exported:\n  {trader.last_export_path}\n",
                    "live",
                )
            if trader.finalization_errors:
                self._update_ft_result_box(
                    "Session ended with finalization errors:\n"
                    + "\n".join(f"  {error}" for error in trader.finalization_errors)
                    + "\n",
                    "live",
                )
            elif not trader.last_export_path:
                self._update_ft_result_box(
                    "Session ended before a workbook could be created.\n",
                    "live",
                )

        self._update_ft_status(
            connection="Disconnected",
            trading="Stopped",
        )
        self.active_trader = None
        self.active_thread = None
        self.forward_test_results = None
        self._set_session_control_state()
        logger.info(
            "Trading session lifecycle completed | workbook=%s | errors=%d",
            trader.last_export_path or "NONE",
            len(trader.finalization_errors),
        )

        if getattr(self, "_close_after_session_stop", False):
            self.save_user_preferences()
            self.destroy()

    def _ft_stop_forward_test(self):
        """Compatibility exit control used by the strategy tab."""
        return self._request_active_session_exit()
    
    def _ft_export_results(self):
        """Export current forward test results using background thread for GUI responsiveness"""
        try:
            if not hasattr(self, 'active_trader') or not self.active_trader:
                messagebox.showinfo("No Results", "No active forward test results to export.\nPlease run a forward test first.")
                return
            
            # Check if ForwardTestResults instance exists
            if not hasattr(self.active_trader, 'results_exporter') or not self.active_trader.results_exporter:
                messagebox.showerror("Export Error", "Results exporter not available.\nPlease restart the forward test.")
                return
            
            # Show progress indication
            self._update_ft_result_box("Starting Excel export in background...\n", "live")
            
            # Start background export
            worker = self.active_trader.results_exporter.export_results()
            logger.info("Started background Excel export")
            
            # Define completion handler
            def on_export_done():
                """Called when export is complete"""
                self._update_ft_result_box("Excel export completed successfully\n", "live")
                self.after(0, lambda: messagebox.showinfo("Export Complete", "Forward test results have been exported to Excel."))
            
            # Monitor completion in background
            from threading import Thread
            monitor_thread = Thread(target=lambda: (worker.join(), on_export_done()), daemon=True)
            monitor_thread.start()
                
        except Exception as e:
            logger.exception(f"Export initiation failed: {e}")
            messagebox.showerror("Export Error", f"Failed to start export:\n{e}")
            self._update_ft_result_box(f"Export error: {e}\n", "live")

    def _show_config_review_dialog(self, config, data_source_msg, data_detail_msg, warning_msg, confirm_button_text="Start Forward Test"):
        """Show comprehensive configuration review dialog before starting forward test"""
        

        # Create dialog window
        dialog = tk.Toplevel(self)
        dialog.title("F38-B | File Paper Review" if "file_policy" in config else "Configuration Review")
        dialog.geometry("800x600")
        dialog.resizable(False, False)
        dialog.transient(self)
        dialog.grab_set()
        
        # Center the dialog
        dialog.update_idletasks()
        x = (dialog.winfo_screenwidth() // 2) - (400)
        y = (dialog.winfo_screenheight() // 2) - (300)
        dialog.geometry(f"800x600+{x}+{y}")
        
        # Main frame
        main_frame = ttk.Frame(dialog)
        main_frame.pack(fill='both', expand=True, padx=40, pady=20)
        
        # Build configuration text (safe now after validation)
        config_text = self._build_config_summary(config, data_source_msg, data_detail_msg, warning_msg)
        
        # Text widget to display configuration
        text_widget = tk.Text(main_frame, wrap=tk.WORD, font=('Consolas', 10))
        text_widget.pack(fill='both', expand=True, pady=(0, 15))
        text_widget.insert(1.0, config_text)
        text_widget.config(state='disabled')
        
        # Buttons frame
        button_frame = ttk.Frame(main_frame)
        button_frame.pack(fill='x')
        
        # Result variable
        self.dialog_result = False
        
        def on_confirm():
            self.dialog_result = True
            dialog.destroy()
            
        def on_cancel():
            self.dialog_result = False
            dialog.destroy()
        
        # Buttons
        ttk.Button(button_frame, text="Cancel", command=on_cancel).pack(side='right', padx=(10, 0))
        ttk.Button(button_frame, text=confirm_button_text, command=on_confirm).pack(side='right')

        # Wait for dialog to close
        dialog.wait_window()
        
        return self.dialog_result



    def _build_config_summary(self, config, data_source_msg, data_detail_msg, warning_msg):
        """Build a comprehensive configuration summary with hierarchical formatting (Fail-Fast & Agnostic)"""
        lines = []
        lines.append("=" * 100)
        lines.append("                                FORWARD TEST CONFIGURATION REVIEW")
        lines.append("=" * 100)
        lines.append(f"DATA SOURCE:      {data_source_msg}")
        lines.append(f"DETAILS:          {data_detail_msg}")
        lines.append(f"WARNINGS:         {warning_msg if warning_msg else 'None'}")
        lines.append("-" * 100)
        lines.append(f"{'CONFIGURATION ELEMENT':<50} | {'VALUE / STATUS'}")
        lines.append("-" * 100)

        def add_item(label, value, is_section=True):
            bullet = "●" if is_section else "○"
            lines.append(f"{bullet} {label:<48} | {value}")

        instr = config['instrument']
        session = config['session']
        risk = config['risk']
        cap = config['capital']
        strat = config['strategy']

        if "file_policy" in config:
            policy = config["file_policy"]
            add_item("FILE POLICY", f"{policy['name']}  /  FILE_PAPER")
            # Compare for display only. Execution receives the reviewed frozen object.
            baseline = config_to_json_dict(
                create_config_from_defaults(RunProfile.FILE_PAPER, file_policy=policy["name"])
            )
            effective = config_to_json_dict(config)
            changes = [key for section in ("capital", "risk", "strategy", "session")
                       for key, value in baseline[section].items() if effective[section].get(key) != value]
            if changes:
                add_item("Edited settings", ", ".join(changes), False)
            add_item("PARENT", "Weak setup veto, recovery-based reserve", False)
            add_item("APPLE absent recovery subset",
                     f"{policy['apple_absent']['fraction']:.0%} of ordinary size", False)
            add_item("First trade cap", f"{risk['first_trade_lots']} lots", False)
            add_item("Daily budget excluding reserve",
                     f"INR {cap['dummy_capital'] * risk['daily_loss_limit_percent'] / 100:,.2f}", False)
            config_id = calculate_config_hash(config)[:16]
            if config["data_source"]["filepath"]:
                add_item("Frozen configuration ID", config_id, False)
            else:
                add_item("Batch configuration ID", config_id, False)
                add_item("Individual configuration ID", "See Run Metadata in each workbook", False)
        elif config["run_profile"] == RunProfile.FILE_PAPER.value:
            add_item("FILE POLICY", STANDARD_FILE_POLICY)

        # 1. SESSION & INSTRUMENT
        add_item("SESSION & INSTRUMENT", f"{instr['symbol']} ({instr['exchange']})")
        zones = risk["zone_sizing"]
        add_item("Three-zone sizing", (
            f"ON   A reserve INR {zones['special_reserve']:,.0f}   C {zones['zone_c_fraction']:.0%}   "
            f"Risk buffer {zones['reserve_points']:g} pt" if zones["enabled"] else "OFF"), False)
        if config["run_profile"] in ("FILE_PAPER", "STREAM_PAPER"):
            add_item("Observe F3.2 zones", "ON - Report only" if
                     zones.get("f32_observation", {}).get("enabled") else "OFF", False)
        if config["run_profile"] == RunProfile.FILE_PAPER.value:
            mode = "ON - Enforce vetoes" if config["file_apple_protection"] else "OFF - Warn only"
            add_item("APPLE entry protection (1D + 2C)", mode, False)
        add_item("Session start", f"{session['start_hour']:02d}:{session['start_min']:02d}", False)
        add_item(
            "Session exit cutoff",
            f"{session_exit_cutoff(session):%H:%M} ({session['end_hour']:02d}:{session['end_min']:02d} "
            f"less {session['end_buffer_minutes']} min, {session['timezone']})",
            False,
        )
        if config["run_profile"] == "STREAM_PAPER":
            paper_limit = "1 hour from engine startup" if config.get("paper_one_hour_limit") else "Off"
            add_item("Live Paper run limit", paper_limit, False)
        add_item("Startup Warmup", f"{session['startup_warmup_minutes']} minutes", False)
        if session['trade_block_enabled']:
            blocks = [f"{b['start_hour']:02d}:{b['start_min']:02d}-{b['end_hour']:02d}:{b['end_min']:02d}" for b in session['trade_blocks']]
            add_item("Active Trade Blocks", ", ".join(blocks), False)
        
        # 2. RISK & CAPITAL
        lines.append("")
        if cap["kind"] == "DUMMY":
            add_item(
                "RISK & CAPITAL MANAGEMENT",
                f"Dummy Capital: {cap['dummy_capital']:,.2f}",
            )
        else:
            add_item(
                "RISK & CAPITAL MANAGEMENT",
                "Available Capital: broker-derived",
            )
        per_trade_cap = risk['risk_per_trade_percent']
        add_item("Per-trade sizing cap", "Off" if float(per_trade_cap) == 0 else f"{per_trade_cap}%", False)
        add_item("Daily loss cap", f"{risk['daily_loss_limit_percent']}% of starting capital", False)
        add_item("Daily Limits", f"Max {risk['max_positions_per_day']} trades", False)
        
        # SL and TP
        add_item("Base Stop Loss", f"{risk['base_sl_points']} points", False)
        tp_points = risk['tp_points']
        tp_percents = risk['tp_percents']
        cts_timers = risk.get('cts_timers_seconds', [])
        if tp_points:
            summary_parts = []
            for i, p in enumerate(tp_points):
                if i < len(tp_percents):
                    leg_label = "Entry→TP1" if i == 0 else f"TP{i}→TP{i+1}"
                    cts_label = f", CTS={cts_timers[i]}s" if i < len(cts_timers) else ""
                    summary_parts.append(f"L{i+1} {leg_label}: {p}pts({int(tp_percents[i]*100)}%){cts_label}")
            add_item("Take Profit Plan", ", ".join(summary_parts), False)

        add_item(
            "Cascading CTS",
            "ENABLED" if risk.get('cascading_cts_enabled', False) else "DISABLED",
            False
        )

        if risk['use_trail_stop']:
            add_item("Trailing Stop", f"Activation={risk['trail_activation_points']}, Distance={risk['trail_distance_points']}", False)

        # 3. MAX LOTS CAP (Hierarchical)
        lines.append("")
        enabled = "ENABLED" if risk['max_lots_enabled'] else "DISABLED"
        add_item("MAX LOTS CAP", enabled)
        if risk['max_lots_enabled']:
            add_item("Max Lots Cap| Default Limit", f"{risk['max_lots']} lots", False)
            if risk['max_lots_cap_on_loss_enabled']:
                add_item("Max Lots Cap| Max lots on loss", f"{risk['max_lots_on_loss']} lots (Active if PnL < 0)", False)

        # 4. ENTRY FILTERS & LOGIC
        lines.append("")
        logic = []
        if strat['use_ema_crossover']: logic.append(f"EMA({strat['fast_ema']}/{strat['slow_ema']})")
        if strat['use_macd']: logic.append("MACD")
        if strat['use_vwap']: logic.append("VWAP")
        add_item("ENTRY FILTERS & LOGIC", ", ".join(logic) if logic else "N/A")
        add_item("Entry Confirmation", f"{strat['consecutive_green_bars']} Consecutive Green Ticks", False)

        # 5. MOMENTUM ENTRY FILTER (Hierarchical)
        lines.append("")
        enabled = "ENABLED" if risk['momentum_entry_filter_enabled'] else "DISABLED"
        add_item("MOMENTUM ENTRY FILTER", enabled)
        if risk['momentum_entry_filter_enabled']:
            add_item("Momentum Entry Filter| Strength", f"> {risk['momentum_entry_min_strength']}", False)
            add_item("Momentum Entry Filter| Decay Hysteresis", "ENABLED" if risk.get('momentum_decay_hysteresis_enabled', False) else "DISABLED", False)
            add_item("Momentum Entry Filter| Time Window Mode", "60s Time-based" if risk.get('enable_optimized_momentum', False) else "Tick-based", False)
            add_item("Momentum Entry Filter| Phase Detection", "ENABLED" if risk['momentum_phase_detection_enabled'] else "DISABLED", False)
            add_item("Momentum Entry Filter| APML", "ENABLED" if risk['momentum_apml_enabled'] else "DISABLED", False)

        # 6. DIRECTION FILTERS
        lines.append("")
        enabled = "ENABLED" if risk['direction_filter_enabled'] else "DISABLED"
        add_item("DIRECTION FILTER", enabled)
        if risk['direction_filter_enabled']:
            add_item("Direction Filter| Bucket", f"{risk['direction_filter_bucket_minutes']} min", False)
            add_item("Direction Filter| Reference", f"{risk['direction_filter_reference_type']}", False)

        # if risk['adv_direction_filter_enabled']:
        #     add_item("ADF (FAST)", f"Max Down Velocity: {risk['adv_direction_filter_max_downward_velocity']}x ATR")
        # if risk['adv_direction_filter_slow_drift_enabled']:
        #     add_item("SDG (SLOW)", f"Max Drift Velocity: {risk['adv_direction_filter_slow_drift_velocity']}x ATR")
        if risk['adv_direction_filter_enabled']:
            add_item("ADF (FAST)", f"ROC Period: {risk['adv_direction_filter_roc_period']} ticks | Max Down Velocity: {risk['adv_direction_filter_max_downward_velocity']}x ATR")
        if risk['adv_direction_filter_slow_drift_enabled']:
            add_item("SDG (SLOW)", f"ROC Period: {risk['adv_direction_filter_slow_roc_period']} ticks (~{risk['adv_direction_filter_slow_roc_period']/60:.0f} min) | Max Drift Velocity: {risk['adv_direction_filter_slow_drift_velocity']}x ATR")

        # 8. EXIT FILTERS
        lines.append("")
        add_item("EXIT FILTERS & RECOVERY", "ACTIVE")
        if risk['price_above_exit_filter_enabled']:
            add_item("Price Above Exit", f"Buffer={risk['price_buffer_points']}, Timeout={risk['filter_duration_seconds']}s", False)
            pae_patterns = risk.get('pae_trigger_patterns', [])
            for idx, pattern in enumerate(pae_patterns):
                if not pattern.get('enabled', True):
                    continue
                family_or_outcomes = pattern.get('family') or ",".join(pattern.get('outcomes', []))
                add_item(
                    f"PAE Pattern {idx+1}",
                    f"{pattern.get('label', 'UNNAMED')} | "
                    f"{pattern.get('pattern_type', 'count_in_window')} | "
                    f"{family_or_outcomes} | "
                    f"{pattern.get('threshold', '?')}/{pattern.get('lookback', '?')} | "
                    f"Anchor={pattern.get('anchor_mode', 'max_exit_price')}",
                    False
                )
        if risk.get('mfp_enabled'):
            add_item("MFP Filter", f"Buffer={risk['mfp_buffer_points']}, Timeout={risk['mfp_filter_duration_seconds']}s", False)
        if risk['momentum_exit_filter_enabled']:
            add_item("Momentum Exit", f"Min Quality={risk['momentum_exit_min_quality']}%", False)
        if risk['sl_position_sizing_enabled']:
            add_item("SL Recovery Sizing", f"Reduce to {risk['SL_position_size_pct']}% for {risk['sl_position_sizing_duration_seconds']}s", False)
        if risk.get('bsl_precursor_sizing_enabled', False):
            add_item("BSL Precursor Sizing", "ENABLED", False)
            bsl_patterns = risk.get('bsl_trigger_patterns', [])
            for idx, pattern in enumerate(bsl_patterns):
                if not pattern.get('enabled', True):
                    continue
                family_or_outcomes = pattern.get('family') or ",".join(pattern.get('outcomes', []))
                add_item(
                    f"BSL Pattern {idx+1}",
                    f"{pattern.get('label', 'UNNAMED')} | "
                    f"{pattern.get('pattern_type', 'count_in_window')} | "
                    f"{family_or_outcomes} | "
                    f"{pattern.get('threshold', '?')}/{pattern.get('lookback', '?')} | "
                    f"Level={pattern.get('level', '?')} | "
                    f"Priority={pattern.get('priority', 100)}",
                    False
                )

        if risk.get('adaptive_stop_loss_enabled', False):
            add_item(
                "Adaptive Stop Loss",
                f"ENABLED | Default Base SL={risk.get('adaptive_stop_loss_default_points', '?')}",
                False
            )
            adaptive_sl_patterns = risk.get('adaptive_stop_loss_trigger_patterns', [])
            for idx, pattern in enumerate(adaptive_sl_patterns):
                if not pattern.get('enabled', True):
                    continue
                family_or_outcomes = pattern.get('family') or ",".join(pattern.get('outcomes', []))
                add_item(
                    f"Adaptive SL Pattern {idx+1}",
                    f"{pattern.get('label', 'UNNAMED')} | "
                    f"{pattern.get('pattern_type', 'count_in_window')} | "
                    f"{family_or_outcomes} | "
                    f"{pattern.get('threshold', '?')}/{pattern.get('lookback', '?')} | "
                    f"Override SL={pattern.get('base_sl_override_points', '?')} | "
                    f"Priority={pattern.get('priority', 100)}",
                    False
                )
        if risk['trade_time_limit_enabled']:
            add_item("Trade Time Limit", f"Auto-close at {risk['trade_time_limit_minutes']} min", False)

        lines.append("-" * 100)
        lines.append("                     PLEASE REVIEW CAREFULLY BEFORE STARTING TEST")
        lines.append("=" * 100)
        return "\n".join(lines)

    def _ft_open_status_monitor(self):
        """Open status monitor window for detailed real-time monitoring"""
        try:
            # Check if status window already exists
            if hasattr(self, 'status_window') and self.status_window.winfo_exists():
                self.status_window.lift()
                self.status_window.focus()
                return
                
            # Create status monitor window
            self.status_window = tk.Toplevel(self)
            self.status_window.title("🚀 Forward Test - Live Status Monitor")
            self.status_window.geometry("800x600")
            self.status_window.minsize(600, 400)
            
            # Create tabbed interface in status window
            monitor_notebook = ttk.Notebook(self.status_window)
            monitor_notebook.pack(fill='both', expand=True, padx=10, pady=12)
            
            # Live Updates Tab
            live_frame = ttk.Frame(monitor_notebook)
            monitor_notebook.add(live_frame, text="📊 Live Updates")
            
            live_frame.columnconfigure(0, weight=1)
            live_frame.rowconfigure(0, weight=1)
            
            # Initialize text boxes if they don't exist yet
            if not hasattr(self, 'ft_result_box'):
                self.ft_result_box = tk.Text(live_frame, height=20, state='disabled', wrap='word', font=('Consolas', 14))
                ft_results_scroll = ttk.Scrollbar(live_frame, orient="vertical", command=self.ft_result_box.yview)
                self.ft_result_box.configure(yscrollcommand=ft_results_scroll.set)
                
                self.ft_result_box.grid(row=0, column=0, sticky='nsew', padx=(0,2))
                ft_results_scroll.grid(row=0, column=1, sticky='ns')

            # Signals Tab
            signals_frame = ttk.Frame(monitor_notebook)
            monitor_notebook.add(signals_frame, text="🎯 Trading Signals")
            
            signals_frame.columnconfigure(0, weight=1)
            signals_frame.rowconfigure(0, weight=1)
            
            if not hasattr(self, 'ft_signals_box'):
                self.ft_signals_box = tk.Text(signals_frame, height=20, state='disabled', wrap='word', font=('Consolas', 14))
                signals_scroll = ttk.Scrollbar(signals_frame, orient="vertical", command=self.ft_signals_box.yview)
                self.ft_signals_box.configure(yscrollcommand=signals_scroll.set)
                
                self.ft_signals_box.grid(row=0, column=0, sticky='nsew', padx=(0,2))
                signals_scroll.grid(row=0, column=1, sticky='ns')

            # Performance Tab
            perf_frame = ttk.Frame(monitor_notebook)
            monitor_notebook.add(perf_frame, text="📈 Performance")
            
            perf_frame.columnconfigure(0, weight=1)
            perf_frame.rowconfigure(0, weight=1)
            
            if not hasattr(self, 'ft_performance_box'):
                self.ft_performance_box = tk.Text(perf_frame, height=20, state='disabled', wrap='word', font=('Consolas', 14))
                perf_scroll = ttk.Scrollbar(perf_frame, orient="vertical", command=self.ft_performance_box.yview)
                self.ft_performance_box.configure(yscrollcommand=perf_scroll.set)
                
                self.ft_performance_box.grid(row=0, column=0, sticky='nsew', padx=(0,2))
                perf_scroll.grid(row=0, column=1, sticky='ns')
                
            # Set window close behavior
            self.status_window.protocol("WM_DELETE_WINDOW", lambda: self.status_window.destroy())
            
        except Exception as e:
            logger.error(f"Error opening status monitor: {e}")
            messagebox.showerror("Status Monitor Error", f"Failed to open status monitor: {e}")

    def _ft_demo_updates(self):
        """Demo method to show how live updates work (for testing purposes)"""
        try:
            import time
            import random
            
            # Simulate connection process
            self._update_ft_status(connection="🟡 Connecting...")
            self._update_ft_result_box("📡 Establishing connection to SmartAPI...\n", "live")
            
            time.sleep(1)
            
            # Simulate successful connection
            self._update_ft_status(
                connection="🟢 Connected", 
                trading="▶️ Active",
                price=45250.50
            )
            self._update_ft_result_box("✅ Connected successfully! Starting tick data stream...\n", "live")
            
            # Simulate some trading signals
            signals = [
                "🟢 BUY Signal: EMA Crossover detected at 45251.25",
                "📊 MACD: Bullish crossover confirmed",
                "⚡ RSI: 45.2 (Neutral zone)",
                "📈 VWAP: Price above VWAP - Bullish bias"
            ]
            
            for signal in signals:
                self._update_ft_result_box(f"{signal}\n", "signals")
                time.sleep(0.5)
            
            # Simulate position entry
            self._update_ft_status(
                position="📈 LONG 25 qty @ 45251.25",
                pnl=-15.50  # Initial negative due to spread
            )
            
            self._update_ft_result_box("🚀 Position OPENED: LONG 25 @ 45251.25\n", "live")
            self._update_ft_result_box("📊 Initial Performance: Entry complete, monitoring for targets...\n", "performance")
            
            # Simulate some price movement and tick updates
            base_price = 45251.25
            tick_count = 0
            
            for i in range(10):
                # Simulate price movement
                price_change = random.uniform(-5, 8)  # Slight upward bias
                new_price = base_price + price_change
                tick_count += 1
                
                # Calculate P&L (assuming 25 qty)
                pnl = (new_price - base_price) * 25
                
                self._update_ft_status(
                    price=new_price,
                    pnl=pnl,
                    tick_count=tick_count
                )
                
                if i % 3 == 0:  # Update log every few ticks
                    self._update_ft_result_box(f"📊 Tick {tick_count}: {new_price:.2f} | P&L: {pnl:.2f}\n", "live")
                
                base_price = new_price
                time.sleep(0.3)
            
            # Simulate exit
            final_pnl = pnl
            self._update_ft_status(
                position="📭 No Position",
                pnl=final_pnl
            )
            
            self._update_ft_result_box(f"🎯 Position CLOSED: Final P&L: {final_pnl:.2f}\n", "live")
            self._update_ft_result_box(f"📈 Trade Summary: +{final_pnl:.2f} in {tick_count} ticks\n", "performance")
            
        except Exception as e:
            logger.exception(f"Demo updates failed: {e}")
            self._update_ft_result_box(f"❌ Demo error: {e}\n", "live")

    def _on_closing(self):
        """
        Handle window close event with confirmation dialog.
        
        Warns user if forward test is running and confirms intention to close.
        Stops active trader if user confirms closure.
        """
        trader = getattr(self, "active_trader", None)
        if getattr(self, "_live_rehearsal_starting", False) and trader is None:
            messagebox.showinfo("Live Rehearsal", "Wait for rehearsal startup to finish before closing.")
            return
        # Save preferences before closing
        self.save_user_preferences()

        # Check if forward test is running
        is_running = hasattr(self, 'active_trader') and self.active_trader is not None
        
        if is_running:
            # Show warning with details about running bot
            response = messagebox.askyesno(
                "Confirm Close",
                "Stop the live rehearsal and close the GUI? Existing Angel One positions "
                "and orders require management at the broker."
                if getattr(trader, "is_live_rehearsal", False) is True else
                "⚠️ WARNING: Forward test is currently running!\n\n"
                "Closing the GUI will:\n"
                "• Stop the trading bot immediately\n"
                "• Close all active positions\n"
                "• Export current results\n\n"
                "Do you wish to close and stop the bot?",
                icon='warning'
            )
            
            if response:
                # Keep the window alive until flatten, disconnect, and export finish.
                logger.info(
                    "User confirmed GUI closure - requesting graceful session exit"
                )
                self._close_after_session_stop = True
                if not self._request_active_session_exit(confirm=False):
                    trader = getattr(self, "active_trader", None)
                    if trader is None or trader.wait_until_stopped(timeout=0):
                        self.destroy()
            else:
                # User cancelled - do nothing
                logger.info("User cancelled GUI closure - keeping bot running")
                return
        else:
            # No active trading - confirm close without warning
            response = messagebox.askyesno(
                "Confirm Close",
                "Are you sure you want to close the application?",
                icon='question'
            )
            
            if response:
                logger.info("User confirmed GUI closure - no active trading")
                self.destroy()
            else:
                logger.info("User cancelled GUI closure")
                return

    # ==============================================================
    # Modular Trigger Pattern Helpers
    # ==============================================================
    def _restore_modular_trigger_state_from_risk_config(self, risk_cfg):
        """
        Restore modular trigger families and pattern lists from a risk config dict
        into FT GUI state, then rebuild any live dynamic editors if they exist.

        This is used by both:
        - runtime_config-driven startup flow
        - legacy apply-preferences path
        """
        if not isinstance(risk_cfg, dict):
            return

        # Restore shared family map first
        if 'trigger_pattern_families' in risk_cfg and isinstance(risk_cfg['trigger_pattern_families'], dict):
            self.ft_trigger_pattern_families = copy.deepcopy(risk_cfg['trigger_pattern_families'])

        # Restore module-local pattern lists
        if 'bsl_trigger_patterns' in risk_cfg and isinstance(risk_cfg['bsl_trigger_patterns'], list):
            self.ft_bsl_trigger_patterns = copy.deepcopy(risk_cfg['bsl_trigger_patterns'])

        if 'pae_trigger_patterns' in risk_cfg and isinstance(risk_cfg['pae_trigger_patterns'], list):
            self.ft_pae_trigger_patterns = copy.deepcopy(risk_cfg['pae_trigger_patterns'])

        if 'adaptive_stop_loss_trigger_patterns' in risk_cfg and isinstance(risk_cfg['adaptive_stop_loss_trigger_patterns'], list):
            self.ft_adaptive_stop_loss_trigger_patterns = copy.deepcopy(
                risk_cfg['adaptive_stop_loss_trigger_patterns']
            )

        if 'reentry_trigger_patterns' in risk_cfg and isinstance(risk_cfg['reentry_trigger_patterns'], list):
            self.ft_reentry_trigger_patterns = copy.deepcopy(
                risk_cfg['reentry_trigger_patterns']
            )

        # Rebuild row editors only if the UI containers already exist
        # (safe both before and after widget creation)
        try:
            if getattr(self, "_bsl_trigger_pattern_rows_container", None) is not None:
                self._rebuild_bsl_trigger_pattern_rows()
        except Exception:
            pass

        try:
            if getattr(self, "_pae_trigger_pattern_rows_container", None) is not None:
                self._rebuild_pae_trigger_pattern_rows()
        except Exception:
            pass

        try:
            if getattr(self, "_reentry_trigger_pattern_rows_container", None) is not None:
                self._rebuild_reentry_trigger_pattern_rows()
        except Exception:
            pass

        try:
            if getattr(self, "_adaptive_sl_trigger_pattern_rows_container", None) is not None:
                self._rebuild_adaptive_sl_trigger_pattern_rows()
        except Exception:
            pass
    def _default_trigger_pattern_family(self):
        return {
            "name": "new_family",
            "outcomes": "CTS1,CTS2,BSL,TSL"
        }

    def _default_bsl_trigger_pattern(self):
        return {
            "enabled": True,
            "label": "NEW_BSL_PATTERN",
            "pattern_type": "count_in_window",
            "family": "failure_family",
            "lookback": 5,
            "threshold": 2,
            "level": 1,
            "priority": 100
        }

    def _default_pae_trigger_pattern(self):
        return {
            "enabled": True,
            "label": "NEW_PAE_PATTERN",
            "pattern_type": "count_in_window",
            "family": "failure_family",
            "lookback": 5,
            "threshold": 3,
            "anchor_mode": "max_exit_price",
            "priority": 100
        }

    def _default_reentry_trigger_pattern(self):
        return {
            "enabled": True,
            "label": "NEW_REENTRY_PATTERN",
            "pattern_type": "count_in_window",
            "family": "failure_family",
            "lookback": 3,
            "threshold": 2,
            "level": 1,
            "priority": 100
        }

    def _default_adaptive_sl_trigger_pattern(self):
        return {
            "enabled": True,
            "label": "NEW_ADAPTIVE_SL_PATTERN",
            "pattern_type": "count_in_window",
            "family": "failure_family",
            "lookback": 5,
            "threshold": 2,
            "priority": 100,
            "base_sl_override_points": 10.0
        }

    def _get_trigger_pattern_family_names(self):
        try:
            names = list(self.ft_trigger_pattern_families.keys())
            return names if names else ["failure_family"]
        except Exception:
            return ["failure_family"]

    def _normalize_family_outcomes_text(self, text):
        parts = [p.strip().upper() for p in str(text).split(",")]
        return [p for p in parts if p]

    def _serialize_family_outcomes_text(self, outcomes):
        if isinstance(outcomes, list):
            return ",".join(str(x).upper() for x in outcomes)
        return str(outcomes)

    def _refresh_trigger_pattern_family_dropdowns(self):
        """
        Rebuild all pattern editors so their family dropdowns reflect the
        current trigger-pattern family map.
        """
        self._rebuild_bsl_trigger_pattern_rows()
        self._rebuild_pae_trigger_pattern_rows()
        self._rebuild_reentry_trigger_pattern_rows()
        self._rebuild_adaptive_sl_trigger_pattern_rows()

    def _open_trigger_pattern_family_editor(self):
        """
        Modal editor for trigger pattern families.
        Families are stored as:
            self.ft_trigger_pattern_families = {
                "failure_family": ["CTS1", "CTS2", "BSL", "TSL"]
            }
        """
        dialog = tk.Toplevel(self)
        dialog.title("Trigger Pattern Families")
        dialog.transient(self)
        dialog.grab_set()
        dialog.resizable(True, True)
        dialog.geometry("760x420")

        container = ttk.Frame(dialog, padding=10)
        container.pack(fill="both", expand=True)
        container.columnconfigure(0, weight=1)

        ttk.Label(
            container,
            text="Trigger Pattern Families",
            style="SectionHeader.TLabel"
        ).grid(row=0, column=0, sticky="w", pady=(0, 6))

        ttk.Label(
            container,
            text="Edit reusable outcome families for BSL / PAE / Re-entry / Adaptive SL trigger rows. "
                 "Use comma-separated normalized outcomes like CTS1,CTS1-S,CTS1-H,CTS2,CTS2-S,CTS2-H,BSL,TSL,TP1,TP2.",
            style="Info.TLabel",
            wraplength=700,
            justify="left"
        ).grid(row=1, column=0, sticky="w", pady=(0, 8))

        toolbar = ttk.Frame(container)
        toolbar.grid(row=2, column=0, sticky="ew", pady=(0, 6))

        rows_outer = ttk.Frame(container)
        rows_outer.grid(row=3, column=0, sticky="nsew")
        container.rowconfigure(3, weight=1)
        rows_outer.columnconfigure(0, weight=1)

        canvas = tk.Canvas(rows_outer, highlightthickness=0)
        scrollbar = ttk.Scrollbar(rows_outer, orient="vertical", command=canvas.yview)
        scroll_frame = ttk.Frame(canvas)

        scroll_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        canvas.create_window((0, 0), window=scroll_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)

        canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        rows_outer.rowconfigure(0, weight=1)
        rows_outer.columnconfigure(0, weight=1)

        family_row_vars = []

        def _get_family_model_rows():
            rows = []
            for family_name, outcomes in self.ft_trigger_pattern_families.items():
                rows.append({
                    "name": family_name,
                    "outcomes": self._serialize_family_outcomes_text(outcomes)
                })
            if not rows:
                rows.append(self._default_trigger_pattern_family())
            return rows

        family_rows_model = _get_family_model_rows()

        def _delete_family_row(row_index):
            if 0 <= row_index < len(family_rows_model):
                del family_rows_model[row_index]
            if not family_rows_model:
                family_rows_model.append(self._default_trigger_pattern_family())
            _rebuild_family_rows()

        def _add_family_row():
            family_rows_model.append(self._default_trigger_pattern_family())
            _rebuild_family_rows()

        def _rebuild_family_rows():
            for child in scroll_frame.winfo_children():
                child.destroy()
            family_row_vars.clear()

            for idx, row in enumerate(family_rows_model):
                lf = ttk.LabelFrame(scroll_frame, text=f"Family {idx + 1}")
                lf.grid(row=idx, column=0, sticky="ew", padx=4, pady=6)
                lf.columnconfigure(1, weight=1)

                row_vars = {
                    "name": tk.StringVar(value=str(row.get("name", ""))),
                    "outcomes": tk.StringVar(value=str(row.get("outcomes", ""))),
                }

                ttk.Label(lf, text="Family Name:").grid(
                    row=0, column=0, sticky="e", padx=4, pady=4
                )
                ttk.Entry(lf, textvariable=row_vars["name"], width=28).grid(
                    row=0, column=1, sticky="ew", padx=4, pady=4
                )

                ttk.Button(
                    lf,
                    text="Delete",
                    command=partial(_delete_family_row, idx)
                ).grid(row=0, column=2, sticky="w", padx=4, pady=4)

                ttk.Label(lf, text="Outcomes:").grid(
                    row=1, column=0, sticky="ne", padx=4, pady=4
                )
                ttk.Entry(lf, textvariable=row_vars["outcomes"], width=60).grid(
                    row=1, column=1, columnspan=2, sticky="ew", padx=4, pady=4
                )

                ttk.Label(
                    lf,
                    text="Example: CTS1,CTS2,BSL,TSL",
                    style="Info.TLabel"
                ).grid(row=2, column=1, columnspan=2, sticky="w", padx=4, pady=(0, 4))

                family_row_vars.append(row_vars)

        def _save_families():
            new_map = {}
            errors = []

            for idx, row_vars in enumerate(family_row_vars, start=1):
                name = row_vars["name"].get().strip()
                outcomes_text = row_vars["outcomes"].get().strip()
                outcomes = self._normalize_family_outcomes_text(outcomes_text)

                if not name:
                    errors.append(f"Family {idx}: name is required")
                    continue
                if not outcomes:
                    errors.append(f"Family {idx}: at least one outcome is required")
                    continue
                if name in new_map:
                    errors.append(f"Duplicate family name: {name}")
                    continue

                new_map[name] = outcomes

            if errors:
                messagebox.showerror(
                    "Invalid Trigger Families",
                    "\n".join(errors),
                    parent=dialog
                )
                return

            self.ft_trigger_pattern_families = new_map

            # Repair any pattern rows whose family no longer exists
            valid_family_names = set(self.ft_trigger_pattern_families.keys())
            fallback_family = next(iter(valid_family_names)) if valid_family_names else "failure_family"

            for pattern in self.ft_bsl_trigger_patterns:
                if pattern.get("family") not in valid_family_names:
                    pattern["family"] = fallback_family

            for pattern in self.ft_pae_trigger_patterns:
                if pattern.get("family") not in valid_family_names:
                    pattern["family"] = fallback_family

            for pattern in self.ft_reentry_trigger_patterns:
                if pattern.get("family") not in valid_family_names:
                    pattern["family"] = fallback_family

            for pattern in self.ft_adaptive_stop_loss_trigger_patterns:
                if pattern.get("family") not in valid_family_names:
                    pattern["family"] = fallback_family

            self._refresh_trigger_pattern_family_dropdowns()
            dialog.destroy()

        ttk.Button(
            toolbar,
            text="Add Family",
            command=_add_family_row
        ).pack(side="left")

        buttons = ttk.Frame(container)
        buttons.grid(row=4, column=0, sticky="e", pady=(10, 0))

        ttk.Button(
            buttons,
            text="Cancel",
            command=dialog.destroy
        ).pack(side="right", padx=(8, 0))

        ttk.Button(
            buttons,
            text="Save Families",
            command=_save_families
        ).pack(side="right")

        _rebuild_family_rows()
        dialog.wait_window()

    def _clear_trigger_pattern_rows(self, container):
        for child in container.winfo_children():
            child.destroy()

    def _normalize_trigger_pattern_from_vars(self, row_vars, module_name):
        pattern = {
            "enabled": bool(row_vars["enabled"].get()),
            "label": str(row_vars["label"].get()).strip(),
            "pattern_type": str(row_vars["pattern_type"].get()).strip(),
            "family": str(row_vars["family"].get()).strip(),
            "lookback": int(row_vars["lookback"].get()),
            "threshold": int(row_vars["threshold"].get()),
            "priority": int(row_vars["priority"].get()),
        }

        if module_name in ("bsl", "reentry"):
            pattern["level"] = int(row_vars["level"].get())
        elif module_name == "pae":
            pattern["anchor_mode"] = str(row_vars["anchor_mode"].get()).strip() or "max_exit_price"
        elif module_name == "adaptive_sl":
            # FIX: Handle empty string with default value
            try:
                override_val = row_vars["base_sl_override_points"].get()
                pattern["base_sl_override_points"] = float(override_val) if override_val else 10.0
            except (ValueError, TypeError):
                pattern["base_sl_override_points"] = 10.0

        return pattern

    def _sync_trigger_pattern_models_from_ui(self, module_name):
        if module_name == "bsl":
            self.ft_bsl_trigger_patterns = [
                self._normalize_trigger_pattern_from_vars(row_vars, "bsl")
                for row_vars in self._bsl_trigger_pattern_row_vars
            ]
        elif module_name == "pae":
            self.ft_pae_trigger_patterns = [
                self._normalize_trigger_pattern_from_vars(row_vars, "pae")
                for row_vars in self._pae_trigger_pattern_row_vars
            ]
        elif module_name == "reentry":
            self.ft_reentry_trigger_patterns = [
                self._normalize_trigger_pattern_from_vars(row_vars, "reentry")
                for row_vars in self._reentry_trigger_pattern_row_vars
            ]
        elif module_name == "adaptive_sl":
            self.ft_adaptive_stop_loss_trigger_patterns = [
                self._normalize_trigger_pattern_from_vars(row_vars, "adaptive_sl")
                for row_vars in self._adaptive_sl_trigger_pattern_row_vars
            ]

    def _delete_trigger_pattern_row(self, module_name, row_index):
        if module_name == "bsl":
            if 0 <= row_index < len(self.ft_bsl_trigger_patterns):
                del self.ft_bsl_trigger_patterns[row_index]
            self._rebuild_bsl_trigger_pattern_rows()
        elif module_name == "pae":
            if 0 <= row_index < len(self.ft_pae_trigger_patterns):
                del self.ft_pae_trigger_patterns[row_index]
            self._rebuild_pae_trigger_pattern_rows()
        elif module_name == "reentry":
            if 0 <= row_index < len(self.ft_reentry_trigger_patterns):
                del self.ft_reentry_trigger_patterns[row_index]
            self._rebuild_reentry_trigger_pattern_rows()
        elif module_name == "adaptive_sl":
            if 0 <= row_index < len(self.ft_adaptive_stop_loss_trigger_patterns):
                del self.ft_adaptive_stop_loss_trigger_patterns[row_index]
            self._rebuild_adaptive_sl_trigger_pattern_rows()

    def _add_trigger_pattern_row(self, module_name):
        if module_name == "bsl":
            self.ft_bsl_trigger_patterns.append(self._default_bsl_trigger_pattern())
            self._rebuild_bsl_trigger_pattern_rows()
        elif module_name == "pae":
            self.ft_pae_trigger_patterns.append(self._default_pae_trigger_pattern())
            self._rebuild_pae_trigger_pattern_rows()
        elif module_name == "reentry":
            self.ft_reentry_trigger_patterns.append(self._default_reentry_trigger_pattern())
            self._rebuild_reentry_trigger_pattern_rows()
        elif module_name == "adaptive_sl":
            self.ft_adaptive_stop_loss_trigger_patterns.append(self._default_adaptive_sl_trigger_pattern())
            self._rebuild_adaptive_sl_trigger_pattern_rows()

    def _build_trigger_pattern_editor_header(self, parent, module_name):
        # We no longer need a global header because we are wrapping each 
        # pattern into its own LabelFrame with inline labels to save horizontal space.
        pass

    def _build_trigger_pattern_row(self, parent, module_name, row_index, pattern):
        family_names = self._get_trigger_pattern_family_names()

        row_vars = {
            "enabled": tk.BooleanVar(value=bool(pattern.get("enabled", True))),
            "label": tk.StringVar(value=str(pattern.get("label", ""))),
            "pattern_type": tk.StringVar(value=str(pattern.get("pattern_type", "count_in_window"))),
            "family": tk.StringVar(value=str(pattern.get("family", family_names[0] if family_names else "failure_family"))),
            "lookback": tk.IntVar(value=int(pattern.get("lookback", 5))),
            "threshold": tk.IntVar(value=int(pattern.get("threshold", 2))),
            "priority": tk.IntVar(value=int(pattern.get("priority", 100))),
        }

        if module_name in ("bsl", "reentry"):
            row_vars["level"] = tk.IntVar(value=int(pattern.get("level", 1)))
        elif module_name == "pae":
            row_vars["anchor_mode"] = tk.StringVar(value=str(pattern.get("anchor_mode", "max_exit_price")))
        elif module_name == "adaptive_sl":
            row_vars["base_sl_override_points"] = tk.DoubleVar(
                value=float(pattern.get("base_sl_override_points", 10.0))
            )

        # Create a containing frame for the specific pattern to prevent horizontal stretch
        pattern_frame = ttk.LabelFrame(parent, text=f"Pattern {row_index + 1}")
        pattern_frame.grid(row=row_index, column=0, sticky="ew", padx=5, pady=6)
        pattern_frame.columnconfigure(1, weight=1)
        pattern_frame.columnconfigure(3, weight=1)

        # Row 0: Enabled, Label, Delete Button
        ttk.Checkbutton(pattern_frame, text="Enabled", variable=row_vars["enabled"]).grid(
            row=0, column=0, sticky="w", padx=5, pady=2
        )
        ttk.Label(pattern_frame, text="Label:").grid(row=0, column=1, sticky="e", padx=2, pady=2)
        ttk.Entry(pattern_frame, textvariable=row_vars["label"], width=16).grid(
            row=0, column=2, sticky="w", padx=2, pady=2
        )
        ttk.Button(
            pattern_frame,
            text="🗑️ Delete",
            command=partial(self._delete_trigger_pattern_row, module_name, row_index)
        ).grid(row=0, column=3, sticky="e", padx=5, pady=2)

        # Row 1: Type, Family
        ttk.Label(pattern_frame, text="Type:").grid(row=1, column=0, sticky="e", padx=2, pady=2)
        ttk.Combobox(
            pattern_frame, textvariable=row_vars["pattern_type"], values=["count_in_window"], width=15, state="readonly"
        ).grid(row=1, column=1, sticky="w", padx=2, pady=2)
        
        ttk.Label(pattern_frame, text="Family:").grid(row=1, column=2, sticky="e", padx=2, pady=2)
        ttk.Combobox(
            pattern_frame, textvariable=row_vars["family"], values=family_names, width=15, state="readonly"
        ).grid(row=1, column=3, sticky="w", padx=2, pady=2)

        # Row 2: Lookback, Threshold
        ttk.Label(pattern_frame, text="Lookback:").grid(row=2, column=0, sticky="e", padx=2, pady=2)
        ttk.Entry(pattern_frame, textvariable=row_vars["lookback"], width=8).grid(
            row=2, column=1, sticky="w", padx=2, pady=2
        )
        
        ttk.Label(pattern_frame, text="Threshold:").grid(row=2, column=2, sticky="e", padx=2, pady=2)
        ttk.Entry(pattern_frame, textvariable=row_vars["threshold"], width=8).grid(
            row=2, column=3, sticky="w", padx=2, pady=2
        )

        # Row 3: Priority, Level (BSL) or Anchor (PAE)
        ttk.Label(pattern_frame, text="Priority:").grid(row=3, column=0, sticky="e", padx=2, pady=2)
        ttk.Entry(pattern_frame, textvariable=row_vars["priority"], width=8).grid(
            row=3, column=1, sticky="w", padx=2, pady=2
        )

        if module_name in ("bsl", "reentry"):
            ttk.Label(pattern_frame, text="Level:").grid(row=3, column=2, sticky="e", padx=2, pady=2)
            ttk.Combobox(
                pattern_frame, textvariable=row_vars["level"], values=[1, 2, 3], width=6, state="readonly"
            ).grid(row=3, column=3, sticky="w", padx=2, pady=2)
        elif module_name == "pae":
            ttk.Label(pattern_frame, text="Anchor:").grid(row=3, column=2, sticky="e", padx=2, pady=2)
            ttk.Combobox(
                pattern_frame, textvariable=row_vars["anchor_mode"], values=["max_exit_price", "latest_exit_price"], width=15, state="readonly"
            ).grid(row=3, column=3, sticky="w", padx=2, pady=2)
        else:
            ttk.Label(pattern_frame, text="Override SL:").grid(row=3, column=2, sticky="e", padx=2, pady=2)
            ttk.Entry(pattern_frame, textvariable=row_vars["base_sl_override_points"], width=8).grid(
                row=3, column=3, sticky="w", padx=2, pady=2
            )

        def _sync_row_to_model(*args):
            self._sync_trigger_pattern_models_from_ui(module_name)

        for var in row_vars.values():
            try:
                var.trace_add("write", _sync_row_to_model)
            except Exception:
                # fallback for older tkinter
                var.trace("w", _sync_row_to_model)

        return row_vars

    def _rebuild_bsl_trigger_pattern_rows(self):
        if self._bsl_trigger_pattern_rows_container is None:
            return
        self._clear_trigger_pattern_rows(self._bsl_trigger_pattern_rows_container)
        self._bsl_trigger_pattern_row_vars = []
        self._build_trigger_pattern_editor_header(self._bsl_trigger_pattern_rows_container, "bsl")
        for idx, pattern in enumerate(self.ft_bsl_trigger_patterns):
            row_vars = self._build_trigger_pattern_row(
                self._bsl_trigger_pattern_rows_container, "bsl", idx, pattern
            )
            self._bsl_trigger_pattern_row_vars.append(row_vars)
        self._sync_trigger_pattern_models_from_ui("bsl")

    def _rebuild_pae_trigger_pattern_rows(self):
        if self._pae_trigger_pattern_rows_container is None:
            return
        self._clear_trigger_pattern_rows(self._pae_trigger_pattern_rows_container)
        self._pae_trigger_pattern_row_vars = []
        self._build_trigger_pattern_editor_header(self._pae_trigger_pattern_rows_container, "pae")
        for idx, pattern in enumerate(self.ft_pae_trigger_patterns):
            row_vars = self._build_trigger_pattern_row(
                self._pae_trigger_pattern_rows_container, "pae", idx, pattern
            )
            self._pae_trigger_pattern_row_vars.append(row_vars)
        self._sync_trigger_pattern_models_from_ui("pae")

    def _rebuild_reentry_trigger_pattern_rows(self):
        if self._reentry_trigger_pattern_rows_container is None:
            return
        self._clear_trigger_pattern_rows(self._reentry_trigger_pattern_rows_container)
        self._reentry_trigger_pattern_row_vars = []
        self._build_trigger_pattern_editor_header(self._reentry_trigger_pattern_rows_container, "reentry")
        for idx, pattern in enumerate(self.ft_reentry_trigger_patterns):
            row_vars = self._build_trigger_pattern_row(
                self._reentry_trigger_pattern_rows_container, "reentry", idx, pattern
            )
            self._reentry_trigger_pattern_row_vars.append(row_vars)
        self._sync_trigger_pattern_models_from_ui("reentry")

    def _rebuild_adaptive_sl_trigger_pattern_rows(self):
        if self._adaptive_sl_trigger_pattern_rows_container is None:
            return
        self._clear_trigger_pattern_rows(self._adaptive_sl_trigger_pattern_rows_container)
        self._adaptive_sl_trigger_pattern_row_vars = []
        self._build_trigger_pattern_editor_header(
            self._adaptive_sl_trigger_pattern_rows_container, "adaptive_sl"
        )
        for idx, pattern in enumerate(self.ft_adaptive_stop_loss_trigger_patterns):
            row_vars = self._build_trigger_pattern_row(
                self._adaptive_sl_trigger_pattern_rows_container, "adaptive_sl", idx, pattern
            )
            self._adaptive_sl_trigger_pattern_row_vars.append(row_vars)
        self._sync_trigger_pattern_models_from_ui("adaptive_sl")

    def destroy(self):
        """Override destroy to clean up GUI log handler"""
        try:
            # Remove GUI log handler to prevent memory leaks
            if hasattr(self, 'gui_log_handler'):
                root_logger = logging.getLogger()
                root_logger.removeHandler(self.gui_log_handler)
        except Exception as e:
            logger.error(f"Error cleaning up GUI log handler: {e}")
        finally:
            super().destroy()


if __name__ == "__main__":
    try:
        app = UnifiedTradingGUI()
        logger.info("Starting GUI main loop")
        app.mainloop()
    except Exception as e:
        logger.exception("Failed to start GUI application: %s", e)
        print(f"Failed to start GUI application: {e}")
