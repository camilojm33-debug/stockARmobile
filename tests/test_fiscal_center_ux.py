from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_fiscal_center_exposes_guided_setup_and_tenant_scoped_sections():
    template = (ROOT / "templates/company_billing/business_billing.html").read_text(encoding="utf-8")

    assert "Centro fiscal ARCA" in template
    assert "arca-setup-list" in template
    assert 'data-setup-step="profile"' in template
    assert 'data-setup-step="connection"' in template
    assert 'data-setup-step="certificate"' in template
    assert 'data-setup-step="authentication"' in template
    assert 'data-setup-step="points"' in template
    assert "aria-live=\"polite\"" in template
    assert "point.active && point.branch_id" in template
    assert "WSFE se verifica por separado" in template
    assert "no acredita una consulta WSFE vigente" in template
    assert 'id="arca-recover-lock"' in template
    assert 'api("/recuperar-bloqueo"' in template


def test_fiscal_profile_explains_official_tax_data_and_preserves_supported_arca_codes():
    template = (ROOT / "templates/company_billing/business_billing.html").read_text(encoding="utf-8")

    assert "constancia de inscripción" in template
    assert 'name="tax_id"' in template
    assert 'name="legal_name"' in template
    for code in ('value="1"', 'value="4"', 'value="6"', 'value="13"', 'value="16"'):
        assert code in template


def test_arca_credentials_are_selected_as_files_and_never_reflected_back():
    template = (ROOT / "templates/company_billing/business_billing.html").read_text(encoding="utf-8")

    assert 'id="arca-certificate-file" type="file"' in template
    assert 'id="arca-private-key-file" type="file"' in template
    assert "La clave privada no vuelve a mostrarse" in template
    assert 'body: JSON.stringify({certificate_pem: certificatePem, private_key_pem: privateKeyPem})' in template


def test_legacy_company_settings_links_to_unified_arca_center():
    template = (ROOT / "templates/company_billing/settings.html").read_text(encoding="utf-8")

    assert "Abrir Centro fiscal ARCA" in template
    assert "company_billing.business_billing_hub" in template
    assert "Próximamente disponible." not in template


def test_arca_status_reports_only_ticket_presence_not_wsaa_secrets():
    source = (ROOT / "company_billing.py").read_text(encoding="utf-8")
    start = source.index('def arca_fiscal_connection_status():')
    end = source.index('@bp.post("/facturacion/arca/api/conexion")', start)
    route = source[start:end]

    assert "wsaa_authenticated" in route
    assert "active_ticket is not None" in route
    assert '"token"' not in route
    assert '"sign"' not in route
    assert "FiscalDocumentEvent.query.filter_by" in route
    assert '"recent_activity"' in route
    assert "details_json" not in route



def test_fiscal_center_shows_live_progress_feedback_for_each_setup_action():
    template = (ROOT / "templates/company_billing/business_billing.html").read_text(encoding="utf-8")

    assert 'id="arca-progress-feedback"' in template
    assert 'role="status" aria-live="polite"' in template
    assert 'aria-valuetext="0 de 5 etapas completadas"' in template
    assert "beginSetupOperation" in template
    assert "finishSetupOperation" in template
    assert "failSetupOperation" in template
    assert "activeSetupOperation" in template
    assert 'cache: "no-store"' in template
    assert "Los archivos se limpiaron del formulario por seguridad." in template
    assert "Consultando ARCA…" in template
    assert "Vinculá cada punto activo a una sucursal" in template


def test_homologation_pos_preflight_is_read_only_and_environment_locked():
    source = (ROOT / "company_billing.py").read_text(encoding="utf-8")
    start = source.index("def arca_fiscal_verify_homologation_point():")
    end = source.index('@bp.post("/facturacion/arca/api/puntos-de-venta/registrar-verificado-homologacion")', start)
    route = source[start:end]
    template = (ROOT / "templates/company_billing/business_billing.html").read_text(encoding="utf-8")

    assert 'connection.environment != "homologacion"' in route
    assert 'last_authorized(auth=auth, pos_number=pos_number, cbte_tipo=11)' in route
    assert "FECAESolicitar" not in route
    assert "FiscalPointOfSale" not in route
    assert "db.session.add" not in route
    assert 'id="arca-homologation-pos-preflight"' in template
    assert 'id="arca-homologation-pos-number"' in template
    assert 'api("/puntos-de-venta/verificar-homologacion"' in template
    assert "No emite comprobantes, no consume numeración y no genera CAE." in template


def test_homologation_point_registration_is_guarded_and_reverifies_with_arca():
    source = (ROOT / "company_billing.py").read_text(encoding="utf-8")
    start = source.index("def arca_fiscal_register_verified_homologation_point():")
    end = source.index('@bp.post("/facturacion/arca/api/recuperar-bloqueo")', start)
    route = source[start:end]
    template = (ROOT / "templates/company_billing/business_billing.html").read_text(encoding="utf-8")

    assert 'connection.environment != "homologacion"' in route
    assert 'last_authorized(auth=auth, pos_number=pos_number, cbte_tipo=11)' in route
    assert "FiscalPointOfSale(" in route
    assert "active=True" in route
    assert "db.session.commit()" in route
    assert "FECAESolicitar" not in route
    assert 'id="arca-register-homologation-pos"' in template
    assert "verifiedHomologationPosNumber" in template
    assert 'api("/puntos-de-venta/registrar-verificado-homologacion"' in template
    assert "No se modificará el padrón de ARCA ni se emitirá ningún comprobante." in template
