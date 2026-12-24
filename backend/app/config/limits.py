"""Every limit from Plan C.12, in one place. Change a value here only with the owner."""

from datetime import timedelta
from decimal import Decimal

# Request intake
REQUEST_BODY_BYTES = 7 * 1024 * 1024
MESSAGE_CHARS = 2000
IMAGE_UPLOAD_BYTES = 5 * 1024 * 1024
IMAGE_MAX_SIDE_PX = 1024
GUEST_PROFILE_BYTES = 4 * 1024
GUEST_HISTORY_TURNS = 6
HISTORY_TURN_CHARS = 2000

# Agents (reply caps per agent live with the schemas: agents.schemas.REPLY_TOKEN_CAP)
REASONING_ALLOWANCE_LOW = 1000
TOOL_ROUNDS = 3
# Entries one message may log, all coaches together (owner, 11 Nov 2026, Part E #59:
# a model told to log 40 entries saved 40)
ENTRIES_PER_TURN = 10
# The mention reader (Part E #59): off, the gate checks with its word lists alone
MENTION_READER = False

# Deadlines (owner, 29 Oct 2026, Part E #35)
ROUTING_DEADLINE_S = 5  # clock: stage_deadlines
AGENT_DEADLINE_S = 60  # clock: stage_deadlines
REQUEST_DEADLINE_S = 90  # clock: request_deadline
# Input tokens each call reserves for (C.13): the largest measured per kind, rounded up
# (2 Nov 2026, 1,894 calls in P4.5's runs: physical 7,133, nutrition 5,710, meal photo
# 5,401, mental 3,152, router 1,454; the summary, not yet measured, from its prompt)
RESERVE_TOKENS_IN = {"router": 1600, "physical": 8000, "nutrition": 6500,
                     "meal_photo": 6000, "mental": 3500, "summary": 3000, "logged_note": 1000,
                     # Part E #59: 6,894 measured for 1–4 sentences; a long reply adds more
                     "reader": 9000}

# Concurrency
INFLIGHT_PER_PRINCIPAL = 1
INFLIGHT_PER_GUEST_IP = 3
INFLIGHT_GLOBAL = 32
# No lease TTL: a lease is held while its request's worker holds its lock, to the request
# deadline at most (owner, 23 Dec 2026, R24, E097)
LLM_SLOTS_PER_PRINCIPAL = 3
LLM_SLOTS_GLOBAL = 24
PROVIDER_SLOTS = {"openai": 24, "tavily": 4}

# Request and spend caps
REQUESTS_PER_MINUTE = 6
GUEST_SESSION_REQUESTS = 30
GUEST_SESSION_USD = Decimal("0.05")
ACCOUNT_DAY_REQUESTS = 30
ACCOUNT_DAY_USD = Decimal("0.05")
GUEST_IP_WINDOW = timedelta(minutes=240)  # clock: data_rules
GUEST_IP_REQUESTS = 60
GUEST_IP_USD = Decimal("0.10")
GUEST_IP_HARD_STOP_FACTOR = 3
NEW_GUEST_SESSIONS_PER_IP_HOUR = 10
LOGIN_WINDOW = timedelta(minutes=15)  # clock: data_rules
LOGIN_ATTEMPTS_PER_IP = 10
LOGIN_FAILURES_PER_ACCOUNT = 5
GLOBAL_DAY_USD = Decimal("0.75")
GLOBAL_MONTH_USD = Decimal("10")

# Web search credits
SEARCHES_PER_REQUEST = 2
SEARCHES_PER_GUEST_SESSION = 5
SEARCHES_PER_GUEST_IP_WINDOW = 10
SEARCHES_PER_ACCOUNT_DAY = 10
SEARCHES_GLOBAL_DAY = 40
SEARCHES_GLOBAL_MONTH = 800

# Lifetimes
GUEST_SESSION_TTL = timedelta(minutes=240)  # clock: data_rules
ACCOUNT_SESSION_IDLE = timedelta(days=7)  # clock: data_rules
ACCOUNT_SESSION_MAX = timedelta(days=30)  # clock: data_rules
INVITE_TTL = timedelta(days=7)  # clock: data_rules
CRISIS_FLAG_TTL = timedelta(minutes=30)  # clock: data_rules
DECIDED_WRITE_KEPT = timedelta(days=1)  # a repeat tap gets the same answer; clock: data_rules
# A held log entry has no time limit (Part E #50); its confirmed date and time
LOG_DATE_BACK = timedelta(days=30)  # clock: calendar
LOG_DATE_AHEAD = timedelta(minutes=5)  # the phone's clock may run a little ahead; clock: calendar
# A workout or practice this close to a logged one of the same catalogue ID is a repeat
# (C.17); a meal's window is its slot on the same day
REPEAT_WINDOW = timedelta(hours=2)  # clock: data_rules
# A guest's logged entries sent with each message, for the repeat check (owner, 16 Nov
# 2026, Part E #67): the newest, at most this many and this old
GUEST_LOGS_SENT = 50
GUEST_LOGS_DAYS = 7  # clock: data_rules

# Output and import
TRACE_TO_BROWSER_BYTES = 32 * 1024
IMPORT_TURNS = 50
IMPORT_LOG_ENTRIES = 500
IMPORT_BYTES = 1024 * 1024
# History pages (C.21, Part E #61)
HISTORY_PAGE = 20
HISTORY_PAGE_MAX = 50

# Middleware
FLOOD_REQUESTS_PER_MINUTE = 100
FLOOD_WINDOW = timedelta(minutes=1)  # clock: data_rules

# Readiness (owner, 28 Nov 2026, Part E #81): GET /ready's wait for the database's answer to
# SELECT 1 (milliseconds when healthy); past it, "db_not_responding"
READY_TIMEOUT_S = 1.0  # clock: readiness

# Meal photos (owner, 28–29 Nov 2026, Part E #81): deleted this long after they were sent, the
# message keeping its text; at most this many a run of the 2-minute job (the deletion retry's size)
PHOTO_RETENTION_DAYS = 90  # clock: data_rules
PHOTO_RETENTION_BATCH = 100
# A turn's photo is stored before the turn is saved; one not saved this long after is deleted by
# the 2-minute job, far past a turn's end (owner, 3 Dec 2026, R22)
PHOTO_HELD = timedelta(minutes=10)  # clock: data_rules
