import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Activity,
  AlertTriangle,
  Ambulance,
  CheckCircle2,
  ClipboardList,
  Crosshair,
  Download,
  Link2,
  LogOut,
  MapPin,
  Mic,
  PhoneCall,
  PhoneForwarded,
  Plus,
  Radio,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  SlidersHorizontal,
  Square,
  Star,
  UserCheck,
  Volume2,
} from 'lucide-react'
import TriageMap from './components/TriageMap.jsx'
import { DispatcherVoiceBridge, LiveAudioMonitor, encodeMonoWav16Bit } from './utils/audioTools.js'

const TOKEN_KEY = 'triage_central_token'

const PRESET_CALLS = [
  {
    id: 'critical_en',
    label: 'Critical Crash (EN)',
    payload: {
      phone_number: '+919822011223',
      language_code: 'en-IN',
      original_text: 'Major collision near FC Road signal, driver is unconscious and bleeding heavily!',
      english_text: 'Major collision near FC Road signal, driver is unconscious and bleeding heavily!',
      confidence: 0.96,
      duration_seconds: 2.1,
      landmark: 'FC Road Signal, Pune',
    },
  },
  {
    id: 'chest_hi',
    label: 'Heart Attack (HI)',
    payload: {
      phone_number: '+919811445566',
      language_code: 'hi-IN',
      original_text: 'मेरे पिताजी को सीने में बहुत तेज दर्द हो रहा है और सांस नहीं आ रही, कृपया जल्दी एम्बुलेंस भेजें',
      english_text: 'My father has severe chest pain and cannot breathe near Kothrud Depot, please send an ambulance fast',
      confidence: 0.93,
      duration_seconds: 2.4,
      landmark: 'Kothrud Depot, Pune',
    },
  },
  {
    id: 'accident_mr',
    label: 'Highway Accident (MR)',
    payload: {
      phone_number: '+919765009911',
      language_code: 'mr-IN',
      original_text: 'रस्त्यावर मोठा अपघात झाला आहे, रुग्ण बेशुद्ध आहे आणि खूप रक्तस्त्राव होत आहे',
      english_text: 'Serious road accident near Hinjewadi Phase 2, patient is unconscious with severe bleeding',
      confidence: 0.91,
      duration_seconds: 2.0,
      landmark: 'Hinjewadi Phase 2, Pune',
    },
  },
  {
    id: 'negated_en',
    label: 'Negated Check (EN)',
    payload: {
      phone_number: '+919890123456',
      language_code: 'en-IN',
      original_text: 'He is not unconscious and not bleeding, just mild fever asking for clinic hours',
      english_text: 'He is not unconscious and not bleeding, just mild fever asking for clinic hours',
      confidence: 0.95,
      duration_seconds: 1.8,
      landmark: 'Shivaji Nagar',
    },
  },
  {
    id: 'prank_flag',
    label: 'Prank / Flagged',
    payload: {
      phone_number: '+919900112233',
      language_code: 'en-IN',
      original_text: 'Haha wrong number pizza delivery haha joke call',
      english_text: 'Haha wrong number pizza delivery haha joke call',
      confidence: 0.58,
      duration_seconds: 1.4,
    },
  },
  {
    id: 'silent_call',
    label: 'Silent Call (Rule 1)',
    payload: {
      phone_number: '+919988776655',
      language_code: 'en-IN',
      silent: true,
      confidence: 0.3,
      duration_seconds: 0.25,
    },
  },
]

function levelBadgeClass(score, status) {
  if (status === 'DISPATCHED') return 'ok'
  if (score >= 85) return 'critical'
  if (score >= 65) return 'high'
  if (score >= 40) return 'medium'
  return 'low'
}

function severityRowClass(item) {
  if (item.status === 'DISPATCHED') return 'sev-dispatched'
  const score = item.medical_score ?? 0
  if (score >= 85) return 'sev-critical'
  if (score >= 65) return 'sev-high'
  if (score >= 40) return 'sev-medium'
  return ''
}

function formatWait(seconds) {
  const s = Math.max(0, Math.round(seconds || 0))
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  return `${m}m ${s % 60}s`
}

async function apiFetch(path, options = {}, token = '') {
  const headers = {
    'Content-Type': 'application/json',
    ...(options.headers || {}),
  }
  if (token) {
    headers.Authorization = `Bearer ${token}`
  }
  const response = await fetch(path, { ...options, headers })
  const text = await response.text()
  let data = {}
  try {
    data = text ? JSON.parse(text) : {}
  } catch {
    data = { detail: text }
  }
  if (!response.ok) {
    throw new Error(data.detail || `Request failed (${response.status})`)
  }
  return data
}

function DialogModal({ open, onClose, title, labelledBy, children, footer }) {
  const dialogRef = useRef(null)

  useEffect(() => {
    const dlg = dialogRef.current
    if (!dlg) return
    if (open && !dlg.open) {
      dlg.showModal()
    } else if (!open && dlg.open) {
      dlg.close()
    }
  }, [open])

  return (
    <dialog
      ref={dialogRef}
      className="tc-dialog"
      aria-labelledby={labelledBy}
      onCancel={(e) => {
        e.preventDefault()
        onClose()
      }}
      onClick={(e) => {
        if (e.target === dialogRef.current) onClose()
      }}
    >
      <div className="dialog-inner">
        <div className="dialog-head">
          <h2 id={labelledBy}>{title}</h2>
          <button type="button" className="btn btn-xs btn-ghost" onClick={onClose}>
            Close
          </button>
        </div>
        <div className="dialog-body">{children}</div>
        {footer && <div className="dialog-foot">{footer}</div>}
      </div>
    </dialog>
  )
}

export default function App() {
  const [token, setToken] = useState(() => localStorage.getItem(TOKEN_KEY) || '')
  const [user, setUser] = useState(null)
  const [authChecking, setAuthChecking] = useState(true)
  const [loginUser, setLoginUser] = useState('')
  const [loginPass, setLoginPass] = useState('')
  const [loginError, setLoginError] = useState('')

  const [health, setHealth] = useState(null)
  const [alerts, setAlerts] = useState([])
  const [queue, setQueue] = useState([])
  const [liveCalls, setLiveCalls] = useState([])
  const [callsMap, setCallsMap] = useState({})
  const [ambulances, setAmbulances] = useState([])
  const [patients, setPatients] = useState([])
  const [auditLogs, setAuditLogs] = useState([])
  const [recordings, setRecordings] = useState([])
  const [followups, setFollowups] = useState([])
  const [smsMessages, setSmsMessages] = useState([])
  const [voiceCallbacks, setVoiceCallbacks] = useState([])
  const [liveFeed, setLiveFeed] = useState([])
  const [listeningCallId, setListeningCallId] = useState('')
  const audioMonitorRef = useRef(null)
  const [humanTransfers, setHumanTransfers] = useState([])
  const [employees, setEmployees] = useState([])
  const [selectedEmployeePhone, setSelectedEmployeePhone] = useState('')
  const [activeBridgeCall, setActiveBridgeCall] = useState(null)
  const [bridgeMuted, setBridgeMuted] = useState(false)
  const bridgeRef = useRef(null)

  const [selectedId, setSelectedId] = useState('')
  const [queueFilter, setQueueFilter] = useState('all')
  const [autoRefresh, setAutoRefresh] = useState(true)
  const [toast, setToast] = useState('')

  // Location / Dispatch form states
  const [locLat, setLocLat] = useState('')
  const [locLon, setLocLon] = useState('')
  const [locLandmark, setLocLandmark] = useState('')
  const [pickOnMap, setPickOnMap] = useState(false)
  const [selectedAmbId, setSelectedAmbId] = useState('')
  const [shareLinkResult, setShareLinkResult] = useState(null)
  const [trackLinkResult, setTrackLinkResult] = useState(null)

  // Dialog states
  const [simModalOpen, setSimModalOpen] = useState(false)
  const [overrideModalOpen, setOverrideModalOpen] = useState(false)
  const [auditModalOpen, setAuditModalOpen] = useState(false)
  const [patientsModalOpen, setPatientsModalOpen] = useState(false)
  const [recordingsModalOpen, setRecordingsModalOpen] = useState(false)

  // Custom / Mic audio simulation form
  const [simPhone, setSimPhone] = useState('+919820012345')
  const [simLang, setSimLang] = useState('en-IN')
  const [simOrigText, setSimOrigText] = useState('')
  const [simEngText, setSimEngText] = useState('')
  const [simLandmark, setSimLandmark] = useState('')
  const [simPriority, setSimPriority] = useState(false)
  const [simListening, setSimListening] = useState(false)
  const [micRecording, setMicRecording] = useState(false)
  const micStateRef = useRef(null)

  // Override form
  const [ovrScore, setOvrScore] = useState(75)
  const [ovrReason, setOvrReason] = useState('')

  // VIP patient form
  const [vipPhone, setVipPhone] = useState('')
  const [vipName, setVipName] = useState('')

  const notify = useCallback((msg) => {
    setToast(msg)
  }, [])

  useEffect(() => {
    if (!toast) return
    const timer = setTimeout(() => setToast(''), 4200)
    return () => clearTimeout(timer)
  }, [toast])

  // Verify existing auth token on mount
  useEffect(() => {
    let cancelled = false
    async function verify() {
      if (!token) {
        if (!cancelled) {
          setUser(null)
          setAuthChecking(false)
        }
        return
      }
      try {
        const res = await apiFetch('/auth/me', {}, token)
        if (!cancelled) {
          setUser(res.user)
        }
      } catch {
        localStorage.removeItem(TOKEN_KEY)
        if (!cancelled) {
          setToken('')
          setUser(null)
        }
      } finally {
        if (!cancelled) setAuthChecking(false)
      }
    }
    verify()
    return () => {
      cancelled = true
    }
  }, [token])

  const loadDashboardData = useCallback(async () => {
    if (!token || !user) return
    try {
      const [h, al, q, lc, cAll, ambs, pts, logs, recs, fups, smsRes, cbRes, htRes, empRes] = await Promise.all([
        apiFetch('/health', {}, token),
        apiFetch('/alerts', {}, token),
        apiFetch('/queue?include_dispatched=true', {}, token),
        apiFetch('/calls/live', {}, token),
        apiFetch('/calls', {}, token),
        apiFetch('/ambulances', {}, token),
        apiFetch('/patients', {}, token),
        apiFetch('/audit-logs?limit=80', {}, token),
        apiFetch('/recordings?limit=100', {}, token),
        apiFetch('/followups', {}, token),
        apiFetch('/sms/messages?limit=60', {}, token),
        apiFetch('/voice-callbacks?limit=60', {}, token),
        apiFetch('/human-transfers', {}, token),
        apiFetch('/employees/active?include_inactive=true', {}, token).catch(() => ({ employees: [] })),
      ])
      setHealth(h)
      setAlerts(al.alerts || [])
      setQueue(q.items || [])
      setLiveCalls(lc.calls || [])
      setCallsMap(cAll.calls || {})
      setAmbulances(ambs.ambulances || [])
      setPatients(pts.patients || [])
      setAuditLogs(logs.logs || [])
      setRecordings(recs.recordings || [])
      setFollowups(fups.followups || [])
      setSmsMessages(smsRes.messages || [])
      setVoiceCallbacks(cbRes.callbacks || [])
      setHumanTransfers(htRes.transfers || [])
      const empList = empRes.employees || []
      setEmployees(empList)
      setSelectedEmployeePhone((prev) => {
        if (prev && empList.some((e) => e.phone_number === prev)) return prev
        const firstActive =
          empList.find((e) => e.active && e.phone_number) || empList.find((e) => e.phone_number)
        return firstActive?.phone_number || ''
      })
    } catch (err) {
      notify(`Refresh warning: ${err.message}`)
    }
  }, [token, user, notify])

  useEffect(() => {
    if (!user) return
    loadDashboardData()
    if (!autoRefresh) return
    const id = setInterval(loadDashboardData, 3000)
    return () => clearInterval(id)
  }, [user, autoRefresh, loadDashboardData])

  // Real-time WebSocket stream for word-by-word transcribing, alerts & call lifecycle
  useEffect(() => {
    if (!user || !token) return undefined
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    const ws = new WebSocket(`${proto}//${window.location.host}/ws/dashboard?token=${encodeURIComponent(token)}`)

    ws.onmessage = (evt) => {
      try {
        const msg = JSON.parse(evt.data)
        if (!msg || msg.event_type === 'ping' || msg.event_type === 'dashboard.connected') return
        if (
          msg.event_type === 'transcript.partial' ||
          msg.event_type === 'transcript.final' ||
          msg.event_type === 'call.started' ||
          msg.event_type === 'call.ended' ||
          msg.event_type === 'system.alert' ||
          msg.event_type === 'followup.alert' ||
          msg.event_type === 'queue.cleared' ||
          msg.event_type === 'fleet.updated' ||
          msg.event_type === 'sms.updated' ||
          msg.event_type === 'voice_callback.updated' ||
          msg.event_type === 'human_transfer.requested' ||
          msg.event_type === 'human_transfer.connected' ||
          msg.event_type === 'human_transfer.ended'
        ) {
          if (msg.event_type === 'transcript.partial') {
            setLiveFeed((prev) => {
              const withoutSamePartial = prev.filter(
                (item) => !(item.event_type === 'transcript.partial' && item.call_id === msg.call_id)
              )
              return [msg, ...withoutSamePartial].slice(0, 12)
            })
          } else if (msg.event_type === 'transcript.final') {
            setLiveFeed((prev) => {
              const withoutPartial = prev.filter(
                (item) => !(item.event_type === 'transcript.partial' && item.call_id === msg.call_id)
              )
              return [msg, ...withoutPartial].slice(0, 12)
            })
          } else if (msg.event_type === 'call.ended') {
            setLiveFeed((prev) => [
              msg,
              ...prev.filter(
                (item) => !(item.event_type === 'transcript.partial' && item.call_id === msg.call_id)
              ),
            ].slice(0, 12))
            if (audioMonitorRef.current && audioMonitorRef.current.callId === msg.call_id) {
              audioMonitorRef.current.stop()
              audioMonitorRef.current = null
              setListeningCallId('')
            }
            if (bridgeRef.current && bridgeRef.current.callId === msg.call_id) {
              bridgeRef.current.stop({ sendHangup: false })
              bridgeRef.current = null
              setActiveBridgeCall(null)
            }
            setHumanTransfers((prev) => prev.filter((t) => t.call_id !== msg.call_id))
            setLiveCalls((prev) => prev.filter((c) => c.call_id !== msg.call_id))
            notify(`Call ${msg.call_id} ended`)
          } else if (msg.event_type === 'queue.cleared') {
            setLiveFeed([])
            setHumanTransfers([])
            if (msg.mode === 'all') {
              if (audioMonitorRef.current) {
                audioMonitorRef.current.stop()
                audioMonitorRef.current = null
                setListeningCallId('')
              }
              if (bridgeRef.current) {
                bridgeRef.current.stop({ sendHangup: false })
                bridgeRef.current = null
                setActiveBridgeCall(null)
              }
              setSelectedId('')
            }
          } else if (
            msg.event_type !== 'fleet.updated' &&
            msg.event_type !== 'sms.updated' &&
            msg.event_type !== 'voice_callback.updated' &&
            msg.event_type !== 'human_transfer.connected' &&
            msg.event_type !== 'human_transfer.ended'
          ) {
            setLiveFeed((prev) => [msg, ...prev].slice(0, 12))
          }
          if (msg.event_type === 'call.started' && msg.call_id) {
            setSelectedId(`INC-${msg.call_id}`)
          }
          if (msg.event_type === 'human_transfer.requested') {
            setHumanTransfers((prev) => {
              const filtered = prev.filter((t) => t.call_id !== msg.call_id)
              return [msg, ...filtered]
            })
            notify(`Human transfer requested by ${msg.phone_number || msg.call_id}`)
          }
          if (msg.event_type === 'human_transfer.ended') {
            setHumanTransfers((prev) => prev.filter((t) => t.call_id !== msg.call_id))
            if (bridgeRef.current && bridgeRef.current.callId === msg.call_id) {
              bridgeRef.current.stop({ sendHangup: false })
              bridgeRef.current = null
            }
            setActiveBridgeCall((cur) => (cur?.call_id === msg.call_id ? null : cur))
          }
          if (msg.event_type === 'followup.alert' || msg.event_type === 'system.alert') {
            notify(msg.detail || 'New dispatcher alert')
          }
          loadDashboardData()
        }
      } catch {
        // Ignore malformed WS events
      }
    }

    return () => {
      ws.close()
    }
  }, [user, token, loadDashboardData, notify])

  useEffect(() => {
    return () => {
      if (audioMonitorRef.current) {
        audioMonitorRef.current.stop()
      }
      if (bridgeRef.current) {
        bridgeRef.current.stop({ sendHangup: false })
      }
    }
  }, [])

  // Auto-disconnect laptop audio/bridge immediately if the caller hung up or call was cleared
  useEffect(() => {
    const endedStates = new Set(['CLOSED', 'DISCONNECTED', 'TRANSFERRED'])
    if (listeningCallId) {
      const summary = callsMap[listeningCallId]
      const stillLive = liveCalls.some((c) => c.call_id === listeningCallId)
      if ((summary && endedStates.has(summary.state)) || (!summary && !stillLive)) {
        if (audioMonitorRef.current) {
          audioMonitorRef.current.stop()
          audioMonitorRef.current = null
        }
        setListeningCallId('')
      }
    }
    if (activeBridgeCall?.call_id) {
      const cid = activeBridgeCall.call_id
      const summary = callsMap[cid]
      const stillLive = liveCalls.some((c) => c.call_id === cid)
      if ((summary && endedStates.has(summary.state)) || (!summary && !stillLive)) {
        if (bridgeRef.current) {
          bridgeRef.current.stop({ sendHangup: false })
          bridgeRef.current = null
        }
        setActiveBridgeCall(null)
      }
    }
  }, [callsMap, liveCalls, listeningCallId, activeBridgeCall])

  // Select first incident automatically if none selected
  useEffect(() => {
    if (!selectedId && queue.length > 0) {
      setSelectedId(queue[0].incident_id)
    } else if (selectedId && queue.length > 0 && !queue.some((q) => q.incident_id === selectedId)) {
      setSelectedId(queue[0].incident_id)
    }
  }, [queue, selectedId])

  const selectedIncident = useMemo(
    () => queue.find((item) => item.incident_id === selectedId) || null,
    [queue, selectedId]
  )

  const selectedCallSummary = useMemo(() => {
    if (!selectedIncident) return null
    return callsMap[selectedIncident.call_id] || null
  }, [selectedIncident, callsMap])

  const selectedRecording = useMemo(() => {
    if (!selectedIncident) return null
    return recordings.find((r) => r.call_id === selectedIncident.call_id) || null
  }, [selectedIncident, recordings])

  const selectedFollowups = useMemo(() => {
    if (!selectedIncident) return []
    return followups.filter((f) => f.incident_id === selectedIncident.incident_id)
  }, [selectedIncident, followups])

  const selectedSmsMessages = useMemo(() => {
    if (!selectedIncident) return []
    return smsMessages.filter((m) => m.incident_id === selectedIncident.incident_id)
  }, [selectedIncident, smsMessages])

  const selectedVoiceCallbacks = useMemo(() => {
    if (!selectedIncident) return []
    return voiceCallbacks.filter((c) => c.incident_id === selectedIncident.incident_id)
  }, [selectedIncident, voiceCallbacks])

  const canModify = user?.role !== 'ReadOnly'

  // Sync location inputs and default ambulance when selection changes
  useEffect(() => {
    if (!selectedIncident) return
    setLocLat(selectedIncident.lat != null ? String(selectedIncident.lat) : '')
    setLocLon(selectedIncident.lon != null ? String(selectedIncident.lon) : '')
    setLocLandmark(selectedIncident.landmark || selectedIncident.location_text || '')
    setOvrScore(selectedIncident.medical_score ?? 50)
    setOvrReason('')
    setShareLinkResult(null)
    setTrackLinkResult(null)
    if (selectedIncident.nearest_ambulance?.id) {
      setSelectedAmbId(selectedIncident.nearest_ambulance.id)
    } else {
      const firstFree = ambulances.find((a) => Boolean(a.availability))
      setSelectedAmbId(firstFree ? firstFree.id : '')
    }
  }, [selectedIncident?.incident_id])

  const isRealExotelCall = (item) =>
    item?.call_id &&
    !item.call_id.startsWith('sim-') &&
    !item.call_id.startsWith('CA') &&
    !item.call_id.startsWith('mic-')

  const filteredQueue = useMemo(() => {
    return queue.filter((item) => {
      const score = item.medical_score ?? 0
      const closed = item.status === 'DISPATCHED' || item.status === 'COMPLETED'
      if (queueFilter === 'real') return isRealExotelCall(item)
      if (queueFilter === 'critical') return score >= 85 && !closed
      if (queueFilter === 'review') return item.needs_human_review && !closed
      if (queueFilter === 'dispatched') return closed
      return item.status !== 'COMPLETED'
    })
  }, [queue, queueFilter])

  const freeAmbulances = useMemo(
    () => ambulances.filter((a) => Boolean(a.availability)),
    [ambulances]
  )

  const metrics = useMemo(() => {
    const active = queue.filter((q) => q.status !== 'DISPATCHED' && q.status !== 'COMPLETED')
    const critical = active.filter((q) => (q.medical_score ?? 0) >= 85 || q.red_flag_override)
    const review = active.filter((q) => q.needs_human_review)
    return {
      live: liveCalls.length,
      critical: critical.length,
      review: review.length,
      waiting: active.length,
      freeAmb: freeAmbulances.length,
    }
  }, [queue, liveCalls, freeAmbulances])

  async function handleClearCalls(mode) {
    try {
      const res = await apiFetch(
        '/admin/clear-calls',
        { method: 'POST', body: JSON.stringify({ mode }) },
        token
      )
      if (mode === 'all') {
        if (audioMonitorRef.current) {
          audioMonitorRef.current.stop()
          audioMonitorRef.current = null
          setListeningCallId('')
        }
        if (bridgeRef.current) {
          bridgeRef.current.stop({ sendHangup: false })
          bridgeRef.current = null
          setActiveBridgeCall(null)
        }
        setHumanTransfers([])
        setLiveFeed([])
        setSelectedId('')
      }
      notify(`Cleared ${res.deleted_calls ?? 0} ${mode === 'all' ? '' : 'demo '}calls & refreshed queue`)
      await loadDashboardData()
    } catch (err) {
      notify(`Clear failed: ${err.message}`)
    }
  }

  async function handleClearLogs() {
    try {
      const res = await apiFetch('/admin/clear-logs', { method: 'POST' }, token)
      setLiveFeed([])
      notify(`Cleared ${res.deleted_logs ?? 0} audit entries & ${res.cleared_alerts ?? 0} alerts`)
      await loadDashboardData()
    } catch (err) {
      notify(`Clear logs failed: ${err.message}`)
    }
  }

  async function handleClearAlerts() {
    try {
      await apiFetch('/alerts/clear', { method: 'POST' }, token)
      notify('Cleared alert banner')
      await loadDashboardData()
    } catch (err) {
      notify(`Clear alerts failed: ${err.message}`)
    }
  }

  async function handleReleaseAmbulance(ambulanceId) {
    try {
      await apiFetch(`/ambulances/${ambulanceId}/release`, { method: 'POST', body: JSON.stringify({}) }, token)
      notify(`${ambulanceId} is now available again`)
      await loadDashboardData()
    } catch (err) {
      notify(`Release failed: ${err.message}`)
    }
  }

  async function handleReleaseAllAmbulances() {
    try {
      await apiFetch('/ambulances/release-all', { method: 'POST' }, token)
      notify('All ambulances are now free and available')
      await loadDashboardData()
    } catch (err) {
      notify(`Release all failed: ${err.message}`)
    }
  }

  async function handleDeleteCall(callId) {
    try {
      await apiFetch(`/calls/${callId}`, { method: 'DELETE' }, token)
      notify(`Deleted call ${callId}`)
      setSelectedId('')
      await loadDashboardData()
    } catch (err) {
      notify(`Delete failed: ${err.message}`)
    }
  }

  async function handleLogin(e) {
    e.preventDefault()
    setLoginError('')
    try {
      const res = await apiFetch('/auth/login', {
        method: 'POST',
        body: JSON.stringify({ username: loginUser, password: loginPass }),
      })
      localStorage.setItem(TOKEN_KEY, res.access_token)
      setToken(res.access_token)
      setUser(res.user)
    } catch (err) {
      setLoginError(err.message)
    }
  }

  async function handleLogout() {
    if (audioMonitorRef.current) {
      audioMonitorRef.current.stop()
      audioMonitorRef.current = null
      setListeningCallId('')
    }
    try {
      await apiFetch('/auth/logout', { method: 'POST' }, token)
    } catch {
      // Stateless logout
    }
    localStorage.removeItem(TOKEN_KEY)
    setToken('')
    setUser(null)
  }

  function toggleListenLive(callId) {
    if (listeningCallId === callId && audioMonitorRef.current) {
      audioMonitorRef.current.stop()
      audioMonitorRef.current = null
      setListeningCallId('')
      notify(`Stopped live audio monitor for ${callId}`)
      return
    }
    if (audioMonitorRef.current) {
      audioMonitorRef.current.stop()
    }
    const monitor = new LiveAudioMonitor({
      callId,
      token,
      onStateChange: (state) => {
        if (state === 'stopped') {
          setListeningCallId((prev) => (prev === callId ? '' : prev))
        }
      },
      onError: (msg) => notify(msg),
    })
    audioMonitorRef.current = monitor
    setListeningCallId(callId)
    monitor.start()
    notify(`Listening live to caller voice (${callId})`)
  }

  async function handleAnswerOnLaptop(transferInfo) {
    if (!transferInfo?.call_id) return
    if (audioMonitorRef.current) {
      audioMonitorRef.current.stop()
      audioMonitorRef.current = null
      setListeningCallId('')
    }
    if (bridgeRef.current) {
      bridgeRef.current.stop({ sendHangup: false })
      bridgeRef.current = null
    }
    try {
      const bridge = new DispatcherVoiceBridge({
        callId: transferInfo.call_id,
        token,
        onStateChange: (state) => {
          if (state === 'stopped') {
            setActiveBridgeCall((cur) => (cur?.call_id === transferInfo.call_id ? null : cur))
          }
        },
        onError: (msg) => notify(msg),
      })
      bridgeRef.current = bridge
      setBridgeMuted(false)
      setActiveBridgeCall(transferInfo)
      await bridge.start()
      notify(`2-Way Laptop Call connected with ${transferInfo.phone_number || transferInfo.call_id}`)
    } catch (err) {
      setActiveBridgeCall(null)
      notify(`Could not open laptop mic bridge: ${err.message}`)
    }
  }

  function toggleBridgeMute() {
    if (!bridgeRef.current) return
    const next = !bridgeMuted
    bridgeRef.current.setMuted(next)
    setBridgeMuted(next)
  }

  async function handleHangupLaptopBridge(callId) {
    if (bridgeRef.current) {
      bridgeRef.current.stop({ sendHangup: true })
      bridgeRef.current = null
    }
    setActiveBridgeCall(null)
    if (callId) {
      try {
        await apiFetch(`/calls/${callId}/human-bridge/hangup`, { method: 'POST' }, token)
      } catch {
        // Call may already have ended
      }
    }
    await loadDashboardData()
  }

  async function startMicCallRecording() {
    if (!navigator.mediaDevices?.getUserMedia) {
      notify('Microphone recording is unavailable in this browser.')
      return
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true })
      const audioCtx = new (window.AudioContext || window.webkitAudioContext)()
      const source = audioCtx.createMediaStreamSource(stream)
      const processor = audioCtx.createScriptProcessor(4096, 1, 1)
      const chunks = []
      processor.onaudioprocess = (event) => {
        const data = event.inputBuffer.getChannelData(0)
        chunks.push(new Float32Array(data))
      }
      source.connect(processor)
      processor.connect(audioCtx.destination)
      micStateRef.current = {
        stream,
        audioCtx,
        source,
        processor,
        chunks,
        inputSampleRate: audioCtx.sampleRate,
      }
      setMicRecording(true)
      notify('Recording caller voice from microphone... speak now, then click Stop & Transcribe')
    } catch (err) {
      notify(`Microphone access error: ${err.message}`)
    }
  }

  async function stopAndUploadMicRecording() {
    const state = micStateRef.current
    if (!state) return
    setMicRecording(false)
    micStateRef.current = null

    try {
      state.processor.disconnect()
      state.source.disconnect()
      state.stream.getTracks().forEach((t) => t.stop())
      await state.audioCtx.close()
    } catch {
      // Ignore cleanup errors
    }

    const totalLen = state.chunks.reduce((acc, c) => acc + c.length, 0)
    const merged = new Float32Array(totalLen)
    let offset = 0
    for (const c of state.chunks) {
      merged.set(c, offset)
      offset += c.length
    }
    const { wavBase64, durationSeconds } = encodeMonoWav16Bit(merged, state.inputSampleRate, 16000)

    try {
      const res = await apiFetch(
        '/calls/simulate-audio',
        {
          method: 'POST',
          body: JSON.stringify({
            phone_number: simPhone,
            language_code: simLang,
            wav_base64: wavBase64,
            fallback_text: simOrigText,
            landmark: simLandmark,
            priority_customer: simPriority,
          }),
        },
        token
      )
      setSimModalOpen(false)
      notify(`Uploaded ${durationSeconds}s mic call (${res.call_id}) — audio saved & transcribed!`)
      await loadDashboardData()
      if (res.incident?.incident_id) {
        setSelectedId(res.incident.incident_id)
      }
    } catch (err) {
      notify(`Mic upload failed: ${err.message}`)
    }
  }

  async function handleTriggerFollowup(incidentId, body = {}) {
    try {
      const res = await apiFetch(
        `/incidents/${incidentId}/followup`,
        { method: 'POST', body: JSON.stringify(body) },
        token
      )
      notify(`Follow-up status: ${res.followup.status}`)
      await loadDashboardData()
    } catch (err) {
      notify(`Follow-up error: ${err.message}`)
    }
  }

  async function triggerPresetCall(preset) {
    try {
      const res = await apiFetch(
        '/calls/simulate',
        { method: 'POST', body: JSON.stringify(preset.payload) },
        token
      )
      notify(`Ingested ${preset.label} (${res.call_id})`)
      await loadDashboardData()
      if (res.incident?.incident_id) {
        setSelectedId(res.incident.incident_id)
      }
    } catch (err) {
      notify(`Simulation failed: ${err.message}`)
    }
  }

  async function handleCustomSimulate(e) {
    e.preventDefault()
    try {
      const res = await apiFetch(
        '/calls/simulate',
        {
          method: 'POST',
          body: JSON.stringify({
            phone_number: simPhone,
            language_code: simLang,
            original_text: simOrigText,
            english_text: simEngText || simOrigText,
            landmark: simLandmark,
            priority_customer: simPriority,
            confidence: 0.94,
            duration_seconds: 2.0,
          }),
        },
        token
      )
      setSimModalOpen(false)
      setSimOrigText('')
      setSimEngText('')
      setSimLandmark('')
      notify(`Test call ingested (${res.call_id})`)
      await loadDashboardData()
      if (res.incident?.incident_id) setSelectedId(res.incident.incident_id)
    } catch (err) {
      notify(`Error: ${err.message}`)
    }
  }

  function startBrowserDictation() {
    const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition
    if (!SpeechRec) {
      notify('Browser speech recognition is unavailable in this browser; type text instead.')
      return
    }
    const rec = new SpeechRec()
    rec.lang = simLang || 'en-IN'
    rec.interimResults = false
    setSimListening(true)
    rec.onresult = (event) => {
      const transcript = event.results?.[0]?.[0]?.transcript || ''
      setSimOrigText((prev) => (prev ? `${prev} ${transcript}` : transcript))
      if (!simEngText) setSimEngText(transcript)
    }
    rec.onerror = () => setSimListening(false)
    rec.onend = () => setSimListening(false)
    rec.start()
  }

  async function handleSendLocationLink() {
    if (!selectedIncident) return
    try {
      const res = await apiFetch(
        `/calls/${selectedIncident.call_id}/location-link`,
        { method: 'POST' },
        token
      )
      setShareLinkResult(res)
      notify(`Location SMS status: ${res.sms_status}`)
    } catch (err) {
      notify(`Location link failed: ${err.message}`)
    }
  }

  async function handleCreateTrackingLink() {
    if (!selectedIncident) return
    try {
      const res = await apiFetch(
        `/incidents/${selectedIncident.incident_id}/tracking-link`,
        { method: 'POST', body: JSON.stringify({ ttl_seconds: 3600 }) },
        token
      )
      setTrackLinkResult(res)
      notify('Created private live tracking link (/track/...)')
    } catch (err) {
      notify(`Tracking link failed: ${err.message}`)
    }
  }

  async function handleSendDltSms(templateKey) {
    if (!selectedIncident) return
    try {
      const res = await apiFetch(
        '/sms/send',
        {
          method: 'POST',
          body: JSON.stringify({
            incident_id: selectedIncident.incident_id,
            template_key: templateKey,
          }),
        },
        token
      )
      notify(`Queued ${templateKey} SMS (${res.sms?.id || 'bg'})`)
      await loadDashboardData()
    } catch (err) {
      notify(`SMS queue error: ${err.message}`)
    }
  }

  async function handleRetrySms(smsId) {
    try {
      await apiFetch(`/sms/messages/${smsId}/retry`, { method: 'POST' }, token)
      notify(`Re-queued SMS ${smsId}`)
      await loadDashboardData()
    } catch (err) {
      notify(`Retry failed: ${err.message}`)
    }
  }

  async function handleStartVoiceCallback(purpose) {
    if (!selectedIncident) return
    try {
      const res = await apiFetch(
        `/incidents/${selectedIncident.incident_id}/voice-callback`,
        { method: 'POST', body: JSON.stringify({ purpose }) },
        token
      )
      notify(`AI voice callback (${purpose}) ${res.status}: ${res.callback?.id || ''}`)
      await loadDashboardData()
    } catch (err) {
      notify(`Voice callback failed: ${err.message}`)
    }
  }

  async function handleConfirmCancel() {
    if (!selectedIncident) return
    try {
      await apiFetch(
        `/incidents/${selectedIncident.incident_id}/confirm-cancel`,
        {
          method: 'POST',
          body: JSON.stringify({
            dispatcher_name: user?.display_name || user?.username || 'Dispatcher',
            reason: 'Dispatcher confirmed caller arranged own transport',
          }),
        },
        token
      )
      notify(`Confirmed cancellation for ${selectedIncident.incident_id}`)
      await loadDashboardData()
    } catch (err) {
      notify(`Cancel confirm failed: ${err.message}`)
    }
  }

  async function handleSaveLocation(e) {
    e.preventDefault()
    if (!selectedIncident) return
    try {
      await apiFetch(
        `/incidents/${selectedIncident.incident_id}/location`,
        {
          method: 'POST',
          body: JSON.stringify({
            lat: locLat !== '' ? Number(locLat) : null,
            lon: locLon !== '' ? Number(locLon) : null,
            landmark: locLandmark,
            location_text: locLandmark,
            dispatcher_name: user?.display_name || user?.username || 'Dispatcher',
          }),
        },
        token
      )
      setPickOnMap(false)
      notify(`Updated location for ${selectedIncident.incident_id}`)
      await loadDashboardData()
    } catch (err) {
      notify(`Location update failed: ${err.message}`)
    }
  }

  async function handleConfirmDispatch() {
    if (!selectedIncident || !selectedAmbId) return
    try {
      await apiFetch(
        `/incidents/${selectedIncident.incident_id}/dispatch`,
        {
          method: 'POST',
          body: JSON.stringify({
            ambulance_id: selectedAmbId,
            dispatcher_name: user?.display_name || user?.username || 'Dispatcher',
          }),
        },
        token
      )
      notify(`Dispatched ${selectedAmbId} to ${selectedIncident.incident_id}`)
      await loadDashboardData()
    } catch (err) {
      notify(`Dispatch blocked: ${err.message}`)
    }
  }

  async function handleSubmitOverride(e) {
    e.preventDefault()
    if (!selectedIncident) return
    try {
      await apiFetch(
        `/incidents/${selectedIncident.incident_id}/override`,
        {
          method: 'POST',
          body: JSON.stringify({
            new_score: Number(ovrScore),
            reason: ovrReason.trim() || 'Dispatcher manual review',
            dispatcher_name: user?.display_name || user?.username || 'Dispatcher',
          }),
        },
        token
      )
      setOverrideModalOpen(false)
      notify(`Override saved for ${selectedIncident.incident_id}`)
      await loadDashboardData()
    } catch (err) {
      notify(`Override failed: ${err.message}`)
    }
  }

  async function handleTransferCall(callId) {
    try {
      await apiFetch(
        `/calls/${callId}/transfer`,
        { method: 'POST', body: JSON.stringify({ reason: 'Dispatcher manual human pickup' }) },
        token
      )
      notify(`Human transfer triggered for ${callId}`)
      await loadDashboardData()
    } catch (err) {
      notify(`Transfer failed: ${err.message}`)
    }
  }

  async function handleTransferToEmployee(callId, targetPhone, employeeName) {
    if (!callId || !targetPhone) {
      notify('Select an active employee phone number first')
      return
    }
    try {
      const res = await apiFetch(
        `/calls/${callId}/transfer`,
        {
          method: 'POST',
          body: JSON.stringify({
            target: targetPhone,
            employee_name: employeeName || '',
            mode: 'pstn',
            reason: employeeName
              ? `Transferred to active employee ${employeeName}`
              : 'Transferred to active employee',
          }),
        },
        token
      )
      notify(`Transferring call to ${employeeName || targetPhone} (${res.transfer_target || targetPhone})`)
      await loadDashboardData()
    } catch (err) {
      notify(`Employee transfer failed: ${err.message}`)
    }
  }

  async function handleAddVipPatient(e) {
    e.preventDefault()
    try {
      await apiFetch(
        '/patients',
        {
          method: 'POST',
          body: JSON.stringify({
            phone_number: vipPhone,
            name: vipName,
            priority_flag: true,
          }),
        },
        token
      )
      setVipPhone('')
      setVipName('')
      notify('Registered VIP priority patient record')
      await loadDashboardData()
    } catch (err) {
      notify(`Failed to save patient: ${err.message}`)
    }
  }

  if (authChecking) {
    return (
      <div className="login-shell">
        <div className="login-card">
          <p className="muted">Verifying dispatcher session...</p>
        </div>
      </div>
    )
  }

  if (!user) {
    return (
      <div className="login-shell">
        <form className="login-card" onSubmit={handleLogin}>
          <div className="login-brand">
            <div className="brand-mark">
              <Ambulance size={22} />
            </div>
            <div>
              <h1>Triage Central</h1>
              <p>112 Emergency Dispatch &amp; AI Triage Console</p>
            </div>
          </div>

          <div className="field">
            <label htmlFor="login-username">Dispatcher Username</label>
            <input
              id="login-username"
              className="input"
              value={loginUser}
              onChange={(e) => setLoginUser(e.target.value)}
              placeholder="dispatcher"
              autoComplete="username"
              required
            />
          </div>

          <div className="field">
            <label htmlFor="login-password">Password</label>
            <input
              id="login-password"
              type="password"
              className="input"
              value={loginPass}
              onChange={(e) => setLoginPass(e.target.value)}
              placeholder="Enter password"
              autoComplete="current-password"
              required
            />
          </div>

          {loginError && <p className="error-text">{loginError}</p>}

          <div style={{ display: 'flex', flexDirection: 'column', gap: '0.55rem', marginTop: '1rem' }}>
            <button type="submit" className="btn btn-primary btn-full">
              <ShieldCheck size={16} /> Sign In to Dispatch Console
            </button>
            <div style={{ display: 'flex', gap: '0.4rem', flexWrap: 'wrap' }}>
              <button
                type="button"
                className="btn btn-ghost btn-xs"
                style={{ flex: '1 1 120px' }}
                onClick={() => {
                  setLoginUser('dispatcher')
                  setLoginPass('triage112-demo')
                }}
              >
                Dispatcher Demo
              </button>
              <button
                type="button"
                className="btn btn-ghost btn-xs"
                style={{ flex: '1 1 120px' }}
                onClick={() => {
                  setLoginUser('supervisor')
                  setLoginPass('supervisor112-demo')
                }}
              >
                Supervisor Demo
              </button>
              <button
                type="button"
                className="btn btn-ghost btn-xs"
                style={{ flex: '1 1 120px' }}
                onClick={() => {
                  setLoginUser('auditor')
                  setLoginPass('auditor112-demo')
                }}
              >
                Read-Only Auditor
              </button>
            </div>
          </div>
        </form>
      </div>
    )
  }

  const filterLayers = selectedCallSummary?.filter_layers || []
  const transcriptEvents = selectedCallSummary?.transcript_events || []

  return (
    <div className="app-shell">
      {/* Top Command Bar */}
      <header className="topbar">
        <div className="topbar-left">
          <div className="brand-mark">
            <Ambulance size={21} />
          </div>
          <div className="topbar-title">
            <h1>Triage Central Dispatch</h1>
            <span>Phase 7 Console &bull; Real-Time Exotel + Sarvam + 7-Layer Triage</span>
          </div>
          <div className="status-pills">
            <span className={`pill ${health?.sarvam_configured ? 'ok' : ''}`}>
              Sarvam STT {health?.sarvam_configured ? 'Ready' : 'Sim/Fallback'}
            </span>
            <span className={`pill ${health?.gemini_configured ? 'ok' : ''}`}>
              Gemini {health?.gemini_configured ? 'Active' : 'Rule Engine'}
            </span>
            <span className="pill ok">DB: {health?.database_backend || 'SQLite'}</span>
          </div>
        </div>

        <div className="topbar-right">
          {canModify && (
            <button
              type="button"
              className="btn btn-primary btn-xs"
              onClick={() => setSimModalOpen(true)}
            >
              <Plus size={14} /> New / Mic Call
            </button>
          )}
          <button
            type="button"
            className="btn btn-ghost btn-xs"
            onClick={() => setRecordingsModalOpen(true)}
          >
            <Volume2 size={14} /> Recordings ({recordings.length})
          </button>
          <button
            type="button"
            className="btn btn-ghost btn-xs"
            onClick={() => setPatientsModalOpen(true)}
          >
            <Star size={14} /> VIP Callers ({patients.length})
          </button>
          <button
            type="button"
            className="btn btn-ghost btn-xs"
            onClick={() => setAuditModalOpen(true)}
          >
            <ClipboardList size={14} /> Audit Log ({auditLogs.length})
          </button>
          <button
            type="button"
            className={`btn btn-xs ${autoRefresh ? 'btn-ok' : 'btn-ghost'}`}
            onClick={() => setAutoRefresh((v) => !v)}
          >
            <Activity size={14} /> {autoRefresh ? 'Live 3s + WS' : 'Paused'}
          </button>
          <button type="button" className="btn btn-ghost btn-xs" onClick={loadDashboardData}>
            <RefreshCw size={14} /> Refresh
          </button>
          <span className="pill">
            <UserCheck size={13} /> {user.display_name} ({user.role})
          </span>
          <button type="button" className="btn btn-ghost btn-xs" onClick={handleLogout}>
            <LogOut size={14} /> Logout
          </button>
        </div>
      </header>

      {/* KPI Metrics */}
      <section className="kpi-grid" aria-label="Dispatch metrics">
        <div className="kpi-card ok">
          <div>
            <div className="kpi-label">Live Streaming Calls</div>
            <div className="kpi-value">{metrics.live}</div>
          </div>
          <PhoneCall size={22} />
        </div>
        <div className="kpi-card critical">
          <div>
            <div className="kpi-label">Critical / Red-Flag</div>
            <div className="kpi-value">{metrics.critical}</div>
          </div>
          <AlertTriangle size={22} />
        </div>
        <div className="kpi-card warn">
          <div>
            <div className="kpi-label">Human Review Flagged</div>
            <div className="kpi-value">{metrics.review}</div>
          </div>
          <ShieldAlert size={22} />
        </div>
        <div className="kpi-card">
          <div>
            <div className="kpi-label">Awaiting Dispatch</div>
            <div className="kpi-value">{metrics.waiting}</div>
          </div>
          <Activity size={22} />
        </div>
        <div className="kpi-card ok">
          <div>
            <div className="kpi-label">Free Ambulances</div>
            <div className="kpi-value">
              {metrics.freeAmb} / {ambulances.length}
            </div>
          </div>
          <Ambulance size={22} />
        </div>
      </section>

      {/* Safety Rule 4 Alerts */}
      {alerts.length > 0 && (
        <div className="alert-banner" role="alert">
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
            <AlertTriangle size={18} color="#fca5a5" />
            <strong>System Alert ({alerts.length}):</strong>
            <span>
              [{alerts[alerts.length - 1].source}] {alerts[alerts.length - 1].detail}
            </span>
          </div>
          <div style={{ display: 'flex', gap: '0.4rem', alignItems: 'center' }}>
            <span className="pill critical">Human Routing Required</span>
            {canModify && (
              <button type="button" className="btn btn-xs btn-ghost" onClick={handleClearAlerts}>
                Clear Alerts
              </button>
            )}
          </div>
        </div>
      )}

      {/* Quick One-Click Test Scenarios */}
      <section className="quick-sim-bar" aria-label="Quick test call presets">
        <span className="quick-sim-label">Quick Test Scenarios:</span>
        {PRESET_CALLS.map((preset) => (
          <button
            key={preset.id}
            type="button"
            className="btn btn-ghost btn-xs"
            onClick={() => triggerPresetCall(preset)}
          >
            {preset.label}
          </button>
        ))}
      </section>

      {/* Live Streaming Calls & Real-Time Transcribing Strip */}
      {(liveCalls.length > 0 || liveFeed.length > 0) && (
        <section className="live-calls-strip" aria-label="Active live calls">
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: '0.4rem' }}>
            <strong style={{ fontSize: '0.88rem' }}>
              LIVE INCOMING STREAMS ({liveCalls.length}) &amp; REAL-TIME TRANSCRIBING
            </strong>
            <span className="pill ok">Exotel AgentStream + Sarvam Realtime WS</span>
          </div>
          {liveCalls.length > 0 && (
            <div className="live-call-cards">
              {liveCalls.map((call) => {
                const isListening = listeningCallId === call.call_id
                return (
                  <div key={call.call_id} className="live-call-card">
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                      <strong>{call.from || 'Unknown Caller'}</strong>
                      <span className="pill critical">Score {call.urgency_score}</span>
                    </div>
                    <div className="muted" style={{ fontSize: '0.75rem', marginTop: '0.2rem' }}>
                      Lang: {call.detected_language || 'detecting...'} &bull; {call.audio_duration_seconds}s streamed &bull; {call.sample_rate}Hz
                    </div>
                    <p style={{ margin: '0.35rem 0', fontSize: '0.82rem' }}>
                      {call.english_transcript || call.original_transcript || 'Listening for speech...'}
                    </p>
                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.4rem', marginTop: '0.4rem' }}>
                      <button
                        type="button"
                        className={`btn btn-xs ${isListening ? 'btn-danger' : 'btn-ok'}`}
                        onClick={() => toggleListenLive(call.call_id)}
                      >
                        {isListening ? <Square size={12} /> : <Radio size={12} />}
                        {isListening ? 'Stop Listening' : 'Listen Live Voice'}
                      </button>
                      <button
                        type="button"
                        className="btn btn-xs btn-ghost"
                        onClick={() => {
                          const match = queue.find((q) => q.call_id === call.call_id)
                          setSelectedId(match ? match.incident_id : `INC-${call.call_id}`)
                        }}
                      >
                        Inspect
                      </button>
                      {canModify && (
                        <button
                          type="button"
                          className="btn btn-xs btn-warn"
                          onClick={() => handleTransferCall(call.call_id)}
                        >
                          <PhoneForwarded size={13} /> Transfer Human
                        </button>
                      )}
                    </div>
                  </div>
                )
              })}
            </div>
          )}
          {liveFeed.length > 0 && (
            <div className="live-feed-box">
              {liveFeed.slice(0, 6).map((evt, idx) => (
                <div key={idx} style={{ marginBottom: '0.2rem' }}>
                  <span className="mono pill" style={{ padding: '0.05rem 0.4rem', marginRight: '0.4rem' }}>
                    {evt.event_type}
                  </span>
                  <span className="mono muted">{evt.call_id || ''}</span>{' '}
                  <span>
                    {evt.english_text || evt.original_text || evt.detail || (evt.from ? `Caller ${evt.from}` : '')}
                  </span>
                  {evt.triage?.urgency_score != null && (
                    <strong style={{ marginLeft: '0.4rem' }}>[Score {evt.triage.urgency_score}]</strong>
                  )}
                </div>
              ))}
            </div>
          )}
        </section>
      )}

      {/* Main 3-Column Dispatcher Workspace */}
      <main className="workspace-grid">
        {/* Column 1: Priority Queue */}
        <section className="panel" aria-label="Priority Queue">
          <div className="panel-header">
            <h2>
              <Activity size={17} /> Priority Queue ({filteredQueue.length})
            </h2>
            {canModify && (
              <div style={{ display: 'flex', gap: '0.35rem', flexWrap: 'wrap' }}>
                <button
                  type="button"
                  className="btn btn-xs btn-ghost"
                  onClick={() => handleClearCalls('demo')}
                  title="Remove test/demo calls while keeping real Exotel phone calls"
                >
                  Clear Demo Calls
                </button>
                <button
                  type="button"
                  className="btn btn-xs btn-danger"
                  onClick={() => handleClearCalls('all')}
                  title="Clear entire call queue and free all ambulances"
                >
                  Clear All
                </button>
              </div>
            )}
          </div>

          <div className="filter-tabs">
            {[
              ['all', 'All Queue'],
              ['real', 'Exotel Phone'],
              ['critical', 'Critical'],
              ['review', 'Needs Review'],
              ['dispatched', 'Dispatched'],
            ].map(([key, label]) => (
              <button
                key={key}
                type="button"
                className={`tab-btn ${queueFilter === key ? 'active' : ''}`}
                onClick={() => setQueueFilter(key)}
              >
                {label}
              </button>
            ))}
          </div>

          <div className="queue-list">
            {filteredQueue.length === 0 ? (
              <p className="muted" style={{ fontSize: '0.84rem' }}>
                No calls match this filter yet. Click a Quick Test Scenario above or dial your Exotel number.
              </p>
            ) : (
              filteredQueue.map((item, idx) => {
                const isSelected = item.incident_id === selectedId
                const score = item.medical_score ?? 0
                return (
                  <button
                    key={item.incident_id}
                    type="button"
                    className={`queue-item ${severityRowClass(item)} ${isSelected ? 'selected' : ''}`}
                    onClick={() => setSelectedId(item.incident_id)}
                  >
                    <div className="queue-item-top">
                      <div>
                        <div style={{ fontWeight: 700, fontSize: '0.9rem' }}>
                          #{idx + 1} &bull; {item.phone_number}
                        </div>
                        <div className="muted mono" style={{ fontSize: '0.72rem' }}>
                          {item.incident_id} &bull; {item.detected_language || 'en-IN'}
                        </div>
                      </div>
                      <div className="queue-score-box">
                        <div className="queue-score">{score}</div>
                        <span className={`pill ${levelBadgeClass(score, item.status)}`}>
                          {item.status === 'DISPATCHED' ? 'DISPATCHED' : item.urgency_level || 'URGENCY'}
                        </span>
                      </div>
                    </div>

                    <div className="queue-meta-row">
                      <span>Wait: {formatWait(item.waiting_seconds)}</span>
                      {item.medical_level && (
                        <span className={`pill ${item.medical_level === 1 ? 'critical' : item.medical_level === 2 ? 'high' : item.medical_level === 3 ? 'medium' : 'low'}`}>
                          Level {item.medical_level}
                        </span>
                      )}
                      {isRealExotelCall(item) && <span className="pill ok">EXOTEL PHONE</span>}
                      {item.escalate_108 && <span className="pill critical">108 ESCALATE</span>}
                      {item.red_flag_override && <span className="pill critical">RED FLAG</span>}
                      {item.needs_human_review && <span className="pill medium">HUMAN REVIEW</span>}
                      {item.priority_customer && <span className="pill vip">VIP TIE-BREAK</span>}
                      {item.human_overridden && <span className="pill">OVERRIDDEN</span>}
                      {item.assigned_ambulance_id && (
                        <span className="pill ok">{item.assigned_ambulance_id}</span>
                      )}
                    </div>

                    <div
                      className="muted"
                      style={{
                        fontSize: '0.78rem',
                        marginTop: '0.35rem',
                        whiteSpace: 'nowrap',
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                      }}
                    >
                      {item.english_transcript || item.original_transcript || '(No speech transcript yet)'}
                    </div>
                  </button>
                )
              })
            )}
          </div>
        </section>

        {/* Column 2: Selected Incident Inspector, Transcripts, 7-Layer Flags, Overrides & Dispatch */}
        <section className="panel" aria-label="Incident Details & Dispatcher Controls">
          {!selectedIncident ? (
            <p className="muted">Select an incident from the Priority Queue to inspect transcripts, flags, and dispatch.</p>
          ) : (
            <div className="inspector-stack">
              {/* Hero Header */}
              <div className="score-hero">
                <div style={{ display: 'flex', alignItems: 'center', gap: '0.75rem' }}>
                  <div
                    className="score-circle"
                    style={{
                      background:
                        (selectedIncident.medical_score ?? 0) >= 85
                          ? 'var(--critical)'
                          : (selectedIncident.medical_score ?? 0) >= 65
                            ? 'var(--high)'
                            : (selectedIncident.medical_score ?? 0) >= 40
                              ? '#ca8a04'
                              : '#0284c7',
                    }}
                  >
                    {selectedIncident.medical_score ?? 0}
                  </div>
                  <div>
                    <div style={{ fontWeight: 800, fontSize: '1.05rem' }}>
                      {selectedIncident.phone_number}{' '}
                      {selectedIncident.priority_customer && (
                        <span className="pill vip" style={{ marginLeft: '0.35rem' }}>
                          VIP Tie-Break
                        </span>
                      )}
                    </div>
                    <div className="muted mono" style={{ fontSize: '0.76rem' }}>
                      Call: {selectedIncident.call_id} &bull; Level {selectedIncident.medical_level || '-'} &bull; Wait: {formatWait(selectedIncident.waiting_seconds)} &bull; ETA: {selectedIncident.eta_range || 'Estimating'}
                    </div>
                    {selectedCallSummary && (
                      <div className="muted" style={{ fontSize: '0.75rem', marginTop: '0.15rem' }}>
                        Rule Score: {selectedCallSummary.rule_urgency_score}
                        {selectedCallSummary.llm_urgency_score != null
                          ? ` | Gemini LLM: ${selectedCallSummary.llm_urgency_score} (raise-only)`
                          : ''}
                      </div>
                    )}
                  </div>
                </div>

                <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.4rem' }}>
                  {canModify && (
                    <>
                      <button
                        type="button"
                        className="btn btn-ghost btn-xs"
                        onClick={() => setOverrideModalOpen(true)}
                      >
                        <SlidersHorizontal size={14} /> Override Score
                      </button>
                      <button
                        type="button"
                        className="btn btn-danger btn-xs"
                        onClick={() => handleDeleteCall(selectedIncident.call_id)}
                      >
                        Delete Call
                      </button>
                    </>
                  )}
                </div>
              </div>

              {selectedIncident.escalate_108 && (
                <div className="alert-banner" role="alert">
                  <div style={{ fontSize: '0.82rem' }}>
                    <strong>Immediate 108 / Partner Service Escalation:</strong>{' '}
                    {selectedIncident.escalation_reason || 'Level 1/2 emergency with 0 free ambulances — route to 108 immediately.'}
                  </div>
                </div>
              )}

              {selectedIncident.needs_human_review && (
                <div className="alert-banner" style={{ borderColor: 'rgba(234,179,8,0.6)', background: 'rgba(234,179,8,0.12)' }}>
                  <div style={{ fontSize: '0.82rem' }}>
                    <strong>Safety Rule 1 — Human Review Required:</strong>{' '}
                    {selectedCallSummary?.human_alert ||
                      (selectedIncident.flags || []).join(', ') ||
                      'Flagged for dispatcher confirmation (never auto-rejected).'}
                  </div>
                </div>
              )}

              {/* Transcripts, Live Monitor & Full Call Audio Recording + Details */}
              <div className="subcard">
                <h3>
                  <span>Bilingual Live Transcripts ({selectedIncident.detected_language || 'en-IN'})</span>
                  <div style={{ display: 'flex', gap: '0.35rem', flexWrap: 'wrap' }}>
                    {selectedCallSummary && ['CONNECTED', 'STREAMING', 'TRANSFER_PENDING'].includes(selectedCallSummary.state) && (
                      <>
                        <button
                          type="button"
                          className={`btn btn-xs ${listeningCallId === selectedIncident.call_id ? 'btn-danger' : 'btn-ok'}`}
                          onClick={() => toggleListenLive(selectedIncident.call_id)}
                        >
                          {listeningCallId === selectedIncident.call_id ? <Square size={12} /> : <Radio size={12} />}
                          {listeningCallId === selectedIncident.call_id ? 'Stop Live Audio' : 'Listen Live'}
                        </button>
                        {canModify && (
                          <>
                            <button
                              type="button"
                              className="btn btn-xs btn-warn"
                              onClick={() =>
                                handleAnswerOnLaptop({
                                  call_id: selectedIncident.call_id,
                                  phone_number: selectedIncident.phone_number,
                                  incident_id: selectedIncident.incident_id,
                                })
                              }
                            >
                              <PhoneCall size={12} /> Talk from Laptop
                            </button>
                            {employees.some((e) => e.phone_number) && (
                              <div style={{ display: 'inline-flex', alignItems: 'center', gap: '0.25rem' }}>
                                <select
                                  className="input"
                                  aria-label="Select active employee for transfer"
                                  value={selectedEmployeePhone}
                                  onChange={(e) => setSelectedEmployeePhone(e.target.value)}
                                  style={{ padding: '0.22rem 0.45rem', fontSize: '0.75rem', width: 'auto', minHeight: '26px' }}
                                >
                                  {employees
                                    .filter((e) => e.phone_number)
                                    .map((emp) => (
                                      <option key={emp.id || emp.phone_number} value={emp.phone_number}>
                                        {emp.active ? '●' : '○'} {emp.name} ({emp.phone_number}) [{emp.active ? (emp.device_status || 'free') : 'offline'}]
                                      </option>
                                    ))}
                                </select>
                                <button
                                  type="button"
                                  className="btn btn-xs btn-primary"
                                  disabled={!selectedEmployeePhone}
                                  onClick={() => {
                                    const chosen = employees.find((e) => e.phone_number === selectedEmployeePhone)
                                    handleTransferToEmployee(
                                      selectedIncident.call_id,
                                      selectedEmployeePhone,
                                      chosen?.name || ''
                                    )
                                  }}
                                >
                                  <PhoneForwarded size={12} /> Transfer Employee
                                </button>
                              </div>
                            )}
                          </>
                        )}
                      </>
                    )}
                    {(selectedCallSummary?.output_wav_path || selectedIncident.output_wav_path || selectedRecording) && (
                      <a
                        className="btn btn-xs btn-ghost"
                        href={`/calls/${selectedIncident.call_id}/audio?download=1&token=${encodeURIComponent(token)}`}
                        download={`${selectedIncident.call_id}.wav`}
                        style={{ textDecoration: 'none' }}
                      >
                        <Download size={12} /> Download WAV
                      </a>
                    )}
                  </div>
                </h3>
                <div className="transcript-grid">
                  <div className="transcript-box">
                    <div className="transcript-label">Original Speech ({selectedIncident.detected_language || 'auto'})</div>
                    <div>{selectedIncident.original_transcript || <span className="muted">No transcript captured</span>}</div>
                  </div>
                  <div className="transcript-box">
                    <div className="transcript-label">English Translation</div>
                    <div>{selectedIncident.english_transcript || <span className="muted">No translation captured</span>}</div>
                  </div>
                </div>

                {selectedCallSummary && ['CONNECTED', 'STREAMING', 'TRANSFER_PENDING'].includes(selectedCallSummary.state) ? (
                  <div
                    style={{
                      marginTop: '0.7rem',
                      padding: '0.55rem 0.75rem',
                      background: 'rgba(34,197,94,0.1)',
                      border: '1px solid rgba(34,197,94,0.35)',
                      borderRadius: '9px',
                      fontSize: '0.8rem',
                    }}
                  >
                    <strong>Recording full call audio...</strong> ({selectedCallSummary.audio_duration_seconds}s / {(selectedCallSummary.bytes_received / 1024).toFixed(1)} KB captured so far). Full audio player unlocks automatically as soon as the caller hangs up.
                  </div>
                ) : (selectedCallSummary?.output_wav_path || selectedIncident.output_wav_path || selectedRecording || (selectedCallSummary?.bytes_received || 0) > 0) && (
                  <div style={{ marginTop: '0.7rem' }}>
                    <audio
                      key={`${selectedIncident.call_id}-${selectedCallSummary?.state || 'db'}-${selectedCallSummary?.bytes_received || selectedRecording?.file_size_bytes || 'final'}`}
                      controls
                      preload="metadata"
                      src={`/calls/${selectedIncident.call_id}/audio?token=${encodeURIComponent(token)}&v=${encodeURIComponent(String(selectedCallSummary?.bytes_received || selectedRecording?.file_size_bytes || 'final'))}`}
                      style={{ width: '100%', height: '38px' }}
                    />

                    <div className="recording-meta-grid">
                      <div className="rec-stat">
                        <div className="rec-stat-label">Audio Duration</div>
                        <div className="rec-stat-value">
                          {selectedCallSummary?.audio_duration_seconds ?? selectedRecording?.audio_duration_seconds ?? '-'}s
                        </div>
                      </div>
                      <div className="rec-stat">
                        <div className="rec-stat-label">Format &amp; Sample Rate</div>
                        <div className="rec-stat-value">
                          PCM 16-bit &bull; {selectedCallSummary?.sample_rate ?? selectedRecording?.sample_rate ?? 8000} Hz
                        </div>
                      </div>
                      <div className="rec-stat">
                        <div className="rec-stat-label">Audio Size / Chunks</div>
                        <div className="rec-stat-value">
                          {(((selectedCallSummary?.bytes_received ?? selectedRecording?.file_size_bytes ?? 0)) / 1024).toFixed(1)} KB
                          {selectedCallSummary?.chunks_received ? ` (${selectedCallSummary.chunks_received} frames)` : ''}
                        </div>
                      </div>
                      <div className="rec-stat">
                        <div className="rec-stat-label">STT Engine &amp; Confidence</div>
                        <div className="rec-stat-value">
                          {selectedCallSummary?.stt_status || selectedRecording?.stt_status || 'completed'}
                          {selectedCallSummary?.language_confidence != null
                            ? ` (${(selectedCallSummary.language_confidence * 100).toFixed(0)}%)`
                            : ''}
                        </div>
                      </div>
                      <div className="rec-stat">
                        <div className="rec-stat-label">Started At (UTC)</div>
                        <div className="rec-stat-value mono">
                          {(selectedCallSummary?.started_at || selectedIncident.start_time || '').slice(11, 19) || '-'}
                        </div>
                      </div>
                      <div className="rec-stat">
                        <div className="rec-stat-label">Recording File</div>
                        <div className="rec-stat-value mono">
                          {selectedRecording?.wav_filename ||
                            (selectedIncident.output_wav_path ? selectedIncident.output_wav_path.split(/[\\/]/).pop() : `${selectedIncident.call_id}.wav`)}
                        </div>
                      </div>
                    </div>
                  </div>
                )}

                {transcriptEvents.length > 0 && (
                  <details style={{ marginTop: '0.55rem', fontSize: '0.76rem' }}>
                    <summary className="muted" style={{ cursor: 'pointer' }}>
                      Streaming Word-by-Word Progression ({transcriptEvents.length} events)
                    </summary>
                    <ul style={{ margin: '0.4rem 0 0', paddingLeft: '1.1rem' }}>
                      {transcriptEvents.slice(-12).map((evt, idx) => (
                        <li key={idx} style={{ marginBottom: '0.2rem' }}>
                          <span className="mono">[{evt.event_type}]</span>{' '}
                          Score {evt.triage?.urgency_score ?? '-'} &mdash; {evt.english_text || evt.original_text}
                        </li>
                      ))}
                    </ul>
                  </details>
                )}
              </div>

              {/* Urgency Reasons & 7 Filtering Layers */}
              <div className="subcard">
                <h3>
                  <span>7-Layer Safety &amp; Triage Reasons</span>
                  <div style={{ display: 'flex', gap: '0.3rem', flexWrap: 'wrap' }}>
                    {(selectedIncident.symptoms || []).map((code) => (
                      <span key={code} className="pill high">
                        {code}
                      </span>
                    ))}
                  </div>
                </h3>

                {(selectedIncident.reasons || []).length > 0 && (
                  <ul style={{ margin: '0 0 0.6rem', paddingLeft: '1.1rem', fontSize: '0.8rem' }}>
                    {selectedIncident.reasons.map((r, i) => (
                      <li key={i}>{r}</li>
                    ))}
                  </ul>
                )}

                {filterLayers.length > 0 ? (
                  <div className="layers-grid">
                    {filterLayers.map((layer) => (
                      <div
                        key={layer.layer}
                        className={`layer-chip ${layer.flagged ? 'flagged' : 'clean'}`}
                      >
                        <div style={{ fontWeight: 700 }}>
                          L{layer.layer}: {layer.name}{' '}
                          <span className={layer.flagged ? 'error-text' : ''} style={{ color: layer.flagged ? '#fde047' : '#86efac' }}>
                            {layer.flagged ? '[FLAGGED]' : '[OK]'}
                          </span>
                        </div>
                        <div className="muted" style={{ fontSize: '0.72rem' }}>
                          {layer.reason}
                        </div>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className="muted" style={{ fontSize: '0.78rem' }}>
                    Active Flags: {(selectedIncident.flags || []).join(', ') || 'None'}
                  </div>
                )}
              </div>

              {/* Location SMS Link & Manual Entry */}
              <div className="subcard">
                <h3>
                  <span>Caller Location &amp; GPS Link</span>
                  <div style={{ display: 'flex', gap: '0.4rem', flexWrap: 'wrap' }}>
                    <button
                      type="button"
                      className={`btn btn-xs ${pickOnMap ? 'btn-warn' : 'btn-ghost'}`}
                      onClick={() => setPickOnMap((v) => !v)}
                    >
                      <Crosshair size={13} /> {pickOnMap ? 'Cancel Map Pick' : 'Pick on Map'}
                    </button>
                    <button type="button" className="btn btn-xs btn-primary" onClick={handleSendLocationLink}>
                      <Link2 size={13} /> Send GPS SMS Link
                    </button>
                    <button type="button" className="btn btn-xs btn-ghost" onClick={handleCreateTrackingLink}>
                      <Link2 size={13} /> Private Track Link
                    </button>
                    {canModify && (
                      <>
                        <button type="button" className="btn btn-xs btn-ghost" onClick={() => handleSendDltSms('waiting')}>
                          Send Waiting SMS
                        </button>
                        <button type="button" className="btn btn-xs btn-ghost" onClick={() => handleSendDltSms('estimate_changed')}>
                          Send ETA Update SMS
                        </button>
                        <button type="button" className="btn btn-xs btn-ghost" onClick={() => handleStartVoiceCallback('confirmation')}>
                          <PhoneCall size={13} /> AI Confirm Call
                        </button>
                        <button type="button" className="btn btn-xs btn-ghost" onClick={() => handleStartVoiceCallback('arrival_followup')}>
                          <PhoneCall size={13} /> AI Arrival Call
                        </button>
                        {selectedIncident.confirmation_state === 'CANCEL_REQUESTED_HUMAN_CONFIRM' && (
                          <button type="button" className="btn btn-xs btn-danger" onClick={handleConfirmCancel}>
                            Confirm Own Transport Cancel
                          </button>
                        )}
                      </>
                    )}
                  </div>
                </h3>

                {selectedVoiceCallbacks.length > 0 && (
                  <div style={{ marginBottom: '0.6rem', display: 'flex', flexDirection: 'column', gap: '0.35rem' }}>
                    <div style={{ fontSize: '0.75rem', fontWeight: 700, color: 'var(--muted)' }}>
                      AI VOICE CALLBACKS ({health?.exotel_flow_configured ? 'Exotel Voicebot Flow' : 'Mock / Pending Flow ID'})
                    </div>
                    {selectedVoiceCallbacks.slice(0, 4).map((cb) => (
                      <div
                        key={cb.id}
                        style={{
                          fontSize: '0.76rem',
                          background: 'rgba(15,23,42,0.45)',
                          padding: '0.35rem 0.55rem',
                          borderRadius: '6px',
                          border: cb.worsening_reported || cb.transfer_requested ? '1px solid rgba(239,68,68,0.5)' : '1px solid rgba(51,65,85,0.6)',
                        }}
                      >
                        <span className={`pill ${cb.worsening_reported || cb.status === 'FAILED' ? 'critical' : cb.status === 'COMPLETED' ? 'ok' : 'medium'}`}>
                          {cb.status}
                        </span>{' '}
                        <strong>{cb.purpose}</strong> &bull; Attempts: {cb.attempt_count}
                        {cb.dtmf_received && <> &bull; DTMF: <span className="mono">{cb.dtmf_received}</span></>}
                        {cb.outcome && <> &bull; {cb.outcome}</>}
                        {cb.last_error && <span className="error-text"> ({cb.last_error})</span>}
                      </div>
                    ))}
                  </div>
                )}

                {selectedSmsMessages.length > 0 && (
                  <div style={{ marginBottom: '0.6rem', display: 'flex', flexDirection: 'column', gap: '0.35rem' }}>
                    <div style={{ fontSize: '0.75rem', fontWeight: 700, color: 'var(--muted)' }}>
                      DLT SMS OUTBOX ({health?.sms_mock_mode ? 'Mock / Pending DLT' : 'Exotel Live'})
                    </div>
                    {selectedSmsMessages.slice(0, 5).map((m) => (
                      <div
                        key={m.id}
                        style={{
                          display: 'flex',
                          justifyContent: 'space-between',
                          alignItems: 'center',
                          gap: '0.5rem',
                          fontSize: '0.76rem',
                          background: 'rgba(15,23,42,0.45)',
                          padding: '0.35rem 0.55rem',
                          borderRadius: '6px',
                          border: m.status === 'failed' ? '1px solid rgba(239,68,68,0.5)' : '1px solid rgba(51,65,85,0.6)',
                        }}
                      >
                        <div>
                          <span className={`pill ${m.status === 'failed' ? 'critical' : m.status === 'delivered' || m.status === 'sent' ? 'ok' : 'medium'}`}>
                            {m.status.toUpperCase()}
                          </span>{' '}
                          <strong>{m.template_key}</strong> &bull; {m.provider_message_id || m.id}
                          {m.last_error && <span className="error-text"> ({m.last_error})</span>}
                        </div>
                        {canModify && m.status === 'failed' && (
                          <button type="button" className="btn btn-xs btn-warn" onClick={() => handleRetrySms(m.id)}>
                            Retry
                          </button>
                        )}
                      </div>
                    ))}
                  </div>
                )}

                {trackLinkResult && (
                  <div
                    style={{
                      background: 'rgba(34,197,94,0.12)',
                      border: '1px solid rgba(34,197,94,0.45)',
                      borderRadius: '8px',
                      padding: '0.5rem 0.65rem',
                      marginBottom: '0.6rem',
                      fontSize: '0.78rem',
                    }}
                  >
                    <strong>Live Caller Tracker:</strong>{' '}
                    <a
                      href={`/track/${trackLinkResult.token}`}
                      target="_blank"
                      rel="noreferrer"
                      style={{ color: '#86efac' }}
                    >
                      {trackLinkResult.track_url}
                    </a>{' '}
                    <span className="muted">(expires {(trackLinkResult.expires_at || '').slice(11, 19)} UTC)</span>
                  </div>
                )}

                {shareLinkResult && (
                  <div
                    style={{
                      background: 'rgba(59,130,246,0.12)',
                      border: '1px solid rgba(59,130,246,0.45)',
                      borderRadius: '8px',
                      padding: '0.5rem 0.65rem',
                      marginBottom: '0.6rem',
                      fontSize: '0.78rem',
                    }}
                  >
                    <div>
                      <strong>SMS Status:</strong> {shareLinkResult.sms_status} ({shareLinkResult.sms_detail})
                    </div>
                    <div style={{ marginTop: '0.2rem', wordBreak: 'break-all' }}>
                      Caller Share URL:{' '}
                      <a
                        href={`/share-location/${shareLinkResult.token}`}
                        target="_blank"
                        rel="noreferrer"
                        style={{ color: '#93c5fd' }}
                      >
                        {shareLinkResult.share_url}
                      </a>
                    </div>
                  </div>
                )}

                <form className="inline-form-row" onSubmit={handleSaveLocation}>
                  <input
                    className="input"
                    style={{ flex: '2 1 180px' }}
                    value={locLandmark}
                    onChange={(e) => setLocLandmark(e.target.value)}
                    placeholder="Landmark / street address"
                  />
                  <input
                    className="input mono"
                    style={{ flex: '1 1 105px' }}
                    value={locLat}
                    onChange={(e) => setLocLat(e.target.value)}
                    placeholder="Lat (18.52)"
                  />
                  <input
                    className="input mono"
                    style={{ flex: '1 1 105px' }}
                    value={locLon}
                    onChange={(e) => setLocLon(e.target.value)}
                    placeholder="Lon (73.85)"
                  />
                  <button type="submit" className="btn btn-ghost btn-xs">
                    <MapPin size={13} /> Save Location
                  </button>
                </form>
              </div>

              {/* Human-Confirmed Ambulance Dispatch (Safety Rule 2) */}
              <div className="subcard">
                <h3>
                  <span>Ambulance Dispatch Confirmation (Safety Rule 2)</span>
                  {selectedIncident.assigned_ambulance_id && (
                    <span className="pill ok">Assigned: {selectedIncident.assigned_ambulance_id}</span>
                  )}
                </h3>

                {selectedIncident.status === 'DISPATCHED' ? (
                  <div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', color: '#86efac', fontSize: '0.88rem', marginBottom: '0.65rem' }}>
                      <CheckCircle2 size={18} />
                      <span>
                        Confirmed dispatch of <strong>{selectedIncident.assigned_ambulance_id}</strong> by dispatcher.
                      </span>
                    </div>

                    {/* Phase 8 Post-Dispatch Follow-up Panel */}
                    <div style={{ borderTop: '1px solid var(--border)', paddingTop: '0.6rem' }}>
                      <div style={{ fontSize: '0.78rem', fontWeight: 700, color: 'var(--muted)', marginBottom: '0.4rem' }}>
                        PHASE 8 POST-DISPATCH FOLLOW-UP CALLBACK
                      </div>
                      {selectedFollowups.length > 0 ? (
                        selectedFollowups.map((fup) => (
                          <div key={fup.id} style={{ fontSize: '0.8rem', marginBottom: '0.45rem' }}>
                            <span className={`pill ${fup.dispatcher_alert_created ? 'critical' : fup.status === 'ANSWERED_OK' ? 'ok' : 'medium'}`}>
                              {fup.status}
                            </span>{' '}
                            <span>{fup.caller_response || 'Scheduled callback awaiting execution'}</span>
                          </div>
                        ))
                      ) : (
                        <div className="muted" style={{ fontSize: '0.78rem', marginBottom: '0.45rem' }}>
                          No follow-up recorded yet.
                        </div>
                      )}

                      {canModify && (
                        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.4rem' }}>
                          <button
                            type="button"
                            className="btn btn-xs btn-ok"
                            onClick={() =>
                              handleTriggerFollowup(selectedIncident.incident_id, {
                                answered: true,
                                ambulance_arrived: true,
                                more_help_needed: false,
                                caller_response: 'Ambulance arrived safely, no extra help needed.',
                              })
                            }
                          >
                            Confirm Arrived (OK)
                          </button>
                          <button
                            type="button"
                            className="btn btn-xs btn-warn"
                            onClick={() =>
                              handleTriggerFollowup(selectedIncident.incident_id, {
                                answered: true,
                                ambulance_arrived: false,
                                more_help_needed: true,
                                caller_response: 'Ambulance delayed, patient needs backup.',
                              })
                            }
                          >
                            Needs More Help
                          </button>
                          <button
                            type="button"
                            className="btn btn-xs btn-danger"
                            onClick={() =>
                              handleTriggerFollowup(selectedIncident.incident_id, {
                                answered: false,
                                caller_response: 'Caller did not answer follow-up ring.',
                              })
                            }
                          >
                            No Answer (Trigger Alert)
                          </button>
                        </div>
                      )}
                    </div>
                  </div>
                ) : (
                  <>
                    {selectedIncident.nearest_ambulance ? (
                      <div className="muted" style={{ fontSize: '0.8rem', marginBottom: '0.5rem' }}>
                        Suggested Nearest Unit:{' '}
                        <strong>
                          {selectedIncident.nearest_ambulance.id} (
                          {selectedIncident.nearest_ambulance.vehicle_type})
                        </strong>{' '}
                        at {selectedIncident.nearest_ambulance.unit_name}
                        {selectedIncident.nearest_ambulance.distance_km != null
                          ? ` — ${selectedIncident.nearest_ambulance.distance_km} km (~${selectedIncident.nearest_ambulance.eta_minutes} min ETA)`
                          : ' (enter GPS or pin on map for exact distance)'}
                      </div>
                    ) : (
                      <div className="muted" style={{ fontSize: '0.78rem', marginBottom: '0.5rem' }}>
                        No free ambulances currently available.
                      </div>
                    )}

                    <div className="inline-form-row">
                      <select
                        className="select"
                        style={{ flex: '1 1 220px' }}
                        value={selectedAmbId}
                        onChange={(e) => setSelectedAmbId(e.target.value)}
                      >
                        <option value="">-- Select Free Ambulance --</option>
                        {freeAmbulances.map((amb) => (
                          <option key={amb.id} value={amb.id}>
                            {amb.id} ({amb.vehicle_type}) — {amb.unit_name}
                          </option>
                        ))}
                      </select>
                      <button
                        type="button"
                        className="btn btn-ok"
                        disabled={!selectedAmbId}
                        onClick={handleConfirmDispatch}
                      >
                        <CheckCircle2 size={16} /> Confirm Dispatch
                      </button>
                    </div>
                  </>
                )}
              </div>
            </div>
          )}
        </section>

        {/* Column 3: Leaflet Map & Ambulance Fleet */}
        <section className="panel map-column" aria-label="Live Dispatch Map & Fleet">
          <div className="panel-header">
            <h2>
              <MapPin size={17} /> Dispatch Map &amp; Fleet
            </h2>
            <div style={{ display: 'flex', gap: '0.4rem', alignItems: 'center', flexWrap: 'wrap' }}>
              <span className="pill">{freeAmbulances.length} free</span>
              {canModify && freeAmbulances.length < ambulances.length && (
                <button
                  type="button"
                  className="btn btn-xs btn-ok"
                  onClick={handleReleaseAllAmbulances}
                >
                  Free All Units
                </button>
              )}
            </div>
          </div>

          <TriageMap
            incidents={queue}
            ambulances={ambulances}
            selectedIncident={selectedIncident}
            onSelectIncident={(id) => setSelectedId(id)}
            pickMode={pickOnMap}
            onPickCoordinate={({ lat, lon }) => {
              setLocLat(String(lat))
              setLocLon(String(lon))
              setPickOnMap(false)
              notify(`Pinned coordinates (${lat}, ${lon}) — click Save Location to persist`)
            }}
          />

          <div className="fleet-list">
            {ambulances.map((amb) => (
              <div key={amb.id} className="fleet-row">
                <div>
                  <strong>{amb.id}</strong>{' '}
                  <span className="pill">{amb.vehicle_type}</span>{' '}
                  <span className="muted">{amb.unit_name}</span>
                </div>
                <div style={{ display: 'flex', gap: '0.35rem', alignItems: 'center' }}>
                  <span className={`pill ${amb.availability ? 'ok' : 'high'}`}>
                    {amb.availability ? 'available' : `busy (${amb.assigned_incident_id || 'dispatched'})`}
                  </span>
                  {!amb.availability && canModify && (
                    <button
                      type="button"
                      className="btn btn-xs btn-ok"
                      onClick={() => handleReleaseAmbulance(amb.id)}
                    >
                      Mark Free
                    </button>
                  )}
                </div>
              </div>
            ))}
          </div>
        </section>
      </main>

      {/* Dialog: Simulate Custom Call OR Record Live Voice via Microphone */}
      <DialogModal
        open={simModalOpen}
        onClose={() => setSimModalOpen(false)}
        title="New Test Call &bull; Text or Live Voice Recording"
        labelledBy="sim-modal-title"
        footer={
          <>
            <button type="button" className="btn btn-ghost" onClick={() => setSimModalOpen(false)}>
              Cancel
            </button>
            <button type="submit" form="sim-call-form" className="btn btn-primary" disabled={micRecording}>
              Ingest Text Simulation
            </button>
          </>
        }
      >
        <div
          style={{
            background: 'rgba(59,130,246,0.1)',
            border: '1px solid rgba(59,130,246,0.35)',
            borderRadius: '10px',
            padding: '0.65rem 0.8rem',
            marginBottom: '0.9rem',
          }}
        >
          <div style={{ fontWeight: 700, fontSize: '0.84rem', marginBottom: '0.35rem' }}>
            Record Real Voice Call via Microphone (Full Audio + Live Sarvam STT)
          </div>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.5rem', alignItems: 'center' }}>
            {!micRecording ? (
              <button
                type="button"
                className="btn btn-xs btn-ok"
                onClick={startMicCallRecording}
              >
                <Mic size={13} /> Record Real Voice (Mic &rarr; Sarvam STT + WAV)
              </button>
            ) : (
              <button
                type="button"
                className="btn btn-xs btn-danger"
                onClick={stopAndUploadMicRecording}
              >
                <Square size={13} /> Stop Recording &amp; Transcribe Now
              </button>
            )}
            <span className="muted" style={{ fontSize: '0.75rem' }}>
              Saves full 16kHz PCM `.wav` recording + transcribes live via Sarvam AI.
            </span>
          </div>
        </div>

        <form id="sim-call-form" onSubmit={handleCustomSimulate}>
          <div className="inline-form-row" style={{ marginBottom: '0.75rem' }}>
            <div className="field" style={{ flex: '1 1 180px', marginBottom: 0 }}>
              <label htmlFor="sim-phone">Caller Phone</label>
              <input
                id="sim-phone"
                className="input"
                value={simPhone}
                onChange={(e) => setSimPhone(e.target.value)}
                required
              />
            </div>
            <div className="field" style={{ flex: '1 1 140px', marginBottom: 0 }}>
              <label htmlFor="sim-lang">Language</label>
              <select
                id="sim-lang"
                className="select"
                value={simLang}
                onChange={(e) => setSimLang(e.target.value)}
              >
                <option value="en-IN">English (en-IN)</option>
                <option value="hi-IN">Hindi (hi-IN)</option>
                <option value="mr-IN">Marathi (mr-IN)</option>
              </select>
            </div>
          </div>

          <div className="field">
            <label htmlFor="sim-orig">
              Caller Speech (Original Language){' '}
              <button
                type="button"
                className="btn btn-xs btn-ghost"
                style={{ marginLeft: '0.5rem' }}
                onClick={startBrowserDictation}
              >
                <Mic size={12} /> {simListening ? 'Listening...' : 'Speak via Mic'}
              </button>
            </label>
            <textarea
              id="sim-orig"
              className="textarea"
              rows={3}
              value={simOrigText}
              onChange={(e) => setSimOrigText(e.target.value)}
              placeholder="e.g. Patient collapsed unconscious with chest pain near Deccan Gymkhana"
              required
            />
          </div>

          <div className="field">
            <label htmlFor="sim-eng">English Translation (optional if English)</label>
            <textarea
              id="sim-eng"
              className="textarea"
              rows={2}
              value={simEngText}
              onChange={(e) => setSimEngText(e.target.value)}
              placeholder="Leave blank to reuse original text"
            />
          </div>

          <div className="field">
            <label htmlFor="sim-landmark">Spoken Landmark Hint (optional)</label>
            <input
              id="sim-landmark"
              className="input"
              value={simLandmark}
              onChange={(e) => setSimLandmark(e.target.value)}
              placeholder="e.g. Near Ruby Hall Clinic, Pune"
            />
          </div>

          <label style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', fontSize: '0.84rem' }}>
            <input
              type="checkbox"
              checked={simPriority}
              onChange={(e) => setSimPriority(e.target.checked)}
            />
            Mark caller as Priority Customer (tie-break equal urgency only)
          </label>
        </form>
      </DialogModal>

      {/* Dialog: Dispatcher Override */}
      <DialogModal
        open={overrideModalOpen}
        onClose={() => setOverrideModalOpen(false)}
        title={`Dispatcher Override — ${selectedIncident?.incident_id || ''}`}
        labelledBy="ovr-modal-title"
        footer={
          <>
            <button type="button" className="btn btn-ghost" onClick={() => setOverrideModalOpen(false)}>
              Cancel
            </button>
            <button type="submit" form="override-form" className="btn btn-warn">
              Save Audited Override
            </button>
          </>
        }
      >
        <form id="override-form" onSubmit={handleSubmitOverride}>
          <div className="field">
            <label htmlFor="ovr-score">Override Medical Urgency Score (0–100)</label>
            <input
              id="ovr-score"
              type="number"
              min={0}
              max={100}
              className="input"
              value={ovrScore}
              onChange={(e) => setOvrScore(e.target.value)}
              required
            />
          </div>
          <div className="field">
            <label htmlFor="ovr-reason">Mandatory Audit Reason</label>
            <textarea
              id="ovr-reason"
              className="textarea"
              rows={3}
              value={ovrReason}
              onChange={(e) => setOvrReason(e.target.value)}
              placeholder="Explain why urgency score was manually overridden..."
              required
            />
          </div>
        </form>
      </DialogModal>

      {/* Dialog: Audit Trail */}
      <DialogModal
        open={auditModalOpen}
        onClose={() => setAuditModalOpen(false)}
        title="Dispatcher & AI Audit Trail"
        labelledBy="audit-modal-title"
        footer={
          <>
            {canModify && (
              <button type="button" className="btn btn-danger btn-xs" onClick={handleClearLogs}>
                Clear Audit Log &amp; Alerts
              </button>
            )}
            <button type="button" className="btn btn-ghost btn-xs" onClick={() => setAuditModalOpen(false)}>
              Close
            </button>
          </>
        }
      >
        <table className="audit-table">
          <thead>
            <tr>
              <th>Time</th>
              <th>Action</th>
              <th>Actor</th>
              <th>Entity</th>
              <th>Reason</th>
            </tr>
          </thead>
          <tbody>
            {auditLogs.map((log) => (
              <tr key={log.id}>
                <td className="mono">{(log.created_at || '').slice(11, 19)}</td>
                <td>
                  <span className="pill">{log.action}</span>
                </td>
                <td>{log.actor}</td>
                <td className="mono">{log.entity_id || '-'}</td>
                <td>{log.reason}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </DialogModal>

      {/* Dialog: VIP Priority Patients */}
      <DialogModal
        open={patientsModalOpen}
        onClose={() => setPatientsModalOpen(false)}
        title="Priority Caller Registry (Tie-Break Only)"
        labelledBy="vip-modal-title"
      >
        <p className="muted" style={{ fontSize: '0.8rem', marginTop: 0 }}>
          Safety Rule 5: Priority status only breaks ties when medical urgency scores are equal.
        </p>
        <form onSubmit={handleAddVipPatient} style={{ marginBottom: '1rem' }}>
          <div className="inline-form-row">
            <input
              className="input"
              style={{ flex: '1 1 140px' }}
              value={vipPhone}
              onChange={(e) => setVipPhone(e.target.value)}
              placeholder="+9198..."
              required
            />
            <input
              className="input"
              style={{ flex: '1 1 180px' }}
              value={vipName}
              onChange={(e) => setVipName(e.target.value)}
              placeholder="Patient Name"
              required
            />
            <button type="submit" className="btn btn-primary btn-xs">
              Add VIP
            </button>
          </div>
        </form>
        <table className="audit-table">
          <thead>
            <tr>
              <th>Phone</th>
              <th>Name</th>
              <th>Priority Tie-Break</th>
            </tr>
          </thead>
          <tbody>
            {patients.map((pt) => (
              <tr key={pt.phone_number}>
                <td className="mono">{pt.phone_number}</td>
                <td>{pt.name}</td>
                <td>{pt.priority_flag ? 'VIP Tie-Break' : 'Standard'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </DialogModal>

      {/* Dialog: Full Audio Recordings Library */}
      <DialogModal
        open={recordingsModalOpen}
        onClose={() => setRecordingsModalOpen(false)}
        title={`Recorded Call Audio Library (${recordings.length})`}
        labelledBy="rec-modal-title"
      >
        {recordings.length === 0 ? (
          <p className="muted">No recorded `.wav` calls captured yet.</p>
        ) : (
          recordings.map((rec) => (
            <div key={rec.call_id} className="recording-row">
              <div style={{ display: 'flex', justifyContent: 'space-between', flexWrap: 'wrap', gap: '0.4rem', marginBottom: '0.35rem' }}>
                <div>
                  <strong>{rec.phone_number || 'Unknown'}</strong>{' '}
                  <span className="mono muted" style={{ fontSize: '0.74rem' }}>({rec.call_id})</span>
                </div>
                <div style={{ display: 'flex', gap: '0.35rem', alignItems: 'center' }}>
                  <span className={`pill ${levelBadgeClass(rec.medical_score ?? 0, rec.incident_status)}`}>
                    Score {rec.medical_score ?? 0}
                  </span>
                  <span className="pill">{rec.detected_language || 'en-IN'}</span>
                  <span className="pill">
                    {rec.audio_duration_seconds != null ? `${rec.audio_duration_seconds}s` : '-'} &bull; {rec.sample_rate || 8000}Hz
                  </span>
                </div>
              </div>
              <div className="muted" style={{ fontSize: '0.78rem', marginBottom: '0.45rem' }}>
                <strong>Transcript:</strong> {rec.english_transcript || rec.original_transcript || '(No transcript)'}
              </div>
              <audio
                controls
                preload="none"
                src={`/calls/${rec.call_id}/audio?token=${encodeURIComponent(token)}&v=${encodeURIComponent(String(rec.file_size_bytes || 'final'))}`}
                style={{ width: '100%', height: '34px', marginBottom: '0.4rem' }}
              />
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', fontSize: '0.74rem' }}>
                <span className="mono muted">
                  File: {rec.wav_filename || rec.call_id} ({rec.file_size_bytes ? `${(rec.file_size_bytes / 1024).toFixed(1)} KB` : '-'})
                </span>
                <div style={{ display: 'flex', gap: '0.4rem' }}>
                  <a
                    className="btn btn-xs btn-ghost"
                    href={`/calls/${rec.call_id}/audio?download=1&token=${encodeURIComponent(token)}`}
                    download={`${rec.call_id}.wav`}
                    style={{ textDecoration: 'none' }}
                  >
                    <Download size={12} /> WAV
                  </a>
                  {rec.incident_id && (
                    <button
                      type="button"
                      className="btn btn-xs btn-primary"
                      onClick={() => {
                        setSelectedId(rec.incident_id)
                        setRecordingsModalOpen(false)
                      }}
                    >
                      Open Incident
                    </button>
                  )}
                </div>
              </div>
            </div>
          ))
        )}
      </DialogModal>

      {/* Active 2-Way Laptop Voice Call Console Bar */}
      {activeBridgeCall && (
        <div
          style={{
            position: 'fixed',
            bottom: '1rem',
            right: '1rem',
            zIndex: 999,
            background: '#064e3b',
            border: '2px solid #34d399',
            borderRadius: '12px',
            padding: '0.85rem 1.1rem',
            boxShadow: '0 10px 30px rgba(0,0,0,0.45)',
            display: 'flex',
            alignItems: 'center',
            gap: '0.75rem',
          }}
        >
          <div>
            <div style={{ fontWeight: 800, color: '#a7f3d0', fontSize: '0.9rem' }}>
              LIVE 2-WAY LAPTOP CALL
            </div>
            <div style={{ fontSize: '0.8rem', color: '#ecfdf5' }}>
              Speaking with {activeBridgeCall.phone_number || activeBridgeCall.call_id}
            </div>
          </div>
          <button type="button" className={`btn btn-xs ${bridgeMuted ? 'btn-warn' : 'btn-ghost'}`} onClick={toggleBridgeMute}>
            {bridgeMuted ? 'Unmute Mic' : 'Mute Mic'}
          </button>
          <button type="button" className="btn btn-xs btn-danger" onClick={() => handleHangupLaptopBridge(activeBridgeCall.call_id)}>
            Hang Up Call
          </button>
        </div>
      )}

      {/* Popup: Incoming Caller Requesting Transfer to Human */}
      <DialogModal
        open={Boolean(
          !activeBridgeCall &&
            humanTransfers.some((t) => t.human_transfer_state === 'REQUESTED')
        )}
        onClose={() => {}}
        title="Incoming Human Transfer Request"
        labelledBy="human-transfer-popup-title"
        footer={(() => {
          const req = humanTransfers.find((t) => t.human_transfer_state === 'REQUESTED')
          if (!req) return null
          return (
            <div style={{ display: 'flex', flexDirection: 'column', gap: '0.6rem', width: '100%' }}>
              {employees.some((e) => e.phone_number) && (
                <div style={{ display: 'flex', gap: '0.45rem', alignItems: 'center', flexWrap: 'wrap' }}>
                  <select
                    className="input"
                    aria-label="Choose active employee to transfer call"
                    value={selectedEmployeePhone}
                    onChange={(e) => setSelectedEmployeePhone(e.target.value)}
                    style={{ flex: '1 1 200px', fontSize: '0.82rem', padding: '0.35rem 0.55rem' }}
                  >
                    {employees
                      .filter((e) => e.phone_number)
                      .map((emp) => (
                        <option key={emp.id || emp.phone_number} value={emp.phone_number}>
                          {emp.active ? '● ACTIVE' : '○ Offline'} &bull; {emp.name} ({emp.phone_number})
                        </option>
                      ))}
                  </select>
                  <button
                    type="button"
                    className="btn btn-primary btn-xs"
                    disabled={!selectedEmployeePhone}
                    onClick={() => {
                      const chosen = employees.find((e) => e.phone_number === selectedEmployeePhone)
                      handleTransferToEmployee(req.call_id, selectedEmployeePhone, chosen?.name || '')
                    }}
                  >
                    <PhoneForwarded size={14} /> Transfer to Employee
                  </button>
                </div>
              )}
              <div style={{ display: 'flex', gap: '0.6rem', justifyContent: 'flex-end', width: '100%' }}>
                <button
                  type="button"
                  className="btn btn-danger btn-xs"
                  onClick={() => handleHangupLaptopBridge(req.call_id)}
                >
                  End Request
                </button>
                <button
                  type="button"
                  className="btn btn-ok"
                  onClick={() => handleAnswerOnLaptop(req)}
                >
                  <PhoneCall size={15} /> Pick Up &amp; Talk on Laptop
                </button>
              </div>
            </div>
          )
        })()}
      >
        {(() => {
          const req = humanTransfers.find((t) => t.human_transfer_state === 'REQUESTED')
          if (!req) return null
          return (
            <div style={{ fontSize: '0.92rem', lineHeight: 1.5 }}>
              <p style={{ margin: '0 0 0.5rem' }}>
                <strong style={{ color: '#fca5a5' }}>{req.phone_number || req.call_id}</strong> is requesting transfer call to human dispatcher.
              </p>
              <p className="muted" style={{ margin: '0 0 0.4rem', fontSize: '0.84rem' }}>
                <strong>Reason:</strong> {req.reason}
              </p>
              <p className="muted" style={{ margin: 0, fontSize: '0.82rem' }}>
                Click <strong>Pick Up &amp; Talk on Laptop</strong> to speak directly through your laptop microphone and hear the caller live on your speakers.
              </p>
            </div>
          )
        })()}
      </DialogModal>

      {toast && (
        <div className="toast" role="status">
          {toast}
        </div>
      )}
    </div>
  )
}
