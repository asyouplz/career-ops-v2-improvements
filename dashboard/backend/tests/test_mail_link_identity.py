"""Gmail identity regressions use only synthetic threads and isolated stores."""
import unittest

import server
import test_server as fixtures


THREAD_A = 'aa11111111111111'
THREAD_B = 'bb22222222222222'
MAIL_A = 'https://mail.google.com/mail/#all/' + THREAD_A
MAIL_B = 'https://mail.google.com/mail/#all/' + THREAD_B
GENERIC_MAIL_ALIASES = [
    'https://mail.google.com/mail',
    'https://mail.google.com/mail/',
    'https://mail.google.com/mail/u/0/',
    'https://mail.google.com/mail/#inbox',
]


class MailLinkIdentityTests(unittest.TestCase):
    def setUp(self):
        fixtures.StoreTests.setUp(self)
        self.export([])

    export = fixtures.StoreTests.export

    @staticmethod
    def job(number, mail_url):
        return {
            'id': f'tracker_{number}',
            'tracker_id': number,
            'company': f'합성회사{number}',
            'title': '재무회계 총괄',
            'url': mail_url,
            # Older ledgers retained the fragment-free Gmail URL as an alias.
            'aliases': [mail_url, *GENERIC_MAIL_ALIASES],
        }

    def test_different_gmail_threads_never_share_a_canonical_url(self):
        first = server.canonical_url(MAIL_A)
        second = server.canonical_url(MAIL_B)
        self.assertTrue(first)
        self.assertTrue(second)
        self.assertNotEqual(first, second)
        self.assertIn(THREAD_A, first)
        self.assertIn(THREAD_B, second)

    def test_account_and_folder_routes_normalize_to_the_same_thread(self):
        canonical = server.canonical_url(MAIL_A)
        for url in (
            f'https://mail.google.com/mail/u/0/#inbox/{THREAD_A}',
            f'https://mail.google.com/mail/u/1/#all/{THREAD_A}',
            f'https://mail.google.com/mail/#inbox/{THREAD_A}',
        ):
            with self.subTest(url=url):
                self.assertEqual(server.canonical_url(url), canonical)

    def test_generic_gmail_urls_are_not_identity_aliases(self):
        for url in GENERIC_MAIL_ALIASES:
            with self.subTest(url=url):
                self.assertEqual(server.aliases({'url': url, 'aliases': [url]}), set())
        first = server.aliases(self.job(1, MAIL_A))
        second = server.aliases(self.job(2, MAIL_B))
        self.assertFalse(first & second)
        self.assertIn('tracker_1', first)
        self.assertIn(server.canonical_url(MAIL_A), first)

    def test_legacy_generic_aliases_cannot_match_an_unrelated_decision(self):
        unrelated = self.job(2, MAIL_B)
        decisions = {
            'tracker_2': {
                'id': 'tracker_2',
                'aliases': GENERIC_MAIL_ALIASES,
                'job': unrelated,
                'status': 'applied',
                'updated_at': '2026-09-03T00:00:00Z',
            },
        }
        self.assertEqual(self.store.matching_decision(self.job(1, MAIL_A), decisions), (None, None))

    def test_unrelated_tracker_rows_do_not_match_through_gmail_home(self):
        unrelated = fixtures.row(2, 'Rejected')
        unrelated.update(company='합성회사2', notes='메일 근거: ' + MAIL_B)
        self.assertIsNone(self.store.matched_row(self.job(1, MAIL_A), [unrelated]))

    def test_related_mail_normalizes_the_same_thread_folder_variant(self):
        item = self.job(1, MAIL_A)
        item.pop('tracker_id')
        ledger = {
            'version': 1,
            'events': {
                'same-thread': {
                    'event_id': 'same-thread',
                    'event_at': '2026-09-01T00:00:00Z',
                    'job_id': 'legacy-mail-id',
                    'job_aliases': [f'https://mail.google.com/mail/u/0/#inbox/{THREAD_A}'],
                },
            },
        }
        self.assertEqual([event['event_id'] for event in self.store.related_mail(item, ledger)], ['same-thread'])

    def test_unrelated_later_rejection_does_not_hide_coffee_chat_label(self):
        first, second = fixtures.row(1, 'Responded'), fixtures.row(2, 'Rejected')
        first.update(company='합성커피챗회사', notes='메일 근거: ' + MAIL_A)
        second.update(company='합성불합격회사', notes='메일 근거: ' + MAIL_B)
        self.store.rows = [first, second]
        job = self.store.tracker_job(first)
        job['aliases'] = [*job['aliases'], *GENERIC_MAIL_ALIASES]
        coffee = {
            'event_id': 'gmail:coffee:coffee_chat',
            'thread_id': THREAD_A,
            'event_at': '2026-09-01T00:00:00Z',
            'job_id': 'tracker_1',
            'tracker_id': 1,
            'job_aliases': [MAIL_A, *GENERIC_MAIL_ALIASES],
            'kind': 'coffee_chat',
            'coffee_chat_stage': 'scheduled',
            'evidence_text': '커피챗 일정이 확정되었습니다.',
            'mail_url': MAIL_A,
            'source_name': 'company_mail',
            'applied': True,
            'needs_review': False,
            'outcome': 'applied',
        }
        rejection = {
            **coffee,
            'event_id': 'gmail:other:rejected',
            'thread_id': THREAD_B,
            'event_at': '2026-09-03T00:00:00Z',
            'job_id': 'tracker_2',
            'tracker_id': 2,
            'job_aliases': [MAIL_B, *GENERIC_MAIL_ALIASES],
            'kind': 'rejected',
            'evidence_text': '별도 회사의 서류전형 결과입니다.',
            'mail_url': MAIL_B,
        }
        ledger = {'version': 1, 'events': {coffee['event_id']: coffee, rejection['event_id']: rejection}}
        related = self.store.related_mail(job, ledger)
        self.assertEqual([event['event_id'] for event in related], [coffee['event_id']])
        decorated = self.store.decorate_job(job, 'applied', {}, self.store.rows, ledger, [])
        self.assertEqual(decorated['canonical_status'], 'Responded')
        self.assertEqual(decorated['canonical_status_label'], '커피챗 예정')
        self.assertEqual(decorated['coffee_chat_stage'], 'scheduled')
        self.assertEqual(decorated['mail_count'], 1)
        self.assertEqual(decorated['mail_url'], MAIL_A)
        self.assertEqual(decorated['mail_evidence'], coffee['evidence_text'])


if __name__ == '__main__':
    unittest.main()
