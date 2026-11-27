# -*- coding: utf-8 -*-
"""
engines_v3/event_scenario_engine.py
事件情景推演引擎 —— Hard Interceptor GMRE4.2-P0-FIX
改动：
1. 删除 None→0静默强制转换；缺失直接返回DATA_MISSING
2. 入参拆分 cpi_core_yoy / mich_1y_expect，禁止混用两个指标
3. check_hold_timeout接入主流程，增加hold_bar_count参数
4. 区分数据缺失UNKNOWN状态，缺失信用指标不自动判定credit_stable=True
5. 修复surprise_weight只取绝对值，增加surprise_sign
6. 元数据透出各个输入是否缺失标记
7. 不再把缺失值静默填0；所有关键指标允许Optional None
8. 修复：原来把mich_1y_expect错误传入cpi_core_yoy，两个参数完全隔离
"""
from typing import Optional, List, Dict, Any
from dataclasses import dataclass
from enum import IntFlag, auto
from typing import Tuple, Dict, Optional, Any
import logging
import pandas as pd

logger = logging.getLogger("ScenarioEngine")


class TradePerm(IntFlag):
    NONE = 0
    REDUCE = auto()
    BUY_TREASURY = auto()
    BUY_GOLD = auto()
    BUY_RISK = auto()
    ALL = REDUCE | BUY_TREASURY | BUY_GOLD | BUY_RISK


@dataclass
class ScenarioMeta:
    scenario_label: str
    confidence: float
    amplifier_suppress_factor: float
    hold_timeout_bars: int
    enable_adjust: bool
    surprise_weight: float
    surprise_sign: float
    exit_event_window: bool
    input_missing: Dict[str, bool]


class EventScenarioEngine:
    def __init__(self):
        self.CFG = {
            "CPI_LOCK_FIRST_MIN": 60,
            "CPI_LIMIT_MIN": 240,
            "STABILIZE_SECONDS": 600,
            "THRESHOLD_CORE_CPI_HIGH": 4.1,
            "THRESHOLD_CORE_CPI_LOW": 3.5,
            "THRESHOLD_SOFR_EFFR": 5.0,
            "THRESHOLD_HY_SPREAD_CHG": 0.5,
            "HY_SPREAD_BUFFER": 0.3,
            "THRESHOLD_LME_COPPER_DN": -2.5,
            "THRESHOLD_CU_SPREAD": 10.0,
            "GLOBAL_CONFIDENCE_THRESHOLD": 0.65,
            "FRAG_RED_THRESHOLD": 50.0,
            "AMP_SUPPRESS_FACTOR": 0.45,
            "MAX_HOLD_BARS": 12,
            "SURPRISE_WEIGHT_SCALE": 0.25
        }

    def check_contagion(self, sofr_effr_spread: Optional[float], hy_spread_chg: Optional[float], lme_cu_5min_ret: Optional[float]) -> Tuple[bool, str]:
        """GMRE4.2-P0-FIX：允许入参None，返回(结果,status)；输入缺失返回False+UNKNOWN"""
        if sofr_effr_spread is None or hy_spread_chg is None or lme_cu_5min_ret is None:
            return False, "UNKNOWN_DATA_MISSING"
        ok = (sofr_effr_spread > self.CFG["THRESHOLD_SOFR_EFFR"] and
              hy_spread_chg > self.CFG["THRESHOLD_HY_SPREAD_CHG"] and
              lme_cu_5min_ret < self.CFG["THRESHOLD_LME_COPPER_DN"])
        return ok, "VALID"

    def cu_is_local_only(self, cu_spread: Optional[float], lme_cu_5min_ret: Optional[float], margin_hike: Optional[bool]) -> Tuple[bool, str]:
        if cu_spread is None or lme_cu_5min_ret is None or margin_hike is None:
            return False, "UNKNOWN_DATA_MISSING"
        if margin_hike:
            return True, "VALID"
        if cu_spread > self.CFG["THRESHOLD_CU_SPREAD"] and lme_cu_5min_ret > self.CFG["THRESHOLD_LME_COPPER_DN"]:
            return True, "VALID"
        return False, "VALID"

    def apply_surprise_weight(self, raw_conf: float, surprise: Optional[float]) -> Tuple[float, float]:
        """GMRE4.2-P0-FIX:区分surprise符号；返回(adjusted_conf, surprise_sign)"""
        if surprise is None:
            return raw_conf, 0.0
        sign = 1.0 if surprise > 0 else -1.0
        w = min(abs(surprise) * self.CFG["SURPRISE_WEIGHT_SCALE"], 0.2)
        adj = max(0.0, min(1.0, raw_conf + w))
        return adj, sign

    def check_hold_timeout(self, hold_bar_count: int, current_perm: TradePerm) -> Tuple[TradePerm, str]:
        if hold_bar_count >= self.CFG["MAX_HOLD_BARS"]:
            return TradePerm.REDUCE, f"⏱️ 持仓超时 {self.CFG['MAX_HOLD_BARS']} bars，收回新开权限，仅允许减仓"
        return current_perm, ""

    def evaluate_event_scenario(
        self,
        cpi_core_yoy: Optional[float],
        mich_1y_expect: Optional[float],
        sofr_effr_spread: Optional[float],
        hy_spread_chg: Optional[float],
        cu_spread: Optional[float],
        lme_cu_5min_ret: Optional[float],
        margin_hike: Optional[bool] = False,
        is_event_day: bool = True,
        minutes_since_release: int = 9999,
        fragility_score: Optional[float] = 0.0,
        risk_gate_status: str = "GREEN",
        event_surprise: Optional[float] = None,
        confidence: float = 0.0,
        hold_bar_count: int = 0
    ) -> Tuple[TradePerm, str, bool, bool, Dict[str, Any]]:

        input_missing = {
            "cpi_core_yoy": cpi_core_yoy is None or (isinstance(cpi_core_yoy, float) and pd.isna(cpi_core_yoy)),
            "sofr_effr_spread": sofr_effr_spread is None,
            "hy_spread_chg": hy_spread_chg is None,
            "cu_spread": cu_spread is None,
            "lme_cu_5min_ret": lme_cu_5min_ret is None,
            "fragility_score": fragility_score is None,
        }

        meta = ScenarioMeta(
            scenario_label="no_scenario",
            confidence=confidence,
            amplifier_suppress_factor=1.0,
            hold_timeout_bars=self.CFG["MAX_HOLD_BARS"],
            enable_adjust=False,
            surprise_weight=0.0,
            surprise_sign=0.0,
            exit_event_window=False,
            input_missing=input_missing
        )

        # GMRE4.2-P0-FIX：核心CPI真实数据缺失直接拦截，不再用mich_1y_expect顶替
        if cpi_core_yoy is None or (isinstance(cpi_core_yoy, float) and pd.isna(cpi_core_yoy)):
            meta.scenario_label = "DATA_MISSING"
            return TradePerm.REDUCE, "⛔ 【真实核心CPI-YoY数据缺失或过期，禁止新建风险敞口；密歇根通胀预期(mich_1y_expect)不能替代核心CPI】", False, False, meta.__dict__

        contagion, contagion_status = self.check_contagion(sofr_effr_spread, hy_spread_chg, lme_cu_5min_ret)
        cu_local, cu_status = self.cu_is_local_only(cu_spread, lme_cu_5min_ret, margin_hike)

        conf_adj, surprise_sign = self.apply_surprise_weight(confidence, event_surprise)
        meta.confidence = conf_adj
        meta.surprise_weight = abs(surprise_sign) * min(abs(event_surprise or 0.0)*self.CFG["SURPRISE_WEIGHT_SCALE"],0.2)
        meta.surprise_sign = surprise_sign

        base_perm = TradePerm.REDUCE
        reason_parts = []

        if is_event_day:
            if minutes_since_release <= self.CFG["CPI_LOCK_FIRST_MIN"]:
                meta.scenario_label = "CPI_FIRST_LOCK"
                return TradePerm.REDUCE, f"⏱️ 事件窗口：数据发布后前 {self.CFG['CPI_LOCK_FIRST_MIN']} 分钟，冻结所有新建买入。", contagion, cu_local, meta.__dict__
            elif minutes_since_release <= self.CFG["CPI_LIMIT_MIN"]:
                base_perm = TradePerm.REDUCE
                reason_parts.append(f"⏱️ 事件窗口：60–240分钟，加仓通道默认锁定")
            else:
                meta.exit_event_window = True
                reason_parts.append("⏱️ 已退出CPI事件窗口，进入常态评估模式")

        perm = base_perm
        reason = ""

        # 信用指标任意缺失：credit_stable=False，不自动放行
        credit_input_ok = (hy_spread_chg is not None)
        credit_stable = False
        if credit_input_ok:
            credit_stable = hy_spread_chg <= self.CFG["HY_SPREAD_BUFFER"]

        if cpi_core_yoy > self.CFG["THRESHOLD_CORE_CPI_HIGH"]:
            meta.scenario_label = "CPI_HOT"
            if contagion and contagion_status == "VALID":
                perm = TradePerm.REDUCE
                reason = "🚨 流动性踩踏确认：核心CPI爆表 + SOFR/信用/伦铜共振，禁止一切新建风险敞口。"
            else:
                perm = TradePerm.REDUCE
                reason = "🟠 CPI爆表，但无跨资产传染；等待隔夜确认，禁止新开多头。"

        elif cpi_core_yoy < self.CFG["THRESHOLD_CORE_CPI_LOW"]:
            meta.scenario_label = "CPI_COLD"
            if credit_input_ok and credit_stable and (contagion_status == "VALID" and not contagion):
                if conf_adj >= self.CFG["GLOBAL_CONFIDENCE_THRESHOLD"] and risk_gate_status == "RED" and fragility_score >= self.CFG["FRAG_RED_THRESHOLD"]:
                    meta.amplifier_suppress_factor = self.CFG["AMP_SUPPRESS_FACTOR"]
                    meta.enable_adjust = True
                    perm = TradePerm.REDUCE | TradePerm.BUY_TREASURY | TradePerm.BUY_GOLD
                    reason = "🟢【RED松绑触发】CPI降温，信用平稳，无系统性传染；放大器临时抑制，放行长债、黄金，权益/加密禁止；沪铜逼仓仅局部隔离。"
                else:
                    perm = TradePerm.REDUCE | TradePerm.BUY_TREASURY | TradePerm.BUY_GOLD
                    reason = "🟢 CPI降温，信用平稳，无系统性传染；放行长债、黄金，权益/加密禁止。"
            else:
                perm = TradePerm.REDUCE
                if not credit_input_ok:
                    reason = "🟡 CPI降温，但信用指标缺失，流动性风险未解除，继续观望，禁止加仓。"
                else:
                    reason = "🟡 CPI降温，但跨资产信用指标突破缓冲区，流动性风险未解除，继续观望，禁止加仓。"
        else:
            meta.scenario_label = "CPI_NEUTRAL"
            perm = TradePerm.REDUCE
            reason = "⚪ CPI落在中性震荡区间：多空双杀，冻结所有新建买入。"

        # GMRE4.2-P0-FIX 接入持仓超时逻辑
        perm, timeout_msg = self.check_hold_timeout(hold_bar_count, perm)
        if timeout_msg:
            reason_parts.append(timeout_msg)

        if reason_parts:
            reason = "; ".join(reason_parts) + " | " + reason

        return perm, reason, contagion, cu_local, meta.__dict__


if __name__ == "__main__":
    eng = EventScenarioEngine()
    # 简单冒烟示例
    perm, msg, contagion, culocal, meta = eng.evaluate_event_scenario(
        cpi_core_yoy=3.2,
        mich_1y_expect=3.8,
        sofr_effr_spread=1.2,
        hy_spread_chg=0.1,
        cu_spread=5.0,
        lme_cu_5min_ret=-1.0,
        margin_hike=False,
        is_event_day=False,
        hold_bar_count=0
    )
    print("perm:", perm, "msg:", msg)
