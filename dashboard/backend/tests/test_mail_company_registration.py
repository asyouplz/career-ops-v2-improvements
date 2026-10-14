"""Mail-company selection and explicit registration use synthetic stores only."""
import copy
import datetime as dt
import unittest
from unittest import mock

import mail_store
import server
import test_mail_moves
import test_server


class MailCompanyRegistrationTests(unittest.TestCase):
    def setUp(self):
        test_server.StoreTests.setUp(self)
        self.store = test_mail_moves.MailFakeStore(self.c)
        self.export([])
        self.application_date = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date().isoformat()

    def export(self, jobs, **extra):
        return test_server.StoreTests.export(self, jobs, **extra)

    def seed(self, number, company='가상기업', role='재무회계 팀장', **extra):
        value = test_mail_moves.event(
            n=str(number), company=company, role=role,
            thread_id='synthetic-thread-' + str(number),
            event_id='synthetic-event-' + str(number),
            message_id='synthetic-message-' + str(number),
            event_at='2026-09-01T01:00:00.000000Z',
            needs_review=True, apply=False, applied=False,
            outcome='ambiguous_identity', job_id='synthetic-job-' + str(number),
            identity_source='operator_reviewed',
            identity_evidence='합성 메일에 명시된 회사와 직무를 확인했습니다.')
        value.update(extra)
        ledger = self.store.mail_ledger()
        ledger['events'][value['event_id']] = value
        server.atomic_json(self.c.data / 'dashboard-mail-ledger.json', ledger)
        return copy.deepcopy(value)

    def item(self, event):
        return next(item for item in self.store.mail_review()['items'] if item['event_id'] == event['event_id'])

    def mail_candidate(self, item, company='가상기업'):
        return next(candidate for candidate in item['candidates']
                    if candidate.get('kind') == 'mail_company' and candidate['company'] == company)

    def request(self, item, candidate, **extra):
        return {'event_id': item['event_id'], 'action': 'register',
                'expected_revision': item['revision'], 'candidate_id': candidate['candidate_id'],
                'role': candidate['role'], 'application_date': self.application_date, **extra}

    def state(self):
        return (copy.deepcopy(self.store.rows), self.store.mail_ledger(), self.store.decision_data(),
                (self.c.data / 'dashboard-manual-protection.json').read_bytes()
                if (self.c.data / 'dashboard-manual-protection.json').exists() else None)

    def assert_rejected_unchanged(self, request, status):
        before = self.state()
        with self.assertRaises(server.APIError) as raised:
            self.store.resolve_mail_review(request)
        self.assertEqual(raised.exception.status, status)
        self.assertEqual(self.state(), before)

    def test_candidates_include_existing_and_mail_only_company_without_creating_application(self):
        self.store.rows = [test_server.row(3, 'Applied')]
        current = self.seed(1, company='회사 확인 필요', role='직무 확인 필요')
        source = self.seed(2, role='직무 확인 필요')
        before = self.state()
        item = self.item(current)
        tracked = next(value for value in item['candidates'] if value.get('tracker_id') == 3)
        self.assertEqual((tracked['kind'], tracked['candidate_id']), ('application', 'tracker:3'))
        mail = self.mail_candidate(item)
        self.assertTrue(mail['candidate_id'].startswith('mail-company:'))
        self.assertEqual(mail['source_event_id'], source['event_id'])
        self.assertEqual(mail['status'], 'Unregistered')
        self.assertIsNone(mail.get('tracker_id'))
        self.assertEqual(self.state(), before)

    def test_candidates_exclude_unknown_inactive_footer_mentions_and_existing_exact_role(self):
        existing = test_server.row(3, 'Applied')
        existing.update(company='기존기업', role='재무회계 팀장')
        self.store.rows = [existing]
        current = self.seed(1, company='회사 확인 필요')
        self.seed(2, company='확인기업', evidence_text='합성 제안 근거. 추천 푸터: 우연언급기업')
        self.seed(3, company='기존기업')
        self.seed(4, company='삭제기업', outcome='review_dismissed')
        self.seed(5, company='이전기업', outcome='superseded')
        self.seed(6, company='채용회사 미공개 · 가상서치')
        self.seed(7, company='채용회사 미확인')
        self.seed(8, company='정상기업', identity_source='', identity_evidence='')
        mail_names = {value['company'] for value in self.item(current)['candidates']
                      if value.get('kind') == 'mail_company'}
        self.assertEqual(mail_names, {'확인기업', '정상기업'})

    def test_register_creates_manual_applied_and_preserves_mail_and_existing_manual_records(self):
        old_row = test_server.row(7, 'Hired')
        old_row['notes'] = '사용자가 직접 확인한 결과와 메모'
        self.store.rows = [old_row]
        old_decision = {'id': 'tracker_7', 'status': 'applied', 'origin': 'manual',
                        'tracker_id': 7, 'effective_at': '2026-09-02T01:00:00Z',
                        'updated_at': '2026-09-02T01:00:00Z', 'note': '직접 작성한 메모',
                        'job': self.store.tracker_job(old_row)}
        server.atomic_json(self.c.decisions, {'version': 1, 'decisions': {'tracker_7': old_decision}})
        self.store.record_manual_protection(row=old_row, key='tracker_7', decision=old_decision,
                                           at='2026-09-02T01:00:00Z')
        protection_before = server.read_json(self.c.data / 'dashboard-manual-protection.json')
        source = self.seed(1, kind='expired', reason='과거 검토기간 만료', evidence_text='합성 만료 안내 원문 근거')
        item = self.item(source)
        result = self.store.resolve_mail_review(self.request(item, self.mail_candidate(item)))
        self.assertTrue(result['ok'])
        self.assertEqual(len(self.store.rows), 2)
        self.assertEqual(self.store.rows[0], old_row)
        created = self.store.rows[1]
        self.assertEqual((created['company'], created['role'], created['status'], created['date']),
                         ('가상기업', '재무회계 팀장', 'Applied', self.application_date))
        decisions = self.store.decision_data()['decisions']
        self.assertEqual(decisions['tracker_7'], old_decision)
        manual = [value for value in decisions.values()
                  if str(value.get('tracker_id')) == str(created['num'])]
        self.assertTrue(manual)
        self.assertTrue(all(value['origin'] == 'manual' for value in manual))
        protections = server.read_json(self.c.data / 'dashboard-manual-protection.json')
        self.assertEqual(protections['rows']['7'], protection_before['rows']['7'])
        self.assertEqual(protections['decisions']['tracker_7'], protection_before['decisions']['tracker_7'])
        self.assertEqual(protections['rows'][str(created['num'])]['status'], 'Applied')
        linked = self.store.mail_ledger()['events'][source['event_id']]
        for field in ('kind', 'event_at', 'evidence_text', 'message_id', 'thread_id'):
            self.assertEqual(linked[field], source[field])
        self.assertEqual(linked['outcome'], 'history_only')
        self.assertFalse(linked['applied'])
        self.assertFalse(linked['apply'])
        self.assertEqual(str(linked['tracker_id']), str(created['num']))

    def test_register_links_only_current_source_and_same_thread_identity_siblings(self):
        current = self.seed(1, company='회사 확인 필요', role='직무 확인 필요')
        source = self.seed(2, event_at='2026-09-03T01:00:00Z')
        sibling = self.seed(3, thread_id=source['thread_id'], kind='pending')
        other_role = self.seed(4, thread_id=source['thread_id'], role='재무기획 팀장')
        other_thread = self.seed(5)
        before = self.store.mail_ledger()
        item = self.item(current)
        candidate = next(value for value in item['candidates']
                         if value.get('kind') == 'mail_company' and value.get('source_event_id') == source['event_id'])
        self.store.resolve_mail_review(self.request(item, candidate))
        ledger = self.store.mail_ledger()['events']
        for event in (current, source, sibling):
            linked = ledger[event['event_id']]
            self.assertEqual(linked['outcome'], 'history_only')
            self.assertFalse(linked['applied'])
            self.assertEqual(str(linked['tracker_id']), str(self.store.rows[0]['num']))
        for event in (other_role, other_thread):
            self.assertEqual(ledger[event['event_id']], before['events'][event['event_id']])

    def test_generic_mail_role_can_be_replaced_by_explicit_user_role(self):
        source = self.seed(1, role='직무 확인 필요')
        item = self.item(source)
        self.store.resolve_mail_review(self.request(item, self.mail_candidate(item), role='경영지원 부서장'))
        self.assertEqual((self.store.rows[0]['company'], self.store.rows[0]['role']), ('가상기업', '경영지원 부서장'))
        self.assertEqual(self.store.rows[0]['status'], 'Applied')

    def test_registration_cannot_duplicate_existing_company_role_or_reopen_manual_exclusion(self):
        source = self.seed(1, role='직무 확인 필요')
        existing = test_server.row(7, 'SKIP')
        existing.update(company='가상기업', role='재무회계 팀장', notes='사용자가 제외함')
        self.store.rows = [existing]
        self.store.record_manual_protection(row=existing, at='2026-09-02T01:00:00Z')
        item = self.item(source)
        self.assert_rejected_unchanged(self.request(item, self.mail_candidate(item), role=existing['role']), 409)

    def test_candidate_change_invalidates_revision_even_when_current_event_is_unchanged(self):
        current = self.seed(1, company='회사 확인 필요', role='직무 확인 필요')
        source = self.seed(2)
        item = self.item(current)
        request = self.request(item, self.mail_candidate(item))
        ledger = self.store.mail_ledger()
        ledger['events'][source['event_id']]['role'] = '재무기획 팀장'
        server.atomic_json(self.c.data / 'dashboard-mail-ledger.json', ledger)
        self.assert_rejected_unchanged(request, 409)

    def test_unknown_or_non_mail_candidate_is_rejected_before_registration(self):
        self.store.rows = [test_server.row(7, 'Applied')]
        source = self.seed(1)
        item = self.item(source)
        valid = self.mail_candidate(item)
        for candidate_id in ('mail-company:fabricated', 'tracker:7', ''):
            with self.subTest(candidate_id=candidate_id):
                self.assert_rejected_unchanged(self.request(item, valid, candidate_id=candidate_id), 400)

    def test_blank_role_invalid_date_and_future_date_cannot_create_application(self):
        source = self.seed(1)
        item = self.item(source)
        valid = self.mail_candidate(item)
        for fields in ({'role': '  '}, {'application_date': 'not-a-date'}, {'application_date': '2999-01-01'}):
            with self.subTest(fields=fields):
                self.assert_rejected_unchanged(self.request(item, valid, **fields), 400)

    def test_repeated_registration_does_not_create_a_second_application(self):
        source = self.seed(1)
        item = self.item(source)
        request = self.request(item, self.mail_candidate(item))
        self.assertTrue(self.store.resolve_mail_review(request)['ok'])
        rows = copy.deepcopy(self.store.rows)
        try:
            replay = self.store.resolve_mail_review(request)
        except server.APIError as error:
            self.assertEqual(error.status, 409)
        else:
            self.assertTrue(replay['ok'])
        self.assertEqual(self.store.rows, rows)
        self.assertEqual(len(self.store.rows), 1)
        linked = self.store.mail_ledger()['events'][source['event_id']]
        self.assertEqual(str(linked['tracker_id']), str(rows[0]['num']))
        self.assertEqual(linked['kind'], source['kind'])

    def test_partial_mail_link_retry_preserves_subsequent_manual_progress_without_duplicate(self):
        source = self.seed(1, kind='expired', event_at='2026-09-03T01:00:00.000000Z')
        sibling = self.seed(2, thread_id=source['thread_id'], kind='pending')
        item = self.item(source)
        request = self.request(item, self.mail_candidate(item))
        original_ingest = mail_store.ingest

        def fail_after_first_link(store, bundle, apply=False):
            partial = {**bundle, 'events': bundle['events'][:1]}
            summary = original_ingest(store, partial, apply)
            return {**summary, 'ok': False, 'errors': [{'code': 'synthetic_link_failure'}]}

        with mock.patch('mail_store.ingest', side_effect=fail_after_first_link):
            with self.assertRaises(server.APIError) as raised:
                self.store.resolve_mail_review(request)
        self.assertEqual(raised.exception.status, 503)
        self.assertTrue(raised.exception.details.get('partial_commit'))
        self.assertEqual(len(self.store.rows), 1)
        self.assertEqual(self.store.rows[0]['status'], 'Applied')
        ledger = self.store.mail_ledger()['events']
        self.assertEqual(sum(ledger[event['event_id']].get('outcome') == 'history_only'
                             for event in (source, sibling)), 1)
        receipt_file = self.c.data / 'dashboard-mail-registrations.json'
        receipt = next(iter(server.read_json(receipt_file)['entries'].values()))
        self.assertFalse(receipt.get('completed_at'))

        created = self.store.rows[0]
        original_set = self.store.set_canonical

        def append_note_like_canonical_cli(row, status, note, event_date=None):
            # set-status.mjs appends notes; the shared minimal fake replaces them.
            return original_set(row, status, row['notes'] + '; ' + note, event_date)

        with mock.patch.object(self.store, 'set_canonical', side_effect=append_note_like_canonical_cli):
            self.store.lifecycle(str(created['num']), {'status': 'Interview', 'note': '사용자가 새 면접 진행을 확인함',
                                                      'expected_updated_at': self.store.row_revision(created)})
        manual_rows = copy.deepcopy(self.store.rows)
        manual_decisions = self.store.decision_data()
        protection_bytes = (self.c.data / 'dashboard-manual-protection.json').read_bytes()
        self.assertTrue(self.store.resolve_mail_review(request)['ok'])
        self.assertEqual(self.store.rows, manual_rows)
        self.assertEqual(self.store.decision_data(), manual_decisions)
        self.assertEqual((self.c.data / 'dashboard-manual-protection.json').read_bytes(), protection_bytes)
        self.assertEqual(sum(call[0] == 'add' for call in self.store.calls), 1)
        ledger = self.store.mail_ledger()['events']
        for event in (source, sibling):
            linked = ledger[event['event_id']]
            self.assertEqual(linked['outcome'], 'history_only')
            self.assertFalse(linked['applied'])
            self.assertFalse(linked['needs_review'])
            for field in ('kind', 'event_at', 'evidence_text'):
                self.assertEqual(linked[field], event[field])
        receipt = next(iter(server.read_json(receipt_file)['entries'].values()))
        self.assertTrue(receipt['completed_at'])

    def test_canonical_save_failure_retry_completes_manual_record_and_protection(self):
        source = self.seed(1)
        item = self.item(source)
        request = self.request(item, self.mail_candidate(item))
        original_write = server.atomic_json

        def fail_manual_decision_write(path, value):
            if path == self.c.decisions:
                raise OSError('synthetic failure after canonical addition')
            return original_write(path, value)

        with mock.patch('server.atomic_json', side_effect=fail_manual_decision_write):
            with self.assertRaises(server.APIError) as raised:
                self.store.resolve_mail_review(request)
        self.assertTrue(raised.exception.details.get('partial_commit'))
        self.assertEqual(len(self.store.rows), 1)
        self.assertTrue((self.c.data / 'dashboard-write-journal.json').exists())
        self.assertFalse((self.c.data / 'dashboard-manual-protection.json').exists())

        self.assertTrue(self.store.resolve_mail_review(request)['ok'])
        self.assertEqual(sum(call[0] == 'add' for call in self.store.calls), 1)
        self.assertFalse((self.c.data / 'dashboard-write-journal.json').exists())
        created = self.store.rows[0]
        decisions = self.store.decision_data()['decisions']
        records = [value for value in decisions.values() if str(value.get('tracker_id')) == str(created['num'])]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['origin'], 'manual')
        protection = server.read_json(self.c.data / 'dashboard-manual-protection.json')
        self.assertEqual(protection['rows'][str(created['num'])]['status'], 'Applied')
        self.assertIn(records[0]['id'], protection['decisions'])
        linked = self.store.mail_ledger()['events'][source['event_id']]
        self.assertEqual(linked['outcome'], 'history_only')
        self.assertFalse(linked['applied'])


if __name__ == '__main__':
    unittest.main()
