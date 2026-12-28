"""A small self-hosted image studio with email accounts and local storage."""
from datetime import date, datetime, timedelta
from functools import wraps
import hmac
import hashlib
import ipaddress
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
import re
import secrets
from shutil import copyfile
import threading
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from flask import (Flask, abort, flash as flask_flash, g, jsonify, redirect, render_template, request,
                   send_file, session, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

from .billing import CURRENCIES, charge, money, rate
from .capabilities import BACKGROUNDS, QUALITY, capabilities, validate_capabilities, validate_options
from .moderation import apply_rule, matches, normalized, suspend
from .providers import (AUTH, DEFAULT_ENDPOINTS, MAX_UPLOAD, PROTOCOLS, SIZE_PRESETS, UPSTREAM_SAFETY_ERROR, ProviderError,
                       edit_support, endpoint_path, generate, https_url, image_bytes, list_models, uploaded_image, validate_channel)
from .reports import summarize
from .secrets import SecretBox
from .i18n import register_i18n, translate
from .storage import (SITE_ASSET_KEYS, Store, credit, failure, grant_rewards, new_id, new_registration_code, now,
                      reward_day, token_hash)
from .thumbnails import THUMBNAIL_SUFFIX, thumbnail

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA = PROJECT_ROOT / 'instance'

COOKIE = 'studio_access'
SESSION_TTL = 12 * 60 * 60
PUBLIC_STATIC_FILES = frozenset({'avatar.jpg', 'cover.jpg', 'favicon.ico', 'i18n.js',
                                 'select-chevron.svg', 'studio-icon.png', 'studio.css'})
TURNSTILE_VERIFY_URL = 'https://challenges.cloudflare.com/turnstile/v0/siteverify'
PERMANENT_BAN_SECONDS = 100 * 365 * 86400
USER_JOB_LIMIT = 12
GALLERY_PAGE_SIZE = 18
CHANNEL_ORDER = 'sort_order, vendor, id'
ADMIN_NAV = (('channels', '生图渠道', '⊞'), ('jobs', '生图任务', '▤'),
             ('moderation', '内容审核', '◇'), ('billing', '用量统计', '◈'),
             ('examples', '示例管理', '▣'), ('appearance', '网站样式', '◐'),
             ('users', '用户管理', '◎'))
DELEGABLE_TABS = {key for key, _, _ in ADMIN_NAV if key != 'users'}
SITE_NAME_KEYS = ('site_name',) + SITE_ASSET_KEYS
DEFAULT_SITE_NAME = '图像工作室'
SITE_NAME_LIMIT = 8
MERGED_TABS = {'invites': 'users', 'registration': 'users', 'account': 'users',
               'rewards': 'users', 'storage': 'jobs'}
DUMMY_PASSWORD = generate_password_hash(secrets.token_hex(24))
EMAIL = re.compile(r'[^@\s]{1,64}@[A-Za-z0-9][A-Za-z0-9.-]{0,185}\.[A-Za-z]{2,30}')

REGISTRATION_DOMAINS = ('gmail.com', 'foxmail.com', '163.com', 'qq.com', 'icloud.com', 'edu.cn')
DOMAIN = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,30}')


def flash(message, category='message'):
    return flask_flash(translate(message), category)


def admin_permissions(user):
    if not user:
        return set()
    if user['role'] == 'admin':
        return {key for key, _, _ in ADMIN_NAV}
    try:
        selected = json.loads(user['permissions'])
    except (ValueError, TypeError):
        return set()
    if not isinstance(selected, list):
        return set()
    return {key for key in selected if isinstance(key, str) and key in DELEGABLE_TABS}


def registration_domains(conn):
    row = conn.execute("SELECT value FROM settings WHERE key='registration_domains'").fetchone()
    return row['value'].splitlines() if row else REGISTRATION_DOMAINS


def registration_domain_allowed(address, domains):
    domain = address.rsplit('@', 1)[-1]
    return domain in domains or ('edu.cn' in domains and domain.endswith('.edu.cn') and bool(DOMAIN.fullmatch(domain)))


def save_registration_domains(conn):
    domains = list(dict.fromkeys(domain for domain in re.split(r'[\s,，]+', form_text('domains', 8192, False).lower()) if domain))
    if len(domains) > 100 or any(len(domain) > 253 or not DOMAIN.fullmatch(domain)
                                or domain == 'studio.local' or domain.endswith('.studio.local') for domain in domains):
        raise ValueError('最多填写 100 个有效域名。studio.local 保留给服务器创建的管理员账号。')
    conn.execute("INSERT INTO settings(key,value) VALUES ('registration_domains', ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", ('\n'.join(domains),))


def site_settings(conn):
    marks = ','.join('?' for _ in SITE_NAME_KEYS)
    stored = dict(conn.execute(f'SELECT key,value FROM settings WHERE key IN ({marks})', SITE_NAME_KEYS).fetchall())
    return dict(site_name=stored.get('site_name') or DEFAULT_SITE_NAME,
                login_cover=stored.get('login_cover') or '',
                site_icon=stored.get('site_icon') or '',
                site_avatar=stored.get('site_avatar') or '',
                site_favicon=stored.get('site_favicon') or '')


def save_setting(conn, key, value):
    conn.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                 (key, value))


def site_name():
    return getattr(g, 'site', {}).get('site_name') or DEFAULT_SITE_NAME


def form_text(name, maximum, required=True):
    data = request.form.get(name, '').strip()
    if (required and not data) or len(data) > maximum:
        raise ValueError('请检查表单的必填项和长度')
    return data


def whole_number(name, minimum, maximum):
    try:
        value = int(request.form.get(name, ''))
    except ValueError as exc:
        raise ValueError('请填写有效的整数') from exc
    if not minimum <= value <= maximum:
        raise ValueError(f'数字必须在 {minimum} 至 {maximum} 之间')
    return value


def email_address():
    value = request.form.get('email', '').strip().casefold()
    if len(value) > 254 or not EMAIL.fullmatch(value):
        raise ValueError('请输入有效的邮箱地址')
    return value


def new_password():
    password = request.form.get('password', '')
    if not 12 <= len(password) <= 128:
        raise ValueError('密码长度应为 12 到 128 个字符')
    return password


def limited(conn, buckets):
    stamp = now()
    blocked = False
    for bucket, limit, penalty in buckets:
        row = conn.execute('SELECT * FROM limits WHERE bucket=?', (bucket,)).fetchone()
        if row and row['blocked'] > stamp:
            blocked = True
            continue
        started = row['started'] if row and stamp - row['started'] < 600 else stamp
        count = row['hits'] + 1 if row and stamp - row['started'] < 600 else 1
        ban = stamp + penalty if count >= limit else 0
        conn.execute('''INSERT INTO limits VALUES(?,?,?,?)
            ON CONFLICT(bucket) DO UPDATE SET started=excluded.started,hits=excluded.hits,blocked=excluded.blocked''',
                     (bucket, started, count, ban))
    return blocked


def turnstile_config():
    site_key = os.environ.get('STUDIO_TURNSTILE_SITE_KEY', '').strip()
    secret_key = os.environ.get('STUDIO_TURNSTILE_SECRET_KEY_ENC', '').strip()
    if secret_key:
        secret_key = channel_secret_box().decrypt(secret_key)
    else:
        secret_key = os.environ.get('STUDIO_TURNSTILE_SECRET_KEY', '').strip()
    return site_key, secret_key


def channel_secret_box():
    key_file = Path(os.environ.get('STUDIO_CHANNEL_KEY_FILE',
                                   Path(os.environ.get('STUDIO_DATA', DEFAULT_DATA)) / 'channel-secrets.key'))
    return SecretBox(key_file)


def application_secret():
    encrypted = os.environ.get('STUDIO_SECRET_ENC', '').strip()
    if encrypted:
        return channel_secret_box().decrypt(encrypted)
    return os.environ['STUDIO_SECRET']


def verify_turnstile(token, remote_addr, expected_action):
    site_key, secret_key = turnstile_config()
    if not site_key and not secret_key:
        return True
    if not site_key or not secret_key or not token:
        return False
    payload = urlencode({'secret': secret_key, 'response': token, 'remoteip': remote_addr or ''}).encode()
    try:
        with urlopen(Request(TURNSTILE_VERIFY_URL, data=payload, method='POST'), timeout=5) as response:
            result = json.loads(response.read())
    except (OSError, ValueError, TypeError):
        return None
    return bool(result.get('success') and result.get('action') == expected_action
                and result.get('hostname') == request.host.split(':', 1)[0])


class Worker:
    def __init__(self, store):
        self.store = store
        self.wake = threading.Event()

    def start(self):
        # A restart cannot reliably tell whether a paid request reached the provider.
        with self.store.connection(True) as conn:
            for row in conn.execute("SELECT * FROM jobs WHERE status='running'").fetchall():
                failure(conn, row, '服务重启，已退款。请重新提交')
        threading.Thread(target=self.loop, name='studio-worker', daemon=True).start()

    def loop(self):
        next_cleanup = 0
        while True:
            try:
                if now() >= next_cleanup:
                    self.store.cleanup()
                    next_cleanup = now() + 60
                if self.process():
                    continue
            except Exception:
                import logging
                logging.error('Local worker operation failed; retrying its queue')
            self.wake.wait(2)
            self.wake.clear()

    def process(self):
        store = self.store
        with store.connection(True) as conn:
            job = conn.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY created,rowid LIMIT 1").fetchone()
            if not job:
                return False
            user = conn.execute('SELECT banned FROM users WHERE id=?', (job['user_id'],)).fetchone()
            channel = store.channel(conn.execute('SELECT * FROM channels WHERE id=? AND active=1', (job['channel_id'],)).fetchone())
            if user['banned'] or not channel:
                failure(conn, job, '账号或渠道当前不可用')
                return True
            conn.execute("UPDATE jobs SET status='running' WHERE id=?", (job['id'],))
        legacy_ref = store.asset(job['id'] + '.ref', True)
        ref = store.asset(job['reference_image']) if job['reference_image'] else legacy_ref
        filenames = []
        try:
            parameters = json.loads(store.asset(job['id'] + '.json', True).read_text())
            source = image_bytes(ref.read_bytes()) if ref.exists() else None
            if job['mode'] == 'edit' and (not source or (not parameters.get('probe') and not edit_support(channel)[0])):
                raise ProviderError('参考图片已失效，或渠道已关闭图生图')
            if job['model_id'] and (job['model_id'] != channel['model'] or job['protocol'] != channel['protocol']):
                raise ProviderError('管理员更新了渠道模型或协议，请重新提交任务')
            selected = parameters.get('selected', json.loads(job['options']))
            count = job['requested_count']
            stored_size = parameters.get('size', job['size'])
            validate_options(channel, stored_size, selected, count)
            images, usage, calls = generate_batch(channel, job['prompt'], source, stored_size, selected, count)
            if (isinstance(images, tuple) and len(images) == 2 and isinstance(images[1], str)
                    and images[1].startswith('image/')):
                images = [images]
            if not images:
                raise ProviderError('上游没有返回图片')
            with store.connection(True) as conn:
                retain = store.retention(conn)
                temporary = False
                for index, (data, mime) in enumerate(images):
                    filename = job['id'] + ('.second' if index else '') + '.' + mime.split('/')[-1]
                    filenames.append(filename)
                    store.asset(filename, temporary).write_bytes(data)
                expiration = now() + retain * 86400 if retain else None
                refund = (job['cost'] // count) * (count - len(images))
                credit(conn, job['user_id'], refund, f"部分图片未生成 · {job['id'][:8]}")
                conn.execute("""UPDATE jobs SET status='done',image=?,extra_image=?,image_count=?,calls=?,
                    temporary=?,expires=?,finished=?,expense=?,currency=?,input_tokens=?,output_tokens=?,
                    cached_input_tokens=?,image_input_tokens=?,cost=cost-?,error=? WHERE id=?""",
                             (filenames[0], filenames[1] if len(filenames)>1 else None,len(images),calls,
                              temporary,expiration,now(),charge(channel,usage,len(images),calls,stored_size),channel['currency'],
                              usage.get('input'),usage.get('output'),usage.get('cached_input'),usage.get('image_input'),refund,
                              '上游仅返回部分图片，已退还未生成部分的积分。' if len(images)<count else None, job['id']))
                if not parameters.get('probe'):
                    grant_rewards(conn, job['user_id'], 'generate', job['id'])
                elif source:
                    current = store.channel(conn.execute('SELECT * FROM channels WHERE id=?', (channel['id'],)).fetchone())
                    if current and all(current[name] == channel[name] for name in ('protocol', 'base_url', 'model', 'params', 'api_key', 'auth')):
                        conn.execute('UPDATE channels SET capability=? WHERE id=?', ('yes', channel['id']))
        except Exception as exc:
            for filename in filenames:
                store.asset(filename, temporary).unlink(missing_ok=True)
            with store.connection(True) as conn:
                failure(conn, job, str(exc) if isinstance(exc, ProviderError) else '图片处理失败，请重试')
        finally:
            legacy_ref.unlink(missing_ok=True)
            store.asset(job['id'] + '.json', True).unlink(missing_ok=True)
        return True


def client_address():
    remote = request.remote_addr or ''
    if remote in {'127.0.0.1', '::1'}:
        for value in request.headers.get('X-Forwarded-For', '').split(','):
            candidate = value.strip()
            try:
                ipaddress.ip_address(candidate)
            except ValueError:
                continue
            return candidate
    return remote or 'unknown'


def create_app(data=None, temporary=None, secret=None, start_worker=False, secure=True, prefix=''):
    data = Path(data or os.environ.get('STUDIO_DATA', DEFAULT_DATA))
    temporary = Path(temporary or os.environ.get('STUDIO_TEMP', data / 'runtime'))
    store = Store(data, temporary)
    app = Flask(__name__, template_folder=str(PROJECT_ROOT / 'templates'),
                static_folder=str(PROJECT_ROOT / 'static'))
    app.config.update(SECRET_KEY=secret or application_secret(), MAX_CONTENT_LENGTH=2 * MAX_UPLOAD + 128 * 1024,
                      MAX_FORM_MEMORY_SIZE=256 * 1024, MAX_FORM_PARTS=28, SESSION_COOKIE_SECURE=secure,
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Strict',
                      SESSION_COOKIE_NAME='studio_form', SESSION_COOKIE_PATH=prefix + '/')
    if prefix:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_prefix=1)
    register_i18n(app, secure=secure, prefix=prefix)
    allowed_hosts = os.environ.get('STUDIO_ALLOWED_HOSTS', '').split()
    if allowed_hosts:
        app.config['TRUSTED_HOSTS'] = allowed_hosts
    worker = Worker(store)
    app.extensions.update(studio=store, worker=worker)
    if start_worker:
        worker.start()

    def render(name, **values):
        session.setdefault('csrf', secrets.token_urlsafe(24))
        return render_template(name, **values)

    def can_manage(tab):
        return tab in admin_permissions(getattr(g, 'user', None))

    @app.context_processor
    def management_context():
        return dict(admin_nav=ADMIN_NAV, can_manage=can_manage, admin_permissions=admin_permissions,
                    today=reward_day().isoformat(), site_name=site_name, site=getattr(g, 'site', {}),
                    turnstile_site_key=(turnstile_config()[0] if all(turnstile_config()) else ''))

    @app.before_request
    def identify():
        client = client_address()
        agent = request.headers.get('User-Agent', '').casefold()
        if any(marker in agent for marker in ('burpsuite', 'artex')):
            with store.connection(True) as conn:
                limited(conn, [('ua-ban:' + token_hash(client), 1, PERMANENT_BAN_SECONDS)])
            abort(403)
        with store.connection() as conn:
            blocked = conn.execute('SELECT MAX(blocked) AS blocked FROM limits WHERE bucket IN (?,?)',
                                   ('scan-ip:' + token_hash(client), 'ua-ban:' + token_hash(client))).fetchone()
        if blocked and blocked['blocked'] and blocked['blocked'] > now():
            abort(429)
        g.user = None
        token = request.cookies.get(COOKIE, '')
        if re.fullmatch(r'[\w-]{43}', token, flags=re.ASCII):
            g.token = token_hash(token)
            with store.connection() as conn:
                g.user = conn.execute('''SELECT users.* FROM users JOIN sessions ON users.id=sessions.user_id
                    WHERE sessions.token=? AND sessions.expires>? AND users.banned=0''', (g.token, now())).fetchone()
        if request.endpoint == 'static':
            filename = request.view_args.get('filename', '').casefold()
            if filename == 'studio.js':
                if not g.user:
                    abort(404)
            elif filename not in PUBLIC_STATIC_FILES:
                abort(404)
            return
        with store.connection() as conn:
            g.site = site_settings(conn)
        if request.method == 'POST':
            origin = request.headers.get('Origin')
            if (request.headers.get('Sec-Fetch-Site') == 'cross-site'
                    or (origin and origin != 'null'
                        and (urlsplit(origin).netloc != request.host or urlsplit(origin).scheme != request.scheme))):
                abort(403)
            supplied = request.form.get('csrf', '')
            expected = session.get('csrf', '')
            if not expected or not hmac.compare_digest(supplied.encode(), expected.encode()):
                abort(403)

    @app.after_request
    def headers(response):
        if request.endpoint == 'static' and request.view_args.get('filename', '').casefold() == 'studio.js':
            response.headers['Cache-Control'] = 'private, no-store'
            response.headers['Vary'] = 'Cookie'
        elif not getattr(g, 'image_response', False) and request.endpoint != 'static':
            response.headers['Cache-Control'] = 'private, no-store'
        policy = "default-src 'self'; img-src 'self' blob:; style-src 'self'; script-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        site_key, secret_key = turnstile_config()
        if site_key and secret_key:
            policy += "; script-src-elem 'self' https://challenges.cloudflare.com; frame-src https://challenges.cloudflare.com; connect-src 'self' https://challenges.cloudflare.com"
        response.headers['Content-Security-Policy'] = policy
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Permissions-Policy'] = 'camera=(), microphone=(), geolocation=()'
        if secure:
            response.headers['Strict-Transport-Security'] = 'max-age=31536000'
        return response

    @app.errorhandler(403)
    def forbidden(_):
        return render('error.html', message='需要权限，或表单已过期。请返回工作台重新登录。'), 403

    @app.errorhandler(404)
    def missing_route(_):
        client = client_address()
        with store.connection(True) as conn:
            limited(conn, [('scan-ip:' + token_hash(client), 11, PERMANENT_BAN_SECONDS)])
        return render('error.html', message='页面不存在或当前账号无权访问。'), 404

    @app.errorhandler(429)
    def rate_limited(_):
        return render('error.html', message='请求过于频繁，请稍后重试。'), 429

    @app.errorhandler(413)
    def too_large(_):
        return render('error.html', message='请确认每张图片小于 8 MB。'), 413

    def require(admin=False, permission=None):
        def decorate(function):
            @wraps(function)
            def wrapped(*args, **kwargs):
                if not g.user:
                    return redirect(url_for('auth'), code=303)
                if admin and g.user['role'] != 'admin':
                    abort(403)
                if permission and not can_manage(permission):
                    abort(403)
                return function(*args, **kwargs)
            return wrapped
        return decorate

    def set_login(user_id, response, expected_password=None):
        token = secrets.token_urlsafe(32)
        with store.connection(True) as conn:
            if getattr(g, 'token', None):
                conn.execute('DELETE FROM sessions WHERE token=?', (g.token,))
            enabled = conn.execute('SELECT banned,password FROM users WHERE id=?', (user_id,)).fetchone()
            if not enabled or enabled['banned'] or (expected_password is not None and enabled['password'] != expected_password):
                abort(403)
            conn.execute('INSERT INTO sessions VALUES(?,?,?)', (token_hash(token), user_id, now() + SESSION_TTL))
        session.clear()
        response.set_cookie(COOKIE, token, httponly=True, secure=secure, samesite='Strict',
                            max_age=SESSION_TTL, path=prefix + '/')
        return response

    @app.route('/login', methods=['GET', 'POST'])
    def auth():
        if request.method == 'GET':
            if g.user:
                return redirect(url_for('workspace'))
            return render('auth.html', joining=False)
        try:
            address = email_address()
        except ValueError as exc:
            return render('auth.html', joining=False, error=str(exc)), 400
        client = client_address()
        pair = 'login:' + token_hash(client + '|' + address)
        with store.connection(True) as conn:
            blocked = limited(conn, [(pair, 5, 900), ('login-ip:' + token_hash(client), 35, 900),
                                     ('login-account:' + token_hash(address), 8, 900),
                                     ('login-scan:' + token_hash(client), 80, 86400)])
            if request.form.get('website', '').strip():
                limited(conn, [('login-bot:' + token_hash(client), 3, 86400)])
                blocked = True
            user = conn.execute('SELECT * FROM users WHERE email=?', (address,)).fetchone()
        if blocked:
            return render('auth.html', joining=False, error='尝试过多，请稍后重试。'), 429
        challenge = verify_turnstile(request.form.get('cf-turnstile-response', ''), client, 'login')
        if challenge is None:
            return render('auth.html', joining=False, error='安全验证暂时不可用，请稍后重试。'), 503
        if not challenge:
            return render('auth.html', joining=False, error='请完成安全验证后重试。'), 403
        password = request.form.get('password', '')
        correct = len(password) <= 128 and check_password_hash(user['password'] if user else DUMMY_PASSWORD, password)
        if not correct or not user or user['banned']:
            return render('auth.html', joining=False, error='邮箱或密码错误，或账号不可用。'), 401
        with store.connection(True) as conn:
            conn.execute('DELETE FROM limits WHERE bucket IN (?,?)', (pair, 'login-account:' + token_hash(address)))
        return set_login(user['id'], redirect(url_for('workspace'), code=303), user['password'])

    @app.route('/register', methods=['GET', 'POST'])
    def register():
        def registration_page(code='', error=None, status=200):
            with store.connection() as conn:
                domains = registration_domains(conn)
            return render('auth.html', joining=True, registration_code=code, error=error, domains=domains), status

        if request.method == 'GET':
            if g.user:
                return redirect(url_for('workspace'))
            code = request.args.get('code', '').strip().upper()
            if not re.fullmatch(r'[0-9A-F]{16}', code):
                code = ''
            with store.connection() as conn:
                current_code, _ = store.registration(conn)
            if not hmac.compare_digest(code, current_code):
                code = ''
            return registration_page(code)
        client = client_address()
        with store.connection(True) as conn:
            blocked = limited(conn, [('register:' + token_hash(client), 8, 900),
                                     ('register-scan:' + token_hash(client), 50, 86400)])
            if request.form.get('website', '').strip():
                limited(conn, [('register-bot:' + token_hash(client), 3, 86400)])
                blocked = True
        if blocked:
            return registration_page(error='注册尝试过多，请稍后重试。', status=429)
        challenge = verify_turnstile(request.form.get('cf-turnstile-response', ''), client, 'register')
        if challenge is None:
            return registration_page(error='安全验证暂时不可用，请稍后重试。', status=503)
        if not challenge:
            return registration_page(error='请完成安全验证后重试。', status=403)
        try:
            address = email_address()
            password = new_password()
            registration_code = re.sub(r'[ -]', '', form_text('registration_code', 128)).upper()
            with store.connection() as conn:
                code, _ = store.registration(conn)
                if not registration_domain_allowed(address, registration_domains(conn)):
                    raise ValueError('该邮箱域名暂未开放注册，请使用支持的邮箱或联系管理员。')
            if not re.fullmatch(r'[0-9A-F]{16}', registration_code) or not hmac.compare_digest(registration_code, code):
                raise ValueError('注册码无效，请向管理员确认')
            hashed = generate_password_hash(password)
            with store.connection(True) as conn:
                if not registration_domain_allowed(address, registration_domains(conn)):
                    raise ValueError('该邮箱域名暂未开放注册，请使用支持的邮箱或联系管理员。')
                if conn.execute('SELECT 1 FROM users WHERE email=?', (address,)).fetchone():
                    raise ValueError('该邮箱已经注册')
                current_code, signup_points = store.registration(conn)
                if not hmac.compare_digest(registration_code, current_code):
                    raise ValueError('注册码已更新，请向管理员获取新码')
                user_id = conn.execute('INSERT INTO users(email,password,role,created) VALUES(?,?,?,?) RETURNING id',
                                       (address, hashed, 'user', now())).fetchone()[0]
                credit(conn, user_id, signup_points, '注册初始积分')
            return set_login(user_id, redirect(url_for('workspace'), code=303))
        except ValueError as exc:
            code = request.form.get('registration_code', '').strip().upper()
            if not re.fullmatch(r'[0-9A-F]{16}', code):
                code = ''
            return registration_page(code, str(exc), 400)

    @app.post('/admin/account/password')
    @require(admin=True)
    def change_own_password():
        try:
            current = request.form.get('current_password', '')
            password = new_password()
            if password != request.form.get('confirm_password'):
                raise ValueError('两次输入的新密码不一致')
            if not 1 <= len(current) <= 128 or not check_password_hash(g.user['password'], current):
                raise ValueError('当前密码不正确')
            if password == current:
                raise ValueError('新密码不能与当前密码相同')
            hashed = generate_password_hash(password)
            with store.connection(True) as conn:
                changed = conn.execute("UPDATE users SET password=? WHERE id=? AND role='admin' AND password=?",
                                       (hashed, g.user['id'], g.user['password'])).rowcount
                if not changed:
                    raise ValueError('账号密码已变更，请重新登录')
                conn.execute('DELETE FROM sessions WHERE user_id=?', (g.user['id'],))
        except ValueError as exc:
            flash(str(exc), 'error')
            return redirect(url_for('admin', tab='users'), code=303)
        session.clear()
        flash('密码已更新，请使用新密码重新登录。')
        response = redirect(url_for('auth'), code=303)
        response.delete_cookie(COOKIE, path=prefix + '/', secure=secure, httponly=True, samesite='Strict')
        return response

    @app.post('/logout')
    def logout():
        if getattr(g, 'token', None):
            with store.connection(True) as conn:
                conn.execute('DELETE FROM sessions WHERE token=?', (g.token,))
        session.clear()
        response = redirect(url_for('auth', out=1), code=303)
        response.delete_cookie(COOKIE, path=prefix + '/', secure=secure, httponly=True, samesite='Strict')
        return response

    def gallery_filters():
        query = request.args.get('q', '').strip()[:150]
        state = request.args.get('status', '')
        if state not in {'queued', 'running', 'done', 'failed'}:
            state = ''
        try:
            page = max(1, min(10000, int(request.args.get('page', '1'))))
        except ValueError:
            page = 1
        return query, state, page

    def gallery_rows(conn, user_id, query, state, page):
        active = conn.execute("SELECT COUNT(*) FROM jobs WHERE user_id=? AND status IN ('queued','running')", (user_id,)).fetchone()[0]
        jobs = conn.execute('''SELECT * FROM jobs WHERE user_id=? AND removed=0
            AND (?='' OR status=?) AND (?='' OR instr(lower(prompt),lower(?))>0 OR instr(lower(model_label),lower(?))>0)
            ORDER BY created DESC,rowid DESC LIMIT ? OFFSET ?''',
                            (user_id, state, state, query, query, query, GALLERY_PAGE_SIZE + 1, (page - 1) * GALLERY_PAGE_SIZE)).fetchall()
        more = len(jobs) > GALLERY_PAGE_SIZE
        jobs = jobs[:GALLERY_PAGE_SIZE]
        revision = hashlib.sha256(repr((more, [tuple(job) for job in jobs])).encode()).hexdigest()
        return dict(jobs=jobs, active=active, more=more, revision=revision, q=query, filter_state=state, page=page)

    @app.get('/jobs/status')
    def gallery_status():
        if not g.user:
            return jsonify(error=translate('登录已失效，请重新登录。')), 401
        with store.connection() as conn:
            conn.execute('BEGIN')
            values = gallery_rows(conn, g.user['id'], *gallery_filters())
            points = conn.execute('SELECT points FROM users WHERE id=?', (g.user['id'],)).fetchone()['points']
        result = dict(active=values['active'], revision=values['revision'], points=points)
        if request.args.get('revision') != values['revision']:
            result['html'] = render_template('_gallery.html', **values)
        return jsonify(result)

    @app.get('/')
    @require()
    def workspace():
        user_id = g.user['id']
        view = request.args.get('view', 'create')
        if view not in {'create', 'examples', 'points'}:
            abort(404)
        if view == 'examples':
            with store.connection() as conn:
                examples = conn.execute('SELECT id,title,mode,image,before_image FROM examples WHERE active=1 ORDER BY id DESC LIMIT 30').fetchall()
            return render('workspace.html', view=view, examples=examples)
        with store.connection() as conn:
            conn.execute('BEGIN')
            gallery = gallery_rows(conn, user_id, *gallery_filters()) if view == 'create' else {}
            default_model = conn.execute("SELECT value FROM settings WHERE key='default_model'").fetchone()
            channels = [dict(id=row['id'], title=row['title'], cost=row['cost'], edit=edit_support(row)[0],
                             vendor=row['vendor'] or '其他渠道', controls=capabilities(row))
                        for row in (store.channel(item) for item in conn.execute(f'SELECT * FROM channels WHERE active=1 ORDER BY {CHANNEL_ORDER}'))]
            example_id = request.args.get('example', type=int) if view == 'create' else None
            selected_example = conn.execute('SELECT prompt FROM examples WHERE active=1 AND id=?', (example_id,)).fetchone() if example_id is not None else None
            day = reward_day().isoformat()
            rewards = conn.execute('''SELECT rewards.*, EXISTS(SELECT 1 FROM claims
                WHERE claims.user_id=? AND claims.reward_id=rewards.id AND claims.period=CASE WHEN rewards.period='daily' THEN ? ELSE 'once' END) claimed
                FROM rewards WHERE active=1 AND (starts_on IS NULL OR starts_on<=?)
                AND (ends_on IS NULL OR ends_on>=?) ORDER BY id''', (user_id, day, day, day)).fetchall()
            ledger_page = request.args.get('ledger_page', 1, type=int) or 1
            ledger_page = max(1, min(100000, ledger_page))
            ledger_page_size = 20
            ledger_count = conn.execute('SELECT COUNT(*) FROM ledger WHERE user_id=?', (user_id,)).fetchone()[0] if view == 'points' else 0
            ledger_pages = max(1, (ledger_count + ledger_page_size - 1) // ledger_page_size)
            ledger_page = min(ledger_page, ledger_pages)
            ledger = conn.execute('SELECT * FROM ledger WHERE user_id=? ORDER BY id DESC LIMIT ? OFFSET ?',
                                  (user_id, ledger_page_size, (ledger_page - 1) * ledger_page_size)).fetchall() if view == 'points' else []
            retention = store.retention(conn)
        prompt = selected_example['prompt'] if selected_example else ''
        selected_model = default_model['value'] if default_model else ''
        return render('workspace.html', view=view, channels=channels, default_model=selected_model,
                      rewards=rewards, ledger=ledger, ledger_page=ledger_page, ledger_pages=ledger_pages,
                      ledger_count=ledger_count, retention=retention,
                      initial_prompt=prompt, quality=QUALITY, backgrounds=BACKGROUNDS, **gallery)

    @app.post('/references')
    @require()
    def upload_reference():
        with store.connection(True) as conn:
            blocked = limited(conn, [(f"references:{g.user['id']}", 30, 600)])
        if blocked:
            return jsonify(error=translate('参考图上传过于频繁，请稍后重试。')), 429
        image = request.files.get('image')
        try:
            content, mime = uploaded_image(image.read(MAX_UPLOAD + 1) if image else b'')
        except ValueError as exc:
            return jsonify(error=translate(exc)), 400
        token = f"{new_id()}.{mime.split('/')[-1]}"
        path = store.asset(f"upload-{g.user['id']}-{token}", True)
        path.write_bytes(content)
        return jsonify(reference=token), 201

    def enqueue(channel_id, prompt, size, source, retain, probe=False, selected=None, count=1,
                upload_token='', reference_job=''):
        user = g.user
        job_id = new_id()
        options = store.asset(job_id + '.json', True)
        ref = staged = None
        try:
            options.write_text(json.dumps({'size': size, 'probe': probe, 'selected': selected or {}}), encoding='utf-8')
            with store.connection(True) as conn:
                source_path = None
                if upload_token:
                    if not re.fullmatch(r'[0-9a-f]{32}\.(png|jpeg|webp)', upload_token):
                        raise ValueError('参考图已失效，请重新选择。')
                    staged = store.asset(f"upload-{user['id']}-{upload_token}", True)
                    source_path = staged
                elif reference_job:
                    previous = conn.execute('''SELECT reference_image FROM jobs WHERE id=? AND user_id=?
                        AND removed=0 AND (expires IS NULL OR expires>?)''', (reference_job, user['id'], now())).fetchone()
                    if not previous or not previous['reference_image']:
                        raise ValueError('参考图已失效，请重新选择。')
                    source_path = store.asset(previous['reference_image'])
                if source_path and not source_path.is_file():
                    raise ValueError('参考图已失效，请重新选择。')
                editing = bool(source or source_path)
                channel = store.channel(conn.execute('SELECT * FROM channels WHERE id=? AND active=1', (channel_id,)).fetchone())
                if not channel or (editing and not probe and not edit_support(channel)[0]):
                    raise ValueError('所选渠道不可用或尚未启用图生图')
                validate_options(channel,size,selected or {},count)
                if not conn.execute('SELECT 1 FROM users WHERE id=? AND banned=0', (user['id'],)).fetchone():
                    raise ValueError('账号不可用')
                active = conn.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running') AND user_id=?",
                                      (user['id'],)).fetchone()[0]
                if active >= USER_JOB_LIMIT:
                    raise ValueError(f'当前已有 {USER_JOB_LIMIT} 项排队或生成中的任务，请稍后提交')
                queued = conn.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0]
                if queued >= 100:
                    raise ValueError('当前任务较多，请稍后再提交')
                cost = 0 if user['role'] == 'admin' else channel['cost'] * count
                credit(conn, user['id'], -cost, f"生图 · {channel['title']}")
                if source_path:
                    ref = store.asset(job_id + '.reference' + source_path.suffix)
                    try:
                        copyfile(source_path, ref)
                    except FileNotFoundError as exc:
                        raise ValueError('参考图已失效，请重新选择。') from exc
                elif source:
                    ref = (store.asset(job_id + '.ref', True) if probe
                           else store.asset(job_id + '.reference.' + source[1].split('/')[-1]))
                    ref.write_bytes(source[0])
                reference_name = ref.name if ref and not probe else None
                created = now()
                expires = created + retain * 86400 if reference_name and retain else None
                conn.execute('''INSERT INTO jobs(id,user_id,channel_id,model_label,mode,prompt,cost,status,created,retain,
                    model_id,protocol,size,options,requested_count,vendor,reference_image,expires)
                    VALUES(?,?,?,?,?,?,?,'queued',?,?,?,?,?,?,?,?,?,?)''',
                             (job_id, user['id'], channel['id'], channel['title'], 'edit' if editing else 'text', prompt, cost,
                              created, retain, channel['model'], channel['protocol'], size, json.dumps(selected or {}), count,
                              channel['vendor'], reference_name, expires))
                if staged:
                    staged.unlink(missing_ok=True)
        except BaseException:
            options.unlink(missing_ok=True)
            if ref:
                ref.unlink(missing_ok=True)
            raise
        worker.wake.set()

    @app.post('/generate')
    @require()
    def submit():
        as_json = request.accept_mimetypes.best == 'application/json'
        try:
            channel_id = whole_number('channel', 1, 2**31 - 1)
            prompt = form_text('prompt', 6000)
            with store.connection(True) as conn:
                rule = matches(conn,prompt)
                moderation_message = apply_rule(conn,rule,g.user) if rule else None
            if moderation_message:
                raise ValueError(moderation_message)
            size = request.form.get('size', 'auto')
            if not re.fullmatch(r'auto|[0-9]{1,4}[x:][0-9]{1,4}|[124]K@[0-9]{1,2}:[0-9]{1,2}', size):
                raise ValueError('请选择有效的尺寸或比例')
            image = request.files.get('image')
            source = None
            if image and image.filename:
                content = image.read(MAX_UPLOAD + 1)
                if len(content) > MAX_UPLOAD:
                    raise ValueError('参考图不能超过 8 MB')
                source = uploaded_image(content)
            with store.connection() as conn:
                retain = store.retention(conn)
            count = whole_number('quantity',1,2) if 'quantity' in request.form else 1
            selected = {name:value for name in ('quality','output_format','background') if (value:=form_text(name,20,False)) and value != 'auto'}
            enqueue(channel_id, prompt, size, source, retain, selected=selected, count=count,
                    upload_token=form_text('reference_upload', 48, False) if not source else '',
                    reference_job=form_text('reference_job', 32, False) if not source else '')
            if as_json:
                return jsonify(message=translate('生图任务已提交。')), 202
            flash('生图任务已提交。')
            return redirect(url_for('workspace', submitted=1), code=303)
        except (ValueError, ProviderError) as exc:
            if as_json:
                return jsonify(error=translate(exc)), 400
            flash(str(exc), 'error')
        return redirect(url_for('workspace'), code=303)

    @app.post('/check-in')
    @require()
    def check_in():
        with store.connection(True) as conn:
            grant_rewards(conn, g.user['id'], 'checkin')
        flash('签到已处理，请查看积分记录。')
        return redirect(url_for('workspace', view='points'), code=303)

    def job_image(job_id):
        with store.connection() as conn:
            return conn.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()

    def send_image(path, expires=None):
        if not path.is_file():
            abort(404)
        preview = request.args.get('variant') == 'preview-v1'
        if preview and request.args.get('v', path.name) != path.name:
            abort(404)
        try:
            response = send_file(thumbnail(path) if preview else path,
                                 mimetype='image/webp' if preview else None, conditional=True)
        except FileNotFoundError:
            abort(404)
        g.image_response = True
        response.vary.add('Cookie')
        max_age = 300 if expires is None else min(300, max(0, expires - now()))
        response.headers['Cache-Control'] = (f'private, max-age={max_age}, must-revalidate' if preview and max_age
                                             else 'private, no-cache')
        return response

    @app.get('/examples/<int:example_id>')
    @require()
    def example_detail(example_id):
        with store.connection() as conn:
            example = conn.execute('SELECT * FROM examples WHERE id=? AND active=1', (example_id,)).fetchone()
        if not example:
            abort(404)
        template = '_example_detail.html' if request.args.get('fragment') == '1' else 'example_detail.html'
        return render(template, example=example, view='examples')

    @app.get('/images/<job_id>')
    @app.get('/images/<job_id>/<int:index>')
    @require()
    def output_image(job_id, index=1):
        job = job_image(job_id)
        column = {1:'image',2:'extra_image'}.get(index)
        if (not column or not job or job['removed'] or not job[column]
                or (job['expires'] is not None and job['expires'] <= now())
                or (job['user_id'] != g.user['id'] and not (can_manage('jobs') or can_manage('billing')))):
            abort(404)
        return send_image(store.asset(job[column], job['temporary']), job['expires'])

    @app.get('/jobs/<job_id>/reference')
    @require()
    def job_reference(job_id):
        job = job_image(job_id)
        if (not job or job['user_id'] != g.user['id'] or job['removed'] or not job['reference_image']
                or (job['expires'] is not None and job['expires'] <= now())):
            abort(404)
        return send_image(store.asset(job['reference_image']), job['expires'])

    @app.get('/examples/<int:example_id>/image')
    @app.get('/examples/<int:example_id>/image/<slot>')
    @require()
    def example_image(example_id, slot='after'):
        column = {'before': 'before_image', 'after': 'image'}.get(slot)
        if not column:
            abort(404)
        with store.connection() as conn:
            record = conn.execute(f'SELECT {column} AS image,active FROM examples WHERE id=?', (example_id,)).fetchone()
        if not record or not record['image'] or (not record['active'] and not can_manage('examples')):
            abort(404)
        return send_image(store.asset(record['image']))

    @app.get('/site/cover')
    def site_cover():
        name = getattr(g, 'site', {}).get('login_cover')
        if not name:
            abort(404)
        return send_image(store.asset(name))

    @app.get('/site/icon')
    def site_icon():
        name = getattr(g, 'site', {}).get('site_icon')
        if not name:
            abort(404)
        return send_image(store.asset(name))

    @app.get('/site/avatar')
    def site_avatar():
        name = getattr(g, 'site', {}).get('site_avatar')
        if not name:
            abort(404)
        return send_image(store.asset(name))

    @app.get('/site/favicon')
    def site_favicon():
        name = getattr(g, 'site', {}).get('site_favicon')
        if not name:
            abort(404)
        return send_image(store.asset(name))

    @app.post('/jobs/<job_id>/delete')
    @require()
    def delete_job(job_id):
        with store.connection(True) as conn:
            job = conn.execute('SELECT * FROM jobs WHERE id=? AND removed=0', (job_id,)).fetchone()
            if job and not can_manage('jobs') and job['user_id'] != g.user['id']:
                job = None
            if not job:
                abort(404)
            if job['status'] == 'running':
                flash('任务正在运行，结束后即可删除。', 'error')
            else:
                if job['status'] == 'queued':
                    failure(conn, job, '用户取消')
                if job['image']:
                    store.asset(job['image'], job['temporary']).unlink(missing_ok=True)
                if job['extra_image']:
                    store.asset(job['extra_image'], job['temporary']).unlink(missing_ok=True)
                if job['reference_image']:
                    store.asset(job['reference_image']).unlink(missing_ok=True)
                    store.asset(job['reference_image'] + THUMBNAIL_SUFFIX).unlink(missing_ok=True)
                conn.execute("""UPDATE jobs SET image=NULL,extra_image=NULL,reference_image=NULL,prompt='',
                    removed=1,error=NULL WHERE id=?""", (job_id,))
                flash('任务内容已删除。')
        if can_manage('jobs'):
            return redirect(url_for('admin', tab='jobs', q=request.form.get('q', '')[:254],
                                    status=request.form.get('status', ''), page=request.form.get('page', '1')), code=303)
        return redirect(url_for('workspace'), code=303)

    @app.get('/admin')
    @require()
    def admin():
        first_tab = next((key for key, _, _ in ADMIN_NAV if can_manage(key)), 'channels')
        requested = request.args.get('tab', first_tab)
        tab = MERGED_TABS.get(requested, requested)
        if tab not in {key for key, _, _ in ADMIN_NAV}:
            abort(404)
        if not can_manage(tab):
            abort(403)
        if tab != requested:
            return redirect(url_for('admin', tab=tab))
        query = request.args.get('q', '').strip()[:254]
        try:
            page = max(1, min(10000, int(request.args.get('page','1'))))
        except ValueError:
            page = 1
        page_size = 20 if tab == 'jobs' else 50
        values = dict(tab=tab, protocols=PROTOCOLS, auth_modes=AUTH, q=query, page=page,
                      page_size=page_size,
                      defaults=DEFAULT_ENDPOINTS, quality=QUALITY)
        status = request.args.get('status', '')
        if status not in {'queued','running','done','failed'}:
            status = ''
        values['status'] = status
        with store.connection() as conn:
            if tab == 'channels':
                values['channels'] = [(row, edit_support(row)) for row in (store.channel(item) for item in conn.execute(f'SELECT * FROM channels ORDER BY {CHANNEL_ORDER}'))]
                preference = conn.execute("SELECT value FROM settings WHERE key='default_model'").fetchone()
                values['default_model'] = preference['value'] if preference else ''
                grouped = {}
                for row, capability in values['channels']:
                    grouped.setdefault(row['vendor'] or '其他渠道', []).append((row, capability))
                values['channel_groups'] = sorted(grouped.items(), key=lambda item: item[0].casefold())
            if tab == 'users':
                rows = conn.execute('SELECT id,email,role,permissions,points,banned,created FROM users WHERE instr(email,?)>0 ORDER BY id DESC LIMIT ? OFFSET ?',
                                    (query, page_size + 1, (page - 1) * page_size)).fetchall()
                values['users'] = rows[:page_size]
                values['has_next'] = len(rows) > page_size
                if request.args.get('uid', '').isdigit():
                    ledger_page = max(1, min(100000, request.args.get('ledger_page', 1, type=int) or 1))
                    target_id = int(request.args['uid'])
                    ledger_count = conn.execute('SELECT COUNT(*) FROM ledger WHERE user_id=?', (target_id,)).fetchone()[0]
                    ledger_pages = max(1, (ledger_count + 19)//20)
                    ledger_page = min(ledger_page, ledger_pages)
                    values['ledger'] = conn.execute('''SELECT l.*, u.email actor_email FROM ledger l LEFT JOIN users u ON l.actor=u.id
                        WHERE l.user_id=? ORDER BY l.id DESC LIMIT 20 OFFSET ?''', (target_id, (ledger_page-1)*20)).fetchall()
                    values.update(ledger_page=ledger_page, ledger_pages=ledger_pages, ledger_count=ledger_count, ledger_uid=target_id)
            if tab == 'jobs':
                condition = '''(?='' OR status=?) AND (?='' OR instr(u.email,?)>0 OR instr(j.model_label,?)>0 OR instr(j.model_id,?)>0)'''
                arguments = (status,status,query,query,query,query)
                total = conn.execute('SELECT COUNT(*) FROM jobs j JOIN users u ON j.user_id=u.id WHERE ' + condition,
                                     arguments).fetchone()[0]
                pages = max(1, -(-total // page_size))
                page = min(page, pages)
                rows = conn.execute('''SELECT j.*,u.email FROM jobs j JOIN users u ON j.user_id=u.id
                    WHERE ''' + condition + '''
                    ORDER BY j.created DESC,j.rowid DESC LIMIT ? OFFSET ?''', arguments + (page_size,(page - 1) * page_size)).fetchall()
                values['jobs'] = rows
                values['has_next'] = page < pages
                values.update(job_total=total, job_pages=pages, page=page)
            if tab == 'billing':
                values.update(summarize(conn,request.args))
                values['websites'] = {row['id']:row['website'] for row in conn.execute('SELECT id,website FROM channels WHERE website<>\'\'')}
            if tab == 'moderation':
                values['rules'] = conn.execute('SELECT * FROM moderation_rules ORDER BY id').fetchall()
                values['events'] = conn.execute('''SELECT e.*,u.email FROM moderation_events e JOIN users u ON u.id=e.user_id
                    ORDER BY e.id DESC LIMIT 50''').fetchall()
            if tab == 'examples':
                values['examples'] = conn.execute('SELECT * FROM examples ORDER BY id DESC').fetchall()
            if tab == 'appearance':
                values['appearance'] = site_settings(conn)
                values['site_name_limit'] = SITE_NAME_LIMIT
            if tab == 'users':
                values['rewards'] = conn.execute('SELECT * FROM rewards ORDER BY id DESC').fetchall()
            if tab == 'users':
                values['registration_code'], values['registration_points'] = store.registration(conn)
                values['registration_domains'] = registration_domains(conn)
                values['registration_url'] = url_for('register', code=values['registration_code'], _external=True)
            if tab == 'jobs':
                values['retention'] = store.retention(conn)
        return render('admin.html', **values)

    @app.post('/admin/channels/models')
    @require(permission='channels')
    def discover_models():
        try:
            target = whole_number('id', 0, 2**31 - 1)
            protocol = form_text('protocol', 20)
            auth = form_text('auth', 24)
            base = form_text('base_url', 1024).rstrip('/')
            key = form_text('api_key', 4096, False)
            path = form_text('endpoint_models', 270, False)
            refresh = request.form.get('refresh_models') == '1'
            reuse = whole_number('reuse_id',0,2**31-1) if request.form.get('reuse_id') else 0
            with store.connection() as conn:
                previous = store.channel(conn.execute('SELECT * FROM channels WHERE id=?', (target or reuse,)).fetchone())
            if previous and not key and previous['base_url'] == base and previous['auth'] == auth:
                key = previous['api_key']
            cache_key = hashlib.sha256(json.dumps([protocol, base, auth, key, path], separators=(',', ':')).encode()).hexdigest()
            with store.connection() as conn:
                cached = conn.execute('SELECT models,fetched FROM model_cache WHERE cache_key=?', (cache_key,)).fetchone()
            if cached and not refresh:
                return jsonify(models=json.loads(cached['models']), cached=True)
            with store.connection(True) as conn:
                blocked = limited(conn, [(f"models:{g.user['id']}", 12, 300)])
            if blocked:
                return jsonify(error=translate('模型列表请求过于频繁，请稍后重试')), 429
            models = list_models(protocol, base, auth, key, path) if path else list_models(protocol, base, auth, key)
            with store.connection(True) as conn:
                conn.execute('''INSERT INTO model_cache(cache_key,models,fetched) VALUES(?,?,?)
                    ON CONFLICT(cache_key) DO UPDATE SET models=excluded.models,fetched=excluded.fetched''',
                    (cache_key, json.dumps(models, ensure_ascii=False), now()))
            return jsonify(models=models, cached=False)
        except (ValueError, ProviderError) as error:
            return jsonify(error=translate(error)), 400

    @app.post('/admin/channels/bulk')
    @require(permission='channels')
    def bulk_channels():
        action = request.form.get('action', '')
        supplied = request.form.getlist('channel_ids')
        if action not in {'enable', 'disable', 'delete'}:
            flash('请选择有效的批量操作。', 'error')
            return redirect(url_for('admin', tab='channels'), code=303)
        if not supplied or len(supplied) > 200 or any(not re.fullmatch(r'[1-9][0-9]{0,9}', value) for value in supplied):
            flash('请选择 1 到 200 个有效模型。', 'error')
            return redirect(url_for('admin', tab='channels'), code=303)
        identifiers = list(dict.fromkeys(int(value) for value in supplied))
        placeholders = ','.join('?' for _ in identifiers)
        with store.connection(True) as conn:
            if action == 'delete':
                changed = conn.execute(f'DELETE FROM channels WHERE id IN ({placeholders})', identifiers).rowcount
                conn.execute(f"DELETE FROM settings WHERE key='default_model' AND CAST(value AS INTEGER) IN ({placeholders})", identifiers)
            else:
                active = int(action == 'enable')
                changed = conn.execute(f'UPDATE channels SET active=? WHERE id IN ({placeholders})',
                                       [active, *identifiers]).rowcount
        flash(f'已处理 {changed} 个模型。')
        return redirect(url_for('admin', tab='channels'), code=303)

    @app.post('/admin/<tab>')
    @require()
    def change(tab):
        if tab not in {'channels', 'users', 'examples', 'rewards', 'registration', 'storage', 'moderation', 'appearance'}:
            abort(404)
        destination = MERGED_TABS.get(tab, tab)
        if not can_manage(destination):
            abort(403)
        action = request.form.get('action', 'save')
        try:
            target = whole_number('id', 0, 2**31 - 1) if 'id' in request.form else 0
            if tab == 'channels' and action == 'probe':
                reference = request.files.get('image')
                if not reference or not reference.filename:
                    raise ValueError('请上传一张图片测试')
                data = reference.read(MAX_UPLOAD + 1)
                if len(data) > MAX_UPLOAD:
                    raise ValueError('参考图不能超过 8 MB')
                enqueue(target, '保留参考图的主要内容，调整整体光线，使画面更明亮。', 'auto', uploaded_image(data), 0, probe=True)
                flash('测试已提交，请在生图任务查看结果。成功后将自动确认图生图能力。')
                return redirect(url_for('admin', tab='jobs'), code=303)
            with store.connection(True) as conn:
                if tab == 'channels':
                    if action == 'display_order':
                        update_display_order(conn)
                    else:
                        update_channel(conn, store, target, action)
                elif tab == 'users':
                    update_user(conn, target, action, g.user['id'])
                elif tab == 'examples':
                    update_example(conn, store, target, action)
                elif tab == 'rewards':
                    update_reward(conn, target, action)
                elif tab == 'moderation':
                    update_moderation(conn,target,action)
                elif tab == 'registration':
                    if action == 'rotate':
                        conn.execute("UPDATE settings SET value=? WHERE key='registration_code'",
                                     (store.secrets.encrypt(new_registration_code()),))
                    elif action == 'save_domains':
                        save_registration_domains(conn)
                    elif action == 'save':
                        conn.execute("UPDATE settings SET value=? WHERE key='registration_points'",
                                     (str(whole_number('points', 0, 100000)),))
                elif tab == 'appearance':
                    update_appearance(conn, store, action)
                elif tab == 'storage':
                    days = whole_number('days', 0, 365)
                    conn.execute("UPDATE settings SET value=? WHERE key='retention'", (str(days),))
                    if request.form.get('apply_existing'):
                        if days:
                            maximum = now() + days * 86400
                            conn.execute('''UPDATE jobs SET expires=CASE WHEN expires IS NULL THEN ? ELSE MIN(expires,?) END
                                WHERE image IS NOT NULL OR reference_image IS NOT NULL''', (maximum, maximum))
                        else:
                            conn.execute('UPDATE jobs SET expires=NULL,temporary=0 WHERE image IS NOT NULL OR reference_image IS NOT NULL')
            if tab == 'users' and action == 'reset_password' and target == g.user['id']:
                session.clear()
                flash('密码已更新，请使用新密码重新登录。')
                response = redirect(url_for('auth'), code=303)
                response.delete_cookie(COOKIE, path=prefix + '/', secure=secure, httponly=True, samesite='Strict')
                return response
            flash('已更换注册码，旧码无法继续注册。' if tab == 'registration' and action == 'rotate' else '已保存。')
        except ValueError as exc:
            flash(str(exc), 'error')
        return redirect(url_for('admin', tab=destination), code=303)

    @app.template_filter('date')
    def format_date(stamp):
        return datetime.fromtimestamp(stamp).strftime('%Y-%m-%d %H:%M') if stamp else '—'

    @app.template_filter('duration_days')
    def format_duration_days(start, end):
        return (date.fromisoformat(end) - date.fromisoformat(start)).days + 1 if start and end else 30

    @app.template_filter('job_error')
    def job_error(message):
        if message and (message.startswith('上游返回 HTTP 451。') or message.startswith('status_code=451')):
            return translate(UPSTREAM_SAFETY_ERROR)
        return translate(message) if message else message

    app.add_template_filter(json.loads,'decode_json')
    app.add_template_filter(money)
    return app


def generate_batch(channel,prompt,source,size,selected,count):
    native = channel['protocol'] == 'images' and channel['batch_mode'] == 'native'
    images, measures = [], []
    for _ in range(1 if native else count):
        usage = {}
        try:
            arguments = {'usage':usage}
            if selected:
                arguments['selected'] = selected
            if native and count > 1:
                arguments['count'] = count
            result = generate(channel,prompt,source,size,**arguments)
        except ProviderError:
            if not images:
                raise
            break
        images.extend(result if isinstance(result,list) else [result])
        measures.append(usage)
    totals = {side:sum(entry[side] for entry in measures)
              for side in ('input','output','cached_input','image_input')
              if all(side in entry for entry in measures)}
    return images,totals,len(measures)


def update_channel(conn, store, target, action):
    if action == 'delete':
        conn.execute('DELETE FROM channels WHERE id=?', (target,))
        conn.execute("DELETE FROM settings WHERE key='default_model' AND value=?", (str(target),))
        return
    current = store.channel(conn.execute('SELECT * FROM channels WHERE id=?', (target,)).fetchone()) if target else None
    title = form_text('title', 90)
    protocol = form_text('protocol', 20)
    base = form_text('base_url', 1024).rstrip('/')
    model = form_text('model', 180)
    key = form_text('api_key', 4096, False)
    auth = form_text('auth', 24)
    edit = form_text('edit', 10)
    if protocol not in DEFAULT_ENDPOINTS:
        raise ValueError('请选择有效的接口协议')
    paths = {name:endpoint_path(value) for name in DEFAULT_ENDPOINTS[protocol]
             if (value:=form_text('endpoint_'+name,270,False))}
    reuse = whole_number('reuse_id',0,2**31-1) if request.form.get('reuse_id') else 0
    connection = current or (store.channel(conn.execute('SELECT * FROM channels WHERE id=?', (reuse,)).fetchone()) if reuse else None)
    if connection and not key:
        if connection['base_url'] != base or connection['auth'] != auth:
            raise ValueError('变更 API 地址或鉴权方式时，请重新输入密钥')
        key = connection['api_key']
    try:
        options = json.loads(request.form.get('params', '') or '{}', parse_constant=lambda _: None)
    except (ValueError, RecursionError):
        raise ValueError('请求参数不是有效的 JSON')
    validate_channel(protocol, base, key, auth, model, edit, options, paths)
    try:
        profile = validate_capabilities(json.loads(form_text('capabilities',3500,False) or '{}'))
    except (json.JSONDecodeError,RecursionError):
        raise ValueError('模型能力必须使用 JSON 对象') from None
    if protocol == 'gemini' and any(profile.get(name) for name in ('qualities','formats','backgrounds','custom_size')):
        raise ValueError('Gemini 生图端点使用比例和分辨率。第三方额外参数可以通过自定义 JSON 映射')
    vendor = form_text('vendor',90,False)
    website = form_text('website',1024,False)
    if website:
        https_url(website)
    billing = request.form.get('billing', 'none')
    currency = request.form.get('currency', 'USD')
    dimension = request.form.get('dimensions', '')
    presets = {'images':{'classic','extended'}, 'responses':{'classic','extended'}, 'gemini':{'gemini'},
               'custom':set(SIZE_PRESETS)}[protocol]
    batch = request.form.get('batch_mode','separate')
    if (billing not in {'none','image','tokens','call'} or currency not in CURRENCIES or (dimension and dimension not in presets)
            or batch not in {'separate','native'} or (batch=='native' and protocol!='images')):
        raise ValueError('请核对计价方式、币种和尺寸配置')
    rates = tuple(rate(form_text(field, 28, False)) for field in ('image_rate','input_rate','output_rate','call_rate'))
    resolution_rates = {}
    for tier in ('1K','2K','4K'):
        value = form_text('resolution_rate_'+tier, 28, False)
        if value:
            resolution_rates[tier] = rate(value)
    cached_rate_text = form_text('cached_input_rate', 28, False)
    image_input_rate_text = form_text('image_input_rate', 28, False)
    cached_rate = rate(cached_rate_text) if cached_rate_text else None
    image_input_rate = rate(image_input_rate_text) if image_input_rate_text else None
    encrypted_key = store.encrypt_channel_key(key)
    values = (title, protocol, base, encrypted_key, auth, model, whole_number('cost', 0, 100000), edit, json.dumps(options),
              int(request.form.get('active') == '1'))
    if current:
        old = tuple(current[name] for name in ('protocol','base_url','api_key','auth','model','params'))
        recent = (values[1], values[2], key, values[4], values[5], values[8])
        capability = current['capability'] if old == recent and json.loads(current['endpoints']) == paths else ''
        conn.execute('''UPDATE channels SET title=?,protocol=?,base_url=?,api_key=?,auth=?,model=?,cost=?,edit=?,params=?,active=?,capability=?
                        WHERE id=?''', (*values, capability, target))
    else:
        target = conn.execute('INSERT INTO channels(title,protocol,base_url,api_key,auth,model,cost,edit,params,active) VALUES(?,?,?,?,?,?,?,?,?,?)', values).lastrowid
    conn.execute('''UPDATE channels SET billing=?,currency=?,image_rate=?,input_rate=?,output_rate=?,call_rate=?,
        dimensions=?,vendor=?,website=?,capabilities=?,endpoints=?,batch_mode=?,resolution_rates=?,
        cached_input_rate=?,image_input_rate=? WHERE id=?''',
                 (billing,currency,*rates,dimension,vendor,website,json.dumps(profile),json.dumps(paths),batch,
                  json.dumps(resolution_rates),cached_rate,image_input_rate,target))
    try:
        bulk_models = json.loads(request.form.get('bulk_models') or '[]')
    except (json.JSONDecodeError, RecursionError):
        raise ValueError('批量模型列表格式无效') from None
    if not isinstance(bulk_models, list) or len(bulk_models) > 100 or any(not isinstance(item, str) or not item or len(item) > 180 for item in bulk_models):
        raise ValueError('批量模型列表无效')
    source = store.channel(conn.execute('SELECT * FROM channels WHERE id=?', (target,)).fetchone())
    for model_id in dict.fromkeys(bulk_models):
        if model_id == model:
            continue
        validate_channel(protocol, base, key, auth, model_id, edit, options, paths)
        duplicate = dict(source)
        suffix = f" · {model_id}"
        duplicate['title'] = title[:max(1, 90 - len(suffix))] + suffix
        duplicate['model'] = model_id
        duplicate['capability'] = ''
        duplicate['api_key'] = encrypted_key
        conn.execute('''INSERT INTO channels(title,protocol,base_url,api_key,auth,model,cost,edit,params,active,capability,
            billing,currency,image_rate,input_rate,output_rate,dimensions,vendor,website,capabilities,endpoints,call_rate,batch_mode,
            resolution_rates,cached_input_rate,image_input_rate)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            tuple(duplicate[name] for name in ('title','protocol','base_url','api_key','auth','model','cost','edit','params','active','capability',
                'billing','currency','image_rate','input_rate','output_rate','dimensions','vendor','website','capabilities','endpoints',
                'call_rate','batch_mode','resolution_rates','cached_input_rate','image_input_rate')))
    if request.form.get('sync_connection') and vendor:
        conn.execute('UPDATE channels SET base_url=?,api_key=?,auth=? WHERE vendor=? AND id<>?',
                     (base, encrypted_key, auth, vendor, target))


def update_display_order(conn):
    channels = {row['id']: row['active'] for row in conn.execute('SELECT id,active FROM channels')}
    default = whole_number('default_model', 0, 2**31 - 1)
    if default and not channels.get(default):
        raise ValueError('请选择已启用的默认模型')
    for identifier in channels:
        field = f'rank_{identifier}'
        if field in request.form:
            order = whole_number(field, 0, 99999)
            conn.execute('UPDATE channels SET sort_order=? WHERE id=?', (order, identifier))
    conn.execute("INSERT OR REPLACE INTO settings VALUES ('default_model', ?)", (str(default),))


def update_appearance(conn, store, action):
    current = site_settings(conn)
    if action == 'reset':
        if request.form.get('target') not in {'cover', 'icon', 'avatar', 'favicon'}:
            raise ValueError('无效操作')
        key = {'cover': 'login_cover', 'icon': 'site_icon', 'avatar': 'site_avatar',
               'favicon': 'site_favicon'}[request.form.get('target')]
        if not current[key]:
            raise ValueError('当前没有可恢复的图片')
        store.asset(current[key]).unlink(missing_ok=True)
        store.asset(current[key] + THUMBNAIL_SUFFIX).unlink(missing_ok=True)
        save_setting(conn, key, '')
        return
    if action != 'save':
        raise ValueError('无效操作')
    name = request.form.get('site_name', '').strip()
    if name and len(name) > SITE_NAME_LIMIT:
        raise ValueError(f'网站名称最多 {SITE_NAME_LIMIT} 个字')
    if name:
        save_setting(conn, 'site_name', name)
    for field, key in (('cover', 'login_cover'), ('icon', 'site_icon'), ('avatar', 'site_avatar'),
                      ('favicon', 'site_favicon')):
        upload = request.files.get(field)
        if not upload or not upload.filename:
            continue
        raw = upload.read(MAX_UPLOAD + 1)
        if len(raw) > MAX_UPLOAD:
            raise ValueError('每张图片不能超过 8 MB')
        data, mime = uploaded_image(raw)
        stored = f"{new_id()}.{mime.split('/')[-1]}"
        try:
            with store.asset(stored).open('xb') as output:
                output.write(data)
        except BaseException:
            store.asset(stored).unlink(missing_ok=True)
            raise
        if current[key]:
            store.asset(current[key]).unlink(missing_ok=True)
            store.asset(current[key] + THUMBNAIL_SUFFIX).unlink(missing_ok=True)
        save_setting(conn, key, stored)


def update_user(conn, target, action, actor):
    user = conn.execute('SELECT id,role,banned FROM users WHERE id=?', (target,)).fetchone()
    if not user:
        raise ValueError('账号不存在')
    if action in {'ban', 'unban'}:
        if user['role'] == 'admin':
            raise ValueError('此页面只能封禁普通用户')
        if action == 'ban':
            suspend(conn,target)
        else:
            conn.execute('UPDATE users SET banned=0 WHERE id=?',(target,))
    elif action == 'credit':
        credit(conn, target, whole_number('amount', -1000000, 1000000), form_text('reason', 160), actor)
    elif action == 'reset_password':
        if user['role'] == 'admin':
            acting_admin = conn.execute("SELECT password FROM users WHERE id=? AND role='admin'", (actor,)).fetchone()
            current = request.form.get('current_password', '')
            if not acting_admin or not 1 <= len(current) <= 128 or not check_password_hash(acting_admin['password'], current):
                raise ValueError('当前管理员密码不正确')
        password = new_password()
        if password != request.form.get('confirm_password'):
            raise ValueError('两次输入的密码不一致')
        conn.execute('UPDATE users SET password=? WHERE id=?', (generate_password_hash(password), target))
        conn.execute('DELETE FROM sessions WHERE user_id=?', (target,))
    elif action == 'permissions':
        if user['role'] != 'user':
            raise ValueError('管理员拥有完整权限，无需单独授权')
        selected = set(request.form.getlist('permissions'))
        if not selected <= DELEGABLE_TABS:
            raise ValueError('只能授予指定后台功能的权限，不能授予用户管理权限')
        conn.execute('UPDATE users SET permissions=? WHERE id=?', (json.dumps(sorted(selected)), target))
    else:
        raise ValueError('无效操作')


def update_example(conn, store, target, action):
    current = conn.execute('SELECT * FROM examples WHERE id=?', (target,)).fetchone() if target else None
    if target and not current:
        raise ValueError('示例不存在，请刷新页面后重试')
    if action == 'delete':
        conn.execute('DELETE FROM examples WHERE id=?', (target,))
        return
    title, prompt = form_text('title', 90), form_text('prompt', 6000)
    mode = request.form.get('mode', 'text')
    if mode not in {'text', 'edit'}:
        raise ValueError('请选择示例类型')
    assets, pending = {}, {}
    for column in ('image', 'before_image'):
        selected = current[column] if current and not request.form.get('remove_' + column) else None
        if mode == 'text' and column == 'before_image':
            assets[column] = None
            continue
        upload = request.files.get(column)
        if upload and upload.filename:
            raw = upload.read(MAX_UPLOAD + 1)
            if len(raw) > MAX_UPLOAD:
                raise ValueError('每张示例图不能超过 8 MB')
            data, mime = uploaded_image(raw)
            selected = f"{new_id()}.{mime.split('/')[-1]}"
            pending[selected] = data
        assets[column] = selected
    created = []
    try:
        for name, data in pending.items():
            with store.asset(name).open('xb') as output:
                created.append(name)
                output.write(data)
    except BaseException:
        for name in created:
            store.asset(name).unlink(missing_ok=True)
        raise
    values = (title, prompt, assets['image'], assets['before_image'], mode, int(request.form.get('active') == '1'))
    if current:
        conn.execute('UPDATE examples SET title=?,prompt=?,image=?,before_image=?,mode=?,active=? WHERE id=?', (*values, target))
    else:
        conn.execute('INSERT INTO examples(title,prompt,image,before_image,mode,active) VALUES(?,?,?,?,?,?)', values)


def update_reward(conn, target, action):
    if action == 'delete':
        conn.execute('DELETE FROM claims WHERE reward_id=?', (target,))
        conn.execute('DELETE FROM rewards WHERE id=?', (target,))
        return
    trigger, period = form_text('trigger', 12), form_text('period', 8)
    if trigger not in {'checkin','generate'} or period not in {'once','daily','every'}:
        raise ValueError('任务类型无效')
    if period == 'every' and trigger != 'generate':
        raise ValueError('每次触发只适用于成功生图，签到请选择每天一次或共一次')
    current = conn.execute('SELECT * FROM rewards WHERE id=?', (target,)).fetchone() if target else None
    starts, ends = reward_dates(current)
    values = (form_text('title', 90), trigger, period, whole_number('points', 1, 100000),
              int(request.form.get('active') == '1'), starts, ends)
    if target:
        conn.execute('UPDATE rewards SET title=?,trigger=?,period=?,points=?,active=?,starts_on=?,ends_on=? WHERE id=?', (*values, target))
    else:
        conn.execute('INSERT INTO rewards(title,trigger,period,points,active,starts_on,ends_on) VALUES(?,?,?,?,?,?,?)', values)


def reward_dates(current=None):
    schedule = request.form.get('schedule')
    if schedule is None:
        return (current['starts_on'], current['ends_on']) if current else (None, None)
    if schedule == 'unlimited':
        return None, None
    if schedule not in {'days', 'month', 'next_month', 'range'}:
        raise ValueError('请选择有效的活动时间')
    try:
        start = date.fromisoformat(form_text('starts_on', 10, False)) if request.form.get('starts_on') else reward_day()
        if schedule == 'days':
            end = start + timedelta(days=whole_number('duration_days', 1, 3650) - 1)
        elif schedule in {'month', 'next_month'}:
            base = reward_day()
            month_index = base.year * 12 + base.month + (1 if schedule == 'next_month' else 0)
            year, month = divmod(month_index, 12)
            start = base
            end = date(year, month + 1, 1) - timedelta(days=1)
        else:
            if not request.form.get('starts_on'):
                raise ValueError('请填写开始日期')
            end = date.fromisoformat(form_text('ends_on', 10))
    except (ValueError, OverflowError) as exc:
        raise ValueError('请检查活动日期和持续天数，开始和结束日期都需要有效') from exc
    if end < start:
        raise ValueError('结束日期不能早于开始日期')
    return start.isoformat(), end.isoformat()


def update_moderation(conn,target,action):
    if action == 'delete':
        conn.execute('DELETE FROM moderation_rules WHERE id=?',(target,))
        return
    if action == 'penalties':
        selected = request.form.getlist('rule_ids')
        if not selected or len(selected) > 200 or any(not re.fullmatch(r'[1-9][0-9]{0,9}', value) for value in selected):
            raise ValueError('请选择需要绑定扣分的审核规则')
        delta = whole_number('points_delta', -100000, 0)
        conn.executemany('UPDATE moderation_rules SET penalty=? WHERE id=?', [(-delta, int(key)) for key in set(selected)])
        return
    title = form_text('title',100)
    terms = [line.strip() for line in form_text('terms',4000).splitlines() if line.strip()]
    policy = request.form.get('policy')
    current = conn.execute('SELECT penalty FROM moderation_rules WHERE id=?', (target,)).fetchone() if target else None
    penalty = -whole_number('points_delta', -100000, 0) if 'points_delta' in request.form else (current['penalty'] if current else 0)
    if not terms or len(terms)>70 or any(not 2<=len(normalized(term))<=120 for term in terms) or policy not in {'block','ban'}:
        raise ValueError('请填写有效的规则和关键词，每行一个')
    values = (title,'\n'.join(terms),policy,int(request.form.get('active')=='1'),penalty)
    if target:
        conn.execute('UPDATE moderation_rules SET title=?,terms=?,action=?,active=?,penalty=? WHERE id=?',(*values,target))
    else:
        conn.execute('INSERT INTO moderation_rules(title,terms,action,active,penalty) VALUES(?,?,?,?,?)',values)
