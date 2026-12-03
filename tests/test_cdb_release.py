"""Generate real release files from a synthetic CDB; mock only data selection."""
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

from webapp.extensions import db
from webapp.models import AuditLog, Role, User
from webapp.models.ns.base import NamespaceBase
from webapp.integrations.cdb import apply_updates_to_sqlite, get_field_mapping
from webapp.web import routes


@pytest.fixture
def cdb(tmp_path):
    mapping = get_field_mapping("PCM2026", "rider")
    table = mapping["cdb_table_name"]
    fields = mapping["fields"]
    path = tmp_path / "baseline.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute(f'CREATE TABLE "{table}" ("{fields["id"]}" INTEGER PRIMARY KEY, "{fields["stat_mo"]}" INTEGER, untouched BLOB)')
        conn.executemany(f'INSERT INTO "{table}" VALUES (?, ?, ?)', [(1, 70, b"preserve"), (2, 65, b"other")])
        conn.execute("CREATE TABLE unknown_game_table (payload TEXT)")
        conn.execute("INSERT INTO unknown_game_table VALUES ('keep me')")
    return path, table, fields


def test_cdb_update_rolls_back_on_invalid_column(cdb):
    path, table, fields = cdb
    with pytest.raises(sqlite3.OperationalError):
        apply_updates_to_sqlite(path, table, fields["id"], {
            (1, fields["stat_mo"]): 80,
            (1, "nonexistent_stat"): 75,
        })
    with sqlite3.connect(path) as conn:
        assert conn.execute(f'SELECT "{fields["stat_mo"]}" FROM "{table}" WHERE "{fields["id"]}" = 1').fetchone() == (70,)


def test_release_generates_packed_cdb_and_preserves_source(app, monkeypatch, cdb):
    path, table, fields = cdb
    baseline = path.read_bytes()
    namespace = SimpleNamespace(slug="test-release", name="Test Namespace", database_year=2026, gender="Men", pcm_version="PCM2026")
    release = SimpleNamespace(id=1, release_name="Regression Release", version="1.0", status="draft", release_notes="<test>", include_stats_editor_changes=False)
    monkeypatch.setattr(routes, "_resolve_release_base_sqlite_path", lambda *_: str(path))
    monkeypatch.setattr(routes, "_load_release_pcs_slug_updates", lambda *_: {})
    monkeypatch.setattr(routes, "_load_release_dyn_cyclist_rows", lambda *_: [{"id": 1, "first_name": "Fixture", "last_name": "Rider", "stat_mo": 80}])
    monkeypatch.setattr(routes, "_load_namespace_approved_release_items", lambda *a, **kw: [
        {
            "is_selected": True, "name": "Included race", "total_edits": 1,
            "approved_on": datetime(2026, 10, 31, 15, 4, 5, 123456),
            "approval_requested_on": datetime(2026, 10, 30, 9, 2, 3, 654321),
            "classification": "2.UWT", "classification_label": "Old classification",
            "category": "Old category",
        },
        {"is_selected": True, "name": "Missing dates"},
    ])

    def fake_convert(sqlite_path, cdb_path):
        with sqlite3.connect(sqlite_path) as conn:
            assert conn.execute(f'SELECT "{fields["stat_mo"]}" FROM "{table}" WHERE "{fields["id"]}" = 1').fetchone() == (80,)
        Path(cdb_path).write_bytes(b"packed-pcm-cdb")

    monkeypatch.setattr(routes, "_convert_release_sqlite_to_cdb", fake_convert)
    changes = [{
        "legacy_stat": True, "entity_id": 1, "operation": "update", "attribute_name": "stat_mo",
        "cdb_table": table, "cdb_id_column": fields["id"], "cdb_column": fields["stat_mo"],
        "before_value": 70, "after_value": 80, "change_type_label": "Rider Stats",
    }]
    with app.app_context():
        result = routes._build_review_artifacts_for_release(namespace, release, "test-release-v1", changes)
    recorded = result["files"]
    assert {item["file_type"] for item in recorded} == {"cdb", "rider_stats_sql", "release_overview_html"}
    assert result["applied_changes"] == 1
    files = {item["file_type"]: Path("filestore/namespaces/test-release") / item["relative_path"] for item in recorded}
    assert all(file.is_file() for file in files.values())
    assert files["cdb"].suffix == ".cdb"
    assert files["cdb"].read_bytes() == b"packed-pcm-cdb"
    assert path.read_bytes() == baseline
    sql = files["rider_stats_sql"].read_text(encoding="utf-8")
    assert "INSERT INTO `dyn_cyclist`" in sql
    assert "Fixture" in sql and "'80'" in sql
    overview = files["release_overview_html"].read_text(encoding="utf-8")
    assert "Included race" in overview and "&lt;test&gt;" in overview
    assert "<th>Approved On</th><th>Approval Requested On</th>" in overview
    assert "<th>Date</th>" not in overview and "<th>Category</th>" not in overview
    assert "<td>2026-10-31 15:04:05</td><td>2026-10-30 09:02:03</td>" in overview
    assert "123456" not in overview and "654321" not in overview
    assert "<td>2.UWT</td>" in overview
    assert "Old classification" not in overview and "Old category" not in overview
    assert "<td>-</td><td>-</td><td>-</td><td>Missing dates</td>" in overview


def test_release_includes_all_approved_mapped_changes(app, client, monkeypatch, cdb):
    path, table, fields = cdb
    stat_column = fields["stat_mo"]
    tt_column = fields["stat_tt"]
    birth_column = fields["birth_date"]
    slug_column = fields["pcs_slug"]
    team_mapping = get_field_mapping("PCM2026", "team")
    team_table = team_mapping["cdb_table_name"]
    team_id_column = team_mapping["fields"]["id"]
    team_name_column = team_mapping["fields"]["team_name"]
    with sqlite3.connect(path) as conn:
        conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{birth_column}" INTEGER')
        conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{tt_column}" INTEGER DEFAULT 73')
        conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{slug_column}" TEXT')
        conn.execute(f'CREATE TABLE "{team_table}" ("{team_id_column}" INTEGER, "{team_name_column}" TEXT)')
        conn.execute(f'INSERT INTO "{team_table}" VALUES (1, ?)', ("Old team",))
    baseline = path.read_bytes()

    schemas = ['release_' + uuid4().hex for _ in range(2)]
    engines = {}
    with app.app_context():
        user = User(username=uuid4().hex, is_active=True)
        user.roles.append(Role.query.filter_by(name='admin').one())
        db.session.add(user)
        for schema in schemas:
            db.session.execute(text(f'CREATE SCHEMA {schema}'))
        db.session.commit()
        user_id = user.id
        for schema in schemas:
            engine = create_engine(db.engine.url, connect_args={'options': f'-csearch_path={schema}'})
            engines[schema] = engine
            NamespaceBase.metadata.create_all(engine)

    namespace = SimpleNamespace(id=123, slug=schemas[0], name="Release Test", pcm_version="PCM2026",
                                database_year=2026, gender="Men", database_name="worlddb_test",
                                sqlite_file_path=str(path), build_connection_string=lambda: schemas[0])
    monkeypatch.setattr(routes, 'create_engine', lambda url: engines[url])
    monkeypatch.setattr(routes, '_get_accessible_namespaces', lambda: [namespace])
    monkeypatch.setattr(routes, '_get_selected_namespace', lambda *_: namespace)
    monkeypatch.setattr(routes, '_load_release_pcs_slug_updates', lambda *_: {(1, slug_column): 'automatic-slug'})
    monkeypatch.setattr(routes, '_convert_release_sqlite_to_cdb', shutil.copyfile)
    monkeypatch.setattr(routes, '_convert_release_cdb_to_sqlite', shutil.copyfile)
    monkeypatch.setattr(routes, 'notify_discord_release_review_requested', lambda *_: False)

    try:
        for schema, engine in engines.items():
            with engine.begin() as conn:
                conn.execute(text("INSERT INTO rider (id, first_name) VALUES (1, 'Fixture')"))
                conn.execute(text("""
                    INSERT INTO stat_changes
                        (rider_id,stat_name,original_value,final_value,delta_value,is_approved,is_confilict_override)
                    VALUES (1,'mo',70,80,10,TRUE,FALSE),(1,'mo',80,90,10,FALSE,FALSE)
                """))
                conn.execute(text("""
                    INSERT INTO cdb_changes
                        (entity_type,entity_id,attribute_name,operation,before_value,after_value,source,status,applied_at)
                    VALUES ('rider',1,'birth_date','update','20000101','20000102','attribute_editor','approved',NOW()),
                           ('rider',1,'pcs_slug','update','old-slug',:slug,'attribute_editor','approved',NOW()),
                           ('team',1,'team_name','update','Old team','New team','attribute_editor','approved',NOW()),
                           ('rider',1,'pcs_identity_verified_override','update','false','true','attribute_editor','approved',NOW()),
                           ('rider',1,'weight_kg','update','60','65','attribute_editor','pending',NULL),
                           ('rider',1,'size_cm','update','170','180','attribute_editor','rejected',NULL)
                """), {'slug': 'new-slug' if schema == schemas[0] else 'other-namespace'})
        with client.session_transaction() as session:
            session['_user_id'] = str(user_id)
            session['_fresh'] = True

        form = client.get('/releases?tab=create').get_data(as_text=True)
        assert 'included_change_types' not in form
        assert client.post('/releases?tab=create', data={'release_name': 'All changes',
                                                        'included_change_types': 'photos'}).status_code == 302
        overview_url = '/releases?release_id=1&tab=overview'
        preview = client.get(overview_url).get_data(as_text=True)
        assert all(label in preview for label in ('Rider Stats', 'Rider Attributes', 'Rider Identity', 'Team Attributes'))
        assert 'save_change_types' not in preview
        client.post(overview_url, data={'save_change_types': 1, 'included_change_types': 'photos'})
        for tab, column in [('stats', stat_column), ('attributes', birth_column), ('identity', slug_column),
                            ('other', team_name_column)]:
            page = client.get(f'/releases?release_id=1&tab={tab}').get_data(as_text=True)
            assert column in page
            assert 'other-namespace' not in page
            assert 'gene_i_size' not in page and 'gene_i_weight' not in page

        # A failed build leaves the draft and its eligible changes available for retry.
        monkeypatch.setattr(routes, '_convert_release_sqlite_to_cdb',
                            lambda *_: pytest.fail('A missing mapped column must stop the build before packing'))
        engine = engines[schemas[0]]
        with engine.begin() as conn:
            invalid_id = conn.execute(text("""
                INSERT INTO cdb_changes (entity_type,entity_id,attribute_name,operation,after_value,source,status,applied_at)
                VALUES ('rider',1,'weight_kg','update','66','attribute_editor','approved',NOW()) RETURNING id
            """)).scalar_one()
        assert client.post(overview_url, data={'status_target': 'review'}).status_code == 302
        with engine.begin() as conn:
            assert conn.execute(text('SELECT status FROM releases')).scalar_one() == 'draft'
            assert conn.execute(text('SELECT COUNT(*) FROM release_files')).scalar_one() == 0
            assert conn.execute(text('SELECT COUNT(*) FROM cdb_change_events')).scalar_one() == 0
            assert conn.execute(text('SELECT COUNT(*) FROM stat_changes WHERE release_id IS NOT NULL')).scalar_one() == 0
            conn.execute(text('DELETE FROM cdb_changes WHERE id = :id'), {'id': invalid_id})
        assert path.read_bytes() == baseline

        monkeypatch.setattr(routes, '_convert_release_sqlite_to_cdb', shutil.copyfile)
        assert client.post(overview_url, data={'status_target': 'review'}).status_code == 302
        with engine.connect() as conn:
            assert conn.execute(text('SELECT status FROM releases')).scalar_one() == 'review'
            assert conn.execute(text('SELECT COUNT(*) FROM cdb_change_events WHERE release_id = 1')).scalar_one() == 3
            files = dict(conn.execute(text('SELECT file_type, relative_path FROM release_files')).all())
        artifact_root = Path("filestore/namespaces") / namespace.slug
        with sqlite3.connect(artifact_root / files['cdb']) as conn:
            assert conn.execute(f'SELECT "{stat_column}", "{birth_column}", "{slug_column}", untouched '
                                f'FROM "{table}" WHERE "{fields["id"]}" = 1').fetchone() == (80, 20000102, 'new-slug', b'preserve')
            assert conn.execute(f'SELECT "{team_name_column}" FROM "{team_table}"').fetchone() == ('New team',)
        overview = (artifact_root / files['release_overview_html']).read_text()
        assert all(value in overview for value in ('Rider Stats', 'Rider Attributes', 'Rider Identity', 'New team', 'new-slug'))
        assert 'other-namespace' not in overview
        with engines[schemas[1]].connect() as conn:
            assert conn.execute(text('SELECT COUNT(*) FROM stat_changes WHERE release_id IS NOT NULL')).scalar_one() == 0
            assert conn.execute(text('SELECT COUNT(*) FROM cdb_change_events')).scalar_one() == 0

        with engine.begin() as conn:
            conn.execute(text("""
                INSERT INTO stat_changes
                    (rider_id,stat_name,original_value,final_value,delta_value,is_approved,is_confilict_override)
                VALUES (1,'stat_mo',77,82,5,TRUE,TRUE),
                       (1,'mo',82,85,3,TRUE,FALSE),
                       (1,'tt',73,71,-2,TRUE,FALSE)
            """))
        assert client.post('/releases?tab=create', data={'release_name': 'Next release'}).status_code == 302
        assert 'gene_i_birthdate' not in client.get('/releases?release_id=2&tab=attributes').get_data(as_text=True)
        stats_url = '/releases?release_id=2&tab=stats'
        page = client.get(stats_url).get_data(as_text=True)
        table_html = page.split('id="release-rider-stats"', 1)[1].split('</table>', 1)[0]
        assert table_html.count('<th scope="row">') == 1
        assert 'FLA</th>' in table_html and 'TT</th>' in table_html
        assert 'charac_i_mountain · Release v1 80 → 85' in table_html
        assert 'charac_i_timetrial · First recorded edit 73 → 71' in table_html
        assert '>+5</span>' in table_html and '>-2</span>' in table_html
        assert 'fw-semibold">+3</td>' in table_html
        assert client.post('/releases?release_id=2&tab=overview', data={'status_target': 'review'}).status_code == 302
        assert 'Release v1 80 → 85' in client.get(stats_url).get_data(as_text=True)
        with engine.connect() as conn:
            next_cdb = conn.execute(text("SELECT relative_path FROM release_files WHERE release_id = 2 AND file_type = 'cdb'")).scalar_one()
        with sqlite3.connect(artifact_root / next_cdb) as conn:
            assert conn.execute(f'SELECT "{stat_column}", "{birth_column}", "{slug_column}" FROM "{table}" '
                                f'WHERE "{fields["id"]}" = 1').fetchone() == (85, 20000102, 'new-slug')
        assert path.read_bytes() == baseline
    finally:
        for engine in engines.values():
            engine.dispose()
        with app.app_context():
            AuditLog.query.filter_by(user_id=user_id).delete()
            db.session.delete(db.session.get(User, user_id))
            for schema in schemas:
                db.session.execute(text(f'DROP SCHEMA {schema} CASCADE'))
            db.session.commit()
