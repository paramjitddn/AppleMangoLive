"""
Regime Storage Module

Persists True Range buffer and Volatility Ratio between sessions.
Following myQuant principles: Fail-first, SSOT, Simple JSON I/O.
"""

import json
import os
from datetime import datetime
from typing import List, Optional, Dict
import logging

logger = logging.getLogger(__name__)


class RegimeStorage:
    """Persist TR buffer and VR for next session"""
    
    def __init__(self, storage_path: str):
        """
        Args:
            storage_path: Full path to JSON storage file
        """
        if not storage_path:
            raise ValueError("storage_path cannot be empty - check defaults.py regime_detection.storage_path")
        
        self.storage_path = storage_path
        self._ensure_directory_exists()
    
    def _ensure_directory_exists(self):
        """Create storage directory if it doesn't exist"""
        directory = os.path.dirname(self.storage_path)
        if directory and not os.path.exists(directory):
            try:
                os.makedirs(directory)
                logger.info(f"Created regime storage directory: {directory}")
            except Exception as e:
                error_msg = f"Failed to create regime storage directory {directory}: {e}"
                logger.error(error_msg)
                raise IOError(error_msg)
    
    def save_session_data(
        self, 
        tr_buffer: List[float], 
        vr: float, 
        regime: str,
        date: str,
        event_time: datetime,
    ) -> None:
        """
        Save today's trading session data.
        
        Args:
            tr_buffer: List of True Range values
            vr: Final Volatility Ratio
            regime: Detected regime ('TRENDING', 'CHOPPY', 'TRANSITION')
            date: Session date 'YYYY-MM-DD'
        
        Raises:
            IOError: If save fails (fail-first)
            ValueError: If invalid data provided
        """
        # Fail-first validation
        if not isinstance(tr_buffer, list):
            raise ValueError(f"tr_buffer must be a list, got {type(tr_buffer)}")
        
        if not isinstance(vr, (int, float)):
            raise ValueError(f"vr must be a number, got {type(vr)}: {vr}")
        
        # Check for NaN or negative
        import math
        if math.isnan(vr) or vr < 0:
            raise ValueError(f"vr must be a non-negative number, got {vr}")
        
        if regime not in ['TRENDING', 'CHOPPY', 'TRANSITION']:
            raise ValueError(f"regime must be 'TRENDING', 'CHOPPY', or 'TRANSITION', got {regime}")
        
        if not date or not isinstance(date, str):
            raise ValueError(f"date must be a non-empty string (YYYY-MM-DD), got {date}")
        if not isinstance(event_time, datetime) or event_time.tzinfo is None:
            raise ValueError("event_time must be a timezone-aware datetime")
        
        # Trim buffer to last 50 periods to limit memory
        tr_buffer_trimmed = tr_buffer[-50:] if len(tr_buffer) > 50 else tr_buffer
        
        data = {
            'date': date,
            'tr_buffer': tr_buffer_trimmed,
            'vr': round(vr, 4),
            'regime': regime,
            'tr_buffer_size': len(tr_buffer_trimmed),
            'timestamp': event_time.isoformat()
        }
        
        try:
            with open(self.storage_path, 'w') as f:
                json.dump(data, f, indent=2)
            
            logger.info(
                f"Saved regime data: date={date}, VR={vr:.2f}, "
                f"regime={regime}, TR_buffer_size={len(tr_buffer_trimmed)}"
            )
        except Exception as e:
            error_msg = f"Failed to save regime data to {self.storage_path}: {e}"
            logger.error(error_msg)
            raise IOError(error_msg)
    
    def load_yesterday_data(self) -> Optional[Dict]:
        """
        Load yesterday's trading session data.
        
        Returns:
            dict with keys: ['date', 'tr_buffer', 'vr', 'regime', 'timestamp']
            None if file doesn't exist (first run)
        
        Raises:
            ValueError: If file corrupted or invalid (fail-first)
            IOError: If file read fails
        """
        if not os.path.exists(self.storage_path):
            logger.info("No previous regime data found (first run)")
            return None
        
        try:
            with open(self.storage_path, 'r') as f:
                data = json.load(f)
            
            # Fail-first validation of required keys
            required_keys = ['date', 'tr_buffer', 'vr', 'regime']
            for key in required_keys:
                if key not in data:
                    raise ValueError(f"Missing required key '{key}' in regime storage file - check {self.storage_path}")
            
            # Validate data types
            if not isinstance(data['tr_buffer'], list):
                raise ValueError(f"tr_buffer must be a list in storage file, got {type(data['tr_buffer'])}")
            
            if not isinstance(data['vr'], (int, float)):
                raise ValueError(f"vr must be numeric in storage file, got {type(data['vr'])}")
            
            if not isinstance(data['regime'], str):
                raise ValueError(f"regime must be string in storage file, got {type(data['regime'])}")
            
            if data['regime'] not in ['TRENDING', 'CHOPPY', 'TRANSITION']:
                raise ValueError(f"Invalid regime value '{data['regime']}' in storage file")
            
            logger.info(
                f"Loaded regime data: date={data['date']}, VR={data['vr']:.2f}, "
                f"regime={data['regime']}, TR_buffer_size={len(data['tr_buffer'])}"
            )
            
            return data
        
        except json.JSONDecodeError as e:
            error_msg = f"Corrupted regime storage file {self.storage_path}: {e}. Delete file to reset."
            logger.error(error_msg)
            raise ValueError(error_msg)
        
        except Exception as e:
            error_msg = f"Failed to load regime data from {self.storage_path}: {e}"
            logger.error(error_msg)
            raise IOError(error_msg)
    
    def get_yesterday_vr(self) -> Optional[float]:
        """
        Get just the VR value from yesterday's data.
        
        Returns:
            VR value (float) or None if no data exists
        """
        data = self.load_yesterday_data()
        return data['vr'] if data else None
    
    def get_yesterday_tr_buffer(self) -> Optional[List[float]]:
        """
        Get just the TR buffer from yesterday's data.
        
        Returns:
            TR buffer (list) or None if no data exists
        """
        data = self.load_yesterday_data()
        return data['tr_buffer'] if data else None

