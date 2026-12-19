# Add order cancellation

## Why

用户需要在待支付阶段取消订单，当前只能联系客服人工处理。

## What Changes

- 新增订单取消能力，仅允许待支付订单取消
- 取消后释放库存并触发退款
- 记录取消审计日志

## Risks

- 重复取消需要幂等处理
