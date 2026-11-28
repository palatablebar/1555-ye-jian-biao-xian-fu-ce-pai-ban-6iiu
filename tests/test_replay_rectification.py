import pytest

from linebeads.replay_rectification.contracts import (BLOCKED, BOTH_REQUIRED,
                                                      CORRECTION_ONLY, OVERTIME_ONLY,
                                                      PENDING, RECTIFIED, RectificationOrder,
                                                      RectificationPlan, ReplayTicket)
from linebeads.replay_rectification.service import (collect_replay_tickets,
                                                    fund_summary, plan_rectification,
                                                    rectification_evidence)

# (retro_cd, age_days, wet_pct, traffic_k, beads_g, surface_c)
DRY = (300.0, 100.0, 10.0, 20.0, 300.0, 20.0)      # cost 1，配时 1
WET = (300.0, 100.0, 60.0, 20.0, 300.0, 20.0)      # cost 1，配时 2（humidity>=55）
COLD_WET = (300.0, 100.0, 60.0, 20.0, 300.0, 4.0)  # 触发湿面低温停派


def ticket(key, *, cohort='甲区', estimate=10.0, outcome=30.0, cost=1, hits=(),
           state='观察', reason='BELOW_TRIGGER'):
    return ReplayTicket(key, cohort, estimate, outcome, cost, tuple(hits), state, reason)


def values_for(cost_slots, values=DRY):
    return {key: values for key, _ in cost_slots}


def by_key(plan, key):
    return next(order for order in plan.orders if order.key == key)


def test_originally_dispatched_over_line_tickets_are_protected():
    # 已分派且实绩超线：必须保住，不重复签整改单
    protected = ticket('P1', estimate=27.0, outcome=30.0, cost=2, hits=('LONG_SERVICE',),
                       state='已分派', reason='LONG_SERVICE')
    missed = ticket('M1', estimate=10.0, outcome=30.0, cost=1)
    plan = plan_rectification((protected, missed), {**values_for([('P1', 2)]), 'M1': DRY}, 5, 12)
    assert plan.protected == ('P1',)
    assert plan.protected_cost == 2
    assert [order.key for order in plan.orders] == ['M1']
    assert by_key(plan, 'M1').state == RECTIFIED


def test_rule_hit_missed_ticket_funds_with_reclaimed_correction_slot():
    # 额外复测已分派单纠偏腾出工位，同区漏查规则命中单仅靠纠偏即可补回
    over_tested = ticket('O1', estimate=28.0, outcome=10.0, cost=2,
                         state='已分派', reason='ABOVE_TRIGGER')
    missed = ticket('M1', estimate=12.0, outcome=30.0, cost=2, hits=('LONG_SERVICE',),
                    state='观察', reason='BELOW_TRIGGER')
    plan = plan_rectification((over_tested, missed),
                              {'O1': DRY, 'M1': DRY}, 0, 12)
    assert plan.reclaimed == ('O1',)
    assert plan.reclaimed_cost == 2
    order = by_key(plan, 'M1')
    assert order.state == RECTIFIED
    assert order.fund_kind == CORRECTION_ONLY
    assert (order.correction_slots, order.overtime_slots) == (2, 0)
    assert plan.overtime_total == 0


def test_no_rule_missed_ticket_requires_overtime_only():
    missed = ticket('M1', estimate=10.0, outcome=30.0, cost=2)
    plan = plan_rectification((missed,), values_for([('M1', 2)]), 2, 12)
    order = by_key(plan, 'M1')
    assert order.state == RECTIFIED and order.fund_kind == OVERTIME_ONLY
    assert (order.correction_slots, order.overtime_slots) == (0, 2)


def test_mixed_funding_requires_both_kinds():
    # 同区只腾出 1 个纠偏工位，规则命中漏查单需 2 个，差额必须加班
    over_tested = ticket('O1', estimate=28.0, outcome=10.0, cost=1,
                         state='已分派', reason='ABOVE_TRIGGER')
    missed = ticket('M1', estimate=12.0, outcome=30.0, cost=2, hits=('BEAD_SUPPLY',),
                    state='观察')
    plan = plan_rectification((over_tested, missed), {'O1': DRY, 'M1': DRY}, 3, 12)
    order = by_key(plan, 'M1')
    assert order.state == RECTIFIED and order.fund_kind == BOTH_REQUIRED
    assert (order.correction_slots, order.overtime_slots) == (1, 1)


def test_overtime_capacity_caps_recovery_and_keeps_balance():
    first = ticket('M1', estimate=10.0, outcome=30.0, cost=2)
    second = ticket('M2', estimate=11.0, outcome=31.0, cost=2)
    plan = plan_rectification((first, second), {'M1': DRY, 'M2': DRY}, 3, 12)
    assert plan.overtime_total == 2
    assert by_key(plan, 'M1').state == RECTIFIED
    pending = by_key(plan, 'M2')
    assert pending.state == PENDING and pending.reason == 'OVERTIME_QUOTA_REACHED'
    # 候补单不预占工位
    assert (pending.correction_slots, pending.overtime_slots) == (0, 0)
    summary = {row['核对项']: row['工位'] for row in fund_summary(plan)}
    assert summary['班长追加工位'] == 3
    assert summary['追加工位结余'] == 1


def test_reclaimed_slots_are_scoped_to_same_cohort():
    over_tested = ticket('O1', cohort='甲区', estimate=28.0, outcome=10.0, cost=2,
                         state='已分派', reason='ABOVE_TRIGGER')
    missed_other = ticket('M1', cohort='乙区', estimate=12.0, outcome=30.0, cost=2,
                          hits=('LONG_SERVICE',), state='观察')
    plan = plan_rectification((over_tested, missed_other),
                              {'O1': DRY, 'M1': DRY}, 0, 12)
    # 甲区腾出的工位不能给乙区，无加班时漏查单只能候补
    order = by_key(plan, 'M1')
    assert order.state == PENDING and order.correction_slots == 0
    ledger = {g.cohort: g for g in plan.group_ledger}
    assert ledger['甲区'].correction_balance == 2
    assert ledger['乙区'].correction_balance == 0


def test_timing_cap_blocks_extra_rectification():
    # 两张保住湿面单各占 2 配时（合计 4），再来一张需 2 配时的湿面漏查单即超每路线 5 上限
    protected_a = ticket('P1', estimate=27.0, outcome=30.0, cost=1,
                         state='已分派', reason='LONG_SERVICE')
    protected_b = ticket('P2', estimate=26.0, outcome=29.0, cost=1,
                         state='已分派', reason='LONG_SERVICE')
    blocked_miss = ticket('M1', estimate=10.0, outcome=30.0, cost=1)
    plan = plan_rectification((protected_a, protected_b, blocked_miss),
                              {'P1': WET, 'P2': WET, 'M1': WET}, 10, 12)
    order = by_key(plan, 'M1')
    assert order.state == BLOCKED and order.reason == 'RETROREFLECTOMETER_QUOTA'


def test_hard_suspension_ticket_is_never_rectified():
    suspended = ticket('S1', estimate=10.0, outcome=30.0, cost=1,
                       hits=('WET_LOW_LIGHT',), state='暂停', reason='WET_LOW_LIGHT')
    plan = plan_rectification((suspended,), {'S1': COLD_WET}, 10, 12)
    assert plan.orders == ()


def test_input_order_does_not_change_rectification():
    tickets = [ticket(f'M{i}', estimate=10.0 + i, outcome=30.0, cost=1) for i in range(5)]
    values = {t.key: DRY for t in tickets}
    forward = plan_rectification(tuple(tickets), values, 3, 12)
    backward = plan_rectification(tuple(reversed(tickets)), values, 3, 12)
    assert forward == backward
    assert [o.key for o in forward.orders] == sorted(o.key for o in forward.orders)


def test_recovery_never_dispatches_more_than_missed_over_line():
    # 无漏查时不产生任何整改单，资金保持结余
    fine = ticket('F1', estimate=10.0, outcome=5.0, state='观察')
    plan = plan_rectification((fine,), {'F1': DRY}, 5, 12)
    assert plan.orders == ()
    assert plan.overtime_total == 0 and plan.correction_total == 0


def test_invalid_overtime_capacity_rejected():
    with pytest.raises(ValueError, match='追加工位'):
        plan_rectification((), {}, -1, 12)
    with pytest.raises(ValueError, match='追加工位'):
        plan_rectification((), {}, 61, 12)


def test_evidence_rows_reconcile_with_plan_totals():
    missed = ticket('M1', estimate=10.0, outcome=30.0, cost=2)
    plan = plan_rectification((missed,), {'M1': DRY}, 2, 12)
    rows = rectification_evidence(plan)
    assert rows[0]['单号'] == 'M1' and rows[0]['凭证类别'] == OVERTIME_ONLY
    used = sum(row['占用纠偏工位'] + row['占用追加工位'] for row in rows
               if row['整改处置'] == RECTIFIED)
    assert used == plan.correction_total + plan.overtime_total


def test_pending_rectification_order_cannot_hold_slots():
    with pytest.raises(ArithmeticError):
        RectificationOrder('X', '甲区', 10.0, 30.0, 2, (), '观察', PENDING,
                           'OVERTIME_QUOTA_REACHED', OVERTIME_ONLY, 0, 1, 2)


def test_plan_conservation_invariant():
    protected = ticket('P1', estimate=27.0, outcome=30.0, cost=1, state='已分派',
                       reason='LONG_SERVICE')
    missed = ticket('M1', estimate=10.0, outcome=30.0, cost=1)
    plan = plan_rectification((protected, missed), {'P1': DRY, 'M1': DRY}, 4, 12)
    admitted = sum(o.cost for o in plan.orders if o.state == RECTIFIED)
    assert admitted == plan.correction_total + plan.overtime_total
    assert isinstance(plan, RectificationPlan)
