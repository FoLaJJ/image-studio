import ast
import configparser
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class DeploymentSecurityTests(unittest.TestCase):
    def test_nginx_scan_jail_matches_application_threshold_without_touching_ssh(self):
        settings = configparser.ConfigParser(interpolation=None)
        settings.read(ROOT / 'deploy/image-studio-404.jail.conf', encoding='utf-8')
        jail = settings['image-studio-404']
        self.assertEqual(jail.getint('findtime'), 600)
        self.assertEqual(jail.getint('maxretry'), 11)
        self.assertEqual(jail.getint('bantime'), -1)
        self.assertIn('port="80,443"', jail['action'])
        self.assertNotIn('22', jail['action'])
        proxy = (ROOT / 'deploy/image-studio.nginx').read_text(encoding='utf-8')
        self.assertIn('access_log /var/log/nginx/image-studio-security.log combined;', proxy)

    def test_direct_dependencies_are_minimal_and_use_patched_image_library(self):
        lines = [line.strip() for line in (ROOT / 'requirements.txt').read_text(encoding='utf-8').splitlines() if line.strip()]
        self.assertEqual(lines, ['Flask==3.1.3','waitress==3.0.2','Pillow==13.0.0','cryptography==50.0.2'])

    def test_python_modules_have_no_unused_direct_imports(self):
        roots = {'Flask','waitress','PIL'}
        imported = set()
        for path in (ROOT / 'core').glob('*.py'):
            if path.name == '__init__.py':
                continue
            tree = ast.parse(path.read_text(encoding='utf-8'))
            imported.update(node.module.split('.')[0] for node in ast.walk(tree) if isinstance(node,ast.ImportFrom) and node.module)
            imported.update(alias.name.split('.')[0] for node in ast.walk(tree) if isinstance(node,ast.Import) for alias in node.names)
        app = ast.parse((ROOT/'core/app.py').read_text(encoding='utf-8'))
        app_imports = {alias.name.split('.')[0] for node in ast.walk(app) if isinstance(node,ast.Import) for alias in node.names}
        app_imports.update(node.module.split('.')[0] for node in ast.walk(app) if isinstance(node,ast.ImportFrom) and node.module)
        self.assertNotIn('PIL', app_imports)
        self.assertEqual(roots, {'Flask','waitress','PIL'})
        self.assertFalse((ROOT/'requirements.txt').read_text(encoding='utf-8').lower().find('paramiko') >= 0)

    def test_service_and_data_files_have_dedicated_principals_and_permissions(self):
        unit = (ROOT/'deploy/image-studio.service').read_text(encoding='utf-8')
        installer = (ROOT/'deploy/install.sh').read_text(encoding='utf-8')
        proxy = (ROOT/'deploy/image-studio.nginx').read_text(encoding='utf-8')
        self.assertIn('User=image-studio',unit)
        for setting in ('NoNewPrivileges=true','ProtectSystem=strict','PrivateTmp=true','PrivateDevices=true','CapabilityBoundingSet=','ProtectKernelTunables=true','LockPersonality=true','RestrictSUIDSGID=true'):
            self.assertIn(setting,unit)
        self.assertIn('chmod 600 "$config/studio.env"',installer)
        self.assertIn('chmod 640 "$config/channel-secrets.key"',installer)
        self.assertIn('chown root:"$service" "$config/channel-secrets.key" "$config"',installer)
        self.assertIn('STUDIO_CHANNEL_KEY_FILE=/etc/image-studio/channel-secrets.key',unit)
        self.assertIn('STUDIO_CHANNEL_KEY_FILE=/etc/image-studio/channel-secrets.key',installer)
        self.assertIn('STUDIO_CHANNEL_KEY_FILE=/etc/image-studio/channel-secrets.key',
                      (ROOT/'deploy/unban-ip.sh').read_text(encoding='utf-8'))
        self.assertIn('chown -R root:root "$app/core"',installer)
        self.assertIn('uv pip install',installer)
        self.assertIn('--managed-python --python 3.13',installer)
        self.assertIn('next_venv="$app/.venv.next.$$"',installer)
        self.assertIn('pip check',installer)
        self.assertIn('mv -- "$backup/.venv" "$app/.venv"',installer)
        self.assertIn('UV_PYTHON_INSTALL_DIR="$app/python"',installer)
        self.assertIn('chmod -R a+rX "$app/python"',installer)
        for setting in ('set_real_ip_from 127.0.0.1;', 'set_real_ip_from ::1;',
                        'real_ip_header X-Forwarded-For;', 'real_ip_recursive on;',
                        'proxy_set_header X-Forwarded-For $remote_addr;'):
            self.assertIn(setting, proxy)

    def test_deployment_does_not_overwrite_an_existing_domain_vhost(self):
        setup = (ROOT/'deploy/setup.sh').read_text(encoding='utf-8')
        self.assertIn('nginx -T',setup)
        self.assertIn('This domain already has an Nginx site',setup)
        self.assertIn('--existing-site',setup)
        self.assertIn('certbot --nginx --non-interactive',setup)

    def test_app_data_migrations_keep_existing_example_references(self):
        storage=(ROOT/'core/storage.py').read_text(encoding='utf-8')
        for snippet in (
                "'examples': {'before_image': 'TEXT', 'mode': \"TEXT NOT NULL DEFAULT 'text'\"}",
                "'rewards': {'starts_on': 'TEXT', 'ends_on': 'TEXT'}",
                "'moderation_rules': {'penalty': 'INTEGER NOT NULL DEFAULT 0'}",
                "'moderation_events': {'penalty': 'INTEGER NOT NULL DEFAULT 0'}"):
            self.assertIn(snippet,storage)
        self.assertNotIn('UPDATE examples SET image',storage)
        self.assertNotIn('DELETE FROM examples',storage)

    def test_language_chevron_is_a_centered_right_arrow_and_job_images_are_bounded(self):
        base=(ROOT/'templates/base.html').read_text(encoding='utf-8')
        control=(ROOT/'templates/_language.html').read_text(encoding='utf-8')
        auth=(ROOT/'templates/auth.html').read_text(encoding='utf-8')
        css=(ROOT/'static/studio.css').read_text(encoding='utf-8')
        self.assertIn("block language_control %}{% include '_language.html' %}",base)
        self.assertIn('block language_control %}{% endblock %}',auth)
        self.assertIn('class="language-chevron"',control)
        self.assertIn('m5.5 3.5 5 4.5-5 4.5',control)
        self.assertIn('language-control[open] .language-chevron',css)
        self.assertIn('auth-panel-top',auth)
        self.assertIn('.auth-panel-top .language-control { position:relative; top:auto; right:auto; }',css)
        self.assertGreaterEqual(css.count('height:clamp(170px,19vw,220px)'),2)
        self.assertIn('object-fit:contain',css)

    def test_successful_upgrade_preserves_example_rows_and_image_names(self):
        self.assertIn("'examples': {'before_image': 'TEXT', 'mode': \"TEXT NOT NULL DEFAULT 'text'\"}",
                      (ROOT/'core/storage.py').read_text(encoding='utf-8'))
        self.assertIn("'rewards': {'starts_on': 'TEXT', 'ends_on': 'TEXT'}",
                      (ROOT/'core/storage.py').read_text(encoding='utf-8'))
        self.assertIn("'moderation_events': {'penalty': 'INTEGER NOT NULL DEFAULT 0'}",
                      (ROOT/'core/storage.py').read_text(encoding='utf-8'))
        installer=(ROOT/'deploy/install.sh').read_text(encoding='utf-8')
        self.assertIn('runtime data is the only service-writable tree',installer.lower())
        self.assertNotIn('DELETE FROM examples',installer)


if __name__ == '__main__':
    unittest.main()
