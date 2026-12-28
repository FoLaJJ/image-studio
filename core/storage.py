"""Local data and atomic account, job and points changes."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import secrets
import sqlite3
import time

from .thumbnails import THUMBNAIL_SUFFIX
from .secrets import SecretBox

ROOT = Path(__file__).resolve().parent
POINTS_TIMEZONE = timezone(timedelta(hours=8))
# Uploaded site artwork lives beside the job images, so cleanup has to keep it too.
SITE_ASSET_KEYS = ('login_cover', 'site_icon', 'site_avatar', 'site_favicon')


def reward_day():
    return datetime.now(POINTS_TIMEZONE).date()


def now():
    return int(time.time())


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def new_registration_code():
    return secrets.token_hex(8).upper()


class Store:
    def __init__(self, path, temporary):
        self.path = Path(path)
        self.temporary = Path(temporary)
        self.images = self.path / 'images'
        key_file = Path(os.environ.get('STUDIO_CHANNEL_KEY_FILE', self.path / 'channel-secrets.key'))
        self.secrets = SecretBox(key_file)
        for directory in (self.path, self.temporary, self.images):
            directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        with self.connection() as conn:
            conn.executescript((ROOT / 'schema.sql').read_text(encoding='utf-8'))
        secrets_migrated = False
        with self.connection(True) as conn:
            if conn.execute("INSERT OR IGNORE INTO settings VALUES ('moderation_seeded','1')").rowcount:
                conn.executemany("INSERT INTO moderation_rules(title,terms,action,active) VALUES(?,?,'block',1)", (
                    ('露骨色情', '露骨色情\n色情性交\nexplicit pornography\nhardcore pornography'),
                    ('未成年人性剥削', '儿童色情\n幼女色情\n未成年人色情\nchild pornography\nchild sexual abuse material'),
                    ('虐待与极端暴力', '真实虐杀视频\n虐待儿童图像\n真实处决照片'),
                ))
            if not conn.execute("SELECT 1 FROM settings WHERE key='registration_code'").fetchone():
                conn.execute("INSERT INTO settings VALUES ('registration_code', ?)", (new_registration_code(),))
            conn.execute("INSERT OR IGNORE INTO settings VALUES ('registration_points', '20')")
            migrations = {
                'users': {'permissions': "TEXT NOT NULL DEFAULT '[]'"},
                'rewards': {'starts_on': 'TEXT', 'ends_on': 'TEXT'},
                'moderation_rules': {'penalty': 'INTEGER NOT NULL DEFAULT 0'},
                'moderation_events': {'penalty': 'INTEGER NOT NULL DEFAULT 0'},
                'jobs': {'model_id': "TEXT NOT NULL DEFAULT ''", 'protocol': "TEXT NOT NULL DEFAULT ''",
                         'size': "TEXT NOT NULL DEFAULT 'auto'", 'expense': 'INTEGER',
                         'currency': 'TEXT', 'input_tokens': 'INTEGER', 'output_tokens': 'INTEGER',
                         'cached_input_tokens': 'INTEGER', 'image_input_tokens': 'INTEGER',
                         'extra_image': 'TEXT', 'reference_image': 'TEXT',
                         'image_count': 'INTEGER NOT NULL DEFAULT 0', 'calls': 'INTEGER NOT NULL DEFAULT 0',
                         'requested_count': 'INTEGER NOT NULL DEFAULT 1', 'options': "TEXT NOT NULL DEFAULT '{}'", 'vendor': "TEXT NOT NULL DEFAULT ''"},
                'channels': {'billing': "TEXT NOT NULL DEFAULT 'none'", 'currency': "TEXT NOT NULL DEFAULT 'USD'",
                             'image_rate': 'INTEGER NOT NULL DEFAULT 0', 'input_rate': 'INTEGER NOT NULL DEFAULT 0',
                             'output_rate': 'INTEGER NOT NULL DEFAULT 0', 'dimensions': "TEXT NOT NULL DEFAULT ''",
                             'resolution_rates': "TEXT NOT NULL DEFAULT '{}'", 'cached_input_rate': 'INTEGER',
                             'image_input_rate': 'INTEGER',
                             'vendor': "TEXT NOT NULL DEFAULT ''", 'website': "TEXT NOT NULL DEFAULT ''",
                             'capabilities': "TEXT NOT NULL DEFAULT '{}'", 'endpoints': "TEXT NOT NULL DEFAULT '{}'",
                             'sort_order': 'INTEGER NOT NULL DEFAULT 0',
                             'call_rate': 'INTEGER NOT NULL DEFAULT 0', 'batch_mode': "TEXT NOT NULL DEFAULT 'separate'"},
                'examples': {'before_image': 'TEXT', 'mode': "TEXT NOT NULL DEFAULT 'text'"},
            }
            for table, additions in migrations.items():
                columns = {row['name'] for row in conn.execute(f'PRAGMA table_info({table})')}
                for name, definition in additions.items():
                    if name not in columns:
                        conn.execute(f'ALTER TABLE {table} ADD COLUMN {name} {definition}')
                if table == 'jobs' and 'image_count' not in columns:
                    conn.execute("UPDATE jobs SET image_count=1,calls=1 WHERE status='done'")
                if table == 'channels' and 'endpoints' not in columns:
                    conn.execute('''UPDATE channels SET endpoints=CASE protocol
                        WHEN 'images' THEN '{"generate":"/images/generations","edit":"/images/edits","models":"/models"}'
                        WHEN 'gemini' THEN '{"generate":"/models/{model}:generateContent","edit":"/models/{model}:generateContent","models":"/models"}'
                        WHEN 'responses' THEN '{"generate":"/responses","edit":"/responses","models":"/models"}'
                        ELSE '{}' END''')
            for row in conn.execute('SELECT id,api_key FROM channels').fetchall():
                encrypted = self.secrets.encrypt(row['api_key'])
                if encrypted != row['api_key']:
                    conn.execute('UPDATE channels SET api_key=? WHERE id=?', (encrypted, row['id']))
                    secrets_migrated = True
            code = conn.execute("SELECT value FROM settings WHERE key='registration_code'").fetchone()
            encrypted_code = self.secrets.encrypt(code['value'])
            if encrypted_code != code['value']:
                conn.execute("UPDATE settings SET value=? WHERE key='registration_code'", (encrypted_code,))
                secrets_migrated = True
        if secrets_migrated:
            conn = sqlite3.connect(self.path / 'studio.sqlite3', timeout=30)
            try:
                conn.execute('PRAGMA secure_delete=ON')
                conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                conn.execute('VACUUM')
                conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            finally:
                conn.close()

    @contextmanager
    def connection(self, write=False):
        conn = sqlite3.connect(self.path / 'studio.sqlite3', timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        try:
            if write:
                conn.execute('BEGIN IMMEDIATE')
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def asset(self, name, temporary=False):
        if not name or Path(name).name != name or '\\' in name or name in {'.', '..'}:
            raise ValueError('无效的图片标识')
        return (self.temporary if temporary else self.images) / name

    def channel(self, row):
        if row is None:
            return None
        values = dict(row)
        values['api_key'] = self.secrets.decrypt(values['api_key'])
        return values

    def encrypt_channel_key(self, value):
        return self.secrets.encrypt(value)

    def cleanup(self):
        stamp = now()
        with self.connection(True) as conn:
            records = conn.execute("""SELECT id,image,extra_image,reference_image,temporary FROM jobs
                WHERE (image IS NOT NULL OR reference_image IS NOT NULL) AND expires<=?
                AND status NOT IN ('queued','running')""", (stamp,)).fetchall()
            for row in records:
                if row['image']:
                    self.asset(row['image'], row['temporary']).unlink(missing_ok=True)
                if row['extra_image']:
                    self.asset(row['extra_image'],row['temporary']).unlink(missing_ok=True)
                if row['reference_image']:
                    self.asset(row['reference_image']).unlink(missing_ok=True)
                conn.execute('UPDATE jobs SET image=NULL,extra_image=NULL,reference_image=NULL WHERE id=?', (row['id'],))
            conn.execute('DELETE FROM sessions WHERE expires<=?', (stamp,))
            conn.execute('DELETE FROM limits WHERE blocked<=? AND started<?', (stamp, stamp - 600))
            # Remove files left by an interrupted transaction. The grace period covers in-flight staging.
            kept = {row[0] for row in conn.execute('''SELECT image FROM jobs UNION SELECT extra_image FROM jobs
                UNION SELECT reference_image FROM jobs UNION SELECT image FROM examples UNION SELECT before_image FROM examples''')}
            marks = ','.join('?' for _ in SITE_ASSET_KEYS)
            kept |= {row[0] for row in conn.execute(f'SELECT value FROM settings WHERE key IN ({marks})', SITE_ASSET_KEYS) if row[0]}
            pending = {row[0] for row in conn.execute("SELECT id FROM jobs WHERE status IN ('queued','running')")}
        for folder in (self.images, self.temporary):
            for file in folder.iterdir():
                if not file.is_file() or file.name.removesuffix(THUMBNAIL_SUFFIX) in kept:
                    continue
                try:
                    if file.name.partition('.')[0] not in pending and file.stat().st_mtime < stamp - 1800:
                        file.unlink(missing_ok=True)
                except FileNotFoundError:
                    pass

    def retention(self, conn):
        return int(conn.execute("SELECT value FROM settings WHERE key='retention'").fetchone()[0])

    def registration(self, conn):
        config = dict(conn.execute("SELECT key,value FROM settings WHERE key IN ('registration_code','registration_points')").fetchall())
        return self.secrets.decrypt(config['registration_code']), int(config['registration_points'])


def credit(conn, user, amount, reason, actor=None):
    if not amount:
        return
    row = conn.execute(
        'UPDATE users SET points=points+? WHERE id=? AND points+?>=0 RETURNING points',
        (amount, user, amount),
    ).fetchone()
    if not row:
        raise ValueError('积分不足')
    conn.execute(
        'INSERT INTO ledger(user_id,amount,balance,reason,actor,created) VALUES(?,?,?,?,?,?)',
        (user, amount, row['points'], reason, actor, now()),
    )


def grant_rewards(conn, user_id, trigger, event_id=None):
    day = reward_day().isoformat()
    for rule in conn.execute('''SELECT * FROM rewards WHERE trigger=? AND active=1
        AND (starts_on IS NULL OR starts_on<=?) AND (ends_on IS NULL OR ends_on>=?)''', (trigger, day, day)):
        if rule['period'] == 'every':
            if trigger != 'generate' or not event_id:
                continue
            period = 'job:' + event_id
        else:
            period = day if rule['period'] == 'daily' else 'once'
        added = conn.execute('INSERT OR IGNORE INTO claims VALUES(?,?,?)', (user_id, rule['id'], period)).rowcount
        if added:
            credit(conn, user_id, rule['points'], rule['title'])


def new_id():
    return secrets.token_hex(16)


def failure(conn, job, message):
    changed = conn.execute(
        "UPDATE jobs SET status='failed',finished=?,error=? WHERE id=? AND status IN ('queued','running')",
        (now(), message, job['id']),
    ).rowcount
    if changed:
        credit(conn, job['user_id'], job['cost'], f"任务退款 · {job['id'][:8]}")
