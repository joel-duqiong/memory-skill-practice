# Order Specification

## MODIFIED Requirements

### Requirement: Order cancellation
系统 SHALL 允许取消待支付订单，但必须先释放库存再标记订单为已取消。

#### Scenario: Cancel unpaid order
- **WHEN** 订单状态为待支付且用户发起取消
- **THEN** 先释放库存，再将订单标记为已取消并触发退款

## REMOVED Requirements

### Requirement: Order audit log
不再要求单独的订单取消审计日志。
