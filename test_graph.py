import gzip
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rpm_graph import FIXTURES, create_app, parse_repodata


class ParserTests(unittest.TestCase):
    def test_primary_xml_includes_real_rpm_entry_names_and_isolated_packages(self):
        graph = parse_repodata(FIXTURES / "runtime.xml")
        self.assertEqual(set(graph["demo-app"]), {"demo-lib", "pkgconfig(zlib)"})
        self.assertIn("demo-leaf", graph)
        self.assertEqual(len(graph["demo-leaf"]), 0)

    def test_gzip_and_xml_are_equivalent_without_relying_on_a_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "repodata"
            file.write_bytes(gzip.compress((FIXTURES / "build.xml").read_bytes()))
            graph = parse_repodata(file)
        self.assertEqual(set(graph.edges), {("demo-app", "demo-compiler")})

    def test_legacy_competition_format_is_still_supported(self):
        data = b"""<metadata xmlns="http://linux.duke.edu/metadata/common">
        <package><name>old</name><requires><reqname>dep</reqname></requires></package>
        </metadata>"""
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "legacy.xml"
            file.write_bytes(data)
            self.assertEqual(set(parse_repodata(file).edges), {("old", "dep")})

    def test_explicit_https_source_is_read_without_a_live_repository(self):
        sample = gzip.compress((FIXTURES / "build.xml").read_bytes())
        with patch("rpm_graph.urlopen", return_value=BytesIO(sample)) as download:
            graph = parse_repodata("https://example.invalid/primary.xml.gz")
        download.assert_called_once_with("https://example.invalid/primary.xml.gz", timeout=20)
        self.assertIn("demo-compiler", graph["demo-app"])

    def test_rejects_repodata_index_instead_of_silently_serving_empty_graph(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "repomd.xml"
            file.write_text('<repomd xmlns="http://linux.duke.edu/metadata/repo"/>')
            with self.assertRaisesRegex(ValueError, "primary metadata"):
                parse_repodata(file)


class RouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch("rpm_graph.urlopen", side_effect=AssertionError("unexpected network")):
            cls.client = create_app().test_client()

    def test_runtime_graph_sorted_transitive_requirements(self):
        res = self.client.get("/graph/runtime/demo-app")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json(), {
            "package": "demo-app",
            "dependencies": ["demo-base", "demo-leaf", "demo-lib", "pkgconfig(zlib)"],
        })

    def test_build_uses_separate_source(self):
        res = self.client.get("/graph/build/demo-app")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["dependencies"], ["demo-compiler"])

    def test_visual_returns_directed_two_hop_dot(self):
        res = self.client.get("/visual/runtime/demo-app")
        self.assertEqual(res.status_code, 200)
        dot = res.get_json()["dot"]
        self.assertTrue(dot.startswith("digraph "))
        self.assertIn('"demo-app" -> "pkgconfig(zlib)";', dot)
        self.assertIn('"demo-lib" -> "demo-base";', dot)
        self.assertNotIn("demo-leaf", dot)
        self.assertNotIn("demo-compiler", dot)

    def test_build_visual_and_leaf(self):
        self.assertIn('"demo-app" -> "demo-compiler";',
                      self.client.get("/visual/build/demo-app").get_json()["dot"])
        self.assertEqual(self.client.get("/graph/build/demo-compiler").get_json()["dependencies"], [])
        self.assertIn('"demo-compiler";',
                      self.client.get("/visual/build/demo-compiler").get_json()["dot"])

    def test_reverse_impact_reports_direct_and_transitive_consumers(self):
        res = self.client.get("/impact/runtime/demo-leaf")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json(), {
            "package": "demo-leaf", "dependents": [
                {"package": "demo-base", "distance": 1},
                {"package": "demo-lib", "distance": 2},
                {"package": "demo-app", "distance": 3},
            ],
        })

    def test_reverse_impact_understands_capabilities_roots_and_build_graph(self):
        for path, parents in (("runtime/pkgconfig(zlib)", ["demo-app"]),
                              ("build/demo-compiler", ["demo-app"]), ("runtime/demo-app", [])):
            with self.subTest(path=path):
                res = self.client.get("/impact/" + path)
                self.assertEqual(res.status_code, 200)
                self.assertEqual(res.get_json()["dependents"],
                                 [{"package": name, "distance": 1} for name in parents])
        self.assertEqual(self.client.get("/impact/build/demo-leaf").status_code, 404)

    def test_reverse_impact_cycles_and_diamond_have_unique_shortest_distances(self):
        xml = """<metadata xmlns="http://linux.duke.edu/metadata/common">
        <package><name>root</name><requires><reqname>left</reqname><reqname>right</reqname></requires></package>
        <package><name>right</name><requires><reqname>target</reqname></requires></package>
        <package><name>left</name><requires><reqname>target</reqname></requires></package>
        <package><name>target</name><requires><reqname>root</reqname><reqname>target</reqname></requires></package>
        </metadata>"""
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "cycle.xml"
            source.write_text(xml)
            res = create_app(runtime=source).test_client().get("/impact/runtime/target")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["dependents"], [
            {"package": "left", "distance": 1},
            {"package": "right", "distance": 1},
            {"package": "root", "distance": 2},
        ])

    def test_unknown_type_or_package_returns_json_404_on_all_routes(self):
        for route in ("graph", "visual", "impact"):
            for name, error in (("bad/demo-app", "Unknown graph type"),
                                ("build/missing", "Package not found")):
                with self.subTest(route=route, name=name):
                    res = self.client.get(f"/{route}/{name}")
                    self.assertEqual(res.status_code, 404)
                    self.assertEqual(res.get_json(), {"error": error})


if __name__ == "__main__":
    unittest.main()
