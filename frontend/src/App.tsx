import { Route, Routes } from 'react-router-dom';
import { NavHeader } from './components/NavHeader';
import { LivePage } from './pages/LivePage';
import { DetectionDetailPage } from './pages/DetectionDetailPage';
import { HistoryPage } from './pages/HistoryPage';
import { WatchlistPage } from './pages/WatchlistPage';

export default function App() {
  return (
    <div className="min-h-full">
      <NavHeader />
      <main className="mx-auto max-w-7xl px-3 py-4">
        <Routes>
          <Route path="/" element={<LivePage />} />
          <Route path="/detections/:id" element={<DetectionDetailPage />} />
          <Route path="/history" element={<HistoryPage />} />
          <Route path="/watchlist" element={<WatchlistPage />} />
          <Route
            path="*"
            element={
              <div className="p-8 text-center text-slate-500">Not found.</div>
            }
          />
        </Routes>
      </main>
    </div>
  );
}
