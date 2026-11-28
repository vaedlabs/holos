"""Every table's model, imported here so each is registered with Base.metadata (Alembic and
the schema tests read it there)."""

from app.models.conversation_message import ConversationMessage
from app.models.medical_history import MedicalHistory
from app.models.mental_fitness_log import MentalFitnessLog
from app.models.nutrition_log import NutritionLog
from app.models.state import (
    AccountImport,
    ChatRequest,
    DeletionQueue,
    InflightLease,
    Invite,
    PendingWrite,
    PrincipalFlag,
    RateCounter,
    Session,
    Spend,
    StreamEventRow,
    UnresolvedTerm,
)
from app.models.trace import GateDecision, RuleHitCount, Trace
from app.models.user import User
from app.models.user_preferences import UserPreferences
from app.models.workout_log import WorkoutLog

__all__ = [
    "AccountImport", "ChatRequest", "ConversationMessage", "DeletionQueue", "GateDecision",
    "InflightLease", "Invite", "MedicalHistory", "MentalFitnessLog", "NutritionLog",
    "PendingWrite", "PrincipalFlag", "RateCounter", "RuleHitCount", "Session", "Spend",
    "StreamEventRow", "Trace", "UnresolvedTerm", "User", "UserPreferences", "WorkoutLog",
]
