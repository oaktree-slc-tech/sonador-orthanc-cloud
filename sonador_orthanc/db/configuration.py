'''	Server configuration stored in the Orthanc database (oak-tree/medical-imaging/orthanc-sonador#65,
	contract S-10). One row for each setting that has been set.
'''
from sqlalchemy import Column, String, DateTime, text
from sqlalchemy.dialects.postgresql import JSONB

from .base import DbBase


class ServerConfiguration(DbBase):
	__tablename__ = 'sonador_server_configuration'
	__table_args__ = {'extend_existing': True}

	key = Column(String(128), primary_key=True)
	value = Column(JSONB, nullable=False)
	updated_at = Column(DateTime(timezone=True), nullable=False, server_default=text('now()'))
	updated_by = Column(String(255))
