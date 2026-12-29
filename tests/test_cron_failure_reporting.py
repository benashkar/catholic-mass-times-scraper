"""Offline regressions for cron status and DB lifecycle.

No real DB, HTTP, browser, or notification calls are made.
Run directly with unittest as well as in CI's pytest suite.
"""

import os
import sys
import unittest
from contextlib import ExitStack
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import discovermass_to_db99 as mass
import extract_bulletins_to_db99 as bulletins
import rescore_names_sql as rescore
import run_daily_pipeline as pipeline
import run_walled_sweep as walled
from src.utils import telegram


def mock_connection():
    conn = MagicMock()
    cur = conn.cursor.return_value
    cur.__enter__.return_value = cur
    return conn, cur


class CronRegressionTests(unittest.TestCase):
    def test_empty_mass_enumeration_is_failed_without_writes(self):
        conn, cur = mock_connection()
        with (
            patch.object(sys, "argv", ["discovermass_to_db99.py", "--state", "WI", "--commit"]),
            patch.object(mass, "get_connection", return_value=conn),
            patch.object(mass, "load_existing_churches", return_value=[{}]),
            patch.object(mass, "enumerate_parishes", return_value=[]),
            patch.object(mass, "_commit_plan") as commit,
        ):
            self.assertEqual(mass.main(), 1)
        commit.assert_not_called()
        cur.execute.assert_not_called()
        conn.close.assert_called_once()

    def test_all_mass_parses_failed_without_writes(self):
        conn, cur = mock_connection()
        with (
            patch.object(sys, "argv", ["discovermass_to_db99.py", "--state", "WI", "--commit"]),
            patch.object(mass, "get_connection", return_value=conn),
            patch.object(mass, "load_existing_churches", return_value=[]),
            patch.object(mass, "enumerate_parishes", return_value=["sample-wi"]),
            patch.object(mass, "parse_parish", return_value=None),
            patch.object(mass, "print_report"),
            patch.object(mass, "_commit_plan") as commit,
        ):
            self.assertEqual(mass.main(), 1)
        commit.assert_not_called()
        cur.execute.assert_not_called()
        conn.close.assert_called_once()

    def test_valid_fresh_mass_shard_is_noop_success(self):
        initial, initial_cur = mock_connection()
        final, final_cur = mock_connection()
        existing = [
            {"slug": "sample-wi", "last_scraped_at": datetime.now(UTC).replace(tzinfo=None)}
        ]

        def enumerate_fresh(**kwargs):
            initial.close.assert_called_once()
            return ["sample-wi"]

        with (
            patch.object(
                sys,
                "argv",
                ["discovermass_to_db99.py", "--state", "WI", "--commit", "--stale-days", "6"],
            ),
            patch.object(mass, "get_connection", side_effect=[initial, final]),
            patch.object(mass, "load_existing_churches", return_value=existing),
            patch.object(mass, "enumerate_parishes", side_effect=enumerate_fresh),
            patch.object(mass, "parse_parish") as parse,
            patch.object(mass, "print_report"),
            patch.object(mass, "_commit_plan") as commit,
        ):
            self.assertEqual(mass.main(), 0)
        parse.assert_not_called()
        commit.assert_not_called()
        initial_cur.execute.assert_not_called()
        final_cur.execute.assert_called_once()
        final.close.assert_called_once()

    def _run_bulletins(self, *, log_error=False, worker_error=False):
        initial, selection = mock_connection()
        worker, _ = mock_connection()
        final, log_cursor = mock_connection()
        selection.fetchall.return_value = [{"church_id": 1, "slug": "sample", "state_code": "NV"}]
        if log_error:
            log_cursor.execute.side_effect = RuntimeError("lost connection")

        def process(*args):
            initial.close.assert_called_once()
            selection.close.assert_called_once()
            return {"pdfs_found": 1, "pdfs_extracted": 1, "names_inserted": 0}

        connections = [initial, RuntimeError("DB unavailable") if worker_error else worker, final]
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(
                    sys, "argv", ["extract_bulletins_to_db99.py", "--workers", "1", "--state", "NV"]
                )
            )
            connect = stack.enter_context(
                patch.object(bulletins, "get_connection", side_effect=connections)
            )
            stack.enter_context(patch.object(bulletins, "ensure_schema"))
            stack.enter_context(patch.object(bulletins.host_policy, "ensure_schema"))
            stack.enter_context(patch.object(bulletins.host_policy, "load", return_value={}))
            stack.enter_context(patch.object(bulletins, "prewarm_shared_state"))
            mock_process = stack.enter_context(
                patch.object(bulletins, "process_church", side_effect=process)
            )
            rc = bulletins.main()
        self.assertEqual(connect.call_count, 3)
        initial.close.assert_called_once()
        final.close.assert_called_once()
        if worker_error:
            mock_process.assert_not_called()
        else:
            worker.close.assert_called_once()
            mock_process.assert_called_once()
        self.assertEqual(log_cursor.execute.call_count, 1)
        args = log_cursor.execute.call_args.args[1]
        self.assertEqual(args[1], "failed" if worker_error else "completed")
        self.assertIn("[worker-failure]" if worker_error else "[queue-drained]", args[-1])
        return rc

    def test_bulletin_releases_coordinator_before_workers_and_logs_on_new_connection(self):
        self.assertEqual(self._run_bulletins(), 0)

    def test_bulletin_log_failure_is_nonzero(self):
        self.assertEqual(self._run_bulletins(log_error=True), 1)

    def test_bulletin_worker_setup_failure_is_not_hidden(self):
        self.assertEqual(self._run_bulletins(worker_error=True), 1)

    def test_walled_sweep_partial_failure_is_nonzero(self):
        with (
            patch.object(sys, "argv", ["run_walled_sweep.py", "--states", "WI,NV"]),
            patch.object(walled, "run_state", side_effect=[True, False]),
            patch.object(walled.time, "sleep"),
            patch.object(telegram, "send_telegram", return_value=False),
        ):
            self.assertEqual(walled.main(), 1)

    def test_walled_sweep_success_remains_zero(self):
        with (
            patch.object(sys, "argv", ["run_walled_sweep.py", "--states", "WI,NV"]),
            patch.object(walled, "run_state", return_value=True),
            patch.object(walled.time, "sleep"),
            patch.object(telegram, "send_telegram", return_value=True),
        ):
            self.assertEqual(walled.main(), 0)

    def test_corpus_db_failure_is_not_healthy(self):
        conn, cur = mock_connection()
        cur.execute.side_effect = RuntimeError("lost connection")
        with patch.object(rescore, "get_connection", return_value=conn):
            self.assertEqual(pipeline.corpus_is_stale(), (True, None))
        conn.close.assert_called_once()

    def test_empty_corpus_is_not_healthy(self):
        conn, cur = mock_connection()
        cur.fetchone.return_value = {"oldest_days": None}
        with patch.object(rescore, "get_connection", return_value=conn):
            self.assertEqual(pipeline.corpus_is_stale(), (True, None))
        conn.close.assert_called_once()

    def test_noop_verifies_recent_output_and_fails_if_missing(self):
        conn, cur = mock_connection()

        def run_cmd(command, *args, **kwargs):
            return "verify_bulletin_run.py" not in command

        with (
            patch.object(sys, "argv", ["run_daily_pipeline.py", "--bulletins-only"]),
            patch.dict(os.environ, {"RENDER_API_KEY": ""}),
            patch.object(pipeline, "BULLETIN_SHARDED", True),
            patch.object(
                pipeline, "run_sharded_bulletin_sweep", return_value=pipeline.SWEEP_NOTHING_DUE
            ),
            patch.object(pipeline, "corpus_is_stale", return_value=(False, 6)),
            patch.object(pipeline, "run_cmd", side_effect=run_cmd) as command,
            patch.object(rescore, "get_connection", return_value=conn),
        ):
            self.assertEqual(pipeline.main(), 1)
        verify = [
            call.args[0]
            for call in command.call_args_list
            if "verify_bulletin_run.py" in call.args[0]
        ]
        self.assertEqual(
            verify, [[sys.executable, "verify_bulletin_run.py", "--days", "7", "--no-telegram"]]
        )
        self.assertIn("SKIPPED(nothing due)", cur.execute.call_args.args[1][1])


if __name__ == "__main__":
    unittest.main()
