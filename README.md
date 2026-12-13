# Beacon Shell (besh)

**把闲置算力变成 AI Agent 可远程操作的工人。**

闲置算力随处可见：手机 Termux、免费的云 IDE、云 Notebook……但它们大多没有公网 IP，没法通过 SSH 远程操作。

besh 用一个"信标 + 工人"的架构解决这个问题：只要闲置终端能访问外网，就能反向连接信标、领取命令、回传结果——你（或你的 AI Agent）则可以像操作 tmux 一样操作散落在各处的机器。

```mermaid
flowchart TB
    UR["人类"]
    AG["AI Agent"]
    RC["本地电脑<br>besh run -t 工人ID:窗口名 命令"]
    BE["公网服务器<br>besh beacon"]

    UR -- CLI --> RC
    UR -- Web --> BE
    AG -- CLI --> RC -- API --> BE
    AG -- MCP --> BE

    BE <-- "轮询取命令 <br> 回传屏幕 / 结果" --> W1["闲置算力<br>besh worker 工人ID"]
    BE <-- "轮询取命令 <br> 回传屏幕 / 结果" --> W2["闲置算力<br>besh worker 工人ID"]

    W1 -.->|"rclone 定时备份"| R2[("对象存储<br>Cloudflare R2")]
    W2 -.->|"rclone 定时备份"| R2

    classDef purple fill:#ede9fe,stroke:#7c3aed,color:#1e293b
    classDef blue fill:#dbeafe,stroke:#2563eb,color:#1e293b
    classDef green fill:#d1fae5,stroke:#059669,color:#1e293b
    classDef amber fill:#fef3c7,stroke:#d97706,color:#1e293b

    class RC,AG,UR purple
    class BE blue
    class W1,W2 green
    class R2 amber
```

## 四个角色

| 角色 | 运行位置 | 职责 |
|------|----------|------|
| 信标 | 有公网 IP 的服务器 | 中转命令、记录状态、提供 Web 界面与 MCP 接口 |
| 工人 | 任意闲置终端（无公网 IP） | 轮询信标领命令，在 tmux 窗口里执行，定时备份工作目录 |
| 遥控器 | 本地电脑 | 类似 tmux 的命令行，把 session 换成工人 ID，可同时操作多台 |
| 对象存储 | Cloudflare R2 | 备份工人工作目录（工人是临时的，随时会释放） |

## 安装

```bash
pip install besh
```

## 第一步：对象存储

1. 开通 [Cloudflare R2](https://developers.cloudflare.com/r2/)
2. 建一个叫 `besh` 的存储桶


## 第二步：云服务器

```bash
# 安装rclone
sudo -v ; curl https://rclone.org/install.sh | sudo bash
export RCLONE_CONFIG_CF_TYPE=s3
export RCLONE_CONFIG_CF_PROVIDER=Cloudflare
export RCLONE_CONFIG_CF_ACCESS_KEY_ID=替换成你的ACCESS_KEY
export RCLONE_CONFIG_CF_SECRET_ACCESS_KEY=替换成你的SECRET
export RCLONE_CONFIG_CF_ENDPOINT=https://替换成你的AccountID.r2.cloudflarestorage.com
export RCLONE_CONFIG_CF_REGION=auto
# 启动besh beacon
besh beacon --host 0.0.0.0 --port 12242 --secret xxx
```

## 第三步：闲置算力

```bash
# 安装rclone
sudo -v ; curl https://rclone.org/install.sh | sudo bash
export RCLONE_CONFIG_CF_TYPE=s3
export RCLONE_CONFIG_CF_PROVIDER=Cloudflare
export RCLONE_CONFIG_CF_ACCESS_KEY_ID=替换成你的ACCESS_KEY
export RCLONE_CONFIG_CF_SECRET_ACCESS_KEY=替换成你的SECRET
export RCLONE_CONFIG_CF_ENDPOINT=https://替换成你的AccountID.r2.cloudflarestorage.com
export RCLONE_CONFIG_CF_REGION=auto
# 安装tmux
apt install tmux
# 启动besh worker <工人名称> <信标URL>
besh worker phone-1 http://BEACON-URL?secret=xxx
```

## 第四步：本地电脑

设置环境变量：
```bash
export besh_url=http://BEACON-URL?secret=xxx
```

### 日常操作

```bash
# 看有哪些工人（ls / list-sessions / list-workers 三个名字等价）
besh ls

# 看某个工人身上有哪些窗口
besh list-windows -t phone-1

# 看窗口现在的屏幕（同 tmux capture-pane，-S 往回抓多少行）
besh capture-pane -t phone-1:main -p -S 50

# 跑一条命令，拿输出和退出码（最常用）
besh run -t phone-1 "uname -a"

# 往窗口里打字（窗口不存在会自动创建）
besh type -t phone-1:main "python train.py"

# 发按键：-l 表示当字面文本发，不发 Enter 就是只打字
besh send-keys -t phone-1:main "ls -l" Enter
besh send-keys -t phone-1:main -l 'echo "Hello $USER"'
besh send-keys -t phone-1:main C-c

# 窗口管理
besh new-window -t phone-1:gpu
besh kill-window -t phone-1:gpu
besh kill-worker -t phone-1        # 让工人退出，工作目录保留

# 状态与审计
besh info -t phone-1
besh history -t phone-1 -n 20
```

### 跑长任务

`besh run` 会一直等到命令结束，几分钟的活还行，几小时的活不合适。长任务走"先发射、后查询"：

```bash
# 先把它扔进窗口，不等
besh type -t phone-1:main "nohup python train.py > train.log 2>&1 &"

# 过一会儿看进度
besh run -t phone-1 "tail -n 20 train.log"

# 或者让命令自己跑完，再等窗口回到提示符（打印最终屏幕）
besh type -t phone-1:main "make -j4"
besh wait -t phone-1:main --timeout 1800
```

`besh wait` 还有另一种用法：`besh type` / `besh send-keys` 是异步的，它们返回的命令 ID（`--json` 里能拿到，或 `besh history` 查到）可以稍后用 `besh wait CMD_ID` 去等回执。

### 交互式程序

vim、less、top、REPL 这类会占住屏幕的程序，不要用 `besh run`（它会一直等不到哨兵）。用 `send-keys` 输入、用 `capture-pane` 看：

```bash
besh send-keys -t phone-1:main "vim notes.md" Enter
besh capture-pane -t phone-1:main -S 30
besh send-keys -t phone-1:main Escape ":q!" Enter
```

同一个窗口的命令自动排队串行；不同窗口互不影响，某个窗口在跑长任务的时候，别的窗口照样能收按键。

### 清空在途命令

工人掉线一会儿，命令就堆了几十条；或者某条命令卡在交互式程序里，后面的全堵着。这时不用逐条等它过期（默认 24 小时才标 `expired`），直接清空：

```bash
besh clear-pending -t phone-1     # 只清这个工人
besh clear-pending                # 清所有工人
besh cancel -t phone-1            # 同一个命令，短名字
```

"在途"指两种：还在排队的（`pending`），和已经投递到工人但没回执的（`sent`）。

- 已经执行完的历史**不受影响**
- 已经在工人上跑起来的命令**不会被杀**（tmux 里已经起来了），只是不再等它的回执，状态记为 `cancel`
- 工人迟到的回执只补输出，不改状态，所以清掉就是清掉了，不会过一会儿又变成 `done`

同一个能力有三个入口，按场合挑：

```bash
# 1. 命令行
besh clear-pending -t phone-1

# 2. HTTP / MCP 函数（worker 留空表示所有工人）
curl -X POST http://BEACON-URL/api \
  -H "Authorization: Bearer $besh_secret" -H "Content-Type: application/json" \
  -d '{"f":"clear_pending","worker":"phone-1"}'

# 3. 网页：右上角「清空在途」按钮，作用于当前选中的工人
```

返回 `cleared`（总条数）、`pending`（排队中）、`sent`（未回执）、`ids`（被清掉的命令 ID）。正在等结果的调用会被立刻叫醒，不会干等到超时：`besh run` 直接报"命令已被清空"，`besh wait CMD_ID` 立刻返回那条命令的状态 `cancel`。


## 接 AI Agent

**MCP**：

```bash
besh mcp                                  # 打印 MCP 客户端配置
besh mcp --write ~/.workbuddy/mcp.json    # 直接写进客户端配置（会合并，不覆盖别的服务）
```

**Skill**：

```bash
besh skill                                # 打印 SKILL.md
besh skill --install ~/.workbuddy/skills/  # 装成技能
```

## 命令一览

| 命令 | 说明 |
|------|------|
| `besh beacon` | 在当前目录启动信标（生成入口程序 + 网页 + .env） |
| `besh worker ID [URL]` | 以工人身份接入信标 |
| `besh ls` | 列出所有工人（= list-sessions = list-workers） |
| `besh list-windows -t ID` | 列出工人的窗口 |
| `besh capture-pane -t ID:WIN` | 看窗口内容（`-S N` 抓 N 行，`--cached` 只读缓存） |
| `besh send-keys -t ID:WIN …` | 发按键（`-l` 当字面文本） |
| `besh type -t ID:WIN TEXT` | 输入文本并回车（`-n` 不发回车） |
| `besh run -t ID:WIN CMD` | 执行命令并打印输出与退出码 |
| `besh new-window` / `kill-window` | 新建 / 关闭窗口 |
| `besh kill-worker -t ID` | 让工人退出（tmux 会话一并关闭） |
| `besh clear-pending [-t ID]` | 清空在途命令（别名 `cancel`） |
| `besh wait -t ID:WIN` | 等窗口回到提示符 |
| `besh wait CMD_ID` | 等某条异步命令的回执 |
| `besh history` / `info` | 命令历史 / 工人详情 |
| `besh files` / `download` / `upload` / `rm` | 管理对象存储里的文件 |
| `besh backup` / `restore` | 备份 / 恢复工作目录 |
| `besh mcp` / `besh skill` | 生成 MCP / 技能配置 |
| `besh version` | 版本 |

所有命令都支持全局 `-u URL`、`--secret`、`--json`。


## License

MIT © [cqian-cs](https://github.com/cqian-cs)
