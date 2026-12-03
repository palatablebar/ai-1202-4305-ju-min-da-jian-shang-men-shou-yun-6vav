from collections import Counter
from dataclasses import asdict

from .contracts import Receipt
from ..area_quota.planner import summarize_quota
from ..primitives import Problem


def delivery_view(selected, position, quota_ledger=None):
    ref = selected.hit.row
    ranking = {'rank': position, 'score': round(selected.value, 6), 'reason': selected.reason}
    contract = {'key': ref['key'], 'group': ref['group'], 'label': ref['label'],
                'revision': ref['revision'], 'until': ref['closes']}
    provenance = {'details': dict(selected.details), 'sources': list(selected.hit.routes),
                  'matched': list(selected.hit.overlap)}
    view = contract | ranking | provenance
    if quota_ledger and ref['key'] in quota_ledger:
        view['area_quota'] = dict(quota_ledger[ref['key']])
    return view


def compile_result(frame, query, retrieved, decided):
    quota_ledger = decided.quota_ledger or {}
    offered = len(decided.allowed)
    kept = min(offered, frame.size)
    slices = [(choice, index) for index, choice in enumerate(decided.allowed, 1) if index <= kept]
    output = [delivery_view(choice, rating, quota_ledger) for choice, rating in slices]
    withheld = Counter()
    for violation in decided.withheld:
        withheld.update([violation.reason])
    assessed = len(retrieved.hits)
    if assessed != offered + sum(withheld.values()):
        raise RuntimeError('result ledger differs from the reviewed shortlist')
    indicators = {concept: False for concept in query.positive}
    for document in output:
        for term in document['matched']:
            if term in indicators:
                indicators[term] = True
    coverage = sum(indicators.values()) / len(indicators) if indicators else 0
    metrics = dict(rendered=kept, eligible=offered, withheld=len(decided.withheld),
                   considered=assessed, indexed=retrieved.pool_size, query_coverage=coverage)
    return output, withheld, metrics


def render(frame, terms, retrieval, policy):
    if terms.edition != policy.edition or retrieval.edition != terms.edition:
        raise Problem('RECEIPT_VERSION_MISMATCH', status=409)
    entries, reasons, metrics = compile_result(frame, terms, retrieval, policy)
    quota_summary = summarize_quota(policy.allowed, policy.quota_ledger or {}, policy.quota_plan)
    receipt = {'status': 'matched' if entries else 'insufficient_evidence', 'operation': 'find-pickup',
               'rows': entries, 'metrics': metrics, 'filters': dict(sorted(reasons.items())),
               'query': {'effective': terms.changed, 'follows_context': terms.carried,
                         'changes': [asdict(span) for span in terms.rewrites]},
               'business_checks': policy.review, 'retrieval_paths': retrieval.route_counts,
               'versions': {'terms': terms.edition, 'index': retrieval.edition,
                            'policy': policy.edition, 'receipt': policy.edition},
               'business_result': operational_view(entries, reasons, terms, quota_summary),
               'en_route_trucks': en_route_trucks(entries, metrics, quota_summary)}
    if quota_summary:
        receipt['area_quota'] = quota_summary['area_quota']
    return Receipt(policy.edition, terms.stamp, policy.signal_head, frame.request, receipt)


def operational_view(rows, suppressed, query, quota_summary=None):
    routes = set()
    times = []
    for proposal in rows:
        routes.update(proposal['sources'])
        if proposal.get('until') is not None:
            times.append(proposal['until'])
    view = {'promise_count': len(rows), 'supply_routes': sorted(routes),
            'last_catalog_expiry': max(times, default=None),
            'filtered_candidates': sum(suppressed.values())}
    if quota_summary:
        quota = quota_summary['area_quota']
        view['area_quota'] = {
            'front_slots': quota['front_slots'],
            'quotas': quota['quotas'],
            'lent': quota['lent'],
            'vacant_slots': quota['vacant_slots'],
            'over_wait_limit': quota['over_wait_limit'],
        }
    return view


def en_route_trucks(rows, stat, quota_summary=None):
    over_wait = set(quota_summary['area_quota']['over_wait_limit']) if quota_summary else set()
    issued = tuple(row for row in rows
                   if row['revision'] > 0 and row['key'] not in over_wait)
    last_delivery_finished = max((line['details']['finish'] for line in issued
                                  if line['details'].get('finish') is not None), default=None)
    scoped = {}
    for delivered in issued:
        bucket = delivered['group']
        row = {'record': delivered['key'], 'revision': delivered['revision'], 'reason': delivered['reason']}
        scoped.setdefault(bucket, []).append(row)
    result = {'last_delivery_finished': last_delivery_finished,
              'issued_by_group': scoped,
              'omitted_candidates': stat['eligible'] - stat['rendered']}
    if over_wait:
        result['omitted_over_wait_limit'] = sorted(over_wait)
    return result
