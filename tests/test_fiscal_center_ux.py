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
    assert "points_ready_for_active_branches" in template
    assert "falta prueba WSFEv1" in template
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
    assert 'body: JSON.stringify({connection_id: profile.id, certificate_pem: certificatePem, private_key_pem: privateKeyPem})' in template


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


def test_client_form_warns_before_saving_missing_or_incomplete_fiscal_identity():
    template = (ROOT / "templates/clientes/form.html").read_text(encoding="utf-8")

    assert 'id="client-fiscal-guidance"' in template
    assert "no se podrá autorizar una factura electrónica hasta cargarlos" in template
    assert "tipo de documento, número y condición frente al IVA" in template
    assert "¿Guardar de todas formas?" in template
    assert 'name="fiscal_doc_type"' in template
    assert 'name="fiscal_doc_number"' in template
    assert 'name="fiscal_iva_condition_id"' in template


def test_pending_sale_can_refresh_receiver_snapshot_without_changing_commercial_data():
    source = (ROOT / "company_billing.py").read_text(encoding="utf-8")
    start = source.index("def arca_fiscal_refresh_sale_receiver_snapshot(sale_id):")
    end = source.index('@bp.post("/facturacion/arca/api/ventas/<int:sale_id>/emitir")', start)
    route = source[start:end]
    template = (ROOT / "templates/ventas/view.html").read_text(encoding="utf-8")

    assert "Sale.query.filter_by(id=sale_id, company_id=company_id)" in route
    assert "FiscalDocument.query.filter_by(" in route
    assert "if prior_attempt is not None" in route
    assert "sale.fiscal_receiver_snapshot_json = json.dumps" in route
    assert "sale.fiscal_snapshot_captured_at = utcnow()" in route
    assert "sale.items" not in route
    assert "sale.total_amount" not in route
    assert "InventoryService" not in route
    assert "Actualizar cliente y datos fiscales" in template
    assert "No se modificarán productos, cantidades, importes, caja ni stock" in template


def test_pending_sale_receiver_refresh_can_relink_to_selected_active_client_and_sync_display_name():
    source = (ROOT / "company_billing.py").read_text(encoding="utf-8")
    start = source.index("def arca_fiscal_refresh_sale_receiver_snapshot(sale_id):")
    end = source.index('@bp.post("/facturacion/arca/api/ventas/<int:sale_id>/emitir")', start)
    route = source[start:end]
    sales_source = (ROOT / "sales.py").read_text(encoding="utf-8")
    view_start = sales_source.index("def view_sale(sale_id):")
    view_end = sales_source.index('@bp.route("/<int:sale_id>/edit"', view_start)
    view_route = sales_source[view_start:view_end]
    template = (ROOT / "templates/ventas/view.html").read_text(encoding="utf-8")

    assert 'request.form.get("client_id")' in route
    assert 'company_id=company_id' in route
    assert 'active=True' in route
    assert "sale.customer = client.name" in route
    assert "sale.client_id = client.id" in route
    assert "sale.fiscal_receiver_snapshot_json = json.dumps" in route
    assert "sale.items" not in route
    assert "sale.total_amount" not in route
    assert "InventoryService" not in route
    assert "clients=clients" in view_route
    assert 'name="client_id"' in template
    assert "Actualizar cliente y datos fiscales" in template
    assert "No se modificarán productos, cantidades, importes, caja ni stock" in template



def test_fiscal_center_exposes_independent_own_and_delegated_profiles():
    template = (ROOT / "templates/company_billing/business_billing.html").read_text(encoding="utf-8")
    source = (ROOT / "company_billing.py").read_text(encoding="utf-8")

    assert 'id="arca-connection-profiles"' in template
    assert "renderProfiles(data.connections || [])" in template
    assert 'api("/conexion/seleccionar"' in template
    assert 'body: JSON.stringify({connection_id: profile.id})' in template
    assert 'mode: document.getElementById("arca-mode").value' in template
    assert "Los perfiles anteriores se conservaron" in template
    assert '@bp.post("/facturacion/arca/api/conexion/seleccionar")' in source
    assert "connection_id=connection_id" in source
    assert '"connections": profiles' in source
    assert '"is_selected": bool(profile.is_selected)' in source


def test_profile_switch_is_blocked_while_documents_are_unresolved():
    source = (ROOT / "services/fiscal/connection_service.py").read_text(encoding="utf-8")
    start = source.index("def select_connection(")
    end = source.index("\n\ndef load_credentials", start)
    route = source[start:end]

    assert "issuance_lock_key" in route
    assert 'FiscalDocument.status.in_({"pending", "unknown"})' in route
    assert "target.is_selected = True" in route
    assert "profile.is_selected = False" in route



def test_fiscal_center_guides_delegated_profiles_without_asking_the_tenant_to_upload_operator_keys():
    template = (ROOT / "templates/company_billing/business_billing.html").read_text(encoding="utf-8")

    assert 'const delegationPending = delegated && !connection.delegation_confirmed;' in template
    assert 'nextTitle.textContent = "Completá la delegación formal";' in template
    assert 'nextLink.href = credentialValid ? "#arca-confirm-delegation" : "#arca-delegated-credential-notice";' in template
    assert "el comercio no debe cargarla." in template.lower()
    assert "el certificado central del operador está validado y vigente" in template.lower()
    assert template.count('modeSelect.addEventListener("change"') == 1


def test_fiscal_production_preflight_requires_one_active_pos_per_active_branch():
    source = (ROOT / "services/fiscal/connection_service.py").read_text(encoding="utf-8")
    start = source.index("def get_point_of_sale_readiness(")
    end = source.index("\n\ndef configure_connection", start)
    helper = source[start:end]

    assert "Branch.query.filter_by(company_id=company_id)" in helper
    assert "[branch for branch in branch_rows if bool(branch.active)]" in helper
    assert "len(matches) == 1" in helper
    assert "missing_branch_ids" in helper
    assert "ambiguous_branch_ids" in helper
    assert "export" in helper


def test_fiscal_status_binds_wsaa_and_wsfe_readiness_to_current_certificate():
    source = (ROOT / "company_billing.py").read_text(encoding="utf-8")
    start = source.index("def arca_fiscal_connection_status():")
    end = source.index('@bp.post("/facturacion/arca/api/conexion")', start)
    route = source[start:end]

    assert "active_ticket.certificate_fingerprint == current_fingerprint" in route
    assert "profile.last_successful_test_fingerprint == current_fingerprint" in route
    assert "wsfev1_test_passed" in route
    assert "points_ready_for_active_branches" in route


def test_fiscal_pos_selector_offers_only_active_branches_and_flags_legacy_assignments():
    route_source = (ROOT / "company_billing.py").read_text(encoding="utf-8")
    route_start = route_source.index("def business_billing_hub():")
    route_end = route_source.index('@bp.route("/facturacion/fiscal", methods=["POST"])', route_start)
    route = route_source[route_start:route_end]
    template = (ROOT / "templates/company_billing/business_billing.html").read_text(encoding="utf-8")
    helper_source = (ROOT / "services/fiscal/connection_service.py").read_text(encoding="utf-8")
    helper_start = helper_source.index("def get_point_of_sale_readiness(")
    helper_end = helper_source.index("def configure_connection", helper_start)
    helper = helper_source[helper_start:helper_end]

    assert "Branch.query.filter_by(company_id=company.id, active=True)" in route
    assert "fiscal_branches=fiscal_branches" in route
    assert "{% for branch in fiscal_branches %}" in template
    assert "{% for branch in company.branches %}" not in template
    assert "Asignación anterior: sucursal inactiva" in template
    assert "inactive_branch_assignments" in helper
    assert "Elegí la sucursal activa" in template


def test_fiscal_setup_requirements_follow_enabled_document_types():
    from services.fiscal.setup_requirements import get_fiscal_setup_requirements

    domestic_only = get_fiscal_setup_requirements(
        {
            "factura_b": True,
            "factura_c": True,
            "factura_e": False,
            "recibo": True,
            "presupuesto": True,
        },
        6,
    )
    assert domestic_only["requires_gateway"] is True
    assert domestic_only["requires_wsfe"] is True
    assert domestic_only["requires_wsfex"] is False
    assert domestic_only["factura_e_enabled"] is False
    assert domestic_only["requires_external_factura_e"] is False

    internal_documents_only = get_fiscal_setup_requirements(
        {"ticket": True, "recibo": True, "presupuesto": True},
        6,
    )
    assert internal_documents_only["requires_gateway"] is False
    assert internal_documents_only["requires_wsfe"] is False
    assert internal_documents_only["requires_wsfex"] is False


def test_monotributo_factura_e_uses_external_arca_flow_without_wsfex_prerequisites():
    from services.fiscal.setup_requirements import get_fiscal_setup_requirements

    requirements = get_fiscal_setup_requirements(
        {"factura_e": True, "factura_c": True},
        6,
    )
    assert requirements["factura_e_enabled"] is True
    assert requirements["requires_external_factura_e"] is True
    assert requirements["requires_wsfex"] is False
    assert requirements["requires_wsfe"] is True


def test_non_monotributo_factura_e_requires_wsfex_only_when_enabled():
    from services.fiscal.setup_requirements import get_fiscal_setup_requirements

    enabled = get_fiscal_setup_requirements({"factura_e": True}, 1)
    assert enabled["requires_wsfex"] is True
    assert enabled["requires_gateway"] is True

    disabled = get_fiscal_setup_requirements({"factura_e": False}, 1)
    assert disabled["requires_wsfex"] is False
    assert disabled["requires_gateway"] is False


def test_fiscal_status_and_ui_use_saved_enabled_document_requirements():
    source = (ROOT / "company_billing.py").read_text(encoding="utf-8")
    template = (ROOT / "templates/company_billing/business_billing.html").read_text(encoding="utf-8")
    sales_source = (ROOT / "sales.py").read_text(encoding="utf-8")
    status_start = source.index("def arca_fiscal_connection_status():")
    status_end = source.index('@bp.post("/facturacion/arca/api/conexion")', status_start)
    status_route = source[status_start:status_end]

    assert "get_fiscal_setup_requirements(" in status_route
    assert '"fiscal_requirements": fiscal_requirements' in status_route
    assert "requiresWsfex" in template
    assert "Factura E está deshabilitada: WSFEX y los puntos FEEWS no son requisitos." in template
    assert "arca-export-pos-panel" in template
    assert 'if not bool((enabled_documents or {}).get("factura_e"))' in sales_source


def test_wsfex_and_wsfe_actions_are_separated_by_enabled_document_requirements():
    source = (ROOT / "company_billing.py").read_text(encoding="utf-8")
    template = (ROOT / "templates/company_billing/business_billing.html").read_text(encoding="utf-8")
    sync_start = source.index("def arca_fiscal_sync_export_points_of_sale():")
    sync_end = source.index('@bp.patch("/facturacion/arca/api/exportacion/puntos-de-venta/<int:point_id>/sucursal")', sync_start)
    sync_route = source[sync_start:sync_end]
    issue_start = source.index("def arca_fiscal_issue_export_sale(sale_id):")
    issue_end = source.index('@bp.get("/facturacion/demo")', issue_start)
    issue_route = source[issue_start:issue_end]

    assert 'if not requirements["requires_wsfex"]' in sync_route
    assert "arca-domestic-pos-panel" in template
    assert 'class="arca-pos-panel mb-4{% if not fiscal_requirements.requires_wsfe %} d-none{% endif %}" id="arca-domestic-pos-panel"' in template
    assert "arca-test-connection" in template
    assert "arca-export-pos-panel" in template
    assert issue_route.index("pending_document =") < issue_route.index('if not requirements["factura_e_enabled"]')
    assert 'if not requirements["requires_wsfex"]' in issue_route
