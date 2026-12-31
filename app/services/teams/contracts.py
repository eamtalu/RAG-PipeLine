# The edge/backend wire contract: QuestionJob, AnswerPayload and the answer blocks.
# Copied from the Teams edge repo (app/core/contracts_dto.py) by scripts/sync_contract.sh;
# edit it there, run scripts/contract_schema.py --write, then sync. Both repos test the snapshot.
"""The two messages that cross the edge/backend boundary.

These models are the contract with the backend worker (RAG FAST API, `teams_question_worker`).
Both sides validate against them, so a field added here must be optional or bumped in
`schema_version`. Keep this file dependency-free apart from pydantic so the backend can copy it
verbatim.
"""

from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, model_validator

#: Logged by both sides at start-up, so an operator can see which revision each runs. The
#: schema_version fields below stay: every addition since v2 is optional, so an older side
#: ignores what it does not know and a newer side fills in defaults.
CONTRACT_REVISION = "3.68"


def _now() -> datetime:
    return datetime.now(timezone.utc)


# These are the pydantic models used in requests, responses and external messages


#: The access-control actions of the Admin tab (step 7c). Each carries its fields in `payload`:
#: access_set_user {object_id, display_name?, email?, role?, all_sites?, site_ids?, status?,
#:   starts_on?, note?, capabilities?} (creates the user when new, else changes them); since 3.25
#:   {email, ...} without an object_id invites the person: a pending user, claimed at first sign-in;
#: access_deactivate_user {object_id} or, for a pending invite, {email};
#: access_delete_user {object_id} or, for an invite, {email} (3.40, chunk 274: an Admin deletes a
#:   deactivated person, or a withdrawn or expired invite, with their own routines, watches,
#:   settings and Ask history; needs Create & edit users allowed outright; audit lines stay);
#: access_claim {email} (3.25: sent by the edge, never by the page, when a person with no record
#:   signs in and the token's email matches a pending invite; the email comes from the verified
#:   token and the sender's object id from the job);
#: access_set_matrix_cell {role, capability, state} (state is allowed or no since 3.41, chunk 277:
#:   "with_approval" was removed and is refused);
#: access_decide {reference, approve: bool, changes?, note?};
#: access_request {capability} or {site_ids} or {role, reason?} (the person asking for more, for
#:   themselves; {role} since 3.38, chunk 270, decided by Create & edit users allowed);
#: access_undo {reference} or {object_id} (a receipt's undo, within its window; step 8);
#: access_resend_welcome {object_id} or, for a pending invite, {email} (3.34, chunk 262: an Admin
#:   sends a refused or failed welcome bell again; a sent or queued one is refused);
#: access_install_link_sent {object_id} or {email} (3.37, chunk 268, replacing access_readd_app:
#:   an Admin sent the person the install link; recorded and audited, no bell; a signed-in
#:   person's next open shows the pin screen again);
#: access_self_request {email, role, site_ids?, all_sites?, reason?} and access_request_withdraw {}
#:   (3.36, chunk 265: a person with no record asks for access themselves, or takes it back; the
#:   edge sends them with the email from the verified token, never from the page; access_decide
#:   on such a request needs Create & edit users allowed);
#: advisory_act {advisory_id | advisory_ids: [..50], action: acknowledge | assign | snooze | dismiss |
#:   resolve, assignee?, minutes? | until?} (the Advisories tab's buttons; step 9; step 17 acts on a
#:   selection or a group at once, each advisory checked and audited on its own).
#: task_create {kind: reminder | schedule, title, when: spec, note?, site_id?, query_text?, skip_if?,
#:   target?: me | channel, show_as?: table | chart | summary, until?, source?, via?} (step 10)
#: task_update {task_id, action: pause | resume | run_now | done | skip | stop | delete | edit | plan_again
#:   | copy | repeat, fields?, note?, when?} (step 15: run_now runs the routine by hand and records the run;
#:   done and skip record the person's own outcome with a note; plan_again books the same routine at a
#:   new `when`; copy makes a new one from it with `fields` on top; repeat turns a one-off into a
#:   recurring one with `when`)
#: task_propose {to: [object_id], kind, title, when, query_text?, note?, show_as?, until?} ;
#:   task_proposal_answer {proposal_id, accept} ; task_proposal_withdraw {proposal_id} (3.32,
#:   program step 3: a routine set up for a colleague is a proposal; accepting makes it the
#:   colleague's own routine, declining removes it, its sender withdraws one not yet answered.
#:   A USER#<id>#TASKS row carries `proposals` {waiting, sent}, `people` and `limit`.)
#: template_publish {task_id? | kind, title, when?, query_text?, note?, show_as?; site_ids?: [id]}
#:   ; template_retire {template_id} (3.43, step 85: an Admin publishes a routine as a template for
#:   the company in use, for every site (no site_ids) or for the sites named. A template is not a
#:   routine: it never runs and never carries an owner, a destination or a schedule in force. A
#:   person adopts one with task_create {..., template_id}, which makes their own routine in
#:   their own scope. The ROUTINE_TEMPLATES row lists the company's live templates.)
#: review_create {period: day | week, site_id, time: "HH:MM", weekday?: 0..6} (3.63, backend
#:   chunk 424, edge step 180: a person schedules a published review for themselves with New
#:   review on the Triggers page, about one site they can access; weekday, Monday 0, only for a
#:   Weekly review. What it reads is the published review's. It becomes the person's own routine,
#:   with Undo.)
#:   preference_set / preference_reset with `customer: true` also take area `routines`
#:   {max_active: 1..100}, how many active routines one person may have.
#: group_set {group_id?, name, topics, min_severity, channel_ids, members, max_per_hour?} (step 12;
#:   max_per_hour 1..60 is step 13, the cards a group sends per clock hour) ; group_delete {group_id}
#:   3.30, program step 3: group_set also takes all_sites? and site_ids?, the sites the group is
#:   about. Neither named keeps an existing group's sites and gives a new one its maker's own;
#:   nobody adds a site they may not see. A GROUPS row's group carries all_sites, site_ids,
#:   sites_label and display_name ("BRI · Stock"), the name to show.
#: group_join {group_id} ; group_leave {group_id}
#:   3.31, program step 3: group_member_add {group_id, object_id} lets a member, the group's maker
#:   or someone who manages every group add a colleague. A group belongs to who made it: they
#:   (with manage_groups) or someone with configure_agents change or delete it. A GROUPS row's
#:   group carries created_by_name.
#: channel_set {channel_id?, name, webhook_url?, channel_type?}
#: channel_delete {channel_id} ; channel_test {channel_id}
#: watch_add {kind: delivery | route | location | zone | product | measure, entity_id, alert?, until?:
#:   end_of_day | 7_days | iso, swap_watch_id?, via?} (step 14; a full list answers with a choice block
#:   whose options carry the swap) ; watch_update {watch_id, action: set_alert | resume, alert?, until?}
#:   3.33, program step 3 slice 4b: watch_add and watch_update (set_alert) take notify_bell?, the
#:   tick "ring my Teams bell when it tells me"; a watch_add without it is ticked, a watch_update
#:   without it leaves it alone. task_create without notify_bell is ticked too.
#: watch_stop {watch_id, via?} ; watch_seen {event_ids?} ; watch_not_now {kind, entity_id}
#: preference_set {area, settings, role?} ; preference_reset {area, role?} (3.26, program step 2:
#:   the sender's own preferences, or a role's defaults when `role` is named and the sender may
#:   manage users; `settings` holds only the fields being changed)
#:   3.29, program step 4: a sender who may manage users names one target. `role` with area
#:   `<page>_default` sets what "Default" shows on that page for the role (one whole page);
#:   `customer: true` with area `ask` sets {line_search_days: 1..14} for everyone; `user` with a
#:   page area, on preference_reset only, forgets that person's saved views of the page.
#:   3.33: area `notify` holds a person's own quiet hours for the Teams bell,
#:   {quiet_from: "HH:MM" | null, quiet_to: "HH:MM" | null} in the customer's time zone, both or
#:   neither; never set for a role or the customer.
#:   3.44, v2 phase 1: area `app` takes view (simple | detailed), the person's own choice of how
#:   much every page shows; unset until they choose. And area `notify` is accepted by the edge.
#:   3.39, chunk 273: area `app` takes inbox_seen_at (ISO time), when the person last opened the
#:   in-app bell; the bell counts the items newer than it.
#:   step 126 / chunk 323: area `issues_board` is a person's own, {boards: {"<company>|<site>":
#:   {kinds: [kind, ...]}}}, the cards their Issues board shows; a scope with no board was never
#:   customized. And area `app` takes appearance (teams | light | dusk), the theme they chose.
#:   step 130 / chunk 326: area `watching_board` is a person's own, the same shape and rules as
#:   `issues_board`, for the cards their Watching board shows (kinds are watch kinds: zone, ...).
#:   step 132 / chunk 327: area `health_board`, the same shape and rules, for the sections their
#:   Health check shows (kinds are section keys: glance, issues, checks_stock, forecast, ...).
#: site_set {site_id, name?, active?, sort_order?} ; site_places_set {site_id, places: [{company?,
#:   warehouse}]} (3.27, program step 4: an Admin adds, renames or retires a site and says which
#:   WMS company and warehouse pairs it stands for; needs manage_users)
#: company_set {company, space?, state?: enabled|disabled, name?, confirm?} (3.42, chunk 278: an
#:   Admin enables, disables or names a WMS company the data carries, in the own data space or a
#:   test space linked to it; a second company in a live space needs `confirm` = the number again)
#: role_set {name, code?, copy_from?} ; role_retire {code, active} (3.28, program step 4: an Admin
#:   adds a role as a copy of an existing one's permissions, renames one, retires one nobody
#:   carries or brings it back; roles are per customer)
#: demo_act {action_id, form_id, values} (step 18: a confirmed demo form; one audit line marked demo,
#:   nothing else changes, the receipt's status is "demo"). A confirmed form of any kind may also
#:   arrive as {form_id, values, via}: the service unwraps it into its own fields (step 18).
#: test_mode_set {company} (step 90: look at the linked test space's company, an Admin or a
#:   Supervisor only (step 110: a Supervisor sees only their own sites there), the company enabled
#:   there; stays until test_mode_clear) and test_mode_clear {} (back to live data).
#:   Each is one audit line; the backend rewrites the person's user_test_mode row.
#: trigger_set {trigger_id?, check_id, min_severity (high | medium), days (any | weekdays), all_sites,
#:   site_ids, notify_me, channel_id (null = Post to Teams off), enabled}, trigger_switch {trigger_id,
#:   enabled}, trigger_delete {trigger_id} (Phase 4, 3.47: a person's check triggers; refused in Test;
#:   the backend checks the check, the sites and the channel and rewrites user_triggers).
#: stock_levels_set {site_id, item?, group (count | noise | release), unit? (CS | EA | KG, a site's
#:   size limits), values} and stock_levels_reset {site_id, item?, group, unit?} (3.48, chunk 336:
#:   the numbers that decide a stock level for a site or one item at a site; values are high and
#:   medium, or high_share and gap_share in percent and gap_units; needs set_stock_levels and the
#:   site; refused in Test; the backend rewrites stock_level_settings and the site's LEVELS row).
#: delivery_explain {site_id, delivery, reason (damaged_in_transit | picked_short | customer_refused |
#:   driver_error | other), note?} and delivery_explain_clear {site_id, delivery} (3.58, chunk 358:
#:   a delivery that did not match is marked as explained, or that is taken back; needs run_actions
#:   and the site; refused in Test; the backend rewrites the site's DELIVERIES rows).
#: delivery_find {site_id, delivery, days (10 | 30 | 90)} (3.65, backend chunk 428, edge step 186:
#:   one delivery by its number, looked up on demand; needs view_own_site at the site, or
#:   view_all_sites for "all"; refused in Test; it changes nothing, and the backend writes what it
#:   found under the job, as the row delivery_found).
#: delivery_pictures {site_id, delivery, days (10 | 30 | 90)} (3.66, backend chunk 429, edge step
#:   187: the pictures of one delivery, read by the backend from the store the WMS kept them in;
#:   the same rights as delivery_find; refused in Test and where no photo store is connected; the
#:   backend writes each picture under the job, as delivery_picture rows, then their list as
#:   delivery_pictures).
#: ask_focus {choice_id, subject_id} (3.60, backend chunk 386, edge step 174: a button of a
#:   clarification card, "Which of these do you mean?". It is the one command that is a question:
#:   it rides a tab question job in the thread's own conversation, with the site in view, and the
#:   backend answers the card's own question with the chosen subject as a full answer. The backend
#:   claims the card once, for the person it was shown to, in the view it was asked in; a card
#:   that cannot be claimed answers "That choice is no longer available". It is sent to
#:   POST /api/chat, never to a /commands route, so it is not in ACCESS_COMMAND_KINDS.)
#: mcp_approve {approval_id, revision} (3.61, backend chunk 418, edge step 176: the Approve
#:   button of an ApprovalBlock. The backend's executor runs the proposed write at most once, and
#:   only for the one person the approval is bound to, the revision the card showed, and the
#:   access that person holds at the press; a second press, an old card or lost access writes
#:   nothing. Needs run_actions; refused in Test; sent to POST /api/v2/approvals/commands.)
ACCESS_COMMAND_KINDS = (
    "access_set_user",
    "access_deactivate_user",
    "access_delete_user",
    "access_set_matrix_cell",
    "access_decide",
    "access_request",
    "access_undo",
    "access_claim",
    "access_resend_welcome",
    "access_install_link_sent",
    "access_self_request",
    "access_request_withdraw",
    "advisory_act",
    "mcp_approve",
    "demo_act",
    "task_create",
    "task_update",
    "task_propose",
    "task_proposal_answer",
    "task_proposal_withdraw",
    "template_publish",
    "template_retire",
    "review_create",
    "group_set",
    "group_delete",
    "group_join",
    "group_leave",
    "group_member_add",
    "channel_set",
    "channel_delete",
    "channel_test",
    "watch_add",
    "watch_update",
    "watch_stop",
    "watch_seen",
    "watch_not_now",
    "preference_set",
    "preference_reset",
    "site_set",
    "site_places_set",
    "company_set",
    "role_set",
    "role_retire",
    "test_mode_set",
    "test_mode_clear",
    "trigger_set",
    "trigger_switch",
    "trigger_delete",
    "stock_levels_set",
    "stock_levels_reset",
    "delivery_explain",
    "delivery_explain_clear",
    "delivery_find",
    "delivery_pictures",
)


class Command(BaseModel):
    """An action the tab asks the backend to perform instead of a question: marking a delivery on
    the at-risk board as checked (or taking that back), and since step 7c the access-control
    actions of the Admin tab. Rides on a QuestionJob so it reuses the queue, the consumer and the
    answer poll; the consumer never runs the agent for one, except `ask_focus` (3.60), a button
    of a clarification card, which continues the card's own question. Added on the backend side
    on 2026-10-02 and mirrored here; both files must stay identical."""

    kind: Literal[
        "at_risk_check",
        "at_risk_uncheck",
        "access_set_user",
        "access_deactivate_user",
        "access_delete_user",
        "access_set_matrix_cell",
        "access_decide",
        "access_request",
        "access_undo",
        "access_claim",
        "access_resend_welcome",
        "access_install_link_sent",
        "access_self_request",
        "access_request_withdraw",
        "access_self_request",
        "access_request_withdraw",
        "advisory_act",
        "demo_act",
        "task_create",
        "task_update",
        "task_propose",
        "task_proposal_answer",
        "task_proposal_withdraw",
        "template_publish",
        "template_retire",
        "review_create",
        "group_set",
        "group_delete",
        "group_join",
        "group_leave",
        "group_member_add",
        "channel_set",
        "channel_delete",
        "channel_test",
        "watch_add",
        "watch_update",
        "watch_stop",
        "watch_seen",
        "watch_not_now",
        "preference_set",
        "preference_reset",
        "site_set",
        "site_places_set",
        "company_set",
        "role_set",
        "role_retire",
        "test_mode_set",
        "test_mode_clear",
        "trigger_set",
        "trigger_switch",
        "trigger_delete",
        "stock_levels_set",
        "stock_levels_reset",
        "delivery_explain",
        "delivery_explain_clear",
        "delivery_find",
        "delivery_pictures",
        "ask_focus",
        "mcp_approve",
    ]
    #: The at-risk fields; required for the two at-risk kinds, checked by the backend's runner.
    delivery_number: str | None = Field(default=None, max_length=64)
    departure_date: str | None = Field(
        default=None, description="YYYY-MM-DD, when the delivery has more than one row."
    )
    by: str | None = Field(
        default=None,
        max_length=128,
        description="The Teams display name of the person acting.",
    )
    note: str | None = Field(default=None, max_length=1000)
    #: The access actions' fields (step 7c); empty for the at-risk kinds.
    payload: dict[str, Any] = Field(default_factory=dict)


class QuestionJob(BaseModel):
    """One question from Teams, published by the edge to SQS and consumed by the backend worker."""

    schema_version: int = 2
    job_id: str = Field(..., description="Edge-generated UUID; the worker echoes it in the answer.")
    tenant_id: str = Field(..., description="Entra tenant id of the customer, from Microsoft.")
    customer_code: str = Field(
        ..., description="Backend log space resolved from the tenant binding."
    )
    conversation_id: str = Field(
        ...,
        description="Teams conversation id; the reply goes here and "
        "conversation memory is keyed by it.",
    )
    activity_id: str | None = Field(default=None, description="Teams activity id of the question.")
    sender_object_id: str = Field(
        ...,
        min_length=1,
        description="Entra object id of the sender. Required since contract v2: the per-user "
        "limits and roles key on it, so a job that cannot say who asked is malformed.",
    )
    sender_name: str | None = None
    site_id: str | None = Field(
        default=None,
        max_length=16,
        description="The site the page was looking at when the question was asked (step 6); "
        "absent from the bot and from older pages. Shown on the history, never a filter.",
    )
    question: str = Field(..., min_length=1)
    #: What the question is about, when the page knows (3.11): {"advisory_id": ...} from "Ask why";
    #: the backend frames the question with it so the agent reads the advisory first. Since 3.14 also
    #: {"choice": {"question": ..., "text": ...}} when the person typed an answer to a choice block.
    context: dict[str, Any] | None = Field(default=None)
    enqueued_at: datetime = Field(default_factory=_now)
    source: Literal["bot", "tab"] = Field(
        default="bot",
        description="Where the question was typed: the Teams chat, or the Home tab's "
        "chat pane (answered by storing the payload on the job rather than sending it).",
    )
    command: Command | None = Field(
        default=None,
        description="Set when the job is an action, not a question; absent for a question.",
    )


class EvidenceColumn(BaseModel):
    name: str
    align: Literal["left", "right"] = "left"


class Evidence(BaseModel):
    """The rows behind the answer, as data, so the edge draws a real table on the card instead of
    guessing widths from markdown. Optional: absent for answers that rest on no rows. Added on the
    backend side on 2026-09-27 and mirrored here; both files must stay identical."""

    title: str
    columns: list[EvidenceColumn]
    rows: list[list[str]]
    facts: dict[str, str] = Field(
        default_factory=dict,
        description="Small labelled facts under the table: window, sorted by, grain.",
    )
    link: str | None = Field(
        default=None, description="Where the same view lives in the app, for an open-in button."
    )


# ---------------------------------------------------------------------------- answer blocks
# An answer is text plus an ordered list of typed blocks the page renders with code it ships
# (DESIGN.md "Ask response contract", built in stage D step 5). The model never emits HTML: the
# backend lifts these out of its presentation tool calls, validates them, and drops what fails.
# The edge drops one unreadable block, never the answer (`app/core/answer_parsing.py`).

KNOWN_CHART_KINDS = frozenset({"bar", "line", "pie"})
_NAME = r"^[a-z][a-z0-9_]{0,31}$"


class TextBlock(BaseModel):
    type: Literal["text"] = "text"
    markdown: str = Field(..., max_length=4000)


class TableBlock(BaseModel):
    type: Literal["table"] = "table"
    title: str = Field(..., max_length=120)
    columns: list[EvidenceColumn] = Field(..., min_length=1, max_length=12)
    rows: list[list[str]] = Field(..., max_length=25)

    @model_validator(mode="after")
    def _rows_fit_columns(self) -> "TableBlock":
        """Every row has one cell per column, so the page never draws a ragged table.

        (2 columns, rows of 2) -> ok ; (a row of 3) -> ValueError
        """
        width = len(self.columns)
        if any(len(row) != width for row in self.rows):
            raise ValueError(f"every row must have {width} cells")
        return self


class ChartSeries(BaseModel):
    name: str = Field(..., max_length=60)
    values: list[float] = Field(..., min_length=1, max_length=48)


class ChartReference(BaseModel):
    """A horizontal line the chart draws, such as a target."""

    label: str = Field(..., max_length=40)
    value: float


class ChartBlock(BaseModel):
    type: Literal["chart"] = "chart"
    kind: str = Field(..., pattern=r"^[a-z][a-z_]{1,15}$")  # bar | line | pie; unknown = dropped
    title: str = Field(..., max_length=120)
    labels: list[str] = Field(..., min_length=1, max_length=48)
    series: list[ChartSeries] = Field(..., min_length=1, max_length=6)
    unit: str | None = Field(default=None, max_length=24)
    stacked: bool = False
    #: Series named on_time / late / left_behind are drawn in the status colours.
    status: bool = False
    reference: ChartReference | None = None

    @model_validator(mode="after")
    def _shape_holds(self) -> "ChartBlock":
        """The numbers line up with the labels, a pie is one series of non-negative shares, and the
        kind is one the page can draw.

        (bar, 3 labels, series of 3) -> ok ; (series of 2) -> ValueError ; (pie, 2 series) -> ValueError
        """
        if self.kind not in KNOWN_CHART_KINDS:
            raise ValueError(f"unknown chart kind {self.kind!r}")
        for s in self.series:
            if len(s.values) != len(self.labels):
                raise ValueError(
                    f"series {s.name!r} has {len(s.values)} values for {len(self.labels)} labels"
                )
        if self.kind == "pie":
            if len(self.series) != 1:
                raise ValueError("a pie has exactly one series")
            if any(v < 0 for v in self.series[0].values):
                raise ValueError("a pie has no negative values")
        return self


class FormField(BaseModel):
    name: str = Field(..., pattern=_NAME)
    label: str = Field(..., max_length=80)
    kind: Literal["text", "number", "date", "select", "checkbox"] = "text"
    options: list[str] = Field(default_factory=list, max_length=24)
    #: The words shown for each option (step 18), when the options themselves are ids; same length
    #: as options or empty.
    labels: list[str] = Field(default_factory=list, max_length=24)
    required: bool = True
    placeholder: str | None = Field(default=None, max_length=80)
    value: str | None = Field(default=None, max_length=200)  # what the assistant pre-filled


class FormBlock(BaseModel):
    """A form the person confirms before anything changes (step 8 builds the submit)."""

    type: Literal["form"] = "form"
    form_id: str = Field(..., pattern=_NAME)
    title: str = Field(..., max_length=120)
    fields: list[FormField] = Field(..., min_length=1, max_length=12)
    requires_approval: bool = False
    submit_label: str = Field(default="Submit", max_length=40)
    note: str | None = Field(default=None, max_length=300)
    #: The command a confirmed form becomes (step 18), sent as {form_id, values, via}; absent on a
    #: form from before, which the page maps by its form_id as it always did.
    command_kind: str | None = Field(default=None, max_length=32)
    #: A demo form (step 18) changes nothing when confirmed; the page says so beside its title.
    mode: Literal["real", "demo"] = "real"


class ReceiptBlock(BaseModel):
    """What happened after a confirmation, with a reference and a time-limited undo."""

    type: Literal["receipt"] = "receipt"
    text: str = Field(..., max_length=300)
    reference: str | None = Field(default=None, max_length=40)
    status: str = Field(default="done", pattern=r"^(done|needs_approval|refused|demo)$")
    undo_until: datetime | None = None
    #: What the page sends as the `access_undo` command's payload while undo_until has not passed
    #: (step 8); absent when nothing can be undone.
    undo: dict[str, Any] | None = None


class ApprovalBlock(BaseModel):
    """One proposed write to an outside system that waits for this person's Approve (3.61): what
    it does, in one line, and the button. Pressing it sends `mcp_approve` with the approval id
    and the revision shown, so a card of an earlier revision never approves a later one."""

    type: Literal["approval"] = "approval"
    approval_id: str = Field(..., pattern=r"^[0-9a-f]{32}$")
    revision: str = Field(..., pattern=r"^[0-9a-f]{32}$")
    title: str = Field(..., max_length=120)
    summary: str = Field(default="", max_length=300)
    approve_label: str = Field(default="Approve", max_length=40)


class FollowupsBlock(BaseModel):
    type: Literal["followups"] = "followups"
    items: list[str] = Field(..., min_length=1, max_length=4)


#: The watchlist blocks (step 14). An entity is a watchable thing an answer was built on (from the
#: query results, never parsed out of the text); the page draws it as a chip with the eye toggle.
class EntityRef(BaseModel):
    kind: Literal["delivery", "route", "location", "zone", "product", "measure"]
    id: str = Field(..., max_length=128)
    label: str = Field(..., max_length=200)
    watched: bool = False
    can_watch: bool = True
    site_id: str | None = Field(default=None, max_length=16)


class EntitiesBlock(BaseModel):
    type: Literal["entities"] = "entities"
    items: list[EntityRef] = Field(..., min_length=1, max_length=8)


class WatchSuggestionBlock(BaseModel):
    """At most one per answer: an offer to watch the thing the question was about."""

    type: Literal["watch_suggestion"] = "watch_suggestion"
    entity: EntityRef
    text: str = Field(..., max_length=300)
    default_alert: str = Field(..., max_length=120)


class ChoiceOption(BaseModel):
    id: str = Field(..., max_length=128)
    label: str = Field(..., max_length=200)
    detail: str = Field(default="", max_length=200)
    suggested: bool = False
    #: A ready command the page runs when the option is tapped (kind + payload), so a tap never
    #: goes back through the model; absent for an option that only closes the question.
    command: dict[str, Any] | None = None


class ChoiceBlock(BaseModel):
    """One question with answers to tap (and a typed answer when allowed): which of two zones,
    what level, which watch to swap out."""

    type: Literal["choice"] = "choice"
    question: str = Field(..., max_length=300)
    options: list[ChoiceOption] = Field(..., min_length=1, max_length=12)
    allow_typed: bool = True


class TopicQuestion(BaseModel):
    """One starter of a topic (step 18): the sentence to tap, and whether it asks or acts."""

    text: str = Field(..., max_length=160)
    kind: Literal["question", "action", "demo"] = "question"
    needs: str | None = Field(default=None, max_length=32)


class Topic(BaseModel):
    """One topic card of the Ask catalogue (step 18)."""

    id: str = Field(..., pattern=_NAME)
    label: str = Field(..., max_length=40)
    blurb: str = Field(..., max_length=120)
    icon: str = Field(..., max_length=24)
    needs: str | None = Field(default=None, max_length=32)
    questions: list[TopicQuestion] = Field(..., min_length=1, max_length=12)


class TopicsBlock(BaseModel):
    """The "What can I ask" answer (step 18): the topics the asker may use, drawn as cards."""

    type: Literal["topics"] = "topics"
    topics: list[Topic] = Field(..., max_length=12)


class KpiItem(BaseModel):
    """One headline figure of an analyst answer (step 19): the value is already formatted."""

    label: str = Field(..., max_length=40)
    value: str = Field(..., max_length=24)
    caption: str | None = Field(default=None, max_length=80)
    tone: Literal["good", "medium", "high", "neutral"] | None = None


class KpisBlock(BaseModel):
    """The headline figures of an analyst answer (step 19), drawn as small tiles."""

    type: Literal["kpis"] = "kpis"
    title: str | None = Field(default=None, max_length=120)
    items: list[KpiItem] = Field(..., min_length=1, max_length=6)


class Finding(BaseModel):
    """One thing the data shows (step 19): the fact, why it matters, and the tool it came from."""

    text: str = Field(..., max_length=300)
    reasoning: str | None = Field(default=None, max_length=300)
    source: str | None = Field(default=None, max_length=40)


class Recommendation(BaseModel):
    text: str = Field(..., max_length=200)
    reason: str | None = Field(default=None, max_length=200)


class FindingsBlock(BaseModel):
    """What the data shows, what to do about it and what it cannot say (step 19)."""

    type: Literal["findings"] = "findings"
    findings: list[Finding] = Field(..., min_length=1, max_length=6)
    recommendations: list[Recommendation] = Field(default_factory=list, max_length=4)
    limitations: list[Annotated[str, Field(max_length=200)]] = Field(
        default_factory=list, max_length=4
    )


def _check_grid(
    values: list[list[float]], scale: list[float] | None, rows: int, width: int
) -> None:
    """Refuse a grid that is not rows x width counts, or a band scale that does not rise.

    ([[1, 2]], None, 1, 2) -> None ; ([[1]], None, 1, 2) -> ValueError ; (scale [4, 1]) -> ValueError
    """
    if len(values) != rows or any(len(r) != width for r in values):
        raise ValueError("values must be one list per row with one number per column")
    if any(v < 0 for r in values for v in r):
        raise ValueError("a heat map holds counts, never a negative value")
    if scale is not None and any(b <= a for a, b in zip(scale, scale[1:])):
        raise ValueError("scale must rise")


class HeatmapLayer(BaseModel):
    """One measure the page can switch the heat map to (step 41), such as logins or transactions:
    its own counts over the block's rows and columns, its unit and its bands."""

    label: str = Field(..., min_length=1, max_length=24)
    values: list[list[float]] = Field(..., min_length=1, max_length=62)
    unit: str | None = Field(default=None, max_length=24)
    scale: list[float] | None = Field(default=None, min_length=2, max_length=6)


class HeatmapBlock(BaseModel):
    """A grid of counts over two labelled axes: days down and hours across (step 20), or people
    down and days across (step 41, 3.24); `scale` holds the band thresholds, `outside` marks the cells
    beyond the window asked for. With `layers` the page switches between measures, and the block's
    own values, unit and scale are the first layer's; `totals` asks for a total per row and column.
    """

    type: Literal["heatmap"] = "heatmap"
    title: str = Field(..., max_length=120)
    rows: list[Annotated[str, Field(max_length=40)]] = Field(..., min_length=1, max_length=62)
    columns: list[Annotated[str, Field(max_length=16)]] = Field(..., min_length=1, max_length=48)
    values: list[list[float]] = Field(..., min_length=1, max_length=62)
    unit: str | None = Field(default=None, max_length=24)
    scale: list[float] | None = Field(default=None, min_length=2, max_length=6)
    outside: list[list[bool]] | None = None
    layers: list[HeatmapLayer] | None = Field(default=None, min_length=2, max_length=3)
    totals: bool = False

    @model_validator(mode="after")
    def _shape_holds(self) -> "HeatmapBlock":
        """The values, and each layer's, are one count per row and column; the scales rise;
        `outside` has the same shape; the block's own grid is the first layer's.

        (2 rows, 3 columns, values 2x3) -> ok ; (values 2x2) -> ValueError ; (scale [4, 1]) -> ValueError
        """
        # Step 1: Hold the block's own grid to its rows and columns, because the page indexes it
        # by position and a ragged row would draw counts under the wrong day
        rows, width = len(self.rows), len(self.columns)
        _check_grid(self.values, self.scale, rows, width)
        if self.outside is not None and (
            len(self.outside) != rows or any(len(r) != width for r in self.outside)
        ):
            raise ValueError("outside must have the shape of values")
        # Step 2: Hold every layer to the same grid, and the block to its first layer, so a page
        # that knows no layers draws exactly what a page that does shows first
        for layer in self.layers or []:
            _check_grid(layer.values, layer.scale, rows, width)
        if self.layers:
            first = self.layers[0]
            if (self.values, self.unit, self.scale) != (first.values, first.unit, first.scale):
                raise ValueError("the block's values, unit and scale must be its first layer's")
        return self


Block = Annotated[
    TextBlock
    | TableBlock
    | ChartBlock
    | FormBlock
    | ReceiptBlock
    | ApprovalBlock
    | FollowupsBlock
    | EntitiesBlock
    | WatchSuggestionBlock
    | ChoiceBlock
    | TopicsBlock
    | KpisBlock
    | FindingsBlock
    | HeatmapBlock,
    Field(discriminator="type"),
]


class AnswerPayload(BaseModel):
    """The worker's answer, POSTed to the edge at /internal/answers."""

    schema_version: int = 1
    job_id: str
    conversation_id: str
    status: Literal["ok", "error"] = "ok"
    answer: str = Field(..., description="Markdown text. On status=error a short human sentence.")
    cited_transaction_ids: list[str] = Field(default_factory=list)
    tool_call_count: int = 0
    duration_seconds: float | None = None
    evidence: Evidence | None = None
    # --- stage D step 5: the typed blocks and the times (all optional, schema_version stays 1)
    blocks: list[Block] = Field(default_factory=list, max_length=8)
    asked_at: datetime | None = None
    answered_at: datetime | None = None
    #: When the figures are from (the tenant's analytics watermark), and whether they still move.
    data_as_of: datetime | None = None
    provisional: bool = False
    #: step 90, 3.46: "Test · 940" when the answer was read from test data; None on live data.
    test_label: str | None = Field(default=None, max_length=40)
