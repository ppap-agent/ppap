# PPAP

> 打开一次审核，就知道审了什么、结果是什么、原始依据在哪里、下一步做什么。

- [看产品怎么审核、解释结果和生成报告](docs/audit.md)
- [维护条文、修订、澄清或检查程序](docs/rules.md) · [检查程序写法](packages/audit/README.md)
- [开发 Web](apps/web/README.md) · [接入 API、MCP 或飞书](apps/api/README.md) · [理解执行进程](apps/worker/README.md)
- [运行测试](tests/README.md) · [启动隔离开发环境](deploy/isolated-dev/README.md) · [部署和线上验证](deploy/tke/README.md)
- [仓库开发约定与安全边界](AGENTS.md)

Web 与飞书入口只经 API；Worker 执行冻结任务。API 与 Worker 共享产品持久化，对象存储保存原始文件。各包边界见 [packages](packages/README.md)。
