"""
TriageCentral: Phase 6 Automated Test Suite
Validates Hospital Network Profiles, Operational Availability,
Pre-Arrival Notifications with Data Provenance Separation, and Strict Server-Side RBAC.
"""

import os
import json
import pytest
import sqlite3
import tempfile
from pathlib import Path

from core.states import UserRole, check_permission, HospitalStatus
from db.database import init_db, get_db, record_audit_event
from sample_data.seed import seed_database
from services.hospital_manager import (
    list_hospitals, get_hospital, update_hospital_capacity,
    create_pre_arrival_notification, list_pre_arrival_notifications
)
from triage_engine import SafeLineTriageEngine

class TestPhase6HospitalNetworkAndPreArrival:
    
    @classmethod
    def setup_class(cls):
        """Initializes a temporary isolated test database with all 6 migrations."""
        from core.config import settings
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.test_db_path = str(Path(cls.temp_dir.name) / "test_phase6.db")
        cls.original_db_path = settings.DB_PATH
        settings.DB_PATH = Path(cls.test_db_path)
        
        init_db(cls.test_db_path)
        seed_database(force=True, db_path=cls.test_db_path)

    @classmethod
    def teardown_class(cls):
        from core.config import settings
        settings.DB_PATH = cls.original_db_path
        cls.temp_dir.cleanup()

    def test_01_hospital_network_seeding_and_retrieval(self):
        """Verifies initial seeded trauma hospitals in Pune corridor."""
        hospitals = list_hospitals()
        assert len(hospitals) >= 4
        
        hosp_ids = {h["hospital_id"] for h in hospitals}
        assert "HOSP-PUNE-01" in hosp_ids # Sassoon General Hospital
        assert "HOSP-PUNE-02" in hosp_ids # KEM Hospital
        assert "HOSP-PUNE-03" in hosp_ids # Ruby Hall Clinic
        assert "HOSP-PUNE-04" in hosp_ids # Deenanath Mangeshkar Hospital
        
        sassoon = get_hospital("HOSP-PUNE-01")
        assert sassoon is not None
        assert "Sassoon" in sassoon["name"]
        assert sassoon["emergency_status"] == HospitalStatus.ACCEPTING
        assert sassoon["total_beds"] >= 200
        assert sassoon["available_beds"] > 0
        assert sassoon["icu_available"] > 0
        assert isinstance(sassoon["departments"], list)
        assert len(sassoon["departments"]) > 0

    def test_02_rbac_permissions_matrix(self):
        """Verifies server-side authority invariants per role."""
        # ADMIN can perform everything
        assert check_permission(UserRole.ADMIN, "UPDATE_HOSPITAL") is True
        assert check_permission(UserRole.ADMIN, "PRE_ARRIVAL_ALERT") is True
        assert check_permission(UserRole.ADMIN, "DISPATCH_AMBULANCE") is True
        assert check_permission(UserRole.ADMIN, "CLOSE_INCIDENT") is True
        
        # SUPERVISOR can update capacity, close incidents, dispatch, pre-arrival
        assert check_permission(UserRole.SUPERVISOR, "UPDATE_HOSPITAL") is True
        assert check_permission(UserRole.SUPERVISOR, "PRE_ARRIVAL_ALERT") is True
        assert check_permission(UserRole.SUPERVISOR, "DISPATCH_AMBULANCE") is True
        assert check_permission(UserRole.SUPERVISOR, "CLOSE_INCIDENT") is True
        
        # DISPATCHER can dispatch and issue pre-arrival alerts, but cannot modify hospital capacity or close incidents
        assert check_permission(UserRole.DISPATCHER, "UPDATE_HOSPITAL") is False
        assert check_permission(UserRole.DISPATCHER, "PRE_ARRIVAL_ALERT") is True
        assert check_permission(UserRole.DISPATCHER, "DISPATCH_AMBULANCE") is True
        assert check_permission(UserRole.DISPATCHER, "CLOSE_INCIDENT") is False
        
        # OPERATOR cannot dispatch, issue pre-arrival alerts, or update hospital capacity
        assert check_permission(UserRole.OPERATOR, "UPDATE_HOSPITAL") is False
        assert check_permission(UserRole.OPERATOR, "PRE_ARRIVAL_ALERT") is False
        assert check_permission(UserRole.OPERATOR, "DISPATCH_AMBULANCE") is False
        assert check_permission(UserRole.OPERATOR, "CLOSE_INCIDENT") is False
        assert check_permission(UserRole.OPERATOR, "EDIT_TRANSCRIPT") is True

    def test_03_hospital_capacity_update_by_admin(self):
        """Verifies capacity update by authorized ADMIN."""
        hosp_id = "HOSP-PUNE-02"
        updates = {
            "emergency_status": HospitalStatus.BUSY,
            "available_beds": 14,
            "icu_available": 2,
            "available_ambulances": 1,
            "notes": "Surge from highway collision"
        }
        success, err, updated = update_hospital_capacity(hosp_id, updates, actor="Aditya M.", role=UserRole.ADMIN)
        assert success is True
        assert err is None
        assert updated["emergency_status"] == HospitalStatus.BUSY
        assert updated["available_beds"] == 14
        assert updated["icu_available"] == 2
        assert "Aditya M." in updated["updated_by"]

    def test_04_hospital_capacity_update_rejected_for_unauthorized_role(self):
        """Verifies capacity update is rejected for DISPATCHER and OPERATOR."""
        hosp_id = "HOSP-PUNE-01"
        updates = {"emergency_status": HospitalStatus.DIVERTING}
        
        # Dispatcher attempt
        success, err, _ = update_hospital_capacity(hosp_id, updates, actor="Rahul K.", role=UserRole.DISPATCHER)
        assert success is False
        assert "Permission denied" in err
        
        # Operator attempt
        success, err, _ = update_hospital_capacity(hosp_id, updates, actor="Sneha V.", role=UserRole.OPERATOR)
        assert success is False
        assert "Permission denied" in err

    def test_05_pre_arrival_notification_data_provenance_separation(self):
        """
        Non-negotiable Phase 6 Invariant:
        Pre-arrival hospital alert strictly separates:
        1. caller_reported (verbal statements and location provenance)
        2. ai_extracted (symptoms, triage score, ruleset)
        3. human_verified (authorizing dispatcher, ambulance ID, ETA, notes)
        """
        conn = get_db(self.test_db_path)
        c = conn.cursor()
        c.execute("SELECT call_id FROM calls ORDER BY arrival_time DESC LIMIT 1")
        row = c.fetchone()
        conn.close()
        call_id = row["call_id"]

        success, err, notif = create_pre_arrival_notification(
            call_id=call_id,
            hospital_id="HOSP-PUNE-01",
            operator_id="Rahul K. (CAD-706)",
            role=UserRole.DISPATCHER,
            eta_minutes=7,
            dispatched_ambulance="EMS-108-ALS-01",
            custom_notes="Patient has crushing chest pain, airway patent, oxygen initiated."
        )

        assert success is True
        assert err is None
        assert notif["notification_id"].startswith("PAN-")
        assert notif["hospital_id"] == "HOSP-PUNE-01"
        assert notif["delivery_status"] == "ACKNOWLEDGED"

        # Check strict provenance separation
        provenance = notif["data_provenance"]
        assert "caller_reported" in provenance
        assert "ai_extracted" in provenance
        assert "human_verified" in provenance

        # Verify caller-reported bucket
        assert "verbal_statement" in provenance["caller_reported"]
        assert "reported_location" in provenance["caller_reported"]

        # Verify ai-extracted bucket
        assert "urgency_score" in provenance["ai_extracted"]
        assert "urgency_level" in provenance["ai_extracted"]

        # Verify human-verified bucket
        assert provenance["human_verified"]["authorizing_operator"] == "Rahul K. (CAD-706)"
        assert provenance["human_verified"]["ambulance_assigned"] == "EMS-108-ALS-01"
        assert provenance["human_verified"]["eta_minutes"] == 7
        assert "oxygen initiated" in provenance["human_verified"]["operator_notes"]

    def test_06_pre_arrival_rejected_for_operator_role(self):
        """Verifies pre-arrival notification requires DISPATCHER or higher."""
        conn = get_db(self.test_db_path)
        c = conn.cursor()
        c.execute("SELECT call_id FROM calls LIMIT 1")
        call_id = c.fetchone()["call_id"]
        conn.close()

        success, err, notif = create_pre_arrival_notification(
            call_id=call_id,
            hospital_id="HOSP-PUNE-01",
            operator_id="Sneha V. (CAD-707)",
            role=UserRole.OPERATOR
        )
        assert success is False
        assert "Permission denied" in err
        assert notif is None

    def test_07_divert_status_advisory_warning(self):
        """
        Section 5 Invariant:
        Hospital availability is advisory. Commercial priority or busy status
        never overrides clinical triage. If hospital is DIVERTING, an advisory
        warning is attached, but dispatch is not blocked.
        """
        # Set Ruby Hall to DIVERTING
        update_hospital_capacity("HOSP-PUNE-03", {"emergency_status": HospitalStatus.DIVERTING}, role=UserRole.ADMIN)

        conn = get_db(self.test_db_path)
        c = conn.cursor()
        c.execute("SELECT call_id FROM calls LIMIT 1")
        call_id = c.fetchone()["call_id"]
        conn.close()

        success, err, notif = create_pre_arrival_notification(
            call_id=call_id,
            hospital_id="HOSP-PUNE-03",
            operator_id="Priya S. (CAD-705)",
            role=UserRole.SUPERVISOR,
            eta_minutes=12
        )
        assert success is True
        assert notif["delivery_status"] == "DIVERT_WARNING"
        assert "ADVISORY" in notif["ack_notes"]
        assert notif["hospital_name"] == "Ruby Hall Clinic (Specialized Burns & Critical Care)"

    def test_08_list_pre_arrival_notifications(self):
        """Verifies querying network and call-filtered pre-arrival notifications."""
        all_notifs = list_pre_arrival_notifications()
        assert len(all_notifs) >= 2
        
        first_call = all_notifs[0]["call_id"]
        call_notifs = list_pre_arrival_notifications(call_id=first_call)
        assert len(call_notifs) >= 1
        assert call_notifs[0]["call_id"] == first_call
        assert "hospital_name" in call_notifs[0]
