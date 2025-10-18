import json
import os
import logging
from datetime import datetime
import oandapyV20
import oandapyV20.endpoints.instruments as instruments
from forex_fast import get_indicators

OANDA_API_KEY = "218a9f198dc0f1e198e24e3013a66de6-43a26228220cd3b95be23dd8c61ade04"
OANDA_ACCOUNT_ID = "001-004-13534662-001"
api = oandapyV20.API(access_token=OANDA_API_KEY, environment="live")

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s,%(msecs)03d - %(levelname)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    handlers=[logging.FileHandler('selector_log.txt'), logging.StreamHandler()]
)
logger = logging.getLogger()

def fetch_volatility():
    try:
        with open('market_conditions.json', 'r') as f:
            data = json.load(f)
        pairs = data['pairs']
        atrs = []
        adxs = []
        for pair in pairs:
            _, _, _, _, atr, adx = get_indicators(pair, granularity="M5", count=288)  # 24h M5 data
            if atr is not None and adx is not None:
                atrs.append(atr)
                adxs.append(adx)
            else:
                logger.warning(f"Failed to fetch indicators for {pair}. Using default values.")
                atrs.append(1.5)
                adxs.append(33.6)
        avg_atr = sum(atrs) / len(atrs) if atrs else 1.5
        avg_adx = sum(adxs) / len(adxs) if adxs else 33.6
        return avg_atr, avg_adx
    except Exception as e:
        logger.error(f"Volatility fetch failed: {e}. Using default values.")
        return 1.5, 33.6

def update_market_conditions():
    try:
        with open('market_conditions.json', 'r') as f:
            data = json.load(f)
        current_date = datetime.now().strftime('%Y-%m-%d')
        if data['date'] != current_date:
            atr, adx = fetch_volatility()
            condition = "low_vol" if 0.8 <= atr <= 2.0 and adx > 6 else \
                        "mod_vol" if 2.0 < atr <= 4.0 and adx > 10 else \
                        "high_vol" if atr > 4.0 and adx > 15 else "low_vol"
            data['date'] = current_date
            data['volatility'] = {"ATR_24h": round(atr, 2), "ADX_24h": round(adx, 2), "condition": condition}
            with open('market_conditions.json', 'w') as f:
                json.dump(data, f, indent=2)
            logger.info(f"Updated market conditions: ATR={atr:.2f}, ADX={adx:.2f}, Condition={condition}")
        else:
            logger.info("Market conditions already updated for today.")
        return data['volatility']
    except FileNotFoundError:
        logger.error("market_conditions.json not found. Creating default.")
        default_data = {
            "date": datetime.now().strftime('%Y-%m-%d'),
            "volatility": {"ATR_24h": 1.5, "ADX_24h": 33.6, "condition": "low_vol"},
            "thresholds": {"low_vol": {"ATR_min": 0.8, "ATR_max": 2.0, "ADX_min": 6},
                          "mod_vol": {"ATR_min": 2.0, "ATR_max": 4.0, "ADX_min": 10},
                          "high_vol": {"ATR_min": 4.0, "ADX_min": 15}},
            "pairs": ["EUR_USD", "GBP_USD", "AUD_USD"]
        }
        with open('market_conditions.json', 'w') as f:
            json.dump(default_data, f, indent=2)
        return default_data['volatility']
    except Exception as e:
        logger.error(f"Failed to update market conditions: {e}. Using last known values.")
        with open('market_conditions.json', 'r') as f:
            return json.load(f)['volatility']

if __name__ == "__main__":
    vol = update_market_conditions()
    logger.info(f"Current market conditions: ATR={vol['ATR_24h']:.2f}, ADX={vol['ADX_24h']:.2f}, Condition={vol['condition']}")