# Beacon Shell (besh)

**把闲置算力变成 AI Agent 可远程操作的工人。**

闲置算力随处可见：手机 Termux、免费的云 IDE、云 Notebook……但它们大多没有公网 IP，没法通过 SSH 远程操作。

besh 用一个"信标 + 工人"的架构解决这个问题：只要闲置终端能访问外网，就能反向连接信标、领取命令、回传结果——你（或你的 AI Agent）则可以像操作 tmux 一样操作散落在各处的机器。

```mermaid
flowchart TB
    UR["人类"]
    AG["AI Agent"]
    RC["本地电脑<br>besh run -t 工人ID:窗口名 命令"]
    BE["公网服务器<br>besh serve"]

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

## 第一步：云服务器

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
besh beacon --host 0.0.0.0 --port 12242
```

启动后会打印连接信息，长这样：

```
  工人连接 : export besh_url=http://<HOST>:12242?secret=xxx
  浏览器   : http://<HOST>:12242/?secret=xxx
  MCP      : http://<HOST>:12242/mcp  (Authorization: Bearer xxx)
```

## 第二步：闲置算力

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
besh worker phone-1 http://<HOST>:12242?secret=xxx
```

### 第三步：本地电脑

```bash
besh -u http://BEACON-HOST:12242?secret=CHANGE_TO_YOUR_PASSWORD ls
```

`-u` 是一次性的。常用的话设成环境变量，或者写进当前目录的 `.env`：

```bash
export besh_url=http://BEACON-HOST:12242?secret=CHANGE_TO_YOUR_PASSWORD
```

## 日常操作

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
curl -X POST http://BEACON-HOST:12242/api \
  -H "Authorization: Bearer $besh_secret" -H "Content-Type: application/json" \
  -d '{"f":"clear_pending","worker":"phone-1"}'

# 3. 网页：右上角「清空在途」按钮，作用于当前选中的工人
```

返回 `cleared`（总条数）、`pending`（排队中）、`sent`（未回执）、`ids`（被清掉的命令 ID）。正在等结果的调用会被立刻叫醒，不会干等到超时：`besh run` 直接报"命令已被清空"，`besh wait CMD_ID` 立刻返回那条命令的状态 `cancel`。

## 对象存储（Cloudflare R2）

工人是临时的，随时可能被释放，所以工作目录要备份。信标带宽贵、网速慢，不适合干这个；[Cloudflare R2](https://developers.cloudflare.com/r2/) 免费 10GB、网速快，适合。

1. 开通 Cloudflare R2，建一个叫 `besh` 的存储桶
2. 在信标和工人机器上都装 rclone：

   ```bash
   sudo -v ; curl https://rclone.org/install.sh | sudo bash
   ```

3. 用环境变量配好访问 R2（rclone 会读这些）：

   ```bash
   export RCLONE_CONFIG_CF_TYPE=s3
   export RCLONE_CONFIG_CF_PROVIDER=Cloudflare
   export RCLONE_CONFIG_CF_ACCESS_KEY_ID=
   export RCLONE_CONFIG_CF_SECRET_ACCESS_KEY=
   export RCLONE_CONFIG_CF_ENDPOINT=
   export RCLONE_CONFIG_CF_REGION=auto
   ```

工作目录备份到 `cf:besh/YYYY-MM-DD/WORKER_ID/*`（日期按天分目录，历史版本自然保留）。配好之后：

```bash
besh backup  -t phone-1                      # 现在就备份，不等定时任务
besh files   -t phone-1 --date 2026-12-13    # 列出某天的备份文件
besh restore -t phone-1 --date 2026-12-13    # 把某天的备份恢复回工作目录
besh download -t phone-1 train.log -o ./train.log
besh upload  -t phone-1 ./data.csv data.csv
besh rm      -t phone-1 data.csv
```

下载优先走 R2 的预签名直链（浏览器直接连存储，不吃信标的带宽）。上传走 base64 通道，单个文件上限 16MB；再大就在工人上直接用 rclone。

## Web 界面

浏览器打开 `http://BEACON-HOST:12242?secret=xxx`，第一次要输一次密钥（存在 localStorage，之后不用再输）。左侧选工人，右侧是：

- 每个工人的实时状态：主机名、工作目录、窗口列表、在线/离线、排队条数
- WebShell：实时屏幕（带 ANSI 颜色）、输入框，加 `^C` / `^D` / `Tab` / `↑` / `↓` / `Esc` 按键助手
- 对象存储：按日期列文件、上传、下载、删除
- 右侧命令面板：最近 30 条命令与状态，正在跑的窗口在标签上带小黄点
- 顶部「备份」立刻备份当前工人，「清空在途」丢掉当前工人的在途命令（没选工人就清全部）

页面是启动时写进 `www/index.html` 的：升级 besh 之后，老部署要跑一次 `besh beacon --force-web` 才会换成新页面（不带参数时，它不会覆盖你已经改过的文件）。

## 接 AI Agent

两条路，任选：

**MCP**（信标内置，每个 `@sqless.api` 函数就是一个工具）：

```bash
besh mcp                                  # 打印 MCP 客户端配置
besh mcp --write ~/.workbuddy/mcp.json    # 直接写进客户端配置（会合并，不覆盖别的服务）
```

**CLI 技能**（把 besh 的用法教给 Agent）：

```bash
besh skill                                # 打印 SKILL.md
besh skill --install ~/.workbuddy/skills/  # 装成技能
```

Agent 常用的 MCP 工具名：`list_workers`、`list_windows`、`capture_pane`、`run`、`type_text`、`send_keys`、`new_window`、`kill_window`、`clear_pending`、`backup`、`storage_files`、`storage_link`。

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

所有命令都支持全局 `-u URL`、`--secret`、`--json`。地址和密钥的优先级：命令行参数 > 环境变量 > 当前目录 `.env`。

## 信标的内存上限

信标的全部状态都在内存里，**运行时不写任何数据文件**：没有数据库，没有 WAL，不落盘。工人重连会自动重新注册，命令重发即可，所以没有需要持久化的东西。

这也意味着内存必须设上限，否则跑久了会被刷屏和心跳撑爆。默认值按**机器可用内存**推导（容器里认 cgroup 限额）：机器大就多存，机器小就少存。探测不到时退回保守值。启动时会打印实际用的值：

```
  内存上限 : 可用 4.0GB → 命令 10814 条 / 屏幕 307.2MB
```

主要上限：

| 项 | 默认 | 说明 |
|----|------|------|
| 命令记录 | 按内存推导（探测失败时 1000 条） | 超出淘汰最老的已完成项 |
| 单条输出 | 64KB | 超过截断；10 分钟后的历史再裁到 2KB |
| 单工人在途命令 | 128 条 | 超过就拒绝新命令（返回"容量已满"，可以 `clear-pending`）|
| 投递租约 | 120 秒 | 投递后没回执就重排队（工人可能已重启）|
| 排队过期 | 24 小时 | 超时标 `expired` |
| 命令历史保留 | 24 小时 | |
| 工人表 | 200 个 | 超时下线的先淘汰 |
| 屏幕缓存 | 每窗口 60 行；全部工人合计按内存推导（探测失败时 8MB）| 工人下线即释放 |

单个上限可以用环境变量覆盖，写在 `.env` 里也行，键名是 `besh_<字段名>`：

```bash
besh_max_cmds=2000
besh_max_pending_per_worker=64
besh_total_pane_bytes=16777216
```

整机预算用 `besh_memory_bytes` 指定。字段全名见 `src/besh/store.py` 的 `Limits`。

可靠性上的取舍：

- **命令不丢（进程内）**：命令在内存队列里排队，投递后 120 秒没回执自动重排。工人按命令 ID 去重，最坏情况重复执行一次（at-least-once）。
- **信标重启会清空队列**：重启前没执行完的命令需要客户端重发。信标不落盘，换来的是磁盘永远不会被写满。
- **屏幕秒回**：工人只把内容变化的窗口推给信标缓存（压缩传输），`capture-pane` 不用等。空闲时不推，也就没有流量。
- **安全模型**：信标侧单一密钥认证。工人本身跑在容器 / 虚拟机里，besh 不再额外做隔离。


## License

MIT © [cqian-cs](https://github.com/cqian-cs)
