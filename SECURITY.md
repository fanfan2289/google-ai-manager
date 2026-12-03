# 安全策略 / Security Policy

## 支持的版本

只维护最新的正式版（[Releases](https://github.com/fanfan2289/google-ai-manager/releases)，当前为 v1.0.x）和 `main` 分支。请先更新到最新版本再确认问题是否仍然存在。

Only the latest release (currently v1.0.x) and `main` are supported.

## 报告漏洞

**请不要在公开 Issue、讨论区或 PR 里披露漏洞细节。**

请通过 GitHub 的私密漏洞报告提交：仓库页面 → **Security** → **Report a vulnerability**
（[直达链接](https://github.com/fanfan2289/google-ai-manager/security/advisories/new)）。

报告里请尽量包含：受影响的文件或接口、复现步骤、可能的影响（例如能否触发 GPU 计费、读取账号信息、
执行命令），以及你建议的修复方向。**不要附带真实的邮箱、令牌、Cookie 或账号名**，用假数据复现即可。

我们会在 7 天内确认收到，修复后在提交记录中致谢（如你愿意署名）。

Please report vulnerabilities privately via **Security → Report a vulnerability** on GitHub. Do not include
real e-mails, tokens, cookies or account names; reproduce with fake data. We aim to acknowledge within 7 days.

## 特别关注的范围

- 本地接口（`127.0.0.1:8765`）被网页或其他程序越权调用：跨站请求、DNS 重绑定、命令注入。
- 任何可能导致 Colab 实例未被释放、产生意外计费（"幽灵扣费"）的路径。
- 令牌、Cookie、邮箱等敏感信息被写入日志、仓库或传出本机。
- 网页读取（Flow 积分、Cloud 赠金）把页面数据以外的信息带出浏览器。

## 不在范围内

- 需要攻击者已经能在本机以你的用户身份运行任意代码的场景。
- Google 服务本身的问题（请报告给 Google）。
