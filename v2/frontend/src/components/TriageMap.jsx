import { useEffect, useRef, useState } from 'react'
import L from 'leaflet'
import 'leaflet/dist/leaflet.css'
import { Crosshair, LocateFixed, Maximize2, Minimize2 } from 'lucide-react'

const DEFAULT_CENTER = [18.5204, 73.8567]

function urgencyColor(score, status) {
  if (status === 'DISPATCHED') return '#22c55e'
  if (score >= 85) return '#ef4444'
  if (score >= 65) return '#f97316'
  if (score >= 40) return '#eab308'
  return '#38bdf8'
}

export default function TriageMap({
  hospital,
  incidents,
  ambulances,
  selectedIncident,
  onSelectIncident,
  pickMode,
  onPickCoordinate,
}) {
  const containerRef = useRef(null)
  const mapRef = useRef(null)
  const layersRef = useRef(null)
  const pickModeRef = useRef(pickMode)
  const onPickRef = useRef(onPickCoordinate)
  const lastCenteredRef = useRef({ id: null, hadCoords: false })

  const [isFullscreen, setIsFullscreen] = useState(false)
  const [myLocation, setMyLocation] = useState(null)
  const [locating, setLocating] = useState(false)
  const [locError, setLocError] = useState('')

  pickModeRef.current = pickMode
  onPickRef.current = onPickCoordinate

  useEffect(() => {
    if (!containerRef.current || mapRef.current) return

    const map = L.map(containerRef.current, {
      center: DEFAULT_CENTER,
      zoom: 12,
      zoomControl: true,
    })

    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
      attribution: '&copy; OpenStreetMap contributors',
      maxZoom: 19,
    }).addTo(map)

    const layerGroup = L.layerGroup().addTo(map)
    mapRef.current = map
    layersRef.current = layerGroup

    map.on('click', (event) => {
      if (pickModeRef.current && onPickRef.current) {
        onPickRef.current({
          lat: Number(event.latlng.lat.toFixed(6)),
          lon: Number(event.latlng.lng.toFixed(6)),
        })
      }
    })

    const observer = new ResizeObserver(() => {
      map.invalidateSize()
    })
    observer.observe(containerRef.current)

    return () => {
      observer.disconnect()
      map.remove()
      mapRef.current = null
      layersRef.current = null
    }
  }, [])

  useEffect(() => {
    const map = mapRef.current
    const layerGroup = layersRef.current
    if (!map || !layerGroup) return

    layerGroup.clearLayers()

    // Draw hospital base location marker
    if (hospital && hospital.lat != null && hospital.lon != null) {
      const hospIcon = L.divIcon({
        className: 'tc-map-pin-wrapper',
        html: `<div class="tc-hosp-pin" title="${hospital.name || 'Hospital Base'}"><span>H+</span></div>`,
        iconSize: [32, 32],
        iconAnchor: [16, 16],
      })
      const hMarker = L.marker([Number(hospital.lat), Number(hospital.lon)], { icon: hospIcon })
      hMarker.bindPopup(
        `<div class="tc-popup">
          <strong>${hospital.name || 'Hospital'}</strong><br/>
          ${hospital.address ? `${hospital.address}<br/>` : ''}${hospital.city || ''}<br/>
          GPS: ${Number(hospital.lat).toFixed(5)}, ${Number(hospital.lon).toFixed(5)}
        </div>`
      )
      hMarker.addTo(layerGroup)
    }

    // Draw ambulance markers
    for (const amb of ambulances || []) {
      if (amb.lat == null || amb.lon == null) continue
      const isAvailable = Boolean(amb.availability)
      const icon = L.divIcon({
        className: 'tc-map-pin-wrapper',
        html: `<div class="tc-amb-pin ${isAvailable ? 'available' : 'busy'}" title="${amb.id} (${amb.registration_number || amb.unit_name})">
          <span>${isAvailable ? 'A' : 'D'}</span>
        </div>`,
        iconSize: [28, 28],
        iconAnchor: [14, 14],
      })

      const marker = L.marker([amb.lat, amb.lon], { icon })
      marker.bindPopup(
        `<div class="tc-popup">
          <strong>${amb.id} (${amb.vehicle_type || 'BLS'})</strong><br/>
          ${amb.registration_number ? `Reg: <b>${amb.registration_number}</b><br/>` : ''}
          Unit: ${amb.unit_name || 'Sector'}<br/>
          ${amb.driver_name || amb.driver_phone ? `Driver: ${amb.driver_name || 'Crew'} ${amb.driver_phone ? `(${amb.driver_phone})` : ''}<br/>` : ''}
          Status: <b>${isAvailable ? 'available' : 'dispatched'}</b><br/>
          Live GPS: ${Number(amb.lat).toFixed(5)}, ${Number(amb.lon).toFixed(5)}
        </div>`
      )
      marker.addTo(layerGroup)
    }

    // Draw geo-located incident markers
    for (const inc of incidents || []) {
      if (inc.lat == null || inc.lon == null) continue
      const isSelected = selectedIncident && selectedIncident.incident_id === inc.incident_id
      const score = inc.medical_score ?? 0
      const color = urgencyColor(score, inc.status)
      const isCritical = score >= 85 && inc.status !== 'DISPATCHED'

      const icon = L.divIcon({
        className: 'tc-map-pin-wrapper',
        html: `<div class="tc-inc-pin ${isSelected ? 'selected' : ''} ${isCritical ? 'pulse' : ''}" style="--pin-color:${color}">
          <span>${score}</span>
        </div>`,
        iconSize: [34, 34],
        iconAnchor: [17, 17],
      })

      const marker = L.marker([inc.lat, inc.lon], { icon })
      marker.on('click', () => {
        if (!pickModeRef.current && onSelectIncident) {
          onSelectIncident(inc.incident_id)
        }
      })
      marker.bindPopup(
        `<div class="tc-popup">
          <strong>${inc.incident_id}</strong> &bull; Score ${score}<br/>
          Caller: ${inc.phone_number}<br/>
          Landmark: ${inc.landmark || inc.location_text || 'Shared GPS'}<br/>
          Status: <b>${inc.status}</b>
        </div>`
      )
      marker.addTo(layerGroup)
    }

    // Draw my original / current browser location (Google Maps blue dot + accuracy ring)
    if (myLocation && myLocation.lat != null && myLocation.lon != null) {
      if (myLocation.accuracy && myLocation.accuracy < 5000) {
        L.circle([myLocation.lat, myLocation.lon], {
          radius: Math.max(myLocation.accuracy, 20),
          color: '#3b82f6',
          fillColor: '#3b82f6',
          fillOpacity: 0.14,
          weight: 1,
        }).addTo(layerGroup)
      }
      const myLocIcon = L.divIcon({
        className: 'tc-map-pin-wrapper',
        html: '<div class="tc-my-loc-dot" title="My Location"></div>',
        iconSize: [22, 22],
        iconAnchor: [11, 11],
      })
      const myMarker = L.marker([myLocation.lat, myLocation.lon], { icon: myLocIcon })
      myMarker.bindPopup(
        `<div class="tc-popup"><strong>My Location</strong><br/>${myLocation.lat.toFixed(5)}, ${myLocation.lon.toFixed(5)}${myLocation.accuracy ? `<br/>Accuracy: ~${Math.round(myLocation.accuracy)} m` : ''}</div>`
      )
      myMarker.addTo(layerGroup)
    }

    // Draw line between selected incident and assigned or nearest suggested ambulance
    if (selectedIncident && selectedIncident.lat != null && selectedIncident.lon != null) {
      let targetAmb = null
      if (selectedIncident.assigned_ambulance_id) {
        targetAmb = (ambulances || []).find(
          (a) => a.id === selectedIncident.assigned_ambulance_id
        )
      } else if (selectedIncident.nearest_ambulance) {
        targetAmb = selectedIncident.nearest_ambulance
      }

      if (targetAmb && targetAmb.lat != null && targetAmb.lon != null) {
        L.polyline(
          [
            [targetAmb.lat, targetAmb.lon],
            [selectedIncident.lat, selectedIncident.lon],
          ],
          {
            color: selectedIncident.assigned_ambulance_id ? '#22c55e' : '#38bdf8',
            weight: 3,
            dashArray: selectedIncident.assigned_ambulance_id ? undefined : '6 6',
            opacity: 0.9,
          }
        ).addTo(layerGroup)
      }

      // Only auto-center when the user switches to a different incident or it gains coordinates,
      // never on every 3s background refresh so manual map panning stays smooth.
      const prev = lastCenteredRef.current
      if (prev.id !== selectedIncident.incident_id || !prev.hadCoords) {
        lastCenteredRef.current = { id: selectedIncident.incident_id, hadCoords: true }
        map.setView([selectedIncident.lat, selectedIncident.lon], Math.max(map.getZoom(), 13), {
          animate: true,
        })
      }
    } else {
      lastCenteredRef.current = {
        id: selectedIncident?.incident_id || null,
        hadCoords: false,
      }
    }
  }, [hospital, incidents, ambulances, selectedIncident, onSelectIncident, myLocation])

  useEffect(() => {
    if (!isFullscreen) return undefined
    const handleKey = (event) => {
      if (event.key === 'Escape') setIsFullscreen(false)
    }
    window.addEventListener('keydown', handleKey)
    const timer = setTimeout(() => mapRef.current?.invalidateSize(), 60)
    return () => {
      window.removeEventListener('keydown', handleKey)
      clearTimeout(timer)
    }
  }, [isFullscreen])

  useEffect(() => {
    if (!isFullscreen) {
      const timer = setTimeout(() => mapRef.current?.invalidateSize(), 60)
      return () => clearTimeout(timer)
    }
    return undefined
  }, [isFullscreen])

  function handleLocateMe() {
    const map = mapRef.current
    setLocError('')
    if (myLocation && map) {
      map.flyTo([myLocation.lat, myLocation.lon], Math.max(map.getZoom(), 15), {
        animate: true,
        duration: 0.6,
      })
    }
    if (!navigator.geolocation) {
      setLocError('Browser geolocation is not supported here.')
      return
    }
    setLocating(true)
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        const nextLoc = {
          lat: Number(pos.coords.latitude.toFixed(6)),
          lon: Number(pos.coords.longitude.toFixed(6)),
          accuracy: pos.coords.accuracy || 0,
        }
        setMyLocation(nextLoc)
        setLocating(false)
        mapRef.current?.flyTo([nextLoc.lat, nextLoc.lon], 15, {
          animate: true,
          duration: 0.7,
        })
      },
      (err) => {
        setLocating(false)
        setLocError(err?.message || 'Unable to get browser GPS location.')
      },
      { enableHighAccuracy: true, timeout: 10000, maximumAge: 60000 }
    )
  }

  function handleCenterSelected() {
    const map = mapRef.current
    if (!map || !selectedIncident || selectedIncident.lat == null || selectedIncident.lon == null) return
    map.flyTo([selectedIncident.lat, selectedIncident.lon], Math.max(map.getZoom(), 14), {
      animate: true,
      duration: 0.55,
    })
  }

  function handleFitAll() {
    const map = mapRef.current
    if (!map) return
    const pts = []
    for (const amb of ambulances || []) {
      if (amb.lat != null && amb.lon != null) {
        pts.push([amb.lat, amb.lon])
      }
    }
    for (const inc of incidents || []) {
      if (inc.lat != null && inc.lon != null) {
        pts.push([inc.lat, inc.lon])
      }
    }
    if (pts.length > 0) {
      map.fitBounds(pts, { padding: [28, 28], maxZoom: 14 })
    } else {
      map.setView(DEFAULT_CENTER, 12)
    }
  }

  return (
    <div className={`tc-map-shell ${isFullscreen ? 'fullscreen' : ''}`}>
      <div className="tc-map-toolbar">
        <div className="tc-map-legend">
          <span className="legend-dot critical" /> Critical
          <span className="legend-dot high" /> High
          <span className="legend-dot dispatched" /> Dispatched
          <span className="legend-dot amb" /> Free Amb
        </div>
        <div style={{ display: 'flex', gap: '0.35rem', flexWrap: 'wrap' }}>
          {selectedIncident && selectedIncident.lat != null && selectedIncident.lon != null && (
            <button type="button" className="btn btn-xs btn-ghost" onClick={handleCenterSelected}>
              <Crosshair size={12} /> Selected Call
            </button>
          )}
          <button type="button" className="btn btn-xs btn-ghost" onClick={handleFitAll}>
            Fit Pune Sector
          </button>
          <button
            type="button"
            className="btn btn-xs btn-primary"
            onClick={handleLocateMe}
            title="Center map on my original browser GPS location"
          >
            <LocateFixed size={12} /> {locating ? 'Locating...' : 'My Location'}
          </button>
          <button
            type="button"
            className={`btn btn-xs ${isFullscreen ? 'btn-warn' : 'btn-ghost'}`}
            onClick={() => setIsFullscreen((v) => !v)}
            title={isFullscreen ? 'Exit Full Screen (Esc)' : 'View Map Full Screen'}
          >
            {isFullscreen ? <Minimize2 size={12} /> : <Maximize2 size={12} />}
            {isFullscreen ? 'Exit Full Screen' : 'Full Screen'}
          </button>
        </div>
      </div>
      {locError && (
        <div className="tc-map-pick-banner" style={{ borderColor: '#ef4444', color: '#fecaca', background: 'rgba(239,68,68,0.12)' }}>
          {locError}
        </div>
      )}
      {pickMode && (
        <div className="tc-map-pick-banner">
          Click anywhere on the map to pin coordinates for the selected incident
        </div>
      )}
      <div className="tc-map-canvas-wrap">
        <div
          ref={containerRef}
          className={`tc-leaflet-canvas ${pickMode ? 'pick-cursor' : ''}`}
          aria-label="Live Emergency Dispatch Map"
        />
        <button
          type="button"
          className="tc-map-locate-fab"
          onClick={handleLocateMe}
          title="Return to My Original Location"
          aria-label="Return to My Original Location"
        >
          <LocateFixed size={18} />
        </button>
      </div>
    </div>
  )
}
