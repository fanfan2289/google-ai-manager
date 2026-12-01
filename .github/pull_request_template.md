## 改了什么 / What

<!-- 一两句话说明这个 PR 做了什么、为什么。关联 Issue：Fixes #... -->

## 怎么验证的 / How was it tested

<!-- 跑了哪些测试；界面改动请附打码后的截图 -->

## 检查清单 / Checklist

- [ ] 离线单元测试通过：`python -m unittest discover -s tests`
- [ ] 改了后端引擎时，WSL 引擎测试通过
- [ ] 改了 `scripts/monitor_ui.html` 时，`scripts/design_lint.py` 为 0
- [ ] 密钥扫描无输出（命令见 CONTRIBUTING.md）
- [ ] 没有提交邮箱、账号名、令牌、额度数据或未打码的截图
- [ ] 没有削弱防幽灵扣费保护（探测释放、锁卡看门狗、强杀）
- [ ] 改了版本号时，`APP_VERSION` 与 `EXPECTED_VERSION` 一致
