"""Offline synthetic MIME regressions for classification and Gmail eligibility."""
import base64
import copy
import datetime as dt
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mail-sync'))
import classifier
import gmail_api
import gmail_sync
import worker


def message(ident, subject, body, sent=False, extra_headers=()):
    return {'id': str(ident), 'internal_date': str(1791849600000 + int(ident) * 3600000),
            'label_ids': ['SENT'] if sent else ['INBOX'],
            'payload': {'mime_type': 'text/plain',
                        'headers': [{'name': 'Subject', 'value': subject}, *extra_headers],
                        'body': {'base64_url_content': base64.urlsafe_b64encode(body.encode()).decode()}}}


def classify(*messages):
    return classifier.classify_thread({'id': 'synthetic-thread', 'messages': list(messages)})


class ClassificationTests(unittest.TestCase):
    coffee_subject = '[ 커피챗 제안 - 홍길동 님 ] 안녕하세요. 가상회사 대표 입니다.'

    def test_general_compensation_condition_is_a_coffee_proposal(self):
        events = classify(message(1, self.coffee_subject, '현재 연봉이 1억이 넘는 분들은 아직 저희가 모시기 현실적으로 어렵지 않을까 합니다.'))
        self.assertEqual([(e['kind'], e['company'], e['role']) for e in events], [('proposal_unanswered', '가상회사', '커피챗')])
        self.assertEqual(events[0]['reason'], '커피챗 제안')
        self.assertFalse(events[0]['needs_review'])

    def test_coffee_acceptance_and_confirmation_keep_separate_evidence(self):
        events = classify(message(1, self.coffee_subject, '커피챗을 제안드립니다.'),
                          message(2, 'Re: ' + self.coffee_subject, '네 좋습니다. 커피챗 참석하겠습니다.', sent=True),
                          message(3, 'Re: ' + self.coffee_subject, '그럼 목요일 오후 4시에 뵙겠습니다.'))
        self.assertEqual([e['kind'] for e in events], ['proposal_unanswered', 'coffee_chat', 'coffee_chat'])
        self.assertEqual([e.get('coffee_chat_stage') for e in events], [None, 'accepted', 'scheduled'])
        self.assertEqual([e['apply'] for e in events], [False, False, True])
        self.assertIn('목요일 오후 4시', events[-1]['coffee_chat_note'])
        self.assertNotIn('scheduled_at', events[-1])  # no invented absolute date/timezone

    def test_request_to_confirm_proposed_dates_is_not_a_confirmed_schedule(self):
        events = classify(message(1, self.coffee_subject, '커피챗을 제안드립니다.'),
                          message(2, 'Re: ' + self.coffee_subject, '네 좋습니다.\n1순위: 10월 20일 화요일 오후 3시\n2순위: 10월 21일 수요일 오전 10시\n편하신 일정으로 확정해 주시면 감사하겠습니다.', sent=True))
        self.assertEqual(events[-1]['kind'], 'coffee_chat')
        self.assertEqual(events[-1]['coffee_chat_stage'], 'accepted')

    def test_ranked_confirmation_keeps_prior_literal_date_in_note(self):
        events = classify(message(1, self.coffee_subject, '커피챗을 제안드립니다.'),
                          message(2, 'Re: ' + self.coffee_subject, '네 좋습니다.\n1순위: 10월 20일 화요일 오후 3시\n2순위: 10월 21일 수요일 오전 10시\n편하신 일정으로 확정해 주시면 감사하겠습니다.', sent=True),
                          message(3, 'Re: ' + self.coffee_subject, '1순위 일정으로 확정하여 캘린더 초대 드렸습니다.'))
        self.assertEqual(events[-1]['coffee_chat_stage'], 'scheduled')
        self.assertIn('10월 20일 화요일 오후 3시', events[-1]['coffee_chat_note'])
        self.assertNotIn('10월 21일', events[-1]['coffee_chat_note'])
        self.assertNotIn('scheduled_at', events[-1])

    def test_sender_display_proves_personal_name_is_not_part_of_company(self):
        events = classify(message(1, '[커피챗 제안] 안녕하세요. 가상회사 홍길동 대표 입니다.',
                                  '역할: 경영관리&회계/재무 총괄 Lead\n커피챗을 제안드립니다.',
                                  extra_headers=[{'name': 'From', 'value': '홍길동 <founder@example.test>'}]))
        self.assertEqual(events[0]['company'], '가상회사')
        self.assertEqual(events[0]['role'], '경영관리&회계/재무 총괄 Lead')

    def test_explicit_signature_proves_personal_name_without_sender_header(self):
        company, role = classifier.identity('[커피챗 제안] 안녕하세요. 가상회사 홍길동 대표 입니다.', '커피챗을 제안드립니다.\n홍길동 드림')
        self.assertEqual((company, role), ('가상회사', '커피챗'))
        other, _ = classifier.identity('[커피챗 제안] 안녕하세요. 가상회사 코리아 대표 입니다.', '커피챗을 제안드립니다.')
        self.assertEqual(other, '가상회사 코리아')  # no guessed person-name stripping

    def test_mixed_company_and_person_subject_requires_review_without_proof(self):
        events = classify(message(1, '[커피챗 제안] 안녕하세요. 가상회사 홍길동 대표 입니다.',
                                  '가상회사에서 보낸 커피챗 제안입니다. 경영관리&회계/재무 총괄 Lead 역할을 맡아주실 분을 찾고 있습니다.'),
                          message(2, 'Re: 커피챗 제안', '목요일 오후 3시 일정으로 확정하겠습니다.'))
        self.assertEqual(events[-1]['company'], '가상회사 홍길동')
        self.assertEqual(events[-1]['role'], '경영관리&회계/재무 총괄 Lead')
        self.assertEqual(events[-1]['coffee_chat_stage'], 'scheduled')
        self.assertTrue(events[-1]['needs_review'])
        self.assertIn('회사 확인 필요', events[-1]['reason'])

    def test_standalone_coffee_schedule_is_not_an_interview(self):
        events = classify(message(1, '[가상회사] 커피챗 일정 안내', '채용 관련 커피챗을 목요일 오후 4시로 확정하겠습니다.'))
        self.assertEqual(events[0]['kind'], 'coffee_chat')
        self.assertEqual(events[0]['coffee_chat_stage'], 'scheduled')

    def test_unconfirmed_coffee_time_is_only_a_proposal(self):
        events = classify(message(1, '[가상회사] 커피챗 일정 안내', '다음주 목요일 4시에 가능하실까요?'))
        self.assertEqual(events[-1]['kind'], 'proposal_unanswered')
        self.assertNotIn('coffee_chat_stage', events[-1])

    def test_coffee_without_explicit_company_stays_in_review(self):
        events = classify(message(1, '[커피챗 제안] 안녕하세요', '커피챗을 제안드립니다.'), message(2, 'Re: 커피챗 제안', '네 좋습니다.', sent=True))
        self.assertEqual(events[-1]['kind'], 'coffee_chat')
        self.assertTrue(events[-1]['needs_review'])

    def test_existing_employment_role_is_not_replaced_by_chat_label(self):
        events = classify(message(1, '[가상회사] 커피챗 제안', '회사명: 가상회사\n직무: 재무회계 팀장\n커피챗을 제안드립니다.'), message(2, 'Re: 커피챗 제안', '참석하겠습니다.', sent=True))
        self.assertEqual(events[-1]['role'], '재무회계 팀장')

    def test_application_receipt_in_generic_coffee_thread_requires_actual_role_review(self):
        events = classify(message(1, '[가상회사] 커피챗 제안', '커피챗을 제안드립니다.'),
                          message(2, 'Re: 커피챗 제안', '네 좋습니다. 참석하겠습니다.', sent=True),
                          message(3, 'Re: 커피챗 제안', '지원서 접수가 완료되었습니다. 지원해 주셔서 감사합니다.'),
                          message(4, 'Re: 커피챗 제안', '지원서가 정상적으로 접수되었습니다. 지원해 주셔서 감사합니다.'))
        self.assertEqual(events[1]['kind'], 'coffee_chat')
        self.assertFalse(events[1]['needs_review'])
        self.assertEqual(events[-1]['kind'], 'applied')
        self.assertEqual(events[-1]['role'], '커피챗')
        self.assertTrue(events[-1]['needs_review'])
        self.assertIn('지원 직무 확인 필요', events[-1]['reason'])

    def test_conversation_reply_title_is_not_an_employment_role(self):
        for title in ('가상서비스 제안 회신 드립니다', '제안 회신', '채용 문의 답변 드리겠습니다'):
            with self.subTest(title=title):
                events = classify(message(1, '[가상회사] ' + title, '지원서 검토 기간이 만료되었습니다.'))
                self.assertEqual(events[-1]['kind'], 'expired')
                self.assertTrue(events[-1]['needs_review'])
                self.assertIn('지원 직무 확인 필요', events[-1]['reason'])
                self.assertEqual(classifier.identity('[가상회사] ' + title, '')[1], '')
        event = classify(message(1, '[가상회사] 제안 회신 드립니다', '직무: 재무회계 팀장\n지원서 검토 기간이 만료되었습니다.'))[-1]
        self.assertEqual(event['role'], '재무회계 팀장')
        self.assertFalse(event['needs_review'])

    def test_sent_sender_display_name_cannot_automatically_become_company(self):
        events = classify(message(1, '[홍길동] 재무회계 포지션 제안', '채용 포지션을 제안드립니다.'),
                          message(2, 'Re: [홍길동] 재무회계 포지션 제안', '네, 검토하겠습니다.', sent=True,
                                  extra_headers=[{'name': 'From', 'value': '홍길동 <candidate@example.test>'}]),
                          message(3, 'Re: [홍길동] 재무회계 포지션 제안', '지원서 검토 기간이 만료되었습니다.'))
        self.assertEqual(events[-1]['kind'], 'expired')
        self.assertEqual(events[-1]['role'], '재무회계')
        self.assertTrue(all(event['needs_review'] for event in events))
        self.assertIn('보낸 사람 이름과 같아 회사 확인 필요', events[-1]['reason'])

    def test_conversation_role_review_survives_coffee_label_fallback(self):
        events = classify(message(1, '[홍길동] 가상서비스 제안 회신 드립니다', '커피챗은 목요일 오후 4시로 확정하겠습니다.'),
                          message(2, 'Re: [홍길동] 가상서비스 제안 회신 드립니다', '커피챗을 취소하겠습니다.', sent=True))
        self.assertEqual([event['kind'] for event in events], ['coffee_chat', 'withdrawn'])
        self.assertTrue(all(event['role'] == '커피챗' for event in events))
        self.assertTrue(all(event['needs_review'] for event in events))
        self.assertTrue(all('일반 회신 제목만 확인됨' in event['reason'] for event in events))

    def test_sent_coffee_withdrawal_does_not_leave_confirmation_current(self):
        events = classify(message(1, '[가상회사] 커피챗 일정', '목요일 4시 커피챗으로 확정하겠습니다.'), message(2, 'Re: 커피챗 일정', '커피챗을 취소하겠습니다.', sent=True))
        self.assertEqual(events[-1]['kind'], 'withdrawn')

    def test_later_acknowledgment_does_not_regress_scheduled_chat(self):
        events = classify(message(1, '[가상회사] 커피챗 일정', '목요일 4시 커피챗으로 확정하겠습니다.'), message(2, 'Re: 커피챗 일정', '네 좋습니다.', sent=True))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[-1]['coffee_chat_stage'], 'scheduled')
        self.assertTrue(events[-1]['apply'])

    def test_inherited_coffee_subject_does_not_regress_actual_interview(self):
        events = classify(message(1, '[가상회사] 커피챗 제안', '커피챗을 제안드립니다.'),
                          message(2, 'Re: 커피챗 제안', '실무 면접 일정을 안내드립니다.'),
                          message(3, 'Re: 커피챗 제안', '네 좋습니다.', sent=True))
        self.assertEqual(events[-1]['kind'], 'interview')
        self.assertTrue(events[-1]['apply'])

    def test_real_personal_rejection_survives_compensation_filter(self):
        text = '회사명: 가상회사\n직무: 재무회계\n연봉 1억 이상인 분들은 모시기 어렵습니다.\n다만 지원하신 전형 검토 결과 이번에는 함께하기 어렵습니다.'
        events = classify(message(1, '[가상회사] 전형 결과 안내', text))
        self.assertEqual(events[-1]['kind'], 'rejected')
        self.assertNotIn('1억 이상인 분들', events[-1]['evidence_text'])

    def test_explicit_bilingual_name_and_result_role_are_evidence(self):
        body = '안녕하세요. 에이씨미(ACME) 채용 담당자입니다.\n이번 시니어 재무회계담당자 (파트장) 포지션에 관심 갖고 지원해주셔서 감사합니다.\n이번에는 함께하지 못하게 되었습니다.'
        event = classify(message(1, '[ACME] 채용 결과 안내', body))[-1]
        self.assertEqual(event['role'], '시니어 재무회계담당자 (파트장)')
        self.assertEqual(set(event['company_aliases']), {'ACME', '에이씨미', '에이씨미(ACME)'})
        self.assertEqual(event['kind'], 'rejected')
        self.assertFalse(event['needs_review'])

    def test_company_alias_is_not_inferred_from_unpaired_names(self):
        self.assertEqual(classifier.explicit_company_aliases('ACME', 'ACME 채용팀. 관련 기업 에이씨미를 언급합니다.'), ['ACME'])
        self.assertEqual(classifier.explicit_company_aliases('ACME', '다른회사(OTHER)에서 보낸 정보'), ['ACME'])

    def test_known_alias_boundary_ignores_general_words_before_latin_company(self):
        aliases = classifier.explicit_company_aliases('ACME', '안녕하세요. 채용 기업 ACME(에이씨미) 담당자입니다.')
        self.assertEqual(set(aliases), {'ACME', '에이씨미', 'ACME(에이씨미)'})
        self.assertEqual(classifier.explicit_company_aliases('ACME', 'OTHERACME(다른회사)에서 보낸 정보'), ['ACME'])

    def test_coffee_invitation_extracts_structured_role_without_field_label(self):
        events = classify(message(1, self.coffee_subject, '커피챗을 제안드립니다. 저희는 경영관리&회계/재무 총괄 Lead 역할을 맡아주실 분을 찾고 있습니다.'))
        self.assertEqual(events[0]['role'], '경영관리&회계/재무 총괄 Lead')

    def test_markdown_delimiters_do_not_hide_explicit_structured_role(self):
        for marker in ('**', '`', '__'):
            with self.subTest(marker=marker):
                body = '커피챗을 제안드립니다. 현재 ' + marker + '경영관리&회계/재무 총괄 Lead' + marker + ' 포지션을 맡아주실 분을 찾고 있습니다.'
                events = classify(message(1, self.coffee_subject, body))
                self.assertEqual(events[0]['role'], '경영관리&회계/재무 총괄 Lead')
        company, role = classifier.identity(self.coffee_subject, '커피챗 제안입니다. 경영관리&회계/재무 총괄 Leadership 과정 소개입니다.')
        self.assertEqual(role, '커피챗')

    def test_multiple_submitted_roles_are_not_guessed(self):
        body = '이번 재무회계 팀장 포지션에 관심 갖고 지원해주셔서 감사합니다.\n이번 재무기획 팀장 포지션에 관심 갖고 지원해주셔서 감사합니다.\n함께하기 어렵습니다.'
        self.assertTrue(classify(message(1, '[가상회사] 전형 결과 안내', body))[-1]['needs_review'])

    def test_expiry_is_not_a_company_rejection(self):
        event = classify(message(1, '[가상회사] 지원서 검토기간 만료 안내', '회사명: 가상회사\n직무: 재무회계\n지원서 검토 기간이 만료되었습니다.'))[-1]
        self.assertEqual(event['kind'], 'expired')
        self.assertEqual(event['reason'], '검토기간 만료')

    def test_future_expiry_policy_is_not_an_expired_application(self):
        events = classify(message(1, '[가상회사] 재무회계 포지션 제안', '채용 포지션 제안입니다. 검토 기간이 만료되면 지원이 자동 종료됩니다.'))
        self.assertEqual([e['kind'] for e in events], ['proposal_unanswered'])

    def test_quoted_result_cannot_override_author_coffee_acceptance(self):
        events = classify(message(1, '[가상회사] 커피챗 제안', '커피챗을 제안드립니다.'),
                          message(2, 'Re: 커피챗 제안', '네 좋습니다. 참석하겠습니다.\n> 이전 전형 불합격 안내', sent=True))
        self.assertEqual(events[-1]['kind'], 'coffee_chat')

    def test_revision_hash_tracks_semantics_but_not_classifier_version(self):
        event = classify(message(1, '[가상회사] 지원서 검토기간 만료 안내', '직무: 재무회계\n검토 기간이 만료되었습니다.'))[-1]
        fingerprint = event['classification_fingerprint']
        self.assertEqual(event['reclassification_scope'], {'thread_id': 'synthetic-thread', 'message_id': '1'})
        same = copy.deepcopy(event)
        with mock.patch.object(classifier, 'CLASSIFIER_VERSION', 'another-version'):
            classifier.stamp_events([same])
        self.assertEqual(same['classification_fingerprint'], fingerprint)
        changed = copy.deepcopy(event)
        changed['needs_review'] = not changed['needs_review']
        classifier.stamp_events([changed])
        self.assertNotEqual(changed['classification_fingerprint'], fingerprint)


class GmailEligibilityTests(unittest.TestCase):
    def setUp(self):
        self.headers = [{'name': 'Subject', 'value': '[가상회사] 채용 결과 안내'}, {'name': 'List-Unsubscribe', 'value': '<https://example.test/unsubscribe>'}]

    def sync(self, headers=None):
        value = gmail_sync.GmailSync.__new__(gmail_sync.GmailSync)
        value.cp = {'events': [], 'changed_messages': {'1': {'thread_id': 'new-thread', 'kinds': ['added']}}, 'metadata_done_ids': [], 'history_targets': [], 'read_message_ids': [], 'known_thread_ids': [], 'history_read_ids': []}
        value.known = set()
        value.phase = mock.Mock()
        value.save = mock.Mock()
        value.metadata = mock.Mock(return_value={'id': '1', 'thread_id': 'new-thread', 'label_ids': ['INBOX'], 'payload': {'headers': headers or self.headers}})
        value.read_threads = mock.Mock()
        value.ensure_messages = mock.Mock()
        return value

    def test_incremental_ats_result_reaches_full_body_classifier(self):
        sync = self.sync()
        sync.resolve_changes()
        self.assertEqual(sync.cp['history_targets'], ['new-thread'])
        self.assertEqual(sync.cp['changed_messages']['1']['resolved_thread_id'], 'new-thread')
        sync.read_threads.assert_called_once_with(['new-thread'], 'history_read_ids')
        event = classify(message(1, '[가상회사] 채용 결과 안내', '직무: 재무회계\n지원해 주셔서 감사합니다. 이번에는 함께하기 어렵습니다.', extra_headers=self.headers[1:]))[-1]
        self.assertEqual(event['kind'], 'rejected')

    def test_bulk_newsletter_remains_excluded(self):
        headers = [{**self.headers[0], 'value': '채용 뉴스레터'}, self.headers[1]]
        sync = self.sync(headers)
        sync.resolve_changes()
        self.assertEqual(sync.cp['history_targets'], [])
        self.assertEqual(classify(message(1, '채용 뉴스레터', '채용 공고와 서류 전형 결과를 소개합니다.', extra_headers=self.headers[1:])), [])

    def test_draft_spam_and_trash_never_become_eligible(self):
        for label in ('DRAFT', 'SPAM', 'TRASH'):
            self.assertFalse(classifier.message_needs_body([label], {'subject': '채용 결과 안내', 'list-id': 'x'}))

    def test_ats_expiry_and_coffee_are_eligible_with_bulk_headers(self):
        for subject in ('지원서 검토기간 만료 안내', '커피챗 일정 안내'):
            self.assertTrue(classifier.message_needs_body([], {'subject': subject, 'list-id': 'x'}))

    def test_bulk_result_body_repair_is_not_skipped(self):
        api = gmail_api.GmailAPI.__new__(gmail_api.GmailAPI)
        api._validate = lambda fn, *args: fn(*args)
        original = {'id': '1', 'thread_id': 'new-thread', 'label_ids': ['INBOX'], 'payload': {'mime_type': 'text/plain', 'headers': self.headers, 'body': {'size': 200, 'attachment_id': 'synthetic-body'}}}
        repaired = message(1, '[가상회사] 채용 결과 안내', '합성 본문 불합격 안내')
        repaired['thread_id'] = 'new-thread'
        api.get_messages = mock.Mock(return_value=[repaired])
        api._repair_body(original)
        api.get_messages.assert_called_once_with(['1'], format='raw')
        self.assertEqual(original['payload'], repaired['payload'])

    def test_recomputed_scope_includes_thread_that_now_has_no_events(self):
        cp = {'events': [{'thread_id': 'synthetic-thread', 'event_id': 'old'}], 'read_thread_ids': [], 'read_message_ids': []}
        worker.process_threads(cp, [{'id': 'synthetic-thread', 'messages': [message(1, '일상 대화', '안녕하세요.')]}])
        self.assertEqual(cp['events'], [])
        self.assertEqual(cp['recomputed_threads'], ['synthetic-thread'])
        cp.update(version=1, run_id='test', window_start='', window_end='', complete=True, errors=[])
        self.assertEqual(worker.bundle(cp)['recomputed_threads'], ['synthetic-thread'])

    def test_gmail_classification_restamps_post_scope_review_flag(self):
        sync = gmail_sync.GmailSync.__new__(gmail_sync.GmailSync)
        sync.cp = {'events': [], 'approved_since': '2026-10-14T00:00:00Z'}
        sync.approved_old = set()
        thread = {'id': 'synthetic-thread', 'messages': [message(1, '[가상회사] 커피챗 제안', '커피챗을 제안드립니다.')]}
        original = classify(*thread['messages'])[-1]
        event = sync.classify(thread)[-1]
        self.assertTrue(event['needs_review'])
        self.assertNotEqual(event['classification_fingerprint'], original['classification_fingerprint'])
        self.assertEqual(sync.cp['recomputed_threads'], ['synthetic-thread'])

    def test_bootstrap_search_includes_coffee_and_expiry_terms(self):
        query = worker.query_for({'start': '2026-10-01T00:00:00+00:00', 'end': '2026-10-14T00:00:00+00:00'})
        self.assertIn('커피챗', query)
        self.assertIn('"coffee chat"', query)
        self.assertIn('"검토기간"', query)


if __name__ == '__main__':
    unittest.main()
