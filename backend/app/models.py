from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# The product ceiling for a timer / alarm lookahead. Enforced by the model
# validator here (source of truth), by the voice tool-argument check, and by the
# touch dial. Overridable via ``MISSION_CONTROL_TIMER_MAX_SECONDS`` but documented
# as the ceiling.
TIMER_MAX_SECONDS = 21_600  # six hours
# Guard against a 0 / near-0 timer; storage resolution is one second.
TIMER_MIN_SECONDS = 5


class CalendarColor(StrEnum):
    coral = "coral"
    ocean = "ocean"
    gold = "gold"
    fern = "fern"
    violet = "violet"


class CalendarSource(StrEnum):
    """Which kind of account a household calendar comes from.

    Drives the small provider badge the kiosk shows next to a person's name
    (e.g. an Outlook mark after "Travis"). ``mock`` renders no badge.
    """

    mock = "mock"
    outlook = "outlook"
    google = "google"


class HouseholdCalendar(BaseModel):
    id: str = Field(min_length=1)
    # The raw account name — an email local-part, a UPN prefix, or a mock label.
    # Kept as a stable identifier and the last-resort display fallback.
    name: str = Field(min_length=1)
    # A natural personal name for the account holder, resolved by the provider
    # (given/first name > full name > ``name``). This is what people-facing
    # surfaces show and what the voice assistant speaks. Defaults to ``name``
    # when the provider cannot resolve anything better.
    display_name: str = ""
    color: CalendarColor
    source: CalendarSource = CalendarSource.mock
    enabled: bool = True
    # False for a non-primary calendar — a shared calendar, "Holidays", or
    # anything else an Outlook account carries alongside its default one. Every
    # provider always emits one primary ``HouseholdCalendar`` per connected
    # account (``is_primary=True``, ``enabled=True``); anything else it lists is
    # additive and opt-in, so ``enabled`` there instead reflects whether a
    # household member has turned it on (see ``app/calendar/secondary.py`` and
    # ``PUT /api/calendar/calendars``) — off until they do.
    is_primary: bool = True
    # For a non-primary calendar, the ``id`` of the primary calendar it belongs
    # to — lets the kiosk group "extra calendars" under the account they came
    # from. ``None`` for a primary calendar.
    account_id: str | None = None

    @model_validator(mode="after")
    def _fill_display_name(self) -> "HouseholdCalendar":
        if not self.display_name:
            self.display_name = self.name
        return self


class EventCategory(BaseModel):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    # The category's display colour, resolved from the provider (e.g. an Outlook
    # master-category swatch) to a concrete ``#rrggbb`` the frontend renders
    # directly. Names stay authoritative; unknown colours degrade to a neutral hex.
    color: str = Field(pattern=r"^#[0-9a-fA-F]{6}$")


class CalendarEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1)
    calendar_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    starts_at: datetime
    ends_at: datetime
    location: str | None = None
    all_day: bool = False
    categories: list[EventCategory] = Field(default_factory=list)

    @model_validator(mode="after")
    def end_follows_start(self) -> "CalendarEvent":
        if self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at")
        if self.all_day and (
            self.starts_at.time() != datetime.min.time()
            or self.ends_at.time() != datetime.min.time()
        ):
            raise ValueError("all-day events must use midnight boundaries")
        return self


class CalendarRange(BaseModel):
    starts_on: date
    ends_on: date

    @model_validator(mode="after")
    def end_follows_start(self) -> "CalendarRange":
        if self.ends_on < self.starts_on:
            raise ValueError("ends_on must not precede starts_on")
        return self


class CalendarSnapshot(BaseModel):
    calendars: list[HouseholdCalendar]
    events: list[CalendarEvent]
    range: CalendarRange


class TimerState(StrEnum):
    running = "running"
    paused = "paused"
    fired = "fired"
    dismissed = "dismissed"


class Timer(BaseModel):
    """A single countdown timer.

    A timer is a *duration* counting down to an absolute ``fires_at`` (naive local
    time, per ``AGENTS.md``). ``duration_seconds`` is redundant with
    ``fires_at - created_at`` but is stored so the UI can render "45:00 timer"
    without recomputing.

    The store — not the model — enforces the single-active-timer rule.
    """

    id: str = Field(min_length=1)
    label: str | None = None
    created_at: datetime
    fires_at: datetime
    duration_seconds: int = Field(ge=TIMER_MIN_SECONDS, le=TIMER_MAX_SECONDS)
    state: TimerState = TimerState.running
    # Frozen countdown carried only while ``state`` is ``paused``: the seconds
    # that were left when the timer was paused. ``fires_at`` is stale in that
    # state (it is not counting down) — surfaces read this instead. ``None`` for
    # every other state.
    remaining_seconds: int | None = Field(default=None, ge=0, le=TIMER_MAX_SECONDS)

    @model_validator(mode="after")
    def _consistent(self) -> "Timer":
        if self.fires_at <= self.created_at:
            raise ValueError("fires_at must be after created_at")
        expected = self.created_at + timedelta(seconds=self.duration_seconds)
        # Tolerate sub-second drift from serialisation rounding.
        if abs((self.fires_at - expected).total_seconds()) > 1:
            raise ValueError("fires_at must equal created_at + duration_seconds")
        if self.state is TimerState.paused and self.remaining_seconds is None:
            raise ValueError("a paused timer must carry remaining_seconds")
        return self


class TimerCreateRequest(BaseModel):
    duration_seconds: int = Field(ge=TIMER_MIN_SECONDS, le=TIMER_MAX_SECONDS)
    label: str | None = None


class TimerExtendRequest(BaseModel):
    add_seconds: int = Field(gt=0, le=TIMER_MAX_SECONDS)


class TimerMutationResult(BaseModel):
    """Returned by ``POST /api/timers`` and carried on the broadcast so every
    surface can say what (if anything) the new timer replaced."""

    timer: Timer
    replaced: Timer | None = None


# -- Lists (grocery, for now) ------------------------------------------------
# One household list, server-created on first run with this id. The store keys
# lists by id so named lists later are config + a picker, not a rewrite. See
# docs/lists-plan.md.
GROCERY_LIST_ID = "grocery"
LIST_ITEM_NAME_MAX = 200


class ListItemSource(StrEnum):
    voice = "voice"
    touch = "touch"


class ListItem(BaseModel):
    """One line on a household list. ``checked`` is "we got it" — a distinct
    state from removal; a checked item stays on the list, struck through."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=LIST_ITEM_NAME_MAX)
    note: str | None = None
    checked: bool = False
    added_at: datetime
    checked_at: datetime | None = None
    source: ListItemSource = ListItemSource.touch

    @model_validator(mode="after")
    def _checked_consistency(self) -> "ListItem":
        if self.checked and self.checked_at is None:
            raise ValueError("a checked item must carry checked_at")
        if not self.checked and self.checked_at is not None:
            raise ValueError("an unchecked item must not carry checked_at")
        return self


class GroceryList(BaseModel):
    id: str = Field(min_length=1)
    title: str = Field(min_length=1, default="Grocery")
    items: list[ListItem] = Field(default_factory=list)
    updated_at: datetime
    # Distinct item names added in the past (most-recent first, capped) — powers
    # the touch quick-add grid so common items need no keyboard. Persisted with
    # the list; survives a clear.
    recent_names: list[str] = Field(default_factory=list)


class ListItemCreateRequest(BaseModel):
    """Add one item (``name``) or several at once (``names``, from "eggs, bread
    and butter"). At least one non-blank name is required."""

    name: str | None = None
    names: list[str] | None = None
    note: str | None = None
    source: ListItemSource = ListItemSource.touch

    @model_validator(mode="after")
    def _has_a_name(self) -> "ListItemCreateRequest":
        if not self.resolved_names():
            raise ValueError("provide a non-blank name or names")
        return self

    def resolved_names(self) -> list[str]:
        raw = list(self.names) if self.names else ([self.name] if self.name else [])
        return [n.strip() for n in raw if n and n.strip()]


class ListItemUpdateRequest(BaseModel):
    checked: bool | None = None
    name: str | None = None
    note: str | None = None


class ListClearScope(StrEnum):
    checked = "checked"
    all = "all"


class ListClearRequest(BaseModel):
    scope: ListClearScope = ListClearScope.checked


class ListRestoreRequest(BaseModel):
    """Re-insert items removed by a clear / remove — the Undo path."""

    items: list[ListItem]


class ListReorderRequest(BaseModel):
    """A household member dragged the list into a custom order. ``item_ids`` is
    the desired order; ids not listed keep their current relative position after
    the listed ones (so the kiosk can send just the reordered 'to get' section)."""

    item_ids: list[str]


class ListMutationResult(BaseModel):
    """Returned by every mutating list endpoint. ``removed`` powers an on-screen
    "Cleared N · Undo"; ``added`` / ``already_present`` let a voice reply say
    exactly what happened."""

    list: GroceryList
    removed: list[ListItem] = Field(default_factory=list)
    added: list[str] = Field(default_factory=list)
    already_present: list[str] = Field(default_factory=list)


NOTE_TEXT_MAX = 280


class Note(BaseModel):
    """One touch-created sticky note in the Home notes pane. ``x``/``y`` are the
    note's centre as a 0-1 fraction of the notes pane viewport (not pixels), so
    the layout survives a resize; the frontend clamps drags so some part of the
    note always stays in-bounds. ``z`` is a monotonically increasing stacking
    order — the most recently created/moved/edited note is always on top."""

    id: str = Field(min_length=1)
    text: str = Field(min_length=1, max_length=NOTE_TEXT_MAX)
    x: float = Field(ge=0.0, le=1.0, default=0.5)
    y: float = Field(ge=0.0, le=1.0, default=0.5)
    z: int = 0
    created_at: datetime
    updated_at: datetime


class NoteCreateRequest(BaseModel):
    text: str = Field(min_length=1, max_length=NOTE_TEXT_MAX)
    x: float = Field(ge=0.0, le=1.0, default=0.5)
    y: float = Field(ge=0.0, le=1.0, default=0.5)


class NoteUpdateRequest(BaseModel):
    """A touch drag sends only ``x``/``y``; the edit dialog sends only ``text``
    (content replacement is additive — see ``app/notes.py``); either may be sent
    together. All are optional so a single PATCH covers both interactions."""

    text: str | None = Field(default=None, min_length=1, max_length=NOTE_TEXT_MAX)
    x: float | None = Field(default=None, ge=0.0, le=1.0)
    y: float | None = Field(default=None, ge=0.0, le=1.0)


class NoteTranscription(BaseModel):
    """The result of one push-to-talk dictation for a note's text field."""

    text: str


# Own switch from ``VoiceProviderId`` — see ``app/config.py``'s
# ``notes_stt_provider`` comment: a "record -> transcribe -> fill a text
# field" interaction never opens a conversational Live/realtime session.
# "gemini" is a plain one-shot ``google.genai`` ``generate_content``
# transcription call (text out, no session); "local" is the on-device
# ``SpeechRecognizer`` shared with the local voice pipeline; "azure" streams
# to a real-time Azure Speech continuous-recognition session
# (``WS /api/notes/dictate/azure``) and is the only one that reports interim
# text while the person is still speaking; "disabled" hides the mic
# affordance entirely.
NotesSttProviderId = Literal["gemini", "local", "azure", "disabled"]


class NotesSttProviderInfo(BaseModel):
    """One notes-dictation provider, for the Settings picker."""

    id: NotesSttProviderId
    label: str
    configured: bool


class NotesSttConfig(BaseModel):
    """Which notes-dictation provider is active, and which others it could
    switch to. Served by ``GET /api/notes/stt-config``; ``PUT`` swaps the
    effective provider (process-memory, reverts on restart) — the same
    bake-off shape as ``VoiceConfig``, but for the notes mic only.
    """

    provider: NotesSttProviderId
    providers: list[NotesSttProviderInfo]


class NotesSttConfigUpdate(BaseModel):
    """``PUT /api/notes/stt-config`` body."""

    provider: NotesSttProviderId


# -- Privacy mode ----------------------------------------------------------
# One household-global flag that does two things at once: it tells the kiosk to
# redact schedule / list specifics for a houseguest, and it is a hard read-only
# gate over every mutating endpoint. Entered from the kiosk with no secret; left
# only by entering the configured PIN on the on-screen keypad. Backed by
# ``app/privacy.py``, persisted, broadcast over ``/api/ws``. Social/glance
# barrier, not a security control. See ``docs/privacy-mode-plan.md``.


class PrivacyState(BaseModel):
    locked: bool = False
    # naive local, per the time-handling rule; ``None`` while unlocked. Advisory —
    # the kiosk uses it for a quiet "Privacy since 7:12pm" note.
    since: datetime | None = None
    # True only when an unlock PIN is configured. With none, the kiosk hides the
    # entry affordances and ``POST /api/privacy/lock`` 409s — you must be able to
    # get out of a state you can get into.
    available: bool = False


class PrivacyUnlockRequest(BaseModel):
    pin: str = Field(min_length=1, max_length=16)


# -- Host colocation & the physical display -------------------------------
# Capabilities that only exist when the backend and the kiosk browser run on the
# same physical host (it owns the attached panel, the webcam, the OS power
# policy). One structural assertion — ``MISSION_CONTROL_HOST_LOCAL_DISPLAY`` —
# gates all of them; see ``app/host.py`` and ``docs/display-dimming-plan.md``.


class HostCapabilities(BaseModel):
    """What this deployment can do that depends on backend/frontend colocation.

    Served by ``GET /api/capabilities`` (always safe to call). ``host_local_camera``
    (``docs/camera-support-plan.md``) is the same seam as ``host_local_display``,
    applied to the local webcam instead of the panel.
    """

    host_local_display: bool
    host_local_camera: bool


class HouseholdLocation(BaseModel):
    """Where the household is, for sunrise/sunset (``GET /api/location``).

    Both null when ``MISSION_CONTROL_LATITUDE`` / ``_LONGITUDE`` are unset.
    """

    latitude: float | None = None
    longitude: float | None = None


DisplayMechanism = Literal["wmi", "ddcci", "none"]


class DisplayState(BaseModel):
    """Live state of the physical wall panel's brightness.

    ``brightness`` is the current target (0-100). ``reference_brightness`` is the
    level night mode restores to — captured the moment night mode is switched on.
    ``mechanism`` is the effector actually in use (``none`` on any host that is
    not colocated, or when the probe found nothing that moves the panel).
    Pushed on ``/api/ws`` as ``ApplicationMessage.display`` on every change and on
    connect, mirroring :class:`PrivacyState`.
    """

    brightness: int
    reference_brightness: int
    night_mode: bool = False
    mechanism: DisplayMechanism = "none"
    # True when MISSION_CONTROL_HOST_LOCAL_DISPLAY is set — the backend asserts it
    # owns the attached panel. ``mechanism`` can still be ``none`` if the probe
    # failed (surfaced in ``last_error``).
    colocated: bool = False
    available: bool = False
    last_error: str | None = None


class DisplayConfigUpdate(BaseModel):
    """``PUT /api/display`` body. Set ``brightness``, ``night_mode``, or both;
    an empty body is a 422. An explicit ``brightness`` leaves night mode."""

    brightness: int | None = Field(default=None, ge=0, le=100)
    night_mode: bool | None = None

    @model_validator(mode="after")
    def _at_least_one(self) -> "DisplayConfigUpdate":
        if self.brightness is None and self.night_mode is None:
            raise ValueError("set brightness, night_mode, or both")
        return self


# -- Presence ---------------------------------------------------------------
# The provider-neutral presence-signal contract shared by the local webcam and
# any future ambient/remote source (``docs/presence-module-plan.md``). Pure
# data; the aggregator and sources that implement the contract live in
# ``app/presence/``, per the repo's "models.py is the contract" rule.


class PresenceSignalKind(StrEnum):
    # A discrete "someone just interacted" pulse — no standing presence claim
    # (touch, voice, a timer pulse, wake-word activation).
    activity = "activity"
    # A continuous claim: someone is / isn't there now.
    presence = "presence"
    # A transient pulse, weaker than ``presence`` — no standing state implied.
    # This MVP's local-camera detector emits only this kind: it flags a raw
    # frame-to-frame change without confirming a person is what moved
    # (``docs/camera-support-plan.md``'s actual person detector is a later step).
    motion = "motion"
    zone_entry = "zone_entry"  # a person/device entered a named zone
    zone_exit = "zone_exit"  # a person/device left a named zone


class PresenceScope(BaseModel):
    """``kiosk`` is this device and is the only scope allowed to drive display
    sleep/wake; ``zone:<name>`` is anywhere else with household meaning (an
    outside camera, a future geofence) and is advisory only. Frozen so it can
    key a dict (``PresenceAggregator`` keeps one ``PresenceState`` per scope)."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["kiosk", "zone"]
    id: str = Field(min_length=1)  # "kiosk" for kind="kiosk"; "front_door", … for "zone"


class PresenceSignal(BaseModel):
    """One observation from a presence source, passed to
    ``PresenceAggregator.observe()``. See ``docs/presence-module-plan.md`` for
    the full contract (in-process sources call ``observe()`` directly; the one
    out-of-process source — a future geofence — would use
    ``POST /api/presence/signal``, not yet built)."""

    source_id: str = Field(min_length=1)  # "touch" | "voice" | "local_camera" | …
    scope: PresenceScope
    kind: PresenceSignalKind
    value: bool | None = None  # presence: True=present; zone_entry/exit: always True
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    detail: str | None = None  # short human-readable extra (rarely shown)
    observed_at: datetime  # naive local time, converted at the source boundary

    @model_validator(mode="after")
    def _presence_carries_a_value(self) -> "PresenceSignal":
        if self.kind is PresenceSignalKind.presence and self.value is None:
            raise ValueError("a 'presence' signal must carry a boolean value")
        return self


class PresenceState(BaseModel):
    """The aggregator's current best-effort claim for one scope."""

    scope: PresenceScope
    present: bool
    last_signal_at: datetime | None = None
    last_activity_at: datetime | None = None  # most recent `activity`-kind pulse


class ActivitySource(StrEnum):
    touch = "touch"
    voice = "voice"
    wake_word = "wake_word"
    timer = "timer"


class PresenceActivityRequest(BaseModel):
    """``POST /api/presence/activity`` body."""

    source: ActivitySource


class PresenceSettings(BaseModel):
    """Effective presence configuration, part of ``PresenceDiagnostics``."""

    enabled: bool
    inactivity_timeout_seconds: int
    confidence_threshold: float
    inference_interval_ms: int
    camera_device: str | None
    motion_min_area_ratio: float
    motion_max_area_ratio: float


CameraStatus = Literal["ok", "absent", "disconnected", "error", "disabled"]


class PresenceDiagnostics(BaseModel):
    """``GET /api/presence`` response: effective config + live kiosk-scope state."""

    settings: PresenceSettings
    kiosk_state: PresenceState
    detector_available: bool
    camera_status: CameraStatus
    # Placeholder until display-policy integration (camera-support-plan.md step 3)
    # lands; always False until then.
    display_mechanism_available: bool


# -- Eufy camera clip gallery ------------------------------------------------
# On-demand review of recent eufy camera clips — thumbnails in recency order,
# tap to play. Provider-neutral: the `eufy-security-client` vocabulary (device
# serials, `record_id`, `storage_path`/`cipher_id`) is mapped to `StoredClip` at
# the `app/eufy/` boundary and never reaches this model or the frontend. See
# docs/eufy-sdk-integration.md. Ambient events (motion/person/doorbell banners,
# contact-sensor exceptions) are a separate, not-yet-built capability the same
# doc designs — this is only the clip-review surface.

EufySourceStatus = Literal["connected", "connecting", "needs_signin", "disabled", "error"]


class StoredClip(BaseModel):
    """One retrievable local-storage recording, newest-first in the gallery.

    ``clip_id`` is opaque to every caller outside ``app/eufy/`` (it wraps the
    device serial + the station's local ``record_id``); the frontend never
    parses it, only round-trips it to the thumbnail/video endpoints.
    ``approx_duration_seconds`` is estimated from the station's frame count at
    an assumed frame rate (the true rate is only known once a download starts)
    — treat it as a rough label, not a precise duration.
    """

    clip_id: str = Field(min_length=1)
    camera_id: str = Field(min_length=1)  # opaque; the device serial
    camera_name: str = Field(min_length=1)
    occurred_at: datetime  # naive local time — converted at the app/eufy boundary
    approx_duration_seconds: float | None = None
    has_thumbnail: bool = True


class CameraGallerySnapshot(BaseModel):
    """``GET /api/household`` response: the clip-review gallery's current state."""

    clips: list[StoredClip] = Field(default_factory=list)  # newest first, bounded
    source_status: EufySourceStatus
    cameras_online: bool


class PhotoItem(BaseModel):
    """One photo in the household photo stream (docs/photo-stream-plan.md).

    ``id`` is the provider's opaque item id; ``version`` changes whenever the
    cached bytes change (the provider's content tag), so the kiosk can use it as
    a cache-buster on ``GET /api/photos/{id}``. ``taken_at`` is naive local time
    like every other domain datetime, or ``None`` when the photo has no EXIF date.
    """

    id: str
    name: str
    width: int | None = None
    height: int | None = None
    taken_at: datetime | None = None
    version: str
    bytes: int = 0
    # Display/detail metadata, all best-effort (absent on many photos).
    # ``caption`` is the owner's own OneDrive caption; ``place`` a short
    # "Locality, Country" and ``place_detail`` the full resolved place name.
    caption: str | None = None
    place: str | None = None
    place_detail: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    camera_make: str | None = None
    camera_model: str | None = None
    f_number: float | None = None
    exposure_seconds: float | None = None
    iso: int | None = None
    focal_length_mm: float | None = None
    tags: list[str] = Field(default_factory=list)
    added_at: datetime | None = None
    original_type: str | None = None
    original_bytes: int | None = None
    # Kiosk override (app/photos/overrides.py), set per snapshot — never stored
    # in the cache. Hidden photos stay cached but leave the slideshow.
    hidden: bool = False


PhotoStreamStatus = Literal["disabled", "starting", "ok", "needs_sign_in", "error"]


class PhotoOverrideRequest(BaseModel):
    hidden: bool


class PhotoStreamSnapshot(BaseModel):
    enabled: bool
    status: PhotoStreamStatus
    photos: list[PhotoItem] = Field(default_factory=list)
    last_sync: datetime | None = None
    # Short human-safe reason for a non-ok status; never a raw provider error.
    detail: str | None = None


# -- To Do tasks (docs/todo-integration-plan.md) ----------------------------
# Provider-neutral, read-only. Tasks are never part of CalendarSnapshot: they
# have their own route, push, and UI (issue #5: never mixed into the calendar).


class TaskStatus(StrEnum):
    not_started = "not_started"
    in_progress = "in_progress"
    completed = "completed"
    waiting = "waiting"
    deferred = "deferred"


class TaskImportance(StrEnum):
    low = "low"
    normal = "normal"
    high = "high"


class TaskList(BaseModel):
    id: str = Field(min_length=1)
    name: str
    # The owning account's HouseholdCalendar.id, so a task takes the same person
    # colour (and the viewer's per-calendar remap) as that member's events.
    owner_id: str = Field(min_length=1)
    is_shared: bool = False
    # False for a list someone else shared with this account. A shared list shows
    # under every member who can see it; the owner's copy wins de-duplication.
    is_owner: bool = True
    is_default: bool = False


class TaskItem(BaseModel):
    id: str = Field(min_length=1)
    list_id: str = Field(min_length=1)
    title: str
    status: TaskStatus = TaskStatus.not_started
    importance: TaskImportance = TaskImportance.normal
    # The household-local due *date*; To Do due dates carry no meaningful time.
    due_on: date | None = None
    completed_at: datetime | None = None
    category: EventCategory | None = None
    checklist_total: int = 0
    checklist_done: int = 0
    has_note: bool = False
    # Shared lists only, best effort (app/todo/assignments.py): display names as
    # To Do shows them. ``None`` = unassigned, unknown, or the source is down.
    assignee_name: str | None = None
    created_by_name: str | None = None


TaskSyncStatus = Literal["ok", "stale", "needs_sign_in", "disabled"]


class TaskSnapshot(BaseModel):
    lists: list[TaskList] = Field(default_factory=list)
    tasks: list[TaskItem] = Field(default_factory=list)
    synced_at: datetime | None = None
    status: TaskSyncStatus = "disabled"
    error: str | None = None


class ApplicationMessage(BaseModel):
    type: str
    message: str
    snapshot: CalendarSnapshot | None = None
    # Timer pushes reuse this envelope (see docs/timer-plan.md, open question O6):
    # ``timers`` is the full current list for reconciliation, ``timer`` is the one
    # that just changed, ``replaced`` names a silently-replaced timer.
    timers: list[Timer] | None = None
    timer: Timer | None = None
    replaced: Timer | None = None
    # List pushes reuse it too (docs/lists-plan.md O3 — keep the type, don't add a
    # bus): ``lists`` is the full current set for reconciliation, ``list`` is the
    # one that changed, ``removed`` carries the items a clear / remove took off so
    # every screen can offer the same on-screen Undo.
    lists: list[GroceryList] | None = None
    removed: list[ListItem] | None = None
    # Privacy mode reuses it too: ``privacy`` is the current PrivacyState, pushed
    # on every lock / unlock and sent on connect for reconciliation.
    privacy: PrivacyState | None = None
    # The physical display reuses it too: ``display`` is the current DisplayState,
    # pushed on every brightness / night-mode change and sent on connect.
    display: DisplayState | None = None
    # The eufy clip gallery reuses it too: ``camera_clips`` is the full current
    # (bounded, newest-first) clip list for reconciliation, pushed on every
    # change and on connect; ``camera_status`` is the source's connection state.
    camera_clips: list[StoredClip] | None = None
    camera_status: str | None = None
    # The photo stream reuses it too: ``photos`` is the full current snapshot,
    # pushed after a sync round that changed something (docs/photo-stream-plan.md).
    photos: PhotoStreamSnapshot | None = None
    # To Do tasks reuse it too: ``tasks`` is the full current TaskSnapshot,
    # pushed when a sync changes anything and sent on connect.
    tasks: TaskSnapshot | None = None
    # Keep ``list`` last: ``list: … = None`` binds the name in the class body, which
    # would shadow the ``list`` builtin for any annotation evaluated after it.
    list: GroceryList | None = None


class VoiceTokenRequest(BaseModel):
    """Optional hints from the kiosk when it asks for a voice token.

    ``surface`` identifies the requesting screen. It is unused today (one kiosk),
    but is accepted now so a future multi-screen setup can route a spoken command
    to a specific display without an API change.

    The backend may run in UTC, so the assistant's "today" is stamped from the
    kiosk's own clock: ``client_time`` is the local wall-clock time as an ISO
    string without offset (e.g. ``2026-09-05T23:30:00``) and ``timezone`` is the
    IANA name (e.g. ``America/Los_Angeles``) used only as a label.
    """

    surface: str | None = None
    timezone: str | None = None
    client_time: str | None = None


# Who detects end-of-speech for a turn, and therefore how the shared kiosk turn
# state machine behaves. Negotiated per provider on the grant; see
# ``docs/voice-provider-bakeoff-plan.md`` -> "End-of-speech ownership".
#
# * ``client``   — the provider has no usable end-of-speech detection (or the
#   operator switched it off). The kiosk's own mic-RMS silence detector, the
#   ``MAX_LISTEN_MS`` cap, and the explicit Stop tap are the whole endpointer,
#   and the kiosk brackets the turn with explicit activity markers. The default,
#   applied whenever a provider declares nothing suitable.
# * ``hybrid``   — the provider runs a VAD (for streaming ASR, or because its
#   echo canceller requires one) and emits ``speech-started`` / ``speech-stopped``
#   but does not create the response. The kiosk takes ``speech-stopped`` as the
#   primary end-of-speech signal, keeps the mic-RMS detector as a longer-hold
#   backstop, and still sends a finalise marker so the reply is requested
#   deterministically.
# * ``provider`` — the provider fully owns end-of-speech *and* response
#   triggering (its VAD with ``create_response`` on). The kiosk runs no mic-RMS
#   endpointing (only the safety cap + Stop tap) and sends no finalise marker.
#   A declared seam; no current contestant uses it.
Endpointing = Literal["client", "hybrid", "provider"]


VoiceProviderId = Literal[
    "gemini",
    "azure_voice_live",
    "azure_openai_realtime",
    "azure_openai_realtime_mini",
    # The local-first / hybrid pipeline: on-device STT + intent/entity
    # interpretation, cloud only for genuine reasoning. See
    # app/voice/local/ and docs/local-voice-plan.md.
    "local",
]


# Wake-word ("Mission Control") detection back end. Deliberately orthogonal to
# ``VoiceProviderId`` — the wake phrase and the conversational turn it opens are
# chosen independently (AGENTS.md -> "Wake word"). ``openwakeword`` is the local
# ONNX detector that runs entirely in the kiosk browser (the default);
# ``azure`` streams 16 kHz mic audio to the backend, which spots the phrase
# offline with the native Speech SDK against an Azure custom-keyword ``.table``.
#
# The on-device **Invoke gate** is NOT one of these — it is an *additive* first
# stage that sits in front of whichever detector is selected (see
# ``invoke_gate_enabled`` on :class:`WakeWordConfig` and ``wakeword/MC_INTEGRATION.md``).
WakeProviderId = Literal["openwakeword", "azure"]


class VoiceToken(BaseModel):
    """A short-lived, constrained session grant for the kiosk browser.

    For ``gemini`` (today the only implemented provider) this carries a Gemini
    Live ephemeral token; the browser opens the Live session directly with it and
    the Gemini API key stays on the backend. ``expires_at`` is when a session
    must have *started* by. As the bake-off adds providers whose grants look
    different (an Azure ephemeral key + endpoint, or a relay ticket), this model
    grows provider-specific blocks; ``provider`` says which one applies.
    """

    provider: VoiceProviderId = "gemini"
    token: str
    expires_at: datetime
    model: str
    # The API version the token was minted with. The browser must open its Live
    # connection on the same version, so it is told rather than left to guess —
    # a silent mismatch here is what produced `code 1008 "... not found for API
    # version ..."` during the 2026-09 debugging.
    api_version: str = "v1beta"
    # Who detects end-of-speech for a turn (see ``Endpointing``). ``client`` (the
    # default) means the kiosk disables the provider VAD and brackets the turn
    # itself; ``hybrid`` means the provider VAD runs and the kiosk endpoints on
    # its ``speech-stopped`` with a mic-RMS backstop; ``provider`` means the
    # provider owns the whole boundary. Replaces the old ``manual_activity`` bool.
    endpointing: Endpointing = "client"
    surface: str | None = None


class VoiceProviderInfo(BaseModel):
    """One conversational voice provider, for the Settings picker."""

    id: VoiceProviderId
    label: str
    implemented: bool
    configured: bool


class VoiceConfig(BaseModel):
    """Which conversational voice provider the kiosk is using, and which others it
    could switch to. Served by ``GET /api/voice/config``; ``PUT`` swaps the
    effective provider for the bake-off (process-memory, reverts on restart).
    """

    enabled: bool
    provider: VoiceProviderId
    providers: list[VoiceProviderInfo]
    # Amplitude gain (dB) the kiosk applies to captured microphone audio before
    # wake-word detection and before streaming to the provider; 0 disables it.
    # A property of the shared browser capture pipeline, not of any one provider,
    # delivered here because this endpoint is always safe to call. See
    # ``Settings.mic_input_gain_db``.
    mic_input_gain_db: float
    # Wi-Fi speaker output to the Invoke. ``invoke_speaker_configured`` is true
    # once an Invoke host is known (``MISSION_CONTROL_INVOKE_SPEAKER_HOST`` or the
    # shared Invoke-gate host); Settings then offers "Invoke" beside "This
    # screen" in the output picker and, when chosen, the kiosk streams its output
    # bus to ``WS /api/voice/speaker``. Host / port are informational for
    # Settings diagnostics. The choice itself is per-browser (localStorage), like
    # the microphone choice — there is no backend setting for it.
    invoke_speaker_configured: bool = False
    invoke_speaker_host: str = ""
    invoke_speaker_audio_port: int = 5006


class VoiceConfigUpdate(BaseModel):
    """``PUT /api/voice/config`` body."""

    provider: VoiceProviderId


class WakeProviderInfo(BaseModel):
    """One wake-word detection back end, for the Settings picker (parallels
    :class:`VoiceProviderInfo`)."""

    id: WakeProviderId
    label: str
    implemented: bool
    configured: bool


class WakeWordConfig(BaseModel):
    """Runtime configuration for the kiosk's wake-word detector.

    Served by ``GET /api/voice/wake-config`` (LAN-gated); ``PUT`` swaps the
    effective ``provider`` for the bake-off (process-memory, reverts on
    restart). ``openwakeword`` detection runs in the browser against local ONNX
    assets served from ``models_base_url``; ``azure`` detection runs on the
    backend (see :mod:`app.voice.wake_azure`). ``enabled`` is true only when
    both ``MISSION_CONTROL_WAKE_WORD_ENABLED`` and
    ``MISSION_CONTROL_VOICE_ENABLED`` are set — wake word with no voice turn to
    open would do nothing.
    """

    enabled: bool
    phrase: str
    threshold: float
    cooldown_ms: int
    provider: WakeProviderId
    providers: list[WakeProviderInfo]
    # openWakeWord (browser) assets. Unused by the ``azure`` provider, which
    # loads its ``.table`` on the backend and never hands a model to the kiosk.
    model_path: str
    models_base_url: str
    # The on-device **Invoke gate** — an *additive* first stage in front of the
    # selected ``provider`` (not a provider itself). ``invoke_gate_enabled``
    # (**default off**) turns it on: the kiosk opens the control bridge
    # (``WS /api/voice/wake/invoke``), the Invoke only streams real room audio
    # after its loose on-device KWS fires, and the selected detector re-checks
    # that audio before an activation. ``invoke_gate_configured`` is true once
    # ``MISSION_CONTROL_WAKE_WORD_INVOKE_GATE_HOST`` is set (else the toggle is
    # hidden). Host / ports are informational for Settings diagnostics.
    invoke_gate_configured: bool = False
    invoke_gate_enabled: bool = False
    invoke_gate_host: str = ""
    invoke_gate_audio_port: int = 5004
    invoke_gate_control_port: int = 5005
    # Cascade stage 1: episodes peaking at or above this are reported to
    # ``POST /api/voice/wake/candidate`` (logging + optional capture only).
    candidate_threshold: float = 0.3


class WakeConfigUpdate(BaseModel):
    """``PUT /api/voice/wake-config`` body (parallels :class:`VoiceConfigUpdate`).

    A request may set the detection ``provider``, the ``invoke_gate_enabled``
    switch, or both. Both are process-memory overrides (revert on restart).
    """

    provider: WakeProviderId | None = None
    invoke_gate_enabled: bool | None = None


class VoiceDebugCapture(BaseModel):
    """One retained voice activation, uploaded by the kiosk for on-disk debugging
    (``POST /api/voice/debug/capture``, LAN-gated).

    ``wav_base64`` is a complete headered RIFF/PCM16 mono WAV — the exact audio
    the kiosk streamed to the speech provider for the turn (the pre-roll for a
    wake activation, then the live mic; from the first mic chunk for
    push-to-talk). The backend writes it verbatim with a ``.json`` sidecar of the
    remaining fields; it never reaches a provider.
    """

    wav_base64: str
    sample_rate: int
    started_at: datetime | None = None
    provider: str | None = None
    model: str | None = None
    via_wake: bool = False
    preroll_chunks: int = 0
    mic_chunks: int = 0
    seconds: float = 0.0
    outcome: str | None = None
    failure_kind: str | None = None
    transcript: dict[str, str] | None = None
    # Tool calls the model made this turn: ``{name, args, result}`` each.
    tool_calls: list[dict[str, Any]] | None = None
    # The wake candidate that opened this turn (``WakeCandidate.id``), joining
    # this capture to its wake clip.
    wake_candidate_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9]{1,40}$")
    # How the turn was stopped early, if it was: ``voice`` ("never mind") or
    # ``tap`` (Stop on an empty wake turn), and seconds after the reply's first
    # audio (None: before any reply). Feeds the wake clip's weak label.
    stop_kind: Literal["voice", "tap"] | None = None
    stop_after_reply_s: float | None = None
    # One end-of-speech record for the turn (``useVoiceSession``): end reason and
    # ms offsets from the live-mic handoff for the last gate crossing, provider
    # VAD starts/stops (with their input-audio offsets), the final transcript,
    # the turn end and the reply's first audio. Diagnostics only; free-form so
    # the kiosk can add a field without a backend change.
    endpoint: dict[str, Any] | None = Field(default=None, max_length=40)


class VoiceMicDiagnostic(BaseModel):
    """One microphone-stream event from the kiosk (``POST /api/voice/debug/mic``):
    which device and settings the browser actually bound, so per-page-load
    capture differences show up in the voice trace."""

    event: str = Field(min_length=1, max_length=40)
    details: dict[str, str | int | float | bool | None] = Field(default_factory=dict, max_length=40)


class WakeCandidate(BaseModel):
    """One stage-1 wake candidate from the kiosk (``POST /api/voice/wake/candidate``):
    a detector episode that peaked at or above the candidate threshold, whether
    or not it fired, with its audio for the optional offline capture."""

    provider: str = Field(min_length=1, max_length=40)
    peak: float = Field(ge=0, le=1)
    threshold: float = Field(ge=0, le=1)
    fired: bool
    # Base64 PCM16, 16 kHz mono — about 2.5 s; capped at ~5 s.
    pcm: str = Field(default="", max_length=220_000)
    # Kiosk-minted id, repeated on the verdict request and the turn's debug
    # capture so the clip, its gate verdict and its session join directly.
    id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9]{1,40}$")
    # The episode's per-frame detector scores (2 decimals), oldest first.
    scores: list[float] | None = Field(default=None, max_length=128)


class WakeVerdictRequest(BaseModel):
    """A wake fire asking whether to open a turn (``POST /api/voice/wake/verdict``)."""

    provider: str = Field(min_length=1, max_length=40)
    score: float = Field(ge=0, le=1)
    # The kiosk was playing its own reply when the detector fired.
    kiosk_speaking: bool = False
    # ``WakeCandidate.id`` of the fire, so the verdict lands in its clip's sidecar.
    candidate_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9]{1,40}$")


class WakeLabelRequest(BaseModel):
    """A household member's label for a wake clip (``POST /api/voice/wake/label``):
    the clip ``candidate_id`` names, or the most recent fired one."""

    label: Literal["false_wake"] = "false_wake"
    candidate_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9]{1,40}$")


class WakeReviewItem(BaseModel):
    """One captured wake activation in the Debug tab (``app/voice/wake_review.py``).
    ``id`` is the clip's file stem; ``sidecar``/``session`` only on the detail route."""

    id: str
    captured_at: str | None = None
    score: float | None = None
    transcript: str = ""
    reply: str = ""
    auto_label: str | None = None
    signals: list[str] = Field(default_factory=list)
    human_label: Literal["true_wake", "false_wake", "cat"] | None = None
    gate_decision: str | None = None
    needs_review: bool = False
    has_session_audio: bool = False
    sidecar: dict[str, Any] | None = None
    session: dict[str, Any] | None = None


class WakeReviewSnapshot(BaseModel):
    """``GET /api/voice/wake/review``: the latest activations, the clips the
    ``filter`` selects (``queue`` = awaiting review; at most 500), and every
    filter's total count."""

    recent: list[WakeReviewItem]
    queue: list[WakeReviewItem]
    filter: str = "queue"
    counts: dict[str, int] = Field(default_factory=dict)


class WakeReviewLabel(BaseModel):
    """A person's judgment on a clip; ``null`` clears it (undo)."""

    label: Literal["true_wake", "false_wake", "cat"] | None = None


class WakeVerdict(BaseModel):
    """``accept`` opens the turn; ``hold`` opens it but releases the reply only
    if the transcript starts with "...control"; ``reject`` drops the fire."""

    decision: Literal["accept", "hold", "reject"]
    reasons: list[str]


class VoiceDebugCaptureStored(BaseModel):
    """Where ``POST /api/voice/debug/capture`` wrote the WAV; ``None`` when
    nothing was written (collection paused, privacy mode, or the disk is low)."""

    path: str | None = None


class CollectionStoreStatus(BaseModel):
    """One capture directory's disk use against its budget
    (``app/voice/retention.py``). ``full``: protected (human-labelled) data alone
    keeps it over the cap; ``disk_low``: the disk is below ``capture_min_free_gb``
    so nothing is being written."""

    enabled: bool
    used_bytes: int
    max_bytes: int
    oldest: date | None = None
    full: bool = False
    disk_low: bool = False


class CollectionStatus(BaseModel):
    """``GET/PUT /api/voice/collection``: the Debug tab's pause / resume of the
    wake clip and voice turn captures, and each store's usage."""

    paused: bool
    changed_at: datetime | None = None
    wake: CollectionStoreStatus
    voice: CollectionStoreStatus


class CollectionUpdate(BaseModel):
    paused: bool


class CalendarVisibilityUpdate(BaseModel):
    """``PUT /api/calendar/calendars`` body — opt a non-primary calendar (see
    ``HouseholdCalendar.is_primary``) in or out of the display. Rejected by the
    provider for a primary calendar's id, which is always shown."""

    calendar_id: str = Field(min_length=1)
    enabled: bool


class CalendarAuthStatus(BaseModel):
    """State of the calendar provider's sign-in, for the kiosk connect UI."""

    provider: str
    state: Literal["connected", "connecting", "disconnected", "not_applicable"]
    account: str | None = None
    # All household accounts currently available to the personal provider.  ``account``
    # remains the first entry for clients that predate multi-account support.
    accounts: list[str] = Field(default_factory=list)
    # Present while state == "connecting": show these so a phone can finish sign-in.
    user_code: str | None = None
    verification_uri: str | None = None
    verification_uri_complete: str | None = None
    verification_qr: str | None = None  # data: URI for an SVG QR code
    expires_in: int | None = None
    # When the last kiosk device-code sign-in completed. Re-consenting an account
    # that is already linked (e.g. to add Files.Read) doesn't change ``accounts``,
    # so the kiosk watches this to know the sign-in finished.
    last_sign_in_at: datetime | None = None
    error: str | None = None
