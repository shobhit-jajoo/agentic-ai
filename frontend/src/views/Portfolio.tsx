import { useCallback, useEffect, useState } from 'react'
import { api, type Resume } from '../api'

type Project = { name: string; summary: string; stack: string[]; metrics: { value: string; context: string }[]; links: string[] }
type Profile = { full_name: string; headline: string; links: { label: string; url: string }[]; skills: string[]; projects: Project[] }

export function Portfolio({ onChange }: { onChange: () => void }) {
  const [versions, setVersions] = useState<Resume[]>([])
  const [active, setActive] = useState<Resume | null>(null)
  const [json, setJson] = useState('')
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState<string | null>(null)

  const load = useCallback(() => {
    api.get<Resume[]>('/portfolio').then(setVersions)
    api.get<Resume | null>('/portfolio/active').then(r => { setActive(r); setJson(r ? JSON.stringify(r.profile, null, 2) : '') })
  }, [])
  useEffect(load, [load])

  const upload = async (f: File) => {
    setBusy(true); setMsg('Reading your resume with the AI model…')
    try { await api.upload('/portfolio/upload', f); setMsg('Profile extracted and activated.'); load(); onChange() }
    catch (e) { setMsg((e as Error).message) } finally { setBusy(false) }
  }
  const saveProfile = async () => {
    try { await api.put(`/portfolio/${active!.id}/profile`, { profile: JSON.parse(json) }); setMsg('Profile saved.'); load() }
    catch (e) { setMsg((e as Error).message) }
  }
  const p = active?.profile as Profile | undefined

  return (
    <section className="split">
      <div>
        <div className="card">
          <h3>Upload resume / CV</h3>
          <p className="muted small">PDF, DOCX or TXT. Each upload is stored as a new version and becomes the active profile used for research and emails.</p>
          <input type="file" accept=".pdf,.docx,.txt,.md" disabled={busy} onChange={e => e.target.files?.[0] && upload(e.target.files[0])} />
          {msg && <p className="muted">{msg}</p>}
        </div>
        {p && (
          <div className="card">
            <h3>{p.full_name}</h3>
            <p>{p.headline}</p>
            <p>{p.links.map(l => <a key={l.url} href={l.url} target="_blank" rel="noreferrer" className="pill">{l.label}</a>)}</p>
            <p className="small">{p.skills.join(' · ')}</p>
            <h4>Projects ({p.projects.length})</h4>
            {p.projects.map(pr => (
              <div key={pr.name} className="project">
                <b>{pr.name}</b>: {pr.summary}
                <div className="small muted">{pr.stack.join(', ')}</div>
                {pr.metrics.map((m, i) => <span key={i} className="pill metric">{m.value}: {m.context}</span>)}
              </div>
            ))}
          </div>
        )}
        <div className="card">
          <h4>Versions</h4>
          <ul>{versions.map(v => (
            <li key={v.id}>{v.filename} · {new Date(v.created_at).toLocaleDateString()} · {v.projects} projects{' '}
              {v.is_active ? <span className="pill s-approved">active</span> :
                <button className="small" onClick={() => api.post(`/portfolio/${v.id}/activate`).then(load)}>Use this</button>}
            </li>))}
          </ul>
        </div>
      </div>
      {active && (
        <aside className="card detail">
          <h4>Correct or extend the profile</h4>
          <p className="muted small">Fix anything the scanner got wrong, or add links your PDF didn't expose. Emails only use numbers and links from this profile.</p>
          <textarea className="mono" rows={30} value={json} onChange={e => setJson(e.target.value)} />
          <button className="primary" onClick={saveProfile}>Save profile</button>
        </aside>
      )}
    </section>
  )
}
