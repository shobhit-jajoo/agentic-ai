import { useCallback, useEffect, useState } from 'react'
import { api, type Company } from '../api'

const STATUSES = ['', 'new', 'qualified', 'researched', 'contacts_found', 'no_contacts', 'rejected', 'error', 'archived']

export function Companies() {
  const [status, setStatus] = useState('')
  const [rows, setRows] = useState<Company[]>([])
  const [open, setOpen] = useState<Company | null>(null)
  const [csv, setCsv] = useState('')
  const [msg, setMsg] = useState<string | null>(null)
  const [selected, setSelected] = useState<Set<number>>(new Set())
  const [hideSearched, setHideSearched] = useState(false)
  const [busy, setBusy] = useState(false)

  const load = useCallback(() => { api.get<Company[]>(`/companies${status ? `?status=${status}` : ''}`).then(setRows) }, [status])
  useEffect(load, [load])

  const shown = hideSearched ? rows.filter(c => !c.hunter) : rows
  const selectable = shown.filter(c => c.domain)
  const toggle = (id: number) => setSelected(s => { const n = new Set(s); if (n.has(id)) n.delete(id); else n.add(id); return n })
  const allSelected = selectable.length > 0 && selectable.every(c => selected.has(c.id))
  const toggleAll = () => setSelected(allSelected ? new Set() : new Set(selectable.map(c => c.id)))
  const lookup = async () => {
    const ids = [...selected]
    const again = rows.filter(c => selected.has(c.id) && c.hunter).length
    if (!confirm(`Search ${ids.length} companies with Hunter? Uses up to ${ids.length} search credits` +
      (again ? ` (${again} were already searched).` : '.'))) return
    setBusy(true); setMsg('Searching Hunter…')
    try {
      type R = { name: string; result: string; found?: number; updated?: number; changed?: number; added?: number }
      const r = await api.post<{ results: R[]; searches_left: number }>('/companies/hunter-lookup', { ids })
      const ok = r.results.filter(x => x.result === 'ok')
      const skipped = r.results.filter(x => x.result !== 'ok')
      const sum = (k: 'found' | 'updated' | 'changed' | 'added') => ok.reduce((a, x) => a + (x[k] ?? 0), 0)
      setMsg(`Searched ${ok.length}: ${sum('found')} people found, ${sum('updated')} contacts confirmed, ` +
        `${sum('changed')} emails corrected, ${sum('added')} added · ${r.searches_left} searches left` +
        (skipped.length ? ` · skipped: ${skipped.map(x => `${x.name} (${x.result})`).join(', ')}` : ''))
      setSelected(new Set()); load()
      if (open) openCompany(open.id)
    } catch (e) { setMsg((e as Error).message) } finally { setBusy(false) }
  }

  const openCompany = (id: number) => api.get<Company>(`/companies/${id}`).then(setOpen)
  const importCsv = async () => {
    try { const r = await api.post<{ rows: number; saved: number }>('/companies/import', { csv_text: csv }); setMsg(`Imported ${r.saved} of ${r.rows}`); setCsv(''); load() }
    catch (e) { setMsg((e as Error).message) }
  }

  const deleteArchived = async () => {
    if (!confirm(`Permanently delete ${rows.length} archived companies with their contacts and drafts?`)) return
    try {
      const r = await api.post<{ deleted: number; kept_emailed: number }>('/companies/delete-archived')
      setMsg(`Deleted ${r.deleted}${r.kept_emailed ? `, kept ${r.kept_emailed} already emailed` : ''}`)
      setOpen(null); load()
    } catch (e) { setMsg((e as Error).message) }
  }

  return (
    <section className={open ? 'split' : ''}>
      <div>
        <div className="toolbar">
          <select value={status} onChange={e => setStatus(e.target.value)}>
            {STATUSES.map(s => <option key={s} value={s}>{s || 'all statuses'}</option>)}
          </select>
          <span className="muted">{shown.length} companies</span>
          <label className="inline"><input type="checkbox" checked={hideSearched} onChange={e => setHideSearched(e.target.checked)} /> Hide already searched</label>
          <button className="primary" disabled={busy || selected.size === 0} onClick={lookup}>
            Look up {selected.size || ''} with Hunter{selected.size ? ` (${selected.size} credit${selected.size > 1 ? 's' : ''})` : ''}
          </button>
          {status === 'archived' && rows.length > 0 && <button className="danger" onClick={deleteArchived}>Delete all archived</button>}
          {msg && <span className="muted">{msg}</span>}
        </div>
        <table>
          <thead><tr>
            <th className="check"><input type="checkbox" checked={allSelected} onChange={toggleAll} title="Select all shown" /></th>
            <th>Company</th><th>Source</th><th>Round</th><th>Status</th><th>Hunter</th>
          </tr></thead>
          <tbody>
            {shown.map(c => (
              <tr key={c.id} onClick={() => openCompany(c.id)} className={open?.id === c.id ? 'selected' : ''}>
                <td className="check" onClick={e => e.stopPropagation()}>
                  <input type="checkbox" disabled={!c.domain} checked={selected.has(c.id)} onChange={() => toggle(c.id)} />
                </td>
                <td><b>{c.name}</b><div className="muted small">{c.domain ?? 'no website yet'}</div></td>
                <td>{c.source}</td>
                <td>{c.funding_stage ?? '–'} {c.funding_amount ?? ''}<div className="muted small">{c.funding_date ?? ''}</div></td>
                <td><span className={`pill c-${c.status}`}>{c.status}</span></td>
                <td>{c.hunter
                  ? <><span className="pill d-valid">searched</span><div className="muted small">{new Date(c.hunter.searched_at).toLocaleDateString()} · {c.hunter.found} found</div></>
                  : <span className="muted small">not searched</span>}</td>
              </tr>
            ))}
          </tbody>
        </table>
        <details className="card">
          <summary>Import companies manually (e.g. from Wellfound)</summary>
          <p className="muted small">CSV with a header row: <code>name,website,description,stage,amount,date,source_url</code></p>
          <textarea rows={5} value={csv} onChange={e => setCsv(e.target.value)} placeholder={'name,website\nAcme,acme.dev'} />
          <button onClick={importCsv} disabled={!csv.trim()}>Import</button>
        </details>
      </div>
      {open && <CompanyDetail key={open.id} c={open} onChange={() => { openCompany(open.id); load() }} onDeleted={() => { setOpen(null); load() }} />}
    </section>
  )
}

function CompanyDetail({ c, onChange, onDeleted }: { c: Company; onChange: () => void; onDeleted: () => void }) {
  const [website, setWebsite] = useState(c.website ?? '')
  const [contact, setContact] = useState({ full_name: '', email: '', title: '' })
  const [err, setErr] = useState<string | null>(null)
  const run = async (fn: () => Promise<unknown>) => { setErr(null); try { await fn(); onChange() } catch (e) { setErr((e as Error).message) } }
  const r = c.research

  return (
    <aside className="card detail">
      <h3>{c.name}</h3>
      <p className="muted small">{c.location} · via <a href={c.source_url ?? '#'} target="_blank" rel="noreferrer">{c.source}</a></p>
      {c.filter_reason && <p><b>Filter:</b> {c.filter_reason}</p>}
      {c.error && <div className="banner warn">{c.error}</div>}
      {r ? (
        <>
          <p>{r.summary}</p>
          <b>Facts</b><ul>{r.facts.map((f, i) => <li key={i}>{f.claim}</li>)}</ul>
          <b>Likely stack:</b> {r.likely_stack.join(', ')}<br />
          <b>Backend challenges:</b> {r.engineering_challenges.join('; ')}<br />
          <b>Best project:</b> {r.best_project}
        </>
      ) : <p className="muted">{c.description}</p>}
      <h4>Contacts</h4>
      {c.contacts?.length ? (
        <ul>{c.contacts.map(p => <li key={p.id}>{p.full_name} · {p.title} · <code>{p.email}</code> <span className={`pill d-${p.deliverability}`}>{p.deliverability}</span> <span className="pill">{p.status}</span></li>)}</ul>
      ) : <p className="muted">None yet.</p>}
      <details><summary>Add a contact you found yourself</summary>
        <input placeholder="Full name" value={contact.full_name} onChange={e => setContact({ ...contact, full_name: e.target.value })} />
        <input placeholder="Email" value={contact.email} onChange={e => setContact({ ...contact, email: e.target.value })} />
        <input placeholder="Title (e.g. CTO)" value={contact.title} onChange={e => setContact({ ...contact, title: e.target.value })} />
        <button onClick={() => run(() => api.post('/contacts', { company_id: c.id, ...contact }))}>Add contact</button>
      </details>
      <div className="actions">
        <input value={website} onChange={e => setWebsite(e.target.value)} placeholder="https://…" />
        <button onClick={() => run(() => api.patch(`/companies/${c.id}`, { website }))}>Set website</button>
        {c.status === 'rejected' && <button onClick={() => run(() => api.patch(`/companies/${c.id}`, { status: 'qualified' }))}>Override filter</button>}
        {['error', 'archived'].includes(c.status) && <button onClick={() => run(() => api.patch(`/companies/${c.id}`, { status: 'new' }))}>Re-process</button>}
        {c.status !== 'archived' && <button className="danger" onClick={() => run(() => api.patch(`/companies/${c.id}`, { status: 'archived' }))}>Archive</button>}
        {c.status === 'archived' && <button className="danger" onClick={async () => {
          if (!confirm(`Permanently delete ${c.name} with its contacts and drafts?`)) return
          setErr(null); try { await api.del(`/companies/${c.id}`); onDeleted() } catch (e) { setErr((e as Error).message) }
        }}>Delete</button>}
      </div>
      {err && <div className="banner error">{err}</div>}
    </aside>
  )
}
