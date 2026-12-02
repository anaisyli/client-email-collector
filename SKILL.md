---
name: client-email-collector
description: 一站式只读客户邮箱取料技能（向导 + 配置 + 搜索下载 + 离线导入 + 多邮箱合并）。集成服务商识别（diagnose）、多账号只读管理（config）、全库只读检索与附件去重落盘（search）、Foxmail/Outlook/Takeout 离线导入（import-local）与多邮箱清单合并（merge-manifests），并内置各家授权码单页卡片、官方帮助链接与客户/IT 微信话术。触发词：客户邮箱、要授权码、三方客户端安全密码、邮箱连不上、搜邮件、下载附件、导出邮箱资料、多个邮箱一起取、Foxmail/Outlook 导出、清空客户授权码。
---

# Client Email Collector（客户邮箱取料助手）

本技能把「开路向导（怎么要授权码/怎么导邮件/话术）+ 账号管理 + 只读取料脚本」合而为一，**零第三方依赖、全程只读、独立维护**，彻底取代「外部邮箱技能 + 200 行现场打补丁」旧流程。

---

## 安全与只读契约（不可违反）

1. **全程只读**：仅用 `SELECT(..., readonly=True)` 和 `BODY.PEEK[...]`，脚本中没有任何删信、移动、标记已读或发信功能。
2. **绝不泄露凭据**：严禁读取或打印 `.local/accounts.json` 中的明文授权码；所有客户邮箱取完后，主动提醒用户运行 `config clear-all --yes` 清空本机保存的客户授权码。
3. **两步确认取料**：涉及在线搜信落盘时，先用 `--list-attachments` 列清单给用户确认范围，用户确认后再执行 `--save-bodies` / `--save-attachments` / `--save-manifest`。
4. **退出码检查**：脚本退出码 `0` 才算完成；退出码 `2` 为参数缺失或拒绝执行；退出码 `3` 表示有邮件没取到或被 `--scan-limit` 截断，**绝不能当作已完成**，断网时引导加 `--resume` 续跑。

---

## 标准执行流程（按客户现场顺序）

### 阶段一 · 赴现场前 / 刚拿到邮箱地址（向导模式）

1. 如果用户准备明天去现场，先给出 [references/pre-visit-and-multi-mailbox.md](references/pre-visit-and-multi-mailbox.md) 中的「去前 3 句微信预检话术」。
2. 拿到客户邮箱地址后，运行：
   ```bash
   python scripts/email_collector.py diagnose <客户邮箱>
   ```
3. 对照 [references/provider-cards.md](references/provider-cards.md)（或遇冷门/改版邮箱时现场联网只查该服务商**官方帮助中心**），**必须向用户输出完整 5 件套**：
   - **① 服务商判断与推荐路线**（授权码直连 / 软件导出兜底 / 钉钉备选；服务器是否需手动填写）；
   - **② 操作步骤 + 官方帮助页链接**（写明各家真实叫法，如阿里叫「三方客户端安全密码」）；
   - **③ 这家必避的坑**（如阿里邮箱必须把收取范围从「近 30 天」改成「全部」）；
   - **④ 官方客服入口 + 可直接复制发微信的客户/IT 话术**；
   - **⑤ 多邮箱提醒**（若有多个邮箱，提前按代号分目录）。

### 阶段二 · 配置与只读验证（每个邮箱起中文短代号，配完一个测一个）

- 若走授权码路线：
  ```bash
  python scripts/email_collector.py config add --name <中文短代号> --email <邮箱> --password <授权码> [--imap-host <企业邮必填>]
  python scripts/email_collector.py config test --account <中文短代号>
  ```
- 若遇 Microsoft 365 / Outlook / Hotmail / Google Workspace、IT 无法放行或客户不愿给授权码，直接按 [references/client-export-fallback.md](references/client-export-fallback.md) 引导客户导出 `.eml` / `.mbox`，跳过配置直走阶段三的 `import-local`。

### 阶段三 · 取料（先列清单 → 确认 → 落盘 → 合并）

1. **先列清单（不落盘）**：
   ```bash
   python scripts/email_collector.py search --account <代号> --days 90 --all-folders --limit 0 --scan-limit 0 --list-attachments
   ```
2. **用户确认后落盘**（一箱一个子文件夹，manifest 放在 `原始资料` 外面）：
   - 在线取料：
     ```bash
     python scripts/email_collector.py search --account <代号> <检索条件> --all-folders --limit 0 --scan-limit 0 \
       --save-bodies D:\SEO-Runs\<项目名>\原始资料\邮箱\<代号>\正文 \
       --save-attachments D:\SEO-Runs\<项目名>\原始资料\邮箱\<代号>\附件 \
       --save-manifest D:\SEO-Runs\<项目名>\mail-manifest-<代号>.json
     ```
     （仅单个邮箱时，清单可直接存成 `D:\SEO-Runs\<项目名>\mail-manifest.json`）
   - 客户端导出兜底离线导入：
     ```bash
     python scripts/email_collector.py import-local --input <导出目录或mbox> --account <代号> \
       --save-bodies D:\SEO-Runs\<项目名>\原始资料\邮箱\<代号>\正文 \
       --save-attachments D:\SEO-Runs\<项目名>\原始资料\邮箱\<代号>\附件 \
       --save-manifest D:\SEO-Runs\<项目名>\mail-manifest-<代号>.json
     ```
3. **多邮箱合并总清单**：
   所有邮箱全部取完后，执行一次合并：
   ```bash
   python scripts/email_collector.py merge-manifests --input "D:\SEO-Runs\<项目名>\mail-manifest-*.json" --output D:\SEO-Runs\<项目名>\mail-manifest.json
   ```
4. **交接给下游**：提醒用户用 `prepare-seo-knowledge-materials` 对整个 `D:\SEO-Runs\<项目名>\原始资料` 和总 `mail-manifest.json` **统一跑一次初筛**。

### 阶段四 · 现场收尾

确认全部取完并交付后，提示并执行清理，不在客户以外机器保留凭据：
```bash
python scripts/email_collector.py config clear-all --yes
```
