import base64
import hashlib
import http.client
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path

from alfred.store import Store


class DashboardWebTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"journal.db"
        self.secret=Path(tmp.name)/"password"
        self.password="fixture-password-only-0123456789-ABC"
        self.secret.write_text(self.password+"\n")
        self.env={"DATABASE_PATH":str(self.path),"DASHBOARD_PASSWORD_FILE":str(self.secret),
                  "DASHBOARD_DAILY_BUDGET_USD":"1.25"}
        self.auth="Basic "+base64.b64encode(("operator:"+self.password).encode()).decode()

    def test_configuration_requires_secret_and_valid_optional_budget(self):
        from alfred.dashboard_web import DashboardWebSettings
        settings=DashboardWebSettings.from_env(self.env)
        self.assertEqual(settings.daily_limit,Decimal("1.25"))
        self.assertNotIn(self.password,repr(settings))
        for changes in ({"DASHBOARD_PASSWORD_FILE":""},{"DASHBOARD_PASSWORD_FILE":str(self.path)},
                        {"DASHBOARD_DAILY_BUDGET_USD":"NaN"},{"DASHBOARD_DAILY_BUDGET_USD":"0"},
                        {"DASHBOARD_DAILY_BUDGET_USD":"1e100"}):
            with self.subTest(changes=changes),self.assertRaises(ValueError):
                DashboardWebSettings.from_env(self.env | changes)
        self.secret.write_text("short")
        with self.assertRaises(ValueError):
            DashboardWebSettings.from_env(self.env)

    def start(self):
        from alfred.dashboard_web import DashboardWebSettings, make_server
        server=make_server(DashboardWebSettings.from_env(self.env),host="127.0.0.1",port=0)
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join,5)
        self.addCleanup(server.shutdown)
        self.port=server.server_address[1]

    def request(self,path="/",method="GET",auth=None):
        conn=http.client.HTTPConnection("127.0.0.1",self.port,timeout=5)
        try:
            headers={} if auth is None else {"Authorization":auth}
            conn.request(method,path,headers=headers)
            response=conn.getresponse()
            return response.status,dict(response.getheaders()),response.read().decode()
        finally:
            conn.close()

    def test_authentication_and_hardened_read_only_routes(self):
        with Store(self.path):
            self.start()
            for auth in (None,"Basic invalid","Basic "+base64.b64encode(b"operator:wrong").decode()):
                code,headers,body=self.request(auth=auth)
                self.assertEqual(code,401)
                self.assertIn("Basic",headers["WWW-Authenticate"])
                self.assertNotIn("Historical paper",body)
            code,headers,body=self.request(auth=self.auth)
            self.assertEqual(code,200)
            self.assertIn("Historical paper journal only",body)
            self.assertIn('http-equiv="refresh"',body)
            self.assertIn("no-store",headers["Cache-Control"])
            self.assertIn("frame-ancestors 'none'",headers["Content-Security-Policy"])
            self.assertEqual(headers["X-Content-Type-Options"],"nosniff")
            self.assertNotIn(self.password,body)
            self.assertEqual(self.request(method="HEAD",auth=self.auth)[2],"")
            self.assertEqual(self.request(method="POST",auth=self.auth)[0],405)
            self.assertEqual(self.request("/data/alfred.db",auth=self.auth)[0],404)
            self.assertEqual(self.request("/?secret=1",auth=self.auth)[0],404)
            self.assertEqual(self.request("/healthz")[2],"ok\n")

    def test_new_committed_data_visible_without_database_mutation(self):
        with Store(self.path) as store:
            self.start()
            self.assertNotIn("fresh research",self.request(auth=self.auth)[2])
            with store.connection:
                store.connection.execute("CREATE TABLE agent_cycles (cycle_id TEXT, status TEXT, summary TEXT, started_at TEXT, finished_at TEXT)")
                store.connection.execute("INSERT INTO agent_cycles VALUES ('cycle','completed','fresh research <script>','2026-01-01T00:00:00+00:00','2026-01-01T00:00:01+00:00')")
            before=store.connection.total_changes
            code,headers,body=self.request(auth=self.auth)
            self.assertEqual(code,200)
            self.assertIn("fresh research &lt;script&gt;",body)
            self.assertNotIn("<script>",body)
            self.assertEqual(store.connection.total_changes,before)
            self.assertEqual(store.connection.execute("SELECT count(*) FROM agent_cycles").fetchone()[0],1)

    def test_unavailable_database_is_generic_and_never_created(self):
        self.start()
        code,headers,body=self.request(auth=self.auth)
        self.assertEqual(code,503)
        self.assertEqual(body,"Dashboard unavailable\n")
        self.assertNotIn(str(self.path),body)
        self.assertFalse(self.path.exists())
