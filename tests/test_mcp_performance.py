import json
import os
import shutil
import subprocess
import sys
from unittest.mock import patch

import duckdb
import test_ulasim_mcp as mcp_tests

db = mcp_tests.db
server = mcp_tests.load_server()
metrics = server.metrics


def test_direct_tools_defer_mcp_import():
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; from ulasim_mcp import server; "
                "assert 'mcp' not in sys.modules; "
                "assert server.server is server.server"
            ),
        ],
        check=True,
    )


def test_reuse_station_index_until_inputs_change(db, tmp_path, monkeypatch):
    contract = tmp_path / "metrics.toml"
    shutil.copyfile(metrics.CONTRACT_PATH, contract)
    monkeypatch.setattr(metrics, "CONTRACT_PATH", contract)
    with patch.object(server, "_stations", wraps=server._stations) as scan:
        first = server.istasyon_bul("Taksim")["sonuclar"][0]
        first["hatlar"].clear()
        assert server.istasyon_bul("Taksim")["sonuclar"][0]["hatlar"] == ["M2"]
        server.istasyon_bul("yenikapi")
        assert scan.call_count == 1
        other = tmp_path / "other.duckdb"
        shutil.copy2(db, other)
        monkeypatch.setenv("ULASIM_DB", str(other))
        server.istasyon_bul("Taksim")
        assert scan.call_count == 2
        stamp = other.stat().st_mtime_ns
        os.utime(other, ns=(stamp, stamp + 2_000_000_000))
        server.istasyon_bul("Taksim")
        assert scan.call_count == 3
        with duckdb.connect(str(other)) as con:
            con.execute("UPDATE marts.fct_station_daily SET line_name = ?", ["Yeni"])
        os.utime(other, ns=(stamp, stamp + 2_000_000_000))
        assert other.stat().st_size != db.stat().st_size
        assert server.istasyon_bul("Taksim")["sonuclar"][0]["hatlar"] == ["Yeni"]
        assert scan.call_count == 4
        assert "tablolar" in server.sema()
        original = contract.stat()
        content = contract.read_bytes()
        contract.write_bytes(b"[" + content[1:])
        os.utime(contract, ns=(original.st_atime_ns, original.st_mtime_ns))
        assert server.sema()["hata_turu"] == "sozlesme"
        server.istasyon_bul("Taksim")
        assert scan.call_count == 5
        contract.write_text("invalid = [", encoding="utf-8")
        assert server.sema()["hata_turu"] == "sozlesme"
        server.istasyon_bul("Taksim")
        assert scan.call_count == 6


def test_publish_replaces_scope_version_rows_and_guard(db, tmp_path):
    old = server.sema()
    old["tablolar"].clear()
    assert server.sema()["tablolar"]
    query = "SELECT count(*) FROM marts.fct_station_daily"
    assert server.sorgu(query)["satirlar"] == [[5]]
    replacement = tmp_path / "next.duckdb"
    shutil.copyfile(db, replacement)
    with duckdb.connect(str(replacement)) as con:
        con.execute(
            "DELETE FROM marts.fct_station_daily WHERE ride_date < ?", ["2024-01-01"]
        )
        con.execute("""
            CREATE TABLE marts.dim_source_version AS
            SELECT 'rail_station_daily' AS dataset, 'r' AS resource_id,
                   NULL AS source_month, 'hash' AS source_sha256,
                   NULL AS stored_sha256, now() AS ingested_at
        """)
    replacement.replace(db)
    new = server.sema()
    assert new["kapsam"]["min"] == "2024-01-01"
    assert old["veri_surumu"] is None
    result = server.sorgu(query)
    assert result["satirlar"] == [[4]]
    assert result["veri_surumu"] == new["veri_surumu"]["kimlik"]
    with duckdb.connect(str(db)) as con:
        con.execute("CREATE VIEW main.forbidden AS SELECT 1")
    assert server.sorgu(query)["hata_turu"] == "sozlesme"


def test_metadata_reused_but_select_runs_each_time(db):
    with (
        patch.object(server, "load_contract", wraps=server.load_contract) as load,
        patch.object(server, "_data_version", wraps=server._data_version) as version,
    ):
        server.sema()["uyarilar"].clear()
        assert server.sema()["uyarilar"]
        assert server.sorgu("SELECT 1")["satirlar"] == [[1]]
        assert server.sorgu("SELECT 2")["satirlar"] == [[2]]
        assert load.call_count == 1
        assert version.call_count == 1


def test_skip_impossible_matches_but_keep_threshold(db):
    with patch.object(server.SequenceMatcher, "ratio", return_value=0) as ratio:
        assert server.istasyon_bul("zzzz") == {"sonuclar": []}
        ratio.assert_not_called()
    assert server.istasyon_bul("tasx")["sonuclar"][0]["skor"] == 0.6


def test_truncation_does_not_reencode_prefixes(db, monkeypatch):
    expected = [['a"b', [i]] for i in range(12)]
    budget = len(json.dumps(expected, ensure_ascii=False))
    monkeypatch.setenv("ULASIM_YANIT_KARAKTER_SINIRI", str(budget))
    with patch.object(server.json, "dumps", wraps=json.dumps) as dumps:
        result = server.sorgu("""SELECT 'a"b', [i] FROM range(100) t(i) ORDER BY i""")
    assert result["satirlar"] == expected
    assert result["kesilme_nedeni"] == "karakter_siniri"
    assert sum(isinstance(call.args[0][0], list) for call in dumps.call_args_list) <= 1
