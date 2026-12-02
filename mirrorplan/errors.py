"""镜像计划专用错误类型。"""


class MirrorPlanError(Exception):
    """镜像计划基础错误。"""


class PlanInputError(MirrorPlanError):
    """请求参数或清单本身不合法（与盘面变化无关）。"""


class PlanStaleError(MirrorPlanError):
    """执行前重新核验发现计划依据的盘面已经变化。"""

    def __init__(self, message, changes=None):
        super().__init__(message)
        self.changes = changes or []


class BudgetExceededError(MirrorPlanError):
    """执行时镜像盘剩余空间不足以完成计划。"""
