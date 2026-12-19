"""Concurrency tests for a disposable site with no external accounts."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import frappe
from frappe.utils import background_jobs
from rq import Queue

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
		jobs.recover_requests()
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

	def test_queue_outage_and_failed_check(self):
		jobs.request_check()
		with patch.object(frappe, "enqueue", side_effect=ConnectionError), self.assertRaises(ConnectionError):
			frappe.db.commit()
		self.assertEqual(frappe.db.count(jobs.REQUEST), 1)
		jobs.recover_requests()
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
			self.assertFalse(jobs._conflict(error))
