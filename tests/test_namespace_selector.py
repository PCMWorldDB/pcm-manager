"""The shared namespace dropdown selects only available namespaces."""
from uuid import uuid4

from bs4 import BeautifulSoup

from webapp.extensions import db
from webapp.models import Namespace, User


def test_namespace_dropdown_selects_available_namespace_and_removes_page(app, client):
    suffix = uuid4().hex
    with app.app_context():
        user = User(username=f'namespace-selector-{suffix}', is_active=True)
        alpha = Namespace(name=f'Alpha {suffix}', slug=f'alpha-{suffix}',
                          database_name=f'alpha_{suffix}')
        beta = Namespace(name=f'Beta {suffix}', slug=f'beta-{suffix}',
                         database_name=f'beta_{suffix}')
        archived = Namespace(name=f'Archived {suffix}', slug=f'archived-{suffix}',
                             database_name=f'archived_{suffix}', status='archived')
        db.session.add_all([user, alpha, beta, archived])
        db.session.commit()
        user_id = user.id
        alpha_id, beta_id, archived_id = alpha.id, beta.id, archived.id
        beta_slug = beta.slug

    try:
        with client.session_transaction() as session:
            session['_user_id'] = str(user_id)
            session['_fresh'] = True
            session['selected_namespace_id'] = alpha_id

        response = client.get('/account')
        assert response.status_code == 200
        page = BeautifulSoup(response.data, 'html.parser')
        selector = page.select_one('#namespaceDropdown')
        menu = page.select_one('.namespace-menu')
        assert selector is not None and selector.name == 'button'
        assert selector.find_parent(id='sidePanel') is not None
        assert selector.find_parent(class_='dropup') is not None
        assert selector.get('data-bs-toggle') == 'dropdown'
        assert f'Alpha {suffix}' in menu.select_one('.namespace-selected').get_text()
        choices = menu.select('form button')
        assert [button.get_text(strip=True) for button in choices] == [f'Beta {suffix}']
        select_url = choices[0].find_parent('form')['action']
        assert select_url.endswith('/namespace/select')
        assert f'Archived {suffix}' not in menu.get_text()
        assert page.select_one('#darkModeToggle') is not None
        assert page.select_one('a[aria-label="Account"][data-tooltip="Account"]') is not None

        switched = client.post(select_url, data={
            'namespace_id': beta_id,
            'next': 'https://example.invalid/ignored',
        })
        assert switched.status_code == 302
        assert switched.location == f'/n/{beta_slug}/dashboard'
        with client.session_transaction() as session:
            assert session['selected_namespace_id'] == beta_id

        denied = client.post('/namespace/select', data={'namespace_id': archived_id})
        assert denied.status_code == 302
        assert denied.location == f'/n/{beta_slug}/dashboard'
        with client.session_transaction() as session:
            assert session['selected_namespace_id'] == beta_id

        assert client.get('/namespaces').status_code == 404
        assert not any(rule.rule == '/namespaces' for rule in app.url_map.iter_rules())
    finally:
        with app.app_context():
            db.session.delete(db.session.get(Namespace, alpha_id))
            db.session.delete(db.session.get(Namespace, beta_id))
            db.session.delete(db.session.get(Namespace, archived_id))
            db.session.delete(db.session.get(User, user_id))
            db.session.commit()
