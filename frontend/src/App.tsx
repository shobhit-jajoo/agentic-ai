import { useCallback, useEffect, useState } from 'react'
import { api, type Stats } from './api'
import { Review } from './views/Review'
import { Companies } from './views/Companies'
import { Tracking } from './views/Tracking'
import { Portfolio } from './views/Portfolio'
import { Suppressions } from './views/Suppressions'
import { Status } from './views/Status'

const TABS = ['Review', 'Companies', 'Tracking', 'Portfolio', 'Do not contact', 'Status'] as const
type Tab = (typeof TABS)[number]

export default function App() {
  const [tab, setTabState] = useState<Tab>(() => {
    const h = decodeURIComponent(location.hash.slice(1))
    return (TABS as readonly string[]).includes(h) ? h as Tab : 'Review'
  })
  const setTab = (t: Tab) => { setTabState(t); history.replaceState(null, '', `#${encodeURIComponent(t)}`) }
  const [stats, setStats] = useState<Stats | null>(null)
  const [error, setError] = useState<string | null>(null)

  const refreshStats = useCallback(() => {
    api.get<Stats>('/stats').then(s => { setStats(s); setError(null) }).catch(e => setError(String(e.message ?? e)))
  }, [])

  useEffect(() => {
    refreshStats()
    const t = setInterval(refreshStats, 15000)
    return () => clearInterval(t)
  }, [refreshStats])

  return (
    <div className="app">
      <header>
        <h1>Outreach Agent</h1>
        {stats && (
          <div className="kpis">
            <span><b>{stats.drafts_pending}</b> to review</span>
            <span><b>{stats.drafts_approved}</b> queued</span>
            <span><b>{stats.sent_today}/{stats.daily_limit}</b> sent today</span>
            <span><b>{stats.companies_reached}</b> companies reached</span>
            <span><b>{stats.reply_rate ?? '–'}{stats.reply_rate !== null ? '%' : ''}</b> reply rate</span>
            {stats.pipeline.running && <span className="pill running">pipeline: {stats.pipeline.stage}</span>}
          </div>
        )}
      </header>
      <nav>
        {TABS.map(t => (
          <button key={t} className={t === tab ? 'active' : ''} onClick={() => setTab(t)}>
            {t}{t === 'Review' && stats?.drafts_pending ? ` (${stats.drafts_pending})` : ''}
          </button>
        ))}
      </nav>
      {error && <div className="banner error">Backend not reachable: {error}</div>}
      {stats && !stats.has_active_resume && tab !== 'Portfolio' && (
        <div className="banner warn">No resume yet. Upload one in <a onClick={() => setTab('Portfolio')}>Portfolio</a>. Research and drafting need it.</div>
      )}
      <main>
        {tab === 'Review' && <Review onChange={refreshStats} />}
        {tab === 'Companies' && <Companies />}
        {tab === 'Tracking' && <Tracking onChange={refreshStats} />}
        {tab === 'Portfolio' && <Portfolio onChange={refreshStats} />}
        {tab === 'Do not contact' && <Suppressions />}
        {tab === 'Status' && <Status stats={stats} onChange={refreshStats} />}
      </main>
    </div>
  )
}
