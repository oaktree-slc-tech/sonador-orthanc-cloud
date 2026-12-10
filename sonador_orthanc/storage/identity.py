'''	Storage identity (FR-10 of oak-tree/medical-imaging/orthanc-sonador#67, contract S-12).

	The identity is computed from the provider's effective configuration: the storage plugin, the
	endpoint the store is reached at (or the region or account where no endpoint is named), the bucket
	or container, the root path, and every option that changes object names. It holds no secret. The
	fields are written in one canonical form, and the digest of that form is the `Identity` that a
	deletion job and a reconciliation run are bound to.
'''
import hashlib, json


IDENTITY_VERSION = 1


def canonical(fields):
	'''	One canonical text for the identity fields: sorted keys, no whitespace, UTF-8.
	'''
	return json.dumps({'Version': IDENTITY_VERSION, 'Fields': fields}, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def digest(fields):
	return hashlib.sha256(canonical(fields).encode('utf-8')).hexdigest()


def provider_identity(provider):
	'''	@returns (digest, fields)
	'''
	fields = provider.identity_fields()
	return digest(fields), fields
