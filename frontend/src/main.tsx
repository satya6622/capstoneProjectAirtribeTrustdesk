import { useState, type FormEvent } from 'react'
import { createRoot } from 'react-dom/client'
import { BrowserRouter, Link, NavLink, Route, Routes, useNavigate, useParams } from 'react-router-dom'
import { QueryClient, QueryClientProvider, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { z } from 'zod'
import { zodResolver } from '@hookform/resolvers/zod'
import { useForm } from 'react-hook-form'
import { Bar, BarChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { ArrowLeft, ChartNoAxesColumn, Inbox, LogOut, ShieldCheck, Sparkles } from 'lucide-react'
import { Button } from './button'
import './styles.css'

type Triage = { category: string; priority: string; sentiment: string; escalate: boolean }
type Action = {
  id: string; status: string
  arguments: {order_id: string; amount: number; currency: string; reason: string}
  approval?: {by: string; decision: string}
  result?: {review_id: string}
}
type Analysis = {triage: Triage; reply?: string; citations?: string[]; recommended_actions: string[]}
type Report = {
  scores: Record<string, number>
  cases: {case_id: string; ticket_id: string; checks: Record<string, boolean>; guardrail: string}[]
  case_count: number
}
type Run = {
  id: string; kind: string; status: string
  trace: {
    total_ms?: number; queue_ms?: number; escalation_reason?: string
    retrieval?: {mode?: string; degraded?: string; reranker?: string; elapsed_ms?: number}
    ai?: {total_tokens?: number; total_tokens_complete: boolean; cost?: number; cost_complete: boolean
      calls: {model: string; latency_ms: number; fallback: boolean}[]}
    guardrail?: string; retrieved_document_ids?: string[]; evidence?: string; error?: string
    citation_sources?: {document_id: string; chunk_id: string; section: string; excerpt: string}[]
  }
  result?: Analysis | Report
}
type Ticket = {
  ticket_id: string; subject: string; body: string; channel: string; created_at: string; triage?: Triage; triage_run_id?: string
  customer?: {customer_id?: string; tier?: string; verified?: boolean}
  order?: {order_id?: string; status?: string; total?: number; currency?: string}
  runs?: Run[]; actions?: Action[]
}

const API_URL = import.meta.env.VITE_API_URL || '/api'
const queryClient = new QueryClient({defaultOptions: {queries: {retry: false}}})
const label = (value: string) => value.replaceAll('_', ' ')
const pending = (run: Run) => ['queued', 'running'].includes(run.status)

async function api<T>(path: string, data?: unknown): Promise<T> {
  const token = sessionStorage.getItem('token')
  const response = await fetch(`${API_URL}${path}`, {
    method: data === undefined ? 'GET' : 'POST',
    headers: {'Content-Type': 'application/json',
      ...(data !== undefined && /\/(triage|draft-reply)$/.test(path) && crypto.randomUUID
        ? {'Idempotency-Key': crypto.randomUUID()} : {}),
      ...(token ? {Authorization: `Bearer ${token}`} : {})},
    body: data === undefined ? undefined : JSON.stringify(data),
  })
  if (!response.ok) {
    const error = await response.json().catch(() => ({}))
    throw new Error(typeof error.detail === 'string' ? error.detail : `Request failed (${response.status})`)
  }
  return response.json()
}

function ErrorMessage({error}: {error: Error | null}) {
  return error && <p className="rounded-lg bg-red-50 p-3 text-sm text-red-900" role="alert">{error.message}</p>
}

const loginSchema = z.object({username: z.string().optional(), role: z.enum(['agent', 'manager']), password: z.string().min(1, 'Enter your password')})
type Credentials = z.infer<typeof loginSchema>

function SignIn({onLogin}: {onLogin: (role: string) => void}) {
  const {register, handleSubmit, formState: {errors}} = useForm<Credentials>({
    resolver: zodResolver(loginSchema), defaultValues: {role: 'agent'},
  })
  const login = useMutation({mutationFn: (credentials: Credentials) => api<{token: string}>('/auth/login', credentials),
    onSuccess: ({token}, {role}) => {
      sessionStorage.setItem('token', token)
      sessionStorage.setItem('role', role)
      onLogin(role)
    },
  })
  return <main className="grid min-h-screen place-items-center p-5">
    <form className="panel w-full max-w-sm space-y-5" onSubmit={handleSubmit((values) => login.mutate(values))}>
      <div className="brand text-teal-900"><ShieldCheck/> TrustDesk</div>
      <h1>Sign in</h1>
      <label className="field">Role<select {...register('role')}><option value="agent">Support agent</option>
        <option value="manager">Manager</option></select></label>
      <label className="field">Username (named accounts only)<input autoComplete="username" {...register('username')}/></label>
      <label className="field">Password<input type="password" autoComplete="current-password" {...register('password')}/></label>
      {errors.password && <p role="alert">{errors.password.message}</p>}
      <ErrorMessage error={login.error}/>
      <Button className="w-full" disabled={login.isPending}>Sign in</Button>
    </form>
  </main>
}

function Queue() {
  const [showForm, setShowForm] = useState(false)
  const navigate = useNavigate()
  const cache = useQueryClient()
  const list = useQuery({queryKey: ['tickets'], queryFn: () => api<Ticket[]>('/tickets')})
  const create = useMutation({
    mutationFn: (values: NewTicket) => api<Ticket>('/tickets', values),
    onSuccess: (ticket) => {
      void cache.invalidateQueries({queryKey: ['tickets']})
      navigate(`/tickets/${ticket.ticket_id}`)
    },
  })
  const {register, handleSubmit, reset, formState: {errors}} = useForm<NewTicket>({
    resolver: zodResolver(ticketSchema),
  })
  return <section className="space-y-5">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div><h1>Ticket queue</h1><p className="muted">Review customer requests and prepare policy-backed replies.</p></div>
      {!showForm && <Button onClick={() => setShowForm(true)}>New ticket</Button>}
    </div>
    {showForm && <form className="panel space-y-4" onSubmit={handleSubmit((values) => {
      if (!create.isPending) create.mutate(values)
    })}>
      <h2>New ticket</h2>
      <label className="field">Subject<input autoFocus maxLength={200} {...register('subject')}/></label>
      {errors.subject && <p role="alert">{errors.subject.message}</p>}
      <label className="field">Customer message<textarea rows={5} maxLength={10000} {...register('body')}/></label>
      {errors.body && <p role="alert">{errors.body.message}</p>}
      <ErrorMessage error={create.error}/>
      <div className="flex gap-3">
        <Button type="submit" disabled={create.isPending}>{create.isPending ? 'Creating…' : 'Create ticket'}</Button>
        <Button type="button" variant="outline" disabled={create.isPending} onClick={() => {
          reset()
          create.reset()
          setShowForm(false)
        }}>Cancel</Button>
      </div>
    </form>}
    <ErrorMessage error={list.error}/>
    {list.isPending && <p role="status">Loading tickets…</p>}
    <div className="divide-y divide-slate-200 rounded-xl border border-slate-200 bg-white">
      {list.data?.map((ticket) => <Link className="flex flex-wrap items-center justify-between gap-3 p-4 hover:bg-teal-50" key={ticket.ticket_id} to={`/tickets/${ticket.ticket_id}`}>
        <div><p className="font-semibold">{ticket.subject}</p><p className="muted capitalize">{ticket.ticket_id} · {ticket.channel}</p></div>
        <span className="pill">{ticket.triage ? `${label(ticket.triage.category)} · ${ticket.triage.priority}` : 'Open'}</span>
      </Link>)}
    </div>
  </section>
}

const ticketSchema = z.object({
  subject: z.string().trim().min(1, 'Enter a subject').max(200),
  body: z.string().trim().min(1, 'Enter the customer message').max(10000),
})
type NewTicket = z.infer<typeof ticketSchema>

function TicketView({role}: {role: string}) {
  const {id} = useParams()
  const cache = useQueryClient()
  const ticket = useQuery({
    queryKey: ['ticket', id], queryFn: () => api<Ticket>(`/tickets/${id}`),
    refetchInterval: (query) => query.state.data?.runs?.some(pending) ? 1000 : false,
  })
  const change = useMutation({mutationFn: ({path, data}: {path: string; data?: unknown}) => api(path, data ?? {}),
    onSuccess: () => {
      void cache.invalidateQueries({queryKey: ['ticket', id]})
      void cache.invalidateQueries({queryKey: ['tickets']})
    },
  })
  if (!ticket.data) return <><ErrorMessage error={ticket.error}/>{ticket.isPending && <p>Loading ticket…</p>}</>
  const value = ticket.data
  const runs = value.runs ?? []
  const busy = runs.some(pending) || change.isPending
  const requested = runs.some((run) => (!value.triage_run_id || value.triage_run_id === run.id) && (run.result as Analysis | undefined)?.recommended_actions?.includes('start_refund_review'))
  const action = value.actions?.[0]
  const start = (path: string, data?: unknown) => change.mutate({path, data})
  return <section className="space-y-5">
    <Link to="/" className="inline-flex items-center gap-2 text-sm font-semibold text-teal-800"><ArrowLeft size={16}/> Ticket queue</Link>
    <div>
      <p className="muted">{value.ticket_id} · {value.channel} · {new Date(value.created_at).toLocaleDateString()}</p>
      <h1>{value.subject}</h1>
    </div>
    <div className="grid gap-4 lg:grid-cols-[2fr_1fr]">
      <article className="panel space-y-3"><h2>Customer message</h2><p className="whitespace-pre-wrap">{value.body}</p></article>
      <aside className="panel space-y-2"><h2>Linked context</h2>
        {value.customer?.customer_id ? <>
          <p className="muted">Customer {value.customer.customer_id} · {value.customer.tier}</p>
          <p className="muted">Identity {value.customer.verified ? 'verified' : 'unverified'}</p>
        </> : <p className="muted">No linked customer</p>}
        <p className="muted">{value.order?.order_id ? `Order ${value.order.order_id} · ${value.order.status}` : 'No linked order'}</p>
      </aside>
    </div>
    <div className="flex flex-wrap items-center gap-3">
      <Button disabled={busy} variant="outline" onClick={() => start(`/tickets/${id}/triage`)}>Run triage</Button>
      <Button disabled={busy} onClick={() => start(`/tickets/${id}/draft-reply`)}><Sparkles size={16}/> Generate draft</Button>
      {busy && <span role="status" className="muted">Processing…</span>}
    </div>
    <ErrorMessage error={change.error || ticket.error}/>
    {value.triage && <article className="panel space-y-3"><h2>Triage</h2>
      <div className="flex flex-wrap gap-2">{[label(value.triage.category), `${value.triage.priority} priority`, value.triage.sentiment,
        value.triage.escalate ? 'Human review required' : 'Standard handling'].map((tag) => <span className="pill" key={tag}>{tag}</span>)}</div>
    </article>}
    {(requested || action) && <article className="panel space-y-3">
      <h2>Refund review</h2>
      {!action && <Button disabled={busy} onClick={() => start('/tool-actions', {ticket_id: id, idempotency_key: `refund-review:${id}`})}>Request approval</Button>}
      {action && <>
        <p><span className="pill">{action.status}</span> {action.arguments.currency} {action.arguments.amount.toLocaleString()} · {action.arguments.reason}</p>
        {action.approval && <p className="muted">Decision by {action.approval.by}</p>}
        {role === 'manager' && action.status === 'pending' && <div className="flex gap-2">
          <Button disabled={busy} onClick={() => start(`/tool-actions/${action.id}/approve`, {decision:'approve'})}>Approve</Button>
          <Button disabled={busy} variant="outline" onClick={() => start(`/tool-actions/${action.id}/approve`, {decision:'reject'})}>Reject</Button>
        </div>}
        {role === 'manager' && action.status === 'approved' && <Button disabled={busy} onClick={() => start(`/tool-actions/${action.id}/execute`)}>Start refund review</Button>}
        {action.result && <p>Review {action.result.review_id} is awaiting payment operations.</p>}
      </>}
    </article>}
    {runs.length > 0 && <div className="space-y-3"><h2>AI runs</h2>
      {[...runs].reverse().map((run) => {
        const result = run.result as Analysis | undefined
        return <article className="panel space-y-3" key={run.id}>
          <div className="flex justify-between gap-2"><h3 className="capitalize">{run.kind}</h3><span className="pill">{run.status}</span></div>
          {run.trace.error && <p role="alert">{run.trace.error}</p>}
          {result?.reply && <><p>{result.reply}</p><div className="flex flex-wrap gap-2">{result.citations?.map((citation) => <span className="pill" key={citation}>{citation}</span>)}</div></>}
          {result && <details><summary className="cursor-pointer text-sm font-semibold text-teal-800">Run trace</summary>
            <dl className="mt-2 space-y-1 text-sm"><div><dt>Run ID</dt><dd>{run.id}</dd></div>
              <div><dt>Guardrail</dt><dd>{run.trace.guardrail ? label(run.trace.guardrail) : '—'}</dd></div>
              {run.trace.total_ms != null && <div><dt>Elapsed</dt><dd>{run.trace.total_ms} ms · {run.trace.queue_ms ?? 0} ms queued</dd></div>}
              {run.trace.retrieval?.mode && <div><dt>Search</dt><dd>{label(run.trace.retrieval.mode)} · {run.trace.retrieval.reranker ?? 'cached'}
                {run.trace.retrieval.degraded && ' · ' + label(run.trace.retrieval.degraded)}</dd></div>}
              {run.trace.escalation_reason && <div><dt>Human review</dt><dd>{label(run.trace.escalation_reason)}</dd></div>}
              {run.trace.ai && <div><dt>Provider usage</dt><dd>{run.trace.ai.calls.length} calls · {run.trace.ai.total_tokens_complete ? run.trace.ai.total_tokens : 'unknown'} tokens · {run.trace.ai.cost_complete ? '$' + run.trace.ai.cost?.toFixed(6) : 'cost unavailable'}</dd></div>}
              {run.trace.ai?.calls.map((call, index) => <div key={index}><dt>{call.fallback ? 'Backup' : 'Model'}</dt><dd>{call.model} · {call.latency_ms} ms</dd></div>)}
              <div><dt>Retrieved</dt><dd>{run.trace.retrieved_document_ids?.join(', ') || '—'}</dd></div>
              <div><dt>Recommended actions</dt><dd>{result.recommended_actions.map(label).join(', ') || '—'}</dd></div>
            </dl>
            {run.trace.citation_sources?.map((source) => <details key={source.chunk_id} className="mt-2 text-sm">
              <summary className="cursor-pointer">{source.document_id} · {source.section}</summary>
              <p className="mt-1 whitespace-pre-wrap">{source.excerpt.split('\n').slice(1).join('\n').trim()}</p>
            </details>)}
          </details>}
        </article>
      })}
    </div>}
  </section>
}

function Evaluations() {
  const [id, setId] = useState(() => sessionStorage.getItem('evalRun') ?? '')
  const start = useMutation({mutationFn: (mode: 'triage' | 'draft') => api<Run>(`/eval-runs?mode=${mode}`, {}), onSuccess: (run) => {
    sessionStorage.setItem('evalRun', run.id)
    setId(run.id)
  }})
  const evalRun = useQuery({
    queryKey: ['eval', id], queryFn: () => api<Run>(`/eval-runs/${id}`), enabled: Boolean(id),
    refetchInterval: (query) => query.state.data && pending(query.state.data) ? 1000 : false,
  })
  const report = evalRun.data?.result as Report | undefined
  return <section className="space-y-5">
    <div className="flex flex-wrap items-center justify-between gap-4"><div><h1>Evaluations</h1>
      <p className="muted">Measure triage decisions or draft quality, citations, and groundedness.</p></div>
      <div className="flex gap-2">
        <Button disabled={start.isPending || !!evalRun.data && pending(evalRun.data)} onClick={() => start.mutate('draft')}>Evaluate drafts</Button>
        <Button variant="outline" disabled={start.isPending || !!evalRun.data && pending(evalRun.data)} onClick={() => start.mutate('triage')}>Evaluate triage</Button>
      </div>
    </div>
    <ErrorMessage error={start.error || evalRun.error}/>
    {evalRun.data && <p role="status">{evalRun.data.trace.error || `Evaluation ${evalRun.data.status}`}</p>}
    {report && <><article className="panel"><h2>{report.case_count} evaluation cases</h2>
      <div className="mt-4" style={{height: Math.max(320, Object.keys(report.scores).length * 32)}}><ResponsiveContainer width="100%" height="100%">
        <BarChart data={Object.entries(report.scores).map(([key, value]) => ({metric: label(key), percent: Math.round(value * 100)}))} layout="vertical">
          <XAxis type="number" domain={[0,100]} unit="%"/><YAxis type="category" dataKey="metric" width={170} tick={{fontSize: 12}}/>
          <Tooltip formatter={(value) => `${value}%`}/><Bar dataKey="percent" fill="#0f766e" radius={[0,4,4,0]}/>
        </BarChart>
      </ResponsiveContainer></div>
    </article><article className="panel divide-y divide-slate-200"><h2 className="pb-3">Case results</h2>
      {report.cases.map((item) => <div className="flex flex-wrap items-center justify-between gap-2 py-3" key={item.case_id}>
        <Link className="font-semibold text-teal-800" to={`/tickets/${item.ticket_id}`}>{item.case_id} · {item.ticket_id}</Link>
        <span className="pill">{Object.entries(item.checks).filter(([, passed]) => !passed)
          .map(([check]) => label(check)).join(', ') || 'Passed'} · {label(item.guardrail)}</span>
      </div>)}
    </article></>}
  </section>
}

function App() {
  const [role, setRole] = useState(() => sessionStorage.getItem('role') ?? '')
  function signOut(event: FormEvent) {
    event.preventDefault()
    sessionStorage.clear()
    queryClient.clear()
    setRole('')
  }
  if (!role) return <SignIn onLogin={setRole}/>
  return <>
    <header className="bg-[#102c29] text-white">
      <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-x-8 gap-y-3 px-5 py-4">
        <Link to="/" className="brand"><ShieldCheck/> TrustDesk</Link>
        <nav aria-label="Main navigation" className="flex flex-wrap items-center gap-2 text-sm">
          <NavLink end to="/" className="nav-link"><Inbox size={16}/> Tickets</NavLink>
          <NavLink to="/evaluations" className="nav-link"><ChartNoAxesColumn size={16}/> Evaluations</NavLink>
        </nav>
        <form className="ml-auto" onSubmit={signOut}><button className="nav-link" title="Sign out"><LogOut size={16}/> {label(role)} · Sign out</button></form>
      </div>
    </header>
    <main className="mx-auto max-w-6xl px-5 py-8"><Routes>
      <Route path="/" element={<Queue/>}/><Route path="/tickets/:id" element={<TicketView role={role}/>}/>
      <Route path="/evaluations" element={<Evaluations/>}/><Route path="*" element={<Link to="/">Return to ticket queue</Link>}/>
    </Routes></main>
  </>
}

createRoot(document.getElementById('root')!).render(<QueryClientProvider client={queryClient}><BrowserRouter><App/></BrowserRouter></QueryClientProvider>)
