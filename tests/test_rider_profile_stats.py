"""Individual edits save drafts and explicitly submit the current edits for approval."""
import json
from bs4 import BeautifulSoup
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

from webapp.extensions import db
from webapp.models import AuditLog, Role, User
from webapp.models.ns.base import NamespaceBase
from webapp.web import routes


@pytest.mark.parametrize('action', ['save', 'submit', 'approve'])
def test_anonymous_individual_actions_require_login(client, action):
    response = client.post(f'/riders/1/stats/{action}')
    assert response.status_code == 302
    assert '/login' in response.location


@pytest.mark.parametrize('role', ['viewer', 'stat_editor_approver'])
def test_profile_save_and_submit_denied(app, client, role):
    with app.app_context():
        user = User(username=uuid4().hex, is_active=True)
        user.roles.append(Role.query.filter_by(name=role).one())
        db.session.add(user)
        db.session.commit()
        user_id = user.id
    try:
        with client.session_transaction() as session:
            session['_user_id'] = str(user_id)
            session['_fresh'] = True
        for action in ('save', 'submit'):
            assert client.post(f'/riders/1/stats/{action}').status_code == 403
    finally:
        with app.app_context():
            db.session.delete(db.session.get(User, user_id))
            db.session.commit()


@pytest.mark.parametrize('role', ['admin', 'stat_editor'])
def test_profile_save_submit_resubmit_and_approve(app, client, monkeypatch, role):
    schema = 'individual_' + uuid4().hex
    with app.app_context():
        db.session.execute(text(f'CREATE SCHEMA {schema}'))
        db.session.commit()
        engine = create_engine(db.engine.url, connect_args={'options': f'-csearch_path={schema}'})
        NamespaceBase.metadata.create_all(engine)
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO team (id, team_name) VALUES (7, 'Test Team')"))
            conn.execute(text("""
                INSERT INTO rider (id, first_name, last_name, team_id, stat_mo)
                VALUES (1, 'Test', 'Rider', 7, 70)
            """))
        user = User(username=uuid4().hex, is_active=True)
        user.roles.append(Role.query.filter_by(name=role).one())
        db.session.add(user)
        db.session.commit()
        user_id = user.id
    namespace = SimpleNamespace(id=123456789, slug='profile-test', database_name='worlddb_test', build_connection_string=lambda: 'selected-list-namespace')
    monkeypatch.setattr(routes, '_get_accessible_namespaces', lambda: [namespace])
    monkeypatch.setattr(routes, '_get_selected_namespace', lambda _: namespace)
    monkeypatch.setattr(routes, 'create_engine', lambda url: engine if url == 'selected-list-namespace' else pytest.fail('Wrong namespace'))
    monkeypatch.setattr(routes, '_load_namespace_roster_rider', lambda ns, rider_id: SimpleNamespace(
        cyclist_id=rider_id, team_id=7, size_cm=174, weight_kg=68, name='Test Rider',
        is_deleted=False, pcs_slug=None, first_name='Test', last_name='Rider',
    ))
    monkeypatch.setattr(routes, '_enrich_namespace_roster_rider_with_firstcycling', lambda rider: rider)

    def read_stats(rider):
        with engine.connect() as conn:
            value = conn.execute(text('SELECT stat_mo FROM rider WHERE id=:id'), {'id': rider.cyclist_id}).scalar_one()
        return {'mo': value}

    monkeypatch.setattr(routes, '_namespace_roster_stats_from_rider', read_stats)
    base = '/riders/1/stats/'
    try:
        with client.session_transaction() as session:
            session['_user_id'] = str(user_id)
            session['_fresh'] = True
        profile = client.get('/riders/1')
        assert profile.status_code == 200
        assert b'stat_input_controls.js' in profile.data
        assert b'No reviews needed' in profile.data
        markup = BeautifulSoup(profile.data, 'html.parser')
        assert markup.select_one('nav[aria-label="Riders sections"]') is None
        assert markup.select_one('#rider-stats-toggle') is None
        editor = markup.select_one('#rider-stats-editor')
        assert not editor.has_attr('hidden')
        stats_card = editor.find_parent('section', id='rider-stats')
        assert stats_card is not None
        assert stats_card.select_one('#rider-stats-title').get_text(strip=True) == 'Stats'
        details = markup.select_one('#rider-attributes-panel.show.active #rider-details')
        attributes_column = details.select_one('#rider-attributes-column')
        assert attributes_column.find_next_sibling() is stats_card
        assert [section['id'] for section in attributes_column.find_all(recursive=False)] == [
            'rider-attributes', 'rider-identity',
        ]
        primary, measurements = attributes_column.select('#rider-attributes > .object-attributes > div')
        team_link = markup.select_one('#rider-identifiers a[href="/n/profile-test/teams/7"]')
        assert team_link.get_text(strip=True) == 'Test Team'
        assert [label.get_text(strip=True) for label in primary.select('.object-attribute-label')][:2] == [
            'Nation', 'Birth Date',
        ]
        assert [label.get_text(strip=True) for label in measurements.select('.object-attribute-label')] == [
            'Height', 'Weight',
        ]
        assert [value.get_text(strip=True) for value in measurements.select('.object-attribute-value')] == [
            '174 CM', '68 KG',
        ]
        rows = editor.select('.rider-stat-table tbody > tr')
        assert len(rows) == 7
        for row, index in zip(rows, range(0, len(routes.STAT_DELTA_FIELDS), 2)):
            labels = row.find_all('th', recursive=False)
            values = row.find_all('td', recursive=False)
            assert [label.get_text(strip=True) for label in labels] == [
                stat.upper() for stat in routes.STAT_DELTA_FIELDS[index:index + 2]
            ]
            assert [value['headers'] for value in values] == [[label['id']] for label in labels]
        mountain_input = editor.select_one('input.stat-input[data-stat-name="mo"]')
        assert mountain_input['aria-labelledby'] == 'rider-stat-edit-mo'
        assert mountain_input['value'] == '70'
        assert 'active' not in markup.select_one('#rider-review')['class']
        assert markup.select_one('#rider-review-title').get_text(strip=True) == 'Review (0)'
        assert markup.select_one('#rider-review #rider-history') is not None
        save_button = editor.select_one('#save-stat-delta-btn')
        assert save_button.get_text(strip=True) == 'Save & Submit'
        assert save_button.has_attr('disabled')
        assert save_button.find_parent('form').has_attr('hidden')
        assert editor.select_one('form[action$="/stats/approve"]') is None
        with monkeypatch.context() as patch:
            patch.setattr(routes, '_can_update_stats', lambda: False)
            patch.setattr(routes, '_can_approve_stats', lambda: False)
            read_only = BeautifulSoup(client.get('/riders/1').data, 'html.parser').select_one('#rider-stats')
            assert read_only.select_one('td[headers="rider-stat-view-mo"]').get_text(strip=True) == '70'
            assert not read_only.select('input.stat-input, #save-stat-delta-btn')
        wrong_rider = json.dumps([{'first_cycling_rider_id': 2, 'stat_name': 'mo', 'final_value': 80}])
        assert client.post(base + 'save', data={'changes_json': wrong_rider}).status_code == 400
        assert client.post(base + 'submit').status_code == 302
        for value in (72, 73):
            payload = json.dumps([{'first_cycling_rider_id': 1, 'stat_name': 'mo', 'final_value': value}])
            assert client.post(base + 'save', data={'changes_json': payload}).status_code == 302
            with app.app_context():
                with engine.connect() as conn:
                    fingerprint = routes._individual_pending_fingerprint(conn, 1)
                assert routes._individual_submission_matches(namespace, 1, fingerprint)
            with engine.connect() as conn:
                assert conn.execute(text('SELECT stat_mo FROM rider WHERE id=1')).scalar_one() == 70
            with app.app_context():
                with engine.connect() as conn:
                    fingerprint = routes._individual_pending_fingerprint(conn, 1)
                assert routes._individual_submission_matches(namespace, 1, fingerprint)
                assert not routes._individual_submission_matches(SimpleNamespace(id=987654321), 1, fingerprint)
        with engine.connect() as conn:
            assert conn.execute(text('SELECT COUNT(*) FROM rider_list')).scalar_one() == 0
            assert conn.execute(text('SELECT COUNT(*) FROM stat_changes WHERE race_result_id IS NULL AND stat_list_id IS NULL')).scalar_one() == 1
        history = client.get('/riders/1')
        assert history.status_code == 200
        markup = BeautifulSoup(history.data, 'html.parser')
        pending_input = markup.select_one('#rider-stats-editor input[data-stat-name="mo"]')
        assert pending_input['value'] == pending_input['data-saved-value'] == '73'
        assert pending_input['data-original-value'] == '70'
        review = markup.select_one('#rider-review')
        assert review.h3.get_text(strip=True) == 'Review (1)'
        assert [heading.get_text(strip=True) for heading in review.select('h4')] == ['Reviews Needed', 'History']
        assert review.find('td', string='Individual') is not None
        assert review.find('td', string='MO') is not None
        assert markup.select_one('#rider-history').find('td', string='MO') is None
        assert b'Test Rider' in history.data
        assert (b'Approve rider stats' in history.data) == (role == 'admin')
        approval = markup.select_one('#rider-stats-editor form[action$="/stats/approve"]')
        assert (approval is not None) == (role == 'admin')
        if role == 'admin':
            with engine.begin() as conn:
                conn.execute(text('UPDATE rider SET stat_mo=71 WHERE id=1'))
            assert client.post(base + 'approve').status_code == 302
            with engine.connect() as conn:
                assert conn.execute(text('SELECT stat_mo FROM rider WHERE id=1')).scalar_one() == 71
            with engine.begin() as conn:
                conn.execute(text('UPDATE rider SET stat_mo=70 WHERE id=1'))
            assert client.post(base + 'approve').status_code == 302
            with engine.connect() as conn:
                assert conn.execute(text('SELECT stat_mo FROM rider WHERE id=1')).scalar_one() == 73
            markup = BeautifulSoup(client.get('/riders/1').data, 'html.parser')
            approved_input = markup.select_one('#rider-stats-editor input[data-stat-name="mo"]')
            assert approved_input['value'] == approved_input['data-saved-value'] == '73'
            assert approved_input['data-original-value'] == '73'
            assert markup.select_one('#rider-pending-reviews').find('td', string='MO') is None
            assert markup.select_one('#rider-review-tab').get_text(strip=True) == 'Reviews (0)'
            event = markup.select_one('#rider-history tbody tr')
            assert [cell.get_text(strip=True) for cell in event.select('td')][1:5] == ['Applied', 'MO', '70', '73']
            with engine.begin() as conn:
                conn.execute(text('UPDATE stat_changes SET release_id=7 WHERE rider_id=1'))
            payload = json.dumps([{'first_cycling_rider_id': 1, 'stat_name': 'mo', 'final_value': 74}])
            assert client.post(base + 'save', data={'changes_json': payload}).status_code == 302
            with engine.connect() as conn:
                released = conn.execute(text('SELECT final_value,is_approved FROM stat_changes WHERE release_id=7')).one()
                pending = conn.execute(text('SELECT original_value,final_value,is_approved FROM stat_changes WHERE release_id IS NULL')).one()
                assert tuple(released) == (73, True)
                assert tuple(pending) == (73, 74, False)
        else:
            assert client.post(base + 'approve').status_code == 403
        namespace.database_name = 'wrong_namespace'
        with pytest.raises(RuntimeError, match='expected namespace database wrong_namespace'):
            client.post(base + 'save', data={'changes_json': '[]'})
    finally:
        engine.dispose()
        with app.app_context():
            AuditLog.query.filter_by(user_id=user_id).delete()
            db.session.delete(db.session.get(User, user_id))
            db.session.execute(text(f'DROP SCHEMA {schema} CASCADE'))
            db.session.commit()


def test_profile_editor_templates_parse():
    from pathlib import Path
    from jinja2 import Environment

    env = Environment()
    for name in ('rider_detail.html', 'stat_list_detail.html'):
        env.parse((Path(__file__).resolve().parents[1] / 'webapp/templates' / name).read_text(encoding='utf-8'))
