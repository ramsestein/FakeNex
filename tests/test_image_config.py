"""Static checks of the Trino configuration, the image and the CI files (nothing here starts Trino or Docker).

The Trino behaviour itself (file-based access control, resource groups) is exercised by datanex_fake/trino_check.py in the CI
image job; these tests only guard the files' syntax and the invariants other files rely on."""
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ETC = ROOT / "trino" / "etc"


def java_regex_to_python(rx):
    """Named groups are written (?<name>...) in Java and (?P<name>...) in Python; the selectors use nothing else Java-specific."""
    return re.sub(r"\(\?<([A-Za-z][A-Za-z0-9]*)>", r"(?P<\1>", rx)


class TrinoConfigTests(unittest.TestCase):
    def test_json_files_parse(self):
        files = sorted(ETC.rglob("*.json"))
        self.assertTrue(files)
        for f in files:
            json.loads(f.read_text(encoding="utf-8"))

    def test_properties_have_full_line_comments_only(self):
        # Java properties: a "#" after a value is part of the value (for example "query.max-run-time=10m # x" would break Trino)
        for f in sorted(ETC.rglob("*.properties")):
            for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                self.assertRegex(s, r"^[A-Za-z0-9_.-]+=", "%s:%d" % (f.name, n))
                self.assertNotIn("#", s, "%s:%d: trailing comment" % (f.name, n))
                self.assertNotIn("\t", line, "%s:%d" % (f.name, n))

    def test_rules_deny_session_properties_and_system_runtime(self):
        rules = json.loads((ETC / "rules.json").read_text(encoding="utf-8"))
        self.assertEqual(rules["system_session_properties"], [{"allow": False}])
        self.assertEqual(rules["catalog_session_properties"], [{"allow": False}])
        self.assertEqual(rules["queries"], [{"allow": ["execute"]}])
        self.assertEqual({r["catalog"]: r["allow"] for r in rules["catalogs"]}, {"awsdatacatalog": "read-only", "system": "read-only"})

        def privileges(catalog, schema, table="t"):
            # file-based access control: the first table rule whose regexes all match fully decides
            for r in rules["tables"]:
                if all(re.fullmatch(r.get(k, ".*"), v) for k, v in (("catalog", catalog), ("schema", schema), ("table", table))):
                    return r["privileges"]
            return []

        self.assertIn("SELECT", privileges("awsdatacatalog", "datascope_gestor_prod", "labs"))
        for schema in ("jdbc", "metadata", "information_schema"):
            self.assertEqual(privileges("system", schema), ["SELECT"], schema)
        self.assertEqual(privileges("system", "runtime", "queries"), [])
        self.assertEqual(privileges("other", "x"), [])
        self.assertFalse({"INSERT", "DELETE", "UPDATE"} & {p for r in rules["tables"] for p in r["privileges"]})

    def test_resource_groups_use_a_bounded_set_of_user_buckets(self):
        cfg = json.loads((ETC / "resource-groups.json").read_text(encoding="utf-8"))
        root = cfg["rootGroups"][0]
        self.assertEqual((root["name"], root["hardConcurrencyLimit"], root["maxQueued"]), ("global", 4, 30))
        sub = root["subGroups"]
        self.assertEqual(len(sub), 1)
        for g in [root] + sub:
            self.assertTrue({"name", "softMemoryLimit", "hardConcurrencyLimit", "maxQueued"} <= set(g), g)
        self.assertLess(sub[0]["hardConcurrencyLimit"], root["hardConcurrencyLimit"])
        template = sub[0]["name"]

        def group_of(user):
            for s in cfg["selectors"]:
                m = re.fullmatch(java_regex_to_python(s.get("user", ".*")), user)
                if m:
                    variables = dict(m.groupdict(), USER=user)
                    for var in re.findall(r"\$\{(\w+)\}", s["group"]):
                        self.assertIn(var, variables, s)  # Trino refuses a selector with an unresolved variable
                    return re.sub(r"\$\{(\w+)\}", lambda v: variables[v.group(1)], s["group"])
            self.fail("no selector for %r" % user)

        for user, group in (("alumno-1a2b3c4d", "global.u_d"), ("fnx-check-7", "global.u_7"), ("practice", "global.u_e"),
                            ("fakenex-internal", "global.u_l"), ("Ana", "global.u_a"), ("ANA", "global.u_A"), ("x-", "global.u_"),
                            ("josé", "global.u_")):
            self.assertEqual(group_of(user), group, user)
            # the subgroup template expands to that last segment with the same variables
            self.assertTrue(re.fullmatch(re.sub(r"\\\$\\\{(\w+)\\\}", ".*", re.escape(template)), group.split(".")[1]), group)
        # whatever the user names, the number of subgroups is bounded (Trino never removes a group created from a template)
        names = {group_of("u%05d%s" % (i, c)) for i in range(50) for c in "0123456789abcdefXYZ-_.é"}
        self.assertLessEqual(len(names), 63)


class ImageAndCiTests(unittest.TestCase):
    def test_requirements_are_pinned(self):
        lines = [ln.strip() for ln in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertTrue(lines)
        for ln in lines:
            self.assertRegex(ln, r"^[A-Za-z0-9_.\-\[\]]+==[0-9][0-9A-Za-z.]*$", ln)

    def test_dockerfile_has_no_hard_coded_jdk_or_ignored_failures(self):
        text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertNotRegex(text, r"jdk-\d+\.\d+")
        self.assertNotIn("|| true", text)
        # the runtime stage installs the same pinned requirements as stage 1
        runtime = text.split("FROM python:3.11-slim-trixie", 1)[1]
        self.assertIn("pip install -r /tmp/requirements.txt", runtime)
        self.assertNotRegex(runtime, r'"(sqlglot|pyarrow|pandas|numpy)[><=]')
        # Docker strips comment lines inside a continued RUN; they would silently become part of nothing
        lines = text.splitlines()
        for i in range(1, len(lines)):
            self.assertFalse(lines[i].lstrip().startswith("#") and lines[i - 1].rstrip().endswith("\\"), i + 1)

    def test_dockerignore_excludes_nested_env_files(self):
        raw = (ROOT / ".dockerignore").read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))  # a BOM would turn the first line into a pattern
        patterns = raw.decode("utf-8").splitlines()
        for p in ("**/.env", "**/.env.*", ".env"):
            self.assertIn(p, patterns)

    # The two YAML files are read as text (comment lines dropped), not parsed: PyYAML is not a dependency of the project
    # (requirements.txt), and the CI tests job installs only that file.
    @staticmethod
    def _yaml_lines(path):
        return [ln for ln in path.read_text(encoding="utf-8").splitlines() if not ln.lstrip().startswith("#")]

    def test_compose_publishes_on_loopback_only(self):
        lines = self._yaml_lines(ROOT / "docker-compose.yml")
        # every port mapping in the file (a list item such as - "127.0.0.1:8080:8080" or - "8080:8080") is on loopback
        items = [m.group(1) for m in (re.match(r'\s*-\s*"?((?:[\d.]+:)?\d+:\d+)"?\s*$', ln) for ln in lines) if m]
        self.assertEqual(items, ["127.0.0.1:8080:8080"])

    def test_ci_fetch_loop_fails_the_step(self):
        lines = self._yaml_lines(ROOT / ".github" / "workflows" / "ci.yml")
        start = lines.index("  image:")  # the image job is the last one: it runs to the end of the file
        script = "\n".join(lines[start:])
        self.assertIn('curl -fsS "http://localhost:8080/$p" -o "/tmp/$p.txt" || exit 1', script)
        self.assertNotRegex(script, r"curl -fs\S* [^|\n]*&& test -s")

    def test_build_metastore_checks_readiness_and_table_count(self):
        text = (ROOT / "trino" / "build-metastore.sh").read_text(encoding="utf-8")
        self.assertIn('if [ -z "$ready" ]; then', text)
        self.assertIn("grep -c '^CREATE TABLE' /tmp/ddl.sql", text)
        self.assertIn('if [ "$tables" != "$expected" ]; then', text)


if __name__ == "__main__":
    unittest.main()
