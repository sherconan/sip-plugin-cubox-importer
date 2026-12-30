# Cubox 收藏与划线导入器

Sip（细品）社区插件，`sip-plugin/v2` / 协议 2.2，能力 `importer`。
把 Cubox 里的收藏文章、正文、划线与笔记增量同步到 Sip。

数据来源是 Cubox 官方 CLI 使用的只读接口（`/c/api/cli/*`）。插件只读，不会新增、修改或删除 Cubox 里的任何内容。

## 前置条件

- Sip 必须支持 `importer` 能力。**v0.5.13 及更早版本不支持**，在这些版本里插件无法安装或运行，需要等上游发布包含 importer 的新版本。
- Cubox 的 API 链接：Cubox「偏好设置 → 扩展中心和自动化 → API 扩展」里那条形如 `https://cubox.pro/c/api/save/<token>` 的地址。国内版服务器是 `cubox.pro`，国际版是 `cubox.cc`。

## 安装与设置

1. 在 Sip 的插件市场里安装，或用「导入本地插件…」选择本目录。
2. 打开插件设置，粘贴 API 链接并**点保存**（收藏夹、标签两个下拉框要在保存后才能列出选项）。
3. 按需调整下面的设置，再点「立即导入」。

| 设置项 | 默认 | 说明 |
| --- | --- | --- |
| `cuboxApiLink` | 必填 | API 链接或其中的 token，只保存在本机 |
| `fetchContent` | 开 | 拉取文章正文 |
| `fetchHighlights` | 开 | 拉取划线与笔记 |
| `folderFilter` | 空 | 只导入选中的收藏夹，留空为全部 |
| `tagFilter` | 空 | 只导入带选中标签的卡片，留空为全部 |
| `folderAsTag` | 开 | 把收藏夹的层级名（如「技术/AI」）追加为 Sip 标签 |
| `includeInsight` | 关 | 把 Cubox 的 AI 摘要与问答追加到正文末尾 |
| `pageSize` | 50 | 每次列表请求的条数，上限 50 |

## 同步行为

- **一次点击只跑一轮。** 沙箱单次执行最多 16 次 HTTP 请求，正文又要逐篇读取，所以收藏较多时需要多次点击「立即导入」。每次都从上次的位置继续，直到提示「已同步到最新」。
- **增量。** 新收藏靠卡片列表的游标发现；划线靠「最近 24 小时」的时间窗加标注游标发现，时间窗用来覆盖同步期间发生的改动。已经导入且没有变化的标注不会重复拉取，编辑过的标注会在下一次同步时重新导入。
- **幂等。** 同一篇文章或同一条划线重复导入只会更新，不会产生副本。
- **内容缺失时先入库元数据。** 关闭 `fetchContent` / `fetchHighlights` 同步后，重新打开会先重新扫描一遍再补齐。
- **中断可续。** 遇到限流或 Cubox 服务端错误会停在当前这一篇，下次从它继续。同一篇连续 3 次拉取失败会被跳过并在提示里列出，之后不再重试；改一次筛选条件或重新安装即可重置。

## 权限

- 域名白名单：`cubox.pro`、`cubox.cc`
- 不访问本地网络，不读写文件（`fs: "none"`）
- 密钥只有 `cuboxApiLink` 一项，只保存在本机

## 已知限制

- 单向同步：只在 Cubox 侧删除的收藏或划线不会从 Sip 里移除。
- 划线通过文章链接和标题关联到 Sip 里的文章，没有链接的卡片对不上已有文章。
- 没有任何标注的卡片不会进入划线同步。
- 已归档的收藏不会导入（接口默认只返回未归档）。
- 收藏夹的层级名要通过收藏夹列表解析，所以有文章入站的那一轮会多一次请求。

已用真实账号核对（2026-12-30）：

- 卡片列表和标注列表都是新的在前，`last_card_id`、`last_annotation_id` 向后翻页，不重复。
- 正文是 Markdown；详情里的标注没有 `update_time` 和 `card_id`，时间戳以标注列表为准。
- 标签筛选在服务端生效。

仍未确认：

- 标注列表 `start_time` 过滤的是哪个时间字段（核对时最近 24 小时没有标注，时间窗返回 0 条）。插件按「最近 24 小时 + 游标」取数，两种情况都能覆盖。
- 收藏夹筛选只核对了一个空收藏夹，非空情况靠插件在客户端再判断一次。
- 高级账户每天 500 次的调用限额是否覆盖这些读接口。

## 开发与测试

```bash
sip plugin validate ./cubox-importer
sip plugin test ./cubox-importer --action importBatch --input '{"cursor":null,"limit":20}'
sip plugin pack ./cubox-importer --repo sherconan/sip-plugin-cubox-importer --tag v1.0.0
```

`tests/sandbox_test.py` 会把插件复制一份到临时目录，把域名和请求地址指向本机 mock 的 Cubox 接口，然后用 `sip plugin test` 在真实沙箱里逐个动作执行。它覆盖连接测试、动态选项、配置错误、全量与增量同步、筛选、仅元数据后补齐、AI 摘要、限流中断、坏卡片重试后跳过、坏游标与每页上限，并断言每次执行的请求数不超过 16、只访问只读接口。

```bash
SIP_CLI=/path/to/sip-cli python3 tests/sandbox_test.py
```

`tests/real_api_probe.py` 和 `tests/real_sandbox_run.py` 用真实 Cubox 账号核对接口形态、在沙箱里跑真实同步。它们只读、调用次数有上限、不写你的 Sip 数据，输出里不含标题、正文、划线内容和凭据：

```bash
CUBOX_API_LINK_FILE=/path/to/api_link.txt python3 tests/real_api_probe.py
CUBOX_API_LINK_FILE=/path/to/api_link.txt python3 tests/real_sandbox_run.py
```

校验、测试、打包都需要支持 `importer` 的命令行（上游 main 分支的 `sip-cli`）。

## 许可

MIT。作者：sherconan。社区独立开发，与 Cubox、Sip 官方无关联。
