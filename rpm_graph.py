"""Explore package requirements in two trusted RPM primary-metadata sources."""

import argparse
import gzip
import json
from contextlib import contextmanager
from io import BufferedReader
from pathlib import Path
from urllib.request import urlopen
import xml.etree.ElementTree as ET

from flask import Flask, jsonify
import networkx as nx


FIXTURES = Path(__file__).resolve().parent / "fixtures"
COMMON = "{http://linux.duke.edu/metadata/common}"
RPM = "{http://linux.duke.edu/metadata/rpm}"


@contextmanager
def open_metadata(source):
    """Open local XML/gzip, or a trusted HTTPS URL explicitly set at startup."""
    if str(source).startswith("https://"):
        stream = urlopen(str(source), timeout=20)
    else:
        stream = Path(source).open("rb")
    with stream, BufferedReader(stream) as buffered:
        if buffered.peek(2).startswith(b"\x1f\x8b"):
            with gzip.GzipFile(fileobj=buffered) as xml:
                yield xml
        else:
            yield buffered


def parse_repodata(source):
    graph = nx.DiGraph()
    with open_metadata(source) as xml:
        events = ET.iterparse(xml, events=("start", "end"))
        _, root = next(events)
        if root.tag != COMMON + "metadata":
            raise ValueError("expected RPM primary metadata")
        for event, pkg in events:
            if event != "end" or pkg.tag != COMMON + "package":
                continue
            name = (pkg.findtext(COMMON + "name") or "").strip()
            if not name:
                raise ValueError("package without a name")
            graph.add_node(name)
            requires = pkg.findall(f"{COMMON}format/{RPM}requires/{RPM}entry")
            for entry in requires:
                dep = (entry.get("name") or "").strip()
                if dep:
                    graph.add_edge(name, dep)
            # Also accept the older competition example's requires/reqname form.
            for req in pkg.findall(f".//{COMMON}requires/{COMMON}reqname"):
                if req.text and req.text.strip():
                    graph.add_edge(name, req.text.strip())
            root.remove(pkg)
    return graph


def graph_dot(graph, package):
    """Return DOT text, not an image; no Graphviz executable is needed."""
    nearby = nx.single_source_shortest_path_length(graph, package, cutoff=2)
    subgraph = graph.subgraph(nearby)
    # Quoted node IDs keep capability names such as pkgconfig(zlib) intact.
    def quoted(name):
        return json.dumps(name, ensure_ascii=False)

    lines = ["digraph dependencies {"]
    lines.extend(f"  {quoted(node)};" for node in sorted(subgraph))
    lines.extend(f"  {quoted(a)} -> {quoted(b)};" for a, b in sorted(subgraph.edges))
    return "\n".join([*lines, "}"])


def create_app(runtime=FIXTURES / "runtime.xml", build=FIXTURES / "build.xml"):
    graphs = {"runtime": parse_repodata(runtime), "build": parse_repodata(build)}
    app = Flask(__name__)

    def lookup(kind, package):
        if kind not in graphs:
            return None, (jsonify(error="Unknown graph type"), 404)
        if package not in graphs[kind]:
            return None, (jsonify(error="Package not found"), 404)
        return graphs[kind], None

    @app.get("/graph/<graph_type>/<pkg>")
    def get_deps(graph_type, pkg):
        graph, error = lookup(graph_type, pkg)
        if error is not None:
            return error
        return jsonify(package=pkg, dependencies=sorted(nx.descendants(graph, pkg)))

    @app.get("/impact/<graph_type>/<pkg>")
    def get_impact(graph_type, pkg):
        """Show recorded consumers, nearest first, without copying the graph."""
        graph, error = lookup(graph_type, pkg)
        if error is not None:
            return error
        distances = nx.single_target_shortest_path_length(graph, pkg)
        dependents = [
            {"package": name, "distance": distance}
            for name, distance in sorted(distances.items(), key=lambda item: (item[1], item[0]))
            if distance > 0
        ]
        return jsonify(package=pkg, dependents=dependents)

    @app.get("/visual/<graph_type>/<pkg>")
    def get_dot(graph_type, pkg):
        graph, error = lookup(graph_type, pkg)
        if error is not None:
            return error
        return jsonify(dot=graph_dot(graph, pkg))

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", default=FIXTURES / "runtime.xml")
    parser.add_argument("--build", default=FIXTURES / "build.xml")
    parser.add_argument("--port", type=int, default=5000)
    args = parser.parse_args()
    try:
        app = create_app(args.runtime, args.build)
    except (OSError, EOFError, ValueError, ET.ParseError) as error:
        parser.exit(1, f"Could not load RPM metadata: {error}\n")
    app.run(host="127.0.0.1", port=args.port)
