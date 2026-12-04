"""Role-less employer result notices: classification and unique open-application linking.

Synthetic regressions for result mails that omit the applied role and were
previously left in review while the application stayed "지원중".
"""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mail-sync'))
import classifier
import mail_store
from test_mail_classifier_reconciliation import classify, message
from test_mail_moves import MailFakeStore, bundle, event
from test_server import StoreTests, row


def sender(name):
    return [{'name': 'From', 'value': f'{name} <noreply@ats.example.test>'}]


class ResultClassificationTests(unittest.TestCase):
    def test_good_news_not_delivered_is_a_rejection_not_a_receipt(self):
        events = classify(message(1, '[가상리테일] 서류전형 결과 안내 드립니다.',
                                  '귀한 시간을 내어 결제 PM 포지션에 지원해주셔서 감사합니다.\n'
                                  '제출해주신 서류는 내부적으로 면밀히 검토하였으나 아쉽게도 이번에는 좋은 소식을 드리지 못하게 되었습니다.'))
        self.assertEqual([e['kind'] for e in events], ['rejected'])
        self.assertEqual(events[0]['company'], '가상리테일')

    def test_bare_result_subject_after_a_proposal_is_a_rejection(self):
        events = classify(message(1, '[주식회사 가상에이아이] 결과 안내의 건',
                                  '먼저 저희의 포지션 제안을 긍정적으로 검토해 주시고, 소중한 서류를 전달해 주셔서 감사드립니다.\n'
                                  '보내주신 서류를 바탕으로 신중하게 검토하였으나, 아쉽게도 이번 채용에서는 다음 전형으로 함께하지 못하게 되었다는 소식을 전해드립니다.'))
        self.assertEqual([e['kind'] for e in events], ['rejected'])
        self.assertEqual(events[0]['company'], '가상에이아이')

    def test_sender_display_name_selects_company_among_brackets(self):
        events = classify(message(1, '[가상소프트] [재무본부] 재무기획팀 팀장 (Business Controller) 서류 전형 결과 안내',
                                  '가상소프트 [재무본부] 재무기획팀 팀장 (Business Controller)에 지원해 주시어 감사드립니다.\n'
                                  '금번 서류 전형은 아쉽게도 불합격 결과를 안내해 드리게 되었습니다.',
                                  extra_headers=sender('가상소프트')))
        self.assertEqual((events[0]['kind'], events[0]['company'], events[0]['role']),
                         ('rejected', '가상소프트', '[재무본부] 재무기획팀 팀장 (Business Controller)'))
        self.assertFalse(events[0]['needs_review'])

    def test_team_brackets_without_matching_sender_stay_unidentified(self):
        events = classify(message(1, '[가상소프트] [재무본부] 재무기획팀 팀장 서류 전형 결과 안내',
                                  '금번 서류 전형은 아쉽게도 불합격 결과를 안내해 드리게 되었습니다.',
                                  extra_headers=sender('채용 알림')))
        self.assertEqual(events[0]['company'], '회사 확인 필요')
        self.assertTrue(events[0]['needs_review'])
        self.assertNotIn('role_unspecified', events[0])

    def test_recruiter_sender_bracket_does_not_become_the_employer(self):
        events = classify(message(1, '[가상서치] [가상고객사] Finance Lead 포지션 서류전형 결과 안내드립니다',
                                  '아쉽게도 이번에는 함께하기 어렵게 되었습니다.',
                                  extra_headers=sender('가상서치')))
        self.assertEqual(events[0]['company'], '회사 확인 필요')
        self.assertTrue(events[0]['needs_review'])

    def test_job_board_feedback_delay_closure_is_expired(self):
        events = classify(message(1, '[잡보드] 피드백 지연에 따른 지원서 마감 안내',
                                  '접수 후 30일이 지난 시점까지 피드백이 없어 아래 지원서는 마감처리되었습니다. '
                                  '기업명: 가상컴퍼니 / 포지션명: [가상카드] 재무팀 팀장급(10년이상) |\n'
                                  '간단 프로필만 등록하시면 기업 채용 담당자가 직접 면접을 요청합니다.'))
        self.assertEqual((events[0]['kind'], events[0]['company'], events[0]['role']),
                         ('expired', '가상컴퍼니', '[가상카드] 재무팀 팀장급(10년이상)'))

    def test_roleless_result_is_flagged_only_when_role_is_the_sole_gap(self):
        events = classify(message(1, '[가상테크] 서류전형 결과안내',
                                  '종합적으로 고려한 결과 합격 소식을 전해드리지 못하게 되어 죄송합니다.'))
        self.assertEqual(events[0]['kind'], 'rejected')
        self.assertTrue(events[0]['needs_review'])
        self.assertIs(events[0]['role_unspecified'], True)


class UniqueOpenApplicationLinkTests(unittest.TestCase):
    def setUp(self):
        StoreTests.setUp(self)
        self.store = MailFakeStore(self.c)
        self.export([])

    export = StoreTests.export

    def roleless(self, **extra):
        values = dict(kind='rejected', company='가상테크', role='[가상테크] 서류전형 결과안내', needs_review=True,
                      role_unspecified=True, source_name='company_mail', event_at='2026-09-10T01:00:00Z')
        values.update(extra)
        return event(**values)

    def application(self, n, status='Applied', company='가상테크', role='[Operation] 재무 (Lead)', date='2026-09-01'):
        value = row(n, status)
        value.update(company=company, role=role, date=date)
        return value

    def test_single_open_application_receives_the_result(self):
        self.store.rows = [self.application(10), self.application(9, 'Rejected', role='이전 재무 공고', date='2026-05-01')]
        result = mail_store.ingest(self.store, bundle(self.roleless()), True)
        self.assertEqual(result['applied_count'], 1)
        self.assertEqual(len(self.store.rows), 2)
        self.assertEqual(self.store.rows[0]['status'], 'Rejected')
        saved = next(iter(self.store.mail_ledger()['events'].values()))
        self.assertEqual(saved['identity_source'], 'unique_open_application')
        self.assertFalse(saved['needs_review'])
        self.assertEqual(str(saved['tracker_id']), '10')
        self.assertEqual(self.store.mail_review()['count'], 0)

    def test_interview_invitation_advances_the_single_open_application(self):
        self.store.rows = [self.application(10)]
        mail_store.ingest(self.store, bundle(self.roleless(kind='interview')), True)
        self.assertEqual(self.store.rows[0]['status'], 'Interview')

    def test_two_open_applications_stay_in_review(self):
        self.store.rows = [self.application(10), self.application(11, role='회계 팀장')]
        mail_store.ingest(self.store, bundle(self.roleless()), True)
        self.assertEqual([r['status'] for r in self.store.rows], ['Applied', 'Applied'])
        self.assertEqual(self.store.mail_review()['count'], 1)

    def test_headhunter_result_stays_in_review(self):
        self.store.rows = [self.application(10)]
        mail_store.ingest(self.store, bundle(self.roleless(source_name='headhunter_mail')), True)
        self.assertEqual(self.store.rows[0]['status'], 'Applied')
        self.assertEqual(self.store.mail_review()['count'], 1)

    def test_application_dated_after_the_mail_is_not_linked(self):
        self.store.rows = [self.application(10, date='2026-09-20')]
        mail_store.ingest(self.store, bundle(self.roleless()), True)
        self.assertEqual(self.store.rows[0]['status'], 'Applied')
        self.assertEqual(self.store.mail_review()['count'], 1)

    def test_other_identity_doubt_is_not_cleared(self):
        self.store.rows = [self.application(10)]
        mail_store.ingest(self.store, bundle(self.roleless(role_unspecified=False)), True)
        self.assertEqual(self.store.rows[0]['status'], 'Applied')
        self.assertEqual(self.store.mail_review()['count'], 1)

    def test_proposal_without_result_never_links_by_company(self):
        self.store.rows = [self.application(10)]
        mail_store.ingest(self.store, bundle(self.roleless(kind='responded')), True)
        self.assertEqual(self.store.rows[0]['status'], 'Applied')


if __name__ == '__main__':
    unittest.main()
