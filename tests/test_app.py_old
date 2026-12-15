import http.cookiejar
import json
import threading
from urllib.error import HTTPError
from urllib.request import Request, build_opener, HTTPCookieProcessor

import pytest
import app


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(app, 'DB_PATH', tmp_path / 'household.db')
    app.init_db()
    with app.FAIL_LOCK:
        app.FAILED_LOGINS.clear()
    httpd = app.ThreadingHTTPServer(('127.0.0.1', 0), app.App)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f'http://127.0.0.1:{httpd.server_port}'
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=3)


class Client:
    def __init__(self, base):
        self.base = base
        self.opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.csrf = None

    def call(self, path, method='GET', data=None, csrf=True):
        headers = {}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        if csrf and self.csrf:
            headers['X-CSRF-Token'] = self.csrf
        request = Request(self.base + '/api' + path,
                          data=json.dumps(data).encode() if data is not None else None,
                          method=method, headers=headers)
        try:
            with self.opener.open(request) as response:
                content = response.read()
                return response.status, content.decode() if path.endswith('.csv') else json.loads(content)
        except HTTPError as e:
            return e.code, json.loads(e.read())

    def login(self, username, password):
        status, payload = self.call('/login', 'POST', {'username': username, 'password': password})
        if status == 200:
            self.csrf = payload['csrf']
        return status, payload


def setup(client):
    return client.call('/setup','POST', {
        'husband': {'display_name':'Husband', 'username':'husband', 'password':'SafePassword123!'},
        'wife': {'display_name':'Wife', 'username':'wife', 'password':'OtherPassword123!'}
    })


def test_two_partners_share_data_and_require_auth(server):
    h = Client(server)
    w = Client(server)
    assert h.call('/status') == (200, {'configured':False})
    assert h.call('/transactions?month=2026-12')[0] == 401
    assert setup(h)[0] == 201
    assert setup(h)[0] == 409
    assert h.call('/status') == (200, {'configured':True})
    assert h.login('husband','bad-password')[0] == 401
    assert h.login('husband','SafePassword123!')[0] == 200
    assert w.login('wife','OtherPassword123!')[0] == 200
    tx={'tx_date':'2026-12-12','kind':'income','category':'Salary','amount':'80000.25','note':'Pay day'}
    assert h.call('/transactions', 'POST', tx, csrf=False)[0] == 403
    assert h.call('/transactions', 'POST', tx)[0] == 201
    assert w.call('/transactions?month=2026-12')[1]['items'][0]['creator'] == 'Husband'
    assert w.call('/transactions','POST', {'tx_date':'2026-12-12','kind':'expense','category':'Groceries','amount':'8000','note':'Market'})[0] == 201
    assert h.call('/transactions','POST', {'tx_date':'2026-12-12','kind':'saving','category':'Mutual fund SIP','amount':'5000','note':''})[0] == 201
    s=h.call('/summary?month=2026-12')[1]
    assert s['totals'] == {'income':80000.25,'expense':8000,'saving':5000,'available':67000.25,'saved_percent':6.2}
    assert s == w.call('/summary?month=2026-12')[1], 'Both partners must see identical dashboard numbers'
    assert s['categories'] == [{'category':'Groceries','amount':8000}]
    assert len(w.call('/reports?month=2026-12')[1]['history']) == 12
    assert h.call('/reports?month=2026-12')[1] == w.call('/reports?month=2026-12')[1]
    assert '80000.25' in h.call('/export.csv')[1]
    assert h.call('/logout','POST')[0] == 200
    assert h.call('/me')[0] == 401
    assert w.call('/me')[0] == 200


def test_transaction_edit_delete_validation(server):
    c=Client(server)
    setup(c)
    c.login('husband','SafePassword123!')
    tx={'tx_date':'2026-12-12','kind':'expense','category':'Bills','amount':'100.50','note':''}
    assert c.call('/transactions','POST',{**tx,'amount':'-10'})[0] == 400
    assert c.call('/transactions','POST',{**tx,'amount':'1.123'})[0] == 400
    assert c.call('/transactions','POST',{**tx,'tx_date':'2026-02-30'})[0] == 400
    assert c.call('/transactions','POST',{**tx,'category':'<script>alert(1)</script>'})[0] == 201
    status,r=c.call('/transactions','POST',tx)
    assert status==201
    id_=r['id']
    assert c.call('/transactions/'+str(id_),'PUT',{**tx,'amount':'99.99'})[0] == 200
    assert c.call('/summary?month=2026-12')[1]['totals']['expense'] == 200.49
    assert c.call('/transactions/'+str(id_),'DELETE')[0] == 200
    assert c.call('/transactions/'+str(id_),'DELETE')[0] == 404


def test_investments_are_separate_and_shared(server):
    a=Client(server)
    b=Client(server)
    setup(a)
    a.login('husband','SafePassword123!')
    b.login('wife','OtherPassword123!')
    asset={'name':'Joint FD','asset_type':'Fixed deposit','owner':'joint','invested':'100000',
           'value':'105000.50','updated_on':'2026-12-12','note':'Quarterly statement'}
    status,res=a.call('/investments','POST',asset)
    assert status==201
    id_=res['id']
    assert b.call('/investments')[1]['items'][0]['value'] == 105000.5
    assert a.call('/summary?month=2026-12')[1]['totals']['available'] == 0
    assert b.call('/investments/'+str(id_),'PUT',{**asset,'value':'106000'})[0] == 200
    assert a.call('/investments')[1]['items'][0]['value'] == 106000
    assert a.call('/investments')[1] == b.call('/investments')[1]
    assert b.call('/investments/'+str(id_),'DELETE')[0] == 200
    assert a.call('/investments')[1]['items'] == []


def test_safety_helpers():
    assert app.money('0.01') == 1
    assert app.money('1.99') == 199
    for invalid in ('nan','infinity','0','-5','2.999','abc'):
        with pytest.raises(ValueError):
            app.money(invalid)
    assert app.month_advance('2026-12',1) == '2027-01'
    assert app.month_advance('2026-01',-1) == '2025-12'
    p=app.password_hash('SecretPassword!')
    assert 'SecretPassword!' not in p
    assert app.password_matches('SecretPassword!',p)
    assert not app.password_matches('wrong',p)
