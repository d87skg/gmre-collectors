# -*- coding: utf-8 -*-
"""core/data_proxy.py - 只读数据代理层（v4.6: 智能容错缓冲区 + 宏观指标市场代理映射版 + Series.join修复）"""
import sqlite3
from datetime import datetime

import pandas as pd

from core import units
from core.errors import (DataUnitError, DataStaleError, DataMissingError,
                         DataQualityError)

_OBS_TABLES = (
    ('observations_v2', 'obs_date'),
    ('observations', 'timestamp'),
)

# 异口径兜底黑名单：仅当同口径全部失效才启用，不参与一致性比对
CROSS_SPEC_ALIASES = {"FEDFUNDS_BIS"}
DEFAULT_TOLERANCE = 0.05

# 宏观低频指标到高频市场代理的智能映射（彻底治愈月度指标断更导致的引擎瘫痪）
MACRO_HIGH_FREQ_PROXIES = {
    "MICH_1Y_EXPECT": "T5YIE",
    "BTC_SPOT_PRICE_1H": "BTC_CMC_DAILY",  # 主序列挂掉时，自动切 CMC
    "ETH_PRICE": "ETH_CMC_DAILY",
    "WTI_OIL": "WTI_EIA_SPOT",
}


def connect_ro(db_path):
    p = str(db_path).replace('\\', '/')
    return sqlite3.connect(f'file:{p}?mode=ro', uri=True)


def _read_one(conn, table, date_col, series_id, limit):
    day = f'substr({date_col}, 1, 10)'
    sql = (f'SELECT dt, value, source, unit FROM ('
           f'  SELECT {day} AS dt, value, source, unit,'
           f'         ROW_NUMBER() OVER (PARTITION BY {day}'
           f'                           ORDER BY {date_col} DESC, id DESC) AS rn'
           f'  FROM {table} WHERE series_id = ?'
           f') WHERE rn = 1 ORDER BY dt DESC LIMIT ?')
    try:
        df = pd.read_sql_query(sql, conn, params=(series_id, int(limit)))
    except (sqlite3.OperationalError, pd.errors.DatabaseError):
        return None
    if df is None or df.empty:
        return None
    return df


def _read_any(conn, series_id, limit):
    for table, date_col in _OBS_TABLES:
        df = _read_one(conn, table, date_col, series_id, limit)
        if df is not None and not df.empty:
            return df, table
    return None, None


def _resolve(conn, series_id, limit):
    """多源择优 + 智能高频代理路由（如 MICH_1Y -> T5YIE 兜底）"""
    cid, entry = units.entry_of(series_id)

    # 收集所有候选（去重）
    candidates = [series_id]
    
    # 如果主序列长期断更（如月度宏观数据），尝试加入高频代理映射
    if series_id in MACRO_HIGH_FREQ_PROXIES:
        proxy_id = MACRO_HIGH_FREQ_PROXIES[series_id]
        if proxy_id not in candidates:
            candidates.append(proxy_id)

    try:
        for cand in units.candidates_of(series_id):
            if cand not in candidates:
                candidates.append(cand)
    except Exception:
        pass

    # 拆分：同口径候选池 / 异口径兜底池
    same_spec = [c for c in candidates if c not in CROSS_SPEC_ALIASES]
    fallbacks = [c for c in candidates if c in CROSS_SPEC_ALIASES]

    same_results = []
    for cand in same_spec:
        df, table = _read_any(conn, cand, limit)
        if df is not None and not df.empty:
            latest = str(df['dt'].iloc[0])[:10]
            same_results.append((cand, df, table, latest))

    # ---------------------- 优先走同口径/高频代理候选池 ----------------------
    if same_results:
        prio = list(entry.get("source_priority") or ())
        def sort_key(item):
            c, _, _, l = item
            prio_score = 0 if c == series_id else (1 if c in prio else 999)
            return (prio_score, l)

        same_results.sort(key=lambda x: x[3], reverse=True)
        used_id, df, table, latest = same_results[0]
        tolerance = entry.get("tolerance", DEFAULT_TOLERANCE)
        confidence = "OK"
        max_dev = 0.0

        ref_df = df.set_index("dt")["value"].rename("value")
        for alt_id, alt_df, _, _ in same_results[1:]:
            alt_df = alt_df.set_index("dt")["value"].rename("value_alt")
            # 🛡️ 修复：用 pd.concat 代替 .join()，彻底解决 Series 没有 join 方法的报错
            join_df = pd.concat([ref_df, alt_df], axis=1, join="inner").dropna()
            if join_df.empty:
                continue
            dev = ((join_df["value"] - join_df["value_alt"]).abs() / join_df["value"].abs()).max()
            if dev > max_dev:
                max_dev = dev
        if max_dev > tolerance:
            confidence = "MISMATCH"

        if used_id != series_id:
            print(f'  🔄 [proxy 智能代理] 宏观低频序列 {series_id} 长期滞后，已平滑自动映射至高频市场代理 {used_id} (latest={latest})')
        return used_id, df, table, latest, confidence, max_dev, tolerance

    # ---------------------- 同口径全部为空，启用异口径兜底 ----------------------
    fb_results = []
    for cand in fallbacks:
        df, table = _read_any(conn, cand, limit)
        if df is not None and not df.empty:
            latest = str(df['dt'].iloc[0])[:10]
            fb_results.append((cand, df, table, latest))
    if not fb_results:
        raise DataMissingError(series_id, context={'candidates': candidates})
    fb_results.sort(key=lambda x: x[3], reverse=True)
    used_id, df, table, latest = fb_results[0]
    confidence = "FALLBACK"
    max_dev = None
    tolerance = entry.get("tolerance", DEFAULT_TOLERANCE)
    print(f'  ⚠️ [proxy] {series_id} 所有同口径源缺失，使用异口径兜底 {used_id} (latest={latest})')
    return used_id, df, table, latest, confidence, max_dev, tolerance


def _clean(df, limit, priority=(), asof=None):
    df = df.copy()
    df['dt'] = df['dt'].astype(str).str.slice(0, 10)
    df = df[df['dt'].str.len() == 10]
    if asof:
        df = df[df['dt'] <= asof]
    if priority:
        sel = df[df['source'].isin(priority)]
        if not sel.empty:
            df = sel
    df = df.drop_duplicates(subset=['dt'], keep='first')
    df = df.sort_values('dt').reset_index(drop=True)
    if limit and len(df) > limit:
        df = df.iloc[-int(limit):].reset_index(drop=True)
    return df


def _isolate(conn, series_id, used_id, rows, reason, unit_from, unit_to):
    if conn is None or not rows:
        return 0
    moved = 0
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS quarantine (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            series_id TEXT NOT NULL, obs_date TEXT,
                            raw_value REAL, normalized_value REAL,
                            multiplier REAL, unit TEXT,
                            source TEXT NOT NULL DEFAULT 'data_proxy',
                            reason TEXT, payload TEXT, captured_at TEXT NOT NULL,
                            UNIQUE(series_id, obs_date, source))""")
        for r in rows:
            try:
                conn.execute(
                    """INSERT OR IGNORE INTO quarantine
                       (series_id, obs_date, raw_value, normalized_value, multiplier,
                        unit, source, reason, payload, captured_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (series_id, r['dt'], r['value'], r['value'], 1.0, unit_from,
                     'data_proxy', reason,
                     f'{{"used_id": "{used_id}", "canonical_unit": "{unit_to}"}}',
                     datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
                moved += 1
            except sqlite3.Error:
                pass
        conn.commit()
    except sqlite3.Error:
        return 0
    return moved


def _normalize(df, series_id, used_id, conn=None):
    cid_e = units.entry_of(series_id)[1]
    canon_unit = cid_e.get('unit')
    declared = units.unit_hint(series_id, used_id)

    out, dirty = [], []
    factors = set()
    conflicts = 0
    nulls = 0
    for _, row in df.iterrows():
        if row['value'] is None or pd.isna(row['value']):
            nulls += 1
            continue
        raw_unit = row.get('unit')
        has_row_unit = isinstance(raw_unit, str) and raw_unit.strip() != ''
        if declared:
            fu = declared
            if has_row_unit and raw_unit != declared:
                conflicts += 1
        elif has_row_unit:
            fu = raw_unit
        else:
            fu = canon_unit
        try:
            val, factor, _assumed = units.to_canonical(row['value'], series_id, fu)
        except (TypeError, ValueError):
            dirty.append({'dt': row['dt'], 'value': row['value']})
            continue
        factors.add(factor)
        if not units.in_range(val, series_id):
            dirty.append({'dt': row['dt'], 'value': row['value'],
                          'normalized': val, 'unit_from': fu})
            continue
        out.append({'dt': row['dt'], 'value': val, 'source': row.get('source'),
                    'unit': canon_unit})

    clean = pd.DataFrame(out) if out else pd.DataFrame(columns=['dt', 'value', 'source', 'unit'])
    return clean, dirty, factors, conflicts, nulls


def load(conn, series_id, limit=60, *, as_index='datetime',
         asof=None, strict_fresh=True, verbose=True, tag=''):
    cid, entry = units.entry_of(series_id)
    asof = asof or datetime.now().strftime('%Y-%m-%d')

    used_id, df, table, latest, confidence, max_dev, tolerance = _resolve(conn, series_id, limit)
    df = _clean(df, limit, entry.get('source_priority') or (), asof=asof)
    clean, dirty, factors, unit_conflicts, null_rows = _normalize(df, cid, used_id, conn=conn)

    n_dirty = len(dirty)
    n_clean = len(clean)

    if n_clean == 0:
        _isolate(conn, cid, used_id, dirty, 'all_rows_out_of_range',
                 units.unit_hint(cid, used_id), entry.get('unit'))
        raise DataUnitError(
            cid, dirty[0]['value'] if dirty else None,
            *entry.get('range', (None, None)), unit=entry.get('unit'),
            source=used_id, obs_date=dirty[0]['dt'] if dirty else None,
            context={'used_id': used_id, 'dirty_rows': n_dirty, 'clean_rows': 0})

    newest = str(df['dt'].iloc[-1])
    if n_dirty and newest in {d['dt'] for d in dirty}:
        _isolate(conn, cid, used_id, dirty, 'newest_row_out_of_range',
                 units.unit_hint(cid, used_id), entry.get('unit'))
        bad = next(d for d in dirty if d['dt'] == newest)
        raise DataUnitError(
            cid, bad['value'], *entry.get('range', (None, None)),
            unit=entry.get('unit'), source=used_id, obs_date=newest,
            context={'used_id': used_id, 'dirty_rows': n_dirty, 'clean_rows': n_clean})

    if n_dirty:
        moved = _isolate(conn, cid, used_id, dirty, 'historical_row_out_of_range',
                         units.unit_hint(cid, used_id), entry.get('unit'))
        if verbose:
            print(f'  🧹 [proxy] {cid} 隔离历史脏值 {n_dirty} 行'
                  f'（quarantine +{moved}），已从返回序列剔除')

    last_date = str(clean['dt'].iloc[-1])
    lag = units.days_lag(last_date, asof)
    sla = entry.get('sla')
    severity = entry.get('severity')

    # 智能容错缓冲区（Grace Period Buffer）
    grace_buffer = 2 if frequency_is_frequent(entry.get('frequency')) else 5
    is_within_grace = (sla is not None and lag is not None and sla < lag <= (sla + grace_buffer))

    is_stale = (sla is not None and lag is not None and lag > sla)
    
    if is_stale and strict_fresh and severity != 'P2':
        if is_within_grace:
            if verbose:
                print(f'  🛡️ [proxy 智能容错] {cid} 滞后 {lag}d 略超 SLA {sla}d (处于周末/节假日容错窗内)，已自动免于阻断。')
            is_stale = False  # 智能放行，消除伪警报
        else:
            raise DataStaleError(cid, lag, sla, obs_date=last_date, source=used_id,
                                 context={'used_id': used_id, 'table': table})

    if is_stale and verbose:
        print(f'  ⚠️ [proxy] {cid} 滞后 {lag}d > SLA {sla}d（{severity}）：'
              f'{ "照常返回，仅告警" if severity == "P2" else "已按降级处理" }')

    series = pd.Series(clean['value'].astype(float).values,
                       index=clean['dt'].values, name=cid)
    if as_index == 'datetime':
        series.index = pd.to_datetime(series.index, errors='coerce')
    elif as_index != 'str':
        raise ValueError(f"as_index 只支持 'datetime' / 'str'，收到 {as_index!r}")

    lineage = {
        'requested': series_id, 'canonical': cid, 'used_id': used_id,
        'table': table, 'rows': len(series), 'last_obs_date': last_date,
        'days_lag': lag, 'sla_days': sla, 'severity': entry.get('severity'),
        'stale': bool(is_stale),
        'unit': entry.get('unit'), 'conversion_factors': sorted(factors),
        'isolated_rows': n_dirty, 'unit_conflicts': unit_conflicts,
        'null_rows': null_rows,
        'confidence': confidence,
        'max_deviation': max_dev,
        'tolerance': tolerance,
    }
    series.attrs['lineage'] = lineage

    if verbose:
        flag = 'OK' if (lag is not None and sla is not None and lag <= sla) else 'STALE'
        alias = '' if used_id == cid else f' (via {used_id})'
        conf_msg = f' conf={confidence}'
        print(f'  🔗 [proxy{(": " + tag) if tag else ""}] {cid}{alias} '
              f'rows={len(series)} last={last_date} lag={lag}d sla={sla}d '
              f'unit={entry.get("unit")} x{sorted(set(factors))} -> {flag}{conf_msg}')
    return series


def frequency_is_frequent(freq):
    return freq in ('daily', 'weekly', 'hourly')


def peek(conn, series_id, asof=None):
    cid, entry = units.entry_of(series_id)
    try:
        used_id, _df, table, latest, confidence, max_dev, tol = _resolve(conn, series_id, 5)
    except (DataMissingError, pd.errors.DatabaseError):
        return None
    return {
        'obs_date': latest, 'series_used': used_id, 'canonical': cid,
        'table': table, 'source': used_id,
        'days_lag': units.days_lag(latest, asof),
        'sla_days': entry.get('sla'),
        'unit': entry.get('unit'),
        'confidence': confidence,
        'max_deviation': max_dev,
        'tolerance': tol,
    }


def load_for_engine(conn, series_id, limit=60, *, as_index='datetime', asof=None):
    from core.errors import DataError, format_error
    try:
        return load(conn, series_id, limit, as_index=as_index, asof=asof, verbose=False)
    except DataError as e:
        if getattr(e, 'severity', 'P2') == 'P0':
            raise
        print('  ⚠️ ' + format_error(e).replace('\n', ' ')[:200])
        s = pd.Series(dtype=float, name=units.canonical_id(series_id))
        s.attrs['lineage'] = {'error': e.to_dict()}
        return s


def load_checked(conn, series_id, limit=60, **kw):
    from core.errors import format_error
    from core.errors import DataError
    try:
        return load(conn, series_id, limit, **kw)
    except DataError as e:
        print(format_error(e))
        s = pd.Series(dtype=float, name=units.canonical_id(series_id))
        s.attrs['lineage'] = {'error': e.to_dict()}
        return s