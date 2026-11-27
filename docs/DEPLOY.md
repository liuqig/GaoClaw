# GaoClaw 容器化部署指南（阿里云 / 腾讯云轻量应用服务器）

> 面向对象：没在这台服务器上部署过任何东西的人。
> 照着从上往下做即可；标注「**控制台操作**」的步骤在云厂商网页控制台完成，其余都在服务器 SSH 里执行。
> 全部命令以 **Ubuntu 22.04 / 24.04** 为准，Debian 12 差异处会单独标注。

---

## 0. 结论速览

| 项目 | 取值 | 说明 |
| --- | --- | --- |
| 服务器规格 | **2核2G 起**，推荐 2核4G | 见 §1.1 的判断依据 |
| 系统 | Ubuntu 22.04 / 24.04 LTS，或 Debian 12 | 不要用 CentOS 7（Docker 官方源已停更） |
| 对外端口 | **只放行 22 / 80 / 443** | 8000 不对外，见 §3 |
| 运行用户 | 非 root，UID/GID = `10001` | 见 §9 卷权限 |
| 默认工具权限 | **只读**（禁用 write / edit / bash） | 见 §7，这是安全基线 |
| 实例数 | **1 个，不可水平扩容** | 状态是本地文件，见 §12.4 |
| 数据目录 | `./data/workspace` 与 `./data/home` | 备份整个 `./data` 即可 |

三条安全基线，任何一条都不要为了「方便」去掉：

1. **默认只读**：`bash` 工具是正则黑名单，不是沙箱。容器里放开等于把 shell 交给模型。
2. **非 root 运行**：容器进程 UID 10001，逃逸后拿不到宿主 root。
3. **不暴露 8000 到公网**：只监听 `127.0.0.1`，对外一律走 80/443 反向代理 + HTTPS。

---

## 1. 前置条件

### 1.1 服务器规格：1核2G 够用吗？

**运行够，构建不够。** 判断依据：

- **运行时内存**：Python 3.12 + FastAPI + uvicorn + httpx 常驻 RSS 约 **120–200 MB**，加单个会话的上下文，峰值 400 MB 左右。1核2G 跑起来没问题。
- **构建时内存**：`docker build` 要在容器里跑 `pip install`，pip 解析 + 解包 + 写 venv 的峰值常到 **600 MB–1 GB**，叠加 dockerd 自身约 300 MB，1核2G 很容易被 OOM killer 干掉，表现为 `docker build` 中途 `exit code 137`（137 = SIGKILL = OOM）。
- **CPU**：1 核构建 Python 依赖大约 3–6 分钟，2 核约 2–3 分钟。日常 API 请求是 IO 等待（等 LLM 返回），1 核够。

结论与对策（三选一）：

| 方案 | 适合谁 | 做法 |
| --- | --- | --- |
| **A. 2核2G + 2G swap** | 预算最紧 | 见 §1.3 加 swap，构建不会 OOM |
| **B. 2核4G** | 省心，推荐 | 直接够用，还能跑 Caddy + 一点余量 |
| **C. 本地构建 → 推送镜像仓库 → 服务器只 pull** | 服务器只有 1核1G/1核2G | 见 §6.4；服务器上完全不构建 |

**磁盘**：系统盘 40 GB 起步。镜像约 200 MB，`./data` 里 `usage.jsonl` / `trace.jsonl` 会持续增长，40 GB 能用很久；20 GB 也能用但要按 §12.3 配轮转。

### 1.2 系统选择

- **Ubuntu 22.04 LTS / 24.04 LTS**（推荐）：软件包新，Docker 官方源支持完整，社区资料最多。
- **Debian 12**：更省内存，命令基本一致，把下文 `apt` 部分照抄即可；注意 Debian 12 默认没有 `sudo`，需先 `apt install -y sudo`（以 root 身份）。
- **不要选**：CentOS 7（Docker CE 官方源已停止维护）、Alibaba Cloud Linux 2（Docker 版本偏旧，`docker compose` 插件需手动装）。

### 1.3 加 swap（1核2G / 2核2G 必做）

```bash
# 创建 2G swap 文件
sudo fallocate -l 2G /swapfile || sudo dd if=/dev/zero of=/swapfile bs=1M count=2048
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile

# 开机自动挂载
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab

# 确认
free -h
```

> `swapon` 失败提示 `swapon failed: Invalid argument` 时，改用 `sudo dd if=/dev/zero of=/swapfile bs=1M count=2048` 重建（某些云盘不支持 `fallocate` 的稀疏文件）。

### 1.4 需要开放的端口

| 端口 | 用途 | 是否对公网 |
| --- | --- | --- |
| 22 | SSH 管理 | 是（建议限制来源 IP） |
| 80 | HTTP（Caddy/Nginx，跳转 + ACME 验证） | 是 |
| 443 | HTTPS（反向代理到 127.0.0.1:8000） | 是 |
| 8000 | GaoClaw API | **否**，只绑 `127.0.0.1` |

---

## 2. 阿里云 / 腾讯云：放行端口

### 2.1 阿里云轻量应用服务器（**控制台操作**）

1. 登录 [轻量应用服务器控制台](https://swas.console.aliyun.com/)。
2. 左侧「服务器」→ 点你的实例 → 顶部「**防火墙**」标签页。
3. 点「**添加规则**」，逐个添加：

   | 应用类型 | 协议 | 端口范围 | 授权对象 | 备注 |
   | --- | --- | --- | --- | --- |
   | 自定义 | TCP | 80 | 0.0.0.0/0 | HTTP |
   | 自定义 | TCP | 443 | 0.0.0.0/0 | HTTPS |
   | SSH | TCP | 22 | 你的家庭/公司出口 IP | 不要把 22 对 0.0.0.0/0 敞开 |

4. **不要**添加 8000 的规则。轻量服务器的防火墙是「默认拒绝入站」，不加规则就是不通，这正是我们要的。
5. 若同一实例上有多个网站共用 80/443，规则只需一条 80、一条 443。

### 2.2 阿里云 ECS（**控制台操作**）

轻量应用服务器用的是「防火墙」，ECS 用的是「**安全组**」：

1. 登录 [ECS 控制台](https://ecs.console.aliyun.com/) → 实例 → 点实例 ID 进详情。
2. 「**安全组**」标签 → 「配置规则」→ 「入方向」→ 「手动添加」。
3. 加两条：`TCP 80/80`、`TCP 443/443`，授权对象 `0.0.0.0/0`；SSH 22 那条改成你的出口 IP。
4. 出方向保持默认「全部放通」（构建镜像、调用 LLM API 都需要出网）。

> **重要**：安全组是「白名单」，默认全部拒绝。如果你部署完发现 `curl http://公网IP/healthz` 超时，99% 是这里没放行 80/443，而不是容器的问题。

### 2.3 腾讯云轻量应用服务器（**控制台操作**）

控制台 → 轻量应用服务器 → 实例详情 → 「**防火墙**」→ 添加规则：`TCP:80`、`TCP:443`、`TCP:22`（来源填你的 IP）。同样不要放行 8000。

---

## 3. 为什么不要把 8000 暴露到公网

`docker-compose.yml` 里写的是：

```yaml
ports:
  - "127.0.0.1:8000:8000"
```

`127.0.0.1:` 这个前缀是关键 —— 它让 Docker 只把端口发布到宿主机的**回环地址**，公网网卡上根本不存在这个监听。好处：

- 即使云防火墙配错了，外部也连不上 8000，少一层暴露面。
- 反向代理（Caddy/Nginx）在同一个宿主机上，走 `127.0.0.1:8000` 完全够用。
- 强制所有外部流量经过 TLS 终止层，API Key 不会以明文 HTTP 传输。

**不要**改成 `"8000:8000"`。那会绑到 `0.0.0.0`，等于把「一个能调 LLM、能读工作区文件的服务」直接放到公网扫描器的射程内。

---

## 4. 安装 Docker 与 Compose

### 4.1 用官方脚本（最快）

```bash
# 安装 Docker Engine + buildx + compose 插件
curl -fsSL https://get.docker.com | sudo sh

# 把当前用户加入 docker 组，之后不用每条命令都 sudo
sudo usermod -aG docker $USER
newgrp docker

# 验证
docker version
docker compose version
```

### 4.2 国内服务器：用阿里云镜像源（推荐，速度快且稳定）

```bash
# 1) 卸载可能存在的旧版本
sudo apt-get remove -y docker docker-engine docker.io containerd runc 2>/dev/null

# 2) 安装依赖并添加阿里云 Docker CE 源
sudo apt-get update
sudo apt-get install -y ca-certificates curl gnupg
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://mirrors.aliyun.com/docker-ce/linux/ubuntu/gpg \
  | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
sudo chmod a+r /etc/apt/keyrings/docker.gpg

echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] \
https://mirrors.aliyun.com/docker-ce/linux/ubuntu $(. /etc/os-release && echo $VERSION_CODENAME) stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

# 3) 安装
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

# 4) 启动并设开机自启
sudo systemctl enable --now docker

# 5) 免 sudo
sudo usermod -aG docker $USER
newgrp docker

# 6) 验证
docker run --rm hello-world
docker compose version
```

> Debian 12：把上面两个 `linux/ubuntu` 换成 `linux/debian`，其余不变。

### 4.3 配置镜像加速（国内拉 `python:3.12-slim` 慢时必做）

```bash
sudo mkdir -p /etc/docker
sudo tee /etc/docker/daemon.json > /dev/null <<'EOF'
{
  "registry-mirrors": [
    "https://docker.m.daocloud.io",
    "https://dockerproxy.com",
    "https://mirror.ccs.tencentyun.com"
  ],
  "log-driver": "json-file",
  "log-opts": { "max-size": "10m", "max-file": "3" }
}
EOF

sudo systemctl daemon-reload
sudo systemctl restart docker

# 验证加速是否生效（能看到 Mirror 列表即可）
docker info | grep -A3 'Registry Mirrors'
```

> 镜像加速地址会失效，如果 `docker pull` 报 `dial tcp ... timeout`，换一个地址或去掉加速直接拉。

---

## 5. 获取代码

### 5.1 方式 A：git clone（推荐，升级最方便）

```bash
# 装 git
sudo apt-get install -y git

# 公开仓库，直接克隆
cd ~
git clone https://github.com/liuqig/GaoClaw.git
cd GaoClaw

# 确认关键文件都在
ls -1 Dockerfile .dockerignore docker-compose.yml pyproject.toml models.yaml README.md
```

> 国内 clone GitHub 慢的话：`git clone https://ghproxy.net/https://github.com/liuqig/GaoClaw.git`，或者用方式 B。

### 5.2 方式 B：从本机 scp 上传（不走 GitHub）

在你**自己的电脑**上（Windows PowerShell）执行：

```powershell
# 在项目根目录打包，排除不该上传的东西
cd D:\GaoClaw
tar --exclude=.venv --exclude=.git --exclude=__pycache__ --exclude=.pytest_cache `
    --exclude=src/gaoclaw.egg-info --exclude=data `
    -czf gaoclaw-src.tar.gz .

# 上传
scp .\gaoclaw-src.tar.gz root@<服务器公网IP>:/root/
```

然后在**服务器**上：

```bash
mkdir -p ~/GaoClaw && cd ~/GaoClaw
tar -xzf /root/gaoclaw-src.tar.gz
ls -1 Dockerfile docker-compose.yml models.yaml
```

> 用方式 B 就没有 `.git` 目录，后续升级只能重新上传（§12.2 有说明）。

### 5.3 确认目录结构

不管哪种方式，进入项目目录后应该看到：

```text
Dockerfile
.dockerignore
docker-compose.yml
pyproject.toml
models.yaml
README.md
LICENSE
NOTICE
src/
```

缺 `models.yaml` 或 `README.md` 会导致镜像构建失败（后者是 `pyproject.toml` 的 `readme` 字段依赖）。

---

## 6. 配置 `.env`

### 6.1 创建 `.env`

```bash
cd ~/GaoClaw
cp .env.example .env
chmod 600 .env          # 只有属主可读，里面是密钥

# 编辑
nano .env
```

### 6.2 必须填的项

#### ① `GAOCLAW_API_KEY` —— 必填，客户端调 API 的凭据

生成强随机值（32 字节 = 64 个十六进制字符），在服务器上直接跑：

```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
```

或者：

```bash
openssl rand -hex 32
```

把输出粘到 `.env`：

```dotenv
GAOCLAW_API_KEY=8f3a1c...（你生成的那串）
```

要求：

- 长度 ≥ 32 字符，用随机生成，不要自己敲 `password123`。
- **不要**复用 `ANTHROPIC_API_KEY` 之类的 LLM Key。
- 客户端调用时放在请求头：`Authorization: Bearer <你的 GAOCLAW_API_KEY>`。
- 泄露了就换一个再 `docker compose up -d`，不需要重建镜像。

#### ② LLM Key —— 至少填一个

按 `models.yaml` 里你实际要用的 provider 填。默认模板用 `anthropic` provider 指向 GLM 网关，那就填对应网关的 Key；用官方 Claude 就填 `ANTHROPIC_API_KEY`：

```dotenv
ANTHROPIC_API_KEY=sk-ant-xxxx
# 或
OPENAI_API_KEY=sk-xxxx
```

> `models.yaml` 里 `${ENV_NAME}` 语法支持把 Key 写进配置，但**推荐只写环境变量**，Key 不进任何文件。

#### ③ `GAOCLAW_READ_ONLY=true` —— 保持 true

见下一节。

### 6.3 不要写进 `.env` 的东西

- ❌ 行内注释：`GAOCLAW_API_KEY=abc123  # 我的 key` —— 可能被当成值的一部分，导致 401 难以排查。注释单独一行。
- ❌ 引号：`GAOCLAW_API_KEY="abc123"` 在 `env_file` 里通常没问题，但统一不加引号最稳。
- ❌ 真实密钥提交进 git：`.gitignore` 已忽略 `.env`，别手动 `git add -f`。

### 6.4 用镜像仓库分发时（对应 §1.1 方案 C）

服务器上把 `.env` 里改成用预构建镜像，`docker-compose.yml` 的 `image: gaoclaw:latest` 与之对应，然后在服务器上只 pull 不 build：

```bash
# 在你本地构建并推送（示例用阿里云容器镜像服务 ACR）
docker build -t registry.cn-hangzhou.aliyuncs.com/<你的命名空间>/gaoclaw:0.3.0 .
docker push registry.cn-hangzhou.aliyuncs.com/<你的命名空间>/gaoclaw:0.3.0

# 服务器上
docker login registry.cn-hangzhou.aliyuncs.com
docker pull registry.cn-hangzhou.aliyuncs.com/<你的命名空间>/gaoclaw:0.3.0
docker tag  registry.cn-hangzhou.aliyuncs.com/<你的命名空间>/gaoclaw:0.3.0 gaoclaw:latest
docker compose up -d
```

---

## 7. 只读模式：真正生效的开关在哪

**这一节很重要，别跳过。**

`.env` 里的 `GAOCLAW_READ_ONLY=true` 是给 `[api]` 层读的开关。**当前 `src/` 里真正决定工具集的是工作区设置文件**：

```text
<workspace>/.gaoclaw/settings.json  →  {"read_only_mode": true}
```

容器里 workspace 固定为 `/workspace`，对应宿主 `./data/workspace`。所以：

### 7.1 创建只读设置（首次部署必做）

```bash
cd ~/GaoClaw

# 建目录（如果还没有）
mkdir -p ./data/workspace/.gaoclaw ./data/home

# 写只读开关
cat > ./data/workspace/.gaoclaw/settings.json <<'EOF'
{
  "read_only_mode": true
}
EOF

# 关键：把属主改成容器里的 UID/GID，否则容器写不进去（见 §9）
sudo chown -R 10001:10001 ./data
```

### 7.2 为什么必须默认只读

`bash` 工具的实现是**正则黑名单**，不是沙箱：它拦截一批已知危险命令，但绕过的办法很多（写脚本、用解释器、拼字符串）。在容器里这意味着：

- 模型能读 `/workspace` 下所有文件（包括你放进去的代码和 `.gaoclaw` 里的会话记录）；
- 一旦放开 `bash`，模型可以执行任意命令，读到容器内所有可读文件，包括环境变量里的 **LLM Key**；
- 容器虽然非 root、有 `no-new-privileges`，但内网横向探测、外发数据是拦不住的。

所以：**对外提供的 API 默认只读**。真要让它改代码，就单独起一个实例、只绑内网、只给自己用。

### 7.3 临时放开（不建议）

```bash
# 改成 false 后重启容器生效
sudo sed -i 's/"read_only_mode": true/"read_only_mode": false/' ./data/workspace/.gaoclaw/settings.json
docker compose restart
```

改回 true 同样操作。**不要**把 false 状态留在公网实例上。

### 7.4 验证只读是否真的生效

```bash
# 1) 确认文件在、内容对、属主对
ls -l ./data/workspace/.gaoclaw/settings.json
cat ./data/workspace/.gaoclaw/settings.json

# 2) 让容器内的 Python 读一遍（能读到且是 True 才算生效）
docker compose exec gaoclaw-api python -c "
from coding_agent.resources import WorkspaceResourceLoader
s = WorkspaceResourceLoader('/workspace').load().settings
print('read_only_mode =', s.read_only_mode)
"
```

期望输出 `read_only_mode = True`。如果输出 `None`，说明 JSON 没被读到（路径错或属主导致读不了）。

---

## 8. 首次启动与验证

### 8.1 构建并启动

```bash
cd ~/GaoClaw

# 前台构建，方便看构建日志（第一次要拉基础镜像 + 装依赖，2~6 分钟）
docker compose build

# 后台启动
docker compose up -d
```

输出应类似：

```text
[+] Building 95.4s (18/18) FINISHED
[+] Running 2/2
 ✔ Network gaoclaw_default       Created
 ✔ Container gaoclaw-api         Started
```

### 8.2 看日志

```bash
# 全量日志
docker compose logs

# 持续跟随（Ctrl+C 退出，不影响容器）
docker compose logs -f

# 只看最近 100 行
docker compose logs --tail=100
```

正常启动日志里能看到 uvicorn 的 `Uvicorn running on http://0.0.0.0:8000`（或 `127.0.0.1`）。

### 8.3 验证 `/healthz`

在**服务器上**：

```bash
# 方式 1：curl 打回环
curl -i http://127.0.0.1:8000/healthz

# 期望
# HTTP/1.1 200 OK
# content-type: application/json
# {"status":"ok"}   ← 具体 body 以 [api] 层实现为准，状态码 200 是关键

# 方式 2：不装 curl 也能测（用容器里的 python）
docker compose exec gaoclaw-api python -c "
import urllib.request
print(urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status)
"
```

### 8.4 看 HEALTHCHECK 状态

```bash
docker inspect --format '{{.State.Health.Status}}' gaoclaw-api
```

- `starting`：还在 `start_period`（20 秒）内，等一会儿再看。
- `healthy`：✅ 正常。
- `unhealthy`：`/healthz` 没返回 200，看 §13 故障排查。

实时跟踪：

```bash
watch -n 2 "docker inspect --format '{{.State.Health.Status}}' gaoclaw-api"
```

### 8.5 用 API Key 调一次真实接口

```bash
# 从 .env 里取 key，避免手打出错
export GAOCLAW_API_KEY=$(grep '^GAOCLAW_API_KEY=' .env | cut -d= -f2-)

curl -i http://127.0.0.1:8000/healthz

# 带鉴权调业务接口（路径以 [api] 层文档为准，例如 /v1/models）
curl -i -H "Authorization: Bearer $GAOCLAW_API_KEY" \
     http://127.0.0.1:8000/v1/models
```

期望：带 key 返回 200；不带 key 返回 `401`。

```bash
# 验证 401：故意不带 header
curl -i http://127.0.0.1:8000/v1/models
# 期望 HTTP/1.1 401 Unauthorized
```

### 8.6 确认容器是非 root

```bash
docker compose exec gaoclaw-api id
# 期望：uid=10001(gaoclaw) gid=10001(gaoclaw) groups=10001(gaoclaw)
```

### 8.7 确认 8000 没暴露到公网

```bash
# 在服务器上看监听地址：应该是 127.0.0.1:8000，不是 0.0.0.0:8000
sudo ss -lntp | grep 8000

# 期望
# LISTEN 0 4096 127.0.0.1:8000 0.0.0.0:* users:(("docker-proxy",...))
```

再在**你自己的电脑**上试（公网 IP）：

```powershell
# 期望：连接超时/拒绝。能连上说明端口暴露了，立刻改回 127.0.0.1
Test-NetConnection -ComputerName <服务器公网IP> -Port 8000
```

---

## 9. 卷权限问题：非 root + 绑定挂载的经典坑

### 9.1 为什么会出问题

- 容器里进程是 **UID 10001**。
- `./data/workspace` 和 `./data/home` 是**绑定挂载**（bind mount），用的是宿主机目录的真实属主。
- 宿主目录默认属主是 `root`（你用 `sudo` 建）或 `ubuntu`（UID 1000）。
- 结果：容器里的 10001 对这两个目录**没有写权限**。

症状：

```text
PermissionError: [Errno 13] Permission denied: '/workspace/.gaoclaw/sessions'
PermissionError: [Errno 13] Permission denied: '/home/gaoclaw/.gaoclaw/usage.jsonl'
```

### 9.2 一次性修复（首次部署必做）

```bash
cd ~/GaoClaw

# 先建好目录
mkdir -p ./data/workspace ./data/home

# 把属主改成容器里的 UID/GID
sudo chown -R 10001:10001 ./data

# 确认
ls -ln ./data
# 期望两行都以 10001 10001 开头，例如：
# drwxr-xr-x 3 10001 10001 4096 ... ./data/home
# drwxr-xr-x 4 10001 10001 4096 ... ./data/workspace
```

> `chown` 之后宿主上你 `ubuntu` 用户就没法直接 `cat` 里面的文件了，需要 `sudo cat`。这是预期行为，不是故障。

### 9.3 后续新建文件也要注意

如果你后来用 `sudo` 或 `ubuntu` 用户在 `./data` 下手工创建了文件（例如 §7.1 的 `settings.json`），属主会变回 root/ubuntu，容器又写不进去。**每次手工动过 `./data`，就再跑一次**：

```bash
sudo chown -R 10001:10001 ./data
```

§7.1 的命令顺序已经把这一步放在最后，照抄就不会踩坑。

### 9.4 为什么不用「改成 root 运行」来解决

能，但那等于放弃安全基线 #2。容器进程是 root 时，任何 RCE 都是宿主 root（配合 `no-new-privileges` 能挡一部分提权，但读文件、改文件挡不住）。正确做法是固定 UID 10001，宿主机配合 `chown`。

### 9.5 备选：用命名卷（不需要 chown）

如果实在不想管属主，可以把 compose 里的绑定挂载换成命名卷：

```yaml
volumes:
  - gaoclaw-workspace:/workspace
  - gaoclaw-home:/home/gaoclaw

# 文件末尾
volumes:
  gaoclaw-workspace:
  gaoclaw-home:
```

命名卷由 Docker 管理，首次创建时自动继承镜像里 `/workspace` 和 `/home/gaoclaw` 的属主（镜像里已经 `chown 10001:10001` 了），所以不会报权限错误。

**代价**：数据在 `/var/lib/docker/volumes/` 下，备份和查看都要走 `docker run --rm -v ...`，不如 `./data` 直观。**本项目默认用绑定挂载**，就是为了 `tar czf` 一句就能备份。

---

## 10. HTTPS 与反向代理

### 10.1 为什么必须上 HTTPS

客户端每次请求都要发 `Authorization: Bearer <GAOCLAW_API_KEY>`。**HTTP 明文传输意味着**：

- 同链路上的任何一跳（运营商、公共 WiFi、云厂商内网设备）都能看到这个 Key；
- Key 泄露 = 别人可以用你的额度调 LLM，还能读写你的工作区数据；
- 浏览器和多数 HTTP 客户端库会对 `http://` + 鉴权头的组合给出警告。

**结论：只要不是 `127.0.0.1` 直连，就必须 HTTPS。**

### 10.2 方案 A：Caddy（推荐，自动申请并续期证书）

**为什么选 Caddy 而不是 Nginx**：一个配置文件搞定、自动 ACME 申请、自动续期、自动 HTTP→HTTPS 跳转，全部内置。Nginx 方案（§10.3）需要额外装 certbot、配 systemd timer 续期、手工写 80→443 跳转，出错点更多。

#### 安装 Caddy（宿主直接装，不进容器）

```bash
sudo apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
  | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
  | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo apt-get update
sudo apt-get install -y caddy

caddy version
```

#### 配置 `/etc/caddy/Caddyfile`

```bash
sudo tee /etc/caddy/Caddyfile > /dev/null <<'EOF'
# 把 api.example.com 换成你自己的域名（必须已解析到本机公网 IP）
api.example.com {
	# 反代到宿主回环上的 GaoClaw
	reverse_proxy 127.0.0.1:8000 {
		# 让后端看到真实客户端 IP
		header_up X-Real-IP {remote_host}
		header_up X-Forwarded-For {remote_host}
		header_up X-Forwarded-Proto {scheme}
	}

	# 流式响应（SSE）不要被缓冲
	flush_interval -1

	# 单次 LLM 调用可能很久，放宽超时
	timeouts {
		read_body 60s
		write 600s
		idle 600s
	}

	# 基础安全头
	header {
		Strict-Transport-Security "max-age=31536000; includeSubDomains"
		X-Content-Type-Options "nosniff"
		X-Frame-Options "DENY"
		-Server
	}

	encode gzip

	log {
		output file /var/log/caddy/gaoclaw.log {
			roll_size 10MiB
			roll_keep 5
		}
	}
}
EOF

# 语法检查（不通过会直接报错，别跳过）
sudo caddy validate --config /etc/caddy/Caddyfile

# 重启生效
sudo systemctl restart caddy
sudo systemctl enable caddy

# 看状态与日志
sudo systemctl status caddy
sudo journalctl -u caddy -n 50 --no-pager
```

#### 验证

```bash
# 证书是否签发成功（第一次约 5~30 秒）
curl -I https://api.example.com/healthz
# 期望：HTTP/2 200

# 确认 HTTP 自动跳 HTTPS
curl -I http://api.example.com/healthz
# 期望：308，Location: https://api.example.com/healthz
```

> 证书申请失败的常见原因：域名没解析到本机、80/443 没在云防火墙放行、域名未备案被拦截（见 §11）。

### 10.3 方案 B：Nginx + certbot

#### 安装

```bash
sudo apt-get update
sudo apt-get install -y nginx certbot python3-certbot-nginx
```

#### 配置 `/etc/nginx/sites-available/gaoclaw`

```bash
sudo tee /etc/nginx/sites-available/gaoclaw > /dev/null <<'EOF'
server {
    listen 80;
    listen [::]:80;
    server_name api.example.com;

    # certbot 的 ACME 验证目录
    location /.well-known/acme-challenge/ {
        root /var/www/html;
    }

    location / {
        return 301 https://$host$request_uri;
    }
}

server {
    listen 443 ssl;
    listen [::]:443 ssl;
    http2 on;
    server_name api.example.com;

    # certbot 会自动填这两行，先占位
    ssl_certificate     /etc/letsencrypt/live/api.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/api.example.com/privkey.pem;
    ssl_protocols       TLSv1.2 TLSv1.3;
    ssl_ciphers         HIGH:!aNULL:!MD5;
    ssl_session_cache   shared:SSL:10m;
    ssl_session_timeout 1d;

    # 安全头
    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header X-Frame-Options "DENY" always;
    server_tokens off;

    # 单次 LLM 调用可能很久
    client_max_body_size 20m;
    proxy_read_timeout   600s;
    proxy_send_timeout   600s;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;

        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        # SSE / 流式响应：关掉缓冲
        proxy_buffering off;
        proxy_cache off;
        chunked_transfer_encoding on;
    }
}
EOF

# 启用站点
sudo ln -sf /etc/nginx/sites-available/gaoclaw /etc/nginx/sites-enabled/gaoclaw
sudo rm -f /etc/nginx/sites-enabled/default

# 先测语法（此时证书还不存在，会报错，正常）
sudo nginx -t
```

#### 先拿证书（首次执行时用 standalone 或临时注释 ssl 段）

最省事的做法：先只保留 80 端口的 server 块，拿证书后再放开 443。

```bash
# 1) 临时让 80 只做 ACME
sudo certbot certonly --nginx -d api.example.com --non-interactive --agree-tos -m you@example.com

# 2) 证书拿到后再启用完整配置
sudo ln -sf /etc/nginx/sites-available/gaoclaw /etc/nginx/sites-enabled/gaoclaw
sudo nginx -t && sudo systemctl reload nginx

# 3) 续期是自动的（certbot 会装 systemd timer），手动测一次
sudo certbot renew --dry-run
sudo systemctl list-timers | grep certbot
```

#### 验证

```bash
curl -I https://api.example.com/healthz
sudo tail -n 50 /var/log/nginx/error.log
```

### 10.4 只想自己调，不想买域名

三种可用做法：

1. **SSH 隧道**（最安全，零配置）：在你自己电脑上
   ```powershell
   ssh -N -L 8000:127.0.0.1:8000 root@<服务器公网IP>
   ```
   然后本机访问 `http://127.0.0.1:8000`。流量全程走 SSH 加密，不需要域名、不需要备案、不需要开 80/443。
2. **自签证书**：`openssl req -x509 -newkey rsa:2048 -nodes -days 365 -keyout key.pem -out cert.pem -subj "/CN=<公网IP>"`，配到 Caddy/Nginx，客户端需要 `-k` 或信任该证书。浏览器会红。
3. **WireGuard / Tailscale 内网**：把服务器和你的电脑放进同一个虚拟内网，只在内网访问 8000。

**推荐第 1 种**：不用域名、不用备案、不用证书，还不会把服务暴露在公网。

---

## 11. 域名与 ICP 备案

国内服务器（阿里云/腾讯云大陆地域）用域名对外提供 HTTP 服务，**必须先完成 ICP 备案**，否则：

- 云厂商会拦截 80/443 的入站流量（表现为域名访问超时，但 IP 直连正常）；
- 未备案域名解析到大陆 IP 属于违规，可能被停机。

要点：

| 场景 | 需要备案吗 | 说明 |
| --- | --- | --- |
| 域名 → 大陆服务器 80/443 | **需要** | 阿里云「备案」控制台提交，通常 7–20 个工作日 |
| 域名 → 香港/海外服务器 | 不需要 | 但延迟高、跨境链路不稳 |
| 只用 **IP + 端口** 自己调 | 不需要 | 但 IP 直连无法用 Let's Encrypt（不支持给纯 IP 签证书） |
| 只用 **SSH 隧道 / 内网** | 不需要 | 见 §10.4 方案 1，推荐 |
| 只给内部几台机器用 | 不需要 | 走内网 IP 或 VPN |

备案期间怎么办：用 §10.4 的 SSH 隧道先跑起来，备案下来再接域名。

> 备案是**控制台 + 邮寄/核验**流程，本指南不展开，阿里云「备案」控制台有逐步引导。

---

## 12. 运维

### 12.1 日志

```bash
cd ~/GaoClaw

# 跟随
docker compose logs -f

# 最近 200 行
docker compose logs --tail=200

# 只看某个时间之后
docker compose logs --since 30m

# 容器内应用日志（如果 [api] 层写了文件）
docker compose exec gaoclaw-api ls -l /workspace/.gaoclaw

# 反向代理日志
sudo journalctl -u caddy -n 100 --no-pager     # Caddy
sudo tail -n 100 /var/log/nginx/access.log     # Nginx
```

Docker 自身日志已按 `10m × 3` 轮转（见 `docker-compose.yml` 的 `logging` 段），不会无限增长。

### 12.2 升级

```bash
cd ~/GaoClaw

# 1) 备份（务必先备份，见 12.3）
tar czf ~/gaoclaw-backup-$(date +%F-%H%M).tar.gz ./data .env

# 2) 拉新代码
git pull

# 3) 重建并重启（--build 会重跑 pip install）
docker compose up -d --build

# 4) 验证
docker compose ps
docker compose logs --tail=50
curl -i http://127.0.0.1:8000/healthz
```

> 只改了 `.env` 不需要 `--build`，`docker compose up -d` 即可（会重建容器但不重建镜像）。
> 只改了 `models.yaml`：它被 `COPY` 进镜像，需要 `--build`。

回滚：

```bash
git log --oneline -5          # 找到上一个提交
git checkout <commit>
docker compose up -d --build
```

用 §5.2 scp 方式部署的（没有 `.git`）：重新上传覆盖，再 `docker compose up -d --build`。

### 12.3 数据备份与日志轮转

**备份**（整个 `./data` 就是全部状态，没有数据库）：

```bash
cd ~/GaoClaw

# 打包（用 sudo 因为目录属主是 10001）
sudo tar czf ~/gaoclaw-backup-$(date +%F-%H%M).tar.gz ./data

# 确认大小
ls -lh ~/gaoclaw-backup-*.tar.gz
```

**恢复到新机器**：

```bash
# 新机器上装好 Docker、克隆代码后
sudo mkdir -p ./data
sudo tar xzf ~/gaoclaw-backup-2025-01-01-1200.tar.gz -C ./
sudo chown -R 10001:10001 ./data
docker compose up -d
```

**自动每日备份**（crontab）：

```bash
(crontab -l 2>/dev/null; echo "0 3 * * * cd $HOME/GaoClaw && sudo tar czf $HOME/backups/gaoclaw-\$(date +\%F).tar.gz ./data && find $HOME/backups -name 'gaoclaw-*.tar.gz' -mtime +14 -delete") | crontab -
mkdir -p ~/backups
crontab -l
```

> 最好再把备份同步到对象存储（`ossutil cp` / `coscli cp`）或另一台机器，别只留在同一块盘上。

**`usage.jsonl` / `trace.jsonl` 轮转**（长期运行必做，见 §13「磁盘被撑满」）：

```bash
# 看当前大小
sudo du -sh ./data/home/.gaoclaw/*.jsonl 2>/dev/null

# 手工归档（保留最近 30 天的示例，需 jq）
sudo sh -c 'cd ./data/home/.gaoclaw && \
  tail -n 200000 usage.jsonl > usage.jsonl.new && \
  mv usage.jsonl.new usage.jsonl && \
  chown 10001:10001 usage.jsonl'
```

或者干脆用 `logrotate`：

```bash
sudo tee /etc/logrotate.d/gaoclaw > /dev/null <<'EOF'
/home/ubuntu/GaoClaw/data/home/.gaoclaw/*.jsonl {
    weekly
    rotate 4
    compress
    copytruncate
    missingok
    notifempty
    su 10001 10001
}
EOF

sudo logrotate -d /etc/logrotate.d/gaoclaw   # 干跑检查
```

> 把 `/home/ubuntu/` 换成你的实际路径（`echo $HOME` 看）。

### 12.4 单实例约束：不要扩容

状态全部是**本地文件**：

| 路径 | 内容 |
| --- | --- |
| `/workspace/.gaoclaw/` | sessions、im events、settings.json、prompt.md、tools.json |
| `/home/gaoclaw/.gaoclaw/usage.jsonl` | 用量账本（跨会话成本汇总） |
| `/home/gaoclaw/.gaoclaw/trace.jsonl` | 追踪记录 |

没有数据库、没有分布式锁、没有共享存储。因此：

- ❌ `docker compose up -d --scale gaoclaw-api=3` —— 三个进程写同一批文件，`usage.jsonl` 会交错损坏，sessions 会互相覆盖。
- ❌ 挂到 K8s / ECS 多副本 —— 同上，且各副本看不到彼此的会话。
- ✅ 需要更高并发时：升级单机规格（2核4G → 4核8G），调 `GAOCLAW_MAX_SESSIONS`，而不是加副本。
- ✅ 真要多副本：得先把状态外置（Redis/Postgres + 共享存储），那是架构改造，不在本指南范围。

### 12.5 常用运维命令

```bash
cd ~/GaoClaw

docker compose ps                       # 状态与健康
docker compose restart                  # 重启（不重建）
docker compose down                     # 停止并删除容器（数据在 ./data，不受影响）
docker compose up -d                    # 重新启动
docker compose exec gaoclaw-api bash    # 进容器（非 root，UID 10001）
docker compose exec gaoclaw-api gaoclaw-usage      # 用量报告
docker compose exec gaoclaw-api gaoclaw-trace --help
docker stats gaoclaw-api --no-stream    # 实时资源占用
df -h                                   # 磁盘
```

> `docker compose down -v` 会删命名卷。本项目用绑定挂载，`-v` 不影响 `./data`，但养成习惯：**不要随便加 `-v`**。

---

## 13. 故障排查

### 13.1 速查表

| 症状 | 最可能原因 | 定位命令 | 修复 |
| --- | --- | --- | --- |
| `docker compose up` 报 `env file .env not found` | 没建 `.env` | `ls -l .env` | `cp .env.example .env` 并填值 |
| 容器起不来，`ExitCode 137` | 构建或运行时 OOM | `docker compose logs`；`dmesg \| grep -i oom` | 加 swap（§1.3）或升规格 |
| 容器反复重启，日志 `exec: "gaoclaw-api": executable file not found` | `[api]` extra 没装上 | `docker compose exec gaoclaw-api pip show fastapi` | 见 13.2 |
| `healthz` 不通，health `unhealthy` | 服务没监听 8000 / 启动报错 / 路径不对 | `docker compose logs --tail=100` | 见 13.3 |
| `curl 127.0.0.1:8000/healthz` 通，公网域名不通 | 云防火墙没放行 80/443，或 Caddy/Nginx 没起来 | `sudo systemctl status caddy`；`sudo ss -lntp \| grep -E '80\|443'` | §2 放行端口；重启反代 |
| 401 鉴权失败 | Key 不匹配 / header 格式错 / `.env` 值带了注释 | 见 13.4 | 见 13.4 |
| `PermissionError: [Errno 13]` / 容器写不进 `/workspace` | 绑定挂载属主不是 10001 | `ls -ln ./data` | `sudo chown -R 10001:10001 ./data`（§9） |
| LLM 调用超时 `httpx.ReadTimeout` | 出网被墙 / Key 无效 / 网关慢 / 代理超时短 | 见 13.5 | 见 13.5 |
| 磁盘满 `No space left on device` | `usage.jsonl` / `trace.jsonl` 无限增长 | `sudo du -sh ./data/*` | §12.3 轮转 + 清理 |
| `docker build` 卡在 `pip install` 很久 | 没配镜像加速 / 服务器带宽小 | `docker info \| grep -A3 Mirror` | §4.3 配加速 |
| 构建报 `ERROR: failed to compute cache key: "README.md" not found` | 上传代码时漏了文件 | `ls README.md models.yaml` | 补齐（§5.3） |
| 域名访问超时但 IP 正常 | **未备案**被拦 | `curl -I http://<IP>/healthz` | §11 备案，或改用 SSH 隧道 |

### 13.2 `[api]` extra 没装上（镜像能构建但服务起不来）

`pip install ".[api]"` 在 `pyproject.toml` **还没有 `[api]` extra** 时不会报错，只打一条警告：

```text
WARNING: gaoclaw 0.3.0.dev0 does not provide the extra 'api'
```

镜像照样构建成功，但 `gaoclaw-api` 命令不存在，容器启动即退出。

确认：

```bash
# 容器里有没有这个入口
docker compose exec gaoclaw-api which gaoclaw-api

# FastAPI 装没装
docker compose exec gaoclaw-api python -c "import fastapi; print(fastapi.__version__)"

# 构建日志里有没有那条 WARNING
docker compose build 2>&1 | grep -i "does not provide the extra"
```

修复：确认 `pyproject.toml` 里已经有：

```toml
[project.optional-dependencies]
api = ["fastapi>=0.110", "uvicorn[standard]>=0.27"]
```

然后 `docker compose up -d --build` 重建。

### 13.3 `healthz` 不通

按顺序排查：

```bash
# 1) 容器在跑吗
docker compose ps

# 2) 应用起来了吗（看有没有 uvicorn 的启动行 / 有没有 traceback）
docker compose logs --tail=100

# 3) 容器内部能不能连上自己
docker compose exec gaoclaw-api python -c "
import urllib.request
try:
    print(urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status)
except Exception as e:
    print('FAIL:', type(e).__name__, e)
"

# 4) 健康检查的历史输出（能看到每次探测的 stderr）
docker inspect --format '{{json .State.Health}}' gaoclaw-api | python3 -m json.tool

# 5) 端口有没有在听
docker compose exec gaoclaw-api python -c "
import socket
s=socket.socket(); print('connect ok' if s.connect_ex(('127.0.0.1',8000))==0 else 'refused')
"
```

常见原因：

- 应用实际监听 `8000` 之外的口径（比如 `8001`）→ 改 `docker-compose.yml` 的端口与 `EXPOSE`。
- `/healthz` 路径不同（比如 `/health`）→ 改 `HEALTHCHECK` 与 compose 的 `test`，或者让 `[api]` 层加上 `/healthz`。
- 应用启动时抛异常退出（比如 `models.yaml` 读不到）→ 看日志里的 traceback。

### 13.4 401 鉴权失败

```bash
# 1) 确认 .env 里的值没有被注释污染（值后面不该有 # ...）
grep '^GAOCLAW_API_KEY=' .env | cat -A | head -1
# 正常：GAOCLAW_API_KEY=8f3a...$     ← 行尾就是 $，没有多余空格或 # 注释

# 2) 确认容器里真的拿到了这个变量
docker compose exec gaoclaw-api sh -c 'echo "${GAOCLAW_API_KEY:0:8}...（长度 ${#GAOCLAW_API_KEY}）"'

# 3) 用同一个值手工调
export K=$(grep '^GAOCLAW_API_KEY=' .env | cut -d= -f2-)
curl -i -H "Authorization: Bearer $K" http://127.0.0.1:8000/v1/models
```

排查要点：

- header 必须是 `Authorization: Bearer <key>`，`Bearer` 后面**一个空格**，大小写敏感。
- `.env` 改了要 `docker compose up -d` 才会重新注入（`restart` 不会重读 `env_file`）。
- 如果容器里 `echo ${#GAOCLAW_API_KEY}` 是 0，说明变量名拼错或 `env_file` 没生效。

### 13.5 LLM 调用超时

```bash
# 1) 容器能出网吗（访问 LLM 网关）
docker compose exec gaoclaw-api python -c "
import urllib.request
try:
    urllib.request.urlopen('https://api.anthropic.com', timeout=8)
    print('egress ok')
except Exception as e:
    print('egress FAIL:', type(e).__name__, e)
"

# 2) Key 有效吗（用 curl 直接打网关，注意别把 Key 打进 shell 历史）
docker compose exec gaoclaw-api python -c "
import os, urllib.request
k = os.environ.get('ANTHROPIC_API_KEY','')
print('key length =', len(k))
"
```

常见原因与对策：

| 原因 | 表现 | 对策 |
| --- | --- | --- |
| 服务器出网被限制 | 上面第 1 步就 FAIL | 云防火墙出方向放通 443；或给 Docker 配 HTTP 代理 |
| 网关在国内访问慢/不通 | `httpx.ReadTimeout` / `ConnectTimeout` | `models.yaml` 里换成国内可用的 base_url（如智谱、通义） |
| 单次请求确实很久（长上下文） | 请求发出后 60s+ 才失败 | 反代超时调到 600s（§10.2/§10.3 已配）；客户端超时也调大 |
| Key 无效/欠费 | `401` / `403` / `insufficient_quota` | 换 Key、充值 |
| DNS 解析失败 | `NameResolutionError` | 检查 `/etc/resolv.conf`，或 `docker run --dns 223.5.5.5` |

需要给 Docker 配代理时：

```bash
sudo mkdir -p /etc/systemd/system/docker.service.d
sudo tee /etc/systemd/system/docker.service.d/proxy.conf > /dev/null <<'EOF'
[Service]
Environment="HTTP_PROXY=http://127.0.0.1:7890"
Environment="HTTPS_PROXY=http://127.0.0.1:7890"
Environment="NO_PROXY=localhost,127.0.0.1"
EOF
sudo systemctl daemon-reload && sudo systemctl restart docker
```

### 13.6 磁盘被 `usage.jsonl` 撑满

```bash
# 看谁在长
sudo du -sh ./data/home/.gaoclaw/* 2>/dev/null | sort -h | tail -10
df -h

# 直接清空（不删文件，避免容器里 fd 失效）
sudo truncate -s 0 ./data/home/.gaoclaw/trace.jsonl
```

**`trace.jsonl` 是排查用的，可以直接清；`usage.jsonl` 是成本账本，清之前先导出归档**：

```bash
sudo cp ./data/home/.gaoclaw/usage.jsonl ~/usage-archive-$(date +%F).jsonl
sudo truncate -s 0 ./data/home/.gaoclaw/usage.jsonl
```

长期方案：§12.3 的 `logrotate`。或者在 `.env` 里把 `GAOCLAW_TRACE_FILE` 指到别处 / 关掉追踪。

---

## 14. 成本估算

> **以下是估算区间，不是报价**。实际以云厂商当期活动价为准，新用户首年通常有大幅折扣。

### 14.1 服务器

| 规格 | 阿里云轻量（估算） | 腾讯云轻量（估算） | 适用场景 |
| --- | --- | --- | --- |
| 1核1G / 3M | ¥30–50 / 月 | ¥25–45 / 月 | **不推荐**，构建会 OOM，只能 pull 预构建镜像 |
| 1核2G / 3M | ¥50–80 / 月 | ¥45–70 / 月 | 个人试用，需加 2G swap |
| **2核2G / 4M** | **¥60–110 / 月** | **¥55–100 / 月** | **推荐起点**，能构建能跑 |
| 2核4G / 5M | ¥110–180 / 月 | ¥100–160 / 月 | 多人共用、跑 Caddy + 备份 |
| 4核8G / 8M | ¥250–450 / 月 | ¥230–400 / 月 | 高并发会话（`GAOCLAW_MAX_SESSIONS` 可调到 64+） |

带宽说明：3M 带宽对 API 服务够用（请求/响应是 JSON，主要延迟在等 LLM）。如果要做大文件上传/流式长文本，选 5M 以上。

### 14.2 其他成本

| 项目 | 估算 | 备注 |
| --- | --- | --- |
| 域名 | ¥30–80 / 年 | `.com` 首年便宜，续费贵 |
| ICP 备案 | 免费 | 需 7–20 工作日 |
| 对象存储备份 | ¥1–5 / 月 | 备份体积小，几乎可忽略 |
| 快照 | ¥0.1–0.2 / GB / 月 | 建议开每周快照，¥5/月以内 |
| **LLM API 调用** | **变动成本，通常是最大头** | 用 `gaoclaw-usage` 看实际花费 |

### 14.3 查看实际 LLM 花费

```bash
docker compose exec gaoclaw-api gaoclaw-usage
docker compose exec gaoclaw-api gaoclaw-usage --by day
docker compose exec gaoclaw-api gaoclaw-usage --by model
```

---

## 15. 安全清单

部署完逐条打勾：

- [ ] **只读模式已开**：`./data/workspace/.gaoclaw/settings.json` 里 `read_only_mode: true`，且 §7.4 验证输出 `True`。
- [ ] **`GAOCLAW_API_KEY` 是随机生成的**：≥ 32 字符，由 `secrets.token_hex(32)` 或 `openssl rand -hex 32` 产生，不是手敲的、没复用 LLM Key。
- [ ] **8000 没有暴露到公网**：`sudo ss -lntp | grep 8000` 显示 `127.0.0.1:8000`；从外部 `Test-NetConnection -Port 8000` 连不上。
- [ ] **云防火墙只放行 22 / 80 / 443**：控制台确认没有 8000 的规则。
- [ ] **HTTPS 已启用**：`curl -I https://你的域名/healthz` 返回 200，`http://` 自动跳转。
- [ ] **`.env` 权限 600**：`ls -l .env` 显示 `-rw-------`。
- [ ] **`.env` 没进 git**：`git status --short` 里看不到 `.env`。
- [ ] **容器非 root**：`docker compose exec gaoclaw-api id` 显示 `uid=10001`。
- [ ] **备份已配**：`crontab -l` 有备份任务，或手工跑过一次 `tar czf`。
- [ ] **磁盘有余量**：`df -h` 使用率 < 80%，`usage.jsonl` 有轮转策略。
- [ ] **SSH 加固**：22 端口限制来源 IP，禁用密码登录改用密钥（`/etc/ssh/sshd_config` 里 `PasswordAuthentication no`）。

### 关于 `bash` 工具：再强调一次

`bash` 工具是**正则黑名单，不是沙箱**。它拦截 `rm -rf /`、`dd`、`mkfs` 这类明显危险的命令，但：

- 写个 Python 脚本再执行、用 `$(...)` 拼接、读 `/proc/self/environ` 拿环境变量 —— 都拦不住；
- 容器里的环境变量包含 **LLM API Key**，模型一旦能执行命令就能读到；
- 容器虽然有 `no-new-privileges`、非 root，但**出网不受限**，数据外发拦不住。

所以：

1. 公网实例**永远** `read_only_mode: true`。
2. 真要让它写代码，起第二个实例、只绑 `127.0.0.1`、只给自己用，且不要在同一实例里放生产 Key。
3. 长期方案是给 `bash` 工具换成真正的沙箱（容器内再套 gVisor / bubblewrap / firejail），那是后续工作。

---

## 16. 附录

### 16.1 完整最小流程（复制粘贴版）

```bash
# ==== 服务器上，全新 Ubuntu 22.04 ====

# 1) 装 Docker
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER && newgrp docker

# 2) 拿代码
cd ~ && git clone https://github.com/liuqig/GaoClaw.git && cd GaoClaw

# 3) 配置
cp .env.example .env && chmod 600 .env
python3 -c "import secrets; print('GAOCLAW_API_KEY=' + secrets.token_hex(32))"
nano .env      # 粘上面生成的 key；填 ANTHROPIC_API_KEY；确认 GAOCLAW_READ_ONLY=true

# 4) 只读设置 + 目录属主
mkdir -p ./data/workspace/.gaoclaw ./data/home
printf '{\n  "read_only_mode": true\n}\n' > ./data/workspace/.gaoclaw/settings.json
sudo chown -R 10001:10001 ./data

# 5) 起服务
docker compose up -d --build

# 6) 验证
docker compose ps
docker inspect --format '{{.State.Health.Status}}' gaoclaw-api
curl -i http://127.0.0.1:8000/healthz
docker compose exec gaoclaw-api id

# 7) 对外：装 Caddy + 域名（见 §10.2），或直接 SSH 隧道（见 §10.4）
```

### 16.2 与仓库其他文档的关系

| 文档 | 内容 |
| --- | --- |
| `README.md` | 项目是什么、本地怎么跑 |
| `docs/DESIGN.md` | 架构设计 |
| `docs/API.md` | HTTP API 接口说明（`[api]` 层） |
| `docs/DEPLOY.md`（本文） | 容器化部署与运维 |
| `SECURITY.md` | 漏洞报告流程 |

### 16.3 已知限制

1. **单实例**：本地文件状态，不能水平扩容（§12.4）。
2. **只读模式靠 `settings.json`**：`GAOCLAW_READ_ONLY` 环境变量由 `[api]` 层消费，`src/` 里目前没有读它（§7）。
3. **`[api]` extra 是可选依赖**：`pyproject.toml` 没有 `api` extra 时，`pip install ".[api]"` 只警告不报错，镜像能构建但服务起不来（§13.2）。
4. **`bash` 工具非沙箱**（§15）。
5. **`./data` 未在 `.gitignore` 中**：在项目目录里跑过 `docker compose up` 后，`git status` 会看到 `data/`。不要 `git add` 它。
