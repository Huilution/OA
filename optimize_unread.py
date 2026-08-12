import re

with open('app.py', 'r', encoding='utf-8') as f:
    content = f.read()

# 优化get_unread_count函数
old_unread = """def get_unread_count(user_id):
    conn = get_db()
    # 私聊未读
    count = conn.execute("SELECT COUNT(*) as c FROM messages WHERE receiver_id=? AND is_read=0", (user_id,)).fetchone()["c"]
    # 群聊未读 - 用last_read_id方式计算
    groups = conn.execute("SELECT group_id FROM group_members WHERE user_id=?", (user_id,)).fetchall()
    for g in groups:
        try:
            # 获取群最新消息ID
            latest = conn.execute("SELECT MAX(id) as max_id FROM group_messages WHERE group_id=?", (g["group_id"],)).fetchone()
            latest_id = latest["max_id"] if latest and latest["max_id"] else 0
            if latest_id == 0:
                continue
            # 获取用户最后读到的消息ID
            last_read = conn.execute("SELECT last_read_id FROM group_message_read WHERE group_id=? AND user_id=?", (g["group_id"], user_id)).fetchone()
            last_read_id = last_read["last_read_id"] if last_read else 0
            # 计算未读数（不包括自己发的）
            unread = conn.execute("SELECT COUNT(*) as c FROM group_messages WHERE group_id=? AND id > ? AND sender_id != ?", (g["group_id"], last_read_id, user_id)).fetchone()["c"]
            count += unread
        except Exception as e:
            pass
    conn.close()
    return count"""

new_unread = """def get_unread_count(user_id):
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
    return count"""

content = content.replace(old_unread, new_unread)

with open('app.py', 'w', encoding='utf-8') as f:
    f.write(content)

print("优化get_unread_count函数")
