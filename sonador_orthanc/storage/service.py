'''	The storage provider of this process: selection, identity, self-check and status
	(oak-tree/medical-imaging/orthanc-sonador#67).

	The provider is chosen once, at startup. It is checked at startup and every `SelfCheckSeconds`
	against attachments the index holds; a provider that does not find them is inactive. Its state,
	its storage identity and its configured intervals are published in this process's worker
	identity, where the activation rule (S-9) and the other processes read them.

	Provider calls are made on background threads, never inside a request callback, and no database
	transaction is held across one (AR-3).
'''
import threading, logging, datetime

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ..db.deferred import StorageIdentity, PACING_STORAGE_WRITE, PACING_STORAGE_READ
from ..deferred.pacing import DatabasePacer, INTERVAL_STORAGE_WRITE, INTERVAL_STORAGE_READ, effective_interval_ms
from ..deferred.registry import live_processes
from . import selection as storage_selection
from .base import STATE_PRESENT, STATE_ABSENT
from .identity import provider_identity

logger = logging.getLogger(__name__)


CONF_SECTION = 'Storage'
DEFAULTS = {'ThrottleMs': 200, 'ReadThrottleMs': 20, 'RequestTimeoutSeconds': 30, 'SelfCheckSeconds': 300,
	'ReconcileMinimumAgeSeconds': 86400}

REASON_SELF_CHECK = 'self-check-failed'
REASON_NOT_CHECKED = 'not-checked'
SELF_CHECK_ATTACHMENTS = 5
SELF_CHECK_MAX_EXAMINED = 20        # samples examined in one check, replacements included

RECENT_ATTACHMENTS_SQL = text('''
	SELECT a.uuid, a.filetype FROM attachedfiles a JOIN resources r ON r.internalid = a.id
	ORDER BY r.internalid DESC, a.filetype LIMIT :n
''')

ATTACHMENT_INDEXED_SQL = text('SELECT 1 FROM attachedfiles WHERE uuid = :u AND filetype = :t LIMIT 1')


def storage_settings(conf_sonador):
	s = dict(DEFAULTS)
	s.update((conf_sonador or {}).get(CONF_SECTION) or {})
	for k in DEFAULTS:
		s[k] = float(s[k]) if k == 'RequestTimeoutSeconds' else int(s[k])
	return s


class StorageService:
	'''	@param orthanc_conf (dict): the Orthanc configuration
		@param sessionmaker: sessions on the plugin's database (which also holds the Orthanc index)
		@param registry (ProcessRegistry or None): this process's worker identity
		@param loaded_plugins (iterable or None): plugin identifiers from `GET /plugins`
	'''
	def __init__(self, orthanc_conf, sessionmaker, registry=None, loaded_plugins=None, provider=None, pacer=None):
		self.sessionmaker = sessionmaker
		self.registry = registry
		self.settings = storage_settings(orthanc_conf.get('Sonador'))
		self.intervals = {INTERVAL_STORAGE_WRITE: self.settings['ThrottleMs'], INTERVAL_STORAGE_READ: self.settings['ReadThrottleMs']}
		self.pacer = pacer or DatabasePacer(sessionmaker, {PACING_STORAGE_WRITE: self.settings['ThrottleMs'],
			PACING_STORAGE_READ: self.settings['ReadThrottleMs']})

		self.selection = storage_selection.select(orthanc_conf, loaded_plugins=loaded_plugins)
		self.provider = provider
		self.identity = None
		self.identity_fields = None
		self.build_error = None
		if self.provider is None and self.selection.active:
			try:
				self.provider = storage_selection.build_provider(self.selection,
					request_timeout=self.settings['RequestTimeoutSeconds'], pacer=self.pacer)
			except Exception as err:
				# An SDK that is not installed, or a section the SDK rejects
				self.build_error = '%s: %s' % (type(err).__name__, err)
				logger.error('Storage provider could not be created: %s' % self.build_error)
		if self.provider is not None:
			self.identity, self.identity_fields = provider_identity(self.provider)

		self._lock = threading.Lock()
		self._checked = False
		self._check_ok = False
		self._check_reason = REASON_NOT_CHECKED
		self.self_check_at = None
		self.self_check_detail = None
		self._retention = None

	# State

	@property
	def active(self):
		with self._lock:
			return self.provider is not None and self._check_ok

	@property
	def reason(self):
		if not self.selection.active:
			return self.selection.describe_reason()
		if self.provider is None:
			return 'provider-unavailable: %s' % (self.build_error or 'unknown')
		with self._lock:
			return None if self._check_ok else self._check_reason

	def publish(self):
		'''	Write the provider's state into this process's worker identity
		'''
		if self.registry is None:
			return
		self.registry.update(provider_active=self.active, provider_reason=self.reason, storage_identity=self.identity,
			intervals=dict(self.registry.get('intervals') or {}, **self.intervals))

	def register_identity(self):
		if self.identity is None:
			return
		with self.sessionmaker() as session:
			session.execute(pg_insert(StorageIdentity.__table__).values(digest=self.identity, fields=self.identity_fields)
				.on_conflict_do_nothing(index_elements=['digest']))
			session.commit()

	# Self-check (FR-5)

	def self_check(self):
		'''	Up to five recent attachments of the index are each required to be found under the name
			the provider computes. An attachment the store definitively reports absent is looked up
			again in a fresh read of the index: one still indexed fails the check, and one that has left
			(a deletion removed it meanwhile) is replaced by the next recent attachment. An unknown or
			refused answer, or a failed index read, fails the check. At most `SELF_CHECK_MAX_EXAMINED`
			attachments are examined: a check that cannot confirm its samples within that fails. When
			no sample is confirmed, or the index is empty after the samples, one listing request has to
			succeed: a check never passes without the store's answer. No database transaction is held
			across a provider call.
		'''
		if self.provider is None:
			self.publish()
			return False
		ok, detail = True, None
		try:
			ok, detail = self._check_samples()
		except Exception as err:
			ok, detail = False, {'Index': '%s: %s' % (type(err).__name__, err)}

		with self._lock:
			self._checked = True
			self._check_ok = ok
			self._check_reason = None if ok else REASON_SELF_CHECK
			self.self_check_at = datetime.datetime.now(datetime.timezone.utc)
			self.self_check_detail = detail
		if not ok:
			logger.error('Storage provider self-check failed: %s' % detail)
		self.publish()
		return ok

	def _recent(self, count, skip):
		'''	The `count` most recent attachments not in `skip`, read in a session of their own
		'''
		with self.sessionmaker() as session:
			rows = [tuple(r) for r in session.execute(RECENT_ATTACHMENTS_SQL, {'n': count + len(skip)})]
			session.commit()
		return [r for r in rows if r not in skip][:count]

	def _indexed(self, uuid, atype):
		with self.sessionmaker() as session:
			found = session.execute(ATTACHMENT_INDEXED_SQL, {'u': uuid, 't': atype}).first() is not None
			session.commit()
		return found

	def _check_samples(self):
		'''	@returns (ok, detail)
		'''
		examined, confirmed, left = set(), 0, []
		while confirmed < SELF_CHECK_ATTACHMENTS:
			batch = self._recent(SELF_CHECK_ATTACHMENTS - confirmed, examined)
			if not batch:
				break
			for uuid, atype in batch:
				if len(examined) >= SELF_CHECK_MAX_EXAMINED:
					return False, {'Exhausted': len(examined), 'Confirmed': confirmed, 'LeftTheIndex': left}
				examined.add((uuid, atype))
				states = self.provider.stat(self.provider.names(uuid, atype))
				if any(s.state == STATE_PRESENT for s in states):
					confirmed += 1
					continue
				failure = {'Attachment': uuid, 'Type': atype, 'States': [s.json() for s in states]}
				if not states or any(s.state != STATE_ABSENT for s in states):
					return False, failure            # unknown or refused: never confirms
				if self._indexed(uuid, atype):
					return False, failure            # absent and still indexed
				left.append(uuid)                    # removed meanwhile: replaced by the next recent one
		if left:
			logger.info('Storage provider self-check: %d sampled attachments left the index during the check' % len(left))
		# A check passes only with storage confirmation. With no sample confirmed (an empty index, or one
		# that filled after the sampling read), or with the index empty now whatever was confirmed before
		# it emptied, a listing has to succeed
		if not confirmed or not self._recent(1, set()):
			try:
				self.provider.list_page(None, limit=1)
			except Exception as err:
				return False, {'Listing': getattr(err, 'reason', type(err).__name__), 'Confirmed': confirmed, 'LeftTheIndex': left}
		return True, None

	def refresh_retention(self):
		if self.provider is not None:
			self._retention = self.provider.retention()
		return self._retention

	@property
	def retention(self):
		return self._retention or {'Kind': 'unknown', 'Seconds': None, 'Reason': 'not-read'}

	# Binding of accepted work (FR-11)

	def binding(self, session, bound_identity):
		'''	@returns (this_process, any_live): whether this process's provider has the bound identity
			and is active, and whether any process with a current heartbeat reports it active
		'''
		this_process = bool(self.active and self.identity == bound_identity)
		any_live = any(p['provider_active'] and p['storage_identity'] == bound_identity for p in live_processes(session))
		return this_process, any_live

	# Status (FR-9)

	def status(self, session):
		processes = live_processes(session)
		identities = {p['storage_identity'] for p in processes}
		desc = self.provider.describe() if self.provider is not None else {}
		return {
			'Identity': self.identity,
			'Provider': desc.get('Provider'),
			'StoragePlugin': self.selection.storage_plugin,
			'Bucket': desc.get('Bucket'),
			'RootPath': desc.get('RootPath'),
			'Naming': desc.get('Naming'),
			'Active': self.active,
			'Reason': self.reason,
			'SelfCheckAt': self.self_check_at.isoformat() if self.self_check_at else None,
			'SelfCheck': self.self_check_detail,
			'Agreed': bool(processes) and identities == {self.identity} and all(p['provider_active'] for p in processes),
			'Instances': [{'Epoch': p['epoch'], 'Hostname': p['hostname'], 'Identity': p['storage_identity'],
				'Active': p['provider_active'], 'Reason': p['provider_reason'], 'Intervals': p['intervals'],
				'HeartbeatAt': p['heartbeat_at'].isoformat() if p['heartbeat_at'] else None} for p in processes],
			'EffectiveThrottleMs': effective_interval_ms(session, self.settings['ThrottleMs'], INTERVAL_STORAGE_WRITE),
			'EffectiveReadThrottleMs': effective_interval_ms(session, self.settings['ReadThrottleMs'], INTERVAL_STORAGE_READ),
			'IntervalsAgree': len({json_key(p['intervals'], INTERVAL_STORAGE_WRITE) for p in processes}) <= 1
				and len({json_key(p['intervals'], INTERVAL_STORAGE_READ) for p in processes}) <= 1,
			'Retention': self.retention,
		}


def json_key(d, key):
	return (d or {}).get(key)
