'''	The deferred deletion runtime of one Orthanc process: its worker identity and heartbeat, its
	storage provider and self-check, the excluded set, enabling of the guard, and the worker. Started
	when Orthanc has started, stopped when it stops.
'''
import threading, logging, json

from .settings import DeferredSettings
from .registry import ProcessRegistry, HEARTBEAT_SECONDS
from .pacing import INTERVAL_DELETION_STEP

logger = logging.getLogger(__name__)

# The runtime of this process, for the views (None when deferred deletion is not configured)
CURRENT = None


class Loop(threading.Thread):
	'''	Calls `task` every `interval` seconds until `stop` is set. An exception is logged and the loop
		goes on.
	'''
	def __init__(self, name, interval, task, stop, first_delay=0.0):
		super().__init__(name=name, daemon=True)
		self.interval, self.task, self.stop, self.first_delay = interval, task, stop, first_delay

	def run(self):
		if self.first_delay and self.stop.wait(self.first_delay):
			return
		while not self.stop.is_set():
			try:
				self.task()
			except Exception as err:
				logger.error('Deferred deletion: %s failed: %s' % (self.name, err), exc_info=True)
			if self.stop.wait(self.interval() if callable(self.interval) else self.interval):
				return


def loaded_plugins():
	'''	Plugin identifiers, as `GET /plugins` lists them
	'''
	import orthanc
	try:
		return json.loads(orthanc.RestApiGet('/plugins'))
	except Exception as err:
		logger.warning('Deferred deletion: the list of loaded plugins could not be read: %s' % err)
		return None


class DeferredRuntime:
	def __init__(self, orthanc_conf, sessionmaker, plugins=None, hostname=None):
		from ..storage.service import StorageService

		self.orthanc_conf = orthanc_conf
		self.sessionmaker = sessionmaker
		self.settings = DeferredSettings(orthanc_conf.get('Sonador'))
		self.stop_event = threading.Event()
		self.threads = []

		transaction_mode = (orthanc_conf.get('PostgreSQL') or {}).get('TransactionMode', 'ReadCommitted')
		self.registry = ProcessRegistry(sessionmaker, hostname=hostname, enable=self.settings.Enable,
			worker=self.settings.Enable and self.settings.runs_worker, transaction_mode=transaction_mode,
			intervals={INTERVAL_DELETION_STEP: self.settings.ThrottleMs},
			capabilities={'reconcile': self.settings.runs_worker})
		self.storage = StorageService(orthanc_conf, sessionmaker, registry=self.registry,
			loaded_plugins=plugins if plugins is not None else loaded_plugins())

		from .barrier import ExcludedSet
		self.barrier = ExcludedSet(sessionmaker, self.settings.BarrierRefreshSeconds, self.settings.BarrierMaxAgeSeconds)
		self.guard_enabled = False
		self.worker = None
		self.reconcile_worker = None

	def add_loop(self, name, interval, task, first_delay=0.0):
		t = Loop(name, interval, task, self.stop_event, first_delay=first_delay)
		self.threads.append(t)
		return t

	def start(self, register_ingest_filter=None):
		self.storage.register_identity()
		self.storage.publish()
		# The excluded set is loaded before the ingest callback is registered (S-3)
		try:
			self.barrier.load()
		except Exception as err:
			logger.error('Deferred deletion: the excluded set could not be loaded: %s' % err)
		if register_ingest_filter is not None:
			register_ingest_filter(self.barrier)
		self.registry.update(write=False, refusal_active=self.barrier.active)
		self.registry.register()
		if self.settings.Enable:
			self._enable_guard()
		self.add_loop('heartbeat', HEARTBEAT_SECONDS, self._heartbeat, first_delay=HEARTBEAT_SECONDS)
		self.add_loop('storage-self-check', self.storage.settings['SelfCheckSeconds'], self._self_check)
		self.add_loop('excluded-set', self.settings.BarrierRefreshSeconds, self._refresh_barrier, first_delay=self.settings.BarrierRefreshSeconds)
		if self.settings.Enable:
			self.add_loop('guard-enable', 30, self._enable_guard, first_delay=30)
		if self.settings.Enable and self.settings.runs_worker:
			from .worker import Worker
			self.worker = Worker(self)
			self.add_loop('worker', self.worker.interval, self.worker.run_once, first_delay=1)
		if self.settings.runs_worker:
			# Reconciliation does not need deletion jobs to be enabled: it runs on every process that
			# runs the worker (AR-6 of oak-tree/medical-imaging/orthanc-sonador#68)
			from ..storage.reconcile import ReconcileWorker
			self.reconcile_worker = ReconcileWorker(self)
			self.add_loop('reconcile', self.reconcile_worker.interval, self.reconcile_worker.run_once, first_delay=1)
		for t in self.threads:
			t.start()
		logger.warning('Deferred deletion runtime started: enable=%s worker=%s storage=%s' % (
			self.settings.Enable, self.registry.get('worker'), self.storage.selection.storage_plugin or self.storage.reason))

	def _self_check(self):
		self.storage.self_check()
		self.storage.refresh_retention()

	def _heartbeat(self):
		self.registry.update(write=False, refusal_active=self.barrier.active)
		self.registry.heartbeat()

	def _refresh_barrier(self):
		self.barrier.load()
		self.registry.update(write=False, refusal_active=self.barrier.active)

	def _enable_guard(self):
		if not self.guard_enabled:
			from . import guard
			self.guard_enabled = guard.enable(self.sessionmaker)

	def stop(self):
		'''	The loops are asked to stop and given time to finish what they are doing. The worker
			releases its jobs only if it is then quiescent (`Worker.stop`); otherwise they stay owned
			and are taken over with a hold.
		'''
		self.stop_event.set()
		for t in self.threads:
			t.join(timeout=self.settings.StepBudgetMs / 1000.0 * 4 + 5)
		if self.worker is not None:
			self.worker.stop()
		if self.reconcile_worker is not None:
			self.reconcile_worker.stop()
		try:
			self.registry.stop()
		except Exception as err:
			logger.error('Deferred deletion: the process could not be marked stopped: %s' % err)
		if self.storage.provider is not None:
			self.storage.provider.close()


def init_deferred(orthanc_conf, sonador_manager, sessionmaker):
	'''	Start deferred deletion when it is configured. Returns the runtime, or None.
	'''
	global CURRENT
	import orthanc
	settings = DeferredSettings(orthanc_conf.get('Sonador'))
	if not settings.configured:
		return None

	runtime = DeferredRuntime(orthanc_conf, sessionmaker)
	CURRENT = runtime

	from ..storage.web import StorageStatusView, init_reconcile_endpoints
	from .web import init_deletion_endpoints
	from .barrier import make_cstore_filter
	orthanc.RegisterRestCallback('/sonador/storage', StorageStatusView.as_view(
		sonador_manager=sonador_manager, sessionmaker=sessionmaker, storage_service=runtime.storage))
	init_deletion_endpoints(sonador_manager, sessionmaker, enabled=settings.Enable)
	init_reconcile_endpoints(sonador_manager, sessionmaker)

	runtime.start(register_ingest_filter=lambda barrier: orthanc.RegisterIncomingCStoreInstanceFilter(make_cstore_filter(barrier)))
	return runtime
