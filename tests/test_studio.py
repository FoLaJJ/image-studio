import base64
import io
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch

from PIL import Image
from werkzeug.security import check_password_hash, generate_password_hash

from core.app import COOKIE, create_app
from core.billing import charge
from core.providers import ProviderError, edit_support, endpoint, generate, image_bytes, list_models
from core.storage import grant_rewards, now, reward_day


def png():
    result = io.BytesIO()
    Image.new('RGB', (32, 32), 'green').save(result, 'PNG')
    return result.getvalue()


PNG = png()


def jpeg():
    result = io.BytesIO()
    Image.new('RGB', (32, 32), 'blue').save(result, 'JPEG')
    return result.getvalue()


class StudioTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.app = create_app(Path(self.temp.name), secret='test-secret', secure=False)
        self.app.testing = True
        self.store = self.app.extensions['studio']
        self.worker = self.app.extensions['worker']
        self.admin = self.app.test_client()
        self.user = self.app.test_client()
        self.other = self.app.test_client()
        with self.store.connection(True) as conn:
            conn.execute("INSERT INTO users(email,password,role,created) VALUES(?,?,'admin',?)",
                         ('admin@example.test', generate_password_hash('admin-password-123'), now()))
            self.code, _ = self.store.registration(conn)
            conn.execute("UPDATE settings SET value='30' WHERE key='registration_points'")

    @staticmethod
    def post(client, path, data, page=None, **kwargs):
        with client.session_transaction() as form:
            csrf = form.get('csrf')
        if not csrf:
            client.get(page or '/login', follow_redirects=True)
            with client.session_transaction() as form:
                csrf = form['csrf']
        return client.post(path, data={'csrf': csrf} | data, **kwargs)

    def login(self):
        self.assertEqual(self.post(self.admin, '/login', dict(email='admin@example.test', password='admin-password-123')).status_code, 303)

    def register(self, client=None, code=None, email='user@gmail.com'):
        self.assertEqual(self.post(client or self.user, '/register',
                                  dict(email=email, password='member-password-123', registration_code=code or self.code)).status_code, 303)

    def add_channel(self, protocol='gemini', edit='auto'):
        data = dict(title='绘图渠道', protocol=protocol, base_url='https://upstream.example.test/v1beta',
                    model='gemini-3-pro-image-preview', api_key='private-provider-key',
                    auth='x-goog-api-key', cost='3', edit=edit, params='{}', active='1')
        response = self.post(self.admin, '/admin/channels', data, page='/admin', follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('已保存'.encode(), response.data)
        self.assertNotIn(b'private-provider-key', response.data)

    def test_email_registration_roles_and_revoked_session(self):
        invalid = self.post(self.user, '/register', dict(email='user@gmail.com', password='member-password-123', registration_code='wrong-code'))
        self.assertEqual(invalid.status_code, 400)
        self.register()
        self.assertEqual(self.user.get('/admin').status_code, 403)
        self.register(self.other, email='other@gmail.com')
        token = self.user.get_cookie(COOKIE).value
        self.assertEqual(self.user.post('/logout').status_code, 403)
        self.assertEqual(self.post(self.user, '/logout', {}).status_code, 303)
        self.user.set_cookie(COOKIE, token)
        self.assertEqual(self.user.get('/').status_code, 303)
        self.login()
        self.assertEqual(self.admin.get('/admin').status_code, 200)

    def test_lockout_persists(self):
        for _ in range(5):
            result = self.post(self.user, '/login', dict(email='admin@example.test', password='incorrect-password'))
            self.assertEqual(result.status_code, 401)
        locked = self.post(self.user, '/login', dict(email='admin@example.test', password='admin-password-123'))
        self.assertEqual(locked.status_code, 429)
        with self.store.connection() as conn:
            self.assertGreater(conn.execute("SELECT MAX(blocked) FROM limits").fetchone()[0], now() + 863000)

    def test_queue_retention_role_points_and_deletion(self):
        self.login()
        self.add_channel(protocol='gemini')
        self.register()
        self.register(self.other, email='other@gmail.com')
        self.assertEqual(self.post(self.admin, '/admin/rewards', dict(title='每日签到', trigger='checkin', period='daily', points='5', active='1')).status_code, 303)
        for _ in range(2):
            self.assertEqual(self.post(self.user, '/check-in', {}).status_code, 303)
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT points FROM users WHERE id=2').fetchone()[0], 35)
        self.assertNotIn(b'private-provider-key', self.user.get('/').data)
        self.assertEqual(self.post(self.user, '/admin/channels', {}).status_code, 403)
        response = self.post(self.user, '/generate', dict(channel='1', prompt='一只猫', size='1:1', retain='0',
                                                         image=(io.BytesIO(PNG), 'cat.png')))
        self.assertEqual(response.status_code, 303)
        with patch('core.app.generate', return_value=(PNG, 'image/png')) as provider:
            self.assertTrue(self.worker.process())
            self.assertEqual(provider.call_args[0][2], (PNG, 'image/png'))
        with self.store.connection() as conn:
            job = conn.execute('SELECT * FROM jobs').fetchone()
            self.assertEqual(job['status'], 'done')
            self.assertEqual(conn.execute('SELECT points FROM users WHERE id=2').fetchone()[0], 32)
        path = f"/images/{job['id']}"
        owner_image = self.user.get(path)
        self.assertEqual(owner_image.data, PNG)
        owner_image.close()
        self.assertEqual(self.other.get(path).status_code, 404)
        admin_image = self.admin.get(path)
        self.assertEqual(admin_image.status_code, 200)
        admin_image.close()
        self.assertIn('一只猫'.encode(), self.admin.get('/admin?tab=jobs&q=user%40gmail.com').data)
        self.assertEqual(self.post(self.user, f"/jobs/{job['id']}/delete", {}).status_code, 303)
        self.assertFalse(self.store.asset(job['image'], True).exists())
        self.assertEqual(self.admin.get(path).status_code, 404)
        self.assertEqual(self.post(self.admin, '/admin/users', dict(id='2', action='ban')).status_code, 303)
        self.assertEqual(self.user.get('/').status_code, 303)

    def test_reference_upload_is_reused_and_retained_with_its_job(self):
        self.login()
        self.add_channel(protocol='images', edit='yes')
        self.register()
        self.register(self.other, email='other@gmail.com')
        upload = self.post(self.user, '/references', {'image': (io.BytesIO(PNG), 'reference.png')})
        self.assertEqual(upload.status_code, 201)
        token = upload.json['reference']
        queued = self.post(self.user, '/generate', dict(
            channel='1', prompt='edit the image', size='auto', reference_upload=token))
        self.assertEqual(queued.status_code, 303)
        with self.store.connection() as conn:
            original = conn.execute('SELECT * FROM jobs').fetchone()
        self.assertEqual(original['mode'], 'edit')
        with self.user.get(f"/jobs/{original['id']}/reference") as response:
            self.assertEqual(response.data, PNG)
        with patch('core.app.generate', return_value=(PNG, 'image/png')) as provider:
            self.assertTrue(self.worker.process())
        self.assertEqual(provider.call_args.args[2], (PNG, 'image/png'))
        self.assertTrue(self.store.asset(original['reference_image']).is_file())

        reused = self.post(self.user, '/generate', dict(
            channel='1', prompt='edit it again', size='auto', reference_job=original['id']))
        self.assertEqual(reused.status_code, 303)
        with self.store.connection() as conn:
            jobs = conn.execute('SELECT * FROM jobs ORDER BY created,rowid').fetchall()
        self.assertEqual(jobs[1]['mode'], 'edit')
        self.assertEqual(self.store.asset(jobs[1]['reference_image']).read_bytes(), PNG)
        self.assertEqual(self.other.get(f"/jobs/{original['id']}/reference").status_code, 404)

        self.post(self.user, f"/jobs/{jobs[1]['id']}/delete", {})
        self.assertFalse(self.store.asset(jobs[1]['reference_image']).exists())
        self.assertTrue(self.store.asset(original['reference_image']).exists())
        with self.store.connection(True) as conn:
            conn.execute('UPDATE jobs SET expires=? WHERE id=?', (now() - 1, original['id']))
        self.store.cleanup()
        self.assertFalse(self.store.asset(original['reference_image']).exists())

    def test_provider_failure_refunds_and_edit_probe(self):
        self.login()
        self.add_channel(protocol='responses')
        self.register()
        self.assertNotIn(b'private-provider-key', self.user.get('/').data)
        self.post(self.user, '/generate', dict(channel='1', prompt='sample', size='auto', retain='1'))
        with patch('core.app.generate', side_effect=RuntimeError()):
            self.assertTrue(self.worker.process())
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT points FROM users WHERE id=2').fetchone()[0], 30)
            self.assertEqual(conn.execute('SELECT status FROM jobs').fetchone()[0], 'failed')
        self.post(self.admin, '/admin/channels', dict(id='1', action='probe', image=(io.BytesIO(PNG), 'probe.png')))
        with patch('core.app.generate', return_value=(PNG, 'image/png')) as provider:
            self.assertTrue(self.worker.process())
            self.assertTrue(provider.called)
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT capability FROM channels WHERE id=1').fetchone()[0], 'yes')

    def test_examples_and_expiry(self):
        self.login()
        self.add_channel()
        self.post(self.admin, '/admin/examples', dict(title='样图', prompt='蓝色月亮', active='1', image=(io.BytesIO(PNG), 'example.png')))
        self.register()
        preview_page = self.user.get('/?view=examples').data
        self.assertNotIn('蓝色月亮'.encode(), preview_page)
        self.assertIn('蓝色月亮'.encode(), self.user.get('/examples/1').data)
        self.assertIn('蓝色月亮'.encode(), self.user.get('/?example=1').data)
        example = self.user.get('/examples/1/image')
        self.assertEqual(example.data, PNG)
        self.assertEqual(example.headers['Cache-Control'], 'private, no-cache')
        example_etag = example.headers['ETag']
        example.close()
        cached_example = self.user.get('/examples/1/image', headers={'If-None-Match': example_etag})
        self.assertEqual(cached_example.status_code, 304)
        cached_example.close()
        self.post(self.user, '/generate', dict(channel='1', prompt='sample', size='auto', retain='0'))
        with patch('core.app.generate', return_value=(PNG, 'image/png')):
            self.worker.process()
        with self.store.connection() as conn:
            row = conn.execute('SELECT * FROM jobs').fetchone()
        output = self.user.get(f"/images/{row['id']}")
        self.assertEqual(output.data, PNG)
        self.assertEqual(output.headers['Cache-Control'], 'private, no-cache')
        output_etag = output.headers['ETag']
        output.close()
        cached_output = self.user.get(f"/images/{row['id']}", headers={'If-None-Match': output_etag})
        self.assertEqual(cached_output.status_code, 304)
        cached_output.close()
        self.register(self.other, email='other@gmail.com')
        unauthorized_cached_output = self.other.get(
            f"/images/{row['id']}", headers={'If-None-Match': output_etag})
        self.assertEqual(unauthorized_cached_output.status_code, 404)
        unauthorized_cached_output.close()
        with self.store.connection(True) as conn:
            conn.execute('UPDATE jobs SET expires=0')
        self.store.cleanup()
        self.assertFalse(self.store.asset(row['image'], True).exists())

    def test_model_directory_cache_refresh_and_bulk_model_save(self):
        self.login()
        payload = dict(id='0', protocol='images', base_url='https://api.example.test/v1', auth='bearer',
                       api_key='directory-key', endpoint_models='')
        with patch('core.app.list_models', return_value=[dict(id='gpt-image-2', image=True)]) as upstream:
            first = self.post(self.admin, '/admin/channels/models', payload)
            self.assertEqual(first.json['cached'], False)
            second = self.post(self.admin, '/admin/channels/models', payload)
            self.assertEqual(second.json['cached'], True)
            refreshed = self.post(self.admin, '/admin/channels/models', payload | {'refresh_models':'1'})
            self.assertEqual(refreshed.json['cached'], False)
            self.assertEqual(upstream.call_count, 2)
        self.add_channel(protocol='images')
        save = dict(id='1', title='Shared provider', protocol='images',
                    base_url='https://upstream.example.test/v1beta', model='gpt-image-2.5',
                    api_key='', auth='x-goog-api-key', cost='4', edit='auto', params='{}', active='1',
                    vendor='Provider', website='', capabilities='{}', dimensions='', billing='image',
                    currency='USD', image_rate='0.02', input_rate='0', output_rate='0', call_rate='0',
                    batch_mode='separate', bulk_models=json.dumps(['gpt-image-2.5','gpt-image-2.6','gpt-image-2.7']))
        result = self.post(self.admin, '/admin/channels', save)
        self.assertEqual(result.status_code, 303)
        with self.store.connection() as conn:
            configured = conn.execute('SELECT model,title,image_rate FROM channels ORDER BY id').fetchall()
        self.assertEqual([row['model'] for row in configured], ['gpt-image-2.5','gpt-image-2.6','gpt-image-2.7'])
        self.assertEqual(configured[2]['image_rate'], configured[0]['image_rate'])

    def test_admin_job_list_is_paginated_by_twenty_and_keeps_filters(self):
        self.login()
        self.register()
        with self.store.connection(True) as conn:
            for index in range(41):
                conn.execute('''INSERT INTO jobs
                    (id,user_id,channel_id,model_label,mode,prompt,cost,status,created,retain,model_id,protocol,size)
                    VALUES(?,2,1,?,'generate',?,0,'done',?,0,'test-image','images','auto')''',
                    (f'page-job-{index:02}', f'page-probe model {index:02}', f'page-prompt-{index:02}', now() + 41 - index))

        first = self.admin.get('/admin?tab=jobs&q=page-probe&status=done&page=1').data.decode()
        self.assertIn('page-prompt-00', first)
        self.assertIn('page-prompt-19', first)
        self.assertNotIn('page-prompt-20', first)
        self.assertIn('page=2', first)
        self.assertIn('q=page-probe', first)
        self.assertIn('status=done', first)
        self.assertIn('共 41 条记录 · 1 / 3', first)

        second = self.admin.get('/admin?tab=jobs&q=page-probe&status=done&page=2').data.decode()
        self.assertIn('page-prompt-20', second)
        self.assertIn('page-prompt-39', second)
        self.assertNotIn('page-prompt-40', second)
        self.assertIn('page=1', second)
        self.assertIn('page=3', second)
        self.assertIn('共 41 条记录 · 2 / 3', second)
        beyond = self.admin.get('/admin?tab=jobs&q=page-probe&status=done&page=9').data.decode()
        self.assertIn('page-prompt-40', beyond)
        self.assertNotIn('page-prompt-39', beyond)
        self.assertIn('共 41 条记录 · 3 / 3', beyond)

    def test_admin_can_view_and_delete_unlimited_retention_job(self):
        self.login()
        self.add_channel(protocol='images')
        self.register()
        with self.store.connection(True) as conn:
            conn.execute("UPDATE settings SET value='0' WHERE key='retention'")
        self.post(self.user, '/generate', dict(channel='1', prompt='permanent image', size='auto', retain='1'))
        with patch('core.app.generate', return_value=(PNG, 'image/png')):
            self.assertTrue(self.worker.process())
        with self.store.connection(True) as conn:
            job = conn.execute('SELECT * FROM jobs').fetchone()
            self.assertIsNone(job['expires'])

        image_response = self.admin.get(f"/images/{job['id']}")
        self.assertEqual(image_response.status_code, 200)
        self.assertEqual(image_response.data, PNG)
        image_response.close()

        listing = self.admin.get('/admin?tab=jobs').data.decode()
        self.assertIn('permanent image', listing)
        self.assertIn('永久保留', listing)
        self.assertIn('删除', listing)
        deleted = self.post(self.admin, f"/jobs/{job['id']}/delete", dict(q='', status='', page='1'))
        self.assertEqual(deleted.status_code, 303)
        self.assertIn('/admin?tab=jobs', deleted.headers['Location'])
        self.assertEqual(self.admin.get(f"/images/{job['id']}").status_code, 404)
        with self.store.connection() as conn:
            retained = conn.execute('SELECT removed,image,prompt FROM jobs WHERE id=?', (job['id'],)).fetchone()
        self.assertEqual((retained['removed'], retained['image'], retained['prompt']), (1, None, ''))
        self.assertFalse(self.store.asset(job['image'], job['temporary']).exists())

    def test_shared_code_rotation_and_navigation(self):
        self.assertRegex(self.code, r'^[0-9A-F]{16}$')
        self.login()
        self.register()
        page = self.admin.get('/admin?tab=users').data.decode()
        self.assertIn('id="registration-link"', page)
        self.assertIn('id=\"copy-registration-link\"', page)
        anonymous = self.app.test_client()
        shared = anonymous.get('/register?code=' + self.code)
        self.assertEqual(shared.status_code, 200)
        self.assertIn(f'value=\"{self.code}\"'.encode(), shared.data)
        invalid = self.app.test_client().get('/register?code=0000000000000000')
        self.assertIn(b'value=\"\"', invalid.data)
        self.assertIn('更换注册码', page)
        self.assertIn('生图工作台', page)
        self.assertIn(''.join(re.findall(r'.{4}', self.code)[0]), page)
        user_page = self.user.get('/').data.decode()
        self.assertNotIn('生图渠道</a>', user_page)
        self.assertNotIn(self.code, user_page)
        self.assertEqual(self.post(self.user, '/admin/registration', {'action': 'rotate'}).status_code, 403)
        self.assertEqual(self.post(self.admin, '/admin/registration', {'action': 'rotate'}).status_code, 303)
        with self.store.connection() as conn:
            fresh, initial = self.store.registration(conn)
        self.assertNotEqual(fresh, self.code)
        self.assertEqual(initial, 30)
        revoked_link = self.app.test_client().get('/register?code=' + self.code)
        self.assertIn(b'value=\"\"', revoked_link.data)
        self.assertEqual(self.user.get('/').status_code, 200)
        request = dict(email='other@gmail.com', password='member-password-123', registration_code=self.code)
        self.assertEqual(self.post(self.other, '/register', request).status_code, 400)
        formatted = ' '.join(re.findall(r'.{4}', fresh.lower()))
        self.register(self.other, code=formatted, email='other@gmail.com')
        missing_email = self.app.test_client()
        self.assertEqual(self.post(missing_email, '/register', {'password': 'member-password-123', 'registration_code': fresh}).status_code, 400)

    def test_models_cost_detail_and_optional_example_pair(self):
        self.login()
        self.add_channel()
        self.register()
        arguments = dict(id='1',protocol='gemini',base_url='https://upstream.example.test/v1beta',auth='x-goog-api-key')
        with patch('core.app.list_models', return_value=[{'id':'gemini-3-pro-image','image':True}]) as upstream:
            self.assertEqual(self.post(self.user, '/admin/channels/models', arguments).status_code, 403)
            result = self.post(self.admin, '/admin/channels/models', arguments)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json['models'][0]['id'], 'gemini-3-pro-image')
            self.assertNotIn(b'private-provider-key', result.data)
            self.assertEqual(upstream.call_args.args[-1], 'private-provider-key')
        with self.store.connection(True) as conn:
            conn.execute("UPDATE channels SET billing='tokens',input_rate=2000000,output_rate=4000000")
        full = '完整提示词 ' + '测试' * 850
        self.post(self.user, '/generate', dict(channel='1',prompt=full,size='auto',retain='1'))
        self.assertIn(b'spinner large', self.user.get('/').data)
        def upstream_image(*args, usage):
            usage.update(input=1000, output=2000)
            return PNG, 'image/png'
        with patch('core.app.generate', side_effect=upstream_image):
            self.assertTrue(self.worker.process())
        self.assertIn(full.encode(), self.user.get('/').data)
        with self.store.connection() as conn:
            stamp = conn.execute("SELECT finished FROM jobs WHERE status='done'").fetchone()[0]
        day = datetime.fromtimestamp(stamp).strftime('%Y-%m-%d')
        report = self.admin.get(f'/admin?tab=billing&start={day}&end={day}').data
        self.assertIn(b'0.01', report)
        self.assertIn('缓存输入'.encode(), report)
        with self.store.connection() as conn:
            result = conn.execute('SELECT expense,input_tokens,output_tokens FROM jobs').fetchone()
            self.assertEqual(tuple(result), (10000,1000,2000))
        saved = self.post(self.admin, '/admin/examples', dict(title='对比示例', prompt='长方形', mode='edit', active='1',
            before_image=(io.BytesIO(PNG),'before.png'), image=(io.BytesIO(PNG),'after.png')))
        self.assertEqual(saved.status_code, 303)
        previews = self.user.get('/?view=examples').data
        self.assertEqual(previews.count(b'variant=preview-v1'), 1)
        self.assertIn('2 张图'.encode(), previews)
        fragment = self.user.get('/examples/1?fragment=1').data
        self.assertIn(b'example-detail-grid', fragment)
        self.assertNotIn(b'<!doctype html>', fragment)
        self.assertNotIn(b'/examples/1/image/before', previews)
        details = self.user.get('/examples/1').data
        self.assertIn(b'/examples/1/image/before', details)
        self.assertIn('生成后'.encode(), details)
        self.assertIn('使用提示词'.encode(), details)
        image = self.user.get('/examples/1/image/before')
        self.assertEqual(image.data, PNG)
        image.close()
        self.post(self.admin, '/admin/examples', dict(id='1',title='无图',prompt='无图也可以',mode='edit',active='1',
                                                         remove_before_image='1',remove_image='1'))
        self.assertEqual(self.user.get('/examples/1/image/before').status_code,404)

    def test_thumbnails_reuse_webp_and_require_access(self):
        self.login()
        self.add_channel()
        self.register()
        self.register(self.other, email='other@gmail.com')
        image = io.BytesIO()
        Image.new('RGBA', (1600, 800), (20, 40, 50, 100)).save(image, 'PNG')
        original = image.getvalue()
        self.post(self.admin, '/admin/examples', dict(title='example', prompt='test', active='1',
                                                       image=(io.BytesIO(original), 'example.png')))
        with self.store.connection() as conn:
            name = conn.execute('SELECT image FROM examples').fetchone()[0]
        path = f'/examples/1/image?variant=preview-v1&v={name}'
        with self.user.get(path) as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, 'image/webp')
            self.assertEqual(response.headers['Cache-Control'], 'private, max-age=300, must-revalidate')
            self.assertIn('Cookie', response.vary)
            with Image.open(io.BytesIO(response.data)) as thumb:
                self.assertEqual(thumb.size, (480, 240))
                self.assertEqual(thumb.mode, 'RGBA')
            etag = response.headers['ETag']
        with patch('core.thumbnails.Image.open', side_effect=AssertionError('Preview was regenerated')):
            with self.user.get(path, headers={'If-None-Match': etag}) as cached:
                self.assertEqual(cached.status_code, 304)
        with self.user.get('/examples/1/image') as response:
            self.assertEqual(response.data, original)
        self.post(self.admin, '/admin/examples', dict(id='1', title='example', prompt='test', active='1',
                                                       image=(io.BytesIO(PNG), 'replacement.png')))
        self.assertEqual(self.user.get(path).status_code, 404)

        self.post(self.user, '/generate', dict(channel='1', prompt='sample', size='auto'))
        with patch('core.app.generate', return_value=(original, 'image/png')):
            self.worker.process()
        with self.store.connection() as conn:
            job = conn.execute('SELECT id, image FROM jobs').fetchone()
        path = f"/images/{job['id']}?variant=preview-v1"
        with self.user.get(path) as response:
            self.assertEqual(response.mimetype, 'image/webp')
            etag = response.headers['ETag']
        with self.other.get(path, headers={'If-None-Match': etag}) as response:
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
        with self.store.connection(True) as conn:
            conn.execute('UPDATE jobs SET expires=?', (now() - 1,))
        self.assertEqual(self.user.get(path).status_code, 404)

    def test_registration_domains_are_enforced_and_editable(self):
        self.login()
        self.register()
        values = dict(password='member-password-123', registration_code=self.code)
        self.assertEqual(self.post(self.other, '/register', values | {'email': 'user@studio.local'}).status_code, 400)
        self.assertEqual(self.post(self.other, '/register', values | {'email': 'user@edu.cn.example.com'}).status_code, 400)
        self.assertEqual(self.post(self.other, '/register', values | {'email': 'user@dept.example.edu.cn'}).status_code, 303)
        change = dict(action='save_domains', domains='outlook.com\nqq.com')
        self.assertEqual(self.post(self.user, '/admin/registration', change).status_code, 403)
        self.assertEqual(self.post(self.admin, '/admin/registration', change).status_code, 303)
        client = self.app.test_client()
        self.assertEqual(self.post(client, '/register', values | {'email': 'new@gmail.com'}).status_code, 400)
        self.assertEqual(self.post(client, '/register', values | {'email': 'new@outlook.com'}).status_code, 303)
        self.assertEqual(self.post(self.admin, '/admin/registration', change | {'domains': ''}).status_code, 303)
        self.assertEqual(self.post(self.app.test_client(), '/register', values | {'email': 'new@qq.com'}).status_code, 400)
        self.assertEqual(self.post(self.app.test_client(), '/login', dict(email='user@gmail.com', password=values['password'])).status_code, 303)

    def test_admin_changes_own_password_and_revokes_sessions(self):
        self.login()
        self.register()
        email = 'admin@example.test'
        old = 'admin-password-123'
        new = 'replacement-password-123'
        second = self.app.test_client()
        self.assertEqual(self.post(second, '/login', dict(email=email, password=old)).status_code, 303)
        data = dict(current_password=old, password=new, confirm_password=new)
        route = '/admin/account/password'
        self.assertEqual(self.post(self.user, route, data).status_code, 403)
        self.assertEqual(self.admin.post(route, data=data).status_code, 403)
        self.post(self.admin, route, data | {'current_password': 'wrong-password'})
        self.assertEqual(self.admin.get('/admin?tab=account').status_code, 302)
        changed = self.post(self.admin, route, data, follow_redirects=True)
        self.assertIn('密码已更新'.encode(), changed.data)
        self.assertEqual(second.get('/admin?tab=account').status_code, 303)
        self.assertEqual(self.post(second, '/login', dict(email=email, password=old)).status_code, 401)
        self.assertEqual(self.post(second, '/login', dict(email=email, password=new)).status_code, 303)

    def test_limited_admin_permissions_are_scoped_and_revocable(self):
        self.login()
        self.register()
        with self.store.connection() as conn:
            user_id = conn.execute("SELECT id FROM users WHERE email='user@gmail.com'").fetchone()[0]
        response = self.user.get('/admin?tab=channels')
        self.assertEqual(response.status_code, 403)
        page = self.admin.get('/admin?tab=users').data.decode()
        self.assertIn('value="channels"', page)
        self.assertNotIn('value="users" checked', page)
        granted = self.post(self.admin, '/admin/users', {'id': str(user_id), 'action': 'permissions',
                                                        'permissions': ['channels', 'jobs']})
        self.assertEqual(granted.status_code, 303)
        self.assertEqual(self.user.get('/admin?tab=channels').status_code, 200)
        self.assertEqual(self.user.get('/admin?tab=jobs').status_code, 200)
        self.assertEqual(self.user.get('/admin?tab=moderation').status_code, 403)
        self.assertEqual(self.user.get('/admin?tab=users').status_code, 403)
        self.add_channel()
        self.assertEqual(self.post(self.user, '/admin/channels/bulk', {'action': 'disable', 'channel_ids': ['1']}).status_code, 303)
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT active FROM channels WHERE id=1').fetchone()[0], 0)
        for route in ('registration', 'rewards', 'users', 'moderation', 'examples'):
            self.assertEqual(self.post(self.user, '/admin/' + route, {}).status_code, 403)
        for tab in ('account', 'registration', 'rewards', 'invites'):
            self.assertEqual(self.user.get('/admin?tab=' + tab).status_code, 403)
        self.assertEqual(self.post(self.user, '/admin/account/password', {}).status_code, 403)
        self.assertEqual(self.user.post('/admin/channels/bulk', data={'action': 'enable', 'channel_ids': ['1']}).status_code, 403)
        self.post(self.admin, '/admin/users', {'id': str(user_id), 'action': 'permissions', 'permissions': ['users']})
        with self.store.connection() as conn:
            self.assertEqual(json.loads(conn.execute('SELECT permissions FROM users WHERE id=?', (user_id,)).fetchone()[0]), ['channels', 'jobs'])
        self.assertEqual(self.post(self.user, '/admin/users', {'id': str(user_id), 'action': 'permissions',
                                                               'permissions': ['users']}).status_code, 403)
        self.assertEqual(self.post(self.admin, '/admin/users', {'id': '1', 'action': 'permissions',
                                                                'permissions': ['channels']}).status_code, 303)
        self.assertEqual(self.post(self.admin, '/admin/users', {'id': str(user_id), 'action': 'permissions'}).status_code, 303)
        self.assertEqual(self.user.get('/admin?tab=channels').status_code, 403)
        self.assertEqual(self.post(self.user, '/admin/channels/bulk', {'action': 'enable', 'channel_ids': ['1']}).status_code, 403)
        self.assertEqual(self.post(self.user, '/admin/channels/models', {}).status_code, 403)
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT permissions FROM users WHERE id=?', (user_id,)).fetchone()[0], '[]')

    def test_merged_registration_rewards_retention_and_role_badges(self):
        self.login()
        self.register()
        self.assertEqual(self.post(self.admin, '/admin/rewards', dict(title='每日签到', trigger='checkin', period='daily', points='5', active='1')).status_code, 303)
        users = self.admin.get('/admin?tab=users').data.decode()
        self.assertIn('role-admin', users)
        self.assertIn('role-user', users)
        self.assertIn('每日签到', users)
        self.assertIn('id="registration-link"', users)
        self.assertIn('更换注册码', users)
        navigation = [users.index(label) for label in ('生图渠道</a>', '生图任务</a>', '内容审核</a>', '用量统计</a>', '示例管理</a>', '用户管理</a>')]
        self.assertEqual(navigation, sorted(navigation))
        self.assertNotIn('价格统计', users)
        self.assertNotIn('图片保留</a>', users)
        jobs = self.admin.get('/admin?tab=jobs').data.decode()
        self.assertIn('retention-days', jobs)
        self.assertEqual(self.post(self.admin, '/admin/storage', {'days': '0', 'apply_existing': '1'}).status_code, 303)
        self.assertEqual(self.admin.get('/admin?tab=storage').status_code, 302)

    def test_reward_schedules_include_per_generation_and_date_bounds(self):
        self.login()
        self.register()
        start = reward_day().isoformat()
        self.assertEqual(self.post(self.admin, '/admin/rewards', {'title': '限时签到', 'trigger': 'checkin', 'period': 'daily',
                                                                  'points': '4', 'schedule': 'days', 'starts_on': start,
                                                                  'duration_days': '3', 'active': '1'}).status_code, 303)
        self.assertEqual(self.post(self.admin, '/admin/rewards', {'title': '每次生图奖励', 'trigger': 'generate', 'period': 'every',
                                                                  'points': '2', 'schedule': 'range', 'starts_on': start,
                                                                  'ends_on': start, 'active': '1'}).status_code, 303)
        self.assertEqual(self.post(self.admin, '/admin/rewards', {'title': '以后才开始', 'trigger': 'generate', 'period': 'once',
                                                                  'points': '9', 'schedule': 'days', 'starts_on': '2099-01-01',
                                                                  'duration_days': '3', 'active': '1'}).status_code, 303)
        with self.store.connection() as conn:
            user_id = conn.execute("SELECT id FROM users WHERE email='user@gmail.com'").fetchone()[0]
            bounded = conn.execute("SELECT starts_on,ends_on FROM rewards WHERE title='限时签到'").fetchone()
            self.assertEqual(tuple(bounded), (start, (reward_day() + timedelta(days=2)).isoformat()))
            initial = conn.execute('SELECT points FROM users WHERE id=?', (user_id,)).fetchone()[0]
        with self.store.connection(True) as conn:
            grant_rewards(conn, user_id, 'generate', 'job-one')
            grant_rewards(conn, user_id, 'generate', 'job-two')
            grant_rewards(conn, user_id, 'generate', 'job-two')
            grant_rewards(conn, user_id, 'checkin')
            grant_rewards(conn, user_id, 'checkin')
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT points FROM users WHERE id=?', (user_id,)).fetchone()[0], initial + 8)
            self.assertIn('每次触发', self.admin.get('/admin?tab=users').data.decode())
        self.register(self.other, email='outside@gmail.com')
        with self.store.connection() as conn:
            outside_id = conn.execute("SELECT id FROM users WHERE email='outside@gmail.com'").fetchone()[0]
        with self.store.connection(True) as conn:
            conn.execute("UPDATE rewards SET starts_on='2099-01-01',ends_on='2099-01-03' WHERE title='每次生图奖励'")
            before = conn.execute('SELECT points FROM users WHERE id=?', (outside_id,)).fetchone()[0]
            grant_rewards(conn, outside_id, 'generate', 'future-job')
            self.assertEqual(conn.execute('SELECT points FROM users WHERE id=?', (outside_id,)).fetchone()[0], before)

    def test_reward_month_dates_validation_and_automatic_worker_award(self):
        self.login()
        self.add_channel()
        self.register()
        settings = dict(title='每次成功生图', trigger='generate', period='every', points='2', active='1')
        with patch('core.app.reward_day', return_value=date(2026, 12, 20)):
            self.post(self.admin, '/admin/rewards', settings | {'schedule': 'month'})
            self.post(self.admin, '/admin/rewards', settings | {'title': '到下月底', 'schedule': 'next_month'})
        with self.store.connection() as conn:
            windows = [tuple(row) for row in conn.execute('SELECT starts_on,ends_on FROM rewards ORDER BY id')]
        self.assertEqual(windows, [('2026-12-20', '2026-12-31'), ('2026-12-20', '2027-01-31')])
        self.post(self.admin, '/admin/rewards', settings | {'title': '不合法日期', 'schedule': 'range',
                                                           'starts_on': '2026-12-31', 'ends_on': '2026-12-20'})
        self.post(self.admin, '/admin/rewards', settings | {'title': '不合法签到', 'trigger': 'checkin'})
        self.post(self.admin, '/admin/rewards', settings | {'title': '不合法天数', 'schedule': 'days',
                                                           'starts_on': '2026-12-20', 'duration_days': '0'})
        with self.store.connection(True) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM rewards').fetchone()[0], 2)
            conn.execute('DELETE FROM rewards')
        self.post(self.admin, '/admin/rewards', settings)
        self.post(self.user, '/generate', {'channel': '1', 'prompt': 'reward worker check', 'size': 'auto'})
        with patch('core.app.generate', return_value=(PNG, 'image/png')):
            self.assertTrue(self.worker.process())
            self.assertFalse(self.worker.process())
        with self.store.connection() as conn:
            # Registration 30, generation cost 3, successful-job reward 2.
            self.assertEqual(conn.execute("SELECT points FROM users WHERE email='user@gmail.com'").fetchone()[0], 29)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM claims').fetchone()[0], 1)

    def test_reward_window_blocks_early_and_late_checkins(self):
        self.login()
        self.register()
        self.post(self.admin, '/admin/rewards', dict(title='当日活动', trigger='checkin', period='daily', points='5',
                                                     active='1', schedule='range', starts_on='2026-12-20', ends_on='2026-12-20'))
        with patch('core.app.reward_day', return_value=date(2026, 12, 19)), patch('core.storage.reward_day', return_value=date(2026, 12, 19)):
            self.assertNotIn('当日活动'.encode(), self.user.get('/?view=points').data)
            self.post(self.user, '/check-in', {})
        with patch('core.app.reward_day', return_value=date(2026, 12, 21)), patch('core.storage.reward_day', return_value=date(2026, 12, 21)):
            self.assertNotIn('当日活动'.encode(), self.user.get('/?view=points').data)
            self.post(self.user, '/check-in', {})
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM claims').fetchone()[0], 0)
        with patch('core.app.reward_day', return_value=date(2026, 12, 20)), patch('core.storage.reward_day', return_value=date(2026, 12, 20)):
            self.assertIn('当日活动'.encode(), self.user.get('/?view=points').data)
            self.post(self.user, '/check-in', {})
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM claims').fetchone()[0], 1)

    def test_moderation_rules_deduct_bounded_points_and_keep_audit(self):
        self.login()
        self.register()
        self.assertEqual(self.post(self.admin, '/admin/moderation', {'title': '扣分测试', 'terms': 'penalty-probe',
                                                                     'policy': 'block', 'points_delta': '-7', 'active': '1'}).status_code, 303)
        page = self.admin.get('/admin?tab=moderation').data.decode()
        self.assertIn('批量设置扣分', page)
        self.assertIn('扣分测试', page)
        blocked = self.post(self.user, '/generate', {'channel': '1', 'prompt': 'penalty-probe', 'size': 'auto'})
        self.assertEqual(blocked.status_code, 303)
        with self.store.connection(True) as conn:
            user_id = conn.execute("SELECT id FROM users WHERE email='user@gmail.com'").fetchone()[0]
            conn.execute('UPDATE users SET points=3 WHERE id=?', (user_id,))
        self.post(self.user, '/generate', {'channel': '1', 'prompt': 'penalty-probe', 'size': 'auto'})
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT points FROM users WHERE id=?', (user_id,)).fetchone()[0], 0)
            self.assertEqual([row[0] for row in conn.execute('SELECT penalty FROM moderation_events ORDER BY id')], [7, 3])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ledger WHERE user_id=? AND amount<0", (user_id,)).fetchone()[0], 2)

    def test_moderation_bulk_penalties_apply_once_and_require_permission(self):
        self.login()
        self.register()
        rule = {'title': '规则一', 'terms': 'shared-penalty-term', 'policy': 'block', 'points_delta': '0', 'active': '1'}
        self.post(self.admin, '/admin/moderation', rule)
        self.post(self.admin, '/admin/moderation', rule | {'title': '规则二'})
        with self.store.connection() as conn:
            ids = [str(row[0]) for row in conn.execute('SELECT id FROM moderation_rules WHERE title IN (?,?)', ('规则一', '规则二'))]
        data = {'action': 'penalties', 'points_delta': '-6', 'rule_ids': ids}
        self.assertEqual(self.post(self.user, '/admin/moderation', data).status_code, 403)
        self.post(self.admin, '/admin/moderation', data | {'points_delta': '6'})
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT SUM(penalty) FROM moderation_rules').fetchone()[0], 0)
        self.post(self.admin, '/admin/moderation', data)
        self.post(self.user, '/generate', {'channel': '1', 'prompt': 'shared-penalty-term', 'size': 'auto'})
        self.post(self.admin, '/generate', {'channel': '1', 'prompt': 'shared-penalty-term', 'size': 'auto'})
        with self.store.connection() as conn:
            self.assertEqual(conn.execute("SELECT points FROM users WHERE email='user@gmail.com'").fetchone()[0], 24)
            self.assertEqual([row[0] for row in conn.execute('SELECT penalty FROM moderation_events ORDER BY id')], [6, 0])
        self.post(self.admin, '/admin/moderation', data | {'points_delta': '0'})
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT SUM(penalty) FROM moderation_rules').fetchone()[0], 0)

    def test_moderation_and_example_admin_pages_use_compact_cards(self):
        self.login()
        rules = self.admin.get('/admin?tab=moderation').data.decode()
        examples = self.admin.get('/admin?tab=examples').data.decode()
        self.assertIn('rule-card-grid', rules)
        self.assertIn('rule-new', rules)
        self.assertIn('admin-example-grid', examples)
        self.assertIn('example-new', examples)

    def test_admin_password_operation_checks_actor_and_revokes_target_sessions(self):
        self.login()
        with self.store.connection(True) as conn:
            conn.execute("INSERT INTO users(email,password,role,created) VALUES(?,?,'admin',?)",
                         ('second-admin@example.test', generate_password_hash('second-admin-password-123'), now()))
        second = self.app.test_client()
        self.assertEqual(self.post(second, '/login', {'email': 'second-admin@example.test',
                                                      'password': 'second-admin-password-123'}).status_code, 303)
        admin_page = self.admin.get('/admin?tab=users').data.decode()
        self.assertIn('当前登录管理员的密码', admin_page)
        data = {'id': '2', 'action': 'reset_password', 'current_password': 'wrong-current-password',
                'password': 'new-second-admin-password-123', 'confirm_password': 'new-second-admin-password-123'}
        self.assertEqual(self.post(self.admin, '/admin/users', data).status_code, 303)
        with self.store.connection() as conn:
            self.assertTrue(check_password_hash(conn.execute('SELECT password FROM users WHERE id=2').fetchone()[0],
                                                 'second-admin-password-123'))
        data['current_password'] = 'admin-password-123'
        self.assertEqual(self.post(self.admin, '/admin/users', data).status_code, 303)
        self.assertEqual(second.get('/admin?tab=channels').status_code, 303)
        self.assertEqual(self.post(second, '/login', {'email': 'second-admin@example.test',
                                                      'password': 'second-admin-password-123'}).status_code, 401)
        self.assertEqual(self.post(second, '/login', {'email': 'second-admin@example.test',
                                                      'password': 'new-second-admin-password-123'}).status_code, 303)

    def test_channel_bulk_requires_admin_and_csrf(self):
        self.login()
        self.add_channel()
        self.register()
        forbidden = self.post(self.user, '/admin/channels/bulk', {'action':'disable','channel_ids':['1']})
        self.assertEqual(forbidden.status_code,403)
        disabled = self.post(self.admin, '/admin/channels/bulk', {'action':'disable','channel_ids':['1']})
        self.assertEqual(disabled.status_code,303)
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT active FROM channels WHERE id=1').fetchone()[0],0)
        page = self.admin.get('/admin?tab=channels')
        self.assertEqual(page.status_code,200)
        self.assertEqual(page.data.count(b'class="channel-select"'),1)
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM channels').fetchone()[0],1)

    def test_two_images_moderation_and_cost_report(self):
        self.login()
        self.add_channel()
        self.register()
        with self.store.connection(True) as conn:
            conn.execute("UPDATE channels SET billing='call',call_rate=10000,vendor='Relay',website='https://relay.example.test'")
        self.post(self.user, '/generate', dict(channel='1',prompt='晚霞风景',size='2K@4:3',quantity='2',retain='1'))
        with patch('core.app.generate', return_value=(PNG, 'image/png')) as provider:
            self.assertTrue(self.worker.process())
            self.assertEqual(provider.call_count,2)
        with self.store.connection() as conn:
            job = conn.execute('SELECT * FROM jobs').fetchone()
            self.assertEqual((job['image_count'],job['calls'],job['expense'],job['cost']), (2,2,20000,6))
        response = self.user.get('/images/'+job['id']+'/2')
        self.assertEqual(response.data,PNG)
        response.close()
        report = self.admin.get('/admin?tab=billing&q=user%40gmail.com&order=images').data
        self.assertIn(b'https://relay.example.test',report)
        self.assertIn(b'0.02',report)
        rejected = self.post(self.user, '/generate', dict(channel='1',prompt='色情性交',size='auto',retain='0'))
        self.assertEqual(rejected.status_code,303)
        self.assertEqual(self.user.get('/').status_code,200)
        self.post(self.admin, '/admin/moderation', dict(title='验证规则',terms='verify-ban',policy='ban',active='1'))
        self.post(self.user, '/generate', dict(channel='1',prompt='verify ban',size='auto',retain='0'))
        self.assertEqual(self.user.get('/').status_code,303)
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM jobs').fetchone()[0],1)
            self.assertEqual([row['action'] for row in conn.execute('SELECT action FROM moderation_events ORDER BY id')], ['block','ban'])

    def test_partial_result_refund_and_capabilities(self):
        self.login()
        self.add_channel()
        self.register()
        with self.store.connection(True) as conn:
            conn.execute('UPDATE channels SET capabilities=?',(json.dumps(dict(ratios=['1:1'],resolutions=['1K'])),))
        self.post(self.user,'/generate',dict(channel='1',prompt='sample',size='2K@16:9',quantity='2',retain='1'))
        self.post(self.user,'/generate',dict(channel='1',prompt='sample',size='1K@1:1',quantity='2',retain='1'))
        with patch('core.app.generate',side_effect=[(PNG,'image/png'),ProviderError('upstream')]):
            self.assertTrue(self.worker.process())
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM jobs').fetchone()[0],1)
            result = conn.execute('SELECT status,cost,image_count,requested_count FROM jobs').fetchone()
            self.assertEqual(tuple(result),('done',3,1,2))
            self.assertEqual(conn.execute('SELECT points FROM users WHERE id=2').fetchone()[0],27)


class AdapterTests(unittest.TestCase):
    def test_model_recommendation_and_missing_usage(self):
        response = b'{"models":[{"name":"models/gemini-3-pro-image","supportedGenerationMethods":["generateContent"]},{"name":"models/gemini-text"}]}'
        with patch('core.providers.exchange', return_value=response) as request:
            self.assertEqual(list_models('gemini','https://api.example.test/v1beta','x-goog-api-key','test-api-key'),
                             [{'id':'gemini-3-pro-image','image':True},{'id':'gemini-text','image':False}])
            self.assertEqual(request.call_args.args[0], 'https://api.example.test/v1beta/models')
        self.assertIsNone(charge({'billing':'tokens','input_rate':1,'output_rate':2},{'input':10}))
        self.assertEqual(charge({'billing':'image','image_rate':25000},{}),25000)

    def test_resolution_and_subclass_token_rates(self):
        channel = {'billing':'image','image_rate':100000,'resolution_rates':'{"1K":10000,"2K":20000,"4K":40000}',
                   'protocol':'gemini','model':'nano-banana-2.1','params':'{}','dimensions':'gemini','capabilities':'{}'}
        self.assertEqual(charge(channel,{},size='2K@1:1'),20000)
        channel['default_tier'] = '1K'
        self.assertEqual(charge(channel,{},size='auto'),10000)
        token_channel = {'billing':'tokens','input_rate':1_000_000,'output_rate':2_000_000,
                         'cached_input_rate':500_000,'image_input_rate':250_000}
        self.assertEqual(charge(token_channel,{'input':100,'cached_input':20,'image_input':30,'output':10}),37)
        self.assertIsNone(charge(token_channel,{'input':100,'cached_input':20,'output':10}))

    def test_versioned_and_custom_endpoints(self):
        self.assertEqual(endpoint('https://relay.example.test/proxy/v1beta','/v1beta/models/{model}:generateContent','models/nano-banana-2.1'),
                         'https://relay.example.test/proxy/v1beta/models/nano-banana-2.1:generateContent')
        self.assertEqual(endpoint('https://relay.example.test/v1','/images/custom'),
                         'https://relay.example.test/v1/images/custom')
        for invalid in ('//other.test/images', '/a/../images', 'https://other.test/generate'):
            with self.assertRaises(ValueError):
                endpoint('https://relay.example.test',invalid)
        record = dict(protocol='images',base_url='https://relay.example.test/v1',model='gpt-image-2.5-flare',
                      auth='bearer',api_key='mock-key',params='{}',endpoints='{"generate":"/v1/relay/images"}')
        encoded = base64.b64encode(PNG).decode()
        with patch('core.providers.exchange', return_value=json.dumps({'data':[{'b64_json':encoded}]*2}).encode()) as upstream:
            self.assertEqual(len(generate(record,'sample',size='1152x864',selected={'quality':'xhigh','output_format':'webp','background':'transparent'},count=2)),2)
            self.assertTrue(upstream.call_args.args[0].endswith('/v1/relay/images'))
            self.assertEqual(json.loads(upstream.call_args.args[2]),dict(model='gpt-image-2.5-flare',n=2,
                prompt='sample',size='1152x864',quality='xhigh',output_format='webp',background='transparent'))

        custom_record = dict(protocol='custom',base_url='https://relay.example.test/v1',model='image-model-a',
            auth='bearer',api_key='mock-key',endpoints='{"generate":"/v1/models/image-model-a:paint"}',
            params=json.dumps({'generate_path':'/legacy/generate','generate_body':{'prompt':'{{prompt}}'},'output':'data.0.b64_json'}))
        with patch('core.providers.exchange', return_value=json.dumps({'data':[{'b64_json':encoded}]}).encode()) as upstream:
            self.assertEqual(generate(custom_record,'sample'),(PNG,'image/png'))
            self.assertTrue(upstream.call_args.args[0].endswith('/v1/models/image-model-a:paint'))

    def test_requests_and_images(self):
        jpeg_data, jpeg_mime = image_bytes(jpeg())
        self.assertEqual(jpeg_data[:2], b'\xff\xd8')
        self.assertEqual(jpeg_mime, 'image/jpeg')
        encoded = base64.b64encode(PNG).decode()
        provider = dict(protocol='images', base_url='https://api.example.test/v1', model='gpt-image-2',
                        auth='bearer', api_key='private-test-key', edit='auto', capability='', params='{}',
                        endpoints='{"generate":"/v1/models/{model}:paint","edit":"/v1/models/{model}:remix"}')
        with patch('core.providers.exchange', return_value=json.dumps({'data':[{'b64_json':encoded}]}).encode()) as call:
            self.assertEqual(generate(provider, 'sample'), (PNG, 'image/png'))
            self.assertTrue(call.call_args[0][0].endswith('/models/gpt-image-2:paint'))
            self.assertIn('Bearer private-test-key', call.call_args[0][3].values())
            self.assertEqual(generate(provider, 'sample', (PNG, 'image/png'))[0], PNG)
            self.assertTrue(call.call_args[0][0].endswith('/models/gpt-image-2:remix'))
            self.assertIn(b'filename="reference.png"', call.call_args[0][2])
        provider |= dict(protocol='responses', model='gpt-5', base_url='https://api.openai.com/v1')
        with patch('core.providers.exchange', return_value=json.dumps({'output':[{'type':'image_generation_call','result':encoded}]}).encode()) as call:
            self.assertEqual(generate(provider, 'sample', (PNG, 'image/png'))[0], PNG)
            request = json.loads(call.call_args[0][2])
            self.assertEqual(request['tool_choice']['type'], 'image_generation')
            self.assertNotIn('previous_response_id', request)
        provider |= dict(protocol='gemini', model='gemini-3-pro-image-preview', auth='x-goog-api-key', endpoints='{}')
        self.assertTrue(edit_support(provider)[0])
        with patch('core.providers.exchange', return_value=json.dumps({'candidates':[{'content':{'parts':[{'inlineData':{'data':encoded}}]}}]}).encode()) as call:
            self.assertEqual(generate(provider, 'sample', (PNG, 'image/png'), '1:1')[0], PNG)
            self.assertTrue(call.call_args[0][0].endswith('gemini-3-pro-image-preview:generateContent'))
            request = json.loads(call.call_args[0][2])
            self.assertEqual(request['generationConfig']['imageConfig']['aspectRatio'], '1:1')
            self.assertEqual(request['contents'][0]['parts'][1]['inlineData']['data'], encoded)
        provider |= dict(protocol='custom', model='relay-image', params=json.dumps(dict(
            generate_path='/generate', generate_body={'text':'{{prompt}}'}, poll_path='/status/{id}',
            output='results.0.data')), auth='x-api-key')
        self.assertFalse(edit_support(provider)[0])
        with patch('core.providers.exchange', side_effect=[b'{"id":"abc"}', json.dumps({'status':'succeeded','results':[{'data':encoded}]}).encode()]) as call:
            with patch('core.providers.time.sleep'):
                self.assertEqual(generate(provider, 'sample')[0], PNG)
            self.assertTrue(call.call_args[0][0].endswith('/status/abc'))


if __name__ == '__main__':
    unittest.main(verbosity=2)


