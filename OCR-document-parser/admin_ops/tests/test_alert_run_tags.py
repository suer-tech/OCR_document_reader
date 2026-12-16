from datetime import datetime, timezone

from admin_ops.tesseract_alerts import enqueue, mark


def test_run_tag_survives_delivery_and_reopen(tmp_path):
    path = tmp_path / "alerts.sqlite3"
    now = datetime.now(timezone.utc)
    row = dict(document_id="doc", pipeline_run_id="run-a", detected=now, started_at=now)
    warning = dict(row, event_id="1", route="vision_failed")
    pending = enqueue(path, [warning], [11, 22], timezone.utc)
    assert len(pending) == 2
    for event, recipient, body in pending:
        assert body.startswith("#OCR0001 🟠")
        mark(path, event, recipient, True)

    rows = [
        warning,
        dict(row, event_id="2", route="model_http200"),
        dict(row, event_id="3", route="pdf_empty"),
        dict(row, event_id="4", route="empty_result"),
        dict(row, event_id="5", route="empty_result", pipeline_run_id="run-b"),
    ]
    pending = enqueue(path, rows, [11], timezone.utc)
    assert [body.split()[:2] for _, _, body in pending] == [
        ["#OCR0001", "🚨"], ["#OCR0001", "🚨"], ["#OCR0001", "🔴"], ["#OCR0002", "🔴"],
    ]
    assert all("/trace run-a" in body for _, _, body in pending[:3])
    assert enqueue(path, [], [11], timezone.utc) == pending
