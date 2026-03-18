# auto-slf4j-logging

一个按业务语义自动补 SLF4J 日志的 Skill，不是简单的关键字插桩工具。

## 解决的问题

- 理解业务代码属于哪一层
- 判断日志应该打在什么边界
- 决定日志里应该放哪些业务字段
- 平衡性能、可观测性和日志噪音
- 统一日志消息格式与日志框架格式职责

## 当前能力

- 按类名或文件路径定位 Java 类
- 支持批量处理
- 支持类名冲突处理：`prompt` / `first` / `all` / `skip` / `fail`
- 识别 `controller/service/client/job/listener/repository/model`
- 识别方法动作：`create/query/update/consume/retry/...`
- 优先使用 `javalang` AST
- 解析失败时自动降级为启发式模式
- 输出类角色、方法动作、命中规则、diff 报告

## 推荐用法

先建议，再补丁：

```bash
python scripts/auto_slf4j_logging.py \
  --class-name OfferService \
  --project-root /path/to/project \
  --keywords "下单,超时,重试,外部调用" \
  --profile references/profiles/team-default.json \
  --mode suggest
```

```bash
python scripts/auto_slf4j_logging.py \
  --class-names OfferService,OrderService \
  --project-root /path/to/project \
  --conflict-strategy prompt \
  --keywords "下单,超时,重试" \
  --profile references/profiles/high-throughput.json \
  --mode patch \
  --report tmp/auto-log-report.json
```

## 日志格式建议

- 业务消息里放：`event role class method line action`
- 接口场景再补：`http endpoint`
- traceId、时间戳、线程、logger 名称建议放到 logback pattern

参考：
- [references/rules.md](E:/JavaData/Study%20Resource/MkData/claude-skills/claude-skills/skills/auto-slf4j-logging/references/rules.md)
- [references/business-understanding.md](E:/JavaData/Study%20Resource/MkData/claude-skills/claude-skills/skills/auto-slf4j-logging/references/business-understanding.md)
- [references/log-format.md](E:/JavaData/Study%20Resource/MkData/claude-skills/claude-skills/skills/auto-slf4j-logging/references/log-format.md)

## 依赖

```bash
pip install -r requirements.txt
```
