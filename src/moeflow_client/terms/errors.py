# -*- coding: utf-8 -*-
"""术语库业务错误：``TermError`` 用**数值 code** 对齐线上（7003..7016 / 110 / 111 / 103 / 4024 / 4001）。

本地 API 层把 ``TermError`` 转成 ``ApiError``（body 形状 ``{code, message, ...extra}``；
数值 code 与线上/前端 ``parseTermAPIError`` / ``isTermErrorCode`` 完全兼容）。
"""
from __future__ import annotations

from typing import Any


class TermError(Exception):
    """术语库业务错误（service 层抛出；API 层映射为 HTTP 响应）。"""

    def __init__(
        self,
        status_code: int,
        code: int,
        message: str,
        *,
        detail: Any = None,
        hint: str | None = None,
        **extra: Any,
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = int(code)
        self.message = str(message)
        self.extra: dict[str, Any] = {}
        if detail is not None:
            self.extra["detail"] = detail
        if hint is not None:
            self.extra["hint"] = hint
        for key, value in extra.items():
            if value is not None:
                self.extra[key] = value

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {"code": self.code, "message": self.message, **self.extra}
        return body

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"TermError(status={self.status_code}, code={self.code}, message={self.message!r})"


# 常用错误码（与线上一致）
CODE_PERMISSION = 103
CODE_REQUEST_EMPTY = 110
CODE_REQUEST_INVALID = 111
CODE_PROJECT_NOT_EXIST = 4001

CODE_TERM_SET_NOT_EXIST = 7003
CODE_TERM_ENTRY_NOT_EXIST = 7004
CODE_SCHEME_NOT_EXIST = 7005
CODE_SCHEME_CONFLICT = 7006
CODE_SCHEME_NOT_MERGEABLE = 7007
CODE_SCHEME_NAME_CONFLICT = 7008
CODE_TERM_SET_NAME_CONFLICT = 7009
CODE_INHERIT_NOT_ALLOWED = 7010
CODE_SELECTION_INVALID = 7011
CODE_TERM_DUPLICATE = 7012
CODE_LANGUAGE_PAIR_INVALID = 7013
CODE_PROPOSAL_NOT_EXIST = 7014
CODE_PROPOSAL_STATE_INVALID = 7015
CODE_PROPOSAL_ACCEPT_CONFLICT = 7016
CODE_ONLINE_MIRROR_READONLY = 7017
CODE_SYNC_CONFLICT = 7018
CODE_TARGET_NOT_EXIST = 4024
CODE_PROJECT_SET_NOT_EXIST = 4022
