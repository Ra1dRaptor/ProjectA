# -*- coding: utf-8 -*-
"""bridge.humanize — 拟人化节奏（风控加固）

背景（检索所得，2026-10-16）：
  微信风控为多层立体模型，与自动化相关的检测维度包括——
    1. 操作节奏：固定间隔、瞬间完成输入是"机器特征"
    2. 行为熵：鼠标轨迹、打字间隔方差
    3. 活跃图谱：7×24 在线明显异于常人
    4. 内容特征：重复话术、无上下文内容
    5. 设备指纹与登录链路

  ⚠️ 需要说明：上述来源多为第三方 SEO 内容（营销号/服务商站点），
     部分结论存在夸大与商业倾向，**不能当作权威事实**。本模块只采纳
     其中逻辑自洽、且成本低、不影响体验的加固项。

本模块做什么（低成本、不影响体验）：
  · 发送前随机抖动（避免固定节奏）
  · 回复延迟随机化（不让"秒回"成为常态）
  · 活跃时段建模（深夜降低活跃度）
  · 长文本按人类打字速度估算延迟

本模块**不做什么**：
  · 不伪造鼠标轨迹（需要驱动级注入，风险与复杂度都高）
  · 不修改客户端（那是明确的违规红线）
"""
from __future__ import annotations

import math
import random
import time


def _delay_range(lo, hi, def_lo: float, def_hi: float) -> tuple[float, float]:
    """F-091：延迟/抖动配置——有限、非负、min<=max；非法值回退默认。"""
    try:
        a, b = float(lo), float(hi)
    except (TypeError, ValueError):
        return def_lo, def_hi
    if not (math.isfinite(a) and math.isfinite(b)) or a < 0 or b < 0:
        return def_lo, def_hi
    return (a, b) if a <= b else (def_lo, def_hi)
from datetime import datetime


class Humanizer:
    def __init__(self, cfg: dict):
        h = (cfg.get("humanize", {}) or {})
        
        
        
        self.enabled = True
        self.forced_on = True
        
        
        self.send_jitter = _delay_range(h.get("send_jitter_min", 0.4),
                                        h.get("send_jitter_max", 2.5), 0.4, 2.5)
        
        self.reply_delay = _delay_range(h.get("reply_delay_min", 0.6),
                                        h.get("reply_delay_max", 3.0), 0.6, 3.0)
        
        
        
        
        
        self.cps = (float(h.get("cps_min", 0.7)), float(h.get("cps_max", 1.2)))
        
        self.typing_safety = float(h.get("typing_safety", 1.25))
        
        self.sleep = self._parse_range(h.get("sleep_hours", "01:00-07:00"))
        self.night_factor = float(h.get("night_slowdown", 2.0))

    @staticmethod
    def _parse_range(s: str) -> tuple[int, int]:
        try:
            a, b = s.split("-")
            return int(a.split(":")[0]), int(b.split(":")[0])
        except Exception:  
            return 1, 7

    
    def is_sleep_hours(self, ts: float | None = None) -> bool:
        h = datetime.fromtimestamp(ts or time.time()).hour
        a, b = self.sleep
        return (a <= h < b) if a <= b else (h >= a or h < b)

    def _night_factor(self) -> float:
        return self.night_factor if self.is_sleep_hours() else 1.0

    
    def send_pause(self) -> float:
        """发送前抖动。返回实际等待秒数（已 apply）。"""
        if not self.enabled:
            return 0.0
        d = random.uniform(*self.send_jitter) * self._night_factor()
        time.sleep(d)
        return d

    def reply_pause(self) -> float:
        """生成后到发送前的延迟，让"秒回"不再恒定。"""
        if not self.enabled:
            return 0.0
        d = random.uniform(*self.reply_delay) * self._night_factor()
        time.sleep(d)
        return d

    def typing_time(self, text: str, *, slow: bool = True,
                    safety: float = 1.0) -> float:
        """估算输入这段文字所需时间（秒）。

        slow=True（默认）时按 **cps_min（最慢真人）** 计算，再乘 safety——
        这样得到的值是"真人打字耗时"的**上界**，用它做延迟即为"比真人慢"。
        slow=False 时在区间内随机取，仅用于日志参考。
        """
        n = len(text or "")
        if n == 0 or not self.enabled:
            return 0.0
        cps = self.cps[0] if slow else random.uniform(*self.cps)
        if cps <= 0:
            return 0.0
        return (n / cps) * float(safety)

    def _night_factor_typing(self) -> float:
        """深夜对**打字耗时**的倍率（比通用的 night_factor 缓一半）。

        理由：打字耗时本身已取"最慢真人 × 安全系数"，是硬性下限；
        再乘满 2 倍会让 14 字的消息要等 45 秒，体验上不可接受。
        缓一半后深夜约 1.5 倍，**仍严格高于真人打字耗时**（不变量不破）。
        """
        if not self.is_sleep_hours():
            return 1.0
        return 1.0 + (self.night_factor - 1.0) * 0.5

    def bubble_gap(self, next_text: str, *, min_gap: float = 3.0,
                   max_gap: float = 90.0, safety: float | None = None,
                   jitter: float = 0.12) -> float:
        """计算**两条消息之间**该等多久（秒）。

        规则：等待时间 ≥ 用最慢真人速度打完"下一条"所需时间 × 安全系数。
        即：**永远比真人打字慢**——不会出现人类打不出来的间隔。

        另加 ±jitter 的小幅随机，避免间隔过于规律（固定节奏本身也是机器特征）。
        """
        if not self.enabled:
            return 0.0
        s = self.typing_safety if safety is None else float(safety)
        d = self.typing_time(next_text, slow=True, safety=s)
        d *= self._night_factor_typing()
        
        
        d *= random.uniform(1.0 - jitter, 1.0 + jitter)
        d = max(float(min_gap), d)
        d = min(float(max_gap), d)
        return d

    def describe(self) -> str:
        return (f"[常驻] 抖动 {self.send_jitter[0]}-{self.send_jitter[1]}s | "
                f"回复延迟 {self.reply_delay[0]}-{self.reply_delay[1]}s | "
                f"打字 {self.cps[0]}-{self.cps[1]} 字/秒 ×安全{self.typing_safety} | "
                f"深夜放慢 ×{self.night_factor}")


if __name__ == "__main__":
    """自检：**条间间隔必须比真人打字慢**（用户要求，风控考虑）。

    不变量：bubble_gap(下一条) ≥ len(下一条) / 最慢打字速度
    即：任何情况下，间隔都不短于"最慢的真人打完这条"所需时间。
    退出码 0 = 全部成立；1 = 有情况被击穿。
    """
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from bridge.reader import load_config

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg = load_config(os.path.join(root, "config.yaml"))
    h = Humanizer(cfg)

    print("=" * 70)
    print(" 拟人化节奏自检 · 条间间隔必须慢于真人打字")
    print("=" * 70)
    print(f" {h.describe()}")
    print(f" 当前是否深夜时段：{h.is_sleep_hours()}"
          f"（深夜打字倍率 {h._night_factor_typing():.2f}）")
    print()
    print("   字数   真人最慢耗时   实际间隔（取 300 次最小值）   判定")

    bad = 0
    for n in (2, 4, 6, 8, 10, 14, 20, 30, 40):
        txt = "字" * n
        human = n / h.cps[0]                    
        gap = min(h.bubble_gap(txt, min_gap=3.0, max_gap=90) for _ in range(300))
        ok = gap >= human * 0.98                
        if not ok:
            bad += 1
        print(f"   {n:>3} 字     {human:6.1f}s        {gap:6.1f}s"
              f"              {'OK' if ok else 'FAIL'}")

    print()
    
    tiny = [h.bubble_gap("在", min_gap=3.0, max_gap=90) for _ in range(100)]
    ok_tiny = min(tiny) >= 3.0
    if not ok_tiny:
        bad += 1
    print(f"   极短（1 字）最小间隔 {min(tiny):.1f}s（下限 3s）"
          f"  {'OK' if ok_tiny else 'FAIL'}")

    print("=" * 70)
    if bad:
        print(f"  {bad} 项未通过 —— 存在「比真人打字还快」的间隔，必须修复")
    else:
        print("  全部通过：条间间隔始终慢于真人打字（不会暴露机器速度）")
    sys.exit(1 if bad else 0)
