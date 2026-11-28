# Two reports' agents writing at the same moment must not pick the same record ID
# (seen live: "IntegrityError: UNIQUE constraint failed: case_events.event_id" on the second report).
import threading


def _run_together(n_threads, n_each, work):
    """Start n_threads at once, each calling work(thread_no) n_each times; return the exceptions raised."""
    import tools

    tools.get_clock()  # the first connection migrates the DB once; the backend does this at start-up
    errors, start = [], threading.Barrier(n_threads)

    def run(t):
        start.wait()
        for _ in range(n_each):
            try:
                work(t)
            except Exception as e:  # noqa: BLE001 - the test reports whatever went wrong
                errors.append(e)

    threads = [threading.Thread(target=run, args=(t,)) for t in range(n_threads)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    return errors


def test_agents_logging_at_once_get_distinct_event_ids(seed_db):
    import db
    import tools

    with db.get_conn() as conn:
        before = conn.execute("SELECT COUNT(*) FROM case_events").fetchone()[0]
    errors = _run_together(6, 15, lambda t: tools.log_agent_step(None, f"Agent{t}", "step"))
    assert errors == []
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM case_events").fetchone()[0] == before + 6 * 15


def test_emails_and_messages_at_once_get_distinct_ids(seed_db):
    # The outbox, buyer messages and the events they write each have their own numbered IDs.
    import db
    import tools

    with db.get_conn() as conn:
        case_id = conn.execute("SELECT case_id FROM cases ORDER BY case_id LIMIT 1").fetchone()[0]
        before = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("outbox", "buyer_messages")}

    def work(t):
        if t % 2:
            tools.send_email("buyer@example.com", "Update", "Body", case_id)
        else:
            assert tools.notify_buyer(case_id, "Update", "Body", email=False)["ok"]

    errors = _run_together(6, 10, work)
    assert errors == []
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == before["outbox"] + 3 * 10
        assert conn.execute("SELECT COUNT(*) FROM buyer_messages").fetchone()[0] == before["buyer_messages"] + 3 * 10
