# Design: Add order cancel

## Decision: Use async OrderCancelled event

取消订单后发布 `OrderCancelled` 事件，异步释放库存和触发退款，避免同步阻塞。

## Workflow: Cancel order flow

1. 校验订单状态
2. 更新订单为已取消
3. 发布 `OrderCancelled` 事件
4. 释放库存并触发退款
