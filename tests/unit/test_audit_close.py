"""Closing the audit log while another thread writes must wait: SQLite crashes otherwise."""

import threading

from veridone.execution.receipts import AuditLog


def test_close_waits_for_a_running_write(tmp_path):
    log = AuditLog(tmp_path / "audit.db")
    log.append("run", "started", {})
    closing = threading.Thread(target=log.close)
    with log._lock:  # Another thread is in the middle of a write.
        closing.start()
        closing.join(timeout=0.3)
        assert closing.is_alive()
        assert log._db.execute("SELECT count(*) FROM audit").fetchone() == (1,)
    closing.join(timeout=5)
    assert not closing.is_alive()
