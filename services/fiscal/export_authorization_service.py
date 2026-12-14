"""WSFEXv1 Factura E authorization with durable attempts and safe reconciliation."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json

from .authorization_service import (
    FiscalAuthorizationService,
    _json_default,
    _postgres_issuance_process_guard,
    _record_event,
    _utcnow_naive,
)
from .connection_service import get_or_refresh_ticket, load_credentials, resolve_connection
from .exceptions import (
    FiscalAuthorizationError,
    FiscalAuthorizationUnknown,
    FiscalConfigurationError,
    FiscalTenantError,
)
from .wsaa_client import WSAAClient
from .wsfexv1_client import WSFEXv1Client, extract_fex_block, validate_export_invoice_request


def _fingerprint(value) -> str:
    packed = json.dumps(value, sort_keys=True, separators=(",", ":"), default=_json_default)
    return hashlib.sha256(packed.encode("utf-8")).hexdigest()


def _parse_date(value):
    raw = str(value or "").strip()
    if len(raw) != 8 or not raw.isdigit():
        return None
    try:
        return datetime.strptime(raw, "%Y%m%d").date()
    except ValueError:
        return None


def _fex_result(response: dict, result_key: str) -> dict:
    if not isinstance(response, dict):
        raise FiscalAuthorizationUnknown("WSFEXv1 devolvió una respuesta incompleta.")
    diagnostic = WSFEXv1Client._format_remote_error(response)
    if diagnostic:
        raise FiscalAuthorizationUnknown(
            "WSFEXv1 no confirmó el resultado de la operación. "
            f"Diagnóstico de ARCA: {diagnostic}. El intento no se reenviará."
        )
    result = extract_fex_block(response, result_key)
    if not isinstance(result, dict):
        raise FiscalAuthorizationUnknown("WSFEXv1 no devolvió el bloque de resultado esperado.")
    return result


def _walk_parameter_rows(value):
    if isinstance(value, dict):
        yield value
        for nested in value.values():
            yield from _walk_parameter_rows(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _walk_parameter_rows(nested)


def _field(row: dict, *names):
    wanted = {name.casefold() for name in names}
    for key, value in row.items():
        if str(key).casefold() in wanted:
            return value
    return None


def _parameter_rows(response: dict) -> list[dict]:
    result = extract_fex_block(response, "FEXResultGet")
    if result is None:
        raise FiscalAuthorizationError("ARCA no devolvió FEXResultGet al consultar los catálogos de exportación.")
    return list(_walk_parameter_rows(result))


def _validate_export_parameter_catalogs(client, *, auth: dict, cmp: dict, payload: dict):
    """Reject stale/guessed country, currency, unit or language codes before numbering."""
    countries = _parameter_rows(client.available_countries(auth=auth))
    country_codes = {
        str(_field(row, "DST_Codigo") or "").strip()
        for row in countries if _field(row, "DST_Codigo") not in (None, "")
    }
    if str(cmp["Dst_cmp"]).zfill(3) not in country_codes:
        raise FiscalAuthorizationError("El país de destino no está vigente en el catálogo WSFEX de ARCA.")

    units = _parameter_rows(client.available_units(auth=auth))
    unit_codes = set()
    for row in units:
        raw = _field(row, "Umed_Id")
        try:
            if raw not in (None, ""):
                unit_codes.add(int(raw))
        except (TypeError, ValueError):
            continue
    for index, item in enumerate((cmp.get("Items") or {}).get("Item") or [], start=1):
        if int(item["Pro_umed"]) not in unit_codes:
            raise FiscalAuthorizationError(f"La unidad de medida del renglón {index} no está vigente en el catálogo WSFEX de ARCA.")

    languages = _parameter_rows(client.available_languages(auth=auth))
    language_codes = set()
    for row in languages:
        raw = _field(row, "Idi_Id")
        try:
            if raw not in (None, ""):
                language_codes.add(int(raw))
        except (TypeError, ValueError):
            continue
    if int(cmp["Idioma_cbte"]) not in language_codes:
        raise FiscalAuthorizationError("El idioma del comprobante no está vigente en el catálogo WSFEX de ARCA.")

    currencies = _parameter_rows(client.available_currencies(auth=auth))
    currency_codes = {
        str(_field(row, "Mon_Id") or "").strip().upper()
        for row in currencies if _field(row, "Mon_Id") not in (None, "")
    }
    currency = str(cmp["Moneda_Id"]).strip().upper()
    if currency not in currency_codes:
        raise FiscalAuthorizationError("La moneda no está vigente en el catálogo WSFEX de ARCA.")

    if currency != "PES":
        quote_date = str(payload.get("quote_date") or "").strip()
        if len(quote_date) != 8 or not quote_date.isdigit():
            raise FiscalAuthorizationError("La exportación en moneda extranjera requiere la fecha de cotización oficial de ARCA.")
        quote_rows = _parameter_rows(
            client.available_currencies_with_quote(auth=auth, quote_date=quote_date)
        )
        matching_quote = next((
            row for row in quote_rows
            if str(_field(row, "Mon_Id") or "").strip().upper() == currency
        ), None)
        if matching_quote is None:
            raise FiscalAuthorizationError(
                "ARCA no informa cotización disponible para esa moneda en la fecha seleccionada. "
                "Consultá el catálogo del día hábil anterior a la fecha del comprobante."
            )
        returned_date = str(_field(matching_quote, "Fecha_ctz", "Mon_fecha") or "").strip()
        if returned_date and returned_date not in {quote_date, quote_date.replace("-", "")}:
            raise FiscalAuthorizationError("El catálogo de monedas de ARCA corresponde a otra fecha.")
        # Error 1667 uses FEXGetPARAM_Ctz as the orientative reference. The
        # separate 2053 rule still requires the actual Banco Nación divisa
        # vendedor of the prior business day for service-export invoices.
        quote_iso = f"{quote_date[:4]}-{quote_date[4:6]}-{quote_date[6:]}"
        quote_response = client.available_currency_quote(
            auth=auth, currency_code=currency, quote_date=quote_iso,
        )
        quote_result = extract_fex_block(quote_response, "FEXResultGet")
        if not isinstance(quote_result, dict):
            raise FiscalAuthorizationError("ARCA no devolvió FEXGetPARAM_Ctz para validar la moneda elegida.")
        try:
            official_rate = Decimal(str(_field(quote_result, "Mon_ctz")))
            invoice_rate = Decimal(str(cmp.get("Moneda_ctz")))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise FiscalAuthorizationError("ARCA no devolvió una cotización numérica válida para la moneda elegida.") from exc
        if not official_rate.is_finite() or official_rate <= 0 or not invoice_rate.is_finite():
            raise FiscalAuthorizationError("La cotización oficial ARCA no es válida.")
        lower_bound = official_rate * Decimal("0.02")
        upper_bound = min(
            official_rate * Decimal("4.00"),
            official_rate + Decimal("1.00"),
        )
        if invoice_rate < lower_bound or invoice_rate > upper_bound:
            raise FiscalAuthorizationError(
                "La cotización indicada está fuera del rango admitido por los controles ARCA: debe quedar entre el 2% y el 400% de FEXGetPARAM_Ctz y no superar en más de 1 la cotización oficial. "
                "Para Factura E de servicios informá el tipo vendedor divisa del Banco Nación correspondiente al día hábil aplicable."
            )


def _response_value(source: dict, *names):
    """Case-insensitive WSFEX field lookup with documented FEXGetCMP aliases."""
    aliases = {
        "cbte_nro": ("cbte_nro", "cbt_nro"),
        "cbte_tipo": ("cbte_tipo",),
        "id_impositivo": ("id_impositivo",),
        "moneda_id": ("moneda_id",),
        "moneda_ctz": ("moneda_ctz",),
    }
    wanted = set()
    for name in names:
        wanted.update(aliases.get(str(name).casefold(), (str(name).casefold(),)))
    if not isinstance(source, dict):
        return None
    for key, value in source.items():
        if str(key).casefold() in wanted:
            return value
    return None


def _validate_result_identity(document, request_cmp: dict, result: dict, *, require_cuit: bool = False):
    try:
        checks = [
            ("Id", int(request_cmp["Id"]), "Id"),
            ("Cbte_Tipo", int(document.cbte_tipo), "Cbte_tipo"),
            ("Punto_vta", int(document.pos_number), "Punto_vta"),
            ("Cbte_nro", int(document.cbte_number), "Cbt_nro"),
        ]
        if require_cuit:
            checks.append(("Cuit", int(document.issuer_cuit), "Cuit"))
        for canonical, expected, alias in checks:
            actual = _response_value(result, canonical, alias)
            if actual is None or int(actual) != expected:
                raise ValueError(canonical)
        response_date = _response_value(result, "Fch_cbte", "Fecha_cbte")
        request_date = str(_response_value(request_cmp, "Fecha_cbte") or "")
        if response_date not in (None, "") and request_date and str(response_date) != request_date:
            raise ValueError("Fecha_cbte")
    except (KeyError, TypeError, ValueError) as exc:
        raise FiscalAuthorizationUnknown(
            "La respuesta WSFEXv1 no coincide con el CUIT, Id, punto de venta y numeración de la solicitud guardada."
        ) from exc


def _validate_consulted_payload(document, result: dict):
    try:
        saved = json.loads(document.request_payload_json or "{}")
        cmp = saved["Cmp"]
        _validate_result_identity(document, cmp, result)
        for field in (
            "Tipo_expo", "Dst_cmp", "Cliente", "Domicilio_cliente",
            "Id_impositivo", "Cuit_pais_cliente", "Moneda_Id", "Idioma_cbte", "Fecha_pago",
            "Permiso_existente", "Forma_pago", "CanMisMonExt", "Obs", "Obs_comerciales",
        ):
            expected_value = _response_value(cmp, field)
            actual_value = _response_value(result, field)
            if str(actual_value or "") != str(expected_value or ""):
                raise ValueError(field)
        for field in ("Imp_total", "Moneda_ctz"):
            expected_value = _response_value(cmp, field)
            actual_value = _response_value(result, field)
            if expected_value in (None, "") and actual_value in (None, ""):
                continue
            expected = Decimal(str(expected_value or 0))
            actual = Decimal(str(actual_value or 0))
            if not expected.is_finite() or not actual.is_finite() or expected != actual:
                raise ValueError(field)
        def item_rows(source):
            block = source.get("Items") or {}
            rows = block.get("Item") if isinstance(block, dict) else block
            if isinstance(rows, dict):
                rows = [rows]
            if not isinstance(rows, list):
                raise ValueError("Items")
            converted = []
            for row in rows:
                converted.append((
                    str(row.get("Pro_ds") or ""),
                    int(row.get("Pro_umed") or 0),
                    Decimal(str(row.get("Pro_qty") or 0)),
                    Decimal(str(row.get("Pro_precio_uni") or 0)),
                    Decimal(str(row.get("Pro_bonificacion") or 0)),
                    Decimal(str(row.get("Pro_total_item") or 0)),
                ))
            return converted
        if item_rows(cmp) != item_rows(result):
            raise ValueError("Items")
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise FiscalAuthorizationUnknown(
            "La consulta FEXGetCMP no coincide con la fotografía inmutable original. "
            "El comprobante queda bloqueado para revisión y no se reenviará."
        ) from exc


class FiscalExportAuthorizationService:
    """Authorize only Factura E service exports through WSFEXv1."""

    @staticmethod
    def authorize(
        db_session,
        *,
        company_id: int,
        pos_number: int,
        payload: dict,
        idempotency_key: str,
        source_type: str = "sale",
        source_id: int | None = None,
        branch_id: int | None = None,
        connection_id: int | None = None,
        wsaa_client=None,
        wsfex_client_factory=None,
    ):
        from app import FiscalConnection
        _company, selected = resolve_connection(
            company_id=company_id, connection_id=connection_id, require_ready=False
        )
        connection = FiscalConnection.query.filter_by(
            id=selected.id, company_id=company_id
        ).populate_existing().with_for_update().first()
        if connection is None:
            raise FiscalTenantError("El perfil fiscal dejó de pertenecer a esta empresa.")
        if connection_id is None and not connection.is_selected:
            current_selected = FiscalConnection.query.filter_by(
                company_id=company_id, is_selected=True
            ).first()
            if current_selected is not None and current_selected.id != connection.id:
                raise FiscalConfigurationError(
                    "El perfil de emisión cambió antes de iniciar la Factura E. Reintentá con el perfil seleccionado."
                )
        identity = (connection.issuer_cuit, connection.environment, int(pos_number), 19, "wsfex")
        with _postgres_issuance_process_guard(
            db_session, connection.id, identity=identity
        ) as acquired:
            if not acquired:
                raise FiscalAuthorizationUnknown(
                    "Ya hay un proceso fiscal activo en esta conexión. No se inició otra Factura E."
                )
            return FiscalExportAuthorizationService._authorize_locked(
                db_session,
                company_id=company_id,
                connection_id=connection.id,
                pos_number=pos_number,
                payload=payload,
                idempotency_key=idempotency_key,
                source_type=source_type,
                source_id=source_id,
                branch_id=branch_id,
                wsaa_client=wsaa_client,
                wsfex_client_factory=wsfex_client_factory,
            )

    @staticmethod
    def _authorize_locked(
        db_session,
        *,
        company_id: int,
        pos_number: int,
        payload: dict,
        idempotency_key: str,
        source_type: str,
        source_id: int | None,
        branch_id: int | None,
        connection_id: int | None = None,
        wsaa_client=None,
        wsfex_client_factory=None,
    ):
        from app import FiscalDocument, FiscalExportPointOfSale

        key = str(idempotency_key or "").strip()
        if not key or len(key) > 128:
            raise FiscalAuthorizationError("Se requiere una clave de idempotencia de hasta 128 caracteres.")
        if not source_type or source_id is None:
            raise FiscalAuthorizationError("La Factura E debe quedar vinculada a una operación de origen.")
        # First resolve ownership and fiscal identity without applying the
        # production switch. This lets the explicit fail-closed WSFEX currency
        # guard below reject unsupported new exports before any credential or
        # WSAA work is attempted.
        company, connection = resolve_connection(
            company_id=company_id, connection_id=connection_id, require_ready=False
        )
        if connection.environment not in {"homologacion", "produccion"}:
            raise FiscalConfigurationError("El ambiente WSFEXv1 no es válido.")

        source_document = FiscalDocument.query.filter(
            FiscalDocument.company_id == company_id,
            FiscalDocument.issuer_cuit == connection.issuer_cuit,
            FiscalDocument.environment == connection.environment,
            FiscalDocument.source_type == (source_type or "sale")[:24],
            FiscalDocument.source_id == source_id,
            FiscalDocument.status.in_({"authorized", "pending", "unknown"}),
        ).order_by(FiscalDocument.id.desc()).first()
        existing = FiscalDocument.query.filter_by(company_id=company_id, idempotency_key=key).first()
        if source_document is not None and (
            source_document.connection_id != connection.id
            or source_document.idempotency_key != key
        ):
            if source_document.status == "authorized":
                return source_document
            raise FiscalAuthorizationUnknown(
                "Esta exportación ya tiene un intento pendiente o indeterminado en otro perfil. "
                "Conciliá el intento con el perfil original antes de continuar."
            )
        if existing is not None and (
            existing.connection_id != connection.id
            or existing.environment != connection.environment
            or existing.issuer_cuit != connection.issuer_cuit
            or existing.pos_number != int(pos_number)
            or existing.cbte_tipo != 19
            or existing.source_type != str(source_type)[:24]
            or existing.source_id != source_id
        ):
            raise FiscalTenantError("La clave de idempotencia ya pertenece a otro origen fiscal de esta empresa.")
        if existing and existing.status in {"authorized", "rejected"}:
            return existing

        # A pending/unknown attempt must remain reconcilable even if the
        # operator later disables or remaps its POS. New authorizations alone
        # require a currently active WSFEX POS assignment.
        if not (existing and existing.status in {"pending", "unknown"}):
            point = FiscalExportPointOfSale.query.filter_by(
                company_id=company_id,
                connection_id=connection.id,
                pos_number=int(pos_number),
                branch_id=branch_id,
                active=True,
            ).first()
            if point is None:
                raise FiscalAuthorizationError(
                    "No existe un punto de venta de exportación WSFEX activo y asignado a la sucursal de la operación."
                )

        # New WSFEX authorizations are disabled for the monotributista
        # profile. Previously persisted pending/unknown requests bypass this
        # check and remain eligible for FEXGetCMP reconciliation.
        if not (existing and existing.status in {"pending", "unknown"}):
            from services.business_billing_service import BusinessBillingService
            fiscal_profile = (BusinessBillingService.load_config(company).get("fiscal") or {})
            try:
                issuer_iva_condition = int(fiscal_profile.get("iva_condition_id")) if fiscal_profile.get("iva_condition_id") not in (None, "") else None
            except (TypeError, ValueError) as exc:
                raise FiscalConfigurationError("La condición frente al IVA del emisor no es válida para WSFEXv1.") from exc
            if issuer_iva_condition is None:
                raise FiscalConfigurationError("Completá la condición frente al IVA del emisor antes de utilizar WSFEXv1.")
            if issuer_iva_condition == 6:
                raise FiscalAuthorizationError(
                    "Esta CUIT figura como monotributista. ARCA indica emitir su Factura E por Comprobantes en línea "
                    "con el punto de venta correspondiente; el flujo WSFEXv1/FEEWS de StockArMobile no se utilizará."
                )

        # For production exports in foreign currency, the current workflow
        # accepts a manually supplied Banco Nación rate but does not yet
        # independently verify it against an authoritative historical source.
        # Fail closed for new authorizations; existing pending/unknown attempts
        # must still be reconciled using their immutable original payload.
        requested_cmp = payload.get("Cmp") if isinstance(payload, dict) else None
        requested_currency = (
            str(requested_cmp.get("Moneda_Id") or "").strip().upper()
            if isinstance(requested_cmp, dict) else ""
        )
        is_pending_reconciliation = bool(existing and existing.status in {"pending", "unknown"})
        if (
            connection.environment == "produccion"
            and requested_currency not in {"", "PES"}
            and not is_pending_reconciliation
        ):
            raise FiscalAuthorizationError(
                "La emisión WSFEX en moneda extranjera está bloqueada en producción hasta verificar "
                "automáticamente el tipo vendedor divisa del Banco Nación del día hábil aplicable. "
                "No se envió el comprobante a ARCA. La conciliación de intentos previos sigue habilitada."
            )

        # All other authorization paths must still satisfy the normal
        # readiness/production gate and have valid credentials.
        company, connection = resolve_connection(
            company_id=company_id, connection_id=connection.id, require_ready=True
        )
        credentials = load_credentials(company_id=company_id, connection_id=connection.id)
        ticket = get_or_refresh_ticket(
            db_session,
            company_id=company_id,
            connection=connection,
            credentials=credentials,
            wsaa_client=wsaa_client or WSAAClient(),
            service_name="wsfex",
        )
        auth = {"Token": ticket["token"], "Sign": ticket["sign"], "Cuit": connection.issuer_cuit}
        client_factory = wsfex_client_factory or (lambda env: WSFEXv1Client(environment=env))
        client = client_factory(connection.environment)

        if existing and existing.status in {"pending", "unknown"}:
            original = json.loads(existing.request_payload_json or "{}")
            original_cmp = original.get("Cmp") if isinstance(original, dict) else None
            if not isinstance(original_cmp, dict):
                raise FiscalAuthorizationUnknown("El intento Factura E no conserva el Cmp original para conciliar.")
            FiscalAuthorizationService._acquire_issuance_lock(
                db_session,
                company_id=company_id,
                connection_id=connection.id,
                idempotency_key=key,
                reconciliation=True,
            )
            return FiscalExportAuthorizationService._reconcile(
                db_session, document=existing, request_cmp=original_cmp,
                client=client, auth=auth,
            )

        if existing is not None:
            return existing

        cmp_input = payload.get("Cmp") if isinstance(payload, dict) else None
        if not isinstance(cmp_input, dict):
            raise FiscalAuthorizationError("Falta Cmp en la solicitud WSFEXv1.")
        normalized_cmp = validate_export_invoice_request(cmp_input)
        if int(normalized_cmp["Punto_vta"]) != int(pos_number):
            raise FiscalAuthorizationError("El punto de venta de la solicitud no coincide con el punto WSFEX asignado a la sucursal.")
        _validate_export_parameter_catalogs(
            client, auth=auth, cmp=normalized_cmp, payload=payload,
        )
        supplied_issuer = payload.get("issuer") if isinstance(payload.get("issuer"), dict) else {}
        if supplied_issuer.get("cuit") and str(supplied_issuer["cuit"]) != str(connection.issuer_cuit):
            raise FiscalTenantError("La CUIT emisora de la fotografía no coincide con la conexión ARCA configurada.")
        issuer_snapshot = dict(supplied_issuer)
        issuer_snapshot["cuit"] = connection.issuer_cuit
        stored_base = dict(payload)
        stored_base["issuer"] = issuer_snapshot

        FiscalAuthorizationService._acquire_issuance_lock(
            db_session,
            company_id=company_id,
            connection_id=connection.id,
            idempotency_key=key,
            reconciliation=False,
        )
        try:
            # Both independent WSFEX sequences are queried only after the
            # durable connection lock is held. An interrupted attempt is later
            # reconciled by FEXGetCMP; it is never sent a second time.
            last_id = client.last_request_id(auth=auth)
            last_number = client.last_authorized(auth=auth, pos_number=int(pos_number), cbte_type=19)
            normalized_cmp["Id"] = int(last_id) + 1
            normalized_cmp["Cbte_nro"] = int(last_number) + 1
            normalized_cmp = validate_export_invoice_request(normalized_cmp)
        except Exception:
            FiscalAuthorizationService._release_issuance_lock_by_key(
                db_session,
                company_id=company_id,
                connection_id=connection.id,
                idempotency_key=key,
            )
            db_session.commit()
            raise

        stored_base["Cmp"] = normalized_cmp
        fingerprint = _fingerprint(stored_base)
        try:
            total_amount = Decimal(str(normalized_cmp["Imp_total"]))
            exchange_rate = Decimal(str(normalized_cmp.get("Moneda_ctz") or "1"))
            if not total_amount.is_finite() or not exchange_rate.is_finite() or exchange_rate <= 0:
                raise ValueError("numeric")
        except (InvalidOperation, TypeError, ValueError) as exc:
            FiscalAuthorizationService._release_issuance_lock_by_key(
                db_session, company_id=company_id, connection_id=connection.id, idempotency_key=key,
            )
            db_session.commit()
            raise FiscalAuthorizationError("El total o la cotización de Factura E no son válidos.") from exc

        document = FiscalDocument(
            company_id=company_id,
            connection_id=connection.id,
            branch_id=branch_id,
            source_type=str(source_type)[:24],
            source_id=source_id,
            idempotency_key=key,
            issuer_cuit=connection.issuer_cuit,
            environment=connection.environment,
            cbte_tipo=19,
            pos_number=int(pos_number),
            cbte_number=int(normalized_cmp["Cbte_nro"]),
            status="pending",
            receiver_doc_type=None,
            receiver_doc_number=None,
            currency_code=str(normalized_cmp["Moneda_Id"])[:3],
            exchange_rate=exchange_rate,
            total_amount=total_amount,
            request_fingerprint=fingerprint,
            request_payload_json=json.dumps(stored_base, ensure_ascii=False, default=_json_default),
        )
        db_session.add(document)
        db_session.flush()
        _record_event(
            db_session,
            document=document,
            event_type="export_authorization_started",
            summary="Factura E preparada; numeración WSFEX consultada y solicitud persistida antes del envío.",
            details={
                "pos_number": int(pos_number),
                "cbte_tipo": 19,
                "cbte_number": int(document.cbte_number),
                "request_fingerprint": fingerprint,
                "request_payload": stored_base,
            },
        )
        db_session.commit()

        try:
            response = client.request_cae(auth=auth, cmp=normalized_cmp)
        except Exception as request_error:
            document.status = "unknown"
            _record_event(
                db_session,
                document=document,
                event_type="export_authorization_ambiguous",
                summary="WSFEXv1 no devolvió una respuesta concluyente. Se requiere FEXGetCMP antes de repetir.",
                details={"error_type": type(request_error).__name__},
            )
            db_session.commit()
            try:
                return FiscalExportAuthorizationService._reconcile(
                    db_session, document=document, request_cmp=normalized_cmp,
                    client=client, auth=auth,
                )
            except Exception as reconcile_error:
                raise FiscalAuthorizationUnknown(
                    "No se pudo confirmar el resultado de Factura E. El intento quedó guardado y no se reenviará."
                ) from reconcile_error

        diagnostic = WSFEXv1Client._format_remote_error(response)
        if diagnostic:
            document.status = "unknown"
            document.response_summary_json = json.dumps(response, ensure_ascii=False, default=_json_default)
            _record_event(
                db_session,
                document=document,
                event_type="export_authorization_remote_error",
                summary="WSFEXv1 devolvió un error de cabecera o infraestructura; el estado se conserva para consulta.",
                details={"diagnostic": diagnostic, "response": response},
            )
            db_session.commit()
            raise FiscalAuthorizationUnknown(
                "WSFEXv1 devolvió un error que requiere conciliación. No se reenviará Factura E automáticamente."
            )

        result = extract_fex_block(response, "FEXResultAuth")
        try:
            if not isinstance(result, dict):
                raise ValueError("FEXResultAuth")
            _validate_result_identity(document, normalized_cmp, result, require_cuit=True)
        except (FiscalAuthorizationUnknown, ValueError):
            document.status = "unknown"
            document.response_summary_json = json.dumps(response, ensure_ascii=False, default=_json_default)
            _record_event(
                db_session, document=document,
                event_type="export_authorization_unclassified",
                summary="La respuesta directa WSFEXv1 no coincide con el intento persistido.",
                details={"response": response},
            )
            db_session.commit()
            raise FiscalAuthorizationUnknown(
                "La respuesta de WSFEXv1 está incompleta o no coincide con la solicitud. Se requiere conciliación."
            )

        result_code = str(result.get("Resultado") or "").strip().upper()
        if result_code == "A" and result.get("Cae"):
            return FiscalExportAuthorizationService._mark_authorized(
                db_session, document=document, request_cmp=normalized_cmp, result=result, response=response,
            )
        if result_code == "R":
            document.status = "rejected"
            document.result_code = "R"
            document.observations_json = json.dumps(
                {"Motivos_Obs": result.get("Motivos_Obs")}, ensure_ascii=False, default=_json_default
            )
            document.response_summary_json = json.dumps(response, ensure_ascii=False, default=_json_default)
            _record_event(
                db_session, document=document,
                event_type="export_authorization_rejected",
                summary="ARCA rechazó la Factura E.",
                details={"result": "R", "motivos_obs": result.get("Motivos_Obs")},
            )
            FiscalAuthorizationService._release_issuance_lock(db_session, document=document)
            db_session.commit()
            return document

        document.status = "unknown"
        document.response_summary_json = json.dumps(response, ensure_ascii=False, default=_json_default)
        _record_event(
            db_session, document=document,
            event_type="export_authorization_unclassified",
            summary="La respuesta directa WSFEXv1 no permitió clasificar autorización o rechazo.",
            details={"response": response},
        )
        db_session.commit()
        raise FiscalAuthorizationUnknown("WSFEXv1 no confirmó aprobación ni rechazo de Factura E.")

    @staticmethod
    def _reconcile(db_session, *, document, request_cmp: dict, client, auth: dict):
        try:
            response = client.consult_document(
                auth=auth,
                pos_number=document.pos_number,
                cbte_type=document.cbte_tipo,
                cbte_number=document.cbte_number,
            )
            result = _fex_result(response, "FEXResultGet")
            _validate_consulted_payload(document, result)
        except Exception as exc:
            raise FiscalAuthorizationUnknown(
                "FEXGetCMP no permitió confirmar este intento. No se enviará una nueva Factura E."
            ) from exc
        result_code = str(result.get("Resultado") or "").strip().upper()
        if result_code == "A" and result.get("Cae"):
            return FiscalExportAuthorizationService._mark_authorized(
                db_session, document=document, request_cmp=request_cmp, result=result, response=response,
            )
        if result_code == "R":
            document.status = "rejected"
            document.result_code = "R"
            document.observations_json = json.dumps(
                {"Motivos_Obs": result.get("Motivos_Obs")}, ensure_ascii=False, default=_json_default
            )
            document.response_summary_json = json.dumps(response, ensure_ascii=False, default=_json_default)
            _record_event(
                db_session, document=document,
                event_type="export_reconciled_rejected",
                summary="FEXGetCMP confirmó el rechazo de la Factura E.",
                details={"motivos_obs": result.get("Motivos_Obs")},
            )
            FiscalAuthorizationService._release_issuance_lock(db_session, document=document)
            db_session.commit()
            return document
        raise FiscalAuthorizationUnknown(
            "FEXGetCMP devolvió un estado sin autorización ni rechazo concluyente. La emisión sigue bloqueada."
        )

    @staticmethod
    def _mark_authorized(db_session, *, document, request_cmp, result, response):
        cae = str(result.get("Cae") or "").strip()
        due_date = _parse_date(result.get("Fch_venc_Cae"))
        if len(cae) != 14 or not cae.isdigit() or due_date is None:
            document.status = "unknown"
            document.result_code = str(result.get("Resultado") or "A")[:8]
            document.response_summary_json = json.dumps(
                {"error": "WSFEXv1 indicó resultado favorable sin CAE/vencimiento válidos.", "response": response},
                ensure_ascii=False, default=_json_default,
            )
            _record_event(
                db_session, document=document,
                event_type="export_authorization_response_invalid",
                summary="WSFEXv1 indicó autorización pero no devolvió CAE o vencimiento válidos.",
            )
            db_session.commit()
            raise FiscalAuthorizationUnknown(
                "WSFEXv1 no devolvió un CAE o vencimiento válido. El intento se conserva para conciliación."
            )
        _validate_result_identity(document, request_cmp, result)
        document.status = "authorized"
        document.result_code = str(result.get("Resultado") or "A")[:8]
        document.cae = cae
        document.cae_due_date = due_date
        document.authorized_at = _utcnow_naive()
        document.observations_json = json.dumps(
            {"Motivos_Obs": result.get("Motivos_Obs")}, ensure_ascii=False, default=_json_default
        )
        document.response_summary_json = json.dumps(response or {}, ensure_ascii=False, default=_json_default)
        _record_event(
            db_session, document=document,
            event_type="export_authorization_approved",
            summary="ARCA autorizó la Factura E mediante WSFEXv1.",
            details={"cae_last4": cae[-4:], "cbte_number": document.cbte_number},
        )
        FiscalAuthorizationService._release_issuance_lock(db_session, document=document)
        db_session.commit()
        return document
