"""语链配额与可认领片单编排（M7 复校出单的配额层）。

流水线位置：M5 ``language_clearance`` 已经把候选裁决为 ``allowed`` / ``withheld``
（语言链、技能、字幕完整性、署名、在途认领都在此落判）。本模块只处理
``allowed`` 候选如何按语言链配额进入前排片单：

* 配额决定**成员资格**（每条语链的保留名额、小语种中转的末席机会、缺额留空/跨链补位）；
* 出单顺序永远是全局优先级顺序，配额保留席不会被插到更高优先级的片之前，
  因此配额本身不会制造排序倒挂；
* 已被认领（``CUE_REVIEW_ALREADY_CLAIMED``）、停用、过期、越权的片在 M5 已进入
  ``withheld``，不会进入配额候选序，也不会出现在片单里；
* 所有排序与配额核算都在每次出单时基于当前版号的检索/裁决结果现算，不缓存片单顺序，
  片源改版（新版号）后倒排召回与出单顺序自然同步改判。

配额策略来自 ``configs/catalog.json`` 的 ``chain_quota`` 段，也允许单次查询在
消息顶层携带 ``quota`` 覆盖（测试与临时编排使用）。
"""

from dataclasses import dataclass, field
from math import isfinite

from ..primitives import Problem, integer, real, text

# 常见小语种（相对中英粤等主接力语）。配置里的 ``minority_relays`` 可覆盖/扩充。
DEFAULT_MINORITY_RELAYS = frozenset({
    'af', 'am', 'ar', 'az', 'bg', 'bn', 'bs', 'ca', 'cs', 'da', 'el', 'et', 'fa',
    'fi', 'fr', 'gu', 'he', 'hi', 'hr', 'hu', 'id', 'is', 'it', 'ja', 'ka', 'kk',
    'km', 'ko', 'lo', 'lt', 'lv', 'mk', 'ml', 'mn', 'ms', 'mr', 'my', 'ne', 'nl',
    'no', 'pa', 'pl', 'pt', 'ro', 'ru', 'si', 'sk', 'sl', 'sq', 'sr', 'sv', 'sw',
    'ta', 'te', 'th', 'tk', 'tl', 'tr', 'uk', 'ur', 'uz', 'vi', 'xh', 'yi', 'zu',
})

SHORTFALL_HOLD = 'hold'          # 缺额按配置留空，片单写明剩余名额
SHORTFALL_CROSSFILL = 'crossfill'  # 缺额跨链补位，尽量排满前排
SHORTFALL_MODES = frozenset({SHORTFALL_HOLD, SHORTFALL_CROSSFILL})

# 三路（词项有序覆盖 / prefix / 领域链）各自 rank=1 时的秩融合上限 3/(28+1)。
MATCH_EVIDENCE_SCALE = 3.0 / 29.0
# 复核字幕秒数归一化饱和参考：约 10 分钟素材视为满工作量分。
WORK_SCALE_SECONDS = 600.0


@dataclass(frozen=True)
class QuotaRule:
    """一条语链配额：请求端点为 ``(source_lang, target_lang)``，中间接力语为 ``relay``。"""

    relay: str
    slots: int
    source_lang: str | None = None
    target_lang: str | None = None
    minority: bool = False

    @classmethod
    def read(cls, raw, position):
        if type(raw) is not dict:
            raise Problem('QUOTA_RULE_REQUIRED', f'quota.rules[{position}]', 400)
        relay = text(raw.get('relay'), f'quota.rules[{position}].relay', 16)
        slots = integer(raw.get('slots'), f'quota.rules[{position}].slots', 0, 20)
        source = raw.get('source_lang')
        target = raw.get('target_lang')
        if source is not None:
            source = text(source, f'quota.rules[{position}].source_lang', 16)
        if target is not None:
            target = text(target, f'quota.rules[{position}].target_lang', 16)
        minority = raw.get('minority', False)
        if type(minority) is not bool:
            raise Problem('QUOTA_BOOLEAN_REQUIRED', f'quota.rules[{position}].minority', 400)
        return cls(relay.casefold(), slots,
                   source.casefold() if source else None,
                   target.casefold() if target else None, minority)


@dataclass(frozen=True)
class QuotaSettings:
    enabled: bool = True
    shortfall: str = SHORTFALL_CROSSFILL
    minority_relays: frozenset[str] = field(default_factory=lambda: DEFAULT_MINORITY_RELAYS)
    minority_reserve: int = 1
    rules: tuple[QuotaRule, ...] = ()
    urgency_window: int = 7200          # 到期前多少秒内视为“急”
    density_reference: float = 0.2     # 字幕密度（段/秒）饱和参考值
    match_weight: float = 0.5          # 倒排/秩融合匹配证据权重
    work_weight: float = 0.2           # 复核工作量（字幕秒数）权重
    urgency_weight: float = 0.3        # 字幕密集 × 到期紧迫权重

    @classmethod
    def from_document(cls, document, override=None, facts=None):
        """从 catalog 配置段与单次请求覆盖合并出策略；请求覆盖优先。"""
        base = document if type(document) is dict else {}
        over = override if type(override) is dict else {}
        if override is not None and type(override) is not dict:
            raise Problem('QUOTA_CONFIG_REQUIRED', 'quota', 400)

        def pick(name, default, validator=None):
            if name in over:
                value = over[name]
            elif name in base:
                value = base[name]
            else:
                value = default
            return validator(value, name) if validator else value

        enabled = pick('enabled', True, lambda v, n: _bool(v, n))
        shortfall = pick('shortfall', SHORTFALL_CROSSFILL,
                         lambda v, n: _choice(v, n, SHORTFALL_MODES))
        reserve = pick('minority_reserve', 1,
                       lambda v, n: integer(v, f'quota.{n}', 0, 20))
        window = pick('urgency_window_seconds', 7200,
                      lambda v, n: integer(v, f'quota.{n}', 0, 10 ** 9))
        density_ref = pick('density_reference_cues_per_second', 0.2,
                           lambda v, n: real(v, f'quota.{n}', 0.0, 1000.0))
        match_weight = pick('match_weight', 0.5,
                            lambda v, n: real(v, f'quota.{n}', 0.0, 10.0))
        work_weight = pick('work_weight', 0.2,
                           lambda v, n: real(v, f'quota.{n}', 0.0, 10.0))
        urgency_weight = pick('urgency_weight', 0.3,
                             lambda v, n: real(v, f'quota.{n}', 0.0, 10.0))
        if match_weight + work_weight + urgency_weight <= 0:
            raise Problem('QUOTA_WEIGHTS_INVALID', 'quota.weights', 400)

        minority_raw = pick('minority_relays', tuple(sorted(DEFAULT_MINORITY_RELAYS)))
        minority = frozenset(text(code, 'quota.minority_relays', 16).casefold()
                             for code in _as_list(minority_raw, 'quota.minority_relays', 128))

        rules_raw = pick('rules', None)
        if rules_raw is None:
            # 兼容 ``relay_quotas``：{relay: slots} 的简写，对当前请求端点生效。
            shorthand = base.get('relay_quotas')
            over_shorthand = over.get('relay_quotas')
            merged_shorthand = {}
            if type(shorthand) is dict:
                merged_shorthand.update(shorthand)
            if type(over_shorthand) is dict:
                merged_shorthand.update(over_shorthand)
            rules = tuple(QuotaRule(relay=text(relay, 'quota.relay_quotas', 16).casefold(),
                                    slots=integer(slots, f'quota.relay_quotas.{relay}', 0, 20))
                          for relay, slots in sorted(merged_shorthand.items()))
        else:
            rules = tuple(QuotaRule.read(raw, index)
                          for index, raw in enumerate(_as_list(rules_raw, 'quota.rules', 80)))

        return cls(enabled=enabled, shortfall=shortfall, minority_relays=minority,
                   minority_reserve=reserve, rules=rules, urgency_window=window,
                   density_reference=density_ref, match_weight=match_weight,
                   work_weight=work_weight, urgency_weight=urgency_weight)


def _bool(value, field_name):
    if type(value) is not bool:
        raise Problem('QUOTA_BOOLEAN_REQUIRED', f'quota.{field_name}', 400)
    return value


def _choice(value, field_name, choices):
    if value not in choices:
        raise Problem('QUOTA_SHORTFALL_INVALID', f'quota.{field_name}', 400)
    return value


def _as_list(value, field_name, cap):
    if type(value) not in (list, tuple) or len(value) > cap:
        raise Problem('QUOTA_LIST_REQUIRED', field_name, 400)
    return tuple(value)


def chain_parts(decision):
    """返回 ``(source_lang, previous_lang/relay, target_lang)``。"""
    languages = decision.details.get('languages')
    if isinstance(languages, (tuple, list)) and len(languages) == 3:
        return tuple(str(part) for part in languages)
    fields = decision.hit.row.get('fields', {})
    return (fields.get('source_lang'), fields.get('previous_lang'), fields.get('target_lang'))


def relay_of(decision):
    return chain_parts(decision)[1]


def urgency_measure(decision, at, settings):
    """字幕密度（段/秒）× 到期压力（半开窗口内趋近到期）。"""
    details = decision.details
    cue_seconds = float(details.get('cue_seconds') or 0.0)
    segments = int(details.get('cue_segment_count') or 0)
    if not segments:
        bounds = decision.hit.row.get('fields', {}).get('cue_bounds', [])
        segments = len(bounds) // 2
    density = segments / cue_seconds if cue_seconds > 0 else 0.0
    ttl = int(decision.hit.row['closes']) - int(at)
    if settings.urgency_window > 0:
        deadline_pressure = min(1.0, max(0.0, 1.0 - ttl / settings.urgency_window))
    else:
        deadline_pressure = 1.0 if ttl > 0 else 0.0
    density_pressure = (min(1.0, density / settings.density_reference)
                        if settings.density_reference > 0 else 0.0)
    factor = density_pressure * deadline_pressure
    return factor, {
        'cue_segments': segments,
        'cue_seconds': round(cue_seconds, 6),
        'cue_density': round(density, 6),
        'seconds_to_close': ttl,
        'deadline_pressure': round(deadline_pressure, 6),
        'density_pressure': round(density_pressure, 6),
        'urgency': round(factor, 6),
    }


def priority_breakdown(decision, at, settings):
    """出单全局优先级的归一化分解。

    * ``match``：倒排/前缀/领域秩融合匹配证据（``Hit.score``，按三路满秩上限归一）；
    * ``work``：M5 裁决的字幕复核工作量（``cue_seconds``，按饱和秒数归一）；
    * ``urgency``：字幕密度 × 到期压力（见 :func:`urgency_measure`）。

    配额只决定候选是否入单，入单后一律按该总分全局降序排列，因此配额保留席
    不可能把低匹配片排到高匹配急片之前。
    """
    urgency, measures = urgency_measure(decision, at, settings)
    match_raw = float(decision.hit.score)
    match_norm = min(1.0, max(0.0, match_raw / MATCH_EVIDENCE_SCALE))
    cue_seconds = float(decision.details.get('cue_seconds') or 0.0)
    work_norm = min(1.0, max(0.0, cue_seconds / WORK_SCALE_SECONDS))
    total = (settings.match_weight * match_norm
             + settings.work_weight * work_norm
             + settings.urgency_weight * urgency)
    if not isfinite(total):
        raise RuntimeError('quota priority must be finite')
    parts = {'match': round(match_norm, 6), 'work': round(work_norm, 6),
             'urgency': round(urgency, 6), 'total': round(total, 6),
             'match_evidence': round(match_raw, 6), 'cue_seconds': measures['cue_seconds']}
    return total, parts, measures


def sheet_priority(decision, at, settings):
    total, _parts, _measures = priority_breakdown(decision, at, settings)
    return total


@dataclass(frozen=True)
class SheetPlan:
    ordered: tuple                      # 最终出单顺序的 Decision（已按全局优先级排序）
    priority: dict                      # key -> sheet priority
    annotations: dict                   # key -> 每行 quota 注解
    report: dict                        # 可 JSON 序列化的配额核算单


def _endpoint_pair(facts):
    facts = facts if type(facts) is dict else {}
    source = facts.get('source_lang')
    target = facts.get('target_lang')
    return (str(source).casefold() if source else None,
            str(target).casefold() if target else None)


def _rule_matches(rule, source, target):
    if rule.source_lang is not None and rule.source_lang != source:
        return False
    if rule.target_lang is not None and rule.target_lang != target:
        return False
    return True


def allocate_sheet(allowed, *, limit, at, settings, facts=None):
    """按语链配额从 M5 允许候选中编排前排片单。

    返回 :class:`SheetPlan`。``allowed`` 顺序无关——本函数始终按全局优先级重排，
    并以候选 key 作为稳定 tie-break。
    """
    capacity = integer(limit, 'limit', 1, 20)
    source, target = _endpoint_pair(facts)
    candidates = tuple(allowed)

    ranked = sorted(
        ((sheet_priority(item, at, settings), item) for item in candidates),
        key=lambda pair: (-pair[0], pair[1].hit.row['key']),
    )
    priority_of = {item.hit.row['key']: score for score, item in ranked}

    groups = {}
    chain_of = {}
    for score, item in ranked:
        chain = chain_parts(item)
        relay = (chain[1] or '').casefold() if chain[1] else ''
        groups.setdefault(relay, []).append((score, item))
        chain_of[item.hit.row['key']] = chain

    # 1) 汇总配额需求：显式规则（含没有合格片的链，用于报剩余名额）+ 小语种保留席。
    demands = []
    seen_relays = set()
    for rule in settings.rules:
        if not _rule_matches(rule, source, target):
            continue
        demands.append((rule.relay, rule.slots, rule.minority or rule.relay in settings.minority_relays,
                        'configured'))
        seen_relays.add(rule.relay)
    if settings.enabled and settings.minority_reserve > 0:
        for relay in sorted(groups):
            if relay and relay not in seen_relays and relay in settings.minority_relays:
                demands.append((relay, settings.minority_reserve, True, 'minority-reserve'))
                seen_relays.add(relay)

    quota_of = {relay: slots for relay, slots, _minority, _origin in demands}
    minority_of = {relay: minority for relay, _slots, minority, _origin in demands}
    origin_of = {relay: origin for relay, _slots, _minority, origin in demands}
    for relay in groups:
        minority_of.setdefault(relay, relay in settings.minority_relays)

    # 2) 配额保留席：每条链按链内全局优先级取自己的片，不超过配额与前排容量。
    selected = []
    selected_keys = set()
    reserved_count = {}
    for relay, slots, _minority, _origin in demands:
        taken = 0
        for _score, item in groups.get(relay, ()):  # groups 内已是优先级序
            if taken >= slots or len(selected) >= capacity:
                break
            key = item.hit.row['key']
            if key in selected_keys:
                continue
            selected.append(item)
            selected_keys.add(key)
            taken += 1
        reserved_count[relay] = taken

    reserved_total = sum(slots for _r, slots, _m, _o in demands)
    crossfill = 0
    organic = 0
    pool = [(score, item) for score, item in ranked if item.hit.row['key'] not in selected_keys]

    # 3) 缺额处置与前排补位。
    if settings.shortfall == SHORTFALL_CROSSFILL:
        room = capacity - len(selected)
        for _score, item in pool[:max(0, room)]:
            selected.append(item)
            selected_keys.add(item.hit.row['key'])
            crossfill += 1
    else:  # hold：配额内缺额留空；配额未覆盖的前排容量仍按全局序自然补位。
        organic_capacity = max(0, capacity - reserved_total)
        for _score, item in pool[:max(0, organic_capacity)]:
            selected.append(item)
            selected_keys.add(item.hit.row['key'])
            organic += 1

    # 4) 出单顺序：全局优先级降序（配额只决定成员，不决定名次）。
    ordered = tuple(sorted(selected,
                           key=lambda item: (-priority_of[item.hit.row['key']],
                                             item.hit.row['key'])))
    sheet_count = {}
    annotations = {}
    for rank, item in enumerate(ordered, 1):
        key = item.hit.row['key']
        chain = chain_of[key]
        relay = (chain[1] or '').casefold() if chain[1] else ''
        _total, parts, measures = priority_breakdown(item, at, settings)
        sheet_count[relay] = sheet_count.get(relay, 0) + 1
        annotations[key] = {
            'rank': rank,
            'language_chain': list(chain),
            'relay': relay,
            'minority_relay': bool(minority_of.get(relay, relay in settings.minority_relays)),
            'sheet_score': parts['total'],
            'priority_parts': {k: parts[k] for k in ('match', 'work', 'urgency')},
            'adjudication_value': round(float(item.value), 6),
            'urgency': measures,
            'quota_slots': quota_of.get(relay),
            'quota_origin': origin_of.get(relay, 'open'),
        }

    # 5) 配额核算单（含“剩余名额”）。
    chain_reports = []
    all_relays = set(quota_of) | set(groups)
    for relay in sorted(all_relays):
        chain = next((chain_of[item.hit.row['key']] for _s, item in groups.get(relay, ())), None)
        if chain is None:
            rule = next((r for r in settings.rules if r.relay == relay and _rule_matches(r, source, target)), None)
            chain = [rule.source_lang or source or '', relay, rule.target_lang or target or ''] if rule else ['', relay, '']
        quota = quota_of.get(relay)
        reserved_filled = reserved_count.get(relay, 0)
        issued = sheet_count.get(relay, 0)
        remaining = max(0, quota - reserved_filled) if quota is not None else None
        chain_reports.append({
            'language_chain': [str(part) for part in chain],
            'relay': relay,
            'minority_relay': bool(minority_of.get(relay, relay in settings.minority_relays)),
            'quota': quota,
            'quota_origin': origin_of.get(relay, 'open'),
            'qualified': len(groups.get(relay, ())),
            'reserved_filled': reserved_filled,
            'issued': issued,
            'remaining': remaining,
        })

    remaining_slots = max(0, capacity - len(ordered))
    held_quota_slots = 0
    if settings.shortfall == SHORTFALL_HOLD:
        quota_deficits = sum(max(0, quota - reserved_count.get(relay, 0))
                             for relay, quota in quota_of.items())
        # 缺额留空是剩余名额的一部分；候选整体不足时其余空位不计入配额留空。
        held_quota_slots = min(remaining_slots, quota_deficits)
    report = {
        'enabled': settings.enabled,
        'shortfall': settings.shortfall,
        'limit': capacity,
        'issued': len(ordered),
        'remaining_slots': remaining_slots,
        'held_quota_slots': held_quota_slots,
        'crossfill_slots': crossfill,
        'organic_slots': organic,
        'minority_reserve': settings.minority_reserve,
        'chains': chain_reports,
        'sheet_order': [item.hit.row['key'] for item in ordered],
        'candidate_order': [item.hit.row['key'] for _s, item in ranked],
        'priority_scores': {key: round(score, 6) for key, score in priority_of.items()},
    }
    return SheetPlan(ordered=ordered, priority=priority_of, annotations=annotations, report=report)


def passthrough_plan(allowed, *, limit, at):
    """配额关闭时的旧行为：按 M5 裁决序取前排，顺序不变。"""
    capacity = integer(limit, 'limit', 1, 20)
    ordered = tuple(allowed[:capacity])
    priority_of = {item.hit.row['key']: float(item.value) for item in allowed}
    annotations = {}
    for rank, item in enumerate(ordered, 1):
        chain = chain_parts(item)
        annotations[item.hit.row['key']] = {
            'rank': rank, 'language_chain': list(chain),
            'relay': chain[1], 'minority_relay': False,
            'sheet_score': round(float(item.value), 6), 'urgency': {},
            'quota_slots': None, 'quota_origin': 'disabled',
        }
    report = {
        'enabled': False, 'shortfall': SHORTFALL_CROSSFILL, 'limit': capacity,
        'issued': len(ordered), 'remaining_slots': max(0, capacity - len(ordered)),
        'held_quota_slots': 0, 'crossfill_slots': 0, 'organic_slots': 0,
        'minority_reserve': 0, 'chains': [], 'sheet_order': [i.hit.row['key'] for i in ordered],
        'candidate_order': [i.hit.row['key'] for i in allowed],
        'priority_scores': {k: round(v, 6) for k, v in priority_of.items()},
    }
    return SheetPlan(ordered=ordered, priority=priority_of, annotations=annotations, report=report)


# 对外的直观别名，方便直接调用配额编排。
def apply_chain_quotas(allowed, settings, *, limit, at, facts=None):
    if not settings.enabled:
        return passthrough_plan(allowed, limit=limit, at=at)
    return allocate_sheet(allowed, limit=limit, at=at, settings=settings, facts=facts)
