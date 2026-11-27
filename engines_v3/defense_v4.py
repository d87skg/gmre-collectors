"""engines_v3/defense_v4.py - 防线0-7 GMRE4.2-P0-FIX
改动点：
- run_rrp_guard传入asof日期，历史回测兼容
- SOFR/EFFR分别校验各自新鲜度，原代码仅校验sofr
- 防线5样本不足标记UNKNOWN状态，区分"数据不够"和"确认无风险"
- 防线7 systemic_confirmed → systemic_state三态：CONFIRMED/NOT_CONFIRMED/UNKNOWN
- 每条防线增加status字段 VALID / UNKNOWN
- 修复：防线6缺少时间跨度校验，对齐stress-overlay S7
"""
from typing import Optional, List, Dict, Any
import sys as _sys
from pathlib import Path as _Path
_PROJECT_ROOT = _Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in _sys.path:
    _sys.path.insert(0, str(_PROJECT_ROOT))

from tools.rrp_guard import run_rrp_guard, DownstreamAction, RRPStatus
import sqlite3
import pandas as pd
import json
from datetime import datetime, date

import os
DB_PATH = os.environ.get('GMRE_DB_PATH', 'data/macro.db')

from core import data_proxy


def _load(conn, sid, limit=60, asof=None):
    return data_proxy.load_for_engine(
        conn, sid, limit, as_index='datetime', asof=asof
    )


def _days_since(latest_date, asof_str):
    try:
        ts = pd.Timestamp(latest_date)
        if ts.tz is not None:
            ts = ts.tz_localize(None)
        asof_dt = pd.Timestamp(asof_str)
        if asof_dt.tz is not None:
            asof_dt = asof_dt.tz_localize(None)
        return int((asof_dt - ts).days)
    except Exception:
        return None


def evaluate_v4(asof: str) -> dict:
    print(f"\n{'='*60}")
    print(f"  Defense V4 (防线0-7) - {asof}")
    print(f"{'='*60}\n")

    conn = sqlite3.connect(DB_PATH)
    try:
        wti = _load(conn, 'WTI_OIL', 30, asof=asof)
        mich = _load(conn, 'MICH_1Y_EXPECT', 30, asof=asof)
        yc2y = _load(conn, 'YC2Y', 30, asof=asof)
        y10 = _load(conn, 'YC10Y', 30, asof=asof)
        sofr = _load(conn, 'SOFR', 30, asof=asof)
        effr = _load(conn, 'EFFR', 30, asof=asof)
        hyg = _load(conn, 'HY_OAS', 30, asof=asof)
        spx = _load(conn, 'SP500', 60, asof=asof)
    finally:
        conn.close()

    lines = []
    systemic_state = "NOT_CONFIRMED"

    # ============ 防线0：INFLATION_SHOCK ============
    d0_conds = []
    d0_status = "VALID"
    if len(wti) >= 1:
        d0_conds.append(('WTI>$105', float(wti.iloc[-1]) > 105, f'${float(wti.iloc[-1]):.1f}'))
    else:
        d0_status = "UNKNOWN"

    # MICH_1Y_EXPECT 是月度数据；data_proxy 给它的 SLA 是 90 天，
    # 这里统一用 90，避免 Defense 和 Step7 对同一序列给出矛盾的“新鲜/过期”判定。
    MICH_STALE_DAYS = 90

    mich_valid = False
    mich_reason = 'MISSING'
    if len(mich) >= 1:
        lag = _days_since(mich.index[-1], asof)
        if lag is not None and lag <= MICH_STALE_DAYS:
            mich_valid = True
            mich_reason = f'OK (lag={lag}d)'
        elif lag is not None:
            mich_reason = f'STALE (lag={lag}d > {MICH_STALE_DAYS}d)'
    else:
        d0_status = "UNKNOWN"

    if mich_valid:
        d0_conds.append(('通胀预期>4.0%', float(mich.iloc[-1]) > 4.0,
                         f'{float(mich.iloc[-1]):.2f}%'))
    else:
        d0_conds.append(('通胀预期>4.0%', False, f'[✗] {mich_reason}'))

    d0 = sum(1 for c in d0_conds if c[1]) >= 2
    lines.append({
        'line': '防线0', 'name': 'INFLATION_SHOCK',
        'triggered': d0, 'status':d0_status, 'conditions': d0_conds,
        'action': '增配黄金+短债，避免长端'
    })

    # ============ 防线1：POLICY_SHOCK ============
    d1_conds = []
    d1_status = "VALID"
    if len(yc2y) >= 6:
        y2_5d = (float(yc2y.iloc[-1]) - float(yc2y.iloc[-min(5, len(yc2y))])) * 100
        d1_conds.append(('2Y 5D>+15bp', y2_5d > 15, f'+{y2_5d:.1f}bp'))
    else:
        d1_status = "UNKNOWN"
    d1 = sum(1 for c in d1_conds if c[1]) >= 1
    lines.append({
        'line': '防线1', 'name': 'POLICY_SHOCK',
        'triggered': d1, 'status':d1_status, 'conditions': d1_conds,
        'action': '政策重定价中，降久期'
    })

    # ============ 防线2：RATES_SHOCK ============
    d2_conds = []
    d2_status = "VALID"
    if len(y10) >= 1:
        d2_conds.append(('10Y>5%', float(y10.iloc[-1]) > 5.00, f'{float(y10.iloc[-1]):.3f}%'))
    else:
        d2_status = "UNKNOWN"
    d2 = sum(1 for c in d2_conds if c[1]) >= 1
    lines.append({
        'line': '防线2', 'name': 'RATES_SHOCK',
        'triggered': d2, 'status':d2_status, 'conditions': d2_conds,
        'action': '降久期，减仓长债+成长股'
    })

    # ============ 防线3：LIQUIDITY_BUFFER_DEPLETION ============
    d3_conds = []
    d3_status = "VALID"
    try:
        asof_date = date.fromisoformat(asof)
        # GMRE4.2-P0-FIX 传入asof历史日期
        _g3 = run_rrp_guard(verbose=False, asof=asof_date)
        if _g3.downstream_action in (DownstreamAction.BLOCK, DownstreamAction.OBSERVE):
            d3_conds.append(('RRP_DATA_CRITICAL', True, f"数据源异常: {_g3.status.value}"))
            d3 = True
            d3_status = "UNKNOWN"
            print(f"🚨 [FAIL-CLOSED] 防线3强制触发：RRP 数据不可靠 ({_g3.status.value})")
        elif _g3.primary_value is not None:
            _rrp_used = float(_g3.primary_value)
            _rrp_src = _g3.primary_source
            d3_conds.append((f'RRP<50B ({_rrp_src})', _rrp_used < 50, f'{_rrp_used:.2f}B'))
            d3 = sum(1 for c in d3_conds if c[1]) >= 1
        else:
            d3_conds.append(('RRP_NONE', True, "无主源数据"))
            d3 = True
            d3_status = "UNKNOWN"
    except Exception as _e:
        d3_conds.append(('RRP_GUARD_ERROR', True, str(_e)[:50]))
        d3 = True
        d3_status = "UNKNOWN"
        print(f"🚨 [FAIL-CLOSED] 防线3强制触发：RRP Guard 调用崩溃 ({_e})")

    lines.append({
        'line': '防线3', 'name': 'LIQUIDITY_BUFFER',
        'triggered': d3, 'status':d3_status, 'conditions': d3_conds,
        'action': '流动性缓冲耗尽或数据盲区，强制提升现金至40%+'
    })

    # ============ 防线4：FUNDING_STRESS GMRE4.2-P0-FIX: SOFR/EFFR分别校验新鲜度 ============
    d4_conds = []
    d4 = False
    d4_status = "VALID"
    sofr_valid = len(sofr) >= 1
    effr_valid = len(effr) >= 1
    lag_sofr = _days_since(sofr.index[-1], asof) if sofr_valid else None
    lag_effr = _days_since(effr.index[-1], asof) if effr_valid else None

    if not sofr_valid or not effr_valid:
        d4_conds.append(('SOFR/EFFR_DATA_MISSING', True, '数据缺失'))
        d4 = True
        d4_status = "UNKNOWN"
        print("🚨 [FAIL-CLOSED] 防线4强制触发：SOFR/EFFR 数据缺失")
    else:
        if lag_sofr is not None and lag_sofr > 5:
            d4_conds.append(('SOFR_DATA_STALE', True, f'滞后 {lag_sofr} 天'))
            d4 = True
            d4_status = "UNKNOWN"
            print(f"🚨 [FAIL-CLOSED] 防线4强制触发：SOFR 数据过期 (滞后 {lag_sofr} 天)")
        if lag_effr is not None and lag_effr >5:
            d4_conds.append(('EFFR_DATA_STALE', True, f'滞后 {lag_effr} 天'))
            d4 = True
            d4_status = "UNKNOWN"
            print(f"🚨 [FAIL-CLOSED] 防线4强制触发：EFFR 数据过期 (滞后 {lag_effr} 天)")
        if not d4:
            spread = (float(sofr.ffill().iloc[-1]) - float(effr.ffill().iloc[-1])) * 100
            d4_conds.append(('SOFR-EFFR>+3bp', spread > 3, f'{spread:.2f}bp'))
            d4 = sum(1 for c in d4_conds if c[1]) >= 1

    lines.append({
        'line': '防线4', 'name': 'FUNDING_STRESS',
        'triggered': d4, 'status':d4_status, 'conditions': d4_conds,
        'action': '融资压力确认或数据盲区，全面防御降杠杆'
    })

    # ============ 防线5：CREDIT_STRESS GMRE4.2-P0-FIX样本不足标记UNKNOWN ============
    d5_conds = []
    d5 = False
    d5_status = "VALID"

    if len(hyg) == 0:
        d5_conds.append(('HY_DATA_MISSING', True, '数据完全缺失'))
        d5 = True
        d5_status = "UNKNOWN"
        print("🚨 [FAIL-CLOSED] 防线5强制触发：HY 信用利差数据完全缺失")
    elif len(hyg) >= 20:
        hyg_now = float(hyg.iloc[-1])
        hyg_20d = float(hyg.iloc[-min(20, len(hyg))])
        hyg_20d_chg = (hyg_now - hyg_20d) / hyg_20d if hyg_20d else 0
        _hy_dir = '走阔' if hyg_20d_chg > 0 else '收窄'
        d5_conds.append((f'HY 20D{_hy_dir}>10%', hyg_20d_chg > 0.10, f'{hyg_20d_chg*100:+.2f}%'))
        d5 = sum(1 for c in d5_conds if c[1]) >= 1
    else:
        d5_conds.append(('HY_SAMPLE_INSUFFICIENT', False, f'仅 {len(hyg)} 条，需 20 条'))
        d5_status = "UNKNOWN"

    lines.append({
        'line': '防线5', 'name': 'CREDIT_STRESS',
        'triggered': d5, 'status':d5_status, 'conditions': d5_conds,
        'action': '信用压力确认，清仓高Beta'
    })

    # ============ 防线6：CONTAGION GMRE4.2-P0-FIX对齐S7，增加日期跨度校验 ============
    d6_conds = []
    d6_status = "VALID"
    d6 = False
    if len(spx) >= 30 and len(y10) >= 30:
        spx_ret = spx.pct_change().dropna()
        y10_chg = y10.diff().dropna()
        # sort=False: 两个序列均已按时间排序，显式关闭 concat 的默认排序，消除 Pandas4Warning
        df = pd.concat(
            [spx_ret.rename('s'), y10_chg.rename('y')],
            axis=1, sort=False
        ).dropna()
        if len(df) >= 5:
            recent_5 = df.tail(5)
            try:
                date_span = (pd.to_datetime(recent_5.index[-1]) - pd.to_datetime(recent_5.index[0])).days
            except Exception:
                date_span = 999
            if date_span <=7:
                corr5 = float(df.tail(5).corr().iloc[0,1])
                d6_conds.append(('股债5D>0.5', corr5 > 0.5, f'{corr5:.2f}'))
                d6 = sum(1 for c in d6_conds if c[1]) >=1
            else:
                d6_conds.append(('股债5D>0.5', False, f'跨度{date_span}天，数据不全，抑制触发'))
        else:
            d6_conds.append(('股债5D>0.5', False, f'数据仅{len(df)}条'))
    else:
        d6_status = "UNKNOWN"
    lines.append({
        'line': '防线6', 'name': 'CONTAGION',
        'triggered': d6, 'status':d6_status, 'conditions': d6_conds,
        'action': '传染确认，全面去杠杆'
    })

    # ============ 防线7：SYSTEMIC GMRE4.2-P0-FIX三态systemic_state ============
    d4_layer = next((l for l in lines if l['line'] == '防线4'), None)
    d5_layer = next((l for l in lines if l['line'] == '防线5'), None)
    d6_layer = next((l for l in lines if l['line'] == '防线6'), None)

    # 任意一条防线状态UNKNOWN，整体系统性状态UNKNOWN
    if (d4_layer is None or d4_layer.get("status","VALID")=="UNKNOWN"
        or d5_layer is None or d5_layer.get("status","VALID")=="UNKNOWN"
        or d6_layer is None or d6_layer.get("status","VALID")=="UNKNOWN"):
        d7 = False
        systemic_state = "UNKNOWN"
    else:
        d7 = bool(
            d4_layer and d4_layer['triggered'] and
            d5_layer and d5_layer['triggered'] and
            d6_layer and d6_layer['triggered']
        )
        systemic_state = "CONFIRMED" if d7 else "NOT_CONFIRMED"

    lines.append({
        'line': '防线7', 'name': 'SYSTEMIC',
        'triggered': d7, 'status':systemic_state,
        'conditions': [
            ('防线4 FUNDING', d4_layer['triggered'] if d4_layer else False, ''),
            ('防线5 CREDIT', d5_layer['triggered'] if d5_layer else False, ''),
            ('防线6 CONTAGION', d6_layer['triggered'] if d6_layer else False, ''),
        ],
        'action': '系统性危机，全面熔断'
    })

    triggered_count = sum(1 for l in lines if l['triggered'] and l['line'] != '防线7')

    result = {
        'asof': asof,
        'triggered_count': triggered_count,
        'systemic_confirmed': d7,
        'systemic_state': systemic_state, # GMRE4.2-P0-FIX输出三态给上层run_v4
        'lines': lines
    }

    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS defense_v4 (
            asof_date TEXT PRIMARY KEY,
            triggered_count INTEGER, systemic_confirmed INTEGER, systemic_state TEXT, detail TEXT
        )
    """)
    conn.execute("""
        INSERT OR REPLACE INTO defense_v4
        (asof_date, triggered_count, systemic_confirmed, systemic_state, detail)
        VALUES (?, ?, ?, ?, ?)
    """, (asof, triggered_count, int(d7), systemic_state, json.dumps(lines)))
    conn.commit()
    conn.close()

    print(f"  已突破防线: {triggered_count}/7")
    print(f"  系统性危机: {'🚨 是' if d7 else '🟢 否'} | state={systemic_state}\n")
    for l in lines:
        icon = '🚨' if l['triggered'] else '⏸️'
        print(f"  {icon} [{l['line']}] {l['name']} status={l.get('status','VALID')}")
        for c in l['conditions']:
            mark = '✓' if c[1] else '✗'
            print(f"        [{mark}] {c[0]}: {c[2]}")
    print(f"{'='*60}\n")

    return result


if __name__ == "__main__":
    asof = datetime.now().strftime('%Y-%m-%d')
    evaluate_v4(asof)