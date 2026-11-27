# -*- coding: utf-8 -*-
"""
scenario_state_wrapper.py
【A模块：状态包装器，Bar超时计时器】
修复点：
1. 增加 relief_fired 标记：单次事件仅允许触发一次解禁，到期不再自动续期
2. 一旦 relief_fired=True 且不在解禁窗口，perm强制=REDUCE
3. 超时强制 perm_out = TradePerm.REDUCE（仅允许减仓）
"""
import sys
from pathlib import Path
sys.path.append(str(Path(__file__).parent.parent))

from dataclasses import dataclass
from typing import Optional, Dict, Any
from engines_v3.event_scenario_engine import EventScenarioEngine, TradePerm


@dataclass
class WrappedResult:
    perm: TradePerm
    reason: str
    contagion: bool
    meta: Dict[str, Any]
    remaining_bars: int          # 解禁剩余bar，0=不在解禁窗口
    in_temporary_relief: bool    # 是否处于RED临时解禁窗口中


class ScenarioStateWrapper:
    def __init__(self, base_engine: EventScenarioEngine, relief_window_bars: int = 12):
        self.base_engine = base_engine
        self.relief_window_bars = relief_window_bars

        self.relief_start_bar: Optional[int] = None
        self.relief_fired: bool = False  # 标记：本轮事件是否已经开过一次解禁窗口

    def reset(self):
        """重置状态：每日开盘、切换下一个宏观事件时调用"""
        self.relief_start_bar = None
        self.relief_fired = False

    def tick(
        self,
        current_bar: int,
        cpi_core_yoy: Optional[float],
        sofr_effr_spread: float,
        hy_spread_chg: float,
        cu_spread: float,
        lme_cu_5min_ret: float,
        margin_hike: bool = False,
        is_event_day: bool = True,
        minutes_since_release: int = 9999,
        fragility_score: float = 0.0,
        risk_gate_status: str = "GREEN",
        event_surprise: Optional[float] = None,
        confidence: float = 0.0
    ) -> WrappedResult:
        perm_raw, reason_raw, contagion_raw, meta_raw = self.base_engine.evaluate_event_scenario(
            cpi_core_yoy=cpi_core_yoy,
            sofr_effr_spread=sofr_effr_spread,
            hy_spread_chg=hy_spread_chg,
            cu_spread=cu_spread,
            lme_cu_5min_ret=lme_cu_5min_ret,
            margin_hike=margin_hike,
            is_event_day=is_event_day,
            minutes_since_release=minutes_since_release,
            fragility_score=fragility_score,
            risk_gate_status=risk_gate_status,
            event_surprise=event_surprise,
            confidence=confidence
        )

        # 只有从未触发过解禁，且当前条件满足，才开启解禁窗口
        if meta_raw["enable_adjust"] is True and self.relief_start_bar is None and not self.relief_fired:
            self.relief_start_bar = current_bar
            self.relief_fired = True

        if self.relief_start_bar is not None:
            bar_elapsed = current_bar - self.relief_start_bar
            remaining = self.relief_window_bars - bar_elapsed

            if remaining <= 0:
                self.relief_start_bar = None
                remaining = 0
                in_relief = False
                perm_out = TradePerm.REDUCE
                reason_out = reason_raw + " | ⚠️临时解禁窗口已超时收回，加仓权限强制关闭；本次事件不再二次解禁"
            else:
                in_relief = True
                perm_out = perm_raw
                reason_out = reason_raw
        else:
            remaining = 0
            in_relief = False
            # 核心修复：已经触发过解禁，窗口结束后，整轮事件锁死仅减仓
            if self.relief_fired:
                perm_out = TradePerm.REDUCE
                reason_out = reason_raw + " | ⛔本次事件解禁额度已用完，不再开放加仓"
            else:
                perm_out = perm_raw
                reason_out = reason_raw

        return WrappedResult(
            perm=perm_out,
            reason=reason_out,
            contagion=contagion_raw,
            meta=meta_raw,
            remaining_bars=remaining,
            in_temporary_relief=in_relief
        )


# ===================== 测试主程序 =====================
if __name__ == "__main__":
    base_eng = EventScenarioEngine()
    wrapper = ScenarioStateWrapper(base_eng, relief_window_bars=12)

    print("===== 测试序列：Bar 100 触发解禁，连续tick观察倒计时 =====")
    res100 = wrapper.tick(
        current_bar=100,
        cpi_core_yoy=3.3,
        sofr_effr_spread=4.2,
        hy_spread_chg=-0.2,
        cu_spread=12.0,
        lme_cu_5min_ret=-1.0,
        margin_hike=False,
        is_event_day=True,
        minutes_since_release=120,
        fragility_score=57.1,
        risk_gate_status="RED",
        event_surprise=-0.22,
        confidence=0.75
    )
    print(f"Bar100 | in_relief:{res100.in_temporary_relief}, remain:{res100.remaining_bars}, perm:{res100.perm}, reason:{res100.reason}")

    res105 = wrapper.tick(
        current_bar=105,
        cpi_core_yoy=3.3,
        sofr_effr_spread=4.2,
        hy_spread_chg=-0.2,
        cu_spread=12.0,
        lme_cu_5min_ret=-1.0,
        margin_hike=False,
        is_event_day=True,
        minutes_since_release=120,
        fragility_score=57.1,
        risk_gate_status="RED",
        event_surprise=-0.22,
        confidence=0.75
    )
    print(f"Bar105 | in_relief:{res105.in_temporary_relief}, remain:{res105.remaining_bars}, perm:{res105.perm}, reason:{res105.reason}")

    res112 = wrapper.tick(
        current_bar=112,
        cpi_core_yoy=3.3,
        sofr_effr_spread=4.2,
        hy_spread_chg=-0.2,
        cu_spread=12.0,
        lme_cu_5min_ret=-1.0,
        margin_hike=False,
        is_event_day=True,
        minutes_since_release=120,
        fragility_score=57.1,
        risk_gate_status="RED",
        event_surprise=-0.22,
        confidence=0.75
    )
    print(f"Bar112 | in_relief:{res112.in_temporary_relief}, remain:{res112.remaining_bars}, perm:{res112.perm}, reason:{res112.reason}")

    res113 = wrapper.tick(
        current_bar=113,
        cpi_core_yoy=3.3,
        sofr_effr_spread=4.2,
        hy_spread_chg=-0.2,
        cu_spread=12.0,
        lme_cu_5min_ret=-1.0,
        margin_hike=False,
        is_event_day=True,
        minutes_since_release=120,
        fragility_score=57.1,
        risk_gate_status="RED",
        event_surprise=-0.22,
        confidence=0.75
    )
    print(f"Bar113 | in_relief:{res113.in_temporary_relief}, remain:{res113.remaining_bars}, perm:{res113.perm}, reason:{res113.reason}")

    print("\n===== 测试reset重置 =====")
    wrapper.reset()
    print(f"reset之后，重新触发：")
    res200 = wrapper.tick(
        current_bar=200,
        cpi_core_yoy=3.3,
        sofr_effr_spread=4.2,
        hy_spread_chg=-0.2,
        cu_spread=12.0,
        lme_cu_5min_ret=-1.0,
        margin_hike=False,
        is_event_day=True,
        minutes_since_release=120,
        fragility_score=57.1,
        risk_gate_status="RED",
        event_surprise=-0.22,
        confidence=0.75
    )
    print(f"Bar200 | in_relief:{res200.in_temporary_relief}, remain:{res200.remaining_bars}, perm:{res200.perm}")
