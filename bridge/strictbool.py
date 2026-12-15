# -*- coding: utf-8 -*-
"""模型 JSON 布尔字段的统一严格解析（F-005/013/013a/013b/149）。

bool("false") is True —— 字符串伪布尔会错误触发承诺、裁判写入和关系事件。
只接受原生 bool；其余一律 False。调用方不需要区分"字段缺失"与"类型错"。
"""
from __future__ import annotations


def as_bool(value) -> bool:
    """仅原生 bool 为真；字符串/数字/null/数组一律 False。"""
    return value if type(value) is bool else False
