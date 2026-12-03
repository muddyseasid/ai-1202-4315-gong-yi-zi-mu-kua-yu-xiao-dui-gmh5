"""语链配额片单（复校入口 M7 扩展）的行为回归。

覆盖任务约定的四条业务边界：
* 前排末席仍给小语种中转片保留入单机会，但出单顺序保持全局优先级，不产生倒挂；
* 字幕密集、临近到期的急片凭密度/到期紧迫度排到前面并在到期前可见；
* 某条语言链没有合格片时，缺额按配置 ``hold``（留空并写明剩余名额）或
  ``crossfill``（跨链补位）处理；
* 片源改版后倒排召回与出单顺序按新版号同步改判；已认领的片退出配额候选序与片单，
  同时保留 ``CUE_REVIEW_ALREADY_CLAIMED`` 审计处置。
"""

from captionvol.cue_search.contracts import Hit
from captionvol.desk import principal
from captionvol.domain import ROUTE
from captionvol.language_clearance.contracts import Decision
from captionvol.language_bridge.service import prepare
from captionvol.cue_search.service import retrieve
from captionvol.credit_reviews.service import snapshot
from captionvol.primitives import Problem, RequestFrame
from captionvol.http_api import dispatch
from captionvol.revision_claim.quota import (
    QuotaRule,
    QuotaSettings,
    allocate_sheet,
)
from captionvol.translation_versions.service import head
from tests import Workspace


AT = 1_800_000_000
ALIASES = [{'term': 'proofread', 'target': '字幕 复校', 'locale': 'any',
            'priority': 5, 'from': 0, 'until': 4_102_444_800}]
BASE_FACTS = {'source_lang': 'en', 'target_lang': 'yue',
              'available': ['transcript', 'timing'], 'min_seconds': 20,
              'require_credit': True}

DENSE_20 = [value for i in range(10) for value in (2 * i, 2 * i + 2)]
DENSE_24 = [value for i in range(12) for value in (2 * i, 2 * i + 2)]


def make_row(key, *, relay='zh', label, tags, bounds, closes, revision=1,
             body='公益短片字幕复校与时间轴校对记录。', credits=1,
             reviewers=('transcript', 'timing')):
    return {
        'key': key, 'revision': revision, 'label': label, 'body': body,
        'market': 'caption', 'group': 'north', 'opens': AT - 7200, 'closes': closes,
        'audience': ['reader', 'reviewer'], 'tags': list(tags),
        'fields': {
            'source_lang': 'en', 'previous_lang': relay, 'target_lang': 'yue',
            'reviewers': list(reviewers), 'cue_bounds': list(bounds), 'credits': credits,
        },
    }


def quota_catalog_rows():
    """五条 en→yue 链候选：一条密集急片、三条常规中文接力、一条法语小语种中转。"""
    return [
        make_row('urgent-dense', label='英粤字幕复校·加急密集片',
                 tags=['字幕', '复校', '加急'], bounds=DENSE_20, closes=AT + 300),
        make_row('main-long-a', label='英粤接力复校长片甲',
                 tags=['字幕', '复校'], bounds=[0, 30, 32, 60], closes=AT + 86400),
        make_row('main-long-b', label='英粤接力复校长片乙',
                 tags=['字幕', '复校'], bounds=[0, 25, 26, 55], closes=AT + 86400),
        make_row('main-long-c', label='英粤接力复校长片丙',
                 tags=['字幕', '复校'], bounds=[0, 40, 41, 80], closes=AT + 86400),
        make_row('minor-fr', relay='fr', label='法语中转时间轴核校',
                 tags=['字幕'], bounds=[6, 31, 38, 60], closes=AT + 86400,
                 body='法语小语种中转环节的时间轴交接记录。'),
    ]


LAST_SEAT_QUOTA = {
    'shortfall': 'crossfill',
    'rules': [{'relay': 'zh', 'slots': 3},
              {'relay': 'fr', 'slots': 1, 'minority': True}],
}


class TestChainQuotaSheet(Workspace):
    def install_quota_catalog(self, rows=None, batch='quota-feed'):
        rows = quota_catalog_rows() if rows is None else rows
        staged = self.desk.stage({'batch': batch, 'rows': rows})
        self.assertEqual(staged['quarantine'], [], msg=str(staged['quarantine']))
        return self.desk.release({'batch': batch, 'expected': 0,
                                  'aliases': ALIASES, 'at': AT})

    def quota_query(self, request_id, quota=None, *, limit=4, at=AT,
                    query='找 proofread', facts=None, role=None):
        message = {'request': request_id, 'query': query, 'at': at, 'limit': limit,
                   'facts': dict(BASE_FACTS if facts is None else facts)}
        if quota is not None:
            message['quota'] = quota
        return self.desk.lookup(message, role or self.reader)

    def recall(self, message):
        with self.desk.store.transaction() as connection:
            edition = head(connection)
            live = snapshot(connection, edition, message['at'])
        frame = RequestFrame.read(message, self.reader)
        terms = prepare(frame, edition)
        return retrieve(terms, edition, frame, live), edition

    def chain_map(self, receipt):
        return {chain['relay']: chain for chain in receipt['chain_quota']['chains']}

    def test_minority_relay_takes_last_seat_without_order_inversion(self):
        self.install_quota_catalog()
        result = self.quota_query('q-last-seat', LAST_SEAT_QUOTA, limit=4)

        rows = result['rows']
        keys = [row['key'] for row in rows]
        self.assertEqual([row['rank'] for row in rows], [1, 2, 3, 4])
        # 小语种中转片凭配额拿到末席，但名次仍由全局优先级决定（这里是最后一名）。
        self.assertIn('minor-fr', keys)
        self.assertEqual(keys[-1], 'minor-fr')
        # 字幕密集的高匹配急片居首；分数随名次单调不增，配额没有制造倒挂。
        self.assertEqual(keys[0], 'urgent-dense')
        scores = [row['score'] for row in rows]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertTrue(all(scores[i] >= scores[i + 1] for i in range(len(scores) - 1)))
        # 每行都带语链配额注解，且保留 M5 明细契约。
        fr_row = rows[-1]
        self.assertEqual(fr_row['quota']['language_chain'], ['en', 'fr', 'yue'])
        self.assertTrue(fr_row['quota']['minority_relay'])
        self.assertEqual(tuple(fr_row['details']['languages']), ('en', 'fr', 'yue'))

        quota = result['chain_quota']
        self.assertEqual(quota['issued'], 4)
        self.assertEqual(quota['remaining_slots'], 0)
        chains = self.chain_map(result)
        self.assertEqual((chains['zh']['quota'], chains['zh']['reserved_filled'],
                          chains['zh']['remaining']), (3, 3, 0))
        self.assertEqual((chains['fr']['quota'], chains['fr']['qualified'],
                          chains['fr']['issued'], chains['fr']['remaining']), (1, 1, 1, 0))
        self.assertEqual(quota['sheet_order'], keys)
        # 处置对账不变量仍然成立（eligible 是 M5 全量合格数，rendered 受配额/上限约束）。
        metrics = result['metrics']
        self.assertEqual(metrics['considered'], metrics['eligible'] + metrics['withheld'])
        self.assertEqual(metrics['eligible'], 5)
        self.assertEqual(metrics['rendered'], 4)

    def test_dense_urgent_film_is_surfaced_before_deadline(self):
        self.install_quota_catalog()
        # 不设保留席、不做跨链裁剪：五片全部入单，纯按全局出单优先级排序。
        result = self.quota_query('q-urgent', {'rules': [], 'minority_reserve': 0}, limit=5)
        rows = result['rows']
        self.assertEqual([row['key'] for row in rows][0], 'urgent-dense')
        urgent = rows[0]
        self.assertEqual(urgent['until'], AT + 300)
        self.assertGreater(urgent['quota']['urgency']['urgency'], 0.9)
        self.assertEqual(urgent['quota']['urgency']['cue_segments'], 10)
        self.assertGreater(urgent['score'], rows[1]['score'])
        # 急片在到期时刻之前仍可见（半开区间边界由既有 TRAP-23 测试覆盖）。
        self.assertIn('urgent-dense', result['chain_quota']['sheet_order'])

    def test_hold_mode_leaves_vacant_quota_and_states_remaining(self):
        self.install_quota_catalog()
        quota = {'shortfall': 'hold', 'minority_reserve': 0,
                 'rules': [{'relay': 'ja', 'slots': 2}]}
        result = self.quota_query('q-hold', quota, limit=5)

        report = result['chain_quota']
        self.assertEqual(result['metrics']['rendered'], 3)
        self.assertEqual(report['shortfall'], 'hold')
        self.assertEqual(report['limit'], 5)
        self.assertEqual(report['issued'], 3)
        self.assertEqual(report['remaining_slots'], 2)
        self.assertEqual(report['held_quota_slots'], 2)
        ja = self.chain_map(result)['ja']
        self.assertEqual(ja['language_chain'], ['en', 'ja', 'yue'])
        self.assertEqual((ja['quota'], ja['qualified'], ja['reserved_filled'],
                          ja['issued'], ja['remaining']), (2, 0, 0, 0, 2))
        # 留空的只是日语链配额；配额未覆盖的前排容量仍按全局序补了三片。
        self.assertEqual(report['sheet_order'], ['urgent-dense', 'main-long-a', 'main-long-c'])
        # 片单产物同时提供别名键，方便协调员入口读取。
        self.assertIs(result['quota_sheet'], report)

    def test_crossfill_mode_reassigns_vacant_chain_quota(self):
        self.install_quota_catalog()
        quota = {'shortfall': 'crossfill', 'minority_reserve': 0,
                 'rules': [{'relay': 'fr', 'slots': 2}]}
        result = self.quota_query('q-crossfill', quota, limit=4)

        report = result['chain_quota']
        self.assertEqual(report['shortfall'], 'crossfill')
        self.assertEqual(report['issued'], 4)
        self.assertEqual(report['remaining_slots'], 0)
        fr = self.chain_map(result)['fr']
        # 法语链只有一部合格片：自有配额 2 中填 1，缺的 1 席由其他链跨链补位。
        self.assertEqual((fr['quota'], fr['qualified'], fr['reserved_filled'],
                          fr['remaining']), (2, 1, 1, 1))
        self.assertEqual(report['crossfill_slots'], 3)
        keys = [row['key'] for row in result['rows']]
        self.assertIn('minor-fr', keys)
        self.assertEqual(set(keys), {'urgent-dense', 'main-long-a', 'main-long-c', 'minor-fr'})
        scores = [row['score'] for row in result['rows']]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_allocator_never_places_low_match_quota_pick_above_high_match_urgent(self):
        at = AT
        settings = QuotaSettings(shortfall='crossfill', minority_reserve=0,
                                 minority_relays=frozenset({'fr'}),
                                 rules=(QuotaRule('fr', 1),))

        def decision(key, value, match_score, closes, bounds, chain, seconds, segments):
            hit = Hit(row={'key': key, 'closes': closes,
                           'fields': {'cue_bounds': bounds}},
                      score=match_score, routes=('lexical', 'prefix', 'domain'),
                      overlap=('字幕',), edition=1)
            return Decision(hit, True, 'CHAIN_READY', value,
                            {'languages': chain, 'cue_seconds': seconds,
                             'cue_segment_count': segments, 'credits': 1})

        urgent = decision('high-match-urgent', 24.103448, 3 / 29, at + 120,
                           DENSE_24, ('en', 'zh', 'yue'), 24.0, 12)
        minor = decision('low-match-minority', 47.030303, 1 / 33, at + 86400,
                         [6, 31, 38, 60], ('en', 'fr', 'yue'), 47.0, 2)
        # 故意按“低匹配片在前”的乱序传入，证明分配器只认真实优先级。
        plan = allocate_sheet((minor, urgent), limit=2, at=at, settings=settings,
                              facts=BASE_FACTS)
        self.assertEqual([item.hit.row['key'] for item in plan.ordered],
                         ['high-match-urgent', 'low-match-minority'])
        self.assertGreater(plan.annotations['high-match-urgent']['sheet_score'],
                           plan.annotations['low-match-minority']['sheet_score'])
        self.assertEqual(plan.report['sheet_order'],
                         ['high-match-urgent', 'low-match-minority'])

    def test_claimed_film_exits_quota_candidate_order_and_sheet(self):
        self.install_quota_catalog()
        claim = {'event': 'claim-fr-1', 'target': 'minor-fr', 'revision': 1,
                 'kind': 'reservation', 'at': AT,
                 'data': {'request': 'claim-fr-ticket', 'opens': AT, 'closes': AT + 1800,
                          'skills': ['transcript', 'timing'], 'path': ['en', 'yue']}}
        self.assertFalse(self.desk.update(claim)['replayed'])

        result = self.quota_query('q-claimed', LAST_SEAT_QUOTA, limit=4)
        keys = [row['key'] for row in result['rows']]
        self.assertNotIn('minor-fr', keys)
        report = result['chain_quota']
        self.assertNotIn('minor-fr', report['sheet_order'])
        self.assertNotIn('minor-fr', report['candidate_order'])
        self.assertEqual(report['withheld']['CUE_REVIEW_ALREADY_CLAIMED'], ['minor-fr'])
        self.assertEqual(result['filters']['CUE_REVIEW_ALREADY_CLAIMED'], 1)
        # 法语链配额落空后由中文链跨链补入第五部候选，片单仍排满四席。
        self.assertEqual(report['remaining_slots'], 0)
        self.assertEqual(self.chain_map(result)['fr']['qualified'], 0)
        self.assertEqual(keys, ['urgent-dense', 'main-long-a', 'main-long-c', 'main-long-b'])

    def test_source_redesign_rejudges_recall_and_sheet_in_lockstep(self):
        self.install_quota_catalog()
        before_message = {'request': 'recall-before', 'query': '找 proofread', 'at': AT,
                          'limit': 4, 'facts': dict(BASE_FACTS), 'quota': LAST_SEAT_QUOTA}
        before_supply, before_edition = self.recall(before_message)
        self.assertEqual(before_edition.number, 1)
        before_keys = [hit.row['key'] for hit in before_supply.hits]
        self.assertIn('urgent-dense', before_keys)
        self.assertEqual(next(hit for hit in before_supply.hits if hit.row['key'] == 'urgent-dense')
                         .row['revision'], 1)

        # 片源改版：urgent-dense 升修订号 2，标题与字幕表整体改版。
        revised = make_row('urgent-dense', revision=2, label='改版后·加急密集字幕新片',
                           tags=['字幕', '复校', '加急', '改版'], bounds=DENSE_24,
                           closes=AT + 600, body='片源改版后的新版时间轴与标题。')
        staged = self.desk.stage({'batch': 'quota-delta', 'rows': [revised]})
        self.assertEqual(staged['quarantine'], [])
        released = self.desk.release({'batch': 'quota-delta', 'expected': 1})
        self.assertEqual(released['edition'], 2)

        after_message = {**before_message, 'request': 'recall-after'}
        after_supply, after_edition = self.recall(after_message)
        self.assertEqual(after_edition.number, 2)
        self.assertTrue(all(hit.edition == 2 for hit in after_supply.hits))
        redesigned = next(hit for hit in after_supply.hits if hit.row['key'] == 'urgent-dense')
        self.assertEqual(redesigned.row['revision'], 2)
        self.assertIn('改版后', redesigned.row['label'])

        result = self.quota_query('q-after-redesign', LAST_SEAT_QUOTA, limit=4)
        self.assertEqual(set(result['versions'].values()), {2})
        urgent = next(row for row in result['rows'] if row['key'] == 'urgent-dense')
        self.assertEqual(urgent['revision'], 2)
        self.assertIn('改版后', urgent['label'])
        # 出单顺序与倒排召回序都来自新版号，且与直接召回的融合名次一致；急片改版后仍居首。
        self.assertEqual(result['rows'][0]['key'], 'urgent-dense')
        self.assertEqual(result['chain_quota']['recall_order'],
                         [hit.row['key'] for hit in after_supply.hits])
        self.assertIn('urgent-dense', result['chain_quota']['recall_order'])

    def test_invalid_quota_override_is_rejected(self):
        self.install_quota_catalog()
        with self.assertRaisesRegex(Problem, 'QUOTA_SHORTFALL_INVALID'):
            self.quota_query('q-bad-mode', {'shortfall': 'leave-empty'})
        with self.assertRaises(Problem):
            self.quota_query('q-bad-rule', {'rules': [{'relay': 'fr', 'slots': 99}]})
        message = {'request': 'q-bad-shape', 'query': '找 proofread', 'at': AT, 'limit': 3,
                   'facts': dict(BASE_FACTS), 'quota': ['not', 'an', 'object']}
        with self.assertRaisesRegex(Problem, 'QUOTA_CONFIG_REQUIRED'):
            self.desk.lookup(message, self.reader)

    def test_http_entry_carries_quota_sheet(self):
        self.install_quota_catalog()
        message = {'request': 'http-quota', 'query': '找 proofread', 'at': AT, 'limit': 4,
                   'facts': dict(BASE_FACTS), 'quota': LAST_SEAT_QUOTA}
        status, answer = dispatch(self.desk, 'POST', ROUTE, message)
        self.assertEqual(status, 200)
        self.assertEqual(answer['rows'][-1]['key'], 'minor-fr')
        self.assertEqual(answer['chain_quota']['remaining_slots'], 0)

    def test_shipped_config_quota_section_keeps_sample_entry_contract(self):
        self.install_catalog()
        result = self.desk.lookup(self.case['normal'], self.reader)
        self.assertEqual(result['status'], 'matched')
        self.assertEqual(result['rows'][0]['key'], 'desk-a')
        self.assertEqual(result['rows'][0]['reason'], self.case['expect']['baseline'])
        chains = self.chain_map(result)
        self.assertEqual((chains['zh']['quota'], chains['zh']['qualified'],
                          chains['zh']['remaining']), (5, 1, 4))
        self.assertEqual((chains['fr']['quota'], chains['fr']['qualified'],
                          chains['fr']['remaining']), (1, 0, 1))
        self.assertEqual(result['chain_quota']['remaining_slots'], 5)
        self.assertEqual(result['rows'][0]['quota']['relay'], 'zh')

    def test_settings_merge_request_override_over_config(self):
        base = {'shortfall': 'hold', 'minority_relays': ['fr'],
                'rules': [{'relay': 'zh', 'slots': 2}]}
        merged = QuotaSettings.from_document(base, {'shortfall': 'crossfill'})
        self.assertEqual(merged.shortfall, 'crossfill')
        self.assertEqual(len(merged.rules), 1)
        self.assertEqual(merged.rules[0].relay, 'zh')
        replaced = QuotaSettings.from_document(
            base, {'rules': [{'relay': 'ja', 'slots': 1}]})
        self.assertEqual([rule.relay for rule in replaced.rules], ['ja'])
        disabled = QuotaSettings.from_document({'enabled': False}, None)
        self.assertFalse(disabled.enabled)
