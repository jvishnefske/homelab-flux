"""Regression checks for the edge substitution inventory in validate.sh."""

import subprocess
from pathlib import Path


def test_edge_inventory_ignores_defaults_but_requires_plain_variables(tmp_path):
    repo = tmp_path
    (repo / "apps/vishnefske").mkdir(parents=True)
    (repo / "infrastructure").mkdir()
    (repo / "scripts").mkdir()
    (repo / "apps/vishnefske/site.yaml").write_text(
        "a: ${REQUIRED}\nb: ${OPTIONAL:-default}\n"
    )
    (repo / "apps/vishnefske/aluda.yaml").write_text("")
    variables = repo / "scripts/ci-cluster-vars.env"
    script = (Path(__file__).resolve().parents[1] / "validate.sh").read_text()
    section = (
        script.split("# Required edge variables must be supplied;", 1)[1]
        .split("\n", 1)[1]
        .split("\n\n", 1)[0]
    )

    def run():
        return subprocess.run(
            [
                "bash",
                "-c",
                "repo=$1; status=0\n" + section + '\nexit "$status"',
                "test",
                str(repo),
            ],
            capture_output=True,
            text=True,
        )

    variables.write_text("REQUIRED=value\n")
    assert run().returncode == 0
    variables.write_text("")
    result = run()
    assert result.returncode == 1
    assert "${REQUIRED}" in result.stdout
