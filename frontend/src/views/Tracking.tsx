import { useCallback, useEffect, useState } from 'react'
import { api, type Sent } from '../api'

const MANUAL = ['replied', 'interview', 'rejected', 'do_not_contact']

export function Tracking({ onChange }: { onChange: () => void }) {
  const [rows, setRows] = useState<Sent[]>([])
  const load = useCallback(() => { api.get<Sent[]>('/sent').then(setRows) }, [])
  useEffect(load, [load])

  const setStatus = async (contactId: number, status: string) => {
    if (['rejected', 'do_not_contact'].includes(status) && !confirm('This permanently stops all contact with this person (and the company, for rejections). Continue?')) return
    await api.patch(`/contacts/${contactId}`, { status })
    load(); onChange()
  }

  return (
    <section>
      <p className="muted">Replies are checked every 20 minutes. Detected replies update the status automatically; set it yourself when a conversation moves elsewhere.</p>
      <table>
        <thead><tr><th>Sent</th><th>To</th><th>Subject</th><th>Replies</th><th>Status</th></tr></thead>
        <tbody>
          {rows.map(s => (
            <tr key={s.id}>
              <td className="small">{new Date(s.sent_at).toLocaleString()}<div className="muted">{s.kind}</div></td>
              <td>{s.contact.full_name}<div className="muted small">{s.contact.company_name} · {s.to_email}</div></td>
              <td>{s.subject}</td>
              <td>{s.replies.map(r => <div key={r.id} className="small"><span className={`pill r-${r.classification}`}>{r.classification}</span> {r.snippet.slice(0, 120)}</div>)}</td>
              <td>
                <select value={s.contact.status} onChange={e => setStatus(s.contact.id, e.target.value)}>
                  <option value={s.contact.status}>{s.contact.status}</option>
                  {MANUAL.filter(m => m !== s.contact.status).map(m => <option key={m} value={m}>→ {m}</option>)}
                </select>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {rows.length === 0 && <p className="muted">No emails sent yet.</p>}
    </section>
  )
}
