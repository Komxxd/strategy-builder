import sys
import json
import os
from datetime import datetime, timedelta

# Limit Polars threads to prevent CPU oversubscription during high concurrency
os.environ["POLARS_MAX_THREADS"] = "2"
import polars as pl
import math

MARKET_DATA_DIR = os.path.join(os.path.dirname(__file__), '../market-data')
MARKET_DATA_1S_DIR = os.path.join(os.path.dirname(__file__), '../market-data-1-sec')

import functools

CORE_COLUMNS = ['datetime', 'open', 'high', 'low', 'close']

@functools.lru_cache(maxsize=512)
def get_month_expiries(index_name, year, month):
    month_dir = os.path.join(MARKET_DATA_DIR, 'options', index_name, year, month)
    if not os.path.exists(month_dir):
        return []
    try:
        dirs = os.listdir(month_dir)
        expiries = [d.split('=')[1] for d in dirs if d.startswith('expiry=')]
        expiries.sort()
        return expiries
    except Exception:
        return []

@functools.lru_cache(maxsize=8192)
def fetch_stitched_data(data_type, index_name, year, month, date, expiry=None, strike=None, option_type=None, requires_1s_data=False):
    if data_type == 'index':
        min_path = os.path.join(MARKET_DATA_DIR, 'index', index_name, year, month, f"{date}.parquet")
        sec_path = os.path.join(MARKET_DATA_1S_DIR, 'index', index_name, year, month, f"{date}.parquet")
    else:
        min_path = os.path.join(MARKET_DATA_DIR, 'options', index_name, year, month, f"expiry={expiry}", f"date={date}", f"{strike}_{option_type}.parquet")
        sec_path = os.path.join(MARKET_DATA_1S_DIR, 'options', index_name, year, month, f"expiry={expiry}", f"date={date}", f"{strike}_{option_type}.parquet")
        
    if not os.path.exists(min_path):
        return None
        
    try:
        min_df = pl.read_parquet(min_path, columns=CORE_COLUMNS)
    except Exception:
        return None
        
    if not requires_1s_data or not os.path.exists(sec_path):
        return min_df
        
    try:
        sec_df = pl.read_parquet(sec_path, columns=CORE_COLUMNS)
        min_df_filtered = min_df.filter(~pl.col('datetime').cast(pl.Utf8).str.contains("09:15:00"))
        
        if sec_df.schema != min_df_filtered.schema:
            for col_name in sec_df.columns:
                if sec_df[col_name].dtype != min_df_filtered[col_name].dtype:
                    sec_df = sec_df.with_columns(pl.col(col_name).cast(min_df_filtered[col_name].dtype))
                    
        return pl.concat([sec_df, min_df_filtered])
    except Exception:
        return min_df

class BacktestEngine:
    def __init__(self, strategy, from_date, to_date, is_cancelled=None):
        self.strategy = strategy
        self.from_date = from_date
        self.to_date = to_date
        self.is_cancelled = is_cancelled
        
        self.config = strategy.get('config', {})
        # Backtest should always use quantity as 1 by default, regardless of outside settings
        self.config['quantity_multiplier'] = 1
        legs = self.config.get('legs', [])
        if legs:
            valid_lots = [int(l.get('lots', 1)) for l in legs if int(l.get('lots', 1) or 0) > 0]
            min_lots = min(valid_lots) if valid_lots else 1
            for l in legs:
                current_lots = int(l.get('lots', 1) or 1)
                l['lots'] = max(1, round(current_lots / min_lots)) if min_lots > 0 else 1

        self.index_name = self.config.get('index')
        
        entry_time = self.config.get('entry_time', '09:15:00')
        if entry_time and len(entry_time) == 5: entry_time += ':00'
        if not entry_time: entry_time = '09:15:00'
        self.entry_time = entry_time
        
        exit_time = self.config.get('exit_time', '15:15:00')
        if exit_time and len(exit_time) == 5: exit_time += ':00'
        if not exit_time: exit_time = '15:15:00'
        self.exit_time = exit_time
        
        self.requires_1s_data = (self.entry_time == '09:15:00')
        
        self.results = {
            'trades': [],
            'dailySummary': {},
            'totalPnL': 0,
            'maxDrawdown': 0,
            'winRate': 0,
            'chartData': {}
        }
        
    def generate_date_range(self):
        start = datetime.strptime(self.from_date, "%Y-%m-%d")
        end = datetime.strptime(self.to_date, "%Y-%m-%d")
        dates = []
        curr = start
        while curr <= end:
            dates.append(curr.strftime("%Y-%m-%d"))
            curr += timedelta(days=1)
        return dates

    def fetch_stitched_data(self, data_type, index_name, year, month, date, expiry=None, strike=None, option_type=None):
        return fetch_stitched_data(data_type, index_name, year, month, date, expiry, strike, option_type, self.requires_1s_data)

    def extract_time(self, row):
        if len(row) > 8 and isinstance(row[8], str) and 'T' in row[8]:
            return row[8].split('T')[1][:8]
        if row[1]:
            try:
                return row[1].strftime("%H:%M:%S")
            except:
                pass
        return None

    def extract_time_option(self, row):
        if len(row) > 13 and isinstance(row[13], str) and 'T' in row[13]:
            return row[13].split('T')[1][:8]
        if row[1]:
            try:
                return row[1].strftime("%H:%M:%S")
            except:
                pass
        return None

    def get_strike_step(self, index_name):
        return 100 if index_name == 'SENSEX' else 50

    def calculate_atm(self, spot_price, step):
        return round(spot_price / step) * step

    def get_valid_option_data_with_fallback(self, index_name, year, month, date_str, expiry, initial_strike, option_type, step, required_time=None, max_steps=5, fallback_direction='ALTERNATE'):
        def check_data(strike_to_test):
            df = self.fetch_stitched_data('options', index_name, year, month, date_str, expiry, strike_to_test, option_type)
            if df is not None and df.height > 0:
                # Extract time from datetime column (e.g. '2026-05-04 09:15:00')
                df = df.with_columns(
                    pl.col('datetime').cast(pl.Utf8).str.split(' ').list.last().str.slice(0, 8).alias('time')
                ).sort('time')
                return df
            return None

        # Try initial
        df = check_data(initial_strike)
        if df is not None:
            return {'strike': initial_strike, 'data': df}

        # Fallback loop
        for i in range(1, max_steps + 1):
            if fallback_direction == 'UP':
                strike_up = initial_strike + (i * step)
                df = check_data(strike_up)
                if df is not None: return {'strike': strike_up, 'data': df}
            elif fallback_direction == 'DOWN':
                strike_down = initial_strike - (i * step)
                df = check_data(strike_down)
                if df is not None: return {'strike': strike_down, 'data': df}
            else:
                # ALTERNATE
                strike_up = initial_strike + (i * step)
                df = check_data(strike_up)
                if df is not None: return {'strike': strike_up, 'data': df}

                strike_down = initial_strike - (i * step)
                df = check_data(strike_down)
                if df is not None: return {'strike': strike_down, 'data': df}

        return {'strike': initial_strike, 'data': None}

    def get_option_price_at_time(self, index_name, year, month, expiry, date_str, strike, option_type, time_str):
        res = self.get_valid_option_data_with_fallback(index_name, year, month, date_str, expiry, strike, option_type, 0, max_steps=0)
        df = res['data']
        if df is None or df.height == 0: return None
        
        row = df.filter(pl.col('time') == time_str)
        if row.height > 0:
            return row['open'][0]
        return None

    def calculate_synthetic_future_backtest(self, index_name, year, month, expiry, date_str, spot_price, step, entry_time):
        atm_strike = self.calculate_atm(spot_price, step)
        ce_price = self.get_option_price_at_time(index_name, year, month, expiry, date_str, atm_strike, 'CE', entry_time)
        pe_price = self.get_option_price_at_time(index_name, year, month, expiry, date_str, atm_strike, 'PE', entry_time)

        if ce_price is None or pe_price is None:
            return spot_price # Fallback to spot
            
        sf = spot_price + ce_price - pe_price
        return sf

    def find_closest_premium_strike(self, index_name, year, month, expiry, date_str, atm_strike, step, option_type, target_premium, entry_time):
        fallback_res = self.get_valid_option_data_with_fallback(index_name, year, month, date_str, expiry, atm_strike, option_type, step, entry_time, 5, 'ALTERNATE')
        valid_atm_strike = fallback_res['strike']
        valid_atm_df = fallback_res['data']
        
        current_strike = valid_atm_strike
        current_price = None
        if valid_atm_df is not None and valid_atm_df.height > 0:
            row = valid_atm_df.filter(pl.col('time') == entry_time)
            if row.height == 0:
                row = valid_atm_df.filter(pl.col('time') >= entry_time)
            if row.height > 0:
                current_price = row['open'][0]
                
        if current_price is None: return atm_strike
        
        best_strike = current_strike
        min_diff = abs(current_price - target_premium)
        
        direction = 1
        if current_price > target_premium:
            direction = 1 if option_type == 'CE' else -1
        else:
            direction = -1 if option_type == 'CE' else 1
            
        for _ in range(1, 21):
            next_strike = current_strike + (direction * step)
            next_price = self.get_option_price_at_time(index_name, year, month, expiry, date_str, next_strike, option_type, entry_time)
            
            if next_price is None: break
            
            diff = abs(next_price - target_premium)
            if diff < min_diff:
                min_diff = diff
                best_strike = next_strike
            
            if diff > min_diff: break
            
            current_strike = next_strike
            
        return best_strike

    def find_closest_expiry(self, index_name, date_str):
        year, month = date_str.split('-')[:2]
        expiries = get_month_expiries(index_name, year, month)
        future_expiries = [e for e in expiries if e >= date_str]
        return future_expiries[0] if future_expiries else None




    def round_to_tick(self, price, tick=0.05):
        if price is None or math.isnan(price): return 0
        return float(max(tick, round(price / tick) * tick))

    def calculate_sl_price(self, leg, entry_price, is_reentry, is_entry_candle=False):
        is_sl_enabled = True if (is_reentry and leg.get('reentry_sl_enabled')) else leg.get('sl_enabled') is not False
        active_sl_type = leg.get('reentry_sl_type', 'PERCENTAGE') if (is_reentry and leg.get('reentry_sl_enabled')) else leg.get('sl_type', 'PERCENTAGE')
        active_sl_value = leg.get('reentry_sl_value') if (is_reentry and leg.get('reentry_sl_enabled')) else leg.get('stop_loss')
        
        if is_sl_enabled and active_sl_value is not None and float(active_sl_value) > 0:
            sl_val = float(active_sl_value)
            if is_entry_candle:
                if is_reentry and leg.get('reentry_sl_multiplier_entry_candle') and leg.get('reentry_sl_multiplier_value'):
                    sl_val *= float(leg.get('reentry_sl_multiplier_value'))
                elif not is_reentry and leg.get('sl_multiplier_entry_candle') and leg.get('sl_multiplier_value'):
                    sl_val *= float(leg.get('sl_multiplier_value'))
                
            if active_sl_type == 'POINTS':
                return self.round_to_tick(entry_price - sl_val if leg.get('side') == 'BUY' else entry_price + sl_val)
            else:
                return self.round_to_tick(entry_price * (1 - sl_val / 100) if leg.get('side') == 'BUY' else entry_price * (1 + sl_val / 100))
        return None

    def calculate_target_price(self, leg, entry_price, is_reentry, is_entry_candle=False):
        is_tgt_enabled = True if (is_reentry and leg.get('reentry_target_enabled')) else bool(leg.get('target_enabled'))
        active_tgt_type = leg.get('reentry_target_type', 'PERCENTAGE') if (is_reentry and leg.get('reentry_target_enabled')) else leg.get('target_type', 'PERCENTAGE')
        active_tgt_value = leg.get('reentry_target_value') if (is_reentry and leg.get('reentry_target_enabled')) else leg.get('target_value')

        tgt_val = float(active_tgt_value or 0) if active_tgt_value != '' else 0.0
        if is_tgt_enabled and tgt_val > 0:
            if is_entry_candle:
                if is_reentry and leg.get('reentry_target_multiplier_entry_candle') and leg.get('reentry_target_multiplier_value') not in (None, ''):
                    mult = float(leg.get('reentry_target_multiplier_value') or 0)
                    if mult > 0:
                        tgt_val *= mult
                elif not is_reentry and leg.get('target_multiplier_entry_candle') and leg.get('target_multiplier_value') not in (None, ''):
                    mult = float(leg.get('target_multiplier_value') or 0)
                    if mult > 0:
                        tgt_val *= mult

            if active_tgt_type == 'POINTS':
                return self.round_to_tick(entry_price + tgt_val if leg.get('side') == 'BUY' else entry_price - tgt_val)
            else:
                return self.round_to_tick(entry_price * (1 + tgt_val / 100) if leg.get('side') == 'BUY' else entry_price * (1 - tgt_val / 100))
        return None

    def calculate_trade_vectorized(self, leg, df, config, is_reentry=False, override_entry_price=None):
        if df.height == 0:
            return None, df, 'NO_DATA'
            
        side = leg.get('side', 'SELL')
        mntm_enabled = config.get('simple_mntm_enabled', False) if not is_reentry else False # MNTM on re-entry is handled by MTP check
        entry_time = None
        entry_price = None
        
        simple_mntm_actions = {}
        if mntm_enabled:
            base_price = df['open'][0]
            m_type = config.get('simple_mntm_type', 'NORMAL')
            m_mode = config.get('simple_mntm_mode', 'SIMPLE_PLUS_PCT')
            m_val = float(config.get('simple_mntm_value') or 0)
            entry_on_candle_open = bool(config.get('simple_mntm_entry_on_candle_open') or leg.get('simple_mntm_entry_on_candle_open'))

            if m_type == 'HIGH':
                target_on_close = bool(config.get('simple_mntm_target_on_close') or leg.get('simple_mntm_target_on_close'))
                if target_on_close:
                    times = df['time'].to_list()
                    opens = df['open'].to_list()
                    highs = df['high'].to_list()
                    lows = df['low'].to_list()

                    # Candle 0 has NO target to check
                    cur_peak = max(base_price, highs[0])
                    if 'PCT' in m_mode:
                        rtp = cur_peak * (1 - m_val / 100)
                    else:
                        rtp = cur_peak - m_val
                    committed_target = self.round_to_tick(rtp)
                    simple_mntm_actions[times[0]] = f"[Simple Mntm High] Initial Peak: ₹{cur_peak:.2f} | Target: Waiting Close | Target updated on close: ₹{committed_target:.2f} | Peak: ₹{cur_peak:.2f}"

                    hit_idx = None
                    for idx in range(1, len(times)):
                        c_open = opens[idx]
                        c_high = highs[idx]
                        c_low = lows[idx]

                        if c_open < committed_target:
                            hit = (c_high >= committed_target)
                        else:
                            hit = (c_low <= committed_target)

                        if hit:
                            hit_idx = idx
                            hit_str = f"[Mntm Hit: ₹{committed_target:.2f}]"
                            simple_mntm_actions[times[idx]] = f"{simple_mntm_actions.get(times[idx], '')} | {hit_str}".strip(' |')
                            if entry_on_candle_open:
                                if idx + 1 < len(times):
                                    entry_idx = idx + 1
                                    entry_time = times[entry_idx]
                                    entry_price = opens[entry_idx]
                                    df = df[entry_idx:]
                                    simple_mntm_actions[entry_time] = f"{simple_mntm_actions.get(entry_time, '')} | [Entry on Candle Open: ₹{entry_price:.2f}]".strip(' |')
                                else:
                                    hit_idx = None
                            else:
                                entry_time = times[idx]
                                entry_price = committed_target
                                df = df[idx:]
                            break
                        else:
                            old_peak = cur_peak
                            if c_high > cur_peak:
                                cur_peak = c_high
                            if 'PCT' in m_mode:
                                rtp = cur_peak * (1 - m_val / 100)
                            else:
                                rtp = cur_peak - m_val
                            committed_target = self.round_to_tick(rtp)
                            if cur_peak != old_peak:
                                simple_mntm_actions[times[idx]] = f"[Simple Mntm High] Peak updated: ₹{cur_peak:.2f} | Target updated on close: ₹{committed_target:.2f} | Peak: ₹{cur_peak:.2f}"

                    if hit_idx is not None:
                        leg['simple_mntm_actions'] = simple_mntm_actions
                        self._current_simple_mntm_actions = simple_mntm_actions
                    else:
                        end_time = times[-1]
                        not_hit_str = f"[Simple Mntm High] Not Hit | Last Peak: ₹{cur_peak:.2f} | Target: ₹{committed_target:.2f}"
                        simple_mntm_actions[end_time] = f"{simple_mntm_actions.get(end_time, '')} | {not_hit_str}".strip(' |')
                        leg['simple_mntm_actions'] = simple_mntm_actions
                        self._current_simple_mntm_actions = simple_mntm_actions
                        return None, df, 'MNTM_NOT_HIT'

                else:
                    cum_high = df.select(pl.col('high')).to_series().cum_max()
                    cum_high = cum_high.map_elements(lambda x: max(x, base_price), return_dtype=pl.Float64)

                    if 'PCT' in m_mode:
                        rtp_series = cum_high * (1 - m_val / 100)
                    else:
                        rtp_series = cum_high - m_val

                    rtp_series = rtp_series.map_elements(lambda x: self.round_to_tick(x), return_dtype=pl.Float64)

                    # Check if calculated entry price falls within candle range:
                    # If peak is updated in candle: check close <= rtp <= high
                    # If peak is NOT updated in candle: check low <= rtp <= high
                    prev_cum_high = cum_high.shift(1).fill_null(base_price)
                    is_peak_updated = (cum_high > prev_cum_high) | (pl.Series(range(df.height)) == 0)
                    check_bottom_series = df.select(pl.when(is_peak_updated).then(pl.col('close')).otherwise(pl.col('low'))).to_series()
                    high_series = df.select(pl.col('high')).to_series()
                    rtp_hit_mask = (check_bottom_series <= rtp_series) & (rtp_series <= high_series)

                    times = df['time'].to_list()
                    high_vals = cum_high.to_list()
                    rtp_vals = rtp_series.to_list()

                    if rtp_hit_mask.any():
                        hit_idx = rtp_hit_mask.arg_true()[0]
                        hit_price = rtp_series[hit_idx]
                        max_idx = hit_idx
                    else:
                        max_idx = len(times) - 1

                    last_peak = None
                    for idx in range(max_idx + 1):
                        t_str = times[idx]
                        peak = high_vals[idx]
                        rtp = rtp_vals[idx]
                        if idx == 0:
                            simple_mntm_actions[t_str] = f"[Simple Mntm High] Initial Peak: ₹{peak:.2f} | Target: ₹{rtp:.2f}"
                            last_peak = peak
                        elif peak != last_peak:
                            simple_mntm_actions[t_str] = f"[Simple Mntm High] Peak updated: ₹{peak:.2f} | Target: ₹{rtp:.2f}"
                            last_peak = peak

                    if rtp_hit_mask.any():
                        hit_time = times[hit_idx]
                        hit_str = f"[Mntm Hit: ₹{hit_price:.2f}]"
                        simple_mntm_actions[hit_time] = f"{simple_mntm_actions[hit_time]} | {hit_str}" if hit_time in simple_mntm_actions else hit_str
                        if entry_on_candle_open:
                            if hit_idx + 1 < len(times):
                                entry_idx = hit_idx + 1
                                entry_time = times[entry_idx]
                                entry_price = df['open'][entry_idx]
                                df = df[entry_idx:]
                                simple_mntm_actions[entry_time] = f"{simple_mntm_actions.get(entry_time, '')} | [Entry on Candle Open: ₹{entry_price:.2f}]".strip(' |')
                            else:
                                leg['simple_mntm_actions'] = simple_mntm_actions
                                self._current_simple_mntm_actions = simple_mntm_actions
                                return None, df, 'MNTM_NOT_HIT'
                        else:
                            entry_time = df['time'][hit_idx]
                            entry_price = hit_price
                            df = df[hit_idx:]
                        leg['simple_mntm_actions'] = simple_mntm_actions
                        self._current_simple_mntm_actions = simple_mntm_actions
                    else:
                        end_time = times[-1]
                        not_hit_str = f"[Simple Mntm High] Not Hit | Last Peak: ₹{high_vals[-1]:.2f} | Target: ₹{rtp_vals[-1]:.2f}"
                        simple_mntm_actions[end_time] = f"{simple_mntm_actions[end_time]} | {not_hit_str}" if end_time in simple_mntm_actions else not_hit_str
                        leg['simple_mntm_actions'] = simple_mntm_actions
                        self._current_simple_mntm_actions = simple_mntm_actions
                        return None, df, 'MNTM_NOT_HIT'

            elif m_type == 'LOW':
                target_on_close = bool(config.get('simple_mntm_target_on_close') or leg.get('simple_mntm_target_on_close'))
                if target_on_close:
                    times = df['time'].to_list()
                    opens = df['open'].to_list()
                    highs = df['high'].to_list()
                    lows = df['low'].to_list()

                    # Candle 0 has NO target to check
                    cur_low = min(base_price, lows[0])
                    if 'PCT' in m_mode:
                        rtp = cur_low * (1 + m_val / 100)
                    else:
                        rtp = cur_low + m_val
                    committed_target = self.round_to_tick(rtp)
                    simple_mntm_actions[times[0]] = f"[Simple Mntm Low] Initial Low: ₹{cur_low:.2f} | Target: Waiting Close | Target updated on close: ₹{committed_target:.2f} | Low: ₹{cur_low:.2f}"

                    hit_idx = None
                    for idx in range(1, len(times)):
                        c_open = opens[idx]
                        c_high = highs[idx]
                        c_low = lows[idx]

                        if c_open > committed_target:
                            hit = (c_low <= committed_target)
                        else:
                            hit = (c_high >= committed_target)

                        if hit:
                            hit_idx = idx
                            hit_str = f"[Mntm Hit: ₹{committed_target:.2f}]"
                            simple_mntm_actions[times[idx]] = f"{simple_mntm_actions.get(times[idx], '')} | {hit_str}".strip(' |')
                            if entry_on_candle_open:
                                if idx + 1 < len(times):
                                    entry_idx = idx + 1
                                    entry_time = times[entry_idx]
                                    entry_price = opens[entry_idx]
                                    df = df[entry_idx:]
                                    simple_mntm_actions[entry_time] = f"{simple_mntm_actions.get(entry_time, '')} | [Entry on Candle Open: ₹{entry_price:.2f}]".strip(' |')
                                else:
                                    hit_idx = None
                            else:
                                entry_time = times[idx]
                                entry_price = committed_target
                                df = df[idx:]
                            break
                        else:
                            old_low = cur_low
                            if c_low < cur_low:
                                cur_low = c_low
                            if 'PCT' in m_mode:
                                rtp = cur_low * (1 + m_val / 100)
                            else:
                                rtp = cur_low + m_val
                            committed_target = self.round_to_tick(rtp)
                            if cur_low != old_low:
                                simple_mntm_actions[times[idx]] = f"[Simple Mntm Low] Low updated: ₹{cur_low:.2f} | Target updated on close: ₹{committed_target:.2f} | Low: ₹{cur_low:.2f}"

                    if hit_idx is not None:
                        leg['simple_mntm_actions'] = simple_mntm_actions
                        self._current_simple_mntm_actions = simple_mntm_actions
                    else:
                        end_time = times[-1]
                        not_hit_str = f"[Simple Mntm Low] Not Hit | Last Low: ₹{cur_low:.2f} | Target: ₹{committed_target:.2f}"
                        simple_mntm_actions[end_time] = f"{simple_mntm_actions.get(end_time, '')} | {not_hit_str}".strip(' |')
                        leg['simple_mntm_actions'] = simple_mntm_actions
                        self._current_simple_mntm_actions = simple_mntm_actions
                        return None, df, 'MNTM_NOT_HIT'

                else:
                    cum_low = df.select(pl.col('low')).to_series().cum_min()
                    cum_low = cum_low.map_elements(lambda x: min(x, base_price), return_dtype=pl.Float64)

                    if 'PCT' in m_mode:
                        rtp_series = cum_low * (1 + m_val / 100)
                    else:
                        rtp_series = cum_low + m_val

                    rtp_series = rtp_series.map_elements(lambda x: self.round_to_tick(x), return_dtype=pl.Float64)

                    # Check if calculated entry price falls within candle range:
                    # If low is updated in candle: check low <= rtp <= close
                    # If low is NOT updated in candle: check low <= rtp <= high
                    prev_cum_low = cum_low.shift(1).fill_null(base_price)
                    is_low_updated = (cum_low < prev_cum_low) | (pl.Series(range(df.height)) == 0)
                    check_top_series = df.select(pl.when(is_low_updated).then(pl.col('close')).otherwise(pl.col('high'))).to_series()
                    low_series = df.select(pl.col('low')).to_series()
                    rtp_hit_mask = (low_series <= rtp_series) & (rtp_series <= check_top_series)

                    times = df['time'].to_list()
                    low_vals = cum_low.to_list()
                    rtp_vals = rtp_series.to_list()

                    if rtp_hit_mask.any():
                        hit_idx = rtp_hit_mask.arg_true()[0]
                        hit_price = rtp_series[hit_idx]
                        max_idx = hit_idx
                    else:
                        max_idx = len(times) - 1

                    last_low = None
                    for idx in range(max_idx + 1):
                        t_str = times[idx]
                        low = low_vals[idx]
                        rtp = rtp_vals[idx]
                        if idx == 0:
                            simple_mntm_actions[t_str] = f"[Simple Mntm Low] Initial Low: ₹{low:.2f} | Target: ₹{rtp:.2f}"
                            last_low = low
                        elif low != last_low:
                            simple_mntm_actions[t_str] = f"[Simple Mntm Low] Low updated: ₹{low:.2f} | Target: ₹{rtp:.2f}"
                            last_low = low

                    if rtp_hit_mask.any():
                        hit_time = times[hit_idx]
                        hit_str = f"[Mntm Hit: ₹{hit_price:.2f}]"
                        simple_mntm_actions[hit_time] = f"{simple_mntm_actions[hit_time]} | {hit_str}" if hit_time in simple_mntm_actions else hit_str
                        if entry_on_candle_open:
                            if hit_idx + 1 < len(times):
                                entry_idx = hit_idx + 1
                                entry_time = times[entry_idx]
                                entry_price = df['open'][entry_idx]
                                df = df[entry_idx:]
                                simple_mntm_actions[entry_time] = f"{simple_mntm_actions.get(entry_time, '')} | [Entry on Candle Open: ₹{entry_price:.2f}]".strip(' |')
                            else:
                                leg['simple_mntm_actions'] = simple_mntm_actions
                                self._current_simple_mntm_actions = simple_mntm_actions
                                return None, df, 'MNTM_NOT_HIT'
                        else:
                            entry_time = df['time'][hit_idx]
                            entry_price = hit_price
                            df = df[hit_idx:]
                        leg['simple_mntm_actions'] = simple_mntm_actions
                        self._current_simple_mntm_actions = simple_mntm_actions
                    else:
                        end_time = times[-1]
                        not_hit_str = f"[Simple Mntm Low] Not Hit | Last Low: ₹{low_vals[-1]:.2f} | Target: ₹{rtp_vals[-1]:.2f}"
                        simple_mntm_actions[end_time] = f"{simple_mntm_actions.get(end_time, '')} | {not_hit_str}" if end_time in simple_mntm_actions else not_hit_str
                        leg['simple_mntm_actions'] = simple_mntm_actions
                        self._current_simple_mntm_actions = simple_mntm_actions
                        return None, df, 'MNTM_NOT_HIT'

            else:
                mtp = base_price
                if "PLUS_PCT" in m_mode: mtp += (base_price * m_val / 100)
                elif "PLUS_PTS" in m_mode: mtp += m_val
                elif "MINUS_PCT" in m_mode: mtp -= (base_price * m_val / 100)
                elif "MINUS_PTS" in m_mode: mtp -= m_val
                mtp = self.round_to_tick(mtp)

                if 'PLUS_' in m_mode or m_mode.startswith('PLUS'):
                    hit_expr = pl.when(pl.col('open') <= mtp).then(pl.col('high') >= mtp).otherwise(pl.col('low') <= mtp)
                else:
                    hit_expr = pl.when(pl.col('open') >= mtp).then(pl.col('low') <= mtp).otherwise(pl.col('high') >= mtp)
                hit_mask = df.select(hit_expr).to_series()

                times = df['time'].to_list()
                t0 = times[0]
                simple_mntm_actions[t0] = f"[Simple Mntm] Base: ₹{base_price:.2f} | Target MTP: ₹{mtp:.2f}"

                if hit_mask.any():
                    hit_idx = hit_mask.arg_true()[0]
                    hit_time = times[hit_idx]
                    hit_str = f"[Mntm Hit: ₹{mtp:.2f}]"
                    simple_mntm_actions[hit_time] = f"{simple_mntm_actions[hit_time]} | {hit_str}" if hit_time in simple_mntm_actions else hit_str
                    if entry_on_candle_open:
                        if hit_idx + 1 < len(times):
                            entry_idx = hit_idx + 1
                            entry_time = times[entry_idx]
                            entry_price = df['open'][entry_idx]
                            df = df[entry_idx:]
                            simple_mntm_actions[entry_time] = f"{simple_mntm_actions.get(entry_time, '')} | [Entry on Candle Open: ₹{entry_price:.2f}]".strip(' |')
                        else:
                            leg['simple_mntm_actions'] = simple_mntm_actions
                            self._current_simple_mntm_actions = simple_mntm_actions
                            return None, df, 'MNTM_NOT_HIT'
                    else:
                        entry_time = df['time'][hit_idx]
                        entry_price = mtp
                        df = df[hit_idx:]
                    leg['simple_mntm_actions'] = simple_mntm_actions
                    self._current_simple_mntm_actions = simple_mntm_actions
                else:
                    end_time = times[-1]
                    not_hit_str = f"[Simple Mntm] Not Hit | Target MTP: ₹{mtp:.2f}"
                    simple_mntm_actions[end_time] = f"{simple_mntm_actions[end_time]} | {not_hit_str}" if end_time in simple_mntm_actions else not_hit_str
                    leg['simple_mntm_actions'] = simple_mntm_actions
                    self._current_simple_mntm_actions = simple_mntm_actions
                    return None, df, 'MNTM_NOT_HIT'

            leg['simple_mntm_actions'] = simple_mntm_actions
            self._current_simple_mntm_actions = simple_mntm_actions
        else:
            entry_time = df['time'][0]
            entry_price = override_entry_price if override_entry_price is not None else df['open'][0]
            
        sl_base_price = entry_price
        is_momentum = leg.get('simple_mntm_enabled', False)
        is_candle_open_sl = (leg.get('is_sl_price_on_candle_open') or leg.get('sl_price_on_candle_open') or leg.get('sl_based_on_candle_open') or
                             self.config.get('is_sl_price_on_candle_open') or self.config.get('sl_price_on_candle_open') or self.config.get('sl_based_on_candle_open'))
        if is_candle_open_sl and not is_momentum and not is_reentry:
            sl_base_price = df['open'][0]

        initial_sl_normal = self.calculate_sl_price(leg, sl_base_price, is_reentry, is_entry_candle=False)
        initial_sl_entry = self.calculate_sl_price(leg, sl_base_price, is_reentry, is_entry_candle=True)
        initial_sl = initial_sl_normal
        is_sl_override = is_reentry and (config.get('reentry_sl_enabled', False) or leg.get('reentry_sl_enabled', False))
        is_tsl_override = is_sl_override and (config.get('reentry_tsl_enabled', False) or leg.get('reentry_tsl_enabled', False))
        
        tsl_enabled = (leg.get('reentry_tsl_enabled') if leg.get('reentry_tsl_enabled') is not None else config.get('reentry_tsl_enabled', False)) if is_sl_override else config.get('tsl_enabled', False)
        tsl_on_close = (leg.get('reentry_tsl_on_close') if leg.get('reentry_tsl_on_close') is not None else config.get('reentry_tsl_on_close', False)) if is_tsl_override else config.get('tsl_on_close', False)
        tsl_on_close_high = (leg.get('reentry_tsl_on_close_high') if leg.get('reentry_tsl_on_close_high') is not None else config.get('reentry_tsl_on_close_high', False)) if is_tsl_override else config.get('tsl_on_close_high', False)
        tsl_on_close_low = (leg.get('reentry_tsl_on_close_low') if leg.get('reentry_tsl_on_close_low') is not None else config.get('reentry_tsl_on_close_low', False)) if is_tsl_override else config.get('tsl_on_close_low', False)
        
        # As requested: "on close checked marked, on close high checked marked - normal trailing logic... 
        # This should match the values and outputs of when we have no check marks"
        if tsl_on_close_high or tsl_on_close_low:
            tsl_on_close = False

        tgt_base_price = entry_price
        is_candle_open_tgt = (leg.get('is_target_price_on_candle_open') or leg.get('target_price_on_candle_open') or leg.get('target_based_on_candle_open') or
                              self.config.get('is_target_price_on_candle_open') or self.config.get('target_price_on_candle_open') or self.config.get('target_based_on_candle_open'))
        if is_candle_open_tgt and not is_momentum and not is_reentry:
            tgt_base_price = df['open'][0]

        initial_tgt_normal = self.calculate_target_price(leg, tgt_base_price, is_reentry, is_entry_candle=False)
        initial_tgt_entry = self.calculate_target_price(leg, tgt_base_price, is_reentry, is_entry_candle=True)

        if initial_sl is None and initial_tgt_normal is None:
            return self._build_trade_res(entry_time, entry_price, df[-1]['time'][0], df[-1]['close'][0], 'END_OF_DAY', None), df[-1:], 'END_OF_DAY'

        # Precompute per-leg Target hit index if Target is enabled
        tgt_hit_idx = None
        if initial_tgt_normal is not None:
            tgt_series = initial_tgt_normal
            if initial_tgt_entry != initial_tgt_normal:
                tgt_series = pl.Series([initial_tgt_entry] + [initial_tgt_normal] * (df.height - 1))
            tgt_hit_mask = df['high'] >= tgt_series if side == 'BUY' else df['low'] <= tgt_series
            if tgt_hit_mask.any():
                tgt_hit_idx = tgt_hit_mask.arg_true()[0]

        def _build_target_exit(sl_price_at_exit=None, full_tsl_series=None):
            hit_tgt = initial_tgt_entry if tgt_hit_idx == 0 else initial_tgt_normal
            open_price = df['open'][tgt_hit_idx]
            exit_price = max(hit_tgt, open_price) if side == 'BUY' else min(hit_tgt, open_price)
            exit_price = self.round_to_tick(exit_price)
            sliced_tsl = None
            if full_tsl_series:
                exit_t = df['time'][tgt_hit_idx]
                sliced_tsl = {kt: kv for kt, kv in full_tsl_series.items() if kt <= exit_t}
            return self._build_trade_res(
                entry_time, entry_price, df['time'][tgt_hit_idx], exit_price, 'TARGET',
                sl_price_at_exit, sliced_tsl, initial_sl_entry, initial_sl_normal,
                initial_tgt=initial_tgt_entry, normal_tgt=initial_tgt_normal, trade_tgt_price=hit_tgt
            ), df[tgt_hit_idx:], 'TARGET'

        def _target_wins_over_sl(sl_idx):
            if tgt_hit_idx is None:
                return False
            if sl_idx is None or tgt_hit_idx < sl_idx:
                return True
            if tgt_hit_idx == sl_idx:
                hit_tgt = initial_tgt_entry if tgt_hit_idx == 0 else initial_tgt_normal
                open_p = df['open'][tgt_hit_idx]
                return (open_p >= hit_tgt) if side == 'BUY' else (open_p <= hit_tgt)
            return False

        if initial_sl is None:
            if tgt_hit_idx is not None:
                return _build_target_exit()
            return self._build_trade_res(
                entry_time, entry_price, df[-1]['time'][0], df[-1]['close'][0], 'END_OF_DAY',
                None, initial_tgt=initial_tgt_entry, normal_tgt=initial_tgt_normal, trade_tgt_price=initial_tgt_normal
            ), df[-1:], 'END_OF_DAY'

        if not tsl_enabled:
            sl_series = initial_sl_normal
            if initial_sl_entry != initial_sl_normal:
                sl_series = pl.Series([initial_sl_entry] + [initial_sl_normal] * (df.height - 1))

            if tsl_on_close:
                hit_mask = df['close'] >= sl_series if side == 'SELL' else df['close'] <= sl_series
            else:
                hit_mask = df['high'] >= sl_series if side == 'SELL' else df['low'] <= sl_series
                
            # Filter out entry minute if TSL on Close or no_sl_on_entry_candle
            if tsl_on_close or self.config.get('no_sl_on_entry_candle'):
                # Set hit_mask to False at index 0
                if len(hit_mask) > 0:
                    hit_mask = pl.concat([pl.Series([False]), hit_mask.slice(1)])

            sl_hit_idx = hit_mask.arg_true()[0] if hit_mask.any() else None

            if _target_wins_over_sl(sl_hit_idx):
                sl_at_tgt = initial_sl_entry if tgt_hit_idx == 0 else initial_sl_normal
                return _build_target_exit(sl_price_at_exit=sl_at_tgt)

            if sl_hit_idx is not None:
                hit_sl = initial_sl_entry if sl_hit_idx == 0 else initial_sl_normal
                if tsl_on_close:
                    exit_price = df['close'][sl_hit_idx]
                else:
                    open_price = df['open'][sl_hit_idx]
                    exit_price = max(hit_sl, open_price) if side == 'SELL' else min(hit_sl, open_price)
                    exit_price = self.round_to_tick(exit_price)
                return self._build_trade_res(
                    entry_time, entry_price, df['time'][sl_hit_idx], exit_price, 'SL',
                    hit_sl, initial_sl=initial_sl_entry, normal_sl=initial_sl_normal,
                    initial_tgt=initial_tgt_entry, normal_tgt=initial_tgt_normal, trade_tgt_price=initial_tgt_normal
                ), df[sl_hit_idx:], 'SL'
            else:
                return self._build_trade_res(
                    entry_time, entry_price, df[-1]['time'][0], df[-1]['close'][0], 'END_OF_DAY',
                    initial_sl_normal, initial_sl=initial_sl_entry, normal_sl=initial_sl_normal,
                    initial_tgt=initial_tgt_entry, normal_tgt=initial_tgt_normal, trade_tgt_price=initial_tgt_normal
                ), df[-1:], 'END_OF_DAY'
                
        else:
            tsl_type = (leg.get('reentry_tsl_type') or config.get('reentry_tsl_type', 'PERCENTAGE')) if is_tsl_override else config.get('tsl_type', 'PERCENTAGE')
            
            def safe_float(val):
                if val is None or val == "":
                    return 0.0
                try:
                    return float(val)
                except (ValueError, TypeError):
                    return 0.0
            
            # Use explicit values to avoid 'or' fallbacks when overrides might be legitimate zeros
            tsl_move = safe_float(leg.get('reentry_tsl_move') if leg.get('reentry_tsl_move') is not None else config.get('reentry_tsl_move')) if is_tsl_override else safe_float(config.get('tsl_move'))
            tsl_trail = safe_float(leg.get('reentry_tsl_trail') if leg.get('reentry_tsl_trail') is not None else config.get('reentry_tsl_trail')) if is_tsl_override else safe_float(config.get('tsl_trail'))
            
            # Fallback for empty/NaN override values (same as JS)
            if is_tsl_override and tsl_move <= 0:
                tsl_move = safe_float(config.get('tsl_move'))
            if is_tsl_override and tsl_trail <= 0:
                tsl_trail = safe_float(config.get('tsl_trail'))
            
            if tsl_move > 0 and tsl_trail > 0:
                move_threshold = entry_price * (tsl_move / 100) if tsl_type == 'PERCENTAGE' else tsl_move
                trail_amount = entry_price * (tsl_trail / 100) if tsl_type == 'PERCENTAGE' else tsl_trail
                
                trail_ref = df['close'] if tsl_on_close else (df['low'] if side == 'SELL' else df['high'])
                    
                if side == 'BUY':
                    peak_price = trail_ref.cum_max()
                    favorable_move = peak_price - entry_price
                    steps = (favorable_move / move_threshold).clip(lower_bound=0.0).floor()
                    dynamic_sl = initial_sl + (steps * trail_amount)
                    if initial_sl_entry != initial_sl_normal and len(dynamic_sl) > 0:
                        dynamic_sl = dynamic_sl.scatter(0, initial_sl_entry)
                    
                    if tsl_on_close:
                        hit_mask = df['close'] <= dynamic_sl
                    else:
                        pre_trail_sl = dynamic_sl.shift(1).fill_null(initial_sl_entry)
                        hit_pre = df['low'] <= pre_trail_sl
                        hit_mask = hit_pre
                else:
                    peak_price = trail_ref.cum_min()
                    favorable_move = entry_price - peak_price
                    steps = (favorable_move / move_threshold).clip(lower_bound=0.0).floor()
                    dynamic_sl = initial_sl - (steps * trail_amount)
                    if initial_sl_entry != initial_sl_normal and len(dynamic_sl) > 0:
                        dynamic_sl = dynamic_sl.scatter(0, initial_sl_entry)
                    
                    if tsl_on_close:
                        hit_mask = df['close'] >= dynamic_sl
                    else:
                        pre_trail_sl = dynamic_sl.shift(1).fill_null(initial_sl_entry)
                        hit_pre = df['high'] >= pre_trail_sl
                        hit_mask = hit_pre
                        
                if tsl_on_close or self.config.get('no_sl_on_entry_candle'):
                    if len(hit_mask) > 0:
                        hit_mask = pl.concat([pl.Series([False]), hit_mask.slice(1)])

                sl_hit_idx = hit_mask.arg_true()[0] if hit_mask.any() else None
                full_tsl_series = dict(zip(df['time'].to_list(), dynamic_sl.to_list()))

                if _target_wins_over_sl(sl_hit_idx):
                    sl_at_tgt = dynamic_sl[tgt_hit_idx]
                    return _build_target_exit(sl_price_at_exit=sl_at_tgt, full_tsl_series=full_tsl_series)

                if sl_hit_idx is not None:
                    tsl_vals = dynamic_sl[:sl_hit_idx+1].to_list()
                    if not tsl_on_close and hit_pre[sl_hit_idx]:
                        tsl_vals[-1] = pre_trail_sl[sl_hit_idx]
                        
                    tsl_series = dict(zip(df['time'][:sl_hit_idx+1].to_list(), tsl_vals))
                    
                    if tsl_on_close:
                        exit_price = df['close'][sl_hit_idx]
                    else:
                        target_sl = pre_trail_sl[sl_hit_idx] if hit_pre[sl_hit_idx] else dynamic_sl[sl_hit_idx]
                        open_price = df['open'][sl_hit_idx]
                        exit_price = max(target_sl, open_price) if side == 'SELL' else min(target_sl, open_price)
                        exit_price = self.round_to_tick(exit_price)

                    sl_reason = 'TSL' if not (not tsl_on_close and hit_pre[sl_hit_idx]) else 'SL'
                    return self._build_trade_res(
                        entry_time, entry_price, df['time'][sl_hit_idx], exit_price, sl_reason,
                        exit_price, tsl_series, initial_sl_entry, initial_sl_normal,
                        initial_tgt=initial_tgt_entry, normal_tgt=initial_tgt_normal, trade_tgt_price=initial_tgt_normal
                    ), df[sl_hit_idx:], sl_reason
                else:
                    return self._build_trade_res(
                        entry_time, entry_price, df[-1]['time'][0], df[-1]['close'][0], 'END_OF_DAY',
                        dynamic_sl[-1], full_tsl_series, initial_sl_entry, initial_sl_normal,
                        initial_tgt=initial_tgt_entry, normal_tgt=initial_tgt_normal, trade_tgt_price=initial_tgt_normal
                    ), df[-1:], 'END_OF_DAY'
            else:
                return self.calculate_trade_vectorized(leg, df, {**config, 'tsl_enabled': False}, is_reentry)
                
    def _build_trade_res(self, entry_time, entry_price, exit_time, exit_price, reason, sl_price, tsl_series=None, initial_sl=None, normal_sl=None, simple_mntm_actions=None, initial_tgt=None, normal_tgt=None, trade_tgt_price=None):
        return {
            'entryTime': entry_time, 'entryPrice': entry_price,
            'exitTime': exit_time, 'exitPrice': exit_price,
            'exitReason': reason, 'tradeSlPrice': sl_price,
            'tslSeries': tsl_series or {},
            'initialSlPrice': initial_sl if initial_sl is not None else sl_price,
            'normalSlPrice': normal_sl,
            'initialTargetPrice': initial_tgt if initial_tgt is not None else trade_tgt_price,
            'normalTargetPrice': normal_tgt,
            'tradeTargetPrice': trade_tgt_price,
            'simple_mntm_actions': simple_mntm_actions or getattr(self, '_current_simple_mntm_actions', {}) or {}
        }

    def _apply_condition_overrides(self, leg, config, trig_cond):
        if not trig_cond:
            return
        if 'reentry_sl_enabled' in trig_cond:
            leg['reentry_sl_enabled'] = trig_cond.get('reentry_sl_enabled', False)
            config['reentry_sl_enabled'] = trig_cond.get('reentry_sl_enabled', False)
            leg['reentry_sl_type'] = trig_cond.get('reentry_sl_type', 'PERCENTAGE')
            leg['reentry_sl_value'] = trig_cond.get('reentry_sl_value', 10)
            leg['reentry_sl_multiplier_entry_candle'] = trig_cond.get('reentry_sl_multiplier_entry_candle', False)
            leg['reentry_sl_multiplier_value'] = trig_cond.get('reentry_sl_multiplier_value', 2)
        if 'reentry_tsl_enabled' in trig_cond:
            leg['reentry_tsl_enabled'] = trig_cond.get('reentry_tsl_enabled', False)
            config['reentry_tsl_enabled'] = trig_cond.get('reentry_tsl_enabled', False)
            leg['reentry_tsl_type'] = trig_cond.get('reentry_tsl_type', 'PERCENTAGE')
            leg['reentry_tsl_move'] = trig_cond.get('reentry_tsl_move', 0)
            leg['reentry_tsl_trail'] = trig_cond.get('reentry_tsl_trail', 0)
            leg['reentry_tsl_on_close'] = trig_cond.get('reentry_tsl_on_close', False)
            leg['reentry_tsl_on_close_low'] = trig_cond.get('reentry_tsl_on_close_low', False)
            leg['reentry_tsl_on_close_high'] = trig_cond.get('reentry_tsl_on_close_high', False)
            config['reentry_tsl_type'] = leg['reentry_tsl_type']
            config['reentry_tsl_move'] = leg['reentry_tsl_move']
            config['reentry_tsl_trail'] = leg['reentry_tsl_trail']
            config['reentry_tsl_on_close'] = leg['reentry_tsl_on_close']
            config['reentry_tsl_on_close_low'] = leg['reentry_tsl_on_close_low']
            config['reentry_tsl_on_close_high'] = leg['reentry_tsl_on_close_high']
        if 'reentry_target_enabled' in trig_cond:
            leg['reentry_target_enabled'] = trig_cond.get('reentry_target_enabled', False)
            config['reentry_target_enabled'] = trig_cond.get('reentry_target_enabled', False)
            leg['reentry_target_type'] = trig_cond.get('reentry_target_type', 'PERCENTAGE')
            leg['reentry_target_value'] = trig_cond.get('reentry_target_value', 10)
            leg['reentry_target_multiplier_entry_candle'] = trig_cond.get('reentry_target_multiplier_entry_candle', False)
            leg['reentry_target_multiplier_value'] = trig_cond.get('reentry_target_multiplier_value', 2)

    def calc_condition_mtp(self, cond, rtp):
        if not cond or not cond.get('mntm_enabled') or rtp is None:
            return None
        m_mode = cond.get('mntm_mode', 'PLUS_PCT')
        m_val = float(cond.get('mntm_value', 0))
        mtp = rtp
        if 'PLUS_PCT' in m_mode or m_mode == 'PERCENTAGE':
            mtp += (mtp * m_val / 100)
        elif 'PLUS_PTS' in m_mode or m_mode == 'POINTS':
            mtp += m_val
        elif 'MINUS_PCT' in m_mode:
            mtp -= (mtp * m_val / 100)
        elif 'MINUS_PTS' in m_mode:
            mtp -= m_val
        return self.round_to_tick(mtp)

    def format_conditions_display(self, raw_conditions, c_rtp, c_mtp=None, c_peak=None, c_low=None, cond_met=None, cond_rtp_met=None):
        if not raw_conditions:
            return ""
        total = len(raw_conditions)
        parts = []
        for idx, c in enumerate(raw_conditions):
            prefix = f"C{idx + 1}: " if total > 1 else "C1: "
            c_type = c.get('type', 'RE_COST')
            peak_low = ""
            if c_type == 'RE_HIGH':
                peak = c_peak[idx] if c_peak and idx < len(c_peak) else None
                if peak is not None and peak > 0:
                    peak_low = f"Peak: {peak:.2f}: "
            elif c_type == 'RE_LOW':
                low = c_low[idx] if c_low and idx < len(c_low) else None
                if low is not None and low > 0:
                    peak_low = f"Low: {low:.2f}: "

            rtp_val = c_rtp[idx] if c_rtp and idx < len(c_rtp) else None
            rtp_str = f"RTP: {rtp_val:.2f}" if rtp_val is not None else "RTP: 0.00"

            mtp_val = c_mtp[idx] if c_mtp and idx < len(c_mtp) else None
            mtp_str = ""
            if c.get('mntm_enabled') and mtp_val is not None:
                mtp_str = f": MTP: {mtp_val:.2f}"

            status = ""
            if cond_met and idx < len(cond_met) and cond_met[idx]:
                status = " ✓"
            elif cond_rtp_met and idx < len(cond_rtp_met) and cond_rtp_met[idx] and c.get('mntm_enabled'):
                status = " [Waiting MTP]"

            parts.append(f"{prefix}{peak_low}{rtp_str}{mtp_str}{status}")
        return " | ".join(parts)

    def _calc_level_with_mode(self, base_val, mode, val):
        if base_val is None:
            return None
        val = float(val or 0)
        m = mode or ''
        out = float(base_val)
        if 'PLUS_PCT' in m or m == 'PERCENTAGE':
            out += (out * val / 100.0)
        elif 'PLUS_PTS' in m or m == 'POINTS':
            out += val
        elif 'MINUS_PCT' in m:
            out -= (out * val / 100.0)
        elif 'MINUS_PTS' in m:
            out -= val
        return self.round_to_tick(out)

    def _get_max_reentry_for_cfg(self, cfg, is_sl_top=False):
        if not cfg:
            return 0
        m = int(cfg.get('no_of_reentry', 0)) if (is_sl_top and cfg.get('reentry_enabled')) else 0
        if cfg.get('re_asap_enabled'):
            m = int(cfg.get('re_asap_max_entries', m))
        if (
            cfg.get('recost_enabled')
            or cfg.get('resl_enabled')
            or cfg.get('retgt_enabled')
            or cfg.get('rehigh_enabled')
            or cfg.get('relow_enabled')
        ):
            m = max(m, int(cfg.get('max_reentry', 1)))
        if cfg.get('reentry_conditions') and len(cfg.get('reentry_conditions')) > 0:
            cond_max = int(
                cfg.get('max_reentry')
                if cfg.get('max_reentry') is not None
                else cfg['reentry_conditions'][0].get('max_reentry', 1)
            )
            m = max(m, cond_max)
        return m

    def _resolve_reentry_profile(self, leg, exit_reason):
        """Returns (trigger_type, cfg_dict, max_entries, no_reentry_on_exit_candle_flag)."""
        if exit_reason == 'TARGET':
            target_cfg = leg.get('target_reentry')
            if isinstance(target_cfg, dict):
                cfg = target_cfg
            elif leg.get('reentry_type') == 'REENTRY_ON_TARGET':
                # Backward compat for older saved strategies using single reentry_type
                cfg = leg
            else:
                cfg = {}
            max_m = self._get_max_reentry_for_cfg(cfg, is_sl_top=False)
            no_candle = bool(cfg.get('no_reentry_on_target_candle', cfg.get('no_reentry_on_sl_candle', False)))
            return 'TARGET', cfg, max_m, no_candle

        # SL or TSL exit
        has_new_target_cfg = isinstance(leg.get('target_reentry'), dict)
        if not has_new_target_cfg and leg.get('reentry_type') == 'REENTRY_ON_TARGET':
            return 'SL', {}, 0, False
        max_m = self._get_max_reentry_for_cfg(leg, is_sl_top=True)
        no_candle = bool(leg.get('no_reentry_on_sl_candle', False))
        return 'SL', leg, max_m, no_candle

    def calculate_leg_trades(self, leg, df, config, index_name, expiry, year, month, date_str, step, index_df, current_strike):
        all_trades = []
        sl_reentry_count = 0
        target_reentry_count = 0
        leg['simple_mntm_actions'] = {}
        self._current_simple_mntm_actions = {}

        is_exhausted = True
        master_leg_df = df
        pending_reentry_method = None
        pending_rtp = None
        pending_mtp = None
        pending_rtp_hit_time = None
        pending_override_entry_price = None
        pending_conditions_str = None

        base_resl_rtp = None
        base_resl_mtp = None
        base_resl_sl_hit = None
        base_retgt_rtp = None
        base_retgt_mtp = None
        base_retgt_tgt_hit = None
        first_sl_hit_price = None
        first_tgt_hit_price = None

        while df.height > 0:
            total_reentry_count = sl_reentry_count + target_reentry_count
            trade_info, remaining_df, exit_reason = self.calculate_trade_vectorized(
                leg, df, config, total_reentry_count > 0, pending_override_entry_price
            )

            if not trade_info: break
            trade_info['strike'] = current_strike
            trade_info['option_type'] = leg.get('option_type')
            trade_info['side'] = leg.get('side')
            trade_info['lots'] = leg.get('lots', 1)
            trade_info['leg_config'] = leg.copy()
            trade_info['reentry_method'] = pending_reentry_method
            trade_info['reentry_rtp'] = pending_rtp
            trade_info['reentry_mtp'] = pending_mtp
            trade_info['rtp_hit_time'] = pending_rtp_hit_time
            trade_info['reentry_conditions_str'] = pending_conditions_str
            pending_reentry_method = None
            pending_rtp = None
            pending_mtp = None
            pending_rtp_hit_time = None
            pending_override_entry_price = None
            pending_conditions_str = None
            all_trades.append(trade_info)

            if exit_reason in ('SL', 'TSL') and first_sl_hit_price is None:
                first_sl_hit_price = trade_info['exitPrice']
            elif exit_reason == 'TARGET' and first_tgt_hit_price is None:
                first_tgt_hit_price = trade_info['exitPrice']

            if exit_reason == 'END_OF_DAY': break

            re_trigger, re_cfg, max_for_trigger, no_exit_candle = self._resolve_reentry_profile(leg, exit_reason)
            trade_info['reentry_cfg_used'] = re_cfg
            current_trigger_count = target_reentry_count if re_trigger == 'TARGET' else sl_reentry_count

            if current_trigger_count >= max_for_trigger and not re_cfg.get('lazy_leg_enabled'):
                break

            rtp = None
            wait_dir = 'UP'

            def _increment_trigger_count():
                nonlocal sl_reentry_count, target_reentry_count
                if re_trigger == 'TARGET':
                    target_reentry_count += 1
                else:
                    sl_reentry_count += 1

            # LAZY LEG Logic (works on SL/TSL with top-level lazy_leg or TARGET with target_reentry.lazy_leg)
            lazy_allowed = (
                bool(re_cfg.get('lazy_leg_enabled'))
                and ((re_trigger == 'TARGET' and exit_reason == 'TARGET') or (re_trigger == 'SL' and exit_reason in ('SL', 'TSL')))
            )
            if lazy_allowed:
                lazy_config = re_cfg.get('lazy_leg')
                if lazy_config:
                    if remaining_df.height > 1:
                        re_entry_time = remaining_df['time'][1]
                        
                        spot_row = index_df.filter(pl.col('time') == re_entry_time)
                        if spot_row.height > 0:
                            new_spot_price = spot_row['open'][0]
                            new_target_strike = self.get_target_strike(lazy_config, new_spot_price, step, index_name, year, month, expiry, date_str, re_entry_time)
                            
                            res = self.get_valid_option_data_with_fallback(index_name, year, month, date_str, expiry, new_target_strike, lazy_config.get('option_type'), step, re_entry_time, 5, 'ALTERNATE')
                            if res['data'] is not None and res['data'].height > 0:
                                current_strike = res['strike']
                                new_leg_df = res['data'].with_columns(
                                    pl.col('datetime').cast(pl.Utf8).str.split(' ').list.last().str.slice(0, 8).alias('time')
                                ).sort('time')
                                
                                df = new_leg_df.filter(pl.col('time') >= re_entry_time)
                                
                                # Lazy Leg Momentum Wait
                                if lazy_config.get('simple_mntm_enabled'):
                                    base_otp = df['open'][0]
                                    m_type = lazy_config.get('simple_mntm_type', 'NORMAL')
                                    mntm_mode = lazy_config.get('simple_mntm_mode', 'PLUS_PCT')
                                    mntm_val = float(lazy_config.get('simple_mntm_value', 0))

                                    if m_type == 'HIGH':
                                        target_on_close = bool(lazy_config.get('simple_mntm_target_on_close'))
                                        if target_on_close:
                                            times = df['time'].to_list()
                                            opens = df['open'].to_list()
                                            highs = df['high'].to_list()
                                            lows = df['low'].to_list()
                                            cur_peak = max(base_otp, highs[0])
                                            if 'PCT' in mntm_mode:
                                                rtp = cur_peak * (1 - mntm_val / 100)
                                            else:
                                                rtp = cur_peak - mntm_val
                                            committed_target = self.round_to_tick(rtp)
                                            cross_idx = None
                                            for idx in range(1, len(times)):
                                                c_open = opens[idx]
                                                c_high = highs[idx]
                                                c_low = lows[idx]
                                                hit = (c_high >= committed_target) if c_open < committed_target else (c_low <= committed_target)
                                                if hit:
                                                    cross_idx = idx
                                                    break
                                                else:
                                                    if c_high > cur_peak:
                                                        cur_peak = c_high
                                                    if 'PCT' in mntm_mode:
                                                        rtp = cur_peak * (1 - mntm_val / 100)
                                                    else:
                                                        rtp = cur_peak - mntm_val
                                                    committed_target = self.round_to_tick(rtp)
                                            if cross_idx is not None:
                                                df = df[cross_idx:]
                                                re_entry_time = df['time'][0]
                                                pending_override_entry_price = committed_target
                                            else:
                                                df = df[0:0]
                                        else:
                                            cum_high = df.select(pl.col('high')).to_series().cum_max()
                                            cum_high = cum_high.map_elements(lambda x: max(x, base_otp), return_dtype=pl.Float64)
                                            if 'PCT' in mntm_mode:
                                                rtp_series = cum_high * (1 - mntm_val / 100)
                                            else:
                                                rtp_series = cum_high - mntm_val
                                            rtp_series = rtp_series.map_elements(lambda x: self.round_to_tick(x), return_dtype=pl.Float64)
                                            prev_cum_high = cum_high.shift(1).fill_null(base_otp)
                                            is_peak_updated = (cum_high > prev_cum_high) | (pl.Series(range(df.height)) == 0)
                                            check_bottom_series = df.select(pl.when(is_peak_updated).then(pl.col('close')).otherwise(pl.col('low'))).to_series()
                                            high_series = df.select(pl.col('high')).to_series()
                                            cross_mask = (check_bottom_series <= rtp_series) & (rtp_series <= high_series)
                                            if cross_mask.any():
                                                cross_idx = cross_mask.arg_true()[0]
                                                df = df[cross_idx:]
                                                re_entry_time = df['time'][0]
                                                pending_override_entry_price = rtp_series[cross_idx]
                                            else:
                                                df = df[0:0]
                                    elif m_type == 'LOW':
                                        target_on_close = bool(lazy_config.get('simple_mntm_target_on_close'))
                                        if target_on_close:
                                            times = df['time'].to_list()
                                            opens = df['open'].to_list()
                                            highs = df['high'].to_list()
                                            lows = df['low'].to_list()
                                            cur_low = min(base_otp, lows[0])
                                            if 'PCT' in mntm_mode:
                                                rtp = cur_low * (1 + mntm_val / 100)
                                            else:
                                                rtp = cur_low + mntm_val
                                            committed_target = self.round_to_tick(rtp)
                                            cross_idx = None
                                            for idx in range(1, len(times)):
                                                c_open = opens[idx]
                                                c_high = highs[idx]
                                                c_low = lows[idx]
                                                hit = (c_low <= committed_target) if c_open > committed_target else (c_high >= committed_target)
                                                if hit:
                                                    cross_idx = idx
                                                    break
                                                else:
                                                    if c_low < cur_low:
                                                        cur_low = c_low
                                                    if 'PCT' in mntm_mode:
                                                        rtp = cur_low * (1 + mntm_val / 100)
                                                    else:
                                                        rtp = cur_low + mntm_val
                                                    committed_target = self.round_to_tick(rtp)
                                            if cross_idx is not None:
                                                df = df[cross_idx:]
                                                re_entry_time = df['time'][0]
                                                pending_override_entry_price = committed_target
                                            else:
                                                df = df[0:0]
                                        else:
                                            cum_low = df.select(pl.col('low')).to_series().cum_min()
                                            cum_low = cum_low.map_elements(lambda x: min(x, base_otp), return_dtype=pl.Float64)
                                            if 'PCT' in mntm_mode:
                                                rtp_series = cum_low * (1 + mntm_val / 100)
                                            else:
                                                rtp_series = cum_low + mntm_val
                                            rtp_series = rtp_series.map_elements(lambda x: self.round_to_tick(x), return_dtype=pl.Float64)
                                            prev_cum_low = cum_low.shift(1).fill_null(base_otp)
                                            is_low_updated = (cum_low < prev_cum_low) | (pl.Series(range(df.height)) == 0)
                                            check_top_series = df.select(pl.when(is_low_updated).then(pl.col('close')).otherwise(pl.col('high'))).to_series()
                                            low_series = df.select(pl.col('low')).to_series()
                                            cross_mask = (low_series <= rtp_series) & (rtp_series <= check_top_series)
                                            if cross_mask.any():
                                                cross_idx = cross_mask.arg_true()[0]
                                                df = df[cross_idx:]
                                                re_entry_time = df['time'][0]
                                                pending_override_entry_price = rtp_series[cross_idx]
                                            else:
                                                df = df[0:0]
                                    else:
                                        mtp = base_otp
                                        if 'PLUS_PCT' in mntm_mode or mntm_mode == 'PLUS_PCT': mtp += (mtp * mntm_val / 100)
                                        elif 'PLUS_PTS' in mntm_mode or mntm_mode == 'PLUS_PTS': mtp += mntm_val
                                        elif 'MINUS_PCT' in mntm_mode or mntm_mode == 'MINUS_PCT': mtp -= (mtp * mntm_val / 100)
                                        elif 'MINUS_PTS' in mntm_mode or mntm_mode == 'MINUS_PTS': mtp -= mntm_val
                                        mtp = self.round_to_tick(mtp)

                                        if wait_dir == 'DOWN':
                                            cross_expr = pl.when(pl.col('open') >= mtp).then(pl.col('low') <= mtp).otherwise(pl.col('high') >= mtp)
                                        else:
                                            cross_expr = pl.when(pl.col('open') <= mtp).then(pl.col('high') >= mtp).otherwise(pl.col('low') <= mtp)
                                        cross_mask = df.select(cross_expr).to_series()
                                        if cross_mask.any():
                                            cross_idx = cross_mask.arg_true()[0]
                                            df = df[cross_idx:]
                                            re_entry_time = df['time'][0]
                                            pending_override_entry_price = mtp
                                        else:
                                            df = df[0:0]
                                
                                if df.height > 0:
                                    pending_reentry_method = 'LAZY'
                                    leg = lazy_config
                                    sl_reentry_count = 0
                                    target_reentry_count = 0
                                    base_resl_rtp = None
                                    base_resl_mtp = None
                                    base_resl_sl_hit = None
                                    base_retgt_rtp = None
                                    base_retgt_mtp = None
                                    base_retgt_tgt_hit = None
                                    master_leg_df = pl.concat([master_leg_df.filter(pl.col('time') < re_entry_time), df])
                                    continue
                                else:
                                    is_exhausted = False
                                    break
                    
                    is_exhausted = False
                    break

            if current_trigger_count >= max_for_trigger:
                break

            # Re-entry triggers (scoped to resolved SL or Target reentry profile)
            if re_cfg.get('re_asap_enabled'):
                pending_reentry_method = 'ASAP'
                _increment_trigger_count()
                if remaining_df.height > 1:
                    re_entry_time = remaining_df['time'][1]
                    
                    # Fetch spot price to calculate new strike
                    spot_row = index_df.filter(pl.col('time') == re_entry_time)
                    if spot_row.height > 0:
                        new_spot_price = spot_row['open'][0]
                        new_target_strike = self.get_target_strike(leg, new_spot_price, step, index_name, year, month, expiry, date_str, re_entry_time)
                        
                        if new_target_strike != current_strike:
                            res = self.get_valid_option_data_with_fallback(index_name, year, month, date_str, expiry, new_target_strike, leg.get('option_type'), step, re_entry_time, 5, 'ALTERNATE')
                            if res['data'] is not None and res['data'].height > 0:
                                current_strike = res['strike']
                                new_leg_df = res['data']
                                new_leg_df = new_leg_df.with_columns(
                                    pl.col('datetime').cast(pl.Utf8).str.split(' ').list.last().str.slice(0, 8).alias('time')
                                ).sort('time')
                                
                                df = new_leg_df.filter(pl.col('time') >= re_entry_time)
                                # Stitch the master_leg_df
                                master_leg_df = pl.concat([master_leg_df.filter(pl.col('time') < re_entry_time), df])
                                continue
                                
                    # If strike hasn't changed or failed to fetch, just use the remaining_df
                    df = remaining_df[1:]
                    continue
                else:
                    is_exhausted = False
                    break
                    
            if re_cfg.get('reentry_conditions') and len(re_cfg.get('reentry_conditions')) > 0:
                raw_conditions = re_cfg.get('reentry_conditions')[:5]
                search_df = remaining_df
                if no_exit_candle:
                    search_df = remaining_df[1:] if remaining_df.height > 1 else remaining_df[0:0]

                if search_df.height == 0:
                    is_exhausted = False
                    break

                otp = all_trades[0]['entryPrice'] if len(all_trades) > 0 and 'entryPrice' in all_trades[0] else trade_info['entryPrice']
                sl_hit = first_sl_hit_price if first_sl_hit_price is not None else trade_info['exitPrice']
                tgt_hit = first_tgt_hit_price if first_tgt_hit_price is not None else trade_info['exitPrice']
                exit_price = trade_info['exitPrice']
                exit_time = trade_info['exitTime']

                num_conds = len(raw_conditions)
                cond_rtp_met = [False] * num_conds
                cond_met = [False] * num_conds
                cond_met_idx = [None] * num_conds
                cond_met_rtp = [None] * num_conds
                cond_met_price = [None] * num_conds
                c_rtp = [None] * num_conds
                c_mtp = [None] * num_conds
                c_peak = [exit_price] * num_conds
                c_low = [exit_price] * num_conds
                c_committed_rtp = [None] * num_conds

                for i, c in enumerate(raw_conditions):
                    c_type = c.get('type', 'RE_COST')
                    if c_type == 'RE_COST':
                        c_rtp[i] = self._calc_level_with_mode(otp, c.get('recost_mode', 'RECOST_PLUS_PCT'), c.get('recost_value', 0))
                        c_mtp[i] = self.calc_condition_mtp(c, c_rtp[i])
                    elif c_type == 'RE_SL':
                        c_rtp[i] = self._calc_level_with_mode(sl_hit, c.get('resl_mode', 'RESL_PLUS_PCT'), c.get('resl_value', 0))
                        c_mtp[i] = self.calc_condition_mtp(c, c_rtp[i])
                    elif c_type == 'RE_TARGET':
                        c_rtp[i] = self._calc_level_with_mode(tgt_hit, c.get('retgt_mode', 'RETGT_PLUS_PCT'), c.get('retgt_value', 0))
                        c_mtp[i] = self.calc_condition_mtp(c, c_rtp[i])
                    elif c_type == 'RE_HIGH':
                        mode = c.get('rehigh_mode', 'REHIGH_MINUS_PTS')
                        val = float(c.get('rehigh_value', 0))
                        rtp = exit_price * (1 - val / 100) if mode == 'REHIGH_MINUS_PCT' else exit_price - val
                        c_rtp[i] = self.round_to_tick(rtp)
                        c_mtp[i] = self.calc_condition_mtp(c, c_rtp[i])
                        if c.get('rehigh_rtp_on_close'):
                            c_committed_rtp[i] = c_rtp[i]
                    elif c_type == 'RE_LOW':
                        mode = c.get('relow_mode', 'RELOW_PLUS_PTS')
                        val = float(c.get('relow_value', 0))
                        rtp = exit_price * (1 + val / 100) if mode == 'RELOW_PLUS_PCT' else exit_price + val
                        c_rtp[i] = self.round_to_tick(rtp)
                        c_mtp[i] = self.calc_condition_mtp(c, c_rtp[i])
                        if c.get('relow_rtp_on_close'):
                            c_committed_rtp[i] = c_rtp[i]

                trade_info['next_conditions_str'] = self.format_conditions_display(raw_conditions, c_rtp, c_mtp, c_peak, c_low)

                groups = []
                cur_group = []
                for idx, c in enumerate(raw_conditions):
                    if idx == 0:
                        cur_group.append(idx)
                    elif c.get('operator') == 'AND':
                        cur_group.append(idx)
                    else:
                        groups.append(cur_group)
                        cur_group = [idx]
                if cur_group:
                    groups.append(cur_group)

                times = search_df['time'].to_list()
                opens = search_df['open'].to_list()
                highs = search_df['high'].to_list()
                lows = search_df['low'].to_list()
                closes = search_df['close'].to_list()

                trigger_candle_idx = None
                satisfied_group = None
                trig_idx = None
                conditions_timeline = {}

                for k in range(len(times)):
                    cur_time = times[k]
                    cur_open = opens[k]
                    cur_high = highs[k]
                    cur_low = lows[k]
                    cur_close = closes[k]
                    prev_tick = closes[k - 1] if k > 0 else exit_price
                    is_exit_candle = (cur_time == exit_time)
                    peak_or_low_changed = False

                    for i, c in enumerate(raw_conditions):
                        if cond_met[i]:
                            continue
                        c_type = c.get('type', 'RE_COST')

                        # 1. If RTP was already met on a prior candle, check if MTP is hit on this candle
                        if cond_rtp_met[i]:
                            if c.get('mntm_enabled') and c_mtp[i] is not None:
                                target_mtp = c_mtp[i]
                                base_rtp = cond_met_rtp[i] or c_rtp[i]
                                mtp_hit = False
                                if target_mtp > base_rtp:
                                    if cur_open <= target_mtp:
                                        mtp_hit = (cur_high >= target_mtp)
                                    else:
                                        mtp_hit = (cur_low <= target_mtp)
                                elif target_mtp < base_rtp:
                                    if cur_open >= target_mtp:
                                        mtp_hit = (cur_low <= target_mtp)
                                    else:
                                        mtp_hit = (cur_high >= target_mtp)
                                else:
                                    mtp_hit = True

                                if mtp_hit:
                                    cond_met[i] = True
                                    cond_met_idx[i] = k
                                    cond_met_price[i] = target_mtp
                            else:
                                cond_met[i] = True
                                cond_met_idx[i] = k
                                cond_met_price[i] = cond_met_rtp[i]
                            continue

                        # 2. Check if RTP is hit on this candle
                        if c_type in ('RE_COST', 'RE_SL', 'RE_TARGET'):
                            rtp = c_rtp[i]
                            wait_dir = 'DOWN' if exit_price > rtp else 'UP'
                            hit = False
                            if is_exit_candle:
                                if wait_dir == 'DOWN':
                                    hit = (exit_price >= rtp >= cur_close)
                                else:
                                    hit = (exit_price <= rtp <= cur_close)
                            else:
                                if wait_dir == 'DOWN':
                                    if cur_open < rtp:
                                        hit = (cur_high >= rtp)
                                    else:
                                        hit = (prev_tick >= rtp and cur_low <= rtp) or (cur_close <= rtp)
                                else:
                                    if cur_open > rtp:
                                        hit = (cur_low <= rtp)
                                    else:
                                        hit = (prev_tick <= rtp and cur_high >= rtp) or (cur_close >= rtp)
                            if hit:
                                cond_rtp_met[i] = True
                                cond_met_rtp[i] = rtp
                                if not (c.get('mntm_enabled') and c_mtp[i] is not None):
                                    cond_met[i] = True
                                    cond_met_idx[i] = k
                                    cond_met_price[i] = rtp

                        elif c_type == 'RE_HIGH':
                            mode = c.get('rehigh_mode', 'REHIGH_MINUS_PTS')
                            val = float(c.get('rehigh_value', 0))
                            rtp_on_close = c.get('rehigh_rtp_on_close', False)
                            hit = False

                            if is_exit_candle:
                                c_peak[i] = max(exit_price, cur_close)
                                peak = c_peak[i]
                                rtp = peak * (1 - val / 100) if mode == 'REHIGH_MINUS_PCT' else peak - val
                                c_rtp[i] = self.round_to_tick(rtp)
                                c_mtp[i] = self.calc_condition_mtp(c, c_rtp[i])
                                if rtp_on_close:
                                    c_committed_rtp[i] = c_rtp[i]
                            else:
                                if cur_high > c_peak[i]:
                                    c_peak[i] = cur_high
                                    peak_or_low_changed = True
                                peak = c_peak[i]
                                rtp = peak * (1 - val / 100) if mode == 'REHIGH_MINUS_PCT' else peak - val
                                rtp = self.round_to_tick(rtp)
                                c_rtp[i] = rtp
                                c_mtp[i] = self.calc_condition_mtp(c, c_rtp[i])

                                check_rtp = c_committed_rtp[i] if (rtp_on_close and c_committed_rtp[i] is not None) else rtp
                                if cur_open < check_rtp:
                                    hit = (cur_high >= check_rtp)
                                else:
                                    hit = (cur_low <= check_rtp)

                                if rtp_on_close:
                                    c_committed_rtp[i] = rtp

                            if hit:
                                cond_rtp_met[i] = True
                                target_trigger_rtp = check_rtp if rtp_on_close else c_rtp[i]
                                cond_met_rtp[i] = target_trigger_rtp
                                if not (c.get('mntm_enabled') and c_mtp[i] is not None):
                                    cond_met[i] = True
                                    cond_met_idx[i] = k
                                    cond_met_price[i] = target_trigger_rtp

                        elif c_type == 'RE_LOW':
                            mode = c.get('relow_mode', 'RELOW_PLUS_PTS')
                            val = float(c.get('relow_value', 0))
                            rtp_on_close = c.get('relow_rtp_on_close', False)
                            hit = False

                            if is_exit_candle:
                                c_low[i] = min(exit_price, cur_close)
                                low = c_low[i]
                                rtp = low * (1 + val / 100) if mode == 'RELOW_PLUS_PCT' else low + val
                                c_rtp[i] = self.round_to_tick(rtp)
                                c_mtp[i] = self.calc_condition_mtp(c, c_rtp[i])
                                if rtp_on_close:
                                    c_committed_rtp[i] = c_rtp[i]
                            else:
                                if cur_low < c_low[i]:
                                    c_low[i] = cur_low
                                    peak_or_low_changed = True
                                low = c_low[i]
                                rtp = low * (1 + val / 100) if mode == 'RELOW_PLUS_PCT' else low + val
                                rtp = self.round_to_tick(rtp)
                                c_rtp[i] = rtp
                                c_mtp[i] = self.calc_condition_mtp(c, c_rtp[i])

                                check_rtp = c_committed_rtp[i] if (rtp_on_close and c_committed_rtp[i] is not None) else rtp
                                if cur_open > check_rtp:
                                    hit = (cur_low <= check_rtp)
                                else:
                                    hit = (cur_high >= check_rtp)

                                if rtp_on_close:
                                    c_committed_rtp[i] = rtp

                            if hit:
                                cond_rtp_met[i] = True
                                target_trigger_rtp = check_rtp if rtp_on_close else c_rtp[i]
                                cond_met_rtp[i] = target_trigger_rtp
                                if not (c.get('mntm_enabled') and c_mtp[i] is not None):
                                    cond_met[i] = True
                                    cond_met_idx[i] = k
                                    cond_met_price[i] = target_trigger_rtp

                    for grp in groups:
                        if all(cond_met[ci] for ci in grp):
                            satisfied_group = grp
                            trigger_candle_idx = k
                            trig_idx = next((ci for ci in grp if cond_met_idx[ci] == k), grp[-1])
                            break

                    if satisfied_group is not None:
                        break
                    else:
                        if not is_exit_candle:
                            any_waiting = any(cond_rtp_met[ci] and not cond_met[ci] for ci in range(num_conds))
                            if any_waiting or peak_or_low_changed:
                                conditions_timeline[cur_time] = self.format_conditions_display(
                                    raw_conditions, c_rtp, c_mtp, c_peak, c_low,
                                    cond_met=cond_met, cond_rtp_met=cond_rtp_met
                                )

                if satisfied_group is not None and trig_idx is not None:
                    trig_cond = raw_conditions[trig_idx]
                    trig_rtp = cond_met_rtp[trig_idx] or c_rtp[trig_idx] or exit_price
                    trig_price = cond_met_price[trig_idx] or trig_rtp
                    trig_type = trig_cond.get('type', 'COND')
                    trig_mtp = c_mtp[trig_idx] if trig_cond.get('mntm_enabled') else None

                    _increment_trigger_count()
                    pending_reentry_method = f"C{trig_idx + 1}: {trig_type}" if num_conds > 1 else f"C1: {trig_type}"
                    pending_rtp = trig_rtp
                    pending_mtp = trig_mtp
                    pending_rtp_hit_time = times[cond_met_idx[trig_idx]] if cond_met_idx[trig_idx] is not None else times[trigger_candle_idx]
                    pending_override_entry_price = trig_price

                    cond_met_flags = [False] * num_conds
                    for ci in satisfied_group:
                        cond_met_flags[ci] = True
                    pending_conditions_str = self.format_conditions_display(
                        raw_conditions, c_rtp, c_mtp, c_peak, c_low, cond_met=cond_met_flags
                    )

                    trade_info['next_rtp'] = trig_rtp
                    trade_info['next_mtp'] = trig_mtp
                    trade_info['conditions_timeline'] = conditions_timeline
                    trade_info['reentry_method_triggered'] = trig_type

                    self._apply_condition_overrides(leg, config, trig_cond)
                    if trig_cond.get('entry_on_candle_open'):
                        if trigger_candle_idx + 1 < search_df.height:
                            df = search_df[trigger_candle_idx + 1:]
                            pending_override_entry_price = df['open'][0]
                            continue
                        else:
                            trade_info['conditions_timeline'] = conditions_timeline
                            is_exhausted = False
                            break
                    df = search_df[trigger_candle_idx:]
                    continue
                else:
                    trade_info['conditions_timeline'] = conditions_timeline
                    is_exhausted = False
                    break

            elif re_cfg.get('recost_enabled'):
                rtp = self._calc_level_with_mode(trade_info['entryPrice'], re_cfg.get('recost_mode', 'RECOST_PLUS_PCT'), re_cfg.get('recost_value', 0))
                trade_info['next_rtp'] = rtp
                wait_dir = 'DOWN' if trade_info['exitPrice'] > rtp else 'UP'

                mtp = None
                if re_cfg.get('recost_mntm_enabled'):
                    mtp = self._calc_level_with_mode(rtp, re_cfg.get('recost_mntm_mode', 'RECOST_PLUS_PCT'), re_cfg.get('recost_mntm_value', 0))
                    trade_info['next_mtp'] = mtp

            elif re_cfg.get('resl_enabled'):
                if current_trigger_count > 0 and base_resl_rtp is not None:
                    rtp = base_resl_rtp
                    mtp = base_resl_mtp
                    sl_hit = base_resl_sl_hit
                    trade_info['next_rtp'] = rtp
                    trade_info['next_mtp'] = mtp
                    wait_dir = 'DOWN' if trade_info['exitPrice'] > rtp else 'UP'
                else:
                    sl_hit = trade_info['exitPrice']
                    rtp = self._calc_level_with_mode(sl_hit, re_cfg.get('resl_mode', 'RESL_PLUS_PCT'), re_cfg.get('resl_value', 0))
                    trade_info['next_rtp'] = rtp
                    wait_dir = 'DOWN' if sl_hit > rtp else 'UP'

                    mtp = None
                    if re_cfg.get('resl_mntm_enabled'):
                        mtp = self._calc_level_with_mode(rtp, re_cfg.get('resl_mntm_mode', 'RESL_PLUS_PCT'), re_cfg.get('resl_mntm_value', 0))
                        trade_info['next_mtp'] = mtp

                    base_resl_rtp = rtp
                    base_resl_mtp = mtp
                    base_resl_sl_hit = sl_hit

            elif re_cfg.get('retgt_enabled'):
                if current_trigger_count > 0 and base_retgt_rtp is not None:
                    rtp = base_retgt_rtp
                    mtp = base_retgt_mtp
                    tgt_hit = base_retgt_tgt_hit
                    trade_info['next_rtp'] = rtp
                    trade_info['next_mtp'] = mtp
                    wait_dir = 'DOWN' if trade_info['exitPrice'] > rtp else 'UP'
                else:
                    tgt_hit = trade_info['exitPrice']
                    rtp = self._calc_level_with_mode(tgt_hit, re_cfg.get('retgt_mode', 'RETGT_PLUS_PCT'), re_cfg.get('retgt_value', 0))
                    trade_info['next_rtp'] = rtp
                    wait_dir = 'DOWN' if tgt_hit > rtp else 'UP'

                    mtp = None
                    if re_cfg.get('retgt_mntm_enabled'):
                        mtp = self._calc_level_with_mode(rtp, re_cfg.get('retgt_mntm_mode', 'RETGT_PLUS_PCT'), re_cfg.get('retgt_mntm_value', 0))
                        trade_info['next_mtp'] = mtp

                    base_retgt_rtp = rtp
                    base_retgt_mtp = mtp
                    base_retgt_tgt_hit = tgt_hit

            elif re_cfg.get('rehigh_enabled'):
                exit_price = trade_info['exitPrice']
                mode = re_cfg.get('rehigh_mode', 'REHIGH_MINUS_PTS')
                val = float(re_cfg.get('rehigh_value', 0))

                # For REHIGH, we need to track the peak from exit onwards
                search_df = remaining_df
                if no_exit_candle:
                    search_df = remaining_df[1:] if remaining_df.height > 1 else remaining_df[0:0]
                
                if search_df.height > 0:
                    # Find the peak price (cumulative max of high)
                    peak_col = pl.when(pl.col('time') == trade_info['exitTime']).then(pl.col('close')).otherwise(pl.col('high'))
                    cum_high = search_df.select(peak_col).to_series().cum_max()
                    peak_start = max(exit_price, cum_high[0])
                    cum_high = cum_high.map_elements(lambda x: max(x, exit_price), return_dtype=pl.Float64)
                    
                    # RTP = peak - val (the price must fall from the peak)
                    if mode == 'REHIGH_MINUS_PCT':
                        rtp_series = cum_high * (1 - val / 100)
                        initial_rtp = exit_price * (1 - val / 100)
                    elif mode == 'REHIGH_MINUS_PTS':
                        rtp_series = cum_high - val
                        initial_rtp = exit_price - val
                    else:
                        rtp_series = cum_high
                        initial_rtp = exit_price
                    
                    rtp_series = rtp_series.map_elements(lambda x: self.round_to_tick(x), return_dtype=pl.Float64)
                    initial_rtp = self.round_to_tick(initial_rtp)
                    check_rtp_series = rtp_series.shift(1).fill_null(initial_rtp)
                    
                    # RTP hit: low drops to or below the previous candle's rtp level (from open >= check_rtp_series) or high reaches it (from open < check_rtp_series)
                    rtp_hit_expr = pl.when(pl.col('time') == trade_info['exitTime']).then(
                        (pl.col('high') >= check_rtp_series) & (pl.col('low') <= check_rtp_series)
                    ).otherwise(
                        pl.when(pl.col('open') >= check_rtp_series).then(pl.col('low') <= check_rtp_series).otherwise(pl.col('high') >= check_rtp_series)
                    )
                    rtp_hit_mask = search_df.select(rtp_hit_expr).to_series()
                    
                    if rtp_hit_mask.any():
                        rtp_idx = rtp_hit_mask.arg_true()[0]
                        rtp = check_rtp_series[rtp_idx]
                        
                        mtp = None
                        if re_cfg.get('rehigh_mntm_enabled'):
                            m_mode = re_cfg.get('rehigh_mntm_mode', 'REHIGH_PLUS_PCT')
                            m_val = float(re_cfg.get('rehigh_mntm_value', 0))
                            mtp = rtp
                            if m_mode in ('REHIGH_PLUS_PCT', 'PLUS_PCT', 'PERCENTAGE'): mtp += (mtp * m_val / 100)
                            elif m_mode in ('REHIGH_PLUS_PTS', 'PLUS_PTS', 'POINTS'): mtp += m_val
                            elif m_mode in ('REHIGH_MINUS_PCT', 'MINUS_PCT'): mtp -= (mtp * m_val / 100)
                            elif m_mode in ('REHIGH_MINUS_PTS', 'MINUS_PTS'): mtp -= m_val
                            mtp = self.round_to_tick(mtp)
                            
                            # Find MTP crossing after RTP hit
                            mtp_search = search_df[rtp_idx + 1:]
                            mtp_wait_dir = 'DOWN' if mtp < rtp else 'UP'
                            if mtp_wait_dir == 'DOWN':
                                mtp_cross_expr = pl.when(pl.col('time') == trade_info['exitTime']).then(
                                    pl.col('close') <= mtp
                                ).otherwise(
                                    pl.when(pl.col('open') >= mtp).then(pl.col('low') <= mtp).otherwise(pl.col('high') >= mtp)
                                )
                            else:
                                mtp_cross_expr = pl.when(pl.col('time') == trade_info['exitTime']).then(
                                    pl.col('close') >= mtp
                                ).otherwise(
                                    pl.when(pl.col('open') <= mtp).then(pl.col('high') >= mtp).otherwise(pl.col('low') <= mtp)
                                )
                            mtp_mask = mtp_search.select(mtp_cross_expr).to_series()
                            if mtp_mask.any():
                                mtp_idx = mtp_mask.arg_true()[0]
                                _increment_trigger_count()
                                pending_reentry_method = 'REHIGH'
                                pending_rtp = rtp
                                pending_mtp = mtp
                                pending_rtp_hit_time = search_df['time'][rtp_idx]
                                trade_info['next_rtp'] = rtp
                                trade_info['next_mtp'] = mtp
                                trade_info['rtp_hit_time_triggered'] = search_df['time'][rtp_idx]
                                trade_info['rtpSeries'] = dict(zip(search_df['time'][:rtp_idx+1].to_list(), rtp_series[:rtp_idx+1].to_list()))
                                trade_info['reentry_method_triggered'] = 'REHIGH'
                                if re_cfg.get('reentry_entry_on_candle_open'):
                                    if mtp_idx + 1 < mtp_search.height:
                                        df = mtp_search[mtp_idx + 1:]
                                        pending_override_entry_price = df['open'][0]
                                        continue
                                    else:
                                        is_exhausted = False
                                        break
                                pending_override_entry_price = mtp
                                df = mtp_search[mtp_idx:]
                                continue
                        else:
                            # No MTP, enter at RTP
                            _increment_trigger_count()
                            pending_reentry_method = 'REHIGH'
                            pending_rtp = rtp
                            trade_info['next_rtp'] = rtp
                            trade_info['rtpSeries'] = dict(zip(search_df['time'][:rtp_idx+1].to_list(), rtp_series[:rtp_idx+1].to_list()))
                            trade_info['reentry_method_triggered'] = 'REHIGH'
                            if re_cfg.get('reentry_entry_on_candle_open'):
                                if rtp_idx + 1 < search_df.height:
                                    df = search_df[rtp_idx + 1:]
                                    pending_override_entry_price = df['open'][0]
                                    continue
                                else:
                                    is_exhausted = False
                                    break
                            pending_override_entry_price = rtp
                            df = search_df[rtp_idx:]
                            continue
                
                is_exhausted = False
                break
                
            elif re_cfg.get('relow_enabled'):
                exit_price = trade_info['exitPrice']
                mode = re_cfg.get('relow_mode', 'RELOW_PLUS_PTS')
                val = float(re_cfg.get('relow_value', 0))
                
                search_df = remaining_df
                if no_exit_candle:
                    search_df = remaining_df[1:] if remaining_df.height > 1 else remaining_df[0:0]
                
                if search_df.height > 0:
                    # Track the trough (cumulative min of low)
                    trough_col = pl.when(pl.col('time') == trade_info['exitTime']).then(pl.col('close')).otherwise(pl.col('low'))
                    cum_low = search_df.select(trough_col).to_series().cum_min()
                    cum_low = cum_low.map_elements(lambda x: min(x, exit_price), return_dtype=pl.Float64)
                    
                    # RTP = trough + val (price must rise from the trough)
                    if mode == 'RELOW_PLUS_PCT':
                        rtp_series = cum_low * (1 + val / 100)
                        initial_rtp = exit_price * (1 + val / 100)
                    elif mode == 'RELOW_PLUS_PTS':
                        rtp_series = cum_low + val
                        initial_rtp = exit_price + val
                    else:
                        rtp_series = cum_low
                        initial_rtp = exit_price
                    
                    rtp_series = rtp_series.map_elements(lambda x: self.round_to_tick(x), return_dtype=pl.Float64)
                    initial_rtp = self.round_to_tick(initial_rtp)
                    check_rtp_series = rtp_series.shift(1).fill_null(initial_rtp)
                    
                    # RTP hit: high rises to or above the previous candle's rtp level (from open <= check_rtp_series) or low reaches it (from open > check_rtp_series)
                    rtp_hit_expr = pl.when(pl.col('time') == trade_info['exitTime']).then(
                        (pl.col('low') <= check_rtp_series) & (pl.col('high') >= check_rtp_series)
                    ).otherwise(
                        pl.when(pl.col('open') <= check_rtp_series).then(pl.col('high') >= check_rtp_series).otherwise(pl.col('low') <= check_rtp_series)
                    )
                    rtp_hit_mask = search_df.select(rtp_hit_expr).to_series()
                    
                    if rtp_hit_mask.any():
                        rtp_idx = rtp_hit_mask.arg_true()[0]
                        rtp = check_rtp_series[rtp_idx]
                        
                        mtp = None
                        if re_cfg.get('relow_mntm_enabled'):
                            m_mode = re_cfg.get('relow_mntm_mode', 'RELOW_PLUS_PCT')
                            m_val = float(re_cfg.get('relow_mntm_value', 0))
                            mtp = rtp
                            if m_mode in ('RELOW_PLUS_PCT', 'PLUS_PCT', 'PERCENTAGE'): mtp += (mtp * m_val / 100)
                            elif m_mode in ('RELOW_PLUS_PTS', 'PLUS_PTS', 'POINTS'): mtp += m_val
                            elif m_mode in ('RELOW_MINUS_PCT', 'MINUS_PCT'): mtp -= (mtp * m_val / 100)
                            elif m_mode in ('RELOW_MINUS_PTS', 'MINUS_PTS'): mtp -= m_val
                            mtp = self.round_to_tick(mtp)
                            
                            mtp_search = search_df[rtp_idx + 1:]
                            mtp_wait_dir = 'DOWN' if mtp < rtp else 'UP'
                            if mtp_wait_dir == 'DOWN':
                                mtp_cross_expr = pl.when(pl.col('time') == trade_info['exitTime']).then(
                                    pl.col('close') <= mtp
                                ).otherwise(
                                    pl.when(pl.col('open') >= mtp).then(pl.col('low') <= mtp).otherwise(pl.col('high') >= mtp)
                                )
                            else:
                                mtp_cross_expr = pl.when(pl.col('time') == trade_info['exitTime']).then(
                                    pl.col('close') >= mtp
                                ).otherwise(
                                    pl.when(pl.col('open') <= mtp).then(pl.col('high') >= mtp).otherwise(pl.col('low') <= mtp)
                                )
                            mtp_mask = mtp_search.select(mtp_cross_expr).to_series()
                            if mtp_mask.any():
                                mtp_idx = mtp_mask.arg_true()[0]
                                _increment_trigger_count()
                                pending_reentry_method = 'RELOW'
                                pending_rtp = rtp
                                pending_mtp = mtp
                                pending_rtp_hit_time = search_df['time'][rtp_idx]
                                trade_info['next_rtp'] = rtp
                                trade_info['next_mtp'] = mtp
                                trade_info['rtp_hit_time_triggered'] = search_df['time'][rtp_idx]
                                trade_info['rtpSeries'] = dict(zip(search_df['time'][:rtp_idx+1].to_list(), rtp_series[:rtp_idx+1].to_list()))
                                trade_info['reentry_method_triggered'] = 'RELOW'
                                if re_cfg.get('reentry_entry_on_candle_open'):
                                    if mtp_idx + 1 < mtp_search.height:
                                        df = mtp_search[mtp_idx + 1:]
                                        pending_override_entry_price = df['open'][0]
                                        continue
                                    else:
                                        is_exhausted = False
                                        break
                                pending_override_entry_price = mtp
                                df = mtp_search[mtp_idx:]
                                continue
                        else:
                            _increment_trigger_count()
                            pending_reentry_method = 'RELOW'
                            pending_rtp = rtp
                            trade_info['next_rtp'] = rtp
                            trade_info['rtpSeries'] = dict(zip(search_df['time'][:rtp_idx+1].to_list(), rtp_series[:rtp_idx+1].to_list()))
                            trade_info['reentry_method_triggered'] = 'RELOW'
                            if re_cfg.get('reentry_entry_on_candle_open'):
                                if rtp_idx + 1 < search_df.height:
                                    df = search_df[rtp_idx + 1:]
                                    pending_override_entry_price = df['open'][0]
                                    continue
                                else:
                                    is_exhausted = False
                                    break
                            pending_override_entry_price = rtp
                            df = search_df[rtp_idx:]
                            continue
                
                is_exhausted = False
                break
                
            # If we have RTP (RECOST/RESL/RETARGET), find crossing + MTP
            if rtp is not None:
                # We skip the exact exit candle if no_reentry_on_*_candle
                if no_exit_candle:
                    remaining_df = remaining_df[1:]
                    if remaining_df.height == 0:
                        is_exhausted = False
                        break
                
                if wait_dir == 'DOWN':
                    cross_expr = pl.when(pl.col('time') == trade_info['exitTime']).then(
                        (pl.lit(trade_info['exitPrice']) >= rtp) & (pl.col('close') <= rtp)
                    ).otherwise(
                        pl.when(pl.col('open') >= rtp).then(pl.col('low') <= rtp).otherwise(pl.col('high') >= rtp)
                    )
                else:
                    cross_expr = pl.when(pl.col('time') == trade_info['exitTime']).then(
                        (pl.lit(trade_info['exitPrice']) <= rtp) & (pl.col('close') >= rtp)
                    ).otherwise(
                        pl.when(pl.col('open') <= rtp).then(pl.col('high') >= rtp).otherwise(pl.col('low') <= rtp)
                    )
                cross_mask = remaining_df.select(cross_expr).to_series()
                if cross_mask.any():
                    cross_idx = cross_mask.arg_true()[0]
                    
                    # Check if MTP is configured
                    rtp_hit_time = remaining_df['time'][cross_idx]
                    if mtp is not None and mtp != rtp:
                        mtp_search = remaining_df[cross_idx + 1:]
                        mtp_wait_dir = 'DOWN' if mtp < rtp else 'UP'
                        if mtp_wait_dir == 'DOWN':
                            mtp_cross_expr = pl.when(pl.col('time') == trade_info['exitTime']).then(
                                (pl.lit(trade_info['exitPrice']) >= mtp) & (pl.col('close') <= mtp)
                            ).otherwise(
                                pl.when(pl.col('open') >= mtp).then(pl.col('low') <= mtp).otherwise(pl.col('high') >= mtp)
                            )
                        else:
                            mtp_cross_expr = pl.when(pl.col('time') == trade_info['exitTime']).then(
                                (pl.lit(trade_info['exitPrice']) <= mtp) & (pl.col('close') >= mtp)
                            ).otherwise(
                                pl.when(pl.col('open') <= mtp).then(pl.col('high') >= mtp).otherwise(pl.col('low') <= mtp)
                            )
                        mtp_mask = mtp_search.select(mtp_cross_expr).to_series()
                        if mtp_mask.any():
                            mtp_cross_idx = mtp_mask.arg_true()[0]
                            _increment_trigger_count()
                            pending_reentry_method = 'RECOST' if re_cfg.get('recost_enabled') else ('RETARGET' if re_cfg.get('retgt_enabled') else 'RESL')
                            pending_rtp = rtp
                            pending_mtp = mtp
                            pending_rtp_hit_time = rtp_hit_time
                            trade_info['rtp_hit_time_triggered'] = rtp_hit_time
                            if re_cfg.get('reentry_entry_on_candle_open'):
                                if mtp_cross_idx + 1 < mtp_search.height:
                                    df = mtp_search[mtp_cross_idx + 1:]
                                    pending_override_entry_price = df['open'][0]
                                    continue
                                else:
                                    is_exhausted = False
                                    break
                            pending_override_entry_price = mtp
                            df = mtp_search[mtp_cross_idx:]
                            continue
                        else:
                            is_exhausted = False
                            break
                    else:
                        # No MTP, enter directly at RTP
                        _increment_trigger_count()
                        pending_reentry_method = 'RECOST' if re_cfg.get('recost_enabled') else ('RETARGET' if re_cfg.get('retgt_enabled') else 'RESL')
                        pending_rtp = rtp
                        if re_cfg.get('reentry_entry_on_candle_open'):
                            if cross_idx + 1 < remaining_df.height:
                                df = remaining_df[cross_idx + 1:]
                                pending_override_entry_price = df['open'][0]
                                continue
                            else:
                                is_exhausted = False
                                break
                        pending_override_entry_price = rtp
                        df = remaining_df[cross_idx:]
                        continue
                else:
                    is_exhausted = False
                    break
            else:
                break
                
        return all_trades, is_exhausted, master_leg_df



    def get_target_strike(self, leg, spot_price, step, index_name, year, month, expiry, date_str, entry_time):
        strike_criteria = leg.get('strike_criteria')
        effective_spot = spot_price
        
        if strike_criteria == 'SYNTHETIC_FUTURE':
            sf = self.calculate_synthetic_future_backtest(index_name, year, month, expiry, date_str, spot_price, step, entry_time)
            effective_spot = sf
            
        strike_str = leg.get('strike') or leg.get('strike_selection') or 'ATM'
        type_ = 'ATM'
        import re
        match = re.match(r'^([A-Z]+)(\d*)$', strike_str)
        if match: type_ = match.group(1)
        
        target_strike = self.calculate_atm(effective_spot, step)
        if type_ != 'ATM' and match.group(2):
            steps = int(match.group(2))
            if type_ == 'OTM':
                target_strike = target_strike + (steps * step) if leg.get('option_type') == 'CE' else target_strike - (steps * step)
            elif type_ == 'ITM':
                target_strike = target_strike - (steps * step) if leg.get('option_type') == 'CE' else target_strike + (steps * step)
                
        if strike_criteria == 'CLOSEST_PREMIUM' or type_ == 'PREMIUM':
            target_premium = float(leg.get('premium', 0))
            target_strike = self.find_closest_premium_strike(index_name, year, month, expiry, date_str, target_strike, step, leg.get('option_type'), target_premium, entry_time)
            
        return target_strike

    def build_pnl_array(self, leg, trades, df, start_time, end_time):
        """
        Creates a time-series PnL DataFrame for the leg across the entire day.
        """
        # Create a base dataframe with all times and OHLC
        time_df = df.select(['time', 'open', 'high', 'low', 'close']).filter((pl.col('time') >= start_time) & (pl.col('time') <= end_time))
        
        # We will iterate through trades and assign PnL
        locked_pnl = 0
        pnl_series = []
        open_pnl_series = []
        action_series = []
        
        simple_mntm_actions = leg.get('simple_mntm_actions') or (trades[0].get('simple_mntm_actions') if trades else {}) or {}

        trade_idx = 0
        for time_idx, t in enumerate(time_df['time']):
            action = simple_mntm_actions.get(t)
            prev_trade = trades[trade_idx - 1] if trade_idx > 0 else {}
            
            if trade_idx < len(trades) and t >= trades[trade_idx]['entryTime']:
                trade = trades[trade_idx]
                if t <= trade['exitTime']:
                    if t == trade['entryTime']:
                        side = 'Sell' if leg.get('side') == 'SELL' else 'Buy'
                        reentry_method = trade.get('reentry_method')
                        if trade_idx == 0 and not reentry_method:
                            prefix = 'Entry'
                        elif reentry_method:
                            prefix = f'Re-Entry [{reentry_method}]'
                        else:
                            prefix = 'Re-Entry'
                        
                        init_sl_val = trade.get('initialSlPrice') if trade.get('initialSlPrice') is not None else trade.get('tradeSlPrice')
                        sl_str = f" | Init SL: ₹{init_sl_val:.2f}" if init_sl_val else ""
                        init_tgt_val = trade.get('initialTargetPrice') if trade.get('initialTargetPrice') is not None else trade.get('tradeTargetPrice')
                        tgt_str = f" | Init Tgt: ₹{init_tgt_val:.2f}" if init_tgt_val else ""
                        # Show RTP/MTP that triggered this re-entry
                        rtp_mtp_str = ""
                        if trade.get('reentry_conditions_str'):
                            rtp_mtp_str = f" | {trade['reentry_conditions_str']}"
                        else:
                            if trade.get('reentry_rtp') is not None:
                                rtp_mtp_str += f" | RTP: ₹{trade['reentry_rtp']:.2f}"
                            if trade.get('reentry_mtp') is not None:
                                rtp_mtp_str += f" | MTP: ₹{trade['reentry_mtp']:.2f}"
                        entry_action = f"{prefix} ({side}): {trade['entryPrice']:.2f}{sl_str}{tgt_str}{rtp_mtp_str}"
                        action = f"{action} | {entry_action}" if action else entry_action
                    
                    if t == trade['exitTime']:
                        price = trade['exitPrice']
                    else:
                        price = time_df['close'][time_idx]
                    open_price = time_df['open'][time_idx]
                    
                    diff = (trade['entryPrice'] - price) if leg.get('side') == 'SELL' else (price - trade['entryPrice'])
                    if t == trade['entryTime']:
                        open_diff = 0.0
                    else:
                        open_diff = (trade['entryPrice'] - open_price) if leg.get('side') == 'SELL' else (open_price - trade['entryPrice'])
                    
                    pnl_series.append(locked_pnl + (diff * leg.get('lots', 1)))
                    open_pnl_series.append(locked_pnl + (open_diff * leg.get('lots', 1)))
                    
                    # Entry-candle SL/Target multipliers: announce when they revert to normal on the next candle
                    normal_sl = trade.get('normalSlPrice')
                    entry_sl = trade.get('initialSlPrice')
                    if normal_sl is not None and entry_sl is not None and normal_sl != entry_sl:
                        if t == trade['entryTime']:
                            trade['last_seen_sl'] = entry_sl
                        elif not trade.get('sl_reverted_logged'):
                            trade['sl_reverted_logged'] = True
                            trade['last_seen_sl'] = normal_sl
                            revert_action = f"SL reverted: ₹{normal_sl:.2f}"
                            action = f"{action} | {revert_action}" if action else revert_action

                    normal_tgt = trade.get('normalTargetPrice')
                    entry_tgt = trade.get('initialTargetPrice')
                    if normal_tgt is not None and entry_tgt is not None and normal_tgt != entry_tgt:
                        if t != trade['entryTime'] and not trade.get('tgt_reverted_logged'):
                            trade['tgt_reverted_logged'] = True
                            revert_tgt_action = f"Target reverted: ₹{normal_tgt:.2f}"
                            action = f"{action} | {revert_tgt_action}" if action else revert_tgt_action

                    # Track TSL updates
                    current_sl = trade.get('tslSeries', {}).get(t)
                    if current_sl is not None:
                        if 'last_seen_sl' not in trade:
                            trade['last_seen_sl'] = trade.get('initialSlPrice') if trade.get('initialSlPrice') is not None else trade.get('tradeSlPrice')
                            
                        if current_sl != trade['last_seen_sl']:
                            tsl_action = f"TSL updated to: ₹{current_sl:.2f}"
                            if action:
                                action = f"{action} | {tsl_action}"
                            else:
                                action = tsl_action
                            trade['last_seen_sl'] = current_sl
                            
                    if t == trade['exitTime']:
                        exit_diff = (trade['entryPrice'] - trade['exitPrice']) if leg.get('side') == 'SELL' else (trade['exitPrice'] - trade['entryPrice'])
                        locked_pnl += (exit_diff * leg.get('lots', 1))
                        
                        side = 'Buy' if leg.get('side') == 'SELL' else 'Sell'
                        # Show calculated RTP/MTP for next re-entry
                        calc_str = ""
                        if trade.get('next_conditions_str'):
                            calc_str = f" | {trade['next_conditions_str']}"
                        elif 'rtpSeries' in trade:
                            rtp_series_val = trade['rtpSeries'].get(t)
                            if rtp_series_val is not None:
                                calc_str += f" | Calc RTP: ₹{rtp_series_val:.2f}"
                            else:
                                leg_cfg = trade.get('reentry_cfg_used') or trade.get('leg_config', leg)
                                rmeth = trade.get('reentry_method_triggered')
                                base_rtp = None
                                if rmeth == 'REHIGH':
                                    mode = leg_cfg.get('rehigh_mode', 'REHIGH_MINUS_PTS')
                                    val = float(leg_cfg.get('rehigh_value', 0))
                                    candle_close = time_df['close'][time_idx]
                                    peak = max(trade['exitPrice'], candle_close)
                                    if mode == 'REHIGH_MINUS_PCT': base_rtp = peak * (1 - val / 100)
                                    elif mode == 'REHIGH_MINUS_PTS': base_rtp = peak - val
                                    else: base_rtp = peak
                                elif rmeth == 'RELOW':
                                    mode = leg_cfg.get('relow_mode', 'RELOW_PLUS_PTS')
                                    val = float(leg_cfg.get('relow_value', 0))
                                    candle_close = time_df['close'][time_idx]
                                    trough = min(trade['exitPrice'], candle_close)
                                    if mode == 'RELOW_PLUS_PCT': base_rtp = trough * (1 + val / 100)
                                    elif mode == 'RELOW_PLUS_PTS': base_rtp = trough + val
                                    else: base_rtp = trough
                                
                                if base_rtp is not None:
                                    calc_str += f" | Calc RTP: ₹{self.round_to_tick(base_rtp):.2f}"
                                    trade['last_seen_rtp'] = self.round_to_tick(base_rtp)
                        elif trade.get('next_rtp') is not None:
                            calc_str += f" | Calc RTP: ₹{trade['next_rtp']:.2f}"
                            trade['last_seen_rtp'] = trade['next_rtp']
                        
                        if not trade.get('next_conditions_str') and trade.get('next_mtp') is not None:
                            calc_str += f" | Calc MTP: ₹{trade['next_mtp']:.2f}"
                        exit_action = f"Exit ({side}) [{trade['exitReason']}]: {trade['exitPrice']:.2f}{calc_str}"
                        if action:
                            action = f"{action} | {exit_action}"
                        else:
                            action = exit_action
                        trade_idx += 1
                        
                        # If the next trade entered on this exact same candle, record its entry action as well
                        if trade_idx < len(trades) and trades[trade_idx]['entryTime'] == t:
                            next_trade = trades[trade_idx]
                            next_side = 'Sell' if leg.get('side') == 'SELL' else 'Buy'
                            reentry_method = next_trade.get('reentry_method')
                            prefix = f'Re-Entry [{reentry_method}]' if reentry_method else 'Re-Entry'
                            init_sl_val = next_trade.get('initialSlPrice') if next_trade.get('initialSlPrice') is not None else next_trade.get('tradeSlPrice')
                            sl_str = f" | Init SL: ₹{init_sl_val:.2f}" if init_sl_val else ""
                            init_tgt_val = next_trade.get('initialTargetPrice') if next_trade.get('initialTargetPrice') is not None else next_trade.get('tradeTargetPrice')
                            tgt_str = f" | Init Tgt: ₹{init_tgt_val:.2f}" if init_tgt_val else ""
                            rtp_mtp_str = ""
                            if next_trade.get('reentry_conditions_str'):
                                rtp_mtp_str = f" | {next_trade['reentry_conditions_str']}"
                            else:
                                if next_trade.get('reentry_rtp') is not None:
                                    rtp_mtp_str += f" | RTP: ₹{next_trade['reentry_rtp']:.2f}"
                                if next_trade.get('reentry_mtp') is not None:
                                    rtp_mtp_str += f" | MTP: ₹{next_trade['reentry_mtp']:.2f}"
                            entry_action = f"{prefix} ({next_side}): {next_trade['entryPrice']:.2f}{sl_str}{tgt_str}{rtp_mtp_str}"
                            action = f"{action} | {entry_action}"
                else:
                    pnl_series.append(locked_pnl)
                    open_pnl_series.append(locked_pnl)
            else:
                pnl_series.append(locked_pnl)
                open_pnl_series.append(locked_pnl)
                if prev_trade:
                    # Show conditions timeline if present
                    if prev_trade.get('conditions_timeline', {}).get(t):
                        cond_action = prev_trade['conditions_timeline'][t]
                        action = f"{action} | {cond_action}" if action else cond_action
                    elif prev_trade.get('rtp_hit_time_triggered') == t and prev_trade.get('next_mtp') is not None:
                        action = f"[RTP Hit] ₹{prev_trade['next_rtp']:.2f} | Waiting MTP: ₹{prev_trade['next_mtp']:.2f}"
                    # Show dynamic RTP updates
                    current_rtp = prev_trade.get('rtpSeries', {}).get(t)
                    if current_rtp is not None:
                        if 'last_seen_rtp' not in prev_trade:
                            prev_trade['last_seen_rtp'] = current_rtp
                        elif current_rtp != prev_trade['last_seen_rtp']:
                            rtp_action = f"RTP updated: ₹{current_rtp:.2f}"
                            action = f"{action} | {rtp_action}" if action else rtp_action
                            prev_trade['last_seen_rtp'] = current_rtp
            action_series.append(action)
                
        return time_df.with_columns([
            pl.Series("pnl", pnl_series, dtype=pl.Float64),
            pl.Series("open_pnl", open_pnl_series, dtype=pl.Float64),
            pl.Series("action", action_series)
        ])

    def run(self):
        date_range = self.generate_date_range()
        
        lotsize = 65 if self.index_name == 'NIFTY' else (20 if self.index_name == 'SENSEX' else 1)
        
        for date_str in date_range:
            if self.is_cancelled and self.is_cancelled():
                print(f"[Python Engine] Cancelled: Stopping execution at {date_str}.")
                break

            year, month = date_str.split('-')[:2]
            expiry = self.find_closest_expiry(self.index_name, date_str)
            if not expiry: continue
            
            step = self.get_strike_step(self.index_name)
            index_df = self.fetch_stitched_data('index', self.index_name, year, month, date_str)
            if index_df is None or index_df.height == 0: continue
            
            # Format index_df time
            index_df = index_df.with_columns(
                pl.col('datetime').cast(pl.Utf8).str.split(' ').list.last().str.slice(0, 8).alias('time')
            ).sort('time')
            
            entry_row = index_df.filter(pl.col('time') >= self.entry_time)
            if entry_row.height == 0: continue
            
            spot_price = entry_row['open'][0]
            entry_time = entry_row['time'][0]
            
            daily_trades = []
            leg_pnl_dfs = []
            
            all_legs_exhausted = True
            max_exit_time = "00:00:00"
            
            legs = self.config.get('legs', [])
            
            for leg in legs:
                qty = leg.get('lots', 1) * lotsize
                
                target_strike = self.get_target_strike(leg, spot_price, step, self.index_name, year, month, expiry, date_str, entry_time)
                
                res = self.get_valid_option_data_with_fallback(self.index_name, year, month, date_str, expiry, target_strike, leg.get('option_type'), step, entry_time, 5, 'ALTERNATE')
                final_strike = res['strike']
                leg_df = res['data']
                
                if leg_df is None or leg_df.height == 0: 
                    continue
                
                # Extract time from datetime
                leg_df = leg_df.with_columns(
                    pl.col('datetime').cast(pl.Utf8).str.split(' ').list.last().str.slice(0, 8).alias('time')
                ).sort('time')
                
                # Filter to start at entry_time
                leg_df = leg_df.filter(pl.col('time') >= entry_time)
                
                # Calculate trades for this leg!
                trades, is_exhausted, stitched_leg_df = self.calculate_leg_trades(leg, leg_df, leg, self.index_name, expiry, year, month, date_str, step, index_df, final_strike)
                
                if not is_exhausted:
                    all_legs_exhausted = False
                    
                if trades:
                    last_trade_time = trades[-1]['exitTime']
                    if last_trade_time > max_exit_time:
                        max_exit_time = last_trade_time
                
                for idx, tr in enumerate(trades):
                    actual_qty = int(tr.get('lots', leg.get('lots', 1))) * lotsize
                    tr['qty'] = actual_qty
                    tr['tradeValue'] = tr['entryPrice'] * actual_qty
                    
                    tr_side = tr.get('side', leg.get('side', 'SELL'))
                    exit_diff = (tr['entryPrice'] - tr['exitPrice']) if tr_side == 'SELL' else (tr['exitPrice'] - tr['entryPrice'])
                    tr['tradePnL'] = exit_diff * actual_qty
                    tr['leg_id'] = leg.get('id')
                    tr['is_initial'] = (idx == 0)
                    
                    opt_type = tr.get('option_type', leg.get('option_type', 'CE'))
                    tr['symbol'] = f"{tr.get('strike', final_strike)}_{opt_type}"
                    tr['side'] = tr_side
                    daily_trades.append(tr)
                    
                if not trades:
                    # No trades at all, just build a flat array with the initial strike
                    pnl_df = self.build_pnl_array(leg, [], stitched_leg_df, entry_time, self.exit_time)
                    pnl_df = pnl_df.with_columns(
                        (pl.col("pnl") * lotsize).alias("pnl"),
                        (pl.col("open_pnl") * lotsize).alias("open_pnl")
                    )
                    leg_key = f"{final_strike}_{leg.get('option_type')}"
                    leg_pnl_dfs.append((leg_key, pnl_df))
                else:
                    # Group trades by their exact strike/symbol so each gets its own chart column
                    groups = {}
                    for tr in trades:
                        groups.setdefault(tr['symbol'], []).append(tr)
                        
                    for symbol, sym_trades in groups.items():
                        actual_leg = sym_trades[0].get('leg_config', leg)
                        pnl_df = self.build_pnl_array(actual_leg, sym_trades, stitched_leg_df, entry_time, self.exit_time)
                        
                        actual_lotsize = int(actual_leg.get('lots', 1)) * (lotsize / int(leg.get('lots', 1))) if lotsize > 0 else lotsize
                        
                        pnl_df = pnl_df.with_columns(
                            (pl.col("pnl") * actual_lotsize).alias("pnl"),
                            (pl.col("open_pnl") * actual_lotsize).alias("open_pnl")
                        )
                        leg_pnl_dfs.append((symbol, pnl_df))
            if not leg_pnl_dfs: continue
            
            # --- Overall SL / Target Aggregation ---
            overall_df = leg_pnl_dfs[0][1]
            for i in range(1, len(leg_pnl_dfs)):
                overall_df = overall_df.join(leg_pnl_dfs[i][1], on="time", how="full", coalesce=True)
                overall_df = overall_df.with_columns(
                    (pl.col("pnl").fill_null(0) + pl.col("pnl_right").fill_null(0)).alias("pnl"),
                    (pl.col("open_pnl").fill_null(0) + pl.col("open_pnl_right").fill_null(0)).alias("open_pnl")
                )
                # Drop all suffixed columns from the join so the next join doesn't clash
                drop_cols = [c for c in overall_df.columns if c.endswith('_right')]
                if drop_cols:
                    overall_df = overall_df.drop(drop_cols)
                
            # Calculate initial traded value (sum of first trade of each starting leg)
            initial_trade_value = sum(tr['tradeValue'] for tr in daily_trades if tr.get('is_initial'))
                        
            multiplier = float(self.config.get('quantity_multiplier', 1))
            
            # Parse overall SL config
            overall_sl_enabled = self.config.get('overall_sl_enabled', False)
            overall_sl_value = float(self.config.get('overall_sl_value') or 0)
            overall_sl_type = self.config.get('overall_sl_type', 'PERCENTAGE')
            overall_sl_on_initial = self.config.get('overall_sl_on_initial', False)
            legacy_sl = float(self.config.get('overall_sl') or 0)
            if legacy_sl > 0 and not overall_sl_enabled:
                overall_sl_enabled = True
                overall_sl_value = legacy_sl
                overall_sl_type = 'AMOUNT'
                
            sl_amt_series = None
            if overall_sl_enabled and overall_sl_value > 0 and len(overall_df) > 0:
                if overall_sl_type == 'PERCENTAGE':
                    if overall_sl_on_initial:
                        sl_fixed = (overall_sl_value / 100.0) * initial_trade_value
                        sl_amt_series = pl.Series([sl_fixed] * len(overall_df), dtype=pl.Float64)
                    else:
                        overall_df_times = overall_df['time'].to_list()
                        sl_amt_series = pl.Series([
                            (overall_sl_value / 100.0) * sum(tr['tradeValue'] for tr in daily_trades if tr['entryTime'] <= t)
                            for t in overall_df_times
                        ], dtype=pl.Float64)
                else:
                    sl_amt_series = pl.Series([overall_sl_value * multiplier] * len(overall_df), dtype=pl.Float64)
                
            # Parse overall Target config
            overall_tgt_enabled = self.config.get('overall_target_enabled', False)
            overall_tgt_value = float(self.config.get('overall_target_value') or 0)
            overall_tgt_type = self.config.get('overall_target_type', 'PERCENTAGE')
            overall_target_on_initial = self.config.get('overall_target_on_initial', False)
            legacy_tgt = float(self.config.get('overall_target') or 0)
            if legacy_tgt > 0 and not overall_tgt_enabled:
                overall_tgt_enabled = True
                overall_tgt_value = legacy_tgt
                overall_tgt_type = 'AMOUNT'
                
            tgt_amt_series = None
            if overall_tgt_enabled and overall_tgt_value > 0 and len(overall_df) > 0:
                if overall_tgt_type == 'PERCENTAGE':
                    if overall_target_on_initial:
                        tgt_fixed = (overall_tgt_value / 100.0) * initial_trade_value
                        tgt_amt_series = pl.Series([tgt_fixed] * len(overall_df), dtype=pl.Float64)
                    else:
                        overall_df_times = overall_df['time'].to_list()
                        tgt_amt_series = pl.Series([
                            (overall_tgt_value / 100.0) * sum(tr['tradeValue'] for tr in daily_trades if tr['entryTime'] <= t)
                            for t in overall_df_times
                        ], dtype=pl.Float64)
                else:
                    tgt_amt_series = pl.Series([overall_tgt_value * multiplier] * len(overall_df), dtype=pl.Float64)
            
            overall_exit_time = self.exit_time
            overall_exit_reason = None
            overall_hit_on = None
            
            has_sl = sl_amt_series is not None and (sl_amt_series > 0).any()
            has_tgt = tgt_amt_series is not None and (tgt_amt_series > 0).any()

            if (has_sl or has_tgt) and len(overall_df) > 0:
                hit_mask_open = pl.Series([False] * len(overall_df), dtype=pl.Boolean)
                hit_mask_close = pl.Series([False] * len(overall_df), dtype=pl.Boolean)
                
                overall_sl_on_close = self.config.get('overall_sl_on_close', False)
                overall_tgt_on_close = self.config.get('overall_target_on_close', False)
                
                # Reconstruct PnL series from raw Python values to guarantee Float64 dtype.
                # After full joins, columns can have Null dtype (not just null values),
                # and .cast()/.fill_null() don't reliably fix Null dtype in all Polars versions.
                safe_open_pnl = pl.Series([float(v) if v is not None else 0.0 for v in overall_df['open_pnl'].to_list()])
                safe_close_pnl = pl.Series([float(v) if v is not None else 0.0 for v in overall_df['pnl'].to_list()])
                
                # At entry candles, trades are just entering; overall SL/Target must not hit on the candle open price.
                entry_times = set(tr['entryTime'] for tr in daily_trades)
                is_entry_candle = pl.Series([t in entry_times for t in overall_df['time']])
                
                if has_sl:
                    sl_cond_open = (safe_open_pnl <= -sl_amt_series) & (sl_amt_series > 0)
                    sl_cond_close = (safe_close_pnl <= -sl_amt_series) & (sl_amt_series > 0)
                    if not overall_sl_on_close:
                        hit_mask_open = hit_mask_open | (sl_cond_open & (~is_entry_candle))
                    hit_mask_close = hit_mask_close | sl_cond_close
                if has_tgt:
                    tgt_cond_open = (safe_open_pnl >= tgt_amt_series) & (tgt_amt_series > 0)
                    tgt_cond_close = (safe_close_pnl >= tgt_amt_series) & (tgt_amt_series > 0)
                    if not overall_tgt_on_close:
                        hit_mask_open = hit_mask_open | (tgt_cond_open & (~is_entry_candle))
                    hit_mask_close = hit_mask_close | tgt_cond_close
                    
                hit_idx_open = hit_mask_open.arg_true()[0] if hit_mask_open.any() else None
                hit_idx_close = hit_mask_close.arg_true()[0] if hit_mask_close.any() else None
                
                hit_idx = None
                if hit_idx_open is not None and hit_idx_close is not None:
                    if hit_idx_open <= hit_idx_close:
                        hit_idx = hit_idx_open
                        overall_hit_on = 'open'
                    else:
                        hit_idx = hit_idx_close
                        overall_hit_on = 'close'
                elif hit_idx_open is not None:
                    hit_idx = hit_idx_open
                    overall_hit_on = 'open'
                elif hit_idx_close is not None:
                    hit_idx = hit_idx_close
                    overall_hit_on = 'close'
                    
                if hit_idx is not None:
                    overall_exit_time = overall_df['time'][hit_idx]
                    overall_pnl_val = overall_df['open_pnl'][hit_idx] if overall_hit_on == 'open' else overall_df['pnl'][hit_idx]
                    curr_sl_amt = sl_amt_series[hit_idx] if has_sl else 0
                    overall_exit_reason = 'OVER_SL' if (curr_sl_amt > 0 and overall_pnl_val <= -curr_sl_amt) else 'OVER_TGT'
                    
            if all_legs_exhausted and max_exit_time != "00:00:00":
                if overall_exit_time > max_exit_time:
                    overall_exit_time = max_exit_time
                    # DO NOT set overall_exit_reason, we want the legs to retain their natural exit reasons!
                    
            # Truncate trades after overall_exit_time
            truncated_trades = []
            for tr in daily_trades:
                if tr['entryTime'] > overall_exit_time:
                    continue # Trade never happened
                    
                is_force_exit = False
                if overall_hit_on == 'open':
                    # At open, any trade that entered before this candle and was open at open gets stopped out
                    if tr['entryTime'] < overall_exit_time and tr['exitTime'] >= overall_exit_time:
                        is_force_exit = True
                else:
                    # At close, only trades that extended past this candle were still open
                    if tr['exitTime'] > overall_exit_time:
                        is_force_exit = True
                        
                if is_force_exit:
                    tr['exitTime'] = overall_exit_time
                    if overall_exit_reason:
                        tr['exitReason'] = overall_exit_reason
                    elif tr['exitTime'] >= self.exit_time:
                        tr['exitReason'] = 'EXIT_TIME'
                    
                    for l_key, l_df in leg_pnl_dfs:
                        if l_key == tr['symbol']:
                            row = l_df.filter(pl.col('time') == overall_exit_time)
                            if row.height > 0:
                                if tr['exitReason'] == 'EXIT_TIME':
                                    tr['exitPrice'] = row['open'][0]
                                elif tr['exitReason'] in ('OVER_SL', 'OVER_TGT') and overall_hit_on == 'open':
                                    tr['exitPrice'] = row['open'][0]
                                else:
                                    tr['exitPrice'] = row['close'][0]
                            break
                                
                    # Recalculate PnL with new exit price
                    exit_diff = (tr['entryPrice'] - tr['exitPrice']) if tr['side'] == 'SELL' else (tr['exitPrice'] - tr['entryPrice'])
                    tr['tradePnL'] = exit_diff * tr['qty']
                    
                truncated_trades.append(tr)
                
            day_chart = {}
            for leg_key, df in leg_pnl_dfs:
                # Filter to overall_exit_time
                df_filtered = df.filter(pl.col('time') <= overall_exit_time)
                
                # Check if this specific strike was traded, and filter to its active periods to cut off the table when inactive
                # Only cut off for strike-changing re-entries (ASAP/LAZY). For same-strike re-entries (RECOST/RESL/REHIGH/RELOW), show full candles.
                has_trades = False
                has_strike_change = False
                mask = pl.lit(False)
                for tr in truncated_trades:
                    if tr['symbol'] == leg_key:
                        has_trades = True
                        if tr.get('reentry_method') in ('ASAP', 'LAZY'):
                            has_strike_change = True
                        mask = mask | ((pl.col('time') >= tr['entryTime']) & (pl.col('time') <= tr['exitTime']))
                
                if has_trades and has_strike_change:
                    df_filtered = df_filtered.filter(mask)
                    
                dicts = df_filtered.to_dicts()
                if dicts:
                    last_row = dicts[-1]
                    existing_action = last_row.get('action') or ''
                    
                    # Find exit side and price for this leg
                    leg_final_pnl = 0
                    for tr in truncated_trades:
                        if tr['symbol'] == leg_key:
                            leg_final_pnl += tr.get('tradePnL', 0)
                            if tr['exitTime'] == overall_exit_time:
                                if "Exit" not in existing_action:
                                    side = 'Buy' if tr['side'] == 'SELL' else 'Sell'
                                    price = tr['exitPrice']
                                    reason = tr['exitReason']
                                    sep = " | " if existing_action else ""
                                    last_row['action'] = f"{existing_action}{sep}Exit ({side}) [{reason}]: {price:.2f}".strip()
                    
                    if last_row.get('time') == overall_exit_time:
                        last_row['pnl'] = leg_final_pnl
                        last_row['open_pnl'] = leg_final_pnl
                        if overall_exit_reason and overall_exit_reason not in (last_row.get('action') or ''):
                            act = last_row.get('action') or ''
                            sep = " | " if act else ""
                            last_row['action'] = f"{act}{sep}[{overall_exit_reason}]".strip()
                            
                day_chart[leg_key] = dicts
                
            # Filter overall_df to overall_exit_time
            overall_df_filtered = overall_df.filter(pl.col('time') <= overall_exit_time)
            overall_dicts = overall_df_filtered.to_dicts()
            
            if overall_dicts:
                last_overall = overall_dicts[-1]
                if last_overall.get('time') == overall_exit_time:
                    total_final_pnl = 0
                    for leg_key, d in day_chart.items():
                        if d and d[-1].get('time') == overall_exit_time:
                            total_final_pnl += d[-1].get('pnl', 0)
                    last_overall['pnl'] = total_final_pnl
                    last_overall['open_pnl'] = total_final_pnl
                    
            day_chart["OVERALL_PNL"] = overall_dicts
            self.results['chartData'][date_str] = day_chart
            
            # Keep only the most recent 7 days of chart data to prevent massive payloads and OOM
            if len(self.results['chartData']) > 7:
                oldest_date = next(iter(self.results['chartData']))
                del self.results['chartData'][oldest_date]
            
            dte = 0
            curr = datetime.strptime(date_str, "%Y-%m-%d") + timedelta(days=1)
            exp_date = datetime.strptime(expiry, "%Y-%m-%d")
            while curr <= exp_date:
                t_str = curr.strftime("%Y-%m-%d")
                y, m = t_str.split('-')[:2]
                idx_file = os.path.join(MARKET_DATA_DIR, 'index', self.index_name, y, m, f"{t_str}.parquet")
                if os.path.exists(idx_file):
                    dte += 1
                elif curr.weekday() < 5:
                    # Fallback for future dates beyond available market data files
                    dte += 1
                curr += timedelta(days=1)
                
            final_daily_trades = []
            for tr in truncated_trades:
                final_daily_trades.append({
                    'date': date_str,
                    'leg_id': tr['leg_id'],
                    'symbol': tr['symbol'],
                    'side': tr['side'],
                    'entry_time': tr['entryTime'],
                    'entry_price': tr['entryPrice'],
                    'exit_time': tr['exitTime'],
                    'exit_price': tr['exitPrice'],
                    'exit_reason': tr['exitReason'],
                    'qty': tr['qty'],
                    'pnl': tr['tradePnL'],
                    'trade_value': tr['tradeValue'],
                    'is_initial': tr.get('is_initial', False),
                    'pnl_percent': (tr['tradePnL'] / tr['tradeValue'] * 100) if tr['tradeValue'] > 0 else 0
                })
            
            self.results['trades'].extend(final_daily_trades)
            daily_pnl = sum(t['tradePnL'] for t in truncated_trades)
            daily_trade_value = sum(t.get('tradeValue', 0) for t in truncated_trades)
            daily_initial_trade_value = sum(t.get('tradeValue', 0) for t in truncated_trades if t.get('is_initial'))
            
            self.results['dailySummary'][date_str] = {
                'pnl': daily_pnl,
                'trade_value': daily_trade_value,
                'initial_trade_value': daily_initial_trade_value,
                'pnl_percent': (daily_pnl / daily_trade_value * 100) if daily_trade_value > 0 else 0,
                'dte': dte,
                'expiry': expiry
            }

        # Calculate total PnL and Max Drawdown
        total_pnl = 0
        peak_pnl = 0
        max_dd = 0
        
        # Sort trades by exit time
        all_trades = self.results['trades']
        all_trades.sort(key=lambda x: x['exit_time'] if isinstance(x['exit_time'], str) else str(x['exit_time']))
        
        for tr in all_trades:
            total_pnl += tr['pnl']
            if total_pnl > peak_pnl:
                peak_pnl = total_pnl
            dd = peak_pnl - total_pnl
            if dd > max_dd:
                max_dd = dd
                
        self.results['totalPnL'] = total_pnl
        self.results['maxDrawdown'] = max_dd

if __name__ == "__main__":
    import sys, json
    try:
        input_data = sys.stdin.read()
        data = json.loads(input_data)
        engine = BacktestEngine(data['strategy'], data['fromDate'], data['toDate'])
        engine.run()
        print(json.dumps(engine.results))
    except Exception as e:
        import traceback
        sys.stderr.write(traceback.format_exc())
        sys.exit(1)
