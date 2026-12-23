import { useState, type FormEvent } from 'react';
import { LockKeyhole, ShieldCheck } from 'lucide-react';
import { useAuthState } from '../hooks/useAuth';

export function StaffSignIn() {
  const { signIn, status, error } = useAuthState();
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const busy = status === 'authenticating';

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (await signIn(email.trim(), password)) setPassword('');
  };

  return (
    <main className="flex min-h-screen items-center justify-center bg-canvas px-4 py-10">
      <section className="card w-full max-w-[26rem] animate-enter p-7 sm:p-9" aria-labelledby="signin-heading">
        <div className="flex h-12 w-12 items-center justify-center rounded-2xl bg-brand-600 text-white shadow-[0_4px_12px_-4px_rgb(79_51_184/0.55)]">
          <ShieldCheck className="h-6 w-6" aria-hidden="true" />
        </div>
        <p className="mt-6 text-xs font-bold tracking-[0.16em] text-brand-700">INCOGNITO · STAFF PORTAL</p>
        <h1 id="signin-heading" className="mt-2 text-2xl font-bold tracking-tight text-ink">Sign in securely</h1>
        <p className="mt-2 text-sm leading-relaxed text-muted">
          Use your provisioned staff account to access the HR dashboard.
        </p>

        <form className="mt-7 space-y-4" onSubmit={submit}>
          <label className="block">
            <span className="label">Work email</span>
            <input
              className="field"
              type="email"
              name="email"
              autoComplete="username"
              autoCapitalize="none"
              spellCheck={false}
              required
              maxLength={320}
              value={email}
              onChange={(event) => setEmail(event.target.value)}
              disabled={busy}
            />
          </label>
          <label className="block">
            <span className="label">Password</span>
            <input
              className="field"
              type="password"
              name="password"
              autoComplete="current-password"
              required
              maxLength={1024}
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              disabled={busy}
            />
          </label>

          {error && (
            <p className="rounded-xl border border-danger-100 bg-danger-50 px-3 py-2.5 text-sm text-danger-700" role="alert">
              {error}
            </p>
          )}

          <button type="submit" className="btn btn-primary w-full !min-h-11" disabled={busy || !email.trim() || !password}>
            {busy ? <span className="animate-spin" aria-hidden="true">◌</span> : <LockKeyhole aria-hidden="true" />}
            {busy ? 'Signing in…' : 'Sign in'}
          </button>
        </form>

        <p className="mt-6 flex items-start gap-2 border-t border-line pt-4 text-xs leading-relaxed text-muted">
          <LockKeyhole className="mt-0.5 h-3.5 w-3.5 shrink-0 text-brand-600" aria-hidden="true" />
          Access and permissions are verified by INCOGNITO’s authentication service.
        </p>
      </section>
    </main>
  );
}
