from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from services.ai_agent.campaign_service import CampaignService
from services.ai_agent.tenant_campaign_service import TenantCampaignRecipient, dispatch_due_campaigns, prepare_recipients
from stockarmobile.helpers.dates import utcnow_naive


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_sale_creation_ignores_client_supplied_status():
    source = (REPO_ROOT / "services" / "sales" / "sale_service.py").read_text(encoding="utf-8")
    assert "status=SALE_STATUS_CONFIRMED," in source
    assert 'status=data.get("status")' not in source


def test_quote_form_cannot_set_sensitive_status_directly():
    source = (REPO_ROOT / "quotes.py").read_text(encoding="utf-8")
    assert 'payload.get("status")' not in source.split("def _quote_from_form", 1)[1].split("def _quote_rows", 1)[0]
    assert 'if payload.get("submit_action") == "send" and current_status in {"BORRADOR", "PENDIENTE", "ENVIADO"}:' in source


def test_quote_conversion_requires_approval_and_full_stock():
    source = (REPO_ROOT / "quotes.py").read_text(encoding="utf-8")
    conversion = source.split("def convert_to_sale", 1)[1]
    assert 'if status != "APROBADO":' in conversion
    assert "stock_shortages = []" in conversion
    assert "requested_qty > max_stock" in conversion
    assert "final_qty = min(requested_qty, max_stock)" not in conversion


def test_duplicate_quote_gets_a_fresh_expiration():
    source = (REPO_ROOT / "quotes.py").read_text(encoding="utf-8")
    duplicate = source.split("def _duplicate_commercial_quote", 1)[1].split("def _quote_rows", 1)[0]
    assert "expires_at=(utcnow() + timedelta(days=5)).replace(" in duplicate


def test_marketing_consent_panel_uses_the_matching_status_for_each_channel():
    source = (REPO_ROOT / "templates" / "clientes" / "_consent_panel.html").read_text(encoding="utf-8")
    assert "('email', 'Email', client.email_marketing_consent)" in source
    assert "('whatsapp', 'WhatsApp', client.whatsapp_marketing_consent)" in source
    assert "('phone', 'Llamadas', client.phone_marketing_consent)" in source
    assert "client.whatsapp_marketing_consent, client.whatsapp_marketing_consent_recorded_at" in source
    assert "client.email_marketing_consent, client.email_marketing_consent_recorded_at" in source


def test_web_ai_chat_enables_system_prompts_for_operational_agents():
    source = (REPO_ROOT / "dashboard.py").read_text(encoding="utf-8")
    assert 'include_system_prompt=agent_key in {"vendedor", "asistente", "analista", "marketing"}' in source


def test_marketing_preference_restricts_campaign_tool_type():
    source = (REPO_ROOT / "services" / "ai_agent" / "orchestrator_v2.py").read_text(encoding="utf-8")
    assert 'if name == "preparar_campana":' in source
    assert '"promocion_producto": "promocion"' in source
    assert '"recuperacion_clientes_inactivos": "reactivacion"' in source
    assert '"productos_sin_ventas": "stock"' in source


def test_campaign_unsubscribe_get_is_side_effect_free_and_post_is_idempotent(app):
    from app import Client, Company, db

    with app.app_context():
        company = Company(name="Consent QA", active=True)
        db.session.add(company)
        db.session.flush()
        client = Client(
            name="Cliente Consentimiento",
            email="consent@example.com",
            company_id=company.id,
            email_marketing_consent="opted_in",
            whatsapp_marketing_consent="opted_in",
            marketing_unsubscribe_token="token-consent-qa",
            active=True,
        )
        db.session.add(client)
        db.session.commit()

    client_app = app.test_client()
    base = "/agentes-ia/campanas/unsubscribe/token-consent-qa"

    response = client_app.get(base)
    assert response.status_code == 200
    with app.app_context():
        client = Client.query.filter_by(marketing_unsubscribe_token="token-consent-qa").one()
        assert client.email_marketing_consent == "opted_in"
        assert client.whatsapp_marketing_consent == "opted_in"

    response = client_app.post(base)
    assert response.status_code == 200
    response = client_app.post(base)
    assert response.status_code == 200
    with app.app_context():
        client = Client.query.filter_by(marketing_unsubscribe_token="token-consent-qa").one()
        assert client.email_marketing_consent == "opted_out"
        assert client.whatsapp_marketing_consent == "opted_out"


def test_campaign_all_failures_are_not_marked_as_sent(app, monkeypatch):
    from app import Campaign, Client, Company, User, db

    with app.app_context():
        app.config["AI_MARKETING_SEND_ENABLED"] = True
        company = Company(name="Delivery QA", active=True)
        db.session.add(company)
        db.session.flush()
        user = User(
            username="delivery-qa",
            email="delivery-qa@example.com",
            role="admin",
            active=True,
            company_id=company.id,
        )
        user.set_password("password123")
        client = Client(
            name="Cliente Campaña",
            email="delivery-qa-client@example.com",
            phone="5491122334455",
            whatsapp="5491122334455",
            company_id=company.id,
            email_marketing_consent="unknown",
            whatsapp_marketing_consent="opted_in",
            active=True,
            whatsapp_marketing_consent_recorded_at=utcnow_naive(),
            whatsapp_marketing_consent_source="test",
            whatsapp_marketing_consent_evidence="Consentimiento otorgado durante la prueba",
        )
        db.session.add_all([user, client])
        db.session.flush()

        campaign = CampaignService.create_draft(
            company_id=company.id,
            user_id=user.id,
            title="Campaña QA",
            objective="Prueba",
            campaign_type="general",
            content="Hola {{cliente}}",
            system_data={"channel": "email"},
            audience_segment="clientes activos",
            audience_count=1,
        )
        db.session.commit()
        CampaignService.transition(
            company_id=company.id,
            campaign_id=campaign.id,
            target_status="PENDIENTE_APROBACION",
            user_id=user.id,
        )
        CampaignService.transition(
            company_id=company.id,
            campaign_id=campaign.id,
            target_status="APROBADA",
            user_id=user.id,
        )
        monkeypatch.setattr(
            "services.ai_agent.tenant_campaign_service.resolve_tenant_campaign_sender",
            lambda company, branch_id=None, require_ready=True: (
                SimpleNamespace(id=branch_id or 1, is_default=True),
                {
                    "enabled": True,
                    "phone_number_id": "merchant-phone",
                    "business_account_id": "merchant-waba",
                    "access_token": "merchant-token",
                    "template_name": "approved_template",
                    "template_language": "es_AR",
                    "display_phone_number": "+54 9 362 400-0000",
                },
            ),
        )
        monkeypatch.setattr(
            "services.ai_agent.tenant_campaign_service._fetch_campaign_template",
            lambda _connection: {
                "name": "approved_template",
                "language": "es_AR",
                "body_text": "Hola {{1}}: {{3}}",
            },
        )
        prepare_recipients(campaign.id, company_id=company.id)
        campaign.status = "EN_PREPARACION"
        db.session.commit()

        monkeypatch.setattr(
            "services.ai_agent.tenant_campaign_service._send_whatsapp",
            lambda recipient, campaign: (False, "HTTP 400 template-error", ""),
        )

        result = dispatch_due_campaigns(db.session, company_id=company.id, per_campaign=50)
        db.session.expire_all()
        refreshed = db.session.get(Campaign, campaign.id)

        assert result["failed"] == 1
        assert refreshed.status == "FALLIDA"
        assert refreshed.sent_count == 0
        assert refreshed.failed_count == 1
        assert refreshed.skipped_count == 0


def test_offline_queue_is_bound_to_tenant_and_branch_identity():
    worker = (REPO_ROOT / "static" / "service-worker.js").read_text(encoding="utf-8")
    offline = (REPO_ROOT / "static" / "assets" / "js" / "offline-manager-core.js").read_text(encoding="utf-8")
    assert "X-Offline-User-Id" in offline
    assert "X-Offline-Company-Id" in offline
    assert "ACTIVE_IDENTITY_KEY" in worker
    assert "function normalizeSnapshotIdentity(value)" in worker
    assert "function sameSnapshotIdentity(left, right)" in worker
    assert "function queueEntryIdentity(item)" in worker
    assert "function canReviewEntry(item, identity)" in worker
    assert "verifyOfflineIdentity" in worker
    assert "const PERMANENT_HTTP_STATUSES = new Set([400, 401, 403, 404, 405, 409, 410, 412, 413, 415, 422])" in worker
    assert "item.status === 'needs_attention'" in worker
    assert "await setActiveOfflineIdentity(null)" in worker


def test_offline_queue_does_not_treat_login_redirect_as_successful_mutation():
    worker = (REPO_ROOT / "static" / "service-worker.js").read_text(encoding="utf-8")
    assert "function isAuthenticationRedirect(response)" in worker
    assert "attentionReason: 'session_required'" in worker
    assert "La sesión venció antes de sincronizar una operación offline" in worker


def test_offline_queue_notice_does_not_promise_automatic_replay():
    core = (REPO_ROOT / "static" / "assets" / "js" / "offline-manager-core.js").read_text(encoding="utf-8")
    worker = (REPO_ROOT / "static" / "service-worker.js").read_text(encoding="utf-8")
    assert "Operación guardada para revisión. No se enviará automáticamente" in core
    assert "Se sincronizará al volver Internet" not in core
    assert "status: 'needs_attention'" in worker


def test_service_worker_never_caches_private_html_and_namespaces_api_snapshots():
    worker = (REPO_ROOT / "static" / "service-worker.js").read_text(encoding="utf-8")
    assert "const CACHE_NAME = 'stockarmobile-pwa-v29-20261227-point-pdv'" in worker
    assert "  '/',\n  '/offline.html'," not in worker
    assert "Never persist navigated HTML" in worker
    assert "response.ok && !contentType.includes('text/html')" in worker
    assert "identitySnapshotKey(request.url, identity)" in worker
    assert "sameSnapshotIdentity(snapshot.identity, identity)" in worker
    assert "Legacy snapshots without a matching identity remain unreadable." in worker
    assert "request.headers.has('X-Offline-Branch-Id')" in worker



def test_pos_checkout_is_online_only_until_safe_offline_sale_flow_exists():
    worker = (REPO_ROOT / "static" / "service-worker.js").read_text(encoding="utf-8")
    online_only = worker.split("const CHECKOUT_ONLINE_ONLY_PREFIXES = [", 1)[1].split("];", 1)[0]
    syncable = worker.split("const SYNCABLE_POST_PREFIXES = [", 1)[1].split("];", 1)[0]

    assert "'/ventas/checkout'" in online_only
    assert "'/ventas/api/checkout'" in online_only
    assert "'/ventas/checkout'" not in syncable
    assert "'/ventas/api/checkout'" not in syncable
    assert "if (CHECKOUT_ONLINE_ONLY_PREFIXES.some(prefix => url.pathname.startsWith(prefix)))" in worker
    assert "La caja necesita conexión para registrar la venta." in worker
    assert "No pudimos confirmar si el servidor la registró; conservá el carrito" in worker



def test_sale_detail_distinguishes_arca_cae_from_manual_invoice_mark_and_exposes_action():
    sales = (REPO_ROOT / "sales.py").read_text(encoding="utf-8")
    template = (REPO_ROOT / "templates" / "ventas" / "view.html").read_text(encoding="utf-8")
    script = (REPO_ROOT / "static" / "assets" / "js" / "arca-pos-issue.js").read_text(encoding="utf-8")

    assert "latest_fiscal_sale_document = (" in sales
    assert "latest_fiscal_sale_document=latest_fiscal_sale_document" in sales
    assert "Autorizado por ARCA" in template
    assert "Pendiente de CAE" in template
    assert "Marcado manualmente · CAE no verificado" in template
    assert "data-fiscal-issue-form" in template
    assert "url_for('company_billing.arca_fiscal_issue_sale', sale_id=sale.id)" in template
    assert "Consultar ARCA" in template
    assert "no se creará otro" in script
    assert "Este botón no reenvía un comprobante rechazado." in template
    assert 'button.disabled = true;' in script
    assert 'Rechazado · revisar' in script
    assert 'if (form.dataset.fiscalStatus !== "rejected") {' in script
    assert "{% if not latest_fiscal_sale_document or latest_fiscal_sale_document.status in ['pending', 'unknown'] %}" in template



def test_pos_success_page_never_equates_sale_success_with_arca_authorization():
    sales = (REPO_ROOT / "sales.py").read_text(encoding="utf-8")
    template = (REPO_ROOT / "templates" / "ventas" / "success.html").read_text(encoding="utf-8")

    assert "latest_fiscal_sale_document=latest_fiscal_sale_document" in sales
    assert "authorized_fiscal_sale_document=authorized_fiscal_sale_document" in sales
    assert "Comprobante autorizado por ARCA" in template
    assert "resultado fiscal pendiente" in template
    assert "CAE aún no obtenido" in template
    assert "no es una factura autorizada" in template
    assert "Ver estado fiscal y gestión de comprobante" in template



def test_legacy_queued_pos_checkouts_are_never_replayed_automatically():
    worker = (REPO_ROOT / "static" / "service-worker.js").read_text(encoding="utf-8")
    online_only = worker.split("const CHECKOUT_ONLINE_ONLY_PREFIXES = [", 1)[1].split("];", 1)[0]
    syncable = worker.split("const SYNCABLE_POST_PREFIXES = [", 1)[1].split("];", 1)[0]
    sync = worker.split("async function runQueueSync", 1)[1].split(
        "async function clearPrivateCache", 1
    )[0]

    assert "'/ventas/api/mp-qr/create'" in online_only
    assert "'/ventas/api/mp-qr/finalize'" in online_only
    assert "'/ventas/api/mp-point/create'" in online_only
    assert "'/ventas/api/mp-point/finalize'" in online_only
    assert "'/ventas/api/mp-point/cancel'" in online_only
    assert "'/ventas/api/mp-point/create'" not in syncable
    assert "'/ventas/api/mp-point/finalize'" not in syncable
    assert "'/ventas/api/mp-point/cancel'" not in syncable
    assert "'/ventas/api/mp-qr/create'" not in syncable
    assert "'/ventas/api/mp-qr/finalize'" not in syncable
    quarantine = sync.index("if (!canReplayClientCreation(item) || !item.retryVerified)")
    replay = sync.index("fetch(claimed.url")
    assert quarantine < replay
    assert "attentionReason: canReplayClientCreation(item) ? 'delivery_uncertain' : 'idempotency_unverified'" in worker
    assert "['/clientes/add', '/clientes/post'].includes(url.pathname)" in worker



def test_export_invoice_ui_limits_production_currency_to_pes():
    sales = (REPO_ROOT / "sales.py").read_text(encoding="utf-8")
    template = (REPO_ROOT / "templates" / "ventas" / "view.html").read_text(encoding="utf-8")
    script = (REPO_ROOT / "static" / "assets" / "js" / "fiscal-export-invoice.js").read_text(encoding="utf-8")

    assert "fiscal_environment=fiscal_environment" in sales
    assert "data-environment=\"{{ fiscal_environment or '' }}\"" in template
    assert "las monedas extranjeras están bloqueadas temporalmente" in template
    assert "return production ? code === \"PES\"" in script
    assert "En producción se permite PES" in script



def test_pos_recent_sales_list_uses_authoritative_arca_document_state():
    sales = (REPO_ROOT / "sales.py").read_text(encoding="utf-8")
    template = (REPO_ROOT / "templates" / "ventas" / "index.html").read_text(encoding="utf-8")

    assert "sale_fiscal_status_by_id = {}" in sales
    assert "FiscalDocument.source_id.in_(sale_ids)" in sales
    assert "sale_fiscal_status_by_id=sale_fiscal_status_by_id" in sales
    assert "CAE autorizado" in template
    assert "Homologación" in template
    assert "Pendiente de ARCA" in template
    assert "Rechazado por ARCA" in template
    assert "Marcado manual · CAE no verificado" in template
    assert "Pendiente de CAE" in template


def test_sale_detail_marks_authorized_fiscal_environment_explicitly():
    template = (REPO_ROOT / "templates" / "ventas" / "view.html").read_text(encoding="utf-8")
    assert "Homologación" in template
    assert "Producción" in template
    assert "authorized_export_fiscal_document.environment" in template



def test_arca_pos_permission_is_limited_to_invoice_issue_and_authorized_pdf():
    permissions = (REPO_ROOT / "stockarmobile" / "permissions.py").read_text(encoding="utf-8")
    billing = (REPO_ROOT / "company_billing.py").read_text(encoding="utf-8")

    assert '("arca_pos", "Facturación ARCA desde POS (emitir/consultar A, B y C)")' in billing
    assert 'if ep in {"company_billing.arca_fiscal_issue_sale", "company_billing.arca_fiscal_document_pdf"}:' in permissions
    assert 'return "arca_pos"' in permissions
    assert "def business_billing_arca_pos_required" in billing
    assert '@business_billing_arca_pos_required\ndef arca_fiscal_issue_sale' in billing
    assert '@business_billing_arca_pos_required\ndef arca_fiscal_document_pdf' in billing
    assert '@business_billing_admin_required\ndef arca_fiscal_configure_connection' in billing


def test_pos_success_page_can_issue_only_the_invoice_type_selected_for_the_sale():
    success = (REPO_ROOT / "templates" / "ventas" / "success.html").read_text(encoding="utf-8")
    view = (REPO_ROOT / "templates" / "ventas" / "view.html").read_text(encoding="utf-8")
    sales = (REPO_ROOT / "sales.py").read_text(encoding="utf-8")

    allowed_types = "['factura_a', 'factura_b', 'factura_c']"
    assert allowed_types in success
    assert allowed_types in view
    assert "Emitir {{ (sale.tipo_comprobante or '')|replace('_', ' ')|title }} y obtener CAE" in success
    assert "can_issue_arca_pos=_can_issue_arca_pos()" in sales
    assert "La venta ya está registrada" in success



def test_pos_only_offers_merchant_enabled_a_b_c_invoice_types():
    pos = (REPO_ROOT / "templates" / "ventas" / "index.html").read_text(encoding="utf-8")
    sales = (REPO_ROOT / "sales.py").read_text(encoding="utf-8")
    billing = (REPO_ROOT / "company_billing.py").read_text(encoding="utf-8")

    assert "billing_documents_enabled=billing_documents_enabled" in sales
    assert "billing_documents_enabled.get('factura_a')" in pos
    assert "billing_documents_enabled.get('factura_b')" in pos
    assert "billing_documents_enabled.get('factura_c')" in pos
    assert 'if not bool((config.get("documents_enabled") or {}).get(invoice_type)):' in billing



def test_pos_hides_integrated_invoice_choices_from_employees_without_arca_pos_permission():
    sales = (REPO_ROOT / "sales.py").read_text(encoding="utf-8")
    pos = (REPO_ROOT / "templates" / "ventas" / "index.html").read_text(encoding="utf-8")

    assert "can_use_arca_pos = _can_issue_arca_pos()" in sales
    assert "if can_use_arca_pos else {}" in sales
    assert "can_issue_arca_pos=can_use_arca_pos" in sales
    assert "{% if current_user.role == 'admin' %}<option value=\"factura_e\"" in pos



def test_employee_arca_pos_issue_and_pdf_are_limited_to_own_sales_and_active_branch():
    billing = (REPO_ROOT / "company_billing.py").read_text(encoding="utf-8")

    assert "def _scope_arca_pos_sale_query(query, sale_model):" in billing
    assert "query = query.filter(sale_model.seller_id == current_user.id)" in billing
    assert "query = query.filter(sale_model.branch_id == active_branch_id)" in billing
    assert "sale_query = _scope_arca_pos_sale_query(" in billing
    assert 'if (getattr(current_user, "role", None) or "").strip().lower() == "user":\n            abort(404)' in billing
