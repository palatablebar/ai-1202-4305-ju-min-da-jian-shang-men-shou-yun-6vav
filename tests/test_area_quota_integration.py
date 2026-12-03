from bulkyround.desk import Desk
from bulkyround.primitives import Problem
from tests import Workspace


def truck_row(key, group, truck, travel_min, closes=1796205600, revision=1,
              remaining_kg=105.0, remaining_l=470, stairs=4, crew=2, platform=True):
    return {
        'key': key, 'revision': revision, 'label': f'{group}收运班次{key}',
        'body': '家具 收运 上门 时窗 备选', 'market': 'depot', 'group': group,
        'opens': 1796173200, 'closes': closes,
        'audience': ['reader', 'reviewer'], 'tags': ['家具', '收运', group],
        'fields': {'truck': truck, 'platform': platform, 'remaining_kg': remaining_kg,
                   'remaining_l': remaining_l, 'stairs': stairs, 'radius_km': 8.0,
                   'crew': crew, 'travel_min': travel_min},
    }


class TestAreaQuotaIntegration(Workspace):
    def build_catalog(self):
        rows = [
            truck_row('north-a', 'north', 'north-truck', travel_min=10),
            truck_row('north-b', 'north', 'north-truck', travel_min=12),
            truck_row('north-c', 'north', 'north-truck', travel_min=14),
            truck_row('south-a', 'south', 'south-truck', travel_min=16),
            truck_row('south-b', 'south', 'south-truck', travel_min=18),
        ]
        self.desk.stage({'batch': 'area-feed', 'rows': rows})
        self.desk.release({'batch': 'area-feed', 'expected': 0,
                           'aliases': self.case['aliases'], 'at': self.at})

    def quota_request(self, **overrides):
        return {**self.case['normal'], 'request': 'quota-1',
                'area_quota': {'front_slots': 3, 'areas': {'north': 2, 'south': 2}},
                **overrides}

    def test_quota_reorders_lineup_and_receipt_records_destination(self):
        self.build_catalog()
        answer = self.desk.lookup(self.quota_request(), self.reader)
        keys = [row['key'] for row in answer['rows']]
        # 北区第三班把前排位置让给南区首班。
        self.assertEqual(keys[:3], ['north-a', 'north-b', 'south-a'])
        self.assertIn('north-c', keys[3:])
        north_c = next(row for row in answer['rows'] if row['key'] == 'north-c')
        self.assertEqual(north_c['area_quota']['disposition'], 'YIELDED_FRONT_SLOT')
        self.assertEqual(north_c['area_quota']['yielded_to'], 'south-a')
        south_a = next(row for row in answer['rows'] if row['key'] == 'south-a')
        self.assertEqual(south_a['area_quota']['disposition'], 'HOME_AREA_SLOT')
        quota = answer['area_quota']
        self.assertEqual(quota['used'], {'north': 2, 'south': 1})
        self.assertEqual(quota['vacant_slots'], 0)
        self.assertEqual(answer['business_result']['area_quota']['front_slots'], 3)

    def test_over_wait_trip_omitted_from_quota_and_crew_commitments(self):
        self.build_catalog()
        request = self.quota_request(request='quota-wait')
        request['area_quota'] = {'front_slots': 3, 'areas': {'north': 2, 'south': 2},
                                 'resident_wait_limit_sec': 60 * 32}
        answer = self.desk.lookup(request, self.reader)
        # travel=18min + handling 的 south-b 完工超过 32 分钟等待上限。
        over_wait = answer['area_quota']['over_wait_limit']
        self.assertEqual(over_wait, ['south-b'])
        late_row = next(row for row in answer['rows'] if row['key'] == 'south-b')
        self.assertEqual(late_row['area_quota']['disposition'], 'OMITTED_OVER_WAIT_LIMIT')
        self.assertEqual(answer['en_route_trucks']['omitted_over_wait_limit'], ['south-b'])
        traffic = self.desk.inspect()['traffic']
        self.assertIn('south-b', traffic['area_quota']['over_wait_trips'])
        # 超时班次不占名额、不计入车辆承诺：南区只有 south-a 的 1 次承诺。
        self.assertEqual(traffic['en_route_trucks']['crew_commitments_offered']
                         ['south-truck']['offers'], 1)

    def test_blocked_trip_exits_recall_and_recheck_rejudges_receipt_and_summary(self):
        self.build_catalog()
        request = self.quota_request()
        first = self.desk.lookup(request, self.reader)
        self.assertEqual([row['key'] for row in first['rows']][:3],
                         ['north-a', 'north-b', 'south-a'])
        # 封车事件必须不晚于请求时点，重查原单（相同请求键与负载）才会读到。
        self.desk.update({'event': 'seal-north-a', 'kind': 'block', 'target': 'north-a',
                          'revision': 1, 'at': self.at - 30, 'data': {}})
        rechecked = self.desk.lookup(request, self.reader)
        keys = [row['key'] for row in rechecked['rows']]
        self.assertNotIn('north-a', keys)
        # 让档关系随召回结果重新裁决：north-c 升入前排，不再让档。
        north_c = next(row for row in rechecked['rows'] if row['key'] == 'north-c')
        self.assertEqual(north_c['area_quota']['disposition'], 'HOME_AREA_SLOT')
        self.assertEqual(rechecked['area_quota']['used'], {'north': 2, 'south': 1})
        traffic = self.desk.inspect()['traffic']
        # 同一请求键的回执已就地改判，汇总只反映最新承诺。
        self.assertEqual(traffic['recent_receipts'], 1)
        offered = traffic['en_route_trucks']['crew_commitments_offered']
        self.assertEqual(offered['north-truck']['offers'], 2)

    def test_catalog_revision_rejudges_persisted_receipt(self):
        self.build_catalog()
        request = self.quota_request()
        before = self.desk.lookup(request, self.reader)
        # 车表改版：新增一班更快的南区车次，改变前排让档结构。
        new_row = truck_row('south-fast', 'south', 'south-truck', travel_min=8, revision=1)
        self.desk.stage({'batch': 'area-revision', 'rows': [new_row]})
        self.desk.release({'batch': 'area-revision', 'expected': 1,
                           'aliases': self.case['aliases'], 'at': self.at + 120})
        # 重查原单：相同请求键与负载，回执就地改判为新版结果。
        after = self.desk.lookup(request, self.reader)
        self.assertNotEqual(
            [row['key'] for row in before['rows']],
            [row['key'] for row in after['rows']])
        self.assertEqual(after['versions']['receipt'], 2)
        fast = next(row for row in after['rows'] if row['key'] == 'south-fast')
        self.assertEqual(fast['rank'], 1)
        # 同一条回执已改判：汇总里只剩一条、按新版承诺统计。
        traffic = Desk(self.path).inspect()['traffic']
        self.assertEqual(traffic['recent_receipts'], 1)
        self.assertEqual(traffic['by_edition'], {'2': 1})

    def test_invalid_quota_plan_is_rejected(self):
        self.build_catalog()
        bad = self.quota_request()
        bad['area_quota'] = {'front_slots': 5, 'areas': {'north': 1}}
        with self.assertRaisesRegex(Problem, 'QUOTA_SMALLER_THAN_FRONT_SLOTS'):
            self.desk.lookup(bad, self.reader)

    def test_request_without_quota_keeps_legacy_receipt_shape(self):
        self.build_catalog()
        answer = self.desk.lookup({**self.case['normal'], 'request': 'legacy-1'},
                                  self.reader)
        self.assertNotIn('area_quota', answer)
        self.assertNotIn('area_quota', answer['business_result'])
        self.assertNotIn('omitted_over_wait_limit', answer['en_route_trucks'])
        self.assertTrue(all('area_quota' not in row for row in answer['rows']))
