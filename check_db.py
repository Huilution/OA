import sqlite3
conn = sqlite3.connect(r'F:\TassemData\tassem.db')
cursor = conn.cursor()

cursor.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
tables = [r[0] for r in cursor.fetchall()]
print('=== 所有表 ===')
for t in tables:
    print(t)

print('\n=== feeds表结构 ===')
cursor.execute('PRAGMA table_info(feeds)')
for col in cursor.fetchall():
    print(col)

print('\n=== 引用feeds的表(外键) ===')
for t in tables:
    try:
        cursor.execute(f'PRAGMA foreign_key_list({t})')
        fks = cursor.fetchall()
        for fk in fks:
            if fk[2] == 'feeds':
                print(f'{t}: {fk}')
    except:
        pass

print('\n=== feed相关表 ===')
for t in tables:
    if 'feed' in t.lower():
        print(f'\n--- {t} ---')
        cursor.execute(f'PRAGMA table_info({t})')
        for col in cursor.fetchall():
            print(col)

conn.close()
