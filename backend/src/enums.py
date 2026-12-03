from enum import StrEnum


class Role(StrEnum):
    ANALYST = "analyst"
    REVIEWER = "reviewer"
    READER = "reader"


class RunState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class Verdict(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


class MeteringBatchState(StrEnum):
    OPEN = "open"
    SEALED = "sealed"


class CardState(StrEnum):
    OFFERED = "offered"   # 牌已发出，尚未接牌
    CLAIMED = "claimed"   # 已交班领牌
    MEASURED = "measured" # 已录入实耗
    VOID = "void"         # 未接牌的位被新档抽签替换


class CardSelection(StrEnum):
    LOTTERY = "lottery"          # 残墨档保留的抽签位
    DISAGREEMENT = "disagreement"  # 袋装成员预报分歧最大的版


class DeferredStatus(StrEnum):
    PENDING = "pending"
    ALLOCATED = "allocated"


class DeferredReason(StrEnum):
    CAPACITY_SHORTAGE = "capacity_shortage"
    SLOTS_FULL_CLAIMED = "slots_full_claimed"
