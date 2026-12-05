from pathlib import Path

from services.backup_service import BackupService


def test_backup_schedule_is_monthly_and_plan_based():
    assert BackupService.monthly_backup_slots("trial") == (5,)
    assert BackupService.monthly_backup_slots("entrepreneur") == (5,)
    assert BackupService.monthly_backup_slots("business") == (5, 15)
    assert BackupService.monthly_backup_slots("premium") == (5, 10, 20)
    assert BackupService.monthly_backup_slots("unknown-plan") == (5,)


def test_render_backup_cron_runs_daily_while_plan_slots_limit_creation():
    render = Path("render.yaml").read_text(encoding="utf-8")
    assert "name: stockarmobile-daily-backup" in render
    assert 'schedule: "15 3 * * *"' in render
    # The job can run daily, while BackupService only creates a backup when
    # the current date is one of the company's plan-specific monthly slots.
    assert 'schedule: "15 3 1,10,15,20 * *"' not in render



def test_backup_cron_script_reports_skipped_restore_verification(capsys):
    from types import SimpleNamespace

    from scripts.run_backup_maintenance import _report_response

    response = SimpleNamespace(
        headers={"Content-Type": "application/json"},
        ok=True,
        status_code=200,
        json=lambda: {
            "ok": True,
            "companies_processed": 1,
            "results": [{"status": "skipped"}],
            "restore_verification": {
                "valid": True,
                "status": "skipped",
                "skipped": True,
            },
        },
    )

    assert _report_response(response) == 0
    assert "restore_verification=skipped" in capsys.readouterr().out
