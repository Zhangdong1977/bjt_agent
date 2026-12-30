# 检测项目录定义（catalog/）

`platform_rule_schema.json`：检测项目录 214 个检测项的机器可读定义——8 个分组，每项的 key、中文名、类型、默认等级、默认值、选项、别名与说明。代码只读这一个文件：

- `backend/services/blind_check_catalog.py`（`DEFAULT_SCHEMA_PATH`）：目录行、名称索引、取值定义；发起检查（`api/blind_check.py`）与任务 05 的只读目录视图（`services/blind_check_scheme_catalog.py`）沿用同一路径；
- `sales/scripts/blind-rules/validate_rules.py`：拿它核对 `rules_md/` 里的「分组 / 检测项 / 要求」。

## 来源

2026-12-17 自 `docs/anbiaoweishi/data/platform_rule_schema.json`（2026-12-16 从第三方平台整理的旧数据，已停用、不入库）**按字节复制**，只改了一处选项标签的笔误：

- 「标题」分组的「标题序号规则」（`heading.number_style`）第二个选项的名称，原写作「全阿拉伯多级：一级“1.” 二级“1.1” 三级“1.1.3、”……以“、”或空格结尾」，第三个示例改为 1.1.1，与 `_catalog_reference.md` 一致。
- 两份文件相差 1 行（第 1133 行）。来源 149,602 字节、sha256 `93c07d36ec26e94f82dd89ec8f97cf68ae877052ab6f17e298fe9490453982bb`；本文件 149,602 字节、sha256 `4bf8a58c20d62195e88841e668f270afd51c4c96f0d1ab1a2cafaf1c894dfea9`。行尾（来源是 CRLF）、缩进、结尾没有换行，都照原样。

自这个副本起，它就是定义的唯一来源：增删检测项、改名、改选项都改这里，不要再从旧目录复制；检测项的中文叫法以 `_catalog_reference.md` 为参照。

## 改了这个文件之后

- 仓库根目录跑 `python -m backend.scripts.import_blind_check_catalog --dry-run`，看目录统计对不对；
- `sales/` 下跑 `python -I scripts/blind-rules/validate_rules.py`。选项标签是逐字比对的：改了标签，`rules_md/` 里照抄它的「要求」要一起改，否则会报「取值无法规范化」。
