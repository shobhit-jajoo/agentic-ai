import { useCallback, useEffect, useState } from 'react'
import { api, type Draft } from '../api'

const FILTERS = [
  ['pending_review', 'To review'], ['approved', 'Queued'], ['failed', 'Failed'], ['skipped', 'Skipped'], ['sent', 'Sent'],
] as const

export function Review({ onChange }: { onChange: () => void }) {
  const [status, setStatus] = useState<string>('pending_review')
  const [drafts, setDrafts] = useState<Draft[]>([])
  const [loading, setLoading] = useState(true)

  const load = useCallback(() => {
    setLoading(true)
    api.get<Draft[]>(`/drafts?status=${status}`).then(setDrafts).finally(() => setLoading(false))
  }, [status])
  useEffect(load, [load])

  const done = () => { load(); onChange() }

  return (
    <section>
      <div className="toolbar">
        {FILTERS.map(([k, label]) => (
          <button key={k} className={k === status ? 'chip active' : 'chip'} onClick={() => setStatus(k)}>{label}</button>
        ))}
      </div>
      {loading ? <p className="muted">Loading…</p> : drafts.length === 0 ? (
        <p className="muted">Nothing here. Run the pipeline from <b>Status</b> to generate new drafts.</p>
      ) : drafts.map(d => <DraftCard key={d.id} draft={d} onDone={done} />)}
    </section>
  )
}

function DraftCard({ draft, onDone }: { draft: Draft; onDone: () => void }) {
  const [subject, setSubject] = useState(draft.subject)
  const [body, setBody] = useState(draft.body)
  const [force, setForce] = useState(false)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [showResearch, setShowResearch] = useState(false)
  const [to, setTo] = useState(draft.contact.email)
  const [editingTo, setEditingTo] = useState(false)
  const dirty = subject !== draft.subject || body !== draft.body
  const c = draft.contact
  const editable = ['pending_review', 'approved', 'failed'].includes(draft.status)

  const act = async (fn: () => Promise<unknown>) => {
    setBusy(true); setErr(null)
    try { await fn(); onDone() } catch (e) { setErr((e as Error).message) } finally { setBusy(false) }
  }
  const save = () => api.patch(`/drafts/${draft.id}`, { subject, body })
  const changeTo = async () => {
    if (dirty) await save()
    await api.patch(`/contacts/${c.id}`, { email: to })
    setEditingTo(false)
  }
  const approve = async () => {
    if (dirty) await save()
    await api.post(`/drafts/${draft.id}/approve`, { force_unverified: force })
  }

  return (
    <article className="card draft">
      <div className="draft-head">
        <div>
          <h3>{draft.company.name} <span className="muted">· {draft.kind === 'followup' ? 'Follow-up' : 'First email'}</span></h3>
          <div className="meta">
            {c.full_name ?? c.email} · {c.title ?? c.role}{' '}
            <span className={`pill d-${c.deliverability}`}>{c.deliverability}</span>
            <span className="pill" title="How the address was found; the coloured label is whether it is verified">via {c.email_source}</span>
            {draft.company.website && <> · <a href={draft.company.website} target="_blank" rel="noreferrer">website</a></>}
            {c.linkedin_url && <> · <a href={c.linkedin_url} target="_blank" rel="noreferrer">LinkedIn</a></>}
          </div>
        </div>
        <span className={`pill s-${draft.status}`}>{draft.status.replace('_', ' ')}</span>
      </div>

      <div className="meta recipient">
        <span>To:</span>
        {editingTo ? (
          <>
            <input className="inline-input" value={to} onChange={e => setTo(e.target.value)} autoFocus />
            <button className="small primary" disabled={busy || !to.trim() || to.trim().toLowerCase() === c.email} onClick={() => act(changeTo)}>Save recipient</button>
            <button className="small" onClick={() => { setTo(c.email); setEditingTo(false) }}>Cancel</button>
          </>
        ) : (
          <>
            <code>{c.email}</code>
            {editable && c.deliverability === 'unverified' && <button className="small primary" disabled={busy} onClick={() => act(() => api.post(`/contacts/${c.id}/verify`))}>Verify with Hunter (1 credit)</button>}
            {editable && draft.kind === 'initial' && <button className="small" onClick={() => setEditingTo(true)}>Change recipient</button>}
          </>
        )}
      </div>
      {editingTo && <div className="muted small">Checked with Hunter if you have credits left. The draft goes back to review.</div>}
      {draft.attachment
        ? <div className="meta attachment">📎 {draft.attachment} attached</div>
        : <div className="banner warn">No resume file to attach: upload your resume again on the Portfolio tab (sending is blocked until then).</div>}

      {draft.warnings.length > 0 && (
        <ul className="warnings">{draft.warnings.map((w, i) => <li key={i}>{w}</li>)}</ul>
      )}
      {draft.error && <div className="banner error">{draft.error}</div>}

      <label>Subject<input value={subject} disabled={!editable} onChange={e => setSubject(e.target.value)} /></label>
      <label>Body<textarea value={body} disabled={!editable} rows={Math.max(8, body.split('\n').length + 1)} onChange={e => setBody(e.target.value)} /></label>
      <div className="muted small">{body.split(/\s+/).filter(Boolean).length} words · project: {draft.project_used ?? '–'}{draft.edited ? ' · edited' : ''}</div>

      {draft.linkedin_note && (
        <details><summary>LinkedIn note (send it yourself)</summary>
          <p className="note">{draft.linkedin_note}</p>
          <button className="small" onClick={() => navigator.clipboard.writeText(draft.linkedin_note!)}>Copy</button>
        </details>
      )}

      <button className="link" onClick={() => setShowResearch(!showResearch)}>{showResearch ? 'Hide' : 'Show'} research</button>
      {showResearch && draft.research && (
        <div className="research">
          <p>{draft.research.summary}</p>
          <b>Facts used as the hook (with the quotes they came from)</b>
          <ul>{draft.research.facts.map((f, i) => <li key={i}>{f.claim} <span className="muted">"{f.source_quote}"</span></li>)}</ul>
          <b>Likely stack:</b> {draft.research.likely_stack.join(', ')}<br />
          <b>Why this project:</b> {draft.research.project_reason}
        </div>
      )}

      {err && <div className="banner error">{err}</div>}
      {editable && (
        <div className="actions">
          {c.deliverability === 'unverified' && (
            <label className="inline"><input type="checkbox" checked={force} onChange={e => setForce(e.target.checked)} /> Send anyway (unverified address)</label>
          )}
          {dirty && <button disabled={busy} onClick={() => act(save)}>Save edit</button>}
          {draft.status !== 'approved'
            ? <button className="primary" disabled={busy} onClick={() => act(approve)}>Approve{dirty ? ' edited' : ''}</button>
            : <button disabled={busy} onClick={() => act(() => api.post(`/drafts/${draft.id}/unapprove`))}>Unapprove</button>}
          <button disabled={busy} onClick={() => act(() => api.post(`/drafts/${draft.id}/regenerate`))}>Regenerate</button>
          <button className="danger" disabled={busy} onClick={() => act(() => api.post(`/drafts/${draft.id}/skip`))}>Skip</button>
        </div>
      )}
    </article>
  )
}
