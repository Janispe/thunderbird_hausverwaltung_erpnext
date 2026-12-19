"""Transactional wakeups for the site-wide archive check."""

import logging
import time
from contextlib import contextmanager
from uuid import uuid4

import frappe
from frappe.utils.background_jobs import create_job_id, get_queue
from rq import get_current_job

METHOD = f"{__package__}.problems.check_archive_problems"
REQUEST = "Mail Archive Check Request"
PREFIX = "mail-archive-check-"
ATTEMPTS = 3
LOCK_TIMEOUT = 30


@contextmanager
def _connection():
	"""Keep job commits, snapshots and callbacks separate from the caller."""
	previous = frappe.local.db
	frappe.connect(set_admin_as_user=False)
	try:
		yield
	finally:
		connection = frappe.local.db
		frappe.local.db = previous
		connection.close()


@contextmanager
def _lock(purpose):
	# MariaDB connection locks survive transaction boundaries and die with the connection.
	key = f"{frappe.conf.db_name}:archive:{purpose}"
	if frappe.db.sql("select get_lock(%s, %s)", (key, LOCK_TIMEOUT))[0][0] != 1:
		raise TimeoutError(f"Archive check {purpose} lock unavailable")
	try:
		yield
	finally:
		frappe.db.sql("select release_lock(%s)", key)


def request_check():
	"""Events and the daily sweep wake the same worker, including any orphaned requests."""
	db = frappe.local.db
	token = getattr(db, "_archive_request", None)
	if not token:
		token = db._archive_request = uuid4().hex

		def clear():
			db._archive_request = None

		db.before_commit.add(clear)
		db.after_rollback.add(clear)
		db.after_commit.add(lambda: _dispatch_after_commit(token))

	# Savepoint rollback undoes SQL but leaves Frappe callbacks registered.
	db.sql(
		"insert into `tabMail Archive Check Request` (name) values (%s) "
		"on duplicate key update name = values(name)",
		token,
	)


def _dispatch_after_commit(token=None):
	# SQL has already committed. Let unrelated callbacks run even if a queue
	# or database connection fails. Only the worker acknowledges requests.
	try:
		_dispatch(token)
	except Exception:
		# Use the process log, never a database write in the caller's new transaction.
		logging.getLogger(__name__).exception("Archive check dispatch failed. Pending requests retained")


def _dispatch(token):
	with _connection(), _lock("dispatch"):
		if not frappe.db.exists(REQUEST, token if token is not None else {}):
			return
		# Only an item still waiting in the actual queue covers this commit.
		# A popped job may already have taken its snapshot. Never reuse its ID.
		queue = get_queue("short")
		prefix = create_job_id(PREFIX)
		for job_id in queue.get_job_ids():
			if job_id.startswith(prefix):
				job = queue.fetch_job(job_id)
				if job and job.get_status() == "queued":
					return
		frappe.enqueue(METHOD, queue="short", job_id=PREFIX + uuid4().hex, archive_request=True)


def standalone(archive_request):
	job = get_current_job()
	if not job or job.kwargs.get("method") != METHOD or job.kwargs.get("site") != frappe.local.site:
		return False
	if archive_request:
		return job.id.startswith(create_job_id(PREFIX))
	# Existing queued jobs used the public no-argument method.
	return job.id == create_job_id(f"mail-archive-problems::{frappe.local.site}")


def is_conflict(exc):
	if isinstance(exc, frappe.UniqueValidationError) and exc.args[:1] == ("Hausverwaltung Problem",):
		cause = exc.args[-1]
		return (
			isinstance(cause, Exception)
			and cause.args[:1] == (1062,)
			and str(cause.args[-1]).endswith("'problem_schluessel'")
		)
	if isinstance(exc, (frappe.QueryDeadlockError, frappe.QueryTimeoutError)):
		exc = exc.__cause__
	elif not isinstance(exc, (frappe.db.OperationalError, frappe.db.InternalError)):
		return False
	return bool(exc and exc.args and exc.args[0] in (1020, 1205, 1213))


def run_check(check, *, requested):
	with _connection(), _lock("run"):
		# A retry recomputes findings, but never expands this job's acknowledgement set.
		tokens = None
		for attempt in range(ATTEMPTS):
			try:
				if tokens is None:
					tokens = frappe.get_all(REQUEST, pluck="name", order_by=None, limit_page_length=0)
				if requested and not tokens:
					return {"status": "coalesced", "detected": 0}
				result = check()
				if tokens and result["status"] == "ok":
					frappe.db.delete(REQUEST, {"name": ["in", tokens]})
			except Exception as exc:
				frappe.db.rollback()
				if not is_conflict(exc):
					raise
				if attempt + 1 == ATTEMPTS:
					# Do not multiply this budget by Frappe's whole-job retries.
					raise RuntimeError("Archive check conflict retry limit reached") from exc
				time.sleep(0.05 * (attempt + 1))
			else:
				# Never retry an ambiguous commit or an after-commit failure.
				frappe.db.commit()
				break

	# A later job may have timed out waiting for our lock. Only after releasing
	# it can we safely wake a replacement without racing the same timeout.
	if result["status"] == "ok":
		_dispatch_after_commit()
	return result
