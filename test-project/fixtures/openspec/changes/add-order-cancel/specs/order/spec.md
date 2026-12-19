# Order Specification

## ADDED Requirements

### Requirement: Order cancellation
系统 SHALL 允许取消待支付订单，并释放库存与触发退款。

#### Scenario: Cancel unpaid order
- **WHEN** 订单状态为待支付且用户发起取消
- **THEN** 订单变为已取消、库存释放并触发退款

#### Scenario: Reject shipped order cancellation
- **WHEN** 订单状态为已发货且用户发起取消
- **THEN** 系统拒绝取消并返回错误

### Requirement: Order audit log
系统 SHALL 记录每次订单取消操作。
