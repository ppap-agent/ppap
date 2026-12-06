export const message = (cause: unknown) => cause instanceof TypeError && /fetch/i.test(cause.message) ? '暂时无法连接服务，请重新读取。' : cause instanceof Error ? cause.message : '操作未完成，请稍后重试。'
