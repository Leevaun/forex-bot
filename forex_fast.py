import oandapyV20
import oandapyV20.endpoints.instruments as instruments
import oandapyV20.endpoints.accounts as accounts
import oandapyV20.endpoints.orders as orders
import oandapyV20.endpoints.trades as trades
import oandapyV20.endpoints.pricing as pricing
import oandapyV20.endpoints.transactions as transactions
import pandas as pd
import talib
import numpy as np
import logging
import time
from datetime import datetime, timedelta
import pytz
import sys
import os
import json
import signal

SCRIPT_NAME = "ForexFast"
SCRIPT_VERSION = "4.3.5"  # Multi-pair scalping with adaptive stops

OANDA_API_KEY = "218a9f198dc0f1e198e24e3013a66de6-43a26228220cd3b95be23dd8c61ade04"
OANDA_ACCOUNT_ID = "001-004-13534662-001"

# Initial CONFIG (overridden dynamically)
CONFIG = {
    "pairs": ["EUR_USD", "GBP_USD", "AUD_USD"],
    "ema_fast": 5,
    "ema_slow": 13,
    "rsi_period": 5,
    "atr_period": 14,
    "adx_period": 14,
    "min_profit_pips": 4,
    "initial_sl_pips": 4,
    "trailing_sl_pips": 3,
    "risk_per_trade": 0.001,  # Adjusted to 0.1% risk
    "base_units": 80,
    "min_units": 50,
    "max_consecutive_losses": 3,
    "cooldown_after_losses": 300,
    "max_trades_per_day": 70,
    "max_trades_per_hour": 15,
    "daily_loss_percentage": 0.01,
    "spread_threshold": 1.5,
    "trading_start_hour": 7.0,  # London/NY overlap
    "trading_end_hour": 16.0,   # End at 16:00 BST
    "news_atr_threshold": 2.0,  # Initial, updated dynamically
    "trade_cooldown_seconds": 5,
    "max_open_trades": 2       # Allow 2 trades
}

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s,%(msecs)03d - %(levelname)s - %(message)s [%(filename)s:%(lineno)d]',
    datefmt='%Y-%m-%d %H:%M:%S',
    handlers=[logging.FileHandler('trade_log.txt'), logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger()

uk_tz = pytz.timezone('Europe/London')
JOURNAL_FILE = 'trade_journal.csv'

trade_count = 0
hourly_trade_count = 0
last_hour = None
consecutive_losses = 0
last_loss_time = None
starting_balance = None
last_trade_time = None
last_config_update = None
api = oandapyV20.API(access_token=OANDA_API_KEY, environment="live")

def get_bst_time():
    return datetime.now(uk_tz)

def reset_daily():
    global trade_count, starting_balance, hourly_trade_count, last_hour
    try:
        r = accounts.AccountDetails(OANDA_ACCOUNT_ID)
        api.request(r)
        balance = float(r.response['account']['balance'])
        starting_balance = balance
        trade_count = 0
        hourly_trade_count = 0
        last_hour = None
        logging.info(f"Daily reset. Starting balance: £{balance:.2f}")
        return True
    except Exception as e:
        logging.error(f"Daily reset failed: {e}. Using last known balance.")
        return False

def is_trading_allowed():
    current_time = get_bst_time()
    current_hour = current_time.hour + current_time.minute / 60.0
    return CONFIG['trading_start_hour'] <= current_hour <= CONFIG['trading_end_hour']

def check_hourly_trade_limit():
    global hourly_trade_count, last_hour
    try:
        current_time = get_bst_time()
        current_hour = current_time.replace(minute=0, second=0, microsecond=0)
        if last_hour is None or current_hour > last_hour:
            hourly_trade_count = 0
            last_hour = current_hour
            logging.info(f"Hourly trade count reset at {current_hour}")
        return hourly_trade_count < CONFIG['max_trades_per_hour']
    except Exception as e:
        logging.error(f"Hourly trade limit check failed: {e}. Assuming limit reached.")
        return False

def calculate_units(balance, pair, margin_available, margin_rate, current_price):
    try:
        risk_amount = balance * CONFIG['risk_per_trade']
        pip_value = 0.0001 * CONFIG['base_units'] * current_price
        gbp_usd_rate = get_gbp_usd_rate() or 1.25
        pip_value_gbp = pip_value / gbp_usd_rate
        sl_pips = CONFIG['initial_sl_pips']
        units = int((risk_amount / (sl_pips * pip_value_gbp)) * CONFIG['base_units'])
        units = max(CONFIG['min_units'], min(units, int(margin_available / (current_price * margin_rate))))
        logging.info(f"Calculated units: {units} for {pair}, Risk: £{risk_amount:.2f}, Pip value: £{pip_value_gbp:.4f}, SL: {sl_pips} pips")
        return units, pip_value_gbp
    except Exception as e:
        logging.error(f"Unit calculation failed for {pair}: {e}. Using minimum units.")
        return CONFIG['min_units'], 0

def place_trade(pair, direction, units, sl_pips, tp_pips, current_bid, current_ask, reason):
    try:
        entry_price = current_ask if direction == 'buy' else current_bid
        sl_price = entry_price - sl_pips / 10000 if direction == 'buy' else entry_price + sl_pips / 10000
        tp_price = entry_price + tp_pips / 10000 if direction == 'buy' else entry_price - tp_pips / 10000
        sl_price = round(sl_price, 5)
        tp_price = round(tp_price, 5)
        order_data = {
            "order": {
                "units": str(units) if direction == 'buy' else str(-units),
                "instrument": pair,
                "timeInForce": "FOK",
                "type": "MARKET",
                "positionFill": "DEFAULT",
                "stopLossOnFill": {"price": str(sl_price), "timeInForce": "GTC"},
                "takeProfitOnFill": {"price": str(tp_price), "timeInForce": "GTC"}
            }
        }
        r = orders.OrderCreate(OANDA_ACCOUNT_ID, data=order_data)
        response = api.request(r)
        trade_id = response.get('lastTransactionID')
        global trade_count, last_trade_time, hourly_trade_count
        trade_count += 1
        hourly_trade_count += 1
        last_trade_time = get_bst_time()
        logging.info(f"Placed {direction} trade on {pair}: {units} units, Entry: {entry_price:.5f}, SL: {sl_price:.5f}, TP: {tp_price:.5f}, Reason: {reason}")
        log_trade_to_journal(trade_id, pair, direction, entry_price, sl_price, tp_price, units)
        return trade_id
    except Exception as e:
        logging.error(f"Trade placement failed for {pair}: {e}. Skipping trade.")
        return None

def verify_api_connection(retries=3, base_delay=5):
    for attempt in range(retries):
        try:
            r = accounts.AccountDetails(OANDA_ACCOUNT_ID)
            api.request(r)
            account = r.response['account']
            balance = float(account['balance'])
            margin_available = float(account.get('marginAvailable', balance * 0.5))
            margin_rate = float(account.get('marginRate', 0.0333))
            logging.info(f"API verified. Balance: £{balance:.2f}, Margin: £{margin_available:.2f}")
            return balance, margin_available, margin_rate
        except Exception as e:
            logging.warning(f"API connection failed, attempt {attempt+1}: {e}")
            if attempt == retries - 1:
                logging.error("Max API retries reached. Exiting.")
                return None, None, None
            time.sleep(base_delay * (2 ** attempt))
    return None, None, None

def reconnect_bot():
    global api
    max_retries = 5
    base_delay = 10
    for attempt in range(max_retries):
        try:
            logging.info(f"Reconnection attempt {attempt+1}/{max_retries}")
            balance, margin_available, margin_rate = verify_api_connection()
            if balance is not None:
                logging.info("Reconnection successful")
                return balance, margin_available, margin_rate
            api = oandapyV20.API(access_token=OANDA_API_KEY, environment="live")
            delay = base_delay * (2 ** attempt)
            logging.info(f"Reconnection failed. Retrying in {delay} seconds")
            time.sleep(delay)
        except Exception as e:
            logging.error(f"Reconnection attempt failed: {e}")
    logging.error(f"Reconnection failed after {max_retries} attempts. Exiting.")
    sys.exit(1)

def get_current_price(pair, retries=3, base_delay=5):
    for attempt in range(retries):
        try:
            r = pricing.PricingInfo(accountID=OANDA_ACCOUNT_ID, params={"instruments": pair})
            api.request(r)
            price_data = r.response['prices'][0]
            bid = float(price_data['bids'][0]['price'])
            ask = float(price_data['asks'][0]['price'])
            return (bid + ask) / 2, bid, ask
        except Exception as e:
            logging.warning(f"Price fetch failed for {pair}, attempt {attempt+1}: {e}")
            if attempt == retries - 1:
                logging.error(f"Price fetch failed for {pair} after retries. Skipping.")
                return None, None, None
            time.sleep(base_delay * (2 ** attempt))

def get_gbp_usd_rate(retries=3, base_delay=5):
    for attempt in range(retries):
        try:
            r = pricing.PricingInfo(accountID=OANDA_ACCOUNT_ID, params={"instruments": "GBP_USD"})
            api.request(r)
            price_data = r.response['prices'][0]
            bid = float(price_data['bids'][0]['price'])
            ask = float(price_data['asks'][0]['price'])
            return (bid + ask) / 2
        except Exception as e:
            logging.warning(f"GBP/USD rate fetch failed, attempt {attempt+1}: {e}")
            if attempt == retries - 1:
                logging.error("GBP/USD rate fetch failed. Using default rate.")
                return 1.25
            time.sleep(base_delay * (2 ** attempt))

def get_indicators(pair, retries=3, base_delay=5, granularity="M1"):
    for attempt in range(retries):
        try:
            params_m1 = {"count": 50, "granularity": granularity}
            r = instruments.InstrumentsCandles(instrument=pair, params=params_m1)
            api.request(r)
            candles_m1 = r.response['candles']
            df_m1 = pd.DataFrame([{
                'close': float(c['mid']['c']),
                'high': float(c['mid']['h']),
                'low': float(c['mid']['l']),
                'volume': float(c['volume'])
            } for c in candles_m1])
            current_price = df_m1['close'].iloc[-1]
            ema_fast = talib.EMA(df_m1['close'], timeperiod=CONFIG['ema_fast']).iloc[-1]
            ema_slow = talib.EMA(df_m1['close'], timeperiod=CONFIG['ema_slow']).iloc[-1]
            rsi = talib.RSI(df_m1['close'], timeperiod=CONFIG['rsi_period']).iloc[-1]
            atr = talib.ATR(df_m1['high'], df_m1['low'], df_m1['close'], timeperiod=CONFIG['atr_period']).iloc[-1] * 10000
            adx = talib.ADX(df_m1['high'], df_m1['low'], df_m1['close'], timeperiod=CONFIG['adx_period']).iloc[-1]
            if pd.isna([ema_fast, ema_slow, rsi, atr, adx]).any():
                logging.warning(f"Indicator NaN for {pair}, attempt {attempt+1}")
                if attempt == retries - 1:
                    return None, None, None, None, None, None
                time.sleep(base_delay * (2 ** attempt))
                continue
            logging.info(f"Indicators for {pair} - Price: {current_price:.5f}, EMA5: {ema_fast:.5f}, EMA13: {ema_slow:.5f}, RSI: {rsi:.2f}, ATR: {atr:.2f} pips, ADX: {adx:.2f}")
            return current_price, ema_fast, ema_slow, rsi, atr, adx
        except Exception as e:
            logging.warning(f"Indicator fetch failed for {pair}, attempt {attempt+1}: {e}")
            if attempt == retries - 1:
                logging.error(f"Indicator fetch failed for {pair} after retries. Skipping.")
                return None, None, None, None, None, None
            time.sleep(base_delay * (2 ** attempt))

def initialize_journal():
    try:
        if not os.path.exists(JOURNAL_FILE):
            with open(JOURNAL_FILE, 'w') as f:
                f.write("open_time,close_time,date,trade_id,pair,action,entry_price,sl_price,tp_price,units,closing_price,pl,status\n")
            logging.info(f"Created journal: {JOURNAL_FILE}")
        return JOURNAL_FILE
    except Exception as e:
        logging.error(f"Journal initialization failed: {e}. Using default file.")
        return JOURNAL_FILE

def log_trade_to_journal(trade_id, pair, direction, entry_price, sl_price, tp_price, units, status="opened", closing_price=None, pl=0.0):
    try:
        journal_file = initialize_journal()
        timestamp = get_bst_time()
        date = timestamp.strftime('%Y-%m-%d')
        open_time = timestamp.strftime('%Y-%m-%d %H:%M:%S')
        close_time = "" if status == "opened" else timestamp.strftime('%Y-%m-%d %H:%M:%S')
        closing_price_str = f"{closing_price:.5f}" if closing_price is not None else ""
        pl_str = f"{pl:.2f}" if pl != 0.0 else "0.00"
        with open(journal_file, 'a') as f:
            f.write(f"{open_time},{close_time},{date},{trade_id},{pair},{direction},{entry_price:.5f},{sl_price:.5f},{tp_price:.5f},{units},{closing_price_str},{pl_str},{status}\n")
        logging.info(f"Logged trade: {trade_id}, {pair}, {direction}, Status: {status}, P/L: £{pl_str}")
    except Exception as e:
        logging.error(f"Journal write failed for {trade_id}: {e}. Skipping log.")

def log_trade_closure_to_journal(trade_id, pair, pl, closing_price, retries=3):
    try:
        journal_file = initialize_journal()
        for attempt in range(retries):
            try:
                df = pd.read_csv(journal_file, on_bad_lines='warn')
                if trade_id in df['trade_id'].values:
                    df.loc[df['trade_id'] == trade_id, ['close_time', 'closing_price', 'pl', 'status']] = [
                        get_bst_time().strftime('%Y-%m-%d %H:%M:%S'),
                        f"{closing_price:.5f}",
                        f"{pl:.2f}",
                        'closed'
                    ]
                    df.to_csv(journal_file, index=False)
                else:
                    timestamp = get_bst_time()
                    date = timestamp.strftime('%Y-%m-%d')
                    close_time = timestamp.strftime('%Y-%m-%d %H:%M:%S')
                    with open(journal_file, 'a') as f:
                        f.write(f",,{date},{trade_id},{pair},closed,,,,,{closing_price:.5f},{pl:.2f},closed\n")
                logging.info(f"Logged closure: {trade_id}, {pair}, P/L: £{pl:.2f}")
                return
            except Exception as e:
                logging.warning(f"Closure journal write failed for {trade_id}, attempt {attempt+1}: {e}")
                if attempt == retries - 1:
                    logging.error(f"Closure journal write failed after retries: {e}")
                time.sleep(2)
    except Exception as e:
        logging.error(f"Journal access failed for {trade_id}: {e}. Skipping closure log.")

def check_open_trades():
    global consecutive_losses, last_loss_time
    try:
        r = trades.OpenTrades(OANDA_ACCOUNT_ID)
        api.request(r)
        open_trades = r.response['trades']
        logging.info(f"Checked open trades: {len(open_trades)} found")
    except Exception as e:
        logging.error(f"Open trades fetch failed: {e}. Assuming no open trades.")
        return 0

    for trade in open_trades:
        trade_id = trade['id']
        pair = trade['instrument']
        try:
            r = transactions.TransactionsSinceID(OANDA_ACCOUNT_ID, params={"id": trade_id})
            api.request(r)
            for transaction in r.response['transactions']:
                if transaction['type'] == 'TRADE_CLOSE' and transaction.get('tradeID') == trade_id:
                    pl = float(transaction.get('pl', 0))
                    closing_price = float(transaction.get('price', 0))
                    if pl < 0:
                        consecutive_losses += 1
                        last_loss_time = get_bst_time()
                    else:
                        consecutive_losses = 0
                    log_trade_closure_to_journal(trade_id, pair, pl, closing_price)
                    logging.info(f"Trade {trade_id} closed via transaction check, P/L: £{pl:.2f}")
                    return len(open_trades) - 1

            current_price, _, _ = get_current_price(pair)
            indicators = get_indicators(pair)
            if indicators is None or indicators[0] is None:
                continue
            _, ema_fast, ema_slow, rsi, atr, adx = indicators
            if current_price and 'openPrice' in trade:
                direction = 'buy' if int(trade['currentUnits']) > 0 else 'sell'
                profit_pips = (current_price - float(trade['openPrice'])) * 10000 if direction == 'buy' else (float(trade['openPrice']) - current_price) * 10000
                if profit_pips >= CONFIG['min_profit_pips']:
                    logging.info(f"Profit threshold reached for {trade_id}: {profit_pips:.2f} pips. Closing trade.")
                    pl = close_trade(trade_id, pair)
                    if pl < 0:
                        consecutive_losses += 1
                        last_loss_time = get_bst_time()
                    else:
                        consecutive_losses = 0
                    return len(open_trades) - 1
                if profit_pips >= CONFIG['trailing_sl_pips']:
                    update_trailing_stop(trade_id, current_price, float(trade['openPrice']), direction, atr)
        except Exception as e:
            logging.error(f"Error checking trade {trade_id}: {e}. Attempting closure.")
            pl = close_trade(trade_id, pair)
            if pl < 0:
                consecutive_losses += 1
                last_loss_time = get_bst_time()
            else:
                consecutive_losses = 0
            log_trade_closure_to_journal(trade_id, pair, pl, 0)
    return len(open_trades)

def update_trailing_stop(trade_id, current_price, entry_price, direction, atr):
    try:
        r = trades.TradeDetails(OANDA_ACCOUNT_ID, trade_id)
        api.request(r)
        trade = r.response['trade']
        sl_price = float(trade.get('stopLossOrder', {}).get('price', 0))
        trail_pips = CONFIG['trailing_sl_pips']
        profit_pips = (current_price - entry_price) * 10000 if direction == 'buy' else (entry_price - current_price) * 10000
        if profit_pips < trail_pips:
            return

        if direction == 'buy':
            new_sl = round(current_price - trail_pips / 10000, 5)
            if sl_price == 0 or new_sl > sl_price:
                order_data = {"stopLoss": {"price": str(new_sl), "timeInForce": "GTC"}}
                r = trades.TradeSLTP(OANDA_ACCOUNT_ID, trade_id, data=order_data)
                api.request(r)
                logging.info(f"Updated trailing stop for {trade_id} to {new_sl:.5f}")
        else:
            new_sl = round(current_price + trail_pips / 10000, 5)
            if sl_price == 0 or new_sl < sl_price:
                order_data = {"stopLoss": {"price": str(new_sl), "timeInForce": "GTC"}}
                r = trades.TradeSLTP(OANDA_ACCOUNT_ID, trade_id, data=order_data)
                api.request(r)
                logging.info(f"Updated trailing stop for {trade_id} to {new_sl:.5f}")
    except Exception as e:
        logging.error(f"Trailing stop update failed for {trade_id}: {e}")

def close_trade(trade_id, pair, retries=3):
    for attempt in range(retries):
        try:
            r = trades.TradeClose(OANDA_ACCOUNT_ID, trade_id)
            response = api.request(r)
            closing_price = float(response.get('price', 0))
            pl = float(response.get('pl', 0))
            logging.info(f"Closed trade {trade_id} for {pair} at {closing_price:.5f}, P/L: £{pl:.2f}, Response: {response}")
            log_trade_closure_to_journal(trade_id, pair, pl, closing_price)
            return pl
        except Exception as e:
            logging.error(f"Closure failed for {trade_id}, attempt {attempt+1}: {e}")
            if attempt == retries - 1:
                logging.error(f"Final closure attempt failed for {trade_id}. Assuming P/L: £0.00")
                log_trade_closure_to_journal(trade_id, pair, 0, 0)
                return 0
            time.sleep(2)

def close_all_trades():
    try:
        r = trades.OpenTrades(OANDA_ACCOUNT_ID)
        api.request(r)
        open_trades = r.response['trades']
        for trade in open_trades:
            trade_id = trade['id']
            pair = trade['instrument']
            close_trade(trade_id, pair)
    except Exception as e:
        logging.error(f"Open trades fetch failed: {e}. Skipping closure.")

def load_market_conditions():
    global CONFIG
    try:
        with open('market_conditions.json', 'r') as f:
            data = json.load(f)
        vol = data['volatility']
        if 0.8 <= vol['ATR_24h'] <= 2.0 and vol['ADX_24h'] > 6:
            CONFIG['min_profit_pips'] = 4
            CONFIG['initial_sl_pips'] = 4
            CONFIG['trailing_sl_pips'] = 3
            CONFIG['news_atr_threshold'] = 2.0
            logging.info("Loaded initial low vol scalping config")
        elif 2.0 < vol['ATR_24h'] <= 4.0 and vol['ADX_24h'] > 10:
            CONFIG['min_profit_pips'] = 8
            CONFIG['initial_sl_pips'] = 12
            CONFIG['trailing_sl_pips'] = 6
            CONFIG['news_atr_threshold'] = 4.0
            logging.info("Loaded initial moderate vol scalping config")
        elif vol['ATR_24h'] > 4.0 and vol['ADX_24h'] > 15:
            CONFIG['min_profit_pips'] = 15
            CONFIG['initial_sl_pips'] = 20
            CONFIG['trailing_sl_pips'] = 10
            CONFIG['news_atr_threshold'] = 6.0
            logging.info("Loaded initial high vol scalping config")
        else:
            logging.warning(f"Invalid initial volatility: ATR={vol['ATR_24h']}, ADX={vol['ADX_24h']}. Using low vol default.")
            CONFIG['min_profit_pips'] = 4
            CONFIG['initial_sl_pips'] = 4
            CONFIG['trailing_sl_pips'] = 3
            CONFIG['news_atr_threshold'] = 2.0
    except FileNotFoundError:
        logging.error("market_conditions.json not found. Using default low vol config.")
        CONFIG['min_profit_pips'] = 4
        CONFIG['initial_sl_pips'] = 4
        CONFIG['trailing_sl_pips'] = 3
        CONFIG['news_atr_threshold'] = 2.0
    except json.JSONDecodeError as e:
        logging.error(f"JSON decode error in market_conditions.json: {e}. Using default low vol config.")
        CONFIG['min_profit_pips'] = 4
        CONFIG['initial_sl_pips'] = 4
        CONFIG['trailing_sl_pips'] = 3
        CONFIG['news_atr_threshold'] = 2.0
    except Exception as e:
        logging.error(f"Failed to load market conditions: {e}. Using default low vol config.")
        CONFIG['min_profit_pips'] = 4
        CONFIG['initial_sl_pips'] = 4
        CONFIG['trailing_sl_pips'] = 3
        CONFIG['news_atr_threshold'] = 2.0

def update_config_in_realtime():
    global CONFIG, last_config_update
    try:
        current_time = get_bst_time()
        if last_config_update and (current_time - last_config_update).total_seconds() < 900:  # 15-min interval
            return
        avg_atr, avg_adx = 0, 0
        valid_pairs = 0
        for pair in CONFIG['pairs']:
            _, _, _, _, atr, adx = get_indicators(pair, granularity="M5", count=50)
            if atr is not None and adx is not None:
                avg_atr += atr
                avg_adx += adx
                valid_pairs += 1
        if valid_pairs == 0:
            logging.warning("No valid indicator data. Keeping current config.")
            return
        avg_atr /= valid_pairs
        avg_adx /= valid_pairs
        if 0.8 <= avg_atr <= 2.0 and avg_adx > 6:
            CONFIG['min_profit_pips'] = 4
            CONFIG['initial_sl_pips'] = 4
            CONFIG['trailing_sl_pips'] = 3
            CONFIG['news_atr_threshold'] = 2.0
            logging.info("Updated to low vol config")
        elif 2.0 < avg_atr <= 4.0 and avg_adx > 10:
            CONFIG['min_profit_pips'] = 8
            CONFIG['initial_sl_pips'] = 12
            CONFIG['trailing_sl_pips'] = 6
            CONFIG['news_atr_threshold'] = 4.0
            logging.info("Updated to moderate vol config")
        elif avg_atr > 4.0 and avg_adx > 15:
            CONFIG['min_profit_pips'] = 15
            CONFIG['initial_sl_pips'] = 20
            CONFIG['trailing_sl_pips'] = 10
            CONFIG['news_atr_threshold'] = 6.0
            logging.info("Updated to high vol config")
        last_config_update = current_time
        logging.info(f"Realtime update: ATR={avg_atr:.2f}, ADX={avg_adx:.2f}, Config={CONFIG['min_profit_pips']}/{CONFIG['initial_sl_pips']}")
    except Exception as e:
        logging.error(f"Realtime config update failed: {e}. Keeping current config.")

def main():
    global trade_count, consecutive_losses, last_loss_time, starting_balance, last_trade_time, api, hourly_trade_count, last_hour, last_config_update
    logging.info(f"{SCRIPT_NAME} v{SCRIPT_VERSION} starting in live environment")
    balance, margin_available, margin_rate = reconnect_bot()
    if balance is None:
        logging.error("Failed to initialize bot due to API issues. Exiting.")
        sys.exit(1)
    initialize_journal()
    if not reset_daily():
        balance, margin_available, margin_rate = reconnect_bot()
        if balance is None:
            sys.exit(1)
    last_reset_date = get_bst_time().date()
    last_loop_time = get_bst_time()
    load_market_conditions()
    last_config_update = get_bst_time()

    while True:
        try:
            current_time = get_bst_time()
            if last_loop_time and (current_time - last_loop_time).total_seconds() > 300:
                logging.warning(f"System sleep detected: Time gap {(current_time - last_loop_time).total_seconds()}s")
                balance, margin_available, margin_rate = reconnect_bot()
                if balance is None:
                    continue
            
            last_loop_time = current_time

            if (current_time - last_config_update).total_seconds() > 900:  # Update config every 15 mins
                update_config_in_realtime()

            current_date = current_time.date()
            if current_date > last_reset_date:
                if not reset_daily():
                    balance, margin_available, margin_rate = reconnect_bot()
                    if balance is None:
                        continue
                last_reset_date = current_date
                load_market_conditions()

            if not is_trading_allowed():
                close_all_trades()
                logging.info("Outside trading hours. Pausing 60s.")
                time.sleep(60)
                continue

            if consecutive_losses >= CONFIG['max_consecutive_losses'] and last_loss_time:
                time_since_loss = (current_time - last_loss_time).total_seconds()
                if time_since_loss < CONFIG['cooldown_after_losses']:
                    logging.info(f"Paused: {consecutive_losses} losses. Cooldown: {int(CONFIG['cooldown_after_losses'] - time_since_loss)}s")
                    time.sleep(60)
                    continue
                consecutive_losses = 0
                last_loss_time = None
            
            if last_trade_time and (current_time - last_trade_time).total_seconds() < CONFIG['trade_cooldown_seconds']:
                logging.info(f"Trade cooldown active: {int(CONFIG['trade_cooldown_seconds'] - (current_time - last_trade_time).total_seconds())}s remaining")
                time.sleep(1)
                continue

            if not check_hourly_trade_limit():
                logging.info(f"Hourly trade limit reached: {hourly_trade_count}/{CONFIG['max_trades_per_hour']}")
                time.sleep(60)
                continue

            try:
                r = accounts.AccountDetails(OANDA_ACCOUNT_ID)
                api.request(r)
                balance = float(r.response['account']['balance'])
                margin_available = float(r.response['account'].get('marginAvailable', balance * 0.5))
                logging.info(f"Account balance: £{balance:.2f}, Margin available: £{margin_available:.2f}")
            except Exception as e:
                logging.error(f"Account details fetch failed: {e}")
                balance, margin_available, margin_rate = reconnect_bot()
                if balance is None:
                    continue

            drawdown = (starting_balance - balance) / starting_balance * 100 if starting_balance else 0
            if drawdown > 1.0:
                logging.warning(f"Drawdown {drawdown:.2f}% exceeds 1%. Pausing bot.")
                close_all_trades()
                time.sleep(3600 * 12)
                continue

            daily_loss_limit = starting_balance * CONFIG['daily_loss_percentage'] if starting_balance else 0
            today_loss = 0
            try:
                journal_file = initialize_journal()
                df = pd.read_csv(journal_file, on_bad_lines='warn')
                if not df.empty and 'open_time' in df.columns and 'pl' in df.columns:
                    df['open_time'] = pd.to_datetime(df['open_time'], format='%Y-%m-%d %H:%M:%S', errors='coerce')
                    today_losses = df[(df['status'] == 'closed') & (df['open_time'].dt.date == current_date) & (df['pl'].astype(float) < 0)]
                    today_loss = abs(today_losses['pl'].astype(float).sum())
                    logging.info(f"Today’s loss: £{today_loss:.2f}, Limit: £{daily_loss_limit:.2f}")
            except Exception as e:
                logging.warning(f"Daily loss check failed: {e}. Assuming zero loss.")
            
            if today_loss > daily_loss_limit:
                logging.info(f"Daily loss limit reached: £{today_loss:.2f} > £{daily_loss_limit:.2f}. Pausing 12 hours.")
                close_all_trades()
                time.sleep(3600 * 12)
                if not reset_daily():
                    balance, margin_available, margin_rate = reconnect_bot()
                last_reset_date = current_date
                continue
            
            if trade_count >= CONFIG['max_trades_per_day']:
                logging.info(f"Max trades reached: {trade_count}/{CONFIG['max_trades_per_day']}")
                time.sleep(60)
                continue

            num_open_trades = check_open_trades()
            if num_open_trades >= CONFIG['max_open_trades']:
                time.sleep(1)
                continue

            for pair in CONFIG['pairs']:
                try:
                    indicators = get_indicators(pair)
                    if indicators is None or indicators[0] is None:
                        continue

                    current_price, ema_fast, ema_slow, rsi, atr, adx = indicators
                    _, current_bid, current_ask = get_current_price(pair)
                    if current_bid is None:
                        logging.error(f"Price fetch failed for {pair}. Attempting reconnect.")
                        balance, margin_available, margin_rate = reconnect_bot()
                        continue
                    spread = (current_ask - current_bid) * 10000
                    if spread > CONFIG['spread_threshold']:
                        logging.warning(f"High spread for {pair}: {spread:.2f} pips, Threshold={CONFIG['spread_threshold']}")
                        continue

                    # Skip if chop or neutral
                    if adx < 20 or 40 < rsi < 60:
                        logging.info(f"Skipping {pair}: ADX={adx:.2f} <20 or RSI neutral")
                        continue

                    # ATR-based SL/TP
                    sl_pips = max(4, int(1.5 * atr))  # Min 4, else 1.5x ATR
                    tp_pips = max(4, int(1 * atr))    # Min 4, else 1x ATR

                    if atr > CONFIG['news_atr_threshold']:
                        logging.info(f"Pausing for {pair}: ATR={atr:.2f} > {CONFIG['news_atr_threshold']}")
                        time.sleep(60 * 15)
                        continue

                    last_candle_close = current_price
                    buy_signal = ema_fast > ema_slow and rsi > 20 and rsi < 80 and adx > 6 and last_candle_close > ema_fast
                    sell_signal = ema_fast < ema_slow and rsi > 20 and rsi < 80 and adx > 6 and last_candle_close < ema_fast

                    if buy_signal:
                        direction = 'buy'
                    elif sell_signal:
                        direction = 'sell'
                    else:
                        logging.info(f"No signal for {pair}: EMA5={ema_fast:.5f}, EMA13={ema_slow:.5f}, RSI={rsi:.2f}, ADX={adx:.2f}, LastClose={last_candle_close:.5f}")
                        continue

                    units, _ = calculate_units(balance, pair, margin_available, margin_rate, current_price)
                    logging.info(f"Signal: {direction.upper()} on {pair}, SL={sl_pips} pips, TP={tp_pips} pips")
                    trade_id = place_trade(pair, direction, units, sl_pips, tp_pips, current_bid, current_ask, "scalp_trade")
                    if trade_id:
                        logging.info(f"Trade successfully placed with ID: {trade_id}")
                        break
                except Exception as e:
                    logging.error(f"Trade processing failed for {pair}: {e}. Skipping pair.")
            
            time.sleep(1)
        except Exception as e:
            logging.error(f"Main loop error: {e}. Attempting reconnect.")
            balance, margin_available, margin_rate = reconnect_bot()
            time.sleep(10)

if __name__ == "__main__":
    def signal_handler(sig, frame):
        logging.info("Ctrl+C detected. Closing all trades and exiting.")
        close_all_trades()
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)

    try:
        main()
    except Exception as e:
        logging.error(f"Fatal error in main: {e}. Exiting.")
        close_all_trades()
        sys.exit(1)
