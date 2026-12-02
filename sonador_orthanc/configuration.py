'''	Declared server configuration keys and their accessor (oak-tree/medical-imaging/orthanc-sonador#65).

	Each key is declared here with its type, its default and its limits; a key with no row reads as
	its default. A value is read from the database when it is used, so a change made through one
	instance is seen by every instance on its next read. A reader that cannot reach the database gets
	an error, not the default (AR-3): the caller decides what an unreadable value means. Other code
	reads a setting through `read_value()` and never reads the table itself (AR-4).
'''
from sqlalchemy import text

from .db.configuration import ServerConfiguration


class ConfigurationKey:
	def __init__(self, key, kind, default, minimum=None, maximum=None, description=None):
		self.key, self.kind, self.default, self.minimum, self.maximum, self.description = \
			key, kind, default, minimum, maximum, description

	def validate(self, value):
		'''	@returns the value to store
			@raises ValueError with a message that names the type and the limits
		'''
		if self.kind is int:
			if isinstance(value, bool) or not isinstance(value, int):
				raise ValueError('%s takes an integer%s.' % (self.key, self.limits_text()))
		if self.minimum is not None and value < self.minimum or self.maximum is not None and value > self.maximum:
			raise ValueError('%s is out of range%s.' % (self.key, self.limits_text()))
		return value

	def limits_text(self):
		parts = []
		if self.minimum is not None:
			parts.append('at least %s' % self.minimum)
		if self.maximum is not None:
			parts.append('at most %s' % self.maximum)
		return (': ' + ' and '.join(parts)) if parts else ''


TAKEOVER_HOLD_RELEASE_SECONDS = 'DeferredDelete.TakeoverHoldReleaseSeconds'

DECLARED = {k.key: k for k in (
	ConfigurationKey(TAKEOVER_HOLD_RELEASE_SECONDS, int, 86400, minimum=3600,
		description='Time after which a takeover hold whose former worker never returns is released'),
)}


class UnknownKey(KeyError):
	pass


def declared(key):
	try:
		return DECLARED[key]
	except KeyError:
		raise UnknownKey(key)


def describe(row, decl):
	return {
		'Key': decl.key,
		'Value': row.value if row is not None else decl.default,
		'Default': decl.default,
		'Minimum': decl.minimum,
		'Maximum': decl.maximum,
		'IsSet': row is not None,
		'UpdatedAt': row.updated_at.isoformat() if row is not None and row.updated_at else None,
		'UpdatedBy': row.updated_by if row is not None else None,
	}


def read_value(session, key):
	'''	The value of a declared key, or its default when it has no row. A database error is raised
		to the caller.
	'''
	decl = declared(key)
	row = session.get(ServerConfiguration, key)
	return row.value if row is not None else decl.default


def describe_key(session, key):
	decl = declared(key)
	return describe(session.get(ServerConfiguration, key), decl)


def describe_all(session):
	rows = {r.key: r for r in session.query(ServerConfiguration).filter(ServerConfiguration.key.in_(list(DECLARED)))}
	return [describe(rows.get(k), d) for k, d in sorted(DECLARED.items())]


def set_value(session, key, value, updated_by=None):
	decl = declared(key)
	value = decl.validate(value)
	session.execute(text('''
		INSERT INTO sonador_server_configuration (key, value, updated_at, updated_by)
		VALUES (:key, CAST(:value AS jsonb), now(), :by)
		ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now(), updated_by = EXCLUDED.updated_by
	'''), {'key': key, 'value': __import__('json').dumps(value), 'by': updated_by})
	session.flush()
	session.expire_all()
	return describe_key(session, key)


def reset_value(session, key):
	declared(key)
	session.query(ServerConfiguration).filter(ServerConfiguration.key == key).delete(synchronize_session=False)
	session.flush()
	session.expire_all()
	return describe_key(session, key)
