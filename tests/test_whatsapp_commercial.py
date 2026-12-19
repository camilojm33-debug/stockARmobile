import json
from unittest.mock import patch

import pytest

import app as stock_app
from app import Company, SaaSLead, SaaSLeadConsent, User, db
from services.ai_agent.orchestrator_v2 import AgentRuntime
from services.ai_agent.usage_service import can_use_ai
from services.saas_commercial_whatsapp import (
    COMMERCIAL_AGENT_CONFIG_VERSION,
    COMMERCIAL_AGENT_NAME,
    COMMERCIAL_COMPANY_MARKER,
    capture_inbound_lead,
    delete_commercial_conversation,
    get_commercial_company,
    get_commercial_conversation,
    is_commercial_phone_number_id,
    process_commercial_message,
)
from stockarmobile.models.conversations import Agent, AgentConfiguration, ConversationMessage, ConversationParticipant, Conversation


@pytest.fixture
def commercial_database(monkeypatch):
    stock_app.app.config["TESTING"] = True
    stock_app.app.config["WTF_CSRF_ENABLED"] = False

    monkeypatch.setenv("WHATSAPP_COMMERCIAL_ENABLED", "1")
    monkeypatch.setenv("WHATSAPP_COMMERCIAL_PHONE_NUMBER_ID", "COMMERCIAL_PHONE_QA")
    monkeypatch.setenv("WHATSAPP_COMMERCIAL_WABA_ID", "COMMERCIAL_WABA_QA")
    monkeypatch.setenv("WHATSAPP_COMMERCIAL_ACCESS_TOKEN", "token-for-qa")

    with stock_app.app.app_context():
        db.drop_all()
        db.create_all()

        company = Company(
            name="StockArMobile Comercial",
            active=True,
            language="es",
            timezone="America/Argentina/Buenos_Aires",
            currency="ARS",
            date_format="%Y-%m-%d",
            numbering_format="es_AR",
            preferences_json=json.dumps({
                "internal_channel": COMMERCIAL_COMPANY_MARKER,
                "ai_agent": {
                    "enabled": True,
                    "plan_code": "pro",
                    "status": "ACTIVA",
                    "whatsapp": {"enabled": False, "phone_number_id": ""},
                },
            }),
        )
        db.session.add(company)
        actor = User(
            username="qa_superadmin",
            email="qa-superadmin@local",
            password_hash="unused",
            role="superadmin",
            active=True,
            company_id=None,
        )
        db.session.add(actor)
        db.session.flush()

        agent = Agent(
            company_id=company.id,
            name=COMMERCIAL_AGENT_NAME,
            description="QA commercial agent",
            active=True,
        )
        db.session.add(agent)
        db.session.flush()
        db.session.add(AgentConfiguration(
            company_id=company.id,
            agent_id=agent.id,
            model="gemini-3.6-flash",
            language="es-AR",
            max_tokens=900,
            temperature=0.20,
            system_prompt="QA commercial agent.",
        ))
        db.session.commit()

        yield {"company": company, "actor": actor}

        db.session.remove()
        db.drop_all()


def test_commercial_phone_gate_is_opt_in_and_exact(commercial_database, monkeypatch):
    assert is_commercial_phone_number_id("COMMERCIAL_PHONE_QA") is True
    assert is_commercial_phone_number_id("ANOTHER_PHONE") is False
    monkeypatch.setenv("WHATSAPP_COMMERCIAL_ENABLED", "0")
    assert is_commercial_phone_number_id("COMMERCIAL_PHONE_QA") is False


def test_commercial_company_resolution_requires_internal_marker(commercial_database):
    company = get_commercial_company()
    assert company is not None
    assert company.name == "StockArMobile Comercial"
    assert company.preferences_json and COMMERCIAL_COMPANY_MARKER in company.preferences_json


def test_commercial_usage_reuses_vendor_entitlement(commercial_database):
    company = commercial_database["company"]
    assert can_use_ai(company, "comercial").allowed is True

    company.preferences_json = json.dumps({
        "internal_channel": COMMERCIAL_COMPANY_MARKER,
        "ai_agent": {"enabled": True, "plan_code": "inicio", "status": "ACTIVA"},
    })
    db.session.commit()
    assert can_use_ai(company, "comercial").allowed is False


def test_capture_inbound_lead_is_tenant_neutral_and_idempotent(commercial_database):
    first_id = capture_inbound_lead("549999000111", "Hola, quiero conocer StockArMobile")
    second_id = capture_inbound_lead("549999000111", "También quisiera saber el precio")
    assert first_id == second_id

    lead = SaaSLead.query.get(first_id)
    assert lead is not None
    assert lead.company_id is None
    assert lead.whatsapp == "549999000111"
    assert lead.source == "whatsapp_comercial"
    assert lead.consent is not None
    assert lead.consent.whatsapp_status == "unknown"
    assert "Hola, quiero conocer StockArMobile" in lead.notes
    assert "También quisiera saber el precio" in lead.notes
    assert SaaSLead.query.filter_by(whatsapp="549999000111").count() == 1


def test_commercial_conversation_uses_dedicated_agent_and_channel(commercial_database):
    company = commercial_database["company"]
    conversation = get_commercial_conversation(company.id, "549999000111")
    assert conversation.channel == "whatsapp_commercial"
    assert conversation.agent_id is not None
    agent = Agent.query.get(conversation.agent_id)
    assert agent is not None
    assert agent.name == COMMERCIAL_AGENT_NAME


def test_superadmin_commercial_agent_uses_current_versioned_offer_prompt(commercial_database):
    from services.ai_agent.orchestrator_v2 import COMMERCIAL_SYSTEM_PROMPT

    company = commercial_database["company"]
    conversation = get_commercial_conversation(company.id, "549999000444")
    config = AgentConfiguration.query.filter_by(
        company_id=company.id,
        agent_id=conversation.agent_id,
    ).one()

    assert COMMERCIAL_AGENT_CONFIG_VERSION in config.system_prompt
    assert "dos familias comerciales" in COMMERCIAL_SYSTEM_PROMPT
    assert "consultar_oferta_stockarmobile" in COMMERCIAL_SYSTEM_PROMPT
    assert "modalidad de pago" in COMMERCIAL_SYSTEM_PROMPT


def test_commercial_runtime_exposes_only_offer_tool(commercial_database):
    company = commercial_database["company"]
    definitions = AgentRuntime._tool_definitions("comercial", company_id=company.id)
    names = {item["function"]["name"] for item in definitions}
    assert names == {"consultar_oferta_stockarmobile", "iniciar_contratacion_stockarmobile"}
    assert "buscar_producto" not in names
    assert "buscar_cliente" not in names
    assert "preparar_pedido" not in names


def test_commercial_runtime_blocks_biblical_question_before_provider_call(commercial_database):
    company = commercial_database["company"]
    conversation = get_commercial_conversation(company.id, "549999000333")

    class CapturingProvider:
        def __init__(self):
            self.calls = []

        def generate(self, **payload):
            self.calls.append(payload)
            return {"content": "No debería generarse una respuesta del modelo."}

    provider = CapturingProvider()
    result = AgentRuntime.process(
        company_id=company.id,
        conversation_id=conversation.id,
        message="¿Qué dice la Biblia sobre el perdón?",
        channel="whatsapp_commercial",
        sender_id=None,
        external_message_id="wamid.QA.SCOPE.001",
        idempotency_key="whatsapp-commercial:wamid.QA.SCOPE.001",
        metadata={"channel": "whatsapp_commercial", "commercial_acquisition": True},
        provider_override=provider,
    )

    assert result["status"] == "completed"
    assert result["scope_guard"] == {"blocked": True, "category": "religion"}
    assert "Soy el asistente comercial de StockArMobile." in result["content"]
    assert "Biblia" not in result["content"]
    assert provider.calls == []

    response = ConversationMessage.query.filter_by(
        company_id=company.id,
        conversation_id=conversation.id,
        role="assistant",
    ).order_by(ConversationMessage.id.desc()).first()
    assert response is not None
    assert response.metadata_json["scope_guard"] == {"blocked": True, "category": "religion"}
    assert response.metadata_json["ai_usage_telemetry"]["provider_calls"] == 0


def test_commercial_message_can_retry_send_after_runtime_duplicate(commercial_database):
    sends = []
    runtime_calls = []

    def fake_runtime(**kwargs):
        runtime_calls.append(kwargs)
        if len(runtime_calls) == 1:
            return {"status": "completed", "content": "Respuesta comercial QA"}
        return {"status": "duplicate", "content": "Respuesta comercial QA"}

    def fake_send(company, *, to, body):
        sends.append((company.id, to, body))
        return {"status": "accepted"}

    with patch(
        "services.ai_agent.orchestrator_v2.AgentRuntime.process",
        side_effect=fake_runtime,
    ), patch(
        "services.ai_agent.whatsapp_service.WhatsAppService.send_text",
        side_effect=fake_send,
    ):
        first = process_commercial_message(
            phone_number_id="COMMERCIAL_PHONE_QA",
            sender="549999000111",
            external_id="wamid.QA.COMM.001",
            text="Hola",
        )
        second = process_commercial_message(
            phone_number_id="COMMERCIAL_PHONE_QA",
            sender="549999000111",
            external_id="wamid.QA.COMM.001",
            text="Hola",
        )

    assert first["status"] == "completed"
    assert second["status"] == "duplicate"
    assert len(sends) == 2
    assert runtime_calls[0]["company_id"] == commercial_database["company"].id
    assert runtime_calls[0]["channel"] == "whatsapp_commercial"
    assert runtime_calls[0]["metadata"]["commercial_acquisition"] is True


def test_commercial_human_request_pauses_ai_and_persists_turn(commercial_database):
    sends = []
    runtime_calls = []

    def fake_runtime(**kwargs):
        runtime_calls.append(kwargs)
        return {"status": "completed", "content": "Respuesta IA inesperada"}

    def fake_send(company, *, to, body):
        sends.append((company.id, to, body))
        return {"status": "accepted"}

    with patch(
        "services.ai_agent.orchestrator_v2.AgentRuntime.process",
        side_effect=fake_runtime,
    ), patch(
        "services.ai_agent.whatsapp_service.WhatsAppService.send_text",
        side_effect=fake_send,
    ):
        result = process_commercial_message(
            phone_number_id="COMMERCIAL_PHONE_QA",
            sender="549999000111",
            external_id="wamid.QA.HUMAN.001",
            text="Quiero hablar con una persona",
        )

    assert result["status"] == "human"
    assert runtime_calls == []
    assert len(sends) == 1
    assert "persona" in sends[0][2].lower()

    conversation = get_commercial_conversation(
        commercial_database["company"].id,
        "549999000111",
    )
    messages = (
        db.session.query(ConversationMessage)
        .filter_by(conversation_id=conversation.id)
        .order_by(ConversationMessage.id.asc())
        .all()
    )
    assert [message.sender_type for message in messages] == ["user", "agent"]
    assert messages[0].external_message_id == "wamid.QA.HUMAN.001"

    with patch(
        "services.ai_agent.orchestrator_v2.AgentRuntime.process",
        side_effect=fake_runtime,
    ), patch(
        "services.ai_agent.whatsapp_service.WhatsAppService.send_text",
        side_effect=fake_send,
    ):
        paused = process_commercial_message(
            phone_number_id="COMMERCIAL_PHONE_QA",
            sender="549999000111",
            external_id="wamid.QA.HUMAN.002",
            text="Sigo esperando al asesor",
        )

    assert paused["status"] == "human_paused"
    assert runtime_calls == []
    assert len(sends) == 1


def test_commercial_human_operator_can_reply_and_resume_ai(commercial_database):
    company = commercial_database["company"]
    conversation = get_commercial_conversation(company.id, "549999000222")
    db.session.commit()

    with patch(
        "services.ai_agent.whatsapp_service.WhatsAppService.send_text",
        return_value={"status": "accepted"},
    ):
        from services.saas_commercial_whatsapp import _set_commercial_attention, send_commercial_human_message, clear_commercial_attention
        _set_commercial_attention(
            conversation,
            status="human",
            user_id=commercial_database["actor"].id,
            reason="Prueba de atención humana",
        )
        db.session.commit()
        result = send_commercial_human_message(
            company=company,
            conversation=conversation,
            body="Hola, soy del equipo de StockArMobile.",
            user_id=commercial_database["actor"].id,
        )

    assert result["status"] == "sent"
    human_message = (
        db.session.query(ConversationMessage)
        .filter_by(conversation_id=conversation.id, sender_type="human")
        .order_by(ConversationMessage.id.desc())
        .first()
    )
    assert human_message is not None
    assert human_message.content == "Hola, soy del equipo de StockArMobile."
    clear_commercial_attention(conversation)
    db.session.commit()

    with patch(
        "services.ai_agent.orchestrator_v2.AgentRuntime.process",
        return_value={"status": "completed", "content": "Ahora sigue Comercial IA."},
    ) as runtime, patch(
        "services.ai_agent.whatsapp_service.WhatsAppService.send_text",
        return_value={"status": "accepted"},
    ):
        resumed = process_commercial_message(
            phone_number_id="COMMERCIAL_PHONE_QA",
            sender="549999000222",
            external_id="wamid.QA.HUMAN.003",
            text="Volví, quiero continuar con la información",
        )

    assert resumed["status"] == "completed"
    assert runtime.called


def test_delete_commercial_conversation_removes_chat_only(commercial_database):
    company = commercial_database["company"]
    commercial = get_commercial_conversation(company.id, "549999000333")
    commercial.metadata_json = {"commercial_acquisition": True}

    first_message = ConversationMessage(
        company_id=company.id,
        conversation_id=commercial.id,
        sender_type="user",
        role="user",
        content="Mensaje a borrar",
        external_message_id="wamid.DELETE.001",
    )
    second_message = ConversationMessage(
        company_id=company.id,
        conversation_id=commercial.id,
        sender_type="agent",
        role="assistant",
        content="Respuesta a borrar",
        external_message_id="wamid.DELETE.002",
    )
    participant = ConversationParticipant(
        company_id=company.id,
        conversation_id=commercial.id,
        participant_type="prospect",
        display_name="Prospecto QA",
    )
    db.session.add_all([first_message, second_message, participant])

    other = Conversation(
        company_id=company.id,
        channel="whatsapp",
        external_conversation_id="549999000444",
        status="open",
        metadata_json={},
    )
    db.session.add(other)
    db.session.commit()

    lead_id = capture_inbound_lead("549999000333", "No borrar este lead")
    result = delete_commercial_conversation(commercial.id)
    db.session.commit()

    assert result["conversation_id"] == commercial.id
    assert result["messages_deleted"] == 2
    assert result["participants_deleted"] == 1

    assert Conversation.query.filter_by(id=commercial.id).first() is None
    assert ConversationMessage.query.filter_by(conversation_id=commercial.id).count() == 0
    assert ConversationParticipant.query.filter_by(conversation_id=commercial.id).count() == 0

    assert Conversation.query.filter_by(id=other.id, company_id=company.id, channel="whatsapp").first() is not None
    assert SaaSLead.query.filter_by(id=lead_id).first() is not None


def test_delete_commercial_conversation_cannot_delete_tenant_conversation(commercial_database):
    company = commercial_database["company"]
    tenant_like = Conversation(
        company_id=company.id,
        channel="whatsapp",
        external_conversation_id="549999000555",
        status="open",
        metadata_json={},
    )
    db.session.add(tenant_like)
    db.session.commit()

    with pytest.raises(ValueError):
        delete_commercial_conversation(tenant_like.id)

    assert Conversation.query.filter_by(id=tenant_like.id, channel="whatsapp").first() is not None


def test_commercial_campaign_status_webhook_updates_delivery_read_and_failure(commercial_database):
    from app import SaaSCampaign, SaaSCampaignRecipient, SaaSLead, db
    from whatsapp_agent import _record_commercial_campaign_status

    company = commercial_database["company"]
    lead = SaaSLead(
        company_name="Status Test",
        contact_name="Contacto",
        whatsapp="549999000777",
        whatsapp_consent_status="opted_in",
        created_by_user_id=commercial_database["actor"].id,
    )
    db.session.add(lead)
    db.session.flush()

    campaign = SaaSCampaign(
        name="Status campaign",
        subject="Hola",
        channel="whatsapp",
        status="ENVIANDO",
        body_html="<p>Hola</p>",
        created_by_user_id=commercial_database["actor"].id,
        target_count=1,
        sent_count=1,
    )
    db.session.add(campaign)
    db.session.flush()

    recipient = SaaSCampaignRecipient(
        campaign_id=campaign.id,
        lead_id=lead.id,
        channel="whatsapp",
        destination=lead.whatsapp,
        status="sent",
        provider_message_id="wamid.status.001",
    )
    db.session.add(recipient)
    db.session.commit()

    delivered = _record_commercial_campaign_status([
        ("COMMERCIAL_PHONE_QA", "wamid.status.001", "delivered", "549999000777", {}),
    ])
    db.session.commit()
    assert delivered == 1
    assert recipient.delivered_at is not None
    assert recipient.provider_status == "delivered"

    read = _record_commercial_campaign_status([
        ("COMMERCIAL_PHONE_QA", "wamid.status.001", "read", "549999000777", {}),
    ])
    db.session.commit()
    assert read == 1
    assert recipient.opened_at is not None
    assert recipient.delivered_at is not None
    assert recipient.provider_status == "read"

    # Once the dispatcher has finished, a provider delivery failure must
    # correct the campaign result instead of leaving it displayed as sent.
    campaign.status = "ENVIADA"
    failed = _record_commercial_campaign_status([
        ("COMMERCIAL_PHONE_QA", "wamid.status.001", "failed", "549999000777", {
            "errors": [{"title": "Undeliverable"}],
        }),
    ])
    db.session.commit()
    assert failed == 1
    assert recipient.status == "failed"
    assert recipient.provider_status == "failed"
    assert campaign.failed_count == 1
    assert campaign.status == "FALLIDA"


def test_crm_email_message_delete_is_tenant_scoped_and_prevents_reimport(commercial_database):
    from services.saas_commercial_service import (
        capture_inbound_email,
        delete_commercial_conversation_message,
    )
    from stockarmobile.models.conversations import ConversationMessage

    company = commercial_database["company"]
    captured = capture_inbound_email(
        sender_email="prospect@example.com",
        subject="Consulta StockArMobile",
        text="Quiero conocer los planes.",
        external_message_id="<crm-delete-001@example.com>",
        recipient_email="stockarmobile@gmail.com",
    )
    assert captured["status"] == "received"

    rows = __import__("saas")._crm_inbox_rows(company, state="all")
    row = next(item for item in rows if item["conversation_id"] == captured["conversation_id"])
    assert row["channel"] == "email_commercial"
    assert row["email"] == "prospect@example.com"
    assert row["latest_text"] == "Quiero conocer los planes."
    assert row["subject"] == "Consulta StockArMobile"
    assert row["is_new_contact"] is True

    message = ConversationMessage.query.filter_by(
        company_id=company.id,
        conversation_id=captured["conversation_id"],
        external_message_id="<crm-delete-001@example.com>",
    ).first()
    assert message is not None
    assert message.content == "Asunto: Consulta StockArMobile\n\nQuiero conocer los planes."
    assert "\\n" not in message.content

    message = (
        ConversationMessage.query
        .filter_by(id=captured["message_id"], company_id=company.id)
        .first()
    )
    assert message is not None

    deleted = delete_commercial_conversation_message(
        db.session,
        message_id=message.id,
        company_id=company.id,
    )
    db.session.commit()

    assert deleted["conversation_id"] == captured["conversation_id"]
    assert deleted["channel"] == "email_commercial"
    assert deleted["email_tombstone"] is True
    assert ConversationMessage.query.filter_by(id=message.id).first() is None

    repeated = capture_inbound_email(
        sender_email="prospect@example.com",
        subject="Consulta StockArMobile",
        text="Quiero conocer los planes.",
        external_message_id="<crm-delete-001@example.com>",
        recipient_email="stockarmobile@gmail.com",
    )
    assert repeated["status"] == "ignored_deleted"
    assert ConversationMessage.query.filter_by(
        company_id=company.id,
        conversation_id=captured["conversation_id"],
        external_message_id="<crm-delete-001@example.com>",
    ).count() == 0


def test_crm_inbox_search_finds_conversations_older_than_first_page(commercial_database):
    from datetime import datetime, timedelta
    from stockarmobile.models.conversations import ConversationMessage

    company = commercial_database["company"]
    actor = commercial_database["actor"]
    base = datetime(2026, 1, 1)
    for index in range(51):
        created_at = base + timedelta(days=index)
        sender_email = "older-match@example.test" if index == 0 else f"contact-{index}@example.test"
        conversation = Conversation(
            company_id=company.id,
            channel="email_commercial",
            external_conversation_id=f"email:{sender_email}",
            status="open",
            metadata_json={"sender_email": sender_email},
            created_at=created_at,
            updated_at=created_at,
        )
        db.session.add(conversation)
        db.session.flush()
        db.session.add(ConversationMessage(
            company_id=company.id,
            conversation_id=conversation.id,
            sender_type="user",
            role="user",
            content="Consulta comercial",
            metadata_json={},
            created_at=created_at,
        ))
    db.session.commit()

    client = stock_app.app.test_client()
    with client.session_transaction() as browser_session:
        browser_session["_user_id"] = str(actor.id)
        browser_session["_fresh"] = True
    response = client.get("/superadmin/crm/inbox?q=older-match")

    assert response.status_code == 200
    assert b"older-match@example.test" in response.data
    assert b"1 en esta p\xc3\xa1gina" in response.data


def test_crm_message_delete_rejects_non_commercial_conversation(commercial_database):
    from services.saas_commercial_service import delete_commercial_conversation_message
    from stockarmobile.models.conversations import Conversation, ConversationMessage

    company = commercial_database["company"]
    conversation = Conversation(
        company_id=company.id,
        channel="whatsapp",
        external_conversation_id="549999001234",
        status="open",
        metadata_json={},
    )
    db.session.add(conversation)
    db.session.flush()
    message = ConversationMessage(
        company_id=company.id,
        conversation_id=conversation.id,
        sender_type="user",
        role="user",
        content="No tocar esta conversación",
    )
    db.session.add(message)
    db.session.commit()

    with pytest.raises(ValueError):
        delete_commercial_conversation_message(
            db.session,
            message_id=message.id,
            company_id=company.id,
        )

    assert ConversationMessage.query.filter_by(id=message.id).first() is not None


def test_crm_message_delete_does_not_remove_recorded_ai_usage(commercial_database):
    from services.saas_commercial_service import delete_commercial_conversation_message
    from stockarmobile.models.conversations import ConversationMessage

    company = commercial_database["company"]
    conversation = Conversation(
        company_id=company.id,
        channel="whatsapp_commercial",
        external_conversation_id="549999008888",
        status="open",
        metadata_json={},
    )
    db.session.add(conversation)
    db.session.flush()
    message = ConversationMessage(
        company_id=company.id,
        conversation_id=conversation.id,
        sender_type="agent",
        role="assistant",
        content="Respuesta de IA",
        metadata_json={"ai_usage_recorded": True},
    )
    db.session.add(message)
    db.session.commit()

    with pytest.raises(ValueError):
        delete_commercial_conversation_message(
            db.session,
            message_id=message.id,
            company_id=company.id,
        )

    assert ConversationMessage.query.filter_by(id=message.id).first() is not None



def test_gmail_inbound_capture_persists_original_thread_metadata(commercial_database):
    from app import SaaSLead
    from services.saas_commercial_service import capture_inbound_email

    first = capture_inbound_email(
        sender_email="prospect@gmail.com",
        subject="Consulta comercial",
        text="Quiero conocer los planes.",
        external_message_id="<message-1@gmail.com>",
        recipient_email="stockarmobile@gmail.com",
    )
    result = capture_inbound_email(
        sender_email="prospect@gmail.com",
        subject="Consulta comercial",
        text="Quiero conocer los planes.",
        external_message_id="<message-1@gmail.com>",
        recipient_email="stockarmobile@gmail.com",
        thread_id="gmail-thread-1",
        rfc_message_id="<message-1@gmail.com>",
        references="<root@gmail.com>",
    )
    conversation = Conversation.query.filter_by(
        company_id=commercial_database["company"].id,
        channel="email_commercial",
        external_conversation_id="email:prospect@gmail.com",
    ).first()
    inbound = ConversationMessage.query.filter_by(
        conversation_id=conversation.id,
        external_message_id="<message-1@gmail.com>",
    ).first()

    assert first["status"] == "received"
    assert result["status"] == "duplicate"
    assert conversation.metadata_json["gmail_thread_id"] == "gmail-thread-1"
    assert conversation.metadata_json["subject"] == "Consulta comercial"
    assert inbound.metadata_json["rfc_message_id"] == "<message-1@gmail.com>"
    assert inbound.metadata_json["references"] == "<root@gmail.com>"



def test_commercial_template_validation_requires_meta_approved_marketing(commercial_database, monkeypatch):
    from services.saas_commercial_whatsapp import validate_commercial_whatsapp_template

    monkeypatch.setattr(
        "services.ai_agent.config_service.get_whatsapp_connection",
        lambda company: {
            "enabled": True,
            "phone_number_id": "COMMERCIAL_PHONE_QA",
            "business_account_id": "COMMERCIAL_WABA_QA",
            "access_token": "token-for-qa",
            "display_phone_number": "+54 9 11 5555-1234",
        },
    )
    monkeypatch.setattr(
        "services.ai_agent.whatsapp_master_template_service._list_waba_templates",
        lambda waba_id, access_token: [
            {"name": "approved_marketing", "language": "es_AR", "status": "APPROVED", "category": "MARKETING", "components": [{"type": "BODY", "text": "Hola {{1}}, {{2}}, {{3}}"}]},
            {"name": "pending_marketing", "language": "es_AR", "status": "PENDING", "category": "MARKETING"},
            {"name": "approved_utility", "language": "es_AR", "status": "APPROVED", "category": "UTILITY"},
        ],
    )

    approved = validate_commercial_whatsapp_template("approved_marketing", "es_AR")
    pending = validate_commercial_whatsapp_template("pending_marketing", "es_AR")
    utility = validate_commercial_whatsapp_template("approved_utility", "es_AR")

    assert approved["ok"] is True
    assert pending["ok"] is False
    assert pending["status"] == "PENDING"
    assert utility["ok"] is False
    assert utility["category"] == "UTILITY"
