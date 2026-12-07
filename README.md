# client-email-collector

只读地从客户邮箱取出正文和附件，交给 `prepare-seo-knowledge-materials` 做初筛。

它把三样东西合在一起：「邮箱管理大师」的账号配置、SOP 第 2 步补丁里的检索和落盘、各家邮箱的授权码操作卡。装这一个就够，不用再装邮箱管理大师，也不用发补丁 prompt。只用 Python 标准库。

---

## 支持哪些邮箱

### 能直接连（IMAP + 授权码）

| 邮箱 | 授权码叫法 | 要找管理员吗 |
| --- | --- | --- |
| QQ 邮箱（含 Foxmail、vip.qq.com） | 授权码 | 不用 |
| 网易 163 / 126 / yeah.net / VIP / 188 | 客户端授权码 | 不用 |
| 阿里邮箱 / 钉钉企业邮箱 | 三方客户端安全密码 | **要**，放开「三方客户端访问策略」 |
| 腾讯企业邮箱 / 企业微信邮箱 | 客户端专用密码 | **要**，加进 IMAP 服务范围 |
| 网易企业邮箱 | 客户端授权码 | 视公司设置 |
| 飞书邮箱 | 专用密码（只能在桌面端生成） | **要**，开启第三方客户端 |
| Gmail 个人 | 应用专用密码（要先开两步验证） | 不用 |

每家的步骤、服务器地址和默认设置都按官方帮助文档写，见 `references/provider-cards.md`，每张卡都附了官方链接。

QQ、网易、阿里、腾讯企业邮、网易企业邮**默认只给第三方客户端近 30 天的邮件**，要让客户把收取范围改成「全部」。连上后 `config test` 会报 INBOX 里最早能看到的日期，不到 35 天会警告。

### 不能直接连：改用导出文件

| 邮箱 | 为什么 | 这个 skill 怎么做 |
| --- | --- | --- |
| Microsoft 365 / Outlook.com / Hotmail / Live | 官方已停用密码和授权码登录 IMAP，只接受 OAuth | `diagnose` 直接判为导出路线，给出导出步骤；导出的 `.eml` / `.mbox` 用 `import-local` 导入 |
| Google Workspace（公司域名的谷歌邮箱） | 2025-05-01 起不再支持密码登录第三方应用 | 同上，可以用 Google Takeout 导出 `.mbox` |

这个 skill 不做 OAuth 登录。

### 没收录的邮箱（263、Coremail、公司自建邮局等）

`diagnose` 会报「未收录」，并建议两条路：

- **能拿到 IMAP 地址和密码 / 授权码**：用 `config add --imap-host <地址>` 手动配置，照样能取。脚本支持任何标准 IMAP + 密码登录的邮箱。
- **拿不到**：走导出文件。

### 其他情况

- **钉钉企业邮箱，管理员不放开**：如果本机已登录对应的钉钉账号，可以改用 `dingtalk-mail`（`dws mail`）手动取。它不会生成 `mail-manifest.json`。
- **导出文件格式**：`import-local` 原生支持 `.eml` 目录、`.mbox` 文件、**Mac 自带「邮件」导出的 `.mbox` 文件夹包**，以及**含 `.eml` 的 `.zip` 包**（如网易网页端导出的 `messages_package*.zip`），并自动忽略 `__MACOSX` 和 `._*`。（如果不需要事先过滤或与在线邮箱合并，也可以直接把导出文件放进 `原始资料/`，新版 `prepare-seo-knowledge-materials` 会一步到位自动拆包并初筛。）
  - 阿里/腾讯企业邮普通网页端**不能按文件夹批量导出**（只能单封 `.eml`）；整箱导出请用 Foxmail / Mac 邮件 / 企业微信电脑端（腾讯）/ 飞书桌面端（飞书），或阿里企业邮「邮件归档」管理员后台。
  - Outlook 的 `.pst` 要先转成 `.eml`；Thunderbird 要先用 ImportExportTools NG 导出成 `.eml`。
  - 各家官网核实过的导出能力与操作见 `references/client-export-fallback.md`。

---

## 现场怎么用

一个邮箱和多个邮箱用同样的两段话。

**1. 连接**：把邮箱列出来，发给 agent（Windows 默认放 `D:\SEO-Runs\<项目名>`，Mac 默认放 `~/SEO-Runs/<项目名>`）。

```text
用 client-email-collector 连接这些客户邮箱（项目名：<项目名>，Windows 用 D:\SEO-Runs\<项目名>，Mac 用 ~/SEO-Runs/<项目名>）：
- <代号，可不写>：<邮箱地址>
- <代号，可不写>：<邮箱地址>

请为每个邮箱同时说明两种获取方式：1. 授权码直连怎么开；2. 如果不便给授权码或邮箱太大，用哪种官网支持的方式导出、导出来是什么格式。
```

agent 会逐个识别邮箱（通过内置域名 + 多级 MX / DoH 查询），给出该发给客户或 IT 的微信话术，以及按官网核实过的导出备选方案。

拿到授权码后，**不用自己开终端敲命令**，二选一就行：
- **最省事**：直接把授权码粘贴发给 agent，agent 自动配好并只读测试连接（取完会自动清空本机授权码，提醒客户删除临时码）。
- **如果客户介意在聊天里发授权码**：对 agent 说「弹窗输入」，它会在电脑上弹出一个小密码框让你粘贴点确定。

微软 / 谷歌企业邮箱会直接给导出步骤。导出文件放到项目目录下的 `导出邮件/<代号>/`（如 `D:\SEO-Runs\<项目名>\导出邮件\<代号>\` 或 `~/SEO-Runs/<项目名>/导出邮件/<代号>/`）。

**2. 取料（先列清单 + 智能体检 → 选档过滤 → 再落盘）**

```text
用 client-email-collector 给「<项目名>」取料（Windows 用 D:\SEO-Runs\<项目名>，Mac 用 ~/SEO-Runs/<项目名>）：
范围：近 90 天          （或 2026-01-01 至 2026-06-30，或 不限）
关键词：无              （只能填一个）
先只列清单，不要直接下载；大范围请自动按月分片。清单跑完后请给出智能体检结果和 A/B/C 三档过滤推荐，等我确认再落盘。
```

agent 会先跑 `--list-attachments`（大邮箱自动按 `--chunk-days 30` 分月切片并精简拉取字段），在 `取料清单-<代号>.md` 里附带**智能体检与 A/B/C 三档推荐**，等你选好后再按档位落盘：
- **A 档（极简纯资料）**：`--has-attachment --only-docs --skip-transaction-docs` 且不存正文（预检直跳垃圾邮件和单据，不下载整封信）；
- **B 档（标准去噪）**：`--only-docs --skip-transaction-docs`（保留正文 + 文档附件，跳过图片与 PI/PO/发票/水单/报关单）；
- **C 档（全量原样）**：正文和全部附件全收。
- 所有邮箱完成后合并成一份 `mail-manifest.json`，并清空本机授权码。

任何一个邮箱的退出码是 3，都不算完成，agent 会给出续跑命令。

取完后，按 SOP 5.2 对整个 `原始资料` 跑一次初筛。

去现场前一天发给客户的预检问题，见 `references/pre-visit-and-multi-mailbox.md`。

---

## 只读与凭据

- 只用 `SELECT ... readonly`、`BODY.PEEK[...]` 和 `BODYSTRUCTURE`，代码里没有删信、移动、标记已读、发信的功能。
- 唯一的写入是本机的导出目录，以及 `.local/accounts.json`。
- 授权码以明文存在 `.local/accounts.json`（已在 `.gitignore` 里）。取料完成后用 `config clear-all --yes` 删除。
- 配置授权码不用让现场人员敲命令行：默认发给 agent 后由 `--password-stdin` 写入（不进命令行参数）；需要避开聊天记录时加 `--gui` 弹出系统密码框输入；`--password` 会留在命令历史里，不建议用。

## 退出码

| 退出码 | 含义 |
| --- | --- |
| 0 | 全部取到 |
| 2 | 参数错误，或被拒绝执行（没给检索条件、列清单时带了落盘参数等） |
| 3 | 有邮件没取到，或被 `--scan-limit` 截断。不算完成，用相同参数加 `--resume` 续跑 |

## 几个行为

- **大邮箱抗断连（v1.3.0）**：拉清单和检索时只取 `Date / From / Subject / Message-ID` 4 个核心头字段（流量降约 10 倍）；连接与读取统一 60 秒超时；大时间跨度默认按 `--chunk-days 30` 自动分月切片；断连退避等待（5s/15s/45s）并有连续失败熔断保护和实时进度提示。
- **列清单 + 智能体检与附件过滤**：`--list-attachments` 只读 BODYSTRUCTURE 并自动给出体检与 **A/B/C 档**推荐；落盘与 `import-local` 支持 `--only-docs`、`--ext`、`--skip-transaction-docs`（跳过 PI/SPI/PO/Invoice/Payment/报价/水单/报关单等）、`--exclude-filename`，被跳过的附件仍会完整记录在清单和 manifest 中以便事后补拉。
- **中文关键词或中文发件人**一律在本地匹配，不信任服务器的搜索结果。
- **同一封信出现在多个文件夹**（例如 Gmail 的「所有邮件」）时，按 Message-ID 只取一份，其他位置记在 `also_in`。`import-local` 也一样，并兼容 Apple Mail `.mbox` 文件夹包。
- **内嵌图**：小于 15KB 的不落盘；同一内容只存一份；业务截图存进 `附件\内嵌图\`（使用 `--only-docs` 时默认跳过内嵌图）。
- **超过 50MB 的附件**：跳过并记录，需要时加 `--max-mb`。

---

## 安装

发给 agent：

```text
安装 client-email-collector 技能：
https://github.com/anaisyli/client-email-collector
装完跑它自带的离线测试，把通过数报给我：
python -m unittest discover -s tests -v
```

测试用本地假 IMAP 服务器，不连真实邮箱。目前共 31 个用例。

## 目录

```text
client-email-collector/
├── README.md
├── .gitignore                            # 排除 .local/（本机账号和授权码）
├── SKILL.md                              # agent 读的流程和约束
├── scripts/email_collector.py
├── tests/test_email_collector.py         # 离线测试，含假 IMAP 服务器
└── references/
    ├── provider-cards.md                 # 识别表 + 每家操作卡（附官方文档链接）
    ├── client-export-fallback.md         # 拿不到授权码时怎么导出
    └── pre-visit-and-multi-mailbox.md    # 去前预检话术 + 目录约定
```
