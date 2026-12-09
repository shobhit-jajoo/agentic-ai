import { useEffect, useState } from 'react'
import { api, type Stats } from '../api'

type GmailStatus = { client_secret_present: boolean; token_present: boolean; secrets_dir: string; connected_as: string | null; error: string | null }
const STAGES = ['discover', 'research', 'contacts', 'drafts']

export function Status({ stats, onChange }: { stats: Stats | null; onChange: () => void }) {
  const [gmail, setGmail] = useState<GmailStatus | null>(null)
  const [stages, setStages] = useState<string[]>(STAGES)
  const [msg, setMsg] = useState<string | null>(null)
  useEffect(() => { api.get<GmailStatus>('/gmail/status').then(setGmail) }, [])

  const run = async () => {
    setMsg(null)
    try { await api.post('/pipeline/run', { stages }); setMsg('Pipeline started; progress shows in the header.'); onChange() }
    catch (e) { setMsg((e as Error).message) }
  }
  const followups = async () => {
    const r = await api.post<{ followup_drafts: number }>('/pipeline/followups')
    setMsg(`${r.followup_drafts} follow-up drafts created`); onChange()
  }
  if (!stats) return <p className="muted">Loading…</p>

  return (
    <section className="grid">
      <div className="card">
        <h3>Run pipeline</h3>
        <p className="muted small">Runs automatically every Monday 08:00. Running it does not send anything; it only creates drafts for review.</p>
        {STAGES.map(s => (
          <label key={s} className="inline"><input type="checkbox" checked={stages.includes(s)}
            onChange={e => setStages(e.target.checked ? [...stages, s] : stages.filter(x => x !== s))} /> {s}</label>
        ))}
        <div className="actions">
          <button className="primary" disabled={stats.pipeline.running || !stages.length} onClick={run}>{stats.pipeline.running ? `Running: ${stats.pipeline.stage}` : 'Run now'}</button>
          <button onClick={followups}>Create due follow-ups</button>
        </div>
        {msg && <p className="muted">{msg}</p>}
        {stats.pipeline.report != null && <pre className="mono small">{JSON.stringify(stats.pipeline.report, null, 2)}</pre>}
      </div>

      <div className="card">
        <h3>Gmail</h3>
        {gmail?.connected_as ? <p>Connected as <b>{gmail.connected_as}</b></p> : (
          <>
            <p className="banner warn">Not connected{gmail?.error ? `: ${gmail.error}` : ''}</p>
            <ol className="small">
              <li>Save your Google OAuth client (Desktop app) as <code>{gmail?.secrets_dir}/gmail_client_secret.json</code></li>
              <li>Run <code>uv run python -m app.cli gmail-auth</code> in <code>backend/</code></li>
            </ol>
          </>
        )}
        <p className="small">Sending: {stats.sent_today}/{stats.daily_limit} today · window {stats.in_send_window ? 'open' : 'closed'}</p>
      </div>

      <div className="card">
        <h3>Free-tier quotas (this month)</h3>
        <table><tbody>{stats.quotas.map(q => (
          <tr key={q.provider + q.operation}>
            <td>{q.provider} {q.operation}</td>
            <td><meter min={0} max={q.limit || 1} value={q.used} /> {q.used}/{q.limit}</td>
            <td className="small muted">{q.disabled_reason ?? ''}</td>
          </tr>))}
        </tbody></table>
      </div>

      <div className="card">
        <h3>Pipeline counts</h3>
        <table><tbody>
          {Object.entries(stats.companies_by_status).map(([k, v]) => <tr key={k}><td>companies · {k}</td><td>{v}</td></tr>)}
          {Object.entries(stats.contacts_by_status).map(([k, v]) => <tr key={k}><td>contacts · {k}</td><td>{v}</td></tr>)}
        </tbody></table>
        <h4>Scheduled jobs</h4>
        <ul className="small">{stats.jobs.map(j => <li key={j.id}>{j.id}: {j.next_run ? new Date(j.next_run).toLocaleString() : 'paused'}</li>)}</ul>
      </div>
    </section>
  )
}
