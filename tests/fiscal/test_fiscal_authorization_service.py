from datetime import date, datetime, timedelta
from decimal import Decimal
import json
from types import SimpleNamespace

import pytest

from app import Company, FiscalConnection, FiscalDocument, FiscalDocumentEvent, FiscalPointOfSale, db
import services.fiscal.authorization_service as authorization_module
from services.fiscal.authorization_service import FiscalAuthorizationService, _last_authorized_number, _validate_consulted_document
from services.fiscal.exceptions import FiscalAuthorizationError, FiscalAuthorizationUnknown, FiscalConfigurationError


def _pending_document(company, connection, *, source_id=1):
    document = FiscalDocument(
        company_id=company.id,
        connection_id=connection.id,
        source_type="sale",
        source_id=source_id,
        idempotency_key=f"sale:{company.id}:{source_id}:test",
        issuer_cuit=connection.issuer_cuit,
        environment=connection.environment,
        cbte_tipo=6,
        pos_number=1,
        cbte_number=1,
        status="pending",
        receiver_doc_type=99,
        receiver_doc_number="0",
        currency_code="PES",
        exchange_rate=Decimal("1"),
        total_amount=Decimal("121.00"),
        request_fingerprint="a" * 64,
        request_payload_json="{}",
    )
    db.session.add(document)
    db.session.flush()
    connection.issuance_lock_key = document.idempotency_key
    connection.issuance_lock_acquired_at = datetime.utcnow()
    db.session.flush()
    return document


def _grant_business_plan(company):
    """Fiscal route tests must use the plan that now includes ARCA."""
    from app import Plan, Subscription
    from services.plan_service import PlanService

    PlanService.ensure_defaults(db.session)
    plan = Plan.query.filter_by(code="business").one()
    db.session.add(Subscription(
        company_id=company.id,
        plan_id=plan.id,
        status="active",
    ))
    db.session.flush()


def _tenant_connection(name):
    company = Company(name=name, active=True, tax_id="20123456786")
    db.session.add(company)
    db.session.flush()
    connection = FiscalConnection(
        company_id=company.id,
        mode="own",
        environment="homologacion",
        issuer_cuit="20123456786",
        status="ready",
    )
    db.session.add(connection)
    db.session.flush()
    return company, connection


def test_mark_authorized_persists_cae_due_date_event_and_releases_tenant_lock(app):
    with app.app_context():
        company, connection = _tenant_connection("ARCA authorized lifecycle")
        document = _pending_document(company, connection)

        FiscalAuthorizationService._mark_authorized(
            db.session,
            document,
            {
                "Resultado": "A",
                "CAE": "12345678901234",
                "CAEFchVto": "20261215",
                "Observaciones": {"Obs": [{"Code": 100, "Msg": "Autorizado"}]},
            },
        )

        db.session.refresh(document)
        db.session.refresh(connection)
        event = FiscalDocumentEvent.query.filter_by(
            company_id=company.id,
            fiscal_document_id=document.id,
            event_type="authorization_approved",
        ).first()

        assert document.status == "authorized"
        assert document.cae == "12345678901234"
        assert str(document.cae_due_date) == "2026-12-15"
        assert document.authorized_at is not None
        assert connection.issuance_lock_key is None
        assert connection.issuance_lock_acquired_at is None
        assert event is not None
        assert "12345678901234" not in (event.details_json or "")


def test_fiscal_event_details_redact_nested_credentials(app):
    with app.app_context():
        company, connection = _tenant_connection("ARCA event secret redaction")
        document = _pending_document(company, connection)

        authorization_module._record_event(
            db.session,
            document=document,
            event_type="test_response",
            summary="Response captured",
            details={
                "response": {"Resultado": "A", "Token": "token-secret"},
                "Sign": "signature-secret",
                "private-key": "private-key-secret",
                "message": "WSAA Token=inline-token-secret; Sign: inline-sign-secret; Authorization: Bearer inline-bearer-secret; XML: <token>xml-token-secret</token><sign>xml-sign-secret</sign>",
                "cae": "12345678901234",
            },
        )
        db.session.commit()
        event = FiscalDocumentEvent.query.filter_by(
            company_id=company.id,
            fiscal_document_id=document.id,
            event_type="test_response",
        ).one()
        details = json.loads(event.details_json)

        assert details["response"] == {"Resultado": "A", "Token": "[REDACTED]"}
        assert details["Sign"] == "[REDACTED]"
        assert details["private-key"] == "[REDACTED]"
        assert details["cae"] == "12345678901234"
        assert "token-secret" not in event.details_json
        assert "signature-secret" not in event.details_json
        assert "private-key-secret" not in event.details_json
        assert "inline-token-secret" not in event.details_json
        assert "inline-sign-secret" not in event.details_json
        assert "inline-bearer-secret" not in event.details_json
        assert "xml-token-secret" not in event.details_json
        assert "xml-sign-secret" not in event.details_json
        assert details["message"].count("[REDACTED]") >= 5


def test_authorization_summary_redacts_nested_secrets(app):
    company, connection = _tenant_connection("ARCA response sanitization")
    document = _pending_document(company, connection)
    FiscalAuthorizationService._mark_authorized(
        db.session, document,
        {"Resultado": "A", "CAE": "12345678901234", "CAEFchVto": "20271231"},
        response={"nested": [{"Token": "synthetic-token", "Sign": "synthetic-sign", "private_key": "synthetic-key"}]},
    )
    db.session.refresh(document)
    summary = json.loads(document.response_summary_json)
    assert summary["nested"][0] == {"Token": "[REDACTED]", "Sign": "[REDACTED]", "private_key": "[REDACTED]"}
    assert "synthetic-token" not in document.response_summary_json


def test_recovery_route_requires_and_audits_reason(app, monkeypatch):
    from app import AuditLog, User

    company = Company(name="Recovery audit", active=True)
    db.session.add(company)
    db.session.flush()
    _grant_business_plan(company)
    user = User(username="recovery_admin", email="recovery-admin@example.test", password_hash="x", role="admin", active=True, company_id=company.id)
    db.session.add(user)
    db.session.commit()
    monkeypatch.setattr(FiscalAuthorizationService, "recover_interrupted_issuance", staticmethod(lambda *args, **kwargs: {"status": "no_lock", "document": None}))
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(user.id)
        session["_fresh"] = True
    endpoint = "/admin/facturacion/arca/api/recuperar-bloqueo"
    assert client.post(endpoint, json={}).status_code == 400
    assert client.post(endpoint, json={"reason": "proceso_interrumpido"}).status_code == 200
    audit = AuditLog.query.filter_by(action="fiscal_recovery_requested", company_id=company.id).one()
    assert audit.user_id == user.id
    assert "proceso_interrumpido" in audit.detail


def test_invalid_cae_response_stays_unknown_and_keeps_lock_for_reconciliation(app):
    with app.app_context():
        company, connection = _tenant_connection("ARCA invalid authorization response")
        document = _pending_document(company, connection, source_id=2)

        with pytest.raises(FiscalAuthorizationUnknown, match="sin un CAE válido"):
            FiscalAuthorizationService._mark_authorized(
                db.session,
                document,
                {"Resultado": "A", "CAE": "1234", "CAEFchVto": "20261215"},
            )

        db.session.refresh(document)
        db.session.refresh(connection)
        event = FiscalDocumentEvent.query.filter_by(
            company_id=company.id,
            fiscal_document_id=document.id,
            event_type="authorization_response_invalid",
        ).first()

        assert document.status == "unknown"
        assert document.cae is None
        assert connection.issuance_lock_key == document.idempotency_key
        assert event is not None
        assert "CAE válido" in event.summary


@pytest.mark.parametrize("due_date", [None, "", "20261301", "20260230"])
def test_authorization_without_valid_cae_expiry_remains_unknown(app, due_date):
    company, connection = _tenant_connection("ARCA invalid expiry")
    document = _pending_document(company, connection)

    with pytest.raises(FiscalAuthorizationUnknown):
        FiscalAuthorizationService._mark_authorized(
            db.session, document,
            {"Resultado": "A", "CAE": "12345678901234", "CAEFchVto": due_date},
        )

    db.session.refresh(document)
    db.session.refresh(connection)
    assert document.status == "unknown"
    assert document.cae is None
    assert document.cae_due_date is None
    assert connection.issuance_lock_key == document.idempotency_key


def test_old_preflight_lock_is_not_stolen_from_an_active_request(app):
    company, connection = _tenant_connection("ARCA long preflight")
    connection.issuance_lock_key = "original"
    connection.issuance_lock_acquired_at = datetime.utcnow() - timedelta(minutes=11)
    db.session.commit()

    with pytest.raises(FiscalAuthorizationUnknown):
        FiscalAuthorizationService._acquire_issuance_lock(
            db.session, company_id=company.id, connection_id=connection.id,
            idempotency_key="other",
        )
    db.session.refresh(connection)
    assert connection.issuance_lock_key == "original"


def test_safe_recovery_is_disabled_on_sqlite(app):
    company, _connection = _tenant_connection("ARCA recovery SQLite guard")
    with pytest.raises(FiscalConfigurationError, match="requiere PostgreSQL"):
        FiscalAuthorizationService.recover_interrupted_issuance(
            db.session,
            company_id=company.id,
            actor_user_id=1,
        )


@pytest.mark.parametrize("response", [{}, {"Errors": {"Err": {"Code": 1}}}, {"CbteNro": None}, {"CbteNro": "-1"}, {"CbteNro": True}])
def test_invalid_last_authorized_response_does_not_default_to_zero(response):
    with pytest.raises(FiscalAuthorizationError):
        _last_authorized_number(response)


def test_zero_is_valid_when_arca_explicitly_reports_no_previous_invoice():
    assert _last_authorized_number({"CbteNro": "0"}) == 0


def test_reconciliation_requires_arca_response_to_match_the_saved_request():
    request = {
        "Concepto": 1, "DocTipo": 99, "DocNro": 0, "CbteFch": "20261130",
        "ImpTotal": "121.00", "ImpTotConc": "0", "ImpNeto": "100",
        "ImpOpEx": "0", "ImpIVA": "21", "ImpTrib": "0",
        "MonId": "PES", "MonCotiz": "1", "CondicionIVAReceptorId": 5,
        "Iva": {"AlicIva": [{"Id": 5, "BaseImp": "100", "Importe": "21"}]},
    }
    document = SimpleNamespace(
        pos_number=1, cbte_tipo=6, cbte_number=7,
        request_payload_json=json.dumps({"FeDetReq": {"FECAEDetRequest": [request]}}),
    )
    result = {**request, "PtoVta": "1", "CbteTipo": "6", "CbteDesde": "7", "CbteHasta": "7"}
    _validate_consulted_document(document, result)
    for changed in (
        {"DocNro": "12345678"}, {"ImpTotal": "122"}, {"CbteDesde": "8"}, {"MonId": "DOL"},
        {"CondicionIVAReceptorId": 1},
        {"Iva": {"AlicIva": {"Id": 4, "BaseImp": "100", "Importe": "21"}}},
    ):
        with pytest.raises(FiscalAuthorizationUnknown, match="no coinciden"):
            _validate_consulted_document(document, {**result, **changed})
    del result["ImpIVA"]
    with pytest.raises(FiscalAuthorizationUnknown, match="incompletos"):
        _validate_consulted_document(document, result)


def _invoice_request():
    return {
        "FeCabReq": {"CantReg": 1, "PtoVta": 1, "CbteTipo": 6},
        "FeDetReq": {"FECAEDetRequest": [{
            "Concepto": 1, "DocTipo": 99, "DocNro": 0, "CbteDesde": 1,
            "CbteHasta": 1, "CbteFch": "20261130", "ImpTotal": "121",
            "ImpTotConc": "0", "ImpNeto": "100", "ImpOpEx": "0",
            "ImpIVA": "21", "ImpTrib": "0", "MonId": "PES", "MonCotiz": "1",
            "CondicionIVAReceptorId": 5,
            "Iva": {"AlicIva": [{"Id": 5, "BaseImp": "100", "Importe": "21"}]},
        }]},
    }


class _FakeWSFE:
    def __init__(self, response=None, request_exception=None, consultation=None):
        self.response = response
        self.request_exception = request_exception
        self.consultation = consultation or {}
        self.requests = 0

    def receiver_iva_conditions(self, **kwargs):
        return {"ResultGet": {"Condicion": {"Id": 5, "Cmp_Clase": "B"}}}

    def available_vat_rates(self, **kwargs):
        return {"ResultGet": {"IvaTipo": {"Id": 5}}}

    def last_authorized(self, **kwargs):
        return {"CbteNro": 0}

    def request_cae(self, **kwargs):
        self.requests += 1
        if self.request_exception:
            raise self.request_exception
        return self.response

    def consult_document(self, **kwargs):
        return self.consultation


def _setup_issuance(monkeypatch):
    company, connection = _tenant_connection("Fiscal issuance")
    db.session.add(FiscalPointOfSale(
        company_id=company.id, connection_id=connection.id, pos_number=1, active=True,
    ))
    db.session.commit()
    monkeypatch.setattr(authorization_module, "resolve_connection", lambda **kwargs: (company, connection))
    monkeypatch.setattr(authorization_module, "load_credentials", lambda **kwargs: {})
    monkeypatch.setattr(authorization_module, "get_or_refresh_ticket", lambda *args, **kwargs: {"token": "test", "sign": "test"})
    return company, connection


def _authorize_for_test(company, client, key, payload=None):
    return FiscalAuthorizationService.authorize(
        db.session, company_id=company.id, pos_number=1, cbte_tipo=6,
        payload=payload or _invoice_request(), idempotency_key=key,
        source_id=123, total_amount=Decimal("121"),
        wsfe_client_factory=lambda env: client,
    )


def test_authorized_sale_from_other_credential_profile_is_not_issued_again(app, monkeypatch):
    from app import FiscalDocument, FiscalConnection

    company, own = _setup_issuance(monkeypatch)
    delegated = FiscalConnection(
        company_id=company.id,
        mode="delegated",
        environment="homologacion",
        issuer_cuit=company.tax_id,
        operator_cuit="30765432109",
        status="ready",
        is_selected=False,
        delegation_confirmed_at=datetime.utcnow(),
    )
    db.session.add(delegated)
    db.session.flush()
    original = FiscalDocument(
        company_id=company.id,
        connection_id=delegated.id,
        source_type="sale",
        source_id=123,
        idempotency_key="sale:homologacion:123:original-profile",
        issuer_cuit=company.tax_id,
        environment="homologacion",
        cbte_tipo=6,
        pos_number=1,
        cbte_number=1,
        status="authorized",
        total_amount=Decimal("121.00"),
        cae="12345678901234",
        cae_due_date=date(2026, 12, 15),
        result_code="A",
        request_fingerprint="c" * 64,
    )
    db.session.add(original)
    db.session.commit()

    client = _FakeWSFE(response=_direct_response("A"))
    result = _authorize_for_test(company, client, "sale:homologacion:123:new-profile")

    assert result.id == original.id
    assert result.connection_id == delegated.id
    assert client.requests == 0


def _direct_response(result, *, doc_type=99, doc_number=0):
    detail = {
        "Concepto": 1, "DocTipo": doc_type, "DocNro": doc_number,
        "CbteDesde": 1, "CbteHasta": 1, "CbteFch": "20261130", "Resultado": result,
    }
    if result == "A":
        detail.update(CAE="12345678901234", CAEFchVto="20261215")
    else:
        detail["Observaciones"] = {"Obs": {"Code": 1, "Msg": "rechazado"}}
    return {
        "FeCabResp": {"Cuit": 20123456786, "PtoVta": 1, "CbteTipo": 6, "CantReg": 1, "Resultado": result},
        "FeDetResp": {"FECAEDetResponse": detail},
    }


def test_rejected_attempt_remains_unchanged_after_retry(app, monkeypatch):
    company, _connection = _setup_issuance(monkeypatch)
    rejected = _FakeWSFE(response=_direct_response("R"))
    first = _authorize_for_test(company, rejected, "attempt-1")
    first_id, first_payload, first_summary = first.id, first.request_payload_json, first.response_summary_json
    assert first.status == "rejected"

    corrected = _invoice_request()
    corrected["FeDetReq"]["FECAEDetRequest"][0]["DocTipo"] = 96
    corrected["FeDetReq"]["FECAEDetRequest"][0]["DocNro"] = 12345678
    approved = _FakeWSFE(response=_direct_response("A", doc_type=96, doc_number=12345678))
    second = _authorize_for_test(company, approved, "attempt-2", corrected)
    first = db.session.get(FiscalDocument, first_id)
    assert second.id != first_id
    assert first.status == "rejected"
    assert first.idempotency_key == "attempt-1"
    assert first.request_payload_json == first_payload
    assert first.response_summary_json == first_summary
    assert second.status == "authorized"


def test_errors_without_explicit_rejection_remain_unknown(app, monkeypatch):
    company, connection = _setup_issuance(monkeypatch)
    client = _FakeWSFE(response={"Errors": {"Err": {"Code": 1, "Msg": "error"}}})
    with pytest.raises(FiscalAuthorizationUnknown):
        _authorize_for_test(company, client, "attempt-error")
    document = FiscalDocument.query.filter_by(company_id=company.id, idempotency_key="attempt-error").one()
    assert document.status == "unknown"
    assert connection.issuance_lock_key == "attempt-error"


def test_timeout_and_incomplete_rejection_do_not_release_lock_or_resubmit(app, monkeypatch):
    company, connection = _setup_issuance(monkeypatch)
    client = _FakeWSFE(request_exception=TimeoutError(), consultation={"ResultGet": {"Resultado": "R"}})
    with pytest.raises(FiscalAuthorizationUnknown):
        _authorize_for_test(company, client, "attempt-timeout")
    with pytest.raises(FiscalAuthorizationUnknown):
        _authorize_for_test(company, client, "attempt-timeout")
    document = FiscalDocument.query.filter_by(company_id=company.id, idempotency_key="attempt-timeout").one()
    assert document.status == "unknown"
    assert connection.issuance_lock_key == "attempt-timeout"
    assert client.requests == 1


@pytest.mark.parametrize("mismatch", [False, True])
def test_timeout_consults_full_request_before_deciding(app, monkeypatch, mismatch):
    company, connection = _setup_issuance(monkeypatch)
    detail = _invoice_request()["FeDetReq"]["FECAEDetRequest"][0]
    consulted = {
        **detail, "PtoVta": 1, "CbteTipo": 6, "Resultado": "A",
        "CodAutorizacion": "12345678901234", "FchVto": "20261215",
    }
    if mismatch:
        consulted["CondicionIVAReceptorId"] = 1
    client = _FakeWSFE(request_exception=TimeoutError(), consultation={"ResultGet": consulted})
    if mismatch:
        with pytest.raises(FiscalAuthorizationUnknown):
            _authorize_for_test(company, client, "timeout-match")
        assert connection.issuance_lock_key == "timeout-match"
    else:
        document = _authorize_for_test(company, client, "timeout-match")
        assert document.status == "authorized"
        assert connection.issuance_lock_key is None
    assert client.requests == 1


def test_failure_before_reservation_releases_lock_without_submitting(app, monkeypatch):
    company, connection = _setup_issuance(monkeypatch)
    client = _FakeWSFE()
    def fail_before_reservation(**kwargs):
        raise TimeoutError("last authorized unavailable")
    client.last_authorized = fail_before_reservation
    with pytest.raises(TimeoutError):
        _authorize_for_test(company, client, "preflight-timeout")
    assert connection.issuance_lock_key is None
    assert FiscalDocument.query.filter_by(company_id=company.id).count() == 0
    assert client.requests == 0


def test_connection_changed_during_preflight_is_not_used_to_issue(app, monkeypatch):
    company, connection = _setup_issuance(monkeypatch)
    client = _FakeWSFE(response=_direct_response("A"))
    def change_connection(**kwargs):
        connection.environment = "produccion"
        db.session.commit()
        return {"ResultGet": {"Id": 5, "Cmp_Clase": "B"}}
    client.receiver_iva_conditions = change_connection
    with pytest.raises(FiscalConfigurationError, match="cambió durante la preparación"):
        _authorize_for_test(company, client, "changed-connection")
    assert connection.issuance_lock_key is None
    assert client.requests == 0


@pytest.mark.parametrize("response", [
    {"FeDetResp": {"FECAEDetResponse": {"Resultado": "R"}}},
    {**_direct_response("A"), "FeCabResp": {"Cuit": 20999999999, "PtoVta": 1, "CbteTipo": 6, "CantReg": 1, "Resultado": "A"}},
])
def test_incomplete_or_mismatched_direct_response_stays_unknown(app, monkeypatch, response):
    company, connection = _setup_issuance(monkeypatch)
    with pytest.raises(FiscalAuthorizationUnknown):
        _authorize_for_test(company, _FakeWSFE(response=response), "incomplete")
    assert FiscalDocument.query.filter_by(company_id=company.id, idempotency_key="incomplete").one().status == "unknown"
    assert connection.issuance_lock_key == "incomplete"


def test_homologation_authorization_is_not_returned_for_production_connection(app, monkeypatch):
    from datetime import date
    from app import Sale, User

    monkeypatch.delenv("ARCA_PRODUCTION_ENABLED", raising=False)
    company = Company(name="Ambientes fiscales", tax_id="20123456786", active=True)
    db.session.add(company)
    db.session.flush()
    _grant_business_plan(company)
    user = User(username="fiscal_environment_admin", email="fiscal-environment@example.test", password_hash="x", role="admin", active=True, company_id=company.id)
    sale = Sale(company_id=company.id, status="confirmada", total_amount=100)
    connection = FiscalConnection(company_id=company.id, mode="own", environment="produccion", issuer_cuit=company.tax_id, status="pending_credentials")
    db.session.add_all([user, sale, connection])
    db.session.flush()
    document = FiscalDocument(company_id=company.id, connection_id=connection.id, source_type="sale", source_id=sale.id, idempotency_key="synthetic-homologation", issuer_cuit=company.tax_id, environment="homologacion", cbte_tipo=6, pos_number=1, cbte_number=1, status="authorized", total_amount=100, cae="12345678901234", cae_due_date=date(2027, 1, 1), request_fingerprint="a" * 64)
    db.session.add(document)
    db.session.commit()
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(user.id)
        session["_fresh"] = True

    response = client.post(f"/admin/facturacion/arca/api/ventas/{sale.id}/emitir")
    assert response.status_code in {400, 409}
    assert not response.get_json().get("success")
    assert not response.get_json().get("cae")

    monkeypatch.setattr("services.fiscal.connection_service.resolve_connection", lambda **kwargs: (company, connection))
    response = client.post(f"/admin/facturacion/arca/api/ventas/{sale.id}/emitir")
    assert response.status_code == 400
    assert not response.get_json().get("cae")

    from services.business_billing_service import BusinessBillingService
    sale.requiere_comprobante = True
    db.session.commit()
    rows = BusinessBillingService.list_documents(company.id, BusinessBillingService.default_config(company), BusinessBillingService.parse_filter_values({}))
    sale_row = next(row for row in rows if row["source"] == "sale" and row["id"] == sale.id)
    assert sale_row["fiscal_status_key"] == ""
    assert sale_row["fiscal_previous_document"].environment == "homologacion"


def test_authorization_service_rejects_reuse_of_key_from_another_environment(app, monkeypatch):
    company, connection = _setup_issuance(monkeypatch)
    document = _pending_document(company, connection, source_id=123)
    document.status = "authorized"
    document.environment = "produccion"
    document.idempotency_key = "cross-environment"
    connection.issuance_lock_key = None
    db.session.commit()
    from services.fiscal.exceptions import FiscalTenantError

    with pytest.raises(FiscalTenantError):
        _authorize_for_test(company, _FakeWSFE(response=_direct_response("A")), "cross-environment")
