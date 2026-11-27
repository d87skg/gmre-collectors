# -*- coding: utf-8 -*-
"""engines_v3/risk_budget_engine.py - 影子风险预算与动量过滤引擎
v6.1 → GMRE4.2-P0-FIX
GMRE4.2-P0-CHANGES
1. compute_shadow_weights增加 asof, tail_adjustment, stress_state, defense_state入参
2. get_pit_series增加asof时间截断；注释说明：仅观测日期过滤，非完整vintage-PIT
3. 支持解析TradePerm(IntFlag)，兼容旧字符串；不再仅靠字符串做判断
4. 明确注释：当前实现是逆波动率配置，**不是真正风险平价**；RC诊断仅输出不参与权重优化
5. stress_state/defense_state为UNKNOWN时强制压低资本敞口上限
6. 预留tail_adjustment尾部风险预算调整应用点
7. BTC对齐部分小bug修复；风险元数据输出新增入参信息
8. 废弃硬编码字符串判断逻辑，兼容上层传过来的权限对象
FIX:全部把中文长破折号替换为英文ASCII减号，修复1e-10语法报错
"""
import sqlite3
import numpy as np
import pandas as pd
from sklearn.covariance import LedoitWolf
import os
from enum import IntFlag
from typing import Optional, Dict, Any, List

DB_PATH = os.environ.get('GMRE_DB_PATH', 'data/macro.db')

ASSETS = {
    'SP500': 'SP500',
    'GOLD': 'GOLD_PRICE',
    'BTC': 'BTC_BINANCE_DAILY',
    'SHY': 'SHY_PRICE',
    'TLT': 'TLT_PRICE',
    'WTI': 'WTI_OIL',
}

DEFENSIVE_ALLOWLIST = ('GOLD', 'SHY', 'TLT')
TRADING_DAYS = 252
BTC_KEY = 'BTC'
BTC_FFILL_THRESHOLD = 0.15

_SHADOW_META = {}

# GMRE4.2-P0:本地复现TradePerm，避免跨模块导入循环；和event_scenario_engine保持完全一致
class TradePerm(IntFlag):
    NONE = 0
    REDUCE = 1
    BUY_TREASURY = 2
    BUY_GOLD = 4
    BUY_RISK = 8
    ALL = REDUCE | BUY_TREASURY | BUY_GOLD | BUY_RISK


def get_shadow_meta() -> Dict[str, Any]:
    return dict(_SHADOW_META)


def get_pit_series(series_id, limit=1000, asof: Optional[str]=None):
    # GMRE4.2-P0: asof观测时间截断；注意：缺少vintage发布时间，不是严格PIT
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    extra_where = " AND substr(obs_ts,1,10) <= ? " if asof else ""
    params = [series_id]
    if asof:
        params.append(asof)
    params.append(limit)

    query = f"""
        SELECT date_str AS timestamp, value FROM (
            SELECT substr(obs_ts, 1, 10) AS date_str, value,
                   ROW_NUMBER() OVER(PARTITION BY substr(obs_ts,1,10) ORDER BY obs_ts DESC) AS rn
            FROM observations
            WHERE series_id = ? {extra_where} AND value IS NOT NULL
        ) t WHERE rn = 1
        ORDER BY date_str DESC LIMIT ?
    """
    try:
        df = pd.read_sql_query(query, conn, params=params)
        conn.close()
        if df.empty:
            return pd.Series(dtype='float64'), 0
        raw_count = len(df)
        df['timestamp'] = pd.to_datetime(df['timestamp'], errors='coerce')
        df = df.dropna(subset=['timestamp'])
        df = df.set_index('timestamp')['value'].astype(float).sort_index()
        return df, raw_count
    except Exception as e:
        conn.close()
        print(f"  ❌ [{series_id}] 取数失败: {e}")
        return pd.Series(dtype='float64'), 0


def estimate_covariance(returns):
    returns = returns.replace([np.inf, -np.inf], np.nan).dropna()
    if len(returns) < 60:
        return None, f"INSUFFICIENT_DATA (n={len(returns)} < 60)"
    lw = LedoitWolf()
    try:
        lw.fit(returns.values)
        cov = lw.covariance_
        min_eig = np.min(np.real(np.linalg.eigvals(cov)))
        if min_eig < 0:
            cov += (abs(min_eig) + 1e-8) * np.eye(len(returns.columns))
        is_sym = np.allclose(cov, cov.T, atol=1e-10)
        is_psd = True
        return cov, f"OK (n={len(returns)}, min_eig={min_eig:.4e}, sym={is_sym}, psd={is_psd})"
    except Exception as e:
        return None, f"COV_ERROR: {str(e)}"


def momentum_multiplier(series: pd.Series, asset_class: str):
    if len(series) < 60:
        return 0.85, "NEUTRAL"
    latest = series.iloc[-1]
    ret_20d = (latest / series.iloc[-20] - 1.0) if len(series)>=20 else 0.0
    ret_60d = (latest / series.iloc[-60] - 1.0) if len(series)>=60 else 0.0
    vol_20d = series.pct_change().tail(20).std()
    vol_60d = series.pct_change().tail(60).std()
    is_vol_spike = vol_20d > (vol_60d * 1.5)

    state = "NEUTRAL"
    if ret_20d < 0 and ret_60d <0 and is_vol_spike:
        state = "EXTREME_WEAK"
    elif ret_20d <0 and ret_60d <0:
        state = "WEAK"
    elif ret_20d >0 and ret_60d >0 and not is_vol_spike:
        state = "STRONG"

    multipliers = {
        "STRONG":1.00,
        "NEUTRAL":0.85,
        "WEAK":0.50,
        "EXTREME_WEAK":0.20
    }
    mult = multipliers.get(state,0.85)
    if state == "EXTREME_WEAK" and asset_class in ("BTC","SP500","WTI"):
        mult = 0.0
    return mult, state


def _validate_risk_math(cov, weights_arr, assets_order: List[str]):
    n = len(assets_order)
    assert cov.shape == (n,n), f"cov.shape={cov.shape} expected ({n},{n})"
    assert np.allclose(cov, cov.T, atol=1e-10), "协方差矩阵不对称"
    weights_arr = np.asarray(weights_arr, dtype=float)
    port_var = float(weights_arr @ cov @ weights_arr.T)
    assert port_var >= -1e-12, f"组合方差为负 {port_var}"
    port_vol_daily = float(np.sqrt(max(port_var, 0.0)))
    asset_vol_daily = np.sqrt(np.maximum(np.diag(cov), 0.0))
    asset_vol_annual = asset_vol_daily * np.sqrt(TRADING_DAYS)
    port_vol_annual = port_vol_daily * np.sqrt(TRADING_DAYS)

    if port_vol_daily > 1e-12:
        mrc = (cov @ weights_arr) / port_vol_daily
        rc = weights_arr * mrc
    else:
        mrc = np.zeros(n)
        rc = np.zeros(n)
    rc_sum = float(np.sum(rc))
    upper_bound = float(np.sum(weights_arr * asset_vol_daily))
    return {
        "port_vol_daily": port_vol_daily,
        "port_vol_annual": port_vol_annual,
        "asset_vol_daily": asset_vol_daily,
        "asset_vol_annual": asset_vol_annual,
        "mrc": mrc,
        "rc": rc,
        "rc_sum": rc_sum,
        "upper_bound": upper_bound
    }


def _build_aligned_returns(prices_dict: Dict[str, pd.Series]):
    non_btc_names = [k for k in prices_dict.keys() if k != BTC_KEY]
    evidence = {
        'align_method': 'FALLBACK',
        'btc_source_timestamp_count':0,
        'btc_resampled_count':0,
        'btc_weekend_agg_count':0,
        'btc_missing_source_count':0,
        'btc_ffill_count':0,
        'btc_ffill_ratio':0.0,
        'btc_max_gap_hours':0.0,
        'price_cutoff_verified':False
    }
    if BTC_KEY not in prices_dict or len(non_btc_names) <4:
        df = pd.DataFrame(prices_dict).dropna()
        ret = df.pct_change().dropna()
        evidence['align_method'] = 'FALLBACK_NO_BTC_OR_INSUFF_ASSET'
        return ret, evidence, False

    non_btc_df = pd.DataFrame({k:prices_dict[k] for k in non_btc_names}).dropna()
    skeleton_idx = non_btc_df.index
    btc_ser = prices_dict[BTC_KEY].copy()
    evidence['btc_source_timestamp_count'] = len(btc_ser)

    btc_daily_pre = btc_ser.copy()
    btc_daily_pre.index = btc_daily_pre.index.normalize()
    btc_daily_pre = btc_daily_pre.groupby(btc_daily_pre.index).last()

    if len(btc_daily_pre)>0 and len(skeleton_idx)>0:
        gap_days = (skeleton_idx[-1] - btc_daily_pre.index[-1]).days
        if gap_days >3:
            print(f"  🚨 [行情断流] BTC最新数据 {btc_daily_pre.index[-1].date()} 落后骨架 {skeleton_idx[-1].date()} 达 {gap_days} 天，强制剔除 BTC 以防 ffill 污染。")
            evidence['align_method'] = 'BTC_DATA_STALE_DROPPED'
            df_out = non_btc_df.copy()
            ret_out = df_out.pct_change().dropna()
            return ret_out, evidence, False

    has_hourly = any(t.hour !=0 for t in btc_ser.index[:24])
    evidence['price_cutoff_verified'] = not has_hourly

    btc_daily = btc_ser.copy()
    btc_daily.index = btc_daily.index.normalize()
    btc_daily = btc_daily.groupby(btc_daily.index).last()

    btc_aligned = btc_daily.reindex(skeleton_idx, method='ffill')
    evidence['btc_resampled_count'] = len(btc_aligned)
    missing_dates = set(skeleton_idx) - set(btc_daily.index)
    evidence['btc_ffill_count'] = len(missing_dates)
    evidence['btc_ffill_ratio'] = float(len(missing_dates)/len(skeleton_idx)) if len(skeleton_idx) else 0.0

    aligned_df = non_btc_df.copy()
    aligned_df[BTC_KEY] = btc_aligned
    aligned_df = aligned_df.dropna()
    if len(aligned_df) <60:
        evidence['align_method'] = 'INSUFFICIENT_AFTER_ALIGN'
        ret = aligned_df.pct_change().dropna()
        return ret, evidence, False

    evidence['align_method'] = 'SYNC_ALIGNED'
    btc_eligible = (evidence['btc_ffill_ratio'] <= BTC_FFILL_THRESHOLD)
    ret = aligned_df.pct_change().dropna()
    return ret, evidence, btc_eligible


def compute_shadow_weights(
    gate_state,
    event_perm,
    stress_overall="",
    asof: Optional[str]=None,
    tail_adjustment: Optional[float]=1.0,
    stress_state: Optional[str]="VALID",
    defense_state: Optional[str]="VALID"
):
    global _SHADOW_META
    _SHADOW_META = {}

    # 兼容IntFlag枚举或者旧字符串
    if isinstance(event_perm, TradePerm):
        perm_obj = event_perm
        is_block = (TradePerm.REDUCE in perm_obj) and not any(x in perm_obj for x in (TradePerm.BUY_TREASURY, TradePerm.BUY_GOLD, TradePerm.BUY_RISK))
        perm_name = perm_obj.name
    else:
        perm_name = str(event_perm)
        is_block = perm_name in ("BLOCK","REDUCE")

    print("\n🔮 [Shadow Mode] 正在计算风险预算与动量过滤...")
    print(f"  ⚙️ 入参 asof={asof}, tail_adjustment={tail_adjustment}, stress_state={stress_state}, defense_state={defense_state}")
    print("\n  🛡️ [EXECUTION AUTHORIZATION]")
    for asset in ASSETS.keys():
        if is_block or gate_state in ("RED","BLACK"):
            if asset in DEFENSIVE_ALLOWLIST:
                print(f"    {asset:<6}: 允许(白名单) | 原因: {perm_name}_DEFENSIVE_ALLOWLIST")
            else:
                print(f"    {asset:<6}: 禁止(新增) | 原因: {perm_name}_DENY")
        else:
            print(f"    {asset:<6}: 允许(按预算) | 原因: {perm_name}")

    prices:Dict[str,pd.Series] = {}
    date_ranges:Dict[str,tuple] = {}
    per_asset_diag:Dict[str,Dict[str,Any]] = {}
    for name, sid in ASSETS.items():
        s, raw_cnt = get_pit_series(sid, limit=1000, asof=asof)
        if not s.empty:
            prices[name] = s
            idx = s.index
            unique_cnt = len(set(idx.date))
            dup_cnt = len(idx) - unique_cnt
            date_ranges[name] = (str(idx[0].date()), str(idx[-1].date()), len(s))
            per_asset_diag[name] = {
                'raw_count': raw_cnt,
                'unique_date_count': unique_cnt,
                'duplicate_count': dup_cnt,
                'sample_count': len(s)
            }

    if len(prices) <4:
        print(f"  ❌ 有效资产不足 ({len(prices)}/6)，影子计算终止。")
        return None

    print("\n  📋 [协方差输入诊断]")
    print(f"  {'资产':<8} | {'样本数':<6} | {'唯一日期':<8} | {'重复':<4} | {'首日':<12} | {'末日':<12}")
    print("  " + "-"*70)
    for name, (d0,d1,n) in date_ranges.items():
        diag = per_asset_diag[name]
        print(f"  {name:<8} | {n:<6} | {diag['unique_date_count']:<8} | {diag['duplicate_count']:<4} | {d0:<12} | {d1:<12}")

    returns = pd.DataFrame()
    try:
        returns, align_evidence, btc_cov_eligible = _build_aligned_returns(prices)
    except Exception as e:
        print(f"  ❌ 收益率对齐异常: {e}")
        return None

    assert returns.index.is_unique, "❌ 收益率索引不唯一"
    assert not returns.isna().all(axis=1).any(), "❌ 收益率存在整行NaN"
    assert returns.index.is_monotonic_increasing, "❌ 收益率索引未升序"

    common_date_cnt = len(returns)
    non_btc_df = pd.DataFrame({k:prices[k] for k in prices if k != BTC_KEY}).dropna()
    non_btc_len = len(non_btc_df)
    common_coverage = float(common_date_cnt / non_btc_len) if non_btc_len>0 else 0.0

    print(f"\n  ⚠️ [真实收益区间对齐]")
    print(f"    RETURN_INTERVAL_ALIGN_METHOD    : {align_evidence['align_method']}")
    print(f"    PAIRWISE_VALID_OBSERVATIONS  : {common_date_cnt}")
    print(f"    COMMON_DATE_COVERAGE         : {common_coverage*100:.1f}%")

    print(f"\n  🕐 [BTC对齐审计]")
    for k,v in align_evidence.items():
        if isinstance(v,float):
            if "ratio" in k:
                print(f"    {k:<30}: {v*100:.1f}%")
            else:
                print(f"    {k:<30}: {v:.2f}")
        else:
            print(f"    {k:<30}: {v}")

    if not btc_cov_eligible:
        print(f"  🚨 [资产降级] BTC填充占比超过阈值，从协方差矩阵剔除")
        if BTC_KEY in returns.columns:
            returns = returns.drop(columns=[BTC_KEY])

    degenerate_cols = [c for c in returns.columns if returns[c].std() < 1e-10]
    if degenerate_cols:
        print(f"  🚨 [退化资产] 波动率接近0: {degenerate_cols}")

    asset_order = list(returns.columns)
    cov_mat, cov_msg = estimate_covariance(returns)
    print(f"  [协方差] {cov_msg}")
    if cov_mat is None:
        return None

    asset_vol_daily = np.sqrt(np.maximum(np.diag(cov_mat), 0.0))
    vol_ser = pd.Series(asset_vol_daily, index=asset_order)
    vol_for_inv = vol_ser.replace(0.0, np.nan).fillna(1e-6)
    inv_vol = 1.0 / vol_for_inv
    total_inv_vol = float(np.sum(inv_vol))

    # 重要注释：逆波动率配置，不是风险平价，RC仅做诊断不参与优化
    if total_inv_vol <= 1e-12:
        base_weights = pd.Series(np.ones(len(asset_order)) / len(asset_order), index=asset_order)
    else:
        base_weights = inv_vol / total_inv_vol

    # 基础敞口上限
    base_max_cap = 0.70
    if gate_state == "ORANGE":
        base_max_cap = 0.50
    elif gate_state in ("RED", "BLACK"):
        base_max_cap = 0.40

    # 数据状态UNKNOWN进一步压低上限
    if stress_state == "UNKNOWN" or defense_state == "UNKNOWN":
        print(f"  🚨 [数据质量降级] stress_state={stress_state}, defense_state={defense_state} → 资本上限 ×0.75")
        base_max_cap = base_max_cap * 0.75

    liquidity_constrained = 'LIQUIDITY_BUFFER_DEPLETION' in (stress_overall or '')
    max_capital_exposure = base_max_cap
    prev_cap = max_capital_exposure
    if liquidity_constrained and max_capital_exposure > 0.35:
        print(f"  🚨 [流动性约束] 触发流动性枯竭，敞口上限从 {max_capital_exposure*100:.1f}% 强制降至35.0%")
        max_capital_exposure = 0.35

    # 尾部风险调整系数
    if tail_adjustment is not None:
        max_capital_exposure = max_capital_exposure * float(tail_adjustment)
        print(f"  📌 尾部风险调整 tail_adjustment={tail_adjustment}, 调整后敞口上限={max_capital_exposure*100:.2f}%")

    print(f"  ⚙️ [风控约束] Gate={gate_state}, Event={perm_name}, Stress={stress_overall or 'NONE'} -> 敞口上限 {max_capital_exposure*100:.2f}%")

    w_theo = {a: float(base_weights[a] * max_capital_exposure) for a in asset_order}
    pre_filter_expo = sum(w_theo.values())

    w_after_perm = {}
    for a in asset_order:
        if (is_block or gate_state in ("RED","BLACK")) and a not in DEFENSIVE_ALLOWLIST:
            w_after_perm[a] = 0.0
        else:
            w_after_perm[a] = w_theo[a]
    post_perm_expo = sum(w_after_perm.values())

    w_after_mom = {}
    mom_states = {}
    for a in asset_order:
        if w_after_perm[a] > 1e-12:
            mult, st = momentum_multiplier(prices[a], a)
            w_after_mom[a] = w_after_perm[a] * mult
            mom_states[a] = (st, mult)
        else:
            w_after_mom[a] = 0.0
            mom_states[a] = ("BLOCKED", 0.0)
    post_mom_expo = sum(w_after_mom.values())

    final_weights = {k: min(v,0.15) for k,v in w_after_mom.items()}
    pre_scale_expo = sum(final_weights.values())

    if pre_scale_expo > max_capital_exposure + 1e-12:
        scale = max_capital_exposure / pre_scale_expo
        for k in final_weights:
            final_weights[k] = final_weights[k] * scale
        final_expo = max_capital_exposure
        print(f"  ⚠️ [敞口缩放] 执行缩放系数 x{scale:.3f}")
    else:
        final_expo = pre_scale_expo

    unallocated = max(0.0, max_capital_exposure - final_expo)
    cash_weight = 1.0 - final_expo

    print(f"\n  📊 [资本敞口分层统计]")
    print(f"    MAX_CAPITAL_EXPOSURE     : {max_capital_exposure*100:.2f}%")
    print(f"    PRE_FILTER_EXPOSURE      : {pre_filter_expo*100:.2f}%")
    print(f"    POST_PERM_EXPOSURE       : {post_perm_expo*100:.2f}%")
    print(f"    POST_MOMENTUM_EXPOSURE   : {post_mom_expo*100:.2f}%")
    print(f"    FINAL_CAPITAL_EXPOSURE   : {final_expo*100:.2f}%")
    print(f"    UNALLOCATED_BUDGET       : {unallocated*100:.2f}%")
    print(f"    CASH_WEIGHT              : {cash_weight*100:.2f}%")

    print(f"\n  {'资产':<8} | {'基础权重':<10} | {'动量状态':<12} | {'乘数':<6} | {'最终权重':<10}")
    print("  " + "-"*65)
    for a in asset_order:
        bw = base_weights[a] * max_capital_exposure
        st, mt = mom_states[a]
        fw = final_weights[a]
        print(f"  {a:<8} | {bw*100:>8.2f}% | {st:<12} | {mt:<6.2f} | {fw*100:>8.2f}%")

    print(f"\n  💰 [组合汇总] 现金 {cash_weight*100:.1f}%，风险资产总敞口 {final_expo*100:.1f}%")

    try:
        w_arr = np.array([final_weights.get(k,0.0) for k in asset_order], dtype=float)
        risk_diag = _validate_risk_math(cov_mat, w_arr, asset_order)

        print(f"\n  📊 [风险贡献诊断]")
        print(f"  {'资产':<8} | {'权重':<8} | {'年化波动':<10} | {'边际风险贡献':<10} | {'风险贡献占比':<8}")
        print("  " + "-"*60)
        for i, a in enumerate(asset_order):
            print(f"  {a:<8} | {w_arr[i]*100:>6.2f}% | {risk_diag['asset_vol_annual'][i]*100:>8.2f}% | {risk_diag['mrc'][i]*100:>8.2f}% | {risk_diag['rc'][i]*100:>6.2f}%")

        print(f"\n  组合日波动率: {risk_diag['port_vol_daily']*100:.4f}%")
        print(f"  组合年化波动率: {risk_diag['port_vol_annual']*100:.2f}%")
        print(f"  ⚠️ 说明：当前为逆波动率配置，不是真正风险平价；风险贡献仅用于诊断，不参与权重优化")

        # 主成分分析
        eig_val, eig_vec = np.linalg.eigh(cov_mat)
        pc1_idx = int(np.argmax(eig_val))
        pc1_share = float(eig_val[pc1_idx] / np.sum(eig_val))
        pc1_vector = eig_vec[:, pc1_idx].copy()

        _SHADOW_META.update({
            'asof': asof,
            'gate_state': gate_state,
            'max_capital_exposure': max_capital_exposure,
            'prev_cap': prev_cap,
            'pre_filter_exposure': pre_filter_expo,
            'post_permission_exposure': post_perm_expo,
            'post_momentum_exposure': post_mom_expo,
            'final_capital_exposure': final_expo,
            'unallocated_budget': unallocated,
            'cash_weight': cash_weight,
            'tail_adjustment': tail_adjustment,
            'stress_state': stress_state,
            'defense_state': defense_state,
            'common_date_count': common_date_cnt,
            'common_coverage': common_coverage,
            'align_evidence': align_evidence,
            'btc_cov_eligible': btc_cov_eligible,
            'pc1_variance_share': pc1_share,
            'pc1_vector': pc1_vector.tolist(),
            'asset_order': asset_order,
            'cov_message': cov_msg,
            'risk_diagnostic': risk_diag,
            'per_asset_diag': per_asset_diag
        })
    except Exception as e:
        print(f"    ⚠️ 风险诊断计算异常: {e}")
        _SHADOW_META['warn_risk_diag'] = str(e)[:200]

    return final_weights


if __name__ == "__main__":
    w = compute_shadow_weights(
        "RED",
        TradePerm.REDUCE,
        "LIQUIDITY_BUFFER_DEPLETION",
        asof="2026-11-25",
        tail_adjustment=0.9,
        stress_state="VALID",
        defense_state="VALID"
    )
    print("\n测试输出权重：", w)
