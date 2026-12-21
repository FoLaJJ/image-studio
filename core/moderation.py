"""Local prompt rules applied before the app calls an image provider."""
import unicodedata

from .storage import credit, failure, now


def normalized(value):
    text = unicodedata.normalize('NFKC', value).casefold()
    return ''.join(char for char in text if char.isalnum())


def matches(conn, text):
    prompt = normalized(text)
    for rule in conn.execute("SELECT * FROM moderation_rules WHERE active=1 ORDER BY action='ban' DESC,id"):
        if any(term and term in prompt for line in rule['terms'].splitlines() if (term := normalized(line))):
            return rule
    return None


def apply_rule(conn, rule, user):
    action = 'ban' if rule['action'] == 'ban' and user['role'] == 'user' else 'block'
    penalty = 0
    if user['role'] == 'user' and rule['penalty']:
        balance = conn.execute('SELECT points FROM users WHERE id=?', (user['id'],)).fetchone()['points']
        penalty = min(balance, rule['penalty'])
        if penalty:
            credit(conn, user['id'], -penalty, f"内容审核 · {rule['title']}")
    conn.execute('INSERT INTO moderation_events(user_id,rule_name,action,created,penalty) VALUES(?,?,?,?,?)',
                 (user['id'],rule['title'],action,now(),penalty))
    if action == 'ban':
        suspend(conn,user['id'])
    message = '此请求触发内容规则，账号已暂停。' if action == 'ban' else '此提示词触发内容规则，任务未提交。'
    return message + (f'已扣除 {penalty} 积分。' if penalty else '')


def suspend(conn, user_id):
    conn.execute('UPDATE users SET banned=1 WHERE id=? AND role=\'user\'', (user_id,))
    conn.execute('DELETE FROM sessions WHERE user_id=?', (user_id,))
    for job in conn.execute("SELECT * FROM jobs WHERE user_id=? AND status='queued'", (user_id,)).fetchall():
        failure(conn,job,'账号已暂停')
