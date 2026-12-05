"""Events & Attendance models — PP-060 / PP-070."""

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Optional

from sqlalchemy import (
    String, Text, DateTime, Boolean, Integer, Numeric,
    ForeignKey, UniqueConstraint
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

if TYPE_CHECKING:
    from app.models.member import Member


class Event(Base):
    """A unit event (FTX, MCFTX, training course, social, etc.)."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True)

    # Core fields
    title: Mapped[str] = mapped_column(String(128))
    category: Mapped[str] = mapped_column(String(32))
    # categories: ftx, mcftx, online_training, meeting, external_training, family_day, social, volunteering, other
    description: Mapped[Optional[str]] = mapped_column(Text)
    location: Mapped[Optional[str]] = mapped_column(Text)
    # 'physical' (in-person; location is free text) or 'online' (NC Talk meeting;
    # talk_token identifies the room and the join link is derived from it).
    meeting_mode: Mapped[str] = mapped_column(String(16), nullable=False,
                                              default="physical", server_default="physical")
    talk_token: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    instructor_id: Mapped[Optional[int]] = mapped_column(ForeignKey("members.id"), nullable=True)
    instructor: Mapped[Optional["Member"]] = relationship(foreign_keys=[instructor_id])

    # Schedule
    date_start: Mapped[datetime] = mapped_column(DateTime)
    date_end: Mapped[Optional[datetime]] = mapped_column(DateTime)

    # Status lifecycle: draft → warno_issued → opord_issued → active → complete | cancelled
    status: Mapped[str] = mapped_column(String(16), default="draft")

    # Training linkage
    training_block: Mapped[Optional[int]] = mapped_column(Integer)  # DEPRECATED single block — kept for back-compat; use training_blocks
    training_blocks: Mapped[Optional[str]] = mapped_column(String(64))  # Comma-separated TRADOC block numbers, e.g. "1,3" (PP-225)
    training_site: Mapped[Optional[str]] = mapped_column(String(16))  # able, baker, charlie, dog, easy
    rally_point: Mapped[Optional[str]] = mapped_column(Text)  # S2-assigned rally point address/description
    rally_point_time: Mapped[Optional[str]] = mapped_column(String(8))  # Rally time in HHMM format (e.g. "0600")
    rally_point_set_by: Mapped[Optional[str]] = mapped_column(String(64))  # NC username
    rally_point_set_at: Mapped[Optional[datetime]] = mapped_column(DateTime)

    rally_point_url: Mapped[Optional[str]] = mapped_column(Text)  # Optional Google Maps link

    # S2 FTX responsibilities (beyond rally point) — S2-owned fields
    code_words: Mapped[Optional[str]] = mapped_column(Text)        # recognition/ops code words
    weather_report: Mapped[Optional[str]] = mapped_column(Text)    # S2 weather summary for the FTX
    route: Mapped[Optional[str]] = mapped_column(Text)             # RP → AO route description
    route_url: Mapped[Optional[str]] = mapped_column(Text)         # Optional Google Maps link for the route

    # Radio frequencies (S6 assigns, manual for now)
    fob_callsign: Mapped[Optional[str]] = mapped_column(String(32))            # FOB / base station callsign
    freq_convoy_primary: Mapped[Optional[str]] = mapped_column(String(16))     # Primary convoy HAM freq
    freq_convoy_alternate: Mapped[Optional[str]] = mapped_column(String(16))   # Alternate convoy HAM freq
    freq_fob_primary: Mapped[Optional[str]] = mapped_column(String(16))        # Primary FOB check-in freq
    freq_fob_alternate: Mapped[Optional[str]] = mapped_column(String(16))      # Alternate FOB check-in freq

    # SMEAC OPORD (all optional — full 5-paragraph order)
    opord_situation: Mapped[Optional[str]] = mapped_column(Text)       # Paragraph 1: Situation
    opord_mission: Mapped[Optional[str]] = mapped_column(Text)         # Paragraph 2: Mission
    opord_execution: Mapped[Optional[str]] = mapped_column(Text)       # Paragraph 3: Execution
    opord_admin_logistics: Mapped[Optional[str]] = mapped_column(Text)  # Paragraph 4: Admin & Logistics
    opord_command_signal: Mapped[Optional[str]] = mapped_column(Text)   # Paragraph 5: Command & Signal

    # RSVP controls
    rsvp_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    rsvp_deadline: Mapped[Optional[datetime]] = mapped_column(DateTime)

    # Meal planning (S4): per-FTX toggle. Some FTX/MCFTX events (e.g. a one-day
    # urban evasion in downtown FW) have no meal plan, so S4 can switch it off
    # and the RSVP flow stops requiring a meal opt-in for that event.
    meal_planning_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    # NULL = the unit standard (app setting meal_plan_price, default $15).
    meal_price_override: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)

    # CalDAV sync (PP-070g)
    caldav_uid: Mapped[Optional[str]] = mapped_column(String(255), unique=True)

    # Document paths
    opord_path: Mapped[Optional[str]] = mapped_column(Text)

    # WARNO/OPORD/FRAGORD pipeline
    warno_scheduled_at: Mapped[Optional[datetime]] = mapped_column(DateTime)  # When WARNO auto-issues
    warno_issued_at: Mapped[Optional[datetime]] = mapped_column(DateTime)     # When WARNO actually issued
    warno_issued_by: Mapped[Optional[str]] = mapped_column(String(64))        # NC username who issued WARNO (None = auto/system)
    opord_target_date: Mapped[Optional[datetime]] = mapped_column(DateTime)   # Expected OPORD date (for countdown)
    opord_issued_at: Mapped[Optional[datetime]] = mapped_column(DateTime)     # When OPORD published
    opord_issued_by: Mapped[Optional[str]] = mapped_column(String(64))        # NC username who published OPORD
    fragord_issued_at: Mapped[Optional[datetime]] = mapped_column(DateTime)   # When FRAGORD published

    # Finalization (PP-074)
    finalized_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    finalized_by: Mapped[Optional[str]] = mapped_column(String(64))

    # Invite groups
    invite_groups: Mapped[Optional[str]] = mapped_column(Text)  # Comma-separated keys from RECIPIENT_GROUPS

    # Recurrence (PP-224) — materialized series: one Event row per occurrence,
    # linked by series_id. Master holds the RRULE.
    series_id: Mapped[Optional[str]] = mapped_column(String(36), index=True)  # UUID grouping occurrences; null = standalone
    recurrence_rule: Mapped[Optional[str]] = mapped_column(Text)  # iCal RRULE string (on master only)
    is_series_master: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    # Audit
    created_by: Mapped[str] = mapped_column(String(64))  # NC username
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # AAR (After Action Review) — PP-125
    aar_commander_intent: Mapped[Optional[str]] = mapped_column(Text)   # Restated commander's intent
    aar_mission_summary: Mapped[Optional[str]] = mapped_column(Text)    # What actually happened
    aar_published_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    aar_published_by: Mapped[Optional[str]] = mapped_column(String(64))

    # Relationships
    rsvps: Mapped[list["EventRSVP"]] = relationship(back_populates="event", cascade="all, delete-orphan")
    documents: Mapped[list["EventDocument"]] = relationship(back_populates="event", cascade="all, delete-orphan")
    fragos: Mapped[list["EventFrago"]] = relationship(back_populates="event", cascade="all, delete-orphan")
    guests: Mapped[list["EventGuest"]] = relationship(back_populates="event", cascade="all, delete-orphan")
    buddy_pairs: Mapped[list["EventBuddyPair"]] = relationship(back_populates="event", cascade="all, delete-orphan")
    guard_slots: Mapped[list["EventGuardSlot"]] = relationship(back_populates="event", cascade="all, delete-orphan")
    guard_duties: Mapped[list["EventGuardDuty"]] = relationship(back_populates="event", cascade="all, delete-orphan")
    vexillations: Mapped[list["EventVexillation"]] = relationship(back_populates="event", cascade="all, delete-orphan")
    duty_assignments: Mapped[list["EventDutyAssignment"]] = relationship(back_populates="event", cascade="all, delete-orphan")
    aar_items: Mapped[list["EventAARItem"]] = relationship(back_populates="event", cascade="all, delete-orphan")

    @property
    def block_list(self) -> list[int]:
        """Parsed list of TRADOC block numbers (PP-225).

        Prefers the comma-separated training_blocks; falls back to the legacy
        single training_block int. Returns [] if none set.
        """
        if self.training_blocks:
            out = []
            for part in self.training_blocks.split(","):
                part = part.strip()
                if part.lstrip("-").isdigit():
                    out.append(int(part))
            return out
        if self.training_block is not None:
            return [self.training_block]
        return []

    def __repr__(self):
        return f"<Event {self.id}: {self.title} ({self.category}, {self.status})>"


class EventRSVP(Base):
    """RSVP and attendance record for a member at an event."""

    __tablename__ = "event_rsvps"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"))
    member_id: Mapped[int] = mapped_column(ForeignKey("members.id"))

    # RSVP status: pending, attending, declined
    status: Mapped[str] = mapped_column(String(16), default="pending")
    responded_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    auto_declined: Mapped[bool] = mapped_column(Boolean, default=False)

    # Self-reported guest count (e.g. Family Day headcount) — PP guests-in-rsvp
    guest_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    # Meal plan (FTX/MCFTX): opted in at the event's price (standard or override).
    # Required choice at RSVP time — attending members must opt in or out.
    meal_plan: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Payment tracking for meal plan. meal_payment_method: paypal | venmo | cash.
    meal_paid: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    meal_payment_method: Mapped[Optional[str]] = mapped_column(String(16))
    meal_paid_at: Mapped[Optional[datetime]] = mapped_column(DateTime)

    # Check-in (event day)
    checked_in: Mapped[bool] = mapped_column(Boolean, default=False)
    checked_in_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    checked_in_by: Mapped[Optional[str]] = mapped_column(String(64))  # NC username of S1

    # Post-event confirmed attendance
    attended: Mapped[bool] = mapped_column(Boolean, default=False)

    # First-class no-show: RSVP'd attending but did not attend (S1/Command marks
    # post-event, distinct from "attendance not yet confirmed").
    no_show: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")

    # Event-scoped extra-duty exemption (PP-324). Not a standing member-profile flag.
    immunes: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")

    # Event-scoped "don't auto-pair me" flag for battle buddies (PP-070c).
    buddy_exclude: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")

    # Audit
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relationships
    event: Mapped["Event"] = relationship(back_populates="rsvps")

    def __repr__(self):
        return f"<EventRSVP event={self.event_id} member={self.member_id} status={self.status}>"


class EventDocument(Base):
    """Document attached to an event (WARNO, OPORD, AAR, etc.)."""

    __tablename__ = "event_documents"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"))

    # Document metadata
    doc_type: Mapped[str] = mapped_column(String(16))
    # types: warno, opord, fragord, aar, annex, other
    title: Mapped[str] = mapped_column(String(128))
    file_path: Mapped[str] = mapped_column(Text)

    # Visibility: all_rsvp, attending_only, leadership, s3_only
    visibility: Mapped[str] = mapped_column(String(16), default="attending_only")

    # Audit
    uploaded_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relationships
    event: Mapped["Event"] = relationship(back_populates="documents")

    def __repr__(self):
        return f"<EventDocument {self.doc_type}: {self.title}>"


class EventFrago(Base):
    """A fragmentary order issued against an event.

    FRAGOs are inherently repeatable: a single event can accumulate FRAGO 1, 2, 3...
    as the plan changes. This deliberately does NOT reuse `Event.fragord_issued_at`
    as the source of truth -- that single timestamp column could only ever record one
    FRAGO, and captured no content, so issuing one told nobody what had changed.
    `Event.fragord_issued_at` is still maintained as a mirror of the most recent
    FRAGO's timestamp so the existing pipeline banner/chip keeps rendering unchanged.

    `number` is per-event and 1-based, assigned under a row lock on the parent event
    so two concurrent issues cannot claim the same number.
    """

    __tablename__ = "event_fragos"
    __table_args__ = (
        UniqueConstraint("event_id", "number", name="uq_event_fragos_event_number"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), index=True)

    # Per-event sequence, starting at 1 ("FRAGO 1", "FRAGO 2", ...).
    number: Mapped[int] = mapped_column(Integer)

    # What changed. `body` is the substance of the order and is required in practice;
    # it is nullable only so the pre-feature backfill row can exist without inventing text.
    subject: Mapped[str] = mapped_column(String(160))
    body: Mapped[Optional[str]] = mapped_column(Text)

    # Who issued it (NC username, matching EventDocument.uploaded_by convention).
    issued_by: Mapped[str] = mapped_column(String(64))
    issued_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    # Distribution audit -- so "did this actually reach anyone?" is answerable later.
    # email_count is NULL until the background send reports back.
    email_count: Mapped[Optional[int]] = mapped_column(Integer)
    email_failed: Mapped[Optional[int]] = mapped_column(Integer)
    talk_posted: Mapped[bool] = mapped_column(Boolean, default=False)
    notified: Mapped[bool] = mapped_column(Boolean, default=False)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    # Relationships
    event: Mapped["Event"] = relationship(back_populates="fragos")

    def __repr__(self):
        return f"<EventFrago event={self.event_id} #{self.number}: {self.subject}>"


# ─── PP-070: Ops Console Models ───────────────────────────────────────────────


class EventGuest(Base):
    """Guest pre-registration (via RSVP) or day-of walk-in — PP-070f."""

    __tablename__ = "event_guests"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"))
    rsvp_id: Mapped[Optional[int]] = mapped_column(ForeignKey("event_rsvps.id"), nullable=True)
    sponsor_id: Mapped[int] = mapped_column(ForeignKey("members.id"))

    first_name: Mapped[str] = mapped_column(String(64))
    last_name: Mapped[str] = mapped_column(String(64))

    # relation: spouse_partner, family, friend, prospect, inter_unit, other
    relation: Mapped[str] = mapped_column(String(16), default="other")

    notes: Mapped[Optional[str]] = mapped_column(Text)
    phone: Mapped[Optional[str]] = mapped_column(String(20))
    waiver_ack: Mapped[bool] = mapped_column(Boolean, default=False)
    is_walkin: Mapped[bool] = mapped_column(Boolean, default=False)
    checked_in_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    registered_by: Mapped[Optional[str]] = mapped_column(String(64))  # NC username

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    event: Mapped["Event"] = relationship(back_populates="guests")

    def __repr__(self):
        return f"<EventGuest {self.first_name} {self.last_name} event={self.event_id}>"


class EventBuddyPair(Base):
    """Battle buddy pairing — event-scoped, reciprocal — PP-070c."""

    __tablename__ = "event_buddy_pairs"
    __table_args__ = (
        UniqueConstraint("event_id", "member_a_id", name="uq_buddy_member_a"),
        UniqueConstraint("event_id", "member_b_id", name="uq_buddy_member_b"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"))
    member_a_id: Mapped[Optional[int]] = mapped_column(ForeignKey("members.id"), nullable=True)
    member_b_id: Mapped[Optional[int]] = mapped_column(ForeignKey("members.id"), nullable=True)
    guest_a_id: Mapped[Optional[int]] = mapped_column(ForeignKey("event_guests.id"), nullable=True)
    guest_b_id: Mapped[Optional[int]] = mapped_column(ForeignKey("event_guests.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    event: Mapped["Event"] = relationship(back_populates="buddy_pairs")

    def __repr__(self):
        return f"<EventBuddyPair event={self.event_id} A={self.member_a_id} B={self.member_b_id}>"


class EventGuardSlot(Base):
    """Guard duty slot configuration for an event — PP-070d."""

    __tablename__ = "event_guard_slots"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"))
    slot_number: Mapped[int] = mapped_column(Integer)
    slot_label: Mapped[Optional[str]] = mapped_column(String(32))  # e.g., "2200-0000"
    set_number: Mapped[int] = mapped_column(Integer, default=1)  # which shift set (1, 2, 3, ...)
    set_label: Mapped[Optional[str]] = mapped_column(String(64))  # e.g., "Sat 0000-0600"
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    event: Mapped["Event"] = relationship(back_populates="guard_slots")
    assignments: Mapped[list["EventGuardDuty"]] = relationship(back_populates="slot", cascade="all, delete-orphan")

    def __repr__(self):
        return f"<EventGuardSlot event={self.event_id} slot={self.slot_number} label={self.slot_label}>"


class EventGuardDuty(Base):
    """Guard duty slot assignment (member or guest → slot) — PP-070d."""

    __tablename__ = "event_guard_duty"
    __table_args__ = (
        UniqueConstraint("event_id", "slot_number", "member_id", name="uq_guard_event_slot_member"),
        UniqueConstraint("event_id", "slot_number", "guest_id", name="uq_guard_event_slot_guest"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"))
    slot_id: Mapped[Optional[int]] = mapped_column(ForeignKey("event_guard_slots.id"), nullable=True)
    slot_number: Mapped[int] = mapped_column(Integer)
    slot_label: Mapped[Optional[str]] = mapped_column(String(32))
    set_label: Mapped[Optional[str]] = mapped_column(String(64))  # denormalized set/window label for display
    member_id: Mapped[Optional[int]] = mapped_column(ForeignKey("members.id"), nullable=True)
    guest_id: Mapped[Optional[int]] = mapped_column(ForeignKey("event_guests.id"), nullable=True)
    assigned_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    event: Mapped["Event"] = relationship(back_populates="guard_duties")
    slot: Mapped[Optional["EventGuardSlot"]] = relationship(back_populates="assignments")

    def __repr__(self):
        return f"<EventGuardDuty event={self.event_id} slot={self.slot_number} member={self.member_id}>"


class EventVexillation(Base):
    """Mission team (vexillatio) — event-scoped, does NOT alter permanent assignment — PP-070e."""

    __tablename__ = "event_vexillations"
    __table_args__ = (
        UniqueConstraint("event_id", "name", name="uq_vex_event_name"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"))
    name: Mapped[str] = mapped_column(String(64))
    commander_id: Mapped[Optional[int]] = mapped_column(ForeignKey("members.id"), nullable=True)

    # field_status: in_assembly, in_field, released
    field_status: Mapped[str] = mapped_column(String(16), default="in_assembly")

    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    event: Mapped["Event"] = relationship(back_populates="vexillations")
    assignments: Mapped[list["EventVexillationAssignment"]] = relationship(
        back_populates="vexillation", cascade="all, delete-orphan"
    )

    def __repr__(self):
        return f"<EventVexillation {self.name} event={self.event_id} status={self.field_status}>"


class EventVexillationAssignment(Base):
    """Member or guest assigned to a vexillation — PP-070e."""

    __tablename__ = "event_vexillation_assignments"
    __table_args__ = (
        UniqueConstraint("event_id", "member_id", name="uq_vex_assign_member"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"))
    vexillation_id: Mapped[int] = mapped_column(ForeignKey("event_vexillations.id"))
    member_id: Mapped[Optional[int]] = mapped_column(ForeignKey("members.id"), nullable=True)
    guest_id: Mapped[Optional[int]] = mapped_column(ForeignKey("event_guests.id"), nullable=True)
    assigned_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    vexillation: Mapped["EventVexillation"] = relationship(back_populates="assignments")

    def __repr__(self):
        return f"<EventVexillationAssignment vex={self.vexillation_id} member={self.member_id}>"


class EventDutyAssignment(Base):
    """Event-scoped extra duty (KP / latrine / free-text). Does NOT alter Member.team — PP-323."""

    __tablename__ = "event_duty_assignments"
    __table_args__ = (
        UniqueConstraint("event_id", "member_id", name="uq_duty_assign_member"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), index=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("members.id"))
    duty_label: Mapped[str] = mapped_column(String(32))
    source: Mapped[str] = mapped_column(String(16), default="ad_hoc")  # ad_hoc | geo_team
    geo_team_name: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    assigned_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    event: Mapped["Event"] = relationship(back_populates="duty_assignments")

    def __repr__(self):
        return f"<EventDutyAssignment event={self.event_id} member={self.member_id} {self.duty_label}>"


class EventAARItem(Base):
    """Individual AAR observation — right/wrong/improve. PP-125."""

    __tablename__ = "event_aar_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"))
    category: Mapped[str] = mapped_column(String(16))  # 'right', 'wrong', 'improve'
    ordinal: Mapped[int] = mapped_column(Integer, default=0)  # 1-5 (display order)
    text: Mapped[str] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(64))  # NC username
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    event: Mapped["Event"] = relationship(back_populates="aar_items")

    def __repr__(self):
        return f"<EventAARItem {self.id}: {self.category} #{self.ordinal}>"
