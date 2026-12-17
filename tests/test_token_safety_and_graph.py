import json
import os
import sqlite3
import tempfile
import unittest

from tests.helpers import make_sample_project  # noqa: F401  (sets sys.path)

from xzagent.graph import neighbors
from xzagent.index import build_index, connect
from xzagent.mcp_server import Server


def _write_files(root, mapping):
    for rel, content in mapping.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)


def _create_sqlite(path, ddl_statements):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path)
    try:
        for stmt in ddl_statements:
            con.execute(stmt)
        con.commit()
    finally:
        con.close()


class TestTokenSafetyAndGraph(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_sample_project(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_collect_db_schema_honors_xzagentignore_and_gitignore(self):
        _write_files(self.root, {
            ".xzagentignore": "data/\nbackups/\n",
            "data/tenants/t1/migrations/0001_init.py": (
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    operations = [migrations.CreateModel(name='IgnoredMig', fields=[('id', models.AutoField(primary_key=True))])]\n"
            ),
        })
        _create_sqlite(
            os.path.join(self.root, "data/tenants/t1.sqlite3"),
            ["CREATE TABLE tenant_only_tbl (id INTEGER PRIMARY KEY)"],
        )
        _create_sqlite(
            os.path.join(self.root, "backups/old.sqlite3"),
            ["CREATE TABLE backup_only_tbl (id INTEGER PRIMARY KEY)"],
        )
        _create_sqlite(
            os.path.join(self.root, "active/main.sqlite3"),
            ["CREATE TABLE active_tbl (id INTEGER PRIMARY KEY)"],
        )
        db = build_index(self.root)
        con = connect(db)
        try:
            sources = {r["source"] for r in con.execute("SELECT DISTINCT source FROM db_tables").fetchall()}
            names = {r["name"] for r in con.execute("SELECT DISTINCT name FROM db_tables").fetchall()}
        finally:
            con.close()
        self.assertIn("active/main.sqlite3", sources)
        self.assertIn("shop/migrations/0001_initial.py", sources)
        self.assertNotIn("data/tenants/t1.sqlite3", sources)
        self.assertNotIn("backups/old.sqlite3", sources)
        self.assertNotIn("data/tenants/t1/migrations/0001_init.py", sources)
        self.assertIn("active_tbl", names)
        self.assertNotIn("tenant_only_tbl", names)
        self.assertNotIn("backup_only_tbl", names)
        self.assertNotIn("IgnoredMig", names)

    def test_mcp_db_schema_dedupes_filters_and_caps(self):
        ddl = [
            "CREATE TABLE accounts (id INTEGER PRIMARY KEY, code TEXT)",
            "CREATE TABLE invoices (id INTEGER PRIMARY KEY, account_id INTEGER REFERENCES accounts(id))",
        ]
        _create_sqlite(os.path.join(self.root, "primary.sqlite3"), ddl)
        _create_sqlite(os.path.join(self.root, "tenant_clone.sqlite3"), ddl)
        # Create 60 extra tables to exercise default limit=50 truncation
        many_ddl = [f"CREATE TABLE extra_tbl_{i:02d} (id INTEGER PRIMARY KEY, val TEXT)" for i in range(60)]
        _create_sqlite(os.path.join(self.root, "many.sqlite3"), many_ddl)

        srv = Server(self.root)
        try:
            # Default call caps at 50 and marks truncated=True
            capped = json.loads(srv.call("db_schema", {}))
            self.assertTrue(capped["truncated"])
            self.assertEqual(capped["shown"], 50)
            self.assertGreater(capped["total_tables"], 60)

            # Dedupe keeps only 1 copy of 'invoices' across primary & tenant_clone
            inv_deduped = json.loads(srv.call("db_schema", {"table": "invoices", "limit": 0}))
            self.assertEqual(len(inv_deduped), 1)
            self.assertEqual(inv_deduped[0]["name"], "invoices")

            # Source filter applies BEFORE dedupe, so targeting tenant_clone finds it
            inv_clone = json.loads(srv.call("db_schema", {"table": "inv*", "source": "tenant_clone"}))
            self.assertEqual(len(inv_clone), 1)
            self.assertEqual(inv_clone[0]["source"], "tenant_clone.sqlite3")

            # dedupe=False returns both copies
            inv_all = json.loads(srv.call("db_schema", {"table": "invoices", "dedupe": False, "limit": 0}))
            self.assertEqual(len(inv_all), 2)

            # names_only returns compact counts without full column lists
            compact = json.loads(srv.call("db_schema", {"table": "invoices", "names_only": True}))
            self.assertEqual(compact["shown"], 1)
            self.assertEqual(compact["tables"][0]["column_count"], 2)
            self.assertEqual(compact["tables"][0]["fk_count"], 1)
        finally:
            srv.close()

    def test_mcp_context_pack_omits_map_by_default_and_honors_filters(self):
        srv = Server(self.root)
        try:
            pack_slim = srv.call("context_pack", {"task": "login authentication", "only_ext": ".py"})
            self.assertNotIn("## Repo map", pack_slim)
            # Auto no_tests skips app/test_auth.py when task doesn't ask for tests
            self.assertNotIn("app/test_auth.py", pack_slim)
            self.assertIn("app/auth.py", pack_slim)
            self.assertIn("Linked: app/main.py", pack_slim)

            # Explicit no_tests=False or test-related task keeps test_auth.py
            pack_with_test = srv.call("context_pack", {"task": "login authentication", "no_tests": False})
            self.assertIn("app/test_auth.py", pack_with_test)

            pack_test_intent = srv.call("context_pack", {"task": "fix test_login pytest failure"})
            self.assertIn("app/test_auth.py", pack_test_intent)

            pack_no_links = srv.call("context_pack", {"task": "login authentication", "include_links": False})
            self.assertNotIn("Linked:", pack_no_links)

            pack_with_map = srv.call("context_pack", {"task": "login authentication", "include_map": True})
            self.assertIn("## Repo map", pack_with_map)
        finally:
            srv.close()

    def test_context_pack_smart_hunks_line_numbers_and_total_budget(self):
        # Build a large file (> 4,000 chars) whose target function sits near the bottom
        chunks = [f"def noop_{i:03d}(x):\n    return x + {i}\n\n" for i in range(45)]
        chunks.append(
            "def reconcile_foreign_ledger(entry, rate):\n"
            "    amount = entry * rate\n"
            "    return round(amount, 2)\n"
        )
        _write_files(self.root, {"app/large_ledger.py": "".join(chunks)})

        srv = Server(self.root)
        try:
            pack = srv.call("context_pack", {
                "task": "reconcile_foreign_ledger",
                "only_ext": ".py",
                "max_chars": 900,
                "top_k": 2,
            })
            # Matched symbol surfaces in outline even though it is #46 in file
            self.assertIn("Symbols: function reconcile_foreign_ledger", pack)
            # Targeted hunk reaches the bottom function with line numbers and omission note
            self.assertIn("| def reconcile_foreign_ledger", pack)
            self.assertIn("# ... (lines 1-", pack)
            self.assertNotIn("def noop_000", pack)

            # Total budget cap omits overflow excerpts gracefully
            tight = srv.call("context_pack", {
                "task": "login",
                "only_ext": ".py",
                "top_k": 5,
                "max_chars": 400,
                "max_total_chars": 250,
            })
            self.assertIn("*(excerpt omitted: pack budget reached)*", tight)
        finally:
            srv.close()

    def test_context_pack_lists_all_linked_neighbors_without_cap(self):
        hub_files = {
            f"app/dep_{i:02d}.py": f"def dep_fn_{i:02d}():\n    return {i}\n"
            for i in range(8)
        }
        hub_files["app/hub_module.py"] = (
            "".join(f"from app.dep_{i:02d} import dep_fn_{i:02d}\n" for i in range(8))
            + "\ndef run_hub_pipeline():\n    return 1\n"
        )
        _write_files(self.root, hub_files)

        srv = Server(self.root)
        try:
            pack = srv.call("context_pack", {
                "task": "run_hub_pipeline",
                "only_ext": ".py",
                "top_k": 1,
            })
            for i in range(8):
                self.assertIn(f"app/dep_{i:02d}.py", pack)
        finally:
            srv.close()

    def test_js_ts_alias_and_index_imports(self):
        _write_files(self.root, {
            "frontend/tsconfig.json": '{"compilerOptions": {"paths": {"@/*": ["./src/*"]}}}\n',
            "frontend/src/utils/format.ts": "export function formatMoney(v: number) { return String(v); }\n",
            "frontend/src/components/Button/index.tsx": "export function Button() { return null; }\n",
            "frontend/src/pages/Home.tsx": (
                "import { formatMoney } from '@/utils/format';\n"
                "import { Button } from '@/components/Button';\n"
                "export function Home() { return formatMoney(1); }\n"
            ),
        })
        db = build_index(self.root)
        con = connect(db)
        try:
            imports = {x["other"] for x in neighbors(con, "frontend/src/pages/Home.tsx") if x["kind"] == "import"}
        finally:
            con.close()
        self.assertIn("frontend/src/utils/format.ts", imports)
        self.assertIn("frontend/src/components/Button/index.tsx", imports)

    def test_generic_call_edges_suppressed_and_valid_edges_deduped(self):
        _write_files(self.root, {
            "pkg/views.py": "def get(req):\n    return req\n",
            "pkg/helpers.py": "def compute_tax(x):\n    return x * 0.15\n",
            "pkg/caller.py": (
                "from pkg.helpers import compute_tax\n"
                "def run(d):\n"
                "    a = d.get('x')\n"
                "    b = d.get('y')\n"
                "    return compute_tax(1) + compute_tax(2)\n"
            ),
        })
        db = build_index(self.root)
        con = connect(db)
        try:
            edges = con.execute(
                "SELECT from_file, to_file, kind, label FROM edges WHERE from_file='pkg/caller.py' AND kind='call'"
            ).fetchall()
        finally:
            con.close()
        labels = [e["label"] for e in edges]
        self.assertNotIn("get", labels)
        self.assertEqual(labels.count("compute_tax"), 1)

    def test_mcp_server_refreshes_on_file_changes(self):
        srv = Server(self.root, refresh_interval=0.0)
        try:
            before = json.loads(srv.call("find_files", {"task": "compute_vat_amount"}))
            self.assertFalse(any(p == "app/billing.py" for p, _, _ in before))
            _write_files(self.root, {
                "app/billing.py": "def compute_vat_amount(total):\n    return total * 0.15\n",
            })
            after = json.loads(srv.call("find_files", {"task": "compute_vat_amount"}))
            self.assertTrue(any(p == "app/billing.py" for p, _, _ in after))
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()
