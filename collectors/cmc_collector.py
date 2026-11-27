# -*- coding: utf-8 -*-
"""collectors/cmc_collector.py - 彻底分离历史与实时数据血缘"""
import sys, os, requests, sqlite3, time
from datetime import datetime, timedelta

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.database import Database

DB_PATH = os.environ.get('GMRE_DB_PATH', 'data/macro.db')
CMC_API_KEY = os.environ.get('CMC_API_KEY', 'YOUR_CMC_API_KEY_HERE')

def fetch_binance_history(symbol, series_id):
    print(f"  🔄 正在拉取 Binance {symbol} 历史数据 -> {series_id}...", flush=True)
    url = f"https://data-api.binance.vision/api/v3/klines?symbol={symbol}&interval=1d&limit=1000"
    try:
        r = requests.get(url, timeout=15)
        if r.status_code != 200: return 0
        data = r.json()
        db = Database(DB_PATH)
        count = 0
        for k in data:
            obs_ts = datetime.fromtimestamp(k[0] / 1000.0).strftime('%Y-%m-%d')
            close_price = float(k[4])
            db.insert_observation(series_id, obs_ts, close_price, source='binance_api', unit='usd', frequency='daily')
            count += 1
        db.conn.close()
        print(f"    ✅ {series_id}: 新增/覆盖 {count} 行历史数据")
        return count
    except Exception as e:
        print(f"    ❌ Binance 异常: {str(e)[:50]}")
        return 0

def fetch_cmc_latest(symbol, series_id):
    print(f"  🔄 正在拉取 CMC {symbol} 实时价格 -> {series_id}...", flush=True)
    if CMC_API_KEY == 'YOUR_CMC_API_KEY_HERE': return 0
    url = "https://pro-api.coinmarketcap.com/v1/cryptocurrency/quotes/latest"
    headers = {'Accepts': 'application/json', 'X-CMC_PRO_API_KEY': CMC_API_KEY}
    params = {'symbol': symbol, 'convert': 'USD'}
    try:
        r = requests.get(url, headers=headers, params=params, timeout=10)
        if r.status_code != 200: return 0
        data = r.json().get('data', {}).get(symbol, {})
        price = data.get('quote', {}).get('USD', {}).get('price')
        if price:
            obs_ts = datetime.now().strftime('%Y-%m-%d')
            db = Database(DB_PATH)
            # 🆕 严格分离：实时价格写入 SPOT 表
            db.insert_observation(series_id, obs_ts, float(price), source='cmc_api', unit='usd', frequency='daily')
            db.conn.close()
            print(f"    ✅ {series_id}: 今日 {price:.2f}")
            return 1
    except Exception: return 0
    return 0

if __name__ == "__main__":
    print("=" * 60 + "\n  加密货币历史数据采集 (血缘分离版)\n" + "=" * 60)
    # 历史数据写入 BINANCE 专属表
    fetch_binance_history("BTCUSDT", "BTC_BINANCE_DAILY")
    fetch_binance_history("ETHUSDT", "ETH_BINANCE_DAILY")
    # 实时数据写入 CMC 专属表
    fetch_cmc_latest("BTC", "BTC_CMC_SPOT")
    fetch_cmc_latest("ETH", "ETH_CMC_SPOT")
    print("\n🎉 加密货币数据采集完成！")