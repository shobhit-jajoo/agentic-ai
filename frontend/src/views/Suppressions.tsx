import { useCallback, useEffect, useState } from 'react'
import { api, type Suppression } from '../api'

export function Suppressions() {
  const [rows, setRows] = useState<Suppression[]>([])
  const [value, setValue] = useState('')
  const [err, setErr] = useState<string | null>(null)
  const load = useCallback(() => { api.get<Suppression[]>('/suppressions').then(setRows) }, [])
  useEffect(load, [load])

  const add = async () => {
    setErr(null)
    const v = value.trim()
    try { await api.post('/suppressions', v.includes('@') ? { email: v } : { domain: v }); setValue(''); load() }
    catch (e) { setErr((e as Error).message) }
  }
  const remove = async (id: number) => {
    setErr(null)
    try { await api.del(`/suppressions/${id}`); load() } catch (e) { setErr((e as Error).message) }
  }

  return (
    <section>
      <p className="muted">Nobody on this list is ever drafted or emailed. Opt-outs ("no", "stop") and rejections are added automatically and are permanent.</p>
      <div className="toolbar">
        <input placeholder="email@company.com or company.com" value={value} onChange={e => setValue(e.target.value)} />
        <button onClick={add} disabled={!value.trim()}>Add</button>
      </div>
      {err && <div className="banner error">{err}</div>}
      <table>
        <thead><tr><th>Email / domain</th><th>Reason</th><th>Note</th><th>Added</th><th /></tr></thead>
        <tbody>{rows.map(s => (
          <tr key={s.id}>
            <td><code>{s.email ?? `*@${s.domain}`}</code></td>
            <td><span className="pill">{s.reason}</span></td>
            <td className="small">{s.note}</td>
            <td className="small">{new Date(s.created_at).toLocaleDateString()}</td>
            <td>{['manual', 'bounce'].includes(s.reason) && <button className="small" onClick={() => remove(s.id)}>Remove</button>}</td>
          </tr>))}
        </tbody>
      </table>
    </section>
  )
}
