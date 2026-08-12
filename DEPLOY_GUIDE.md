# 塔辛姆(Tassem) v5.2.2 - Git上传与Zeabur部署指南

## 一、代码已做的部署适配修改

### 1. 环境变量支持
- `PORT`：服务端口（默认5000，Zeabur会自动设置）
- `TASSEM_DATA_DIR`：数据存储目录（默认Windows为`F:\TassemData`，Linux为`~/TassemData`）
- `TASSEM_SECRET_KEY`：应用密钥（建议在生产环境设置自定义值）

### 2. 精简依赖
`requirements.txt`已精简为仅包含必要依赖：
```
Flask==3.0.0
Werkzeug==3.1.4
Flask-SocketIO==5.3.6
python-socketio==5.15.1
python-engineio==4.12.3
simple-websocket==1.1.0
gunicorn==21.2.0
```

### 3. .gitignore
已排除数据库、上传文件、缓存等不需要提交的内容。

---

## 二、Git上传步骤

### 步骤1：初始化Git仓库
打开命令行（PowerShell或CMD），进入项目目录：
```bash
cd F:\Tassem_v5.2.2
git init
```

### 步骤2：配置Git用户信息（首次使用需要）
```bash
git config user.name "你的用户名"
git config user.email "你的邮箱"
```

### 步骤3：添加文件到暂存区
```bash
git add .
```

### 步骤4：提交代码
```bash
git commit -m "Initial commit: Tassem v5.2.2 企业智能办公平台"
```

### 步骤5：在GitHub/Gitee创建远程仓库
1. 打开 https://github.com 或 https://gitee.com
2. 点击"New repository"创建新仓库
3. 仓库名建议：`tassem-oa`
4. 选择"Public"或"Private"（建议Private）
5. **不要**勾选"Initialize this repository with a README"（因为本地已有代码）
6. 点击"Create repository"

### 步骤6：关联远程仓库并推送
```bash
# GitHub
git remote add origin https://github.com/你的用户名/tassem-oa.git

# 或Gitee
git remote add origin https://gitee.com/你的用户名/tassem-oa.git

git branch -M main
git push -u origin main
```

> 如果提示输入用户名密码，GitHub需要使用Personal Access Token（PAT）作为密码。
> GitHub创建Token：Settings → Developer settings → Personal access tokens → Generate new token

---

## 三、Zeabur部署步骤

### 步骤1：注册Zeabur账号
1. 打开 https://zeabur.com
2. 使用GitHub账号登录（推荐）

### 步骤2：创建新项目
1. 点击"Create Project"或"创建项目"
2. 选择区域（建议选香港或新加坡，国内访问快）
3. 点击"Create"

### 步骤3：添加服务
1. 在项目页面点击"Add Service"或"添加服务"
2. 选择"Git"（从Git仓库部署）
3. 授权Zeabur访问你的GitHub账号
4. 选择刚才创建的`tassem-oa`仓库
5. 选择分支：`main`

### 步骤4：配置构建和启动
Zeabur会自动识别Python项目，需要确认以下配置：

**Build Command（构建命令）**：
```
pip install -r requirements.txt
```

**Start Command（启动命令）**：
```
gunicorn -w 2 -b 0.0.0.0:$PORT app:app
```
> 如果需要WebSocket支持，使用：
> ```
> python app.py
> ```

### 步骤5：配置环境变量（可选但推荐）
在服务设置的"Variables"或"环境变量"中添加：
```
TASSEM_SECRET_KEY=你的自定义密钥（随机字符串）
```

### 步骤6：配置持久化存储（重要！）
SQLite数据库和上传文件需要持久化存储，否则重启后数据会丢失：

1. 在服务设置中找到"Storage"或"存储"
2. 添加一个Volume，挂载路径设置为：
   ```
   /root/TassemData
   ```
3. 同时添加环境变量：
   ```
   TASSEM_DATA_DIR=/root/TassemData
   ```

### 步骤7：部署
1. 点击"Deploy"或"部署"
2. 等待构建完成（通常2-5分钟）
3. 部署成功后，Zeabur会自动分配一个域名

### 步骤8：绑定自定义域名（可选）
1. 在服务设置中找到"Domains"或"域名"
2. 点击"Add Domain"
3. 输入你的域名
4. 按照提示在域名DNS服务商添加CNAME记录

---

## 四、部署后验证

1. 访问Zeabur分配的域名
2. 使用超管账号登录：`tassem` / `abc123456`
3. 测试各项功能是否正常

---

## 五、注意事项

### 1. SQLite限制
- Zeabur的文件系统是持久化的，但SQLite在高并发下可能有锁问题
- 如果用户量较大，建议迁移到MySQL或PostgreSQL

### 2. WebSocket
- gunicorn默认不支持WebSocket，如果需要实时通讯功能，建议使用`python app.py`启动
- 或使用eventlet/gevent worker：
  ```
  gunicorn -k eventlet -w 1 -b 0.0.0.0:$PORT app:app
  ```

### 3. 数据备份
- 定期备份`/root/TassemData/tassem.db`数据库文件
- 可以在Zeabur中下载Volume内容

### 4. 更新代码
修改代码后，推送到Git，Zeabur会自动重新部署：
```bash
git add .
git commit -m "更新说明"
git push
```

### 5. 国内访问
- Zeabur香港节点国内访问速度较好
- 如果需要更快，可以考虑使用国内云服务商（阿里云、腾讯云等）

---

## 六、常见问题

**Q: 部署后502错误？**
A: 检查启动命令是否正确，查看构建日志是否有依赖安装失败。

**Q: 数据丢失？**
A: 确认是否配置了Volume持久化存储，挂载路径是否正确。

**Q: 无法上传文件？**
A: 检查`TASSEM_DATA_DIR`目录是否有写入权限，Volume是否正确挂载。

**Q: WebSocket无法连接？**
A: 改用`python app.py`启动，或使用支持WebSocket的gunicorn worker。
