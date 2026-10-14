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
};
const candidateLabel = (entry: MailReviewCandidate) =>
  `${entry.company} · ${entry.role} · ${candidateStatus[entry.status] || entry.status}`;
const searchText = (value: string) =>
  value.normalize('NFKC').toLocaleLowerCase('ko-KR').replace(/\s+/g, '');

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
  const inputId = useId();
  const candidate = item.candidates.find(
    (entry) => String(entry.tracker_id) === selected,
  );
  const resolve = (action: 'link' | 'dismiss') =>
    onResolve({
      event_id: item.event_id,
      expected_revision: item.revision,
      action,
      ...(action === 'link' && candidate
        ? { tracker_id: candidate.tracker_id }
        : {}),
    });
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
                entry.tracker_id === value.tracker_id
              }
              filter={(entry, query) =>
                searchText(candidateLabel(entry)).includes(searchText(query))
              }
              onValueChange={(entry) =>
                setSelected(entry ? String(entry.tracker_id) : '')
              }
              onInputValueChange={(value, details) => {
                setInputValue(value);
                // Typing is never an exact selection, even after a prior choice.
                if (details.reason === 'input-change') setSelected('');
              }}
            >
              <label htmlFor={inputId}>연결할 지원 기록</label>
              <Combobox.InputGroup className="mail-review-input-group">
                <Search size={16} aria-hidden="true" />
                <Combobox.Input
                  id={inputId}
                  placeholder="회사명·직무로 검색 후 선택"
                />
                <Combobox.Clear aria-label="지원 기록 선택 지우기">
                  <X size={16} aria-hidden="true" />
                </Combobox.Clear>
                <Combobox.Trigger aria-label="지원 기록 목록 열기">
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
                      일치하는 지원 기록이 없습니다. 회사명이나 직무를 바꿔
                      검색해 주세요.
                    </Combobox.Empty>
                    <Combobox.List className="mail-review-options">
                      {(entry: MailReviewCandidate) => (
                        <Combobox.Item
                          key={entry.tracker_id}
                          value={entry}
                          className="mail-review-option"
                        >
                          <div>
                            <strong>{entry.company}</strong>
                            <span>{entry.role}</span>
                            <small>
                              {candidateStatus[entry.status] || entry.status}
                            </small>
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
            연결할 지원 기록을 찾지 못했습니다. 원본 메일을 확인해 주세요.
          </p>
        )}
        <div className="mail-review-buttons">
          <Button
            variant="outline"
            disabled={busy || !candidate}
            onClick={() => resolve('link')}
          >
            {saving && <RefreshCw size={14} className="spin" />}
            지원 기록에 연결
          </Button>
          <Button
            variant="ghost"
            disabled={busy}
            onClick={() => resolve('dismiss')}
          >
            채용 기록 아님
          </Button>
        </div>
      </div>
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
  return (
    <section className="mail-review-panel" aria-label="메일 확인 필요 목록">
      <div className="section-head">
        <h2>확인 필요</h2>
        <p className="mail-review-intro">
          회사·직무와 메일 근거를 확인해 주세요. 선택한 지원 기록에 연결하면
          메일에 따른 상태가 반영됩니다.
        </p>
      </div>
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
        {filtered.map((item) => (
          <ReviewItem
            key={`${item.event_id}:${item.revision}`}
            item={item}
            busy={busy || Boolean(savingId) || loading}
            saving={savingId === item.event_id}
            onResolve={(resolution) => void resolve(resolution)}
          />
        ))}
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
