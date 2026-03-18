---
name: auto-slf4j-logging
description: 基于类名或类文件路径，按业务关键词自动为 Java 代码补充 SLF4J 日志。适用于需要统一日志规范、按业务语义决定日志位置与内容、区分 info/warn/debug/error、控制日志频率与数据量、并兼顾性能的场景。支持批量类处理、类名冲突选择、业务角色识别、接口路径识别，优先使用 javalang AST 精准打点，解析失败时自动降级为启发式模式。
---

# 自动 SLF4J 打日志

先理解业务角色，再决定打点位置。不要把 Skill 当成“机械加日志脚本”。

## 执行顺序

1. 识别输入：
- 类文件路径或类名
- 业务关键词
- profile
- `suggest` 或 `patch`

2. 识别业务角色：
- `Controller`、`Service`、`Client/Gateway`
- `Job/Task`
- `Listener/Consumer`
- `Repository/Mapper`
- `DTO/VO/PO/Entity`

3. 决定打点边界：
- 业务方法入口/出口
- 外部调用边界
- 异常捕获点
- `throw` 前
- 必要的循环进度点

4. 决定记录内容：
- 主业务动作
- 业务主键、状态、编码、类型
- `http/endpoint` 仅在接口场景输出
- 不打印大对象和敏感字段

5. 决定格式职责：
- 业务代码日志只放业务字段
- 时间戳、线程、logger、traceId、类/方法/代码行优先由日志框架 pattern 输出
- 只有 profile 显式开启时，才在消息里通过 `MDC.get(...)` 注入 traceId

## 使用方式

先跑建议模式：

```bash
python scripts/auto_slf4j_logging.py \
  --class-name OfferService \
  --project-root /path/to/project \
  --keywords "下单,超时,重试,外部调用" \
  --profile references/profiles/team-default.json \
  --mode suggest
```

类名重名时可切换冲突策略：

```bash
python scripts/auto_slf4j_logging.py \
  --class-name OfferService \
  --project-root /path/to/project \
  --conflict-strategy prompt \
  --keywords "下单,超时" \
  --profile references/profiles/team-default.json \
  --mode suggest
```

支持的冲突策略：
- `prompt`：交互选择
- `first`：取第一个
- `all`：全部处理
- `skip`：跳过冲突类
- `fail`：直接报错

## 参考文件

- 业务规则：[references/rules.md](references/rules.md)
- 业务理解：[references/business-understanding.md](references/business-understanding.md)
- 格式规范：[references/log-format.md](references/log-format.md)
- profile：`references/profiles/*.json`

## 输出要求

必须输出：
1. 命中了哪些规则
2. 新增了哪些日志
3. 类角色与方法动作识别结果
4. 是否使用 AST 模式
5. 剩余风险，例如复杂语法、方法重载、噪音风险

## 约束

1. 不在模型类和仓储类默认补方法入口/出口日志
2. 不为没有实际打点的类平白新增 `@Slf4j`
3. 不把日期时间、线程等布局字段硬编码到业务消息里
