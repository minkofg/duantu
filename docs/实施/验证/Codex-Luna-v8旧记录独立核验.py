"""Compare preserved old rows in read-only connections; never print row values."""
import json
import sqlite3
from pathlib import Path

root = Path(r'D:\ai\deepseek\毕业设计')
old = sqlite3.connect((root / 'backups/v8-before-migrate-import-20261031-153640.sqlite3').as_uri() + '?mode=ro', uri=True)
new = sqlite3.connect((root / 'db.sqlite3').as_uri() + '?mode=ro', uri=True)
tables = [r[0] for r in old.execute("select name from sqlite_master where type='table' and name not like 'sqlite_%'")]
results = []
allowed_changes = {'catalog_place', 'catalog_catalogstate'}
for table in tables:
    cols = [r[1] for r in old.execute(f'pragma table_info("{table}")')]
    if 'id' not in cols:
        continue
    names = ','.join('"' + x + '"' for x in cols)
    before = {r[cols.index('id')]: r for r in old.execute(f'select {names} from "{table}"')}
    after = {r[cols.index('id')]: r for r in new.execute(f'select {names} from "{table}"')}
    missing = [k for k in before if k not in after]
    changed = [k for k in before if k in after and before[k] != after[k]]
    if table == 'catalog_place':
        code_index = cols.index('code')
        assert all(before[k][code_index].startswith('CS-REAL-') for k in changed)
        for k in before:
            for name in ('id', 'code', 'kind'):
                assert before[k][cols.index(name)] == after[k][cols.index(name)]
    assert not missing, table
    assert not changed or table in allowed_changes, table
    results.append({'table': table, 'oldRows': len(before), 'currentRows': len(after), 'missingOldRows': len(missing), 'changedOldRows': len(changed)})

expected = {'CS-REAL-' + x for x in ['01','04','05','07','08','10','14','16','18','20','21','22','23','24','25','26','27','28','30','32']}
expected.add('CS-START-PRESET-01')
actual = {r[0] for r in new.execute("select code from catalog_place where is_synthetic=0 and is_enabled=1 and planning_allowed=1")}
assert actual == expected
excluded = []
for code in ('CS-REAL-29', 'CS-REAL-31'):
    pk, enabled, allowed = new.execute('select id,is_enabled,planning_allowed from catalog_place where code=?', (code,)).fetchone()
    count = new.execute('select count(*) from catalog_transportleg where from_place_id=? or to_place_id=?', (pk, pk)).fetchone()[0]
    assert not enabled and not allowed and count == 0
    excluded.append({'code': code, 'placeId': pk, 'enabled': bool(enabled), 'planningAllowed': bool(allowed), 'directedLegCount': count})
print(json.dumps({'oldRecordComparison': results, 'enabledRealAttractionCount': 20, 'excluded': excluded, 'result': 'passed'}, ensure_ascii=False, indent=2))
