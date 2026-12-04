"""Evidence-bounded thread classification; Gmail message bodies remain private."""
from __future__ import annotations
import base64
import datetime as dt
import email.utils
import email.parser
import email.policy
import html
import hashlib
import json
from html.parser import HTMLParser
from pathlib import Path
import re
import unicodedata

UTC = dt.timezone.utc
CLASSIFIER_VERSION = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


class BodyError(ValueError):
    pass


def raw_payload(encoded):
    if not isinstance(encoded, str): raise BodyError('Raw message was not text')
    truncated = re.search(r'…\d+ chars truncated…', encoded)
    if truncated:
        # Codex JSONL caps very large strings. A large binary attachment may be
        # omitted after the complete primary MIME text. Decode only the intact
        # prefix and require that the cut falls inside a non-text attachment.
        prefix = encoded[:truncated.start()]
        if not re.fullmatch(r'[A-Za-z0-9_\-]+', prefix):
            raise BodyError('Truncated raw message has an invalid encoded prefix')
        encoded = prefix[:len(prefix) // 4 * 4]
    # Connector versions can return either encoded bytes or already-decoded
    # RFC2822 text. Accept the latter only when it has actual mail headers.
    if re.match(r'^(?:Received|Delivered-To|MIME-Version|From|Date|Return-Path|Subject):', encoded, re.I):
        data = encoded.encode('utf-8')
    else:
        try: data = base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4))
        except (ValueError, UnicodeError) as exc: raise BodyError('Raw message is neither encoded RFC2822 nor mail-header text') from exc
    message = email.parser.BytesParser(policy=email.policy.default).parsebytes(data)
    if truncated:
        leaves = [part for part in message.walk() if not part.is_multipart()]
        primary = [part for part in leaves if part.get_content_maintype() == 'text' and not part.get_filename()]
        last = leaves[-1] if leaves else None
        if (not primary or not last or last.get_content_maintype() == 'text' or
                not (last.get_filename() or last.get_content_disposition() == 'attachment') or
                any(part.defects for part in primary)):
            raise BodyError('Raw log limit reached before complete primary message text')
    def convert(part):
        payload = {'mime_type': part.get_content_type(), 'headers': [{'name': k, 'value': str(v)} for k, v in part.items()],
                   'filename': part.get_filename() or '', 'body': {}, 'parts': []}
        if part.is_multipart(): payload['parts'] = [convert(c) for c in part.iter_parts()]
        elif part.get_content_maintype() == 'text':
            raw = part.get_payload(decode=True) or b''
            payload['body'] = {'base64_url_content': base64.urlsafe_b64encode(raw).decode(), 'size': len(raw)}
        return payload
    return convert(message)


def headers(part):
    return {str(x.get('name', '')).lower(): str(x.get('value', '')) for x in part.get('headers') or []}


class TextHTML(HTMLParser):
    def __init__(self, keep_quotes=False):
        super().__init__(); self.out = []; self.skip = 0; self.keep_quotes = keep_quotes
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ('script', 'style') or (not self.keep_quotes and (tag == 'blockquote' or 'gmail_quote' in attrs.get('class', ''))):
            self.skip += 1
        if tag in ('br', 'p', 'div', 'tr', 'li'):
            self.out.append('\n')
    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'blockquote') and self.skip:
            self.skip -= 1
        if tag in ('p', 'div', 'tr'):
            self.out.append('\n')
    def handle_data(self, value):
        if not self.skip: self.out.append(value)


def decode_part(part):
    body = part.get('body') or {}
    raw = body.get('base64_url_content', body.get('data'))
    if raw:
        try: data = base64.urlsafe_b64decode(raw + '=' * (-len(raw) % 4))
        except Exception as exc: raise BodyError('Invalid MIME body encoding') from exc
        content_type = headers(part).get('content-type', '')
        match = re.search(r'charset\s*=\s*["\']?([^;"\'\s]+)', content_type, re.I)
        charset = match.group(1).lower() if match else 'utf-8'
        charset = {'ks_c_5601-1987': 'cp949', 'ks_c_5601': 'cp949', 'euc-kr': 'cp949'}.get(charset, charset)
        for encoding in dict.fromkeys((charset, 'utf-8', 'cp949')):
            try: return data.decode(encoding)
            except (LookupError, UnicodeError): continue
        raise BodyError('MIME charset could not be decoded')
    if isinstance(body.get('content'), str):
        if '\ufffd' in body['content']:
            raise BodyError('Decoded body contains replacement characters')
        return body['content']
    if body.get('size') and body.get('attachment_id'):
        raise BodyError('Text body requires a separate attachment read')
    return ''


def top_body(payload, include_quoted=False):
    plain, rich = [], []
    def walk(part):
        mime = part.get('mime_type', part.get('mimeType', '')).lower()
        disposition = headers(part).get('content-disposition', '')
        if disposition.lower().startswith('attachment') or part.get('filename'):
            return
        if mime == 'text/plain':
            decoded = decode_part(part)
            # Some recruiter clients send an empty plain alternative alongside
            # a complete HTML body. Its presence must not hide that body.
            if decoded.strip(): plain.append(decoded)
        elif mime == 'text/html': rich.append(decode_part(part))
        for child in part.get('parts') or []: walk(child)
    walk(payload)
    if plain:
        text = '\n'.join(plain)
    else:
        parser = TextHTML(keep_quotes=include_quoted); parser.feed('\n'.join(rich)); text = ''.join(parser.out)
    # Only the author's new text can establish their own decision.
    lines = []
    for line in html.unescape(text).splitlines():
        if not include_quoted:
            if re.match(r'^\s*(?:>+|On .{5,150}wrote:|[-_]{3,}\s*(?:Original Message|원본 메시지|Forwarded)|보낸\s*사람\s*:|From\s*:)', line, re.I): break
            if re.match(r'^\s*\d{4}년\s*\d+월\s*\d+일.*(?:작성|wrote)', line): break
        lines.append(line.rstrip())
    text = unicodedata.normalize('NFKC', '\n'.join(lines)).strip()
    if not text:
        raise BodyError('Message has no readable author body')
    return text


def timestamp(message):
    value = message.get('internal_date', message.get('internalDate'))
    try: return dt.datetime.fromtimestamp(int(value) / 1000, UTC).isoformat().replace('+00:00', 'Z')
    except (ValueError, TypeError, OSError): pass
    try:
        date = email.utils.parsedate_to_datetime(headers(message.get('payload', {})).get('date', ''))
        return date.astimezone(UTC).isoformat().replace('+00:00', 'Z')
    except Exception as exc: raise BodyError('Message has no valid sent/received time') from exc


COFFEE = r'커피\s*챗|커피\s*채팅|\bcoffee[\s-]*chat\b'
COFFEE_PROPOSAL = r'(?:' + COFFEE + r').{0,35}(?:제안|초대|요청|invite|invitation)|(?:제안|초대).{0,20}(?:' + COFFEE + r')'
PROPOSAL = r'포지션\s*(?:제안|소개|안내)|(?:채용|입사|이직)\s*제안|position\s+(?:proposal|opportunity)|career\s+opportunity|' + COFFEE_PROPOSAL
DECLINE = r'고사(?:하|드|를)|지원(?:을|은|를)?\s*(?:하지\s*않|안\s*하|안\s*할|않겠|어려|어렵|포기)|진행(?:을|은)?\s*(?:하지\s*않|어려|어렵|않겠)|정중히\s*거절|decline\s+(?:the|this|your)|not\s+(?:be\s+)?(?:interested|proceeding)|won.t\s+(?:apply|proceed)'
WITHDRAW = r'(?:지원|전형|면접|커피\s*챗)\s*(?:을|를|은)?\s*(?:철회|중단|취소)|withdraw\s+(?:my\s+)?application'
HOLD = r'(?:검토|고려)(?:해|하|하여|하고)\s*(?:보|있|후)|(?:추후|나중에|다음에).{0,15}(?:검토|연락)|보류|시간.{0,10}(?:필요|주시면)|consider\s+(?:it|the|this)|review\s+(?:it|the|this)'
APPLY = r'지원(?:을|하고자)?\s*(?:하겠|합니다|할게|희망|진행)|지원\s*의사(?:가|를|는)?\s*(?:있|밝히|전달|드립니다)|(?:이력서|지원서|서류|resume|cv).{0,35}(?:첨부(?:합니다|드립니다|하였|했)|송부(?:합니다|드립니다|했)|전달(?:합니다|드립니다|했)|보냅니다|보내드립니다|attached|attach)|(?:apply|applying)\s+(?:for|to)|please\s+(?:submit|proceed)'
CONDITIONAL_APPLY = r'지원\s*의사.{0,15}(?:없|않)|아직.{0,30}(?:지원|이력서).{0,20}(?:않|없|못)|(?:조건|처우|연봉).{0,30}(?:확인한\s*후|확인\s*후|맞으면|충족|괜찮으면)|(?:검토|확인).{0,8}(?:후에|후|뒤).{0,25}(?:지원|이력서)|if.{0,50}(?:apply|resume|proceed)'
RECEIPT = r'지원(?:서|이)?\s*(?:정상적으로\s*)?(?:접수|완료)|지원해\s*주셔서|서류(?:가|를)?\s*(?:접수|전달|추천).{0,15}(?:완료|드렸|했습니다)|application\s+(?:received|submitted)|thank\s+you\s+for\s+applying'
REJECT = r'불합격|(?:함께|다음\s*단계).{0,25}(?:어렵|어려|못하)|(?:전형|지원).{0,25}(?:탈락|아쉽)|not\s+(?:be\s+)?(?:moving|proceeding)\s+(?:forward|further|with\s+(?:your|the)\s+(?:application|candidacy))|unfortunately.{0,60}(?:application|position)|(?:decided|deciding|chosen)\s+to\s+(?:move\s+forward|proceed)\s+with\s+other\s+candidates|(?:다른|적합한)\s*후보.{0,20}(?:진행|채용)|(?:요건|기준).{0,20}차이가\s*(?:있다는|있어|있다고)|모시기.{0,12}(?:어려|어렵)|모시지\s*못하|탈락\s*사유(?:였|입|가)|잘\s*안\s*되(?:셨어|셨)|(?:긍정적인|좋은|합격)\s*(?:소식|결과).{0,35}(?:이어지지\s*못|(?:전해\s*)?드리지\s*못|전하지\s*못)|인연을\s*이어가지\s*못'
INTERVIEW = r'(?:면접|인터뷰|과제|인적성).{0,25}(?:안내|일정|요청|진행|참석|전형)|interview\s+(?:invitation|schedule|with)|assessment\s+(?:invitation|request)'
OFFER = r'(?:최종\s*합격|오퍼\s*(?:레터|안내|제안)|처우\s*(?:협의|제안))|offer\s+letter|pleased\s+to\s+offer'
HIRED = r'입사(?:일|\s*확정|를\s*환영)|온보딩\s*안내|welcome\s+aboard|start\s+date\s+(?:is|confirmed)'
EXPIRED = r'(?:지원서?|서류|검토).{0,15}(?:기간|기한).{0,15}(?:만료|종료)|피드백\s*지연.{0,30}마감|지원서(?:가|를|는)?\s*마감\s*처리|(?:검토|지원서?).{0,12}만료|(?:application|review)\s+(?:period\s+)?(?:has\s+)?expired'
RECRUITMENT = r'채용|구직|이직|입사|헤드헌|이력서|지원서|지원\s*(?:공고|분야)|지원한\s*공고|지원(?:하신|하셨|해\s*주)|서류\s*전형|전형\s*(?:결과|안내|일정)|면접|\b(?:recruitment|recruiter|hiring|candidate|candidates|candidacy|resume|interview)\b|\b(?:job|career)\s+(?:application|opportunity)|\bapplication\s+(?:decision|result|received|submitted)|\byour\s+application\b|thank\s+you\s+for\s+applying'
RESULT_SUBJECT = r'(?:서류|전형|지원|채용).{0,25}(?:결과|불합격|탈락)|불합격\s*안내|(?:^|\])\s*결과\s*(?:안내|통보|알림)|\bapplication\s+(?:decision|result)|\b(?:interview|recruitment)\s+(?:decision|result)'
NEWSLETTER_SUBJECT = r'job\s*alert|채용\s*알림|뉴스레터|맞춤\s*공고|추천\s*공고|newsletter'


def decision_text(text):
    """Remove general hiring-process descriptions before judging a decision."""
    return '\n'.join(line for line in text.splitlines() if not re.search(
        r'(?:채용|전형)\s*(?:절차|프로세스)|(?:서류|면접|인터뷰|처우).*(?:[-→>]).*(?:면접|인터뷰|합격|처우)|불합격자(?:에게|는|에\s*한해)|합격자(?:에게|에\s*한해)', line))


def rejection_text(text):
    """Keep personal outcomes while excluding hypothetical compensation policy.

    A general condition about candidates above a salary band is not a result
    for this recipient. Remove only that sentence, not a later real decision.
    """
    sentences = re.split(r'(?<=[.!?。])\s+|\n', decision_text(text))
    result = []
    for sentence in sentences:
        compensation = re.search(r'연봉|급여|처우|보상|\d+\s*억|salary|compensation', sentence, re.I)
        general = re.search(r'분들(?:은|을|이|의)|분(?:은|을|이)|경우|(?:이라|라|다|으)면|넘는|이상인|if\b|candidates?\s+(?:with|who)', sentence, re.I)
        personal = re.search(r'불합격|지원하신.{0,30}(?:결과|진행)|귀하|\b(?:your\s+application|you\s+have\s+not)\b', sentence, re.I)
        if compensation and general and not personal:
            continue
        result.append(sentence)
    return '\n'.join(result)


def expiry_text(text):
    # Generic future rules do not prove that this application's period ended.
    return '\n'.join(sentence for sentence in re.split(r'(?<=[.!?。])\s+|\n', text)
                     if not re.search(r'만료(?:되면|될\s*(?:경우|예정)|\s*예정)|종료(?:되면|될\s*(?:경우|예정))|if\b.{0,60}expir', sentence, re.I))


def message_needs_body(labels, message_headers):
    """Shared pre-body policy for search/history and raw MIME repair.

    Bulk headers are not enough to discard a personal recruiting outcome.
    The body classifier makes the final decision after this eligibility gate.
    """
    if set(labels) & {'DRAFT', 'SPAM', 'TRASH'}:
        return False
    subject = message_headers.get('subject', '')
    if re.search(NEWSLETTER_SUBJECT, subject, re.I):
        return False
    if not set(message_headers) & {'list-id', 'list-unsubscribe'}:
        return True
    return bool(re.search('|'.join((RESULT_SUBJECT, RECEIPT, INTERVIEW, OFFER, HIRED, EXPIRED, COFFEE)), subject, re.I))


def coffee_stage(text, sent, current, previous_stage=None):
    if re.search(r'취소|철회|중단|cancel|declin|어렵|어려|불가능|못\s*(?:뵈|만나|참석)|아직|확정(?:되면|할\s*수)|가능하(?:시면|실까)|괜찮으시', text, re.I):
        return None
    requested = re.search(r'확정(?:해|하여|해서)?\s*주(?:시면|시(?:면|기|겠|나요)|실|세요)|확정\s*(?:부탁|요청|전)|편하신\s*일정|일정\s*후보|확정할\s*예정|please.{0,35}confirm|could\s+you.{0,35}confirm', text, re.I)
    confirmed = re.search(r'확정(?:하겠|하였|하여|해서|했|합니다|드|되었|됐|되었습니다|입니다)|(?:일정|시간|커피\s*챗).{0,25}확정|\bconfirmed\b', text, re.I | re.S)
    dated_meeting = re.search(r'(?:[월화수목금토일]요일|\d{1,2}\s*월\s*\d{1,2}\s*일|\d{1,2}[:시]\s*\d{0,2}|(?:오전|오후)\s*\d{1,2}).{0,90}(?:뵙겠|뵈어요|만나겠습니다|확정)', text, re.I | re.S)
    if not requested and (confirmed or dated_meeting):
        return 'scheduled'
    accepted = re.search(r'좋습니다|좋아요|수락|참석(?:하겠|합니다|가능)|참여(?:하겠|합니다)|뵙(?:겠|고\s*싶)|만나(?:뵙|고\s*싶)|가능합니다|동의합니다|\b(?:happy\s+to|would\s+love\s+to|that\s+works|accepted)\b', text, re.I)
    if accepted and previous_stage != 'scheduled' and (sent or current in {'pending', 'proposal_unanswered', 'coffee_chat'}):
        return 'accepted'
    return None


def coffee_note(text, pattern, earlier_messages):
    """Resolve an explicit ranked choice using the prior author's own text.

    Keep the literal date/time wording; do not invent a timezone or interpret
    relative weekdays as absolute dates.
    """
    note = evidence(text, pattern)
    chosen = re.search(r'(\d{1,2})\s*순위', text)
    if chosen:
        rank = chosen.group(1)
        ranked = re.compile(r'^\s*(?:[-*]\s*)?(?:' + rank + r'\s*순위|' + rank + r'[.)])\s*[:：.-]?\s*([^\n]{2,180})', re.M)
        for earlier in reversed(earlier_messages):
            found = ranked.search(earlier['body'])
            if found and re.search(r'\d{1,2}\s*(?:월|[/.-])|[월화수목금토일]요일|\d{1,2}\s*(?:시|:)', found.group(1)):
                note = rank + '순위: ' + evidence(found.group(1), '.*') + '; ' + note
                break
    return note[:300]


def explicit_company_aliases(company, text):
    """Return only aliases literally paired with the identified company."""
    aliases = {company} if company else set()
    if not company:
        return []
    normalized = lambda value: re.sub(r'\s+', ' ', unicodedata.normalize('NFKC', value)).strip().casefold()
    # Anchor a known outside name first. Otherwise "회사 소개 ACME(에이씨미)"
    # can greedily include an ordinary preceding word as part of the company.
    pairs = [(company, value) for value in re.findall(r'(?<![가-힣A-Za-z0-9])' + re.escape(company) + r'\s*\(\s*([^()\n]{2,60})\s*\)', text, re.I)]
    pairs += re.findall(r'([가-힣A-Za-z][가-힣A-Za-z0-9&._-]*(?:\s+[A-Za-z][A-Za-z0-9&._-]*){0,3})\s*\(\s*([^()\n]{2,60})\s*\)', text)
    for left, right in pairs:
        left, right = left.strip(), right.strip()
        bilingual = (re.search(r'[가-힣]', left) and re.fullmatch(r'[A-Za-z][A-Za-z0-9 &._-]{1,59}', right)) or (re.fullmatch(r'[A-Za-z][A-Za-z0-9 &._-]{1,59}', left) and re.search(r'[가-힣]', right))
        if not bilingual:
            continue
        values = {left, right, left + '(' + right + ')'}
        if normalized(company).replace(' ', '') in {normalized(value).replace(' ', '') for value in values}:
            aliases.update(values)
    return sorted(aliases)


def stamp_events(events):
    """Content revisions let the ingester repair classifications idempotently."""
    semantic_fields = ('event_id', 'thread_id', 'message_id', 'event_at', 'company', 'role', 'company_aliases', 'kind', 'evidence_text', 'job_url', 'needs_review', 'apply', 'reason', 'coffee_chat_stage', 'coffee_chat_note')
    for event in events:
        event['classifier_version'] = CLASSIFIER_VERSION
        event['reclassification_scope'] = {'thread_id': event['thread_id'], 'message_id': event['message_id']}
        semantic = {key: event[key] for key in semantic_fields if key in event}
        event['classification_fingerprint'] = hashlib.sha256(json.dumps(semantic, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return events


def identity(subject, body, sender_names=(), details=None):
    company, role = '', ''
    brackets = re.findall(r'\[([^]\n]{2,80})\]', subject)
    generic = re.compile(r'채용|헤드헌|제안|안내|지원|리멤버|원티드|사람인|잡코리아|포지션|' + COFFEE, re.I)
    candidates = [c.strip() for c in brackets if not generic.search(c)]
    def company_name(value):
        value = re.sub(r'^(?:\(주\)|㈜|주식회사)\s*', '', value.strip()).strip()
        return re.sub(r'\s*(?:주식회사|\(주\)|㈜)$', '', value).strip()
    company_fields = re.findall(r'(?:회사명|기업명|고객사|채용회사)\s*[:：]\s*([^\n]{2,80})', body)
    company_fields += re.findall(r'(?:^|\n)[ \t]*(?:회사명|기업명|고객사|채용회사)[ \t]*\n+\s*([^\n]{2,80})', body)
    company_fields += re.findall(r'\[(?:회사정보|회사명|고객사|채용회사)\]\s*([^\n]{2,100})', body)
    explicit_companies = list(dict.fromkeys(company_name(re.split(r'\s*https?://|\s+/\s*(?:포지션|직무|모집|채용)', m)[0].strip(' |')) for m in company_fields))
    if len(explicit_companies) == 1:
        company = explicit_companies[0]
    elif not explicit_companies and len(candidates) == 1:
        company = company_name(candidates[0])
    elif not explicit_companies and len(candidates) > 1:
        # "[회사] [본부] 직무 결과 안내": pick the bracket that exactly equals the
        # received sender's display name. A team bracket never names the sender.
        # A recruiter can send "[에이전시] [고객사] 직무" under its own name, so
        # every other bracket must be an internal unit such as "[재무본부]".
        senders = {company_name(name) for name in sender_names if name and name.strip()}
        named = {company_name(c) for c in candidates if company_name(c) in senders}
        org_unit = re.compile(r'(?:본부|팀|실|부문|센터|그룹|사업부|파트|division|team|group|dept\.?|department)$', re.I)
        others = [c for c in candidates if company_name(c) not in named]
        if len(named) == 1 and all(org_unit.search(c.strip()) for c in others):
            company = named.pop()
    if not company and re.search(COFFEE, subject + '\n' + body, re.I):
        # A coffee-chat subject can contain the recipient, while the employer
        # identifies itself as "안녕하세요. 회사 대표 ... 입니다". Only explicit
        # self-introduction is used; signatures and arbitrary mentions are not.
        introductory_subject = re.sub(r'^(?:(?:Re|Fw|Fwd):\s*|\[[^]]+\]\s*)+', '', subject, flags=re.I)
        introductions = []
        introduction_review = False
        person_names = {name.strip() for name in sender_names if re.fullmatch(r'[가-힣]{2,4}', name.strip())}
        person_names.update(re.findall(r'대표\s+([가-힣]{2,4})\s*입니다|^\s*([가-힣]{2,4})\s*(?:드림|올림)', body, re.M))
        # The alternation above yields tuples; flatten only explicit personal
        # introductions/signatures, never guess a name from its length alone.
        person_names = {part for name in person_names for part in (name if isinstance(name, tuple) else (name,)) if part}
        for line in [introductory_subject, *body.splitlines()]:
            match = re.match(r'^\s*안녕하세요[.,!。]?\s*(?:저는\s+)?([가-힣A-Za-z][가-힣A-Za-z0-9&. ()_-]{1,60}?)\s+(?:대표|채용\s*담당자|인사\s*담당자)(?:\s+[가-힣A-Za-z]{2,30})?\s*입니다', line)
            if match:
                named = company_name(match.group(1))
                for person in person_names:
                    if named.endswith(' ' + person):
                        named = named[:-len(person)].strip()
                        break
                else:
                    # "회사 홍길동 대표" can combine employer and a person.
                    # Without an independent sender/signature or full company
                    # statement, retain the source wording for human review.
                    if re.match(r'^.+?\s+[가-힣]{2,4}$', named) and named not in body:
                        introduction_review = True
                introductions.append(named)
        if len(set(introductions)) == 1:
            company = introductions[0]
            if introduction_review and details is not None:
                details['needs_review'] = True
                details['identity_note'] = '대표 자기소개에 회사명과 개인명이 함께 있을 수 있어 회사 확인 필요'
    # A recruiter can use its own bracket while naming the actual employer in
    # both the subject and the result notice. Require both, not company-only
    # inference from a signature or an incidental mention.
    result_subject = re.sub(r'^(?:(?:Re|Fw|Fwd):\s*|\[[^]]+\]\s*)+', '', subject, flags=re.I)
    result_company = re.match(r'^(.{2,80}?)\s+(?:서류\s*)?전형\s*결과\s*안내', result_subject)
    agency_company = re.search(r'서치|헤드헌|커리어|search|career', company, re.I)
    if not explicit_companies and result_company and (not company or agency_company):
        named_company = company_name(result_company.group(1))
        process_label = re.search(r'지원(?:서)?|이력서|서류|면접|전형|채용|리뷰|심사|검토', named_company)
        if not process_label and re.search(re.escape(named_company) + r'\s+(?:서류\s*)?전형\s*결과\s*안내', body):
            company = named_company
    combined_bracket = re.match(r'^(.+?)\s+[-|:]\s+((?:재무|회계|경영지원|Finance|Accounting|자금|CFO).+)$', company, re.I)
    bracket_role = ''
    if combined_bracket: company, bracket_role = company_name(combined_bracket.group(1)), combined_bracket.group(2).strip()
    if company:
        bracket = next((c for c in brackets if company_name(c) == company), '')
        after = subject.split('[' + bracket + ']', 1)[-1] if bracket else ''
        after = re.sub(r'^(?:\s*[-:|])?\s*', '', after)
        role = re.split(r'\s*(?:포지션|채용\s*(?:제안|안내)|제안드|지원\s*(?:결과|접수)|서류\s*(?:결과|전형|접수)|(?:인터뷰|면접)\s*결과|직무\s*지원)', after)[0].strip(' -:|')
    explicit_roles = list(dict.fromkeys(m.strip() for m in re.findall(r'(?:포지션명|포지션|채용직무|모집분야|지원분야|직무|직책|역할)\s*[:：]\s*([^\n|]{2,100})', body)))
    if len(explicit_roles) == 1: role = explicit_roles[0]
    elif len(explicit_roles) > 1: role = ''
    elif bracket_role: role = bracket_role
    elif company:
        named_roles = list(dict.fromkeys(m.strip() for m in re.findall(
            re.escape(company) + r'\s+((?:재무|회계|경영지원|Finance|Accounting|자금|CFO)[^\n]{0,70}?)\s+포지션', body, re.I)))
        if len(named_roles) == 1: role = named_roles[0]
    # Receipt templates state company/role explicitly even when the bracket is
    # the job-board name and the subject is addressed to the candidate.
    wanted_subject = re.sub(r'^\s*\[[^]]+\]\s*', '', subject)
    wanted_subject = re.sub(r'^.*?님[!,:]\s*', '', wanted_subject)
    receipt = re.search(r'^(.{2,80}?)의\s+(.{2,120}?)에\s+지원(?:이)?\s*(?:정상적으로\s*)?완료', wanted_subject)
    if receipt:
        company, role = company_name(receipt.group(1)), receipt.group(2).strip()
    greeting = re.search(r'님의?\s+([^\n]{2,120}?)\s+지원이\s*(?:정상적으로\s*)?완료', body)
    if greeting: role = greeting.group(1).strip()
    posting = re.search(r'지원(?:한)?\s*공고\s*\n+\s*([^\n]{2,120})', body)
    if posting and not explicit_roles:
        role = posting.group(1).strip()
        if company: role = re.sub(r'^\[' + re.escape(company) + r'\]\s*', '', role)
    applied_role = re.search(r'지원(?:해\s*주셨던|하셨던|하신)\s+([^\n]{2,120}?)\s*건에\s*대해', body)
    if applied_role and not explicit_roles:
        role = applied_role.group(1).strip()
    role_from_result = re.search(r'(?:이번\s+)?' + re.escape(company) + r'의\s+([^\n]{2,120}?)\s+모집에', body) if company else None
    if role_from_result: role = role_from_result.group(1).strip()
    # Common ATS outcomes name the full submitted role in a sentence rather
    # than a "직무:" field. Preserve seniority and parenthetical team level.
    if not explicit_roles:
        result_roles = list(dict.fromkeys(match.strip() for match in re.findall(
            r'(?:이번\s+|지원하신\s+|지원해\s*주신\s+)([^\n.!?]{2,120}?)\s+포지션(?:에|으로)\s*(?:관심|지원)', body, re.I)))
        if len(result_roles) == 1:
            role = result_roles[0]
        elif len(result_roles) > 1:
            role = ''
    if not company:
        proposal_subject = re.sub(r'^(?:Re:|Fw:|Fwd:)\s*', '', subject, flags=re.I)
        proposal_subject = re.sub(r'^.*?님[,!：:]\s*', '', proposal_subject)
        proposal = re.search(r'^([^\[\]\n]{2,80}?)\s+((?:재무|회계|경영지원|Finance|Accounting|자금|CFO)[^\n]{0,80}?)\s+포지션\s*(?:제안|소개|안내)', proposal_subject, re.I)
        if proposal: company, role = company_name(proposal.group(1)), proposal.group(2).strip()
    if company and not explicit_roles and re.search(COFFEE, subject + '\n' + body, re.I):
        # A conversational invitation may still state a structured role without
        # a field label. Require a finance function followed by an actual title;
        # arbitrary surrounding prose and names do not become part of the role.
        structured_roles = list(dict.fromkeys(re.findall(
            r'((?:경영관리|경영지원|회계|재무|자금|Finance|Accounting)(?:[&/·+][가-힣A-Za-z]+)*\s+(?:총괄\s+)?(?:Lead|Manager|Head|리드|팀장))(?=$|[\s.,)\]"\'*_`]|[을를])', body, re.I)))
        if len(structured_roles) == 1:
            role = structured_roles[0]
    # A bracketed addressee/company can be followed by a conversational subject,
    # not a job title. Keep that subject for review instead of trusting it as
    # identity evidence. Explicit body roles already take precedence above.
    if re.search(r'(?:회신|답변)\s*(?:드(?:립니다|리겠습니다|려요|림)|보냅니다)?\s*[.!?。]*$', role):
        role = ''
        if details is not None:
            # A later generic coffee-chat label must not erase this ambiguity.
            details['needs_review'] = True
            details['role_note'] = '지원 직무 확인 필요 (일반 회신 제목만 확인됨)'
    if re.search(r'님|지원이|정상적으로|완료되|안내\s*드|채용\s*담당|(?:서류|지원서?|이력서)\s*(?:전형|접수|심사)|(?:접수|지원|채용)\s*(?:완료|결과|안내)|결과\s*안내|' + COFFEE, role, re.I) or re.fullmatch(r'채용|모집|포지션|지원|안내', role):
        role = ''
    if company and not role and re.search(COFFEE, subject + '\n' + body, re.I):
        # Conversation label only: never invent an employment role from a chat.
        role = '커피챗'
    # Subject is retained as a human-review title when identity is not explicit.
    return company, role[:150]


def evidence(text, pattern):
    match = re.search(pattern, text, re.I | re.S)
    if not match: return text[:500]
    start = max(text.rfind('\n', 0, match.start()), text.rfind('. ', 0, match.start())) + 1
    end = text.find('\n', match.end())
    if end < 0: end = min(len(text), match.end() + 120)
    value = text[start:end].strip()[:800]
    value = re.sub(r'[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}', '[이메일]', value)
    return re.sub(r'(?<!\d)01[016789][- .]?\d{3,4}[- .]?\d{4}(?!\d)', '[연락처]', value)


def classify_thread(thread):
    tid = thread.get('id') or thread.get('thread_id')
    if not tid: raise BodyError('Thread ID missing')
    messages = []
    for message in thread.get('messages') or []:
        labels = set(message.get('label_ids', message.get('labelIds', [])) or [])
        if labels & {'DRAFT', 'SPAM', 'TRASH'}: continue
        payload = message.get('payload') or {}
        h = headers(payload)
        subject = h.get('subject', '')
        if not message_needs_body(labels, h):
            continue
        forwarded_only = False
        try: body = top_body(payload)
        except BodyError as exc:
            if str(exc) == 'Message has no readable author body' and re.match(r'^\s*(?:FW|FWD|전달)\s*[:：]', subject, re.I):
                body = top_body(payload, include_quoted=True)
                forwarded_only = True
            # Only relevant unreadable messages block completeness.
            elif re.search(PROPOSAL + '|' + RECEIPT + '|' + COFFEE + '|' + EXPIRED + '|면접|지원|채용', subject, re.I): raise
            else: continue
        # Bulk headers identify a delivery mechanism, not the meaning of a
        # recruiting notice. Require body evidence after the shared subject gate.
        if 'list-unsubscribe' in h or 'list-id' in h:
            outcome_text = (subject + '\n' if re.search(RESULT_SUBJECT + '|' + EXPIRED, subject, re.I) else '') + body
            if not (re.search(REJECT, rejection_text(outcome_text), re.I | re.S) or
                    re.search(EXPIRED, expiry_text(outcome_text), re.I | re.S) or
                    re.search('|'.join((RECEIPT, INTERVIEW, OFFER, HIRED, COFFEE)), decision_text(body), re.I | re.S)):
                continue
        messages.append({'id': message.get('id'), 'at': timestamp(message), 'sent': 'SENT' in labels,
                         'sender_name': email.utils.parseaddr(h.get('from', ''))[0],
                         'subject': subject, 'body': body, 'forwarded_only': forwarded_only})
    messages.sort(key=lambda m: (m['at'], m['id'] or ''))
    if not messages: return []
    subject = messages[0]['subject']
    context = '\n'.join(m['body'] for m in messages)
    identity_details = {}
    company, role = identity(subject, context, [m['sender_name'] for m in messages if not m['sent']], identity_details)
    # A candidate's name in the first subject bracket is not employer evidence.
    # Require an exact normalized match to an observed SENT sender; do not infer
    # personal names from their shape or from unrelated received senders.
    def identity_key(value):
        return re.sub(r'\s+', '', unicodedata.normalize('NFKC', value)).casefold()
    if company and any(m['sent'] and m['sender_name'] and identity_key(m['sender_name']) == identity_key(company) for m in messages):
        identity_details['needs_review'] = True
        identity_details['identity_note'] = '; '.join(filter(None, (
            identity_details.get('identity_note'), '회사명이 보낸 사람 이름과 같아 회사 확인 필요')))
    all_subjects = '\n'.join(m['subject'] for m in messages)
    company_names = explicit_company_aliases(company, all_subjects + '\n' + context)
    coffee_context = bool(re.search(COFFEE, all_subjects + '\n' + context, re.I))
    recruitment = bool(re.search(RECRUITMENT + '|' + PROPOSAL + '|' + RECEIPT,
                                 all_subjects + '\n' + context, re.I | re.S))
    relevant = bool(coffee_context or re.search(PROPOSAL, subject + '\n' + context, re.I) or
                    (recruitment and re.search(RECEIPT + '|' + INTERVIEW + '|' + OFFER + '|' + REJECT + '|' + EXPIRED,
                                               all_subjects + '\n' + context, re.I | re.S)) or
                    any(m['sent'] and re.search(APPLY, m['body'], re.I) for m in messages) or
                    any(m['forwarded_only'] and re.search(r'지원|채용|전형|면접', m['subject']) for m in messages))
    if not relevant: return []
    source = 'headhunter_mail' if re.search(r'헤드헌|서치펌|고객사|포지션\s*제안', subject + '\n' + context, re.I) else 'company_mail'
    urls = re.findall(r'https?://[^\s<>"\)]+', context)
    job_urls = [u for u in urls if re.search(r'(?:wanted\.co\.kr/wd/|rememberapp\.co\.kr/job|saramin\.co\.kr/.+rec_idx=|jobkorea\.co\.kr/.+GI_Read/|linkedin\.com/jobs/view/)', u, re.I)]
    result, current, application = [], None, False
    current_coffee_stage = None
    for message_index, m in enumerate(messages):
        text, kind, pattern = m['body'], None, None
        stage = None
        uncertain_result = False
        # Repeated/forwarded JDs can include a generic hiring process even in a
        # reply. Process outlines never establish this person's current stage.
        status_text = decision_text(text)
        if not m['sent'] and re.search(RESULT_SUBJECT + '|' + EXPIRED, m['subject'], re.I):
            status_text = m['subject'] + '\n' + status_text
        negative_text = rejection_text(status_text)
        if m['sent']:
            rules = [('withdrawn', WITHDRAW), ('declined', DECLINE), ('applied', APPLY), ('pending', HOLD)]
        else:
            rules = [('expired', EXPIRED), ('rejected', REJECT), ('hired', HIRED), ('offer', OFFER), ('interview', INTERVIEW), ('applied', RECEIPT)]
        proposal_message = not m['sent'] and current is None and re.search(PROPOSAL + '|' + COFFEE, m['subject'] + '\n' + text, re.I)
        personal_result = re.search(r'지원하신.{0,100}결과|(?:이력서|서류).{0,25}검토(?:한)?\s*결과|탈락\s*사유(?:였|입|가)|(?:요건|기준).{0,20}차이가\s*(?:있다는|있어|있다고)', status_text, re.I | re.S)
        # A reply may retain the original proposal's subject. Its explicit
        # negative result must win, but a new JD describing its future hiring
        # policy is still a proposal.
        if (recruitment and re.search(REJECT, negative_text, re.I | re.S) and
                (re.search(RESULT_SUBJECT, m['subject'], re.I) or not re.search(PROPOSAL, text, re.I))):
            personal_result = True
        if personal_result: proposal_message = False
        if proposal_message:
            # A proposal commonly describes future interviews/rejection policy.
            # These are not evidence that this person has entered the process.
            kind, pattern, rules = 'proposal_unanswered', PROPOSAL, []
        for possible, regex in rules:
            if possible == 'applied' and m['sent'] and re.search(CONDITIONAL_APPLY, status_text, re.I | re.S):
                continue
            decision = negative_text if possible == 'rejected' else expiry_text(status_text) if possible == 'expired' else status_text
            if re.search(regex, decision, re.I | re.S): kind, pattern = possible, regex; break
        if coffee_context and current not in {'interview', 'offer', 'hired', 'rejected', 'expired', 'withdrawn'} and kind not in {'rejected', 'expired', 'hired', 'offer', 'interview', 'declined', 'withdrawn'}:
            stage = coffee_stage(status_text, m['sent'], current, current_coffee_stage)
            if stage:
                kind, pattern = 'coffee_chat', COFFEE if re.search(COFFEE, status_text, re.I) else '.*'
        if not m['sent'] and not kind and current is None and re.search(PROPOSAL, m['subject'] + '\n' + text, re.I):
            kind, pattern = 'proposal_unanswered', PROPOSAL
        if m['sent'] and not kind and current == 'proposal_unanswered':
            kind, pattern = 'pending', '.*'
        if not m['sent'] and not kind and current in ('applied', 'responded'):
            kind, pattern = 'responded', '.*'
        if m['forwarded_only'] and not kind: kind, pattern = 'pending', '.*'
        if kind == 'applied' and not m['sent'] and re.search(r'(?:서류|전형|지원|application).{0,30}(?:결과|결정|result|decision)', m['subject'], re.I):
            if not re.search(r'접수.{0,15}완료|지원이\s*(?:정상적으로\s*)?완료|application\s+(?:received|submitted)', status_text, re.I):
                uncertain_result = True
        if not kind: continue
        if kind == 'declined' and application: kind = 'withdrawn'
        if kind == 'pending' and application: continue
        if kind in ('applied', 'responded', 'interview', 'offer', 'hired', 'rejected', 'expired', 'coffee_chat'): application = True
        current = kind
        unknown_application_role = kind == 'applied' and role == '커피챗'
        event = {'event_id': 'gmail:' + m['id'] + ':' + kind, 'thread_id': tid,
                 'message_id': m['id'], 'event_at': m['at'], 'company': company or '회사 확인 필요',
                 'role': role or re.sub(r'^(?:Re:|Fw:|Fwd:)\s*', '', subject, flags=re.I)[:150],
                 'kind': kind, 'company_aliases': company_names,
                 'evidence_text': ('전달된 메일 본문 (확인 필요): ' if m['forwarded_only'] else '') + evidence(negative_text if kind == 'rejected' else status_text or text, pattern),
                 'mail_url': 'https://mail.google.com/mail/#all/' + tid,
                 'source_name': source, 'job_url': job_urls[0] if len(set(job_urls)) == 1 else '',
                 'needs_review': not bool(company and role) or bool(identity_details.get('needs_review')) or m['forwarded_only'] or uncertain_result or unknown_application_role, 'apply': False,
                 'reason': ('전달받은 메일 — 상태 확인 필요' if m['forwarded_only'] else
                            '커피챗 제안' if kind == 'proposal_unanswered' and re.search(COFFEE, m['subject'] + '\n' + text, re.I) else
                            '제안 메일 미회신' if kind == 'proposal_unanswered' else
                            '커피챗 일정 확정' if kind == 'coffee_chat' and stage == 'scheduled' else
                            '커피챗 수락' if kind == 'coffee_chat' else
                            '검토기간 만료' if kind == 'expired' else
                            '연봉 조건 불일치' if kind in ('declined', 'withdrawn') and re.search(r'연봉|급여|salary|compensation', text, re.I) else
                            '지원철회' if kind == 'withdrawn' else
                            ('지원 서류 전달' if re.search(r'이력서|지원서|서류|resume|cv', text, re.I) else '지원 의사 전달') if kind == 'applied' and m['sent'] else
                            '지원 접수 확인' if kind == 'applied' else
                            '메일에서 확인한 지원 거절' if kind == 'declined' else '메일에서 확인한 진행 상태')}
        if kind == 'coffee_chat':
            event.update(coffee_chat_stage=stage, coffee_chat_note=coffee_note(text, pattern, messages[:message_index]))
            current_coffee_stage = stage
        if identity_details.get('identity_note'):
            event['identity_note'] = identity_details['identity_note']
            event['reason'] += '; ' + identity_details['identity_note']
        if identity_details.get('role_note'):
            event['reason'] += '; ' + identity_details['role_note']
        if unknown_application_role:
            event['reason'] += '; 지원 직무 확인 필요 (커피챗 대화명만 확인됨)'
        if (company and not role and not identity_details.get('needs_review') and not m['forwarded_only']
                and not uncertain_result and not unknown_application_role):
            # The only open question is the role: result notices rarely repeat
            # it. The ingester may link to a unique open application instead.
            event['role_unspecified'] = True
        result.append(event)
    if result: result[-1]['apply'] = True
    return stamp_events(result)
