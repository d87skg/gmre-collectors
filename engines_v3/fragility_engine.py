"""engines_v3/fragility_engine.py - Fragility Engine (F0-F5)
[v7 - 方案2：持久化状态机 + 非对称滞后回归 + Relief Gate 解锁，可回测生产版]
保留原有全部 9 维度、权重、打分；新增独立放大器状态表、危机锁、修复阻尼、情景标签输出
"""
import sqlite3
import pandas as pd
import numpy as np
import json
from datetime import datetime
import os

DB_PATH = os.environ.get('GMRE_DB_PATH', 'data/macro.db')

from core import data_proxy   # 唯一取数入口

# ===================== 可调参数区（集中管理，方便回测扫参）=====================
PARAMS = {
    "alpha_rise": 0.40,        # 压力上行 EWMA 系数（恶化快）
    "alpha_fall": 0.12,        # 修复回落 EWMA 系数（回落慢）
    "amp_step_relief": 0.08,   # Relief Gate 通过后，每一期乘数衰减步长
    "amp_threshold_crisis": 1.40,  # 乘数 >= 该值，标记进入危机锁定态
    "dim_drop_threshold": 12.0,    # 维度从自身峰值回落多少分才算有效改善
    "min_drop_count": 3,            # 需要至少 N 个维度达标回落，解锁门才打开
    "max_daily_score_decay": 4.5,   # 危机态下，总分单日最大允许回落（阻尼）
    "amp_floor": 1.0,
    "amp_ceiling": 2.0,
    "corr_discount_thresh": 40.0,   # 相关性低于该分，额外给乘数打折（退耦奖励）
    "corr_discount_factor": 0.92
}
# ================================================================================

def _ewma(prev: float, new: float, alpha: float) -> float:
    return (1 - alpha) * prev + alpha * new

def _load(conn, sid, limit=120):
    """取数下沉到 core.data_proxy，签名与返回结构不变（datetime index 的 Series）。"""
    return data_proxy.load_for_engine(conn, sid, limit, as_index='datetime')

def _get_pct(conn, sid):
    """从 series_percentile 获取 5 年历史分位"""
    try:
        df = pd.read_sql_query(
            "SELECT pct_5y FROM series_percentile WHERE series_id=? ORDER BY as_of_date DESC LIMIT 1",
            conn, params=(sid,)
        )
        if not df.empty and not pd.isna(df.iloc[0]['pct_5y']):
            return float(df.iloc[0]['pct_5y'])
    except Exception:
        pass
    return None

def _scale(value, lo, hi):
    """线性映射到 0-100，自动截断"""
    try:
        v = float(value)
        if pd.isna(v):
            return 50.0
        return float(np.clip((v - lo) / (hi - lo) * 100, 0, 100))
    except Exception:
        return 50.0

# ============ 9 个维度（原版完全保留，无改动）============
def calc_liquidity(conn):
    """流动性维度：只看 RRP 和 准备金，剥离 SOFR-EFFR"""
    rrp = _load(conn, 'RRP_BALANCE', 30)
    res = _load(conn, 'RESERVE_BALANCE', 30)
    score, comp = 0.0, {}
    count = 0

    if len(rrp) >= 1:
        pct = _get_pct(conn, 'RRP')
        if pct is not None:
            s = 100.0 - pct  # RRP越低压力越大
        else:
            s = _scale(2000 - float(rrp.iloc[-1]), 0, 2000)
        comp['RRP'] = round(s, 1)
        score += s * 0.60
        count += 1

    if len(res) >= 5:
        r_now, r_4w = float(res.iloc[-1]), float(res.iloc[-min(4, len(res))])
        chg = (r_now - r_4w) / r_4w if r_4w else 0
        s = _scale(-chg, -0.05, 0.05)
        comp['Reserves'] = round(s, 1)
        score += s * 0.40
        count += 1

    if count == 0:
        return 50.0, {'Status': 'NoData'}
    return min(score, 100), comp

def calc_leverage(conn):
    """杠杆维度：JPY波动率 + VIX波动率 (合并了原 market_depth)"""
    vix = _load(conn, 'VIX', 60)
    jpy = _load(conn, 'USD_JPY', 60)
    score, comp = 0.0, {}

    if len(jpy) >= 21:
        jpy_clean = jpy[jpy.index.dayofweek < 5]
        if len(jpy_clean) >= 21:
            vol = float(jpy_clean.pct_change().tail(20).std() * (252 ** 0.5))
            if not pd.isna(vol) and vol > 0:
                s = _scale(vol, 0.03, 0.15)
                comp['JPY_Vol'] = round(s, 1)
                score += s * 0.50
            else:
                comp['JPY_Vol'] = f'ZeroVol({vol:.6f})'
        else:
            comp['JPY_Vol'] = f'Skip({len(jpy_clean)}工作日)'
    else:
        comp['JPY_Vol'] = f'NoData({len(jpy)}条)'

    if len(vix) >= 20:
        vol = float(vix.pct_change().tail(20).std())
        if not pd.isna(vol):
            s = _scale(vol, 0.02, 0.08)
            comp['VIX_Vol'] = round(s, 1)
            score += s * 0.50

    return min(score, 100), comp

def calc_funding(conn):
    """资金面维度：只看 SOFR-EFFR，剥离准备金"""
    sofr = _load(conn, 'SOFR', 30)
    effr = _load(conn, 'EFFR', 30)
    score, comp = 0.0, {}

    if len(sofr) >= 5 and len(effr) >= 5:
        spread = (float(sofr.ffill().iloc[-1]) - float(effr.ffill().iloc[-1])) * 100
        s = _scale(spread, -2, 10)
        comp['Spread'] = round(s, 1)
        score += s * 1.0
    else:
        comp['Spread'] = 'NoData'
        score = 50.0

    return min(score, 100), comp

def calc_crowding(conn):
    try:
        df = pd.read_sql_query(
            "SELECT stress_score FROM positioning_engine ORDER BY asof_date DESC LIMIT 1", conn
        )
        if not df.empty:
            v = float(df.iloc[0]['stress_score'])
            return min(v, 100), {'Positioning': round(v, 1)}
    except Exception:
        pass
    return 50.0, {'Positioning': 50.0}

def calc_mismatch(conn):
    y10 = _load(conn, 'YC10Y', 30)
    y30 = _load(conn, 'YC30Y', 30)
    tga = _load(conn, 'TGA_BALANCE', 30)
    score, comp = 0.0, {}
    if len(y30) >= 1 and len(y10) >= 1:
        curve = float(y30.iloc[-1]) - float(y10.iloc[-1])
        s = _scale(curve, 0, 1.0)
        comp['Curve_30_10'] = round(s, 1)
        score += s * 0.6
    if len(tga) >= 5:
        t_now, t_4w = float(tga.iloc[-1]), float(tga.iloc[-min(4, len(tga))])
        chg = abs((t_now - t_4w) / t_4w) if t_4w else 0
        s = _scale(chg, 0, 0.20)
        comp['TGA_Vol'] = round(s, 1)
        score += s * 0.4
    return min(score, 100), comp

def calc_valuation(conn):
    """估值/信用维度 [分位口径已校准]"""
    spx = _load(conn, 'SP500', 60)
    hyg = _load(conn, 'HY_SPREAD', 60)
    score, comp = 0.0, {}

    if len(spx) >= 20:
        chg = (float(spx.iloc[-1]) - float(spx.iloc[-min(20, len(spx))])) / float(spx.iloc[-min(20, len(spx))])
        s = _scale(chg, -0.05, 0.10)
        comp['SPX_Mom'] = round(s, 1)
        score += s * 0.5

    pct_oas = _get_pct(conn, 'HY_SPREAD')
    pct_ccc = _get_pct(conn, 'HY_CCC_OAS')

    if pct_oas is not None and pct_ccc is not None:
        s = pct_oas * 0.4 + pct_ccc * 0.6
        comp['HY_Percentile'] = round(s, 1)
        score += s * 0.5
    elif len(hyg) >= 1:
        s = _scale(5.0 - float(hyg.iloc[-1]), -3, 3)
        comp['HY_Spread'] = round(s, 1)
        score += s * 0.5

    return min(score, 100), comp

def calc_correlation(conn):
    """跨资产相关性维度"""
    try:
        df = pd.read_sql_query(
            "SELECT avg_corr_20d, corr_break FROM contagion_engine "
            "ORDER BY asof_date DESC LIMIT 1", conn
        )
        if df.empty:
            return 50.0, {'Status': 'NoData'}

        corr = float(df.iloc[0]['avg_corr_20d'])
        brk = float(df.iloc[0]['corr_break']) if 'corr_break' in df.columns else 0.0

        if pd.isna(corr):
            return 50.0, {'Corr_20D': 50.0, 'Note': 'NaN'}

        base = _scale(corr, 0.0, 0.5)
        if not pd.isna(brk) and brk > 0:
            break_bonus = _scale(brk, 0.0, 0.3) * 0.4
        else:
            break_bonus = 0.0
        total = min(base + break_bonus, 100)
        return total, {
            'Corr_20D': round(corr, 3),
            'Corr_Break': round(brk, 3) if not pd.isna(brk) else 0.0,
            'Base': round(base, 1),
            'Break_Bonus': round(break_bonus, 1)
        }
    except Exception as e:
        return 50.0, {'Error': str(e)[:30]}

def calc_policy(conn):
    y2 = _load(conn, 'YC2Y', 30)
    score, comp = 0.0, {}

    pct_10y = _get_pct(conn, 'US_10Y')
    if pct_10y is not None:
        comp['10Y_Pct'] = round(pct_10y, 1)
        score += pct_10y * 0.6

    if len(y2) >= 20:
        vol = float(y2.diff().tail(20).std())
        s = _scale(vol, 0.02, 0.15)
        comp['2Y_Vol'] = round(s, 1)
        score += s * 0.4

    return min(score, 100), comp

def calc_crypto_micro(conn):
    """Crypto 微观结构脆弱性"""
    try:
        df_f = pd.read_sql_query(
            "SELECT coinbase_premium, bitget_btc_fr, hl_imbalance_btc "
            "FROM feishu_snapshot ORDER BY timestamp DESC LIMIT 1", conn
        )
        prem = fund = hl_imb = None
        if not df_f.empty:
            prem = df_f.iloc[0]['coinbase_premium']
            fund = df_f.iloc[0]['bitget_btc_fr']
            hl_imb = df_f.iloc[0]['hl_imbalance_btc']
        else:
            df_c = pd.read_sql_query(
                "SELECT coinbase_premium, bitget_funding, long_short_ratio "
                "FROM crypto_micro ORDER BY asof_date DESC LIMIT 1", conn
            )
            if not df_c.empty:
                prem = df_c.iloc[0]['coinbase_premium']
                fund = df_c.iloc[0]['bitget_funding']

        score, comp = 0.0, {}
        total_weight = 0.0
        if prem is not None and not pd.isna(prem) and str(prem) != '':
            s = _scale(-float(prem), -0.2, 0.5)
            comp['CB_Premium'] = round(s, 1)
            score += s * 0.25
            total_weight += 0.25
        if fund is not None and not pd.isna(fund) and str(fund) != '':
            s = _scale(abs(float(fund)), 0, 30)
            comp['Extreme_FR'] = round(s, 1)
            score += s * 0.25
            total_weight += 0.25
        if hl_imb is not None and not pd.isna(hl_imb) and str(hl_imb) != '':
            s = _scale(-float(hl_imb), -0.2, 0.8)
            comp['HL_Imbalance'] = round(s, 1)
            score += s * 0.50
            total_weight += 0.50
        if total_weight <= 0:
            return 50.0, {'Status': 'NoValidData'}
        final_score = score / total_weight
        return min(final_score, 100), comp
    except Exception as e:
        return 50.0, {'Error': str(e)[:30]}

DIMENSIONS = [
    ('Liquidity',    calc_liquidity,    0.16),
    ('Leverage',     calc_leverage,     0.16),
    ('Funding',      calc_funding,      0.11),
    ('Crowding',     calc_crowding,     0.10),
    ('Mismatch',     calc_mismatch,     0.10),
    ('Valuation',    calc_valuation,    0.10),
    ('Correlation',  calc_correlation,  0.08),
    ('Policy',       calc_policy,       0.09),
    ('Crypto_Micro', calc_crypto_micro, 0.10),
]

# ===================== 新增：放大器持久化读写、状态机、阻尼 =====================
def load_amp_state(conn, asof: str):
    """读取上一期放大器状态；没有历史则返回初始默认状态"""
    conn.execute("""
    CREATE TABLE IF NOT EXISTS fragility_amp_state (
        asof_date TEXT PRIMARY KEY,
        in_crisis INTEGER,
        running_amp REAL,
        high_count_ewma REAL,
        very_high_count_ewma REAL,
        dim_peaks_json TEXT,
        last_final_score REAL
    )
    """)
    # 取小于当前 asof 的最新一条
    df = pd.read_sql_query(
        "SELECT * FROM fragility_amp_state WHERE asof_date < ? ORDER BY asof_date DESC LIMIT 1",
        conn, params=(asof,)
    )
    if df.empty:
        return {
            "in_crisis": False,
            "running_amp": 1.0,
            "high_count_ewma": 0.0,
            "very_high_count_ewma": 0.0,
            "dim_peaks": {},
            "last_final_score": 50.0
        }
    row = df.iloc[0]
    peaks = json.loads(row["dim_peaks_json"]) if row["dim_peaks_json"] else {}
    return {
        "in_crisis": bool(row["in_crisis"]),
        "running_amp": float(row["running_amp"]),
        "high_count_ewma": float(row["high_count_ewma"]),
        "very_high_count_ewma": float(row["very_high_count_ewma"]),
        "dim_peaks": peaks,
        "last_final_score": float(row["last_final_score"])
    }

def save_amp_state(conn, asof: str, state: dict):
    """持久化单期放大器状态"""
    conn.execute("""
        INSERT OR REPLACE INTO fragility_amp_state
        (asof_date, in_crisis, running_amp, high_count_ewma, very_high_count_ewma, dim_peaks_json, last_final_score)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (
        asof,
        int(state["in_crisis"]),
        state["running_amp"],
        state["high_count_ewma"],
        state["very_high_count_ewma"],
        json.dumps(state["dim_peaks"]),
        state["last_final_score"]
    ))
    conn.commit()

def calc_amplification(scores: dict, prev_state: dict) -> tuple[float, dict, dict]:
    high_raw = sum(1 for v in scores.values() if v > 60)
    vhigh_raw = sum(1 for v in scores.values() if v > 75)
    p = PARAMS

    # 非对称 EWMA
    if high_raw > prev_state["high_count_ewma"]:
        high_ewma = _ewma(prev_state["high_count_ewma"], high_raw, p["alpha_rise"])
        vhigh_ewma = _ewma(prev_state["very_high_count_ewma"], vhigh_raw, p["alpha_rise"])
    else:
        high_ewma = _ewma(prev_state["high_count_ewma"], high_raw, p["alpha_fall"])
        vhigh_ewma = _ewma(prev_state["very_high_count_ewma"], vhigh_raw, p["alpha_fall"])

    amp = 1.0
    if high_ewma >= 2:
        amp += 0.15
    if high_ewma >= 4:
        amp += 0.15
    if high_ewma >= 6:
        amp += 0.15
    if vhigh_ewma >= 2:
        amp += 0.15
    if vhigh_ewma >= 4:
        amp += 0.15
    amp = np.clip(amp, p["amp_floor"], p["amp_ceiling"])

    # 退耦奖励：相关性维度回落，额外打折
    corr_score = scores.get("Correlation", 50.0)
    if prev_state["in_crisis"] and corr_score < p["corr_discount_thresh"]:
        amp *= p["corr_discount_factor"]
        amp = max(amp, p["amp_floor"])

    # Relief Gate 判定
    relief_gate = False
    if prev_state["in_crisis"]:
        drop_cnt = 0
        for k, v in scores.items():
            pk = prev_state["dim_peaks"].get(k, 100.0)
            if pk - v >= p["dim_drop_threshold"]:
                drop_cnt += 1
        if vhigh_raw <= 1 and drop_cnt >= p["min_drop_count"]:
            relief_gate = True

    new_state = prev_state.copy()
    # 进入危机锁
    if not new_state["in_crisis"] and amp >= p["amp_threshold_crisis"]:
        new_state["in_crisis"] = True
        new_state["dim_peaks"] = {k: max(scores[k], new_state["dim_peaks"].get(k, 0)) for k in scores}
    # 解锁流程
    elif new_state["in_crisis"] and relief_gate:
        amp = max(p["amp_floor"], amp - p["amp_step_relief"])
        if amp <= 1.10:
            new_state["in_crisis"] = False
            new_state["dim_peaks"] = {}

    new_state["running_amp"] = amp
    new_state["high_count_ewma"] = high_ewma
    new_state["very_high_count_ewma"] = vhigh_ewma

    meta = {
        "high_raw": high_raw,
        "vhigh_raw": vhigh_raw,
        "high_ewma": round(high_ewma, 2),
        "vhigh_ewma": round(vhigh_ewma, 2),
        "in_crisis": new_state["in_crisis"],
        "relief_gate": relief_gate,
        "corr_score": corr_score
    }
    return round(amp, 3), new_state, meta

def asymmetric_regression_clip(raw: float, state: dict) -> float:
    """非对称滞后阻尼：危机态单日回落上限，防止瞬间跳档骗线"""
    p = PARAMS
    if state["in_crisis"]:
        prev_s = state["last_final_score"]
        if raw < prev_s:
            raw = max(raw, prev_s - p["max_daily_score_decay"])
    return min(raw, 100.0)

def to_level(score):
    if score < 20:
        return 'F0_RESILIENT'
    elif score < 35:
        return 'F1_NORMAL'
    elif score < 50:
        return 'F2_VULNERABLE'
    elif score < 65:
        return 'F3_FRAGILE'
    elif score < 80:
        return 'F4_HIGHLY_FRAGILE'
    return 'F5_PRE_CRISIS'

def get_scenario_label(amp_meta: dict) -> str:
    """输出给 Event Scenario Engine 的剧本标签"""
    if amp_meta["in_crisis"]:
        if amp_meta["relief_gate"]:
            return "RELIEF_SCAN"
        else:
            return "CRISIS_HOLD"
    return "NORMAL_TRADE"

# ===================== 主入口 =====================
def compute_fragility(asof: str) -> dict:
    conn = sqlite3.connect(DB_PATH)
    scores, details = {}, {}
    try:
        # 加载上一期放大器状态
        prev_amp_state = load_amp_state(conn, asof)

        for name, fn, w in DIMENSIONS:
            try:
                s, comp = fn(conn)
                s = float(np.clip(s, 0, 100))
                scores[name] = s
                details[name] = {'score': round(s, 1), 'components': comp, 'weight': w}
            except Exception as e:
                scores[name] = 50.0
                details[name] = {'score': 50.0, 'error': str(e)[:60], 'weight': w}

        base = sum(scores[n] * w for n, _, w in DIMENSIONS)
        amp, amp_state, amp_meta = calc_amplification(scores, prev_amp_state)
        raw_final = base * amp
        final = asymmetric_regression_clip(raw_final, amp_state)
        level = to_level(final)
        scenario_tag = get_scenario_label(amp_meta)

        # 更新状态里的上期分数
        amp_state["last_final_score"] = final

        result = {
            'asof': asof,
            'fragility_score': round(final, 1),
            'base_fragility': round(base, 1),
            'amplification': amp,
            'amp_meta': amp_meta,
            'scenario_tag': scenario_tag,
            'level': level,
            'dimensions': details
        }

        # 写入 fragility 主表
        conn.execute("""CREATE TABLE IF NOT EXISTS fragility_engine (
            asof_date TEXT PRIMARY KEY, fragility_score REAL, base_fragility REAL,
            amplification REAL, level TEXT, detail TEXT)""")
        conn.execute("""INSERT OR REPLACE INTO fragility_engine
            (asof_date, fragility_score, base_fragility, amplification, level, detail)
            VALUES (?, ?, ?, ?, ?, ?)""",
            (asof, final, base, amp, level, json.dumps(details)))
        # 写入放大器独立状态表
        save_amp_state(conn, asof, amp_state)

        # 控制台打印面板
        print(f"\n{'='*60}")
        print(f"  Fragility Engine - {asof} | Scenario: {scenario_tag}")
        print(f"{'='*60}")
        print(f"  Base Fragility:  {base:.1f}")
        print(f"  Amplification:   x{amp}")
        print(f"  Final Score:     {final:.1f}")
        print(f"  Level:           {level}")
        print(f"  Crisis Lock:     {amp_meta['in_crisis']} | Relief Gate: {amp_meta['relief_gate']}\n")

        for n, _, w in DIMENSIONS:
            d = details[n]
            bar = '#' * int(d['score'] / 5)
            print(f"  {n:12s} [{w*100:4.0f}%] {d['score']:5.1f} {bar}")
            comps = d.get('components', {})
            if comps:
                items = list(comps.items())
                for i, (k, v) in enumerate(items):
                    prefix = "    └─" if i == len(items) - 1 else "    ├─"
                    if n == 'Liquidity':
                        if k == 'RRP':
                            weight_str = "(60%)"
                        elif k == 'Reserves':
                            weight_str = "(40%)"
                        else:
                            weight_str = ""
                        print(f"{prefix} {k:12s} {weight_str:6s}: {v}")
                    else:
                        print(f"{prefix} {k}: {v}")
        print(f"{'='*60}\n")
        return result
    finally:
        conn.close()

if __name__ == "__main__":
    compute_fragility(datetime.now().strftime('%Y-%m-%d'))
