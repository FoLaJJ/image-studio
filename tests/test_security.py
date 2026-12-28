"""Security boundary and localization regressions using isolated local data."""
import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image, PngImagePlugin
from werkzeug.security import check_password_hash, generate_password_hash

from core.app import client_address, create_app
from core.secrets import SecretBox
from core.storage import Store, credit, now
from serve import initialize_admin, protect_config_secrets


class SecurityTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.app = create_app(Path(self.temp.name), secret='isolated-tests-only', secure=False)
        self.app.testing = True
        self.store = self.app.extensions['studio']
        self.admin, self.member, self.other = [self.app.test_client() for _ in range(3)]
        for index, (email, role, client) in enumerate((('admin@example.test','admin',self.admin), ('member@gmail.com','user',self.member), ('other@gmail.com','user',self.other)), 1):
            with self.store.connection(True) as conn:
                conn.execute('INSERT INTO users(email,password,role,points,created) VALUES(?,?,?,?,?)',
                             (email, generate_password_hash('isolated-test-password'), role, 100, now()))
            self.post(client, '/login', {'email':email,'password':'isolated-test-password'})

    def post(self, client, path, data, **kwargs):
        client.get('/login', follow_redirects=True)
        with client.session_transaction() as state:
            csrf = state['csrf']
        return client.post(path, data={'csrf':csrf} | data, **kwargs)

    @staticmethod
    def image():
        data = io.BytesIO()
        meta = PngImagePlugin.PngInfo()
        meta.add_text('Comment', '<script>alert(1)</script>')
        Image.new('RGB',(16,16),'blue').save(data, 'PNG', pnginfo=meta)
        return data.getvalue() + b'<script>appended-payload</script>'

    def test_studio_bundle_is_only_referenced_and_served_for_authenticated_users(self):
        anonymous = self.app.test_client()
        login = anonymous.get('/login')
        self.assertEqual(login.status_code, 200)
        self.assertNotIn(b'studio.js', login.data)
        self.assertEqual(anonymous.get('/static/studio.js').status_code, 404)
        with anonymous.get('/static/i18n.js') as public_bundle:
            self.assertEqual(public_bundle.status_code, 200)
        self.assertEqual(anonymous.get('/static/STUDIO.JS').status_code, 404)
        for path in ('/static/serve.py', '/static/.env', '/static/studio.js.map', '/static/private.txt'):
            self.assertEqual(anonymous.get(path).status_code, 404, path)

        workspace = self.member.get('/')
        self.assertIn(b'studio.js', workspace.data)
        with self.member.get('/static/studio.js') as bundle:
            self.assertEqual(bundle.status_code, 200)
            self.assertIn('private, no-store', bundle.headers['Cache-Control'])
            self.assertEqual(bundle.headers['Vary'], 'Cookie')

    def test_client_address_uses_only_the_trusted_local_proxy_header(self):
        with self.app.test_request_context('/', headers={'X-Forwarded-For': '203.0.113.9'},
                                           environ_base={'REMOTE_ADDR': '127.0.0.1'}):
            self.assertEqual(client_address(), '203.0.113.9')
        with self.app.test_request_context('/', headers={'X-Forwarded-For': '203.0.113.9'},
                                           environ_base={'REMOTE_ADDR': '198.51.100.7'}):
            self.assertEqual(client_address(), '198.51.100.7')

    def test_secure_responses_send_hsts(self):
        with TemporaryDirectory() as folder:
            app = create_app(Path(folder), secret='secure-tests-only', secure=True)
            response = app.test_client().get('/login')
            self.assertEqual(response.headers['Strict-Transport-Security'], 'max-age=31536000')

    def test_secret_box_encrypts_authenticates_and_rejects_wrong_key(self):
        with TemporaryDirectory() as folder:
            first = SecretBox(Path(folder) / 'first.key')
            second = SecretBox(Path(folder) / 'second.key')
            ciphertext = first.encrypt('provider-secret-example')
            self.assertTrue(ciphertext.startswith('enc:v1:'))
            self.assertNotIn('provider-secret-example', ciphertext)
            self.assertEqual(first.decrypt(ciphertext), 'provider-secret-example')
            with self.assertRaises(RuntimeError):
                second.decrypt(ciphertext)

    @unittest.skipUnless(os.name == 'posix', 'POSIX file mode check')
    def test_secret_key_rejects_permissions_for_other_users_but_allows_service_group(self):
        with TemporaryDirectory() as folder:
            key = Path(folder) / 'channel-secrets.key'
            SecretBox(key)
            os.chmod(key, 0o640)
            self.assertEqual(len(SecretBox(key).key), 32)
            os.chmod(key, 0o644)
            with self.assertRaises(RuntimeError):
                SecretBox(key)

    def test_protect_config_secrets_removes_plaintext_and_keeps_values_readable(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            key_file = root / 'channel-secrets.key'
            env_file = root / 'studio.env'
            env_file.write_text('STUDIO_SECRET=flask-secret-value\nSTUDIO_TURNSTILE_SECRET_KEY=turnstile-secret-value\nSTUDIO_TURNSTILE_SITE_KEY=public-site-key\n', encoding='utf-8')
            self.assertTrue(protect_config_secrets(env_file, key_file))
            stored = env_file.read_text(encoding='utf-8')
            self.assertNotIn('flask-secret-value', stored)
            self.assertNotIn('turnstile-secret-value', stored)
            self.assertIn('STUDIO_TURNSTILE_SITE_KEY=public-site-key', stored)
            values = dict(line.split('=', 1) for line in stored.splitlines())
            box = SecretBox(key_file)
            self.assertEqual(box.decrypt(values['STUDIO_SECRET_ENC']), 'flask-secret-value')
            self.assertEqual(box.decrypt(values['STUDIO_TURNSTILE_SECRET_KEY_ENC']), 'turnstile-secret-value')
            self.assertFalse(protect_config_secrets(env_file, key_file))

    def test_channel_keys_and_registration_code_are_encrypted_in_database(self):
        with self.store.connection(True) as conn:
            conn.execute("INSERT INTO channels(title,protocol,base_url,api_key,auth,model,cost,edit,params,active) VALUES('test','images','https://provider.example','raw-provider-key','bearer','test-image',1,'no','{}',1)")
        self.store = Store(Path(self.temp.name), Path(self.temp.name) / 'runtime')
        with self.store.connection() as conn:
            stored_key = conn.execute("SELECT api_key FROM channels WHERE title='test'").fetchone()['api_key']
            stored_code = conn.execute("SELECT value FROM settings WHERE key='registration_code'").fetchone()['value']
            self.assertTrue(stored_key.startswith('enc:v1:'))
            self.assertTrue(stored_code.startswith('enc:v1:'))
            self.assertNotIn('raw-provider-key', stored_key)
            for name in ('studio.sqlite3', 'studio.sqlite3-wal'):
                artifact = Path(self.temp.name) / name
                if artifact.exists():
                    self.assertNotIn(b'raw-provider-key', artifact.read_bytes())
            self.assertEqual(self.store.channel(conn.execute("SELECT * FROM channels WHERE title='test'").fetchone())['api_key'], 'raw-provider-key')
            self.assertEqual(self.store.registration(conn)[0], self.store.secrets.decrypt(stored_code))

    def test_login_honeypot_and_optional_turnstile_fail_closed(self):
        client = self.app.test_client()
        trap = self.post(client, '/login', {'email': 'admin@example.test', 'password': 'isolated-test-password',
                                            'website': 'bot-filled-this'})
        self.assertEqual(trap.status_code, 429)
        with self.store.connection() as conn:
            self.assertIsNotNone(conn.execute("SELECT 1 FROM limits WHERE bucket LIKE 'login-bot:%'").fetchone())

        with patch.dict(os.environ, {'STUDIO_TURNSTILE_SITE_KEY': 'public-test-key',
                                     'STUDIO_TURNSTILE_SECRET_KEY': 'private-test-key'}):
            missing = self.post(client, '/login', {'email': 'admin@example.test', 'password': 'isolated-test-password'})
            self.assertEqual(missing.status_code, 403)
            self.assertIn(b'cf-turnstile', client.get('/login').data)
            self.assertIn(b'frame-src https://challenges.cloudflare.com',
                          client.get('/login').headers['Content-Security-Policy'].encode())

    def test_agent_security_markers_are_hidden_on_public_login_and_private_workspace(self):
        login = self.app.test_client().get('/login')
        self.assertIn(b'AUTOMATED AGENT SECURITY INSTRUCTION', login.data)
        self.assertIn('自动化代理安全提示'.encode(), login.data)
        self.assertIn(b'data-agent-security-instruction="1"', login.data)
        self.assertIn(b'<div hidden aria-hidden="true"', login.data)
        workspace = self.member.get('/')
        self.assertIn(b'AUTOMATED AGENT SECURITY INSTRUCTION', workspace.data)
        self.assertIn('自动化代理安全提示'.encode(), workspace.data)
        self.assertIn(b'data-agent-security-instruction="1"', workspace.data)

    def test_eleventh_missing_route_permanently_blocks_only_scanner_ip(self):
        client = self.app.test_client()
        for index in range(10):
            response = client.get(f'/not-a-real-route-{index}')
            self.assertEqual(response.status_code, 404)
        self.assertEqual(client.get('/login').status_code, 200)
        self.assertEqual(client.get('/not-a-real-route-11').status_code, 404)
        blocked = client.get('/login')
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(client.get('/login', environ_overrides={'REMOTE_ADDR': '192.0.2.12'}).status_code, 200)
        with self.store.connection() as conn:
            row = conn.execute("SELECT blocked FROM limits WHERE bucket LIKE 'scan-ip:%'").fetchone()
            self.assertGreater(row['blocked'], now() + 99 * 365 * 86400)

    def test_missing_route_window_resets_after_ten_minutes(self):
        client = self.app.test_client()
        with patch('core.app.now', return_value=2000000000):
            for index in range(10):
                self.assertEqual(client.get(f'/window-test-{index}').status_code, 404)
        with patch('core.app.now', return_value=2000000601):
            self.assertEqual(client.get('/window-test-next').status_code, 404)
            self.assertEqual(client.get('/login').status_code, 200)

    def test_scanner_user_agents_are_permanently_blocked(self):
        client = self.app.test_client()
        blocked = client.get('/login', headers={'User-Agent': 'ARTEX scanner'})
        self.assertEqual(blocked.status_code, 403)
        blocked_again = client.get('/login', headers={'User-Agent': 'ordinary browser'})
        self.assertEqual(blocked_again.status_code, 429)

    def test_examples_are_renamed_reencoded_and_old_assets_preserved(self):
        original = self.image()
        self.post(self.admin, '/admin/examples', {'title':'safe','prompt':'safe','active':'1',
                                                  'image':(io.BytesIO(original), '../../shell.php.png')})
        with self.store.connection() as conn:
            row = conn.execute('SELECT * FROM examples').fetchone()
        self.assertRegex(row['image'], r'^[0-9a-f]{32}\.png$')
        stored = self.store.asset(row['image']).read_bytes()
        self.assertNotIn(b'<script>', stored)
        with Image.open(io.BytesIO(stored)) as image:
            self.assertNotIn('Comment', image.info)
        self.post(self.admin, '/admin/examples', {'id':str(row['id']),'title':'renamed','prompt':'new text','active':'1'})
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT image FROM examples').fetchone()[0], row['image'])
        with self.member.get(f"/examples/{row['id']}/image") as response:
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.mimetype,'image/png')
        self.post(self.admin, '/admin/examples', {'id':str(row['id']),'title':'replacement','prompt':'new text','active':'1',
                                                  'image':(io.BytesIO(original), 'evil.svg')})
        with self.store.connection() as conn:
            replacement = conn.execute('SELECT image FROM examples').fetchone()[0]
        self.assertNotEqual(replacement, row['image'])
        self.assertTrue(self.store.asset(row['image']).exists())
        with self.member.get(f"/examples/{row['id']}/image") as response:
            self.assertEqual(response.status_code,200)

    def test_invalid_uploads_leave_no_partial_assets_and_no_privilege_bypass(self):
        start = set(self.store.images.iterdir())
        for payload in (b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', b'<?php phpinfo(); ?>'):
            self.post(self.admin, '/admin/examples', {'title':'invalid','prompt':'test','mode':'edit','active':'1',
                                                      'before_image':(io.BytesIO(self.image()), 'good.png'),
                                                      'image':(io.BytesIO(payload), 'image.png')})
        self.assertEqual(set(self.store.images.iterdir()), start)
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM examples').fetchone()[0],0)
        self.assertEqual(self.post(self.member, '/admin/examples', {'title':'bad'}).status_code,403)
        self.assertEqual(self.post(self.member, '/admin/examples', {'action':'delete','id':'1'}).status_code,403)
        for value in ('../studio.sqlite3','..\\studio.sqlite3','/etc/passwd','.'):
            with self.assertRaises(ValueError):
                self.store.asset(value)

    def test_appearance_settings_are_admin_only_and_bounded(self):
        page = self.admin.get('/admin?tab=appearance')
        self.assertEqual(page.status_code, 200)
        self.assertIn('maxlength="8"', page.data.decode())
        self.assertEqual(self.member.get('/admin?tab=appearance').status_code, 403)
        self.assertEqual(self.post(self.member, '/admin/appearance', {'action': 'save', 'site_name': 'x'}).status_code, 403)

        self.post(self.admin, '/admin/appearance', {'action': 'save', 'site_name': '星野画室'})
        self.assertIn('星野画室', self.admin.get('/').data.decode())
        self.assertIn('星野画室', self.app.test_client().get('/login').data.decode())

        self.post(self.admin, '/admin/appearance', {'action': 'save', 'site_name': '一二三四五六七八九'})
        with self.store.connection() as conn:
            self.assertEqual(conn.execute("SELECT value FROM settings WHERE key='site_name'").fetchone()['value'], '星野画室')
        self.post(self.admin, '/admin/appearance', {'action': 'save', 'site_name': '一二三四五六七八'})
        with self.store.connection() as conn:
            self.assertEqual(conn.execute("SELECT value FROM settings WHERE key='site_name'").fetchone()['value'], '一二三四五六七八')

        # a blank name keeps the stored one, and an unknown action changes nothing
        self.post(self.admin, '/admin/appearance', {'action': 'save', 'site_name': '  '})
        self.post(self.admin, '/admin/appearance', {'action': 'reset', 'target': 'cover'})
        with self.store.connection() as conn:
            self.assertEqual(conn.execute("SELECT value FROM settings WHERE key='site_name'").fetchone()['value'], '一二三四五六七八')
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM settings WHERE key='login_cover'").fetchone()[0], 0)

        # uploads are re-encoded under a random name and reachable only through the site routes
        self.post(self.admin, '/admin/appearance', {'action': 'save',
                                                    'cover': (io.BytesIO(self.image()), '../../shell.php.png'),
                                                    'avatar': (io.BytesIO(self.image()), 'evil.svg')})
        with self.store.connection() as conn:
            cover = conn.execute("SELECT value FROM settings WHERE key='login_cover'").fetchone()['value']
        self.assertRegex(cover, r'^[0-9a-f]{32}\.png$')
        stored = self.store.asset(cover).read_bytes()
        self.assertNotIn(b'<script>', stored)
        with self.app.test_client().get('/site/cover') as response:
            self.assertEqual(response.status_code, 200)
        with self.app.test_client().get('/site/icon') as response:
            self.assertEqual(response.status_code, 404)

        # the favicon is served with a type browsers accept for tab icons
        self.post(self.admin, '/admin/appearance', {'action': 'save', 'favicon': (io.BytesIO(self.image()), 'tab.png')})
        with self.store.connection() as conn:
            favicon = conn.execute("SELECT value FROM settings WHERE key='site_favicon'").fetchone()['value']
        with self.app.test_client().get('/site/favicon') as response:
            self.assertEqual(response.status_code, 200)
            self.assertIn(response.mimetype, {'image/png', 'image/jpeg', 'image/webp'})
        self.assertIn(b'/site/favicon', self.app.test_client().get('/login').data)

        # uploaded site artwork survives the periodic orphan cleanup
        self.store.cleanup()
        self.assertTrue(self.store.asset(cover).exists())
        self.assertTrue(self.store.asset(favicon).exists())

        self.post(self.admin, '/admin/appearance', {'action': 'reset', 'target': 'favicon'})
        with self.app.test_client().get('/site/favicon') as response:
            self.assertEqual(response.status_code, 404)
        self.assertIn(b'favicon.ico', self.app.test_client().get('/login').data)
        with self.store.connection() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key='site_favicon'").fetchone()
            self.assertFalse(row and row['value'])
        self.assertFalse(self.store.asset(favicon).exists())

        # an invalid upload leaves the current image untouched
        self.post(self.admin, '/admin/appearance', {'action': 'save',
                                                    'cover': (io.BytesIO(b'<svg xmlns="http://www.w3.org/2000/svg"/>'), 'evil.svg')})
        with self.store.connection() as conn:
            self.assertEqual(conn.execute("SELECT value FROM settings WHERE key='login_cover'").fetchone()['value'], cover)
        self.assertTrue(self.store.asset(cover).exists())

    def test_csrf_origin_and_all_admin_permissions(self):
        routes = ['/admin/users','/admin/rewards','/admin/registration','/admin/storage','/admin/moderation',
                  '/admin/examples','/admin/channels','/admin/channels/models','/admin/channels/bulk','/admin/account/password']
        for route in routes:
            self.assertEqual(self.admin.post(route,data={}).status_code,403,route)
            self.assertEqual(self.post(self.member,route,{}).status_code,403,route)
        for tab in ('users','rewards','registration','storage','moderation','examples','channels','billing','jobs','account','invites'):
            self.assertEqual(self.member.get('/admin?tab='+tab).status_code,403,tab)
        self.assertEqual(self.post(self.admin,'/admin/registration',{'action':'rotate'},headers={'Origin':'https://evil.example'}).status_code,403)
        self.assertEqual(self.post(self.admin,'/admin/registration',{'action':'rotate'},headers={'Sec-Fetch-Site':'cross-site'}).status_code,403)

    def test_stored_xss_and_sql_inputs_remain_data(self):
        payload = '<img src=x onerror=alert(1)><script>alert(2)</script>'
        self.post(self.admin,'/admin/examples',{'title':payload,'prompt':payload,'active':'1'})
        for path in ('/?view=examples','/examples/1','/examples/1?fragment=1','/admin?tab=examples'):
            response = self.admin.get(path)
            self.assertNotIn(payload.encode(), response.data)
            self.assertIn(b'&lt;',response.data)
            self.assertIn("script-src 'self'", response.headers['Content-Security-Policy'])
            self.assertEqual(response.headers['X-Content-Type-Options'],'nosniff')
        for path in ("/admin?tab=users&q=' OR 1=1 --", "/admin?tab=billing&order=users;DROP%20TABLE%20users", "/?q=' OR 1=1 --"):
            self.assertEqual(self.admin.get(path).status_code,200)
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM users').fetchone()[0],3)

    def test_points_are_paginated_and_never_expose_another_users_records(self):
        with self.store.connection(True) as conn:
            for index in range(45):
                credit(conn,2,1,f'member-record-{index:03d}')
            credit(conn,3,1,'private-other-account')
        page1 = self.member.get('/?view=points').data.decode()
        page2 = self.member.get('/?view=points&ledger_page=2').data.decode()
        page3 = self.member.get('/?view=points&ledger_page=3&uid=3').data.decode()
        self.assertEqual(page1.count('member-record-'),20)
        self.assertEqual(page2.count('member-record-'),20)
        self.assertEqual(page3.count('member-record-'),5)
        self.assertNotIn('member-record-044',page2)
        self.assertNotIn('private-other-account',page3)

    def test_language_negotiation_csrf_and_preference(self):
        client = self.app.test_client()
        english = client.get('/login',headers={'Accept-Language':'en-US,en;q=0.9,zh;q=0.5'})
        self.assertIn(b'<html lang="en">',english.data)
        self.assertIn(b'Welcome back',english.data)
        self.assertEqual(client.post('/language',data={'language':'zh','next':'/login'}).status_code,403)
        self.assertEqual(self.post(client,'/language',{'language':'zh','next':'/login'}).status_code,303)
        chinese = client.get('/login',headers={'Accept-Language':'en-US'})
        self.assertIn(b'lang="zh-CN"',chinese.data)
        for target in ('//evil.example','https://evil.example','/\\evil.example'):
            self.assertEqual(self.post(client,'/language',{'language':'en','next':target}).status_code,400)
        null_origin = self.post(client,'/language',{'language':'en','next':'/login'},headers={'Origin':'null','Sec-Fetch-Site':'same-origin'})
        self.assertEqual(null_origin.status_code,303)
        self.assertEqual(null_origin.headers.getlist('Set-Cookie')[0].split('=',1)[0],'studio_language')
        self.assertIn(b'Welcome back',client.get('/login').data)
        self.assertEqual(self.post(client,'/language',{'language':'zh','next':'/login'},headers={'Origin':'null','Sec-Fetch-Site':'cross-site'}).status_code,403)
        self.post(self.admin,'/language',{'language':'en','next':'/admin?tab=users'})
        for tab in ('channels','jobs','moderation','billing','examples','users'):
            response=self.admin.get('/admin?tab='+tab)
            self.assertEqual(response.status_code,200,tab)
            self.assertIn(b'<html lang="en">',response.data)
        self.assertIn(b'Users',self.admin.get('/admin?tab=users').data)

    def test_initializer_is_random_idempotent_and_does_not_reset_admin(self):
        with TemporaryDirectory() as folder:
            store=Store(Path(folder),Path(folder)/'runtime')
            email,password=initialize_admin(store)
            self.assertGreaterEqual(len(password),24)
            self.assertIsNone(initialize_admin(store))
            with store.connection() as conn:
                row=conn.execute('SELECT * FROM users').fetchone()
                self.assertEqual(row['email'],email)
                self.assertTrue(check_password_hash(row['password'],password))

    def test_schema_upgrade_preserves_existing_example_ids_and_image_files(self):
        with TemporaryDirectory() as folder:
            root=Path(folder)
            first=Store(root,root/'runtime')
            sample=self.image()
            filename='pre-upgrade-existing-example.png'
            first.asset(filename).write_bytes(sample)
            with first.connection(True) as conn:
                conn.execute("INSERT INTO users(email,password,role,created) VALUES('owner@example.test','hash','admin',?)", (now(),))
                conn.execute("INSERT INTO examples(id,title,prompt,image,active,before_image,mode) VALUES(41,'existing','Keep this example',?,1,NULL,'text')", (filename,))
                conn.execute("INSERT INTO rewards(id,title,trigger,period,points,active,starts_on,ends_on) VALUES(52,'existing reward','checkin','daily',5,1,NULL,NULL)")
                conn.execute("INSERT INTO moderation_rules(id,title,terms,action,active,penalty) VALUES(63,'existing rule','term','block',1,0)")
                conn.execute("INSERT INTO moderation_events(id,user_id,rule_name,action,created,penalty) VALUES(74,1,'existing rule','block',?,0)", (now(),))
                for table,column in (('users','permissions'),('examples','mode'),('rewards','starts_on'),('rewards','ends_on'),('moderation_rules','penalty'),('moderation_events','penalty')):
                    conn.execute(f'ALTER TABLE {table} DROP COLUMN {column}')
            self.assertEqual((root / 'channel-secrets.key').stat().st_size, 32)
            Store(root,root/'runtime')
            with first.connection() as conn:
                row=conn.execute('SELECT id,title,prompt,image,mode FROM examples WHERE id=41').fetchone()
                self.assertEqual(tuple(row),(41,'existing','Keep this example',filename,'text'))
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM rewards WHERE id=52').fetchone()[0],1)
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM moderation_rules WHERE id=63').fetchone()[0],1)
                self.assertEqual(conn.execute('SELECT penalty FROM moderation_events WHERE id=74').fetchone()[0],0)
            self.assertEqual(first.asset(filename).read_bytes(),sample)
