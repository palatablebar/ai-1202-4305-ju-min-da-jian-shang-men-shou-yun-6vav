from dataclasses import replace

from bulkyround.area_quota.planner import (
    QuotaPlan,
    apply_area_quota,
    summarize_quota,
)
from bulkyround.lift_constraints.contracts import allow, refuse
from bulkyround.service_radius.contracts import Hit
from tests import Workspace


def hit(key, group, revision=1):
    row = {'key': key, 'group': group, 'label': key, 'revision': revision,
           'opens': 1000, 'closes': 9000, 'fields': {'truck': 'truck-' + group}}
    return Hit(row=row, score=1.0, routes=('lexical',), overlap=('家具',), edition=1)


def promised(key, group, finish, rank_score=1.0):
    return allow(hit(key, group), 'WINDOW_PROMISABLE', -float(finish),
                 arrival=finish - 600, finish=finish, handing_minutes=10,
                 truck='truck-' + group, spare_kg=20.0)


class TestAreaQuotaPlanner(Workspace):
    def lineup(self):
        # 同片区最快的三班排在前面，邻区随后。
        return (
            promised('north-1', 'north', 2000),
            promised('north-2', 'north', 2100),
            promised('north-3', 'north', 2200),
            promised('south-1', 'south', 2300),
            promised('south-2', 'south', 2400),
        )

    def test_without_plan_natural_order_is_kept(self):
        ordered, ledger = apply_area_quota(self.lineup(), None)
        self.assertEqual([d.hit.row['key'] for d in ordered],
                         ['north-1', 'north-2', 'north-3', 'south-1', 'south-2'])
        self.assertEqual(ledger, {})

    def test_neighbor_takes_front_when_home_area_quota_is_capped(self):
        plan = QuotaPlan(front_slots=3, areas={'north': 2, 'south': 2})
        ordered, ledger = apply_area_quota(self.lineup(), plan)
        self.assertEqual([d.hit.row['key'] for d in ordered],
                         ['north-1', 'north-2', 'south-1', 'north-3', 'south-2'])
        # 让档必须在回执里写清去向：north-3 把第三的位置让给 south-1。
        self.assertEqual(ledger['north-3']['disposition'], 'YIELDED_FRONT_SLOT')
        self.assertEqual(ledger['north-3']['yielded_to'], 'south-1')
        self.assertEqual(ledger['north-3']['home_area'], 'north')
        # south-1 用的是本片区保留席位。
        self.assertEqual(ledger['south-1']['disposition'], 'HOME_AREA_SLOT')
        self.assertEqual(ledger['south-1']['quota_position'], 3)

    def test_unused_quota_is_lent_not_left_blank(self):
        plan = QuotaPlan(front_slots=5, areas={'north': 3, 'south': 2})
        lineup = (
            promised('north-1', 'north', 2000),
            promised('south-1', 'south', 2100),
            promised('south-2', 'south', 2200),
            promised('south-3', 'south', 2300),
            promised('south-4', 'south', 2400),
        )
        ordered, ledger = apply_area_quota(lineup, plan)
        self.assertEqual([d.hit.row['key'] for d in ordered],
                         ['north-1', 'south-1', 'south-2', 'south-3', 'south-4'])
        # 北区只用掉 1 个名额，剩余 2 个借给南区，而不是留空。
        summary = summarize_quota(ordered, ledger, plan)['area_quota']
        self.assertEqual(summary['lent'], {'north': 2})
        self.assertEqual(summary['vacant_slots'], 0)
        self.assertEqual(ledger['south-3']['disposition'], 'BORROWED_FRONT_SLOT')
        self.assertEqual(ledger['south-3']['borrowed_from'], 'north')
        self.assertEqual(ledger['south-4']['borrowed_from'], 'north')

    def test_slots_stay_vacant_when_no_neighbor_can_fill_them(self):
        plan = QuotaPlan(front_slots=4, areas={'north': 2, 'south': 2})
        lineup = (promised('north-1', 'north', 2000),
                  promised('north-2', 'north', 2100))
        ordered, ledger = apply_area_quota(lineup, plan)
        summary = summarize_quota(ordered, ledger, plan)['area_quota']
        self.assertEqual(summary['vacant_slots'], 2)
        self.assertEqual(summary['lent'], {})

    def test_over_wait_trips_never_consume_quota(self):
        plan = QuotaPlan(front_slots=2, areas={'north': 2}, resident_wait_limit_sec=900)
        late = replace(promised('north-late', 'north', 3000),
                       details={'arrival': 2400, 'finish': 3000, 'handing_minutes': 10,
                                'truck': 'truck-north', 'spare_kg': 1.0})
        early = promised('north-1', 'north', 1500)
        ordered, ledger = apply_area_quota((early, late), plan, request_at=1000)
        keys = [d.hit.row['key'] for d in ordered]
        # 超时班次不占名额：它排在可承诺班次之后，且台账标注 OMITTED_OVER_WAIT_LIMIT。
        self.assertEqual(keys, ['north-1', 'north-late'])
        self.assertEqual(ledger['north-late']['disposition'], 'OMITTED_OVER_WAIT_LIMIT')
        self.assertNotIn('quota_position', ledger['north-late'])
        summary = summarize_quota(ordered, ledger, plan)['area_quota']
        self.assertEqual(summary['over_wait_limit'], ['north-late'])
        self.assertEqual(summary['rendered_in_plan'], 1)

    def test_refused_trips_pass_through_without_ledger_entry(self):
        plan = QuotaPlan(front_slots=2, areas={'north': 2})
        denied = refuse(hit('north-x', 'north'), 'LOADING_EXCEEDS_PICKUP_WINDOW', finishes_at=9999)
        good = promised('north-1', 'north', 1500)
        ordered, ledger = apply_area_quota((good, denied), plan)
        self.assertEqual([d.hit.row['key'] for d in ordered], ['north-1', 'north-x'])
        self.assertNotIn('north-x', ledger)

    def test_summary_reports_quotas_and_balance(self):
        plan = QuotaPlan(front_slots=3, areas={'north': 2, 'south': 2})
        ordered, ledger = apply_area_quota(self.lineup(), plan)
        summary = summarize_quota(ordered, ledger, plan)['area_quota']
        self.assertEqual(summary['front_slots'], 3)
        self.assertEqual(summary['quotas'], {'north': 2, 'south': 2})
        self.assertEqual(summary['rendered_in_plan'], 3)
        self.assertEqual(summary['used'], {'north': 2, 'south': 1})
