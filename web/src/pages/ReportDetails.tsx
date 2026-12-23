import { useRef, useState } from 'react';
import { refreshDashboard, useAutoRefresh } from '../hooks/useAutoRefresh';
import { motion } from 'framer-motion';
import {
  AlertTriangle,
  Archive,
  ArrowLeft,
  ArrowRight,
  ChevronLeft,
  ChevronRight,
  ClipboardCheck,
  FileText,
  Fingerprint,
  Lock,
  MessageSquare,
  Scale,
  Users
} from 'lucide-react';
import { Complaint } from '../types/complaint';
import { CommitteeChallenge } from '../types/committee';
import { ApiService } from '../services/api';
import { useAuth } from '../hooks/useAuth';
import { SeverityBadge } from '../components/ui/SeverityBadge';
import { StatusBadge } from '../components/ui/StatusBadge';
import { Section } from '../components/ui/Section';
import { Notice } from '../components/ui/Notice';
import { Skeleton, SkeletonRows } from '../components/ui/Skeleton';
import { Avatar } from '../components/ui/Avatar';
import { EvidenceIntegrityPanel } from '../components/complaints/EvidenceIntegrityPanel';
import { WitnessQuorumPanel } from '../components/investigation/WitnessQuorumPanel';
import { InvestigationInbox } from '../components/investigation/InvestigationInbox';
import { ShareIncidentDetailsCard } from '../components/investigation/ShareIncidentDetailsCard';
import { CaseOutcomePanel, RelatedCasesPanel } from '../components/case/CaseActionsPanel';
import { HrInvestigationTimeline } from '../components/investigation/HrInvestigationTimeline';
import { ChallengeReviewPanel } from '../components/committee/ChallengeReviewPanel';
import { AccessDeniedBanner } from '../components/ui/AccessDeniedBanner';
import { NavPage } from '../components/layout/nav';
import { DEMO_USERS } from '../types/auth';
import { staffName } from '../lib/people';
import { categoryLabel, formatDateTime, shortHash } from '../lib/format';

interface ReportDetailsProps {
  complaintId: string;
  onBack: () => void;
  onNavigate: (page: NavPage, caseId?: string) => void;
}

type CaseStudioPanel = 'report' | 'evidence' | 'committee' | 'witnesses' | 'investigation' | 'resolution';

export function ReportDetails({ complaintId, onBack, onNavigate }: ReportDetailsProps) {
  const { currentUser } = useAuth();
  const [complaint, setComplaint] = useState<Complaint | null>(null);
  const [challenge, setChallenge] = useState<CommitteeChallenge | null>(null);
  const [panelSelection, setPanelSelection] = useState<{ complaintId: string; panel: CaseStudioPanel }>({ complaintId, panel: 'report' });
  const activePanel = panelSelection.complaintId === complaintId ? panelSelection.panel : 'report';
  const setActivePanel = (panel: CaseStudioPanel) => setPanelSelection({ complaintId, panel });
  const [accessError, setAccessError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const accessDenied = useRef(false);
  const fetchCase = async (silent = false, isCurrent: () => boolean = () => true) => {
    if (silent && accessDenied.current) return;
    if (!silent) {
      accessDenied.current = false;
      setLoading(true);
      setAccessError(null);
      setComplaint(null);
      setChallenge(null);
    }
    if (!complaintId) {
      setLoading(false);
      return;
    }
    const res = await ApiService.getReport(complaintId);
    if (!isCurrent()) return;
    if (res.success && res.data) {
      setComplaint(res.data);
      setAccessError(null);
      const ch = await ApiService.getChallenges();
      if (!isCurrent()) return;
      setChallenge(
        ch.data?.find((c) => c.complaintId === complaintId && c.status === 'pending_independent_review') ?? null
      );
    } else {
      accessDenied.current = res.status === 401 || res.status === 403;
      setComplaint(null);
      setChallenge(null);
      setAccessError(res.error || `You are not authorised to view case ${complaintId}.`);
    }
    if (!silent) setLoading(false);
  };

  useAutoRefresh((isCurrent, initial) => fetchCase(!initial, isCurrent), [complaintId, currentUser.id]);

  const back = (
    <button className="btn btn-ghost btn-sm -ml-2" onClick={onBack}>
      <ArrowLeft />
      Complaints queue
    </button>
  );

  if (!complaintId) {
    return (
      <div className="space-y-4">
        {back}
        <Notice tone="neutral">No case selected. Open one from the complaints queue.</Notice>
      </div>
    );
  }

  if (loading && !complaint) {
    return (
      <div className="space-y-5">
        {back}
        <div className="card card-pad space-y-4" role="status" aria-label="Loading case">
          <Skeleton className="h-4 w-32" />
          <Skeleton className="h-7 w-2/3" />
          <Skeleton className="h-2.5 w-full" />
        </div>
        <div className="grid grid-cols-1 gap-5 lg:grid-cols-12">
          <div className="card card-pad lg:col-span-8"><SkeletonRows rows={5} /></div>
          <div className="card card-pad lg:col-span-4"><SkeletonRows rows={3} /></div>
        </div>
      </div>
    );
  }

  if (accessError) {
    return <AccessDeniedBanner caseId={complaintId} errorMessage={accessError} onBack={onBack} onRetry={() => void fetchCase()} />;
  }

  if (!complaint) return null;

  const revokedHere = complaint.revokedMemberIds;
  const proofIsVerified = !ApiService.isForceMock() && complaint.membershipVerification === 'verified';
  const panels: Array<{ id: CaseStudioPanel; label: string; description: string; icon: typeof FileText }> = [
    { id: 'report', label: 'Report', description: 'Narrative, severity signals, related cases and anonymity proof.', icon: FileText },
    { id: 'evidence', label: 'Evidence', description: 'Vault attachments, hashes, viewing and verification.', icon: Archive },
    { id: 'committee', label: 'Committee', description: 'Assigned members, investigator and challenge review.', icon: Scale },
    { id: 'witnesses', label: 'Witnesses', description: 'Quorum metrics, invitations and participation.', icon: Users },
    { id: 'investigation', label: 'Investigation', description: 'Incident details, secure communications and audit timeline.', icon: MessageSquare },
    { id: 'resolution', label: 'Resolution', description: 'Outcome, findings, reform actions and legal export.', icon: ClipboardCheck }
  ];

  return (
    <div className="case-studio mx-auto max-w-[1120px] space-y-4">
      {back}

      <header className="card card-pad sticky top-[4.5rem] z-20 space-y-3 bg-white/95 shadow-[var(--shadow-card)] backdrop-blur-md lg:top-4" aria-labelledby="case-title">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <span className="case-id rounded-lg bg-brand-50 px-2 py-1 text-brand-700">{complaint.id}</span>
              <span className="font-mono text-xs text-muted" title="Case-specific reporter token; not linkable to a person">
                Reporter {complaint.anonymousToken}
              </span>
            </div>
            <h1 id="case-title" className="mt-2 text-xl font-bold tracking-tight text-ink text-balance sm:text-2xl">
              {complaint.title}
            </h1>
            <p className="mt-1 text-sm text-muted">
              {categoryLabel(complaint.category, complaint.categoryLabel)} · filed {formatDateTime(complaint.submittedAt)} · {complaint.departmentScope}
            </p>
          </div>
          <div className="flex shrink-0 flex-wrap gap-1.5 sm:justify-end">
            <SeverityBadge severity={complaint.severity} />
            <span data-case-status={complaint.status} aria-label="Actual case status">
              <StatusBadge status={complaint.status} />
            </span>
          </div>
        </div>

        <div className="flex items-start gap-2.5 rounded-xl bg-[#f4f0fb] px-3.5 py-2.5">
          <ClipboardCheck className="mt-0.5 h-4 w-4 shrink-0 text-brand-700" />
          <p className="text-[0.8125rem] leading-relaxed text-ink-soft">
            <span className="font-semibold text-ink">Next required action: </span>
            {complaint.requiredNextAction}
          </p>
        </div>

        {complaint.status === 'under_challenge' && (
          <div role="status" className="flex flex-col gap-2 rounded-xl border border-amber-200 bg-amber-50 px-3.5 py-2.5 sm:flex-row sm:items-center sm:justify-between">
            <p className="flex items-start gap-2 text-[0.8125rem] leading-relaxed text-amber-900">
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-700" />
              <span>
                <span className="font-semibold">Committee challenge pending. </span>
                {challenge
                  ? `The reporter challenged ${challenge.challengedMemberName}. An independent reviewer must decide before findings proceed.`
                  : 'An independent reviewer must decide before findings proceed.'}
              </span>
            </p>
            <button type="button" className="btn btn-secondary btn-sm shrink-0" onClick={() => setActivePanel('committee')}>
              Review challenge
              <ArrowRight />
            </button>
          </div>
        )}
      </header>

      <section className="card card-pad" aria-labelledby="case-workspace-title">
        <div className="mb-4">
          <h2 id="case-workspace-title" className="text-sm font-bold text-ink">Case workspace</h2>
          <p className="mt-1 text-xs text-muted">Choose a section. Navigation does not change the case status.</p>
        </div>
        <div className="relative">
          <div aria-hidden="true" className="pointer-events-none absolute left-[8.33%] right-[8.33%] top-4 hidden h-px bg-[#d8d1e8] sm:block" />
          <ol className="relative grid grid-cols-3 gap-x-1 gap-y-4 sm:grid-cols-6 sm:gap-y-0">
            {panels.map((panel, index) => {
              const selected = activePanel === panel.id;
              return (
                <li key={panel.id} className="min-w-0">
                  <button
                    type="button"
                    data-case-step={panel.id}
                    aria-current={selected ? 'step' : undefined}
                    aria-controls={`${complaint.id}-${panel.id}-section`}
                    onClick={() => setActivePanel(panel.id)}
                    className={`flex min-h-[4.75rem] w-full flex-col items-center justify-start gap-1.5 rounded-xl px-1 py-1 text-center transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-500 ${
                      selected ? 'text-brand-700' : 'text-muted hover:text-ink'
                    }`}
                  >
                    <span className={`relative z-10 flex h-8 w-8 items-center justify-center rounded-full text-xs font-bold ring-4 ring-white transition-colors ${
                      selected ? 'bg-brand-600 text-white shadow-[0_3px_9px_-3px_rgb(79_51_184/0.75)]' : 'bg-[#f0ecf7] text-[#786c92]'
                    }`}>
                      {String(index + 1).padStart(2, '0')}
                    </span>
                    <span className="max-w-full text-xs font-semibold leading-tight sm:text-[0.8125rem]">{panel.label}</span>
                    <span className="sr-only">{panel.description}</span>
                  </button>
                </li>
              );
            })}
          </ol>
        </div>
      </section>

      <div className="space-y-4">
        {panels.map((panel, index) => {
          const Icon = panel.icon;
          const selected = activePanel === panel.id;
          return (
            <motion.section
              key={`${complaint.id}-${panel.id}`}
              id={`${complaint.id}-${panel.id}-section`}
              data-case-section={panel.id}
              aria-labelledby={`${complaint.id}-${panel.id}-heading`}
              aria-hidden={!selected}
              hidden={!selected}
              initial={false}
              animate={{ opacity: selected ? 1 : 0, y: selected ? 0 : 6 }}
              transition={{ duration: 0.18, ease: 'easeOut' }}
            >
              <div className="mb-3 flex items-center justify-between gap-3">
                <div className="flex min-w-0 items-center gap-2.5">
                  <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-[#eee8fa] text-brand-700">
                    <Icon className="h-[18px] w-[18px]" />
                  </span>
                  <div className="min-w-0">
                    <h2 id={`${complaint.id}-${panel.id}-heading`} className="text-base font-bold text-ink">{panel.label}</h2>
                    <p className="truncate text-xs text-muted">{panel.description}</p>
                  </div>
                </div>
                <span className="shrink-0 text-xs font-medium text-muted">Section {index + 1} of {panels.length}</span>
              </div>

              {panel.id === 'report' && (
                <div className="space-y-4">
                  <Section icon={<FileText />} title="Complaint narrative" description="The reporter's own words, as submitted.">
                    <p className="max-w-[72ch] whitespace-pre-wrap text-sm leading-relaxed text-ink">{complaint.summary}</p>
                    {((complaint.severitySignals?.length ?? 0) > 0 || (complaint.integrityFlags?.length ?? 0) > 0) && (
                      <div className="mt-5 grid gap-4 border-t border-line pt-4 sm:grid-cols-2">
                        {(complaint.severitySignals?.length ?? 0) > 0 && (
                          <div>
                            <h3 className="text-xs font-semibold text-ink-soft">Severity signals</h3>
                            <ul className="mt-2 flex flex-wrap gap-1.5">
                              {complaint.severitySignals!.map((signal) => <li key={signal} className="chip bg-sunken text-ink-soft">{signal}</li>)}
                            </ul>
                          </div>
                        )}
                        {(complaint.integrityFlags?.length ?? 0) > 0 && (
                          <div>
                            <h3 className="text-xs font-semibold text-ink-soft">Integrity flags</h3>
                            <ul className="mt-2 flex flex-wrap gap-1.5">
                              {complaint.integrityFlags!.map((flag) => <li key={flag} className="chip bg-warn-50 text-warn-700">{flag.replace(/_/g, ' ')}</li>)}
                            </ul>
                          </div>
                        )}
                        <p className="text-xs text-muted sm:col-span-2">Automated cues for human review, not conclusions.</p>
                      </div>
                    )}
                  </Section>

                  <RelatedCasesPanel complaintId={complaint.id} onOpenCase={(id) => onNavigate('report_details', id)} />

                  <Section icon={<Fingerprint />} title="Anonymity proof">
                    <p className="mb-3 text-sm font-semibold text-ink" role="status">
                      {ApiService.isForceMock() || complaint.membershipVerification === 'offline_demo'
                        ? 'Demo · Membership proof not verified'
                        : complaint.membershipVerification === 'verified'
                          ? 'Verified anonymity · Employee membership confirmed at submission'
                          : 'Employee membership unverified'}
                    </p>
                    <dl className="grid gap-3 text-xs sm:grid-cols-2">
                      <div>
                        <dt className="text-muted">Report nullifier</dt>
                        <dd className="mt-0.5 truncate font-mono text-ink" title={complaint.zkpNullifierHash}>
                          {shortHash(complaint.zkpNullifierHash, 14, 8) || '—'}
                        </dd>
                      </div>
                      <div>
                        <dt className="text-muted">Proof transaction</dt>
                        <dd className="mt-0.5 truncate font-mono text-ink" title={complaint.blockchainSealTx}>
                          {proofIsVerified ? shortHash(complaint.blockchainSealTx, 14, 8) : '—'}
                        </dd>
                      </div>
                    </dl>
                    <p className="mt-3 text-xs text-muted">
                      The nullifier prevents duplicate reports without revealing who filed this one.
                    </p>
                  </Section>
                </div>
              )}

              {panel.id === 'evidence' && (
                <EvidenceIntegrityPanel evidence={complaint.evidence} complaintId={complaint.id} />
              )}

              {panel.id === 'committee' && (
                <div className="space-y-4">
                  <Section
                    title="Assigned committee"
                    action={<button className="btn btn-secondary btn-sm" onClick={() => onNavigate('committee')}>Manage committee</button>}
                  >
                    {complaint.committeeMemberIds.length === 0 && revokedHere.length === 0 ? (
                      <p className="text-[0.8125rem] text-muted">No committee seated yet.</p>
                    ) : (
                      <ul className="space-y-2.5">
                        {complaint.committeeMemberIds.map((id) => {
                          const user = DEMO_USERS.find((item) => item.id === id);
                          return (
                            <li key={id} className="flex items-center gap-3">
                              <Avatar src={user?.avatar} name={staffName(id)} size={32} />
                              <div className="min-w-0">
                                <p className="truncate text-[0.8125rem] font-semibold text-ink">{staffName(id)}</p>
                                <p className="truncate text-xs text-muted">{user?.title ?? 'Committee member'}</p>
                              </div>
                            </li>
                          );
                        })}
                        {revokedHere.map((id) => (
                          <li key={`rev-${id}`} className="flex items-center gap-3 opacity-80">
                            <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-danger-50 text-danger-600">
                              <Lock className="h-4 w-4" />
                            </span>
                            <div className="min-w-0">
                              <p className="truncate text-[0.8125rem] font-semibold text-ink line-through decoration-danger-500/60">{staffName(id)}</p>
                              <p className="text-xs text-danger-700">Removed by upheld challenge</p>
                            </div>
                          </li>
                        ))}
                      </ul>
                    )}
                    {complaint.assignedInvestigatorId && (
                      <p className="mt-4 border-t border-line pt-3 text-xs text-muted">
                        Investigator: <span className="font-semibold text-ink">{staffName(complaint.assignedInvestigatorId)}</span>
                      </p>
                    )}
                  </Section>

                  {challenge ? (
                    <ChallengeReviewPanel challenge={challenge} onDecisionApplied={() => void fetchCase()} />
                  ) : complaint.status === 'under_challenge' ? (
                    <Notice
                      tone="warning"
                      title="Challenge review pending"
                      action={<button className="btn btn-secondary btn-sm" onClick={() => onNavigate('committee')}>Open committee management</button>}
                    >
                      Challenge review details were not returned for this case.
                    </Notice>
                  ) : null}
                </div>
              )}

              {panel.id === 'witnesses' && (
                <WitnessQuorumPanel complaintId={complaint.id} includeShareIncidentDetails={false} />
              )}

              {panel.id === 'investigation' && (
                <div className="space-y-4">
                  <ShareIncidentDetailsCard complaintId={complaint.id} onSubmitted={() => refreshDashboard()} />
                  <InvestigationInbox complaintId={complaint.id} />
                  <HrInvestigationTimeline complaint={complaint} />
                </div>
              )}

              {panel.id === 'resolution' && (
                <CaseOutcomePanel complaint={complaint} onChanged={fetchCase} />
              )}
            </motion.section>
          );
        })}
      </div>

      <nav className="card flex items-center justify-between gap-3 px-4 py-3 sm:px-5" aria-label="Case section navigation">
        <button
          type="button"
          data-case-previous
          className="btn btn-secondary btn-sm"
          onClick={() => setActivePanel(panels[Math.max(0, panels.findIndex((panel) => panel.id === activePanel) - 1)].id)}
          disabled={activePanel === panels[0].id}
        >
          <ChevronLeft />
          Previous
        </button>
        <span className="hidden text-xs text-muted sm:inline">
          {String(panels.findIndex((panel) => panel.id === activePanel) + 1).padStart(2, '0')} / {String(panels.length).padStart(2, '0')}
        </span>
        <button
          type="button"
          data-case-next
          className="btn btn-primary btn-sm"
          onClick={() => setActivePanel(panels[Math.min(panels.length - 1, panels.findIndex((panel) => panel.id === activePanel) + 1)].id)}
          disabled={activePanel === panels[panels.length - 1].id}
        >
          Next
          <ChevronRight />
        </button>
      </nav>
    </div>
  );
}
