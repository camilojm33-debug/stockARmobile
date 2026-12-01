"""Protect fiscal attempt snapshots and lifecycle events from mutation."""
from alembic import op
import sqlalchemy as sa


revision = "20261203_01_fiscal_guards"
down_revision = "20261202_01_fiscal_attempts"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("fiscal_documents") or not inspector.has_table("fiscal_document_events"):
        raise RuntimeError("No se pueden proteger los intentos: faltan tablas fiscales requeridas.")

    if bind.dialect.name == "postgresql":
        op.execute("""
            CREATE FUNCTION protect_fiscal_document_history() RETURNS trigger AS $$
            BEGIN
                IF TG_OP = 'DELETE' THEN
                    RAISE EXCEPTION 'Fiscal documents are retained as audit history';
                END IF;
                IF OLD.status IN ('authorized', 'rejected') THEN
                    RAISE EXCEPTION 'Terminal fiscal attempts are immutable';
                END IF;
                IF (to_jsonb(OLD) - ARRAY[
                    'status', 'cae', 'cae_due_date', 'result_code',
                    'observations_json', 'response_summary_json', 'authorized_at', 'updated_at'
                ]) IS DISTINCT FROM (to_jsonb(NEW) - ARRAY[
                    'status', 'cae', 'cae_due_date', 'result_code',
                    'observations_json', 'response_summary_json', 'authorized_at', 'updated_at'
                ]) THEN
                    RAISE EXCEPTION 'Fiscal attempt request identity and payload are immutable';
                END IF;
                IF OLD.status = 'unknown' AND NEW.status = 'pending' THEN
                    RAISE EXCEPTION 'Unknown fiscal attempts cannot return to pending';
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
        """)
        op.execute("""
            CREATE TRIGGER trg_fiscal_documents_history_guard
            BEFORE UPDATE OR DELETE ON fiscal_documents
            FOR EACH ROW EXECUTE FUNCTION protect_fiscal_document_history()
        """)
        op.execute("""
            CREATE FUNCTION protect_fiscal_document_events() RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'Fiscal document events are append-only';
            END;
            $$ LANGUAGE plpgsql
        """)
        op.execute("""
            CREATE TRIGGER trg_fiscal_document_events_append_only
            BEFORE UPDATE OR DELETE ON fiscal_document_events
            FOR EACH ROW EXECUTE FUNCTION protect_fiscal_document_events()
        """)
        return

    if bind.dialect.name == "sqlite":
        op.execute("""
            CREATE TRIGGER trg_fiscal_documents_history_guard_update
            BEFORE UPDATE ON fiscal_documents
            WHEN OLD.status IN ('authorized', 'rejected')
              OR OLD.id IS NOT NEW.id
              OR OLD.company_id IS NOT NEW.company_id
              OR OLD.connection_id IS NOT NEW.connection_id
              OR OLD.branch_id IS NOT NEW.branch_id
              OR OLD.source_type IS NOT NEW.source_type
              OR OLD.source_id IS NOT NEW.source_id
              OR OLD.idempotency_key IS NOT NEW.idempotency_key
              OR OLD.issuer_cuit IS NOT NEW.issuer_cuit
              OR OLD.environment IS NOT NEW.environment
              OR OLD.cbte_tipo IS NOT NEW.cbte_tipo
              OR OLD.pos_number IS NOT NEW.pos_number
              OR OLD.cbte_number IS NOT NEW.cbte_number
              OR OLD.receiver_doc_type IS NOT NEW.receiver_doc_type
              OR OLD.receiver_doc_number IS NOT NEW.receiver_doc_number
              OR OLD.currency_code IS NOT NEW.currency_code
              OR OLD.exchange_rate IS NOT NEW.exchange_rate
              OR OLD.total_amount IS NOT NEW.total_amount
              OR OLD.request_payload_json IS NOT NEW.request_payload_json
              OR OLD.request_fingerprint IS NOT NEW.request_fingerprint
              OR OLD.issued_at IS NOT NEW.issued_at
              OR OLD.created_at IS NOT NEW.created_at
              OR (OLD.status = 'unknown' AND NEW.status = 'pending')
            BEGIN
                SELECT RAISE(ABORT, 'Fiscal attempt identity/history is immutable');
            END
        """)
        op.execute("""
            CREATE TRIGGER trg_fiscal_documents_history_guard_delete
            BEFORE DELETE ON fiscal_documents
            BEGIN
                SELECT RAISE(ABORT, 'Fiscal documents are retained as audit history');
            END
        """)
        op.execute("""
            CREATE TRIGGER trg_fiscal_document_events_append_only_update
            BEFORE UPDATE ON fiscal_document_events
            BEGIN
                SELECT RAISE(ABORT, 'Fiscal document events are append-only');
            END
        """)
        op.execute("""
            CREATE TRIGGER trg_fiscal_document_events_append_only_delete
            BEFORE DELETE ON fiscal_document_events
            BEGIN
                SELECT RAISE(ABORT, 'Fiscal document events are append-only');
            END
        """)
        return

    raise RuntimeError(f"El motor {bind.dialect.name} no tiene triggers fiscales de inmutabilidad implementados.")


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("DROP TRIGGER trg_fiscal_document_events_append_only ON fiscal_document_events")
        op.execute("DROP FUNCTION protect_fiscal_document_events()")
        op.execute("DROP TRIGGER trg_fiscal_documents_history_guard ON fiscal_documents")
        op.execute("DROP FUNCTION protect_fiscal_document_history()")
    elif bind.dialect.name == "sqlite":
        op.execute("DROP TRIGGER trg_fiscal_document_events_append_only_delete")
        op.execute("DROP TRIGGER trg_fiscal_document_events_append_only_update")
        op.execute("DROP TRIGGER trg_fiscal_documents_history_guard_delete")
        op.execute("DROP TRIGGER trg_fiscal_documents_history_guard_update")
    else:
        raise RuntimeError(f"El motor {bind.dialect.name} no tiene triggers fiscales de inmutabilidad implementados.")
