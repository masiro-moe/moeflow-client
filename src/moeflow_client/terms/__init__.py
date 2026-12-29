# -*- coding: utf-8 -*-
"""客户端本地术语库（task-46）：SQLite 数据层 + resolver + 候选箱 + 项目集方案 + 同步。

模块划分：
- ``normalize``：归一化/校验常量（source_key / dedupe_key / 类别枚举）
- ``db``：add-only DDL + ``ensure_tables``
- ``records``：行 → API DTO（与线上 v1 同构）
- ``service``：术语集/条目/候选/方案/选择/resolver 的业务函数（不依赖 FastAPI，
  term-llm 的 automation runner 可直接 ``from moeflow_client.terms.service import ...``）
- ``sync``：映射、``term_outbox``、推/拉、冲突、状态（ServerClient 调线上 A/B/C/D）
"""
from __future__ import annotations

__all__ = ["db", "normalize", "records", "service", "sync"]
