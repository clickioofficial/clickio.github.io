import os
import re
import gzip
import time
import secrets
import sqlite3
from datetime import datetime
from flask import Flask, render_template, jsonify, request, session
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.secret_key = os.environ.get('CLICKIO_SECRET_KEY') or secrets.token_hex(32)
app.config['PERMANENT_SESSION_LIFETIME'] = 60 * 60 * 24 * 30

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, 'clicks.db')

ELDER_DEVS = {'stargaz3', 'dev'}
ALLOWED_ROLES = {'dev', 'admin', 'mod', 'user'}
HEX_COLOR_RE = re.compile(r'^#[0-9a-fA-F]{6}$')
MENTION_RE = re.compile(r'@([A-Za-z0-9_.-]{1,20})')
SAFE_DATA_IMG_RE = re.compile(r'^data:image/(png|jpeg|jpg|gif|webp);base64,[A-Za-z0-9+/=]+$', re.IGNORECASE)


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA busy_timeout=15000;')
    conn.execute('PRAGMA temp_store=MEMORY;')
    return conn


@app.after_request
def compress_response(response):
    try:
        if (
            response.direct_passthrough
            or response.status_code < 200
            or response.status_code >= 300
            or 'Content-Encoding' in response.headers
            or 'gzip' not in request.headers.get('Accept-Encoding', '').lower()
        ):
            return response
        ctype = (response.content_type or '').lower()
        if not ('text/html' in ctype or 'application/json' in ctype):
            return response
        data = response.get_data()
        if not data or len(data) < 512:
            return response
        compressed = gzip.compress(data, compresslevel=5)
        if len(compressed) < len(data):
            response.set_data(compressed)
            response.headers['Content-Encoding'] = 'gzip'
            response.headers['Content-Length'] = str(len(compressed))
            vary = response.headers.get('Vary')
            if vary:
                if 'Accept-Encoding' not in vary:
                    response.headers['Vary'] = f'{vary}, Accept-Encoding'
            else:
                response.headers['Vary'] = 'Accept-Encoding'
    except Exception:
        pass
    return response


def sanitize_color(val: str | None, fallback: str = '#60a5fa') -> str:
    s = (val or '').strip()
    if HEX_COLOR_RE.match(s):
        return s.lower()
    return fallback


def is_safe_image_url(url: str) -> bool:
    if not url:
        return True
    if url.startswith('https://') or url.startswith('http://'):
        return len(url) <= 2048
    if SAFE_DATA_IMG_RE.match(url):
        return len(url) <= 2_800_000
    return False


def get_upgrade_cost(level: int) -> int:
    """5,000 -> 10,000 -> 20,000 -> 30,000, then smooth progression."""
    lvl = max(0, int(level))
    fixed = (5_000, 10_000, 20_000, 30_000)
    if lvl < len(fixed):
        return fixed[lvl]
    k = lvl - len(fixed) + 1
    return int(round(30_000 + k * 12_500 + (k * (k - 1) * 1_250)))


def get_rebirth_cost(rebirth_count: int) -> int:
    """1st: 100k, 2nd: 250k, 3rd: 500k, 4th: 1M, 5th: 2M, 6th: 3M, +1M each after."""
    schedule = (100_000, 250_000, 500_000, 1_000_000)
    if rebirth_count < len(schedule):
        return schedule[rebirth_count]
    return (rebirth_count - 2) * 1_000_000


def normalize_role(username: str, is_dev_flag: int = 0, explicit_role: str | None = None) -> str:
    if username and username.lower() in ELDER_DEVS:
        return 'dev'
    role = (explicit_role or '').strip().lower()
    if role in ALLOWED_ROLES:
        return role
    if is_dev_flag:
        return 'dev'
    return 'user'


def init_db():
    conn = get_db()
    c = conn.cursor()
    c.execute('PRAGMA journal_mode=WAL;')
    c.execute('PRAGMA synchronous=NORMAL;')
    c.execute('PRAGMA cache_size=-16000;')

    c.execute('CREATE TABLE IF NOT EXISTS counter (id INTEGER PRIMARY KEY, count INTEGER)')
    c.execute('INSERT OR IGNORE INTO counter (id, count) VALUES (1, 0)')

    c.execute('''
        CREATE TABLE IF NOT EXISTS game_state (
            id INTEGER PRIMARY KEY,
            upgrade_level INTEGER DEFAULT 0,
            last_upgrader TEXT DEFAULT '',
            frenzy_until REAL DEFAULT 0,
            frenzy_mult INTEGER DEFAULT 3,
            frenzy_cooldown_until REAL DEFAULT 0,
            frenzy_started_by TEXT DEFAULT '',
            suppressed_hour_key TEXT DEFAULT '',
            announcement TEXT DEFAULT '',
            chat_locked INTEGER DEFAULT 0,
            crit_boost INTEGER DEFAULT 0,
            confetti_id INTEGER DEFAULT 0,
            rebirth_count INTEGER DEFAULT 0,
            avatar_rev INTEGER DEFAULT 1
        )
    ''')
    c.execute('''
        INSERT OR IGNORE INTO game_state
        (id, upgrade_level, last_upgrader, frenzy_until, frenzy_mult, suppressed_hour_key)
        VALUES (1, 0, '', 0, 3, '')
    ''')

    for col_def in [
        'frenzy_cooldown_until REAL DEFAULT 0',
        "frenzy_started_by TEXT DEFAULT ''",
        "announcement TEXT DEFAULT ''",
        'chat_locked INTEGER DEFAULT 0',
        'crit_boost INTEGER DEFAULT 0',
        'confetti_id INTEGER DEFAULT 0',
        'rebirth_count INTEGER DEFAULT 0',
        'avatar_rev INTEGER DEFAULT 1',
    ]:
        try:
            c.execute(f'ALTER TABLE game_state ADD COLUMN {col_def}')
        except sqlite3.OperationalError:
            pass

    c.execute('''
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE COLLATE NOCASE NOT NULL,
            password_hash TEXT NOT NULL,
            clicks INTEGER DEFAULT 0,
            is_dev INTEGER DEFAULT 0,
            role TEXT DEFAULT 'user',
            active_title TEXT DEFAULT '',
            active_title_color TEXT DEFAULT '#60a5fa',
            rebirths INTEGER DEFAULT 0,
            pfp_url TEXT DEFAULT '',
            status_emoji TEXT DEFAULT '⚡',
            bio TEXT DEFAULT ''
        )
    ''')
    for col_def in [
        'is_dev INTEGER DEFAULT 0',
        "role TEXT DEFAULT 'user'",
        "active_title TEXT DEFAULT ''",
        "active_title_color TEXT DEFAULT '#60a5fa'",
        'rebirths INTEGER DEFAULT 0',
        "pfp_url TEXT DEFAULT ''",
        "status_emoji TEXT DEFAULT '⚡'",
        "bio TEXT DEFAULT ''",
    ]:
        try:
            c.execute(f'ALTER TABLE users ADD COLUMN {col_def}')
        except sqlite3.OperationalError:
            pass

    c.execute('''
        CREATE TABLE IF NOT EXISTS threads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            kind TEXT NOT NULL DEFAULT 'main',
            created_by TEXT NOT NULL,
            invite_code TEXT UNIQUE,
            created_at REAL NOT NULL
        )
    ''')
    now_ts = time.time()
    c.execute(
        '''
        INSERT OR IGNORE INTO threads (id, name, description, kind, created_by, invite_code, created_at)
        VALUES (1, 'general', 'Main community lounge for all clickers', 'main', 'dev', NULL, ?)
        ''',
        (now_ts,),
    )
    c.execute(
        '''
        INSERT OR IGNORE INTO threads (id, name, description, kind, created_by, invite_code, created_at)
        VALUES (2, 'announcements', 'Official announcements from Developers & Administrators', 'announcement', 'dev', NULL, ?)
        ''',
        (now_ts,),
    )

    c.execute('''
        CREATE TABLE IF NOT EXISTS thread_members (
            thread_id INTEGER NOT NULL,
            username TEXT COLLATE NOCASE NOT NULL,
            added_by TEXT DEFAULT '',
            joined_at REAL NOT NULL,
            PRIMARY KEY (thread_id, username)
        )
    ''')

    c.execute('''
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            thread_id INTEGER DEFAULT 1,
            username TEXT NOT NULL,
            user_title TEXT DEFAULT '',
            user_title_color TEXT DEFAULT '#60a5fa',
            content TEXT NOT NULL,
            image_url TEXT DEFAULT '',
            reply_to_id INTEGER DEFAULT NULL,
            reply_to_user TEXT DEFAULT NULL,
            reply_to_content TEXT DEFAULT NULL,
            poll_id INTEGER DEFAULT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    for col_def in [
        'thread_id INTEGER DEFAULT 1',
        "user_title TEXT DEFAULT ''",
        "user_title_color TEXT DEFAULT '#60a5fa'",
        "image_url TEXT DEFAULT ''",
        'reply_to_id INTEGER DEFAULT NULL',
        'reply_to_user TEXT DEFAULT NULL',
        'reply_to_content TEXT DEFAULT NULL',
        'poll_id INTEGER DEFAULT NULL',
    ]:
        try:
            c.execute(f'ALTER TABLE messages ADD COLUMN {col_def}')
        except sqlite3.OperationalError:
            pass
    c.execute('UPDATE messages SET thread_id = 1 WHERE thread_id IS NULL')

    c.execute('''
        CREATE TABLE IF NOT EXISTS banned_users (
            username TEXT UNIQUE COLLATE NOCASE NOT NULL
        )
    ''')

    c.execute('''
        CREATE TABLE IF NOT EXISTS custom_titles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE COLLATE NOCASE NOT NULL,
            description TEXT DEFAULT '',
            color TEXT DEFAULT '#60a5fa',
            dev_only INTEGER DEFAULT 0,
            created_by TEXT DEFAULT ''
        )
    ''')
    for col_def in ["color TEXT DEFAULT '#60a5fa'"]:
        try:
            c.execute(f'ALTER TABLE custom_titles ADD COLUMN {col_def}')
        except sqlite3.OperationalError:
            pass

    c.execute('''
        CREATE TABLE IF NOT EXISTS user_titles (
            username TEXT COLLATE NOCASE NOT NULL,
            title_name TEXT COLLATE NOCASE NOT NULL,
            PRIMARY KEY (username, title_name)
        )
    ''')

    c.executescript('''
        CREATE TABLE IF NOT EXISTS presence (
            username TEXT PRIMARY KEY COLLATE NOCASE,
            status TEXT NOT NULL DEFAULT 'offline',
            updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS typing_status (
            username TEXT PRIMARY KEY COLLATE NOCASE,
            thread_key TEXT DEFAULT 'thread:1',
            updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS message_reactions (
            message_id INTEGER NOT NULL,
            username TEXT NOT NULL,
            emoji TEXT NOT NULL,
            PRIMARY KEY(message_id, username, emoji)
        );
        CREATE TABLE IF NOT EXISTS moderation_flags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            content TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at REAL NOT NULL,
            reviewed INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS warnings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL COLLATE NOCASE,
            description TEXT NOT NULL,
            created_by TEXT NOT NULL,
            created_at REAL NOT NULL,
            acknowledged INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS private_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender TEXT NOT NULL,
            recipient TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT COLLATE NOCASE NOT NULL,
            type TEXT NOT NULL,
            title TEXT NOT NULL,
            body TEXT DEFAULT '',
            sender TEXT DEFAULT '',
            ref_type TEXT DEFAULT '',
            ref_id TEXT DEFAULT '',
            is_read INTEGER DEFAULT 0,
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            requester TEXT COLLATE NOCASE NOT NULL,
            req_type TEXT NOT NULL,
            target_username TEXT DEFAULT '',
            title TEXT NOT NULL,
            details TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            dev_note TEXT DEFAULT '',
            reviewed_by TEXT DEFAULT '',
            created_at REAL NOT NULL,
            reviewed_at REAL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS polls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            thread_id INTEGER NOT NULL DEFAULT 1,
            question TEXT NOT NULL,
            created_by TEXT NOT NULL,
            is_closed INTEGER DEFAULT 0,
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS poll_options (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            poll_id INTEGER NOT NULL,
            label TEXT NOT NULL,
            sort_order INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS poll_votes (
            poll_id INTEGER NOT NULL,
            username TEXT COLLATE NOCASE NOT NULL,
            option_id INTEGER NOT NULL,
            voted_at REAL NOT NULL,
            PRIMARY KEY (poll_id, username)
        );
    ''')
    try:
        c.execute("ALTER TABLE typing_status ADD COLUMN thread_key TEXT DEFAULT 'thread:1'")
    except sqlite3.OperationalError:
        pass

    c.executescript('''
        CREATE INDEX IF NOT EXISTS idx_messages_thread_id ON messages(thread_id, id DESC);
        CREATE INDEX IF NOT EXISTS idx_reactions_msg ON message_reactions(message_id);
        CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(username, is_read, id DESC);
        CREATE INDEX IF NOT EXISTS idx_users_clicks ON users(clicks DESC, rebirths DESC);
        CREATE INDEX IF NOT EXISTS idx_pm_pair ON private_messages(sender, recipient, id DESC);
        CREATE INDEX IF NOT EXISTS idx_presence_upd ON presence(updated_at);
        CREATE INDEX IF NOT EXISTS idx_typing_thread ON typing_status(thread_key, updated_at);
        CREATE INDEX IF NOT EXISTS idx_poll_votes_poll ON poll_votes(poll_id);
        CREATE INDEX IF NOT EXISTS idx_thread_members_user ON thread_members(username, thread_id);
    ''')

    conn.commit()
    conn.close()


init_db()


def get_caller_row(c):
    if 'user_id' not in session:
        return None
    c.execute(
        '''
        SELECT id, username, clicks, is_dev, role, active_title, active_title_color, rebirths,
               COALESCE(pfp_url, '') AS pfp_url,
               COALESCE(NULLIF(status_emoji, ''), '⚡') AS status_emoji,
               COALESCE(bio, '') AS bio
        FROM users WHERE id = ?
        ''',
        (session['user_id'],),
    )
    row = c.fetchone()
    if not row:
        session.pop('user_id', None)
        return None
    return row


def user_can_access_thread(c, thread_row, username: str | None) -> bool:
    if not thread_row:
        return False
    if thread_row['kind'] in ('main', 'announcement'):
        return True
    if not username:
        return False
    c.execute(
        'SELECT 1 FROM thread_members WHERE thread_id = ? AND LOWER(username) = LOWER(?)',
        (thread_row['id'], username),
    )
    return bool(c.fetchone())


def create_notification(c, username: str, ntype: str, title: str, body: str = '', sender: str = '', ref_type: str = '', ref_id: str = ''):
    c.execute(
        '''
        INSERT INTO notifications (username, type, title, body, sender, ref_type, ref_id, is_read, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
        ''',
        (username, ntype, title[:140], body[:240], sender, ref_type, str(ref_id), time.time()),
    )


def get_frenzy_info(c):
    c.execute('''
        SELECT frenzy_until, frenzy_mult, frenzy_cooldown_until, frenzy_started_by, suppressed_hour_key
        FROM game_state WHERE id = 1
    ''')
    gs = c.fetchone()
    now_ts = time.time()
    now_dt = datetime.now()
    hour_key = now_dt.strftime('%Y-%m-%d-%H')

    dev_active = (gs['frenzy_until'] or 0) > now_ts
    hourly_active = (now_dt.minute < 5) and (gs['suppressed_hour_key'] != hour_key)
    cooldown_rem = max(0, int((gs['frenzy_cooldown_until'] or 0) - now_ts))

    if dev_active:
        remaining = max(1, int(gs['frenzy_until'] - now_ts))
        return {
            'active': True,
            'multiplier': gs['frenzy_mult'] or 3,
            'remaining': remaining,
            'cooldown_remaining': cooldown_rem,
            'source': 'dev',
            'started_by': gs['frenzy_started_by'] or '',
        }
    if hourly_active:
        remaining = max(1, (4 - now_dt.minute) * 60 + (60 - now_dt.second))
        return {
            'active': True,
            'multiplier': 3,
            'remaining': remaining,
            'cooldown_remaining': cooldown_rem,
            'source': 'hourly',
            'started_by': 'Hourly Event',
        }

    mins_left = 59 - now_dt.minute
    secs_left = 60 - now_dt.second
    return {
        'active': False,
        'multiplier': 1,
        'remaining': 0,
        'cooldown_remaining': cooldown_rem,
        'next_in': mins_left * 60 + secs_left,
        'source': None,
        'started_by': '',
    }


def fetch_poll_details(c, poll_id: int, caller_username: str | None = None):
    c.execute('SELECT id, thread_id, question, created_by, is_closed, created_at FROM polls WHERE id = ?', (poll_id,))
    p = c.fetchone()
    if not p:
        return None
    c.execute('SELECT id, label, sort_order FROM poll_options WHERE poll_id = ? ORDER BY sort_order ASC, id ASC', (poll_id,))
    opts = c.fetchall()
    c.execute('SELECT option_id, COUNT(*) AS cnt FROM poll_votes WHERE poll_id = ? GROUP BY option_id', (poll_id,))
    counts = {r['option_id']: r['cnt'] for r in c.fetchall()}
    my_option_id = None
    if caller_username:
        c.execute('SELECT option_id FROM poll_votes WHERE poll_id = ? AND LOWER(username) = LOWER(?)', (poll_id, caller_username))
        vr = c.fetchone()
        if vr:
            my_option_id = vr['option_id']
    total_votes = sum(counts.values())
    return {
        'id': p['id'],
        'thread_id': p['thread_id'],
        'question': p['question'],
        'created_by': p['created_by'],
        'is_closed': bool(p['is_closed']),
        'created_at': p['created_at'],
        'total_votes': total_votes,
        'my_option_id': my_option_id,
        'options': [
            {'id': o['id'], 'label': o['label'], 'votes': counts.get(o['id'], 0)}
            for o in opts
        ],
    }


def fetch_messages_with_reactions(c, thread_id=1, after_id=None, limit=80, include_pfp=False):
    if after_id is not None:
        c.execute('''
            SELECT m.id, COALESCE(m.thread_id, 1) AS thread_id, m.username, m.user_title, m.user_title_color,
                   m.content, m.image_url, m.reply_to_id, m.reply_to_user, m.reply_to_content,
                   m.poll_id, m.created_at,
                   COALESCE(NULLIF(u.status_emoji, ''), '⚡') AS status_emoji
            FROM messages m
            LEFT JOIN users u ON LOWER(u.username) = LOWER(m.username)
            WHERE m.thread_id = ? AND m.id > ?
            ORDER BY m.id ASC LIMIT ?
        ''', (thread_id, after_id, limit))
        raw_msgs = c.fetchall()
    else:
        c.execute('''
            SELECT m.id, COALESCE(m.thread_id, 1) AS thread_id, m.username, m.user_title, m.user_title_color,
                   m.content, m.image_url, m.reply_to_id, m.reply_to_user, m.reply_to_content,
                   m.poll_id, m.created_at,
                   COALESCE(NULLIF(u.status_emoji, ''), '⚡') AS status_emoji
            FROM messages m
            LEFT JOIN users u ON LOWER(u.username) = LOWER(m.username)
            WHERE m.thread_id = ?
            ORDER BY m.id DESC LIMIT ?
        ''', (thread_id, limit))
        raw_msgs = list(reversed(c.fetchall()))

    msg_ids = [r['id'] for r in raw_msgs]
    reactions_map = {}
    if msg_ids:
        placeholders = ','.join('?' for _ in msg_ids)
        c.execute(
            f'SELECT message_id, emoji, COUNT(*) AS total FROM message_reactions WHERE message_id IN ({placeholders}) GROUP BY message_id, emoji',
            msg_ids,
        )
        for r in c.fetchall():
            reactions_map.setdefault(r['message_id'], []).append({'emoji': r['emoji'], 'count': r['total']})

    poll_ids = sorted({r['poll_id'] for r in raw_msgs if r['poll_id'] is not None})
    polls_map = {}
    if poll_ids:
        placeholders = ','.join('?' for _ in poll_ids)
        c.execute(f'SELECT id, question, created_by, is_closed FROM polls WHERE id IN ({placeholders})', poll_ids)
        poll_rows = c.fetchall()
        c.execute(f'SELECT poll_id, COUNT(*) AS cnt FROM poll_votes WHERE poll_id IN ({placeholders}) GROUP BY poll_id', poll_ids)
        vote_totals = {r['poll_id']: r['cnt'] for r in c.fetchall()}
        for pr in poll_rows:
            polls_map[pr['id']] = {
                'id': pr['id'],
                'question': pr['question'],
                'created_by': pr['created_by'],
                'is_closed': bool(pr['is_closed']),
                'total_votes': vote_totals.get(pr['id'], 0),
            }

    pfp_map = {}
    if include_pfp and raw_msgs:
        authors = sorted({r['username'] for r in raw_msgs if r['username'] != '[SERVER]'})
        if authors:
            ph = ','.join('?' for _ in authors)
            c.execute(f"SELECT username, COALESCE(pfp_url, '') AS pfp_url FROM users WHERE username IN ({ph})", authors)
            for ar in c.fetchall():
                if ar['pfp_url'] and is_safe_image_url(ar['pfp_url']):
                    pfp_map[ar['username'].lower()] = ar['pfp_url']

    return [
        {
            'id': row['id'],
            'thread_id': row['thread_id'],
            'username': row['username'],
            'user_title': row['user_title'] or '',
            'user_title_color': sanitize_color(row['user_title_color'], '#60a5fa'),
            'content': row['content'],
            'image_url': row['image_url'] or '',
            'reply_to_id': row['reply_to_id'],
            'reply_to_user': row['reply_to_user'],
            'reply_to_content': row['reply_to_content'],
            'poll_id': row['poll_id'],
            'poll_summary': polls_map.get(row['poll_id']) if row['poll_id'] else None,
            'pfp_url': pfp_map.get(row['username'].lower(), '') if include_pfp else '',
            'status_emoji': row['status_emoji'] or '⚡',
            'created_at': row['created_at'],
            'reactions': reactions_map.get(row['id'], []),
        }
        for row in raw_msgs
    ]


def fetch_accessible_threads(c, username: str | None):
    c.execute('''
        SELECT id, name, description, kind, created_by, invite_code, created_at
        FROM threads
        WHERE kind IN ('announcement', 'main')
        ORDER BY CASE WHEN kind = 'announcement' THEN 0 ELSE 1 END, id ASC
    ''')
    public_rows = c.fetchall()

    private_rows = []
    members_map = {}
    if username:
        c.execute('''
            SELECT t.id, t.name, t.description, t.kind, t.created_by, t.invite_code, t.created_at
            FROM threads t
            INNER JOIN thread_members tm ON tm.thread_id = t.id
            WHERE t.kind = 'private' AND LOWER(tm.username) = LOWER(?)
            ORDER BY t.id DESC
        ''', (username,))
        private_rows = c.fetchall()
        if private_rows:
            pids = [r['id'] for r in private_rows]
            ph = ','.join('?' for _ in pids)
            c.execute(f'SELECT thread_id, username FROM thread_members WHERE thread_id IN ({ph}) ORDER BY joined_at ASC', pids)
            for mr in c.fetchall():
                members_map.setdefault(mr['thread_id'], []).append(mr['username'])

    threads_out = []
    for row in list(public_rows) + list(private_rows):
        threads_out.append({
            'id': row['id'],
            'name': row['name'],
            'description': row['description'] or '',
            'kind': row['kind'],
            'created_by': row['created_by'],
            'invite_code': row['invite_code'] if row['kind'] == 'private' else None,
            'members': members_map.get(row['id'], []) if row['kind'] == 'private' else [],
            'created_at': row['created_at'],
        })
    return threads_out


def fetch_dm_partners(c, username: str | None):
    if not username:
        return []
    c.execute('''
        SELECT CASE WHEN LOWER(sender) = LOWER(?) THEN recipient ELSE sender END AS partner,
               MAX(created_at) AS last_at
        FROM private_messages
        WHERE LOWER(sender) = LOWER(?) OR LOWER(recipient) = LOWER(?)
        GROUP BY LOWER(CASE WHEN LOWER(sender) = LOWER(?) THEN recipient ELSE sender END)
        ORDER BY last_at DESC
    ''', (username, username, username, username))
    return [{'username': r['partner'], 'last_at': r['last_at']} for r in c.fetchall()]


def get_current_state(include_messages=True, include_admin=False, thread_id=1, client_avatar_rev=None, heartbeat_status=None, typing_thread=None):
    conn = get_db()
    c = conn.cursor()

    c.execute('SELECT count FROM counter WHERE id = 1')
    global_count = c.fetchone()['count']

    c.execute('''
        SELECT upgrade_level, last_upgrader, announcement, chat_locked, crit_boost, confetti_id,
               rebirth_count, COALESCE(avatar_rev, 1) AS avatar_rev
        FROM game_state WHERE id = 1
    ''')
    gs = c.fetchone()
    upgrade_level = gs['upgrade_level'] or 0
    rebirth_count = gs['rebirth_count'] or 0
    avatar_rev = gs['avatar_rev'] or 1
    per_level = 1 + rebirth_count

    max_level_shown = max(20, upgrade_level + 12)
    catalog = [
        {'level': lvl, 'cost': get_upgrade_cost(lvl - 1)}
        for lvl in range(1, max_level_shown + 1)
    ]

    upgrade_info = {
        'level': upgrade_level,
        'per_level': per_level,
        'power': 1 + (upgrade_level * per_level),
        'cost': get_upgrade_cost(upgrade_level),
        'last_upgrader': gs['last_upgrader'] or '',
        'rebirth_count': rebirth_count,
        'rebirth_cost': get_rebirth_cost(rebirth_count),
        'catalog': catalog,
    }
    frenzy_info = get_frenzy_info(c)

    # Single scan of users table for roles, leaderboard, and admin all_users
    c.execute("""
        SELECT username, clicks, rebirths, is_dev, role,
               COALESCE(NULLIF(status_emoji, ''), '⚡') AS status_emoji
        FROM users
    """)
    all_user_rows = c.fetchall()

    role_map = {}
    dev_users = sorted(ELDER_DEVS)
    admin_users = []
    mod_users = []
    lb_candidates = []
    for r in all_user_rows:
        u_role = normalize_role(r['username'], r['is_dev'], r['role'])
        low = r['username'].lower()
        role_map[low] = u_role
        if u_role == 'dev' and low not in dev_users:
            dev_users.append(low)
        elif u_role == 'admin':
            admin_users.append(low)
        elif u_role == 'mod':
            mod_users.append(low)
        if (r['clicks'] or 0) > 0 or (r['rebirths'] or 0) > 0:
            lb_candidates.append(r)

    dev_users.sort()
    admin_users.sort()
    mod_users.sort()
    lb_candidates.sort(key=lambda r: (-(r['clicks'] or 0), -(r['rebirths'] or 0), r['username'].lower()))
    leaderboard = [
        {
            'username': row['username'],
            'clicks': row['clicks'],
            'rebirths': row['rebirths'] or 0,
            'role': role_map.get(row['username'].lower(), 'user'),
            'status_emoji': row['status_emoji'] or '⚡',
        }
        for row in lb_candidates[:50]
    ]

    now_ts = time.time()
    row = get_caller_row(c)
    if row and heartbeat_status in ('online', 'idle'):
        c.execute('SELECT status, updated_at FROM presence WHERE LOWER(username) = LOWER(?)', (row['username'],))
        pr = c.fetchone()
        if not pr or pr['status'] != heartbeat_status or (now_ts - pr['updated_at']) >= 12:
            c.execute(
                'INSERT INTO presence(username,status,updated_at) VALUES(?,?,?) ON CONFLICT(username) DO UPDATE SET status=excluded.status,updated_at=excluded.updated_at',
                (row['username'], heartbeat_status, now_ts),
            )
            conn.commit()

    c.execute('''
        SELECT u.username, u.is_dev, u.role,
               COALESCE(NULLIF(u.status_emoji, ''), '⚡') AS status_emoji,
               CASE WHEN p.updated_at > ? THEN p.status ELSE 'offline' END AS status
        FROM users u
        LEFT JOIN presence p ON LOWER(u.username) = LOWER(p.username)
        ORDER BY CASE WHEN p.updated_at > ? AND p.status = 'online' THEN 0
                      WHEN p.updated_at > ? AND p.status = 'idle' THEN 1
                      ELSE 2 END,
                 u.username ASC
        LIMIT 100
    ''', (now_ts - 90, now_ts - 90, now_ts - 90))
    online_users = [
        {
            'username': r['username'],
            'status': r['status'],
            'role': normalize_role(r['username'], r['is_dev'], r['role']),
            'status_emoji': r['status_emoji'] or '⚡',
        }
        for r in c.fetchall()
    ]

    avatars = None
    if client_avatar_rev is None or client_avatar_rev != avatar_rev:
        c.execute("SELECT username, COALESCE(pfp_url, '') AS pfp_url, COALESCE(NULLIF(status_emoji, ''), '⚡') AS status_emoji FROM users WHERE pfp_url != '' OR status_emoji != '⚡'")
        avatars = {}
        for ar in c.fetchall():
            safe_pfp = ar['pfp_url'] if is_safe_image_url(ar['pfp_url'] or '') else ''
            avatars[ar['username'].lower()] = {
                'pfp_url': safe_pfp,
                'status_emoji': ar['status_emoji'] or '⚡',
            }

    c.execute('SELECT name, description, color, dev_only FROM custom_titles ORDER BY id ASC')
    custom_titles = [
        {
            'name': r['name'],
            'description': r['description'] or '',
            'color': sanitize_color(r['color'], '#60a5fa'),
            'dev_only': bool(r['dev_only']),
        }
        for r in c.fetchall()
    ]

    user_data = None
    caller_role = 'user'
    caller_username = None
    owned_titles = []
    active_title = ''
    active_title_color = '#60a5fa'
    unread_notifications = 0
    pending_warning = None

    if row:
        caller_username = row['username']
        caller_role = normalize_role(row['username'], row['is_dev'], row['role'])
        active_title = row['active_title'] or ''
        active_title_color = sanitize_color(row['active_title_color'], '#60a5fa')
        c.execute('SELECT title_name FROM user_titles WHERE LOWER(username) = LOWER(?)', (row['username'],))
        owned_titles = [r['title_name'] for r in c.fetchall()]
        c.execute('SELECT COUNT(*) AS cnt FROM notifications WHERE LOWER(username) = LOWER(?) AND is_read = 0', (row['username'],))
        unread_notifications = c.fetchone()['cnt']
        c.execute('SELECT id, description, created_at FROM warnings WHERE LOWER(username)=LOWER(?) AND acknowledged=0 ORDER BY id DESC LIMIT 1', (row['username'],))
        w_row = c.fetchone()
        if w_row:
            pending_warning = dict(w_row)
        user_data = {
            'username': row['username'],
            'clicks': row['clicks'],
            'rebirths': row['rebirths'] or 0,
            'role': caller_role,
            'active_title': active_title,
            'active_title_color': active_title_color,
            'pfp_url': row['pfp_url'] if is_safe_image_url(row['pfp_url'] or '') else '',
            'status_emoji': row['status_emoji'] or '⚡',
            'bio': row['bio'] or '',
        }

    threads = fetch_accessible_threads(c, caller_username)
    dm_partners = fetch_dm_partners(c, caller_username)

    messages = None
    messages_thread_id = None
    if include_messages:
        c.execute('SELECT id, kind FROM threads WHERE id = ?', (thread_id,))
        t_row = c.fetchone()
        if t_row and user_can_access_thread(c, t_row, caller_username):
            messages_thread_id = thread_id
            messages = fetch_messages_with_reactions(c, thread_id=thread_id, after_id=None, limit=80)
        else:
            messages_thread_id = 1
            messages = fetch_messages_with_reactions(c, thread_id=1, after_id=None, limit=80)

    typing_users = None
    if typing_thread and caller_username:
        c.execute('SELECT username FROM typing_status WHERE updated_at > ? AND thread_key = ?', (now_ts - 4, typing_thread[:60]))
        typing_users = [r['username'] for r in c.fetchall()]

    all_users = []
    banned_users = []
    if include_admin and caller_role in ('dev', 'admin'):
        admin_rows = sorted(all_user_rows, key=lambda r: (-(r['clicks'] or 0), r['username'].lower()))
        all_users = [
            {
                'username': r['username'],
                'clicks': r['clicks'],
                'role': role_map.get(r['username'].lower(), 'user'),
            }
            for r in admin_rows
        ]
        c.execute('SELECT username FROM banned_users ORDER BY username ASC')
        banned_users = [r['username'] for r in c.fetchall()]

    conn.close()
    res = {
        'global_count': global_count,
        'upgrade': upgrade_info,
        'frenzy': frenzy_info,
        'elder_devs': sorted(ELDER_DEVS),
        'dev_users': dev_users,
        'admin_users': admin_users,
        'mod_users': mod_users,
        'role_map': role_map,
        'titles': {
            'custom_titles': custom_titles,
            'owned_titles': owned_titles,
            'active_title': active_title,
            'active_title_color': active_title_color,
        },
        'announcement': gs['announcement'] or '',
        'chat_locked': bool(gs['chat_locked']),
        'crit_boost': bool(gs['crit_boost']),
        'confetti_id': gs['confetti_id'] or 0,
        'avatar_rev': avatar_rev,
        'leaderboard': leaderboard,
        'online_users': online_users,
        'all_users': all_users,
        'banned_users': banned_users,
        'threads': threads,
        'dm_partners': dm_partners,
        'unread_notifications': unread_notifications,
        'pending_warning': pending_warning,
        'messages': messages,
        'messages_thread_id': messages_thread_id,
        'user': user_data,
    }
    if avatars is not None:
        res['avatars'] = avatars
    if typing_users is not None:
        res['typing_users'] = typing_users
    return res


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/api/auth', methods=['POST'])
def auth():
    data = request.get_json() or {}
    action = data.get('action')
    username = data.get('username', '').strip()
    password = data.get('password', '')

    if not username or not password:
        return jsonify({'error': 'Username and password are required.'}), 400
    if len(username) > 20:
        return jsonify({'error': 'Username must be 20 characters or less.'}), 400
    if not re.match(r'^[A-Za-z0-9_.-]+$', username):
        return jsonify({'error': 'Username may only contain letters, numbers, _, ., and -.'}), 400
    if username.lower() in ('[server]', 'everyone'):
        return jsonify({'error': 'Reserved username.'}), 400

    conn = get_db()
    c = conn.cursor()

    c.execute('SELECT 1 FROM banned_users WHERE LOWER(username) = LOWER(?)', (username,))
    if c.fetchone():
        conn.close()
        return jsonify({'error': 'This user is banned.'}), 403

    if action == 'signup':
        try:
            pw_hash = generate_password_hash(password)
            initial_role = 'dev' if username.lower() in ELDER_DEVS else 'user'
            c.execute(
                'INSERT INTO users (username, password_hash, clicks, is_dev, role, active_title, active_title_color) VALUES (?, ?, 0, ?, ?, ?, ?)',
                (username, pw_hash, 1 if initial_role == 'dev' else 0, initial_role, '', '#60a5fa'),
            )
            conn.commit()
            session.permanent = True
            session['user_id'] = c.lastrowid
            conn.close()
            return jsonify({'success': True, 'state': get_current_state(include_messages=True, include_admin=True)})
        except sqlite3.IntegrityError:
            conn.close()
            return jsonify({'error': 'That username is already taken.'}), 400

    elif action == 'login':
        c.execute('SELECT id, password_hash FROM users WHERE LOWER(username) = LOWER(?)', (username,))
        user = c.fetchone()
        conn.close()

        if not user or not check_password_hash(user['password_hash'], password):
            return jsonify({'error': 'Invalid username or password.'}), 401

        session.permanent = True
        session['user_id'] = user['id']
        return jsonify({'success': True, 'state': get_current_state(include_messages=True, include_admin=True)})

    conn.close()
    return jsonify({'error': 'Invalid action.'}), 400


@app.route('/api/logout', methods=['POST'])
def logout():
    session.pop('user_id', None)
    return jsonify({'success': True, 'state': get_current_state(include_messages=True, include_admin=False)})


@app.route('/api/state', methods=['GET'])
def get_state():
    include_msgs = request.args.get('messages', '0') == '1'
    include_admin = request.args.get('admin', '0') == '1'
    try:
        thread_id = int(request.args.get('thread_id', '1'))
    except (ValueError, TypeError):
        thread_id = 1
    try:
        av_raw = request.args.get('avatar_rev')
        client_avatar_rev = int(av_raw) if av_raw not in (None, '') else None
    except (ValueError, TypeError):
        client_avatar_rev = None
    heartbeat = request.args.get('heartbeat', '').strip() or None
    typing_thread = request.args.get('typing_thread', '').strip() or None
    return jsonify(get_current_state(
        include_messages=include_msgs,
        include_admin=include_admin,
        thread_id=thread_id,
        client_avatar_rev=client_avatar_rev,
        heartbeat_status=heartbeat,
        typing_thread=typing_thread,
    ))


@app.route('/api/chat/since', methods=['GET'])
def chat_since():
    try:
        after_id = int(request.args.get('after_id', '0'))
    except (ValueError, TypeError):
        after_id = 0
    try:
        thread_id = int(request.args.get('thread_id', '1'))
    except (ValueError, TypeError):
        thread_id = 1

    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    caller_name = caller['username'] if caller else None

    c.execute('SELECT id, kind FROM threads WHERE id = ?', (thread_id,))
    t_row = c.fetchone()
    if not t_row or not user_can_access_thread(c, t_row, caller_name):
        conn.close()
        return jsonify({'error': 'Thread not found or access denied.'}), 403

    msgs = fetch_messages_with_reactions(c, thread_id=thread_id, after_id=after_id, limit=80)
    cleared = False
    if after_id > 0 and not msgs:
        c.execute('SELECT 1 FROM messages WHERE thread_id = ? LIMIT 1', (thread_id,))
        cleared = c.fetchone() is None
    typing_users = []
    if caller_name:
        c.execute('SELECT username FROM typing_status WHERE updated_at > ? AND thread_key = ?', (time.time() - 4, f'thread:{thread_id}'))
        typing_users = [r['username'] for r in c.fetchall()]
    conn.close()
    return jsonify({'messages': msgs, 'thread_id': thread_id, 'typing_users': typing_users, 'cleared': cleared})


@app.route('/api/chat/report', methods=['POST'])
def report_chat_message():
    if 'user_id' not in session:
        return jsonify({'error': 'Login required to report.'}), 403
    data = request.get_json(silent=True) or {}
    target_user = str(data.get('target_user', '')).strip() or 'Unknown'
    snippet = str(data.get('snippet', '')).strip()[:160]
    reason = str(data.get('reason', '')).strip()[:160]

    conn = get_db()
    c = conn.cursor()
    reporter = get_caller_row(c)
    if not reporter:
        conn.close()
        return jsonify({'error': 'User not found.'}), 403

    detail = f"Reported by {reporter['username']}" + (f": {reason}" if reason else " (no reason given)")
    c.execute(
        'INSERT INTO moderation_flags (username, content, reason, created_at) VALUES (?, ?, ?, ?)',
        (target_user, snippet or '[Message]', detail, time.time()),
    )
    conn.commit()
    conn.close()
    return jsonify({'success': True})


@app.route('/api/threads', methods=['GET'])
def list_threads():
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    threads = fetch_accessible_threads(c, caller['username'] if caller else None)
    conn.close()
    return jsonify({'threads': threads})


@app.route('/api/threads/create', methods=['POST'])
def create_thread():
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    if not caller:
        conn.close()
        return jsonify({'error': 'Login required.'}), 403

    role = normalize_role(caller['username'], caller['is_dev'], caller['role'])
    data = request.get_json(silent=True) or {}
    kind = str(data.get('kind', 'private')).strip().lower()
    raw_name = str(data.get('name', '')).strip()
    name = re.sub(r'[^a-zA-Z0-9 _-]', '', raw_name).strip()[:32]
    description = str(data.get('description', '')).strip()[:120]

    if not name:
        conn.close()
        return jsonify({'error': 'Thread name is required.'}), 400

    if kind == 'main':
        if role != 'dev':
            conn.close()
            return jsonify({'error': 'Only Developers can create new Main Threads.'}), 403
        c.execute("SELECT 1 FROM threads WHERE kind IN ('main', 'announcement') AND LOWER(name) = LOWER(?)", (name,))
        if c.fetchone():
            conn.close()
            return jsonify({'error': 'A main thread with that name already exists.'}), 400
        c.execute(
            "INSERT INTO threads (name, description, kind, created_by, invite_code, created_at) VALUES (?, ?, 'main', ?, NULL, ?)",
            (name, description, caller['username'], time.time()),
        )
        new_id = c.lastrowid
        conn.commit()
        threads = fetch_accessible_threads(c, caller['username'])
        conn.close()
        return jsonify({'success': True, 'thread_id': new_id, 'threads': threads})

    if kind == 'private':
        invite_code = secrets.token_urlsafe(6).replace('-', '').replace('_', '').upper()[:8]
        now_ts = time.time()
        c.execute(
            "INSERT INTO threads (name, description, kind, created_by, invite_code, created_at) VALUES (?, ?, 'private', ?, ?, ?)",
            (name, description, caller['username'], invite_code, now_ts),
        )
        new_id = c.lastrowid
        c.execute(
            'INSERT OR IGNORE INTO thread_members (thread_id, username, added_by, joined_at) VALUES (?, ?, ?, ?)',
            (new_id, caller['username'], caller['username'], now_ts),
        )

        invited = data.get('members') or []
        if isinstance(invited, str):
            invited = [x.strip() for x in invited.split(',') if x.strip()]
        for friend in invited[:20]:
            f_clean = str(friend).strip()
            if not f_clean or f_clean.lower() == caller['username'].lower():
                continue
            c.execute('SELECT username FROM users WHERE LOWER(username) = LOWER(?)', (f_clean,))
            u_row = c.fetchone()
            if u_row:
                c.execute(
                    'INSERT OR IGNORE INTO thread_members (thread_id, username, added_by, joined_at) VALUES (?, ?, ?, ?)',
                    (new_id, u_row['username'], caller['username'], now_ts),
                )
                create_notification(
                    c,
                    u_row['username'],
                    'mention',
                    f"{caller['username']} invited you to private thread #{name}",
                    description or 'Click to open the private thread.',
                    caller['username'],
                    'thread',
                    str(new_id),
                )

        conn.commit()
        threads = fetch_accessible_threads(c, caller['username'])
        conn.close()
        return jsonify({'success': True, 'thread_id': new_id, 'invite_code': invite_code, 'threads': threads})

    conn.close()
    return jsonify({'error': 'Invalid thread kind.'}), 400


@app.route('/api/threads/<int:thread_id>/invite', methods=['POST'])
def invite_to_thread(thread_id):
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    if not caller:
        conn.close()
        return jsonify({'error': 'Login required.'}), 403

    c.execute('SELECT id, name, kind FROM threads WHERE id = ?', (thread_id,))
    t_row = c.fetchone()
    if not t_row or t_row['kind'] != 'private':
        conn.close()
        return jsonify({'error': 'Private thread not found.'}), 404
    if not user_can_access_thread(c, t_row, caller['username']):
        conn.close()
        return jsonify({'error': 'You are not a member of this thread.'}), 403

    data = request.get_json(silent=True) or {}
    target = str(data.get('username', '')).strip()
    c.execute('SELECT username FROM users WHERE LOWER(username) = LOWER(?)', (target,))
    u_row = c.fetchone()
    if not u_row:
        conn.close()
        return jsonify({'error': f'User "{target}" not found.'}), 404

    c.execute(
        'INSERT OR IGNORE INTO thread_members (thread_id, username, added_by, joined_at) VALUES (?, ?, ?, ?)',
        (thread_id, u_row['username'], caller['username'], time.time()),
    )
    if u_row['username'].lower() != caller['username'].lower():
        create_notification(
            c,
            u_row['username'],
            'mention',
            f"{caller['username']} shared private thread #{t_row['name']} with you",
            'Click to join the conversation.',
            caller['username'],
            'thread',
            str(thread_id),
        )
    conn.commit()
    threads = fetch_accessible_threads(c, caller['username'])
    conn.close()
    return jsonify({'success': True, 'threads': threads})


@app.route('/api/threads/join', methods=['POST'])
def join_thread_by_code():
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    if not caller:
        conn.close()
        return jsonify({'error': 'Login required to join a private thread.'}), 403

    data = request.get_json(silent=True) or {}
    code = str(data.get('invite_code', '')).strip().upper()
    if not code:
        conn.close()
        return jsonify({'error': 'Invite code is required.'}), 400

    c.execute("SELECT id, name FROM threads WHERE kind = 'private' AND UPPER(invite_code) = ?", (code,))
    t_row = c.fetchone()
    if not t_row:
        conn.close()
        return jsonify({'error': 'Invalid invite code.'}), 404

    c.execute(
        'INSERT OR IGNORE INTO thread_members (thread_id, username, added_by, joined_at) VALUES (?, ?, ?, ?)',
        (t_row['id'], caller['username'], 'invite_code', time.time()),
    )
    conn.commit()
    threads = fetch_accessible_threads(c, caller['username'])
    conn.close()
    return jsonify({'success': True, 'thread_id': t_row['id'], 'threads': threads})


@app.route('/api/threads/<int:thread_id>/leave', methods=['POST'])
def leave_thread(thread_id):
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    if not caller:
        conn.close()
        return jsonify({'error': 'Login required.'}), 403

    c.execute('DELETE FROM thread_members WHERE thread_id = ? AND LOWER(username) = LOWER(?)', (thread_id, caller['username']))
    conn.commit()
    threads = fetch_accessible_threads(c, caller['username'])
    conn.close()
    return jsonify({'success': True, 'threads': threads})


@app.route('/api/threads/<int:thread_id>', methods=['DELETE'])
def delete_thread(thread_id):
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    if not caller:
        conn.close()
        return jsonify({'error': 'Unauthorized.'}), 403
    role = normalize_role(caller['username'], caller['is_dev'], caller['role'])

    if thread_id in (1, 2):
        conn.close()
        return jsonify({'error': 'Core channels cannot be deleted.'}), 400

    c.execute('SELECT id, kind, created_by FROM threads WHERE id = ?', (thread_id,))
    t_row = c.fetchone()
    if not t_row:
        conn.close()
        return jsonify({'error': 'Thread not found.'}), 404

    if t_row['kind'] == 'main' and role != 'dev':
        conn.close()
        return jsonify({'error': 'Only Developers can delete Main Threads.'}), 403
    if t_row['kind'] == 'private' and role != 'dev' and t_row['created_by'].lower() != caller['username'].lower():
        conn.close()
        return jsonify({'error': 'Only the thread creator or a Developer can delete this thread.'}), 403

    c.execute('DELETE FROM poll_votes WHERE poll_id IN (SELECT id FROM polls WHERE thread_id = ?)', (thread_id,))
    c.execute('DELETE FROM poll_options WHERE poll_id IN (SELECT id FROM polls WHERE thread_id = ?)', (thread_id,))
    c.execute('DELETE FROM polls WHERE thread_id = ?', (thread_id,))
    c.execute('DELETE FROM message_reactions WHERE message_id IN (SELECT id FROM messages WHERE COALESCE(thread_id, 1) = ?)', (thread_id,))
    c.execute('DELETE FROM messages WHERE COALESCE(thread_id, 1) = ?', (thread_id,))
    c.execute('DELETE FROM thread_members WHERE thread_id = ?', (thread_id,))
    c.execute('DELETE FROM threads WHERE id = ?', (thread_id,))
    conn.commit()
    threads = fetch_accessible_threads(c, caller['username'])
    conn.close()
    return jsonify({'success': True, 'threads': threads})


@app.route('/api/notifications', methods=['GET'])
def get_notifications():
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    if not caller:
        conn.close()
        return jsonify({'notifications': [], 'unread_count': 0})

    c.execute('''
        SELECT id, type, title, body, sender, ref_type, ref_id, is_read, created_at
        FROM notifications
        WHERE LOWER(username) = LOWER(?)
        ORDER BY id DESC
        LIMIT 50
    ''', (caller['username'],))
    rows = [dict(r) for r in c.fetchall()]
    unread = sum(1 for r in rows if not r['is_read'])
    conn.close()
    return jsonify({'notifications': rows, 'unread_count': unread})


@app.route('/api/notifications/read', methods=['POST'])
def mark_notifications_read():
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    if not caller:
        conn.close()
        return jsonify({'error': 'Login required.'}), 403

    data = request.get_json(silent=True) or {}
    if data.get('all'):
        c.execute('UPDATE notifications SET is_read = 1 WHERE LOWER(username) = LOWER(?)', (caller['username'],))
    else:
        try:
            nid = int(data.get('id', 0))
            c.execute('UPDATE notifications SET is_read = 1 WHERE id = ? AND LOWER(username) = LOWER(?)', (nid, caller['username']))
        except (ValueError, TypeError):
            pass
    conn.commit()
    c.execute('SELECT COUNT(*) AS cnt FROM notifications WHERE LOWER(username) = LOWER(?) AND is_read = 0', (caller['username'],))
    unread = c.fetchone()['cnt']
    conn.close()
    return jsonify({'success': True, 'unread_count': unread})


@app.route('/api/requests', methods=['GET', 'POST'])
def requests_api():
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    if not caller:
        conn.close()
        return jsonify({'error': 'Login required.'}), 403
    role = normalize_role(caller['username'], caller['is_dev'], caller['role'])

    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        req_type = str(data.get('req_type', '')).strip().lower()
        target_username = str(data.get('target_username', '')).strip()[:20]
        title = str(data.get('title', '')).strip()[:80]
        details = str(data.get('details', '')).strip()[:500]

        if req_type not in ('ban', 'feature'):
            conn.close()
            return jsonify({'error': 'Request type must be ban or feature.'}), 400
        if req_type == 'ban':
            if not target_username:
                conn.close()
                return jsonify({'error': 'Target username is required for a ban request.'}), 400
            if not title:
                title = f'Ban request: {target_username}'
        elif not title:
            conn.close()
            return jsonify({'error': 'Feature idea title is required.'}), 400

        if not details:
            conn.close()
            return jsonify({'error': 'Please provide details for your request.'}), 400

        c.execute(
            '''
            INSERT INTO requests (requester, req_type, target_username, title, details, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'pending', ?)
            ''',
            (caller['username'], req_type, target_username, title, details, time.time()),
        )
        new_id = c.lastrowid

        c.execute('SELECT username, is_dev, role FROM users')
        for u in c.fetchall():
            if normalize_role(u['username'], u['is_dev'], u['role']) == 'dev' and u['username'].lower() != caller['username'].lower():
                create_notification(
                    c,
                    u['username'],
                    'request',
                    f"New {req_type.upper()} request from {caller['username']}",
                    title,
                    caller['username'],
                    'request',
                    str(new_id),
                )

        conn.commit()
        conn.close()
        return jsonify({'success': True, 'id': new_id})

    c.execute(
        'SELECT * FROM requests WHERE LOWER(requester) = LOWER(?) ORDER BY id DESC LIMIT 100',
        (caller['username'],),
    )
    my_reqs = [dict(r) for r in c.fetchall()]
    all_reqs = []
    if role == 'dev':
        c.execute("SELECT * FROM requests ORDER BY CASE WHEN status = 'pending' THEN 0 ELSE 1 END, id DESC LIMIT 200")
        all_reqs = [dict(r) for r in c.fetchall()]
    conn.close()
    return jsonify({'my_requests': my_reqs, 'all_requests': all_reqs})


@app.route('/api/requests/<int:req_id>/resolve', methods=['POST'])
def resolve_request(req_id):
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    if not caller:
        conn.close()
        return jsonify({'error': 'Unauthorized.'}), 403
    role = normalize_role(caller['username'], caller['is_dev'], caller['role'])
    if role != 'dev':
        conn.close()
        return jsonify({'error': 'Only Developers can resolve requests.'}), 403

    c.execute('SELECT * FROM requests WHERE id = ?', (req_id,))
    req_row = c.fetchone()
    if not req_row:
        conn.close()
        return jsonify({'error': 'Request not found.'}), 404

    data = request.get_json(silent=True) or {}
    status = str(data.get('status', '')).strip().lower()
    dev_note = str(data.get('dev_note', '')).strip()[:240]
    ban_now = bool(data.get('ban_now'))

    if status not in ('approved', 'denied'):
        conn.close()
        return jsonify({'error': 'Invalid status.'}), 400

    if ban_now and req_row['req_type'] == 'ban' and req_row['target_username']:
        target_name = req_row['target_username'].strip()
        if target_name.lower() != caller['username'].lower() and target_name.lower() not in ELDER_DEVS:
            c.execute('SELECT id, username, clicks FROM users WHERE LOWER(username) = LOWER(?)', (target_name,))
            target = c.fetchone()
            if target:
                c.execute('UPDATE counter SET count = MAX(0, count - ?) WHERE id = 1', (target['clicks'],))
                c.execute('DELETE FROM poll_votes WHERE LOWER(username) = LOWER(?)', (target['username'],))
                c.execute('DELETE FROM thread_members WHERE LOWER(username) = LOWER(?)', (target['username'],))
                c.execute('DELETE FROM notifications WHERE LOWER(username) = LOWER(?)', (target['username'],))
                c.execute('DELETE FROM users WHERE id = ?', (target['id'],))
                c.execute('INSERT OR IGNORE INTO banned_users(username) VALUES(?)', (target['username'],))
            else:
                c.execute('INSERT OR IGNORE INTO banned_users(username) VALUES(?)', (target_name,))
            if not dev_note:
                dev_note = f'User {target_name} has been banned.'

    c.execute(
        '''
        UPDATE requests
        SET status = ?, dev_note = ?, reviewed_by = ?, reviewed_at = ?
        WHERE id = ?
        ''',
        (status, dev_note, caller['username'], time.time(), req_id),
    )

    if req_row['requester'].lower() != caller['username'].lower():
        create_notification(
            c,
            req_row['requester'],
            'request',
            f"Your {req_row['req_type']} request was {status}",
            dev_note or req_row['title'],
            caller['username'],
            'request',
            str(req_id),
        )

    conn.commit()
    conn.close()
    return jsonify({'success': True})


@app.route('/api/titles/equip', methods=['POST'])
def equip_title():
    if 'user_id' not in session:
        return jsonify({'error': 'Login required.'}), 403
    data = request.get_json(silent=True) or {}
    title_name = str(data.get('title', '')).strip()[:40]

    conn = get_db()
    c = conn.cursor()
    u = get_caller_row(c)
    if not u:
        conn.close()
        return jsonify({'error': 'User not found.'}), 403

    if not title_name:
        c.execute("UPDATE users SET active_title = '', active_title_color = '#60a5fa' WHERE id = ?", (session['user_id'],))
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'active_title': '', 'active_title_color': '#60a5fa'})

    role = normalize_role(u['username'], u['is_dev'], u['role'])
    allowed = False
    chosen_color = '#60a5fa'
    low_t = title_name.lower()

    if low_t == 'developer':
        allowed = role == 'dev'
        chosen_color = '#f59e0b'
    elif low_t == 'administrator':
        allowed = role in ('dev', 'admin')
        chosen_color = '#60a5fa'
    elif low_t == 'moderator':
        allowed = role in ('dev', 'admin', 'mod')
        chosen_color = '#34d399'
    else:
        c.execute('SELECT color, dev_only FROM custom_titles WHERE LOWER(name) = ?', (low_t,))
        ct = c.fetchone()
        if ct:
            chosen_color = sanitize_color(ct['color'], '#60a5fa')
            c.execute(
                'SELECT 1 FROM user_titles WHERE LOWER(username) = LOWER(?) AND LOWER(title_name) = ?',
                (u['username'], low_t),
            )
            granted = bool(c.fetchone())
            if granted or (ct['dev_only'] and role == 'dev') or (not ct['dev_only'] and role in ('dev', 'admin')):
                allowed = True

    if not allowed:
        conn.close()
        return jsonify({'error': 'You do not have access to that title.'}), 403

    c.execute(
        'UPDATE users SET active_title = ?, active_title_color = ? WHERE id = ?',
        (title_name, chosen_color, session['user_id']),
    )
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'active_title': title_name, 'active_title_color': chosen_color})


@app.route('/api/titles/create', methods=['POST'])
def create_title():
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    role = normalize_role(caller['username'], caller['is_dev'], caller['role']) if caller else 'user'
    if role not in ('dev', 'admin'):
        conn.close()
        return jsonify({'error': 'Administrator or Developer privileges required.'}), 403

    data = request.get_json(silent=True) or {}
    name = str(data.get('name', '')).strip()[:40]
    desc = str(data.get('description', '')).strip()[:120]
    color = sanitize_color(data.get('color'), '#60a5fa')
    dev_only = 1 if data.get('dev_only') else 0

    if not name:
        conn.close()
        return jsonify({'error': 'Title name is required.'}), 400

    try:
        c.execute(
            'INSERT INTO custom_titles (name, description, color, dev_only, created_by) VALUES (?, ?, ?, ?, ?)',
            (name, desc, color, dev_only, caller['username']),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({'error': 'A title with that name already exists.'}), 400

    conn.close()
    return jsonify({'success': True, 'state': get_current_state(include_messages=False, include_admin=True)})


@app.route('/api/titles/grant', methods=['POST'])
def grant_title():
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    role = normalize_role(caller['username'], caller['is_dev'], caller['role']) if caller else 'user'
    if role not in ('dev', 'admin'):
        conn.close()
        return jsonify({'error': 'Administrator or Developer privileges required.'}), 403

    data = request.get_json(silent=True) or {}
    target_user = str(data.get('username', '')).strip()
    title_name = str(data.get('title_name', '')).strip()

    c.execute('SELECT username FROM users WHERE LOWER(username) = LOWER(?)', (target_user,))
    t_row = c.fetchone()
    c.execute('SELECT name, dev_only FROM custom_titles WHERE LOWER(name) = LOWER(?)', (title_name,))
    ct_row = c.fetchone()

    if not t_row or not ct_row:
        conn.close()
        return jsonify({'error': 'User or custom title not found.'}), 404

    if ct_row['dev_only'] and role != 'dev':
        conn.close()
        return jsonify({'error': 'Only Developers can grant dev-only titles.'}), 403

    c.execute(
        'INSERT OR IGNORE INTO user_titles (username, title_name) VALUES (?, ?)',
        (t_row['username'], ct_row['name']),
    )
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'state': get_current_state(include_messages=False, include_admin=True)})


@app.route('/api/click', methods=['POST'])
def add_click():
    data = request.get_json(silent=True) or {}

    conn = get_db()
    c = conn.cursor()

    c.execute('SELECT upgrade_level, last_upgrader, rebirth_count, crit_boost, confetti_id FROM game_state WHERE id = 1')
    gs = c.fetchone()
    upgrade_level = gs['upgrade_level'] or 0
    rebirth_count = gs['rebirth_count'] or 0
    frenzy_info = get_frenzy_info(c)

    per_level = 1 + rebirth_count
    base_power = 1 + upgrade_level * per_level
    frenzy_mult = frenzy_info['multiplier'] if frenzy_info['active'] else 1
    max_batch = 80 * base_power * 5 * frenzy_mult

    try:
        raw_amount = int(data.get('amount', 1))
    except (ValueError, TypeError):
        raw_amount = 1

    amount = min(max(raw_amount, 1), max_batch)

    c.execute('UPDATE counter SET count = count + ? WHERE id = 1', (amount,))
    user_clicks = None
    user_rebirths = 0
    if 'user_id' in session:
        c.execute('UPDATE users SET clicks = clicks + ? WHERE id = ?', (amount, session['user_id']))
        c.execute('SELECT clicks, rebirths FROM users WHERE id = ?', (session['user_id'],))
        ur = c.fetchone()
        if ur:
            user_clicks = ur['clicks']
            user_rebirths = ur['rebirths'] or 0

    c.execute('SELECT count FROM counter WHERE id = 1')
    global_count = c.fetchone()['count']

    conn.commit()
    conn.close()
    return jsonify({
        'light': True,
        'global_count': global_count,
        'user_clicks': user_clicks,
        'user_rebirths': user_rebirths,
        'crit_boost': bool(gs['crit_boost']),
        'confetti_id': gs['confetti_id'] or 0,
        'frenzy': frenzy_info,
        'upgrade': {
            'level': upgrade_level,
            'per_level': per_level,
            'power': base_power,
            'cost': get_upgrade_cost(upgrade_level),
            'last_upgrader': gs['last_upgrader'] or '',
            'rebirth_count': rebirth_count,
            'rebirth_cost': get_rebirth_cost(rebirth_count),
        },
    })


@app.route('/api/upgrade', methods=['POST'])
def buy_upgrade():
    if 'user_id' not in session:
        return jsonify({'error': 'Log in to purchase global upgrades!'}), 403

    conn = get_db()
    c = conn.cursor()
    try:
        c.execute('BEGIN IMMEDIATE')
        c.execute('SELECT username, clicks FROM users WHERE id = ?', (session['user_id'],))
        user = c.fetchone()
        if not user:
            conn.rollback()
            conn.close()
            return jsonify({'error': 'User not found.'}), 403

        c.execute('SELECT upgrade_level FROM game_state WHERE id = 1')
        level = c.fetchone()['upgrade_level'] or 0
        cost = get_upgrade_cost(level)

        if user['clicks'] < cost:
            conn.rollback()
            conn.close()
            return jsonify({'error': f'You need {cost:,} personal clicks for this upgrade.'}), 400

        c.execute('UPDATE users SET clicks = clicks - ? WHERE id = ?', (cost, session['user_id']))
        c.execute(
            'UPDATE game_state SET upgrade_level = ?, last_upgrader = ? WHERE id = 1',
            (level + 1, user['username']),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        conn.close()
        return jsonify({'error': 'Could not process upgrade.'}), 500

    conn.close()
    return jsonify({'success': True, 'state': get_current_state(include_messages=False, include_admin=False)})


@app.route('/api/rebirth', methods=['POST'])
def do_rebirth():
    if 'user_id' not in session:
        return jsonify({'error': 'Log in to Rebirth!'}), 403

    conn = get_db()
    c = conn.cursor()
    try:
        c.execute('BEGIN IMMEDIATE')
        c.execute('SELECT id, username, clicks FROM users WHERE id = ?', (session['user_id'],))
        user = c.fetchone()
        if not user:
            conn.rollback()
            conn.close()
            return jsonify({'error': 'User not found.'}), 403

        c.execute('SELECT rebirth_count FROM game_state WHERE id = 1')
        rebirth_count = c.fetchone()['rebirth_count'] or 0
        cost = get_rebirth_cost(rebirth_count)

        if user['clicks'] < cost:
            conn.rollback()
            conn.close()
            return jsonify({'error': f'You need {cost:,} personal clicks to Rebirth.'}), 400

        new_rebirth_count = rebirth_count + 1
        c.execute('UPDATE counter SET count = 0 WHERE id = 1')
        c.execute('UPDATE users SET clicks = 0')
        c.execute('UPDATE users SET rebirths = COALESCE(rebirths, 0) + 1 WHERE id = ?', (user['id'],))
        c.execute(
            'UPDATE game_state SET rebirth_count = ?, upgrade_level = 0, last_upgrader = ? WHERE id = 1',
            (new_rebirth_count, f"{user['username']} (Rebirth #{new_rebirth_count})"),
        )
        c.execute(
            'INSERT INTO messages (thread_id, username, content) VALUES (1, ?, ?)',
            (
                '[SERVER]',
                f"✨ {user['username']} triggered REBIRTH #{new_rebirth_count}! Global & player clicks reset; Global Upgrades now grant +{1 + new_rebirth_count}/click per level!",
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        conn.close()
        return jsonify({'error': 'Could not process Rebirth.'}), 500

    conn.close()
    return jsonify({'success': True, 'state': get_current_state(include_messages=True, include_admin=False)})


@app.route('/api/chat', methods=['POST'])
def post_chat():
    conn = get_db()
    c = conn.cursor()
    user = get_caller_row(c)
    if not user:
        conn.close()
        return jsonify({'error': 'You must be logged in to chat.'}), 403

    data = request.get_json() or {}
    content = str(data.get('content', '')).strip()
    image_url = str(data.get('image_url', '')).strip()
    reply_to_id = data.get('reply_to_id')
    try:
        thread_id = int(data.get('thread_id', 1))
    except (ValueError, TypeError):
        thread_id = 1

    if not is_safe_image_url(image_url):
        conn.close()
        return jsonify({'error': 'Invalid or oversized image.'}), 400

    if not content and not image_url:
        conn.close()
        return jsonify({'error': 'Message cannot be empty.'}), 400
    if len(content) > 400:
        conn.close()
        return jsonify({'error': 'Message too long (max 400 chars).'}), 400

    role = normalize_role(user['username'], user['is_dev'], user['role'])

    c.execute('SELECT id, name, kind FROM threads WHERE id = ?', (thread_id,))
    t_row = c.fetchone()
    if not t_row:
        conn.close()
        return jsonify({'error': 'Thread not found.'}), 404

    if t_row['kind'] == 'announcement':
        if role not in ('dev', 'admin'):
            conn.close()
            return jsonify({'error': 'Only Developers and Administrators can post announcements.'}), 403
    elif t_row['kind'] == 'private':
        if not user_can_access_thread(c, t_row, user['username']):
            conn.close()
            return jsonify({'error': 'You do not have access to this private thread.'}), 403
    else:
        c.execute('SELECT chat_locked FROM game_state WHERE id = 1')
        if c.fetchone()['chat_locked'] and role == 'user':
            conn.close()
            return jsonify({'error': 'Chat is currently locked.'}), 403

    r_id = None
    r_user = None
    r_content = None
    if reply_to_id is not None:
        try:
            c.execute(
                'SELECT id, username, content FROM messages WHERE id = ? AND COALESCE(thread_id, 1) = ?',
                (int(reply_to_id), thread_id),
            )
            orig = c.fetchone()
            if orig:
                r_id = orig['id']
                r_user = orig['username']
                r_content = orig['content'][:80]
        except (ValueError, TypeError):
            pass

    BAD_WORDS = {'fuck', 'shit', 'bitch', 'asshole', 'bastard', 'cunt', 'nigger', 'faggot'}
    tokens = set(re.findall(r"[a-zA-Z']+", content.lower()))
    flagged = sorted(tokens.intersection(BAD_WORDS))
    if flagged:
        c.execute(
            'INSERT INTO moderation_flags (username, content, reason, created_at) VALUES (?, ?, ?, ?)',
            (user['username'], content, 'Matched prohibited language: ' + ', '.join(flagged), time.time()),
        )
        conn.commit()
        conn.close()
        return jsonify({'error': 'Your message was held by the chat moderator for review.'}), 400

    active_title = (user['active_title'] or '').strip()[:40]
    active_title_color = sanitize_color(user['active_title_color'], '#60a5fa')
    c.execute(
        '''
        INSERT INTO messages (thread_id, username, user_title, user_title_color, content, image_url, reply_to_id, reply_to_user, reply_to_content)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''',
        (thread_id, user['username'], active_title, active_title_color, content, image_url, r_id, r_user, r_content),
    )
    new_id = c.lastrowid

    preview = content or '[Shared an image]'
    now_notif_ts = time.time()
    notif_rows = []
    if t_row['kind'] == 'announcement':
        c.execute('UPDATE game_state SET announcement = ? WHERE id = 1', (preview[:160],))
        c.execute('SELECT username FROM users WHERE LOWER(username) != LOWER(?)', (user['username'],))
        for u in c.fetchall():
            notif_rows.append((
                u['username'], 'announcement', f"📢 Announcement from {user['username']}"[:140],
                preview[:240], user['username'], 'announcement', str(thread_id), 0, now_notif_ts
            ))
    else:
        raw_mentions = set(m.lower() for m in MENTION_RE.findall(content))
        if 'everyone' in raw_mentions and role in ('dev', 'admin') and t_row['kind'] == 'main':
            c.execute('SELECT username FROM users WHERE LOWER(username) != LOWER(?)', (user['username'],))
            for u in c.fetchall():
                notif_rows.append((
                    u['username'], 'mention', f"{user['username']} mentioned @everyone in #{t_row['name']}"[:140],
                    preview[:240], user['username'], 'thread', str(thread_id), 0, now_notif_ts
                ))
        elif raw_mentions:
            notified = set()
            for m_low in raw_mentions:
                if m_low == 'everyone' or m_low == user['username'].lower():
                    continue
                if t_row['kind'] == 'private':
                    c.execute(
                        'SELECT username FROM thread_members WHERE thread_id = ? AND LOWER(username) = ?',
                        (thread_id, m_low),
                    )
                else:
                    c.execute('SELECT username FROM users WHERE LOWER(username) = ?', (m_low,))
                target = c.fetchone()
                if target and target['username'].lower() not in notified:
                    notified.add(target['username'].lower())
                    notif_rows.append((
                        target['username'], 'mention', f"{user['username']} mentioned you in #{t_row['name']}"[:140],
                        preview[:240], user['username'], 'thread', str(thread_id), 0, now_notif_ts
                    ))

    if notif_rows:
        c.executemany(
            'INSERT INTO notifications (username, type, title, body, sender, ref_type, ref_id, is_read, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            notif_rows,
        )

    if new_id % 10 == 0:
        c.execute(
            '''
            DELETE FROM messages
            WHERE thread_id = ?
              AND id NOT IN (SELECT id FROM messages WHERE thread_id = ? ORDER BY id DESC LIMIT 200)
            ''',
            (thread_id, thread_id),
        )
    conn.commit()
    msgs = fetch_messages_with_reactions(c, thread_id=thread_id, after_id=max(0, new_id - 10), limit=20)
    conn.close()

    return jsonify({'success': True, 'id': new_id, 'thread_id': thread_id, 'messages': msgs})


@app.route('/api/dev', methods=['POST'])
def dev_tools():
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)

    if not caller:
        conn.close()
        return jsonify({'error': 'Unauthorized.'}), 403

    role = normalize_role(caller['username'], caller['is_dev'], caller['role'])
    if role not in ('dev', 'admin', 'mod'):
        conn.close()
        return jsonify({'error': 'Unauthorized.'}), 403

    data = request.get_json(silent=True) or {}
    action = data.get('action')

    if action == 'delete_message':
        try:
            msg_id = int(data.get('message_id', 0))
        except (ValueError, TypeError):
            conn.close()
            return jsonify({'error': 'Invalid message ID.'}), 400
        try:
            thread_id = int(data.get('thread_id', 1))
        except (ValueError, TypeError):
            thread_id = 1

        c.execute('DELETE FROM message_reactions WHERE message_id = ?', (msg_id,))
        c.execute('DELETE FROM messages WHERE id = ?', (msg_id,))
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'state': get_current_state(include_messages=True, include_admin=(role in ('dev', 'admin')), thread_id=thread_id)})

    if role not in ('dev', 'admin'):
        conn.close()
        return jsonify({'error': 'Administrator or Developer privileges required for this action.'}), 403

    if action == 'set_announcement':
        text = str(data.get('text', '')).strip()[:160]
        c.execute('UPDATE game_state SET announcement = ? WHERE id = 1', (text,))
        if text:
            c.execute(
                'INSERT INTO messages (thread_id, username, user_title, user_title_color, content) VALUES (2, ?, ?, ?, ?)',
                (caller['username'], caller['active_title'] or '', sanitize_color(caller['active_title_color'], '#60a5fa'), text),
            )
            now_n = time.time()
            c.execute('SELECT username FROM users WHERE LOWER(username) != LOWER(?)', (caller['username'],))
            notif_rows = [
                (
                    u['username'], 'announcement', f"📢 Announcement from {caller['username']}"[:140],
                    text[:240], caller['username'], 'announcement', '2', 0, now_n
                )
                for u in c.fetchall()
            ]
            if notif_rows:
                c.executemany(
                    'INSERT INTO notifications (username, type, title, body, sender, ref_type, ref_id, is_read, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    notif_rows,
                )
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'state': get_current_state(include_messages=False, include_admin=True)})

    if action == 'start_frenzy':
        now_ts = time.time()
        frenzy_info = get_frenzy_info(c)
        if frenzy_info['active']:
            conn.close()
            return jsonify({'error': 'A Frenzy is already active!'}), 400

        if frenzy_info['cooldown_remaining'] > 0:
            conn.close()
            return jsonify({'error': f"Frenzy is on cooldown for {frenzy_info['cooldown_remaining']}s."}), 400

        try:
            duration = min(max(int(data.get('duration', 180)), 30), 300)
            multiplier = min(max(int(data.get('multiplier', 3)), 2), 5)
        except (ValueError, TypeError):
            conn.close()
            return jsonify({'error': 'Invalid frenzy parameters.'}), 400

        cooldown_secs = {2: 10 * 60, 3: 30 * 60, 4: 45 * 60, 5: 60 * 60}.get(multiplier, 30 * 60)
        c.execute(
            '''
            UPDATE game_state
            SET frenzy_until = ?, frenzy_mult = ?, frenzy_cooldown_until = ?,
                frenzy_started_by = ?, suppressed_hour_key = ''
            WHERE id = 1
            ''',
            (now_ts + duration, multiplier, now_ts + duration + cooldown_secs, caller['username']),
        )
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'state': get_current_state(include_messages=False, include_admin=True)})

    if action == 'stop_frenzy':
        now_ts = time.time()
        hour_key = datetime.now().strftime('%Y-%m-%d-%H')
        c.execute('SELECT frenzy_cooldown_until FROM game_state WHERE id = 1')
        cur_cd = c.fetchone()['frenzy_cooldown_until'] or 0
        new_cd = max(cur_cd, now_ts + 45)
        c.execute(
            '''
            UPDATE game_state
            SET frenzy_until = 0, frenzy_cooldown_until = ?, frenzy_started_by = '', suppressed_hour_key = ?
            WHERE id = 1
            ''',
            (new_cd, hour_key),
        )
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'state': get_current_state(include_messages=False, include_admin=True)})

    if action == 'modify_global_clicks':
        mode = data.get('mode')
        try:
            amount = int(data.get('amount', 0))
        except (ValueError, TypeError):
            conn.close()
            return jsonify({'error': 'Invalid global click amount.'}), 400

        if amount < 0 or (mode != 'set' and amount <= 0):
            conn.close()
            return jsonify({'error': 'Amount must be positive.'}), 400

        if mode == 'add':
            c.execute('UPDATE counter SET count = count + ? WHERE id = 1', (amount,))
        elif mode == 'remove':
            c.execute('UPDATE counter SET count = MAX(0, count - ?) WHERE id = 1', (amount,))
        elif mode == 'set':
            c.execute('UPDATE counter SET count = ? WHERE id = 1', (amount,))
        else:
            conn.close()
            return jsonify({'error': 'Invalid mode.'}), 400

        conn.commit()
        conn.close()
        return jsonify({'success': True, 'state': get_current_state(include_messages=False, include_admin=True)})

    target_username = str(data.get('username', '')).strip()
    if action in ('add_clicks', 'remove_clicks', 'set_clicks'):
        if not target_username:
            conn.close()
            return jsonify({'error': 'Target username is required.'}), 400
        try:
            amount = int(data.get('amount', 0))
        except (ValueError, TypeError):
            conn.close()
            return jsonify({'error': 'Invalid click amount.'}), 400

        if amount < 0 or (action != 'set_clicks' and amount <= 0):
            conn.close()
            return jsonify({'error': 'Click amount must be greater than 0.'}), 400

        c.execute('SELECT id, clicks FROM users WHERE LOWER(username) = LOWER(?)', (target_username,))
        target = c.fetchone()
        if not target:
            conn.close()
            return jsonify({'error': f'User "{target_username}" not found.'}), 404

        if action == 'add_clicks':
            c.execute('UPDATE users SET clicks = clicks + ? WHERE id = ?', (amount, target['id']))
            c.execute('UPDATE counter SET count = count + ? WHERE id = 1', (amount,))
        elif action == 'remove_clicks':
            removed = min(amount, target['clicks'])
            c.execute('UPDATE users SET clicks = clicks - ? WHERE id = ?', (removed, target['id']))
            c.execute('UPDATE counter SET count = MAX(0, count - ?) WHERE id = 1', (removed,))
        elif action == 'set_clicks':
            diff = amount - target['clicks']
            c.execute('UPDATE users SET clicks = ? WHERE id = ?', (amount, target['id']))
            c.execute('UPDATE counter SET count = MAX(0, count + ?) WHERE id = 1', (diff,))

        conn.commit()
        conn.close()
        return jsonify({'success': True, 'state': get_current_state(include_messages=False, include_admin=True)})

    if role != 'dev':
        conn.close()
        return jsonify({'error': 'Developer privileges required for this action.'}), 403

    if action == 'set_role':
        new_role = str(data.get('role', 'user')).strip().lower()
        if new_role not in ALLOWED_ROLES:
            conn.close()
            return jsonify({'error': 'Invalid role.'}), 400
        if not target_username:
            conn.close()
            return jsonify({'error': 'Target username is required.'}), 400
        if target_username.lower() in ELDER_DEVS:
            conn.close()
            return jsonify({'error': 'Core developers cannot be modified.'}), 400

        c.execute('SELECT id FROM users WHERE LOWER(username) = LOWER(?)', (target_username,))
        target = c.fetchone()
        if not target:
            conn.close()
            return jsonify({'error': f'User "{target_username}" not found.'}), 404

        c.execute(
            'UPDATE users SET role = ?, is_dev = ? WHERE id = ?',
            (new_role, 1 if new_role == 'dev' else 0, target['id']),
        )
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'state': get_current_state(include_messages=False, include_admin=True)})

    if action == 'set_upgrade_level':
        try:
            level = min(max(int(data.get('level', 0)), 0), 500)
        except (ValueError, TypeError):
            conn.close()
            return jsonify({'error': 'Invalid upgrade level.'}), 400

        c.execute(
            'UPDATE game_state SET upgrade_level = ?, last_upgrader = ? WHERE id = 1',
            (level, f"{caller['username']} (Dev)"),
        )
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'state': get_current_state(include_messages=False, include_admin=True)})

    if action == 'trigger_confetti':
        c.execute('UPDATE game_state SET confetti_id = COALESCE(confetti_id, 0) + 1 WHERE id = 1')
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'state': get_current_state(include_messages=False, include_admin=True)})

    if action == 'toggle_crit_boost':
        c.execute('UPDATE game_state SET crit_boost = CASE WHEN crit_boost = 1 THEN 0 ELSE 1 END WHERE id = 1')
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'state': get_current_state(include_messages=False, include_admin=True)})

    if action == 'toggle_chat_lock':
        c.execute('UPDATE game_state SET chat_locked = CASE WHEN chat_locked = 1 THEN 0 ELSE 1 END WHERE id = 1')
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'state': get_current_state(include_messages=False, include_admin=True)})

    if action == 'clear_chat':
        c.execute('DELETE FROM message_reactions')
        c.execute('DELETE FROM messages')
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'state': get_current_state(include_messages=True, include_admin=True)})

    if action == 'system_chat':
        content = str(data.get('content', '')).strip()[:180]
        if not content:
            conn.close()
            return jsonify({'error': 'System message cannot be empty.'}), 400
        c.execute('INSERT INTO messages (thread_id, username, content) VALUES (1, ?, ?)', ('[SERVER]', content))
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'state': get_current_state(include_messages=True, include_admin=True)})

    if action == 'unban_user':
        if not target_username:
            conn.close()
            return jsonify({'error': 'Target username is required.'}), 400
        c.execute('DELETE FROM banned_users WHERE LOWER(username) = LOWER(?)', (target_username,))
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'state': get_current_state(include_messages=False, include_admin=True)})

    if action in ('ban_user', 'delete_user'):
        if not target_username:
            conn.close()
            return jsonify({'error': 'Target username is required.'}), 400
        if target_username.lower() == caller['username'].lower() or target_username.lower() in ELDER_DEVS:
            conn.close()
            return jsonify({'error': 'You cannot ban or delete yourself or a core developer.'}), 400

        c.execute('SELECT id, username, clicks FROM users WHERE LOWER(username) = LOWER(?)', (target_username,))
        target = c.fetchone()
        if not target:
            conn.close()
            return jsonify({'error': 'User not found.'}), 404

        c.execute('UPDATE counter SET count = MAX(0, count - ?) WHERE id = 1', (target['clicks'],))
        c.execute('DELETE FROM poll_votes WHERE LOWER(username) = LOWER(?)', (target['username'],))
        c.execute('DELETE FROM thread_members WHERE LOWER(username) = LOWER(?)', (target['username'],))
        c.execute('DELETE FROM notifications WHERE LOWER(username) = LOWER(?)', (target['username'],))
        c.execute('DELETE FROM users WHERE id = ?', (target['id'],))
        if action == 'ban_user':
            c.execute('INSERT OR IGNORE INTO banned_users(username) VALUES(?)', (target['username'],))
            c.execute('UPDATE moderation_flags SET reviewed = 1 WHERE LOWER(username) = LOWER(?)', (target['username'],))
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'state': get_current_state(include_messages=False, include_admin=True)})

    conn.close()
    return jsonify({'error': 'Invalid dev action.'}), 400


@app.route('/api/presence', methods=['GET', 'POST'])
def presence_api():
    if 'user_id' not in session:
        return jsonify({'users': []})
    conn = get_db()
    c = conn.cursor()
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        status = data.get('status', 'online')
        if status not in ('online', 'idle', 'offline'):
            status = 'online'
        c.execute('SELECT username FROM users WHERE id=?', (session['user_id'],))
        u = c.fetchone()
        if u:
            c.execute(
                'INSERT INTO presence(username,status,updated_at) VALUES(?,?,?) ON CONFLICT(username) DO UPDATE SET status=excluded.status,updated_at=excluded.updated_at',
                (u['username'], status, time.time()),
            )
        conn.commit()
        conn.close()
        return jsonify({'success': True})
    now_ts = time.time()
    c.execute('''
        SELECT u.username,
               CASE WHEN p.updated_at > ? THEN p.status ELSE 'offline' END AS status
        FROM users u
        LEFT JOIN presence p ON LOWER(u.username) = LOWER(p.username)
        ORDER BY u.username ASC
    ''', (now_ts - 90,))
    users = [{'username': r['username'], 'status': r['status']} for r in c.fetchall()]
    conn.close()
    return jsonify({'users': users})


@app.route('/api/typing', methods=['GET', 'POST'])
def typing_api():
    if 'user_id' not in session:
        return jsonify({'users': []})
    conn = get_db()
    c = conn.cursor()
    c.execute('SELECT username FROM users WHERE id=?', (session['user_id'],))
    u = c.fetchone()
    thread_key = str((request.get_json(silent=True) or {}).get('thread_key') or request.args.get('thread_key') or 'thread:1')[:60]
    if request.method == 'POST' and u:
        data = request.get_json(silent=True) or {}
        if data.get('typing'):
            c.execute(
                'INSERT INTO typing_status(username,thread_key,updated_at) VALUES(?,?,?) ON CONFLICT(username) DO UPDATE SET thread_key=excluded.thread_key,updated_at=excluded.updated_at',
                (u['username'], thread_key, time.time()),
            )
        else:
            c.execute('DELETE FROM typing_status WHERE LOWER(username)=LOWER(?)', (u['username'],))
        conn.commit()
    c.execute('SELECT username FROM typing_status WHERE updated_at>? AND thread_key=?', (time.time() - 4, thread_key))
    names = [r['username'] for r in c.fetchall()]
    conn.close()
    return jsonify({'users': names})


@app.route('/api/react', methods=['POST'])
def react_api():
    if 'user_id' not in session:
        return jsonify({'error': 'Login required.'}), 403
    data = request.get_json(silent=True) or {}
    mid = data.get('message_id')
    emoji = data.get('emoji')
    if emoji not in ('👍', '❤️', '😂', '🎉', '😮'):
        return jsonify({'error': 'Invalid reaction.'}), 400
    conn = get_db()
    c = conn.cursor()
    u = get_caller_row(c)
    if not u:
        conn.close()
        return jsonify({'error': 'User not found.'}), 403
    c.execute('SELECT COALESCE(thread_id, 1) AS thread_id FROM messages WHERE id=?', (mid,))
    m_row = c.fetchone()
    if not m_row:
        conn.close()
        return jsonify({'error': 'Message not found.'}), 404
    c.execute('SELECT id, kind FROM threads WHERE id=?', (m_row['thread_id'],))
    t_row = c.fetchone()
    if not user_can_access_thread(c, t_row, u['username']):
        conn.close()
        return jsonify({'error': 'Access denied.'}), 403
    c.execute('INSERT OR IGNORE INTO message_reactions(message_id,username,emoji) VALUES(?,?,?)', (mid, u['username'], emoji))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


@app.route('/api/dm', methods=['GET', 'POST'])
def dm_api():
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    if not caller:
        conn.close()
        return jsonify({'error': 'Login required.'}), 403
    me = caller['username']
    if request.method == 'POST':
        d = request.get_json(silent=True) or {}
        target = str(d.get('to', '')).strip()
        content = str(d.get('content', '')).strip()
        c.execute('SELECT username FROM users WHERE LOWER(username)=LOWER(?)', (target,))
        t_row = c.fetchone()
        if not t_row or t_row['username'].lower() == me.lower():
            conn.close()
            return jsonify({'error': 'Invalid recipient.'}), 400
        if not content or len(content) > 500:
            conn.close()
            return jsonify({'error': 'Message must be 1-500 characters.'}), 400
        c.execute(
            'INSERT INTO private_messages(sender,recipient,content,created_at) VALUES(?,?,?,?)',
            (me, t_row['username'], content, time.time()),
        )
        conn.commit()
        conn.close()
        return jsonify({'success': True})
    target = request.args.get('with', '').strip()
    c.execute(
        '''
        SELECT id, sender, recipient, content, created_at
        FROM private_messages
        WHERE (LOWER(sender)=LOWER(?) AND LOWER(recipient)=LOWER(?))
           OR (LOWER(sender)=LOWER(?) AND LOWER(recipient)=LOWER(?))
        ORDER BY id DESC LIMIT 100
        ''',
        (me, target, target, me),
    )
    rows = [dict(r) for r in c.fetchall()]
    rows.reverse()
    conn.close()
    return jsonify({'messages': rows})


@app.route('/api/warnings', methods=['GET'])
def warnings_api():
    if 'user_id' not in session:
        return jsonify({'warning': None})
    conn = get_db()
    c = conn.cursor()
    u = get_caller_row(c)
    if not u:
        conn.close()
        return jsonify({'warning': None})
    c.execute('SELECT id,description,created_at FROM warnings WHERE LOWER(username)=LOWER(?) AND acknowledged=0 ORDER BY id DESC LIMIT 1', (u['username'],))
    row = c.fetchone()
    conn.close()
    return jsonify({'warning': dict(row) if row else None})


@app.route('/api/warnings/ack', methods=['POST'])
def warning_ack():
    if 'user_id' not in session:
        return jsonify({'error': 'Login required.'}), 403
    d = request.get_json(silent=True) or {}
    conn = get_db()
    c = conn.cursor()
    u = get_caller_row(c)
    if not u:
        conn.close()
        return jsonify({'error': 'Login required.'}), 403
    c.execute('UPDATE warnings SET acknowledged=1 WHERE id=? AND LOWER(username)=LOWER(?)', (d.get('id'), u['username']))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


@app.route('/api/warnings/create', methods=['POST'])
def warning_create():
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    role = normalize_role(caller['username'], caller['is_dev'], caller['role']) if caller else 'user'
    if role not in ('dev', 'admin', 'mod'):
        conn.close()
        return jsonify({'error': 'Staff access required.'}), 403
    d = request.get_json(silent=True) or {}
    target = str(d.get('username', '')).strip()
    desc = str(d.get('description', '')).strip()[:1000]
    c.execute('SELECT username FROM users WHERE LOWER(username)=LOWER(?)', (target,))
    t_row = c.fetchone()
    if not t_row or not desc:
        conn.close()
        return jsonify({'error': 'A valid user and warning description are required.'}), 400
    c.execute('INSERT INTO warnings(username,description,created_by,created_at) VALUES(?,?,?,?)', (t_row['username'], desc, caller['username'], time.time()))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


@app.route('/api/moderation/flags', methods=['GET'])
def moderation_flags():
    conn = get_db()
    c = conn.cursor()
    u = get_caller_row(c)
    role = normalize_role(u['username'], u['is_dev'], u['role']) if u else 'user'
    if role not in ('dev', 'admin', 'mod'):
        conn.close()
        return jsonify({'error': 'Staff access required.'}), 403
    c.execute('SELECT id,username,content,reason,created_at FROM moderation_flags WHERE reviewed=0 ORDER BY id DESC LIMIT 100')
    rows = [dict(r) for r in c.fetchall()]
    conn.close()
    return jsonify({'flags': rows})


@app.route('/api/moderation/flags/<int:flag_id>/review', methods=['POST'])
def review_moderation_flag(flag_id):
    conn = get_db()
    c = conn.cursor()
    u = get_caller_row(c)
    role = normalize_role(u['username'], u['is_dev'], u['role']) if u else 'user'
    if role not in ('dev', 'admin', 'mod'):
        conn.close()
        return jsonify({'error': 'Staff access required.'}), 403
    c.execute('UPDATE moderation_flags SET reviewed=1 WHERE id=?', (flag_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


@app.route('/api/moderation/flags/<int:flag_id>/ban', methods=['POST'])
def ban_from_moderation_flag(flag_id):
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    role = normalize_role(caller['username'], caller['is_dev'], caller['role']) if caller else 'user'
    if role != 'dev':
        conn.close()
        return jsonify({'error': 'Developer privileges required to ban users.'}), 403

    c.execute('SELECT id, username FROM moderation_flags WHERE id = ?', (flag_id,))
    flag = c.fetchone()
    if not flag:
        conn.close()
        return jsonify({'error': 'Moderation item not found.'}), 404

    target_username = (flag['username'] or '').strip()
    if target_username.lower() == caller['username'].lower() or target_username.lower() in ELDER_DEVS:
        conn.close()
        return jsonify({'error': 'You cannot ban yourself or a core developer.'}), 400

    c.execute('SELECT id, username, clicks FROM users WHERE LOWER(username) = LOWER(?)', (target_username,))
    target = c.fetchone()
    if target:
        c.execute('UPDATE counter SET count = MAX(0, count - ?) WHERE id = 1', (target['clicks'],))
        c.execute('DELETE FROM poll_votes WHERE LOWER(username) = LOWER(?)', (target['username'],))
        c.execute('DELETE FROM thread_members WHERE LOWER(username) = LOWER(?)', (target['username'],))
        c.execute('DELETE FROM notifications WHERE LOWER(username) = LOWER(?)', (target['username'],))
        c.execute('DELETE FROM users WHERE id = ?', (target['id'],))
        c.execute('INSERT OR IGNORE INTO banned_users(username) VALUES(?)', (target['username'],))
    elif target_username and target_username.lower() != 'unknown':
        c.execute('INSERT OR IGNORE INTO banned_users(username) VALUES(?)', (target_username,))

    c.execute('UPDATE moderation_flags SET reviewed = 1 WHERE id = ? OR LOWER(username) = LOWER(?)', (flag_id, target_username))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'state': get_current_state(include_messages=False, include_admin=True)})


@app.route('/api/profiles', methods=['GET'])
def list_profiles():
    conn = get_db()
    c = conn.cursor()
    c.execute('''
        SELECT username, clicks, rebirths, is_dev, role,
               COALESCE(active_title, '') AS active_title,
               COALESCE(active_title_color, '#60a5fa') AS active_title_color,
               COALESCE(pfp_url, '') AS pfp_url,
               COALESCE(NULLIF(status_emoji, ''), '⚡') AS status_emoji,
               COALESCE(bio, '') AS bio
        FROM users
        ORDER BY clicks DESC, rebirths DESC, username ASC
        LIMIT 200
    ''')
    profiles = [
        {
            'username': r['username'],
            'clicks': r['clicks'] or 0,
            'rebirths': r['rebirths'] or 0,
            'role': normalize_role(r['username'], r['is_dev'], r['role']),
            'active_title': r['active_title'] or '',
            'active_title_color': sanitize_color(r['active_title_color'], '#60a5fa'),
            'pfp_url': r['pfp_url'] if is_safe_image_url(r['pfp_url'] or '') else '',
            'status_emoji': r['status_emoji'] or '⚡',
            'bio': r['bio'] or '',
        }
        for r in c.fetchall()
    ]
    conn.close()
    return jsonify({'profiles': profiles})


@app.route('/api/profiles/me', methods=['POST'])
def update_my_profile():
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    if not caller:
        conn.close()
        return jsonify({'error': 'Login required to customize your profile.'}), 403

    data = request.get_json(silent=True) or {}
    pfp_url = str(data.get('pfp_url', '')).strip()
    status_emoji = str(data.get('status_emoji', '⚡')).strip()[:12] or '⚡'
    bio = str(data.get('bio', '')).strip()[:240]

    if not is_safe_image_url(pfp_url):
        conn.close()
        return jsonify({'error': 'Invalid or oversized profile picture.'}), 400

    c.execute(
        'UPDATE users SET pfp_url = ?, status_emoji = ?, bio = ? WHERE id = ?',
        (pfp_url, status_emoji, bio, caller['id']),
    )
    c.execute('UPDATE game_state SET avatar_rev = COALESCE(avatar_rev, 1) + 1 WHERE id = 1')
    conn.commit()
    conn.close()
    return jsonify({
        'success': True,
        'state': get_current_state(include_messages=False, include_admin=False),
    })


@app.route('/api/polls', methods=['GET', 'POST'])
def polls_api():
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    caller_name = caller['username'] if caller else None

    if request.method == 'POST':
        if not caller:
            conn.close()
            return jsonify({'error': 'Login required.'}), 403
        role = normalize_role(caller['username'], caller['is_dev'], caller['role'])
        if role not in ('dev', 'admin', 'mod'):
            conn.close()
            return jsonify({'error': 'Only Developers, Administrators, and Moderators can create polls.'}), 403

        data = request.get_json(silent=True) or {}
        question = str(data.get('question', '')).strip()[:160]
        raw_opts = data.get('options') or []
        if isinstance(raw_opts, str):
            raw_opts = [x.strip() for x in raw_opts.split('\n') if x.strip()]
        options = [str(o).strip()[:60] for o in raw_opts if str(o).strip()][:6]

        try:
            thread_id = int(data.get('thread_id', 1))
        except (ValueError, TypeError):
            thread_id = 1

        if not question:
            conn.close()
            return jsonify({'error': 'Poll question is required.'}), 400
        if len(options) < 2:
            conn.close()
            return jsonify({'error': 'Please provide at least 2 poll options.'}), 400

        c.execute('SELECT id, name, kind FROM threads WHERE id = ?', (thread_id,))
        t_row = c.fetchone()
        if not t_row or not user_can_access_thread(c, t_row, caller['username']):
            conn.close()
            return jsonify({'error': 'Target thread not found or inaccessible.'}), 403
        if t_row['kind'] == 'announcement' and role not in ('dev', 'admin'):
            thread_id = 1
            c.execute('SELECT id, name, kind FROM threads WHERE id = 1')
            t_row = c.fetchone()

        now_ts = time.time()
        c.execute(
            'INSERT INTO polls (thread_id, question, created_by, is_closed, created_at) VALUES (?, ?, ?, 0, ?)',
            (thread_id, question, caller['username'], now_ts),
        )
        poll_id = c.lastrowid
        for idx, opt_label in enumerate(options):
            c.execute(
                'INSERT INTO poll_options (poll_id, label, sort_order) VALUES (?, ?, ?)',
                (poll_id, opt_label, idx),
            )

        active_title = (caller['active_title'] or '').strip()[:40]
        active_title_color = sanitize_color(caller['active_title_color'], '#60a5fa')
        c.execute(
            '''
            INSERT INTO messages (thread_id, username, user_title, user_title_color, content, poll_id)
            VALUES (?, ?, ?, ?, ?, ?)
            ''',
            (thread_id, caller['username'], active_title, active_title_color, f'📊 Poll Notification: {question}', poll_id),
        )

        if t_row['kind'] == 'private':
            c.execute('SELECT username FROM thread_members WHERE thread_id = ?', (thread_id,))
            recipients = [r['username'] for r in c.fetchall()]
        else:
            c.execute('SELECT username FROM users')
            recipients = [r['username'] for r in c.fetchall()]

        notif_rows = [
            (
                uname, 'poll', f"📊 New Poll from {caller['username']}"[:140],
                question[:240], caller['username'], 'poll', str(poll_id), 0, now_ts
            )
            for uname in recipients
            if uname.lower() != caller['username'].lower()
        ]
        if notif_rows:
            c.executemany(
                'INSERT INTO notifications (username, type, title, body, sender, ref_type, ref_id, is_read, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                notif_rows,
            )

        conn.commit()
        poll_obj = fetch_poll_details(c, poll_id, caller['username'])
        msgs = fetch_messages_with_reactions(c, thread_id=thread_id, after_id=None, limit=80)
        conn.close()
        return jsonify({'success': True, 'poll': poll_obj, 'thread_id': thread_id, 'messages': msgs})

    c.execute('SELECT id, thread_id FROM polls ORDER BY id DESC LIMIT 40')
    poll_rows = c.fetchall()
    out = []
    for pr in poll_rows:
        c.execute('SELECT id, kind FROM threads WHERE id = ?', (pr['thread_id'],))
        t_row = c.fetchone()
        if t_row and user_can_access_thread(c, t_row, caller_name):
            detail = fetch_poll_details(c, pr['id'], caller_name)
            if detail:
                out.append(detail)
    conn.close()
    return jsonify({'polls': out})


@app.route('/api/polls/<int:poll_id>', methods=['GET'])
def get_single_poll(poll_id):
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    caller_name = caller['username'] if caller else None

    poll_obj = fetch_poll_details(c, poll_id, caller_name)
    if not poll_obj:
        conn.close()
        return jsonify({'error': 'Poll not found.'}), 404

    c.execute('SELECT id, kind FROM threads WHERE id = ?', (poll_obj['thread_id'],))
    t_row = c.fetchone()
    if t_row and not user_can_access_thread(c, t_row, caller_name):
        conn.close()
        return jsonify({'error': 'Access denied to this private thread poll.'}), 403

    conn.close()
    return jsonify({'poll': poll_obj})


@app.route('/api/polls/<int:poll_id>/vote', methods=['POST'])
def vote_poll(poll_id):
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    if not caller:
        conn.close()
        return jsonify({'error': 'Log in to vote on polls.'}), 403

    c.execute('SELECT id, thread_id, is_closed FROM polls WHERE id = ?', (poll_id,))
    p = c.fetchone()
    if not p:
        conn.close()
        return jsonify({'error': 'Poll not found.'}), 404

    c.execute('SELECT id, kind FROM threads WHERE id = ?', (p['thread_id'],))
    t_row = c.fetchone()
    if t_row and not user_can_access_thread(c, t_row, caller['username']):
        conn.close()
        return jsonify({'error': 'Access denied.'}), 403

    if p['is_closed']:
        conn.close()
        return jsonify({'error': 'This poll is closed.'}), 400

    data = request.get_json(silent=True) or {}
    try:
        option_id = int(data.get('option_id', 0))
    except (ValueError, TypeError):
        option_id = 0

    c.execute('SELECT id FROM poll_options WHERE id = ? AND poll_id = ?', (option_id, poll_id))
    if not c.fetchone():
        conn.close()
        return jsonify({'error': 'Invalid poll option.'}), 400

    c.execute(
        '''
        INSERT INTO poll_votes (poll_id, username, option_id, voted_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(poll_id, username) DO UPDATE SET option_id = excluded.option_id, voted_at = excluded.voted_at
        ''',
        (poll_id, caller['username'], option_id, time.time()),
    )
    conn.commit()
    poll_obj = fetch_poll_details(c, poll_id, caller['username'])
    conn.close()
    return jsonify({'success': True, 'poll': poll_obj})


@app.route('/api/polls/<int:poll_id>/close', methods=['POST'])
def close_poll(poll_id):
    conn = get_db()
    c = conn.cursor()
    caller = get_caller_row(c)
    if not caller:
        conn.close()
        return jsonify({'error': 'Unauthorized.'}), 403
    role = normalize_role(caller['username'], caller['is_dev'], caller['role'])
    if role not in ('dev', 'admin', 'mod'):
        conn.close()
        return jsonify({'error': 'Staff privileges required to close polls.'}), 403

    c.execute('SELECT id, is_closed FROM polls WHERE id = ?', (poll_id,))
    p = c.fetchone()
    if not p:
        conn.close()
        return jsonify({'error': 'Poll not found.'}), 404

    next_closed = 0 if p['is_closed'] else 1
    c.execute('UPDATE polls SET is_closed = ? WHERE id = ?', (next_closed, poll_id))
    conn.commit()
    poll_obj = fetch_poll_details(c, poll_id, caller['username'])
    conn.close()
    return jsonify({'success': True, 'poll': poll_obj})


if __name__ == '__main__':
    app.run(debug=True)
