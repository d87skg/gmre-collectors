#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""tools/backfill_dxy_proxy.py — 把 DXY_PROXY 补到最新交易日（Frankfurter/ECB 口径）

为什么需要：engine_liq 要求 FED_WALCL / TGA_BALANCE / RRP_BALANCE / DXY_PROXY 四序列
inner-join 后最新交点距今 ≤15 天，否则返回 error='stale_cross_section'、z=0.0，
概率引擎就把 LIQ 算成 MISSING_INPUTS。DXY_PROXY 一旦停更，整条流动性引擎失效。

本脚本只写 DXY_PROXY，且只写库里还没有的日期（upsert 幂等），复用
collectors/market.py 自己的取数与 DXY 篮子加权计算逻辑，不另造口径。

用法：
  python tools/backfill_dxy_proxy.py --dry-run
  python tools/backfill_dxy_proxy.py --apply [--asof 2026-11-27]
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))
os.chdir(BASE_DIR)          # engine_liq 里 DB_PATH 是相对路径

DEFAULT_DB = BASE_DIR / 'data' / 'macro.db'
SERIES = 'DXY_PROXY'


def latest_in_db(db_path: Path) -> str | None:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT max(substr(obs_ts,1,10)) FROM observations WHERE series_id=?",
            (SERIES,)).fetchone()
        return row[0]
    finally:
        conn.close()


def fetch_with_collector():
    from collectors.market import MarketCollector
    col = MarketCollector(env=MarketCollector._env_from_dotenv())
    obs = [o for o in col._fetch_dxy() if o.series_id == SERIES]
    return obs


def main():
    ap = argparse.ArgumentParser(description='补 DXY_PROXY 到最新交易日')
    ap.add_argument('--db', default=str(DEFAULT_DB))
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--asof', default=None, help='补完顺带跑一次 LIQ 健康检查的日期（默认今天）')
    args = ap.parse_args()

    apply = args.apply and not args.dry_run
    db_path = Path(args.db)
    print(f'{"APPLY" if apply else "DRY-RUN"} | db={db_path}')

    before = latest_in_db(db_path)
    print(f'  库里 {SERIES} 最新日期: {before}')

    obs = fetch_with_collector()
    if not obs:
        print('  ❌ 采集返回 0 条（Frankfurter 不可达？），没有可写数据')
        return 1

    cutoff = date.fromisoformat(before) if before else None
    new = [o for o in obs if cutoff is None or o.timestamp.date() > cutoff]
    new.sort(key=lambda o: o.timestamp)
    print(f'  采集到 {len(obs)} 条（{obs[0].timestamp.date()} .. {max(o.timestamp for o in obs).date()}），'
          f'其中库里缺 {len(new)} 条:')
    for o in new:
        print(f'    {o.timestamp.date()}  {o.value:.3f}  ({o.unit})')

    if not new:
        print('  ✅ 无需补齐，库里已是最新')
        return 0
    if not apply:
        print('  (dry-run，未写库；加 --apply 执行)')
        return 0

    from core.database import Database
    db = Database(str(db_path))
    n = db.upsert_many(new)
    db.conn.close()
    print(f'  ✅ 写入 {n} 条，{SERIES} 最新日期 -> {latest_in_db(db_path)}')

    asof = args.asof or datetime.now().strftime('%Y-%m-%d')
    from engines_v2 import engine_liq
    r = engine_liq.compute_engine(asof)
    print(f'  LIQ 复检(asof={asof}): z_score={r.get("z_score")}, direction={r.get("direction")}, '
          f'error={r.get("error")}')
    if r.get('raw'):
        print(f'    NET_LIQ(十亿)={r["raw"].get("NET_LIQ_十亿")}, Aligned_Date={r["raw"].get("Aligned_Date")}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
