# -*- coding: utf-8 -*-
"""engines_v2/engine_liq.py - 全球流动性引擎（净流动性增强版·终极修复版）"""
import sys, os
import sqlite3
import pandas as pd
import numpy as np
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from engines_v2.base_engine import (
    pca_reduce, classify_direction, save_engine_result, create_pit_table_if_missing
)

ENGINE_ID = 'LIQ'
DB_PATH = os.environ.get('GMRE_DB_PATH', 'data/macro.db')

from core import data_proxy   # 唯一取数入口

# 任一序列最新观测距 asof 超过该天数，整块判 stale（数据盲区，不许硬算）
ASOF_MAX_LAG = 15


def _load_single(conn, series_id, lookback=200, asof=None):
    s = data_proxy.load_for_engine(conn, series_id, lookback, as_index='str', asof=asof)
    if s is not None and not s.empty:
        idx = pd.to_datetime(s.index, errors='coerce')
        keep = pd.notna(idx)
        s = s[keep]
        if s.empty:
            return s
        s.index = idx[keep].strftime('%Y-%m-%d')
        s.name = series_id
    return s


def _safe(asof, error):
    """统一出口：数据不可用时 z=0 + NEUTRAL，并写一条带 error 的 latents 记录。"""
    result = {'engine_id': ENGINE_ID, 'z_score': 0.0, 'direction': 'NEUTRAL',
              'loadings': {}, 'raw': {}, 'error': error}
    save_engine_result(asof, ENGINE_ID, 0.0, 'NEUTRAL', {}, {})
    return result


def compute_engine(asof: str) -> dict:
    create_pit_table_if_missing()

    conn = sqlite3.connect(DB_PATH)
    try:
        # 全部带 asof 截断：回测时只能看到当日及以前的数据，禁止未来泄漏
        walcl = _load_single(conn, 'FED_WALCL', 200, asof)
        tga   = _load_single(conn, 'TGA_BALANCE', 200, asof)
        rrp   = _load_single(conn, 'RRP_BALANCE', 200, asof)
        dxy   = _load_single(conn, 'DXY_PROXY', 200, asof)
    finally:
        conn.close()

    series = {'FED_WALCL': walcl, 'TGA_BALANCE': tga,
              'RRP_BALANCE': rrp, 'DXY_PROXY': dxy}

    for name, s in series.items():
        if s is None or s.empty or len(s) < 5:
            return _safe(asof, 'insufficient_data')

    asof_date = pd.to_datetime(asof, errors='coerce')
    if pd.isna(asof_date):
        return _safe(asof, 'invalid_asof')

    # 逐序列新鲜度：FED_WALCL 是周频（周三），TGA/RRP/DXY 是日频。
    # 旧逻辑用四序列 inner-join 取"共同日期"，只要有一个序列缺一天（TGA 缺 11-18 这类），
    # 交集就被推回上一周，asof 一往前走立刻 stale，引擎长期返回 z=0、被概率引擎算作缺失。
    # 现在每个序列各自判断滞后，再统一日度日历前向填充。
    for name, s in series.items():
        lag = (asof_date - pd.to_datetime(s.index[-1])).days
        if lag > ASOF_MAX_LAG:
            print(f'  [LIQ] {name} 最新观测 {s.index[-1]}，距 asof 滞后 {lag} 天 '
                  f'> {ASOF_MAX_LAG} 天窗口')
            return _safe(asof, 'stale_cross_section')

    if asof_date < pd.to_datetime(min(s.index[0] for s in series.values())):
        return _safe(asof, 'insufficient_data')

    # 统一日度日历 + 前向填充：四个序列都是"存量"指标，as-of 日看到的就是各自最新值
    raw_frame = pd.DataFrame(series).sort_index()
    calendar = pd.date_range(start=raw_frame.index[0], end=asof_date, freq='D').strftime('%Y-%m-%d')
    df = raw_frame.reindex(calendar).ffill()

    df['FED_WALCL_B']   = df['FED_WALCL'] / 1000.0
    df['TGA_BALANCE_B'] = df['TGA_BALANCE'] / 1000.0
    df['RRP_BALANCE_B'] = df['RRP_BALANCE']
    df['NET_LIQ'] = df['FED_WALCL_B'] - df['TGA_BALANCE_B'] - df['RRP_BALANCE_B']

    z_input = df[['NET_LIQ', 'DXY_PROXY']].dropna()

    if len(z_input) < 20:
        return _safe(asof, 'insufficient_data')

    z, loadings = pca_reduce(z_input, sign_anchor_col='DXY_PROXY', sign_expected=1.0)
    direction = classify_direction(z, pos_label='TIGHTENING', neg_label='EASING')

    raw = {
        'NET_LIQ_十亿': round(float(df['NET_LIQ'].iloc[-1]), 2),
        'WALCL_十亿': round(float(df['FED_WALCL_B'].iloc[-1]), 2),
        'TGA_十亿': round(float(df['TGA_BALANCE_B'].iloc[-1]), 2),
        'RRP_十亿': round(float(df['RRP_BALANCE_B'].iloc[-1]), 2),
        'DXY': round(float(df['DXY_PROXY'].iloc[-1]), 4),
        'Aligned_Date': df.index[-1],
        'NET_LIQ_5d_change': round(float(df['NET_LIQ'].iloc[-1] - df['NET_LIQ'].iloc[-6]), 2) if len(df) >= 6 else 0,
        'NET_LIQ_20d_change': round(float(df['NET_LIQ'].iloc[-1] - df['NET_LIQ'].iloc[-21]), 2) if len(df) >= 21 else 0,
        'source_latest': {k: s.index[-1] for k, s in series.items()},
    }
    save_engine_result(asof, ENGINE_ID, z, direction, loadings, raw)

    return {'engine_id': ENGINE_ID, 'z_score': z, 'direction': direction,
            'loadings': loadings, 'raw': raw}
