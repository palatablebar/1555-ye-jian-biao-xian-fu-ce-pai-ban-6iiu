from dataclasses import dataclass

RISK_LINE = 25

# 凭证资金来源：仅靠纠偏腾出的工位 / 仅占用追加工位 / 两者都缺不得
CORRECTION_ONLY = '仅纠偏'
OVERTIME_ONLY = '仅加工位'
BOTH_REQUIRED = '纠偏并加工位'

FUND_KINDS = (CORRECTION_ONLY, OVERTIME_ONLY, BOTH_REQUIRED)

# 整改单处置状态
RECTIFIED = '整改已排'
PENDING = '整改候补'
BLOCKED = '整改受阻'


@dataclass(frozen=True, slots=True)
class ReplayTicket:
    """回放窗口里一张有成熟实绩的夜测单，携带当夜试算处置。"""
    key: str
    cohort: str
    estimate: float
    outcome: float
    cost: int
    rule_hits: tuple[str, ...]
    state: str
    reason: str

    @property
    def actual_over_line(self) -> bool:
        return self.outcome >= RISK_LINE

    @property
    def predicted_over_line(self) -> bool:
        return self.estimate >= RISK_LINE

    @property
    def missed(self) -> bool:
        """模型判在线下、实绩却超线，即回放漏查。"""
        return self.predicted_over_line is False and self.actual_over_line

    @property
    def originally_dispatched(self) -> bool:
        return self.state == '已分派'


@dataclass(frozen=True, slots=True)
class RectificationOrder:
    key: str
    cohort: str
    estimate: float
    outcome: float
    cost: int
    rule_hits: tuple[str, ...]
    original_state: str
    state: str
    reason: str
    fund_kind: str
    correction_slots: int
    overtime_slots: int
    timing_slots: int

    def __post_init__(self):
        if self.fund_kind not in FUND_KINDS:
            raise ValueError('整改凭证的资金来源分类无效')
        if self.correction_slots < 0 or self.overtime_slots < 0 or self.timing_slots < 0:
            raise ValueError('工位占用不能为负')
        if self.state == RECTIFIED:
            if self.correction_slots + self.overtime_slots != self.cost:
                raise ArithmeticError('纠偏与追加工位之和须等于整单用量')
        elif self.correction_slots or self.overtime_slots:
            raise ArithmeticError('未排进工位的整改单不得预占工位')
        if self.fund_kind == CORRECTION_ONLY and self.overtime_slots:
            raise ArithmeticError('仅纠偏凭证不能占用追加工位')
        if self.fund_kind == OVERTIME_ONLY and self.correction_slots:
            raise ArithmeticError('仅加工位凭证不能占用纠偏工位')
        if self.fund_kind == BOTH_REQUIRED and self.state == RECTIFIED \
                and not (self.correction_slots and self.overtime_slots):
            raise ArithmeticError('两类都缺不得的凭证须同时占用两种工位')


@dataclass(frozen=True, slots=True)
class GroupLedger:
    cohort: str
    reclaimed: int
    correction_used: int
    overtime_used: int
    overtime_cap: int

    @property
    def correction_balance(self) -> int:
        return self.reclaimed - self.correction_used

    @property
    def overtime_balance(self) -> int:
        return self.overtime_cap - self.overtime_used


@dataclass(frozen=True, slots=True)
class RectificationPlan:
    orders: tuple[RectificationOrder, ...]
    protected: tuple[str, ...]
    covered: tuple[str, ...]
    reclaimed: tuple[str, ...]
    base_capacity: int
    overtime_capacity: int
    correction_total: int
    overtime_total: int
    protected_cost: int
    group_ledger: tuple[GroupLedger, ...]
    timing_cap: int

    def __post_init__(self):
        if self.correction_total > self.reclaimed_cost:
            raise ArithmeticError('纠偏工位不能超过额外复测腾出的额度')
        if self.overtime_total > self.overtime_capacity:
            raise ArithmeticError('加班工位不能超过班长追加额度')
        admitted = sum(order.cost for order in self.orders if order.state == RECTIFIED)
        if admitted != self.correction_total + self.overtime_total:
            raise ArithmeticError('已排整改单用量与两类工位之和不符')
        for ledger in self.group_ledger:
            if ledger.correction_used > ledger.reclaimed or ledger.overtime_used > ledger.overtime_cap:
                raise ArithmeticError('分区工位台账越界')

    @property
    def reclaimed_cost(self) -> int:
        return sum(ledger.reclaimed for ledger in self.group_ledger)

    @property
    def protected_keys(self) -> frozenset[str]:
        return frozenset(self.protected)
