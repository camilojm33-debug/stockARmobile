"""Server-side idempotency for the PWA's offline client-creation protocol."""

import hashlib
import json
import uuid
from datetime import timedelta

from app import Branch, Client, Company, OfflineClientCreation, User, db, utcnow


def _login(client, user_id):
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True


def _payload_hash(company_id, user_id, branch_id, form):
    fields = [
        [name, [value] if isinstance(value, str) else list(value)]
        for name, value in sorted(form.items())
        if name not in {"csrf_token", "offline_uuid"}
    ]
    scope = [str(company_id), str(user_id), str(branch_id or ""), "POST", "/clientes/create"]
    serialized = json.dumps([scope, fields], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _setup_tenant(app):
    company = Company(
        name="Offline client ledger tenant",
        active=True,
        trial_ends_at=utcnow() + timedelta(days=10),
    )
    db.session.add(company)
    db.session.flush()

    branch = Branch(
        company_id=company.id,
        name="Casa central",
        code="OFFLINE-CLIENT",
        active=True,
        is_default=True,
    )
    user = User(
        username="offline-client-ledger-admin",
        email="offline-client-ledger-admin@example.test",
        password_hash="test-hash",
        role="admin",
        active=True,
        company_id=company.id,
    )
    db.session.add_all([branch, user])
    db.session.commit()
    return company, branch, user


def _headers(company, branch, user, request_key):
    return {
        "X-Offline-Request-Id": request_key,
        "X-Offline-User-Id": str(user.id),
        "X-Offline-Company-Id": str(company.id),
        "X-Offline-Branch-Id": str(branch.id),
    }


def test_offline_client_creation_is_atomic_idempotent_and_verifiable(app):
    company, branch, user = _setup_tenant(app)
    client = app.test_client()
    _login(client, user.id)

    identity_response = client.get("/api/offline/identity")
    assert identity_response.status_code == 200
    assert identity_response.get_json()["branchId"] == str(branch.id)

    form = {
        "name": "Cliente offline único",
        "email": "offline-client-unique@example.test",
        "phone": "3624000000",
        "whatsapp": "",
        "email_marketing_consent": "unknown",
        "whatsapp_marketing_consent": "unknown",
        "offline_uuid": "browser-form-uuid-is-excluded-from-hash",
    }
    request_key = uuid.uuid4().hex
    headers = _headers(company, branch, user, request_key)
    payload_hash = _payload_hash(company.id, user.id, branch.id, form)

    created = client.post("/clientes/add", data=form, headers=headers)
    assert created.status_code == 201
    created_payload = created.get_json()
    assert created_payload["success"] is True
    assert created_payload["client_creation_confirmed"] is True
    assert created_payload["redirect_url"] == "/clientes/"

    with app.app_context():
        records = OfflineClientCreation.query.filter_by(
            company_id=company.id, request_key=request_key
        ).all()
        clients = Client.query.filter_by(
            company_id=company.id, email="offline-client-unique@example.test"
        ).all()
        assert len(records) == 1
        assert len(clients) == 1
        assert records[0].user_id == user.id
        assert records[0].branch_id == branch.id
        assert records[0].payload_hash == payload_hash

    replay = client.post("/clientes/add", data=form, headers=headers)
    assert replay.status_code == 200
    assert replay.get_json()["client_creation_confirmed"] is True
    assert replay.get_json()["redirect_url"] == created_payload["redirect_url"]

    changed_form = {**form, "name": "Contenido diferente"}
    conflict = client.post("/clientes/add", data=changed_form, headers=headers)
    assert conflict.status_code == 409
    assert conflict.get_json()["code"] == "offline_client_request_conflict"

    verification = client.get(
        "/clientes/offline-creation-status",
        query_string={"request_key": request_key, "payload_hash": payload_hash},
    )
    assert verification.status_code == 200
    verification_payload = verification.get_json()
    assert verification_payload == {
        "userId": str(user.id),
        "companyId": str(company.id),
        "branchId": str(branch.id),
        "confirmed": True,
        "responseLocation": "/clientes/",
    }

    missing = client.get(
        "/clientes/offline-creation-status",
        query_string={"request_key": uuid.uuid4().hex, "payload_hash": payload_hash},
    )
    assert missing.status_code == 200
    assert missing.get_json()["confirmed"] is False

    with app.app_context():
        assert OfflineClientCreation.query.filter_by(
            company_id=company.id, request_key=request_key
        ).count() == 1
        assert Client.query.filter_by(
            company_id=company.id, email="offline-client-unique@example.test"
        ).count() == 1


def test_offline_client_creation_rejects_missing_or_changed_branch_identity(app):
    company, branch, user = _setup_tenant(app)
    client = app.test_client()
    _login(client, user.id)
    form = {
        "name": "Cliente contexto protegido",
        "email": "offline-client-context@example.test",
        "email_marketing_consent": "unknown",
        "whatsapp_marketing_consent": "unknown",
    }
    request_key = uuid.uuid4().hex
    headers = _headers(company, branch, user, request_key)
    headers["X-Offline-Branch-Id"] = ""

    response = client.post("/clientes/add", data=form, headers=headers)
    assert response.status_code == 409
    assert response.get_json()["code"] == "offline_client_identity_mismatch"

    with app.app_context():
        assert OfflineClientCreation.query.filter_by(
            company_id=company.id, request_key=request_key
        ).count() == 0
        assert Client.query.filter_by(
            company_id=company.id, email="offline-client-context@example.test"
        ).count() == 0


def test_online_client_form_keeps_the_legacy_redirect_flow(app):
    company, branch, user = _setup_tenant(app)
    client = app.test_client()
    _login(client, user.id)

    response = client.post("/clientes/add", data={
        "name": "Cliente alta online",
        "email": "online-client@example.test",
        "email_marketing_consent": "unknown",
        "whatsapp_marketing_consent": "unknown",
    })

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/clientes/")
    with app.app_context():
        assert Client.query.filter_by(
            company_id=company.id, email="online-client@example.test"
        ).count() == 1
        assert OfflineClientCreation.query.filter_by(company_id=company.id).count() == 0


def test_single_branch_tenant_exposes_resolved_default_branch_to_offline_client_forms(app):
    company, branch, user = _setup_tenant(app)
    client = app.test_client()
    _login(client, user.id)

    response = client.get("/clientes/")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert f'data-active-branch-id="{branch.id}"' in html
    assert f'data-active-branch-id="{company.id}"' not in html
