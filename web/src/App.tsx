import { useState, useEffect, useMemo, useRef } from 'react';
import { useAutoRefresh } from './hooks/useAutoRefresh';
import { AuthProvider, useAuth, useAuthState } from './hooks/useAuth';
import { DashboardLayout } from './components/layout/DashboardLayout';
import { NavPage, pageFromHash, hashFor } from './components/layout/nav';
import { ApiService } from './services/api';
import { Complaint } from './types/complaint';
import { StaffSignIn } from './pages/StaffSignIn';

// Active Pages
import { Dashboard } from './pages/Dashboard';
import { Reports } from './pages/Reports';
import { ReportDetails } from './pages/ReportDetails';
import { CommitteeManagement } from './pages/CommitteeManagement';
import { WitnessQuorumPage } from './pages/WitnessQuorumPage';
import { InvestigationInboxPage } from './pages/InvestigationInboxPage';
import { RepeatAllegations } from './pages/RepeatAllegations';

function AppContent() {
  const { currentUser } = useAuth();
  // The hash carries the page (and case id) so a refresh or shared link reopens the same view.
  const initial = pageFromHash(window.location.hash);
  const allowedPages = useMemo(() => currentUser.allowed_pages ?? [], [currentUser.allowed_pages]);
  const initialPage = allowedPages.includes(initial.page) ? initial.page : (currentUser.dashboard as NavPage);
  const [currentPage, setCurrentPage] = useState<NavPage>(initialPage);
  const [selectedCaseId, setSelectedCaseId] = useState<string>(
    initialPage === initial.page ? initial.caseId ?? '' : ''
  );

  const firstSync = useRef(true);
  useEffect(() => {
    const target = hashFor(currentPage, selectedCaseId);
    if (window.location.hash !== target) {
      // Normalise the landing URL in place; later moves get their own history entry for Back.
      window.history[firstSync.current ? 'replaceState' : 'pushState'](null, '', target);
    }
    firstSync.current = false;
  }, [currentPage, selectedCaseId, allowedPages, currentUser.dashboard]);

  useEffect(() => {
    const onPop = () => {
      const next = pageFromHash(window.location.hash);
      const permitted = allowedPages.includes(next.page);
      setCurrentPage(permitted ? next.page : currentUser.dashboard as NavPage);
      setSelectedCaseId(permitted ? next.caseId ?? '' : '');
    };
    window.addEventListener('popstate', onPop);
    return () => window.removeEventListener('popstate', onPop);
  }, [allowedPages, currentUser.dashboard]);

  // Start on the newest case this user can access (live ids replace the mock's INC-892).
  useAutoRefresh(async (isCurrent) => {
    const res = await ApiService.getReports();
    if (!isCurrent()) return;
    const list = res.success ? res.data ?? [] : [];
    setSelectedCaseId(cur => list.some(report => report.id === cur) ? cur : list[0]?.id ?? '');
  }, [currentUser.id]);
  const [pendingChallengesCount, setPendingChallengesCount] = useState(0);
  // Pending-challenge badge: refreshed on a timer and whenever the page changes.
  useAutoRefresh(async (isCurrent) => {
    const res = await ApiService.getChallenges();
    if (isCurrent()) setPendingChallengesCount(res.success ? (res.data ?? []).filter(c => c.status === 'pending_independent_review').length : 0);
  }, [currentUser.id, currentPage]);

  const handleNavigate = (page: NavPage, caseId?: string) => {
    if (!allowedPages.includes(page)) {
      setCurrentPage(currentUser.dashboard as NavPage);
      setSelectedCaseId('');
      return;
    }
    if (caseId) setSelectedCaseId(caseId);
    setCurrentPage(page);
    window.scrollTo({ top: 0, behavior: 'smooth' });
  };

  const renderPage = () => {
    switch (currentPage) {
      case 'dashboard':
        return <Dashboard onNavigate={handleNavigate} />;
      case 'reports':
        return (
          <Reports
            onSelectComplaint={(complaint: Complaint) => {
              setSelectedCaseId(complaint.id);
              setCurrentPage('report_details');
            }}
          />
        );
      case 'report_details':
        return (
          <ReportDetails
            complaintId={selectedCaseId}
            onBack={() => setCurrentPage('reports')}
            onNavigate={handleNavigate}
          />
        );
      case 'committee':
        return <CommitteeManagement onOpenCase={(id) => handleNavigate('report_details', id)} />;
      case 'witness':
        return <WitnessQuorumPage />;
      case 'inbox':
        return <InvestigationInboxPage />;
      case 'repeat_allegations':
        return <RepeatAllegations onOpenCase={(id) => handleNavigate('report_details', id)} />;
      default:
        return <Dashboard onNavigate={handleNavigate} />;
    }
  };

  return (
    <DashboardLayout
      currentPage={currentPage}
      onNavigate={handleNavigate}
      pendingChallengesCount={pendingChallengesCount}
    >
      {renderPage()}
    </DashboardLayout>
  );
}

function AuthenticatedApp() {
  const { currentUser, status } = useAuthState();
  if (status === 'loading') {
    return <main className="flex min-h-screen items-center justify-center bg-canvas text-sm text-muted" role="status">Checking staff session…</main>;
  }
  if (!currentUser) return <StaffSignIn />;
  return <AppContent />;
}

export default function App() {
  return (
    <AuthProvider>
      <AuthenticatedApp />
    </AuthProvider>
  );
}
