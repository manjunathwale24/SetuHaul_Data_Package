-- SetuHaul Aurora Serverless v2 (PostgreSQL) Schema
-- Mirrors setuhaul_schema_and_seed.sql + SlotEngine + Service tables in topological FK order.

CREATE OR REPLACE FUNCTION to_minutes(val TEXT) RETURNS INTEGER AS $$
DECLARE
    hhmm TEXT;
BEGIN
    IF val IS NULL OR btrim(val) = '' THEN
        RETURN NULL;
    END IF;
    IF position('T' IN val) > 0 THEN
        hhmm := substring(val FROM 'T([0-9]{2}:[0-9]{2})');
    ELSE
        hhmm := val;
    END IF;
    RETURN split_part(hhmm, ':', 1)::INTEGER * 60 + split_part(hhmm, ':', 2)::INTEGER;
END;
$$ LANGUAGE plpgsql IMMUTABLE;

CREATE TABLE IF NOT EXISTS facilities (
    facility_id TEXT PRIMARY KEY,
    facility_name TEXT NOT NULL UNIQUE,
    city TEXT NOT NULL,
    state TEXT NOT NULL,
    timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata',
    open_time TEXT NOT NULL,
    close_time TEXT NOT NULL,
    checkin_grace_min INTEGER NOT NULL DEFAULT 30 CHECK (checkin_grace_min >= 0),
    default_unload_min INTEGER NOT NULL DEFAULT 60 CHECK (default_unload_min > 0),
    active_flag INTEGER NOT NULL DEFAULT 1 CHECK (active_flag IN (0,1))
);

CREATE TABLE IF NOT EXISTS facility_rules (
    rule_id TEXT PRIMARY KEY,
    facility_id TEXT NOT NULL REFERENCES facilities(facility_id),
    rule_type TEXT NOT NULL,
    rule_value TEXT NOT NULL,
    description TEXT NOT NULL,
    effective_from TEXT,
    effective_to TEXT,
    active_flag INTEGER NOT NULL DEFAULT 1 CHECK (active_flag IN (0,1))
);

CREATE TABLE IF NOT EXISTS facility_contacts (
    contact_id TEXT PRIMARY KEY,
    facility_id TEXT NOT NULL REFERENCES facilities(facility_id),
    contact_role TEXT NOT NULL,
    contact_name TEXT NOT NULL,
    email TEXT,
    phone TEXT,
    active_flag INTEGER NOT NULL DEFAULT 1 CHECK (active_flag IN (0,1))
);

CREATE TABLE IF NOT EXISTS carriers (
    carrier_id TEXT PRIMARY KEY,
    carrier_name TEXT NOT NULL UNIQUE,
    contact_email TEXT,
    contact_phone TEXT,
    active_flag INTEGER NOT NULL DEFAULT 1 CHECK (active_flag IN (0,1))
);

CREATE TABLE IF NOT EXISTS vehicle_types (
    vehicle_type_code TEXT PRIMARY KEY,
    description TEXT NOT NULL,
    default_capacity_kg INTEGER NOT NULL CHECK (default_capacity_kg > 0),
    refrigerated_flag INTEGER NOT NULL DEFAULT 0 CHECK (refrigerated_flag IN (0,1)),
    typical_dock_type TEXT NOT NULL
        CHECK (typical_dock_type IN ('STANDARD','REEFER','HEAVY','ANY'))
);

CREATE TABLE IF NOT EXISTS vehicles (
    vehicle_id TEXT PRIMARY KEY,
    carrier_id TEXT NOT NULL REFERENCES carriers(carrier_id),
    vehicle_type_code TEXT NOT NULL REFERENCES vehicle_types(vehicle_type_code),
    registration_number TEXT NOT NULL UNIQUE,
    capacity_kg INTEGER NOT NULL CHECK (capacity_kg > 0),
    refrigeration_capable INTEGER NOT NULL DEFAULT 0 CHECK (refrigeration_capable IN (0,1)),
    active_flag INTEGER NOT NULL DEFAULT 1 CHECK (active_flag IN (0,1))
);

CREATE TABLE IF NOT EXISTS drivers (
    driver_id TEXT PRIMARY KEY,
    carrier_id TEXT NOT NULL REFERENCES carriers(carrier_id),
    driver_name TEXT NOT NULL,
    phone TEXT NOT NULL UNIQUE,
    licence_number TEXT NOT NULL UNIQUE,
    home_base_city TEXT,
    driver_status TEXT NOT NULL DEFAULT 'ACTIVE'
        CHECK (driver_status IN ('ACTIVE','OFF_DUTY','SUSPENDED','INACTIVE'))
);

CREATE TABLE IF NOT EXISTS docks (
    dock_id TEXT PRIMARY KEY,
    facility_id TEXT NOT NULL REFERENCES facilities(facility_id),
    dock_code TEXT NOT NULL,
    dock_type TEXT NOT NULL CHECK (dock_type IN ('STANDARD','REEFER','HEAVY')),
    supports_refrigerated INTEGER NOT NULL DEFAULT 0 CHECK (supports_refrigerated IN (0,1)),
    max_vehicle_weight_kg INTEGER NOT NULL CHECK (max_vehicle_weight_kg > 0),
    dock_status TEXT NOT NULL DEFAULT 'ACTIVE'
        CHECK (dock_status IN ('ACTIVE','MAINTENANCE','OUT_OF_SERVICE','INACTIVE')),
    UNIQUE (facility_id, dock_code)
);

CREATE TABLE IF NOT EXISTS dock_status_events (
    dock_event_id TEXT PRIMARY KEY,
    dock_id TEXT NOT NULL REFERENCES docks(dock_id),
    event_type TEXT NOT NULL
        CHECK (event_type IN ('MAINTENANCE','BREAKDOWN','CAPACITY_REDUCTION','REOPENED','MANUAL_BLOCK')),
    event_start_ts TEXT NOT NULL,
    event_end_ts TEXT,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    CHECK (event_end_ts IS NULL OR event_end_ts > event_start_ts)
);

CREATE TABLE IF NOT EXISTS appointment_slots (
    slot_id TEXT PRIMARY KEY,
    facility_id TEXT NOT NULL REFERENCES facilities(facility_id),
    dock_id TEXT NOT NULL REFERENCES docks(dock_id),
    slot_start_ts TEXT NOT NULL,
    slot_end_ts TEXT NOT NULL,
    slot_status TEXT NOT NULL DEFAULT 'OPEN'
        CHECK (slot_status IN ('OPEN','BLOCKED','CLOSED')),
    block_reason TEXT,
    created_at TEXT NOT NULL,
    CHECK (slot_end_ts > slot_start_ts),
    UNIQUE (dock_id, slot_start_ts, slot_end_ts)
);

CREATE TABLE IF NOT EXISTS shipments (
    shipment_id TEXT PRIMARY KEY,
    order_reference TEXT NOT NULL UNIQUE,
    carrier_id TEXT NOT NULL REFERENCES carriers(carrier_id),
    driver_id TEXT NOT NULL REFERENCES drivers(driver_id),
    vehicle_id TEXT NOT NULL REFERENCES vehicles(vehicle_id),
    origin_name TEXT NOT NULL,
    origin_city TEXT NOT NULL,
    destination_facility_id TEXT NOT NULL REFERENCES facilities(facility_id),
    customer_name TEXT NOT NULL,
    product_category TEXT NOT NULL,
    load_weight_kg INTEGER NOT NULL CHECK (load_weight_kg > 0),
    pallet_count INTEGER CHECK (pallet_count IS NULL OR pallet_count >= 0),
    required_dock_type TEXT NOT NULL DEFAULT 'ANY'
        CHECK (required_dock_type IN ('ANY','STANDARD','REEFER','HEAVY')),
    temperature_control_required INTEGER NOT NULL DEFAULT 0
        CHECK (temperature_control_required IN (0,1)),
    priority_code TEXT NOT NULL DEFAULT 'NORMAL'
        CHECK (priority_code IN ('LOW','NORMAL','HIGH','CRITICAL')),
    planned_departure_ts TEXT NOT NULL,
    actual_departure_ts TEXT,
    original_eta_ts TEXT NOT NULL,
    latest_eta_ts TEXT,
    expected_unload_min INTEGER NOT NULL CHECK (expected_unload_min > 0),
    current_status TEXT NOT NULL
        CHECK (current_status IN ('PLANNED','ASSIGNED','IN_TRANSIT','AT_GATE','WAITING','IN_DOCK','COMPLETED','CANCELLED')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eta_updates (
    eta_update_id TEXT PRIMARY KEY,
    shipment_id TEXT NOT NULL REFERENCES shipments(shipment_id),
    source_type TEXT NOT NULL
        CHECK (source_type IN ('ORIGINAL_PLAN','DRIVER_DECLARED','OPERATIONS_OVERRIDE','WAREHOUSE_ESTIMATE')),
    reported_by_driver_id TEXT REFERENCES drivers(driver_id),
    declared_eta_ts TEXT NOT NULL,
    confidence_code TEXT NOT NULL DEFAULT 'MEDIUM'
        CHECK (confidence_code IN ('LOW','MEDIUM','HIGH')),
    delay_reason_code TEXT
        CHECK (delay_reason_code IS NULL OR delay_reason_code IN ('TRAFFIC','BREAKDOWN','WEATHER','LATE_DEPARTURE','LOADING_DELAY','ROUTE_ISSUE','OTHER')),
    note TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS appointments (
    appointment_id TEXT PRIMARY KEY,
    shipment_id TEXT NOT NULL REFERENCES shipments(shipment_id),
    slot_id TEXT NOT NULL REFERENCES appointment_slots(slot_id),
    appointment_status TEXT NOT NULL
        CHECK (appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS','COMPLETED','CANCELLED','NO_SHOW','REJECTED')),
    booking_source TEXT NOT NULL
        CHECK (booking_source IN ('PLANNER','DRIVER_CHAT','WAREHOUSE','SCHEDULING_TOOL','MANUAL_OVERRIDE')),
    is_current INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0,1)),
    booked_at TEXT NOT NULL,
    confirmed_at TEXT,
    cancelled_at TEXT,
    cancellation_reason TEXT,
    replaced_appointment_id TEXT REFERENCES appointments(appointment_id),
    warehouse_confirmation_ref TEXT,
    updated_at TEXT NOT NULL,
    lifecycle_stage TEXT DEFAULT 'ASSIGNED',
    checkin_code TEXT,
    checked_in_at TEXT,
    loading_started_at TEXT,
    released_at TEXT,
    departed_at TEXT
);

CREATE TABLE IF NOT EXISTS facility_checkins (
    checkin_id TEXT PRIMARY KEY,
    shipment_id TEXT NOT NULL UNIQUE REFERENCES shipments(shipment_id),
    facility_id TEXT NOT NULL REFERENCES facilities(facility_id),
    gate_in_ts TEXT,
    yard_queue_enter_ts TEXT,
    dock_in_ts TEXT,
    unload_start_ts TEXT,
    unload_end_ts TEXT,
    gate_out_ts TEXT,
    arrival_state TEXT
        CHECK (arrival_state IS NULL OR arrival_state IN ('EARLY','ON_TIME','LATE','NO_SHOW')),
    queue_state TEXT
        CHECK (queue_state IS NULL OR queue_state IN ('NOT_QUEUED','WAITING_EARLY','WAITING_LATE','WAITING_DOCK_UNAVAILABLE','CALLED_TO_DOCK','IN_DOCK','COMPLETED')),
    queue_position INTEGER CHECK (queue_position IS NULL OR queue_position > 0),
    actual_dock_id TEXT REFERENCES docks(dock_id),
    notes TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_threads (
    thread_id TEXT PRIMARY KEY,
    driver_id TEXT NOT NULL REFERENCES drivers(driver_id),
    shipment_id TEXT REFERENCES shipments(shipment_id),
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    thread_status TEXT NOT NULL
        CHECK (thread_status IN ('OPEN','WAITING_FOR_DRIVER','WAITING_FOR_WAREHOUSE','RESOLVED','ESCALATED','CLOSED')),
    thread_intent TEXT NOT NULL
        CHECK (thread_intent IN ('REPORT_DELAY','ASK_SLOT_OPTIONS','CHECK_STATUS','EARLY_ARRIVAL','GENERAL_QUESTION','UNKNOWN'))
);

CREATE TABLE IF NOT EXISTS chat_messages (
    chat_message_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES chat_threads(thread_id),
    sender_type TEXT NOT NULL
        CHECK (sender_type IN ('DRIVER','AGENT','OPERATIONS','WAREHOUSE','SYSTEM')),
    sender_reference TEXT,
    message_text TEXT NOT NULL,
    message_ts TEXT NOT NULL,
    external_message_id TEXT,
    is_duplicate INTEGER NOT NULL DEFAULT 0 CHECK (is_duplicate IN (0,1)),
    parsed_intent TEXT,
    extracted_eta_ts TEXT,
    requires_human_review INTEGER NOT NULL DEFAULT 0 CHECK (requires_human_review IN (0,1))
);

CREATE TABLE IF NOT EXISTS driver_exceptions (
    exception_id TEXT PRIMARY KEY,
    shipment_id TEXT REFERENCES shipments(shipment_id),
    driver_id TEXT NOT NULL REFERENCES drivers(driver_id),
    thread_id TEXT NOT NULL REFERENCES chat_threads(thread_id),
    exception_type TEXT NOT NULL
        CHECK (exception_type IN ('DELAY','BREAKDOWN','TRAFFIC','WEATHER','EARLY_ARRIVAL','DOCK_UNAVAILABLE','UNKNOWN')),
    reported_at TEXT NOT NULL,
    reported_delay_min INTEGER CHECK (reported_delay_min IS NULL OR reported_delay_min >= 0),
    declared_eta_ts TEXT,
    earliest_acceptable_ts TEXT,
    latest_acceptable_ts TEXT,
    severity_code TEXT NOT NULL DEFAULT 'MEDIUM'
        CHECK (severity_code IN ('LOW','MEDIUM','HIGH','CRITICAL')),
    exception_status TEXT NOT NULL
        CHECK (exception_status IN ('OPEN','NEEDS_INFORMATION','SLOT_OPTIONS_SHARED','WAITING_CONFIRMATION','RESOLVED','ESCALATED','DUPLICATE','CANCELLED')),
    description TEXT NOT NULL,
    dedupe_key TEXT
);

CREATE TABLE IF NOT EXISTS operational_messages (
    operational_message_id TEXT PRIMARY KEY,
    shipment_id TEXT NOT NULL REFERENCES shipments(shipment_id),
    appointment_id TEXT REFERENCES appointments(appointment_id),
    channel TEXT NOT NULL CHECK (channel IN ('EMAIL','SMS','WHATSAPP','INTERNAL')),
    sender_address TEXT NOT NULL,
    recipient_address TEXT NOT NULL,
    subject TEXT,
    message_body TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    delivery_status TEXT NOT NULL
        CHECK (delivery_status IN ('QUEUED','SENT','DELIVERED','FAILED','REPLIED')),
    reply_to_message_id TEXT REFERENCES operational_messages(operational_message_id)
);

-- SlotEngine & Service Runtime Tables
CREATE TABLE IF NOT EXISTS slot_holds (
    hold_id BIGSERIAL PRIMARY KEY,
    slot_id TEXT NOT NULL REFERENCES appointment_slots(slot_id),
    shipment_id TEXT NOT NULL REFERENCES shipments(shipment_id),
    group_key TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('HELD','REQUESTED','CONFIRMED','RELEASED','EXPIRED')),
    created_min INTEGER NOT NULL,
    expires_min INTEGER,
    request_key TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_live_hold_per_slot
    ON slot_holds(slot_id) WHERE state IN ('HELD','REQUESTED','CONFIRMED');

CREATE TABLE IF NOT EXISTS processed_messages (
    idempotency_key TEXT PRIMARY KEY,
    first_seen_min INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS service_audit_log (
    audit_id BIGSERIAL PRIMARY KEY,
    sim_ts TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS service_messages (
    external_id TEXT PRIMARY KEY,
    thread_key TEXT NOT NULL,
    sender TEXT NOT NULL,
    received_min INTEGER NOT NULL,
    response TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS service_threads (
    thread_key TEXT PRIMARY KEY,
    sender TEXT NOT NULL,
    shipment_id TEXT,
    awaiting TEXT,
    pending_text TEXT,
    not_before INTEGER,
    finish_by INTEGER,
    offered_options TEXT,
    updated_min INTEGER NOT NULL,
    closed INTEGER NOT NULL DEFAULT 0,
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS service_etas (
    eta_id BIGSERIAL PRIMARY KEY,
    shipment_id TEXT NOT NULL REFERENCES shipments(shipment_id),
    reported_min INTEGER NOT NULL,
    eta_min INTEGER NOT NULL,
    planning_eta_min INTEGER NOT NULL,
    confidence TEXT NOT NULL,
    source TEXT NOT NULL,
    external_id TEXT,
    not_before INTEGER,
    finish_by INTEGER
);

CREATE TABLE IF NOT EXISTS service_holds (
    group_key TEXT PRIMARY KEY,
    shipment_id TEXT NOT NULL REFERENCES shipments(shipment_id),
    eta_min INTEGER NOT NULL,
    created_min INTEGER NOT NULL,
    not_before INTEGER,
    finish_by INTEGER,
    eta_id INTEGER
);

CREATE TABLE IF NOT EXISTS service_escalations (
    case_id TEXT PRIMARY KEY,
    shipment_id TEXT NOT NULL REFERENCES shipments(shipment_id),
    created_min INTEGER NOT NULL,
    record TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS service_sessions (
    token TEXT PRIMARY KEY,
    role TEXT NOT NULL,
    actor TEXT NOT NULL,
    driver_id TEXT,
    facility_id TEXT,
    created_ts TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS service_chat_log (
    id BIGSERIAL PRIMARY KEY,
    driver_id TEXT NOT NULL,
    who TEXT NOT NULL,
    msg_time TEXT NOT NULL,
    text TEXT NOT NULL,
    meta TEXT NOT NULL
);

-- Indexes
CREATE UNIQUE INDEX IF NOT EXISTS ux_active_appointment_per_slot
ON appointments(slot_id)
WHERE appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS');

CREATE UNIQUE INDEX IF NOT EXISTS ux_current_active_appointment_per_shipment
ON appointments(shipment_id)
WHERE is_current = 1
  AND appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS');

CREATE INDEX IF NOT EXISTS ix_shipments_destination_status
ON shipments(destination_facility_id, current_status);

CREATE INDEX IF NOT EXISTS ix_eta_updates_shipment_created
ON eta_updates(shipment_id, created_at DESC);

CREATE INDEX IF NOT EXISTS ix_slots_facility_time
ON appointment_slots(facility_id, slot_start_ts, slot_end_ts);

CREATE INDEX IF NOT EXISTS ix_chat_messages_thread_time
ON chat_messages(thread_id, message_ts);

CREATE INDEX IF NOT EXISTS ix_exceptions_status_time
ON driver_exceptions(exception_status, reported_at);

-- Views (with workflow_simulation.py fixes pre-applied)
CREATE OR REPLACE VIEW v_latest_eta AS
WITH ranked AS (
    SELECT
        e.*,
        ROW_NUMBER() OVER (PARTITION BY shipment_id ORDER BY created_at DESC, eta_update_id DESC) AS rn
    FROM eta_updates e
    WHERE NOT (e.source_type = 'DRIVER_DECLARED' AND e.confidence_code = 'LOW')
)
SELECT
    s.shipment_id,
    s.original_eta_ts,
    COALESCE(r.declared_eta_ts, s.original_eta_ts) AS effective_eta_ts,
    COALESCE(r.source_type, 'ORIGINAL_PLAN') AS eta_source,
    COALESCE(r.confidence_code, 'HIGH') AS eta_confidence,
    r.delay_reason_code,
    r.note AS eta_note,
    r.created_at AS eta_updated_at
FROM shipments s
LEFT JOIN ranked r ON r.shipment_id = s.shipment_id AND r.rn = 1;

CREATE OR REPLACE VIEW v_slot_availability AS
SELECT
    sl.slot_id,
    sl.facility_id,
    d.dock_code,
    d.dock_type,
    d.supports_refrigerated,
    d.max_vehicle_weight_kg,
    sl.slot_start_ts,
    sl.slot_end_ts,
    CASE
        WHEN sl.slot_status <> 'OPEN' THEN sl.slot_status
        WHEN a.appointment_id IS NOT NULL THEN 'OCCUPIED'
        WHEN d.dock_status <> 'ACTIVE' OR EXISTS (
            SELECT 1 FROM dock_status_events de
            WHERE de.dock_id = sl.dock_id
              AND de.event_type IN ('BREAKDOWN', 'MAINTENANCE', 'MANUAL_BLOCK')
              AND de.event_start_ts < sl.slot_end_ts
              AND (de.event_end_ts IS NULL OR de.event_end_ts > sl.slot_start_ts)
        ) THEN 'BLOCKED'
        ELSE 'AVAILABLE'
    END AS availability_status,
    a.appointment_id,
    a.shipment_id,
    a.appointment_status
FROM appointment_slots sl
JOIN docks d ON d.dock_id = sl.dock_id
LEFT JOIN appointments a
    ON a.slot_id = sl.slot_id
   AND a.appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS');

CREATE OR REPLACE VIEW v_inbound_operational_state AS
SELECT
    s.shipment_id,
    s.driver_id,
    s.vehicle_id,
    s.destination_facility_id,
    s.priority_code,
    s.required_dock_type,
    s.temperature_control_required,
    s.load_weight_kg,
    s.expected_unload_min,
    s.current_status,
    le.effective_eta_ts,
    le.eta_source,
    le.eta_confidence,
    ap.appointment_id,
    sl.slot_id,
    sl.slot_start_ts,
    sl.slot_end_ts,
    d.dock_code AS planned_dock_code,
    fc.gate_in_ts,
    fc.queue_state,
    fc.queue_position,
    ad.dock_code AS actual_dock_code
FROM shipments s
JOIN v_latest_eta le ON le.shipment_id = s.shipment_id
LEFT JOIN appointments ap
    ON ap.shipment_id = s.shipment_id
   AND ap.is_current = 1
   AND ap.appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
LEFT JOIN appointment_slots sl ON sl.slot_id = ap.slot_id
LEFT JOIN docks d ON d.dock_id = sl.dock_id
LEFT JOIN facility_checkins fc ON fc.shipment_id = s.shipment_id
LEFT JOIN docks ad ON ad.dock_id = fc.actual_dock_id;

CREATE OR REPLACE VIEW v_current_facility_queue AS
SELECT
    fc.facility_id,
    fc.shipment_id,
    s.driver_id,
    s.vehicle_id,
    s.priority_code,
    fc.gate_in_ts,
    fc.arrival_state,
    fc.queue_state,
    fc.queue_position,
    le.effective_eta_ts,
    s.expected_unload_min,
    s.required_dock_type
FROM facility_checkins fc
JOIN shipments s ON s.shipment_id = fc.shipment_id
JOIN v_latest_eta le ON le.shipment_id = s.shipment_id
WHERE fc.queue_state IN ('WAITING_EARLY','WAITING_LATE','WAITING_DOCK_UNAVAILABLE','CALLED_TO_DOCK');
