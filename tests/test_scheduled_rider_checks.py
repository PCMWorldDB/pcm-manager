"""Exercise scheduled selection and completion against isolated namespaces."""
import json
import os
from datetime import date, datetime, time, timedelta, timezone
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor

import pytest
from bs4 import BeautifulSoup
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy_utils import create_database, drop_database

from webapp import worker
from webapp.web import routes
from webapp.extensions import db
from webapp.integrations.rider_checks import ACTIVITY_CHECK, IDENTITY_CHECK
from webapp.integrations.cdb import attribute_changes, field_configuration
from webapp.models import (
    AuditLog, ExternalCallTask, ExternalCallTaskGroup, ScheduledJob, Namespace,
    PcsRider, PcsRiderResult, Role, User,
)
from webapp.models.main.firstcycling import FirstCyclingRace, FirstCyclingRaceResult, FirstCyclingRider
from webapp.models.ns.cdb import Rider
from webapp.models.ns.base import NamespaceBase


NOW = datetime(2026, 5, 20, 12, tzinfo=timezone.utc)


@pytest.fixture
def namespaces(app, monkeypatch):
    base = make_url(os.environ['WORLDDB_TEST_DATABASE_URL'])
    resources = []
    with app.app_context():
        try:
            for suffix in ('a', 'b'):
                name = 'worlddb_test_' + uuid4().hex
                url = base.set(database=name)
                create_database(url)
                engine = create_engine(url)
                namespace = Namespace(name=name, slug=name, database_name=name,
                                      database_year=2025 if suffix == 'a' else 2026)
                db.session.add(namespace)
                resources.append((namespace, engine, suffix))
                NamespaceBase.metadata.create_all(engine)
                with engine.begin() as conn:
                    conn.execute(Rider.__table__.insert(), [
                        dict(id=i, pcs_slug=f'{suffix}-rider-{i}', birth_date=20000101,
                             first_cycling_id=990000 + i)
                        for i in range(1, 8)
                    ])
            db.session.commit()
            monkeypatch.setattr(Namespace, 'build_connection_string',
                                lambda self: base.set(database=self.database_name))
            yield [(namespace, engine) for namespace, engine, _ in resources]
        finally:
            db.session.rollback()
            ids = [namespace.id for namespace, _, _ in resources]
            group_ids = select(ExternalCallTaskGroup.id).where(ExternalCallTaskGroup.namespace_id.in_(ids))
            db.session.query(ExternalCallTask).filter(ExternalCallTask.task_group_id.in_(group_ids)).delete()
            db.session.query(ExternalCallTaskGroup).filter(ExternalCallTaskGroup.namespace_id.in_(ids)).delete()
            db.session.query(ScheduledJob).filter(ScheduledJob.namespace_id.in_(ids)).delete()
            db.session.query(FirstCyclingRace).filter_by(race_id=999991).delete()
            db.session.query(FirstCyclingRider).filter(FirstCyclingRider.rider_id.between(990001, 990007)).delete()
            db.session.query(PcsRider).filter(PcsRider.rider_slug.in_(['a-rider-1', 'b-rider-1'])).delete()
            db.session.query(Namespace).filter(Namespace.id.in_(ids)).delete()
            db.session.commit()
            for _, engine, _ in resources:
                engine.dispose()
                drop_database(engine.url)


def enqueue(namespace, rider_id, provider='pcs', status='queued', days_ago=0):
    params = {'rider_slug': f'a-rider-{rider_id}'} if provider == 'pcs' else {'rider_id': 990000 + rider_id}
    group = worker.enqueue_group([
        dict(provider=provider, endpoint='get_rider_profile', params=params,
             related_to_table='rider', related_to_id=rider_id),
    ], namespace_id=namespace.id)
    task = ExternalCallTask.query.filter_by(task_group_id=group.id).one()
    task.status = status
    if status in {'success', 'failed'}:
        task.finished_at = NOW.replace(tzinfo=None) - timedelta(days=days_ago)
    db.session.commit()
    return task


def test_scheduled_identity_selects_bounded_unknown_riders(namespaces, monkeypatch):
    (first, first_engine), (second, _) = namespaces
    with first_engine.begin() as conn:
        conn.execute(text("UPDATE rider SET pcs_identity_status='verified' WHERE id=1"))
        conn.execute(text("UPDATE rider SET pcs_identity_verified_override=TRUE WHERE id=2"))
        conn.execute(text("UPDATE rider SET first_cycling_id=NULL, pcs_slug='0', "
                          "first_name='A Rider', last_name='3' WHERE id=3"))
    jobs = [
        ScheduledJob(name='Identity', job_type=IDENTITY_CHECK, namespace_id=first.id,
                     enabled=True, run_at=time(8), params={'riders_per_run': 2}),
        ScheduledJob(name='Activity', job_type=ACTIVITY_CHECK, namespace_id=second.id,
                     enabled=True, run_at=time(8), params={'rider_id': 3, 'recent_activity_days': 7}),
    ]
    db.session.add_all(jobs)
    db.session.commit()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(worker, 'datetime', Clock)
    worker.poll_external_sync_schedules.run()
    worker.poll_external_sync_schedules.run()
    rows = db.session.query(ExternalCallTaskGroup, ExternalCallTask).join(
        ExternalCallTask, ExternalCallTask.task_group_id == ExternalCallTaskGroup.id,
    ).filter(
        ExternalCallTaskGroup.scheduled_job_id.in_([job.id for job in jobs]),
    ).order_by(ExternalCallTaskGroup.id).all()
    assert [(group.scheduled_job_id, group.namespace_id, task.provider, task.related_to_id) for group, task in rows] == [
        (jobs[0].id, first.id, 'pcs', 3), (jobs[0].id, first.id, 'pcs', 4),
        (jobs[1].id, second.id, 'pcs', 3), (jobs[1].id, second.id, 'firstcycling', 3),
    ]
    assert rows[0][1].request_url == 'https://www.procyclingstats.com/rider/a-rider-3/road'
    assert rows[0][0].id == rows[1][0].id
    assert rows[0][0].requested_count == 2
    assert rows[2][1].request_url == 'https://www.procyclingstats.com/rider/b-rider-3/road'
    assert rows[2][0].id == rows[3][0].id
    assert rows[2][0].workflow_type == ACTIVITY_CHECK
    assert all(job.last_run_on == NOW.date() for job in jobs)


def test_identity_batch_skips_active_and_recent_pcs_checks(namespaces):
    (first, engine), _ = namespaces
    active = enqueue(first, 1, status='queued')
    recent = enqueue(first, 2, status='success', days_ago=1)
    for task in (active, recent):
        task.related_to_id = task.related_to_table = None
    recent.request_url = None
    recent.request_params_json = '{"rider_slug": "a-rider-2"}'
    db.session.commit()
    enqueue(first, 3, provider='firstcycling', status='queued')
    with engine.begin() as conn:
        conn.execute(text("UPDATE rider SET pcs_identity_status='verified' WHERE id=4"))
    ids = worker.enqueue_rider_check(
        IDENTITY_CHECK, NOW, worker.enqueue_group, first,
        {'riders_per_run': 2, 'min_days_since_check': 3},
    )
    db.session.commit()
    assert len(ids) == 1
    tasks = ExternalCallTask.query.filter_by(task_group_id=ids[0]).order_by(ExternalCallTask.id).all()
    assert [(task.provider, task.related_to_id) for task in tasks] == [('pcs', 3), ('pcs', 5)]


def test_scheduled_activity_respects_recent_race_results(namespaces):
    (first, _), _ = namespaces
    race = FirstCyclingRace(race_id=999991, season_year=2026, end_date=NOW.date() - timedelta(days=2))
    db.session.add(FirstCyclingRaceResult(race=race, rider_id=990001))
    job = ScheduledJob(name='Activity', job_type=ACTIVITY_CHECK, namespace_id=first.id,
                       enabled=True, run_at=time(8), params={'rider_id': 1, 'recent_activity_days': 7})
    db.session.add(job)
    db.session.commit()
    worker._queue_due_scheduled_job(job.id, NOW)
    assert not ExternalCallTaskGroup.query.filter_by(scheduled_job_id=job.id).count()
    assert job.last_run_on == NOW.date()


def test_run_now_uses_only_selected_rider_and_preserves_job(namespaces, monkeypatch):
    (first, _), (second, _) = namespaces
    user = User(username=f'run-now-{uuid4().hex}', is_active=True)
    job = ScheduledJob(name='Identity', job_type=IDENTITY_CHECK, namespace_id=second.id,
                       enabled=False, run_at=time(8), params={'riders_per_run': 2}, last_run_on=NOW.date())
    db.session.add_all([user, job])
    db.session.commit()
    submitted = []
    monkeypatch.setattr(worker, 'submit_external_group', submitted.append)
    try:
        ids = worker.run_rider_check_now.run(IDENTITY_CHECK, second.id, user.id, {'riders_per_run': 3}, job_id=job.id)
        assert len(ids) == 1 and ids == submitted
        for group_id in ids:
            group = db.session.get(ExternalCallTaskGroup, group_id)
            assert (group.namespace_id, group.origin, group.executed_by_id) == (second.id, 'manual', user.id)
            assert group.scheduled_job_id == job.id
            assert [task.related_to_id for task in ExternalCallTask.query.filter_by(task_group_id=group.id).order_by(ExternalCallTask.id)] == [1, 2, 3]
        assert not ExternalCallTaskGroup.query.filter_by(namespace_id=first.id).count()
        assert job.last_run_on == NOW.date() and not job.enabled and job.params == {'riders_per_run': 2}
    finally:
        db.session.delete(user)
        db.session.commit()


def test_rider_job_form_checks_namespace_and_links(namespaces, client, monkeypatch):
    (first, first_engine), (second, second_engine) = namespaces
    with second_engine.begin() as conn:
        conn.execute(Rider.__table__.update().where(Rider.id == 2).values(first_cycling_id=None))
    with first_engine.begin() as conn:
        conn.execute(Rider.__table__.insert().values(id=8, pcs_slug='only-in-first', first_cycling_id=999999))
    user = User(username=f'schedule-manager-{uuid4().hex}', is_active=True)
    user.roles.append(Role.query.filter_by(name='integrations_manager').one())
    db.session.add(user)
    db.session.commit()
    try:
        with client.session_transaction() as session:
            session['_user_id'] = str(user.id)
        path = f'/n/{first.slug}/admin/integrations'
        page = client.get(f'{path}?tab=scheduler&new=1&job_type={IDENTITY_CHECK}&namespace_id={second.id}')
        assert page.status_code == 200
        assert 'name="rider_id"' not in page.get_data(as_text=True)
        assert 'name="riders_per_run"' in page.get_data(as_text=True)
        form = dict(job_type=IDENTITY_CHECK, name='Rider B', run_at='08:00', namespace_id=second.id, riders_per_run=2)
        assert client.post(f'{path}/scheduler', data={**form, 'riders_per_run': 0}).status_code == 400
        assert client.post(f'{path}/scheduler', data={**form, 'riders_per_run': 1001}).status_code == 400
        assert client.post(f'{path}/scheduler', data={**form, 'namespace_id': ''}).status_code == 400
        assert client.post(f'{path}/scheduler', data={**form, 'rider_id': 8}).status_code == 302
        job = ScheduledJob.query.filter_by(name='Rider B').one()
        assert job.namespace_id == second.id and job.params == {'riders_per_run': 2, 'min_days_since_check': 0} and not job.enabled
        assert client.post(f'{path}/scheduler', data={**form, 'job_id': job.id, 'namespace_id': first.id}).status_code == 400

        sent = []
        monkeypatch.setattr(worker.run_rider_check_now, 'delay', lambda *args, **kwargs: sent.append((args, kwargs)))
        assert client.post(f'{path}/scheduler', data={**form, 'job_id': job.id, 'riders_per_run': 3,
                                                     'action': 'run_now'}).status_code == 302
        assert sent == [((IDENTITY_CHECK, second.id, user.id, {'riders_per_run': 3, 'min_days_since_check': 0}),
                         {'job_id': job.id})]
        db.session.refresh(job)
        assert job.params['riders_per_run'] == 2
    finally:
        db.session.delete(user)
        db.session.commit()


@pytest.mark.parametrize('decision, expected_dob, expected_identity', [
    ('approve', 20010101, 'review'), ('reject', 20000101, 'verified'),
])
def test_pcs_check_uses_applied_dob_while_attribute_proposal_is_pending(
        namespaces, monkeypatch, decision, expected_dob, expected_identity):
    class Clock(datetime):
        offset = timedelta()

        @classmethod
        def utcnow(cls):
            return datetime.utcnow() + cls.offset

    monkeypatch.setattr(worker, 'datetime', Clock)
    (namespace, first), (_, second) = namespaces
    with first.begin() as conn:
        field_configuration.seed_fields(conn, 'PCM2026')
        policy = field_configuration.stored_fields(conn, 'rider')[('rider', 'birth_date')]
        assert policy['is_require_approval']
        change_id = attribute_changes.propose(conn, 'rider', 1, 'birth_date', '2001-01-01', None)
        assert conn.scalar(text('SELECT birth_date FROM rider WHERE id=1')) == 20000101
        assert conn.execute(text('SELECT status,applied_at FROM cdb_changes WHERE id=:id'),
                            {'id': change_id}).one() == ('pending', None)
    monkeypatch.setattr(worker, 'fetch_profile', lambda *args: {
        'profile': {'birthdate': '2000-01-01', 'display_name': 'A Rider'}, 'rows': [],
    })
    task = enqueue(namespace, 1)
    assert worker.execute_task(task.id)
    with first.begin() as conn:
        assert conn.execute(text('SELECT birth_date,pcs_identity_status FROM rider WHERE id=1')).one() == (
            20000101, 'verified',
        )
        assert conn.execute(text('SELECT status,applied_at FROM cdb_changes WHERE id=:id'),
                            {'id': change_id}).one() == ('pending', None)
        attribute_changes.decide(conn, 'rider', change_id, decision, None)
        assert conn.scalar(text('SELECT birth_date FROM rider WHERE id=1')) == expected_dob
    # The second synthetic fetch occurs after the queue's mandatory PCS spacing.
    Clock.offset = timedelta(seconds=10)
    task = enqueue(namespace, 1)
    assert worker.execute_task(task.id)
    with first.connect() as conn:
        assert conn.execute(text('SELECT birth_date,pcs_identity_status FROM rider WHERE id=1')).one() == (
            expected_dob, expected_identity,
        )
    with second.connect() as conn:
        assert conn.execute(text('SELECT birth_date,pcs_identity_status FROM rider WHERE id=1')).one() == (
            20000101, 'unknown',
        )


@pytest.mark.parametrize('pcs_dob, expected_status, stored_dob', [
    ('2000-01-01', 'verified', date(2000, 1, 1)), ('2001-01-01', 'review', date(2001, 1, 1)),
    ('', 'review', None), (None, 'failed', date(2000, 2, 2)),
])
def test_pcs_completion_updates_only_linked_rider_and_persists_facts(
        namespaces, monkeypatch, pcs_dob, expected_status, stored_dob):
    (namespace, first), (_, second) = namespaces
    task = enqueue(namespace, 1)
    with first.begin() as conn:
        conn.execute(text("""
            UPDATE rider SET pcs_identity_verified_override=TRUE, pcs_birth_date='2000-02-02' WHERE id=1
        """))

    def fetch(*args):
        if pcs_dob is None:
            raise ValueError('Rider not found')
        payload = {
            'profile': {'birthdate': pcs_dob, 'display_name': 'A Rider'},
            'rows': [{
                'year': 2026, 'date': '2026-05-10', 'race_id': 'race-2026',
                'race_url': 'https://www.procyclingstats.com/race/example/2026/result',
                'race_name': 'Race', 'race_category': '1.1', 'race_type': 'UCI', 'stage_number': None,
                'stage_name': '', 'row_type': 'one_day_result', 'result': '2',
                'participation_status': 'confirmed_participation', 'confirmed_participation': True,
            }],
        }
        payload['latest_participation'] = payload['rows'][0]
        return payload

    monkeypatch.setattr(worker, 'fetch_profile', fetch)
    assert worker.execute_task(task.id)
    assert task.status == ('failed' if pcs_dob is None else 'success')
    with first.connect() as conn:
        row = conn.execute(text('SELECT * FROM rider WHERE id=1')).one()
        assert (row.pcs_identity_status, row.pcs_birth_date) == (expected_status, stored_dob)
        assert row.pcs_identity_verified_override and row.pcs_latest_updated_at == task.finished_at
    with second.connect() as conn:
        assert conn.execute(text('SELECT pcs_identity_status, pcs_birth_date FROM rider WHERE id=1')).one() == ('unknown', None)
    assert PcsRider.query.filter_by(rider_slug='a-rider-1').count() == (pcs_dob is not None)
    assert PcsRiderResult.query.join(PcsRider).filter(PcsRider.rider_slug == 'a-rider-1').count() == (pcs_dob is not None)
    if pcs_dob is not None:
        profile = PcsRider.query.filter_by(rider_slug='a-rider-1').one()
        assert profile.latest_participation_date == date(2026, 5, 10)
        assert profile.latest_participation_race_name == 'Race'
        assert profile.latest_participation_result_position == '2'


def test_completion_preserves_relinked_rider_and_saves_fc_profile(app, namespaces, monkeypatch):
    (namespace, engine), _ = namespaces
    pcs = enqueue(namespace, 1)
    fc = enqueue(namespace, 1, provider='firstcycling')
    with engine.begin() as conn:
        conn.execute(text("UPDATE rider SET pcs_slug='replacement-slug' WHERE id=1"))
    monkeypatch.setitem(app.config, 'FIRST_CYCLING_API_PATH', 'synthetic')
    monkeypatch.setattr(worker, 'fetch_profile', lambda provider, params:
                        {'profile': {'birthdate': '2000-01-01'}, 'rows': []} if provider == 'pcs'
                        else {'description': {'firstName': 'A', 'lastName': 'Rider', 'birthDate': '2000-01-01'}})
    assert worker.execute_task(pcs.id) and worker.execute_task(fc.id)
    assert pcs.status == fc.status == 'success'
    with engine.connect() as conn:
        assert conn.execute(text('SELECT pcs_latest_updated_at FROM rider WHERE id=1')).scalar_one() is None
    assert FirstCyclingRider.query.filter_by(rider_id=990001).one().name == 'A Rider'


def test_pcs_completion_rejects_mismatched_namespace_database(namespaces, monkeypatch):
    (namespace, first), (_, second) = namespaces
    task = enqueue(namespace, 1)
    monkeypatch.setattr(Namespace, 'build_connection_string', lambda self: second.url)
    monkeypatch.setattr(worker, 'fetch_profile', lambda *args: {'profile': {'birthdate': '2000-01-01'}, 'rows': []})
    assert worker.execute_task(task.id)
    assert task.status == 'failed' and task.finished_at is not None
    assert task.http_status == 200
    assert PcsRider.query.filter_by(rider_slug='a-rider-1').count() == 0
    for engine in (first, second):
        with engine.connect() as conn:
            assert conn.execute(text('SELECT pcs_latest_updated_at FROM rider WHERE id=1')).scalar_one() is None


def test_manual_pcs_completion_links_the_unique_slug_in_its_namespace(namespaces, monkeypatch):
    (namespace, first), (_, second) = namespaces
    group = worker.enqueue_group([dict(provider='pcs', endpoint='get_rider_profile',
                                       params={'rider_slug': 'a-rider-1'})], namespace_id=namespace.id)
    db.session.commit()
    task = ExternalCallTask.query.filter_by(task_group_id=group.id).one()
    monkeypatch.setattr(worker, 'fetch_profile', lambda *args: {'profile': {'birthdate': '2000-01-01'}, 'rows': []})
    assert worker.execute_task(task.id)
    assert (task.status, task.related_to_table, task.related_to_id) == ('success', 'rider', 1)
    with first.connect() as conn:
        assert conn.execute(text('SELECT pcs_identity_status FROM rider WHERE id=1')).scalar_one() == 'verified'
    with second.connect() as conn:
        assert conn.execute(text('SELECT pcs_identity_status FROM rider WHERE id=1')).scalar_one() == 'unknown'


def test_rider_page_queues_only_one_pcs_task_in_selected_namespace(app, namespaces, client, monkeypatch):
    (first, _), (second, engine) = namespaces
    profile_url = f'/n/{second.slug}/riders/1'
    check_url = f'{profile_url}/check-identity'
    with engine.begin() as conn:
        conn.execute(text("UPDATE rider SET first_cycling_id=NULL, pcs_slug='0', "
                          "first_name='B Rider', last_name='1' WHERE id=1"))
        conn.execute(text("UPDATE rider SET pcs_slug=NULL WHERE id=2"))
        conn.execute(text("UPDATE rider SET is_deleted=TRUE WHERE id=3"))
    viewer_role = Role.query.filter_by(name='viewer').one()
    admin_role = Role.query.filter_by(name='admin').one()
    viewer = User(username=uuid4().hex, is_active=True, roles=[viewer_role])
    admin = User(username=uuid4().hex, is_active=True, roles=[admin_role])
    db.session.add_all([viewer, admin])
    db.session.commit()
    submitted = []
    monkeypatch.setattr(worker, 'submit_external_group', submitted.append)

    def request(path, **kwargs):
        with app.app_context():
            return client.open(path, **kwargs)

    try:
        assert request(check_url, method='POST').status_code == 302
        with client.session_transaction() as session:
            session['_user_id'] = str(viewer.id)
            session['_fresh'] = True
        page = request(profile_url)
        assert page.status_code == 200
        assert not BeautifulSoup(page.data, 'html.parser').select('#rider-identity button[aria-label="Check PCS identity"]')
        assert request(check_url, method='POST').status_code == 403

        with client.session_transaction() as session:
            session['_user_id'] = str(admin.id)
            session['_fresh'] = True
        page = request(profile_url)
        assert page.status_code == 200
        markup = BeautifulSoup(page.data, 'html.parser')
        assert not markup.select('#rider-identity form[action$="/check-identity"]')
        assert not markup.select('#rider-data-actions button[value="rider_data"]')
        assert not BeautifulSoup(request(f'/n/{second.slug}/riders/2').data, 'html.parser').select(
            '#rider-identity button[aria-label="Check PCS identity"]')
        assert request(f'/n/{second.slug}/riders/2/check-identity', method='POST').status_code == 302
        assert request(f'/n/{second.slug}/riders/3/check-identity', method='POST').status_code == 404
        assert request('/n/missing/riders/1/check-identity', method='POST').status_code == 404
        assert not submitted

        response = request(check_url, method='POST', data={'rider_slug': 'a-rider-1', 'namespace_id': first.id})
        assert response.location == profile_url
        group = ExternalCallTaskGroup.query.filter_by(executed_by_id=admin.id).one()
        assert submitted == [group.id]
        assert (group.namespace_id, group.provider, group.origin, group.requested_count) == (
            second.id, 'pcs', 'manual', 1,
        )
        task = ExternalCallTask.query.filter_by(task_group_id=group.id).one()
        assert (task.provider, task.endpoint, task.related_to_table, task.related_to_id) == (
            'pcs', 'get_rider_profile', 'rider', 1,
        )
        assert task.request_url == 'https://www.procyclingstats.com/rider/b-rider-1/road'
        assert json.loads(task.request_params_json) == {'rider_slug': 'b-rider-1'}
        monkeypatch.setattr(worker, 'fetch_profile', lambda *args: {
            'profile': {'birthdate': '2000-01-01'}, 'rows': [],
        })
        assert worker.execute_task(task.id)
        with engine.connect() as conn:
            assert conn.execute(text('SELECT pcs_slug FROM rider WHERE id=1')).scalar_one() == 'b-rider-1'
    finally:
        db.session.delete(viewer)
        db.session.delete(admin)
        db.session.commit()


def test_rider_page_fetches_both_providers_in_selected_namespace(app, namespaces, client, monkeypatch):
    (first, first_engine), (second, engine) = namespaces
    profile_url = f'/n/{second.slug}/riders/1'
    fetch_url = f'{profile_url}/fetch-data'
    user = User(username=uuid4().hex, is_active=True, roles=[Role.query.filter_by(name='admin').one()])
    db.session.add(user)
    db.session.commit()
    submitted = []
    monkeypatch.setattr(worker, 'submit_external_group', submitted.append)

    def request(path, **kwargs):
        with app.app_context():
            return client.open(path, **kwargs)

    try:
        assert request(fetch_url, method='POST').status_code == 302
        with client.session_transaction() as session:
            session['_user_id'] = str(user.id)
            session['_fresh'] = True
        for permission, denied_method, allowed_method in (
            ('_can_check_rider_identity', 'pcs.get_rider_profile', 'firstcycling_only'),
            ('_can_run_firstcycling_integrations', 'firstcycling_only', 'pcs.get_rider_profile'),
        ):
            with monkeypatch.context() as patch:
                patch.setattr(routes, permission, lambda: False)
                assert request(fetch_url, method='POST').status_code == 403
                assert request(fetch_url, method='POST', data={'method': denied_method}).status_code == 403
                markup = BeautifulSoup(request(profile_url).data, 'html.parser')
                assert [button['value'] for button in markup.select('#rider-data-actions button[name="method"]')] == [
                    allowed_method,
                ]
        assert request(fetch_url, method='POST', data={'method': 'unknown'}).status_code == 400
        markup = BeautifulSoup(request(profile_url).data, 'html.parser')
        actions = markup.select_one('#rider-header #rider-data-actions')
        assert actions.select_one('button[data-bs-toggle="dropdown"]').get_text(strip=True) == 'Actions >'
        assert [button.get_text(strip=True) for button in actions.select('.dropdown-menu button')] == [
            'Add to Data Manager Group', 'Fetch > All', 'Fetch > FirstCycling', 'Fetch > PCS',
        ]
        assert actions.select_one('[data-bs-target="#rider-debug-modal"]')
        assert {button['formaction'] for button in actions.select('button[name="method"]')} == {fetch_url}
        assert not markup.select('#rider-identity form[action$="/check-identity"]')
        list_url = f'/n/{second.slug}/riders'
        roster = BeautifulSoup(request(list_url).data, 'html.parser')
        assert roster.select_one('table.rider-search-table th:nth-child(2)').get_text(strip=True) == 'Actions'
        assert roster.select_one('#rider-table-title') is None
        toolbar = roster.select_one('#rider-table-toolbar')
        anchored_controls = toolbar.find_parent(class_='record-table-toolbar')
        selection = anchored_controls.find_parent('form', id='rider-selection-form')
        result_count = anchored_controls.select_one('#rider-result-count')
        assert selection.select_one('.riders-table')
        assert result_count.parent.select_one('#per_page')['form'] == 'riders-filters-form'
        assert not toolbar.select_one('#per_page')
        assert result_count.parent.parent.select_one('#rider-selection-count')
        assert result_count.parent.parent.select_one('#clear-rider-selection')
        assert toolbar.select_one('#rider-view-switcher #rider-view')
        assert toolbar.select_one('.dropdown button[data-bs-toggle="dropdown"]')
        assert not toolbar.select_one('#rider-snapshot-updated')
        assert toolbar.select_one('#refresh-riders')
        row = roster.select_one(f'.rider-row-actions:has(button[formaction="{fetch_url}"])')
        assert 'rider-selection-cell' in row.find_previous_sibling('td')['class']
        assert row.select_one('button[data-bs-toggle="dropdown"]').get_text(strip=True) == '>'
        add = row.select_one('button[name="rider_ids"]')
        picker_form = roster.select_one(f'form[id="{add["form"]}"]')
        picker = request(picker_form['action'], method='POST',
                         data={'action': picker_form.select_one('[name="action"]')['value'], 'rider_ids': add['value']})
        assert picker.status_code == 200
        assert BeautifulSoup(picker.data, 'html.parser').select_one('input[name="rider_ids"]')['value'] == '1'
        with monkeypatch.context() as patch:
            patch.setattr(Namespace, 'build_connection_string', lambda self: first_engine.url)
            assert request(fetch_url, method='POST').status_code == 404
        with engine.begin() as conn:
            conn.execute(text('UPDATE rider SET first_cycling_id=NULL WHERE id=1'))
            conn.execute(text('UPDATE rider SET is_deleted=TRUE WHERE id=3'))
        assert request(fetch_url, method='POST').status_code == 302
        markup = BeautifulSoup(request(profile_url).data, 'html.parser')
        assert [button['value'] for button in markup.select('#rider-data-actions button[name="method"]')] == [
            'pcs.get_rider_profile',
        ]
        assert request(f'/n/{second.slug}/riders/3/fetch-data', method='POST').status_code == 404
        assert request(f'/n/{second.slug}/riders/999/fetch-data', method='POST').status_code == 404
        assert request('/n/missing/riders/1/fetch-data', method='POST').status_code == 404
        assert not submitted
        with engine.begin() as conn:
            conn.execute(text('UPDATE rider SET first_cycling_id=991001 WHERE id=1'))
        response = request(fetch_url, method='POST', data={'namespace_id': first.id, 'rider_id': 2})
        assert response.status_code == 302 and response.location == profile_url
        group = ExternalCallTaskGroup.query.filter_by(executed_by_id=user.id).one()
        assert submitted == [group.id]
        assert (group.namespace_id, group.requested_count, group.workflow_type) == (second.id, 3, None)
        tasks = ExternalCallTask.query.filter_by(task_group_id=group.id).order_by(ExternalCallTask.id).all()
        assert [(task.sync_type, task.related_to_table, task.related_to_id) for task in tasks] == [
            ('pcs.get_rider_profile', 'rider', 1), ('firstcycling.get_rider_profile', 'rider', 1),
            ('firstcycling.get_rider_image', 'rider', 1),
        ]
        assert json.loads(tasks[0].request_params_json) == {'rider_slug': 'b-rider-1'}
        assert json.loads(tasks[1].request_params_json) == {'rider_id': 991001}
        assert json.loads(tasks[2].request_params_json) == {'rider_id': 991001, 'season_year': 2026}
        assert tasks[2].request_url == 'https://firstcycling.com/img/rider/2026/991001.png'
        for method, sync_types in (
            ('firstcycling_only', ['firstcycling.get_rider_profile', 'firstcycling.get_rider_image']),
            ('pcs.get_rider_profile', ['pcs.get_rider_profile']),
        ):
            response = request(fetch_url, method='POST', data={'method': method, 'return_to': 'riders'})
            assert response.status_code == 302 and response.location == list_url
            new_group = db.session.get(ExternalCallTaskGroup, submitted[-1])
            assert new_group.namespace_id == second.id
            new_tasks = ExternalCallTask.query.filter_by(task_group_id=new_group.id).order_by(ExternalCallTask.id).all()
            assert [task.sync_type for task in new_tasks] == sync_types
            assert {task.related_to_id for task in new_tasks} == {1}
    finally:
        db.session.rollback()
        db.session.delete(user)
        db.session.commit()


def test_rider_header_shows_stored_photo_for_selected_namespace_year(app, namespaces, client, tmp_path, monkeypatch):
    (first, _), (second, _) = namespaces
    user = User(username=uuid4().hex, is_active=True, roles=[Role.query.filter_by(name='admin').one()])
    db.session.add(user)
    db.session.commit()
    monkeypatch.setitem(app.config, 'FILESTORE_ROOT', str(tmp_path))
    photo = tmp_path / 'photos/firstcycling/2026/990001.png'
    photo.parent.mkdir(parents=True)
    photo.touch()

    try:
        with client.session_transaction() as session:
            session['_user_id'] = str(user.id)
            session['_fresh'] = True

        def header_for(namespace, rider_id):
            with app.app_context():
                response = client.get(f'/n/{namespace.slug}/riders/{rider_id}')
            assert response.status_code == 200
            return BeautifulSoup(response.data, 'html.parser').select_one('#rider-header')

        header = header_for(second, 1)
        portrait = header.select_one('img.rider-portrait')
        identity = portrait.find_next_sibling('div')
        assert portrait['src'] == '/static/rider-images/2026/990001.png'
        assert identity.select_one('#rider-name-title')
        assert identity.select_one('#rider-identifiers')
        assert header_for(first, 1).find('img') is None
        assert header_for(second, 2).find('img') is None
    finally:
        db.session.delete(user)
        db.session.commit()


def test_data_manager_fetch_all_queues_images_and_can_cancel_the_run(app, namespaces, client, monkeypatch):
    (first, _), (second, _) = namespaces
    user = User(username=uuid4().hex, is_active=True, roles=[Role.query.filter_by(name='admin').one()])
    db.session.add(user)
    db.session.commit()
    submitted = []
    monkeypatch.setattr(routes, 'submit_external_group', submitted.append)
    path = f'/n/{second.slug}/data-manager'

    try:
        with client.session_transaction() as session:
            session['_user_id'] = str(user.id)
            session['_fresh'] = True
        with app.app_context():
            group_path = client.post(path, data={'action': 'create', 'object_type': 'rider',
                                                 'name': 'Photo refresh', 'rider_ids': '1,2,1'}).location
            response = client.post(group_path, data={'action': 'fetch', 'method': 'rider_data',
                                                     'rider_ids': '1,2,1', 'request_key': uuid4().hex,
                                                     'namespace_id': first.id})
        assert response.status_code == 302
        group = ExternalCallTaskGroup.query.filter_by(executed_by_id=user.id).one()
        assert submitted == [group.id]
        assert (group.namespace_id, group.requested_count) == (second.id, 6)
        assert group.data_manager_group_id == int(group_path.rsplit('/', 1)[-1])
        images = ExternalCallTask.query.filter_by(task_group_id=group.id, endpoint='get_rider_image')
        assert [(task.related_to_id, task.request_url) for task in images.order_by(ExternalCallTask.id)] == [
            (1, 'https://firstcycling.com/img/rider/2026/990001.png'),
            (2, 'https://firstcycling.com/img/rider/2026/990002.png'),
        ]
        with app.app_context():
            response = client.post(group_path, data={'action': 'cancel_run', 'run_id': group.id})
        assert response.status_code == 302
        db.session.refresh(group)
        assert group.status == 'cancelled'
    finally:
        db.session.rollback()
        db.session.delete(user)
        db.session.commit()


@pytest.mark.parametrize('denied_provider', ['pcs', 'firstcycling'])
def test_mixed_group_requires_every_method_permission(app, namespaces, client, monkeypatch, denied_provider):
    (_, _), (namespace, _) = namespaces
    user = User(username=uuid4().hex, is_active=True, roles=[
        Role.query.filter_by(name='viewer').one(),
        Role.query.filter_by(name='integrations_manager').one(),
    ])
    db.session.add(user)
    db.session.commit()
    path = f'/n/{namespace.slug}/data-manager'
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    permission = '_can_check_rider_identity' if denied_provider == 'pcs' else '_can_run_firstcycling_integrations'
    submitted = []
    monkeypatch.setattr(routes, 'submit_external_group', submitted.append)
    try:
        with app.app_context():
            group_path = client.post(path, data={'action': 'create', 'object_type': 'rider',
                                                 'name': 'Mixed run', 'rider_ids': '1'}).location
            fetch = {'action': 'fetch', 'method': 'rider_data', 'rider_ids': '1', 'request_key': uuid4().hex}
            assert client.post(group_path, data=fetch).status_code == 302
            assert len(submitted) == 1
            monkeypatch.setattr(routes, permission, lambda: False)
            page = BeautifulSoup(client.get(group_path).data, 'html.parser')
            assert not page.select('button[value="rider_data"], button[value="cancel_run"]')
            assert client.post(group_path, data={**fetch, 'request_key': uuid4().hex}).status_code == 403
            assert client.post(group_path, data={'action': 'cancel_run', 'run_id': submitted[0]}).status_code == 403
        db.session.expire_all()
        assert len(submitted) == 1
        group = db.session.get(ExternalCallTaskGroup, submitted[0])
        assert group.status == 'queued' and group.requested_count == 3
        assert ExternalCallTask.query.filter_by(task_group_id=group.id).count() == 3
    finally:
        db.session.delete(user)
        db.session.commit()


def test_retired_bulk_tasks_routes_preserve_external_call_history(app, namespaces, client):
    (first, _), (second, _) = namespaces
    user = User(username=uuid4().hex, is_active=True, roles=[Role.query.filter_by(name='admin').one()])
    db.session.add(user)
    db.session.commit()
    task = enqueue(first, 1, status='success')
    group_id = task.task_group_id
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    try:
        with app.app_context():
            for path in ('/riders/bulk-tasks', f'/n/{first.slug}/riders/bulk-tasks'):
                assert client.get(path + '?tab=groups').status_code == 404
                assert client.get(path + f'?tab=editor&group_id={group_id}').status_code == 404
                assert client.post(path, data={'action': 'cancel', 'group_id': group_id}).status_code == 404
            admin_path = f'/admin/integrations/task-groups/{group_id}'
            assert client.get(f'/n/{first.slug}{admin_path}').status_code == 200
            assert client.get(f'/n/{second.slug}{admin_path}').status_code == 404
            assert b'/riders/bulk-tasks' not in client.get(f'/n/{first.slug}/data-manager').data
        db.session.refresh(task)
        assert task.status == 'success'
    finally:
        db.session.rollback()
        db.session.delete(user)
        db.session.commit()


def test_riders_actions_create_or_add_to_open_rider_groups(app, namespaces, client):
    (first, engine), (second, _) = namespaces
    user = User(username=uuid4().hex, is_active=True, roles=[Role.query.filter_by(name='stat_editor').one()])
    db.session.add(user)
    db.session.commit()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    index = f'/n/{first.slug}/data-manager'

    def request(url, data=None):
        with app.app_context():
            return client.get(url) if data is None else client.post(url, data=data)

    try:
        page = BeautifulSoup(request(f'/n/{first.slug}/riders').data, 'html.parser')
        identity = BeautifulSoup(request(f'/n/{first.slug}/review?object=rider&tab=identity').data, 'html.parser')
        for markup in (page, identity):
            assert [item.get_text(strip=True) for item in markup.select(
                '.dropdown-menu button[form="rider-selection-form"]'
            )] == ['Create New Group', 'Add to Group']
        create, add = page.select('.dropdown-menu button[form="rider-selection-form"]')

        def choose(button, ids):
            return BeautifulSoup(request(button['formaction'], {button['name']: button['value'],
                                                              'rider_ids': ids}).data, 'html.parser')

        existing = choose(add, '1')
        assert 'There are no open rider groups' in existing.get_text()
        assert not existing.select('#new-data-group, #existing-data-group')
        new = choose(create, '1,1')
        form = new.select_one('#new-data-group form')
        assert form.select_one('input[name="rider_ids"]')['value'] == '1'
        assert not new.select('#existing-data-group')
        open_group = request(form['action'], dict(action='create', object_type='rider',
                                                  name='Open riders', rider_ids='1')).location
        finished = request(index, dict(action='create', object_type='rider', name='Finished riders')).location
        assert request(finished, {'action': 'done'}).status_code == 302
        race_group = request(index, dict(action='create', object_type='race', name='Open races')).location
        request(f'/n/{second.slug}/data-manager', dict(action='create', object_type='rider', name='Other namespace'))
        default_page = BeautifulSoup(request(index).data, 'html.parser')
        filters = default_page.select_one('.panel-card #group-filters-form')
        assert filters['method'] == 'get' and filters['action'] == index
        assert [(option['value'], option.get_text(strip=True)) for option in filters.select('#group-status-filter option')] == [
            ('open', 'Open'), ('done', 'Closed'),
        ]
        assert filters.select_one('#group-status-filter option[selected]')['value'] == 'open'
        assert not default_page.select('nav[aria-label="Group status"]')
        closed = BeautifulSoup(request(index + '?status=done&object_type=rider').data, 'html.parser')
        assert closed.select_one('#group-status-filter option[selected]')['value'] == 'done'
        assert closed.select_one('#group-filter option[selected]')['value'] == 'rider'
        assert [link.get_text(strip=True) for link in closed.select('tbody th a')] == ['Finished riders']
        assert b'No closed groups.' in request(index + '?status=done&object_type=race').data
        existing = choose(add, '1,2')
        assert not existing.select('#new-data-group')
        assert not existing.select('#group-filters-form')
        groups = existing.select('#existing-data-group option')
        assert [option.get_text(strip=True) for option in groups] == ['Open riders (1)']
        form = existing.select_one('#existing-data-group').find_parent('form')
        payload = {item['name']: item['value'] for item in form.select('input[name]:not([name="csrf_token"])')}
        assert request(form['action'], {**payload, 'group_id': finished.rsplit('/', 1)[-1]}).status_code == 409
        assert request(form['action'], {**payload, 'group_id': race_group.rsplit('/', 1)[-1]}).status_code == 404
        assert request(form['action'], {**payload, 'group_id': groups[0]['value']}).location == open_group
        with engine.connect() as conn:
            assert conn.execute(text('SELECT target_id FROM data_manager_group_item ORDER BY target_id')).scalars().all() == [1, 2]
            assert conn.scalar(text('SELECT COUNT(*) FROM rider_list')) == 0
        assert not ExternalCallTaskGroup.query.filter_by(namespace_id=first.id).first()
    finally:
        db.session.rollback()
        db.session.delete(user)
        db.session.commit()


def test_data_manager_preserves_membership_across_fetches_and_namespaces(app, namespaces, client, monkeypatch):
    (first, first_engine), (second, second_engine) = namespaces
    approver_role = Role.query.filter_by(name='stat_editor_approver').one()
    user = User(username=uuid4().hex, is_active=True, roles=[
        Role.query.filter_by(name=name).one()
        for name in ('stat_editor', 'integrations_manager', 'database_editor')
    ])
    reviewer = User(username=uuid4().hex, is_active=True, roles=[approver_role])
    db.session.add_all([user, reviewer])
    db.session.commit()
    submitted = []
    monkeypatch.setattr(routes, 'submit_external_group', submitted.append)
    first_path = f'/n/{first.slug}/data-manager'
    second_path = f'/n/{second.slug}/data-manager'

    def request(path, data=None):
        with app.app_context():
            response = client.get(path) if data is None else client.post(path, data=data)
        db.session.expire_all()
        return response

    def login(account):
        with client.session_transaction() as session:
            session['_user_id'] = str(account.id)
            session['_fresh'] = True

    try:
        assert request(first_path).status_code == 302
        login(user)
        choose = request(first_path, {'object_type': 'rider', 'action': 'choose_group', 'rider_ids': '1,2,1'})
        picker = BeautifulSoup(choose.data, 'html.parser')
        assert choose.status_code == 200 and 'Add 2 selected riders' in picker.get_text()
        assert picker.select_one('input[name="rider_ids"]')['value'] == '1,2'

        create = {'action': 'create', 'object_type': 'rider', 'rider_ids': '1,2'}
        first_group = request(first_path, {**create, 'name': 'Spring classics'}).location
        page = request(first_group)
        assert page.status_code == 200
        markup = BeautifulSoup(page.data, 'html.parser')
        assert not markup.select('#riders-filters-form, #data-manager-record-filter, #fetch-method, #edit-type')
        assert markup.select_one('.riders-table')
        assert [option['value'] for option in markup.select('#rider-view option')] == [
            'stats', 'activity', 'attributes', 'identity',
        ]
        actions = markup.select('.dropdown-menu button[form="rider-selection-form"]')
        assert [button.get_text(strip=True) for button in actions] == [
            'Edit Attributes', 'Edit Stats', 'Fetch > All', 'Fetch > PCS', 'Fetch > FirstCycling',
        ]
        config = json.loads(markup.select_one('#rider-table-config').string)
        snapshot = request(config['snapshotUrl'])
        assert snapshot.cache_control.no_store
        assert [row['rider_id'] for row in snapshot.json['riders']] == [1, 2]
        assert request(first_path + '/groups/99').status_code == 404
        assert request(second_path + '/groups/1').status_code == 404
        second_group = request(second_path, {**create, 'name': 'Different roster'}).location
        assert first_group.endswith('/groups/1') and second_group.endswith('/groups/1')
        assert b'Different roster' not in request(first_group).data
        assert b'Spring classics' not in request(second_group).data
        assert request(first_path, {'action': 'add_to_group', 'object_type': 'race',
                                    'group_id': 1, 'race_targets': ''}).status_code == 404
        with monkeypatch.context() as patch:
            patch.setattr(Namespace, 'build_connection_string', lambda self: second_engine.url)
            assert request(first_group).status_code == 404

        data = {'action': 'fetch', 'target': ['rider:1', 'rider:2'], 'method': 'pcs.get_rider_profile',
                'request_key': uuid4().hex}
        login(reviewer)
        assert request(first_group).status_code == 200
        assert request(first_group, data).status_code == 403
        assert request(first_group, {'action': 'batch', 'target': 'rider:1', 'list_type': 'stat'}).status_code == 403
        login(user)
        assert request(first_group, {**data, 'target': 'rider:3'}).status_code == 400
        user_id = user.id

        def fetch_once(_):
            with app.test_client() as concurrent_client:
                with concurrent_client.session_transaction() as session:
                    session['_user_id'] = str(user_id)
                    session['_fresh'] = True
                return concurrent_client.post(first_group, data=data).status_code

        with ThreadPoolExecutor(max_workers=2) as executor:
            assert list(executor.map(fetch_once, range(2))) == [302, 302]
        assert len(submitted) == 1
        run_id = submitted[0]
        run = db.session.get(ExternalCallTaskGroup, run_id)
        assert (run.namespace_id, run.data_manager_group_id, run.requested_count) == (first.id, 1, 2)
        tasks = ExternalCallTask.query.filter_by(task_group_id=run_id).order_by(ExternalCallTask.id).all()
        assert [json.loads(task.request_params_json)['rider_slug'] for task in tasks] == ['a-rider-1', 'a-rider-2']
        assert b'Fetch running' in request(first_path).data
        assert b'Fetch running' not in request(second_path).data
        assert request(first_group, {'action': 'done'}).status_code == 302
        assert b'Mark Done' in request(first_group).data

        run.status = 'partial'
        run.synced_count, run.failed_count = 1, 1
        tasks[0].status, tasks[1].status = 'success', 'failed'
        tasks[1].error_message = 'Profile unavailable'
        db.session.commit()
        markup = BeautifulSoup(request(first_group).data, 'html.parser')
        assert markup.find('button', string='External Calls')
        table = markup.select_one('.external-groups-table')
        assert [cell.get_text(strip=True) for cell in table.select('thead th')] == [
            'Group', 'Name', 'Workflow / Task type', 'Status',
            'Requested', 'Succeeded', 'Failed', 'Origin', 'Created (UTC)',
        ]
        toggle = table.select_one('.external-group-toggle')
        assert toggle.get_text(strip=True) == '(2)' and toggle['aria-expanded'] == 'false'
        calls = table.find(id=toggle['aria-controls'])
        assert calls.has_attr('hidden')
        assert 'Profile unavailable' in calls.get_text()
        assert calls.find('button', string='Retry failed requests')
        assert not BeautifulSoup(request(second_group).data, 'html.parser').select('.external-group-toggle')
        retry = {'action': 'retry', 'run_id': run_id, 'method': data['method'], 'request_key': uuid4().hex}
        assert request(second_group, retry).status_code == 404
        assert request(first_group, retry).status_code == 302
        assert len(submitted) == 2
        retried = ExternalCallTask.query.filter_by(task_group_id=submitted[-1]).one()
        assert retried.related_to_id == 2
        db.session.get(ExternalCallTaskGroup, submitted[-1]).status = 'success'
        db.session.commit()
        assert request(first_group, {'action': 'remove', 'target': 'rider:2'}).status_code == 302
        assert ExternalCallTask.query.filter_by(task_group_id=run_id).count() == 2
        assert request(first_group, {'action': 'done'}).status_code == 302
        assert b'Spring classics' not in request(first_path).data
        assert b'Spring classics' in request(first_path + '?status=done').data
        assert request(first_group, data).status_code == 409
        assert request(first_group, {'action': 'reopen'}).status_code == 302
        fc_only = actions[-1]
        response = request(fc_only['formaction'], {
            'rider_ids': '1', fc_only['name']: fc_only['value'], 'request_key': uuid4().hex,
        })
        assert response.status_code == 302 and response.location.endswith('#data-group-runs')
        cancelled_run = submitted[-1]
        fc_tasks = ExternalCallTask.query.filter_by(task_group_id=cancelled_run).all()
        assert len(fc_tasks) == 2 and {task.provider for task in fc_tasks} == {'firstcycling'}
        cancel = {'action': 'cancel_run', 'run_id': cancelled_run}
        assert request(second_group, cancel).status_code == 404
        assert request(first_group, cancel).status_code == 302
        assert db.session.get(ExternalCallTaskGroup, cancelled_run).status == 'cancelled'
        with first_engine.connect() as conn:
            assert conn.execute(text('SELECT target_id FROM data_manager_group_item')).scalars().all() == [1]
        with second_engine.connect() as conn:
            assert conn.execute(text('SELECT target_id FROM data_manager_group_item ORDER BY target_id')).scalars().all() == [1, 2]
    finally:
        db.session.rollback()
        db.session.delete(user)
        db.session.delete(reviewer)
        db.session.commit()


def test_data_manager_preserves_stat_review_and_fixed_batch_scope(app, namespaces, client, monkeypatch):
    (namespace, engine), _ = namespaces
    roles = [Role.query.filter_by(name=name).one() for name in ('stat_editor', 'stat_editor_approver')]
    editor, reviewer = [
        User(username=uuid4().hex, is_active=True, roles=[role]) for role in roles
    ]
    db.session.add_all([editor, reviewer])
    db.session.commit()
    with engine.begin() as conn:
        conn.execute(text('UPDATE rider SET stat_mo=70 WHERE id=1'))
    monkeypatch.setattr(routes, 'notify_discord_stat_list_saved', lambda *args, **kwargs: True)
    monkeypatch.setattr(routes, 'notify_discord_stat_list_approved', lambda *args, **kwargs: True)
    path = f'/n/{namespace.slug}'
    index = path + '/data-manager'

    def request(url, data=None):
        with app.app_context():
            return client.get(url) if data is None else client.post(url, data=data)

    def login(user):
        with client.session_transaction() as session:
            session['_user_id'] = str(user.id)
            session['_fresh'] = True

    try:
        login(editor)
        group = request(index, {'action': 'create', 'name': 'Stat review', 'object_type': 'rider',
                                'rider_ids': '1,2'}).location
        response = request(group, {'action': 'batch', 'target': 'rider:1', 'list_type': 'stat'})
        assert response.status_code == 302
        assert response.location == path + '/data-manager/batches/1'
        assert b'Standalone edit batches' not in request(index).data
        markup = BeautifulSoup(request(response.location).data, 'html.parser')
        assert markup.find('h2', string='Stat edit batch')
        assert markup.find('a', string='← Stat review')['href'] == group + '#data-group-batches'
        base = path + '/stats-editor/lists/1/'
        assert request(base + 'add-rider', {'rider_id': 2}).status_code == 409
        changes = {'changes_json': json.dumps([{'first_cycling_rider_id': 1, 'stat_name': 'mo', 'final_value': 73}])}
        assert request(base + 'save-stat-deltas', changes).status_code == 302
        assert request(base + 'submit-for-approval', {}).status_code == 302
        assert b'Needs review' in request(index).data
        assert request(base + 'approve-stat-deltas', {}).status_code == 403
        assert request(group, {'action': 'done'}).status_code == 302
        assert b'Mark Done' in request(group).data
        login(reviewer)
        assert request(base + 'approve-stat-deltas', {}).status_code == 302
        assert b'Needs review' not in request(index).data
        assert request(group, {'action': 'done'}).status_code == 302
        assert b'Reopen group' in request(group).data
        login(editor)
        assert request(base + 'save-stat-deltas', changes).status_code == 409
        with engine.connect() as conn:
            assert conn.scalar(text('SELECT stat_mo FROM rider WHERE id=1')) == 73
            assert conn.execute(text('SELECT rider_id FROM rider_list_item')).scalars().all() == [1]
        assert request(group, {'action': 'reopen'}).status_code == 302
        assert request(group, {'action': 'batch', 'target': 'rider:2', 'list_type': 'stat'}).status_code == 302
        with engine.connect() as conn:
            assert conn.execute(text('SELECT rider_list_id, rider_id FROM rider_list_item ORDER BY id')).all() == [(1, 1), (2, 2)]
        editor.roles.append(Role.query.filter_by(name='database_editor').one())
        db.session.commit()
        response = request(group, {'action': 'batch', 'target': 'rider:1', 'list_type': 'attribute'})
        assert b'Attribute edit batch' in request(response.location).data
        proposal = {'list_id': 3, 'attribute_name': 'birth_date', 'value': '2001-01-02'}
        assert request(path + '/attributes/rider/2/propose', proposal).status_code == 404
        assert request(path + '/attributes/rider/1/propose', proposal).status_code == 302
        approve = path + '/stats-editor/lists/3/approve-attributes'
        assert request(approve, {}).status_code == 403
        reviewer.roles.append(Role.query.filter_by(name='database_maintainer').one())
        db.session.commit()
        login(reviewer)
        assert request(approve, {}).status_code == 302
        assert b'Approved attributes' in request(group).data
        with engine.connect() as conn:
            assert conn.scalar(text('SELECT birth_date FROM rider WHERE id=1')) == 20010102
    finally:
        db.session.rollback()
        AuditLog.query.filter(AuditLog.user_id.in_([editor.id, reviewer.id])).delete()
        db.session.delete(editor)
        db.session.delete(reviewer)
        db.session.commit()


def test_data_manager_race_groups_use_catalog_editions_and_namespace_scope(app, namespaces, client, monkeypatch):
    (first, engine), (second, _) = namespaces
    first_year, second_year = first.database_year, second.database_year
    user = User(username=uuid4().hex, is_active=True, roles=[Role.query.filter_by(name='stat_editor').one()])
    linked = FirstCyclingRace(race_id=999991, season_year=first_year, gender='Men',
                             name='Linked race', start_date=date(2025, 6, 1))
    external = FirstCyclingRace(race_id=999992, season_year=first_year, gender='Men',
                               name='Provider race', start_date=date(2025, 6, 1))
    future = FirstCyclingRace(race_id=999993, season_year=first_year, gender='Men',
                             name='Future race', start_date=date(2099, 6, 1))
    other = FirstCyclingRace(race_id=999991, season_year=second_year, gender='Men', name='Other edition')
    db.session.add_all([user, linked, external, future, other])
    db.session.commit()
    with engine.begin() as conn:
        conn.execute(text('INSERT INTO race (id, race_name, first_cycling_id) VALUES (1, :name, :fc), (2, :local, NULL)'),
                     dict(name='Linked CDB race', fc=linked.race_id, local='CDB-only race'))
    submitted = []
    monkeypatch.setattr(routes, 'submit_external_group', submitted.append)
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True

    def request(url, data=None):
        with app.app_context():
            return client.get(url) if data is None else client.post(url, data=data)

    path = f'/n/{first.slug}/data-manager'
    try:
        races = BeautifulSoup(request(f'/n/{first.slug}/races').data, 'html.parser')
        assert races.select_one('.race-select[value="race:2"]:not([disabled])')
        assert races.select_one(f'.race-select[value="firstcycling_race:{external.id}"]')['data-fetch-id'] == '999992'

        create = {'action': 'create', 'object_type': 'race', 'name': 'Calendar'}
        invalid = request(path, {**create, 'race_targets': f'firstcycling_race:{other.id}'})
        assert invalid.status_code == 302 and '/groups/' not in invalid.location
        group = request(path, {**create, 'race_targets': (
            f'race:1,firstcycling_race:{linked.id},race:2,firstcycling_race:{external.id},firstcycling_race:{future.id}'
        )}).location
        markup = request(group).data
        assert b'4 races' in markup and b'No FirstCycling edition' in markup and b'Race has not started' in markup
        run = request(group, {'action': 'fetch', 'target': ['race:1', 'race:2', f'firstcycling_race:{external.id}',
                                                          f'firstcycling_race:{future.id}'],
                              'method': 'race_results', 'request_key': uuid4().hex})
        assert run.status_code == 302 and len(submitted) == 1
        tasks = ExternalCallTask.query.filter_by(task_group_id=submitted[0]).all()
        assert {task.related_to_id for task in tasks} == {linked.id, external.id}
        assert all(json.loads(task.request_params_json)['season_year'] == first.database_year for task in tasks)
    finally:
        db.session.rollback()
        db.session.delete(user)
        db.session.delete(external)
        db.session.delete(future)
        db.session.commit()
