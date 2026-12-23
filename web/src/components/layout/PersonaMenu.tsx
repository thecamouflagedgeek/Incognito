import { useState } from 'react';
import { LogOut } from 'lucide-react';
import { useAuth } from '../../hooks/useAuth';
import { ROLE_LABEL } from '../../lib/people';
import { Avatar } from '../ui/Avatar';

export function PersonaMenu({ variant = 'default' }: { variant?: 'default' | 'sidebar' }) {
  const { currentUser, signOut } = useAuth();
  const sidebar = variant === 'sidebar';
  const [busy, setBusy] = useState(false);

  const logout = async () => {
    setBusy(true);
    await signOut();
    setBusy(false);
  };

  return (
    <div className={sidebar
      ? 'flex items-center gap-2 rounded-xl py-1 pl-1 pr-1.5'
      : 'flex items-center gap-2 rounded-full border border-line bg-surface py-1 pl-1 pr-1.5'}
    >
      <Avatar src={currentUser.avatar} name={currentUser.name} size={32} />
      <span className={sidebar ? 'block min-w-0 flex-1 text-left' : 'hidden min-w-0 text-left lg:block'}>
        <span className={`block max-w-[9rem] truncate text-[0.8125rem] font-semibold leading-tight ${sidebar ? 'text-white' : 'text-ink'}`}>
          {currentUser.name}
        </span>
        <span className={`block text-[0.6875rem] leading-tight ${sidebar ? 'text-white/70' : 'text-muted'}`}>
          {ROLE_LABEL[currentUser.role]}
        </span>
      </span>
      <button
        type="button"
        onClick={() => void logout()}
        disabled={busy}
        className={sidebar
          ? 'icon-btn !h-8 !w-8 !border-transparent !bg-transparent !text-white hover:!bg-white/10 hover:!text-white'
          : 'icon-btn !h-8 !w-8'}
        aria-label="Sign out"
        title="Sign out"
      >
        <LogOut className="h-4 w-4" />
      </button>
    </div>
  );
}
