export type Contact = {
  id: number; company_id: number; company_name: string | null; full_name: string | null
  first_name: string | null; title: string | null; role: string; email: string; email_source: string
  deliverability: 'valid' | 'likely' | 'unverified' | 'invalid'; confidence: number | null
  linkedin_url: string | null; status: string; notes: string | null
}

export type Fact = { claim: string; source_quote: string }

export type Research = {
  summary: string; product_details: string[]; likely_stack: string[]; engineering_challenges: string[]
  hiring_signals: string[]; facts: Fact[]; best_project: string; project_reason: string
}

export type Company = {
  id: number; name: string; domain: string | null; website: string | null; source: string
  source_url: string | null; funding_stage: string | null; funding_amount: string | null
  funding_date: string | null; location: string | null; status: string; filter_reason: string | null
  error: string | null; description: string | null; summary: string | null; created_at: string
  research?: Research | null; contacts?: Contact[]
  hunter: { searched_at: string; found: number; pattern: string | null } | null
}

export type Draft = {
  id: number; kind: 'initial' | 'followup'; subject: string; body: string; linkedin_note: string | null
  project_used: string | null; facts_used: string[] | null; warnings: string[]; status: string
  edited: boolean; force_unverified: boolean; error: string | null; created_at: string
  contact: Contact; company: Company; research: Research | null; attachment: string | null
}

export type Quota = { provider: string; operation: string; used: number; limit: number; disabled_reason: string | null }

export type Stats = {
  companies: number; companies_by_status: Record<string, number>; contacts_by_status: Record<string, number>
  drafts_pending: number; drafts_approved: number; emails_sent: number; companies_reached: number
  reply_rate: number | null; sent_today: number; daily_limit: number; in_send_window: boolean
  quotas: Quota[]; has_active_resume: boolean
  pipeline: { running: boolean; stage: string | null; started_at: string | null; finished_at: string | null; report: unknown; error: string | null }
  jobs: { id: string; next_run: string | null }[]
}

export type Sent = {
  id: number; kind: string; to_email: string; subject: string; sent_at: string; contact: Contact
  replies: { id: number; classification: string; snippet: string; received_at: string }[]
}

export type Suppression = { id: number; email: string | null; domain: string | null; reason: string; note: string | null; created_at: string }

export type Resume = { id: number; filename: string; is_active: boolean; created_at: string; name: string; projects: number; profile?: Record<string, unknown> }

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const init: RequestInit = { method }
  if (body instanceof FormData) init.body = body
  else if (body !== undefined) {
    init.body = JSON.stringify(body)
    init.headers = { 'Content-Type': 'application/json' }
  }
  const res = await fetch(`/api${path}`, init)
  if (!res.ok) {
    let msg = res.statusText
    try { msg = (await res.json()).detail ?? msg } catch { /* not json */ }
    throw new Error(typeof msg === 'string' ? msg : JSON.stringify(msg))
  }
  return res.json() as Promise<T>
}

export const api = {
  get: <T,>(p: string) => request<T>('GET', p),
  post: <T,>(p: string, b?: unknown) => request<T>('POST', p, b ?? {}),
  patch: <T,>(p: string, b: unknown) => request<T>('PATCH', p, b),
  put: <T,>(p: string, b: unknown) => request<T>('PUT', p, b),
  del: <T,>(p: string) => request<T>('DELETE', p),
  upload: <T,>(p: string, f: File) => { const fd = new FormData(); fd.append('file', f); return request<T>('POST', p, fd) },
}
