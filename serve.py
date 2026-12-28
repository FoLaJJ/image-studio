"""Run, or manage the first administrator for, the local image studio."""
import argparse
import getpass
import os
from pathlib import Path
import secrets

from waitress import serve
from werkzeug.security import generate_password_hash

from core.app import DEFAULT_DATA, EMAIL, create_app
from core.secrets import SecretBox
from core.storage import Store, now, token_hash


def protect_config_secrets(env_file, key_file):
    path = Path(env_file)
    box = SecretBox(Path(key_file))
    lines = path.read_text(encoding='utf-8').splitlines()
    protected = {'STUDIO_SECRET', 'STUDIO_TURNSTILE_SECRET_KEY'}
    output = []
    changed = False
    for line in lines:
        name, separator, value = line.partition('=')
        if separator and name in protected:
            output.append(name + '_ENC=' + box.encrypt(value.strip().strip('"').strip("'")))
            changed = True
        elif separator and name.endswith('_ENC'):
            output.append(line)
        elif separator and name in {item + '_ENC' for item in protected}:
            output.append(line)
        else:
            output.append(line)
    if changed:
        temporary = path.with_name(path.name + '.next')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as target:
            target.write('\n'.join(output) + '\n')
            target.flush()
            os.fsync(target.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    return changed


def initialize_admin(store, email='admin@studio.local'):
    """Initialize only an empty installation; upgrades never change existing accounts."""
    if not EMAIL.fullmatch(email) or len(email) > 254:
        raise ValueError('Invalid administrator email')
    with store.connection(True) as conn:
        if conn.execute("SELECT 1 FROM users WHERE role='admin'").fetchone():
            return None
        if conn.execute('SELECT 1 FROM users WHERE email=?', (email,)).fetchone():
            raise ValueError('The address belongs to an existing ordinary user')
        password = secrets.token_urlsafe(24)
        conn.execute("INSERT INTO users(email,password,role,created) VALUES(?,?,'admin',?)",
                     (email, generate_password_hash(password), now()))
    return email, password


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['serve', 'admin', 'init', 'unban-ip', 'protect-secrets'])
    parser.add_argument('--email')
    parser.add_argument('--ip')
    parser.add_argument('--env-file')
    parser.add_argument('--key-file')
    parser.add_argument('--reveal-password', action='store_true', help='Display the generated one-time password when initializing')
    parser.add_argument('--port', type=int, default=8091)
    parser.add_argument('--prefix', default='/studio')
    parser.add_argument('--http', action='store_true', help='Allow a loopback-only browser without HTTPS')
    args = parser.parse_args()
    if args.action == 'protect-secrets':
        if not args.env_file or not args.key_file:
            parser.error('protect-secrets requires --env-file and --key-file')
        if hasattr(os, 'geteuid') and os.geteuid() != 0:
            parser.error('Run protect-secrets with sudo')
        protect_config_secrets(args.env_file, args.key_file)
        print('Sensitive environment values protected.')
    elif args.action == 'unban-ip':
        if not args.ip or len(args.ip) > 64:
            parser.error('unban-ip requires a valid --ip value')
        if hasattr(os, 'geteuid') and os.geteuid() != 0:
            parser.error('Run unban-ip with sudo')
        data = Path(os.environ.get('STUDIO_DATA', DEFAULT_DATA))
        store = Store(data, Path(os.environ.get('STUDIO_TEMP', data / 'runtime')))
        digest = token_hash(args.ip)
        with store.connection(True) as conn:
            removed = conn.execute('DELETE FROM limits WHERE bucket IN (?,?)',
                                   ('scan-ip:' + digest, 'ua-ban:' + digest)).rowcount
        print('IP ban removed.' if removed else 'No matching IP ban was found.')
    elif args.action == 'init':
        data = Path(os.environ.get('STUDIO_DATA', DEFAULT_DATA))
        store = Store(data, Path(os.environ.get('STUDIO_TEMP', data / 'runtime')))
        result = initialize_admin(store, (args.email or 'admin@studio.local').strip().casefold())
        if result:
            print('Administrator email: ' + result[0])
            if args.reveal_password:
                print('Initial password: ' + result[1])
                print('Save this password now. It is random, displayed once, and never stored in plain text.')
            else:
                secret_file = Path(os.environ.get('STUDIO_INITIAL_CREDENTIALS', '/var/lib/image-studio/initial-admin.txt'))
                if not secret_file.is_absolute():
                    parser.error('STUDIO_INITIAL_CREDENTIALS must be an absolute private path')
                secret_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                fd = os.open(secret_file, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600)
                with os.fdopen(fd, 'w', encoding='utf-8') as output:
                    output.write('Administrator email: ' + result[0] + '\nInitial password: ' + result[1] + '\n')
                print('Administrator credentials were generated once and saved to ' + str(secret_file) + ' (mode 0600).')
        else:
            print('Existing administrator preserved. No passwords were changed.')
    elif args.action == 'admin':
        email = (args.email or input('管理员邮箱: ')).strip().casefold()
        if not EMAIL.fullmatch(email) or len(email) > 254:
            parser.error('Invalid administrator email')
        password = getpass.getpass('管理员密码: ')
        if not 12 <= len(password) <= 128 or password != getpass.getpass('确认密码: '):
            parser.error('Passwords must match and use 12 to 128 characters')
        data = Path(os.environ.get('STUDIO_DATA', DEFAULT_DATA))
        store = Store(data, Path(os.environ.get('STUDIO_TEMP', data / 'runtime')))
        with store.connection(True) as conn:
            existing = conn.execute('SELECT id,role FROM users WHERE email=?', (email,)).fetchone()
            password_hash = generate_password_hash(password)
            if existing and existing['role'] != 'admin':
                parser.error('The address belongs to an existing ordinary user')
            if existing:
                conn.execute('UPDATE users SET password=? WHERE id=?', (password_hash, existing['id']))
                conn.execute('DELETE FROM sessions WHERE user_id=?', (existing['id'],))
            else:
                conn.execute("INSERT INTO users(email,password,role,created) VALUES(?,?,'admin',?)", (email, password_hash, now()))
        print('Administrator account saved.')
    else:
        app = create_app(prefix=args.prefix, secure=not args.http, start_worker=True)
        serve(app, host='127.0.0.1', port=args.port, threads=6, max_request_body_size=17 * 1024 * 1024,
              clear_untrusted_proxy_headers=False, expose_tracebacks=False)


if __name__ == '__main__':
    os.umask(0o077)
    main()
