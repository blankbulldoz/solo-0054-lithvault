"""镜像盘应急复制计划（主盘掉线前的恢复优先级选择）。

只有主盘掉线后能完全从镜像盘恢复的对象才计入收益：对象的每个块要么
镜像盘上已有可信副本，要么能在主盘找到可信来源复制过去。主盘疑似坏块、
镜像盘已有的免费块、多个对象共享的大块都会在计划阶段统一核算。
"""
from .models import BlockView, DiskLayout, ObjectSpec, PlanRequest
from .planner import build_plan
from .executor import apply_plan
from .solver import ExactLimit, SolveOutcome

__all__ = [
    'BlockView', 'DiskLayout', 'ObjectSpec', 'PlanRequest',
    'build_plan', 'apply_plan', 'ExactLimit', 'SolveOutcome',
]
