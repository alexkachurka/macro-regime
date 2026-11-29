"""End-to-end database and HTTP smoke test. Requires Neon by default."""
import base64
import json
import os
import tempfile
import threading
import urllib.request
import uuid
from datetime import date
from http.server import ThreadingHTTPServer

import main

def run(sqlite=False):
    if not sqlite and not main.DB:
        raise SystemExit('DATABASE_URL missing; refusing SQLite fallback in Neon smoke test')
    if sqlite:
        main.DB=None
    main.init()
    key='__smoke_'+uuid.uuid4().hex
    day=date.today().isoformat()
    server=None
    try:
        with main.connect() as c:
            if not sqlite:
                version=c.execute('SELECT version()').fetchone()[0]
                assert 'PostgreSQL' in version, 'Expected PostgreSQL'
        print('PASS: database connection and schema ('+('SQLite' if sqlite else 'PostgreSQL')+')')
        main.persist(key,[(day,1.0)])
        main.persist(key,[(day,2.0)])
        raw,updated=main.load()
        assert raw[key]==[[day,2.0]] and key in updated
        print('PASS: observation insert, upsert, read and sync status')
        server=ThreadingHTTPServer(('127.0.0.1',0),main.Handler)
        t=threading.Thread(target=server.serve_forever,daemon=True)
        t.start()
        def get(path):
            req=urllib.request.Request('http://127.0.0.1:'+str(server.server_port)+path)
            if os.getenv('DASHBOARD_PASSWORD'):
                req.add_header('Authorization','Basic '+base64.b64encode(('macro:'+os.environ['DASHBOARD_PASSWORD']).encode()).decode())
            with urllib.request.urlopen(req,timeout=20) as resp:
                assert resp.status==200
                return resp.read()
        assert get('/health')==b'ok'
        assert b'Macro Regime' in get('/')
        payload=json.loads(get('/api/data'))
        assert payload['updated'][key]==updated[key]
        assert 'regimes' in payload and 'series' in payload and 'verdict' in payload
        print('PASS: /health, dashboard HTML, /api/data (database -> HTTP)')
    finally:
        if server:
            server.shutdown()
            server.server_close()
        with main.connect() as c:
            c.execute(main.sql('DELETE FROM observations WHERE series=?'),(key,))
            c.execute(main.sql('DELETE FROM sync_status WHERE series=?'),(key,))
    print('PASS: temporary test rows removed')

if __name__=='__main__':
    import sys
    if '--sqlite' in sys.argv:
        with tempfile.TemporaryDirectory() as tmp:
            main.SQLITE=os.path.join(tmp,'smoke.sqlite3')
            run(sqlite=True)
    else:
        run()
