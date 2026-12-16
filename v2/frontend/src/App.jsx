import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Activity,
  AlertTriangle,
  Ambulance,
  Building2,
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
  Upload,
  UserCheck,
  Volume2,
} from 'lucide-react'
import TriageMap from './components/TriageMap.jsx'
import { DispatcherVoiceBridge, LiveAudioMonitor, decodeAudioFileToMonoWav, encodeMonoWav16Bit } from './utils/audioTools.js'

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
  const [clearingCalls, setClearingCalls] = useState(false)
  const bridgeRef = useRef(null)
  const dismissedTransfersRef = useRef(new Set())
  const refreshInFlightRef = useRef(false)
  const refreshPendingRef = useRef(false)
  const refreshTimerRef = useRef(null)
  const lastHeavyFetchRef = useRef(0)
  const hospitalInputsSyncedRef = useRef(false)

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
  const [hospitalModalOpen, setHospitalModalOpen] = useState(false)
  const [recordedModalOpen, setRecordedModalOpen] = useState(false)

  // Phase 11 Multi-Hospital Tenant state
  const [hospitalInfo, setHospitalInfo] = useState(null)
  const [hospitalApprovals, setHospitalApprovals] = useState([])
  const [hospitalStaff, setHospitalStaff] = useState([])
  const [hospPhonesInput, setHospPhonesInput] = useState('')
  const [hospAgentNumbersInput, setHospAgentNumbersInput] = useState('')
  const [hospSarvamKey, setHospSarvamKey] = useState('')
  const [hospNameInput, setHospNameInput] = useState('')
  const [hospCityInput, setHospCityInput] = useState('')
  const [hospAddressInput, setHospAddressInput] = useState('')
  const [hospLatInput, setHospLatInput] = useState('18.5204')
  const [hospLonInput, setHospLonInput] = useState('73.8567')
  const [hospPhoneMode, setHospPhoneMode] = useState('exotel_number')
  const [hospPublicNumber, setHospPublicNumber] = useState('')
  const [hospVirtualNumber, setHospVirtualNumber] = useState('')
  const [hospSipUri, setHospSipUri] = useState('')
  const [hospFallbackNums, setHospFallbackNums] = useState('')
  const [onboardingStatus, setOnboardingStatus] = useState(null)
  const [onboardingTestResult, setOnboardingTestResult] = useState(null)
  const [csvPatientsText, setCsvPatientsText] = useState('phone_number,name,priority_flag\n+919820011001,Asha Joshi,true\n+919820011002,Rohan Kulkarni,false')
  const [hospTab, setHospTab] = useState('details')
  const [mapPickTarget, setMapPickTarget] = useState('')
  const [dbOverview, setDbOverview] = useState(null)
  const [hospitalEmployees, setHospitalEmployees] = useState([])
  const [newEmpName, setNewEmpName] = useState('')
  const [newEmpPhone, setNewEmpPhone] = useState('')
  const [newEmpRole, setNewEmpRole] = useState('Duty Doctor')
  const [newEmpDept, setNewEmpDept] = useState('Emergency')
  const [newStaffUser, setNewStaffUser] = useState('')
  const [newStaffPass, setNewStaffPass] = useState('')
  const [newStaffName, setNewStaffName] = useState('')
  const [newStaffRole, setNewStaffRole] = useState('Dispatcher')
  const [newStaffAmbId, setNewStaffAmbId] = useState('')
  const [newAmbId, setNewAmbId] = useState('')
  const [newAmbName, setNewAmbName] = useState('')
  const [newAmbType, setNewAmbType] = useState('ALS')
  const [newAmbRegNumber, setNewAmbRegNumber] = useState('')
  const [newAmbDriverName, setNewAmbDriverName] = useState('')
  const [newAmbDriverPhone, setNewAmbDriverPhone] = useState('')
  const [newAmbLat, setNewAmbLat] = useState('18.5204')
  const [newAmbLon, setNewAmbLon] = useState('73.8567')
  const [gpsEditAmbId, setGpsEditAmbId] = useState('')
  const [gpsEditLat, setGpsEditLat] = useState('')
  const [gpsEditLon, setGpsEditLon] = useState('')
  const [ruleApproverName, setRuleApproverName] = useState('')
  const [ruleFollowupSec, setRuleFollowupSec] = useState('600')
  const [newHospName, setNewHospName] = useState('')
  const [newHospCity, setNewHospCity] = useState('Pune')
  const [newHospPhone, setNewHospPhone] = useState('')
  const [newHospAdminUser, setNewHospAdminUser] = useState('')
  const [newHospAdminPass, setNewHospAdminPass] = useState('')
  const [webhooks, setWebhooks] = useState([])
  const [webhookDeliveries, setWebhookDeliveries] = useState([])
  const [whName, setWhName] = useState('Hospital HMS')
  const [whUrl, setWhUrl] = useState('')
  const [whSecret, setWhSecret] = useState('')
  const [opsUsage, setOpsUsage] = useState(null)
  const [backupsList, setBackupsList] = useState([])
  const [demoRequestsList, setDemoRequestsList] = useState([])
  const [planTier, setPlanTier] = useState('starter')
  const [billingStatus, setBillingStatus] = useState('trial')
  const [monthlyQuota, setMonthlyQuota] = useState('500')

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

  // Recorded Call File Analyzer modal state
  const [recFile, setRecFile] = useState(null)
  const [recFilePreviewUrl, setRecFilePreviewUrl] = useState('')
  const [recPhone, setRecPhone] = useState('+919359107858')
  const [recLang, setRecLang] = useState('auto')
  const [recLandmark, setRecLandmark] = useState('')
  const [recPriority, setRecPriority] = useState(false)
  const [recCallbackPurpose, setRecCallbackPurpose] = useState('confirmation')
  const [recAnalyzing, setRecAnalyzing] = useState(false)
  const [recResult, setRecResult] = useState(null)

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

  const syncHospitalFormInputs = useCallback((hosp) => {
    if (!hosp) return
    setHospNameInput(hosp.name || '')
    setHospCityInput(hosp.city || 'Pune')
    setHospAddressInput(hosp.address || '')
    if (hosp.lat != null) setHospLatInput(String(hosp.lat))
    if (hosp.lon != null) setHospLonInput(String(hosp.lon))
    setHospPhoneMode(hosp.phone_mode || 'exotel_number')
    setHospPublicNumber(hosp.public_helpline_number || '')
    setHospVirtualNumber(hosp.exotel_virtual_number || '')
    setHospSipUri(hosp.sip_pbx_uri || '')
    setHospFallbackNums(hosp.fallback_pstn_numbers || '')
    setHospPhonesInput((hosp.phone_numbers || []).join(', '))
    setHospAgentNumbersInput(hosp.human_agent_numbers || '')
  }, [])

  const loadDashboardData = useCallback(async (opts = {}) => {
    if (!token || !user) return
    const force = Boolean(opts.force)
    const heavy = Boolean(opts.heavy) || (Date.now() - lastHeavyFetchRef.current > 30000)
    if (refreshInFlightRef.current) {
      if (force) refreshPendingRef.current = true
      return
    }
    refreshInFlightRef.current = true
    try {
      const [h, al, q, lc, cAll, ambs, smsRes, cbRes, htRes] = await Promise.all([
        apiFetch('/health', {}, token),
        apiFetch('/alerts', {}, token),
        apiFetch('/queue?include_dispatched=true', {}, token),
        apiFetch('/calls/live', {}, token),
        apiFetch('/calls', {}, token),
        apiFetch('/ambulances', {}, token),
        apiFetch('/sms/messages?limit=60', {}, token),
        apiFetch('/voice-callbacks?limit=60', {}, token),
        apiFetch('/human-transfers', {}, token),
      ])

      if (heavy) {
        lastHeavyFetchRef.current = Date.now()
        Promise.all([
          apiFetch('/patients', {}, token).catch(() => null),
          apiFetch('/audit-logs?limit=80', {}, token).catch(() => null),
          apiFetch('/recordings?limit=100', {}, token).catch(() => null),
          apiFetch('/followups', {}, token).catch(() => null),
          apiFetch('/employees/active?include_inactive=true', {}, token).catch(() => null),
          apiFetch('/hospitals/current', {}, token).catch(() => null),
          apiFetch('/hospitals/current/employees?include_inactive=true', {}, token).catch(() => null),
          apiFetch('/hospitals/current/database-overview', {}, token).catch(() => null),
          apiFetch('/hospitals/current/onboarding-status', {}, token).catch(() => null),
          apiFetch('/ops/usage', {}, token).catch(() => null),
        ]).then(([pts, logs, recs, fups, empRes, hospRes, dirEmpRes, dbOvRes, onbRes, usageRes]) => {
          if (pts) setPatients(pts.patients || [])
          if (logs) setAuditLogs(logs.logs || [])
          if (recs) setRecordings(recs.recordings || [])
          if (fups) setFollowups(fups.followups || [])
          if (empRes) {
            const empList = empRes.employees || []
            setEmployees(empList)
            setSelectedEmployeePhone((prev) => {
              if (prev && empList.some((e) => e.phone_number === prev)) return prev
              const firstActive =
                empList.find((e) => e.active && e.phone_number) || empList.find((e) => e.phone_number)
              return firstActive?.phone_number || ''
            })
          }
          if (hospRes?.hospital) {
            setHospitalInfo(hospRes.hospital)
            setHospitalApprovals(hospRes.rules_approvals || [])
            if (!hospitalInputsSyncedRef.current) {
              syncHospitalFormInputs(hospRes.hospital)
              hospitalInputsSyncedRef.current = true
            }
          }
          if (dirEmpRes) setHospitalEmployees(dirEmpRes.employees || [])
          if (dbOvRes) setDbOverview(dbOvRes)
          if (onbRes) setOnboardingStatus(onbRes)
          if (usageRes) {
            setOpsUsage(usageRes)
            if (usageRes?.subscription) {
              setPlanTier(usageRes.subscription.plan_tier || 'starter')
              setBillingStatus(usageRes.subscription.billing_status || 'trial')
              setMonthlyQuota(String(usageRes.subscription.monthly_call_quota ?? 500))
            }
          }
        })

        if (user.role === 'Admin' || user.role === 'Supervisor' || user.role === 'Dispatcher') {
          apiFetch('/api/v1/integration/webhooks/deliveries?limit=15', {}, token)
            .then((d) => setWebhookDeliveries(d.deliveries || []))
            .catch(() => {})
        }
        if (user.role === 'Admin' || user.role === 'Supervisor') {
          apiFetch('/api/v1/integration/webhooks', {}, token)
            .then((w) => setWebhooks(w.webhooks || []))
            .catch(() => {})
          apiFetch('/ops/backups?limit=10', {}, token)
            .then((b) => setBackupsList(b.backups || []))
            .catch(() => {})
          apiFetch('/ops/demo-requests?limit=20', {}, token)
            .then((dr) => setDemoRequestsList(dr.demo_requests || []))
            .catch(() => {})
          apiFetch('/hospitals/current/staff', {}, token)
            .then((st) => setHospitalStaff(st.staff || []))
            .catch(() => {})
        }
      }

      setHealth(h)
      setAlerts(al.alerts || [])
      setQueue(q.items || [])
      setLiveCalls(lc.calls || [])
      setCallsMap(cAll.calls || {})
      setAmbulances(ambs.ambulances || [])
      setSmsMessages(smsRes.messages || [])
      setVoiceCallbacks(cbRes.callbacks || [])
      setHumanTransfers(
        (htRes.transfers || []).filter((t) => !dismissedTransfersRef.current.has(t.call_id))
      )
    } catch (err) {
      notify(`Refresh warning: ${err.message}`)
    } finally {
      refreshInFlightRef.current = false
      if (refreshPendingRef.current) {
        refreshPendingRef.current = false
        setTimeout(() => loadDashboardData({ force: false }), 120)
      }
    }
  }, [token, user, notify, syncHospitalFormInputs])

  const scheduleRefresh = useCallback((delayMs = 350, opts = {}) => {
    if (refreshTimerRef.current) return
    refreshTimerRef.current = setTimeout(() => {
      refreshTimerRef.current = null
      loadDashboardData(opts)
    }, delayMs)
  }, [loadDashboardData])

  useEffect(() => {
    if (!user) return
    loadDashboardData({ force: true, heavy: true })
    if (!autoRefresh) return
    const id = setInterval(() => loadDashboardData(), 3000)
    return () => {
      clearInterval(id)
      if (refreshTimerRef.current) {
        clearTimeout(refreshTimerRef.current)
        refreshTimerRef.current = null
      }
    }
  }, [user, autoRefresh, loadDashboardData])

  useEffect(() => {
    if (!hospitalModalOpen) return
    if (hospitalInfo) syncHospitalFormInputs(hospitalInfo)
    loadDashboardData({ force: true, heavy: true })
  }, [hospitalModalOpen]) // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (recordingsModalOpen || auditModalOpen || patientsModalOpen) {
      loadDashboardData({ force: true, heavy: true })
    }
  }, [recordingsModalOpen, auditModalOpen, patientsModalOpen]) // eslint-disable-line react-hooks/exhaustive-deps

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
            if (!dismissedTransfersRef.current.has(msg.call_id)) {
              setHumanTransfers((prev) => {
                const filtered = prev.filter((t) => t.call_id !== msg.call_id)
                return [msg, ...filtered]
              })
              notify(`Human transfer requested by ${msg.phone_number || msg.call_id}`)
            }
          }
          if (msg.event_type === 'human_transfer.ended') {
            dismissedTransfersRef.current.add(msg.call_id)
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
          // Never hammer backend on high-frequency partial transcripts; debounce refresh on finalized events only
          if (msg.event_type !== 'transcript.partial') {
            scheduleRefresh(300)
          }
        }
      } catch {
        // Ignore malformed WS events
      }
    }

    return () => {
      ws.close()
    }
  }, [user, token, scheduleRefresh, notify])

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

  const canAdmin = user?.role === 'Admin' || user?.role === 'Supervisor'
  const canCrewAct = canAdmin || user?.role === 'Dispatcher' || user?.role === 'AmbulanceCrew'
  const canModify = canAdmin || user?.role === 'Dispatcher'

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
    if (clearingCalls) return
    setClearingCalls(true)
    if (mode === 'all') {
      if (audioMonitorRef.current) {
        audioMonitorRef.current.stop()
        audioMonitorRef.current = null
        setListeningCallId('')
      }
      if (bridgeRef.current) {
        bridgeRef.current.stop({ sendHangup: false })
        bridgeRef.current = null
      }
      setActiveBridgeCall(null)
      setHumanTransfers([])
      setLiveFeed([])
      setQueue([])
      setCallsMap({})
      setLiveCalls([])
      setRecordings([])
      setVoiceCallbacks([])
      setAlerts([])
      setSelectedId('')
    } else {
      setQueue((prev) =>
        prev.filter((item) => {
          const cid = String(item.call_id || '')
          const ph = String(item.phone_number || '')
          return !(cid.startsWith('sim-') || cid.startsWith('CA') || cid.startsWith('mic-') || ph.startsWith('+919000'))
        })
      )
    }
    try {
      const res = await apiFetch(
        '/admin/clear-calls',
        { method: 'POST', body: JSON.stringify({ mode }) },
        token
      )
      notify(`Cleared ${res.deleted_calls ?? 0} ${mode === 'all' ? '' : 'demo '}calls & refreshed queue`)
      await loadDashboardData({ force: true, heavy: false })
    } catch (err) {
      notify(`Clear failed: ${err.message}`)
      await loadDashboardData({ force: true, heavy: false })
    } finally {
      setClearingCalls(false)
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
    if (callId) {
      dismissedTransfersRef.current.add(callId)
      setHumanTransfers((prev) => prev.filter((t) => t.call_id !== callId))
    }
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
    notify('Call closed & human transfer request ended')
    scheduleRefresh(150, { force: true })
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

  function handlePickRecordedFile(file) {
    if (recFilePreviewUrl) {
      URL.revokeObjectURL(recFilePreviewUrl)
    }
    setRecFile(file || null)
    setRecResult(null)
    if (file) {
      setRecFilePreviewUrl(URL.createObjectURL(file))
    } else {
      setRecFilePreviewUrl('')
    }
  }

  async function handleAnalyzeRecordedCall(alsoTriggerCallback = false) {
    if (!recFile) {
      notify('Choose a recorded call audio file first')
      return
    }
    if (!recPhone.trim()) {
      notify('Enter caller phone number for queue & AI callback')
      return
    }
    setRecAnalyzing(true)
    try {
      const encoded = await decodeAudioFileToMonoWav(recFile, 8000)
      const body = {
        phone_number: recPhone.trim(),
        language_code: recLang || 'auto',
        landmark: recLandmark.trim(),
        priority_customer: recPriority,
        trigger_ai_callback: Boolean(alsoTriggerCallback),
        callback_purpose: recCallbackPurpose,
        filename: encoded.filename,
        mime_type: encoded.mimeType,
      }
      if (encoded.wavBase64) body.wav_base64 = encoded.wavBase64
      if (encoded.rawBase64) body.raw_audio_base64 = encoded.rawBase64

      const res = await apiFetch(
        '/calls/upload-recorded',
        { method: 'POST', body: JSON.stringify(body) },
        token
      )
      setRecResult(res)
      if (res.incident?.incident_id) {
        setSelectedId(res.incident.incident_id)
      }
      notify(
        alsoTriggerCallback
          ? `Analyzed recorded call (${res.incident?.medical_score ?? 0}) & initiated AI callback to ${recPhone.trim()}`
          : `Analyzed recorded call (${res.incident?.medical_score ?? 0}) & added to priority queue`
      )
      await loadDashboardData({ force: true, heavy: true })
    } catch (err) {
      notify(`Recorded call analysis failed: ${err.message}`)
    } finally {
      setRecAnalyzing(false)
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

  async function handleUpdateHospitalSettings(e) {
    e.preventDefault()
    try {
      const phones = hospPhonesInput
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean)
      const body = {
        name: hospNameInput.trim() || undefined,
        city: hospCityInput.trim() || undefined,
        address: hospAddressInput.trim(),
        lat: hospLatInput.trim() !== '' ? Number(hospLatInput) : undefined,
        lon: hospLonInput.trim() !== '' ? Number(hospLonInput) : undefined,
        phone_mode: hospPhoneMode,
        public_helpline_number: hospPublicNumber.trim(),
        exotel_virtual_number: hospVirtualNumber.trim(),
        sip_pbx_uri: hospSipUri.trim(),
        fallback_pstn_numbers: hospFallbackNums.trim() || hospAgentNumbersInput.trim(),
        phone_numbers: phones,
        human_agent_numbers: hospAgentNumbersInput.trim() || hospFallbackNums.trim(),
      }
      if (hospSarvamKey.trim()) body.sarvam_api_key = hospSarvamKey.trim()
      await apiFetch('/hospitals/current', { method: 'PUT', body: JSON.stringify(body) }, token)
      setHospSarvamKey('')
      notify('Updated hospital details, phone setup & failover staff numbers')
      await loadDashboardData()
    } catch (err) {
      notify(`Hospital update failed: ${err.message}`)
    }
  }

  async function handleImportPatientsCsv(e) {
    e.preventDefault()
    if (!csvPatientsText.trim()) return
    try {
      const res = await apiFetch(
        '/patients/import-csv',
        { method: 'POST', body: JSON.stringify({ csv_text: csvPatientsText }) },
        token
      )
      notify(`Imported ${res.imported_count} registered patients (${res.skipped_count} skipped)`)
      await loadDashboardData()
    } catch (err) {
      notify(`CSV import failed: ${err.message}`)
    }
  }

  async function handleRunOnboardingTestCall() {
    try {
      const res = await apiFetch('/hospitals/current/test-call', { method: 'POST', body: JSON.stringify({}) }, token)
      setOnboardingTestResult(res)
      notify(
        `Onboarding test call passed: routed=${res.routed_hospital_id}, caller preserved=${res.preserved_caller_number}`
      )
      await loadDashboardData()
    } catch (err) {
      notify(`Onboarding test call failed: ${err.message}`)
    }
  }

  async function handleAddHospitalStaff(e) {
    e.preventDefault()
    try {
      await apiFetch(
        '/hospitals/current/staff',
        {
          method: 'POST',
          body: JSON.stringify({
            username: newStaffUser.trim(),
            password: newStaffPass,
            display_name: newStaffName.trim() || newStaffUser.trim(),
            role: newStaffRole,
            assigned_ambulance_id: newStaffRole === 'AmbulanceCrew' ? newStaffAmbId.trim() : '',
          }),
        },
        token
      )
      setNewStaffUser('')
      setNewStaffPass('')
      setNewStaffName('')
      setNewStaffAmbId('')
      notify(`Added ${newStaffRole} user`)
      await loadDashboardData()
    } catch (err) {
      notify(`Add staff error: ${err.message}`)
    }
  }

  async function handleAddHospitalAmbulance(e) {
    e.preventDefault()
    try {
      await apiFetch(
        '/ambulances',
        {
          method: 'POST',
          body: JSON.stringify({
            ambulance_id: newAmbId.trim(),
            unit_name: newAmbName.trim() || newAmbId.trim(),
            vehicle_type: newAmbType.trim() || 'ALS',
            registration_number: newAmbRegNumber.trim(),
            driver_name: newAmbDriverName.trim(),
            driver_phone: newAmbDriverPhone.trim(),
            lat: Number(newAmbLat),
            lon: Number(newAmbLon),
          }),
        },
        token
      )
      setNewAmbId('')
      setNewAmbName('')
      setNewAmbRegNumber('')
      setNewAmbDriverName('')
      setNewAmbDriverPhone('')
      notify(`Registered ambulance ${newAmbId.trim()} on map`)
      await loadDashboardData()
    } catch (err) {
      notify(`Add ambulance error: ${err.message}`)
    }
  }

  async function handleUpdateAmbulanceGps(ambId, nextLat, nextLon) {
    try {
      await apiFetch(
        `/ambulances/${ambId}/location`,
        {
          method: 'PUT',
          body: JSON.stringify({ lat: Number(nextLat), lon: Number(nextLon) }),
        },
        token
      )
      setGpsEditAmbId('')
      notify(`Live GPS updated for ${ambId} (${Number(nextLat).toFixed(4)}, ${Number(nextLon).toFixed(4)})`)
      await loadDashboardData()
    } catch (err) {
      notify(`GPS update failed: ${err.message}`)
    }
  }

  async function handleCallAmbulanceDriver(amb) {
    try {
      const res = await apiFetch(
        `/ambulances/${amb.id}/call-driver`,
        { method: 'POST', body: JSON.stringify({}) },
        token
      )
      notify(`Monitor calling ${amb.driver_name || amb.id} at ${res.driver_phone} (${res.status})`)
      await loadDashboardData()
    } catch (err) {
      notify(`Driver call error: ${err.message}`)
    }
  }

  async function handleAddDirectoryEmployee(e) {
    e.preventDefault()
    try {
      await apiFetch(
        '/hospitals/current/employees',
        {
          method: 'POST',
          body: JSON.stringify({
            name: newEmpName.trim(),
            phone_number: newEmpPhone.trim(),
            role_title: newEmpRole.trim() || 'Duty Officer',
            department: newEmpDept.trim() || 'Emergency',
          }),
        },
        token
      )
      setNewEmpName('')
      setNewEmpPhone('')
      notify(`Added forwarding employee ${newEmpName.trim()}`)
      await loadDashboardData()
    } catch (err) {
      notify(`Add employee failed: ${err.message}`)
    }
  }

  async function handleToggleDirectoryEmployee(emp) {
    try {
      await apiFetch(
        `/hospitals/current/employees/${emp.id}`,
        { method: 'PATCH', body: JSON.stringify({ active: !emp.active }) },
        token
      )
      await loadDashboardData()
    } catch (err) {
      notify(`Employee update failed: ${err.message}`)
    }
  }

  async function handleDeleteDirectoryEmployee(empId) {
    try {
      await apiFetch(`/hospitals/current/employees/${empId}`, { method: 'DELETE' }, token)
      await loadDashboardData()
    } catch (err) {
      notify(`Employee delete failed: ${err.message}`)
    }
  }

  async function handleRecordRulesApproval(e) {
    e.preventDefault()
    try {
      await apiFetch(
        '/hospitals/current/rules-approval',
        {
          method: 'POST',
          body: JSON.stringify({
            approved_by: ruleApproverName.trim() || user?.display_name || 'Clinical Lead',
            followup_interval_seconds: Number(ruleFollowupSec) || 600,
            notes: 'Clinician approved priority queue & safety rules for this hospital',
          }),
        },
        token
      )
      setRuleApproverName('')
      notify('Recorded clinician rules approval')
      await loadDashboardData()
    } catch (err) {
      notify(`Approval error: ${err.message}`)
    }
  }

  async function handleOnboardNewHospital(e) {
    e.preventDefault()
    try {
      const res = await apiFetch(
        '/hospitals',
        {
          method: 'POST',
          body: JSON.stringify({
            name: newHospName.trim(),
            city: newHospCity.trim() || 'Pune',
            phone_numbers: newHospPhone ? [newHospPhone.trim()] : [],
            admin_username: newHospAdminUser.trim(),
            admin_password: newHospAdminPass,
          }),
        },
        token
      )
      setNewHospName('')
      setNewHospPhone('')
      setNewHospAdminUser('')
      setNewHospAdminPass('')
      notify(`Onboarded isolated hospital ${res.hospital?.hospital_id} (${res.hospital?.name})`)
      await loadDashboardData()
    } catch (err) {
      notify(`Onboard error: ${err.message}`)
    }
  }

  async function handleAddWebhook(e) {
    e.preventDefault()
    try {
      const res = await apiFetch(
        '/api/v1/integration/webhooks',
        {
          method: 'POST',
          body: JSON.stringify({
            name: whName.trim() || 'Hospital HMS Webhook',
            target_url: whUrl.trim(),
            signing_secret: whSecret.trim(),
          }),
        },
        token
      )
      setWhUrl('')
      setWhSecret('')
      notify(`Registered signed webhook ${res.webhook?.id}`)
      await loadDashboardData()
    } catch (err) {
      notify(`Webhook error: ${err.message}`)
    }
  }

  async function handleTestWebhook() {
    try {
      const res = await apiFetch('/api/v1/integration/webhooks/test', { method: 'POST', body: JSON.stringify({}) }, token)
      notify(`Queued ${res.queued_count} signed test webhook(s)`)
      setTimeout(loadDashboardData, 350)
    } catch (err) {
      notify(`Test webhook error: ${err.message}`)
    }
  }

  async function handleDeleteWebhook(whId) {
    try {
      await apiFetch(`/api/v1/integration/webhooks/${whId}`, { method: 'DELETE' }, token)
      notify(`Deleted webhook ${whId}`)
      await loadDashboardData()
    } catch (err) {
      notify(`Delete error: ${err.message}`)
    }
  }

  async function handleDownloadIntegrationCsv(kind) {
    try {
      const resp = await fetch(`/api/v1/integration/${kind}/export.csv`, {
        headers: { Authorization: `Bearer ${token}` },
      })
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`)
      const text = await resp.text()
      const blob = new Blob([text], { type: 'text/csv;charset=utf-8' })
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = `${kind}_${user?.hospital_id || 'export'}.csv`
      a.click()
      URL.revokeObjectURL(url)
    } catch (err) {
      notify(`CSV export error: ${err.message}`)
    }
  }

  async function handleUpdateSubscription(e) {
    e.preventDefault()
    try {
      await apiFetch(
        '/ops/subscription',
        {
          method: 'PUT',
          body: JSON.stringify({
            plan_tier: planTier,
            billing_status: billingStatus,
            monthly_call_quota: Number(monthlyQuota) || 500,
          }),
        },
        token
      )
      notify('Updated hospital subscription plan')
      await loadDashboardData()
    } catch (err) {
      notify(`Subscription update error: ${err.message}`)
    }
  }

  async function handleCreateBackup() {
    try {
      const res = await apiFetch('/ops/backups', { method: 'POST' }, token)
      notify(`Created verified backup ${res.backup?.id} (${res.backup?.size_bytes || 0} bytes)`)
      await loadDashboardData()
    } catch (err) {
      notify(`Backup error: ${err.message}`)
    }
  }

  async function handleRestoreBackup(bkpId) {
    try {
      const res = await apiFetch(`/ops/backups/${bkpId}/restore`, { method: 'POST' }, token)
      notify(`Restored database from ${bkpId} (verified SHA-256)`)
      await loadDashboardData()
      return res
    } catch (err) {
      notify(`Restore error: ${err.message}`)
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
      dismissedTransfersRef.current.add(callId)
      setHumanTransfers((prev) => prev.filter((t) => t.call_id !== callId))
      notify(`Transferring call to ${employeeName || targetPhone} (${res.transfer_target || targetPhone})`)
      scheduleRefresh(150, { force: true })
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
            <span>
              Phase 11 Console &bull; {hospitalInfo?.name || user?.hospital_id || 'Default Hospital'} &bull; Tenant Isolated
            </span>
          </div>
          <div className="status-pills">
            <span className="pill ok">
              <Building2 size={12} /> {user?.hospital_id || 'HOSP-DEFAULT'}
            </span>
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
            <>
              <button
                type="button"
                className="btn btn-primary btn-xs"
                onClick={() => setSimModalOpen(true)}
              >
                <Plus size={14} /> New / Mic Call
              </button>
              <button
                type="button"
                className="btn btn-ok btn-xs"
                onClick={() => {
                  setRecResult(null)
                  setRecordedModalOpen(true)
                }}
              >
                <Upload size={14} /> Recorded Call File
              </button>
            </>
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
          <button
            type="button"
            className="btn btn-ghost btn-xs"
            onClick={() => setHospitalModalOpen(true)}
          >
            <Building2 size={14} /> Hospital &amp; Fleet Hub ({user?.hospital_id || 'HOSP-DEFAULT'})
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
                  disabled={clearingCalls}
                  onClick={() => handleClearCalls('demo')}
                  title="Remove test/demo calls while keeping real Exotel phone calls"
                >
                  {clearingCalls ? 'Clearing...' : 'Clear Demo Calls'}
                </button>
                <button
                  type="button"
                  className="btn btn-xs btn-danger"
                  disabled={clearingCalls}
                  onClick={() => handleClearCalls('all')}
                  title="Clear entire call queue and free all ambulances"
                >
                  {clearingCalls ? 'Clearing...' : 'Clear All'}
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
                  <button type="submit" className="btn btn-ghost btn-xs" disabled={!canCrewAct}>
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
            hospital={hospitalInfo}
            incidents={queue}
            ambulances={ambulances}
            selectedIncident={selectedIncident}
            onSelectIncident={(id) => setSelectedId(id)}
            pickMode={pickOnMap || Boolean(mapPickTarget)}
            onPickCoordinate={({ lat, lon }) => {
              if (mapPickTarget === 'hospital') {
                setHospLatInput(String(lat))
                setHospLonInput(String(lon))
                setMapPickTarget('')
                setHospitalModalOpen(true)
                setHospTab('details')
                notify(`Pinned hospital location (${lat}, ${lon}) — click Save Setup to persist`)
              } else if (mapPickTarget === 'new_ambulance') {
                setNewAmbLat(String(lat))
                setNewAmbLon(String(lon))
                setMapPickTarget('')
                setHospitalModalOpen(true)
                setHospTab('ambulances')
                notify(`Pinned new ambulance base (${lat}, ${lon})`)
              } else if (mapPickTarget && mapPickTarget.startsWith('amb:')) {
                const targetAmbId = mapPickTarget.slice(4)
                setMapPickTarget('')
                handleUpdateAmbulanceGps(targetAmbId, lat, lon)
              } else {
                setLocLat(String(lat))
                setLocLon(String(lon))
                setPickOnMap(false)
                notify(`Pinned coordinates (${lat}, ${lon}) — click Save Location to persist`)
              }
            }}
          />

          <div className="fleet-list">
            {ambulances.map((amb) => (
              <div key={amb.id} className="fleet-row" style={{ flexWrap: 'wrap', gap: '0.4rem' }}>
                <div style={{ minWidth: 0 }}>
                  <strong>{amb.id}</strong>{' '}
                  <span className="pill">{amb.vehicle_type}</span>{' '}
                  {amb.registration_number && <span className="pill ok">{amb.registration_number}</span>}{' '}
                  <span className="muted">{amb.unit_name}</span>
                  {(amb.driver_name || amb.driver_phone) && (
                    <div className="muted" style={{ fontSize: '0.73rem', marginTop: '0.15rem' }}>
                      Driver: <strong>{amb.driver_name || 'Crew'}</strong> {amb.driver_phone ? `(${amb.driver_phone})` : ''} &bull;{' '}
                      <span className="mono">
                        {Number(amb.lat).toFixed(4)}, {Number(amb.lon).toFixed(4)}
                      </span>
                    </div>
                  )}
                </div>
                <div style={{ display: 'flex', gap: '0.3rem', alignItems: 'center', flexWrap: 'wrap' }}>
                  <span className={`pill ${amb.availability ? 'ok' : 'high'}`}>
                    {amb.availability ? 'available' : `busy (${amb.assigned_incident_id || 'dispatched'})`}
                  </span>
                  {canModify && amb.driver_phone && (
                    <button
                      type="button"
                      className="btn btn-primary btn-xs"
                      onClick={() => handleCallAmbulanceDriver(amb)}
                      title={`Call ${amb.driver_name || 'Driver'} (${amb.driver_phone})`}
                    >
                      <PhoneCall size={12} /> Call Driver
                    </button>
                  )}
                  {canCrewAct && (
                    <button
                      type="button"
                      className="btn btn-ghost btn-xs"
                      onClick={() => {
                        setMapPickTarget(`amb:${amb.id}`)
                        notify(`Click anywhere on the map to move live GPS of ${amb.id}`)
                      }}
                    >
                      <Crosshair size={12} /> Move GPS
                    </button>
                  )}
                  {!amb.availability &&
                    canCrewAct &&
                    (user?.role !== 'AmbulanceCrew' || !user?.assigned_ambulance_id || user.assigned_ambulance_id === amb.id) && (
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

      {/* Dialog: Separate Small Window — Recorded Call Audio Analyzer + AI Callback */}
      <DialogModal
        open={recordedModalOpen}
        onClose={() => !recAnalyzing && setRecordedModalOpen(false)}
        title="Recorded Call Analyzer &amp; AI Callback"
        labelledBy="rec-analyzer-modal-title"
        footer={
          <div style={{ display: 'flex', gap: '0.45rem', flexWrap: 'wrap', justifyContent: 'space-between', width: '100%' }}>
            <button
              type="button"
              className="btn btn-ghost btn-xs"
              disabled={recAnalyzing}
              onClick={() => setRecordedModalOpen(false)}
            >
              Close
            </button>
            <div style={{ display: 'flex', gap: '0.45rem', flexWrap: 'wrap' }}>
              <button
                type="button"
                className="btn btn-primary btn-xs"
                disabled={recAnalyzing || !recFile}
                onClick={() => handleAnalyzeRecordedCall(false)}
              >
                <Upload size={13} /> {recAnalyzing ? 'Analyzing...' : 'Analyze Recorded Call'}
              </button>
              <button
                type="button"
                className="btn btn-ok btn-xs"
                disabled={recAnalyzing || !recFile}
                onClick={() => handleAnalyzeRecordedCall(true)}
              >
                <PhoneCall size={13} /> {recAnalyzing ? 'Processing...' : 'Analyze & AI Callback'}
              </button>
            </div>
          </div>
        }
      >
        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
          <p className="muted" style={{ margin: 0, fontSize: '0.82rem' }}>
            Upload a pre-recorded call file (<code>.wav</code>, <code>.mp3</code>, <code>.m4a</code>, <code>.ogg</code>, <code>.webm</code>). It runs Sarvam STT + translation, 7-layer filtering, urgency scoring, priority queue dispatch, and AI callback on the caller number.
          </p>

          <div className="field">
            <label htmlFor="rec-audio-file">Recorded Call File</label>
            <input
              id="rec-audio-file"
              type="file"
              accept="audio/*,.wav,.mp3,.m4a,.ogg,.webm,.aac,.flac"
              className="input"
              onChange={(e) => handlePickRecordedFile(e.target.files?.[0] || null)}
            />
          </div>

          {recFilePreviewUrl && (
            <div className="subcard" style={{ padding: '0.5rem 0.65rem' }}>
              <div className="muted" style={{ fontSize: '0.75rem', marginBottom: '0.3rem' }}>
                Preview: <strong>{recFile?.name}</strong> ({Math.round((recFile?.size || 0) / 1024)} KB)
              </div>
              <audio controls src={recFilePreviewUrl} style={{ width: '100%' }} />
            </div>
          )}

          <div className="inline-form-row">
            <div className="field" style={{ flex: '1 1 160px' }}>
              <label htmlFor="rec-phone">Caller Phone Number</label>
              <input
                id="rec-phone"
                className="input mono"
                value={recPhone}
                onChange={(e) => setRecPhone(e.target.value)}
                placeholder="+919359107858"
                required
              />
            </div>
            <div className="field" style={{ flex: '1 1 150px' }}>
              <label htmlFor="rec-lang">Speech Language</label>
              <select id="rec-lang" className="select" value={recLang} onChange={(e) => setRecLang(e.target.value)}>
                <option value="auto">Auto-Detect (Recommended)</option>
                <option value="hi-IN">Hindi (hi-IN)</option>
                <option value="mr-IN">Marathi (mr-IN)</option>
                <option value="en-IN">English (en-IN)</option>
                <option value="ta-IN">Tamil (ta-IN)</option>
                <option value="te-IN">Telugu (te-IN)</option>
              </select>
            </div>
          </div>

          <div className="inline-form-row">
            <div className="field" style={{ flex: '2 1 180px' }}>
              <label htmlFor="rec-landmark">Location / Landmark (Optional)</label>
              <input
                id="rec-landmark"
                className="input"
                value={recLandmark}
                onChange={(e) => setRecLandmark(e.target.value)}
                placeholder="e.g. Swargate Bus Stand, Pune"
              />
            </div>
            <div className="field" style={{ flex: '1 1 150px' }}>
              <label htmlFor="rec-cb-purpose">AI Callback Script</label>
              <select
                id="rec-cb-purpose"
                className="select"
                value={recCallbackPurpose}
                onChange={(e) => setRecCallbackPurpose(e.target.value)}
              >
                <option value="confirmation">Confirmation Call</option>
                <option value="waiting_update">Waiting Status Update</option>
                <option value="arrival_followup">Arrival Check Call</option>
              </select>
            </div>
          </div>

          <label style={{ display: 'flex', alignItems: 'center', gap: '0.4rem', fontSize: '0.82rem' }}>
            <input type="checkbox" checked={recPriority} onChange={(e) => setRecPriority(e.target.checked)} />
            Priority / Registered VIP Caller
          </label>

          {recResult?.incident && (
            <div className="subcard" style={{ borderColor: 'rgba(34,197,94,0.55)', background: 'rgba(15,23,42,0.75)' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '0.4rem', flexWrap: 'wrap', gap: '0.35rem' }}>
                <div>
                  <span className={`pill ${recResult.incident.urgency_level === 'Critical' ? 'critical' : recResult.incident.urgency_level === 'High' ? 'high' : 'ok'}`}>
                    Score: {recResult.incident.medical_score ?? recResult.call?.urgency_score ?? 0} &bull; {recResult.incident.urgency_level} (Level {recResult.incident.medical_level})
                  </span>
                  <span className="pill" style={{ marginLeft: '0.35rem' }}>
                    {recResult.incident.detected_language || 'en-IN'}
                  </span>
                </div>
                <span className="mono muted" style={{ fontSize: '0.74rem' }}>{recResult.call_id}</span>
              </div>
              <div style={{ fontSize: '0.8rem', marginBottom: '0.35rem' }}>
                <div><strong>Original:</strong> {recResult.incident.original_transcript || 'No speech captured'}</div>
                <div><strong>English:</strong> {recResult.incident.english_transcript || 'No translation captured'}</div>
              </div>
              {recResult.callback && (
                <div style={{ fontSize: '0.78rem', marginBottom: '0.45rem' }}>
                  <span className={`pill ${recResult.callback.status === 'FAILED' ? 'critical' : 'ok'}`}>
                    AI Callback ({recResult.callback.phone_number}): {recResult.callback.status}
                  </span>
                  {recResult.callback.last_error && (
                    <span className="error-text"> ({recResult.callback.last_error})</span>
                  )}
                </div>
              )}
              <div style={{ display: 'flex', gap: '0.35rem', flexWrap: 'wrap' }}>
                <button
                  type="button"
                  className="btn btn-xs btn-ok"
                  onClick={() => handleTriggerVoiceCallback(recResult.incident.incident_id, 'confirmation')}
                >
                  <PhoneCall size={12} /> AI Confirm Call
                </button>
                <button
                  type="button"
                  className="btn btn-xs btn-ghost"
                  onClick={() => handleTriggerVoiceCallback(recResult.incident.incident_id, 'arrival_followup')}
                >
                  <PhoneCall size={12} /> AI Arrival Call
                </button>
                <button
                  type="button"
                  className="btn btn-xs btn-primary"
                  onClick={() => {
                    setSelectedId(recResult.incident.incident_id)
                    setRecordedModalOpen(false)
                  }}
                >
                  Open in Main Dashboard
                </button>
              </div>
            </div>
          )}
        </div>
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
        <form onSubmit={handleAddVipPatient} style={{ marginBottom: '0.85rem' }}>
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
        {canModify && (
          <form onSubmit={handleImportPatientsCsv} className="subcard" style={{ marginBottom: '0.85rem' }}>
            <div style={{ fontSize: '0.78rem', fontWeight: 700, marginBottom: '0.35rem' }}>
              Bulk CSV Import (phone_number, name, priority_flag)
            </div>
            <textarea
              className="textarea mono"
              rows={3}
              value={csvPatientsText}
              onChange={(e) => setCsvPatientsText(e.target.value)}
            />
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginTop: '0.4rem', gap: '0.5rem' }}>
              <input
                type="file"
                accept=".csv,text/csv"
                onChange={(e) => {
                  const file = e.target.files?.[0]
                  if (!file) return
                  const reader = new FileReader()
                  reader.onload = () => setCsvPatientsText(String(reader.result || ''))
                  reader.readAsText(file)
                }}
              />
              <button type="submit" className="btn btn-ok btn-xs">
                Import Registered CSV
              </button>
            </div>
          </form>
        )}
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
                  Close Call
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

      {/* Dialog: Phase 11 Hospital Tenant Settings, RBAC Staff & Rules Approval */}
      <DialogModal
        open={hospitalModalOpen}
        onClose={() => setHospitalModalOpen(false)}
        title={`Hospital Details, Fleet, Employees & Database — ${hospitalInfo?.name || user?.hospital_id || 'HOSP-DEFAULT'}`}
        labelledBy="hosp-modal-title"
        footer={
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', width: '100%' }}>
            <button type="button" className="btn btn-ghost btn-xs" onClick={loadDashboardData}>
              <RefreshCw size={12} /> Sync Database
            </button>
            <button type="button" className="btn btn-ghost btn-xs" onClick={() => setHospitalModalOpen(false)}>
              Close
            </button>
          </div>
        }
      >
        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.85rem', maxHeight: '72vh', overflowY: 'auto' }}>
          <div className="subcard">
            <div style={{ fontSize: '0.82rem', display: 'flex', flexWrap: 'wrap', gap: '0.45rem', alignItems: 'center' }}>
              <span className="pill ok">ID: {hospitalInfo?.hospital_id || user?.hospital_id}</span>
              <span className="pill">City: {hospitalInfo?.city || 'Pune'}</span>
              {hospitalInfo?.address && <span className="pill">Address: {hospitalInfo.address}</span>}
              {hospitalInfo?.lat != null && hospitalInfo?.lon != null && (
                <span className="pill mono">
                  GPS: {Number(hospitalInfo.lat).toFixed(4)}, {Number(hospitalInfo.lon).toFixed(4)}
                </span>
              )}
              <span className="pill">Your Role: {user?.role}</span>
              {user?.assigned_ambulance_id && <span className="pill">Unit: {user.assigned_ambulance_id}</span>}
              <span className="pill">
                Helplines: {(hospitalInfo?.phone_numbers || []).join(', ') || 'Default System Number'}
              </span>
            </div>
            {hospitalApprovals.length > 0 && (
              <div style={{ marginTop: '0.45rem', fontSize: '0.78rem' }} className="muted">
                Latest Rules Sign-Off: <strong>{hospitalApprovals[0].approved_by}</strong> &bull; Follow-up:{' '}
                {hospitalApprovals[0].followup_interval_seconds}s ({hospitalApprovals[0].rules_version})
              </div>
            )}
          </div>

          {/* 5-Tab Hospital Hub Navigation */}
          <div style={{ display: 'flex', gap: '0.35rem', flexWrap: 'wrap' }}>
            {[
              { id: 'details', label: 'Hospital Details & Location' },
              { id: 'ambulances', label: `Ambulances & Tracking (${ambulances.length})` },
              { id: 'employees', label: `Employees & Forwarding (${hospitalEmployees.length})` },
              { id: 'database', label: 'Database Explorer' },
              { id: 'ops', label: 'Integrations & Admin' },
            ].map((t) => (
              <button
                key={t.id}
                type="button"
                className={`btn btn-xs ${hospTab === t.id ? 'btn-primary' : 'btn-ghost'}`}
                onClick={() => setHospTab(t.id)}
              >
                {t.label}
              </button>
            ))}
          </div>

          {hospTab === 'details' && (
            canAdmin ? (
              <form className="subcard" onSubmit={handleUpdateHospitalSettings}>
                <h4 style={{ margin: '0 0 0.45rem' }}>Hospital Profile, Physical Location &amp; Telephony Setup</h4>
                <div className="inline-form-row" style={{ marginBottom: '0.45rem' }}>
                  <input
                    className="input"
                    value={hospNameInput}
                    onChange={(e) => setHospNameInput(e.target.value)}
                    placeholder="Hospital Name"
                  />
                  <input
                    className="input"
                    value={hospCityInput}
                    onChange={(e) => setHospCityInput(e.target.value)}
                    placeholder="City"
                  />
                  <select className="select" value={hospPhoneMode} onChange={(e) => setHospPhoneMode(e.target.value)}>
                    <option value="call_forwarding">Option A: Call Forwarding (Keep Hospital Number)</option>
                    <option value="sip_pbx">Option B: Existing PBX / Call Centre (Exotel StreamKit SIP)</option>
                    <option value="exotel_number">Option C: New Exotel Number</option>
                  </select>
                </div>
                <div className="inline-form-row" style={{ marginBottom: '0.45rem' }}>
                  <input
                    className="input"
                    style={{ flex: '2 1 210px' }}
                    value={hospAddressInput}
                    onChange={(e) => setHospAddressInput(e.target.value)}
                    placeholder="Full Hospital Street Address (e.g. 120 FC Road, Shivajinagar, Pune)"
                  />
                  <input
                    className="input mono"
                    value={hospLatInput}
                    onChange={(e) => setHospLatInput(e.target.value)}
                    placeholder="Hospital Lat (18.5204)"
                  />
                  <input
                    className="input mono"
                    value={hospLonInput}
                    onChange={(e) => setHospLonInput(e.target.value)}
                    placeholder="Hospital Lon (73.8567)"
                  />
                  <button
                    type="button"
                    className="btn btn-ghost btn-xs"
                    onClick={() => {
                      setHospitalModalOpen(false)
                      setMapPickTarget('hospital')
                      notify('Click anywhere on the Dispatch Map to pin Hospital Location')
                    }}
                  >
                    <Crosshair size={13} /> Pin Hospital on Map
                  </button>
                </div>
                <div className="inline-form-row" style={{ marginBottom: '0.45rem' }}>
                  <input
                    className="input"
                    value={hospPublicNumber}
                    onChange={(e) => setHospPublicNumber(e.target.value)}
                    placeholder="Hospital Public Helpline (e.g. +912066001111)"
                  />
                  <input
                    className="input"
                    value={hospVirtualNumber}
                    onChange={(e) => setHospVirtualNumber(e.target.value)}
                    placeholder="Exotel Virtual ExoPhone (e.g. 02048565903)"
                  />
                  {hospPhoneMode === 'sip_pbx' && (
                    <input
                      className="input"
                      value={hospSipUri}
                      onChange={(e) => setHospSipUri(e.target.value)}
                      placeholder="StreamKit SIP PBX URI (sip:triage@pbx.hosp.org)"
                    />
                  )}
                </div>
                <div className="inline-form-row">
                  <input
                    className="input"
                    value={hospPhonesInput}
                    onChange={(e) => setHospPhonesInput(e.target.value)}
                    placeholder="All dialled numbers (comma-separated)"
                  />
                  <input
                    className="input"
                    value={hospFallbackNums}
                    onChange={(e) => setHospFallbackNums(e.target.value)}
                    placeholder="Desk / Failover Staff Phones (+919...)"
                  />
                  <input
                    className="input"
                    type="password"
                    value={hospSarvamKey}
                    onChange={(e) => setHospSarvamKey(e.target.value)}
                    placeholder="New Sarvam API key (optional)"
                  />
                  <button type="submit" className="btn btn-primary btn-xs">
                    Save Setup &amp; Hospital Location
                  </button>
                </div>
                {onboardingStatus?.telephony_endpoints && (
                  <div className="muted" style={{ fontSize: '0.74rem', marginTop: '0.45rem', lineHeight: 1.45 }}>
                    <div>
                      <strong>Stream WS:</strong> <span className="mono">{onboardingStatus.telephony_endpoints.exotel_stream_ws}</span>
                    </div>
                    <div>
                      <strong>Desk Transfer:</strong> <span className="mono">{onboardingStatus.telephony_endpoints.exotel_connect_agent}</span>{' '}
                      &bull; <strong>Forwarding/SIP Failover:</strong>{' '}
                      <span className="mono">{onboardingStatus.telephony_endpoints.exotel_failover_connect}</span>
                    </div>
                  </div>
                )}
                <div style={{ display: 'flex', gap: '0.5rem', alignItems: 'center', marginTop: '0.55rem', flexWrap: 'wrap' }}>
                  <button type="button" className="btn btn-ok btn-xs" onClick={handleRunOnboardingTestCall}>
                    <PhoneCall size={13} /> Run Onboarding Test Call
                  </button>
                  {onboardingTestResult && (
                    <span className={`pill ${onboardingTestResult.routing_matched && onboardingTestResult.caller_number_preserved ? 'ok' : 'critical'}`}>
                      Test: {onboardingTestResult.routed_hospital_id} &bull; Caller ID {onboardingTestResult.preserved_caller_number} &bull; Failover {(onboardingTestResult.failover_staff_numbers || []).join(',')}
                    </span>
                  )}
                </div>
              </form>
            ) : (
              <div className="subcard">
                <h4 style={{ margin: '0 0 0.45rem' }}>Hospital Details &amp; Location</h4>
                <div style={{ fontSize: '0.82rem', display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(210px, 1fr))', gap: '0.45rem' }}>
                  <div><strong>Name:</strong> {hospitalInfo?.name}</div>
                  <div><strong>City:</strong> {hospitalInfo?.city || '—'}</div>
                  <div><strong>Address:</strong> {hospitalInfo?.address || 'Not set yet'}</div>
                  <div><strong>Coordinates:</strong> {hospitalInfo?.lat != null ? `${hospitalInfo.lat}, ${hospitalInfo.lon}` : 'Not pinned'}</div>
                  <div><strong>Public Helpline:</strong> {hospitalInfo?.public_helpline_number || '—'}</div>
                  <div><strong>Exotel ExoPhone:</strong> {hospitalInfo?.exotel_virtual_number || '—'}</div>
                </div>
              </div>
            )
          )}

          {hospTab === 'ambulances' && (
            <>
              {canModify && (
                <form className="subcard" onSubmit={handleAddHospitalAmbulance}>
                  <h4 style={{ margin: '0 0 0.45rem' }}>Register New Ambulance &amp; Driver on Map</h4>
                  <div className="inline-form-row" style={{ marginBottom: '0.45rem' }}>
                    <input
                      className="input"
                      value={newAmbId}
                      onChange={(e) => setNewAmbId(e.target.value)}
                      placeholder="Unit ID (e.g. AMB-CITY-06)"
                      required
                    />
                    <input
                      className="input"
                      value={newAmbName}
                      onChange={(e) => setNewAmbName(e.target.value)}
                      placeholder="Unit Name / Base Station"
                    />
                    <select className="select" value={newAmbType} onChange={(e) => setNewAmbType(e.target.value)}>
                      <option value="ALS">ALS (Advanced Life Support)</option>
                      <option value="BLS">BLS (Basic Life Support)</option>
                      <option value="Cardiac ALS">Cardiac ALS</option>
                      <option value="Neonatal">Neonatal ICU</option>
                      <option value="First Responder">First Responder Bike</option>
                    </select>
                    <input
                      className="input mono"
                      value={newAmbRegNumber}
                      onChange={(e) => setNewAmbRegNumber(e.target.value)}
                      placeholder="Reg. No (e.g. MH-12-AB-1080)"
                    />
                  </div>
                  <div className="inline-form-row">
                    <input
                      className="input"
                      value={newAmbDriverName}
                      onChange={(e) => setNewAmbDriverName(e.target.value)}
                      placeholder="Driver / Paramedic Name"
                    />
                    <input
                      className="input mono"
                      value={newAmbDriverPhone}
                      onChange={(e) => setNewAmbDriverPhone(e.target.value)}
                      placeholder="Driver Phone (+9198...)"
                    />
                    <input
                      className="input mono"
                      value={newAmbLat}
                      onChange={(e) => setNewAmbLat(e.target.value)}
                      placeholder="Lat"
                    />
                    <input
                      className="input mono"
                      value={newAmbLon}
                      onChange={(e) => setNewAmbLon(e.target.value)}
                      placeholder="Lon"
                    />
                    <button
                      type="button"
                      className="btn btn-ghost btn-xs"
                      onClick={() => {
                        setHospitalModalOpen(false)
                        setMapPickTarget('new_ambulance')
                        notify('Click on the Dispatch Map to set Ambulance Base GPS')
                      }}
                    >
                      <Crosshair size={13} /> Pin Base
                    </button>
                    <button type="submit" className="btn btn-ok btn-xs">
                      <Plus size={13} /> Register Ambulance
                    </button>
                  </div>
                </form>
              )}

              <div className="subcard">
                <h4 style={{ margin: '0 0 0.5rem' }}>
                  Registered Fleet, Live GPS Tracking &amp; Monitor-to-Driver Call ({ambulances.length})
                </h4>
                <div style={{ display: 'flex', flexDirection: 'column', gap: '0.45rem' }}>
                  {ambulances.map((a) => (
                    <div
                      key={a.id}
                      style={{
                        border: '1px solid rgba(51,65,85,0.65)',
                        borderRadius: '8px',
                        padding: '0.5rem 0.65rem',
                        background: 'rgba(15,23,42,0.45)',
                        fontSize: '0.78rem',
                      }}
                    >
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.45rem', flexWrap: 'wrap' }}>
                        <div>
                          <strong className="mono">{a.id}</strong> ({a.vehicle_type}) &bull; {a.unit_name}
                          {a.registration_number && <span className="pill" style={{ marginLeft: '0.35rem' }}>Reg: {a.registration_number}</span>}
                          <span className={`pill ${a.available ? 'ok' : 'medium'}`} style={{ marginLeft: '0.35rem' }}>
                            {a.available ? 'AVAILABLE' : `BUSY (${a.current_incident_id || 'Assigned'})`}
                          </span>
                        </div>
                        <div style={{ display: 'flex', gap: '0.3rem', flexWrap: 'wrap' }}>
                          {canModify && a.driver_phone && (
                            <button type="button" className="btn btn-primary btn-xs" onClick={() => handleCallAmbulanceDriver(a)}>
                              <PhoneCall size={12} /> Call Driver
                            </button>
                          )}
                          {canCrewAct && (
                            <button
                              type="button"
                              className="btn btn-ghost btn-xs"
                              onClick={() => {
                                setGpsEditAmbId(gpsEditAmbId === a.id ? '' : a.id)
                                setGpsEditLat(String(a.lat ?? ''))
                                setGpsEditLon(String(a.lon ?? ''))
                              }}
                            >
                              <MapPin size={12} /> {gpsEditAmbId === a.id ? 'Cancel GPS' : 'Update Live GPS'}
                            </button>
                          )}
                          {canCrewAct && (
                            <button
                              type="button"
                              className="btn btn-ghost btn-xs"
                              onClick={() => {
                                setHospitalModalOpen(false)
                                setMapPickTarget(`amb:${a.id}`)
                                notify(`Click anywhere on the Dispatch Map to move ${a.id}`)
                              }}
                            >
                              <Crosshair size={12} /> Move on Map
                            </button>
                          )}
                        </div>
                      </div>
                      <div className="muted" style={{ marginTop: '0.3rem', display: 'flex', flexWrap: 'wrap', gap: '0.6rem', fontSize: '0.74rem' }}>
                        <span>Driver: <strong>{a.driver_name || 'Unassigned'}</strong> ({a.driver_phone || 'No phone'})</span>
                        <span className="mono">Live GPS: {Number(a.lat).toFixed(4)}, {Number(a.lon).toFixed(4)}</span>
                        {a.tracking_token && (
                          <a
                            href={`/track-ambulance/${a.tracking_token}`}
                            target="_blank"
                            rel="noreferrer"
                            style={{ color: '#93c5fd' }}
                          >
                            Crew Live GPS Tracker Link
                          </a>
                        )}
                      </div>
                      {gpsEditAmbId === a.id && (
                        <div className="inline-form-row" style={{ marginTop: '0.45rem' }}>
                          <input
                            className="input mono"
                            value={gpsEditLat}
                            onChange={(e) => setGpsEditLat(e.target.value)}
                            placeholder="New Lat"
                          />
                          <input
                            className="input mono"
                            value={gpsEditLon}
                            onChange={(e) => setGpsEditLon(e.target.value)}
                            placeholder="New Lon"
                          />
                          <button
                            type="button"
                            className="btn btn-ok btn-xs"
                            onClick={() => handleUpdateAmbulanceGps(a.id, gpsEditLat, gpsEditLon)}
                          >
                            Save Live GPS
                          </button>
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              </div>
            </>
          )}

          {hospTab === 'employees' && (
            <>
              <form className="subcard" onSubmit={handleAddDirectoryEmployee}>
                <h4 style={{ margin: '0 0 0.45rem' }}>
                  Add Call-Forwarding Employee ({hospitalEmployees.length})
                </h4>
                <p className="muted" style={{ margin: '0 0 0.45rem', fontSize: '0.76rem' }}>
                  Active employees added here appear in the live Call Transfer dropdown so incoming calls can be forwarded immediately.
                </p>
                <div className="inline-form-row" style={{ marginBottom: '0.5rem' }}>
                  <input
                    className="input"
                    value={newEmpName}
                    onChange={(e) => setNewEmpName(e.target.value)}
                    placeholder="Employee Full Name (e.g. Dr. Priya Kulkarni)"
                    required
                  />
                  <input
                    className="input mono"
                    value={newEmpPhone}
                    onChange={(e) => setNewEmpPhone(e.target.value)}
                    placeholder="Phone (+9198...)"
                    required
                  />
                  <input
                    className="input"
                    value={newEmpRole}
                    onChange={(e) => setNewEmpRole(e.target.value)}
                    placeholder="Role (e.g. Duty Doctor)"
                  />
                  <input
                    className="input"
                    value={newEmpDept}
                    onChange={(e) => setNewEmpDept(e.target.value)}
                    placeholder="Department (Emergency)"
                  />
                  <button type="submit" className="btn btn-ok btn-xs" disabled={!canModify}>
                    <Plus size={13} /> Add Employee
                  </button>
                </div>
                {hospitalEmployees.length > 0 ? (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: '0.35rem' }}>
                    {hospitalEmployees.map((emp) => (
                      <div
                        key={emp.id}
                        style={{
                          display: 'flex',
                          justifyContent: 'space-between',
                          alignItems: 'center',
                          gap: '0.45rem',
                          fontSize: '0.78rem',
                          padding: '0.38rem 0.55rem',
                          borderRadius: '6px',
                          background: 'rgba(15,23,42,0.45)',
                          border: '1px solid rgba(51,65,85,0.6)',
                        }}
                      >
                        <div>
                          <strong>{emp.name}</strong> &bull; <span className="mono">{emp.phone_number}</span>{' '}
                          <span className="muted">({emp.role_title} / {emp.department})</span>{' '}
                          <span className={`pill ${emp.active ? 'ok' : 'medium'}`}>
                            {emp.active ? 'ACTIVE' : 'OFFLINE'}
                          </span>
                        </div>
                        {canModify && (
                          <div style={{ display: 'flex', gap: '0.3rem' }}>
                            <button
                              type="button"
                              className="btn btn-ghost btn-xs"
                              onClick={() => handleToggleDirectoryEmployee(emp)}
                            >
                              {emp.active ? 'Set Offline' : 'Set Active'}
                            </button>
                            <button
                              type="button"
                              className="btn btn-danger btn-xs"
                              onClick={() => handleDeleteDirectoryEmployee(emp.id)}
                            >
                              Remove
                            </button>
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                ) : (
                  <p className="muted" style={{ margin: 0, fontSize: '0.76rem' }}>
                    No directory employees saved yet for this hospital. Add one above to forward calls to them.
                  </p>
                )}
              </form>

              {canAdmin && (
                <form className="subcard" onSubmit={handleAddHospitalStaff}>
                  <h4 style={{ margin: '0 0 0.45rem' }}>Hospital Console Login Accounts ({hospitalStaff.length})</h4>
                  <div className="inline-form-row" style={{ marginBottom: '0.45rem' }}>
                    <input
                      className="input"
                      value={newStaffUser}
                      onChange={(e) => setNewStaffUser(e.target.value)}
                      placeholder="Username"
                      required
                    />
                    <input
                      className="input"
                      type="password"
                      value={newStaffPass}
                      onChange={(e) => setNewStaffPass(e.target.value)}
                      placeholder="Password"
                      required
                    />
                    <input
                      className="input"
                      value={newStaffName}
                      onChange={(e) => setNewStaffName(e.target.value)}
                      placeholder="Display Name"
                    />
                    <select className="select" value={newStaffRole} onChange={(e) => setNewStaffRole(e.target.value)}>
                      <option value="Admin">Admin</option>
                      <option value="Dispatcher">Dispatcher</option>
                      <option value="AmbulanceCrew">AmbulanceCrew</option>
                      <option value="ReadOnly">ReadOnly</option>
                    </select>
                    {newStaffRole === 'AmbulanceCrew' && (
                      <input
                        className="input"
                        value={newStaffAmbId}
                        onChange={(e) => setNewStaffAmbId(e.target.value)}
                        placeholder="Assigned Unit ID"
                      />
                    )}
                    <button type="submit" className="btn btn-primary btn-xs">
                      Add Login User
                    </button>
                  </div>
                  {hospitalStaff.length > 0 && (
                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.35rem' }}>
                      {hospitalStaff.map((s) => (
                        <span key={s.id} className="pill">
                          {s.username} ({s.role}{s.assigned_ambulance_id ? `:${s.assigned_ambulance_id}` : ''})
                        </span>
                      ))}
                    </div>
                  )}
                </form>
              )}
            </>
          )}

          {hospTab === 'database' && (
            <div className="subcard">
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '0.55rem', flexWrap: 'wrap', gap: '0.4rem' }}>
                <h4 style={{ margin: 0 }}>Live Hospital Database Explorer</h4>
                <div style={{ display: 'flex', gap: '0.35rem', flexWrap: 'wrap' }}>
                  <button type="button" className="btn btn-ghost btn-xs" onClick={() => handleDownloadIntegrationCsv('ambulances')}>
                    <Download size={12} /> Ambulances CSV
                  </button>
                  <button type="button" className="btn btn-ghost btn-xs" onClick={() => handleDownloadIntegrationCsv('patients')}>
                    <Download size={12} /> Patients CSV
                  </button>
                  <button type="button" className="btn btn-ghost btn-xs" onClick={() => handleDownloadIntegrationCsv('incidents')}>
                    <Download size={12} /> Incidents CSV
                  </button>
                </div>
              </div>

              <div style={{ display: 'flex', gap: '0.35rem', flexWrap: 'wrap', marginBottom: '0.65rem' }}>
                <span className="pill ok">Ambulances: {dbOverview?.counts?.ambulances ?? ambulances.length}</span>
                <span className="pill ok">Employees: {dbOverview?.counts?.employees ?? hospitalEmployees.length}</span>
                <span className="pill">Staff Logins: {dbOverview?.counts?.staff_users ?? hospitalStaff.length}</span>
                <span className="pill">Patients: {dbOverview?.counts?.patients ?? patients.length}</span>
                <span className="pill">Incidents: {dbOverview?.counts?.incidents ?? queue.length}</span>
                <span className="pill">Audit Logs: {dbOverview?.counts?.audit_logs ?? auditLogs.length}</span>
              </div>

              <div style={{ display: 'flex', flexDirection: 'column', gap: '0.65rem', fontSize: '0.76rem' }}>
                <div>
                  <strong>1. Table: ambulances</strong>
                  <div style={{ overflowX: 'auto', marginTop: '0.25rem' }}>
                    <table style={{ width: '100%', borderCollapse: 'collapse' }}>
                      <thead>
                        <tr style={{ textAlign: 'left', borderBottom: '1px solid rgba(148,163,184,0.3)' }}>
                          <th style={{ padding: '4px' }}>ID</th>
                          <th style={{ padding: '4px' }}>Unit / Type</th>
                          <th style={{ padding: '4px' }}>Reg. No.</th>
                          <th style={{ padding: '4px' }}>Driver &amp; Phone</th>
                          <th style={{ padding: '4px' }}>Live GPS</th>
                          <th style={{ padding: '4px' }}>Status</th>
                        </tr>
                      </thead>
                      <tbody>
                        {(dbOverview?.tables?.ambulances || ambulances).map((a) => (
                          <tr key={a.id} style={{ borderBottom: '1px solid rgba(51,65,85,0.4)' }}>
                            <td style={{ padding: '4px' }} className="mono">{a.id}</td>
                            <td style={{ padding: '4px' }}>{a.unit_name} ({a.vehicle_type})</td>
                            <td style={{ padding: '4px' }} className="mono">{a.registration_number || '—'}</td>
                            <td style={{ padding: '4px' }}>{a.driver_name || '—'} ({a.driver_phone || '—'})</td>
                            <td style={{ padding: '4px' }} className="mono">{Number(a.lat).toFixed(4)}, {Number(a.lon).toFixed(4)}</td>
                            <td style={{ padding: '4px' }}>{a.available ? 'Available' : `Busy (${a.current_incident_id || ''})`}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>

                <div>
                  <strong>2. Table: hospital_employees (Call Forwarding Directory)</strong>
                  <div style={{ overflowX: 'auto', marginTop: '0.25rem' }}>
                    <table style={{ width: '100%', borderCollapse: 'collapse' }}>
                      <thead>
                        <tr style={{ textAlign: 'left', borderBottom: '1px solid rgba(148,163,184,0.3)' }}>
                          <th style={{ padding: '4px' }}>ID</th>
                          <th style={{ padding: '4px' }}>Name</th>
                          <th style={{ padding: '4px' }}>Phone</th>
                          <th style={{ padding: '4px' }}>Role</th>
                          <th style={{ padding: '4px' }}>Department</th>
                          <th style={{ padding: '4px' }}>Active</th>
                        </tr>
                      </thead>
                      <tbody>
                        {(dbOverview?.tables?.employees || hospitalEmployees).map((e) => (
                          <tr key={e.id} style={{ borderBottom: '1px solid rgba(51,65,85,0.4)' }}>
                            <td style={{ padding: '4px' }} className="mono">{e.id}</td>
                            <td style={{ padding: '4px' }}>{e.name}</td>
                            <td style={{ padding: '4px' }} className="mono">{e.phone_number}</td>
                            <td style={{ padding: '4px' }}>{e.role_title}</td>
                            <td style={{ padding: '4px' }}>{e.department}</td>
                            <td style={{ padding: '4px' }}>{e.active ? 'YES' : 'NO'}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>

                <div>
                  <strong>3. Table: emergency_incidents (Latest 10)</strong>
                  <div style={{ overflowX: 'auto', marginTop: '0.25rem' }}>
                    <table style={{ width: '100%', borderCollapse: 'collapse' }}>
                      <thead>
                        <tr style={{ textAlign: 'left', borderBottom: '1px solid rgba(148,163,184,0.3)' }}>
                          <th style={{ padding: '4px' }}>Incident ID</th>
                          <th style={{ padding: '4px' }}>Caller</th>
                          <th style={{ padding: '4px' }}>Score / Level</th>
                          <th style={{ padding: '4px' }}>Status</th>
                          <th style={{ padding: '4px' }}>Ambulance</th>
                        </tr>
                      </thead>
                      <tbody>
                        {(dbOverview?.tables?.incidents || queue).slice(0, 10).map((inc) => (
                          <tr key={inc.id} style={{ borderBottom: '1px solid rgba(51,65,85,0.4)' }}>
                            <td style={{ padding: '4px' }} className="mono">{inc.id}</td>
                            <td style={{ padding: '4px' }} className="mono">{inc.phone_number}</td>
                            <td style={{ padding: '4px' }}>{inc.urgency_score} ({inc.urgency_level})</td>
                            <td style={{ padding: '4px' }}>{inc.status}</td>
                            <td style={{ padding: '4px' }} className="mono">{inc.assigned_ambulance_id || '—'}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>

                <div>
                  <strong>4. Table: vip_patients &amp; Staff Users</strong>
                  <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.35rem', marginTop: '0.25rem' }}>
                    {(dbOverview?.tables?.patients || patients).map((p) => (
                      <span key={p.phone_number} className="pill">
                        {p.name || p.phone_number} ({p.phone_number}){p.priority_flag ? ' [VIP]' : ''}
                      </span>
                    ))}
                    {(dbOverview?.tables?.staff_users || hospitalStaff).map((s) => (
                      <span key={s.id} className="pill ok">
                        Login: {s.username} ({s.role})
                      </span>
                    ))}
                  </div>
                </div>
              </div>
            </div>
          )}

          {hospTab === 'ops' && (
            canAdmin ? (
              <>
                <form className="subcard" onSubmit={handleImportPatientsCsv}>
                  <h4 style={{ margin: '0 0 0.45rem' }}>CSV Import — Registered Patients ({patients.length})</h4>
                  <textarea
                    className="textarea mono"
                    rows={2}
                    value={csvPatientsText}
                    onChange={(e) => setCsvPatientsText(e.target.value)}
                  />
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginTop: '0.4rem', gap: '0.5rem' }}>
                    <input
                      type="file"
                      accept=".csv,text/csv"
                      onChange={(e) => {
                        const file = e.target.files?.[0]
                        if (!file) return
                        const reader = new FileReader()
                        reader.onload = () => setCsvPatientsText(String(reader.result || ''))
                        reader.readAsText(file)
                      }}
                    />
                    <button type="submit" className="btn btn-primary btn-xs">
                      Import Patients CSV
                    </button>
                  </div>
                </form>

                <div className="subcard">
                  <h4 style={{ margin: '0 0 0.45rem' }}>
                    Hospital Software Integration (REST API, Signed Webhooks &amp; CSV Sync)
                  </h4>
                  <div style={{ display: 'flex', gap: '0.4rem', flexWrap: 'wrap', marginBottom: '0.55rem' }}>
                    <a href="/docs" target="_blank" rel="noreferrer" className="btn btn-ghost btn-xs">
                      Open REST API Docs (/docs)
                    </a>
                    <button type="button" className="btn btn-ghost btn-xs" onClick={() => handleDownloadIntegrationCsv('patients')}>
                      <Download size={12} /> Export Patients CSV
                    </button>
                    <button type="button" className="btn btn-ghost btn-xs" onClick={() => handleDownloadIntegrationCsv('ambulances')}>
                      <Download size={12} /> Export Ambulances CSV
                    </button>
                    <button type="button" className="btn btn-ghost btn-xs" onClick={() => handleDownloadIntegrationCsv('incidents')}>
                      <Download size={12} /> Export Incidents CSV
                    </button>
                  </div>
                  <form onSubmit={handleAddWebhook} className="inline-form-row" style={{ marginBottom: '0.45rem' }}>
                    <input
                      className="input"
                      value={whName}
                      onChange={(e) => setWhName(e.target.value)}
                      placeholder="HMS Name"
                    />
                    <input
                      className="input"
                      value={whUrl}
                      onChange={(e) => setWhUrl(e.target.value)}
                      placeholder="https://hms.hospital.org/webhooks/triage"
                      required
                    />
                    <input
                      className="input"
                      type="password"
                      value={whSecret}
                      onChange={(e) => setWhSecret(e.target.value)}
                      placeholder="HMAC signing secret (optional)"
                    />
                    <button type="submit" className="btn btn-primary btn-xs">
                      Add Webhook
                    </button>
                    <button type="button" className="btn btn-ok btn-xs" onClick={handleTestWebhook}>
                      Send Signed Test
                    </button>
                  </form>
                  {webhooks.length > 0 && (
                    <div style={{ display: 'flex', flexDirection: 'column', gap: '0.3rem', marginBottom: '0.4rem', fontSize: '0.76rem' }}>
                      {webhooks.map((w) => (
                        <div key={w.id} style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.4rem' }}>
                          <span>
                            <strong>{w.name}</strong> &bull; <span className="mono">{w.target_url}</span>
                          </span>
                          <button type="button" className="btn btn-danger btn-xs" onClick={() => handleDeleteWebhook(w.id)}>
                            Remove
                          </button>
                        </div>
                      ))}
                    </div>
                  )}
                  {webhookDeliveries.length > 0 && (
                    <div className="muted" style={{ fontSize: '0.73rem' }}>
                      Recent Webhook Deliveries:{' '}
                      {webhookDeliveries.slice(0, 4).map((d) => (
                        <span key={d.id} className={`pill ${d.status === 'delivered' ? 'ok' : d.status === 'failed' ? 'critical' : 'medium'}`} style={{ marginRight: '0.3rem' }}>
                          {d.event_type}: {d.status}
                        </span>
                      ))}
                    </div>
                  )}
                </div>

                <div className="subcard">
                  <h4 style={{ margin: '0 0 0.45rem' }}>
                    Plans, Per-Hospital Usage, Backups &amp; Operations
                  </h4>
                  <div style={{ display: 'flex', gap: '0.4rem', flexWrap: 'wrap', marginBottom: '0.55rem' }}>
                    <a href="/product" target="_blank" rel="noreferrer" className="btn btn-ghost btn-xs">
                      Open Product Website &amp; Demo Form (/product)
                    </a>
                    <a href="/status" target="_blank" rel="noreferrer" className="btn btn-ghost btn-xs">
                      Open Public Status Page (/status)
                    </a>
                    <span className="pill ok">Emergency Calls Protected: {opsUsage?.emergency_calls_allowed !== false ? 'YES' : 'HANDOVER'}</span>
                  </div>
                  {opsUsage?.usage && (
                    <div style={{ display: 'flex', gap: '0.4rem', flexWrap: 'wrap', marginBottom: '0.55rem', fontSize: '0.78rem' }}>
                      <span className="pill">Calls: {opsUsage.usage.calls_handled}</span>
                      <span className="pill">Dispatched: {opsUsage.usage.dispatched_count}</span>
                      <span className="pill">SMS: {opsUsage.usage.sms_messages_sent}</span>
                      <span className="pill">AI Callbacks: {opsUsage.usage.ai_voice_callbacks}</span>
                      <span className="pill">Webhooks: {opsUsage.usage.webhook_deliveries}</span>
                      <span className="pill">Quota: {opsUsage.usage.quota_utilization_pct}%</span>
                    </div>
                  )}
                  <form onSubmit={handleUpdateSubscription} className="inline-form-row" style={{ marginBottom: '0.5rem' }}>
                    <select className="select" value={planTier} onChange={(e) => setPlanTier(e.target.value)}>
                      <option value="starter">Starter Plan</option>
                      <option value="growth">Growth Plan</option>
                      <option value="enterprise">Enterprise Plan</option>
                    </select>
                    <select className="select" value={billingStatus} onChange={(e) => setBillingStatus(e.target.value)}>
                      <option value="trial">Trial</option>
                      <option value="active">Active</option>
                      <option value="past_due">Past Due (Calls Still Protected)</option>
                      <option value="grace_period">Grace Period</option>
                    </select>
                    <input
                      className="input mono"
                      type="number"
                      value={monthlyQuota}
                      onChange={(e) => setMonthlyQuota(e.target.value)}
                      placeholder="Monthly Quota"
                    />
                    <button type="submit" className="btn btn-primary btn-xs">
                      Update Plan
                    </button>
                  </form>
                  <div style={{ display: 'flex', gap: '0.5rem', alignItems: 'center', flexWrap: 'wrap', marginBottom: '0.45rem' }}>
                    <button type="button" className="btn btn-ok btn-xs" onClick={handleCreateBackup}>
                      Create Verified Backup
                    </button>
                    <span className="muted" style={{ fontSize: '0.75rem' }}>
                      Demo Leads: {demoRequestsList.length} &bull; Backups: {backupsList.length}
                    </span>
                  </div>
                  {backupsList.length > 0 && (
                    <div style={{ display: 'flex', flexDirection: 'column', gap: '0.3rem', fontSize: '0.75rem' }}>
                      {backupsList.slice(0, 3).map((b) => (
                        <div key={b.id} style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.4rem' }}>
                          <span>
                            <strong>{b.id}</strong> ({b.status}) &bull; {b.size_bytes} B
                          </span>
                          <button type="button" className="btn btn-warn btn-xs" onClick={() => handleRestoreBackup(b.id)}>
                            Restore Snapshot
                          </button>
                        </div>
                      ))}
                    </div>
                  )}
                </div>

                <form className="subcard" onSubmit={handleRecordRulesApproval}>
                  <h4 style={{ margin: '0 0 0.45rem' }}>Hospital Rules Approval</h4>
                  <div className="inline-form-row">
                    <input
                      className="input"
                      value={ruleApproverName}
                      onChange={(e) => setRuleApproverName(e.target.value)}
                      placeholder="Clinician Name (e.g. Dr. Mehta)"
                      required
                    />
                    <input
                      className="input mono"
                      type="number"
                      value={ruleFollowupSec}
                      onChange={(e) => setRuleFollowupSec(e.target.value)}
                      placeholder="Follow-up (s)"
                    />
                    <button type="submit" className="btn btn-ok btn-xs">
                      Approve Hospital Rules
                    </button>
                  </div>
                </form>

                <form className="subcard" onSubmit={handleOnboardNewHospital}>
                  <h4 style={{ margin: '0 0 0.45rem' }}>Onboard Another Isolated Hospital</h4>
                  <div className="inline-form-row">
                    <input
                      className="input"
                      value={newHospName}
                      onChange={(e) => setNewHospName(e.target.value)}
                      placeholder="Hospital Name"
                      required
                    />
                    <input
                      className="input"
                      value={newHospCity}
                      onChange={(e) => setNewHospCity(e.target.value)}
                      placeholder="City"
                    />
                    <input
                      className="input"
                      value={newHospPhone}
                      onChange={(e) => setNewHospPhone(e.target.value)}
                      placeholder="Inbound Number"
                    />
                    <input
                      className="input"
                      value={newHospAdminUser}
                      onChange={(e) => setNewHospAdminUser(e.target.value)}
                      placeholder="Admin Username"
                      required
                    />
                    <input
                      className="input"
                      type="password"
                      value={newHospAdminPass}
                      onChange={(e) => setNewHospAdminPass(e.target.value)}
                      placeholder="Admin Password"
                      required
                    />
                    <button type="submit" className="btn btn-warn btn-xs">
                      Create Hospital
                    </button>
                  </div>
                </form>
              </>
            ) : (
              <p className="muted" style={{ margin: 0, fontSize: '0.84rem' }}>
                Hospital webhooks, CSV import, plans, backups, and rules approval require an <strong>Admin</strong> role.
              </p>
            )
          )}
        </div>
      </DialogModal>

      {toast && (
        <div className="toast" role="status">
          {toast}
        </div>
      )}
    </div>
  )
}
