"""İstanbul ulaşım verileri için salt okunur, stdio tabanlı MCP sunucusu."""

import hashlib
import json
import math
import os
import re
import sys
import threading
import time
from collections.abc import Callable
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from difflib import SequenceMatcher
from functools import cache, lru_cache
from pathlib import Path
from typing import Any

import duckdb

SORGU_BELLEK_SINIRI = "2GiB"
YANIT_BOYUTU_IPUCU = "Sonuç karakter bütçesini aştı; sütunları azaltın, toplulaştırın ya da filtreyi daraltın."
KAYNAK_IPUCU = "Tarih aralığını daraltın ya da önce toplulaştırın."

# Direct stdio execution must also find the shared repository-local loader.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ulasim_mcp import metrics
from ulasim_mcp.metrics import load_contract


def _error(message: str, kind: str, hint: str | None = None) -> dict[str, Any]:
    return {"hata": message, "hata_turu": kind, "ipucu": hint}


def _exception_error(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, duckdb.ParserException):
        return _error(
            str(exc),
            "sql_ayristirma",
            "Tek bir DuckDB SELECT ifadesi yazın; noktalı virgülle birden çok ifade göndermeyin.",
        )
    if isinstance(exc, (duckdb.BinderException, duckdb.CatalogException)):
        return _error(
            str(exc),
            "sql_baglama",
            "Tablo ve kolon adlarını önce `sema` ile kontrol edin; yalnız `marts` şeması vardır.",
        )
    if isinstance(exc, duckdb.OutOfMemoryException):
        return _error(str(exc), "bellek", KAYNAK_IPUCU)
    return _error(str(exc), "diger")


def database_path() -> Path:
    """ULASIM_DB yoksa çalışma dizininden bağımsız depo yolunu döndürür."""
    configured = os.environ.get("ULASIM_DB")
    return (
        Path(configured)
        if configured is not None
        else Path(__file__).resolve().parents[1] / "data" / "ulasim_analysis.duckdb"
    )


type StationIndex = list[tuple[set[str], dict[str, Any]]]


class _Snapshot:
    groups: StationIndex | None = None
    schema: dict[str, Any] | None = None
    version: dict[str, Any] | None

    def data_version(self, con: duckdb.DuckDBPyConnection) -> dict[str, Any] | None:
        # None is a valid result for older publications.
        if not hasattr(self, "version"):
            self.version = _data_version(con)
        return self.version


def _file_key(path: Path) -> tuple:
    stat = path.stat()
    return (
        str(path.absolute()),
        stat.st_dev,
        stat.st_ino,
        stat.st_mtime_ns,
        stat.st_size,
    )


@lru_cache(maxsize=1)
def _snapshot(db_key: tuple, contract_key: tuple) -> _Snapshot:
    return _Snapshot()


def _with_connection(
    action: Callable[[duckdb.DuckDBPyConnection, _Snapshot], dict[str, Any]],
) -> dict[str, Any]:
    try:
        path = database_path()
        try:
            db_key = _file_key(path)
        except OSError:
            db_key = None
        con = duckdb.connect(
            str(path),
            read_only=True,
            config={
                "enable_external_access": False,
                "lock_configuration": True,
                "threads": 2,
                "memory_limit": SORGU_BELLEK_SINIRI,
            },
        )
    except (duckdb.Error, OSError, ValueError) as exc:
        return _error(
            "Veritabanı şu an kullanılamıyor (güncelleniyor olabilir): "
            + str(exc)
            + ". Analiz kopyasını üretin: uv run python tools/publish_analysis_db.py",
            "baglanti",
        )
    try:
        with con:
            schemas = con.execute(
                """
                SELECT schema_name FROM duckdb_tables()
                WHERE database_name = current_database()
                  AND schema_name <> ? AND NOT internal
                UNION ALL
                SELECT schema_name FROM duckdb_views()
                WHERE database_name = current_database()
                  AND NOT internal
                """,
                ["marts"],
            ).fetchall()
            if any(schema != "marts" for (schema,) in schemas):
                return _error(
                    "Bu veritabanı yalnız marts şemasını içermelidir. "
                    "Analiz kopyasını üretin: uv run python tools/publish_analysis_db.py",
                    "sozlesme",
                )
            # Views may be volatile. Only reuse data from stable, materialized copies.
            snapshot = _Snapshot()
            try:
                if not schemas and db_key is not None and db_key == _file_key(path):
                    contract = metrics.CONTRACT_PATH
                    snapshot = _snapshot(
                        db_key, (_file_key(contract), contract.read_bytes())
                    )
            except OSError:
                pass
            return action(con, snapshot)
    except (duckdb.Error, ValueError) as exc:
        return _exception_error(exc)


def _json_value(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    return str(value)


def _version_identity(rows: list[tuple]) -> str:
    keys = sorted(
        f"{resource}|{month or ''}|{source or 'stored:' + stored}"
        for resource, month, source, stored, _ in rows
    )
    return hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest()[:12]


def _data_version(con: duckdb.DuckDBPyConnection) -> dict[str, Any] | None:
    exists = con.execute(
        "SELECT count(*) FROM information_schema.tables "
        "WHERE table_catalog = current_database() AND table_schema = ? AND table_name = ?",
        ["marts", "dim_source_version"],
    ).fetchone()[0]
    if not exists:
        return None
    rows = con.execute(
        "SELECT resource_id, source_month, source_sha256, stored_sha256, ingested_at "
        "FROM marts.dim_source_version WHERE dataset = ?",
        ["rail_station_daily"],
    ).fetchall()
    if not rows:
        return None
    hourly_rows = con.execute(
        "SELECT resource_id, source_month, source_sha256, stored_sha256, ingested_at "
        "FROM marts.dim_source_version WHERE dataset = ?",
        ["rail_hourly"],
    ).fetchall()
    return {
        "kimlik": _version_identity(rows),
        "kaynak_sayisi": len(rows),
        "kaynak_hash_eksik": sum(row[2] is None for row in rows),
        "son_alim": _json_value(max(row[4] for row in rows)),
        "saatlik_kimlik": _version_identity(hourly_rows) if hourly_rows else None,
        "saatlik_kaynak_sayisi": len(hourly_rows) if hourly_rows else None,
    }


def _schema(
    con: duckdb.DuckDBPyConnection, snapshot: _Snapshot | None = None
) -> dict[str, Any]:
    snapshot = snapshot or _Snapshot()
    if snapshot.schema is not None:
        return deepcopy(snapshot.schema)
    try:
        contract = load_contract()
    except ValueError as exc:
        return _error(str(exc), "sozlesme")
    tables = con.execute(
        """
        SELECT table_name, comment
        FROM duckdb_tables()
        WHERE schema_name = ? AND database_name = current_database()
        ORDER BY table_name
        """,
        ["marts"],
    ).fetchall()
    columns = con.execute(
        """
        SELECT table_name, column_name, data_type, comment
        FROM duckdb_columns()
        WHERE schema_name = ? AND database_name = current_database()
        ORDER BY table_name, column_index
        """,
        ["marts"],
    ).fetchall()
    by_table = {
        name: {"tablo": f"marts.{name}", "aciklama": comment, "kolonlar": []}
        for name, comment in tables
    }
    for table, column, data_type, comment in columns:
        if table in by_table:
            by_table[table]["kolonlar"].append(
                {"kolon": column, "tur": data_type, "aciklama": comment}
            )
    scope = {"min": None, "max": None}
    if "fct_station_daily" in by_table:
        first, last = con.execute(
            "SELECT min(ride_date), max(ride_date) FROM marts.fct_station_daily"
        ).fetchone()
        scope = {"min": _json_value(first), "max": _json_value(last)}
    version = snapshot.data_version(con)
    warnings = [rule["text_tr"] for rule in contract["rule"]]
    if version is None:
        warnings.append("Veri sürümü tablosu yok; analiz kopyasını yeniden üretin.")
    snapshot.schema = {
        "tablolar": list(by_table.values()),
        "kapsam": scope,
        "uyarilar": warnings,
        "veri_surumu": version,
        "olcu_sozlesmesi": {
            "surum": contract["version"],
            "olculer": [
                {
                    "id": metric["id"],
                    "rol": metric["role"],
                    "ad": metric["label_tr"],
                    "tanim": metric["definition_tr"],
                }
                for metric in contract["metric"]
            ],
        },
    }
    return deepcopy(snapshot.schema)


def sema() -> dict[str, Any]:
    """Veriyi sorgulamadan önce marts tablo ve sütunlarını, kapsamı ve uyarıları öğrenin."""
    return _with_connection(_schema)


def sorgu(sql: str, satir_siniri: int = 200) -> dict[str, Any]:
    """Veri analizi için tek bir SELECT çalıştırın; sınırlı satır ve kesilme bilgisini alın."""
    started = time.perf_counter()

    def execute(
        con: duckdb.DuckDBPyConnection, snapshot: _Snapshot | None = None
    ) -> dict[str, Any]:
        statements = con.extract_statements(sql)
        if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
            return _error("Sorgu tek bir SELECT ifadesi içermelidir.", "girdi")
        limit = max(1, min(1000, satir_siniri))
        try:
            timeout = float(os.environ.get("ULASIM_SORGU_ZAMAN_ASIMI", "30"))
        except ValueError:
            return _error(
                "ULASIM_SORGU_ZAMAN_ASIMI pozitif, sonlu bir saniye olmalıdır.", "girdi"
            )
        if not math.isfinite(timeout) or timeout <= 0:
            return _error(
                "ULASIM_SORGU_ZAMAN_ASIMI pozitif, sonlu bir saniye olmalıdır.", "girdi"
            )
        try:
            character_limit = int(
                os.environ.get("ULASIM_YANIT_KARAKTER_SINIRI", "50000")
            )
            if character_limit <= 0:
                raise ValueError
        except ValueError:
            return _error(
                "ULASIM_YANIT_KARAKTER_SINIRI pozitif, sonlu bir tam sayı olmalıdır.",
                "girdi",
            )
        timed_out = threading.Event()

        def interrupt() -> None:
            timed_out.set()
            con.interrupt()

        timer = threading.Timer(timeout, interrupt)
        timer.daemon = True
        timer.start()
        try:
            con.execute(statements[0])
            columns = [column[0] for column in con.description]
            rows = con.fetchmany(limit + 1)
        except duckdb.Error:
            if not timed_out.is_set():
                raise
        finally:
            # Wait for a running callback before closing its connection.
            timer.cancel()
            timer.join()
        if timed_out.is_set():
            return _error(
                f"Sorgu zaman aşımı: {timeout:g} saniye sınırı aşıldı.",
                "zaman_asimi",
                KAYNAK_IPUCU,
            )
        result_rows = [[_json_value(value) for value in row] for row in rows[:limit]]
        reason = "satir_siniri" if len(rows) > limit else None
        if (
            result_rows
            and len(json.dumps(result_rows, ensure_ascii=False)) > character_limit
        ):
            # Two characters for the outer brackets, then ", " between rows.
            used = 0
            for count, row in enumerate(result_rows):
                used += len(json.dumps(row, ensure_ascii=False)) + 2
                if used > character_limit:
                    break
            if count == 0:
                return _error(
                    "İlk satır yanıt karakter bütçesini aşıyor.",
                    "yanit_boyutu",
                    YANIT_BOYUTU_IPUCU,
                )
            result_rows = result_rows[:count]
            reason = "karakter_siniri"
        version = (snapshot or _Snapshot()).data_version(con)
        result = {
            "veri_surumu": version["kimlik"] if version is not None else None,
            "kolonlar": columns,
            "satirlar": result_rows,
            "satir_sayisi": len(result_rows),
            "kesildi": reason is not None,
            "sure_ms": round((time.perf_counter() - started) * 1000, 3),
            "kesilme_nedeni": reason,
        }
        if re.search(
            r"(?<![A-Za-z0-9_])fct_station_group_hour_profile(?![A-Za-z0-9_])",
            sql,
            re.IGNORECASE,
        ):
            result["saatlik_veri_surumu"] = (
                version["saatlik_kimlik"] if version is not None else None
            )
        if reason == "karakter_siniri":
            result["not"] = YANIT_BOYUTU_IPUCU
        return result

    return _with_connection(execute)


def _match_key(name: str) -> str:
    lowered = name.translate(str.maketrans({"İ": "i", "I": "ı"})).lower()
    folded = lowered.translate(str.maketrans("ığüşöç", "igusoc"))
    return " ".join(folded.split())


_MIN_SCORE = 0.6


def _score(query: str, key: str) -> float:
    if query == key:
        return 1.0
    if key.startswith(query):
        return 0.9
    if query in key:
        return 0.8
    matcher = SequenceMatcher(None, query, key)
    # Both bounds include equality. Only the exact ratio determines a match.
    if matcher.real_quick_ratio() < _MIN_SCORE or matcher.quick_ratio() < _MIN_SCORE:
        return 0.0
    return matcher.ratio()


def _stations(con: duckdb.DuckDBPyConnection) -> list[tuple]:
    has_group = con.execute(
        """
        SELECT count(*) FROM duckdb_columns()
        WHERE database_name = current_database() AND schema_name = ?
          AND table_name = ? AND column_name = ?
        """,
        ["marts", "dim_station", "station_group"],
    ).fetchone()[0]
    if has_group:
        return con.execute(
            """
            SELECT station_code, station_name, station_group, district,
                   first_seen_date, last_seen_date
            FROM marts.dim_station
            """
        ).fetchall()
    return con.execute(
        """
        SELECT station_code, station_name, station_name AS station_group, district,
               first_seen_date, last_seen_date
        FROM marts.dim_station
        """
    ).fetchall()


def _station_groups(con: duckdb.DuckDBPyConnection) -> StationIndex:
    lines_by_code: dict[str, set[str]] = {}
    for code, line in con.execute(
        """
        SELECT DISTINCT station_code, line_name FROM marts.fct_station_daily
        WHERE line_name IS NOT NULL
        """
    ).fetchall():
        lines_by_code.setdefault(code, set()).add(line)
    groups: dict[str | None, dict[str, Any]] = {}
    for code, name, group, district, first, last in _stations(con):
        entry = groups.setdefault(
            group,
            {
                "station_group": group,
                "skor": 0.0,
                "istasyon_kodlari": set(),
                "adlar": set(),
                "hatlar": set(),
                "ilceler": set(),
                "ilk_tarih": None,
                "son_tarih": None,
            },
        )
        if code is not None:
            entry["istasyon_kodlari"].add(code)
        if name is not None:
            entry["adlar"].add(name)
        if district is not None:
            entry["ilceler"].add(district)
        entry["hatlar"].update(lines_by_code.get(code, ()))
        if first is not None and (
            entry["ilk_tarih"] is None or first < entry["ilk_tarih"]
        ):
            entry["ilk_tarih"] = first
        if last is not None and (
            entry["son_tarih"] is None or last > entry["son_tarih"]
        ):
            entry["son_tarih"] = last
    index = []
    for group, entry in groups.items():
        keys = {_match_key(name) for name in (*entry["adlar"], group) if name}
        for field in ("istasyon_kodlari", "adlar", "hatlar", "ilceler"):
            entry[field] = sorted(entry[field])
        index.append((keys, entry))
    return index


def _find_stations(
    con: duckdb.DuckDBPyConnection, snapshot: _Snapshot, key: str, limit: int
) -> dict[str, Any]:
    if snapshot.groups is None:
        snapshot.groups = _station_groups(con)
    matches = []
    for keys, entry in snapshot.groups:
        score = max((_score(key, name) for name in keys), default=0.0)
        if score >= _MIN_SCORE:
            matches.append({**entry, "skor": score})
    matches.sort(key=lambda entry: (-entry["skor"], entry["station_group"] or ""))
    return {"sonuclar": _json_value(matches[:limit])}


def istasyon_bul(ad: str, en_fazla: int = 10) -> dict[str, Any]:
    """İstasyon adını veya yazım varyantını arayarak grup, kod, hat ve tarihleri bulun."""
    key = _match_key(ad)
    if not key:
        return _error("İstasyon adı boş olamaz.", "girdi")
    limit = max(1, min(50, en_fazla))
    return _with_connection(
        lambda con, snapshot: _find_stations(con, snapshot, key, limit)
    )


@cache
def _server() -> Any:
    from mcp.server.mcpserver import MCPServer

    instance = MCPServer("ulasim")
    for function in (sema, sorgu, istasyon_bul):
        instance.tool()(function)
    return instance


def __getattr__(name: str) -> Any:
    if name == "server":
        return _server()
    raise AttributeError(name)


if __name__ == "__main__":
    try:
        _server().run()
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"MCP sunucusu başlatılamadı: {exc}", file=sys.stderr)
        sys.exit(1)
