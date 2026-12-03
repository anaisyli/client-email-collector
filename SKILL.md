---
name: client-email-collector
description: 只读地从客户邮箱取出正文和附件，交给 prepare-seo-knowledge-materials 初筛。按邮箱地址识别服务商（diagnose），给出官方文档核对过的授权码操作卡和客户/IT 话术；本机保存账号并只读测试（config）；列清单、确认后落盘正文和附件（search）；离线导入 .eml/.mbox 导出文件（import-local）；多个邮箱合并成一份 mail-manifest.json（merge-manifests）。一个邮箱和多个邮箱走同一套流程。触发词：客户邮箱、要授权码、三方客户端安全密码、邮箱连不上、取邮件、下载附件、导出邮箱资料、多个邮箱一起取、Foxmail/Outlook 导出、清空客户授权码。
---

# client-email-collector

用户一般只会发两类请求：**连接邮箱**和**取料**。一个邮箱和多个邮箱走同一套流程，只是逐个邮箱重复。

脚本：`scripts/email_collector.py`（只用 Python 标准库）。操作卡：[references/provider-cards.md](references/provider-cards.md)。导出兜底：[references/client-export-fallback.md](references/client-export-fallback.md)。

---

## 硬约束

1. **只读**：脚本只用 `SELECT ... readonly` 和 `BODY.PEEK[...]` / `BODYSTRUCTURE`，没有删信、移动、标记已读、发信功能。**绝不要在客户或同事电脑上临时修改本技能脚本**，也不要私自切到外部邮箱 MCP 替代取料（遇到大邮箱限频时按下方分片/冷却/导出兜底规矩处理）。
2. **零命令行门槛保存授权码**：**绝不要让非技术用户自己开 PowerShell 或终端敲 `cd`/`python` 命令**。
   - **默认方式**：让用户拿到授权码后**直接在对话里发给你**，你用 `--password-stdin` 写入 `.local/accounts.json`（绝不把密码写进命令行参数 `--password`），并立即跑 `config test`；取料全部完成后用 `config clear-all --yes` 清空本机文件，并提醒客户去网页端删掉这条临时授权码。
   - **如果用户/客户介意把授权码发进聊天框**：直接由你在后台运行 `config add ... --gui` 弹出本机图形密码输入框，让用户在弹窗里粘贴点「确定」（依然不用敲任何命令）。
   - 绝不读取或打印 `.local/accounts.json`。
3. **先列清单，用户确认后再落盘**。列清单用 `--list-attachments`（只读 BODYSTRUCTURE，不下载内容）；它和 `--save-*`、`--resume` 互斥。
4. **退出码**：`0` 才算完成；`2` 是参数错误或被拒绝；`3` 是有邮件没取到或被截断，**不算完成**。断网时用相同参数加 `--resume` 续跑。
5. **操作卡以官方文档为准**。provider-cards.md 没收录、或者客户界面和卡片对不上时，只去该服务商的**官方帮助中心**查，并把链接给用户。

---

## 请求一 · 连接邮箱

用户给出一个或多个邮箱地址（可能带代号和项目目录）。逐个邮箱：

1. **识别**：`python scripts/email_collector.py diagnose <邮箱> --json`，看 `route`：
   - `auth_code`：可以用授权码直连；
   - `client_export`：微软 / Google Workspace，不支持授权码，走导出文件；
   - `check_admin_or_export`：先问管理员，开不了就走导出；
   - `search_official_help`：未收录，先问客户 IT 要 IMAP 地址，或者查官方帮助。
2. **给用户这个邮箱的一张双路线说明卡**，内容严格取自 provider-cards.md 和 client-export-fallback.md 对应条目（**连接邮箱时就把两条路一次说清楚，供客户自己选**）：
   - **路线一（首选 · 授权码只读直连）**：是哪家、要不要找管理员、官方开通步骤、收取范围要不要改成「全部」、可直接复制给客户或 IT 的话术，以及官方文档链接；
   - **路线二（备选 · 导出文件离线导入，针对大邮箱 / 不便给授权码 / 微软谷歌停用密码）**：按官网真实能力写明「网页端能不能批量导」「导出是什么格式（`.eml` / `.mbox`）」「实际用什么客户端导出」（注意：阿里/腾讯普通网页端不支持按文件夹批量导出，必须通过 Foxmail / Mac 邮件 / 企业微信或飞书桌面端，或管理员归档后台）。
   多个邮箱时，把**要找同一个管理员的事合并成一段话术**，避免反复打扰客户。
3. **代号**：没给的话，按「人 + 邮箱类型」起中文短代号，例如 `老板QQ`、`外贸阿里`。
4. **授权码路线**：不要给用户发一串终端命令让他自己敲。
   - 正常直接告诉他：「拿到授权码后直接发给我就行；如果客户不方便在聊天里发，跟我说一声『弹窗输入』，我会在电脑上弹出一个小密码框让您直接粘贴。」
   - 收到用户在对话里发的授权码后，你通过标准输入代为写入并立刻测通（绝不用 `--password` 参数）：
     ```bash
     python scripts/email_collector.py config add --name <代号> --email <邮箱> [--imap-host <服务器>] --password-stdin
     python scripts/email_collector.py config test --account <代号>
     ```
   - 如果用户选择弹窗输入，由你直接执行：
     ```bash
     python scripts/email_collector.py config add --name <代号> --email <邮箱> [--imap-host <服务器>] --gui
     python scripts/email_collector.py config test --account <代号>
     ```
   - 测试后报告最早可见日期，以及 stderr 里的警告。出现「近 30 天」警告就停下，让客户先改收取范围。
5. **导出路线**：给出 client-export-fallback.md 里对应软件的导出步骤，请用户把导出文件放到 `<项目目录>/导出邮件/<代号>/`（Windows 默认 `D:\SEO-Runs\<项目名>\导出邮件\<代号>\`，Mac 默认 `~/SEO-Runs/<项目名>/导出邮件/<代号>/`）。这个目录**不要放进 `原始资料`**。

最后列一张表：代号 / 邮箱 / 路线 / 状态（已连通、等客户、等 IT、等导出文件）。

---

## 请求二 · 取料

参数：项目目录、范围（默认近 90 天）、关键词（可选，单值）、要哪些邮箱（默认全部已配置的邮箱，加上 `导出邮件\` 下的所有代号）。

**第一步：列清单 + 智能体检，然后停下等确认。** 每个在线邮箱运行（下面以 `<项目目录>` 代表 Windows 的 `D:\SEO-Runs\<项目名>` 或 Mac 的 `~/SEO-Runs/<项目名>`；大范围检索脚本会自动按 `--chunk-days 30` 分月切片并精简头字段，若某文件夹仍触发服务端限频熔断，先等 5~10 分钟冷却或缩窄 `--since/--before` / 单选 `已发送` 文件夹分段跑）：

```bash
python scripts/email_collector.py search --account <代号> <检索条件> --all-folders --limit 0 --scan-limit 0 \
  --list-attachments --save-list "<项目目录>/取料清单-<代号>.md"
```

- 检索条件：`--days 90`、`--since/--before`、`--keyword`，或者用户说「不限」时用 `--all`。至少要有一个。
- **跨系统项目根目录**：Windows 默认 `D:\SEO-Runs\<项目名>`，macOS/Linux 默认 `~/SEO-Runs/<项目名>`（用户只给项目名时按当前操作系统选对应的根目录）。
- 导出文件不需要连网列清单，统计一下 `导出邮件/` 里的文件数和大小即可。
- 向用户汇报清单统计与 **`health_check` 智能体检摘要**，并明确给出 **A / B / C 三档落盘方案及推荐档** 等用户拍板：
  - **A 档 · 极简纯资料（大邮箱/3 个月以上历史推荐）**：只要非单据文档附件，不存邮件正文（`--has-attachment --only-docs --skip-transaction-docs --save-attachments ...`，不传 `--save-bodies`）；
  - **B 档 · 标准去噪（近 1~3 个月或 FAE/技术支持邮箱推荐）**：保留正文 + 非单据文档附件，自动跳过非文档图与财务/订单/物流单据（`--only-docs --skip-transaction-docs --save-bodies ... --save-attachments ...`）；
  - **C 档 · 全量原样（小邮箱或怕漏任何图片/单据时）**：正文和所有附件全落盘（不额外加过滤参数）。
  *(说明：选 A 档或 B 档时，被跳过的附件文件名依然完整记在 `取料清单` 和 `mail-manifest` 里，事后需要随时可补拉。)*

**第二步：用户确认方案（A / B / C 档或指定条件）后落盘。** 每个代号一个子目录（按用户选定的档位加上对应过滤参数）：

```bash
# 例：B 档（标准去噪）；若选 A 档则删去 --save-bodies 并加 --has-attachment；若选 C 档则删去 --only-docs --skip-transaction-docs
python scripts/email_collector.py search --account <代号> <同样的检索条件> --all-folders --limit 0 --scan-limit 0 \
  --only-docs --skip-transaction-docs \
  --save-bodies      "<项目目录>/原始资料/邮箱/<代号>/正文" \
  --save-attachments "<项目目录>/原始资料/邮箱/<代号>/附件" \
  --save-manifest    "<项目目录>/mail-manifest-<代号>.json" \
  --save-list        "<项目目录>/取料清单-<代号>.md"

python scripts/email_collector.py import-local --input "<项目目录>/导出邮件/<代号>" --account <代号> \
  --only-docs --skip-transaction-docs \
  --save-bodies "<项目目录>/原始资料/邮箱/<代号>/正文" --save-attachments "<项目目录>/原始资料/邮箱/<代号>/附件" \
  --save-manifest "<项目目录>/mail-manifest-<代号>.json" --save-list "<项目目录>/取料清单-<代号>.md"
```

**第三步：合并。** 只有一个邮箱时也合并，保证下游始终只读一份 `mail-manifest.json`：

```bash
python scripts/email_collector.py merge-manifests --input "<项目目录>/mail-manifest-*.json" --output "<项目目录>/mail-manifest.json"
```

**第四步：汇报和收尾。**

- 每个代号报告：退出码、邮件数、附件保存几个、过滤几个、去重几个、没取到几封。
- 任何一个退出码是 3，就明确说「没完成」，并给出续跑命令。
- 全部是 0 时，运行 `config clear-all --yes` 清空本机授权码，并提示下一步：用 `prepare-seo-knowledge-materials` 对整个 `原始资料` 和总 `mail-manifest.json` 跑**一次**初筛。

---

## 行为说明（回答用户疑问时用）

- **中文关键词或中文发件人**：一律本地匹配。国内邮箱对中文 SEARCH 常常回 OK 但结果不全。
- **跨文件夹重复**（如 Gmail 的「所有邮件」「已加星标」）：按 Message-ID 只取一份，优先保留 INBOX，其他位置记在 `also_in`。
- **列清单阶段的附件大小**：是估算值。真正的大小和 sha256 以落盘后的 manifest 为准。
- **内嵌图**：小于 15KB 的不落盘；同一内容只存一份；业务截图存进 `附件\内嵌图\`。
- **超过 50MB 的附件**：跳过并记录，需要时加 `--max-mb`。
- **去现场前的预检话术、多邮箱目录约定**：见 [references/pre-visit-and-multi-mailbox.md](references/pre-visit-and-multi-mailbox.md)。
