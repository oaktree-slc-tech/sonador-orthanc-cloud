'''	Deployment-wide pacing and the process registry against PostgreSQL (contracts S-1 and S-12):
	grants spaced by the interval across concurrent askers, the effective interval taken as the
	largest that a live process is configured with, and a stopped or lapsed process not counted.

	    SONADOR_TEST_DATABASE_URL=postgresql+psycopg2://... python3 -m pytest tests_runtime
'''
import os, threading, time

import pytest

pytest.importorskip('sqlalchemy')

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from sonador_orthanc.db.deferred import DeferredPacing, DeferredProcess, PACING_STORAGE_WRITE
from sonador_orthanc.deferred.pacing import DatabasePacer, effective_interval_ms, INTERVAL_STORAGE_WRITE
from sonador_orthanc.deferred.registry import ProcessRegistry, live_processes


DATABASE_URL = os.environ.get('SONADOR_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason='SONADOR_TEST_DATABASE_URL is not set')

TABLES = (DeferredPacing.__table__, DeferredProcess.__table__)


@pytest.fixture(scope='module')
def engine():
	engine = create_engine(DATABASE_URL, pool_size=10)
	for t in TABLES:
		t.drop(engine, checkfirst=True)
		t.create(engine)
	yield engine
	for t in TABLES:
		t.drop(engine, checkfirst=True)
	engine.dispose()


@pytest.fixture
def Session(engine):
	with engine.begin() as conn:
		conn.execute(text('TRUNCATE sonador_deferred_pacing, sonador_deferred_process'))
	return sessionmaker(bind=engine)


def test_concurrent_askers_get_grants_one_interval_apart(Session):
	interval_ms = 150
	grants, lock = [], threading.Lock()

	def ask(n):
		pacer = DatabasePacer(Session, {PACING_STORAGE_WRITE: interval_ms})
		for _ in range(n):
			pacer.acquire('write')
			with Session() as s:
				t = s.execute(text("SELECT last_grant_at FROM sonador_deferred_pacing WHERE name = 'storage-write'")).scalar()
			with lock:
				grants.append(t)

	threads = [threading.Thread(target=ask, args=(4,)) for _ in range(4)]
	for t in threads:
		t.start()
	for t in threads:
		t.join()
	times = sorted(set(grants))
	assert len(times) == 16
	gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:])]
	assert min(gaps) >= interval_ms / 1000.0 - 0.001, gaps


def test_effective_interval_is_the_largest_of_the_live_processes(Session):
	a = ProcessRegistry(Session, hostname='a', intervals={INTERVAL_STORAGE_WRITE: 100})
	b = ProcessRegistry(Session, hostname='b', intervals={INTERVAL_STORAGE_WRITE: 400})
	a.register()
	b.register()
	with Session() as s:
		assert effective_interval_ms(s, 100, INTERVAL_STORAGE_WRITE) == 400
		assert effective_interval_ms(s, 900, INTERVAL_STORAGE_WRITE) == 900

	# A process that stopped cleanly, and one whose heartbeat lapsed, are not counted
	b.stop()
	with Session() as s:
		assert effective_interval_ms(s, 100, INTERVAL_STORAGE_WRITE) == 100
	b2 = ProcessRegistry(Session, hostname='b', intervals={INTERVAL_STORAGE_WRITE: 400})
	b2.register()
	with Session() as s:
		s.execute(text("UPDATE sonador_deferred_process SET heartbeat_at = now() - interval '1 hour' WHERE epoch = :e"), {'e': b2.epoch})
		s.commit()
		assert effective_interval_ms(s, 100, INTERVAL_STORAGE_WRITE) == 100
		assert {p['hostname'] for p in live_processes(s)} == {'a'}


def test_a_smaller_interval_on_one_instance_does_not_raise_the_rate(Session):
	slow = ProcessRegistry(Session, hostname='slow', intervals={INTERVAL_STORAGE_WRITE: 300})
	slow.register()
	fast = DatabasePacer(Session, {PACING_STORAGE_WRITE: 10})
	t0 = time.monotonic()
	for _ in range(3):
		fast.acquire('write')
	assert time.monotonic() - t0 >= 0.6 - 0.02
	assert fast.interval('write') == pytest.approx(0.3)


def test_heartbeat_writes_the_fields_and_a_lost_row_registers_again(Session):
	r = ProcessRegistry(Session, hostname='h')
	r.register()
	r.update(provider_active=True, storage_identity='abc')
	with Session() as s:
		row = s.get(DeferredProcess, r.epoch)
		assert row.provider_active and row.storage_identity == 'abc'
		s.execute(text('DELETE FROM sonador_deferred_process'))
		s.commit()
	r.heartbeat()
	with Session() as s:
		assert s.get(DeferredProcess, r.epoch) is not None
