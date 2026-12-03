"""片区配额与让档规划。

调度员查看备选时窗时，按完工时间得到的自然名次往往把靠前位置集中在同一片区。
配额规划在前排名额（front_slots）内为每个片区设置席位上限：

* 第一阶段按自然名次填前排，每个片区最多占用自己的配额（HOME_AREA_SLOT），
  配额封顶自动为邻区保住靠前位置；
* 前排仍有空位时，配额已尽片区的班次可向有余量的片区借席
  （BORROWED_FRONT_SLOT），回执写清借出片区；
* 自然名次本可进入前排、却被邻区占走席位的班次记为让档
  （YIELDED_FRONT_SLOT），回执写清拿到该位置的班次；
* 没有任何班次能补位时名额留空（vacant_slots）；
* 超出居民等待上限的班次不占名额（OMITTED_OVER_WAIT_LIMIT），排在可承诺班次之后。
"""
from dataclasses import dataclass, field

from ..primitives import Problem, integer


@dataclass(frozen=True)
class QuotaPlan:
    front_slots: int
    areas: dict = field(default_factory=dict)
    resident_wait_limit_sec: int | None = None

    @classmethod
    def read(cls, raw):
        if raw is None:
            return None
        if type(raw) is not dict:
            raise Problem('OBJECT_REQUIRED', 'area_quota')
        front_slots = integer(raw.get('front_slots', 1), 'front_slots', 1, 20)
        areas_raw = raw.get('areas', {})
        if type(areas_raw) is not dict or not areas_raw:
            raise Problem('AREA_QUOTA_REQUIRED', 'areas')
        areas = {}
        for name, quota in areas_raw.items():
            if type(name) is not str or not name:
                raise Problem('INVALID_AREA_NAME', 'areas')
            areas[name] = integer(quota, f'areas.{name}', 0, 20)
        if sum(areas.values()) < front_slots:
            raise Problem('QUOTA_SMALLER_THAN_FRONT_SLOTS', 'front_slots')
        wait_raw = raw.get('resident_wait_limit_sec')
        wait_limit = None if wait_raw is None else integer(wait_raw, 'resident_wait_limit_sec', 1, 4_102_444_800)
        return cls(front_slots=front_slots, areas=dict(areas),
                   resident_wait_limit_sec=wait_limit)

    def payload(self):
        return {'front_slots': self.front_slots, 'areas': dict(self.areas),
                'resident_wait_limit_sec': self.resident_wait_limit_sec}


def _area(decision):
    return decision.hit.row['group']


def _over_wait(decision, plan, request_at):
    if plan.resident_wait_limit_sec is None or request_at is None:
        return False
    finish = decision.details.get('finish')
    return finish is not None and finish - request_at > plan.resident_wait_limit_sec


def _pick_lender(remaining):
    lenders = sorted(((quota, area) for area, quota in remaining.items() if quota > 0),
                     key=lambda pair: (-pair[0], pair[1]))
    return lenders[0][1]


def apply_area_quota(allowed, plan, request_at=None):
    """按片区配额重排可承诺班次，返回（重排后的元组，配额台账）。"""
    if plan is None:
        return tuple(allowed), {}

    eligible, over_wait, passthrough = [], [], []
    ledger = {}
    for decision in allowed:
        if not decision.eligible:
            passthrough.append(decision)
            continue
        if _over_wait(decision, plan, request_at):
            over_wait.append(decision)
            ledger[decision.hit.row['key']] = {
                'home_area': _area(decision),
                'disposition': 'OMITTED_OVER_WAIT_LIMIT',
                'wait_sec': decision.details['finish'] - request_at,
                'wait_limit_sec': plan.resident_wait_limit_sec,
            }
        else:
            eligible.append(decision)

    remaining = dict(plan.areas)
    front = []
    front_keys = set()
    quota_active = any(quota > 0 for quota in remaining.values())
    # 第一阶段：按自然名次填前排，受片区配额封顶；前排满后仍继续扫描以识别让档候选。
    if quota_active:
        for decision in eligible:
            area = _area(decision)
            if len(front) < plan.front_slots and remaining.get(area, 0) > 0:
                remaining[area] -= 1
                front.append(decision)
                front_keys.add(decision.hit.row['key'])
                ledger[decision.hit.row['key']] = {
                    'home_area': area, 'disposition': 'HOME_AREA_SLOT',
                    'quota_position': len(front)}

    # 第二阶段：前排空位借给无法再占本片区名额的班次，回执写清借出片区。
    if quota_active:
        for decision in eligible:
            key = decision.hit.row['key']
            if key in front_keys:
                continue
            if len(front) >= plan.front_slots or not any(quota > 0 for quota in remaining.values()):
                break
            lender = _pick_lender(remaining)
            remaining[lender] -= 1
            front.append(decision)
            front_keys.add(key)
            ledger[key] = {'home_area': _area(decision),
                           'disposition': 'BORROWED_FRONT_SLOT',
                           'borrowed_from': lender, 'quota_position': len(front)}

    # 没有任何片区持有配额时，配额不产生约束，保持自然名次。
    if not quota_active:
        front = list(eligible[:plan.front_slots])
        front_keys = {decision.hit.row['key'] for decision in front}

    # 自然名次本可进入前排、却被邻区占走席位的班次：按名次与补位班次配对，写清让档去向。
    # 补位者不足时多出的空位属于留空（vacant_slots），对应班次不记让档。
    natural = list(eligible[:plan.front_slots])
    natural_order = [decision.hit.row['key'] for decision in natural]
    displaced = [key for key in natural_order if key not in front_keys]
    newcomers = [key for key in front_keys if key not in set(natural_order)]
    area_by_key = {decision.hit.row['key']: _area(decision) for decision in eligible}
    for index, key in enumerate(displaced):
        if index >= len(newcomers):
            break
        ledger[key] = {'home_area': area_by_key[key],
                       'disposition': 'YIELDED_FRONT_SLOT',
                       'yielded_to': newcomers[index]}

    rest = [decision for decision in eligible
            if decision.hit.row['key'] not in front_keys]
    reordered = tuple(front + rest + over_wait + passthrough)
    return reordered, ledger

def summarize_quota(allowed, ledger, plan):
    """汇总配额占用、借出、留空与超时不占名额的班次。"""
    if plan is None:
        return {}
    used = {area: 0 for area in plan.areas}
    rendered_in_plan = 0
    for note in ledger.values():
        if note['disposition'] == 'HOME_AREA_SLOT':
            area = note['home_area']
            used[area] = used.get(area, 0) + 1
            rendered_in_plan += 1
        elif note['disposition'] == 'BORROWED_FRONT_SLOT':
            rendered_in_plan += 1
    lent = {}
    for note in ledger.values():
        if note['disposition'] == 'BORROWED_FRONT_SLOT':
            lender = note['borrowed_from']
            lent[lender] = lent.get(lender, 0) + 1
    over_wait = sorted(key for key, note in ledger.items()
                       if note['disposition'] == 'OMITTED_OVER_WAIT_LIMIT')
    return {'area_quota': {
        'front_slots': plan.front_slots,
        'quotas': dict(plan.areas),
        'used': {area: used.get(area, 0) for area in plan.areas},
        'lent': dict(sorted(lent.items())),
        'vacant_slots': max(0, plan.front_slots - rendered_in_plan),
        'rendered_in_plan': rendered_in_plan,
        'resident_wait_limit_sec': plan.resident_wait_limit_sec,
        'over_wait_limit': over_wait,
        'dispositions': dict(sorted(ledger.items())),
    }}
