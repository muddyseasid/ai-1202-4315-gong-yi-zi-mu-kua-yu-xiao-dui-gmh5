from collections import defaultdict

from ..domain import CONFIG
from .quota import QuotaSettings, apply_chain_quotas


def public_entry(chosen, rank, annotation=None):
    card = chosen.hit
    view = {key:card.row[key] for key in ('key','group','revision','label')}
    view.update(details=dict(chosen.details.items()),reason=chosen.reason,until=card.row['closes'])
    view['rank'] = rank
    view['sources'] = [how for how in card.routes]
    view['matched'] = [span for span in card.overlap]
    view['score'] = round(chosen.value,6)
    if annotation is not None:
        view['quota'] = annotation
        # 配额层的全局出单分与名次同源，保证片单分数不随配额插入倒挂。
        view['score'] = annotation['sheet_score']
    return view


def compile_result(frame, query, retrieved, decided):
    classifications = defaultdict(int)
    for rejected in decided.withheld:
        classifications[rejected.reason] += 1
    settings = QuotaSettings.from_document(
        CONFIG.get('chain_quota', {}), frame.quota_override, query.facts)
    plan = apply_chain_quotas(decided.allowed, settings,
                              limit=frame.size, at=frame.at, facts=query.facts)
    quota_report = plan.report
    whitelist = [public_entry(candidate, rank, plan.annotations.get(candidate.hit.row['key']))
                 for rank, candidate in enumerate(plan.ordered, 1)]
    eligibility = len(decided.allowed)
    excluded = sum(classifications.values())
    if eligibility+excluded != len(retrieved.hits):
        raise RuntimeError('candidate list and response verdicts disagree')
    probable = sum(any(term in entry['matched'] for entry in whitelist) for term in query.positive)
    report = {'query_coverage':probable/max(1,len(query.positive)),'withheld':excluded,'eligible':eligibility,
              'rendered':len(whitelist),'considered':excluded+eligibility,'indexed':retrieved.pool_size}
    # 倒排召回的融合名次与配额层裁决序/出单序同单对账：改版后三者都按当前版号现算。
    quota_report['recall_order'] = [hit.row['key'] for hit in retrieved.hits]
    quota_report['withheld'] = {
        reason: sorted(candidate.hit.row['key'] for candidate in decided.withheld
                       if candidate.reason == reason)
        for reason in sorted(classifications)
    }
    return whitelist,classifications,report,quota_report


from collections import Counter
from dataclasses import asdict

from .contracts import Receipt
from ..primitives import Problem


def render(frame, terms, retrieval, policy):
    if terms.edition != policy.edition or retrieval.edition != terms.edition:
        raise Problem('RECEIPT_VERSION_MISMATCH', status=409)
    entries, reasons, metrics, quota_report = compile_result(frame, terms, retrieval, policy)
    receipt = {'status':'matched' if entries else 'insufficient_evidence', 'operation':'find-cues',
               'rows':entries, 'metrics':metrics, 'filters':dict(sorted(reasons.items())),
               'query':{'effective':terms.changed,'follows_context':terms.carried,
                        'changes':[asdict(span) for span in terms.rewrites]},
               'business_checks':policy.review,'retrieval_paths':retrieval.route_counts, 'versions':{'terms':terms.edition,'index':retrieval.edition,
                   'policy':policy.edition,'receipt':policy.edition},
               'chain_quota':quota_report,'quota_sheet':quota_report,
               'business_result':operational_view(entries,reasons,terms), 'cue_revisions': cue_revisions(entries,metrics)}
    return Receipt(policy.edition, terms.stamp, policy.signal_head, frame.request, receipt)


def operational_view(rows, suppressed, query):
    categories = {}
    for row in rows:
        categories.setdefault(row['group'],[]).append(row['key'])
    tag_frequency = {}
    for term in query.positive:
        tag_frequency[term] = sum(term in entry['matched'] for entry in rows)
    return {'by_group':categories, 'matched_terms':tag_frequency,
            'exact_arrivals':sum(bool(item['matched']) for item in rows)}


def cue_revisions(rows, stat):
    issued = tuple(row for row in rows if row['revision'] > 0)
    cue_seconds_to_review = sum(line['details'].get('cue_seconds',0) for line in issued)
    scoped = {}
    for delivered in issued:
        bucket = delivered['group']
        row = {'record':delivered['key'], 'revision':delivered['revision'], 'reason':delivered['reason']}
        scoped.setdefault(bucket,[]).append(row)
    return {'cue_seconds_to_review':cue_seconds_to_review,'issued_by_group':scoped,'omitted_candidates':stat['eligible']-stat['rendered']}
