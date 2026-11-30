"""cache-parent-indexes

Index the `parent_id` columns of the study, series and instance cache tables. Removing a cache row
cascades to its children through these columns, and the cleanup that follows a removal looks up
the remaining siblings by them.

The indexes are built with CREATE INDEX CONCURRENTLY, outside a transaction, so that writes to the
cache tables continue while they build. A concurrent build still waits for transactions already
running against the table before it starts and before it finishes.

The migration can be run again after an interruption. An invalid index of the expected name (left
by an interrupted concurrent build) is dropped and built again; a valid one is kept when it matches
the expected definition (a btree on `parent_id` with the column's collation, the default operator
class and the default order); a valid one with any other definition stops the migration with the name
of the index to inspect. Run one migration at a time: an index another session is still building
is also marked invalid.

Revision ID: e4b7d1a9c3f5
Revises: c5e8a2d4f6b1
Create Date: 2026-11-30 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'e4b7d1a9c3f5'
down_revision = 'c5e8a2d4f6b1'
branch_labels = None
depends_on = None


# Index name and table, matching the declarations in sonador_orthanc/db/cache.py
CACHE_PARENT_INDEXES = (
    ('ix_sonador_cache_study_parent_id', 'sonador_cache_study'),
    ('ix_sonador_cache_series_parent_id', 'sonador_cache_series'),
    ('ix_sonador_cache_instance_parent_id', 'sonador_cache_instance'),
)

INDEX_COLUMN = 'parent_id'

INDEX_STATE_QUERY = sa.text('''
    SELECT i.indisvalid AS valid, t.relname AS table_name, am.amname AS method,
        i.indisunique AS is_unique, i.indpred IS NOT NULL AS is_partial,
        i.indexprs IS NOT NULL AS has_expressions, i.indnatts AS column_count,
        a.attname AS first_column, i.indcollation[0] = a.attcollation AS column_collation,
        opc.opcdefault AS default_opclass, i.indoption[0] = 0 AS default_order,
        pg_get_indexdef(i.indexrelid) AS definition
    FROM pg_class c
        JOIN pg_index i ON i.indexrelid = c.oid
        JOIN pg_class t ON t.oid = i.indrelid
        JOIN pg_am am ON am.oid = c.relam
        LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
        LEFT JOIN pg_opclass opc ON opc.oid = i.indclass[0]
    WHERE c.relname = :name
        AND c.relnamespace = (SELECT oid FROM pg_namespace WHERE nspname = current_schema())
''')


def index_state(connection, name):
    '''	Catalog entry of the named index in the current schema, or None
    '''
    return connection.execute(INDEX_STATE_QUERY, { 'name': name }).mappings().first()


def index_matches(state, table):
    '''	True when the index is the one the model declares: a plain btree index on `<table>(parent_id)`
        with the column's collation, the default operator class and the default sort order. An index
        with another collation cannot serve the cascade's equality lookups; another operator class or
        order is refused because it is not the definition the model declares.
    '''
    return (state['table_name'] == table and state['method'] == 'btree' and not state['is_unique']
        and not state['is_partial'] and not state['has_expressions'] and state['column_count'] == 1
        and state['first_column'] == INDEX_COLUMN and bool(state['column_collation'])
        and bool(state['default_opclass']) and bool(state['default_order']))


def upgrade():
    connection = op.get_bind()

    if connection.dialect.name != 'postgresql':
        for name, table in CACHE_PARENT_INDEXES:
            op.create_index(name, table, [INDEX_COLUMN])
        return

    if op.get_context().as_sql:
        with op.get_context().autocommit_block():
            for name, table in CACHE_PARENT_INDEXES:
                op.execute('CREATE INDEX CONCURRENTLY IF NOT EXISTS %s ON %s (%s)' % (name, table, INDEX_COLUMN))
        return

    with op.get_context().autocommit_block():
        for name, table in CACHE_PARENT_INDEXES:
            state = index_state(connection, name)

            # An interrupted concurrent build leaves the index in the catalog, marked invalid. The
            # planner never uses an invalid index, so it is dropped whatever its definition.
            if state is not None and not state['valid']:
                op.execute('DROP INDEX CONCURRENTLY IF EXISTS %s' % name)
                state = None

            if state is not None and not index_matches(state, table):
                raise RuntimeError(
                    'Index "%s" exists with an unexpected definition: %s. Drop or rename it and run the '
                    'migration again.' % (name, state['definition']))

            if state is None:
                op.execute('CREATE INDEX CONCURRENTLY IF NOT EXISTS %s ON %s (%s)' % (name, table, INDEX_COLUMN))

                built = index_state(connection, name)
                if built is None or not built['valid'] or not index_matches(built, table):
                    raise RuntimeError(
                        'Index "%s" was not built as a valid index on %s(%s). Run the migration again.'
                        % (name, table, INDEX_COLUMN))


def downgrade():
    connection = op.get_bind()

    if connection.dialect.name != 'postgresql':
        for name, table in reversed(CACHE_PARENT_INDEXES):
            op.drop_index(name, table_name=table)
        return

    with op.get_context().autocommit_block():
        for name, _ in reversed(CACHE_PARENT_INDEXES):
            op.execute('DROP INDEX CONCURRENTLY IF EXISTS %s' % name)
