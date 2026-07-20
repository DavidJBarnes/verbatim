import { NavLink } from 'react-router-dom';
import { clsx } from '../lib/format';

const links = [
  { to: '/', label: 'Live', end: true },
  { to: '/history', label: 'History', end: false },
  { to: '/watchlist', label: 'Watchlist', end: false },
];

export function NavHeader() {
  return (
    <header className="sticky top-0 z-10 border-b border-slate-800 bg-slate-950/80 backdrop-blur">
      <div className="mx-auto flex max-w-7xl items-center gap-4 px-3 py-2">
        <div className="flex items-center gap-2">
          <span className="text-lg font-bold tracking-tight text-cyan-400">
            Verbatim
          </span>
          <span className="hidden text-xs text-slate-500 sm:inline">
            speech scanner
          </span>
        </div>
        <nav className="flex items-center gap-1 text-sm">
          {links.map((l) => (
            <NavLink
              key={l.to}
              to={l.to}
              end={l.end}
              className={({ isActive }) =>
                clsx(
                  'rounded px-2.5 py-1',
                  isActive
                    ? 'bg-slate-800 text-slate-100'
                    : 'text-slate-400 hover:bg-slate-800/50 hover:text-slate-200',
                )
              }
            >
              {l.label}
            </NavLink>
          ))}
        </nav>
      </div>
    </header>
  );
}
