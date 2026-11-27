# -*- coding: utf-8 -*-
"""collectors/eia_collector.py - EIA 官方能源数据采集器"""
import sys, os, requests
from datetime import datetime

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.database import Database

DB_PATH = os.environ.get('GMRE_DB_PATH', 'data/macro.db')
EIA_API_KEY = os.environ.get('EIA_API_KEY', 'YOUR_EIA_API_KEY_HERE')

def fetch_eia_series(route, series_id, series_name):
    print(f"  🔄 正在拉取 EIA {series_name} -> {series_id}...", flush=True)
    if EIA_API_KEY == 'YOUR_EIA_API_KEY_HERE':
        print("    ⚠️ 未配置 EIA_API_KEY，跳过")
        return 0
        
    url = f"https://api.eia.gov/v2/{route}/data/?api_key={EIA_API_KEY}&frequency=daily&data[0]=value&sort[0][column]=period&sort[0][direction]=desc&length=10"
    
    try:
        r = requests.get(url, timeout=10)
        data = r.json().get('response', {}).get('data', [])
        db = Database(DB_PATH)
        count = 0
        for row in reversed(data):
            obs_ts = row.get('period')
            val = row.get('value')
            if obs_ts and val:
                db.insert_observation(series_id, obs_ts, float(val), source='eia_api', unit='usd', frequency='daily')
                count += 1
        db.conn.close()
        print(f"    ✅ {series_id}: 新增/覆盖 {count} 行")
        return count
    except Exception as e:
        print(f"    ❌ EIA 异常: {str(e)[:50]}")
        return 0

if __name__ == "__main__":
    print("=" * 60 + "\n  EIA 官方能源数据采集\n" + "=" * 60)
    fetch_eia_series("petroleum/pri/spt/data", "WTI_EIA_SPOT", "WTI 现货价")
    print("\n🎉 EIA 数据采集完成！")