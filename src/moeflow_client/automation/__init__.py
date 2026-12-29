"""自动化流水线的本地扩展模块（task-124：流程预设存储 / 默认提示词）。

当前包含：
* `presets.py` —— 流程预设 `flow_presets.json` 的存储、校验、默认提示词、prompt 格式要求拼装。
"""

from .presets import FlowPresetStore
from .step_configs import StepConfigStore

__all__ = ["FlowPresetStore", "StepConfigStore"]
