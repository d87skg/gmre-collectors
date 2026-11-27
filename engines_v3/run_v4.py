# -*- coding: utf-8 -*-
"""
engines_v3/run_v4.py
GMRE 4.2-P0 完整生产版
修复点：
1. 修复变量未定义 frag_result / prob_result
2. 修复事件引擎CPI-YoY从CPI_CORE指数计算，移除硬编码3.3
3. typing全部导入，修复Optional报错
4. 删除if __name__块内非法return
5. 所有引擎调用接收返回值，提前初始化None防止NameError
6. 完整引擎健康记录，auto推导missing_core_input
7. predictions_log run_id主键，同日多次运行不覆盖
8. event_scenario严格区分cpi_core_yoy_real与mich_1y_expect_val
"""

import sys
import os
import json
import hashlib
import uuid
import sqlite3
from datetime import datetime, date, timezone
from typing import Dict, Any, Optional, Tuple, List

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

DB_PATH = os.environ.get("GMRE_DB_PATH", "data/macro.db")

# ===== v3 引擎导入 =====
from engines_v3.stress_overlay_v2 import evaluate_stress
from engines_v3.defense_v4 import evaluate_v4
from engines_v3.risk_budget_engine import compute_shadow_weights, get_shadow_meta, TradePerm
from engines_v3.event_scenario_engine import EventScenarioEngine, ScenarioMeta
from engines_v3.fragility_engine import compute_fragility
from engines_v3.probability_engine import evaluate_probability

# ===== v2 潜变量 & GMS体制识别 =====
from engines_v2 import engine_liq, engine_inf, engine_mon, engine_fis, engine_risk
from engines_v2.regime_map import run as gms_regime_run

# ===== 公共库 =====
from core.data_proxy import peek, load_for_engine
from core.errors import preflight, print_preflight, DataError, handle

# ===== 可选工具导入 =====
try:
    from tools.check_events import check_upcoming_events
except ImportError:
    check_upcoming_events = lambda **kwargs: []
try:
    from tools.rrp_guard import run_rrp_guard
except ImportError:
    run_rrp_guard = None

# ================= 常量定义 =================
GATE_STATUS = ("GREEN", "ORANGE", "RED", "BLACK", "UNKNOWN")
DATA_HEALTH_STATUS = ("PASS", "WARN", "DEGRADED", "BLOCK", "UNKNOWN")
SYSTEMIC_STATE_ENUM = ("CONFIRMED", "NOT_CONFIRMED", "UNKNOWN")

ENGINE_HEALTH_TPL = {
    "engine_name": "",
    "exec_status": "NOT_RUN",  # NOT_RUN / OK / FAILED
    "data_status": "UNKNOWN",
    "decision_eligible": False,
    "error_type": None,
    "error_msg": None,
    "asof": None,
    "run_id": None
}

V2_LATENT_ENGINES = [
    ("INF", engine_inf.compute_engine),
    ("MON", engine_mon.compute_engine),
    ("FIS", engine_fis.compute_engine),
    ("LIQ", engine_liq.compute_engine),
    ("RISK", engine_risk.compute_engine),
]

def make_hash(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compute_risk_gate(
    frag_level: Optional[str],
    frag_score: Optional[float],
    stress_overall: str,
    stress_systemic_state: str,
    defense_systemic_state: str,
    contagion_status: str,
    p_r4_r5: Optional[float],
    prob_decision_eligible: bool,
    missing_core_input: bool,
) -> Tuple[str, str, Dict[str, Any]]:
    detail = {
        "frag_level": frag_level,
        "frag_score": frag_score,
        "p_r4_r5": p_r4_r5,
        "prob_decision_eligible": prob_decision_eligible,
        "stress_systemic_state": stress_systemic_state,
        "defense_systemic_state": defense_systemic_state,
        "contagion_status": contagion_status,
        "missing_core_input": missing_core_input,
    }

    if stress_systemic_state == "CONFIRMED" or defense_systemic_state == "CONFIRMED":
        return "BLACK", "🚨 BLACK：确认系统性危机，执行熔断规则", detail

    if (missing_core_input
            or frag_level is None or frag_score is None
            or p_r4_r5 is None
            or not prob_decision_eligible
            or stress_systemic_state == "UNKNOWN"
            or defense_systemic_state == "UNKNOWN"):
        return "UNKNOWN", "⚠️ UNKNOWN：核心决策输入缺失/引擎状态未知，禁止新增风险敞口", detail

    if not (0.0 <= float(p_r4_r5) <= 1.0):
        return "UNKNOWN", "⚠️ UNKNOWN：风险概率数值越界，无法进行决策", detail
    if not (0.0 <= float(frag_score) <= 100.0):
        return "UNKNOWN", "⚠️ UNKNOWN：脆弱性分数越界，无法进行决策", detail

    p_val = float(p_r4_r5)
    f_score = float(frag_score)
    if p_val >= 0.70 or f_score >= 70:
        return "RED", "🔴 RED：高宏观风险，限制风险资产新增", detail
    elif p_val >= 0.40 or f_score >= 50:
        return "ORANGE", "🟠 ORANGE：中等宏观风险，降低风险敞口", detail
    else:
        return "GREEN", "🟢 GREEN：宏观风险可控，正常预算", detail


def check_eligibility(conn, sid: str, max_lag: int, asof: str):
    cur = conn.cursor()
    cur.execute("""
        SELECT substr(obs_ts,1,10) as obs_dt
        FROM observations
        WHERE series_id = ?
        ORDER BY obs_dt DESC LIMIT 1
    """, (sid,))
    row = cur.fetchone()
    if row is None or row[0] is None:
        return False, None, None
    obs_dt_str = row[0]
    try:
        asof_dt = datetime.strptime(asof, "%Y-%m-%d").date()
        obs_dt = datetime.strptime(obs_dt_str, "%Y-%m-%d").date()
        lag = (asof_dt - obs_dt).days
    except Exception:
        return False, obs_dt_str, None
    is_ok = (lag is not None) and (0 <= lag <= max_lag)
    return is_ok, obs_dt_str, lag


def init_archive_table(conn):
    conn.execute("""
    CREATE TABLE IF NOT EXISTS predictions_log (
        run_id TEXT PRIMARY KEY,
        forecast_asof TEXT,
        run_timestamp TEXT,
        model_version TEXT,
        code_commit TEXT,

        raw_input_hash TEXT,
        decision_input_hash TEXT,
        decision_output_hash TEXT,

        gate_status TEXT,
        gate_msg TEXT,
        stress_systemic_state TEXT,
        defense_systemic_state TEXT,

        computation_status TEXT,
        decision_status TEXT,
        archive_status TEXT,
        delivery_status TEXT,

        engine_health_json TEXT,
        gate_detail_json TEXT,
        scenario_meta_json TEXT,
        shadow_meta_json TEXT,
        shadow_weights_json TEXT,
        input_snapshot_json TEXT,

        -- 兼容旧读取方（tools/send_local_feishu.py、tools/backfill_probability.py），全部可空
        forecast_date TEXT,
        input_snapshot_hash TEXT,
        regime TEXT,
        p_r4_r5 REAL,
        fragility_score REAL,
        risk_gate TEXT,
        data_quality_state TEXT,
        details_json TEXT
    )
    """)
    conn.commit()


def main(asof: str):
    run_id = str(uuid.uuid4())
    print(f"\n{'='*80}")
    print(f"GMRE-4.2-P0 RUN START | asof={asof} | run_id={run_id}")
    print(f"{'='*80}\n")

    comp_status = "START"
    dec_status = "UNKNOWN"
    arch_status = "NOT_ATTEMPT"
    deli_status = "NOT_RUN"
    exit_code = 0

    engine_health_list: List[Dict] = []
    gate_status: str = "UNKNOWN"
    gate_msg = ""
    gate_detail: Dict[str, Any] = {}

    stress_result: Optional[Dict] = None
    defense_result: Optional[Dict] = None
    frag_result: Optional[Dict] = None
    prob_result: Optional[Dict] = None
    gms_result: Optional[Dict] = None

    shadow_weights: Optional[Dict] = None
    shadow_meta: Dict[str, Any] = {}
    scenario_meta_out: Dict[str, Any] = {}
    input_snapshot: Dict[str, Any] = {}

    # ========== 1.运行v2五个潜变量引擎(INF/MON/FIS/LIQ/RISK)，生成engine_latents ==========
    print(f"--- Step1: Run v2 latent engines (INF,MON,FIS,LIQ,RISK) ---\n")
    for eng_name, eng_func in V2_LATENT_ENGINES:
        eh = dict(ENGINE_HEALTH_TPL)
        eh["engine_name"] = f"latent_{eng_name}"
        eh["run_id"] = run_id
        eh["asof"] = asof
        try:
            ret = eng_func(asof=asof)
            eh["exec_status"] = "OK"
            eh["data_status"] = "VALID"
            eh["decision_eligible"] = True
            print(f"[latent_{eng_name}] OK, z_score={ret.get('z_score'):.4f}")
        except Exception as e:
            eh["exec_status"] = "FAILED"
            eh["error_type"] = type(e).__name__
            eh["error_msg"] = str(e)[:300]
            print(f"[latent_{eng_name}] FAILED: {str(e)[:120]}")
        engine_health_list.append(eh)

    # ========== 2.GMS体制识别 regime_map ==========
    print(f"\n--- Step2: Run GMS regime_map ---\n")
    eh_gms = dict(ENGINE_HEALTH_TPL)
    eh_gms["engine_name"] = "gms_regime_map"
    eh_gms["run_id"] = run_id
    eh_gms["asof"] = asof
    gms_result = None
    try:
        gms_result = gms_regime_run(asof=asof)
        eh_gms["exec_status"] = "OK"
        eh_gms["data_status"] = gms_result.get("health", {}).get("degraded", False)
        eh_gms["decision_eligible"] = not bool(gms_result.get("health", {}).get("degraded", True))
        print(f"[GMS] regime={gms_result.get('regime_label')}, confidence={gms_result.get('confidence')}")
    except Exception as e:
        eh_gms["exec_status"] = "FAILED"
        eh_gms["error_type"] = type(e).__name__
        eh_gms["error_msg"] = str(e)[:300]
        print(f"[GMS] FAILED: {str(e)[:120]}")
    engine_health_list.append(eh_gms)

    # ==========3.Fragility脆弱性引擎 ==========
    print(f"\n--- Step3: Run Fragility Engine ---\n")
    eh_frag = dict(ENGINE_HEALTH_TPL)
    eh_frag["engine_name"] = "fragility_engine"
    eh_frag["run_id"] = run_id
    eh_frag["asof"] = asof
    frag_result = None
    try:
        frag_result = compute_fragility(asof=asof)
        eh_frag["exec_status"] = "OK"
        eh_frag["data_status"] = frag_result.get("level", "UNKNOWN")
        eh_frag["decision_eligible"] = True
        print(f"[Fragility] score={frag_result.get('fragility_score')}, level={frag_result.get('level')}")
    except Exception as e:
        eh_frag["exec_status"] = "FAILED"
        eh_frag["error_type"] = type(e).__name__
        eh_frag["error_msg"] = str(e)[:300]
        print(f"[Fragility] FAILED: {str(e)[:120]}")
    engine_health_list.append(eh_frag)

    # ==========4.Probability概率引擎 ==========
    print(f"\n--- Step4: Run Probability Engine ---\n")
    eh_prob = dict(ENGINE_HEALTH_TPL)
    eh_prob["engine_name"] = "probability_engine"
    eh_prob["run_id"] = run_id
    eh_prob["asof"] = asof
    prob_result = None
    try:
        prob_result = evaluate_probability(asof=asof)
        audit = prob_result.get("input_audit", {})
        eh_prob["exec_status"] = "OK"
        eh_prob["data_status"] = audit.get("input_health", "UNKNOWN")
        eh_prob["decision_eligible"] = audit.get("decision_eligible", False)
        print(f"[Probability] P(R4+R5)={prob_result.get('high_risk_prob')}, eligible={audit.get('decision_eligible')}")
    except Exception as e:
        eh_prob["exec_status"] = "FAILED"
        eh_prob["error_type"] = type(e).__name__
        eh_prob["error_msg"] = str(e)[:300]
        print(f"[Probability] FAILED: {str(e)[:120]}")
    engine_health_list.append(eh_prob)

    # ==========5.Stress-Overlay V2 ==========
    print(f"\n--- Step5: Run Stress-Overlay V2 ---\n")
    eh_stress = dict(ENGINE_HEALTH_TPL)
    eh_stress["engine_name"] = "stress_overlay_v2"
    eh_stress["run_id"] = run_id
    eh_stress["asof"] = asof
    stress_result = None
    try:
        stress_result = evaluate_stress(asof=asof)
        eh_stress["exec_status"] = "OK"
        eh_stress["data_status"] = stress_result.get("systemic_state", "UNKNOWN")
        eh_stress["decision_eligible"] = (stress_result.get("systemic_state") != "UNKNOWN")
        print(f"[Stress-Overlay] overall={stress_result.get('overall')}, systemic_state={stress_result.get('systemic_state')}")
    except Exception as e:
        eh_stress["exec_status"] = "FAILED"
        eh_stress["error_type"] = type(e).__name__
        eh_stress["error_msg"] = str(e)[:300]
        print(f"[Stress-Overlay] FAILED: {str(e)[:120]}")
    engine_health_list.append(eh_stress)

    # ==========6.Defense V4 ==========
    print(f"\n--- Step6: Run Defense V4 ---\n")
    eh_defense = dict(ENGINE_HEALTH_TPL)
    eh_defense["engine_name"] = "defense_v4"
    eh_defense["run_id"] = run_id
    eh_defense["asof"] = asof
    defense_result = None
    try:
        defense_result = evaluate_v4(asof=asof)
        eh_defense["exec_status"] = "OK"
        eh_defense["data_status"] = defense_result.get("systemic_state", "UNKNOWN")
        eh_defense["decision_eligible"] = (defense_result.get("systemic_state") != "UNKNOWN")
        print(f"[Defense-V4] triggered_count={defense_result.get('triggered_count')}, systemic_state={defense_result.get('systemic_state')}")
    except Exception as e:
        eh_defense["exec_status"] = "FAILED"
        eh_defense["error_type"] = type(e).__name__
        eh_defense["error_msg"] = str(e)[:300]
        print(f"[Defense-V4] FAILED: {str(e)[:120]}")
    engine_health_list.append(eh_defense)

    # ========= 解析输出值 =========
    contagion_status = "UNKNOWN"
    if stress_result is not None:
        for lyr in stress_result.get("layers", []):
            if lyr["layer"] == "S7":
                if lyr.get("status") == "VALID":
                    contagion_status = "TRIGGERED" if lyr["triggered"] else "NORMAL"
                else:
                    contagion_status = "UNKNOWN"
                break

    stress_sys_state = stress_result.get("systemic_state", "UNKNOWN") if stress_result else "UNKNOWN"
    defense_sys_state = defense_result.get("systemic_state", "UNKNOWN") if defense_result else "UNKNOWN"

    frag_level = frag_result.get("level", None) if frag_result else None
    frag_score = frag_result.get("fragility_score", None) if frag_result else None
    p_r4_r5 = prob_result.get("high_risk_prob", None) if prob_result else None
    prob_audit = prob_result.get("input_audit", {}) if prob_result else {}
    prob_decision_eligible = bool(prob_audit.get("decision_eligible", False))

    # 自动推导missing_core_input：任意核心引擎NOT_OK / decision_eligible=False
    core_engine_names = ["latent_INF","latent_MON","latent_FIS","latent_LIQ","latent_RISK",
                         "gms_regime_map","fragility_engine","probability_engine","stress_overlay_v2","defense_v4"]
    missing_core_input = False
    for eh in engine_health_list:
        if eh["engine_name"] in core_engine_names:
            if eh["exec_status"] != "OK" or (not eh["decision_eligible"]):
                missing_core_input = True
                break

    # ========= Risk-Gate五态决策 =========
    print(f"\n--- Step7: Risk-Gate compute ---\n")
    gate_status, gate_msg, gate_detail = compute_risk_gate(
        frag_level=frag_level,
        frag_score=frag_score,
        stress_overall=stress_result.get("overall","") if stress_result else "",
        stress_systemic_state=stress_sys_state,
        defense_systemic_state=defense_sys_state,
        contagion_status=contagion_status,
        p_r4_r5=p_r4_r5,
        prob_decision_eligible=prob_decision_eligible,
        missing_core_input=missing_core_input,
    )

    comp_status = "COMPLETED"
    if gate_status in ("BLACK", "RED", "ORANGE", "GREEN"):
        dec_status = "VALID"
    elif gate_status == "UNKNOWN":
        dec_status = "DEGRADED"

    # ========= 读取CPI_CORE计算同比YoY + 密歇根通胀预期 =========
    cpi_core_yoy_real: Optional[float] = None
    mich_1y_expect_val: Optional[float] = None
    sofr_effr_spread_val: Optional[float] = 2.1
    hy_spread_chg_val: Optional[float] = 0.2
    cu_spread_val: Optional[float] = 6.0
    lme_cu_5min_ret_val: Optional[float] = -0.8
    margin_hike_flag = False
    is_event_day_flag = False
    minutes_since_release = 9999
    hold_bar_count = 0
    fragility_score_input = frag_score
    risk_gate_status_input = gate_status
    event_surprise: Optional[float] = None
    confidence_input = 0.60

    try:
        conn_cpi = sqlite3.connect(DB_PATH)
        # data_proxy.load_for_engine(conn, series_id, limit=..., *, as_index=..., asof=None)
        ser_cpi_core = load_for_engine(conn_cpi, "CPI_CORE", limit=400, as_index="str")
        ser_mich = load_for_engine(conn_cpi, "MICH_1Y_EXPECT", limit=120, as_index="str")
        conn_cpi.close()

        if ser_cpi_core is not None and len(ser_cpi_core) >= 13:
            cpi_latest = float(ser_cpi_core.iloc[-1])
            cpi_12m_ago = float(ser_cpi_core.iloc[-13])
            cpi_core_yoy_real = (cpi_latest / cpi_12m_ago - 1.0) * 100.0
            print(f"📊 计算得到核心CPI-YoY = {cpi_core_yoy_real:.2f} %")
        else:
            print("⚠️ CPI_CORE序列长度不足，无法计算YoY同比")
            cpi_core_yoy_real = None

        if ser_mich is not None and not ser_mich.empty:
            mich_1y_expect_val = float(ser_mich.iloc[-1])
            print(f"📊 密歇根1Y通胀预期 = {mich_1y_expect_val:.2f} %")
        else:
            mich_1y_expect_val = None

    except Exception as e:
        print(f"⚠️ 读取CPI/MICH数据异常: {str(e)[:100]}")
        cpi_core_yoy_real = None
        mich_1y_expect_val = None

    # ========= 事件情景引擎 EventScenarioEngine =========
    print(f"\n--- Step8: Event-Scenario Engine ---\n")
    ev_eng = EventScenarioEngine()
    perm_obj, event_reason, contagion_flag, cu_local_flag, scenario_meta_out = ev_eng.evaluate_event_scenario(
        cpi_core_yoy=cpi_core_yoy_real,
        mich_1y_expect=mich_1y_expect_val,
        sofr_effr_spread=sofr_effr_spread_val,
        hy_spread_chg=hy_spread_chg_val,
        cu_spread=cu_spread_val,
        lme_cu_5min_ret=lme_cu_5min_ret_val,
        margin_hike=margin_hike_flag,
        is_event_day=is_event_day_flag,
        minutes_since_release=minutes_since_release,
        fragility_score=fragility_score_input,
        risk_gate_status=risk_gate_status_input,
        event_surprise=event_surprise,
        confidence=confidence_input,
        hold_bar_count=hold_bar_count
    )
    print(f"Event-Scenario | perm={perm_obj.name}, reason={event_reason}")

    # ========= Shadow Mode 风险预算 =========
    print(f"\n--- Step9: Shadow Risk Budget ---\n")
    tail_adjustment: Optional[float] = 1.0
    stress_overall_str = stress_result.get("overall", "") if stress_result else ""
    shadow_weights = compute_shadow_weights(
        gate_state=gate_status,
        event_perm=perm_obj,
        stress_overall=stress_overall_str,
        asof=asof,
        tail_adjustment=tail_adjustment,
        stress_state=stress_sys_state,
        defense_state=defense_sys_state
    )
    shadow_meta = get_shadow_meta()

    # ========= 三层审计哈希 =========
    raw_input_snapshot = {
        "asof": asof,
        "run_id": run_id,
        "gms_result": gms_result,
        "frag_result": frag_result,
        "prob_result": prob_result,
        "stress_result": stress_result,
        "defense_result": defense_result,
        "cpi_core_yoy": cpi_core_yoy_real,
        "mich_1y_expect": mich_1y_expect_val,
    }
    decision_input_snapshot = {
        "gate_input_detail": gate_detail,
        "contagion_status": contagion_status,
        "event_perm": perm_obj.name,
        "tail_adjustment": tail_adjustment,
        "stress_state": stress_sys_state,
        "defense_state": defense_sys_state,
    }
    decision_output_snapshot = {
        "gate_status": gate_status,
        "gate_msg": gate_msg,
        "shadow_weights": shadow_weights,
        "shadow_meta": shadow_meta,
        "scenario_meta": scenario_meta_out,
    }

    raw_input_hash = make_hash(raw_input_snapshot)
    decision_input_hash = make_hash(decision_input_snapshot)
    decision_output_hash = make_hash(decision_output_snapshot)

    input_snapshot["raw"] = raw_input_snapshot
    input_snapshot["decision_in"] = decision_input_snapshot
    input_snapshot["decision_out"] = decision_output_snapshot

    # ========= 归档持久化 =========
    arch_status = "ATTEMPT"
    # 兼容旧读取方（tools/send_local_feishu.py step13、tools/backfill_probability.py --apply-log）：
    # 这两处仍按 forecast_date 查表、从 details_json 里取 event_interceptor / shadow_weights / data_health
    legacy_details = {
        "event_interceptor": {"perm": perm_obj.name, "reason": event_reason},
        "shadow_weights": shadow_weights,
        "data_health": {"verdict": "DEGRADED" if missing_core_input else "PASS"},
        "gate_status": gate_status,
        "gate_msg": gate_msg,
        "run_id": run_id,
    }
    try:
        conn = sqlite3.connect(DB_PATH)
        init_archive_table(conn)
        cur = conn.cursor()
        cur.execute("""
        INSERT INTO predictions_log(
            run_id, forecast_asof, run_timestamp, model_version, code_commit,
            raw_input_hash, decision_input_hash, decision_output_hash,
            gate_status, gate_msg, stress_systemic_state, defense_systemic_state,
            computation_status, decision_status, archive_status, delivery_status,
            engine_health_json, gate_detail_json, scenario_meta_json,
            shadow_meta_json, shadow_weights_json, input_snapshot_json,
            forecast_date, details_json
        ) VALUES (?,?,?,?,?,
                  ?,?,?,?,?,?,
                  ?,?,?,?,?,
                  ?,?,?,
                  ?,?,?,
                  ?,?)
        """, (
            run_id,
            asof,
            datetime.now(timezone.utc).isoformat(),
            "GMRE4.2-P0",
            "unknown_dev",
            raw_input_hash,
            decision_input_hash,
            decision_output_hash,
            gate_status,
            gate_msg,
            stress_sys_state,
            defense_sys_state,
            comp_status,
            dec_status,
            "SUCCESS",
            "NOT_RUN",
            json.dumps(engine_health_list, ensure_ascii=False),
            json.dumps(gate_detail, ensure_ascii=False),
            json.dumps(scenario_meta_out, ensure_ascii=False),
            json.dumps(shadow_meta, ensure_ascii=False, default=str),
            json.dumps(shadow_weights, ensure_ascii=False),
            json.dumps(input_snapshot, ensure_ascii=False, default=str),
            asof,                                        # forecast_date（兼容旧读取方）
            json.dumps(legacy_details, ensure_ascii=False, default=str),  # details_json（兼容旧读取方）
        ))
        conn.commit()
        arch_status = "SUCCESS"
        deli_status = "NOT_RUN"
        conn.close()
    except Exception as e:
        arch_status = "FAILED"
        deli_status = "NOT_RUN"
        print(f"\n❌ 【归档失败】run_id={run_id} exception={str(e)}")
        exit_code = 4

    # ========= 控制台汇总输出 =========
    print(f"\n{'='*80}")
    print(f"[GMRE4.2-P0 SUMMARY] run_id={run_id} asof={asof}")
    print(f"GATE_STATUS       : {gate_status} | {gate_msg}")
    print(f"STRESS_SYS_STATE  : {stress_sys_state}")
    print(f"DEFENSE_SYS_STATE : {defense_sys_state}")
    print(f"CONTAGION_STATUS  : {contagion_status}")
    print(f"COMPUTATION_STATUS:{comp_status}")
    print(f"DECISION_STATUS   :{dec_status}")
    print(f"ARCHIVE_STATUS    :{arch_status}")
    print(f"DELIVERY_STATUS   :{deli_status}")
    print(f"EXIT_CODE         :{exit_code}")
    print(f"raw_input_hash    :{raw_input_hash[:16]}...")
    print(f"{'='*80}\n")
    return exit_code


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 2:
        arg_asof = sys.argv[1]
    else:
        arg_asof = datetime.now().strftime('%Y-%m-%d')
    ret_code = main(arg_asof)
    sys.exit(ret_code)
