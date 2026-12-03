# 邮箱识别表与操作卡

每张卡的步骤、服务器地址和默认设置都以各家**官方帮助文档**为准，链接写在卡片末尾。官方改版后以官网为准，并回来更新这份文件（核对日期：2026-12-02）。

本技能全程只读，下面所有操作都不会改动客户的邮件。

---

## 一、识别表

先运行 `python scripts/email_collector.py diagnose <邮箱地址>`，它按域名和 MX 记录对到下表某一行。

| 邮箱 | 怎么认 | IMAP（SSL 993） | 要找管理员吗 | 默认只给近 30 天 |
|---|---|---|---|---|
| QQ 邮箱 | `@qq.com` / `@foxmail.com` / `@vip.qq.com` | `imap.qq.com` | 不用 | 是 |
| 网易个人邮箱 | `@163.com` / `@126.com` / `@yeah.net` | `imap.163.com` / `imap.126.com` / `imap.yeah.net` | 不用 | 是 |
| 网易 VIP / 188 | `@vip.163.com` / `@vip.126.com` / `@188.com` | `imap.vip.163.com` / `imap.vip.126.com` / `imap.188.com` | 不用 | 同网易个人邮箱 |
| 阿里邮箱 / 钉钉企业邮箱 | MX 含 `mxhichina` 或 `qiye.aliyun` | `imap.qiye.aliyun.com`（香港 `imaphk.qiye.aliyun.com`，信创版 `imap.xc.aliyun.com`） | **要** | 是 |
| 腾讯企业邮箱 | MX 含 `mxbiz1.qq.com` / `mxbiz2.qq.com` / `exmail.qq.com` | `imap.exmail.qq.com`（境外 `hwimap.exmail.qq.com`） | **要** | 是 |
| 网易企业邮箱 | MX 含 `qiye163mx` / `netease` | `imaphz.qiye.163.com` | 视情况 | 是 |
| 飞书邮箱 | MX 含 `feishu.cn` | `imap.feishu.cn` | **要** | — |
| Gmail 个人 | `@gmail.com` / `@googlemail.com` | `imap.gmail.com` | 不用 | 否 |
| Google Workspace | 公司域名，MX 含 `google.com` | 不支持授权码 | — | — |
| Microsoft 365 / Outlook.com / Hotmail / Live | `@outlook.com` / `@hotmail.com` / `@live.com`，或 MX 含 `mail.protection.outlook.com` | 不支持授权码 | — | — |

「默认只给近 30 天」的邮箱，不改设置的话历史邮件会**静默取不到**，脚本也不会报错。连上后看 `config test` 报的「最早可见」日期来确认。

表里没有的（263、Coremail 自建、公司自建邮局等）：`diagnose` 会报「未收录」。先问客户 IT 要 IMAP 地址和授权方式；拿不到就走 [client-export-fallback.md](client-export-fallback.md) 导出文件。

---

## 二、操作卡

### 卡片 1 · QQ 邮箱（含 Foxmail 个人邮箱）

- **叫法**：授权码（16 位）
- **服务器**：`imap.qq.com:993`，不用手填
- **步骤（网页版 mail.qq.com）**：
  1. **设置 → 账号与安全 → 安全设置**，找到「POP3/IMAP/SMTP/Exchange/CardDAV 服务」，点 **开启**。
  2. 按提示用绑定手机发短信，点 **我已发送**。
  3. 页面弹出 16 位授权码，复制。
  4. 已经开过服务的，在同一处点 **生成授权码**。
- **收取范围**：同一页面的 **收取选项**，从「最近 30 天」改成 **全部**，保存。
- **注意**：
  - 改 QQ 密码后，所有授权码立即失效。
  - 用完可以在 **设置 → 账号与安全 → 设备管理 → 授权码管理** 里停用。
  - 短时间内反复登录会被限频，等 10–15 分钟再试。
- **导出备选（官网核实）**：QQ 邮箱网页端不支持整箱批量导出，若走离线导出请用 Foxmail / Mac 邮件同步后导出 `.eml` 或 `.mbox`。
- **发给客户**：
  > 「麻烦电脑登录 QQ 邮箱网页版（mail.qq.com）→【设置】→【账号与安全】→【安全设置】，把【POP3/IMAP/SMTP 服务】开启，按提示发一条短信，页面会出一串 16 位授权码，复制发我。同一页面的【收取选项】请改成【全部】。这个码只能收发邮件，用完可以在【设备管理 → 授权码管理】里停用。」
- **官方文档**：
  - 开启服务并获取授权码：<https://help.mail.qq.com/detail/0/1087>
  - 授权码管理：<https://help.mail.qq.com/detail/0/985>
  - 登录报错排查：<https://help.mail.qq.com/detail/0/1023>
  - 收取选项（腾讯客服）：<https://kf.qq.com/touch/wxappfaq/160621vuuuMv160621byyMba.html>

---

### 卡片 2 · 网易个人邮箱（163 / 126 / yeah.net，含 VIP 与 188）

- **叫法**：客户端授权码（16 位）
- **服务器**：按域名自动填，见识别表
- **步骤（网页版）**：
  1. **设置 → POP3/SMTP/IMAP**，开启 **IMAP/SMTP 服务**，点 **继续开启**。
  2. 扫码发短信，或点「手动发送短信」。
  3. 页面显示 16 位授权码，只出现一次，复制。
  4. 之后要新的，在同一页面点 **新增授权密码**。
- **收取范围**：同一页面的 IMAP/SMTP 服务里选 **收取全部邮件**（默认「仅收取最近 30 天」）。
- **注意**：
  - 网易要求客户端登录后先发 IMAP `ID` 命令，否则报 `Unsafe Login`。脚本会自动发。
  - 找不到开启选项：官方建议换浏览器或清缓存。
- **导出备选（官网核实）**：网页端最多按页全选导出 `.eml`（每页最多 100 封）；整箱导出请用网易邮箱大师 / Foxmail / Mac 邮件同步后导出 `.eml` 或 `.mbox`。
- **发给客户**：
  > 「麻烦电脑登录网易邮箱网页版 →【设置】→【POP3/SMTP/IMAP】→ 开启【IMAP/SMTP 服务】，按提示发短信后会显示一串授权码，复制发我（只显示一次）。同一页面请把收取范围改成【收取全部邮件】。」
- **官方文档**：
  - 开启客户端协议：<https://help.mail.163.com/faqDetail.do?code=d7a5dc8471cd0c0e8b4b8f4f8e49998b374173cfe9171305fa1ce630d7f67ac2a5feb28b66796d3b>
  - 收取全部邮件：<https://mail.163.com/mailmaster/help/11.html>
  - VIP / 188 服务器：<https://help.vip.163.com/faqDetail.do?code=d7a5dc8471cd0c0e8b4b8f4f8e49998b374173cfe9171305fa1ce630d7f67ac205fa9c38aad06acb>

---

### 卡片 3 · 阿里邮箱 / 钉钉企业邮箱

- **叫法**：**三方客户端安全密码**（16 位）
- **服务器（手填 `--imap-host`）**：`imap.qiye.aliyun.com`；香港 `imaphk.qiye.aliyun.com`；信创版 `imap.xc.aliyun.com`；旧地址 `imap.mxhichina.com` 仍可用
- **第一步，管理员（postmaster）在域管后台**：
  1. 新购的阿里邮箱默认有一条开启的黑名单策略「三方客户端访问策略」，不放开的话员工密码怎么配都认证失败。
  2. **安全 → 账号安全 → 访问策略**，编辑这条策略，把该账号加为例外，或者关闭策略。**5 分钟后生效**。
  3. 确认已给该账号开启 IMAP 服务协议。
- **第二步，邮箱本人在网页版（qiye.aliyun.com）**：
  1. 右上角 **设置 → 查看更多设置 → 账户与安全 → 账户安全**，在「三方客户端登录安全管理」打开「三方客户端安全密码」开关。
  2. 点 **生成新密码** → 获取动态验证码 → 下一步。
  3. 复制 16 位密码，只显示一次；设备栏填用途，例如「知识库取料」，方便以后单独删除。
  4. 找不到这个入口：点页面左上方的「切换到新版」。
- **收取范围**：**设置 → 查看更多设置 → 邮箱设置 → POP和IMAP**，IMAP 收取邮件范围选 **全部**，保存。
- **注意**：
  - 开启安全密码后，第三方客户端只能用安全密码，不能用登录密码。
  - 最多 10 个安全密码。
  - 用完在「三方客户端登录安全管理」列表里删除对应那条。
- **发给管理员**：
  > 「老师您好，为了导出历史邮件整理公司知识库，麻烦用 postmaster 登录阿里邮箱域管后台 →【安全】→【账号安全】→【访问策略】，把 <邮箱地址> 加进「三方客户端访问策略」的例外（或关闭这条策略），5 分钟后生效；并确认这个账号开了 IMAP。员工那边会自己生成一个专用密码，用完可以单独删除。」
- **开好后发给本人**：
  > 「IT 已经放开了，麻烦登录企业邮箱网页版：①【设置】→【查看更多设置】→【账户与安全】→【账户安全】→【三方客户端登录安全管理】，打开开关后点【生成新密码】，把 16 位密码发我；②【邮箱设置】→【POP和IMAP】里把 IMAP 收取邮件范围改成【全部】并保存。」
- **备选与导出（官网核实）**：
  - **普通员工网页端不支持按文件夹批量导出**（打开单封→更多→下载邮件，一次只能下 1 封 `.eml`）。
  - 只有开通了付费**「邮件归档」**服务的企业，才可由归档管理员在域管后台（`高级应用 → 邮件归档 → 查询邮件归档`）批量导出 `.eml`。
  - 否则请通过 **Foxmail / Outlook / Mac 自带「邮件」** IMAP 同步后批量导出 `.eml` 文件夹或 `.mbox`；如本机已登录对应钉钉，也可用 `dingtalk-mail`（`dws mail`）。
- **官方文档**：
  - 员工开启安全密码：<https://help.aliyun.com/zh/document_detail/444269.html>
  - 管理员访问策略：<https://help.aliyun.com/zh/document_detail/606337.html>
  - 服务器地址：<https://help.aliyun.com/zh/document_detail/36576.html>
  - IMAP 收取范围：<https://help.aliyun.com/zh/document_detail/2858128.html>

---

### 卡片 4 · 腾讯企业邮箱（含企业微信邮箱）

- **叫法**：客户端专用密码（帮助中心也叫授权码，16 位）
- **服务器（手填 `--imap-host`）**：`imap.exmail.qq.com`；境外 `hwimap.exmail.qq.com`
- **第一步，管理员在企业微信管理后台**：**协作 → 邮件 → 安全管理 → 应用访问权限**，把该成员加进 IMAP/SMTP 服务范围。官方说明：管理员没配的话，成员开不了 IMAP。
- **第二步，邮箱本人在网页版（exmail.qq.com）**：
  1. **设置 → 收发信设置**（部分版本叫「客户端设置」），开启 IMAP/SMTP 服务。
  2. 开了「安全登录」的账号：**设置 → 邮箱绑定 → 客户端专用密码 → 生成新密码**，复制。也可以在 **客户端设置 → 获取授权密码** 生成。
- **收取范围**：**设置 → 收发信设置 → 收取选项**，在「全部 / 最近 2 年 / 1 年 / 3 个月 / 30 天」里选 **全部**；勾上「收取我的文件夹」，保存。
- **注意**：
  - 网页版能登录、客户端报密码错误：多半是填了登录密码，换成专用密码。
- **导出备选（官网核实）**：网页端只能单封导出 `.eml`，不支持多选/批量；请用 **企业微信电脑端**（多选右键「导出邮件」或拖到桌面）或 Foxmail / Mac 邮件导出 `.eml` / `.mbox`。
- **发给管理员**：
  > 「老师您好，为了导出历史邮件整理公司知识库，麻烦在企业微信管理后台【协作 → 邮件 → 安全管理 → 应用访问权限】里，把 <邮箱地址> 加进 IMAP/SMTP 服务范围。」
- **开好后发给本人**：
  > 「麻烦登录腾讯企业邮网页版（exmail.qq.com）：①【设置】→【收发信设置】开启 IMAP/SMTP，【收取选项】选【全部】并勾上【我的文件夹】，保存；②【设置】→【邮箱绑定】→【客户端专用密码】→【生成新密码】，把密码发我。」
- **官方文档**：
  - 授权码：<https://exmail.qq.com/qy_mng_logic/help/authcodeSetting>
  - 管理员开通与服务器参数：<https://open.work.weixin.qq.com/help2/pc/19886>
  - 收取选项：<https://open.work.weixin.qq.com/help2/pc/19889>

---

### 卡片 5 · 网易企业邮箱

- **叫法**：客户端授权码
- **服务器（手填 `--imap-host`）**：`imaphz.qiye.163.com`（SSL 993）。注意不是 `imap.163.com`，也不是 `imap.qiye.163.com`。
- **管理员（如果报 `LOGIN.PERMDENY`）**：用 `admin@企业域名` 登录管理后台 → 进入目标账号 → 密保安全，安全模式设为「中级安全模式」，勾选 IMAP、POP、SMTP，保存。
- **邮箱本人**：
  1. 登录 <https://mail.qiye.163.com/static/login/> → **设置 → 账户与安全 → 客户端设置**，确认 IMAP 已开启。
  2. 在同一页面生成客户端授权码，客户端名称随便填，有效期默认 10 年。只显示一次，复制。
  3. 也可以直接打开一键生成页：<https://mail.qiye.163.com/static/commonweb/authcode.html?p=qiye-authcode>
- **收取范围**：同一页面下方的「收取范围」，**默认近 30 天**，改成全部。
- **常见报错**：
  - `ERR.LOGIN.REQCODE`：没生成授权码，或者用了登录密码。
  - `LOGIN.PERMDENY`：管理员或本人没开 IMAP。
  - `ERR.LOGIN.PASSERR`：账号或授权码错误。
- **发给客户**：
  > 「麻烦登录网易企业邮箱网页版 →【设置】→【账户与安全】→【客户端设置】，确认 IMAP 已开启，把下方【收取范围】改成全部，然后生成一个客户端授权码发我（只显示一次）。如果提示没有权限，需要请贵司邮箱管理员在后台给这个账号勾选 IMAP。」
- **官方文档**：
  - 三方客户端配置与报错：<https://office.163.com/helpCenter/mail/d/2057123645218729986.html>
  - 账号登录流程（含服务器地址）：<https://office.163.com/helpCenter/mail/d/1892504942861234178.html>

---

### 卡片 6 · Gmail 个人（`@gmail.com`）

- **叫法**：应用专用密码（App Password，16 位）
- **服务器**：`imap.gmail.com:993`，不用手填
- **步骤**：
  1. 先确认 Google 账号已开启**两步验证**；没开的话看不到应用专用密码。
  2. 打开 <https://myaccount.google.com/apppasswords>，新建一个。
  3. 复制时去掉空格。
- **注意**：
  - 从 2025 年 1 月起，个人 Gmail 的 IMAP 一直开着，不用再去设置里打开。
  - 改 Google 密码后，应用专用密码会被撤销。
  - 以下情况看不到应用专用密码入口：两步验证只设了安全密钥、开了高级保护、或者是公司/学校账号。这时走导出兜底。
  - Gmail 的「所有邮件」文件夹包含其他文件夹里的同一封信，脚本会按 Message-ID 自动去重。
- **官方文档**：
  - 应用专用密码：<https://support.google.com/accounts/answer/185833>
  - IMAP 一直开启：<https://support.google.com/mail/answer/7126229>

---

### 卡片 7 · Microsoft 365 / Outlook.com / Hotmail / Live / Google Workspace

- **结论**：这几类**不支持授权码**，脚本连不上，直接走 [client-export-fallback.md](client-export-fallback.md)，用 `import-local` 导入导出文件。
- **原因（官方）**：
  - Exchange Online（Microsoft 365）的 IMAP/POP 基本认证已在所有租户禁用，无法再开启。
  - 个人 Outlook.com / Hotmail / Live 自 2024-09-16 起不再支持基本认证，IMAP 只接受 OAuth2。
  - Google Workspace 自 2025-05-01 起不再支持只用用户名和密码登录的第三方应用，必须用 OAuth。
- **发给客户**：
  > 「您用的是微软（Outlook/365）或谷歌企业邮箱，官方已经不支持授权码登录了。不用改任何账号设置，只要从您电脑上的邮件软件里把邮件导出成文件给我就行，步骤我发您。」
- **官方文档**：
  - Exchange Online 基本认证弃用：<https://learn.microsoft.com/en-us/exchange/clients-and-mobile-in-exchange-online/deprecation-of-basic-authentication-exchange-online>
  - Outlook.com IMAP 设置（OAuth2）：<https://support.microsoft.com/en-us/outlook/pop-imap-and-smtp-settings-for-outlook-com>
  - Google Workspace 不再支持低安全性应用：<https://knowledge.workspace.google.com/admin/apps/control-access-to-less-secure-apps>

---

### 卡片 8 · 飞书邮箱

- **叫法**：专用密码（在「第三方邮箱客户端登录」里生成）
- **服务器（手填 `--imap-host`）**：`imap.feishu.cn:993`
- **第一步，管理员在飞书管理后台**：**产品设置 → 邮箱 → 邮箱管理工具 → 用户功能权限 → 第三方邮箱客户端** → 编辑 → 开启「支持第三方邮箱客户端登录飞书邮箱」，应用范围包含该成员 → 保存。
- **第二步，邮箱本人在飞书桌面端**：头像 → **设置 → 邮箱 → 第三方邮箱客户端登录 → 立即设置** → 选一个设备 → **生成**，复制专用密码。弹窗里也会显示服务器地址，可以核对。
- **注意**：
  - 网页版和手机端没有入口，只能在桌面端生成。
  - 管理员没开的话，本人这边看不到入口。
  - Lark（海外版，MX 含 `larksuite.com`）的服务器地址以生成弹窗里显示的为准。
- **导出备选（官网核实）**：网页端不支持批量；管理员在后台开启「邮件导出」权限后，可在 **飞书桌面端 V6.8+**（`头像 → 设置 → 邮箱 → 邮件导出`）一键批量导出 `.mbox`。
- **发给管理员**：
  > 「您好，为了导出历史邮件整理公司知识库，麻烦在飞书管理后台【产品设置 → 邮箱 → 邮箱管理工具 → 用户功能权限 → 第三方邮箱客户端】里开启第三方客户端登录，范围包含 <邮箱地址>。」
- **开好后发给本人**：
  > 「麻烦在电脑上的飞书客户端点头像 →【设置】→【邮箱】→【第三方邮箱客户端登录】→【立即设置】，选个设备点【生成】，把专用密码发我。」
- **官方文档**：
  - 管理员开启：<https://www.feishu.cn/hc/zh-CN/articles/360049068017>
  - 服务器地址：<https://www.feishu.cn/hc/zh-CN/articles/221905160046>
