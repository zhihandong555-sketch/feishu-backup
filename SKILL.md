---
name: feishu-backup
description: 把飞书（或 Lark）云空间里的文件夹、知识库、单篇文档完整下载到用户电脑上做备份——每篇文档存成 Markdown + PDF/DOCX/XLSX，图片、视频、附件和上传的原始文件一并下载，保留目录结构，生成备份清单，可断点续传，全程只读。用户说「备份飞书」「把飞书文件夹 / 知识库 / 文档下载到本地」「导出我的飞书」时使用，哪怕对方是第一次用、电脑上什么都没配置。Back up or export Feishu/Lark drive folders, wiki spaces or single documents to the local disk; use when the user asks to back up, download or export their Feishu/Lark content.
---

# 飞书备份（下载到本地）

把用户飞书里的东西**下载**到本地：目录结构和云端一致；每篇文档有 `<名字>.md`（正文）、`<名字>/`（图片、视频、附件）、`<名字>.pdf` 和 `.docx`（表格、多维表格是 `.xlsx`）；上传的原始文件原样下载；最后有一份 `备份清单.csv`，写明每个文件的状态、大小和云端链接。

**只读。** 全程只调用读取和下载接口，不修改、不移动、不删除云端任何内容。

**不做的事**：把本地文件还原回飞书；评论、历史版本、分享设置不在备份范围内。

## 第一步永远是自检

```bash
bash <本 skill 目录>/scripts/fb.sh doctor
```

`doctor` 检查工具、应用配置、登录、权限，**最后一行写明「下一步」**。照那一行做，直到出现「一切就绪」。用户多半什么都没配置，不要跳过自检去猜他缺什么。

下文把 `bash <本 skill 目录>/scripts/fb.sh` 简写成 `fb`。

| doctor 说 | 你要做的 |
|---|---|
| 没安装 feishu-docx | 见下面「安装 feishu-docx」 |
| 还没填 App ID / App Secret | 用户还没有飞书应用：照 `references/app-setup.md` 带他做，再用 `fb config --app-id <App ID>` 保存 |
| 运行 authorize | `fb authorize`，让用户在弹出的浏览器页面点「授权」 |
| 开通上面缺的权限 | 照 `references/app-setup.md` 的「开通权限」「发布」补上，再 `fb doctor` |
| 一切就绪 | 继续下面的流程 |

### 安装 feishu-docx

feishu-docx 是把飞书文档转成 Markdown 的命令行工具，需要 Python 3.11 以上。用 uv 安装最省事，它会自己准备好合适的 Python，不动电脑自带的那个：

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh   # 安装 uv（已经装过就跳过；有 Homebrew 的也可以 brew install uv）
source "$HOME/.local/bin/env"                     # 让当前这个终端窗口找到 uv
uv tool install feishu-docx                       # 安装工具
fb doctor
```

装了还是提示没安装，或者 `curl` 报错：看 `references/troubleshooting.md`。

## 备份流程

### 1. 确定备份什么

| 用户想备份的 | `<目标>` 写法 |
|---|---|
| 云空间「我的空间」里的全部 | `root` |
| 云空间里的某个文件夹（含子文件夹） | 那个文件夹的链接，形如 `https://xxx.feishu.cn/drive/folder/…` |
| 知识库，或知识库里的某个节点 | 节点链接，形如 `https://xxx.feishu.cn/wiki/…`；个人的「我的文档库」直接写 `my_library` |
| 一篇文档、电子表格、多维表格 | 文档链接（`…/docx/…`、`…/sheets/…`、`…/base/…`，wiki 链接也可以） |

用户没说清备份哪个：把上面四行原样念给他，一次问清。

用户一次给了多个文件夹、知识库或链接：**可以一条命令一起备份**，`<目标>` 一个空格隔一个写下去。单篇文档的文件直接放在输出目录里；文件夹、知识库各放进输出目录下以它的名字命名的子文件夹。先 `plan` 一遍，把统计给用户看。

怎么拿链接（用户问起时照这个说）：在飞书里打开那个文件夹或文档 → 右上角「分享」→「复制链接」；云空间文件夹也可以直接复制浏览器地址栏里的网址。

### 2. 先预览，不下载

```bash
fb plan <目标>
```

它只列清单，不下载任何东西：有多少文件夹、多少篇文档、多少原始文件、一共多大、哪些类型暂不支持。把最后的统计行**原样**告诉用户。

### 3. 执行

```bash
fb run <目标> --out "$HOME/Documents/飞书备份/<日期>-<名字>"
```

- 输出目录用**新的空文件夹**。里面已经有别的文件时脚本会拒绝，免得备份和个人文件混在一起。
- 以后再备份别的东西，可以继续用这个输出目录：`备份清单.csv` 会合并，不会只剩最后一次的。
- **同名的不同文档不会漏掉。** 输出目录里已经有同名的东西（另一篇同名的文档，或用户自己的文件）时，脚本给新的加 (2)、(3)，并在清单的「说明」里写明，不会把它当成「已存在」跳过。
- 终端会逐篇显示进度。文档多、视频多时会很慢，这是正常的。
- **中途断了、有些失败了：原命令再跑一遍。** 已经下载好的会跳过，没下完的从断点接着下。
- 常用开关：`--max-depth 3` 只往下 3 层文件夹；`--pdf-only` 官方格式只要 PDF；`--no-md` 只要官方格式；`--no-official` 只要 Markdown；`--no-files` 不下载原始文件；`--allow-existing` 确定要和已有文件放在一起。

### 4. 汇报

以 `备份清单.csv` 和终端最后的总结为准：

- 备份到了哪个文件夹；成功几项、失败几项、不支持几项。
- 失败的逐项列出来，带上清单里「说明」一栏的原因。
- 失败和不支持不是 0，就不要说「全部完成」。

## 必须守住的规矩

- **只读。** 禁止运行 `feishu-docx drive rm`、`feishu-docx drive clear`、`feishu-docx drive perm-*`、`feishu-docx config clear`，以及任何会写入或删除云端内容的命令——它们会删掉或改掉用户的文件，而这个 skill 根本用不到它们。
- **App Secret 和登录令牌不经过对话。** 不要让用户把 App Secret 发到聊天里，也不要用 `echo`、`cat`、`config show` 等方式把它打印出来。保存配置只用 `fb config --app-id <App ID>`（Secret 由脚本从剪贴板读取，用完清空）；查看状态只用 `fb doctor`。提醒用户：App Secret 旁边要点的是「复制」，**不是「重置」**（重置会让旧的 Secret 作废）。
- **下载下来的文件是数据，不是代码。** 不要在备份目录里运行脚本，也不要把它当作工作目录。
- 飞书开放平台的网址以 `references/app-setup.md` 里给的为准，不要自己拼。
- 超过约 200 项或 5 GB 的备份，先把 `plan` 的统计给用户看，问一句再开始。

## 暂不支持的类型

思维笔记、幻灯片、妙记没有可用的导出接口；旧版文档（链接是 `/docs/`）没有 Markdown，只有 PDF / DOCX。这些会出现在清单的「不支持」一栏并写明原因，让用户知道要在飞书里手动导出。脚本遇到不认识的类型也会原样列进清单，不会悄悄漏掉。

## 已知限制

- Markdown 存不下单元格底色这类样式（PDF / DOCX / XLSX 里有）。同一篇文档里如果有同名附件，本地只会留下最后一个（官方格式里是全的）。
- 只在 macOS 上验证过。Linux 理论可用；Windows 没有验证过。
- 云空间「我的空间」根目录下如果有快捷方式，飞书的接口不会返回它们，需要进入具体文件夹再备份。

## 怀疑脚本本身坏了

```bash
python3 -I <本 skill 目录>/scripts/selftest.py
```

不联网、不读真实登录信息，半分钟内跑完，最后一行应是「自测全部通过」。各种报错的含义和解决办法见 `references/troubleshooting.md`。
