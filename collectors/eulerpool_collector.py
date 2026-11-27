# -*- coding: utf-8 -*-
"""collectors/eulerpool_collector.py - Eulerpool 聚合宏观采集器"""
import sys, os, requests
from datetime import datetime

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.database import Database

DB_PATH = os.environ.get('GMRE_DB_PATH', 'data/macro.db')
EULERPOOL_API_KEY = os.environ.get('EULERPOOL_API_KEY', 'YOUR_EULERPOOL_API_KEY_HERE')

def fetch_eulerpool_macro(endpoint, series_id):
    print(f"  🔄 正在拉取 Eulerpool {endpoint} -> {series_id}...", flush=True)
    if EULERPOOL_API_KEY == 'YOUR_EULERPOOL_API_KEY_HERE':
        print("    ⚠️ 未配置 EULERPOOL_API_KEY，跳过")
        return 0
        
    url = f"https://api.eulerpool.com/api/v1/{endpoint}"
    headers = {"Authorization": f"Bearer {EULERPOOL_API_KEY}"}
    
    try:
        r = requests.get(url, headers=headers, timeout=10)
        data = r.json()
        db = Database(DB_PATH)
        count = 0
        # 视 Eulerpool 返回格式而定（示例按字典/列表处理）
        rows = data if isinstance(data, list) else data.get('data', [])
        for row in rows:
            obs_ts = row.get('date') or row.get('timestamp')
            val = row.get('value')
            if obs_ts and val:
                db.insert_observation(series_id, str(obs_ts)[:10], float(val), source='eulerpool_api', unit='index', frequency='monthly')
                count += 1
        db.conn.close()
        print(f"    ✅ {series_id}: 新增/覆盖 {count} 行")
        return count
    except Exception as e:
        print(f"    ❌ Eulerpool 异常: {str(e)[:50]}")
        return 0

if __name__ == "__main__":
    print("=" * 60 + "\n  Eulerpool 聚合宏观采集\n" + "=" * 60)
    # 示例 API 路径，需对照官方文档修改
    fetch_eulerpool_macro("macro/USA/inflation", "US_CPI_EULER")
    print("\n🎉 Eulerpool 数据采集完成！")