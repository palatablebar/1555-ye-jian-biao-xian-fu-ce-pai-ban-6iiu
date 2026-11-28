from collections import defaultdict
from dataclasses import replace

from ..retrocheck_slots.constraints import apply_retrocheck_slots
from ..retrocheck_slots.service import expected_load, signals
from .contracts import (BLOCKED, BOTH_REQUIRED, CORRECTION_ONLY, GroupLedger,
                        OVERTIME_ONLY, PENDING, RECTIFIED, RectificationOrder,
                        RectificationPlan, ReplayTicket, RISK_LINE)

# 与 retrocheck_slots.constraints 当夜配时完全一致的路线配时上限
TIMING_CAP = 5


def replay_ticket(assessment):
    """从回放评估构造回放单，处置态取当夜试算结论（无成熟实绩返回 None）。"""
    raw = assessment.raw
    if raw.outcome is None or not raw.observed:
        return None
    hits = signals(raw.input_values, assessment.estimate, raw.missing)
    cost = expected_load(raw.input_values)
    return ReplayTicket(raw.key, raw.cohort, round(assessment.estimate, 4), raw.outcome, cost,
                        tuple(notice.rule_id for notice in hits),
                        _trial_state(assessment, hits),
                        hits[0].rule_id if hits else
                        ('ABOVE_TRIGGER' if assessment.estimate >= RISK_LINE else 'BELOW_TRIGGER'))


def _trial_state(assessment, hits):
    if hits and hits[0].hard:
        return '暂停'
    if assessment.uncertain:
        return '人工判读'
    if hits or assessment.estimate >= RISK_LINE:
        return '候选'
    return '观察'


def collect_replay_tickets(assessments, trial_plan=None):
    """
    汇总有成熟实绩的回放单。提供 trial_plan 时以当夜试算的真实处置态（已分派/候补/观察等）
    覆盖评估态，使整改凭证能逐单对上试算派工。
    """
    tickets = []
    trial_jobs = {job.key: job for job in trial_plan.jobs} if trial_plan is not None else {}
    for assessment in assessments:
        ticket = replay_ticket(assessment)
        if ticket is None:
            continue
        if ticket.key in trial_jobs:
            job = trial_jobs[ticket.key]
            ticket = replace(ticket, state=job.state, reason=job.reason, cost=job.cost)
        tickets.append(ticket)
    if len({item.key for item in tickets}) != len(tickets):
        raise ValueError('回放单据编号重复')
    return tuple(tickets)


class _Probe:
    """apply_retrocheck_slots 需要的最小路段对象（job + assessment.raw.input_values）。"""
    __slots__ = ('job', 'assessment')

    def __init__(self, ticket, values):
        self.job = ticket
        self.assessment = type('ProbeAssessment', (), {'raw': type('Raw', (), {'input_values': values})()})()


def timing_verdict(ticket, values, route_used):
    """复刻当夜停派与配时规则，含已保住单的配时累计；放行返回 None，否则返回原因码。"""
    verdict = {}

    def admit(_order):
        verdict['reason'] = None
        return True

    def wait(_order, reason, _summary):
        verdict['reason'] = reason

    # 预置该路线已被保住实绩超线单占用的配时
    probe = _Probe(ticket, values)
    apply_retrocheck_slots([probe], admit, wait, initial_usage={ticket.cohort: route_used})
    return verdict['reason']


def _urgency(ticket):
    # 漏查偏差越大越优先，再以单号收口，保证任意输入顺序结论一致
    return (-(ticket.outcome - ticket.estimate), ticket.key)


def plan_rectification(tickets, values_by_key, overtime_capacity, group_quota, base_capacity=0):
    """
    对回放漏查单签发整改单。

    资金两类：额外复测单被纠偏腾出的工位（同作业区留用）与班长追加工位。
    原先查到且当夜已分派的实绩超线单一律保留，绝不挤掉。
    """
    if type(overtime_capacity) is not int or not 0 <= overtime_capacity <= 60:
        raise ValueError('追加工位须是 0 至 60 的整数')
    if type(group_quota) is not int or group_quota < 1:
        raise ValueError('分区配时额度须为正整数')
    if type(base_capacity) is not int or base_capacity < 0:
        raise ValueError('基础工位额度须为非负整数')

    protected = tuple(sorted(
        item.key for item in tickets
        if item.originally_dispatched and item.actual_over_line))
    # 额外复测（估计超线、实绩未超线）且当夜已分派：纠偏后腾出工位，分区留用
    over_tested = [item for item in tickets
                   if item.originally_dispatched and item.predicted_over_line and not item.actual_over_line]
    reclaimed = tuple(sorted(item.key for item in over_tested))

    reclaimed_by_group = defaultdict(int)
    for item in over_tested:
        reclaimed_by_group[item.cohort] += item.cost

    correction = defaultdict(int)
    overtime = defaultdict(int)
    overtime_total = 0
    timing_used = defaultdict(int)
    # 保住的实绩超线单先占用当夜配时
    for item in tickets:
        if item.key in protected:
            timing_used[item.cohort] += _required_slots(values_by_key[item.key])

    groups = sorted({item.cohort for item in tickets})
    ledger_index = {group: GroupLedger(group, reclaimed_by_group[group], 0, 0, group_quota)
                    for group in groups}

    # 暂停单（硬规则）不进整改排班；当班已分派的漏查单已由原方案覆盖，只需保住、不重复签单。
    # 真正要补的是当夜没排上工位的漏查单。
    missed = [item for item in tickets
              if item.missed and item.state != '暂停' and not item.originally_dispatched]
    covered = tuple(sorted(item.key for item in tickets
                           if item.missed and item.originally_dispatched))
    ordered = sorted(missed, key=lambda item: (not item.rule_hits, *_urgency(item)))

    orders = []
    for ticket in ordered:
        values = values_by_key[ticket.key]
        route = ticket.cohort
        block = timing_verdict(ticket, values, timing_used[route])
        if block is not None:
            orders.append(_order(ticket, BLOCKED, block, 0, 0))
            continue

        need = ticket.cost
        overtime_room = min(overtime_capacity - overtime_total,
                            ledger_index[route].overtime_cap - overtime[route])

        if ticket.rule_hits:
            # 规则命中本就够候选：先花同区纠偏工位，不足再申请加班
            from_reclaim = min(need, reclaimed_by_group[route] - correction[route])
            rest = need - from_reclaim
            take_overtime = min(rest, overtime_room)
            from_overtime = take_overtime
            if from_reclaim + from_overtime != need:
                reason = ('OVERTIME_QUOTA_REACHED' if rest > take_overtime
                          else 'CORRECTION_SLOT_REACHED')
                orders.append(_order(ticket, PENDING, reason, 0, 0))
                continue
        else:
            # 无规则命中、模型又在线下：只能靠班长追加工位
            from_reclaim = 0
            from_overtime = min(need, overtime_room)
            if from_overtime != need:
                orders.append(_order(ticket, PENDING, 'OVERTIME_QUOTA_REACHED', 0, 0))
                continue

        correction[route] += from_reclaim
        overtime[route] += from_overtime
        overtime_total += from_overtime
        timing_used[route] += _required_slots(values)
        kind = (CORRECTION_ONLY if from_overtime == 0 else
                OVERTIME_ONLY if from_reclaim == 0 else BOTH_REQUIRED)
        orders.append(_order(ticket, RECTIFIED, 'MISSED_OVER_LINE',
                             from_reclaim, from_overtime, kind))

    group_ledger = tuple(replace(ledger_index[group],
                                 correction_used=correction[group],
                                 overtime_used=overtime[group])
                         for group in groups)
    return RectificationPlan(
        tuple(sorted(orders, key=lambda item: item.key)),
        protected, covered, reclaimed, base_capacity, overtime_capacity,
        sum(correction.values()), overtime_total,
        sum(item.cost for item in tickets if item.key in protected),
        group_ledger, TIMING_CAP)


def _required_slots(values):
    _, _, humidity, cars, _, _ = values
    return 2 if humidity >= 55 or cars >= 52 else 1


def _order(ticket, state, reason, from_reclaim, from_overtime, kind=None):
    if kind is None:
        if from_reclaim and from_overtime:
            kind = BOTH_REQUIRED
        elif from_reclaim:
            kind = CORRECTION_ONLY
        elif from_overtime:
            kind = OVERTIME_ONLY
        else:
            # 未排单按其资金需求归属：有规则命中可走纠偏，否则只能加班
            kind = CORRECTION_ONLY if ticket.rule_hits else OVERTIME_ONLY
    return RectificationOrder(ticket.key, ticket.cohort, ticket.estimate, ticket.outcome,
                              ticket.cost, ticket.rule_hits, ticket.state, state, reason, kind,
                              from_reclaim, from_overtime, ticket.cost)


def rectification_evidence(plan):
    """对上试算派工的凭证行：逐单标明资金来源与两类工位占用。"""
    rows = []
    for order in plan.orders:
        rows.append({'单号': order.key, '作业区': order.cohort, '当夜处置': order.original_state,
                     '整改处置': order.state, '实绩': round(order.outcome, 4),
                     '原估计': order.estimate, '工位用量': order.cost, '凭证类别': order.fund_kind,
                     '占用纠偏工位': order.correction_slots, '占用追加工位': order.overtime_slots,
                     '未排原因': '' if order.state == RECTIFIED else order.reason,
                     '命中规则': '、'.join(order.rule_hits) or '—'})
    return rows


def fund_summary(plan):
    return [
        {'核对项': '当夜基础工位额度', '数量': None, '工位': plan.base_capacity},
        {'核对项': '保住的实绩超线单', '数量': len(plan.protected), '工位': plan.protected_cost},
        {'核对项': '规则命中已覆盖漏查单', '数量': len(plan.covered), '工位': None},
        {'核对项': '额外复测纠偏腾出工位', '数量': len(plan.reclaimed), '工位': plan.reclaimed_cost},
        {'核对项': '已用纠偏工位', '数量': None, '工位': plan.correction_total},
        {'核对项': '班长追加工位', '数量': None, '工位': plan.overtime_capacity},
        {'核对项': '已用追加工位', '数量': None, '工位': plan.overtime_total},
        {'核对项': '追加工位结余', '数量': None,
         '工位': plan.overtime_capacity - plan.overtime_total},
        {'核对项': '整改已排单量', '数量': sum(1 for o in plan.orders if o.state == RECTIFIED),
         '工位': sum(o.cost for o in plan.orders if o.state == RECTIFIED)},
        {'核对项': '整改候补/受阻', '数量': sum(1 for o in plan.orders if o.state != RECTIFIED),
         '工位': sum(o.cost for o in plan.orders if o.state != RECTIFIED)},
    ]
