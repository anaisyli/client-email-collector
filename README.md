# client-email-collector（客户邮箱取料助手）

一个**开箱即用、纯中文、全程只读**的客户邮箱取料技能。  
把「找各家邮箱授权码的向导与话术 + 只读连接取邮件 + 客户端导出兜底 + 多邮箱合并」全部打包在一起——**不用再先装外部邮箱大师、也不用发那 200 行的超长补丁指令了**。

---

## 一、装好就能干嘛？

1. **发邮箱地址就给操作卡和微信话术**：认出是 QQ、163、阿里/钉钉、腾讯企业邮、网易企业邮，还是微软/谷歌，直接给出 1-2-3-4 步骤、官网帮助页、官方客服入口，以及**能直接复制发给客户或客户 IT 的微信话术**。
2. **从根上只读，绝不删信/发信**：不像外部邮箱插件带着「删信、整理、发邮件」功能，本技能代码里完全没有删信和发信代码，客户更放心。
3. **自带全部硬核能力，零配置安装**：
   - 自动修好 163/126 报 `Unsafe Login` 的问题；
   - 中文搜索自动回退两阶段本地扫描，支持跨文件夹、断网 `--resume` 续传；
   - 自动过滤小占位图和重复签名横幅图（只存一份），保留业务截图到 `内嵌图\`；
   - 支持 **Foxmail / Outlook / Thunderbird / Takeout 离线导入**（`import-local`），解决微软 365、Google Workspace、IT 不配合等拿不到授权码的场景；
   - 支持**多邮箱分文件夹存放 + 一键合并总清单**（`merge-manifests`），配合 `prepare-seo-knowledge-materials` 只筛一次；
   - 支持**现场干完活一键清空本机客户授权码**（`config clear-all --yes`）。

---

## 二、新电脑怎么装机？（10 秒验收）

直接把下面这段话发给 WorkBuddy / AI 助手：
```text
安装 client-email-collector 技能：
https://github.com/anaisyli/client-email-collector
装完跑一下它自带的离线测试（python -m unittest discover -s tests -v），
确认全部通过并把通过数报给我。
```
全绿通过就可以直接去客户现场用了。

---

## 三、现场常用口令（直接复制用）

- **去前 1 天问客户**：
  > 明天要去客户现场取邮箱资料，给我发一下去前 3 句微信预检话术。
- **拿到客户邮箱后要开码步骤和话术**：
  > 客户邮箱是 `xxx@company.com`，帮我认一下是哪家、给操作步骤、官方帮助链接和发给客户/IT 的微信话术。
- **多邮箱配置并测试连接**：
  > 用 `client-email-collector` 配一个邮箱，代号「外贸阿里」，邮箱 `xxx`，授权码 `xxx`（企业邮再补服务器），配完只做一次只读连接测试。
- **取料（先列清单 → 确认落盘 → 合并）**：
  > 先用 `client-email-collector` 列一下最近 90 天全部文件夹的清单；确认后落盘到 `D:\SEO-Runs\<项目名>\原始资料\邮箱\<代号>\`；多个邮箱全取完后用 `merge-manifests` 合成一份 `mail-manifest.json`。
- **干完活清密码**：
  > 邮件全取完了，用 `client-email-collector` 把本机保存的客户授权码一键清空。

---

## 四、目录结构

```text
client-email-collector/
├── README.md                                  # 本说明文件
├── SKILL.md                                   # 技能主说明与标准流程
├── scripts/
│   └── email_collector.py                     # 零第三方依赖核心脚本（只用 Python 标准库）
├── tests/
│   └── test_email_collector.py                # 离线回归测试（含本地假 IMAP 服务器）
└── references/
    ├── provider-cards.md                      # 域名/MX 识别表 + 各家单页操作卡与微信话术
    ├── client-export-fallback.md              # Foxmail/Outlook/Thunderbird/Takeout 导出兜底指南
    └── pre-visit-and-multi-mailbox.md         # 去前预检话术 + 多邮箱 4 条铁律
```
