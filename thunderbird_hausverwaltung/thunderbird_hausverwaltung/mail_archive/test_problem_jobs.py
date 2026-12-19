"""Concurrency tests for a disposable site with no external accounts."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import frappe
from frappe.utils import background_jobs
from rq import Queue

from thunderbird_hausverwaltung import hooks

from . import problem_jobs as jobs
from . import problems

PROBLEM = "Hausverwaltung Problem"
SOURCE = "Synthetic archive check"
FINDING = {"key": "missing", "title": "Synthetic missing mailbox", "severity": "Warnung"}


def sync(findings):
	return {"status": "ok", **problems.sync_detected_problems(SOURCE, findings)}


class TestProblemJobs(TestCase):
	def setUp(self):
		if not frappe.conf.get("hv_disposable_test_site") or not frappe.conf.get("allow_tests"):
			self.skipTest("Requires a disposable test site")
		connection = jobs._connection()
		connection.__enter__()
		self.addCleanup(connection.__exit__, None, None, None)
		self.queue = Queue(uuid4().hex, connection=background_jobs.get_redis_conn())
		self.addCleanup(self.queue.empty)
		for module in (jobs, background_jobs):
			guard = patch.object(module, "get_queue", return_value=self.queue)
			guard.start()
			self.addCleanup(guard.stop)
		self.cleanup_rows()
		self.addCleanup(self.cleanup_rows)

	def cleanup_rows(self):
		frappe.db.rollback()
		frappe.db.delete(jobs.REQUEST)
		frappe.db.delete(PROBLEM, {"quelle": SOURCE})
		frappe.db.commit()

	def run_next(self, check):
		job = self.queue.get_jobs()[0]
		self.queue.remove(job)
		self.assertEqual(job.kwargs["method"], jobs.METHOD)
		self.assertEqual(job.kwargs["user"], frappe.session.user)
		with patch.object(jobs, "get_current_job", return_value=job), patch.object(
			problems, "_check_once", side_effect=check
		):
			return problems.check_archive_problems(**job.kwargs["kwargs"])

	def test_burst_and_savepoint(self):
		hook = problems.enqueue_archive_problem_check
		hook()
		frappe.db.rollback()
		frappe.db.savepoint("discard")
		hook()
		frappe.db.rollback(save_point="discard")
		frappe.db.commit()
		self.assertEqual(self.queue.count, 0)
		frappe.db.savepoint("retry")
		hook()
		frappe.db.rollback(save_point="retry")
		for _ in range(10):
			hook()
		self.assertEqual(frappe.db.count(jobs.REQUEST), 1)
		self.assertEqual(self.queue.count, 0)
		frappe.db.commit()
		hook()
		frappe.db.commit()
		self.assertEqual(self.queue.count, 1)
		self.assertEqual(frappe.db.count(jobs.REQUEST), 2)
		self.run_next(lambda: sync([FINDING]))
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(jobs.REQUEST), 0)

	def daily(self):
		self.assertEqual(hooks.scheduler_events["daily"], [f"{jobs.__name__}.request_check"])
		frappe.get_attr(hooks.scheduler_events["daily"][0])()

	def test_daily_without_backlog(self):
		self.daily()
		self.assertEqual(self.queue.count, 0)
		frappe.db.commit()
		self.assertEqual(self.queue.count, 1)
		self.assertEqual(self.run_next(lambda: sync([FINDING]))["created"], 1)
		self.assertEqual(frappe.db.count(jobs.REQUEST), 0)

	def test_daily_during_event_job(self):
		def event():
			with jobs._connection():
				self.daily()
				frappe.db.commit()
			return sync([FINDING])

		problems.enqueue_archive_problem_check()
		frappe.db.commit()
		self.run_next(event)
		self.assertEqual(frappe.db.count(jobs.REQUEST), 1)
		self.assertEqual(self.queue.count, 1)
		self.assertEqual(self.run_next(lambda: sync([]))["resolved"], 1)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(jobs.REQUEST), 0)

	def test_follow_up_and_recovery(self):
		def change():
			with jobs._connection():
				jobs.request_check()
				frappe.db.commit()
			return sync([FINDING])

		jobs.request_check()
		frappe.db.commit()
		self.run_next(change)
		self.assertEqual(self.queue.count, 1)
		self.assertEqual(frappe.db.count(jobs.REQUEST), 1)
		self.queue.empty()
		self.daily()
		frappe.db.commit()
		self.assertEqual(self.queue.count, 1)
		self.assertEqual(self.run_next(lambda: sync([]))["resolved"], 1)
		self.assertEqual(self.queue.count, 0)
		self.assertEqual(frappe.db.count(jobs.REQUEST), 0)
		self.assertEqual(frappe.db.get_value(PROBLEM, {"quelle": SOURCE}, "status"), "Behoben")

	def test_parallel_start(self):
		start = Barrier(2, timeout=15)
		site = frappe.local.site

		def worker():
			frappe.init(site)
			try:
				frappe.connect()
				jobs.request_check()
				start.wait()
				frappe.db.commit()
				start.wait()
				return jobs.run_check(lambda: sync([FINDING]), requested=True)["status"]
			finally:
				frappe.destroy()

		with ThreadPoolExecutor(max_workers=2) as pool:
			results = list(pool.map(lambda _: worker(), range(2)))
		self.assertCountEqual(results, ["ok", "coalesced"])
		self.assertEqual(self.queue.count, 1)
		self.assertEqual(frappe.db.count(PROBLEM, {"quelle": SOURCE}), 1)

	def test_lock_timeout_recomputes_and_preserves_acceptance(self):
		sync([FINDING])
		frappe.db.commit()
		name = frappe.db.get_value(PROBLEM, {"quelle": SOURCE})
		writer = frappe.local.db
		writer.set_value(PROBLEM, name, "status", "Akzeptiert")
		reads = []

		def check():
			self.assertIsNot(writer, frappe.local.db)
			frappe.db.sql("set session innodb_lock_wait_timeout = 1")
			reads.append(frappe.db.get_value(PROBLEM, name, "status"))
			try:
				return sync([FINDING])
			except frappe.QueryTimeoutError as exc:
				self.assertEqual(exc.__cause__.args[0], 1205)
				raise

		with patch.object(jobs, "time") as clock:
			clock.sleep.side_effect = lambda _: writer.commit()
			jobs.run_check(check, requested=False)
		self.assertEqual(reads, ["Offen", "Akzeptiert"])
		self.assertEqual(frappe.db.get_value(PROBLEM, name, "status"), "Akzeptiert")
		frappe.db.set_value(PROBLEM, name, "status", "Offen")
		self.assertEqual(sync([])["resolved"], 1)
		self.assertEqual(sync([FINDING])["reopened"], 1)
		self.assertEqual(frappe.db.count(PROBLEM, {"quelle": SOURCE}), 1)

	def test_exhaustion_and_unrelated_failure(self):
		jobs.request_check()
		frappe.db.commit()
		for code in (1020, 1205, 1213):
			check = Mock(side_effect=frappe.db.OperationalError(code, "conflict"))
			with patch.object(jobs, "time"), self.assertRaises(RuntimeError) as error:
				jobs.run_check(check, requested=True)
			self.assertEqual(error.exception.__cause__.args[0], code)
			self.assertEqual(check.call_count, 3)
			self.assertEqual(frappe.db.count(jobs.REQUEST), 1)
		check = Mock(side_effect=ValueError("1020"))
		with self.assertRaises(ValueError):
			jobs.run_check(check, requested=True)
		check.assert_called_once()

	def test_legacy_job_and_shared_calls(self):
		job = Mock(id=jobs.create_job_id(f"mail-archive-problems::{frappe.local.site}"))
		job.kwargs = {"site": frappe.local.site, "method": jobs.METHOD}
		with patch.object(jobs, "get_current_job", return_value=job), patch.object(
			problems, "_check_once", return_value={"status": "ok"}
		) as check:
			frappe.db.savepoint("caller")
			jobs.request_check()
			problems.check_archive_problems()
			job.kwargs["method"] = "scheduler"
			check.side_effect = frappe.db.OperationalError(1020, "conflict")
			with self.assertRaises(frappe.db.OperationalError):
				problems.check_archive_problems()
			self.assertEqual(check.call_count, 2)
			self.assertEqual(frappe.db.count(jobs.REQUEST), 1)
			frappe.db.rollback(save_point="caller")
			self.assertEqual(frappe.db.count(jobs.REQUEST), 0)

	def test_concurrent_insert(self):
		reads = []
		get_all = frappe.get_all

		def insert_after_lookup(doctype, *args, **kwargs):
			rows = get_all(doctype, *args, **kwargs)
			if doctype == PROBLEM and "problem_schluessel" in kwargs.get("filters", {}):
				reads.append(len(rows))
				if len(reads) == 1:
					with jobs._connection():
						sync([FINDING])
						frappe.db.commit()
			return rows

		with patch.object(frappe, "get_all", side_effect=insert_after_lookup):
			result = jobs.run_check(lambda: sync([FINDING]), requested=False)
		self.assertEqual(reads, [0, 0, 1])
		self.assertEqual(result["updated"], 1)
		self.assertEqual(frappe.db.count(PROBLEM, {"quelle": SOURCE}), 1)

	def assert_dispatch_recovery(self, failure, error):
		jobs.request_check()
		later = Mock()
		frappe.db.after_commit.add(later)
		with failure, self.assertLogs(jobs.__name__, level="ERROR") as logs:
			frappe.db.commit()
		later.assert_called_once_with()
		self.assertIsInstance(logs.records[0].exc_info[1], error)
		self.assertEqual(self.queue.count, 0)
		with jobs._connection():
			self.assertEqual(frappe.db.count(jobs.REQUEST), 1)
		self.daily()
		frappe.db.commit()
		self.daily()
		frappe.db.commit()
		self.assertEqual(self.queue.count, 1)
		self.run_next(lambda: sync([FINDING]))
		self.assertEqual(frappe.db.count(jobs.REQUEST), 0)

	def test_queue_outage_preserves_commit(self):
		failure = patch.object(frappe, "enqueue", side_effect=ConnectionError)
		self.assert_dispatch_recovery(failure, ConnectionError)

	def test_database_outage_preserves_commit(self):
		failure = patch.object(frappe, "connect", side_effect=ConnectionError)
		self.assert_dispatch_recovery(failure, ConnectionError)

	def test_dispatch_lock_timeout_preserves_commit(self):
		# Advisory locks remain held across commit on the caller's connection.
		key = f"{frappe.conf.db_name}:archive:dispatch"
		self.assertEqual(frappe.db.sql("select get_lock(%s, 0)", key)[0][0], 1)
		later = Mock(side_effect=lambda: frappe.db.sql("select release_lock(%s)", key))
		jobs.request_check()
		frappe.db.after_commit.add(later)
		with patch.object(jobs, "LOCK_TIMEOUT", 0), self.assertLogs(jobs.__name__, level="ERROR") as logs:
			frappe.db.commit()
		later.assert_called_once_with()
		self.assertIsInstance(logs.records[0].exc_info[1], TimeoutError)
		self.assertEqual(frappe.db.count(jobs.REQUEST), 1)
		self.assertEqual(self.queue.count, 0)
		self.daily()
		frappe.db.commit()
		self.daily()
		frappe.db.commit()
		self.assertEqual(self.queue.count, 1)

	def test_recovery_failure_does_not_commit_other_callbacks(self):
		frappe.db.after_commit.add(lambda: sync([FINDING]))
		self.daily()
		later = Mock()
		frappe.db.after_commit.add(later)
		with patch.object(jobs, "get_queue", side_effect=ConnectionError), self.assertLogs(jobs.__name__):
			frappe.db.commit()
		later.assert_called_once_with()
		self.assertEqual(frappe.db.count(PROBLEM, {"quelle": SOURCE}), 1)
		with jobs._connection():
			self.assertEqual(frappe.db.count(PROBLEM, {"quelle": SOURCE}), 0)
			self.assertEqual(frappe.db.count(jobs.REQUEST), 1)

	def test_failed_check_retains_request(self):
		jobs.request_check()
		frappe.db.commit()

		def fail():
			sync([FINDING])
			raise ValueError("unrelated failure")

		with self.assertRaises(ValueError):
			self.run_next(fail)
		self.assertEqual(frappe.db.count(jobs.REQUEST), 1)
		self.assertEqual(frappe.db.count(PROBLEM, {"quelle": SOURCE}), 0)
		self.assertEqual(self.queue.count, 0)

	def test_unique_errors_are_scoped(self):
		from pymysql import IntegrityError

		for doctype, field in ((PROBLEM, "other"), ("Other", "problem_schluessel")):
			error = frappe.UniqueValidationError(doctype, "test", IntegrityError(1062, f"key '{field}'"))
			self.assertFalse(jobs.is_conflict(error))

	def test_sync_conflict_keeps_caller_work(self):
		from . import sync as account_sync

		account = Mock(initial_sync_completed=False, tag_sync_completed=True)
		provider = Mock()
		frappe.db.savepoint("outside")
		sync([FINDING])

		def partial_check():
			frappe.db.delete(PROBLEM, {"quelle": SOURCE})
			raise frappe.db.OperationalError(1020, "conflict")

		with (
			patch.object(frappe, "get_doc", return_value=account),
			patch.object(frappe, "log_error") as log,
			patch.object(account_sync, "get_provider", return_value=provider),
			patch.object(account_sync, "sync_folder_records", return_value={"folders": []}),
			patch.object(account_sync, "build_tag_context"),
			patch.object(account_sync, "_initial_sync", return_value=(0, [], True, "")) as initial,
			patch.object(problems, "_check_once", side_effect=partial_check),
		):
			account_sync.sync_account("synthetic")
		provider.list_mailboxes.assert_called_once()
		initial.assert_called_once()
		log.assert_called_once()
		self.assertEqual(frappe.db.count(PROBLEM, {"quelle": SOURCE}), 1)
		self.assertEqual(frappe.db.count(jobs.REQUEST), 1)
		frappe.db.rollback(save_point="outside")
		self.assertEqual(frappe.db.count(PROBLEM, {"quelle": SOURCE}), 0)
		self.assertEqual(frappe.db.count(jobs.REQUEST), 0)

	def test_recompute_full_archive_after_change(self):
		original = problems.sync_detected_problems
		observed = []

		def collect(source, findings):
			self.assertEqual(source, problems.PROBLEM_SOURCE)
			missing = [row for row in findings if row["key"] == "source-account:ionos-missing"]
			observed.append(len(missing))
			if len(observed) == 1:
				with jobs._connection():
					jobs.request_check()
					frappe.db.commit()
			return original(SOURCE, missing)

		exists = type(frappe.local.db).exists

		def enabled(db, doctype, *args, **kwargs):
			if doctype == "Mail Filing Source Account":
				return bool(observed)
			return exists(db, doctype, *args, **kwargs)

		jobs.request_check()
		frappe.db.commit()
		check = problems._check_once
		with patch.object(problems, "sync_detected_problems", side_effect=collect), patch.object(
			type(frappe.local.db), "exists", enabled
		):
			self.assertEqual(self.run_next(check)["created"], 1)
			self.assertEqual(self.run_next(check)["resolved"], 1)
		self.assertEqual(observed, [1, 0])
		self.assertEqual(frappe.db.count(PROBLEM, {"quelle": SOURCE}), 1)

	def test_retry_only_acknowledges_original_requests(self):
		def change():
			with jobs._connection():
				jobs.request_check()
				frappe.db.commit()
			raise frappe.db.OperationalError(1020, "conflict")

		jobs.request_check()
		frappe.db.commit()
		attempts = iter([change, lambda: sync([FINDING])])
		self.run_next(lambda: next(attempts)())
		self.assertEqual(frappe.db.count(jobs.REQUEST), 1)
		self.assertEqual(self.queue.count, 1)
		self.run_next(lambda: sync([]))
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(jobs.REQUEST), 0)

	def test_connection_preserves_user(self):
		user = frappe.session.user
		try:
			frappe.set_user("Guest")
			with jobs._connection():
				self.assertEqual(frappe.session.user, "Guest")
			self.assertEqual(frappe.session.user, "Guest")
		finally:
			frappe.set_user(user)

	def test_follow_up_survives_run_lock_timeout(self):
		def first_check():
			owner = frappe.db.sql("select connection_id()")[0][0]
			with jobs._connection():
				key = f"{frappe.conf.db_name}:archive:run"
				writer, holder = frappe.db.sql("select connection_id(), is_used_lock(%s)", key)[0]
				self.assertNotEqual(writer, owner)
				self.assertEqual(holder, owner)
				jobs.request_check()
				frappe.db.commit()
				later.extend(set(frappe.get_all(jobs.REQUEST, pluck="name")) - initial)
			self.assertEqual(len(later), 1)
			self.assertEqual(self.queue.count, 1)
			with self.assertRaisesRegex(TimeoutError, "run lock unavailable"):
				self.run_next(lambda: self.fail("contending job reached the check"))
			self.assertEqual(self.queue.count, 0)
			return sync([FINDING])

		jobs.request_check()
		frappe.db.commit()
		initial = set(frappe.get_all(jobs.REQUEST, pluck="name"))
		later = []
		with patch.object(jobs, "LOCK_TIMEOUT", 0):
			self.assertEqual(self.run_next(first_check)["created"], 1)
			frappe.db.rollback()
			self.assertEqual(frappe.get_all(jobs.REQUEST, pluck="name"), later)
			self.assertEqual(self.queue.count, 1)
			self.assertEqual(self.run_next(lambda: sync([]))["resolved"], 1)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(jobs.REQUEST), 0)
		self.assertEqual(self.queue.count, 0)
		self.assertEqual(frappe.db.get_value(PROBLEM, {"quelle": SOURCE}, "status"), "Behoben")

	def test_incomplete_check_does_not_schedule_itself(self):
		jobs.request_check()
		frappe.db.commit()
		result = self.run_next(lambda: {"status": "incomplete", "detected": 0})
		self.assertEqual(result["status"], "incomplete")
		self.assertEqual(frappe.db.count(jobs.REQUEST), 1)
		self.assertEqual(self.queue.count, 0)
