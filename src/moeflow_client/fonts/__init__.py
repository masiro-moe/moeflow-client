# -*- coding: utf-8 -*-
"""字体相关（**只在客户端**）：name 表解析、名称归一化、字体签名。

字体文件永不上传（``00-决策清单.md`` §L19）；这里产出的是字符串与哈希。
"""

from __future__ import annotations

__all__ = ["name", "script_classify"]