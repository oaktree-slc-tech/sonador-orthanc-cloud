'''	Object naming rules of the supported storage plugins.

	A storage plugin decides the name under which it writes an attachment. A provider computes the
	same names from the attachment UUID and type, and reads an object name back into the attachment
	it stands for. Naming is kept apart from the backends: the two rules below are used with the
	S3, Azure Blob Storage and Google Cloud Storage backends alike.
'''
import re


# Orthanc attachment types (`OrthancPluginContentType`)
ATTACHMENT_DICOM = 1
ATTACHMENT_DICOM_AS_JSON = 2
ATTACHMENT_DICOM_UNTIL_PIXEL_DATA = 3

UUID_PATTERN = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
UUID_REGEX = re.compile(r'^%s$' % UUID_PATTERN)

STRUCTURE_FLAT = 'flat'
STRUCTURE_LEGACY = 'legacy'


class ParsedName:
	'''	What an object name stands for. `uuid` is None for a foreign name. `attachment_type` is None
		when the name does not encode the type (oak-tree/medical-imaging/orthanc-s3).
	'''
	__slots__ = ('uuid', 'attachment_type')

	def __init__(self, uuid=None, attachment_type=None):
		self.uuid = uuid
		self.attachment_type = attachment_type

	@property
	def foreign(self):
		return self.uuid is None

	def __eq__(self, other):
		return isinstance(other, ParsedName) and (self.uuid, self.attachment_type) == (other.uuid, other.attachment_type)

	def __repr__(self):
		return 'ParsedName(%r, %r)' % (self.uuid, self.attachment_type)


FOREIGN = ParsedName()


def join_root(root, name):
	'''	Join a root path and a name as `boost::filesystem::path::operator/=` does in the storage
		plugins: an empty root adds nothing, and a separator is added only when the root does not
		end with one. The plugins refuse a root that starts with a separator.
	'''
	if not root:
		return name
	return root + name if root.endswith('/') else root + '/' + name


class BareUuidNaming:
	'''	oak-tree/medical-imaging/orthanc-s3: the object name is the attachment UUID, with no prefix
		and no extension (`GetPathStorage()` in `src/Plugin.cpp`).
	'''
	rule = 'uuid'

	def describe(self):
		return {'Rule': self.rule}

	def names(self, uuid, attachment_type):
		return [uuid]

	def parse(self, name):
		return ParsedName(name, None) if UUID_REGEX.match(name or '') else FOREIGN

	@property
	def list_prefix(self):
		return ''


class OrthancTeamNaming:
	'''	Orthanc Team object storage plugins: `BaseStorage::GetPath()` (`Common/BaseStorage.cpp`,
		identical at releases 2.5.3, 2.5.4 and 2.5.5 of https://github.com/orthanc-mirrors/orthanc-object-storage).

		* `flat`: the root path, then `<uuid>` and an extension by type (`.dcm`, `.json`, `.dcm.head`,
		  `.unk` for any other type), with `.enc` added when storage encryption is on. With
		  `EnableLegacyUnknownFiles`, a DICOM-until-pixel-data file can also be under `.unk`.
		* `legacy`: the root path, then `ab/cd/<uuid>` with the first four characters of the UUID.
	'''
	EXTENSIONS = {
		ATTACHMENT_DICOM: '.dcm',
		ATTACHMENT_DICOM_AS_JSON: '.json',
		ATTACHMENT_DICOM_UNTIL_PIXEL_DATA: '.dcm.head',
	}
	UNKNOWN_EXTENSION = '.unk'
	ENCRYPTED_SUFFIX = '.enc'

	def __init__(self, root='', structure=STRUCTURE_FLAT, encrypted=False, legacy_unknown_files=False):
		if structure not in (STRUCTURE_FLAT, STRUCTURE_LEGACY):
			raise ValueError('Unknown storage structure "%s"' % structure)
		self.root = root or ''
		self.structure = structure
		self.encrypted = bool(encrypted)
		self.legacy_unknown_files = bool(legacy_unknown_files)

		_root = re.escape(join_root(self.root, '')) if self.root else ''
		if structure == STRUCTURE_LEGACY:
			self._regex = re.compile(r'^%s(?P<a>[0-9a-f]{2})/(?P<b>[0-9a-f]{2})/(?P<uuid>%s)$' % (_root, UUID_PATTERN))
		else:
			_enc = re.escape(self.ENCRYPTED_SUFFIX) if self.encrypted else ''
			self._regex = re.compile(r'^%s(?P<uuid>%s)(?P<ext>\.dcm\.head|\.dcm|\.json|\.unk)%s$' % (_root, UUID_PATTERN, _enc))

	@property
	def rule(self):
		return 'orthanc-team-%s' % self.structure

	@property
	def list_prefix(self):
		return join_root(self.root, '') if self.root else ''

	def describe(self):
		return {'Rule': self.rule, 'RootPath': self.root, 'StorageStructure': self.structure,
			'StorageEncryption': self.encrypted, 'EnableLegacyUnknownFiles': self.legacy_unknown_files}

	def _flat_name(self, uuid, extension):
		return join_root(self.root, uuid + extension + (self.ENCRYPTED_SUFFIX if self.encrypted else ''))

	def names(self, uuid, attachment_type):
		'''	Every name under which the storage plugin can have written this attachment. The first is
			the one it writes now.
		'''
		if self.structure == STRUCTURE_LEGACY:
			return [join_root(self.root, '%s/%s/%s' % (uuid[0:2], uuid[2:4], uuid))]

		names = [self._flat_name(uuid, self.EXTENSIONS.get(attachment_type, self.UNKNOWN_EXTENSION))]
		if attachment_type == ATTACHMENT_DICOM_UNTIL_PIXEL_DATA and self.legacy_unknown_files:
			names.append(self._flat_name(uuid, self.UNKNOWN_EXTENSION))
		return names

	def parse(self, name):
		m = self._regex.match(name or '')
		if not m:
			return FOREIGN
		uuid = m.group('uuid')
		if self.structure == STRUCTURE_LEGACY:
			if (m.group('a'), m.group('b')) != (uuid[0:2], uuid[2:4]):
				return FOREIGN
			return ParsedName(uuid, None)
		ext = m.group('ext')
		for atype, aext in self.EXTENSIONS.items():
			if ext == aext:
				return ParsedName(uuid, atype)
		# `.unk` stands for any type outside the three above, or for a header file written by an
		# old release; the name alone does not say which
		return ParsedName(uuid, None)
