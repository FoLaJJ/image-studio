"""Small explicit UI catalog; user content and stored settings are never translated."""
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from flask import abort, g, has_request_context, redirect, request

ENGLISH = json.loads((Path(__file__).resolve().parent / 'en.json').read_text(encoding='utf-8'))


def translate(message):
    value = str(message)
    if not has_request_context() or getattr(g, 'language', 'zh') != 'en':
        return value
    if value in ENGLISH:
        return ENGLISH[value]
    patterns = (
        (r'数字必须在 (\d+) 至 (\d+) 之间', 'Enter a number between {0} and {1}.'),
        (r'上游返回 HTTP (\d+)。(.*)', 'Provider returned HTTP {0}. Check the channel URL, key, model and permissions.'),
        (r'当前已有 (\d+) 项排队或生成中的任务，请稍后提交', 'You already have {0} pending jobs. Try again later.'),
        (r'已处理 (\d+) 个模型。', 'Updated {0} models.'),
        (r'此提示词触发内容规则，任务未提交。已扣除 (\d+) 积分。', 'The prompt was blocked. {0} points were deducted.'),
        (r'此请求触发内容规则，账号已暂停。已扣除 (\d+) 积分。', 'The account was suspended. {0} points were deducted.'),
        (r'生图 · (.*)', 'Image job · {0}'),
        (r'任务退款 · (.*)', 'Job refund · {0}'),
        (r'部分图片未生成 · (.*)', 'Partial job refund · {0}'),
        (r'内容审核 · (.*)', 'Moderation · {0}'),
    )
    for pattern, target in patterns:
        match = re.fullmatch(pattern, value)
        if match:
            return target.format(*match.groups())
    return value


def register_i18n(app, secure=False, prefix=''):
    @app.before_request
    def choose_language():
        chosen = request.cookies.get('studio_language')
        if chosen not in {'zh', 'en'}:
            chosen = next((lang.split('-')[0].lower() for lang, weight in request.accept_languages
                           if weight > 0 and lang.split('-')[0].lower() in {'zh', 'en'}), 'zh')
        g.language = chosen

    @app.context_processor
    def language_context():
        return dict(t=translate, language=getattr(g, 'language', 'zh'), english_catalog=ENGLISH)

    app.add_template_filter(translate, 'translate')

    @app.post('/language')
    def set_language():
        chosen = request.form.get('language')
        target = request.form.get('next', '/')
        parsed = urlsplit(target)
        if (chosen not in {'zh', 'en'} or parsed.scheme or parsed.netloc or not target.startswith('/')
                or target.startswith('//') or '\\' in target or any(ord(c) < 32 for c in target)):
            abort(400)
        response = redirect(prefix + target, code=303)
        response.set_cookie('studio_language', chosen, max_age=365*86400, secure=secure,
                            httponly=True, samesite='Lax', path=prefix + '/')
        return response
