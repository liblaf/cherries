# Copyright (c) 2026 liblaf
"""Exercise the repeated-digest case in artifact lineage."""

from pytest_codspeed import BenchmarkFixture

from liblaf.cherries._storage import resolve_lineage


def test_shared_artifact_lineage(benchmark: BenchmarkFixture) -> None:
    # Each run republishes the same input mesh alongside its results.
    mesh = {"sha256": "a" * 64, "size": 4096}
    records = {
        str(index): {
            "artifacts": {
                "inputs": {"mesh.vtu": mesh},
                "outputs": {"copy.vtu": mesh},
            }
        }
        for index in range(2000)
    }
    assert benchmark(resolve_lineage, records, ["0"]) == set(records)
