'''	Storage reconciliation with each storage provider against an emulator of its backend, for each
	naming rule (oak-tree/medical-imaging/orthanc-sonador#68): the report lists exactly the orphans,
	removal removes them, and referenced and foreign objects survive. Needs the scratch database and
	the emulators of `test_storage_providers_emulators.py`.
'''
import pytest

from sonador_orthanc.storage import naming
from sonador_orthanc.storage.base import STATE_PRESENT, STATE_ABSENT, RETENTION_VERSIONING

from test_storage_providers_emulators import BACKENDS, NAMINGS, S3_ENDPOINT, s3_backend, new_uuid
from test_storage_reconcile_postgres import engine, Session, Runtime, worker, index, start, remove, drive, state, \
	items, report, DATABASE_URL   # noqa: F401 (fixtures)


pytestmark = pytest.mark.skipif(not DATABASE_URL, reason='SONADOR_TEST_DATABASE_URL is not set')


def reconcile_store(Session, provider):
	rt = Runtime(Session, provider, minimum_age=0)
	w = worker(rt)
	run_id = start(Session, rt)
	drive(w, lambda: state(Session, run_id) == 'complete')
	return rt, w, run_id


@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('make_naming', NAMINGS)
def test_reconciliation_on_each_store(Session, backend, make_naming):
	p, put = backend(make_naming())
	referenced = [new_uuid() for _ in range(2)]
	orphans = [new_uuid() for _ in range(3)]
	for u in referenced + orphans:
		put(p.names(u, naming.ATTACHMENT_DICOM)[0])
	foreign = naming.join_root(getattr(p.naming, 'root', ''), 'readme.txt')
	put(foreign)
	index(Session, *referenced)

	rt, w, run_id = reconcile_store(Session, p)
	r = report(Session, run_id)
	assert r['Counts'] == {'Referenced': 2, 'Candidates': 3, 'Protected': 0, 'Foreign': 1}
	orphan_names = sorted((p.names(u, naming.ATTACHMENT_DICOM)[0] for u in orphans), key=lambda n: n.encode())
	assert [i['Name'] for i in items(Session, run_id, 'candidates')[0]] == orphan_names
	assert [i['Name'] for i in items(Session, run_id, 'foreign')[0]] == [foreign]

	remove(Session, rt, run_id)
	drive(w, lambda: state(Session, run_id) == 'finished')
	assert report(Session, run_id)['Removal']['Outcomes'] == {'Removed': 3, 'Absent': 0, 'Skipped': 0, 'Failed': 0, 'Pending': 0}
	assert {s.state for s in p.stat(orphan_names)} == {STATE_ABSENT}
	kept = [p.names(u, naming.ATTACHMENT_DICOM)[0] for u in referenced] + [foreign]
	assert {s.state for s in p.stat(kept)} == {STATE_PRESENT}


@pytest.mark.skipif(not S3_ENDPOINT, reason='SONADOR_TEST_S3_ENDPOINT is not set')
def test_reconciliation_on_a_versioned_bucket(Session):
	p, put = s3_backend(naming.BareUuidNaming(), versioned=True)
	orphan = new_uuid()
	put(orphan)
	rt, w, run_id = reconcile_store(Session, p)
	assert report(Session, run_id)['Storage']['Retention']['Kind'] == RETENTION_VERSIONING
	remove(Session, rt, run_id)
	drive(w, lambda: state(Session, run_id) == 'finished')
	assert report(Session, run_id)['Removal']['Outcomes']['Removed'] == 1
	assert p.stat([orphan])[0].state == STATE_ABSENT
