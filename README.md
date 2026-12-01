# dsh-go-gateway

把任意 **OpenAI 兼容网关**接进 [dsh-go](https://github.com/)（DeepSeek Harness 手机版）的模型面板，并让本地服务跟引擎同生共死。

> 本项目仓库：<https://github.com/l4ylowmay/dsh-go-marvis>

手机上没有 systemd，proot 里的进程会随引擎退出而消失。这个项目解决两件小事：

1. **接入**：把本地反代 / 公司内网 / 自建 one-api 注册成 dsh-go 的一个渠道，让它出现在「设置 › 模型 › 选择模型」里。
2. **生命周期**：让这个服务跟着 dsh 引擎一起起、一起停，不用每次手动拉。

只用 Python 3 标准库和 POSIX sh，没有第三方依赖。

---

## 为什么需要它

dsh-go 的模型面板不是读某个 JSON 配置，而是读引擎里已经注册的 **provider 路由**。
这些路由来自 patch 层：

```
$DSH_HOME/profiles/<profile>/cordis.patch.yml
```

`llm-pi-ai` 插件在这个文件里声明 `providers`，每条 provider 就是面板上的一个渠道。
手动改这个文件有三个坑，这个工具替你绕过去：

| 坑 | 后果 | 本项目的做法 |
|---|---|---|
| `reasoningEfforts.off` 写成 `""` | **整条路由的所有模型失效**，但报错却指向 `compat.supportsReasoningEffort`，极难排查 | 永远写 `null` |
| 路由上没有推理模型却声明了 `compat.supportsReasoningEffort` | 引擎拒绝整条路由 | 只有真的存在推理模型时才写 `compat` |
| 凭据写成 `.credentials.yaml` 顶层扁平键 | 被**静默忽略**，请求以 `MISSING_CREDENTIAL` 失败 | 写进 `refs:` 段（并自动迁移老式扁平键） |

除此之外，工具**绝不做整份 YAML 重新序列化**——patch 文件里常混着手调的模型表、中文注释和 `!!js` 表达式，任何 round-trip 都会改坏它。它只按行做定点编辑，没碰到的行逐字节原样输出。

---

## 快速开始

```sh
# 1) 接入一个本地网关（假设它在 127.0.0.1:8088 提供 OpenAI 兼容接口）
python3 dshgw.py add \
    --route mygw \
    --display "我的网关" \
    --base-url http://127.0.0.1:8088/v1 \
    --key-env MYGW_API_KEY \
    --key sk-xxxxxxxx \
    --model gpt-4o-mini \
    --model "big=大模型@128000" \
    --default

# 2) 看看接了什么
python3 dshgw.py status

# 3) 不想要了就摘掉（其余配置逐字节不动）
python3 dshgw.py remove --route mygw --key-env MYGW_API_KEY
```

然后打开 dsh-go 的「设置 › 模型 › 选择模型」，新渠道就在里面。面板没刷新就重开一次，或重启引擎。

> 改的是 `$DSH_HOME/profiles/<profile>/cordis.patch.yml`。
> 工具会打印它实际改了哪个 profile——一台机器上有多份 profile 时这点很重要。

### 参数

| 参数 | 说明 |
|---|---|
| `--route` | 路由名，面板内部用它区分渠道。小写字母 / 数字 / 连字符 |
| `--display` | 面板上显示的名字，默认同 `route` |
| `--base-url` | OpenAI 兼容基址，**结尾要带 `/v1`**（各家写法不同，以服务方文档为准） |
| `--key-env` | 凭据引用名，字母数字下划线，如 `MYGW_API_KEY` |
| `--key` | 凭据值。给了就写进 `.credentials.yaml` 的 `refs:` 段（文件权限 600） |
| `--model` | 可重复。写法 `ID`、`ID=显示名`、`ID@上下文长度`，三者可组合 |
| `--context` | 没在 `--model` 里写上下文时的默认值，默认 200000 |
| `--reasoning` | `full`（7 档）/ `basic`（off/low/medium/high）/ `none`，默认 `basic` |
| `--default` | 同时设为新对话默认模型 |
| `--dry-run` | 只打印结果，不写文件 |
| `--profile` | 指定 profile；省略时按 `DSH_PROFILE` 或自动判断 |

---

## 生命周期绑定

让一个后台服务和 dsh 引擎同生共死：

```sh
sh engine-lifecycle.sh install \
    --start 'sh /root/myproxy/run.sh start' \
    --stop  'sh /root/myproxy/run.sh stop' \
    --match 'serve.py'
```

它做两件事：

1. 在 dsh 启动入口（默认 `/usr/local/bin/dsh`）前面插一层 wrapper：
   引擎带 `web` 子命令启动时，顺手把守护拉起来。
2. 守护每 `--interval` 秒（默认 15）确认引擎还活着：

   - 引擎在、服务在 → 什么都不做，睡觉
   - 引擎在、服务没了 → 拉起
   - 引擎消失连续 4 次（约 1 分钟）→ 停掉服务，守护自己退出

最后一条是重点：**不会留下一个孤儿服务空转耗电**。

```sh
sh engine-lifecycle.sh status      # 守护/服务/引擎 各自状态
sh engine-lifecycle.sh stop        # 只停守护
sh engine-lifecycle.sh uninstall   # 还原 dsh 入口（逐字节）
```

原入口备份为 `<path>.dshgw-orig`，`uninstall` 覆盖回去。

### 耗电

空闲时就是每 15 秒扫一次 `/proc` 找引擎进程，几毫秒的事。真正的耗电只有服务本身在你用的时候产生的开销。

想要更省就把间隔调大：`--interval 60`。代价是服务挂掉后最长要 60 秒才被发现。

---

## 它是怎么工作的

```
dsh web 启动
   │
   ├─ wrapper（engine-lifecycle.sh 装的）──→ 拉起 supervisor
   │                                            │
   │                                            ├─ 每 15s：引擎在吗？
   │                                            └─ 引擎在 → 服务在吗？不在就拉起
   │
   └─ exec 原始 dsh 入口

引擎退出 → supervisor 连续 4 次发现引擎不在
        → 停掉服务 → 自己退出
```

配置写入侧：

```
dshgw.py add
   ├─ cordis.patch.yml        ← 追加/替换 `- id: llm-pi-ai` 下的一条 provider
   └─ .credentials.yaml       ← 把 key 写进 `refs:` 段
```

---

## 测试

```sh
python3 -m unittest discover -s tests -v
```

测试全部在临时目录里跑，不碰真实 `$DSH_HOME`。覆盖了空 profile、多路由、重复执行幂等、
`off: null` 约束、`compat` 按需生成、凭据迁移、以及 `remove` 不误伤其它条目。

---

## 兼容性

- Python 3.8+，只用标准库
- POSIX `sh`（dash / busybox ash / bash 都可以）
- 在 **dsh-go 1.4.0 / DSH 0.2.2-rc.1（Android arm64 proot）** 上验证通过
- 桌面版 DSH 用的是同一套 patch 机制，理论上通用；但入口路径和 profile 布局可能不同，
  用 `--profile` 和 `--shim` 指定

---

## 已知限制

- **只支持 OpenAI Chat Completions 协议**（`api: openai-completions`）。
  要走 Anthropic 或 Responses 协议得自己改 `route_block()`。
- `--base-url` 不会替你补 `/v1`，也不做连通性测试。写错了要等第一次对话才知道。
- 不会自动发现模型列表——`--model` 必须自己填。
- `remove` 只摘路由和凭据，**不会**把新对话默认模型改回原样（它不知道原样是什么）。

---

## 换设备迁移（核心用法）

这套东西的主要用途：**在新手机上装好 dsh-go 和你的网关，跑一条命令，把整套接线复刻过去。**

```sh
sh bootstrap.sh --proxy-dir /path/to/your-gateway
```

`bootstrap.sh` 按顺序做四件事：

1. **写入本机设备标识**（`--fingerprint` / `--fingerprint-cmd`，或沿用配置里已有的）
2. **启动反代**，等 `/health` 通过
3. **生成接入 key、登记进反代库、写进 dsh-go 的 patch 层**（调 `dshgw.py add`）
4. **绑生命周期**（调 `engine-lifecycle.sh install`），让反代跟着引擎起停

> `bootstrap.sh` 中「登记 key / 取模型列表 / 加号授权」这几步依赖反代本体的目录结构
> （`config.json`、`data/*.db`、`models.json`、`tools/admin.py`）。如果你的网关布局不同，
> 照着脚本里对应的几段改成你自己的即可；前三步（`dshgw.py` / `engine-lifecycle.sh`）
> 是通用的，不需要改。

### 哪些能搬，哪些必须在现场生成

| 项目 | 来源 | 能否从旧设备拷贝 |
|---|---|---|
| 本仓库的接线与生命周期脚本 | 本仓库 | ✅ 直接拷 |
| 你的网关本体代码 | 你的网关项目 | ✅ 直接拷 |
| 设备标识（若网关需要） | 你的网关自己在设备上算/取 | ❌ **必须用新机的**，拷旧机的会被上游视为异常 |
| 账号登录态 | 浏览器授权链接换取 | ❌ 每台设备重新授权一次 |

所以迁移包里**没有任何设备相关的东西**。标识和登录都在新机现场生成，脚本把能自动的都自动了，只留授权那一步给你点。

### 新设备上的完整流程

```sh
# 0. 先把你的网关本体和本仓库拷到新机
#    your-gateway/    → /path/to/your-gateway
#    dsh-go-gateway/ → /path/to/dsh-go-gateway

# 1. 装好 dsh-go，以及你的本地网关所需的一切
#    （设备标识若需要现场取，就用 --fingerprint-cmd 把取法传给脚本）

# 2. 一键复刻
cd /path/to/dsh-go-gateway
sh bootstrap.sh --proxy-dir /path/to/your-gateway \
    --fingerprint-cmd '你的取标识命令'      # 可省略

# 3. 脚本会打印授权相关命令。按提示在浏览器里完成登录授权，
#    再把拿到的凭据贴回去（具体命令你的网关文档里会有）

# 4. 打开 dsh-go「设置 › 模型 › 选择模型」，应看到你配置的渠道名
```

> 如果新机还没有账号，也可以先 `--skip-account` 把线接好，之后再按你的网关文档
> 完成登录——模型面板不依赖账号，只是发消息时才需要。

---

## 许可

MIT，见 [LICENSE](LICENSE)。
