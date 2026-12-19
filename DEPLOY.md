# muhua-meet + muhua-agent 部署与更新手册

面向 **Ubuntu 22.04 / 24.04 的单台云服务器**。两个项目的关系：

> 本文档按两个仓库 `muhua-agent` 和 `muhua-meet` 并排放在同一父目录来写路径，分别克隆到同一目录即可。

- `muhua-meet`：纯静态前端（Vue 3 + Vite），构建产物是 `dist/`，服务器上不需要 Node。
- `muhua-agent`：它的真实后端（Flask + LangChain + SQLite），负责注册登录、会话、消息和模型流式回复。

两者同域部署：Nginx 托管静态文件，并把 `/api/` 反代给本机 `127.0.0.1:8787` 上的 Flask 进程。

---

## 0. 最终形态

```
用户浏览器
   │  https://muhua.example.com
   ▼
Nginx :80 / :443
   ├── /            → /var/www/muhua-meet/          （muhua-meet 的 dist/ 内容，纯静态）
   └── /api/        → 127.0.0.1:8787                （muhua-agent，Gunicorn + Flask）
                            │
                            ├── /var/lib/muhua-agent/meet.sqlite   （账号、会话、消息）
                            ├── DeepSeek API（对话 / web_search / web_fetch）
                            └── Embedding + Milvus（kb_search 知识库）
```

几个关键决定：

| 决定 | 原因 |
| --- | --- |
| 服务器不装 Node | 前端本地 `npm run build`，只上传 `dist/`；服务器少一套运行时 |
| 后端用 Gunicorn，不用 `python app.py` | `app.py` 里的 `app.run()` 是 Flask 开发服务器，不能上生产 |
| 后端只监听 `127.0.0.1:8787` | 公网只能经 Nginx 进来，8787 不对公网暴露 |
| 只跑 `muhua-agent` | `muhua-meet/server/index.mjs` 是早期留言板骨架，和 `muhua-agent` 都占 8787，二选一 |
| 前后端同域 | 前端只写 `fetch('/api/...')`，不需要 CORS，也不用把 API 域名写进前端 |
| 密钥只放服务器 | `/etc/muhua-agent/agent.env`，`chmod 600`，不进 git、不进前端 |

服务器最低建议 **2 核 2G**（LangChain + pymilvus 导入后内存占用不低，1G 容易 OOM）。

---

## 1. 服务器一次性准备

安全组 / 防火墙放行 **22、80、443**（云厂商控制台的安全组和系统内防火墙是两道，都要开）；出方向要能访问 `api.deepseek.com`、Embedding 服务和 Milvus（安全组默认放通出方向）。域名加一条 A 记录指向服务器 IP；**中国大陆地域的服务器用域名开 80/443 需要 ICP 备案**，没有备案先用 IP + HTTP 或换香港/海外地域。

```bash
sudo apt update
sudo apt install -y nginx python3-venv python3-pip sqlite3 curl
sudo systemctl enable --now nginx

# 系统防火墙（如果启用了 ufw）
sudo ufw allow OpenSSH
sudo ufw allow 'Nginx Full'
sudo ufw status
```

建目录：

```bash
sudo mkdir -p /opt/muhua-agent /var/lib/muhua-agent /etc/muhua-agent \
              /var/www/muhua-meet /var/backups/muhua
sudo chown -R www-data:www-data /var/lib/muhua-agent
```

| 路径 | 用途 |
| --- | --- |
| `/opt/muhua-agent` | 后端代码 + `.venv`（代码归 root 所有，服务用户只读） |
| `/var/lib/muhua-agent` | SQLite 数据（归 `www-data` 所有、可写） |
| `/etc/muhua-agent/agent.env` | 密钥与环境变量（root，600） |
| `/var/www/muhua-meet` | 前端 `dist/` 内容 |
| `/var/backups/muhua` | 数据库与旧版本备份 |

> CentOS / RHEL 系把下文所有 `www-data` 换成 `nginx`，站点配置放 `/etc/nginx/conf.d/`。

---

## 2. 部署后端 muhua-agent

### 2.1 首次上传代码

在 Windows 上、工作区根目录执行（`tar` 只带代码，不带本地 `*.sqlite` 和 `__pycache__`）：

```powershell
tar -czf muhua-agent-src.tar.gz -C muhua-agent app.py agent.py config.py tools.py requirements.txt deploy
scp muhua-agent-src.tar.gz root@服务器IP:/tmp/
```

服务器上：

```bash
sudo tar -xzf /tmp/muhua-agent-src.tar.gz -C /opt/muhua-agent
rm /tmp/muhua-agent-src.tar.gz
sudo chown -R root:www-data /opt/muhua-agent
sudo chmod -R g+rX,o-rwx /opt/muhua-agent
```

### 2.2 Python 虚拟环境

```bash
sudo python3 -m venv /opt/muhua-agent/.venv
sudo /opt/muhua-agent/.venv/bin/pip install -U pip
sudo /opt/muhua-agent/.venv/bin/pip install -r /opt/muhua-agent/requirements.txt

# 验证关键依赖能导入
/opt/muhua-agent/.venv/bin/python -c "import flask, langchain, langgraph, pymilvus; print('ok')"
```

国内机器 pip 慢可以加镜像：

```bash
sudo /opt/muhua-agent/.venv/bin/pip install -r /opt/muhua-agent/requirements.txt \
  -i https://pypi.tuna.tsinghua.edu.cn/simple
```

`requirements.txt` 里的版本与本地 `D:\MiniConda\envs\LangChain` 环境一致；换服务器 Python 版本（3.10 → 3.12）后先跑一遍上面的导入验证。

### 2.3 环境变量

```bash
sudo cp /opt/muhua-agent/deploy/agent.env.example /etc/muhua-agent/agent.env
sudo nano /etc/muhua-agent/agent.env
sudo chown root:root /etc/muhua-agent/agent.env
sudo chmod 600 /etc/muhua-agent/agent.env
```

必须填的：

| 变量 | 说明 |
| --- | --- |
| `LLM_API_KEY` | 对话模型密钥；缺了首次对话会失败（`config.get_model` 直接 `SystemExit`） |
| `LLM_MODEL` / `LLM_BASE_URL` | 默认 `deepseek-v4.1-flash`，Base URL 是 OpenAI 兼容地址 |
| `DEEPSEEK_API_KEY` | `web_search` / `web_fetch` 工具用，可与 `LLM_API_KEY` 相同 |
| `EMBEDDING_URL` / `EMBEDDING_API_KEY` | `kb_search` 的向量化服务 |
| `MILVUS_URL` / `MILVUS_TOKEN` | `kb_search` 的 Milvus |
| `MEET_DB_PATH` | 网站数据库，建议 `/var/lib/muhua-agent/meet.sqlite` |
| `AGENT_DB_PATH` | 仅命令行 `agent.py` 用，网站后端不读它 |

这些变量在 `config.py` **被 import 时**读取，改完必须重启服务才生效。

### 2.4 安装 systemd 单元并启动

```bash
sudo install -m 644 /opt/muhua-agent/deploy/systemd/muhua-agent.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now muhua-agent
sudo systemctl status muhua-agent --no-pager
```

看日志：

```bash
sudo journalctl -u muhua-agent -f
```

单元里用的是：

```bash
/opt/muhua-agent/.venv/bin/gunicorn --bind 127.0.0.1:8787 \
  --workers 1 --threads 8 --timeout 300 \
  "app:create_app()"
```

单 worker + 8 线程的原因：SQLite 写并发很小、模型对象每个进程只初始化一次；SSE 流式回复会占住线程，**8 个线程 = 最多同时 8 个正在生成的回复**。

> 如果之前按 `muhua-meet/deploy/README.md` 装过 Node 版 `muhua-meet-api`，先停掉，否则 8787 端口冲突：
> `sudo systemctl disable --now muhua-meet-api 2>/dev/null || true`

### 2.5 验证后端

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/api/auth/me
# 应输出 401（没带 token 是正常的，说明 Flask 已经起来了）

sudo ss -lntp | grep 8787
# 应只看到 127.0.0.1:8787
```

输出 `000` = 进程没起来，看 `journalctl -u muhua-agent`。

### 2.6 迁移本地数据（可选）

想保留本地已有的账号和会话，就把 `muhua-agent/meet.sqlite` 带过去。先在本地停掉所有占用该库的进程，用 SQLite 的 `.backup` 导出一份（比直接拷文件安全，WAL 模式下不会漏数据）：

```powershell
cd muhua-agent
python -c "import sqlite3; src=sqlite3.connect('meet.sqlite'); dst=sqlite3.connect('meet-upload.sqlite'); src.backup(dst); dst.close(); src.close()"
scp meet-upload.sqlite root@服务器IP:/tmp/meet.sqlite
```

服务器上：

```bash
sudo systemctl stop muhua-agent
sudo install -o www-data -g www-data -m 640 /tmp/meet.sqlite /var/lib/muhua-agent/meet.sqlite
rm /tmp/meet.sqlite
sudo systemctl start muhua-agent
```

---

## 3. 部署前端 muhua-meet

### 3.1 本地构建

本地 Node 需要 **`^20.19.0` 或 `>=22.12.0`**（Vite 7 的要求）：

```powershell
cd muhua-meet
npm install
npm run build
```

如果改过页面文案，先重跑字体子集，否则新字会回退系统宋体：

```powershell
python tools/subset_font.py
```

### 3.2 上传 `dist/`

推荐直接用项目里的脚本（构建 → 打包 → scp → 远端清空目录解包 → 权限 → `nginx -t` → reload）：

```powershell
# 首次先确保能免密登录：ssh-copy-id root@服务器IP
.\deploy\publish.ps1 -Server root@服务器IP
```

常用参数：`-Port 2222`、`-TargetPath /var/www/muhua-meet`、`-WebUser nginx`（CentOS 系）、`-SkipBuild`（只传现有 `dist/`）。

脚本会清空目标目录，`-TargetPath` 必须是专用目录（脚本已拒绝 `/`、`..` 和特殊字符路径）。

### 3.3 Nginx 站点配置

先把两个配置文件传上去：

```powershell
scp muhua-meet/deploy/nginx/muhua-meet.conf root@服务器IP:/tmp/muhua-meet.conf
scp muhua-meet/deploy/nginx/api-proxy.conf root@服务器IP:/tmp/muhua-api-proxy.conf
```

服务器上：

```bash
sudo install -m 644 /tmp/muhua-meet.conf /etc/nginx/sites-available/muhua-meet
sudo install -m 644 /tmp/muhua-api-proxy.conf /etc/nginx/snippets/muhua-api-proxy.conf
sudo nano /etc/nginx/sites-available/muhua-meet
#   1) server_name 改成你的域名（或公网 IP）
#   2) root 确认是 /var/www/muhua-meet
#   3) 取消 include /etc/nginx/snippets/muhua-api-proxy.conf; 那一行的注释

sudo ln -sf /etc/nginx/sites-available/muhua-meet /etc/nginx/sites-enabled/muhua-meet
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx
```

`api-proxy.conf` 里针对 muhua-agent 的关键配置（**不要改回默认值**）：

| 配置 | 为什么 |
| --- | --- |
| `proxy_buffering off` / `proxy_cache off` / `gzip off` | 对话是 SSE 流式，缓冲会让用户等整段生成完才一次性看到 |
| `proxy_read_timeout 300s` | 模型生成可能超过默认 60 秒，超时会被 Nginx 掐成 504 |
| `client_max_body_size 300k` | Flask 的 `MAX_CONTENT_LENGTH` 是 256KB，单条消息最长 16000 字符（中文约 48KB），原来的 16k 会直接 413 |
| `proxy_http_version 1.1` + `Connection ""` | SSE / 分块传输需要 |
| `proxy_pass http://127.0.0.1:8787;`（不带路径） | 原样透传 `/api/xxx` |

### 3.4 HTTPS

有域名后（无域名用 IP 签不了 Let's Encrypt 证书，先 HTTP）：

```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d muhua.example.com -d www.muhua.example.com
sudo certbot renew --dry-run
```

### 3.5 验证整站

```bash
curl -I https://你的域名/                          # 200，cache-control: no-cache
curl -s -o /dev/null -w '%{http_code}\n' https://你的域名/api/auth/me   # 401（经 Nginx 到后端，正常）
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/api/auth/me  # 401（后端本身）
```

浏览器打开站点：注册 → 登录 → 会客厅发消息，回复应**逐字出现**；如果整段一起出现，检查 `proxy_buffering off` 是否生效并 reload 了 Nginx。

---

## 4. 以后项目更新怎么办

### 4.1 先看改了什么

| 改了什么 | 发什么 | 命令 | 影响 |
| --- | --- | --- | --- |
| 前端文案 / 样式 / 组件 | `dist/` | `.\deploy\publish.ps1 -Server root@IP` | 静态目录清空再解包，约 1～2 秒空窗 |
| 后端 `app.py` / `agent.py` / `config.py` / `tools.py` | 后端代码 | `.\deploy\publish-agent.ps1 -Server root@IP` | 重启服务约 2～3 秒，正在生成的回复会断 |
| `requirements.txt` | 后端 + 依赖 | 同上（**不要加** `-SkipDeps`） | 多出 pip 安装时间，重启同前 |
| `agent.env` | 环境变量 | 改文件 + `sudo systemctl restart muhua-agent` | 2～3 秒 |
| 数据库表结构 | 手动迁移 + 备份 | 见 4.4 | 取决于迁移语句 |

两条日常命令（在各自项目目录下）：

```powershell
# 前端
.\deploy\publish.ps1 -Server root@IP

# 后端（requirements 没变时加 -SkipDeps 更快）
.\deploy\publish-agent.ps1 -Server root@IP -SkipDeps
```

后端脚本只上传 `app.py agent.py config.py tools.py requirements.txt`，**不会动**服务器上的 `.venv`、`/etc/muhua-agent/agent.env` 和 `/var/lib/muhua-agent/*.sqlite`。发布后会访问 `127.0.0.1:8787/api/auth/me`，返回 401 才算成功。

### 4.2 两边一起改时谁先发

- 前端要调用**新接口 / 新字段**：先发后端，再发前端。
- 后端要**删除或改名**前端正在用的字段：先发前端（停止调用旧字段），再发后端。
- 只是各自独立改动：先后端后前端，或者反过来都行；个人站点中间几秒的不一致可以接受。

### 4.3 改环境变量 / 密钥

```bash
sudo nano /etc/muhua-agent/agent.env
sudo systemctl restart muhua-agent
sudo journalctl -u muhua-agent -n 30 --no-pager
```

`agent.env` 只存在于服务器，**不要**写进 `publish-agent.ps1`、不要提交 git。换密钥就是改这里再重启。

### 4.4 数据库变更与备份

`app.py` 里的 `SCHEMA` 只有 `CREATE TABLE IF NOT EXISTS`：**新表会自动建，已有表加列/改列不会自动发生**，需要自己写 `ALTER TABLE`。

任何后端改动前先备份（SQLite 的 `.backup` 在 WAL 模式下也是安全的）：

```bash
sudo mkdir -p /var/backups/muhua
sudo sqlite3 /var/lib/muhua-agent/meet.sqlite \
  ".backup '/var/backups/muhua/meet-$(date +%F-%H%M).sqlite'"
```

每天自动备份（`/etc/cron.d/muhua-backup`，权限 644，注意 cron 里 `%` 要写成 `\%`）：

```cron
SHELL=/bin/sh
15 4 * * * root sqlite3 /var/lib/muhua-agent/meet.sqlite ".backup '/var/backups/muhua/meet-$(date +\%F).sqlite'" && find /var/backups/muhua -name 'meet-*.sqlite' -mtime +14 -delete
```

### 4.5 回滚

- **前端**：发布前留一份旧站点，回滚就是解包回去：

  ```bash
  sudo tar -czf /var/backups/muhua/dist-$(date +%F-%H%M).tar.gz -C /var/www/muhua-meet .
  # 回滚：
  sudo find /var/www/muhua-meet -mindepth 1 -maxdepth 1 -exec rm -rf {} +
  sudo tar -xzf /var/backups/muhua/dist-2026-12-19-1700.tar.gz -C /var/www/muhua-meet
  sudo chown -R www-data: /var/www/muhua-meet
  ```

- **后端**：发布前留一份源码，回滚就是解包 + 重启：

  ```bash
  sudo tar -czf /var/backups/muhua/agent-src-$(date +%F-%H%M).tar.gz \
    -C /opt/muhua-agent app.py agent.py config.py tools.py requirements.txt
  # 回滚：
  sudo tar -xzf /var/backups/muhua/agent-src-2026-12-19-1700.tar.gz -C /opt/muhua-agent
  sudo chown -R root:www-data /opt/muhua-agent
  sudo systemctl restart muhua-agent
  ```

- **数据库**：停服务 → 把 `/var/backups/muhua/meet-xxx.sqlite` 拷回 `/var/lib/muhua-agent/meet.sqlite`（属主 `www-data`）→ 启动。

> 两个项目目前都不是 git 仓库（这台 Windows 上也没装 git）。项目变大后建议 `git init` + 私有远端，用 tag 标记线上版本；服务器上可以改成 `git pull` 或 GitHub Actions 通过 SSH 发布。现在用「备份 + tar/scp」已经够用。

### 4.6 日志

```bash
sudo journalctl -u muhua-agent -f
sudo journalctl -u muhua-agent --since "1 hour ago" | grep -E " 5[0-9]{2} |Error|Traceback"
sudo tail -f /var/log/nginx/error.log
```

---

## 5. 常见问题

| 现象 | 原因 / 处理 |
| --- | --- |
| 页面能开，但登录/对话一直是「演示模式」 | `/api/` 没到后端：检查 `include /etc/nginx/snippets/muhua-api-proxy.conf;` 是否取消注释、`systemctl status muhua-agent`、`curl 127.0.0.1:8787/api/auth/me` |
| 接口 502 / 504 | 502 = 后端没起或端口不对；504 = 生成超过 `proxy_read_timeout`，确认是 300s 且 reload 过 |
| 回复不是逐字出现 | `api-proxy.conf` 没生效（`proxy_buffering off` / `gzip off`），`nginx -t && systemctl reload nginx` |
| 长消息 413 | `client_max_body_size` 还是 16k，改成 300k |
| 对话返回 503「对话服务尚未配置模型密钥」 | `agent.env` 里 `LLM_API_KEY` 没填，或改完没重启 |
| 对话报 500，日志有 `SystemExit` / worker 重启 | 同样是缺 `LLM_API_KEY`，`config.get_model` 直接退出 |
| `database is locked` | 并发写 SQLite；个人站点少见。确认 `meet.sqlite` 在 `/var/lib/muhua-agent`、服务单 worker；不要开多个 gunicorn worker 写同一个库 |
| `PermissionError` 写 sqlite | `/var/lib/muhua-agent` 不是 `www-data` 可写，或 systemd 的 `ReadWritePaths` 没包含它 |
| 403 / 404 静态页 | 目录权限、SELinux（`chcon -R -t httpd_sys_content_t /var/www/muhua-meet`），或 `root` 指到了 `dist` 的父目录 |
| 字体不对 | 改文案后没重跑 `python tools/subset_font.py` |
| 8787 被占用 | 旧的 Node 骨架 `muhua-meet-api` 还在跑：`sudo systemctl disable --now muhua-meet-api` |

---

## 6. 可选：Docker

不想在宿主机装 Python 环境时，可以把后端做成镜像（前端静态镜像见 `muhua-meet/deploy/README.md` 第 7 节）：

```dockerfile
# muhua-agent/Dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py agent.py config.py tools.py ./
RUN useradd --system app && mkdir -p /data && chown app:app /data
USER app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    MEET_DB_PATH=/data/meet.sqlite
EXPOSE 8787
CMD ["gunicorn","--bind","0.0.0.0:8787","--workers","1","--threads","8","--timeout","300","app:create_app()"]
```

```bash
docker build -t muhua-agent muhua-agent
docker run -d --name muhua-agent --restart unless-stopped \
  -p 127.0.0.1:8787:8787 --env-file /etc/muhua-agent/agent.env \
  -e MEET_DB_PATH=/data/meet.sqlite \
  -v muhua-agent-data:/data muhua-agent
```

宿主机 Nginx 仍照旧反代 `127.0.0.1:8787`，HTTPS 仍由宿主机 certbot 管。个人站点用 systemd 更简单，Docker 留给「一台机器跑多个服务」的场景。

---

## 7. 一页清单

```text
服务器
  □ 安全组 + ufw 放行 22/80/443
  □ apt 装 nginx python3-venv python3-pip sqlite3 curl
  □ /opt/muhua-agent（代码+venv）、/var/lib/muhua-agent（数据）、/etc/muhua-agent（env）

后端 muhua-agent
  □ 上传 app.py agent.py config.py tools.py requirements.txt deploy/
  □ python3 -m venv .venv && pip install -r requirements.txt
  □ /etc/muhua-agent/agent.env 填 LLM_API_KEY / DEEPSEEK_API_KEY / MEET_DB_PATH，chmod 600
  □ 装 systemd 单元，enable --now
  □ curl 127.0.0.1:8787/api/auth/me → 401

前端 muhua-meet
  □ 本地 npm install && npm run build（Node 20.19+/22.12+）
  □ .\deploy\publish.ps1 -Server root@IP
  □ nginx 站点配置 + api-proxy.conf + 取消 include
  □ nginx -t && reload
  □ certbot 上 HTTPS

验证
  □ 注册 / 登录 / 会客厅发消息，回复逐字出现
  □ 配好数据库每日备份
```
