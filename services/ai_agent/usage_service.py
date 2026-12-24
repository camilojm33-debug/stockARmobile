"""Central AI plan permissions and usage derived from successful responses."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from stockarmobile.extensions import db
from stockarmobile.helpers.dates import utcnow_naive
from stockarmobile.models.conversations import ConversationMessage


def _monthly_price_label(amount_ars: int) -> str:
    return "$" + f"{amount_ars:,.0f}".replace(",", ".") + " / mes"


AI_PLANS = (
    {"code": "inicio", "name": "Inicio", "price_ars": 13662, "price": _monthly_price_label(13662), "limit": 300, "agents": ("asistente",), "tagline": "Asistente Empresarial: consultas reales sobre ventas, productos, stock, clientes y precios.", "badge": None, "invoice_processing": False},
    {"code": "vendedor", "name": "Vendedor", "price_ars": 57468, "price": _monthly_price_label(57468), "limit": 1500, "agents": ("asistente", "vendedor"), "tagline": "Asistente + Vendedor IA 24/7: atiende consultas, recomienda productos y prepara presupuestos y pedidos.", "badge": None, "invoice_processing": False},
    {"code": "negocio", "name": "Negocio IA", "price_ars": 81468, "price": _monthly_price_label(81468), "limit": 5000, "agents": ("asistente", "vendedor", "analista"), "tagline": "Sumá Analista IA: compara ventas, detecta baja rotación y clientes inactivos y encuentra oportunidades.", "badge": "RECOMENDADO", "invoice_processing": False, "pricing_controller": True},
    {"code": "pro", "name": "IA PRO", "price_ars": 206868, "price": _monthly_price_label(206868), "limit": 15000, "agents": ("asistente", "vendedor", "analista", "marketing"), "tagline": "Equipo IA completo: ventas, análisis, Marketing IA y control global de precios con revisión y aprobación.", "badge": "PLAN PREMIUM", "invoice_processing": True, "pricing_controller": True, "pricing_rollback": True},
)
AI_PLAN_BY_CODE = {plan["code"]: plan for plan in AI_PLANS}
AGENT_LABELS = {"vendedor": "Vendedor IA", "asistente": "Asistente Empresarial", "analista": "Analista IA", "marketing": "Marketing IA", "comercial": "Comercial IA"}
COMMERCIAL_FEATURE_LABELS = {
    "pricing_controller": "Controlador global de precios",
    "promotions": "Promociones comerciales",
    "wholesale_pricing": "Precios mayoristas",
    "arca": "Facturación electrónica ARCA",
    "multi_branch": "Gestión multisucursal",
    "multi_branch": "Gestión multisucursal",
}

AI_FEATURE_LABELS = {
    "facturas": "Reconocimiento de facturas con IA",
    "pricing_controller": "Controlador global de precios con IA",
    "pricing_rollback": "Rollback de precios con IA",
    "crm": "CRM comercial",
}


@dataclass(frozen=True)
class AIAccess:
    allowed: bool
    reason: str | None = None
    plan: dict[str, Any] | None = None


def _preferences(company) -> dict[str, Any]:
    from services.ai_agent.config_service import get_ai_preferences

    return get_ai_preferences(company)["ai_agent"]


def current_plan(company) -> dict[str, Any] | None:
    return AI_PLAN_BY_CODE.get(str(_preferences(company).get("plan_code") or "").strip().lower())


def _effective_status(prefs: dict[str, Any], *, now: datetime) -> str:
    """Read-only projection of the AI subscription status (no write); real expiry persistence
    happens in AISubscriptionService.expire_if_needed(), invoked from the Super Admin panel."""
    status = str(prefs.get("status") or "").strip().upper()
    ends_at = prefs.get("ends_at")
    if status in {"TRIAL", "ACTIVA"} and ends_at:
        try:
            if datetime.fromisoformat(str(ends_at)) < now:
                return "VENCIDA"
        except (TypeError, ValueError):
            pass
    return status


def can_use_commercial_feature(company, feature: str) -> AIAccess:
    """Validate a StockArMobile commercial-plan feature without requiring an AI plan."""
    key = str(feature or "").strip().lower()
    if company is None or not getattr(company, "active", False):
        return AIAccess(False, "La empresa no está activa.", None)

    from services.plan_service import PlanService
    from services.subscription_service import SubscriptionService

    subscription = SubscriptionService.active_subscription_for_company(int(company.id))
    if subscription is None:
        return AIAccess(False, "Tu empresa no tiene un plan comercial activo.", None)

    status = SubscriptionService.get_effective_subscription_status(subscription, company=company)
    normalized = SubscriptionService._normalize_state(status)
    if normalized not in SubscriptionService.ACTIVE_STATUSES and normalized not in SubscriptionService.TRIAL_STATUSES:
        labels = {"SUSPENDED": "suspendido", "CANCELLED": "cancelado", "EXPIRED": "vencido"}
        return AIAccess(False, f"El plan comercial de tu empresa está {labels.get(normalized, 'inactivo')}. Contactá a soporte.", None)

    plan = PlanService.get_plan(plan_id=subscription.plan_id)
    if plan is None:
        return AIAccess(False, "El plan comercial de tu empresa no está disponible.", None)

    raw = (getattr(plan, "features_json", "") or "").strip().lower()
    tokens = {item.strip() for item in raw.replace(";", ",").split(",") if item.strip()}
    if key in COMMERCIAL_FEATURE_LABELS and ("all" in tokens or key in tokens):
        return AIAccess(True, None, {"code": plan.code, "name": plan.name, "commercial": True})

    required = "Premium" if key == "multi_branch" else "Negocio"
    return AIAccess(False, f"{COMMERCIAL_FEATURE_LABELS.get(key, 'Esta función')} requiere {required}.", {"code": plan.code, "name": plan.name, "commercial": True})


def can_use_ai_feature(company, feature: str) -> AIAccess:
    """Validate a plan feature without consuming monthly AI interactions."""
    key = str(feature or "").strip().lower()
    plan = current_plan(company)
    if plan is None:
        return AIAccess(False, "Tu empresa todavía no tiene un plan IA asignado.", None)

    prefs = _preferences(company)
    status = _effective_status(prefs, now=utcnow_naive())
    if status in {"SUSPENDIDA", "CANCELADA", "VENCIDA"}:
        labels = {"SUSPENDIDA": "suspendido", "CANCELADA": "cancelado", "VENCIDA": "vencido"}
        return AIAccess(False, f"El plan IA de tu empresa está {labels[status]}. Contactá a soporte.", plan)
    if status == "PENDIENTE":
        return AIAccess(False, "Tu plan IA está pendiente de activación.", plan)

    if key == "crm" and plan["code"] != "pro":
        return AIAccess(False, "CRM comercial requiere IA PRO.", plan)

    if key in AI_FEATURE_LABELS:
        if key == "facturas" and not plan.get("invoice_processing", False):
            required = next((item["name"] for item in AI_PLANS if item.get("invoice_processing")), "un plan superior")
            return AIAccess(False, f"{AI_FEATURE_LABELS[key]} requiere {required} o superior.", plan)
        if key == "pricing_controller" and not plan.get("pricing_controller", False):
            required = next((item["name"] for item in AI_PLANS if item.get("pricing_controller")), "un plan superior")
            return AIAccess(False, f"{AI_FEATURE_LABELS[key]} requiere {required} o superior.", plan)
        if key == "pricing_rollback" and not plan.get("pricing_rollback", False):
            required = next((item["name"] for item in AI_PLANS if item.get("pricing_rollback")), "un plan superior")
            return AIAccess(False, f"{AI_FEATURE_LABELS[key]} requiere {required} o superior.", plan)
        return AIAccess(True, None, plan)

    if key in AGENT_LABELS:
        if key not in plan["agents"]:
            required = next((item["name"] for item in AI_PLANS if key in item["agents"]), "un plan superior")
            return AIAccess(False, f"{AGENT_LABELS.get(key, 'Este agente')} requiere {required} o superior.", plan)
        return AIAccess(True, None, plan)

    return AIAccess(False, "Función IA inválida.", plan)



def lock_ai_usage(company_id: int) -> None:
    """Serialize quota decisions per company inside the current DB transaction.

    PostgreSQL advisory transaction locks close the check-then-record race without
    introducing a new production table. SQLite/test environments remain a no-op.
    """
    bind = db.session.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    # Stable positive namespace reserved for AI quota locks.
    lock_key = 7_301_000_000 + int(company_id)
    db.session.execute(db.text("SELECT pg_advisory_xact_lock(:lock_key)"), {"lock_key": lock_key})

def can_use_ai(company, agent: str, *, now: datetime | None = None) -> AIAccess:
    plan = current_plan(company)
    if plan is None:
        return AIAccess(False, "Tu empresa todavía no tiene un plan IA asignado.", None)
    from services.ai_agent.config_service import is_ai_enabled
    if not is_ai_enabled(company):
        return AIAccess(False, "Los agentes IA están pausados para esta empresa.", plan)

    key = str(agent or "").strip().lower()
    if key in {"pricing_controller", "pricing_rollback"}:
        # Pricing controller features are not chat interactions and must not
        # consume the monthly AI interaction quota.
        return can_use_ai_feature(company, key)

    effective_now = now or utcnow_naive()
    status = _effective_status(_preferences(company), now=effective_now)
    # Compania legacy sin status asignado (nunca administrada por AISubscriptionService): permitir, no romper flujo existente.
    if status in {"SUSPENDIDA", "CANCELADA", "VENCIDA"}:
        labels = {"SUSPENDIDA": "suspendido", "CANCELADA": "cancelado", "VENCIDA": "vencido"}
        return AIAccess(False, f"El plan IA de tu empresa está {labels[status]}. Contactá a soporte.", plan)
    if status == "PENDIENTE":
        return AIAccess(False, "Tu plan IA está pendiente de activación.", plan)
    if key == "facturas":
        feature_access = can_use_ai_feature(company, "facturas")
        if not feature_access.allowed:
            return feature_access
    elif ((key == "comercial" and "vendedor" not in plan["agents"]) or (key != "comercial" and key not in plan["agents"])):
        required_key = "vendedor" if key == "comercial" else key
        required = next((item["name"] for item in AI_PLANS if required_key in item["agents"]), "un plan superior")
        return AIAccess(False, f"{AGENT_LABELS.get(agent, 'Este agente')} requiere {required} o superior.", plan)
    snapshot = usage_snapshot(company.id, now=now)
    if snapshot["used_usage"] >= snapshot["included_usage"]:
        return AIAccess(False, f"Alcanzaste el límite mensual de IA. Tu plan incluye {plan['limit']:,} interacciones mensuales.".replace(",", "."), plan)
    return AIAccess(True, None, plan)


def _period_start(now: datetime) -> datetime:
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def usage_snapshot(company_id: int, *, now: datetime | None = None) -> dict[str, Any]:
    from app import Company

    company = Company.query.filter_by(id=company_id).first()
    plan = current_plan(company) if company is not None else None
    period_start = _period_start(now or utcnow_naive())
    query = ConversationMessage.query.filter(
        ConversationMessage.company_id == company_id,
        ConversationMessage.role == "assistant",
        ConversationMessage.created_at >= period_start,
    )
    # Only responses marked by record_ai_usage count. Older messages remain history.
    usage_filter = ConversationMessage.metadata_json["ai_usage_recorded"].as_boolean().is_(True)
    used = query.filter(usage_filter).count()
    included = int(plan["limit"]) if plan else 0
    percent = min(100, round((used / included) * 100)) if included else 0
    state = "normal" if percent < 80 else "near_limit" if percent < 90 else "limit_next" if percent < 100 else "limit_reached"

    # Avoid PostgreSQL JSON/group-by dialect differences here. Usage is capped by
    # the monthly plan limits, so aggregating the already-filtered usage rows in
    # Python is small and keeps this query portable across SQLite/PostgreSQL.
    usage_rows = query.filter(usage_filter).with_entities(ConversationMessage.metadata_json).all()
    by_agent: dict[str, int] = {}
    for (metadata,) in usage_rows:
        metadata = metadata or {}
        agent_key = str(metadata.get("agent_key") or "asistente").strip() or "asistente"
        by_agent[agent_key] = by_agent.get(agent_key, 0) + 1
    return {
        "period": period_start.strftime("%Y-%m"),
        "included_usage": included,
        "used_usage": used,
        "remaining_usage": max(included - used, 0),
        "percent": percent,
        "state": state,
        "by_agent": by_agent,
        "overage_enabled": False,
    }


def cost_snapshot(company_id: int, *, now: datetime | None = None) -> dict[str, Any]:
    """Aggregate measured token costs for the current AI usage period."""
    period_start = _period_start(now or utcnow_naive())
    messages = ConversationMessage.query.filter(
        ConversationMessage.company_id == company_id,
        ConversationMessage.role == "assistant",
        ConversationMessage.created_at >= period_start,
    ).all()
    total_cost = 0.0
    priced_interactions = 0
    unpriced_interactions = 0
    total_input_tokens = 0
    total_output_tokens = 0
    by_agent: dict[str, float] = {}
    by_model: dict[str, float] = {}
    by_provider: dict[str, float] = {}
    by_provider_model: dict[str, float] = {}

    for message in messages:
        metadata = message.metadata_json if isinstance(message.metadata_json, dict) else {}
        if not metadata.get("ai_usage_recorded"):
            continue
        telemetry = metadata.get("ai_usage_telemetry")
        if not isinstance(telemetry, dict):
            unpriced_interactions += 1
            continue
        cost = telemetry.get("cost") if isinstance(telemetry.get("cost"), dict) else {}
        value = float(cost.get("estimated_cost_usd") or 0)
        total_cost += value
        total_input_tokens += int(telemetry.get("input_tokens") or 0)
        total_output_tokens += int(telemetry.get("output_tokens") or 0)
        if cost.get("priced"):
            priced_interactions += 1
        else:
            unpriced_interactions += 1
        agent = str(metadata.get("agent_key") or "asistente")
        provider = str(telemetry.get("provider") or "unknown").strip().lower() or "unknown"
        model = str(telemetry.get("model") or "unknown").strip() or "unknown"
        provider_model = f"{provider}:{model}"
        by_agent[agent] = by_agent.get(agent, 0.0) + value
        by_model[model] = by_model.get(model, 0.0) + value
        by_provider[provider] = by_provider.get(provider, 0.0) + value
        by_provider_model[provider_model] = by_provider_model.get(provider_model, 0.0) + value

    return {
        "period": period_start.strftime("%Y-%m"),
        "currency": "USD",
        "estimated_cost_usd": round(total_cost, 8),
        "input_tokens": total_input_tokens,
        "output_tokens": total_output_tokens,
        "total_tokens": total_input_tokens + total_output_tokens,
        "priced_interactions": priced_interactions,
        "unpriced_interactions": unpriced_interactions,
        "by_agent": {key: round(value, 8) for key, value in by_agent.items()},
        "by_model": {key: round(value, 8) for key, value in by_model.items()},
        "by_provider": {key: round(value, 8) for key, value in by_provider.items()},
        "by_provider_model": {key: round(value, 8) for key, value in by_provider_model.items()},
    }


def usage_history(company_id: int) -> list[dict[str, Any]]:
    """Return preserved monthly usage periods from the conversation history."""
    messages = ConversationMessage.query.filter(
        ConversationMessage.company_id == company_id,
        ConversationMessage.role == "assistant",
    ).all()
    periods: dict[str, dict[str, Any]] = {}
    for message in messages:
        metadata = message.metadata_json if isinstance(message.metadata_json, dict) else {}
        if not metadata.get("ai_usage_recorded"):
            continue
        period = str(metadata.get("ai_usage_period") or message.created_at.strftime("%Y-%m"))
        item = periods.setdefault(period, {"period": period, "used_usage": 0, "by_agent": {}})
        item["used_usage"] += 1
        agent = metadata.get("agent_key") or "asistente"
        item["by_agent"][agent] = item["by_agent"].get(agent, 0) + 1
    return [periods[key] for key in sorted(periods, reverse=True)]


def record_ai_usage(
    *,
    company_id: int,
    agent_id: int,
    conversation_id: int,
    user_id: int | None,
    external_actor_id: str | None = None,
    interaction_type: str,
    message_id: int,
    telemetry: dict[str, Any] | None = None,
) -> bool:
    """Mark one successful response as the commercial usage event and preserve provider telemetry."""
    message = ConversationMessage.query.filter_by(
        id=message_id,
        company_id=company_id,
        conversation_id=conversation_id,
        role="assistant",
    ).first()
    if message is None:
        return False
    metadata = dict(message.metadata_json or {}) if isinstance(message.metadata_json, dict) else {}
    if metadata.get("ai_usage_recorded"):
        return False
    metadata.update({
        "ai_usage_recorded": True,
        "ai_usage_period": utcnow_naive().strftime("%Y-%m"),
        "agent_id": agent_id,
        "agent_key": metadata.get("agent_key") or interaction_type,
        "actor_user_id": user_id,
        "external_actor_id": external_actor_id,
        "interaction_type": interaction_type,
    })
    if isinstance(telemetry, dict):
        # Telemetry is observational only in this phase: it does not alter
        # plan limits, billing, or access decisions.
        metadata["ai_usage_telemetry"] = {
            "provider": telemetry.get("provider"),
            "model": telemetry.get("model"),
            "provider_calls": int(telemetry.get("provider_calls") or 0),
            "tool_rounds": int(telemetry.get("tool_rounds") or 0),
            "input_tokens": int(telemetry.get("input_tokens") or 0),
            "output_tokens": int(telemetry.get("output_tokens") or 0),
            "total_tokens": int(telemetry.get("total_tokens") or 0),
        }
        from services.ai_agent.cost_service import estimate_ai_cost
        metadata["ai_usage_telemetry"]["cost"] = estimate_ai_cost(metadata["ai_usage_telemetry"])
    message.metadata_json = metadata
    return True
