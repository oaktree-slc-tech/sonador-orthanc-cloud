'''	Worker identity of each Orthanc process (contracts S-2 and S-9 of oak-tree/medical-imaging/imaging-development-env#108).

	Every process registers a random epoch at startup with its hostname, its version and what it
	runs, and renews a heartbeat. The activation rule reads the processes whose heartbeat is current;
	a process that never registers, or whose heartbeat has lapsed while it still serves, is not seen
	by it, and the database guard covers what such a process passes on.
'''
import socket, threading, uuid, logging

from sqlalchemy import text

from ..apisettings import VERSION
from ..db.deferred import DeferredProcess
from .pacing import HEARTBEAT_CURRENT_SECONDS

logger = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 10

LIVE_PROCESSES_SQL = text('''
	SELECT epoch, hostname, version, enable, worker, refusal_active, provider_active, provider_reason,
		storage_identity, transaction_mode, intervals, capabilities, heartbeat_at
	FROM sonador_deferred_process
	WHERE stopped_at IS NULL AND heartbeat_at > now() - make_interval(secs => :current)
	ORDER BY hostname, epoch
''')


def live_processes(session):
	'''	Processes with a current heartbeat, as dictionaries
	'''
	return [dict(r._mapping) for r in session.execute(LIVE_PROCESSES_SQL, {'current': HEARTBEAT_CURRENT_SECONDS})]


class ProcessRegistry:
	'''	This process's row in `sonador_deferred_process`. Fields are kept in memory and written with
		each heartbeat, so a change is seen by other processes within one heartbeat.
	'''
	FIELDS = ('enable', 'worker', 'refusal_active', 'provider_active', 'provider_reason', 'storage_identity',
		'transaction_mode', 'intervals', 'capabilities')

	def __init__(self, sessionmaker, hostname=None, version=VERSION, epoch=None, **fields):
		self.sessionmaker = sessionmaker
		self.epoch = epoch or str(uuid.uuid4())
		self.hostname = hostname or socket.gethostname()
		self.version = version
		self._fields = {'enable': False, 'worker': False, 'refusal_active': False, 'provider_active': False,
			'provider_reason': None, 'storage_identity': None, 'transaction_mode': None, 'intervals': {}, 'capabilities': {}}
		self._fields.update(fields)
		self._lock = threading.Lock()
		self.registered = False

	def get(self, name):
		with self._lock:
			return self._fields.get(name)

	def update(self, write=True, **fields):
		unknown = set(fields) - set(self.FIELDS)
		if unknown:
			raise ValueError('Unknown registry fields: %s' % ', '.join(sorted(unknown)))
		with self._lock:
			self._fields.update(fields)
		if write and self.registered:
			self.heartbeat()

	def register(self):
		with self._lock:
			fields = dict(self._fields)
		with self.sessionmaker() as session:
			session.add(DeferredProcess(epoch=self.epoch, hostname=self.hostname, version=self.version, **fields))
			session.commit()
		self.registered = True
		logger.info('Deferred deletion: registered process epoch=%s hostname=%s' % (self.epoch, self.hostname))

	def heartbeat(self):
		'''	Renew the heartbeat and write the current fields, by the database clock
		'''
		with self._lock:
			fields = dict(self._fields)
		with self.sessionmaker() as session:
			n = session.query(DeferredProcess).filter(DeferredProcess.epoch == self.epoch).update(
				dict(fields, heartbeat_at=text('now()')), synchronize_session=False)
			session.commit()
		if not n:
			# The row is gone (a restored database, for instance): register again under the same epoch
			self.registered = False
			self.register()

	def stop(self):
		'''	A clean stop: other processes stop counting this one at once
		'''
		if not self.registered:
			return
		with self.sessionmaker() as session:
			session.query(DeferredProcess).filter(DeferredProcess.epoch == self.epoch).update(
				{'stopped_at': text('now()')}, synchronize_session=False)
			session.commit()
		self.registered = False
