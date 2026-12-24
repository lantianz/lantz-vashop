import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.main import create_app
from app.store import UserStore


class FakeSession:
    def __init__(self, identity):
        self.identity = identity
        self.state = 'starting'
        self.message = ''
        self.qr_bytes = b''
        self.result = None
        self.http = SimpleNamespace(cookies={})
        self.confirm = threading.Event()

    def run(self):
        self.qr_bytes = self.identity.encode()
        self.state = 'waiting'
        if self.confirm.wait(4):
            self.result = {'userId': self.identity, 'tid': 'secret-' + self.identity}
        else:
            self.state = 'expired'

    def cancel(self):
        self.confirm.set()


class ServiceTest(unittest.TestCase):
    admin = 'vsa_' + 'x' * 40

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'service.db'
        self.key = Fernet.generate_key().decode()
        self.store = UserStore(self.path, self.key)
        self.client = TestClient(create_app(self.store, self.admin))
        self.addCleanup(self.client.close)

    @staticmethod
    def headers(token):
        return {'Authorization': f'Bearer {token}'}

    def register(self, label):
        response = self.client.post('/api/v1/users', headers=self.headers(self.admin), json={'label': label})
        self.assertEqual(response.status_code, 201)
        data = response.json()
        return data['id'], self.headers(data['token'])

    def wait_for(self, headers, state, path='/api/v1/qq/login'):
        for _ in range(100):
            result = self.client.get(path, headers=headers).json()
            if result['state'] == state:
                return result
            time.sleep(.02)
        self.fail(f'Login did not reach {state}')

    def test_users_login_isolation_and_restart(self):
        self.assertEqual(self.client.get('/api/v1/me').status_code, 401)
        user_a, a = self.register('Alice')
        user_b, b = self.register('Bob')
        self.assertEqual(self.client.get('/api/v1/users', headers=a).status_code, 403)
        self.assertEqual(self.client.get('/api/v1/shop/today', headers=a).status_code, 409)
        first, second = FakeSession('qq-a'), FakeSession('qq-b')
        with patch('app.login.LoginSession', side_effect=[first, second]):
            self.client.post('/api/v1/qq/login', headers=a)
            self.client.post('/api/v1/qq/login', headers=b)
            status_a = self.wait_for(a, 'waiting')
            status_b = self.wait_for(b, 'waiting')
            path_a = f"/api/v1/qq/login/{status_a['login_id']}/qr"
            self.assertEqual(self.client.get(path_a, headers=a).content, b'qq-a')
            self.assertEqual(self.client.get(path_a, headers=b).status_code, 404)
            self.assertNotEqual(status_a['login_id'], status_b['login_id'])
            first.confirm.set()
            second.confirm.set()
            self.wait_for(a, 'success')
            self.wait_for(b, 'success')
        self.assertNotIn(b'secret-qq-a', self.store.get(user_a)['qq_auth'])
        with TestClient(create_app(UserStore(self.path, self.key), self.admin)) as restarted:
            with patch('app.main.fetch_today_shop', side_effect=lambda auth: [auth['userId']]):
                self.assertEqual(restarted.get('/api/v1/shop/today', headers=a).json()['skins'], [{'name': 'qq-a'}])
                self.assertEqual(restarted.get('/api/v1/shop/today', headers=b).json()['skins'], [{'name': 'qq-b'}])
            with patch('app.main.fetch_today_shop', side_effect=PermissionError('expired')):
                self.assertEqual(restarted.get('/api/v1/shop/today', headers=a).status_code, 409)
            self.assertFalse(restarted.get('/api/v1/me', headers=a).json()['qq_linked'])
            self.assertTrue(restarted.get('/api/v1/me', headers=b).json()['qq_linked'])
            token = restarted.post(f'/api/v1/users/{user_b}/token', headers=self.headers(self.admin)).json()['token']
            self.assertEqual(restarted.get('/api/v1/me', headers=b).status_code, 401)
            self.assertTrue(restarted.get('/api/v1/me', headers=self.headers(token)).json()['qq_linked'])

    def test_logout_prevents_inflight_login_from_saving(self):
        user, headers = self.register('Carol')
        session = FakeSession('qq-c')
        with patch('app.login.LoginSession', return_value=session):
            self.client.post('/api/v1/qq/login', headers=headers)
            self.wait_for(headers, 'waiting')
            self.assertEqual(self.client.delete('/api/v1/qq/session', headers=headers).status_code, 200)
            manager = self.client.app.state.login_manager
            for _ in range(100):
                if not manager.running:
                    break
                time.sleep(.02)
            self.assertEqual(manager.running, 0)
        self.assertIsNone(self.store.get(user)['qq_auth'])

    def test_group_scans_require_confirmation_by_the_intended_member(self):
        user_a, a = self.register('Alice')
        user_b, b = self.register('Bob')
        group = '/api/v1/qq/group'
        ticket_a = self.client.post(group + '/ticket', headers=a).json()['ticket']
        ticket_b = self.client.post(group + '/ticket', headers=b).json()['ticket']
        other_scan, a_scan, b_scan = map(FakeSession, ['other-scan', 'qq-a', 'qq-b'])
        with patch('app.login.LoginSession', side_effect=[other_scan, a_scan, b_scan]):
            def begin(ticket):
                response = self.client.post(group + '/start', json={'ticket': ticket})
                self.assertEqual(response.status_code, 200)
                return self.headers(response.json()['browser_token'])

            other_browser = begin(ticket_a)
            a_browser = begin(ticket_a)
            b_browser = begin(ticket_b)
            self.wait_for(other_browser, 'waiting', group + '/status')
            self.wait_for(a_browser, 'waiting', group + '/status')
            self.assertEqual(self.client.get(group + '/qr', headers=a_browser).content, b'qq-a')
            self.assertEqual(self.client.get(group + '/qr', headers=other_browser).content, b'other-scan')
            self.assertEqual(self.client.get(group + '/status', headers=self.headers(ticket_a)).status_code, 404)
            other_scan.confirm.set()
            other_code = self.wait_for(other_browser, 'success', group + '/status')['confirmation']
            self.assertIsNone(self.store.get(user_a)['qq_auth'])
            self.assertEqual(self.client.get('/api/v1/shop/today', headers=a).status_code, 409)
            self.assertEqual(self.client.post(group + '/confirm', headers=b, json={'code': other_code}).status_code, 409)
            a_scan.confirm.set()
            b_scan.confirm.set()
            a_code = self.wait_for(a_browser, 'success', group + '/status')['confirmation']
            b_code = self.wait_for(b_browser, 'success', group + '/status')['confirmation']
            self.assertNotEqual(a_code, other_code)
            self.assertEqual(self.client.post(group + '/confirm', headers=a, json={'code': b_code}).status_code, 409)
            self.assertEqual(self.client.post(group + '/confirm', headers=a, json={'code': a_code}).status_code, 200)
            self.assertEqual(self.client.post(group + '/confirm', headers=b, json={'code': b_code}).status_code, 200)
            for used_code in [a_code, other_code]:
                self.assertEqual(self.client.post(group + '/confirm', headers=a, json={'code': used_code}).status_code, 409)
            self.assertEqual(self.client.post(group + '/start', json={'ticket': ticket_a}).status_code, 404)
        self.assertEqual(self.store.read_auth(self.store.get(user_a))['userId'], 'qq-a')
        self.assertEqual(self.store.read_auth(self.store.get(user_b))['userId'], 'qq-b')
        with patch('app.main.fetch_today_shop', side_effect=lambda auth: [auth['userId']]):
            self.assertEqual(self.client.get('/api/v1/shop/today', headers=a).json()['skins'], [{'name': 'qq-a'}])
            self.assertEqual(self.client.get('/api/v1/shop/today', headers=b).json()['skins'], [{'name': 'qq-b'}])


if __name__ == '__main__':
    unittest.main()
