"""Additive, durable translations for explicitly identified diagnostics.

Legacy text remains in its original column. Metadata never infers an error code
from that text, and SQL assignments invalidate metadata even for identical text.
"""
import json

from .errors import AppError, ERROR_MESSAGES


FIELDS = {
    'jobs': frozenset(('error', 'warning')),
    'files': frozenset(('error', 'check_error')),
    'folders': frozenset(('error',)),
    'batch_items': frozenset(('error',)),
}


def _validate(table, field):
    if table not in FIELDS or field not in FIELDS[table]:
        raise ValueError('Unsupported diagnostic table or field')


def _reject_constant(value):
    raise ValueError('Invalid JSON constant: ' + value)


def install(connection):
    """Install the schema-3-compatible sidecar after ordinary migrations.

    Use individual statements, preserving a caller's existing transaction.
    """
    connection.execute('''CREATE TABLE IF NOT EXISTS diagnostic_records (
        table_name TEXT NOT NULL, row_id INTEGER NOT NULL, field_name TEXT NOT NULL,
        code TEXT NOT NULL, params_json TEXT NOT NULL, raw_text TEXT NOT NULL,
        PRIMARY KEY(table_name,row_id,field_name))''')
    for table, fields in FIELDS.items():
        for field in sorted(fields):
            connection.execute(f'''CREATE TRIGGER IF NOT EXISTS diagnostic_{table}_{field}_update
                AFTER UPDATE OF {field} ON {table}
                BEGIN
                    DELETE FROM diagnostic_records
                    WHERE table_name='{table}' AND row_id=OLD.rowid AND field_name='{field}';
                END''')
        # INSERT covers REPLACE and rowid reuse even when SQLite's recursive
        # delete triggers are disabled (the default for old application builds).
        for event in ('DELETE', 'INSERT'):
            row = 'OLD' if event == 'DELETE' else 'NEW'
            connection.execute(f'''CREATE TRIGGER IF NOT EXISTS diagnostic_{table}_{event.lower()}
                AFTER {event} ON {table}
                BEGIN
                    DELETE FROM diagnostic_records
                    WHERE table_name='{table}' AND row_id={row}.rowid;
                END''')


def write_diagnostic(connection, table, rowid, field, value, limit=1000):
    """Write through an existing transaction, preserving legacy raw text.

    A wrapped exception can expose an AppError as its ``diagnostic`` attribute.
    Returns the number of target rows updated; absent rows create no metadata.
    """
    _validate(table, field)
    if limit is not None and (type(limit) is not int or limit < 0):
        raise ValueError('Diagnostic limit must be a non-negative integer or None')
    raw = None if value is None else str(value)
    if raw is not None and limit is not None:
        raw = raw[:limit]
    cursor = connection.execute(f'UPDATE {table} SET {field}=? WHERE rowid=?', (raw, rowid))
    diagnostic = value if isinstance(value, AppError) else getattr(value, 'diagnostic', None)
    if cursor.rowcount and raw is not None and isinstance(diagnostic, AppError):
        # Serialization failure aborts the caller's transaction along with the
        # raw update. Never persist a partially usable diagnostic.
        if diagnostic.code not in ERROR_MESSAGES:
            return cursor.rowcount
        params = json.dumps(diagnostic.params, ensure_ascii=False, allow_nan=False)
        connection.execute('''INSERT INTO diagnostic_records
            (table_name,row_id,field_name,code,params_json,raw_text)
            VALUES(?,?,?,?,?,?)''', (table, rowid, field, diagnostic.code, params, raw))
    return cursor.rowcount


def set_diagnostic(db, table, rowid, field, value, limit=1000):
    """Atomically update a raw diagnostic and its optional metadata."""
    _validate(table, field)
    with db.transaction() as connection:
        return write_diagnostic(connection, table, rowid, field, value, limit)


def enrich_rows(db, table, rows, fields):
    """Return row dicts enriched in one query, dropping ``diagnostic_rowid``.

    Callers select ``rowid AS diagnostic_rowid`` explicitly, including for
    tables with textual/composite primary keys. Unknown or damaged metadata
    leaves the raw field untouched and exposes no translation or code.
    """
    fields = tuple(fields)
    if table not in FIELDS:
        raise ValueError('Unsupported diagnostic table or field')
    for field in fields:
        _validate(table, field)
    result = [dict(row) for row in rows]
    indexed = {}
    for row in result:
        rowid = row.pop('diagnostic_rowid', None)
        for field in fields:
            row.pop(field + '_code', None)
            row.pop(field + '_translations', None)
        if rowid is not None and any(row.get(field) is not None for field in fields):
            indexed.setdefault(rowid, []).append(row)
    if not indexed or not fields:
        return result
    # JSON array parameters avoid SQLite's bound-variable ceiling for a page
    # containing many rows, without an N+1 query or embedding row identifiers.
    records = db.rows('''SELECT row_id,field_name,code,params_json,raw_text
        FROM diagnostic_records WHERE table_name=?
        AND row_id IN (SELECT value FROM json_each(?))
        AND field_name IN (SELECT value FROM json_each(?))''',
                      (table, json.dumps(list(indexed)), json.dumps(fields)))
    for record in records:
        try:
            if record['code'] not in ERROR_MESSAGES:
                continue
            params = json.loads(record['params_json'], parse_constant=_reject_constant)
            if not isinstance(params, dict):
                continue
            diagnostic = AppError(record['code'], **params)
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError, RecursionError):
            continue
        field = record['field_name']
        for row in indexed.get(record['row_id'], ()):
            if field in row and row[field] == record['raw_text']:
                row[field + '_code'] = diagnostic.code
                row[field + '_translations'] = dict(diagnostic.translations)
    return result
