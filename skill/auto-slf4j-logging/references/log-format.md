# 日志格式规范

## 核心原则

- 业务消息负责表达业务语义
- 日志布局负责输出通用元信息
- TraceId 优先通过日志框架或 APM 集成统一注入，不建议每条业务日志手写

## 推荐的业务消息格式

```text
event=<event> role=<role> class=<class> method=<method> line=<line> action=<action> ...
```

示例：

```text
event=external_call role=service class=OrderService method=createOrder line=86 action=create
event=throw_exception role=service class=OrderService method=createOrder line=104 action=create
```

## 推荐的 logback pattern

下面是示例，不同团队可以按自己的 key 调整：

```text
%d{yyyy-MM-dd HH:mm:ss.SSS} [%thread] %-5level %logger{36} traceId=%X{traceId:-} class=%class method=%method line=%line - %msg%n
```

如果你们的链路追踪把 TraceID 放在别的 MDC key，例如 `tid`，把 `%X{traceId:-}` 改成对应 key。

## SkyWalking / Trace 约束

- 优先使用已有 APM 或日志框架集成输出 TraceID
- 只有在明确要求时，才在业务消息里额外注入 `traceId={}`
- 若通过 `MDC.get(...)` 读取 TraceID，确保 profile 中显式开启
