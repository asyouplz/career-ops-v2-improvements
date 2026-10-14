"""Synthetic replay, identity, and manual-state protection regressions."""
import copy
import unittest

import mail_store
import server
from test_server import StoreTests, row
from test_mail_moves import MailFakeStore, bundle, event


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        StoreTests.setUp(self)
        self.store = MailFakeStore(self.c)
        self.export([])

    export = StoreTests.export

    def protect(self, rows=None, decisions=None):
        server.atomic_json(self.c.data / 'dashboard-manual-protection.json', {'version': 1, 'rows': rows or {}, 'decisions': decisions or {}})

    def test_same_kind_identity_fix_replays_once_and_preserves_original(self):
        initial = event(kind='rejected', company='회사 확인 필요', role='결과 메일', needs_review=True)
        mail_store.ingest(self.store, bundle(initial), True)
        old_key = next(iter(self.store.decision_data()['decisions']))
        corrected = dict(initial, company='실제회사', role='재무 팀장', needs_review=False)
        first = mail_store.ingest(self.store, bundle(corrected), True)
        second = mail_store.ingest(self.store, bundle(corrected), True)
        self.assertEqual((first['applied_count'], second['duplicate_count']), (1, 1))
        self.assertEqual(len(self.store.rows), 1)
        self.assertNotIn(old_key, self.store.decision_data()['decisions'])
        ledger = self.store.mail_ledger()
        self.assertEqual(ledger['events'][initial['event_id']]['revisions'][0]['event']['company'], '회사 확인 필요')
        self.assertEqual(ledger['decision_revisions'][0]['decision']['id'], old_key)

    def test_reclassification_replaces_generated_reason_but_keeps_edited_note(self):
        initial = event(needs_review=True, reason='과거 자동 판단')
        mail_store.ingest(self.store, bundle(initial), True)
        corrected = dict(initial, needs_review=False, reason='수정된 자동 판단')
        mail_store.ingest(self.store, bundle(corrected), True)
        key, decision = next(iter(self.store.decision_data()['decisions'].items()))
        self.assertEqual(decision['note'], '수정된 자동 판단')
        data = self.store.decision_data()
        data['decisions'][key]['note'] = '내가 편집한 메모'
        server.atomic_json(self.c.decisions, data)
        mail_store.ingest(self.store, bundle(dict(corrected, reason='다시 대조한 판단')), True)
        self.assertEqual(self.store.decision_data()['decisions'][key]['note'], '내가 편집한 메모')
        self.assertEqual(self.store.mail_ledger()['decision_revisions'][0]['decision']['note'], '과거 자동 판단')

    def test_changed_kind_scope_supersedes_false_rejection_and_records_coffee(self):
        initial = event(kind='rejected', company='회사 확인 필요', needs_review=True)
        mail_store.ingest(self.store, bundle(initial), True)
        corrected = event(kind='coffee_chat', company='명시회사', role='커피챗', coffee_chat_stage='scheduled', coffee_chat_note='화요일 일정 확정', reclassification_scope={'thread_id': 'thread1', 'message_id': 'message1'})
        mail_store.ingest(self.store, bundle(corrected, recomputed_threads=['thread1']), True)
        old = self.store.mail_ledger()['events'][initial['event_id']]
        self.assertEqual(old['outcome'], 'superseded')
        self.assertFalse(old['needs_review'])
        self.assertEqual(old['superseded_by'], corrected['event_id'])
        self.assertEqual(self.store.rows[0]['status'], 'Responded')
        self.assertEqual(self.store.mail_review()['count'], 0)
        decision = next(iter(self.store.decision_data()['decisions'].values()))
        self.assertEqual(decision['coffee_chat_stage'], 'scheduled')

    def test_complete_thread_retraction_retires_only_unconfirmed_mail_card(self):
        uncertain = event(kind='rejected', needs_review=True)
        mail_store.ingest(self.store, bundle(uncertain), True)
        mail_store.ingest(self.store, bundle(recomputed_threads=['thread1']), True)
        self.assertEqual(self.store.mail_review()['count'], 0)
        self.assertEqual(self.store.mail_ledger()['events'][uncertain['event_id']]['outcome'], 'superseded')
        confirmed = event(n='2', kind='applied', thread_id='confirmed')
        mail_store.ingest(self.store, bundle(confirmed), True)
        before = copy.deepcopy(self.store.rows)
        mail_store.ingest(self.store, bundle(recomputed_threads=['confirmed']), True)
        self.assertEqual(self.store.rows, before)
        self.assertEqual(self.store.mail_ledger()['events'][confirmed['event_id']]['outcome'], 'applied')

    def test_incomplete_thread_reclassification_cannot_retract(self):
        with self.assertRaises(server.APIError):
            mail_store.ingest(self.store, bundle(recomputed_threads=['thread1'], complete=False), True)
        self.assertFalse(self.c.decisions.exists())

    def test_explicit_bilingual_alias_and_full_role_link_unique_result(self):
        existing = row(2081, 'Applied')
        existing.update(company='비에이티(BAT)', role='Finance Team Lead')
        self.store.rows = [existing]
        result = mail_store.ingest(self.store, bundle(event(kind='rejected', company='BAT', role='Finance Team Lead')), True)
        self.assertEqual(result['applied_count'], 1)
        self.assertEqual(len(self.store.rows), 1)
        self.assertEqual(self.store.rows[0]['status'], 'Rejected')
        saved = next(iter(self.store.mail_ledger()['events'].values()))
        self.assertEqual(saved['identity_source'], 'explicit_bilingual_alias')

    def test_literal_alias_field_links_bare_english_to_bare_korean_company(self):
        existing = row(2081, 'Applied')
        existing.update(company='비에이티', role='Finance Team Lead')
        self.store.rows = [existing]
        result = mail_store.ingest(self.store, bundle(event(kind='rejected', company='BAT', company_aliases=['BAT', '비에이티', 'BAT(비에이티)'], role='Finance Team Lead')), True)
        self.assertEqual(result['applied_count'], 1)
        self.assertEqual(len(self.store.rows), 1)
        self.assertEqual(self.store.rows[0]['status'], 'Rejected')

    def test_legal_corporation_markers_normalize_without_role_fuzziness(self):
        for name in ('(주)위펀', '㈜위펀', '주식회사 위펀', '위펀 주식회사', '위펀(주)'):
            with self.subTest(company=name):
                self.assertTrue(mail_store.exact_identity({'company': name, 'role': '재무 팀장'}, {'company': '위펀', 'role': '재무 팀장'}))
                self.assertEqual(mail_store.explicit_company_aliases(name), {'위펀'})
                self.assertFalse(mail_store.exact_identity({'company': name, 'role': '[위펀] 재무 팀장'}, {'company': '위펀', 'role': '재무 팀장'}))
        self.assertEqual(mail_store.normalized_company_name('회사㈜사업부'), '회사(주)사업부')

    def test_legal_marker_match_reaches_canonical_despite_existing_mail_card(self):
        initial = event(kind='rejected', company='위펀', role='재무 팀장', needs_review=True)
        mail_store.ingest(self.store, bundle(initial), True)
        existing = row(7, 'Applied')
        existing.update(company='(주)위펀', role='재무 팀장')
        self.store.rows = [existing]
        result = mail_store.ingest(self.store, bundle(dict(initial, needs_review=False)), True)
        self.assertEqual(result['applied_count'], 1)
        self.assertEqual(len(self.store.rows), 1)
        self.assertEqual(self.store.rows[0]['status'], 'Rejected')

    def test_same_company_different_role_spelling_stays_review_without_new_row(self):
        cases = [('똑똑홀딩스', '회계·재무총괄 — 자금 집행 및 세무/결산(시니어급)', '[회계·재무총괄]자금 집행 및 세무/결산(시니어급)'), ('크레이버', '회계세무팀 팀장', '[Craver] 회계세무팀 팀장')]
        for number, (company, old_role, mail_role) in enumerate(cases, 1):
            existing = row(number, 'Applied')
            existing.update(company=company, role=old_role)
            self.store.rows = [existing]
            mail = event(n='role-' + str(number), kind='rejected', company=company, role=mail_role)
            result = mail_store.ingest(self.store, bundle(mail), True)
            self.assertEqual(result['review_count'], 1)
            self.assertEqual(len(self.store.rows), 1)
            self.assertEqual(self.store.rows[0]['status'], 'Applied')
            self.assertTrue(self.store.mail_ledger()['events'][mail['event_id']]['needs_review'])

    def test_explicit_distinct_posting_can_create_another_role_at_same_company(self):
        existing = row(1, 'Applied')
        existing.update(company='크레이버', role='회계세무팀 팀장', notes='https://www.wanted.co.kr/wd/111')
        self.store.rows = [existing]
        mail = event(kind='applied', company='크레이버', role='재무 분석가', job_url='https://www.wanted.co.kr/wd/222')
        result = mail_store.ingest(self.store, bundle(mail), True)
        self.assertEqual(result['applied_count'], 1)
        self.assertEqual(len(self.store.rows), 2)

    def test_alias_only_role_difference_does_not_create_a_duplicate(self):
        existing = row(1, 'Applied')
        existing.update(company='비에이티', role='회계 팀장')
        self.store.rows = [existing]
        mail = event(kind='rejected', company='BAT', company_aliases=['BAT', '비에이티'], role='[BAT] 회계 팀장')
        result = mail_store.ingest(self.store, bundle(mail), True)
        self.assertEqual(result['review_count'], 1)
        self.assertEqual(len(self.store.rows), 1)
        self.assertEqual(self.store.rows[0]['status'], 'Applied')

    def test_canonical_parenthetical_brand_blocks_duplicate_without_auto_link(self):
        existing = row(2061, 'Rejected')
        existing.update(company='(주)브레이브모바일 (숨고)', role='Finance Group Leader')
        self.store.rows = [existing]
        mail = event(kind='applied', company='브레이브모바일', role='[숨고] Finance Group Leader', reason='지원 접수 확인')
        result = mail_store.ingest(self.store, bundle(mail), True)
        self.assertEqual(result['review_count'], 1)
        self.assertEqual(len(self.store.rows), 1)
        self.assertEqual(self.store.rows[0]['status'], 'Rejected')
        self.assertNotIn('tracker_id', self.store.mail_ledger()['events'][mail['event_id']])

    def test_canonical_slash_brand_blocks_duplicate_without_guessing_role(self):
        cases = [('바인드 / 애슬러', '바인드', 'Finance Lead', '[애슬러] Finance Lead'), ('힐링페이퍼 / 강남언니', '힐링페이퍼', '재무 자동화(AX) 매니저', '재무 자동화(AX) 매니저')]
        for index, (company, incoming_company, role, incoming_role) in enumerate(cases, 1):
            existing = row(index, 'Rejected')
            existing.update(company=company, role=role)
            self.store.rows = [existing]
            mail = event(n='brand-' + str(index), kind='applied', company=incoming_company, role=incoming_role, reason='지원 접수 확인')
            result = mail_store.ingest(self.store, bundle(mail), True)
            self.assertEqual(result['review_count'], 1)
            self.assertEqual(len(self.store.rows), 1)
            self.assertEqual(self.store.rows[0]['status'], 'Rejected')
            self.assertNotIn('tracker_id', self.store.mail_ledger()['events'][mail['event_id']])

    def test_linked_thread_with_changed_company_spelling_cannot_create_new_row(self):
        existing = row(1, 'Responded')
        existing.update(company='타이드풀', role='커피챗')
        self.store.rows = [existing]
        reviewed = event(kind='coffee_chat', company='타이드풀', role='커피챗', tracker_id='1', identity_source='operator_reviewed', identity_evidence='사용자와 원문 대조로 확인한 회사')
        mail_store.ingest(self.store, bundle(reviewed), True)
        followup = event(n='2', kind='coffee_chat', company='타이드풀 이준호', role='커피챗', coffee_chat_stage='scheduled', event_at='2026-09-02T01:00:00Z')
        result = mail_store.ingest(self.store, bundle(followup), True)
        self.assertEqual(result['review_count'], 1)
        self.assertEqual(len(self.store.rows), 1)
        saved = self.store.mail_ledger()['events'][followup['event_id']]
        self.assertTrue(saved['needs_review'])
        self.assertIn('같은 메일 대화', saved['identity_note'])

    def test_linked_thread_distinct_posting_is_not_treated_as_duplicate(self):
        existing = row(1, 'Applied')
        existing.update(company='첫회사', role='회계 팀장', notes='https://www.wanted.co.kr/wd/111')
        self.store.rows = [existing]
        reviewed = event(kind='applied', company='첫회사', role='회계 팀장', tracker_id='1', identity_source='operator_reviewed', identity_evidence='사용자가 공고 번호를 대조한 기록', job_url='https://www.wanted.co.kr/wd/111')
        mail_store.ingest(self.store, bundle(reviewed), True)
        followup = event(n='2', kind='applied', company='다른회사', role='재무 분석가', job_url='https://www.wanted.co.kr/wd/222')
        result = mail_store.ingest(self.store, bundle(followup), True)
        self.assertEqual(result['applied_count'], 1)
        self.assertEqual(len(self.store.rows), 2)

    def test_old_bare_alias_review_card_does_not_hide_matching_canonical_row(self):
        old = event(kind='rejected', company='BAT', role='Finance Team Lead', needs_review=True)
        mail_store.ingest(self.store, bundle(old), True)
        existing = row(2081, 'Applied')
        existing.update(company='비에이티(BAT)', role='Finance Team Lead')
        self.store.rows = [existing]
        corrected = dict(old, needs_review=False)
        result = mail_store.ingest(self.store, bundle(corrected), True)
        self.assertEqual(result['applied_count'], 1)
        self.assertEqual(len(self.store.rows), 1)
        self.assertEqual(self.store.rows[0]['status'], 'Rejected')
        self.assertEqual(self.store.mail_review()['count'], 0)

    def test_alias_never_merges_multiple_requisitions_or_different_role(self):
        for role in ('Finance Team Lead', 'Finance Analyst'):
            first, second = row(1, 'Applied'), row(2, 'Applied')
            first.update(company='비에이티(BAT)', role=role, notes='https://www.wanted.co.kr/wd/111')
            second.update(company='비에이티(BAT)', role=role, notes='https://www.wanted.co.kr/wd/222')
            self.store.rows = [first, second]
            normalized = mail_store.validate_bundle(bundle(event(kind='rejected', company='BAT', role='Finance Team Lead')))[0]
            resolved = mail_store.resolve_job(self.store, normalized, self.store.mail_ledger(), self.store.decision_data(), self.store.rows, [])
            self.assertIsNone(resolved[3])
            if role == 'Finance Team Lead':
                self.assertTrue(normalized['needs_review'])

    def test_same_day_prior_mail_cannot_override_full_manual_timestamp(self):
        self.store.rows = [row(1, 'Applied')]
        self.protect(rows={'1': {'status': 'Applied', 'at': '2026-09-01T03:00:00Z', 'source': 'manual'}})
        before = copy.deepcopy(self.store.rows)
        result = mail_store.ingest(self.store, bundle(event(kind='rejected', event_at='2026-09-01T02:59:59Z')), True)
        self.assertEqual(result['changes'][0]['outcome'], 'manual_state_preserved')
        self.assertEqual(self.store.rows, before)

    def test_missing_manual_timestamp_and_invalid_protection_fail_closed(self):
        initial = event(needs_review=True)
        mail_store.ingest(self.store, bundle(initial), True)
        data = self.store.decision_data()
        previous = next(iter(data['decisions'].values()))
        previous.update(origin='manual', effective_at='', updated_at='', note='수기 상태')
        server.atomic_json(self.c.decisions, data)
        result = mail_store.ingest(self.store, bundle(event(n='2', kind='coffee_chat')), True)
        self.assertEqual(result['changes'][0]['outcome'], 'manual_state_timestamp_missing')
        self.assertFalse(self.store.rows)
        self.assertEqual(next(iter(self.store.decision_data()['decisions'].values()))['note'], '수기 상태')
        self.protect(rows={'1': {'status': 'Applied'}})
        with self.assertRaises(server.APIError) as error:
            mail_store.ingest(self.store, bundle(event(n='3', kind='interview')), True)
        self.assertEqual(error.exception.code, 'manual_protection_invalid')

    def test_date_only_actual_cli_change_blocks_ambiguous_same_day_mail(self):
        self.store.rows = [row(1, 'Applied')]
        self.c.tracker.with_name('status-log.tsv').write_text('1\t2026-09-01\tEvaluated\tApplied\tset-status\t\n')
        result = mail_store.ingest(self.store, bundle(event(kind='rejected')), True)
        self.assertEqual(result['changes'][0]['outcome'], 'same_day_canonical_state_preserved')
        self.assertEqual(self.store.rows[0]['status'], 'Applied')
        self.assertTrue(self.store.mail_ledger()['events'][event(kind='rejected')['event_id']]['needs_review'])

    def test_same_day_proven_mail_transition_allows_later_mail(self):
        mail_store.ingest(self.store, bundle(event(kind='applied')), True)
        self.c.tracker.with_name('status-log.tsv').write_text('1\t2026-09-01\tEvaluated\tApplied\tset-status\t\n')
        result = mail_store.ingest(self.store, bundle(event(n='2', kind='interview', event_at='2026-09-01T02:00:00Z')), True)
        self.assertEqual(result['applied_count'], 1)
        self.assertEqual(self.store.rows[0]['status'], 'Interview')

    def test_status_log_without_actual_change_does_not_block_same_day_mail(self):
        self.store.rows = [row(1, 'Applied')]
        self.c.tracker.with_name('status-log.tsv').write_text('1\t2026-09-01\tApplied\tApplied\tset-status\t\n')
        result = mail_store.ingest(self.store, bundle(event(kind='rejected')), True)
        self.assertEqual(result['applied_count'], 1)

    def test_explicit_manual_note_follows_corrected_identity_and_conflicts_are_preserved(self):
        old = event(needs_review=True, company='확인필요', reason='자동 이유')
        mail_store.ingest(self.store, bundle(old), True)
        data = self.store.decision_data()
        old_key = next(iter(data['decisions']))
        data['decisions'][old_key]['note'] = '이전 카드에 쓴 수기 메모'
        target = mail_store.event_job(mail_store.validate_bundle(bundle(dict(old, company='실제회사')))[0])
        data['decisions'][target['id']] = {'id': target['id'], 'status': 'pending', 'job': target, 'origin': 'mail', 'note': '대상 카드의 수기 메모', 'reason': '자동 이유'}
        server.atomic_json(self.c.decisions, data)
        server.atomic_json(self.c.data / 'dashboard-movements.json', {'version': 1, 'events': [{'id': 'note-proof', 'kind': 'note', 'source': 'manual', 'job_id': old_key, 'note': '이전 카드에 쓴 수기 메모', 'at': '2026-09-02T01:00:00Z'}], 'undos': {}})
        mail_store.ingest(self.store, bundle(dict(old, company='실제회사', needs_review=False)), True)
        current = self.store.decision_data()['decisions'][target['id']]
        self.assertIn('대상 카드의 수기 메모', current['note'])
        self.assertIn('[재분류 전 메모]', current['note'])
        self.assertIn('이전 카드에 쓴 수기 메모', current['note'])
        self.assertEqual(current['reconciled_notes'][0]['movement_id'], 'note-proof')

    def test_matching_protected_status_links_evidence_without_rewriting_manual_record(self):
        self.store.rows = [row(1, 'Rejected')]
        self.store.rows[0]['notes'] = '사용자가 직접 기록한 메모'
        self.protect(rows={'1': {'status': 'Rejected', 'at': '2026-09-01T03:00:00Z', 'source': 'manual'}})
        before = copy.deepcopy(self.store.rows)
        result = mail_store.ingest(self.store, bundle(event(kind='rejected')), True)
        self.assertEqual(result['changes'][0]['outcome'], 'manual_state_evidence_linked')
        self.assertEqual(self.store.rows, before)
        self.assertFalse(self.store.decision_data()['decisions'])

    def test_future_mail_can_advance_manual_application_but_not_exclusion(self):
        self.store.rows = [row(1, 'Applied')]
        self.protect(rows={'1': {'status': 'Applied', 'at': '2026-09-01T00:00:00Z', 'source': 'manual'}})
        mail_store.ingest(self.store, bundle(event(kind='interview')), True)
        self.assertEqual(self.store.rows[0]['status'], 'Interview')
        self.store.rows = [row(1, 'SKIP')]
        self.protect(rows={'1': {'status': 'SKIP', 'at': '2026-09-01T00:00:00Z', 'source': 'manual'}})
        result = mail_store.ingest(self.store, bundle(event(n='2', kind='applied')), True)
        self.assertEqual(result['changes'][0]['outcome'], 'manual_exclusion_preserved')
        self.assertEqual(self.store.rows[0]['status'], 'SKIP')

    def test_expired_is_discarded_and_preserves_application_history(self):
        self.store.rows = [row(1, 'Applied')]
        mail_store.ingest(self.store, bundle(event(kind='expired', reason='검토기간 만료')), True)
        self.assertEqual(self.store.rows[0]['status'], 'Discarded')
        record = next(iter(self.store.decision_data()['decisions'].values()))
        self.assertTrue(record['ever_applied'])
        self.assertTrue(record['expired'])
        self.assertFalse(record['withdrawn'])
        self.assertEqual(len(self.store.dashboard()['applications']), 1)

    def test_reviewer_link_is_audited_and_automatic_replay_cannot_revert_it(self):
        self.store.rows = [row(1, 'Applied')]
        initial = event(kind='rejected', company='회사 확인 필요', needs_review=True)
        mail_store.ingest(self.store, bundle(initial), True)
        reviewed = dict(initial, company='회사1', role='회계 팀장', tracker_id='1', identity_source='operator_reviewed', identity_evidence='회사와 전체 직무를 원문에서 대조했습니다.', needs_review=False, review_resolution={'action': 'confirm', 'at': '2026-09-02T01:00:00Z'})
        mail_store.ingest(self.store, bundle(reviewed), True)
        replay = mail_store.ingest(self.store, bundle(initial), True)
        self.assertEqual(replay['duplicate_count'], 1)
        self.assertEqual(self.store.rows[0]['status'], 'Rejected')
        self.assertEqual(self.store.mail_review()['count'], 0)
        self.assertEqual(len(self.store.mail_ledger()['events'][initial['event_id']]['revisions']), 1)

    def test_manual_exclusion_cannot_be_bypassed_by_review_confirmation(self):
        self.store.rows = [row(1, 'SKIP')]
        self.protect(rows={'1': {'status': 'SKIP', 'at': '2026-09-01T00:00:00Z', 'source': 'manual'}})
        reviewed = event(kind='rejected', tracker_id='1', identity_source='operator_reviewed', identity_evidence='대조 근거', review_resolution={'action': 'confirm', 'at': '2026-09-02T01:00:00Z'})
        result = mail_store.ingest(self.store, bundle(reviewed), True)
        self.assertEqual(result['changes'][0]['outcome'], 'manual_exclusion_preserved')
        self.assertEqual(self.store.rows[0]['status'], 'SKIP')

    def test_changed_kind_and_identity_cannot_evade_old_manual_decision(self):
        initial = event(kind='rejected', company='확인필요', needs_review=True)
        mail_store.ingest(self.store, bundle(initial), True)
        old_key = next(iter(self.store.decision_data()['decisions']))
        data = self.store.decision_data()
        data['decisions'][old_key].update(origin='manual', status='excluded', note='사용자 제외')
        server.atomic_json(self.c.decisions, data)
        self.protect(decisions={old_key: {'status': 'excluded', 'at': '2026-09-01T02:00:00Z', 'source': 'manual'}})
        corrected = event(kind='coffee_chat', company='실제회사', role='커피챗', event_at='2026-09-02T01:00:00Z', reclassification_scope={'thread_id': 'thread1', 'message_id': 'message1'})
        result = mail_store.ingest(self.store, bundle(corrected), True)
        self.assertEqual(result['changes'][0]['outcome'], 'manual_exclusion_preserved')
        self.assertFalse(self.store.rows)
        self.assertEqual(self.store.decision_data()['decisions'][old_key]['note'], '사용자 제외')

    def test_protected_expiry_conflict_stays_reviewable_without_status_change(self):
        self.store.rows = [row(1, 'Rejected')]
        self.protect(rows={'1': {'status': 'Rejected', 'at': '2026-09-02T00:00:00Z', 'source': 'manual'}})
        expired = event(kind='expired')
        result = mail_store.ingest(self.store, bundle(expired), True)
        self.assertEqual(result['changes'][0]['outcome'], 'manual_state_preserved')
        self.assertTrue(self.store.mail_ledger()['events'][expired['event_id']]['needs_review'])
        self.assertEqual(self.store.rows[0]['status'], 'Rejected')

    def test_legacy_operator_link_is_preserved_without_new_resolution_field(self):
        reviewed = event(kind='applied', identity_source='operator_reviewed', identity_evidence='기존 원문 수기 대조', apply=False)
        mail_store.ingest(self.store, bundle(reviewed), True)
        replay = event(kind='applied', needs_review=True)
        result = mail_store.ingest(self.store, bundle(replay), True)
        self.assertEqual(result['duplicate_count'], 1)
        self.assertEqual(self.store.mail_ledger()['events'][reviewed['event_id']]['identity_source'], 'operator_reviewed')

    def test_dismissed_event_is_never_revived_by_classifier_replay(self):
        initial = event(needs_review=True)
        mail_store.ingest(self.store, bundle(initial), True)
        ledger = self.store.mail_ledger()
        ledger['events'][initial['event_id']].update(needs_review=False, outcome='review_dismissed', review_resolution={'action': 'dismiss', 'at': '2026-09-02T01:00:00Z'})
        server.atomic_json(self.c.data / 'dashboard-mail-ledger.json', ledger)
        changed = dict(initial, kind='rejected', needs_review=False)
        result = mail_store.ingest(self.store, bundle(changed), True)
        self.assertEqual(result['duplicate_count'], 1)
        self.assertFalse(self.store.rows)
        self.assertEqual(self.store.mail_ledger()['events'][initial['event_id']]['outcome'], 'review_dismissed')


if __name__ == '__main__':
    unittest.main()
