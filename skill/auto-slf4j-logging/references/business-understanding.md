# 业务理解策略

## 识别类角色

- 类名或注解命中 `Controller/RestController`：按接口入口处理
- 类名或注解命中 `Service`：按业务编排处理
- 类名或注解命中 `Client/Gateway/FeignClient`：按远程调用边界处理
- 类名或注解命中 `Job/Task/Scheduled`：按批处理或定时任务处理
- 类名或注解命中 `Listener/Consumer`：按消息消费处理
- 类名或注解命中 `Repository/Mapper/Dao`：默认低打点
- 类名命中 `DTO/VO/PO/Entity/Request/Response`：默认不打日志

## 识别方法动作

- `create/save/add/submit/register/import` -> `create`
- `approve/reject/cancel/close` -> 决策或终止流程
- `update/edit/modify` -> 状态变更
- `get/query/find/list/page/detail` -> 查询
- `sync/push/pull/fetch` -> 数据同步
- `notify/send/publish` -> 通知或投递
- `process/handle/execute/run` -> 业务处理
- `consume/listen` -> 消费
- `retry` -> 重试

## 默认抑制

- 简单 getter/setter
- `hashCode` / `equals` / `toString`
- `main`
- 纯模型类的方法

## 优先打点位置

- 业务方法入口
- 外部依赖边界
- 状态切换前后
- 异常捕获点
- 返回前的关键结果点
