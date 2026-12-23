import React, { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';
import { ApiService } from '../services/api';
import type { User } from '../types/auth';
import { hashFor, type NavPage } from '../components/layout/nav';

type AuthStatus = 'loading' | 'unauthenticated' | 'authenticating' | 'authenticated';

interface AuthContextType {
  currentUser: User | null;
  status: AuthStatus;
  error: string | null;
  signIn: (email: string, password: string) => Promise<boolean>;
  signOut: () => Promise<void>;
}

const AuthContext = createContext<AuthContextType | undefined>(undefined);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [currentUser, setCurrentUser] = useState<User | null>(null);
  const [status, setStatus] = useState<AuthStatus>('loading');
  const [error, setError] = useState<string | null>(null);

  const loadStaffProfile = useCallback(async (redirectToDashboard = false) => {
    const response = await ApiService.getStaffProfile();
    if (!response.success || !response.data) {
      ApiService.clearAuthSession();
      return false;
    }
    const profile = response.data;
    const validRoles = ['hr_reviewer', 'assigned_investigator', 'committee_member', 'independent_reviewer', 'administrator'];
    if (!profile.id || !profile.name || !validRoles.includes(profile.role)
      || !Array.isArray(profile.permissions) || !Array.isArray(profile.allowed_pages)
      || !profile.dashboard || !profile.allowed_pages.includes(profile.dashboard)) {
      ApiService.clearAuthSession();
      return false;
    }
    if (redirectToDashboard) {
      window.history.replaceState(null, '', hashFor(profile.dashboard as NavPage));
    }
    ApiService.setUser(profile);
    setCurrentUser(profile);
    setStatus('authenticated');
    return true;
  }, []);

  useEffect(() => {
    let active = true;
    void (async () => {
      const restored = await ApiService.restoreSession();
      if (!active) return;
      const authenticated = restored && await loadStaffProfile();
      if (active && !authenticated) setStatus('unauthenticated');
    })();

    const onExpired = () => {
      setCurrentUser(null);
      setStatus('unauthenticated');
      setError('Your session expired. Sign in again to continue.');
    };
    window.addEventListener('incognito:auth-expired', onExpired);
    const clearVault = () => ApiService.endSession();
    window.addEventListener('pagehide', clearVault);
    window.addEventListener('beforeunload', clearVault);
    return () => {
      active = false;
      window.removeEventListener('incognito:auth-expired', onExpired);
      window.removeEventListener('pagehide', clearVault);
      window.removeEventListener('beforeunload', clearVault);
      clearVault();
    };
  }, [loadStaffProfile]);

  const signIn = useCallback(async (email: string, password: string) => {
    setStatus('authenticating');
    setError(null);
    const response = await ApiService.signIn(email, password);
    if (!response.success) {
      setStatus('unauthenticated');
      setError(response.error || 'Unable to sign in. Try again.');
      return false;
    }
    if (await loadStaffProfile(true)) return true;
    setStatus('unauthenticated');
    setError('This account is not authorized for the staff dashboard.');
    return false;
  }, [loadStaffProfile]);

  const signOut = useCallback(async () => {
    const revocation = ApiService.signOut();
    setCurrentUser(null);
    setStatus('unauthenticated');
    const revoked = await revocation;
    setError(revoked ? null : 'Signed out on this device. Remote session revocation could not be confirmed.');
  }, []);

  const value = useMemo(() => ({ currentUser, status, error, signIn, signOut }),
    [currentUser, status, error, signIn, signOut]);

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuthState() {
  const context = useContext(AuthContext);
  if (!context) throw new Error('useAuthState must be used within an AuthProvider');
  return context;
}

export function useAuth(): AuthContextType & { currentUser: User } {
  const context = useAuthState();
  if (!context.currentUser) throw new Error('useAuth must be used inside an authenticated route');
  return { ...context, currentUser: context.currentUser };
}
