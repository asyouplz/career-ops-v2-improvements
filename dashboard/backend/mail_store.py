#!/usr/bin/env python3
"""Private, idempotent mail evidence ingestion. No Gmail or outbound messaging access."""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
from urllib.parse import urlsplit

from server import APIError, APPLICATION, Config, SITES, Store, aliases, atomic_json, canonical_url, clean, conflicting_posting, is_application, normalize, now, public_job, read_json, safe_url

KINDS = {'proposal_unanswered', 'pending', 'declined', 'withdrawn', 'applied', 'responded', 'coffee_chat', 'interview', 'offer', 'rejected', 'expired', 'hired'}
CANONICAL = {'declined': 'SKIP', 'withdrawn': 'Discarded', 'expired': 'Discarded', 'applied': 'Applied', 'responded': 'Responded', 'coffee_chat': 'Responded', 'interview': 'Interview', 'offer': 'Offer', 'rejected': 'Rejected', 'hired': 'Hired'}
REASONS = {'proposal_unanswered': '제안 메일 미회신', 'pending': '지원보류', 'declined': '지원하지 않기로 결정', 'withdrawn': '지원철회', 'expired': '검토기간 만료', 'coffee_chat': '커피챗 진행'}
LIFECYCLE_KINDS = {'applied', 'responded', 'coffee_chat', 'interview', 'offer', 'rejected', 'expired', 'hired', 'withdrawn'}
PHASE = {'Evaluated': 0, 'Applied': 1, 'Responded': 2, 'Interview': 3, 'Offer': 4, 'Rejected': 5, 'Hired': 5, 'Discarded': 5, 'SKIP': 0}
INACTIVE_OUTCOMES = {'superseded', 'classification_retracted'}
OPEN_APPLICATION_STATUSES = {'Applied', 'Responded', 'Interview'}
ROLELESS_RESULT_KINDS = {'rejected', 'interview', 'offer', 'expired'}


def timestamp(value):
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            raise ValueError()
        if parsed > dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=5):
            raise ValueError()
        return parsed.astimezone(dt.timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')
    except (TypeError, ValueError):
        raise APIError(400, 'invalid_mail_date', '메일의 실제 발송 날짜를 확인해야 합니다.')


def validate_bundle(bundle):
    if not isinstance(bundle, dict) or bundle.get('version') != 1 or not isinstance(bundle.get('events'), list) or len(bundle['events']) > 20000 or not isinstance(bundle.get('run_id'), str):
        raise APIError(400, 'invalid_mail_bundle', '메일 동기화 결과의 형식을 확인해야 합니다.')
    events = []
    ids = set()
    for raw in bundle['events']:
        if not isinstance(raw, dict) or raw.get('kind') not in KINDS:
            raise APIError(400, 'invalid_mail_event', '지원 관련 메일 분류를 확인해야 합니다.')
        if any(not isinstance(raw.get(key), str) or not raw[key].strip() for key in ('event_id', 'message_id', 'thread_id', 'company', 'role', 'evidence_text')):
            raise APIError(400, 'mail_evidence_missing', '메일의 회사, 직무, 원문 근거가 필요합니다.')
        if len(raw['event_id']) > 500 or len(raw['message_id']) > 256 or len(raw['thread_id']) > 256:
            raise APIError(400, 'invalid_mail_identity', '메일 식별자를 확인해야 합니다.')
        if raw['event_id'] in ids:
            continue
        ids.add(raw['event_id'])
        mail_url = safe_url(raw.get('mail_url'))
        if not mail_url or urlsplit(mail_url).hostname != 'mail.google.com':
            raise APIError(400, 'invalid_mail_link', '원본 Gmail 대화 링크가 필요합니다.')
        event = {key: clean(raw.get(key), limit) for key, limit in {'event_id': 500, 'thread_id': 256, 'message_id': 256, 'company': 200, 'role': 400, 'kind': 80, 'evidence_text': 2000, 'reason': 1000, 'source_name': 80}.items()}
        event.update(event_at=timestamp(raw.get('event_at')), mail_url=mail_url, job_url=safe_url(raw.get('job_url')), source_name=raw.get('source_name') if raw.get('source_name') in {'headhunter_mail', 'company_mail'} else 'headhunter_mail', needs_review=bool(raw.get('needs_review')), apply=raw.get('apply') is not False)
        if raw.get('tracker_id') is not None:
            event['tracker_id'] = clean(raw['tracker_id'], 40)
        if raw.get('subject'):
            event['subject'] = clean(raw['subject'], 500)
        if raw.get('coffee_chat_stage') in {'accepted', 'scheduled'}:
            event['coffee_chat_stage'] = raw['coffee_chat_stage']
        if raw.get('coffee_chat_note'):
            event['coffee_chat_note'] = clean(raw['coffee_chat_note'], 300)
        if raw.get('role_unspecified') is True:
            event['role_unspecified'] = True
        if isinstance(raw.get('company_aliases'), list):
            event['company_aliases'] = sorted({clean(value, 200) for value in raw['company_aliases'] if isinstance(value, str) and value.strip()})[:10]
        for field in ('classification_fingerprint', 'classifier_version'):
            if isinstance(raw.get(field), str) and re.fullmatch('[a-f0-9]{64}', raw[field]):
                event[field] = raw[field]
        scope = raw.get('reclassification_scope')
        if scope is not None:
            if not isinstance(scope, dict) or any(scope.get(key) != event[key] for key in ('thread_id', 'message_id')):
                raise APIError(400, 'invalid_reclassification_scope', '다시 분류할 메일의 대화와 메시지 범위를 확인해 주세요.')
            event['reclassification_scope'] = {key: event[key] for key in ('thread_id', 'message_id')}
        if raw.get('identity_source') == 'operator_reviewed':
            if not isinstance(raw.get('identity_evidence'), str) or not raw['identity_evidence'].strip():
                raise APIError(400, 'reviewed_identity_evidence_missing', '검토한 지원 기록 연결에는 별도 대조 근거가 필요합니다.')
            if event.get('tracker_id') is not None and (not event['tracker_id'].isdigit() or int(event['tracker_id']) < 1):
                raise APIError(400, 'reviewed_tracker_invalid', '검토한 지원 기록의 번호를 확인해 주세요.')
            event['identity_source'] = 'operator_reviewed'
            event['identity_evidence'] = clean(raw['identity_evidence'], 2000)
        if raw.get('review_resolution') is not None:
            resolution = raw['review_resolution']
            if event.get('identity_source') != 'operator_reviewed' or not isinstance(resolution, dict) or resolution.get('action') != 'confirm':
                raise APIError(400, 'invalid_review_resolution', '검토 완료의 연결 근거와 처리 종류를 확인해 주세요.')
            event['review_resolution'] = {'action': 'confirm', 'at': timestamp(resolution.get('at'))}
        event['ingestion_fingerprint'] = classification_fingerprint(event)
        events.append(event)
    return sorted(events, key=lambda event: (event['event_at'], event['event_id']))


def classification_fingerprint(event):
    """Hash input meaning, excluding derived links, run IDs, and classifier version."""
    keys = ('event_id', 'thread_id', 'message_id', 'event_at', 'company', 'role', 'kind', 'evidence_text', 'reason', 'source_name', 'mail_url', 'job_url', 'subject', 'needs_review', 'apply', 'coffee_chat_stage', 'coffee_chat_note', 'company_aliases', 'review_resolution')
    value = {key: event.get(key) for key in keys}
    if event.get('role_unspecified'):
        # Only present when set, so earlier ledger fingerprints stay unchanged.
        value['role_unspecified'] = True
    if event.get('identity_source') == 'operator_reviewed':
        value.update({key: event.get(key) for key in ('identity_source', 'identity_evidence', 'tracker_id')})
        if value.get('tracker_id') is not None:
            value['tracker_id'] = str(value['tracker_id'])
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def save_event_revision(event, prior, reason):
    revisions = copy.deepcopy(prior.get('revisions', []))
    revisions.append({'at': now(), 'reason': reason, 'event': {key: copy.deepcopy(value) for key, value in prior.items() if key != 'revisions'}})
    event['revisions'] = revisions


def manual_protections(store):
    value = read_json(store.c.data / 'dashboard-manual-protection.json', {'version': 1, 'rows': {}, 'decisions': {}})
    if not isinstance(value, dict) or value.get('version') != 1 or any(not isinstance(value.get(key), dict) for key in ('rows', 'decisions')):
        raise APIError(503, 'manual_protection_invalid', '수동 처리 보호 기록을 확인하지 못해 자동 반영을 중단했습니다.')
    for records in (value['rows'], value['decisions']):
        for record in records.values():
            if not isinstance(record, dict) or not isinstance(record.get('status'), str) or not record.get('at'):
                raise APIError(503, 'manual_protection_invalid', '수동 처리 보호 기록의 상태와 시각을 확인해 주세요.')
            record['at'] = timestamp(record['at'])
    return value


def protected_outcome(event, row, key, previous, existing, protections, replaced_events=()):
    records = []
    prior_events = list(replaced_events) + ([existing] if existing else [])
    row_ids = {str(item) for item in [(row or {}).get('num')] + [old.get('tracker_id') for old in prior_events] if item is not None}
    records.extend(protections['rows'][ident] for ident in row_ids if ident in protections['rows'])
    decision_ids = {key} | {old.get('job_id') for old in prior_events}
    records.extend(protections['decisions'][ident] for ident in decision_ids if ident in protections['decisions'])
    if (previous or {}).get('origin') == 'manual':
        at = previous.get('effective_at') or previous.get('updated_at')
        if not at:
            return 'manual_state_timestamp_missing'
        records.append({'status': previous.get('status'), 'at': timestamp(at), 'withdrawn': previous.get('withdrawn')})
    effective = (event.get('review_resolution') or {}).get('at') or event['event_at']
    for record in records:
        if effective <= record['at']:
            return 'manual_state_preserved'
        if record.get('status') in {'excluded', 'SKIP', 'Discarded', 'withdrawn'} or record.get('withdrawn'):
            return 'manual_exclusion_preserved'
    return None


def event_job(event):
    identity = event['thread_id'] + '\0' + normalize(event['company']) + '\0' + normalize(event['role'])
    if event.get('job_url'):
        identity += '\0' + canonical_url(event['job_url'])
    ident = 'mail_' + hashlib.sha256(identity.encode()).hexdigest()[:24]
    raw = {'id': ident, 'company': event['company'], 'title': event['role'], 'url': event['job_url'], 'site': event['source_name'] if not event['job_url'] else None, 'date': event['event_at'][:10], 'reason': event['reason'] or REASONS.get(event['kind'], ''), 'first_seen': event['event_at']}
    return public_job(raw)


def exact_identity(left, right):
    return normalized_company_name(left.get('company')) == normalized_company_name(right.get('company')) and normalize(left.get('title') or left.get('role')) == normalize(right.get('title') or right.get('role')) and not conflicting_posting(left, right)


def normalized_company_name(value):
    """Remove legal corporation markers only at a company name's boundaries."""
    value = re.sub(r'\s*([()])\s*', r'\1', normalize(value))
    previous = None
    while value != previous:
        previous = value
        value = re.sub(r'^(?:\(주\)|주식회사)\s*|\s*(?:\(주\)|주식회사)$', '', value).strip()
    return value


def explicit_company_aliases(value):
    """Only explicit Hangul/Latin parenthetical names prove bilingual company aliases."""
    value = normalized_company_name(value)
    match = re.fullmatch(r'([^()]+?)\s*\(([^()]+)\)', value)
    if not match:
        return {value}
    left, right = (part.strip() for part in match.groups())
    bilingual = (re.search(r'[가-힣]', left) and re.search(r'[a-z]', right)) or (re.search(r'[a-z]', left) and re.search(r'[가-힣]', right))
    latin_alias = right if re.search(r'[가-힣]', left) else left
    if not bilingual or min(len(left), len(right)) < 2 or len(re.sub('[^a-z]', '', latin_alias)) < 3 or right in {'inc', 'ltd', 'korea', '한국', '주식회사'}:
        return {value}
    return {value, left, right}


def event_company_aliases(event):
    names = explicit_company_aliases(event.get('company'))
    # These aliases are carried from literal pairs in the original mail by the
    # classifier. No transliteration, abbreviation, or company-only inference.
    for value in event.get('company_aliases') or []:
        if isinstance(value, str):
            names.update(explicit_company_aliases(value))
    return names - {''}


def company_review_names(value):
    """Canonical written brand/base names can trigger review, never auto-link."""
    value = normalized_company_name(value)
    names = {value}
    for part in re.split(r'\s+/\s+', value):
        part = normalized_company_name(part)
        names.add(part)
        # Parenthetical text can be a location or qualifier. Only the written
        # company before it is a near-company signal; do not infer its meaning.
        names.add(part.split('(', 1)[0].strip())
    return {name for name in names if len(name) >= 2}


def paired_receipt_alias(event, candidate, peers):
    """A second near-simultaneous receipt can link an explicit alias to that day's row."""
    if event.get('kind') != 'applied' or event.get('needs_review') or '접수' not in event.get('reason', '') or candidate.get('tracker_id') is None or candidate.get('date') != event['event_at'][:10]:
        return False
    if normalize(event['role']) != normalize(candidate.get('title') or candidate.get('role')) or conflicting_posting(event_job(event), candidate):
        return False
    if not event_company_aliases(event).intersection(explicit_company_aliases(candidate['company'])):
        return False
    for peer in peers:
        if peer.get('event_id') == event['event_id'] or peer.get('kind') != 'applied' or peer.get('needs_review') or '접수' not in peer.get('reason', ''):
            continue
        if not exact_identity({'company': peer.get('company'), 'role': peer.get('role')}, candidate):
            continue
        if not event_company_aliases(event).intersection(event_company_aliases(peer)):
            continue
        try:
            elapsed = abs((dt.datetime.fromisoformat(event['event_at'].replace('Z', '+00:00')) - dt.datetime.fromisoformat(peer['event_at'].replace('Z', '+00:00'))).total_seconds())
        except (ValueError, TypeError):
            continue
        if elapsed <= 300:
            return True
    return False


def explicit_result_alias(event, candidate):
    """A uniquely matching full role plus an explicitly written alias is evidence."""
    if event.get('kind') not in {'responded', 'coffee_chat', 'interview', 'offer', 'rejected', 'expired', 'hired'} or candidate.get('tracker_id') is None:
        return False
    if normalized_company_name(event['company']) == normalized_company_name(candidate['company']):
        return False
    role = normalize(event.get('role'))
    if not role or role in {'커피챗', '채용', '지원', '직무 확인 필요', '채용 관련 메일'} or role != normalize(candidate.get('title') or candidate.get('role')):
        return False
    return bool(event_company_aliases(event).intersection(explicit_company_aliases(candidate['company']))) and not conflicting_posting(event_job(event), candidate)


def unique_open_application(event, company_matches, rows):
    """A role-less employer result notice links only to that company's single open application.

    Result mails ("서류전형 결과 안내") usually omit the role. When the company's
    tracker history holds exactly one application still in progress, dated on
    or before the mail, that application is the only one the notice can close.
    Headhunter mail, mail with any other identity doubt, and companies with
    several open applications stay in review.
    """
    if not event.get('role_unspecified') or event.get('kind') not in ROLELESS_RESULT_KINDS or event.get('source_name') != 'company_mail':
        return None
    by_id = {str(row['num']): row for row in rows}
    open_ids = {str(c['tracker_id']) for c in company_matches
                if str(c['tracker_id']) in by_id and by_id[str(c['tracker_id'])]['status'] in OPEN_APPLICATION_STATUSES
                and (by_id[str(c['tracker_id'])].get('date') or '') <= event['event_at'][:10]}
    if len(open_ids) != 1:
        return None
    return by_id[open_ids.pop()]


def resolve_job(store, event, ledger, decisions, rows, exported, peer_events=None):
    job = event_job(event)
    if event.get('identity_source') == 'operator_reviewed' and event.get('identity_evidence') and event.get('tracker_id') is not None:
        reviewed_rows = [row for row in rows if str(row['num']) == str(event['tracker_id'])]
        if len(reviewed_rows) != 1:
            raise APIError(409, 'reviewed_tracker_missing', '대조한 기존 지원 기록을 찾을 수 없어 메일 연결을 중단했습니다.')
        reviewed_row = reviewed_rows[0]
        linked = store.tracker_job(reviewed_row)
        if conflicting_posting(job, linked):
            raise APIError(409, 'reviewed_identity_conflict', '메일과 기존 기록의 구체 공고 번호가 달라 연결하지 않았습니다.')
        linked['aliases'] = sorted(aliases(linked) | aliases(job))
        # Keep incoming and canonical identities separately in the ledger. The
        # explicit reviewed row controls state; it does not rewrite mail text.
        key, previous = store.matching_decision(linked, decisions['decisions'])
        return linked, key or linked['id'], previous, reviewed_row
    prior = [e for e in ledger['events'].values() if e.get('outcome') not in INACTIVE_OUTCOMES and e.get('thread_id') == event['thread_id'] and normalize(e.get('company')) == normalize(event['company']) and normalize(e.get('role')) == normalize(event['role']) and e.get('job_id')]
    if prior:
        # Reuse a proven thread-position link across subsequent replies.
        latest = max(prior, key=lambda e: e['event_at'])
        key = latest['job_id']
        saved = decisions['decisions'].get(key, {}).get('job')
        current = next((j for j in exported if key in aliases(j) or aliases(j).intersection(latest.get('job_aliases', []))), None)
        prior_row = next((row for row in rows if latest.get('tracker_id') is not None and str(row['num']) == str(latest['tracker_id'])), None)
        prior_job = public_job(current or saved) if current or saved else store.tracker_job(prior_row) if prior_row else None
        # A repeated conversation can contain a different concrete requisition.
        # Never overwrite the incoming URL before checking that distinction.
        if prior_job is not None and not conflicting_posting(job, prior_job):
            job = prior_job
            job['id'] = key
            if latest.get('tracker_id') is not None:
                job['tracker_id'] = latest['tracker_id']
    candidates = [public_job(j) for j in exported]
    candidates += [public_job(d.get('job') or {'id': key}) for key, d in decisions['decisions'].items()]
    candidates += [store.tracker_job(r) for r in rows]
    # Merge duplicate representations, but never merge two concrete requisitions.
    matched = [j for j in candidates if aliases(job) & aliases(j) and not conflicting_posting(job, j)]
    if not matched:
        matched = [j for j in candidates if exact_identity(job, j)]
    elif not any(candidate.get('tracker_id') is not None for candidate in matched):
        # A persisted mail card may match by its own ID before a canonical row
        # gets considered. Legal-name normalization must still reach that row.
        matched.extend(j for j in candidates if j.get('tracker_id') is not None and exact_identity(job, j))
    alias_matched = False
    if not matched:
        peers = list(ledger['events'].values()) + list(peer_events or [])
        matched = [j for j in candidates if paired_receipt_alias(event, j, peers) or explicit_result_alias(event, j)]
        alias_matched = bool(matched)
    else:
        # An old mail-only card with the bare Latin name must not hide its
        # canonical bilingual row during a corrected result replay.
        result_aliases = [j for j in candidates if explicit_result_alias(event, j)]
        matched.extend(result_aliases)
        alias_matched = bool(result_aliases)
    unique = []
    for candidate in matched:
        if not any(aliases(candidate) & aliases(old) or (candidate.get('tracker_id') is not None and str(candidate['tracker_id']) == str(old.get('tracker_id'))) for old in unique):
            unique.append(candidate)
    # A single canonical row and a single exact posting may represent one application.
    if len(unique) == 2 and sum(j.get('tracker_id') is not None for j in unique) == 1 and not conflicting_posting(*unique):
        posting = next(j for j in unique if j.get('tracker_id') is None)
        tracked = next(j for j in unique if j.get('tracker_id') is not None)
        if exact_identity(posting, tracked) or (explicit_result_alias(event, tracked) and exact_identity(event_job(event), posting)):
            posting = copy.deepcopy(posting)
            posting['tracker_id'] = tracked['tracker_id']
            posting['aliases'] = sorted(aliases(posting) | aliases(tracked))
            unique = [posting]
    if len(unique) == 1:
        job = copy.deepcopy(unique[0])
        if alias_matched:
            event['identity_source'] = 'explicit_bilingual_alias'
            detail = '동일한 전체 직무명과 지원일, 5분 이내 별도 접수 확인 메일' if event['kind'] == 'applied' else '동일한 전체 직무명과 유일한 기존 지원 기록'
            event['identity_evidence'] = f'원문에 병기된 회사명 별칭을 대조: {event["company"]} / {job["company"]}. {detail}을 함께 확인해 기존 지원 기록에 연결했습니다.'
    elif len(unique) > 1:
        event['needs_review'] = True
        event['identity_note'] = '같은 회사와 직무의 공고가 여러 개여서 연결 확인 필요'
        job = event_job(event)
    row = store.matched_row(job, rows) if len(unique) <= 1 else None
    if row and event.get('tracker_id') is not None and str(event['tracker_id']) != str(row['num']):
        event['needs_review'] = True
        row = None
    if row is None and event['kind'] in CANONICAL:
        # Similar role labels are not proof of the same position. Equally, an
        # unresolved same-company result must not silently create a second row.
        review_names = set().union(*(company_review_names(value) for value in event_company_aliases(event)))
        company_matches = [candidate for candidate in candidates if candidate.get('tracker_id') is not None and review_names.intersection(company_review_names(candidate.get('company')) | explicit_company_aliases(candidate.get('company'))) and not conflicting_posting(event_job(event), candidate)]
        # Never resolve a multi-posting ambiguity found above by company alone.
        open_row = unique_open_application(event, company_matches, rows) if len(unique) <= 1 else None
        if open_row is not None:
            linked = store.tracker_job(open_row)
            linked['aliases'] = sorted(aliases(linked) | aliases(job))
            event['needs_review'] = False
            event['identity_source'] = 'unique_open_application'
            event['identity_evidence'] = f'메일에 직무명이 없지만 같은 회사의 진행 중 지원이 #{open_row["num"]} 하나뿐이라 그 기록에 연결했습니다.'
            key, decision = store.matching_decision(linked, decisions['decisions'])
            return linked, key or linked['id'], decision, open_row
        if company_matches:
            event['needs_review'] = True
            event['identity_note'] = '같은 회사의 기존 지원 이력이 있지만 전체 직무명 또는 공고 연결을 확정할 수 없어 새 지원 기록을 만들지 않았습니다.'
        linked_row_ids = {str(old['tracker_id']) for old in ledger['events'].values() if old.get('thread_id') == event['thread_id'] and old.get('tracker_id') is not None and old.get('outcome') not in INACTIVE_OUTCOMES | {'prepared', 'error', 'ambiguous_identity'} and not old.get('needs_review')}
        thread_matches = [candidate for candidate in candidates if candidate.get('tracker_id') is not None and str(candidate['tracker_id']) in linked_row_ids and not conflicting_posting(event_job(event), candidate)]
        if thread_matches:
            event['needs_review'] = True
            event['identity_note'] = '같은 메일 대화에 연결된 기존 지원 이력이 있지만 회사명 또는 전체 직무 표기가 달라 새 기록 생성을 보류했습니다. 기존 기록과 대조해 주세요.'
    key, decision = store.matching_decision(job, decisions['decisions'])
    return job, key or job['id'], decision, row


def backup_mail_data(store, run_id):
    folder = store.c.data / 'dashboard-backups' / ('mail-' + dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '-' + hashlib.sha256(run_id.encode()).hexdigest()[:8])
    folder.mkdir(mode=0o700, parents=True)
    for path in (store.c.tracker, store.c.tracker.with_name('status-log.tsv'), store.c.decisions, store.c.data / 'dashboard-mail-ledger.json', store.c.data / 'dashboard-manual-protection.json'):
        if path.exists():
            destination = folder / path.name
            shutil.copy2(path, destination)
            destination.chmod(0o600)


def canonical_dates(store):
    """Status log records event dates, so a backfill cannot reverse a later manual CLI change."""
    result = {}
    path = store.c.tracker.with_name('status-log.tsv')
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        return result
    except (OSError, UnicodeError):
        raise APIError(503, 'status_log_unreadable', '지원 상태 변경 날짜를 확인하지 못해 메일 반영을 중단했습니다.')
    for line in lines:
        fields = line.split('\t')
        if len(fields) >= 4 and fields[0].isdigit() and re.fullmatch(r'\d{4}-\d{2}-\d{2}', fields[1]):
            key = (fields[0], fields[3])
            result[key] = max(result.get(key, ''), fields[1])
    return result


def unproven_canonical_transitions(store, ledger, rows):
    """A date-only CLI transition needs mail provenance to order same-day mail."""
    path = store.c.tracker.with_name('status-log.tsv')
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError):
        raise APIError(503, 'status_log_unreadable', '지원 상태 변경 날짜를 확인하지 못해 메일 반영을 중단했습니다.')
    latest = {}
    for line in lines:
        fields = line.split('\t')
        if len(fields) >= 5 and fields[0].isdigit() and re.fullmatch(r'\d{4}-\d{2}-\d{2}', fields[1]) and fields[2] != fields[3] and fields[4] == 'set-status':
            latest[fields[0]] = (fields[1], fields[3])
    result = {}
    for row in rows:
        transition = latest.get(str(row['num']))
        if not transition or transition[1] != row['status']:
            continue
        date, status = transition
        proven = any(str(old.get('tracker_id')) == str(row['num']) and old.get('event_at', '')[:10] == date and CANONICAL.get(old.get('kind')) == status and (old.get('applied') or old.get('outcome') == 'prepared') and re.search(r'mail-event:' + re.escape(old['event_id']) + r'(?:;|\s|$)', row.get('notes', '')) for old in ledger['events'].values() if old.get('outcome') not in INACTIVE_OUTCOMES)
        if not proven:
            result[str(row['num'])] = date
    return result


def inherit_reclassified_notes(record, data, old_events, note_events):
    """Carry notes with explicit manual provenance when a mail identity is fixed."""
    sources = []
    seen = set()
    for old_event in old_events:
        key = old_event.get('job_id')
        previous = data['decisions'].get(key)
        if not previous or key == record['id'] or previous.get('origin') != 'mail' or not previous.get('note'):
            continue
        note = previous['note']
        if note == previous.get('reason') or note in seen:
            continue
        proof = next((entry for entry in reversed(note_events) if entry.get('kind') == 'note' and entry.get('source') == 'manual' and entry.get('note') == note and (entry.get('job_id') == key or key in (entry.get('job_aliases') or []))), None)
        if proof:
            sources.append({'job_id': key, 'note': note, 'source': 'manual', 'at': proof.get('at'), 'movement_id': proof.get('id')})
            seen.add(note)
    if not sources:
        return
    original = record.get('note', '')
    custom_target = bool(original and original != record.get('reason'))
    notes = ([original] if custom_target else []) + [source['note'] for source in sources if source['note'] != original or not custom_target]
    record['note'] = '\n\n[재분류 전 메모]\n'.join(notes)
    record['reconciled_notes'] = copy.deepcopy(record.get('reconciled_notes', [])) + sources


def retire_mail_decision(data, ledger, old_event, replacement_id=None, preserve_key=None):
    """Retire only an automatic review card, keeping its exact prior state in audit."""
    key = old_event.get('job_id')
    previous = data['decisions'].get(key)
    if not previous or key == preserve_key or previous.get('origin') != 'mail' or previous.get('mail_event_id') != old_event.get('event_id'):
        return False
    # Confirmed canonical history needs an explicit correction, never deletion.
    if previous.get('tracker_id') is not None or previous.get('ever_applied') or previous.get('withdrawn'):
        return False
    ledger.setdefault('decision_revisions', []).append({'at': now(), 'reason': 'mail_classification_superseded', 'replacement_event_id': replacement_id, 'decision': copy.deepcopy(previous)})
    del data['decisions'][key]
    return True


def supersede_event(ledger, old, replacement_id):
    updated = copy.deepcopy(old)
    save_event_revision(updated, old, 'classification_superseded')
    updated.update(outcome='superseded', applied=False, needs_review=False, superseded_by=replacement_id, superseded_at=now())
    ledger['events'][old['event_id']] = updated


def ingest(store, bundle, apply=False):
    events = validate_bundle(bundle)
    recomputed = bundle.get('recomputed_threads', [])
    if not isinstance(recomputed, list) or any(not isinstance(value, str) or not value or len(value) > 256 for value in recomputed) or (recomputed and (bundle.get('complete') is not True or bundle.get('errors'))):
        raise APIError(400, 'invalid_reclassification_scope', '완료된 대화 단위 재분류 범위를 확인해 주세요.')
    summary = {'ok': True, 'applied_count': 0, 'review_count': 0, 'processed_events': 0, 'duplicate_count': 0, 'errors': [], 'preview': not apply, 'changes': []}
    with store.lock() if apply else store.mutex:
        ledger = store.mail_ledger()
        data = store.decision_data()
        rows = store.tracker_rows()
        protections = manual_protections(store)
        status_dates = canonical_dates(store)
        uncertain_transition_dates = unproven_canonical_transitions(store, ledger, rows)
        note_events = store.movement_data()['events']
        exported = store.export_data()['jobs']
        if apply and (events or recomputed):
            backup_mail_data(store, bundle['run_id'])
        for event in events:
            existing = ledger['events'].get(event['event_id'])
            reviewed_input = event.get('identity_source') == 'operator_reviewed'
            if existing and existing.get('outcome') not in {'prepared', 'error'} and (existing.get('ingestion_fingerprint', classification_fingerprint(existing)) == event['ingestion_fingerprint'] or ((existing.get('review_resolution') or existing.get('identity_source') == 'operator_reviewed') and not reviewed_input)):
                summary['duplicate_count'] += 1
                continue
            if existing:
                save_event_revision(event, existing, 'classification_updated')
            superseded = [old for old in ledger['events'].values() if event.get('reclassification_scope') and old.get('event_id') != event['event_id'] and old.get('thread_id') == event['thread_id'] and old.get('message_id') == event['message_id'] and old.get('outcome') not in INACTIVE_OUTCOMES and not old.get('review_resolution') and old.get('identity_source') != 'operator_reviewed']
            reviewed_message = any(old.get('thread_id') == event['thread_id'] and old.get('message_id') == event['message_id'] and (old.get('review_resolution') or old.get('identity_source') == 'operator_reviewed') for old in ledger['events'].values()) and not reviewed_input
            job, key, previous, row = resolve_job(store, event, ledger, data, rows, exported, peer_events=events)
            event.update(job_id=key, job_aliases=sorted(aliases(job)), imported_at=now(), applied=False)
            if row:
                event['tracker_id'] = row['num']
                job['tracker_id'] = row['num']
            target = 'excluded' if event['kind'] in {'declined', 'withdrawn'} else 'pending' if event['kind'] in {'pending', 'proposal_unanswered'} else 'applied'
            canonical = CANONICAL.get(event['kind'])
            effective_at = '' if (previous or {}).get('origin') == 'note' else (previous or {}).get('effective_at') or (previous or {}).get('updated_at', '')
            manual_outcome = protected_outcome(event, row, key, previous, existing, protections, superseded)
            reviewed = bool(event.get('review_resolution'))
            if not event['apply']:
                outcome = 'history_only'
            elif reviewed_message:
                outcome = 'review_resolution_preserved'
                event['needs_review'] = False
            elif manual_outcome:
                outcome = 'manual_state_evidence_linked' if row and row['status'] not in {'SKIP', 'Discarded'} and canonical == row['status'] and not event['needs_review'] else manual_outcome
                if outcome == 'manual_state_timestamp_missing':
                    event['needs_review'] = True
                    event['identity_note'] = '기존 수기 처리 시각을 확인할 수 없어 상태를 유지했습니다.'
                if row and event['kind'] == 'expired' and row['status'] == 'Rejected':
                    event['needs_review'] = True
                    event['identity_note'] = '기존 수기 불합격 상태와 검토기간 만료 근거가 달라 상태를 유지했습니다. 원문 대조 후 처리해 주세요.'
            elif effective_at and event['event_at'] < effective_at and not reviewed:
                outcome = 'older_than_current_decision'
            elif row and event['event_at'][:10] < status_dates.get((str(row['num']), row['status']), '') and not reviewed:
                outcome = 'older_than_canonical_transition'
            elif row and canonical and canonical != row['status'] and not reviewed and str(row['num']) not in protections['rows'] and key not in protections['decisions'] and (previous or {}).get('origin') != 'manual' and event['event_at'][:10] == uncertain_transition_dates.get(str(row['num'])):
                outcome = 'same_day_canonical_state_preserved'
                event['needs_review'] = True
                event['identity_note'] = '같은 날짜의 수기 전형 변경과 메일 순서를 확인할 수 없어 현재 상태를 유지했습니다.'
            elif row and row['status'] == 'SKIP' and event['kind'] == 'proposal_unanswered':
                outcome = 'prior_exclusion_preserved'
            elif event['needs_review'] and (row and is_application(row, previous)):
                outcome = 'review_preserves_application'
            elif row and is_application(row, previous) and event['kind'] in {'pending', 'proposal_unanswered', 'declined'}:
                outcome = 'application_preserved'
                event['needs_review'] = event['kind'] == 'declined'
            elif row and canonical and event['kind'] != 'withdrawn' and PHASE.get(row['status'], 0) > PHASE.get(canonical, 0) and not reviewed:
                outcome = 'later_application_stage_preserved'
            elif previous and previous.get('withdrawn') and event['kind'] in {'pending', 'proposal_unanswered', 'declined'}:
                outcome = 'withdrawal_preserved'
            else:
                outcome = 'apply'
            if event['needs_review'] and outcome == 'apply':
                target, canonical = 'pending', None
            event['outcome'] = outcome
            summary['processed_events'] += 1
            summary['review_count'] += int(event['needs_review'])
            summary['changes'].append({'event_id': event['event_id'], 'job_id': key, 'company': job['company'], 'role': job['title'], 'target': target, 'canonical': canonical, 'outcome': outcome, 'needs_review': event['needs_review']})
            if not apply:
                ledger['events'][event['event_id']] = event
                if outcome == 'apply':
                    summary['applied_count'] += 1
                    data['decisions'][key] = {'id': key, 'job': job, 'status': target, 'effective_at': event['event_at'], 'origin': 'mail'}
                continue
            if outcome != 'apply':
                if outcome == 'manual_state_evidence_linked':
                    event['applied'] = True
                    if previous and previous.get('origin') == 'mail' and previous.get('mail_event_id') == event['event_id']:
                        previous['needs_review'] = False
                        if event.get('review_resolution'):
                            previous['review_resolution'] = copy.deepcopy(event['review_resolution'])
                ledger['events'][event['event_id']] = event
                if not event['needs_review'] and outcome != 'review_resolution_preserved':
                    for old in superseded + ([existing] if existing else []):
                        retire_mail_decision(data, ledger, old, event['event_id'], key)
                    for old in superseded:
                        supersede_event(ledger, old, event['event_id'])
                    atomic_json(store.c.decisions, data)
                atomic_json(store.c.data / 'dashboard-mail-ledger.json', ledger)
                continue
            ledger['events'][event['event_id']] = dict(event, outcome='prepared')
            atomic_json(store.c.data / 'dashboard-mail-ledger.json', ledger)
            try:
                note = '메일 근거: ' + (event['reason'] or REASONS.get(event['kind'], event['kind'])) + '; mail-event:' + event['event_id'] + '; ' + event['mail_url']
                if event['kind'] == 'withdrawn':
                    note = '지원철회; 기존 지원 이력 유지; ' + note
                elif event['kind'] == 'expired':
                    note = '검토기간 만료; 지원 이력 보존; ' + note
                if canonical and not event['needs_review']:
                    if row:
                        if row['status'] != canonical:
                            row = store.set_canonical(row, canonical, note, event_date=event['event_at'][:10])
                    else:
                        row = store.add_canonical_record(job, note, rows, canonical, event['event_at'][:10])
                    rows = store.tracker_rows()
                    job['tracker_id'] = row['num']
                    job['canonical_status'] = row['status']
                    event['tracker_id'] = row['num']
                saved_at = now()
                record = {'id': key, 'status': target, 'note': (previous or {}).get('note', ''), 'reason': event['reason'] or REASONS.get(event['kind'], ''), 'updated_at': saved_at, 'effective_at': event['event_at'], 'origin': 'mail', 'aliases': sorted(aliases(job) | aliases(previous or {})), 'job': job, 'mail_event_id': event['event_id'], 'mail_source': event['source_name'], 'needs_review': event['needs_review'], 'ever_applied': bool((event['kind'] in LIFECYCLE_KINDS and not event['needs_review']) or (previous or {}).get('ever_applied') or (row and is_application(row, previous))), 'withdrawn': event['kind'] == 'withdrawn' and not event['needs_review']}
                for field in ('coffee_chat_stage', 'coffee_chat_note', 'review_resolution'):
                    if field in event:
                        record[field] = copy.deepcopy(event[field])
                if previous and previous.get('reconciled_notes'):
                    record['reconciled_notes'] = copy.deepcopy(previous['reconciled_notes'])
                record['expired'] = event['kind'] == 'expired' and not event['needs_review']
                if row:
                    record['tracker_id'] = row['num']
                if canonical == 'SKIP' and row:
                    record['previous_canonical_status'] = (previous or {}).get('previous_canonical_status', 'Evaluated')
                if not record['note'] or (previous and previous.get('origin') == 'mail' and previous.get('note') == previous.get('reason')):
                    record['note'] = record['reason']
                inherit_reclassified_notes(record, data, superseded + ([existing] if existing else []), note_events)
                if previous:
                    ledger.setdefault('decision_revisions', []).append({'at': saved_at, 'reason': 'mail_evidence_applied', 'replacement_event_id': event['event_id'], 'decision': copy.deepcopy(previous)})
                data['decisions'][key] = record
                for old in superseded + ([existing] if existing else []):
                    retire_mail_decision(data, ledger, old, event['event_id'], key)
                for old in superseded:
                    supersede_event(ledger, old, event['event_id'])
                data['updated_at'] = saved_at
                atomic_json(store.c.decisions, data)
                event.update(applied=True, outcome='applied')
                summary['applied_count'] += 1
            except APIError as error:
                # Canonical writers refuse ambiguous merges before mutation. Keep a reviewable
                # mail-only item instead of changing a similar, unrelated application.
                if error.code == 'ambiguous_application_merge':
                    event.update(needs_review=True, outcome='ambiguous_identity')
                    summary['review_count'] += 1
                    data['decisions'][key] = {'id': key, 'status': 'pending', 'job': job, 'aliases': sorted(aliases(job)), 'note': '기존 지원 이력과 연결 확인 필요', 'reason': '기존 지원 이력과 연결 확인 필요', 'updated_at': now(), 'effective_at': event['event_at'], 'origin': 'mail', 'needs_review': True, 'mail_event_id': event['event_id'], 'ever_applied': False}
                    data['updated_at'] = now()
                    atomic_json(store.c.decisions, data)
                else:
                    event.update(outcome='error', error_code=error.code)
                    summary['errors'].append({'event_id': event['event_id'], 'code': error.code})
                    summary['ok'] = False
            ledger['events'][event['event_id']] = event
            atomic_json(store.c.data / 'dashboard-mail-ledger.json', ledger)
        if apply and not summary['errors']:
            incoming = {event['event_id'] for event in events}
            for old in list(ledger['events'].values()):
                if old.get('thread_id') not in recomputed or old.get('event_id') in incoming or old.get('outcome') in INACTIVE_OUTCOMES or old.get('review_resolution') or old.get('identity_source') == 'operator_reviewed':
                    continue
                # Removing a classification retires review cards only. Preserve
                # confirmed tracker state; its correction needs positive evidence.
                if old.get('needs_review') and not old.get('tracker_id'):
                    retire_mail_decision(data, ledger, old)
                    supersede_event(ledger, old, None)
            atomic_json(store.c.decisions, data)
        if apply:
            ledger['runs'][bundle['run_id']] = {'completed_at': now(), 'complete': bundle.get('complete') is True and not summary['errors'] and not bundle.get('errors'), 'window_start': clean(bundle.get('window_start'), 100), 'window_end': clean(bundle.get('window_end'), 100), 'processed_events': summary['processed_events'], 'applied_count': summary['applied_count'], 'review_count': summary['review_count']}
            atomic_json(store.c.data / 'dashboard-mail-ledger.json', ledger)
    return summary


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--bundle', type=Path, required=True)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    try:
        result = ingest(Store(Config()), read_json(args.bundle), args.apply)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result['ok'] else 1
    except APIError as error:
        print(json.dumps({'ok': False, 'code': error.code, 'error': error.message}, ensure_ascii=False))
        return 1


if __name__ == '__main__':
    sys.exit(main())
