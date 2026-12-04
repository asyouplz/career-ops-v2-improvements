'use client';
import { useEffect, useId, useRef, useState } from 'react';
import {
  ArrowUpRight,
  Check,
  ChevronDown,
  RefreshCw,
  Search,
  X,
} from 'lucide-react';
import { Combobox } from '@base-ui/react/combobox';
import { Button } from '@/components/ui/button';
import type {
  Api,
  MailReviewCandidate,
  MailReviewItem,
  MailReviewResolution,
} from './dashboard-types';
import { mailEventLabel } from './mail-panel';

const date = (value: string) =>
  Number.isNaN(Date.parse(value))
    ? '날짜 확인 필요'
    : new Intl.DateTimeFormat('ko-KR', {
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        timeZone: 'Asia/Seoul',
      }).format(new Date(value));
const candidateStatus: Record<string, string> = {
  Applied: '지원 완료',
  Responded: '회신 받음',
  Interview: '면접 진행',
  Offer: '오퍼 수신',
  Hired: '입사 확정',
  Rejected: '불합격',
  Discarded: '종료·철회',
  Evaluated: '검토 대기',
  SKIP: '지원 제외',
  Unregistered: '메일에서 확인 · 지원 미등록',
};
const candidateKey = (entry: MailReviewCandidate) =>
  entry.candidate_id ||
  (entry.tracker_id != null ? `tracker:${entry.tracker_id}` : '');
const candidateDescription = (entry: MailReviewCandidate) =>
  entry.kind === 'mail_company'
    ? candidateStatus.Unregistered
    : `기존 지원 기록 · 현재 ${candidateStatus[entry.status] || entry.status}`;
const candidateLabel = (entry: MailReviewCandidate) =>
  `${entry.company} · ${entry.role} · ${candidateDescription(entry)}`;
const searchText = (value: string) =>
  value.normalize('NFKC').toLocaleLowerCase('ko-KR').replace(/\s+/g, '');
const unknownRoleNames = new Set([
  '',
  '직무확인필요',
  '지원직무확인필요',
  '직무미상',
  '미확인',
  'unknown',
  '채용관련메일',
]);
const needsRole = (value: string) =>
  unknownRoleNames.has(searchText(value)) || /확인필요|미확인/.test(searchText(value));
const koreaToday = () => {
  const parts = new Intl.DateTimeFormat('en', {
    timeZone: 'Asia/Seoul',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).formatToParts(new Date());
  return ['year', 'month', 'day']
    .map((type) => parts.find((part) => part.type === type)?.value || '')
    .join('-');
};
const unknownCompanyNames = new Set([
  '',
  '회사',
  '회사확인필요',
  '회사명확인필요',
  '기업확인필요',
  '기업명확인필요',
  '확인필요',
  '미확인',
  '미확인회사',
  '미확인기업',
  '회사미상',
  '기업미상',
  '미상',
  '미공개',
  '비공개',
  'unknown',
]);
type ReviewCompanyGroup = {
  key: string;
  company: string;
  items: MailReviewItem[];
};
const eventTime = (item: MailReviewItem) => Date.parse(item.event_at) || 0;
const groupByCompany = (items: MailReviewItem[]) => {
  const groups = new Map<string, ReviewCompanyGroup>();
  for (const item of items) {
    const name = searchText(item.company || '');
    // A generic label does not establish that two mails concern one company.
    const key =
      unknownCompanyNames.has(name) || /채용회사미(?:공개|확인)/.test(name)
        ? `event:${item.event_id}`
        : `company:${name}`;
    const group = groups.get(key);
    if (group) group.items.push(item);
    else
      groups.set(key, {
        key,
        company: item.company.trim() || '회사 확인 필요',
        items: [item],
      });
  }
  for (const group of groups.values())
    group.items.sort((left, right) => eventTime(right) - eventTime(left));
  return [...groups.values()].sort(
    (left, right) => eventTime(right.items[0]) - eventTime(left.items[0]),
  );
};

function ReviewItem({
  item,
  busy,
  saving,
  onResolve,
}: {
  item: MailReviewItem;
  busy: boolean;
  saving: boolean;
  onResolve: (resolution: MailReviewResolution) => void;
}) {
  // Always require the user to select an exact record, including a sole candidate.
  const [selected, setSelected] = useState('');
  const [inputValue, setInputValue] = useState('');
  const [registrationRole, setRegistrationRole] = useState('');
  const [applicationDate, setApplicationDate] = useState(koreaToday);
  const inputId = useId();
  const candidate = selected
    ? item.candidates.find((entry) => candidateKey(entry) === selected)
    : undefined;
  const isMailCompany = candidate?.kind === 'mail_company';
  const today = koreaToday();
  const canRegister = Boolean(
    isMailCompany &&
    candidate?.candidate_id &&
    !needsRole(registrationRole) &&
    /^\d{4}-\d{2}-\d{2}$/.test(applicationDate) &&
    applicationDate <= today,
  );
  const selectCandidate = (entry: MailReviewCandidate | null) => {
    setSelected(entry ? candidateKey(entry) : '');
    setRegistrationRole(
      entry?.kind === 'mail_company' &&
        !needsRole(entry.role)
        ? entry.role.trim()
        : '',
    );
    setApplicationDate(koreaToday());
  };
  const resolve = (action: 'link' | 'dismiss' | 'register') => {
    if (busy) return;
    const base = {
      event_id: item.event_id,
      expected_revision: item.revision,
    };
    if (action === 'dismiss') onResolve({ ...base, action });
    else if (action === 'register') {
      if (!canRegister || !candidate) return;
      onResolve({
        ...base,
        action,
        candidate_id: candidate.candidate_id,
        role: registrationRole.trim(),
        application_date: applicationDate,
      });
    } else if (candidate?.tracker_id != null && !isMailCompany)
      onResolve({ ...base, action, tracker_id: candidate.tracker_id });
  };
  return (
    <article className="mail-review-card" aria-busy={saving}>
      <div className="mail-review-heading">
        <div className="job-main">
          <span className="company">{item.company || '회사 확인 필요'}</span>
          <h3 className="job-title">{item.role || '직무 확인 필요'}</h3>
        </div>
        <span className="review-badge">
          {mailEventLabel(item.kind, item.coffee_chat_stage)}
        </span>
      </div>
      <div className="mail-review-meta">
        <time dateTime={item.event_at}>{date(item.event_at)}</time>
        {item.mail_url && /^https?:\/\//i.test(item.mail_url) && (
          <a href={item.mail_url} target="_blank" rel="noopener noreferrer">
            원본 메일 <ArrowUpRight size={14} aria-hidden="true" />
          </a>
        )}
      </div>
      {item.reason && <p className="mail-review-reason">{item.reason}</p>}
      {item.evidence && <blockquote>{item.evidence}</blockquote>}
      <div className="mail-review-actions">
        {item.candidates.length > 0 ? (
          <div className="mail-review-select">
            <Combobox.Root
              items={item.candidates}
              value={candidate || null}
              inputValue={inputValue}
              disabled={busy}
              itemToStringLabel={candidateLabel}
              isItemEqualToValue={(entry, value) =>
                candidateKey(entry) === candidateKey(value)
              }
              filter={(entry, query) =>
                searchText(candidateLabel(entry)).includes(searchText(query))
              }
              onValueChange={selectCandidate}
              onInputValueChange={(value, details) => {
                setInputValue(value);
                // Typing is never an exact selection, even after a prior choice.
                if (details.reason === 'input-change') setSelected('');
              }}
            >
              <label htmlFor={inputId}>연결할 회사·지원 기록</label>
              <Combobox.InputGroup className="mail-review-input-group">
                <Search size={16} aria-hidden="true" />
                <Combobox.Input
                  id={inputId}
                  placeholder="회사명·직무로 검색 후 선택"
                />
                <Combobox.Clear aria-label="회사·지원 기록 선택 지우기">
                  <X size={16} aria-hidden="true" />
                </Combobox.Clear>
                <Combobox.Trigger aria-label="회사·지원 기록 목록 열기">
                  <ChevronDown size={16} aria-hidden="true" />
                </Combobox.Trigger>
              </Combobox.InputGroup>
              <Combobox.Portal>
                <Combobox.Positioner
                  className="mail-review-positioner"
                  sideOffset={6}
                >
                  <Combobox.Popup className="mail-review-popup">
                    <Combobox.Empty className="mail-review-search-empty">
                      일치하는 회사·지원 기록이 없습니다. 회사명이나 직무를 바꿔
                      검색해 주세요.
                    </Combobox.Empty>
                    <Combobox.List className="mail-review-options">
                      {(entry: MailReviewCandidate) => (
                        <Combobox.Item
                          key={candidateKey(entry)}
                          value={entry}
                          className="mail-review-option"
                        >
                          <div>
                            <strong>{entry.company}</strong>
                            <span>{entry.role}</span>
                            <small>{candidateDescription(entry)}</small>
                          </div>
                          <Combobox.ItemIndicator>
                            <Check size={16} aria-hidden="true" />
                          </Combobox.ItemIndicator>
                        </Combobox.Item>
                      )}
                    </Combobox.List>
                  </Combobox.Popup>
                </Combobox.Positioner>
              </Combobox.Portal>
            </Combobox.Root>
          </div>
        ) : (
          <p className="mail-review-no-candidate">
            연결할 회사·지원 기록을 찾지 못했습니다. 원본 메일을 확인해 주세요.
          </p>
        )}
        {isMailCompany && candidate && (
          <div className="mail-review-registration">
            <p className="mail-review-selection-status">
              {candidate.company} · {candidateStatus.Unregistered}
            </p>
            <p id={`${inputId}-registration-help`} className="mail-review-help">
              회사 언급만으로 지원 상태를 확정하지 않습니다. 실제 지원한 직무와
              날짜를 확인한 뒤 등록해 주세요.
            </p>
            <div className="mail-review-registration-fields">
              <label>
                <span>실제 지원한 직무</span>
                <input
                  type="text"
                  value={registrationRole}
                  onChange={(event) => setRegistrationRole(event.target.value)}
                  placeholder="지원한 직무를 입력하세요"
                  maxLength={400}
                  disabled={busy}
                  required
                  aria-describedby={`${inputId}-registration-help`}
                />
              </label>
              <label>
                <span>지원일</span>
                <input
                  type="date"
                  value={applicationDate}
                  onChange={(event) => setApplicationDate(event.target.value)}
                  max={today}
                  disabled={busy}
                  required
                  aria-describedby={`${inputId}-registration-help`}
                />
              </label>
            </div>
          </div>
        )}
        <div className="mail-review-buttons">
          {isMailCompany ? (
            <Button
              variant="outline"
              disabled={busy || !canRegister}
              onClick={() => resolve('register')}
            >
              {saving && <RefreshCw size={14} className="spin" />}
              지원 완료로 등록하고 연결
            </Button>
          ) : (
            <Button
              variant="outline"
              disabled={busy || candidate?.tracker_id == null}
              onClick={() => resolve('link')}
            >
              {saving && <RefreshCw size={14} className="spin" />}
              지원 기록에 연결
            </Button>
          )}
          <Button
            variant="ghost"
            disabled={busy}
            onClick={() => resolve('dismiss')}
          >
            채용 기록 아님
          </Button>
        </div>
      </div>
      {candidate && !isMailCompany && (
        <p className="mail-review-selection-status">
          {candidate.company} · {candidate.role} · 현재 상태:{' '}
          {candidateStatus[candidate.status] || candidate.status}
        </p>
      )}
      <p className="mail-review-reason">
        {isMailCompany
          ? '등록 버튼을 누르면 지원 완료 기록을 만들고 이 메일을 근거로 연결합니다. 메일에 적힌 전형 결과로 새 기록의 상태를 바꾸지는 않습니다.'
          : '기존 지원 기록에 직접 연결하면 메일의 분류에 따라 지원 상태도 반영됩니다. 연결 전에 원문과 분류를 확인해 주세요.'}
      </p>
    </article>
  );
}

export function MailReviewPanel({
  api,
  query,
  revision,
  busy,
  onResolve,
}: {
  api: Api;
  query: string;
  revision?: string;
  busy: boolean;
  onResolve: (resolution: MailReviewResolution) => Promise<void>;
}) {
  const [items, setItems] = useState<MailReviewItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [resolutionError, setResolutionError] = useState('');
  const [savingId, setSavingId] = useState<string | null>(null);
  const [generation, setGeneration] = useState(0);
  const requestVersion = useRef(0);
  const resolving = useRef(false);
  useEffect(() => {
    let alive = true;
    const version = ++requestVersion.current;
    queueMicrotask(() => {
      if (alive) {
        setLoading(true);
        setError('');
      }
    });
    api('/api/mail-review')
      .then((result) => {
        if (alive && version === requestVersion.current)
          setItems((result.items || []) as MailReviewItem[]);
      })
      .catch((cause) => {
        if (alive && version === requestVersion.current)
          setError((cause as Error).message);
      })
      .finally(() => {
        if (alive && version === requestVersion.current) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [api, revision, generation]);
  const resolve = async (resolution: MailReviewResolution) => {
    if (resolving.current || busy) return;
    resolving.current = true;
    requestVersion.current += 1;
    setSavingId(resolution.event_id);
    setResolutionError('');
    try {
      await onResolve(resolution);
      setItems((current) =>
        current.filter((item) => item.event_id !== resolution.event_id),
      );
    } catch (cause) {
      setResolutionError((cause as Error).message);
    } finally {
      resolving.current = false;
      setSavingId(null);
      setLoading(true);
      setGeneration((value) => value + 1);
    }
  };
  const filtered = items.filter((item) =>
    `${item.company} ${item.role}`
      .toLocaleLowerCase()
      .includes(query.toLocaleLowerCase()),
  );
  const groups = groupByCompany(filtered);
  return (
    <section className="mail-review-panel" aria-label="메일 확인 필요 목록">
      <div className="section-head">
        <h2>확인 필요</h2>
        <p className="mail-review-intro">
          연결과 판단이 남은 메일을 회사별로 모았습니다. 항목을 열어 원문과 지원
          기록을 확인한 뒤 판단해 주세요. 이 목록만으로 지원 여부나 전형 결과를
          확정하지 않습니다.
        </p>
      </div>
      <p className="mail-review-candidate-guide">
        선택 목록에는 기존 지원 기록과 메일에서 확인한 회사가 함께 표시됩니다.
        지원 미등록 회사는 실제 지원한 직무와 날짜를 확인한 뒤 지원 완료로
        등록할 수 있습니다.
      </p>
      {(error || resolutionError) && (
        <div className="alert error-alert" role="alert">
          <span>{resolutionError || error}</span>
          <Button
            variant="ghost"
            disabled={loading || busy}
            onClick={() => {
              setResolutionError('');
              setGeneration((value) => value + 1);
            }}
          >
            다시 불러오기
          </Button>
        </div>
      )}
      {loading && (
        <output className="mail-review-loading">
          <RefreshCw size={16} className="spin" /> 확인할 메일을 불러오고
          있습니다.
        </output>
      )}
      <div className="mail-review-list">
        {groups.map((group) => {
          const roles = [
            ...new Set(
              group.items.map((item) => item.role.trim() || '직무 확인 필요'),
            ),
          ];
          const latest = group.items[0];
          return (
            <details className="mail-review-company" key={group.key}>
              <summary className="mail-review-company-summary">
                <span className="mail-review-company-main">
                  <strong>{group.company}</strong>
                  <span className="mail-review-company-roles">
                    {roles.slice(0, 2).join(' · ')}
                    {roles.length > 2 && ` 외 ${roles.length - 2}개 직무`}
                  </span>
                </span>
                <span className="mail-review-company-meta">
                  <span>확인할 메일 {group.items.length}건</span>
                  <span>
                    최근{' '}
                    <time dateTime={latest.event_at}>
                      {date(latest.event_at)}
                    </time>
                  </span>
                </span>
                <ChevronDown size={18} aria-hidden="true" />
              </summary>
              <div className="mail-review-company-items">
                {group.items.map((item) => (
                  <ReviewItem
                    key={`${item.event_id}:${item.revision}`}
                    item={item}
                    busy={busy || Boolean(savingId) || loading}
                    saving={savingId === item.event_id}
                    onResolve={(resolution) => void resolve(resolution)}
                  />
                ))}
              </div>
            </details>
          );
        })}
      </div>
      {!loading && !error && !resolutionError && !filtered.length && (
        <div className="empty">
          <Check size={26} />
          <p>
            {query
              ? '검색과 일치하는 확인 항목이 없습니다'
              : '확인이 필요한 메일이 없습니다'}
          </p>
          <span>
            {query
              ? '회사명이나 직무를 바꿔 검색해 주세요.'
              : '새로운 확인 항목이 생기면 이곳에 표시됩니다.'}
          </span>
        </div>
      )}
    </section>
  );
}
