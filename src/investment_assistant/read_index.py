"""Transactional table generations and an exact, repairable diagnostic SQL index.

Installed explicitly during migration. GET never writes. Native SQLite writers
also invalidate projections through ordinary triggers; pending rows are read
from their original diagnostic payload until the next application commit.
"""
import re

from .diagnostic_store import QUALITY_FROM as FROM

SOURCE_FIELDS = """'$.key','$.dataset','$.status','$.field','$.target',
    '$.actual.changed_dates','$.actual.missing_dates','$.source',
    '$.actual.checked_rows','$.actual.precision_drift_count','$.actual.precision_relative_tolerance',
    '$.actual.rolled_out_dates','$.actual.source_window'"""

PREFIX = 'read_cache_'
RULES = {'source_reread', 'source_revision', 'snapshot_recompute', 'append_only'}


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def tables(conn):
    return [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'read_cache_%' ORDER BY name")]


def triggers(conn):
    names = tables(conn)
    result = {}
    for table in names:
        for op in ('INSERT', 'UPDATE', 'DELETE'):
            name = PREFIX + table + '_' + op.lower()
            body = "UPDATE read_cache_versions SET generation=generation+1 WHERE name='" + table.replace("'", "''") + "';"
            if table == 'quality_reports':
                refs = ['NEW.rowid'] if op == 'INSERT' else ['OLD.rowid'] if op == 'DELETE' else ['OLD.rowid', 'NEW.rowid']
                body += ''.join(' INSERT OR IGNORE INTO read_cache_dirty_quality VALUES (' + ref + ');' for ref in refs)
            if table == 'diagnostic_objects' and 'quality_reports' in names and op in {'UPDATE','DELETE'}:
                body += " INSERT OR IGNORE INTO read_cache_dirty_quality SELECT rowid FROM quality_reports WHERE json_extract(payload,'$._diagnostic_object')=OLD.sha256;"
            result[name] = f'CREATE TRIGGER {quote(name)} AFTER {op} ON {quote(table)} BEGIN {body} END'
    # Index tampering cannot silently change a financial decision. Re-read the
    # original row; maintenance itself clears dirtiness only after validation.
    for op in ('INSERT','UPDATE','DELETE'):
        name = PREFIX + 'projection_' + op.lower()
        refs = ['NEW.report_rowid'] if op == 'INSERT' else ['OLD.report_rowid'] if op == 'DELETE' else ['OLD.report_rowid','NEW.report_rowid']
        body = " UPDATE read_cache_versions SET generation=generation+1 WHERE name='read_cache_quality';" + ''.join(' INSERT OR IGNORE INTO read_cache_dirty_quality VALUES ('+ref+');' for ref in refs)
        result[name] = f'CREATE TRIGGER {quote(name)} AFTER {op} ON read_cache_quality BEGIN{body} END'
    from .retained_index import triggers as retained_triggers
    result.update(retained_triggers())
    return result


def installed(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name='read_cache_versions'").fetchone() is not None


def install(conn):
    """Caller owns the transaction, backup and maintenance authorization."""
    conn.execute('CREATE TABLE IF NOT EXISTS read_cache_versions(name TEXT PRIMARY KEY,generation INTEGER NOT NULL)')
    # SQLite maintains these exact JSON expressions on every source mutation.
    # Calendar reads need only capture tails, not megabytes of price history.
    source_tables = set(tables(conn))
    if 'publications' in source_tables:
        conn.execute("""CREATE INDEX IF NOT EXISTS read_cache_publication_tail ON publications(
            run_id,json_extract(payload,'$.rows[#-1].date'),
            json_extract(payload,'$.rows[#-1].adj_close'),json_extract(payload,'$.source'))""")
    if 'dashboard_publications' in source_tables:
        conn.execute("""CREATE INDEX IF NOT EXISTS read_cache_dashboard_tail ON dashboard_publications(
            run_id,id,key,json_extract(payload,'$.rows[#-1].date','$.rows[#-1].adj_close',
            '$.observations[#-1].date','$.observations[#-1].value','$.source','$.release_evidence'))""")
    from .retained_index import schema as retained_schema
    retained_schema(conn)
    conn.execute('CREATE TABLE IF NOT EXISTS read_cache_dirty_quality(report_rowid INTEGER PRIMARY KEY)')
    conn.execute('''CREATE TABLE IF NOT EXISTS read_cache_quality(
        report_rowid INTEGER NOT NULL,key INTEGER NOT NULL,value TEXT NOT NULL,
        PRIMARY KEY(report_rowid,key))''')
    columns = {r[1] for r in conn.execute('PRAGMA table_info(read_cache_quality)')}
    for name in ('source_fields','changed_type','missing_type','source_state','source_previous_state'):
        if name not in columns:
            conn.execute('ALTER TABLE read_cache_quality ADD COLUMN '+name+' TEXT')
    conn.execute('DROP INDEX IF EXISTS read_cache_source_cover')
    conn.execute('DROP INDEX IF EXISTS read_cache_source_cover_v2')
    conn.execute("""CREATE INDEX IF NOT EXISTS read_cache_source_cover_v3 ON read_cache_quality(
        json_extract(value,'$.dataset'),json_extract(value,'$.rule'),
        coalesce(json_extract(value,'$.evaluated_in_run'),1),report_rowid,key,
        source_fields,changed_type,missing_type,source_state,source_previous_state)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS read_cache_source_order ON read_cache_quality(
        json_extract(value,'$.key'),report_rowid,key,source_state) WHERE CAST(source_state AS INTEGER)>0""")
    conn.execute("CREATE INDEX IF NOT EXISTS read_cache_key_datasets ON read_cache_quality(json_extract(value,'$.key'),json_extract(value,'$.dataset'))")
    for expression, name in [("json_extract(value,'$.dataset')",'dataset'),("json_extract(value,'$.key')",'check_key')]:
        conn.execute(f'CREATE INDEX IF NOT EXISTS read_cache_quality_{name} ON read_cache_quality({expression},report_rowid DESC,key)')
    conn.execute("CREATE INDEX IF NOT EXISTS read_cache_dataset_keys ON read_cache_quality(json_extract(value,'$.dataset'),json_extract(value,'$.key'))")
    conn.execute("""CREATE INDEX IF NOT EXISTS read_cache_rule_keys ON read_cache_quality(
        substr(json_extract(value,'$.rule'),1,instr(json_extract(value,'$.rule')||':',':')-1),json_extract(value,'$.key'))""")
    existing = {r[0]:r[1] for r in conn.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'")}
    for name, sql in triggers(conn).items():
        if existing.get(name) != sql:
            if name in existing:
                conn.execute('DROP TRIGGER '+quote(name))
            conn.execute(sql)
    for table in [*tables(conn), 'read_cache_quality', 'read_cache_retained', 'read_cache_retained_dirty']:
        conn.execute('INSERT OR IGNORE INTO read_cache_versions VALUES (?,0)',(table,))
    if 'quality_reports' in tables(conn):
        conn.execute('INSERT OR IGNORE INTO read_cache_dirty_quality SELECT rowid FROM quality_reports')
    refresh(conn, rebuild=True)


def valid(conn):
    if not installed(conn):
        return False
    if not {'read_cache_retained','read_cache_retained_dirty'} <= {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'read_cache_retained%'")}:
        return False
    if not any(r[1] == 'report_rowid' for r in conn.execute('PRAGMA table_info(read_cache_dirty_quality)')):
        return False
    if not {'report_rowid','key','value','source_fields','changed_type','missing_type','source_state','source_previous_state'} <= {r[1] for r in conn.execute('PRAGMA table_info(read_cache_quality)')}:
        return False
    actual = {r[0]:r[1] for r in conn.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'")}
    expected = triggers(conn)
    return all(actual.get(name) == sql for name,sql in expected.items())


def refresh(conn, *, rebuild=False):
    """Decode only changed reports. Damaged originals remain dirty and fail reads."""
    if 'quality_reports' not in tables(conn):
        return
    dirty = [r[0] for r in conn.execute('SELECT report_rowid FROM read_cache_dirty_quality')]
    if not dirty:
        return
    full = rebuild or len(dirty)>64
    anchors: set[tuple] = set()
    def remember(rowid):
        if not full:
            anchors.update(tuple(r) for r in conn.execute("SELECT json_extract(value,'$.key'),report_rowid,key FROM read_cache_quality WHERE report_rowid=? AND CAST(source_state AS INTEGER)>0", (rowid,)))
    for rowid in dirty:
        remember(rowid)
        # The existing checks UDF verifies the original bound SHA before indexing.
        row = conn.execute('SELECT diagnostic_checks(payload) FROM quality_reports WHERE rowid=?',(rowid,)).fetchone()
        conn.execute('DELETE FROM read_cache_quality WHERE report_rowid=?',(rowid,))
        if row:
            conn.execute(f"""INSERT INTO read_cache_quality
                SELECT ?,key,value,json_extract(value,{SOURCE_FIELDS}) ,json_type(value,'$.actual.changed_dates'),json_type(value,'$.actual.missing_dates'),
                CASE WHEN json_extract(value,'$.rule') IN ('source_reread','source_revision') AND coalesce(json_extract(value,'$.evaluated_in_run'),1)=1 THEN
                source_lifecycle_state(json_extract(value,{SOURCE_FIELDS}),json_type(value,'$.actual.changed_dates'),json_type(value,'$.actual.missing_dates')) ELSE 0 END,NULL
                FROM json_each(?) WHERE
                substr(json_extract(value,'$.rule'),1,instr(json_extract(value,'$.rule')||':',':')-1)
                IN ('source_reread','source_revision','snapshot_recompute','append_only')""", (rowid,row[0] or '[]'))
        remember(rowid)
    _source_predecessors(conn, anchors, full=full)
    # All original dirty rows were verified above; remaining markers were
    # generated by our own derived-column updates within this write transaction.
    conn.execute('DELETE FROM read_cache_dirty_quality')


def _source_predecessors(conn, anchors, *, full):
    """An insertion/deletion changes only that check and its immediate successor."""
    key_sql = "json_extract(value,'$.key')"
    if full:
        conn.execute(f"""WITH ordered AS (
            SELECT rowid,lag(source_state) OVER(PARTITION BY {key_sql} ORDER BY report_rowid,key) previous
            FROM read_cache_quality WHERE CAST(source_state AS INTEGER)>0)
            UPDATE read_cache_quality SET source_previous_state=(SELECT previous FROM ordered WHERE ordered.rowid=read_cache_quality.rowid)""")
        keys: list[str] | set[str]
        keys = [r[0] for r in conn.execute(f'SELECT DISTINCT {key_sql} FROM read_cache_quality')]
        affected: set[int] = set()
    else:
        keys = {a[0] for a in anchors}
        affected = set()
        for check_key, rowid, index in anchors:
            for op, order in [('=', ''), ('>', 'ORDER BY report_rowid,key LIMIT 1')]:
                affected.update(r[0] for r in conn.execute(f'''SELECT rowid FROM read_cache_quality
                    WHERE {key_sql} IS ? AND CAST(source_state AS INTEGER)>0 AND (report_rowid,key){op}(?,?) {order}''', (check_key,rowid,index)))
    mixed = set()
    for key in keys:
        bounds = [conn.execute(f"SELECT json_extract(value,'$.dataset') FROM read_cache_quality WHERE {key_sql} IS ? ORDER BY json_extract(value,'$.dataset') {order} LIMIT 1",(key,)).fetchone() for order in ['ASC','DESC']]
        if bounds[0] and bounds[1] and bounds[0][0]!=bounds[1][0]:
            mixed.add(key)
            conn.execute(f'UPDATE read_cache_quality SET source_previous_state=NULL WHERE {key_sql} IS ? AND source_previous_state IS NOT NULL',(key,))
    for rowid in affected:
        row = conn.execute(f'SELECT {key_sql},report_rowid,key FROM read_cache_quality WHERE rowid=?',(rowid,)).fetchone()
        if row[0] in mixed:
            continue
        previous = conn.execute(f'''SELECT source_state FROM read_cache_quality WHERE {key_sql} IS ?
            AND CAST(source_state AS INTEGER)>0 AND (report_rowid,key)<(?,?) ORDER BY report_rowid DESC,key DESC LIMIT 1''',tuple(row)).fetchone()
        conn.execute('UPDATE read_cache_quality SET source_previous_state=? WHERE rowid=?',(previous[0] if previous else None,rowid))


# All other checks use the ordinary candidate rule. Arrays on append-only
# checks restrict eligibility to their named assets. The original Python
# predicate still decides each returned row, including non-array legacy data.
_SCOPE = """CASE WHEN substr(json_extract(value,'$.rule'),1,11)='append_only'
        AND json_type(value,'$.assets')='array' THEN json_extract(value,'$.assets') ELSE '*' END"""
_STATUS = "json_extract(value,'$.status') IN ('pass','action','limit')"


def _scoped_admission(keys, lookup, choose, earlier, visible, symbol):
    # Skip entire out-of-scope histories in the B-tree. A key can change
    # asset scope over its lifetime, so compare the winners from every
    # matching scope with exactly the original report/ordinal tie-break.
    seek = lookup.replace("read_cache_quality q JOIN", "read_cache_quality q INDEXED BY read_cache_admission_scope JOIN")
    seek += ' AND ' + _STATUS + ' AND ' + _SCOPE + '=scopes.s'
    order = ' ORDER BY q.report_rowid DESC,q.key LIMIT 1'
    # For a current read no report lies beyond the cutoff. SQLite evaluates
    # CASE lazily, avoiding even the count of historical reports in that case.
    later = choose.replace('SELECT count(*)', 'SELECT 1')
    winner = ('CASE WHEN NOT EXISTS (' + later + ') THEN (' + seek + order + ') '
              'WHEN (' + choose + ')>(' + earlier + ') THEN (' + seek + ' AND q.report_rowid IN (' + visible + ')' + order + ') '
              'ELSE (' + seek + order + ') END')
    return f"""WITH RECURSIVE groups(s) AS (
            SELECT min({_SCOPE}) FROM read_cache_quality WHERE {_STATUS}
            UNION ALL SELECT (SELECT min({_SCOPE}) FROM read_cache_quality
              WHERE {_STATUS} AND {_SCOPE}>groups.s) FROM groups WHERE s IS NOT NULL),
        scopes(s) AS MATERIALIZED (SELECT s FROM groups WHERE s='*' OR
            EXISTS (SELECT 1 FROM json_each(CASE WHEN s='*' THEN '[]' ELSE s END) WHERE value={symbol})),
        winners(id) AS MATERIALIZED (SELECT {winner} FROM ({keys}) k CROSS JOIN scopes),
        ranked AS (SELECT r.run_id,r.finished_at,j.value payload,j.report_rowid,j.key,
            row_number() OVER (PARTITION BY json_extract(j.value,'$.key') ORDER BY j.report_rowid DESC,j.key) pos
            FROM winners w JOIN read_cache_quality j ON j.rowid=w.id JOIN quality_reports r ON r.rowid=j.report_rowid)
        SELECT run_id,finished_at,payload FROM ranked WHERE pos=1 ORDER BY report_rowid DESC,key"""


def maintain(conn):
    if not installed(conn):
        return
    if not valid(conn):
        install(conn)
    else:
        refresh(conn)
    if 'tracking_inputs' in tables(conn):
        conn.execute('''CREATE INDEX IF NOT EXISTS read_cache_capture_metadata ON tracking_inputs(
            observed_at,json_extract(payload,'$.symbol'),json_extract(payload,'$.currency'),
            json_type(payload,'$.currency'),json_type(payload,'$.rows'),json_type(payload,'$.dff'),id)''')
    conn.execute('CREATE INDEX IF NOT EXISTS read_cache_source_state ON read_cache_quality(source_state,source_previous_state,report_rowid,key)')
    conn.execute("""CREATE INDEX IF NOT EXISTS read_cache_source_accepted ON read_cache_quality(
        json_extract(source_fields,'$[1]'),json_extract(source_fields,'$[7]'),
        CASE WHEN json_extract(source_fields,'$[8]') THEN 1 ELSE 0 END,
        json_extract(source_fields,'$[4]'),report_rowid,key)
        WHERE CAST(source_state AS INTEGER)=1""")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_reports'").fetchone():
        conn.execute('CREATE INDEX IF NOT EXISTS read_cache_report_time ON quality_reports(julianday(finished_at))')
        conn.execute(f"""CREATE INDEX IF NOT EXISTS read_cache_admission_scope ON read_cache_quality(
            {_SCOPE},json_extract(value,'$.key'),report_rowid DESC,key) WHERE {_STATUS}""")
        conn.execute("CREATE INDEX IF NOT EXISTS read_cache_report_finished ON quality_reports(finished_at)")
        conn.execute("""CREATE INDEX IF NOT EXISTS read_cache_state_changes ON read_cache_quality(report_rowid,key)
            WHERE CAST(source_state AS INTEGER)>0 AND (CAST(source_state AS INTEGER)=3 OR source_previous_state IS NULL
            OR CAST(source_previous_state AS INTEGER)!=CAST(source_state AS INTEGER))""")
        for market in ('CN', 'US'):
            conn.execute(f"""CREATE INDEX IF NOT EXISTS read_cache_calendar_{market} ON quality_reports(
                json_extract(payload,'$.targets.{market}.expected_session'),finished_at)""")
    from .retained_index import refresh as refresh_retained
    refresh_retained(conn)




def _distinct_check_keys(predicate):
    """Seek past duplicate history with the (filter, check key) B-tree.

    SQL equality joins cannot match a null check key. SQLite's min excludes
    null and preserves the same binary order as the expression indexes.
    """
    key = "json_extract(value,'$.key')"
    return f"""WITH RECURSIVE keys(k) AS (
        SELECT min({key}) FROM read_cache_quality WHERE {predicate}
        UNION ALL SELECT (SELECT min({key}) FROM read_cache_quality
                          WHERE {predicate} AND {key}>keys.k)
        FROM keys WHERE k IS NOT NULL)
        SELECT k FROM keys WHERE k IS NOT NULL"""


def rewrite(conn, sql):
    """Only the four indexed rule families; original filters/order stay intact."""
    if not FROM.search(sql):
        return sql
    supported = ("IN ('source_reread','source_revision','snapshot_recompute','append_only')" in sql
                 or "IN ('source_reread','source_revision')" in sql)
    if not supported:
        return sql
    dirty = conn.execute('SELECT 1 FROM read_cache_dirty_quality LIMIT 1').fetchone()
    if not dirty and 'row_number() OVER' in sql and ') WHERE position=1 ORDER BY report_rowid DESC,check_index' in sql:
        predicates = sql.split('        WHERE ',1)[1].split('        ) WHERE position=1',1)[0]
        predicates = predicates.replace('j.value','q.value')
        from itertools import count
        numbers = count(1)
        predicates = re.sub(r'\?', lambda match:'?'+str(next(numbers)), predicates)
        match = re.search(r"json_extract\(q.value,'\$.dataset'\) IN \(([^)]+)\)",predicates)
        if not match:
            return sql
        bindings = match.group(1)
        match = re.search(r'audit_visible\(r.finished_at,(\?\d+)\)', predicates)
        if not match:
            return sql
        cutoff = match.group(1)
        lookup = """SELECT q.rowid FROM read_cache_quality q JOIN quality_reports r ON r.rowid=q.report_rowid
            WHERE json_extract(q.value,'$.key')=k.check_key AND """ + predicates
        # A broad index by key still walks every newer report for an old as-of
        # decision. When most reports are later, seek only potentially visible
        # report IDs first. Millisecond rounding widens the prefilter; the exact
        # original audit_visible predicate remains mandatory.
        limit = 'julianday(' + cutoff + ')+0.00000002'
        visible = 'SELECT rowid FROM quality_reports WHERE julianday(finished_at)<=' + limit + ' OR julianday(finished_at) IS NULL'
        bounded = lookup + ' AND q.report_rowid IN (' + visible + ') ORDER BY q.report_rowid DESC,q.key LIMIT 1'
        ordinary = lookup + ' ORDER BY q.report_rowid DESC,q.key LIMIT 1'
        choose = 'SELECT count(*) FROM quality_reports WHERE julianday(finished_at)>' + limit
        earlier = 'SELECT count(*) FROM quality_reports WHERE julianday(finished_at)<=' + limit
        prefixes = [("json_extract(value,'$.dataset')=" + binding) for binding in bindings.split(',')]
        prefixes.append("substr(json_extract(value,'$.rule'),1,instr(json_extract(value,'$.rule')||':',':')-1)='append_only'")
        keys = ' UNION '.join('SELECT k AS check_key FROM (' + _distinct_check_keys(test) + ')' for test in prefixes)
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='read_cache_admission_scope'").fetchone():
            match = re.search(r'audit_candidate\(q.value,(\?\d+)\)', predicates)
            if not match:
                return sql
            symbol = match.group(1)
            return _scoped_admission(keys, lookup, choose, earlier, visible, symbol)
        return """SELECT r.run_id,r.finished_at,j.value payload
          FROM (""" + keys + """) k
          JOIN read_cache_quality j ON j.rowid=CASE WHEN (""" + choose + ')>(' + earlier + ') THEN (' + bounded + ') ELSE (' + ordinary + """) END
          JOIN quality_reports r ON r.rowid=j.report_rowid
          ORDER BY r.rowid DESC,j.key"""
    if not dirty and "IN ('source_reread','source_revision')" in sql:
        fields = re.compile(r"json_extract\(j\.value,\s*'\$\.key'.*?'\$\.actual\.source_window'\)", re.S)
        sql = fields.sub('j.source_fields', sql)
        sql = sql.replace("json_type(j.value,'$.actual.changed_dates')",'j.changed_type')
        sql = sql.replace("json_type(j.value,'$.actual.missing_dates')",'j.missing_type')
        if 'collection_recovery' in sql:
            relation_match = FROM.search(sql)
            if not relation_match:
                return sql
            start = relation_match.start()
            projected = sql[:start].replace("json_extract(j.value,'$.dataset')", "json_extract(j.source_fields,'$[1]')").replace("json_extract(j.value,'$.target')", "json_extract(j.source_fields,'$[4]')")
            sql = projected+sql[start:]
            if '/* complete_source_history */' in sql:
                if '/* compact_source_history */' in sql:
                    # Repeated unknown checks add no lifecycle transition. Keep
                    # their first occurrence and the latest check for the exact
                    # key, preserving first/last seen and every recovery/reopen.
                    # The full disclosure still reads every original event.
                    sql = sql.replace('ORDER BY r.rowid,CAST(j.key AS INTEGER)', '''AND (
                        CAST(j.source_state AS INTEGER)!=2 OR j.source_previous_state IS NULL
                        OR CAST(j.source_previous_state AS INTEGER)!=2 OR NOT EXISTS (
                            SELECT 1 FROM read_cache_quality next_check
                            WHERE json_extract(next_check.value,'$.key')=json_extract(j.value,'$.key')
                              AND CAST(next_check.source_state AS INTEGER)>0
                              AND (next_check.report_rowid,next_check.key)>(j.report_rowid,j.key)))
                        ORDER BY r.rowid,CAST(j.key AS INTEGER)''')
                sql = sql.replace('ORDER BY r.rowid,CAST(j.key AS INTEGER)', '''AND CAST(j.source_state AS INTEGER)>0
                    AND (CAST(j.source_state AS INTEGER)!=1 OR j.source_previous_state IS NULL
                         OR CAST(j.source_previous_state AS INTEGER)!=1 OR collection_recovery)
                    ORDER BY r.rowid,CAST(j.key AS INTEGER)''')
                if '/* compact_source_history */' in sql and conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='read_cache_source_accepted'").fetchone():
                    return _bounded_source_candidates(sql, indexed_time=conn.execute(
                        "SELECT count(*) FROM sqlite_master WHERE name IN ('read_cache_report_finished','read_cache_state_changes')").fetchone()[0] == 2)
                return FROM.sub('FROM quality_reports r JOIN read_cache_quality j ON r.rowid=j.report_rowid',sql,count=1)
            # Preserve every emitted lifecycle event, including all collection
            # recovery receipts. Only consecutive accepted no-op checks can be
            # omitted; time filtering occurs before the window calculation.
            order = 'ORDER BY r.rowid,CAST(j.key AS INTEGER)'
            sql = sql.replace(order, '')
            sql = FROM.sub(""",r.rowid report_rowid,CAST(j.key AS INTEGER) check_index,
                CAST(j.source_state AS INTEGER) source_state,
                lag(CAST(j.source_state AS INTEGER)) OVER (
                    PARTITION BY json_extract(j.source_fields,'$[0]') ORDER BY r.rowid,CAST(j.key AS INTEGER)) prior_state
                FROM quality_reports r JOIN read_cache_quality j ON r.rowid=j.report_rowid""", sql, count=1)
            sql += ' AND CAST(j.source_state AS INTEGER)>0'
            return ('SELECT * FROM ('+sql+') WHERE source_state!=1 OR prior_state IS NULL OR prior_state!=1 OR collection_recovery '
                    'ORDER BY report_rowid,check_index')
    relation = 'read_cache_quality'
    if dirty:
        relation = '''(SELECT q.report_rowid,q.key,q.value FROM read_cache_quality q
          WHERE NOT EXISTS(SELECT 1 FROM read_cache_dirty_quality d WHERE d.report_rowid=q.report_rowid)
          UNION ALL SELECT p.rowid,k.key,k.value FROM quality_reports p
          JOIN read_cache_dirty_quality d ON d.report_rowid=p.rowid,
          json_each(diagnostic_checks(p.payload)) k)'''
    return FROM.sub('FROM quality_reports r JOIN '+relation+' j ON r.rowid=j.report_rowid',sql,count=1)


def _bounded_source_candidates(sql, *, indexed_time=False):
    """Keep exact original predicates, but exclude provable lifecycle no-ops early.

    The narrow state index avoids loading the large JSON/covering-history pages.
    Remaining repeated accepted checks can only recover a collection failure if
    the report is newer than at least one failure. Bindings retain their original
    positions; all original source/target/time predicates are rechecked below.
    """
    from itertools import count
    numbers = count(1)
    sql = re.sub(r'\?', lambda _: '?' + str(next(numbers)), sql)
    boundaries = re.findall(r'r\.finished_at>(\?\d+)', sql)
    candidates = """SELECT rowid FROM read_cache_quality
        WHERE CAST(source_state AS INTEGER)>0 AND (
            CAST(source_state AS INTEGER)=3 OR source_previous_state IS NULL
            OR CAST(source_previous_state AS INTEGER)!=CAST(source_state AS INTEGER))
        UNION SELECT last.rowid FROM (
            SELECT k AS check_key FROM (""" + _distinct_check_keys('1') + """)) keys
        JOIN read_cache_quality last ON last.rowid=(
            SELECT q.rowid FROM read_cache_quality q
            WHERE json_extract(q.value,'$.key')=keys.check_key AND CAST(q.source_state AS INTEGER)>0
            ORDER BY q.report_rowid DESC,q.key DESC LIMIT 1)"""
    if indexed_time:
        candidates = candidates.replace('SELECT rowid FROM read_cache_quality\n',
                                        'SELECT rowid FROM read_cache_quality INDEXED BY read_cache_state_changes\n', 1)
    if boundaries:
        lower = boundaries[0] if len(boundaries) == 1 else 'min(' + ','.join(boundaries) + ')'
        match = re.search(r",\s*(\(.*?\)) collection_recovery", sql, re.S)
        if not match:
            return sql
        recovery = match.group(1).replace('j.', 'q.')
        # The compact view only needs the last accepted collection-recovery
        # receipt per source/dataset; prior state transitions remain above.
        # Full event disclosures use the unchanged complete-history query.
        candidates += """ UNION SELECT rowid FROM (
            SELECT q.rowid,row_number() OVER (
                PARTITION BY json_extract(q.source_fields,'$[1]'),json_extract(q.source_fields,'$[7]'),
                    CASE WHEN json_extract(q.source_fields,'$[8]') THEN 1 ELSE 0 END
                ORDER BY r.finished_at DESC,q.report_rowid DESC,q.key DESC) latest_recovery
            FROM read_cache_quality q INDEXED BY read_cache_source_accepted
            CROSS JOIN quality_reports r ON r.rowid=q.report_rowid
            WHERE r.finished_at>""" + lower + " AND CAST(q.source_state AS INTEGER)=1 AND " + recovery + ") WHERE latest_recovery=1"
        # Seek only the affected datasets in the partial accepted index.
        # Joining by time first would fetch all checks (including large
        # unrelated JSON) for each report newer than the oldest failure.
        dataset = "json_extract(q.source_fields,'$[1]')"
        predicate = (r"\(" + re.escape(dataset) + r"=(\?\d+) AND r\.finished_at>\?\d+ AND "
                     + re.escape("json_extract(q.source_fields,'$[4]')") + r">=\?\d+\)")
        # Only infer the restriction for a pure disjunction of these exact
        # predicates. Unknown shapes still run with the original filter.
        if re.fullmatch(predicate + "(?: OR " + predicate + ")*", recovery[1:-1]):
            bindings = re.findall(predicate, recovery)
            candidates = candidates.replace(
                'WHERE r.finished_at>', 'WHERE ' + dataset + ' IN (' + ','.join(bindings) + ') AND r.finished_at>', 1)
    relation = """FROM source_candidates selected
        CROSS JOIN read_cache_quality j ON j.rowid=selected.rowid
        CROSS JOIN quality_reports r ON r.rowid=j.report_rowid"""
    return 'WITH source_candidates AS MATERIALIZED (' + candidates + ') ' + FROM.sub(relation, sql, count=1)
