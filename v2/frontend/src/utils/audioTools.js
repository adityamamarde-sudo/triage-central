/**
 * Web Audio utilities for:
 * 1) Real-time caller PCM audio monitoring over WebSocket (/ws/calls/{id}/audio)
 * 2) Browser microphone recording -> 16-bit Mono WAV encoding (/calls/simulate-audio)
 */

function downsampleFloat32(buffer, inRate, outRate) {
  if (inRate === outRate || outRate <= 0) {
    return buffer
  }
  const ratio = inRate / outRate
  const newLength = Math.max(1, Math.round(buffer.length / ratio))
  const result = new Float32Array(newLength)
  let offsetResult = 0
  let offsetBuffer = 0
  while (offsetResult < result.length) {
    const nextOffsetBuffer = Math.round((offsetResult + 1) * ratio)
    let accum = 0
    let count = 0
    for (let i = offsetBuffer; i < nextOffsetBuffer && i < buffer.length; i += 1) {
      accum += buffer[i]
      count += 1
    }
    result[offsetResult] = count > 0 ? accum / count : 0
    offsetResult += 1
    offsetBuffer = nextOffsetBuffer
  }
  return result
}

export function encodeMonoWav16Bit(floatSamples, inputSampleRate, targetSampleRate = 16000) {
  const resampled = downsampleFloat32(floatSamples, inputSampleRate, targetSampleRate)
  const dataLength = resampled.length * 2
  const buffer = new ArrayBuffer(44 + dataLength)
  const view = new DataView(buffer)

  const writeStr = (offset, str) => {
    for (let i = 0; i < str.length; i += 1) {
      view.setUint8(offset + i, str.charCodeAt(i))
    }
  }

  writeStr(0, 'RIFF')
  view.setUint32(4, 36 + dataLength, true)
  writeStr(8, 'WAVE')
  writeStr(12, 'fmt ')
  view.setUint32(16, 16, true) // PCM chunk size
  view.setUint16(20, 1, true) // PCM format
  view.setUint16(22, 1, true) // Mono
  view.setUint32(24, targetSampleRate, true)
  view.setUint32(28, targetSampleRate * 2, true)
  view.setUint16(32, 2, true)
  view.setUint16(34, 16, true)
  writeStr(36, 'data')
  view.setUint32(40, dataLength, true)

  let offset = 44
  for (let i = 0; i < resampled.length; i += 1) {
    const clamped = Math.max(-1, Math.min(1, resampled[i]))
    view.setInt16(offset, clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff, true)
    offset += 2
  }

  const bytes = new Uint8Array(buffer)
  let binary = ''
  const chunk = 0x8000
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk))
  }
  return {
    wavBase64: btoa(binary),
    wavBytes: bytes.length,
    sampleRate: targetSampleRate,
    durationSeconds: Number((resampled.length / targetSampleRate).toFixed(2)),
  }
}

function schedulePcmBase64(audioCtx, pcmB64, sampleRate, nextTimeRef) {
  if (!audioCtx) return
  const binary = atob(pcmB64)
  const sampleCount = Math.floor(binary.length / 2)
  if (sampleCount <= 0) return

  const floatData = new Float32Array(sampleCount)
  for (let i = 0; i < sampleCount; i += 1) {
    const lo = binary.charCodeAt(i * 2)
    const hi = binary.charCodeAt(i * 2 + 1)
    let val = (hi << 8) | lo
    if (val >= 0x8000) val -= 0x10000
    floatData[i] = val / 32768.0
  }

  const audioBuffer = audioCtx.createBuffer(1, sampleCount, sampleRate)
  audioBuffer.copyToChannel(floatData, 0)
  const src = audioCtx.createBufferSource()
  src.buffer = audioBuffer
  src.connect(audioCtx.destination)

  const now = audioCtx.currentTime
  if (nextTimeRef.value < now) {
    nextTimeRef.value = now + 0.015
  } else if (nextTimeRef.value > now + 0.16) {
    // Cap jitter buffer drift so laptop playback stays real-time (<160ms)
    nextTimeRef.value = now + 0.03
  }
  src.start(nextTimeRef.value)
  nextTimeRef.value += audioBuffer.duration
}

function uint8ToBase64(bytes) {
  let binary = ''
  const chunk = 0x8000
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk))
  }
  return btoa(binary)
}

export class LiveAudioMonitor {
  constructor({ callId, token, onStateChange, onError }) {
    this.callId = callId
    this.token = token
    this.onStateChange = onStateChange
    this.onError = onError
    this.ws = null
    this.audioCtx = null
    this.nextTimeRef = { value: 0 }
  }

  start() {
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    const url = `${proto}//${window.location.host}/ws/calls/${encodeURIComponent(this.callId)}/audio?token=${encodeURIComponent(this.token || '')}`
    this.audioCtx = new (window.AudioContext || window.webkitAudioContext)()
    if (this.audioCtx.state === 'suspended') {
      this.audioCtx.resume().catch(() => {})
    }
    this.nextTimeRef.value = this.audioCtx.currentTime + 0.05

    this.ws = new WebSocket(url)
    this.ws.onopen = () => this.onStateChange?.('connected')
    this.ws.onclose = () => this.stop()
    this.ws.onerror = () => this.onError?.('Live audio socket error')
    this.ws.onmessage = (evt) => {
      try {
        const msg = JSON.parse(evt.data)
        if (msg.event_type === 'audio.chunk' && msg.pcm_b64) {
          schedulePcmBase64(this.audioCtx, msg.pcm_b64, msg.sample_rate || 8000, this.nextTimeRef)
        } else if (msg.event_type === 'audio.ended') {
          this.stop()
        }
      } catch {
        // Ignore malformed packets
      }
    }
  }

  stop() {
    if (this.ws) {
      const ws = this.ws
      this.ws = null
      ws.onclose = null
      try {
        ws.close()
      } catch {
        // Ignore close error
      }
    }
    if (this.audioCtx) {
      const ctx = this.audioCtx
      this.audioCtx = null
      ctx.close().catch(() => {})
    }
    this.onStateChange?.('stopped')
  }
}

export class DispatcherVoiceBridge {
  constructor({ callId, token, targetSampleRate = 8000, onStateChange, onError }) {
    this.callId = callId
    this.token = token
    this.targetSampleRate = targetSampleRate
    this.onStateChange = onStateChange
    this.onError = onError
    this.ws = null
    this.audioCtx = null
    this.stream = null
    this.source = null
    this.processor = null
    this.nextTimeRef = { value: 0 }
    this.muted = false
    this._pendingBytes = new Uint8Array(0)
  }

  setMuted(muted) {
    this.muted = Boolean(muted)
  }

  async start() {
    if (!navigator.mediaDevices?.getUserMedia) {
      throw new Error('Microphone access unavailable in this browser.')
    }
    this.stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    })
    this.audioCtx = new (window.AudioContext || window.webkitAudioContext)()
    if (this.audioCtx.state === 'suspended') {
      await this.audioCtx.resume()
    }
    this.nextTimeRef.value = this.audioCtx.currentTime + 0.04

    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    const url = `${proto}//${window.location.host}/ws/dispatcher-bridge/${encodeURIComponent(this.callId)}?token=${encodeURIComponent(this.token || '')}`
    this.ws = new WebSocket(url)

    this.ws.onopen = () => {
      this.onStateChange?.('connected')
      this._startMicPump()
    }
    this.ws.onclose = () => {
      this.stop({ sendHangup: false })
    }
    this.ws.onerror = () => this.onError?.('2-way call bridge socket error')
    this.ws.onmessage = (evt) => {
      try {
        const msg = JSON.parse(evt.data)
        if (msg.event_type === 'audio.chunk' && msg.pcm_b64) {
          schedulePcmBase64(this.audioCtx, msg.pcm_b64, msg.sample_rate || 8000, this.nextTimeRef)
        }
      } catch {
        // Ignore malformed packets
      }
    }
  }

  _startMicPump() {
    if (!this.audioCtx || !this.stream) return
    this.source = this.audioCtx.createMediaStreamSource(this.stream)
    this.processor = this.audioCtx.createScriptProcessor(1024, 1, 1)
    const silentGain = this.audioCtx.createGain()
    silentGain.gain.value = 0

    this.processor.onaudioprocess = (event) => {
      if (this.muted || !this.ws || this.ws.readyState !== WebSocket.OPEN) return
      const input = event.inputBuffer.getChannelData(0)
      const resampled = downsampleFloat32(input, this.audioCtx.sampleRate, this.targetSampleRate)
      const pcm = new Uint8Array(resampled.length * 2)
      const view = new DataView(pcm.buffer)
      for (let i = 0; i < resampled.length; i += 1) {
        const clamped = Math.max(-1, Math.min(1, resampled[i]))
        view.setInt16(i * 2, clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff, true)
      }

      const merged = new Uint8Array(this._pendingBytes.length + pcm.length)
      merged.set(this._pendingBytes, 0)
      merged.set(pcm, this._pendingBytes.length)

      // Send Exotel 320-byte-aligned 100ms chunks (1600 bytes) for low-latency live speech
      let offset = 0
      while (offset + 1600 <= merged.length) {
        const chunk = merged.subarray(offset, offset + 1600)
        this.ws.send(JSON.stringify({ event_type: 'dispatcher.audio', pcm_b64: uint8ToBase64(chunk) }))
        offset += 1600
      }
      this._pendingBytes = merged.slice(offset)
    }

    this.source.connect(this.processor)
    this.processor.connect(silentGain)
    silentGain.connect(this.audioCtx.destination)
  }

  stop({ sendHangup = false } = {}) {
    if (this.processor) {
      try {
        this.processor.disconnect()
      } catch {
        // Ignore cleanup errors
      }
      this.processor = null
    }
    if (this.source) {
      try {
        this.source.disconnect()
      } catch {
        // Ignore cleanup errors
      }
      this.source = null
    }
    if (this.stream) {
      this.stream.getTracks().forEach((t) => t.stop())
      this.stream = null
    }
    if (this.ws) {
      try {
        if (sendHangup && this.ws.readyState === WebSocket.OPEN) {
          this.ws.send(JSON.stringify({ event_type: 'hangup' }))
        }
        this.ws.close()
      } catch {
        // Ignore close error
      }
      this.ws = null
    }
    if (this.audioCtx) {
      this.audioCtx.close().catch(() => {})
      this.audioCtx = null
    }
    this._pendingBytes = new Uint8Array(0)
    this.onStateChange?.('stopped')
  }
}

export function arrayBufferToBase64(buffer) {
  const bytes = new Uint8Array(buffer)
  let binary = ''
  const chunk = 0x8000
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk))
  }
  return btoa(binary)
}

export async function decodeAudioFileToMonoWav(file, targetSampleRate = 8000) {
  const arrayBuffer = await file.arrayBuffer()
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext
    if (AudioCtx) {
      const ctx = new AudioCtx()
      try {
        const audioBuffer = await ctx.decodeAudioData(arrayBuffer.slice(0))
        const chCount = audioBuffer.numberOfChannels || 1
        const length = audioBuffer.length
        const mono = new Float32Array(length)
        for (let ch = 0; ch < chCount; ch += 1) {
          const data = audioBuffer.getChannelData(ch)
          for (let i = 0; i < length; i += 1) {
            mono[i] += data[i] / chCount
          }
        }
        const wav = encodeMonoWav16Bit(mono, audioBuffer.sampleRate, targetSampleRate)
        return {
          ...wav,
          rawBase64: '',
          filename: file.name || 'recorded_call.wav',
          mimeType: 'audio/wav',
        }
      } finally {
        ctx.close().catch(() => {})
      }
    }
  } catch {
    // Fallback to raw base64 upload if browser decoder cannot decode this container
  }
  return {
    wavBase64: '',
    rawBase64: arrayBufferToBase64(arrayBuffer),
    filename: file.name || 'recorded_call.bin',
    mimeType: file.type || 'application/octet-stream',
    durationSeconds: 0,
  }
}
