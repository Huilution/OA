# -*- coding: utf-8 -*-
"""
Tassem v5.0 企业智能办公平台
- WebSocket实时通讯
- 组织架构与部门权限
- 文件密级与回收站
- 审批工作流
- 企业知识库RAG
- 日常动态
- 个人中心
- 审计日志
- PWA支持
"""
import os
import sqlite3
import uuid
import json
import time
import re
from datetime import datetime, timedelta
from functools import wraps
from werkzeug.security import generate_password_hash, check_password_hash
from flask import Flask, render_template, request, redirect, url_for, session, send_file, jsonify, abort, Response, stream_with_context, send_from_directory

try:
    from flask_socketio import SocketIO, emit, join_room, leave_room
    SOCKETIO_AVAILABLE = True
except ImportError:
    SOCKETIO_AVAILABLE = False

# ===================== 基础配置 =====================
# 支持环境变量配置，便于部署到Zeabur等平台
BASE_DIR = os.environ.get("TASSEM_DATA_DIR", r"F:\TassemData" if os.name == 'nt' else os.path.join(os.path.expanduser("~"), "TassemData"))
os.makedirs(BASE_DIR, exist_ok=True)
DB_PATH = os.path.join(BASE_DIR, "tassem.db")
FILE_STORE = os.path.join(BASE_DIR, "files")
CHAT_FILE_STORE = os.path.join(BASE_DIR, "chat_files")
AVATAR_STORE = os.path.join(BASE_DIR, "avatars")
FEED_FILE_STORE = os.path.join(BASE_DIR, "feed_files")
os.makedirs(FILE_STORE, exist_ok=True)
os.makedirs(CHAT_FILE_STORE, exist_ok=True)
os.makedirs(AVATAR_STORE, exist_ok=True)
os.makedirs(FEED_FILE_STORE, exist_ok=True)

app = Flask(__name__, static_folder='static', static_url_path='/static')
app.secret_key = os.environ.get("TASSEM_SECRET_KEY", "tassem_v5_secret_key_2026")
app.config['MAX_CONTENT_LENGTH'] = 100 * 1024 * 1024  # 100MB

# ===================== 性能优化：静态资源缓存 & 响应头 =====================
@app.after_request
def add_performance_headers(response):
    """为静态资源添加长缓存，动态资源添加防缓存头"""
    path = request.path
    # 静态资源长缓存（7天）
    if path.startswith('/static/') or path.startswith('/avatar/') or path.startswith('/feed/file/') or path.startswith('/file/raw/'):
        response.headers['Cache-Control'] = 'public, max-age=604800'  # 7天
        response.headers['Expires'] = 'Thu, 31 Dec 2099 23:59:59 GMT'
    # PWA相关文件缓存1小时
    elif path in ('/sw.js', '/manifest.json'):
        response.headers['Cache-Control'] = 'public, max-age=3600'
    # API和动态页面不缓存
    elif path.startswith('/api/') or path.endswith('.html') or path == '/':
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        response.headers['Pragma'] = 'no-cache'
    # 安全头
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    return response

# 启用gzip压缩（如果有flask-compress则使用，否则手动实现简单压缩）
try:
    from flask_compress import Compress
    Compress(app)
except ImportError:
    # 简单的gzip压缩中间件
    import gzip
    from io import BytesIO
    @app.after_request
    def gzip_response(response):
        if response.direct_passthrough or response.status_code >= 400:
            return response
        accept_encoding = request.headers.get('Accept-Encoding', '')
        if 'gzip' not in accept_encoding.lower():
            return response
        content_type = response.content_type or ''
        # 只压缩文本类响应
        if not any(ct in content_type for ct in ['text/', 'application/json', 'application/javascript', 'application/xml', 'image/svg+xml']):
            return response
        try:
            gzip_buffer = BytesIO()
            gzip_file = gzip.GzipFile(mode='wb', compresslevel=6, fileobj=gzip_buffer)
            gzip_file.write(response.get_data())
            gzip_file.close()
            response.set_data(gzip_buffer.getvalue())
            response.headers['Content-Encoding'] = 'gzip'
            response.headers['Content-Length'] = len(response.get_data())
        except Exception:
            pass
        return response

if SOCKETIO_AVAILABLE:
    socketio = SocketIO(app, cors_allowed_origins="*", async_mode='threading')
else:
    socketio = None

# 智谱大模型配置
ZHIPU_API_KEY = "1a7d90f19b4c4020a135ed5f3e96bbde.YqFzTFVFozBiwFYB"
ZHIPU_MODEL = "glm-4.7-flash"

# 角色权限等级
ROLE_LEVEL = {
    "普通员工": 1,
    "部门主管": 2,
    "中层领导": 3,
    "高层领导": 4,
    "超级管理员": 5
}

# 文件密级
SECURITY_LEVEL = {
    "普通": 1,
    "重要": 2,
    "秘密": 3,
    "机密": 4
}

# 在线超时时间（秒）
ONLINE_TIMEOUT = 300

def is_user_online(last_active_str):
    """判断用户是否在线（5分钟内活跃）"""
    if not last_active_str:
        return False
    try:
        last_active = datetime.strptime(last_active_str, "%Y-%m-%d %H:%M:%S")
        diff = (datetime.now() - last_active).total_seconds()
        return diff < ONLINE_TIMEOUT
    except:
        return False

# ===================== 数据库 =====================
def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")  # WAL模式，并发性能提升
    conn.execute("PRAGMA busy_timeout=30000")  # 等待锁释放30秒
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA cache_size=-64000")  # 64MB缓存
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA temp_store=MEMORY")
    return conn

def init_db():
    conn = get_db()
    c = conn.cursor()

    # 用户表（增加部门、头像、工号等字段）
    c.execute('''CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        password TEXT NOT NULL,
        real_name TEXT,
        role TEXT DEFAULT '普通员工',
        department_id INTEGER,
        job_number TEXT,
        position TEXT,
        gender TEXT,
        phone TEXT,
        email TEXT,
        avatar TEXT,
        status INTEGER DEFAULT 1,
        is_approved INTEGER DEFAULT 0,
        create_time TEXT,
        last_active TEXT,
        FOREIGN KEY (department_id) REFERENCES departments(id)
    )''')

    # 部门表
    c.execute('''CREATE TABLE IF NOT EXISTS departments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        parent_id INTEGER,
        description TEXT,
        manager_id INTEGER,
        create_time TEXT,
        FOREIGN KEY (parent_id) REFERENCES departments(id)
    )''')

    # 文件夹表（增加部门、密级、创建者）
    c.execute('''CREATE TABLE IF NOT EXISTS folders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        parent_id INTEGER,
        department_id INTEGER,
        security_level TEXT DEFAULT '普通',
        allowed_user_ids TEXT,
        creator_id INTEGER,
        create_time TEXT,
        is_deleted INTEGER DEFAULT 0,
        delete_time TEXT,
        FOREIGN KEY (parent_id) REFERENCES folders(id),
        FOREIGN KEY (department_id) REFERENCES departments(id)
    )''')

    # 文件表（增加密级、部门、回收站）
    c.execute('''CREATE TABLE IF NOT EXISTS files (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        filename TEXT NOT NULL,
        stored_name TEXT NOT NULL,
        folder_id INTEGER,
        department_id INTEGER,
        security_level TEXT DEFAULT '普通',
        allowed_user_ids TEXT,
        uploader_id INTEGER,
        file_size INTEGER,
        file_type TEXT,
        upload_time TEXT,
        is_deleted INTEGER DEFAULT 0,
        delete_time TEXT,
        FOREIGN KEY (folder_id) REFERENCES folders(id),
        FOREIGN KEY (department_id) REFERENCES departments(id)
    )''')

    # 回收站
    c.execute('''CREATE TABLE IF NOT EXISTS recycle_bin (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_type TEXT NOT NULL,
        item_id INTEGER NOT NULL,
        item_name TEXT,
        deleter_id INTEGER,
        delete_time TEXT,
        restore_time TEXT
    )''')

    # 消息表
    c.execute('''CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sender_id INTEGER NOT NULL,
        receiver_id INTEGER NOT NULL,
        content TEXT,
        msg_type TEXT DEFAULT 'text',
        file_name TEXT,
        file_size INTEGER,
        is_read INTEGER DEFAULT 0,
        send_time TEXT NOT NULL,
        FOREIGN KEY (sender_id) REFERENCES users(id),
        FOREIGN KEY (receiver_id) REFERENCES users(id)
    )''')

    # 群相关表
    c.execute('''CREATE TABLE IF NOT EXISTS groups (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        creator_id INTEGER,
        is_system INTEGER DEFAULT 0,
        create_time TEXT,
        FOREIGN KEY (creator_id) REFERENCES users(id)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS group_members (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        join_time TEXT,
        UNIQUE(group_id, user_id),
        FOREIGN KEY (group_id) REFERENCES groups(id),
        FOREIGN KEY (user_id) REFERENCES users(id)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS group_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id INTEGER NOT NULL,
        sender_id INTEGER NOT NULL,
        content TEXT,
        msg_type TEXT DEFAULT 'text',
        file_name TEXT,
        file_size INTEGER,
        send_time TEXT NOT NULL,
        FOREIGN KEY (group_id) REFERENCES groups(id),
        FOREIGN KEY (sender_id) REFERENCES users(id)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS group_message_read (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        last_read_id INTEGER DEFAULT 0,
        read_time TEXT NOT NULL
    )''')

    # 通知
    c.execute('''CREATE TABLE IF NOT EXISTS notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        content TEXT,
        priority TEXT DEFAULT '日常',
        publisher_id INTEGER,
        publish_time TEXT,
        FOREIGN KEY (publisher_id) REFERENCES users(id)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS notification_read (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        notification_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        read_time TEXT,
        UNIQUE(notification_id, user_id)
    )''')

    # 审批
    c.execute('''CREATE TABLE IF NOT EXISTS applications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        applicant_id INTEGER NOT NULL,
        app_type TEXT NOT NULL,
        title TEXT NOT NULL,
        content TEXT,
        status TEXT DEFAULT 'pending',
        current_step INTEGER DEFAULT 0,
        apply_time TEXT,
        finish_time TEXT,
        FOREIGN KEY (applicant_id) REFERENCES users(id)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS approval_records (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        application_id INTEGER NOT NULL,
        approver_id INTEGER NOT NULL,
        step INTEGER,
        action TEXT,
        comment TEXT,
        approve_time TEXT,
        FOREIGN KEY (application_id) REFERENCES applications(id),
        FOREIGN KEY (approver_id) REFERENCES users(id)
    )''')

    # 项目进度
    c.execute('''CREATE TABLE IF NOT EXISTS project_progress (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_name TEXT NOT NULL,
        progress_content TEXT,
        reporter_id INTEGER,
        permission_level INTEGER DEFAULT 1,
        department_id INTEGER,
        report_time TEXT,
        FOREIGN KEY (reporter_id) REFERENCES users(id),
        FOREIGN KEY (department_id) REFERENCES departments(id)
    )''')

    # 任务
    c.execute('''CREATE TABLE IF NOT EXISTS tasks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        content TEXT,
        creator_id INTEGER NOT NULL,
        assignee_id INTEGER,
        status TEXT DEFAULT 'pending',
        deadline TEXT,
        create_time TEXT,
        update_time TEXT,
        FOREIGN KEY (creator_id) REFERENCES users(id),
        FOREIGN KEY (assignee_id) REFERENCES users(id)
    )''')
    # 迁移：为旧表添加deadline字段
    try:
        c.execute("ALTER TABLE tasks ADD COLUMN deadline TEXT")
    except sqlite3.OperationalError:
        pass  # 字段已存在

    # AI对话历史
    c.execute('''CREATE TABLE IF NOT EXISTS ai_chat_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        create_time TEXT
    )''')

    # 知识库
    c.execute('''CREATE TABLE IF NOT EXISTS knowledge_bases (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        description TEXT,
        creator_id INTEGER,
        create_time TEXT
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS knowledge_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kb_id INTEGER NOT NULL,
        question TEXT NOT NULL,
        answer TEXT NOT NULL,
        match_type TEXT DEFAULT 'fuzzy',
        tags TEXT,
        creator_id INTEGER,
        create_time TEXT,
        FOREIGN KEY (kb_id) REFERENCES knowledge_bases(id)
    )''')

    # 日常动态
    c.execute('''CREATE TABLE IF NOT EXISTS feeds (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        content TEXT,
        images TEXT,
        files TEXT,
        create_time TEXT,
        FOREIGN KEY (user_id) REFERENCES users(id)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS feed_likes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        feed_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        create_time TEXT,
        UNIQUE(feed_id, user_id)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS feed_comments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        feed_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        content TEXT NOT NULL,
        create_time TEXT,
        FOREIGN KEY (feed_id) REFERENCES feeds(id),
        FOREIGN KEY (user_id) REFERENCES users(id)
    )''')

    # 审计日志
    c.execute('''CREATE TABLE IF NOT EXISTS check_ins (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        check_date TEXT NOT NULL,
        check_in_time TEXT,
        check_out_time TEXT,
        status TEXT DEFAULT 'normal',
        note TEXT DEFAULT '',
        create_time TEXT
    )''')
    
    c.execute('''CREATE TABLE IF NOT EXISTS audit_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        username TEXT,
        action TEXT NOT NULL,
        target TEXT,
        detail TEXT,
        ip_address TEXT,
        create_time TEXT
    )''')

    # 密码重置申请
    c.execute('''CREATE TABLE IF NOT EXISTS password_resets (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        reason TEXT,
        status TEXT DEFAULT 'pending',
        new_password_hash TEXT,
        apply_time TEXT,
        handle_time TEXT,
        handler_id INTEGER,
        FOREIGN KEY (user_id) REFERENCES users(id)
    )''')

    # 信息修改申请
    c.execute('''CREATE TABLE IF NOT EXISTS info_change_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        field_name TEXT NOT NULL,
        old_value TEXT,
        new_value TEXT NOT NULL,
        status TEXT DEFAULT 'pending',
        apply_time TEXT,
        handle_time TEXT,
        handler_id INTEGER,
        FOREIGN KEY (user_id) REFERENCES users(id)
    )''')

    # 默认超管
    admin = c.execute("SELECT * FROM users WHERE username=?", ("tassem",)).fetchone()
    if not admin:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        c.execute("INSERT INTO users (username, password, real_name, role, is_approved, create_time) VALUES (?,?,?,?,?,?)",
                  ("tassem", generate_password_hash("abc123456"), "超级管理员", "超级管理员", 1, now))
        # 默认部门
        c.execute("INSERT INTO departments (name, parent_id, description, create_time) VALUES (?,?,?,?)",
                  ("总公司", None, "公司总部", now))
        # 默认全员群
        admin_id = c.lastrowid
        c.execute("INSERT INTO groups (name, creator_id, is_system, create_time) VALUES (?,?,?,?)",
                  ("团队广场", admin_id, 1, now))
        group_id = c.lastrowid
        c.execute("INSERT INTO group_members (group_id, user_id, join_time) VALUES (?,?,?)",
                  (group_id, admin_id, now))

    # 置顶聊天
    c.execute("CREATE TABLE IF NOT EXISTS pinned_chats (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, chat_type TEXT NOT NULL, target_id INTEGER NOT NULL, pin_time TEXT, UNIQUE(user_id, chat_type, target_id))")

    # 项目主表（v5.2.0重构）
    c.execute("CREATE TABLE IF NOT EXISTS projects (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, description TEXT, creator_id INTEGER NOT NULL, department_id INTEGER, permission_level INTEGER DEFAULT 1, status TEXT DEFAULT 'active', create_time TEXT, FOREIGN KEY (creator_id) REFERENCES users(id))")

    # 项目进度批注
    c.execute("CREATE TABLE IF NOT EXISTS progress_comments (id INTEGER PRIMARY KEY AUTOINCREMENT, progress_id INTEGER NOT NULL, user_id INTEGER NOT NULL, content TEXT NOT NULL, create_time TEXT, FOREIGN KEY (progress_id) REFERENCES project_progress(id), FOREIGN KEY (user_id) REFERENCES users(id))")

    # 为groups表添加owner_id（群主）
    try:
        c.execute("ALTER TABLE groups ADD COLUMN owner_id INTEGER DEFAULT 0")
    except:
        pass

    # 为password_resets表添加temp_password
    try:
        c.execute("ALTER TABLE password_resets ADD COLUMN temp_password TEXT DEFAULT ''")
    except:
        pass

    # 为project_progress添加project_id
    try:
        c.execute("ALTER TABLE project_progress ADD COLUMN project_id INTEGER DEFAULT 0")
    except:
        pass

    # 为applications添加department_id
    try:
        c.execute("ALTER TABLE applications ADD COLUMN department_id INTEGER DEFAULT 0")
    except:
        pass

    # 审批人配置表（支持按职位选择多个审批人）
    c.execute('''CREATE TABLE IF NOT EXISTS application_approvers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        application_id INTEGER NOT NULL,
        approver_id INTEGER NOT NULL,
        approver_level INTEGER NOT NULL,
        status TEXT DEFAULT 'pending',
        approve_time TEXT,
        comment TEXT,
        UNIQUE(application_id, approver_id, approver_level),
        FOREIGN KEY (application_id) REFERENCES applications(id),
        FOREIGN KEY (approver_id) REFERENCES users(id)
    )''')

    # 为approval_records添加approver_name和approver_role字段
    try:
        c.execute("ALTER TABLE approval_records ADD COLUMN approver_name TEXT DEFAULT ''")
    except:
        pass
    try:
        c.execute("ALTER TABLE approval_records ADD COLUMN approver_role TEXT DEFAULT ''")
    except:
        pass

    # 为applications添加approvers_json字段（存储审批人配置快照）
    try:
        c.execute("ALTER TABLE applications ADD COLUMN approvers_json TEXT DEFAULT ''")
    except:
        pass

    conn.commit()
    conn.close()

init_db()

def migrate_db():
    """自动迁移旧数据库，补全缺失的列"""
    conn = get_db()
    c = conn.cursor()
    
    # 检查并补全users表缺失列
    try:
        existing_cols = [row[1] for row in c.execute("PRAGMA table_info(users)").fetchall()]
        
        # 旧版字段迁移：password_hash -> password
        if 'password_hash' in existing_cols:
            if 'password' not in existing_cols:
                try:
                    c.execute("ALTER TABLE users ADD COLUMN password TEXT NOT NULL DEFAULT ''")
                    print("  [√] 已添加password字段")
                except Exception as e:
                    print(f"  [!] 添加password字段失败: {e}")
            # 强制同步：如果password为空，从password_hash复制
            try:
                result = c.execute("SELECT COUNT(*) FROM users WHERE password='' OR password IS NULL").fetchone()
                if result[0] > 0:
                    c.execute("UPDATE users SET password = password_hash WHERE password='' OR password IS NULL")
                    print(f"  [√] 已从password_hash同步 {result[0]} 条密码数据")
            except Exception as e:
                print(f"  [!] 密码同步失败: {e}")
            # 重建users表，移除password_hash字段（解决NOT NULL约束导致注册失败的问题）
            try:
                # 获取当前所有字段（排除password_hash）
                cols_to_keep = [col for col in existing_cols if col != 'password_hash']
                cols_str = ', '.join(cols_to_keep)
                # 开始事务
                c.execute("BEGIN TRANSACTION")
                # 创建新表（使用标准结构）
                c.execute('''CREATE TABLE IF NOT EXISTS users_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    password TEXT NOT NULL,
                    real_name TEXT,
                    role TEXT DEFAULT '普通员工',
                    department_id INTEGER,
                    job_number TEXT,
                    position TEXT,
                    gender TEXT,
                    phone TEXT,
                    email TEXT,
                    avatar TEXT,
                    status INTEGER DEFAULT 1,
                    is_approved INTEGER DEFAULT 0,
                    create_time TEXT,
                    last_active TEXT,
                    is_admin INTEGER DEFAULT 0,
                    is_deleted INTEGER DEFAULT 0,
                    FOREIGN KEY (department_id) REFERENCES departments(id)
                )''')
                # 复制数据（只复制两表共有的字段）
                new_cols = [row[1] for row in c.execute("PRAGMA table_info(users_new)").fetchall()]
                common_cols = [col for col in cols_to_keep if col in new_cols]
                common_str = ', '.join(common_cols)
                c.execute(f"INSERT INTO users_new ({common_str}) SELECT {common_str} FROM users")
                # 删除旧表，重命名新表
                c.execute("DROP TABLE users")
                c.execute("ALTER TABLE users_new RENAME TO users")
                c.execute("COMMIT")
                print("  [√] 已重建users表，移除password_hash字段")
            except Exception as e:
                c.execute("ROLLBACK")
                print(f"  [!] 重建users表失败: {e}")
        
        # 旧版status字段迁移：status(已通过/待审批) -> is_approved
        if 'status' in existing_cols:
            if 'is_approved' not in existing_cols:
                try:
                    c.execute("ALTER TABLE users ADD COLUMN is_approved INTEGER DEFAULT 1")
                    print("  [√] 已添加is_approved字段")
                except Exception as e:
                    print(f"  [!] 添加is_approved字段失败: {e}")
            # 同步审核状态
            try:
                c.execute("UPDATE users SET is_approved = CASE WHEN status='已通过' THEN 1 ELSE 0 END WHERE is_approved IS NULL")
                print("  [√] 已同步审核状态")
            except Exception as e:
                print(f"  [!] 审核状态同步失败: {e}")
        
        needed_cols = {
            'department_id': 'INTEGER',
            'job_number': 'TEXT',
            'position': 'TEXT',
            'gender': 'TEXT',
            'phone': 'TEXT',
            'email': 'TEXT',
            'avatar': 'TEXT',
            'is_approved': 'INTEGER DEFAULT 1',
            'last_active': 'TEXT',
            'real_name': 'TEXT',
            'status': 'INTEGER DEFAULT 1',
            'create_time': 'TEXT',
            'password': 'TEXT NOT NULL DEFAULT ""'
        }
        for col, col_type in needed_cols.items():
            if col not in existing_cols:
                try:
                    c.execute(f"ALTER TABLE users ADD COLUMN {col} {col_type}")
                except:
                    pass
        # 所有旧用户默认设为已通过审核
        try:
            c.execute("UPDATE users SET is_approved=1 WHERE is_approved IS NULL OR is_approved=0")
        except:
            pass
        # 确保超管账号存在且可用
        admin = c.execute("SELECT * FROM users WHERE username=?", ("tassem",)).fetchone()
        if not admin:
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            hashed_pwd = generate_password_hash("abc123456")
            if 'password_hash' in existing_cols:
                c.execute("INSERT INTO users (username, password, password_hash, real_name, role, is_approved, create_time) VALUES (?,?,?,?,?,?,?)",
                          ("tassem", hashed_pwd, hashed_pwd, "超级管理员", "超级管理员", 1, now))
            else:
                c.execute("INSERT INTO users (username, password, real_name, role, is_approved, create_time) VALUES (?,?,?,?,?,?)",
                          ("tassem", hashed_pwd, "超级管理员", "超级管理员", 1, now))
            print("  [√] 已创建默认超管账号")
        else:
            # 确保超管已通过且角色正确
            c.execute("UPDATE users SET is_approved=1, role='超级管理员' WHERE username=?", ("tassem",))
            # 如果超管密码为空，重置为默认密码
            admin_pwd = ""
            try:
                admin_pwd = admin["password"]
            except:
                try:
                    admin_pwd = admin["password_hash"]
                except:
                    pass
            if not admin_pwd:
                c.execute("UPDATE users SET password=? WHERE username=?", (generate_password_hash("abc123456"), "tassem"))
                print("  [√] 超管密码为空，已重置为默认密码")
    except Exception as e:
        print(f"[迁移] users表处理失败: {e}")
    
    # 检查并补全folders表缺失列
    try:
        existing_cols = [row[1] for row in c.execute("PRAGMA table_info(folders)").fetchall()]
        needed_cols = {
            'department_id': 'INTEGER',
            'security_level': "TEXT DEFAULT '普通'",
            'allowed_user_ids': 'TEXT',
            'creator_id': 'INTEGER',
            'is_deleted': 'INTEGER DEFAULT 0',
            'delete_time': 'TEXT'
        }
        for col, col_type in needed_cols.items():
            if col not in existing_cols:
                try:
                    c.execute(f"ALTER TABLE folders ADD COLUMN {col} {col_type}")
                except:
                    pass
    except:
        pass
    
    # 检查并补全files表缺失列
    try:
        existing_cols = [row[1] for row in c.execute("PRAGMA table_info(files)").fetchall()]
        needed_cols = {
            'department_id': 'INTEGER',
            'security_level': "TEXT DEFAULT '普通'",
            'allowed_user_ids': 'TEXT',
            'uploader_id': 'INTEGER',
            'file_type': 'TEXT',
            'is_deleted': 'INTEGER DEFAULT 0',
            'delete_time': 'TEXT'
        }
        for col, col_type in needed_cols.items():
            if col not in existing_cols:
                try:
                    c.execute(f"ALTER TABLE files ADD COLUMN {col} {col_type}")
                except:
                    pass
    except:
        pass
    
    # 检查并补全notifications表缺失列
    try:
        existing_cols = [row[1] for row in c.execute("PRAGMA table_info(notifications)").fetchall()]
        if 'priority' not in existing_cols:
            try:
                c.execute("ALTER TABLE notifications ADD COLUMN priority TEXT DEFAULT '日常'")
            except:
                pass
    except:
        pass
    
    # 检查并补全group_message_read表缺失列
    try:
        existing_cols = [row[1] for row in c.execute("PRAGMA table_info(group_message_read)").fetchall()]
        if 'last_read_id' not in existing_cols:
            try:
                c.execute("ALTER TABLE group_message_read ADD COLUMN last_read_id INTEGER DEFAULT 0")
                c.execute("ALTER TABLE group_message_read ADD COLUMN group_id INTEGER DEFAULT 0")
                print("  [√] 已添加group_message_read表缺失字段")
            except Exception as e:
                print(f"  [!] group_message_read表迁移失败: {e}")
    except:
        pass
    
    # 迁移applications表（旧版字段名 -> 新版字段名）
    try:
        existing_cols = [row[1] for row in c.execute("PRAGMA table_info(applications)").fetchall()]
        migrated = False
        if 'apply_type' in existing_cols and 'app_type' not in existing_cols:
            c.execute("ALTER TABLE applications ADD COLUMN app_type TEXT DEFAULT ''")
            c.execute("UPDATE applications SET app_type = apply_type")
            migrated = True
        if 'current_approve_level' in existing_cols and 'current_step' not in existing_cols:
            c.execute("ALTER TABLE applications ADD COLUMN current_step INTEGER DEFAULT 0")
            c.execute("UPDATE applications SET current_step = current_approve_level - 2")
            migrated = True
        if 'create_time' in existing_cols and 'apply_time' not in existing_cols:
            c.execute("ALTER TABLE applications ADD COLUMN apply_time TEXT")
            c.execute("UPDATE applications SET apply_time = create_time")
            migrated = True
        if 'status' in existing_cols:
            c.execute("UPDATE applications SET status = 'pending' WHERE status = '待审批'")
            c.execute("UPDATE applications SET status = 'approved' WHERE status = '已通过'")
            c.execute("UPDATE applications SET status = 'rejected' WHERE status = '已拒绝'")
            migrated = True
        if 'content' not in existing_cols:
            c.execute("ALTER TABLE applications ADD COLUMN content TEXT")
        if 'finish_time' not in existing_cols:
            c.execute("ALTER TABLE applications ADD COLUMN finish_time TEXT")
        if migrated:
            print("  [√] 已迁移applications表（兼容旧版字段）")
    except Exception as e:
        print(f"  [!] applications表迁移失败: {e}")
    
    # 迁移files表（旧版字段名 -> 新版字段名）
    try:
        existing_cols = [row[1] for row in c.execute("PRAGMA table_info(files)").fetchall()]
        migrated = False
        if 'save_name' in existing_cols and 'stored_name' not in existing_cols:
            c.execute("ALTER TABLE files ADD COLUMN stored_name TEXT DEFAULT ''")
            c.execute("UPDATE files SET stored_name = save_name")
            migrated = True
        if 'original_name' in existing_cols and 'filename' not in existing_cols:
            c.execute("ALTER TABLE files ADD COLUMN filename TEXT DEFAULT ''")
            c.execute("UPDATE files SET filename = original_name")
            migrated = True
        if 'permission_level' in existing_cols and 'security_level' not in existing_cols:
            c.execute("ALTER TABLE files ADD COLUMN security_level TEXT DEFAULT '普通'")
            c.execute("UPDATE files SET security_level = CASE WHEN permission_level >= 3 THEN '秘密' WHEN permission_level >= 2 THEN '重要' ELSE '普通' END")
            migrated = True
        for col in ['department_id', 'allowed_user_ids', 'is_deleted', 'file_size', 'file_type', 'uploader_id', 'upload_time', 'folder_id']:
            if col not in existing_cols:
                default_val = "0" if col in ['department_id', 'is_deleted', 'file_size', 'uploader_id', 'folder_id'] else "''"
                col_type = "INTEGER" if default_val == "0" else "TEXT"
                try:
                    c.execute(f"ALTER TABLE files ADD COLUMN {col} {col_type} DEFAULT {default_val}")
                    migrated = True
                except:
                    pass
        c.execute("UPDATE files SET is_deleted = 0 WHERE is_deleted IS NULL")
        if migrated:
            print("  [√] 已迁移files表（兼容旧版字段，旧文件已恢复显示）")
    except Exception as e:
        print(f"  [!] files表迁移失败: {e}")
    
    # 迁移project_progress表
    try:
        existing_cols = [row[1] for row in c.execute("PRAGMA table_info(project_progress)").fetchall()]
        if 'department_id' not in existing_cols:
            c.execute("ALTER TABLE project_progress ADD COLUMN department_id INTEGER DEFAULT 0")
            print("  [√] 已添加project_progress表department_id字段")
    except:
        pass
    
    # 迁移users表：添加is_admin字段（多管理员支持）
    try:
        existing_cols = [row[1] for row in c.execute("PRAGMA table_info(users)").fetchall()]
        if 'is_admin' not in existing_cols:
            c.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER DEFAULT 0")
            print("  [√] 已添加is_admin字段（支持多管理员）")
        if 'is_deleted' not in existing_cols:
            c.execute("ALTER TABLE users ADD COLUMN is_deleted INTEGER DEFAULT 0")
            print("  [√] 已添加users表is_deleted字段（支持软删除账号）")
    except:
        pass
    
    # 确保默认部门存在
    try:
        dept = c.execute("SELECT * FROM departments WHERE id=1").fetchone()
        if not dept:
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            c.execute("INSERT INTO departments (name, parent_id, description, create_time) VALUES (?,?,?,?)",
                      ("总公司", None, "公司总部", now))
    except:
        pass
    
    # 检查approval_records表缺失列
    try:
        ar_cols = [row[1] for row in c.execute("PRAGMA table_info(approval_records)").fetchall()]
        if 'step' not in ar_cols:
            c.execute("ALTER TABLE approval_records ADD COLUMN step INTEGER DEFAULT 1")
        if 'action' not in ar_cols:
            c.execute("ALTER TABLE approval_records ADD COLUMN action TEXT DEFAULT ''")
        if 'comment' not in ar_cols:
            c.execute("ALTER TABLE approval_records ADD COLUMN comment TEXT DEFAULT ''")
        if 'approve_time' not in ar_cols:
            c.execute("ALTER TABLE approval_records ADD COLUMN approve_time TEXT DEFAULT ''")
        if 'approver_name' not in ar_cols:
            c.execute("ALTER TABLE approval_records ADD COLUMN approver_name TEXT DEFAULT ''")
        if 'approver_role' not in ar_cols:
            c.execute("ALTER TABLE approval_records ADD COLUMN approver_role TEXT DEFAULT ''")
    except Exception as e:
        print(f"  [!] approval_records迁移: {e}")
    
    # v5.2.0 新字段迁移
    # groups表owner_id
    try:
        g_cols = [row[1] for row in c.execute("PRAGMA table_info(groups)").fetchall()]
        if 'owner_id' not in g_cols:
            c.execute("ALTER TABLE groups ADD COLUMN owner_id INTEGER DEFAULT 0")
    except:
        pass
    # password_resets表temp_password
    try:
        pr_cols = [row[1] for row in c.execute("PRAGMA table_info(password_resets)").fetchall()]
        if 'temp_password' not in pr_cols:
            c.execute("ALTER TABLE password_resets ADD COLUMN temp_password TEXT DEFAULT ''")
    except:
        pass
    # project_progress表project_id
    try:
        pp_cols = [row[1] for row in c.execute("PRAGMA table_info(project_progress)").fetchall()]
        if 'project_id' not in pp_cols:
            c.execute("ALTER TABLE project_progress ADD COLUMN project_id INTEGER DEFAULT 0")
    except:
        pass
    # applications表department_id和approvers_json
    try:
        a_cols = [row[1] for row in c.execute("PRAGMA table_info(applications)").fetchall()]
        if 'department_id' not in a_cols:
            c.execute("ALTER TABLE applications ADD COLUMN department_id INTEGER DEFAULT 0")
        if 'approvers_json' not in a_cols:
            c.execute("ALTER TABLE applications ADD COLUMN approvers_json TEXT DEFAULT ''")
        # 旧版本字段名兼容：apply_type -> app_type
        if 'apply_type' in a_cols and 'app_type' not in a_cols:
            c.execute("ALTER TABLE applications RENAME COLUMN apply_type TO app_type")
    except:
        pass
    # approval_records表approver_name和approver_role
    try:
        ar_cols = [row[1] for row in c.execute("PRAGMA table_info(approval_records)").fetchall()]
        if 'approver_name' not in ar_cols:
            c.execute("ALTER TABLE approval_records ADD COLUMN approver_name TEXT DEFAULT ''")
        if 'approver_role' not in ar_cols:
            c.execute("ALTER TABLE approval_records ADD COLUMN approver_role TEXT DEFAULT ''")
    except:
        pass
    # application_approvers表（确保存在）
    try:
        c.execute('''CREATE TABLE IF NOT EXISTS application_approvers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            application_id INTEGER NOT NULL,
            approver_id INTEGER NOT NULL,
            approver_level INTEGER NOT NULL,
            status TEXT DEFAULT 'pending',
            approve_time TEXT,
            comment TEXT,
            UNIQUE(application_id, approver_id, approver_level)
        )''')
    except:
        pass
    # 新建缺失的表
    try:
        c.execute("CREATE TABLE IF NOT EXISTS pinned_chats (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, chat_type TEXT NOT NULL, target_id INTEGER NOT NULL, pin_time TEXT, UNIQUE(user_id, chat_type, target_id))")
    except:
        pass
    try:
        c.execute("CREATE TABLE IF NOT EXISTS projects (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, description TEXT, creator_id INTEGER NOT NULL, department_id INTEGER, permission_level INTEGER DEFAULT 1, status TEXT DEFAULT 'active', create_time TEXT, FOREIGN KEY (creator_id) REFERENCES users(id))")
    except:
        pass
    try:
        c.execute("CREATE TABLE IF NOT EXISTS progress_comments (id INTEGER PRIMARY KEY AUTOINCREMENT, progress_id INTEGER NOT NULL, user_id INTEGER NOT NULL, content TEXT NOT NULL, create_time TEXT, FOREIGN KEY (progress_id) REFERENCES project_progress(id), FOREIGN KEY (user_id) REFERENCES users(id))")
    except:
        pass

    # 创建索引，提升查询性能
    indexes = [
        ("idx_messages_receiver", "CREATE INDEX IF NOT EXISTS idx_messages_receiver ON messages(receiver_id, is_read)"),
        ("idx_messages_sender", "CREATE INDEX IF NOT EXISTS idx_messages_sender ON messages(sender_id)"),
        ("idx_group_messages_group", "CREATE INDEX IF NOT EXISTS idx_group_messages_group ON group_messages(group_id, id)"),
        ("idx_group_members_user", "CREATE INDEX IF NOT EXISTS idx_group_members_user ON group_members(user_id)"),
        ("idx_group_members_group", "CREATE INDEX IF NOT EXISTS idx_group_members_group ON group_members(group_id)"),
        ("idx_applications_applicant", "CREATE INDEX IF NOT EXISTS idx_applications_applicant ON applications(applicant_id)"),
        ("idx_applications_status", "CREATE INDEX IF NOT EXISTS idx_applications_status ON applications(status)"),
        ("idx_tasks_assignee", "CREATE INDEX IF NOT EXISTS idx_tasks_assignee ON tasks(assignee_id)"),
        ("idx_tasks_creator", "CREATE INDEX IF NOT EXISTS idx_tasks_creator ON tasks(creator_id)"),
        ("idx_approval_records_app", "CREATE INDEX IF NOT EXISTS idx_approval_records_app ON approval_records(application_id)"),
        ("idx_app_approvers_app", "CREATE INDEX IF NOT EXISTS idx_app_approvers_app ON application_approvers(application_id)"),
        ("idx_app_approvers_approver", "CREATE INDEX IF NOT EXISTS idx_app_approvers_approver ON application_approvers(approver_id, status)"),
        ("idx_password_resets_user", "CREATE INDEX IF NOT EXISTS idx_password_resets_user ON password_resets(user_id, status)"),
        ("idx_info_change_user", "CREATE INDEX IF NOT EXISTS idx_info_change_user ON info_change_requests(user_id, status)"),
        ("idx_audit_logs_time", "CREATE INDEX IF NOT EXISTS idx_audit_logs_time ON audit_logs(create_time)"),
        ("idx_notifications_priority", "CREATE INDEX IF NOT EXISTS idx_notifications_priority ON notifications(publish_time)"),
    ]
    for idx_name, idx_sql in indexes:
        try:
            c.execute(idx_sql)
        except Exception as e:
            print(f"  [!] 索引{idx_name}创建跳过: {e}")

    # 修复历史数据：统一application_approvers表的status值（approve->approved, reject->rejected）
    try:
        c.execute("UPDATE application_approvers SET status='approved' WHERE status='approve'")
        c.execute("UPDATE application_approvers SET status='rejected' WHERE status='reject'")
        if c.rowcount > 0:
            print(f"  [√] 已修复application_approvers表status值不一致问题")
    except Exception as e:
        print(f"  [!] status值修复跳过: {e}")

    # 知识库表添加启用状态字段
    try:
        c.execute("ALTER TABLE knowledge_bases ADD COLUMN is_enabled INTEGER DEFAULT 1")
        print(f"  [√] 已添加knowledge_bases.is_enabled字段")
    except Exception as e:
        pass

    # 知识条目表添加更新时间字段
    try:
        c.execute("ALTER TABLE knowledge_items ADD COLUMN update_time TEXT")
        print(f"  [√] 已添加knowledge_items.update_time字段")
    except Exception as e:
        pass

    # 日程表
    try:
        c.execute('''CREATE TABLE IF NOT EXISTS schedules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            description TEXT,
            start_time TEXT NOT NULL,
            end_time TEXT,
            location TEXT,
            type TEXT DEFAULT 'personal',
            is_all_day INTEGER DEFAULT 0,
            create_time TEXT
        )''')
        print(f"  [√] 已创建schedules表")
    except Exception as e:
        pass

    # 会议表
    try:
        c.execute('''CREATE TABLE IF NOT EXISTS meetings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            creator_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            description TEXT,
            start_time TEXT NOT NULL,
            end_time TEXT,
            location TEXT,
            status TEXT DEFAULT 'scheduled',
            create_time TEXT
        )''')
        print(f"  [√] 已创建meetings表")
    except Exception as e:
        pass

    # 会议参会人表
    try:
        c.execute('''CREATE TABLE IF NOT EXISTS meeting_participants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meeting_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            status TEXT DEFAULT 'pending',
            join_time TEXT
        )''')
        print(f"  [√] 已创建meeting_participants表")
    except Exception as e:
        pass

    # 审批表添加抄送人字段
    try:
        c.execute("ALTER TABLE applications ADD COLUMN cc_user_ids TEXT")
        print(f"  [√] 已添加applications.cc_user_ids字段")
    except Exception as e:
        pass

    conn.commit()
    conn.close()
    print("  [√] 数据库自动迁移完成")

migrate_db()

# ===================== 工具函数 =====================
def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            if request.path.startswith('/api/'):
                return jsonify({"code": 401, "msg": "请先登录"}), 401
            return redirect(url_for("login_page"))
        return f(*args, **kwargs)
    return decorated

def get_current_user():
    if "user_id" not in session:
        return None
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE id=?", (session["user_id"],)).fetchone()
    conn.close()
    return dict(user) if user else None

def get_user_level(user):
    if not user:
        return 0
    # is_admin=1的用户拥有超管权限（5级）
    if dict(user).get("is_admin") == 1:
        return 5
    return ROLE_LEVEL.get(user.get("role", "普通员工"), 1)


def execute_with_retry(conn, sql, params=()):
    """带重试的数据库写入操作，避免数据库锁死"""
    import time as _time
    for attempt in range(5):
        try:
            conn.execute(sql, params)
            return True
        except sqlite3.OperationalError as e:
            if "locked" in str(e) and attempt < 4:
                _time.sleep(0.5 * (attempt + 1))
                continue
            raise
    return False

def add_audit_log(action, target="", detail=""):
    user = get_current_user()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    import time as _time
    for attempt in range(5):
        try:
            conn = get_db()
            conn.execute("INSERT INTO audit_logs (user_id, username, action, target, detail, ip_address, create_time) VALUES (?,?,?,?,?,?,?)",
                         (user["id"] if user else None, user["username"] if user else "匿名", action, target, detail, request.remote_addr if request else "unknown", now))
            conn.commit()
            conn.close()
            return
        except sqlite3.OperationalError as e:
            if "locked" in str(e) and attempt < 4:
                _time.sleep(0.5 * (attempt + 1))
                continue
            # 审计日志失败不影响主流程
            try:
                conn.close()
            except:
                pass
            break

def can_access_file(user, file_row):
    """检查用户是否有权限访问文件/文件夹"""
    # 转换为dict以支持.get()方法
    file_row = dict(file_row)
    user = dict(user)
    level = get_user_level(user)
    # 超管和高层看全部
    if level >= 4:
        return True
    sec_level = SECURITY_LEVEL.get(file_row.get("security_level", "普通"), 1)
    # 秘密及以上只有高层+
    if sec_level >= 3 and level < 4:
        return False
    # 重要只有中层+
    if sec_level >= 2 and level < 3:
        return False
    # 检查指定人员
    allowed = file_row.get("allowed_user_ids", "")
    if allowed:
        allowed_ids = []
        try:
            # 尝试JSON格式解析
            parsed = json.loads(allowed)
            if isinstance(parsed, list):
                allowed_ids = [int(x) for x in parsed]
        except:
            # 兼容逗号分隔格式
            try:
                allowed_ids = [int(x.strip()) for x in allowed.split(",") if x.strip()]
            except:
                pass
        if user["id"] in allowed_ids:
            return True
    # 检查部门
    dept_id = file_row.get("department_id")
    if dept_id and user.get("department_id") == dept_id:
        return True
    # 创建者自己
    if file_row.get("uploader_id") == user["id"] or file_row.get("creator_id") == user["id"]:
        return True
    # 普通文件全员可见
    if sec_level <= 1:
        return True
    return False

def format_size(size):
    if size < 1024:
        return f"{size} B"
    elif size < 1024*1024:
        return f"{size/1024:.1f} KB"
    else:
        return f"{size/1024/1024:.1f} MB"

def role_badge(user):
    """生成职位/管理员标签HTML"""
    html = ''
    username = user.get('username', '') if isinstance(user, dict) else user
    role = user.get('role', '普通员工') if isinstance(user, dict) else ''
    is_admin = user.get('is_admin', 0) if isinstance(user, dict) else 0
    # 超级管理员
    if username == 'tassem':
        html += '<span style="font-size:10px; background:#ff3b30; color:white; padding:1px 6px; border-radius:4px; margin-left:4px;">超管</span>'
    elif is_admin:
        html += '<span style="font-size:10px; background:#0071e3; color:white; padding:1px 6px; border-radius:4px; margin-left:4px;">管理员</span>'
    # 职位标签
    role_colors = {
        '高层领导': '#af52de',
        '中层领导': '#ff9500',
        '部门主管': '#34c759',
        '普通员工': '#8e8e93'
    }
    if role and role in role_colors:
        html += f'<span style="font-size:10px; background:{role_colors[role]}; color:white; padding:1px 6px; border-radius:4px; margin-left:4px;">{role}</span>'
    return html

# 注册为Jinja全局函数
app.jinja_env.globals['role_badge'] = role_badge

def get_department_tree(conn, parent_id=None):
    """递归获取部门树"""
    depts = conn.execute("SELECT * FROM departments WHERE parent_id IS ? ORDER BY id", (parent_id,)).fetchall()
    result = []
    for d in depts:
        d = dict(d)
        d["children"] = get_department_tree(conn, d["id"])
        result.append(d)
    return result

def get_unread_count(user_id):
    conn = get_db()
    # 私聊未读
    count = conn.execute("SELECT COUNT(*) as c FROM messages WHERE receiver_id=? AND is_read=0", (user_id,)).fetchone()["c"]
    # 群聊未读 - 优化：用单个查询计算所有群的未读数
    group_unread = conn.execute('''
        SELECT COUNT(*) as c FROM group_messages gm
        JOIN group_members gmbr ON gm.group_id = gmbr.group_id
        LEFT JOIN group_message_read gmr ON gm.group_id = gmr.group_id AND gmr.user_id = gmbr.user_id
        WHERE gmbr.user_id = ? 
          AND gm.id > COALESCE(gmr.last_read_id, 0)
          AND gm.sender_id != ?
    ''', (user_id, user_id)).fetchone()["c"]
    count += group_unread
    conn.close()
    return count

@app.route('/manifest.json')
def manifest():
    return jsonify({
        "name": "GRC-OA 智能办公平台",
        "short_name": "GRC-OA",
        "description": "企业智能办公系统",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#ffffff",
        "theme_color": "#0071e3",
        "orientation": "portrait-primary",
        "icons": [
            {"src": "/static/icons/icon-72x72.png", "sizes": "72x72", "type": "image/png"},
            {"src": "/static/icons/icon-96x96.png", "sizes": "96x96", "type": "image/png"},
            {"src": "/static/icons/icon-128x128.png", "sizes": "128x128", "type": "image/png"},
            {"src": "/static/icons/icon-144x144.png", "sizes": "144x144", "type": "image/png"},
            {"src": "/static/icons/icon-152x152.png", "sizes": "152x152", "type": "image/png"},
            {"src": "/static/icons/icon-192x192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/icons/icon-384x384.png", "sizes": "384x384", "type": "image/png"},
            {"src": "/static/icons/icon-512x512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}
        ]
    })

@app.route('/sw.js')
def service_worker():
    return Response("""
const CACHE_NAME = 'grc-oa-v1';
self.addEventListener('install', e => { self.skipWaiting(); });
self.addEventListener('activate', e => { e.waitUntil(clients.claim()); });
self.addEventListener('push', e => {
    const data = e.data.json();
    self.registration.showNotification(data.title, {
        body: data.body,
        icon: '/static/icons/icon-192x192.png',
        badge: '/static/icons/icon-72x72.png'
    });
});
self.addEventListener('notificationclick', e => {
    e.notification.close();
    e.waitUntil(clients.openWindow('/'));
});
""", mimetype='application/javascript')

# ===================== 认证 =====================
@app.route('/login', methods=['GET'])
def login_page():
    if "user_id" in session:
        return redirect(url_for("index"))
    return render_template("login.html")

@app.route('/login', methods=['POST'])
def login():
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "").strip()
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    
    if not user:
        conn.close()
        print(f"[登录调试] 用户不存在: {username}")
        add_audit_log("登录失败", username, "用户不存在")
        return render_template("login.html", error="用户名或密码错误")
    
    # 检查账号是否已被删除
    if user["is_deleted"] == 1:
        conn.close()
        add_audit_log("登录失败", username, "账号已被删除")
        return render_template("login.html", error="账号不存在或已被禁用")
    
    # 打印用户所有字段（调试用）
    print(f"[登录调试] 找到用户: {username}")
    print(f"[登录调试] 用户字段: {user.keys()}")
    
    # 获取密码（兼容旧版password_hash字段）
    user_pwd = ""
    pwd_field = ""
    try:
        user_pwd = user["password"]
        pwd_field = "password"
    except:
        try:
            user_pwd = user["password_hash"]
            pwd_field = "password_hash"
        except:
            pass
    print(f"[登录调试] 密码字段: {pwd_field}, 密码长度: {len(user_pwd)}")
    
    # 验证密码：先尝试hash验证，失败再尝试明文兼容（旧版数据库）
    password_ok = False
    try:
        password_ok = check_password_hash(user_pwd, password)
        print(f"[登录调试] hash验证结果: {password_ok}")
    except Exception as e:
        print(f"[登录调试] hash验证异常: {e}")
    
    # 明文兼容：如果旧版是明文密码，验证成功后自动升级为hash
    if not password_ok and user_pwd == password:
        password_ok = True
        print(f"[登录调试] 明文验证成功，自动升级为hash")
        # 自动升级为hash密码
        hashed = generate_password_hash(password)
        try:
            conn.execute("UPDATE users SET password=? WHERE id=?", (hashed, user["id"]))
        except:
            try:
                conn.execute("UPDATE users SET password_hash=? WHERE id=?", (hashed, user["id"]))
            except:
                pass
        conn.commit()
    
    # 检查是否使用临时密码登录（在密码验证失败之前检查，因为临时密码是明文）
    is_temp_password = False
    try:
        reset_req = conn.execute("SELECT * FROM password_resets WHERE user_id=? AND status='approved' AND temp_password IS NOT NULL AND temp_password != '' ORDER BY id DESC LIMIT 1", (user["id"],)).fetchone()
        if reset_req and reset_req["temp_password"] == password:
            is_temp_password = True
            password_ok = True
            print(f"[登录调试] 临时密码验证成功")
    except Exception as e:
        print(f"[登录调试] 临时密码检查异常: {e}")
    
    if not password_ok:
        conn.close()
        print(f"[登录调试] 密码验证失败，输入密码: {password}")
        add_audit_log("登录失败", username, "密码错误")
        return render_template("login.html", error="用户名或密码错误")
    
    # 检查审核状态（兼容旧版status字段）
    is_approved = 1
    try:
        is_approved = user["is_approved"]
        print(f"[登录调试] is_approved字段: {is_approved}")
    except:
        try:
            is_approved = 1 if user["status"] == "已通过" else 0
            print(f"[登录调试] status字段: {user['status']}, is_approved: {is_approved}")
        except:
            print(f"[登录调试] 无审核状态字段，默认通过")
    
    if not is_approved:
        conn.close()
        print(f"[登录调试] 账号未审核")
        return render_template("login.html", error="账号待审核，请联系管理员")
    
    # 更新最后活跃
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        conn.execute("UPDATE users SET last_active=? WHERE id=?", (now, user["id"]))
        conn.commit()
    except:
        pass
    conn.close()
    
    session["user_id"] = user["id"]
    if is_temp_password:
        # 临时密码登录，标记需要重置密码（前端会弹出不可关闭弹窗）
        session["need_reset_password"] = True
        print(f"[登录调试] 临时密码登录成功，需要重置密码")
    else:
        session.pop("need_reset_password", None)
        print(f"[登录调试] 登录成功!")
    add_audit_log("登录成功", username)
    return redirect(url_for("index"))

@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()
        confirm_password = request.form.get("confirm_password", "").strip()
        real_name = request.form.get("real_name", "").strip()
        # 验证密码确认
        if password != confirm_password:
            return render_template("register.html", error="两次输入的密码不一致")
        if len(password) < 6:
            return render_template("register.html", error="密码长度不能少于6位")
        conn = get_db()
        if conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone():
            conn.close()
            return render_template("register.html", error="用户名已存在")
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        hashed_pwd = generate_password_hash(password)
        # 动态检测password_hash字段（兼容旧数据库）
        existing_cols = [row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()]
        if 'password_hash' in existing_cols:
            conn.execute("INSERT INTO users (username, password, password_hash, real_name, role, is_approved, create_time) VALUES (?,?,?,?,?,?,?)",
                         (username, hashed_pwd, hashed_pwd, real_name or username, "普通员工", 0, now))
        else:
            conn.execute("INSERT INTO users (username, password, real_name, role, is_approved, create_time) VALUES (?,?,?,?,?,?)",
                         (username, hashed_pwd, real_name or username, "普通员工", 0, now))
        conn.commit()
        conn.close()
        return render_template("login.html", msg="注册成功，等待管理员审核")
    return render_template("register.html")

@app.route('/logout')
def logout():
    add_audit_log("退出登录")
    session.clear()
    return redirect(url_for("login_page"))

@app.route('/forgot_password', methods=['GET', 'POST'])
def forgot_password():
    if request.method == 'POST':
        username = request.form.get("username", "").strip()
        reason = request.form.get("reason", "").strip()
        conn = get_db()
        user = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        if not user:
            conn.close()
            return render_template("forgot_password.html", error="用户名不存在")
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("INSERT INTO password_resets (user_id, reason, status, apply_time) VALUES (?,?,?,?)",
                     (user["id"], reason, "pending", now))
        conn.commit()
        conn.close()
        add_audit_log("申请重置密码", username, reason)
        return render_template("forgot_password.html", msg="申请已提交，请等待管理员审批")
    return render_template("forgot_password.html")

@app.route('/reset_password', methods=['GET', 'POST'])
def reset_password_page():
    if "reset_pwd_user_id" not in session:
        return redirect(url_for("login_page"))
    user_id = session["reset_pwd_user_id"]
    if request.method == 'POST':
        new_pwd = request.form.get("new_password", "").strip()
        confirm_pwd = request.form.get("confirm_password", "").strip()
        if len(new_pwd) < 6:
            return render_template("reset_password.html", error="密码至少6位")
        if new_pwd != confirm_pwd:
            return render_template("reset_password.html", error="两次密码不一致")
        conn = get_db()
        conn.execute("UPDATE users SET password=? WHERE id=?", (generate_password_hash(new_pwd), user_id))
        # 清除临时密码
        conn.execute("UPDATE password_resets SET status='completed', temp_password=NULL WHERE user_id=? AND status='approved'", (user_id,))
        conn.commit()
        conn.close()
        session.pop("reset_pwd_user_id", None)
        session["user_id"] = user_id
        add_audit_log("重置密码成功", "")
        return redirect(url_for("index"))
    return render_template("reset_password.html")

# 弹窗重置密码API（临时密码登录后使用）
@app.route('/api/reset_password', methods=['POST'])
@login_required
def api_reset_password():
    user = get_current_user()
    data = request.get_json() or {}
    new_pwd = data.get("new_password", "").strip()
    confirm_pwd = data.get("confirm_password", "").strip()
    if len(new_pwd) < 6:
        return jsonify({"code": 1, "msg": "密码至少6位"})
    if new_pwd != confirm_pwd:
        return jsonify({"code": 1, "msg": "两次密码不一致"})
    conn = get_db()
    conn.execute("UPDATE users SET password=? WHERE id=?", (generate_password_hash(new_pwd), user["id"]))
    # 清除临时密码
    conn.execute("UPDATE password_resets SET status='completed', temp_password=NULL WHERE user_id=? AND status='approved'", (user["id"],))
    conn.commit()
    conn.close()
    session.pop("need_reset_password", None)
    add_audit_log("重置密码成功", "")
    return jsonify({"code": 0, "msg": "密码重置成功"})

# 管理员审批密码重置
@app.route('/api/password_reset/<int:reset_id>/approve', methods=['POST'])
@login_required
def approve_password_reset(reset_id):
    user = get_current_user()
    if get_user_level(user) < 5:
        return jsonify({"code": 1, "msg": "无权限"}), 403
    import random, string
    temp_pwd = ''.join(random.choices(string.ascii_letters + string.digits, k=8))
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    try:
        execute_with_retry(conn, "UPDATE password_resets SET status='approved', temp_password=?, handle_time=?, handler_id=? WHERE id=?",
                     (temp_pwd, now, user["id"], reset_id))
        conn.commit()
        # 获取用户信息
        reset = conn.execute("SELECT pr.*, u.username FROM password_resets pr JOIN users u ON pr.user_id=u.id WHERE pr.id=?", (reset_id,)).fetchone()
        conn.close()
        add_audit_log("审批密码重置", reset["username"] if reset else "", f"临时密码: {temp_pwd}")
        return jsonify({"code": 0, "temp_password": temp_pwd, "username": reset["username"] if reset else ""})
    except Exception as e:
        conn.close()
        return jsonify({"code": 1, "msg": f"审批失败: {str(e)}"}), 500

@app.route('/api/password_reset/<int:reset_id>/reject', methods=['POST'])
@login_required
def reject_password_reset(reset_id):
    user = get_current_user()
    if get_user_level(user) < 5:
        return jsonify({"code": 1, "msg": "无权限"}), 403
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    try:
        execute_with_retry(conn, "UPDATE password_resets SET status='rejected', handle_time=?, handler_id=? WHERE id=?",
                     (now, user["id"], reset_id))
        conn.commit()
        conn.close()
        return jsonify({"code": 0})
    except Exception as e:
        conn.close()
        return jsonify({"code": 1, "msg": f"操作失败: {str(e)}"}), 500

# ===================== 首页 =====================
@app.route('/')
@login_required
def index():
    user = get_current_user()
    conn = get_db()
    # 最新5条通知
    notifications = conn.execute('''
        SELECT n.*, u.username as publisher_name FROM notifications n
        LEFT JOIN users u ON n.publisher_id = u.id
        ORDER BY CASE n.priority WHEN '置顶' THEN 1 WHEN '紧急' THEN 2 ELSE 3 END, n.publish_time DESC
        LIMIT 5
    ''').fetchall()
    latest_notification = notifications[0] if notifications else None
    # 最近消息
    recent_messages = []
    msgs = conn.execute('''
        SELECT m.*, u.username as other_name,
            CASE WHEN m.sender_id=? THEN m.receiver_id ELSE m.sender_id END as other_id
        FROM messages m
        JOIN users u ON u.id = CASE WHEN m.sender_id=? THEN m.receiver_id ELSE m.sender_id END
        WHERE m.sender_id=? OR m.receiver_id=?
        ORDER BY m.send_time DESC LIMIT 20
    ''', (user["id"], user["id"], user["id"], user["id"])).fetchall()
    seen = set()
    for m in msgs:
        oid = m["other_id"]
        if oid in seen:
            continue
        seen.add(oid)
        unread = conn.execute("SELECT COUNT(*) as c FROM messages WHERE sender_id=? AND receiver_id=? AND is_read=0", (oid, user["id"])).fetchone()["c"]
        recent_messages.append({
            "other_id": oid,
            "other_name": m["other_name"],
            "latest_content": m["content"] or "[文件]",
            "latest_time": m["send_time"],
            "is_mine": m["sender_id"] == user["id"],
            "unread_count": unread
        })
        if len(recent_messages) >= 5:
            break
    # 随机欢迎语
    import random
    from datetime import datetime as dt
    hour = dt.now().hour
    
    # 时间段问候语
    time_greetings = [
        "早上好，新的一天开始啦！",
        "上午好，工作顺利吗？",
        "中午好，记得吃饭休息哦~",
        "下午好，继续加油！",
        "傍晚好，快下班啦！",
        "晚上好，辛苦了一天！",
    ]
    
    # 励志语录（24条）
    quotes = [
        "今天也要元气满满地工作哦！",
        "每一份努力，都不会被辜负。",
        "保持热爱，奔赴山海。",
        "越努力，越幸运。",
        "脚踏实地，仰望星空。",
        "不积跬步，无以至千里。",
        "星光不问赶路人，时光不负有心人。",
        "你的坚持，终将美好。",
        "生活明朗，万物可爱。",
        "人间值得，未来可期。",
        "万事胜意，来日可期。",
        "以梦为马，不负韶华。",
        "不忘初心，方得始终。",
        "慢慢来，比较快。",
        "做自己的太阳，无需凭借谁的光。",
        "愿你眼中有光，心中有爱。",
        "每一天都是新的开始。",
        "努力成为更好的自己。",
        "加油，你是最棒的！",
        "相信自己，你比想象中更强大。",
        "所有的美好，都会如期而至。",
        "保持微笑，继续前行。",
        "心若向阳，无畏悲伤。",
        "纵有疾风起，人生不言弃。",
    ]
    
    # 根据时间段选择问候语
    if hour < 9:
        time_greeting = time_greetings[0]
    elif hour < 12:
        time_greeting = time_greetings[1]
    elif hour < 14:
        time_greeting = time_greetings[2]
    elif hour < 18:
        time_greeting = time_greetings[3]
    elif hour < 19:
        time_greeting = time_greetings[4]
    else:
        time_greeting = time_greetings[5]
    
    # 随机选一条励志语录
    random_quote = random.choice(quotes)
    welcome_text = f"{time_greeting} {random_quote}"
    
    # 打卡信息
    today = dt.now().strftime("%Y-%m-%d")
    my_checkin = conn.execute("SELECT * FROM check_ins WHERE user_id=? AND check_date=?", (user["id"], today)).fetchone()
    
    # 今日打卡排行榜
    today_checkins = conn.execute("SELECT ci.*, u.real_name, u.username, u.avatar FROM check_ins ci JOIN users u ON ci.user_id = u.id WHERE ci.check_date=? ORDER BY ci.check_in_time ASC", (today,)).fetchall()
    
    # 本月打卡统计
    month_start = dt.now().strftime("%Y-%m-01")
    my_month_count = conn.execute("SELECT COUNT(*) as c FROM check_ins WHERE user_id=? AND check_date >= ? AND check_in_time IS NOT NULL", (user["id"], month_start)).fetchone()["c"]
    
    conn.close()
    return render_template("index.html", user=user,
                           unread_total=get_unread_count(user["id"]),
                           latest_notification=dict(latest_notification) if latest_notification else None,
                           recent_messages=recent_messages,
                           notifications=[dict(n) for n in notifications],
                           welcome_text=welcome_text,
                           my_checkin=dict(my_checkin) if my_checkin else None,
                           today_checkins=[dict(c) for c in today_checkins],
                           my_month_count=my_month_count)

# ===================== 打卡API =====================
@app.route('/api/checkin', methods=['POST'])
@login_required
def api_checkin():
    user = get_current_user()
    check_type = request.json.get("type", "in")
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    
    conn = get_db()
    existing = conn.execute("SELECT * FROM check_ins WHERE user_id=? AND check_date=?", (user["id"], today)).fetchone()
    
    if existing:
        if check_type == "in":
            if existing["check_in_time"]:
                conn.close()
                return jsonify({"code": 1, "msg": "今天已经打过上班卡了"})
            conn.execute("UPDATE check_ins SET check_in_time=? WHERE id=?", (now_str, existing["id"]))
        else:
            if existing["check_out_time"]:
                conn.close()
                return jsonify({"code": 1, "msg": "今天已经打过下班卡了"})
            if not existing["check_in_time"]:
                conn.close()
                return jsonify({"code": 1, "msg": "请先打上班卡"})
            conn.execute("UPDATE check_ins SET check_out_time=? WHERE id=?", (now_str, existing["id"]))
    else:
        if check_type == "in":
            conn.execute("INSERT INTO check_ins (user_id, check_date, check_in_time, create_time) VALUES (?,?,?,?)",
                         (user["id"], today, now_str, now_str))
        else:
            conn.close()
            return jsonify({"code": 1, "msg": "请先打上班卡"})
    
    conn.commit()
    conn.close()
    add_audit_log("打卡", check_type, f"日期:{today}")
    return jsonify({"code": 0, "msg": "打卡成功", "time": now_str})

# ===================== 考勤统计报表 =====================
@app.route('/attendance')
@login_required
def attendance_report():
    user = get_current_user()
    if get_user_level(user) < 4:
        abort(403)
    conn = get_db()
    # 获取月份参数
    year_month = request.args.get("month", datetime.now().strftime("%Y-%m"))
    # 查询所有用户的考勤统计
    users = conn.execute("SELECT id, username, real_name, department_id, role FROM users WHERE is_deleted=0 AND is_approved=1 ORDER BY id").fetchall()
    # 查询该月的考勤记录
    checkins = conn.execute('''
        SELECT user_id, check_date, check_in_time, check_out_time, status 
        FROM check_ins 
        WHERE check_date LIKE ?
        ORDER BY user_id, check_date
    ''', (f"{year_month}%",)).fetchall()
    # 按用户统计
    stats = {}
    for ci in checkins:
        uid = ci["user_id"]
        if uid not in stats:
            stats[uid] = {"total": 0, "normal": 0, "late": 0, "early": 0, "absent": 0, "days": set()}
        stats[uid]["total"] += 1
        stats[uid]["days"].add(ci["check_date"])
        if ci["status"] == "normal":
            stats[uid]["normal"] += 1
        elif ci["status"] == "late":
            stats[uid]["late"] += 1
        elif ci["status"] == "early":
            stats[uid]["early"] += 1
        elif ci["status"] == "absent":
            stats[uid]["absent"] += 1
    # 组装数据
    report_data = []
    for u in users:
        uid = u["id"]
        s = stats.get(uid, {"total": 0, "normal": 0, "late": 0, "early": 0, "absent": 0, "days": set()})
        dept = conn.execute("SELECT name FROM departments WHERE id=?", (u["department_id"],)).fetchone()
        report_data.append({
            "user_id": uid,
            "username": u["username"],
            "real_name": u["real_name"] or u["username"],
            "department": dept["name"] if dept else "未分配",
            "role": u["role"],
            "work_days": len(s["days"]),
            "normal": s["normal"],
            "late": s["late"],
            "early": s["early"],
            "absent": s["absent"]
        })
    conn.close()
    return render_template("attendance.html", user=user, report_data=report_data,
                           year_month=year_month, unread_total=get_unread_count(user["id"]))

@app.route('/attendance/export')
@login_required
def attendance_export():
    user = get_current_user()
    if get_user_level(user) < 4:
        abort(403)
    conn = get_db()
    year_month = request.args.get("month", datetime.now().strftime("%Y-%m"))
    users = conn.execute("SELECT id, username, real_name, department_id, role FROM users WHERE is_deleted=0 AND is_approved=1 ORDER BY id").fetchall()
    checkins = conn.execute('''
        SELECT user_id, check_date, check_in_time, check_out_time, status 
        FROM check_ins 
        WHERE check_date LIKE ?
        ORDER BY user_id, check_date
    ''', (f"{year_month}%",)).fetchall()
    stats = {}
    for ci in checkins:
        uid = ci["user_id"]
        if uid not in stats:
            stats[uid] = {"normal": 0, "late": 0, "early": 0, "absent": 0, "days": set()}
        stats[uid]["days"].add(ci["check_date"])
        if ci["status"] == "normal": stats[uid]["normal"] += 1
        elif ci["status"] == "late": stats[uid]["late"] += 1
        elif ci["status"] == "early": stats[uid]["early"] += 1
        elif ci["status"] == "absent": stats[uid]["absent"] += 1
    conn.close()
    # 生成CSV
    import io
    output = io.StringIO()
    output.write('\ufeff')  # BOM for Excel
    output.write("姓名,用户名,部门,职位,出勤天数,正常,迟到,早退,缺勤\n")
    for u in users:
        uid = u["id"]
        s = stats.get(uid, {"normal": 0, "late": 0, "early": 0, "absent": 0, "days": set()})
        dept_name = "未分配"
        try:
            conn = get_db()
            dept = conn.execute("SELECT name FROM departments WHERE id=?", (u["department_id"],)).fetchone()
            if dept: dept_name = dept["name"]
            conn.close()
        except: pass
        output.write(f"{u['real_name'] or u['username']},{u['username']},{dept_name},{u['role']},{len(s['days'])},{s['normal']},{s['late']},{s['early']},{s['absent']}\n")
    from flask import Response
    return Response(output.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=考勤统计_{year_month}.csv"})

# ===================== 日程/会议管理 =====================
@app.route('/schedule')
@login_required
def schedule_page():
    user = get_current_user()
    conn = get_db()
    # 查询我的日程
    schedules = conn.execute("SELECT * FROM schedules WHERE user_id=? ORDER BY start_time DESC LIMIT 100", (user["id"],)).fetchall()
    # 查询我参与的会议
    meetings = conn.execute('''
        SELECT m.*, u.real_name as creator_name, u.username as creator_username,
               mp.status as participant_status
        FROM meetings m
        JOIN meeting_participants mp ON m.id = mp.meeting_id
        JOIN users u ON m.creator_id = u.id
        WHERE mp.user_id=?
        ORDER BY m.start_time DESC LIMIT 50
    ''', (user["id"],)).fetchall()
    # 查询我创建的会议
    my_meetings = conn.execute('''
        SELECT m.*, u.real_name as creator_name FROM meetings m
        JOIN users u ON m.creator_id = u.id
        WHERE m.creator_id=? ORDER BY m.start_time DESC LIMIT 50
    ''', (user["id"],)).fetchall()
    # 合并会议列表（去重）
    all_meeting_ids = set()
    all_meetings = []
    for m in meetings:
        if m["id"] not in all_meeting_ids:
            all_meeting_ids.add(m["id"])
            all_meetings.append(dict(m))
    for m in my_meetings:
        if m["id"] not in all_meeting_ids:
            all_meeting_ids.add(m["id"])
            md = dict(m)
            md["participant_status"] = "creator"
            all_meetings.append(md)
    all_meetings.sort(key=lambda x: x["start_time"], reverse=True)
    # 获取用户列表（用于会议邀请）
    users = conn.execute("SELECT id, username, real_name, department_id FROM users WHERE is_deleted=0 AND is_approved=1 ORDER BY id").fetchall()
    conn.close()
    return render_template("schedule.html", user=user,
                           schedules=[dict(s) for s in schedules],
                           meetings=all_meetings,
                           users=[dict(u) for u in users],
                           unread_total=get_unread_count(user["id"]))

# 日程CRUD
@app.route('/api/schedules', methods=['GET', 'POST'])
@login_required
def api_schedules():
    user = get_current_user()
    conn = get_db()
    if request.method == 'POST':
        data = request.get_json()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute('''INSERT INTO schedules (user_id, title, description, start_time, end_time, location, type, is_all_day, create_time)
                        VALUES (?,?,?,?,?,?,?,?,?)''',
                     (user["id"], data["title"], data.get("description",""), data["start_time"],
                      data.get("end_time"), data.get("location",""), data.get("type","personal"),
                      1 if data.get("is_all_day") else 0, now))
        conn.commit()
        conn.close()
        return jsonify({"code": 0, "msg": "创建成功"})
    # GET: 查询当月日程和会议
    month = request.args.get("month", datetime.now().strftime("%Y-%m"))
    schedules = conn.execute("SELECT * FROM schedules WHERE user_id=? AND start_time LIKE ? ORDER BY start_time",
                             (user["id"], f"{month}%")).fetchall()
    # 查询用户已接受的会议（包括自己创建的）
    meetings = conn.execute('''
        SELECT m.*, mp.status as participant_status
        FROM meetings m
        JOIN meeting_participants mp ON m.id = mp.meeting_id
        WHERE mp.user_id=? AND mp.status IN ('accepted', 'creator') AND m.start_time LIKE ?
        ORDER BY m.start_time
    ''', (user["id"], f"{month}%")).fetchall()
    conn.close()
    return jsonify({"code": 0, "data": [dict(s) for s in schedules], "meetings": [dict(m) for m in meetings]})

@app.route('/api/schedules/<int:sched_id>', methods=['PUT', 'DELETE'])
@login_required
def api_schedule_detail(sched_id):
    user = get_current_user()
    conn = get_db()
    sched = conn.execute("SELECT * FROM schedules WHERE id=?", (sched_id,)).fetchone()
    if not sched or sched["user_id"] != user["id"]:
        conn.close()
        return jsonify({"code": 1, "msg": "无权限或日程不存在"})
    if request.method == 'DELETE':
        conn.execute("DELETE FROM schedules WHERE id=?", (sched_id,))
        conn.commit()
        conn.close()
        return jsonify({"code": 0, "msg": "删除成功"})
    data = request.get_json()
    conn.execute('''UPDATE schedules SET title=?, description=?, start_time=?, end_time=?, location=?, type=?, is_all_day=? WHERE id=?''',
                 (data.get("title", sched["title"]), data.get("description", sched["description"]),
                  data.get("start_time", sched["start_time"]), data.get("end_time", sched["end_time"]),
                  data.get("location", sched["location"]), data.get("type", sched["type"]),
                  1 if data.get("is_all_day") else 0, sched_id))
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "msg": "更新成功"})

# 会议CRUD
@app.route('/api/meetings', methods=['POST'])
@login_required
def api_create_meeting():
    user = get_current_user()
    data = request.get_json()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    cursor = conn.execute('''INSERT INTO meetings (creator_id, title, description, start_time, end_time, location, status, create_time)
                             VALUES (?,?,?,?,?,?,?,?)''',
                          (user["id"], data["title"], data.get("description",""), data["start_time"],
                           data.get("end_time"), data.get("location",""), "scheduled", now))
    meeting_id = cursor.lastrowid
    # 添加参会人
    participants = data.get("participants", [])
    if user["id"] not in participants:
        participants.append(user["id"])
    for pid in participants:
        conn.execute("INSERT INTO meeting_participants (meeting_id, user_id, status) VALUES (?,?,?)",
                     (meeting_id, pid, "accepted" if pid == user["id"] else "pending"))
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "msg": "会议创建成功", "meeting_id": meeting_id})

@app.route('/api/meetings/<int:meeting_id>', methods=['GET', 'DELETE'])
@login_required
def api_meeting_detail(meeting_id):
    user = get_current_user()
    conn = get_db()
    meeting = conn.execute("SELECT * FROM meetings WHERE id=?", (meeting_id,)).fetchone()
    if not meeting:
        conn.close()
        return jsonify({"code": 1, "msg": "会议不存在"})
    if request.method == 'DELETE':
        if meeting["creator_id"] != user["id"]:
            conn.close()
            return jsonify({"code": 1, "msg": "只有创建者可以删除会议"})
        conn.execute("DELETE FROM meetings WHERE id=?", (meeting_id,))
        conn.execute("DELETE FROM meeting_participants WHERE meeting_id=?", (meeting_id,))
        conn.commit()
        conn.close()
        return jsonify({"code": 0, "msg": "会议已取消"})
    # GET: 查询会议详情和参会人
    participants = conn.execute('''
        SELECT mp.*, u.real_name, u.username, u.avatar
        FROM meeting_participants mp
        JOIN users u ON mp.user_id = u.id
        WHERE mp.meeting_id=?
    ''', (meeting_id,)).fetchall()
    conn.close()
    return jsonify({"code": 0, "meeting": dict(meeting), "participants": [dict(p) for p in participants]})

@app.route('/api/meetings/<int:meeting_id>/respond', methods=['POST'])
@login_required
def api_respond_meeting(meeting_id):
    user = get_current_user()
    data = request.get_json()
    status = data.get("status", "accepted")  # accepted / declined
    conn = get_db()
    conn.execute("UPDATE meeting_participants SET status=? WHERE meeting_id=? AND user_id=?",
                 (status, meeting_id, user["id"]))
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "msg": "已更新"})

@app.route('/api/checkin/today')
@login_required
def api_checkin_today():
    user = get_current_user()
    today = datetime.now().strftime("%Y-%m-%d")
    conn = get_db()
    checkins = conn.execute("SELECT ci.*, u.real_name, u.username, u.avatar FROM check_ins ci JOIN users u ON ci.user_id = u.id WHERE ci.check_date=? ORDER BY ci.check_in_time ASC", (today,)).fetchall()
    my = conn.execute("SELECT * FROM check_ins WHERE user_id=? AND check_date=?", (user["id"], today)).fetchone()
    conn.close()
    return jsonify({
        "code": 0, 
        "list": [dict(c) for c in checkins],
        "mine": dict(my) if my else None
    })

# ===================== 组织架构 =====================
# ===================== 组织架构 =====================
@app.route('/api/departments/tree')
@login_required
def api_departments_tree():
    conn = get_db()
    tree = get_department_tree(conn)
    conn.close()
    return jsonify({"code": 0, "data": tree})

@app.route('/api/departments', methods=['POST'])
@login_required
def api_create_department():
    user = get_current_user()
    if get_user_level(user) < 5:
        return jsonify({"code": 1, "msg": "无权限"})
    data = request.get_json()
    conn = get_db()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("INSERT INTO departments (name, parent_id, description, create_time) VALUES (?,?,?,?)",
                 (data["name"], data.get("parent_id"), data.get("description", ""), now))
    conn.commit()
    conn.close()
    add_audit_log("创建部门", data["name"])
    return jsonify({"code": 0, "msg": "创建成功"})

@app.route('/api/departments/<int:dept_id>', methods=['PUT', 'DELETE'])
@login_required
def api_manage_department(dept_id):
    user = get_current_user()
    if get_user_level(user) < 5:
        return jsonify({"code": 1, "msg": "无权限"})
    conn = get_db()
    if request.method == 'DELETE':
        conn.execute("DELETE FROM departments WHERE id=?", (dept_id,))
        conn.commit()
        conn.close()
        add_audit_log("删除部门", str(dept_id))
        return jsonify({"code": 0, "msg": "删除成功"})
    data = request.get_json()
    conn.execute("UPDATE departments SET name=?, parent_id=?, description=? WHERE id=?",
                 (data["name"], data.get("parent_id"), data.get("description", ""), dept_id))
    conn.commit()
    conn.close()
    add_audit_log("更新部门", str(dept_id))
    return jsonify({"code": 0, "msg": "更新成功"})

# ===================== 通讯录 =====================
@app.route('/staff')
@login_required
def staff_list():
    user = get_current_user()
    conn = get_db()
    # 按职位分组（和旧版一致）
    roles = ["超级管理员", "高层领导", "中层领导", "部门主管", "普通员工"]
    staff_groups = {}
    for role in roles:
        users = conn.execute('''
            SELECT * FROM users 
            WHERE role = ? AND is_approved = 1
            ORDER BY create_time DESC
        ''', (role,)).fetchall()
        if users:
            staff_groups[role] = [dict(u) for u in users]
    # 按部门分组
    departments = conn.execute("SELECT * FROM departments ORDER BY id").fetchall()
    dept_groups = {}
    for dept in departments:
        users = conn.execute("SELECT * FROM users WHERE department_id=? AND is_approved=1 ORDER BY create_time DESC", (dept["id"],)).fetchall()
        if users:
            dept_groups[dept["name"]] = [dict(u) for u in users]
    # 未分配部门的
    nodept_users = conn.execute("SELECT * FROM users WHERE (department_id IS NULL OR department_id=0) AND is_approved=1 ORDER BY create_time DESC").fetchall()
    if nodept_users:
        dept_groups["未分配"] = [dict(u) for u in nodept_users]
    groups = conn.execute('''
        SELECT g.*,
            (SELECT COUNT(*) FROM group_members WHERE group_id=g.id) as member_count,
            (SELECT content FROM group_messages WHERE group_id=g.id ORDER BY id DESC LIMIT 1) as last_msg,
            (SELECT send_time FROM group_messages WHERE group_id=g.id ORDER BY id DESC LIMIT 1) as last_msg_time,
            EXISTS(SELECT 1 FROM pinned_chats WHERE user_id=? AND chat_type='group' AND target_id=g.id) as is_pinned
        FROM groups g
        JOIN group_members gm ON g.id = gm.group_id
        WHERE gm.user_id=?
        ORDER BY is_pinned DESC, last_msg_time DESC
    ''', (user["id"], user["id"])).fetchall()
    # 计算每个群的未读数
    groups_list = []
    for g in groups:
        g = dict(g)
        last_read = conn.execute("SELECT last_read_id FROM group_message_read WHERE group_id=? AND user_id=?", (g["id"], user["id"])).fetchone()
        last_id = last_read["last_read_id"] if last_read else 0
        g["unread_count"] = conn.execute("SELECT COUNT(*) as c FROM group_messages WHERE group_id=? AND id > ? AND sender_id != ?", (g["id"], last_id, user["id"])).fetchone()["c"]
        groups_list.append(g)
    groups = groups_list
    conn.close()
    return render_template("staff.html", user=user, staff_groups=staff_groups, dept_groups=dept_groups,
                           groups=groups,
                           is_user_online=is_user_online,
                           unread_total=get_unread_count(user["id"]))

@app.route('/user/<int:user_id>')
@login_required
def user_profile(user_id):
    user = get_current_user()
    conn = get_db()
    target = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not target:
        abort(404)
    target = dict(target)
    dept = None
    if target.get("department_id"):
        dept = conn.execute("SELECT name FROM departments WHERE id=?", (target["department_id"],)).fetchone()
        target["department_name"] = dept["name"] if dept else "未分配"
    else:
        target["department_name"] = "未分配"
    # 动态
    feeds = conn.execute('''
        SELECT f.*, u.username, u.avatar,
            (SELECT COUNT(*) FROM feed_likes WHERE feed_id=f.id) as like_count,
            (SELECT COUNT(*) FROM feed_comments WHERE feed_id=f.id) as comment_count,
            EXISTS(SELECT 1 FROM feed_likes WHERE feed_id=f.id AND user_id=?) as liked
        FROM feeds f
        JOIN users u ON f.user_id = u.id
        WHERE f.user_id=?
        ORDER BY f.create_time DESC
    ''', (user["id"], user_id)).fetchall()
    conn.close()
    return render_template("profile.html", user=user, target=target,
                           feeds=[dict(f) for f in feeds], is_self=(user["id"]==user_id),
                           unread_total=get_unread_count(user["id"]))

@app.route('/profile', methods=['GET', 'POST'])
@login_required
def own_profile():
    user = get_current_user()
    if request.method == 'POST':
        # 处理头像上传
        if 'avatar' in request.files:
            f = request.files['avatar']
            if f.filename:
                ext = os.path.splitext(f.filename)[1]
                fname = f"avatar_{user['id']}{ext}"
                f.save(os.path.join(AVATAR_STORE, fname))
                conn = get_db()
                conn.execute("UPDATE users SET avatar=? WHERE id=?", (fname, user["id"]))
                conn.commit()
                conn.close()
                return jsonify({"code": 0, "msg": "头像更新成功"})
        # 处理基本信息更新
        data = request.form
        conn = get_db()
        # 普通字段直接改
        conn.execute("UPDATE users SET gender=?, phone=?, email=? WHERE id=?",
                     (data.get("gender"), data.get("phone"), data.get("email"), user["id"]))
        # 重要字段走审批
        if data.get("job_number") and data.get("job_number") != user.get("job_number"):
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute("INSERT INTO info_change_requests (user_id, field_name, old_value, new_value, apply_time) VALUES (?,?,?,?,?)",
                         (user["id"], "job_number", user.get("job_number",""), data["job_number"], now))
        if data.get("department_id") and int(data.get("department_id", 0)) != (user.get("department_id") or 0):
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute("INSERT INTO info_change_requests (user_id, field_name, old_value, new_value, apply_time) VALUES (?,?,?,?,?)",
                         (user["id"], "department_id", str(user.get("department_id","")), data.get("department_id"), now))
        if data.get("position") and data.get("position") != user.get("position"):
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute("INSERT INTO info_change_requests (user_id, field_name, old_value, new_value, apply_time) VALUES (?,?,?,?,?)",
                         (user["id"], "position", user.get("position",""), data.get("position"), now))
        conn.commit()
        conn.close()
        return redirect(url_for("own_profile"))
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
    depts = conn.execute("SELECT * FROM departments ORDER BY id").fetchall()
    conn.close()
    return render_template("profile_edit.html", user=dict(user), depts=[dict(d) for d in depts],
                           unread_total=get_unread_count(user["id"]))

@app.route('/avatar/<filename>')
def get_avatar(filename):
    return send_from_directory(AVATAR_STORE, filename)

# ===================== 聊天 =====================
@app.route('/chat/<int:receiver_id>')
@login_required
def chat_window(receiver_id):
    user = get_current_user()
    conn = get_db()
    receiver = conn.execute("SELECT * FROM users WHERE id=?", (receiver_id,)).fetchone()
    if not receiver:
        abort(404)
    messages = conn.execute('''
        SELECT * FROM messages
        WHERE (sender_id=? AND receiver_id=?) OR (sender_id=? AND receiver_id=?)
        ORDER BY send_time ASC
    ''', (user["id"], receiver_id, receiver_id, user["id"])).fetchall()
    conn.execute("UPDATE messages SET is_read=1 WHERE sender_id=? AND receiver_id=?", (receiver_id, user["id"]))
    conn.commit()
    conn.close()
    return render_template("chat.html", user=user, receiver=dict(receiver),
                           messages=[dict(m) for m in messages],
                           unread_total=get_unread_count(user["id"]))

@app.route('/api/send_message', methods=['POST'])
@login_required
def send_message():
    user = get_current_user()
    data = request.get_json()
    conn = get_db()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute('''INSERT INTO messages (sender_id, receiver_id, content, msg_type, file_name, file_size, send_time)
                    VALUES (?,?,?,?,?,?,?)''',
                 (user["id"], data["receiver_id"], data.get("content",""), data.get("msg_type","text"),
                  data.get("file_name",""), data.get("file_size",0), now))
    msg_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.commit()
    # WebSocket推送
    if socketio:
        socketio.emit('new_message', {
            "id": msg_id,
            "sender_id": user["id"],
            "sender_name": user["username"],
            "receiver_id": data["receiver_id"],
            "content": data.get("content",""),
            "msg_type": data.get("msg_type","text"),
            "file_name": data.get("file_name",""),
            "send_time": now
        }, room=f"user_{data['receiver_id']}")
    conn.close()
    return jsonify({"code": 0, "msg_id": msg_id})

@app.route('/api/get_new_messages')
@login_required
def get_new_messages():
    user = get_current_user()
    last_id = request.args.get("last_id", 0, type=int)
    other_id = request.args.get("other_id", type=int)
    conn = get_db()
    messages = conn.execute('''
        SELECT * FROM messages
        WHERE id > ? AND ((sender_id=? AND receiver_id=?) OR (sender_id=? AND receiver_id=?))
        ORDER BY send_time ASC
    ''', (last_id, user["id"], other_id, other_id, user["id"])).fetchall()
    conn.execute("UPDATE messages SET is_read=1 WHERE sender_id=? AND receiver_id=? AND is_read=0", (other_id, user["id"]))
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "data": [dict(m) for m in messages]})

@app.route('/api/chat/upload', methods=['POST'])
@login_required
def chat_upload_file():
    user = get_current_user()
    if "file" not in request.files:
        return jsonify({"code": 1, "msg": "没有文件"})
    file = request.files["file"]
    if file.filename == "":
        return jsonify({"code": 1, "msg": "文件名为空"})
    save_name = str(uuid.uuid4()) + os.path.splitext(file.filename)[1]
    save_path = os.path.join(CHAT_FILE_STORE, save_name)
    file.save(save_path)
    file_size = os.path.getsize(save_path)
    ext = os.path.splitext(file.filename)[1].lower()
    msg_type = "image" if ext in [".jpg",".jpeg",".png",".gif",".bmp",".webp"] else "file"
    return jsonify({"code": 0, "data": {"file_url": f"/api/chat/file/{save_name}", "file_name": file.filename, "file_size": file_size, "msg_type": msg_type}})

@app.route('/api/chat/file/<filename>')
@login_required
def get_chat_file(filename):
    if ".." in filename:
        abort(403)
    return send_from_directory(CHAT_FILE_STORE, filename)

# ===================== 群聊 =====================
@app.route('/group/create', methods=['POST'])
@login_required
def create_group():
    user = get_current_user()
    data = request.get_json()
    name = data.get("name", "").strip()
    member_ids = data.get("member_ids", [])
    if not name:
        return jsonify({"code": 1, "msg": "群名不能为空"})
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    cursor = conn.execute("INSERT INTO groups (name, creator_id, owner_id, create_time) VALUES (?,?,?,?)", (name, user["id"], user["id"], now))
    group_id = cursor.lastrowid
    all_members = list(set([user["id"]] + member_ids))
    for mid in all_members:
        conn.execute("INSERT OR IGNORE INTO group_members (group_id, user_id, join_time) VALUES (?,?,?)", (group_id, mid, now))
    conn.commit()
    conn.close()
    add_audit_log("创建群聊", name)
    return jsonify({"code": 0, "group_id": group_id})

@app.route('/group/<int:group_id>')
@login_required
def group_chat(group_id):
    user = get_current_user()
    conn = get_db()
    group = conn.execute("SELECT * FROM groups WHERE id=?", (group_id,)).fetchone()
    if not group:
        abort(404)
    members = conn.execute('''
        SELECT u.* FROM users u
        JOIN group_members gm ON u.id = gm.user_id
        WHERE gm.group_id=?
    ''', (group_id,)).fetchall()
    messages = conn.execute('''
        SELECT gm.*, u.username as sender_name, u.role as sender_role, u.avatar
        FROM group_messages gm
        JOIN users u ON gm.sender_id = u.id
        WHERE gm.group_id=?
        ORDER BY gm.send_time ASC
    ''', (group_id,)).fetchall()
    # 进入群聊立即标记所有消息为已读
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    latest_id = messages[-1]["id"] if messages else 0
    if latest_id > 0:
        existing = conn.execute("SELECT id FROM group_message_read WHERE group_id=? AND user_id=?", (group_id, user["id"])).fetchone()
        if existing:
            conn.execute("UPDATE group_message_read SET last_read_id=?, read_time=? WHERE id=?", (latest_id, now, existing["id"]))
        else:
            conn.execute("INSERT INTO group_message_read (group_id, user_id, last_read_id, read_time) VALUES (?,?,?,?)", (group_id, user["id"], latest_id, now))
        conn.commit()
    conn.close()
    return render_template("group_chat.html", user=user, group=dict(group),
                           members=[dict(m) for m in members],
                           messages=[dict(m) for m in messages],
                           is_user_online=is_user_online,
                           unread_total=get_unread_count(user["id"]))

@app.route('/api/group/send_message', methods=['POST'])
@login_required
def group_send_message():
    user = get_current_user()
    data = request.get_json()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    cursor = conn.execute('''INSERT INTO group_messages (group_id, sender_id, content, msg_type, file_name, file_size, send_time)
                             VALUES (?,?,?,?,?,?,?)''',
                          (data["group_id"], user["id"], data.get("content",""), data.get("msg_type","text"),
                           data.get("file_name",""), data.get("file_size",0), now))
    msg_id = cursor.lastrowid
    conn.commit()
    if socketio:
        socketio.emit('new_group_message', {
            "id": msg_id, "group_id": data["group_id"],
            "sender_id": user["id"], "sender_name": user["username"],
            "sender_role": user["role"],
            "content": data.get("content",""), "msg_type": data.get("msg_type","text"),
            "file_name": data.get("file_name",""), "send_time": now
        }, room=f"group_{data['group_id']}")
    conn.close()
    return jsonify({"code": 0, "msg_id": msg_id})

@app.route('/api/group/get_new_messages')
@login_required
def group_get_new():
    user = get_current_user()
    last_id = request.args.get("last_id", 0, type=int)
    group_id = request.args.get("group_id", type=int)
    conn = get_db()
    messages = conn.execute('''
        SELECT gm.*, u.username as sender_name, u.role as sender_role
        FROM group_messages gm JOIN users u ON gm.sender_id = u.id
        WHERE gm.group_id=? AND gm.id > ?
        ORDER BY gm.send_time ASC
    ''', (group_id, last_id)).fetchall()
    # 更新最后阅读ID（兼容旧版方式）
    if messages:
        last_msg_id = messages[-1]["id"]
        existing = conn.execute("SELECT id FROM group_message_read WHERE group_id=? AND user_id=?", (group_id, user["id"])).fetchone()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if existing:
            conn.execute("UPDATE group_message_read SET last_read_id=?, read_time=? WHERE id=?", (last_msg_id, now, existing["id"]))
        else:
            conn.execute("INSERT INTO group_message_read (group_id, user_id, last_read_id, read_time) VALUES (?,?,?,?)", (group_id, user["id"], last_msg_id, now))
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "data": [dict(m) for m in messages]})

@app.route('/api/groups')
@login_required
def api_groups():
    user = get_current_user()
    conn = get_db()
    groups = conn.execute('''
        SELECT g.*, (SELECT COUNT(*) FROM group_members WHERE group_id=g.id) as member_count
        FROM groups g JOIN group_members gm ON g.id = gm.group_id
        WHERE gm.user_id=?
    ''', (user["id"],)).fetchall()
    conn.close()
    return jsonify({"code": 0, "data": [dict(g) for g in groups]})

# ===================== 文件中心 =====================
@app.route('/files')
@app.route('/files/<int:folder_id>')
@login_required
def file_center(folder_id=None):
    user = get_current_user()
    conn = get_db()
    dept_tree = get_department_tree(conn)
    # 兼容旧版：folder_id=0视为根目录
    if folder_id == 0:
        folder_id = None
    # 文件夹（根目录显示parent_id IS NULL或parent_id=0）
    if folder_id is None:
        folders = conn.execute("SELECT * FROM folders WHERE is_deleted=0 AND (parent_id IS NULL OR parent_id=0) ORDER BY name").fetchall()
        files = conn.execute("SELECT * FROM files WHERE is_deleted=0 AND (folder_id IS NULL OR folder_id=0) ORDER BY upload_time DESC").fetchall()
    else:
        folders = conn.execute("SELECT * FROM folders WHERE is_deleted=0 AND parent_id=? ORDER BY name", (folder_id,)).fetchall()
        files = conn.execute("SELECT * FROM files WHERE is_deleted=0 AND folder_id=? ORDER BY upload_time DESC", (folder_id,)).fetchall()
    # 权限过滤
    visible_folders = []
    for f in folders:
        if can_access_file(user, f):
            visible_folders.append(dict(f))
        else:
            d = dict(f)
            d["locked"] = True
            visible_folders.append(d)
    visible_files = []
    for f in files:
        if can_access_file(user, f):
            visible_files.append(dict(f))
        else:
            d = dict(f)
            d["locked"] = True
            visible_files.append(d)
    # 面包屑
    breadcrumbs = []
    fid = folder_id
    while fid:
        f = conn.execute("SELECT * FROM folders WHERE id=?", (fid,)).fetchone()
        if f:
            breadcrumbs.insert(0, dict(f))
            fid = f["parent_id"]
        else:
            break
    # 查询所有用户（用于机密文件选择可访问人员）
    all_users = conn.execute("SELECT id, username, department_id FROM users WHERE is_approved=1 ORDER BY username").fetchall()
    all_users = [dict(u) for u in all_users]
    # 查询所有部门（平铺，用于下拉选择）
    all_depts = conn.execute("SELECT id, name, parent_id FROM departments ORDER BY id").fetchall()
    all_depts = [dict(d) for d in all_depts]
    conn.close()
    return render_template("files.html", user=user, folders=visible_folders, files=visible_files,
                           current_folder_id=folder_id, breadcrumbs=breadcrumbs,
                           dept_tree=dept_tree, all_depts=all_depts, all_users=all_users, format_size=format_size,
                           unread_total=get_unread_count(user["id"]))

@app.route('/folder/create', methods=['POST'])
@login_required
def create_folder():
    user = get_current_user()
    name = request.form.get("name", "").strip()
    parent_id = request.form.get("parent_id", type=int)
    dept_id = request.form.get("department_id", type=int)
    sec_level = request.form.get("security_level", "普通")
    allowed_list = request.form.getlist("allowed_user_ids")
    allowed = ",".join(allowed_list) if allowed_list else ""
    if not name:
        return redirect(url_for("file_center", folder_id=parent_id))
    # 权限检查：秘密/机密只有高层及以上能创建
    if SECURITY_LEVEL.get(sec_level, 1) >= 3 and get_user_level(user) < 4:
        sec_level = "普通"
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    conn.execute('''INSERT INTO folders (name, parent_id, department_id, security_level, allowed_user_ids, creator_id, create_time)
                    VALUES (?,?,?,?,?,?,?)''',
                 (name, parent_id, dept_id, sec_level, allowed, user["id"], now))
    conn.commit()
    conn.close()
    add_audit_log("创建文件夹", name, f"密级:{sec_level}")
    return redirect(url_for("file_center", folder_id=parent_id))

@app.route('/upload', methods=['POST'])
@login_required
def upload_file():
    user = get_current_user()
    if "file" not in request.files or request.files["file"].filename == "":
        return redirect(url_for("file_center"))
    file = request.files["file"]
    folder_id = request.form.get("folder_id", type=int)
    dept_id = request.form.get("department_id", type=int)
    sec_level = request.form.get("security_level", "普通")
    allowed_list = request.form.getlist("allowed_user_ids")
    allowed = ",".join(allowed_list) if allowed_list else ""
    if SECURITY_LEVEL.get(sec_level, 1) >= 3 and get_user_level(user) < 4:
        sec_level = "普通"
    if SECURITY_LEVEL.get(sec_level, 1) >= 2 and get_user_level(user) < 3:
        sec_level = "普通"
    try:
        ext = os.path.splitext(file.filename)[1].lower()
        stored_name = str(uuid.uuid4()) + ext
        save_path = os.path.join(FILE_STORE, stored_name)
        file.save(save_path)
        file_size = os.path.getsize(save_path)
        file_type = "image" if ext in [".jpg",".jpeg",".png",".gif",".bmp",".webp",".svg"] else \
                    "pdf" if ext == ".pdf" else \
                    "video" if ext in [".mp4",".webm",".ogg",".mov",".avi",".mkv"] else \
                    "audio" if ext in [".mp3",".wav",".ogg",".flac",".aac",".m4a"] else \
                    "text" if ext in [".txt",".md",".csv",".json",".xml",".html",".css",".js",".py",".java",".cpp",".c",".h"] else \
                    "office" if ext in [".doc",".docx",".xls",".xlsx",".ppt",".pptx"] else "other"
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn = get_db()
        conn.execute('''INSERT INTO files (filename, stored_name, save_name, original_name, folder_id, department_id, security_level, allowed_user_ids, uploader_id, file_size, file_type, upload_time)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                     (file.filename, stored_name, stored_name, file.filename, folder_id, dept_id, sec_level, allowed, user["id"], file_size, file_type, now))
        conn.commit()
        conn.close()
        add_audit_log("上传文件", file.filename, f"密级:{sec_level}, 大小:{format_size(file_size)}")
    except Exception as e:
        print(f"[文件上传错误] {e}")
        import traceback
        traceback.print_exc()
    return redirect(url_for("file_center", folder_id=folder_id))

@app.route('/file/download/<int:file_id>')
@login_required
def download_file(file_id):
    user = get_current_user()
    conn = get_db()
    f = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
    if not f or f["is_deleted"]:
        conn.close()
        abort(404)
    if not can_access_file(user, f):
        conn.close()
        abort(403)
    add_audit_log("下载文件", f["filename"])
    conn.close()
    return send_from_directory(FILE_STORE, f["stored_name"], as_attachment=True, download_name=f["filename"])

@app.route('/file/raw/<int:file_id>')
@login_required
def get_file_raw(file_id):
    user = get_current_user()
    conn = get_db()
    f = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
    if not f or f["is_deleted"]:
        conn.close()
        abort(404)
    if not can_access_file(user, f):
        conn.close()
        abort(403)
    conn.close()
    return send_from_directory(FILE_STORE, f["stored_name"])

@app.route('/file/preview/<int:file_id>')
@login_required
def file_preview(file_id):
    user = get_current_user()
    conn = get_db()
    f = conn.execute("SELECT f.*, u.real_name as uploader_real_name, u.username as uploader_username FROM files f LEFT JOIN users u ON f.uploader_id=u.id WHERE f.id=?", (file_id,)).fetchone()
    conn.close()
    if not f or f["is_deleted"]:
        abort(404)
    if not can_access_file(user, f):
        abort(403)
    file_dict = dict(f)
    file_dict["uploader_name"] = f["uploader_real_name"] or f["uploader_username"] or "未知"
    
    # 文本文件读取内容
    file_content = ""
    if f["file_type"] == "text":
        try:
            file_path = os.path.join(FILE_STORE, f["stored_name"])
            with open(file_path, 'r', encoding='utf-8', errors='ignore') as fp:
                file_content = fp.read(50000)  # 最多读取50KB
        except:
            file_content = "[文件读取失败]"
    
    return render_template("file_preview.html", user=user, file_info=file_dict, format_size=format_size,
                           file_content=file_content,
                           unread_total=get_unread_count(user["id"]))

@app.route('/file/delete/<int:file_id>', methods=['POST'])
@login_required
def delete_file(file_id):
    user = get_current_user()
    conn = get_db()
    f = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
    if not f:
        conn.close()
        return jsonify({"code": 1, "msg": "文件不存在"})
    # 权限：本人、高层领导及以上、管理员/超管可删
    user_level = get_user_level(user)
    is_owner = (f["uploader_id"] == user["id"])
    is_senior = (user_level >= 4)
    is_admin = (user_level >= 5)
    if not (is_owner or is_senior or is_admin):
        conn.close()
        return jsonify({"code": 2, "msg": "无权限删除（仅本人、高层领导、管理员可删除）"})
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("UPDATE files SET is_deleted=1, delete_time=? WHERE id=?", (now, file_id))
    conn.execute("INSERT INTO recycle_bin (item_type, item_id, item_name, deleter_id, delete_time) VALUES (?,?,?,?,?)",
                 ("file", file_id, f["filename"], user["id"], now))
    if SECURITY_LEVEL.get(f["security_level"], 1) >= 3:
        add_audit_log("删除文件", f["filename"], f"密级:{f['security_level']}")
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "msg": "已放入回收站"})

@app.route('/api/files/batch_delete', methods=['POST'])
@login_required
def batch_delete_files():
    """批量删除文件（仅管理员/超管）"""
    user = get_current_user()
    if get_user_level(user) < 5:
        return jsonify({"code": 1, "msg": "仅管理员可批量删除"})
    data = request.get_json()
    file_ids = data.get("file_ids", [])
    if not file_ids:
        return jsonify({"code": 1, "msg": "未选择文件"})
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    deleted = 0
    for fid in file_ids:
        f = conn.execute("SELECT * FROM files WHERE id=? AND is_deleted=0", (fid,)).fetchone()
        if f:
            conn.execute("UPDATE files SET is_deleted=1, delete_time=? WHERE id=?", (now, fid))
            conn.execute("INSERT INTO recycle_bin (item_type, item_id, item_name, deleter_id, delete_time) VALUES (?,?,?,?,?)",
                         ("file", fid, f["filename"], user["id"], now))
            deleted += 1
    conn.commit()
    conn.close()
    add_audit_log("批量删除文件", f"{deleted}个文件", "")
    return jsonify({"code": 0, "msg": f"已删除{deleted}个文件"})

@app.route('/folder/delete/<int:folder_id>', methods=['POST'])
@login_required
def delete_folder(folder_id):
    user = get_current_user()
    conn = get_db()
    f = conn.execute("SELECT * FROM folders WHERE id=?", (folder_id,)).fetchone()
    if not f:
        conn.close()
        return jsonify({"code": 1, "msg": "文件夹不存在"})
    # 权限：创建者、高层领导及以上、管理员/超管可删
    user_level = get_user_level(user)
    is_owner = (f["creator_id"] == user["id"])
    is_senior = (user_level >= 4)
    is_admin = (user_level >= 5)
    if not (is_owner or is_senior or is_admin):
        conn.close()
        return jsonify({"code": 2, "msg": "无权限删除（仅创建者、高层领导、管理员可删除）"})
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("UPDATE folders SET is_deleted=1, delete_time=? WHERE id=?", (now, folder_id))
    conn.execute("INSERT INTO recycle_bin (item_type, item_id, item_name, deleter_id, delete_time) VALUES (?,?,?,?,?)",
                 ("folder", folder_id, f["name"], user["id"], now))
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "msg": "已放入回收站"})
@app.route('/recycle_bin')
@login_required
def recycle_bin():
    user = get_current_user()
    conn = get_db()
    items = conn.execute('''
        SELECT r.*, u.username as deleter_name FROM recycle_bin r
        LEFT JOIN users u ON r.deleter_id = u.id
        WHERE r.restore_time IS NULL
        ORDER BY r.delete_time DESC
    ''').fetchall()
    conn.close()
    return render_template("recycle_bin.html", user=user, items=[dict(i) for i in items],
                           unread_total=get_unread_count(user["id"]))

@app.route('/recycle_bin/restore/<int:item_id>', methods=['POST'])
@login_required
def restore_item(item_id):
    user = get_current_user()
    if get_user_level(user) < 5:
        return jsonify({"code": 1, "msg": "无权限"})
    conn = get_db()
    item = conn.execute("SELECT * FROM recycle_bin WHERE id=?", (item_id,)).fetchone()
    if item:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if item["item_type"] == "file":
            conn.execute("UPDATE files SET is_deleted=0 WHERE id=?", (item["item_id"],))
        else:
            conn.execute("UPDATE folders SET is_deleted=0 WHERE id=?", (item["item_id"],))
        conn.execute("UPDATE recycle_bin SET restore_time=? WHERE id=?", (now, item_id))
        conn.commit()
    conn.close()
    return jsonify({"code": 0, "msg": "已恢复"})

# ===================== 通知 =====================
@app.route('/notifications')
@login_required
def notifications():
    user = get_current_user()
    can_publish = get_user_level(user) >= 3
    conn = get_db()
    # 标记所有通知为已读
    all_notifs = conn.execute("SELECT id FROM notifications").fetchall()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for n in all_notifs:
        existing = conn.execute("SELECT id FROM notification_read WHERE notification_id=? AND user_id=?", (n["id"], user["id"])).fetchone()
        if not existing:
            conn.execute("INSERT INTO notification_read (notification_id, user_id, read_time) VALUES (?,?,?)", (n["id"], user["id"], now))
    conn.commit()
    notifs = conn.execute('''
        SELECT n.*, u.username as publisher_name,
            EXISTS(SELECT 1 FROM notification_read WHERE notification_id=n.id AND user_id=?) as is_read
        FROM notifications n LEFT JOIN users u ON n.publisher_id = u.id
        ORDER BY CASE n.priority WHEN '置顶' THEN 1 WHEN '紧急' THEN 2 ELSE 3 END, n.publish_time DESC
    ''', (user["id"],)).fetchall()
    conn.close()
    return render_template("notifications.html", user=user, notifications=[dict(n) for n in notifs],
                           can_publish=can_publish, unread_total=get_unread_count(user["id"]))

@app.route('/notification/publish', methods=['POST'])
@login_required
def publish_notification():
    user = get_current_user()
    if get_user_level(user) < 3:
        return jsonify({"code": 1, "msg": "无权限"})
    title = request.form.get("title", "").strip()
    content = request.form.get("content", "").strip()
    priority = request.form.get("priority", "日常")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    conn.execute("INSERT INTO notifications (title, content, priority, publisher_id, publish_time) VALUES (?,?,?,?,?)",
                 (title, content, priority, user["id"], now))
    conn.commit()
    conn.close()
    add_audit_log("发布通知", title, f"优先级:{priority}")
    if socketio:
        socketio.emit('new_notification', {"title": title, "content": content, "priority": priority})
    return redirect(url_for("notifications"))

@app.route('/notification/delete/<int:notif_id>', methods=['POST'])
@login_required
def delete_notification(notif_id):
    user = get_current_user()
    conn = get_db()
    notif = conn.execute("SELECT * FROM notifications WHERE id=?", (notif_id,)).fetchone()
    if not notif:
        conn.close()
        return jsonify({"code": 1, "msg": "不存在"})
    if notif["publisher_id"] != user["id"] and get_user_level(user) < 5:
        conn.close()
        return jsonify({"code": 2, "msg": "无权限"})
    conn.execute("DELETE FROM notifications WHERE id=?", (notif_id,))
    conn.execute("DELETE FROM notification_read WHERE notification_id=?", (notif_id,))
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "msg": "删除成功"})

# ===================== 审批 =====================
def get_application_current_level(app_id):
    """获取申请当前审批到哪一级别（返回当前应审批的级别，None表示已结束）"""
    conn = get_db()
    approvers = conn.execute("SELECT approver_level, status FROM application_approvers WHERE application_id=? ORDER BY approver_level ASC", (app_id,)).fetchall()
    conn.close()
    if not approvers:
        return None
    # 按级别分组
    levels = {}
    for a in approvers:
        lvl = a["approver_level"]
        if lvl not in levels:
            levels[lvl] = []
        levels[lvl].append(a["status"])
    # 检查每一级别是否全部完成
    for lvl in sorted(levels.keys()):
        statuses = levels[lvl]
        if any(s == 'rejected' for s in statuses):
            return -1  # 已拒绝
        if all(s == 'approved' for s in statuses):
            continue
        return lvl  # 当前级别
    return None  # 全部通过

@app.route('/applications')
@login_required
def applications():
    user = get_current_user()
    conn = get_db()
    user_level = get_user_level(user)
    # 我发起的申请
    my_apps = conn.execute("SELECT a.*, u.real_name as applicant_name FROM applications a JOIN users u ON a.applicant_id = u.id WHERE a.applicant_id=? ORDER BY a.apply_time DESC", (user["id"],)).fetchall()
    my_apps = [dict(a) for a in my_apps]
    # 为每个申请添加审批记录和审批人列表
    for app in my_apps:
        records = conn.execute("SELECT * FROM approval_records WHERE application_id=? ORDER BY step ASC", (app["id"],)).fetchall()
        app["approval_records"] = [dict(r) for r in records]
        approvers = conn.execute("SELECT aa.*, u.real_name, u.username, u.role FROM application_approvers aa JOIN users u ON aa.approver_id=u.id WHERE aa.application_id=? ORDER BY aa.approver_level ASC", (app["id"],)).fetchall()
        app["approvers_list"] = [dict(a) for a in approvers]
        # 计算每个级别的审批状态（用于进度条显示）
        level_status = {}
        for a in approvers:
            lvl = a["approver_level"]
            if lvl not in level_status:
                level_status[lvl] = {"approved": 0, "rejected": 0, "pending": 0, "cancelled": 0, "total": 0}
            level_status[lvl]["total"] += 1
            if a["status"] == "approved":
                level_status[lvl]["approved"] += 1
            elif a["status"] == "rejected":
                level_status[lvl]["rejected"] += 1
            elif a["status"] == "cancelled":
                level_status[lvl]["cancelled"] += 1
            else:
                level_status[lvl]["pending"] += 1
        # 确定每个级别的显示状态
        app["level_display"] = {}
        for lvl, stats in level_status.items():
            if stats["rejected"] > 0:
                app["level_display"][lvl] = "rejected"
            elif stats["cancelled"] > 0 and stats["approved"] < stats["total"]:
                app["level_display"][lvl] = "cancelled"
            elif stats["approved"] == stats["total"]:
                app["level_display"][lvl] = "done"
            else:
                app["level_display"][lvl] = "pending"
    # 待我审批的：从application_approvers表查询
    pending = []
    # 新逻辑：从application_approvers表查询
    pending_rows = conn.execute('''
        SELECT DISTINCT a.*, u.username as applicant_name, u.real_name 
        FROM applications a 
        JOIN users u ON a.applicant_id = u.id 
        JOIN application_approvers aa ON aa.application_id = a.id
        WHERE a.status='pending' AND aa.approver_id=? AND aa.status='pending'
        ORDER BY a.apply_time DESC
    ''', (user["id"],)).fetchall()
    for app in pending_rows:
        app = dict(app)
        # 检查是否真的轮到当前用户审批（前面级别都通过了）
        current_lvl = get_application_current_level(app["id"])
        aa = conn.execute("SELECT * FROM application_approvers WHERE application_id=? AND approver_id=?", (app["id"], user["id"])).fetchone()
        if aa and current_lvl == aa["approver_level"]:
            records = conn.execute("SELECT * FROM approval_records WHERE application_id=? ORDER BY step ASC", (app["id"],)).fetchall()
            app["approval_records"] = [dict(r) for r in records]
            approvers = conn.execute("SELECT aa.*, u.real_name, u.username, u.role FROM application_approvers aa JOIN users u ON aa.approver_id=u.id WHERE aa.application_id=? ORDER BY aa.approver_level ASC", (app["id"],)).fetchall()
            app["approvers_list"] = [dict(a) for a in approvers]
            # 计算每个级别的审批状态（用于进度条显示）
            level_status = {}
            for a in approvers:
                lvl = a["approver_level"]
                if lvl not in level_status:
                    level_status[lvl] = {"approved": 0, "rejected": 0, "pending": 0, "cancelled": 0, "total": 0}
                level_status[lvl]["total"] += 1
                if a["status"] == "approved":
                    level_status[lvl]["approved"] += 1
                elif a["status"] == "rejected":
                    level_status[lvl]["rejected"] += 1
                elif a["status"] == "cancelled":
                    level_status[lvl]["cancelled"] += 1
                else:
                    level_status[lvl]["pending"] += 1
            app["level_display"] = {}
            for lvl, stats in level_status.items():
                if stats["rejected"] > 0:
                    app["level_display"][lvl] = "rejected"
                elif stats["cancelled"] > 0 and stats["approved"] < stats["total"]:
                    app["level_display"][lvl] = "cancelled"
                elif stats["approved"] == stats["total"]:
                    app["level_display"][lvl] = "done"
                else:
                    app["level_display"][lvl] = "pending"
            pending.append(app)
    # 旧数据兼容：没有application_approvers记录的申请，按旧逻辑（current_step匹配用户级别）
    if user_level >= 2 and user_level <= 4:
        old_pending = conn.execute('''
            SELECT a.*, u.username as applicant_name, u.real_name 
            FROM applications a 
            JOIN users u ON a.applicant_id = u.id 
            WHERE a.status='pending' AND a.current_step = ?
              AND a.id NOT IN (SELECT DISTINCT application_id FROM application_approvers)
            ORDER BY a.apply_time DESC
        ''', (user_level,)).fetchall()
        for app in old_pending:
            app = dict(app)
            records = conn.execute("SELECT * FROM approval_records WHERE application_id=? ORDER BY step ASC", (app["id"],)).fetchall()
            app["approval_records"] = [dict(r) for r in records]
            app["approvers_list"] = []
            pending.append(app)
    # 我已审批的
    approved_by_me = conn.execute('''
        SELECT a.*, u.username as applicant_name, u.real_name, 
               ar.action as my_action, ar.comment as my_comment, ar.approve_time as my_approve_time,
               aa.approver_level
        FROM applications a 
        JOIN users u ON a.applicant_id = u.id 
        JOIN approval_records ar ON ar.application_id = a.id
        LEFT JOIN application_approvers aa ON aa.application_id = a.id AND aa.approver_id = ar.approver_id
        WHERE ar.approver_id = ? 
        ORDER BY ar.approve_time DESC
    ''', (user["id"],)).fetchall()
    # 获取各级别用户列表（用于新建申请时选择审批人）
    dept_managers = conn.execute("SELECT id, real_name, username, role FROM users WHERE role='部门主管' AND is_approved=1 AND is_deleted=0 ORDER BY id").fetchall()
    mid_leaders = conn.execute("SELECT id, real_name, username, role FROM users WHERE role='中层领导' AND is_approved=1 AND is_deleted=0 ORDER BY id").fetchall()
    top_leaders = conn.execute("SELECT id, real_name, username, role FROM users WHERE role='高层领导' AND is_approved=1 AND is_deleted=0 ORDER BY id").fetchall()
    # 所有用户列表（用于抄送人选择）
    all_users = conn.execute("SELECT id, real_name, username FROM users WHERE is_approved=1 AND is_deleted=0 ORDER BY id").fetchall()
    conn.close()
    return render_template("applications.html", user=user, my_apps=my_apps,
                           pending=pending, approved_by_me=[dict(a) for a in approved_by_me],
                           user_level=user_level, unread_total=get_unread_count(user["id"]),
                           dept_managers=[dict(u) for u in dept_managers],
                           mid_leaders=[dict(u) for u in mid_leaders],
                           top_leaders=[dict(u) for u in top_leaders],
                           all_users=[dict(u) for u in all_users])

@app.route('/application/submit', methods=['POST'])
@login_required
def submit_application():
    user = get_current_user()
    app_type = request.form.get("app_type", "").strip() or "其他"
    title = request.form.get("title", "").strip()
    content = request.form.get("content", "").strip()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    user_level = get_user_level(user)
    dept_id = user.get("department_id", 0) or 0

    # 获取选择的审批人
    dept_manager_ids = request.form.getlist("dept_managers")  # 部门主管
    mid_leader_ids = request.form.getlist("mid_leaders")      # 中层领导
    top_leader_ids = request.form.getlist("top_leaders")      # 高层领导
    cc_user_ids = request.form.getlist("cc_users")            # 抄送人

    # 高层领导申请：直接通过，知会所有高层
    if user_level >= 4:
        status = "approved"
        current_step = 4
        finish_time = now
        approvers_config = {"notify_all_top": True}
    else:
        status = "pending"
        finish_time = None
        # 验证至少选择一个审批人
        all_selected = dept_manager_ids + mid_leader_ids + top_leader_ids
        if not all_selected:
            conn.close()
            return redirect(url_for("applications"))
        # 根据申请人级别确定可选范围
        approvers_config = {
            "dept_managers": [int(x) for x in dept_manager_ids],
            "mid_leaders": [int(x) for x in mid_leader_ids],
            "top_leaders": [int(x) for x in top_leader_ids]
        }
        # 确定起始审批级别
        if dept_manager_ids:
            current_step = 2
        elif mid_leader_ids:
            current_step = 3
        else:
            current_step = 4

    try:
        # 确定第一个审批人ID
        first_approver_id = 0
        if user_level < 4:
            if dept_manager_ids:
                first_approver_id = int(dept_manager_ids[0])
            elif mid_leader_ids:
                first_approver_id = int(mid_leader_ids[0])
            elif top_leader_ids:
                first_approver_id = int(top_leader_ids[0])
        
        execute_with_retry(conn, "INSERT INTO applications (applicant_id, app_type, apply_type, title, content, status, current_step, apply_time, finish_time, department_id, approvers_json, first_approver_id, create_time, cc_user_ids) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (user["id"], app_type, app_type, title, content, status, current_step, now, finish_time, dept_id, json.dumps(approvers_config, ensure_ascii=False), first_approver_id, now, ','.join(cc_user_ids) if cc_user_ids else ''))
        app_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        # 写入审批人列表（批量插入提升性能）
        if user_level < 4:
            approver_rows = []
            for uid in dept_manager_ids:
                approver_rows.append((app_id, int(uid), 2, 'pending'))
            for uid in mid_leader_ids:
                approver_rows.append((app_id, int(uid), 3, 'pending'))
            for uid in top_leader_ids:
                approver_rows.append((app_id, int(uid), 4, 'pending'))
            if approver_rows:
                conn.executemany("INSERT OR IGNORE INTO application_approvers (application_id, approver_id, approver_level, status) VALUES (?,?,?,?)", approver_rows)
            # 给第一级审批人发送通知消息（批量插入）
            first_level = 2 if dept_manager_ids else (3 if mid_leader_ids else 4)
            first_approvers = [int(x) for x in (dept_manager_ids if first_level==2 else (mid_leader_ids if first_level==3 else top_leader_ids))]
            notify_content = f"📋 您有一条新的审批申请\n类型：{app_type}\n标题：{title}\n申请人：{user['real_name'] or user['username']}\n请前往审批中心处理"
            msg_rows = [(user["id"], aid, notify_content, 'system', 0, now) for aid in first_approvers]
            if msg_rows:
                conn.executemany("INSERT INTO messages (sender_id, receiver_id, content, msg_type, is_read, send_time) VALUES (?,?,?,?,?,?)", msg_rows)
            # 给抄送人发送通知
            if cc_user_ids:
                cc_content = f"📋 审批申请抄送\n类型：{app_type}\n标题：{title}\n申请人：{user['real_name'] or user['username']}\n您被抄送至该审批，可查看详情"
                cc_rows = [(user["id"], int(cid), cc_content, 'system', 0, now) for cid in cc_user_ids]
                if cc_rows:
                    conn.executemany("INSERT INTO messages (sender_id, receiver_id, content, msg_type, is_read, send_time) VALUES (?,?,?,?,?,?)", cc_rows)
        else:
            # 高层申请：知会所有高层
            all_top = conn.execute("SELECT id FROM users WHERE role='高层领导' AND is_approved=1").fetchall()
            approver_rows = []
            record_rows = []
            msg_rows = []
            notify_content = f"📢 高层领导申请知会\n类型：{app_type}\n标题：{title}\n申请人：{user['real_name'] or user['username']}\n已自动通过"
            for t in all_top:
                approver_rows.append((app_id, t["id"], 4, 'approved'))
                record_rows.append((app_id, t["id"], "系统知会", "高层领导", 4, "approve", "高层申请自动通过，知会", now, 'approved'))
                msg_rows.append((user["id"], t["id"], notify_content, 'system', 0, now))
            if approver_rows:
                conn.executemany("INSERT OR IGNORE INTO application_approvers (application_id, approver_id, approver_level, status) VALUES (?,?,?,?)", approver_rows)
            if record_rows:
                conn.executemany("INSERT INTO approval_records (application_id, approver_id, approver_name, approver_role, step, action, comment, approve_time, status) VALUES (?,?,?,?,?,?,?,?,?)", record_rows)
            if msg_rows:
                conn.executemany("INSERT INTO messages (sender_id, receiver_id, content, msg_type, is_read, send_time) VALUES (?,?,?,?,?,?)", msg_rows)
        conn.commit()
        conn.close()
        add_audit_log("提交审批", title, f"类型:{app_type}")
    except Exception as e:
        try:
            conn.rollback()
            conn.close()
        except:
            pass
        print(f"[审批提交错误] {e}")
        import traceback
        traceback.print_exc()
    return redirect(url_for("applications"))

@app.route('/application/approve/<int:app_id>', methods=['POST'])
@login_required
def approve_application(app_id):
    user = get_current_user()
    action = request.form.get("action", "approve")
    comment = request.form.get("comment", "")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    app = conn.execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone()
    if not app:
        conn.close()
        return redirect(url_for("applications"))
    user_level = get_user_level(user)
    # 检查是否有application_approvers记录（新逻辑）
    aa_count = conn.execute("SELECT COUNT(*) as c FROM application_approvers WHERE application_id=?", (app_id,)).fetchone()["c"]
    if aa_count > 0:
        # 新逻辑：检查当前用户是否是该申请的审批人
        aa = conn.execute("SELECT * FROM application_approvers WHERE application_id=? AND approver_id=? AND status='pending'", (app_id, user["id"])).fetchone()
        if not aa:
            conn.close()
            return redirect(url_for("applications"))
        # 检查是否轮到当前级别
        current_lvl = get_application_current_level(app_id)
        if current_lvl != aa["approver_level"]:
            conn.close()
            return redirect(url_for("applications"))
        # 记录审批记录
        record_status = 'approved' if action == 'approve' else 'rejected'
        conn.execute("INSERT INTO approval_records (application_id, approver_id, approver_name, approver_role, step, action, comment, approve_time, status) VALUES (?,?,?,?,?,?,?,?,?)",
                     (app_id, user["id"], user["real_name"] or user["username"], user["role"], aa["approver_level"], action, comment, now, record_status))
        # 更新审批人状态（统一使用 approved/rejected）
        new_status = 'approved' if action == 'approve' else 'rejected'
        conn.execute("UPDATE application_approvers SET status=?, approve_time=?, comment=? WHERE id=?",
                     (new_status, now, comment, aa["id"]))
        if action == "reject":
            conn.execute("UPDATE applications SET status='rejected', finish_time=? WHERE id=?", (now, app_id))
            conn.execute("UPDATE application_approvers SET status='rejected' WHERE application_id=? AND status='pending'", (app_id,))
        else:
            # 检查当前级别是否全部通过
            level_approvers = conn.execute("SELECT status FROM application_approvers WHERE application_id=? AND approver_level=?", (app_id, aa["approver_level"])).fetchall()
            all_approved = all(a["status"] == 'approved' for a in level_approvers)
            if all_approved:
                next_level = conn.execute("SELECT MIN(approver_level) as nl FROM application_approvers WHERE application_id=? AND approver_level>? AND status='pending'", (app_id, aa["approver_level"])).fetchone()
                if next_level and next_level["nl"]:
                    conn.execute("UPDATE applications SET current_step=? WHERE id=?", (next_level["nl"], app_id))
                else:
                    conn.execute("UPDATE applications SET status='approved', current_step=5, finish_time=? WHERE id=?", (now, app_id))
    else:
        # 旧数据兼容：按current_step匹配用户级别
        current_step = app["current_step"]
        if user_level != current_step:
            conn.close()
            return redirect(url_for("applications"))
        record_status = 'approved' if action == 'approve' else 'rejected'
        conn.execute("INSERT INTO approval_records (application_id, approver_id, approver_name, approver_role, step, action, comment, approve_time, status) VALUES (?,?,?,?,?,?,?,?,?)",
                     (app_id, user["id"], user["real_name"] or user["username"], user["role"], current_step, action, comment, now, record_status))
        if action == "reject":
            conn.execute("UPDATE applications SET status='rejected', finish_time=? WHERE id=?", (now, app_id))
        else:
            next_step = current_step + 1
            if next_step > 4:
                conn.execute("UPDATE applications SET status='approved', current_step=?, finish_time=? WHERE id=?", (next_step, now, app_id))
            else:
                conn.execute("UPDATE applications SET current_step=? WHERE id=?", (next_step, app_id))

    # 发送通知消息
    app_after = conn.execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone()
    applicant_id = app["applicant_id"]
    if action == "reject":
        # 通知申请人被拒绝
        reject_msg = f"❌ 您的审批申请已被拒绝\n标题：{app['title']}\n审批人：{user['real_name'] or user['username']}\n意见：{comment or '无'}"
        conn.execute("INSERT INTO messages (sender_id, receiver_id, content, msg_type, is_read, send_time) VALUES (?,?,?,?,?,?)",
                     (user["id"], applicant_id, reject_msg, 'system', 0, now))
    elif app_after and app_after["status"] == "approved":
        # 通知申请人审批通过
        approve_msg = f"✅ 您的审批申请已通过\n标题：{app['title']}\n审批人：{user['real_name'] or user['username']}"
        conn.execute("INSERT INTO messages (sender_id, receiver_id, content, msg_type, is_read, send_time) VALUES (?,?,?,?,?,?)",
                     (user["id"], applicant_id, approve_msg, 'system', 0, now))
    elif aa_count > 0:
        # 检查是否进入下一级，通知下一级审批人
        current_lvl = get_application_current_level(app_id)
        if current_lvl:
            next_approvers = conn.execute("SELECT approver_id FROM application_approvers WHERE application_id=? AND approver_level=? AND status='pending'", (app_id, current_lvl)).fetchall()
            next_msg = f"📋 您有一条新的审批申请\n标题：{app['title']}\n类型：{app['app_type']}\n上一级已通过，请前往审批中心处理"
            for na in next_approvers:
                conn.execute("INSERT INTO messages (sender_id, receiver_id, content, msg_type, is_read, send_time) VALUES (?,?,?,?,?,?)",
                             (user["id"], na["approver_id"], next_msg, 'system', 0, now))

    conn.commit()
    conn.close()
    add_audit_log("审批处理", app["title"], f"动作:{action}")
    return redirect(url_for("applications"))

# 取消申请
@app.route('/application/<int:app_id>/cancel', methods=['POST'])
@login_required
def cancel_application(app_id):
    user = get_current_user()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    app = conn.execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone()
    if not app:
        conn.close()
        return redirect(url_for("applications"))
    # 只能取消自己的申请，且状态为审批中
    if app["applicant_id"] != user["id"]:
        conn.close()
        return redirect(url_for("applications"))
    if app["status"] != "pending":
        conn.close()
        return redirect(url_for("applications"))
    # 更新申请状态为已取消
    conn.execute("UPDATE applications SET status='cancelled', finish_time=? WHERE id=?", (now, app_id))
    # 更新所有待审批人的状态为cancelled
    conn.execute("UPDATE application_approvers SET status='cancelled' WHERE application_id=? AND status='pending'", (app_id,))
    # 通知所有待审批人申请已取消
    pending_approvers = conn.execute("SELECT approver_id FROM application_approvers WHERE application_id=? AND status='cancelled'", (app_id,)).fetchall()
    cancel_msg = f"⚠️ 审批申请已被申请人取消\n标题：{app['title']}\n类型：{app['app_type']}\n申请人：{user['real_name'] or user['username']}"
    for pa in pending_approvers:
        conn.execute("INSERT INTO messages (sender_id, receiver_id, content, msg_type, is_read, send_time) VALUES (?,?,?,?,?,?)",
                     (user["id"], pa["approver_id"], cancel_msg, 'system', 0, now))
    conn.commit()
    conn.close()
    add_audit_log("取消申请", app["title"], f"申请ID:{app_id}")
    return redirect(url_for("applications"))

# 删除申请
@app.route('/application/<int:app_id>/delete', methods=['POST'])
@login_required
def delete_application(app_id):
    user = get_current_user()
    conn = get_db()
    app = conn.execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone()
    if not app:
        conn.close()
        return redirect(url_for("applications"))
    # 只能删除自己的申请
    if app["applicant_id"] != user["id"] and get_user_level(user) < 5:
        conn.close()
        return redirect(url_for("applications"))
    # 删除相关记录（审批人、审批记录）
    conn.execute("DELETE FROM application_approvers WHERE application_id=?", (app_id,))
    conn.execute("DELETE FROM approval_records WHERE application_id=?", (app_id,))
    conn.execute("DELETE FROM applications WHERE id=?", (app_id,))
    conn.commit()
    conn.close()
    add_audit_log("删除申请", app["title"], f"申请ID:{app_id}")
    return redirect(url_for("applications"))

# ===================== 项目进度 =====================
@app.route('/project')
@login_required
def project_progress():
    user = get_current_user()
    level = get_user_level(user)
    conn = get_db()
    # 获取项目列表（有权限的）
    projects = conn.execute('''
        SELECT p.*, u.username as creator_name,
            (SELECT COUNT(*) FROM project_progress WHERE project_id=p.id) as progress_count
        FROM projects p
        LEFT JOIN users u ON p.creator_id = u.id
        WHERE p.status='active' AND (p.permission_level <= ? OR p.creator_id = ? OR ? >= 5)
        ORDER BY p.create_time DESC
    ''', (level, user["id"], level)).fetchall()
    projects_list = []
    for p in projects:
        p = dict(p)
        # 获取该项目的进度
        progresses = conn.execute('''
            SELECT pp.*, u.username as reporter_name, u.real_name,
                (SELECT COUNT(*) FROM progress_comments WHERE progress_id=pp.id) as comment_count
            FROM project_progress pp
            LEFT JOIN users u ON pp.reporter_id = u.id
            WHERE pp.project_id=?
            ORDER BY pp.report_time DESC
        ''', (p["id"],)).fetchall()
        p["progresses"] = [dict(pr) for pr in progresses]
        # 为每条进度获取批注
        for pr in p["progresses"]:
            comments = conn.execute('''
                SELECT pc.*, u.username, u.real_name FROM progress_comments pc
                LEFT JOIN users u ON pc.user_id = u.id
                WHERE pc.progress_id=? ORDER BY pc.create_time ASC
            ''', (pr["id"],)).fetchall()
            pr["comments"] = [dict(c) for c in comments]
        projects_list.append(p)
    conn.close()
    return render_template("project.html", user=user, projects=projects_list,
                           user_level=level,
                           unread_total=get_unread_count(user["id"]))

@app.route('/project/create', methods=['POST'])
@login_required
def create_project():
    user = get_current_user()
    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    permission_level = request.form.get("permission_level", 1, type=int)
    if permission_level > get_user_level(user):
        permission_level = get_user_level(user)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    conn.execute("INSERT INTO projects (name, description, creator_id, department_id, permission_level, create_time) VALUES (?,?,?,?,?,?)",
                 (name, description, user["id"], user.get("department_id", 0), permission_level, now))
    conn.commit()
    conn.close()
    add_audit_log("创建项目", name)
    return redirect(url_for("project_progress"))

@app.route('/project/<int:project_id>/progress', methods=['POST'])
@login_required
def submit_project_progress(project_id):
    user = get_current_user()
    content = request.form.get("content", "").strip()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    proj = conn.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
    if not proj:
        conn.close()
        return redirect(url_for("project_progress"))
    conn.execute("INSERT INTO project_progress (project_name, project_id, progress_content, reporter_id, permission_level, department_id, report_time) VALUES (?,?,?,?,?,?,?)",
                 (proj["name"], project_id, content, user["id"], proj["permission_level"], user.get("department_id", 0), now))
    conn.commit()
    conn.close()
    return redirect(url_for("project_progress"))

@app.route('/project/<int:project_id>/delete', methods=['POST'])
@login_required
def delete_project(project_id):
    user = get_current_user()
    conn = get_db()
    proj = conn.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
    if not proj:
        conn.close()
        return redirect(url_for("project_progress"))
    # 只有创建者和管理员可删除
    if proj["creator_id"] != user["id"] and get_user_level(user) < 5:
        conn.close()
        return redirect(url_for("project_progress"))
    # 删除项目相关数据
    progresses = conn.execute("SELECT id FROM project_progress WHERE project_id=?", (project_id,)).fetchall()
    for pr in progresses:
        conn.execute("DELETE FROM progress_comments WHERE progress_id=?", (pr["id"],))
    conn.execute("DELETE FROM project_progress WHERE project_id=?", (project_id,))
    conn.execute("DELETE FROM projects WHERE id=?", (project_id,))
    conn.commit()
    conn.close()
    add_audit_log("删除项目", proj["name"])
    return redirect(url_for("project_progress"))

@app.route('/progress/<int:progress_id>/comment', methods=['POST'])
@login_required
def comment_progress(progress_id):
    user = get_current_user()
    user_level = get_user_level(user)
    if user_level < 4:
        return jsonify({"code": 1, "msg": "无权限，仅高层领导可批注"})
    content = request.form.get("content", "").strip()
    if not content:
        return jsonify({"code": 1, "msg": "批注内容不能为空"})
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    conn.execute("INSERT INTO progress_comments (progress_id, user_id, content, create_time) VALUES (?,?,?,?)",
                 (progress_id, user["id"], content, now))
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "msg": "批注成功", "user_name": user.get("real_name") or user.get("username")})

# 删除单条进度
@app.route('/progress/<int:progress_id>/delete', methods=['POST'])
@login_required
def delete_progress(progress_id):
    user = get_current_user()
    conn = get_db()
    progress = conn.execute("SELECT * FROM project_progress WHERE id=?", (progress_id,)).fetchone()
    if not progress:
        conn.close()
        return jsonify({"code": 1, "msg": "进度不存在"}), 404
    # 只有创建人或管理员可以删除
    user_level = get_user_level(user)
    if progress["reporter_id"] != user["id"] and user_level < 5:
        conn.close()
        return jsonify({"code": 1, "msg": "无权限"}), 403
    # 删除进度和相关批注
    conn.execute("DELETE FROM progress_comments WHERE progress_id=?", (progress_id,))
    conn.execute("DELETE FROM project_progress WHERE id=?", (progress_id,))
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "msg": "删除成功"})



# ===================== 任务管理 =====================

# 获取用户列表
@app.route('/api/users')
@login_required
def api_users():
    user = get_current_user()
    conn = get_db()
    users = conn.execute("SELECT id, username, real_name, role, department_id FROM users WHERE is_approved=1 ORDER BY id").fetchall()
    conn.close()
    return jsonify({"code": 0, "users": [dict(u) for u in users]})

@app.route('/api/tasks/my')
@login_required
def my_tasks():
    user = get_current_user()
    conn = get_db()
    tasks = conn.execute('''
        SELECT t.*, u1.username as creator_name, u2.username as assignee_name
        FROM tasks t
        LEFT JOIN users u1 ON t.creator_id = u1.id
        LEFT JOIN users u2 ON t.assignee_id = u2.id
        WHERE t.creator_id=? OR t.assignee_id=?
        ORDER BY CASE WHEN t.status='completed' THEN 1 ELSE 0 END, t.create_time DESC
    ''', (user["id"], user["id"])).fetchall()
    conn.close()
    return jsonify({"code": 0, "data": [dict(t) for t in tasks]})

@app.route('/api/tasks/received')
@login_required
def received_tasks():
    user = get_current_user()
    conn = get_db()
    tasks = conn.execute('''
        SELECT t.*, u.username as creator_name
        FROM tasks t LEFT JOIN users u ON t.creator_id = u.id
        WHERE t.assignee_id=?
        ORDER BY CASE WHEN t.status='completed' THEN 1 ELSE 0 END, t.create_time DESC
    ''', (user["id"],)).fetchall()
    conn.close()
    return jsonify({"code": 0, "data": [dict(t) for t in tasks]})

@app.route('/api/tasks/created')
@login_required
def created_tasks():
    user = get_current_user()
    conn = get_db()
    tasks = conn.execute('''
        SELECT t.*, u.username as assignee_name
        FROM tasks t LEFT JOIN users u ON t.assignee_id = u.id
        WHERE t.creator_id=?
        ORDER BY CASE WHEN t.status='completed' THEN 1 ELSE 0 END, t.create_time DESC
    ''', (user["id"],)).fetchall()
    conn.close()
    return jsonify({"code": 0, "data": [dict(t) for t in tasks]})

@app.route('/api/tasks/create', methods=['POST'])
@login_required
def create_task():
    user = get_current_user()
    data = request.get_json()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    conn.execute("INSERT INTO tasks (title, content, creator_id, assignee_id, status, deadline, create_time, update_time) VALUES (?,?,?,?,?,?,?,?)",
                 (data["title"], data.get("content",""), user["id"], None, "pending", data.get("deadline"), now, now))
    conn.commit()
    conn.close()
    return jsonify({"code": 0})

@app.route('/api/tasks/assign', methods=['POST'])
@login_required
def assign_task():
    user = get_current_user()
    data = request.get_json()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    for aid in data.get("assignee_ids", []):
        conn.execute("INSERT INTO tasks (title, content, creator_id, assignee_id, status, deadline, create_time, update_time) VALUES (?,?,?,?,?,?,?,?)",
                     (data["title"], data.get("content",""), user["id"], aid, "pending", data.get("deadline"), now, now))
        if socketio:
            socketio.emit('new_task', {"title": data["title"], "from": user["username"]}, room=f"user_{aid}")
    conn.commit()
    conn.close()
    return jsonify({"code": 0})

@app.route('/api/tasks/update_status', methods=['POST'])
@login_required
def update_task_status():
    user = get_current_user()
    data = request.get_json()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    task = conn.execute("SELECT * FROM tasks WHERE id=?", (data["task_id"],)).fetchone()
    if not task:
        conn.close()
        return jsonify({"code": 1, "msg": "任务不存在"})
    # 权限：创建者、被指派人、超级管理员都可以更新状态
    if task["creator_id"] != user["id"] and task["assignee_id"] != user["id"] and get_user_level(user) < 5:
        conn.close()
        return jsonify({"code": 1, "msg": "无权限操作此任务"})
    conn.execute("UPDATE tasks SET status=?, update_time=? WHERE id=?", (data["status"], now, data["task_id"]))
    conn.commit()
    conn.close()
    return jsonify({"code": 0})

@app.route('/api/tasks/delete', methods=['POST'])
@login_required
def delete_task():
    user = get_current_user()
    data = request.get_json()
    conn = get_db()
    task = conn.execute("SELECT * FROM tasks WHERE id=?", (data["task_id"],)).fetchone()
    if not task:
        conn.close()
        return jsonify({"code": 1, "msg": "任务不存在"})
    # 权限：创建者、超级管理员可以删除；被指派人不能删除他人创建的任务
    if task["creator_id"] != user["id"] and get_user_level(user) < 5:
        conn.close()
        return jsonify({"code": 1, "msg": "无权限删除此任务"})
    conn.execute("DELETE FROM tasks WHERE id=?", (data["task_id"],))
    conn.commit()
    conn.close()
    return jsonify({"code": 0})

# RESTful风格：任务动作（接受/开始/完成）
@app.route('/api/tasks/<int:task_id>/action', methods=['POST'])
@login_required
def task_action(task_id):
    user = get_current_user()
    data = request.get_json() or {}
    action = data.get("action", "")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    task = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not task:
        conn.close()
        return jsonify({"code": 1, "msg": "任务不存在"})
    # 只有被指派人可以操作任务状态
    if task["assignee_id"] != user["id"]:
        conn.close()
        return jsonify({"code": 1, "msg": "无权限操作此任务"})
    status_map = {
        "accept": "accepted",
        "start": "in_progress",
        "complete": "completed",
        "reject": "rejected"
    }
    new_status = status_map.get(action)
    if not new_status:
        conn.close()
        return jsonify({"code": 1, "msg": "无效操作"})
    conn.execute("UPDATE tasks SET status=?, update_time=? WHERE id=?", (new_status, now, task_id))
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "msg": "操作成功"})

# RESTful风格：删除任务
@app.route('/api/tasks/<int:task_id>/delete', methods=['POST'])
@login_required
def delete_task_rest(task_id):
    user = get_current_user()
    conn = get_db()
    task = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not task:
        conn.close()
        return jsonify({"code": 1, "msg": "任务不存在"})
    if task["creator_id"] != user["id"] and task["assignee_id"] != user["id"]:
        conn.close()
        return jsonify({"code": 1, "msg": "无权限删除此任务"})
    conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "msg": "删除成功"})

# ===================== 知识库 =====================
@app.route('/knowledge')
@login_required
def knowledge_base():
    user = get_current_user()
    if get_user_level(user) < 4:
        abort(403)
    conn = get_db()
    bases = conn.execute("SELECT * FROM knowledge_bases ORDER BY create_time DESC").fetchall()
    items = conn.execute('''
        SELECT ki.*, kb.name as kb_name, u.username as creator_name
        FROM knowledge_items ki
        LEFT JOIN knowledge_bases kb ON ki.kb_id = kb.id
        LEFT JOIN users u ON ki.creator_id = u.id
        ORDER BY ki.create_time DESC LIMIT 100
    ''').fetchall()
    conn.close()
    return render_template("knowledge.html", user=user, bases=[dict(b) for b in bases],
                           items=[dict(i) for i in items], unread_total=get_unread_count(user["id"]))

@app.route('/api/knowledge/bases', methods=['POST'])
@login_required
def api_create_kb():
    user = get_current_user()
    if get_user_level(user) < 4:
        return jsonify({"code": 1, "msg": "无权限"})
    data = request.get_json()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    conn.execute("INSERT INTO knowledge_bases (name, description, creator_id, create_time) VALUES (?,?,?,?)",
                 (data["name"], data.get("description",""), user["id"], now))
    conn.commit()
    conn.close()
    return jsonify({"code": 0})

@app.route('/api/knowledge/items', methods=['POST'])
@login_required
def api_create_kb_item():
    user = get_current_user()
    if get_user_level(user) < 4:
        return jsonify({"code": 1, "msg": "无权限"})
    data = request.get_json()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    conn.execute("INSERT INTO knowledge_items (kb_id, question, answer, match_type, tags, creator_id, create_time) VALUES (?,?,?,?,?,?,?)",
                 (data["kb_id"], data["question"], data["answer"], data.get("match_type","fuzzy"),
                  data.get("tags",""), user["id"], now))
    conn.commit()
    conn.close()
    return jsonify({"code": 0})

@app.route('/api/knowledge/items/<int:item_id>', methods=['PUT', 'DELETE'])
@login_required
def api_manage_kb_item(item_id):
    user = get_current_user()
    if get_user_level(user) < 4:
        return jsonify({"code": 1, "msg": "无权限"})
    conn = get_db()
    if request.method == 'DELETE':
        conn.execute("DELETE FROM knowledge_items WHERE id=?", (item_id,))
        conn.commit()
        conn.close()
        return jsonify({"code": 0})
    data = request.get_json()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("UPDATE knowledge_items SET question=?, answer=?, match_type=?, tags=?, update_time=? WHERE id=?",
                 (data["question"], data["answer"], data.get("match_type","fuzzy"), data.get("tags",""), now, item_id))
    conn.commit()
    conn.close()
    return jsonify({"code": 0})

# 知识库重命名、删除
@app.route('/api/knowledge/bases/<int:kb_id>', methods=['PUT', 'DELETE'])
@login_required
def api_manage_kb(kb_id):
    user = get_current_user()
    if get_user_level(user) < 4:
        return jsonify({"code": 1, "msg": "无权限"})
    conn = get_db()
    kb = conn.execute("SELECT * FROM knowledge_bases WHERE id=?", (kb_id,)).fetchone()
    if not kb:
        conn.close()
        return jsonify({"code": 1, "msg": "知识库不存在"})
    if request.method == 'DELETE':
        # 删除知识库及其所有条目
        conn.execute("DELETE FROM knowledge_items WHERE kb_id=?", (kb_id,))
        conn.execute("DELETE FROM knowledge_bases WHERE id=?", (kb_id,))
        conn.commit()
        conn.close()
        return jsonify({"code": 0, "msg": "删除成功"})
    # PUT：重命名
    data = request.get_json()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("UPDATE knowledge_bases SET name=?, description=? WHERE id=?",
                 (data.get("name", kb["name"]), data.get("description", kb["description"]), kb_id))
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "msg": "更新成功"})

# 知识库启用/禁用
@app.route('/api/knowledge/bases/<int:kb_id>/toggle', methods=['POST'])
@login_required
def api_toggle_kb(kb_id):
    user = get_current_user()
    if get_user_level(user) < 4:
        return jsonify({"code": 1, "msg": "无权限"})
    conn = get_db()
    kb = conn.execute("SELECT * FROM knowledge_bases WHERE id=?", (kb_id,)).fetchone()
    if not kb:
        conn.close()
        return jsonify({"code": 1, "msg": "知识库不存在"})
    new_status = 0 if kb["is_enabled"] == 1 else 1
    conn.execute("UPDATE knowledge_bases SET is_enabled=? WHERE id=?", (new_status, kb_id))
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "is_enabled": new_status, "msg": "已启用" if new_status else "已禁用"})

# 知识库搜索
@app.route('/api/knowledge/search')
@login_required
def api_search_knowledge():
    q = request.args.get("q", "").strip()
    kb_id = request.args.get("kb_id", type=int)
    if not q:
        return jsonify({"code": 0, "data": []})
    conn = get_db()
    if kb_id:
        items = conn.execute('''
            SELECT ki.*, kb.name as kb_name FROM knowledge_items ki
            JOIN knowledge_bases kb ON ki.kb_id = kb.id
            WHERE ki.kb_id=? AND (ki.question LIKE ? OR ki.answer LIKE ? OR ki.tags LIKE ?)
            ORDER BY ki.create_time DESC LIMIT 50
        ''', (kb_id, f'%{q}%', f'%{q}%', f'%{q}%')).fetchall()
    else:
        items = conn.execute('''
            SELECT ki.*, kb.name as kb_name FROM knowledge_items ki
            JOIN knowledge_bases kb ON ki.kb_id = kb.id
            WHERE ki.question LIKE ? OR ki.answer LIKE ? OR ki.tags LIKE ?
            ORDER BY ki.create_time DESC LIMIT 50
        ''', (f'%{q}%', f'%{q}%', f'%{q}%')).fetchall()
    conn.close()
    return jsonify({"code": 0, "data": [dict(i) for i in items]})

def search_knowledge(query):
    """从知识库搜索答案（只搜索启用的知识库）"""
    conn = get_db()
    # 只查询启用的知识库中的条目
    items = conn.execute('''
        SELECT ki.* FROM knowledge_items ki
        JOIN knowledge_bases kb ON ki.kb_id = kb.id
        WHERE kb.is_enabled = 1
    ''').fetchall()
    conn.close()
    if not items:
        return None
    query_lower = query.lower().strip()
    # 精确匹配优先
    for item in items:
        if item["match_type"] == "exact" and item["question"].lower().strip() == query_lower:
            return item["answer"]
    # 包含匹配（问题包含查询词，或查询词包含问题）
    for item in items:
        q_lower = item["question"].lower()
        if query_lower in q_lower or q_lower in query_lower:
            return item["answer"]
    # 关键词模糊匹配
    query_words = set(re.findall(r'[\u4e00-\u9fa5a-zA-Z0-9]+', query_lower))
    best_match = None
    best_score = 0
    for item in items:
        q_words = set(re.findall(r'[\u4e00-\u9fa5a-zA-Z0-9]+', item["question"].lower()))
        if not q_words:
            continue
        # 计算交集
        common = query_words & q_words
        score = len(common) / max(len(query_words), 1)
        if score > best_score and score >= 0.3:  # 至少30%匹配
            best_score = score
            best_match = item
    if best_match:
        return best_match["answer"]
    return None

# ===================== AI 智慧管家 =====================
@app.route('/ai_chat')
@login_required
def ai_chat_page():
    user = get_current_user()
    conn = get_db()
    history = conn.execute("SELECT * FROM ai_chat_history WHERE user_id=? ORDER BY id ASC", (user["id"],)).fetchall()
    conn.close()
    return render_template("ai_chat.html", user=user, history=[dict(h) for h in history],
                           unread_total=get_unread_count(user["id"]),
                           model_name=ZHIPU_MODEL)

@app.route('/api/ai_chat', methods=['POST'])
@login_required
def ai_chat():
    user = get_current_user()
    data = request.get_json()
    message = data.get("message", "").strip()
    if not message:
        return jsonify({"code": 1, "msg": "请输入内容"})
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    conn.execute("INSERT INTO ai_chat_history (user_id, role, content, create_time) VALUES (?,?,?,?)",
                 (user["id"], "user", message, now))
    conn.commit()
    conn.close()

    # 先查知识库
    kb_answer = search_knowledge(message)
    if kb_answer:
        full_answer = f"📚 根据公司知识库：\n\n{kb_answer}\n\n以上内容来自企业知识库，如有疑问请咨询管理员。"
        conn = get_db()
        conn.execute("INSERT INTO ai_chat_history (user_id, role, content, create_time) VALUES (?,?,?,?)",
                     (user["id"], "assistant", full_answer, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit()
        conn.close()
        return jsonify({"code": 0, "reply": full_answer, "source": "knowledge"})

    # 调用智谱大模型
    def generate():
        full_reply = ""
        try:
            # 尝试导入智谱SDK
            try:
                from zai import ZhipuAiClient
                client = ZhipuAiClient(api_key=ZHIPU_API_KEY)
            except ImportError:
                try:
                    from zhipuai import ZhipuAI
                    client = ZhipuAI(api_key=ZHIPU_API_KEY)
                except ImportError:
                    yield "data: " + json.dumps({"error": "智谱SDK未安装，请执行 pip install zai 或 pip install zhipuai"}) + "\n\n"
                    return
            
            if not ZHIPU_API_KEY:
                yield "data: " + json.dumps({"error": "智谱API Key未配置，请在app.py中填写ZHIPU_API_KEY"}) + "\n\n"
                return
            
            # 获取历史对话
            conn = get_db()
            history = conn.execute("SELECT * FROM ai_chat_history WHERE user_id=? ORDER BY id DESC LIMIT 20", 
                                   (user["id"],)).fetchall()
            conn.close()
            
            messages = [{"role": "system", "content": "你是GRC-OA企业智能办公平台的智慧管家，回答简洁专业，帮助员工解决工作问题。"}]
            for h in reversed(history):
                messages.append({"role": h["role"], "content": h["content"]})
            
            # 流式调用
            response = client.chat.completions.create(
                model=ZHIPU_MODEL,
                messages=messages,
                thinking={"type": "enabled"},
                stream=True,
                max_tokens=65536,
                temperature=1.0
            )
            
            for chunk in response:
                if hasattr(chunk, 'choices') and chunk.choices:
                    delta = chunk.choices[0].delta
                    # 处理深度思考内容
                    if hasattr(delta, 'reasoning_content') and delta.reasoning_content:
                        yield "data: " + json.dumps({"reasoning": delta.reasoning_content}) + "\n\n"
                    # 处理正式回答内容
                    if hasattr(delta, 'content') and delta.content:
                        full_reply += delta.content
                        yield "data: " + json.dumps({"content": delta.content}) + "\n\n"
            
        except Exception as e:
            yield "data: " + json.dumps({"error": str(e)}) + "\n\n"
            return
        
        # 保存到数据库
        if full_reply:
            conn = get_db()
            conn.execute("INSERT INTO ai_chat_history (user_id, role, content, create_time) VALUES (?,?,?,?)",
                         (user["id"], "assistant", full_reply, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
            conn.commit()
            conn.close()
        
        yield "data: [DONE]\n\n"

    return Response(generate(), mimetype='text/event-stream')

@app.route('/api/ai_clear_history', methods=['POST'])
@login_required
def ai_clear_history():
    user = get_current_user()
    conn = get_db()
    conn.execute("DELETE FROM ai_chat_history WHERE user_id=?", (user["id"],))
    conn.commit()
    conn.close()
    return jsonify({"code": 0})

# ===================== 日常动态 =====================
@app.route('/feeds')
@login_required
def feeds_page():
    user = get_current_user()
    conn = get_db()
    feeds = conn.execute('''
        SELECT f.*, u.username, u.real_name, u.avatar,
            (SELECT COUNT(*) FROM feed_likes WHERE feed_id=f.id) as like_count,
            (SELECT COUNT(*) FROM feed_comments WHERE feed_id=f.id) as comment_count,
            EXISTS(SELECT 1 FROM feed_likes WHERE feed_id=f.id AND user_id=?) as liked
        FROM feeds f JOIN users u ON f.user_id = u.id
        ORDER BY f.create_time DESC LIMIT 50
    ''', (user["id"],)).fetchall()
    
    # 批量查询优化：收集所有动态ID，一次查询所有评论和点赞人
    feed_ids = [f["id"] for f in feeds]
    feed_list = []
    
    if feed_ids:
        placeholders = ','.join(['?'] * len(feed_ids))
        
        # 批量查询所有评论（一次查询替代50次）
        all_comments = conn.execute(f'''
            SELECT fc.*, u.username, u.avatar FROM feed_comments fc
            JOIN users u ON fc.user_id = u.id
            WHERE fc.feed_id IN ({placeholders})
            ORDER BY fc.feed_id ASC, fc.create_time ASC
        ''', feed_ids).fetchall()
        comments_map = {}
        for c in all_comments:
            c = dict(c)
            fid = c["feed_id"]
            if fid not in comments_map:
                comments_map[fid] = []
            comments_map[fid].append(c)
        
        # 批量查询所有点赞人（一次查询替代50次），每个动态最多取10个
        all_likers = conn.execute(f'''
            SELECT fl.feed_id, u.id, u.username, u.real_name, u.avatar, fl.create_time
            FROM feed_likes fl
            JOIN users u ON fl.user_id = u.id
            WHERE fl.feed_id IN ({placeholders})
            ORDER BY fl.feed_id ASC, fl.create_time ASC
        ''', feed_ids).fetchall()
        likers_map = {}
        likers_count_map = {}
        for l in all_likers:
            l = dict(l)
            fid = l["feed_id"]
            if fid not in likers_map:
                likers_map[fid] = []
                likers_count_map[fid] = 0
            likers_count_map[fid] += 1
            if len(likers_map[fid]) < 10:
                likers_map[fid].append(l)
    
    for f in feeds:
        f = dict(f)
        f["comments"] = comments_map.get(f["id"], [])
        f["likers"] = likers_map.get(f["id"], [])
        if f.get("images"):
            try: f["images_list"] = json.loads(f["images"])
            except: f["images_list"] = []
        if f.get("files"):
            try: f["files_list"] = json.loads(f["files"])
            except: f["files_list"] = []
        feed_list.append(f)
    
    conn.close()
    return render_template("feeds.html", user=user, feeds=feed_list,
                           unread_total=get_unread_count(user["id"]))

@app.route('/api/feeds', methods=['POST'])
@login_required
def create_feed():
    user = get_current_user()
    content = request.form.get("content", "").strip()
    images = []
    # 只处理图片
    for key, f in request.files.items():
        if not f.filename:
            continue
        if key.startswith('image_'):
            ext = os.path.splitext(f.filename)[1].lower()
            if ext in ['.jpg', '.jpeg', '.png', '.gif', '.webp']:
                fname = f"feed_{uuid.uuid4()}{ext}"
                f.save(os.path.join(FEED_FILE_STORE, fname))
                images.append(fname)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    conn.execute("INSERT INTO feeds (user_id, content, images, files, create_time) VALUES (?,?,?,?,?)",
                 (user["id"], content, json.dumps(images), json.dumps([]), now))
    conn.commit()
    conn.close()
    return redirect(url_for("feeds_page"))

@app.route('/feed/file/<filename>')
@login_required
def get_feed_file(filename):
    if ".." in filename:
        abort(403)
    return send_from_directory(FEED_FILE_STORE, filename)

@app.route('/api/feeds/<int:feed_id>/like', methods=['POST'])
@login_required
def like_feed(feed_id):
    user = get_current_user()
    conn = get_db()
    existing = conn.execute("SELECT * FROM feed_likes WHERE feed_id=? AND user_id=?", (feed_id, user["id"])).fetchone()
    if existing:
        conn.execute("DELETE FROM feed_likes WHERE feed_id=? AND user_id=?", (feed_id, user["id"]))
        liked = False
    else:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("INSERT INTO feed_likes (feed_id, user_id, create_time) VALUES (?,?,?)", (feed_id, user["id"], now))
        liked = True
    count = conn.execute("SELECT COUNT(*) as c FROM feed_likes WHERE feed_id=?", (feed_id,)).fetchone()["c"]
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "liked": liked, "count": count})

@app.route('/api/feeds/<int:feed_id>/comment', methods=['POST'])
@login_required
def comment_feed(feed_id):
    user = get_current_user()
    data = request.get_json()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    conn.execute("INSERT INTO feed_comments (feed_id, user_id, content, create_time) VALUES (?,?,?,?)",
                 (feed_id, user["id"], data["content"], now))
    conn.commit()
    conn.close()
    return jsonify({"code": 0})

@app.route('/api/feeds/<int:feed_id>', methods=['DELETE'])
@login_required
def delete_feed(feed_id):
    user = get_current_user()
    conn = get_db()
    try:
        feed = conn.execute("SELECT * FROM feeds WHERE id=?", (feed_id,)).fetchone()
        if not feed:
            conn.close()
            return jsonify({"code": 1, "msg": "动态不存在"})
        if feed["user_id"] != user["id"] and get_user_level(user) < 5:
            conn.close()
            return jsonify({"code": 1, "msg": "无权限删除"})
        
        # 使用BEGIN IMMEDIATE获取写锁，避免锁等待
        for attempt in range(5):
            try:
                conn.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as e:
                if "locked" in str(e) and attempt < 4:
                    import time as _time
                    _time.sleep(0.5 * (attempt + 1))
                    continue
                raise
        
        # 临时关闭外键约束，避免级联删除失败
        conn.execute("PRAGMA foreign_keys=OFF")
        
        # 删除所有关联表数据（顺序：从最底层到主表）
        execute_with_retry(conn, "DELETE FROM feed_comments WHERE feed_id=?", (feed_id,))
        execute_with_retry(conn, "DELETE FROM feed_likes WHERE feed_id=?", (feed_id,))
        # 检查并删除可能存在的其他关联（通知、@提醒等）
        try:
            conn.execute("DELETE FROM notifications WHERE feed_id=?", (feed_id,))
        except Exception:
            pass  # 表或字段不存在时忽略
        execute_with_retry(conn, "DELETE FROM feeds WHERE id=?", (feed_id,))
        conn.commit()
        
        # 恢复外键约束
        try:
            conn.execute("PRAGMA foreign_keys=ON")
        except Exception:
            pass
        
        # 删除动态关联的图片文件
        try:
            if feed["images"]:
                img_list = json.loads(feed["images"]) if isinstance(feed["images"], str) else feed["images"]
                for fname in img_list:
                    fpath = os.path.join(FEED_FILE_STORE, fname)
                    if os.path.exists(fpath):
                        os.remove(fpath)
        except Exception:
            pass
        conn.close()
        return jsonify({"code": 0, "msg": "删除成功"})
    except sqlite3.IntegrityError as e:
        try:
            conn.rollback()
            conn.execute("PRAGMA foreign_keys=ON")
        except Exception:
            pass
        conn.close()
        return jsonify({"code": 1, "msg": f"删除失败：存在关联数据无法删除"}), 500
    except sqlite3.OperationalError as e:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()
        return jsonify({"code": 1, "msg": "数据库繁忙，请稍后重试"}), 500
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()
        return jsonify({"code": 1, "msg": f"删除失败: {str(e)}"}), 500

# ===================== 管理后台 =====================
@app.route('/admin')
@login_required
def admin():
    user = get_current_user()
    if get_user_level(user) < 5:
        abort(403)
    conn = get_db()
    users = conn.execute("SELECT * FROM users WHERE is_deleted=0 ORDER BY id").fetchall()
    depts = conn.execute("SELECT * FROM departments ORDER BY id").fetchall()
    pending = conn.execute("SELECT * FROM users WHERE is_approved=0 AND is_deleted=0").fetchall()
    resets = conn.execute('''
        SELECT pr.*, u.username FROM password_resets pr
        JOIN users u ON pr.user_id = u.id
        ORDER BY pr.apply_time DESC
    ''').fetchall()
    changes = conn.execute('''
        SELECT icr.*, u.username FROM info_change_requests icr
        JOIN users u ON icr.user_id = u.id
        ORDER BY icr.apply_time DESC
    ''').fetchall()
    audits = conn.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT 50").fetchall()
    conn.close()
    return render_template("admin.html", user=user, users=[dict(u) for u in users],
                           depts=[dict(d) for d in depts], pending=[dict(p) for p in pending],
                           resets=[dict(r) for r in resets], changes=[dict(c) for c in changes],
                           audits=[dict(a) for a in audits], unread_total=get_unread_count(user["id"]))

@app.route('/admin/approve_user/<int:user_id>', methods=['POST'])
@login_required
def approve_user(user_id):
    user = get_current_user()
    if get_user_level(user) < 5:
        return jsonify({"code": 1, "msg": "无权限"})
    conn = get_db()
    conn.execute("UPDATE users SET is_approved=1 WHERE id=?", (user_id,))
    conn.commit()
    conn.close()
    add_audit_log("审批通过用户", str(user_id))
    return redirect(url_for("admin"))

@app.route('/admin/set_role', methods=['POST'])
@login_required
def set_role():
    user = get_current_user()
    if get_user_level(user) < 5:
        return jsonify({"code": 1, "msg": "无权限"})
    user_id = request.form.get("user_id", type=int)
    role = request.form.get("role")
    dept_id = request.form.get("department_id", type=int)
    # 禁止设置超级管理员（只有tassem固定账号是超管）
    if role == "超级管理员":
        return "禁止设置超级管理员", 403
    allowed_roles = ["普通员工", "部门主管", "中层领导", "高层领导"]
    if role not in allowed_roles:
        role = "普通员工"
    conn = get_db()
    conn.execute("UPDATE users SET role=?, department_id=? WHERE id=?", (role, dept_id, user_id))
    conn.commit()
    conn.close()
    add_audit_log("修改用户角色", str(user_id), f"角色:{role}")
    return redirect(url_for("admin"))

@app.route('/admin/toggle_admin', methods=['POST'])
@login_required
def toggle_admin():
    """设置/取消普通管理员（不能设置超级管理员）"""
    user = get_current_user()
    if get_user_level(user) < 5:
        return jsonify({"code": 1, "msg": "无权限"})
    target_id = request.form.get("user_id", type=int)
    is_admin = request.form.get("is_admin", type=int)
    conn = get_db()
    # 不能修改tassem账号
    target = conn.execute("SELECT username FROM users WHERE id=?", (target_id,)).fetchone()
    if target and target["username"] == "tassem":
        conn.close()
        return jsonify({"code": 1, "msg": "不能修改超级管理员"})
    conn.execute("UPDATE users SET is_admin=? WHERE id=?", (1 if is_admin else 0, target_id))
    conn.commit()
    conn.close()
    add_audit_log("设置管理员", str(target_id), f"is_admin={is_admin}")
    return redirect(url_for("admin"))

@app.route('/admin/delete_user/<int:user_id>', methods=['POST'])
@login_required
def delete_user(user_id):
    """软删除用户账号"""
    user = get_current_user()
    if get_user_level(user) < 5:
        return redirect(url_for("admin"))
    conn = get_db()
    target = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not target:
        conn.close()
        return redirect(url_for("admin"))
    # 不能删除超级管理员
    if target["username"] == "tassem":
        conn.close()
        return redirect(url_for("admin"))
    # 不能删除自己
    if target["id"] == user["id"]:
        conn.close()
        return redirect(url_for("admin"))
    # 软删除
    conn.execute("UPDATE users SET is_deleted=1 WHERE id=?", (user_id,))
    conn.commit()
    conn.close()
    add_audit_log("删除账号", target["username"], f"用户ID:{user_id}")
    return redirect(url_for("admin"))

@app.route('/admin/reset_password/<int:reset_id>', methods=['POST'])
@login_required
def handle_reset(reset_id):
    user = get_current_user()
    if get_user_level(user) < 5:
        return redirect(url_for("admin"))
    action = request.form.get("action", "approve")
    conn = get_db()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        if action == "approve":
            import random, string
            temp_pwd = ''.join(random.choices(string.ascii_letters + string.digits, k=8))
            execute_with_retry(conn, "UPDATE password_resets SET status='approved', temp_password=?, handle_time=?, handler_id=? WHERE id=?",
                         (temp_pwd, now, user["id"], reset_id))
            conn.commit()
            conn.close()
            add_audit_log("审批密码重置", f"重置ID:{reset_id}", f"临时密码: {temp_pwd}")
        else:
            execute_with_retry(conn, "UPDATE password_resets SET status='rejected', handle_time=?, handler_id=? WHERE id=?",
                         (now, user["id"], reset_id))
            conn.commit()
            conn.close()
    except Exception as e:
        try:
            conn.close()
        except:
            pass
    return redirect(url_for("admin"))

@app.route('/admin/info_change/<int:change_id>', methods=['POST'])
@login_required
def handle_info_change(change_id):
    user = get_current_user()
    if get_user_level(user) < 5:
        return jsonify({"code": 1, "msg": "无权限"})
    action = request.form.get("action", "approve")
    conn = get_db()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    change = conn.execute("SELECT * FROM info_change_requests WHERE id=?", (change_id,)).fetchone()
    if action == "approve" and change:
        # 白名单校验，防止SQL注入
        allowed_fields = ['real_name', 'phone', 'email', 'gender', 'position', 'job_number', 'department_id']
        field = change["field_name"]
        if field in allowed_fields:
            conn.execute(f"UPDATE users SET {field}=? WHERE id=?", (change["new_value"], change["user_id"]))
    conn.execute("UPDATE info_change_requests SET status=?, handle_time=?, handler_id=? WHERE id=?",
                 ("approved" if action=="approve" else "rejected", now, user["id"], change_id))
    conn.commit()
    conn.close()
    return redirect(url_for("admin"))

# 删除密码重置处理记录
@app.route('/admin/reset_password/<int:reset_id>/delete', methods=['POST'])
@login_required
def delete_reset_record(reset_id):
    user = get_current_user()
    if get_user_level(user) < 5:
        return jsonify({"code": 1, "msg": "无权限"})
    conn = get_db()
    conn.execute("DELETE FROM password_resets WHERE id=?", (reset_id,))
    conn.commit()
    conn.close()
    add_audit_log("删除密码重置记录", f"ID:{reset_id}")
    return redirect(url_for("admin", tab="resets"))

# 删除信息变更处理记录
@app.route('/admin/info_change/<int:change_id>/delete', methods=['POST'])
@login_required
def delete_change_record(change_id):
    user = get_current_user()
    if get_user_level(user) < 5:
        return jsonify({"code": 1, "msg": "无权限"})
    conn = get_db()
    conn.execute("DELETE FROM info_change_requests WHERE id=?", (change_id,))
    conn.commit()
    conn.close()
    add_audit_log("删除信息变更记录", f"ID:{change_id}")
    return redirect(url_for("admin", tab="changes"))

# ===================== API =====================
@app.route('/api/home_data')
@login_required
def api_home_data():
    user = get_current_user()
    conn = get_db()
    unread = get_unread_count(user["id"])
    notif = conn.execute('''
        SELECT n.*, u.username as publisher_name FROM notifications n
        LEFT JOIN users u ON n.publisher_id=u.id
        ORDER BY CASE n.priority WHEN '置顶' THEN 1 WHEN '紧急' THEN 2 ELSE 3 END, n.publish_time DESC LIMIT 1
    ''').fetchone()
    msgs = conn.execute('''
        SELECT m.*, u.username as other_name, u.avatar as other_avatar,
            CASE WHEN m.sender_id=? THEN m.receiver_id ELSE m.sender_id END as other_id
        FROM messages m JOIN users u ON u.id = CASE WHEN m.sender_id=? THEN m.receiver_id ELSE m.sender_id END
        WHERE m.sender_id=? OR m.receiver_id=?
        ORDER BY m.send_time DESC LIMIT 100
    ''', (user["id"], user["id"], user["id"], user["id"])).fetchall()
    seen = set()
    recent = []
    oid_list = []
    for m in msgs:
        oid = m["other_id"]
        if oid in seen: continue
        seen.add(oid)
        oid_list.append(oid)
        recent.append({"other_id": oid, "other_name": m["other_name"], "other_avatar": m["other_avatar"], "latest_content": m["content"] or "[文件]",
                       "latest_time": m["send_time"], "is_mine": m["sender_id"]==user["id"], "unread_count": 0,
                       "is_pinned": 0})
        if len(recent) >= 20: break
    # 批量查询未读数（性能优化：一次查询替代循环查询）
    if oid_list:
        placeholders = ','.join(['?'] * len(oid_list))
        unread_rows = conn.execute(f"SELECT sender_id, COUNT(*) as c FROM messages WHERE receiver_id=? AND is_read=0 AND sender_id IN ({placeholders}) GROUP BY sender_id",
                                   (user["id"],) + tuple(oid_list)).fetchall()
        unread_map = {r["sender_id"]: r["c"] for r in unread_rows}
        # 批量查询置顶状态
        pinned_rows = conn.execute(f"SELECT target_id FROM pinned_chats WHERE user_id=? AND chat_type='private' AND target_id IN ({placeholders})",
                                   (user["id"],) + tuple(oid_list)).fetchall()
        pinned_set = {r["target_id"] for r in pinned_rows}
        for r in recent:
            r["unread_count"] = unread_map.get(r["other_id"], 0)
            r["is_pinned"] = 1 if r["other_id"] in pinned_set else 0
    # 置顶的排前面
    recent.sort(key=lambda x: (-x["is_pinned"], x["latest_time"] or ""), reverse=False)
    recent = sorted(recent, key=lambda x: -x["is_pinned"])[:5]
    # 最新5条动态
    feeds = conn.execute('''
        SELECT f.*, u.username, u.avatar FROM feeds f
        JOIN users u ON f.user_id=u.id
        ORDER BY f.create_time DESC LIMIT 5
    ''').fetchall()
    feed_list = []
    for f in feeds:
        feed_list.append({"id": f["id"], "username": f["username"], "avatar": f["avatar"],
                          "content": f["content"], "create_time": f["create_time"],
                          "images": json.loads(f["images"] or "[]"),
                          "like_count": conn.execute("SELECT COUNT(*) FROM feed_likes WHERE feed_id=?", (f["id"],)).fetchone()[0],
                          "comment_count": conn.execute("SELECT COUNT(*) FROM feed_comments WHERE feed_id=?", (f["id"],)).fetchone()[0]})
    conn.close()
    return jsonify({"code": 0, "data": {"unread_total": unread,
                                         "latest_notification": dict(notif) if notif else None,
                                         "recent_messages": recent,
                                         "latest_feeds": feed_list}})

@app.route('/api/unread_counts')
@login_required
def api_unread_counts():
    user = get_current_user()
    conn = get_db()
    
    # 消息未读（私聊+群聊）
    msg_unread = conn.execute("SELECT COUNT(*) as c FROM messages WHERE receiver_id=? AND is_read=0", (user["id"],)).fetchone()["c"]
    # 群聊未读（简化：统计所有群的未读消息数）
    group_unread = 0
    groups = conn.execute("SELECT group_id FROM group_members WHERE user_id=?", (user["id"],)).fetchall()
    for g in groups:
        last_read = conn.execute("SELECT last_read_id FROM group_message_read WHERE group_id=? AND user_id=?", (g["group_id"], user["id"])).fetchone()
        last_id = last_read["last_read_id"] if last_read else 0
        cnt = conn.execute("SELECT COUNT(*) as c FROM group_messages WHERE group_id=? AND id > ? AND sender_id != ?", (g["group_id"], last_id, user["id"])).fetchone()["c"]
        group_unread += cnt
    total_msg = msg_unread + group_unread
    
    # 通知未读
    notif_unread = conn.execute("SELECT COUNT(*) as c FROM notifications n WHERE n.id NOT IN (SELECT notification_id FROM notification_read WHERE user_id=?)", (user["id"],)).fetchone()["c"]
    
    # 审批待办（只统计当前用户作为审批人且状态为pending的申请）
    appr_unread = 0
    if get_user_level(user) >= 2:
        appr_unread = conn.execute('''
            SELECT COUNT(DISTINCT a.id) as c 
            FROM applications a 
            JOIN application_approvers aa ON a.id = aa.application_id
            WHERE a.status='pending' AND aa.approver_id=? AND aa.status='pending'
        ''', (user["id"],)).fetchone()["c"]
    
    # 文件新上传（今天）
    today = datetime.now().strftime("%Y-%m-%d")
    file_new = conn.execute("SELECT COUNT(*) as c FROM files WHERE is_deleted=0 AND DATE(upload_time)=?", (today,)).fetchone()["c"]
    
    # 项目新进度（今天）
    proj_new = conn.execute("SELECT COUNT(*) as c FROM project_progress WHERE DATE(report_time)=?", (today,)).fetchone()["c"]
    
    # 新动态（今天）
    feeds_new = conn.execute("SELECT COUNT(*) as c FROM feeds WHERE DATE(create_time)=?", (today,)).fetchone()["c"]
    
    conn.close()
    return jsonify({
        "code": 0,
        "data": {
            "msg": total_msg,
            "files": file_new,
            "notif": notif_unread,
            "appr": appr_unread,
            "proj": proj_new,
            "feeds": feeds_new
        }
    })

@app.route('/api/online_status')
@login_required
def api_online():
    user = get_current_user()
    conn = get_db()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("UPDATE users SET last_active=? WHERE id=?", (now, user["id"]))
    conn.commit()
    users = conn.execute("SELECT id, username, role, last_active, avatar FROM users WHERE is_approved=1").fetchall()
    cutoff = (datetime.now() - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    result = {}
    for u in users:
        result[u["id"]] = {"username": u["username"], "role": u["role"], "avatar": u["avatar"],
                           "online": u["last_active"] and u["last_active"] > cutoff}
    conn.close()
    return jsonify({"code": 0, "data": result})

@app.route('/api/heartbeat')
@login_required
def api_heartbeat():
    user = get_current_user()
    conn = get_db()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("UPDATE users SET last_active=? WHERE id=?", (now, user["id"]))
    conn.commit()
    conn.close()
    return jsonify({"code": 0})

# ===================== WebSocket 事件 =====================
if socketio:
    @socketio.on('connect')
    def ws_connect():
        user = get_current_user()
        if user:
            join_room(f"user_{user['id']}")
            conn = get_db()
            groups = conn.execute("SELECT group_id FROM group_members WHERE user_id=?", (user["id"],)).fetchall()
            for g in groups:
                join_room(f"group_{g['group_id']}")
            conn.close()

    @socketio.on('typing')
    def ws_typing(data):
        user = get_current_user()
        target = data.get("target_id")
        if target:
            socketio.emit('typing', {"user_id": user["id"], "username": user["username"]}, room=f"user_{target}")

# ===================== v5.2.0 新功能API =====================

# --- 聊天管理：删除聊天记录、置顶 ---
@app.route('/api/chat/delete/<int:other_id>', methods=['POST'])
@login_required
def delete_chat(other_id):
    user = get_current_user()
    conn = get_db()
    conn.execute("DELETE FROM messages WHERE (sender_id=? AND receiver_id=?) OR (sender_id=? AND receiver_id=?)",
                 (user["id"], other_id, other_id, user["id"]))
    conn.execute("DELETE FROM pinned_chats WHERE user_id=? AND chat_type='private' AND target_id=?", (user["id"], other_id))
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "msg": "聊天记录已删除"})

@app.route('/api/chat/pin/<int:other_id>', methods=['POST'])
@login_required
def pin_chat(other_id):
    user = get_current_user()
    action = request.form.get("action", "pin")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    if action == "unpin":
        conn.execute("DELETE FROM pinned_chats WHERE user_id=? AND chat_type='private' AND target_id=?", (user["id"], other_id))
    else:
        existing = conn.execute("SELECT id FROM pinned_chats WHERE user_id=? AND chat_type='private' AND target_id=?", (user["id"], other_id)).fetchone()
        if not existing:
            conn.execute("INSERT INTO pinned_chats (user_id, chat_type, target_id, pin_time) VALUES (?,?,?,?)",
                         (user["id"], "private", other_id, now))
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "msg": "ok"})

# --- 获取群成员列表 ---
@app.route('/group/<int:group_id>/members')
@login_required
def group_members_api(group_id):
    user = get_current_user()
    conn = get_db()
    member = conn.execute("SELECT id FROM group_members WHERE group_id=? AND user_id=?", (group_id, user["id"])).fetchone()
    if not member:
        conn.close()
        return jsonify({"code": 1, "msg": "不是群成员"}), 403
    members = conn.execute("SELECT u.id, u.username, u.real_name FROM group_members gm JOIN users u ON gm.user_id = u.id WHERE gm.group_id=? AND u.id != ?", (group_id, user["id"])).fetchall()
    conn.close()
    return jsonify({"code": 0, "members": [dict(m) for m in members]})

# --- 群聊管理：解散群、转让群主、删除聊天（退群）---
@app.route('/api/group/delete/<int:group_id>', methods=['POST'])
@login_required
def delete_group_chat(group_id):
    """删除聊天记录 = 退出群聊（从群成员中移除自己）"""
    user = get_current_user()
    conn = get_db()
    group = conn.execute("SELECT * FROM groups WHERE id=?", (group_id,)).fetchone()
    if not group:
        conn.close()
        return jsonify({"code": 1, "msg": "群聊不存在"})
    # 系统群不能退出
    if group["is_system"] == 1:
        conn.close()
        return jsonify({"code": 1, "msg": "全员群不能退出"})
    # 如果是群主，先转让给其他成员或解散
    if group["owner_id"] == user["id"]:
        members = conn.execute("SELECT user_id FROM group_members WHERE group_id=? AND user_id!=?", (group_id, user["id"])).fetchall()
        if members:
            # 转让给第一个成员
            conn.execute("UPDATE groups SET owner_id=? WHERE id=?", (members[0]["user_id"], group_id))
        else:
            # 没有其他成员，解散群
            conn.execute("DELETE FROM group_messages WHERE group_id=?", (group_id,))
            conn.execute("DELETE FROM group_message_read WHERE group_id=?", (group_id,))
            conn.execute("DELETE FROM groups WHERE id=?", (group_id,))
    # 移除自己
    conn.execute("DELETE FROM group_members WHERE group_id=? AND user_id=?", (group_id, user["id"]))
    # 清除已读记录
    conn.execute("DELETE FROM group_message_read WHERE group_id=? AND user_id=?", (group_id, user["id"]))
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "msg": "已退出群聊"})

@app.route('/api/group/<int:group_id>/dissolve', methods=['POST'])
@login_required
def dissolve_group(group_id):
    user = get_current_user()
    conn = get_db()
    group = conn.execute("SELECT * FROM groups WHERE id=?", (group_id,)).fetchone()
    if not group or group["owner_id"] != user["id"]:
        conn.close()
        return jsonify({"code": 1, "msg": "无权限，只有群主可以解散群"}), 403
    conn.execute("DELETE FROM group_messages WHERE group_id=?", (group_id,))
    conn.execute("DELETE FROM group_members WHERE group_id=?", (group_id,))
    conn.execute("DELETE FROM group_message_read WHERE group_id=?", (group_id,))
    conn.execute("DELETE FROM groups WHERE id=?", (group_id,))
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "msg": "群聊已解散"})

@app.route('/api/group/<int:group_id>/transfer', methods=['POST'])
@login_required
def transfer_group(group_id):
    user = get_current_user()
    new_owner_id = request.form.get("new_owner_id", type=int)
    conn = get_db()
    group = conn.execute("SELECT * FROM groups WHERE id=?", (group_id,)).fetchone()
    if not group or group["owner_id"] != user["id"]:
        conn.close()
        return jsonify({"code": 1, "msg": "无权限，只有群主可以转让"}), 403
    member = conn.execute("SELECT id FROM group_members WHERE group_id=? AND user_id=?", (group_id, new_owner_id)).fetchone()
    if not member:
        conn.close()
        return jsonify({"code": 1, "msg": "该用户不是群成员"}), 400
    conn.execute("UPDATE groups SET owner_id=? WHERE id=?", (new_owner_id, group_id))
    conn.commit()
    conn.close()
    return jsonify({"code": 0, "msg": "群主已转让"})

# --- 回收站：彻底删除 ---
@app.route('/recycle/permanent_delete/<int:item_id>', methods=['POST'])
@login_required
def permanent_delete(item_id):
    user = get_current_user()
    if get_user_level(user) < 5:
        return redirect(url_for("recycle_bin"))
    conn = get_db()
    item = conn.execute("SELECT * FROM recycle_bin WHERE id=?", (item_id,)).fetchone()
    if item:
        if item["item_type"] == "file":
            file_row = conn.execute("SELECT * FROM files WHERE id=?", (item["item_id"],)).fetchone()
            if file_row and file_row["stored_name"]:
                try:
                    os.remove(os.path.join(FILE_STORE, file_row["stored_name"]))
                except:
                    pass
            conn.execute("DELETE FROM files WHERE id=?", (item["item_id"],))
        elif item["item_type"] == "folder":
            conn.execute("DELETE FROM folders WHERE id=?", (item["item_id"],))
        conn.execute("DELETE FROM recycle_bin WHERE id=?", (item_id,))
    conn.commit()
    conn.close()
    return redirect(url_for("recycle_bin"))

# ===================== 启动 =====================
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print("="*50)
    print("  GRC-OA 企业智能办公平台")
    print(f"  访问地址: http://127.0.0.1:{port}")
    print("  超管账号: tassem / abc123456")
    print("="*50)
    if socketio:
        print("  [√] WebSocket 实时通讯已启用")
        socketio.run(app, host="0.0.0.0", port=port, debug=False)
    else:
        print("  [!] WebSocket 未启用，安装 flask-socketio 可获得实时通讯")
        app.run(host="0.0.0.0", port=port, debug=False)
