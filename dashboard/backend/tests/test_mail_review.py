"""Review API/store regressions use only temporary synthetic records.

Import helper modules, not their TestCase classes, so unittest discovery does
not repeat the existing suites through this module.
"""
import copy
import unittest

import mail_store
import server
import test_mail_moves
import test_server


class MailReviewTests(unittest.TestCase):
    def setUp(self):
        test_server.StoreTests.setUp(self)
        self.store = test_mail_moves.MailFakeStore(self.c)
        self.export([])

    def export(self, jobs, **extra):
        return test_server.StoreTests.export(self, jobs, **extra)

    def ingest(self, **fields):
        value = test_mail_moves.event(**fields)
        summary = mail_store.ingest(self.store, test_mail_moves.bundle(value), True)
        self.assertTrue(summary['ok'])
        return value, summary

    def protect(self, number, status, at='2026-09-02T03:00:00Z'):
        server.atomic_json(self.c.data / 'dashboard-manual-protection.json', {
            'version': 1, 'rows': {str(number): {'status': status, 'at': at, 'source': 'manual'}}, 'decisions': {}})

    def review_item(self, event_id=None):
        items = self.store.mail_review()['items']
        self.assertTrue(items)
        return next(item for item in items if item['event_id'] == event_id) if event_id else items[0]

    def request(self, item, action='link', tracker_id=None):
        result = {'event_id': item['event_id'], 'action': action, 'expected_revision': item['revision']}
        if tracker_id is not None:
            result['tracker_id'] = tracker_id
        return result

    def test_existing_application_unresolved_rejection_is_visible_without_decision(self):
        self.store.rows = [test_server.row(1, 'Applied')]
        original = copy.deepcopy(self.store.rows)
        value, summary = self.ingest(kind='rejected', needs_review=True)
        self.assertEqual(summary['changes'][0]['outcome'], 'review_preserves_application')
        self.assertEqual(self.store.decision_data()['decisions'], {})
        self.assertEqual(self.store.rows, original)
        self.assertEqual([e['event_id'] for e in self.store.current_review_events()], [value['event_id']])
        self.assertEqual(self.store.mail_review()['count'], 1)
        snapshot = self.store.dashboard()
        self.assertEqual(snapshot['stats']['review'], 1)
        self.assertEqual(snapshot['review'][0]['mail_event_id'], value['event_id'])
        self.assertEqual(snapshot['applications'][0]['canonical_status'], 'Applied')
        self.assertEqual(snapshot['pending']['total'], 0)

    def test_expiry_conflicting_with_manual_rejection_stays_reviewable(self):
        self.store.rows = [test_server.row(1, 'Rejected')]
        self.protect(1, 'Rejected')
        original = copy.deepcopy(self.store.rows)
        value, summary = self.ingest(kind='expired', reason='검토기간 만료')
        self.assertEqual(summary['changes'][0]['outcome'], 'manual_state_preserved')
        self.assertEqual(self.store.rows, original)
        item = self.review_item(value['event_id'])
        self.assertEqual(item['kind'], 'expired')
        self.assertEqual(item['candidates'][0]['status'], 'Rejected')
        self.assertEqual(self.store.dashboard()['stats']['review'], 1)

    def test_dismiss_keeps_manual_decision_file_and_canonical_rows_unchanged(self):
        value, _ = self.ingest(kind='rejected', needs_review=True, company='회사 확인 필요')
        data = self.store.decision_data()
        key = next(iter(data['decisions']))
        data['decisions'][key].update(origin='manual', status='excluded', note='직접 작성한 제외 이유', effective_at='2026-09-03T01:00:00Z')
        data['updated_at'] = '2026-09-03T01:00:00Z'
        server.atomic_json(self.c.decisions, data)
        before_bytes = self.c.decisions.read_bytes()
        original_rows = copy.deepcopy(self.store.rows)
        item = self.review_item(value['event_id'])
        result = self.store.resolve_mail_review(self.request(item, action='dismiss'))
        self.assertTrue(result['ok'])
        self.assertEqual(self.c.decisions.read_bytes(), before_bytes)
        self.assertEqual(self.store.rows, original_rows)
        stored = self.store.mail_ledger()['events'][value['event_id']]
        self.assertEqual(stored['outcome'], 'review_dismissed')
        self.assertEqual(stored['review_resolution']['action'], 'dismiss')
        self.assertEqual(self.store.mail_review()['count'], 0)

    def test_stale_revision_returns_409_before_mutation(self):
        self.store.rows = [test_server.row(1, 'Applied')]
        value, _ = self.ingest(kind='rejected', company='회사 확인 필요', needs_review=True)
        item = self.review_item(value['event_id'])
        self.store.rows[0]['notes'] = '다른 화면에서 수정한 메모'
        before_ledger = self.store.mail_ledger()
        before_decisions = self.store.decision_data()
        before_rows = copy.deepcopy(self.store.rows)
        with self.assertRaises(server.APIError) as raised:
            self.store.resolve_mail_review(self.request(item, tracker_id='1'))
        self.assertEqual(raised.exception.status, 409)
        self.assertEqual(raised.exception.code, 'review_changed')
        self.assertEqual(self.store.mail_ledger(), before_ledger)
        self.assertEqual(self.store.decision_data(), before_decisions)
        self.assertEqual(self.store.rows, before_rows)

    def test_link_uses_selected_row_not_first_suggested_company(self):
        self.store.rows = [test_server.row(1, 'Applied'), test_server.row(2, 'Applied')]
        value, _ = self.ingest(kind='rejected', company='회사1', role='직무 확인 필요', needs_review=True)
        item = self.review_item(value['event_id'])
        self.assertEqual(item['candidates'][0]['tracker_id'], 1)
        result = self.store.resolve_mail_review(self.request(item, tracker_id='2'))
        self.assertTrue(result['ok'])
        self.assertEqual([(r['num'], r['status']) for r in self.store.rows], [(1, 'Applied'), (2, 'Rejected')])
        stored = self.store.mail_ledger()['events'][value['event_id']]
        self.assertEqual(str(stored['tracker_id']), '2')
        self.assertEqual(stored['identity_source'], 'operator_reviewed')
        self.assertEqual(self.store.mail_review()['count'], 0)
        self.assertEqual(result['dashboard']['stats']['review'], 0)

    def test_link_cannot_override_protected_exclusion(self):
        self.store.rows = [test_server.row(1, 'SKIP')]
        self.protect(1, 'SKIP', at='2026-09-01T00:00:00Z')
        value, _ = self.ingest(kind='rejected', company='회사 확인 필요', needs_review=True)
        item = self.review_item(value['event_id'])
        before = (copy.deepcopy(self.store.rows), self.store.mail_ledger(), self.store.decision_data())
        with self.assertRaises(server.APIError) as raised:
            self.store.resolve_mail_review(self.request(item, tracker_id='1'))
        self.assertEqual((raised.exception.status, raised.exception.code), (409, 'manual_state_preserved'))
        self.assertEqual((self.store.rows, self.store.mail_ledger(), self.store.decision_data()), before)

    def test_past_expiry_link_cannot_override_manual_rejected_state(self):
        self.assert_terminal_protection('Rejected', 'expired')

    def test_past_rejection_link_cannot_override_manual_hired_state(self):
        self.assert_terminal_protection('Hired', 'rejected')

    def assert_terminal_protection(self, status, kind):
        self.store.rows = [test_server.row(1, status)]
        self.store.rows[0]['notes'] = '사용자가 직접 확정한 결과'
        self.protect(1, status)
        value, _ = self.ingest(kind=kind, event_at='2026-09-01T01:00:00Z', needs_review=True)
        item = self.review_item(value['event_id'])
        before = (copy.deepcopy(self.store.rows), self.store.mail_ledger(), self.store.decision_data())
        with self.assertRaises(server.APIError) as raised:
            self.store.resolve_mail_review(self.request(item, tracker_id='1'))
        self.assertEqual((raised.exception.status, raised.exception.code), (409, 'manual_state_preserved'))
        self.assertEqual((self.store.rows, self.store.mail_ledger(), self.store.decision_data()), before)

    def test_review_badge_snapshot_and_queue_use_same_current_events(self):
        self.store.rows = [test_server.row(1, 'Applied')]
        self.ingest(kind='rejected', needs_review=True)
        self.ingest(n='2', kind='rejected', company='미확인회사', role='직무 확인 필요', needs_review=True, thread_id='thread2')
        queue = self.store.mail_review()
        snapshot = self.store.dashboard()
        self.assertEqual(queue['count'], 2)
        self.assertEqual(snapshot['stats']['review'], queue['count'])
        self.assertEqual(len(snapshot['review']), queue['count'])
        self.assertEqual(snapshot['mail_sync']['review_count'], queue['count'])
        self.assertEqual(self.store.mail_sync_status()['review_count'], queue['count'])

    def test_current_events_ignore_old_review_and_inactive_interpretations(self):
        base = test_mail_moves.event(kind='rejected', needs_review=True)
        events = {}
        def add(ident, at, tracker_id, **fields):
            value = {**base, 'event_id': ident, 'event_at': at, 'tracker_id': tracker_id, 'outcome': 'review_preserves_application', **fields}
            events[ident] = value
        add('old-review', '2026-09-01T01:00:00Z', 1)
        add('current-confirmed', '2026-09-02T01:00:00Z', 1, needs_review=False, outcome='applied')
        add('orphan-current', '2026-09-02T01:00:00Z', 2)
        add('newer-superseded', '2026-09-03T01:00:00Z', 2, outcome='superseded')
        add('dismissed', '2026-09-03T01:00:00Z', 3, outcome='review_dismissed')
        add('reviewer-confirmed', '2026-09-03T01:00:00Z', 4, review_resolution={'action': 'confirm'})
        selected = self.store.current_review_events({'version': 1, 'events': events, 'runs': {}})
        self.assertEqual([e['event_id'] for e in selected], ['orphan-current'])

    def test_superseded_mail_decision_is_not_visible_as_pending_or_excluded(self):
        value, _ = self.ingest(kind='rejected', needs_review=True, company='이전분류회사')
        data = self.store.decision_data()
        key = next(iter(data['decisions']))
        # Simulate a retained historical card after successor/reclassification.
        # Its event's inactive state is authoritative even without a UI flag.
        data['decisions'][key].update(needs_review=False, status='pending', superseded_by='new-mail-card')
        server.atomic_json(self.c.decisions, data)
        ledger = self.store.mail_ledger()
        ledger['events'][value['event_id']].update(outcome='superseded', needs_review=False, applied=False, superseded_by='new-event')
        server.atomic_json(self.c.data / 'dashboard-mail-ledger.json', ledger)
        snapshot = self.store.dashboard()
        self.assertEqual(snapshot['pending']['total'], 0)
        self.assertEqual(snapshot['excluded']['total'], 0)
        self.assertEqual(snapshot['stats']['review'], 0)
        self.assertNotIn(key, [job['id'] for group in snapshot['sites'] for job in group['jobs']])


if __name__ == '__main__':
    unittest.main()
