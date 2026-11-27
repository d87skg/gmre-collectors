"""engines_v3/stress_overlay_v2.py - S0-S10 压力层 GMRE4.2-P0-FIX
改动：
- 统一DB_PATH读取环境变量
- _load/_get_pct全部增加asof时间截断，修复回测未来数据泄漏
- RRP调用传入asof参数
- 每层增加status字段 VALID / UNKNOWN；区分triggered(布尔)和数据完备状态
- S9变量重命名：term_premium → yield_curve_30y_10y_spread，注释修正不是真实期限溢价
- S8 systemic_confirmed扩展三态 CONFIRMED / NOT_CONFIRMED / UNKNOWN
- 删除重复sqlite连接；INSERT OR REPLACE保留，后续run_v4统一迁移run_id方案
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
import numpy as np
import json
from datetime import datetime, date
import os

# GMRE4.2-P0-FIX: 统一环境变量，和defense_v4保持一致
DB_PATH = os.environ.get('GMRE_DB_PATH', 'data/macro.db')


def _load(conn, sid, limit=60, asof: Optional[str] = None):
    # GMRE4.2-P0-FIX: asof时间截断，禁止读取未来观测
    for date_col in ['timestamp', 'date']:
        try:
            extra_where = f" AND {date_col} <= ? " if asof is not None else ""
            params = [sid, asof, limit] if asof is not None else [sid, limit]
            q = (f"SELECT {date_col} AS dt, value FROM observations "
                 f"WHERE series_id=? {extra_where} ORDER BY {date_col} DESC LIMIT ?")
            df = pd.read_sql_query(q, conn, params=params)
            if not df.empty:
                df['dt'] = pd.to_datetime(df['dt'], errors='coerce')
                df = df[df['dt'] <= pd.to_datetime(asof)] if asof else df
                df = df.dropna(subset=['dt']).drop_duplicates(subset=['dt'], keep='first')
                return df.sort_values('dt').set_index('dt')['value'].astype(float)
        except Exception:
            continue
    return pd.Series(dtype=float)


def _get_pct(conn, sid, asof: Optional[str] = None):
    # GMRE4.2-P0-FIX: percentile必须取<=asof的历史记录
    try:
        extra_where = " AND as_of_date <= ? " if asof else ""
        params = [sid, asof] if asof else [sid]
        q = f"SELECT pct_5y FROM series_percentile WHERE series_id=? {extra_where} ORDER BY as_of_date DESC LIMIT 1"
        df = pd.read_sql_query(q, conn, params=params)
        if not df.empty and not pd.isna(df.iloc[0]['pct_5y']):
            return float(df.iloc[0]['pct_5y'])
    except Exception:
        pass
    return None


def evaluate_stress(asof: str) -> dict:
    conn = sqlite3.connect(DB_PATH)
    try:
        y10 = _load(conn, 'YC10Y', 60, asof=asof)
        y30 = _load(conn, 'YC30Y', 60, asof=asof)
        wti = _load(conn, 'WTI_OIL', 60, asof=asof)
        ppi = _load(conn, 'PPI', 60, asof=asof)
        cpi = _load(conn, 'CPIAUCSL', 60, asof=asof)
        usdjpy = _load(conn, 'USD_JPY', 60, asof=asof)
        vix = _load(conn, 'VIX', 60, asof=asof)
        hyg = _load(conn, 'HY_SPREAD', 60, asof=asof)
        reserve = _load(conn, 'RESERVE_BALANCE', 60, asof=asof)
        sofr = _load(conn, 'SOFR', 60, asof=asof)
        effr = _load(conn, 'EFFR', 60, asof=asof)
        rrp = _load(conn, 'RRP_BALANCE', 60, asof=asof)
        claims = _load(conn, 'JOBLESS_CLAIMS', 60, asof=asof)
        spx = _load(conn, 'SP500', 90, asof=asof)
        move = _load(conn, 'MOVE', 30, asof=asof)
    finally:
        conn.close()

    layers = []
    systemic_state = "NOT_CONFIRMED" # GMRE4.2-P0-FIX: CONFIRMED/NOT_CONFIRMED/UNKNOWN

    # S1 RATES_STRESS
    s1_conditions = []
    s1_status = "VALID"
    if len(y10) >= 5:
        y10_now = float(y10.iloc[-1])
        y10_5d_chg = float(y10.iloc[-1] - y10.iloc[-min(5, len(y10))])
        s1_conditions.append(('10Y>5%', y10_now > 5.00, f'{y10_now:.3f}%'))
        s1_conditions.append(('10Y 5D>+15bp', y10_5d_chg > 0.15, f'+{y10_5d_chg*100:.1f}bp'))
    else:
        s1_status = "UNKNOWN"
    s1_triggered = all(c[1] for c in s1_conditions) if s1_conditions else False
    layers.append({'layer': 'S1', 'name': 'RATES_STRESS', 'triggered': s1_triggered, 'status':s1_status,
        'conditions': [{'name': c[0], 'met': c[1], 'value': c[2]} for c in s1_conditions],
        'description': '利率冲击：10Y突破5% + 速度确认'})

    # S2 STAGFLATION_STRESS
    s2_conditions = []
    s2_status = "VALID"
    if len(wti) >= 5:
        s2_conditions.append(('WTI>$105', float(wti.iloc[-1]) > 105, f'${float(wti.iloc[-1]):.1f}'))
    else:
        s2_status = "UNKNOWN"
    if len(ppi) >= 2:
        ppi_mom = (float(ppi.iloc[-1]) - float(ppi.iloc[-2])) / float(ppi.iloc[-2]) if float(ppi.iloc[-2]) else 0
        s2_conditions.append(('PPI MoM>0.4%', ppi_mom > 0.004, f'{ppi_mom*100:.2f}%'))
    else:
        s2_status = "UNKNOWN"
    s2_triggered = sum(1 for c in s2_conditions if c[1]) >= 2
    layers.append({'layer': 'S2', 'name': 'STAGFLATION_STRESS', 'triggered': s2_triggered, 'status':s2_status,
        'conditions': [{'name': c[0], 'met': c[1], 'value': c[2]} for c in s2_conditions],
        'description': f'滞胀压力 ({sum(1 for c in s2_conditions if c[1])}/{len(s2_conditions)}项)'})

    # S3 CARRY_STRESS
    s3_conditions = []
    s3_status = "VALID"
    if len(usdjpy) >= 21:
        usdjpy_now = float(usdjpy.iloc[-1])
        usdjpy_5d_ago = float(usdjpy.iloc[-min(5, len(usdjpy))])
        usdjpy_5d_chg = (usdjpy_now - usdjpy_5d_ago) / usdjpy_5d_ago if usdjpy_5d_ago else 0
        usdjpy_vol = float(usdjpy.pct_change().tail(20).std() * (252 ** 0.5))
        s3_conditions.append(('USDJPY 5D<-3%', usdjpy_5d_chg < -0.03, f'{usdjpy_5d_chg*100:.2f}%'))
        s3_conditions.append(('JPY vol>10%', usdjpy_vol > 0.10, f'{usdjpy_vol*100:.1f}%'))
    else:
        s3_status = "UNKNOWN"
    s3_triggered = sum(1 for c in s3_conditions if c[1]) >= 2
    layers.append({'layer': 'S3', 'name': 'CARRY_STRESS', 'triggered': s3_triggered, 'status':s3_status,
        'conditions': [{'name': c[0], 'met': c[1], 'value': c[2]} for c in s3_conditions],
        'description': f'日元套利压力 ({sum(1 for c in s3_conditions if c[1])}/{len(s3_conditions)}项)'})

    # S4 LIQUIDITY_BUFFER_DEPLETION
    s4_conditions = []
    s4_status = "VALID"
    try:
        asof_date = date.fromisoformat(asof)
        # GMRE4.2-P0-FIX 传入asof用于历史回测
        _g4 = run_rrp_guard(verbose=False, asof=asof_date)
        if _g4.downstream_action == DownstreamAction.PROCEED and _g4.primary_value is not None:
            _rrp_used = float(_g4.primary_value)
            _rrp_src = _g4.primary_source
            s4_conditions.append((f'RRP<50B ({_rrp_src})', _rrp_used < 50, f'{_rrp_used:.2f}B'))
            s4_triggered = sum(1 for c in s4_conditions if c[1]) >= 1
        elif _g4.downstream_action == DownstreamAction.OBSERVE:
            s4_conditions.append(('RRP_OBSERVE', False, _g4.status.value))
            s4_triggered = False
        else:
            s4_conditions.append(('RRP_DATA_UNAVAILABLE', False, _g4.status.value))
            s4_triggered = False
            s4_status = "UNKNOWN"
    except Exception as _e:
        s4_conditions.append(('RRP_GUARD_ERROR', False, str(_e)))
        s4_triggered = False
        s4_status = "UNKNOWN"
    layers.append({'layer': 'S4', 'name': 'LIQUIDITY_BUFFER_DEPLETION', 'triggered': s4_triggered, 'status':s4_status,
        'conditions': [{'name': c[0], 'met': c[1], 'value': c[2]} for c in s4_conditions],
        'description': '流动性缓冲垫耗尽（非危机，仅缓冲消失）'})

    # S5 FUNDING_STRESS
    s5_conditions = []
    s5_status = "VALID"
    if len(sofr) >= 5 and len(effr) >= 5:
        sofr_now = float(sofr.ffill().iloc[-1])
        effr_now = float(effr.ffill().iloc[-1])
        spread_bp = (sofr_now - effr_now) * 100
        s5_conditions.append(('SOFR-EFFR>+3bp', spread_bp > 3, f'{spread_bp:.2f}bp'))
    else:
        s5_status = "UNKNOWN"
    if len(reserve) >= 5:
        r_now = float(reserve.iloc[-1])
        r_4w = float(reserve.iloc[-min(4, len(reserve))])
        r_chg = (r_now - r_4w) / r_4w if r_4w else 0
        s5_conditions.append(('Reserves 4W下降', r_chg < 0, f'{r_chg*100:.2f}%'))
    else:
        s5_status = "UNKNOWN"
    if len(vix) >= 20:
        vix_vol = float(vix.pct_change().tail(20).std())
        s5_conditions.append(('VIX Dispersion>2%', vix_vol > 0.02, f'{vix_vol*100:.2f}%'))
    else:
        s5_status = "UNKNOWN"
    s5_triggered = sum(1 for c in s5_conditions if c[1]) >= 2
    layers.append({'layer': 'S5', 'name': 'FUNDING_STRESS', 'triggered': s5_triggered, 'status':s5_status,
        'conditions': [{'name': c[0], 'met': c[1], 'value': c[2]} for c in s5_conditions],
        'description': f'融资压力 ({sum(1 for c in s5_conditions if c[1])}/{len(s5_conditions)}项，需≥2)'})

    # S6 CREDIT_STRESS
    s6_conditions = []
    s6_status = "VALID"
    if len(hyg) >= 20:
        hyg_now = float(hyg.iloc[-1])
        hyg_20d_ago = float(hyg.iloc[-min(20, len(hyg))])
        hyg_20d_chg = (hyg_now - hyg_20d_ago) / hyg_20d_ago if hyg_20d_ago else 0
        s6_conditions.append(('HY 20D走阔>10%', hyg_20d_chg > 0.10, f'{hyg_20d_chg*100:.2f}%'))
        s6_conditions.append(('HY>3.5', hyg_now > 3.5, f'{hyg_now:.2f}%'))
    else:
        s6_status = "UNKNOWN"
    s6_triggered = sum(1 for c in s6_conditions if c[1]) >= 1
    layers.append({'layer': 'S6', 'name': 'CREDIT_STRESS', 'triggered': s6_triggered, 'status':s6_status,
        'conditions': [{'name': c[0], 'met': c[1], 'value': c[2]} for c in s6_conditions],
        'description': f'信用压力 ({sum(1 for c in s6_conditions if c[1])}/{len(s6_conditions)}项)'})

    # S7 CONTAGION（带数据完备性校验）
    s7_conditions = []
    s7_status = "VALID"
    if len(spx) >= 30 and len(y10) >= 30:
        spx_ret = spx.pct_change().dropna()
        y10_chg_series = y10.diff().dropna()
        df_s7 = pd.concat([spx_ret.rename('s'), y10_chg_series.rename('y')], axis=1, sort=True).dropna()
        if len(df_s7) >= 5:
            recent_5 = df_s7.tail(5)
            try:
                date_span = (pd.to_datetime(recent_5.index[-1]) - pd.to_datetime(recent_5.index[0])).days
            except Exception:
                date_span = 999
            if date_span <= 7:
                corr_5d = float(recent_5.corr().iloc[0, 1])
                s7_conditions.append(('股债5D相关性>0.5', corr_5d > 0.5, f'{corr_5d:.2f}'))
            else:
                corr_5d = float(recent_5.corr().iloc[0, 1])
                s7_conditions.append(('股债5D相关性>0.5', False, f'{corr_5d:.2f} (跨度{date_span}天，数据不全，抑制触发)'))
        else:
            s7_conditions.append(('股债5D相关性>0.5', False, f'数据仅{len(df_s7)}条'))
    else:
        s7_status = "UNKNOWN"
    s7_triggered = all(c[1] for c in s7_conditions) if s7_conditions else False
    layers.append({'layer': 'S7', 'name': 'CONTAGION', 'triggered': s7_triggered, 'status':s7_status,
        'conditions': [{'name': c[0], 'met': c[1], 'value': c[2]} for c in s7_conditions],
        'description': '传染：跨资产相关性坍塌（带数据完备性校验）'})

    # S8 SYSTEMIC_CRISIS（需S5+S6+S7同时共振）
    s5_layer = next((l for l in layers if l['layer'] == 'S5'), None)
    s6_layer = next((l for l in layers if l['layer'] == 'S6'), None)
    s7_layer = next((l for l in layers if l['layer'] == 'S7'), None)
    # GMRE4.2-P0-FIX：只要任意一层状态UNKNOWN，整体系统性状态UNKNOWN
    if (s5_layer is None or s5_layer['status']=="UNKNOWN"
        or s6_layer is None or s6_layer['status']=="UNKNOWN"
        or s7_layer is None or s7_layer['status']=="UNKNOWN"):
        s8_triggered = False
        systemic_state = "UNKNOWN"
    else:
        s8_triggered = (
            (s5_layer and s5_layer['triggered']) and
            (s6_layer and s6_layer['triggered']) and
            (s7_layer and s7_layer['triggered'])
        )
        systemic_state = "CONFIRMED" if s8_triggered else "NOT_CONFIRMED"

    layers.append({'layer': 'S8', 'name': 'SYSTEMIC_CRISIS', 'triggered': s8_triggered, 'status':systemic_state,
        'conditions': [
            {'name': 'S5 FUNDING', 'met': s5_layer['triggered'] if s5_layer else False, 'value': ''},
            {'name': 'S6 CREDIT', 'met': s6_layer['triggered'] if s6_layer else False, 'value': ''},
            {'name': 'S7 CONTAGION', 'met': s7_layer['triggered'] if s7_layer else False, 'value': ''},
        ],
        'description': '系统性危机：S5+S6+S7同时共振'})

    # 🆕 S9 TREASURY_LIQUIDITY_CRISIS GMRE4.2-P0-FIX:变量重命名，注释修正不是真实term premium
    s9_conditions = []
    s9_status = "VALID"
    if len(y30) >= 1 and len(y10) >= 1:
        yield_curve_30y_10y_spread = float(y30.iloc[-1]) - float(y10.iloc[-1])
        s9_conditions.append(('30Y-10Y>50bp', yield_curve_30y_10y_spread > 0.5, f'{yield_curve_30y_10y_spread*100:.1f}bp'))
    else:
        s9_status = "UNKNOWN"
    if len(move) >= 1:
        move_now = float(move.iloc[-1])
        s9_conditions.append(('MOVE>120', move_now > 120, f'{move_now:.1f}'))
    else:
        s9_status = "UNKNOWN"
    s9_triggered = sum(1 for c in s9_conditions if c[1]) >= 2
    layers.append({'layer': 'S9', 'name': 'TREASURY_LIQUIDITY_CRISIS', 'triggered': s9_triggered, 'status':s9_status,
        'conditions': [{'name': c[0], 'met': c[1], 'value': c[2]} for c in s9_conditions],
        'description': '美债流动性故障：30Y-10Y收益率利差飙升 + 债市波动率极端（注意：不是严格期限溢价）'})

    # 🆕 S10 USD_CREDIT_DEGRADATION
    s10_conditions = []
    s10_status = "VALID"
    try:
        conn2 = sqlite3.connect(DB_PATH)
        try:
            dxy_pct = _get_pct(conn2, 'DXY_PROXY', asof=asof)
            gold_pct = _get_pct(conn2, 'GOLD_PRICE', asof=asof)
            y10_pct = _get_pct(conn2, 'US_10Y', asof=asof)
        finally:
            conn2.close()
        if dxy_pct is not None:
            s10_conditions.append(('DXY 5y<10%', dxy_pct < 10, f'{dxy_pct:.1f}%'))
        else:
            s10_status = "UNKNOWN"
        if gold_pct is not None:
            s10_conditions.append(('Gold 5y>80%', gold_pct > 80, f'{gold_pct:.1f}%'))
        else:
            s10_status = "UNKNOWN"
        if y10_pct is not None:
            s10_conditions.append(('10Y 5y>90%', y10_pct > 90, f'{y10_pct:.1f}%'))
        else:
            s10_status = "UNKNOWN"
    except Exception:
        s10_status = "UNKNOWN"
    s10_triggered = sum(1 for c in s10_conditions if c[1]) >= 2
    layers.append({'layer': 'S10', 'name': 'USD_CREDIT_DEGRADATION_WARNING', 'triggered': s10_triggered, 'status':s10_status,
        'conditions': [{'name': c[0], 'met': c[1], 'value': c[2]} for c in s10_conditions],
        'description': '美元信用结构性预警：DXY低位 + 金价重估 + 美债承压，仅为预警信号'})

    # 汇总（S1-S10，不含 S8）
    triggered = [l for l in layers if l['triggered'] and l['layer'] not in ['S8']]
    overall = 'S0 NORMAL' if not triggered else ' + '.join([l['name'] for l in triggered])

    result = {
        'asof': asof,
        'overall': overall,
        'triggered_count': len(triggered),
        'systemic_confirmed': s8_triggered,
        'systemic_state': systemic_state, # GMRE4.2-P0-FIX三态输出给上层run_v4
        'layers': layers
    }

    conn = sqlite3.connect(DB_PATH)
    conn.execute("""CREATE TABLE IF NOT EXISTS stress_overlay_v2 (
        asof_date TEXT PRIMARY KEY, overall TEXT, triggered_count INTEGER,
        systemic_confirmed INTEGER, systemic_state TEXT, detail TEXT)""")
    conn.execute("""INSERT OR REPLACE INTO stress_overlay_v2
        (asof_date, overall, triggered_count, systemic_confirmed, systemic_state, detail)
        VALUES (?, ?, ?, ?, ?, ?)""",
        (asof, overall, len(triggered), int(s8_triggered), systemic_state, json.dumps(layers)))
    conn.commit()
    conn.close()
    return result


if __name__ == "__main__":
    asof = datetime.now().strftime('%Y-%m-%d')
    result = evaluate_stress(asof)
    print(f"\n{'='*60}")
    print(f"  Stress Overlay V2 (S0-S10) - {asof}")
    print(f"{'='*60}")
    print(f"  当前状态: {result['overall']}")
    print(f"  已触发层数: {result['triggered_count']}/9")
    print(f"  系统性危机确认: {'🚨 是' if result['systemic_confirmed'] else '🟢 否'} | state={result['systemic_state']}\n")
    for l in result['layers']:
        icon = '🚨' if l['triggered'] else '⏸️'
        print(f"  {icon} [{l['layer']}] {l['name']} status={l.get('status','VALID')}")
        print(f"      {l['description']}")
        for c in l['conditions']:
            mark = '✓' if c['met'] else '✗'
            print(f"        [{mark}] {c['name']}: {c['value']}")
    print(f"{'='*60}\n")
