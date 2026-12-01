#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dshgw —— 把任意 OpenAI 兼容网关接进 dsh-go（DeepSeek Harness 手机版）。

dsh-go 的模型面板只认引擎里注册过的渠道。通过 patch 层
``$DSH_HOME/profiles/<profile>/cordis.patch.yml`` 里的 ``llm-pi-ai`` 插件，
就能把一个自定义网关（本地反代、公司内网、自建 one-api……）注册成渠道，
让它出现在「设置 › 模型 › 选择模型」里。

这个工具只做三件事，每件都能一条命令撤销：

  add     写一条 provider 路由 + 一个可用模型，可选设为新对话默认
  remove  把这条路由和它的凭据引用摘掉，其余内容逐字节不动
  status  打印当前接了哪些网关、默认模型指向谁

设计上的两个硬约束（都是生产中踩过的坑）：

1. **不做整份 YAML 重新序列化。** patch 文件里混着手调的模型表、注释和
   ``!!js`` 表达式，任何 round-trip 都会改坏它。这里只按行做定点编辑，
   没碰到的行原样输出。

2. **``reasoningEfforts.off`` 必须写 ``null``，不能写空字符串。**
   写 ``""`` 会让该模型校验失败；而一个路由上所有模型都失败时，
   引擎报的却是 ``compat "supportsReasoningEffort"`` 的错——因为路由上
   一个支持的模型都没有了。这个报错和真实原因隔了一层，非常难查。
   本工具生成配置时永远写 ``null``。

用法见 README.md 或 ``python3 dshgw.py --help``。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------

DEFAULT_PROFILE = "web"
PATCH_NAME = "cordis.patch.yml"
CREDS_NAME = ".credentials.yaml"

ENTRY_ID = "llm-pi-ai"
ENTRY_NAME = "@deepseek-ai/dsh-llm-pi-ai"
DEFAULT_ID = "agent-default-model"
DEFAULT_NAME = "@deepseek-ai/dsh-agent-default-model"

#: 顶层数组项（patch 文件就是 `- id: xxx` 的一串）
TOP_ITEM = re.compile(r"^- ")
#: `- id: foo`
ID_LINE = re.compile(r"^-\s+id:\s*(.+?)\s*$")

#: 这些注释会被写进新生成的路由，说明它由谁维护。
SENTINEL = "# managed by dsh-go-gateway (dshgw)"


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------

def _indent(line: str) -> int:
    """前导空格数。"""
    return len(line) - len(line.lstrip(" "))


def _eol(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def read_text(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8", "surrogateescape")
    except FileNotFoundError:
        return ""


def write_text(path: Path, text: str) -> None:
    """原子写入：临时文件 + fsync + rename，写一半崩掉不会留半个配置。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".dshgw-tmp")
    with open(tmp, "wb") as f:
        f.write(text.encode("utf-8", "surrogateescape"))
        f.flush()
        os.fsync(f.fileno())
    if path.exists():
        shutil.copymode(path, tmp)
    os.replace(tmp, path)


def die(msg: str, code: int = 1) -> "NoReturn":  # type: ignore[name-defined]
    sys.stderr.write("dshgw: %s\n" % msg)
    raise SystemExit(code)


# --------------------------------------------------------------------------
# patch 文件：按顶层 `- id:` 定位条目
# --------------------------------------------------------------------------

def split_entries(lines: list[str]) -> tuple[list[str], list[tuple[str, int, int]]]:
    """把文件拆成「前导注释」和「顶层条目」。

    返回 ``(preamble, [(entry_id, start, end), ...])``。``start`` 是
    ``- id: xxx`` 那一行，``end`` 是下一条目的起始（开区间）。
    没有 id 的条目 id 记为空串。
    """
    starts = [i for i, ln in enumerate(lines) if TOP_ITEM.match(ln)]
    if not starts:
        return lines, []
    preamble = lines[: starts[0]]
    spans = []
    for n, s in enumerate(starts):
        e = starts[n + 1] if n + 1 < len(starts) else len(lines)
        m = ID_LINE.match(lines[s])
        entry_id = m.group(1).strip().strip("'\"") if m else ""
        spans.append((entry_id, s, e))
    return preamble, spans


def find_entry(spans, entry_id: str):
    for entry_id_, s, e in spans:
        if entry_id_ == entry_id:
            return s, e
    return None


# --------------------------------------------------------------------------
# 路由块生成
# --------------------------------------------------------------------------

def model_block(model: dict) -> list[str]:
    """生成一个 ``- id: ...`` 模型条目（缩进 10 空格）。

    ``model`` 字段：id / name / context / reasoning(level 列表或 None)
    """
    ind = " " * 10
    body_ind = " " * 12
    out = [f"{ind}- id: {model['id']}"]
    if model.get("name") and model["name"] != model["id"]:
        out.append(f"{body_ind}name: {model['name']}")
    if model.get("context"):
        out.append(f"{body_ind}contextWindow: {int(model['context'])}")
    levels = model.get("reasoning")
    if levels:
        out.append(f"{body_ind}reasoningEfforts:")
        for level in levels:
            # off 档写 null：表示「不思考时干脆不发这个参数」。
            # 绝对不能写 ""，见文件头说明。
            wire = "null" if level == "off" else level
            out.append(" " * 14 + f"{level}: {wire}")
    else:
        out.append(f"{body_ind}reasoningEfforts: false")
    return out


def route_block(spec: dict) -> list[str]:
    """生成整条 provider 路由（缩进 6 空格，挂在 ``providers:`` 下）。"""
    ind = " " * 6
    body = " " * 8
    out = [f"{ind}{spec['route']}:"]
    if spec.get("display"):
        out.append(f"{body}displayName: {spec['display']}")
    out.append(f"{body}apiKeyEnv: {spec['key_env']}")
    out.append(f"{body}api: openai-completions")
    out.append(f"{body}baseURL: {spec['base_url']}")
    if any(m.get("reasoning") for m in spec["models"]):
        # 只有路由上真有模型吃 reasoning 时才声明这个 compat，
        # 否则引擎会因为「没有任何模型支持该协议」拒绝整条路由。
        out.append(f"{body}compat:")
        out.append(" " * 10 + "thinkingFormat: openai")
        out.append(" " * 10 + "supportsReasoningEffort: true")
    out.append(f"{body}models:")
    for m in spec["models"]:
        out.extend(model_block(m))
    return out


# --------------------------------------------------------------------------
# 在 llm-pi-ai 条目里增删路由
# --------------------------------------------------------------------------

PROVIDERS_LINE = re.compile(r"^(\s+)providers:\s*(.*)$")


def rewrite_providers(lines: list[str], span: tuple[int, int],
                      route: str, block: list[str] | None) -> list[str]:
    """在 ``llm-pi-ai`` 条目内把 ``route`` 换成 ``block``（None = 删除）。

    返回该条目重写后的行；条目里没有 ``providers:`` 时会补出来。
    """
    s, e = span
    chunk = lines[s:e]

    # 找 providers:（config 下，缩进通常 4）
    pidx = None
    for i, ln in enumerate(chunk):
        m = PROVIDERS_LINE.match(ln.rstrip("\r\n"))
        if m:
            pidx = i
            pind = len(m.group(1))
            break

    if pidx is None:
        # 没有 providers:，在 config: 之后补一层
        cidx = next((i for i, ln in enumerate(chunk)
                     if ln.strip() == "config:"), None)
        new = ["    providers:"]
        if cidx is None:
            new = ["  config:", "    providers:"]
            chunk = chunk[:1] + new + chunk[1:]
        else:
            chunk = chunk[: cidx + 1] + new + chunk[cidx + 1:]
        pidx = next(i for i, ln in enumerate(chunk) if PROVIDERS_LINE.match(ln.rstrip("\r\n")))
        pind = 4

    # providers 行的行内值：`{}` 要吃掉，其余（罕见）忽略
    nm = PROVIDERS_LINE.match(chunk[pidx].rstrip("\r\n"))
    indent = len(nm.group(1)) if nm else pind
    eol = "\r\n" if chunk[pidx].endswith("\r\n") else "\n"
    chunk[pidx] = " " * indent + "providers:" + eol

    # providers 区域 = 之后所有缩进 > indent 的行
    end = pidx + 1
    while end < len(chunk):
        ln = chunk[end]
        if ln.strip() and _indent(ln) <= indent:
            break
        end += 1
    region = chunk[pidx + 1:end]
    tail = chunk[end:]

    # 按缩进 indent+2 的 `route:` 切成块
    routes: list[tuple[str, list[str]]] = []
    cur = None
    for ln in region:
        if ln.strip() and _indent(ln) == indent + 2 and ln.rstrip().endswith(":"):
            if cur:
                routes.append(cur)
            cur = [ln.split(":")[0].strip(), [ln]]
        elif cur:
            cur[1].append(ln)
    if cur:
        routes.append(cur)

    routes = [(n, b) for n, b in routes if n != route]
    if block is not None:
        def _eolize(items):
            return [x if x.endswith(("\n", "\r")) else x + eol for x in items]
        routes.append((route, _eolize(block)))

    out = chunk[: pidx + 1]
    for _, b in routes:
        out.extend(b)
    out.extend(tail)
    return out


# --------------------------------------------------------------------------
# 默认模型
# --------------------------------------------------------------------------

def set_default(lines: list[str], span: tuple[int, int] | None,
                provider: str, model: str) -> tuple[list[str], bool]:
    """把 ``agent-default-model`` 的 provider/model 指过去。

    返回 ``(新行, 是否新建了条目)``。只动 ``config:`` 下缩进 4 的两行，
    不碰别处。
    """
    if span is None:
        block = [
            f"- id: {DEFAULT_ID}",
            f'  name: "{DEFAULT_NAME}"',
            "  config:",
            f"    provider: {provider}",
            f"    model: {model}",
        ]
        # 放在文件末尾（顶层）
        body = list(lines)
        while body and not body[-1].strip():
            body.pop()
        return body + block + [""], True

    s, e = span
    chunk = lines[s:e]
    eol = "\r\n" if any(ln.endswith("\r\n") for ln in chunk) else "\n"
    cidx = next((i for i, ln in enumerate(chunk) if ln.strip() == "config:"), None)
    if cidx is None:
        chunk = chunk[:1] + ["  config:"] + chunk[1:]
        cidx = 1

    # config 区域
    end = cidx + 1
    while end < len(chunk):
        ln = chunk[end]
        if ln.strip() and _indent(ln) <= 2:
            break
        end += 1

    def put(key: str, val: str) -> None:
        nonlocal chunk, cidx, end
        for i in range(cidx + 1, end):
            m = re.match(r"^(\s+)%s:\s*.*$" % re.escape(key), chunk[i].rstrip("\r\n"))
            if m:
                chunk[i] = " " * len(m.group(1)) + f"{key}: {val}" + eol
                return
        chunk.insert(end, "    " + f"{key}: {val}" + eol)
        end += 1

    put("provider", provider)
    put("model", model)
    return lines[:s] + chunk + lines[e:], False


# --------------------------------------------------------------------------
# 凭据（.credentials.yaml 的 refs 段）
# --------------------------------------------------------------------------

def creds_get(text: str, ref: str) -> str | None:
    in_refs = False
    for ln in text.splitlines():
        if ln.strip() == "refs:" and _indent(ln) == 0:
            in_refs = True
            continue
        if in_refs and ln.strip() and _indent(ln) == 0 and ln.strip() != "refs:":
            in_refs = False
        m = re.match(r"^\s+%s:\s*(.*)$" % re.escape(ref), ln)
        if m and in_refs:
            return m.group(1).strip()
    return None


def creds_set(text: str, ref: str, value: str) -> str:
    """把 ``ref`` 写进 ``refs:`` 段。

    新版 dsh 只从 ``refs:`` 读凭据引用；写成顶层扁平键会被静默忽略，
    然后请求以 ``MISSING_CREDENTIAL`` 失败。老版扁平的写法这里也顺手升级。
    """
    nl = _eol(text) if text else "\n"
    if not text.strip():
        text = "version: 1" + nl
    lines = text.splitlines()

    # 老式扁平写法：顶层 `REF: value` → 挪进 refs
    flat = [i for i, ln in enumerate(lines)
            if re.match(r"^%s:\s*" % re.escape(ref), ln)]
    if flat:
        for i in reversed(flat):
            del lines[i]

    if not any(ln.strip() == "version:" for ln in lines):
        lines.insert(0, "version: 1")

    ridx = next((i for i, ln in enumerate(lines)
                 if ln.strip() == "refs:" and _indent(ln) == 0), None)
    entry = "  %s: %s" % (ref, value)

    if ridx is None:
        while lines and not lines[-1].strip():
            lines.pop()
        lines.extend(["refs:", entry])
        return nl.join(lines) + nl

    # refs 段内已有同名键就替换
    end = ridx + 1
    while end < len(lines):
        ln = lines[end]
        if ln.strip() and _indent(ln) == 0:
            break
        if re.match(r"^\s+%s:\s*" % re.escape(ref), ln):
            lines[end] = entry
            return nl.join(lines) + nl
        end += 1
    lines.insert(end, entry)
    return nl.join(lines) + nl


def creds_drop(text: str, ref: str) -> str:
    nl = _eol(text) if text else "\n"
    out = []
    in_refs = False
    for ln in text.splitlines():
        if ln.strip() == "refs:" and _indent(ln) == 0:
            in_refs = True
        elif in_refs and ln.strip() and _indent(ln) == 0:
            in_refs = False
        if in_refs and re.match(r"^\s+%s:\s*" % re.escape(ref), ln):
            continue
        if re.match(r"^%s:\s*" % re.escape(ref), ln):
            continue
        out.append(ln)
    return nl.join(out) + nl if out else ""


# --------------------------------------------------------------------------
# 环境定位
# --------------------------------------------------------------------------

def dsh_home() -> Path:
    env = os.environ.get("DSH_HOME")
    return Path(env) if env else Path.home() / ".dsh"


def pick_profile(home: Path, want: str | None) -> str:
    """挑 profile：显式 > 环境变量 > 只有一个就用它 > 按 patch 修改时间猜。"""
    root = home / "profiles"
    if not want:
        want = os.environ.get("DSH_PROFILE") or None
    names = sorted(p.name for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    if not names:
        return want or DEFAULT_PROFILE
    if want:
        if want not in names:
            die("profile %r 不存在；可选：%s" % (want, ", ".join(names)))
        return want
    if len(names) == 1:
        return names[0]
    def mtime(n: str) -> float:
        try:
            return (root / n / PATCH_NAME).stat().st_mtime
        except OSError:
            return 0.0
    ranked = sorted(names, key=mtime, reverse=True)
    sys.stderr.write("dshgw: 有多个 profile（%s），按 patch 修改时间选了 %s；"
                     "可用 --profile 指定\n" % (", ".join(names), ranked[0]))
    return ranked[0]


def paths_for(home: Path, profile: str) -> tuple[Path, Path]:
    pd = home / "profiles" / profile
    return pd / PATCH_NAME, home / CREDS_NAME


# --------------------------------------------------------------------------
# 模型参数解析
# --------------------------------------------------------------------------

LEVELS_FULL = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
LEVELS_BASIC = ["off", "low", "medium", "high"]


def parse_model_arg(raw: str, default_ctx: int, reasoning: str) -> dict:
    """解析 ``ID[=Display][@CONTEXT]``。"""
    s = raw
    ctx = default_ctx
    m = re.search(r"@(\d+)$", s)
    if m:
        ctx = int(m.group(1))
        s = s[: m.start()]
    display = None
    if "=" in s:
        s, display = s.split("=", 1)
    mid = s.strip()
    if not mid:
        die("--model 里的模型 id 为空：%r" % raw)
    if reasoning == "none":
        levels = None
    elif reasoning == "full":
        levels = LEVELS_FULL
    else:
        levels = LEVELS_BASIC
    return {"id": mid, "name": display or mid, "context": ctx, "reasoning": levels}


# --------------------------------------------------------------------------
# 命令
# --------------------------------------------------------------------------

def cmd_add(a) -> int:
    home = dsh_home()
    profile = pick_profile(home, a.profile)
    patch_path, creds_path = paths_for(home, profile)

    if not a.route.isidentifier() and not re.match(r"^[a-z0-9][a-z0-9-]*$", a.route):
        die("route 名只能用小写字母/数字/连字符：%r" % a.route)
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", a.key_env):
        die("--key-env 必须是合法的环境变量名（字母/数字/下划线）：%r" % a.key_env)

    models = [parse_model_arg(m, a.context, a.reasoning) for m in a.model]
    if not models:
        die("至少给一个 --model")

    spec = {
        "route": a.route,
        "display": a.display or a.route,
        "key_env": a.key_env,
        "base_url": a.base_url.rstrip("/"),
        "models": models,
    }

    # ---- patch 文件 ----
    text = read_text(patch_path)
    nl = _eol(text)
    lines = text.splitlines(keepends=True)
    if not lines:
        lines = []
    preamble, spans = split_entries(lines)

    if not text.strip():
        preamble = [
            "# Your patch layer for this dsh profile, applied after every bundle layer:",
            "# a top-level YAML array of loader patch entries (id-targeted config",
            "# overrides, disables, and insert lists; `!!js` expressions allowed).",
        ]

    route_lines = route_block(spec)
    span = find_entry(spans, ENTRY_ID)

    if span is None:
        # 没有 llm-pi-ai 条目 → 在最前面建一个完整脚手架
        new_entry = [
            f"- id: {ENTRY_ID}",
            f'  name: "{ENTRY_NAME}"',
            "  config:",
            "    providers:",
        ] + route_lines
        body = preamble + new_entry
        for _, s, e in spans:
            body.extend(lines[s:e])
        lines = body
    else:
        s, e = span
        rewritten = rewrite_providers(lines, (s, e), a.route, route_lines)
        lines = lines[:s] + rewritten + lines[e:]

    # ---- 默认模型 ----
    if a.default:
        _, spans = split_entries(lines)
        dspan = find_entry(spans, DEFAULT_ID)
        lines, created = set_default(lines, dspan, a.route, models[0]["id"])
        if created:
            sys.stderr.write("dshgw: 新建了 %s 条目（原本不存在）\n" % DEFAULT_ID)

    # 统一补行尾：新建条目/脚手架时拼进来的是裸文本，这里一次性补齐，
    # 避免出现「整份配置挤成一行」的坏文件。
    lines = [ln if ln.endswith(("\n", "\r")) else ln + nl for ln in lines]
    out = "".join(lines)
    if not out.endswith(("\n", "\r")):
        out += nl

    # ---- 凭据 ----
    creds_text = read_text(creds_path)
    creds_out = creds_text
    stored = False
    if a.key:
        creds_out = creds_set(creds_text, a.key_env, a.key)
        stored = True

    if a.dry_run:
        sys.stdout.write("=== %s ===\n" % patch_path)
        sys.stdout.write(out)
        if stored:
            sys.stdout.write("=== %s ===\n" % creds_path)
            sys.stdout.write(creds_out)
        return 0

    write_text(patch_path, out)
    if stored:
        write_text(creds_path, creds_out)
        try:
            os.chmod(creds_path, 0o600)
        except OSError:
            pass

    print("已接入：%s → %s" % (a.route, spec["base_url"]))
    print("  模型 %d 个：%s" % (len(models), ", ".join(m["id"] for m in models)))
    if a.default:
        print("  新对话默认：%s / %s" % (a.route, models[0]["id"]))
    if stored:
        print("  凭据已写入 %s 的 refs.%s" % (creds_path, a.key_env))
    else:
        print("  凭据引用 %s（未写入值，请自行保证该变量在引擎环境里可见）" % a.key_env)
    print("\n改的是 %s（profile=%s）" % (patch_path, profile))
    print("若模型面板没刷新，重开「选择模型」，或重启 dsh 引擎。")
    return 0


def cmd_remove(a) -> int:
    home = dsh_home()
    profile = pick_profile(home, a.profile)
    patch_path, creds_path = paths_for(home, profile)

    text = read_text(patch_path)
    if not text.strip():
        die("没有 %s" % patch_path)
    lines = text.splitlines(keepends=True)
    _, spans = split_entries(lines)
    span = find_entry(spans, ENTRY_ID)
    if span is None:
        die("这个 profile 里没有 %s 条目" % ENTRY_ID)

    s, e = span
    chunk = lines[s:e]
    # 找到该路由是否存在
    if a.route not in "".join(chunk):
        die("没有名为 %r 的路由" % a.route)

    rewritten = rewrite_providers(lines, (s, e), a.route, None)
    lines = lines[:s] + rewritten + lines[e:]

    # 如果 providers 空了，把整个 llm-pi-ai 条目也删掉
    _, spans = split_entries(lines)
    span = find_entry(spans, ENTRY_ID)
    if span is not None:
        s, e = span
        if not any("providers:" in ln or _indent(ln) > 4
                   for ln in lines[s + 1:e] if ln.strip()):
            pass  # 保守起见不删条目，留个空壳无害

    out = "".join(lines)
    if not a.dry_run:
        write_text(patch_path, out)
    sys.stdout.write(out if a.dry_run else "已移除路由 %r\n" % a.route)

    creds_text = read_text(creds_path)
    if creds_get(creds_text, a.key_env) is not None:
        dropped = creds_drop(creds_text, a.key_env)
        if not a.dry_run:
            write_text(creds_path, dropped)
        print("已移除凭据引用 %s" % a.key_env)
    return 0


def cmd_status(a) -> int:
    home = dsh_home()
    profile = pick_profile(home, a.profile)
    patch_path, creds_path = paths_for(home, profile)
    print("DSH_HOME : %s" % home)
    print("profile  : %s" % profile)
    print("patch    : %s%s" % (patch_path, "" if patch_path.exists() else "  (不存在)"))
    print("creds    : %s%s" % (creds_path, "" if creds_path.exists() else "  (不存在)"))

    text = read_text(patch_path)
    if not text.strip():
        print("\n(还没有任何 patch 配置)")
        return 0

    lines = text.splitlines(keepends=True)
    _, spans = split_entries(lines)

    span = find_entry(spans, ENTRY_ID)
    routes = []
    if span is not None:
        s, e = span
        chunk = lines[s:e]
        pind = None
        for ln in chunk:
            m = PROVIDERS_LINE.match(ln.rstrip("\r\n"))
            if m:
                pind = len(m.group(1))
                break
        if pind is not None:
            for ln in chunk:
                if ln.strip() and _indent(ln) == pind + 2 and ln.rstrip().endswith(":"):
                    routes.append(ln.strip().rstrip(":"))

    print("\n网关路由 (%d)：" % len(routes))
    for r in routes:
        print("  - %s" % r)

    span = find_entry(spans, DEFAULT_ID)
    prov = mod = None
    if span is not None:
        s, e = span
        for ln in lines[s:e]:
            m = re.match(r"^\s+provider:\s*(.+)$", ln.strip() and ln.rstrip("\r\n"))
            if m and _indent(ln) == 4:
                prov = m.group(1).strip()
            m = re.match(r"^model:\s*(.+)$", ln.strip())
            if m and _indent(ln) == 4:
                mod = m.group(1).strip()
    print("\n新对话默认：%s / %s" % (prov or "(未设置)", mod or "(未设置)"))

    creds_text = read_text(creds_path)
    print("\n凭据引用：")
    found = False
    in_refs = False
    for ln in creds_text.splitlines():
        if ln.strip() == "refs:" and _indent(ln) == 0:
            in_refs = True
            continue
        if in_refs and ln.strip() and _indent(ln) == 0:
            in_refs = False
        if in_refs and ln.strip():
            name, _, val = ln.strip().partition(":")
            tail = val.strip()
            masked = (tail[:6] + "…" + tail[-4:]) if len(tail) > 12 else "****"
            print("  %s = %s" % (name, masked))
            found = True
    if not found:
        print("  (无)")
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="dshgw",
        description="把 OpenAI 兼容网关接进 dsh-go 的模型面板",
        epilog="例：python3 dshgw.py add --route mygw "
               "--base-url http://127.0.0.1:8088/v1 "
               "--key-env MYGW_API_KEY --key sk-xxx "
               "--model gpt-4o-mini --default",
    )
    ap.add_argument("--profile", help="dsh profile 名，默认按 DSH_PROFILE 或自动判断")
    sub = ap.add_subparsers(dest="cmd", required=True)

    ad = sub.add_parser("add", help="接入或更新一个网关")
    ad.add_argument("--route", required=True, help="路由名（小写字母/数字/连字符）")
    ad.add_argument("--display", help="在选择面板里显示的名字，默认同 route")
    ad.add_argument("--base-url", required=True, help="OpenAI 兼容基址，如 http://127.0.0.1:8088/v1")
    ad.add_argument("--key-env", required=True, help="凭据引用名（环境变量名风格），如 MYGW_API_KEY")
    ad.add_argument("--key", help="凭据值；给了就写进 .credentials.yaml 的 refs 段")
    ad.add_argument("--model", action="append", required=True,
                    help="模型 ID，可写成 ID=显示名@上下文，可重复")
    ad.add_argument("--context", type=int, default=200000, help="默认上下文长度（token）")
    ad.add_argument("--reasoning", choices=["full", "basic", "none"], default="basic",
                    help="思考档位：full=7 档，basic=off/low/medium/high，none=不支持")
    ad.add_argument("--default", action="store_true", help="同时设为新对话默认模型")
    ad.add_argument("--dry-run", action="store_true", help="只打印结果，不写文件")
    ad.set_defaults(func=cmd_add)

    rm = sub.add_parser("remove", help="移除一个路由")
    rm.add_argument("--route", required=True)
    rm.add_argument("--key-env", default="", help="顺带移除该凭据引用")
    rm.add_argument("--dry-run", action="store_true")
    rm.set_defaults(func=cmd_remove)

    st = sub.add_parser("status", help="看看现在接了哪些")
    st.set_defaults(func=cmd_status)
    return ap


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    return a.func(a)


if __name__ == "__main__":
    raise SystemExit(main())
