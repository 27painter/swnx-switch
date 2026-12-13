# swnx-switch · DSH 插件包

把 `swnx-switch` 注册成一个 MCP 服务器，让 DSH / Codex / Claude Desktop 这类客户端直接拿到
8 个工具（`swnx_probe` / `swnx_read_part` / `swnx_convert_part` / `swnx_convert_start` /
`swnx_job_status` / `swnx_compare_parts` / `swnx_part_brief` / `swnx_list_routes`），不用每次让 AI 手写脚本。

## 这个包是什么

只有 Node 侧的三件事：找到 Python 包、检查包版本是否一致、注册一行 MCP，以及给
`bin/swnx-switch.mjs` 的 `doctor` / `where` / `mcp` / 透传 CLI 子命令使用。真正的读件、
转换、校验都在 Python 包 `src/swnx_switch/` 里，所以插件升级不用重装 Python 依赖，Python 改完重启客户端即可。

## 安装（DSH）

1. 确认 Python 3.10+ 在 PATH（或者设 `SWNX_PYTHON` 指向解释器）。
2. 把本目录链接进 profile 依赖，例如编辑
   `~/.dsh/profiles/<profile>/package.json`：

   ```json
   {
     "dependencies": {
       "swnx-switch": "link:<path-to-swnx-switch>/plugin"
     },
     "dsh": {
       "profile": {
         "bundles": ["...", "swnx-switch"]
       }
     }
   }
   ```

3. 在该 profile 目录执行 `pnpm install`，然后重启 DSH。
4. 验证：`node "<path-to-swnx-switch>/plugin/bin/swnx-switch.mjs" doctor`。

### 链接安装时的一个 Node 解析坑

插件用 `link:` 安装时，dsh 通过真实路径加载它（`<path-to-swnx-switch>/plugin`），
Node 会从这个目录向上找 `node_modules`：宿主自己的 `@deepseek-ai/dsh-mcp-client`
**裸 import 找不到**；而如果本目录里恰好放着一份旧副本，裸 import 反而会命中它。
两种情况都会在 dsh 0.3 下出错（第二个 mcp-client 实例会再注册一套 `tools`）。

`lib/mcp-client.mjs` 因此不再"先裸 import"：

1. `DSH_MCP_CLIENT_PATH`（显式指定，测试与 CI 用）；
2. `DSH_INSTALL_DIR` 解出来的宿主副本（打包桌面版在 `app.asar` 内，例如
   `<install>\dsh\node_modules\@deepseek-ai\dsh-mcp-client`）；
3. profile 的 `node_modules`、`process.argv[1]` / `process.execPath` 锚点、全局 npm/pnpm 安装目录；
4. 最后才试裸 import，而且**只有版本 `>= 0.3.0-rc.1` 才接受**。

都拿不到就抛一个列出每条尝试路径的错误。因此本插件同时支持"link 安装"和"拷进 profile 的
`node_modules`"，插件目录里不需要放 `node_modules`。

插件在加载时会做三件事，任一不满足就**抛错**而不是静默注册（若 `plugin/package.json`
与 Python 包版本号不一致也会打印 warning）：找到含
`src/swnx_switch/ai/mcp_server.py` 的项目目录、找到 Python、能调起工具服务。

项目位置解析顺序：`SWNX_SWITCH_HOME` → 相对本包的 `..` / `../..`。

## 安装（非 DSH 的任意 MCP 客户端）

不需要本插件包，直接用仓库根的 Python 包：

```jsonc
{
  "mcpServers": {
    "swnx-switch": {
      "command": "python",
      "args": ["-m", "swnx_switch.ai.mcp_server"],
      "env": {
        "PYTHONPATH": "<path-to-swnx-switch>/src",
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

## 环境变量

| 变量 | 作用 |
|---|---|
| `SWNX_SWITCH_HOME` | 项目根目录（含 `src/swnx_switch`） |
| `SWNX_PYTHON` | Python 解释器路径（默认在 PATH 里找 `python` / `py -3`） |
| `SWNX_ENABLE_MCP=0` | 加载插件但不注册工具 |
| `SWNX_WORKDIR` / `SWNX_OUTDIR` | 运行目录 / 输出目录（默认项目下 `work` / `out`，非源码检出环境回退到 `%LOCALAPPDATA%\swnx-switch`） |
| `SWNX_LOCKDIR` | 跨进程锁目录（默认 `%LOCALAPPDATA%\swnx-switch\locks`） |
| `SWNX_TIMEOUT` | 单个 CAD 任务超时秒数（默认 900） |

## 注意

* Windows only：SolidWorks 走 COM，NX 走批处理 `run_journal.exe`。
* 转换是长任务：SolidWorks ↔ NX 一次通常 1–5 分钟，`toolCallTimeoutMs` 已设为 30 分钟。
* 同一时刻只允许一个 NX 任务和一个 SolidWorks 任务（`src/swnx_switch/lock.py` 做了跨进程锁）。
