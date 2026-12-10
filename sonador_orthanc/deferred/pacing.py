'''	Pacing for the whole deployment (contracts S-1 and S-12 of oak-tree/medical-imaging/imaging-development-env#108).

	One row in the plugin's database per kind of grant. A grant locks the row, and is given only
	when the effective interval has passed since the last grant, by the database clock. The
	effective interval is the largest of this process's own value and the values reported by every
	process with a current heartbeat, read in the granting transaction, so that a smaller value on
	one instance cannot raise the rate.

	A grant limits when a request may start. The caller notes its monotonic clock before it asks,
	and does not send if more than one interval has passed by the time it is about to (the check is
	made by `StorageProvider._send` and by the worker).
'''
import time, logging

from sqlalchemy import text

from ..db.deferred import PACING_DELETION_STEP, PACING_STORAGE_WRITE, PACING_STORAGE_READ

logger = logging.getLogger(__name__)


# Interval keys, as each process records them in its worker identity (ms)
INTERVAL_DELETION_STEP = 'DeferredDelete.ThrottleMs'
INTERVAL_STORAGE_WRITE = 'Storage.ThrottleMs'
INTERVAL_STORAGE_READ = 'Storage.ReadThrottleMs'

ROW_INTERVAL_KEYS = {
	PACING_DELETION_STEP: INTERVAL_DELETION_STEP,
	PACING_STORAGE_WRITE: INTERVAL_STORAGE_WRITE,
	PACING_STORAGE_READ: INTERVAL_STORAGE_READ,
}

# A process whose heartbeat is older than this is not counted (S-2, S-9)
HEARTBEAT_CURRENT_SECONDS = 30


EFFECTIVE_INTERVAL_SQL = text('''
	SELECT GREATEST(CAST(:own AS bigint), COALESCE(MAX(CAST(p.intervals ->> :key AS bigint)), 0))
	FROM sonador_deferred_process p
	WHERE p.stopped_at IS NULL AND p.heartbeat_at > now() - make_interval(secs => :current)
''')

LOCK_ROW_SQL = text('''
	SELECT last_grant_at IS NULL OR last_grant_at <= clock_timestamp() - make_interval(secs => :interval_s) AS due,
		GREATEST(0, EXTRACT(EPOCH FROM (last_grant_at + make_interval(secs => :interval_s) - clock_timestamp()))) AS wait
	FROM sonador_deferred_pacing WHERE name = :name FOR UPDATE
''')

# The grant is recorded at the moment it is given, after the row lock is held
GRANT_SQL = text('UPDATE sonador_deferred_pacing SET last_grant_at = clock_timestamp() WHERE name = :name')


def effective_interval_ms(session, own_ms, key):
	return int(session.execute(EFFECTIVE_INTERVAL_SQL, {'own': int(own_ms), 'key': key,
		'current': HEARTBEAT_CURRENT_SECONDS}).scalar() or 0)


def ensure_rows(session):
	for name in ROW_INTERVAL_KEYS:
		session.execute(text('INSERT INTO sonador_deferred_pacing (name) VALUES (:name) ON CONFLICT (name) DO NOTHING'), {'name': name})


_rows_ensured = set()


def ensure_rows_once(session, sessionmaker):
	if sessionmaker not in _rows_ensured:
		ensure_rows(session)
		_rows_ensured.add(sessionmaker)


class DatabasePacer:
	'''	Grants for the requests of one kind, for the whole deployment.

		@param sessionmaker: sessions on the plugin's database
		@param own_ms (dict): this process's configured intervals by row name, in milliseconds
	'''
	def __init__(self, sessionmaker, own_ms, max_wait_seconds=None, sleep=time.sleep):
		self.sessionmaker = sessionmaker
		self.own_ms = dict(own_ms)
		self.max_wait_seconds = max_wait_seconds
		self.sleep = sleep
		self._last_interval = {}

	def interval(self, kind):
		'''	The effective interval in seconds used by the last grant of this kind
		'''
		return self._last_interval.get(self._row(kind), self.own_ms.get(self._row(kind), 0) / 1000.0)

	@staticmethod
	def _row(kind):
		return {'write': PACING_STORAGE_WRITE, 'read': PACING_STORAGE_READ, 'step': PACING_DELETION_STEP}.get(kind, kind)

	def acquire(self, kind):
		'''	Block until a grant of this kind is given. Returns the monotonic time noted immediately
			before the grant statement, which is no later than the grant: a caller that measures the age
			of its grant from it errs on the side of not sending.
		'''
		row = self._row(kind)
		key = ROW_INTERVAL_KEYS[row]
		started = time.monotonic()
		while True:
			with self.sessionmaker() as session:
				interval_ms = effective_interval_ms(session, self.own_ms.get(row, 0), key)
				self._last_interval[row] = interval_ms / 1000.0
				if interval_ms <= 0:
					session.commit()
					return time.monotonic()
				ensure_rows_once(session, self.sessionmaker)
				# The row lock orders concurrent grants; `due` and `wait` are read after the lock is held
				locked = session.execute(LOCK_ROW_SQL, {'name': row, 'interval_s': interval_ms / 1000.0}).first()
				if locked is None:
					ensure_rows(session)
					locked = session.execute(LOCK_ROW_SQL, {'name': row, 'interval_s': interval_ms / 1000.0}).first()
				due, wait = locked
				if due:
					granted = time.monotonic()
					session.execute(GRANT_SQL, {'name': row})
					session.commit()
					return granted
				session.commit()
				wait = float(wait or 0)
			if self.max_wait_seconds is not None and time.monotonic() - started > self.max_wait_seconds:
				raise TimeoutError('No %s grant within %.1f s' % (row, self.max_wait_seconds))
			self.sleep(min(max(wait, 0.005), interval_ms / 1000.0))
